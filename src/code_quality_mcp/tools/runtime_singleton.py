"""进程级长驻分析容器单例与清理注册模块

确保在同一 MCP 会话生命周期内复用同一个 SloopProcessManager 与编排器实例，
实现首次懒启动与后续毫秒级热分析，并在服务退出时确定性释放子进程资源。
"""

from __future__ import annotations

from dataclasses import dataclass

from code_quality_mcp.backends.docstring_spec.backend import DocstringSpecBackend
from code_quality_mcp.backends.javadoc_spec.backend import JavadocSpecBackend
from code_quality_mcp.backends.sonar_sloop.backend import SonarSloopBackend
from code_quality_mcp.backends.sonar_sloop.process import SloopProcessManager
from code_quality_mcp.config import AppConfig, load_app_config
from code_quality_mcp.quality.orchestrator import QualityOrchestrator


@dataclass(slots=True)
class RuntimeContainer:
    """持有全局配置、三分析后端（Sonar/Docstring/Javadoc）与编排器的进程级容器"""

    config: AppConfig
    sloop_manager: SloopProcessManager
    sonar_backend: SonarSloopBackend
    docstring_backend: DocstringSpecBackend
    javadoc_backend: JavadocSpecBackend
    orchestrator: QualityOrchestrator

    def reload_config(self) -> AppConfig:
        """重新加载全局配置文件并同步刷新各分析后端规则与能力视图"""
        fresh = load_app_config(self.config.paths)
        self.config = fresh
        self.docstring_backend = DocstringSpecBackend(fresh.rules)
        self.javadoc_backend = JavadocSpecBackend(fresh.rules)
        self.sonar_backend = SonarSloopBackend(self.sloop_manager, fresh)
        self.orchestrator = QualityOrchestrator(
            [self.sonar_backend, self.docstring_backend, self.javadoc_backend]
        )
        return fresh

    async def close(self) -> None:
        """优雅释放全部后端资源"""
        await self.orchestrator.close()


_SINGLETON: RuntimeContainer | None = None


def get_runtime_container() -> RuntimeContainer:
    """获取或惰性构造进程级分析容器单例（构造期不启动 JVM）"""
    global _SINGLETON
    if _SINGLETON is None:
        cfg = load_app_config()
        mgr = SloopProcessManager(cfg)
        sonar_b = SonarSloopBackend(mgr, cfg)
        doc_b = DocstringSpecBackend(cfg.rules)
        jdoc_b = JavadocSpecBackend(cfg.rules)
        orch = QualityOrchestrator([sonar_b, doc_b, jdoc_b])
        _SINGLETON = RuntimeContainer(
            config=cfg,
            sloop_manager=mgr,
            sonar_backend=sonar_b,
            docstring_backend=doc_b,
            javadoc_backend=jdoc_b,
            orchestrator=orch,
        )
    return _SINGLETON


async def shutdown_runtime_container() -> None:
    """关闭并清空全局单例（供 FastMCP lifespan 退出与测试拆解调用）"""
    global _SINGLETON
    if _SINGLETON is not None:
        container = _SINGLETON
        _SINGLETON = None
        await container.close()
