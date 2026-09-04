"""core.v2 不可变结构化字段值对象与 canonical 序列化（S2-01B1）。

本模块冻结 Product Type 受控字段类型（V2 设计 8.3）中除 TEXT/INTEGER/BOOLEAN
外的结构化字段值：精确小数、受控枚举、多枚举、测量、范围、时长与标识码。
S2-01B1 合同要点：

- 全部为 ``frozen=True, slots=True`` 纯标准库不可变值对象；构造后无法通过
  属性赋值或传入容器改变。构造失败统一抛 ``InvalidArgumentError``（携带稳定
  field/reason，不泄露值正文）。
- **十进制只接受 ``decimal.Decimal``**：拒绝 bool/int/float/string 隐式转换
  与 NaN/Infinity；canonical 文本为不含指数的稳定最简十进制（``1.2300 →
  1.23``、``1E+5 → 100000``、``-0 → 0``），等值输入产生相同对象与输出；
  二进制 float 永不进入正式 Revision。
- ``EnumValue`` 保存稳定小写代码 + es-CL ``FormalText`` 显示值；
  ``MultiEnumValue`` 非空、按 code 确定性排序并拒绝重复代码。
- ``MeasurementValue``/``DurationValue`` 保存 ``DecimalValue amount`` 与标准
  ``unit_code``；``RangeValue`` 保存 minimum/maximum 与可选 unit_code 并要求
  minimum <= maximum。**具体允许单位与数值边界留给 S2-01B2/B3**，本模块不猜
  品类规则、不做单位换算。
- ``IdentifierValue`` 原样保留前导零，保存可选 scheme 稳定代码；拒绝空值、
  控制字符、空白、超长与非字符串，**不把标识码当数字**，不生成/推断 GTIN/EAN。
- canonical JSON 为每种结构化值使用**固定 kind 判别 + 精确字段集合**；
  ``structured_value_from_dict`` 严格反序列化：未知 kind、未知/缺失字段、错误
  嵌套类型、重复枚举、非 canonical 十进制文本与 float 数字一律 fail-closed
  （``ValidationFailedError`` + 稳定 FieldIssue），错误绝不回显值正文。
- 本模块不实现 Product Type Registry/Validator、单位换算、SKU、持久化，不
  新增文件/网络/SQLite/Application 依赖。

示例：

    from core.v2.values import DecimalValue, MeasurementValue

    gramaje = MeasurementValue(DecimalValue(Decimal("180")), "g")
    node = structured_value_to_dict(gramaje)   # {"kind": "measurement", ...}
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final

from .enums import Locale
from .errors import (
    FieldIssue,
    InvalidArgumentError,
    ValidationFailedError,
)

#: canonical 十进制文本最大长度（纯输出形态守卫，非品类数值边界；
#: 具体数值边界由 S2-01B2/B3 Product Type 定义约束）。
_DECIMAL_TEXT_MAX: Final[int] = 2000
#: 稳定小写代码（enum code / unit_code / scheme）：``^[a-z][a-z0-9_]{0,63}$``。
_LOWER_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: 标识码字符集：ASCII 字母/数字与 ``-_.``，首字符字母数字，长度 ≤ 128。
#: 前导零原样保留；空白/控制字符/路径分隔符/非 ASCII 一律拒绝。
_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
#: canonical 十进制文本形态：``-?(0|[1-9][0-9]*)(\.[0-9]*[1-9])?``
#: （无指数、无前导零、无尾零；-0 非法，由回环校验二次确认）。
_DECIMAL_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?$")
#: canonical JSON kind 判别常量。
KIND_DECIMAL: Final[str] = "decimal"
KIND_ENUM: Final[str] = "enum"
KIND_MULTI_ENUM: Final[str] = "multi_enum"
KIND_MEASUREMENT: Final[str] = "measurement"
KIND_RANGE: Final[str] = "range"
KIND_DURATION: Final[str] = "duration"
KIND_IDENTIFIER: Final[str] = "identifier"

_LOCALES: Final[dict[str, Locale]] = {s.value: s for s in Locale}


# ---------------------------------------------------------------------------
# Decimal canonical 文本助手（基于 as_tuple 的纯 tuple 规范化）
# ---------------------------------------------------------------------------


def _split_decimal_parts(value: Decimal
                         ) -> tuple[int, tuple[int, ...], int] | None:
    """规范化有效数字/指数：去除系数无意义尾零并补偿到指数。

    基于 ``Decimal.as_tuple()`` 的纯 tuple 运算：不展开文本、不调用会受
    decimal context 舍入影响的方法（如 ``normalize()``）。返回 ``(sign,
    digits, exponent)``；零（含 -0、0.000… 等大量尾零）返回 ``None``
    （canonical 文本为 ``0``）。
    """
    sign, digits, exponent = value.as_tuple()
    # 从尾部扫描首个非零位：只做元组切片，不复制整条 digits 列表。
    significant = len(digits)
    while significant and digits[significant - 1] == 0:
        significant -= 1
    if significant == 0:
        return None
    exponent += len(digits) - significant
    return sign, digits[:significant], exponent


def _parts_canonical_length(sign: int, digits: tuple[int, ...],
                            exponent: int) -> int:
    """规范化 parts 的 canonical 固定点文本精确长度（不实际构造文本）。

    exponent 可为任意大（正负）：只做整数运算，不产生中间文本，因此巨大
    指数可在此被快速判定超限。
    """
    digit_count = len(digits)
    if exponent >= 0:
        return digit_count + exponent + (1 if sign else 0)
    integer_digits = max(digit_count + exponent, 1)
    return integer_digits + 1 + (-exponent) + (1 if sign else 0)


def _parts_to_canonical_text(sign: int, digits: tuple[int, ...],
                             exponent: int) -> str:
    """规范化 parts → 无指数最简固定点文本（调用方须已保证长度受控）。

    规范化后系数末位非零，因此结果无尾零；digits 无前导零，整数部分按需
    补 ``0``/小数点。纯字符串拼接，不依赖 decimal context。
    """
    sign_prefix = "-" if sign else ""
    digits_text = "".join(str(digit) for digit in digits)
    if exponent >= 0:
        return sign_prefix + digits_text + "0" * exponent
    cut = len(digits_text) + exponent  # 小数点前的有效位数
    if cut > 0:
        return sign_prefix + digits_text[:cut] + "." + digits_text[cut:]
    return sign_prefix + "0." + "0" * (-cut) + digits_text


def _canonical_decimal_text(value: Decimal, *, field: str) -> str:
    """生成稳定最简十进制文本（无指数、无尾零；负零规范为 ``0``）。"""
    if not isinstance(value, Decimal):
        raise InvalidArgumentError(
            "decimal value must be a decimal.Decimal",
            field=field, details={"reason": "invalid_type"})
    if not value.is_finite():
        raise InvalidArgumentError("decimal value must be finite",
                                   field=field,
                                   details={"reason": "non_finite"})
    parts = _split_decimal_parts(value)
    if parts is None:
        return "0"
    sign, digits, exponent = parts
    if _parts_canonical_length(sign, digits, exponent) > _DECIMAL_TEXT_MAX:
        raise InvalidArgumentError(
            "decimal value exceeds the canonical text limit",
            field=field, details={"reason": "too_long"})
    return _parts_to_canonical_text(sign, digits, exponent)


def _clean_lower_code(value: object, *, field: str, what: str) -> str:
    """稳定小写代码清洗（enum code / unit_code / scheme 通用）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(f"{what} must be a string",
                                   field=field,
                                   details={"reason": "invalid_type"})
    if not _LOWER_CODE_RE.fullmatch(value):
        raise InvalidArgumentError(
            f"{what} must be a canonical lowercase code "
            "(lowercase letters, digits and underscores)",
            field=field, details={"reason": "invalid_format"})
    return value


