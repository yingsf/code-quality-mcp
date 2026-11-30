"""6 级严重程度确定性归一化与阈值过滤模块

同时支持传统 5 级严重度（BLOCKER..INFO）与 Sonar Clean Code impacts（BLOCKER/HIGH..INFO）映射。
"""

from __future__ import annotations

from collections.abc import Iterable

SEVERITY_RANKS: dict[str, int] = {
    "BLOCKER": 5,
    "CRITICAL": 4,
    "MAJOR": 3,
    "MINOR": 2,
    "INFO": 1,
    "UNKNOWN": 0,
}

_IMPACT_TO_SEVERITY: dict[str, str] = {
    "BLOCKER": "BLOCKER",
    "HIGH": "CRITICAL",
    "MEDIUM": "MAJOR",
    "LOW": "MINOR",
    "INFO": "INFO",
}

_DIRECT_MAP: dict[str, str] = {
    "BLOCKER": "BLOCKER",
    "CRITICAL": "CRITICAL",
    "ERROR": "CRITICAL",
    "HIGH": "CRITICAL",
    "MAJOR": "MAJOR",
    "WARNING": "MAJOR",
    "MEDIUM": "MAJOR",
    "MINOR": "MINOR",
    "WEAK_WARNING": "MINOR",
    "LOW": "MINOR",
    "INFO": "INFO",
    "HINT": "INFO",
}


def normalize_severity(raw_severity: str | None, impacts: dict[str, str] | None = None) -> str:
    """将原始严重度字符串或 Clean Code impacts 归一化为 6 级标准严重度"""
    if raw_severity:
        cleaned = raw_severity.strip().upper()
        if cleaned in _DIRECT_MAP:
            return _DIRECT_MAP[cleaned]

    if impacts:
        mapped_candidates = [
            _IMPACT_TO_SEVERITY[val.strip().upper()]
            for val in impacts.values()
            if val.strip().upper() in _IMPACT_TO_SEVERITY
        ]
        if mapped_candidates:
            return max(mapped_candidates, key=lambda s: SEVERITY_RANKS[s])

    return "UNKNOWN"


def severity_rank(severity: str) -> int:
    """获取标准严重度对应的数值权重（越大越严重）"""
    return SEVERITY_RANKS.get(severity.strip().upper(), 0)


def highest_severity(severities: Iterable[str]) -> str | None:
    """计算一组严重度中的最高级别；集合为空时返回 None"""
    best_name: str | None = None
    best_rank = -1
    for sev in severities:
        norm = normalize_severity(sev)
        rank = SEVERITY_RANKS[norm]
        if rank > best_rank:
            best_rank = rank
            best_name = norm
    return best_name


def passes_severity_filter(
    severity: str,
    *,
    errors_only: bool = False,
    min_severity: str | None = None,
) -> bool:
    """判断给定严重度是否满足过滤阈值要求"""
    rank = severity_rank(severity)
    if errors_only and rank < SEVERITY_RANKS["CRITICAL"]:
        return False
    if min_severity is not None:
        min_norm = normalize_severity(min_severity)
        if min_norm == "UNKNOWN":
            return True
        if rank < SEVERITY_RANKS[min_norm]:
            return False
    return True
