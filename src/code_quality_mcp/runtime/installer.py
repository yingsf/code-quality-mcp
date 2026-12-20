"""运行时资产确定性安装、离线归档导入与磁盘缓存瘦身模块

默认读取内置 runtime-lock.json 从 Maven Central 流式下载并强校验哈希；
安装全过程在同级 .staging 临时目录内完成，全部校验通过后原子替换正式目录。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tarfile
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from code_quality_mcp import __version__
from code_quality_mcp.core.path_utils import is_subpath, resolve_clean_path
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.runtime.assets import (
    PluginJarMetadata,
    compute_file_hash,
    resolve_runtime_assets,
    scan_and_validate_plugins,
)
from code_quality_mcp.runtime.platform_detect import PlatformInfo, detect_platform

LOCK_FILE_PATH = Path(__file__).resolve().parent / "runtime-lock.json"
WANTED_PLUGIN_PREFIXES: tuple[str, ...] = (
    "sonar-python-plugin-",
    "sonar-text-plugin-",
    "sonar-java-plugin-",
)
BACKUP_DIR_NAME = ".backup"


def load_runtime_lock() -> dict[str, Any]:
    """读取内置的声明式版本与校验和锁文件"""
    data = json.loads(LOCK_FILE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise CodeQualityMcpError(ErrorCode.INTERNAL_ERROR, "内置 runtime-lock.json 格式非法")
    return data


def build_maven_artifact_url(
    base_url: str,
    group_id: str,
    artifact_id: str,
    version: str,
    *,
    classifier: str | None = None,
    ext: str = "jar",
) -> str:
    """构造标准 Maven Central 制品下载 URL"""
    group_path = group_id.replace(".", "/")
    suffix = f"-{classifier}" if classifier else ""
    filename = f"{artifact_id}-{version}{suffix}.{ext}"
    return f"{base_url.rstrip('/')}/{group_path}/{artifact_id}/{version}/{filename}"


def download_with_checksum(
    url: str,
    dest_file: Path,
    *,
    expected_sha1: str | None = None,
    expected_sha256: str | None = None,
    timeout_sec: float = 120.0,
    progress_cb: Callable[[str], None] | None = None,
) -> None:
    """流式下载远程制品并在落盘后执行强制哈希校验"""
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    if progress_cb:
        progress_cb(f"正在下载 {dest_file.name} ...")

    req = urllib.request.Request(url, headers={"User-Agent": f"code-quality-mcp/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp, dest_file.open("wb") as out:
            while chunk := resp.read(131072):
                out.write(chunk)
    except OSError as exc:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_NETWORK_ERROR,
            f"下载运行时组件失败 ({url}): {exc}",
        ) from exc

    if expected_sha1 is not None:
        actual_sha1 = compute_file_hash(dest_file, "sha1")
        if actual_sha1.lower() != expected_sha1.strip().lower():
            dest_file.unlink(missing_ok=True)
            raise CodeQualityMcpError(
                ErrorCode.RUNTIME_CHECKSUM_MISMATCH,
                (
                    f"文件 SHA-1 校验不匹配 ({dest_file.name}): "
                    f"期望 {expected_sha1}，实际 {actual_sha1}"
                ),
            )

    if expected_sha256 is not None:
        actual_sha256 = compute_file_hash(dest_file, "sha256")
        if actual_sha256.lower() != expected_sha256.strip().lower():
            dest_file.unlink(missing_ok=True)
            raise CodeQualityMcpError(
                ErrorCode.RUNTIME_CHECKSUM_MISMATCH,
                (
                    f"文件 SHA-256 校验不匹配 ({dest_file.name}): "
                    f"期望 {expected_sha256}，实际 {actual_sha256}"
                ),
            )


def _extract_tar_archive(archive_path: Path, resolved_dest: Path) -> None:
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                continue
            target = resolve_clean_path(resolved_dest / member.name)
            if not is_subpath(target, resolved_dest):
                raise CodeQualityMcpError(
                    ErrorCode.SYMLINK_ESCAPE,
                    f"归档条目存在路径越界风险: {member.name}",
                )
        tf.extractall(path=resolved_dest, filter="data")


def _extract_zip_archive(archive_path: Path, resolved_dest: Path) -> None:
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            target = resolve_clean_path(resolved_dest / info.filename)
            if not is_subpath(target, resolved_dest):
                raise CodeQualityMcpError(
                    ErrorCode.SYMLINK_ESCAPE,
                    f"归档条目存在路径越界风险: {info.filename}",
                )
        zf.extractall(path=resolved_dest)


def safe_extract_archive(archive_path: Path, dest_dir: Path) -> None:
    """防路径穿越（ZipSlip / TarSlip）地将归档解压至目标目录"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = resolve_clean_path(dest_dir)
    lower_name = archive_path.name.lower()

    if lower_name.endswith((".tar.gz", ".tgz")):
        _extract_tar_archive(archive_path, resolved_dest)
    elif lower_name.endswith(".zip"):
        _extract_zip_archive(archive_path, resolved_dest)
    else:
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST,
            f"不支持的归档文件格式: {archive_path.name}",
        )


