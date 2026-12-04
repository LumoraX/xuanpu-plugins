"""纯函数单向幂等引擎：正文规范化、稳定内容/元数据指纹、编辑冷静期与差异状态机。

本模块严禁任何网络或文件系统 IO；时间一律通过参数 ``now`` 注入，保证单测完全确定性。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

DiscoveryMode = Literal[
    "upstream_list",
    "upstream_resources",
    "explicit_ids",
    "search_query",
    "known_only",
]
DeferredReason = Literal["quiet_window_active", "settling_without_timestamp"]
ChangeKind = Literal["content", "metadata_only"]


def normalize_markdown(raw: str) -> str:
    """规范化 Markdown 正文：剥离 BOM、统一 LF、去除行尾空白、规范文末单换行。"""
    text = raw.removeprefix("\ufeff")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip(" \t") for line in text.split("\n")]
    joined = "\n".join(lines).rstrip("\n")
    if not joined:
        return ""
    return f"{joined}\n"


def compute_content_sha256(normalized_markdown: str) -> str:
    """计算规范化正文的 SHA-256 十六进制指纹。"""
    return hashlib.sha256(normalized_markdown.encode("utf-8")).hexdigest()


def compute_meta_sha256(title: str, mode: str, tags: Iterable[str]) -> str:
    """计算稳定元数据指纹（仅含 title/mode/tags，排除 fetched_at 等易变字段）。"""
    payload = {
        "title": title.strip(),
        "mode": mode,
        "tags": sorted({tag.strip() for tag in tags if tag.strip()}),
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def format_utc_iso(dt: datetime) -> str:
    """统一格式化为带 Z 后缀的 UTC ISO-8601 字符串。"""
    utc_dt = dt.astimezone(UTC).replace(microsecond=0)
    return utc_dt.isoformat().replace("+00:00", "Z")


def parse_iso_aware_timestamp(value: str) -> datetime:
    """严格解析带时区的 ISO-8601 时间字符串（用于校验调用方传入的 first_seen_at）。"""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("时间戳不能为空")
    if cleaned.endswith(("Z", "z")):
        cleaned = f"{cleaned[:-1]}+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("时间戳必须包含显式时区（如 Z 或 +08:00）")
    return dt.astimezone(UTC)


def parse_upstream_timestamp(value: Any) -> tuple[datetime | None, bool]:
    """容错解析上游返回的 updated_at；返回 (utc_dt, was_invalid)。

    支持带时区的 ISO-8601 字符串或正数 Unix 秒/毫秒时间戳；naive 字符串或非法值降级为 None
    并置 was_invalid=True，供调用方记入 warnings 后走无时间戳路径 C2。
    """
    if value is None or value == "":
        return None, False
    if isinstance(value, bool):
        return None, True
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None, True
        # 大于 1e11 视为毫秒级时间戳
        seconds = value / 1000.0 if value >= 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=UTC), False
        except (OverflowError, OSError, ValueError):
            return None, True
    if isinstance(value, str):
        try:
            return parse_iso_aware_timestamp(value), False
        except ValueError:
            return None, True
    return None, True


def newer_timestamp(first: datetime | None, second: datetime | None) -> datetime | None:
    """取两个可选 UTC 时间戳中较新者。"""
    if first is None:
        return second
    if second is None:
        return first
    return first if first >= second else second


@dataclass(frozen=True)
class KnownFingerprint:
    """调用方传入的单篇已知文档指纹（兼容纯哈希字符串与扩展对象）。"""

    content_sha256: str
    meta_sha256: str | None = None
    content_length: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """序列化为统一的 next_fingerprints 条目。"""
        return {
            "content_sha256": self.content_sha256,
            "meta_sha256": self.meta_sha256,
            "content_length": self.content_length,
        }


@dataclass(frozen=True)
class PendingEntry:
    """冷静期内的候选文档记录。"""

    sha256: str
    first_seen_at: datetime
    meta_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """序列化为 next_pending 条目。"""
        return {
            "sha256": self.sha256,
            "meta_sha256": self.meta_sha256,
            "first_seen_at": format_utc_iso(self.first_seen_at),
        }


@dataclass(frozen=True)
class FetchedDoc:
    """从上游成功拉取并规范化后的单篇文档快照。"""

    doc_id: str
    title: str
    markdown: str
    content_sha256: str
    meta_sha256: str
    content_length: int
    mode: str
    tags: tuple[str, ...]
    updated_at: datetime | None
    source_url: str


@dataclass(frozen=True)
class FetchFailure:
    """单篇文档读取失败记录。"""

    doc_id: str
    code: str
    message: str
    retryable: bool

    def to_dict(self) -> dict[str, Any]:
        """序列化为 errors[] 条目。"""
        return {
            "doc_id": self.doc_id,
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }


def _same_as_known(doc: FetchedDoc, old: KnownFingerprint) -> bool:
    """判断远端文档相对已知指纹是否完全无变化（正文 + 可选元数据）。"""
    if doc.content_sha256 != old.content_sha256:
        return False
    return old.meta_sha256 is None or doc.meta_sha256 == old.meta_sha256


def _same_as_pending(doc: FetchedDoc, prev: PendingEntry | None) -> bool:
    """判断远端文档相对上一轮冷静期候选是否一致。"""
    if prev is None or prev.sha256 != doc.content_sha256:
        return False
    return prev.meta_sha256 is None or prev.meta_sha256 == doc.meta_sha256


def _doc_created_payload(doc: FetchedDoc, *, include_content: bool) -> dict[str, Any]:
    """构造 created[] 条目。"""
    return {
        "doc_id": doc.doc_id,
        "title": doc.title,
        "content_sha256": doc.content_sha256,
        "meta_sha256": doc.meta_sha256,
        "content_length": doc.content_length,
        "mode": doc.mode,
        "tags": list(doc.tags),
        "updated_at": format_utc_iso(doc.updated_at) if doc.updated_at else None,
        "source_url": doc.source_url,
        "markdown": doc.markdown if include_content else None,
    }


def _doc_updated_payload(
    doc: FetchedDoc,
    old: KnownFingerprint,
    *,
    include_content: bool,
) -> dict[str, Any]:
    """构造 updated[] 条目，附带 change_kind 与 content_len_delta 信号。"""
    change_kind: ChangeKind = (
        "content" if doc.content_sha256 != old.content_sha256 else "metadata_only"
    )
    delta = None if old.content_length is None else doc.content_length - old.content_length
    return {
        "doc_id": doc.doc_id,
        "title": doc.title,
        "previous_sha256": old.content_sha256,
        "content_sha256": doc.content_sha256,
        "meta_sha256": doc.meta_sha256,
        "change_kind": change_kind,
        "content_len_delta": delta,
        "content_length": doc.content_length,
        "mode": doc.mode,
        "tags": list(doc.tags),
        "updated_at": format_utc_iso(doc.updated_at) if doc.updated_at else None,
        "source_url": doc.source_url,
        "markdown": doc.markdown if include_content else None,
    }


def _evaluate_quiet_window(
    doc: FetchedDoc,
    prev: PendingEntry | None,
    *,
    now: datetime,
    quiet_seconds: int,
) -> tuple[bool, dict[str, Any] | None, PendingEntry | None]:
    """评估单篇变更文档的编辑冷静期。

    返回 ``(ready_to_promote, deferred_entry, next_pending_entry)``：
    - 路径 C1（有效 updated_at）：带跨轮防陈旧时间戳守卫；
    - 路径 C2（无 updated_at 或触发 C1 守卫）：按候选签名连续稳定满 quiet_seconds 才晋升。
    """
    same_prev = _same_as_pending(doc, prev)
    updated_at = doc.updated_at

    use_c2 = updated_at is None
    if (
        updated_at is not None
        and prev is not None
        and (
            (not same_prev and updated_at <= prev.first_seen_at)
            or (same_prev and updated_at < prev.first_seen_at)
        )
    ):
        # 上游时间戳未随新编辑推进，或此前已退回 C2 记下了更新的 first_seen_at
        use_c2 = True

    if not use_c2 and updated_at is not None:
        elapsed = max(0.0, (now - updated_at).total_seconds())
        if elapsed < quiet_seconds:
            deferred = {
                "doc_id": doc.doc_id,
                "title": doc.title,
                "reason": "quiet_window_active",
                "updated_at": format_utc_iso(updated_at),
                "retry_after_seconds": max(1, math.ceil(quiet_seconds - elapsed)),
            }
            next_p = PendingEntry(
                sha256=doc.content_sha256,
                meta_sha256=doc.meta_sha256,
                first_seen_at=updated_at,
            )
            return False, deferred, next_p
        return True, None, None

    # 路径 C2：无有效时间戳或触发防陈旧时间戳守卫
    if not same_prev or prev is None:
        deferred = {
            "doc_id": doc.doc_id,
            "title": doc.title,
            "reason": "settling_without_timestamp",
            "updated_at": None,
            "retry_after_seconds": quiet_seconds,
        }
        next_p = PendingEntry(
            sha256=doc.content_sha256,
            meta_sha256=doc.meta_sha256,
            first_seen_at=now,
        )
        return False, deferred, next_p

    elapsed = max(0.0, (now - prev.first_seen_at).total_seconds())
    if elapsed < quiet_seconds:
        deferred = {
            "doc_id": doc.doc_id,
            "title": doc.title,
            "reason": "settling_without_timestamp",
            "updated_at": None,
            "retry_after_seconds": max(1, math.ceil(quiet_seconds - elapsed)),
        }
        # 写回规范化条目，自动补齐旧格式缺失的 meta_sha256
        next_p = PendingEntry(
            sha256=doc.content_sha256,
            meta_sha256=doc.meta_sha256,
            first_seen_at=prev.first_seen_at,
        )
        return False, deferred, next_p

    return True, None, None


def compute_diff_sync(
    *,
    workspace_id: str,
    discovery_mode: DiscoveryMode,
    truncated: bool,
    known: Mapping[str, KnownFingerprint],
    pending: Mapping[str, PendingEntry],
    fetched: Sequence[FetchedDoc],
    not_found_ids: Iterable[str],
    failures: Sequence[FetchFailure],
    complete_list_ids: frozenset[str] | None,
    min_quiet_seconds: int,
    include_content: bool,
    now: datetime,
    warnings: Sequence[str] = (),
) -> dict[str, Any]:
    """执行单向无状态幂等差异计算与编辑冷静期状态转移（纯函数）。

    Args:
        complete_list_ids: 仅当全量列举未截断（``truncated=False``）时传入上游完整 doc_id 集合，
            用于计算差集 ``missing`` 与清理孤儿 ``pending``；其余模式传 ``None``。
    """
    # 透传不变量：先从调用方传入状态初始化，未触及的文档原样保留
    next_hashes: dict[str, str] = {doc_id: fp.content_sha256 for doc_id, fp in known.items()}
    next_fingerprints: dict[str, dict[str, Any]] = {
        doc_id: fp.to_dict() for doc_id, fp in known.items()
    }
    next_pending: dict[str, dict[str, Any]] = {
        doc_id: entry.to_dict() for doc_id, entry in pending.items()
    }

    created: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    unchanged: list[str] = []
    deferred: list[dict[str, Any]] = []
    missing_set: set[str] = set()
    errors: list[dict[str, Any]] = [failure.to_dict() for failure in failures]

    for doc in fetched:
        old = known.get(doc.doc_id)
        # 情况 A：完全未变化
        if old is not None and _same_as_known(doc, old):
            unchanged.append(doc.doc_id)
            next_hashes[doc.doc_id] = doc.content_sha256
            next_fingerprints[doc.doc_id] = KnownFingerprint(
                content_sha256=doc.content_sha256,
                meta_sha256=doc.meta_sha256,
                content_length=doc.content_length,
            ).to_dict()
            next_pending.pop(doc.doc_id, None)
            continue

        # 情况 B / C：新建或有变更
        if min_quiet_seconds == 0:
            ready, deferred_item, next_p = True, None, None
        else:
            ready, deferred_item, next_p = _evaluate_quiet_window(
                doc,
                pending.get(doc.doc_id),
                now=now,
                quiet_seconds=min_quiet_seconds,
            )

        if not ready and deferred_item is not None and next_p is not None:
            deferred.append(deferred_item)
            next_pending[doc.doc_id] = next_p.to_dict()
            continue

        # 晋升为正式 created 或 updated
        if old is None:
            created.append(_doc_created_payload(doc, include_content=include_content))
        else:
            updated.append(_doc_updated_payload(doc, old, include_content=include_content))
        next_hashes[doc.doc_id] = doc.content_sha256
        next_fingerprints[doc.doc_id] = KnownFingerprint(
            content_sha256=doc.content_sha256,
            meta_sha256=doc.meta_sha256,
            content_length=doc.content_length,
        ).to_dict()
        next_pending.pop(doc.doc_id, None)

    # 情况 E1：显式 DOC_NOT_FOUND
    for doc_id in not_found_ids:
        if doc_id in known:
            missing_set.add(doc_id)
            next_hashes.pop(doc_id, None)
            next_fingerprints.pop(doc_id, None)
        # 无论是否已正式落盘，明确不存在的孤儿 pending 均清除
        next_pending.pop(doc_id, None)

    # 情况 E2：全量列表完整返回（未截断）时的集合差集缺失检测与孤儿 pending 清理
    if complete_list_ids is not None and not truncated:
        failed_ids = {f.doc_id for f in failures}
        for doc_id in known:
            if doc_id not in complete_list_ids and doc_id not in failed_ids:
                missing_set.add(doc_id)
                next_hashes.pop(doc_id, None)
                next_fingerprints.pop(doc_id, None)
                next_pending.pop(doc_id, None)
        for doc_id in list(next_pending):
            if doc_id not in complete_list_ids and doc_id not in failed_ids:
                next_pending.pop(doc_id, None)

    return {
        "workspace_id": workspace_id,
        "discovery_mode": discovery_mode,
        "truncated": truncated,
        "effective_min_quiet_seconds": min_quiet_seconds,
        "synced_at": format_utc_iso(now),
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "deferred": deferred,
        "missing": sorted(missing_set),
        "errors": errors,
        "next_hashes": next_hashes,
        "next_fingerprints": next_fingerprints,
        "next_pending": next_pending,
        "warnings": list(warnings),
    }
