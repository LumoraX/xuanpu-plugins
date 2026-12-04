"""上游 AFFiNE MCP 动态能力探测、多格式响应解码与严格错误分类。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from affine_sync.config import AffineSyncConfig, sanitize_source_url, validate_doc_id
from affine_sync.errors import (
    DocNotFoundError,
    UpstreamAuthError,
    UpstreamProtocolError,
    UpstreamUnavailableError,
    UpstreamUnsupportedCapabilityError,
)
from affine_sync.idempotency import (
    FetchedDoc,
    compute_content_sha256,
    compute_meta_sha256,
    newer_timestamp,
    normalize_markdown,
    parse_upstream_timestamp,
)
from affine_sync.upstream_mcp import UpstreamJsonRpcError

if TYPE_CHECKING:
    from datetime import datetime

    from affine_sync.redaction import Redactor
    from affine_sync.upstream_mcp import UpstreamMcpClient

MAX_LIST_PAGES = 50

_LIST_TOOL_NAMES = ("list_docs", "list_documents", "get_docs", "workspace_list_docs")
_SEARCH_TOOL_NAMES = (
    "doc_search",
    "doc_keyword_search",
    "keyword_search",
    "search_docs",
    "doc_semantic_search",
)
_READ_TOOL_NAMES = ("read_document", "get_doc", "read_doc", "get_document")

_AUTH_ERROR_RE = re.compile(
    r"(?i)(unauthorized|forbidden|invalid\s+token|token\s+expired|permission\s+denied|"
    r"authentication\s+failed|access\s+denied)"
)
_NOT_FOUND_ERROR_RE = re.compile(
    r"(?i)(document\s+not\s+found|doc\s+not\s+found|resource\s+not\s+found|"
    r"page\s+not\s+found|no\s+such\s+doc(?:ument)?)"
)
_TRANSIENT_HINT_RE = re.compile(
    r"(?i)(timeout|timed\s+out|rate\s+limit|too\s+many|unavailable|50\d)"
)


@dataclass(frozen=True)
class ToolBinding:
    """探测到的上游工具名称及其关键入参名映射。"""

    name: str
    params: dict[str, str]


@dataclass(frozen=True)
class UpstreamProfile:
    """上游 AFFiNE MCP 实例的动态能力画像。"""

    protocol_version: str
    tool_names: tuple[str, ...]
    has_resources: bool
    list_tool: ToolBinding | None
    search_tool: ToolBinding | None
    read_tool: ToolBinding | None
    resource_uris: dict[str, str]

    @property
    def supports_full_list(self) -> bool:
        """上游是否支持无检索词的全量文档列举。"""
        return self.list_tool is not None or self.has_resources

    @property
    def available_discovery_modes(self) -> list[str]:
        """当前上游支持的发现模式清单。"""
        modes: list[str] = []
        if self.list_tool is not None:
            modes.append("upstream_list")
        if self.has_resources:
            modes.append("upstream_resources")
        if self.search_tool is not None:
            modes.append("search_query")
        modes.extend(["explicit_ids", "known_only"])
        return modes


@dataclass(frozen=True)
class DocSummary:
    """文档列表/检索返回的单篇文档摘要。"""

    doc_id: str
    title: str
    updated_at: datetime | None
    mode: str
    source_url: str
    resource_uri: str | None = None


def _input_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """安全提取工具定义里的 inputSchema 字典。"""
    raw = tool.get("inputSchema")
    return raw if isinstance(raw, dict) else {}


def _extract_raw_body(raw: dict[str, Any]) -> str:
    """按优先级提取文档正文字符串。"""
    for key in ("markdown", "content", "body", "text"):
        val = raw.get(key)
        if isinstance(val, str):
            return val
    return ""


def _pick_param(schema: dict[str, Any], candidates: tuple[str, ...], default: str) -> str:
    """从工具 inputSchema.properties 中匹配实际参数名。"""
    props = schema.get("properties")
    if isinstance(props, dict):
        for name in candidates:
            if name in props:
                return name
    return default


def _find_tool(
    tools_by_name: dict[str, dict[str, Any]],
    candidates: tuple[str, ...],
) -> dict[str, Any] | None:
    """按优先级匹配候选工具名。"""
    for name in candidates:
        if name in tools_by_name:
            return tools_by_name[name]
    return None


def classify_upstream_error(
    message: str,
    *,
    rpc_code: int | None = None,
    redactor: Redactor,
) -> UpstreamAuthError | DocNotFoundError | UpstreamUnavailableError:
    """严格分类上游 JSON-RPC 错误或 isError=true 文本，绝不误判瞬态故障为缺失。"""
    safe_msg = redactor.redact_text(message.strip() or "上游工具返回错误")
    if rpc_code in (401, 403, -32001) or _AUTH_ERROR_RE.search(safe_msg):
        return UpstreamAuthError(f"上游鉴权失败：{safe_msg}")
    if (
        rpc_code == -32002 or _NOT_FOUND_ERROR_RE.search(safe_msg)
    ) and not _TRANSIENT_HINT_RE.search(safe_msg):
        return DocNotFoundError(f"文档不存在：{safe_msg}")
    return UpstreamUnavailableError(f"上游调用失败：{safe_msg}", retryable=True)


def _extract_text_blocks(result: dict[str, Any]) -> str:
    """提取 MCP tools/call 结果中的全部 text 内容块。"""
    blocks = result.get("content")
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _parse_simple_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """解析 Markdown 顶部可选 YAML Frontmatter（零外部 YAML 依赖）。"""
    text = raw.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}, raw
    end_idx = -1
    for idx in range(1, min(len(lines), 60)):
        if lines[idx].strip() in ("---", "..."):
            end_idx = idx
            break
    if end_idx < 0:
        return {}, raw
    meta: dict[str, Any] = {}
    for line in lines[1:end_idx]:
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split(":", 1)
        key = k.strip()
        val = v.strip()
        if not key:
            continue
        if val.startswith("[") and val.endswith("]"):
            inner = [s.strip().strip('"').strip("'") for s in val[1:-1].split(",")]
            meta[key] = [s for s in inner if s]
        else:
            meta[key] = val.strip('"').strip("'")
    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def _extract_doc_id_from_resource(item: dict[str, Any]) -> str | None:
    """从 MCP resource 条目中提取 doc_id（优先元数据，其次解析 URI 末段）。"""
    meta = item.get("annotations") or item.get("meta") or {}
    if isinstance(meta, dict):
        for key in ("docId", "doc_id", "id"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    uri = item.get("uri")
    if isinstance(uri, str) and uri.strip():
        parsed = urlsplit(uri.strip())
        segments = [seg for seg in parsed.path.split("/") if seg]
        if segments:
            return segments[-1]
        if parsed.netloc:
            return parsed.netloc
    return None


def _coerce_tags(raw: Any) -> tuple[str, ...]:
    """将上游 tags 字段规范化为去重排序的字符串元组。"""
    if isinstance(raw, list):
        return tuple(sorted({str(t).strip() for t in raw if str(t).strip()}))
    if isinstance(raw, str) and raw.strip():
        return (raw.strip(),)
    return ()


def _coerce_mode(raw: Any) -> str:
    """将上游文档模式规范化为 page / edgeless / unknown。"""
    if not isinstance(raw, str):
        return "unknown"
    lowered = raw.strip().lower()
    if lowered in ("page", "edgeless"):
        return lowered
    return "unknown"


class AffineDiscoveryAdapter:
    """封装上游能力探测、文档发现翻页与单篇文档标准化读取。"""

    def __init__(
        self,
        config: AffineSyncConfig,
        client: UpstreamMcpClient,
        *,
        redactor: Redactor,
    ) -> None:
        """注入配置、上游 MCP 客户端与脱敏器。"""
        self._config = config
        self._client = client
        self._redactor = redactor
        self._cached_profile: UpstreamProfile | None = None

    def invalidate_cache(self) -> None:
        """清除能力缓存（上游异常后供下次重新探测）。"""
        self._cached_profile = None

    async def probe(self, *, force: bool = False) -> UpstreamProfile:
        """探测上游 tools/list 与可选 resources/list，建立工具参数映射。"""
        if self._cached_profile is not None and not force:
            return self._cached_profile

        session = await self._client.ensure_initialized()
        tools = await self._client.list_tools()
        tools_by_name = {
            str(t["name"]): t for t in tools if isinstance(t.get("name"), str) and t["name"]
        }

        list_raw = _find_tool(tools_by_name, _LIST_TOOL_NAMES)
        search_raw = _find_tool(tools_by_name, _SEARCH_TOOL_NAMES)
        read_raw = _find_tool(tools_by_name, _READ_TOOL_NAMES)

        list_binding = None
        if list_raw is not None:
            schema = _input_schema(list_raw)
            list_binding = ToolBinding(
                name=str(list_raw["name"]),
                params={
                    "limit": _pick_param(schema, ("limit", "pageSize", "first", "count"), "limit"),
                    "cursor": _pick_param(schema, ("cursor", "after", "nextCursor"), "cursor"),
                },
            )

        search_binding = None
        if search_raw is not None:
            schema = _input_schema(search_raw)
            search_binding = ToolBinding(
                name=str(search_raw["name"]),
                params={
                    "query": _pick_param(schema, ("query", "keyword", "q", "text"), "query"),
                    "limit": _pick_param(schema, ("limit", "topK", "count"), "limit"),
                },
            )

        read_binding = None
        if read_raw is not None:
            schema = _input_schema(read_raw)
            read_binding = ToolBinding(
                name=str(read_raw["name"]),
                params={
                    "doc_id": _pick_param(schema, ("docId", "doc_id", "id", "pageId"), "docId")
                },
            )

        has_resources = isinstance(session.capabilities.get("resources"), dict)
        resource_uris: dict[str, str] = {}
        if has_resources:
            try:
                first_page, _ = await self._client.list_resources()
                for res in first_page:
                    doc_id = _extract_doc_id_from_resource(res)
                    uri = res.get("uri")
                    if doc_id and isinstance(uri, str):
                        try:
                            validate_doc_id(doc_id)
                            resource_uris[doc_id] = uri
                        except ValueError:
                            continue
            except UpstreamJsonRpcError:
                has_resources = False

        profile = UpstreamProfile(
            protocol_version=session.protocol_version,
            tool_names=tuple(sorted(tools_by_name)),
            has_resources=has_resources,
            list_tool=list_binding,
            search_tool=search_binding,
            read_tool=read_binding,
            resource_uris=resource_uris,
        )
        self._cached_profile = profile
        return profile

    async def _call_tool_checked(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """调用上游工具并严格检查 JSON-RPC error 与 isError=true。"""
        try:
            result = await self._client.call_tool(name, arguments)
        except UpstreamJsonRpcError as exc:
            raise classify_upstream_error(
                exc.message,
                rpc_code=exc.code,
                redactor=self._redactor,
            ) from None
        if result.get("isError") is True:
            err_text = _extract_text_blocks(result) or json.dumps(
                result.get("structuredContent") or "上游工具返回 isError=true",
                ensure_ascii=False,
            )
            raise classify_upstream_error(err_text, redactor=self._redactor)
        return result

    def _decode_summary_entry(
        self,
        raw: dict[str, Any],
        warnings: list[str],
    ) -> DocSummary | None:
        """将单条列表/检索对象解码为合法 DocSummary；非法 doc_id 记警告并跳过。"""
        raw_id = raw.get("doc_id") or raw.get("docId") or raw.get("id") or raw.get("pageId")
        if not isinstance(raw_id, str):
            warnings.append("上游列表包含缺少 doc_id 的条目，已忽略")
            return None
        try:
            doc_id = validate_doc_id(raw_id.strip())
        except ValueError:
            warnings.append("上游列表包含格式非法的 doc_id，已忽略")
            return None

        title = str(raw.get("title") or raw.get("name") or doc_id).strip() or doc_id
        updated_raw = raw.get("updated_at") or raw.get("updatedAt") or raw.get("updated")
        updated_at, invalid_ts = parse_upstream_timestamp(updated_raw)
        if invalid_ts:
            warnings.append(f"文档 {doc_id} 的 updated_at 格式无效，已降级为无时间戳模式")

        mode = _coerce_mode(raw.get("mode"))
        raw_url = raw.get("source_url") or raw.get("url") or raw.get("webUrl")
        source_url = sanitize_source_url(
            raw_url if isinstance(raw_url, str) else None,
            base_url=self._config.affine_base_url,
            expected_origin=self._config.expected_origin,
            workspace_id=self._config.workspace_id,
            doc_id=doc_id,
        )
        return DocSummary(
            doc_id=doc_id,
            title=title,
            updated_at=updated_at,
            mode=mode,
            source_url=source_url,
        )

    def _decode_list_payload(
        self,
        result: dict[str, Any],
        warnings: list[str],
    ) -> tuple[list[DocSummary], str | None]:
        """解析上游列表/检索响应；拒绝将不可解析的自然语言静默退化为空列表。"""
        payload: Any = result.get("structuredContent")
        if payload is None:
            raw_text = _extract_text_blocks(result).strip()
            if not raw_text:
                raise UpstreamProtocolError("上游列表/检索响应为空文本，无法解析结构化清单")
            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                safe = self._redactor.redact_text(str(exc))
                raise UpstreamProtocolError(
                    f"上游列表/检索响应不是合法 JSON，拒绝退化为空列表：{safe}"
                ) from None

        next_cursor: str | None = None
        raw_list: Any
        if isinstance(payload, list):
            raw_list = payload
        elif isinstance(payload, dict):
            raw_list = None
            for key in ("items", "docs", "documents", "results"):
                if key in payload:
                    raw_list = payload[key]
                    break
            if raw_list is None:
                raise UpstreamProtocolError("上游列表对象缺少 items/docs/documents/results 字段")
            raw_cursor = payload.get("nextCursor") or payload.get("next_cursor")
            if raw_cursor is not None and not isinstance(raw_cursor, str):
                raise UpstreamProtocolError("上游分页游标 nextCursor 类型非法")
            next_cursor = raw_cursor or None
        else:
            raise UpstreamProtocolError("上游列表响应既不是数组也不是对象")

        if not isinstance(raw_list, list):
            raise UpstreamProtocolError("上游文档列表字段不是数组")

        summaries: list[DocSummary] = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                warnings.append("上游列表包含非对象条目，已忽略")
                continue
            item = self._decode_summary_entry(entry, warnings)
            if item is not None:
                summaries.append(item)
        return summaries, next_cursor

    async def list_page_via_tool(
        self,
        binding: ToolBinding,
        *,
        limit: int,
        cursor: str | None,
        warnings: list[str],
    ) -> tuple[list[DocSummary], str | None]:
        """经上游列举工具读取单页文档清单。"""
        args: dict[str, Any] = {binding.params["limit"]: limit}
        if cursor:
            args[binding.params["cursor"]] = cursor
        result = await self._call_tool_checked(binding.name, args)
        return self._decode_list_payload(result, warnings)

    async def list_page_via_resources(
        self,
        *,
        cursor: str | None,
        warnings: list[str],
    ) -> tuple[list[DocSummary], str | None]:
        """经上游 resources/list 读取单页文档清单。"""
        try:
            raw_items, next_cursor = await self._client.list_resources(cursor=cursor)
        except UpstreamJsonRpcError as exc:
            raise classify_upstream_error(
                exc.message,
                rpc_code=exc.code,
                redactor=self._redactor,
            ) from None

        summaries: list[DocSummary] = []
        for res in raw_items:
            raw_id = _extract_doc_id_from_resource(res)
            if not raw_id:
                warnings.append("上游 resource 无法解析 doc_id，已忽略")
                continue
            try:
                doc_id = validate_doc_id(raw_id)
            except ValueError:
                warnings.append("上游 resource 包含格式非法的 doc_id，已忽略")
                continue
            title = str(res.get("name") or res.get("title") or doc_id).strip() or doc_id
            meta = res.get("annotations") or res.get("meta") or {}
            updated_raw = (
                meta.get("updatedAt") or meta.get("updated_at") if isinstance(meta, dict) else None
            )
            updated_at, invalid_ts = parse_upstream_timestamp(updated_raw)
            if invalid_ts:
                warnings.append(f"资源 {doc_id} 的 updated_at 格式无效，已降级为无时间戳模式")
            uri = res.get("uri") if isinstance(res.get("uri"), str) else None
            summaries.append(
                DocSummary(
                    doc_id=doc_id,
                    title=title,
                    updated_at=updated_at,
                    mode=_coerce_mode(meta.get("mode") if isinstance(meta, dict) else None),
                    source_url=sanitize_source_url(
                        None,
                        base_url=self._config.affine_base_url,
                        expected_origin=self._config.expected_origin,
                        workspace_id=self._config.workspace_id,
                        doc_id=doc_id,
                    ),
                    resource_uri=uri,
                )
            )
        return summaries, next_cursor

    async def search_via_tool(
        self,
        binding: ToolBinding,
        *,
        query: str,
        limit: int,
        warnings: list[str],
    ) -> list[DocSummary]:
        """经上游检索工具按关键词发现文档清单（去重保序）。"""
        args: dict[str, Any] = {
            binding.params["query"]: query,
            binding.params["limit"]: limit,
        }
        result = await self._call_tool_checked(binding.name, args)
        items, _ = self._decode_list_payload(result, warnings)
        deduped: dict[str, DocSummary] = {}
        for item in items:
            prev = deduped.get(item.doc_id)
            if prev is None:
                deduped[item.doc_id] = item
            else:
                deduped[item.doc_id] = DocSummary(
                    doc_id=item.doc_id,
                    title=item.title or prev.title,
                    updated_at=newer_timestamp(prev.updated_at, item.updated_at),
                    mode=item.mode if item.mode != "unknown" else prev.mode,
                    source_url=item.source_url,
                    resource_uri=item.resource_uri or prev.resource_uri,
                )
        return list(deduped.values())

    async def collect_full_list(
        self,
        profile: UpstreamProfile,
        *,
        max_docs: int,
        warnings: list[str],
    ) -> tuple[str, list[DocSummary], bool]:
        """持续翻页收集全量文档，带游标环检测、空页守卫、页数硬顶与跨页去重。

        返回 ``(discovery_mode, items[:max_docs], truncated)``。
        """
        use_tool = profile.list_tool is not None
        mode = "upstream_list" if use_tool else "upstream_resources"

        deduped: dict[str, DocSummary] = {}
        cursor: str | None = None
        seen_cursors: set[str] = set()
        truncated = False

        for _ in range(MAX_LIST_PAGES):
            remaining = max_docs - len(deduped)
            # 多请求 1 条以精确探测是否还有未返回的文档
            page_limit = max(1, remaining + 1)
            if use_tool and profile.list_tool is not None:
                page, next_cursor = await self.list_page_via_tool(
                    profile.list_tool,
                    limit=page_limit,
                    cursor=cursor,
                    warnings=warnings,
                )
            else:
                page, next_cursor = await self.list_page_via_resources(
                    cursor=cursor,
                    warnings=warnings,
                )

            if not page and next_cursor:
                raise UpstreamProtocolError("上游分页返回空页却携带非空游标，已中止防死循环")

            for item in page:
                prev = deduped.get(item.doc_id)
                if prev is None:
                    deduped[item.doc_id] = item
                else:
                    deduped[item.doc_id] = DocSummary(
                        doc_id=item.doc_id,
                        title=item.title or prev.title,
                        updated_at=newer_timestamp(prev.updated_at, item.updated_at),
                        mode=item.mode if item.mode != "unknown" else prev.mode,
                        source_url=item.source_url,
                        resource_uri=item.resource_uri or prev.resource_uri,
                    )

            if len(deduped) > max_docs:
                truncated = True
                break
            if not next_cursor:
                break
            if next_cursor in seen_cursors:
                raise UpstreamProtocolError("上游分页游标发生循环重复，已中止")
            if len(deduped) == max_docs:
                truncated = True
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            raise UpstreamProtocolError(f"上游文档列表翻页超过最大上限（{MAX_LIST_PAGES} 页）")

        items = list(deduped.values())[:max_docs]
        if truncated:
            warnings.append(
                f"文档数达到本次上限 max_docs={max_docs}，列表已截断，本次不通过差集判定 missing"
            )
        return mode, items, truncated

    async def read_doc(
        self,
        profile: UpstreamProfile,
        doc_id: str,
        *,
        summary_hint: DocSummary | None = None,
        warnings: list[str] | None = None,
    ) -> FetchedDoc:
        """读取并标准化单篇 AFFiNE 文档，返回稳定内容/元数据指纹。"""
        warn_list = warnings if warnings is not None else []
        if profile.read_tool is not None:
            result = await self._call_tool_checked(
                profile.read_tool.name,
                {profile.read_tool.params["doc_id"]: doc_id},
            )
            return self._decode_read_tool_result(doc_id, result, summary_hint, warn_list)

        if profile.has_resources:
            uri = (
                (summary_hint.resource_uri if summary_hint else None)
                or profile.resource_uris.get(doc_id)
                or f"affine://workspace/{self._config.workspace_id}/docs/{doc_id}"
            )
            try:
                res = await self._client.read_resource(uri)
            except UpstreamJsonRpcError as exc:
                raise classify_upstream_error(
                    exc.message,
                    rpc_code=exc.code,
                    redactor=self._redactor,
                ) from None
            return self._decode_read_resource_result(doc_id, res, summary_hint, warn_list)

        raise UpstreamUnsupportedCapabilityError("上游 AFFiNE MCP 未提供文档读取工具或资源读取能力")

    def _decode_read_tool_result(
        self,
        doc_id: str,
        result: dict[str, Any],
        hint: DocSummary | None,
        warnings: list[str],
    ) -> FetchedDoc:
        """按 structuredContent → JSON 对象 → Frontmatter/纯 Markdown 优先级解码文档。"""
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return self._build_fetched_doc(doc_id, structured, hint, warnings)

        raw_text = _extract_text_blocks(result)
        stripped = raw_text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict) and any(
                k in parsed for k in ("markdown", "content", "body", "text", "title")
            ):
                return self._build_fetched_doc(doc_id, parsed, hint, warnings)

        fm, body = _parse_simple_frontmatter(raw_text)
        doc_dict: dict[str, Any] = dict(fm)
        doc_dict["markdown"] = body
        return self._build_fetched_doc(doc_id, doc_dict, hint, warnings)

    def _decode_read_resource_result(
        self,
        doc_id: str,
        result: dict[str, Any],
        hint: DocSummary | None,
        warnings: list[str],
    ) -> FetchedDoc:
        """解码上游 resources/read 返回的 contents 数组。"""
        contents = result.get("contents")
        if not isinstance(contents, list) or not contents:
            raise DocNotFoundError(f"资源 {doc_id} 未返回内容")
        first = contents[0]
        if not isinstance(first, dict) or not isinstance(first.get("text"), str):
            raise UpstreamProtocolError(f"资源 {doc_id} 内容不是文本格式")
        raw_text = first["text"]
        fm, body = _parse_simple_frontmatter(raw_text)
        doc_dict: dict[str, Any] = dict(fm)
        doc_dict["markdown"] = body
        return self._build_fetched_doc(doc_id, doc_dict, hint, warnings)

    def _build_fetched_doc(
        self,
        doc_id: str,
        raw: dict[str, Any],
        hint: DocSummary | None,
        warnings: list[str],
    ) -> FetchedDoc:
        """组装规范化 FetchedDoc 并计算稳定 content_sha256 / meta_sha256。"""
        raw_body = _extract_raw_body(raw)
        normalized = normalize_markdown(raw_body)
        title_raw = raw.get("title") or (hint.title if hint else None) or doc_id
        title = str(title_raw).strip() or doc_id
        mode = _coerce_mode(raw.get("mode"))
        if mode == "unknown" and hint is not None:
            mode = hint.mode
        tags = _coerce_tags(raw.get("tags"))

        updated_raw = raw.get("updated_at") or raw.get("updatedAt") or raw.get("updated")
        read_ts, invalid_ts = parse_upstream_timestamp(updated_raw)
        if invalid_ts:
            warnings.append(f"文档 {doc_id} 正文元数据的 updated_at 格式无效，已忽略")
        effective_ts = newer_timestamp(hint.updated_at if hint else None, read_ts)

        raw_url = raw.get("source_url") or raw.get("url") or (hint.source_url if hint else None)
        source_url = sanitize_source_url(
            raw_url if isinstance(raw_url, str) else None,
            base_url=self._config.affine_base_url,
            expected_origin=self._config.expected_origin,
            workspace_id=self._config.workspace_id,
            doc_id=doc_id,
        )
        return FetchedDoc(
            doc_id=doc_id,
            title=title,
            markdown=normalized,
            content_sha256=compute_content_sha256(normalized),
            meta_sha256=compute_meta_sha256(title, mode, tags),
            content_length=len(normalized),
            mode=mode,
            tags=tags,
            updated_at=effective_ts,
            source_url=source_url,
        )
