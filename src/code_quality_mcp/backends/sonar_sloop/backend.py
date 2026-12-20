"""Sonar SLOOP 静态分析后端实现、三层能力门控与金丝雀真机冒烟探针"""

from __future__ import annotations

import tempfile
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from code_quality_mcp.backends.base import AnalysisBackend
from code_quality_mcp.backends.sonar_sloop.process import (
    SloopAnalysisOutcome,
    SloopProcessManager,
)
from code_quality_mcp.config import AppConfig, resolve_app_paths
from code_quality_mcp.core.capabilities import (
    CapabilitySnapshot,
    MissingCapabilityItem,
    build_capability_snapshot,
    partition_sonar_files_by_capability,
)
from code_quality_mcp.core.java_project import JavaModuleContext, JavaProjectContext
from code_quality_mcp.core.path_utils import resolve_clean_path, to_file_uri
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.quality.models import BackendExecutionReport, RuleExplanation
from code_quality_mcp.runtime.assets import ResolvedRuntimeAssets, resolve_runtime_assets

_SMOKE_PROBE_CODE = '''"""冒烟验证探针文件"""


def probe_sample(value: int) -> int:
    """触发确定性静态检查告警的内置微型函数"""
    unused_local = 42
    if value == value:
        return 1
    return 0
'''

_JAVA_SMOKE_PROBE_CODE = """public class ProbeSample {
    public int check(int value) {
        if (value == value) {
            return 1;
        }
        return 0;
    }
}
"""

_AssetsCacheKey = tuple[
    str,
    str | None,
    tuple[int, int] | None,
    tuple[tuple[str, int, int], ...],
]


def _build_assets_stat_key(
    runtime_dir: Path,
    explicit_java: Path | None,
) -> _AssetsCacheKey:
    manifest_stat: tuple[int, int] | None = None
    manifest_path = runtime_dir / "manifest.json"
    try:
        st = manifest_path.stat()
        manifest_stat = (st.st_mtime_ns, st.st_size)
    except OSError:
        manifest_stat = None

    plugin_entries: list[tuple[str, int, int]] = []
    plugins_dir = runtime_dir / "plugins"
    try:
        for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name):
            if entry.suffix == ".jar":
                try:
                    pst = entry.stat()
                    plugin_entries.append((entry.name, pst.st_mtime_ns, pst.st_size))
                except OSError:
                    continue
    except OSError:
        pass

    java_key = str(explicit_java) if explicit_java is not None else None
    return (str(runtime_dir), java_key, manifest_stat, tuple(plugin_entries))


def _resolve_touched_java_modules(
    java_files: Sequence[Path],
    java_ctx: JavaProjectContext,
) -> tuple[list[str], set[str]]:
    if not java_ctx.modules:
        return [], set()
    fallback_key = next(iter(java_ctx.modules))
    touched_set: set[str] = set()
    test_touched: set[str] = set()
    for path in java_files:
        resolved = resolve_clean_path(path)
        mod_key = java_ctx.file_to_module.get(resolved)
        if mod_key is None or mod_key not in java_ctx.modules:
            mod_key = fallback_key
        touched_set.add(mod_key)
        if java_ctx.is_test_target(resolved):
            test_touched.add(mod_key)
    touched_keys = sorted(touched_set) if touched_set else sorted(java_ctx.modules)
    return touched_keys, test_touched


def _degraded_build_tool_hint(build_tool: str) -> str:
    if build_tool == "maven":
        return "未检测到有效编译产物，请先在项目执行 'mvn test-compile'"
    if build_tool == "gradle":
        return "未检测到有效编译产物，请先执行 Gradle 编译任务（如 compileJava）"
    return "未检测到有效 .class 编译目录，当前仅以语法与 JDK 标准库模式分析"


