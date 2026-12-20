"""基于 tree-sitter-java 的 Java 源码 Javadoc、注释与抑制注解解析器

精准提取挂接至类型、方法、构造器、record 组件与字段的 Javadoc（过滤装饰墙与游离文件头），
并采集全部普通注释与 @SuppressWarnings 注解供 J001~J007 确定性规则引擎校验。
"""

from __future__ import annotations

from dataclasses import dataclass

import tree_sitter_java as tsjava
from tree_sitter import Language, Node, Parser

_JAVA_LANGUAGE = Language(tsjava.language())

_CONTAINER_NODE_TYPES: frozenset[str] = frozenset(
    {
        "program",
        "class_body",
        "interface_body",
        "enum_body",
        "enum_body_declarations",
        "annotation_type_body",
    }
)

_DECL_NODE_TO_KIND: dict[str, str] = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "annotation_type_declaration": "annotation_type",
    "method_declaration": "method",
    "constructor_declaration": "constructor",
    "compact_constructor_declaration": "compact_constructor",
    "field_declaration": "field",
    "constant_declaration": "field",
    "enum_constant": "enum_constant",
    "annotation_type_element_declaration": "method",
    "package_declaration": "package",
}


@dataclass(frozen=True, slots=True)
class JavadocItem:
    """挂接在合法 Java 声明上的单条 Javadoc 及其目标签名信息"""

    target_kind: str
    target_name: str
    raw_text: str
    start_line: int
    end_line: int
    start_col: int
    param_names: tuple[str, ...] = ()
    type_param_names: tuple[str, ...] = ()
    is_void: bool = False


@dataclass(frozen=True, slots=True)
class JavaCommentItem:
    """源码中出现的单条注释节点（行注释、块注释或 Javadoc）"""

    kind: str
    text: str
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class SuppressWarningsItem:
    """源码中的 @SuppressWarnings 注解及其上下文注释状态"""

    start_line: int
    end_line: int
    values: tuple[str, ...]
    has_reason_comment: bool


@dataclass(frozen=True, slots=True)
class ParsedJavaFile:
    """单份 Java 源码解析产出的注释、Javadoc 与抑制注解结构化视图"""

    javadocs: tuple[JavadocItem, ...]
    comments: tuple[JavaCommentItem, ...]
    suppress_warnings: tuple[SuppressWarningsItem, ...]
    has_syntax_error: bool = False


def _node_text(source_bytes: bytes, node: Node) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _is_javadoc_text(text: str) -> bool:
    if len(text) < 5 or not text.startswith("/**") or not text.endswith("*/"):
        return False
    # 排除 /*** ... ***/ 装饰性分隔墙（至少 3 个连续 *）
    return not text.startswith("/***")


def _find_direct_child(node: Node, field_name: str, child_type: str) -> Node | None:
    found = node.child_by_field_name(field_name)
    if found is not None:
        return found
    return next((child for child in node.children if child.type == child_type), None)


def _extract_single_param_name(source_bytes: bytes, param_node: Node) -> str | None:
    if param_node.type == "formal_parameter":
        name_node = param_node.child_by_field_name("name")
        return _node_text(source_bytes, name_node) if name_node is not None else None
    if param_node.type == "spread_parameter":
        return _extract_spread_param_name(source_bytes, param_node)
    return None


def _extract_formal_param_names(source_bytes: bytes, decl_node: Node) -> tuple[str, ...]:
    params_node = _find_direct_child(decl_node, "parameters", "formal_parameters")
    if params_node is None:
        return ()

    names: list[str] = []
    for child in params_node.children:
        # Java 8+ 接收者参数 (Foo this) 不计入 @param 签名
        if child.type == "receiver_parameter":
            continue
        pname = _extract_single_param_name(source_bytes, child)
        if pname:
            names.append(pname)
    return tuple(names)


def _extract_spread_param_name(source_bytes: bytes, spread_node: Node) -> str | None:
    for sub in spread_node.children:
        if sub.type == "variable_declarator":
            name_node = sub.child_by_field_name("name")
            if name_node is not None:
                return _node_text(source_bytes, name_node)
    for sub in reversed(spread_node.children):
        if sub.type == "identifier":
            return _node_text(source_bytes, sub)
    return None


def _extract_type_param_names(source_bytes: bytes, decl_node: Node) -> tuple[str, ...]:
    tp_node = _find_direct_child(decl_node, "type_parameters", "type_parameters")
    if tp_node is None:
        return ()

    names: list[str] = []
    for child in tp_node.children:
        if child.type != "type_parameter":
            continue
        tid = next((sub for sub in child.children if sub.type == "type_identifier"), None)
        if tid is not None:
            names.append(_node_text(source_bytes, tid))
    return tuple(names)


