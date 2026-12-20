"""18 类稳定代码质量问题分类器

基于规则前缀、典型规则编号、Clean Code 属性及消息特征将各后端检出映射到统一的 18 个类别，
同时提供架构预检专用的架构相关类别集合判定。
"""

from __future__ import annotations

STABLE_CATEGORIES: frozenset[str] = frozenset(
    {
        "bug",
        "security",
        "complexity",
        "concurrency",
        "error_handling",
        "resource",
        "type_check",
        "unused_code",
        "duplication",
        "naming",
        "style",
        "documentation",
        "design",
        "performance",
        "test_quality",
        "deprecation",
        "configuration",
        "maintainability",
    }
)

ARCHITECTURE_RELEVANT_CATEGORIES: frozenset[str] = frozenset(
    {
        "bug",
        "security",
        "complexity",
        "concurrency",
        "error_handling",
        "resource",
        "type_check",
        "design",
        "performance",
    }
)

_EXACT_RULE_CATEGORY: dict[str, str] = {
    "python:S3776": "complexity",
    "python:S1067": "complexity",
    "python:S138": "complexity",
    "python:S1542": "naming",
    "python:S100": "naming",
    "python:S101": "naming",
    "python:S116": "naming",
    "python:S117": "naming",
    "python:S1481": "unused_code",
    "python:S1172": "unused_code",
    "python:S1128": "unused_code",
    "python:S1854": "unused_code",
    "python:S1192": "duplication",
    "python:S4144": "duplication",
    "python:S1764": "bug",
    "python:S930": "bug",
    "python:S2201": "bug",
    "python:S3923": "bug",
    "python:S5754": "error_handling",
    "python:S112": "error_handling",
    "python:S108": "error_handling",
    "python:S2068": "security",
    "python:S4426": "security",
    "python:S4830": "security",
    "python:S5332": "security",
    "python:S1135": "documentation",
    "docstring:D001": "documentation",
    "docstring:D002": "documentation",
    "docstring:D003": "documentation",
    "docstring:D004": "documentation",
    "docstring:D005": "documentation",
    "docstring:D006": "documentation",
    "docstring:D007": "configuration",
    "javadoc:J001": "documentation",
    "javadoc:J002": "documentation",
    "javadoc:J003": "documentation",
    "javadoc:J004": "documentation",
    "javadoc:J005": "documentation",
    "javadoc:J006": "documentation",
    "javadoc:J007": "configuration",
    "java:S6809": "bug",
    "java:S2229": "bug",
    "java:S1764": "bug",
    "java:S2095": "resource",
    "java:S3776": "complexity",
    "java:S107": "complexity",
    "java:S1192": "duplication",
    "java:S2139": "error_handling",
    "java:S108": "error_handling",
    "java:S112": "error_handling",
    "java:S1130": "error_handling",
    "java:S1128": "unused_code",
    "java:S1068": "unused_code",
    "java:S1144": "unused_code",
    "java:S2629": "performance",
    "java:S5778": "test_quality",
    "java:S6539": "design",
    "java:S1168": "design",
    "java:S1075": "configuration",
    "java:S1135": "documentation",
    "java:S2068": "security",
    "java:S4426": "security",
    "java:S4830": "security",
    "java:S5332": "security",
}

_MESSAGE_KEYWORD_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "secret",
            "password",
            "token",
            "credential",
            "vulnerability",
            "sql inject",
            "command inject",
            "code inject",
            "ldap inject",
            "xpath inject",
            "os command",
        ),
        "security",
    ),
    (("cognitive complexity", "cyclomatic", "too many", "nested"), "complexity"),
    (("async", "await", "coroutine", "deadlock", "race", "lock", "cancel"), "concurrency"),
    (("exception", "except", "raise", "bare except"), "error_handling"),
    (("close", "resource", "leak", "context manager"), "resource"),
    (("unused", "never used", "remove this unused"), "unused_code"),
    (("type", "argument", "parameter", "callable", "attribute"), "type_check"),
    (("rename", "naming", "regular expression"), "naming"),
    (("deprecat", "obsolete"), "deprecation"),
    (("duplicat", "identical"), "duplication"),
)


def _match_message_keywords(
    lower_msg: str,
    impacts: dict[str, str] | None,
) -> str | None:
    for keywords, category in _MESSAGE_KEYWORD_RULES:
        if any(kw in lower_msg for kw in keywords):
            if category == "type_check" and impacts and "RELIABILITY" in impacts:
                return "bug"
            return category
    return None


def categorize_finding(
    rule_id: str,
    message: str,
    *,
    impacts: dict[str, str] | None = None,
    clean_code_attribute: str | None = None,
) -> str:
    """将单条检出项归入 18 个稳定类别之一"""
    exact = _EXACT_RULE_CATEGORY.get(rule_id)
    if exact is not None:
        return exact

    lower_rule = rule_id.lower()
    if lower_rule.startswith(("secrets:", "text:")):
        return "security"
    if lower_rule.startswith(("docstring:", "javadoc:")):
        return "documentation"
    if impacts and "SECURITY" in impacts:
        return "security"

    matched = _match_message_keywords(message.lower(), impacts)
    if matched is not None:
        return matched

    if impacts and "RELIABILITY" in impacts:
        return "bug"
    if clean_code_attribute and "MODULAR" in clean_code_attribute.upper():
        return "design"
    return "maintainability"
