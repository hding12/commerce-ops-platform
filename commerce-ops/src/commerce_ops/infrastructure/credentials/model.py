"""Credentials 数据模型与文档编解码（S7-01 合同 §2.2）。

凭证文档 = ``secrets_root/credentials/<ref>.json`` 中的**单个 JSON object**，
公共外壳与嵌套 secret 字段集合按合同严格固定：

.. code-block:: json

   {
     "schema_version": 1,
     "kind": "ai_api_key | mercado_libre_oauth | paris_api",
     "secret": { ... }
   }

- 顶层只允许 ``schema_version``（整型 == ``CREDENTIAL_SCHEMA_VERSION`` 1）、
  ``kind`` 与 ``secret``（object）；任何其它键一律未知键拒绝。
- ``secret`` 字段集合按 kind 严格固定：
  - ``ai_api_key``：``api_key``。
  - ``mercado_libre_oauth``：``access_token``（必填），可选 ``refresh_token``、
    ``expires_at``（ISO-8601 带时区）、``client_id``、``client_secret``。
  - ``paris_api``：``public_api_key``（必填），可选 ``pim_bff_api_key``。
  - ``base_url``/``seller_id``/site/country 等非敏感配置不属于凭证文件（存
    Channel Account ``config_profile``），不得写入 secret。

约束与不变量：

- 读取/解码：拒绝非 UTF-8、顶层非 object、**任意层级**重复键与非有限数值常量、
  未知/缺失键、``schema_version``/``kind`` 值漂移、secret 非 object、以及字段
  空值/控制字符/类型漂移。内部以 ``_InvalidDocument``（携带稳定 reason）失败，
  由存储层映射为稳定 ConfigurationError；公开错误不回显 ref/路径/secret/正文。
- 编码：只接受三个不可变 DTO 之一，输出确定性规范 JSON（``sort_keys`` + 紧凑
  分隔符 + UTF-8），同对象必同字节；None 可选字段不写入。
- 三个 DTO 不可变且 secret 字段 ``repr=False``；``expires_at`` 为 UTC aware
  datetime。Mercado Resolver 只按“未明确过期”返回 access_token，不做刷新。
- ``CredentialMetadata`` 是 inspect 的非敏感输出：ref 脱敏指纹（SHA-256 截断）、
  存在性、kind、schema、权限状态与更新时间；不含原 ref/路径/secret 值。
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import (
    MAX_CREDENTIAL_FILE_BYTES,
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
    REASON_TOO_LARGE,
    REASON_TOO_LONG,
    REASON_UNKNOWN_FIELD,
    REASON_UNKNOWN_KIND,
    REASON_UNKNOWN_SCHEMA,
    mapping_reason,
)

#: 文档 schema_version（合同 §2.2 冻结整型标识）。
CREDENTIAL_SCHEMA_VERSION: Final[int] = 1

#: 顶层外壳允许的键（冻结；新增须 Codex 审核）。
_TOP_LEVEL_FIELDS = frozenset({"schema_version", "kind", "secret"})


class CredentialKind(StrEnum):
    """凭证 kind（合同 §2.2 冻结白名单）。"""

    AI_API_KEY = "ai_api_key"
    MERCADO_LIBRE_OAUTH = "mercado_libre_oauth"
    PARIS_API = "paris_api"


#: kind → secret 必填字段（冻结）。
_SECRET_REQUIRED: dict[CredentialKind, frozenset[str]] = {
    CredentialKind.AI_API_KEY: frozenset({"api_key"}),
    CredentialKind.MERCADO_LIBRE_OAUTH: frozenset({"access_token"}),
    CredentialKind.PARIS_API: frozenset({"public_api_key"}),
}
#: kind → secret 可选字段（冻结）。
_SECRET_OPTIONAL: dict[CredentialKind, frozenset[str]] = {
    CredentialKind.AI_API_KEY: frozenset(),
    CredentialKind.MERCADO_LIBRE_OAUTH: frozenset(
        {"refresh_token", "expires_at", "client_id", "client_secret"}
    ),
    CredentialKind.PARIS_API: frozenset({"pim_bff_api_key"}),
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
    """任意层级重复键一律拒绝（json.loads 对每个嵌套 object 调用本 hook）。"""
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


def _ensure_datetime(value: object, *, field: str) -> _dt.datetime:
    """expires_at：按 ISO-8601 解析（须带时区）；None/非 str 一律 invalid_type。

    调用方只在字段**存在**时调用本函数；显式 null 同样按类型漂移拒绝。"""
    if not isinstance(value, str):
        _fail(REASON_INVALID_TYPE, field=field)
    try:
        return parse_iso_datetime_value(value, field=field)
    except InvalidArgumentError as exc:
        _fail(mapping_reason(exc), field=field)


def _ensure_secret_string(value: object, *, field: str) -> str:
    """把文档 secret 字段值清洗为 str；空值/控制字符/类型/长度漂移 → 稳定 reason。"""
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

    只做语义校验：不要求规范序列化形态（允许键序/空白差异），但顶层外壳、
    schema_version/kind 值、secret 字段集合与字段类型/内容必须与合同完全一致。
    """
    data = _decode_strict_object(content)
    unknown = set(data) - _TOP_LEVEL_FIELDS
    if unknown:
        # 未知键原文属于凭证正文，**绝不回显**：details 只保留稳定 reason。
        _fail(REASON_UNKNOWN_FIELD)
    missing = _TOP_LEVEL_FIELDS - set(data)
    if missing:
        # 缺失字段名来自冻结白名单（静态、可回显），用于运维定位。
        _fail(REASON_MISSING_FIELD, field=sorted(missing)[0])
    schema_value = data["schema_version"]
    if not isinstance(schema_value, int) or isinstance(schema_value, bool):
        _fail(REASON_INVALID_TYPE, field="schema_version")
    if schema_value != CREDENTIAL_SCHEMA_VERSION:
        _fail(REASON_UNKNOWN_SCHEMA, field="schema_version")
    kind = _require_kind_value(data.get("kind"))
    secret = data.get("secret")
    if not isinstance(secret, dict):
        _fail(REASON_INVALID_TYPE, field="secret")
    required = _SECRET_REQUIRED[kind]
    optional = _SECRET_OPTIONAL[kind]
    allowed = required | optional
    secret_unknown = set(secret) - allowed
    if secret_unknown:
        # 未知键原文属于凭证正文，**绝不回显**：details 只保留稳定 reason。
        _fail(REASON_UNKNOWN_FIELD)
    secret_missing = required - set(secret)
    if secret_missing:
        _fail(REASON_MISSING_FIELD, field=sorted(secret_missing)[0])
    if kind is CredentialKind.AI_API_KEY:
        return AICredential(api_key=_ensure_secret_string(secret["api_key"], field="api_key"))
    if kind is CredentialKind.PARIS_API:
        return ParisCredential(
            public_api_key=_ensure_secret_string(secret["public_api_key"], field="public_api_key"),
            pim_bff_api_key=_optional_present_secret(secret, "pim_bff_api_key"),
        )
    access_token = _ensure_secret_string(secret["access_token"], field="access_token")
    refresh_token = _optional_present_secret(secret, "refresh_token")
    client_id = _optional_present_secret(secret, "client_id")
    client_secret = _optional_present_secret(secret, "client_secret")
    expires_at = None
    if "expires_at" in secret:
        expires_at = _ensure_datetime(secret["expires_at"], field="expires_at")
    return MercadoToken(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        client_id=client_id,
        client_secret=client_secret,
    )


