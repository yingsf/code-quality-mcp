"""通用 Java（Maven / Gradle）构建上下文推导、用户信任边界校验与按模块隔离 classpath 导出

默认严格保持只读：未信任仓库绝不执行任何项目构建命令或仓库脚本，仅执行静态构建文件解析、
已有编译产物发现与有效磁盘缓存读取；用户通过全局配置授权后，方可在锁外按模块独立离线导出
Maven 依赖，并对构建指纹、全部依赖路径与目标字节码新鲜度实施严格验证。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tree_sitter_java as tsjava
from tree_sitter import Language, Node, Parser

from code_quality_mcp.config import (
    ENV_MAVEN_SETTINGS,
    AppConfig,
    JavaTrustSettings,
    ProjectConfig,
    TrustedJavaProject,
    load_java_trust_policy,
    load_project_config,
)
from code_quality_mcp.core.path_utils import (
    ensure_within_root,
    is_subpath,
    is_test_file,
    resolve_clean_path,
)
from code_quality_mcp.errors import CodeQualityMcpError
from code_quality_mcp.runtime.assets import probe_java_version

DEFAULT_JAVA_SOURCE = "17"
DEFAULT_DEP_PLUGIN_VERSION = "3.6.1"
POM_XML_NAME = "pom.xml"
_JSON_GLOB = "*.json"
_GRADLE_AGGREGATOR_MARKERS: tuple[str, ...] = ("settings.gradle.kts", "settings.gradle")
_GRADLE_MARKERS: tuple[str, ...] = (
    "build.gradle",
    "build.gradle.kts",
    *_GRADLE_AGGREGATOR_MARKERS,
)
NEGATIVE_CACHE_TTL_SEC = 600.0
POSITIVE_CACHE_TTL_SEC = 86400.0 * 7
MIN_VALID_JDK_MAJOR = 8

_JAVA_TS_LANGUAGE = Language(tsjava.language())
_TOP_LEVEL_TYPE_NODES: frozenset[str] = frozenset(
    {
        "class_declaration",
        "interface_declaration",
        "enum_declaration",
        "record_declaration",
        "annotation_type_declaration",
    }
)
_GRADLE_SOURCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"JavaLanguageVersion\.of\(\s*(\d+)\s*\)"),
    re.compile(r"jvmToolchain\(\s*(\d+)\s*\)"),
    re.compile(r"sourceCompatibility\s*=\s*['\"]?(?:1\.)?(\d+)['\"]?"),
    re.compile(r"JavaVersion\.VERSION_(?:1_)?(\d+)"),
)
_MVN_SETTINGS_FLAG_RE = re.compile(r"""(?:-s|--settings)\s+['"]?([^\s'"]+)['"]?""")
_SYSTEM_REJECT_PATHS: frozenset[str] = frozenset({"/", "/usr", "/usr/local", "/bin", "/sbin"})

_MODULE_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


@dataclass(frozen=True, slots=True)
class _MavenDependencyDecl:
    group_id: str
    artifact_id: str
    version: str | None
    scope: str | None
    optional: bool
    exclusions: frozenset[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class _ManagedDepEntry:
    version: str | None = None
    scope: str | None = None
    exclusions: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True, slots=True)
class _ParsedMavenModule:
    rel_path: str
    module_dir: Path
    pom_path: Path
    group_id: str
    artifact_id: str
    version: str
    packaging: str
    java_source: str | None
    has_parent: bool
    parent_group_id: str | None
    parent_artifact_id: str | None
    parent_version: str | None
    parent_rel_path: str | None
    properties: dict[str, str]
    managed_deps: dict[tuple[str, str], _ManagedDepEntry]
    dependencies: tuple[_MavenDependencyDecl, ...]


@dataclass(frozen=True, slots=True)
class _ConfiguredPathsResult:
    valid_paths: tuple[Path, ...]
    invalid_entries: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class JavaBytecodeFreshness:
    """目标源码与对应字节码的逐文件新鲜度核验结果"""

    checked_count: int = 0
    stale_files: tuple[str, ...] = ()
    uncertain_files: tuple[str, ...] = ()

    @property
    def is_clean(self) -> bool:
        """全部目标文件均映射到新鲜字节码且无缺失或过时"""
        return self.checked_count > 0 and not self.stale_files and not self.uncertain_files


@dataclass(frozen=True, slots=True)
class JavaModuleContext:
    """单个 Maven/Gradle 模块的编译产物、依赖与状态快照"""

    module_rel_path: str
    module_dir: Path
    pom_path: Path | None
    packaging: str
    java_source: str
    main_binaries: tuple[Path, ...] = ()
    sibling_binaries: tuple[Path, ...] = ()
    extra_binaries: tuple[Path, ...] = ()
    test_binaries: tuple[Path, ...] = ()
    sibling_test_binaries: tuple[Path, ...] = ()
    extra_test_binaries: tuple[Path, ...] = ()
    compile_libraries: tuple[Path, ...] = ()
    test_libraries: tuple[Path, ...] = ()
    dependencies_status: str = "unknown"
    test_dependencies_status: str = "unknown"
    classpath_cache_hit: bool = False
    classpath_error: str | None = None

    def effective_main_binaries(self) -> tuple[Path, ...]:
        """返回本模块、经作用域核验的兄弟模块及补充主字节码目录（供 SLOOP 语义参考）"""
        return tuple(
            dict.fromkeys((*self.main_binaries, *self.sibling_binaries, *self.extra_binaries))
        )

    def effective_test_binaries(self) -> tuple[Path, ...]:
        """返回测试分析使用的测试字节码目录"""
        return tuple(
            dict.fromkeys(
                (*self.test_binaries, *self.sibling_test_binaries, *self.extra_test_binaries)
            )
        )

    def to_sonar_properties(self, jdk_home: Path | None) -> dict[str, str]:
        """构造传递给 SLOOP 的标准 sonar.java.* 分析属性字典"""
        props: dict[str, str] = {"sonar.java.source": self.java_source}
        if jdk_home is not None:
            props["sonar.java.jdkHome"] = str(jdk_home)
        main_bins = self.effective_main_binaries()
        if main_bins:
            props["sonar.java.binaries"] = ",".join(str(p) for p in main_bins)
        test_bins = self.effective_test_binaries()
        if test_bins:
            props["sonar.java.test.binaries"] = ",".join(str(p) for p in test_bins)
        if self.compile_libraries:
            props["sonar.java.libraries"] = ",".join(str(p) for p in self.compile_libraries)
        merged_test_libs = tuple(
            dict.fromkeys((*main_bins, *self.compile_libraries, *self.test_libraries))
        )
        if merged_test_libs and (test_bins or self.test_libraries):
            props["sonar.java.test.libraries"] = ",".join(str(p) for p in merged_test_libs)
        return props


@dataclass(frozen=True, slots=True)
class JavaProjectContext:
    """整个 Java 项目在单次分析中的构建上下文、信任状态与模块映射"""

    build_tool: str
    build_root: Path
    is_trusted: bool
    jdk_home: Path | None
    jdk_major: int | None
    jdk_source: str
    jdk_version_mismatch: bool
    maven_settings_source: str | None
    modules: dict[str, JavaModuleContext]
    file_to_module: dict[Path, str] = field(default_factory=dict)
    file_is_test: dict[Path, bool] = field(default_factory=dict)
    effective_test_patterns: tuple[str, ...] = ()
    freshness: JavaBytecodeFreshness = field(default_factory=JavaBytecodeFreshness)
    build_discovery_error: str | None = None

    def is_test_target(self, file_path: Path) -> bool:
        """返回指定源文件在本构建上下文中的统一生产/测试判定结果"""
        resolved = resolve_clean_path(file_path)
        if resolved in self.file_is_test:
            return self.file_is_test[resolved]
        return is_test_file(resolved, self.build_root, self.effective_test_patterns)

    def module_for_file(self, file_path: Path) -> JavaModuleContext:
        """按已解析映射返回指定源文件归属的模块上下文"""
        resolved = resolve_clean_path(file_path)
        key = self.file_to_module.get(resolved)
        if key is not None and key in self.modules:
            return self.modules[key]
        first = next(iter(self.modules.values()), None)
        if first is not None:
            return first
        return JavaModuleContext(
            module_rel_path=".",
            module_dir=self.build_root,
            pom_path=None,
            packaging="unknown",
            java_source=DEFAULT_JAVA_SOURCE,
        )


def _get_module_lock(build_root: Path, module_rel: str) -> asyncio.Lock:
    key = (str(build_root), module_rel)
    lock = _MODULE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _MODULE_LOCKS[key] = lock
    return lock


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_child(elem: ET.Element, name: str) -> ET.Element | None:
    for child in elem:
        if _strip_ns(child.tag) == name:
            return child
    return None


def _child_text(elem: ET.Element, name: str) -> str | None:
    node = _find_child(elem, name)
    if node is not None and node.text and node.text.strip():
        return node.text.strip()
    return None


def _normalize_java_major(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned.startswith("1.") and cleaned[2:].isdigit():
        return cleaned[2:]
    match = re.match(r"^(\d+)", cleaned)
    return match.group(1) if match else None


def _extract_compiler_plugin_version(root: ET.Element) -> str | None:
    build = _find_child(root, "build")
    if build is None:
        return None
    plugins = _find_child(build, "plugins")
    if plugins is None:
        return None
    for plug in plugins:
        if _strip_ns(plug.tag) != "plugin":
            continue
        if _child_text(plug, "artifactId") != "maven-compiler-plugin":
            continue
        cfg = _find_child(plug, "configuration")
        if cfg is None:
            continue
        for key in ("release", "source", "target"):
            ver = _normalize_java_major(_child_text(cfg, key))
            if ver:
                return ver
    return None


def _extract_pom_java_version(root: ET.Element) -> str | None:
    props = _find_child(root, "properties")
    if props is not None:
        for key in ("maven.compiler.release", "maven.compiler.source", "java.version"):
            ver = _normalize_java_major(_child_text(props, key))
            if ver:
                return ver
    return _extract_compiler_plugin_version(root)


def _parse_dep_exclusions(dep: ET.Element) -> frozenset[tuple[str, str]]:
    excl_el = _find_child(dep, "exclusions")
    if excl_el is None:
        return frozenset()
    exclusions: set[tuple[str, str]] = set()
    for ex in excl_el:
        if _strip_ns(ex.tag) != "exclusion":
            continue
        ex_g = _child_text(ex, "groupId")
        ex_a = _child_text(ex, "artifactId")
        if ex_g and ex_a:
            exclusions.add((ex_g, ex_a))
    return frozenset(exclusions)


def _parse_pom_dependencies(root: ET.Element) -> tuple[_MavenDependencyDecl, ...]:
    deps_el = _find_child(root, "dependencies")
    if deps_el is None:
        return ()
    items: list[_MavenDependencyDecl] = []
    for dep in deps_el:
        if _strip_ns(dep.tag) != "dependency":
            continue
        grp = _child_text(dep, "groupId")
        art = _child_text(dep, "artifactId")
        if not grp or not art:
            continue
        raw_scope = _child_text(dep, "scope")
        items.append(
            _MavenDependencyDecl(
                group_id=grp,
                artifact_id=art,
                version=_child_text(dep, "version"),
                scope=raw_scope.lower() if raw_scope else None,
                optional=(_child_text(dep, "optional") or "false").lower() == "true",
                exclusions=_parse_dep_exclusions(dep),
            )
        )
    return tuple(items)


def _extract_pom_submodules(root: ET.Element) -> list[str]:
    mods_el = _find_child(root, "modules")
    if mods_el is None:
        return []
    return [
        mod.text.strip()
        for mod in mods_el
        if _strip_ns(mod.tag) == "module" and mod.text and mod.text.strip()
    ]


def _parse_pom_properties(root: ET.Element) -> dict[str, str]:
    props_el = _find_child(root, "properties")
    if props_el is None:
        return {}
    result: dict[str, str] = {}
    for child in props_el:
        key = _strip_ns(child.tag)
        if key and child.text is not None and child.text.strip():
            result[key] = child.text.strip()
    return result


def _parse_pom_dep_management(root: ET.Element) -> dict[tuple[str, str], _ManagedDepEntry]:
    dm_el = _find_child(root, "dependencyManagement")
    if dm_el is None:
        return {}
    deps_el = _find_child(dm_el, "dependencies")
    if deps_el is None:
        return {}
    managed: dict[tuple[str, str], _ManagedDepEntry] = {}
    for dep in deps_el:
        if _strip_ns(dep.tag) != "dependency":
            continue
        grp = _child_text(dep, "groupId")
        art = _child_text(dep, "artifactId")
        if not grp or not art:
            continue
        raw_scope = _child_text(dep, "scope")
        managed[(grp, art)] = _ManagedDepEntry(
            version=_child_text(dep, "version"),
            scope=raw_scope.lower() if raw_scope else None,
            exclusions=_parse_dep_exclusions(dep),
        )
    return managed


def _extract_parent_rel_path(parent_el: ET.Element | None) -> str | None:
    if parent_el is None:
        return None
    rel_node = _find_child(parent_el, "relativePath")
    if rel_node is None:
        return None
    return (rel_node.text or "").strip()


def _parse_single_pom(
    pom_path: Path, build_root: Path
) -> tuple[_ParsedMavenModule, list[str]] | None:
    try:
        root = ET.fromstring(pom_path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ET.ParseError):
        return None

    parent_el = _find_child(root, "parent")
    parent_group = _child_text(parent_el, "groupId") if parent_el is not None else None
    parent_artifact = _child_text(parent_el, "artifactId") if parent_el is not None else None
    parent_ver = _child_text(parent_el, "version") if parent_el is not None else None
    parent_rel = _extract_parent_rel_path(parent_el)

    mod_dir = resolve_clean_path(pom_path.parent)
    try:
        rel = mod_dir.relative_to(build_root).as_posix() if mod_dir != build_root else "."
    except ValueError:
        rel = mod_dir.name
    parsed = _ParsedMavenModule(
        rel_path=rel,
        module_dir=mod_dir,
        pom_path=resolve_clean_path(pom_path),
        group_id=_child_text(root, "groupId") or parent_group or "",
        artifact_id=_child_text(root, "artifactId") or pom_path.parent.name,
        version=_child_text(root, "version") or parent_ver or "",
        packaging=(_child_text(root, "packaging") or "jar").lower(),
        java_source=_extract_pom_java_version(root),
        has_parent=parent_el is not None,
        parent_group_id=parent_group,
        parent_artifact_id=parent_artifact,
        parent_version=parent_ver,
        parent_rel_path=parent_rel,
        properties=_parse_pom_properties(root),
        managed_deps=_parse_pom_dep_management(root),
        dependencies=_parse_pom_dependencies(root),
    )
    return parsed, _extract_pom_submodules(root)


def _pom_matches_parent_coords(
    candidate: _ParsedMavenModule,
    child: _ParsedMavenModule,
) -> bool:
    """校验候选本地父 POM 的 GAV 坐标是否严格匹配子模块 <parent> 声明"""
    if not child.parent_group_id or not child.parent_artifact_id:
        return False
    if candidate.group_id != child.parent_group_id:
        return False
    if candidate.artifact_id != child.parent_artifact_id:
        return False
    if child.parent_version:
        if not candidate.version:
            return False
        if candidate.version != child.parent_version:
            return False
    return True


def _load_candidate_pom_model(
    pom_path: Path,
    build_root: Path,
    by_pom: dict[Path, _ParsedMavenModule],
) -> _ParsedMavenModule | None:
    resolved = resolve_clean_path(pom_path)
    existing = by_pom.get(resolved)
    if existing is not None:
        return existing
    parsed = _parse_single_pom(resolved, build_root)
    return parsed[0] if parsed is not None else None


def _is_valid_parent_candidate(
    cand: _ParsedMavenModule | None,
    curr: _ParsedMavenModule,
) -> bool:
    return (
        cand is not None
        and cand.pom_path != curr.pom_path
        and _pom_matches_parent_coords(cand, curr)
    )


def _resolve_parent_by_relative_path(
    curr: _ParsedMavenModule,
    build_root: Path,
    by_pom: dict[Path, _ParsedMavenModule],
) -> _ParsedMavenModule | None:
    rel_hint = f"../{POM_XML_NAME}" if curr.parent_rel_path is None else curr.parent_rel_path
    if not rel_hint:
        return None
    cand = curr.module_dir / rel_hint
    if cand.is_dir():
        cand = cand / POM_XML_NAME
    if not cand.is_file():
        return None
    cand_mod = _load_candidate_pom_model(cand, build_root, by_pom)
    return cand_mod if _is_valid_parent_candidate(cand_mod, curr) else None


def _resolve_next_parent_model(
    curr: _ParsedMavenModule,
    build_root: Path,
    by_pom: dict[Path, _ParsedMavenModule],
    by_ga: dict[tuple[str, str], _ParsedMavenModule],
) -> _ParsedMavenModule | None:
    """按 GAV 坐标核验查找当前模块的直接本地父 POM（优先 relativePath，失配时回退 reactor）"""
    if not curr.has_parent:
        return None

    by_rel = _resolve_parent_by_relative_path(curr, build_root, by_pom)
    if by_rel is not None:
        return by_rel

    if not (curr.parent_group_id and curr.parent_artifact_id):
        return None
    match = by_ga.get((curr.parent_group_id, curr.parent_artifact_id))
    return match if _is_valid_parent_candidate(match, curr) else None


def _collect_parent_pom_models(
    mod: _ParsedMavenModule,
    build_root: Path,
    all_modules: dict[str, _ParsedMavenModule],
) -> list[_ParsedMavenModule]:
    """沿已验证 GAV 的 <parent> 链收集从当前模块到顶层本地父 POM 的完整有序模型列表"""
    by_pom = {m.pom_path: m for m in all_modules.values()}
    by_ga = {(m.group_id, m.artifact_id): m for m in all_modules.values() if m.group_id}

    chain: list[_ParsedMavenModule] = [mod]
    visited: set[Path] = {mod.pom_path}
    curr = mod

    for _ in range(10):
        parent_mod = _resolve_next_parent_model(curr, build_root, by_pom, by_ga)
        if parent_mod is None or parent_mod.pom_path in visited:
            break
        visited.add(parent_mod.pom_path)
        chain.append(parent_mod)
        curr = parent_mod
    return chain


def _resolve_inherited_java_source(
    mod: _ParsedMavenModule,
    build_root: Path,
    all_modules: dict[str, _ParsedMavenModule],
) -> str:
    for item in _collect_parent_pom_models(mod, build_root, all_modules):
        if item.java_source:
            return item.java_source
    return DEFAULT_JAVA_SOURCE


def _resolve_child_module_pom(parent_pom: Path, sub_name: str, build_root: Path) -> Path | None:
    sub_dir = resolve_clean_path(parent_pom.parent / sub_name)
    if not is_subpath(sub_dir, build_root):
        return None
    sub_pom = sub_dir / POM_XML_NAME if sub_dir.is_dir() else sub_dir
    return resolve_clean_path(sub_pom) if sub_pom.is_file() else None


def _discover_maven_reactor(build_root: Path) -> dict[str, _ParsedMavenModule]:
    root_pom = build_root / POM_XML_NAME
    if not root_pom.is_file():
        return {}

    modules: dict[str, _ParsedMavenModule] = {}
    queue: list[Path] = [resolve_clean_path(root_pom)]
    visited: set[Path] = set()

    while queue:
        pom_path = queue.pop(0)
        if pom_path in visited:
            continue
        visited.add(pom_path)
        parsed_res = _parse_single_pom(pom_path, build_root)
        if parsed_res is None:
            continue
        mod, sub_names = parsed_res
        modules[mod.rel_path] = mod
        for sub in sub_names:
            child_pom = _resolve_child_module_pom(pom_path, sub, build_root)
            if child_pom is not None:
                queue.append(child_pom)

    return modules


_MIN_CLASSFILE_BYTES = 24
_MAX_CLASSFILE_BYTES = 64 * 1024 * 1024
_MIN_CLASSFILE_MAJOR = 45
_CLASSFILE_MAGIC = b"\xca\xfe\xba\xbe"
_CP_UTF8_TAG = 1
_CP_CLASS_TAG = 7
_CP_DOUBLE_SLOT_TAGS: frozenset[int] = frozenset({5, 6})
_CP_FIXED_SIZES: dict[int, int] = {
    3: 4,
    4: 4,
    5: 8,
    6: 8,
    7: 2,
    8: 2,
    9: 4,
    10: 4,
    11: 4,
    12: 4,
    15: 3,
    16: 2,
    17: 4,
    18: 4,
    19: 2,
    20: 2,
}


def _step_constant_pool_entry(
    data: bytes,
    offset: int,
    idx: int,
    class_tags: set[int],
) -> tuple[int, int] | None:
    data_len = len(data)
    if offset >= data_len:
        return None
    tag = data[offset]
    offset += 1
    if tag == _CP_UTF8_TAG:
        if offset + 2 > data_len:
            return None
        utf_len = int.from_bytes(data[offset : offset + 2], "big")
        next_off = offset + 2 + utf_len
        return (next_off, idx + 1) if next_off <= data_len else None
    fixed_size = _CP_FIXED_SIZES.get(tag)
    if fixed_size is None:
        return None
    if tag == _CP_CLASS_TAG:
        class_tags.add(idx)
    next_off = offset + fixed_size
    if next_off > data_len:
        return None
    return next_off, idx + (2 if tag in _CP_DOUBLE_SLOT_TAGS else 1)


def _parse_classfile_constant_pool(data: bytes, cp_count: int) -> tuple[int, set[int]] | None:
    offset = 10
    idx = 1
    class_tags: set[int] = set()
    while idx < cp_count:
        step = _step_constant_pool_entry(data, offset, idx, class_tags)
        if step is None:
            return None
        offset, idx = step
    return (offset, class_tags) if idx == cp_count else None


def _skip_classfile_attributes(data: bytes, offset: int, cp_count: int) -> int | None:
    data_len = len(data)
    if offset + 2 > data_len:
        return None
    attr_count = int.from_bytes(data[offset : offset + 2], "big")
    offset += 2
    for _ in range(attr_count):
        if offset + 6 > data_len:
            return None
        name_idx = int.from_bytes(data[offset : offset + 2], "big")
        attr_len = int.from_bytes(data[offset + 2 : offset + 6], "big")
        if not (1 <= name_idx < cp_count):
            return None
        offset += 6 + attr_len
        if offset > data_len:
            return None
    return offset


def _skip_classfile_members(data: bytes, offset: int, cp_count: int) -> int | None:
    data_len = len(data)
    if offset + 2 > data_len:
        return None
    member_count = int.from_bytes(data[offset : offset + 2], "big")
    offset += 2
    for _ in range(member_count):
        if offset + 6 > data_len:
            return None
        name_idx = int.from_bytes(data[offset + 2 : offset + 4], "big")
        desc_idx = int.from_bytes(data[offset + 4 : offset + 6], "big")
        if not (1 <= name_idx < cp_count and 1 <= desc_idx < cp_count):
            return None
        next_off = _skip_classfile_attributes(data, offset + 6, cp_count)
        if next_off is None:
            return None
        offset = next_off
    return offset


def _is_valid_classfile_bytes(data: bytes) -> bool:
    """按 JVMS §4.1 轻量遍历 ClassFile 常量池与表边界，拒绝截断或伪造的字节码"""
    data_len = len(data)
    if data_len < _MIN_CLASSFILE_BYTES or data[:4] != _CLASSFILE_MAGIC:
        return False
    major_ver = int.from_bytes(data[6:8], "big")
    cp_count = int.from_bytes(data[8:10], "big")
    if major_ver < _MIN_CLASSFILE_MAJOR or cp_count < 2:
        return False

    cp_res = _parse_classfile_constant_pool(data, cp_count)
    if cp_res is None:
        return False
    offset, class_tags = cp_res
    if offset + 8 > data_len:
        return False
    this_class = int.from_bytes(data[offset + 2 : offset + 4], "big")
    super_class = int.from_bytes(data[offset + 4 : offset + 6], "big")
    iface_count = int.from_bytes(data[offset + 6 : offset + 8], "big")
    if this_class not in class_tags or (super_class != 0 and super_class not in class_tags):
        return False
    offset += 8
    if offset + iface_count * 2 > data_len:
        return False
    for _ in range(iface_count):
        iface_idx = int.from_bytes(data[offset : offset + 2], "big")
        if iface_idx not in class_tags:
            return False
        offset += 2

    fields_end = _skip_classfile_members(data, offset, cp_count)
    if fields_end is None:
        return False
    methods_end = _skip_classfile_members(data, fields_end, cp_count)
    if methods_end is None:
        return False
    attrs_end = _skip_classfile_attributes(data, methods_end, cp_count)
    return attrs_end == data_len


def _is_valid_class_file(path: Path) -> bool:
    """校验 .class 文件是否满足 JVM ClassFile 合法结构且未发生截断"""
    try:
        st = path.stat()
    except OSError:
        return False
    if not path.is_file() or st.st_size < _MIN_CLASSFILE_BYTES or st.st_size > _MAX_CLASSFILE_BYTES:
        return False
    try:
        return _is_valid_classfile_bytes(path.read_bytes())
    except OSError:
        return False


def _has_class_files(directory: Path) -> bool:
    """快速判断指定编译输出目录内是否至少存在一个合法 .class 字节码文件"""
    if not directory.is_dir():
        return False
    for dirpath, _, filenames in os.walk(directory):
        for name in filenames:
            if name.endswith(".class") and _is_valid_class_file(Path(dirpath) / name):
                return True
    return False


_MAVEN_PROP_RE = re.compile(r"\$\{([^{}]+)\}")


@dataclass(frozen=True, slots=True)
class _EffectivePomModel:
    effective_version: str | None
    props: dict[str, str]
    managed_deps: dict[tuple[str, str], _ManagedDepEntry]
    has_unresolved_external_parent: bool = False


def _merge_managed_entry(
    base: _ManagedDepEntry | None,
    override: _ManagedDepEntry,
) -> _ManagedDepEntry:
    if base is None:
        return override
    return _ManagedDepEntry(
        version=override.version if override.version is not None else base.version,
        scope=override.scope if override.scope is not None else base.scope,
        exclusions=base.exclusions | override.exclusions,
    )


def _interpolate_maven_expr(raw: str, props: dict[str, str]) -> str | None:
    """用本地已知属性字典对 Maven 表达式插值，存在未解析占位符时返回 None"""
    curr = raw.strip()
    if not curr:
        return None
    for _ in range(4):
        if "${" not in curr:
            return curr
        replaced = _MAVEN_PROP_RE.sub(lambda m: props.get(m.group(1), m.group(0)), curr)
        if replaced == curr:
            return None
        curr = replaced
    return None if "${" in curr else curr


def _build_effective_pom_model(
    mod: _ParsedMavenModule,
    build_root: Path,
    all_modules: dict[str, _ParsedMavenModule],
) -> _EffectivePomModel:
    chain = _collect_parent_pom_models(mod, build_root, all_modules)
    merged_props: dict[str, str] = {}
    merged_mgmt: dict[tuple[str, str], _ManagedDepEntry] = {}
    for item in reversed(chain):
        merged_props.update(item.properties)
        for key, entry in item.managed_deps.items():
            merged_mgmt[key] = _merge_managed_entry(merged_mgmt.get(key), entry)

    raw_parent_ver = mod.parent_version or (chain[1].version if len(chain) > 1 else "")
    if raw_parent_ver:
        resolved_pv = _interpolate_maven_expr(raw_parent_ver, merged_props)
        if resolved_pv:
            merged_props["project.parent.version"] = resolved_pv

    eff_ver = _interpolate_maven_expr(mod.version, merged_props) if mod.version else None
    if eff_ver:
        merged_props["project.version"] = eff_ver
    if mod.group_id:
        merged_props["project.groupId"] = mod.group_id
    return _EffectivePomModel(
        effective_version=eff_ver,
        props=merged_props,
        managed_deps=merged_mgmt,
        has_unresolved_external_parent=chain[-1].has_parent,
    )


def _resolve_dep_effective_scope(
    dep: _MavenDependencyDecl,
    owner_model: _EffectivePomModel,
) -> str | None:
    """按依赖声明优先、本地 dependencyManagement 次之的顺序解析作用域

    当存在无法在本地解析的外部父 POM 且依赖未显式声明作用域也未被本地管理时，
    保守返回 None（不默认假定为 compile），避免外部父级管理的 test 作用域污染生产分析。
    """
    raw_scope = dep.scope
    if raw_scope is None:
        managed = owner_model.managed_deps.get((dep.group_id, dep.artifact_id))
        if managed is not None and managed.scope is not None:
            raw_scope = managed.scope
        elif owner_model.has_unresolved_external_parent:
            return None
        else:
            raw_scope = "compile"
    resolved = _interpolate_maven_expr(raw_scope, owner_model.props)
    return resolved.lower() if resolved else None


def _resolve_transitive_dep_scope(
    dep: _MavenDependencyDecl,
    owner_model: _EffectivePomModel,
    consumer_model: _EffectivePomModel,
) -> str | None:
    """结合消费模块的 dependencyManagement 覆盖解析传递依赖的有效作用域"""
    c_managed = consumer_model.managed_deps.get((dep.group_id, dep.artifact_id))
    if c_managed is not None and c_managed.scope is not None:
        resolved = _interpolate_maven_expr(c_managed.scope, consumer_model.props)
        return resolved.lower() if resolved else None
    if consumer_model.has_unresolved_external_parent:
        return None
    return _resolve_dep_effective_scope(dep, owner_model)


def _matches_transitive_sibling_version(
    dep: _MavenDependencyDecl,
    owner_model: _EffectivePomModel,
    consumer_model: _EffectivePomModel,
    target_model: _EffectivePomModel,
) -> bool:
    c_managed = consumer_model.managed_deps.get((dep.group_id, dep.artifact_id))
    if c_managed is not None and c_managed.version is not None:
        if target_model.effective_version is None:
            return False
        resolved_ver = _interpolate_maven_expr(c_managed.version, consumer_model.props)
        return resolved_ver is not None and resolved_ver == target_model.effective_version
    return _matches_sibling_version(dep, owner_model, target_model)


def _resolve_dep_effective_exclusions(
    dep: _MavenDependencyDecl,
    owner_model: _EffectivePomModel,
) -> frozenset[tuple[str, str]]:
    managed = owner_model.managed_deps.get((dep.group_id, dep.artifact_id))
    return dep.exclusions | (managed.exclusions if managed is not None else frozenset())


def _matches_sibling_version(
    dep: _MavenDependencyDecl,
    owner_model: _EffectivePomModel,
    target_model: _EffectivePomModel,
) -> bool:
    """仅当依赖版本可静态证明与目标兄弟模块版本一致时返回 True"""
    if target_model.effective_version is None:
        return False
    raw_ver = dep.version
    if raw_ver is None:
        managed = owner_model.managed_deps.get((dep.group_id, dep.artifact_id))
        raw_ver = managed.version if managed is not None else None
        if raw_ver is None:
            return False
    resolved_dep_ver = _interpolate_maven_expr(raw_ver, owner_model.props)
    return resolved_dep_ver is not None and resolved_dep_ver == target_model.effective_version


def _is_dep_excluded(
    dep: _MavenDependencyDecl,
    exclusions: frozenset[tuple[str, str]],
) -> bool:
    return any(
        (ex_g in {"*", dep.group_id}) and (ex_a in {"*", dep.artifact_id})
        for ex_g, ex_a in exclusions
    )


def _find_eligible_transitive_sibling(
    dep: _MavenDependencyDecl,
    curr: _ParsedMavenModule,
    curr_excl: frozenset[tuple[str, str]],
    *,
    consumer_model: _EffectivePomModel,
    direct_ga: frozenset[tuple[str, str]],
    by_ga: dict[tuple[str, str], _ParsedMavenModule],
    eff_models: dict[str, _EffectivePomModel],
    seen_set: set[str],
) -> _ParsedMavenModule | None:
    ga = (dep.group_id, dep.artifact_id)
    if dep.optional or ga in direct_ga or _is_dep_excluded(dep, curr_excl):
        return None
    owner_model = eff_models[curr.rel_path]
    eff_scope = _resolve_transitive_dep_scope(dep, owner_model, consumer_model)
    if eff_scope != "compile":
        return None
    sib = by_ga.get(ga)
    if sib is None or sib.rel_path in seen_set:
        return None
    return (
        sib
        if _matches_transitive_sibling_version(
            dep, owner_model, consumer_model, eff_models[sib.rel_path]
        )
        else None
    )


def _enqueue_transitive_siblings(
    initial_seeds: list[tuple[_ParsedMavenModule, frozenset[tuple[str, str]]]],
    *,
    consumer_model: _EffectivePomModel,
    direct_ga: frozenset[tuple[str, str]],
    by_ga: dict[tuple[str, str], _ParsedMavenModule],
    eff_models: dict[str, _EffectivePomModel],
    target_bucket: list[Path],
    seen_set: set[str],
) -> None:
    queue: list[tuple[_ParsedMavenModule, frozenset[tuple[str, str]]]] = list(initial_seeds)
    while queue:
        curr, curr_excl = queue.pop(0)
        owner_model = eff_models[curr.rel_path]
        for dep in curr.dependencies:
            sib = _find_eligible_transitive_sibling(
                dep,
                curr,
                curr_excl,
                consumer_model=consumer_model,
                direct_ga=direct_ga,
                by_ga=by_ga,
                eff_models=eff_models,
                seen_set=seen_set,
            )
            if sib is None:
                continue
            seen_set.add(sib.rel_path)
            cls_dir = sib.module_dir / "target" / "classes"
            if _has_class_files(cls_dir):
                target_bucket.append(cls_dir)
            c_managed = consumer_model.managed_deps.get((dep.group_id, dep.artifact_id))
            extra_excl = c_managed.exclusions if c_managed is not None else frozenset()
            next_excl = curr_excl | _resolve_dep_effective_exclusions(dep, owner_model) | extra_excl
            queue.append((sib, next_excl))


def _record_direct_sibling_bucket(
    sib: _ParsedMavenModule,
    eff_excl: frozenset[tuple[str, str]],
    *,
    seen_set: set[str],
    bucket: list[Path],
    seeds: list[tuple[_ParsedMavenModule, frozenset[tuple[str, str]]]],
    expand_transitive: bool,
) -> None:
    if sib.rel_path in seen_set:
        return
    seen_set.add(sib.rel_path)
    cls_dir = sib.module_dir / "target" / "classes"
    if _has_class_files(cls_dir):
        bucket.append(cls_dir)
    if expand_transitive:
        seeds.append((sib, eff_excl))


def _resolve_sibling_binaries(
    mod: _ParsedMavenModule,
    build_root: Path,
    all_modules: dict[str, _ParsedMavenModule],
    eff_models: dict[str, _EffectivePomModel],
) -> tuple[tuple[Path, ...], tuple[Path, ...], frozenset[str], frozenset[str]]:
    """按消费模块优先仲裁、依赖管理继承、排除与严格版本匹配收集兄弟模块字节码目录

    先完整分类消费模块的全部直接依赖，再展开传递依赖；任何已在消费模块直接声明
    或在消费模块 dependencyManagement 中覆盖作用域的兄弟坐标均以消费模块为准。

    Returns:
        四元组 (主兄弟字节码目录, 测试兄弟字节码目录, 合法主兄弟模块键集, 合法测试兄弟模块键集)。
    """
    _ = build_root
    by_ga: dict[tuple[str, str], _ParsedMavenModule] = {
        (m.group_id, m.artifact_id): m
        for m in all_modules.values()
        if m.group_id and m.artifact_id and m.rel_path != mod.rel_path
    }
    if not by_ga:
        return (), (), frozenset(), frozenset()

    compile_siblings: list[Path] = []
    test_siblings: list[Path] = []
    seen_compile: set[str] = {mod.rel_path}
    seen_test: set[str] = {mod.rel_path}
    compile_seeds: list[tuple[_ParsedMavenModule, frozenset[tuple[str, str]]]] = []
    test_seeds: list[tuple[_ParsedMavenModule, frozenset[tuple[str, str]]]] = []
    owner_model = eff_models[mod.rel_path]
    direct_ga = frozenset((d.group_id, d.artifact_id) for d in mod.dependencies)

    for dep in mod.dependencies:
        sib = by_ga.get((dep.group_id, dep.artifact_id))
        if sib is None or not _matches_sibling_version(dep, owner_model, eff_models[sib.rel_path]):
            continue
        eff_scope = _resolve_dep_effective_scope(dep, owner_model)
        eff_excl = _resolve_dep_effective_exclusions(dep, owner_model)
        if eff_scope in {"compile", "provided"}:
            _record_direct_sibling_bucket(
                sib,
                eff_excl,
                seen_set=seen_compile,
                bucket=compile_siblings,
                seeds=compile_seeds,
                expand_transitive=(eff_scope == "compile"),
            )
        elif eff_scope == "test":
            _record_direct_sibling_bucket(
                sib,
                eff_excl,
                seen_set=seen_test,
                bucket=test_siblings,
                seeds=test_seeds,
                expand_transitive=True,
            )

    _enqueue_transitive_siblings(
        compile_seeds,
        consumer_model=owner_model,
        direct_ga=direct_ga,
        by_ga=by_ga,
        eff_models=eff_models,
        target_bucket=compile_siblings,
        seen_set=seen_compile,
    )
    _enqueue_transitive_siblings(
        test_seeds,
        consumer_model=owner_model,
        direct_ga=direct_ga,
        by_ga=by_ga,
        eff_models=eff_models,
        target_bucket=test_siblings,
        seen_set=seen_test,
    )

    compile_keys = frozenset(seen_compile - {mod.rel_path})
    test_keys = frozenset(seen_test - {mod.rel_path})
    return (
        tuple(dict.fromkeys(compile_siblings)),
        tuple(dict.fromkeys(test_siblings)),
        compile_keys,
        test_keys,
    )


def _sibling_matches_exported_jar(
    sib: _ParsedMavenModule,
    eff_ver: str | None,
    jar_path: Path,
    eff_repo: Path,
) -> bool:
    """以生效 Maven 本地仓库根为基准，严格核验导出 JAR 的完整 GAV 相对路径"""
    if not sib.group_id or not sib.artifact_id or not eff_ver or jar_path.suffix.lower() != ".jar":
        return False
    expected_full = resolve_clean_path(
        eff_repo.joinpath(
            *sib.group_id.split("."),
            sib.artifact_id,
            eff_ver,
            f"{sib.artifact_id}-{eff_ver}.jar",
        )
    )
    return resolve_clean_path(jar_path) == expected_full


def _reconcile_siblings_with_maven_export(
    *,
    rel_key: str,
    static_bins: tuple[Path, ...],
    static_keys: frozenset[str],
    export_status: str,
    exported_libs: tuple[Path, ...],
    reactor: dict[str, _ParsedMavenModule],
    eff_models: dict[str, _EffectivePomModel],
    eff_repo: Path,
) -> tuple[tuple[Path, ...], frozenset[str]]:
    """当 Maven 导出成功时，以权威导出结果校正兄弟模块资格，杜绝静态推导越权注入"""
    if export_status == "resolved_empty":
        return (), frozenset()
    if export_status != "resolved_non_empty":
        return static_bins, static_keys

    matched_keys: set[str] = set()
    matched_bins: list[Path] = []
    for key, sib in reactor.items():
        if key == rel_key or sib.packaging == "pom":
            continue
        eff_ver = eff_models[key].effective_version
        if any(_sibling_matches_exported_jar(sib, eff_ver, jp, eff_repo) for jp in exported_libs):
            matched_keys.add(key)
            cls_dir = sib.module_dir / "target" / "classes"
            if _has_class_files(cls_dir):
                matched_bins.append(cls_dir)
    return tuple(dict.fromkeys(matched_bins)), frozenset(matched_keys)


def _build_permission_index(
    project_permissions: tuple[TrustedJavaProject, ...],
) -> dict[Path, TrustedJavaProject]:
    perm_by_resolved: dict[Path, TrustedJavaProject] = {}
    for entry in project_permissions:
        with contextlib.suppress(OSError):
            perm_by_resolved[resolve_clean_path(entry.path)] = entry
    return perm_by_resolved


def _match_trusted_roots(
    resolved: Path,
    trusted_projects: tuple[Path, ...],
) -> tuple[bool, Path | None]:
    exact_trusted = False
    ancestors: list[Path] = []
    for trusted in trusted_projects:
        try:
            resolved_trusted = resolve_clean_path(trusted)
        except OSError:
            continue
        if resolved_trusted == resolved:
            exact_trusted = True
        elif is_subpath(resolved, resolved_trusted):
            ancestors.append(resolved_trusted)
    deepest_ancestor = max(ancestors, key=lambda p: len(p.parts)) if ancestors else None
    return exact_trusted, deepest_ancestor


def resolve_project_trust_details(
    project_root: Path,
    trust_policy: JavaTrustSettings,
) -> tuple[bool, bool, bool, Path | None]:
    """解析目标项目在全局策略中的有效信任状态、精确绑定权限与父级覆盖信息

    基础离线 Maven 信任支持从父工作区目录继承，但 Wrapper 与在线回退权限仅按
    精确项目/构建根路径匹配授予，绝不从父目录向下级联，防止撤权后权限隐式扩大。

    Returns:
        四元组 (is_trusted, allow_wrapper, allow_online, covered_by_ancestor)。
    """
    if not trust_policy.trusted_projects:
        return False, False, False, None

    resolved = resolve_clean_path(project_root)
    exact_trusted, covered_ancestor = _match_trusted_roots(resolved, trust_policy.trusted_projects)
    if not exact_trusted and covered_ancestor is None:
        return False, False, False, None

    # 仅精确命中当前路径的项目规则才授予 Wrapper / 联网权限，严禁从父目录继承
    perm_by_resolved = _build_permission_index(trust_policy.project_permissions)
    exact_rule = perm_by_resolved.get(resolved) if exact_trusted else None
    allow_w = trust_policy.allow_wrapper or (
        exact_rule.allow_wrapper if exact_rule is not None else False
    )
    allow_o = trust_policy.allow_online_classpath_export or (
        exact_rule.allow_online_classpath_export if exact_rule is not None else False
    )
    return True, allow_w, allow_o, None if exact_trusted else covered_ancestor


def resolve_project_trust(
    project_root: Path,
    trust_policy: JavaTrustSettings,
) -> tuple[bool, bool, bool]:
    """解析目标项目在全局策略中的有效信任状态及精确绑定的 Wrapper / 在线授权

    Returns:
        三元组 (is_trusted, allow_wrapper, allow_online_classpath_export)。
    """
    trusted, allow_w, allow_o, _ = resolve_project_trust_details(project_root, trust_policy)
    return trusted, allow_w, allow_o


def is_project_trusted(project_root: Path, trust_policy: JavaTrustSettings) -> bool:
    """判断规范化后的项目根目录是否落于用户全局信任白名单内"""
    return resolve_project_trust(project_root, trust_policy)[0]


def _probe_single_jdk_home(home: Path, exe_name: str) -> tuple[Path, int] | None:
    java_bin = home / "bin" / exe_name
    has_stdlib = (home / "lib" / "jrt-fs.jar").is_file() or (
        home / "jre" / "lib" / "rt.jar"
    ).is_file()
    if not java_bin.is_file() or not has_stdlib:
        return None
    try:
        major, _ = probe_java_version(java_bin, min_major=MIN_VALID_JDK_MAJOR)
    except CodeQualityMcpError:
        return None
    return (home, major) if major >= MIN_VALID_JDK_MAJOR else None


def _validate_jdk_home(candidate: Path) -> tuple[Path, int] | None:
    """强校验候选 JDK 目录：拦截系统占位目录并实测 bin/java 与标准类库存在"""
    try:
        resolved = resolve_clean_path(candidate)
    except OSError:
        return None

    posix = resolved.as_posix().rstrip("/") or "/"
    if posix in _SYSTEM_REJECT_PATHS:
        return None
    if sys.platform == "win32" and posix.lower().startswith("c:/windows"):
        return None

    home_candidates = [resolved]
    mac_home = resolved / "Contents" / "Home"
    if mac_home.is_dir():
        home_candidates.insert(0, mac_home)

    exe_name = "java.exe" if sys.platform == "win32" else "java"
    for home in home_candidates:
        hit = _probe_single_jdk_home(home, exe_name)
        if hit is not None:
            return hit
    return None


def resolve_java_jdk_home(
    *,
    bundled_java_bin: Path | None,
    project_jdk_override: str | None = None,
    allow_project_override: bool = False,
) -> tuple[Path | None, int | None, str]:
    """按四级强校验顺序推导有效的 sonar.java.jdkHome 目录与主版本号"""
    if allow_project_override and project_jdk_override:
        hit = _validate_jdk_home(Path(project_jdk_override).expanduser())
        if hit is not None:
            return hit[0], hit[1], "override"

    env_home = os.environ.get("JAVA_HOME", "").strip()
    if env_home:
        hit = _validate_jdk_home(Path(env_home).expanduser())
        if hit is not None:
            return hit[0], hit[1], "env_java_home"

    javac_hit = shutil.which("javac")
    if javac_hit:
        try:
            resolved_javac = Path(javac_hit).resolve()
            hit = _validate_jdk_home(resolved_javac.parent.parent)
            if hit is not None:
                return hit[0], hit[1], "system_javac"
        except OSError:
            pass

    if bundled_java_bin is not None:
        hit = _validate_jdk_home(bundled_java_bin.parent.parent)
        if hit is not None:
            return hit[0], hit[1], "bundled_jre"

    return None, None, "none"


def _expand_ide_vars(raw: str, project_root: Path, home_dir: Path) -> Path:
    expanded = (
        raw.replace("$PROJECT_DIR$", str(project_root))
        .replace("$USER_HOME$", str(home_dir))
        .strip()
    )
    path = Path(expanded).expanduser()
    if not path.is_absolute():
        path = project_root / path
    return resolve_clean_path(path)


def _extract_idea_comp_prefs(
    comp: ET.Element,
    project_root: Path,
    home_dir: Path,
) -> tuple[Path | None, Path | None]:
    settings_file: Path | None = None
    local_repo: Path | None = None
    for opt in comp.iter("option"):
        opt_name = opt.attrib.get("name", "")
        opt_val = opt.attrib.get("value", "").strip()
        if not opt_val:
            continue
        if opt_name == "userSettingsFile":
            cand = _expand_ide_vars(opt_val, project_root, home_dir)
            if cand.is_file():
                settings_file = cand
        elif opt_name == "localRepository":
            cand = _expand_ide_vars(opt_val, project_root, home_dir)
            if cand.is_dir():
                local_repo = cand
    return settings_file, local_repo


def _read_idea_maven_prefs(
    xml_path: Path, project_root: Path, home_dir: Path
) -> tuple[Path | None, Path | None]:
    if not xml_path.is_file():
        return None, None
    try:
        root = ET.fromstring(xml_path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ET.ParseError):
        return None, None

    settings_file: Path | None = None
    local_repo: Path | None = None
    for comp in root.iter("component"):
        if comp.attrib.get("name") not in {"MavenImportPreferences", "MavenGeneralSettings"}:
            continue
        s_file, l_repo = _extract_idea_comp_prefs(comp, project_root, home_dir)
        settings_file = s_file or settings_file
        local_repo = l_repo or local_repo
    return settings_file, local_repo


def _expand_if_file(raw_val: Any, project_root: Path, home_dir: Path) -> Path | None:
    if not isinstance(raw_val, str) or not raw_val.strip():
        return None
    cand = _expand_ide_vars(raw_val, project_root, home_dir)
    return cand if cand.is_file() else None


def _read_vscode_maven_settings(json_path: Path, project_root: Path, home_dir: Path) -> Path | None:
    if not json_path.is_file():
        return None
    try:
        data = json.loads(json_path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    for key in ("java.configuration.maven.userSettings", "java.configuration.maven.globalSettings"):
        hit = _expand_if_file(data.get(key), project_root, home_dir)
        if hit is not None:
            return hit

    opts = data.get("maven.executable.options")
    match = _MVN_SETTINGS_FLAG_RE.search(opts) if isinstance(opts, str) else None
    return _expand_if_file(match.group(1), project_root, home_dir) if match else None


def _find_jetbrains_global_maven_xml(home_dir: Path) -> Path | None:
    candidates: list[Path] = []
    roots = [
        home_dir / "Library" / "Application Support" / "JetBrains",
        home_dir / ".config" / "JetBrains",
        Path(os.environ.get("APPDATA", "")) / "JetBrains" if os.environ.get("APPDATA") else None,
    ]
    for base in roots:
        if base is None or not base.is_dir():
            continue
        for child in base.iterdir():
            xml_file = child / "options" / "maven.xml"
            if xml_file.is_file():
                candidates.append(xml_file)
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    return candidates[0]


def _discover_trusted_maven_settings(
    build_root: Path,
    project_cfg: ProjectConfig,
    eff_home: Path,
) -> tuple[Path | None, Path | None, str | None]:
    if project_cfg.java.maven_settings:
        cand = _expand_ide_vars(project_cfg.java.maven_settings, build_root, eff_home)
        if cand.is_file():
            repo = (
                _expand_ide_vars(project_cfg.java.maven_repo_local, build_root, eff_home)
                if project_cfg.java.maven_repo_local
                else None
            )
            return cand, repo, "config"

    idea_settings, idea_repo = _read_idea_maven_prefs(
        build_root / ".idea" / "workspace.xml", build_root, eff_home
    )
    if idea_settings or idea_repo:
        return idea_settings, idea_repo, "ide_project"

    vscode_settings = _read_vscode_maven_settings(
        build_root / ".vscode" / "settings.json", build_root, eff_home
    )
    if vscode_settings:
        return vscode_settings, None, "ide_project"

    global_xml = _find_jetbrains_global_maven_xml(eff_home)
    if global_xml is not None:
        g_settings, g_repo = _read_idea_maven_prefs(global_xml, build_root, eff_home)
        if g_settings or g_repo:
            return g_settings, g_repo, "ide_global"
    return None, None, None


def _discover_maven_settings_and_repo(
    build_root: Path,
    project_cfg: ProjectConfig,
    *,
    is_trusted: bool,
    home_dir: Path | None = None,
) -> tuple[Path | None, Path | None, str | None]:
    """按安全分层发现生效的 Maven settings.xml 与本地仓库路径"""
    eff_home = resolve_clean_path(home_dir or Path.home())
    env_settings = os.environ.get(ENV_MAVEN_SETTINGS, "").strip()
    if env_settings:
        cand = Path(env_settings).expanduser()
        if cand.is_file():
            return resolve_clean_path(cand), None, "env"

    if is_trusted:
        hit = _discover_trusted_maven_settings(build_root, project_cfg, eff_home)
        if hit[2] is not None:
            return hit

    default_settings = eff_home / ".m2" / "settings.xml"
    if default_settings.is_file():
        return default_settings, None, "maven_default"
    return None, None, None


def _parse_local_repo_from_settings(settings_file: Path | None, home_dir: Path) -> Path:
    if settings_file is not None and settings_file.is_file():
        try:
            root = ET.fromstring(settings_file.read_text(encoding="utf-8", errors="ignore"))
            local_text = _child_text(root, "localRepository")
            if local_text:
                return Path(local_text).expanduser()
        except (OSError, ET.ParseError):
            pass
    return home_dir / ".m2" / "repository"


def _semver_key(ver: str) -> tuple[int, ...]:
    nums = [int(tok) for tok in re.findall(r"\d+", ver)]
    return tuple(nums) if nums else (0,)


def _discover_cached_dependency_plugin_version(local_repo: Path) -> str:
    plugin_root = local_repo / "org" / "apache" / "maven" / "plugins" / "maven-dependency-plugin"
    if not plugin_root.is_dir():
        return DEFAULT_DEP_PLUGIN_VERSION
    found: list[str] = []
    try:
        for entry in plugin_root.iterdir():
            if not entry.is_dir():
                continue
            jar = entry / f"maven-dependency-plugin-{entry.name}.jar"
            if jar.is_file():
                found.append(entry.name)
    except OSError:
        return DEFAULT_DEP_PLUGIN_VERSION
    if not found:
        return DEFAULT_DEP_PLUGIN_VERSION
    found.sort(key=_semver_key, reverse=True)
    return found[0]


def _resolve_maven_executable(build_root: Path, *, allow_wrapper: bool) -> Path | None:
    """按安全策略定位可用 Maven 可执行文件（默认仅系统 mvn，Wrapper 需显式授权）"""
    sys_mvn = shutil.which("mvn.cmd" if sys.platform == "win32" else "mvn") or shutil.which("mvn")
    if sys_mvn:
        return Path(sys_mvn)
    if allow_wrapper:
        wrapper_name = "mvnw.cmd" if sys.platform == "win32" else "mvnw"
        wrapper = build_root / wrapper_name
        if wrapper.is_file():
            return wrapper
    return None


def _compute_module_build_fingerprint(
    build_root: Path,
    mod: _ParsedMavenModule,
    all_modules: dict[str, _ParsedMavenModule],
    settings_file: Path | None,
    local_repo: Path | None,
) -> str:
    """计算覆盖模块自身、完整本地父 POM 链、聚合根 POM 与仓库配置的构建指纹"""
    hasher = hashlib.sha256()
    parent_chain = _collect_parent_pom_models(mod, build_root, all_modules)
    pom_candidates = [item.pom_path for item in parent_chain]
    pom_candidates.append(build_root / POM_XML_NAME)
    seen: set[Path] = set()
    for pom in pom_candidates:
        if pom.is_file():
            resolved = resolve_clean_path(pom)
            if resolved in seen:
                continue
            seen.add(resolved)
            st = resolved.stat()
            hasher.update(f"pom:{resolved}:{st.st_mtime_ns}:{st.st_size}\n".encode())
    if settings_file is not None and settings_file.is_file():
        st = settings_file.stat()
        hasher.update(f"settings:{settings_file}:{st.st_mtime_ns}:{st.st_size}\n".encode())
    if local_repo is not None:
        hasher.update(f"repo:{local_repo}\n".encode())
    return hasher.hexdigest()[:24]


def _module_cache_file(cache_dir: Path, build_root: Path, module_rel: str) -> Path:
    scope_hash = hashlib.sha256(str(build_root).encode("utf-8")).hexdigest()[:16]
    mod_hash = hashlib.sha256(module_rel.encode("utf-8")).hexdigest()[:12]
    return cache_dir / "java_classpath" / scope_hash / f"{mod_hash}.json"


def _is_readable_zip_archive(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            zf.infolist()
        return True
    except (zipfile.BadZipFile, OSError, ValueError):
        return False


def _is_valid_java_library_path(path: Path) -> bool:
    """校验单条 Java 依赖路径是否为有效目录或可正常读取中央目录的 JAR/ZIP/JMOD 归档"""
    if path.is_dir():
        return True
    if not path.is_file():
        return False
    suffix = path.suffix.lower()
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size == 0:
        return False
    if suffix in {".jar", ".zip"}:
        return _is_readable_zip_archive(path)
    if suffix == ".jmod":
        try:
            with path.open("rb") as fh:
                magic = fh.read(2)
        except OSError:
            return False
        return magic == b"JM" and size >= 26 and _is_readable_zip_archive(path)
    return False


def _all_cached_library_paths_exist(data: dict[str, Any]) -> bool:
    for field_name in ("compileLibraries", "testLibraries"):
        entries = data.get(field_name, [])
        if not isinstance(entries, list):
            return False
        if any(
            not isinstance(raw_p, str) or not _is_valid_java_library_path(Path(raw_p))
            for raw_p in entries
        ):
            return False
    return True


def _read_module_classpath_cache(
    cache_file: Path,
    expected_fingerprint: str,
    now_epoch: float,
) -> dict[str, Any] | None:
    """读取并强校验模块磁盘缓存（验证构建指纹、UTC 过期时间与全部 JAR 存在性）"""
    if not cache_file.is_file():
        return None
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("fingerprint") != expected_fingerprint:
        return None

    expires = data.get("expiresAtEpochSec")
    kind = data.get("kind")
    if not isinstance(expires, (int, float)):
        return None
    max_ttl = NEGATIVE_CACHE_TTL_SEC if kind == "negative" else POSITIVE_CACHE_TTL_SEC
    if now_epoch >= expires or (expires - now_epoch) > max_ttl + 60.0:
        return None
    if kind == "positive" and not _all_cached_library_paths_exist(data):
        return None
    return data


def _write_module_classpath_cache(cache_file: Path, payload: dict[str, Any]) -> None:
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_file.parent / f".{cache_file.name}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(cache_file)
    except OSError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


async def _exec_maven_build_classpath(
    *,
    mvn_bin: Path,
    root_pom: Path,
    module_rel: str,
    plugin_version: str,
    scope: str,
    output_file: Path,
    offline: bool,
    settings_file: Path | None,
    local_repo_override: Path | None,
    timeout_sec: float,
) -> tuple[int, str]:
    cmd: list[str] = [str(mvn_bin), "-B", "-q"]
    if offline:
        cmd.append("-o")
    if settings_file is not None:
        cmd.extend(["-s", str(settings_file)])
    if local_repo_override is not None:
        cmd.append(f"-Dmaven.repo.local={local_repo_override}")
    cmd.extend(["-f", str(root_pom)])
    if module_rel != ".":
        cmd.extend(["-pl", module_rel])
    cmd.extend(
        [
            f"org.apache.maven.plugins:maven-dependency-plugin:{plugin_version}:build-classpath",
            f"-Dmdep.outputFile={output_file}",
            f"-DincludeScope={scope}",
        ]
    )

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(root_pom.parent),
        creationflags=flags,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        combined = (stderr_b + b"\n" + stdout_b).decode("utf-8", errors="replace").strip()
        return proc.returncode or 0, combined
    except (TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        raise


def _parse_and_validate_exported_classpath(
    output_file: Path,
) -> tuple[str, tuple[Path, ...], str | None]:
    """逐项强校验导出 classpath 文件：任一路径无效即整批判定 failed"""
    if not output_file.is_file():
        return "failed", (), "Maven 未生成 classpath 输出文件"
    try:
        raw = output_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        return "failed", (), f"读取 classpath 输出失败: {exc}"
    if not raw:
        return "resolved_empty", (), None

    tokens: list[str] = []
    for line in raw.splitlines():
        for part in line.split(os.pathsep):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    if not tokens:
        return "resolved_empty", (), None

    validated: list[Path] = []
    missing: list[str] = []
    for tok in tokens:
        p = Path(tok)
        if _is_valid_java_library_path(p):
            validated.append(resolve_clean_path(p))
        else:
            missing.append(tok)

    if missing:
        return (
            "failed",
            (),
            f"导出的 classpath 存在 {len(missing)} 条无效/缺失依赖路径（如 {missing[0]}）",
        )
    return "resolved_non_empty", tuple(dict.fromkeys(validated)), None


async def _export_single_scope_classpath(
    *,
    mvn_bin: Path,
    root_pom: Path,
    module_rel: str,
    plugin_version: str,
    scope: str,
    tmp_dir: Path,
    settings_file: Path | None,
    local_repo_override: Path | None,
    allow_online_retry: bool,
    timeout_sec: float,
) -> tuple[str, tuple[Path, ...], str | None]:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    out_file = tmp_dir / f"{uuid.uuid4().hex[:10]}-{scope}.cp"
    try:
        try:
            code, err_text = await _exec_maven_build_classpath(
                mvn_bin=mvn_bin,
                root_pom=root_pom,
                module_rel=module_rel,
                plugin_version=plugin_version,
                scope=scope,
                output_file=out_file,
                offline=True,
                settings_file=settings_file,
                local_repo_override=local_repo_override,
                timeout_sec=timeout_sec,
            )
        except TimeoutError:
            return "failed", (), f"Maven 离线导出 {scope} classpath 超时 ({timeout_sec:.0f}s)"

        if code != 0 and allow_online_retry and "offline mode" in err_text.lower():
            out_file.unlink(missing_ok=True)
            try:
                code, err_text = await _exec_maven_build_classpath(
                    mvn_bin=mvn_bin,
                    root_pom=root_pom,
                    module_rel=module_rel,
                    plugin_version=plugin_version,
                    scope=scope,
                    output_file=out_file,
                    offline=False,
                    settings_file=settings_file,
                    local_repo_override=local_repo_override,
                    timeout_sec=timeout_sec,
                )
            except TimeoutError:
                return "failed", (), f"Maven 在线导出 {scope} classpath 超时 ({timeout_sec:.0f}s)"

        if code != 0:
            first_err = next((ln.strip() for ln in err_text.splitlines() if ln.strip()), "exit!=0")
            return "failed", (), first_err[:240]

        return _parse_and_validate_exported_classpath(out_file)
    finally:
        out_file.unlink(missing_ok=True)


def _unpack_cached_classpath(
    cached: dict[str, Any] | None,
    *,
    need_test_scope: bool,
) -> tuple[str, tuple[Path, ...], str, tuple[Path, ...], bool, str | None] | None:
    if cached is None:
        return None
    kind = cached.get("kind")
    if kind == "positive":
        c_status = str(cached.get("compileStatus", "unknown"))
        t_status = str(cached.get("testStatus", "unknown"))
        if need_test_scope and t_status not in {"resolved_non_empty", "resolved_empty"}:
            return None
        return (
            c_status,
            tuple(Path(p) for p in cached.get("compileLibraries", ())),
            t_status,
            tuple(Path(p) for p in cached.get("testLibraries", ())),
            True,
            None,
        )
    if kind == "negative":
        return (
            "failed",
            (),
            "failed",
            (),
            True,
            str(cached.get("error") or "上次导出失败（负缓存中）"),
        )
    return None


async def _export_and_cache_module_classpath(
    *,
    mvn_bin: Path,
    build_root: Path,
    mod: _ParsedMavenModule,
    cache_dir: Path,
    cache_file: Path,
    fingerprint: str,
    eff_repo: Path,
    allow_online_export: bool,
    timeout_sec: float,
    project_cfg: ProjectConfig,
    need_test_scope: bool,
    settings_file: Path | None,
    local_repo_override: Path | None,
) -> tuple[str, tuple[Path, ...], str, tuple[Path, ...], bool, str | None]:
    plugin_ver = _discover_cached_dependency_plugin_version(eff_repo)
    allow_online = allow_online_export and project_cfg.java.classpath_export == "auto"
    tmp_dir = cache_dir / "java_classpath" / "tmp"

    c_status, c_libs, c_err = await _export_single_scope_classpath(
        mvn_bin=mvn_bin,
        root_pom=build_root / POM_XML_NAME,
        module_rel=mod.rel_path,
        plugin_version=plugin_ver,
        scope="compile",
        tmp_dir=tmp_dir,
        settings_file=settings_file,
        local_repo_override=local_repo_override,
        allow_online_retry=allow_online,
        timeout_sec=timeout_sec,
    )

    t_status = "unknown"
    t_libs: tuple[Path, ...] = ()
    t_err: str | None = None
    compile_ok = c_status in {"resolved_non_empty", "resolved_empty"}
    if compile_ok and need_test_scope:
        t_status, t_libs, t_err = await _export_single_scope_classpath(
            mvn_bin=mvn_bin,
            root_pom=build_root / POM_XML_NAME,
            module_rel=mod.rel_path,
            plugin_version=plugin_ver,
            scope="test",
            tmp_dir=tmp_dir,
            settings_file=settings_file,
            local_repo_override=local_repo_override,
            allow_online_retry=allow_online,
            timeout_sec=timeout_sec,
        )

    now_done = time.time()
    test_ok = not need_test_scope or t_status in {"resolved_non_empty", "resolved_empty"}
    if compile_ok and test_ok:
        _write_module_classpath_cache(
            cache_file,
            {
                "kind": "positive",
                "buildRoot": str(build_root),
                "fingerprint": fingerprint,
                "expiresAtEpochSec": now_done + POSITIVE_CACHE_TTL_SEC,
                "compileStatus": c_status,
                "compileLibraries": [str(p) for p in c_libs],
                "testStatus": t_status,
                "testLibraries": [str(p) for p in t_libs],
            },
        )
        return c_status, c_libs, t_status, t_libs, False, None

    err_msg = c_err or t_err or "Maven classpath 导出失败"
    _write_module_classpath_cache(
        cache_file,
        {
            "kind": "negative",
            "buildRoot": str(build_root),
            "fingerprint": fingerprint,
            "expiresAtEpochSec": now_done + NEGATIVE_CACHE_TTL_SEC,
            "error": err_msg,
        },
    )
    return c_status, (), t_status, (), False, err_msg


async def _resolve_module_maven_classpath(
    *,
    build_root: Path,
    mod: _ParsedMavenModule,
    all_modules: dict[str, _ParsedMavenModule],
    cache_dir: Path,
    allow_wrapper: bool,
    allow_online_export: bool,
    timeout_sec: float,
    project_cfg: ProjectConfig,
    is_trusted: bool,
    need_test_scope: bool,
    settings_file: Path | None,
    local_repo_override: Path | None,
    home_dir: Path,
) -> tuple[str, tuple[Path, ...], str, tuple[Path, ...], bool, str | None]:
    """在 SLOOP 全局锁外部读取缓存或按模块导出 Maven compile/test classpath"""
    eff_repo = local_repo_override or _parse_local_repo_from_settings(settings_file, home_dir)
    fingerprint = _compute_module_build_fingerprint(
        build_root, mod, all_modules, settings_file, eff_repo
    )
    cache_file = _module_cache_file(cache_dir, build_root, mod.rel_path)

    hit = _unpack_cached_classpath(
        _read_module_classpath_cache(cache_file, fingerprint, time.time()),
        need_test_scope=need_test_scope,
    )
    if hit is not None:
        return hit

    if not is_trusted or project_cfg.java.classpath_export == "disabled":
        return "unknown", (), "unknown", (), False, None

    mvn_bin = _resolve_maven_executable(build_root, allow_wrapper=allow_wrapper)
    if mvn_bin is None:
        return "unknown", (), "unknown", (), False, "本机未找到可执行 mvn"

    async with _get_module_lock(build_root, mod.rel_path):
        # 双重检查：等待锁期间可能已有同模块协程写入缓存
        hit_after = _unpack_cached_classpath(
            _read_module_classpath_cache(cache_file, fingerprint, time.time()),
            need_test_scope=need_test_scope,
        )
        if hit_after is not None and hit_after[0] != "failed":
            return hit_after
        return await _export_and_cache_module_classpath(
            mvn_bin=mvn_bin,
            build_root=build_root,
            mod=mod,
            cache_dir=cache_dir,
            cache_file=cache_file,
            fingerprint=fingerprint,
            eff_repo=eff_repo,
            allow_online_export=allow_online_export,
            timeout_sec=timeout_sec,
            project_cfg=project_cfg,
            need_test_scope=need_test_scope,
            settings_file=settings_file,
            local_repo_override=local_repo_override,
        )


def _parse_package_declaration(src: bytes, node: Node) -> tuple[str, bool]:
    pkg = ""
    has_ann = False
    for sub in node.children:
        if sub.type in {"annotation", "marker_annotation"}:
            has_ann = True
        elif sub.type in {"scoped_identifier", "identifier"}:
            pkg = src[sub.start_byte : sub.end_byte].decode("utf-8", errors="ignore").strip()
    return pkg, has_ann


def _extract_java_decl_info(
    java_file: Path,
    parser: Parser,
) -> tuple[str, tuple[str, ...], bool]:
    try:
        src = java_file.read_bytes()
    except OSError:
        return "", (), False

    tree = parser.parse(src)
    pkg = ""
    has_pkg_ann = False
    type_names: list[str] = []

    for child in tree.root_node.children:
        if child.type == "package_declaration":
            pkg, has_pkg_ann = _parse_package_declaration(src, child)
        elif child.type in _TOP_LEVEL_TYPE_NODES:
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                name = (
                    src[name_node.start_byte : name_node.end_byte]
                    .decode("utf-8", errors="ignore")
                    .strip()
                )
                if name:
                    type_names.append(name)

    return pkg, tuple(type_names), has_pkg_ann


def _find_class_file(bin_dirs: tuple[Path, ...], class_rel: Path) -> Path | None:
    return next(
        (bdir / class_rel for bdir in bin_dirs if _is_valid_class_file(bdir / class_rel)),
        None,
    )


def _check_class_targets_freshness(
    java_mtime_ns: int,
    bin_dirs: tuple[Path, ...],
    class_rels: Sequence[Path],
) -> str:
    any_missing = False
    for class_rel in class_rels:
        matched = _find_class_file(bin_dirs, class_rel)
        if matched is None:
            any_missing = True
            continue
        try:
            if java_mtime_ns > matched.stat().st_mtime_ns:
                return "stale"
        except OSError:
            any_missing = True
    return "uncertain" if any_missing else "fresh"


def _check_package_info_freshness(
    java_mtime_ns: int,
    bin_dirs: tuple[Path, ...],
    pkg_parts: list[str],
    has_pkg_ann: bool,
) -> str:
    pkg_class = _find_class_file(bin_dirs, Path(*pkg_parts, "package-info.class"))
    if pkg_class is None:
        return "uncertain" if has_pkg_ann else "fresh"
    try:
        return "stale" if java_mtime_ns > pkg_class.stat().st_mtime_ns else "fresh"
    except OSError:
        return "uncertain"


def _check_single_file_freshness(
    resolved: Path,
    *,
    project_root: Path,
    modules: dict[str, JavaModuleContext],
    file_to_module: dict[Path, str],
    test_patterns: tuple[str, ...],
    file_is_test: Mapping[Path, bool] | None,
    parser: Parser,
) -> str:
    mod_key = file_to_module.get(resolved)
    mod = modules.get(mod_key) if mod_key else None
    if mod is None:
        return "uncertain"

    is_test = (
        file_is_test[resolved]
        if file_is_test is not None and resolved in file_is_test
        else is_test_file(resolved, project_root, test_patterns)
    )
    bin_dirs = mod.test_binaries if is_test else mod.main_binaries
    if not bin_dirs:
        return "uncertain"

    try:
        java_mtime_ns = resolved.stat().st_mtime_ns
    except OSError:
        return "uncertain"

    if resolved.name == "module-info.java":
        return _check_class_targets_freshness(java_mtime_ns, bin_dirs, (Path("module-info.class"),))

    pkg, type_names, has_pkg_ann = _extract_java_decl_info(resolved, parser)
    pkg_parts = pkg.split(".") if pkg else []

    if resolved.name == "package-info.java" and not type_names:
        return _check_package_info_freshness(java_mtime_ns, bin_dirs, pkg_parts, has_pkg_ann)

    target_stems = type_names or (resolved.stem,)
    class_rels = tuple(Path(*pkg_parts, f"{stem}.class") for stem in target_stems)
    return _check_class_targets_freshness(java_mtime_ns, bin_dirs, class_rels)


def check_target_bytecode_freshness(
    target_java_files: Sequence[Path],
    *,
    project_root: Path,
    modules: dict[str, JavaModuleContext],
    file_to_module: dict[Path, str],
    test_patterns: tuple[str, ...],
    file_is_test: Mapping[Path, bool] | None = None,
) -> JavaBytecodeFreshness:
    """逐文件核验目标 .java 源码与其对应顶层 .class 字节码的新鲜度

    基于 AST 解析顶层类型声明，严格校验 .class 合法结构与 `java_mtime_ns > class_mtime_ns`；
    无法映射到有效 .class 时标记为 uncertain。
    """
    stale: list[str] = []
    uncertain: list[str] = []
    checked = 0
    parser = Parser(_JAVA_TS_LANGUAGE)

    for raw_file in target_java_files:
        if raw_file.suffix.lower() != ".java":
            continue
        checked += 1
        resolved = resolve_clean_path(raw_file)
        try:
            rel_posix = resolved.relative_to(project_root).as_posix()
        except ValueError:
            rel_posix = resolved.name

        verdict = _check_single_file_freshness(
            resolved,
            project_root=project_root,
            modules=modules,
            file_to_module=file_to_module,
            test_patterns=test_patterns,
            file_is_test=file_is_test,
            parser=parser,
        )
        if verdict == "stale":
            stale.append(rel_posix)
        elif verdict == "uncertain":
            uncertain.append(rel_posix)

    return JavaBytecodeFreshness(
        checked_count=checked,
        stale_files=tuple(sorted(stale)),
        uncertain_files=tuple(sorted(uncertain)),
    )


def _detect_gradle_java_source(build_dir: Path) -> str:
    for fname in ("build.gradle.kts", "build.gradle"):
        f = build_dir / fname
        if not f.is_file():
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for pat in _GRADLE_SOURCE_PATTERNS:
            match = pat.search(text)
            if match:
                return match.group(1)
    return DEFAULT_JAVA_SOURCE


def _scan_gradle_quoted(text: str, start: int) -> int:
    quote = text[start]
    if text[start : start + 3] == quote * 3:
        end = text.find(quote * 3, start + 3)
        return len(text) if end == -1 else end + 3
    idx = start + 1
    while idx < len(text):
        ch = text[idx]
        if ch == "\\" and idx + 1 < len(text):
            idx += 2
            continue
        if ch == quote:
            return idx + 1
        idx += 1
    return len(text)


def _consume_gradle_comment(text: str, idx: int) -> tuple[str, int] | None:
    if text.startswith("//", idx):
        nl = text.find("\n", idx + 2)
        return "", (len(text) if nl == -1 else nl)
    if text.startswith("/*", idx):
        end = text.find("*/", idx + 2)
        block = text[idx:] if end == -1 else text[idx : end + 2]
        replacement = "\n" * block.count("\n") or " "
        return replacement, (len(text) if end == -1 else end + 2)
    return None


def _strip_gradle_comments(text: str) -> str:
    """字符串感知地剥离 Gradle Groovy/Kotlin 注释，同时保留换行边界"""
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in {"'", '"'}:
            end = _scan_gradle_quoted(text, idx)
            out.append(text[idx:end])
            idx = end
            continue
        comment_hit = _consume_gradle_comment(text, idx)
        if comment_hit is not None:
            replacement, idx = comment_hit
            if replacement:
                out.append(replacement)
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _extract_gradle_paren_body(text: str, open_idx: int) -> str | None:
    depth = 0
    idx = open_idx
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in {"'", '"'}:
            idx = _scan_gradle_quoted(text, idx)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : idx]
        idx += 1
    return None


def _extract_groovy_unparen_body(text: str, start: int) -> str:
    parts: list[str] = []
    idx = start
    length = len(text)
    while idx < length:
        nl = text.find("\n", idx)
        line_end = length if nl == -1 else nl
        semi = text.find(";", idx, line_end)
        seg = text[idx : (semi if semi != -1 else line_end)]
        stripped = seg.rstrip()
        if semi != -1:
            parts.append(stripped)
            break
        if stripped.endswith("\\"):
            parts.append(stripped[:-1])
            idx = length if nl == -1 else nl + 1
            continue
        parts.append(stripped)
        if not stripped.endswith(",") or nl == -1:
            break
        idx = nl + 1
    return " ".join(parts)


def _split_top_level_commas(body: str) -> list[str]:
    items: list[str] = []
    start = 0
    idx = 0
    depth = 0
    length = len(body)
    while idx < length:
        ch = body[idx]
        if ch in {"'", '"'}:
            idx = _scan_gradle_quoted(body, idx)
            continue
        if ch in {"(", "[", "{"}:
            depth += 1
        elif ch in {")", "]", "}"}:
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            items.append(body[start:idx])
            start = idx + 1
        idx += 1
    items.append(body[start:])
    return items


def _extract_static_gradle_string(token: str) -> str | None:
    stripped = token.strip()
    if len(stripped) < 2 or stripped[0] != stripped[-1]:
        return None
    quote = stripped[0]
    inner = stripped[1:-1]
    if quote == "'" and "'" not in inner and "\n" not in inner and "\r" not in inner:
        return inner
    if (
        quote == '"'
        and '"' not in inner
        and "$" not in inner
        and "\n" not in inner
        and "\r" not in inner
    ):
        return inner
    return None


def _extract_gradle_include_arg_body(cleaned: str, start_pos: int) -> str | None:
    pos = start_pos
    length = len(cleaned)
    while pos < length and cleaned[pos] in {" ", "\t"}:
        pos += 1
    if pos >= length:
        return None
    if cleaned[pos] == "(":
        return _extract_gradle_paren_body(cleaned, pos)
    if cleaned[pos] in {"'", '"'}:
        return _extract_groovy_unparen_body(cleaned, pos)
    return None


def _resolve_gradle_include_dir(raw_arg: str, build_root: Path) -> tuple[str, Path] | None:
    static_val = _extract_static_gradle_string(raw_arg)
    if not static_val:
        return None
    rel = static_val.lstrip(":").replace(":", "/").strip("/")
    if not rel:
        return None
    sub_dir = resolve_clean_path(build_root / rel)
    if is_subpath(sub_dir, build_root) and sub_dir.is_dir():
        return sub_dir.relative_to(build_root).as_posix(), sub_dir
    return None


def _is_gradle_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _is_standalone_include_at(cleaned: str, idx: int) -> bool:
    if not cleaned.startswith("include", idx):
        return False
    if idx > 0 and (_is_gradle_ident_char(cleaned[idx - 1]) or cleaned[idx - 1] == "."):
        return False
    after_pos = idx + 7
    return after_pos >= len(cleaned) or not _is_gradle_ident_char(cleaned[after_pos])


def _iter_gradle_include_call_ends(cleaned: str) -> list[int]:
    """在字符串字面量之外扫描独立的 `include` 调用终点索引"""
    ends: list[int] = []
    idx = 0
    length = len(cleaned)
    while idx < length:
        if cleaned[idx] in {"'", '"'}:
            idx = _scan_gradle_quoted(cleaned, idx)
            continue
        if _is_standalone_include_at(cleaned, idx):
            idx += 7
            ends.append(idx)
            continue
        idx += 1
    return ends


def _parse_gradle_includes_from_text(text: str, build_root: Path) -> list[tuple[str, Path]]:
    """保守解析 settings.gradle(.kts) 中独立的静态 include 子模块声明"""
    cleaned = _strip_gradle_comments(text)
    found: list[tuple[str, Path]] = []
    for call_end in _iter_gradle_include_call_ends(cleaned):
        body = _extract_gradle_include_arg_body(cleaned, call_end)
        if not body:
            continue
        for raw_arg in _split_top_level_commas(body):
            resolved = _resolve_gradle_include_dir(raw_arg, build_root)
            if resolved is not None:
                found.append(resolved)
    return found


def _discover_gradle_module_dirs(build_root: Path) -> list[tuple[str, Path]]:
    mods: list[tuple[str, Path]] = [(".", build_root)]
    for fname in _GRADLE_AGGREGATOR_MARKERS:
        sf = build_root / fname
        if not sf.is_file():
            continue
        try:
            text = sf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        mods.extend(_parse_gradle_includes_from_text(text, build_root))
    return list(dict.fromkeys(mods))


def _validate_configured_paths(
    raw_items: tuple[str, ...],
    project_root: Path,
    *,
    is_trusted: bool,
    expect_dir: bool,
    extra_invalid: tuple[str, ...] = (),
) -> _ConfiguredPathsResult:
    """全量校验手工配置路径：绝不静默丢弃缺失、非法归档、越界或非法类型条目"""
    valid: list[Path] = []
    invalid: list[str] = list(extra_invalid)
    for raw in raw_items:
        cand = Path(raw).expanduser()
        if not cand.is_absolute():
            cand = project_root / cand
        if not is_trusted:
            try:
                resolved = ensure_within_root(cand, project_root)
            except CodeQualityMcpError:
                invalid.append(raw)
                continue
        else:
            resolved = resolve_clean_path(cand)
        is_valid = (
            (resolved.is_dir() and _has_class_files(resolved))
            if expect_dir
            else _is_valid_java_library_path(resolved)
        )
        if is_valid:
            valid.append(resolved)
        else:
            invalid.append(raw)
    return _ConfiguredPathsResult(
        valid_paths=tuple(dict.fromkeys(valid)),
        invalid_entries=tuple(dict.fromkeys(invalid)),
    )


def _partition_configured_binaries_for_module(
    bin_paths: tuple[Path, ...],
    rel_key: str,
    module_dirs: dict[str, Path],
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """区分可证明归属当前模块的字节码目录（用于新鲜度核验）与跨模块/外部补充目录

    仅当目录最内层归属恰好等于当前模块时才纳入本模块 owned binaries；
    归属其他模块或无法确定模块归属的目录仅进入 extra_binaries 供 SLOOP 语义参考，
    绝不用于通过本模块目标文件的新鲜度核验。
    """
    ordered = sorted(module_dirs.items(), key=lambda kv: len(kv[1].parts), reverse=True)
    owned: list[Path] = []
    extra: list[Path] = []
    for bdir in bin_paths:
        owner: str | None = None
        for m_key, m_dir in ordered:
            if is_subpath(bdir, m_dir):
                owner = m_key
                break
        if owner == rel_key:
            owned.append(bdir)
        else:
            extra.append(bdir)
    return tuple(dict.fromkeys(owned)), tuple(dict.fromkeys(extra))


def _format_invalid_config_error(label: str, invalid: tuple[str, ...]) -> str:
    sample = ", ".join(invalid[:3])
    return f"手工配置项 {label} 包含无效或缺失路径: {sample}"


def _evaluate_manual_dep_status(
    complete_decl: _ConfiguredPathsResult,
    extra_decl: _ConfiguredPathsResult,
    *,
    label: str,
) -> tuple[str, tuple[Path, ...], str | None]:
    """区分完整手工 classpath 声明（libraries）与仅补充提示（extra_libraries）"""
    merged = tuple(dict.fromkeys((*complete_decl.valid_paths, *extra_decl.valid_paths)))
    all_invalid = (*complete_decl.invalid_entries, *extra_decl.invalid_entries)
    if all_invalid:
        return "failed", merged, _format_invalid_config_error(label, all_invalid)
    if complete_decl.valid_paths:
        return "resolved_non_empty", merged, None
    return "unknown", merged, None


def _assign_files_to_modules(
    target_java_files: Sequence[Path],
    module_dirs: dict[str, Path],
) -> dict[Path, str]:
    """按最内层模块目录路径精确归属目标文件；无法证明归属的文件绝不默认绑到根模块"""
    ordered = sorted(module_dirs.items(), key=lambda kv: len(kv[1].parts), reverse=True)
    mapping: dict[Path, str] = {}
    for jf in target_java_files:
        resolved = resolve_clean_path(jf)
        for rel_key, mdir in ordered:
            if is_subpath(resolved, mdir):
                mapping[resolved] = rel_key
                break
    return mapping


def _detect_gradle_module_binaries(mdir: Path) -> tuple[list[Path], list[Path]]:
    main_bins = [
        resolve_clean_path(cand)
        for cand in (
            mdir / "build" / "classes" / "java" / "main",
            mdir / "build" / "classes" / "main",
        )
        if _has_class_files(cand)
    ]
    test_bins = [
        resolve_clean_path(cand)
        for cand in (
            mdir / "build" / "classes" / "java" / "test",
            mdir / "build" / "classes" / "test",
        )
        if _has_class_files(cand)
    ]
    return main_bins, test_bins


def _build_gradle_or_plain_modules(
    build_root: Path,
    *,
    build_tool: str,
    project_cfg: ProjectConfig,
    is_trusted: bool,
    discovery_error: str | None = None,
) -> dict[str, JavaModuleContext]:
    mod_entries = (
        _discover_gradle_module_dirs(build_root) if build_tool == "gradle" else [(".", build_root)]
    )
    module_dirs = dict(mod_entries)
    cfg_main_bins = _validate_configured_paths(
        project_cfg.java.binaries,
        build_root,
        is_trusted=is_trusted,
        expect_dir=True,
        extra_invalid=project_cfg.java.invalid_binary_entries,
    )
    cfg_test_bins = _validate_configured_paths(
        project_cfg.java.test_binaries,
        build_root,
        is_trusted=is_trusted,
        expect_dir=True,
        extra_invalid=project_cfg.java.invalid_test_binary_entries,
    )
    cfg_libs = _validate_configured_paths(
        project_cfg.java.libraries,
        build_root,
        is_trusted=is_trusted,
        expect_dir=False,
        extra_invalid=project_cfg.java.invalid_library_entries,
    )
    cfg_extra_libs = _validate_configured_paths(
        project_cfg.java.extra_libraries, build_root, is_trusted=is_trusted, expect_dir=False
    )
    cfg_tlibs = _validate_configured_paths(
        project_cfg.java.test_libraries,
        build_root,
        is_trusted=is_trusted,
        expect_dir=False,
        extra_invalid=project_cfg.java.invalid_test_library_entries,
    )
    cfg_extra_tlibs = _validate_configured_paths(
        project_cfg.java.extra_test_libraries, build_root, is_trusted=is_trusted, expect_dir=False
    )

    c_status, merged_c_libs, c_err = _evaluate_manual_dep_status(
        cfg_libs, cfg_extra_libs, label="libraries/extra_libraries"
    )
    t_status, merged_t_libs, t_err = _evaluate_manual_dep_status(
        cfg_tlibs, cfg_extra_tlibs, label="test_libraries/extra_test_libraries"
    )
    if discovery_error is not None:
        c_status = "failed"
        t_status = "failed"
    eff_err = discovery_error or c_err or t_err
    root_source = project_cfg.java.source_version or (
        _detect_gradle_java_source(build_root) if build_tool == "gradle" else DEFAULT_JAVA_SOURCE
    )

    result: dict[str, JavaModuleContext] = {}
    for rel_key, mdir in mod_entries:
        main_bins, test_bins = (
            _detect_gradle_module_binaries(mdir) if build_tool == "gradle" else ([], [])
        )
        owned_main, extra_main = _partition_configured_binaries_for_module(
            cfg_main_bins.valid_paths, rel_key, module_dirs
        )
        owned_test, extra_test = _partition_configured_binaries_for_module(
            cfg_test_bins.valid_paths, rel_key, module_dirs
        )
        main_bins.extend(owned_main)
        test_bins.extend(owned_test)
        src_ver = project_cfg.java.source_version or (
            _detect_gradle_java_source(mdir) if build_tool == "gradle" else root_source
        )
        result[rel_key] = JavaModuleContext(
            module_rel_path=rel_key,
            module_dir=mdir,
            pom_path=None,
            packaging="jar",
            java_source=src_ver,
            main_binaries=tuple(dict.fromkeys(main_bins)),
            extra_binaries=extra_main,
            test_binaries=tuple(dict.fromkeys(test_bins)),
            extra_test_binaries=extra_test,
            compile_libraries=merged_c_libs,
            test_libraries=merged_t_libs,
            dependencies_status=c_status,
            test_dependencies_status=t_status,
            classpath_error=eff_err,
        )
    return result


@dataclass(frozen=True, slots=True)
class _MavenResolveEnv:
    build_root: Path
    reactor: dict[str, _ParsedMavenModule]
    eff_models: dict[str, _EffectivePomModel]
    touched_keys: set[str]
    test_touched_mods: set[str]
    app_config: AppConfig
    allow_wrapper: bool
    allow_online_export: bool
    timeout_sec: float
    project_cfg: ProjectConfig
    is_trusted: bool
    settings_file: Path | None
    local_repo_override: Path | None
    eff_repo: Path
    eff_home: Path
    cfg_main_bins: _ConfiguredPathsResult
    cfg_test_bins: _ConfiguredPathsResult
    cfg_supp_libs: _ConfiguredPathsResult
    cfg_supp_tlibs: _ConfiguredPathsResult


def _build_broken_root_pom_fallback(
    build_root: Path,
    project_cfg: ProjectConfig,
    *,
    is_trusted: bool,
) -> dict[str, JavaModuleContext]:
    cfg_main_bins = _validate_configured_paths(
        project_cfg.java.binaries, build_root, is_trusted=is_trusted, expect_dir=True
    )
    cfg_test_bins = _validate_configured_paths(
        project_cfg.java.test_binaries, build_root, is_trusted=is_trusted, expect_dir=True
    )
    main_dir = build_root / "target" / "classes"
    test_dir = build_root / "target" / "test-classes"
    main_bins = tuple(
        dict.fromkeys(
            (
                *((resolve_clean_path(main_dir),) if _has_class_files(main_dir) else ()),
                *cfg_main_bins.valid_paths,
            )
        )
    )
    test_bins = tuple(
        dict.fromkeys(
            (
                *((resolve_clean_path(test_dir),) if _has_class_files(test_dir) else ()),
                *cfg_test_bins.valid_paths,
            )
        )
    )
    return {
        ".": JavaModuleContext(
            module_rel_path=".",
            module_dir=build_root,
            pom_path=build_root / POM_XML_NAME,
            packaging="unknown",
            java_source=project_cfg.java.source_version or DEFAULT_JAVA_SOURCE,
            main_binaries=main_bins,
            test_binaries=test_bins,
            dependencies_status="failed",
            test_dependencies_status="failed",
            classpath_error="根 pom.xml 解析失败，无法推导 Maven 模块与依赖结构",
        )
    }


def _find_binary_owner_module(
    bdir: Path,
    ordered_modules: Sequence[tuple[str, Path]],
) -> str | None:
    for m_key, m_dir in ordered_modules:
        if is_subpath(bdir, m_dir):
            return m_key
    return None


def _classify_configured_main_binary(
    owner: str | None,
    *,
    rel_key: str,
    reactor: dict[str, _ParsedMavenModule],
    compile_sib_keys: frozenset[str],
    test_sib_keys: frozenset[str],
) -> str | None:
    if owner == rel_key:
        return "owned_main"
    if owner is None or reactor[owner].packaging == "pom":
        return "extra_main"
    if owner in compile_sib_keys:
        return "extra_main"
    if owner in test_sib_keys:
        return "extra_test"
    return None


def _classify_configured_test_binary(
    owner: str | None,
    *,
    rel_key: str,
    reactor: dict[str, _ParsedMavenModule],
    allowed_test_sibs: frozenset[str],
) -> str | None:
    if owner == rel_key:
        return "owned_test"
    if owner is None or reactor[owner].packaging == "pom" or owner in allowed_test_sibs:
        return "extra_test"
    return None


def _partition_maven_configured_binaries(
    cfg_main_bins: tuple[Path, ...],
    cfg_test_bins: tuple[Path, ...],
    *,
    rel_key: str,
    reactor: dict[str, _ParsedMavenModule],
    compile_sib_keys: frozenset[str],
    test_sib_keys: frozenset[str],
) -> tuple[tuple[Path, ...], tuple[Path, ...], tuple[Path, ...], tuple[Path, ...]]:
    """按模块归属与 Maven 依赖作用域约束分配手工配置的 binaries / test_binaries

    属于 reactor 内其他非聚合模块的目录必须服从当前模块的 Maven 依赖作用域：
    - 仅合法 compile/provided 兄弟模块目录允许作为主分析补充字节码；
    - 仅合法 test 兄弟模块目录允许作为测试分析补充字节码，绝不绕过隔离污染生产分析；
    - 既非自身又无依赖关系（或被排除）的其他模块目录直接忽略；
    - 不属于任何其他业务子模块的合法外部补充目录仍保留为语义参考。
    """
    ordered = sorted(
        ((k, m.module_dir) for k, m in reactor.items()),
        key=lambda kv: len(kv[1].parts),
        reverse=True,
    )
    buckets: dict[str, list[Path]] = {
        "owned_main": [],
        "extra_main": [],
        "owned_test": [],
        "extra_test": [],
    }
    for bdir in cfg_main_bins:
        owner = _find_binary_owner_module(bdir, ordered)
        target = _classify_configured_main_binary(
            owner,
            rel_key=rel_key,
            reactor=reactor,
            compile_sib_keys=compile_sib_keys,
            test_sib_keys=test_sib_keys,
        )
        if target is not None:
            buckets[target].append(bdir)

    allowed_test_sibs = compile_sib_keys | test_sib_keys
    for bdir in cfg_test_bins:
        owner = _find_binary_owner_module(bdir, ordered)
        target = _classify_configured_test_binary(
            owner,
            rel_key=rel_key,
            reactor=reactor,
            allowed_test_sibs=allowed_test_sibs,
        )
        if target is not None:
            buckets[target].append(bdir)

    return (
        tuple(dict.fromkeys(buckets["owned_main"])),
        tuple(dict.fromkeys(buckets["extra_main"])),
        tuple(dict.fromkeys(buckets["owned_test"])),
        tuple(dict.fromkeys(buckets["extra_test"])),
    )


def _partition_maven_configured_libraries(
    cfg_c_libs: tuple[Path, ...],
    cfg_t_libs: tuple[Path, ...],
    *,
    rel_key: str,
    reactor: dict[str, _ParsedMavenModule],
    compile_sib_keys: frozenset[str],
    test_sib_keys: frozenset[str],
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """对以 libraries/extra_libraries 传入的 reactor 内部模块路径施加与 binaries 相同的作用域约束"""
    ordered = sorted(
        ((k, m.module_dir) for k, m in reactor.items()),
        key=lambda kv: len(kv[1].parts),
        reverse=True,
    )
    allowed_c: list[Path] = []
    allowed_t: list[Path] = []
    for item in cfg_c_libs:
        owner = _find_binary_owner_module(item, ordered)
        target = _classify_configured_main_binary(
            owner,
            rel_key=rel_key,
            reactor=reactor,
            compile_sib_keys=compile_sib_keys,
            test_sib_keys=test_sib_keys,
        )
        if target in {"owned_main", "extra_main"}:
            allowed_c.append(item)
        elif target == "extra_test":
            allowed_t.append(item)

    allowed_test_sibs = compile_sib_keys | test_sib_keys
    for item in cfg_t_libs:
        owner = _find_binary_owner_module(item, ordered)
        target = _classify_configured_test_binary(
            owner,
            rel_key=rel_key,
            reactor=reactor,
            allowed_test_sibs=allowed_test_sibs,
        )
        if target in {"owned_test", "extra_test"}:
            allowed_t.append(item)

    return tuple(dict.fromkeys(allowed_c)), tuple(dict.fromkeys(allowed_t))


async def _build_single_maven_module_context(
    rel_key: str,
    parsed_mod: _ParsedMavenModule,
    env: _MavenResolveEnv,
) -> JavaModuleContext:
    src_ver = env.project_cfg.java.source_version or _resolve_inherited_java_source(
        parsed_mod, env.build_root, env.reactor
    )
    main_bin_dir = parsed_mod.module_dir / "target" / "classes"
    test_bin_dir = parsed_mod.module_dir / "target" / "test-classes"
    auto_main = (resolve_clean_path(main_bin_dir),) if _has_class_files(main_bin_dir) else ()
    auto_test = (resolve_clean_path(test_bin_dir),) if _has_class_files(test_bin_dir) else ()
    sib_main, sib_test, compile_sib_keys, test_sib_keys = _resolve_sibling_binaries(
        parsed_mod, env.build_root, env.reactor, env.eff_models
    )
    owned_cfg_main, _, owned_cfg_test, _ = _partition_maven_configured_binaries(
        env.cfg_main_bins.valid_paths,
        env.cfg_test_bins.valid_paths,
        rel_key=rel_key,
        reactor=env.reactor,
        compile_sib_keys=compile_sib_keys,
        test_sib_keys=test_sib_keys,
    )
    main_bins = tuple(dict.fromkeys((*auto_main, *owned_cfg_main)))
    test_bins = tuple(dict.fromkeys((*auto_test, *owned_cfg_test)))

    c_status = "unknown"
    c_libs: tuple[Path, ...] = ()
    t_status = "unknown"
    t_libs: tuple[Path, ...] = ()
    cache_hit = False
    cp_err: str | None = None

    if rel_key in env.touched_keys and parsed_mod.packaging != "pom" and (main_bins or test_bins):
        (
            c_status,
            c_libs,
            t_status,
            t_libs,
            cache_hit,
            cp_err,
        ) = await _resolve_module_maven_classpath(
            build_root=env.build_root,
            mod=parsed_mod,
            all_modules=env.reactor,
            cache_dir=env.app_config.paths.cache_dir,
            allow_wrapper=env.allow_wrapper,
            allow_online_export=env.allow_online_export,
            timeout_sec=env.timeout_sec,
            project_cfg=env.project_cfg,
            is_trusted=env.is_trusted,
            need_test_scope=(rel_key in env.test_touched_mods),
            settings_file=env.settings_file,
            local_repo_override=env.local_repo_override,
            home_dir=env.eff_home,
        )

    eff_sib_main, eff_compile_sib_keys = _reconcile_siblings_with_maven_export(
        rel_key=rel_key,
        static_bins=sib_main,
        static_keys=compile_sib_keys,
        export_status=c_status,
        exported_libs=c_libs,
        reactor=env.reactor,
        eff_models=env.eff_models,
        eff_repo=env.eff_repo,
    )
    eff_sib_test, eff_test_sib_keys = _reconcile_siblings_with_maven_export(
        rel_key=rel_key,
        static_bins=sib_test,
        static_keys=test_sib_keys,
        export_status=t_status,
        exported_libs=t_libs,
        reactor=env.reactor,
        eff_models=env.eff_models,
        eff_repo=env.eff_repo,
    )
    _, extra_cfg_main, _, extra_cfg_test = _partition_maven_configured_binaries(
        env.cfg_main_bins.valid_paths,
        env.cfg_test_bins.valid_paths,
        rel_key=rel_key,
        reactor=env.reactor,
        compile_sib_keys=eff_compile_sib_keys,
        test_sib_keys=eff_test_sib_keys,
    )
    allowed_supp_c, allowed_supp_t = _partition_maven_configured_libraries(
        env.cfg_supp_libs.valid_paths,
        env.cfg_supp_tlibs.valid_paths,
        rel_key=rel_key,
        reactor=env.reactor,
        compile_sib_keys=eff_compile_sib_keys,
        test_sib_keys=eff_test_sib_keys,
    )

    # Maven 工程中手工 libraries/extra_libraries 仅作为补充依赖：
    # 全量校验失败时降为 failed，成功时绝不自行把 Maven 的 unknown 提升为 resolved_non_empty
    merged_c_libs = tuple(dict.fromkeys((*c_libs, *allowed_supp_c)))
    merged_t_libs = tuple(dict.fromkeys((*t_libs, *allowed_supp_t)))
    if env.cfg_supp_libs.invalid_entries:
        c_status = "failed"
        cp_err = cp_err or _format_invalid_config_error(
            "libraries/extra_libraries", env.cfg_supp_libs.invalid_entries
        )
    if env.cfg_supp_tlibs.invalid_entries:
        t_status = "failed"
        cp_err = cp_err or _format_invalid_config_error(
            "test_libraries/extra_test_libraries", env.cfg_supp_tlibs.invalid_entries
        )

    return JavaModuleContext(
        module_rel_path=rel_key,
        module_dir=parsed_mod.module_dir,
        pom_path=parsed_mod.pom_path,
        packaging=parsed_mod.packaging,
        java_source=src_ver,
        main_binaries=main_bins,
        sibling_binaries=eff_sib_main,
        extra_binaries=extra_cfg_main,
        test_binaries=test_bins,
        sibling_test_binaries=eff_sib_test,
        extra_test_binaries=extra_cfg_test,
        compile_libraries=merged_c_libs,
        test_libraries=merged_t_libs,
        dependencies_status=c_status,
        test_dependencies_status=t_status,
        classpath_cache_hit=cache_hit,
        classpath_error=cp_err,
    )


async def _resolve_maven_project_modules(
    build_root: Path,
    java_targets: list[Path],
    *,
    file_is_test: Mapping[Path, bool],
    app_config: AppConfig,
    allow_wrapper: bool,
    allow_online_export: bool,
    timeout_sec: float,
    project_cfg: ProjectConfig,
    is_trusted: bool,
    eff_home: Path,
) -> tuple[dict[str, JavaModuleContext], dict[Path, str], str | None]:
    reactor = _discover_maven_reactor(build_root)
    if not reactor:
        fallback = _build_broken_root_pom_fallback(build_root, project_cfg, is_trusted=is_trusted)
        return fallback, dict.fromkeys(java_targets, "."), None

    settings_file, local_repo_override, settings_source = _discover_maven_settings_and_repo(
        build_root, project_cfg, is_trusted=is_trusted, home_dir=eff_home
    )
    eff_repo = resolve_clean_path(
        local_repo_override or _parse_local_repo_from_settings(settings_file, eff_home)
    )
    eff_models = {k: _build_effective_pom_model(m, build_root, reactor) for k, m in reactor.items()}
    file_to_mod = _assign_files_to_modules(
        java_targets, {k: m.module_dir for k, m in reactor.items()}
    )
    supp_c = _validate_configured_paths(
        (*project_cfg.java.libraries, *project_cfg.java.extra_libraries),
        build_root,
        is_trusted=is_trusted,
        expect_dir=False,
        extra_invalid=project_cfg.java.invalid_library_entries,
    )
    supp_t = _validate_configured_paths(
        (*project_cfg.java.test_libraries, *project_cfg.java.extra_test_libraries),
        build_root,
        is_trusted=is_trusted,
        expect_dir=False,
        extra_invalid=project_cfg.java.invalid_test_library_entries,
    )
    env = _MavenResolveEnv(
        build_root=build_root,
        reactor=reactor,
        eff_models=eff_models,
        touched_keys=set(file_to_mod.values()) if file_to_mod else set(reactor.keys()),
        test_touched_mods={
            file_to_mod[jf]
            for jf in java_targets
            if jf in file_to_mod and file_is_test.get(jf, False)
        },
        app_config=app_config,
        allow_wrapper=allow_wrapper,
        allow_online_export=allow_online_export,
        timeout_sec=timeout_sec,
        project_cfg=project_cfg,
        is_trusted=is_trusted,
        settings_file=settings_file,
        local_repo_override=local_repo_override,
        eff_repo=eff_repo,
        eff_home=eff_home,
        cfg_main_bins=_validate_configured_paths(
            project_cfg.java.binaries,
            build_root,
            is_trusted=is_trusted,
            expect_dir=True,
            extra_invalid=project_cfg.java.invalid_binary_entries,
        ),
        cfg_test_bins=_validate_configured_paths(
            project_cfg.java.test_binaries,
            build_root,
            is_trusted=is_trusted,
            expect_dir=True,
            extra_invalid=project_cfg.java.invalid_test_binary_entries,
        ),
        cfg_supp_libs=supp_c,
        cfg_supp_tlibs=supp_t,
    )

    modules: dict[str, JavaModuleContext] = {}
    for rel_key, parsed_mod in reactor.items():
        modules[rel_key] = await _build_single_maven_module_context(rel_key, parsed_mod, env)
    return modules, file_to_mod, settings_source


def _pom_declares_module_covering(pom_path: Path, target_dir: Path) -> bool:
    """精确判断给定父 pom.xml 的 reactor 模块集合是否包含 target_dir"""
    if not pom_path.is_file():
        return False
    try:
        root = ET.fromstring(pom_path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ET.ParseError):
        return False
    pom_dir = resolve_clean_path(pom_path.parent)
    resolved_target = resolve_clean_path(target_dir)
    for sub in _extract_pom_submodules(root):
        sub_dir = resolve_clean_path(pom_dir / sub)
        if sub_dir == resolved_target:
            return True
        if is_subpath(sub_dir, pom_dir) and is_subpath(resolved_target, sub_dir):
            reactor = _discover_maven_reactor(pom_dir)
            return any(m.module_dir == resolved_target for m in reactor.values())
    return False


def _gradle_settings_covers_module(settings_dir: Path, target_dir: Path) -> bool:
    if not any((settings_dir / m).is_file() for m in _GRADLE_AGGREGATOR_MARKERS):
        return False
    resolved_target = resolve_clean_path(target_dir)
    return any(mdir == resolved_target for _, mdir in _discover_gradle_module_dirs(settings_dir))


def _promote_build_root_within_repo(nearest: Path, build_tool: str, repo_root: Path) -> Path:
    """仅当祖先构建文件明确声明包含当前子模块时，才向上提升至聚合根（含 repo_root）"""
    promoted = nearest
    cursor = nearest.parent
    while is_subpath(cursor, repo_root) and cursor != promoted:
        is_mvn_agg = build_tool == "maven" and _pom_declares_module_covering(
            cursor / POM_XML_NAME, promoted
        )
        is_gradle_agg = build_tool == "gradle" and _gradle_settings_covers_module(cursor, promoted)
        if is_mvn_agg or is_gradle_agg:
            promoted = cursor
        if cursor == repo_root or cursor.parent == cursor:
            break
        cursor = cursor.parent
    return promoted


def _find_build_root_for_file(java_file: Path, repo_root: Path) -> tuple[Path, str]:
    """为单个 Java 目标文件定位其所属的最近合法构建根及构建类型"""
    cursor = java_file.parent
    while is_subpath(cursor, repo_root):
        if (cursor / POM_XML_NAME).is_file():
            return _promote_build_root_within_repo(cursor, "maven", repo_root), "maven"
        if any((cursor / m).is_file() for m in _GRADLE_MARKERS):
            return _promote_build_root_within_repo(cursor, "gradle", repo_root), "gradle"
        if cursor == repo_root or cursor.parent == cursor:
            break
        cursor = cursor.parent
    return repo_root, "plain"


def _discover_java_build_root(
    repo_root: Path,
    java_targets: Sequence[Path],
) -> tuple[Path, str, str | None]:
    """逐目标文件独立归属构建根：防止独立内层工程或混合普通源码被错误归入外层工程"""
    if not java_targets:
        if (repo_root / POM_XML_NAME).is_file():
            return repo_root, "maven", None
        if any((repo_root / m).is_file() for m in _GRADLE_MARKERS):
            return repo_root, "gradle", None
        return repo_root, "plain", None

    found: set[tuple[Path, str]] = {_find_build_root_for_file(jf, repo_root) for jf in java_targets}
    if len(found) == 1:
        broot, btool = next(iter(found))
        return broot, btool, None

    return (
        repo_root,
        "plain",
        "目标文件跨越多个独立的 Java 构建上下文（含未纳入聚合的嵌套工程或混合普通源码），"
        "请按单个构建目录分别分析",
    )


def _has_jdk_version_mismatch(
    modules: dict[str, JavaModuleContext],
    file_to_mod: dict[Path, str],
    jdk_major: int | None,
) -> bool:
    if jdk_major is None:
        return False
    touched_sources = {
        modules[mkey].java_source
        for mkey in (set(file_to_mod.values()) or set(modules.keys()))
        if mkey in modules
    }
    return any(sv.isdigit() and int(sv) != jdk_major for sv in touched_sources)


async def resolve_java_project_context(
    project_root: Path,
    target_files: Sequence[Path],
    *,
    app_config: AppConfig,
    project_cfg: ProjectConfig,
    bundled_java_bin: Path | None,
    home_dir: Path | None = None,
) -> JavaProjectContext:
    """在 SLOOP 锁外解析 Java 项目构建上下文、模块依赖与目标字节码新鲜度

    独立识别仓库根与内层 Maven/Gradle 构建聚合根，统一一次性计算目标文件的生产/测试归属，
    并按文件 stat 轻量热读用户全局 config.json 的最新项目级信任授权。
    """
    resolved_root = resolve_clean_path(project_root)
    eff_home = resolve_clean_path(home_dir or Path.home())
    java_targets = [resolve_clean_path(p) for p in target_files if p.suffix.lower() == ".java"]

    build_root, build_tool, discovery_error = _discover_java_build_root(resolved_root, java_targets)
    # 始终按实际构建根统一加载 Java 构建配置（同时支持 .code-quality.toml 与 pyproject.toml），
    # 严禁将外层未信任仓库的 Java 配置（如 jdk_home）混入内层已信任构建根
    eff_project_cfg = (
        load_project_config(build_root) if build_root != resolved_root else project_cfg
    )
    # 一次性基于实际构建根与构建根配置判定全部目标文件的生产/测试属性，全链路共享同一真值
    file_is_test = {
        jf: is_test_file(jf, build_root, eff_project_cfg.test_patterns) for jf in java_targets
    }

    trust_policy = load_java_trust_policy(app_config.paths.config_file)
    trusted, allow_wrapper, allow_online = resolve_project_trust(build_root, trust_policy)

    jdk_home, jdk_major, jdk_source = resolve_java_jdk_home(
        bundled_java_bin=bundled_java_bin,
        project_jdk_override=eff_project_cfg.java.jdk_home,
        allow_project_override=trusted,
    )

    if build_tool == "maven":
        modules, file_to_mod, settings_source = await _resolve_maven_project_modules(
            build_root,
            java_targets,
            file_is_test=file_is_test,
            app_config=app_config,
            allow_wrapper=allow_wrapper,
            allow_online_export=allow_online,
            timeout_sec=float(trust_policy.classpath_timeout_sec),
            project_cfg=eff_project_cfg,
            is_trusted=trusted,
            eff_home=eff_home,
        )
    else:
        settings_source = None
        modules = _build_gradle_or_plain_modules(
            build_root,
            build_tool=build_tool,
            project_cfg=eff_project_cfg,
            is_trusted=trusted,
            discovery_error=discovery_error,
        )
        file_to_mod = _assign_files_to_modules(
            java_targets, {k: m.module_dir for k, m in modules.items()}
        )

    freshness = check_target_bytecode_freshness(
        java_targets,
        project_root=resolved_root,
        modules=modules,
        file_to_module=file_to_mod,
        test_patterns=eff_project_cfg.test_patterns,
        file_is_test=file_is_test,
    )
    mismatch = _has_jdk_version_mismatch(modules, file_to_mod, jdk_major)

    return JavaProjectContext(
        build_tool=build_tool,
        build_root=build_root,
        is_trusted=trusted,
        jdk_home=jdk_home,
        jdk_major=jdk_major,
        jdk_source=jdk_source,
        jdk_version_mismatch=mismatch,
        maven_settings_source=settings_source,
        modules=modules,
        file_to_module=file_to_mod,
        file_is_test=file_is_test,
        effective_test_patterns=eff_project_cfg.test_patterns,
        freshness=freshness,
        build_discovery_error=discovery_error,
    )


def _scope_dir_matches_project(scope_dir: Path, resolved_project: Path) -> bool:
    for entry in scope_dir.glob(_JSON_GLOB):
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        raw_root = data.get("buildRoot") if isinstance(data, dict) else None
        if isinstance(raw_root, str) and raw_root:
            with contextlib.suppress(OSError):
                if is_subpath(resolve_clean_path(raw_root), resolved_project):
                    return True
    return False


def clear_java_classpath_cache(cache_dir: Path, project_root: Path | None = None) -> int:
    """清理指定项目（含其内层嵌套构建根）或全部项目的 Java classpath 磁盘正负缓存"""
    base = cache_dir / "java_classpath"
    if not base.is_dir():
        return 0
    if project_root is None:
        count = sum(1 for p in base.rglob(_JSON_GLOB) if p.is_file())
        shutil.rmtree(base, ignore_errors=True)
        return count

    resolved = resolve_clean_path(project_root)
    direct_hash = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    targets = [
        child
        for child in base.iterdir()
        if child.is_dir()
        and child.name != "tmp"
        and (child.name == direct_hash or _scope_dir_matches_project(child, resolved))
    ]
    removed = 0
    for child in targets:
        removed += sum(1 for p in child.glob(_JSON_GLOB) if p.is_file())
        shutil.rmtree(child, ignore_errors=True)
    return removed
