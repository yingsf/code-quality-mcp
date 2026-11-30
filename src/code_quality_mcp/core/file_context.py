"""局部代码行锚点哈希计算工具

仅读取问题所在行及其上下相邻最多各 1 行计算不可逆 SHA-256 摘要，
用于跨后端去重与稳定指纹生成，绝不将源码原文写入日志或对外返回。
"""

from __future__ import annotations

import hashlib
from pathlib import Path


def compute_context_anchor_hash(
    file_path: Path,
    target_line: int | None,
    *,
    line_cache: dict[Path, list[str]] | None = None,
) -> str:
    """计算目标行上下共最多 3 行归一化空白后的 SHA-256 锚点摘要

    Args:
        file_path: 目标源文件路径。
        target_line: 1-based 目标行号；为 None（文件级问题）时返回固定文件级标记哈希。
        line_cache: 可选的单次分析周期行缓存字典，避免同一文件多条问题重复读取磁盘。

    Returns:
        十六进制 SHA-256 摘要前 16 位字符串；读取失败时返回空字符串。
    """
    if target_line is None or target_line < 1:
        return hashlib.sha256(b"<file-level>").hexdigest()[:16]

    lines: list[str] | None = line_cache.get(file_path) if line_cache is not None else None
    if lines is None:
        try:
            lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        if line_cache is not None:
            line_cache[file_path] = lines

    if not lines:
        return ""

    idx = min(len(lines) - 1, target_line - 1)
    start = max(0, idx - 1)
    end = min(len(lines), idx + 2)
    normalized_slice = "\n".join(" ".join(line.split()) for line in lines[start:end])
    return hashlib.sha256(normalized_slice.encode("utf-8")).hexdigest()[:16]