def _clean_identifier_value(value: object, *, field: str) -> str:
    """标识码清洗：ASCII 字母/数字与 ``-_.``，保留前导零，拒绝空白/控制/路径符。"""
    if not isinstance(value, str):
        raise InvalidArgumentError("identifier value must be a string",
                                   field=field,
                                   details={"reason": "invalid_type"})
    if not _IDENTIFIER_RE.fullmatch(value):
        raise InvalidArgumentError(
            "identifier value must be an ASCII code without whitespace, "
            "control characters or path separators",
            field=field, details={"reason": "invalid_format"})
    return value


# ---------------------------------------------------------------------------
# 结构化值对象（frozen + slots，构造即校验）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class DecimalValue:
    """精确十进制（S2-01B1）。

    只接受 ``decimal.Decimal``（拒绝 bool/int/float/string 隐式转换与
    NaN/Infinity）；存储为 canonical 形态，``text`` 为无指数最简十进制文本，
    等值输入（``1.0``/``1.00``/``1E+0``）产生相同对象。
    """

    value: Decimal

    def __init__(self, value: Decimal) -> None:
        text = _canonical_decimal_text(value, field="value")
        object.__setattr__(self, "value", Decimal(text))

    @property
    def text(self) -> str:
        return _canonical_decimal_text(self.value, field="value")


