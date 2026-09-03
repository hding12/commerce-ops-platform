"""core.v2 字段系统纯值对象与确定性继承链（S2-01A）。

冻结内容（依据任务合同与 V2 设计 8.2/8.3、9.4）：

- ``FormalText``：locale 固定为 es-CL 的正式文本；中文只允许作为 explanation_zh
  等说明元数据，绝不进入正式值（Han/CJK 字符被确定性拒绝）。
- ``FieldValue``：四态（UNSET/INHERIT/VALUE/NOT_APPLICABLE）声明值。只有
  ``VALUE`` 可携带值（``value``）与审核用原始输入（``raw_input``）；其余状态
  拒绝业务值；禁止以 None、空字符串或魔法文本替代状态。
- ``EffectiveFieldValue`` 与 ``resolve_field_chain``：解析后的有效值对象与纯
  确定性继承解析（叶子→根 最近显式层生效）。本任务**不嵌入 Product Type 规则**
  （字段类型/必填/允许状态等由 S2-01B Registry 提供），只提供其依赖的纯值对象。
- 本模块只使用 Python 标准库。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from .enums import EffectiveState, FieldScope, FieldState, Locale
from .errors import InvalidArgumentError

# 从根作用域到叶子作用域的声明顺序（PRODUCT → STYLE → VARIANT）。
SCOPE_CHAIN: Final[tuple[FieldScope, ...]] = (
    FieldScope.PRODUCT,
    FieldScope.STYLE,
    FieldScope.VARIANT,
)

_FORMAL_TEXT_MAX: Final[int] = 300
_RAW_INPUT_MAX: Final[int] = 2000
_LIST_TOKEN_MAX: Final[int] = 64

# CJK 判定范围：Han（含扩展）与常见中文标点/全角形式。es-CL 正式值不得含之。
_CJK_RANGES: Final[tuple[tuple[int, int], ...]] = (
    (0x2E80, 0x2EFF),   # CJK 部首补充
    (0x3000, 0x303F),   # CJK 符号与标点
    (0x3400, 0x4DBF),   # 扩展 A
    (0x4E00, 0x9FFF),   # 统一表意文字
    (0xF900, 0xFAFF),   # 兼容表意文字
    (0xFF00, 0xFFEF),   # 全角形式
    (0x20000, 0x2FA1F), # 扩展 B 及以后
)


def contains_cjk(text: str) -> bool:
    """判定文本是否含 CJK 字符（用于拒绝中文进入 es-CL 正式值）。"""
    return any(lo <= ord(ch) <= hi for ch in text for lo, hi in _CJK_RANGES)


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def clean_es_cl_text(value: object, *, field: str, max_length: int) -> str:
    """es-CL 正式文本清洗：trim、拒绝控制字符与 CJK、压缩内部空白。

    失败统一抛 ``InvalidArgumentError``（field/code/message，不回显大文本）。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError("formal text must be a string",
                                   field=field, details={"reason": "invalid_type"})
    if _has_control(value):
        raise InvalidArgumentError("formal text must not contain control characters",
                                   field=field, details={"reason": "control_chars"})
    normalized = " ".join(value.split())
    if not normalized:
        raise InvalidArgumentError("formal text must not be empty",
                                   field=field, details={"reason": "empty"})
    if contains_cjk(normalized):
        raise InvalidArgumentError(
            "formal value must be Spanish (es-CL); Chinese is only allowed as "
            "explanation metadata",
            field=field, details={"reason": "non_es_cl_text"})
    if len(normalized) > max_length:
        raise InvalidArgumentError("formal text is too long",
                                   field=field, details={"reason": "too_long"})
    return normalized


