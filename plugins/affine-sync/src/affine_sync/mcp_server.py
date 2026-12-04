"""下游 MCP JSON-RPC 2.0 协议分发与严格工具参数校验。"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from affine_sync import __version__
from affine_sync.config import HARD_MAX_DOCS, validate_doc_id
from affine_sync.errors import PluginError
from affine_sync.idempotency import KnownFingerprint, PendingEntry, parse_iso_aware_timestamp

if TYPE_CHECKING:
    from affine_sync.service import AffineSyncService

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MAX_STATE_ENTRIES = 10_000
_HASH_RE = re.compile(r"^[\x21-\x7e]{1,128}$")

_READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


def _validate_hash_str(value: str, field_name: str) -> str:
    """校验哈希字符串：1..128 个非空白可见 ASCII 字符。"""
    if not _HASH_RE.match(value):
        raise ValueError(f"{field_name} 必须为 1..128 个非空白 ASCII 字符")
    return value


class _EmptyArgs(BaseModel):
    """无参数工具的严格入参模型。"""

    model_config = ConfigDict(extra="forbid")


class _ListDocsArgs(BaseModel):
    """affine_list_docs 入参模型。"""

    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(default=None, max_length=500)
    limit: int = Field(default=50, ge=1, le=HARD_MAX_DOCS)
    cursor: str | None = Field(default=None, max_length=1024)


class _ReadDocArgs(BaseModel):
    """affine_read_doc 入参模型。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str

    @field_validator("doc_id")
    @classmethod
    def _check_doc_id(cls, value: str) -> str:
        return validate_doc_id(value)


class _ExtendedFingerprintInput(BaseModel):
    """known_hashes 的扩展对象形态。"""

    model_config = ConfigDict(extra="forbid")

    content_sha256: str
    meta_sha256: str | None = None
    content_length: int | None = Field(default=None, ge=0)

    @field_validator("content_sha256")
    @classmethod
    def _check_content_hash(cls, value: str) -> str:
        return _validate_hash_str(value, "content_sha256")

    @field_validator("meta_sha256")
    @classmethod
    def _check_meta_hash(cls, value: str | None) -> str | None:
        if value is not None:
            return _validate_hash_str(value, "meta_sha256")
        return None


class _PendingEntryInput(BaseModel):
    """pending_hashes 的单条入参模型。"""

    model_config = ConfigDict(extra="forbid")

    sha256: str
    first_seen_at: str
    meta_sha256: str | None = None

    @field_validator("sha256")
    @classmethod
    def _check_sha(cls, value: str) -> str:
        return _validate_hash_str(value, "sha256")

    @field_validator("meta_sha256")
    @classmethod
    def _check_meta_sha(cls, value: str | None) -> str | None:
        if value is not None:
            return _validate_hash_str(value, "meta_sha256")
        return None

    @field_validator("first_seen_at")
    @classmethod
    def _check_first_seen_at(cls, value: str) -> str:
        _ = parse_iso_aware_timestamp(value)
        return value


