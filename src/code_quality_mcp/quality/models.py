"""精简高信号静态分析数据模型定义

提炼智能体定位与修复问题所需的 flows、quickFixes 与 impacts，默认隐藏体积庞大的原始引擎字典，
并在整仓扫描场景提供不截断的全量统计摘要。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class UnifiedRange:
    """1-based 源码行列区间定位结构"""

    start_line: int
    start_column: int = 1
    end_line: int | None = None
    end_column: int | None = None

    def to_dict(self) -> dict[str, int]:
        """转换为驼峰命名 JSON 字典"""
        return {
            "startLine": self.start_line,
            "startColumn": self.start_column,
            "endLine": self.end_line if self.end_line is not None else self.start_line,
            "endColumn": self.end_column if self.end_column is not None else self.start_column,
        }


@dataclass(frozen=True, slots=True)
class FindingFlowLocation:
    """复杂规则（如认知复杂度 S3776）的紧凑次要位置提示"""

    file_path: str
    line: int
    end_line: int
    message: str

    def to_dict(self) -> dict[str, Any]:
        """转换为紧凑 JSON 字典"""
        payload: dict[str, Any] = {
            "filePath": self.file_path,
            "line": self.line,
        }
        if self.end_line != self.line:
            payload["endLine"] = self.end_line
        if self.message:
            payload["message"] = self.message
        return payload


@dataclass(frozen=True, slots=True)
class QuickFixSummary:
    """引擎原生提供的确定性快速修复建议摘要"""

    message: str
    edits: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """转换为紧凑 JSON 字典"""
        payload: dict[str, Any] = {"message": self.message}
        if self.edits:
            payload["edits"] = list(self.edits)
        return payload


@dataclass(frozen=True, slots=True)
class SourceFinding:
    """单个静态分析后端产出的原始标准化检出项"""

    source: str
    rule_id: str
    severity: str
    message: str
    file_path: str
    range: UnifiedRange | None = None
    flows: tuple[FindingFlowLocation, ...] = ()
    quick_fixes: tuple[QuickFixSummary, ...] = ()
    clean_code_attribute: str | None = None
    impacts: dict[str, str] = field(default_factory=dict)
    raw: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class UnifiedFinding:
    """经严重度归一化、分类与去重后的对外统一问题结构"""

    finding_id: str
    source: str
    sources: tuple[str, ...]
    rule_id: str
    rule_ids: tuple[str, ...]
    severity: str
    category: str
    file_path: str
    range: UnifiedRange | None
    message: str
    flows: tuple[FindingFlowLocation, ...] = ()
    quick_fixes: tuple[QuickFixSummary, ...] = ()
    clean_code_attribute: str | None = None
    impacts: dict[str, str] = field(default_factory=dict)
    raw: dict[str, Any] | None = None

    def to_dict(self, *, include_raw: bool = False) -> dict[str, Any]:
        """序列化为面向智能体优化的精简 JSON 字典"""
        payload: dict[str, Any] = {
            "findingId": self.finding_id,
            "source": self.source,
            "ruleId": self.rule_id,
            "severity": self.severity,
            "category": self.category,
            "filePath": self.file_path,
            "range": self.range.to_dict() if self.range is not None else None,
            "message": self.message,
        }
        if len(self.sources) > 1:
            payload["sources"] = list(self.sources)
            payload["ruleIds"] = list(self.rule_ids)
        if self.flows:
            payload["flows"] = [f.to_dict() for f in self.flows]
        if self.quick_fixes:
            payload["quickFixes"] = [qf.to_dict() for qf in self.quick_fixes]
        if self.clean_code_attribute:
            payload["cleanCodeAttribute"] = self.clean_code_attribute
        if self.impacts:
            payload["impacts"] = dict(self.impacts)
        if include_raw and self.raw is not None:
            payload["raw"] = self.raw
        return payload


@dataclass(frozen=True, slots=True)
class BackendExecutionReport:
    """单后端在一次分析任务中的运行度量、能力缺口与批次错误汇总"""

    backend: str
    status: str
    duration_ms: int
    analyzed_file_count: int
    findings: tuple[SourceFinding, ...] = ()
    failed_files: tuple[str, ...] = ()
    batch_errors: tuple[str, ...] = ()
    skipped_file_count: int = 0
    analyzed_files: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_status_dict(self) -> dict[str, Any]:
        """转换为对外报告的后端状态摘要字典"""
        payload: dict[str, Any] = {
            "backend": self.backend,
            "status": self.status,
            "durationMs": self.duration_ms,
            "analyzedFileCount": self.analyzed_file_count,
            "findingCount": len(self.findings),
        }
        if self.skipped_file_count > 0:
            payload["skippedFileCount"] = self.skipped_file_count
        if self.failed_files:
            payload["failedFiles"] = list(self.failed_files)
        if self.batch_errors:
            payload["batchErrors"] = list(self.batch_errors)
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload


@dataclass(frozen=True, slots=True)
class AnalysisSummary:
    """不受 max_findings 截断影响的全量统计摘要"""

    total_files_analyzed: int
    total_findings: int
    returned_findings: int
    truncated: bool
    highest_severity: str | None
    by_severity: dict[str, int]
    by_category: dict[str, int]
    top_rules: tuple[dict[str, Any], ...]
    top_files: tuple[dict[str, Any], ...]
    selected_file_count: int = 0
    failed_file_count: int = 0
    skipped_file_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """转换为 JSON 摘要字典"""
        return {
            "totalFilesAnalyzed": self.total_files_analyzed,
            "selectedFileCount": self.selected_file_count,
            "failedFileCount": self.failed_file_count,
            "skippedFileCount": self.skipped_file_count,
            "totalFindings": self.total_findings,
            "returnedFindings": self.returned_findings,
            "truncated": self.truncated,
            "highestSeverity": self.highest_severity,
            "bySeverity": dict(self.by_severity),
            "byCategory": dict(self.by_category),
            "topRules": list(self.top_rules),
            "topFiles": list(self.top_files),
        }


@dataclass(frozen=True, slots=True)
class QualityAnalysisResult:
    """统一代码质量分析接口的完整返回结构"""

    status: str
    project_root: str
    findings: tuple[UnifiedFinding, ...]
    summary: AnalysisSummary
    backends: tuple[BackendExecutionReport, ...]

    def to_dict(self, *, include_raw: bool = False) -> dict[str, Any]:
        """序列化为对外 MCP 工具 JSON 响应结构"""
        return {
            "status": self.status,
            "projectRoot": self.project_root,
            "summary": self.summary.to_dict(),
            "backends": [b.to_status_dict() for b in self.backends],
            "findings": [f.to_dict(include_raw=include_raw) for f in self.findings],
        }


@dataclass(frozen=True, slots=True)
class RuleExplanation:
    """离线查询某条静态检查规则的结构化说明"""

    rule_key: str
    source: str
    name: str
    severity: str
    category: str
    description_markdown: str
    params: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 字典"""
        payload: dict[str, Any] = {
            "ruleKey": self.rule_key,
            "source": self.source,
            "name": self.name,
            "severity": self.severity,
            "category": self.category,
            "description": self.description_markdown,
        }
        if self.params:
            payload["parameters"] = list(self.params)
        return payload
