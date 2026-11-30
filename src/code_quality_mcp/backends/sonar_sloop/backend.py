"""Sonar SLOOP 静态分析后端实现与金丝雀真机冒烟探针"""

from __future__ import annotations

import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from code_quality_mcp.backends.base import AnalysisBackend
from code_quality_mcp.backends.sonar_sloop.process import SloopProcessManager
from code_quality_mcp.config import AppConfig, resolve_app_paths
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

    @property
    def name(self) -> str:
        """后端标识名"""
        return "sonar"

    @property
    def manager(self) -> SloopProcessManager:
        """关联的底层进程管理器实例"""
        return self._manager

    def _try_resolve_assets(self) -> ResolvedRuntimeAssets | None:
        try:
            return resolve_runtime_assets(
                self._config.effective_runtime_dir,
                explicit_java=self._config.effective_java_bin,
            )
        except CodeQualityMcpError:
            return None

    def supported_extensions(self) -> set[str]:
        """根据当前已安装插件动态返回支持分析的文件扩展名"""
        assets = self._try_resolve_assets()
        if assets is not None:
            return assets.supported_extensions
        return {".py", ".pyi"}

    def supported_filenames(self) -> set[str]:
        """根据当前已安装插件动态返回支持的特殊文件名"""
        assets = self._try_resolve_assets()
        if assets is not None:
            return assets.supported_filenames
        return set()

    async def analyze_files(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        include_raw: bool = False,
    ) -> BackendExecutionReport:
        """调用 SLOOP 分析目标文件并封装批次状态报告"""
        started = time.perf_counter()
        findings, failed_files, batch_errors = await self._manager.analyze_files(
            file_paths,
            project_root,
            include_raw=include_raw,
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        status = "ok"
        if batch_errors and not findings and len(failed_files) >= len(file_paths):
            status = "error"
        elif batch_errors or failed_files:
            status = "partial_success"

        return BackendExecutionReport(
            backend=self.name,
            status=status,
            duration_ms=elapsed_ms,
            analyzed_file_count=len(file_paths),
            findings=tuple(findings),
            failed_files=tuple(failed_files),
            batch_errors=tuple(batch_errors),
        )

    async def explain_rule(self, rule_key: str) -> RuleExplanation | None:
        """查询 Sonar 规则说明（忽略 docstring: 前缀避免无谓唤醒 JVM）"""
        if rule_key.startswith("docstring:"):
            return None
        return await self._manager.explain_rule(rule_key)

    async def clear_cache(
        self,
        project_root: Path | None = None,
        *,
        restart_engine: bool = False,
    ) -> dict[str, object]:
        """清理指定项目 Scope 缓存或平滑重启 SLOOP 引擎"""
        return await self._manager.clear_cache(project_root, restart_engine=restart_engine)

    async def close(self) -> None:
        """关闭底层 SLOOP 进程"""
        await self._manager.close()


async def run_sloop_smoke_probe(
    assets: ResolvedRuntimeAssets,
    *,
    custom_file: Path | None = None,
) -> dict[str, Any]:
    """针对指定运行时资产拉起隔离临时 SLOOP 进程执行端到端真机冒烟验证

    同时供 `doctor` 诊断与 `runtime update` 金丝雀门禁调用：
    1. 验证 JVM 启动与 initialize 握手成功；
    2. 验证全部已安装插件（如 python 与 text）的规则定义均被引擎正常加载；
    3. 验证冷分析与二次热分析均能正常返回预期规则检出。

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

            has_python_rules = any(k.startswith("python:") for k in loaded_keys)
            if not has_python_rules:
                raise CodeQualityMcpError(
                    ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
                    "SLOOP 未能加载任何 python:* 规则，插件可能与当前引擎版本不兼容",
                )

            installed_keys = {p.plugin_key for p in assets.plugins}
            if "text" in installed_keys and not any(
                k.startswith(("secrets:", "text:")) for k in loaded_keys
            ):
                raise CodeQualityMcpError(
                    ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
                    "已安装 sonar-text-plugin 但引擎未能加载任何 secrets:*/text:* 规则",
                )

            if custom_file is not None:
                target_file = custom_file.expanduser().resolve()
                proj_root = target_file.parent
            else:
                proj_root = tmp_root / "sample_proj"
                proj_root.mkdir(parents=True, exist_ok=True)
                target_file = proj_root / "probe.py"
                target_file.write_text(_SMOKE_PROBE_CODE, encoding="utf-8")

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
                    "内置缺陷探针未检出任何问题，Python 分析器未正常生效",
                )

            t_warm = time.perf_counter()
            warm_findings, _, warm_errs = await mgr.analyze_files([target_file], proj_root)
            warm_ms = int((time.perf_counter() - t_warm) * 1000)
            if warm_errs:
                raise CodeQualityMcpError(
                    ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
                    f"冒烟热分析报错: {'; '.join(warm_errs)}",
                )

            return {
                "ok": True,
                "initAndLoadRulesMs": init_and_rules_ms,
                "coldAnalysisMs": cold_ms,
                "warmAnalysisMs": warm_ms,
                "loadedRuleCount": len(loaded_keys),
                "detectedRules": sorted({f.rule_id for f in warm_findings}),
            }
        finally:
            await mgr.close()
