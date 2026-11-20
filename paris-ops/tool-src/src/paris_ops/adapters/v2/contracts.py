"""Paris V2 Adapter 的自包含合同镜像（S6-03E 独立性）。

本模块把 S6-01 冻结的 ``commerce_ops`` Channel Port 中 **Paris Adapter 实际
消费/产出** 的那部分合同，以**纯 Python 标准库**在 Paris 包内镜像一份，使
``paris_ops/adapters/v2`` 不再反向依赖 ``commerce_ops``（依赖方向保持组合根 →
Paris 单向）：

- **只读输入视图**（``ChannelAccount``/``ChannelListing``/``ListingPlan``/
  ``FrozenPayload`` 及成员/内容）：与 S6-01 平台类型**字段同名**的
  ``runtime_checkable`` 只读 ``Protocol``。Adapter 只用这些视图做结构读取与
  duck typing（渠道/状态 token 按值比较），**从不** ``isinstance`` 平台具体类型、
  从不修改输入。组合根/Bridge 传入的平台 DTO 天然满足视图。
- **镜像结果 DTO**（``AccountCheckResult``…``ListingStatusResult``）：与 S6-01
  同名字段、同一构造校验语义（token 清洗/自由文本/标量映射/敏感键拒绝），
  ``to_public()`` 的字段与取值与 S6-01 冻结结构**精确一致**，供 Bridge 重建平台
  DTO。
- **镜像错误与脱敏合同**（``ChannelError``/``ChannelFailureKind``/
  ``ErrorScope``/``UncertainReason`` 取值、``SanitizedBody``/``SanitizedExchange``
  与 ``sanitize_body``/``sanitize_headers``）：键值、白名单、占位符、canonical
  规则与 S6-01 完全一致；任何层级敏感键 fail-closed 拒绝/脱敏。

镜像仅覆盖 Adapter 使用面；平台其余合同（Repository/Submission/库存写入等）不在本
模块范围。字段与规则迁移自 S6-01 冻结源（commerce-ops 合同模块），时间只接受
tz-aware datetime；本模块不做 IO、不读凭据、不 import ``commerce_ops``。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# 时间工具（与 contracts.dto 语义一致）
# ---------------------------------------------------------------------------

# 合法 UTC ISO-8601 序列化：把 tz-aware datetime 规范化为 UTC。
_UTC = timezone.utc


def utc_now() -> datetime:
    """返回 timezone-aware 的当前 UTC 时间。"""
    return datetime.now(_UTC)


def ensure_aware_datetime(value: datetime, *, field: str = "value") -> datetime:
    """要求 ``value`` 为 timezone-aware datetime，否则抛异常（编程错误）。"""
    if not isinstance(value, datetime):
        raise TypeError(f"{field} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value


def to_iso8601(value: datetime) -> str:
    """把 tz-aware datetime 规范化为 UTC ISO-8601 字符串（公开结构用）。"""
    return ensure_aware_datetime(value).astimezone(_UTC).isoformat()


# ---------------------------------------------------------------------------
# 本地编程/合同错误（镜像 contracts.errors.InvalidArgumentError 的最小面）
# ---------------------------------------------------------------------------

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
_FREE_TEXT_ALLOWED_CONTROL = frozenset("\t\n\r")
_FREE_TEXT_LENGTH = 2000
_SHORT_TEXT_LENGTH = 500
_LONG_TEXT_LENGTH = 20000


def _invalid(field: str, reason: str, message: str) -> "InvalidArgumentError":
    """构造带稳定 details（field+reason）的 InvalidArgumentError。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


class InvalidArgumentError(Exception):
    """Paris 包内**编程/合同错误**的本地镜像（不 import commerce_ops）。

    只用于本包构造侧非法入参（如外部 id 不合 token 形状、policy 参数非法）；
    携带安全 message 与 JSON 安全 details，公开文本不回显输入值。
    """

    default_public_code = "invalid_argument"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if not isinstance(message, str) or not message.strip():
            raise ValueError("error message must be a non-empty string")
        safe_details = _deep_validate_copy(details) if details is not None else {}
        super().__init__(message.strip())
        self._message = message.strip()
        self._code = code or self.default_public_code
        self._details = safe_details

    @property
    def message(self) -> str:
        return self._message

    @property
    def code(self) -> str:
        return self._code

    @property
    def details(self) -> Mapping[str, Any]:
        return dict(self._details)

    def to_public(self) -> dict[str, Any]:
        return {"code": self._code, "message": self._message, "details": dict(self._details)}

    def __str__(self) -> str:
        return self._message

    def __repr__(self) -> str:
        return f"{type(self).__name__}(message={self._message!r})"


def _deep_validate_copy(value: Any, *, depth: int = 0) -> Any:
    """校验 details 只含 JSON 安全标量并返回深拷贝（拒绝 datetime/bytes/对象）。"""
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
            result[key] = _deep_validate_copy(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_deep_validate_copy(item, depth=depth + 1) for item in value]
    raise ValueError("details must only contain JSON-safe scalar values")


# ---------------------------------------------------------------------------
# 字段清洗（与 channel/_common.py 语义一致；失败抛 InvalidArgumentError）
# ---------------------------------------------------------------------------


