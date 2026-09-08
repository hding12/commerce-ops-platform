"""Credentials 数据模型与文档编解码（kind 白名单与 schema 冻结）。

凭证文档 = ``secrets_root/credentials/<ref>.json`` 中的**单个 JSON object**，字段
集合严格按 kind 白名单冻结：

- 公共字段：``schema``（固定 ``CREDENTIAL_SCHEMA`` = ``commerce-ops.credential.v1``）
  与 ``kind``（固定三种 kind 之一）。
- kind = ``ai``：只允许 ``schema``/``kind``/``api_key``（AI Provider Bearer key）。
- kind = ``mercado``：只允许 ``schema``/``kind``/``access_token``（必填）、
  ``refresh_token``/``expires_at``（可选，均为非敏感空位不写）。
- kind = ``paris``：只允许 ``schema``/``kind``/``api_key``。

约束与不变量：

- 解析/解码（decode）：拒绝非 UTF-8、顶层非 object、任意层级重复键、非有限数值
  常量、未知键、缺失必填键、schema/kind 值漂移以及 secret 字段类型/内容漂移。
  内部以 ``_InvalidDocument``（携带稳定 reason token）失败，由存储层统一映射为
  稳定 ConfigurationError；公开错误**不回显 ref/路径/secret**。
- 编码（encode）：只接受三个不可变 DTO 实例之一，输出确定性规范 JSON
  （``sort_keys`` + 紧凑分隔符 + UTF-8），同对象必同字节。
- 三个 DTO 全部不可变；secret 字段 ``repr=False``，repr 不泄漏 secret；错误
  message/details 语言中性。
- ``expires_at`` 为 tz-aware datetime，编码为 UTC ISO-8601；仅作**显式过期**
  判定依据，不参与其它语义。
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import (
    MAX_SECRET_CHARS,
    clean_secret_value,
    format_iso_datetime,
    parse_iso_datetime_value,
    REASON_DUPLICATE_KEY,
    REASON_EMPTY,
    REASON_INVALID_DATETIME,
    REASON_INVALID_JSON,
    REASON_INVALID_TYPE,
    REASON_INVALID_UTF8,
    REASON_MISSING_FIELD,
    REASON_NOT_OBJECT,
    REASON_TOO_LONG,
    REASON_UNKNOWN_FIELD,
    REASON_UNKNOWN_KIND,
    REASON_UNKNOWN_SCHEMA,
    mapping_reason,
)

#: 凭证文档 schema 标识（冻结；变更须 Codex 审核并显式引入新 schema 版本）。
CREDENTIAL_SCHEMA: Final[str] = "commerce-ops.credential.v1"


class CredentialKind(StrEnum):
    """凭证 kind（冻结白名单：只允许这三种）。"""

    AI = "ai"
    MERCADO = "mercado"
    PARIS = "paris"


# kind → (必填字段, 可选字段)（字段名冻结；新增须 Codex 审核）。
_REQUIRED_FIELDS: dict[CredentialKind, frozenset[str]] = {
    CredentialKind.AI: frozenset({"schema", "kind", "api_key"}),
    CredentialKind.MERCADO: frozenset({"schema", "kind", "access_token"}),
    CredentialKind.PARIS: frozenset({"schema", "kind", "api_key"}),
}
_OPTIONAL_FIELDS: dict[CredentialKind, frozenset[str]] = {
    CredentialKind.AI: frozenset(),
    CredentialKind.MERCADO: frozenset({"refresh_token", "expires_at"}),
    CredentialKind.PARIS: frozenset(),
}


class _InvalidDocument(Exception):
    """内部：凭证文档解析失败（携带稳定 reason；不外泄输入内容）。"""

    def __init__(self, reason: str, field: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.field = field


def _fail(reason: str, field: str | None = None) -> None:
    raise _InvalidDocument(reason, field=field)


def _reject_constant(_: str) -> Any:
    """JSON 非有限数值常量（NaN/Infinity/-Infinity）→ invalid_json。"""
    _fail(REASON_INVALID_JSON)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail(REASON_DUPLICATE_KEY)
        result[key] = value
    return result


def _decode_strict_object(content: bytes) -> dict[str, Any]:
    """严格解析文档字节：非 UTF-8/非法 JSON/重复键/非有限常量/顶层非 object 拒绝。"""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        _fail(REASON_INVALID_UTF8)
    try:
        parsed = json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError as exc:
        _fail(REASON_INVALID_JSON)
    if not isinstance(parsed, dict):
        _fail(REASON_NOT_OBJECT)
    return parsed


def _require_kind_value(value: object) -> CredentialKind:
    """kind 值严格白名单解析（漂移/未知 → unknown_kind）。"""
    if isinstance(value, str):
        for member in CredentialKind:
            if member.value == value:
                return member
    _fail(REASON_UNKNOWN_KIND)


def _ensure_datetime(value: object, *, field: str) -> _dt.datetime | None:
    """可选 expires_at：None 返回 None；否则按 ISO-8601 解析（须带时区）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(REASON_INVALID_TYPE, field=field)
    try:
        return parse_iso_datetime_value(value, field=field)
    except InvalidArgumentError as exc:
        _fail(mapping_reason(exc) or REASON_INVALID_DATETIME, field=field)