def _build_java_hint(
    *,
    analysis_mode: str,
    semantic_verification: str,
    java_ctx: JavaProjectContext,
    touched_modules: Sequence[JavaModuleContext],
    unresolved_count: int,
    parse_error_count: int,
    scope_truncated: bool = False,
    omitted_file_count: int = 0,
) -> str:
    if analysis_mode == "full_semantic" and semantic_verification == "verified":
        return "完整字节码与依赖语义分析已通过六项核验条件"

    reasons: list[str] = []
    if java_ctx.build_discovery_error:
        reasons.append(java_ctx.build_discovery_error)
    if scope_truncated:
        reasons.append(
            f"本次请求存在目标范围截断（遗漏 {omitted_file_count} 个文件），"
            "无法授予请求级完整语义 verified"
        )
    if analysis_mode == "degraded_syntax_and_jdk":
        reasons.append(_degraded_build_tool_hint(java_ctx.build_tool))

    if java_ctx.freshness.stale_files:
        reasons.append(
            f"检测到 {len(java_ctx.freshness.stale_files)} 个源码文件晚于对应字节码，请重新编译"
        )
    if java_ctx.freshness.uncertain_files:
        reasons.append(
            f"有 {len(java_ctx.freshness.uncertain_files)} 个文件无法定位对应 .class 字节码"
        )

    if java_ctx.build_tool == "maven" and not java_ctx.is_trusted:
        reasons.append(
            "当前项目尚未授权执行离线 Maven 依赖导出，"
            f"如需完整语义分析请执行 'code-quality-mcp trust add {java_ctx.build_root}'"
        )

    dep_errors = [m.classpath_error for m in touched_modules if m.classpath_error]
    if dep_errors:
        reasons.append(f"依赖导出未完全成功: {dep_errors[0]}")

    if unresolved_count > 0:
        reasons.append(f"SLOOP 报告 {unresolved_count} 次未解析类型/导入告警")
    if parse_error_count > 0:
        reasons.append(f"SLOOP 报告 {parse_error_count} 次源码解析错误")

    return "；".join(reasons) if reasons else "部分语义条件未完全满足，当前以降级语义模式输出"


def _build_java_context_metadata(
    *,
    java_files: Sequence[Path],
    java_ctx: JavaProjectContext,
    outcome: SloopAnalysisOutcome,
    missing_items: tuple[MissingCapabilityItem, ...],
    scope_truncated: bool = False,
    omitted_file_count: int = 0,
) -> dict[str, Any]:
    touched_keys, test_touched = _resolve_touched_java_modules(java_files, java_ctx)
    touched_modules = [java_ctx.modules[k] for k in touched_keys]
    compiled_keys = [
        m.module_rel_path for m in touched_modules if bool(m.main_binaries or m.test_binaries)
    ]
    any_binaries = bool(compiled_keys)

    valid_dep_states = {"resolved_non_empty", "resolved_empty"}
    all_deps_complete = bool(touched_modules) and all(
        m.dependencies_status in valid_dep_states
        and (
            m.module_rel_path not in test_touched or m.test_dependencies_status in valid_dep_states
        )
        for m in touched_modules
    )

    logs = outcome.log_summary
    all_six_verified = (
        outcome.java_rules_loaded > 0
        and java_ctx.build_discovery_error is None
        and not outcome.failed_files
        and not outcome.batch_errors
        and not missing_items
        and not scope_truncated
        and java_ctx.freshness.is_clean
        and all_deps_complete
        and logs.unresolved_types_warn_count == 0
        and logs.parse_error_log_count == 0
        and logs.missing_classpath_warn_count == 0
        and logs.log_window_complete
    )

    if logs.unresolved_types_warn_count > 0:
        semantic_verification = "unresolved_types_detected"
    elif all_six_verified:
        semantic_verification = "verified"
    else:
        semantic_verification = "unverified"

    if not any_binaries:
        analysis_mode = "degraded_syntax_and_jdk"
    elif semantic_verification == "verified":
        analysis_mode = "full_semantic"
    else:
        analysis_mode = "partial_binaries_only"

    sources_sorted = sorted({m.java_source for m in touched_modules})
    jdk_warning: str | None = None
    if java_ctx.jdk_version_mismatch:
        jdk_warning = (
            f"当前分析使用 JDK {java_ctx.jdk_major}（来源: {java_ctx.jdk_source}），"
            f"与项目声明的 Java 源码版本 ({', '.join(sources_sorted)}) 不一致；"
            "semanticVerification=verified 仅表示满足本轮六项验证条件，不代表目标 JDK 类库完全一致"
        )

    unique_compile_libs = {p for m in touched_modules for p in m.compile_libraries}
    unique_test_libs = {p for m in touched_modules for p in m.test_libraries}

    hint = _build_java_hint(
        analysis_mode=analysis_mode,
        semantic_verification=semantic_verification,
        java_ctx=java_ctx,
        touched_modules=touched_modules,
        unresolved_count=logs.unresolved_types_warn_count,
        parse_error_count=logs.parse_error_log_count,
        scope_truncated=scope_truncated,
        omitted_file_count=omitted_file_count,
    )

    return {
        "buildTool": java_ctx.build_tool,
        "buildRoot": str(java_ctx.build_root),
        "buildDiscoveryError": java_ctx.build_discovery_error,
        "trusted": java_ctx.is_trusted,
        "analysisMode": analysis_mode,
        "semanticVerification": semantic_verification,
        "scopeTruncated": scope_truncated,
        "omittedFileCount": omitted_file_count,
        "javaSources": sources_sorted,
        "jdkSource": java_ctx.jdk_source,
        "jdkMajor": java_ctx.jdk_major,
        "jdkVersionMismatch": java_ctx.jdk_version_mismatch,
        "jdkLibraryWarning": jdk_warning,
        "mavenSettingsSource": java_ctx.maven_settings_source,
        "targetModules": touched_keys,
        "compiledModules": compiled_keys,
        "moduleDependencies": {
            m.module_rel_path: {
                "compile": m.dependencies_status,
                "test": m.test_dependencies_status,
                "cacheHit": m.classpath_cache_hit,
                "compileLibrariesCount": len(m.compile_libraries),
                "testLibrariesCount": len(m.test_libraries),
                "error": m.classpath_error,
            }
            for m in touched_modules
        },
        "librariesCount": len(unique_compile_libs),
        "testLibrariesCount": len(unique_test_libs),
        "staleFiles": list(java_ctx.freshness.stale_files[:20]),
        "uncertainBytecodeFiles": list(java_ctx.freshness.uncertain_files[:20]),
        "unresolvedTypesWarnCount": logs.unresolved_types_warn_count,
        "parseErrorLogCount": logs.parse_error_log_count,
        "missingClasspathWarnCount": logs.missing_classpath_warn_count,
        "logWindowComplete": logs.log_window_complete,
        "javaRulesLoaded": outcome.java_rules_loaded,
        "hint": hint,
    }


