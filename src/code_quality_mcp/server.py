"""MCP 服务装配、生命周期管理与 7 个 MCP 工具注册入口"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import Context, MCPServer

from code_quality_mcp.logging_config import configure_stderr_logging
from code_quality_mcp.tools.quality_tools import (
    build_status_payload,
    execute_analyze_files,
    execute_analyze_git_changes,
    execute_analyze_project,
    execute_clear_cache,
    execute_explain_rule,
    execute_prepare_arch_review,
)
from code_quality_mcp.tools.runtime_singleton import (
    get_runtime_container,
    shutdown_runtime_container,
)


@asynccontextmanager
async def _server_lifespan(_app: MCPServer[Any]) -> AsyncIterator[None]:
    """管理 MCP Server 进程生命周期，退出时确定性关闭底层 SLOOP JVM 子进程"""
    configure_stderr_logging()
    get_runtime_container()
    try:
        yield
    finally:
        await shutdown_runtime_container()


def create_mcp_server() -> MCPServer[Any]:
    """构建并注册全部 7 个代码质量与架构预检 MCP 工具"""
    mcp = MCPServer("code-quality", lifespan=_server_lifespan)

    @mcp.tool()
    async def code_quality_status() -> dict[str, Any]:
        """查询本地运行时、已安装/实际启用语言、Java 信任授权及内置四册规范状态（不触发 JVM 冷启动）

        Returns:
            包含平台架构、运行时三层能力快照、Java 信任状态、已注册后端及内置规范哈希的状态字典。
        """
        return build_status_payload()

    @mcp.tool()
    async def code_quality_analyze_files(
        file_paths: list[str],
        project_root: str | None = None,
        backend_mode: str = "auto",
        min_severity: str | None = None,
        errors_only: bool = False,
        max_findings: int = 100,
        include_raw: bool = False,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        """并行运行本地 Sonar 与中文注释规范引擎（D001~D007 / J001~J007）检查指定文件

        Args:
            file_paths: 待分析的 1~200 个文件路径列表（绝对路径或相对 project_root 路径）。
            project_root: 所属项目根目录；未传时自动从文件向上定位聚合根或仓库根。
            backend_mode: 分析后端选择，支持 auto（默认全部）、sonar、docstring 或 javadoc。
            min_severity: 可选最低严重度过滤（INFO/MINOR/MAJOR/CRITICAL/BLOCKER）。
            errors_only: 为 True 时仅返回 CRITICAL 与 BLOCKER 级别问题。
            max_findings: 返回明细列表的最大条数上限，默认为 100。
            include_raw: 调试开关，为 True 时附带底层原始字典，默认为 False。

        Returns:
            含精简问题列表、Java 语义上下文及不截断全量统计 summary 的分析报告。
        """
        return await execute_analyze_files(
            file_paths,
            project_root=project_root,
            backend_mode=backend_mode,
            min_severity=min_severity,
            errors_only=errors_only,
            max_findings=max_findings,
            include_raw=include_raw,
            ctx=ctx,
        )

    @mcp.tool()
    async def code_quality_analyze_git_changes(
        project_root: str,
        base_ref: str | None = None,
        include_untracked: bool = True,
        backend_mode: str = "auto",
        min_severity: str | None = None,
        errors_only: bool = False,
        max_findings: int = 100,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        """自动采集 Git 工作树改动（暂存、未暂存、新建未跟踪及相对基准分支增量）并执行质量扫描

        Args:
            project_root: 目标 Git 仓库的项目根目录绝对路径。
            base_ref: 可选的 Git 对比基准引用（如 main、HEAD~1）。
            include_untracked: 是否纳入新建未跟踪源文件，默认为 True。
            backend_mode: 分析后端选择，支持 auto、sonar、docstring 或 javadoc。
            min_severity: 可选最低严重度阈值。
            errors_only: 为 True 时仅返回 CRITICAL 与 BLOCKER 问题。
            max_findings: 返回明细条数上限，默认为 100。

        Returns:
            包含 Git 变更范围摘要（含截断标识）、问题明细及统计 summary 的结果。
        """
        return await execute_analyze_git_changes(
            project_root,
            base_ref=base_ref,
            include_untracked=include_untracked,
            backend_mode=backend_mode,
            min_severity=min_severity,
            errors_only=errors_only,
            max_findings=max_findings,
            ctx=ctx,
        )

    @mcp.tool()
    async def code_quality_analyze_project(
        project_root: str,
        extensions: list[str] | None = None,
        backend_mode: str = "auto",
        min_severity: str | None = None,
        errors_only: bool = False,
        max_findings: int = 100,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        """分批扫描整个项目全部受支持源文件，返回最高优先级 Top-N 明细与全仓统计摘要

        Args:
            project_root: 目标项目根目录绝对路径。
            extensions: 可选的限定扩展名列表（如 [".py"] 或 [".java"]）；不传时自动覆盖。
            backend_mode: 分析后端选择，支持 auto、sonar、docstring 或 javadoc。
            min_severity: 可选最低严重度阈值。
            errors_only: 为 True 时仅返回 CRITICAL 与 BLOCKER 问题。
            max_findings: 明细列表截断条数上限，默认为 100（summary 始终反映全仓真实总量）。

        Returns:
            包含 Top-N 问题明细与全仓严重度/高频规则/高频文件分布摘要的结果字典。
        """
        return await execute_analyze_project(
            project_root,
            extensions=extensions,
            backend_mode=backend_mode,
            min_severity=min_severity,
            errors_only=errors_only,
            max_findings=max_findings,
            ctx=ctx,
        )

    @mcp.tool()
    async def code_quality_explain_rule(rule_key: str) -> dict[str, Any]:
        """离线查询单条规则（python:*、java:*、secrets:*、docstring:D00x、javadoc:J00x）的原理与正反代码示例

        Args:
            rule_key: 完整规则编号字符串。

        Returns:
            包含规则标题、严重度、类别及清洗后 Markdown 说明与代码示例的结构化字典。
        """
        return await execute_explain_rule(rule_key)

    @mcp.tool()
    async def code_quality_prepare_arch_review(
        project_root: str,
        mode: str = "review",
        language: str = "auto",
        file_paths: list[str] | None = None,
        base_ref: str | None = None,
        include_spec: bool = False,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        """生成 Python / Java 多语言架构代码评审确定性预检证据包

        Args:
            project_root: 待审查项目的根目录绝对路径。
            mode: 审查模式，支持 review、gate、scout、rereview、audit。
            language: 目标语言过滤，支持 auto、python、java、all（默认 auto 自动识别）。
            file_paths: 可选显式文件范围（最多 200 个，超限报错）；不传时自动采集变更或全仓文件。
            base_ref: 可选的 Git 对比基准（如 main、HEAD~1）。
            include_spec: 为 True 时附带对应语言架构评审规范正文；已加载本地 Skill 时保持 False。

        Returns:
            包含 scopeCoverage、gitScope、architectureMap、riskCues 与架构级 Sonar 问题的预检字典。
        """
        return await execute_prepare_arch_review(
            project_root,
            mode=mode,
            language=language,
            file_paths=file_paths,
            base_ref=base_ref,
            include_spec=include_spec,
            ctx=ctx,
        )

    @mcp.tool()
    async def code_quality_clear_cache(
        project_root: str | None = None,
        restart_engine: bool = False,
    ) -> dict[str, Any]:
        """清除指定项目的文件快照与 Java classpath 缓存，或平滑重启 SLOOP 使最新配置与热更新插件生效

        Args:
            project_root: 可选的目标项目根目录；不传时重启引擎并清空全部缓存。
            restart_engine: 是否强制重启底层 SLOOP JVM 进程。

        Returns:
            各分析后端的缓存清理与重启执行结果。
        """
        return await execute_clear_cache(
            project_root=project_root,
            restart_engine=restart_engine,
        )

    return mcp


def run_stdio_server() -> None:
    """以标准 stdio 传输模式启动 MCP 服务"""
    configure_stderr_logging()
    server = create_mcp_server()
    server.run(transport="stdio")
