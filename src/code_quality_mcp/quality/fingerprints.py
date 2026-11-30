"""确定性问题指纹 ID 生成模块"""

from __future__ import annotations

import hashlib
from pathlib import Path

from code_quality_mcp.quality.models import UnifiedRange


def compute_finding_id(
    *,
    file_path: str,
    project_root: Path,
    rule_ids: tuple[str, ...],
    finding_range: UnifiedRange | None,
    anchor_hash: str,
) -> str:
    """计算与本机绝对目录位置解耦的稳定 SHA-256 问题 ID

    Args:
        file_path: 规范化后的文件绝对路径字符串。
        project_root: 规范化后的项目根目录。
        rule_ids: 排序后的规则编号元组。
        finding_range: 归一化后的源码区间；文件级问题为 None。
        anchor_hash: 局部 3 行代码归一化锚点摘要。

    Returns:
        长度为 24 的十六进制稳定指纹字符串。
    """
    try:
        rel = Path(file_path).relative_to(project_root).as_posix()
    except ValueError:
        rel = Path(file_path).name

    line_part = str(finding_range.start_line) if finding_range is not None else "0"
    col_part = str(finding_range.start_column) if finding_range is not None else "0"
    canonical = "|".join(
        [
            rel,
            ",".join(sorted(rule_ids)),
            line_part,
            col_part,
            anchor_hash,
        ]
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
