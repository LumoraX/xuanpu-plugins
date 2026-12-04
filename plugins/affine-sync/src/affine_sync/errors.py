"""结构化错误码与异常体系：纯数据定义，零 IO 依赖。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from affine_sync.redaction import Redactor

ErrorCode = Literal[
    "INVALID_CONFIG",
    "CREDENTIAL_SCOPE_VIOLATION",
    "UPSTREAM_AUTH_FAILED",
    "UPSTREAM_UNAVAILABLE",
    "UPSTREAM_REDIRECT_BLOCKED",
    "UPSTREAM_PROTOCOL_ERROR",
    "UPSTREAM_LIST_UNSUPPORTED",
    "UPSTREAM_UNSUPPORTED_CAPABILITY",
    "DOC_NOT_FOUND",
    "DOC_TOO_LARGE",
]


class PluginError(Exception):
    """插件结构化业务异常基类。"""

    code: ErrorCode = "UPSTREAM_UNAVAILABLE"
    default_retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """初始化错误码、人类可读信息、可重试标记与可选脱敏详情。"""
        super().__init__(message)
        self.code: ErrorCode = code or self.__class__.code
        self.message = message
        self.retryable = self.__class__.default_retryable if retryable is None else retryable
        self.details: dict[str, Any] = dict(details) if details else {}

    def to_payload(self, redactor: Redactor | None = None) -> dict[str, Any]:
        """转换为标准 MCP 错误对象字典；传入脱敏器时对 message 与 details 统一脱敏。"""
        msg = redactor.redact_text(self.message) if redactor else self.message
        det = redactor.redact_value(self.details) if redactor else dict(self.details)
        return {
            "code": self.code,
            "message": msg,
            "retryable": self.retryable,
            "details": det,
        }


class InvalidConfigError(PluginError):
    """配置缺失、格式非法或违反安全启动约束。"""

    code: ErrorCode = "INVALID_CONFIG"
    default_retryable = False


class CredentialScopeError(PluginError):
    """请求目标 Origin 与配置的 AFFINE_BASE_URL 不一致，拒绝携带凭据。"""

    code: ErrorCode = "CREDENTIAL_SCOPE_VIOLATION"
    default_retryable = False


class UpstreamAuthError(PluginError):
    """上游 AFFiNE 拒绝认证或权限不足（401/403）。"""

    code: ErrorCode = "UPSTREAM_AUTH_FAILED"
    default_retryable = False


class UpstreamUnavailableError(PluginError):
    """上游网络不可达、超时或 5xx 暂时不可用。"""

    code: ErrorCode = "UPSTREAM_UNAVAILABLE"
    default_retryable = True


class UpstreamRedirectError(PluginError):
    """上游返回 3xx 重定向，为防凭据跨源泄露而拒绝跟随。"""

    code: ErrorCode = "UPSTREAM_REDIRECT_BLOCKED"
    default_retryable = False


class UpstreamProtocolError(PluginError):
    """上游返回非法 JSON-RPC、坏 SSE 帧、不可解析列表或分页死循环。"""

    code: ErrorCode = "UPSTREAM_PROTOCOL_ERROR"
    default_retryable = False


class UpstreamListUnsupportedError(PluginError):
    """上游无全量文档列举能力，且调用方未提供 doc_ids、query 或已知指纹。"""

    code: ErrorCode = "UPSTREAM_LIST_UNSUPPORTED"
    default_retryable = False


class UpstreamUnsupportedCapabilityError(PluginError):
    """上游缺少所必需的读取或搜索能力。"""

    code: ErrorCode = "UPSTREAM_UNSUPPORTED_CAPABILITY"
    default_retryable = False


class DocNotFoundError(PluginError):
    """指定文档在 AFFiNE 中明确不存在。"""

    code: ErrorCode = "DOC_NOT_FOUND"
    default_retryable = False


class DocTooLargeError(PluginError):
    """单篇文档流式响应超过 20 MiB 硬上限。"""

    code: ErrorCode = "DOC_TOO_LARGE"
    default_retryable = False
