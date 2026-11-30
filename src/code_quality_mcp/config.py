"""全局与项目级配置加载、标准目录定位及环境变量合并模块

使用 platformdirs 将所有持久化配置、运行时资产与临时缓存收拢在操作系统规范目录内，
严禁在用户主目录根部创建任何隐藏点目录。
"""

from __future__ import annotations

import json
import os
import shlex
import tomllib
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

DEFAULT_TEST_PATTERNS: tuple[str, ...] = (
    "tests/**",
    "test/**",
    "**/tests/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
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


@dataclass(frozen=True, slots=True)
class AppConfig:
    """合并配置文件与环境变量后的全局应用配置"""

    paths: AppPaths
    runtime: RuntimeSettings = field(default_factory=RuntimeSettings)
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)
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
    """从目标项目 pyproject.toml 解析的只读项目级覆盖配置"""

    python_version: str | None = None
    file_exclusions: tuple[str, ...] = ()
    test_patterns: tuple[str, ...] = DEFAULT_TEST_PATTERNS


def _parse_rules_section(raw_rules: Any) -> dict[str, RuleOverride]:
    if not isinstance(raw_rules, dict):
        return {}
    parsed: dict[str, RuleOverride] = {}
    for key, value in raw_rules.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        is_active = bool(value.get("isActive", True))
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


def load_project_config(project_root: Path) -> ProjectConfig:
    """从目标项目根目录的 pyproject.toml 提取只读分析配置

    支持自动推断 project.requires-python 的最小 Python 主次版本，
    并读取可选的 [tool.code-quality-mcp] 覆盖项。

    Args:
        project_root: 目标项目根目录。

    Returns:
        解析得到的项目级配置对象；文件缺失或解析失败时安全降级为默认配置。
    """
    pyproject_path = project_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return ProjectConfig()

    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return ProjectConfig()

    tool_section = data.get("tool")
    raw_cq = tool_section.get("code-quality-mcp") if isinstance(tool_section, dict) else None
    cq_section = raw_cq if isinstance(raw_cq, dict) else {}

    raw_excl = cq_section.get("file_exclusions")
    exclusions = tuple(str(x) for x in raw_excl) if isinstance(raw_excl, list) else ()

    raw_tests = cq_section.get("test_patterns")
    test_patterns = (
        tuple(str(x) for x in raw_tests)
        if isinstance(raw_tests, list) and raw_tests
        else DEFAULT_TEST_PATTERNS
    )

    return ProjectConfig(
        python_version=_extract_python_version(data, cq_section),
        file_exclusions=exclusions,
        test_patterns=test_patterns,
    )
