"""credentials 包私有基础校验与稳定 reason token（非公开面，勿从此模块导入业务符号）。

本模块只含确定性词法/值校验与常量，**不做任何文件系统 IO**；对称地遵循
``application.contracts._tokens`` 与 ``application.contracts.files`` 的既有约定
（有意复制底层规则，避免私有符号跨模块耦合）。

冻结约束：

- ``credential_ref`` 为**单路径组件不透明 token**：模式
- ``credential_ref`` 为**单路径组件不透明 token**：模式
  ``^[A-Za-z0-9][A-Za-z0-9._-]{0,249}$``（与 payload_ref/identity token 同一
  规则；总长上限收紧为 250，保证映射文件名 ``<ref>.json`` ≤ 255 字节，兼容
  POSIX NAME_MAX）。不含 ``/``、``\\``、``:``、任意空白与控制字符，天然排除
  绝对路径与目录遍历形态。公开错误只带字段名与稳定 reason，**不回显输入值**。
- secret 字符串值（api key / access token / refresh token）：必须为 str，非空，
  长度 ≤ ``MAX_SECRET_CHARS``（4096，与 Provider Bearer key 上限一致），且不含
  任意空白与控制字符（fail-closed；带空白/控制符的值在构造/存储/读取三处一律拒绝，
  绝不静默裁剪）。
- ``expires_at``：只接受含时区的 ISO-8601 字符串，解析后归一为 UTC aware
  datetime；naive/不可解析一律拒绝（reason ``invalid_datetime``）。

稳定 reason token 集合冻结于本模块（新增须 Codex 审核），供 store/model/resolver
公开错误 details 复用，保证错误结构语言中性且不携带 ref/路径/secret 值。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
from typing import Any

from commerce_ops.application.contracts.errors import InvalidArgumentError

#: credential_ref 单路径组件模式（S7-01 合同 §2.1 冻结）：
#: ``^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$``，总长 ≤ 128；另显式拒绝精确值
#: ``.`` 与 ``..``。映射文件名 ``<ref>.json`` ≤ 133 字节，兼容 POSIX NAME_MAX。
_OPAQUE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: credential_ref 最大总长（128；合同 §2.1 冻结，不得放宽）。
MAX_CREDENTIAL_REF_CHARS = 128

#: 脱敏 ref 指纹保留的十六进制字符数（SHA-256 截断；不可逆、确定性）。
REF_FINGERPRINT_HEX_CHARS = 16

#: credentials 目录名（固定于 secrets_root 之下）。
CREDENTIALS_DIRNAME = "credentials"

#: 单份凭证文件读取上限：64 KiB。
MAX_CREDENTIAL_FILE_BYTES = 64 * 1024

#: 单个 secret 字符串最大字符数（4096，与 AI Provider Bearer key 上限一致）。
MAX_SECRET_CHARS = 4096

# ---------------------------------------------------------------------------
# 稳定 reason token（冻结；新增须 Codex 审核）。值统一小写、语言中性，不含路径
# 或输入值；只作为错误 details 的机器 token 使用。
# ---------------------------------------------------------------------------

REASON_NOT_INITIALIZED = "not_initialized"
REASON_SECRETS_ROOT_MISSING = "secrets_root_missing"
REASON_UNSAFE_SYMLINK = "unsafe_symlink"
REASON_NOT_A_DIRECTORY = "not_a_directory"
REASON_NOT_A_REGULAR_FILE = "not_a_regular_file"
REASON_UNSAFE_OWNER = "unsafe_owner"
REASON_UNSAFE_PERMISSIONS = "unsafe_permissions"
REASON_STORAGE_FAILURE = "storage_failure"
REASON_OUTCOME_UNKNOWN = "outcome_unknown"
REASON_TOO_LARGE = "too_large"
REASON_INVALID_UTF8 = "invalid_utf8"
REASON_INVALID_JSON = "invalid_json"
REASON_DUPLICATE_KEY = "duplicate_key"
REASON_NOT_OBJECT = "not_object"
REASON_UNKNOWN_SCHEMA = "unknown_schema"
REASON_UNKNOWN_KIND = "unknown_kind"
REASON_UNKNOWN_FIELD = "unknown_field"
REASON_MISSING_FIELD = "missing_field"
REASON_INVALID_TYPE = "invalid_type"
REASON_INVALID_CHARACTERS = "invalid_characters"
REASON_TOO_LONG = "too_long"
REASON_EMPTY = "empty"
REASON_INVALID_DATETIME = "invalid_datetime"
REASON_CORRUPT = "corrupt"
REASON_MISSING = "missing"
REASON_KIND_MISMATCH = "kind_mismatch"
REASON_EXPIRED = "expired"
REASON_ALREADY_EXISTS = "already_exists"
# 文件系统 IO 层其余失败统一 internal_error + storage_failure（见上）。


def validate_credential_ref(value: object) -> str:
    """校验 credential_ref 为单路径组件不透明 token；失败抛 InvalidArgumentError。

    合同 §2.1：模式 ``[A-Za-z0-9][A-Za-z0-9._-]{0,127}``（总长 ≤ 128）；拒绝
    ``/``、``\\``、``:``、任意空白、控制字符、精确值 ``.`` 与 ``..``（后两者
    同时不满足首字符规则，此处仍显式拒绝），以及绝对/相对路径形态；不做首尾
    空白剥离（带空白即非法）。公开错误不含输入值。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "credential_ref must be a string",
            details={"field": "credential_ref", "reason": REASON_INVALID_TYPE},
        )
    if not value:
        raise InvalidArgumentError(
            "credential_ref must not be empty",
            details={"field": "credential_ref", "reason": REASON_EMPTY},
        )
    if value in (".", ".."):
        raise InvalidArgumentError(
            "credential_ref must not be a dot or dot-dot reference",
            details={"field": "credential_ref", "reason": "invalid_token"},
        )
    if _OPAQUE_REF_RE.fullmatch(value) is None:
        raise InvalidArgumentError(
            "credential_ref must be an opaque single path component without "
            "separators, colons, whitespace or control characters",
            details={"field": "credential_ref", "reason": "invalid_token"},
        )
    return value


