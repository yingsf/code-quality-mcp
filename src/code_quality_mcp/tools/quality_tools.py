"""对外暴露的 7 个 code_quality_* MCP 工具核心业务实现"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context

from code_quality_mcp import __version__
from code_quality_mcp.config import load_java_trust_policy, load_project_config
from code_quality_mcp.core.capabilities import build_capability_snapshot, language_list_for_status
from code_quality_mcp.core.git_changes import collect_git_changes, collect_project_files
from code_quality_mcp.core.path_utils import validate_target_files
from code_quality_mcp.core.workspace import validate_workspace_and_project_root
from code_quality_mcp.errors import CodeQualityMcpError
from code_quality_mcp.preflight.arch_review import prepare_architecture_review
from code_quality_mcp.resources.standards import get_all_standards_status
from code_quality_mcp.runtime.assets import resolve_runtime_assets
from code_quality_mcp.runtime.platform_detect import detect_platform
from code_quality_mcp.tools._shared import extract_mcp_roots, format_error_response
from code_quality_mcp.tools.runtime_singleton import RuntimeContainer, get_runtime_container


def build_status_payload(container: RuntimeContainer | None = None) -> dict[str, Any]:
    """构造轻量只读的服务状态摘要（绝不触发 SLOOP JVM 冷启动）"""
    rt = container or get_runtime_container()
    plat = detect_platform()
    runtime_info: dict[str, Any]
    try:
        assets = resolve_runtime_assets(
            rt.config.effective_runtime_dir,
            explicit_java=rt.config.effective_java_bin,
        )
        snapshot = build_capability_snapshot(rt.config, assets)
        runtime_info = {
            "installed": True,
            "runtimeDir": str(assets.runtime_dir),
            "javaBin": str(assets.java_bin),
            "javaMajor": assets.java_major,
            "sloopVersion": assets.sloop_version,
            **language_list_for_status(snapshot),
            "plugins": [p.to_dict() for p in assets.plugins],
        }
    except CodeQualityMcpError as exc:
        snapshot = build_capability_snapshot(rt.config, None)
        runtime_info = {
            "installed": False,
            "runtimeDir": str(rt.config.effective_runtime_dir),
            **language_list_for_status(snapshot),
            "errorCode": str(exc.code),
            "message": exc.message,
        }

    trust_policy = load_java_trust_policy(rt.config.paths.config_file)
    return {
        "status": "ok",
        "version": __version__,
        "platform": plat.platform_key,
        "totalRamMb": plat.total_ram_mb,
        "registeredBackends": list(rt.orchestrator.backend_names),
        "runtime": runtime_info,
        "javaTrust": {
            "trustedProjectCount": len(trust_policy.trusted_projects),
            "trustedProjects": [str(p) for p in trust_policy.trusted_projects],
            "projectPermissions": [p.to_dict() for p in trust_policy.project_permissions],
            "allowWrapper": trust_policy.allow_wrapper,
            "allowOnlineClasspathExport": trust_policy.allow_online_classpath_export,
        },
        "sloopEngine": rt.sloop_manager.status_snapshot(),
        "bundledStandards": get_all_standards_status(),
    }


async def execute_analyze_files(
    file_paths: Sequence[str],
    *,
    project_root: str | None = None,
    backend_mode: str = "auto",
    min_severity: str | None = None,
    errors_only: bool = False,
    max_findings: int = 100,
    include_raw: bool = False,
    ctx: Context[Any, Any] | None = None,
    container: RuntimeContainer | None = None,
) -> dict[str, Any]:
    """校验工作区安全边界后并行分析指定的 1~200 个源文件"""
    try:
        rt = container or get_runtime_container()
        mcp_roots = await extract_mcp_roots(ctx)
        resolved_root = validate_workspace_and_project_root(
            project_root,
            target_files=file_paths,
            explicit_workspace_roots=rt.config.workspace_roots,
            mcp_roots=mcp_roots,
        )
        allowed_exts, allowed_names = rt.orchestrator.allowed_extensions_and_filenames(backend_mode)
        valid_files = validate_target_files(
            file_paths,
            project_root=resolved_root,
            allowed_extensions=allowed_exts,
            allowed_filenames=allowed_names,
            max_files=200,
        )
        result = await rt.orchestrator.analyze_files(
            valid_files,
            resolved_root,
            backend_mode=backend_mode,
            min_severity=min_severity,
            errors_only=errors_only,
            max_findings=max_findings,
            include_raw=include_raw,
        )
        return result.to_dict(include_raw=include_raw)
    except Exception as exc:
        return format_error_response(exc)


async def execute_analyze_git_changes(
    project_root: str,
    *,
    base_ref: str | None = None,
    include_untracked: bool = True,
    backend_mode: str = "auto",
    min_severity: str | None = None,
    errors_only: bool = False,
    max_findings: int = 100,
    ctx: Context[Any, Any] | None = None,
    container: RuntimeContainer | None = None,
) -> dict[str, Any]:
    """采集 Git 工作树或相对基准引用的变更文件并执行多后端质量分析"""
    try:
        rt = container or get_runtime_container()
        mcp_roots = await extract_mcp_roots(ctx)
        resolved_root = validate_workspace_and_project_root(
            project_root,
            explicit_workspace_roots=rt.config.workspace_roots,
            mcp_roots=mcp_roots,
        )
        proj_cfg = load_project_config(resolved_root)
        allowed_exts, allowed_names = rt.orchestrator.allowed_extensions_and_filenames(backend_mode)
        combined_exclusions = (*rt.config.analysis.file_exclusions, *proj_cfg.file_exclusions)

        git_info = await collect_git_changes(
            resolved_root,
            base_ref=base_ref,
            include_untracked=include_untracked,
            allowed_extensions=allowed_exts,
            allowed_filenames=allowed_names,
            exclusions=combined_exclusions,
        )
        total_matched = len(git_info.changed_paths)
        target_files = list(git_info.changed_paths[:200])
        omitted = max(0, total_matched - len(target_files))

        result = await rt.orchestrator.analyze_files(
            target_files,
            resolved_root,
            backend_mode=backend_mode,
            min_severity=min_severity,
            errors_only=errors_only,
            max_findings=max_findings,
            scope_truncated=omitted > 0,
            omitted_file_count=omitted,
        )
        payload = result.to_dict(include_raw=False)
        payload["gitChanges"] = {
            "branch": git_info.branch,
            "headCommit": git_info.head_commit,
            "matchedSupportedFiles": total_matched,
            "selectedFiles": len(target_files),
            "analyzedFiles": result.summary.total_files_analyzed,
            "failedFiles": result.summary.failed_file_count,
            "skippedFiles": result.summary.skipped_file_count,
            "truncated": omitted > 0,
            "omittedFileCount": omitted,
        }
        return payload
    except Exception as exc:
        return format_error_response(exc)


async def execute_analyze_project(
    project_root: str,
    *,
    extensions: Sequence[str] | None = None,
    backend_mode: str = "auto",
    min_severity: str | None = None,
    errors_only: bool = False,
    max_findings: int = 100,
    ctx: Context[Any, Any] | None = None,
    container: RuntimeContainer | None = None,
) -> dict[str, Any]:
    """按批扫描整个项目全部受支持源文件并返回 Top-N 高优问题及全量不截断统计摘要"""
    try:
        rt = container or get_runtime_container()
        mcp_roots = await extract_mcp_roots(ctx)
        resolved_root = validate_workspace_and_project_root(
            project_root,
            explicit_workspace_roots=rt.config.workspace_roots,
            mcp_roots=mcp_roots,
        )
        proj_cfg = load_project_config(resolved_root)
        default_exts, default_names = rt.orchestrator.allowed_extensions_and_filenames(backend_mode)

        if extensions:
            allowed_exts = {
                (ext.lower() if ext.startswith(".") else f".{ext.lower()}")
                for ext in extensions
                if ext.strip()
            }
            allowed_names: set[str] | None = None
        else:
            allowed_exts = default_exts
            allowed_names = default_names

        combined_exclusions = (*rt.config.analysis.file_exclusions, *proj_cfg.file_exclusions)
        all_files = await collect_project_files(
            resolved_root,
            allowed_extensions=allowed_exts,
            allowed_filenames=allowed_names,
            exclusions=combined_exclusions,
            max_file_size_bytes=rt.config.analysis.max_file_size_bytes,
        )
        result = await rt.orchestrator.analyze_files(
            all_files,
            resolved_root,
            backend_mode=backend_mode,
            min_severity=min_severity,
            errors_only=errors_only,
            max_findings=max_findings,
        )
        return result.to_dict(include_raw=False)
    except Exception as exc:
        return format_error_response(exc)


async def execute_explain_rule(
    rule_key: str,
    *,
    container: RuntimeContainer | None = None,
) -> dict[str, Any]:
    """离线查询指定规则（python/java/secrets/docstring/javadoc）原理与示例"""
    try:
        rt = container or get_runtime_container()
        explanation = await rt.orchestrator.explain_rule(rule_key)
        return {"status": "ok", **explanation.to_dict()}
    except Exception as exc:
        return format_error_response(exc)


async def execute_prepare_arch_review(
    project_root: str,
    *,
    mode: str = "review",
    language: str = "auto",
    file_paths: Sequence[str] | None = None,
    base_ref: str | None = None,
    include_spec: bool = False,
    ctx: Context[Any, Any] | None = None,
    container: RuntimeContainer | None = None,
) -> dict[str, Any]:
    """生成 Python / Java 多语言架构代码评审所需的确定性预检证据包（严格隔离注释规则）"""
    try:
        rt = container or get_runtime_container()
        mcp_roots = await extract_mcp_roots(ctx)
        resolved_root = validate_workspace_and_project_root(
            project_root,
            target_files=file_paths,
            explicit_workspace_roots=rt.config.workspace_roots,
            mcp_roots=mcp_roots,
        )
        bundle = await prepare_architecture_review(
            resolved_root,
            mode=mode,
            language=language,
            file_paths=file_paths,
            base_ref=base_ref,
            include_spec=include_spec,
            global_exclusions=rt.config.analysis.file_exclusions,
            sonar_backend=rt.sonar_backend,
        )
        return {"status": "ok", **bundle}
    except Exception as exc:
        return format_error_response(exc)


async def execute_clear_cache(
    *,
    project_root: str | None = None,
    restart_engine: bool = False,
    container: RuntimeContainer | None = None,
) -> dict[str, Any]:
    """清理指定项目的文件快照与 Java classpath 缓存，或平滑重启 SLOOP 重新加载配置与插件"""
    try:
        rt = container or get_runtime_container()
        resolved_proj = Path(project_root).expanduser().resolve() if project_root else None
        if restart_engine or resolved_proj is None:
            fresh_cfg = rt.reload_config()
            await rt.sloop_manager.update_standalone_rules(fresh_cfg)
        backend_results = await rt.orchestrator.clear_cache(
            resolved_proj,
            restart_engine=restart_engine,
        )
        return {
            "status": "ok",
            "backends": backend_results,
        }
    except Exception as exc:
        return format_error_response(exc)
