"""Python 架构代码评审确定性预检证据包（Preflight Bundle）生成器

自动收集 Git 工作树与基准分支变更范围、全仓 Python AST 模块依赖与直接上游调用方图谱、
高风险架构代码位点索引以及经过严格过滤的 Sonar 架构级问题（100% 排除 docstring:* 与格式提示）。
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_quality_mcp.backends.base import AnalysisBackend
from code_quality_mcp.config import load_project_config
from code_quality_mcp.core.git_changes import (
    GitScopeInfo,
    collect_git_changes,
    collect_project_files,
    is_git_repository,
)
from code_quality_mcp.core.path_utils import resolve_clean_path, validate_target_files
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.quality.categorization import ARCHITECTURE_RELEVANT_CATEGORIES
from code_quality_mcp.quality.deduplication import deduplicate_findings
from code_quality_mcp.resources.standards import load_bundled_standard

VALID_REVIEW_MODES: frozenset[str] = frozenset({"review", "gate", "scout", "rereview", "audit"})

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

_USER_OR_TEMP_ROOT_SEGMENTS: frozenset[str] = frozenset({"Users", "home", "tmp"})

_ENTRYPOINT_DECORATOR_TAGS: tuple[str, ...] = (
    "tool",
    "prompt",
    "resource",
    "route",
    "get",
    "post",
    "command",
)

_MODE_SUMMARY_MAP: dict[str, str] = {
    "review": "正式只读审查：输出 Findings、Craftsmanship、Verification、Open Questions、Verdict。",
    "gate": "合并门禁只读审查：任何 High 问题或相关验证失败必须明确阻断合并。",
    "scout": "开发协助只读探路：按 Must Fix、Recommended、Keep、Verification Needed 四段输出。",
    "rereview": (
        "修复后只读闭环复审：核查上轮根因闭合、同机制上游消费者与收尾终态覆盖、回归测试及新副作用。"
    ),
    "audit": (
        "完整性验收只读审查：附带 Acceptance Matrix 对照表，"
        "完成硬编码、外部目录依赖与合同版本专项核查。"
    ),
}


@dataclass(frozen=True, slots=True)
class _ModuleGraphSummary:
    target_symbols: list[dict[str, Any]]
    direct_importers: dict[str, list[str]]
    import_cycles: list[list[str]]
    risk_cues: dict[str, list[dict[str, Any]]]


def _is_external_path_token(candidate: str) -> bool:
    normalized = candidate.replace("\\", "/")
    is_posix_abs = normalized.startswith("/")
    is_win_abs = len(normalized) >= 3 and normalized[1:3] == ":/"
    if not (is_posix_abs or is_win_abs):
        return False

    parts = [seg for seg in normalized.split("/") if seg]
    if is_posix_abs and len(parts) >= 2 and parts[0] in _USER_OR_TEMP_ROOT_SEGMENTS:
        return True
    if is_win_abs and len(parts) >= 3 and parts[1] in _USER_OR_TEMP_ROOT_SEGMENTS:
        return True
    return "Downloads" in parts[1:]


def _extract_external_path_sample(text: str) -> str | None:
    for raw_line in text.splitlines():
        for chunk in raw_line.replace('"', " ").replace("'", " ").split():
            cleaned = chunk.strip("(),;[]{}")
            if _is_external_path_token(cleaned):
                return cleaned[:80]
    return None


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


def _canonical_cycle_key(path: list[str]) -> tuple[str, ...]:
    min_idx = min(range(len(path)), key=lambda idx: path[idx])
    return tuple(path[min_idx:] + path[:min_idx])


def _search_cycles_from_node(
    start: str,
    adj: dict[str, set[str]],
    seen_canonical: set[tuple[str, ...]],
) -> list[list[str]]:
    found: list[list[str]] = []
    stack: list[tuple[str, list[str]]] = [(start, [start])]
    visited_in_search: set[str] = set()

    while stack:
        curr, path = stack.pop()
        for nxt in sorted(adj.get(curr, ())):
            if nxt == start and len(path) > 1:
                rotated = _canonical_cycle_key(path)
                if rotated not in seen_canonical:
                    seen_canonical.add(rotated)
                    found.append([*rotated, rotated[0]])
            elif nxt not in path and nxt not in visited_in_search and len(path) < 8:
                visited_in_search.add(nxt)
                stack.append((nxt, [*path, nxt]))
    return found


def _find_cycles_touching_targets(
    adj: dict[str, set[str]],
    target_modules: set[str],
) -> list[list[str]]:
    cycles: list[list[str]] = []
    seen_canonical: set[tuple[str, ...]] = set()
    for start in sorted(target_modules):
        if start in adj:
            cycles.extend(_search_cycles_from_node(start, adj, seen_canonical))
    return cycles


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


def _scan_file_risk_cues(
    tree: ast.Module,
    rel_path: str,
    cues: dict[str, list[dict[str, Any]]],
) -> None:
    docstring_nodes = _collect_docstring_node_ids(tree)
    _scan_toplevel_side_effects(tree, rel_path, cues)
    _scan_ast_nodes_for_cues(tree, rel_path, docstring_nodes, cues, in_async=False)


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
        sample = _extract_external_path_sample(child.value)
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
) -> tuple[dict[str, str], dict[Path, str], dict[Path, ast.Module]]:
    module_to_rel: dict[str, str] = {}
    path_to_module: dict[Path, str] = {}
    parsed_trees: dict[Path, ast.Module] = {}

    for py_path in all_py_files:
        mod_name = _path_to_module_name(py_path, project_root)
        module_to_rel[mod_name] = py_path.relative_to(project_root).as_posix()
        path_to_module[py_path] = mod_name
        try:
            parsed_trees[py_path] = ast.parse(py_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
    return module_to_rel, path_to_module, parsed_trees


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


def _analyze_ast_graph_sync(
    all_py_files: Sequence[Path],
    target_py_files: Sequence[Path],
    project_root: Path,
) -> _ModuleGraphSummary:
    module_to_rel, path_to_module, parsed_trees = _parse_project_modules(all_py_files, project_root)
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
            _scan_file_risk_cues(tree, tgt_rel, cues)

    return _ModuleGraphSummary(
        target_symbols=symbols,
        direct_importers=reverse_importers,
        import_cycles=_find_cycles_touching_targets(adj, target_modules),
        risk_cues=cues,
    )


def _select_review_target_files(
    *,
    resolved_root: Path,
    file_paths: Sequence[str | Path] | None,
    git_info: GitScopeInfo | None,
    all_py_files: list[Path],
    sonar_backend: AnalysisBackend | None,
) -> list[Path]:
    if file_paths:
        allowed_exts = {".py", ".pyi"}
        if sonar_backend is not None:
            allowed_exts = allowed_exts | sonar_backend.supported_extensions()
        return validate_target_files(
            file_paths,
            project_root=resolved_root,
            allowed_extensions=allowed_exts,
            allowed_filenames=sonar_backend.supported_filenames() if sonar_backend else None,
            max_files=200,
        )
    if git_info is not None:
        return list(git_info.changed_paths)
    return list(all_py_files[:200])


async def _collect_sonar_architecture_findings(
    sonar_backend: AnalysisBackend | None,
    target_files: Sequence[Path],
    resolved_root: Path,
) -> tuple[str, list[dict[str, Any]]]:
    if sonar_backend is None or not target_files:
        return "skipped", []

    exts = sonar_backend.supported_extensions()
    names = sonar_backend.supported_filenames()
    sonar_targets = [p for p in target_files if p.suffix.lower() in exts or p.name in names][:200]
    if not sonar_targets:
        return "skipped", []

    try:
        report = await sonar_backend.analyze_files(sonar_targets, resolved_root)
    except CodeQualityMcpError as exc:
        return f"unavailable ({exc.code})", []

    deduped = deduplicate_findings(report.findings, project_root=resolved_root)
    arch_findings = [
        item.to_dict(include_raw=False)
        for item in deduped
        if item.source != "docstring"
        and not item.rule_id.startswith("docstring:")
        and item.category in ARCHITECTURE_RELEVANT_CATEGORIES
    ]
    return report.status, arch_findings


async def prepare_architecture_review(
    project_root: Path,
    *,
    mode: str = "review",
    file_paths: Sequence[str | Path] | None = None,
    base_ref: str | None = None,
    include_spec: bool = False,
    sonar_backend: AnalysisBackend | None = None,
) -> dict[str, Any]:
    """构建《Python 架构代码评审规范》所需的确定性预检证据包

    显式仅调用 Sonar 后端并过滤保留架构相关类别，100% 剔除 docstring:* 与纯格式规则，
    防止非架构信号干扰宿主智能体的架构判断。

    Args:
        project_root: 已通过安全校验的项目根目录。
        mode: 审查模式，支持 review、gate、scout、rereview、audit。
        file_paths: 可选的显式目标文件列表；未指定时自动取 Git 工作树或分支变更文件。
        base_ref: 可选的 Git 对比基准引用。
        include_spec: 为 True 时在返回结果中附带完整《Python 架构代码评审规范》Markdown 正文。
        sonar_backend: 可选的 Sonar 分析后端实例。

    Returns:
        结构化的确定性架构预检证据字典。

    Raises:
        CodeQualityMcpError: 当 mode 非法或目标文件不合法时抛出。
    """
    resolved_root = resolve_clean_path(project_root)
    clean_mode = mode.strip().lower()
    if clean_mode not in VALID_REVIEW_MODES:
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST,
            f"不支持的架构审查模式 '{mode}'（可选值: {', '.join(sorted(VALID_REVIEW_MODES))}）",
        )

    proj_cfg = load_project_config(resolved_root)
    git_info: GitScopeInfo | None = None
    if await is_git_repository(resolved_root):
        git_info = await collect_git_changes(
            resolved_root,
            base_ref=base_ref,
            include_untracked=True,
            exclusions=proj_cfg.file_exclusions,
        )

    all_py_files = await collect_project_files(
        resolved_root,
        allowed_extensions={".py"},
        exclusions=proj_cfg.file_exclusions,
    )
    target_files = _select_review_target_files(
        resolved_root=resolved_root,
        file_paths=file_paths,
        git_info=git_info,
        all_py_files=all_py_files,
        sonar_backend=sonar_backend,
    )

    target_py_files = [p for p in target_files if p.suffix.lower() == ".py"]
    graph_summary = await asyncio.to_thread(
        _analyze_ast_graph_sync,
        all_py_files,
        target_py_files,
        resolved_root,
    )

    sonar_status, arch_findings_out = await _collect_sonar_architecture_findings(
        sonar_backend,
        target_files,
        resolved_root,
    )

    spec_doc = load_bundled_standard("arch_review")
    guidance: dict[str, Any] = {
        "mode": clean_mode,
        "readOnlyConstraint": "默认严格只读审查，未经明确要求修复前禁止修改业务与测试代码。",
        "outputRequirement": _MODE_SUMMARY_MAP[clean_mode],
        "standardMetadata": spec_doc.to_metadata_dict(),
    }
    if include_spec:
        guidance["specificationMarkdown"] = spec_doc.content

    git_payload: dict[str, Any] = (
        {
            "isGitRepository": True,
            "branch": git_info.branch,
            "headCommit": git_info.head_commit,
            "stagedFiles": list(git_info.staged_files),
            "unstagedFiles": list(git_info.unstaged_files),
            "untrackedFiles": list(git_info.untracked_files),
            "baseDiffFiles": list(git_info.base_diff_files),
        }
        if git_info is not None
        else {"isGitRepository": False}
    )

    return {
        "projectRoot": str(resolved_root),
        "targetFiles": [p.relative_to(resolved_root).as_posix() for p in target_files],
        "gitScope": git_payload,
        "architectureMap": {
            "totalProjectPythonFiles": len(all_py_files),
            "modifiedModuleSymbols": graph_summary.target_symbols,
            "directImporters": graph_summary.direct_importers,
            "importCycles": graph_summary.import_cycles,
        },
        "riskCues": graph_summary.risk_cues,
        "sonarArchitectureCheck": {
            "status": sonar_status,
            "findingCount": len(arch_findings_out),
            "findings": arch_findings_out[:50],
        },
        "modeGuidance": guidance,
    }