def ref_fingerprint(credential_ref: str) -> str:
    """ref 的不可逆脱敏指纹：SHA-256 后截断为 ``REF_FINGERPRINT_HEX_CHARS``
    个十六进制字符（确定性；不含任何可还原 ref 的信息）。

    ``credential_ref`` 必须已通过 ``validate_credential_ref``（调用方保证）。
    """
    digest = hashlib.sha256(credential_ref.encode("utf-8")).hexdigest()
    return digest[:REF_FINGERPRINT_HEX_CHARS]


def clean_secret_value(value: object, *, field: str) -> str:
    """清洗 secret 字符串值（拒绝非 str/空/超长/任意空白或控制字符）。

    与 AI Provider 对 Bearer key 的约束一致：值不得含任意空白或控制字符，
    且**不做任何裁剪**——带空白即非法，避免静默改变 secret。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": REASON_INVALID_TYPE},
        )
    if not value:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": REASON_EMPTY},
        )
    if len(value) > MAX_SECRET_CHARS:
        raise InvalidArgumentError(
            f"{field} must not exceed {MAX_SECRET_CHARS} characters",
            details={"field": field, "reason": REASON_TOO_LONG},
        )
    for ch in value:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise InvalidArgumentError(
                f"{field} must not contain whitespace or control characters",
                details={"field": field, "reason": REASON_INVALID_CHARACTERS},
            )
    return value


def parse_iso_datetime_value(value: object, *, field: str) -> _dt.datetime:
    """把 ISO-8601 字符串解析为 UTC aware datetime（拒绝 naive/不可解析值）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be an ISO-8601 string",
            details={"field": field, "reason": REASON_INVALID_TYPE},
        )
    try:
        parsed = _dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidArgumentError(
            f"{field} must be a valid ISO-8601 timestamp",
            details={"field": field, "reason": REASON_INVALID_DATETIME},
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidArgumentError(
            f"{field} must carry a timezone offset",
            details={"field": field, "reason": REASON_INVALID_DATETIME},
        )
    return parsed.astimezone(_dt.timezone.utc)


def format_iso_datetime(value: _dt.datetime) -> str:
    """把 aware datetime 归一化为 UTC ISO-8601 字符串（确定性公开/存储格式）。"""
    return value.astimezone(_dt.timezone.utc).isoformat()


def now_utc() -> _dt.datetime:
    """当前 UTC 时间（tz-aware），用于显式过期判定。"""
    return _dt.datetime.now(_dt.timezone.utc)


def ensure_absolute_lexical_root(value: object) -> str:
    """词法规范化 secrets_root：绝对路径、无控制字符、规范化返回。

    只做词法处理（**不解析符号链接、不读目录、不创建**）；相对路径/空值/含
    控制字符一律抛 InvalidArgumentError，错误不回显路径值。
    """
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "secrets_root must be a filesystem path string",
            details={"field": "secrets_root", "reason": REASON_INVALID_TYPE},
        )
    if not value:
        raise InvalidArgumentError(
            "secrets_root must not be empty",
            details={"field": "secrets_root", "reason": REASON_EMPTY},
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise InvalidArgumentError(
            "secrets_root must not contain control characters",
            details={"field": "secrets_root", "reason": REASON_INVALID_CHARACTERS},
        )
    if not os.path.isabs(value):
        raise InvalidArgumentError(
            "secrets_root must be an absolute path",
            details={"field": "secrets_root", "reason": "not_absolute"},
        )
    return os.path.normpath(value)


def mapping_reason(error: InvalidArgumentError) -> str:
    """取 InvalidArgumentError details 中的 reason token（未知时回落 corrupt）。

    内部使用：模型/读取失败映射为稳定 reason 时复用输入校验的原因；绝不读取
    或回显任何值。
    """
    reason: Any = error.details.get("reason")
    return reason if isinstance(reason, str) and reason else REASON_CORRUPT
