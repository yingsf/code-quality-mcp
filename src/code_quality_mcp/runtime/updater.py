"""Maven Central 插件独立追新、金丝雀冒烟门禁、单版本原子备份与一键回滚模块

确保即使本工具代码长期不升级，用户也能随时安全同步官方最新 sonar-python 与 sonar-text 插件；
升级必须先在隔离 .staging 目录内通过真实引擎冒烟验证才准许替换现网，不兼容时自动丢弃保持原环境完好。
"""

from __future__ import annotations

import shutil
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from code_quality_mcp import __version__
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.runtime.assets import (
    ResolvedRuntimeAssets,
    resolve_runtime_assets,
    scan_and_validate_plugins,
)
from code_quality_mcp.runtime.installer import (
    build_maven_artifact_url,
    download_with_checksum,
    load_runtime_lock,
    normalize_extracted_sloop_tree,
    safe_extract_archive,
    write_runtime_manifest,
)
from code_quality_mcp.runtime.platform_detect import PlatformInfo, detect_platform

SmokeProbeRunner = Callable[[ResolvedRuntimeAssets], Awaitable[dict[str, Any]]]
MANIFEST_FILENAME = "manifest.json"


def _fetch_text(url: str, timeout_sec: float = 20.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": f"code-quality-mcp/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_bytes: bytes = resp.read()
            return raw_bytes.decode("utf-8", errors="replace").strip()
    except OSError as exc:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_NETWORK_ERROR,
            f"请求远程元数据失败 ({url}): {exc}",
        ) from exc


def fetch_latest_maven_release(base_url: str, group_id: str, artifact_id: str) -> str:
    """解析 Maven Central maven-metadata.xml 获取最新正式发布版本号"""
    group_path = group_id.replace(".", "/")
    meta_url = f"{base_url.rstrip('/')}/{group_path}/{artifact_id}/maven-metadata.xml"
    xml_text = _fetch_text(meta_url)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_NETWORK_ERROR,
            f"解析 maven-metadata.xml 失败 ({meta_url}): {exc}",
        ) from exc

    release_el = root.find("./versioning/release")
    if release_el is not None and release_el.text and release_el.text.strip():
        return release_el.text.strip()

    latest_el = root.find("./versioning/latest")
    if latest_el is not None and latest_el.text and latest_el.text.strip():
        return latest_el.text.strip()

    raise CodeQualityMcpError(
        ErrorCode.RUNTIME_NETWORK_ERROR,
        f"maven-metadata.xml 未包含 release 版本信息 ({meta_url})",
    )


def fetch_maven_sha1(artifact_url: str) -> str:
    """拉取 Maven Central 官方配套的 .sha1 校验值"""
    raw = _fetch_text(f"{artifact_url}.sha1")
    token = raw.split()[0] if raw else ""
    if len(token) != 40:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_CHECKSUM_MISMATCH,
            f"获取到的远程 SHA-1 摘要格式异常 ({artifact_url}.sha1): {raw[:60]}",
        )
    return token


def check_runtime_updates(
    runtime_dir: Path,
    *,
    include_sloop: bool = False,
    explicit_java: Path | None = None,
) -> dict[str, Any]:
    """只读对比本地已安装版本与 Maven Central 官方最新正式版"""
    current = resolve_runtime_assets(runtime_dir, explicit_java=explicit_java)
    lock_data = load_runtime_lock()
    base_url = str(lock_data["mavenBaseUrl"])

    installed_plugins = {p.plugin_key: p.version for p in current.plugins}
    plugin_updates: list[dict[str, Any]] = []

    for p_key, p_cfg in lock_data["plugins"].items():
        group_id = str(p_cfg["groupId"])
        artifact_id = str(p_cfg["artifactId"])
        latest_ver = fetch_latest_maven_release(base_url, group_id, artifact_id)
        local_ver = installed_plugins.get(p_key)
        plugin_updates.append(
            {
                "pluginKey": p_key,
                "artifactId": artifact_id,
                "groupId": group_id,
                "currentVersion": local_ver,
                "latestVersion": latest_ver,
                "updateAvailable": local_ver != latest_ver,
            }
        )

    sloop_info: dict[str, Any] | None = None
    if include_sloop:
        sloop_cfg = lock_data["sloop"]
        latest_sloop = fetch_latest_maven_release(
            base_url,
            str(sloop_cfg["groupId"]),
            str(sloop_cfg["artifactId"]),
        )
        sloop_info = {
            "currentVersion": current.sloop_version,
            "latestVersion": latest_sloop,
            "updateAvailable": current.sloop_version != latest_sloop,
        }

    has_any = any(bool(item["updateAvailable"]) for item in plugin_updates) or bool(
        sloop_info and sloop_info["updateAvailable"]
    )
    return {
        "hasUpdates": has_any,
        "plugins": plugin_updates,
        "sloop": sloop_info,
    }


