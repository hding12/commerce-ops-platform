"""``commerce_ops.application.channel`` 内部字段清洗与校验工具（非公共面）。

本模块是**私有内部模块**：业务符号从 ``channel/__init__.py`` 导入，不允许从这里
导入业务符号。规则与既有合同层（``application/contracts/_tokens``、S5-01A 库存合同
内部副本）保持一致，本包有意复制以避免跨包私有耦合。

统一约定（失败抛 ``InvalidArgumentError``；``details`` 只含 ``field`` 与稳定
``reason``，**不回显输入值**，公开消息与 repr 不泄漏用户内容）：

- 身份/键 token（``plan_id``/``listing_key``/``internal_sku``/``submission_id``/
  ``attempt_id``/``channel_account_key``/``member_key``…）：非空、去除首尾空白、
  拒绝任意控制字符与内部空白。
- 自由文本（reason/note/description 等）：允许空格与换行，拒绝其余控制字符，
  空值归一为 None（可选）或拒绝（必填），带最大长度。
- 金额/数量：必须是**严格 int**（拒绝 ``bool``/``float``/字符串），并按语义要求
  正整数或非负整数。
- 标量映射（``config_profile``/``attributes``/``observed_values``）：键为清洗后
  token，值只允许 JSON 安全标量（str/int/bool），保存为不可变 ``MappingProxyType``。
- 时区：时间只接受 tz-aware datetime（naive 属编程错误，抛 ``ValueError``）。

本模块只使用 Python 标准库与既有 ``application.contracts`` 错误模型。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from commerce_ops.application.contracts.errors import InvalidArgumentError

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
_FREE_TEXT_ALLOWED_CONTROL = frozenset("\t\n\r")

# 与 contracts._tokens 一致的自由文本上限。
MAX_FREE_TEXT_LENGTH = 2000
# 标题/短文本上限。
MAX_SHORT_TEXT_LENGTH = 500
# 渠道内容（描述等长文本）上限。
MAX_LONG_TEXT_LENGTH = 20000


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """构造带稳定 details（field+reason）的 InvalidArgumentError。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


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
    max_length: int = MAX_FREE_TEXT_LENGTH,
) -> str | None:
    """可选自由文本（reason/note…）：允许空格与换行；空值归一为 None。"""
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
    max_length: int = MAX_SHORT_TEXT_LENGTH,
) -> str:
    """必填自由文本（display_name/title…）：允许空格；拒绝其余控制字符。"""
    cleaned = clean_optional_free_text(value, field=field, max_length=max_length)
    if cleaned is None:
        raise _invalid(field, "empty", f"{field} must not be empty")
    return cleaned


def validate_positive_int(value: object, *, field: str) -> int:
    """严格正整数（拒绝 bool/float/字符串/0/负数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, "not_an_integer", f"{field} must be an integer")
    if value <= 0:
        raise _invalid(field, "not_positive", f"{field} must be a positive integer")
    return value


def validate_nonnegative_int(value: object, *, field: str) -> int:
    """严格非负整数（拒绝 bool/float/字符串/负数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, "not_an_integer", f"{field} must be an integer")
    if value < 0:
        raise _invalid(field, "negative", f"{field} must not be negative")
    return value


def normalize_scalar_mapping(value: object, *, field: str) -> Mapping[str, Any]:
    """把标量映射清洗为不可变只读映射。

    值只允许 ``str``/``int``（拒绝 bool）/``bool``；映射键必须是清洗后 token；
    返回 ``MappingProxyType``（不可变、可哈希序列化确定性）。整型不接受 bool 混淆。
    """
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
            item = clean_optional_free_text(item, field=key, max_length=MAX_LONG_TEXT_LENGTH)
            if item is None:
                raise _invalid(field, "empty_value", f"{field}.{key} must not be empty")
        else:
            raise _invalid(
                field,
                "unsupported_value",
                f"{field} values must be str, int or bool",
            )
        result[key] = item
    return MappingProxyType(result)


@dataclass(frozen=True, slots=True)
class _SecretLikeKeyDetector:
    """（内部）敏感键模式检测：config_profile 等**非敏感**字段拒绝敏感命名键。"""

    sensitive_key_patterns: tuple[str, ...]

    def matches(self, key: str) -> bool:
        lowered = key.lower().replace("_", "").replace("-", "")
        return any(pattern in lowered for pattern in self.sensitive_key_patterns)


# config_profile 属于**非敏感**账号默认发布配置（V2 12.1），结构上拒绝形如
# token/secret/password/credential/auth/private_key 的敏感命名键，从源头保证
# 「合同与 repr/public 输出不得承载 secret」的硬约束。
SENSITIVE_KEY_PATTERNS = _SecretLikeKeyDetector(
    (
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
)


def ensure_no_sensitive_keys(mapping: Mapping[str, Any], *, field: str) -> None:
    """拒绝敏感命名键（键名含 token/secret/…），错误不含键值。"""
    for key in mapping:
        if SENSITIVE_KEY_PATTERNS.matches(key):
            raise _invalid(
                field,
                "sensitive_key",
                f"{field} must not carry sensitive values",
            )
