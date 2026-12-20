"""跨平台硬件架构探测、JAR 唯一性校验、ZipSlip 防护与热升级金丝雀回滚单元测试"""

from __future__ import annotations

import os
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from tests.conftest import create_fake_plugin_jar, create_fake_sloop_jar

from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.runtime.assets import ResolvedRuntimeAssets, scan_and_validate_plugins
from code_quality_mcp.runtime.installer import safe_extract_archive, write_runtime_manifest
from code_quality_mcp.runtime.platform_detect import detect_platform
from code_quality_mcp.runtime.updater import rollback_runtime, update_runtime


def test_platform_detection_covers_all_supported_architectures() -> None:
    # 1. macOS Apple Silicon 原生与 Rosetta 穿透（>=16GB 默认 -Xmx1024m）
    m_native = detect_platform(
        sys_platform_override="darwin", machine_override="arm64", ram_mb_override=32768
    )
    assert m_native.platform_key == "darwin-arm64"
    assert m_native.adaptive_jvm_opts() == ("-Xmx1024m",)

    m_mid_ram = detect_platform(
        sys_platform_override="darwin", machine_override="arm64", ram_mb_override=8192
    )
    assert m_mid_ram.adaptive_jvm_opts() == ("-Xmx768m",)

    m_rosetta = detect_platform(
        sys_platform_override="darwin",
        machine_override="x86_64",
        rosetta_arm64_override=True,
        ram_mb_override=16384,
    )
    assert m_rosetta.platform_key == "darwin-arm64"

    # 2. macOS Intel x64
    intel_mac = detect_platform(
        sys_platform_override="darwin",
        machine_override="x86_64",
        rosetta_arm64_override=False,
        ram_mb_override=32768,
    )
    assert intel_mac.platform_key == "darwin-x64"

    # 3. Linux x64 与 ARM64（含 <=4GB 小内存自适应参数）
    linux_x64 = detect_platform(
        sys_platform_override="linux", machine_override="x86_64", ram_mb_override=16384
    )
    assert linux_x64.platform_key == "linux-x64"

    linux_arm64_low_ram = detect_platform(
        sys_platform_override="linux", machine_override="aarch64", ram_mb_override=3840
    )
    assert linux_arm64_low_ram.platform_key == "linux-arm64"
    assert linux_arm64_low_ram.adaptive_jvm_opts() == ("-Xmx384m", "-XX:+UseSerialGC")

    # 4. Windows x64 与 ARM64
    win_x64 = detect_platform(
        sys_platform_override="win32", machine_override="AMD64", ram_mb_override=16384
    )
    assert win_x64.platform_key == "windows-x64"
    win_arm = detect_platform(
        sys_platform_override="win32", machine_override="ARM64", ram_mb_override=16384
    )
    assert win_arm.platform_key == "windows-arm64"

    # 5. 拒绝 32 位 ARMv7
    with pytest.raises(CodeQualityMcpError) as exc_32:
        detect_platform(sys_platform_override="linux", machine_override="armv7l")
    assert exc_32.value.code == ErrorCode.RUNTIME_UNSUPPORTED_PLATFORM