@dataclass(frozen=True, slots=True, init=False)
class EnumValue:
    """受控枚举：稳定小写 code + es-CL 正式显示值。"""

    code: str
    label_es: FormalText  # noqa: F821（延迟导入避免循环依赖）

    def __init__(self, code: object, label_es: object) -> None:
        cleaned_code = _clean_lower_code(code, field="code", what="enum code")
        from .fields import FormalText
        if isinstance(label_es, str):
            label = FormalText(label_es)
        elif isinstance(label_es, FormalText):
            label = label_es
        else:
            raise InvalidArgumentError("enum label must be es-CL text",
                                       field="label_es",
                                       details={"reason": "invalid_type"})
        object.__setattr__(self, "code", cleaned_code)
        object.__setattr__(self, "label_es", label)


@dataclass(frozen=True, slots=True, init=False)
class MultiEnumValue:
    """多枚举：非空、按 code 确定性排序、拒绝重复代码。"""

    items: tuple[EnumValue, ...]

    def __init__(self, items: Sequence[EnumValue]) -> None:
        if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
            raise InvalidArgumentError(
                "multi-enum items must be a sequence of EnumValue objects",
                field="items", details={"reason": "invalid_type"})
        cleaned: list[EnumValue] = []
        for index, item in enumerate(items):
            if not isinstance(item, EnumValue):
                raise InvalidArgumentError(
                    "multi-enum items must contain EnumValue objects",
                    field=f"items[{index}]",
                    details={"reason": "invalid_type"})
            cleaned.append(item)
        if not cleaned:
            raise InvalidArgumentError(
                "a multi-enum value must contain at least one code",
                field="items", details={"reason": "empty"})
        cleaned.sort(key=lambda item: item.code)
        for index in range(1, len(cleaned)):
            if cleaned[index].code == cleaned[index - 1].code:
                raise InvalidArgumentError(
                    "enum codes must be unique within a multi-enum value",
                    field=f"items[{index}].code",
                    details={"reason": "duplicate_code"})
        object.__setattr__(self, "items", tuple(cleaned))


@dataclass(frozen=True, slots=True, init=False)
class MeasurementValue:
    """测量值：``DecimalValue amount`` + 标准 ``unit_code``。"""

    amount: DecimalValue
    unit_code: str

    def __init__(self, amount: object, unit_code: object) -> None:
        if not isinstance(amount, DecimalValue):
            raise InvalidArgumentError("measurement amount must be a DecimalValue",
                                       field="amount",
                                       details={"reason": "invalid_type"})
        cleaned_unit = _clean_lower_code(unit_code, field="unit_code",
                                         what="unit code")
        object.__setattr__(self, "amount", amount)
        object.__setattr__(self, "unit_code", cleaned_unit)


@dataclass(frozen=True, slots=True, init=False)
class DurationValue:
    """时长值：``DecimalValue amount`` + 标准 ``unit_code``。"""

    amount: DecimalValue
    unit_code: str

    def __init__(self, amount: object, unit_code: object) -> None:
        if not isinstance(amount, DecimalValue):
            raise InvalidArgumentError("duration amount must be a DecimalValue",
                                       field="amount",
                                       details={"reason": "invalid_type"})
        cleaned_unit = _clean_lower_code(unit_code, field="unit_code",
                                         what="unit code")
        object.__setattr__(self, "amount", amount)
        object.__setattr__(self, "unit_code", cleaned_unit)


