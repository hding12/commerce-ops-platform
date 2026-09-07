"""Mercado V2 Adapter 失败分类（镜像 S6-01 冻结语义；V2 13.5）。

失败范围语义（Worker 执行与失败范围，V2 13.5）：

- **局部（LOCAL）**：SKU/Listing 特有错误只停止当前项。
- **全局（GLOBAL）**：账号鉴权、限流、渠道不可用等错误停止该计划全部未发送项。
- **无法分类按全局风险处理**：任何未知/无法识别的分类一律返回 GLOBAL。

Adapter 负责把 Meli 渠道原始错误确定性地归一为 ``ChannelFailureKind``，再交由
``classify_failure_scope`` 派生范围。**超时/断线/响应解析失败/响应丢失属于不确定
传输**：Adapter 以 ``UncertainTransportError`` 表达（Worker 映射为 Submission
UNKNOWN，禁止自动重发）。

安全边界（与 S6-01 一致）：

- ``ChannelError`` 只携带安全字段：稳定 kind/code、语言中性 message、JSON 安全
  details（递归拒绝敏感命名键，构造抛 ``InvalidArgumentError``）；message 从不
  回显请求正文或凭证值。
- 不确定传输错误的 reason 只取固定 token（timeout/disconnect/response_lost/
  malformed_response），不携带正文。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import Any

from ._clean import (
    InvalidArgumentError,
    clean_optional_identity_token,
    clean_optional_free_text,
    ensure_aware_datetime,
    invalid,
    to_iso8601,
    utc_now,
)
from .sanitize import is_sensitive_key

# 局部 kind：只影响当前 SKU/Listing 项（精确匹配；其余一律全局风险）。
_LOCAL_KINDS = frozenset({"sku", "listing"})


class ErrorScope(str, Enum):
    LOCAL = "local"
    GLOBAL = "global"


class ChannelFailureKind(str, Enum):
    SKU = "sku"
    LISTING = "listing"
    ACCOUNT = "account"
    AUTHENTICATION = "authentication"
    RATE_LIMIT = "rate_limit"
    CHANNEL_UNAVAILABLE = "channel_unavailable"


class UncertainReasonKind(str, Enum):
    """不确定传输固定 token（Worker 映射为 Submission UNKNOWN）。"""

    TIMEOUT = "timeout"
    DISCONNECT = "disconnect"
    RESPONSE_LOST = "response_lost"
    MALFORMED_RESPONSE = "malformed_response"


def parse_failure_kind(token: object) -> ChannelFailureKind:
    if isinstance(token, ChannelFailureKind):
        return token
    if not isinstance(token, str):
        raise invalid("kind", "invalid_type", "failure kind must be a string")
    try:
        return ChannelFailureKind(token)
    except ValueError as exc:
        raise invalid("kind", "unknown_kind", "unknown channel failure kind") from exc


def classify_failure_scope(token: object) -> ErrorScope:
    """kind → 范围；无法分类一律 GLOBAL（fail-closed，V2 13.5）。"""
    if isinstance(token, ChannelFailureKind):
        normalized = token.value
    elif isinstance(token, str):
        normalized = token
    else:
        return ErrorScope.GLOBAL
    return ErrorScope.LOCAL if normalized in _LOCAL_KINDS else ErrorScope.GLOBAL


def _deep_validate_scalar_copy(value: Any, *, depth: int = 0) -> Any:
    """校验 details 只含 JSON 安全标量并深拷贝（递归拒绝敏感命名键）。"""
    if depth > 32:
        raise ValueError("details nesting is too deep")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("details must not contain non-finite floats")
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("details mapping keys must be strings")
            if is_sensitive_key(key):
                raise ValueError("details mapping keys must not be sensitive")
            result[key] = _deep_validate_scalar_copy(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_deep_validate_scalar_copy(item, depth=depth + 1) for item in value]
    raise ValueError("details must only contain JSON-safe scalar values")


def _deep_validate_details(value: Any) -> Mapping[str, Any]:
    try:
        result = _deep_validate_scalar_copy(value)
    except ValueError as exc:
        text = str(exc)
        reason = "sensitive_key" if "sensitive" in text else "invalid_details"
        raise invalid("details", reason, "details must only contain safe values") from exc
    return result


class ChannelError(Exception):
    """一个已分类的渠道失败（安全 DTO；V2 13.5）。"""

    def __init__(
        self,
        kind: object,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        parsed_kind = parse_failure_kind(kind)
        cleaned_message = clean_optional_free_text(message, field="message", max_length=2000)
        if cleaned_message is None:
            raise invalid("message", "empty", "error message must not be empty")
        cleaned_code = clean_optional_identity_token(code, field="code")
        if details is None:
            cleaned_details: Mapping[str, Any] = {}
        else:
            if not isinstance(details, Mapping):
                raise invalid("details", "invalid_type", "details must be a mapping")
            cleaned_details = _deep_validate_details(dict(details))
        occurred = (
            ensure_aware_datetime(occurred_at, field="occurred_at")
            if occurred_at is not None
            else utc_now()
        )
        super().__init__(cleaned_message)
        self.kind = parsed_kind
        self.message = cleaned_message
        self.code = cleaned_code
        self.details = cleaned_details
        self.occurred_at = occurred

    @property
    def scope(self) -> ErrorScope:
        return classify_failure_scope(self.kind)

    @property
    def is_global(self) -> bool:
        return self.scope is ErrorScope.GLOBAL

    def to_public(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "scope": self.scope.value,
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
            "occurred_at": to_iso8601(self.occurred_at),
        }


class UncertainTransportError(Exception):
    """不确定传输失败（Worker → Submission UNKNOWN；禁止自动重发）。"""

    def __init__(
        self,
        reason: object,
        message: str,
        *,
        method: str | None = None,
        endpoint: str | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        if isinstance(reason, UncertainReasonKind):
            parsed = reason
        elif isinstance(reason, str):
            try:
                parsed = UncertainReasonKind(reason)
            except ValueError as exc:
                raise invalid("reason", "unknown_reason", "unknown uncertain reason") from exc
        else:
            raise invalid("reason", "invalid_type", "reason must be a string")
        cleaned_message = clean_optional_free_text(message, field="message", max_length=2000)
        if cleaned_message is None:
            raise invalid("message", "empty", "error message must not be empty")
        super().__init__(cleaned_message)
        self.reason = parsed
        self.message = cleaned_message
        self.method = clean_optional_identity_token(method, field="method")
        self.endpoint = clean_optional_identity_token(endpoint, field="endpoint")
        self.occurred_at = (
            ensure_aware_datetime(occurred_at, field="occurred_at")
            if occurred_at is not None
            else utc_now()
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "reason": self.reason.value,
            "message": self.message,
            "method": self.method,
            "endpoint": self.endpoint,
            "occurred_at": to_iso8601(self.occurred_at),
        }


class AdapterInputError(InvalidArgumentError):
    """Adapter 入参形状错误（调用方契约违背；不回显敏感值）。"""
