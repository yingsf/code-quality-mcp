"""纯异步二进制帧拆包粘包、未知反向请求 -32601、全项目快照同步、LRU 淘汰与崩溃自愈单测"""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
from typing import Any

from code_quality_mcp.backends.sonar_sloop.process import SloopProcessManager
from code_quality_mcp.backends.sonar_sloop.rpc import (
    JSONRPC_METHOD_NOT_FOUND,
    JsonRpcConnection,
    encode_lsp_frame,
    read_lsp_frame,
)
from code_quality_mcp.config import AnalysisSettings, AppConfig, resolve_app_paths
from code_quality_mcp.core.path_utils import to_file_uri
from code_quality_mcp.runtime.assets import PluginJarMetadata, ResolvedRuntimeAssets


class _MemoryWriter:
    """写入对端 StreamReader 的内存异步管道写入桩"""

    def __init__(self, target_reader: asyncio.StreamReader) -> None:
        self._target = target_reader
        self.closed = False

    def write(self, data: bytes) -> None:
        if not self.closed:
            self._target.feed_data(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._target.feed_eof()

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


class _DummyProc:
    pid = 99999
    returncode: int | None = None

    async def wait(self) -> int:
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9


async def test_binary_frame_fragmented_and_coalesced_utf8() -> None:
    reader = asyncio.StreamReader()
    msg1 = {"jsonrpc": "2.0", "id": 1, "result": {" greeting ": "你好，世界 🚀"}}
    msg2 = {"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}
    combined = encode_lsp_frame(msg1) + encode_lsp_frame(msg2)

    # 模拟极端逐字节分片 + 粘包输入
    for i in range(0, len(combined), 3):
        reader.feed_data(combined[i : i + 3])
    reader.feed_eof()

    parsed1 = await read_lsp_frame(reader)
    parsed2 = await read_lsp_frame(reader)
    parsed_eof = await read_lsp_frame(reader)

    assert parsed1 == msg1
    assert parsed2 == msg2
    assert parsed_eof is None


async def test_unknown_reverse_request_returns_method_not_found() -> None:
    c2s_reader = asyncio.StreamReader()
    s2c_reader = asyncio.StreamReader()
    client_conn = JsonRpcConnection(s2c_reader, _MemoryWriter(c2s_reader))
    server_conn = JsonRpcConnection(c2s_reader, _MemoryWriter(s2c_reader))

    client_conn.start()
    server_conn.start()
    try:
        # 模拟未来新版 SLOOP 发送未知的带 id 反向请求
        try:
            await server_conn.send_request(
                "future/unknownReverseCallback", {"foo": 1}, timeout_ms=2000
            )
            raise AssertionError("应当返回 RPC MethodNotFound 错误")
        except Exception as exc:
            assert str(JSONRPC_METHOD_NOT_FOUND) in str(exc) or "Method not found" in str(exc)
    finally:
        await client_conn.close()
        await server_conn.close()


def _make_fake_assets(tmp_path: Path, generation: str = "gen-1") -> ResolvedRuntimeAssets:
    rt_dir = tmp_path / "rt"
    lib_dir = rt_dir / "sloop" / "lib"
    lib_dir.mkdir(parents=True, exist_ok=True)
    plug_jar = rt_dir / "plugins" / "sonar-python-plugin-5.33.jar"
    plug_jar.parent.mkdir(parents=True, exist_ok=True)
    plug_jar.write_bytes(b"jar")
    return ResolvedRuntimeAssets(
        runtime_dir=rt_dir,
        java_bin=Path("/usr/bin/java"),
        java_major=21,
        java_version_raw="21.0.2",
        sloop_lib_dir=lib_dir,
        sloop_version="12.4.0",
        plugins=(
            PluginJarMetadata(
                plugin_key="python",
                version="5.33.0",
                name="Python",
                jar_path=plug_jar,
                sha256="abc",
            ),
        ),
        manifest_generation=generation,
        manifest_mtime_ns=1,
    )


async def test_process_manager_cross_file_snapshot_lru_and_self_heal(tmp_path: Path) -> None:
    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths, analysis=AnalysisSettings(batch_size=50, max_scopes=2))
    assets = _make_fake_assets(tmp_path)

    fs_updates: list[dict[str, Any]] = []
    removed_scopes: list[str] = []
    server_conns: list[JsonRpcConnection] = []
    spawn_count = 0
    crash_first_analyze = True

    bg_tasks: set[asyncio.Task[None]] = set()

    def factory(_assets: ResolvedRuntimeAssets) -> tuple[JsonRpcConnection, _DummyProc]:
        nonlocal spawn_count
        spawn_count += 1
        c2s = asyncio.StreamReader()
        s2c = asyncio.StreamReader()
        client_rpc = JsonRpcConnection(s2c, _MemoryWriter(c2s))
        server_rpc = JsonRpcConnection(c2s, _MemoryWriter(s2c))
        proc = _DummyProc()

        async def on_init(_params: Any) -> dict[str, Any]:
            return {"capabilities": {}}

        def on_add_scopes(params: Any) -> None:
            scope_id = params["addedScopes"][0]["id"]

            async def _trigger_callbacks() -> None:
                await server_rpc.send_request("getBaseDir", {"configurationScopeId": scope_id})
                await server_rpc.send_request("listFiles", {"configScopeId": scope_id})

            t = asyncio.create_task(_trigger_callbacks())
            bg_tasks.add(t)
            t.add_done_callback(bg_tasks.discard)

        def on_fs_update(params: Any) -> None:
            fs_updates.append(params)

        def on_remove_scope(params: Any) -> None:
            removed_scopes.append(params["id"])

        async def on_analyze(params: Any) -> dict[str, Any]:
            nonlocal crash_first_analyze
            if crash_first_analyze:
                crash_first_analyze = False
                proc.returncode = 1
                await server_rpc.close()
                raise RuntimeError("simulated crash")
            uris = params["filesToAnalyze"]
            return {
                "failedAnalysisFiles": [],
                "rawIssues": [
                    {
                        "ruleKey": "python:S1481",
                        "severity": "MINOR",
                        "primaryMessage": "Unused var",
                        "fileUri": uris[0],
                        "textRange": {
                            "startLine": 1,
                            "startLineOffset": 0,
                            "endLine": 1,
                            "endLineOffset": 4,
                        },
                    }
                ],
            }

        async def on_shutdown(_params: Any) -> dict[str, Any]:
            return {}

        server_rpc.on_request("initialize", on_init)
        server_rpc.on_request("analysis/analyzeFilesAndTrack", on_analyze)
        server_rpc.on_request("shutdown", on_shutdown)
        server_rpc.on_notification("configuration/didAddConfigurationScopes", on_add_scopes)
        server_rpc.on_notification("file/didUpdateFileSystem", on_fs_update)
        server_rpc.on_notification("configuration/didRemoveConfigurationScope", on_remove_scope)
        server_rpc.start()
        server_conns.append(server_rpc)
        return client_rpc, proc

    mgr = SloopProcessManager(cfg, assets_override=assets, transport_factory=factory)
    try:
        proj1 = tmp_path / "proj1"
        proj1.mkdir()
        file_a = proj1 / "a.py"
        file_b = proj1 / "b.py"
        file_a.write_text("from b import helper\n", encoding="utf-8")
        file_b.write_text("def helper(x):\n    return x\n", encoding="utf-8")

        # 第一次调用：触发模拟崩溃 -> 自动重建进程自愈重试成功
        findings, failed, errs = await mgr.analyze_files([file_a], proj1)
        assert spawn_count == 2
        assert len(findings) == 1
        assert failed == []
        assert errs == []

        # 模拟智能体修改被依赖的 b.py 并新建 c.py，但只请求分析 a.py
        file_b.write_text("def helper(x, strict=True):\n    return x\n", encoding="utf-8")
        os.utime(
            file_b,
            ns=(file_b.stat().st_mtime_ns + 10_000_000, file_b.stat().st_mtime_ns + 10_000_000),
        )
        file_c = proj1 / "c.py"
        file_c.write_text("NEW_CONST = 1\n", encoding="utf-8")

        await mgr.analyze_files([file_a], proj1)
        assert len(fs_updates) >= 1
        last_upd = fs_updates[-1]
        changed_uris = {it["uri"] for it in last_upd["changedFiles"]}
        added_uris = {it["uri"] for it in last_upd["addedFiles"]}
        assert to_file_uri(file_b) in changed_uris
        assert to_file_uri(file_c) in added_uris

        # 验证 maxScopes=2 的 LRU 自动淘汰
        for idx in (2, 3):
            p_dir = tmp_path / f"proj{idx}"
            p_dir.mkdir()
            f = p_dir / "main.py"
            f.write_text("v = 1\n", encoding="utf-8")
            await mgr.analyze_files([f], p_dir)
        assert len(removed_scopes) == 1
    finally:
        await mgr.close()
        for sc in server_conns:
            await sc.close()


class _PausingDrainWriter:
    """在 write() 之后、drain() 返回之前挂起的可控异步写入桩"""

    def __init__(self) -> None:
        self.written = bytearray()
        self.drain_entered = asyncio.Event()
        self.release_drain = asyncio.Event()

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def drain(self) -> None:
        self.drain_entered.set()
        await self.release_drain.wait()

    def close(self) -> None:
        self.release_drain.set()

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


async def test_rpc_cancel_during_drain_still_registers_inflight_future() -> None:
    reader = asyncio.StreamReader()
    writer = _PausingDrainWriter()
    conn = JsonRpcConnection(reader, writer)
    conn.start()
    tracked: list[asyncio.Future[Any]] = []
    try:
        req_task = asyncio.create_task(
            conn.send_request(
                "analysis/analyzeFilesAndTrack",
                {"x": 1},
                timeout_ms=5000,
                on_sent_future=tracked.append,
            )
        )
        await writer.drain_entered.wait()
        assert len(writer.written) > 0
        # 即使在 drain() 返回前即被取消，也必须在写入阶段完成跟踪登记且保留 pending 项
        req_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await req_task
        assert len(tracked) == 1
        assert not tracked[0].done()
        assert len(conn._pending) == 1
    finally:
        await conn.close()


async def test_process_manager_consecutive_cancel_preserves_orphan_tracking(
    tmp_path: Path,
) -> None:
    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths, analysis=AnalysisSettings(batch_size=50, max_scopes=4))
    assets = _make_fake_assets(tmp_path)

    a_started = asyncio.Event()
    release_a = asyncio.Event()
    server_conns: list[JsonRpcConnection] = []
    call_idx = 0

    def factory(_assets: ResolvedRuntimeAssets) -> tuple[JsonRpcConnection, _DummyProc]:
        c2s = asyncio.StreamReader()
        s2c = asyncio.StreamReader()
        client_rpc = JsonRpcConnection(s2c, _MemoryWriter(c2s))
        server_rpc = JsonRpcConnection(c2s, _MemoryWriter(s2c))
        proc = _DummyProc()

        async def on_init(_params: Any) -> dict[str, Any]:
            return {"capabilities": {}}

        async def on_analyze(_params: Any) -> dict[str, Any]:
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                a_started.set()
                await release_a.wait()
                # A 结束前发出延迟告警：绝不能落到后续 C 批次
                await server_rpc.send_notification(
                    "log",
                    {"level": "WARN", "message": "Unresolved imports/types from A"},
                )
            return {"failedAnalysisFiles": [], "rawIssues": []}

        async def on_shutdown(_params: Any) -> dict[str, Any]:
            return {}

        server_rpc.on_request("initialize", on_init)
        server_rpc.on_request("analysis/analyzeFilesAndTrack", on_analyze)
        server_rpc.on_request("shutdown", on_shutdown)
        server_rpc.start()
        server_conns.append(server_rpc)
        return client_rpc, proc

    mgr = SloopProcessManager(cfg, assets_override=assets, transport_factory=factory)
    try:
        proj = tmp_path / "cancel_chain"
        proj.mkdir()
        f_a = proj / "A.py"
        f_b = proj / "B.py"
        f_c = proj / "C.py"
        f_a.write_text("a = 1\n", encoding="utf-8")
        f_b.write_text("b = 1\n", encoding="utf-8")
        f_c.write_text("c = 1\n", encoding="utf-8")

        # 1. A 发出后取消 -> 挂入 _orphaned_inflight_future
        task_a = asyncio.create_task(mgr.analyze_files_detailed([f_a], proj))
        await a_started.wait()
        task_a.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task_a
        assert mgr._orphaned_inflight_future is not None

        # 2. B 在排空 A 期间也被取消 -> 原有孤儿句柄必须保留而非清空
        task_b = asyncio.create_task(mgr.analyze_files_detailed([f_b], proj))
        await asyncio.sleep(0.05)
        task_b.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task_b
        assert mgr._orphaned_inflight_future is not None

        # 3. 释放 A 并立即运行干净的 C -> C 必须先排空 A，0 串批告警
        async def _release_soon() -> None:
            await asyncio.sleep(0.05)
            release_a.set()

        rel_task = asyncio.create_task(_release_soon())
        outcome_c = await mgr.analyze_files_detailed([f_c], proj)
        await rel_task
        assert outcome_c.log_summary.unresolved_types_warn_count == 0
        assert outcome_c.log_summary.log_window_complete is True
    finally:
        await mgr.close()
        for sc in server_conns:
            await sc.close()


