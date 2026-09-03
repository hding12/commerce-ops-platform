"""合同层内部字段清洗工具（非公共面，勿从此模块导入业务符号）。

统一约定（所有失败均抛 ``InvalidArgumentError``，details 只含字段名与稳定 reason，
不包含用户输入值，避免把任意输入回显进公开结构）：

- 身份/token 字段：非空、去除首尾空白、拒绝**任意**控制字符（含换行）。
- 自由文本（reason 等）：允许换行（``\\t/\\n/\\r``），仍拒绝其余控制字符；
  空值归一为 None，带最大长度。
- 操作 token：稳定机器码，模式 ``^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$``
  （如 ``product.apply``），不允许空格。
"""

from __future__ import annotations

import re

from .errors import InvalidArgumentError

_OPERATION_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_MAX_FREE_TEXT = 2000
_FREE_TEXT_ALLOWED_CONTROL = frozenset("\t\n\r")


def _has_any_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _has_forbidden_free_text_control(value: str) -> bool:
    return any(
        (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in _FREE_TEXT_ALLOWED_CONTROL
        for ch in value
    )


def clean_required_token(value: object, *, field: str) -> str:
    """必填 token：非空、无首尾空白、无任何控制字符。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if _has_any_control(stripped):
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            details={"field": field, "reason": "control_characters"},
        )
    return stripped


def clean_optional_token(value: object, *, field: str) -> str | None:
    """可选 token：None 原样返回；否则按必填规则清洗。"""
    if value is None:
        return None
    return clean_required_token(value, field=field)


def clean_free_text(value: object, *, field: str, max_length: int = _MAX_FREE_TEXT) -> str | None:
    """可选自由文本（reason 等）：允许换行；空值归一为 None；限制长度。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        return None
    if _has_forbidden_free_text_control(stripped):
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            details={"field": field, "reason": "control_characters"},
        )
    if len(stripped) > max_length:
        raise InvalidArgumentError(
            f"{field} is too long",
            details={"field": field, "reason": "too_long"},
        )
    return stripped


def validate_operation_token(value: object, *, field: str = "operation") -> str:
    """操作 token：稳定机器码，不允许空格。"""
    token = clean_required_token(value, field=field)
    if _OPERATION_TOKEN_RE.fullmatch(token) is None:
        raise InvalidArgumentError(
            "invalid operation token",
            details={"field": field, "reason": "invalid_operation_token"},
        )
    return token
