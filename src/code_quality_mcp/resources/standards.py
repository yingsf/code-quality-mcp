"""内置权威工程规范读取与版本哈希摘要模块

随包维护 Python 与 Java 双语架构评审及中文注释/Javadoc 四册唯一权威正文，
确保跨平台离线自包含运行，不依赖任何外部目录。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode

_RESOURCES_DIR = Path(__file__).resolve().parent
STANDARDS_DIR = _RESOURCES_DIR / "standards"
SKILL_BUNDLE_DIR = _RESOURCES_DIR / "skill_bundle"

ARCH_REVIEW_FILENAME = "python-arch-review.md"
DOCSTRING_SPEC_FILENAME = "python-docstring-spec.md"
JAVA_ARCH_REVIEW_FILENAME = "java-arch-review.md"
JAVA_JAVADOC_SPEC_FILENAME = "java-javadoc-spec.md"

_STANDARD_FILENAMES: dict[str, str] = {
    "arch_review": ARCH_REVIEW_FILENAME,
    "docstring_spec": DOCSTRING_SPEC_FILENAME,
    "java_arch_review": JAVA_ARCH_REVIEW_FILENAME,
    "java_javadoc_spec": JAVA_JAVADOC_SPEC_FILENAME,
}


@dataclass(frozen=True, slots=True)
class StandardDocumentInfo:
    """内置权威规范文档元数据与内容载体"""

    key: str
    filename: str
    sha256: str
    line_count: int
    content: str

    def to_metadata_dict(self) -> dict[str, object]:
        """返回不含全文的轻量元数据字典"""
        return {
            "key": self.key,
            "filename": self.filename,
            "sha256": self.sha256[:16],
            "lineCount": self.line_count,
        }


def load_bundled_standard(key: str) -> StandardDocumentInfo:
    """加载随包内置的权威规范全文与版本摘要

    Args:
        key: 规范键名，支持 arch_review、docstring_spec、java_arch_review 或 java_javadoc_spec。

    Returns:
        包含规范全文、行数与 SHA-256 的结构化信息对象。

    Raises:
        CodeQualityMcpError: 当键名未知或内置资源文件缺失时抛出。
    """
    filename = _STANDARD_FILENAMES.get(key)
    if filename is None:
        raise CodeQualityMcpError(
            ErrorCode.BAD_REQUEST,
            f"未知的规范标识: {key}",
        )
    target = STANDARDS_DIR / filename
    if not target.is_file():
        raise CodeQualityMcpError(
            ErrorCode.INTERNAL_ERROR,
            f"内置规范资源文件缺失: {target}",
        )
    content = target.read_text(encoding="utf-8")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return StandardDocumentInfo(
        key=key,
        filename=filename,
        sha256=digest,
        line_count=len(content.splitlines()),
        content=content,
    )


def get_all_standards_status() -> dict[str, dict[str, object]]:
    """获取全部四册内置权威规范的版本状态摘要"""
    return {key: load_bundled_standard(key).to_metadata_dict() for key in _STANDARD_FILENAMES}
