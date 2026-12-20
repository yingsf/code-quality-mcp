"""命令行入口模块（serve/runtime/mcp/trust/standards/doctor/rules/analyze/uninstall）"""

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
from code_quality_mcp.config import (
    load_app_config,
    load_java_trust_policy,
    mutate_trusted_projects,
    resolve_app_paths,
)
from code_quality_mcp.core.capabilities import build_capability_snapshot, language_list_for_status
from code_quality_mcp.core.java_project import resolve_project_trust_details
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


def _add_runtime_subcommands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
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


def _add_trust_subcommands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    trust_parser = sub.add_parser(
        "trust", help="管理允许执行离线 Maven 依赖导出的受信任 Java 项目列表"
    )
    trust_sub = trust_parser.add_subparsers(dest="trust_cmd", required=True)
    trust_sub.add_parser("list", help="列出当前受信任的 Java 项目与授权选项")

    t_add = trust_sub.add_parser(
        "add", help="将指定项目目录加入受信任列表或更新其独立授权（对长驻 MCP 会话即时生效）"
    )
    t_add.add_argument("path", help="目标 Java 项目或聚合根目录路径")
    t_add.add_argument(
        "--allow-wrapper",
        action="store_true",
        help="仅为当前项目显式授权执行项目内 mvnw/mvnw.cmd 包装脚本（不扩散至其他项目）",
    )
    t_add.add_argument(
        "--allow-online",
        action="store_true",
        help="仅为当前项目显式授权离线失败后回退在线模式（不扩散至其他项目）",
    )

    t_rm = trust_sub.add_parser(
        "remove", help="从受信任列表立即移除指定项目（对长驻 MCP 会话即时生效）"
    )
    t_rm.add_argument("path", help="需撤销授权的项目目录路径")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-quality-mcp",
        description="跨平台离线 Sonar（Python/Java/Secrets）与双语架构评审 MCP 服务",
    )
    parser.add_argument("--version", action="version", version=f"code-quality-mcp {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="以 stdio 模式启动 MCP Server（默认子命令）")
    _add_runtime_subcommands(sub)
    _add_trust_subcommands(sub)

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
        "show", help="显示指定规则（如 python:S3776、java:S6809、docstring:D001、javadoc:J001）说明"
    )
    rules_show.add_argument("rule_key", help="规则编号")
    rules_show.add_argument("--json", action="store_true", help="以 JSON 输出")

    an_parser = sub.add_parser("analyze", help="直接在终端分析指定文件或 Git 变更")
    an_parser.add_argument("paths", nargs="*", help="待分析文件或项目目录路径")
    an_parser.add_argument("--git-changes", action="store_true", help="分析项目 Git 工作树变更")
    an_parser.add_argument("--project-root", type=str, help="显式指定项目根目录")
    an_parser.add_argument(
        "--backend", default="auto", help="后端模式: auto | sonar | docstring | javadoc"
    )
    an_parser.add_argument("--format", choices=("text", "json"), default="text", help="输出格式")

    un_parser = sub.add_parser("uninstall", help="卸载全部客户端集成并可选清盘所有运行时与缓存")
    un_parser.add_argument(
        "--purge", action="store_true", help="彻底删除全部配置、runtime 与 cache 目录"
    )
    un_parser.add_argument("--yes", "-y", action="store_true", help="跳过交互式二次确认")

    return parser