def test_linux_memory_probe_without_procfs(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺少内存信息文件时按系统能力读取物理页，未提供接口则返回未知"""
    with patch(
        "code_quality_mcp.runtime.platform_detect._parse_proc_meminfo_mb", return_value=None
    ):
        monkeypatch.delattr(os, "sysconf", raising=False)
        unknown = detect_platform(sys_platform_override="linux", machine_override="x86_64")
        assert unknown.total_ram_mb is None

        sizes = {"SC_PHYS_PAGES": 524288, "SC_PAGE_SIZE": 4096}
        monkeypatch.setattr(os, "sysconf", sizes.__getitem__, raising=False)
        info = detect_platform(sys_platform_override="linux", machine_override="x86_64")
        assert info.total_ram_mb == 2048


def test_duplicate_plugin_key_and_zip_slip_blocked(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    create_fake_plugin_jar(
        plugins_dir / "sonar-python-plugin-5.32.jar", plugin_key="python", version="5.32"
    )
    create_fake_plugin_jar(
        plugins_dir / "sonar-python-plugin-5.33.jar", plugin_key="python", version="5.33"
    )

    with pytest.raises(CodeQualityMcpError) as exc_dup:
        scan_and_validate_plugins(plugins_dir)
    assert exc_dup.value.code == ErrorCode.RUNTIME_DUPLICATE_PLUGIN

    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../escaped.txt", "boom")

    with pytest.raises(CodeQualityMcpError) as exc_slip:
        safe_extract_archive(evil_zip, tmp_path / "out")
    assert exc_slip.value.code == ErrorCode.SYMLINK_ESCAPE


async def test_canary_smoke_failure_leaves_runtime_untouched_and_success_supports_rollback(
    tmp_path: Path,
) -> None:
    rt_dir = tmp_path / "runtime"
    create_fake_sloop_jar(rt_dir / "sloop" / "lib", version="12.4.0.88193")
    create_fake_plugin_jar(
        rt_dir / "plugins" / "sonar-python-plugin-5.32.0.jar", plugin_key="python", version="5.32.0"
    )
    create_fake_plugin_jar(
        rt_dir / "plugins" / "sonar-java-plugin-9.0.0.jar", plugin_key="java", version="9.0.0"
    )
    create_fake_plugin_jar(
        rt_dir / "plugins" / "sonar-text-plugin-2.55.0.jar", plugin_key="text", version="2.55.0"
    )

    exe_name = "java.exe" if sys.platform == "win32" else "java"
    fake_java = rt_dir / "sloop" / "jre" / "bin" / exe_name
    fake_java.parent.mkdir(parents=True, exist_ok=True)
    fake_java.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_java.chmod(0o755)

    initial_plugins = scan_and_validate_plugins(rt_dir / "plugins")
    write_runtime_manifest(
        rt_dir,
        source="test",
        platform_key="darwin-arm64",
        sloop_version="12.4.0.88193",
        plugins=initial_plugins,
    )
    orig_gen = (rt_dir / "manifest.json").read_text(encoding="utf-8")

    # 构造待下载的新版插件 JAR 源文件
    remote_jar = tmp_path / "remote_python_5.34.jar"
    create_fake_plugin_jar(remote_jar, plugin_key="python", version="5.34.0")

    def fake_download(url: str, dest: Path, **_kwargs: Any) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(remote_jar.read_bytes())

    def fake_latest(_base: str, _grp: str, art: str) -> str:
        if "python" in art:
            return "5.34.0"
        if "java" in art:
            return "9.0.0"
        return "2.55.0"

    async def failing_smoke(_cand: ResolvedRuntimeAssets) -> dict[str, Any]:
        raise RuntimeError("Incompatible Plugin API")

    with (
        patch("code_quality_mcp.runtime.assets.probe_java_version", return_value=(21, "21.0.2")),
        patch(
            "code_quality_mcp.runtime.updater.fetch_latest_maven_release", side_effect=fake_latest
        ),
        patch("code_quality_mcp.runtime.updater.fetch_maven_sha1", return_value="a" * 40),
        patch("code_quality_mcp.runtime.updater.download_with_checksum", side_effect=fake_download),
    ):
        # 1. 冒烟门禁失败：必须抛出 RUNTIME_UPDATE_SMOKE_FAILED 且现网 5.32.0 毫发无损
        with pytest.raises(CodeQualityMcpError) as exc_smoke:
            await update_runtime(rt_dir, smoke_runner=failing_smoke)
        assert exc_smoke.value.code == ErrorCode.RUNTIME_UPDATE_SMOKE_FAILED
        assert (rt_dir / "plugins" / "sonar-python-plugin-5.32.0.jar").is_file()
        assert not (rt_dir / "plugins" / "sonar-python-plugin-5.34.0.jar").exists()
        assert (rt_dir / "manifest.json").read_text(encoding="utf-8") == orig_gen

        # 2. 冒烟门禁通过：原子切换至 5.34.0，且 .backup 仅保留 1 份旧版 5.32.0
        async def passing_smoke(_cand: ResolvedRuntimeAssets) -> dict[str, Any]:
            return {"ok": True, "warmAnalysisMs": 50}

        upd_res = await update_runtime(rt_dir, smoke_runner=passing_smoke)
        assert upd_res["action"] == "updated"
        assert (rt_dir / "plugins" / "sonar-python-plugin-5.34.0.jar").is_file()
        assert not (rt_dir / "plugins" / "sonar-python-plugin-5.32.0.jar").exists()
        assert (rt_dir / ".backup" / "plugins" / "sonar-python-plugin-5.32.0.jar").is_file()

        # 3. 一键回滚：恢复 5.32.0 并清空 .backup
        rb_res = rollback_runtime(rt_dir)
        assert rb_res["action"] == "rolled_back"
        assert (rt_dir / "plugins" / "sonar-python-plugin-5.32.0.jar").is_file()
        assert not (rt_dir / ".backup").exists()
