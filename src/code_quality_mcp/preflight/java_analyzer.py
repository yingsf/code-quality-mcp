"""基于 tree-sitter-java 的 Java / Spring Boot 静态架构预检分析器

严格区分确定性显式 import 依赖（directImports）与同包 AST 标识符候选引用
（samePackageCandidateRefs），使用 Tarjan SCC 提取有界包循环依赖代表路径，
并收集 6 类待智能体语义复核的 Java/Spring 架构风险线索。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tree_sitter_java as tsjava
from tree_sitter import Language, Node, Parser

from code_quality_mcp.preflight.graph_utils import (
    extract_bounded_cycles,
    extract_external_path_sample,
)

_JAVA_LANGUAGE = Language(tsjava.language())

_TYPE_DECL_NODES: frozenset[str] = frozenset(
    {
        "class_declaration",
        "interface_declaration",
        "enum_declaration",
        "record_declaration",
        "annotation_type_declaration",
    }
)

_SPRING_SINGLETON_ANNOTATIONS: frozenset[str] = frozenset(
    {
        "Service",
        "Component",
        "RestController",
        "Controller",
        "Repository",
        "Configuration",
    }
)

_ENTRYPOINT_TYPE_ANNOTATIONS: frozenset[str] = frozenset(
    {
        "RestController",
        "Controller",
        "SpringBootApplication",
        "Configuration",
        "Component",
        "WebFilter",
        "WebServlet",
    }
)

_ENTRYPOINT_METHOD_ANNOTATIONS: frozenset[str] = frozenset(
    {
        "RequestMapping",
        "GetMapping",
        "PostMapping",
        "PutMapping",
        "DeleteMapping",
        "PatchMapping",
        "Scheduled",
        "EventListener",
        "TransactionalEventListener",
        "KafkaListener",
        "RabbitListener",
        "JmsListener",
        "Async",
        "Bean",
    }
)

_INJECTION_ANNOTATIONS: frozenset[str] = frozenset(
    {
        "Autowired",
        "Resource",
        "Inject",
        "Value",
        "PersistenceContext",
    }
)

_UNBOUNDED_EXECUTOR_METHODS: frozenset[str] = frozenset(
    {
        "newCachedThreadPool",
        "newFixedThreadPool",
        "newSingleThreadExecutor",
        "newScheduledThreadPool",
    }
)

_BROAD_CATCH_TYPES: frozenset[str] = frozenset({"Exception", "Throwable", "RuntimeException"})

_LAYER_CONTROLLER_TOKENS: frozenset[str] = frozenset({"controller", "web", "rest", "api"})
_LAYER_SERVICE_TOKENS: frozenset[str] = frozenset({"service", "manager", "application", "biz"})
_LAYER_DATA_TOKENS: frozenset[str] = frozenset({"repository", "repo", "mapper", "dao"})
_LAYER_DOMAIN_TOKENS: frozenset[str] = frozenset({"domain", "entity", "model"})


@dataclass(frozen=True, slots=True)
class _ParsedJavaUnit:
    rel_path: str
    package: str
    imports: tuple[str, ...]
    wildcard_packages: tuple[str, ...]
    public_types: tuple[str, ...]
    all_declared_types: tuple[str, ...]
    entrypoints: tuple[str, ...]
    referenced_identifiers: frozenset[str]
    has_syntax_error: bool


@dataclass(frozen=True, slots=True)
class JavaArchSummary:
    """Java / Spring Boot 静态架构预检结果载体"""

    total_project_files: int
    modified_type_symbols: list[dict[str, Any]]
    direct_imports: dict[str, list[str]]
    same_package_candidate_refs: dict[str, list[str]]
    package_cycles: list[list[str]]
    cycles_truncated: bool
    parse_error_files: list[str]
    risk_cues: dict[str, list[dict[str, Any]]]

    def to_arch_map_dict(self) -> dict[str, Any]:
        """序列化为对外架构映射字典"""
        return {
            "totalProjectJavaFiles": self.total_project_files,
            "modifiedTypeSymbols": self.modified_type_symbols,
            "directImports": self.direct_imports,
            "samePackageCandidateRefs": self.same_package_candidate_refs,
            "samePackageCandidateRefsNote": (
                "基于同包 AST 标识符出现的候选引用，可能含同名局部符号，须人工或智能体核实。"
            ),
            "packageCycles": self.package_cycles,
            "cyclesTruncated": self.cycles_truncated,
            "parseErrorFiles": self.parse_error_files,
        }


def _text(src: bytes, node: Node) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_modifiers_info(src: bytes, node: Node) -> tuple[set[str], list[tuple[str, Node]]]:
    keywords: set[str] = set()
    annotations: list[tuple[str, Node]] = []
    for child in node.children:
        if child.type != "modifiers":
            continue
        for mod in child.children:
            if mod.type in {"annotation", "marker_annotation"}:
                name_node = mod.child_by_field_name("name")
                if name_node is not None:
                    simple = _text(src, name_node).strip().rsplit(".", 1)[-1]
                    annotations.append((simple, mod))
            elif mod.type in {
                "public",
                "protected",
                "private",
                "static",
                "final",
                "abstract",
                "synchronized",
                "volatile",
                "transient",
            }:
                keywords.add(mod.type)
    return keywords, annotations


def _first_scoped_name(src: bytes, node: Node) -> str:
    target = next(
        (sub for sub in node.children if sub.type in {"scoped_identifier", "identifier"}),
        None,
    )
    return _text(src, target).strip() if target is not None else ""


def _parse_package_and_imports(src: bytes, root: Node) -> tuple[str, list[str], list[str]]:
    pkg = ""
    imports: list[str] = []
    wildcards: list[str] = []
    for child in root.children:
        if child.type == "package_declaration":
            pkg = _first_scoped_name(src, child)
        elif child.type == "import_declaration":
            target = _first_scoped_name(src, child)
            if not target:
                continue
            has_star = any(sub.type == "asterisk" for sub in child.children)
            if has_star or _text(src, child).rstrip("; ").endswith(".*"):
                wildcards.append(target)
            else:
                imports.append(target)
    return pkg, imports, wildcards


def _record_type_decl_symbol(
    src: bytes,
    node: Node,
    public_types: list[str],
    all_types: list[str],
    entrypoints: list[str],
) -> None:
    name_node = node.child_by_field_name("name")
    type_name = _text(src, name_node) if name_node is not None else "<anonymous>"
    all_types.append(type_name)
    mods, anns = _extract_modifiers_info(src, node)
    if "public" in mods:
        public_types.append(type_name)
    entrypoints.extend(
        f"{type_name} (@{ann})" for ann, _ in anns if ann in _ENTRYPOINT_TYPE_ANNOTATIONS
    )


def _record_method_entrypoints(src: bytes, node: Node, entrypoints: list[str]) -> None:
    name_node = node.child_by_field_name("name")
    mname = _text(src, name_node) if name_node is not None else "<method>"
    mods, anns = _extract_modifiers_info(src, node)
    if mname == "main" and {"public", "static"} <= mods:
        entrypoints.append("main (public static void main)")
    entrypoints.extend(
        f"{mname} (@{ann})" for ann, _ in anns if ann in _ENTRYPOINT_METHOD_ANNOTATIONS
    )


def _extract_type_symbols_and_entrypoints(
    src: bytes,
    root: Node,
) -> tuple[list[str], list[str], list[str]]:
    public_types: list[str] = []
    all_types: list[str] = []
    entrypoints: list[str] = []

    stack: list[Node] = [root]
    while stack:
        node = stack.pop()
        if node.type in _TYPE_DECL_NODES:
            _record_type_decl_symbol(src, node, public_types, all_types, entrypoints)
        elif node.type == "method_declaration":
            _record_method_entrypoints(src, node, entrypoints)
        stack.extend(reversed(node.children))
    return public_types, all_types, entrypoints


def _collect_identifiers_in_code(src: bytes, root: Node) -> frozenset[str]:
    ids: set[str] = set()
    stack: list[Node] = [root]
    while stack:
        node = stack.pop()
        if node.type in {
            "package_declaration",
            "import_declaration",
            "line_comment",
            "block_comment",
        }:
            continue
        if node.type in {"identifier", "type_identifier"}:
            tok = _text(src, node)
            if tok and tok[0].isupper():
                ids.add(tok)
        stack.extend(reversed(node.children))
    return frozenset(ids)


def _detect_package_layer(pkg: str) -> str | None:
    segs = {seg.lower() for seg in pkg.split(".") if seg}
    if segs & _LAYER_CONTROLLER_TOKENS:
        return "controller"
    if segs & _LAYER_DATA_TOKENS:
        return "repository"
    if segs & _LAYER_SERVICE_TOKENS:
        return "service"
    if segs & _LAYER_DOMAIN_TOKENS:
        return "domain"
    return None


def _layer_violation_reason(src_layer: str, dst_layer: str) -> str | None:
    if src_layer == "controller" and dst_layer == "repository":
        return "controller 直接导入 repository/mapper/dao 层"
    if src_layer == "repository" and dst_layer in {"service", "controller"}:
        return f"数据访问层反向导入 {dst_layer} 层"
    if src_layer == "domain" and dst_layer in {"controller", "service"}:
        return f"领域模型层反向导入 {dst_layer} 层"
    return None


def _scan_layering_signals(
    unit: _ParsedJavaUnit,
    known_type_to_pkg: dict[str, str],
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    src_layer = _detect_package_layer(unit.package)
    if src_layer is None:
        return
    for imp in unit.imports:
        dst_pkg = known_type_to_pkg.get(imp)
        if not dst_pkg or dst_pkg == unit.package:
            continue
        dst_layer = _detect_package_layer(dst_pkg)
        if dst_layer is None:
            continue
        signal = _layer_violation_reason(src_layer, dst_layer)
        if signal is not None:
            cues["layeringSignals"].append(
                {
                    "file": unit.rel_path,
                    "fromLayer": src_layer,
                    "toImport": imp,
                    "reason": signal,
                }
            )


def _check_transactional_method_cues(
    src: bytes,
    mname: str,
    mnode: Node,
    mods: set[str],
    tx_ann: Node,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    if "public" not in mods:
        cues["transactionalProxyCues"].append(
            {
                "location": f"{rel_path}:{mnode.start_point.row + 1}",
                "method": mname,
                "cue": "@Transactional 标注在非 public 方法上（Spring AOP 代理默认不拦截）",
            }
        )
    ann_text = _text(src, tx_ann)
    has_throws = any(ch.type == "throws" for ch in mnode.children)
    if has_throws and "rollbackFor" not in ann_text:
        cues["transactionalProxyCues"].append(
            {
                "location": f"{rel_path}:{mnode.start_point.row + 1}",
                "method": mname,
                "cue": "@Transactional 方法声明了 checked throws 但未显式指定 rollbackFor",
            }
        )


def _collect_class_members_for_tx(
    src: bytes,
    body: Node,
    *,
    is_singleton: bool,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> tuple[set[str], list[tuple[str, Node, set[str], list[tuple[str, Node]]]]]:
    tx_methods: set[str] = set()
    method_nodes: list[tuple[str, Node, set[str], list[tuple[str, Node]]]] = []
    for member in body.children:
        if member.type == "field_declaration" and is_singleton:
            _check_singleton_mutable_field(src, member, rel_path, cues)
        elif member.type == "method_declaration":
            name_node = member.child_by_field_name("name")
            mname = _text(src, name_node) if name_node is not None else ""
            mods, anns = _extract_modifiers_info(src, member)
            method_nodes.append((mname, member, mods, anns))
            if any(an == "Transactional" for an, _ in anns):
                tx_methods.add(mname)
    return tx_methods, method_nodes


def _scan_class_transactional_and_state(
    src: bytes,
    class_node: Node,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    _, class_anns = _extract_modifiers_info(src, class_node)
    is_singleton = bool({name for name, _ in class_anns} & _SPRING_SINGLETON_ANNOTATIONS)
    body = class_node.child_by_field_name("body")
    if body is None:
        return

    tx_methods, method_nodes = _collect_class_members_for_tx(
        src, body, is_singleton=is_singleton, rel_path=rel_path, cues=cues
    )
    for mname, mnode, mods, anns in method_nodes:
        tx_ann = next((ann_node for an, ann_node in anns if an == "Transactional"), None)
        if tx_ann is not None:
            _check_transactional_method_cues(src, mname, mnode, mods, tx_ann, rel_path, cues)
        if tx_methods:
            _scan_method_self_invocation(src, mnode, mname, tx_methods, rel_path, cues)


def _check_singleton_mutable_field(
    src: bytes,
    field_node: Node,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    mods, anns = _extract_modifiers_info(src, field_node)
    if "static" in mods or "final" in mods:
        return
    if {name for name, _ in anns} & _INJECTION_ANNOTATIONS:
        return
    field_name = "<field>"
    for child in field_node.children:
        if child.type == "variable_declarator":
            nnode = child.child_by_field_name("name")
            if nnode is not None:
                field_name = _text(src, nnode)
                break
    cues["singletonMutableFields"].append(
        {
            "location": f"{rel_path}:{field_node.start_point.row + 1}",
            "field": field_name,
            "cue": "Spring 单例 Bean 存在非 final 且未注入的可变实例字段（需核实并发安全）",
        }
    )


def _scan_method_self_invocation(
    src: bytes,
    method_node: Node,
    caller_name: str,
    tx_methods: set[str],
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    body = method_node.child_by_field_name("body")
    if body is None:
        return
    stack: list[Node] = [body]
    seen_targets: set[str] = set()
    while stack:
        node = stack.pop()
        if node.type == "method_invocation":
            name_node = node.child_by_field_name("name")
            obj_node = node.child_by_field_name("object")
            if name_node is not None:
                callee = _text(src, name_node)
                is_self = obj_node is None or _text(src, obj_node).strip() == "this"
                if (
                    is_self
                    and callee in tx_methods
                    and callee != caller_name
                    and callee not in seen_targets
                ):
                    seen_targets.add(callee)
                    cues["transactionalProxyCues"].append(
                        {
                            "location": f"{rel_path}:{node.start_point.row + 1}",
                            "method": f"{caller_name} -> {callee}",
                            "cue": "同类内部调用 @Transactional 方法（可能绕过 Spring 事务代理）",
                        }
                    )
        stack.extend(reversed(node.children))


def _inspect_catch_clause(
    src: bytes,
    node: Node,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    catch_param = next((c for c in node.children if c.type == "catch_formal_parameter"), None)
    if catch_param is None:
        return
    caught_types: list[str] = []
    stack: list[Node] = [catch_param]
    while stack:
        cur = stack.pop()
        if cur.type == "type_identifier":
            caught_types.append(_text(src, cur))
        stack.extend(reversed(cur.children))
    broad = [t for t in caught_types if t in _BROAD_CATCH_TYPES]
    if not broad:
        return
    body = node.child_by_field_name("body")
    has_throw = False
    if body is not None:
        bstack: list[Node] = [body]
        while bstack:
            bcur = bstack.pop()
            if bcur.type == "throw_statement":
                has_throw = True
                break
            bstack.extend(bcur.children)
    cues["broadExceptionHandlers"].append(
        {
            "location": f"{rel_path}:{node.start_point.row + 1}",
            "exceptionType": "|".join(broad),
            "rethrows": has_throw,
        }
    )


def _inspect_method_concurrency_cue(
    src: bytes,
    node: Node,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    name_node = node.child_by_field_name("name")
    obj_node = node.child_by_field_name("object")
    if name_node is None or obj_node is None:
        return
    callee = _text(src, name_node)
    obj_txt = _text(src, obj_node).strip().rsplit(".", 1)[-1]
    loc = f"{rel_path}:{node.start_point.row + 1}"

    if obj_txt == "Executors" and callee in _UNBOUNDED_EXECUTOR_METHODS:
        cues["concurrencyAndResourceCues"].append(
            {
                "location": loc,
                "cue": f"调用 Executors.{callee}(...)（可能存在无界队列或无界线程风险）",
            }
        )
    elif obj_txt == "Thread" and callee == "sleep":
        cues["concurrencyAndResourceCues"].append(
            {"location": loc, "cue": "调用 Thread.sleep(...)，请核实是否阻塞请求或调度线程"}
        )
    elif obj_txt == "CompletableFuture" and callee in {"supplyAsync", "runAsync"}:
        args_node = node.child_by_field_name("arguments")
        arg_count = (
            sum(1 for ch in args_node.children if ch.type not in {"(", ")", ","})
            if args_node is not None
            else 0
        )
        if arg_count <= 1:
            cues["concurrencyAndResourceCues"].append(
                {
                    "location": loc,
                    "cue": (
                        f"CompletableFuture.{callee} 未指定独立 Executor（默认共用 ForkJoinPool）"
                    ),
                }
            )


def _inspect_concurrency_node(
    src: bytes,
    node: Node,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    if node.type == "object_creation_expression":
        type_node = node.child_by_field_name("type")
        if type_node is not None and _text(src, type_node).strip() in {
            "Thread",
            "java.lang.Thread",
        }:
            cues["concurrencyAndResourceCues"].append(
                {
                    "location": f"{rel_path}:{node.start_point.row + 1}",
                    "cue": "直接显式创建 new Thread(...)，请核实是否应改用受管线程池",
                }
            )
        return
    if node.type == "method_invocation":
        _inspect_method_concurrency_cue(src, node, rel_path, cues)


def _mark_remove_if_applicable(src: bytes, node: Node, tl_state: list[int]) -> None:
    if node.type != "method_invocation":
        return
    nnode = node.child_by_field_name("name")
    if nnode is not None and _text(src, nnode) == "remove":
        tl_state[1] = 1


def _scan_single_cue_node(
    src: bytes,
    node: Node,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
    tl_state: list[int],
) -> None:
    ntype = node.type
    if ntype == "class_declaration":
        _scan_class_transactional_and_state(src, node, rel_path, cues)
    elif ntype == "catch_clause":
        _inspect_catch_clause(src, node, rel_path, cues)
    elif ntype in {"object_creation_expression", "method_invocation"}:
        _inspect_concurrency_node(src, node, rel_path, cues)
        _mark_remove_if_applicable(src, node, tl_state)
    elif ntype == "type_identifier" and _text(src, node) == "ThreadLocal":
        if tl_state[0] == 0:
            tl_state[0] = node.start_point.row + 1
    elif ntype == "string_literal":
        sample = extract_external_path_sample(_text(src, node))
        if sample:
            cues["externalPathLiterals"].append(
                {"location": f"{rel_path}:{node.start_point.row + 1}", "literalSample": sample}
            )


def _scan_java_file_cues(
    src: bytes,
    root: Node,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    # 依次记录首个 ThreadLocal 行号与是否存在 remove() 调用标志
    tl_state = [0, 0]
    stack: list[Node] = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR":
            continue
        _scan_single_cue_node(src, node, rel_path, cues, tl_state)
        stack.extend(reversed(node.children))

    if tl_state[0] > 0 and tl_state[1] == 0:
        cues["concurrencyAndResourceCues"].append(
            {
                "location": f"{rel_path}:{tl_state[0]}",
                "cue": "使用 ThreadLocal 但未观测到对应 remove() 调用（需核实内存泄漏风险）",
            }
        )


def _parse_single_java_unit(
    java_path: Path,
    project_root: Path,
    parser: Parser,
) -> tuple[_ParsedJavaUnit, bytes, Node] | None:
    try:
        raw_bytes = java_path.read_bytes()
    except OSError:
        return None
    tree = parser.parse(raw_bytes)
    root = tree.root_node
    pkg, imports, wildcards = _parse_package_and_imports(raw_bytes, root)
    pub_types, all_types, entrypoints = _extract_type_symbols_and_entrypoints(raw_bytes, root)
    ref_ids = _collect_identifiers_in_code(raw_bytes, root)
    unit = _ParsedJavaUnit(
        rel_path=java_path.relative_to(project_root).as_posix(),
        package=pkg,
        imports=tuple(imports),
        wildcard_packages=tuple(wildcards),
        public_types=tuple(pub_types),
        all_declared_types=tuple(all_types),
        entrypoints=tuple(entrypoints),
        referenced_identifiers=ref_ids,
        has_syntax_error=root.has_error,
    )
    return unit, raw_bytes, root


def _match_single_import_fqn(
    imp: str,
    fqn_to_rel: dict[str, str],
) -> tuple[str | None, str | None]:
    if imp in fqn_to_rel:
        pkg = imp.rsplit(".", 1)[0] if "." in imp else None
        return fqn_to_rel[imp], pkg
    if "." in imp:
        parent_fqn = imp.rsplit(".", 1)[0]
        if parent_fqn in fqn_to_rel:
            pkg = parent_fqn.rsplit(".", 1)[0] if "." in parent_fqn else None
            return fqn_to_rel[parent_fqn], pkg
    return None, None


def _resolve_import_targets(
    unit: _ParsedJavaUnit,
    fqn_to_rel: dict[str, str],
    pkg_to_rels: dict[str, set[str]],
) -> tuple[set[str], set[str]]:
    direct_files: set[str] = set()
    dep_packages: set[str] = set()
    for imp in unit.imports:
        target_rel, pkg = _match_single_import_fqn(imp, fqn_to_rel)
        if target_rel and target_rel != unit.rel_path:
            direct_files.add(target_rel)
        if pkg:
            dep_packages.add(pkg)

    for wpkg in unit.wildcard_packages:
        if wpkg in pkg_to_rels:
            dep_packages.add(wpkg)
            direct_files.update(rel for rel in pkg_to_rels[wpkg] if rel != unit.rel_path)
    dep_packages.discard(unit.package)
    return direct_files, dep_packages


def _collect_same_package_candidates(
    unit: _ParsedJavaUnit,
    units_by_rel: dict[str, _ParsedJavaUnit],
    pkg_to_rels: dict[str, set[str]],
    direct_callers: set[str],
) -> list[str]:
    if not unit.package or not unit.all_declared_types:
        return []
    declared_set = set(unit.all_declared_types)
    candidates: list[str] = []
    for sibling_rel in sorted(pkg_to_rels.get(unit.package, ())):
        if sibling_rel == unit.rel_path or sibling_rel in direct_callers:
            continue
        sib_unit = units_by_rel.get(sibling_rel)
        if sib_unit is not None and (sib_unit.referenced_identifiers & declared_set):
            candidates.append(sibling_rel)
    return candidates


def _index_all_java_units(
    all_java_files: Sequence[Path],
    target_rel_set: set[str],
    project_root: Path,
    cues: dict[str, list[dict[str, Any]]],
) -> tuple[
    dict[str, _ParsedJavaUnit],
    dict[str, str],
    dict[str, str],
    dict[str, set[str]],
    list[str],
]:
    parser = Parser(_JAVA_LANGUAGE)
    units_by_rel: dict[str, _ParsedJavaUnit] = {}
    fqn_to_rel: dict[str, str] = {}
    known_type_to_pkg: dict[str, str] = {}
    pkg_to_rels: dict[str, set[str]] = {}
    parse_errors: list[str] = []

    for jpath in all_java_files:
        parsed = _parse_single_java_unit(jpath, project_root, parser)
        if parsed is None:
            parse_errors.append(jpath.relative_to(project_root).as_posix())
            continue
        unit, raw_bytes, root = parsed
        units_by_rel[unit.rel_path] = unit
        if unit.has_syntax_error:
            parse_errors.append(unit.rel_path)
        if unit.package:
            pkg_to_rels.setdefault(unit.package, set()).add(unit.rel_path)
        for tname in unit.all_declared_types:
            fqn = f"{unit.package}.{tname}" if unit.package else tname
            fqn_to_rel[fqn] = unit.rel_path
            known_type_to_pkg[fqn] = unit.package
        if unit.rel_path in target_rel_set:
            _scan_java_file_cues(raw_bytes, root, unit.rel_path, cues)
    return units_by_rel, fqn_to_rel, known_type_to_pkg, pkg_to_rels, parse_errors


def _build_reverse_direct_and_pkg_graph(
    units_by_rel: dict[str, _ParsedJavaUnit],
    fqn_to_rel: dict[str, str],
    known_type_to_pkg: dict[str, str],
    pkg_to_rels: dict[str, set[str]],
    target_rel_set: set[str],
    cues: dict[str, list[dict[str, Any]]],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    reverse_direct: dict[str, set[str]] = {rel: set() for rel in target_rel_set}
    package_adj: dict[str, set[str]] = {pkg: set() for pkg in pkg_to_rels}

    for unit in units_by_rel.values():
        direct_files, dep_pkgs = _resolve_import_targets(unit, fqn_to_rel, pkg_to_rels)
        for target_rel in direct_files:
            if target_rel in reverse_direct:
                reverse_direct[target_rel].add(unit.rel_path)
        if unit.package and dep_pkgs:
            package_adj.setdefault(unit.package, set()).update(dep_pkgs)
        if unit.rel_path in target_rel_set:
            _scan_layering_signals(unit, known_type_to_pkg, cues)
    return reverse_direct, package_adj


def analyze_java_architecture_sync(
    all_java_files: Sequence[Path],
    target_java_files: Sequence[Path],
    project_root: Path,
) -> JavaArchSummary:
    """在工作线程中同步分析全仓 Java 显式导入图、同包候选引用、包环路与架构风险线索

    Args:
        all_java_files: 项目全部 Java 源文件路径集合。
        target_java_files: 本次审查聚焦的变更或目标 Java 源文件集合。
        project_root: 规范化后的项目根目录。

    Returns:
        结构化的 Java 架构预检摘要，严格区分显式 import 与同包候选引用。
    """
    target_rel_set = {p.relative_to(project_root).as_posix() for p in target_java_files}
    cues: dict[str, list[dict[str, Any]]] = {
        "transactionalProxyCues": [],
        "singletonMutableFields": [],
        "broadExceptionHandlers": [],
        "concurrencyAndResourceCues": [],
        "layeringSignals": [],
        "externalPathLiterals": [],
    }
    units_by_rel, fqn_to_rel, known_type_to_pkg, pkg_to_rels, parse_errors = _index_all_java_units(
        all_java_files, target_rel_set, project_root, cues
    )
    reverse_direct, package_adj = _build_reverse_direct_and_pkg_graph(
        units_by_rel, fqn_to_rel, known_type_to_pkg, pkg_to_rels, target_rel_set, cues
    )

    same_pkg_refs: dict[str, list[str]] = {}
    symbols: list[dict[str, Any]] = []
    target_packages: set[str] = set()

    for rel in sorted(target_rel_set):
        target_unit = units_by_rel.get(rel)
        if target_unit is None:
            continue
        if target_unit.package:
            target_packages.add(target_unit.package)
        symbols.append(
            {
                "file": rel,
                "package": target_unit.package,
                "publicTypes": list(target_unit.public_types),
                "entrypoints": list(target_unit.entrypoints),
            }
        )
        same_pkg_refs[rel] = _collect_same_package_candidates(
            target_unit, units_by_rel, pkg_to_rels, reverse_direct.get(rel, set())
        )

    pkg_cycles, cycles_truncated = extract_bounded_cycles(package_adj, target_packages)

    return JavaArchSummary(
        total_project_files=len(all_java_files),
        modified_type_symbols=symbols,
        direct_imports={rel: sorted(callers) for rel, callers in sorted(reverse_direct.items())},
        same_package_candidate_refs=same_pkg_refs,
        package_cycles=pkg_cycles,
        cycles_truncated=cycles_truncated,
        parse_error_files=sorted(set(parse_errors)),
        risk_cues=cues,
    )
