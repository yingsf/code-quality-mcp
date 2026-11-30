"""《Python 注释与 Docstring 规范》D001~D007 七条确定性规则判定与离线说明定义"""

from __future__ import annotations

import re

from code_quality_mcp.backends.docstring_spec.parser import (
    CommentTokenInfo,
    ExtractedDocstring,
    ParsedPythonFile,
)
from code_quality_mcp.quality.models import RuleExplanation, SourceFinding, UnifiedRange

RULE_D001 = "docstring:D001"
RULE_D002 = "docstring:D002"
RULE_D003 = "docstring:D003"
RULE_D004 = "docstring:D004"
RULE_D005 = "docstring:D005"
RULE_D006 = "docstring:D006"
RULE_D007 = "docstring:D007"

FORBIDDEN_SUMMARY_ENDINGS: frozenset[str] = frozenset("。！？；：.!?;:")

_SPHINX_TAG_RE = re.compile(r"(?m)^\s*:(?:param|type|return|returns|rtype|raises|raise)\b[^:\n]*:")
_SECTION_HEADER_RE = re.compile(
    r"^([ \t]*)"
    r"(Args|Arguments|Returns|Yields|Raises|Attributes|Methods|Note|Notes|Warning|Warnings)"
    r":[ \t]*$"
)
_PARAM_ENTRY_RE = re.compile(r"^(\*{0,2}[A-Za-z_]\w*)(?:[ \t]*\([^)\n]*\))?[ \t]*:", re.ASCII)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_TEMP_MARKER_RE = re.compile(r"\b(TODO|FIXME|HACK)\b", re.ASCII)

_NOQA_PREFIX_RE = re.compile(r"#[ \t]*noqa\b(.*)$", re.IGNORECASE)
_NOQA_VALID_TAIL_RE = re.compile(r"^:[ \t]*[A-Za-z]\w*(?:[ \t]*,[ \t]*[A-Za-z]\w*)*", re.ASCII)

_TYPE_IGNORE_RE = re.compile(r"#[ \t]*type:[ \t]*ignore\b(.*)$")
_TYPE_IGNORE_VALID_TAIL_RE = re.compile(r"^\[[\w,\s-]+\]", re.ASCII)

_NOINSPECTION_RE = re.compile(r"^#[ \t]*noinspection\b(.*)$")
_NOINSPECTION_VALID_TAIL_RE = re.compile(r"^[ \t]+[A-Za-z][\w,]*", re.ASCII)


RULE_DEFINITIONS: dict[str, tuple[str, str, str, str]] = {
    RULE_D001: (
        "Docstring 首行末尾禁止使用句末或分隔标点",
        "MINOR",
        "documentation",
        (
            "### 规则要求\n"
            "Docstring 第一行摘要必须以短语或动宾结构结束，"
            "末尾禁止出现中文 `。！？；：` 或英文 `. ! ? ; :`。\n\n"
            '### 反例\n```python\ndef get_id() -> str:\n    """获取当前链路 ID。"""\n```\n\n'
            '### 正例\n```python\ndef get_id() -> str:\n    """获取当前链路 ID"""\n```'
        ),
    ),
    RULE_D002: (
        "Docstring 单行与多行空行结构规范",
        "MINOR",
        "documentation",
        (
            "### 规则要求\n"
            '1. 单行 Docstring 开闭三引号必须同行（`"""简短摘要"""`），'
            '禁止无正文却将闭合 `"""` 折到下一行；\n'
            "2. 多行 Docstring 第一行摘要后必须空一行，再编写详细正文或分段标题。\n\n"
            "### 正例\n```python\ndef start() -> None:\n"
            '    """启动后台资源\n\n    多次调用保持幂等。\n    """\n```'
        ),
    ),
    RULE_D003: (
        "禁止使用 Sphinx 风格参数或返回值标记",
        "MAJOR",
        "documentation",
        (
            "### 规则要求\n"
            "项目统一使用 Google 风格分段标题（`Args:`、`Returns:`、`Yields:`、`Raises:`），"
            "严禁使用 `:param:`、`:type:`、`:return:`、`:rtype:`、`:raises:`。"
        ),
    ),
    RULE_D004: (
        "Docstring Args 参数列表必须与函数真实签名一致且禁列 self/cls",
        "MAJOR",
        "documentation",
        (
            "### 规则要求\n"
            "1. `Args:` 分段严禁列出实例或类接收者 `self` 与 `cls`；\n"
            "2. `Args:` 中记录的参数名必须真实存在于函数签名中，不得残留已删除或拼写错误的参数名。"
        ),
    ),
    RULE_D005: (
        "生成器 Yields 与普通函数 Returns 分段必须匹配",
        "MINOR",
        "documentation",
        (
            "### 规则要求\n"
            "函数体包含 `yield` 或 `yield from` 的生成器必须使用 `Yields:` 分段而非 `Returns:`；"
            "非生成器普通函数或协程不得误用 `Yields:`。"
        ),
    ),
    RULE_D006: (
        "禁止在注释或 Docstring 中遗留临时待办标记",
        "MINOR",
        "documentation",
        (
            "### 规则要求\n"
            "代码注释与 Docstring 只记录当前稳定语义，"
            "严禁使用未加反引号包裹的待办词元（如待办、修复或临时绕过标记），"
            "待办事项应进入项目管理记录。"
        ),
    ),
    RULE_D007: (
        "静态检查抑制注释必须指定明确规则或错误编号",
        "MAJOR",
        "configuration",
        (
            "### 规则要求\n"
            "禁止使用无具体编号的宽泛裸抑制"
            "（裸 `# noqa`、未带 `[code]` 的裸 `# type: ignore`、裸 `# noinspection`）。\n"
            "应写明精确规则号（如 `# noqa: BLE001`、`# type: ignore[arg-type]`），"
            "Sonar 行级抑制使用 `# NOSONAR` 并附说明。"
        ),
    ),
}