class SonarSloopBackend(AnalysisBackend):
    """对接 SloopProcessManager 的统一静态分析后端封装"""

    def __init__(self, manager: SloopProcessManager, config: AppConfig) -> None:
        """初始化 Sonar 后端

        Args:
            manager: 进程级 SLOOP 生命周期管理器单例。
            config: 全局应用配置对象。
        """
        self._manager = manager
        self._config = config
        self._assets_cache_key: _AssetsCacheKey | None = None
        self._cached_assets: ResolvedRuntimeAssets | None = None

    @property
    def name(self) -> str:
        """后端标识名"""
        return "sonar"

    @property
    def manager(self) -> SloopProcessManager:
        """关联的底层进程管理器实例"""
        return self._manager

    def _try_resolve_assets(self) -> ResolvedRuntimeAssets | None:
        runtime_dir = self._config.effective_runtime_dir
        explicit_java = self._config.effective_java_bin
        stat_key = _build_assets_stat_key(runtime_dir, explicit_java)
        if stat_key == self._assets_cache_key and self._cached_assets is not None:
            return self._cached_assets
        try:
            resolved = resolve_runtime_assets(
                runtime_dir,
                explicit_java=explicit_java,
            )
            self._assets_cache_key = stat_key
            self._cached_assets = resolved
            return resolved
        except CodeQualityMcpError:
            self._assets_cache_key = None
            self._cached_assets = None
            return None

    def get_capability_snapshot(self) -> CapabilitySnapshot:
        """基于当前运行时资产与语言配置生成统一的三层能力快照"""
        return build_capability_snapshot(self._config, self._try_resolve_assets())

    def supported_extensions(self) -> set[str]:
        """返回工具认识的全部静态分析文件扩展名集合（交由执行层按有效能力裁定）"""
        return set(self.get_capability_snapshot().known_extensions)

    def supported_filenames(self) -> set[str]:
        """返回工具认识的全部特殊文件名集合"""
        return set(self.get_capability_snapshot().known_filenames)

    async def analyze_files(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        include_raw: bool = False,
        scope_truncated: bool = False,
        omitted_file_count: int = 0,
    ) -> BackendExecutionReport:
        """按有效能力分区文件，调用 SLOOP 分析并生成含 Java 语义上下文的执行报告"""
        started = time.perf_counter()
        assets = self._try_resolve_assets()
        snapshot = build_capability_snapshot(self._config, assets)
        runnable, missing_items = partition_sonar_files_by_capability(file_paths, snapshot)
        skipped_count = sum(item.skipped_file_count for item in missing_items)

        if not runnable and missing_items:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return BackendExecutionReport(
                backend=self.name,
                status="capability_missing",
                duration_ms=elapsed_ms,
                analyzed_file_count=0,
                skipped_file_count=skipped_count,
                batch_errors=tuple(item.hint for item in missing_items),
                metadata={"missingCapabilities": [item.to_dict() for item in missing_items]},
            )

        if not runnable:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return BackendExecutionReport(
                backend=self.name,
                status="ok",
                duration_ms=elapsed_ms,
                analyzed_file_count=0,
            )

        outcome = await self._manager.analyze_files_detailed(
            runnable,
            project_root,
            include_raw=include_raw,
            bundled_java_bin=assets.java_bin if assets is not None else None,
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        status = "ok"
        if (
            outcome.batch_errors
            and not outcome.findings
            and len(outcome.failed_files) >= len(runnable)
        ):
            status = "error"
        elif outcome.batch_errors or outcome.failed_files or missing_items:
            status = "partial_success"

        metadata: dict[str, Any] = {}
        if missing_items:
            metadata["missingCapabilities"] = [item.to_dict() for item in missing_items]

        runnable_java = [p for p in runnable if p.suffix.lower() == ".java"]
        if runnable_java and outcome.java_context is not None:
            metadata["javaContext"] = _build_java_context_metadata(
                java_files=runnable_java,
                java_ctx=outcome.java_context,
                outcome=outcome,
                missing_items=missing_items,
                scope_truncated=scope_truncated,
                omitted_file_count=omitted_file_count,
            )

        failed_tokens = set(outcome.failed_files)
        succeeded_runnable = [
            p
            for p in runnable
            if str(p) not in failed_tokens
            and p.as_posix() not in failed_tokens
            and to_file_uri(p) not in failed_tokens
        ]
        return BackendExecutionReport(
            backend=self.name,
            status=status,
            duration_ms=elapsed_ms,
            analyzed_file_count=len(succeeded_runnable),
            skipped_file_count=skipped_count,
            analyzed_files=tuple(p.as_posix() for p in succeeded_runnable),
            findings=tuple(outcome.findings),
            failed_files=tuple(outcome.failed_files),
            batch_errors=tuple(outcome.batch_errors),
            metadata=metadata,
        )

    async def explain_rule(self, rule_key: str) -> RuleExplanation | None:
        """查询 Sonar 规则说明（忽略 docstring:/javadoc: 前缀避免无谓唤醒 JVM）"""
        if rule_key.startswith(("docstring:", "javadoc:")):
            return None
        return await self._manager.explain_rule(rule_key)

    async def clear_cache(
        self,
        project_root: Path | None = None,
        *,
        restart_engine: bool = False,
    ) -> dict[str, object]:
        """清理指定项目 Scope 缓存、资产快照缓存或平滑重启 SLOOP 引擎"""
        self._assets_cache_key = None
        self._cached_assets = None
        return await self._manager.clear_cache(project_root, restart_engine=restart_engine)

    async def close(self) -> None:
        """关闭底层 SLOOP 进程"""
        await self._manager.close()


def _assert_expected_plugin_rules(
    installed_keys: set[str],
    loaded_keys: Iterable[str],
) -> None:
    keys = list(loaded_keys)
    if "python" in installed_keys and not any(k.startswith("python:") for k in keys):
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
            "SLOOP 未能加载任何 python:* 规则，插件可能与当前引擎版本不兼容",
        )
    if "java" in installed_keys and not any(k.startswith("java:") for k in keys):
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
            "已安装 sonar-java-plugin 但引擎未能加载任何 java:* 规则",
        )
    if "text" in installed_keys and not any(k.startswith(("secrets:", "text:")) for k in keys):
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
            "已安装 sonar-text-plugin 但引擎未能加载任何 secrets:*/text:* 规则",
        )


