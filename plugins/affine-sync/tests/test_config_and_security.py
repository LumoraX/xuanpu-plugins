"""配置、Schema、脱敏、出网同源守卫、HTTP 安全头与 stdio 有界帧测试。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from pydantic import SecretStr

from affine_sync.config import AffineSyncConfig, HttpServerConfig
from affine_sync.errors import (
    CredentialScopeError,
    InvalidConfigError,
    UpstreamRedirectError,
)
from affine_sync.mcp_server import AffineMcpServer
from affine_sync.redaction import REDACTED, Redactor
from affine_sync.service import AffineSyncService
from affine_sync.transports.http import create_http_app
from affine_sync.transports.stdio import run_stdio_streams
from affine_sync.upstream_mcp import UpstreamMcpClient
from tests.fake_affine_mcp import FakeAffineMcpState, FakeDoc, create_fake_affine_app

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_settings_schema_valid_draft_2020_12() -> None:
    """settings.schema.json 须符合 Draft 2020-12 及插件规范必填扩展属性。"""
    schema_path = PLUGIN_ROOT / "settings.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)

    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"affine_base_url", "workspace_id", "affine_token"}
    props = schema["properties"]
    assert "min_quiet_seconds" in props
    assert props["min_quiet_seconds"]["default"] == 300
    assert props["affine_token"]["x-secret"] is True
    assert props["affine_token"]["writeOnly"] is True

    for name, field_schema in props.items():
        assert isinstance(field_schema.get("x-label"), dict), f"{name} 缺少 x-label"
        assert "zh-CN" in field_schema["x-label"] and "en-US" in field_schema["x-label"]
        assert isinstance(field_schema.get("x-description"), dict), f"{name} 缺少 x-description"
        assert isinstance(field_schema.get("x-env"), str), f"{name} 缺少 x-env"
        assert isinstance(field_schema.get("x-secret"), bool), f"{name} 缺少 x-secret"
        if "pattern" in field_schema:
            pm = field_schema.get("x-pattern-message")
            assert isinstance(pm, dict), f"{name} 声明了 pattern，应附带 x-pattern-message"
            assert "zh-CN" in pm and "en-US" in pm


def test_config_rejects_non_loopback_http_by_default() -> None:
    """非回环 http:// 默认拒绝；显式 AFFINE_ALLOW_INSECURE_HTTP=true 才放行；回环默认允许。"""
    base_env = {
        "AFFINE_BASE_URL": "http://affine.example.com",
        "AFFINE_WORKSPACE_ID": "ws_1",
        "AFFINE_TOKEN": "aff_mcp_v1.valid-token-xyz",
    }
    with pytest.raises(InvalidConfigError, match="明文 http://"):
        AffineSyncConfig.from_env(base_env)

    allowed = AffineSyncConfig.from_env({**base_env, "AFFINE_ALLOW_INSECURE_HTTP": "true"})
    assert allowed.affine_base_url == "http://affine.example.com"

    loopback = AffineSyncConfig.from_env({**base_env, "AFFINE_BASE_URL": "http://127.0.0.1:3010/"})
    assert loopback.affine_base_url == "http://127.0.0.1:3010"


def test_config_validation_never_leaks_secret_token() -> None:
    """非法 AFFINE_TOKEN（如误带换行）在报错时绝不泄露原始密钥。"""
    leaked_secret = "aff_mcp_v1.SUPER_SECRET_NEVER_PRINT_999"
    env = {
        "AFFINE_BASE_URL": "https://app.affine.pro",
        "AFFINE_WORKSPACE_ID": "ws_1",
        "AFFINE_TOKEN": f"{leaked_secret}\n",
    }
    with pytest.raises(InvalidConfigError) as exc_info:
        AffineSyncConfig.from_env(env)
    assert leaked_secret not in str(exc_info.value)
    assert leaked_secret not in json.dumps(exc_info.value.to_payload())


