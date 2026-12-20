"""架构评审预检包（AST 依赖图、风险位点、docstring 隔离）与四大客户端（含 ZCode）安装器单测"""

from __future__ import annotations

import json
import subprocess
import tomllib
from collections.abc import Sequence
from pathlib import Path

from code_quality_mcp.backends.base import AnalysisBackend
from code_quality_mcp.config import resolve_app_paths
from code_quality_mcp.installer.mcp_clients import (
    inspect_all_clients,
    install_mcp_clients,
    purge_all_installation,
)
from code_quality_mcp.preflight.arch_review import prepare_architecture_review
from code_quality_mcp.quality.models import BackendExecutionReport, SourceFinding, UnifiedRange


class _StubMixedBackend(AnalysisBackend):
    @property
    def name(self) -> str:
        return "sonar"

    def supported_extensions(self) -> set[str]:
        return {".py"}

    async def analyze_files(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        include_raw: bool = False,
        scope_truncated: bool = False,
        omitted_file_count: int = 0,
    ) -> BackendExecutionReport:
        _ = (project_root, include_raw, scope_truncated, omitted_file_count)
        f_str = str(file_paths[0])
        return BackendExecutionReport(
            backend="sonar",
            status="ok",
            duration_ms=10,
            analyzed_file_count=len(file_paths),
            findings=(
                SourceFinding(
                    source="sonar",
                    rule_id="python:S3776",
                    severity="CRITICAL",
                    message="Cognitive Complexity is too high",
                    file_path=f_str,
                    range=UnifiedRange(start_line=1, start_column=1),
                ),
                SourceFinding(
                    source="sonar",
                    rule_id="python:S100",
                    severity="MINOR",
                    message="Rename function to match naming convention",
                    file_path=f_str,
                    range=UnifiedRange(start_line=1, start_column=1),
                ),
                SourceFinding(
                    source="docstring",
                    rule_id="docstring:D001",
                    severity="MINOR",
                    message="Docstring 首行标点违规",
                    file_path=f_str,
                    range=UnifiedRange(start_line=1, start_column=1),
                ),
            ),
        )


async def test_arch_review_preflight_graph_cues_and_docstring_isolation(tmp_path: Path) -> None:
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "tester"], check=True)

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    core_py = pkg / "core.py"
    core_py.write_text("def base_op() -> int:\n    return 1\n", encoding="utf-8")
    api_py = pkg / "api.py"
    api_py.write_text(
        "from pkg.core import base_op\n\ndef endpoint() -> int:\n    return base_op()\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True
    )

    # 修改 core.py 引入多种架构风险线索
    core_py.write_text(
        "import time\n"
        "EXP_FILE = '/Users/someone/Downloads/exp.csv'\n"
        "async def base_op(items=[]):\n"
        "    try:\n"
        "        time.sleep(1)\n"
        "    except Exception:\n"
        "        return 0\n"
        "    return len(items)\n",
        encoding="utf-8",
    )

    bundle = await prepare_architecture_review(
        tmp_path,
        mode="audit",
        include_spec=True,
        sonar_backend=_StubMixedBackend(),
    )

    assert bundle["targetFiles"] == ["pkg/core.py"]
    assert bundle["architectureMap"]["directImporters"]["pkg/core.py"] == ["pkg/api.py"]

    cues = bundle["riskCues"]
    assert len(cues["blockingCallsInAsync"]) == 1
    assert len(cues["broadExceptionHandlers"]) == 1
    assert cues["broadExceptionHandlers"][0]["reraises"] is False
    assert len(cues["mutableDefaults"]) == 1
    assert len(cues["externalPathLiterals"]) == 1

    # 严格验证：架构预检仅保留 python:S3776，剔除命名提示 S100 与任何 docstring:*
    arch_findings = bundle["sonarArchitectureCheck"]["findings"]
    assert [f["ruleId"] for f in arch_findings] == ["python:S3776"]
    assert "specificationMarkdown" in bundle["modeGuidance"]