def _extract_field_decl_name(source_bytes: bytes, decl_node: Node) -> str:
    for child in decl_node.children:
        if child.type == "variable_declarator":
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                return _node_text(source_bytes, name_node)
    return "<field>"


def _extract_decl_name(source_bytes: bytes, decl_node: Node, kind: str) -> str:
    if kind == "package":
        target = next(
            (c for c in decl_node.children if c.type in {"scoped_identifier", "identifier"}),
            None,
        )
        return _node_text(source_bytes, target) if target is not None else "package"
    if kind == "field":
        return _extract_field_decl_name(source_bytes, decl_node)
    name_node = _find_direct_child(decl_node, "name", "identifier")
    return _node_text(source_bytes, name_node) if name_node is not None else f"<{kind}>"


def _is_void_declaration(decl_node: Node, kind: str) -> bool:
    if kind in {"constructor", "compact_constructor"}:
        return True
    if kind != "method":
        return False
    ret_type = decl_node.child_by_field_name("type")
    if ret_type is not None:
        return ret_type.type == "void_type"
    return any(child.type == "void_type" for child in decl_node.children)


def _collect_string_fragments(source_bytes: bytes, node: Node, out: list[str]) -> None:
    if node.type == "string_fragment":
        out.append(_node_text(source_bytes, node))
        return
    for child in node.children:
        _collect_string_fragments(source_bytes, child, out)


def _is_suppress_warnings_annotation(source_bytes: bytes, node: Node) -> bool:
    if node.type not in {"annotation", "marker_annotation"}:
        return False
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return False
    name_text = _node_text(source_bytes, name_node).strip()
    return name_text == "SuppressWarnings" or name_text.endswith(".SuppressWarnings")


def _extract_comment_reason_text(comment: JavaCommentItem) -> str:
    text = comment.text.strip()
    if comment.kind == "line":
        return text[2:].strip()
    if comment.kind == "block":
        inner = text[2:-2] if text.startswith("/*") and text.endswith("*/") else text
        return inner.strip(" *\t\r\n")
    return ""


def _collect_comments_and_annotations(
    source_bytes: bytes,
    root: Node,
) -> tuple[list[JavaCommentItem], list[tuple[int, int, tuple[str, ...]]]]:
    comments: list[JavaCommentItem] = []
    raw_suppress: list[tuple[int, int, tuple[str, ...]]] = []
    stack: list[Node] = [root]
    while stack:
        node = stack.pop()
        ntype = node.type
        if ntype == "line_comment":
            comments.append(
                JavaCommentItem(
                    kind="line",
                    text=_node_text(source_bytes, node),
                    start_line=node.start_point.row + 1,
                    end_line=node.end_point.row + 1,
                )
            )
        elif ntype == "block_comment":
            txt = _node_text(source_bytes, node)
            ckind = "javadoc" if _is_javadoc_text(txt) else "block"
            comments.append(
                JavaCommentItem(
                    kind=ckind,
                    text=txt,
                    start_line=node.start_point.row + 1,
                    end_line=node.end_point.row + 1,
                )
            )
        elif _is_suppress_warnings_annotation(source_bytes, node):
            vals: list[str] = []
            args_node = node.child_by_field_name("arguments")
            if args_node is not None:
                _collect_string_fragments(source_bytes, args_node, vals)
            raw_suppress.append((node.start_point.row + 1, node.end_point.row + 1, tuple(vals)))
        stack.extend(reversed(node.children))
    comments.sort(key=lambda item: (item.start_line, item.end_line))
    raw_suppress.sort(key=lambda item: item[0])
    return comments, raw_suppress


def _build_suppress_items(
    comments: list[JavaCommentItem],
    raw_suppress: list[tuple[int, int, tuple[str, ...]]],
) -> tuple[SuppressWarningsItem, ...]:
    reason_lines: set[int] = set()
    for comment in comments:
        # 方法自身的 Javadoc 不算作 @SuppressWarnings 的抑制原因注释
        if comment.kind == "javadoc":
            continue
        if not _extract_comment_reason_text(comment):
            continue
        reason_lines.add(comment.start_line)
        reason_lines.add(comment.end_line)

    items: list[SuppressWarningsItem] = []
    for start_line, end_line, vals in raw_suppress:
        has_reason = (start_line in reason_lines) or ((start_line - 1) in reason_lines)
        items.append(
            SuppressWarningsItem(
                start_line=start_line,
                end_line=end_line,
                values=vals,
                has_reason_comment=has_reason,
            )
        )
    return tuple(items)


