"""本机真实 SLOOP + sonar-python + sonar-text + MCP stdio 端到端集成测试"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from code_quality_mcp.backends.docstring_spec.backend import DocstringSpecBackend
from code_quality_mcp.backends.javadoc_spec.backend import JavadocSpecBackend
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
    jdoc_b = JavadocSpecBackend(cfg.rules)
    orch = QualityOrchestrator([sonar_b, doc_b, jdoc_b])
    container = RuntimeContainer(
        config=cfg,
        sloop_manager=mgr,
        sonar_backend=sonar_b,
        docstring_backend=doc_b,
        javadoc_backend=jdoc_b,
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


def _java_plugin_ready() -> bool:
    cfg = load_app_config()
    try:
        assets = resolve_runtime_assets(
            cfg.effective_runtime_dir, explicit_java=cfg.effective_java_bin
        )
        return any(p.plugin_key == "java" for p in assets.plugins)
    except CodeQualityMcpError:
        return False


@pytest.mark.skipif(
    not _java_plugin_ready(), reason="本机尚未安装含 sonar-java-plugin 的三插件 runtime"
)
async def test_real_sloop_java_analysis_javadoc_and_cancelled_batch_log_isolation(
    tmp_path: Path,
) -> None:
    default_cfg = load_app_config()
    isolated_paths = resolve_app_paths(
        runtime_dir_override=default_cfg.effective_runtime_dir,
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=isolated_paths, analysis=AnalysisSettings(batch_size=50))
    mgr = SloopProcessManager(cfg)
    sonar_b = SonarSloopBackend(mgr, cfg)
    doc_b = DocstringSpecBackend(cfg.rules)
    jdoc_b = JavadocSpecBackend(cfg.rules)
    orch = QualityOrchestrator([sonar_b, doc_b, jdoc_b])
    container = RuntimeContainer(
        config=cfg,
        sloop_manager=mgr,
        sonar_backend=sonar_b,
        docstring_backend=doc_b,
        javadoc_backend=jdoc_b,
        orchestrator=orch,
    )

    try:
        # 1. 验证 Java Sonar + Secrets + Javadoc + explain_rule
        proj = tmp_path / "java_e2e"
        src_dir = proj / "src" / "main" / "java" / "com" / "acme"
        src_dir.mkdir(parents=True)
        (proj / "pom.xml").write_text(
            "<project><modelVersion>4.0.0</modelVersion><groupId>com.acme</groupId>"
            "<artifactId>e2e</artifactId><version>1.0</version></project>",
            encoding="utf-8",
        )
        sample_java = src_dir / "Sample.java"
        sample_java.write_text(
            "package com.acme;\n"
            "/** 缺少句号 */\n"
            "public class Sample {\n"
            "    public int check(int x) {\n"
            "        if (x == x) { return 1; }\n"
            "        return 0;\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        res = await execute_analyze_files(
            [str(sample_java)], project_root=str(proj), container=container
        )
        assert res["status"] == "ok"
        rules = {f["ruleId"] for f in res["findings"]}
        assert "java:S1764" in rules
        assert "javadoc:J001" in rules
        sonar_rep = next(b for b in res["backends"] if b["backend"] == "sonar")
        jctx = sonar_rep["metadata"]["javaContext"]
        assert jctx["analysisMode"] == "degraded_syntax_and_jdk"
        assert jctx["trusted"] is False

        java_doc = await execute_explain_rule("java:S1764", container=container)
        assert java_doc["status"] == "ok"
        jdoc_rule = await execute_explain_rule("javadoc:J001", container=container)
        assert jdoc_rule["status"] == "ok"

        # 2. 真实取消与连续取消串批隔离验证（事件同步，禁止依赖脆弱 sleep）：
        #    A 发出后取消 -> B 在排空 A 期间被再次取消 -> C 分析干净项目，必须 0 串批
        proj_a = tmp_path / "cancel_a"
        a_dir = proj_a / "src" / "main" / "java" / "com" / "acme"
        a_dir.mkdir(parents=True)
        a_files: list[Path] = []
        for idx in range(40):
            jf = a_dir / f"Unresolved{idx}.java"
            jf.write_text(
                f"package com.acme;\n"
                f"import com.nonexistent.MissingType{idx};\n"
                f"public class Unresolved{idx} {{ MissingType{idx} field; }}\n",
                encoding="utf-8",
            )
            a_files.append(jf)

        proj_b = tmp_path / "clean_b"
        b_dir = proj_b / "src" / "main" / "java" / "com" / "acme"
        b_dir.mkdir(parents=True)
        b_file = b_dir / "CleanB.java"
        b_file.write_text(
            "package com.acme;\n"
            "/** 干净类 B。 */\n"
            "public class CleanB { public int ok(int v) { return v + 1; } }\n",
            encoding="utf-8",
        )

        proj_c = tmp_path / "clean_c"
        c_dir = proj_c / "src" / "main" / "java" / "com" / "acme"
        c_dir.mkdir(parents=True)
        c_file = c_dir / "CleanC.java"
        c_file.write_text(
            "package com.acme;\n"
            "/** 干净类 C。 */\n"
            "public class CleanC { public int ok(int v) { return v + 2; } }\n",
            encoding="utf-8",
        )

        # 使用显式发送事件同步 A 的取消点，并在排空进入后连续取消 B（重复 3 轮验证 3/3 零串批）
        orig_drain = mgr._drain_or_recycle_orphaned_unlocked
        for _round in range(3):
            assert mgr._rpc is not None
            orig_send = mgr._rpc.send_request
            a_sent_evt = asyncio.Event()
            b_drain_entered = asyncio.Event()

            async def _watched_send(
                method: str,
                *args: Any,
                _orig: Any = orig_send,
                _sent: asyncio.Event = a_sent_evt,
                **kwargs: Any,
            ) -> Any:
                if method == "analysis/analyzeFilesAndTrack":
                    orig_cb = kwargs.get("on_sent_future")

                    def _cb(fut: asyncio.Future[Any]) -> None:
                        if orig_cb is not None:
                            orig_cb(fut)
                        _sent.set()

                    kwargs["on_sent_future"] = _cb
                return await _orig(method, *args, **kwargs)

            async def _watched_drain(_entered: asyncio.Event = b_drain_entered) -> None:
                if mgr._orphaned_inflight_future is not None:
                    _entered.set()
                await orig_drain()

            mgr._rpc.send_request = _watched_send  # type: ignore[method-assign]
            mgr._drain_or_recycle_orphaned_unlocked = _watched_drain  # type: ignore[method-assign]
            try:
                task_a = asyncio.create_task(mgr.analyze_files_detailed(a_files, proj_a))
                await asyncio.wait_for(a_sent_evt.wait(), timeout=15.0)
                task_a.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task_a

                # B 进入排空后立刻取消，触发连续取消路径
                task_b = asyncio.create_task(mgr.analyze_files_detailed([b_file], proj_b))
                await asyncio.wait_for(b_drain_entered.wait(), timeout=10.0)
                task_b.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task_b
            finally:
                if mgr._rpc is not None:
                    mgr._rpc.send_request = orig_send  # type: ignore[method-assign]
                mgr._drain_or_recycle_orphaned_unlocked = orig_drain  # type: ignore[method-assign]

            outcome_c = await mgr.analyze_files_detailed([c_file], proj_c)
            assert outcome_c.batch_errors == []
            assert outcome_c.log_summary.unresolved_types_warn_count == 0
            assert outcome_c.log_summary.log_window_complete is True
    finally:
        await container.close()