@dataclass(frozen=True, slots=True, init=False)
class RangeValue:
    """范围值：minimum/maximum（DecimalValue）+ 可选 unit_code；min <= max。"""

    minimum: DecimalValue
    maximum: DecimalValue
    unit_code: str | None

    def __init__(self, minimum: object, maximum: object,
                 unit_code: object = None) -> None:
        if not isinstance(minimum, DecimalValue):
            raise InvalidArgumentError("range minimum must be a DecimalValue",
                                       field="minimum",
                                       details={"reason": "invalid_type"})
        if not isinstance(maximum, DecimalValue):
            raise InvalidArgumentError("range maximum must be a DecimalValue",
                                       field="maximum",
                                       details={"reason": "invalid_type"})
        if minimum.value > maximum.value:
            raise InvalidArgumentError(
                "range minimum must not exceed its maximum",
                field="", details={"reason": "minimum_exceeds_maximum"})
        cleaned_unit: str | None = None
        if unit_code is not None:
            cleaned_unit = _clean_lower_code(unit_code, field="unit_code",
                                             what="unit code")
        object.__setattr__(self, "minimum", minimum)
        object.__setattr__(self, "maximum", maximum)
        object.__setattr__(self, "unit_code", cleaned_unit)


@dataclass(frozen=True, slots=True, init=False)
class IdentifierValue:
    """标识码（如 GTIN/EAN）：字符串原样保留前导零；可选 scheme 稳定代码。

    标识码**不是数字**：不做 int 转换、不推断含义、不生成 GTIN/EAN。
    """

    value: str
    scheme: str | None

    def __init__(self, value: object, scheme: object = None) -> None:
        cleaned_value = _clean_identifier_value(value, field="value")
        cleaned_scheme: str | None = None
        if scheme is not None:
            cleaned_scheme = _clean_lower_code(scheme, field="scheme",
                                               what="scheme")
        object.__setattr__(self, "value", cleaned_value)
        object.__setattr__(self, "scheme", cleaned_scheme)


#: 全部结构化值类型（FieldValue VALUE 允许域与 canonical 序列化共用）。
STRUCTURED_VALUE_TYPES: Final[tuple[type, ...]] = (
    DecimalValue,
    EnumValue,
    MultiEnumValue,
    MeasurementValue,
    RangeValue,
    DurationValue,
    IdentifierValue,
)


# ---------------------------------------------------------------------------
# canonical dict 输出（固定 kind + 精确字段集合）
# ---------------------------------------------------------------------------


def _formal_text_to_dict(value: FormalText) -> dict[str, str]:  # noqa: F821
    return {"locale": value.locale.value, "value": value.value}


def structured_value_to_dict(value: object) -> dict[str, object]:
    """结构化值对象 → canonical dict（带固定 kind 判别）。"""
    if isinstance(value, DecimalValue):
        return {"kind": KIND_DECIMAL, "text": value.text}
    if isinstance(value, EnumValue):
        return {"kind": KIND_ENUM, "code": value.code,
                "label_es": _formal_text_to_dict(value.label_es)}
    if isinstance(value, MultiEnumValue):
        return {"kind": KIND_MULTI_ENUM,
                "items": [structured_value_to_dict(item)
                          for item in value.items]}
    if isinstance(value, MeasurementValue):
        return {"kind": KIND_MEASUREMENT,
                "amount": structured_value_to_dict(value.amount),
                "unit_code": value.unit_code}
    if isinstance(value, RangeValue):
        return {"kind": KIND_RANGE,
                "minimum": structured_value_to_dict(value.minimum),
                "maximum": structured_value_to_dict(value.maximum),
                "unit_code": value.unit_code}
    if isinstance(value, DurationValue):
        return {"kind": KIND_DURATION,
                "amount": structured_value_to_dict(value.amount),
                "unit_code": value.unit_code}
    if isinstance(value, IdentifierValue):
        return {"kind": KIND_IDENTIFIER, "value": value.value,
                "scheme": value.scheme}
    raise InvalidArgumentError("unsupported structured value type",
                               field="", details={"reason": "invalid_type"})


# ---------------------------------------------------------------------------
# 严格反序列化（fail-closed；错误不回显值正文/任意 key）
# ---------------------------------------------------------------------------


