"""分级工作区安全边界与高危敏感目录拦截模块

兼顾全局注册到四大客户端后的跨仓库零配置切换体验与严格的安全隔离边界：
1. 当存在 MCP roots 或显式 workspaceRoots 配置时，强制所有路径位于白名单根内；
2. 当处于默认零配置模式时，允许真实的本地用户项目目录，但强制拦截系统目录、用户根与隐私凭据目录。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

from code_quality_mcp.core.path_utils import ensure_within_root, is_subpath, resolve_clean_path
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode

_POSIX_SYSTEM_PREFIXES: tuple[str, ...] = (
    "/System",
    "/etc",
    "/private/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/proc",
    "/dev",
    "/var/root",
    "/private/var/root",
    "/var/db",
    "/private/var/db",
    "/var/log",
    "/private/var/log",
)

_WINDOWS_SYSTEM_PREFIXES: tuple[str, ...] = (
    "c:/windows",
    "c:/program files",
    "c:/program files (x86)",
    "c:/programdata",
)

_HOME_SENSITIVE_RELATIVES: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".azure",
    ".docker",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".config/gcloud",
    ".config/gh",
    "Library/Keychains",
)

_PROJECT_MARKERS: tuple[str, ...] = (
    ".git",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    ".code-quality.toml",
)

_AGGREGATOR_MARKERS: tuple[str, ...] = (
    ".git",
    "settings.gradle",
    "settings.gradle.kts",
)


def _is_filesystem_root(resolved: Path) -> bool:
    return resolved.parent == resolved


def check_sensitive_path(path: Path, *, home_dir: Path | None = None) -> None:
    """检查目标路径是否触及系统核心目录或用户隐私凭据黑名单

    Args:
        path: 已解析的绝对路径。
        home_dir: 可选的用户主目录覆盖，用于单元测试模拟。

    Raises:
        CodeQualityMcpError: 当路径命中敏感目录黑名单时抛出 SENSITIVE_PATH_BLOCKED。
    """
    resolved = resolve_clean_path(path)
    if _is_filesystem_root(resolved):
        raise CodeQualityMcpError(
            ErrorCode.SENSITIVE_PATH_BLOCKED,
            f"禁止将文件系统根目录作为工作区或分析目标: {resolved}",
        )

    posix_str = resolved.as_posix()
    lower_posix = posix_str.lower()

    for sys_prefix in _POSIX_SYSTEM_PREFIXES:
        if posix_str == sys_prefix or posix_str.startswith(f"{sys_prefix}/"):
            raise CodeQualityMcpError(
                ErrorCode.SENSITIVE_PATH_BLOCKED,
                f"禁止访问操作系统受保护目录: {resolved}",
            )

    for win_prefix in _WINDOWS_SYSTEM_PREFIXES:
        if lower_posix == win_prefix or lower_posix.startswith(f"{win_prefix}/"):
            raise CodeQualityMcpError(
                ErrorCode.SENSITIVE_PATH_BLOCKED,
                f"禁止访问 Windows 系统受保护目录: {resolved}",
            )

    effective_home = resolve_clean_path(home_dir or Path.home())
    for rel in _HOME_SENSITIVE_RELATIVES:
        blocked = effective_home / rel
        if posix_str == blocked.as_posix() or posix_str.startswith(f"{blocked.as_posix()}/"):
            raise CodeQualityMcpError(
                ErrorCode.SENSITIVE_PATH_BLOCKED,
                f"禁止访问高危凭据或密钥目录: {resolved}",
            )


def _strip_xml_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _modules_section_covers(modules_el: ET.Element, pom_dir: Path, resolved_target: Path) -> bool:
    for mod in modules_el:
        if _strip_xml_ns(mod.tag) != "module":
            continue
        mod_text = (mod.text or "").strip()
        if not mod_text:
            continue
        mod_dir = resolve_clean_path(pom_dir / mod_text)
        if is_subpath(mod_dir, pom_dir) and is_subpath(resolved_target, mod_dir):
            return True
    return False


def _maven_pom_declares_module_covering(pom_path: Path, target_dir: Path) -> bool:
    """判断给定父 pom.xml 是否通过 <modules> 声明覆盖目标子目录"""
    if not pom_path.is_file():
        return False
    try:
        root = ET.fromstring(pom_path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ET.ParseError):
        return False

    pom_dir = resolve_clean_path(pom_path.parent)
    resolved_target = resolve_clean_path(target_dir)
    return any(
        _modules_section_covers(child, pom_dir, resolved_target)
        for child in root
        if _strip_xml_ns(child.tag) == "modules"
    )


def _find_project_root_for_file(resolved_file: Path, effective_home: Path) -> Path:
    current = resolved_file.parent
    nearest: Path | None = None
    while not _is_filesystem_root(current) and current != effective_home:
        if any((current / marker).exists() for marker in _PROJECT_MARKERS):
            nearest = current
            break
        current = current.parent

    if nearest is None:
        return resolved_file.parent

    promoted = nearest
    cursor = nearest.parent
    while not _is_filesystem_root(cursor) and cursor != effective_home:
        if any((cursor / marker).exists() for marker in _AGGREGATOR_MARKERS):
            promoted = cursor
            if (cursor / ".git").exists():
                break
        elif _maven_pom_declares_module_covering(cursor / "pom.xml", promoted):
            promoted = cursor
        cursor = cursor.parent

    return promoted


def infer_project_root_from_files(
    files: Sequence[Path | str],
    *,
    home_dir: Path | None = None,
) -> Path:
    """在未显式传入 project_root 时，从目标文件向上推导所属项目根目录

    区分源码子模块与外层聚合根（.git、settings.gradle 或声明 <modules> 的父 pom.xml），
    当传入同一多模块工程下多个兄弟模块文件时自动收敛至共同聚合根。

    Args:
        files: 非空的目标文件路径序列。
        home_dir: 可选的用户主目录覆盖。

    Returns:
        推导出的唯一项目根目录物理路径。

    Raises:
        CodeQualityMcpError: 当文件集合为空或跨越多个互不隶属的项目根时抛出。
    """
    if not files:
        raise CodeQualityMcpError(ErrorCode.BAD_REQUEST, "文件列表不能为空")

    effective_home = resolve_clean_path(home_dir or Path.home())
    inferred_roots: set[Path] = set()

    for item in files:
        resolved_file = resolve_clean_path(item)
        check_sensitive_path(resolved_file, home_dir=effective_home)
        inferred_roots.add(_find_project_root_for_file(resolved_file, effective_home))

    if len(inferred_roots) == 1:
        return next(iter(inferred_roots))

    # 检查是否存在一个公共祖先项目根包含其余子包根
    sorted_roots = sorted(inferred_roots, key=lambda p: len(p.parts))
    top_root = sorted_roots[0]
    if all(is_subpath(r, top_root) for r in sorted_roots[1:]):
        return top_root

    raise CodeQualityMcpError(
        ErrorCode.MULTIPLE_PROJECT_ROOTS,
        "单次分析请求的文件跨越了多个独立的项目根目录，请显式指定单一 project_root 或分批调用",
        details={"roots": [str(r) for r in sorted_roots]},
    )


def _validate_whitelist_containment(
    candidate_root: Path,
    active_whitelist: list[Path],
) -> None:
    if active_whitelist and not any(
        is_subpath(candidate_root, allowed) for allowed in active_whitelist
    ):
        raise CodeQualityMcpError(
            ErrorCode.WORKSPACE_VIOLATION,
            f"项目根目录不在允许的工作区白名单范围内: {candidate_root}",
            details={
                "projectRoot": str(candidate_root),
                "allowedRoots": [str(r) for r in active_whitelist],
            },
        )


def _validate_files_within_root(
    target_files: Sequence[Path | str],
    candidate_root: Path,
    effective_home: Path,
) -> None:
    for item in target_files:
        candidate_file = Path(item).expanduser()
        if not candidate_file.is_absolute():
            candidate_file = candidate_root / candidate_file
        resolved_file = ensure_within_root(candidate_file, candidate_root)
        check_sensitive_path(resolved_file, home_dir=effective_home)


def validate_workspace_and_project_root(
    project_root: Path | str | None,
    *,
    target_files: Sequence[Path | str] | None = None,
    explicit_workspace_roots: Sequence[Path] = (),
    mcp_roots: Sequence[Path] = (),
    home_dir: Path | None = None,
) -> Path:
    """执行分级工作区安全校验并返回规范化后的项目根目录

    Args:
        project_root: 调用方显式指定的项目根目录；为 None 时从 target_files 推导。
        target_files: 可选的待分析文件列表，用于推导根与逐一校验包含关系。
        explicit_workspace_roots: 来自环境变量或配置文件的白名单根目录集合。
        mcp_roots: 来自 MCP 协议客户端动态提供的根目录集合。
        home_dir: 可选的用户主目录覆盖。

    Returns:
        通过安全边界校验的规范化项目根目录。

    Raises:
        CodeQualityMcpError: 当路径不存在、触及敏感黑名单、越出显式工作区或软链逃逸时抛出。
    """
    effective_home = resolve_clean_path(home_dir or Path.home())

    if project_root is not None:
        candidate_root = resolve_clean_path(project_root)
    elif target_files:
        candidate_root = infer_project_root_from_files(target_files, home_dir=effective_home)
    else:
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST,
            "必须提供 project_root 或非空的待分析文件列表",
        )

    if not candidate_root.exists() or not candidate_root.is_dir():
        raise CodeQualityMcpError(
            ErrorCode.FILE_NOT_FOUND,
            f"指定的项目根目录不存在或不是目录: {candidate_root}",
        )

    if candidate_root == effective_home:
        raise CodeQualityMcpError(
            ErrorCode.SENSITIVE_PATH_BLOCKED,
            f"禁止直接将用户主目录作为项目根目录: {candidate_root}",
        )

    check_sensitive_path(candidate_root, home_dir=effective_home)
    active_whitelist = [resolve_clean_path(r) for r in (mcp_roots or explicit_workspace_roots)]
    _validate_whitelist_containment(candidate_root, active_whitelist)

    if target_files:
        _validate_files_within_root(target_files, candidate_root, effective_home)

    return candidate_root