async def test_process_manager_nested_java_test_patterns_sync_is_test_dto(
    tmp_path: Path,
) -> None:
    import subprocess

    paths = resolve_app_paths(
        runtime_dir_override=tmp_path / "rt",
        config_dir_override=tmp_path / "cfg",
        cache_dir_override=tmp_path / "cache",
    )
    cfg = AppConfig(paths=paths, analysis=AnalysisSettings(batch_size=50, max_scopes=2))
    rt_dir = tmp_path / "rt_java"
    lib_dir = rt_dir / "sloop" / "lib"
    lib_dir.mkdir(parents=True, exist_ok=True)
    java_jar = rt_dir / "plugins" / "sonar-java-plugin-9.0.jar"
    java_jar.parent.mkdir(parents=True, exist_ok=True)
    java_jar.write_bytes(b"jar")
    assets = ResolvedRuntimeAssets(
        runtime_dir=rt_dir,
        java_bin=Path("/usr/bin/java"),
        java_major=21,
        java_version_raw="21.0.2",
        sloop_lib_dir=lib_dir,
        sloop_version="12.4.0",
        plugins=(
            PluginJarMetadata(
                plugin_key="java",
                version="9.0.0",
                name="Java",
                jar_path=java_jar,
                sha256="def",
            ),
        ),
        manifest_generation="gen-java",
        manifest_mtime_ns=1,
    )

    captured_dtos: dict[str, dict[str, Any]] = {}
    server_conns: list[JsonRpcConnection] = []
    bg_tasks: set[asyncio.Task[None]] = set()

    def factory(_assets: ResolvedRuntimeAssets) -> tuple[JsonRpcConnection, _DummyProc]:
        c2s = asyncio.StreamReader()
        s2c = asyncio.StreamReader()
        client_rpc = JsonRpcConnection(s2c, _MemoryWriter(c2s))
        server_rpc = JsonRpcConnection(c2s, _MemoryWriter(s2c))
        proc = _DummyProc()

        async def on_init(_params: Any) -> dict[str, Any]:
            return {"capabilities": {}}

        def on_add_scopes(params: Any) -> None:
            scope_id = params["addedScopes"][0]["id"]

            async def _fetch_list() -> None:
                resp = await server_rpc.send_request("listFiles", {"configScopeId": scope_id})
                for item in resp.get("files", []):
                    captured_dtos[item["uri"]] = item

            t = asyncio.create_task(_fetch_list())
            bg_tasks.add(t)
            t.add_done_callback(bg_tasks.discard)

        def on_fs_update(params: Any) -> None:
            for item in params.get("addedFiles", []) + params.get("changedFiles", []):
                captured_dtos[item["uri"]] = item

        async def on_analyze(_params: Any) -> dict[str, Any]:
            return {"failedAnalysisFiles": [], "rawIssues": []}

        async def on_shutdown(_params: Any) -> dict[str, Any]:
            return {}

        server_rpc.on_request("initialize", on_init)
        server_rpc.on_request("analysis/analyzeFilesAndTrack", on_analyze)
        server_rpc.on_request("shutdown", on_shutdown)
        server_rpc.on_notification("configuration/didAddConfigurationScopes", on_add_scopes)
        server_rpc.on_notification("file/didUpdateFileSystem", on_fs_update)
        server_rpc.start()
        server_conns.append(server_rpc)
        return client_rpc, proc

    repo = tmp_path / "outer_repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    inner = repo / "svc"
    inner.mkdir()
    (inner / "pom.xml").write_text(
        '<project xmlns="http://maven.apache.org/POM/4.0.0">'
        "<groupId>com.acme</groupId><artifactId>svc</artifactId><version>1.0</version></project>",
        encoding="utf-8",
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

    mgr = SloopProcessManager(cfg, assets_override=assets, transport_factory=factory)
    try:
        outcome = await mgr.analyze_files_detailed([prod_java, integ_java], repo)
        assert outcome.java_context is not None
        assert outcome.java_context.is_test_target(prod_java) is False
        assert outcome.java_context.is_test_target(integ_java) is True
        assert captured_dtos[to_file_uri(prod_java)]["isTest"] is False
        assert captured_dtos[to_file_uri(integ_java)]["isTest"] is True
    finally:
        await mgr.close()
        for sc in server_conns:
            await sc.close()
