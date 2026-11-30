"""同源不同规则防误合并去重约束与 SLOOP 结果/规则映射器单元测试"""

from __future__ import annotations

from pathlib import Path

from code_quality_mcp.backends.sonar_sloop.mapper import (
    html_to_markdown,
    map_raw_issue_to_finding,
    map_rule_description_response,
)
from code_quality_mcp.core.path_utils import to_file_uri
from code_quality_mcp.quality.deduplication import deduplicate_findings
from code_quality_mcp.quality.models import SourceFinding, UnifiedRange


def test_same_source_different_rule_ids_never_merge(tmp_path: Path) -> None:
    src_file = tmp_path / "auth.py"
    src_file.write_text("API_SECRET = 'hardcoded_token_123456'\n", encoding="utf-8")

    # 同一引擎 sonar 在同一文件同一行报出两条不同规则（如 python 规则 + secrets 规则）
    f1 = SourceFinding(
        source="sonar",
        rule_id="python:S2068",
        severity="BLOCKER",
        message="Hard-coded credentials are security-sensitive.",
        file_path=str(src_file),
        range=UnifiedRange(start_line=1, start_column=1, end_line=1, end_column=38),
    )
    f2 = SourceFinding(
        source="sonar",
        rule_id="secrets:S6290",
        severity="BLOCKER",
        message="Secret token detected in source code.",
        file_path=str(src_file),
        range=UnifiedRange(start_line=1, start_column=1, end_line=1, end_column=38),
    )

    deduped = deduplicate_findings([f1, f2], project_root=tmp_path)
    assert len(deduped) == 2
    assert {item.rule_id for item in deduped} == {"python:S2068", "secrets:S6290"}


def test_cross_backend_equivalent_findings_merge(tmp_path: Path) -> None:
    src_file = tmp_path / "unused.py"
    src_file.write_text("def demo():\n    unused_var = 10\n", encoding="utf-8")

    sonar_f = SourceFinding(
        source="sonar",
        rule_id="python:S1481",
        severity="MINOR",
        message="Remove the unused local variable 'unused_var'.",
        file_path=str(src_file),
        range=UnifiedRange(start_line=2, start_column=5, end_line=2, end_column=15),
    )
    ruff_f = SourceFinding(
        source="ruff",
        rule_id="F841",
        severity="MINOR",
        message="Local variable 'unused_var' is assigned to but never used",
        file_path=str(src_file),
        range=UnifiedRange(start_line=2, start_column=5, end_line=2, end_column=15),
    )

    deduped = deduplicate_findings([sonar_f, ruff_f], project_root=tmp_path)
    assert len(deduped) == 1
    assert deduped[0].sources == ("ruff", "sonar")


def test_mapper_handles_null_range_flows_and_html_cleaning(tmp_path: Path) -> None:
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    uri = to_file_uri(target)

    # 1. 文件级问题 textRange 为 None
    file_level_issue = {
        "ruleKey": "python:S113",
        "primaryMessage": "Add a new line at the end of this file.",
        "fileUri": uri,
        "textRange": None,
        "impacts": {"MAINTAINABILITY": "LOW"},
    }
    mapped_null = map_raw_issue_to_finding(file_level_issue, include_raw=False)
    assert mapped_null is not None
    assert mapped_null.range is None
    assert mapped_null.severity == "MINOR"
    assert mapped_null.raw is None

    # 2. 0-based 列偏移与嵌套 flows 提取
    complex_issue = {
        "ruleKey": "python:S3776",
        "severity": "CRITICAL",
        "primaryMessage": "Refactor this function to reduce its Cognitive Complexity.",
        "fileUri": uri,
        "textRange": {"startLine": 10, "startLineOffset": 4, "endLine": 10, "endLineOffset": 12},
        "flows": [
            {
                "locations": [
                    {
                        "fileUri": uri,
                        "message": "+2 (incl 1 for nesting)",
                        "textRange": {
                            "startLine": 14,
                            "startLineOffset": 8,
                            "endLine": 14,
                            "endLineOffset": 10,
                        },
                    }
                ]
            }
        ],
    }
    mapped_flow = map_raw_issue_to_finding(complex_issue, include_raw=True)
    assert mapped_flow is not None
    assert mapped_flow.range == UnifiedRange(
        start_line=10, start_column=5, end_line=10, end_column=13
    )
    assert len(mapped_flow.flows) == 1
    assert mapped_flow.flows[0].line == 14
    assert mapped_flow.flows[0].message == "+2 (incl 1 for nesting)"
    assert mapped_flow.raw is not None

    # 3. 规则 HTML 转换
    md = html_to_markdown(
        "<h2>Why is this an issue?</h2><p>Avoid <code>eval()</code>.</p><pre>eval(x)</pre>"
    )
    assert "### Why is this an issue?" in md
    assert "`eval()`" in md
    assert "```python\neval(x)\n```" in md

    rule_exp = map_rule_description_response(
        "python:S3776",
        {
            "definition": {
                "name": "Cognitive Complexity of functions should not be too high",
                "defaultSeverity": "CRITICAL",
                "paramsByKey": {"threshold": {"description": "Max allowed", "defaultValue": "15"}},
            },
            "description": {"monolithic": {"htmlContent": "<p>Keep functions simple.</p>"}},
        },
    )
    assert rule_exp.severity == "CRITICAL"
    assert rule_exp.category == "complexity"
    assert len(rule_exp.params) == 1
