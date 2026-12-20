"""跨平台文件路径规范化、URI 转换、软链逃逸检测与测试文件识别工具

确保在 macOS 符号链接路径、Linux 大小写敏感文件系统以及 Windows 盘符与扩展路径下，
发往 SLOOP 的文件 URI 与本地解析路径保持字节级确定性一致。
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from code_quality_mcp.config import DEFAULT_TEST_PATTERNS
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode

_WIN_DRIVE_URI_RE = re.compile(r"^file:///([a-zA-Z]):/")
_WIN_EXTENDED_PREFIX = "\\\\?\\"


def strip_windows_extended_prefix(raw_path: str) -> str:
    """剥离 Windows Path.resolve 可能附带的扩展长度前缀"""
    if raw_path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw_path[8:]
    if raw_path.startswith(_WIN_EXTENDED_PREFIX):
        return raw_path[4:]
    return raw_path


def resolve_clean_path(path: Path | str) -> Path:
    """将路径解析为消除软链与冗余前缀后的绝对物理路径

    Args:
        path: 待规范化的路径对象或路径字符串。

    Returns:
        解析软链后的绝对物理路径对象。
    """
    expanded = Path(path).expanduser()
    resolved = expanded.resolve()
    cleaned_str = strip_windows_extended_prefix(str(resolved))
    return Path(cleaned_str) if cleaned_str != str(resolved) else resolved


def normalize_windows_drive_in_uri(uri: str) -> str:
    """统一文件 URI 中的 Windows 盘符为大写字母

    Args:
        uri: 标准 file:// URI 字符串。

    Returns:
        盘符大小写归一化后的 URI 字符串。
    """
    match = _WIN_DRIVE_URI_RE.match(uri)
    if not match:
        return uri
    drive = match.group(1).upper()
    return f"file:///{drive}:/{uri[len(match.group(0)) :]}"


def to_file_uri(path: Path | str) -> str:
    """将本地路径转换为规范化的 file:// URI

    统一先执行 resolve() 消除 macOS /var 与 /private/var 等符号链接差异，
    并在 Windows 下强制盘符大写，防止 SLOOP 报找不到目标文件。

    Args:
        path: 本地文件路径。

    Returns:
        标准化的 file:// URI 字符串。
    """
    clean = resolve_clean_path(path)
    return normalize_windows_drive_in_uri(clean.as_uri())


def from_file_uri(uri: str) -> Path:
    """将 file:// URI 还原为本地规范路径

    Args:
        uri: 标准 file:// URI 字符串。

    Returns:
        解码并规范化后的本地 Path 对象。

    Raises:
        CodeQualityMcpError: 当输入不是合法的 file:// URI 时抛出。
    """
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST,
            f"不支持的非 file 协议 URI: {uri}",
        )
    if parsed.netloc and parsed.netloc != "localhost":
        raw_path = url2pathname(f"//{parsed.netloc}{parsed.path}")
    else:
        raw_path = url2pathname(unquote(parsed.path))
    return resolve_clean_path(raw_path)


def is_subpath(candidate: Path, parent: Path) -> bool:
    """判断已解析路径 candidate 是否位于已解析目录 parent 内部或与之相等"""
    try:
        candidate.relative_to(parent)
        return True
    except ValueError:
        return False


def ensure_within_root(file_path: Path, root_path: Path) -> Path:
    """校验目标文件解析软链后未逃逸出指定项目根目录

    Args:
        file_path: 待校验的目标文件路径。
        root_path: 允许的根目录路径。

    Returns:
        解析后的目标文件物理路径。

    Raises:
        CodeQualityMcpError: 当解析软链后的真实路径越出根目录时抛出 SYMLINK_ESCAPE。
    """
    resolved_root = resolve_clean_path(root_path)
    resolved_file = resolve_clean_path(file_path)
    if not is_subpath(resolved_file, resolved_root):
        raise CodeQualityMcpError(
            ErrorCode.SYMLINK_ESCAPE,
            f"文件路径解析后越出项目根目录: {file_path}",
            details={"filePath": str(file_path), "projectRoot": str(resolved_root)},
        )
    return resolved_file


def is_file_supported(
    file_path: Path,
    allowed_extensions: set[str],
    allowed_filenames: set[str] | None = None,
) -> bool:
    """判断文件后缀或特殊文件名是否在当前已启用后端的支持范围内"""
    name = file_path.name
    if allowed_filenames and name in allowed_filenames:
        return True
    suffix = file_path.suffix.lower()
    if suffix and suffix in allowed_extensions:
        return True
    return name.startswith(".env") and ".env" in (allowed_filenames or set())


def is_binary_file(file_path: Path, sample_size: int = 4096) -> bool:
    """通过采样文件头部是否包含 NUL 字节快速判断是否为二进制文件"""
    try:
        with file_path.open("rb") as handle:
            chunk = handle.read(sample_size)
    except OSError:
        return True
    return b"\x00" in chunk


_JVM_TEST_SOURCE_ROOT_NAMES: frozenset[str] = frozenset(
    {"test", "it", "integrationTest", "testFixtures"}
)


def _classify_jvm_standard_source_root(parts: list[str]) -> bool | None:
    """按标准 Maven/Gradle 主/测试源码根判定 Java 文件归属，无标准源码根时返回 None"""
    dir_parts = parts[:-1]
    for idx in range(len(dir_parts) - 1):
        if dir_parts[idx] != "src":
            continue
        nxt = dir_parts[idx + 1]
        if nxt == "main":
            return False
        if nxt in _JVM_TEST_SOURCE_ROOT_NAMES:
            return True
    return None


def is_test_file(
    file_path: Path,
    project_root: Path,
    patterns: Iterable[str] = DEFAULT_TEST_PATTERNS,
) -> bool:
    """按源码根结构、相对路径与通用 glob 模式判断文件是否属于测试代码

    对于 Java 文件，优先依据标准 Maven/Gradle 源码根（src/main/... 为生产代码，
    src/test/... 为测试代码）做确定性判定，避免 src/main/java 下含 test 包名或
    *Spec.java 等合法生产类被误判为测试代码；仅在无标准源码根时回退通用启发式。
    """
    try:
        rel_posix = (
            resolve_clean_path(file_path).relative_to(resolve_clean_path(project_root)).as_posix()
        )
    except ValueError:
        rel_posix = file_path.name

    name = file_path.name
    parts = rel_posix.split("/")
    if file_path.suffix.lower() == ".java":
        jvm_root_verdict = _classify_jvm_standard_source_root(parts)
        if jvm_root_verdict is not None:
            return jvm_root_verdict

    if any(part in {"tests", "test"} for part in parts[:-1]):
        return True
    if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
        return True
    return any(fnmatch.fnmatch(rel_posix, pat) for pat in patterns)


def matches_any_exclusion(rel_posix: str, exclusions: Iterable[str]) -> bool:
    """判断相对 POSIX 路径是否命中任一排除 glob 规则"""
    return any(fnmatch.fnmatch(rel_posix, pat) for pat in exclusions)


def validate_target_files(
    raw_paths: Iterable[str | Path],
    *,
    project_root: Path,
    allowed_extensions: set[str],
    allowed_filenames: set[str] | None = None,
    max_files: int | None = 200,
) -> list[Path]:
    """校验、去重并稳定排序待分析的目标文件列表

    Args:
        raw_paths: 原始输入文件路径序列。
        project_root: 已校验合法的所属项目根目录。
        allowed_extensions: 允许的小写文件扩展名集合（如 {".py", ".yml"}）。
        allowed_filenames: 允许的无后缀或特殊文件名集合（如 {"Dockerfile", ".env"}）。
        max_files: 允许的最大文件数上限；传入 None 表示不限制文件总数。

    Returns:
        按 POSIX 路径字典序稳定排序、无重复的真实文件路径列表。

    Raises:
        CodeQualityMcpError: 当文件不存在、非常规文件、软链越界、超上限或类型不受支持时抛出。
    """
    resolved_root = resolve_clean_path(project_root)
    seen: set[Path] = set()
    validated: list[Path] = []

    for raw in raw_paths:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = resolved_root / candidate
        if not candidate.exists():
            raise CodeQualityMcpError(
                ErrorCode.FILE_NOT_FOUND,
                f"目标文件不存在: {raw}",
                details={"filePath": str(raw)},
            )
        resolved = ensure_within_root(candidate, resolved_root)
        if not resolved.is_file():
            raise CodeQualityMcpError(
                ErrorCode.FILE_NOT_REGULAR,
                f"目标路径不是常规文件: {raw}",
                details={"filePath": str(raw)},
            )
        if not is_file_supported(resolved, allowed_extensions, allowed_filenames):
            raise CodeQualityMcpError(
                ErrorCode.FILE_TYPE_UNSUPPORTED,
                f"不支持分析该文件类型: {resolved.name}",
                details={"filePath": str(resolved)},
            )
        if resolved not in seen:
            seen.add(resolved)
            validated.append(resolved)

    if max_files is not None and len(validated) > max_files:
        raise CodeQualityMcpError(
            ErrorCode.TOO_MANY_FILES,
            f"单次请求文件数量 ({len(validated)}) 超过上限 ({max_files})",
            details={"count": len(validated), "maxFiles": max_files},
        )

    validated.sort(key=lambda p: p.as_posix())
    return validated