def _build_javadoc_item(
    source_bytes: bytes,
    pending: Node,
    decl_node: Node,
    *,
    kind: str,
    enclosing_record_params: tuple[str, ...],
) -> JavadocItem:
    params = (
        enclosing_record_params
        if kind == "compact_constructor"
        else _extract_formal_param_names(source_bytes, decl_node)
    )
    return JavadocItem(
        target_kind=kind,
        target_name=_extract_decl_name(source_bytes, decl_node, kind),
        raw_text=_node_text(source_bytes, pending),
        start_line=pending.start_point.row + 1,
        end_line=pending.end_point.row + 1,
        start_col=pending.start_point.column,
        param_names=params,
        type_param_names=_extract_type_param_names(source_bytes, decl_node),
        is_void=_is_void_declaration(decl_node, kind),
    )


def _attach_and_descend_decl(
    source_bytes: bytes,
    child: Node,
    pending: Node | None,
    *,
    kind: str,
    is_package_info: bool,
    enclosing_record_params: tuple[str, ...],
    out: list[JavadocItem],
) -> None:
    if pending is not None and (kind != "package" or is_package_info):
        out.append(
            _build_javadoc_item(
                source_bytes,
                pending,
                child,
                kind=kind,
                enclosing_record_params=enclosing_record_params,
            )
        )
    next_rec_params = (
        _extract_formal_param_names(source_bytes, child)
        if child.type == "record_declaration"
        else enclosing_record_params
    )
    _walk_children(
        source_bytes,
        child,
        is_package_info=is_package_info,
        enclosing_record_params=next_rec_params,
        out=out,
    )


def _walk_container_children(
    source_bytes: bytes,
    node: Node,
    *,
    is_package_info: bool,
    enclosing_record_params: tuple[str, ...],
    out: list[JavadocItem],
) -> None:
    pending: Node | None = None
    for child in node.children:
        ctype = child.type
        if ctype == "block_comment":
            pending = child if _is_javadoc_text(_node_text(source_bytes, child)) else None
            continue
        if ctype == "line_comment":
            continue

        kind = _DECL_NODE_TO_KIND.get(ctype)
        if kind is not None:
            _attach_and_descend_decl(
                source_bytes,
                child,
                pending,
                kind=kind,
                is_package_info=is_package_info,
                enclosing_record_params=enclosing_record_params,
                out=out,
            )
            pending = None
            continue

        # 遇到 import_declaration 等非声明兄弟节点时清空挂接候选，隔离游离头注释
        if ctype not in {"{", "}", ",", ";"}:
            pending = None
        _walk_children(
            source_bytes,
            child,
            is_package_info=is_package_info,
            enclosing_record_params=enclosing_record_params,
            out=out,
        )


def _walk_children(
    source_bytes: bytes,
    node: Node,
    *,
    is_package_info: bool,
    enclosing_record_params: tuple[str, ...],
    out: list[JavadocItem],
) -> None:
    for child in node.children:
        _walk_javadocs(
            source_bytes,
            child,
            is_package_info=is_package_info,
            enclosing_record_params=enclosing_record_params,
            out=out,
        )


def _walk_javadocs(
    source_bytes: bytes,
    node: Node,
    *,
    is_package_info: bool,
    enclosing_record_params: tuple[str, ...],
    out: list[JavadocItem],
) -> None:
    if node.type in _CONTAINER_NODE_TYPES:
        _walk_container_children(
            source_bytes,
            node,
            is_package_info=is_package_info,
            enclosing_record_params=enclosing_record_params,
            out=out,
        )
        return

    next_rec_params = (
        _extract_formal_param_names(source_bytes, node)
        if node.type == "record_declaration"
        else enclosing_record_params
    )
    _walk_children(
        source_bytes,
        node,
        is_package_info=is_package_info,
        enclosing_record_params=next_rec_params,
        out=out,
    )


def parse_java_source(
    source_text: str,
    *,
    file_name: str = "",
) -> ParsedJavaFile:
    """解析单份 Java 源码，提取已挂接的 Javadoc、全部注释与抑制注解

    Args:
        source_text: Java 源码完整文本。
        file_name: 可选文件名（用于识别 package-info.java 包级 Javadoc）。

    Returns:
        结构化的 ParsedJavaFile 对象，语法受损文件仍尽最大努力返回已解析部分。
    """
    source_bytes = source_text.encode("utf-8")
    parser = Parser(_JAVA_LANGUAGE)
    tree = parser.parse(source_bytes)
    root = tree.root_node

    is_package_info = file_name == "package-info.java"
    javadocs: list[JavadocItem] = []
    _walk_javadocs(
        source_bytes,
        root,
        is_package_info=is_package_info,
        enclosing_record_params=(),
        out=javadocs,
    )
    comments, raw_suppress = _collect_comments_and_annotations(source_bytes, root)
    suppress_items = _build_suppress_items(comments, raw_suppress)

    return ParsedJavaFile(
        javadocs=tuple(javadocs),
        comments=tuple(comments),
        suppress_warnings=suppress_items,
        has_syntax_error=root.has_error,
    )