def ensure_executable_permissions(root_dir: Path) -> None:
    """在类 Unix 系统上确保解包出的 bin 目录可执行文件具备执行权限"""
    if os.name == "nt":
        return
    for bin_dir in root_dir.rglob("bin"):
        if not bin_dir.is_dir():
            continue
        for item in bin_dir.iterdir():
            if item.is_file():
                current_mode = item.stat().st_mode
                item.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def normalize_extracted_sloop_tree(raw_extract_dir: Path, target_sloop_dir: Path) -> None:
    """将解压后的 SLOOP 目录规整为统一的 target_sloop_dir/{lib,jre} 结构"""
    lib_dirs = [
        p
        for p in raw_extract_dir.rglob("lib")
        if p.is_dir() and list(p.glob("sonarlint-backend-cli-*.jar"))
    ]
    if not lib_dirs:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_SLOOP_NOT_FOUND,
            "归档中未找到包含 sonarlint-backend-cli-*.jar 的 lib 目录",
        )
    sloop_source_root = lib_dirs[0].parent
    target_sloop_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(sloop_source_root / "lib", target_sloop_dir / "lib", dirs_exist_ok=True)
    if (sloop_source_root / "jre").is_dir():
        shutil.copytree(sloop_source_root / "jre", target_sloop_dir / "jre", dirs_exist_ok=True)
    ensure_executable_permissions(target_sloop_dir)


def write_runtime_manifest(
    runtime_dir: Path,
    *,
    source: str,
    platform_key: str,
    sloop_version: str,
    plugins: tuple[PluginJarMetadata, ...],
) -> dict[str, Any]:
    """生成并写入包含 generationId 与各插件 SHA-256 的 manifest.json"""
    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "generationId": uuid.uuid4().hex[:16],
        "installedAt": datetime.now(UTC).isoformat(),
        "source": source,
        "platform": platform_key,
        "sloop": {"version": sloop_version},
        "plugins": {
            p.plugin_key: {
                "version": p.version,
                "fileName": p.jar_path.name,
                "sha256": p.sha256,
            }
            for p in plugins
        },
    }
    (runtime_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return manifest


def _is_already_installed_matching_lock(runtime_dir: Path, lock_data: dict[str, Any]) -> bool:
    manifest_file = runtime_dir / "manifest.json"
    if not manifest_file.is_file():
        return False
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        assets = resolve_runtime_assets(runtime_dir)
    except (OSError, json.JSONDecodeError, CodeQualityMcpError):
        return False

    locked_sloop_ver = str(lock_data["sloop"]["version"])
    if assets.sloop_version != locked_sloop_ver:
        return False

    installed_map = {p.plugin_key: p.version for p in assets.plugins}
    for p_key, p_spec in lock_data.get("plugins", {}).items():
        if installed_map.get(p_key) != str(p_spec["version"]):
            return False
    return isinstance(manifest, dict)


def _atomic_swap_runtime_dir(staging_runtime: Path, runtime_dir: Path) -> None:
    runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    old_tmp = runtime_dir.parent / f".runtime-old-{uuid.uuid4().hex[:8]}"
    try:
        if runtime_dir.exists():
            # 若存在历史 .backup 则迁移保留到新目录
            old_backup = runtime_dir / BACKUP_DIR_NAME
            if old_backup.is_dir() and not (staging_runtime / BACKUP_DIR_NAME).exists():
                shutil.move(str(old_backup), str(staging_runtime / BACKUP_DIR_NAME))
            runtime_dir.rename(old_tmp)
        staging_runtime.rename(runtime_dir)
    finally:
        if old_tmp.exists():
            shutil.rmtree(old_tmp, ignore_errors=True)


def _populate_from_local_tree(source_root: Path, staging_runtime: Path) -> None:
    normalize_extracted_sloop_tree(source_root, staging_runtime / "sloop")
    plugins_dst = staging_runtime / "plugins"
    plugins_dst.mkdir(parents=True, exist_ok=True)

    candidate_jars = sorted(source_root.rglob("*.jar"))
    copied_count = 0
    for jar in candidate_jars:
        if any(jar.name.startswith(prefix) for prefix in WANTED_PLUGIN_PREFIXES):
            shutil.copy2(jar, plugins_dst / jar.name)
            copied_count += 1

    if copied_count == 0:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_PLUGIN_NOT_FOUND,
            "在导入源中未找到 sonar-python-plugin、sonar-java-plugin 或 sonar-text-plugin: "
            f"{source_root}",
        )


