"""中文 Javadoc 静态检查引擎（javadoc:J001~J007）与分类器回归单元测试"""

from __future__ import annotations

from pathlib import Path

from code_quality_mcp.backends.javadoc_spec.backend import JavadocSpecBackend
from code_quality_mcp.config import RuleOverride
from code_quality_mcp.quality.categorization import categorize_finding


async def _run_javadoc(
    tmp_path: Path, code: str, filename: str = "Demo.java"
) -> list[tuple[str, int]]:
    target = tmp_path / filename
    target.write_text(code, encoding="utf-8")
    backend = JavadocSpecBackend()
    report = await backend.analyze_files([target], tmp_path)
    assert report.status == "ok"
    return [(f.rule_id, f.range.start_line if f.range else 0) for f in report.findings]


async def test_j001_j002_j003_j004_j005_positive_and_negative_cases(tmp_path: Path) -> None:
    clean_code = """/**
 * 文件顶部版权声明（普通文件，非 package-info.java，不应触发校验）
 */
package com.acme;

/**
 * 泛型仓库接口。
 *
 * @param <T> 领域实体类型
 * @author alice
 */
public interface Repo<T> {
    /** 查询实体详情。 @author alice */
    T find(Repo<T> this, String id, String... tags);
}

/**
 * 用户记录模型。
 *
 * @param id 唯一标识
 * @param name 展示名称
 */
public record UserRecord(long id, String name) {
    /**
     * 校验紧凑构造器参数。
     *
     * @param id 唯一标识
     * @param name 展示名称
     */
    public UserRecord {}
}

class Child implements Repo<String> {
    /** {@inheritDoc} */
    @Override
    public String find(Repo<String> this, String id, String... tags) {
        return id;
    }

    // 未写 Javadoc 的私有方法不强迫补写
    private void helper() {}
}
"""
    assert await _run_javadoc(tmp_path, clean_code) == []

    bad_code = """package com.acme;

/*** 装饰分隔墙不应被当作 Javadoc ***/
public class BadDoc<T> {
    /** */
    private int emptyDoc;

    /**
     * 缺少句号且调用 v1.2 或 {@code foo.bar}
     * @return 结果说明
     * @param x 参数说明
     * @param wrongName 不存在参数
     * @param x 重复参数
     * @param <U> 不存在的泛型
     * @author ${USER}
     */
    public String broken(int x) {
        return "";
    }

    /**
     * 执行清理。
     *
     * @param a
     * @return 不允许在 void 方法写返回值
     */
    public void cleanup(int a) {}
}
"""
    hits = await _run_javadoc(tmp_path, bad_code)
    hit_rules = {rule for rule, _ in hits}
    assert "javadoc:J001" in hit_rules
    assert "javadoc:J002" in hit_rules
    assert "javadoc:J003" in hit_rules
    assert "javadoc:J004" in hit_rules
    assert "javadoc:J005" in hit_rules


async def test_j006_owned_todo_allowed_and_j007_suppression_boundaries(tmp_path: Path) -> None:
    code = """package com.acme;

public class MarkersAndSuppress {
    // TODO(alice) 下季度切换批量接口
    // TODO(team-core) 保留归属人放行
    // 文档提及 `TODO` 与 {@code FIXME} 不误报
    // TODO 裸待办必须拦截
    // TODO() 空括号必须拦截
    // FIXME 必须拦截
    // HACK 必须拦截

    /**
     * 方法自身 Javadoc 不应算作 @SuppressWarnings 的抑制原因。
     */
    @SuppressWarnings("unchecked")
    public void missingReason() {}

    // 第三方反序列化接口返回原始集合，调用前已完成 schema 校验
    @SuppressWarnings("unchecked")
    public void withPrevLineReason() {}

    @SuppressWarnings("rawtypes") // 兼容旧版客户端回调
    public void withSameLineReason() {}

    // 即使有注释也不允许 all 宽泛抑制
    @SuppressWarnings({"unchecked", "all"})
    public void forbidAll() {}

    public int nosonarCases() {
        int a = 1; // NOSONAR
        int b = 2; // NOSONAR 仅占位测试常量
        return a + b;
    }
}
"""
    hits = await _run_javadoc(tmp_path, code)
    j006_lines = [line for rule, line in hits if rule == "javadoc:J006"]
    j007_lines = [line for rule, line in hits if rule == "javadoc:J007"]

    # 第 4/5/6 行放行，第 7/8/9/10 行拦截
    assert j006_lines == [7, 8, 9, 10]
    # missingReason(15)、forbidAll(26)、裸 NOSONAR(30) 均拦截；有原因的 19/22/31 放行
    assert j007_lines == [15, 26, 30]


async def test_javadoc_rule_overrides_explain_and_categorization(tmp_path: Path) -> None:
    target = tmp_path / "OnlyJ001.java"
    target.write_text("/** 缺少句号 */\npublic class OnlyJ001 {}\n", encoding="utf-8")

    disabled_backend = JavadocSpecBackend({"javadoc:J001": RuleOverride(is_active=False)})
    rep = await disabled_backend.analyze_files([target], tmp_path)
    assert rep.findings == ()

    exp = await disabled_backend.explain_rule("javadoc:J001")
    assert exp is not None
    assert exp.rule_key == "javadoc:J001"
    assert exp.source == "javadoc"
    assert "句号" in exp.description_markdown

    # 验证分类器映射无误归（特别是 java:S6809 消息含 injected 不得误归 security）
    assert categorize_finding("javadoc:J004", "参数不一致") == "documentation"
    assert categorize_finding("javadoc:J007", "缺少原因") == "configuration"
    assert (
        categorize_finding(
            "java:S6809",
            "Methods should not call same-class @Transactional methods; use injected proxy",
        )
        == "bug"
    )
    assert categorize_finding("java:S3649", "Avoid SQL injection vulnerability") == "security"
