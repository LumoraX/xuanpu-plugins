"""插件配置与 HTTP 部署配置：全插件唯一读取环境变量的边界模块。"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from affine_sync.errors import InvalidConfigError
from affine_sync.redaction import Redactor

if TYPE_CHECKING:
    from collections.abc import Mapping

WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
DOC_ID_FORBIDDEN_RE = re.compile(r"[\s\x00-\x1f\x7f]")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

DEFAULT_MIN_QUIET_SECONDS = 300
DEFAULT_MAX_DOCS = 100
HARD_MAX_DOCS = 500
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_CONCURRENCY = 4
MAX_DOC_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_REQUEST_BYTES = 4 * 1024 * 1024


def origin_of(url: str) -> tuple[str, str, int]:
    """提取 URL 的规范化精确 Origin（scheme, lowercase host, effective port）。"""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("URL 必须以 http:// 或 https:// 开头并包含主机名")
    try:
        explicit_port = parts.port
    except ValueError as exc:
        raise ValueError("URL 端口号不合法") from exc
    default_port = 443 if scheme == "https" else 80
    return (
        scheme,
        parts.hostname.lower(),
        default_port if explicit_port is None else explicit_port,
    )


def validate_doc_id(doc_id: str) -> str:
    """校验 AFFiNE doc_id：1..256 字符，禁止空白与 ASCII 控制字符。"""
    if not doc_id or len(doc_id) > 256 or DOC_ID_FORBIDDEN_RE.search(doc_id):
        raise ValueError("doc_id 必须为 1..256 个不含空白和控制字符的字符")
    return doc_id


def sanitize_source_url(
    candidate: str | None,
    *,
    base_url: str,
    expected_origin: tuple[str, str, int],
    workspace_id: str,
    doc_id: str,
) -> str:
    """核验上游返回的 source_url 是否合法且同源；否则安全编码合成标准文档地址。"""
    if (
        candidate
        and not CONTROL_CHAR_RE.search(candidate)
        and not any(c.isspace() for c in candidate)
    ):
        parts = urlsplit(candidate)
        if "@" not in parts.netloc:
            try:
                if origin_of(candidate) == expected_origin:
                    return candidate
            except ValueError:
                pass
    return f"{base_url}/workspace/{quote(workspace_id, safe='')}/{quote(doc_id, safe='')}"


def _check_secret_token(raw: str, field_label: str) -> str:
    """校验 Bearer 密钥：非空、≤ 4096 字符、不含任何 CR/LF/NUL/控制字符。"""
    if not raw or len(raw) > 4096:
        raise ValueError(f"{field_label} 长度须在 1..4096 之间")
    if CONTROL_CHAR_RE.search(raw):
        raise ValueError(f"{field_label} 不能包含换行或控制字符")
    return raw


def _parse_bool_env(raw: str | None, *, default: bool = False) -> bool:
    """解析严格布尔环境变量。"""
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise InvalidConfigError("布尔配置项仅接受 true/false")


def _parse_int_env(raw: str | None, *, field_name: str, default: int) -> int:
    """解析严格整数环境变量，非法时抛出不带原值的 InvalidConfigError。"""
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise InvalidConfigError(f"配置项 {field_name} 必须是整数") from exc


def _format_validation_error(exc: ValidationError, redactor: Redactor) -> str:
    """仅提取字段名与脱敏后的错误描述，绝不暴露 Pydantic input_value。"""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(seg) for seg in err.get("loc", ())) or "config"
        msg = redactor.redact_text(str(err.get("msg", "不合法")))
        parts.append(f"{loc}: {msg}")
    return "; ".join(parts) or "配置校验失败"


class AffineSyncConfig(BaseModel):
    """AFFiNE 上游连接与同步默认参数（禁止未知字段与错误回显原值）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    affine_base_url: str
    workspace_id: str
    affine_token: SecretStr
    min_quiet_seconds: int = Field(default=DEFAULT_MIN_QUIET_SECONDS, ge=0, le=86400)
    max_docs: int = Field(default=DEFAULT_MAX_DOCS, ge=1, le=HARD_MAX_DOCS)
    timeout_seconds: int = Field(default=DEFAULT_TIMEOUT_SECONDS, ge=5, le=120)
    concurrency: int = Field(default=DEFAULT_CONCURRENCY, ge=1, le=16)
    allow_insecure_http: bool = False

    @field_validator("affine_base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        """校验基地址无凭据/查询/片段/空白，并剥离末尾斜杠。"""
        if not value or len(value) > 2048:
            raise ValueError("affine_base_url 长度不合法")
        if CONTROL_CHAR_RE.search(value) or any(ch.isspace() for ch in value):
            raise ValueError("affine_base_url 不能包含空白或控制字符")
        parts = urlsplit(value)
        if "@" in parts.netloc:
            raise ValueError("affine_base_url 不能包含用户名或口令")
        if parts.query or parts.fragment:
            raise ValueError("affine_base_url 不能包含查询参数或片段")
        # 触发 scheme/hostname/port 校验
        _ = origin_of(value)
        return value.rstrip("/")

    @field_validator("workspace_id")
    @classmethod
    def _validate_workspace_id(cls, value: str) -> str:
        """校验 Workspace ID 字符集与长度。"""
        if not WORKSPACE_ID_RE.match(value):
            raise ValueError("workspace_id 必须匹配 ^[A-Za-z0-9_-]{1,128}$")
        return value

    @field_validator("affine_token")
    @classmethod
    def _validate_token(cls, value: SecretStr) -> SecretStr:
        """校验 Bearer Token 长度与头注入安全。"""
        _check_secret_token(value.get_secret_value(), "affine_token")
        return value

    @model_validator(mode="after")
    def _check_https_policy(self) -> AffineSyncConfig:
        """非回环地址禁止明文 http://，除非显式开启 allow_insecure_http。"""
        scheme, host, _ = origin_of(self.affine_base_url)
        if scheme == "http" and host not in LOOPBACK_HOSTS and not self.allow_insecure_http:
            raise ValueError(
                "非回环地址禁止明文 http://；请改用 https:// "
                "或显式设置 AFFINE_ALLOW_INSECURE_HTTP=true"
            )
        return self

    @property
    def expected_origin(self) -> tuple[str, str, int]:
        """冻结的上游精确 Origin。"""
        return origin_of(self.affine_base_url)

    @property
    def upstream_origin_str(self) -> str:
        """给诊断回显用的规范化 Origin 字符串（不含路径与凭据）。"""
        scheme, host, port = self.expected_origin
        default_port = 443 if scheme == "https" else 80
        host_fmt = f"[{host}]" if ":" in host else host
        if port == default_port:
            return f"{scheme}://{host_fmt}"
        return f"{scheme}://{host_fmt}:{port}"

    @property
    def mcp_endpoint(self) -> str:
        """上游 AFFiNE 官方 MCP Streamable HTTP 端点地址。"""
        return f"{self.affine_base_url}/api/workspaces/{quote(self.workspace_id, safe='')}/mcp"

    def effective_settings_dict(self) -> dict[str, Any]:
        """返回供 affine_capabilities 回显的非敏感配置摘要（永不回显 Token）。"""
        return {
            "min_quiet_seconds": self.min_quiet_seconds,
            "max_docs": self.max_docs,
            "timeout_seconds": self.timeout_seconds,
            "concurrency": self.concurrency,
            "token_configured": bool(self.affine_token.get_secret_value()),
        }

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> AffineSyncConfig:
        """从环境变量加载并严格校验；报错绝不泄露明文凭据。"""
        env = os.environ if environ is None else environ
        raw_token = env.get("AFFINE_TOKEN", "")
        pre_redactor = Redactor((raw_token,))
        try:
            return cls(
                affine_base_url=env.get("AFFINE_BASE_URL", ""),
                workspace_id=env.get("AFFINE_WORKSPACE_ID", ""),
                affine_token=SecretStr(raw_token),
                min_quiet_seconds=_parse_int_env(
                    env.get("AFFINE_MIN_QUIET_SECONDS"),
                    field_name="AFFINE_MIN_QUIET_SECONDS",
                    default=DEFAULT_MIN_QUIET_SECONDS,
                ),
                max_docs=_parse_int_env(
                    env.get("AFFINE_MAX_DOCS"),
                    field_name="AFFINE_MAX_DOCS",
                    default=DEFAULT_MAX_DOCS,
                ),
                timeout_seconds=_parse_int_env(
                    env.get("AFFINE_TIMEOUT_SECONDS"),
                    field_name="AFFINE_TIMEOUT_SECONDS",
                    default=DEFAULT_TIMEOUT_SECONDS,
                ),
                concurrency=_parse_int_env(
                    env.get("AFFINE_CONCURRENCY"),
                    field_name="AFFINE_CONCURRENCY",
                    default=DEFAULT_CONCURRENCY,
                ),
                allow_insecure_http=_parse_bool_env(
                    env.get("AFFINE_ALLOW_INSECURE_HTTP"),
                    default=False,
                ),
            )
        except ValidationError as exc:
            raise InvalidConfigError(_format_validation_error(exc, pre_redactor)) from None


class HttpServerConfig(BaseModel):
    """Streamable HTTP 服务端部署配置（仅 --transport http 使用）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    access_token: SecretStr | None = None
    allowed_origins: tuple[str, ...] = ()
    max_request_bytes: int = Field(
        default=DEFAULT_MAX_REQUEST_BYTES,
        ge=1024,
        le=64 * 1024 * 1024,
    )

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        """监听主机名非空且不含空白/控制字符。"""
        stripped = value.strip()
        if not stripped or CONTROL_CHAR_RE.search(stripped) or any(c.isspace() for c in stripped):
            raise ValueError("host 格式不合法")
        return stripped

    @field_validator("access_token")
    @classmethod
    def _validate_access_token(cls, value: SecretStr | None) -> SecretStr | None:
        """校验访问密钥（若提供）不含控制字符。"""
        if value is not None:
            _check_secret_token(value.get_secret_value(), "access_token")
        return value

    @field_validator("allowed_origins")
    @classmethod
    def _validate_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验并规范化 Origin 白名单。"""
        normalized: list[str] = []
        for item in value:
            cleaned = item.strip().rstrip("/")
            if not cleaned:
                continue
            scheme, host, port = origin_of(cleaned)
            default_port = 443 if scheme == "https" else 80
            host_fmt = f"[{host}]" if ":" in host else host
            normalized.append(
                f"{scheme}://{host_fmt}"
                if port == default_port
                else f"{scheme}://{host_fmt}:{port}"
            )
        return tuple(dict.fromkeys(normalized))

    @model_validator(mode="after")
    def _require_token_for_non_loopback(self) -> HttpServerConfig:
        """非回环监听地址强制要求配置 PLUGIN_ACCESS_TOKEN，防止无鉴权暴露。"""
        if self.host.lower() not in LOOPBACK_HOSTS and self.access_token is None:
            raise ValueError("监听非回环地址时必须设置 PLUGIN_ACCESS_TOKEN 以保护 /mcp 端点")
        return self

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> HttpServerConfig:
        """从环境变量加载 HTTP 服务端配置；校验失败绝不泄密。"""
        env = os.environ if environ is None else environ
        raw_access = env.get("PLUGIN_ACCESS_TOKEN")
        pre_redactor = Redactor((raw_access,))
        raw_origins = env.get("PLUGIN_ALLOWED_ORIGINS", "")
        origins = tuple(part.strip() for part in raw_origins.split(",") if part.strip())
        try:
            return cls(
                host=env.get("PLUGIN_HOST", "127.0.0.1"),
                port=_parse_int_env(
                    env.get("PLUGIN_PORT"),
                    field_name="PLUGIN_PORT",
                    default=8765,
                ),
                access_token=SecretStr(raw_access) if raw_access else None,
                allowed_origins=origins,
                max_request_bytes=_parse_int_env(
                    env.get("PLUGIN_MAX_REQUEST_BYTES"),
                    field_name="PLUGIN_MAX_REQUEST_BYTES",
                    default=DEFAULT_MAX_REQUEST_BYTES,
                ),
            )
        except ValidationError as exc:
            raise InvalidConfigError(_format_validation_error(exc, pre_redactor)) from None
