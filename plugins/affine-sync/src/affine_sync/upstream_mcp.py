"""上游 AFFiNE 官方 MCP Streamable HTTP 客户端。

核心安全与协议保证：
- 强制 ``follow_redirects=False`` 与 ``trust_env=False``，阻止跨源重定向携凭据与宿主代理渗透；
- 每次发请求前核对精确 Origin，不匹配立即抛 ``CredentialScopeError``；
- 使用 ``anyio.Lock`` + 单调递增 ``_session_generation`` 实现惰性握手与会话 404 单飞恢复；
- 流式读体强制 ``max_response_bytes`` 上限（默认 20 MiB），支持 JSON 与 SSE 响应。
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio
import httpx

from affine_sync import __version__
from affine_sync.config import MAX_DOC_BYTES, AffineSyncConfig, origin_of
from affine_sync.errors import (
    CredentialScopeError,
    DocNotFoundError,
    DocTooLargeError,
    UpstreamAuthError,
    UpstreamProtocolError,
    UpstreamRedirectError,
    UpstreamUnavailableError,
)
from affine_sync.redaction import Redactor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

MCP_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_UPSTREAM_VERSIONS = frozenset({"2025-03-26", "2024-11-05"})
_SESSION_HEADER = "Mcp-Session-Id"
_VERSION_HEADER = "MCP-Protocol-Version"


@dataclass(frozen=True)
class UpstreamSessionInfo:
    """握手成功后的上游 MCP 会话信息。"""

    protocol_version: str
    capabilities: dict[str, Any]
    session_id: str | None


class UpstreamJsonRpcError(Exception):
    """上游在 JSON-RPC 2.0 报文里返回的 error 对象（交由上层按规则分类）。"""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        """保留错误码、脱敏后文本与可选 data。"""
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class _SessionExpiredError(Exception):
    """内部信号：携带 Mcp-Session-Id 时收到 HTTP 404，需单飞重握手。"""


class UpstreamMcpClient:
    """面向单一 AFFiNE Workspace MCP 端点的异步客户端。"""

    def __init__(
        self,
        config: AffineSyncConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        redactor: Redactor | None = None,
        max_response_bytes: int = MAX_DOC_BYTES,
    ) -> None:
        """注入配置、脱敏器与可选外部 AsyncClient（供测试注入 ASGITransport）。"""
        self._config = config
        self._redactor = redactor or Redactor((config.affine_token.get_secret_value(),))
        self._max_response_bytes = max_response_bytes
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(config.timeout_seconds),
        )
        self._id_counter = itertools.count(1)
        self._session_lock = anyio.Lock()
        self._session_generation = 0
        self._initialized = False
        self._session_id: str | None = None
        self._protocol_version: str = MCP_PROTOCOL_VERSION
        self._capabilities: dict[str, Any] = {}

    async def aclose(self) -> None:
        """关闭内部创建的 HTTP 客户端。"""
        if self._owns_client:
            await self._client.aclose()

    def _assert_same_origin(self, url: str) -> None:
        """核对目标地址与配置的精确 Origin 一致，否则拒绝发凭据。"""
        try:
            target = origin_of(url)
        except ValueError as exc:
            raise CredentialScopeError(f"上游请求地址非法：{exc}") from None
        if target != self._config.expected_origin:
            raise CredentialScopeError("上游请求目标与 AFFINE_BASE_URL 不同源，已拒绝附带凭据")

    def _build_headers(self, *, include_protocol_version: bool) -> dict[str, str]:
        """构造单次请求头（包含 Bearer 凭据与可选会话/协议头）。"""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self._config.affine_token.get_secret_value()}",
        }
        if self._session_id:
            headers[_SESSION_HEADER] = self._session_id
        if include_protocol_version:
            headers[_VERSION_HEADER] = self._protocol_version
        return headers

    async def _initialize_locked(self) -> UpstreamSessionInfo:
        """在持有 _session_lock 时执行 MCP initialize 握手与 initialized 通知。"""
        self._session_id = None
        self._initialized = False
        req_id = next(self._id_counter)
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "xuanpu-plugin-affine-sync", "version": __version__},
            },
        }
        result, resp_headers = await self._post_jsonrpc(
            payload,
            expected_id=req_id,
            include_protocol_version=False,
            allow_session_expiry=False,
        )
        if not isinstance(result, dict):
            raise UpstreamProtocolError("上游 initialize 响应不是合法对象")

        negotiated = str(result.get("protocolVersion") or MCP_PROTOCOL_VERSION)
        self._protocol_version = negotiated
        caps = result.get("capabilities")
        self._capabilities = dict(caps) if isinstance(caps, dict) else {}
        session_id = resp_headers.get(_SESSION_HEADER)
        self._session_id = session_id.strip() if session_id and session_id.strip() else None
        self._initialized = True
        self._session_generation += 1

        # 发送 notifications/initialized（规范要求；部分无状态服务端可能忽略或回 202/204）
        await self._send_notification("notifications/initialized", {})
        return UpstreamSessionInfo(
            protocol_version=self._protocol_version,
            capabilities=dict(self._capabilities),
            session_id=self._session_id,
        )

    async def ensure_initialized(self) -> UpstreamSessionInfo:
        """惰性单飞初始化，返回当前上游会话信息。"""
        if self._initialized:
            return UpstreamSessionInfo(
                protocol_version=self._protocol_version,
                capabilities=dict(self._capabilities),
                session_id=self._session_id,
            )
        async with self._session_lock:
            if not self._initialized:
                return await self._initialize_locked()
            return UpstreamSessionInfo(
                protocol_version=self._protocol_version,
                capabilities=dict(self._capabilities),
                session_id=self._session_id,
            )

    async def _send_notification(self, method: str, params: dict[str, Any]) -> None:
        """发送无 id 的 JSON-RPC 通知（忽略 202/204/200，不阻塞主链路）。"""
        url = self._config.mcp_endpoint
        self._assert_same_origin(url)
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        try:
            async with self._client.stream(
                "POST",
                url,
                headers=self._build_headers(include_protocol_version=True),
                json=body,
            ) as response:
                if 300 <= response.status_code < 400:
                    raise UpstreamRedirectError("上游通知请求返回重定向，已拒绝跟随")
                if response.status_code in (401, 403):
                    raise UpstreamAuthError("上游 AFFiNE 认证失败或无该工作空间权限")
                # 读空少量响应体以复用连接
                read_bytes = 0
                async for chunk in response.aiter_bytes():
                    read_bytes += len(chunk)
                    if read_bytes > 64 * 1024:
                        break
        except (UpstreamRedirectError, UpstreamAuthError, CredentialScopeError):
            raise
        except httpx.HTTPError as exc:
            safe = self._redactor.redact_text(str(exc))
            raise UpstreamUnavailableError(
                f"上游通知发送失败：{type(exc).__name__}: {safe}"
            ) from None

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """发送一条 JSON-RPC 2.0 请求，内置并发安全的 404 会话过期单飞重握手。"""
        await self.ensure_initialized()
        for attempt in range(2):
            gen = self._session_generation
            req_id = next(self._id_counter)
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            try:
                result, _ = await self._post_jsonrpc(
                    payload,
                    expected_id=req_id,
                    include_protocol_version=True,
                    allow_session_expiry=bool(self._session_id) and attempt == 0,
                )
                return result
            except _SessionExpiredError:
                async with self._session_lock:
                    if self._session_generation == gen:
                        await self._initialize_locked()
                continue
        raise UpstreamProtocolError("上游 MCP 会话重握手后仍失效")

    async def _post_jsonrpc(
        self,
        payload: dict[str, Any],
        *,
        expected_id: int,
        include_protocol_version: bool,
        allow_session_expiry: bool,
    ) -> tuple[Any, httpx.Headers]:
        """流式发出单次 POST 并按 JSON 或 SSE 解析匹配 expected_id 的响应。"""
        url = self._config.mcp_endpoint
        self._assert_same_origin(url)
        headers = self._build_headers(include_protocol_version=include_protocol_version)
        try:
            async with self._client.stream("POST", url, headers=headers, json=payload) as resp:
                status = resp.status_code
                if 300 <= status < 400:
                    raise UpstreamRedirectError("上游返回重定向，为保护凭据已拒绝跟随")
                if status in (401, 403):
                    raise UpstreamAuthError("上游 AFFiNE 认证失败或无该工作空间权限")
                if status == 404 and allow_session_expiry:
                    raise _SessionExpiredError
                if status == 404:
                    raise DocNotFoundError("上游端点或资源不存在（HTTP 404）")
                if status in (408, 429) or status >= 500:
                    raise UpstreamUnavailableError(f"上游 AFFiNE 服务暂不可用（HTTP {status}）")
                if status >= 400:
                    raise UpstreamProtocolError(f"上游拒绝请求（HTTP {status}）")

                ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if ctype == "text/event-stream":
                    msg = await self._read_sse_response(resp.aiter_bytes(), expected_id)
                else:
                    msg = await self._read_json_response(resp.aiter_bytes(), expected_id)
                return self._unwrap_jsonrpc(msg), resp.headers
        except (
            CredentialScopeError,
            UpstreamRedirectError,
            UpstreamAuthError,
            UpstreamUnavailableError,
            UpstreamProtocolError,
            DocNotFoundError,
            DocTooLargeError,
            UpstreamJsonRpcError,
            _SessionExpiredError,
        ):
            raise
        except httpx.TimeoutException:
            raise UpstreamUnavailableError("调用上游 AFFiNE MCP 超时") from None
        except httpx.HTTPError as exc:
            safe = self._redactor.redact_text(str(exc))
            raise UpstreamUnavailableError(
                f"上游网络调用失败：{type(exc).__name__}: {safe}"
            ) from None

    async def _read_json_response(
        self,
        chunks: AsyncIterator[bytes],
        expected_id: int,
    ) -> dict[str, Any]:
        """流式读取普通 JSON 响应并强制体积上限。"""
        buf = bytearray()
        async for chunk in chunks:
            buf.extend(chunk)
            if len(buf) > self._max_response_bytes:
                raise DocTooLargeError(f"上游响应体超过上限（{self._max_response_bytes} 字节）")
        try:
            decoded = json.loads(buf.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            safe = self._redactor.redact_text(str(exc))
            raise UpstreamProtocolError(f"上游 JSON 响应无法解析：{safe}") from None
        if not isinstance(decoded, dict):
            raise UpstreamProtocolError("上游 JSON-RPC 响应不是对象")
        if decoded.get("id") != expected_id:
            raise UpstreamProtocolError("上游 JSON-RPC 响应 id 与请求不匹配")
        return decoded

    async def _read_sse_response(
        self,
        chunks: AsyncIterator[bytes],
        expected_id: int,
    ) -> dict[str, Any]:
        """流式解析 SSE 事件，跳过注释与通知，直到命中与 expected_id 匹配的响应。"""
        total_bytes = 0
        pending_text = ""
        event_data_lines: list[str] = []

        def _try_dispatch_event() -> dict[str, Any] | None:
            if not event_data_lines:
                return None
            raw_data = "\n".join(event_data_lines)
            event_data_lines.clear()
            if not raw_data.strip():
                return None
            try:
                msg = json.loads(raw_data)
            except json.JSONDecodeError as exc:
                safe = self._redactor.redact_text(str(exc))
                raise UpstreamProtocolError(f"上游 SSE 事件包含非法 JSON：{safe}") from None
            if not isinstance(msg, dict):
                raise UpstreamProtocolError("上游 SSE 事件报文不是 JSON 对象")
            # 忽略服务端通知（无 id）或非本次请求 id 的消息
            if "id" in msg and msg.get("id") == expected_id:
                return msg
            return None

        async for chunk in chunks:
            total_bytes += len(chunk)
            if total_bytes > self._max_response_bytes:
                raise DocTooLargeError(
                    f"上游 SSE 响应流超过上限（{self._max_response_bytes} 字节）"
                )
            try:
                pending_text += chunk.decode("utf-8")
            except UnicodeDecodeError as exc:
                safe = self._redactor.redact_text(str(exc))
                raise UpstreamProtocolError(f"上游 SSE 流 UTF-8 解码失败：{safe}") from None

            while "\n" in pending_text:
                raw_line, pending_text = pending_text.split("\n", 1)
                line = raw_line.rstrip("\r")
                if line == "":
                    matched = _try_dispatch_event()
                    if matched is not None:
                        return matched
                elif line.startswith(":"):
                    continue
                elif line.startswith("data:"):
                    value = line[5:]
                    if value.startswith(" "):
                        value = value[1:]
                    event_data_lines.append(value)

        # 流结束前处理最后一段未带尾空行的事件
        if pending_text.strip():
            tail_line = pending_text.rstrip("\r")
            if tail_line.startswith("data:"):
                val = tail_line[5:]
                event_data_lines.append(val[1:] if val.startswith(" ") else val)
        matched = _try_dispatch_event()
        if matched is not None:
            return matched
        raise UpstreamProtocolError("上游 SSE 流提前结束，未收到匹配的 JSON-RPC 响应")

    def _unwrap_jsonrpc(self, msg: dict[str, Any]) -> Any:
        """拆出 result 或将 error 转成脱敏后的 UpstreamJsonRpcError。"""
        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            if not isinstance(err, dict):
                raise UpstreamProtocolError("上游 JSON-RPC error 字段格式非法")
            code = int(err.get("code", -32000)) if isinstance(err.get("code"), int) else -32000
            raw_msg = str(err.get("message") or "上游 MCP 返回错误")
            safe_msg = self._redactor.redact_text(raw_msg)
            safe_data = self._redactor.redact_value(err.get("data"))
            raise UpstreamJsonRpcError(code, safe_msg, safe_data)
        if "result" not in msg:
            raise UpstreamProtocolError("上游 JSON-RPC 响应缺少 result 字段")
        return msg["result"]

    async def list_tools(self) -> list[dict[str, Any]]:
        """翻页获取上游全部工具定义（防游标死循环，最多 20 页）。"""
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(20):
            params = {"cursor": cursor} if cursor else {}
            res = await self.request("tools/list", params)
            if not isinstance(res, dict):
                raise UpstreamProtocolError("上游 tools/list 返回非对象")
            batch = res.get("tools", [])
            if not isinstance(batch, list):
                raise UpstreamProtocolError("上游 tools/list.tools 不是数组")
            tools.extend(item for item in batch if isinstance(item, dict))
            next_cursor = res.get("nextCursor")
            if not next_cursor:
                return tools
            if not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                raise UpstreamProtocolError("上游 tools/list 返回重复或非法分页游标")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise UpstreamProtocolError("上游 tools/list 超过最大分页上限")

    async def list_resources(
        self, *, cursor: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """获取单页上游 resources/list。"""
        params = {"cursor": cursor} if cursor else {}
        res = await self.request("resources/list", params)
        if not isinstance(res, dict):
            raise UpstreamProtocolError("上游 resources/list 返回非对象")
        raw_items = res.get("resources", [])
        if not isinstance(raw_items, list):
            raise UpstreamProtocolError("上游 resources/list.resources 不是数组")
        items = [item for item in raw_items if isinstance(item, dict)]
        next_cursor = res.get("nextCursor")
        if next_cursor is not None and not isinstance(next_cursor, str):
            raise UpstreamProtocolError("上游 resources/list.nextCursor 不是字符串")
        return items, next_cursor or None

    async def read_resource(self, uri: str) -> dict[str, Any]:
        """调用上游 resources/read 读取单个资源。"""
        res = await self.request("resources/read", {"uri": uri})
        if not isinstance(res, dict):
            raise UpstreamProtocolError("上游 resources/read 返回非对象")
        return res

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """调用上游 MCP 工具并返回原始 result 对象。"""
        res = await self.request("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(res, dict):
            raise UpstreamProtocolError(f"上游工具 {name} 返回非对象")
        return res
