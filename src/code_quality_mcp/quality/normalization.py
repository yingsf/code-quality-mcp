"""路径、行列区间与消息文本的确定性规范化工具"""

from __future__ import annotations

import re

from code_quality_mcp.core.path_utils import resolve_clean_path
from code_quality_mcp.quality.models import UnifiedRange

_TOKEN_RE = re.compile(r"[a-z0-9_\u4e00-\u9fff]+")


def normalize_file_path_str(file_path: str) -> str:
    """将文件路径规范化为稳定的绝对路径字符串"""
    return str(resolve_clean_path(file_path))


def normalize_range(raw_range: UnifiedRange | None) -> UnifiedRange | None:
    """确保区间行列号满足非负单调递增约束；文件级 None 原样保留"""
    if raw_range is None:
        return None
    start_line = max(1, raw_range.start_line)
    start_col = max(1, raw_range.start_column)
    end_line = max(start_line, raw_range.end_line if raw_range.end_line is not None else start_line)
    raw_end_col = raw_range.end_column if raw_range.end_column is not None else start_col
    end_col = max(start_col, raw_end_col) if end_line == start_line else max(1, raw_end_col)
    return UnifiedRange(
        start_line=start_line,
        start_column=start_col,
        end_line=end_line,
        end_column=end_col,
    )


def normalize_message(message: str) -> str:
    """折叠多行与多余空白为紧凑单行问题说明"""
    return " ".join(message.strip().split())


def tokenize_message(message: str) -> frozenset[str]:
    """将消息拆分为小写词元集合用于跨后端相似度计算"""
    return frozenset(_TOKEN_RE.findall(message.lower()))
