"""跨平台路径、URI 规范化、Git 未跟踪文件采集与分级工作区安全边界单元测试"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_quality_mcp.core.git_changes import collect_git_changes, collect_project_files
from code_quality_mcp.core.path_utils import (
    from_file_uri,
    normalize_windows_drive_in_uri,
    strip_windows_extended_prefix,
    to_file_uri,
    validate_target_files,
)
from code_quality_mcp.core.workspace import validate_workspace_and_project_root
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode


def test_windows_drive_and_extended_prefix_normalization() -> None:
    assert (
        normalize_windows_drive_in_uri("file:///c:/Users/dev/app.py")
        == "file:///C:/Users/dev/app.py"
    )
    assert normalize_windows_drive_in_uri("file:///D:/repo/a.py") == "file:///D:/repo/a.py"
    assert strip_windows_extended_prefix("\\\\?\\C:\\repo\\a.py") == "C:\\repo\\a.py"
    assert strip_windows_extended_prefix("\\\\?\\UNC\\srv\\share\\a.py") == "\\\\srv\\share\\a.py"


def test_symlink_path_uri_consistency(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_proj"
    real_dir.mkdir()
    target_py = real_dir / "main.py"
    target_py.write_text("x = 1\n", encoding="utf-8")

    link_dir = tmp_path / "linked_proj"
    link_dir.symlink_to(real_dir)

    assert to_file_uri(target_py) == to_file_uri(link_dir / "main.py")
    assert from_file_uri(to_file_uri(link_dir / "main.py")) == target_py.resolve()


def test_workspace_blocks_sensitive_and_symlink_escape(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir()
    secret_file = ssh_dir / "id_rsa.py"
    secret_file.write_text("key = 'x'\n", encoding="utf-8")

    # 1. 禁止直接将用户主目录作为 project_root
    with pytest.raises(CodeQualityMcpError) as exc_home:
        validate_workspace_and_project_root(fake_home, home_dir=fake_home)
    assert exc_home.value.code == ErrorCode.SENSITIVE_PATH_BLOCKED

    # 2. 禁止访问 ~/.ssh 等凭据目录
    with pytest.raises(CodeQualityMcpError) as exc_ssh:
        validate_workspace_and_project_root(ssh_dir, home_dir=fake_home)
    assert exc_ssh.value.code == ErrorCode.SENSITIVE_PATH_BLOCKED

    # 3. 拦截指向项目外的软链逃逸
    proj = fake_home / "project"
    proj.mkdir()
    outside = fake_home / "outside.py"
    outside.write_text("a = 1\n", encoding="utf-8")
    escape_link = proj / "escape.py"
    escape_link.symlink_to(outside)

    with pytest.raises(CodeQualityMcpError) as exc_esc:
        validate_workspace_and_project_root(proj, target_files=[escape_link], home_dir=fake_home)
    assert exc_esc.value.code == ErrorCode.SYMLINK_ESCAPE

    # 4. 显式白名单严格生效
    allowed_dir = fake_home / "allowed"
    allowed_dir.mkdir()
    with pytest.raises(CodeQualityMcpError) as exc_ws:
        validate_workspace_and_project_root(
            proj,
            explicit_workspace_roots=[allowed_dir],
            home_dir=fake_home,
        )
    assert exc_ws.value.code == ErrorCode.WORKSPACE_VIOLATION


def test_validate_target_files_limit_and_extension(tmp_path: Path) -> None:
    (tmp_path / "note.bin").write_bytes(b"\x00\x01")
    with pytest.raises(CodeQualityMcpError) as exc_type:
        validate_target_files(
            [tmp_path / "note.bin"],
            project_root=tmp_path,
            allowed_extensions={".py"},
        )
    assert exc_type.value.code == ErrorCode.FILE_TYPE_UNSUPPORTED

    many_files = []
    for i in range(5):
        f = tmp_path / f"m_{i}.py"
        f.write_text("x = 1\n", encoding="utf-8")
        many_files.append(f)

    with pytest.raises(CodeQualityMcpError) as exc_many:
        validate_target_files(
            many_files,
            project_root=tmp_path,
            allowed_extensions={".py"},
            max_files=3,
        )
    assert exc_many.value.code == ErrorCode.TOO_MANY_FILES


async def test_git_collects_untracked_and_respects_gitignore(tmp_path: Path) -> None:
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "tester"], check=True)

    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    tracked = tmp_path / "tracked.py"
    tracked.write_text("a = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", ".gitignore", "tracked.py"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True
    )

    # 新建尚未 git add 的 untracked 文件与被忽略文件
    untracked = tmp_path / "newly_created.py"
    untracked.write_text("b = 2\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("c = 3\n", encoding="utf-8")
    oversized = tmp_path / "huge.py"
    oversized.write_text("x" * 2048, encoding="utf-8")

    files = await collect_project_files(
        tmp_path,
        allowed_extensions={".py"},
        max_file_size_bytes=4096,
    )
    names = {p.name for p in files}
    assert "tracked.py" in names
    assert "newly_created.py" in names
    assert "ignored.py" not in names

    # 验证单文件大小上限跳过
    small_only = await collect_project_files(
        tmp_path,
        allowed_extensions={".py"},
        max_file_size_bytes=4096,
    )
    assert oversized.resolve() in small_only
    oversized.write_text("x" * 8192, encoding="utf-8")
    filtered_small = await collect_project_files(
        tmp_path,
        allowed_extensions={".py"},
        max_file_size_bytes=4096,
    )
    assert oversized.resolve() not in filtered_small

    # 验证 Git 变更采集（0 改动与含 untracked 改动）
    changes = await collect_git_changes(tmp_path, allowed_extensions={".py"})
    changed_names = {p.name for p in changes.changed_paths}
    assert "newly_created.py" in changed_names
    assert "ignored.py" not in changed_names