class _DiffSyncArgs(BaseModel):
    """affine_diff_sync 入参模型（强制规模上限、doc_ids/query 互斥与字段校验）。"""

    model_config = ConfigDict(extra="forbid")

    known_hashes: dict[str, str | _ExtendedFingerprintInput] = Field(default_factory=dict)
    pending_hashes: dict[str, _PendingEntryInput] = Field(default_factory=dict)
    doc_ids: list[str] | None = None
    query: str | None = Field(default=None, max_length=500)
    min_quiet_seconds: int | None = Field(default=None, ge=0, le=86400)
    include_content: bool = True
    max_docs: int | None = Field(default=None, ge=1, le=HARD_MAX_DOCS)

    @field_validator("known_hashes")
    @classmethod
    def _check_known_hashes(
        cls,
        value: dict[str, str | _ExtendedFingerprintInput],
    ) -> dict[str, str | _ExtendedFingerprintInput]:
        if len(value) > MAX_STATE_ENTRIES:
            raise ValueError(f"known_hashes 条目数不能超过 {MAX_STATE_ENTRIES}")
        for doc_id, item in value.items():
            validate_doc_id(doc_id)
            if isinstance(item, str):
                _validate_hash_str(item, "known_hashes value")
        return value

    @field_validator("pending_hashes")
    @classmethod
    def _check_pending_hashes(
        cls,
        value: dict[str, _PendingEntryInput],
    ) -> dict[str, _PendingEntryInput]:
        if len(value) > MAX_STATE_ENTRIES:
            raise ValueError(f"pending_hashes 条目数不能超过 {MAX_STATE_ENTRIES}")
        for doc_id in value:
            validate_doc_id(doc_id)
        return value

    @field_validator("doc_ids")
    @classmethod
    def _check_doc_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        for doc_id in value:
            validate_doc_id(doc_id)
        return value

    @model_validator(mode="after")
    def _check_mutual_exclusion(self) -> _DiffSyncArgs:
        if self.doc_ids is not None and self.query is not None and self.query.strip():
            raise ValueError("doc_ids 与 query 不能同时传入")
        return self


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "affine_capabilities",
        "description": (
            "探测上游 AFFiNE MCP 连通性、实际暴露的工具/资源能力以及当前生效的非敏感插件配置。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "affine_list_docs",
        "description": "列出或检索当前 AFFiNE Workspace 下的可同步文档摘要清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": ["string", "null"], "maxLength": 500},
                "limit": {"type": "integer", "minimum": 1, "maximum": HARD_MAX_DOCS, "default": 50},
                "cursor": {"type": ["string", "null"], "maxLength": 1024},
            },
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "affine_read_doc",
        "description": (
            "读取单篇 AFFiNE 文档，返回规范化 Markdown 正文、稳定 content_sha256 与 meta_sha256。"
        ),
        "inputSchema": {
            "type": "object",
            "required": ["doc_id"],
            "properties": {
                "doc_id": {"type": "string", "minLength": 1, "maxLength": 256},
            },
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "affine_diff_sync",
        "description": (
            "无状态、单向、带编辑冷静期防抖的幂等增量同步：接收 known_hashes/pending_hashes，"
            "输出 created/updated/unchanged/deferred/missing/errors 与下轮状态快照。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "known_hashes": {"type": "object", "default": {}},
                "pending_hashes": {"type": "object", "default": {}},
                "doc_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "string", "minLength": 1, "maxLength": 256},
                },
                "query": {"type": ["string", "null"], "maxLength": 500},
                "min_quiet_seconds": {"type": ["integer", "null"], "minimum": 0, "maximum": 86400},
                "include_content": {"type": "boolean", "default": True},
                "max_docs": {"type": ["integer", "null"], "minimum": 1, "maximum": HARD_MAX_DOCS},
            },
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
]


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    """构造 JSON-RPC 2.0 成功响应。"""
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    """构造 JSON-RPC 2.0 错误响应。"""
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_envelope(payload: dict[str, Any], *, is_error: bool) -> dict[str, Any]:
    """按规格构造统一的 MCP tools/call 响应信封。"""
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {
        "content": [{"type": "text", "text": encoded}],
        "structuredContent": payload,
        "isError": is_error,
    }


def _format_param_error(exc: ValidationError) -> str:
    """将入参 Pydantic 错误格式化为紧凑文案。"""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(seg) for seg in err.get("loc", ())) or "arguments"
        parts.append(f"{loc}: {err.get('msg', 'invalid')}")
    return "; ".join(parts) or "工具入参不合法"


