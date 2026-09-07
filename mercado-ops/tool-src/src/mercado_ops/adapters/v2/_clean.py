"""Mercado Libre V2 Adapter 内部字段清洗与校验工具（私有，非公共面）。

规则语义与 S6-01 冻结的 ``commerce_ops.application.channel`` 内部清洗约定保持
一致（本包独立复制，避免跨包私有耦合；见仓库根 AGENTS.md 的包边界）：

- 身份/键 token：非空、去除首尾空白、拒绝控制字符与内部空白。
- 自由文本：允许空格与换行，拒绝其余控制字符；空值归一为 None（可选）或拒绝。
- 金额/数量：严格 ``int``（拒绝 bool/float/字符串），按语义要求正整数或非负。
- 标量映射：键为清洗后 token，值只允许 JSON 安全标量（str/int/bool）。
- 时间：只接受 tz-aware datetime（naive 属编程错误）。

失败抛 ``InvalidArgumentError``（details 只含 ``field`` 与稳定 ``reason``，
**不回显输入值**）。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
_FREE_TEXT_ALLOWED_CONTROL = frozenset("\t\n\r")

MAX_FREE_TEXT_LENGTH = 2000
MAX_SHORT_TEXT_LENGTH = 500
MAX_LONG_TEXT_LENGTH = 20000


class InvalidArgumentError(ValueError):
    """入参/清洗失败（稳定 ``details``，不回显输入值）。"""

    def __init__(self, message: str, *, details: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.details = dict(details)


def invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def clean_identity_token(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise invalid(field, "not_a_string", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise invalid(field, "empty", f"{field} must not be empty")
    if _CONTROL_RE.search(cleaned) is not None:
        raise invalid(field, "control_characters", f"{field} must not contain control characters")
    if _WHITESPACE_RE.search(cleaned) is not None:
        raise invalid(field, "whitespace", f"{field} must not contain whitespace")
    return cleaned


def clean_optional_identity_token(value: object, *, field: str) -> str | None:
    if value is None:
        return None
    return clean_identity_token(value, field=field)


def clean_optional_free_text(
    value: object,
    *,
    field: str,
    max_length: int = MAX_FREE_TEXT_LENGTH,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise invalid(field, "not_a_string", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        return None
    if any(
        (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in _FREE_TEXT_ALLOWED_CONTROL
        for ch in stripped
    ):
        raise invalid(field, "control_characters", f"{field} must not contain control characters")
    if len(stripped) > max_length:
        raise invalid(field, "too_long", f"{field} is too long")
    return stripped


def clean_required_free_text(
    value: object,
    *,
    field: str,
    max_length: int = MAX_SHORT_TEXT_LENGTH,
) -> str:
    cleaned = clean_optional_free_text(value, field=field, max_length=max_length)
    if cleaned is None:
        raise invalid(field, "empty", f"{field} must not be empty")
    return cleaned


def validate_positive_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise invalid(field, "not_an_integer", f"{field} must be an integer")
    if value <= 0:
        raise invalid(field, "not_positive", f"{field} must be a positive integer")
    return value


def validate_nonnegative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise invalid(field, "not_an_integer", f"{field} must be an integer")
    if value < 0:
        raise invalid(field, "negative", f"{field} must not be negative")
    return value


def ensure_aware_datetime(value: object, *, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise invalid(field, "not_a_datetime", f"{field} must be a datetime")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise invalid(field, "naive_datetime", f"{field} must be timezone-aware")
    return value


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso8601(value: datetime) -> str:
    return ensure_aware_datetime(value, field="value").isoformat()


def normalize_scalar_mapping(value: object, *, field: str) -> Mapping[str, Any]:
    """把标量映射清洗为不可变只读映射（键 token；值 str/int/bool）。"""
    if not isinstance(value, Mapping):
        raise invalid(field, "not_a_mapping", f"{field} must be a mapping")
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
                raise invalid(field, "empty_value", f"{field}.{key} must not be empty")
        else:
            raise invalid(
                field,
                "unsupported_value",
                f"{field} values must be str, int or bool",
            )
        result[key] = item
    return MappingProxyType(result)


def as_public(value: object) -> dict[str, Any]:
    """把 dataclass 公开字段转 JSON 安全 dict（仅 str/int/bool/None/列表）。"""
    import dataclasses

    if not dataclasses.is_dataclass(value):
        raise invalid("value", "not_a_dataclass", "as_public requires a dataclass")
    result: dict[str, Any] = {}
    for field_ in dataclasses.fields(value):  # type: ignore[arg-type]
        name = field_.name
        item = getattr(value, name)
        result[name] = _public_scalar(item)
    return result


def _public_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise invalid("value", "non_finite", "non-finite floats are not public-safe")
        return value
    if isinstance(value, (datetime,)):
        return to_iso8601(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _public_scalar(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_public_scalar(item) for item in value]
    if hasattr(value, "to_public"):
        return value.to_public()
    raise invalid("value", "unsupported_value", "value is not public-safe")


def canonical_json_bytes(document: Any) -> bytes:
    """严格 canonical JSON bytes（确定性：键排序、紧凑分隔、拒绝 float 语义见下）。

    本实现与 S6-01 ``payload.py`` 数值纪律一致：**拒绝 float**（渠道 payload 数值
    只来自确定性正式数据与用户操作），bool 与 int 严格区分，只接受 dict（键 str）/
    list/tuple/str/int/bool/None，datetime/bytes/任意对象一律拒绝。
    """
    return _serialize(document).encode("utf-8")


def _serialize(document: Any, *, depth: int = 0) -> str:
    if depth > 64:
        raise invalid("payload", "nesting_too_deep", "payload nesting is too deep")
    if isinstance(document, bool):
        return "true" if document else "false"
    if isinstance(document, int):
        return str(document)
    if isinstance(document, str):
        return json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    if document is None:
        return "null"
    if isinstance(document, Mapping):
        if any(isinstance(key, bool) or not isinstance(key, str) for key in document):
            raise invalid("payload", "invalid_key", "payload mapping keys must be strings")
        body = ",".join(
            json.dumps(key, ensure_ascii=False, separators=(",", ":"))
            + ":"
            + _serialize(item, depth=depth + 1)
            for key, item in sorted(document.items(), key=lambda pair: pair[0])
        )
        return "{" + body + "}"
    if isinstance(document, Sequence) and not isinstance(document, (str, bytes, bytearray)):
        body = ",".join(_serialize(item, depth=depth + 1) for item in document)
        return "[" + body + "]"
    raise invalid(
        "payload", "unsupported_value", "payload value is not canonical-serializable"
    )


def scalar_int(value: object) -> int | None:
    """把渠道观测标量确定性归一为 int；失败返回 None（调用方决定处理）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return int(value) if value.is_integer() else int(round(value))
    return None


def scalar_text(value: object) -> str | None:
    """把渠道观测标量确定性归一为 str；非文本返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return str(value)
    return None


def is_identifier_shaped(value: str, *, max_length: int = 160) -> bool:
    """稳定安全 token 形状判定（用于从渠道错误响应中只提取标识符）。

    只允许字母数字与少量标点，不含空白/控制字符；长度受限。
    """
    if not value or len(value) > max_length:
        return False
    return all(ch.isalnum() or ch in "._-[]:" for ch in value)
