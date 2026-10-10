"""渠道错误分类合同（S6-01，V2 13.5）。

失败范围语义（Worker 执行与失败范围，V2 13.5）：

- **局部（``LOCAL``）**：SKU/Listing 特有错误只停止**当前项**（该 Submission/该
  Listing 进入 FAILED），不影响同计划其余未发送项。
- **全局（``GLOBAL``）**：账号鉴权、限流、渠道不可用等错误停止该计划**全部未发送
  项**（被停止项保持 BLOCKED，由用户明确继续或取消）。
- **无法分类按全局风险处理**：``classify_failure_scope`` 对任何未知/无法识别的
  分类 token 一律返回 ``GLOBAL``（fail-closed 取最安全边界），不抛错。

分类是**确定性的纯函数**（不做 IO）：Adapter 负责把渠道原始错误归一到
``ChannelFailureKind``，本模块只冻结 kind→scope 的映射与安全错误 DTO。注意：
超时/断线/响应解析失败/响应丢失属于**不确定传输**，**不是** FAILED 分类，统一走
``UNKNOWN``（见 ``submissions.py`` 与 ``attempts.py`` 的 ``UncertainReason``），
系统禁止自动重发。

``ChannelError`` 只携带安全字段：稳定 kind/code、语言中性 message、JSON 安全
details（构造即深拷贝清洗，拒绝 datetime/bytes/对象），公开消息与 repr 不泄漏
请求内容或凭证值。

本模块只用 Python 标准库与既有 ``application.contracts`` 错误模型。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import SENSITIVE_KEY_PATTERNS, clean_optional_identity_token, clean_optional_free_text

# 局部 kind：只影响当前 SKU/Listing 项。
_LOCAL_KINDS = frozenset({"sku", "listing"})


class ErrorScope(StrEnum):
    """失败范围：局部（只停当前项）或全局（停止同计划全部未发送项）。"""

    LOCAL = "local"
    GLOBAL = "global"


class ChannelFailureKind(StrEnum):
    """渠道失败分类固定 token（Adapter 归一化后进入本模型）。

    - 局部：``sku``（SKU 级校验/转换失败）、``listing``（Listing 级被拒）。
    - 全局：``account``（账号停用/凭证失效）、``authentication``（鉴权失败）、
      ``rate_limit``（限流）、``channel_unavailable``（渠道不可用/5xx）。
    """

    SKU = "sku"
    LISTING = "listing"
    ACCOUNT = "account"
    AUTHENTICATION = "authentication"
    RATE_LIMIT = "rate_limit"
    CHANNEL_UNAVAILABLE = "channel_unavailable"


def parse_failure_kind(token: Any) -> ChannelFailureKind:
    """解析失败分类 token；**精确匹配**（不 strip/不归一），未知值一律拒绝
    （须 Codex 审核后才能追加）。"""
    if isinstance(token, ChannelFailureKind):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "failure kind must be a string",
            details={"field": "kind", "reason": "invalid_type"},
        )
    try:
        return ChannelFailureKind(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown channel failure kind",
            details={"field": "kind", "reason": "unknown_kind"},
        ) from exc


def classify_failure_scope(token: Any) -> ErrorScope:
    """把失败 kind token 分类为失败范围；**无法分类一律按全局风险**。

    **精确匹配**：只有原样 ``sku``/``listing`` → ``LOCAL``；其余任何值（含带首尾
    空白或大小写变体、未知 token、非字符串）→ ``GLOBAL``（fail-closed，不抛错；
    V2 13.5）。
    """
    if isinstance(token, ChannelFailureKind):
        normalized = token.value
    elif isinstance(token, str):
        normalized = token
    else:
        return ErrorScope.GLOBAL
    return ErrorScope.LOCAL if normalized in _LOCAL_KINDS else ErrorScope.GLOBAL


def _deep_validate_scalar_copy(value: Any, *, depth: int = 0) -> Any:
    """校验 details 只含 JSON 安全标量并返回深拷贝（拒绝 datetime/bytes/对象）。

    **递归拒绝敏感键**：任意层级的 mapping 键（含 list 内嵌套 mapping）若命中敏感
    键检测器（token/secret/password/credential/…）即抛 ``ValueError``，从结构上
    保证敏感值不进 ``ChannelError`` 及其公开输出。
    """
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
            if SENSITIVE_KEY_PATTERNS.matches(key):
                raise ValueError("details mapping keys must not be sensitive")
            result[key] = _deep_validate_scalar_copy(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_deep_validate_scalar_copy(item, depth=depth + 1) for item in value]
    raise ValueError("details must only contain JSON-safe scalar values")


_SENSITIVE_DETAILS_REASON = "sensitive_key"


def _deep_validate_details(value: Any) -> Mapping[str, Any]:
    """把 details 深拷贝校验为 JSON 安全只含非敏感键的映射；失败抛
    ``InvalidArgumentError``（reason 稳定：``sensitive_key``/``invalid_details``）。"""
    try:
        result = _deep_validate_scalar_copy(value)
    except ValueError as exc:
        sensitive = str(exc).startswith("details") and "sensitive" in str(exc)
        reason = _SENSITIVE_DETAILS_REASON if sensitive else "invalid_details"
        raise InvalidArgumentError(
            "details must only contain safe non-sensitive JSON values",
            details={"field": "details", "reason": reason},
        ) from exc
    return result


@dataclass(frozen=True, slots=True)
class ChannelError:
    """一个已分类的渠道失败（安全 DTO；V2 13.5）。

    ``kind`` 必须为 ``ChannelFailureKind`` 成员；``scope`` 由 kind 确定性派生
    （``LOCAL``/``GLOBAL``）。``message`` 是**语言中性、稳定安全文案**：Adapter
    必须提供不含请求内容/凭证/原文回显的固定文案（本模块不做自由文本 secret
    猜测，只要求调用方遵守）。``details`` 深拷贝保存，只允许 JSON 安全标量且
    **任意层级的敏感键（token/secret/password/credential/…）递归拒绝**，敏感值
    无法进入 ``to_public()``/``repr``。
    """

    kind: ChannelFailureKind
    message: str
    code: str | None = None
    details: Mapping[str, Any] | None = None
    occurred_at: datetime | None = None
    no_remote_side_effect: bool = False

    def __post_init__(self) -> None:
        kind = parse_failure_kind(self.kind)
        if type(self.no_remote_side_effect) is not bool:
            raise InvalidArgumentError(
                "side effect evidence must be boolean",
                details={"field": "no_remote_side_effect", "reason": "invalid_type"},
            )
        message = clean_optional_free_text(self.message, field="message", max_length=2000)
        if message is None:
            raise InvalidArgumentError(
                "error message must not be empty",
                details={"field": "message", "reason": "empty"},
            )
        code = clean_optional_identity_token(self.code, field="code")
        details = self.details
        if details is not None:
            if not isinstance(details, Mapping):
                raise InvalidArgumentError(
                    "details must be a mapping",
                    details={"field": "details", "reason": "invalid_type"},
                )
            details = _deep_validate_details(dict(details))
        else:
            details = {}
        occurred_at = (
            ensure_aware_datetime(self.occurred_at, field="occurred_at")
            if self.occurred_at is not None
            else utc_now()
        )
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "details", details)
        object.__setattr__(self, "occurred_at", occurred_at)

    @property
    def scope(self) -> ErrorScope:
        """由 kind 确定性派生的失败范围（无法分类按全局风险）。"""
        return classify_failure_scope(self.kind)

    @property
    def is_global(self) -> bool:
        return self.scope is ErrorScope.GLOBAL

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（含派生 scope）。"""
        return {
            "kind": self.kind.value,
            "scope": self.scope.value,
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
            "occurred_at": to_iso8601(self.occurred_at),
            "no_remote_side_effect": self.no_remote_side_effect,
        }