def _print_runtime_status(rt_dir: Path, java_bin: Path | None) -> int:
    cfg = load_app_config()
    plat = detect_platform()
    try:
        assets = resolve_runtime_assets(rt_dir, explicit_java=java_bin)
    except CodeQualityMcpError as exc:
        _print_json({"status": "not_ready", **exc.to_dict()})
        return 1

    snapshot = build_capability_snapshot(cfg, assets)
    _print_json(
        {
            "status": "installed",
            "platform": plat.platform_key,
            "runtimeDir": str(assets.runtime_dir),
            "javaBin": str(assets.java_bin),
            "javaMajor": assets.java_major,
            "sloopVersion": assets.sloop_version,
            **language_list_for_status(snapshot),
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


def _build_trust_remove_note(
    *,
    ancestor: Path | None,
    eff_wrapper: bool,
    eff_online: bool,
    global_wrapper: bool,
    global_online: bool,
) -> str | None:
    if ancestor is None:
        return None
    extra_flags: list[str] = []
    if eff_wrapper:
        extra_flags.append(
            "allowWrapper=true（全局开关）" if global_wrapper else "allowWrapper=true"
        )
    if eff_online:
        extra_flags.append(
            "allowOnlineClasspathExport=true（全局开关）"
            if global_online
            else "allowOnlineClasspathExport=true"
        )
    if extra_flags:
        return (
            f"该路径仍被已信任父目录 {ancestor} 覆盖，且当前全局配置仍生效："
            f"{', '.join(extra_flags)}；如需彻底撤销请同时移除父目录并关闭对应全局开关"
        )
    return (
        f"该路径仍被已信任父目录 {ancestor} 覆盖（仅保留离线系统 mvn 基础信任，"
        "不包含 Wrapper/联网权限）；如需彻底取消信任请同时移除父目录"
    )


def _handle_trust_command(args: argparse.Namespace) -> int:
    paths = resolve_app_paths()
    cmd = args.trust_cmd
    if cmd == "list":
        policy = load_java_trust_policy(paths.config_file)
        _print_json(
            {
                "configFile": str(paths.config_file),
                "trustedProjects": [str(p) for p in policy.trusted_projects],
                "projectPermissions": [p.to_dict() for p in policy.project_permissions],
                "allowWrapper": policy.allow_wrapper,
                "allowOnlineClasspathExport": policy.allow_online_classpath_export,
            }
        )
        return 0

    if cmd == "add":
        updated = mutate_trusted_projects(
            paths.config_file,
            add_path=Path(args.path),
            allow_wrapper=bool(args.allow_wrapper),
            allow_online_classpath_export=bool(args.allow_online),
        )
        _print_json(
            {
                "status": "ok",
                "action": "added",
                "trustedProjects": [str(p) for p in updated.trusted_projects],
                "projectPermissions": [p.to_dict() for p in updated.project_permissions],
                "allowWrapper": updated.allow_wrapper,
                "allowOnlineClasspathExport": updated.allow_online_classpath_export,
            }
        )
        return 0

    if cmd == "remove":
        target = Path(args.path)
        updated = mutate_trusted_projects(paths.config_file, remove_path=target)
        still_trusted, eff_w, eff_o, ancestor = resolve_project_trust_details(target, updated)
        eff_note = _build_trust_remove_note(
            ancestor=ancestor,
            eff_wrapper=eff_w,
            eff_online=eff_o,
            global_wrapper=updated.allow_wrapper,
            global_online=updated.allow_online_classpath_export,
        )
        _print_json(
            {
                "status": "ok",
                "action": "removed",
                "trustedProjects": [str(p) for p in updated.trusted_projects],
                "projectPermissions": [p.to_dict() for p in updated.project_permissions],
                "allowWrapper": updated.allow_wrapper,
                "allowOnlineClasspathExport": updated.allow_online_classpath_export,
                "effectiveTrustAfterRemove": {
                    "path": str(target.expanduser().resolve()),
                    "trusted": still_trusted,
                    "allowWrapper": eff_w,
                    "allowOnlineClasspathExport": eff_o,
                    "coveredByAncestor": str(ancestor) if ancestor is not None else None,
                    "note": eff_note,
                },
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
    status = str(payload.get("status", "ok"))
    is_failure = status in {"error", "capability_missing"}

    if fmt == "json":
        _print_json(payload)
        return 1 if is_failure else 0

    if status == "error":
        print(f"[{payload.get('errorCode')}] {payload.get('message')}", file=sys.stderr)
        return 1

    if status == "capability_missing":
        print("[CAPABILITY_MISSING] 请求的分析能力当前不可用：", file=sys.stderr)
        for backend in payload.get("backends", []):
            meta = backend.get("metadata") or {}
            for item in meta.get("missingCapabilities", []):
                print(
                    f"  - {item.get('language')} ({item.get('reason')}, "
                    f"skipped={item.get('skippedFileCount')}): {item.get('hint')}",
                    file=sys.stderr,
                )
        return 1

    summary = payload["summary"]
    print(
        f"Analyzed {summary['totalFilesAnalyzed']} file(s) -> "
        f"{summary['totalFindings']} finding(s) [status={status}]"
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
        "trust": _handle_trust_command,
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
