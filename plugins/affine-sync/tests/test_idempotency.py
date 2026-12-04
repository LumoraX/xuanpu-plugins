"""纯函数规范化、内容指纹、透传不变量与编辑冷静期状态机全边界测试。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from affine_sync.idempotency import (
    FetchedDoc,
    FetchFailure,
    KnownFingerprint,
    PendingEntry,
    compute_content_sha256,
    compute_diff_sync,
    compute_meta_sha256,
    normalize_markdown,
    parse_iso_aware_timestamp,
    parse_upstream_timestamp,
)


def _make_doc(
    doc_id: str,
    body: str,
    *,
    title: str = "Doc",
    mode: str = "page",
    tags: tuple[str, ...] = (),
    updated_at: datetime | None = None,
) -> FetchedDoc:
    norm = normalize_markdown(body)
    return FetchedDoc(
        doc_id=doc_id,
        title=title,
        markdown=norm,
        content_sha256=compute_content_sha256(norm),
        meta_sha256=compute_meta_sha256(title, mode, tags),
        content_length=len(norm),
        mode=mode,
        tags=tags,
        updated_at=updated_at,
        source_url=f"https://app.affine.pro/workspace/ws/{doc_id}",
    )


def test_normalize_markdown_eliminates_bom_crlf_and_trailing_spaces() -> None:
    """BOM、CRLF/CR 与行尾空格差异规范化后产生完全一致的内容哈希。"""
    a = "\ufeff# Title  \r\nLine 1\t \rLine 2   \r\n\r\n"
    b = "# Title\nLine 1\nLine 2\n"
    assert normalize_markdown(a) == normalize_markdown(b) == "# Title\nLine 1\nLine 2\n"
    assert compute_content_sha256(normalize_markdown(a)) == compute_content_sha256(
        normalize_markdown(b)
    )
    assert normalize_markdown("  \r\n\t ") == ""


def test_timestamp_parsing_degrades_naive_and_invalid_safely() -> None:
    """有效 ISO/epoch 秒与毫秒正常转 UTC，naive 或非法字符串安全降级为 None 并标记无效。"""
    dt_iso, bad = parse_upstream_timestamp("2026-12-04T15:00:00+08:00")
    assert not bad and dt_iso == datetime(2026, 12, 4, 7, 0, 0, tzinfo=UTC)

    dt_ms, bad_ms = parse_upstream_timestamp(1764831600000)
    assert not bad_ms and dt_ms is not None and dt_ms.tzinfo == UTC

    dt_naive, bad_naive = parse_upstream_timestamp("2026-12-04T15:00:00")
    assert bad_naive and dt_naive is None


def test_strict_idempotency_and_extended_metadata_only_roundtrip() -> None:
    """连续两轮同步幂等，回传 next_fingerprints 可精准识别 metadata_only 与 content_len_delta。"""
    now = datetime(2026, 12, 4, 8, 0, 0, tzinfo=UTC)
    doc_v1 = _make_doc("d1", "# Hello\nBody", title="V1", tags=("a",))

    r1 = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known={},
        pending={},
        fetched=[doc_v1],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=0,
        include_content=True,
        now=now,
    )
    assert [d["doc_id"] for d in r1["created"]] == ["d1"]
    assert r1["unchanged"] == []

    # 第 2 轮：无改动 → unchanged，next_hashes / next_fingerprints 恒定
    known_v1 = {k: KnownFingerprint(**v) for k, v in r1["next_fingerprints"].items()}
    r2 = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known=known_v1,
        pending={},
        fetched=[doc_v1],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=0,
        include_content=True,
        now=now + timedelta(minutes=5),
    )
    assert r2["created"] == []
    assert r2["updated"] == []
    assert r2["unchanged"] == ["d1"]
    assert r2["next_hashes"] == r1["next_hashes"]
    assert r2["next_fingerprints"] == r1["next_fingerprints"]

    # 第 3 轮：仅改标题/标签 → metadata_only + content_len_delta == 0
    doc_meta = _make_doc("d1", "# Hello\nBody", title="V1 Renamed", tags=("a", "b"))
    r3 = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known=known_v1,
        pending={},
        fetched=[doc_meta],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=0,
        include_content=False,
        now=now + timedelta(minutes=10),
    )
    assert len(r3["updated"]) == 1
    assert r3["updated"][0]["change_kind"] == "metadata_only"
    assert r3["updated"][0]["content_len_delta"] == 0
    assert r3["updated"][0]["markdown"] is None

    # 第 4 轮：改正文 → content + 精确字节差
    doc_body = _make_doc("d1", "# Hello\nBody + extra", title="V1 Renamed", tags=("a", "b"))
    known_v3 = {k: KnownFingerprint(**v) for k, v in r3["next_fingerprints"].items()}
    r4 = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known=known_v3,
        pending={},
        fetched=[doc_body],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=0,
        include_content=True,
        now=now + timedelta(minutes=15),
    )
    assert r4["updated"][0]["change_kind"] == "content"
    assert r4["updated"][0]["content_len_delta"] == len(" + extra")


def test_quiet_window_c1_three_poll_stale_timestamp_guard() -> None:
    """路径 C1 防陈旧时间戳守卫的完整 3+1 轮验证：退回 C2 后不会在下一轮提前晋升。"""
    t_stale = datetime(2026, 12, 4, 7, 8, 30, tzinfo=UTC)
    quiet = 300

    # Poll 1 (07:10:00): H1, updated_at=07:08:30 (90s < 300s) -> C1 deferred
    d_h1 = _make_doc("d1", "draft 1", updated_at=t_stale)
    p1 = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known={},
        pending={},
        fetched=[d_h1],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=quiet,
        include_content=True,
        now=datetime(2026, 12, 4, 7, 10, 0, tzinfo=UTC),
    )
    assert p1["created"] == []
    assert len(p1["deferred"]) == 1
    assert p1["deferred"][0]["reason"] == "quiet_window_active"
    assert "d1" not in p1["next_hashes"]

    # Poll 2 (07:12:00): 编辑为 H2 但上游仍报陈旧 updated_at -> 退回 C2 并记 first_seen_at=07:12:00
    d_h2 = _make_doc("d1", "draft 2 edited", updated_at=t_stale)
    pending_1 = {
        k: PendingEntry(
            sha256=v["sha256"],
            meta_sha256=v["meta_sha256"],
            first_seen_at=parse_iso_aware_timestamp(v["first_seen_at"]),
        )
        for k, v in p1["next_pending"].items()
    }
    p2 = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known={},
        pending=pending_1,
        fetched=[d_h2],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=quiet,
        include_content=True,
        now=datetime(2026, 12, 4, 7, 12, 0, tzinfo=UTC),
    )
    assert p2["created"] == []
    assert p2["deferred"][0]["reason"] == "settling_without_timestamp"
    assert p2["next_pending"]["d1"]["first_seen_at"] == "2026-12-04T07:12:00Z"

    # Poll 3 (07:14:00, 距 H2 仅 120s): 必须继续停留 deferred，绝不提前晋升
    pending_2 = {
        k: PendingEntry(
            sha256=v["sha256"],
            meta_sha256=v["meta_sha256"],
            first_seen_at=parse_iso_aware_timestamp(v["first_seen_at"]),
        )
        for k, v in p2["next_pending"].items()
    }
    p3 = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known={},
        pending=pending_2,
        fetched=[d_h2],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=quiet,
        include_content=True,
        now=datetime(2026, 12, 4, 7, 14, 0, tzinfo=UTC),
    )
    assert p3["created"] == []
    assert p3["deferred"][0]["reason"] == "settling_without_timestamp"
    assert p3["deferred"][0]["retry_after_seconds"] == 180

    # Poll 4 (07:17:00, 距 07:12:00 满 300s): 正式晋升 created 并清除 next_pending
    pending_3 = {
        k: PendingEntry(
            sha256=v["sha256"],
            meta_sha256=v["meta_sha256"],
            first_seen_at=parse_iso_aware_timestamp(v["first_seen_at"]),
        )
        for k, v in p3["next_pending"].items()
    }
    p4 = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known={},
        pending=pending_3,
        fetched=[d_h2],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=quiet,
        include_content=True,
        now=datetime(2026, 12, 4, 7, 17, 0, tzinfo=UTC),
    )
    assert [d["doc_id"] for d in p4["created"]] == ["d1"]
    assert p4["deferred"] == []
    assert p4["next_pending"] == {}


def test_quiet_window_c2_metadata_reset_negative_skew_and_orphan_pruning() -> None:
    """路径 C2 元数据变更重置计时、负时钟偏移钳位、以及未落盘草稿删除时清理孤儿 pending。"""
    t0 = datetime(2026, 12, 4, 9, 0, 0, tzinfo=UTC)
    doc_a = _make_doc("d1", "same body", title="T1", updated_at=None)

    # 首轮进入 C2 冷静期；再测试未来时钟偏移（first_seen_at > now）不会报错
    future_pending = {
        "d1": PendingEntry(
            sha256=doc_a.content_sha256, meta_sha256=None, first_seen_at=t0 + timedelta(seconds=60)
        )
    }
    res_skew = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known={},
        pending=future_pending,
        fetched=[doc_a],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=300,
        include_content=True,
        now=t0,
    )
    assert res_skew["deferred"][0]["retry_after_seconds"] == 300
    # 自动补齐旧 pending 缺失的 meta_sha256
    assert res_skew["next_pending"]["d1"]["meta_sha256"] == doc_a.meta_sha256

    # 改标题（仅元数据变）→ 重置 first_seen_at 为 now
    doc_b = _make_doc("d1", "same body", title="T2", updated_at=None)
    p_meta = {
        "d1": PendingEntry(
            sha256=doc_a.content_sha256,
            meta_sha256=doc_a.meta_sha256,
            first_seen_at=t0,
        )
    }
    res_meta = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known={},
        pending=p_meta,
        fetched=[doc_b],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset({"d1"}),
        min_quiet_seconds=300,
        include_content=True,
        now=t0 + timedelta(seconds=290),
    )
    assert res_meta["created"] == []
    assert res_meta["next_pending"]["d1"]["first_seen_at"] == "2026-12-04T09:04:50Z"

    # 草稿 d_orphan 仅在 pending 中、全量列表里已消失 → 从 next_pending 清除但不进 missing
    res_orphan = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="upstream_list",
        truncated=False,
        known={},
        pending={"d_orphan": PendingEntry(sha256="abc", first_seen_at=t0)},
        fetched=[],
        not_found_ids=[],
        failures=[],
        complete_list_ids=frozenset(),
        min_quiet_seconds=300,
        include_content=True,
        now=t0 + timedelta(minutes=10),
    )
    assert res_orphan["missing"] == []
    assert res_orphan["next_pending"] == {}


def test_carry_forward_invariant_and_error_isolation() -> None:
    """截断/局部同步保留未触及已知指纹；单篇失败进 errors[] 且不误判为 missing。"""
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    known = {
        "d_untouched": KnownFingerprint(
            content_sha256="hash_keep", meta_sha256="m_keep", content_length=10
        ),
        "d_flaky": KnownFingerprint(
            content_sha256="hash_flaky", meta_sha256="m_flaky", content_length=20
        ),
    }
    res = compute_diff_sync(
        workspace_id="ws",
        discovery_mode="explicit_ids",
        truncated=False,
        known=known,
        pending={"p_untouched": PendingEntry(sha256="p_hash", first_seen_at=t0)},
        fetched=[],
        not_found_ids=[],
        failures=[
            FetchFailure(
                doc_id="d_flaky", code="UPSTREAM_UNAVAILABLE", message="timeout", retryable=True
            )
        ],
        complete_list_ids=None,
        min_quiet_seconds=0,
        include_content=True,
        now=t0,
    )
    assert res["missing"] == []
    assert res["next_hashes"]["d_untouched"] == "hash_keep"
    assert res["next_hashes"]["d_flaky"] == "hash_flaky"
    assert res["next_fingerprints"]["d_untouched"]["meta_sha256"] == "m_keep"
    assert "p_untouched" in res["next_pending"]
    assert len(res["errors"]) == 1
