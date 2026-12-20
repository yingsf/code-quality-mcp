"""《Python 注释与 Docstring 规范》静态检查后端实现"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from code_quality_mcp.backends.base import AnalysisBackend
from code_quality_mcp.backends.docstring_spec.parser import parse_python_source
from code_quality_mcp.backends.docstring_spec.rules import (
    RULE_DEFINITIONS,
    evaluate_docstring_rules,
    get_docstring_rule_explanation,
)
from code_quality_mcp.config import RuleOverride
from code_quality_mcp.quality.models import BackendExecutionReport, RuleExplanation, SourceFinding


class DocstringSpecBackend(AnalysisBackend):
    """执行 Python 中文注释与 Docstring 结构硬规则（D001~D007）的本地零依赖后端"""

    def __init__(self, rule_overrides: Mapping[str, RuleOverride] | None = None) -> None:
        """初始化后端并根据用户配置计算启用的规则集合

        Args:
            rule_overrides: 可选的全局规则开关映射表。
        """
        self._overrides = dict(rule_overrides or {})

    @property
    def name(self) -> str:
        """后端标识名称"""
        return "docstring"

    def supported_extensions(self) -> set[str]:
        """支持的 Python 源码扩展名集合"""
        return {".py", ".pyi"}

    def _active_rules(self) -> set[str]:
        active: set[str] = set()
        for rule_id in RULE_DEFINITIONS:
            override = self._overrides.get(rule_id)
            if override is None or override.is_active:
                active.add(rule_id)
        return active

    def _analyze_sync(
        self,
        file_paths: Sequence[Path],
    ) -> tuple[list[SourceFinding], list[str]]:
        active = self._active_rules()
        if not active:
            return [], []

        findings: list[SourceFinding] = []
        failed: list[str] = []
        for path in file_paths:
            try:
                source_text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                failed.append(str(path))
                continue
            parsed = parse_python_source(source_text)
            if parsed is None:
                continue
            findings.extend(
                evaluate_docstring_rules(
                    parsed,
                    file_path=str(path),
                    active_rules=active,
                )
            )
        return findings, failed

    async def analyze_files(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        include_raw: bool = False,
        scope_truncated: bool = False,
        omitted_file_count: int = 0,
    ) -> BackendExecutionReport:
        """在工作线程中并发安全地扫描给定 Python 文件集合

        Args:
            file_paths: 待扫描文件路径序列。
            project_root: 所属项目根目录。
            include_raw: 是否附带原始字典（本后端本身输出即为精简结构）。
            scope_truncated: 上游候选范围是否截断（本后端仅作接口契约兼容）。
            omitted_file_count: 上游因截断遗漏的文件数。

        Returns:
            包含检出列表与耗时的执行报告。
        """
        _ = (project_root, include_raw, scope_truncated, omitted_file_count)
        started = time.perf_counter()
        findings, failed = await asyncio.to_thread(self._analyze_sync, file_paths)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        failed_set = set(failed)
        succeeded = [p for p in file_paths if str(p) not in failed_set]
        status = "partial_success" if failed else "ok"
        return BackendExecutionReport(
            backend=self.name,
            status=status,
            duration_ms=elapsed_ms,
            analyzed_file_count=len(succeeded),
            analyzed_files=tuple(p.as_posix() for p in succeeded),
            findings=tuple(findings),
            failed_files=tuple(failed),
        )

    async def explain_rule(self, rule_key: str) -> RuleExplanation | None:
        """返回 docstring:D001~D007 的中文规则说明与正反示例"""
        return get_docstring_rule_explanation(rule_key)
