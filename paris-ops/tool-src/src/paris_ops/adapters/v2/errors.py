"""v2 Adapter 不确定传输异常与分类常量（S6-03）。

ChannelAdapter Port 边界（commerce_ops …/channel/adapter.py）：超时/断线/响应解析
失败/响应丢失属**不确定传输**，**不是**明确失败——由 Adapter 以**自有异常**表达，
Worker 统一映射 ``UncertainReason`` → Submission UNKNOWN（禁止自动重发，先只读
对账）。明确 4xx/5xx/鉴权/限流错误由 Adapter 确定性归一到
``commerce_ops.application.channel.errors.ChannelError``（kind → scope 的映射在
合同侧冻结，本模块不重复实现）。

``ChannelError`` 在合同侧是**安全 DTO（不是 BaseException）**：Adapter 用自有
异常 ``ParisChannelFailure`` 携带它抛出（Worker 把 ``exc.channel_error`` 记入
Attempt FAILED）。``ParisTransportError`` 携带稳定 ``reason``（取
``UncertainReason`` 的字符串值：``timeout``/``connection_dropped``/
``response_parse_failed``/``response_lost``），构造即做**精确匹配**校验（不
strip/不归一），message 为语言中性固定安全文案，repr/public 结构不回显渠道原文、
请求内容或凭据值。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from commerce_ops.application.channel.attempts import UncertainReason
from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind
from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now

# 语言中性固定文案（与 kind/reason 一一对应；不回显任何请求内容/原文）。
_REASON_MESSAGE: dict[str, str] = {
    "timeout": "channel request timed out",
    "connection_dropped": "channel connection dropped",
    "response_parse_failed": "channel response could not be parsed",
    "response_lost": "channel response was lost",
}

# 敏感键检测在 contract 侧（ChannelError.details）；本异常只允许安全 details。
_SENSITIVE_REASON_HINT = (
    "token", "secret", "password", "credential", "apikey", "authorization",
    "auth", "accesskey", "session", "cookie",
)


class ParisChannelFailure(Exception):
    """Paris 渠道**已分类失败**（携带 ``ChannelError`` DTO 抛出；Worker 记录 FAILED）。

    ``ChannelError`` 在合同侧是安全 DTO（非异常），Adapter 以本异常携带它：

    - ``channel_error``：分类 DTO（kind → scope 由合同冻结）。
    - 便捷属性 ``kind``/``scope``/``is_global``/``code``/``message``/``details``
      与 ``to_public()`` 均委托给 ``ChannelError``（公开结构只含安全字段）。
    - 不携带任何渠道原文/请求内容/凭据（``ChannelError`` 构造已递归拒绝敏感值）。
    """

    channel_error: ChannelError

    def __init__(self, channel_error: ChannelError) -> None:
        if not isinstance(channel_error, ChannelError):
            raise TypeError("channel_error must be a ChannelError")
        super().__init__(str(channel_error.to_public()))
        self.channel_error = channel_error

    @property
    def kind(self) -> ChannelFailureKind:
        return self.channel_error.kind

    @property
    def scope(self) -> str:
        return self.channel_error.scope.value

    @property
    def is_global(self) -> bool:
        return self.channel_error.is_global

    @property
    def code(self) -> str | None:
        return self.channel_error.code

    @property
    def message(self) -> str:
        return self.channel_error.message

    @property
    def details(self) -> Mapping[str, Any]:
        return self.channel_error.details

    def to_public(self) -> dict[str, Any]:
        return self.channel_error.to_public()


class ParisTransportError(Exception):
    """Paris 渠道**不确定传输**异常（Adapter 自有异常；Worker 映射为 UNKNOWN）。

    - ``reason``：稳定 token，为 ``UncertainReason`` 成员字符串值（精确匹配）。
    - ``message``：语言中性固定文案（不携带请求内容/原文/凭据）。
    - ``code``：可选机器码（默认 ``channel_transport_error``）。
    - ``details``：只允许 JSON 安全标量的深拷贝；任意层级敏感键递归拒绝
      （与 ChannelError.details 同一安全边界，fail-closed）。
    - ``occurred_at``：tz-aware 时间。
    """

    reason: str
    message: str
    code: str
    details: Mapping[str, Any]
    occurred_at: datetime

    def __init__(
        self,
        reason: str,
        *,
        message: str | None = None,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        parsed = parse_uncertain_reason_token(reason)
        safe_details = _validate_safe_details(details)
        text = message if message is not None else _REASON_MESSAGE[parsed]
        if not isinstance(text, str) or not text.strip():
            text = _REASON_MESSAGE[parsed]
        at = ensure_aware_datetime(occurred_at, field="occurred_at") if occurred_at is not None else utc_now()
        super().__init__(text)
        self.reason = parsed
        self.message = text
        self.code = code or "channel_transport_error"
        self.details = safe_details
        self.occurred_at = at

    def to_public(self) -> dict[str, Any]:
        """确定性公开结构（无请求内容/原文/凭据）。"""
        return {
            "kind": "transport",
            "reason": self.reason,
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
            "occurred_at": to_iso8601(self.occurred_at),
        }


def parse_uncertain_reason_token(token: object) -> str:
    """精确解析不确定传输 reason token；未知值抛 ``ValueError``（不 strip/不归一）。

    与合同 ``parse_uncertain_reason`` 一致：只有原样
    ``timeout``/``connection_dropped``/``response_parse_failed``/``response_lost``
    四个成员值可解析。
    """
    if isinstance(token, UncertainReason):
        return token.value
    if not isinstance(token, str):
        raise ValueError("uncertain transport reason must be a string")
    try:
        return UncertainReason(token).value
    except ValueError as exc:  # pragma: no cover - 防御（构造即抛）
        raise ValueError("unknown uncertain transport reason") from exc


def _validate_safe_details(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """深拷贝校验 details 只含 JSON 安全标量且递归拒绝敏感键（fail-closed）。

    失败抛 ``ValueError``（不携带内容）；由调用方（Adapter）保证不把敏感值传入。
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("transport error details must be a mapping")
    return _deep_copy_safe(value)


def _deep_copy_safe(value: Any, *, depth: int = 0) -> Any:
    if depth > 32:
        raise ValueError("transport error details nesting is too deep")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("details mapping keys must be strings")
            lowered = key.lower().replace("_", "").replace("-", "")
            if any(hint in lowered for hint in _SENSITIVE_REASON_HINT):
                raise ValueError("details mapping keys must not be sensitive")
            result[key] = _deep_copy_safe(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_deep_copy_safe(item, depth=depth + 1) for item in value]
    raise ValueError("details must only contain JSON-safe scalar values")
