"""纯异步二进制流 LSP4J Content-Length JSON-RPC 2.0 双向传输层

严格基于原始字节流切分消息头与 UTF-8 载荷，防止跨平台换行符转换引发字节长度错位；
所有服务端反向请求均由独立 asyncio.Task 并发处理，遇到未知反向方法标准回复 -32601。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from code_quality_mcp.errors import CodeQualityMcpError, ErrorCode

_NOTIFICATION_ERR_LOG = "处理 SLOOP 通知 '%s' 忽略异常: %s"

logger = logging.getLogger(__name__)

RequestHandler = Callable[[Any], Awaitable[Any] | Any]
NotificationHandler = Callable[[Any], Awaitable[None] | None]

JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INTERNAL_ERROR = -32603


def encode_lsp_frame(payload: dict[str, Any]) -> bytes:
    """将 JSON-RPC 字典编码为带 Content-Length 字节头的二进制帧"""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


def _parse_content_length_header(line: bytes) -> int | None:
    header_str = line.decode("ascii", errors="replace").strip()
    if ":" not in header_str:
        return None
    name, _, val = header_str.partition(":")
    if name.strip().lower() != "content-length":
        return None
    try:
        return int(val.strip())
    except ValueError as exc:
        raise CodeQualityMcpError(
            ErrorCode.SLOOP_BAD_RESPONSE,
            f"非法的 Content-Length 帧头值: {val}",
        ) from exc


async def _read_content_length(reader: asyncio.StreamReader) -> int | None:
    content_length: int | None = None
    while True:
        line = await reader.readline()
        if not line:
            if content_length is None:
                return None
            raise CodeQualityMcpError(
                ErrorCode.SLOOP_CRASHED,
                "SLOOP 输出流在读取帧头期间意外断开",
            )
        if line in {b"\r\n", b"\n"}:
            if content_length is not None:
                return content_length
            continue
        parsed = _parse_content_length_header(line)
        if parsed is not None:
            content_length = parsed


async def read_lsp_frame(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    """从异步二进制流精确读取单帧 JSON-RPC 消息；遇到干净 EOF 返回 None

    Args:
        reader: 绑定至子进程 stdout 的二进制 StreamReader。

    Returns:
        解析后的 JSON 对象字典；流在帧边界正常结束时返回 None。

    Raises:
        CodeQualityMcpError: 当帧头缺失 Content-Length、连接中途断开或 JSON 非法时抛出。
    """
    content_length = await _read_content_length(reader)
    if content_length is None:
        return None

    try:
        body_bytes = await reader.readexactly(content_length)
    except asyncio.IncompleteReadError as exc:
        raise CodeQualityMcpError(
            ErrorCode.SLOOP_CRASHED,
            "SLOOP 输出流在读取消息载荷期间提前关闭",
        ) from exc

    try:
        decoded = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CodeQualityMcpError(
            ErrorCode.SLOOP_BAD_RESPONSE,
            f"无法解析 SLOOP JSON-RPC 载荷: {exc}",
        ) from exc

    if not isinstance(decoded, dict):
        raise CodeQualityMcpError(
            ErrorCode.SLOOP_BAD_RESPONSE,
            "SLOOP JSON-RPC 顶层载荷不是对象",
        )
    return decoded


class JsonRpcConnection:
    """支持全双工请求、通知与服务端反向回调的异步 JSON-RPC 2.0 会话"""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | Any,
    ) -> None:
        """初始化异步 JSON-RPC 连接

        Args:
            reader: 输入二进制字节流。
            writer: 输出二进制字节流（支持 write 与 drain）。
        """
        self._reader = reader
        self._writer = writer
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[int | str, asyncio.Future[Any]] = {}
        self._request_handlers: dict[str, RequestHandler] = {}
        self._notification_handlers: dict[str, NotificationHandler] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._callback_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def is_closed(self) -> bool:
        """连接是否已关闭或已中断"""
        return self._closed

    def on_request(self, method: str, handler: RequestHandler) -> None:
        """注册服务端反向 RPC 请求处理器"""
        self._request_handlers[method] = handler

    def on_notification(self, method: str, handler: NotificationHandler) -> None:
        """注册服务端单向通知处理器"""
        self._notification_handlers[method] = handler

    def start(self) -> None:
        """启动后台帧读取循环"""
        if self._reader_task is None:
            self._reader_task = asyncio.create_task(self._read_loop())

    async def _send_raw(
        self,
        payload: dict[str, Any],
        *,
        on_written: Callable[[], None] | None = None,
    ) -> None:
        if self._closed:
            raise CodeQualityMcpError(
                ErrorCode.SLOOP_CRASHED,
                "SLOOP JSON-RPC 连接已关闭",
            )
        frame = encode_lsp_frame(payload)
        async with self._write_lock:
            try:
                self._writer.write(frame)
                if on_written is not None:
                    on_written()
                await self._writer.drain()
            except OSError as exc:
                self._closed = True
                raise CodeQualityMcpError(
                    ErrorCode.SLOOP_CRASHED,
                    f"写入 SLOOP stdin 管道失败: {exc}",
                ) from exc

    async def send_request(
        self,
        method: str,
        params: Any = None,
        *,
        timeout_ms: int = 60000,
        on_sent_future: Callable[[asyncio.Future[Any]], None] | None = None,
    ) -> Any:
        """发送客户端请求并等待对应 id 的同步响应

        使用 asyncio.shield 保护底层响应 Future：一旦请求帧进入不可撤回的写入阶段，
        立即通过 on_sent_future 建立跟踪关系；即使调用方在 drain 或等待响应期间超时/被取消，
        底层 Future 仍保留在 pending 表中直至真实响应抵达或连接关闭，供上层做远端隔离。

        Args:
            method: RPC 方法名。
            params: 请求参数字典或对象。
            timeout_ms: 超时毫秒数。
            on_sent_future: 可选回调，在请求帧写入管道后立即接收底层跟踪 Future。

        Returns:
            服务端返回的 result 字段内容。

        Raises:
            CodeQualityMcpError: 当请求超时、服务端返回 error 或连接断开时抛出。
        """
        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        fut.add_done_callback(lambda _f: self._pending.pop(req_id, None))

        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        written = False

        def _mark_written() -> None:
            nonlocal written
            written = True
            if on_sent_future is not None:
                on_sent_future(fut)

        try:
            await self._send_raw(payload, on_written=_mark_written)
        except asyncio.CancelledError:
            if written:
                fut.add_done_callback(_consume_orphaned_future_exception)
            else:
                self._pending.pop(req_id, None)
            raise
        except Exception:
            if written:
                fut.add_done_callback(_consume_orphaned_future_exception)
            else:
                self._pending.pop(req_id, None)
            raise

        try:
            return await asyncio.wait_for(
                asyncio.shield(fut),
                timeout=max(0.1, timeout_ms / 1000.0),
            )
        except TimeoutError as exc:
            # 防止被孤立的 Future 在后续完成时因异常未被读取而输出警告
            fut.add_done_callback(_consume_orphaned_future_exception)
            raise CodeQualityMcpError(
                ErrorCode.SLOOP_RPC_TIMEOUT,
                f"SLOOP RPC 请求超时 ({timeout_ms}ms): {method}",
                details={"method": method, "timeoutMs": timeout_ms},
            ) from exc
        except asyncio.CancelledError:
            fut.add_done_callback(_consume_orphaned_future_exception)
            raise

    async def send_notification(self, method: str, params: Any = None) -> None:
        """发送无需等待回包的单向 JSON-RPC 通知"""
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._send_raw(payload)

    async def _read_loop(self) -> None:
        crash_error: CodeQualityMcpError | None = None
        try:
            while not self._closed:
                msg = await read_lsp_frame(self._reader)
                if msg is None:
                    break
                self._dispatch_incoming(msg)
        except CodeQualityMcpError as exc:
            crash_error = exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            crash_error = CodeQualityMcpError(
                ErrorCode.SLOOP_CRASHED,
                f"SLOOP 读取循环异常终止: {exc}",
            )
        finally:
            self._closed = True
            err = crash_error or CodeQualityMcpError(
                ErrorCode.SLOOP_CRASHED,
                "SLOOP 子进程输出流已关闭",
            )
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    def _spawn_callback_task(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._callback_tasks.add(task)
        task.add_done_callback(self._callback_tasks.discard)

    def _dispatch_notification(self, method_name: str, params: Any) -> None:
        handler = self._notification_handlers.get(method_name)
        if handler is None:
            return
        # 同步通知处理器直接在读循环内按管道 FIFO 保序执行，避免 log 通知滞后于 response
        if not inspect.iscoroutinefunction(handler):
            try:
                maybe_coro = handler(params)
                if inspect.isawaitable(maybe_coro):
                    self._spawn_callback_task(self._await_notification(method_name, maybe_coro))
            except Exception as exc:
                logger.debug(_NOTIFICATION_ERR_LOG, method_name, exc)
            return
        self._spawn_callback_task(self._handle_server_notification(method_name, params))

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = isinstance(msg.get("method"), str)

        if has_id and not has_method:
            self._handle_response(msg)
            return
        if has_id and has_method:
            self._spawn_callback_task(
                self._handle_server_request(msg["id"], str(msg["method"]), msg.get("params"))
            )
            return
        if has_method:
            self._dispatch_notification(str(msg["method"]), msg.get("params"))

    def _handle_response(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        fut = self._pending.get(req_id)
        if fut is None or fut.done():
            return
        if "error" in msg and msg["error"] is not None:
            err_obj = msg["error"]
            err_msg = (
                err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
            )
            fut.set_exception(
                CodeQualityMcpError(
                    ErrorCode.SLOOP_RPC_ERROR,
                    f"SLOOP 返回 RPC 错误: {err_msg}",
                    details={"rpcError": err_obj},
                )
            )
        else:
            fut.set_result(msg.get("result"))

    async def _handle_server_request(self, req_id: Any, method: str, params: Any) -> None:
        handler = self._request_handlers.get(method)
        if handler is None:
            logger.debug("收到未注册的 SLOOP 反向请求 '%s'，返回 -32601", method)
            if not self._closed:
                await self._safe_reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": JSONRPC_METHOD_NOT_FOUND,
                            "message": f"Method not found: {method}",
                        },
                    }
                )
            return

        try:
            outcome = handler(params)
            result = await outcome if inspect.isawaitable(outcome) else outcome
            await self._safe_reply({"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception as exc:
            # 反向回调异常必须转化为标准 RPC 错误回包，防止 SLOOP 侧挂起死等
            logger.warning("处理 SLOOP 反向请求 '%s' 失败: %s", method, exc)
            await self._safe_reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": JSONRPC_INTERNAL_ERROR,
                        "message": str(exc),
                    },
                }
            )

    async def _await_notification(self, method: str, awaitable: Any) -> None:
        try:
            await awaitable
        except Exception as exc:
            logger.debug(_NOTIFICATION_ERR_LOG, method, exc)

    async def _handle_server_notification(self, method: str, params: Any) -> None:
        handler = self._notification_handlers.get(method)
        if handler is None:
            return
        try:
            maybe_coro = handler(params)
            if inspect.isawaitable(maybe_coro):
                await maybe_coro
        except Exception as exc:
            logger.debug(_NOTIFICATION_ERR_LOG, method, exc)

    async def _safe_reply(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        with contextlib.suppress(CodeQualityMcpError):
            await self._send_raw(payload)

    async def close(self) -> None:
        """取消后台读取与未完成回调任务并关闭底层写入流"""
        self._closed = True
        while self._callback_tasks:
            self._callback_tasks.pop().cancel()
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
        with contextlib.suppress(Exception):
            self._writer.close()
            if hasattr(self._writer, "wait_closed"):
                await self._writer.wait_closed()


def _consume_orphaned_future_exception(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        with contextlib.suppress(Exception):
            fut.exception()
