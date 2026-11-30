"""全工程统一的机器可读错误码枚举与结构化异常定义

定义运行时管理、SLOOP 引擎通信、文件与工作区安全边界以及 Git 操作的稳定错误码契约。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    """对外暴露的稳定机器可读错误码集合"""

    # 运行时资产与热升级错误
    RUNTIME_JAVA_NOT_FOUND = "RUNTIME_JAVA_NOT_FOUND"
    RUNTIME_JAVA_UNSUPPORTED_VERSION = "RUNTIME_JAVA_UNSUPPORTED_VERSION"
    RUNTIME_SLOOP_NOT_FOUND = "RUNTIME_SLOOP_NOT_FOUND"
    RUNTIME_PLUGIN_NOT_FOUND = "RUNTIME_PLUGIN_NOT_FOUND"
    RUNTIME_DUPLICATE_PLUGIN = "RUNTIME_DUPLICATE_PLUGIN"
    RUNTIME_CHECKSUM_MISMATCH = "RUNTIME_CHECKSUM_MISMATCH"
    RUNTIME_NETWORK_ERROR = "RUNTIME_NETWORK_ERROR"
    RUNTIME_UPDATE_SMOKE_FAILED = "RUNTIME_UPDATE_SMOKE_FAILED"
    RUNTIME_BACKUP_NOT_FOUND = "RUNTIME_BACKUP_NOT_FOUND"
    RUNTIME_INVALID_CONFIG = "RUNTIME_INVALID_CONFIG"
    RUNTIME_UNSUPPORTED_PLATFORM = "RUNTIME_UNSUPPORTED_PLATFORM"

    # SLOOP 引擎与规则查询错误
    SLOOP_START_FAILED = "SLOOP_START_FAILED"
    SLOOP_INIT_FAILED = "SLOOP_INIT_FAILED"
    SLOOP_RPC_TIMEOUT = "SLOOP_RPC_TIMEOUT"
    SLOOP_RPC_ERROR = "SLOOP_RPC_ERROR"
    SLOOP_CRASHED = "SLOOP_CRASHED"
    SLOOP_BAD_RESPONSE = "SLOOP_BAD_RESPONSE"
    RULE_NOT_FOUND = "RULE_NOT_FOUND"

    # 文件与工作区安全边界错误
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    FILE_NOT_REGULAR = "FILE_NOT_REGULAR"
    FILE_TYPE_UNSUPPORTED = "FILE_TYPE_UNSUPPORTED"
    WORKSPACE_VIOLATION = "WORKSPACE_VIOLATION"
    SENSITIVE_PATH_BLOCKED = "SENSITIVE_PATH_BLOCKED"
    SYMLINK_ESCAPE = "SYMLINK_ESCAPE"
    MULTIPLE_PROJECT_ROOTS = "MULTIPLE_PROJECT_ROOTS"
    TOO_MANY_FILES = "TOO_MANY_FILES"

    # Git 与通用错误
    GIT_INVALID_REPOSITORY = "GIT_INVALID_REPOSITORY"
    GIT_INVALID_BASE_REF = "GIT_INVALID_BASE_REF"
    GIT_COMMAND_FAILED = "GIT_COMMAND_FAILED"
    NO_ANALYSIS_BACKEND_AVAILABLE = "NO_ANALYSIS_BACKEND_AVAILABLE"
    ANALYSIS_PARTIAL_FAILURE = "ANALYSIS_PARTIAL_FAILURE"
    BAD_REQUEST = "BAD_REQUEST"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class CodeQualityMcpError(Exception):
    """携带稳定错误码与上下文元信息的基础领域异常"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        """初始化领域异常实例

        Args:
            code: 机器可读的稳定错误码枚举值。
            message: 面向调用方与诊断日志的清晰错误说明。
            details: 可选的结构化附加上下文信息，严禁包含源码正文或敏感凭据。
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}

    def to_dict(self) -> dict[str, Any]:
        """序列化为可安全返回给 MCP 调用方的结构化错误字典

        Returns:
            包含 errorCode、message 及可选 details 的字典。
        """
        payload: dict[str, Any] = {
            "errorCode": str(self.code),
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload
