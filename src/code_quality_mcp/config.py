"""全局与项目级配置加载、标准目录定位及环境变量合并模块

使用 platformdirs 将所有持久化配置、运行时资产与临时缓存收拢在操作系统规范目录内，
严禁在用户主目录根部创建任何隐藏点目录。
"""

from __future__ import annotations

import json
import os
import shlex
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from platformdirs import PlatformDirs

from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode

APP_NAME = "code-quality-mcp"

ENV_RUNTIME_DIR = "CODE_QUALITY_RUNTIME_DIR"
ENV_JAVA_BIN = "CODE_QUALITY_JAVA_BIN"
ENV_JVM_OPTS = "CODE_QUALITY_JVM_OPTS"
ENV_WORKSPACE_ROOTS = "CODE_QUALITY_WORKSPACE_ROOTS"
ENV_SLOOP_TIMEOUT_MS = "CODE_QUALITY_SLOOP_TIMEOUT_MS"
ENV_MAVEN_SETTINGS = "CODE_QUALITY_MAVEN_SETTINGS"

PROJECT_CONFIG_FILENAME = ".code-quality.toml"

DEFAULT_TEST_PATTERNS: tuple[str, ...] = (
    "tests/**",
    "test/**",
    "**/tests/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
    "src/test/**",
    "**/src/test/**",
    "**/src/test/java/**",
    "**/*Test.java",
    "**/*Tests.java",
    "**/*IT.java",
    "**/*Spec.java",
)


@dataclass(frozen=True, slots=True)
class AppPaths:
    """跨平台标准目录路径集合"""

    config_dir: Path
    data_dir: Path
    runtime_dir: Path
    cache_dir: Path

    @property
    def config_file(self) -> Path:
        """全局 JSON 配置文件路径"""
        return self.config_dir / "config.json"

    @property
    def sloop_root(self) -> Path:
        """SLOOP 隔离工作根目录"""
        return self.cache_dir / "sloop"

    @property
    def sloop_storage_dir(self) -> Path:
        """SLOOP 存储目录"""
        return self.sloop_root / "storage"

    @property
    def sloop_work_dir(self) -> Path:
        """SLOOP 临时分析工作目录"""
        return self.sloop_root / "work"

    @property
    def sloop_user_home(self) -> Path:
        """绑定 SONARLINT_USER_HOME 的隔离目录，防止污染用户主目录"""
        return self.sloop_root / "user_home"

    @property
    def sloop_tmp_dir(self) -> Path:
        """绑定 java.io.tmpdir 的隔离临时目录"""
        return self.sloop_root / "tmp"


def _resolve_data_dir(
    dirs: PlatformDirs,
    data_dir_override: Path | None,
    runtime_dir_override: Path | None,
) -> Path:
    if data_dir_override is not None:
        return data_dir_override
    if runtime_dir_override is not None:
        return runtime_dir_override.parent
    return Path(dirs.user_data_dir)


def resolve_app_paths(
    *,
    runtime_dir_override: Path | None = None,
    data_dir_override: Path | None = None,
    config_dir_override: Path | None = None,
    cache_dir_override: Path | None = None,
) -> AppPaths:
    """解析当前系统的标准应用目录集合

    Args:
        runtime_dir_override: 显式指定的运行时目录，优先级高于环境变量与默认目录。
        data_dir_override: 显式指定的应用数据目录，主要用于隔离测试环境。
        config_dir_override: 显式指定的配置目录，主要用于隔离测试环境。
        cache_dir_override: 显式指定的缓存目录，主要用于隔离测试环境。

    Returns:
        解析后的标准目录集合对象。
    """
    dirs = PlatformDirs(appname=APP_NAME, appauthor=False)
    config_dir = config_dir_override or Path(dirs.user_config_dir)
    data_dir = _resolve_data_dir(dirs, data_dir_override, runtime_dir_override)
    cache_dir = cache_dir_override or Path(dirs.user_cache_dir)

    env_runtime = os.environ.get(ENV_RUNTIME_DIR, "").strip()
    if runtime_dir_override is not None:
        runtime_dir = runtime_dir_override
    elif env_runtime:
        runtime_dir = Path(env_runtime).expanduser()
    else:
        runtime_dir = data_dir / "runtime"

    return AppPaths(
        config_dir=config_dir,
        data_dir=data_dir,
        runtime_dir=runtime_dir,
        cache_dir=cache_dir,
    )


@dataclass(frozen=True, slots=True)
class RuleOverride:
    """单条静态分析规则的开关与参数覆盖配置"""

    is_active: bool = True
    params: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """运行时路径与 JVM 启动配置"""

    runtime_dir: Path | None = None
    java_bin: Path | None = None
    jvm_opts: tuple[str, ...] | None = None
    enabled_languages: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class AnalysisSettings:
    """静态分析执行期容量与超时阈值配置"""

    batch_size: int = 50
    rpc_timeout_ms: int = 60000
    max_file_size_bytes: int = 1_048_576
    max_scopes: int = 8
    file_exclusions: tuple[str, ...] = ()


def _strict_json_bool(value: Any, *, default: bool = False) -> bool:
    """严格接受原生 JSON 布尔值，避免将非空字符串如 "false" 误判为 True"""
    return value if isinstance(value, bool) else default


@dataclass(frozen=True, slots=True)
class TrustedJavaProject:
    """单个受信任 Java 项目及其独立绑定的额外执行权限"""

    path: Path
    allow_wrapper: bool = False
    allow_online_classpath_export: bool = False

    def to_dict(self) -> dict[str, Any]:
        """序列化为面向状态与 CLI 展示的权限字典"""
        return {
            "path": str(self.path),
            "allowWrapper": self.allow_wrapper,
            "allowOnlineClasspathExport": self.allow_online_classpath_export,
        }


@dataclass(frozen=True, slots=True)
class JavaTrustSettings:
    """用户全局控制的 Java 构建执行信任策略（仓库内文件无权提权覆盖）"""

    trusted_projects: tuple[Path, ...] = ()
    project_permissions: tuple[TrustedJavaProject, ...] = ()
    allow_wrapper: bool = False
    allow_online_classpath_export: bool = False
    classpath_timeout_sec: int = 45


@dataclass(frozen=True, slots=True)
class JavaProjectSettings:
    """目标项目只读声明的 Java 构建元数据（仅数据提示，不含任何执行提权字段）"""

    source_version: str | None = None
    jdk_home: str | None = None
    binaries: tuple[str, ...] = ()
    test_binaries: tuple[str, ...] = ()
    libraries: tuple[str, ...] = ()
    test_libraries: tuple[str, ...] = ()
    extra_libraries: tuple[str, ...] = ()
    extra_test_libraries: tuple[str, ...] = ()
    invalid_binary_entries: tuple[str, ...] = ()
    invalid_test_binary_entries: tuple[str, ...] = ()
    invalid_library_entries: tuple[str, ...] = ()
    invalid_test_library_entries: tuple[str, ...] = ()
    maven_settings: str | None = None
    maven_repo_local: str | None = None
    classpath_export: str = "auto"


@dataclass(frozen=True, slots=True)
class AppConfig:
    """合并配置文件与环境变量后的全局应用配置"""

    paths: AppPaths
    runtime: RuntimeSettings = field(default_factory=RuntimeSettings)
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)
    java: JavaTrustSettings = field(default_factory=JavaTrustSettings)
    workspace_roots: tuple[Path, ...] = ()
    rules: dict[str, RuleOverride] = field(default_factory=dict)

    @property
    def effective_runtime_dir(self) -> Path:
        """生效的运行时资产目录路径"""
        env_runtime = os.environ.get(ENV_RUNTIME_DIR, "").strip()
        if env_runtime:
            return Path(env_runtime).expanduser()
        if self.runtime.runtime_dir is not None:
            return self.runtime.runtime_dir
        return self.paths.runtime_dir

    @property
    def effective_java_bin(self) -> Path | None:
        """显式指定的 Java 可执行文件路径；未指定时返回 None 交由自动探测"""
        env_java = os.environ.get(ENV_JAVA_BIN, "").strip()
        if env_java:
            return Path(env_java).expanduser()
        return self.runtime.java_bin


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    """从目标项目 .code-quality.toml 或 pyproject.toml 解析的只读项目级覆盖配置"""

    python_version: str | None = None
    file_exclusions: tuple[str, ...] = ()
    test_patterns: tuple[str, ...] = DEFAULT_TEST_PATTERNS
    java: JavaProjectSettings = field(default_factory=JavaProjectSettings)


def _parse_rules_section(raw_rules: Any) -> dict[str, RuleOverride]:
    if not isinstance(raw_rules, dict):
        return {}
    parsed: dict[str, RuleOverride] = {}
    for key, value in raw_rules.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        is_active = _strict_json_bool(value.get("isActive", True), default=True)
        raw_params = value.get("paramValueByKey", {})
        params = (
            {str(k): str(v) for k, v in raw_params.items()} if isinstance(raw_params, dict) else {}
        )
        parsed[key] = RuleOverride(is_active=is_active, params=params)
    return parsed


def _parse_env_workspace_roots() -> list[Path]:
    raw_env = os.environ.get(ENV_WORKSPACE_ROOTS, "").strip()
    if not raw_env:
        return []
    return [Path(part).expanduser() for part in raw_env.split(os.pathsep) if part.strip()]


def _parse_timeout_ms(config_value: Any) -> int:
    env_timeout = os.environ.get(ENV_SLOOP_TIMEOUT_MS, "").strip()
    raw = env_timeout if env_timeout else config_value
    if raw is None:
        return 60000
    try:
        parsed = int(raw)
    except (TypeError, ValueError) as exc:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_INVALID_CONFIG,
            f"无效的 SLOOP 超时配置值: {raw}",
        ) from exc
    return max(1000, parsed)


def _parse_jvm_opts(config_opts: Any) -> tuple[str, ...] | None:
    env_opts = os.environ.get(ENV_JVM_OPTS, "").strip()
    if env_opts:
        return tuple(shlex.split(env_opts))
    if isinstance(config_opts, list) and all(isinstance(x, str) for x in config_opts):
        return tuple(config_opts)
    return None


def _read_config_json(config_file: Path) -> dict[str, Any]:
    if not config_file.is_file():
        return {}
    try:
        loaded = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_INVALID_CONFIG,
            f"无法解析配置文件 {config_file}: {exc}",
        ) from exc
    if not isinstance(loaded, dict):
        raise CodeQualityMcpError(
            ErrorCode.RUNTIME_INVALID_CONFIG,
            f"配置文件顶层必须为 JSON 对象: {config_file}",
        )
    return loaded


def _build_runtime_settings(raw_runtime: Any) -> RuntimeSettings:
    rt_raw = raw_runtime if isinstance(raw_runtime, dict) else {}
    raw_rt_dir = rt_raw.get("dir")
    raw_java = rt_raw.get("javaBin")
    raw_langs = rt_raw.get("enabledLanguages")
    return RuntimeSettings(
        runtime_dir=(
            Path(raw_rt_dir).expanduser() if isinstance(raw_rt_dir, str) and raw_rt_dir else None
        ),
        java_bin=Path(raw_java).expanduser() if isinstance(raw_java, str) and raw_java else None,
        jvm_opts=_parse_jvm_opts(rt_raw.get("jvmOpts")),
        enabled_languages=(
            tuple(str(x).upper() for x in raw_langs) if isinstance(raw_langs, list) else None
        ),
    )


def _build_analysis_settings(raw_analysis: Any) -> AnalysisSettings:
    an_raw = raw_analysis if isinstance(raw_analysis, dict) else {}
    raw_excl = an_raw.get("fileExclusions", [])
    return AnalysisSettings(
        batch_size=max(1, int(an_raw.get("batchSize", 50))),
        rpc_timeout_ms=_parse_timeout_ms(an_raw.get("rpcTimeoutMs")),
        max_file_size_bytes=max(4096, int(an_raw.get("maxFileSizeBytes", 1_048_576))),
        max_scopes=max(1, int(an_raw.get("maxScopes", 8))),
        file_exclusions=tuple(str(x) for x in raw_excl) if isinstance(raw_excl, list) else (),
    )


def _parse_project_permissions(
    raw_rules: Any,
    trusted: tuple[Path, ...],
) -> tuple[TrustedJavaProject, ...]:
    rules_by_path: dict[Path, tuple[bool, bool]] = {}
    if isinstance(raw_rules, dict):
        for raw_key, raw_val in raw_rules.items():
            if not isinstance(raw_key, str) or not raw_key.strip() or not isinstance(raw_val, dict):
                continue
            p_obj = Path(raw_key).expanduser()
            rules_by_path[p_obj] = (
                _strict_json_bool(raw_val.get("allowWrapper"), default=False),
                _strict_json_bool(raw_val.get("allowOnlineClasspathExport"), default=False),
            )
    entries: list[TrustedJavaProject] = []
    for t_path in trusted:
        allow_w, allow_o = rules_by_path.get(t_path, (False, False))
        entries.append(
            TrustedJavaProject(
                path=t_path,
                allow_wrapper=allow_w,
                allow_online_classpath_export=allow_o,
            )
        )
    return tuple(entries)


def _build_java_trust_settings(raw_java: Any) -> JavaTrustSettings:
    jv_raw = raw_java if isinstance(raw_java, dict) else {}
    raw_trusted = jv_raw.get("trustedProjects", [])
    trusted = (
        tuple(Path(x).expanduser() for x in raw_trusted if isinstance(x, str) and x.strip())
        if isinstance(raw_trusted, list)
        else ()
    )
    raw_timeout = jv_raw.get("classpathTimeoutSec", 45)
    try:
        timeout_sec = max(5, int(raw_timeout))
    except (TypeError, ValueError):
        timeout_sec = 45
    return JavaTrustSettings(
        trusted_projects=trusted,
        project_permissions=_parse_project_permissions(jv_raw.get("trustedProjectRules"), trusted),
        allow_wrapper=_strict_json_bool(jv_raw.get("allowWrapper"), default=False),
        allow_online_classpath_export=_strict_json_bool(
            jv_raw.get("allowOnlineClasspathExport"), default=False
        ),
        classpath_timeout_sec=timeout_sec,
    )


_TRUST_POLICY_CACHE: dict[Path, tuple[tuple[int, int] | None, JavaTrustSettings]] = {}


def load_java_trust_policy(config_file: Path) -> JavaTrustSettings:
    """按文件修改时间与大小轻量热读取用户全局 Java 信任授权策略

    每次准备执行外部 Maven 导出前调用，确保用户在其他终端执行
    `trust add` 或 `trust remove` 后对长驻 MCP 会话下一条请求立即生效。

    Args:
        config_file: 用户全局 config.json 文件路径。

    Returns:
        最新的不可变 Java 信任策略对象。
    """
    stat_key: tuple[int, int] | None = None
    try:
        st = config_file.stat()
        stat_key = (st.st_mtime_ns, st.st_size)
    except OSError:
        stat_key = None

    cached = _TRUST_POLICY_CACHE.get(config_file)
    if cached is not None and cached[0] == stat_key:
        return cached[1]

    if stat_key is None:
        policy = JavaTrustSettings()
    else:
        try:
            raw_data = _read_config_json(config_file)
            policy = _build_java_trust_settings(raw_data.get("java"))
        except CodeQualityMcpError:
            policy = JavaTrustSettings()

    _TRUST_POLICY_CACHE[config_file] = (stat_key, policy)
    return policy


def _load_existing_trust_rules_map(raw_rules: Any) -> dict[str, dict[str, bool]]:
    result: dict[str, dict[str, bool]] = {}
    if not isinstance(raw_rules, dict):
        return result
    for raw_key, raw_val in raw_rules.items():
        if not isinstance(raw_key, str) or not raw_key.strip() or not isinstance(raw_val, dict):
            continue
        norm_key = str(Path(raw_key).expanduser().resolve())
        w_flag = _strict_json_bool(raw_val.get("allowWrapper"), default=False)
        o_flag = _strict_json_bool(raw_val.get("allowOnlineClasspathExport"), default=False)
        if w_flag or o_flag:
            result[norm_key] = {
                "allowWrapper": w_flag,
                "allowOnlineClasspathExport": o_flag,
            }
    return result


def _load_existing_trusted_set(existing_raw: Any) -> set[Path]:
    if not isinstance(existing_raw, list):
        return set()
    return {
        Path(entry).expanduser().resolve()
        for entry in existing_raw
        if isinstance(entry, str) and entry.strip()
    }


def _apply_project_trust_rule(
    rules_map: dict[str, dict[str, bool]],
    resolved_add: Path,
    *,
    allow_wrapper: bool | None,
    allow_online_classpath_export: bool | None,
) -> None:
    eff_w = bool(allow_wrapper) if allow_wrapper is not None else False
    eff_o = (
        bool(allow_online_classpath_export) if allow_online_classpath_export is not None else False
    )
    if eff_w or eff_o:
        rules_map[str(resolved_add)] = {
            "allowWrapper": eff_w,
            "allowOnlineClasspathExport": eff_o,
        }
    else:
        rules_map.pop(str(resolved_add), None)


def _apply_trust_mutation_to_section(
    java_sec: dict[str, Any],
    *,
    add_path: Path | None,
    remove_path: Path | None,
    allow_wrapper: bool | None,
    allow_online_classpath_export: bool | None,
) -> None:
    current_set = _load_existing_trusted_set(java_sec.get("trustedProjects", []))
    rules_map = _load_existing_trust_rules_map(java_sec.get("trustedProjectRules"))

    if add_path is not None:
        resolved_add = add_path.expanduser().resolve()
        current_set.add(resolved_add)
        _apply_project_trust_rule(
            rules_map,
            resolved_add,
            allow_wrapper=allow_wrapper,
            allow_online_classpath_export=allow_online_classpath_export,
        )

    if remove_path is not None:
        resolved_rm = remove_path.expanduser().resolve()
        current_set.discard(resolved_rm)
        rules_map.pop(str(resolved_rm), None)

    if add_path is None and remove_path is None:
        if allow_wrapper is not None:
            java_sec["allowWrapper"] = bool(allow_wrapper)
        if allow_online_classpath_export is not None:
            java_sec["allowOnlineClasspathExport"] = bool(allow_online_classpath_export)

    sorted_paths = tuple(sorted(current_set, key=lambda p: p.as_posix()))
    valid_keys = {str(p) for p in sorted_paths}
    pruned_rules = {k: v for k, v in sorted(rules_map.items()) if k in valid_keys}

    java_sec["trustedProjects"] = [str(p) for p in sorted_paths]
    if pruned_rules:
        java_sec["trustedProjectRules"] = pruned_rules
    else:
        java_sec.pop("trustedProjectRules", None)