def clean_identity_token(value: object, *, field: str) -> str:
    """必填身份/键 token：非空、无首尾空白、无内部空白、无控制字符。"""
    if not isinstance(value, str):
        raise _invalid(field, "not_a_string", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _CONTROL_RE.search(cleaned) is not None:
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    if _WHITESPACE_RE.search(cleaned) is not None:
        raise _invalid(field, "whitespace", f"{field} must not contain whitespace")
    return cleaned


def clean_optional_identity_token(value: object, *, field: str) -> str | None:
    """可选身份/键 token：None 原样返回；否则按必填规则清洗。"""
    if value is None:
        return None
    return clean_identity_token(value, field=field)


def clean_optional_free_text(
    value: object,
    *,
    field: str,
    max_length: int = _FREE_TEXT_LENGTH,
) -> str | None:
    """可选自由文本：允许空格与换行；空值归一为 None。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(field, "not_a_string", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        return None
    if any(
        (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in _FREE_TEXT_ALLOWED_CONTROL
        for ch in stripped
    ):
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    if len(stripped) > max_length:
        raise _invalid(field, "too_long", f"{field} is too long")
    return stripped


def clean_required_free_text(
    value: object,
    *,
    field: str,
    max_length: int = _SHORT_TEXT_LENGTH,
) -> str:
    """必填自由文本：允许空格；拒绝其余控制字符与空值。"""
    cleaned = clean_optional_free_text(value, field=field, max_length=max_length)
    if cleaned is None:
        raise _invalid(field, "empty", f"{field} must not be empty")
    return cleaned


def normalize_scalar_mapping(value: object, *, field: str) -> Mapping[str, Any]:
    """把标量映射清洗为不可变只读映射（str/int/bool；键为清洗后 token）。"""
    if not isinstance(value, Mapping):
        raise _invalid(field, "not_a_mapping", f"{field} must be a mapping")
    result: dict[str, Any] = {}
    for raw_key, item in value.items():
        key = clean_identity_token(raw_key, field=field)
        if isinstance(item, bool):
            pass
        elif isinstance(item, int):
            pass
        elif isinstance(item, str):
            item = clean_optional_free_text(item, field=key, max_length=_LONG_TEXT_LENGTH)
            if item is None:
                raise _invalid(field, "empty_value", f"{field}.{key} must not be empty")
        else:
            raise _invalid(field, "unsupported_value", f"{field} values must be str, int or bool")
        result[key] = item
    return MappingProxyType(result)


# 与 channel/_common 同一敏感键检测器：小写并去 `_`/`-` 后按子串命中。
_SENSITIVE_KEY_HINTS = (
    "token",
    "secret",
    "password",
    "credential",
    "privatekey",
    "apikey",
    "authorization",
    "auth",
    "accesskey",
    "session",
    "cookie",
)


def matches_sensitive_key(key: str) -> bool:
    """敏感键检测（token/secret/password/credential/… 固定子串，fail-closed）。"""
    lowered = key.lower().replace("_", "").replace("-", "")
    return any(hint in lowered for hint in _SENSITIVE_KEY_HINTS)


# ---------------------------------------------------------------------------
# 只读输入视图（与 S6-01 平台类型同名字段；runtime-checkable；不改输入）
# ---------------------------------------------------------------------------


@runtime_checkable
class ChannelAccount(Protocol):
    """S6-01 ``ChannelAccount`` 的只读字段视图（组合根传入的平台 DTO 满足）。"""

    channel: object  # 渠道 token：StrEnum 成员（如平台 Channel.PARIS）或精确字符串
    channel_account_key: str
    display_name: str
    credential_ref: str
    status: object  # 状态 token：StrEnum 成员或精确字符串（"enabled"/"disabled"）
    config_profile: Mapping[str, Any] | None
    created_at: datetime | None

    @property
    def enabled(self) -> bool:  # pragma: no cover - 仅类型视图
        """账号是否启用（平台 DTO 的属性）。"""


@runtime_checkable
class ListingMember(Protocol):
    """S6-01 ``ListingMember`` 的只读字段视图。"""

    member_key: str
    product_key: str
    variant_key: str
    internal_sku: str
    seller_sku: str | None
    external_variant_id: str | None


@runtime_checkable
class ChannelListing(Protocol):
    """S6-01 ``ChannelListing`` 的只读字段视图。"""

    listing_key: str
    channel: object
    channel_account_key: str
    listing_mode: str
    members: Sequence[ListingMember]
    product_key: str
    source_revision_id: str
    created_from_plan_id: str
    created_by: str
    created_at: datetime
    lifecycle_status: object
    external_listing_id: str | None
    supersedes_listing_key: str | None


@runtime_checkable
class ListingContent(Protocol):
    """S6-01 ``ListingContent`` 的只读字段视图（Preflight 使用面）。"""

    category_id: str
    attributes: Mapping[str, str] | None


@runtime_checkable
class ListingPlan(Protocol):
    """S6-01 ``ListingPlan`` 的只读字段视图（Preflight 使用面）。"""

    plan_id: str
    channel: object
    channel_account_key: str
    content: ListingContent


@runtime_checkable
class FrozenPayload(Protocol):
    """S6-01 ``FrozenPayload`` 的只读字段视图（Adapter 只读 ``payload_bytes``）。"""

    payload_bytes: bytes
    payload_schema_version: str


# ---------------------------------------------------------------------------
# 渠道 token 的 duck 判等（不 import 平台枚举；只按值比较）
# ---------------------------------------------------------------------------


def channel_token(channel: object) -> str | None:
    """取渠道 token 的字符串值：StrEnum 成员取 ``value``，字符串原样；否则 None。"""
    if isinstance(channel, str):
        return channel
    if isinstance(channel, bool):
        return None
    value = getattr(channel, "value", None)
    if isinstance(value, str):
        return value
    return None


def is_paris_channel(channel: object) -> bool:
    """渠道是否为 ``paris``（精确值比较；首版平台只支持 paris/mercado_libre）。"""
    return channel_token(channel) == "paris"


def is_enabled_status(status: object) -> bool:
    """账号状态是否为 ``enabled``（精确值比较）。"""
    token = channel_token(status)
    return token == "enabled"


# ---------------------------------------------------------------------------
# 失败分类镜像（S6-01 errors：kind→scope 映射、安全 ChannelError DTO）
# ---------------------------------------------------------------------------


class ErrorScope(StrEnum):
    """失败范围：局部（只停当前项）或全局（停止同计划全部未发送项）。"""

    LOCAL = "local"
    GLOBAL = "global"


class ChannelFailureKind(StrEnum):
    """渠道失败分类固定 token（与 S6-01 成员与值完全一致）。

    - 局部：``sku``、``listing``。
    - 全局：``account``、``authentication``、``rate_limit``、``channel_unavailable``。
    """

    SKU = "sku"
    LISTING = "listing"
    ACCOUNT = "account"
    AUTHENTICATION = "authentication"
    RATE_LIMIT = "rate_limit"
    CHANNEL_UNAVAILABLE = "channel_unavailable"


_LOCAL_KINDS = frozenset({"sku", "listing"})


def parse_failure_kind(token: Any) -> ChannelFailureKind:
    """解析失败分类 token；**精确匹配**；未知值拒绝。"""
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
    """把失败 kind token 分类为失败范围；无法分类一律按全局风险（fail-closed）。"""
    if isinstance(token, ChannelFailureKind):
        normalized = token.value
    elif isinstance(token, str):
        normalized = token
    else:
        return ErrorScope.GLOBAL
    return ErrorScope.LOCAL if normalized in _LOCAL_KINDS else ErrorScope.GLOBAL


def _deep_validate_details_copy(value: Any, *, depth: int = 0) -> Any:
    """校验 details 只含 JSON 安全标量并递归拒绝敏感键（ChannelError 用）。"""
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
            if matches_sensitive_key(key):
                raise ValueError("details mapping keys must not be sensitive")
            result[key] = _deep_validate_details_copy(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_deep_validate_details_copy(item, depth=depth + 1) for item in value]
    raise ValueError("details must only contain JSON-safe scalar values")


@dataclass(frozen=True, slots=True)
class ChannelError:
    """一个已分类的渠道失败（安全 DTO；S6-01 镜像）。

    ``kind`` 必须为 ``ChannelFailureKind`` 成员；``scope`` 由 kind 确定性派生；
    ``message`` 为语言中性固定文案；``details`` 深拷贝保存且任意层级敏感键递归
    拒绝（敏感值无法进入 ``to_public()``/``repr``）。``occurred_at`` tz-aware。
    """

    kind: ChannelFailureKind
    message: str
    code: str | None = None
    details: Mapping[str, Any] | None = None
    occurred_at: datetime | None = None
    no_remote_side_effect: bool = False

    def __post_init__(self) -> None:
        kind = parse_failure_kind(self.kind)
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
            try:
                details = _deep_validate_details_copy(dict(details))
            except ValueError as exc:
                sensitive = str(exc).startswith("details") and "sensitive" in str(exc)
                reason = "sensitive_key" if sensitive else "invalid_details"
                raise InvalidArgumentError(
                    "details must only contain safe non-sensitive JSON values",
                    details={"field": "details", "reason": reason},
                ) from exc
        else:
            details = {}
        occurred_at = (
            ensure_aware_datetime(self.occurred_at, field="occurred_at")
            if self.occurred_at is not None
            else utc_now()
        )
        if not isinstance(self.no_remote_side_effect, bool):
            raise _invalid("no_remote_side_effect", "not_a_bool", "no_remote_side_effect must be a bool")
        object.__setattr__(self, "no_remote_side_effect", self.no_remote_side_effect)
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
        """确定性 JSON 安全公开结构（含派生 scope；与 S6-01 字段完全一致）。"""
        return {
            "kind": self.kind.value,
            "scope": self.scope.value,
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
            "occurred_at": to_iso8601(self.occurred_at),
            "no_remote_side_effect": self.no_remote_side_effect,
        }


# ---------------------------------------------------------------------------
# 不确定传输 reason 镜像（S6-01 attempts.UncertainReason 的 Adapter 使用面）
# ---------------------------------------------------------------------------


class UncertainReason(StrEnum):
    """不确定传输 reason（Worker 映射 UNKNOWN；禁止自动重发）。

    值取 S6-01 ``attempts.UncertainReason`` 对应成员值；Adapter 只使用前四个
    （``reconcile_unresolved`` 属 Worker/对账侧，不在本镜像使用面）。
    """

    TIMEOUT = "timeout"
    CONNECTION_DROPPED = "connection_dropped"
    RESPONSE_PARSE_FAILED = "response_parse_failed"
    RESPONSE_LOST = "response_lost"


# ---------------------------------------------------------------------------
# 镜像结果 DTO（字段/校验/to_public 与 S6-01 frozen adapter.py 合同一致）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccountCheckResult:
    """渠道侧账号轻量检查结果（不可变；S6-01 镜像）。"""

    ok: bool
    authorized: bool = True
    credential_expires_at: datetime | None = None
    message: str | None = None
    publishing_model: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool) or not isinstance(self.authorized, bool):
            raise _invalid("ok", "not_a_bool", "ok and authorized must be bool")
        expires_at = (
            ensure_aware_datetime(self.credential_expires_at, field="credential_expires_at")
            if self.credential_expires_at is not None
            else None
        )
        message = clean_optional_free_text(self.message, field="message", max_length=500)
        if self.publishing_model not in (None, "legacy", "user_product"):
            raise _invalid("publishing_model", "invalid_value", "publishing_model is invalid")
        object.__setattr__(self, "ok", self.ok)
        object.__setattr__(self, "authorized", self.authorized)
        object.__setattr__(self, "credential_expires_at", expires_at)
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "publishing_model", self.publishing_model)

    def to_public(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "authorized": self.authorized,
            "credential_expires_at": (
                to_iso8601(self.credential_expires_at) if self.credential_expires_at else None
            ),
            "message": self.message,
            "publishing_model": self.publishing_model,
        }


@dataclass(frozen=True, slots=True)
class CategoryCandidate:
    """一个官方类目候选（S6-01 镜像）。"""

    category_id: str
    name: str
    path_from_root: tuple[tuple[str, str], ...] | None = None
    path_status: str = "unavailable"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "category_id",
            clean_identity_token(self.category_id, field="category_id"),
        )
        object.__setattr__(
            self, "name", clean_required_free_text(self.name, field="name", max_length=500)
        )
        if self.path_status not in {"verified", "unavailable"}:
            raise _invalid("path_status", "invalid_value", "path_status is invalid")
        path = self.path_from_root
        if path is not None:
            if isinstance(path, str) or not isinstance(path, Sequence) or len(path) > 32:
                raise _invalid("path_from_root", "invalid_type", "path_from_root must be a bounded sequence")
            path = tuple((clean_identity_token(item[0], field="path_from_root.id"), clean_required_free_text(item[1], field="path_from_root.name", max_length=500)) for item in path)
            if not path or self.path_status != "verified" or path[-1] != (self.category_id, self.name):
                raise _invalid("path_from_root", "invalid_status", "a verified path must end at the candidate")
            object.__setattr__(self, "path_from_root", path)
        elif self.path_status == "verified":
            raise _invalid("path_from_root", "missing", "verified paths require path_from_root")

    def to_public(self) -> dict[str, Any]:
        result: dict[str, Any] = {"category_id": self.category_id, "name": self.name, "path_status": self.path_status}
        if self.path_from_root is not None:
            result["path_from_root"] = [{"category_id": item_id, "name": item_name} for item_id, item_name in self.path_from_root]
        return result


@dataclass(frozen=True, slots=True)
class CategoryTreeNode:
    """官方分页 category 结果；``path`` 与 ``is_selectable`` 原样保留。"""

    category_id: str
    name: str
    path: str | None = None
    is_selectable: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "category_id", clean_identity_token(self.category_id, field="category_id"))
        object.__setattr__(self, "name", clean_required_free_text(self.name, field="name", max_length=500))
        if self.path is not None:
            object.__setattr__(self, "path", clean_required_free_text(self.path, field="path", max_length=2000))
        if self.is_selectable is not None and not isinstance(self.is_selectable, bool):
            raise _invalid("is_selectable", "not_a_bool", "is_selectable must be a bool or None")

    def to_public(self) -> dict[str, Any]:
        result: dict[str, Any] = {"category_id": self.category_id, "name": self.name}
        if self.path is not None:
            result["path"] = self.path
        if self.is_selectable is not None:
            result["is_selectable"] = self.is_selectable
        return result


@dataclass(frozen=True, slots=True)
class CategoryTreeResult:
    """Paris family 查询得到的 category 树；family 与 category 身份分开保存。"""

    family_id: str
    categories: tuple[CategoryTreeNode, ...]
    retrieved_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "family_id", clean_identity_token(self.family_id, field="family_id"))
        if isinstance(self.categories, (str, bytes)) or not isinstance(self.categories, Sequence):
            raise _invalid("categories", "invalid_type", "categories must be a sequence")
        categories = tuple(self.categories)
        if any(not isinstance(item, CategoryTreeNode) for item in categories):
            raise _invalid("categories", "invalid_node", "categories must contain CategoryTreeNode")
        if len({item.category_id for item in categories}) != len(categories):
            raise _invalid("categories", "duplicate_id", "category ids must be unique")
        object.__setattr__(self, "categories", categories)
        object.__setattr__(self, "retrieved_at", ensure_aware_datetime(self.retrieved_at, field="retrieved_at") if self.retrieved_at is not None else utc_now())

    def to_public(self) -> dict[str, Any]:
        return {"family_id": self.family_id, "categories": [item.to_public() for item in self.categories], "retrieved_at": to_iso8601(self.retrieved_at)}


@dataclass(frozen=True, slots=True)
class ParisPricingOption:
    """One official Paris pricing identity and its display name."""

    id: str
    name: str
    channel_id: str | None = None
    channel_name: str | None = None
    channel_url: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", clean_identity_token(self.id, field="id"))
        object.__setattr__(self, "name", clean_required_free_text(self.name, field="name", max_length=500))
        for field_name in ("channel_id", "channel_name", "channel_url"):
            value = getattr(self, field_name)
            if value is not None:
                if not isinstance(value, str):
                    raise _invalid(field_name, "invalid_type", f"{field_name} must be text")
                cleaned = clean_identity_token(value, field=field_name) if field_name == "channel_id" else value.strip()
                if not cleaned or len(cleaned) > 1000 or _CONTROL_RE.search(cleaned):
                    raise _invalid(field_name, "invalid_value", f"{field_name} must be safe text")
                object.__setattr__(self, field_name, cleaned)

    def to_public(self) -> dict[str, str]:
        result = {"id": self.id, "name": self.name}
        for field_name in ("channel_id", "channel_name", "channel_url"):
            value = getattr(self, field_name)
            if value is not None:
                result[field_name] = value
        return result


@dataclass(frozen=True, slots=True)
class ParisPricingOptionsResult:
    """Official store-price and price-type choices for Paris publish forms."""

    stores: tuple[ParisPricingOption, ...]
    price_types: tuple[ParisPricingOption, ...]
    retrieved_at: datetime | None = None
    category_id: str | None = None
    eligible_channel_ids: tuple[str, ...] | None = None
    eligibility_source: str | None = None

    def __post_init__(self) -> None:
        if (self.category_id is None) != (self.eligible_channel_ids is None):
            raise _invalid("eligible_channel_ids", "incomplete_category_result", "category eligibility fields must be present together")
        if self.category_id is None and self.eligibility_source is not None:
            raise _invalid("eligibility_source", "unexpected_source", "eligibility source requires category eligibility")
        if self.category_id is not None and self.eligibility_source not in {"category_config", "official_default_paris"}:
            raise _invalid("eligibility_source", "invalid_source", "unknown category eligibility source")
        for field_name in ("stores", "price_types"):
            values = getattr(self, field_name)
            if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
                raise _invalid(field_name, "invalid_type", f"{field_name} must be a sequence")
            values = tuple(values)
            if any(not isinstance(item, ParisPricingOption) for item in values):
                raise _invalid(field_name, "invalid_item", f"{field_name} must contain ParisPricingOption")
            if len({item.id for item in values}) != len(values):
                raise _invalid(field_name, "duplicate_id", f"{field_name} ids must be unique")
            object.__setattr__(self, field_name, values)
        if self.category_id is not None:
            object.__setattr__(self, "category_id", clean_identity_token(self.category_id, field="category_id"))
        if self.eligible_channel_ids is not None:
            values = self.eligible_channel_ids
            if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
                raise _invalid("eligible_channel_ids", "invalid_type", "eligible_channel_ids must be a sequence")
            cleaned = tuple(clean_identity_token(value, field="eligible_channel_id") for value in values)
            if len(set(cleaned)) != len(cleaned):
                raise _invalid("eligible_channel_ids", "duplicate_id", "eligible_channel_ids must be unique")
            object.__setattr__(self, "eligible_channel_ids", cleaned)
        if self.eligibility_source is not None and self.eligibility_source not in {"category_config", "official_default_paris"}:
            raise _invalid("eligibility_source", "invalid_source", "unknown category eligibility source")
        object.__setattr__(self, "retrieved_at", ensure_aware_datetime(self.retrieved_at, field="retrieved_at") if self.retrieved_at is not None else utc_now())

    def to_public(self) -> dict[str, Any]:
        result = {"stores": [item.to_public() for item in self.stores], "price_types": [item.to_public() for item in self.price_types], "retrieved_at": to_iso8601(self.retrieved_at)}
        if self.category_id is not None:
            result["category_id"] = self.category_id
        if self.eligible_channel_ids is not None:
            result["eligible_channel_ids"] = list(self.eligible_channel_ids)
        if self.eligibility_source is not None:
            result["eligibility_source"] = self.eligibility_source
        return result


@dataclass(frozen=True, slots=True)
class CategoryAttributeValueLabel:
    """官方属性值 ID 与显示标签的对应；不替代 ``domain`` 中的 ID。"""

    value_id: str
    label: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "value_id", clean_identity_token(self.value_id, field="value_id"))
        object.__setattr__(self, "label", clean_required_free_text(self.label, field="label", max_length=500))

    def to_public(self) -> dict[str, str]:
        return {"value_id": self.value_id, "label": self.label}


@dataclass(frozen=True, slots=True)
class CategorySearchResult:
    """类目搜索结果（不可变；带查询时间；S6-01 镜像）。"""

    search_term: str
    candidates: tuple[CategoryCandidate, ...]
    searched_at: datetime | None = None

    def __post_init__(self) -> None:
        search_term = clean_optional_free_text(self.search_term, field="search_term", max_length=200)
        if search_term is None:
            search_term = ""
        if isinstance(self.candidates, str) or not isinstance(self.candidates, Sequence):
            raise _invalid("candidates", "invalid_type", "candidates must be a sequence")
        frozen = tuple(self.candidates)
        for item in frozen:
            if not isinstance(item, CategoryCandidate):
                raise _invalid("candidates", "invalid_candidate", "candidates must be CategoryCandidate")
        searched_at = (
            ensure_aware_datetime(self.searched_at, field="searched_at")
            if self.searched_at is not None
            else utc_now()
        )
        object.__setattr__(self, "search_term", search_term)
        object.__setattr__(self, "candidates", frozen)
        object.__setattr__(self, "searched_at", searched_at)

    def to_public(self) -> dict[str, Any]:
        return {
            "search_term": self.search_term,
            "candidates": [candidate.to_public() for candidate in self.candidates],
            "searched_at": to_iso8601(self.searched_at),
        }


def _normalize_domain_items(value: Any) -> tuple[str, ...] | None:
    """严格归一属性值域（None 表示自由值；S6-01 语义；Adapter 恒传 None）。"""
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid("domain", "not_a_sequence", "domain must be a sequence or None")
    items = tuple(value)
    if not items:
        raise _invalid("domain", "empty", "domain must not be empty when provided")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, bool) or not isinstance(item, str):
            raise _invalid("domain", "not_a_string", "domain values must be plain strings")
        if not item:
            raise _invalid("domain", "empty_value", "domain values must not be empty")
        if item != item.strip() or not item.strip():
            raise _invalid(
                "domain", "invalid_value", "domain values must not carry leading/trailing whitespace"
            )
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in item):
            raise _invalid("domain", "control_characters", "domain values must not contain control characters")
        if item in seen:
            raise _invalid("domain", "duplicate_value", "domain values must not repeat")
        seen.add(item)
        normalized.append(item)
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class CategoryAttribute:
    """官方类目属性（必填性 + 官方值域 + 官方变体维度事实；镜像 S6-01）。

    ``domain`` 为 None 表示自由值域；``allow_variations`` 表示官方是否允许把该
    属性作为**变体维度**。Paris family 属性响应目前不提供该事实，故 Adapter 恒定
    输出 ``False``；向后兼容默认 False，构造严格拒绝非 bool。
    """

    attribute_id: str
    required: bool | None = False
    domain: tuple[str, ...] | None = None
    allow_variations: bool = False
    conditional_required: bool = False
    value_type: str | None = None
    allow_custom_value: bool = False
    read_only: bool = False
    hierarchy: str | None = None
    name: str | None = None
    value_labels: tuple[CategoryAttributeValueLabel, ...] | None = None
    value_max_length: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "attribute_id",
            clean_identity_token(self.attribute_id, field="attribute_id"),
        )
        if self.required is not None and not isinstance(self.required, bool):
            raise _invalid("required", "not_a_bool", "required must be a bool or None")
        if self.name is not None:
            object.__setattr__(self, "name", clean_required_free_text(self.name, field="name", max_length=500))
        if self.value_max_length is not None and (
                isinstance(self.value_max_length, bool)
                or not isinstance(self.value_max_length, int)
                or self.value_max_length <= 0):
            raise _invalid("value_max_length", "invalid_value",
                           "value_max_length must be a positive integer or None")
        if not isinstance(self.allow_variations, bool):
            raise _invalid(
                "allow_variations", "not_a_bool", "allow_variations must be a bool"
            )
        if not isinstance(self.conditional_required, bool):
            raise _invalid(
                "conditional_required", "not_a_bool", "conditional_required must be a bool"
            )
        if self.value_type is not None:
            if (
                not isinstance(self.value_type, str)
                or not self.value_type
                or self.value_type != self.value_type.strip()
            ):
                raise _invalid("value_type", "invalid_value", "value_type must be a non-empty token")
            object.__setattr__(self, "value_type", self.value_type)
        if not isinstance(self.allow_custom_value, bool):
            raise _invalid(
                "allow_custom_value", "not_a_bool", "allow_custom_value must be a bool"
            )
        if not isinstance(self.read_only, bool):
            raise _invalid("read_only", "not_a_bool", "read_only must be a bool")
        if self.hierarchy is not None:
            if (
                not isinstance(self.hierarchy, str)
                or not self.hierarchy
                or not self.hierarchy.isascii()
                or not all(char.isupper() or char == "_" for char in self.hierarchy)
            ):
                raise _invalid(
                    "hierarchy", "invalid_value", "hierarchy must be an official hierarchy token"
                )
        object.__setattr__(self, "domain", _normalize_domain_items(self.domain))
        if self.value_labels is not None:
            if isinstance(self.value_labels, (str, bytes)) or not isinstance(self.value_labels, Sequence):
                raise _invalid("value_labels", "invalid_type", "value_labels must be a sequence or None")
            labels = tuple(self.value_labels)
            if any(not isinstance(item, CategoryAttributeValueLabel) for item in labels):
                raise _invalid("value_labels", "invalid_item", "value_labels must contain CategoryAttributeValueLabel")
            if len({item.value_id for item in labels}) != len(labels):
                raise _invalid("value_labels", "duplicate_id", "value label ids must be unique")
            object.__setattr__(self, "value_labels", labels)

    def to_public(self) -> dict[str, Any]:
        result = {
            "attribute_id": self.attribute_id,
            "required": self.required,
            "conditional_required": self.conditional_required,
            "allow_variations": self.allow_variations,
            "read_only": self.read_only,
            "value_type": self.value_type,
            "allow_custom_value": self.allow_custom_value,
            "domain": list(self.domain) if self.domain is not None else None,
        }
        if self.hierarchy is not None:
            result["hierarchy"] = self.hierarchy
        if self.name is not None:
            result["name"] = self.name
        if self.value_labels is not None:
            result["value_labels"] = [item.to_public() for item in self.value_labels]
        if self.value_max_length is not None:
            result["value_max_length"] = self.value_max_length
        return result


@dataclass(frozen=True, slots=True)
class AttributeSchemaResult:
    """目标类目的属性 Schema 实时查询结果（S6-01 镜像）。"""

    category_id: str
    attributes: tuple[CategoryAttribute, ...]
    retrieved_at: datetime | None = None

    def __post_init__(self) -> None:
        category_id = clean_identity_token(self.category_id, field="category_id")
        if isinstance(self.attributes, str) or not isinstance(self.attributes, Sequence):
            raise _invalid("attributes", "invalid_type", "attributes must be a sequence")
        frozen = tuple(self.attributes)
        for item in frozen:
            if not isinstance(item, CategoryAttribute):
                raise _invalid("attributes", "invalid_attribute", "attributes must be CategoryAttribute")
        retrieved_at = (
            ensure_aware_datetime(self.retrieved_at, field="retrieved_at")
            if self.retrieved_at is not None
            else utc_now()
        )
        object.__setattr__(self, "category_id", category_id)
        object.__setattr__(self, "attributes", frozen)
        object.__setattr__(self, "retrieved_at", retrieved_at)

    def to_public(self) -> dict[str, Any]:
        return {
            "category_id": self.category_id,
            "attributes": [attribute.to_public() for attribute in self.attributes],
            "retrieved_at": to_iso8601(self.retrieved_at),
        }


@dataclass(frozen=True, slots=True)
class PreflightItemResult:
    """Preflight 的单项检查结果（S6-01 镜像）。"""

    ok: bool
    check: str
    internal_sku: str | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise _invalid("ok", "not_a_bool", "ok must be a bool")
        object.__setattr__(self, "check", clean_identity_token(self.check, field="check"))
        object.__setattr__(
            self,
            "internal_sku",
            clean_identity_token(self.internal_sku, field="internal_sku")
            if self.internal_sku is not None
            else None,
        )
        object.__setattr__(
            self,
            "message",
            clean_optional_free_text(self.message, field="message", max_length=2000),
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "check": self.check,
            "internal_sku": self.internal_sku,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class PreflightResult:
    """最终 Preflight 结果（不可变；S6-01 镜像）。"""

    items: tuple[PreflightItemResult, ...]
    performed_at: datetime | None = None
    supported_packaging_attributes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.items, str) or not isinstance(self.items, Sequence):
            raise _invalid("items", "invalid_type", "items must be a sequence")
        frozen = tuple(self.items)
        for item in frozen:
            if not isinstance(item, PreflightItemResult):
                raise _invalid("items", "invalid_item", "items must be PreflightItemResult")
        if not frozen:
            raise _invalid("items", "empty", "preflight items must not be empty")
        performed_at = (
            ensure_aware_datetime(self.performed_at, field="performed_at")
            if self.performed_at is not None
            else utc_now()
        )
        supported = tuple(self.supported_packaging_attributes)
        allowed = ("SALE_FORMAT", "UNITS_PER_PACK")
        if any(value not in allowed for value in supported) or len(set(supported)) != len(supported):
            raise _invalid("supported_packaging_attributes", "invalid_value", "packaging schema capabilities are invalid")
        object.__setattr__(self, "supported_packaging_attributes", tuple(value for value in allowed if value in supported))
        object.__setattr__(self, "items", frozen)
        object.__setattr__(self, "performed_at", performed_at)

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.items)

    @property
    def failed_items(self) -> tuple[PreflightItemResult, ...]:
        return tuple(item for item in self.items if not item.ok)

    def to_public(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "items": [item.to_public() for item in self.items],
            "performed_at": to_iso8601(self.performed_at),
            "supported_packaging_attributes": list(self.supported_packaging_attributes),
        }


def _normalize_member_external_map(value: Mapping[str, str]) -> Mapping[str, str]:
    """成员外部 id 映射：键与值均为清洗后 token；返回不可变映射。"""
    if not isinstance(value, Mapping):
        raise _invalid("external_variant_ids", "not_a_mapping", "must be a mapping")
    result: dict[str, str] = {}
    for key, item in value.items():
        member_key = clean_identity_token(key, field="external_variant_ids")
        result[member_key] = clean_identity_token(item, field="external_variant_ids")
    return MappingProxyType(result)


@dataclass(frozen=True, slots=True)
class ListingPublishResult:
    """渠道发布成功结果（不可变；外部 ID 回填源；S6-01 镜像）。"""

    external_listing_id: str
    external_variant_ids: Mapping[str, str]
    platform_status: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "external_listing_id",
            clean_identity_token(self.external_listing_id, field="external_listing_id"),
        )
        object.__setattr__(
            self,
            "external_variant_ids",
            _normalize_member_external_map(self.external_variant_ids),
        )
        object.__setattr__(
            self,
            "platform_status",
            clean_identity_token(self.platform_status, field="platform_status")
            if self.platform_status is not None
            else None,
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "external_listing_id": self.external_listing_id,
            "external_variant_ids": dict(self.external_variant_ids),
            "platform_status": self.platform_status,
        }


@dataclass(frozen=True, slots=True)
class ListingUpdateResult:
    """渠道更新成功结果（不可变；S6-01 镜像）。"""

    external_listing_id: str
    platform_status: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "external_listing_id",
            clean_identity_token(self.external_listing_id, field="external_listing_id"),
        )
        object.__setattr__(
            self,
            "platform_status",
            clean_identity_token(self.platform_status, field="platform_status")
            if self.platform_status is not None
            else None,
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "external_listing_id": self.external_listing_id,
            "platform_status": self.platform_status,
        }


@dataclass(frozen=True, slots=True)
class ListingStatusResult:
    """渠道侧 Listing 状态只读查询结果（Observed Snapshot 数据来源；S6-01 镜像）。"""

    found: bool
    external_listing_id: str
    observed_at: datetime | None = None
    values: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.found, bool):
            raise _invalid("found", "not_a_bool", "found must be a bool")
        external_listing_id = clean_identity_token(
            self.external_listing_id, field="external_listing_id"
        )
        observed_at = (
            ensure_aware_datetime(self.observed_at, field="observed_at")
            if self.observed_at is not None
            else utc_now()
        )
        values = normalize_scalar_mapping(self.values or {}, field="values")
        for key, item in values.items():
            if isinstance(item, bool) or not isinstance(item, (int, str)):
                raise _invalid("values", "unsupported_value", "observed values must be int or str")
        object.__setattr__(self, "found", self.found)
        object.__setattr__(self, "external_listing_id", external_listing_id)
        object.__setattr__(self, "observed_at", observed_at)
        object.__setattr__(self, "values", values)

    def to_public(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "external_listing_id": self.external_listing_id,
            "observed_at": to_iso8601(self.observed_at),
            "values": dict(self.values),
        }


# ---------------------------------------------------------------------------
# 请求/响应脱敏快照镜像（S6-01 exchange：白名单 + 结构化脱敏，fail-closed）
# ---------------------------------------------------------------------------

# 允许进入审计快照的 header 白名单（小写；与 S6-01 完全一致）。
HTTP_HEADER_ALLOWLIST: frozenset[str] = frozenset(
    {"content-type", "accept", "x-request-id"}
)

# body 快照的字节上限（已保存的脱敏/截断内容上限）。
BODY_SNAPSHOT_LIMIT = 65536

# 敏感键值的**固定占位**（确定性；与 S6-01 完全一致）。
BODY_REDACTION_MARKER = "[REDACTED]"

_MAX_HEADERS = 64
_MAX_BODY_NESTING = 64


class BodySnapshotKind(StrEnum):
    """body 快照的保存形态（与 S6-01 成员与值一致）。"""

    JSON = "json"
    NOT_SAVED = "not_saved"


def parse_body_snapshot_kind(token: Any) -> BodySnapshotKind:
    """解析 body 快照形态 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, BodySnapshotKind):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "body snapshot kind must be a string",
            details={"field": "kind", "reason": "invalid_type"},
        )
    try:
        return BodySnapshotKind(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown body snapshot kind",
            details={"field": "kind", "reason": "unknown_kind"},
        ) from exc


