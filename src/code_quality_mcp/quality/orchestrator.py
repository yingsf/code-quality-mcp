"""通用多后端并行分析编排器

负责按文件后缀把待分析文件路由至已注册的分析后端（如 Sonar SLOOP 与 Docstring 规范引擎），
汇总部分成功状态，执行归一化去重、严重度过滤、Top-N 截断并生成不截断的全量统计摘要。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from code_quality_mcp.backends.base import AnalysisBackend
from code_quality_mcp.core.path_utils import from_file_uri, is_file_supported
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.quality.deduplication import deduplicate_findings
from code_quality_mcp.quality.models import (
    AnalysisSummary,
    BackendExecutionReport,
    QualityAnalysisResult,
    RuleExplanation,
    SourceFinding,
    UnifiedFinding,
)
from code_quality_mcp.quality.severity import highest_severity, passes_severity_filter


class QualityOrchestrator:
    """多静态分析后端并行调度与结果聚合器"""

    def __init__(self, backends: Sequence[AnalysisBackend]) -> None:
        """初始化编排器并按后端名称建立索引

        Args:
            backends: 已实例化的静态分析后端序列。
        """
        self._backends: dict[str, AnalysisBackend] = {b.name: b for b in backends}

    @property
    def backend_names(self) -> tuple[str, ...]:
        """当前已注册的全部后端名称元组"""
        return tuple(self._backends.keys())

    def resolve_backends(self, backend_mode: str = "auto") -> list[AnalysisBackend]:
        """按 backend_mode 解析本次参与执行的后端列表

        Args:
            backend_mode: 传 auto 表示启用全部已注册后端，也可传单个或逗号分隔的后端名称。

        Returns:
            匹配的分析后端实例列表。

        Raises:
            CodeQualityMcpError: 当指定的后端名不存在或无可用后端时抛出。
        """
        cleaned = backend_mode.strip().lower()
        if not self._backends:
            raise CodeQualityMcpError(
                ErrorCode.NO_ANALYSIS_BACKEND_AVAILABLE,
                "当前未注册任何可用的静态分析后端",
            )
        if not cleaned or cleaned == "auto":
            return list(self._backends.values())

        requested = [part.strip() for part in cleaned.split(",") if part.strip()]
        unknown = [name for name in requested if name not in self._backends]
        if unknown:
            avail = ", ".join(self._backends)
            raise CodeQualityMcpError(
                ErrorCode.BAD_REQUEST,
                f"未知的分析后端名称: {', '.join(unknown)}（可用后端: {avail}）",
            )
        return [self._backends[name] for name in requested]

    def allowed_extensions_and_filenames(
        self,
        backend_mode: str = "auto",
    ) -> tuple[set[str], set[str]]:
        """汇总目标后端集合所支持的全部文件扩展名与特殊文件名"""
        selected = self.resolve_backends(backend_mode)
        exts: set[str] = set()
        names: set[str] = set()
        for backend in selected:
            exts.update(backend.supported_extensions())
            names.update(backend.supported_filenames())
        return exts, names

    async def analyze_files(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        backend_mode: str = "auto",
        min_severity: str | None = None,
        errors_only: bool = False,
        max_findings: int = 100,
        include_raw: bool = False,
        scope_truncated: bool = False,
        omitted_file_count: int = 0,
    ) -> QualityAnalysisResult:
        """并行调度各适用后端分析指定文件并聚合最终报告

        Args:
            file_paths: 已校验合法的目标文件路径序列。
            project_root: 规范化后的所属项目根目录。
            backend_mode: 后端选择模式，默认为 auto。
            min_severity: 可选的最低严重度阈值过滤。
            errors_only: 为 True 时仅保留 CRITICAL 与 BLOCKER 级别问题。
            max_findings: 返回明细列表的最大条数上限，默认为 100。
            include_raw: 是否保留底层引擎原始字典。
            scope_truncated: 上游候选文件集合是否发生截断。
            omitted_file_count: 因截断被遗漏的目标文件数量。

        Returns:
            包含去重后 Top-N 明细、全量统计摘要与各后端执行状态的统一结果。
        """
        selected = self.resolve_backends(backend_mode)
        if not file_paths:
            empty_summary = _build_summary(
                0,
                [],
                max_findings=max_findings,
                project_root=project_root,
                selected_file_count=0,
                skipped_file_count=0,
            )
            return QualityAnalysisResult(
                status="ok",
                project_root=str(project_root),
                findings=(),
                summary=empty_summary,
                backends=(),
            )

        scheduled_matching: list[list[Path]] = []
        tasks: list[asyncio.Task[BackendExecutionReport]] = []
        for backend in selected:
            # 单次请求内每个后端只查询一次扩展名与特殊文件名，避免重复探测运行时资产
            exts = backend.supported_extensions()
            names = backend.supported_filenames()
            matching = [p for p in file_paths if is_file_supported(p, exts, names)]
            if not matching:
                continue
            scheduled_matching.append(matching)
            tasks.append(
                asyncio.create_task(
                    backend.analyze_files(
                        matching,
                        project_root,
                        include_raw=include_raw,
                        scope_truncated=scope_truncated,
                        omitted_file_count=omitted_file_count,
                    )
                )
            )

        reports = tuple(await asyncio.gather(*tasks)) if tasks else ()
        all_source_findings: list[SourceFinding] = []
        for rep in reports:
            all_source_findings.extend(rep.findings)

        deduped = deduplicate_findings(all_source_findings, project_root=project_root)
        filtered = [
            f
            for f in deduped
            if passes_severity_filter(
                f.severity, errors_only=errors_only, min_severity=min_severity
            )
        ]

        effective_limit = max(1, max_findings)
        selected_count, total_analyzed, failed_count, skipped_count = _compute_file_coverage_counts(
            file_paths, scheduled_matching, reports
        )
        summary = _build_summary(
            total_analyzed,
            filtered,
            max_findings=effective_limit,
            project_root=project_root,
            selected_file_count=selected_count,
            failed_file_count=failed_count,
            skipped_file_count=skipped_count,
        )
        sliced = tuple(filtered[:effective_limit])

        overall_status = _compute_overall_status(reports)

        return QualityAnalysisResult(
            status=overall_status,
            project_root=str(project_root),
            findings=sliced,
            summary=summary,
            backends=reports,
        )

    async def explain_rule(self, rule_key: str) -> RuleExplanation:
        """向已注册后端查询指定规则编号的详细离线文档

        Args:
            rule_key: 完整规则编号（如 python:S3776、docstring:D001）。

        Returns:
            匹配规则的结构化说明。

        Raises:
            CodeQualityMcpError: 当所有后端均不存在该规则编号时抛出 RULE_NOT_FOUND。
        """
        cleaned = rule_key.strip()
        if not cleaned:
            raise CodeQualityMcpError(ErrorCode.BAD_REQUEST, "rule_key 不能为空")

        for backend in self._backends.values():
            result = await backend.explain_rule(cleaned)
            if result is not None:
                return result

        raise CodeQualityMcpError(
            ErrorCode.RULE_NOT_FOUND,
            f"未找到规则说明: {cleaned}",
            details={"ruleKey": cleaned},
        )

    async def clear_cache(
        self,
        project_root: Path | None = None,
        *,
        restart_engine: bool = False,
    ) -> list[dict[str, object]]:
        """通知全部后端清理指定项目缓存或重启引擎"""
        results: list[dict[str, object]] = []
        for backend in self._backends.values():
            res = await backend.clear_cache(project_root, restart_engine=restart_engine)
            results.append(res)
        return results

    async def close(self) -> None:
        """优雅关闭所有已注册后端"""
        for backend in self._backends.values():
            await backend.close()


def _compute_overall_status(reports: tuple[BackendExecutionReport, ...]) -> str:
    if not reports:
        return "ok"
    if all(r.status == "error" for r in reports):
        return "error"
    if all(r.status == "capability_missing" for r in reports):
        return "capability_missing"
    if any(r.status != "ok" for r in reports):
        return "partial_success"
    return "ok"


def _normalize_reported_path(raw: str) -> str:
    if raw.startswith("file://"):
        try:
            return from_file_uri(raw).as_posix()
        except ValueError:
            return raw
    return Path(raw).as_posix()


def _compute_file_coverage_counts(
    file_paths: Sequence[Path],
    scheduled_matching: Sequence[list[Path]],
    reports: tuple[BackendExecutionReport, ...],
) -> tuple[int, int, int, int]:
    """按各后端实际成功覆盖与失败文件并集计算选择数、成功分析数、失败数与跳过数"""
    selected_unique = {p.as_posix() for p in file_paths}
    covered_files: set[str] = set()
    failed_files: set[str] = set()
    fallback_max = 0
    for matching_paths, rep in zip(scheduled_matching, reports, strict=True):
        if rep.analyzed_files:
            covered_files.update(rep.analyzed_files)
        elif (
            rep.analyzed_file_count > 0
            and not rep.failed_files
            and rep.analyzed_file_count == len(matching_paths)
        ):
            covered_files.update(p.as_posix() for p in matching_paths)
        elif rep.analyzed_file_count > 0:
            fallback_max = max(fallback_max, rep.analyzed_file_count)
        for failed_raw in rep.failed_files:
            norm = _normalize_reported_path(failed_raw)
            if norm in selected_unique:
                failed_files.add(norm)

    selected_count = len(selected_unique)
    analyzed_count = min(selected_count, max(len(covered_files), fallback_max))
    failed_only = failed_files - covered_files
    failed_count = min(max(0, selected_count - analyzed_count), len(failed_only))
    skipped_count = max(0, selected_count - analyzed_count - failed_count)
    return selected_count, analyzed_count, failed_count, skipped_count


def _build_summary(
    analyzed_files_count: int,
    findings: list[UnifiedFinding],
    *,
    max_findings: int,
    project_root: Path,
    selected_file_count: int = 0,
    failed_file_count: int = 0,
    skipped_file_count: int = 0,
) -> AnalysisSummary:
    sev_counter: Counter[str] = Counter()
    cat_counter: Counter[str] = Counter()
    rule_counter: Counter[str] = Counter()
    file_counter: Counter[str] = Counter()

    for item in findings:
        sev_counter[item.severity] += 1
        cat_counter[item.category] += 1
        rule_counter[item.rule_id] += 1
        try:
            rel_file = Path(item.file_path).relative_to(project_root).as_posix()
        except ValueError:
            rel_file = item.file_path
        file_counter[rel_file] += 1

    top_rules = tuple(
        {"ruleId": r_id, "count": cnt}
        for r_id, cnt in sorted(rule_counter.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    )
    top_files = tuple(
        {"file": f_path, "count": cnt}
        for f_path, cnt in sorted(file_counter.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    )

    total = len(findings)
    returned = min(total, max_findings)
    return AnalysisSummary(
        total_files_analyzed=analyzed_files_count,
        selected_file_count=selected_file_count,
        failed_file_count=failed_file_count,
        skipped_file_count=skipped_file_count,
        total_findings=total,
        returned_findings=returned,
        truncated=total > max_findings,
        highest_severity=highest_severity(sev_counter.keys()),
        by_severity=dict(sorted(sev_counter.items())),
        by_category=dict(sorted(cat_counter.items())),
        top_rules=top_rules,
        top_files=top_files,
    )
