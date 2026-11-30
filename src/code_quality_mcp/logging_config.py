"""纯标准错误流日志配置模块

MCP stdio 传输模式下 stdout 专用于 JSON-RPC 协议帧，因此所有内部日志必须严格输出至 stderr。
"""

from __future__ import annotations

import logging
import os
import sys

ENV_LOG_LEVEL = "CODE_QUALITY_MCP_LOG_LEVEL"
_VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def configure_stderr_logging(level_override: str | None = None) -> None:
    """配置根包日志处理器并确保仅向 stderr 输出

    多次调用保持幂等，不会重复挂载 StreamHandler。

    Args:
        level_override: 可选的日志级别覆盖字符串；未指定时读取环境变量，默认为 INFO。
    """
    raw_level = (level_override or os.environ.get(ENV_LOG_LEVEL, "INFO")).strip().upper()
    level_name = raw_level if raw_level in _VALID_LEVELS else "INFO"
    level = getattr(logging, level_name, logging.INFO)

    pkg_logger = logging.getLogger("code_quality_mcp")
    pkg_logger.setLevel(level)
    pkg_logger.propagate = False

    if not pkg_logger.handlers:
        handler = logging.StreamHandler(stream=sys.stderr)
        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
        handler.setFormatter(formatter)
        pkg_logger.addHandler(handler)
    else:
        for existing in pkg_logger.handlers:
            existing.setLevel(level)