def test_cli_fail_fast_exit_code_2_and_no_secret_leak() -> None:
    """CLI 启动遇到非法凭据或非回环缺少 PLUGIN_ACCESS_TOKEN 时退出码为 2 且不泄密。"""
    leaked = "aff_mcp_v1.CLI_SECRET_LEAK_GUARD_777"
    proc = subprocess.run(
        [sys.executable, "-m", "affine_sync.cli", "--transport", "stdio"],
        env={
            "PYTHONPATH": str(PLUGIN_ROOT / "src"),
            "AFFINE_BASE_URL": "https://app.affine.pro",
            "AFFINE_WORKSPACE_ID": "ws_1",
            "AFFINE_TOKEN": f"{leaked}\r\n",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert leaked not in proc.stderr
    assert leaked not in proc.stdout
    err_obj = json.loads(proc.stderr.strip())
    assert err_obj["error"]["code"] == "INVALID_CONFIG"


def test_http_server_config_requires_token_on_non_loopback() -> None:
    """绑定 0.0.0.0 且未配 PLUGIN_ACCESS_TOKEN 必须 fail-fast。"""
    with pytest.raises(InvalidConfigError, match="PLUGIN_ACCESS_TOKEN"):
        HttpServerConfig.from_env({"PLUGIN_HOST": "0.0.0.0", "PLUGIN_PORT": "8765"})

    ok = HttpServerConfig.from_env(
        {"PLUGIN_HOST": "0.0.0.0", "PLUGIN_PORT": "8765", "PLUGIN_ACCESS_TOKEN": "strong-secret-1"}
    )
    assert ok.host == "0.0.0.0"


def test_redactor_scrubs_literals_url_encoded_bearer_and_affine_prefix() -> None:
    """脱敏器覆盖字面量、URL 编码形态、忽略大小写 Bearer 头以及 aff_mcp_v1.* 前缀。"""
    token = "my+secret/token=42"
    redactor = Redactor((token,))
    raw = (
        f"literal={token} encoded=my%2Bsecret%2Ftoken%3D42 "
        "authorization: bearer other_secret_abc aff_mcp_v1.other_tok_999"
    )
    cleaned = redactor.redact_text(raw)
    assert token not in cleaned
    assert "my%2Bsecret" not in cleaned
    assert "other_secret_abc" not in cleaned
    assert "other_tok_999" not in cleaned
    assert cleaned.count(REDACTED) >= 4


async def test_upstream_blocks_redirect_and_cross_origin_and_redacts_errors() -> None:
    """上游 302 重定向、跨源请求与错误文本中的 Token 均被正确拦截与脱敏。"""
    token = "aff_mcp_v1.TOP_SECRET_UPSTREAM_555"
    state = FakeAffineMcpState(expected_token=token)
    state.redirect_url = "https://evil.example.com/steal"
    app = create_fake_affine_app(state)
    cfg = AffineSyncConfig(
        affine_base_url="https://affine.example.com",
        workspace_id="ws_test",
        affine_token=SecretStr(token),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        follow_redirects=False,
        trust_env=False,
    ) as http_client:
        client = UpstreamMcpClient(cfg, http_client=http_client)
        with pytest.raises(UpstreamRedirectError):
            await client.ensure_initialized()

        # 同源守卫直接拒绝跨源地址
        with pytest.raises(CredentialScopeError):
            client._assert_same_origin("https://other.example.com/api/workspaces/ws_test/mcp")

        # 去掉重定向，注入把 token 回显到错误文本的故障，核验完全脱敏
        state.redirect_url = None
        state.add_doc(FakeDoc(doc_id="d1", title="T", markdown="hello"))
        state.fail_docs["d1"] = "echo_token_error"
        service = AffineSyncService(cfg, client)
        result = await service.diff_sync(known={}, pending={}, doc_ids=["d1"], min_quiet_seconds=0)
        assert len(result["errors"]) == 1
        assert token not in result["errors"][0]["message"]
        assert REDACTED in result["errors"][0]["message"]


async def test_http_transport_security_controls() -> None:
    """验证 HTTP 传输层 Origin 403、Bearer 401、GET/DELETE 405、415、406、400、413 全套守卫。"""
    state = FakeAffineMcpState()
    upstream_app = create_fake_affine_app(state)
    cfg = AffineSyncConfig(
        affine_base_url="https://affine.example.com",
        workspace_id="ws_test",
        affine_token=SecretStr(state.expected_token),
    )
    http_cfg = HttpServerConfig(
        host="0.0.0.0",
        port=8765,
        access_token=SecretStr("plugin-secret-token-xyz"),
        allowed_origins=("https://console.example.com",),
        max_request_bytes=1024,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream_app),
        follow_redirects=False,
        trust_env=False,
    ) as upstream_http:
        client = UpstreamMcpClient(cfg, http_client=upstream_http)
        mcp_server = AffineMcpServer(AffineSyncService(cfg, client))
        plugin_app = create_http_app(mcp_server, http_cfg)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=plugin_app),
            base_url="http://testserver",
        ) as c:
            # 1. /healthz 无需鉴权
            hz = await c.get("/healthz")
            assert hz.status_code == 200
            assert hz.json()["status"] == "ok"

            auth_headers = {"Authorization": "Bearer plugin-secret-token-xyz"}

            # 2. 非法 Origin → 403（即使 GET/DELETE 也先走 Origin 拦截）
            r_origin = await c.post(
                "/mcp",
                headers={**auth_headers, "Origin": "https://evil.attacker.com"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_origin.status_code == 403

            r_del_origin = await c.delete(
                "/mcp",
                headers={**auth_headers, "Origin": "https://evil.attacker.com"},
            )
            assert r_del_origin.status_code == 403

            # 3. 缺少或错误 Bearer → 401（含 DELETE）
            r_no_auth = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            assert r_no_auth.status_code == 401
            r_del_no_auth = await c.delete("/mcp")
            assert r_del_no_auth.status_code == 401

            # 4. 鉴权通过的 GET / DELETE → 405 + Allow: POST
            r_get = await c.get("/mcp", headers=auth_headers)
            assert r_get.status_code == 405
            assert r_get.headers["allow"] == "POST"
            r_del = await c.delete("/mcp", headers=auth_headers)
            assert r_del.status_code == 405
            assert r_del.headers["allow"] == "POST"

            # 5. 非 application/json → 415
            r_ct = await c.post(
                "/mcp",
                headers={**auth_headers, "Content-Type": "text/plain"},
                content=b"{}",
            )
            assert r_ct.status_code == 415

            # 6. 不兼容 Accept → 406
            r_acc = await c.post(
                "/mcp",
                headers={**auth_headers, "Accept": "text/html"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_acc.status_code == 406

            # 7. 不支持的 MCP-Protocol-Version → 400
            r_ver = await c.post(
                "/mcp",
                headers={**auth_headers, "MCP-Protocol-Version": "1999-01-01"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_ver.status_code == 400

            # 8. 非法 JSON → 400 (-32700)；批量数组 → 400 (-32600)
            r_bad_json = await c.post(
                "/mcp",
                headers={**auth_headers, "Content-Type": "application/json"},
                content=b"{not-json",
            )
            assert r_bad_json.status_code == 400
            assert r_bad_json.json()["error"]["code"] == -32700

            r_batch = await c.post(
                "/mcp", headers=auth_headers, json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]
            )
            assert r_batch.status_code == 400
            assert r_batch.json()["error"]["code"] == -32600

            # 9. 超出 max_request_bytes → 413
            r_big = await c.post(
                "/mcp",
                headers={**auth_headers, "Content-Type": "application/json"},
                content=b'{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + b"a" * 2048 + b'"}',
            )
            assert r_big.status_code == 413

            # 10. 合法 Origin + Bearer → 200
            r_ok = await c.post(
                "/mcp",
                headers={**auth_headers, "Origin": "https://console.example.com"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["result"] == {}


async def test_stdio_bounded_line_discard_prevents_oom_and_recovers() -> None:
    """stdio 超出单帧上限的无换行长行必须被安全丢弃并返回 -32600，随后下一帧正常解析。"""
    state = FakeAffineMcpState()
    upstream_app = create_fake_affine_app(state)
    cfg = AffineSyncConfig(
        affine_base_url="https://affine.example.com",
        workspace_id="ws_test",
        affine_token=SecretStr(state.expected_token),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream_app),
        follow_redirects=False,
        trust_env=False,
    ) as upstream_http:
        server = AffineMcpServer(
            AffineSyncService(cfg, UpstreamMcpClient(cfg, http_client=upstream_http))
        )

        # 设置单帧上限为 128 字节，先喂一条 500 字节超长行，再喂一条合法 ping
        chunks = [
            b"{" + b"x" * 250,
            b"y" * 250 + b"\n",
            b'{"jsonrpc":"2.0","id":7,"method":"ping"}\n',
        ]
        idx = 0

        async def _read(_n: int) -> bytes:
            nonlocal idx
            if idx >= len(chunks):
                return b""
            out = chunks[idx]
            idx += 1
            return out

        outputs: list[dict[str, Any]] = []

        async def _write(data: bytes) -> None:
            outputs.append(json.loads(data.decode("utf-8")))

        await run_stdio_streams(server, _read, _write, max_line_bytes=128)
        assert len(outputs) == 2
        assert outputs[0]["error"]["code"] == -32600
        assert outputs[1] == {"jsonrpc": "2.0", "id": 7, "result": {}}
