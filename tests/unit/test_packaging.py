"""源码忽略规则与 Wheel 构建打包完整性回归测试"""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_SRC_ROOT = REPO_ROOT / "src" / "code_quality_mcp"

REQUIRED_WHEEL_ENTRIES: tuple[str, ...] = (
    "code_quality_mcp/__init__.py",
    "code_quality_mcp/cli.py",
    "code_quality_mcp/core/capabilities.py",
    "code_quality_mcp/core/java_project.py",
    "code_quality_mcp/backends/javadoc_spec/__init__.py",
    "code_quality_mcp/backends/javadoc_spec/parser.py",
    "code_quality_mcp/backends/javadoc_spec/rules.py",
    "code_quality_mcp/backends/javadoc_spec/backend.py",
    "code_quality_mcp/preflight/graph_utils.py",
    "code_quality_mcp/preflight/python_analyzer.py",
    "code_quality_mcp/preflight/java_analyzer.py",
    "code_quality_mcp/runtime/__init__.py",
    "code_quality_mcp/runtime/assets.py",
    "code_quality_mcp/runtime/installer.py",
    "code_quality_mcp/runtime/platform_detect.py",
    "code_quality_mcp/runtime/runtime-lock.json",
    "code_quality_mcp/runtime/updater.py",
    "code_quality_mcp/resources/skill_bundle/SKILL.md",
    "code_quality_mcp/resources/skill_bundle/ops-lifecycle.md",
    "code_quality_mcp/resources/standards/python-arch-review.md",
    "code_quality_mcp/resources/standards/python-docstring-spec.md",
    "code_quality_mcp/resources/standards/java-arch-review.md",
    "code_quality_mcp/resources/standards/java-javadoc-spec.md",
)


def test_source_tree_not_ignored_by_gitignore() -> None:
    if not (REPO_ROOT / ".git").exists() or shutil.which("git") is None:
        pytest.skip("当前目录非 Git 工作树或未安装 git")

    source_files = [
        p.relative_to(REPO_ROOT).as_posix()
        for p in sorted(PKG_SRC_ROOT.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    ]
    assert "src/code_quality_mcp/runtime/__init__.py" in source_files
    assert "src/code_quality_mcp/runtime/runtime-lock.json" in source_files

    completed = subprocess.run(
        ["git", "check-ignore", "--stdin"],
        input="\n".join(source_files) + "\n",
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    ignored = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    assert ignored == [], f"以下源码/资源文件被 .gitignore 误忽略: {ignored}"


def test_built_wheel_contains_runtime_package_and_bundled_resources(tmp_path: Path) -> None:
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        pytest.skip("当前环境未安装 uv，跳过 wheel 构建校验")

    completed = subprocess.run(
        [uv_bin, "build", "--wheel", "--out-dir", str(tmp_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, f"wheel 构建失败: {completed.stderr}\n{completed.stdout}"

    wheels = list(tmp_path.glob("*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0], "r") as zf:
        entries = set(zf.namelist())

    missing = [entry for entry in REQUIRED_WHEEL_ENTRIES if entry not in entries]
    assert missing == [], f"构建出的 wheel 缺少关键模块或资源: {missing}"
