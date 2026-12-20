"""多语言（Python / Java）架构代码评审确定性预检证据包（Preflight Bundle）生成器

自动收集 Git 工作树与基准分支变更范围、全仓 Python/Java 依赖图谱与高风险架构代码位点索引，
显式报告范围覆盖率（无静默截断）及过滤后的 Sonar 架构问题（100% 排除 docstring:* 与 javadoc:*）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from code_quality_mcp.backends.base import AnalysisBackend
from code_quality_mcp.config import load_project_config
from code_quality_mcp.core.git_changes import (
    GitScopeInfo,
    collect_git_changes,
    collect_project_files,
    is_git_repository,
    is_path_excluded_or_skipped,
)
from code_quality_mcp.core.path_utils import resolve_clean_path, validate_target_files
from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode
from code_quality_mcp.preflight.java_analyzer import analyze_java_architecture_sync
from code_quality_mcp.preflight.python_analyzer import analyze_python_architecture_sync
from code_quality_mcp.quality.categorization import ARCHITECTURE_RELEVANT_CATEGORIES
from code_quality_mcp.quality.deduplication import deduplicate_findings
from code_quality_mcp.resources.standards import StandardDocumentInfo, load_bundled_standard

VALID_REVIEW_MODES: frozenset[str] = frozenset({"review", "gate", "scout", "rereview", "audit"})
VALID_LANGUAGES: frozenset[str] = frozenset({"auto", "python", "java", "all"})
MAX_EXPLICIT_TARGET_FILES = 200
MAX_AUTO_TARGET_FILES = 500
_JAVA_EXT = ".java"

_MODE_SUMMARY_MAP: dict[str, str] = {
    "review": "正式只读审查：输出 Findings、Craftsmanship、Verification、Open Questions、Verdict。",
    "gate": "合并门禁只读审查：任何 High 问题或相关验证失败必须明确阻断合并。",
    "scout": "开发协助只读探路：按 Must Fix、Recommended、Keep、Verification Needed 四段输出。",
    "rereview": (
        "修复后只读闭环复审：核查上轮根因闭合、同机制上游消费者与收尾终态覆盖、回归测试及新副作用。"
    ),
    "audit": (
        "完整性验收只读审查：附带 Acceptance Matrix 对照表，"
        "完成硬编码、外部目录依赖与合同版本专项核查。"
    ),
}


def _select_review_target_files(
    *,
    resolved_root: Path,
    file_paths: Sequence[str | Path] | None,
    git_info: GitScopeInfo | None,
    all_source_files: list[Path],
    requested_language: str,
    exclusions: tuple[str, ...],
    sonar_backend: AnalysisBackend | None,
) -> tuple[list[Path], dict[str, Any]]:
    if file_paths:
        allowed_exts = {".py", ".pyi", _JAVA_EXT}
        if sonar_backend is not None:
            allowed_exts = allowed_exts | sonar_backend.supported_extensions()
        validated = validate_target_files(
            file_paths,
            project_root=resolved_root,
            allowed_extensions=allowed_exts,
            allowed_filenames=sonar_backend.supported_filenames() if sonar_backend else None,
            max_files=MAX_EXPLICIT_TARGET_FILES,
        )
        effective = [
            p
            for p in _filter_targets_by_language(validated, requested_language)
            if not is_path_excluded_or_skipped(p, resolved_root, exclusions)
        ]
        return effective, {
            "source": "explicit_files",
            "truncated": False,
            "totalCandidateFiles": len(effective),
            "analyzedFileCount": len(effective),
            "omittedFileCount": 0,
        }

    raw_candidates = (
        list(git_info.changed_paths) if git_info is not None else list(all_source_files)
    )
    candidates = [
        p
        for p in _filter_targets_by_language(raw_candidates, requested_language)
        if not is_path_excluded_or_skipped(p, resolved_root, exclusions)
    ]
    source_kind = "git_changes" if git_info is not None else "project_scan"
    total_candidates = len(candidates)
    selected = candidates[:MAX_AUTO_TARGET_FILES]
    omitted = max(0, total_candidates - len(selected))
    return selected, {
        "source": source_kind,
        "truncated": omitted > 0,
        "totalCandidateFiles": total_candidates,
        "analyzedFileCount": len(selected),
        "omittedFileCount": omitted,
    }


def _resolve_active_languages(
    requested_language: str,
    *,
    target_py_files: Sequence[Path],
    target_java_files: Sequence[Path],
    all_py_files: Sequence[Path],
    all_java_files: Sequence[Path],
) -> list[str]:
    if requested_language == "python":
        return ["python"]
    if requested_language == "java":
        return ["java"]

    langs: list[str] = []
    if target_py_files:
        langs.append("python")
    if target_java_files:
        langs.append("java")
    if langs:
        return langs

    if all_py_files:
        langs.append("python")
    if all_java_files:
        langs.append("java")
    return langs or ["python"]


async def _collect_sonar_architecture_findings(
    sonar_backend: AnalysisBackend | None,
    target_files: Sequence[Path],
    resolved_root: Path,
    *,
    scope_truncated: bool = False,
    omitted_file_count: int = 0,
) -> dict[str, Any]:
    if sonar_backend is None or not target_files:
        return {"status": "skipped", "findingCount": 0, "findings": []}

    exts = sonar_backend.supported_extensions()
    names = sonar_backend.supported_filenames()
    sonar_targets = [
        p
        for p in target_files
        if p.suffix.lower() in exts
        or p.name in names
        or (p.name.startswith(".env") and ".env" in names)
    ]
    if not sonar_targets:
        return {"status": "skipped", "findingCount": 0, "findings": []}

    try:
        report = await sonar_backend.analyze_files(
            sonar_targets,
            resolved_root,
            scope_truncated=scope_truncated,
            omitted_file_count=omitted_file_count,
        )
    except CodeQualityMcpError as exc:
        return {
            "status": f"unavailable ({exc.code})",
            "findingCount": 0,
            "findings": [],
        }

    deduped = deduplicate_findings(report.findings, project_root=resolved_root)
    arch_findings = [
        item.to_dict(include_raw=False)
        for item in deduped
        if item.source not in {"docstring", "javadoc"}
        and not item.rule_id.startswith(("docstring:", "javadoc:"))
        and item.category in ARCHITECTURE_RELEVANT_CATEGORIES
    ]
    payload: dict[str, Any] = {
        "status": report.status,
        "analyzedFileCount": report.analyzed_file_count,
        "skippedFileCount": report.skipped_file_count,
        "findingCount": len(arch_findings),
        "findings": arch_findings[:50],
    }
    if report.metadata:
        if "missingCapabilities" in report.metadata:
            payload["missingCapabilities"] = report.metadata["missingCapabilities"]
        if "javaContext" in report.metadata:
            payload["javaContext"] = report.metadata["javaContext"]
    return payload


def _build_mode_guidance(
    *,
    clean_mode: str,
    active_languages: list[str],
    include_spec: bool,
) -> dict[str, Any]:
    spec_docs: list[StandardDocumentInfo] = []
    if "python" in active_languages:
        spec_docs.append(load_bundled_standard("arch_review"))
    if "java" in active_languages:
        spec_docs.append(load_bundled_standard("java_arch_review"))
    if not spec_docs:
        spec_docs.append(load_bundled_standard("arch_review"))

    guidance: dict[str, Any] = {
        "mode": clean_mode,
        "readOnlyConstraint": "默认严格只读审查，未经明确要求修复前禁止修改业务与测试代码。",
        "outputRequirement": _MODE_SUMMARY_MAP[clean_mode],
        "standardMetadata": spec_docs[0].to_metadata_dict(),
    }
    if len(spec_docs) > 1:
        guidance["standardsMetadata"] = [doc.to_metadata_dict() for doc in spec_docs]
    if include_spec:
        guidance["specificationMarkdown"] = "\n\n---\n\n".join(doc.content for doc in spec_docs)
    return guidance


def _filter_targets_by_language(
    target_files: list[Path],
    requested_language: str,
) -> list[Path]:
    if requested_language == "python":
        return [p for p in target_files if p.suffix.lower() in {".py", ".pyi"}]
    if requested_language == "java":
        return [p for p in target_files if p.suffix.lower() == _JAVA_EXT]
    return target_files


def _merge_language_arch_payloads(
    py_summary: Any,
    java_summary: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if py_summary is not None and java_summary is None:
        return py_summary.to_arch_map_dict(), py_summary.risk_cues
    if java_summary is not None and py_summary is None:
        return java_summary.to_arch_map_dict(), java_summary.risk_cues

    architecture_map: dict[str, Any] = {}
    risk_cues: dict[str, Any] = {}
    if py_summary is not None:
        architecture_map["python"] = py_summary.to_arch_map_dict()
        risk_cues["python"] = py_summary.risk_cues
    if java_summary is not None:
        architecture_map["java"] = java_summary.to_arch_map_dict()
        risk_cues["java"] = java_summary.risk_cues
    return architecture_map, risk_cues


def _select_candidate_source_pool(
    clean_lang: str,
    all_py_files: list[Path],
    all_java_files: list[Path],
) -> list[Path]:
    if clean_lang == "python":
        return sorted(all_py_files)
    if clean_lang == "java":
        return sorted(all_java_files)
    return sorted([*all_py_files, *all_java_files])


def _build_git_payload(git_info: GitScopeInfo | None) -> dict[str, Any]:
    if git_info is None:
        return {"isGitRepository": False}
    return {
        "isGitRepository": True,
        "branch": git_info.branch,
        "headCommit": git_info.head_commit,
        "stagedFiles": list(git_info.staged_files),
        "unstagedFiles": list(git_info.unstaged_files),
        "untrackedFiles": list(git_info.untracked_files),
        "baseDiffFiles": list(git_info.base_diff_files),
    }


async def prepare_architecture_review(
    project_root: Path,
    *,
    mode: str = "review",
    language: str = "auto",
    file_paths: Sequence[str | Path] | None = None,
    base_ref: str | None = None,
    include_spec: bool = False,
    global_exclusions: Sequence[str] = (),
    sonar_backend: AnalysisBackend | None = None,
) -> dict[str, Any]:
    """构建 Python / Java 多语言架构代码评审所需的确定性预检证据包

    显式仅调用 Sonar 后端并过滤保留架构相关类别，100% 剔除 docstring:*、javadoc:* 与纯格式规则，
    并通过 scopeCoverage 如实汇报候选文件与实际分析范围覆盖情况，彻底消除静默截断。

    Args:
        project_root: 已通过安全校验的项目根目录。
        mode: 审查模式，支持 review、gate、scout、rereview、audit。
        language: 目标语言过滤，支持 auto、python、java、all。
        file_paths: 可选的显式目标文件列表；超过 200 时直接报 TOO_MANY_FILES。
        base_ref: 可选的 Git 对比基准引用。
        include_spec: 为 True 时在返回结果中附带对应语言架构规范 Markdown 正文。
        global_exclusions: 可选的全局排除 glob 规则，与项目排除规则合并生效。
        sonar_backend: 可选的 Sonar 分析后端实例。

    Returns:
        结构化的确定性架构预检证据字典。

    Raises:
        CodeQualityMcpError: 当 mode/language 非法或显式目标文件不合法时抛出。
    """
    resolved_root = resolve_clean_path(project_root)
    clean_mode = mode.strip().lower()
    if clean_mode not in VALID_REVIEW_MODES:
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST,
            f"不支持的架构审查模式 '{mode}'（可选值: {', '.join(sorted(VALID_REVIEW_MODES))}）",
        )
    clean_lang = language.strip().lower() or "auto"
    if clean_lang not in VALID_LANGUAGES:
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST,
            f"不支持的审查语言参数 '{language}'（可选值: {', '.join(sorted(VALID_LANGUAGES))}）",
        )

    proj_cfg = load_project_config(resolved_root)
    combined_exclusions = tuple(dict.fromkeys((*global_exclusions, *proj_cfg.file_exclusions)))
    git_info: GitScopeInfo | None = None
    if await is_git_repository(resolved_root):
        git_info = await collect_git_changes(
            resolved_root,
            base_ref=base_ref,
            include_untracked=True,
            allowed_extensions={".py", ".pyi", _JAVA_EXT},
            exclusions=combined_exclusions,
        )

    all_py_files = await collect_project_files(
        resolved_root,
        allowed_extensions={".py"},
        exclusions=combined_exclusions,
    )
    all_java_files = await collect_project_files(
        resolved_root,
        allowed_extensions={_JAVA_EXT},
        exclusions=combined_exclusions,
    )
    all_source_files = _select_candidate_source_pool(clean_lang, all_py_files, all_java_files)

    target_files, scope_coverage = _select_review_target_files(
        resolved_root=resolved_root,
        file_paths=file_paths,
        git_info=git_info,
        all_source_files=all_source_files,
        requested_language=clean_lang,
        exclusions=combined_exclusions,
        sonar_backend=sonar_backend,
    )

    target_py_files = [p for p in target_files if p.suffix.lower() == ".py"]
    target_java_files = [p for p in target_files if p.suffix.lower() == _JAVA_EXT]
    active_languages = _resolve_active_languages(
        clean_lang,
        target_py_files=target_py_files,
        target_java_files=target_java_files,
        all_py_files=all_py_files,
        all_java_files=all_java_files,
    )

    py_summary = (
        await asyncio.to_thread(
            analyze_python_architecture_sync, all_py_files, target_py_files, resolved_root
        )
        if "python" in active_languages
        else None
    )
    java_summary = (
        await asyncio.to_thread(
            analyze_java_architecture_sync, all_java_files, target_java_files, resolved_root
        )
        if "java" in active_languages
        else None
    )
    architecture_map, risk_cues = _merge_language_arch_payloads(py_summary, java_summary)

    sonar_check = await _collect_sonar_architecture_findings(
        sonar_backend,
        target_files,
        resolved_root,
        scope_truncated=bool(scope_coverage["truncated"]),
        omitted_file_count=int(scope_coverage["omittedFileCount"]),
    )
    guidance = _build_mode_guidance(
        clean_mode=clean_mode, active_languages=active_languages, include_spec=include_spec
    )

    return {
        "projectRoot": str(resolved_root),
        "detectedLanguages": active_languages,
        "scopeCoverage": scope_coverage,
        "targetFiles": [p.relative_to(resolved_root).as_posix() for p in target_files],
        "gitScope": _build_git_payload(git_info),
        "architectureMap": architecture_map,
        "riskCues": risk_cues,
        "sonarArchitectureCheck": sonar_check,
        "modeGuidance": guidance,
    }