def _stage_candidate_plugins(
    *,
    current: ResolvedRuntimeAssets,
    plugin_items: list[dict[str, Any]],
    base_url: str,
    plugins_dst: Path,
    progress_cb: Callable[[str], None] | None,
) -> None:
    current_by_key = {p.plugin_key: p for p in current.plugins}
    for item in plugin_items:
        p_key = str(item["pluginKey"])
        if item["updateAvailable"]:
            ver = str(item["latestVersion"])
            art = str(item["artifactId"])
            grp = str(item["groupId"])
            jar_url = build_maven_artifact_url(base_url, grp, art, ver, ext="jar")
            sha1 = fetch_maven_sha1(jar_url)
            dst_jar = plugins_dst / f"{art}-{ver}.jar"
            download_with_checksum(
                jar_url, dst_jar, expected_sha1=sha1, progress_cb=progress_cb
            )
        elif p_key in current_by_key:
            src_jar = current_by_key[p_key].jar_path
            shutil.copy2(src_jar, plugins_dst / src_jar.name)

    managed_keys = {str(it["pluginKey"]) for it in plugin_items}
    for extra_key, extra_meta in current_by_key.items():
        if extra_key not in managed_keys:
            shutil.copy2(extra_meta.jar_path, plugins_dst / extra_meta.jar_path.name)


async def _run_canary_smoke_or_abort(
    smoke_runner: SmokeProbeRunner,
    cand_assets: ResolvedRuntimeAssets,
    *,
    include_sloop: bool,
    progress_cb: Callable[[str], None] | None,
) -> dict[str, Any]:
    if progress_cb:
        progress_cb("正在执行金丝雀真机冒烟验证 ...")
    try:
        return await smoke_runner(cand_assets)
    except Exception as exc:
        hint = (
            "可尝试追加 --include-sloop 同步升级引擎，或保留当前稳定版本"
            if not include_sloop
            else "新版组件与当前协议层不兼容，已自动保留原环境不动"
        )
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED,
            f"金丝雀冒烟门禁未通过，已自动中止切换并保留原运行时完好 ({hint}): {exc}",
        ) from exc


async def update_runtime(
    runtime_dir: Path,
    *,
    smoke_runner: SmokeProbeRunner,
    include_sloop: bool = False,
    explicit_java: Path | None = None,
    platform_info: PlatformInfo | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """下载最新官方插件并通过金丝雀冒烟门禁后执行单备份原子替换

    Args:
        runtime_dir: 当前服役的运行时根目录。
        smoke_runner: 异步冒烟验证器，接收候选 ResolvedRuntimeAssets 执行真实探针分析。
        include_sloop: 是否同步检查更新 SLOOP 引擎。
        explicit_java: 可选的显式 Java 可执行文件路径。
        platform_info: 可选的平台信息覆盖。
        progress_cb: 可选的进度文本回调。

    Returns:
        包含更新前后版本对比与冒烟探针耗时结果的状态字典。

    Raises:
        CodeQualityMcpError: 当网络失败、哈希不匹配或金丝雀冒烟未通过时抛出（现网保持完好）。
    """
    plat = platform_info or detect_platform()
    current = resolve_runtime_assets(runtime_dir, explicit_java=explicit_java)
    check_res = check_runtime_updates(
        runtime_dir,
        include_sloop=include_sloop,
        explicit_java=explicit_java,
    )
    if not check_res["hasUpdates"]:
        return {
            "action": "up_to_date",
            "sloopVersion": current.sloop_version,
            "plugins": [p.to_dict() for p in current.plugins],
        }

    lock_data = load_runtime_lock()
    base_url = str(lock_data["mavenBaseUrl"])
    staging_root = runtime_dir.parent / f".staging-update-{uuid.uuid4().hex[:10]}"
    dl_dir = staging_root / "downloads"
    cand_rt = staging_root / "candidate"

    try:
        plugins_dst = cand_rt / "plugins"
        plugins_dst.mkdir(parents=True, exist_ok=True)
        sloop_updated = bool(check_res["sloop"] and check_res["sloop"]["updateAvailable"])

        if sloop_updated:
            new_sloop_ver = str(check_res["sloop"]["latestVersion"])
            _stage_updated_sloop(
                lock_data, plat, base_url, new_sloop_ver, dl_dir, staging_root, cand_rt, progress_cb
            )
        else:
            shutil.copytree(runtime_dir / "sloop", cand_rt / "sloop")
            if (runtime_dir / "jre").is_dir():
                shutil.copytree(runtime_dir / "jre", cand_rt / "jre")

        _stage_candidate_plugins(
            current=current,
            plugin_items=list(check_res["plugins"]),
            base_url=base_url,
            plugins_dst=plugins_dst,
            progress_cb=progress_cb,
        )

        scan_and_validate_plugins(plugins_dst)
        cand_assets = resolve_runtime_assets(cand_rt, explicit_java=explicit_java)
        smoke_result = await _run_canary_smoke_or_abort(
            smoke_runner,
            cand_assets,
            include_sloop=include_sloop,
            progress_cb=progress_cb,
        )

        _commit_candidate_with_single_backup(
            runtime_dir=runtime_dir,
            cand_rt=cand_rt,
            sloop_updated=sloop_updated,
            plat_key=plat.platform_key,
            sloop_version=cand_assets.sloop_version,
        )
    finally:
        if staging_root.exists():
            shutil.rmtree(staging_root, ignore_errors=True)

    final_assets = resolve_runtime_assets(runtime_dir, explicit_java=explicit_java)
    return {
        "action": "updated",
        "sloopVersion": final_assets.sloop_version,
        "plugins": [p.to_dict() for p in final_assets.plugins],
        "smokeProbe": smoke_result,
    }


def _stage_updated_sloop(
    lock_data: dict[str, Any],
    plat: PlatformInfo,
    base_url: str,
    new_sloop_ver: str,
    dl_dir: Path,
    staging_root: Path,
    cand_rt: Path,
    progress_cb: Callable[[str], None] | None,
) -> None:
    sloop_cfg = lock_data["sloop"]
    p_entry = sloop_cfg["platforms"].get(plat.platform_key)
    if p_entry is None:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_UNSUPPORTED_PLATFORM,
            f"不支持平台 {plat.platform_key} 的自动 SLOOP 更新",
        )
    classifier = str(p_entry["classifier"])
    ext = str(p_entry["ext"])
    sloop_url = build_maven_artifact_url(
        base_url,
        str(sloop_cfg["groupId"]),
        str(sloop_cfg["artifactId"]),
        new_sloop_ver,
        classifier=classifier,
        ext=ext,
    )
    sha1 = fetch_maven_sha1(sloop_url)
    arc_path = dl_dir / f"sloop-{new_sloop_ver}.{ext}"
    download_with_checksum(sloop_url, arc_path, expected_sha1=sha1, progress_cb=progress_cb)
    extract_sloop = staging_root / "extract_sloop"
    safe_extract_archive(arc_path, extract_sloop)
    normalize_extracted_sloop_tree(extract_sloop, cand_rt / "sloop")


