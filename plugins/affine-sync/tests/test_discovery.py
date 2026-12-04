"""上游动态探测、5 种发现模式、SSE 解析、并发 404 单飞重握手与异常隔离测试。"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from pydantic import SecretStr

from affine_sync.config import AffineSyncConfig
from affine_sync.errors import (
    UpstreamAuthError,
    UpstreamListUnsupportedError,
    UpstreamProtocolError,
    UpstreamUnsupportedCapabilityError,
)
from affine_sync.idempotency import KnownFingerprint
from affine_sync.service import AffineSyncService
from affine_sync.upstream_mcp import UpstreamMcpClient
from tests.fake_affine_mcp import FakeAffineMcpState, FakeDoc, create_fake_affine_app


def _make_config(
    token: str = "aff_mcp_v1.test-secret-token-1234", *, concurrency: int = 4
) -> AffineSyncConfig:
    return AffineSyncConfig(
        affine_base_url="https://affine.example.com",
        workspace_id="ws_test",
        affine_token=SecretStr(token),
        min_quiet_seconds=0,
        concurrency=concurrency,
    )


async def test_multi_page_full_list_dedup_truncation_and_missing() -> None:
    """多页翻页、跨页去重、截断防误删以及全量完成后的 missing 判定。"""
    state = FakeAffineMcpState(mode="full_list", page_size=2)
    state.duplicate_across_pages = True
    for i in range(1, 5):
        state.add_doc(FakeDoc(doc_id=f"d{i}", title=f"Doc {i}", markdown=f"# Doc {i}"))

    app = create_fake_affine_app(state)
    cfg = _make_config()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as hc:
        svc = AffineSyncService(cfg, UpstreamMcpClient(cfg, http_client=hc))

        # max_docs=3 触发截断：不把 d_known_old 误判为 missing，且保留其指纹
        r_trunc = await svc.diff_sync(
            known={"d_known_old": KnownFingerprint("old_hash")},
            pending={},
            max_docs=3,
        )
        assert r_trunc["discovery_mode"] == "upstream_list"
        assert r_trunc["truncated"] is True
        assert len(r_trunc["created"]) == 3
        assert r_trunc["missing"] == []
        assert r_trunc["next_hashes"]["d_known_old"] == "old_hash"

        # max_docs=10 全量不截断：d_known_old 正式进入 missing 并从 next_hashes 移除
        r_full = await svc.diff_sync(
            known={"d_known_old": KnownFingerprint("old_hash")},
            pending={},
            max_docs=10,
        )
        assert r_full["truncated"] is False
        assert len(r_full["created"]) == 4
        assert r_full["missing"] == ["d_known_old"]
        assert "d_known_old" not in r_full["next_hashes"]


async def test_resources_mode_and_sse_streaming() -> None:
    """验证 resources/list + resources/read 发现模式及 SSE 响应流（含注释与交错通知）。"""
    state = FakeAffineMcpState(mode="resources", response_format="sse", page_size=1)
    state.add_doc(FakeDoc(doc_id="r1", title="Res 1", markdown="Body 1"))
    state.add_doc(FakeDoc(doc_id="r2", title="Res 2", markdown="Body 2"))

    app = create_fake_affine_app(state)
    cfg = _make_config()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as hc:
        svc = AffineSyncService(cfg, UpstreamMcpClient(cfg, http_client=hc))
        caps = await svc.capabilities()
        assert caps["connected"] is True
        assert caps["upstream_has_resources"] is True
        assert caps["supports_full_list"] is True

        res = await svc.diff_sync(known={}, pending={})
        assert res["discovery_mode"] == "upstream_resources"
        assert [d["doc_id"] for d in res["created"]] == ["r1", "r2"]


async def test_search_only_mode_degrades_explicitly_and_supports_known_only_and_query() -> None:
    """仅检索+读取上游：空范围显式报 UPSTREAM_LIST_UNSUPPORTED；支持 known_only 与 search_query。"""
    state = FakeAffineMcpState(mode="search_only")
    state.add_doc(
        FakeDoc(doc_id="s1", title="Roadmap", markdown="Q4 alpha", wire_format="json_text")
    )
    state.add_doc(
        FakeDoc(doc_id="s2", title="Notes", markdown="beta notes", wire_format="frontmatter")
    )

    app = create_fake_affine_app(state)
    cfg = _make_config()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as hc:
        svc = AffineSyncService(cfg, UpstreamMcpClient(cfg, http_client=hc))

        with pytest.raises(UpstreamListUnsupportedError):
            await svc.list_docs()
        with pytest.raises(UpstreamListUnsupportedError):
            await svc.diff_sync(known={}, pending={})

        # search_query 只同步命中文档，并透传未触及的 known_hashes
        r_q = await svc.diff_sync(
            known={"untouched": KnownFingerprint("keep_me")},
            pending={},
            query="Roadmap",
        )
        assert r_q["discovery_mode"] == "search_query"
        assert [d["doc_id"] for d in r_q["created"]] == ["s1"]
        assert r_q["next_hashes"]["untouched"] == "keep_me"

        # known_only 复检已知文档并给出无法发现新文档的警告
        r_known = await svc.diff_sync(
            known={"s2": KnownFingerprint("stale_hash"), "gone": KnownFingerprint("gone_hash")},
            pending={},
        )
        assert r_known["discovery_mode"] == "known_only"
        assert [d["doc_id"] for d in r_known["updated"]] == ["s2"]
        assert r_known["missing"] == ["gone"]
        assert any("不支持全量文档列举" in w for w in r_known["warnings"])


async def test_no_read_capability_raises_unsupported() -> None:
    """上游无任何读取能力时显式报 UPSTREAM_UNSUPPORTED_CAPABILITY。"""
    state = FakeAffineMcpState(mode="no_read")
    app = create_fake_affine_app(state)
    cfg = _make_config()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as hc:
        svc = AffineSyncService(cfg, UpstreamMcpClient(cfg, http_client=hc))
        with pytest.raises(UpstreamUnsupportedCapabilityError):
            await svc.diff_sync(known={}, pending={}, doc_ids=["d1"])


async def test_pagination_cycle_empty_page_and_non_json_list_raise_protocol_error() -> None:
    """游标死循环、空页带游标、非 JSON 自然语言列表一律报 UPSTREAM_PROTOCOL_ERROR。"""
    cfg = _make_config()

    for attr in ("cursor_cycle", "empty_page_with_cursor", "non_json_list"):
        state = FakeAffineMcpState(mode="full_list", page_size=1)
        state.add_doc(FakeDoc(doc_id="d1", title="D1", markdown="m1"))
        state.add_doc(FakeDoc(doc_id="d2", title="D2", markdown="m2"))
        setattr(state, attr, True)
        app = create_fake_affine_app(state)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as hc:
            svc = AffineSyncService(cfg, UpstreamMcpClient(cfg, http_client=hc))
            with pytest.raises(UpstreamProtocolError):
                await svc.diff_sync(known={}, pending={})


async def test_concurrent_session_404_triggers_single_flight_rehandshake() -> None:
    """4 路并发同时撞到过期 Mcp-Session-Id 404 时，只重握手 1 次且 4 篇文档全部读成功。"""
    state = FakeAffineMcpState(mode="full_list")
    for i in range(1, 5):
        state.add_doc(FakeDoc(doc_id=f"c{i}", title=f"C{i}", markdown=f"body {i}"))

    app = create_fake_affine_app(state)
    cfg = _make_config(concurrency=4)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as hc:
        client = UpstreamMcpClient(cfg, http_client=hc)
        svc = AffineSyncService(cfg, client)
        await svc.capabilities()
        assert state.initialize_count == 1

        # 令当前会话失效，并发拉取 4 篇文档
        state.expire_session()
        res = await svc.diff_sync(known={}, pending={}, doc_ids=["c1", "c2", "c3", "c4"])
        assert len(res["created"]) == 4
        assert res["errors"] == []
        assert res["missing"] == []
        # 单飞锁保证仅增加 1 次重握手（总计 2 次）
        assert state.initialize_count == 2


async def test_upstream_is_error_classification_and_streaming_size_cap() -> None:
    """精确区分 isError 的 NotFound / Auth / 通用错误，并验证流式体积上限不误删旧文档。"""
    state = FakeAffineMcpState(mode="full_list")
    for doc_id in ("ok", "nf", "err", "big", "auth_err"):
        state.add_doc(FakeDoc(doc_id=doc_id, title=doc_id, markdown="content"))
    state.fail_docs["nf"] = "is_error_not_found"
    state.fail_docs["err"] = "is_error_generic"
    state.fail_docs["big"] = "oversize"
    state.oversize_bytes = 2048

    app = create_fake_affine_app(state)
    cfg = _make_config()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as hc:
        client = UpstreamMcpClient(cfg, http_client=hc, max_response_bytes=1024)
        svc = AffineSyncService(cfg, client, clock=lambda: datetime(2026, 12, 4, 12, 0, tzinfo=UTC))

        known = {
            "nf": KnownFingerprint("h_nf"),
            "err": KnownFingerprint("h_err"),
            "big": KnownFingerprint("h_big"),
        }
        res = await svc.diff_sync(known=known, pending={}, doc_ids=["ok", "nf", "err", "big"])
        assert [d["doc_id"] for d in res["created"]] == ["ok"]
        assert res["missing"] == ["nf"]
        err_by_id = {e["doc_id"]: e["code"] for e in res["errors"]}
        assert err_by_id == {"err": "UPSTREAM_UNAVAILABLE", "big": "DOC_TOO_LARGE"}
        # 失败的文档原指纹完整保留，绝不进 missing
        assert res["next_hashes"]["err"] == "h_err"
        assert res["next_hashes"]["big"] == "h_big"

        # 鉴权错误必须中止整批，不产出部分 missing
        state.fail_docs["auth_err"] = "is_error_auth"
        with pytest.raises(UpstreamAuthError):
            await svc.diff_sync(known=known, pending={}, doc_ids=["ok", "auth_err"])
