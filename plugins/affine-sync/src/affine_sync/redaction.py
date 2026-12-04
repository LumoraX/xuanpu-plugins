"""按值脱敏工具：抹去日志、异常、错误详情与警告中的敏感凭据明文。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Iterable

REDACTED = "[REDACTED]"
_MIN_SECRET_LEN = 4

# 纵深防御：即使未提前收集到某个密钥，也按常见鉴权头与 AFFiNE Token 前缀抹除
_BEARER_HEADER_RE = re.compile(r"(?i)(authorization\s*:\s*bearer\s+)(\S+)")
_BEARER_STANDALONE_RE = re.compile(r"(?i)(\bbearer\s+)(aff_mcp_v1\.\S+)")
_AFFINE_TOKEN_RE = re.compile(r"aff_mcp_v1\.[A-Za-z0-9._~+/=-]+")


class Redactor:
    """不可变按值脱敏器，支持字符串与任意嵌套 JSON 结构递归脱敏。"""

    def __init__(self, secrets: Iterable[str | None] = ()) -> None:
        """收集待脱敏的敏感明文及其 URL 编码变体（按长度降序优先替换）。"""
        tokens: set[str] = set()
        for raw in secrets:
            if not raw:
                continue
            stripped = raw.strip()
            for candidate in (raw, stripped):
                if len(candidate) >= _MIN_SECRET_LEN:
                    tokens.add(candidate)
                    encoded = quote(candidate, safe="")
                    if len(encoded) >= _MIN_SECRET_LEN:
                        tokens.add(encoded)
        self._literals: tuple[str, ...] = tuple(sorted(tokens, key=len, reverse=True))

    def redact_text(self, text: str) -> str:
        """对纯文本按值并按鉴权模式执行脱敏。"""
        result = text
        for secret in self._literals:
            if secret in result:
                result = result.replace(secret, REDACTED)
        result = _BEARER_HEADER_RE.sub(rf"\1{REDACTED}", result)
        result = _BEARER_STANDALONE_RE.sub(rf"\1{REDACTED}", result)
        return _AFFINE_TOKEN_RE.sub(REDACTED, result)

    def redact_value(self, value: Any) -> Any:
        """递归脱敏嵌套字典、列表、元组与字符串，保留原始非字符串标量类型。"""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, dict):
            return {
                self.redact_text(k) if isinstance(k, str) else k: self.redact_value(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.redact_value(item) for item in value)
        return value
