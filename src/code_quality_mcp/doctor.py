"""四段式全链路诊断模块（General / Runtime / 4 MCP Clients & Skill / Smoke Probe）

校验操作系统架构、Git 环境、运行时与三插件（Python/Java/Text）完整性、四大客户端注册状态、
Java 信任授权与抑制注释写法混淆检查，并运行真实 SLOOP、Docstring 与 Javadoc 端到端冒烟验证。
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from code_quality_mcp import __version__
from code_quality_mcp.backends.docstring_spec.backend import DocstringSpecBackend
from code_quality_mcp.backends.docstring_spec.rules import RULE_D001
from code_quality_mcp.backends.javadoc_spec.backend import JavadocSpecBackend
from code_quality_mcp.backends.sonar_sloop.backend import run_sloop_smoke_probe
from code_quality_mcp.config import AppConfig, load_app_config, load_java_trust_policy
from code_quality_mcp.core.capabilities import build_capability_snapshot, language_list_for_status
from code_quality_mcp.errors import CodeQualityMcpError
from code_quality_mcp.installer.mcp_clients import inspect_all_clients
from code_quality_mcp.resources.standards import get_all_standards_status
from code_quality_mcp.runtime.assets import ResolvedRuntimeAssets, resolve_runtime_assets
from code_quality_mcp.runtime.platform_detect import detect_platform

_CONFUSING_SONAR_NOQA_RE = re.compile(r"#\s*noqa:\s*S\d{4}\b")
_MAX_NOQA_SCAN_FILES = 300
_SKIPPED_NOQA_SCAN_DIRS: frozenset[str] = frozenset(
    {
        ".venv",
        "venv",
        "__pycache__",
        ".git",
        "node_modules",
        "AppData",
        "Library",
        "target",
        "build",
        "dist",
    }
)


def _is_broad_non_project_dir(target: Path) -> bool:
    try:
        resolved = target.expanduser().resolve()
    except OSError:
        return True
    if resolved.parent == resolved:
        return True
    try:
        home = Path.home().resolve()
    except OSError:
        return False
    return resolved == home


def _collect_python_scan_targets(target: Path) -> list[Path]:
    if target.is_file() and target.suffix.lower() == ".py":
        return [target]
    if not target.is_dir() or _is_broad_non_project_dir(target):
        return []
    collected: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(target, topdown=True):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in _SKIPPED_NOQA_SCAN_DIRS
        )
        for name in sorted(filenames):
            if name.endswith(".py"):
                collected.append(Path(dirpath) / name)
                if len(collected) >= _MAX_NOQA_SCAN_FILES:
                    return collected
    return collected


def _scan_file_confusing_noqa(py_file: Path) -> list[str]:
    try:
        lines = py_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    return [
        f"{py_file}:{idx}"
        for idx, line in enumerate(lines, start=1)
        if _CONFUSING_SONAR_NOQA_RE.search(line)
    ]


def scan_confusing_sonar_noqa(target: Path) -> list[str]:
    """扫描目标文件或目录中疑似误将 Sonar Sxxxx 规则写成 '# noqa: Sxxxx' 的行"""
    hits: list[str] = []
    for py_file in _collect_python_scan_targets(target):
        hits.extend(_scan_file_confusing_noqa(py_file))
        if len(hits) >= 20:
            break
    return hits[:20]


def _build_runtime_section(
    cfg: AppConfig,
) -> tuple[bool, dict[str, Any], ResolvedRuntimeAssets | None]:
    try:
        assets = resolve_runtime_assets(
            cfg.effective_runtime_dir,
            explicit_java=cfg.effective_java_bin,
        )
    except CodeQualityMcpError as exc:
        snapshot = build_capability_snapshot(cfg, None)
        return (
            False,
            {
                "ok": False,
                "runtimeDir": str(cfg.effective_runtime_dir),
                **language_list_for_status(snapshot),
                "errorCode": str(exc.code),
                "message": exc.message,
            },
            None,
        )

    snapshot = build_capability_snapshot(cfg, assets)
    return (
        True,
        {
            "ok": True,
            "runtimeDir": str(assets.runtime_dir),
            "javaBin": str(assets.java_bin),
            "javaVersion": assets.java_version_raw,
            "javaMajor": assets.java_major,
            "sloopVersion": assets.sloop_version,
            **language_list_for_status(snapshot),
            "plugins": [p.to_dict() for p in assets.plugins],
        },
        assets,
    )


async def _probe_docstring_engine(cfg: AppConfig) -> bool:
    with tempfile.TemporaryDirectory(prefix="cq-doc-probe-") as tmp_dir:
        doc_file = Path(tmp_dir) / "doc_sample.py"
        doc_file.write_text('def bad_doc() -> None:\n    """末尾误加句号。"""\n', encoding="utf-8")
        doc_backend = DocstringSpecBackend(cfg.rules)
        doc_rep = await doc_backend.analyze_files([doc_file], Path(tmp_dir))
        return any(f.rule_id == RULE_D001 for f in doc_rep.findings)


async def _probe_javadoc_engine(cfg: AppConfig) -> bool:
    with tempfile.TemporaryDirectory(prefix="cq-jdoc-probe-") as tmp_dir:
        java_file = Path(tmp_dir) / "DocSample.java"
        java_file.write_text(
            "/**\n * 缺少结尾句号的摘要\n */\npublic class DocSample {}\n",
            encoding="utf-8",
        )
        jdoc_backend = JavadocSpecBackend(cfg.rules)
        jdoc_rep = await jdoc_backend.analyze_files([java_file], Path(tmp_dir))
        return any(f.rule_id == "javadoc:J001" for f in jdoc_rep.findings)


async def _build_smoke_section(
    cfg: AppConfig,
    *,
    runtime_ok: bool,
    assets: ResolvedRuntimeAssets | None,
    probe_file: Path | None,
    skip_smoke: bool,
) -> tuple[bool, dict[str, Any]]:
    if skip_smoke:
        return True, {"skipped": True}

    doc_ok = await _probe_docstring_engine(cfg)
    jdoc_ok = await _probe_javadoc_engine(cfg)
    if not runtime_ok or assets is None:
        return (
            False,
            {
                "ok": False,
                "docstringBackendOk": doc_ok,
                "javadocBackendOk": jdoc_ok,
                "message": "因 Runtime 尚未就绪，跳过 SLOOP 真机冒烟（请先执行 runtime install）",
            },
        )

    try:
        sloop_smoke = await run_sloop_smoke_probe(assets, custom_file=probe_file)
    except CodeQualityMcpError as exc:
        return (
            False,
            {
                "ok": False,
                "docstringBackendOk": doc_ok,
                "javadocBackendOk": jdoc_ok,
                "errorCode": str(exc.code),
                "message": exc.message,
            },
        )

    ok = doc_ok and jdoc_ok and bool(sloop_smoke.get("ok"))
    return (
        ok,
        {
            "ok": ok,
            "docstringBackendOk": doc_ok,
            "javadocBackendOk": jdoc_ok,
            "sloopProbe": sloop_smoke,
        },
    )


async def run_doctor(
    *,
    config: AppConfig | None = None,
    probe_file: Path | None = None,
    skip_smoke: bool = False,
) -> dict[str, Any]:
    """执行四段全链路诊断并返回结构化诊断报告"""
    cfg = config or load_app_config()
    plat = detect_platform()
    trust_policy = load_java_trust_policy(cfg.paths.config_file)

    noqa_target = probe_file if probe_file is not None else Path.cwd()
    general_section: dict[str, Any] = {
        "version": __version__,
        "python": sys.version.split()[0],
        "os": platform.platform(),
        "detectedPlatform": plat.platform_key,
        "totalRamMb": plat.total_ram_mb,
        "defaultJvmOpts": list(plat.adaptive_jvm_opts()),
        "gitAvailable": shutil.which("git") is not None,
        "javaTrust": {
            "trustedProjectCount": len(trust_policy.trusted_projects),
            "trustedProjects": [str(p) for p in trust_policy.trusted_projects],
            "projectPermissions": [p.to_dict() for p in trust_policy.project_permissions],
            "allowWrapper": trust_policy.allow_wrapper,
            "allowOnlineClasspathExport": trust_policy.allow_online_classpath_export,
        },
        "standards": get_all_standards_status(),
        "confusingSonarNoqaHits": scan_confusing_sonar_noqa(noqa_target),
    }

    runtime_ok, runtime_section, assets = _build_runtime_section(cfg)

    inspections = inspect_all_clients()
    clients_section: dict[str, Any] = {
        "clients": [it.to_dict() for it in inspections],
    }

    smoke_ok, smoke_section = await _build_smoke_section(
        cfg,
        runtime_ok=runtime_ok,
        assets=assets,
        probe_file=probe_file,
        skip_smoke=skip_smoke,
    )

    overall_ok = bool(general_section["gitAvailable"]) and runtime_ok and smoke_ok
    return {
        "ok": overall_ok,
        "general": general_section,
        "runtime": runtime_section,
        "mcpClients": clients_section,
        "smokeProbe": smoke_section,
    }


def _format_general_block(gen: dict[str, Any]) -> list[str]:
    git_label = "OK" if gen["gitAvailable"] else "MISSING"
    trust = gen.get("javaTrust", {})
    perms = trust.get("projectPermissions") or []
    proj_w = sum(1 for item in perms if isinstance(item, dict) and item.get("allowWrapper"))
    proj_o = sum(
        1 for item in perms if isinstance(item, dict) and item.get("allowOnlineClasspathExport")
    )
    block = [
        "\n[1/4] General",
        f"  Version          : {gen['version']}",
        f"  Platform         : {gen['detectedPlatform']} (RAM: {gen['totalRamMb']} MB)",
        f"  Python / Git     : {gen['python']} / {git_label}",
        f"  Default JVM Opts : {' '.join(gen['defaultJvmOpts'])}",
        (
            f"  Java Trust       : {trust.get('trustedProjectCount', 0)} trusted project(s) "
            f"(project wrapper={proj_w}, online={proj_o}; "
            f"global wrapper={'on' if trust.get('allowWrapper') else 'off'}, "
            f"online={'on' if trust.get('allowOnlineClasspathExport') else 'off'})"
        ),
    ]
    if gen["confusingSonarNoqaHits"]:
        hit_cnt = len(gen["confusingSonarNoqaHits"])
        block.append(f"  [!] 发现 {hit_cnt} 处 '# noqa: Sxxxx'（Sonar 规则抑制请使用 '# NOSONAR'）")
    return block


def _format_runtime_block(rt: dict[str, Any]) -> list[str]:
    header = "\n[2/4] Runtime (JRE + SLOOP + Plugins)"
    if not rt["ok"]:
        return [header, f"  [FAIL] {rt.get('errorCode')}: {rt.get('message')}"]

    plugin_lines = [
        f"  Plugin [{p['pluginKey']}]  : v{p['version']} ({p['fileName']})" for p in rt["plugins"]
    ]
    lines = [
        header,
        f"  Runtime Dir      : {rt['runtimeDir']}",
        f"  Java             : Java {rt['javaMajor']} ({rt['javaBin']})",
        f"  SLOOP Version    : {rt['sloopVersion']}",
        f"  Effective Langs  : {', '.join(rt.get('effectiveEnabledLanguages', [])) or '(none)'}",
    ]
    disabled = rt.get("disabledInstalledLanguages") or []
    if disabled:
        lines.append(f"  Disabled Langs   : {', '.join(disabled)}")
    lines.extend(plugin_lines)
    return lines


def _format_clients_block(mc: dict[str, Any]) -> list[str]:
    client_lines = [
        (
            f"  {c['client']:<12} : "
            f"[{'detected' if c['detected'] else 'not-found'}] "
            f"{'MCP:OK' if c['mcpRegistered'] else 'MCP:--'} | "
            f"{'Skill:OK' if c['skillInstalled'] else 'Skill:--'}"
        )
        for c in mc["clients"]
    ]
    return [
        "\n[3/4] MCP Clients & Unified Skill (Antigravity / Codex / Claude / ZCode)",
        *client_lines,
    ]


def _format_smoke_block(sm: dict[str, Any]) -> list[str]:
    header = "\n[4/4] Smoke Probe"
    if sm.get("skipped"):
        return [header, "  Skipped"]
    if not sm.get("ok"):
        return [header, f"  [FAIL] {sm.get('message')}"]

    sp = sm["sloopProbe"]
    doc_status = "OK" if sm.get("docstringBackendOk") else "FAIL"
    jdoc_status = "OK" if sm.get("javadocBackendOk") else "FAIL"
    lines = [
        header,
        f"  Docstring Engine : {doc_status}",
        f"  Javadoc Engine   : {jdoc_status}",
        (
            f"  SLOOP Engine     : OK (Init {sp['initAndLoadRulesMs']}ms | "
            f"Cold {sp['coldAnalysisMs']}ms | Warm {sp['warmAnalysisMs']}ms | "
            f"Loaded {sp['loadedRuleCount']} rules | Hit {', '.join(sp['detectedRules'])})"
        ),
    ]
    if "javaDetectedRules" in sp:
        lines.append(
            f"  SLOOP Java Probe : OK ({sp.get('javaSmokeMs', 0)}ms | "
            f"Hit {', '.join(sp['javaDetectedRules'])})"
        )
    return lines


def format_doctor_text(report: dict[str, Any]) -> str:
    """将诊断报告渲染为适合终端阅读的分段文本"""
    overall = "PASS" if report["ok"] else "WARN/FAIL"
    lines = [
        f"=== Code Quality MCP Doctor [{overall}] ===",
        *_format_general_block(report["general"]),
        *_format_runtime_block(report["runtime"]),
        *_format_clients_block(report["mcpClients"]),
        *_format_smoke_block(report["smokeProbe"]),
    ]
    return "\n".join(lines)