def install_runtime(
    runtime_dir: Path,
    *,
    force: bool = False,
    from_archive: Path | None = None,
    from_dir: Path | None = None,
    explicit_java: Path | None = None,
    platform_info: PlatformInfo | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """执行确定性在线安装或本地归档/目录离线导入

    Args:
        runtime_dir: 目标运行时根目录。
        force: 为 True 时即使已匹配锁文件版本也强制重装。
        from_archive: 可选的本地离线归档包路径（支持 .zip 或 .tar.gz）。
        from_dir: 可选的本地已有目录路径。
        explicit_java: 可选的显式 Java 路径。
        platform_info: 可选的平台探测信息覆盖。
        progress_cb: 可选的进度回调通知函数。

    Returns:
        安装完成并经验证后的运行时状态摘要字典。
    """
    plat = platform_info or detect_platform()
    lock_data = load_runtime_lock()

    if (
        from_archive is None
        and from_dir is None
        and not force
        and _is_already_installed_matching_lock(runtime_dir, lock_data)
    ):
        assets = resolve_runtime_assets(runtime_dir, explicit_java=explicit_java)
        return {
            "action": "skipped_up_to_date",
            "runtimeDir": str(runtime_dir),
            "platform": plat.platform_key,
            "sloopVersion": assets.sloop_version,
            "plugins": [p.to_dict() for p in assets.plugins],
        }

    runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    work_staging = runtime_dir.parent / f".staging-{uuid.uuid4().hex[:10]}"
    dl_dir = work_staging / "downloads"
    extract_dir = work_staging / "extract"
    staging_rt = work_staging / "runtime"

    try:
        staging_rt.mkdir(parents=True, exist_ok=True)
        source_label = "maven-central"

        if from_archive is not None:
            resolved_arc = from_archive.expanduser().resolve()
            if not resolved_arc.is_file():
                raise CodeQualityMcpError(
                    ErrorCode.FILE_NOT_FOUND, f"归档文件不存在: {resolved_arc}"
                )
            safe_extract_archive(resolved_arc, extract_dir)
            _populate_from_local_tree(extract_dir, staging_rt)
            source_label = f"archive:{resolved_arc.name}"
        elif from_dir is not None:
            resolved_dir = from_dir.expanduser().resolve()
            if not resolved_dir.is_dir():
                raise CodeQualityMcpError(
                    ErrorCode.FILE_NOT_FOUND, f"导入目录不存在: {resolved_dir}"
                )
            _populate_from_local_tree(resolved_dir, staging_rt)
            source_label = f"dir:{resolved_dir}"
        else:
            _download_and_stage_from_lock(
                lock_data, plat, dl_dir, extract_dir, staging_rt, progress_cb
            )

        plugins = scan_and_validate_plugins(staging_rt / "plugins")
        staged_assets = resolve_runtime_assets(staging_rt, explicit_java=explicit_java)
        write_runtime_manifest(
            staging_rt,
            source=source_label,
            platform_key=plat.platform_key,
            sloop_version=staged_assets.sloop_version,
            plugins=plugins,
        )
        _atomic_swap_runtime_dir(staging_rt, runtime_dir)
    finally:
        if work_staging.exists():
            shutil.rmtree(work_staging, ignore_errors=True)

    final_assets = resolve_runtime_assets(runtime_dir, explicit_java=explicit_java)
    return {
        "action": "installed",
        "runtimeDir": str(runtime_dir),
        "platform": plat.platform_key,
        "javaBin": str(final_assets.java_bin),
        "javaMajor": final_assets.java_major,
        "sloopVersion": final_assets.sloop_version,
        "plugins": [p.to_dict() for p in final_assets.plugins],
    }


def _download_and_stage_from_lock(
    lock_data: dict[str, Any],
    plat: PlatformInfo,
    dl_dir: Path,
    extract_dir: Path,
    staging_rt: Path,
    progress_cb: Callable[[str], None] | None,
) -> None:
    base_url = str(lock_data["mavenBaseUrl"])
    sloop_cfg = lock_data["sloop"]
    plat_map = sloop_cfg["platforms"]
    if plat.platform_key not in plat_map:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UNSUPPORTED_PLATFORM,
            f"runtime-lock.json 未配置平台 {plat.platform_key}",
        )

    p_entry = plat_map[plat.platform_key]
    sloop_ver = str(sloop_cfg["version"])
    ext = str(p_entry["ext"])
    classifier = str(p_entry["classifier"])
    sloop_url = build_maven_artifact_url(
        base_url,
        str(sloop_cfg["groupId"]),
        str(sloop_cfg["artifactId"]),
        sloop_ver,
        classifier=classifier,
        ext=ext,
    )
    sloop_arc = dl_dir / f"sloop-{classifier}.{ext}"
    download_with_checksum(
        sloop_url,
        sloop_arc,
        expected_sha1=str(p_entry["sha1"]),
        progress_cb=progress_cb,
    )
    safe_extract_archive(sloop_arc, extract_dir / "sloop")
    normalize_extracted_sloop_tree(extract_dir / "sloop", staging_rt / "sloop")

    # Windows ARM64 等使用 no-arch SLOOP 包的平台补充下载便携 JRE
    fallback_jres = lock_data.get("fallbackJre", {})
    if classifier == "no-arch" and plat.platform_key in fallback_jres:
        jre_spec = fallback_jres[plat.platform_key]
        jre_arc = dl_dir / "portable-jre.zip"
        download_with_checksum(
            str(jre_spec["url"]),
            jre_arc,
            expected_sha256=str(jre_spec["sha256"]),
            progress_cb=progress_cb,
        )
        jre_extract = extract_dir / "jre"
        safe_extract_archive(jre_arc, jre_extract)
        shutil.copytree(jre_extract, staging_rt / "jre", dirs_exist_ok=True)
        ensure_executable_permissions(staging_rt / "jre")

    plugins_dst = staging_rt / "plugins"
    plugins_dst.mkdir(parents=True, exist_ok=True)
    for _, plug_cfg in lock_data["plugins"].items():
        p_ver = str(plug_cfg["version"])
        p_art = str(plug_cfg["artifactId"])
        jar_name = f"{p_art}-{p_ver}.jar"
        jar_url = build_maven_artifact_url(
            base_url,
            str(plug_cfg["groupId"]),
            p_art,
            p_ver,
            ext="jar",
        )
        download_with_checksum(
            jar_url,
            plugins_dst / jar_name,
            expected_sha1=str(plug_cfg["sha1"]),
            progress_cb=progress_cb,
        )


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


def clean_runtime_caches(runtime_dir: Path, cache_dir: Path) -> dict[str, Any]:
    """清理磁盘临时缓存、残余 staging 目录以及 runtime/.backup 旧版本备份"""
    freed = 0
    cleaned_items: list[str] = []

    backup_dir = runtime_dir / BACKUP_DIR_NAME
    if backup_dir.exists():
        freed += _dir_size_bytes(backup_dir)
        shutil.rmtree(backup_dir, ignore_errors=True)
        cleaned_items.append(str(backup_dir))

    if runtime_dir.parent.is_dir():
        for sibling in runtime_dir.parent.iterdir():
            if sibling.name.startswith((".staging-", ".runtime-old-")):
                freed += _dir_size_bytes(sibling)
                shutil.rmtree(sibling, ignore_errors=True)
                cleaned_items.append(str(sibling))

    if cache_dir.exists():
        freed += _dir_size_bytes(cache_dir)
        shutil.rmtree(cache_dir, ignore_errors=True)
        cleaned_items.append(str(cache_dir))

    return {
        "cleanedPaths": cleaned_items,
        "freedBytes": freed,
    }