def _commit_candidate_with_single_backup(
    *,
    runtime_dir: Path,
    cand_rt: Path,
    sloop_updated: bool,
    plat_key: str,
    sloop_version: str,
) -> None:
    backup_dir = runtime_dir / ".backup"
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)

    # 仅保留最近 1 份备份
    shutil.move(str(runtime_dir / "plugins"), str(backup_dir / "plugins"))
    manifest_src = runtime_dir / MANIFEST_FILENAME
    if manifest_src.is_file():
        shutil.copy2(manifest_src, backup_dir / MANIFEST_FILENAME)

    if sloop_updated and (runtime_dir / "sloop").exists():
        shutil.move(str(runtime_dir / "sloop"), str(backup_dir / "sloop"))
        shutil.move(str(cand_rt / "sloop"), str(runtime_dir / "sloop"))

    shutil.move(str(cand_rt / "plugins"), str(runtime_dir / "plugins"))
    refreshed_plugins = scan_and_validate_plugins(runtime_dir / "plugins")
    write_runtime_manifest(
        runtime_dir,
        source="maven-central-update",
        platform_key=plat_key,
        sloop_version=sloop_version,
        plugins=refreshed_plugins,
    )


def rollback_runtime(
    runtime_dir: Path,
    *,
    explicit_java: Path | None = None,
) -> dict[str, Any]:
    """将运行时从 runtime/.backup 一键原子回退到上一版本"""
    backup_dir = runtime_dir / ".backup"
    if not (backup_dir / "plugins").is_dir():
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_BACKUP_NOT_FOUND,
            f"未找到可回滚的历史备份目录: {backup_dir}",
        )

    old_plugins_tmp = runtime_dir / f".plugins-discard-{uuid.uuid4().hex[:8]}"
    old_sloop_tmp = runtime_dir / f".sloop-discard-{uuid.uuid4().hex[:8]}"
    try:
        if (runtime_dir / "plugins").exists():
            (runtime_dir / "plugins").rename(old_plugins_tmp)
        (backup_dir / "plugins").rename(runtime_dir / "plugins")

        if (backup_dir / "sloop").is_dir():
            if (runtime_dir / "sloop").exists():
                (runtime_dir / "sloop").rename(old_sloop_tmp)
            (backup_dir / "sloop").rename(runtime_dir / "sloop")

        plat = detect_platform()
        assets = resolve_runtime_assets(runtime_dir, explicit_java=explicit_java)
        write_runtime_manifest(
            runtime_dir,
            source="rollback",
            platform_key=plat.platform_key,
            sloop_version=assets.sloop_version,
            plugins=assets.plugins,
        )
    finally:
        shutil.rmtree(old_plugins_tmp, ignore_errors=True)
        shutil.rmtree(old_sloop_tmp, ignore_errors=True)
        shutil.rmtree(backup_dir, ignore_errors=True)

    restored = resolve_runtime_assets(runtime_dir, explicit_java=explicit_java)
    return {
        "action": "rolled_back",
        "sloopVersion": restored.sloop_version,
        "plugins": [p.to_dict() for p in restored.plugins],
    }