def sanitize_headers(headers: Mapping[str, object]) -> Mapping[str, str]:
    """按白名单过滤 header（小写键、字符串值）；返回不可变只读映射。

    不在 ``HTTP_HEADER_ALLOWLIST`` 的键（含 authorization/cookie/x-api-key/任意
    自定义凭证 header）一律丢弃；非法值抛 ``InvalidArgumentError``。
    """
    if not isinstance(headers, Mapping):
        raise _invalid("headers", "not_a_mapping", "headers must be a mapping")
    if len(headers) > _MAX_HEADERS:
        raise _invalid("headers", "too_many", "too many headers")
    result: dict[str, str] = {}
    for raw_key, raw_value in headers.items():
        if not isinstance(raw_key, str):
            raise _invalid("headers", "invalid_key", "header names must be strings")
        key = raw_key.strip().lower()
        if not key or any(
            (ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace()) for ch in key
        ):
            raise _invalid("headers", "invalid_header", "invalid header name")
        if key not in HTTP_HEADER_ALLOWLIST:
            continue  # 白名单：非允许 header 一律不进入快照
        if not isinstance(raw_value, str):
            raise _invalid(
                "headers", "unsupported_value", "allowlisted header values must be strings"
            )
        cleaned_value = "".join(
            ch for ch in raw_value if not ((ord(ch) < 0x20 or ord(ch) == 0x7F))
        )
        result[key] = cleaned_value
    return MappingProxyType(result)