def _clean_raw_input(value: object, *, field: str) -> str:
    """原始输入（审核用）：允许换行/制表符，拒绝其余控制字符与过短/过长文本。

    原始输入可含中文/西语混合自然语言（V2 设计 9.4），因此不做语言限制。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError("raw input must be a string",
                                   field=field, details={"reason": "invalid_type"})
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError("raw input must not be empty",
                                   field=field, details={"reason": "empty"})
    if any((ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r"
           for ch in stripped):
        raise InvalidArgumentError("raw input must not contain control characters",
                                   field=field, details={"reason": "control_chars"})
    if len(stripped) > _RAW_INPUT_MAX:
        raise InvalidArgumentError("raw input is too long",
                                   field=field, details={"reason": "too_long"})
    return stripped


@dataclass(frozen=True, slots=True)
class FormalText:
    """正式文本值：locale 固定标记为 es-CL（当前唯一允许的语言）。

    用于正式商品名称与 ``FieldValue`` 的文本 VALUE；``value`` 为规范 es-CL 文本。
    中文只能作为 explanation_zh 等说明元数据，不能出现在本对象中。
    """

    value: str
    locale: Locale = Locale.ES_CL

    def __post_init__(self) -> None:
        if not isinstance(self.locale, Locale):
            raise InvalidArgumentError("locale must be a Locale member",
                                       field="locale",
                                       details={"reason": "invalid_type"})
        if self.locale is not Locale.ES_CL:
            raise InvalidArgumentError(
                "formal text currently only supports es-CL; Chinese is only "
                "allowed as explanation metadata",
                field="locale", details={"reason": "unsupported_locale"})
        cleaned = clean_es_cl_text(self.value, field="value",
                                   max_length=_FORMAL_TEXT_MAX)
        object.__setattr__(self, "value", cleaned)


# ---------------------------------------------------------------------------
# 声明值 FieldValue
# ---------------------------------------------------------------------------

_SCALAR_TYPES: Final[tuple[type, ...]] = (bool, int, float, str)


def _normalize_declared_value(value: object, *, field: str) -> object:
    """规范化 ``VALUE`` 声明值并做严格类型/内容校验。

    允许域（S2-01A 冻结）：``FormalText``（正式文本，自带 es-CL 标记）、
    JSON 安全标量（bool/int/finite-float）、以及由标量组成的非空列表
    （列表元素为规范 token/候选项；字符串元素同样必须是 es-CL 正式内容）。
    dict/嵌套容器/None/任意对象一律 fail-closed。
    """
    if isinstance(value, FormalText):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgumentError("field value must be finite",
                                       field=field, details={"reason": "non_finite"})
        return value
    if isinstance(value, str):
        raise InvalidArgumentError(
            "top-level text VALUE must use FormalText (locale=es-CL)",
            field=field, details={"reason": "untagged_text"})
    if isinstance(value, (list, tuple)):
        if not value:
            raise InvalidArgumentError(
                "empty collection cannot be a VALUE; use UNSET instead",
                field=field, details={"reason": "empty_collection"})
        result: list[object] = []
        for item in value:
            if isinstance(item, bool):
                result.append(item)
            elif isinstance(item, int):
                result.append(item)
            elif isinstance(item, float):
                if not math.isfinite(item):
                    raise InvalidArgumentError("field value must be finite",
                                               field=field,
                                               details={"reason": "non_finite"})
                result.append(item)
            elif isinstance(item, str):
                token = clean_es_cl_text(item, field=field,
                                         max_length=_LIST_TOKEN_MAX)
                result.append(token)
            else:
                raise InvalidArgumentError(
                    "collection VALUE may only contain scalar items",
                    field=field, details={"reason": "invalid_type"})
        return tuple(result)
    raise InvalidArgumentError(
        "field value has an unsupported type",
        field=field, details={"reason": "invalid_type"})


@dataclass(frozen=True, slots=True, init=False)
class FieldValue:
    """字段声明值（四态）。

    - ``VALUE``：本层填写。``value`` 为规范值（文本必须经 ``FormalText``，
      标记 locale=es-CL）；``raw_input`` 可选，保存用户原始输入供审核。
    - ``UNSET`` / ``INHERIT`` / ``NOT_APPLICABLE``：**不得携带业务值**；
      INHERIT 语义为“本层显式继承上层”，仅非 PRODUCT 作用域可用（模型层校验）。
    """

    state: FieldState
    value: object | None
    raw_input: str | None

    def __init__(self, state: FieldState, *,
                 value: object | None = None,
                 raw_input: str | None = None) -> None:
        if not isinstance(state, FieldState):
            raise InvalidArgumentError("state must be a FieldState member",
                                       field="state",
                                       details={"reason": "invalid_type"})
        if state is FieldState.VALUE:
            if value is None:
                raise InvalidArgumentError(
                    "VALUE state requires a business value",
                    field="value", details={"reason": "required"})
            normalized = _normalize_declared_value(value, field="value")
            normalized_raw = (_clean_raw_input(raw_input, field="raw_input")
                              if raw_input is not None else None)
        else:
            if value is not None:
                raise InvalidArgumentError(
                    f"{state.value} state must not carry a business value",
                    field="value", details={"reason": "not_allowed_for_state"})
            if raw_input is not None:
                raise InvalidArgumentError(
                    f"{state.value} state must not carry raw input",
                    field="raw_input", details={"reason": "not_allowed_for_state"})
            normalized = None
            normalized_raw = None
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "value", normalized)
        object.__setattr__(self, "raw_input", normalized_raw)


# ---------------------------------------------------------------------------
# 解析后的有效值对象与确定性继承
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class EffectiveFieldValue:
    """确定性继承解析后的有效值对象（与声明分离，结果无 INHERIT）。

    ``origin_scope`` 是提供该有效值的声明作用域；``VALUE``/``NOT_APPLICABLE``
    必须带来源作用域，``UNSET`` 不得携带任何值/来源。
    """

    state: EffectiveState
    value: object | None
    raw_input: str | None
    origin_scope: FieldScope | None

    def __init__(self, state: EffectiveState, *,
                 value: object | None = None,
                 raw_input: str | None = None,
                 origin_scope: FieldScope | None = None) -> None:
        if not isinstance(state, EffectiveState):
            raise InvalidArgumentError(
                "effective state must be an EffectiveState member "
                "(resolved values never carry INHERIT)",
                field="state", details={"reason": "invalid_type"})
        if state is EffectiveState.VALUE:
            if value is None:
                raise InvalidArgumentError(
                    "VALUE state requires an effective value",
                    field="value", details={"reason": "required"})
            normalized = _normalize_declared_value(value, field="value")
            normalized_raw = (_clean_raw_input(raw_input, field="raw_input")
                              if raw_input is not None else None)
        elif state is EffectiveState.NOT_APPLICABLE:
            if value is not None:
                raise InvalidArgumentError(
                    "NOT_APPLICABLE must not carry a value",
                    field="value", details={"reason": "not_allowed_for_state"})
            if raw_input is not None:
                raise InvalidArgumentError(
                    "NOT_APPLICABLE must not carry raw input",
                    field="raw_input", details={"reason": "not_allowed_for_state"})
            normalized = None
            normalized_raw = None
        else:  # UNSET
            if value is not None:
                raise InvalidArgumentError(
                    "UNSET must not carry a value",
                    field="value", details={"reason": "not_allowed_for_state"})
            if raw_input is not None:
                raise InvalidArgumentError(
                    "UNSET must not carry raw input",
                    field="raw_input", details={"reason": "not_allowed_for_state"})
            normalized = None
            normalized_raw = None
        if state is EffectiveState.UNSET:
            if origin_scope is not None:
                raise InvalidArgumentError(
                    "UNSET effective value must not declare an origin scope",
                    field="origin_scope", details={"reason": "not_allowed_for_state"})
            resolved_origin: FieldScope | None = None
        else:
            if not isinstance(origin_scope, FieldScope):
                raise InvalidArgumentError(
                    "non-UNSET effective value requires an origin scope",
                    field="origin_scope", details={"reason": "required"})
            resolved_origin = origin_scope
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "value", normalized)
        object.__setattr__(self, "raw_input", normalized_raw)
        object.__setattr__(self, "origin_scope", resolved_origin)


def resolve_field_chain(
    declared: Mapping[FieldScope, FieldValue],
    scopes: Sequence[FieldScope] = SCOPE_CHAIN,
) -> EffectiveFieldValue:
    """确定性继承解析（不嵌入 Product Type 规则）。

    沿 ``scopes``（根→叶，默认 PRODUCT→STYLE→VARIANT）从**叶子向上**找到最近
    的显式声明（VALUE/NOT_APPLICABLE），UNSET/INHERIT 一律穿透；无任何显式
    声明时结果为 UNSET。``declared`` 中出现链外的作用域键视为 fail-closed 错误。
    """
    if not isinstance(declared, Mapping):
        raise InvalidArgumentError("declared must be a mapping of scope to FieldValue",
                                   field="", details={"reason": "invalid_type"})
    for key, item in declared.items():
        if not isinstance(key, FieldScope):
            raise InvalidArgumentError("declaration keys must be FieldScope members",
                                       field="", details={"reason": "invalid_type"})
        if not isinstance(item, FieldValue):
            raise InvalidArgumentError("declaration values must be FieldValue",
                                       field=key.value,
                                       details={"reason": "invalid_type"})
    for scope in scopes:
        if not isinstance(scope, FieldScope):
            raise InvalidArgumentError("scopes must contain FieldScope members",
                                       field="", details={"reason": "invalid_type"})
    chain_set = frozenset(scopes)
    outside = [scope.value for scope in declared if scope not in chain_set]
    if outside:
        raise InvalidArgumentError(
            "declaration contains a scope outside the inheritance chain",
            field="", details={"reason": "scope_out_of_chain"})
    for scope in reversed(tuple(scopes)):
        declaration = declared.get(scope)
        if declaration is None:
            continue
        if declaration.state in (FieldState.UNSET, FieldState.INHERIT):
            continue
        terminal = {
            FieldState.VALUE: EffectiveState.VALUE,
            FieldState.NOT_APPLICABLE: EffectiveState.NOT_APPLICABLE,
        }[declaration.state]
        return EffectiveFieldValue(
            terminal, value=declaration.value, raw_input=declaration.raw_input,
            origin_scope=scope)
    return EffectiveFieldValue(EffectiveState.UNSET)


__all__ = [
    "SCOPE_CHAIN",
    "EffectiveFieldValue",
    "FieldValue",
    "FormalText",
    "clean_es_cl_text",
    "contains_cjk",
    "resolve_field_chain",
]
