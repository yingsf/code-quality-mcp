"""三层语言能力契约、信任授权即时生效、CLI 退出码与合法 Java 包名过滤单测"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from tests.conftest import create_fake_plugin_jar, create_fake_sloop_jar

from code_quality_mcp.backends.docstring_spec.backend import DocstringSpecBackend
from code_quality_mcp.backends.javadoc_spec.backend import JavadocSpecBackend
from code_quality_mcp.backends.sonar_sloop.backend import SonarSloopBackend
from code_quality_mcp.backends.sonar_sloop.process import (
    SloopAnalysisOutcome,
    SloopBatchLogSummary,
    SloopProcessManager,
)
from code_quality_mcp.cli import _render_cli_analyze_output
from code_quality_mcp.config import (
    AppConfig,
    RuntimeSettings,
    load_java_trust_policy,
    load_project_config,
    mutate_trusted_projects,
    resolve_app_paths,
)
from code_quality_mcp.core.git_changes import collect_project_files
from code_quality_mcp.core.java_project import (
    JavaBytecodeFreshness,
    JavaModuleContext,
    JavaProjectContext,
    resolve_project_trust,
)
from code_quality_mcp.core.workspace import infer_project_root_from_files
from code_quality_mcp.quality.models import SourceFinding, UnifiedRange
from code_quality_mcp.quality.orchestrator import QualityOrchestrator
from code_quality_mcp.tools.quality_tools import (
    build_status_payload,
    execute_analyze_files,
    execute_analyze_git_changes,
    execute_analyze_project,
    execute_prepare_arch_review,
)
from code_quality_mcp.tools.runtime_singleton import RuntimeContainer

# 真实 JVM 可加载的最小合法 Java 17 ClassFile（等价于 `public interface Stub {}`，56 字节）
_VALID_CLASS_BYTES = bytes.fromhex(
    "cafebabe0000003d0005"
    "07000201000453747562"
    "0700040100106a6176612f6c616e672f4f626a656374"
    "0601000100030000000000000000"
)


def _setup_fake_runtime(
    rt_dir: Path,
    *,
    include_java: bool,
) -> None:
    create_fake_sloop_jar(rt_dir / "sloop" / "lib", version="12.4.0.88193")
    create_fake_plugin_jar(
        rt_dir / "plugins" / "sonar-python-plugin-5.32.0.jar",
        plugin_key="python",
        version="5.32.0",
    )
    if include_java:
        create_fake_plugin_jar(
            rt_dir / "plugins" / "sonar-java-plugin-9.0.0.jar",
            plugin_key="java",
            version="9.0.0",
        )
    create_fake_plugin_jar(
        rt_dir / "plugins" / "sonar-text-plugin-2.55.0.jar",
        plugin_key="text",
        version="2.55.0",
    )
    exe_name = "java.exe" if sys.platform == "win32" else "java"
    fake_java = rt_dir / "sloop" / "jre" / "bin" / exe_name
    fake_java.parent.mkdir(parents=True, exist_ok=True)
    fake_java.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_java.chmod(0o755)


def _make_container(
    tmp_path: Path,
    *,
    include_java: bool,
    enabled_languages: tuple[str, ...] | None = None,
) -> RuntimeContainer:
    rt_dir = tmp_path / f"rt_{'3p' if include_java else '2p'}"
    _setup_fake_runtime(rt_dir, include_java=include_java)
    paths = resolve_app_paths(
        runtime_dir_override=rt_dir,
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(
        paths=paths,
        runtime=RuntimeSettings(enabled_languages=enabled_languages),
    )
    mgr = SloopProcessManager(cfg)
    sonar_b = SonarSloopBackend(mgr, cfg)
    doc_b = DocstringSpecBackend(cfg.rules)
    jdoc_b = JavadocSpecBackend(cfg.rules)
    orch = QualityOrchestrator([sonar_b, doc_b, jdoc_b])
    return RuntimeContainer(
        config=cfg,
        sloop_manager=mgr,
        sonar_backend=sonar_b,
        docstring_backend=doc_b,
        javadoc_backend=jdoc_b,
        orchestrator=orch,
    )


def test_trust_hot_reload_add_remove_and_project_toml_cannot_escalate(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    proj_a = tmp_path / "demo_mvn_a"
    proj_b = tmp_path / "demo_mvn_b"
    proj_a.mkdir()
    proj_b.mkdir()

    # 目标仓库 .code-quality.toml 即使试图声明信任或提权字段也绝对不能生效
    (proj_a / ".code-quality.toml").write_text(
        '[java]\nsource_version = "21"\ntrusted = true\nallow_wrapper = true\n',
        encoding="utf-8",
    )
    proj_cfg = load_project_config(proj_a)
    assert proj_cfg.java.source_version == "21"
    assert not hasattr(proj_cfg.java, "trusted")
    assert not hasattr(proj_cfg.java, "allow_wrapper")

    # 初始未信任
    p0 = load_java_trust_policy(cfg_file)
    assert p0.trusted_projects == ()
    assert resolve_project_trust(proj_a, p0) == (False, False, False)

    # trust add A --allow-wrapper --allow-online 仅绑定项目 A，全局开关保持关闭
    p1 = mutate_trusted_projects(
        cfg_file,
        add_path=proj_a,
        allow_wrapper=True,
        allow_online_classpath_export=True,
    )
    assert proj_a.resolve() in p1.trusted_projects
    assert p1.allow_wrapper is False
    assert p1.allow_online_classpath_export is False
    assert resolve_project_trust(proj_a, load_java_trust_policy(cfg_file)) == (True, True, True)

    # 移除 A 后再普通 trust add B，B 绝不能继承 A 的 Wrapper/联网权限
    p2 = mutate_trusted_projects(cfg_file, remove_path=proj_a)
    assert resolve_project_trust(proj_a, p2) == (False, False, False)
    p3 = mutate_trusted_projects(cfg_file, add_path=proj_b)
    assert resolve_project_trust(proj_b, p3) == (True, False, False)

    # 配置中非法字符串 "false" 必须严格解析为 False（禁止 bool("false") == True）
    cfg_file.write_text(
        json.dumps(
            {
                "java": {
                    "trustedProjects": [str(proj_b.resolve())],
                    "trustedProjectRules": {
                        str(proj_b.resolve()): {
                            "allowWrapper": "false",
                            "allowOnlineClasspathExport": "false",
                        }
                    },
                    "allowWrapper": "false",
                    "allowOnlineClasspathExport": "false",
                }
            }
        ),
        encoding="utf-8",
    )
    strict_policy = load_java_trust_policy(cfg_file)
    assert strict_policy.allow_wrapper is False
    assert strict_policy.allow_online_classpath_export is False
    assert resolve_project_trust(proj_b, strict_policy) == (True, False, False)

    # 端到端核验 CLI trust add/remove/list 不向后续项目扩散权限
    from code_quality_mcp.cli import _build_parser, _handle_trust_command

    iso_paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "cli_rt",
        config_dir_override=tmp_path / "cli_cfg",
        cache_dir_override=tmp_path / "cli_cache",
    )
    parser = _build_parser()
    with patch("code_quality_mcp.cli.resolve_app_paths", return_value=iso_paths):
        assert (
            _handle_trust_command(
                parser.parse_args(
                    ["trust", "add", str(proj_a), "--allow-wrapper", "--allow-online"]
                )
            )
            == 0
        )
        assert _handle_trust_command(parser.parse_args(["trust", "remove", str(proj_a)])) == 0
        assert _handle_trust_command(parser.parse_args(["trust", "add", str(proj_b)])) == 0
    cli_policy = load_java_trust_policy(iso_paths.config_file)
    assert cli_policy.allow_wrapper is False
    assert cli_policy.allow_online_classpath_export is False
    assert resolve_project_trust(proj_b, cli_policy) == (True, False, False)


async def test_capability_missing_across_all_entries_for_2plugin_and_disabled_java(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "java_repo"
    proj.mkdir()
    subprocess.run(["git", "init", str(proj)], check=True, capture_output=True)
    java_file = proj / "src" / "main" / "java" / "com" / "acme" / "App.java"
    java_file.parent.mkdir(parents=True)
    java_file.write_text(
        "package com.acme;\n/** 缺少句号 */\npublic class App {}\n",
        encoding="utf-8",
    )

    with patch("code_quality_mcp.runtime.assets.probe_java_version", return_value=(21, "21.0.2")):
        # 场景 A: 老版本双插件（缺少 sonar-java-plugin）
        rt_2p = _make_container(tmp_path, include_java=False)
        status_2p = build_status_payload(rt_2p)
        assert status_2p["runtime"]["enabledLanguages"] == ["PYTHON", "SECRETS"]
        assert status_2p["runtime"]["installedLanguages"] == ["PYTHON", "SECRETS"]
        assert status_2p["runtime"]["effectiveEnabledLanguages"] == ["PYTHON", "SECRETS"]
        assert status_2p["runtime"]["disabledInstalledLanguages"] == []

        res_files = await execute_analyze_files(
            [str(java_file)], project_root=str(proj), backend_mode="sonar", container=rt_2p
        )
        assert res_files["status"] == "capability_missing"
        assert res_files["backends"][0]["skippedFileCount"] == 1
        assert res_files["backends"][0]["metadata"]["missingCapabilities"][0]["reason"] == (
            "plugin_not_installed"
        )

        # auto 模式下 javadoc 正常执行、sonar 显式上报 capability_missing -> 整体 partial_success
        res_auto = await execute_analyze_files(
            [str(java_file)], project_root=str(proj), backend_mode="auto", container=rt_2p
        )
        assert res_auto["status"] == "partial_success"
        by_b = {b["backend"]: b for b in res_auto["backends"]}
        assert by_b["sonar"]["status"] == "capability_missing"
        assert by_b["javadoc"]["status"] == "ok"

        res_proj = await execute_analyze_project(str(proj), backend_mode="sonar", container=rt_2p)
        assert res_proj["status"] == "capability_missing"

        res_git = await execute_analyze_git_changes(
            str(proj), backend_mode="sonar", container=rt_2p
        )
        assert res_git["status"] == "capability_missing"
        assert res_git["gitChanges"]["truncated"] is False

        res_arch = await execute_prepare_arch_review(
            str(proj), mode="review", file_paths=[str(java_file)], container=rt_2p
        )
        assert res_arch["status"] == "ok"
        assert res_arch["sonarArchitectureCheck"]["status"] == "capability_missing"

        # 场景 B: 已安装三插件，但配置禁用了 JAVA
        rt_disabled = _make_container(
            tmp_path, include_java=True, enabled_languages=("PYTHON", "SECRETS")
        )
        status_dis = build_status_payload(rt_disabled)
        assert status_dis["runtime"]["installedLanguages"] == ["JAVA", "PYTHON", "SECRETS"]
        assert status_dis["runtime"]["effectiveEnabledLanguages"] == ["PYTHON", "SECRETS"]
        assert status_dis["runtime"]["enabledLanguages"] == ["PYTHON", "SECRETS"]
        assert status_dis["runtime"]["disabledInstalledLanguages"] == ["JAVA"]

        res_dis = await execute_analyze_files(
            [str(java_file)], project_root=str(proj), backend_mode="sonar", container=rt_disabled
        )
        assert res_dis["status"] == "capability_missing"
        assert res_dis["backends"][0]["metadata"]["missingCapabilities"][0]["reason"] == (
            "language_disabled_by_config"
        )


async def test_mixed_language_request_preserves_python_when_java_disabled(tmp_path: Path) -> None:
    proj = tmp_path / "mixed_repo"
    proj.mkdir()
    py_file = proj / "main.py"
    py_file.write_text("x = 1\n", encoding="utf-8")
    java_file = proj / "App.java"
    java_file.write_text("public class App {}\n", encoding="utf-8")

    with patch("code_quality_mcp.runtime.assets.probe_java_version", return_value=(21, "21.0.2")):
        rt = _make_container(tmp_path, include_java=True, enabled_languages=("PYTHON", "SECRETS"))

        async def _fake_detailed(
            files: list[Path], *_args: Any, **_kwargs: Any
        ) -> SloopAnalysisOutcome:
            assert [p.name for p in files] == ["main.py"]
            return SloopAnalysisOutcome(
                findings=[
                    SourceFinding(
                        source="sonar",
                        rule_id="python:S1481",
                        severity="MINOR",
                        message="Unused variable",
                        file_path=str(py_file),
                        range=UnifiedRange(start_line=1, start_column=1),
                    )
                ],
                failed_files=[],
                batch_errors=[],
                log_summary=SloopBatchLogSummary(),
                java_context=None,
                java_rules_loaded=0,
            )

        with patch.object(rt.sloop_manager, "analyze_files_detailed", side_effect=_fake_detailed):
            res = await execute_analyze_files(
                [str(py_file), str(java_file)],
                project_root=str(proj),
                backend_mode="sonar",
                container=rt,
            )

    assert res["status"] == "partial_success"
    assert res["backends"][0]["analyzedFileCount"] == 1
    assert res["backends"][0]["skippedFileCount"] == 1
    assert res["backends"][0]["metadata"]["missingCapabilities"][0]["language"] == "JAVA"
    assert len(res["findings"]) == 1


def test_cli_returns_nonzero_on_capability_missing_for_json_and_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {
        "status": "capability_missing",
        "backends": [
            {
                "backend": "sonar",
                "status": "capability_missing",
                "metadata": {
                    "missingCapabilities": [
                        {
                            "language": "JAVA",
                            "reason": "plugin_not_installed",
                            "skippedFileCount": 2,
                            "hint": "请执行 code-quality-mcp runtime install",
                        }
                    ]
                },
            }
        ],
    }
    rc_json = _render_cli_analyze_output(payload, "json")
    out_json = capsys.readouterr()
    assert rc_json == 1
    assert json.loads(out_json.out)["status"] == "capability_missing"

    rc_text = _render_cli_analyze_output(payload, "text")
    out_text = capsys.readouterr()
    assert rc_text == 1
    assert "CAPABILITY_MISSING" in out_text.err
    assert "runtime install" in out_text.err


async def test_legal_java_package_names_not_excluded_while_build_outputs_are(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "pkg_repo"
    proj.mkdir()
    legal_paths = [
        proj / "src" / "main" / "java" / "org" / "example" / "runtime" / "Foo.java",
        proj / "src" / "main" / "java" / "org" / "example" / "env" / "Bar.java",
        proj / "src" / "main" / "java" / "org" / "example" / "build" / "Baz.java",
        proj / "src" / "main" / "java" / "org" / "example" / "target" / "Qux.java",
        proj / "src" / "main" / "java" / "org" / "example" / "out" / "Quux.java",
    ]
    for path in legal_paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("public class Sample {}\n", encoding="utf-8")

    # 顶层构建输出目录与缓存目录必须被排除
    ignored_paths = [
        proj / "target" / "generated-sources" / "Gen.java",
        proj / "build" / "generated" / "Gen.java",
        proj / "runtime" / "Leak.java",
    ]
    for path in ignored_paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("public class Ignored {}\n", encoding="utf-8")

    collected = await collect_project_files(proj, allowed_extensions={".java"})
    rel_set = {p.relative_to(proj).as_posix() for p in collected}
    for path in legal_paths:
        assert path.relative_to(proj).as_posix() in rel_set
    for path in ignored_paths:
        assert path.relative_to(proj).as_posix() not in rel_set


def test_multimodule_maven_and_nongit_root_inference_avoids_multiple_roots(
    tmp_path: Path,
) -> None:
    # 非 Git 多模块 Maven 聚合根（含 <modules>）
    agg_root = tmp_path / "multi_mvn"
    (agg_root / "lib" / "src" / "main" / "java" / "com" / "acme").mkdir(parents=True)
    (agg_root / "app" / "src" / "main" / "java" / "com" / "acme").mkdir(parents=True)
    (agg_root / "pom.xml").write_text(
        "<project><packaging>pom</packaging><modules><module>lib</module>"
        "<module>app</module></modules></project>",
        encoding="utf-8",
    )
    (agg_root / "lib" / "pom.xml").write_text(
        "<project><artifactId>lib</artifactId></project>", encoding="utf-8"
    )
    (agg_root / "app" / "pom.xml").write_text(
        "<project><artifactId>app</artifactId></project>", encoding="utf-8"
    )
    lib_java = agg_root / "lib" / "src" / "main" / "java" / "com" / "acme" / "Lib.java"
    app_java = agg_root / "app" / "src" / "main" / "java" / "com" / "acme" / "App.java"
    lib_java.write_text("public class Lib {}\n", encoding="utf-8")
    app_java.write_text("public class App {}\n", encoding="utf-8")

    # 同时传入两个兄弟模块文件，应自动识别共同聚合根而非 MULTIPLE_PROJECT_ROOTS
    inferred = infer_project_root_from_files([lib_java, app_java])
    assert inferred == agg_root.resolve()


def test_sonar_backend_caches_runtime_assets_within_requests(tmp_path: Path) -> None:
    with (
        patch("code_quality_mcp.runtime.assets.probe_java_version", return_value=(21, "21.0.2")),
        patch(
            "code_quality_mcp.backends.sonar_sloop.backend.resolve_runtime_assets",
            wraps=__import__(
                "code_quality_mcp.runtime.assets", fromlist=["resolve_runtime_assets"]
            ).resolve_runtime_assets,
        ) as spy_resolve,
    ):
        rt = _make_container(tmp_path, include_java=True)
        for _ in range(100):
            exts = rt.sonar_backend.supported_extensions()
            assert ".java" in exts
            assert ".py" in exts
        assert spy_resolve.call_count == 1


async def test_mixed_language_summary_counts_union_across_backends(tmp_path: Path) -> None:
    proj = tmp_path / "union_repo"
    proj.mkdir()
    py_file = proj / "main.py"
    py_file.write_text('"""模块说明"""\n\nx = 1\n', encoding="utf-8")
    java_file = proj / "App.java"
    java_file.write_text("/** 类说明。 */\npublic class App {}\n", encoding="utf-8")

    with patch("code_quality_mcp.runtime.assets.probe_java_version", return_value=(21, "21.0.2")):
        rt = _make_container(tmp_path, include_java=True, enabled_languages=("PYTHON", "SECRETS"))

        # 1. docstring,javadoc 各自覆盖 1 个不同文件 -> 并集应为 2，绝非 max(1, 1) == 1
        res_doc_pair = await execute_analyze_files(
            [str(py_file), str(java_file)],
            project_root=str(proj),
            backend_mode="docstring,javadoc",
            container=rt,
        )
        assert res_doc_pair["status"] == "ok"
        assert res_doc_pair["summary"]["totalFilesAnalyzed"] == 2
        assert res_doc_pair["summary"]["selectedFileCount"] == 2
        assert res_doc_pair["summary"]["skippedFileCount"] == 0

        # 2. Java 禁用时 auto 模式：sonar 覆盖 py，docstring 覆盖 py，javadoc 覆盖 java -> 并集为 2
        async def _fake_py_only(*_args: Any, **_kwargs: Any) -> SloopAnalysisOutcome:
            return SloopAnalysisOutcome(
                findings=[],
                failed_files=[],
                batch_errors=[],
                log_summary=SloopBatchLogSummary(),
                java_context=None,
                java_rules_loaded=0,
            )

        with patch.object(rt.sloop_manager, "analyze_files_detailed", side_effect=_fake_py_only):
            res_auto = await execute_analyze_files(
                [str(py_file), str(java_file)],
                project_root=str(proj),
                backend_mode="auto",
                container=rt,
            )
            assert res_auto["status"] == "partial_success"
            assert res_auto["summary"]["totalFilesAnalyzed"] == 2
            assert res_auto["summary"]["selectedFileCount"] == 2
            assert res_auto["summary"]["skippedFileCount"] == 0

            # 3. 仅 sonar 后端且 Java 禁用 -> 实际分析 1、跳过 1、选择 2
            res_sonar = await execute_analyze_files(
                [str(py_file), str(java_file)],
                project_root=str(proj),
                backend_mode="sonar",
                container=rt,
            )
            assert res_sonar["status"] == "partial_success"
            assert res_sonar["summary"]["totalFilesAnalyzed"] == 1
            assert res_sonar["summary"]["selectedFileCount"] == 2
            assert res_sonar["summary"]["skippedFileCount"] == 1


async def test_git_changes_truncation_forbids_full_semantic_verified(tmp_path: Path) -> None:
    proj = tmp_path / "trunc_git_java"
    src_dir = proj / "src" / "main" / "java" / "com" / "acme"
    cls_dir = proj / "target" / "classes" / "com" / "acme"
    src_dir.mkdir(parents=True)
    cls_dir.mkdir(parents=True)
    subprocess.run(["git", "init", str(proj)], check=True, capture_output=True)

    all_java: list[Path] = []
    for idx in range(1, 202):
        jf = src_dir / f"Item{idx:03d}.java"
        jf.write_text(f"package com.acme;\npublic class Item{idx:03d} {{}}\n", encoding="utf-8")
        (cls_dir / f"Item{idx:03d}.class").write_bytes(_VALID_CLASS_BYTES)
        all_java.append(jf.resolve())

    with patch("code_quality_mcp.runtime.assets.probe_java_version", return_value=(21, "21.0.2")):
        rt = _make_container(tmp_path, include_java=True)

        async def _fake_clean_sloop(
            files: list[Path], *_args: Any, **_kwargs: Any
        ) -> SloopAnalysisOutcome:
            mod = JavaModuleContext(
                module_rel_path=".",
                module_dir=proj.resolve(),
                pom_path=proj.resolve() / "pom.xml",
                packaging="jar",
                java_source="21",
                main_binaries=((proj / "target" / "classes").resolve(),),
                dependencies_status="resolved_empty",
            )
            jctx = JavaProjectContext(
                build_tool="maven",
                build_root=proj.resolve(),
                is_trusted=True,
                jdk_home=Path("/fake/jdk21"),
                jdk_major=21,
                jdk_source="bundled_jre",
                jdk_version_mismatch=False,
                maven_settings_source=None,
                modules={".": mod},
                file_to_module={p.resolve(): "." for p in files},
                freshness=JavaBytecodeFreshness(checked_count=len(files)),
            )
            return SloopAnalysisOutcome(
                findings=[],
                failed_files=[],
                batch_errors=[],
                log_summary=SloopBatchLogSummary(log_window_complete=True),
                java_context=jctx,
                java_rules_loaded=776,
            )

        with patch.object(
            rt.sloop_manager, "analyze_files_detailed", side_effect=_fake_clean_sloop
        ):
            res = await execute_analyze_git_changes(str(proj), backend_mode="sonar", container=rt)

    assert res["gitChanges"]["matchedSupportedFiles"] == 201
    assert res["gitChanges"]["analyzedFiles"] == 200
    assert res["gitChanges"]["truncated"] is True
    assert res["gitChanges"]["omittedFileCount"] == 1
    jctx_out = res["backends"][0]["metadata"]["javaContext"]
    assert jctx_out["scopeTruncated"] is True
    assert jctx_out["omittedFileCount"] == 1
    assert jctx_out["semanticVerification"] == "unverified"
    assert jctx_out["analysisMode"] == "partial_binaries_only"


def test_nested_trust_remove_never_escalates_wrapper_or_online_from_parent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 父目录授权 Wrapper+联网，内层普通 trust add 再 trust remove，绝不能隐式恢复 Wrapper+联网
    from code_quality_mcp.cli import _build_parser, _handle_trust_command

    parent = tmp_path / "workspace"
    child = parent / "nested_app"
    child.mkdir(parents=True)
    iso_paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "h2_rt",
        config_dir_override=tmp_path / "h2_cfg",
        cache_dir_override=tmp_path / "h2_cache",
    )
    parser = _build_parser()
    with patch("code_quality_mcp.cli.resolve_app_paths", return_value=iso_paths):
        assert (
            _handle_trust_command(
                parser.parse_args(
                    ["trust", "add", str(parent), "--allow-wrapper", "--allow-online"]
                )
            )
            == 0
        )
        capsys.readouterr()
        p_after_parent = load_java_trust_policy(iso_paths.config_file)
        assert resolve_project_trust(parent, p_after_parent) == (True, True, True)
        assert resolve_project_trust(child, p_after_parent) == (True, False, False)

        assert _handle_trust_command(parser.parse_args(["trust", "add", str(child)])) == 0
        capsys.readouterr()
        assert resolve_project_trust(child, load_java_trust_policy(iso_paths.config_file)) == (
            True,
            False,
            False,
        )

        assert _handle_trust_command(parser.parse_args(["trust", "remove", str(child)])) == 0
        rm_out = json.loads(capsys.readouterr().out)
        assert resolve_project_trust(child, load_java_trust_policy(iso_paths.config_file)) == (
            True,
            False,
            False,
        )
        eff = rm_out["effectiveTrustAfterRemove"]
        assert eff["trusted"] is True
        assert eff["allowWrapper"] is False
        assert eff["allowOnlineClasspathExport"] is False
        assert eff["coveredByAncestor"] == str(parent.resolve())
        assert eff["note"] is not None


async def test_git_changes_and_failed_file_coverage_counts_stay_consistent(
    tmp_path: Path,
) -> None:
    # 禁用 Java 时 gitChanges.analyzedFiles 必须与 summary.totalFilesAnalyzed 严格一致；
    # 无法 UTF-8 解码的失败文件不得计入 analyzedFileCount/totalFilesAnalyzed
    proj = tmp_path / "m2_git_counts"
    proj.mkdir()
    subprocess.run(["git", "init", str(proj)], check=True, capture_output=True)
    j_file = proj / "App.java"
    j_file.write_text("public class App {}\n", encoding="utf-8")

    with patch("code_quality_mcp.runtime.assets.probe_java_version", return_value=(21, "21.0.2")):
        rt = _make_container(tmp_path, include_java=True, enabled_languages=("PYTHON", "SECRETS"))

        # 1. 仅 1 个 Java 文件且 Java 禁用 -> analyzedFiles=0, selectedFiles=1, skippedFiles=1
        res_j_only = await execute_analyze_git_changes(
            str(proj), backend_mode="sonar", container=rt
        )
        assert res_j_only["summary"]["totalFilesAnalyzed"] == 0
        assert res_j_only["summary"]["skippedFileCount"] == 1
        assert res_j_only["gitChanges"]["selectedFiles"] == 1
        assert res_j_only["gitChanges"]["analyzedFiles"] == 0
        assert res_j_only["gitChanges"]["skippedFiles"] == 1

        # 2. 1 Python + 1 Java 且 Java 禁用 -> analyzedFiles=1, selectedFiles=2, skippedFiles=1
        py_file = proj / "main.py"
        py_file.write_text("x = 1\n", encoding="utf-8")

        async def _fake_py(*_args: Any, **_kwargs: Any) -> SloopAnalysisOutcome:
            return SloopAnalysisOutcome(
                findings=[],
                failed_files=[],
                batch_errors=[],
                log_summary=SloopBatchLogSummary(),
                java_context=None,
                java_rules_loaded=0,
            )

        with patch.object(rt.sloop_manager, "analyze_files_detailed", side_effect=_fake_py):
            res_mixed = await execute_analyze_git_changes(
                str(proj), backend_mode="sonar", container=rt
            )
        assert res_mixed["summary"]["totalFilesAnalyzed"] == 1
        assert res_mixed["summary"]["skippedFileCount"] == 1
        assert res_mixed["gitChanges"]["selectedFiles"] == 2
        assert res_mixed["gitChanges"]["analyzedFiles"] == 1
        assert res_mixed["gitChanges"]["skippedFiles"] == 1

        # 3. 无法 UTF-8 解码的 Java 文件仅跑 Javadoc -> failedFileCount=1, totalFilesAnalyzed=0
        bad_utf8 = proj / "BadEncoding.java"
        bad_utf8.write_bytes(b"\xff\xfe\x80\x81")
        res_bad = await execute_analyze_files(
            [str(bad_utf8)],
            project_root=str(proj),
            backend_mode="javadoc",
            container=rt,
        )
        assert res_bad["backends"][0]["analyzedFileCount"] == 0
        assert len(res_bad["backends"][0]["failedFiles"]) == 1
        assert res_bad["summary"]["selectedFileCount"] == 1
        assert res_bad["summary"]["totalFilesAnalyzed"] == 0
        assert res_bad["summary"]["failedFileCount"] == 1
        assert res_bad["summary"]["skippedFileCount"] == 0


def test_trust_remove_note_reflects_active_global_wrapper_and_online_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from code_quality_mcp.cli import _build_parser, _handle_trust_command

    parent = tmp_path / "global_ws"
    child = parent / "sub_svc"
    child.mkdir(parents=True)
    iso_paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    iso_paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    iso_paths.config_file.write_text(
        json.dumps(
            {
                "java": {
                    "trustedProjects": [str(parent.resolve()), str(child.resolve())],
                    "allowWrapper": True,
                    "allowOnlineClasspathExport": True,
                }
            }
        ),
        encoding="utf-8",
    )

    parser = _build_parser()
    with patch("code_quality_mcp.cli.resolve_app_paths", return_value=iso_paths):
        assert _handle_trust_command(parser.parse_args(["trust", "remove", str(child)])) == 0
        rm_out = json.loads(capsys.readouterr().out)

    eff = rm_out["effectiveTrustAfterRemove"]
    assert eff["trusted"] is True
    assert eff["allowWrapper"] is True
    assert eff["allowOnlineClasspathExport"] is True
    assert eff["note"] is not None
    assert "allowWrapper=true" in eff["note"]
    assert "allowOnlineClasspathExport=true" in eff["note"]
    assert "不包含 Wrapper/联网权限" not in eff["note"]


def test_doctor_noqa_scan_skips_home_dir_and_prunes_excluded_dirs(tmp_path: Path) -> None:
    from code_quality_mcp.doctor import scan_confusing_sonar_noqa

    fake_home = tmp_path / "fake_home"
    (fake_home / "sub").mkdir(parents=True)
    (fake_home / "sub" / "bad.py").write_text("x = 1  # noqa: S1481\n", encoding="utf-8")

    # 在用户家目录下执行 doctor 时必须直接跳过递归扫描，防止全盘遍历卡死
    with patch("code_quality_mcp.doctor.Path.home", return_value=fake_home):
        assert scan_confusing_sonar_noqa(fake_home) == []

    # 普通项目目录下按需剪枝隐藏/依赖目录，并准确命中业务源码中的混淆写法
    proj = tmp_path / "normal_proj"
    (proj / ".hidden").mkdir(parents=True)
    (proj / "AppData").mkdir(parents=True)
    (proj / "src").mkdir(parents=True)
    (proj / ".hidden" / "skip1.py").write_text("x = 1  # noqa: S1481\n", encoding="utf-8")
    (proj / "AppData" / "skip2.py").write_text("x = 1  # noqa: S1481\n", encoding="utf-8")
    hit_file = proj / "src" / "app.py"
    hit_file.write_text("x = 1  # noqa: S1481\n", encoding="utf-8")

    hits = scan_confusing_sonar_noqa(proj)
    assert hits == [f"{hit_file}:1"]
