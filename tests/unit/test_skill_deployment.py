"""回归检查技能目录升级、卸载与切换失败时的文件保护"""

from __future__ import annotations

import os
from functools import partial
from pathlib import Path

import pytest

from code_quality_mcp.errors import CodeQualityMcpError
from code_quality_mcp.installer import mcp_clients as clients


@pytest.mark.parametrize("uninstall", [False, True])
def test_check_entire_batch_before_writing(tmp_path: Path, uninstall: bool) -> None:
    """最后一端存在本机文件时，保留第一端的配置和原技能"""
    for directory in (".codex", ".zcode"):
        (tmp_path / directory).mkdir()
    clients.install_mcp_clients(home_dir=tmp_path, command_override="original")
    first = clients.inspect_client("codex", home_dir=tmp_path)
    previous = first.mcp_config_path.read_bytes()
    last = clients.inspect_client("zcode", home_dir=tmp_path)
    local = last.skill_dir / "references" / "notes.txt"
    local.write_bytes(b"local")
    action = (
        partial(clients.uninstall_mcp_clients, home_dir=tmp_path)
        if uninstall
        else partial(clients.install_mcp_clients, home_dir=tmp_path, command_override="new")
    )
    with pytest.raises(CodeQualityMcpError, match=r"notes[.]txt"):
        action()
    assert local.read_bytes() == b"local"
    assert first.mcp_config_path.read_bytes() == previous
    assert first.skill_dir.is_dir()


def test_protect_symbolic_link(tmp_path: Path) -> None:
    """技能分册中的断链不能被新版本替换"""
    target = tmp_path / "skill"
    clients.deploy_unified_skill(target)
    local = target / "references" / "ops-lifecycle.md"
    local.unlink()
    local.symlink_to(tmp_path / "missing")
    with pytest.raises(CodeQualityMcpError, match=local.name):
        clients.deploy_unified_skill(target)
    assert local.is_symlink()


def test_restore_previous_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """新版本重命名失败时恢复旧目录，移除临时文件"""
    target = tmp_path / "skill"
    clients.deploy_unified_skill(target)
    entry = target / "SKILL.md"
    entry.write_bytes(b"old")
    rename = Path.rename

    def fail_staging(source: Path, destination: Path) -> Path:
        if destination == target and (source / "SKILL.md").read_bytes() != b"old":
            raise OSError("switch failed")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", fail_staging)
    with pytest.raises(OSError, match="switch failed"):
        clients.deploy_unified_skill(target)
    assert entry.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [target]


def test_config_stays_private(tmp_path: Path) -> None:
    """在普通创建权限较宽时，更新后仍只允许文件所有者读写"""
    config = tmp_path / ".codex/config.toml"
    config.parent.mkdir()
    config.write_text("# local settings\n", encoding="utf-8")
    config.chmod(0o600)
    previous = os.umask(0o022)
    try:
        clients.install_mcp_clients("codex", home_dir=tmp_path, command_override="new")
    finally:
        os.umask(previous)
    assert config.read_text(encoding="utf-8").startswith("# local settings")
    if os.name == "posix":
        assert config.stat().st_mode & 0o077 == 0