def get_docstring_rule_explanation(rule_key: str) -> RuleExplanation | None:
    """获取内置注释规范规则的说明文档；非本后端规则返回 None"""
    meta = RULE_DEFINITIONS.get(rule_key)
    if meta is None:
        return None
    name, severity, category, desc = meta
    return RuleExplanation(
        rule_key=rule_key,
        source="docstring",
        name=name,
        severity=severity,
        category=category,
        description_markdown=desc,
    )


def _check_d001_and_d002(
    doc: ExtractedDocstring,
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    findings: list[SourceFinding] = []
    raw = doc.raw_text
    if not raw.strip():
        return findings

    lines = raw.splitlines()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), 0)
    summary = lines[first_idx].strip()
    summary_line_no = doc.start_line + first_idx

    if RULE_D001 in active_rules and summary and summary[-1] in FORBIDDEN_SUMMARY_ENDINGS:
        findings.append(
            SourceFinding(
                source="docstring",
                rule_id=RULE_D001,
                severity="MINOR",
                message=f"Docstring 首行摘要末尾禁止使用标点符号 '{summary[-1]}' ({doc.qualname})",
                file_path=file_path,
                range=UnifiedRange(
                    start_line=summary_line_no, start_column=1, end_line=summary_line_no
                ),
            )
        )

    if RULE_D002 in active_rules and "\n" in raw:
        rest = lines[first_idx + 1 :]
        if all(not ln.strip() for ln in rest):
            findings.append(
                SourceFinding(
                    source="docstring",
                    rule_id=RULE_D002,
                    severity="MINOR",
                    message=f"无正文的简短 Docstring 应写成同行闭合的单行格式 ({doc.qualname})",
                    file_path=file_path,
                    range=UnifiedRange(
                        start_line=doc.start_line, start_column=1, end_line=doc.end_line
                    ),
                )
            )
        elif rest and rest[0].strip() != "":
            bad_line = summary_line_no + 1
            findings.append(
                SourceFinding(
                    source="docstring",
                    rule_id=RULE_D002,
                    severity="MINOR",
                    message=f"多行 Docstring 第一行摘要后必须空一行 ({doc.qualname})",
                    file_path=file_path,
                    range=UnifiedRange(start_line=bad_line, start_column=1, end_line=bad_line),
                )
            )

    return findings


