"""SLOOP 原始检出项（rawIssues）与规则说明（RuleDetails）映射模块

负责将 0-based 列偏移转换为 1-based 行列区间、安全兼容文件级空区间（textRange=null）、
扁平化提取紧凑 flows 与 quickFixes，并将规则详情中的 HTML 转换为简洁易读的 Markdown。
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import Any

from code_quality_mcp.core.path_utils import from_file_uri
from code_quality_mcp.quality.categorization import categorize_finding
from code_quality_mcp.quality.models import (
    FindingFlowLocation,
    QuickFixSummary,
    RuleExplanation,
    SourceFinding,
    UnifiedRange,
)
from code_quality_mcp.quality.severity import normalize_severity


def parse_text_range(raw_range: Any) -> UnifiedRange | None:
    """将 SLOOP 0-based 列偏移 textRange 转换为 1-based UnifiedRange；文件级 null 返回 None"""
    if not isinstance(raw_range, dict):
        return None
    start_line = raw_range.get("startLine")
    if not isinstance(start_line, int) or start_line < 1:
        return None

    end_line_raw = raw_range.get("endLine")
    end_line = (
        end_line_raw if isinstance(end_line_raw, int) and end_line_raw >= start_line else start_line
    )

    start_offset = raw_range.get("startLineOffset")
    end_offset = raw_range.get("endLineOffset")
    start_col = (start_offset + 1) if isinstance(start_offset, int) and start_offset >= 0 else 1
    end_col = (end_offset + 1) if isinstance(end_offset, int) and end_offset >= 0 else start_col

    return UnifiedRange(
        start_line=start_line,
        start_column=start_col,
        end_line=end_line,
        end_column=end_col,
    )


def _extract_impacts(raw_issue: dict[str, Any]) -> dict[str, str]:
    raw_impacts = raw_issue.get("impacts")
    if isinstance(raw_impacts, dict):
        return {str(k).upper(): str(v).upper() for k, v in raw_impacts.items()}
    if not isinstance(raw_impacts, list):
        return {}

    out: dict[str, str] = {}
    for item in raw_impacts:
        if isinstance(item, dict):
            qual = item.get("softwareQuality")
            sev = item.get("impactSeverity")
            if qual and sev:
                out[str(qual).upper()] = str(sev).upper()
    return out


def _parse_single_flow_location(
    loc: Any,
    default_file_path: str,
) -> FindingFlowLocation | None:
    if not isinstance(loc, dict):
        return None
    rng = parse_text_range(loc.get("textRange"))
    if rng is None:
        return None
    loc_uri = loc.get("fileUri")
    loc_path = (
        str(from_file_uri(loc_uri))
        if isinstance(loc_uri, str) and loc_uri.startswith("file:")
        else default_file_path
    )
    return FindingFlowLocation(
        file_path=loc_path,
        line=rng.start_line,
        end_line=rng.end_line or rng.start_line,
        message=str(loc.get("message") or "").strip(),
    )


def _extract_flows(
    raw_issue: dict[str, Any],
    default_file_path: str,
) -> tuple[FindingFlowLocation, ...]:
    raw_flows = raw_issue.get("flows")
    if not isinstance(raw_flows, list):
        return ()

    locations: list[FindingFlowLocation] = []
    for flow in raw_flows:
        locs = flow.get("locations") if isinstance(flow, dict) else None
        if not isinstance(locs, list):
            continue
        for loc in locs:
            parsed = _parse_single_flow_location(loc, default_file_path)
            if parsed is not None:
                locations.append(parsed)
    return tuple(locations[:25])


def _extract_edits_from_file_edit(file_edit: Any) -> list[dict[str, Any]]:
    if not isinstance(file_edit, dict):
        return []
    text_edits = file_edit.get("textEdits")
    if not isinstance(text_edits, list):
        return []

    edits_out: list[dict[str, Any]] = []
    for te in text_edits[:5]:
        if not isinstance(te, dict):
            continue
        rng = parse_text_range(te.get("range"))
        if rng is not None:
            new_text = str(te.get("newText") or "")
            edits_out.append({"range": rng.to_dict(), "newText": new_text[:300]})
    return edits_out


def _parse_single_quick_fix(qf: Any) -> QuickFixSummary | None:
    if not isinstance(qf, dict):
        return None
    msg = str(qf.get("message") or "").strip()
    edits_out: list[dict[str, Any]] = []
    file_edits = qf.get("fileEdits")
    if isinstance(file_edits, list):
        for fe in file_edits[:3]:
            edits_out.extend(_extract_edits_from_file_edit(fe))
    if not msg and not edits_out:
        return None
    return QuickFixSummary(message=msg, edits=tuple(edits_out))


def _extract_quick_fixes(raw_issue: dict[str, Any]) -> tuple[QuickFixSummary, ...]:
    raw_qfs = raw_issue.get("quickFixes")
    if not isinstance(raw_qfs, list):
        return ()

    summaries: list[QuickFixSummary] = []
    for qf in raw_qfs[:5]:
        parsed = _parse_single_quick_fix(qf)
        if parsed is not None:
            summaries.append(parsed)
    return tuple(summaries)


def map_raw_issue_to_finding(
    raw_issue: dict[str, Any],
    *,
    include_raw: bool = False,
) -> SourceFinding | None:
    """将单条 SLOOP rawIssue 映射为标准化 SourceFinding；缺少关键定位字段时返回 None"""
    file_uri = raw_issue.get("fileUri")
    if not isinstance(file_uri, str) or not file_uri.startswith("file:"):
        return None

    rule_key = str(raw_issue.get("ruleKey") or "sonar:unknown")
    message = str(raw_issue.get("primaryMessage") or raw_issue.get("message") or "").strip()
    file_path = str(from_file_uri(file_uri))
    impacts = _extract_impacts(raw_issue)
    raw_sev = raw_issue.get("severity")
    severity = normalize_severity(str(raw_sev) if raw_sev is not None else None, impacts)
    clean_attr_raw = raw_issue.get("cleanCodeAttribute")
    clean_attr = str(clean_attr_raw) if clean_attr_raw else None

    return SourceFinding(
        source="sonar",
        rule_id=rule_key,
        severity=severity,
        message=message,
        file_path=file_path,
        range=parse_text_range(raw_issue.get("textRange")),
        flows=_extract_flows(raw_issue, file_path),
        quick_fixes=_extract_quick_fixes(raw_issue),
        clean_code_attribute=clean_attr,
        impacts=impacts,
        raw=dict(raw_issue) if include_raw else None,
    )


class _SimpleHtmlToMarkdownParser(HTMLParser):
    """将 Sonar 规则文档中的轻量 HTML 转换为紧凑 Markdown"""

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._in_pre = False
        self._in_code = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"h1", "h2", "h3", "h4"}:
            level = int(t[1])
            self._parts.append(f"\n\n{'#' * min(level + 1, 4)} ")
        elif t == "p":
            self._parts.append("\n\n")
        elif t == "br":
            self._parts.append("\n")
        elif t == "li":
            self._parts.append("\n- ")
        elif t == "pre":
            self._in_pre = True
            self._parts.append("\n\n```python\n")
        elif t == "code" and not self._in_pre:
            self._in_code = True
            self._parts.append("`")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "pre":
            self._in_pre = False
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
            self._parts.append("```\n\n")
        elif t == "code" and self._in_code:
            self._in_code = False
            self._parts.append("`")

    def handle_data(self, data: str) -> None:
        if self._in_pre:
            self._parts.append(data)
        else:
            cleaned = re.sub(r"[ \t\r\n]+", " ", data)
            self._parts.append(cleaned)

    def to_markdown(self) -> str:
        text = html.unescape("".join(self._parts))
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def html_to_markdown(raw_html: str) -> str:
    """将规则描述 HTML 清洗转换为简洁 Markdown 文本"""
    if not raw_html.strip():
        return ""
    parser = _SimpleHtmlToMarkdownParser()
    parser.feed(raw_html)
    parser.close()
    return parser.to_markdown()


def _extract_tab_html_chunks(tab: Any) -> list[str]:
    if not isinstance(tab, dict):
        return []
    chunks: list[str] = []
    title = str(tab.get("title") or "").strip()
    if title:
        chunks.append(f"<h3>{html.escape(title)}</h3>")

    content = tab.get("content")
    if not isinstance(content, dict):
        return chunks

    direct_html = content.get("htmlContent")
    if isinstance(direct_html, str):
        chunks.append(direct_html)

    ctx_items = content.get("contextual")
    if isinstance(ctx_items, list) and ctx_items and isinstance(ctx_items[0], dict):
        ctx_html = ctx_items[0].get("htmlContent")
        if isinstance(ctx_html, str):
            chunks.append(ctx_html)
    return chunks


def _extract_split_description_html(split: dict[str, Any]) -> str:
    chunks: list[str] = []
    intro = split.get("introductionHtmlContent")
    if isinstance(intro, str) and intro.strip():
        chunks.append(intro)
    tabs = split.get("tabs")
    if isinstance(tabs, list):
        for tab in tabs:
            chunks.extend(_extract_tab_html_chunks(tab))
    return "\n".join(chunks)


def _extract_description_html(desc_dto: Any) -> str:
    if not isinstance(desc_dto, dict):
        return ""
    mono = desc_dto.get("monolithic")
    if isinstance(mono, dict) and isinstance(mono.get("htmlContent"), str):
        return str(mono["htmlContent"])

    split = desc_dto.get("split")
    if isinstance(split, dict):
        return _extract_split_description_html(split)

    direct = desc_dto.get("htmlContent")
    return direct if isinstance(direct, str) else ""


def map_rule_description_response(
    rule_key: str,
    response: dict[str, Any],
) -> RuleExplanation:
    """将 SLOOP rule/getStandaloneRuleDetails 返回结果映射为统一 RuleExplanation"""
    definition = response.get("ruleDefinition") or response.get("definition")
    if not isinstance(definition, dict):
        definition = response

    name = str(definition.get("name") or rule_key)
    impacts = _extract_impacts(definition)
    raw_sev = definition.get("defaultSeverity") or definition.get("severity")
    severity = normalize_severity(str(raw_sev) if raw_sev is not None else None, impacts)
    clean_attr_raw = definition.get("cleanCodeAttribute")
    category = categorize_finding(
        rule_key,
        name,
        impacts=impacts,
        clean_code_attribute=str(clean_attr_raw) if clean_attr_raw else None,
    )

    raw_html = _extract_description_html(
        response.get("description") or definition.get("description")
    )
    md_text = html_to_markdown(raw_html) or name

    params_out: list[dict[str, Any]] = []
    params_by_key = definition.get("paramsByKey")
    if isinstance(params_by_key, dict):
        for p_key, p_val in sorted(params_by_key.items()):
            if isinstance(p_val, dict):
                params_out.append(
                    {
                        "key": str(p_key),
                        "description": str(p_val.get("description") or ""),
                        "defaultValue": p_val.get("defaultValue"),
                    }
                )

    return RuleExplanation(
        rule_key=rule_key,
        source="sonar",
        name=name,
        severity=severity,
        category=category,
        description_markdown=md_text,
        params=tuple(params_out),
    )