def _atomic_write_json(config_file: Path, raw_data: dict[str, Any]) -> None:
    config_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = config_file.parent / f".{config_file.name}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        tmp_file.write_text(
            json.dumps(raw_data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        tmp_file.replace(config_file)
    finally:
        tmp_file.unlink(missing_ok=True)


def mutate_trusted_projects(
    config_file: Path,
    *,
    add_path: Path | None = None,
    remove_path: Path | None = None,
    allow_wrapper: bool | None = None,
    allow_online_classpath_export: bool | None = None,
) -> JavaTrustSettings:
    """原子更新全局 config.json 中的 java 信任授权配置

    Wrapper 与在线回退授权严格绑定到对应的 add_path 项目，绝不扩散至其他或后续加入的受信任项目；
    仅当 add_path 与 remove_path 均未传入时，才允许显式修改全局默认开关。

    Args:
        config_file: 用户全局 config.json 路径。
        add_path: 待加入或更新权限的目录路径（写入前解析为规范物理路径）。
        remove_path: 待移出信任列表的目录路径（同时清除该项目绑定的额外执行权限）。
        allow_wrapper: 可选，授权执行项目内 mvnw/mvnw.cmd；传入 add_path 时仅绑定该项目。
        allow_online_classpath_export: 可选，授权离线失败后回退在线导出；
            传入 add_path 时仅绑定该项目。

    Returns:
        更新后的最新不可变 JavaTrustSettings 策略对象。
    """
    raw_data = _read_config_json(config_file)
    java_sec = raw_data.get("java")
    if not isinstance(java_sec, dict):
        java_sec = {}
        raw_data["java"] = java_sec

    _apply_trust_mutation_to_section(
        java_sec,
        add_path=add_path,
        remove_path=remove_path,
        allow_wrapper=allow_wrapper,
        allow_online_classpath_export=allow_online_classpath_export,
    )
    _atomic_write_json(config_file, raw_data)
    _TRUST_POLICY_CACHE.pop(config_file, None)
    return load_java_trust_policy(config_file)


def load_app_config(paths: AppPaths | None = None) -> AppConfig:
    """读取全局配置文件并叠加环境变量覆盖

    配置文件不存在时返回默认配置；JSON 语法或字段结构非法时抛出明确错误。

    Args:
        paths: 可选的应用标准路径集合；未传入时按当前平台自动解析。

    Returns:
        合并环境变量后的不可变应用配置对象。

    Raises:
        CodeQualityMcpError: 当配置文件存在但无法解析为合法 JSON 对象时抛出。
    """
    resolved_paths = paths or resolve_app_paths()
    raw_data = _read_config_json(resolved_paths.config_file)

    env_roots = _parse_env_workspace_roots()
    cfg_roots_raw = raw_data.get("workspaceRoots", [])
    cfg_roots = (
        [Path(str(x)).expanduser() for x in cfg_roots_raw if str(x).strip()]
        if isinstance(cfg_roots_raw, list)
        else []
    )

    return AppConfig(
        paths=resolved_paths,
        runtime=_build_runtime_settings(raw_data.get("runtime")),
        analysis=_build_analysis_settings(raw_data.get("analysis")),
        java=_build_java_trust_settings(raw_data.get("java")),
        workspace_roots=tuple(env_roots or cfg_roots),
        rules=_parse_rules_section(raw_data.get("rules")),
    )


def _parse_major_minor_version(spec: str) -> str | None:
    cleaned = "".join(ch if (ch.isdigit() or ch == ".") else " " for ch in spec)
    for token in cleaned.split():
        parts = token.split(".")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            return f"{parts[0]}.{parts[1]}"
    return None


def _extract_python_version(data: dict[str, Any], cq_section: dict[str, Any]) -> str | None:
    explicit_py = cq_section.get("python_version")
    if isinstance(explicit_py, str) and explicit_py.strip():
        return explicit_py.strip()

    proj_section = data.get("project")
    req_py = proj_section.get("requires-python") if isinstance(proj_section, dict) else None
    if isinstance(req_py, str):
        return _parse_major_minor_version(req_py)
    return None


def _str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(x).strip() for x in raw if isinstance(x, str) and x.strip())


