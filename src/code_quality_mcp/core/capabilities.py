"""统一三层语言能力契约与缺失能力诊断模块

显式区分“工具认识的语言”“运行时已安装插件语言”“配置实际生效语言”三层边界，
供状态查询、诊断体检、文件采集、多后端编排与架构预检共享，杜绝各入口判断口径分歧。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_quality_mcp.config import AppConfig
from code_quality_mcp.runtime.assets import (
    PLUGIN_KEY_TO_EXTENSIONS,
    PLUGIN_KEY_TO_FILENAMES,
    ResolvedRuntimeAssets,
)

KNOWN_PRIMARY_LANGUAGES: frozenset[str] = frozenset({"PYTHON", "JAVA"})
KNOWN_LANGUAGES: frozenset[str] = frozenset({"PYTHON", "JAVA", "SECRETS"})

_LANGUAGE_TO_EXTENSIONS: dict[str, frozenset[str]] = {
    "PYTHON": PLUGIN_KEY_TO_EXTENSIONS["python"],
    "JAVA": PLUGIN_KEY_TO_EXTENSIONS["java"],
    "SECRETS": PLUGIN_KEY_TO_EXTENSIONS["text"],
    "JS": frozenset({".js", ".jsx", ".mjs", ".cjs"}),
    "TS": frozenset({".ts", ".tsx"}),
    "YAML": frozenset({".yml", ".yaml"}),
    "JSON": frozenset({".json"}),
    "XML": frozenset({".xml"}),
    "HTML": frozenset({".html", ".htm"}),
    "GO": frozenset({".go"}),
    "DOCKER": frozenset(),
    "TERRAFORM": frozenset({".tf", ".tfvars"}),
}

_LANGUAGE_TO_FILENAMES: dict[str, frozenset[str]] = {
    "SECRETS": PLUGIN_KEY_TO_FILENAMES["text"],
    "DOCKER": PLUGIN_KEY_TO_FILENAMES["iac"],
}

_PRIMARY_SUFFIX_TO_LANGUAGE: dict[str, str] = {
    ".py": "PYTHON",
    ".pyi": "PYTHON",
    ".java": "JAVA",
}

KNOWN_EXTENSIONS: frozenset[str] = frozenset().union(
    PLUGIN_KEY_TO_EXTENSIONS["python"],
    PLUGIN_KEY_TO_EXTENSIONS["java"],
    PLUGIN_KEY_TO_EXTENSIONS["text"],
)
KNOWN_FILENAMES: frozenset[str] = frozenset(PLUGIN_KEY_TO_FILENAMES["text"])


@dataclass(frozen=True, slots=True)
class MissingCapabilityItem:
    """单种源码语言在当前 Sonar 引擎下不可用的结构化归因"""

    language: str
    reason: str
    skipped_file_count: int
    hint: str

    def to_dict(self) -> dict[str, Any]:
        """序列化为对外 JSON 字典"""
        return {
            "language": self.language,
            "reason": self.reason,
            "skippedFileCount": self.skipped_file_count,
            "hint": self.hint,
        }


@dataclass(frozen=True, slots=True)
class CapabilitySnapshot:
    """全系统共享的三层语言与扩展名能力快照"""

    known_languages: frozenset[str]
    installed_languages: frozenset[str]
    effective_sonar_languages: frozenset[str]
    disabled_installed_languages: frozenset[str]
    missing_known_languages: frozenset[str]
    known_extensions: frozenset[str]
    effective_sonar_extensions: frozenset[str]
    known_filenames: frozenset[str]
    effective_sonar_filenames: frozenset[str]
    runtime_ready: bool

    def is_primary_language_enabled_in_sonar(self, language: str) -> bool:
        """判断指定主语言（PYTHON / JAVA）当前是否已安装且在配置中启用"""
        return self.runtime_ready and language.upper() in self.effective_sonar_languages

    def missing_reason_for_language(self, language: str) -> tuple[str, str]:
        """返回指定语言在 Sonar 中不可用的原因标识与可执行修复提示"""
        lang = language.upper()
        if not self.runtime_ready:
            return (
                "runtime_not_installed",
                "本地 Sonar 运行时未就绪，请先执行 'code-quality-mcp runtime install'",
            )
        if lang in self.disabled_installed_languages:
            return (
                "language_disabled_by_config",
                f"运行时已安装 {lang} 插件，但当前配置 runtime.enabledLanguages 禁用了 {lang}",
            )
        return (
            "plugin_not_installed",
            f"当前运行时缺少 {lang} 分析插件，请执行 'code-quality-mcp runtime install' 补装",
        )


def _extensions_for_languages(languages: frozenset[str]) -> frozenset[str]:
    exts: set[str] = set()
    for lang in languages:
        exts.update(_LANGUAGE_TO_EXTENSIONS.get(lang, frozenset()))
    return frozenset(exts)


def _filenames_for_languages(languages: frozenset[str]) -> frozenset[str]:
    names: set[str] = set()
    for lang in languages:
        names.update(_LANGUAGE_TO_FILENAMES.get(lang, frozenset()))
    return frozenset(names)


def build_capability_snapshot(
    config: AppConfig,
    assets: ResolvedRuntimeAssets | None,
) -> CapabilitySnapshot:
    """基于应用配置与当前运行时资产构建三层能力快照

    当 config.runtime.enabled_languages 为 None 时，表示全部已安装语言均生效；
    显式传入列表时取已安装语言集合与配置列表的交集。

    Args:
        config: 当前应用全局配置对象。
        assets: 已解析的运行时资产；运行时未就绪时传 None。

    Returns:
        反映认识、已安装与实际生效三层能力的不可变快照。
    """
    if assets is None:
        return CapabilitySnapshot(
            known_languages=KNOWN_LANGUAGES,
            installed_languages=frozenset(),
            effective_sonar_languages=frozenset(),
            disabled_installed_languages=frozenset(),
            missing_known_languages=KNOWN_LANGUAGES,
            known_extensions=KNOWN_EXTENSIONS,
            effective_sonar_extensions=frozenset(),
            known_filenames=KNOWN_FILENAMES,
            effective_sonar_filenames=frozenset(),
            runtime_ready=False,
        )

    installed = frozenset(assets.enabled_languages)
    configured = config.runtime.enabled_languages
    if configured is None:
        effective = installed
    else:
        configured_upper = frozenset(lang.upper() for lang in configured if lang.strip())
        effective = installed & configured_upper

    disabled = installed - effective
    missing_known = KNOWN_LANGUAGES - installed

    known_exts = set(KNOWN_EXTENSIONS)
    known_names = set(KNOWN_FILENAMES)
    for plugin in assets.plugins:
        known_exts.update(PLUGIN_KEY_TO_EXTENSIONS.get(plugin.plugin_key, frozenset()))
        known_names.update(PLUGIN_KEY_TO_FILENAMES.get(plugin.plugin_key, frozenset()))

    # SECRETS 文本插件覆盖多后缀配置文件，但不能替代缺失/禁用的主语言规则（PYTHON/JAVA）
    effective_exts = set(_extensions_for_languages(effective))
    for primary_ext, primary_lang in _PRIMARY_SUFFIX_TO_LANGUAGE.items():
        if primary_lang not in effective:
            effective_exts.discard(primary_ext)

    return CapabilitySnapshot(
        known_languages=KNOWN_LANGUAGES | installed,
        installed_languages=installed,
        effective_sonar_languages=effective,
        disabled_installed_languages=disabled,
        missing_known_languages=missing_known,
        known_extensions=frozenset(known_exts),
        effective_sonar_extensions=frozenset(effective_exts),
        known_filenames=frozenset(known_names),
        effective_sonar_filenames=_filenames_for_languages(effective),
        runtime_ready=True,
    )


def partition_sonar_files_by_capability(
    file_paths: Sequence[Path],
    snapshot: CapabilitySnapshot,
) -> tuple[list[Path], tuple[MissingCapabilityItem, ...]]:
    """按实际生效的 Sonar 能力将文件列表拆分为可分析文件与缺失能力项

    对于 Python/Java 主源码文件，若对应主语言插件未安装或在配置中禁用，
    不将其悄悄静默降级为纯文本扫描或 0 文件成功，而是显式归入 missing_items。

    Args:
        file_paths: 已校验合法的目标文件路径序列。
        snapshot: 当前三层能力快照。

    Returns:
        二元组 (可交给 Sonar 分析的文件列表, 缺失能力诊断项元组)。
    """
    runnable: list[Path] = []
    skipped_by_lang: dict[str, int] = {}

    for path in file_paths:
        suffix = path.suffix.lower()
        primary_lang = _PRIMARY_SUFFIX_TO_LANGUAGE.get(suffix)
        if primary_lang is not None:
            if snapshot.is_primary_language_enabled_in_sonar(primary_lang):
                runnable.append(path)
            else:
                skipped_by_lang[primary_lang] = skipped_by_lang.get(primary_lang, 0) + 1
            continue

        if (
            suffix in snapshot.effective_sonar_extensions
            or path.name in snapshot.effective_sonar_filenames
            or (path.name.startswith(".env") and ".env" in snapshot.effective_sonar_filenames)
        ):
            runnable.append(path)
        elif (
            suffix in snapshot.known_extensions
            or path.name in snapshot.known_filenames
            or path.name.startswith(".env")
        ):
            skipped_by_lang["SECRETS"] = skipped_by_lang.get("SECRETS", 0) + 1

    missing_items: list[MissingCapabilityItem] = []
    for lang in sorted(skipped_by_lang):
        reason, hint = snapshot.missing_reason_for_language(lang)
        missing_items.append(
            MissingCapabilityItem(
                language=lang,
                reason=reason,
                skipped_file_count=skipped_by_lang[lang],
                hint=hint,
            )
        )

    return runnable, tuple(missing_items)


def language_list_for_status(
    snapshot: CapabilitySnapshot,
) -> dict[str, list[str]]:
    """构造同时兼容旧 enabledLanguages 字段与三层能力字段的状态片段"""
    effective_sorted = sorted(snapshot.effective_sonar_languages)
    return {
        "enabledLanguages": effective_sorted,
        "installedLanguages": sorted(snapshot.installed_languages),
        "effectiveEnabledLanguages": effective_sorted,
        "disabledInstalledLanguages": sorted(snapshot.disabled_installed_languages),
    }
