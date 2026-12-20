"""纯异步 Git 文件清单与工作树变更采集模块

全程使用参数数组调用 git 子进程（禁用 shell=True）并采用 -z NUL 分隔输出，
安全处理包含空格或特殊字符的路径，同时兼容非 Git 目录的快速目录扫描回退。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from code_quality_mcp.core.path_utils import (
    ensure_within_root,
    is_binary_file,
    is_file_supported,
    matches_any_exclusion,
    resolve_clean_path,
)
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode

_DIFF_FILTER_ACMR = "--diff-filter=ACMR"

ALWAYS_SKIPPED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "__pycache__",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".gradle",
        ".idea",
        ".staging",
        ".backup",
    }
)

ROOT_ONLY_SKIPPED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "venv",
        "env",
        "dist",
        "runtime",
    }
)

BUILD_OUTPUT_DIR_NAMES: frozenset[str] = frozenset(
    {
        "target",
        "build",
        "out",
    }
)

_BUILD_ROOT_MARKERS: tuple[str, ...] = (
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
)

# 保留公开常量名以兼容既有引用方
SKIPPED_DIR_NAMES: frozenset[str] = ALWAYS_SKIPPED_DIR_NAMES


@dataclass(frozen=True, slots=True)
class GitScopeInfo:
    """Git 工作树与分支差异的确定性快照摘要"""

    is_git_repo: bool
    branch: str | None
    head_commit: str | None
    staged_files: tuple[str, ...]
    unstaged_files: tuple[str, ...]
    untracked_files: tuple[str, ...]
    base_diff_files: tuple[str, ...]
    changed_paths: tuple[Path, ...]


def _creation_flags() -> int:
    if sys.platform == "win32":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


async def _run_git_bytes(
    project_root: Path,
    args: list[str],
    *,
    timeout_sec: float = 15.0,
) -> tuple[int, bytes, bytes]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(project_root),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError as exc:
        raise CodeQualityMcpError(
            ErrorCode.GIT_COMMAND_FAILED,
            "当前系统未找到 git 可执行文件",
        ) from exc

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise CodeQualityMcpError(
            ErrorCode.GIT_COMMAND_FAILED,
            f"执行 git 命令超时: git {' '.join(args)}",
        ) from exc

    return proc.returncode or 0, stdout, stderr


def _split_nul_paths(raw_bytes: bytes) -> list[str]:
    if not raw_bytes:
        return []
    return [
        chunk.decode("utf-8", errors="surrogateescape")
        for chunk in raw_bytes.split(b"\x00")
        if chunk
    ]


async def is_git_repository(project_root: Path) -> bool:
    """异步检测指定目录是否位于有效的 Git 工作树内"""
    code, stdout, _ = await _run_git_bytes(
        project_root,
        ["rev-parse", "--is-inside-work-tree"],
    )
    return code == 0 and stdout.strip() == b"true"


def _is_build_module_root(parent_dir: Path, resolved_root: Path) -> bool:
    if parent_dir == resolved_root:
        return True
    return any((parent_dir / marker).is_file() for marker in _BUILD_ROOT_MARKERS)


def _is_directory_skipped(dir_path: Path, resolved_root: Path) -> bool:
    """区分必须跳过的缓存/构建输出目录与 src/ 下合法源码包目录"""
    name = dir_path.name
    if name in ALWAYS_SKIPPED_DIR_NAMES or name.endswith(".egg-info"):
        return True
    parent = dir_path.parent
    if name in ROOT_ONLY_SKIPPED_DIR_NAMES:
        return parent == resolved_root
    if name in BUILD_OUTPUT_DIR_NAMES:
        try:
            rel_parent_parts = parent.relative_to(resolved_root).parts
        except ValueError:
            rel_parent_parts = ()
        if "src" in rel_parent_parts:
            return False
        return _is_build_module_root(parent, resolved_root)
    return False


def _has_skipped_ancestor(resolved_file: Path, resolved_root: Path) -> bool:
    cursor = resolved_file.parent
    while cursor != resolved_root and cursor.parent != cursor:
        if _is_directory_skipped(cursor, resolved_root):
            return True
        cursor = cursor.parent
    return False


def _scan_single_directory(
    current: Path,
    resolved_root: Path,
    stack: list[Path],
    collected: list[Path],
) -> None:
    try:
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    dir_path = Path(entry.path)
                    if not _is_directory_skipped(dir_path, resolved_root):
                        stack.append(dir_path)
                elif entry.is_file(follow_symlinks=False):
                    collected.append(Path(entry.path))
    except OSError:
        return


def _walk_non_git_files(project_root: Path) -> list[Path]:
    resolved_root = resolve_clean_path(project_root)
    collected: list[Path] = []
    stack: list[Path] = [resolved_root]
    while stack:
        _scan_single_directory(stack.pop(), resolved_root, stack, collected)
    return collected


def _is_within_size_limit(path: Path, max_file_size_bytes: int | None) -> bool:
    if max_file_size_bytes is None:
        return True
    try:
        return path.stat().st_size <= max_file_size_bytes
    except OSError:
        return False


def is_path_excluded_or_skipped(
    resolved_file: Path,
    resolved_root: Path,
    exclusions: tuple[str, ...] = (),
) -> bool:
    """判断已规范化的文件是否位于跳过目录（缓存/构建产物）或命中排除规则"""
    if _has_skipped_ancestor(resolved_file, resolved_root):
        return True
    if not exclusions:
        return False
    try:
        rel_posix = resolved_file.relative_to(resolved_root).as_posix()
    except ValueError:
        return False
    return matches_any_exclusion(rel_posix, exclusions)


def _validate_single_candidate(
    path: Path,
    *,
    resolved_root: Path,
    allowed_extensions: set[str] | None,
    allowed_filenames: set[str] | None,
    exclusions: tuple[str, ...],
    max_file_size_bytes: int | None,
) -> Path | None:
    if not path.exists():
        return None
    try:
        resolved = ensure_within_root(path, resolved_root)
    except CodeQualityMcpError:
        return None
    if not resolved.is_file():
        return None
    if allowed_extensions is not None and not is_file_supported(
        resolved, allowed_extensions, allowed_filenames
    ):
        return None
    if is_path_excluded_or_skipped(resolved, resolved_root, exclusions):
        return None
    if not _is_within_size_limit(resolved, max_file_size_bytes) or is_binary_file(resolved):
        return None
    return resolved


def _filter_candidate_files(
    candidates: list[Path],
    *,
    resolved_root: Path,
    allowed_extensions: set[str] | None,
    allowed_filenames: set[str] | None,
    exclusions: tuple[str, ...],
    max_file_size_bytes: int | None,
) -> list[Path]:
    results: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        resolved = _validate_single_candidate(
            path,
            resolved_root=resolved_root,
            allowed_extensions=allowed_extensions,
            allowed_filenames=allowed_filenames,
            exclusions=exclusions,
            max_file_size_bytes=max_file_size_bytes,
        )
        if resolved is not None and resolved not in seen:
            seen.add(resolved)
            results.append(resolved)

    results.sort(key=lambda p: p.as_posix())
    return results


async def collect_project_files(
    project_root: Path,
    *,
    allowed_extensions: set[str],
    allowed_filenames: set[str] | None = None,
    exclusions: tuple[str, ...] = (),
    max_file_size_bytes: int | None = 1_048_576,
) -> list[Path]:
    """采集项目下全部受支持的源文件（覆盖已跟踪与新建未跟踪文件）

    在 Git 仓库内优先执行 git ls-files --cached --others --exclude-standard -z，
    既自动遵守 .gitignore 规则，又不会遗漏尚未 git add 的新建模块；
    非 Git 目录自动回退至跳过缓存与虚拟环境目录的文件系统遍历。

    Args:
        project_root: 已校验合法的项目根目录。
        allowed_extensions: 允许的小写文件扩展名集合。
        allowed_filenames: 允许的特殊完整文件名集合。
        exclusions: 相对路径排除 glob 模式元组。
        max_file_size_bytes: 单文件最大字节数上限；超出者自动跳过。

    Returns:
        按路径稳定排序的规范化源文件列表。
    """
    resolved_root = resolve_clean_path(project_root)
    candidates: list[Path] = []
    used_git = False

    if (resolved_root / ".git").exists() or await is_git_repository(resolved_root):
        code, stdout, _ = await _run_git_bytes(
            resolved_root,
            ["ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        )
        if code == 0:
            used_git = True
            candidates = [resolved_root / rel for rel in _split_nul_paths(stdout)]

    if not used_git:
        candidates = await asyncio.to_thread(_walk_non_git_files, resolved_root)

    return await asyncio.to_thread(
        _filter_candidate_files,
        candidates,
        resolved_root=resolved_root,
        allowed_extensions=allowed_extensions,
        allowed_filenames=allowed_filenames,
        exclusions=exclusions,
        max_file_size_bytes=max_file_size_bytes,
    )


def _validate_base_ref(base_ref: str) -> str:
    cleaned = base_ref.strip()
    if not cleaned or cleaned.startswith("-"):
        raise CodeQualityMcpError(
            ErrorCode.GIT_INVALID_BASE_REF,
            f"非法的 Git 基准引用名称: {base_ref}",
        )
    return cleaned


async def _collect_base_diff_rels(resolved_root: Path, base_ref: str | None) -> list[str]:
    if base_ref is None:
        return []
    safe_ref = _validate_base_ref(base_ref)
    verify_code, _, _ = await _run_git_bytes(
        resolved_root,
        ["rev-parse", "--verify", f"{safe_ref}^{{commit}}"],
    )
    if verify_code != 0:
        raise CodeQualityMcpError(
            ErrorCode.GIT_INVALID_BASE_REF,
            f"无法解析指定的 Git 基准引用: {safe_ref}",
        )
    diff_code, base_out, diff_err = await _run_git_bytes(
        resolved_root,
        ["diff", "--name-only", _DIFF_FILTER_ACMR, "-z", safe_ref],
    )
    if diff_code != 0:
        raise CodeQualityMcpError(
            ErrorCode.GIT_COMMAND_FAILED,
            f"对比基准引用失败: {diff_err.decode('utf-8', errors='replace').strip()}",
        )
    return _split_nul_paths(base_out)


async def collect_git_changes(
    project_root: Path,
    *,
    base_ref: str | None = None,
    include_untracked: bool = True,
    allowed_extensions: set[str] | None = None,
    allowed_filenames: set[str] | None = None,
    exclusions: tuple[str, ...] = (),
) -> GitScopeInfo:
    """采集 Git 工作树暂存、未暂存、未跟踪及相对基准分支的变更文件

    Args:
        project_root: 目标 Git 仓库内的项目根目录。
        base_ref: 可选的对比基准引用（如 main、HEAD~1）。
        include_untracked: 是否包含新建的未跟踪文件，默认为 True。
        allowed_extensions: 可选的后缀过滤集合；传入 None 时保留全部存在的文件。
        allowed_filenames: 可选的特殊文件名过滤集合。
        exclusions: 排除 glob 模式元组。

    Returns:
        包含分支、提交及分类变更清单的不可变快照对象。

    Raises:
        CodeQualityMcpError: 当目录不是合法 Git 仓库或指定的 base_ref 无效时抛出。
    """
    resolved_root = resolve_clean_path(project_root)
    if not await is_git_repository(resolved_root):
        raise CodeQualityMcpError(
            ErrorCode.GIT_INVALID_REPOSITORY,
            f"目标目录不是有效的 Git 仓库: {resolved_root}",
        )

    _, branch_out, _ = await _run_git_bytes(resolved_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    _, head_out, _ = await _run_git_bytes(resolved_root, ["rev-parse", "--verify", "HEAD"])
    branch = branch_out.decode("utf-8", errors="replace").strip() or None
    head_commit = head_out.decode("utf-8", errors="replace").strip() or None

    code_top, top_out, _ = await _run_git_bytes(resolved_root, ["rev-parse", "--show-toplevel"])
    repo_top = (
        resolve_clean_path(top_out.decode("utf-8", errors="surrogateescape").strip())
        if code_top == 0 and top_out.strip()
        else resolved_root
    )

    _, staged_out, _ = await _run_git_bytes(
        resolved_root,
        ["diff", "--cached", "--name-only", _DIFF_FILTER_ACMR, "-z"],
    )
    _, unstaged_out, _ = await _run_git_bytes(
        resolved_root,
        ["diff", "--name-only", _DIFF_FILTER_ACMR, "-z"],
    )
    untracked_rels: list[str] = []
    if include_untracked:
        _, untracked_out, _ = await _run_git_bytes(
            resolved_root,
            ["ls-files", "--others", "--exclude-standard", "-z"],
        )
        untracked_rels = _split_nul_paths(untracked_out)

    base_rels = await _collect_base_diff_rels(resolved_root, base_ref)
    staged_rels = _split_nul_paths(staged_out)
    unstaged_rels = _split_nul_paths(unstaged_out)

    raw_candidates = [repo_top / rel for rel in (*staged_rels, *unstaged_rels, *base_rels)]
    raw_candidates.extend(resolved_root / rel for rel in untracked_rels)

    valid_paths = await asyncio.to_thread(
        _filter_candidate_files,
        raw_candidates,
        resolved_root=resolved_root,
        allowed_extensions=allowed_extensions,
        allowed_filenames=allowed_filenames,
        exclusions=exclusions,
        max_file_size_bytes=None,
    )

    return GitScopeInfo(
        is_git_repo=True,
        branch=branch,
        head_commit=head_commit,
        staged_files=tuple(sorted(set(staged_rels))),
        unstaged_files=tuple(sorted(set(unstaged_rels))),
        untracked_files=tuple(sorted(set(untracked_rels))),
        base_diff_files=tuple(sorted(set(base_rels))),
        changed_paths=tuple(valid_paths),
    )
