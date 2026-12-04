"""统一 CLI 启动入口：支持 --transport stdio 与 --transport http。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import uvicorn

from affine_sync.config import AffineSyncConfig, HttpServerConfig
from affine_sync.errors import InvalidConfigError
from affine_sync.mcp_server import AffineMcpServer
from affine_sync.redaction import Redactor
from affine_sync.service import AffineSyncService
from affine_sync.transports.http import create_http_app
from affine_sync.transports.stdio import serve_stdio
from affine_sync.upstream_mcp import UpstreamMcpClient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from starlette.applications import Starlette


def _emit_startup_error(exc: InvalidConfigError) -> None:
    """将脱敏后的启动配置错误写到 stderr。"""
    payload = {"error": exc.to_payload()}
    sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stderr.flush()


def _configure_logging(redactor: Redactor) -> None:
    """配置仅输出到 stderr 的脱敏日志过滤器，防止污染 stdio 管道。"""

    class _RedactingFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            if isinstance(record.msg, str):
                record.msg = redactor.redact_text(record.msg)
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(redactor.redact_value(a) for a in record.args)
                elif isinstance(record.args, dict):
                    record.args = redactor.redact_value(record.args)
            return True

    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(_RedactingFilter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


async def _run_stdio(config: AffineSyncConfig, redactor: Redactor) -> None:
    """创建上游客户端与 MCP 服务并运行 stdio 循环。"""
    client = UpstreamMcpClient(config, redactor=redactor)
    service = AffineSyncService(config, client, redactor=redactor)
    mcp_server = AffineMcpServer(service)
    try:
        await serve_stdio(mcp_server)
    finally:
        await client.aclose()


def _build_managed_http_app(
    config: AffineSyncConfig,
    http_config: HttpServerConfig,
    redactor: Redactor,
) -> Starlette:
    """构建带生命周期管理（自动关闭上游客户端）的 Starlette HTTP 应用。"""
    client = UpstreamMcpClient(config, redactor=redactor)
    service = AffineSyncService(config, client, redactor=redactor)
    mcp_server = AffineMcpServer(service)
    app = create_http_app(mcp_server, http_config)

    @asynccontextmanager
    async def _lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await client.aclose()

    app.router.lifespan_context = _lifespan
    return app


def main(argv: Sequence[str] | None = None) -> None:
    """解析命令行参数、校验配置并启动指定传输层。"""
    parser = argparse.ArgumentParser(
        prog="affine-sync-mcp",
        description="AFFiNE 单向幂等同步 MCP 数据源插件",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="传输协议：stdio（连接器沙盒/CLI）或 http（独立容器 Streamable HTTP）",
    )
    args = parser.parse_args(argv)

    try:
        config = AffineSyncConfig.from_env()
        http_config = HttpServerConfig.from_env() if args.transport == "http" else None
    except InvalidConfigError as exc:
        _emit_startup_error(exc)
        raise SystemExit(2) from None

    secrets = [config.affine_token.get_secret_value()]
    if http_config is not None and http_config.access_token is not None:
        secrets.append(http_config.access_token.get_secret_value())
    redactor = Redactor(secrets)
    _configure_logging(redactor)

    if args.transport == "stdio":
        asyncio.run(_run_stdio(config, redactor))
        return

    assert http_config is not None
    if http_config.access_token is None:
        logging.getLogger(__name__).warning(
            "未配置 PLUGIN_ACCESS_TOKEN，当前仅在回环地址 %s:%s 监听",
            http_config.host,
            http_config.port,
        )
    app = _build_managed_http_app(config, http_config, redactor)
    uvicorn.run(
        app,
        host=http_config.host,
        port=http_config.port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