class AffineMcpServer:
    """无状态 MCP JSON-RPC 2.0 服务端核心（供 stdio 与 Streamable HTTP 复用）。"""

    def __init__(self, service: AffineSyncService) -> None:
        """注入核心同步服务。"""
        self._service = service

    async def handle_message(self, message: Any) -> dict[str, Any] | None:
        """处理单条已解析的 JSON-RPC 报文；纯通知返回 None，请求返回响应字典。"""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "请求必须为合法的 JSON-RPC 2.0 对象")

        has_id = "id" in message
        req_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(req_id if has_id else None, -32600, "缺少合法的 method 字段")

        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            if not has_id:
                return None
            return _jsonrpc_error(req_id, -32602, "params 必须为 JSON 对象")

        # 纯通知：不需要响应
        if not has_id:
            return None

        if method == "initialize":
            return _jsonrpc_result(req_id, self._handle_initialize(params or {}))
        if method == "ping":
            return _jsonrpc_result(req_id, {})
        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})
        if method == "tools/call":
            return await self._handle_tools_call(req_id, params or {})
        return _jsonrpc_error(req_id, -32601, f"不支持的方法：{method}")

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        """协商 MCP 协议版本并返回服务端能力声明。"""
        requested = params.get("protocolVersion")
        negotiated = (
            requested
            if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "protocolVersion": negotiated,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "xuanpu-plugin-affine-sync", "version": __version__},
        }

    async def _handle_tools_call(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        """校验工具名与参数、分派执行并包装标准成功或业务错误信封。"""
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _jsonrpc_error(req_id, -32602, "tools/call 缺少工具名 name")
        raw_args = params.get("arguments")
        if raw_args is None:
            raw_args = {}
        if not isinstance(raw_args, dict):
            return _jsonrpc_error(req_id, -32602, "tools/call 的 arguments 必须为对象")

        try:
            payload = await self._dispatch_tool(name, raw_args)
        except ValidationError as exc:
            return _jsonrpc_error(req_id, -32602, _format_param_error(exc))
        except ValueError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))
        except KeyError:
            return _jsonrpc_error(req_id, -32602, f"未知工具：{name}")
        except PluginError as exc:
            err_body = {"error": exc.to_payload(self._service.redactor)}
            return _jsonrpc_result(req_id, _tool_envelope(err_body, is_error=True))

        return _jsonrpc_result(req_id, _tool_envelope(payload, is_error=False))

    async def _dispatch_tool(self, name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
        """按工具名严格解析入参并调用 AffineSyncService。"""
        if name == "affine_capabilities":
            _EmptyArgs.model_validate(raw_args)
            return await self._service.capabilities()

        if name == "affine_list_docs":
            list_args = _ListDocsArgs.model_validate(raw_args)
            return await self._service.list_docs(
                query=list_args.query,
                limit=list_args.limit,
                cursor=list_args.cursor,
            )

        if name == "affine_read_doc":
            read_args = _ReadDocArgs.model_validate(raw_args)
            return await self._service.read_doc(read_args.doc_id)

        if name == "affine_diff_sync":
            diff_args = _DiffSyncArgs.model_validate(raw_args)
            effective_max = (
                self._service.config.max_docs if diff_args.max_docs is None else diff_args.max_docs
            )
            if diff_args.doc_ids is not None and len(diff_args.doc_ids) > effective_max:
                raise ValueError(f"doc_ids 数量不能超过本次 max_docs 上限（{effective_max}）")

            known: dict[str, KnownFingerprint] = {}
            for doc_id, item in diff_args.known_hashes.items():
                if isinstance(item, str):
                    known[doc_id] = KnownFingerprint(content_sha256=item)
                else:
                    known[doc_id] = KnownFingerprint(
                        content_sha256=item.content_sha256,
                        meta_sha256=item.meta_sha256,
                        content_length=item.content_length,
                    )

            pending: dict[str, PendingEntry] = {
                doc_id: PendingEntry(
                    sha256=entry.sha256,
                    meta_sha256=entry.meta_sha256,
                    first_seen_at=parse_iso_aware_timestamp(entry.first_seen_at),
                )
                for doc_id, entry in diff_args.pending_hashes.items()
            }
            return await self._service.diff_sync(
                known=known,
                pending=pending,
                doc_ids=diff_args.doc_ids,
                query=diff_args.query,
                min_quiet_seconds=diff_args.min_quiet_seconds,
                include_content=diff_args.include_content,
                max_docs=diff_args.max_docs,
            )

        raise KeyError(name)
