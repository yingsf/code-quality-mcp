"""Python AST 模块依赖图、循环依赖提取与架构风险线索分析器"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_quality_mcp.preflight.graph_utils import (
    extract_bounded_cycles,
    extract_external_path_sample,
)

_BENIGN_TOPLEVEL_CALLS: frozenset[str] = frozenset(
    {
        "TypeVar",
        "ParamSpec",
        "TypeVarTuple",
        "NewType",
        "namedtuple",
        "NamedTuple",
        "TypedDict",
        "dataclass",
        "field",
        "Field",
        "frozenset",
        "set",
        "tuple",
        "list",
        "dict",
        "Path",
        "PurePath",
        "PurePosixPath",
        "PureWindowsPath",
        "compile",
        "getLogger",
        "Enum",
        "IntEnum",
        "StrEnum",
    }
)

_BLOCKING_CALL_NAMES: frozenset[str] = frozenset(
    {
        "time.sleep",
        "subprocess.run",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.Popen",
        "urllib.request.urlopen",
        "requests.get",
        "requests.post",
        "requests.put",
        "requests.delete",
        "requests.patch",
        "requests.request",
        "httpx.get",
        "httpx.post",
        "input",
    }
)

_ENTRYPOINT_DECORATOR_TAGS: tuple[str, ...] = (
    "tool",
    "prompt",
    "resource",
    "route",
    "get",
    "post",
    "command",
)


@dataclass(frozen=True, slots=True)
class PythonArchSummary:
    """Python 源码静态架构预检结果载体"""

    total_project_files: int
    target_symbols: list[dict[str, Any]]
    direct_importers: dict[str, list[str]]
    import_cycles: list[list[str]]
    cycles_truncated: bool
    parse_error_files: list[str]
    risk_cues: dict[str, list[dict[str, Any]]]

    def to_arch_map_dict(self) -> dict[str, Any]:
        """序列化为架构映射字典"""
        return {
            "totalProjectPythonFiles": self.total_project_files,
            "modifiedModuleSymbols": self.target_symbols,
            "directImporters": self.direct_importers,
            "importCycles": self.import_cycles,
            "cyclesTruncated": self.cycles_truncated,
            "parseErrorFiles": self.parse_error_files,
        }


def _path_to_module_name(file_path: Path, project_root: Path) -> str:
    rel = file_path.relative_to(project_root)
    parts = list(rel.parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if not parts:
        return file_path.stem
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = Path(parts[-1]).stem
    return ".".join(parts) if parts else "__init__"


def _call_dotted_name(call_node: ast.Call) -> str:
    func = call_node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parts: list[str] = [func.attr]
        cur: ast.expr = func.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _decorator_dotted_name(dec: ast.expr) -> str:
    if isinstance(dec, ast.Call):
        return _call_dotted_name(dec)
    if isinstance(dec, ast.Attribute):
        return dec.attr
    if isinstance(dec, ast.Name):
        return dec.id
    return ""


def _resolve_relative_import(
    current_module: str,
    is_pkg_init: bool,
    level: int,
    mod: str | None,
) -> str:
    anchor_parts = current_module.split(".") if is_pkg_init else current_module.split(".")[:-1]
    ascend = max(0, level - 1)
    base = anchor_parts[: max(0, len(anchor_parts) - ascend)]
    if mod:
        base.extend(mod.split("."))
    return ".".join(p for p in base if p)


def _extract_import_from_targets(
    node: ast.ImportFrom,
    *,
    current_module: str,
    is_pkg_init: bool,
) -> set[str]:
    base = (
        _resolve_relative_import(current_module, is_pkg_init, node.level, node.module)
        if node.level > 0
        else (node.module or "")
    )
    if not base:
        return set()
    targets = {base}
    for alias in node.names:
        if alias.name != "*":
            targets.add(f"{base}.{alias.name}")
    return targets


def _extract_imports_from_tree(
    tree: ast.Module,
    *,
    current_module: str,
    is_pkg_init: bool,
) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.update(
                _extract_import_from_targets(
                    node,
                    current_module=current_module,
                    is_pkg_init=is_pkg_init,
                )
            )
    return imported


def _extract_decorated_entrypoints(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[str]:
    hits: list[str] = []
    for dec in stmt.decorator_list:
        dec_name = _decorator_dotted_name(dec)
        if any(tag in dec_name for tag in _ENTRYPOINT_DECORATOR_TAGS):
            hits.append(f"{stmt.name} (@{dec_name})")
    return hits


def _collect_public_symbols(tree: ast.Module, rel_path: str) -> dict[str, Any]:
    classes: list[str] = []
    functions: list[str] = []
    entrypoints: list[str] = []

    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef) and not stmt.name.startswith("_"):
            classes.append(stmt.name)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not stmt.name.startswith("_"):
                prefix = "async def " if isinstance(stmt, ast.AsyncFunctionDef) else "def "
                functions.append(f"{prefix}{stmt.name}")
            entrypoints.extend(_extract_decorated_entrypoints(stmt))

    return {
        "file": rel_path,
        "publicClasses": classes,
        "publicFunctions": functions,
        "decoratedEntrypoints": entrypoints,
    }


def _collect_docstring_node_ids(tree: ast.Module) -> set[int]:
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            doc_ids.add(id(first.value))
    return doc_ids


def _scan_toplevel_side_effects(
    tree: ast.Module,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    for stmt in tree.body:
        if not isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign)):
            continue
        if not isinstance(stmt.value, ast.Call):
            continue
        dotted = _call_dotted_name(stmt.value)
        short = dotted.split(".")[-1] if dotted else ""
        if short not in _BENIGN_TOPLEVEL_CALLS:
            cues["importTimeSideEffects"].append(
                {"location": f"{rel_path}:{stmt.lineno}", "call": dotted or "<call>"}
            )


def _format_except_type(exc_type: ast.expr | None) -> str:
    if exc_type is None:
        return "<bare-except>"
    if isinstance(exc_type, ast.Name):
        return exc_type.id
    if isinstance(exc_type, ast.Tuple):
        names = [el.id for el in exc_type.elts if isinstance(el, ast.Name)]
        if "BaseException" in names:
            return "BaseException"
        if "Exception" in names:
            return "Exception"
    return "specific"


def _check_mutable_defaults(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    all_defaults = [
        *func_node.args.defaults,
        *(d for d in func_node.args.kw_defaults if d is not None),
    ]
    for default_expr in all_defaults:
        is_mut_literal = isinstance(default_expr, (ast.List, ast.Dict, ast.Set))
        is_mut_call = isinstance(default_expr, ast.Call) and _call_dotted_name(default_expr) in {
            "list",
            "dict",
            "set",
        }
        if is_mut_literal or is_mut_call:
            cues["mutableDefaults"].append(
                {
                    "location": f"{rel_path}:{func_node.lineno}",
                    "function": func_node.name,
                }
            )


def _inspect_non_scope_cue(
    child: ast.AST,
    rel_path: str,
    docstring_nodes: set[int],
    cues: dict[str, list[dict[str, Any]]],
    *,
    in_async: bool,
) -> None:
    if isinstance(child, ast.Call) and in_async:
        dotted = _call_dotted_name(child)
        if dotted in _BLOCKING_CALL_NAMES:
            cues["blockingCallsInAsync"].append(
                {"location": f"{rel_path}:{child.lineno}", "call": dotted}
            )
        return

    if isinstance(child, ast.ExceptHandler):
        exc_name = _format_except_type(child.type)
        if exc_name in {"<bare-except>", "Exception", "BaseException"}:
            has_raise = any(isinstance(sub, ast.Raise) for sub in ast.walk(child))
            cues["broadExceptionHandlers"].append(
                {
                    "location": f"{rel_path}:{child.lineno}",
                    "exceptionType": exc_name,
                    "reraises": has_raise,
                }
            )
        return

    if (
        isinstance(child, ast.Constant)
        and isinstance(child.value, str)
        and id(child) not in docstring_nodes
    ):
        sample = extract_external_path_sample(child.value)
        if sample:
            cues["externalPathLiterals"].append(
                {"location": f"{rel_path}:{child.lineno}", "literalSample": sample}
            )


def _scan_ast_nodes_for_cues(
    node: ast.AST,
    rel_path: str,
    docstring_nodes: set[int],
    cues: dict[str, list[dict[str, Any]]],
    *,
    in_async: bool,
) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.AsyncFunctionDef):
            _check_mutable_defaults(child, rel_path, cues)
            next_async = True
        elif isinstance(child, ast.FunctionDef):
            _check_mutable_defaults(child, rel_path, cues)
            next_async = False
        elif isinstance(child, ast.Lambda):
            next_async = False
        else:
            next_async = in_async
            _inspect_non_scope_cue(child, rel_path, docstring_nodes, cues, in_async=in_async)

        _scan_ast_nodes_for_cues(child, rel_path, docstring_nodes, cues, in_async=next_async)


def _match_known_module_prefix(
    imp: str,
    src_mod: str,
    known_modules: set[str],
) -> str | None:
    parts = imp.split(".")
    for length in range(len(parts), 0, -1):
        candidate = ".".join(parts[:length])
        if candidate in known_modules and candidate != src_mod:
            return candidate
    return None


def _parse_project_modules(
    all_py_files: Sequence[Path],
    project_root: Path,
) -> tuple[dict[str, str], dict[Path, str], dict[Path, ast.Module], list[str]]:
    module_to_rel: dict[str, str] = {}
    path_to_module: dict[Path, str] = {}
    parsed_trees: dict[Path, ast.Module] = {}
    parse_errors: list[str] = []

    for py_path in all_py_files:
        rel_str = py_path.relative_to(project_root).as_posix()
        mod_name = _path_to_module_name(py_path, project_root)
        module_to_rel[mod_name] = rel_str
        path_to_module[py_path] = mod_name
        try:
            parsed_trees[py_path] = ast.parse(py_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            parse_errors.append(rel_str)
            continue
    return module_to_rel, path_to_module, parsed_trees, parse_errors


def _build_import_adjacency(
    parsed_trees: dict[Path, ast.Module],
    path_to_module: dict[Path, str],
    known_modules: set[str],
) -> dict[str, set[str]]:
    adj: dict[str, set[str]] = {mod: set() for mod in known_modules}
    for py_path, tree in parsed_trees.items():
        src_mod = path_to_module[py_path]
        raw_imports = _extract_imports_from_tree(
            tree,
            current_module=src_mod,
            is_pkg_init=(py_path.name == "__init__.py"),
        )
        for imp in raw_imports:
            matched = _match_known_module_prefix(imp, src_mod, known_modules)
            if matched is not None:
                adj[src_mod].add(matched)
    return adj


def analyze_python_architecture_sync(
    all_py_files: Sequence[Path],
    target_py_files: Sequence[Path],
    project_root: Path,
) -> PythonArchSummary:
    """在工作线程中同步分析全仓 Python 模块依赖、环路及目标文件风险线索

    Args:
        all_py_files: 项目全部 Python 源文件路径集合。
        target_py_files: 本次审查聚焦的变更或目标 Python 源文件集合。
        project_root: 规范化后的项目根目录。

    Returns:
        包含模块符号、直接上游导入方、有界环路与风险线索的预检摘要。
    """
    module_to_rel, path_to_module, parsed_trees, parse_errors = _parse_project_modules(
        all_py_files, project_root
    )
    adj = _build_import_adjacency(parsed_trees, path_to_module, set(module_to_rel.keys()))
    target_modules = {path_to_module[p] for p in target_py_files if p in path_to_module}

    reverse_importers: dict[str, list[str]] = {}
    symbols: list[dict[str, Any]] = []
    cues: dict[str, list[dict[str, Any]]] = {
        "importTimeSideEffects": [],
        "blockingCallsInAsync": [],
        "broadExceptionHandlers": [],
        "mutableDefaults": [],
        "externalPathLiterals": [],
    }

    for tgt_path in target_py_files:
        tgt_mod = path_to_module.get(tgt_path)
        tgt_rel = tgt_path.relative_to(project_root).as_posix()
        if tgt_mod:
            reverse_importers[tgt_rel] = sorted(
                module_to_rel[caller]
                for caller, deps in adj.items()
                if tgt_mod in deps and module_to_rel[caller] != tgt_rel
            )
        tree = parsed_trees.get(tgt_path)
        if tree is not None:
            symbols.append(_collect_public_symbols(tree, tgt_rel))
            doc_ids = _collect_docstring_node_ids(tree)
            _scan_toplevel_side_effects(tree, tgt_rel, cues)
            _scan_ast_nodes_for_cues(tree, tgt_rel, doc_ids, cues, in_async=False)

    cycles, cycles_truncated = extract_bounded_cycles(adj, target_modules)

    return PythonArchSummary(
        total_project_files=len(all_py_files),
        target_symbols=symbols,
        direct_importers=reverse_importers,
        import_cycles=cycles,
        cycles_truncated=cycles_truncated,
        parse_error_files=sorted(parse_errors),
        risk_cues=cues,
    )
