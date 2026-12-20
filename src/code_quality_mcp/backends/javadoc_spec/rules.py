"""中文 Javadoc 与 Java 注释规范硬规则引擎（javadoc:J001~J007）

仅检查已编写的 Javadoc、行/块注释与静态检查抑制注解，不强迫未写注释的私有方法补写 Javadoc。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from code_quality_mcp.backends.javadoc_spec.parser import (
    JavaCommentItem,
    JavadocItem,
    ParsedJavaFile,
)
from code_quality_mcp.quality.models import RuleExplanation, SourceFinding, UnifiedRange

RULE_J001 = "javadoc:J001"
RULE_J002 = "javadoc:J002"
RULE_J003 = "javadoc:J003"
RULE_J004 = "javadoc:J004"
RULE_J005 = "javadoc:J005"
RULE_J006 = "javadoc:J006"
RULE_J007 = "javadoc:J007"

_TAG_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")
_SINGLE_LINE_INLINE_TAG_RE = re.compile(
    r"(?<=[ \t])@(?:author|since|version|param|return|throws|exception|see|deprecated)\b"
)
_INLINE_JAVADOC_TAG_RE = re.compile(r"\{@[A-Za-z][^{}]*\}")
_INLINE_CODE_SPAN_RE = re.compile(r"`[^`]*`")
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_SENTENCE_END_RE = re.compile(r"(?:。|\.(?:\s|$))")
_PLACEHOLDER_RE = re.compile(r"\$\{(?:USER|DATE|YEAR|TIME|PROJECT_NAME|PACKAGE_NAME|NAME)\}")
_TODO_MARKER_RE = re.compile(r"\b(TODO|FIXME|HACK)\b")
_OWNED_TODO_SUFFIX_RE = re.compile(r"\([A-Za-z0-9_.\-@]+\)")
_NOSONAR_RE = re.compile(r"\bNOSONAR\b(.*)")

_CORE_TAG_ORDER: dict[str, int] = {
    "param": 0,
    "return": 1,
    "throws": 2,
    "exception": 2,
}

_PARAM_ALLOWED_KINDS: frozenset[str] = frozenset(
    {
        "class",
        "interface",
        "record",
        "annotation_type",
        "method",
        "constructor",
        "compact_constructor",
    }
)


@dataclass(frozen=True, slots=True)
class _JavadocRuleMeta:
    rule_id: str
    title: str
    severity: str
    category: str
    description_md: str


@dataclass(frozen=True, slots=True)
class _ParsedTagBlock:
    name: str
    line_no: int
    first_arg: str
    body_text: str


@dataclass(frozen=True, slots=True)
class _ParsedJavadocContent:
    is_multiline: bool
    is_completely_blank: bool
    summary_lines: tuple[str, ...]
    has_blank_before_tags: bool
    tags: tuple[_ParsedTagBlock, ...]


RULE_DEFINITIONS: dict[str, _JavadocRuleMeta] = {
    RULE_J001: _JavadocRuleMeta(
        rule_id=RULE_J001,
        title="Javadoc 首句摘要必须非空且以中英文句号结尾",
        severity="MINOR",
        category="documentation",
        description_md=(
            "## 规则说明\n"
            "遵循 Java Javadoc 传统：每段已编写的 Javadoc 必须包含非空首句摘要，"
            "且首句应以中文句号（`。`）或英文句点（`.`）结尾。\n\n"
            "- 显式豁免 `{@inheritDoc}` 继承注释。\n"
            "- 兼容团队单行写法（如 `/** 摘要。 @author alice */`），"
            "但请注意标准 JDK `javadoc` 工具仅识别行首 `@tag` 为块标签。\n\n"
            "## 反例\n"
            "```java\n"
            "/**\n"
            " * 根据用户标识查询账户详情\n"
            " */\n"
            "```\n\n"
            "## 正例\n"
            "```java\n"
            "/**\n"
            " * 根据用户标识查询账户详情。\n"
            " */\n"
            "```\n"
        ),
    ),
    RULE_J002: _JavadocRuleMeta(
        rule_id=RULE_J002,
        title="多行 Javadoc 段落空行与块标签顺序规范",
        severity="MINOR",
        category="documentation",
        description_md=(
            "## 规则说明\n"
            "1. 多行 Javadoc 中，正文描述与首个行首块标签（`@param`/`@return`/`@throws` 等）"
            "之间必须保留一个空 `*` 行。\n"
            "2. 核心契约标签须遵循 `@param` → `@return` → `@throws`/`@exception` 顺序，"
            "`@author`/`@since`/`@version`/`@see`/`@deprecated` 允许置于块尾。\n\n"
            "## 反例\n"
            "```java\n"
            "/**\n"
            " * 计算折扣后价格。\n"
            " * @return 折后金额\n"
            " * @param amount 原始金额\n"
            " */\n"
            "```\n\n"
            "## 正例\n"
            "```java\n"
            "/**\n"
            " * 计算折扣后价格。\n"
            " *\n"
            " * @param amount 原始金额\n"
            " * @return 折后金额\n"
            " */\n"
            "```\n"
        ),
    ),
    RULE_J003: _JavadocRuleMeta(
        rule_id=RULE_J003,
        title="禁止空壳 Javadoc、空壳块标签与未替换 IDE 模板占位符",
        severity="MAJOR",
        category="documentation",
        description_md=(
            "## 规则说明\n"
            "禁止保留纯空白 `/** */`、无说明文本的 `@param`/`@return`/`@throws`/`@author` "
            "空壳标签，以及 `${USER}`/`${DATE}`/`${YEAR}` 等未替换的 IDE 模板占位符。\n\n"
            "## 反例\n"
            "```java\n"
            "/**\n"
            " * 保存订单。\n"
            " *\n"
            " * @param order\n"
            " * @return\n"
            " * @author ${USER}\n"
            " */\n"
            "```\n"
        ),
    ),
    RULE_J004: _JavadocRuleMeta(
        rule_id=RULE_J004,
        title="Javadoc @param 须与真实参数签名或泛型参数一致且无重复",
        severity="MAJOR",
        category="documentation",
        description_md=(
            "## 规则说明\n"
            "`@param name` 必须与方法/构造器/record 组件的真实形参名完全一致；"
            "`@param <T>` 必须与类、接口、record 或泛型方法声明的类型参数一致，且不得重复声明。\n"
            "Java 8+ 接收者参数（如 `Foo this`）不计入形参列表。\n"
        ),
    ),
    RULE_J005: _JavadocRuleMeta(
        rule_id=RULE_J005,
        title="void 方法与构造器禁止声明 @return 标签",
        severity="MINOR",
        category="documentation",
        description_md=(
            "## 规则说明\n"
            "返回类型为 `void` 的方法、构造器以及 `record` 紧凑构造器没有返回值，"
            "禁止在 Javadoc 中声明 `@return` 标签。\n"
        ),
    ),
    RULE_J006: _JavadocRuleMeta(
        rule_id=RULE_J006,
        title="禁止裸 TODO、空 TODO() 与 FIXME/HACK 临时标记（允许 TODO(owner)）",
        severity="MINOR",
        category="documentation",
        description_md=(
            "## 规则说明\n"
            "Javadoc 与普通注释中允许保留带明确归属人的 `TODO(owner)`"
            "（如 `// TODO(alice) 下个版本切换异步队列`），\n"
            "禁止遗留裸 `TODO`、空 `TODO()` 以及任何 `FIXME`/`HACK` 临时标记。\n"
            "行内代码反引号与 `{@code ...}` 中的示例字面量不受此限。\n"
        ),
    ),
    RULE_J007: _JavadocRuleMeta(
        rule_id=RULE_J007,
        title='禁止宽泛抑制 @SuppressWarnings("all") 或无原因说明的静态检查抑制',
        severity="MAJOR",
        category="configuration",
        description_md=(
            "## 规则说明\n"
            '1. 严禁使用 `@SuppressWarnings("all")`（含数组写法）大范围屏蔽告警。\n'
            "2. 使用 `@SuppressWarnings(...)` 时，必须在同行或前一行附带非空原因说明注释。\n"
            "3. 使用 `// NOSONAR` 时，必须在同行尾部附带明确原因说明。\n"
            "静态引擎仅验证原因注释存在性，原因本身是否客观合理由架构评审语义复核把关。\n"
        ),
    ),
}


def get_javadoc_rule_explanation(rule_key: str) -> RuleExplanation | None:
    """按规则 ID 返回 javadoc:J001~J007 的中文离线规则说明"""
    meta = RULE_DEFINITIONS.get(rule_key)
    if meta is None:
        return None
    return RuleExplanation(
        rule_key=meta.rule_id,
        source="javadoc",
        name=meta.title,
        severity=meta.severity,
        category=meta.category,
        description_markdown=meta.description_md,
    )


def _strip_javadoc_lines(raw_text: str) -> list[str]:
    inner = raw_text[3:-2]
    raw_lines = inner.splitlines()
    if not raw_lines:
        return [""]
    cleaned: list[str] = []
    for idx, line in enumerate(raw_lines):
        stripped = line.lstrip(" \t")
        if idx > 0 and stripped.startswith("*"):
            stripped = stripped[1:]
            if stripped.startswith(" "):
                stripped = stripped[1:]
        cleaned.append(stripped.rstrip())
    return cleaned


def _parse_line_tag_header(stripped: str) -> tuple[str, str, list[str]] | None:
    if not stripped.startswith("@"):
        return None
    parts = stripped[1:].split(None, 1)
    if not parts or _TAG_NAME_RE.fullmatch(parts[0]) is None:
        return None
    tag_name = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    if tag_name in {"param", "throws", "exception"}:
        arg_parts = rest.split(None, 1)
        first_arg = arg_parts[0] if arg_parts else ""
        body_parts = [arg_parts[1].strip()] if len(arg_parts) > 1 else []
        return tag_name, first_arg, body_parts
    return tag_name, "", ([rest] if rest else [])


def _flush_active_tag(
    tags: list[_ParsedTagBlock],
    state: tuple[str, int, str, list[str]] | None,
) -> None:
    if state is None:
        return
    name, line_no, first_arg, body_parts = state
    body = " ".join(part for part in body_parts if part).strip()
    tags.append(_ParsedTagBlock(name=name, line_no=line_no, first_arg=first_arg, body_text=body))


def _parse_javadoc_content(item: JavadocItem) -> _ParsedJavadocContent:
    lines = _strip_javadoc_lines(item.raw_text)
    is_multiline = "\n" in item.raw_text
    if all(not line.strip() for line in lines):
        return _ParsedJavadocContent(
            is_multiline=is_multiline,
            is_completely_blank=True,
            summary_lines=(),
            has_blank_before_tags=True,
            tags=(),
        )

    summary_lines: list[str] = []
    tags: list[_ParsedTagBlock] = []
    active_tag: tuple[str, int, str, list[str]] | None = None
    first_tag_idx: int | None = None

    for offset, line in enumerate(lines):
        stripped = line.strip()
        header = _parse_line_tag_header(stripped)
        if header is not None:
            if first_tag_idx is None:
                first_tag_idx = offset
            _flush_active_tag(tags, active_tag)
            active_tag = (header[0], item.start_line + offset, header[1], header[2])
        elif active_tag is not None:
            if stripped:
                active_tag[3].append(stripped)
        else:
            summary_lines.append(stripped)

    _flush_active_tag(tags, active_tag)

    # 检查多行 Javadoc 正文非空且后接行首块标签时，二者间是否存在空 * 行
    has_non_empty_summary = any(summary_lines)
    has_blank_before_tags = True
    if is_multiline and has_non_empty_summary and first_tag_idx is not None:
        prev_idx = first_tag_idx - 1
        has_blank_before_tags = prev_idx >= 0 and not lines[prev_idx].strip()

    return _ParsedJavadocContent(
        is_multiline=is_multiline,
        is_completely_blank=False,
        summary_lines=tuple(summary_lines),
        has_blank_before_tags=has_blank_before_tags,
        tags=tuple(tags),
    )


def _make_finding(
    rule_id: str,
    *,
    file_path: str,
    line: int,
    message: str,
) -> SourceFinding:
    meta = RULE_DEFINITIONS[rule_id]
    safe_line = max(1, line)
    return SourceFinding(
        source="javadoc",
        rule_id=rule_id,
        severity=meta.severity,
        message=message,
        file_path=file_path,
        range=UnifiedRange(
            start_line=safe_line,
            start_column=1,
            end_line=safe_line,
            end_column=1,
        ),
    )


def _extract_first_paragraph(summary_lines: tuple[str, ...], *, is_multiline: bool) -> str:
    # 跳过前导空行，截取首个自然段
    started = False
    para: list[str] = []
    for line in summary_lines:
        if not line:
            if started:
                break
            continue
        started = True
        para.append(line)
    text = " ".join(para).strip()
    if not is_multiline and text:
        # 兼容单行写法 /** 摘要。 @author xxx */
        inline_match = _SINGLE_LINE_INLINE_TAG_RE.search(text)
        if inline_match is not None:
            text = text[: inline_match.start()].strip()
    return text


def _check_j001_summary(
    item: JavadocItem,
    parsed: _ParsedJavadocContent,
    *,
    file_path: str,
) -> list[SourceFinding]:
    first_para = _extract_first_paragraph(parsed.summary_lines, is_multiline=parsed.is_multiline)
    if not first_para:
        return [
            _make_finding(
                RULE_J001,
                file_path=file_path,
                line=item.start_line,
                message=f"'{item.target_name}' 的 Javadoc 缺少首句摘要",
            )
        ]

    if "{@inheritDoc}" in first_para:
        return []

    masked = _INLINE_JAVADOC_TAG_RE.sub(" INLINE_TAG ", first_para)
    cleaned = _HTML_TAG_RE.sub("", masked).strip()
    if not cleaned or _SENTENCE_END_RE.search(cleaned) is None:
        return [
            _make_finding(
                RULE_J001,
                file_path=file_path,
                line=item.start_line,
                message=(
                    f"'{item.target_name}' 的 Javadoc 首句摘要须以中文句号（。）或英文句点（.）结尾"
                ),
            )
        ]
    return []


def _check_j002_structure_and_order(
    item: JavadocItem,
    parsed: _ParsedJavadocContent,
    *,
    file_path: str,
) -> list[SourceFinding]:
    findings: list[SourceFinding] = []
    if parsed.is_multiline and not parsed.has_blank_before_tags and parsed.tags:
        findings.append(
            _make_finding(
                RULE_J002,
                file_path=file_path,
                line=parsed.tags[0].line_no,
                message=f"'{item.target_name}' 的多行 Javadoc 正文与块标签之间缺少空 * 行",
            )
        )

    max_rank = -1
    max_tag = ""
    for tag in parsed.tags:
        rank = _CORE_TAG_ORDER.get(tag.name)
        if rank is None:
            continue
        if rank < max_rank:
            findings.append(
                _make_finding(
                    RULE_J002,
                    file_path=file_path,
                    line=tag.line_no,
                    message=(
                        f"'{item.target_name}' 的 Javadoc 标签顺序错误："
                        f"@{tag.name} 不应出现在 @{max_tag} 之后"
                    ),
                )
            )
        else:
            max_rank = rank
            max_tag = tag.name
    return findings


def _check_single_tag_not_empty(
    item_name: str,
    tag: _ParsedTagBlock,
    *,
    file_path: str,
) -> SourceFinding | None:
    if tag.name == "param" and (not tag.first_arg or not tag.body_text):
        return _make_finding(
            RULE_J003,
            file_path=file_path,
            line=tag.line_no,
            message=f"'{item_name}' 存在缺少说明文本的空壳 @param 标签",
        )
    if tag.name in {"throws", "exception"} and (not tag.first_arg or not tag.body_text):
        return _make_finding(
            RULE_J003,
            file_path=file_path,
            line=tag.line_no,
            message=f"'{item_name}' 存在缺少异常类型或说明的空壳 @{tag.name} 标签",
        )
    if tag.name in {"return", "author"} and not tag.body_text:
        return _make_finding(
            RULE_J003,
            file_path=file_path,
            line=tag.line_no,
            message=f"'{item_name}' 存在缺少说明文本的空壳 @{tag.name} 标签",
        )
    return None


def _check_j003_empty_and_placeholders(
    item: JavadocItem,
    parsed: _ParsedJavadocContent,
    *,
    file_path: str,
) -> list[SourceFinding]:
    findings: list[SourceFinding] = []
    for offset, raw_line in enumerate(item.raw_text.splitlines()):
        ph = _PLACEHOLDER_RE.search(raw_line)
        if ph is not None:
            findings.append(
                _make_finding(
                    RULE_J003,
                    file_path=file_path,
                    line=item.start_line + offset,
                    message=f"Javadoc 包含未替换的 IDE 模板占位符: {ph.group(0)}",
                )
            )

    for tag in parsed.tags:
        empty_hit = _check_single_tag_not_empty(item.target_name, tag, file_path=file_path)
        if empty_hit is not None:
            findings.append(empty_hit)
    return findings


def _check_j004_param_match(
    item: JavadocItem,
    parsed: _ParsedJavadocContent,
    *,
    file_path: str,
) -> list[SourceFinding]:
    findings: list[SourceFinding] = []
    valid_params = set(item.param_names) if item.target_kind in _PARAM_ALLOWED_KINDS else set()
    valid_type_params = (
        {f"<{name}>" for name in item.type_param_names}
        if item.target_kind in _PARAM_ALLOWED_KINDS
        else set()
    )
    seen: set[str] = set()

    for tag in parsed.tags:
        if tag.name != "param" or not tag.first_arg:
            continue
        arg = tag.first_arg
        if arg in seen:
            findings.append(
                _make_finding(
                    RULE_J004,
                    file_path=file_path,
                    line=tag.line_no,
                    message=f"'{item.target_name}' 的 Javadoc 存在重复的 @param 声明: {arg}",
                )
            )
            continue
        seen.add(arg)

        if arg.startswith("<") and arg.endswith(">"):
            if arg not in valid_type_params:
                findings.append(
                    _make_finding(
                        RULE_J004,
                        file_path=file_path,
                        line=tag.line_no,
                        message=(
                            f"'{item.target_name}' 的 Javadoc @param {arg} "
                            "与真实泛型类型参数声明不一致"
                        ),
                    )
                )
        elif arg not in valid_params:
            findings.append(
                _make_finding(
                    RULE_J004,
                    file_path=file_path,
                    line=tag.line_no,
                    message=f"'{item.target_name}' 的 Javadoc @param '{arg}' 不在真实参数签名中",
                )
            )
    return findings


def _check_j005_void_return(
    item: JavadocItem,
    parsed: _ParsedJavadocContent,
    *,
    file_path: str,
) -> list[SourceFinding]:
    if not item.is_void:
        return []
    findings: list[SourceFinding] = []
    for tag in parsed.tags:
        if tag.name == "return":
            findings.append(
                _make_finding(
                    RULE_J005,
                    file_path=file_path,
                    line=tag.line_no,
                    message=f"void 方法或构造器 '{item.target_name}' 禁止声明 @return 标签",
                )
            )
    return findings


def _sanitize_comment_line(line: str) -> str:
    text = _INLINE_JAVADOC_TAG_RE.sub(" ", line)
    return _INLINE_CODE_SPAN_RE.sub(" ", text)


def _check_line_todo_markers(
    cleaned: str,
    *,
    file_path: str,
    line_no: int,
) -> SourceFinding | None:
    for match in _TODO_MARKER_RE.finditer(cleaned):
        token = match.group(1)
        if token == "TODO":
            if _OWNED_TODO_SUFFIX_RE.match(cleaned[match.end() :]):
                continue
            return _make_finding(
                RULE_J006,
                file_path=file_path,
                line=line_no,
                message="注释中禁止无归属人的裸 TODO 或空 TODO()，请改为 TODO(owner) 或清理",
            )
        return _make_finding(
            RULE_J006,
            file_path=file_path,
            line=line_no,
            message=f"注释中禁止残留临时标记 {token}",
        )
    return None


def _check_line_nosonar(
    cleaned: str,
    *,
    file_path: str,
    line_no: int,
) -> SourceFinding | None:
    ns_match = _NOSONAR_RE.search(cleaned)
    if ns_match is None:
        return None
    reason = ns_match.group(1).rstrip()
    if reason.endswith("*/"):
        reason = reason[:-2]
    if reason.strip(" \t:-—=;,.()[]"):
        return None
    return _make_finding(
        RULE_J007,
        file_path=file_path,
        line=line_no,
        message="禁止使用缺少原因说明的裸 NOSONAR 抑制标记",
    )


def _check_comment_line_markers(
    raw_line: str,
    *,
    file_path: str,
    line_no: int,
    check_j006: bool,
    check_j007: bool,
    out: list[SourceFinding],
) -> None:
    cleaned = _sanitize_comment_line(raw_line)
    if check_j006:
        todo_hit = _check_line_todo_markers(cleaned, file_path=file_path, line_no=line_no)
        if todo_hit is not None:
            out.append(todo_hit)
    if check_j007:
        ns_hit = _check_line_nosonar(cleaned, file_path=file_path, line_no=line_no)
        if ns_hit is not None:
            out.append(ns_hit)


def _check_j006_and_nosonar(
    comments: tuple[JavaCommentItem, ...],
    *,
    file_path: str,
    check_j006: bool,
    check_j007: bool,
) -> list[SourceFinding]:
    findings: list[SourceFinding] = []
    for comment in comments:
        for offset, raw_line in enumerate(comment.text.splitlines()):
            _check_comment_line_markers(
                raw_line,
                file_path=file_path,
                line_no=comment.start_line + offset,
                check_j006=check_j006,
                check_j007=check_j007,
                out=findings,
            )
    return findings


def _check_j007_suppress_warnings(
    parsed_file: ParsedJavaFile,
    *,
    file_path: str,
) -> list[SourceFinding]:
    findings: list[SourceFinding] = []
    for item in parsed_file.suppress_warnings:
        lowered = {val.strip().lower() for val in item.values}
        if "all" in lowered:
            findings.append(
                _make_finding(
                    RULE_J007,
                    file_path=file_path,
                    line=item.start_line,
                    message='禁止使用 @SuppressWarnings("all") 宽泛抑制静态检查',
                )
            )
            continue
        if not item.has_reason_comment:
            findings.append(
                _make_finding(
                    RULE_J007,
                    file_path=file_path,
                    line=item.start_line,
                    message="@SuppressWarnings 必须在同行或前一行附带原因说明注释",
                )
            )
    return findings


def _evaluate_single_javadoc_item(
    item: JavadocItem,
    *,
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    content = _parse_javadoc_content(item)
    if content.is_completely_blank:
        if RULE_J003 in active_rules:
            return [
                _make_finding(
                    RULE_J003,
                    file_path=file_path,
                    line=item.start_line,
                    message=f"'{item.target_name}' 存在纯空白 Javadoc，请补充有效说明或删除",
                )
            ]
        return []

    checkers = (
        (RULE_J001, _check_j001_summary),
        (RULE_J002, _check_j002_structure_and_order),
        (RULE_J003, _check_j003_empty_and_placeholders),
        (RULE_J004, _check_j004_param_match),
        (RULE_J005, _check_j005_void_return),
    )
    findings: list[SourceFinding] = []
    for rule_id, fn in checkers:
        if rule_id in active_rules:
            findings.extend(fn(item, content, file_path=file_path))
    return findings


def evaluate_javadoc_rules(
    parsed_file: ParsedJavaFile,
    *,
    file_path: str,
    active_rules: set[str],
) -> list[SourceFinding]:
    """对单份解析后的 Java 文件执行全部启用的 javadoc:J001~J007 规则检查

    Args:
        parsed_file: tree-sitter-java 解析结果。
        file_path: 目标文件绝对路径字符串。
        active_rules: 当前启用的规则 ID 集合。

    Returns:
        本文件命中的确定性规范问题列表。
    """
    findings: list[SourceFinding] = []
    for item in parsed_file.javadocs:
        findings.extend(
            _evaluate_single_javadoc_item(item, file_path=file_path, active_rules=active_rules)
        )

    check_j006 = RULE_J006 in active_rules
    check_j007 = RULE_J007 in active_rules
    if check_j006 or check_j007:
        findings.extend(
            _check_j006_and_nosonar(
                parsed_file.comments,
                file_path=file_path,
                check_j006=check_j006,
                check_j007=check_j007,
            )
        )
    if check_j007:
        findings.extend(_check_j007_suppress_warnings(parsed_file, file_path=file_path))

    findings.sort(key=lambda f: (f.range.start_line if f.range is not None else 0, f.rule_id))
    return findings