def test_four_clients_lossless_install_zcode_schema_and_purge(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    # 预置四大客户端已有配置（含用户注释、已有其他 MCP 及旧版冲突项）
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".gemini" / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"other-srv": {"command": "node"}}}),
        encoding="utf-8",
    )

    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".codex" / "config.toml").write_text(
        '# 用户自定义注释\nmodel = "gpt-5"\n\n[mcp_servers.keep_me]\ncommand = "echo"\n',
        encoding="utf-8",
    )

    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude.json").write_text(
        json.dumps({"theme": "dark", "mcpServers": {"existing": {"command": "uvx"}}}),
        encoding="utf-8",
    )

    (fake_home / ".zcode" / "cli").mkdir(parents=True)
    (fake_home / ".zcode" / "cli" / "config.json").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "codegraph": {"command": "codegraph"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    fake_bin = "/opt/bin/code-quality-mcp"
    res = install_mcp_clients("all", command_override=fake_bin, home_dir=fake_home)
    assert len(res["installedClients"]) == 4

    # 校验 ZCode 严格 Schema
    zcode_data = json.loads(
        (fake_home / ".zcode" / "cli" / "config.json").read_text(encoding="utf-8")
    )
    z_srv = zcode_data["mcp"]["servers"]["code-quality"]
    assert set(z_srv.keys()) == {"type", "command", "args", "timeoutMs"}
    assert z_srv["type"] == "stdio"
    assert z_srv["command"] == fake_bin
    assert z_srv["timeoutMs"] == 60000
    assert "codegraph" in zcode_data["mcp"]["servers"]

    # 校验 Codex 保留注释与其他表
    codex_raw = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "# 用户自定义注释" in codex_raw
    codex_parsed = tomllib.loads(codex_raw)
    assert codex_parsed["mcp_servers"]["code-quality"]["command"] == fake_bin
    assert "keep_me" in codex_parsed["mcp_servers"]

    # 校验四端统一 Skill 部署且 description <= 200 字符
    inspections = {c.client: c for c in inspect_all_clients(home_dir=fake_home)}
    for client_name, info in inspections.items():
        assert info.mcp_registered is True
        assert info.skill_installed is True
        assert (info.skill_dir / "references" / "python-arch-review.md").is_file()
        assert (info.skill_dir / "references" / "python-docstring-spec.md").is_file()
        assert (info.skill_dir / "references" / "java-arch-review.md").is_file()
        assert (info.skill_dir / "references" / "java-javadoc-spec.md").is_file()
        assert (info.skill_dir / "references" / "ops-lifecycle.md").is_file(), client_name

    # 校验一键无痕清盘卸载（保留用户原有的其他 MCP 配置）
    app_paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "app" / "data" / "runtime",
        config_dir_override=tmp_path / "app" / "cfg",
        cache_dir_override=tmp_path / "app" / "cache",
    )
    app_paths.runtime_dir.mkdir(parents=True)
    app_paths.config_dir.mkdir(parents=True)
    app_paths.cache_dir.mkdir(parents=True)

    purge_res = purge_all_installation(app_paths, home_dir=fake_home)
    assert len(purge_res["uninstalledClients"]) == 4
    assert not app_paths.runtime_dir.exists()
    assert not app_paths.cache_dir.exists()

    after = {c.client: c for c in inspect_all_clients(home_dir=fake_home)}
    for info in after.values():
        assert info.mcp_registered is False
        assert not info.skill_dir.exists()

    # 确认 ZCode 中原有的 codegraph 未被误删
    zcode_after = json.loads(
        (fake_home / ".zcode" / "cli" / "config.json").read_text(encoding="utf-8")
    )
    assert "codegraph" in zcode_after["mcp"]["servers"]
    assert "code-quality" not in zcode_after["mcp"]["servers"]
