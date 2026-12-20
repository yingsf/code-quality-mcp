"""运行时目录资产探测、JAR MANIFEST 解析、插件唯一性门禁与动态语言路由模块

扫描本地独立 runtime 目录中的 JRE、SLOOP 依赖库与插件 JAR，
根据实际加载的 Plugin-Key 动态推导启用的 Standalone 语言和可分析文件扩展名。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode

MIN_JAVA_MAJOR = 17
_JAVA_VERSION_RE = re.compile(r'version\s+"(\d+)(?:\.(\d+))?')

PLUGIN_KEY_TO_LANGUAGES: dict[str, tuple[str, ...]] = {
    "python": ("PYTHON",),
    "java": ("JAVA",),
    "text": ("SECRETS",),
    "javascript": ("JS", "TS", "YAML", "JSON"),
    "iac": ("DOCKER", "TERRAFORM", "CLOUDFORMATION", "KUBERNETES"),
    "go": ("GO",),
    "xml": ("XML",),
    "html": ("HTML",),
}

PLUGIN_KEY_TO_EXTENSIONS: dict[str, frozenset[str]] = {
    "python": frozenset({".py", ".pyi"}),
    "java": frozenset({".java"}),
    "text": frozenset(
        {
            ".py",
            ".pyi",
            ".java",
            ".yml",
            ".yaml",
            ".json",
            ".toml",
            ".ini",
            ".cfg",
            ".conf",
            ".properties",
            ".sh",
            ".bash",
            ".zsh",
            ".ps1",
            ".xml",
            ".env",
        }
    ),
    "javascript": frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}),
    "iac": frozenset({".tf", ".tfvars", ".yml", ".yaml", ".json"}),
    "go": frozenset({".go"}),
    "xml": frozenset({".xml"}),
    "html": frozenset({".html", ".htm"}),
}

PLUGIN_KEY_TO_FILENAMES: dict[str, frozenset[str]] = {
    "text": frozenset({"Dockerfile", ".env", ".env.local", ".env.development", ".env.production"}),
    "iac": frozenset({"Dockerfile"}),
}


@dataclass(frozen=True, slots=True)
class PluginJarMetadata:
    """从插件 JAR 的 META-INF/MANIFEST.MF 解析出的核心元数据"""

    plugin_key: str
    version: str
    name: str
    jar_path: Path
    sha256: str
    jre_min_version: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """转换为可序列化的插件元信息字典"""
        return {
            "pluginKey": self.plugin_key,
            "version": self.version,
            "name": self.name,
            "fileName": self.jar_path.name,
            "sha256": self.sha256,
            "jreMinVersion": self.jre_min_version,
        }


@dataclass(frozen=True, slots=True)
class ResolvedRuntimeAssets:
    """已通过完整性、Java 版本与插件唯一性校验的运行时资产集合"""

    runtime_dir: Path
    java_bin: Path
    java_major: int
    java_version_raw: str
    sloop_lib_dir: Path
    sloop_version: str
    plugins: tuple[PluginJarMetadata, ...]
    manifest_generation: str
    manifest_mtime_ns: int

    @property
    def enabled_languages(self) -> tuple[str, ...]:
        """根据已加载插件自动推导出的 SLOOP Standalone 语言列表"""
        seen: list[str] = []
        for plugin in self.plugins:
            for lang in PLUGIN_KEY_TO_LANGUAGES.get(plugin.plugin_key, ()):
                if lang not in seen:
                    seen.append(lang)
        return tuple(seen) if seen else ("PYTHON",)

    @property
    def supported_extensions(self) -> set[str]:
        """根据已加载插件动态合并的支持文件扩展名集合"""
        exts: set[str] = set()
        for plugin in self.plugins:
            exts.update(PLUGIN_KEY_TO_EXTENSIONS.get(plugin.plugin_key, frozenset()))
        return exts or {".py", ".pyi"}

    @property
    def supported_filenames(self) -> set[str]:
        """根据已加载插件动态合并的特殊文件名集合"""
        names: set[str] = set()
        for plugin in self.plugins:
            names.update(PLUGIN_KEY_TO_FILENAMES.get(plugin.plugin_key, frozenset()))
        return names


def compute_file_hash(file_path: Path, algorithm: str = "sha256") -> str:
    """流式计算文件的十六进制哈希摘要"""
    hasher = hashlib.new(algorithm)
    with file_path.open("rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def parse_jar_manifest(jar_path: Path) -> PluginJarMetadata:
    """读取并解析 Sonar 插件 JAR 内的 META-INF/MANIFEST.MF

    Args:
        jar_path: 插件 JAR 文件路径。

    Returns:
        解析后的插件元数据对象。

    Raises:
        CodeQualityMcpError: 当 JAR 损坏或缺失 Plugin-Key 字段时抛出。
    """
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            manifest_name = next(
                (n for n in zf.namelist() if n.upper() == "META-INF/MANIFEST.MF"),
                None,
            )
            if manifest_name is None:
                raise CodeQualityMcpError(
                    ErrorCode.RUNTIME_PLUGIN_NOT_FOUND,
                    f"插件 JAR 缺少 MANIFEST.MF: {jar_path.name}",
                )
            raw_manifest = zf.read(manifest_name).decode("utf-8", errors="replace")
    except zipfile.BadZipFile as exc:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_CHECKSUM_MISMATCH,
            f"插件 JAR 文件已损坏（非合法 ZIP 归档）: {jar_path.name}",
        ) from exc

    # 处理 JAR MANIFEST 标准折行（以单个空格开头的续行）
    unfolded_lines: list[str] = []
    for line in raw_manifest.splitlines():
        if line.startswith(" ") and unfolded_lines:
            unfolded_lines[-1] += line[1:]
        else:
            unfolded_lines.append(line)

    headers: dict[str, str] = {}
    for line in unfolded_lines:
        if ":" in line:
            key, _, val = line.partition(":")
            headers[key.strip()] = val.strip()

    plugin_key = headers.get("Plugin-Key", "").strip()
    if not plugin_key:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_PLUGIN_NOT_FOUND,
            f"JAR 文件不是有效的 Sonar 插件（缺少 Plugin-Key）: {jar_path.name}",
        )

    version = headers.get("Plugin-Version", "unknown").strip()
    name = headers.get("Plugin-Name", plugin_key).strip()
    raw_jre_min = headers.get("Jre-Min-Version", "").strip()
    jre_min = int(raw_jre_min) if raw_jre_min.isdigit() else None

    return PluginJarMetadata(
        plugin_key=plugin_key,
        version=version,
        name=name,
        jar_path=jar_path,
        sha256=compute_file_hash(jar_path, "sha256"),
        jre_min_version=jre_min,
    )


def scan_and_validate_plugins(plugins_dir: Path) -> tuple[PluginJarMetadata, ...]:
    """扫描 plugins 目录并强制校验 Plugin-Key 唯一性

    Args:
        plugins_dir: 存放插件 JAR 的目录路径。

    Returns:
        按 plugin_key 字典序排列的插件元数据元组。

    Raises:
        CodeQualityMcpError: 当目录不存在、无任何插件或存在重复 Plugin-Key 时抛出。
    """
    if not plugins_dir.is_dir():
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_PLUGIN_NOT_FOUND,
            f"未找到插件目录: {plugins_dir}（请先运行 'code-quality-mcp runtime install'）",
        )

    jar_files = sorted(
        p for p in plugins_dir.iterdir() if p.is_file() and p.suffix.lower() == ".jar"
    )
    if not jar_files:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_PLUGIN_NOT_FOUND,
            f"插件目录为空，未安装任何 Sonar 插件 JAR: {plugins_dir}",
        )

    by_key: dict[str, PluginJarMetadata] = {}
    for jar_path in jar_files:
        meta = parse_jar_manifest(jar_path)
        existing = by_key.get(meta.plugin_key)
        if existing is not None:
            raise CodeQualityMcpError(
                ErrorCode.RUNTIME_DUPLICATE_PLUGIN,
                (
                    f"检测到重复的插件键 '{meta.plugin_key}': "
                    f"{existing.jar_path.name} 与 {meta.jar_path.name}"
                ),
                details={
                    "pluginKey": meta.plugin_key,
                    "files": [existing.jar_path.name, meta.jar_path.name],
                },
            )
        by_key[meta.plugin_key] = meta

    if "python" not in by_key and "java" not in by_key:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_PLUGIN_NOT_FOUND,
            "缺少必需的主语言分析插件（至少需安装 sonar-python-plugin 或 sonar-java-plugin）",
        )

    return tuple(by_key[k] for k in sorted(by_key))


def probe_java_version(java_bin: Path, *, min_major: int = MIN_JAVA_MAJOR) -> tuple[int, str]:
    """执行 java -version 解析主版本号并按指定下限校验版本要求

    Args:
        java_bin: 待探测的 java / java.exe 可执行文件路径。
        min_major: 允许的最低主版本号；运行 SLOOP JVM 默认要求 17+，
            探测目标项目 sonar.java.jdkHome 时可传入 8。

    Returns:
        二元组 (主版本号, 原始首行版本文本)。
    """
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            [str(java_bin), "-version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_JAVA_NOT_FOUND,
            f"无法执行 Java 可执行文件 {java_bin}: {exc}",
        ) from exc

    combined = f"{res.stderr}\n{res.stdout}".strip()
    if res.returncode != 0:
        detail = combined.splitlines()[0] if combined else "exit!=0"
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_JAVA_NOT_FOUND,
            f"Java 运行时不可用 ({java_bin}): {detail}",
        )

    match = _JAVA_VERSION_RE.search(combined)
    if not match:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_JAVA_UNSUPPORTED_VERSION,
            f"无法解析 Java 版本输出: {combined.splitlines()[0] if combined else 'empty'}",
        )

    major = int(match.group(1))
    if major == 1 and match.group(2):
        major = int(match.group(2))

    first_line = combined.splitlines()[0] if combined else str(major)
    if major < min_major:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_JAVA_UNSUPPORTED_VERSION,
            f"Java 版本过低（当前 {major}，要求 Java {min_major}+）: {java_bin}",
        )
    return major, first_line


def _find_bundled_java(runtime_dir: Path) -> Path | None:
    exe_name = "java.exe" if sys.platform == "win32" else "java"
    direct_candidates = [
        runtime_dir / "sloop" / "jre" / "bin" / exe_name,
        runtime_dir / "sloop" / "jre" / "Contents" / "Home" / "bin" / exe_name,
        runtime_dir / "jre" / "bin" / exe_name,
        runtime_dir / "jre" / "Contents" / "Home" / "bin" / exe_name,
    ]
    for cand in direct_candidates:
        if cand.is_file():
            return cand

    for sub in ("sloop/jre", "jre"):
        base = runtime_dir / sub
        if not base.is_dir():
            continue
        for hit in sorted(base.rglob(exe_name)):
            if hit.is_file() and hit.parent.name == "bin":
                return hit
    return None


def resolve_java_executable(
    runtime_dir: Path,
    explicit_java: Path | None = None,
) -> tuple[Path, int, str]:
    """按优先级探测并验证 Java 可执行文件"""
    if explicit_java is not None:
        if not explicit_java.is_file():
            raise CodeQualityMcpError(
                ErrorCode.RUNTIME_JAVA_NOT_FOUND,
                f"显式指定的 Java 可执行文件不存在: {explicit_java}",
            )
        major, raw_ver = probe_java_version(explicit_java)
        return explicit_java, major, raw_ver

    bundled = _find_bundled_java(runtime_dir)
    if bundled is not None:
        major, raw_ver = probe_java_version(bundled)
        return bundled, major, raw_ver

    exe_name = "java.exe" if sys.platform == "win32" else "java"
    system_candidates: list[Path] = []
    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        system_candidates.append(Path(java_home) / "bin" / exe_name)
    which_java = shutil.which(exe_name)
    if which_java:
        system_candidates.append(Path(which_java))

    for cand in system_candidates:
        if not cand.is_file():
            continue
        try:
            major, raw_ver = probe_java_version(cand)
            return cand, major, raw_ver
        except CodeQualityMcpError:
            continue

    raise CodeQualityMcpError(
        ErrorCode.RUNTIME_JAVA_NOT_FOUND,
        "未找到可用的 Java 17+ 运行时，请运行 'code-quality-mcp runtime install' "
        "自动安装内置便携运行时",
    )


def _locate_sloop_lib_dir(runtime_dir: Path) -> tuple[Path, str]:
    lib_dir = runtime_dir / "sloop" / "lib"
    if not lib_dir.is_dir():
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_SLOOP_NOT_FOUND,
            f"未找到 SLOOP 核心库目录: {lib_dir}（请先运行 'code-quality-mcp runtime install'）",
        )
    cli_jars = sorted(lib_dir.glob("sonarlint-backend-cli-*.jar"))
    if not cli_jars:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_SLOOP_NOT_FOUND,
            f"SLOOP lib 目录缺少 sonarlint-backend-cli-*.jar: {lib_dir}",
        )
    stem = cli_jars[0].stem
    version = stem.removeprefix("sonarlint-backend-cli-")
    return lib_dir, version


def read_manifest_generation(runtime_dir: Path) -> tuple[str, int]:
    """读取 runtime/manifest.json 的代数标识与修改时间纳秒戳，用于免重启热重载检测"""
    manifest_file = runtime_dir / "manifest.json"
    if not manifest_file.is_file():
        return "unmanaged", 0
    try:
        st = manifest_file.stat()
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        gen = (
            str(data.get("generationId", st.st_mtime_ns))
            if isinstance(data, dict)
            else str(st.st_mtime_ns)
        )
        return gen, st.st_mtime_ns
    except (OSError, json.JSONDecodeError):
        return "corrupted", 0


def resolve_runtime_assets(
    runtime_dir: Path,
    *,
    explicit_java: Path | None = None,
) -> ResolvedRuntimeAssets:
    """完整解析并验证 JRE、SLOOP 核心库与全部启用插件"""
    sloop_lib_dir, sloop_ver = _locate_sloop_lib_dir(runtime_dir)
    plugins = scan_and_validate_plugins(runtime_dir / "plugins")
    java_bin, java_major, java_raw = resolve_java_executable(runtime_dir, explicit_java)

    for plugin in plugins:
        if plugin.jre_min_version is not None and java_major < plugin.jre_min_version:
            raise CodeQualityMcpError(
                ErrorCode.RUNTIME_JAVA_UNSUPPORTED_VERSION,
                (
                    f"插件 {plugin.jar_path.name} 要求至少 Java {plugin.jre_min_version}，"
                    f"当前运行时为 Java {java_major}"
                ),
            )

    gen, mtime_ns = read_manifest_generation(runtime_dir)
    return ResolvedRuntimeAssets(
        runtime_dir=runtime_dir,
        java_bin=java_bin,
        java_major=java_major,
        java_version_raw=java_raw,
        sloop_lib_dir=sloop_lib_dir,
        sloop_version=sloop_ver,
        plugins=plugins,
        manifest_generation=gen,
        manifest_mtime_ns=mtime_ns,
    )
