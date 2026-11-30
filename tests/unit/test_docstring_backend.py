"""《Python 注释与 Docstring 规范》静态检查后端 D001~D007 全规则正反例单元测试"""

from __future__ import annotations

from pathlib import Path

from code_quality_mcp.backends.docstring_spec.backend import DocstringSpecBackend
from code_quality_mcp.config import RuleOverride


async def test_docstring_rules_d001_to_d007_violations(tmp_path: Path) -> None:
    bad_code = '''"""模块首行误加了中文句号。"""


class SampleService:
    """类摘要后未空一行直接写正文
    这是紧挨着第二行的错误写法。
    """

    def sphinx_and_bad_args(self, real_param: int) -> int:
        """测试 Sphinx 与错误参数列表

        :param real_param: 错误的 Sphinx 标记

        Args:
            self: 违规列出了 self。
            ghost_param: 签名中不存在的参数。

        Yields:
            误在非生成器函数使用了 Yields。
        """
        return real_param

    def gen_with_returns(self) -> object:
        """生成器误用 Returns 分段

        Returns:
            错误分段。
        """
        yield 1


# TODO: 清理这里的临时标记
x = 1  # noqa
y = 2  # type: ignore
# noinspection
z = 3
'''
    sample_path = tmp_path / "bad_sample.py"
    sample_path.write_text(bad_code, encoding="utf-8")

    backend = DocstringSpecBackend()
    report = await backend.analyze_files([sample_path], tmp_path)
    rule_ids = [f.rule_id for f in report.findings]

    assert "docstring:D001" in rule_ids
    assert "docstring:D002" in rule_ids
    assert "docstring:D003" in rule_ids
    assert sum(1 for r in rule_ids if r == "docstring:D004") == 2
    assert sum(1 for r in rule_ids if r == "docstring:D005") == 2
    assert "docstring:D006" in rule_ids
    assert sum(1 for r in rule_ids if r == "docstring:D007") == 3


async def test_folded_single_line_docstring_triggers_d002(tmp_path: Path) -> None:
    folded = '''def get_id() -> str:
    """只有一行摘要却把闭合三引号折到了下一行
    """
    return "ok"
'''
    f_path = tmp_path / "folded.py"
    f_path.write_text(folded, encoding="utf-8")
    report = await DocstringSpecBackend().analyze_files([f_path], tmp_path)
    assert [f.rule_id for f in report.findings] == ["docstring:D002"]


async def test_compliant_python_code_has_zero_findings(tmp_path: Path) -> None:
    clean_code = '''"""完全合规的模块摘要

正文段落可以正常使用中文句号，也可以引用反引号包裹的技术词 `TODO`。
"""

from collections.abc import Iterator


def outer_regular_func(limit: int, *, strict: bool = False) -> int:
    """包含内部嵌套生成器的普通函数不应误判为生成器

    Args:
        limit: 最大处理上限。
            续行中即使出现冒号 key: value 也不应被误识别为新参数名。
        strict: 是否启用严格模式。

    Returns:
        最终汇总数值。
    """
    def _inner_gen() -> Iterator[int]:
        yield limit

    val = sum(_inner_gen())  # noqa: BLE001
    typed_val: int = val  # type: ignore[assignment]
    # sonar 特定抑制需允许通过
    same = typed_val  # NOSONAR
    return same
'''
    f_path = tmp_path / "clean.py"
    f_path.write_text(clean_code, encoding="utf-8")
    backend = DocstringSpecBackend()
    report = await backend.analyze_files([f_path], tmp_path)
    assert report.findings == ()

    # 验证规则说明与规则开关覆盖
    exp = await backend.explain_rule("docstring:D004")
    assert exp is not None
    assert exp.rule_key == "docstring:D004"

    disabled_backend = DocstringSpecBackend({"docstring:D001": RuleOverride(is_active=False)})
    d1_file = tmp_path / "d1.py"
    d1_file.write_text('"""带句号但已关闭 D001。"""\n', encoding="utf-8")
    rep_disabled = await disabled_backend.analyze_files([d1_file], tmp_path)
    assert rep_disabled.findings == ()
