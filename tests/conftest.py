"""测试固件与合成插件 JAR 构造工具"""

from __future__ import annotations

import zipfile
from pathlib import Path


def create_fake_plugin_jar(
    jar_path: Path,
    *,
    plugin_key: str = "python",
    version: str = "5.33.0.48743",
    jre_min_version: int = 17,
) -> Path:
    """在测试目录生成一个含合法 META-INF/MANIFEST.MF 的微型 JAR 文件"""
    jar_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = (
        "Manifest-Version: 1.0\r\n"
        f"Plugin-Key: {plugin_key}\r\n"
        f"Plugin-Version: {version}\r\n"
        f"Plugin-Name: Fake {plugin_key} Analyzer\r\n"
        f"Jre-Min-Version: {jre_min_version}\r\n\r\n"
    )
    with zipfile.ZipFile(jar_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("META-INF/MANIFEST.MF", manifest.encode("utf-8"))
    return jar_path


def create_fake_sloop_jar(lib_dir: Path, version: str = "12.4.0.88193") -> Path:
    """在测试 sloop/lib 目录生成一个占位 sonarlint-backend-cli JAR"""
    lib_dir.mkdir(parents=True, exist_ok=True)
    jar_path = lib_dir / f"sonarlint-backend-cli-{version}.jar"
    with zipfile.ZipFile(jar_path, "w") as zf:
        zf.writestr("META-INF/MANIFEST.MF", b"Manifest-Version: 1.0\r\n")
    return jar_path