def _optional_present_secret(data: dict[str, Any], key: str) -> str | None:
    """可选 secret 字段：**字段不存在**才映射 None；存在但值为 null/非 str 一律
    按类型漂移拒绝（合同拒绝空值与类型漂移，显式 null 不得当作 omitted）。"""
    if key not in data:
        return None
    return _ensure_secret_string(data[key], field=key)


def parse_document(raw: bytes) -> CredentialDocument:
    """公开窄解析接口（供 Admin CLI 等写入口校验使用，**避免复制 JSON schema**）。

    与读取路径复用**同一份**严格解码规则（``decode_document``）：UTF-8、任意层级
    重复键、未知键（不回显原文）、缺失键、schema_version/kind/secret 漂移等全部
    一致；并强制单文档 64 KiB 上限。失败映射为不泄密的 ``InvalidArgumentError``：
    message 为固定文案，details 只含稳定 reason（+来自冻结白名单的 field），
    str/repr/details **不含正文内容或未知键原文**。
    """
    if not isinstance(raw, bytes):
        raise InvalidArgumentError(
            "credential document must be bytes",
            details={"reason": REASON_INVALID_TYPE},
        )
    if len(raw) > MAX_CREDENTIAL_FILE_BYTES:
        raise InvalidArgumentError(
            "credential document exceeds the size limit",
            details={"reason": REASON_TOO_LARGE},
        )
    try:
        return decode_document(raw)
    except _InvalidDocument as exc:
        details: dict[str, str] = {"reason": exc.reason}
        if exc.field is not None:
            details["field"] = exc.field
        raise InvalidArgumentError("credential document is not usable", details=details) from None


