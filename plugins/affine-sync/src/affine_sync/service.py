"""核心无状态同步服务编排：连接上游探测、并发受限读取与纯函数幂等计算。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import anyio

from affine_sync.discovery import AffineDiscoveryAdapter, DocSummary
from affine_sync.errors import (
    DocNotFoundError,
    PluginError,
    UpstreamAuthError,
    UpstreamListUnsupportedError,
    UpstreamUnsupportedCapabilityError,
)
from affine_sync.idempotency import (
    DiscoveryMode,
    FetchedDoc,
    FetchFailure,
    KnownFingerprint,
    PendingEntry,
    compute_diff_sync,
    format_utc_iso,
)
from affine_sync.redaction import Redactor

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from affine_sync.config import AffineSyncConfig
    from affine_sync.upstream_mcp import UpstreamMcpClient

type Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    """默认 UTC 时钟。"""
    return datetime.now(UTC)


class AffineSyncService:
    """实现 affine_capabilities / affine_list_docs / affine_read_doc / affine_diff_sync。"""

    def __init__(
        self,
        config: AffineSyncConfig,
        client: UpstreamMcpClient,
        *,
        redactor: Redactor | None = None,
        clock: Clock = _utc_now,
    ) -> None:
        """注入配置、上游客户端、脱敏器与时钟（时钟可注入以便单测确定性推进）。"""
        self._config = config
        self._client = client
        self._redactor = redactor or Redactor((config.affine_token.get_secret_value(),))
        self._clock = clock
        self._discovery = AffineDiscoveryAdapter(config, client, redactor=self._redactor)

    @property
    def config(self) -> AffineSyncConfig:
        """当前生效配置。"""
        return self._config

    @property
    def redactor(self) -> Redactor:
        """当前脱敏器。"""
        return self._redactor

    async def capabilities(self) -> dict[str, Any]:
        """探测上游 AFFiNE MCP 连通性与能力画像；故障时返回 connected=false 诊断结构。"""
        base_payload: dict[str, Any] = {
            "workspace_id": self._config.workspace_id,
            "upstream_origin": self._config.upstream_origin_str,
            "effective_settings": self._config.effective_settings_dict(),
        }
        try:
            profile = await self._discovery.probe(force=True)
        except PluginError as exc:
            self._discovery.invalidate_cache()
            return {
                **base_payload,
                "connected": False,
                "upstream_protocol_version": None,
                "upstream_tools": [],
                "upstream_has_resources": False,
                "supports_full_list": False,
                "available_discovery_modes": [],
                "error": exc.to_payload(self._redactor),
            }
        return {
            **base_payload,
            "connected": True,
            "upstream_protocol_version": profile.protocol_version,
            "upstream_tools": list(profile.tool_names),
            "upstream_has_resources": profile.has_resources,
            "supports_full_list": profile.supports_full_list,
            "available_discovery_modes": profile.available_discovery_modes,
            "error": None,
        }

    async def list_docs(
        self,
        *,
        query: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """按路由规则发现文档清单；上游不支持全量列举且未传 query 时显式报错。"""
        profile = await self._discovery.probe()
        warnings: list[str] = []

        if query is not None and query.strip():
            if profile.search_tool is None:
                raise UpstreamUnsupportedCapabilityError("上游 AFFiNE MCP 未暴露文档检索工具")
            items = await self._discovery.search_via_tool(
                profile.search_tool,
                query=query.strip(),
                limit=limit,
                warnings=warnings,
            )
            mode = "search_query"
            next_cursor: str | None = None
        elif profile.list_tool is not None:
            items, next_cursor = await self._discovery.list_page_via_tool(
                profile.list_tool,
                limit=limit,
                cursor=cursor,
                warnings=warnings,
            )
            mode = "upstream_list"
        elif profile.has_resources:
            items, next_cursor = await self._discovery.list_page_via_resources(
                cursor=cursor,
                warnings=warnings,
            )
            items = items[:limit]
            mode = "upstream_resources"
        else:
            raise UpstreamListUnsupportedError(
                "上游 AFFiNE MCP 未暴露全量文档列举工具或资源；"
                "请传入 query 检索词，或在 affine_diff_sync 中传入 doc_ids / known_hashes",
                details={"available_discovery_modes": profile.available_discovery_modes},
            )

        return {
            "discovery_mode": mode,
            "items": [
                {
                    "doc_id": item.doc_id,
                    "title": item.title,
                    "updated_at": format_utc_iso(item.updated_at) if item.updated_at else None,
                    "mode": item.mode,
                    "source_url": item.source_url,
                }
                for item in items
            ],
            "next_cursor": next_cursor,
            "warnings": self._redactor.redact_value(warnings),
        }

    async def read_doc(self, doc_id: str) -> dict[str, Any]:
        """读取单篇文档并返回规范化正文与稳定指纹。"""
        profile = await self._discovery.probe()
        warnings: list[str] = []
        doc = await self._discovery.read_doc(profile, doc_id, warnings=warnings)
        return {
            "doc_id": doc.doc_id,
            "title": doc.title,
            "markdown": doc.markdown,
            "content_sha256": doc.content_sha256,
            "meta_sha256": doc.meta_sha256,
            "content_length": doc.content_length,
            "mode": doc.mode,
            "tags": list(doc.tags),
            "updated_at": format_utc_iso(doc.updated_at) if doc.updated_at else None,
            "source_url": doc.source_url,
            "fetched_at": format_utc_iso(self._clock()),
            "warnings": self._redactor.redact_value(warnings),
        }

    async def diff_sync(
        self,
        *,
        known: Mapping[str, KnownFingerprint],
        pending: Mapping[str, PendingEntry],
        doc_ids: Sequence[str] | None = None,
        query: str | None = None,
        min_quiet_seconds: int | None = None,
        include_content: bool = True,
        max_docs: int | None = None,
    ) -> dict[str, Any]:
        """执行一次无状态、单向、带冷静期防抖的幂等增量差异比对。"""
        effective_quiet = (
            self._config.min_quiet_seconds if min_quiet_seconds is None else min_quiet_seconds
        )
        effective_max_docs = self._config.max_docs if max_docs is None else max_docs

        profile = await self._discovery.probe()
        if profile.read_tool is None and not profile.has_resources:
            raise UpstreamUnsupportedCapabilityError(
                "上游 AFFiNE MCP 未提供文档读取能力，无法执行同步"
            )

        warnings: list[str] = []
        target_ids: list[str]
        hints: dict[str, DocSummary] = {}
        truncated = False
        complete_list_ids: frozenset[str] | None = None
        discovery_mode: DiscoveryMode

        if doc_ids is not None:
            discovery_mode = "explicit_ids"
            target_ids = list(dict.fromkeys(doc_ids))
        elif query is not None and query.strip():
            if profile.search_tool is None:
                raise UpstreamUnsupportedCapabilityError("上游 AFFiNE MCP 未暴露文档检索工具")
            discovery_mode = "search_query"
            found = await self._discovery.search_via_tool(
                profile.search_tool,
                query=query.strip(),
                limit=effective_max_docs + 1,
                warnings=warnings,
            )
            if len(found) > effective_max_docs:
                truncated = True
                found = found[:effective_max_docs]
                warnings.append(
                    f"搜索结果超过 max_docs={effective_max_docs}，"
                    f"本次仅同步前 {effective_max_docs} 篇"
                )
            target_ids = [item.doc_id for item in found]
            hints = {item.doc_id: item for item in found}
        elif profile.supports_full_list:
            raw_mode, listed, truncated = await self._discovery.collect_full_list(
                profile,
                max_docs=effective_max_docs,
                warnings=warnings,
            )
            discovery_mode = cast("DiscoveryMode", raw_mode)
            target_ids = [item.doc_id for item in listed]
            hints = {item.doc_id: item for item in listed}
            if not truncated:
                complete_list_ids = frozenset(target_ids)
        elif known:
            discovery_mode = "known_only"
            all_known_ids = sorted(known.keys())
            if len(all_known_ids) > effective_max_docs:
                truncated = True
                target_ids = all_known_ids[:effective_max_docs]
                warnings.append(
                    f"已知文档数超过 max_docs={effective_max_docs}，"
                    f"本次仅复检前 {effective_max_docs} 篇"
                )
            else:
                target_ids = all_known_ids
            warnings.append(
                "上游 AFFiNE MCP 不支持全量文档列举，"
                "本次仅复检 known_hashes 中已知文档，无法自动发现新文档"
            )
        else:
            raise UpstreamListUnsupportedError(
                "上游 AFFiNE MCP 不支持全量文档列举且 known_hashes 为空；请提供 doc_ids 或 query",
                details={"available_discovery_modes": profile.available_discovery_modes},
            )

        # 受限并发拉取目标文档；若遇到全局鉴权失败立即中止整批，其余单篇错误隔离收集
        fetched_by_id: dict[str, FetchedDoc] = {}
        not_found_set: set[str] = set()
        failures_by_id: dict[str, FetchFailure] = {}
        auth_error: UpstreamAuthError | None = None
        semaphore = anyio.Semaphore(self._config.concurrency)

        async def _fetch_one(target_id: str) -> None:
            nonlocal auth_error
            async with semaphore:
                if auth_error is not None:
                    return
                local_warnings: list[str] = []
                try:
                    doc = await self._discovery.read_doc(
                        profile,
                        target_id,
                        summary_hint=hints.get(target_id),
                        warnings=local_warnings,
                    )
                    fetched_by_id[target_id] = doc
                    warnings.extend(local_warnings)
                except UpstreamAuthError as exc:
                    auth_error = exc
                except DocNotFoundError:
                    not_found_set.add(target_id)
                except PluginError as exc:
                    payload = exc.to_payload(self._redactor)
                    failures_by_id[target_id] = FetchFailure(
                        doc_id=target_id,
                        code=str(payload["code"]),
                        message=str(payload["message"]),
                        retryable=bool(payload["retryable"]),
                    )

        async with anyio.create_task_group() as tg:
            for tid in target_ids:
                tg.start_soon(_fetch_one, tid)

        if auth_error is not None:
            raise auth_error

        # 按原始目标顺序排列，保证输出完全确定性
        fetched_ordered = [fetched_by_id[tid] for tid in target_ids if tid in fetched_by_id]
        failures_ordered = [failures_by_id[tid] for tid in target_ids if tid in failures_by_id]
        redacted_warnings = self._redactor.redact_value(list(dict.fromkeys(warnings)))

        return compute_diff_sync(
            workspace_id=self._config.workspace_id,
            discovery_mode=discovery_mode,
            truncated=truncated,
            known=known,
            pending=pending,
            fetched=fetched_ordered,
            not_found_ids=sorted(not_found_set),
            failures=failures_ordered,
            complete_list_ids=complete_list_ids,
            min_quiet_seconds=effective_quiet,
            include_content=include_content,
            now=self._clock(),
            warnings=redacted_warnings,
        )