def _fail(path: str, code: str, message: str) -> None:
    raise ValidationFailedError(
        issues=[FieldIssue(field=path, code=code, message=message)])


def _child(path: str, name: str) -> str:
    return name if not path else f"{path}.{name}"


def _require_exact_keys(node: object, allowed: tuple[str, ...],
                        path: str) -> dict:
    if not isinstance(node, dict):
        _fail(path, "invalid_type", "expected a JSON object")
    extra = [key for key in node if key not in allowed]
    if extra:
        _fail(f"{_child(path, '*')}", "unknown_field", "unknown field")
    missing = [key for key in allowed if key not in node]
    if missing:
        _fail(_child(path, missing[0]), "missing_field",
              "missing required field")
    return node


def _parse_decimal_text(raw: object, path: str) -> DecimalValue:
    if not isinstance(raw, str):
        _fail(path, "invalid_type", "expected a string value")
    if len(raw) > _DECIMAL_TEXT_MAX:
        _fail(path, "invalid_value", "decimal text is too long")
    if not _DECIMAL_TEXT_RE.fullmatch(raw):
        _fail(path, "invalid_value", "decimal text is not in canonical form")
    try:
        parsed = Decimal(raw)
    except InvalidOperation:
        _fail(path, "invalid_value", "decimal text is not in canonical form")
    parts = _split_decimal_parts(parsed)
    canonical = "0" if parts is None else _parts_to_canonical_text(*parts)
    if canonical != raw:
        _fail(path, "invalid_value", "decimal text is not in canonical form")
    return DecimalValue(parsed)


def _parse_code_node(raw: object, path: str, what: str) -> str:
    if not isinstance(raw, str):
        _fail(path, "invalid_type", "expected a string value")
    if not _LOWER_CODE_RE.fullmatch(raw):
        _fail(path, "invalid_value",
              f"{what} must be a canonical lowercase code")
    return raw


def _parse_formal_label(node: object, path: str) -> FormalText:  # noqa: F821
    from .fields import FormalText
    obj = _require_exact_keys(node, ("locale", "value"), path)
    raw_locale = obj["locale"]
    if not isinstance(raw_locale, str):
        _fail(_child(path, "locale"), "invalid_type", "expected a string value")
    member = _LOCALES.get(raw_locale)
    if member is None:
        _fail(_child(path, "locale"), "invalid_enum", "unknown enum value")
    if not isinstance(obj["value"], str):
        _fail(_child(path, "value"), "invalid_type", "expected a string value")
    try:
        return FormalText(obj["value"], locale=member)  # type: ignore[arg-type]
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid formal es-CL text")


def _parse_decimal_node(node: object, path: str) -> DecimalValue:
    obj = _require_exact_keys(node, ("kind", "text"), path)
    return _parse_decimal_text(obj["text"], _child(path, "text"))


def _parse_enum_node(node: object, path: str) -> EnumValue:
    obj = _require_exact_keys(node, ("kind", "code", "label_es"), path)
    code = _parse_code_node(obj["code"], _child(path, "code"), "enum code")
    label = _parse_formal_label(obj["label_es"], _child(path, "label_es"))
    try:
        return EnumValue(code=code, label_es=label)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid enum value")


def _parse_multi_enum_node(node: object, path: str) -> MultiEnumValue:
    obj = _require_exact_keys(node, ("kind", "items"), path)
    items_raw = obj["items"]
    if not isinstance(items_raw, list):
        _fail(_child(path, "items"), "invalid_type", "expected a JSON array")
    if not items_raw:
        _fail(_child(path, "items"), "invalid_value",
              "a multi-enum value must contain at least one code")
    seen: set[str] = set()
    parsed_items: list[EnumValue] = []
    for index, item_node in enumerate(items_raw):
        item_path = f"{path}.items[{index}]"
        # 先验证 item 是精确 enum 节点（dict 且 kind=enum），再解析；
        # 任意非 enum 结构（含更深 multi 嵌套）立即失败，绝不递归解析。
        if not isinstance(item_node, dict) or item_node.get("kind") != KIND_ENUM:
            _fail(item_path, "invalid_type", "expected an enum value node")
        item = _parse_enum_node(item_node, item_path)
        if item.code in seen:
            _fail(_child(item_path, "code"), "duplicate_enum_code",
                  "enum codes must be unique within a multi-enum value")
        seen.add(item.code)
        parsed_items.append(item)
    return MultiEnumValue(parsed_items)


