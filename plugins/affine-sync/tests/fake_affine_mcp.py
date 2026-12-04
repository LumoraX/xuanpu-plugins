"""可编程的假 AFFiNE 官方 MCP Server（Starlette ASGI），用于离线单元测试与端到端集成测试。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from starlette.requests import Request

UpstreamMode = Literal["full_list", "resources", "search_only", "no_read"]
ResponseFormat = Literal["json", "sse"]


@dataclass
class FakeDoc:
    """假上游内存文档对象。"""

    doc_id: str
    title: str
    markdown: str
    updated_at: str | None = None
    mode: str = "page"
    tags: list[str] = field(default_factory=list)
    source_url: str | None = None
    wire_format: Literal["structured", "json_text", "frontmatter", "plain"] = "structured"


class FakeAffineMcpState:
    """假上游运行期状态与故障注入开关。"""

    def __init__(
        self,
        *,
        workspace_id: str = "ws_test",
        expected_token: str = "aff_mcp_v1.test-secret-token-1234",
        mode: UpstreamMode = "full_list",
        response_format: ResponseFormat = "json",
        page_size: int = 10,
    ) -> None:
        """初始化假工作空间、鉴权凭据与响应模式。"""
        self.workspace_id = workspace_id
        self.expected_token = expected_token
        self.mode: UpstreamMode = mode
        self.response_format: ResponseFormat = response_format
        self.page_size = page_size
        self.docs: dict[str, FakeDoc] = {}

        # 会话与统计
        self.use_sessions = True
        self.session_seq = 0
        self.active_session_id: str | None = None
        self.initialize_count = 0
        self.read_calls: list[str] = []

        # 故障注入开关
        self.redirect_url: str | None = None
        self.force_auth_fail = False
        self.fail_docs: dict[str, str] = {}
        self.oversize_bytes = 200_000
        self.non_json_list = False
        self.cursor_cycle = False
        self.empty_page_with_cursor = False
        self.duplicate_across_pages = False
        self.sse_premature_eof = False

    def expire_session(self) -> None:
        """主动令当前会话失效，下次携带旧 Mcp-Session-Id 时返回 HTTP 404。"""
        self.active_session_id = f"expired-requires-reinit-{self.session_seq}"

    def add_doc(self, doc: FakeDoc) -> None:
        """写入或覆盖一篇假文档。"""
        self.docs[doc.doc_id] = doc


def create_fake_affine_app(state: FakeAffineMcpState) -> Starlette:
    """构建挂载在 /api/workspaces/{workspace_id}/mcp 的假 AFFiNE MCP ASGI 应用。"""

    def _mcp_response(
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> Response:
        resp_headers = dict(headers or {})
        if state.response_format == "sse":

            async def _gen() -> AsyncIterator[bytes]:
                yield b": keep-alive comment\n\n"
                notif = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/progress",
                        "params": {"progress": 1},
                    }
                )
                yield f"data: {notif}\n\n".encode()
                if state.sse_premature_eof:
                    return
                body = json.dumps(payload, ensure_ascii=False)
                yield f"data: {body}\n\n".encode()

            return StreamingResponse(
                _gen(),
                status_code=200,
                media_type="text/event-stream",
                headers=resp_headers,
            )
        return JSONResponse(payload, status_code=200, headers=resp_headers)

    def _tools_list() -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        if state.mode == "full_list":
            tools.append(
                {
                    "name": "list_docs",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "limit": {"type": "integer"},
                            "cursor": {"type": "string"},
                        },
                    },
                }
            )
        if state.mode in ("full_list", "search_only", "no_read"):
            tools.append(
                {
                    "name": "doc_search",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                    },
                }
            )
        if state.mode in ("full_list", "search_only"):
            tools.append(
                {
                    "name": "read_document",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"docId": {"type": "string"}},
                    },
                }
            )
        return tools

    def _doc_summary_dict(doc: FakeDoc) -> dict[str, Any]:
        out: dict[str, Any] = {
            "docId": doc.doc_id,
            "title": doc.title,
            "mode": doc.mode,
        }
        if doc.updated_at is not None:
            out["updatedAt"] = doc.updated_at
        if doc.source_url is not None:
            out["url"] = doc.source_url
        return out

    def _handle_list_docs(args: dict[str, Any]) -> dict[str, Any]:
        if state.non_json_list:
            return {
                "content": [{"type": "text", "text": "Here are your workspace documents."}],
                "isError": False,
            }
        if state.empty_page_with_cursor:
            return {"structuredContent": {"items": [], "nextCursor": "c_stuck"}, "isError": False}

        all_docs = list(state.docs.values())
        cursor = args.get("cursor")
        offset = int(cursor) if isinstance(cursor, str) and cursor.isdigit() else 0
        limit = min(int(args.get("limit", state.page_size)), state.page_size)
        page = all_docs[offset : offset + limit]
        if state.duplicate_across_pages and offset > 0 and all_docs:
            # 跨页重复首条文档，检验跨页去重
            page = [all_docs[0], *page]

        next_offset = offset + limit
        if state.cursor_cycle:
            next_cursor: str | None = cursor or "loop_cursor"
        elif next_offset < len(all_docs):
            next_cursor = str(next_offset)
        else:
            next_cursor = None

        return {
            "structuredContent": {
                "items": [_doc_summary_dict(d) for d in page],
                "nextCursor": next_cursor,
            },
            "isError": False,
        }

    def _handle_search(args: dict[str, Any]) -> dict[str, Any]:
        if state.non_json_list:
            return {"content": [{"type": "text", "text": "No structured list"}], "isError": False}
        query = str(args.get("query", "")).lower()
        limit = int(args.get("limit", 50))
        hits = [
            _doc_summary_dict(d)
            for d in state.docs.values()
            if query in d.title.lower() or query in d.markdown.lower() or query == "*"
        ][:limit]
        return {
            "content": [
                {"type": "text", "text": json.dumps({"results": hits}, ensure_ascii=False)}
            ],
            "isError": False,
        }

    def _handle_read_doc(doc_id: str) -> Response | dict[str, Any]:
        state.read_calls.append(doc_id)
        fault = state.fail_docs.get(doc_id)
        if fault == "500":
            return Response(status_code=500, content=b"internal error")
        if fault == "oversize":
            return Response(
                status_code=200, content=b"x" * state.oversize_bytes, media_type="application/json"
            )
        if fault == "is_error_not_found":
            return {
                "content": [{"type": "text", "text": f"Document not found: {doc_id}"}],
                "isError": True,
            }
        if fault == "is_error_generic":
            return {
                "content": [{"type": "text", "text": "Upstream temporary storage timeout"}],
                "isError": True,
            }
        if fault == "is_error_auth":
            return {
                "content": [{"type": "text", "text": "Forbidden: invalid token"}],
                "isError": True,
            }
        if fault == "echo_token_error":
            return {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"Upstream failed with Authorization: Bearer {state.expected_token}"
                        ),
                    }
                ],
                "isError": True,
            }

        doc = state.docs.get(doc_id)
        if doc is None:
            return {
                "content": [{"type": "text", "text": f"Document not found: {doc_id}"}],
                "isError": True,
            }

        if doc.wire_format == "structured":
            body: dict[str, Any] = {
                "docId": doc.doc_id,
                "title": doc.title,
                "markdown": doc.markdown,
                "mode": doc.mode,
                "tags": list(doc.tags),
            }
            if doc.updated_at is not None:
                body["updatedAt"] = doc.updated_at
            if doc.source_url is not None:
                body["url"] = doc.source_url
            return {"structuredContent": body, "isError": False}

        if doc.wire_format == "json_text":
            raw = json.dumps(
                {
                    "title": doc.title,
                    "content": doc.markdown,
                    "updatedAt": doc.updated_at,
                    "tags": doc.tags,
                    "mode": doc.mode,
                },
                ensure_ascii=False,
            )
            return {"content": [{"type": "text", "text": raw}], "isError": False}

        if doc.wire_format == "frontmatter":
            tags_str = ", ".join(doc.tags)
            fm_lines = ["---", f"title: {doc.title}", f"mode: {doc.mode}"]
            if doc.updated_at:
                fm_lines.append(f"updatedAt: {doc.updated_at}")
            if tags_str:
                fm_lines.append(f"tags: [{tags_str}]")
            fm_lines.append("---")
            return {
                "content": [{"type": "text", "text": "\n".join(fm_lines) + "\n" + doc.markdown}],
                "isError": False,
            }

        return {"content": [{"type": "text", "text": doc.markdown}], "isError": False}

    async def handle_mcp(request: Request) -> Response:
        ws_id = request.path_params["workspace_id"]
        if ws_id != state.workspace_id:
            return Response(status_code=404)

        if state.redirect_url:
            return Response(status_code=302, headers={"Location": state.redirect_url})

        auth = request.headers.get("authorization", "")
        if state.force_auth_fail or auth != f"Bearer {state.expected_token}":
            return Response(status_code=401, content=b"Unauthorized")

        raw = await request.body()
        msg = json.loads(raw.decode("utf-8"))
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            state.initialize_count += 1
            state.session_seq += 1
            resp_headers: dict[str, str] = {}
            if state.use_sessions:
                state.active_session_id = f"sess-{state.session_seq}"
                resp_headers["Mcp-Session-Id"] = state.active_session_id
            caps: dict[str, Any] = {"tools": {}}
            if state.mode == "resources":
                caps["resources"] = {}
            return _mcp_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": caps,
                        "serverInfo": {"name": "fake-affine", "version": "1.0.0"},
                    },
                },
                headers=resp_headers,
            )

        if "id" not in msg:
            return Response(status_code=202)

        if state.use_sessions:
            client_sess = request.headers.get("mcp-session-id")
            if client_sess and client_sess != state.active_session_id:
                return Response(status_code=404, content=b"Session expired")

        if method == "tools/list":
            return _mcp_response(
                {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tools_list()}}
            )

        if method == "resources/list":
            if state.mode != "resources":
                return _mcp_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": "not supported"},
                    }
                )
            all_docs = list(state.docs.values())
            cursor = params.get("cursor")
            offset = int(cursor) if isinstance(cursor, str) and cursor.isdigit() else 0
            page = all_docs[offset : offset + state.page_size]
            next_off = offset + state.page_size
            next_c = str(next_off) if next_off < len(all_docs) else None
            resources = [
                {
                    "uri": f"affine://workspace/{state.workspace_id}/docs/{d.doc_id}",
                    "name": d.title,
                    "annotations": {"docId": d.doc_id, "updatedAt": d.updated_at, "mode": d.mode},
                }
                for d in page
            ]
            result: dict[str, Any] = {"resources": resources}
            if next_c:
                result["nextCursor"] = next_c
            return _mcp_response({"jsonrpc": "2.0", "id": req_id, "result": result})

        if method == "resources/read":
            uri = str(params.get("uri", ""))
            doc_id = uri.rsplit("/", 1)[-1]
            doc = state.docs.get(doc_id)
            if doc is None:
                return _mcp_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32002, "message": f"Resource not found: {uri}"},
                    }
                )
            fm = f"---\ntitle: {doc.title}\nmode: {doc.mode}\n---\n{doc.markdown}"
            return _mcp_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": fm}]},
                }
            )

        if method == "tools/call":
            tname = params.get("name")
            targs = params.get("arguments") or {}
            if tname == "list_docs":
                return _mcp_response(
                    {"jsonrpc": "2.0", "id": req_id, "result": _handle_list_docs(targs)}
                )
            if tname == "doc_search":
                return _mcp_response(
                    {"jsonrpc": "2.0", "id": req_id, "result": _handle_search(targs)}
                )
            if tname == "read_document":
                out = _handle_read_doc(str(targs.get("docId", "")))
                if isinstance(out, Response):
                    return out
                return _mcp_response({"jsonrpc": "2.0", "id": req_id, "result": out})

        return _mcp_response(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown method: {method}"},
            }
        )

    return Starlette(
        routes=[Route("/api/workspaces/{workspace_id}/mcp", handle_mcp, methods=["POST"])]
    )
