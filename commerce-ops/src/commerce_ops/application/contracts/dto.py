"""合同 DTO 的公开序列化约定（S1-01）。

用途（V2 设计 5.4）：Domain Model 不直接序列化给 Web/CLI 等入口。本模块提供：

- ``utc_now`` / ``ensure_aware_datetime`` / ``to_iso8601``：所有合同 DTO 的时间统一
  使用 timezone-aware datetime，公开输出规范化为 UTC ISO-8601 字符串。
- ``as_public``：把标量 / 枚举 / tz-aware datetime / frozen dataclass / 容器递归转换为
  JSON 安全（可公开）结构；遇到 bytes、Path、任意对象等不可公开类型时抛 ``TypeError``，
  错误信息不含对象内容（不泄漏 repr/路径/秘密值）。

约定：

- 正式 DTO 一律不可变（``@dataclass(frozen=True, slots=True)`` 或等价），
  ``details``/``metadata`` 等不得保留调用方的可变引用（构造时深拷贝或冻结）。
- 时间只接受 timezone-aware datetime，禁止 naive datetime。
- 本模块只用 Python 标准库，不依赖任何第三方库。
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import enum
import math
from collections.abc import Mapping
from typing import Any


def utc_now() -> _dt.datetime:
    """返回 timezone-aware 的当前 UTC 时间。"""
    return _dt.datetime.now(_dt.timezone.utc)


def ensure_aware_datetime(value: _dt.datetime, *, field: str = "value") -> _dt.datetime:
    """要求 ``value`` 为 timezone-aware datetime，否则抛异常（编程错误，信息不含值）。"""
    if not isinstance(value, _dt.datetime):
        raise TypeError(f"{field} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value


def to_iso8601(value: _dt.datetime) -> str:
    """把 tz-aware datetime 规范化为 UTC ISO-8601 字符串（公开结构用）。"""
    value = ensure_aware_datetime(value)
    return value.astimezone(_dt.timezone.utc).isoformat()


def as_public(value: Any) -> Any:
    """把合同值转换为 JSON 安全公开结构（递归、确定性）。

    支持：None、bool/int/float/str（有限 float）、tz-aware datetime、``enum.Enum``、
    frozen dataclass、dict（键必须为 str）、list/tuple、set/frozenset。
    集合按公开值排序以保证确定性；其余不可公开类型一律抛 ``TypeError``。
    """
    if isinstance(value, enum.Enum):
        # 必须在 str/int 分支之前判断：StrEnum/IntEnum 成员是其基类的子类。
        member_value = value.value
        if member_value is None or isinstance(member_value, (bool, int, float, str)):
            if isinstance(member_value, float) and not math.isfinite(member_value):
                raise TypeError("non-finite float is not public-serializable")
            return member_value
        return value.name
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TypeError("non-finite float is not public-serializable")
        return value
    if isinstance(value, _dt.datetime):
        return to_iso8601(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: as_public(getattr(value, field.name))
            for field in dataclasses.fields(value)
            if not field.name.startswith("_")
        }
    if isinstance(value, Mapping):
        return {_require_str_key(key): as_public(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        items = [as_public(item) for item in value]
        try:
            return sorted(items, key=repr)
        except TypeError:  # pragma: no cover - 仅防御混合不可比元素
            return items
    if isinstance(value, (list, tuple)):
        return [as_public(item) for item in value]
    raise TypeError("value is not public-serializable")


def _require_str_key(key: Any) -> str:
    if not isinstance(key, str):
        raise TypeError("public mapping keys must be strings")
    return key
