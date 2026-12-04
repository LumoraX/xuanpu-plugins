"""MCP Streamable HTTP（2025-03-26）传输层与健康探活端点。

安全边界：
- 所有 /mcp 方法（POST / GET / DELETE）统一先经 Origin 白名单（403）与 Bearer 常量时间校验（401）；
- GET / DELETE /mcp 经鉴权后返回 405 Method Not Allowed（Allow: POST），声明纯无状态模式；
- POST /mcp 校验 Content-Type（415）、Accept（406）、MCP-Protocol-Version（400）
  及双层请求体大小限制（413）。
"""

from __future__ import annotations

import hmac
import json
from typing import TYPE_CHECKING, Any

from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from affine_sync import __version__
from affine_sync.config import HttpServerConfig, origin_of
from affine_sync.mcp_server import (
    DEFAULT_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    AffineMcpServer,
)

if TYPE_CHECKING:
    from starlette.requests import Request


def _normalize_origin_header(raw: str) -> str | None:
    """规范化请求 Origin 头，非法返回 None。"""
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return None
    try:
        scheme, host, port = origin_of(cleaned)
    except ValueError:
        return None
    default_port = 443 if scheme == "https" else 80
    host_fmt = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_fmt}" if port == default_port else f"{scheme}://{host_fmt}:{port}"


def _check_origin(request: Request, allowed_origins: tuple[str, ...]) -> Response | None:
    """防 DNS rebinding：若请求带 Origin 头但不在白名单，一律返回 403。"""
    raw_origin = request.headers.get("origin")
    if raw_origin is None:
        return None
    normalized = _normalize_origin_header(raw_origin)
    if normalized is None or normalized not in allowed_origins:
        return JSONResponse(
            {"error": {"code": "ORIGIN_FORBIDDEN", "message": "未授权的 Origin 来源"}},
            status_code=403,
        )
    return None


def _check_bearer_auth(request: Request, config: HttpServerConfig) -> Response | None:
    """若配置了 PLUGIN_ACCESS_TOKEN，使用常量时间比对校验 Bearer 凭据。"""
    if config.access_token is None:
        return None
    expected = config.access_token.get_secret_value()
    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token or not hmac.compare_digest(token, expected):
        return JSONResponse(
            {"error": {"code": "UNAUTHORIZED", "message": "访问令牌缺失或无效"}},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return None


def _accepts_json(accept_header: str | None) -> bool:
    """检查 Accept 头是否兼容 application/json（省略、*/*、application/* 均放行）。"""
    if not accept_header or not accept_header.strip():
        return True
    for part in accept_header.split(","):
        media = part.split(";", 1)[0].strip().lower()
        if media in ("application/json", "*/*", "application/*"):
            return True
    return False


def _jsonrpc_http_error(status_code: int, rpc_code: int, message: str) -> JSONResponse:
    """构造带 HTTP 状态码的 JSON-RPC 错误响应。"""
    return JSONResponse(
        {"jsonrpc": "2.0", "id": None, "error": {"code": rpc_code, "message": message}},
        status_code=status_code,
    )


def create_http_app(
    server: AffineMcpServer,
    http_config: HttpServerConfig,
) -> Starlette:
    """构建无状态 Streamable HTTP Starlette 应用（可直接用于 uvicorn 或 ASGITransport）。"""

    async def healthz(request: Request) -> JSONResponse:
        del request
        return JSONResponse(
            {"status": "ok", "plugin": "affine-sync", "version": __version__},
            status_code=200,
        )

    async def mcp_endpoint(request: Request) -> Response:
        origin_err = _check_origin(request, http_config.allowed_origins)
        if origin_err is not None:
            return origin_err

        auth_err = _check_bearer_auth(request, http_config)
        if auth_err is not None:
            return auth_err

        if request.method in ("GET", "DELETE"):
            return Response(status_code=405, headers={"Allow": "POST"})

        ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return JSONResponse(
                {
                    "error": {
                        "code": "UNSUPPORTED_MEDIA_TYPE",
                        "message": "Content-Type 须为 application/json",
                    }
                },
                status_code=415,
            )

        if not _accepts_json(request.headers.get("accept")):
            return JSONResponse(
                {"error": {"code": "NOT_ACCEPTABLE", "message": "Accept 须允许 application/json"}},
                status_code=406,
            )

        proto_header = request.headers.get("mcp-protocol-version")
        if proto_header is not None and proto_header not in SUPPORTED_PROTOCOL_VERSIONS:
            return _jsonrpc_http_error(
                400, -32600, f"不支持的 MCP-Protocol-Version：{proto_header}"
            )

        raw_cl = request.headers.get("content-length")
        if raw_cl is not None:
            try:
                declared_len = int(raw_cl)
            except ValueError:
                return _jsonrpc_http_error(400, -32600, "Content-Length 头不合法")
            if declared_len > http_config.max_request_bytes:
                return JSONResponse(
                    {"error": {"code": "PAYLOAD_TOO_LARGE", "message": "请求体超过上限"}},
                    status_code=413,
                )

        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > http_config.max_request_bytes:
                return JSONResponse(
                    {"error": {"code": "PAYLOAD_TOO_LARGE", "message": "请求体超过上限"}},
                    status_code=413,
                )

        try:
            message: Any = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _jsonrpc_http_error(400, -32700, "请求体不是合法的 UTF-8 JSON")

        if isinstance(message, list) or not isinstance(message, dict):
            return _jsonrpc_http_error(400, -32600, "仅支持单个 JSON-RPC 2.0 对象请求")

        response_payload = await server.handle_message(message)
        if response_payload is None:
            return Response(status_code=202)

        negotiated_ver = proto_header or DEFAULT_PROTOCOL_VERSION
        if (
            message.get("method") == "initialize"
            and isinstance(response_payload.get("result"), dict)
            and isinstance(response_payload["result"].get("protocolVersion"), str)
        ):
            negotiated_ver = response_payload["result"]["protocolVersion"]

        return JSONResponse(
            response_payload,
            status_code=200,
            headers={"MCP-Protocol-Version": negotiated_ver},
        )

    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/mcp", mcp_endpoint, methods=["POST", "GET", "DELETE"]),
    ]
    return Starlette(routes=routes)
