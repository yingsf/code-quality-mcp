"""Java 构建上下文推导、严格新鲜度核验、四态依赖校验、兄弟模块作用域与 JDK 发现单测"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from code_quality_mcp.backends.sonar_sloop.backend import _build_java_context_metadata
from code_quality_mcp.backends.sonar_sloop.process import (
    SloopAnalysisOutcome,
    SloopBatchLogSummary,
)
from code_quality_mcp.config import (
    DEFAULT_TEST_PATTERNS,
    AppConfig,
    load_project_config,
    mutate_trusted_projects,
    resolve_app_paths,
)
from code_quality_mcp.core.java_project import (
    JavaModuleContext,
    check_target_bytecode_freshness,
    clear_java_classpath_cache,
    resolve_java_jdk_home,
    resolve_java_project_context,
)
from code_quality_mcp.core.path_utils import is_test_file
from code_quality_mcp.errors import CodeQualityMcpError
from code_quality_mcp.runtime.assets import probe_java_version

# 真实 JVM 可加载的最小合法 Java 17 ClassFile（等价于 `public interface Stub {}`，56 字节）
_VALID_CLASS_BYTES = bytes.fromhex(
    "cafebabe0000003d0005"
    "07000201000453747562"
    "0700040100106a6176612f6c616e672f4f626a656374"
    "0601000100030000000000000000"
)


def _write_pom(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'<project xmlns="http://maven.apache.org/POM/4.0.0">{body}</project>',
        encoding="utf-8",
    )


def _write_valid_jar(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")


def _write_valid_jmod(path: Path) -> None:
    import io

    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("classes/module-info.class", _VALID_CLASS_BYTES)
    path.write_bytes(b"JM\x01\x00" + buf.getvalue())


def test_strict_target_bytecode_freshness_catches_500ms_stale_despite_newer_sibling(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "fresh_proj"
    app_java = proj / "src" / "main" / "java" / "com" / "acme" / "App.java"
    lib_java = proj / "src" / "main" / "java" / "com" / "acme" / "Lib.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")
    lib_java.write_text("package com.acme;\npublic class Lib {}\n", encoding="utf-8")

    classes_dir = proj / "target" / "classes"
    app_cls = classes_dir / "com" / "acme" / "App.class"
    lib_cls = classes_dir / "com" / "acme" / "Lib.class"
    app_cls.parent.mkdir(parents=True)
    app_cls.write_bytes(_VALID_CLASS_BYTES)
    lib_cls.write_bytes(_VALID_CLASS_BYTES)

    # App.class = T0, App.java = T0 + 500ms（已过时）, Lib.class = T0 + 2000ms（兄弟类更新）
    base_ns = 1_700_000_000_000_000_000
    os.utime(app_cls, ns=(base_ns, base_ns))
    os.utime(app_java, ns=(base_ns + 500_000_000, base_ns + 500_000_000))
    os.utime(lib_java, ns=(base_ns, base_ns))
    os.utime(lib_cls, ns=(base_ns + 2_000_000_000, base_ns + 2_000_000_000))

    mod = JavaModuleContext(
        module_rel_path=".",
        module_dir=proj.resolve(),
        pom_path=None,
        packaging="jar",
        java_source="17",
        main_binaries=(classes_dir.resolve(),),
    )
    report = check_target_bytecode_freshness(
        [app_java.resolve(), lib_java.resolve()],
        project_root=proj.resolve(),
        modules={".": mod},
        file_to_module={app_java.resolve(): ".", lib_java.resolve(): "."},
        test_patterns=(),
    )
    assert report.is_clean is False
    assert "src/main/java/com/acme/App.java" in report.stale_files
    assert "src/main/java/com/acme/Lib.java" not in report.stale_files


def test_discover_jdk_rejects_macos_placeholder_root_slash(tmp_path: Path) -> None:
    # 模拟 macOS /usr/bin/javac 上溯两级得到 "/" 的陷阱
    fake_bundled_dir = tmp_path / "bundled_jre"
    (fake_bundled_dir / "bin").mkdir(parents=True)
    (fake_bundled_dir / "lib").mkdir(parents=True)
    bundled_java = fake_bundled_dir / "bin" / "java"
    bundled_java.write_text("#!/bin/sh\n", encoding="utf-8")
    (fake_bundled_dir / "lib" / "jrt-fs.jar").write_bytes(b"zip")

    with (
        patch.dict(os.environ, {"JAVA_HOME": ""}, clear=False),
        patch("code_quality_mcp.core.java_project.shutil.which", return_value="/usr/bin/javac"),
        patch("code_quality_mcp.core.java_project.probe_java_version", return_value=(21, "21.0.2")),
    ):
        jdk_home, jdk_major, source = resolve_java_jdk_home(
            bundled_java_bin=bundled_java,
        )

    assert jdk_home == fake_bundled_dir.resolve()
    assert jdk_major == 21
    assert source == "bundled_jre"


async def test_untrusted_maven_never_executes_subprocess_and_resolves_sibling_scopes(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "multi_scope"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>parent</artifactId><version>1.0</version>"
        "<packaging>pom</packaging><properties><maven.compiler.release>17</maven.compiler.release>"
        "</properties><modules><module>lib</module><module>test-helper</module>"
        "<module>app</module></modules>",
    )
    _write_pom(
        proj / "lib" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>lib</artifactId><version>1.0</version>",
    )
    _write_pom(
        proj / "test-helper" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>test-helper</artifactId><version>1.0</version>",
    )
    _write_pom(
        proj / "app" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
        "<dependencies>"
        "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version></dependency>"
        "<dependency><groupId>com.acme</groupId><artifactId>test-helper</artifactId>"
        "<version>1.0</version><scope>test</scope></dependency>"
        "</dependencies>",
    )

    for mod_name, cls_name in (("lib", "Lib"), ("test-helper", "TestHelper"), ("app", "App")):
        cls = proj / mod_name / "target" / "classes" / "com" / "acme" / f"{cls_name}.class"
        cls.parent.mkdir(parents=True)
        cls.write_bytes(_VALID_CLASS_BYTES)
    app_java = proj / "app" / "src" / "main" / "java" / "com" / "acme" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)

    with patch("code_quality_mcp.core.java_project._exec_maven_build_classpath") as mock_mvn:
        ctx = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        # 未信任仓库严禁调用 Maven 子进程
        mock_mvn.assert_not_called()

    assert ctx.is_trusted is False
    app_mod = ctx.modules["app"]
    assert app_mod.dependencies_status == "unknown"
    # lib（compile scope）进入主兄弟字节码，test-helper（test scope）绝不污染主字节码
    lib_classes = (proj / "lib" / "target" / "classes").resolve()
    helper_classes = (proj / "test-helper" / "target" / "classes").resolve()
    assert lib_classes in app_mod.sibling_binaries
    assert helper_classes not in app_mod.sibling_binaries
    assert helper_classes in app_mod.sibling_test_binaries


async def test_trusted_maven_four_state_dependency_validation_fingerprint_and_cache(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "trusted_mvn"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>solo</artifactId><version>1.0</version>"
        "<properties><maven.compiler.release>17</maven.compiler.release></properties>",
    )
    app_java = proj / "src" / "main" / "java" / "com" / "acme" / "Solo.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package com.acme;\npublic class Solo {}\n", encoding="utf-8")
    app_cls = proj / "target" / "classes" / "com" / "acme" / "Solo.class"
    app_cls.parent.mkdir(parents=True)
    app_cls.write_bytes(_VALID_CLASS_BYTES)

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    mutate_trusted_projects(paths.config_file, add_path=proj)
    cfg = AppConfig(paths=paths)

    jar_a = tmp_path / "m2" / "dep-a.jar"
    _write_valid_jar(jar_a)
    jar_missing = tmp_path / "m2" / "dep-missing.jar"

    # 1. 导出含缺失 JAR 路径 -> 严格判定 failed，且写入负缓存而非伪造 resolved_non_empty
    async def _export_partial_missing(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        output_file.write_text(os.pathsep.join([str(jar_a), str(jar_missing)]), encoding="utf-8")
        return 0, ""

    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_export_partial_missing,
        ),
    ):
        ctx_fail = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
    assert ctx_fail.modules["."].dependencies_status == "failed"

    # 验证磁盘负缓存保存的是 UTC Epoch（expiresAtEpochSec），跨重启时间基准稳定
    cache_files = list((paths.cache_dir / "java_classpath").rglob("*.json"))
    assert len(cache_files) == 1
    neg_payload = json.loads(cache_files[0].read_text(encoding="utf-8"))
    assert neg_payload["kind"] == "negative"
    assert neg_payload["expiresAtEpochSec"] > time.time()

    # 清理缓存后：2. 纯 JDK 模块合法 0 字节输出 -> resolved_empty
    cleared = clear_java_classpath_cache(paths.cache_dir, proj)
    assert cleared == 1

    async def _export_empty_ok(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        output_file.write_text("", encoding="utf-8")
        return 0, ""

    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_export_empty_ok,
        ),
    ):
        ctx_empty = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
    assert ctx_empty.modules["."].dependencies_status == "resolved_empty"

    # 3. 完整有效 JAR -> resolved_non_empty；修改 pom.xml 指纹或删除 JAR 均立即使正缓存失效
    clear_java_classpath_cache(paths.cache_dir, proj)
    call_count = 0

    async def _export_valid_jar(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        nonlocal call_count
        call_count += 1
        output_file.write_text(str(jar_a), encoding="utf-8")
        return 0, ""

    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_export_valid_jar,
        ),
    ):
        ctx_ok1 = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert ctx_ok1.modules["."].dependencies_status == "resolved_non_empty"
        assert ctx_ok1.modules["."].classpath_cache_hit is False
        assert call_count == 1

        # 再次查询命中正缓存
        ctx_ok2 = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert ctx_ok2.modules["."].classpath_cache_hit is True
        assert call_count == 1

        # 修改 pom.xml 使构建指纹失效（即使 jar_a 仍然存在）-> 触发重新导出
        _write_pom(
            proj / "pom.xml",
            "<groupId>com.acme</groupId><artifactId>solo</artifactId><version>1.1</version>"
            "<properties><maven.compiler.release>17</maven.compiler.release></properties>",
        )
        st_pom = (proj / "pom.xml").stat()
        os.utime(
            proj / "pom.xml",
            ns=(st_pom.st_mtime_ns + 1_000_000_000, st_pom.st_mtime_ns + 1_000_000_000),
        )
        ctx_ok3 = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert ctx_ok3.modules["."].classpath_cache_hit is False
        assert call_count == 2

        # 删除引用的 JAR -> 正缓存失效，重新导出时路径不存在判定为 failed
        jar_a.unlink()
        ctx_deleted = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert ctx_deleted.modules["."].dependencies_status == "failed"
        assert call_count == 3


def test_bytecode_freshness_package_private_type_and_package_info(tmp_path: Path) -> None:
    proj = tmp_path / "pkg_private_proj"
    src_dir = proj / "src" / "test" / "java" / "com" / "acme"
    bin_dir = proj / "target" / "test-classes" / "com" / "acme"
    src_dir.mkdir(parents=True)
    bin_dir.mkdir(parents=True)

    # 非 public 顶层类名与 .java 文件名不同（JLS §7.6 合法写法）
    test_java = src_dir / "OuterFileNameTest.java"
    test_java.write_text(
        "package com.acme;\nclass ActualPackagePrivateTest {}\ninterface ExtraHelper {}\n",
        encoding="utf-8",
    )
    # 无注解 package-info.java：javac 不生成 package-info.class，视为 fresh
    pkg_info_plain = src_dir / "package-info.java"
    pkg_info_plain.write_text("package com.acme;\n", encoding="utf-8")

    # 对应两个顶层类的 .class 均存在且比源码新 -> fresh
    cls_a = bin_dir / "ActualPackagePrivateTest.class"
    cls_b = bin_dir / "ExtraHelper.class"
    cls_a.write_bytes(_VALID_CLASS_BYTES)
    cls_b.write_bytes(_VALID_CLASS_BYTES)
    t0 = 1_700_000_000_000_000_000
    os.utime(test_java, ns=(t0, t0))
    os.utime(pkg_info_plain, ns=(t0, t0))
    os.utime(cls_a, ns=(t0 + 1_000_000_000, t0 + 1_000_000_000))
    os.utime(cls_b, ns=(t0 + 1_000_000_000, t0 + 1_000_000_000))

    mod = JavaModuleContext(
        module_rel_path=".",
        module_dir=proj.resolve(),
        pom_path=None,
        packaging="jar",
        java_source="17",
        test_binaries=((proj / "target" / "test-classes").resolve(),),
    )
    f_map = {test_java.resolve(): ".", pkg_info_plain.resolve(): "."}
    test_pats = DEFAULT_TEST_PATTERNS

    fresh = check_target_bytecode_freshness(
        [test_java, pkg_info_plain],
        project_root=proj.resolve(),
        modules={".": mod},
        file_to_module=f_map,
        test_patterns=test_pats,
    )
    assert fresh.stale_files == ()
    assert fresh.uncertain_files == ()

    # 带注解 package-info.java：缺少 package-info.class 应判定为 uncertain
    pkg_info_plain.write_text("@Deprecated\npackage com.acme;\n", encoding="utf-8")
    os.utime(pkg_info_plain, ns=(t0, t0))
    ann_missing = check_target_bytecode_freshness(
        [pkg_info_plain],
        project_root=proj.resolve(),
        modules={".": mod},
        file_to_module=f_map,
        test_patterns=test_pats,
    )
    assert ann_missing.uncertain_files == ("src/test/java/com/acme/package-info.java",)

    # 源码晚于其中一个顶层类的 .class -> stale
    os.utime(test_java, ns=(t0 + 2_000_000_000, t0 + 2_000_000_000))
    stale = check_target_bytecode_freshness(
        [test_java],
        project_root=proj.resolve(),
        modules={".": mod},
        file_to_module=f_map,
        test_patterns=test_pats,
    )
    assert stale.stale_files == ("src/test/java/com/acme/OuterFileNameTest.java",)

    # 缺失其中一个顶层类的 .class -> uncertain
    os.utime(test_java, ns=(t0, t0))
    cls_b.unlink()
    uncertain = check_target_bytecode_freshness(
        [test_java],
        project_root=proj.resolve(),
        modules={".": mod},
        file_to_module=f_map,
        test_patterns=test_pats,
    )
    assert uncertain.uncertain_files == ("src/test/java/com/acme/OuterFileNameTest.java",)


async def test_manual_configured_libraries_full_validation_and_maven_no_false_upgrade(
    tmp_path: Path,
) -> None:
    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)

    # 1. 未信任 Maven 工程：手工配置 libraries 绝不能把 unknown 提升为 resolved_non_empty；
    #    部分有效 + 部分缺失必须全量校验失败 -> failed
    mvn_proj = tmp_path / "mvn_manual"
    _write_pom(
        mvn_proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>m</artifactId><version>1.0</version>",
    )
    app_java = mvn_proj / "src" / "main" / "java" / "com" / "acme" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")
    custom_cls = mvn_proj / "custom-classes" / "com" / "acme" / "App.class"
    custom_cls.parent.mkdir(parents=True)
    custom_cls.write_bytes(_VALID_CLASS_BYTES)
    valid_jar = mvn_proj / "libs" / "valid.jar"
    _write_valid_jar(valid_jar)

    # 1a. 有效 JAR + 缺失 JAR -> failed（绝不静默丢弃缺失条目后提升为 resolved_non_empty）
    (mvn_proj / ".code-quality.toml").write_text(
        '[java]\nbinaries = ["custom-classes"]\n'
        'libraries = ["libs/valid.jar", "libs/missing.jar"]\n',
        encoding="utf-8",
    )
    ctx_partial = await resolve_java_project_context(
        mvn_proj,
        [app_java],
        app_config=cfg,
        project_cfg=load_project_config(mvn_proj),
        bundled_java_bin=None,
    )
    assert (mvn_proj / "custom-classes").resolve() in ctx_partial.modules["."].main_binaries
    assert ctx_partial.modules["."].dependencies_status == "failed"

    # 1b. 仅有效 JAR -> 作为补充依赖注入 SLOOP，但未信任 Maven 状态保持 unknown（不得伪造完整依赖）
    (mvn_proj / ".code-quality.toml").write_text(
        '[java]\nbinaries = ["custom-classes"]\nlibraries = ["libs/valid.jar"]\n',
        encoding="utf-8",
    )
    ctx_supp = await resolve_java_project_context(
        mvn_proj,
        [app_java],
        app_config=cfg,
        project_cfg=load_project_config(mvn_proj),
        bundled_java_bin=None,
    )
    assert valid_jar.resolve() in ctx_supp.modules["."].compile_libraries
    assert ctx_supp.modules["."].dependencies_status == "unknown"

    # 2. 纯 Java 工程区分 extra_libraries（补充，不升态）vs libraries（完整声明，全量校验）
    plain_proj = tmp_path / "plain_java"
    p_src = plain_proj / "src" / "com" / "acme" / "Main.java"
    p_src.parent.mkdir(parents=True)
    p_src.write_text("package com.acme;\npublic class Main {}\n", encoding="utf-8")
    p_jar = plain_proj / "deps" / "ok.jar"
    _write_valid_jar(p_jar)

    (plain_proj / ".code-quality.toml").write_text(
        '[java]\nextra_libraries = ["deps/ok.jar"]\n', encoding="utf-8"
    )
    ctx_extra = await resolve_java_project_context(
        plain_proj,
        [p_src],
        app_config=cfg,
        project_cfg=load_project_config(plain_proj),
        bundled_java_bin=None,
    )
    assert ctx_extra.modules["."].dependencies_status == "unknown"
    assert p_jar.resolve() in ctx_extra.modules["."].compile_libraries

    (plain_proj / ".code-quality.toml").write_text(
        '[java]\nlibraries = ["deps/ok.jar", "deps/missing.jar"]\n', encoding="utf-8"
    )
    ctx_bad = await resolve_java_project_context(
        plain_proj,
        [p_src],
        app_config=cfg,
        project_cfg=load_project_config(plain_proj),
        bundled_java_bin=None,
    )
    assert ctx_bad.modules["."].dependencies_status == "failed"

    (plain_proj / ".code-quality.toml").write_text(
        '[java]\nlibraries = ["deps/ok.jar"]\n', encoding="utf-8"
    )
    ctx_complete = await resolve_java_project_context(
        plain_proj,
        [p_src],
        app_config=cfg,
        project_cfg=load_project_config(plain_proj),
        bundled_java_bin=None,
    )
    assert ctx_complete.modules["."].dependencies_status == "resolved_non_empty"


async def test_three_level_maven_intermediate_parent_pom_invalidates_cache(tmp_path: Path) -> None:
    proj = tmp_path / "three_level_mvn"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging><modules><module>parent</module></modules>",
    )
    parent_pom = proj / "parent" / "pom.xml"
    _write_pom(
        parent_pom,
        "<parent><groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<relativePath>../pom.xml</relativePath></parent>"
        "<artifactId>parent</artifactId><packaging>pom</packaging>"
        "<modules><module>app</module></modules>",
    )
    _write_pom(
        proj / "parent" / "app" / "pom.xml",
        "<parent><groupId>com.acme</groupId><artifactId>parent</artifactId><version>1.0</version>"
        "<relativePath>../pom.xml</relativePath></parent><artifactId>app</artifactId>",
    )
    app_java = proj / "parent" / "app" / "src" / "main" / "java" / "com" / "acme" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")
    app_cls = proj / "parent" / "app" / "target" / "classes" / "com" / "acme" / "App.class"
    app_cls.parent.mkdir(parents=True)
    app_cls.write_bytes(_VALID_CLASS_BYTES)
    jar_added = tmp_path / "added.jar"
    _write_valid_jar(jar_added)

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)
    mutate_trusted_projects(paths.config_file, add_path=proj)

    export_calls = 0

    async def _fake_export(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        nonlocal export_calls
        export_calls += 1
        output_file.write_text("" if export_calls == 1 else str(jar_added), encoding="utf-8")
        return 0, ""

    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_fake_export,
        ),
    ):
        ctx1 = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert ctx1.modules["parent/app"].dependencies_status == "resolved_empty"
        assert export_calls == 1

        # 仅修改中间父 POM（root 与 app POM 均未改动）-> 指纹必须失配并触发第 2 次导出
        _write_pom(
            parent_pom,
            "<parent><groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
            "<relativePath>../pom.xml</relativePath></parent>"
            "<artifactId>parent</artifactId><packaging>pom</packaging>"
            "<properties><demo.dep>1.0</demo.dep></properties>"
            "<modules><module>app</module></modules>",
        )
        st = parent_pom.stat()
        os.utime(parent_pom, ns=(st.st_mtime_ns + 2_000_000_000, st.st_mtime_ns + 2_000_000_000))

        ctx2 = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert export_calls == 2
        assert ctx2.modules["parent/app"].classpath_cache_hit is False
        assert ctx2.modules["parent/app"].dependencies_status == "resolved_non_empty"


async def test_sibling_optional_exclusions_and_strict_version_matching(tmp_path: Path) -> None:
    proj = tmp_path / "strict_sib"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging><modules>"
        "<module>core-opt</module><module>core-excl</module>"
        "<module>lib-v2</module><module>mid</module><module>app</module></modules>",
    )
    for m_name, ver, deps_xml in [
        ("core-opt", "1.0", ""),
        ("core-excl", "1.0", ""),
        ("lib-v2", "2.0", ""),
        (
            "mid",
            "1.0",
            "<dependencies>"
            "<dependency><groupId>com.acme</groupId><artifactId>core-opt</artifactId>"
            "<version>1.0</version><optional>true</optional></dependency>"
            "<dependency><groupId>com.acme</groupId><artifactId>core-excl</artifactId>"
            "<version>1.0</version></dependency>"
            "</dependencies>",
        ),
    ]:
        _write_pom(
            proj / m_name / "pom.xml",
            f"<groupId>com.acme</groupId><artifactId>{m_name}</artifactId>"
            f"<version>{ver}</version>{deps_xml}",
        )
        cls_f = proj / m_name / "target" / "classes" / "com" / "acme" / "M.class"
        cls_f.parent.mkdir(parents=True)
        cls_f.write_bytes(_VALID_CLASS_BYTES)

    app_java = proj / "app" / "src" / "main" / "java" / "com" / "acme" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")
    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)

    async def _app_siblings_for(dep_xml: str) -> tuple[Path, ...]:
        _write_pom(
            proj / "app" / "pom.xml",
            "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
            f"<dependencies>{dep_xml}</dependencies>",
        )
        ctx = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        return ctx.modules["app"].sibling_binaries

    # 1. 传递依赖中 <optional>true</optional> 与命中 <exclusions> 的兄弟模块均不得注入
    sibs_mid = await _app_siblings_for(
        "<dependency><groupId>com.acme</groupId><artifactId>mid</artifactId>"
        "<version>${project.version}</version>"
        "<exclusions><exclusion><groupId>com.acme</groupId>"
        "<artifactId>core-excl</artifactId></exclusion></exclusions></dependency>"
    )
    assert (proj / "mid" / "target" / "classes").resolve() in sibs_mid
    assert (proj / "core-opt" / "target" / "classes").resolve() not in sibs_mid
    assert (proj / "core-excl" / "target" / "classes").resolve() not in sibs_mid

    # 2. app=1.0 依赖 lib-v2=2.0：仅精确 "2.0" 允许注入；
    #    "1.0" / "${project.version}" / 未解析 "${revision}" / 未声明版本均必须拒绝
    lib_v2_cls = (proj / "lib-v2" / "target" / "classes").resolve()
    for bad_ver_tag in (
        "<version>1.0</version>",
        "<version>${project.version}</version>",
        "<version>${revision}</version>",
        "",
    ):
        sibs = await _app_siblings_for(
            "<dependency><groupId>com.acme</groupId><artifactId>lib-v2</artifactId>"
            f"{bad_ver_tag}</dependency>"
        )
        assert lib_v2_cls not in sibs, f"不应注入版本不匹配依赖: {bad_ver_tag!r}"

    sibs_exact = await _app_siblings_for(
        "<dependency><groupId>com.acme</groupId><artifactId>lib-v2</artifactId>"
        "<version>2.0</version></dependency>"
    )
    assert lib_v2_cls in sibs_exact


async def test_nested_maven_inside_git_repo_and_broken_root_pom_no_stopiteration(
    tmp_path: Path,
) -> None:
    # 1. 仓库根是 .git，Maven 聚合根在子目录 java-project/{app,lib}
    repo = tmp_path / "monorepo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)

    java_root = repo / "java-project"
    _write_pom(
        java_root / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>parent</artifactId><version>1.0</version>"
        "<packaging>pom</packaging><modules><module>lib</module><module>app</module></modules>",
    )
    _write_pom(
        java_root / "lib" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>lib</artifactId><version>1.0</version>",
    )
    _write_pom(
        java_root / "app" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>",
    )
    lib_java = java_root / "lib" / "src" / "main" / "java" / "com" / "acme" / "Lib.java"
    app_java = java_root / "app" / "src" / "main" / "java" / "com" / "acme" / "App.java"
    lib_java.parent.mkdir(parents=True)
    app_java.parent.mkdir(parents=True)
    lib_java.write_text("package com.acme;\npublic class Lib {}\n", encoding="utf-8")
    app_java.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")
    lib_cls = java_root / "lib" / "target" / "classes" / "com" / "acme" / "Lib.class"
    app_cls = java_root / "app" / "target" / "classes" / "com" / "acme" / "App.class"
    lib_cls.parent.mkdir(parents=True)
    app_cls.parent.mkdir(parents=True)
    lib_cls.write_bytes(_VALID_CLASS_BYTES)
    app_cls.write_bytes(_VALID_CLASS_BYTES)

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)
    ctx = await resolve_java_project_context(
        repo,
        [lib_java, app_java],
        app_config=cfg,
        project_cfg=load_project_config(repo),
        bundled_java_bin=None,
    )
    assert ctx.build_tool == "maven"
    assert ctx.build_root == java_root.resolve()
    assert "lib" in ctx.modules
    assert "app" in ctx.modules
    assert ctx.freshness.is_clean is True

    # 2. 损坏的根 pom.xml 必须优雅降级，绝不抛出 StopIteration
    broken_proj = tmp_path / "broken_mvn"
    broken_proj.mkdir()
    (broken_proj / "pom.xml").write_text("<project><broken", encoding="utf-8")
    b_java = broken_proj / "src" / "main" / "java" / "com" / "acme" / "Broken.java"
    b_java.parent.mkdir(parents=True)
    b_java.write_text("package com.acme;\npublic class Broken {}\n", encoding="utf-8")
    ctx_broken = await resolve_java_project_context(
        broken_proj,
        [b_java],
        app_config=cfg,
        project_cfg=load_project_config(broken_proj),
        bundled_java_bin=None,
    )
    assert "." in ctx_broken.modules
    assert ctx_broken.modules["."].dependencies_status == "failed"
    assert ctx_broken.module_for_file(b_java).module_rel_path == "."


def test_jdk_8_and_11_project_discovery_while_sloop_still_requires_17(tmp_path: Path) -> None:
    # 模拟 JDK 8 (rt.jar) 与 JDK 11 (jrt-fs.jar)
    jdk8 = tmp_path / "jdk8"
    (jdk8 / "bin").mkdir(parents=True)
    (jdk8 / "jre" / "lib").mkdir(parents=True)
    (jdk8 / "bin" / "java").write_text("#!/bin/sh\n", encoding="utf-8")
    (jdk8 / "jre" / "lib" / "rt.jar").write_bytes(b"zip")

    jdk11 = tmp_path / "jdk11"
    (jdk11 / "bin").mkdir(parents=True)
    (jdk11 / "lib").mkdir(parents=True)
    (jdk11 / "bin" / "java").write_text("#!/bin/sh\n", encoding="utf-8")
    (jdk11 / "lib" / "jrt-fs.jar").write_bytes(b"zip")

    class _FakeCompleted:
        def __init__(self, ver_out: str) -> None:
            self.returncode = 0
            self.stderr = ver_out
            self.stdout = ""

    # JDK 8 通过项目类库发现（min_major=8），但默认 SLOOP JVM 探测（min_major=17）仍应拒绝
    with patch(
        "code_quality_mcp.runtime.assets.subprocess.run",
        return_value=_FakeCompleted('java version "1.8.0_402"'),
    ):
        with patch.dict(os.environ, {"JAVA_HOME": str(jdk8)}, clear=False):
            home8, maj8, src8 = resolve_java_jdk_home(bundled_java_bin=None)
        assert home8 == jdk8.resolve()
        assert maj8 == 8
        assert src8 == "env_java_home"
        with pytest.raises(CodeQualityMcpError):
            probe_java_version(jdk8 / "bin" / "java")

    # JDK 11 同样通过项目类库发现
    with patch(
        "code_quality_mcp.runtime.assets.subprocess.run",
        return_value=_FakeCompleted('openjdk version "11.0.23"'),
    ):
        with patch.dict(os.environ, {"JAVA_HOME": str(jdk11)}, clear=False):
            home11, maj11, src11 = resolve_java_jdk_home(bundled_java_bin=None)
        assert home11 == jdk11.resolve()
        assert maj11 == 11
        assert src11 == "env_java_home"


def test_production_java_files_under_src_main_not_misclassified_as_test(tmp_path: Path) -> None:
    proj = tmp_path / "main_prod_proj"
    spec_java = proj / "src" / "main" / "java" / "pkg" / "PriceSpec.java"
    reader_java = proj / "src" / "main" / "java" / "pkg" / "test" / "Reader.java"
    real_test = proj / "src" / "test" / "java" / "pkg" / "Helper.java"
    for p, content in [
        (spec_java, "package pkg;\npublic class PriceSpec {}\n"),
        (reader_java, "package pkg.test;\npublic class Reader {}\n"),
        (real_test, "package pkg;\npublic class Helper {}\n"),
    ]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    # 仅主字节码存在，验证生产类映射到 target/classes 且不被误标测试类
    assert is_test_file(spec_java, proj, DEFAULT_TEST_PATTERNS) is False
    assert is_test_file(reader_java, proj, DEFAULT_TEST_PATTERNS) is False
    assert is_test_file(real_test, proj, DEFAULT_TEST_PATTERNS) is True

    main_cls_dir = proj / "target" / "classes"
    for rel in (Path("pkg/PriceSpec.class"), Path("pkg/test/Reader.class")):
        f = main_cls_dir / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(_VALID_CLASS_BYTES)
    mod = JavaModuleContext(
        module_rel_path=".",
        module_dir=proj.resolve(),
        pom_path=None,
        packaging="jar",
        java_source="17",
        main_binaries=(main_cls_dir.resolve(),),
    )
    fresh = check_target_bytecode_freshness(
        [spec_java, reader_java],
        project_root=proj.resolve(),
        modules={".": mod},
        file_to_module={spec_java.resolve(): ".", reader_java.resolve(): "."},
        test_patterns=DEFAULT_TEST_PATTERNS,
    )
    assert fresh.is_clean is True


def test_readme_java_toml_example_matches_config_schema(tmp_path: Path) -> None:
    import dataclasses
    import tomllib

    from code_quality_mcp.config import JavaProjectSettings

    repo_root = Path(__file__).resolve().parents[2]
    readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
    match = re.search(r"```toml\s*(\[java\].*?)```", readme_text, re.DOTALL)
    assert match is not None
    sample_toml = match.group(1)

    parsed_keys = set(tomllib.loads(sample_toml)["java"].keys())
    schema_fields = {f.name for f in dataclasses.fields(JavaProjectSettings)}
    assert parsed_keys <= schema_fields

    # 逐行锚定填充非空测试值并确保 README 示例里的每个键都被 load_project_config 真实识别
    populated = sample_toml
    for key, val in [
        ("binaries", '["out/main"]'),
        ("test_binaries", '["out/test"]'),
        ("extra_libraries", '["libs/extra.jar"]'),
        ("extra_test_libraries", '["libs/extra-test.jar"]'),
        ("libraries", '["libs/full.jar"]'),
        ("test_libraries", '["libs/full-test.jar"]'),
    ]:
        populated = re.sub(rf"(?m)^{key}\s*=\s*\[\]$", f"{key} = {val}", populated)

    proj = tmp_path / "readme_cfg_check"
    proj.mkdir()
    (proj / ".code-quality.toml").write_text(populated, encoding="utf-8")
    loaded = load_project_config(proj)
    assert loaded.java.source_version == "17"
    assert loaded.java.maven_settings == "~/.m2/settings.xml"
    assert loaded.java.binaries == ("out/main",)
    assert loaded.java.test_binaries == ("out/test",)
    assert loaded.java.extra_libraries == ("libs/extra.jar",)
    assert loaded.java.extra_test_libraries == ("libs/extra-test.jar",)
    assert loaded.java.libraries == ("libs/full.jar",)
    assert loaded.java.test_libraries == ("libs/full-test.jar",)


async def test_nested_build_root_pyproject_config_and_outer_untrusted_isolation(
    tmp_path: Path,
) -> None:
    # 外层 Git 仓库 + 内层受信任 Maven 工程（通过 pyproject.toml 禁用导出并声明 Java 11）
    repo = tmp_path / "outer_git"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    outer_jdk = tmp_path / "outer_untrusted_jdk"
    outer_jdk.mkdir()
    (repo / ".code-quality.toml").write_text(
        f'[java]\nsource_version = "21"\njdk_home = "{outer_jdk.as_posix()}"\n',
        encoding="utf-8",
    )

    inner = repo / "svc-java"
    _write_pom(
        inner / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>svc</artifactId><version>1.0</version>",
    )
    (inner / "pyproject.toml").write_text(
        '[tool.code-quality-mcp.java]\nsource_version = "11"\nclasspath_export = "disabled"\n',
        encoding="utf-8",
    )
    app_java = inner / "src" / "main" / "java" / "com" / "acme" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")
    app_cls = inner / "target" / "classes" / "com" / "acme" / "App.class"
    app_cls.parent.mkdir(parents=True)
    app_cls.write_bytes(_VALID_CLASS_BYTES)

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    # 仅信任内层 Maven 工程，不信任外层 Git 仓
    mutate_trusted_projects(paths.config_file, add_path=inner)
    cfg = AppConfig(paths=paths)

    checked_jdk_candidates: list[Path] = []

    def _spy_validate_jdk(cand: Path) -> tuple[Path, int] | None:
        checked_jdk_candidates.append(cand)
        return None

    with (
        patch(
            "code_quality_mcp.core.java_project._validate_jdk_home",
            side_effect=_spy_validate_jdk,
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=AssertionError("classpath_export=disabled 时绝不应执行 Maven"),
        ),
    ):
        ctx_inner = await resolve_java_project_context(
            inner,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(inner),
            bundled_java_bin=None,
        )
        ctx_outer = await resolve_java_project_context(
            repo,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(repo),
            bundled_java_bin=None,
        )

    assert ctx_inner.modules["."].java_source == "11"
    assert ctx_outer.modules["."].java_source == "11"
    assert ctx_inner.modules["."].dependencies_status == "unknown"
    assert ctx_outer.modules["."].dependencies_status == "unknown"
    # 外层未信任仓库声明的 jdk_home 绝不能进入 JDK 探测路径
    assert outer_jdk not in checked_jdk_candidates


async def test_dependency_management_test_scope_does_not_pollute_main_siblings(
    tmp_path: Path,
) -> None:
    # 父 POM dependencyManagement 声明 lib 为 test 作用域，子模块省略 scope 绝不能注入主字节码
    proj = tmp_path / "dm_scope_mvn"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging>"
        "<dependencyManagement><dependencies>"
        "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version><scope>test</scope></dependency>"
        "</dependencies></dependencyManagement>"
        "<modules><module>lib</module><module>app</module></modules>",
    )
    _write_pom(
        proj / "lib" / "pom.xml",
        "<parent><groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "</parent><artifactId>lib</artifactId>",
    )
    _write_pom(
        proj / "app" / "pom.xml",
        "<parent><groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "</parent><artifactId>app</artifactId>"
        "<dependencies>"
        "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId></dependency>"
        "</dependencies>",
    )
    lib_cls = proj / "lib" / "target" / "classes" / "com" / "acme" / "Lib.class"
    lib_cls.parent.mkdir(parents=True)
    lib_cls.write_bytes(_VALID_CLASS_BYTES)
    app_java = proj / "app" / "src" / "main" / "java" / "com" / "acme" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package com.acme;\npublic class App {}\n", encoding="utf-8")

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    ctx = await resolve_java_project_context(
        proj,
        [app_java],
        app_config=AppConfig(paths=paths),
        project_cfg=load_project_config(proj),
        bundled_java_bin=None,
    )
    assert ctx.modules["app"].sibling_binaries == ()
    assert (proj / "lib" / "target" / "classes").resolve() in ctx.modules[
        "app"
    ].sibling_test_binaries


async def test_multi_independent_build_roots_cannot_be_verified(tmp_path: Path) -> None:
    # 同仓库下两个独立 Maven 工程，即便配置了合法 libraries 与字节码也绝不能授予 verified
    repo = tmp_path / "two_mvn_roots"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    valid_jar = repo / "libs" / "a.jar"
    _write_valid_jar(valid_jar)
    (repo / ".code-quality.toml").write_text(
        '[java]\nlibraries = ["libs/a.jar"]\n', encoding="utf-8"
    )
    targets: list[Path] = []
    for svc in ("svc-a", "svc-b"):
        _write_pom(
            repo / svc / "pom.xml",
            f"<groupId>com.acme</groupId><artifactId>{svc}</artifactId><version>1.0</version>",
        )
        jf = repo / svc / "src" / "main" / "java" / "pkg" / f"{svc.replace('-', '')}.java"
        jf.parent.mkdir(parents=True)
        jf.write_text(f"package pkg;\npublic class {svc.replace('-', '')} {{}}\n", encoding="utf-8")
        targets.append(jf)

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    ctx = await resolve_java_project_context(
        repo,
        targets,
        app_config=AppConfig(paths=paths),
        project_cfg=load_project_config(repo),
        bundled_java_bin=None,
    )
    assert ctx.build_discovery_error is not None
    assert ctx.modules["."].dependencies_status == "failed"

    outcome = SloopAnalysisOutcome(
        findings=[],
        failed_files=[],
        batch_errors=[],
        log_summary=SloopBatchLogSummary(log_window_complete=True),
        java_context=ctx,
        java_rules_loaded=776,
    )
    meta = _build_java_context_metadata(
        java_files=targets,
        java_ctx=ctx,
        outcome=outcome,
        missing_items=(),
    )
    assert meta["semanticVerification"] == "unverified"
    assert meta["analysisMode"] != "full_semantic"
    assert meta["buildDiscoveryError"] == ctx.build_discovery_error


async def test_configured_binaries_module_ownership_maven_and_gradle(tmp_path: Path) -> None:
    # Maven 多模块下配置 binaries=["b/target/classes", "ext-out"] 绝不能用未依赖的 B 冒充 A 的字节码
    mvn_proj = tmp_path / "ownership_mvn"
    _write_pom(
        mvn_proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging><modules><module>a</module><module>b</module></modules>",
    )
    for m_name in ("a", "b"):
        _write_pom(
            mvn_proj / m_name / "pom.xml",
            f"<groupId>com.acme</groupId><artifactId>{m_name}</artifactId><version>1.0</version>",
        )
        jf = mvn_proj / m_name / "src" / "main" / "java" / "pkg" / "Demo.java"
        jf.parent.mkdir(parents=True)
        jf.write_text("package pkg;\npublic class Demo {}\n", encoding="utf-8")

    b_cls = mvn_proj / "b" / "target" / "classes" / "pkg" / "Demo.class"
    b_cls.parent.mkdir(parents=True)
    b_cls.write_bytes(_VALID_CLASS_BYTES)
    ext_cls = mvn_proj / "ext-out" / "pkg" / "Extra.class"
    ext_cls.parent.mkdir(parents=True)
    ext_cls.write_bytes(_VALID_CLASS_BYTES)
    (mvn_proj / ".code-quality.toml").write_text(
        '[java]\nbinaries = ["b/target/classes", "ext-out"]\n', encoding="utf-8"
    )

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)
    a_demo = mvn_proj / "a" / "src" / "main" / "java" / "pkg" / "Demo.java"
    ctx_a = await resolve_java_project_context(
        mvn_proj,
        [a_demo],
        app_config=cfg,
        project_cfg=load_project_config(mvn_proj),
        bundled_java_bin=None,
    )
    assert ctx_a.modules["a"].main_binaries == ()
    assert (mvn_proj / "b" / "target" / "classes").resolve() not in ctx_a.modules[
        "a"
    ].extra_binaries
    assert (mvn_proj / "ext-out").resolve() in ctx_a.modules["a"].extra_binaries
    assert ctx_a.freshness.is_clean is False
    assert "a/src/main/java/pkg/Demo.java" in ctx_a.freshness.uncertain_files

    # Gradle 子模块自定义 binaries 目录归属该子模块并正常通过新鲜度核验
    g_proj = tmp_path / "ownership_gradle"
    g_proj.mkdir()
    (g_proj / "settings.gradle").write_text("include ':sub-a'\n", encoding="utf-8")
    (g_proj / "sub-a" / "build.gradle").parent.mkdir(parents=True)
    (g_proj / "sub-a" / "build.gradle").write_text("// gradle\n", encoding="utf-8")
    sub_java = g_proj / "sub-a" / "src" / "main" / "java" / "pkg" / "Sub.java"
    sub_java.parent.mkdir(parents=True)
    sub_java.write_text("package pkg;\npublic class Sub {}\n", encoding="utf-8")
    sub_cls = g_proj / "sub-a" / "custom-out" / "pkg" / "Sub.class"
    sub_cls.parent.mkdir(parents=True)
    sub_cls.write_bytes(_VALID_CLASS_BYTES)
    (g_proj / ".code-quality.toml").write_text(
        '[java]\nbinaries = ["sub-a/custom-out"]\n', encoding="utf-8"
    )
    ctx_g = await resolve_java_project_context(
        g_proj,
        [sub_java],
        app_config=cfg,
        project_cfg=load_project_config(g_proj),
        bundled_java_bin=None,
    )
    assert (g_proj / "sub-a" / "custom-out").resolve() in ctx_g.modules["sub-a"].main_binaries
    assert ctx_g.freshness.is_clean is True


async def test_invalid_library_files_non_string_toml_and_truncated_cached_jar_rejected(
    tmp_path: Path,
) -> None:
    # 零字节 JAR、普通 .txt、TOML 非字符串条目及缓存 JAR 被截为零字节均必须判定 failed
    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)

    plain = tmp_path / "m1_plain"
    jf = plain / "src" / "pkg" / "App.java"
    jf.parent.mkdir(parents=True)
    jf.write_text("package pkg;\npublic class App {}\n", encoding="utf-8")
    zero_jar = plain / "libs" / "empty.jar"
    zero_jar.parent.mkdir(parents=True)
    zero_jar.write_bytes(b"")
    txt_file = plain / "libs" / "readme.txt"
    txt_file.write_text("not a jar", encoding="utf-8")
    ok_jar = plain / "libs" / "ok.jar"
    _write_valid_jar(ok_jar)

    for toml_body in (
        '[java]\nlibraries = ["libs/empty.jar"]\n',
        '[java]\nlibraries = ["libs/readme.txt"]\n',
        '[java]\nlibraries = ["libs/ok.jar", 123]\n',
    ):
        (plain / ".code-quality.toml").write_text(toml_body, encoding="utf-8")
        ctx = await resolve_java_project_context(
            plain,
            [jf],
            app_config=cfg,
            project_cfg=load_project_config(plain),
            bundled_java_bin=None,
        )
        assert ctx.modules["."].dependencies_status == "failed", f"应拒绝非法配置: {toml_body}"

    # Maven 正缓存引用的 JAR 被截为零字节 -> 缓存立即失效，复导判定 failed
    mvn_proj = tmp_path / "m1_mvn_trunc_jar"
    _write_pom(
        mvn_proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>m1</artifactId><version>1.0</version>",
    )
    m_java = mvn_proj / "src" / "main" / "java" / "pkg" / "App.java"
    m_java.parent.mkdir(parents=True)
    m_java.write_text("package pkg;\npublic class App {}\n", encoding="utf-8")
    m_cls = mvn_proj / "target" / "classes" / "pkg" / "App.class"
    m_cls.parent.mkdir(parents=True)
    m_cls.write_bytes(_VALID_CLASS_BYTES)
    mutate_trusted_projects(paths.config_file, add_path=mvn_proj)

    cached_jar = tmp_path / "cached_dep.jar"
    _write_valid_jar(cached_jar)
    calls = 0

    async def _export_jar(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        output_file.write_text(str(cached_jar), encoding="utf-8")
        return 0, ""

    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_export_jar,
        ),
    ):
        ctx1 = await resolve_java_project_context(
            mvn_proj,
            [m_java],
            app_config=cfg,
            project_cfg=load_project_config(mvn_proj),
            bundled_java_bin=None,
        )
        assert ctx1.modules["."].dependencies_status == "resolved_non_empty"
        assert calls == 1

        # 将缓存引用的 JAR 截为零字节 -> 缓存必须失效并拒绝升档
        cached_jar.write_bytes(b"")
        ctx2 = await resolve_java_project_context(
            mvn_proj,
            [m_java],
            app_config=cfg,
            project_cfg=load_project_config(mvn_proj),
            bundled_java_bin=None,
        )
        assert calls == 2
        assert ctx2.modules["."].classpath_cache_hit is False
        assert ctx2.modules["."].dependencies_status == "failed"


async def test_outer_pom_does_not_absorb_independent_nested_maven_or_plain_java(
    tmp_path: Path,
) -> None:
    # 1. 外层仓库已编译 pom.xml + 内层 independent/ 未聚合独立 pom.xml（未编译、Java 11、禁用导出）
    repo = tmp_path / "outer_and_indep"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _write_pom(
        repo / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>outer</artifactId><version>1.0</version>",
    )
    outer_java = repo / "src" / "main" / "java" / "pkg" / "Demo.java"
    outer_java.parent.mkdir(parents=True)
    outer_java.write_text("package pkg;\npublic class Demo {}\n", encoding="utf-8")
    outer_cls = repo / "target" / "classes" / "pkg" / "Demo.class"
    outer_cls.parent.mkdir(parents=True)
    outer_cls.write_bytes(_VALID_CLASS_BYTES)

    indep = repo / "independent"
    _write_pom(
        indep / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>indep</artifactId><version>1.0</version>",
    )
    (indep / "pyproject.toml").write_text(
        '[tool.code-quality-mcp.java]\nsource_version = "11"\nclasspath_export = "disabled"\n',
        encoding="utf-8",
    )
    indep_java = indep / "src" / "main" / "java" / "pkg" / "Demo.java"
    indep_java.parent.mkdir(parents=True)
    indep_java.write_text("package pkg;\npublic class Demo { int x; }\n", encoding="utf-8")

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    mutate_trusted_projects(paths.config_file, add_path=repo)
    cfg = AppConfig(paths=paths)

    with patch(
        "code_quality_mcp.core.java_project._exec_maven_build_classpath",
        side_effect=AssertionError("独立内层工程禁用了导出，绝不应触发外层或内层 Maven"),
    ):
        ctx_from_repo = await resolve_java_project_context(
            repo,
            [indep_java],
            app_config=cfg,
            project_cfg=load_project_config(repo),
            bundled_java_bin=None,
        )
        ctx_from_indep = await resolve_java_project_context(
            indep,
            [indep_java],
            app_config=cfg,
            project_cfg=load_project_config(indep),
            bundled_java_bin=None,
        )

    assert ctx_from_repo.build_root == indep.resolve()
    assert ctx_from_indep.build_root == indep.resolve()
    assert ctx_from_repo.modules["."].java_source == "11"
    assert ctx_from_indep.modules["."].java_source == "11"
    assert ctx_from_repo.modules["."].main_binaries == ()
    assert ctx_from_repo.freshness.is_clean is False

    # 2. 混合分析外层与独立内层工程 -> 明确报多构建根错误并拒绝 verified
    ctx_mixed = await resolve_java_project_context(
        repo,
        [outer_java, indep_java],
        app_config=cfg,
        project_cfg=load_project_config(repo),
        bundled_java_bin=None,
    )
    assert ctx_mixed.build_discovery_error is not None
    assert ctx_mixed.modules["."].dependencies_status == "failed"

    # 3. 嵌套 Maven 工程 + 外部普通 Java 源码混合分析 -> 明确降级且普通源码不得归入 Maven
    plain_mix = tmp_path / "nested_mvn_plus_plain"
    plain_mix.mkdir()
    subprocess.run(["git", "init", str(plain_mix)], check=True, capture_output=True)
    sub_mvn = plain_mix / "service"
    _write_pom(
        sub_mvn / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>svc</artifactId><version>1.0</version>",
    )
    svc_java = sub_mvn / "src" / "main" / "java" / "pkg" / "Svc.java"
    svc_java.parent.mkdir(parents=True)
    svc_java.write_text("package pkg;\npublic class Svc {}\n", encoding="utf-8")
    svc_cls = sub_mvn / "target" / "classes" / "pkg" / "Svc.class"
    svc_cls.parent.mkdir(parents=True)
    svc_cls.write_bytes(_VALID_CLASS_BYTES)

    loose_java = plain_mix / "scripts" / "Loose.java"
    loose_java.parent.mkdir(parents=True)
    loose_java.write_text("public class Loose {}\n", encoding="utf-8")

    ctx_loose = await resolve_java_project_context(
        plain_mix,
        [svc_java, loose_java],
        app_config=cfg,
        project_cfg=load_project_config(plain_mix),
        bundled_java_bin=None,
    )
    assert ctx_loose.build_discovery_error is not None
    assert ctx_loose.modules["."].dependencies_status == "failed"


async def test_nested_maven_custom_test_patterns_consistent_across_entries(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "outer_git_test_pat"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)

    inner = repo / "nested-svc"
    _write_pom(
        inner / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>nested</artifactId><version>1.0</version>",
    )
    (inner / ".code-quality.toml").write_text(
        '[project]\ntest_patterns = ["integration/**"]\n', encoding="utf-8"
    )
    prod_java = inner / "src" / "main" / "java" / "pkg" / "Check.java"
    prod_java.parent.mkdir(parents=True)
    prod_java.write_text("package pkg;\npublic class Check {}\n", encoding="utf-8")
    integ_java = inner / "integration" / "pkg" / "Check.java"
    integ_java.parent.mkdir(parents=True)
    integ_java.write_text("package pkg;\npublic class Check {}\n", encoding="utf-8")

    # 仅编译生产字节码，未编译测试字节码
    prod_cls = inner / "target" / "classes" / "pkg" / "Check.class"
    prod_cls.parent.mkdir(parents=True)
    prod_cls.write_bytes(_VALID_CLASS_BYTES)

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)

    ctx_inner = await resolve_java_project_context(
        inner,
        [integ_java],
        app_config=cfg,
        project_cfg=load_project_config(inner),
        bundled_java_bin=None,
    )
    ctx_outer = await resolve_java_project_context(
        repo,
        [integ_java],
        app_config=cfg,
        project_cfg=load_project_config(repo),
        bundled_java_bin=None,
    )

    assert ctx_inner.is_test_target(integ_java) is True
    assert ctx_outer.is_test_target(integ_java) is True
    assert ctx_inner.freshness.is_clean is False
    assert ctx_outer.freshness.is_clean is False

    outcome_outer = SloopAnalysisOutcome(
        findings=[],
        failed_files=[],
        batch_errors=[],
        log_summary=SloopBatchLogSummary(log_window_complete=True),
        java_context=ctx_outer,
        java_rules_loaded=776,
    )
    meta_outer = _build_java_context_metadata(
        java_files=[integ_java],
        java_ctx=ctx_outer,
        outcome=outcome_outer,
        missing_items=(),
    )
    assert meta_outer["semanticVerification"] == "unverified"


async def test_aggregator_vs_separate_parent_pom_coordinates_and_cache_invalidation(
    tmp_path: Path,
) -> None:
    # 聚合根 root 管理 lib 为 compile；独立父 POM policy 管理 lib 为 test；app 声明 parent=policy
    proj = tmp_path / "agg_vs_parent"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging>"
        "<dependencyManagement><dependencies>"
        "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version><scope>compile</scope></dependency>"
        "</dependencies></dependencyManagement>"
        "<modules><module>policy</module><module>lib</module><module>app</module></modules>",
    )
    _write_pom(
        proj / "policy" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>policy</artifactId><version>1.0</version>"
        "<packaging>pom</packaging>"
        "<dependencyManagement><dependencies>"
        "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version><scope>test</scope></dependency>"
        "</dependencies></dependencyManagement>",
    )
    _write_pom(
        proj / "lib" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>lib</artifactId><version>1.0</version>",
    )
    # 故意省略 <relativePath>：默认 ../pom.xml 是不匹配的 root，须核对坐标解析到 reactor 的 policy
    _write_pom(
        proj / "app" / "pom.xml",
        "<parent><groupId>com.acme</groupId><artifactId>policy</artifactId>"
        "<version>1.0</version></parent>"
        "<artifactId>app</artifactId>"
        "<dependencies>"
        "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId></dependency>"
        "</dependencies>",
    )

    lib_cls = proj / "lib" / "target" / "classes" / "pkg" / "Lib.class"
    lib_cls.parent.mkdir(parents=True)
    lib_cls.write_bytes(_VALID_CLASS_BYTES)
    app_java = proj / "app" / "src" / "main" / "java" / "pkg" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package pkg;\npublic class App {}\n", encoding="utf-8")
    app_cls = proj / "app" / "target" / "classes" / "pkg" / "App.class"
    app_cls.parent.mkdir(parents=True)
    app_cls.write_bytes(_VALID_CLASS_BYTES)

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    mutate_trusted_projects(paths.config_file, add_path=proj)
    cfg = AppConfig(paths=paths)

    dep_jar = tmp_path / "m2" / "policy-dep.jar"
    _write_valid_jar(dep_jar)
    calls = 0

    async def _export_cp(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        output_file.write_text("" if calls == 1 else str(dep_jar), encoding="utf-8")
        return 0, ""

    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_export_cp,
        ),
    ):
        ctx1 = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        # 1. app 必须继承 policy 的 test scope，而非聚合根 root 的 compile scope
        assert ctx1.modules["app"].sibling_binaries == ()
        assert (proj / "lib" / "target" / "classes").resolve() in ctx1.modules[
            "app"
        ].sibling_test_binaries
        assert calls == 1

        # 2. 仅修改独立父 POM policy/pom.xml -> app 的 classpath 缓存必须立即失效
        _write_pom(
            proj / "policy" / "pom.xml",
            "<groupId>com.acme</groupId><artifactId>policy</artifactId><version>1.0</version>"
            "<packaging>pom</packaging>"
            "<properties><extra.flag>changed</extra.flag></properties>"
            "<dependencyManagement><dependencies>"
            "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
            "<version>1.0</version><scope>test</scope></dependency>"
            "</dependencies></dependencyManagement>",
        )
        ctx2 = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert calls == 2
        assert ctx2.modules["app"].classpath_cache_hit is False
        assert ctx2.modules["app"].dependencies_status == "resolved_non_empty"


async def test_manual_binaries_respect_maven_sibling_scope_and_wildcard_exclusions(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "scope_and_wildcards"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging>"
        "<modules><module>lib</module><module>bridge</module><module>app</module></modules>",
    )
    _write_pom(
        proj / "lib" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>lib</artifactId><version>1.0</version>",
    )
    _write_pom(
        proj / "bridge" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>bridge</artifactId><version>1.0</version>"
        "<dependencies><dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version></dependency></dependencies>",
    )
    for m_name in ("lib", "bridge", "app"):
        c = proj / m_name / "target" / "classes" / "pkg" / f"{m_name.title()}.class"
        c.parent.mkdir(parents=True)
        c.write_bytes(_VALID_CLASS_BYTES)
    ext_dir = proj / "ext-classes"
    ext_cls = ext_dir / "pkg" / "Ext.class"
    ext_cls.parent.mkdir(parents=True)
    ext_cls.write_bytes(_VALID_CLASS_BYTES)

    app_java = proj / "app" / "src" / "main" / "java" / "pkg" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package pkg;\npublic class App {}\n", encoding="utf-8")

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)

    # A. 手工配置 binaries 包含 test 作用域兄弟 lib -> 绝不能进入 app 的 sonar.java.binaries
    _write_pom(
        proj / "app" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
        "<dependencies><dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version><scope>test</scope></dependency></dependencies>",
    )
    (proj / ".code-quality.toml").write_text(
        '[java]\nbinaries = ["app/target/classes", "lib/target/classes", "ext-classes"]\n',
        encoding="utf-8",
    )
    ctx_manual = await resolve_java_project_context(
        proj,
        [app_java],
        app_config=cfg,
        project_cfg=load_project_config(proj),
        bundled_java_bin=None,
    )
    props = ctx_manual.modules["app"].to_sonar_properties(None)
    lib_cls_str = str((proj / "lib" / "target" / "classes").resolve())
    ext_dir_str = str(ext_dir.resolve())
    assert lib_cls_str not in props.get("sonar.java.binaries", "")
    assert ext_dir_str in props.get("sonar.java.binaries", "")
    assert lib_cls_str in props.get("sonar.java.test.binaries", "")

    # B. 通配符排除 *:* 与 *:lib 必须阻断传递兄弟 lib 进入 app.sibling_binaries
    (proj / ".code-quality.toml").unlink()
    for excl_g, excl_a in (("*", "*"), ("*", "lib")):
        _write_pom(
            proj / "app" / "pom.xml",
            "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
            "<dependencies><dependency><groupId>com.acme</groupId><artifactId>bridge</artifactId>"
            "<version>1.0</version><exclusions><exclusion>"
            f"<groupId>{excl_g}</groupId><artifactId>{excl_a}</artifactId>"
            "</exclusion></exclusions></dependency></dependencies>",
        )
        ctx_ex = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert (proj / "bridge" / "target" / "classes").resolve() in ctx_ex.modules[
            "app"
        ].sibling_binaries
        assert (proj / "lib" / "target" / "classes").resolve() not in ctx_ex.modules[
            "app"
        ].sibling_binaries

    # 正向对照：移除排除后，传递兄弟 lib 正常进入 app.sibling_binaries
    _write_pom(
        proj / "app" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
        "<dependencies><dependency><groupId>com.acme</groupId><artifactId>bridge</artifactId>"
        "<version>1.0</version></dependency></dependencies>",
    )
    ctx_no_ex = await resolve_java_project_context(
        proj,
        [app_java],
        app_config=cfg,
        project_cfg=load_project_config(proj),
        bundled_java_bin=None,
    )
    assert (proj / "lib" / "target" / "classes").resolve() in ctx_no_ex.modules[
        "app"
    ].sibling_binaries


async def test_corrupted_jar_truncated_jmod_and_short_class_files_rejected(
    tmp_path: Path,
) -> None:
    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)

    proj = tmp_path / "archive_class_guard"
    jf = proj / "src" / "pkg" / "App.java"
    jf.parent.mkdir(parents=True)
    jf.write_text("package pkg;\npublic class App {}\n", encoding="utf-8")

    # 1. 中央目录损坏的 .jar 与 2 字节 JM 伪造 .jmod 均必须判定 failed；合法 .jmod 可通过
    bad_jar = proj / "libs" / "corrupt.jar"
    _write_valid_jar(bad_jar)
    raw_jar = bytearray(bad_jar.read_bytes())
    cd_pos = raw_jar.find(b"PK\x01\x02")
    assert cd_pos > 0
    raw_jar[cd_pos : cd_pos + 4] = b"XXXX"
    bad_jar.write_bytes(bytes(raw_jar))

    bad_jmod = proj / "libs" / "short.jmod"
    bad_jmod.write_bytes(b"JM")

    good_jmod = proj / "libs" / "valid.jmod"
    _write_valid_jmod(good_jmod)

    for toml_body, expected_status in (
        ('[java]\nlibraries = ["libs/corrupt.jar"]\n', "failed"),
        ('[java]\nlibraries = ["libs/short.jmod"]\n', "failed"),
        ('[java]\nlibraries = ["libs/valid.jmod"]\n', "resolved_non_empty"),
    ):
        (proj / ".code-quality.toml").write_text(toml_body, encoding="utf-8")
        ctx = await resolve_java_project_context(
            proj,
            [jf],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert ctx.modules["."].dependencies_status == expected_status

    # 2. 0 字节、4 字节、无效 this_class=0 头、截断（24/32/55 字节）及尾部脏字节 .class 均须拒绝
    (proj / ".code-quality.toml").write_text(
        '[java]\nbinaries = ["out"]\nlibraries = ["libs/valid.jmod"]\n', encoding="utf-8"
    )
    cls_file = proj / "out" / "pkg" / "App.class"
    cls_file.parent.mkdir(parents=True)
    invalid_this_zero = b"\xca\xfe\xba\xbe\x00\x00\x00\x3d\x00\x01" + b"\x00" * 14
    for invalid_bytes in (
        b"",
        b"\xca\xfe\xba\xbe",
        invalid_this_zero,
        _VALID_CLASS_BYTES[:24],
        _VALID_CLASS_BYTES[:32],
        _VALID_CLASS_BYTES[:-1],
        _VALID_CLASS_BYTES + b"\x00",
    ):
        cls_file.write_bytes(invalid_bytes)
        ctx_bad = await resolve_java_project_context(
            proj,
            [jf],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert ctx_bad.modules["."].main_binaries == ()
        assert ctx_bad.freshness.is_clean is False

    cls_file.write_bytes(_VALID_CLASS_BYTES)
    ctx_ok = await resolve_java_project_context(
        proj,
        [jf],
        app_config=cfg,
        project_cfg=load_project_config(proj),
        bundled_java_bin=None,
    )
    assert (proj / "out").resolve() in ctx_ok.modules["."].main_binaries
    assert ctx_ok.freshness.is_clean is True


async def test_maven_consumer_scope_mediation_external_parent_and_export_reconciliation(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "mediation_mvn"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging>"
        "<modules><module>lib</module><module>bridge</module><module>app</module></modules>",
    )
    _write_pom(
        proj / "lib" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>lib</artifactId><version>1.0</version>",
    )
    _write_pom(
        proj / "bridge" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>bridge</artifactId><version>1.0</version>"
        "<dependencies><dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version></dependency></dependencies>",
    )
    for m_name in ("lib", "bridge", "app"):
        c = proj / m_name / "target" / "classes" / "pkg" / f"{m_name.title()}.class"
        c.parent.mkdir(parents=True)
        c.write_bytes(_VALID_CLASS_BYTES)
    app_java = proj / "app" / "src" / "main" / "java" / "pkg" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package pkg;\npublic class App {}\n", encoding="utf-8")

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)
    bridge_cls = (proj / "bridge" / "target" / "classes").resolve()
    lib_cls = (proj / "lib" / "target" / "classes").resolve()

    # 1. 消费模块直接 test 依赖 lib（无论声明顺序）与管理传递 lib 为 test -> 均不得污染生产兄弟
    dep_bridge = (
        "<dependency><groupId>com.acme</groupId><artifactId>bridge</artifactId>"
        "<version>1.0</version></dependency>"
    )
    dep_lib_test = (
        "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version><scope>test</scope></dependency>"
    )
    dm_lib_test = (
        "<dependencyManagement><dependencies>"
        "<dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version><scope>test</scope></dependency>"
        "</dependencies></dependencyManagement>"
    )
    for app_body in (
        f"<dependencies>{dep_bridge}{dep_lib_test}</dependencies>",
        f"<dependencies>{dep_lib_test}{dep_bridge}</dependencies>",
        f"{dm_lib_test}<dependencies>{dep_bridge}</dependencies>",
    ):
        _write_pom(
            proj / "app" / "pom.xml",
            "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
            f"{app_body}",
        )
        ctx = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
        assert bridge_cls in ctx.modules["app"].sibling_binaries
        assert lib_cls not in ctx.modules["app"].sibling_binaries

    # 2. 合法普通传递依赖 + 受信任 Maven 权威导出 [bridge-1.0.jar, lib-1.0.jar] -> 二者均保留
    _write_pom(
        proj / "app" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
        f"<dependencies>{dep_bridge}</dependencies>",
    )
    mutate_trusted_projects(paths.config_file, add_path=proj)
    fake_home = tmp_path / "fake_home"
    m2_repo = fake_home / ".m2" / "repository"
    m2_bridge = m2_repo / "com" / "acme" / "bridge" / "1.0" / "bridge-1.0.jar"
    m2_lib = m2_repo / "com" / "acme" / "lib" / "1.0" / "lib-1.0.jar"
    _write_valid_jar(m2_bridge)
    _write_valid_jar(m2_lib)

    async def _export_both(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        output_file.write_text(os.pathsep.join([str(m2_bridge), str(m2_lib)]), encoding="utf-8")
        return 0, ""

    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_export_both,
        ),
    ):
        ctx_both = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
            home_dir=fake_home,
        )
    assert bridge_cls in ctx_both.modules["app"].sibling_binaries
    assert lib_cls in ctx_both.modules["app"].sibling_binaries

    # 3. 外部父 POM (<relativePath/>) 未在本地 reactor 内：省略 scope 时既不静态误注入，
    #    且 Maven 导出为空时严格清空生产兄弟；显式 scope=compile 且导出含 lib JAR 时正常保留
    clear_java_classpath_cache(paths.cache_dir, proj)
    _write_pom(
        proj / "app" / "pom.xml",
        "<parent><groupId>com.ext</groupId><artifactId>corp-parent</artifactId>"
        "<version>9.0</version><relativePath/></parent>"
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
        "<dependencies><dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version></dependency></dependencies>",
    )

    async def _export_empty(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        output_file.write_text("", encoding="utf-8")
        return 0, ""

    # 未信任（静态层）也不得假定外部父级未管理作用域为 compile
    mutate_trusted_projects(paths.config_file, remove_path=proj)
    ctx_ext_static = await resolve_java_project_context(
        proj,
        [app_java],
        app_config=cfg,
        project_cfg=load_project_config(proj),
        bundled_java_bin=None,
    )
    assert lib_cls not in ctx_ext_static.modules["app"].sibling_binaries

    mutate_trusted_projects(paths.config_file, add_path=proj)
    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_export_empty,
        ),
    ):
        ctx_ext_empty = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
        )
    assert ctx_ext_empty.modules["app"].dependencies_status == "resolved_empty"
    assert ctx_ext_empty.modules["app"].sibling_binaries == ()

    # 正向对照：显式声明 compile 且 Maven 导出含 lib-1.0.jar
    clear_java_classpath_cache(paths.cache_dir, proj)
    _write_pom(
        proj / "app" / "pom.xml",
        "<parent><groupId>com.ext</groupId><artifactId>corp-parent</artifactId>"
        "<version>9.0</version><relativePath/></parent>"
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
        "<dependencies><dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version><scope>compile</scope></dependency></dependencies>",
    )

    async def _export_lib(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        output_file.write_text(str(m2_lib), encoding="utf-8")
        return 0, ""

    with (
        patch(
            "code_quality_mcp.core.java_project._resolve_maven_executable",
            return_value=Path("/usr/local/bin/mvn"),
        ),
        patch(
            "code_quality_mcp.core.java_project._exec_maven_build_classpath",
            side_effect=_export_lib,
        ),
    ):
        ctx_ext_compile = await resolve_java_project_context(
            proj,
            [app_java],
            app_config=cfg,
            project_cfg=load_project_config(proj),
            bundled_java_bin=None,
            home_dir=fake_home,
        )
    assert lib_cls in ctx_ext_compile.modules["app"].sibling_binaries
    assert m2_lib.resolve() in ctx_ext_compile.modules["app"].compile_libraries


async def test_manual_libraries_cannot_bypass_maven_test_sibling_scope_isolation(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "manual_lib_isolation"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging><modules><module>lib</module><module>app</module></modules>",
    )
    _write_pom(
        proj / "lib" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>lib</artifactId><version>1.0</version>",
    )
    _write_pom(
        proj / "app" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
        "<dependencies><dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version><scope>test</scope></dependency></dependencies>",
    )
    for m_name in ("lib", "app"):
        c = proj / m_name / "target" / "classes" / "pkg" / f"{m_name.title()}.class"
        c.parent.mkdir(parents=True)
        c.write_bytes(_VALID_CLASS_BYTES)
    ext_jar = proj / "ext-libs" / "helper.jar"
    _write_valid_jar(ext_jar)
    app_java = proj / "app" / "src" / "main" / "java" / "pkg" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package pkg;\npublic class App {}\n", encoding="utf-8")

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    mutate_trusted_projects(paths.config_file, add_path=proj)
    cfg = AppConfig(paths=paths)
    lib_cls = (proj / "lib" / "target" / "classes").resolve()

    async def _export_empty(*, output_file: Path, **_kwargs: Any) -> tuple[int, str]:
        output_file.write_text("", encoding="utf-8")
        return 0, ""

    for toml_body in (
        '[java]\nlibraries = ["lib/target/classes", "ext-libs/helper.jar"]\n',
        '[java]\nextra_libraries = ["lib/target/classes", "ext-libs/helper.jar"]\n',
        '[java]\nextra_test_libraries = ["lib/target/classes"]\n'
        'extra_libraries = ["ext-libs/helper.jar"]\n',
    ):
        (proj / ".code-quality.toml").write_text(toml_body, encoding="utf-8")
        with (
            patch(
                "code_quality_mcp.core.java_project._resolve_maven_executable",
                return_value=Path("/usr/local/bin/mvn"),
            ),
            patch(
                "code_quality_mcp.core.java_project._exec_maven_build_classpath",
                side_effect=_export_empty,
            ),
        ):
            ctx = await resolve_java_project_context(
                proj,
                [app_java],
                app_config=cfg,
                project_cfg=load_project_config(proj),
                bundled_java_bin=None,
            )
        app_mod = ctx.modules["app"]
        props = app_mod.to_sonar_properties(None)
        assert lib_cls not in app_mod.compile_libraries
        assert str(lib_cls) not in props.get("sonar.java.libraries", "")
        assert str(lib_cls) not in props.get("sonar.java.binaries", "")
        assert lib_cls in app_mod.test_libraries
        assert ext_jar.resolve() in app_mod.compile_libraries


async def test_gradle_build_root_promotion_ignores_comments_includebuild_and_supports_multiline(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "gradle_root_cases"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    outer_jar = repo / "libs" / "outer.jar"
    _write_valid_jar(outer_jar)
    (repo / ".code-quality.toml").write_text(
        '[java]\nsource_version = "17"\nlibraries = ["libs/outer.jar"]\n', encoding="utf-8"
    )
    (repo / "build.gradle.kts").write_text("// outer\n", encoding="utf-8")

    indep = repo / "independent"
    indep.mkdir()
    (indep / "build.gradle.kts").write_text(
        "sourceCompatibility = JavaVersion.VERSION_11\n", encoding="utf-8"
    )
    (indep / "settings.gradle.kts").write_text('rootProject.name = "indep"\n', encoding="utf-8")
    indep_java = indep / "src" / "main" / "java" / "pkg" / "Demo.java"
    indep_java.parent.mkdir(parents=True)
    indep_java.write_text("package pkg;\npublic class Demo {}\n", encoding="utf-8")

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths)

    # 1. 不得提升至外层：无 include、单行/块注释、includeBuild、字符串内文本、动态插值表达式
    for settings_body in (
        'rootProject.name = "outer"\n',
        '// include(":independent")\n',
        '/*\n include(":independent")\n*/\n',
        'includeBuild("independent")\n',
        'val hint = """include(":independent")"""\n',
        "println(\"include(':independent')\")\n",
        "println('include(\":independent\")')\n",
        'val m = "independent"\ninclude(":$m")\n',
    ):
        (repo / "settings.gradle.kts").write_text(settings_body, encoding="utf-8")
        ctx = await resolve_java_project_context(
            repo,
            [indep_java],
            app_config=cfg,
            project_cfg=load_project_config(repo),
            bundled_java_bin=None,
        )
        assert ctx.build_root == indep.resolve(), f"不应提升至外层: {settings_body!r}"
        assert ctx.modules["."].java_source == "11"

    # 2. 合法静态 include（单行 Kotlin、多行 Kotlin 带尾逗号、多行 Groovy 无括号）均正常提升至外层
    for settings_body in (
        'include(":independent")\n',
        'include(\n    // subproject\n    ":independent",\n)\n',
        "include ':independent',\n        ':missing'\n",
    ):
        (repo / "settings.gradle.kts").write_text(settings_body, encoding="utf-8")
        ctx = await resolve_java_project_context(
            repo,
            [indep_java],
            app_config=cfg,
            project_cfg=load_project_config(repo),
            bundled_java_bin=None,
        )
        assert ctx.build_root == repo.resolve(), f"应提升至外层聚合根: {settings_body!r}"
        assert ctx.modules["independent"].java_source == "17"


async def test_maven_export_reconciliation_rejects_version_prefix_and_classifier_jars(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "jar_exact_match"
    _write_pom(
        proj / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>root</artifactId><version>1.0</version>"
        "<packaging>pom</packaging><modules><module>lib</module><module>app</module></modules>",
    )
    _write_pom(
        proj / "lib" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>lib</artifactId><version>1.0</version>",
    )
    _write_pom(
        proj / "app" / "pom.xml",
        "<groupId>com.acme</groupId><artifactId>app</artifactId><version>1.0</version>"
        "<dependencies><dependency><groupId>com.acme</groupId><artifactId>lib</artifactId>"
        "<version>1.0</version></dependency></dependencies>",
    )
    for m_name in ("lib", "app"):
        c = proj / m_name / "target" / "classes" / "pkg" / f"{m_name.title()}.class"
        c.parent.mkdir(parents=True)
        c.write_bytes(_VALID_CLASS_BYTES)
    app_java = proj / "app" / "src" / "main" / "java" / "pkg" / "App.java"
    app_java.parent.mkdir(parents=True)
    app_java.write_text("package pkg;\npublic class App {}\n", encoding="utf-8")

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    mutate_trusted_projects(paths.config_file, add_path=proj)
    cfg = AppConfig(paths=paths)
    lib_cls = (proj / "lib" / "target" / "classes").resolve()

    fake_home = tmp_path / "fake_home"
    m2 = fake_home / ".m2" / "repository"
    cases: list[tuple[Path, bool]] = [
        (m2 / "com" / "acme" / "lib" / "1.0" / "lib-1.0.jar", True),
        (m2 / "com" / "acme" / "lib" / "1.0-RC1" / "lib-1.0-RC1.jar", False),
        (m2 / "com" / "acme" / "lib" / "1.0" / "lib-1.0-tests.jar", False),
        (m2 / "com" / "other" / "lib" / "1.0" / "lib-1.0.jar", False),
        (m2 / "cn" / "com" / "acme" / "lib" / "1.0" / "lib-1.0.jar", False),
        (m2 / "com" / "acme" / "lib" / "0.9" / "lib-0.9.jar", False),
    ]
    for jar_path, should_inject_sibling in cases:
        _write_valid_jar(jar_path)
        clear_java_classpath_cache(paths.cache_dir, proj)

        async def _export_one(
            *, output_file: Path, _jar: Path = jar_path, **_kwargs: Any
        ) -> tuple[int, str]:
            output_file.write_text(str(_jar), encoding="utf-8")
            return 0, ""

        with (
            patch(
                "code_quality_mcp.core.java_project._resolve_maven_executable",
                return_value=Path("/usr/local/bin/mvn"),
            ),
            patch(
                "code_quality_mcp.core.java_project._exec_maven_build_classpath",
                side_effect=_export_one,
            ),
        ):
            ctx = await resolve_java_project_context(
                proj,
                [app_java],
                app_config=cfg,
                project_cfg=load_project_config(proj),
                bundled_java_bin=None,
                home_dir=fake_home,
            )
        app_mod = ctx.modules["app"]
        assert jar_path.resolve() in app_mod.compile_libraries
        assert (lib_cls in app_mod.sibling_binaries) is should_inject_sibling, (
            f"制品 {jar_path} 兄弟注入结果不符合预期"
        )