def _canonical_json_bytes(document: Any, *, depth: int = 0) -> bytes:
    """把（已脱敏的）JSON 文档确定性序列化为 compact canonical UTF-8 bytes。"""
    if depth > _MAX_BODY_NESTING:
        raise ValueError("body nesting is too deep")
    return json.dumps(
        document,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")


def _raise_non_finite(value: str) -> None:
    raise ValueError(f"non-finite constant {value!r} is not allowed")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = item
    return result


def _redact_json_value(value: Any, *, depth: int = 0) -> tuple[Any, bool]:
    """递归遍历 JSON：敏感键值整体替换为固定占位；返回 (脱敏值, 是否命中)。"""
    if depth > _MAX_BODY_NESTING:
        raise ValueError("body nesting is too deep")
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        hit = False
        for key, item in value.items():
            if matches_sensitive_key(str(key)):
                result[str(key)] = BODY_REDACTION_MARKER
                hit = True
            else:
                nested, nested_hit = _redact_json_value(item, depth=depth + 1)
                result[str(key)] = nested
                hit = hit or nested_hit
        return result, hit
    if isinstance(value, list):
        result_list: list[Any] = []
        hit = False
        for item in value:
            nested, nested_hit = _redact_json_value(item, depth=depth + 1)
            result_list.append(nested)
            hit = hit or nested_hit
        return result_list, hit
    return value, False


def _parse_strict_json_object(raw: bytes) -> Any | None:
    """尝试把 body 解析为**严格 JSON object**（拒绝非有限常量/重复键）。

    失败（含非 UTF-8/非 JSON/顶层非 object/嵌套过深）返回 None，不抛错。
    """
    try:
        text = raw.decode("utf-8")
        parsed = json.loads(
            text,
            parse_constant=_raise_non_finite,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


@dataclass(frozen=True, slots=True, repr=False)
class SanitizedBody:
    """一个请求/响应 body 的**脱敏快照**（不可变；S6-01 镜像）。

    - ``original_byte_length``：**原始** body 的字节长度（元数据）。
    - ``kind``：``json``（已保存脱敏 canonical bytes）或 ``not_saved``（正文不保存）。
    - ``redacted``：JSON body 是否命中并替换过敏感键值。
    - ``stored_bytes``：**已保存**字节（JSON 形态为脱敏 canonical bytes、可能被
      ``BODY_SNAPSHOT_LIMIT`` 截断；NOT_SAVED 时为 None）。
    - ``stored_byte_length``/``stored_sha256``：只描述**已保存内容**。
    """

    original_byte_length: int
    kind: BodySnapshotKind
    redacted: bool = False
    stored_bytes: bytes | None = None

    def __post_init__(self) -> None:
        if isinstance(self.original_byte_length, bool) or not isinstance(
            self.original_byte_length, int
        ):
            raise _invalid(
                "original_byte_length", "not_an_integer", "original_byte_length must be an int"
            )
        if self.original_byte_length < 0:
            raise _invalid(
                "original_byte_length", "negative", "original_byte_length must not be negative"
            )
        kind = parse_body_snapshot_kind(self.kind)
        if not isinstance(self.redacted, bool):
            raise _invalid("redacted", "not_a_bool", "redacted must be a bool")
        stored = self.stored_bytes
        if stored is not None:
            if not isinstance(stored, bytes):
                raise _invalid("stored_bytes", "not_bytes", "stored_bytes must be bytes")
            stored = bytes(stored)
            if len(stored) > BODY_SNAPSHOT_LIMIT:
                raise _invalid("stored_bytes", "too_long", "stored_bytes exceeds the snapshot limit")
        if kind is BodySnapshotKind.JSON:
            if stored is None or not stored:
                raise _invalid("stored_bytes", "missing", "json body snapshot requires stored bytes")
        else:  # NOT_SAVED：正文不保存
            if stored is not None:
                raise _invalid("stored_bytes", "not_saved", "not_saved body must not store bytes")
            if self.redacted:
                raise _invalid("redacted", "not_saved", "not_saved body must not claim redaction")
        object.__setattr__(self, "original_byte_length", self.original_byte_length)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "redacted", self.redacted)
        object.__setattr__(self, "stored_bytes", stored)

    @property
    def stored_byte_length(self) -> int | None:
        """已保存字节的长度（NOT_SAVED 恒为 None）。"""
        return len(self.stored_bytes) if self.stored_bytes is not None else None

    @property
    def stored_sha256(self) -> str | None:
        """已保存字节的 SHA-256（只描述**已保存内容**；NOT_SAVED 恒为 None）。"""
        if self.stored_bytes is None:
            return None
        return hashlib.sha256(self.stored_bytes).hexdigest()

    def to_public(self) -> dict[str, Any]:
        """公开结构：原始长度 + 保存形态 + 已保存长度/哈希（不含任何正文）。"""
        return {
            "original_byte_length": self.original_byte_length,
            "kind": self.kind.value,
            "redacted": self.redacted,
            "stored_byte_length": self.stored_byte_length,
            "stored_sha256": self.stored_sha256,
        }

    def __repr__(self) -> str:
        stored = "None" if self.stored_bytes is None else f"{len(self.stored_bytes)} bytes"
        return (
            "SanitizedBody("
            f"original={self.original_byte_length}, kind={self.kind.value!r}, "
            f"redacted={self.redacted}, stored={stored})"
        )


def sanitize_body(body: object) -> SanitizedBody | None:
    """把请求/响应 body 转为**脱敏快照**；None/空 body 返回 None。

    - ``None``/空串/空 bytes → ``None``。
    - **严格 JSON object** → 递归对敏感键做固定占位脱敏并按确定性 canonical
      bytes 保存（超上限截断），``kind=json``。
    - **其余任何非空 body** → ``kind=not_saved``：不保存正文，只保留原始长度。
    - 输入类型非 str/bytes 属编程错误，抛 ``InvalidArgumentError``。
    """
    if body is None:
        return None
    if isinstance(body, str):
        if not body:
            return None
        raw = body.encode("utf-8")
    elif isinstance(body, bytes):
        raw = bytes(body)
        if not raw:
            return None
    else:
        raise _invalid("body", "unsupported_value", "body must be str or bytes")
    original_length = len(raw)
    parsed = _parse_strict_json_object(raw)
    if parsed is None:
        return SanitizedBody(
            original_byte_length=original_length,
            kind=BodySnapshotKind.NOT_SAVED,
            redacted=False,
            stored_bytes=None,
        )
    try:
        redacted_document, redacted = _redact_json_value(parsed)
        stored = _canonical_json_bytes(redacted_document)
    except ValueError:  # 嵌套过深等防御路径：正文不保存
        return SanitizedBody(
            original_byte_length=original_length,
            kind=BodySnapshotKind.NOT_SAVED,
            redacted=False,
            stored_bytes=None,
        )
    return SanitizedBody(
        original_byte_length=original_length,
        kind=BodySnapshotKind.JSON,
        redacted=redacted,
        stored_bytes=stored[:BODY_SNAPSHOT_LIMIT],
    )


@dataclass(frozen=True, slots=True, repr=False)
class SanitizedExchange:
    """一次渠道请求/响应的**脱敏审计快照**（不可变；S6-01 镜像）。

    - ``request_headers``/``response_headers``：白名单 header（不可变只读映射）。
    - ``request_body``/``response_body``：``SanitizedBody`` 脱敏快照（可 None）。
    - ``occurred_at``：交互发生时间（tz-aware）；``request_id`` 可选 token。
    - ``to_public()``/``__repr__`` 不暴露 body 内容（长度区分原始/已保存）。
    """

    request_headers: Mapping[str, str]
    request_body: SanitizedBody | None = None
    response_headers: Mapping[str, str] | None = None
    response_body: SanitizedBody | None = None
    occurred_at: datetime | None = None
    request_id: str | None = None

    def __post_init__(self) -> None:
        request_headers = sanitize_headers(self.request_headers)
        response_headers = sanitize_headers(self.response_headers or {})
        request_body = _sanitize_body_field(self.request_body, field="request_body")
        response_body = _sanitize_body_field(self.response_body, field="response_body")
        occurred_at = (
            ensure_aware_datetime(self.occurred_at, field="occurred_at")
            if self.occurred_at is not None
            else utc_now()
        )
        request_id = clean_optional_identity_token(self.request_id, field="request_id")
        object.__setattr__(self, "request_headers", request_headers)
        object.__setattr__(self, "request_body", request_body)
        object.__setattr__(self, "response_headers", response_headers)
        object.__setattr__(self, "response_body", response_body)
        object.__setattr__(self, "occurred_at", occurred_at)
        object.__setattr__(self, "request_id", request_id)

    @property
    def request_body_sha256(self) -> str | None:
        """已保存（脱敏）请求 body 的 SHA-256；无 body 或未保存时为 None。"""
        return self.request_body.stored_sha256 if self.request_body is not None else None

    @property
    def response_body_sha256(self) -> str | None:
        """已保存（脱敏）响应 body 的 SHA-256；无 body 或未保存时为 None。"""
        return self.response_body.stored_sha256 if self.response_body is not None else None

    def to_public(self) -> dict[str, Any]:
        """公开结构：白名单 header 键 + body 元数据，不含任何正文内容。"""
        return {
            "request_headers": dict(self.request_headers),
            "request_body": self.request_body.to_public() if self.request_body is not None else None,
            "response_headers": dict(self.response_headers),
            "response_body": self.response_body.to_public() if self.response_body is not None else None,
            "occurred_at": to_iso8601(self.occurred_at),
            "request_id": self.request_id,
        }

    def __repr__(self) -> str:
        return (
            "SanitizedExchange("
            f"request_headers={sorted(self.request_headers)}, "
            f"request_body={self.request_body!r}, "
            f"response_headers={sorted(self.response_headers)}, "
            f"response_body={self.response_body!r})"
        )


def _sanitize_body_field(value: object, *, field: str) -> SanitizedBody | None:
    """字段级 sanitize：接受 SanitizedBody 实例或可转换的 str/bytes/None。"""
    if isinstance(value, SanitizedBody):
        return value
    if value is None:
        return None
    return sanitize_body(value)


# 只读库存观测镜像；组合根 Bridge 重建平台 DTO，保持单向依赖。
@dataclass(frozen=True, slots=True, repr=False)
class InventoryChannelRead:
    status: str
    quantity: int | None
    external_listing_id: str | None
    external_member_id: str | None
    observed_at: datetime
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"ok", "unpublished", "error", "unsupported", "blocked"}:
            raise ValueError("invalid inventory read status")
        if self.quantity is not None and (isinstance(self.quantity, bool) or not isinstance(self.quantity, int) or self.quantity < 0):
            raise ValueError("invalid inventory quantity")
        if self.status == "ok" and (self.quantity is None or not self.external_listing_id):
            raise ValueError("a successful inventory read requires quantity and listing identity")
        object.__setattr__(self, "observed_at", ensure_aware_datetime(self.observed_at, field="observed_at"))
