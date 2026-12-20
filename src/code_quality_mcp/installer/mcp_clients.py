"""四大智能体客户端（Antigravity / Codex / Claude Code / ZCode）注册、统一 Skill 部署与无痕卸载器

严格遵守各客户端的专属配置格式（特别是 ZCode 的 mcp.servers 严格 Schema 与 SKILL.md 长度约束），
一律写入可执行文件绝对路径并执行无损增量更新，绝不破坏用户原有的其他 MCP 配置。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_quality_mcp.config import AppPaths
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.resources.standards import (
    ARCH_REVIEW_FILENAME,
    DOCSTRING_SPEC_FILENAME,
    JAVA_ARCH_REVIEW_FILENAME,
    JAVA_JAVADOC_SPEC_FILENAME,
    SKILL_BUNDLE_DIR,
    STANDARDS_DIR,
)

SERVER_KEY = "code-quality"
SKILL_DIR_NAME = "code-quality"
SKILL_MD_FILENAME = "SKILL.md"
SUPPORTED_CLIENTS: tuple[str, ...] = ("antigravity", "codex", "claude", "zcode")

_MAX_ZCODE_SKILL_DESC_LEN = 200


@dataclass(frozen=True, slots=True)
class ClientInspection:
    """单个智能体客户端的本机探测、MCP 注册与 Skill 部署状态"""

    client: str
    detected: bool
    mcp_config_path: Path
    mcp_registered: bool
    registered_command: str | None
    skill_dir: Path
    skill_installed: bool

    def to_dict(self) -> dict[str, Any]:
        """序列化为诊断状态字典"""
        return {
            "client": self.client,
            "detected": self.detected,
            "mcpConfigPath": str(self.mcp_config_path),
            "mcpRegistered": self.mcp_registered,
            "registeredCommand": self.registered_command,
            "skillDir": str(self.skill_dir),
            "skillInstalled": self.skill_installed,
        }


def resolve_self_executable() -> str:
    """解析当前 code-quality-mcp 可执行文件的绝对路径（解决桌面 GUI 客户端 PATH 缺失问题）"""
    exe_name = "code-quality-mcp.exe" if sys.platform == "win32" else "code-quality-mcp"

    argv0 = Path(sys.argv[0]).expanduser() if sys.argv else None
    if argv0 is not None and argv0.name.startswith("code-quality-mcp") and argv0.exists():
        return str(argv0.resolve())

    sibling = Path(sys.executable).resolve().parent / exe_name
    if sibling.is_file():
        return str(sibling)

    which_hit = shutil.which(exe_name) or shutil.which("code-quality-mcp")
    if which_hit:
        return str(Path(which_hit).resolve())

    return str(sibling)


def _client_paths(client: str, home_dir: Path) -> tuple[Path, Path]:
    if client == "antigravity":
        base = home_dir / ".gemini" / "config"
        return base / "mcp_config.json", base / "skills" / SKILL_DIR_NAME
    if client == "codex":
        base = home_dir / ".codex"
        return base / "config.toml", base / "skills" / SKILL_DIR_NAME
    if client == "claude":
        return home_dir / ".claude.json", home_dir / ".claude" / "skills" / SKILL_DIR_NAME
    if client == "zcode":
        base = home_dir / ".zcode"
        return base / "cli" / "config.json", base / "skills" / SKILL_DIR_NAME
    raise CodeQualityMcpError(ErrorCode.BAD_REQUEST, f"不支持的客户端类型: {client}")


def _is_client_detected(client: str, home_dir: Path) -> bool:
    if client == "antigravity":
        return (home_dir / ".gemini").exists() or Path("/Applications/Antigravity.app").exists()
    if client == "codex":
        return (home_dir / ".codex").exists() or shutil.which("codex") is not None
    if client == "claude":
        return (
            (home_dir / ".claude").exists()
            or (home_dir / ".claude.json").is_file()
            or shutil.which("claude") is not None
        )
    if client == "zcode":
        return (home_dir / ".zcode").exists() or Path("/Applications/ZCode.app").exists()
    return False


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_INVALID_CONFIG,
            f"客户端配置文件 JSON 语法无效 ({path}): {exc}",
        ) from exc
    if not isinstance(parsed, dict):
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_INVALID_CONFIG,
            f"客户端配置文件顶层必须为 JSON 对象: {path}",
        )
    return parsed


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    # 配置可能包含其他服务的私密参数，创建时即限制临时文件权限。
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.tmp-")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


def _extract_skill_description(skill_md_text: str) -> str:
    if not skill_md_text.startswith("---"):
        return ""
    parts = skill_md_text.split("---", 2)
    if len(parts) < 3:
        return ""
    for line in parts[1].splitlines():
        if line.startswith("description:"):
            return line.partition(":")[2].strip()
    return ""


def _bundle_files() -> dict[Path, Path]:
    """以客户端相对路径为键，统一部署清单和本机文件保护范围"""
    refs = Path("references")
    return {
        Path(SKILL_MD_FILENAME): SKILL_BUNDLE_DIR / SKILL_MD_FILENAME,
        refs / "ops-lifecycle.md": SKILL_BUNDLE_DIR / "ops-lifecycle.md",
        refs / ARCH_REVIEW_FILENAME: STANDARDS_DIR / ARCH_REVIEW_FILENAME,
        refs / DOCSTRING_SPEC_FILENAME: STANDARDS_DIR / DOCSTRING_SPEC_FILENAME,
        refs / JAVA_ARCH_REVIEW_FILENAME: STANDARDS_DIR / JAVA_ARCH_REVIEW_FILENAME,
        refs / JAVA_JAVADOC_SPEC_FILENAME: STANDARDS_DIR / JAVA_JAVADOC_SPEC_FILENAME,
    }


def _check_skill_target(skill_dir: Path) -> None:
    """拒绝移除本机独有文件、特殊文件或链接，不跟随目录链接"""
    if not skill_dir.is_symlink() and not skill_dir.exists():
        return
    managed = _bundle_files()
    pending = [skill_dir]
    while pending:
        item = pending.pop()
        if not item.is_symlink():
            if item.is_dir():
                pending.extend(item.iterdir())
                continue
            if item.is_file() and item.relative_to(skill_dir) in managed:
                continue
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST, f"技能目录存在本机独有文件或链接，请先核对 {item}"
        )


def _check_client_skills(clients: list[str], home_dir: Path) -> None:
    """在改动任何配置前检查整批目标"""
    for client in clients:
        _check_skill_target(_client_paths(client, home_dir)[1])


def deploy_unified_skill(skill_dir: Path) -> None:
    """在同级目录准备技能包，切换失败时尝试恢复旧版本并保留未恢复的备份"""
    _check_skill_target(skill_dir)
    bundle = _bundle_files()
    for required in bundle.values():
        if not required.is_file():
            raise CodeQualityMcpError(
                ErrorCode.INTERNAL_ERROR,
                f"内置 Skill 资源文件缺失: {required}",
            )

    skill_text = bundle[Path(SKILL_MD_FILENAME)].read_text(encoding="utf-8")
    desc = _extract_skill_description(skill_text)
    if not desc or len(desc) > _MAX_ZCODE_SKILL_DESC_LEN:
        raise CodeQualityMcpError(
            ErrorCode.INTERNAL_ERROR,
            (
                f"内置 SKILL.md description 长度 ({len(desc)}) "
                f"超出四端兼容上限 ({_MAX_ZCODE_SKILL_DESC_LEN})"
            ),
        )

    skill_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = skill_dir.parent / f".{SKILL_DIR_NAME}-staging-{uuid.uuid4().hex[:8]}"
    old_dir = skill_dir.parent / f".{SKILL_DIR_NAME}-old-{uuid.uuid4().hex[:8]}"

    try:
        for relative, source in bundle.items():
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        if skill_dir.exists():
            skill_dir.rename(old_dir)
        try:
            staging.rename(skill_dir)
        except OSError:
            if old_dir.exists() and not skill_dir.exists():
                old_dir.rename(skill_dir)
            raise
        if old_dir.exists():
            shutil.rmtree(old_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _remove_toml_section(toml_text: str, section_header: str) -> str:
    """无损移除指定 TOML 表头段落，完整保留其余配置与用户注释"""
    header_re = re.compile(rf"(?m)^\[{re.escape(section_header)}\]\s*(?:#.*)?$")
    match = header_re.search(toml_text)
    if not match:
        return toml_text

    next_table_re = re.compile(r"(?m)^\[[^\[\]\r\n]+\]\s*(?:#.*)?$")
    next_match = next_table_re.search(toml_text, match.end())
    end_pos = next_match.start() if next_match else len(toml_text)

    prefix = toml_text[: match.start()].rstrip("\r\n")
    suffix = toml_text[end_pos:].lstrip("\r\n")
    if prefix and suffix:
        return f"{prefix}\n\n{suffix}\n"
    if prefix:
        return f"{prefix}\n"
    if suffix:
        return f"{suffix}\n"
    return ""


def _upsert_codex_toml(config_path: Path, command_path: str) -> None:
    existing = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    if existing.strip():
        try:
            tomllib.loads(existing)
        except tomllib.TOMLDecodeError as exc:
            raise CodeQualityMcpError(
                ErrorCode.RUNTIME_INVALID_CONFIG,
                f"Codex config.toml 语法无效 ({config_path}): {exc}",
            ) from exc

    cleaned = _remove_toml_section(existing, f"mcp_servers.{SERVER_KEY}")
    escaped_cmd = json.dumps(command_path)
    block = f'[mcp_servers.{SERVER_KEY}]\ncommand = {escaped_cmd}\nargs = ["serve"]\n'
    updated = f"{cleaned.rstrip()}\n\n{block}" if cleaned.strip() else block
    tomllib.loads(updated)
    _atomic_write_text(config_path, updated)


def _remove_codex_toml_entry(config_path: Path) -> bool:
    if not config_path.is_file():
        return False
    existing = config_path.read_text(encoding="utf-8")
    cleaned = _remove_toml_section(existing, f"mcp_servers.{SERVER_KEY}")
    if cleaned == existing:
        return False
    if cleaned.strip():
        tomllib.loads(cleaned)
    _atomic_write_text(config_path, cleaned)
    return True


def _upsert_standard_json_mcp(config_path: Path, command_path: str) -> None:
    data = _read_json_dict(config_path)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[SERVER_KEY] = {
        "command": command_path,
        "args": ["serve"],
    }
    _atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _upsert_zcode_json_mcp(config_path: Path, command_path: str) -> None:
    """按 ZCode 严格 Schema 更新 ~/.zcode/cli/config.json 的 mcp.servers 条目"""
    data = _read_json_dict(config_path)
    mcp_obj = data.get("mcp")
    if not isinstance(mcp_obj, dict):
        mcp_obj = {}
        data["mcp"] = mcp_obj
    servers = mcp_obj.get("servers")
    if not isinstance(servers, dict):
        servers = {}
        mcp_obj["servers"] = servers

    servers[SERVER_KEY] = {
        "type": "stdio",
        "command": command_path,
        "args": ["serve"],
        "timeoutMs": 60000,
    }
    _atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _remove_json_mcp_entry(config_path: Path, *, nested_zcode: bool) -> bool:
    if not config_path.is_file():
        return False
    data = _read_json_dict(config_path)
    if nested_zcode:
        mcp_obj = data.get("mcp")
        servers = mcp_obj.get("servers") if isinstance(mcp_obj, dict) else None
    else:
        servers = data.get("mcpServers")

    if not isinstance(servers, dict) or SERVER_KEY not in servers:
        return False
    del servers[SERVER_KEY]
    _atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return True


def _extract_servers_status(servers: Any) -> tuple[bool, str | None]:
    if not isinstance(servers, dict):
        return False, None
    entry = servers.get(SERVER_KEY)
    if isinstance(entry, dict) and isinstance(entry.get("command"), str):
        return True, str(entry["command"])
    return False, None


def _inspect_codex_config(mcp_path: Path) -> tuple[bool, str | None]:
    if not mcp_path.is_file():
        return False, None
    try:
        parsed = tomllib.loads(mcp_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False, None
    return _extract_servers_status(parsed.get("mcp_servers"))


def _inspect_json_config(
    mcp_path: Path,
    *,
    is_zcode: bool,
) -> tuple[bool, str | None]:
    if not mcp_path.is_file():
        return False, None
    try:
        parsed = _read_json_dict(mcp_path)
    except CodeQualityMcpError:
        return False, None

    if is_zcode:
        mcp_sec = parsed.get("mcp")
        servers = mcp_sec.get("servers") if isinstance(mcp_sec, dict) else None
    else:
        servers = parsed.get("mcpServers")
    return _extract_servers_status(servers)


def inspect_client(client: str, *, home_dir: Path | None = None) -> ClientInspection:
    """只读检查单个智能体客户端的 MCP 注册与 Skill 部署状态"""
    effective_home = (home_dir or Path.home()).expanduser().resolve()
    mcp_path, skill_dir = _client_paths(client, effective_home)
    detected = _is_client_detected(client, effective_home)
    skill_ok = (skill_dir / SKILL_MD_FILENAME).is_file()

    if client == "codex":
        mcp_ok, reg_cmd = _inspect_codex_config(mcp_path)
    else:
        mcp_ok, reg_cmd = _inspect_json_config(mcp_path, is_zcode=(client == "zcode"))

    return ClientInspection(
        client=client,
        detected=detected,
        mcp_config_path=mcp_path,
        mcp_registered=mcp_ok,
        registered_command=reg_cmd,
        skill_dir=skill_dir,
        skill_installed=skill_ok,
    )


def inspect_all_clients(*, home_dir: Path | None = None) -> list[ClientInspection]:
    """检查全部四大客户端的当前状态"""
    return [inspect_client(c, home_dir=home_dir) for c in SUPPORTED_CLIENTS]


def resolve_target_clients(
    target: str,
    *,
    home_dir: Path | None = None,
    for_uninstall: bool = False,
) -> list[str]:
    """将用户传入的客户端参数解析为具体目标列表"""
    cleaned = target.strip().lower()
    if cleaned == "all":
        effective_home = (home_dir or Path.home()).expanduser().resolve()
        if for_uninstall:
            return list(SUPPORTED_CLIENTS)
        return [c for c in SUPPORTED_CLIENTS if _is_client_detected(c, effective_home)]
    if cleaned not in SUPPORTED_CLIENTS:
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST,
            f"未知的客户端标识 '{target}'（支持: all, {', '.join(SUPPORTED_CLIENTS)}）",
        )
    return [cleaned]


def install_mcp_clients(
    target: str = "all",
    *,
    include_skill: bool = True,
    command_override: str | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """向指定或本机已探测的全部客户端增量注册 MCP 服务并部署统一 Skill"""
    effective_home = (home_dir or Path.home()).expanduser().resolve()
    clients = resolve_target_clients(target, home_dir=effective_home, for_uninstall=False)
    if include_skill:
        _check_client_skills(clients, effective_home)
    cmd_path = command_override or resolve_self_executable()

    installed: list[dict[str, Any]] = []
    for client in clients:
        mcp_path, skill_dir = _client_paths(client, effective_home)
        if client == "codex":
            _upsert_codex_toml(mcp_path, cmd_path)
        elif client == "zcode":
            _upsert_zcode_json_mcp(mcp_path, cmd_path)
        else:
            _upsert_standard_json_mcp(mcp_path, cmd_path)

        if include_skill:
            deploy_unified_skill(skill_dir)

        installed.append(inspect_client(client, home_dir=effective_home).to_dict())

    return {
        "command": cmd_path,
        "installedClients": installed,
    }


def uninstall_mcp_clients(
    target: str = "all",
    *,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """从目标客户端精确摘除 code-quality MCP 条目并删除统一 Skill 目录"""
    effective_home = (home_dir or Path.home()).expanduser().resolve()
    clients = resolve_target_clients(target, home_dir=effective_home, for_uninstall=True)
    _check_client_skills(clients, effective_home)
    removed_summary: list[dict[str, Any]] = []

    for client in clients:
        mcp_path, skill_dir = _client_paths(client, effective_home)
        if client == "codex":
            mcp_removed = _remove_codex_toml_entry(mcp_path)
        elif client == "zcode":
            mcp_removed = _remove_json_mcp_entry(mcp_path, nested_zcode=True)
        else:
            mcp_removed = _remove_json_mcp_entry(mcp_path, nested_zcode=False)

        skill_removed = False
        if skill_dir.exists():
            shutil.rmtree(skill_dir)
            skill_removed = True

        if mcp_removed or skill_removed:
            removed_summary.append(
                {
                    "client": client,
                    "mcpRemoved": mcp_removed,
                    "skillRemoved": skill_removed,
                }
            )

    return {"removed": removed_summary}


def _terminate_local_sloop_processes(sloop_tmp_dir: Path) -> int:
    """在彻底清盘卸载前查找并安全终止引用本工具隔离 tmp 目录的残留 SLOOP JVM 进程"""
    marker = str(sloop_tmp_dir)
    killed = 0
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            ps_script = (
                "Get-CimInstance Win32_Process -Filter \"Name='java.exe'\" | "
                f"Where-Object {{ $_.CommandLine -like '*{marker}*' }} | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=8.0,
                check=False,
                creationflags=flags,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        return killed

    try:
        res = subprocess.run(
            ["ps", "-ax", "-o", "pid=,command="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        for line in res.stdout.splitlines():
            stripped = line.strip()
            if marker not in stripped or "SonarLintServerCli" not in stripped:
                continue
            pid_str = stripped.split(None, 1)[0]
            if pid_str.isdigit():
                try:
                    os.kill(int(pid_str), signal.SIGTERM)
                    killed += 1
                except OSError:
                    pass
    except (OSError, subprocess.SubprocessError):
        pass
    return killed


def purge_all_installation(
    paths: AppPaths,
    *,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """执行整机无痕清理：终止关联 JVM -> 摘除四端配置与 Skill -> 删除全部标准目录"""
    _check_client_skills(list(SUPPORTED_CLIENTS), (home_dir or Path.home()).expanduser().resolve())
    terminated_jvms = _terminate_local_sloop_processes(paths.sloop_tmp_dir)
    client_result = uninstall_mcp_clients("all", home_dir=home_dir)

    deleted_dirs: list[str] = []
    for folder in (paths.cache_dir, paths.runtime_dir, paths.data_dir, paths.config_dir):
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
            deleted_dirs.append(str(folder))

    return {
        "terminatedSloopProcesses": terminated_jvms,
        "uninstalledClients": client_result["removed"],
        "deletedDirectories": deleted_dirs,
    }