def _parse_measurement_node(node: object, path: str) -> MeasurementValue:
    obj = _require_exact_keys(node, ("kind", "amount", "unit_code"), path)
    amount = _require_decimal(obj["amount"], _child(path, "amount"))
    unit = _parse_code_node(obj["unit_code"], _child(path, "unit_code"),
                            "unit code")
    try:
        return MeasurementValue(amount=amount, unit_code=unit)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid measurement value")


def _parse_duration_node(node: object, path: str) -> DurationValue:
    obj = _require_exact_keys(node, ("kind", "amount", "unit_code"), path)
    amount = _require_decimal(obj["amount"], _child(path, "amount"))
    unit = _parse_code_node(obj["unit_code"], _child(path, "unit_code"),
                            "unit code")
    try:
        return DurationValue(amount=amount, unit_code=unit)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid duration value")


def _parse_range_node(node: object, path: str) -> RangeValue:
    obj = _require_exact_keys(node,
                              ("kind", "minimum", "maximum", "unit_code"),
                              path)
    minimum = _require_decimal(obj["minimum"], _child(path, "minimum"))
    maximum = _require_decimal(obj["maximum"], _child(path, "maximum"))
    unit: str | None = None
    if obj["unit_code"] is not None:
        unit = _parse_code_node(obj["unit_code"],
                                _child(path, "unit_code"), "unit code")
    try:
        return RangeValue(minimum=minimum, maximum=maximum, unit_code=unit)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid range value")


def _parse_identifier_node(node: object, path: str) -> IdentifierValue:
    obj = _require_exact_keys(node, ("kind", "value", "scheme"), path)
    raw_value = obj["value"]
    if not isinstance(raw_value, str):
        _fail(_child(path, "value"), "invalid_type", "expected a string value")
    scheme: str | None = None
    if obj["scheme"] is not None:
        scheme = _parse_code_node(obj["scheme"], _child(path, "scheme"),
                                  "scheme")
    try:
        return IdentifierValue(value=raw_value, scheme=scheme)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid identifier value")


def _require_decimal(node: object, path: str) -> DecimalValue:
    """amount/minimum/maximum 子节点必须是 decimal canonical dict。"""
    if not isinstance(node, dict) or node.get("kind") != KIND_DECIMAL:
        _fail(path, "invalid_type", "expected a decimal value node")
    return _parse_decimal_node(node, path)


_KIND_PARSERS: Final[dict[str, Callable[[object, str], object]]] = {
    KIND_DECIMAL: _parse_decimal_node,
    KIND_ENUM: _parse_enum_node,
    KIND_MULTI_ENUM: _parse_multi_enum_node,
    KIND_MEASUREMENT: _parse_measurement_node,
    KIND_RANGE: _parse_range_node,
    KIND_DURATION: _parse_duration_node,
    KIND_IDENTIFIER: _parse_identifier_node,
}


def structured_value_from_dict(node: object, path: str = "") -> object:
    """strict canonical dict → 结构化值对象；任何形状/内容问题 fail-closed。"""
    if not isinstance(node, dict):
        _fail(path, "invalid_type", "expected a JSON object")
    kind = node.get("kind")
    if not isinstance(kind, str):
        _fail(_child(path, "kind"), "invalid_type", "expected a string value")
    parser = _KIND_PARSERS.get(kind)
    if parser is None:
        _fail(path, "unknown_kind", "unknown structured value kind")
    return parser(node, path)


__all__ = [
    "KIND_DECIMAL", "KIND_DURATION", "KIND_ENUM", "KIND_IDENTIFIER",
    "KIND_MEASUREMENT", "KIND_MULTI_ENUM", "KIND_RANGE",
    "STRUCTURED_VALUE_TYPES",
    "DecimalValue", "DurationValue", "EnumValue", "IdentifierValue",
    "MeasurementValue", "MultiEnumValue", "RangeValue",
    "structured_value_from_dict", "structured_value_to_dict",
]
