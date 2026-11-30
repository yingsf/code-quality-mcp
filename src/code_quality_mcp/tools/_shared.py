"""MCP 工具公共上下文解析、动态 Roots 提取与结构化异常包装辅助模块"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context

from code_quality_mcp.core.path_utils import from_file_uri
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode


async def extract_mcp_roots(ctx: Context[Any, Any] | None) -> tuple[Path, ...]:
    """尝试从客户端会话读取动态 MCP roots/list；客户端未实现时安全回退为空元组"""
    if ctx is None:
        return ()
    session = getattr(ctx, "session", None)
    if session is None or not hasattr(session, "list_roots"):
        return ()

    try:
        roots_result = await session.list_roots()
    except Exception:
        return ()

    raw_roots = getattr(roots_result, "roots", None)
    if not isinstance(raw_roots, list):
        return ()

    parsed_paths: list[Path] = []
    for item in raw_roots:
        uri_obj = getattr(item, "uri", None)
        uri_str = str(uri_obj) if uri_obj is not None else ""
        if uri_str.startswith("file://"):
            try:
                parsed_paths.append(from_file_uri(uri_str))
            except CodeQualityMcpError:
                continue
    return tuple(parsed_paths)


def format_error_response(exc: Exception) -> dict[str, Any]:
    """将领域异常或未预期异常转换为结构化的机器可读错误响应字典"""
    if isinstance(exc, CodeQualityMcpError):
        return {"status": "error", **exc.to_dict()}
    return {
        "status": "error",
        "errorCode": str(ErrorCode.INTERNAL_ERROR),
        "message": str(exc),
    }
