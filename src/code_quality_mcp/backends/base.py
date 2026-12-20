"""静态分析后端统一抽象基类定义

所有分析引擎（Sonar SLOOP、Python Docstring 规范引擎及后续可扩展后端）均实现本协议，
由 QualityOrchestrator 统一调度、过滤与去重。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path

from code_quality_mcp.quality.models import BackendExecutionReport, RuleExplanation


class AnalysisBackend(ABC):
    """静态分析后端抽象基类"""

    @property
    @abstractmethod
    def name(self) -> str:
        """后端唯一短标识名（如 sonar、docstring）"""

    @abstractmethod
    def supported_extensions(self) -> set[str]:
        """当前配置下支持分析的小写文件扩展名集合（如 {".py"}）"""

    def supported_filenames(self) -> set[str]:
        """当前配置下支持分析的特殊完整文件名集合（如 {"Dockerfile", ".env"}）"""
        return set()

    @abstractmethod
    async def analyze_files(
        self,
        file_paths: Sequence[Path],
        project_root: Path,
        *,
        include_raw: bool = False,
        scope_truncated: bool = False,
        omitted_file_count: int = 0,
    ) -> BackendExecutionReport:
        """分析指定文件集合并返回原始检出结果与后端执行状态

        Args:
            file_paths: 已校验位于 project_root 内的绝对文件路径序列。
            project_root: 规范化后的所属项目根目录。
            include_raw: 是否在返回项中保留底层引擎的完整原始字典。
            scope_truncated: 上游候选文件集合是否发生截断。
            omitted_file_count: 因截断被遗漏的目标文件数量。

        Returns:
            包含检出列表、耗时及批次错误摘要的后端执行报告。
        """

    async def explain_rule(self, rule_key: str) -> RuleExplanation | None:
        """查询该后端所辖规则的离线说明与正反示例；不属于本后端时返回 None"""
        await asyncio.sleep(0)
        return None

    async def clear_cache(
        self,
        project_root: Path | None = None,
        *,
        restart_engine: bool = False,
    ) -> dict[str, object]:
        """清理项目级分析缓存或重启底层引擎实例"""
        await asyncio.sleep(0)
        return {"backend": self.name, "cleared": True}

    async def close(self) -> None:
        """释放后端持有的子进程或连接资源"""
        await asyncio.sleep(0)