async def _run_java_smoke_check(
    mgr: SloopProcessManager,
    proj_root: Path,
) -> tuple[int, list[str]]:
    java_probe = proj_root / "ProbeSample.java"
    java_probe.write_text(_JAVA_SMOKE_PROBE_CODE, encoding="utf-8")
    started = time.perf_counter()
    java_findings, _, java_errs = await mgr.analyze_files([java_probe], proj_root)
    java_ms = int((time.perf_counter() - started) * 1000)
    if java_errs:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
            f"Java 冒烟分析报错: {'; '.join(java_errs)}",
        )
    java_rules = sorted({f.rule_id for f in java_findings if f.rule_id.startswith("java:")})
    if not java_rules:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
            "Java 内置缺陷探针未检出任何 java:* 规则，Java 分析器未正常生效",
        )
    return java_ms, java_rules


async def run_sloop_smoke_probe(
    assets: ResolvedRuntimeAssets,
    *,
    custom_file: Path | None = None,
) -> dict[str, Any]:
    """针对指定运行时资产拉起隔离临时 SLOOP 进程执行端到端真机冒烟验证

    同时供 `doctor` 诊断与 `runtime update` 金丝雀门禁调用：
    1. 验证 JVM 启动与 initialize 握手成功；
    2. 验证全部已安装插件（python、java、text）的规则定义均被引擎正常加载；
    3. 验证冷分析、二次热分析以及 Java 内置探针均能正常返回预期规则检出。

    Args:
        assets: 待验证的运行时资产对象。
        custom_file: 可选的用户指定测试文件；未提供时使用内置微型探针代码。

    Returns:
        包含冷启动耗时、热分析耗时、已加载规则数及检出规则列表的冒烟报告。

    Raises:
        CodeQualityMcpError: 当启动失败、插件规则未生效或内置探针零检出时抛出。
    """
    with tempfile.TemporaryDirectory(prefix="cq-smoke-") as tmp_root_str:
        tmp_root = Path(tmp_root_str).resolve()
        isolated_paths = resolve_app_paths(
            runtime_dir_override=assets.runtime_dir,
            config_dir_override=tmp_root / "cfg",
            cache_dir_override=tmp_root / "cache",
        )
        temp_cfg = AppConfig(paths=isolated_paths)
        mgr = SloopProcessManager(temp_cfg, assets_override=assets)

        try:
            t0 = time.perf_counter()
            loaded_keys = await mgr.list_standalone_rule_keys()
            init_and_rules_ms = int((time.perf_counter() - t0) * 1000)

            installed_keys = {p.plugin_key for p in assets.plugins}
            _assert_expected_plugin_rules(installed_keys, loaded_keys)

            if custom_file is not None:
                target_file = custom_file.expanduser().resolve()
                proj_root = target_file.parent
            else:
                proj_root = tmp_root / "sample_proj"
                proj_root.mkdir(parents=True, exist_ok=True)
                if "python" in installed_keys:
                    target_file = proj_root / "probe.py"
                    target_file.write_text(_SMOKE_PROBE_CODE, encoding="utf-8")
                else:
                    target_file = proj_root / "ProbeSample.java"
                    target_file.write_text(_JAVA_SMOKE_PROBE_CODE, encoding="utf-8")

            t_cold = time.perf_counter()
            cold_findings, _, cold_errs = await mgr.analyze_files([target_file], proj_root)
            cold_ms = int((time.perf_counter() - t_cold) * 1000)
            if cold_errs:
                raise CodeQualityMcpError(
                    ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
                    f"冒烟冷分析报错: {'; '.join(cold_errs)}",
                )
            if custom_file is None and not cold_findings:
                raise CodeQualityMcpError(
                    ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
                    "内置缺陷探针未检出任何问题，静态分析器未正常生效",
                )

            t_warm = time.perf_counter()
            warm_findings, _, warm_errs = await mgr.analyze_files([target_file], proj_root)
            warm_ms = int((time.perf_counter() - t_warm) * 1000)
            if warm_errs:
                raise CodeQualityMcpError(
                    ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
                    f"冒烟热分析报错: {'; '.join(warm_errs)}",
                )

            report: dict[str, Any] = {
                "ok": True,
                "initAndLoadRulesMs": init_and_rules_ms,
                "coldAnalysisMs": cold_ms,
                "warmAnalysisMs": warm_ms,
                "loadedRuleCount": len(loaded_keys),
                "detectedRules": sorted({f.rule_id for f in warm_findings}),
            }

            if custom_file is None and "java" in installed_keys and target_file.suffix != ".java":
                java_ms, java_rules = await _run_java_smoke_check(mgr, proj_root)
                report["javaSmokeMs"] = java_ms
                report["javaDetectedRules"] = java_rules

            return report
        finally:
            await mgr.close()
