"""跨后端 6 维确定性聚类去重引擎（含同源不同规则防误合并硬约束）

严格保证同一引擎（source 相同）报出的不同 ruleId 绝不被合并；
仅在完全相同的重复上报，或多后端对同一行同一问题并发告警时执行 complete-link 聚类合并。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from code_quality_mcp.core.file_context import compute_context_anchor_hash
from code_quality_mcp.quality.categorization import categorize_finding
from code_quality_mcp.quality.fingerprints import compute_finding_id
from code_quality_mcp.quality.models import SourceFinding, UnifiedFinding, UnifiedRange
from code_quality_mcp.quality.normalization import (
    normalize_file_path_str,
    normalize_message,
    normalize_range,
    tokenize_message,
)
from code_quality_mcp.quality.severity import normalize_severity, severity_rank


@dataclass(frozen=True, slots=True)
class _PreparedItem:
    raw_item: SourceFinding
    file_path: str
    norm_range: UnifiedRange | None
    severity: str
    category: str
    message: str
    tokens: frozenset[str]
    anchor_hash: str


def _range_key(rng: UnifiedRange | None) -> tuple[int, int, int, int]:
    if rng is None:
        return (0, 0, 0, 0)
    return (
        rng.start_line,
        rng.start_column,
        rng.end_line or rng.start_line,
        rng.end_column or rng.start_column,
    )


def _column_score(col_diff: int) -> float:
    if col_diff <= 2:
        return 1.0
    if col_diff <= 8:
        return 0.5
    return 0.2


def _range_similarity_scores(
    left_rng: UnifiedRange | None,
    right_rng: UnifiedRange | None,
) -> tuple[float, float] | None:
    if left_rng is None or right_rng is None:
        score = 1.0 if left_rng is right_rng else 0.0
        return (score, score)

    line_diff = abs(left_rng.start_line - right_rng.start_line)
    if line_diff > 1:
        return None
    line_score = 1.0 if line_diff == 0 else 0.5
    col_diff = abs(left_rng.start_column - right_rng.start_column)
    return (line_score, _column_score(col_diff))


def _compute_similarity(left: _PreparedItem, right: _PreparedItem) -> float:
    """计算两条同文件检出项的 6 维综合相似度（范围 0.0 ~ 1.0）"""
    if left.file_path != right.file_path:
        return 0.0

    # 硬性安全红线：同一引擎产出的不同 rule_id 严禁合并
    if left.raw_item.source == right.raw_item.source:
        if left.raw_item.rule_id != right.raw_item.rule_id:
            return 0.0
        return 1.0 if _range_key(left.norm_range) == _range_key(right.norm_range) else 0.0

    if left.category != right.category:
        return 0.0

    range_scores = _range_similarity_scores(left.norm_range, right.norm_range)
    if range_scores is None:
        return 0.0
    line_score, col_score = range_scores

    anchor_score = 1.0 if (left.anchor_hash and left.anchor_hash == right.anchor_hash) else 0.5
    union_tokens = left.tokens | right.tokens
    token_score = len(left.tokens & right.tokens) / len(union_tokens) if union_tokens else 0.0
    sev_diff = abs(severity_rank(left.severity) - severity_rank(right.severity))
    sev_score = 1.0 if sev_diff <= 1 else 0.5

    return (
        0.25 * line_score
        + 0.10 * col_score
        + 0.25
        + 0.15 * anchor_score
        + 0.15 * token_score
        + 0.10 * sev_score
    )


def _merge_cluster(cluster: list[_PreparedItem], project_root: Path) -> UnifiedFinding:
    # 选择严重度最高、包含 flows/quick_fixes 更丰富的项作为主展示代表
    cluster.sort(
        key=lambda item: (
            -severity_rank(item.severity),
            -len(item.raw_item.flows),
            -len(item.raw_item.quick_fixes),
            item.raw_item.source,
            item.raw_item.rule_id,
        )
    )
    primary = cluster[0]
    sources = tuple(sorted({item.raw_item.source for item in cluster}))
    rule_ids = tuple(sorted({item.raw_item.rule_id for item in cluster}))

    merged_impacts: dict[str, str] = {}
    for item in reversed(cluster):
        merged_impacts.update(item.raw_item.impacts)

    finding_id = compute_finding_id(
        file_path=primary.file_path,
        project_root=project_root,
        rule_ids=rule_ids,
        finding_range=primary.norm_range,
        anchor_hash=primary.anchor_hash,
    )
    return UnifiedFinding(
        finding_id=finding_id,
        source=primary.raw_item.source,
        sources=sources,
        rule_id=primary.raw_item.rule_id,
        rule_ids=rule_ids,
        severity=primary.severity,
        category=primary.category,
        file_path=primary.file_path,
        range=primary.norm_range,
        message=primary.message,
        flows=primary.raw_item.flows,
        quick_fixes=primary.raw_item.quick_fixes,
        clean_code_attribute=primary.raw_item.clean_code_attribute,
        impacts=merged_impacts,
        raw=primary.raw_item.raw,
    )


def _prepare_finding_item(
    raw: SourceFinding,
    line_cache: dict[Path, list[str]],
) -> _PreparedItem:
    norm_path = normalize_file_path_str(raw.file_path)
    norm_rng = normalize_range(raw.range)
    sev = normalize_severity(raw.severity, raw.impacts)
    msg = normalize_message(raw.message)
    cat = categorize_finding(
        raw.rule_id,
        msg,
        impacts=raw.impacts,
        clean_code_attribute=raw.clean_code_attribute,
    )
    anchor = compute_context_anchor_hash(
        Path(norm_path),
        norm_rng.start_line if norm_rng is not None else None,
        line_cache=line_cache,
    )
    return _PreparedItem(
        raw_item=raw,
        file_path=norm_path,
        norm_range=norm_rng,
        severity=sev,
        category=cat,
        message=msg,
        tokens=tokenize_message(msg),
        anchor_hash=anchor,
    )


def _cluster_file_items(
    items: list[_PreparedItem],
    threshold: float,
) -> list[list[_PreparedItem]]:
    items.sort(
        key=lambda it: (
            _range_key(it.norm_range),
            it.raw_item.source,
            it.raw_item.rule_id,
            it.message,
        )
    )
    clusters: list[list[_PreparedItem]] = []
    for candidate in items:
        matched_cluster = next(
            (
                cluster
                for cluster in clusters
                if all(
                    _compute_similarity(candidate, existing) >= threshold for existing in cluster
                )
            ),
            None,
        )
        if matched_cluster is not None:
            matched_cluster.append(candidate)
        else:
            clusters.append([candidate])
    return clusters


def deduplicate_findings(
    source_findings: Sequence[SourceFinding],
    *,
    project_root: Path,
    threshold: float = 0.78,
) -> list[UnifiedFinding]:
    """对多后端原始检出执行归一化、同源防误合并保护与确定性排序

    Args:
        source_findings: 各后端返回的原始检出列表。
        project_root: 规范化后的所属项目根目录。
        threshold: 跨后端 complete-link 聚类合并阈值，默认为 0.78。

    Returns:
        按严重度降序、文件路径与行号升序稳定排列的统一问题列表。
    """
    if not source_findings:
        return []

    line_cache: dict[Path, list[str]] = {}
    by_file: dict[str, list[_PreparedItem]] = {}
    for raw in source_findings:
        prepared = _prepare_finding_item(raw, line_cache)
        by_file.setdefault(prepared.file_path, []).append(prepared)

    unified: list[UnifiedFinding] = []
    for file_path in sorted(by_file):
        for cluster in _cluster_file_items(by_file[file_path], threshold):
            unified.append(_merge_cluster(cluster, project_root))

    unified.sort(
        key=lambda f: (
            -severity_rank(f.severity),
            f.file_path,
            _range_key(f.range),
            f.rule_id,
            f.finding_id,
        )
    )
    return unified
