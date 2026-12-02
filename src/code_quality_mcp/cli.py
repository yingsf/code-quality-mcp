"""命令行入口模块（serve / runtime / mcp / standards / doctor / rules / analyze / uninstall）"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from code_quality_mcp import __version__
from code_quality_mcp.backends.sonar_sloop.backend import run_sloop_smoke_probe
from code_quality_mcp.config import load_app_config, resolve_app_paths
from code_quality_mcp.doctor import format_doctor_text, run_doctor
from code_quality_mcp.errors import CodeQualityMcpError
from code_quality_mcp.installer.mcp_clients import (
    inspect_all_clients,
    install_mcp_clients,
    purge_all_installation,
    uninstall_mcp_clients,
)
from code_quality_mcp.resources.standards import get_all_standards_status
from code_quality_mcp.runtime.assets import resolve_runtime_assets
from code_quality_mcp.runtime.installer import clean_runtime_caches, install_runtime
from code_quality_mcp.runtime.platform_detect import detect_platform
from code_quality_mcp.runtime.updater import (
    check_runtime_updates,
    rollback_runtime,
    update_runtime,
)
from code_quality_mcp.server import run_stdio_server
from code_quality_mcp.tools.quality_tools import (
    execute_analyze_files,
    execute_analyze_git_changes,
    execute_explain_rule,
)
from code_quality_mcp.tools.runtime_singleton import shutdown_runtime_container


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-quality-mcp",
        description="跨平台离线 Sonar + Python 规范静态检查与架构审查 MCP 服务",
    )
    parser.add_argument("--version", action="version", version=f"code-quality-mcp {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="以 stdio 模式启动 MCP Server（默认子命令）")

    rt_parser = sub.add_parser("runtime", help="管理内置 JRE、SLOOP 引擎与 Sonar 分析插件")
    rt_sub = rt_parser.add_subparsers(dest="runtime_cmd", required=True)
    rt_sub.add_parser("status", help="查看当前运行时与已加载插件版本信息")

    rt_install = rt_sub.add_parser(
        "install", help="按锁文件自动从 Maven Central 安装或本地离线导入"
    )
    rt_install.add_argument("--force", action="store_true", help="即使版本已匹配也强制重新安装")
    rt_install.add_argument("--from-archive", type=Path, help="从本地归档包离线导入")
    rt_install.add_argument("--from-dir", type=Path, help="从本地已有目录离线导入")

    rt_chk_upd = rt_sub.add_parser("check-updates", help="只读查询 Maven Central 官方最新版本")
    rt_chk_upd.add_argument("--include-sloop", action="store_true", help="同时检查 SLOOP 引擎更新")

    rt_upd = rt_sub.add_parser("update", help="安全热升级插件（金丝雀冒烟验证通过后原子替换）")
    rt_upd.add_argument("--include-sloop", action="store_true", help="同时升级 SLOOP 引擎")

    rt_sub.add_parser("rollback", help="一键回退至 runtime/.backup 中的上一版本")
    rt_sub.add_parser("clean", help="清理磁盘临时缓存与历史备份包释放空间")
    rt_sub.add_parser("check", help="校验本地运行时 JAR 哈希、Plugin-Key 唯一性与 Java 版本")

    mcp_parser = sub.add_parser(
        "mcp", help="在 Antigravity / Codex / Claude Code / ZCode 中注册或解绑"
    )
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_cmd", required=True)
    mcp_sub.add_parser("status", help="查看四大客户端的 MCP 与统一 Skill 部署状态")

    mcp_inst = mcp_sub.add_parser("install", help="增量注册 MCP 配置并部署统一 code-quality Skill")
    mcp_inst.add_argument(
        "--client",
        default="all",
        help="目标客户端: all | antigravity | codex | claude | zcode（默认 all）",
    )
    mcp_inst.add_argument("--no-skill", action="store_true", help="仅注册 MCP，不部署统一 Skill")

    mcp_uninst = mcp_sub.add_parser("uninstall", help="从客户端移除 code-quality MCP 与统一 Skill")
    mcp_uninst.add_argument(
        "--client",
        default="all",
        help="目标客户端: all | antigravity | codex | claude | zcode（默认 all）",
    )

    std_parser = sub.add_parser("standards", help="查看内置权威工程规范状态")
    std_sub = std_parser.add_subparsers(dest="standards_cmd", required=True)
    std_sub.add_parser("status", help="查看内置权威工程规范版本哈希与行数")

    doc_parser = sub.add_parser("doctor", help="运行四段全链路诊断与真机冒烟验证")
    doc_parser.add_argument("--file", type=Path, help="可选的自定义探针测试文件路径")
    doc_parser.add_argument("--json", action="store_true", help="以 JSON 格式输出诊断结果")
    doc_parser.add_argument("--skip-smoke", action="store_true", help="跳过启动 JVM 的真机冒烟阶段")

    rules_parser = sub.add_parser("rules", help="查询静态检查规则文档")
    rules_sub = rules_parser.add_subparsers(dest="rules_cmd", required=True)
    rules_show = rules_sub.add_parser(
        "show", help="显示指定规则（如 python:S3776 或 docstring:D001）说明"
    )
    rules_show.add_argument("rule_key", help="规则编号")
    rules_show.add_argument("--json", action="store_true", help="以 JSON 输出")

    an_parser = sub.add_parser("analyze", help="直接在终端分析指定文件或 Git 变更")
    an_parser.add_argument("paths", nargs="*", help="待分析文件或项目目录路径")
    an_parser.add_argument("--git-changes", action="store_true", help="分析项目 Git 工作树变更")
    an_parser.add_argument("--project-root", type=str, help="显式指定项目根目录")
    an_parser.add_argument("--backend", default="auto", help="后端模式: auto | sonar | docstring")
    an_parser.add_argument("--format", choices=("text", "json"), default="text", help="输出格式")

    un_parser = sub.add_parser("uninstall", help="卸载全部客户端集成并可选清盘所有运行时与缓存")
    un_parser.add_argument(
        "--purge", action="store_true", help="彻底删除全部配置、runtime 与 cache 目录"
    )
    un_parser.add_argument("--yes", "-y", action="store_true", help="跳过交互式二次确认")

    return parser


def _print_runtime_status(rt_dir: Path, java_bin: Path | None) -> int:
    plat = detect_platform()
    try:
        assets = resolve_runtime_assets(rt_dir, explicit_java=java_bin)
    except CodeQualityMcpError as exc:
        _print_json({"status": "not_ready", **exc.to_dict()})
        return 1

    _print_json(
        {
            "status": "installed",
            "platform": plat.platform_key,
            "runtimeDir": str(assets.runtime_dir),
            "javaBin": str(assets.java_bin),
            "javaMajor": assets.java_major,
            "sloopVersion": assets.sloop_version,
            "enabledLanguages": list(assets.enabled_languages),
            "plugins": [p.to_dict() for p in assets.plugins],
        }
    )
    return 0


def _handle_runtime_command(args: argparse.Namespace) -> int:
    cfg = load_app_config()
    rt_dir = cfg.effective_runtime_dir
    java_bin = cfg.effective_java_bin
    cmd = args.runtime_cmd

    if cmd == "status":
        return _print_runtime_status(rt_dir, java_bin)

    if cmd == "install":
        res = install_runtime(
            rt_dir,
            force=bool(args.force),
            from_archive=args.from_archive,
            from_dir=args.from_dir,
            explicit_java=java_bin,
            progress_cb=lambda msg: print(msg, file=sys.stderr),
        )
        _print_json(res)
        return 0

    if cmd == "check-updates":
        res = check_runtime_updates(
            rt_dir,
            include_sloop=bool(args.include_sloop),
            explicit_java=java_bin,
        )
        _print_json(res)
        return 0

    if cmd == "update":
        res = asyncio.run(
            update_runtime(
                rt_dir,
                smoke_runner=lambda cand: run_sloop_smoke_probe(cand),
                include_sloop=bool(args.include_sloop),
                explicit_java=java_bin,
                progress_cb=lambda msg: print(msg, file=sys.stderr),
            )
        )
        _print_json(res)
        return 0

    if cmd == "rollback":
        _print_json(rollback_runtime(rt_dir, explicit_java=java_bin))
        return 0

    if cmd == "clean":
        _print_json(clean_runtime_caches(rt_dir, cfg.paths.cache_dir))
        return 0

    if cmd == "check":
        assets = resolve_runtime_assets(rt_dir, explicit_java=java_bin)
        _print_json(
            {
                "status": "ok",
                "javaMajor": assets.java_major,
                "sloopVersion": assets.sloop_version,
                "pluginCount": len(assets.plugins),
            }
        )
        return 0

    return 1


def _handle_mcp_command(args: argparse.Namespace) -> int:
    if args.mcp_cmd == "status":
        _print_json({"clients": [c.to_dict() for c in inspect_all_clients()]})
        return 0
    if args.mcp_cmd == "install":
        res = install_mcp_clients(args.client, include_skill=not bool(args.no_skill))
        _print_json(res)
        return 0
    if args.mcp_cmd == "uninstall":
        res = uninstall_mcp_clients(args.client)
        _print_json(res)
        return 0
    return 1


def _handle_standards_command(args: argparse.Namespace) -> int:
    if args.standards_cmd == "status":
        _print_json(get_all_standards_status())
        return 0
    return 1


def _handle_doctor_command(args: argparse.Namespace) -> int:
    report = asyncio.run(run_doctor(probe_file=args.file, skip_smoke=bool(args.skip_smoke)))
    if args.json:
        _print_json(report)
    else:
        print(format_doctor_text(report))
    return 0 if report["ok"] else 1


def _handle_rules_command(args: argparse.Namespace) -> int:
    if args.rules_cmd != "show":
        return 1

    async def _show() -> dict[str, Any]:
        try:
            return await execute_explain_rule(args.rule_key)
        finally:
            await shutdown_runtime_container()

    res = asyncio.run(_show())
    if args.json or res.get("status") == "error":
        _print_json(res)
    else:
        print(f"# {res['ruleKey']} — {res['name']} [{res['severity']} / {res['category']}]\n")
        print(res["description"])
    return 0 if res.get("status") == "ok" else 1


def _handle_uninstall_command(args: argparse.Namespace) -> int:
    paths = resolve_app_paths()
    if not args.purge:
        res = uninstall_mcp_clients("all")
        _print_json({"mode": "clients_only", **res})
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            print(
                "错误: 非交互式终端执行 --purge 彻底卸载必须显式传入 --yes 确认",
                file=sys.stderr,
            )
            return 2
        answer = input(
            "确认摘除全部客户端配置并彻底删除运行时与缓存目录？请输入 yes 确认: "
        ).strip()
        if answer.lower() != "yes":
            print("已取消卸载。", file=sys.stderr)
            return 1

    _print_json(purge_all_installation(paths))
    return 0


def _render_cli_analyze_output(payload: dict[str, Any], fmt: str) -> int:
    if fmt == "json":
        _print_json(payload)
        return 0 if payload.get("status") != "error" else 1

    if payload.get("status") == "error":
        print(f"[{payload.get('errorCode')}] {payload.get('message')}", file=sys.stderr)
        return 1

    summary = payload["summary"]
    print(
        f"Analyzed {summary['totalFilesAnalyzed']} file(s) -> "
        f"{summary['totalFindings']} finding(s) [status={payload['status']}]"
    )
    for item in payload["findings"]:
        rng = item.get("range")
        loc = f":{rng['startLine']}:{rng['startColumn']}" if rng else ""
        print(
            f"  [{item['severity']}] {item['ruleId']} {item['filePath']}{loc} - {item['message']}"
        )
    return 0


async def _run_cli_analyze(args: argparse.Namespace) -> int:
    try:
        if args.git_changes:
            root = args.project_root or (args.paths[0] if args.paths else str(Path.cwd()))
            payload = await execute_analyze_git_changes(root, backend_mode=args.backend)
        else:
            targets = args.paths or [str(Path.cwd())]
            payload = await execute_analyze_files(
                targets,
                project_root=args.project_root,
                backend_mode=args.backend,
            )
    finally:
        await shutdown_runtime_container()

    return _render_cli_analyze_output(payload, args.format)


def _handle_analyze_command(args: argparse.Namespace) -> int:
    return asyncio.run(_run_cli_analyze(args))


def _configure_cli_console_encoding() -> None:
    """防止 Windows 非 UTF-8 控制台或重定向管道在输出中文提示时触发编码异常"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口函数"""
    parser = _build_parser()
    args = parser.parse_args(argv)

    handlers: dict[str, Callable[[argparse.Namespace], int]] = {
        "runtime": _handle_runtime_command,
        "mcp": _handle_mcp_command,
        "standards": _handle_standards_command,
        "doctor": _handle_doctor_command,
        "rules": _handle_rules_command,
        "analyze": _handle_analyze_command,
        "uninstall": _handle_uninstall_command,
    }

    try:
        if args.command in {None, "serve"}:
            run_stdio_server()
            return 0

        _configure_cli_console_encoding()
        handler = handlers.get(str(args.command))
        if handler is not None:
            return handler(args)

        parser.print_help()
        return 1
    except CodeQualityMcpError as exc:
        _print_json({"status": "error", **exc.to_dict()})
        return 1
