"""有界分块读写的 MCP stdio 传输层。

禁止调用无界 ``readline()``：按块读取并强制单帧上限（默认 4 MiB），一旦超出立刻进入
丢弃至换行模式，避免无换行超长输入耗尽沙盒内存或把尾部残片误解析为下一帧。
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from affine_sync.mcp_server import AffineMcpServer

MAX_STDIO_LINE_BYTES = 4 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024


class _OverflowLine:
    """哨兵类型：当前行超过单帧字节上限，内容已被丢弃。"""


_OVERFLOW = _OverflowLine()


async def iter_bounded_lines(
    read_chunk: Callable[[int], Any],
    *,
    max_line_bytes: int = MAX_STDIO_LINE_BYTES,
    chunk_size: int = _READ_CHUNK_BYTES,
) -> AsyncIterator[bytes | _OverflowLine]:
    """从异步字节流按块产出以 ``\\n`` 分隔的有界帧；超限行丢弃至换行并产出哨兵。"""
    buf = bytearray()
    discarding = False

    while True:
        chunk: bytes = await read_chunk(chunk_size)
        if not chunk:
            if discarding:
                yield _OVERFLOW
            elif buf:
                yield bytes(buf)
            return

        pos = 0
        chunk_len = len(chunk)
        while pos < chunk_len:
            nl = chunk.find(b"\n", pos)
            if discarding:
                if nl < 0:
                    pos = chunk_len
                else:
                    discarding = False
                    yield _OVERFLOW
                    pos = nl + 1
                continue

            if nl >= 0:
                segment = chunk[pos:nl]
                if len(buf) + len(segment) > max_line_bytes:
                    buf.clear()
                    yield _OVERFLOW
                else:
                    buf.extend(segment)
                    yield bytes(buf)
                    buf.clear()
                pos = nl + 1
            else:
                segment = chunk[pos:]
                if len(buf) + len(segment) > max_line_bytes:
                    buf.clear()
                    discarding = True
                else:
                    buf.extend(segment)
                pos = chunk_len


async def run_stdio_streams(
    server: AffineMcpServer,
    read_chunk: Callable[[int], Any],
    write_line: Callable[[bytes], Any],
    *,
    max_line_bytes: int = MAX_STDIO_LINE_BYTES,
) -> None:
    """核心 stdio 事件循环（注入读写回调，便于单元测试与真实管道共用）。"""
    async for frame in iter_bounded_lines(read_chunk, max_line_bytes=max_line_bytes):
        if isinstance(frame, _OverflowLine):
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32600,
                    "message": f"单帧请求超过上限（{max_line_bytes} 字节），已丢弃",
                },
            }
            await write_line((json.dumps(err, ensure_ascii=False) + "\n").encode("utf-8"))
            continue

        text = frame.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "无效的 JSON 报文"},
            }
            await write_line((json.dumps(err, ensure_ascii=False) + "\n").encode("utf-8"))
            continue

        if isinstance(message, list):
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "不支持 JSON-RPC 批量数组请求"},
            }
            await write_line((json.dumps(err, ensure_ascii=False) + "\n").encode("utf-8"))
            continue

        response = await server.handle_message(message)
        if response is not None:
            encoded = (
                json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            await write_line(encoded)


async def serve_stdio(
    server: AffineMcpServer,
    *,
    max_line_bytes: int = MAX_STDIO_LINE_BYTES,
) -> None:
    """绑定当前进程 stdin / stdout 运行 MCP stdio 服务端。"""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=_READ_CHUNK_BYTES * 2)
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)

    stdout_buf = sys.stdout.buffer

    async def _write_line(data: bytes) -> None:
        stdout_buf.write(data)
        stdout_buf.flush()

    await run_stdio_streams(
        server,
        reader.read,
        _write_line,
        max_line_bytes=max_line_bytes,
    )
