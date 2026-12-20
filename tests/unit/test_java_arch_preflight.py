"""Java 架构预检、Tarjan SCC 有界环路、6 类 Spring 风险线索与 200+ 文件无静默截断单测"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from code_quality_mcp.backends.base import AnalysisBackend
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.preflight.arch_review import prepare_architecture_review
from code_quality_mcp.preflight.graph_utils import extract_bounded_cycles
from code_quality_mcp.quality.models import BackendExecutionReport, SourceFinding, UnifiedRange


def test_tarjan_scc_finds_dual_shared_node_cycles_and_handles_71_node_dag_fast() -> None:
    # 1. 两条共享中间节点 M 的简单环路：A->M->B->A 与 A->M->C->A 均必须检出
    dual_adj = {
        "A": {"M"},
        "M": {"B", "C"},
        "B": {"A"},
        "C": {"A"},
    }
    cycles, truncated = extract_bounded_cycles(dual_adj, {"A"})
    assert truncated is False
    cycle_sets = {tuple(c) for c in cycles}
    assert ("A", "M", "B", "A") in cycle_sets
    assert ("A", "M", "C", "A") in cycle_sets

    # 2. 71 节点分层高分支无环图（7 层 x 10 节点全连接 + 起点），必须毫秒级返回且 0 环不截断
    dag_adj: dict[str, set[str]] = {"L0_0": {f"L1_{j}" for j in range(10)}}
    for layer in range(1, 7):
        for i in range(10):
            dag_adj[f"L{layer}_{i}"] = (
                {f"L{layer + 1}_{j}" for j in range(10)} if layer < 6 else set()
            )
    t0 = time.perf_counter()
    dag_cycles, dag_trunc = extract_bounded_cycles(dag_adj, {"L0_0"})
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert dag_cycles == []
    assert dag_trunc is False
    assert elapsed_ms < 200.0

    # 3. 稠密有环图触发步数/结果上限时必须如实标记 cyclesTruncated=True
    dense_adj = {f"N{i}": {f"N{j}" for j in range(10) if j != i} for i in range(10)}
    dense_cycles, dense_trunc = extract_bounded_cycles(
        dense_adj, {"N0"}, max_cycles=5, max_steps=200
    )
    assert len(dense_cycles) == 5
    assert dense_trunc is True


class _CountingJavaSonarBackend(AnalysisBackend):
    def __init__(self) -> None:
        self.received_counts: list[int] = []
        self.last_scope_truncated: bool = False
        self.last_omitted_file_count: int = 0

    @property
    def name(self) -> str:
        return "sonar"

    def supported_extensions(self) -> set[str]:
        return {".java", ".py"}

    async def analyze_files(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        include_raw: bool = False,
        scope_truncated: bool = False,
        omitted_file_count: int = 0,
    ) -> BackendExecutionReport:
        _ = (project_root, include_raw)
        self.last_scope_truncated = scope_truncated
        self.last_omitted_file_count = omitted_file_count
        self.received_counts.append(len(file_paths))
        findings: list[SourceFinding] = []
        for path in file_paths:
            if path.name == "File201.java":
                findings.append(
                    SourceFinding(
                        source="sonar",
                        rule_id="java:S1764",
                        severity="MAJOR",
                        message="Identical expressions on both sides",
                        file_path=str(path),
                        range=UnifiedRange(start_line=2, start_column=1),
                    )
                )
        # 故意混入一条 javadoc:* 验证架构预检 100% 剔除它
        findings.append(
            SourceFinding(
                source="javadoc",
                rule_id="javadoc:J001",
                severity="MINOR",
                message="Javadoc 缺少句号",
                file_path=str(file_paths[0]),
                range=UnifiedRange(start_line=1, start_column=1),
            )
        )
        return BackendExecutionReport(
            backend="sonar",
            status="ok",
            duration_ms=5,
            analyzed_file_count=len(file_paths),
            findings=tuple(findings),
        )


async def test_java_arch_preflight_direct_vs_same_pkg_six_cues_and_broken_syntax(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "spring_app"
    base = proj / "src" / "main" / "java" / "com" / "acme"
    (base / "controller").mkdir(parents=True)
    (base / "service").mkdir(parents=True)
    (base / "repository").mkdir(parents=True)

    # Repository 反向导入 Service 制造包环路与分层告警
    (base / "repository" / "OrderRepo.java").write_text(
        "package com.acme.repository;\n"
        "import com.acme.service.OrderService;\n"
        "public class OrderRepo { OrderService s; }\n",
        encoding="utf-8",
    )
    # 同包候选引用（未显式 import）
    (base / "service" / "OrderHelper.java").write_text(
        "package com.acme.service;\npublic class OrderHelper { OrderService svc; }\n",
        encoding="utf-8",
    )
    # 跨包显式 import + 分层越界（Controller 直连 Repository）
    (base / "controller" / "OrderController.java").write_text(
        "package com.acme.controller;\n"
        "import com.acme.service.OrderService;\n"
        "import com.acme.repository.OrderRepo;\n"
        "@RestController\n"
        "public class OrderController {\n"
        "    @GetMapping\n"
        "    public void list() {}\n"
        "}\n",
        encoding="utf-8",
    )
    # 包含全部 Spring/Java 风险线索的目标 Service
    svc_file = base / "service" / "OrderService.java"
    svc_file.write_text(
        "package com.acme.service;\n"
        "import com.acme.repository.OrderRepo;\n"
        "import java.util.concurrent.CompletableFuture;\n"
        "import java.util.concurrent.Executors;\n"
        "@Service\n"
        "public class OrderService {\n"
        "    private int mutableCounter = 0;\n"
        "    private static final ThreadLocal<String> CTX = new ThreadLocal<>();\n"
        '    private static final String BAD_PATH = "/Users/demo/Downloads/a.csv";\n'
        "    public void entry() {\n"
        "        saveInternal();\n"
        "        Executors.newCachedThreadPool();\n"
        "        CompletableFuture.runAsync(() -> {});\n"
        "        try {\n"
        "            Thread.sleep(10);\n"
        "        } catch (Exception e) {\n"
        "        }\n"
        "    }\n"
        "    @Transactional\n"
        "    private void saveInternal() throws Exception {}\n"
        "}\n",
        encoding="utf-8",
    )
    # 语法损坏文件不应导致预检崩溃
    (base / "service" / "BrokenSyntax.java").write_text(
        "package com.acme.service;\npublic class Broken { void f( {}\n",
        encoding="utf-8",
    )

    bundle = await prepare_architecture_review(
        proj,
        mode="gate",
        language="java",
        include_spec=True,
        sonar_backend=_CountingJavaSonarBackend(),
    )

    assert bundle["detectedLanguages"] == ["java"]
    amap = bundle["architectureMap"]
    svc_rel = "src/main/java/com/acme/service/OrderService.java"
    assert (
        "src/main/java/com/acme/controller/OrderController.java" in amap["directImports"][svc_rel]
    )
    assert (
        "src/main/java/com/acme/service/OrderHelper.java"
        in amap["samePackageCandidateRefs"][svc_rel]
    )
    assert any(
        "com.acme.service" in cyc and "com.acme.repository" in cyc for cyc in amap["packageCycles"]
    )
    assert "src/main/java/com/acme/service/BrokenSyntax.java" in amap["parseErrorFiles"]

    cues = bundle["riskCues"]
    assert (
        len(cues["transactionalProxyCues"]) >= 3
    )  # 非 public + 自调用 + checked throws 缺 rollbackFor
    assert len(cues["singletonMutableFields"]) == 1
    assert len(cues["broadExceptionHandlers"]) == 1
    assert cues["broadExceptionHandlers"][0]["rethrows"] is False
    assert len(cues["concurrencyAndResourceCues"]) >= 3
    assert len(cues["layeringSignals"]) >= 1
    assert len(cues["externalPathLiterals"]) == 1

    # 架构规范为 Java 分册，且剔除了 javadoc:*
    assert bundle["modeGuidance"]["standardMetadata"]["key"] == "java_arch_review"
    assert "Java / Spring Boot 架构代码评审规范" in bundle["modeGuidance"]["specificationMarkdown"]
    assert not any(
        f["ruleId"].startswith("javadoc:") for f in bundle["sonarArchitectureCheck"]["findings"]
    )


async def test_arch_review_201_java_files_no_silent_truncation_and_explicit_rejection(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "big_java"
    pkg_dir = proj / "src" / "main" / "java" / "com" / "acme"
    pkg_dir.mkdir(parents=True)
    all_files: list[str] = []
    for idx in range(1, 202):
        jf = pkg_dir / f"File{idx:03d}.java"
        jf.write_text(f"package com.acme;\npublic class File{idx:03d} {{}}\n", encoding="utf-8")
        all_files.append(str(jf))

    stub = _CountingJavaSonarBackend()
    # 自动全仓预检覆盖全部 201 个文件，不静默截断，第 201 个文件违规成功检出
    bundle = await prepare_architecture_review(proj, mode="review", sonar_backend=stub)
    assert bundle["scopeCoverage"]["truncated"] is False
    assert bundle["scopeCoverage"]["analyzedFileCount"] == 201
    assert stub.received_counts == [201]
    assert [f["ruleId"] for f in bundle["sonarArchitectureCheck"]["findings"]] == ["java:S1764"]

    # 显式传入 201 个 file_paths 必须明确报 TOO_MANY_FILES（禁止静默截断）
    with pytest.raises(CodeQualityMcpError) as exc:
        await prepare_architecture_review(
            proj, mode="review", file_paths=all_files, sonar_backend=stub
        )
    assert exc.value.code == ErrorCode.TOO_MANY_FILES


async def test_arch_review_mixed_language_scope_coverage_consistency(tmp_path: Path) -> None:
    proj = tmp_path / "mixed_scope"
    (proj / "src" / "main" / "java" / "com" / "acme").mkdir(parents=True)
    (proj / "pypkg").mkdir(parents=True)
    (proj / "src" / "main" / "java" / "com" / "acme" / "App.java").write_text(
        "package com.acme;\npublic class App {}\n", encoding="utf-8"
    )
    (proj / "pypkg" / "mod.py").write_text("def hello() -> int:\n    return 1\n", encoding="utf-8")

    stub = _CountingJavaSonarBackend()
    bundle = await prepare_architecture_review(
        proj, mode="review", language="java", sonar_backend=stub
    )
    cov = bundle["scopeCoverage"]
    assert cov["totalCandidateFiles"] == cov["analyzedFileCount"] + cov["omittedFileCount"]
    assert cov["totalCandidateFiles"] == 1
    assert cov["analyzedFileCount"] == 1
    assert cov["omittedFileCount"] == 0
    assert cov["truncated"] is False


async def test_arch_review_explicit_language_filter_git_exclusions_and_501_truncation(
    tmp_path: Path,
) -> None:
    # 1. 显式传入 .py 和 .java 且指定 language="java"：绝不能包含 .py 目标或 python:* 检出
    proj = tmp_path / "explicit_lang_filter"
    (proj / "src" / "main" / "java" / "com" / "acme").mkdir(parents=True)
    (proj / "pypkg").mkdir(parents=True)
    j_file = proj / "src" / "main" / "java" / "com" / "acme" / "App.java"
    py_file = proj / "pypkg" / "bad.py"
    j_file.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")
    py_file.write_text("def f(x: int) -> bool:\n    return x == x\n", encoding="utf-8")

    class _MixedCapturingBackend(_CountingJavaSonarBackend):
        def __init__(self) -> None:
            super().__init__()
            self.received_files: list[Path] = []

        async def analyze_files(
            self,
            file_paths: Sequence[Path],
            project_root: Path,
            *,
            include_raw: bool = False,
            scope_truncated: bool = False,
            omitted_file_count: int = 0,
        ) -> BackendExecutionReport:
            self.received_files = list(file_paths)
            return await super().analyze_files(
                file_paths,
                project_root,
                include_raw=include_raw,
                scope_truncated=scope_truncated,
                omitted_file_count=omitted_file_count,
            )

    cap_backend = _MixedCapturingBackend()
    bundle_explicit = await prepare_architecture_review(
        proj,
        mode="review",
        language="java",
        file_paths=[str(py_file), str(j_file)],
        sonar_backend=cap_backend,
    )
    assert bundle_explicit["targetFiles"] == ["src/main/java/com/acme/App.java"]
    assert [p.suffix for p in cap_backend.received_files] == [".java"]
    assert bundle_explicit["scopeCoverage"]["analyzedFileCount"] == 1

    # 2. Git 自动采集必须遵守排除规则与 target/generated 跳过，与全仓统计严格一致
    git_proj = tmp_path / "git_excl_arch"
    git_proj.mkdir()
    subprocess.run(["git", "init", str(git_proj)], check=True, capture_output=True)
    (git_proj / ".code-quality.toml").write_text(
        '[project]\nfile_exclusions = ["**/generated/**"]\n', encoding="utf-8"
    )
    gen_a = git_proj / "src" / "main" / "java" / "generated" / "GenA.java"
    gen_b = git_proj / "target" / "generated-sources" / "GenB.java"
    gen_a.parent.mkdir(parents=True)
    gen_b.parent.mkdir(parents=True)
    gen_a.write_text("public class GenA {}\n", encoding="utf-8")
    gen_b.write_text("public class GenB {}\n", encoding="utf-8")

    bundle_git = await prepare_architecture_review(
        git_proj, mode="review", language="java", sonar_backend=cap_backend
    )
    assert bundle_git["scopeCoverage"]["analyzedFileCount"] == 0
    assert bundle_git["architectureMap"]["totalProjectJavaFiles"] == 0

    # 3. 自动采集超过 500 个文件时必须把 scope_truncated=True, omitted_file_count=1 传入 Sonar
    huge_proj = tmp_path / "huge_arch"
    pkg_dir = huge_proj / "src" / "main" / "java" / "com" / "acme"
    pkg_dir.mkdir(parents=True)
    for idx in range(1, 502):
        (pkg_dir / f"C{idx:03d}.java").write_text(
            f"package com.acme;\npublic class C{idx:03d} {{}}\n", encoding="utf-8"
        )
    trunc_backend = _CountingJavaSonarBackend()
    bundle_huge = await prepare_architecture_review(
        huge_proj, mode="review", language="java", sonar_backend=trunc_backend
    )
    assert bundle_huge["scopeCoverage"]["truncated"] is True
    assert bundle_huge["scopeCoverage"]["omittedFileCount"] == 1
    assert trunc_backend.last_scope_truncated is True
    assert trunc_backend.last_omitted_file_count == 1