def encode_document(credential: "AICredential | MercadoToken | ParisCredential") -> bytes:
    """把已解析 DTO 编码为确定性规范 JSON 字节（存储唯一形态）。"""
    return json.dumps(_document_mapping(credential), sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _document_mapping(
    credential: "AICredential | MercadoToken | ParisCredential",
) -> dict[str, object]:
    """DTO → 合同外壳字典（None 可选字段不写入 secret）。"""
    if isinstance(credential, AICredential):
        return {
            "schema_version": CREDENTIAL_SCHEMA_VERSION,
            "kind": CredentialKind.AI_API_KEY.value,
            "secret": {"api_key": credential.api_key},
        }
    if isinstance(credential, ParisCredential):
        secret: dict[str, str] = {"public_api_key": credential.public_api_key}
        if credential.pim_bff_api_key is not None:
            secret["pim_bff_api_key"] = credential.pim_bff_api_key
        return {
            "schema_version": CREDENTIAL_SCHEMA_VERSION,
            "kind": CredentialKind.PARIS_API.value,
            "secret": secret,
        }
    if isinstance(credential, MercadoToken):
        secret = {"access_token": credential.access_token}
        if credential.refresh_token is not None:
            secret["refresh_token"] = credential.refresh_token
        if credential.expires_at is not None:
            secret["expires_at"] = format_iso_datetime(credential.expires_at)
        if credential.client_id is not None:
            secret["client_id"] = credential.client_id
        if credential.client_secret is not None:
            secret["client_secret"] = credential.client_secret
        return {
            "schema_version": CREDENTIAL_SCHEMA_VERSION,
            "kind": CredentialKind.MERCADO_LIBRE_OAUTH.value,
            "secret": secret,
        }
    raise TypeError("credential must be an AICredential, MercadoToken or ParisCredential")


def kind_of(credential: object) -> CredentialKind:
    """返回已解析 DTO 的 kind；未知类型抛 TypeError（编程错误）。"""
    if isinstance(credential, AICredential):
        return CredentialKind.AI_API_KEY
    if isinstance(credential, MercadoToken):
        return CredentialKind.MERCADO_LIBRE_OAUTH
    if isinstance(credential, ParisCredential):
        return CredentialKind.PARIS_API
    raise TypeError("credential must be an AICredential, MercadoToken or ParisCredential")


def _secret_field(value: object, *, field: str) -> str:
    return clean_secret_value(value, field=field)


# ---------------------------------------------------------------------------
# 公开 DTO（不可变；secret 字段 repr=False，repr 不泄漏 secret）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AICredential:
    """kind=``ai_api_key`` 凭证：AI Provider 的 Bearer API key。

    对应公开解析接口 ``resolve(ref)``。只含一个 secret 字段 ``api_key``。
    """

    api_key: str = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_key", _secret_field(self.api_key, field="api_key"))

    @property
    def kind(self) -> CredentialKind:
        return CredentialKind.AI_API_KEY


@dataclass(frozen=True, slots=True)
class MercadoToken:
    """kind=``mercado_libre_oauth`` 凭证（Mercado OAuth 窄 DTO）。

    ``access_token`` 必填；``refresh_token``/``expires_at``/``client_id``/
    ``client_secret`` 可选（``expires_at`` 为 tz-aware datetime）。Resolve 侧
    只返回未明确过期的 access_token；本 DTO 不承担刷新语义。
    """

    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: _dt.datetime | None = None
    client_id: str | None = field(default=None, repr=False)
    client_secret: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "access_token", _secret_field(self.access_token, field="access_token")
        )
        if self.refresh_token is not None:
            object.__setattr__(
                self, "refresh_token", _secret_field(self.refresh_token, field="refresh_token")
            )
        if self.client_id is not None:
            object.__setattr__(self, "client_id", _secret_field(self.client_id, field="client_id"))
        if self.client_secret is not None:
            object.__setattr__(
                self, "client_secret", _secret_field(self.client_secret, field="client_secret")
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
        return CredentialKind.MERCADO_LIBRE_OAUTH


@dataclass(frozen=True, slots=True)
class ParisCredential:
    """kind=``paris_api`` 凭证（Paris API key 窄 DTO）。

    ``public_api_key`` 必填；``pim_bff_api_key`` 可选——两者在 DTO 中分字段
    表达，调用方/装配方可区分 Public API 与 PIM BFF 两套 key。
    """

    public_api_key: str = field(repr=False)
    pim_bff_api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "public_api_key",
            _secret_field(self.public_api_key, field="public_api_key"),
        )
        if self.pim_bff_api_key is not None:
            object.__setattr__(
                self,
                "pim_bff_api_key",
                _secret_field(self.pim_bff_api_key, field="pim_bff_api_key"),
            )

    @property
    def kind(self) -> CredentialKind:
        return CredentialKind.PARIS_API