def _line_indent(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def _consume_args_block(
    lines: list[str],
    start_idx: int,
    header_indent: int,
    base_line: int,
) -> tuple[int, list[tuple[str, int]]]:
    entries: list[tuple[str, int]] = []
    param_indent: int | None = None
    idx = start_idx

    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        cur_indent = _line_indent(lines[idx])
        if cur_indent <= header_indent:
            break
        if param_indent is None or cur_indent <= param_indent:
            param_indent = cur_indent
            entry_match = _PARAM_ENTRY_RE.match(stripped)
            if entry_match:
                entries.append((entry_match.group(1), base_line + idx))
        idx += 1

    return idx, entries


def _parse_sections_and_args(
    raw_text: str,
    base_line: int,
) -> tuple[set[str], list[tuple[str, int]]]:
    """提取顶层 Google 分段名集合以及 Args 分段下声明的 (参数名, 行号) 列表"""
    lines = raw_text.splitlines()
    sections: set[str] = set()
    args_entries: list[tuple[str, int]] = []

    idx = 0
    while idx < len(lines):
        header_match = _SECTION_HEADER_RE.match(lines[idx])
        if not header_match:
            idx += 1
            continue
        header_indent = len(header_match.group(1).expandtabs(4))
        sec_name = header_match.group(2)
        sections.add(sec_name)
        idx += 1
        if sec_name in {"Args", "Arguments"}:
            idx, block_entries = _consume_args_block(lines, idx, header_indent, base_line)
            args_entries.extend(block_entries)

    return sections, args_entries


def _check_d003(
    doc: ExtractedDocstring,
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    if RULE_D003 not in active_rules:
        return []
    sphinx_match = _SPHINX_TAG_RE.search(doc.raw_text)
    if not sphinx_match:
        return []
    offset_lines = doc.raw_text[: sphinx_match.start()].count("\n")
    line_no = doc.start_line + offset_lines
    return [
        SourceFinding(
            source="docstring",
            rule_id=RULE_D003,
            severity="MAJOR",
            message=(
                "禁止使用 Sphinx 风格标记，请改用 Google 风格 "
                f"Args:/Returns:/Raises: ({doc.qualname})"
            ),
            file_path=file_path,
            range=UnifiedRange(start_line=line_no, start_column=1, end_line=line_no),
        )
    ]


def _check_d004(
    doc: ExtractedDocstring,
    arg_entries: list[tuple[str, int]],
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    if RULE_D004 not in active_rules:
        return []
    findings: list[SourceFinding] = []
    for raw_param, line_no in arg_entries:
        clean_name = raw_param.lstrip("*")
        if clean_name in doc.receiver_names or clean_name in {"self", "cls"}:
            findings.append(
                SourceFinding(
                    source="docstring",
                    rule_id=RULE_D004,
                    severity="MAJOR",
                    message=f"Args 分段禁止列出接收者参数 '{raw_param}' ({doc.qualname})",
                    file_path=file_path,
                    range=UnifiedRange(start_line=line_no, start_column=1, end_line=line_no),
                )
            )
        elif clean_name not in doc.valid_param_names:
            findings.append(
                SourceFinding(
                    source="docstring",
                    rule_id=RULE_D004,
                    severity="MAJOR",
                    message=(
                        f"Args 分段中的参数 '{raw_param}' 与函数 '{doc.qualname}' 真实签名不一致"
                    ),
                    file_path=file_path,
                    range=UnifiedRange(start_line=line_no, start_column=1, end_line=line_no),
                )
            )
    return findings


def _check_d005(
    doc: ExtractedDocstring,
    sections: set[str],
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    if RULE_D005 not in active_rules:
        return []
    has_returns = "Returns" in sections
    has_yields = "Yields" in sections
    if doc.is_generator and has_returns and not has_yields:
        return [
            SourceFinding(
                source="docstring",
                rule_id=RULE_D005,
                severity="MINOR",
                message=f"生成器函数 '{doc.qualname}' 应使用 Yields: 分段而非 Returns:",
                file_path=file_path,
                range=UnifiedRange(
                    start_line=doc.start_line, start_column=1, end_line=doc.end_line
                ),
            )
        ]
    if not doc.is_generator and has_yields:
        return [
            SourceFinding(
                source="docstring",
                rule_id=RULE_D005,
                severity="MINOR",
                message=f"非生成器函数 '{doc.qualname}' 不应使用 Yields: 分段",
                file_path=file_path,
                range=UnifiedRange(
                    start_line=doc.start_line, start_column=1, end_line=doc.end_line
                ),
            )
        ]
    return []


def _check_d003_d004_d005(
    doc: ExtractedDocstring,
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    findings = _check_d003(doc, file_path, active_rules)
    if not doc.is_function:
        return findings
    sections, arg_entries = _parse_sections_and_args(doc.raw_text, doc.start_line)
    findings.extend(_check_d004(doc, arg_entries, file_path, active_rules))
    findings.extend(_check_d005(doc, sections, file_path, active_rules))
    return findings


def _find_unquoted_marker(text: str) -> str | None:
    stripped = _INLINE_CODE_RE.sub("", text)
    match = _TEMP_MARKER_RE.search(stripped)
    return match.group(1) if match else None


def _check_d006(
    parsed: ParsedPythonFile,
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    if RULE_D006 not in active_rules:
        return []
    findings: list[SourceFinding] = []

    for doc in parsed.docstrings:
        for offset, line in enumerate(doc.raw_text.splitlines()):
            marker = _find_unquoted_marker(line)
            if marker:
                line_no = doc.start_line + offset
                findings.append(
                    SourceFinding(
                        source="docstring",
                        rule_id=RULE_D006,
                        severity="MINOR",
                        message=f"Docstring 中禁止遗留临时待办标记 '{marker}'",
                        file_path=file_path,
                        range=UnifiedRange(start_line=line_no, start_column=1, end_line=line_no),
                    )
                )

    for comment in parsed.comments:
        marker = _find_unquoted_marker(comment.text)
        if marker:
            findings.append(
                SourceFinding(
                    source="docstring",
                    rule_id=RULE_D006,
                    severity="MINOR",
                    message=f"代码注释中禁止遗留临时待办标记 '{marker}'",
                    file_path=file_path,
                    range=UnifiedRange(
                        start_line=comment.line,
                        start_column=comment.col,
                        end_line=comment.line,
                        end_column=comment.end_col,
                    ),
                )
            )

    return findings


def _inspect_bare_suppression(comment_text: str) -> str | None:
    noqa_match = _NOQA_PREFIX_RE.search(comment_text)
    if noqa_match and not _NOQA_VALID_TAIL_RE.match(noqa_match.group(1)):
        return "禁止使用无具体规则编号的裸 '# noqa'，请指定如 '# noqa: BLE001'"

    type_match = _TYPE_IGNORE_RE.search(comment_text)
    if type_match and not _TYPE_IGNORE_VALID_TAIL_RE.match(type_match.group(1)):
        return "禁止使用无具体错误码的裸 '# type: ignore'，请指定如 '# type: ignore[arg-type]'"

    noinsp_match = _NOINSPECTION_RE.match(comment_text)
    if noinsp_match and not _NOINSPECTION_VALID_TAIL_RE.match(noinsp_match.group(1)):
        return "禁止使用无具体检查名称的裸 '# noinspection'"

    return None


def _check_d007(
    comments: tuple[CommentTokenInfo, ...],
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    if RULE_D007 not in active_rules:
        return []
    findings: list[SourceFinding] = []
    for comment in comments:
        violation = _inspect_bare_suppression(comment.text)
        if violation is not None:
            findings.append(
                SourceFinding(
                    source="docstring",
                    rule_id=RULE_D007,
                    severity="MAJOR",
                    message=violation,
                    file_path=file_path,
                    range=UnifiedRange(
                        start_line=comment.line,
                        start_column=comment.col,
                        end_line=comment.line,
                        end_column=comment.end_col,
                    ),
                )
            )
    return findings


def evaluate_docstring_rules(
    parsed: ParsedPythonFile,
    *,
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    """在已解析的单文件结构上执行全部启用的 D001~D007 规则"""
    findings: list[SourceFinding] = []
    for doc in parsed.docstrings:
        findings.extend(_check_d001_and_d002(doc, file_path, active_rules))
        findings.extend(_check_d003_d004_d005(doc, file_path, active_rules))
    findings.extend(_check_d006(parsed, file_path, active_rules))
    findings.extend(_check_d007(parsed.comments, file_path, active_rules))
    return findings
