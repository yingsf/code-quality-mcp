"""SLOOP 长驻进程生命周期、Scope LRU 管理、全项目增量文件快照同步与崩溃自愈管理器

在 MCP 会话生命周期内维护懒启动单例，自动感知 runtime/manifest.json 热更新平滑重载新插件，
并在每次分析前基于 (mtime_ns, size) 快照向 SLOOP 同步全项目增删改状态以保证跨文件符号表一致。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import subprocess
import sys
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_quality_mcp.backends.sonar_sloop.mapper import (
    map_raw_issue_to_finding,
    map_rule_description_response,
)
from code_quality_mcp.backends.sonar_sloop.protocol import (
    build_add_scope_notification,
    build_client_file_dto,
    build_initialize_params,
    build_standalone_rule_config,
)
from code_quality_mcp.backends.sonar_sloop.rpc import JsonRpcConnection
from code_quality_mcp.backends.sonar_sloop.win_job import WinJobBinding, bind_child_process_to_job
from code_quality_mcp.config import AppConfig, ProjectConfig, load_project_config
from code_quality_mcp.core.capabilities import build_capability_snapshot
from code_quality_mcp.core.git_changes import collect_project_files
from code_quality_mcp.core.java_project import (
    JavaProjectContext,
    clear_java_classpath_cache,
    resolve_java_project_context,
)
from code_quality_mcp.core.path_utils import (
    is_subpath,
    is_test_file,
    resolve_clean_path,
    to_file_uri,
)
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.quality.models import RuleExplanation, SourceFinding
from code_quality_mcp.runtime.assets import (
    ResolvedRuntimeAssets,
    read_manifest_generation,
    resolve_runtime_assets,
)
from code_quality_mcp.runtime.platform_detect import detect_platform

logger = logging.getLogger(__name__)

SLOOP_MAIN_CLASS = "org.sonarsource.sonarlint.core.backend.cli.SonarLintServerCli"
TransportFactory = Callable[[ResolvedRuntimeAssets], tuple[JsonRpcConnection, Any]]
ORPHAN_DRAIN_TIMEOUT_SEC = 1.5
_JAVA_EXT = ".java"


@dataclass(frozen=True, slots=True)
class SloopBatchLogSummary:
    """单次分析窗口内从 SLOOP log 通知提取的语义与解析告警摘要"""

    unresolved_types_warn_count: int = 0
    parse_error_log_count: int = 0
    missing_classpath_warn_count: int = 0
    log_window_complete: bool = True
    sample_warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SloopAnalysisOutcome:
    """SLOOP 完整分析返回结果（含检出、日志告警摘要与 Java 构建上下文）"""

    findings: list[SourceFinding]
    failed_files: list[str]
    batch_errors: list[str]
    log_summary: SloopBatchLogSummary
    java_context: JavaProjectContext | None
    java_rules_loaded: int


@dataclass(slots=True)
class _BatchLogCollector:
    unresolved_types_warn_count: int = 0
    parse_error_log_count: int = 0
    missing_classpath_warn_count: int = 0
    sample_warnings: list[str] = field(default_factory=list)

    def record(self, level: str, message: str) -> None:
        if level not in {"WARN", "ERROR"}:
            return
        lower = message.lower()
        hit = False
        if "unresolved imports/types" in lower or "unresolved type" in lower:
            self.unresolved_types_warn_count += 1
            hit = True
        if "missing 'sonar.java.binaries'" in lower or "missing 'sonar.java.libraries'" in lower:
            self.missing_classpath_warn_count += 1
            hit = True
        if (
            "unable to parse" in lower
            or "parse error" in lower
            or "syntax error" in lower
            or "failed to analyze" in lower
        ):
            self.parse_error_log_count += 1
            hit = True
        if hit and len(self.sample_warnings) < 5:
            self.sample_warnings.append(f"[{level}] {message[:200]}")


@dataclass(slots=True)
class _ScopeState:
    scope_id: str
    project_root: Path
    project_config: ProjectConfig
    snapshot: dict[str, tuple[int, int, bool]] = field(default_factory=dict)
    path_by_uri: dict[str, Path] = field(default_factory=dict)
    file_is_test_by_uri: dict[str, bool] = field(default_factory=dict)
    list_files_done: asyncio.Event = field(default_factory=asyncio.Event)
    active_java_props: dict[str, str] = field(default_factory=dict)


def make_scope_id(project_root: Path) -> str:
    """为规范化后的项目根目录生成确定性的 16 位十六进制 Scope ID"""
    resolved = resolve_clean_path(project_root)
    return "scope-" + hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]


def _compute_file_is_test(
    file_path: Path,
    *,
    resolved_root: Path,
    proj_cfg: ProjectConfig,
    java_context: JavaProjectContext | None,
) -> bool:
    if java_context is not None and file_path.suffix.lower() == _JAVA_EXT:
        if file_path in java_context.file_is_test:
            return java_context.file_is_test[file_path]
        if is_subpath(file_path, java_context.build_root):
            return is_test_file(
                file_path, java_context.build_root, java_context.effective_test_patterns
            )
    return is_test_file(file_path, resolved_root, proj_cfg.test_patterns)


def _attach_is_test_to_snapshot(
    raw_snapshot: dict[str, tuple[int, int]],
    path_by_uri: dict[str, Path],
    *,
    resolved_root: Path,
    proj_cfg: ProjectConfig,
    java_context: JavaProjectContext | None,
) -> tuple[dict[str, tuple[int, int, bool]], dict[str, bool]]:
    typed_snapshot: dict[str, tuple[int, int, bool]] = {}
    file_is_test_by_uri: dict[str, bool] = {}
    for uri, (mtime_ns, size) in raw_snapshot.items():
        path_obj = path_by_uri[uri]
        is_test = _compute_file_is_test(
            path_obj,
            resolved_root=resolved_root,
            proj_cfg=proj_cfg,
            java_context=java_context,
        )
        typed_snapshot[uri] = (mtime_ns, size, is_test)
        file_is_test_by_uri[uri] = is_test
    return typed_snapshot, file_is_test_by_uri


def _stat_files_snapshot(
    files: Sequence[Path],
) -> tuple[dict[str, tuple[int, int]], dict[str, Path]]:
    snapshot: dict[str, tuple[int, int]] = {}
    path_by_uri: dict[str, Path] = {}
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        uri = to_file_uri(p)
        snapshot[uri] = (st.st_mtime_ns, st.st_size)
        path_by_uri[uri] = p
    return snapshot, path_by_uri


async def _terminate_subprocess_gracefully(proc: Any) -> None:
    if proc is None or not hasattr(proc, "returncode") or proc.returncode is not None:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
        return
    except TimeoutError:
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except TimeoutError:
        proc.kill()
        await proc.wait()


class SloopProcessManager:
    """管理 SLOOP JVM 子进程、全项目文件同步与批次分析的核心状态机"""

    def __init__(
        self,
        config: AppConfig,
        *,
        assets_override: ResolvedRuntimeAssets | None = None,
        transport_factory: TransportFactory | None = None,
    ) -> None:
        """初始化进程管理器（构造期不启动子进程，零导入期副作用）

        Args:
            config: 全局应用配置对象。
            assets_override: 可选的预解析运行时资产覆盖（用于冒烟探针与隔离测试）。
            transport_factory: 可选的内存伪造传输层工厂（用于零 JVM 单元测试）。
        """
        self._config = config
        self._assets_override = assets_override
        self._transport_factory = transport_factory

        self._op_lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._win_job: WinJobBinding = WinJobBinding(None)
        self._rpc: JsonRpcConnection | None = None
        self._assets: ResolvedRuntimeAssets | None = None
        self._loaded_generation: str | None = None
        self._scopes: OrderedDict[str, _ScopeState] = OrderedDict()
        self._active_log_collector: _BatchLogCollector | None = None
        self._orphaned_inflight_future: asyncio.Future[Any] | None = None
        self._java_rules_loaded: int = 0

    @property
    def is_running(self) -> bool:
        """当前 SLOOP 引擎连接是否处于健康就绪状态"""
        if self._rpc is None or self._rpc.is_closed:
            return False
        return not (self._proc is not None and self._proc.returncode is not None)

    def status_snapshot(self) -> dict[str, Any]:
        """返回不触发 JVM 冷启动的轻量只读运行状态字典"""
        return {
            "state": "running" if self.is_running else "idle",
            "pid": self._proc.pid if (self._proc is not None and self.is_running) else None,
            "registeredScopes": len(self._scopes),
            "loadedGeneration": self._loaded_generation,
            "sloopVersion": self._assets.sloop_version if self._assets else None,
            "loadedPlugins": [p.to_dict() for p in self._assets.plugins] if self._assets else [],
        }

    def _resolve_current_assets(self) -> ResolvedRuntimeAssets:
        if self._assets_override is not None:
            return self._assets_override
        return resolve_runtime_assets(
            self._config.effective_runtime_dir,
            explicit_java=self._config.effective_java_bin,
        )

    def _needs_hot_reload(self) -> bool:
        if not self.is_running or self._assets_override is not None:
            return False
        gen, _ = read_manifest_generation(self._config.effective_runtime_dir)
        return self._loaded_generation is not None and gen != self._loaded_generation

    async def _ensure_started_unlocked(self) -> tuple[JsonRpcConnection, ResolvedRuntimeAssets]:
        if self._needs_hot_reload():
            logger.info("检测到 runtime/manifest.json 已更新，正在平滑重启 SLOOP 加载最新插件")
            await self._shutdown_unlocked()

        if self.is_running and self._rpc is not None and self._assets is not None:
            return self._rpc, self._assets

        await self._shutdown_unlocked()
        assets = self._resolve_current_assets()

        if self._transport_factory is not None:
            rpc, proc_stub = self._transport_factory(assets)
            self._proc = proc_stub
        else:
            rpc = await self._spawn_real_jvm(assets)

        self._register_callbacks(rpc)
        rpc.start()

        snapshot = build_capability_snapshot(self._config, assets)
        enabled_langs = tuple(sorted(snapshot.effective_sonar_languages))
        init_params = build_initialize_params(
            storage_root=self._config.paths.sloop_storage_dir,
            work_dir=self._config.paths.sloop_work_dir,
            sonarlint_user_home=self._config.paths.sloop_user_home,
            plugin_paths=[p.jar_path for p in assets.plugins],
            enabled_languages=enabled_langs,
            rules=self._config.rules,
        )

        try:
            await rpc.send_request(
                "initialize",
                init_params,
                timeout_ms=self._config.analysis.rpc_timeout_ms,
            )
        except Exception as exc:
            await self._shutdown_unlocked()
            if isinstance(exc, CodeQualityMcpError):
                raise CodeQualityMcpError(
                    ErrorCode.SLOOP_INIT_FAILED,
                    f"SLOOP 初始化握手失败: {exc.message}",
                    details=exc.details,
                ) from exc
            raise CodeQualityMcpError(
                ErrorCode.SLOOP_INIT_FAILED,
                f"SLOOP 初始化握手异常: {exc}",
            ) from exc

        self._rpc = rpc
        self._assets = assets
        self._loaded_generation = assets.manifest_generation
        self._java_rules_loaded = await self._probe_loaded_java_rule_count(rpc, enabled_langs)
        return rpc, assets

    async def _probe_loaded_java_rule_count(
        self,
        rpc: JsonRpcConnection,
        enabled_langs: tuple[str, ...],
    ) -> int:
        if "JAVA" not in enabled_langs:
            return 0
        try:
            resp = await rpc.send_request(
                "rule/listAllStandaloneRulesDefinitions",
                {},
                timeout_ms=min(self._config.analysis.rpc_timeout_ms, 15000),
            )
        except CodeQualityMcpError:
            return 0
        if not isinstance(resp, dict):
            return 0
        by_key = resp.get("rulesByKey")
        if not isinstance(by_key, dict):
            return 0
        return sum(1 for k in by_key if isinstance(k, str) and k.startswith("java:"))

    async def _spawn_real_jvm(self, assets: ResolvedRuntimeAssets) -> JsonRpcConnection:
        paths = self._config.paths
        for folder in (
            paths.sloop_storage_dir,
            paths.sloop_work_dir,
            paths.sloop_user_home,
            paths.sloop_tmp_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)

        plat = detect_platform()
        base_jvm_opts = (
            self._config.runtime.jvm_opts
            if self._config.runtime.jvm_opts is not None
            else plat.adaptive_jvm_opts()
        )
        cmd = [
            str(assets.java_bin),
            *base_jvm_opts,
            "-Djava.awt.headless=true",
            f"-Djava.io.tmpdir={paths.sloop_tmp_dir}",
            "-cp",
            str(assets.sloop_lib_dir / "*"),
            SLOOP_MAIN_CLASS,
        ]

        child_env = dict(os.environ)
        child_env["SONARLINT_USER_HOME"] = str(paths.sloop_user_home)
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
        )

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(paths.sloop_work_dir),
                env=child_env,
                creationflags=flags,
                limit=16 * 1024 * 1024,
            )
        except OSError as exc:
            raise CodeQualityMcpError(
                ErrorCode.SLOOP_START_FAILED,
                f"拉起 SLOOP JVM 子进程失败: {exc}",
            ) from exc

        if proc.stdout is None or proc.stdin is None:
            proc.kill()
            await proc.wait()
            raise CodeQualityMcpError(
                ErrorCode.SLOOP_START_FAILED, "无法建立 SLOOP 标准输入输出管道"
            )

        self._proc = proc
        self._win_job = bind_child_process_to_job(proc.pid)
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._consume_stderr(proc.stderr))

        return JsonRpcConnection(proc.stdout, proc.stdin)

    async def _consume_stderr(self, stderr: asyncio.StreamReader) -> None:
        try:
            while True:
                line = await stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.debug("[sloop-stderr] %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def _lookup_scope_from_params(self, params: Any) -> _ScopeState | None:
        if not isinstance(params, dict):
            return None
        scope_id = params.get("configurationScopeId") or params.get("configScopeId")
        return self._scopes.get(str(scope_id)) if scope_id else None

    def _on_get_base_dir(self, params: Any) -> dict[str, Any]:
        scope = self._lookup_scope_from_params(params)
        return {"baseDir": str(scope.project_root) if scope is not None else None}

    def _on_list_files(self, params: Any) -> dict[str, Any]:
        scope = self._lookup_scope_from_params(params)
        if scope is None:
            return {"files": []}
        dtos = [
            build_client_file_dto(
                path,
                project_root=scope.project_root,
                scope_id=scope.scope_id,
                test_patterns=scope.project_config.test_patterns,
                is_test_override=scope.file_is_test_by_uri.get(uri),
            )
            for uri, path in scope.path_by_uri.items()
        ]
        scope.list_files_done.set()
        return {"files": dtos}

    def _on_get_exclusions(self, params: Any) -> dict[str, Any]:
        scope = self._lookup_scope_from_params(params)
        exclusions = list(self._config.analysis.file_exclusions)
        if scope is not None:
            exclusions.extend(scope.project_config.file_exclusions)
        return {"fileExclusionPatterns": exclusions}

    def _on_inferred_props(self, params: Any) -> dict[str, Any]:
        scope = self._lookup_scope_from_params(params)
        props: dict[str, str] = {}
        if scope is not None:
            if scope.project_config.python_version:
                props["sonar.python.version"] = scope.project_config.python_version
            if scope.active_java_props:
                props.update(scope.active_java_props)
        return {"properties": props}

    def _on_log(self, params: Any) -> None:
        if not isinstance(params, dict):
            return
        lvl = str(params.get("level") or "").upper()
        msg = str(params.get("message") or "").strip()
        if not msg:
            return
        if self._active_log_collector is not None:
            self._active_log_collector.record(lvl, msg)
        if lvl in {"ERROR", "WARN"}:
            logger.debug("[sloop-%s] %s", lvl.lower(), msg)

    def _register_callbacks(self, rpc: JsonRpcConnection) -> None:
        rpc.on_request("getBaseDir", self._on_get_base_dir)
        rpc.on_request("listFiles", self._on_list_files)
        rpc.on_request("getFileExclusions", self._on_get_exclusions)
        rpc.on_request("getInferredAnalysisProperties", self._on_inferred_props)
        rpc.on_request("startProgress", lambda _p: {})
        rpc.on_request("getClientLiveInfo", lambda _p: {"description": "code-quality-mcp"})
        rpc.on_request("selectProxies", lambda _p: {"proxies": []})
        rpc.on_notification("log", self._on_log)
        rpc.on_notification("raiseIssues", lambda _p: None)
        rpc.on_notification("reportProgress", lambda _p: None)
        rpc.on_notification("didSynchronizeConfigurationScopes", lambda _p: None)

    async def _ensure_scope_and_sync_unlocked(
        self,
        rpc: JsonRpcConnection,
        assets: ResolvedRuntimeAssets,
        project_root: Path,
        target_files: Sequence[Path],
        java_context: JavaProjectContext | None = None,
    ) -> _ScopeState:
        resolved_root = resolve_clean_path(project_root)
        scope_id = make_scope_id(resolved_root)
        proj_cfg = load_project_config(resolved_root)
        combined_exclusions = (*self._config.analysis.file_exclusions, *proj_cfg.file_exclusions)

        current_files = await collect_project_files(
            resolved_root,
            allowed_extensions=assets.supported_extensions,
            allowed_filenames=assets.supported_filenames,
            exclusions=combined_exclusions,
            max_file_size_bytes=self._config.analysis.max_file_size_bytes,
        )
        # 确保显式传入的目标文件一定纳入快照映射
        merged_file_map: dict[Path, None] = dict.fromkeys(current_files)
        for tgt in target_files:
            merged_file_map[resolve_clean_path(tgt)] = None

        raw_snapshot, current_paths = await asyncio.to_thread(
            _stat_files_snapshot,
            list(merged_file_map.keys()),
        )
        current_snapshot, current_is_test = _attach_is_test_to_snapshot(
            raw_snapshot,
            current_paths,
            resolved_root=resolved_root,
            proj_cfg=proj_cfg,
            java_context=java_context,
        )

        existing = self._scopes.get(scope_id)
        if existing is None:
            await self._evict_lru_scope_if_needed(rpc)
            state = _ScopeState(
                scope_id=scope_id,
                project_root=resolved_root,
                project_config=proj_cfg,
                snapshot=current_snapshot,
                path_by_uri=current_paths,
                file_is_test_by_uri=current_is_test,
            )
            self._scopes[scope_id] = state
            await rpc.send_notification(
                "configuration/didAddConfigurationScopes",
                build_add_scope_notification(scope_id, resolved_root.name or "workspace"),
            )
            # 等待 SLOOP 完成首次异步 listFiles 回调，消除首调竞态
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(state.list_files_done.wait(), timeout=1.5)
            return state

        # 命中已有 Scope：移至 LRU 队尾并计算全项目增量文件差异
        self._scopes.move_to_end(scope_id)
        existing.project_config = proj_cfg
        old_snapshot = existing.snapshot
        target_uris = {to_file_uri(t) for t in target_files}

        added_dtos: list[dict[str, Any]] = []
        changed_dtos: list[dict[str, Any]] = []
        removed_uris: list[str] = [uri for uri in old_snapshot if uri not in current_snapshot]

        for uri, stat_triple in current_snapshot.items():
            path_obj = current_paths[uri]
            is_test_flag = current_is_test[uri]
            if uri not in old_snapshot:
                added_dtos.append(
                    build_client_file_dto(
                        path_obj,
                        project_root=resolved_root,
                        scope_id=scope_id,
                        test_patterns=proj_cfg.test_patterns,
                        is_test_override=is_test_flag,
                    )
                )
            elif old_snapshot[uri] != stat_triple or uri in target_uris:
                changed_dtos.append(
                    build_client_file_dto(
                        path_obj,
                        project_root=resolved_root,
                        scope_id=scope_id,
                        test_patterns=proj_cfg.test_patterns,
                        is_test_override=is_test_flag,
                    )
                )

        existing.snapshot = current_snapshot
        existing.path_by_uri = current_paths
        existing.file_is_test_by_uri = current_is_test

        if added_dtos or changed_dtos or removed_uris:
            await rpc.send_notification(
                "file/didUpdateFileSystem",
                {
                    "addedFiles": added_dtos,
                    "changedFiles": changed_dtos,
                    "removedFiles": removed_uris,
                },
            )
        return existing

    async def _evict_lru_scope_if_needed(self, rpc: JsonRpcConnection) -> None:
        max_scopes = self._config.analysis.max_scopes
        while len(self._scopes) >= max_scopes:
            oldest_id, _ = self._scopes.popitem(last=False)
            try:
                await rpc.send_notification(
                    "configuration/didRemoveConfigurationScope",
                    {"id": oldest_id},
                )
            except CodeQualityMcpError:
                break

    async def _drain_or_recycle_orphaned_unlocked(self) -> None:
        """在启动下一批分析前隔离上次在途被取消的远端任务，防止跨批日志串扰

        仅在旧请求真实结束或 JVM 实例完成回收后才清除跟踪句柄；
        若在排空等待期间本协程再次被取消，保留原有句柄交由后续请求继续隔离。
        """
        orphan = self._orphaned_inflight_future
        if orphan is None:
            return
        if orphan.done():
            self._orphaned_inflight_future = None
            return
        try:
            await asyncio.wait_for(asyncio.shield(orphan), timeout=ORPHAN_DRAIN_TIMEOUT_SEC)
        except TimeoutError:
            logger.warning(
                "上次被取消的 SLOOP 分析在 %.1fs 内未结束，正在回收重启引擎实例",
                ORPHAN_DRAIN_TIMEOUT_SEC,
            )
            await self._shutdown_unlocked()
            self._orphaned_inflight_future = None
        except asyncio.CancelledError:
            raise
        except Exception:
            # 被遗弃的旧请求返回异常代表远端已结束，可安全清除句柄
            self._orphaned_inflight_future = None
        else:
            self._orphaned_inflight_future = None

    def _build_batch_plan(
        self,
        file_paths: Sequence[Path],
        java_context: JavaProjectContext | None,
    ) -> list[tuple[list[Path], dict[str, str]]]:
        batch_size = self._config.analysis.batch_size
        non_java = [p for p in file_paths if p.suffix.lower() != _JAVA_EXT]
        java_files = [p for p in file_paths if p.suffix.lower() == _JAVA_EXT]

        plan: list[tuple[list[Path], dict[str, str]]] = []
        for idx in range(0, len(non_java), batch_size):
            plan.append((non_java[idx : idx + batch_size], {}))

        if not java_files:
            return plan

        if java_context is None:
            for idx in range(0, len(java_files), batch_size):
                plan.append((java_files[idx : idx + batch_size], {}))
            return plan

        by_module: dict[str, list[Path]] = {}
        for jf in java_files:
            mod = java_context.module_for_file(jf)
            by_module.setdefault(mod.module_rel_path, []).append(jf)

        for mod_key in sorted(by_module):
            mod_ctx = java_context.modules[mod_key]
            mod_props = mod_ctx.to_sonar_properties(java_context.jdk_home)
            mod_files = by_module[mod_key]
            for idx in range(0, len(mod_files), batch_size):
                plan.append((mod_files[idx : idx + batch_size], mod_props))
        return plan

    async def _resolve_optional_java_context(
        self,
        resolved_root: Path,
        file_paths: Sequence[Path],
        bundled_java_bin: Path | None,
    ) -> JavaProjectContext | None:
        if not any(p.suffix.lower() == _JAVA_EXT for p in file_paths):
            return None
        eff_java_bin = bundled_java_bin
        if eff_java_bin is None:
            with contextlib.suppress(CodeQualityMcpError):
                eff_java_bin = self._resolve_current_assets().java_bin
        proj_cfg = load_project_config(resolved_root)
        # 在 _op_lock 外部执行 Maven 依赖推导，避免阻塞其他项目的分析请求
        return await resolve_java_project_context(
            resolved_root,
            file_paths,
            app_config=self._config,
            project_cfg=proj_cfg,
            bundled_java_bin=eff_java_bin,
        )

    async def analyze_files_detailed(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        include_raw: bool = False,
        bundled_java_bin: Path | None = None,
    ) -> SloopAnalysisOutcome:
        """在锁外解析 Java 构建上下文，在串行锁内按模块隔离分批执行分析并采集语义日志"""
        if not file_paths:
            return SloopAnalysisOutcome(
                findings=[],
                failed_files=[],
                batch_errors=[],
                log_summary=SloopBatchLogSummary(),
                java_context=None,
                java_rules_loaded=self._java_rules_loaded,
            )

        resolved_root = resolve_clean_path(project_root)
        java_context = await self._resolve_optional_java_context(
            resolved_root, file_paths, bundled_java_bin
        )
        batch_plan = self._build_batch_plan(file_paths, java_context)

        async with self._op_lock:
            await self._drain_or_recycle_orphaned_unlocked()
            rpc, assets = await self._ensure_started_unlocked()
            scope = await self._ensure_scope_and_sync_unlocked(
                rpc, assets, resolved_root, file_paths, java_context=java_context
            )
            return await self._execute_batch_plan_unlocked(
                batch_plan=batch_plan,
                resolved_root=resolved_root,
                scope=scope,
                include_raw=include_raw,
                java_context=java_context,
            )

    async def _execute_batch_plan_unlocked(
        self,
        *,
        batch_plan: list[tuple[list[Path], dict[str, str]]],
        resolved_root: Path,
        scope: _ScopeState,
        include_raw: bool,
        java_context: JavaProjectContext | None,
    ) -> SloopAnalysisOutcome:
        findings: list[SourceFinding] = []
        failed_files: list[str] = []
        batch_errors: list[str] = []
        total_unresolved = 0
        total_parse_err = 0
        total_missing_cp = 0
        sample_warnings: list[str] = []
        window_complete = True

        for batch, java_props in batch_plan:
            (
                batch_findings,
                batch_failed,
                batch_err,
                batch_logs,
            ) = await self._run_batch_with_self_heal(
                batch=batch,
                project_root=resolved_root,
                scope=scope,
                include_raw=include_raw,
                java_props=java_props,
                java_context=java_context,
            )
            findings.extend(batch_findings)
            failed_files.extend(batch_failed)
            if batch_err:
                batch_errors.append(batch_err)
            total_unresolved += batch_logs.unresolved_types_warn_count
            total_parse_err += batch_logs.parse_error_log_count
            total_missing_cp += batch_logs.missing_classpath_warn_count
            window_complete = window_complete and batch_logs.log_window_complete
            for warn in batch_logs.sample_warnings:
                if len(sample_warnings) < 5:
                    sample_warnings.append(warn)
            scope = self._scopes.get(scope.scope_id, scope)

        return SloopAnalysisOutcome(
            findings=findings,
            failed_files=failed_files,
            batch_errors=batch_errors,
            log_summary=SloopBatchLogSummary(
                unresolved_types_warn_count=total_unresolved,
                parse_error_log_count=total_parse_err,
                missing_classpath_warn_count=total_missing_cp,
                log_window_complete=window_complete,
                sample_warnings=tuple(sample_warnings),
            ),
            java_context=java_context,
            java_rules_loaded=self._java_rules_loaded,
        )

    async def analyze_files(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        include_raw: bool = False,
    ) -> tuple[list[SourceFinding], list[str], list[str]]:
        """在串行异步锁保护下同步项目文件快照并按批次执行 analyzeFilesAndTrack

        Returns:
            三元组 (检出列表, 失败文件列表, 批次错误消息列表)。
        """
        outcome = await self.analyze_files_detailed(
            file_paths,
            project_root,
            include_raw=include_raw,
        )
        return outcome.findings, outcome.failed_files, outcome.batch_errors

    async def _send_single_batch_unlocked(
        self,
        *,
        batch: Sequence[Path],
        project_root: Path,
        scope: _ScopeState,
        include_raw: bool,
        java_props: dict[str, str],
        java_context: JavaProjectContext | None,
        collector: _BatchLogCollector,
        on_sent_future: Callable[[asyncio.Future[Any]], None],
    ) -> tuple[list[SourceFinding], list[str], str | None, SloopBatchLogSummary]:
        await self._drain_or_recycle_orphaned_unlocked()
        rpc, assets = await self._ensure_started_unlocked()
        if scope.scope_id not in self._scopes:
            scope = await self._ensure_scope_and_sync_unlocked(
                rpc, assets, project_root, batch, java_context=java_context
            )

        scope.active_java_props = dict(java_props)
        extra_props: dict[str, str] = {}
        if scope.project_config.python_version:
            extra_props["sonar.python.version"] = scope.project_config.python_version
        if java_props:
            extra_props.update(java_props)

        self._active_log_collector = collector
        response = await rpc.send_request(
            "analysis/analyzeFilesAndTrack",
            {
                "configurationScopeId": scope.scope_id,
                "analysisId": str(uuid.uuid4()),
                "filesToAnalyze": [to_file_uri(p) for p in batch],
                "extraProperties": extra_props,
                "shouldFetchServerIssues": False,
            },
            timeout_ms=self._config.analysis.rpc_timeout_ms,
            on_sent_future=on_sent_future,
        )
        findings, failed, err = _parse_analyze_response(response, include_raw=include_raw)
        return (
            findings,
            failed,
            err,
            SloopBatchLogSummary(
                unresolved_types_warn_count=collector.unresolved_types_warn_count,
                parse_error_log_count=collector.parse_error_log_count,
                missing_classpath_warn_count=collector.missing_classpath_warn_count,
                log_window_complete=True,
                sample_warnings=tuple(collector.sample_warnings),
            ),
        )

    async def _handle_batch_rpc_error_unlocked(
        self,
        exc: CodeQualityMcpError,
        *,
        attempt: int,
        batch: Sequence[Path],
    ) -> tuple[list[SourceFinding], list[str], str | None, SloopBatchLogSummary] | None:
        recoverable = exc.code in {ErrorCode.SLOOP_CRASHED, ErrorCode.SLOOP_RPC_TIMEOUT}
        if attempt == 0 and recoverable:
            logger.warning("SLOOP 批次分析触发可恢复异常 (%s)，正在自动重建进程重试", exc.code)
            await self._shutdown_unlocked()
            return None
        # 最终 RPC 超时必须立即回收脏 JVM 实例，防止在途远端任务污染下一批日志通道
        if exc.code == ErrorCode.SLOOP_RPC_TIMEOUT:
            await self._shutdown_unlocked()
        return (
            [],
            [str(p) for p in batch],
            f"{exc.code}: {exc.message}",
            SloopBatchLogSummary(log_window_complete=False),
        )

    async def _run_batch_with_self_heal(
        self,
        *,
        batch: Sequence[Path],
        project_root: Path,
        scope: _ScopeState,
        include_raw: bool,
        java_props: dict[str, str],
        java_context: JavaProjectContext | None,
    ) -> tuple[list[SourceFinding], list[str], str | None, SloopBatchLogSummary]:
        for attempt in range(2):
            collector = _BatchLogCollector()
            sent_future: asyncio.Future[Any] | None = None

            def _record_sent(fut: asyncio.Future[Any]) -> None:
                nonlocal sent_future
                sent_future = fut

            try:
                return await self._send_single_batch_unlocked(
                    batch=batch,
                    project_root=project_root,
                    scope=scope,
                    include_raw=include_raw,
                    java_props=java_props,
                    java_context=java_context,
                    collector=collector,
                    on_sent_future=_record_sent,
                )
            except asyncio.CancelledError:
                if sent_future is not None and not sent_future.done():
                    self._orphaned_inflight_future = sent_future
                raise
            except CodeQualityMcpError as exc:
                err_outcome = await self._handle_batch_rpc_error_unlocked(
                    exc, attempt=attempt, batch=batch
                )
                if err_outcome is not None:
                    return err_outcome
            finally:
                self._active_log_collector = None
        return (
            [],
            [str(p) for p in batch],
            "SLOOP 批次重试失败",
            SloopBatchLogSummary(log_window_complete=False),
        )

    async def explain_rule(self, rule_key: str) -> RuleExplanation | None:
        """调用 SLOOP rule/getStandaloneRuleDetails 查询离线规则说明"""
        async with self._op_lock:
            rpc, _ = await self._ensure_started_unlocked()
            try:
                resp = await rpc.send_request(
                    "rule/getStandaloneRuleDetails",
                    {"ruleKey": rule_key},
                    timeout_ms=self._config.analysis.rpc_timeout_ms,
                )
            except CodeQualityMcpError:
                return None
            if not isinstance(resp, dict):
                return None
            return map_rule_description_response(rule_key, resp)

    async def list_standalone_rule_keys(self) -> set[str]:
        """获取当前 SLOOP 已加载插件暴露的全部 Standalone 规则编号集合"""
        async with self._op_lock:
            rpc, _ = await self._ensure_started_unlocked()
            resp = await rpc.send_request(
                "rule/listAllStandaloneRulesDefinitions",
                {},
                timeout_ms=self._config.analysis.rpc_timeout_ms,
            )
            if not isinstance(resp, dict):
                return set()
            by_key = resp.get("rulesByKey")
            return set(by_key.keys()) if isinstance(by_key, dict) else set()

    async def update_standalone_rules(self, config: AppConfig) -> None:
        """动态热更新当前运行中 SLOOP 的规则开关与参数，无需重启 JVM"""
        async with self._op_lock:
            self._config = config
            if self.is_running and self._rpc is not None:
                await self._rpc.send_notification(
                    "rule/updateStandaloneRulesConfiguration",
                    {"ruleConfigByKey": build_standalone_rule_config(config.rules)},
                )

    async def clear_cache(
        self,
        project_root: Path | None = None,
        *,
        restart_engine: bool = False,
    ) -> dict[str, Any]:
        """清理单个项目的 Scope 缓存与 Java classpath 缓存，或平滑重启整个 SLOOP 引擎"""
        cleared_java = clear_java_classpath_cache(self._config.paths.cache_dir, project_root)
        async with self._op_lock:
            if restart_engine or project_root is None:
                was_running = self.is_running
                await self._shutdown_unlocked()
                return {
                    "backend": "sonar",
                    "restartedEngine": was_running,
                    "clearedScopes": "all",
                    "clearedJavaClasspathCaches": cleared_java,
                }

            scope_id = make_scope_id(project_root)
            removed = self._scopes.pop(scope_id, None) is not None
            if removed and self.is_running and self._rpc is not None:
                with contextlib.suppress(CodeQualityMcpError):
                    await self._rpc.send_notification(
                        "configuration/didRemoveConfigurationScope",
                        {"id": scope_id},
                    )
            return {
                "backend": "sonar",
                "clearedScopeId": scope_id,
                "removed": removed,
                "clearedJavaClasspathCaches": cleared_java,
            }

    async def close(self) -> None:
        """优雅关闭 SLOOP 子进程并释放全部关联资源"""
        async with self._op_lock:
            await self._shutdown_unlocked()

    async def _shutdown_unlocked(self) -> None:
        self._scopes.clear()
        self._loaded_generation = None
        self._active_log_collector = None
        self._java_rules_loaded = 0

        rpc = self._rpc
        self._rpc = None
        proc = self._proc
        self._proc = None
        try:
            if rpc is not None:
                if not rpc.is_closed:
                    with contextlib.suppress(Exception):
                        await rpc.send_request("shutdown", None, timeout_ms=2000)
                await rpc.close()
            await _terminate_subprocess_gracefully(proc)
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
            raise
        finally:
            self._orphaned_inflight_future = None
            if self._stderr_task is not None and not self._stderr_task.done():
                self._stderr_task.cancel()
            self._stderr_task = None
            self._win_job.close()


def _map_raw_issues(raw_issues: Any, *, include_raw: bool) -> list[SourceFinding]:
    if not isinstance(raw_issues, list):
        return []
    findings: list[SourceFinding] = []
    for issue in raw_issues:
        if isinstance(issue, dict):
            mapped = map_raw_issue_to_finding(issue, include_raw=include_raw)
            if mapped is not None:
                findings.append(mapped)
    return findings


def _parse_analyze_response(
    response: Any,
    *,
    include_raw: bool,
) -> tuple[list[SourceFinding], list[str], str | None]:
    if not isinstance(response, dict):
        return [], [], "SLOOP 返回了非对象格式的分析响应"

    findings = _map_raw_issues(response.get("rawIssues"), include_raw=include_raw)
    raw_failed = response.get("failedAnalysisFiles")
    failed_files = (
        [uri for uri in raw_failed if isinstance(uri, str)] if isinstance(raw_failed, list) else []
    )
    return findings, failed_files, None