CredentialDocument = AICredential | MercadoToken | ParisCredential


class CredentialPermissionStatus(StrEnum):
    """inspect 权限状态稳定 token（冻结；新增须 Codex 审核）。

    ``OK`` 表示凭证路径（目录/文件）属主与权限合规；其余 token 精确对应
    fail-closed 拒绝原因，供运维 inspect 直接展示。
    """

    OK = "ok"
    NOT_INITIALIZED = "not_initialized"
    NOT_A_DIRECTORY = "not_a_directory"
    NOT_A_REGULAR_FILE = "not_a_regular_file"
    UNSAFE_SYMLINK = "unsafe_symlink"
    UNSAFE_OWNER = "unsafe_owner"
    UNSAFE_PERMISSIONS = "unsafe_permissions"


@dataclass(frozen=True, slots=True)
class CredentialMetadata:
    """inspect 的非敏感 metadata（S7-01 合同 §2.3）。

    只含：脱敏 ref 指纹（SHA-256 截断，确定性）、存在性、kind、schema
    （即文档 ``schema_version`` 值）、权限状态与更新时间；**不含**原 ref、解析
    路径或任何 secret 值。文件存在但损坏/过大/不安全时 kind/schema 为 None，
    由 permission_status 表达原因；文件缺失时 exists=False。
    """

    ref_fingerprint: str
    exists: bool
    kind: CredentialKind | None
    schema_version: int | None
    permission_status: CredentialPermissionStatus
    updated_at: _dt.datetime | None

    @property
    def schema(self) -> int | None:
        """schema 别名：与 ``schema_version`` 同值（即文档 schema_version）。"""
        return self.schema_version

    def __post_init__(self) -> None:
        if not isinstance(self.ref_fingerprint, str) or not self.ref_fingerprint:
            raise ValueError("ref_fingerprint must be a non-empty string")
        if not isinstance(self.exists, bool):
            raise TypeError("exists must be a bool")
        if self.kind is not None and not isinstance(self.kind, CredentialKind):
            raise TypeError("kind must be a CredentialKind member or None")
        if self.schema_version is not None and self.schema_version != CREDENTIAL_SCHEMA_VERSION:
            raise ValueError("schema_version must equal the frozen schema version or be None")
        if not isinstance(self.permission_status, CredentialPermissionStatus):
            raise TypeError("permission_status must be a CredentialPermissionStatus member")
        if self.updated_at is not None and not isinstance(self.updated_at, _dt.datetime):
            raise TypeError("updated_at must be a datetime or None")