def _ensure_secret_string(value: object, *, field: str) -> str:
    """把文档中的 secret 字段值清洗为 str；内容/类型漂移 → 稳定 reason。"""
    if not isinstance(value, str):
        _fail(REASON_INVALID_TYPE, field=field)
    if not value:
        _fail(REASON_EMPTY, field=field)
    if len(value) > MAX_SECRET_CHARS:
        _fail(REASON_TOO_LONG, field=field)
    try:
        return clean_secret_value(value, field=field)
    except InvalidArgumentError as exc:
        _fail(mapping_reason(exc), field=field)


def decode_document(content: bytes) -> "AICredential | MercadoToken | ParisCredential":
    """把凭证文件字节解析为不可变 DTO；任何漂移以 ``_InvalidDocument`` 失败。

    只做语义校验：不要求规范序列化形态（允许键序/空白差异），但字段集合、
    schema/kind 值与字段类型/内容必须与冻结白名单完全一致。
    """
    data = _decode_strict_object(content)
    schema_value = data.get("schema")
    if schema_value != CREDENTIAL_SCHEMA:
        _fail(REASON_UNKNOWN_SCHEMA, field="schema")
    kind = _require_kind_value(data.get("kind"))
    required = _REQUIRED_FIELDS[kind]
    optional = _OPTIONAL_FIELDS[kind]
    allowed = required | optional
    unknown = set(data) - allowed
    if unknown:
        _fail(REASON_UNKNOWN_FIELD, field=sorted(unknown)[0])
    missing = required - set(data)
    if missing:
        _fail(REASON_MISSING_FIELD, field=sorted(missing)[0])
    if kind is CredentialKind.AI:
        api_key = _ensure_secret_string(data["api_key"], field="api_key")
        return AICredential(api_key=api_key)
    if kind is CredentialKind.PARIS:
        api_key = _ensure_secret_string(data["api_key"], field="api_key")
        return ParisCredential(api_key=api_key)
    access_token = _ensure_secret_string(data["access_token"], field="access_token")
    refresh_value = data.get("refresh_token")
    refresh_token = None if refresh_value is None else _ensure_secret_string(
        refresh_value, field="refresh_token"
    )
    expires_at = _ensure_datetime(data.get("expires_at"), field="expires_at")
    return MercadoToken(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
    )


def encode_document(
    credential: "AICredential | MercadoToken | ParisCredential",
) -> bytes:
    """把已解析 DTO 编码为确定性规范 JSON 字节（存储唯一形态）。"""
    document = _document_mapping(credential)
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _document_mapping(
    credential: "AICredential | MercadoToken | ParisCredential",
) -> dict[str, str]:
    """DTO → 冻结字段字典（None 可选字段不写入文档）。"""
    if isinstance(credential, AICredential):
        return {"schema": CREDENTIAL_SCHEMA, "kind": CredentialKind.AI.value, "api_key": credential.api_key}
    if isinstance(credential, ParisCredential):
        return {"schema": CREDENTIAL_SCHEMA, "kind": CredentialKind.PARIS.value, "api_key": credential.api_key}
    if isinstance(credential, MercadoToken):
        document: dict[str, str] = {
            "schema": CREDENTIAL_SCHEMA,
            "kind": CredentialKind.MERCADO.value,
            "access_token": credential.access_token,
        }
        if credential.refresh_token is not None:
            document["refresh_token"] = credential.refresh_token
        if credential.expires_at is not None:
            document["expires_at"] = format_iso_datetime(credential.expires_at)
        return document
    raise TypeError("credential must be an AICredential, MercadoToken or ParisCredential")


