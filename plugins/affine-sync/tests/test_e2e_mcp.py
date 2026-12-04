"""端到端 MCP 测试：Streamable HTTP 全链路、stdio 子进程握手、配置优先级与参数校验。"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from affine_sync.config import AffineSyncConfig, HttpServerConfig
from affine_sync.mcp_server import AffineMcpServer
from affine_sync.service import AffineSyncService
from affine_sync.transports.http import create_http_app
from affine_sync.transports.stdio import run_stdio_streams
from affine_sync.upstream_mcp import UpstreamMcpClient
from tests.fake_affine_mcp import FakeAffineMcpState, FakeDoc, create_fake_affine_app

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


async def test_e2e_streamable_http_full_sync_and_quiet_override() -> None:
    """Streamable HTTP 端到端：握手、列工具、探活、多轮 diff_sync 与冷静期覆盖。"""
    current_time = [datetime(2026, 12, 4, 8, 0, 0, tzinfo=UTC)]
    state = FakeAffineMcpState(mode="full_list")
    state.add_doc(
        FakeDoc(
            doc_id="doc_1",
            title="产品方案",
            markdown="# 产品方案\n初稿",
            updated_at="2026-12-04T07:59:00Z",
        )
    )

    upstream_app = create_fake_affine_app(state)
    cfg = AffineSyncConfig(
        affine_base_url="https://affine.example.com",
        workspace_id="ws_test",
        affine_token=SecretStr(state.expected_token),
        min_quiet_seconds=300,
    )
    http_cfg = HttpServerConfig(
        host="127.0.0.1",
        port=8765,
        access_token=SecretStr("e2e-access-token"),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream_app), trust_env=False
    ) as u_hc:
        svc = AffineSyncService(
            cfg, UpstreamMcpClient(cfg, http_client=u_hc), clock=lambda: current_time[0]
        )
        plugin_app = create_http_app(AffineMcpServer(svc), http_cfg)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=plugin_app),
            base_url="http://testserver",
        ) as c:
            headers = {"Authorization": "Bearer e2e-access-token"}

            # 1. initialize + notifications/initialized
            r_init = await c.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
                },
            )
            assert r_init.status_code == 200
            assert r_init.headers["mcp-protocol-version"] == "2025-03-26"

            r_notif = await c.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            )
            assert r_notif.status_code == 202

            # 2. tools/list 列出 4 个只读工具
            r_tools = await c.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            tools = r_tools.json()["result"]["tools"]
            assert [t["name"] for t in tools] == [
                "affine_capabilities",
                "affine_list_docs",
                "affine_read_doc",
                "affine_diff_sync",
            ]
            assert all(t["annotations"]["readOnlyHint"] is True for t in tools)

            # 3. affine_capabilities 回显非敏感设置且永不泄露 token
            r_caps = await c.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "affine_capabilities", "arguments": {}},
                },
            )
            caps = r_caps.json()["result"]["structuredContent"]
            assert caps["connected"] is True
            assert caps["effective_settings"]["min_quiet_seconds"] == 300
            assert caps["effective_settings"]["token_configured"] is True
            assert state.expected_token not in r_caps.text

            # 4. 默认 min_quiet_seconds=300：文档 60 秒前改过 → deferred
            r_sync1 = await c.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "affine_diff_sync", "arguments": {}},
                },
            )
            s1 = r_sync1.json()["result"]["structuredContent"]
            assert s1["created"] == []
            assert len(s1["deferred"]) == 1
            assert s1["deferred"][0]["doc_id"] == "doc_1"

            # 5. 单次调用传 min_quiet_seconds=0（优先级高于环境变量 300）→ 立刻同步
            r_sync2 = await c.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "affine_diff_sync",
                        "arguments": {"min_quiet_seconds": 0},
                    },
                },
            )
            s2 = r_sync2.json()["result"]["structuredContent"]
            assert [d["doc_id"] for d in s2["created"]] == ["doc_1"]
            assert s2["effective_min_quiet_seconds"] == 0

            # 6. 回传 next_fingerprints 再次调用 → 严格幂等 unchanged
            r_sync3 = await c.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "affine_diff_sync",
                        "arguments": {"known_hashes": s2["next_fingerprints"]},
                    },
                },
            )
            s3 = r_sync3.json()["result"]["structuredContent"]
            assert s3["created"] == []
            assert s3["updated"] == []
            assert s3["unchanged"] == ["doc_1"]

            # 7. 参数校验：doc_ids 与 query 互斥 → -32602；doc_ids 超 max_docs → -32602
            r_bad_mut = await c.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "affine_diff_sync",
                        "arguments": {"doc_ids": ["doc_1"], "query": "方案"},
                    },
                },
            )
            assert r_bad_mut.json()["error"]["code"] == -32602

            r_bad_len = await c.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "affine_diff_sync",
                        "arguments": {"doc_ids": ["d1", "d2"], "max_docs": 1},
                    },
                },
            )
            assert r_bad_len.json()["error"]["code"] == -32602

            # 8. 上游鉴权失效时 affine_capabilities 仍返回 connected=false 诊断结构（isError=false）
            state.force_auth_fail = True
            current_time[0] += timedelta(minutes=1)
            r_caps_fail = await c.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "affine_capabilities", "arguments": {}},
                },
            )
            res_fail = r_caps_fail.json()["result"]
            assert res_fail["isError"] is False
            assert res_fail["structuredContent"]["connected"] is False
            assert res_fail["structuredContent"]["error"]["code"] == "UPSTREAM_AUTH_FAILED"


async def test_e2e_stdio_streams_full_sync() -> None:
    """stdio 传输端到端：验证 initialize → affine_read_doc → affine_diff_sync 两轮幂等。"""
    state = FakeAffineMcpState(mode="full_list")
    state.add_doc(FakeDoc(doc_id="doc_a", title="A", markdown="Hello A"))
    upstream_app = create_fake_affine_app(state)
    cfg = AffineSyncConfig(
        affine_base_url="https://affine.example.com",
        workspace_id="ws_test",
        affine_token=SecretStr(state.expected_token),
        min_quiet_seconds=0,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream_app), trust_env=False
    ) as hc:
        server = AffineMcpServer(AffineSyncService(cfg, UpstreamMcpClient(cfg, http_client=hc)))
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "affine_read_doc", "arguments": {"doc_id": "doc_a"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "affine_diff_sync", "arguments": {}},
            },
        ]
        raw_stream = "".join(json.dumps(r) + "\n" for r in requests).encode("utf-8")
        consumed = False

        async def _read(_n: int) -> bytes:
            nonlocal consumed
            if consumed:
                return b""
            consumed = True
            return raw_stream

        responses: list[dict[str, Any]] = []

        async def _write(data: bytes) -> None:
            responses.append(json.loads(data.decode("utf-8")))

        await run_stdio_streams(server, _read, _write)
        assert len(responses) == 3
        assert responses[0]["id"] == 1
        read_doc = responses[1]["result"]["structuredContent"]
        assert read_doc["doc_id"] == "doc_a"
        assert read_doc["markdown"] == "Hello A\n"
        diff_res = responses[2]["result"]["structuredContent"]
        assert [d["doc_id"] for d in diff_res["created"]] == ["doc_a"]


def test_real_stdio_subprocess_handshake_and_tools_list() -> None:
    """拉起真实子进程运行 python -m affine_sync.cli --transport stdio 完成握手与列工具。"""
    stdin_payload = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}})
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "affine_sync.cli", "--transport", "stdio"],
        input=stdin_payload,
        env={
            "PYTHONPATH": str(PLUGIN_ROOT / "src"),
            "AFFINE_BASE_URL": "https://app.affine.pro",
            "AFFINE_WORKSPACE_ID": "ws_real_subproc",
            "AFFINE_TOKEN": "aff_mcp_v1.subproc-token-1234",
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert len(lines) == 3
    assert lines[0]["result"]["protocolVersion"] == "2025-03-26"
    assert len(lines[1]["result"]["tools"]) == 4
    assert lines[2]["result"] == {}
