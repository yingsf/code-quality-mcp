"""本机真实 SLOOP + sonar-python + sonar-text + MCP stdio 端到端集成测试"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from code_quality_mcp.backends.docstring_spec.backend import DocstringSpecBackend
from code_quality_mcp.backends.sonar_sloop.backend import SonarSloopBackend
from code_quality_mcp.backends.sonar_sloop.process import SloopProcessManager
from code_quality_mcp.config import AnalysisSettings, AppConfig, load_app_config, resolve_app_paths
from code_quality_mcp.errors import CodeQualityMcpError
from code_quality_mcp.quality.orchestrator import QualityOrchestrator
from code_quality_mcp.runtime.assets import resolve_runtime_assets
from code_quality_mcp.tools.quality_tools import (
    execute_analyze_files,
    execute_explain_rule,
    execute_prepare_arch_review,
)
from code_quality_mcp.tools.runtime_singleton import RuntimeContainer


def _runtime_ready() -> bool:
    cfg = load_app_config()
    try:
        resolve_runtime_assets(cfg.effective_runtime_dir, explicit_java=cfg.effective_java_bin)
        return True
    except CodeQualityMcpError:
        return False


pytestmark = pytest.mark.integration


@pytest.mark.skipif(not _runtime_ready(), reason="本机尚未安装独立 SLOOP runtime")
async def test_real_sloop_dual_backends_nosonar_cross_file_and_home_cleanliness(
    tmp_path: Path,
) -> None:
    default_cfg = load_app_config()
    isolated_paths = resolve_app_paths(
        runtime_dir_override=default_cfg.effective_runtime_dir,
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=isolated_paths, analysis=AnalysisSettings(batch_size=20))
    mgr = SloopProcessManager(cfg)
    sonar_b = SonarSloopBackend(mgr, cfg)
    doc_b = DocstringSpecBackend(cfg.rules)
    orch = QualityOrchestrator([sonar_b, doc_b])
    container = RuntimeContainer(
        config=cfg,
        sloop_manager=mgr,
        sonar_backend=sonar_b,
        docstring_backend=doc_b,
        orchestrator=orch,
    )

    home_sonarlint_existed_before = (Path.home() / ".sonarlint").exists()

    try:
        proj = tmp_path / "demo_repo"
        proj.mkdir()
        subprocess.run(["git", "init", str(proj)], check=True, capture_output=True)

        dep_py = proj / "dep.py"
        dep_py.write_text(
            '"""依赖模块"""\n\n\n'
            'def add_values(a: int) -> int:\n    """单参数函数"""\n    return a\n',
            encoding="utf-8",
        )
        main_py = proj / "main.py"
        main_py.write_text(
            '"""首行误带句号。"""\n\n'
            "from dep import add_values\n\n\n"
            "def calc(x: int) -> int:\n"
            '    """计算入口"""\n'
            "    unused_local = 123\n"
            "    suppressed_unused = 456  # NOSONAR\n"
            "    if x == x:\n"
            "        return add_values(x)\n"
            "    return 0\n",
            encoding="utf-8",
        )

        res1 = await execute_analyze_files(
            [str(main_py)], project_root=str(proj), container=container
        )
        assert res1["status"] == "ok"
        rules_1 = {f["ruleId"] for f in res1["findings"]}
        assert "python:S1764" in rules_1
        assert "python:S1481" in rules_1
        assert "docstring:D001" in rules_1
        # 确认带 # NOSONAR 的第 10 行未被报出 S1481
        s1481_lines = [
            f["range"]["startLine"] for f in res1["findings"] if f["ruleId"] == "python:S1481"
        ]
        assert 9 not in s1481_lines

        # 验证跨文件隐式修改同步：将 dep.py 改为 2 个必填参数，但仅请求分析 main.py
        dep_py.write_text(
            '"""依赖模块"""\n\n\n'
            'def add_values(a: int, b: int) -> int:\n    """双参数函数"""\n    return a + b\n',
            encoding="utf-8",
        )
        os.utime(
            dep_py,
            ns=(dep_py.stat().st_mtime_ns + 50_000_000, dep_py.stat().st_mtime_ns + 50_000_000),
        )

        res2 = await execute_analyze_files(
            [str(main_py)], project_root=str(proj), container=container
        )
        rules_2 = {f["ruleId"] for f in res2["findings"]}
        assert "python:S930" in rules_2

        # 验证 sonar-text 密钥检测生效（运行时动态拼接测试令牌，避免源码出现静态密钥字面量）
        secret_py = proj / "secret_cfg.py"
        fake_gh_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        secret_py.write_text(
            f'"""测试密钥检出"""\n\nGITHUB_TOKEN = "{fake_gh_token}"\n',
            encoding="utf-8",
        )
        res_sec = await execute_analyze_files(
            [str(secret_py)], project_root=str(proj), container=container
        )
        assert any(f["ruleId"].startswith("secrets:") for f in res_sec["findings"])

        # 验证 prepare_arch_review 保留架构级 Sonar 问题且 100% 剔除 docstring:*
        arch_bundle = await execute_prepare_arch_review(
            str(proj), mode="gate", file_paths=[str(main_py)], container=container
        )
        arch_rule_ids = {f["ruleId"] for f in arch_bundle["sonarArchitectureCheck"]["findings"]}
        assert "python:S1764" in arch_rule_ids
        assert not any(rid.startswith("docstring:") for rid in arch_rule_ids)

        # 验证规则离线说明查询
        rule_doc = await execute_explain_rule("python:S3776", container=container)
        assert rule_doc["status"] == "ok"
        assert "Cognitive Complexity" in rule_doc["name"]

        # 验证未在用户主目录污染创建 ~/.sonarlint
        if not home_sonarlint_existed_before:
            assert not (Path.home() / ".sonarlint").exists()
    finally:
        await container.close()


@pytest.mark.skipif(not _runtime_ready(), reason="本机尚未安装独立 SLOOP runtime")
async def test_sloop_exits_automatically_on_stdin_eof(tmp_path: Path) -> None:
    cfg = load_app_config()
    assets = resolve_runtime_assets(cfg.effective_runtime_dir, explicit_java=cfg.effective_java_bin)
    fake_home = tmp_path / "clean_home"
    fake_home.mkdir()
    isolated_tmp = tmp_path / "sloop_tmp"
    isolated_tmp.mkdir()
    child_env = {
        **os.environ,
        "HOME": str(fake_home),
        "SONARLINT_USER_HOME": str(tmp_path / "sloop_uh"),
    }
    proc = await asyncio.create_subprocess_exec(
        str(assets.java_bin),
        "-Xmx256m",
        "-Djava.awt.headless=true",
        f"-Djava.io.tmpdir={isolated_tmp}",
        "-cp",
        f"{assets.sloop_lib_dir}/*",
        "org.sonarsource.sonarlint.core.backend.cli.SonarLintServerCli",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env,
    )
    assert proc.stdin is not None
    proc.stdin.close()
    exit_code = await asyncio.wait_for(proc.wait(), timeout=8.0)
    assert exit_code is not None
    assert not (fake_home / ".sonarlint").exists()


@pytest.mark.skipif(not _runtime_ready(), reason="本机尚未安装独立 SLOOP runtime")
async def test_mcp_stdio_end_to_end_zero_stdout_pollution(tmp_path: Path) -> None:
    sample = tmp_path / "stdio_check.py"
    sample.write_text(
        '"""干净模块"""\n\n\ndef ok_fn(x: int) -> int:\n    """返回输入"""\n    return x\n',
        encoding="utf-8",
    )

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "code_quality_mcp", "serve"],
        env=dict(os.environ),
    )
    async with (
        stdio_client(server_params) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        tools_resp = await session.list_tools()
        tool_names = {t.name for t in tools_resp.tools}
        assert {
            "code_quality_status",
            "code_quality_analyze_files",
            "code_quality_analyze_git_changes",
            "code_quality_analyze_project",
            "code_quality_explain_rule",
            "code_quality_prepare_arch_review",
            "code_quality_clear_cache",
        }.issubset(tool_names)

        status_call = await session.call_tool("code_quality_status", {})
        assert not status_call.is_error

        an_call = await session.call_tool(
            "code_quality_analyze_files",
            {"file_paths": [str(sample)], "project_root": str(tmp_path)},
        )
        assert not an_call.is_error