def kind_of(credential: object) -> CredentialKind:
    """返回已解析 DTO 的 kind；未知类型抛 TypeError（编程错误）。"""
    if isinstance(credential, AICredential):
        return CredentialKind.AI
    if isinstance(credential, MercadoToken):
        return CredentialKind.MERCADO
    if isinstance(credential, ParisCredential):
        return CredentialKind.PARIS
    raise TypeError("credential must be an AICredential, MercadoToken or ParisCredential")


# ---------------------------------------------------------------------------
# 公开 DTO（不可变；secret 字段 repr=False，repr 不泄漏 secret）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AICredential:
    """kind=``ai`` 凭证：AI Provider 的 Bearer API key。

    只含一个 secret 字段 ``api_key``；构造即做完整校验（str、非空、
    ≤4096 字符、不含空白/控制字符）。对应公开解析接口 ``resolve(ref)``。
    """

    api_key: str = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_key", clean_secret_value(self.api_key, field="api_key"))

    @property
    def kind(self) -> CredentialKind:
        return CredentialKind.AI


@dataclass(frozen=True, slots=True)
class MercadoToken:
    """kind=``mercado`` 凭证（Mercado Libre OAuth token 窄 DTO）。

    ``access_token`` 必填；``refresh_token`` 与 ``expires_at`` 可选
    （``expires_at`` 为 tz-aware datetime，缺失表示无显式过期语义）。
    对应公开解析接口 ``token_for(ref)``。
    """

    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: _dt.datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "access_token", clean_secret_value(self.access_token, field="access_token")
        )
        if self.refresh_token is not None:
            object.__setattr__(
                self,
                "refresh_token",
                clean_secret_value(self.refresh_token, field="refresh_token"),
            )
        if self.expires_at is not None:
            if not isinstance(self.expires_at, _dt.datetime):
                raise InvalidArgumentError(
                    "expires_at must be a timezone-aware datetime",
                    details={"field": "expires_at", "reason": REASON_INVALID_TYPE},
                )
            if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
                raise InvalidArgumentError(
                    "expires_at must be timezone-aware",
                    details={"field": "expires_at", "reason": REASON_INVALID_DATETIME},
                )
            object.__setattr__(self, "expires_at", self.expires_at.astimezone(_dt.timezone.utc))

    @property
    def kind(self) -> CredentialKind:
        return CredentialKind.MERCADO


@dataclass(frozen=True, slots=True)
class ParisCredential:
    """kind=``paris`` 凭证（Paris API key 窄 DTO）。

    只含一个 secret 字段 ``api_key``；对应公开解析接口 ``paris_credentials_for(ref)``。
    """

    api_key: str = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_key", clean_secret_value(self.api_key, field="api_key"))

    @property
    def kind(self) -> CredentialKind:
        return CredentialKind.PARIS


CredentialDocument = AICredential | MercadoToken | ParisCredential


@dataclass(frozen=True, slots=True)
class CredentialMetadata:
    """inspect 的非敏感 metadata（不含 secret、不含 ref、不含路径）。

    ``modified_at`` 为 tz-aware datetime（来自文件 mtime）。公开序列化安全。
    """

    kind: CredentialKind
    schema: str
    byte_size: int
    modified_at: _dt.datetime

    def __post_init__(self) -> None:
        if not isinstance(self.kind, CredentialKind):
            raise TypeError("kind must be a CredentialKind member")
        if not isinstance(self.schema, str) or not self.schema:
            raise ValueError("schema must be a non-empty string")
        if not isinstance(self.byte_size, int) or self.byte_size < 0:
            raise ValueError("byte_size must be a non-negative int")
        if not isinstance(self.modified_at, _dt.datetime):
            raise TypeError("modified_at must be a datetime")