def _opt_str(raw: Any) -> str | None:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _parse_path_list_strict(raw: Any, field_name: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """严格解析路径字符串数组，保留全部非法类型或空条目供上层拒绝升档"""
    if raw is None:
        return (), ()
    if not isinstance(raw, list):
        return (), (f"{field_name}(必须为字符串数组)",)
    valid: list[str] = []
    invalid: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            valid.append(item.strip())
        else:
            invalid.append(f"{field_name}[{item!r}]")
    return tuple(valid), tuple(invalid)


def _parse_java_project_settings(raw_java: Any) -> JavaProjectSettings:
    sec = raw_java if isinstance(raw_java, dict) else {}
    raw_export = str(sec.get("classpath_export", "auto")).strip().lower()
    export_mode = raw_export if raw_export in {"auto", "offline_only", "disabled"} else "auto"

    bins, bad_bins = _parse_path_list_strict(sec.get("binaries"), "binaries")
    tbins, bad_tbins = _parse_path_list_strict(sec.get("test_binaries"), "test_binaries")
    libs, bad_libs = _parse_path_list_strict(sec.get("libraries"), "libraries")
    elibs, bad_elibs = _parse_path_list_strict(sec.get("extra_libraries"), "extra_libraries")
    tlibs, bad_tlibs = _parse_path_list_strict(sec.get("test_libraries"), "test_libraries")
    etlibs, bad_etlibs = _parse_path_list_strict(
        sec.get("extra_test_libraries"), "extra_test_libraries"
    )
    return JavaProjectSettings(
        source_version=_opt_str(sec.get("source_version")),
        jdk_home=_opt_str(sec.get("jdk_home")),
        binaries=bins,
        test_binaries=tbins,
        libraries=libs,
        test_libraries=tlibs,
        extra_libraries=elibs,
        extra_test_libraries=etlibs,
        invalid_binary_entries=bad_bins,
        invalid_test_binary_entries=bad_tbins,
        invalid_library_entries=(*bad_libs, *bad_elibs),
        invalid_test_library_entries=(*bad_tlibs, *bad_etlibs),
        maven_settings=_opt_str(sec.get("maven_settings")),
        maven_repo_local=_opt_str(sec.get("maven_repo_local")),
        classpath_export=export_mode,
    )


def _read_toml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def load_project_config(project_root: Path) -> ProjectConfig:
    """从目标项目根目录的 .code-quality.toml 与 pyproject.toml 提取只读分析配置

    配置优先级为 .code-quality.toml > pyproject.toml [tool.code-quality-mcp] > 默认值。
    项目内配置文件只允许声明只读元数据与路径提示，绝不授予执行构建命令的信任权限。

    Args:
        project_root: 目标项目根目录。

    Returns:
        解析得到的项目级配置对象；文件缺失或解析失败时安全降级为默认配置。
    """
    py_data = _read_toml_dict(project_root / "pyproject.toml")
    tool_section = py_data.get("tool")
    raw_cq = tool_section.get("code-quality-mcp") if isinstance(tool_section, dict) else None
    cq_section = raw_cq if isinstance(raw_cq, dict) else {}

    cq_data = _read_toml_dict(project_root / PROJECT_CONFIG_FILENAME)
    raw_cq_proj = cq_data.get("project")
    cq_proj: dict[str, Any] = raw_cq_proj if isinstance(raw_cq_proj, dict) else {}
    raw_cq_java = cq_data.get("java")
    cq_java: dict[str, Any] = raw_cq_java if isinstance(raw_cq_java, dict) else {}

    py_excl = _str_tuple(cq_section.get("file_exclusions"))
    cq_excl = _str_tuple(cq_proj.get("file_exclusions"))
    exclusions = tuple(dict.fromkeys((*py_excl, *cq_excl)))

    cq_tests = _str_tuple(cq_proj.get("test_patterns"))
    py_tests = _str_tuple(cq_section.get("test_patterns"))
    if cq_tests:
        test_patterns = tuple(dict.fromkeys((*DEFAULT_TEST_PATTERNS, *cq_tests)))
    elif py_tests:
        test_patterns = py_tests
    else:
        test_patterns = DEFAULT_TEST_PATTERNS

    return ProjectConfig(
        python_version=_extract_python_version(py_data, cq_section),
        file_exclusions=exclusions,
        test_patterns=test_patterns,
        java=_parse_java_project_settings(cq_java or cq_section.get("java")),
    )
