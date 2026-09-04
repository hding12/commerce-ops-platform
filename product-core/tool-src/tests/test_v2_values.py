"""S2-01B1 core.v2 不可变结构化字段值对象与 canonical 序列化测试（先写后实现）。

覆盖：DecimalValue / EnumValue / MultiEnumValue / MeasurementValue /
RangeValue / DurationValue / IdentifierValue 的构造正反例、不可变、Decimal
边界与 canonical 文本、前导零、无隐式类型转换、canonical kind 判别与精确
字段集合、严格反序列化（未知 kind/未知与缺失字段/错误嵌套类型/重复枚举/
非 canonical 十进制文本/float 数字），以及公开错误不泄露输入内容。
测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
"""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

import core.v2
from core.v2.errors import ErrorCode, InvalidArgumentError, ValidationFailedError
from core.v2.fields import FormalText
from core.v2.values import (
    STRUCTURED_VALUE_TYPES,
    DecimalValue,
    DurationValue,
    EnumValue,
    IdentifierValue,
    MeasurementValue,
    MultiEnumValue,
    RangeValue,
    structured_value_from_dict,
    structured_value_to_dict,
)


def enum(code: str, label: str = "") -> EnumValue:
    return EnumValue(code, FormalText(label or code))


def dec(text: str) -> DecimalValue:
    return DecimalValue(Decimal(text))


# --------------------------------------------------------------------------
# DecimalValue：只接受 decimal.Decimal、NaN/Infinity 拒绝、canonical 文本
# --------------------------------------------------------------------------


def test_decimal_value_accepts_decimal_only() -> None:
    dv = DecimalValue(Decimal("12.5"))
    assert dv.value == Decimal("12.5")
    assert isinstance(dv.value, Decimal)
    # 拒绝 bool/int/float/string/None 隐式转换。
    for bad in (12.5, 12, "12.5", True, None):
        with pytest.raises(InvalidArgumentError):
            DecimalValue(bad)  # type: ignore[arg-type]


def test_decimal_value_rejects_nan_and_infinity() -> None:
    for bad in (Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"),
                Decimal("-Infinity"), Decimal("1e9999999") if False else None):
        if bad is not None:
            with pytest.raises(InvalidArgumentError) as exc:
                DecimalValue(bad)
            assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_decimal_value_canonical_text_is_simple_exponent_free() -> None:
    assert DecimalValue(Decimal("1.2300")).text == "1.23"
    assert DecimalValue(Decimal("100")).text == "100"
    assert DecimalValue(Decimal("1E+5")).text == "100000"
    assert DecimalValue(Decimal("0.00120")).text == "0.0012"
    assert DecimalValue(Decimal("-2.50")).text == "-2.5"
    assert DecimalValue(Decimal("-0.5")).text == "-0.5"


def test_decimal_value_negative_zero_normalizes_to_zero() -> None:
    dv = DecimalValue(Decimal("-0"))
    assert dv.text == "0"
    assert dv.value == Decimal("0")
    assert DecimalValue(Decimal("-0.000")).text == "0"


def test_decimal_value_equal_inputs_produce_equal_objects() -> None:
    assert DecimalValue(Decimal("1.0")) == DecimalValue(Decimal("1.00"))
    assert DecimalValue(Decimal("1E+2")) == DecimalValue(Decimal("100"))
    assert DecimalValue(Decimal("0.5")) == DecimalValue(Decimal("0.50"))
    assert hash(DecimalValue(Decimal("1.0"))) == hash(DecimalValue(Decimal("1.00")))
    assert DecimalValue(Decimal("1.0")) != DecimalValue(Decimal("1.01"))


def test_decimal_value_is_frozen_and_hashable() -> None:
    dv = DecimalValue(Decimal("1.25"))
    with pytest.raises(FrozenInstanceError):
        dv.value = Decimal("9")  # type: ignore[misc]
    assert {DecimalValue(Decimal("1")), DecimalValue(Decimal("1.00"))} == {
        DecimalValue(Decimal("1"))
    }


def test_decimal_value_rejects_absurd_magnitude_text_abuse() -> None:
    # 巨大指数若展开会生成巨量文本：构造即拒绝，且不泄露数值正文。
    with pytest.raises(InvalidArgumentError) as exc:
        DecimalValue(Decimal("1E+999999999"))
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert "999999999" not in rendered


def test_decimal_value_normalizes_insignificant_trailing_zeros() -> None:
    # 大量小数尾零不得误报 too_long：先按 as_tuple 规范化有效数字/指数，
    # canonical 值仍是最简形式，且等值输入产出同一对象/hash。
    huge_zeros = Decimal("1." + "0" * 3000)
    dv = DecimalValue(huge_zeros)
    assert dv.text == "1"
    assert dv == DecimalValue(Decimal("1"))
    assert dv == DecimalValue(Decimal("1E+0"))
    assert hash(dv) == hash(DecimalValue(Decimal("1")))
    # 非整数带大量尾零。
    frac = DecimalValue(Decimal("1.23" + "0" * 3000))
    assert frac.text == "1.23"
    assert frac == DecimalValue(Decimal("1.2300"))
    int_like = DecimalValue(Decimal("123." + "0" * 3000))
    assert int_like.text == "123"
    neg = DecimalValue(Decimal("-1." + "0" * 3000))
    assert neg.text == "-1"
    # 规范化后等值：零尾数不影响相等/序列化输出。
    assert structured_value_to_dict(dv) == {"kind": "decimal", "text": "1"}
    assert structured_value_to_dict(frac) == {"kind": "decimal",
                                              "text": "1.23"}


def test_decimal_value_rejects_huge_exponents_fast_without_context_rounding() -> None:
    # 巨大正/负指数快速拒绝（不展开、不依赖 decimal context 舍入）。
    for bad in (Decimal("1E+999999999"), Decimal("-1E+999999999"),
                Decimal("1E-999999999"), Decimal("-1E-999999999")):
        with pytest.raises(InvalidArgumentError) as exc:
            DecimalValue(bad)
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
        assert exc.value.details["reason"] == "too_long"
        rendered = "\n".join((str(exc.value), repr(exc.value),
                              json.dumps(exc.value.to_public())))
        assert "999999999" not in rendered


def test_decimal_value_exponent_boundaries() -> None:
    # canonical 文本长度上限 2000（含符号）：1E+1999 恰好通过，1E+2000 拒绝。
    assert DecimalValue(Decimal("1E+1999")).text == "1" + "0" * 1999
    assert DecimalValue(Decimal("-1E+1998")).text == "-" + "1" + "0" * 1998
    # 1E-1998 展开为 2000 字符；1E-1999 为 2001 字符（超上限拒绝）。
    assert DecimalValue(Decimal("1E-1998")).text == \
        "0." + "0" * 1997 + "1"
    assert len(DecimalValue(Decimal("1E-1998")).text) == 2000
    with pytest.raises(InvalidArgumentError):
        DecimalValue(Decimal("1E+2000"))
    with pytest.raises(InvalidArgumentError):
        DecimalValue(Decimal("1E-1999"))


def test_parse_longest_canonical_decimal_text_roundtrips() -> None:
    # 长度恰好等于上限的 canonical 文本可解析往返；超一字符拒绝。
    ok_text = "1" + "0" * 1999
    parsed = structured_value_from_dict({"kind": "decimal", "text": ok_text},
                                        "field")
    assert isinstance(parsed, DecimalValue)
    assert parsed.text == ok_text
    too_long = "1" + "0" * 2000
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict({"kind": "decimal", "text": too_long},
                                   "field")
    assert any(i.code == "invalid_value" for i in exc.value.issues)


# --------------------------------------------------------------------------
# EnumValue：稳定小写 code + es-CL FormalText 显示值
# --------------------------------------------------------------------------


def test_enum_value_positive() -> None:
    ev = EnumValue("negro", FormalText("Negro"))
    assert ev.code == "negro"
    assert ev.label_es == FormalText("Negro")
    assert ev.label_es.locale.value == "es-CL"
    # 裸 str 显示值自动按 es-CL 正式文本清洗。
    assert EnumValue("gris_oscuro", "Gris  oscuro").label_es.value == \
        "Gris  oscuro"
    assert EnumValue("gris_oscuro", "Gris").label_es.value == "Gris"


def test_enum_value_rejects_non_canonical_codes() -> None:
    for bad in ("Negro", "negro claro", "negro-oscuro", "ne_gro!", "",
                "1negro", "éé", "a" * 65):
        with pytest.raises(InvalidArgumentError):
            EnumValue(bad, "Negro")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        EnumValue(5, "Negro")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        EnumValue(None, "Negro")  # type: ignore[arg-type]


def test_enum_value_rejects_bad_labels() -> None:
    with pytest.raises(InvalidArgumentError):
        EnumValue("negro", 5)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        EnumValue("negro", "  ")  # 空显示值
    with pytest.raises(InvalidArgumentError):
        EnumValue("negro", "Negro 黑色")  # 显示值必须 es-CL
    # 缺显示值属于调用侧编程错误（必填参数），抛 TypeError。
    with pytest.raises(TypeError):
        EnumValue("negro")  # type: ignore[call-arg]


def test_enum_value_is_frozen() -> None:
    ev = EnumValue("negro", "Negro")
    with pytest.raises(FrozenInstanceError):
        ev.code = "blanco"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        ev.label_es = FormalText("Blanco")  # type: ignore[misc]


# --------------------------------------------------------------------------
# MultiEnumValue：非空、确定性 code 排序、拒绝重复 code
# --------------------------------------------------------------------------


def test_multi_enum_sorts_deterministically_by_code() -> None:
    values = [
        EnumValue("negro", "Negro"),
        EnumValue("blanco", "Blanco"),
        EnumValue("gris_oscuro", "Gris oscuro"),
    ]
    m = MultiEnumValue(list(reversed(values)))
    assert [item.code for item in m.items] == ["blanco", "gris_oscuro", "negro"]
    # 输入顺序变化不改变对象。
    assert m == MultiEnumValue(values)
    assert hash(m) == hash(MultiEnumValue(values))


def test_multi_enum_rejects_empty() -> None:
    with pytest.raises(InvalidArgumentError):
        MultiEnumValue([])
    with pytest.raises(InvalidArgumentError):
        MultiEnumValue(())  # type: ignore[arg-type]


def test_multi_enum_rejects_duplicate_codes() -> None:
    dup = [EnumValue("negro", "Negro"), EnumValue("negro", "Negro intenso")]
    with pytest.raises(InvalidArgumentError):
        MultiEnumValue(dup)


def test_multi_enum_rejects_bad_items_and_is_frozen() -> None:
    with pytest.raises(InvalidArgumentError):
        MultiEnumValue([EnumValue("negro", "Negro"), "negro"])  # type: ignore[list-item]
    m = MultiEnumValue([EnumValue("negro", "Negro")])
    with pytest.raises(FrozenInstanceError):
        m.items = ()  # type: ignore[misc]
    # 传入容器在构造后不得改变对象：追加源列表不影响已构造元组。
    source = [EnumValue("negro", "Negro")]
    built = MultiEnumValue(source)
    source.append(EnumValue("blanco", "Blanco"))
    assert [item.code for item in built.items] == ["negro"]


# --------------------------------------------------------------------------
# MeasurementValue / DurationValue / RangeValue
# --------------------------------------------------------------------------


def test_measurement_value_positive() -> None:
    mv = MeasurementValue(DecimalValue(Decimal("180")), "g")
    assert mv.amount == DecimalValue(Decimal("180.00"))
    assert mv.amount.text == "180"
    assert mv.unit_code == "g"


def test_measurement_value_rejects_bad_amount_and_unit() -> None:
    with pytest.raises(InvalidArgumentError):
        MeasurementValue(Decimal("180"), "g")  # 裸 Decimal 不允许
    with pytest.raises(InvalidArgumentError):
        MeasurementValue(180, "g")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        MeasurementValue(DecimalValue(Decimal("180")), "G")  # 大写非法
    with pytest.raises(InvalidArgumentError):
        MeasurementValue(DecimalValue(Decimal("180")), "g m")  # 空白非法
    with pytest.raises(InvalidArgumentError):
        MeasurementValue(DecimalValue(Decimal("180")), None)  # type: ignore[arg-type]


def test_duration_value_positive_and_negative() -> None:
    dv = DurationValue(DecimalValue(Decimal("30")), "min")
    assert dv.amount.text == "30"
    assert dv.unit_code == "min"
    # 具体允许单位留给 B2/B3；此处只拒绝形态非法（大写/空白）与类型漂移。
    with pytest.raises(InvalidArgumentError):
        DurationValue(DecimalValue(Decimal("30")), "min ")
    with pytest.raises(InvalidArgumentError):
        DurationValue(DecimalValue(Decimal("30")), "MIN")
    with pytest.raises(InvalidArgumentError):
        DurationValue("30", "min")  # type: ignore[arg-type]


def test_range_value_requires_minimum_lte_maximum() -> None:
    rv = RangeValue(DecimalValue(Decimal("60")), DecimalValue(Decimal("90")),
                    unit_code="cm")
    assert rv.minimum.text == "60"
    assert rv.maximum.text == "90"
    assert rv.unit_code == "cm"
    # 相等边界允许（单点范围）。
    same = RangeValue(DecimalValue(Decimal("60")),
                      DecimalValue(Decimal("60.0")), unit_code="cm")
    assert same.minimum == same.maximum
    # 可选单位。
    no_unit = RangeValue(DecimalValue(Decimal("1")), DecimalValue(Decimal("5")))
    assert no_unit.unit_code is None
    # minimum > maximum 拒绝。
    with pytest.raises(InvalidArgumentError):
        RangeValue(DecimalValue(Decimal("90")), DecimalValue(Decimal("60")),
                   unit_code="cm")
    with pytest.raises(InvalidArgumentError):
        RangeValue(Decimal("60"), DecimalValue(Decimal("90")))  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# IdentifierValue：保留前导零、可选 scheme、不把标识码当数字
# --------------------------------------------------------------------------


def test_identifier_value_preserves_leading_zeros() -> None:
    iv = IdentifierValue("007")
    assert iv.value == "007"
    assert iv.scheme is None
    ean = IdentifierValue("0012345678905", scheme="ean13")
    assert ean.value == "0012345678905"
    assert ean.scheme == "ean13"
    assert int(ean.value) != ean.value  # 类型仍是 str，不做数字转换
    assert isinstance(ean.value, str)


def test_identifier_value_rejects_bad_values() -> None:
    for bad in ("", "  ", "a b", "a\tb", "a\x00b", "a/b", "a\\b",
                "café", "a" * 129):
        with pytest.raises(InvalidArgumentError):
            IdentifierValue(bad)
    for bad in (7, 7.5, True, None, ["007"]):
        with pytest.raises(InvalidArgumentError):
            IdentifierValue(bad)  # type: ignore[arg-type]


def test_identifier_value_rejects_bad_schemes() -> None:
    for bad in ("EAN13", "ean-13", "ean 13", "", "x" * 65):
        with pytest.raises(InvalidArgumentError):
            IdentifierValue("007", scheme=bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        IdentifierValue("007", scheme=13)  # type: ignore[arg-type]


def test_identifier_value_is_frozen() -> None:
    iv = IdentifierValue("007")
    with pytest.raises(FrozenInstanceError):
        iv.value = "008"  # type: ignore[misc]


# --------------------------------------------------------------------------
# canonical dict：固定 kind 判别 + 精确字段集合
# --------------------------------------------------------------------------


def test_canonical_dict_shapes_have_fixed_kind_and_keys() -> None:
    cases: list[tuple[object, str, set[str]]] = [
        (DecimalValue(Decimal("12.5")), "decimal", {"kind", "text"}),
        (EnumValue("negro", "Negro"), "enum", {"kind", "code", "label_es"}),
        (MultiEnumValue([EnumValue("negro", "Negro")]), "multi_enum",
         {"kind", "items"}),
        (MeasurementValue(DecimalValue(Decimal("180")), "g"), "measurement",
         {"kind", "amount", "unit_code"}),
        (RangeValue(DecimalValue(Decimal("1")), DecimalValue(Decimal("2")),
                    unit_code="cm"), "range",
         {"kind", "minimum", "maximum", "unit_code"}),
        (DurationValue(DecimalValue(Decimal("30")), "min"), "duration",
         {"kind", "amount", "unit_code"}),
        (IdentifierValue("007", scheme="ean13"), "identifier",
         {"kind", "value", "scheme"}),
    ]
    for value, kind, keys in cases:
        node = structured_value_to_dict(value)  # type: ignore[arg-type]
        assert node["kind"] == kind
        assert set(node) == keys


def test_canonical_dict_nested_shapes() -> None:
    assert structured_value_to_dict(DecimalValue(Decimal("12.50"))) == {
        "kind": "decimal", "text": "12.5"}
    assert structured_value_to_dict(EnumValue("negro", "Negro")) == {
        "kind": "enum", "code": "negro",
        "label_es": {"locale": "es-CL", "value": "Negro"}}
    assert structured_value_to_dict(MultiEnumValue([
        EnumValue("negro", "Negro"), EnumValue("blanco", "Blanco"),
    ])) == {
        "kind": "multi_enum",
        "items": [
            {"kind": "enum", "code": "blanco",
             "label_es": {"locale": "es-CL", "value": "Blanco"}},
            {"kind": "enum", "code": "negro",
             "label_es": {"locale": "es-CL", "value": "Negro"}},
        ],
    }
    assert structured_value_to_dict(
        MeasurementValue(DecimalValue(Decimal("180.0")), "g")) == {
        "kind": "measurement",
        "amount": {"kind": "decimal", "text": "180"},
        "unit_code": "g",
    }
    assert structured_value_to_dict(RangeValue(
        DecimalValue(Decimal("60")), DecimalValue(Decimal("90")))) == {
        "kind": "range",
        "minimum": {"kind": "decimal", "text": "60"},
        "maximum": {"kind": "decimal", "text": "90"},
        "unit_code": None,
    }
    assert structured_value_to_dict(IdentifierValue("007")) == {
        "kind": "identifier", "value": "007", "scheme": None}


def test_structured_value_to_dict_rejects_unknown_types() -> None:
    with pytest.raises(InvalidArgumentError):
        structured_value_to_dict(FormalText("x"))  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        structured_value_to_dict(3)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 严格反序列化：往返与正例
# --------------------------------------------------------------------------


def test_structured_roundtrip_for_each_kind() -> None:
    values: list[object] = [
        DecimalValue(Decimal("1.5")),
        EnumValue("negro", "Negro"),
        MultiEnumValue([EnumValue("negro", "Negro"),
                        EnumValue("gris_oscuro", "Gris oscuro")]),
        MeasurementValue(DecimalValue(Decimal("180")), "g"),
        RangeValue(DecimalValue(Decimal("60")), DecimalValue(Decimal("90")),
                   unit_code="cm"),
        RangeValue(DecimalValue(Decimal("1")), DecimalValue(Decimal("5"))),
        DurationValue(DecimalValue(Decimal("30")), "min"),
        IdentifierValue("007", scheme="ean13"),
        IdentifierValue("842070052x"),
    ]
    for value in values:
        node = structured_value_to_dict(value)  # type: ignore[arg-type]
        restored = structured_value_from_dict(node, "f")
        assert restored == value
        assert structured_value_to_dict(restored) == node


def test_parse_requires_string_path_and_object_root() -> None:
    with pytest.raises(ValidationFailedError):
        structured_value_from_dict("x")
    with pytest.raises(ValidationFailedError):
        structured_value_from_dict([1, 2])  # type: ignore[arg-type]
    with pytest.raises(ValidationFailedError):
        structured_value_from_dict(None)  # type: ignore[arg-type]
    with pytest.raises(ValidationFailedError):
        structured_value_from_dict(3)  # type: ignore[arg-type]


def test_parse_rejects_unknown_and_bad_kinds() -> None:
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict({"kind": "bogus", "x": 1})
    assert exc.value.code is ErrorCode.VALIDATION_FAILED
    assert any(i.code == "unknown_kind" for i in exc.value.issues)
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict({"kind": 3})
    assert any(i.code == "invalid_type" for i in exc.value.issues)
    # 未知 kind 的文本/内容绝不回显。
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert "bogus" not in rendered


def test_parse_rejects_unknown_missing_fields_and_wrong_types() -> None:
    # 未知字段（路径不泄露任意 object key）。
    node = {"kind": "decimal", "text": "1.5", "zzz": 1}
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(node, "field")
    assert any(i.code == "unknown_field" and i.field == "field.*"
               for i in exc.value.issues)
    # 缺失字段。
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict({"kind": "decimal"}, "field")
    assert any(i.code == "missing_field" and i.field == "field.text"
               for i in exc.value.issues)
    # 嵌套类型错误。
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict({"kind": "decimal", "text": 1}, "field")
    assert any(i.code == "invalid_type" and i.field == "field.text"
               for i in exc.value.issues)
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "measurement", "amount": 2.5, "unit_code": "g"}, "field")
    assert any(i.code == "invalid_type" and i.field == "field.amount"
               for i in exc.value.issues)
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "enum", "code": "negro", "label_es": "Negro"}, "field")
    assert any(i.code == "invalid_type" and i.field == "field.label_es"
               for i in exc.value.issues)


def test_parse_rejects_non_canonical_decimal_texts() -> None:
    for text in ("1.50", "01", "-0", "1e2", "1E+2", "+1", "1,5", "", ".5",
                 "1.", " 1.5", "1.5 "):
        node = {"kind": "decimal", "text": text}
        with pytest.raises(ValidationFailedError) as exc:
            structured_value_from_dict(node, "field")
        issues = exc.value.issues
        assert all(i.code == "invalid_value" for i in issues), text
        if text:
            rendered = "\n".join((str(exc.value), repr(exc.value),
                                  json.dumps(exc.value.to_public())))
            assert text not in rendered  # 数值正文绝不回显


def test_parse_rejects_too_long_decimal_text() -> None:
    text = "1" + "0" * 2100
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict({"kind": "decimal", "text": text}, "field")
    assert any(i.code == "invalid_value" for i in exc.value.issues)


def test_parse_rejects_non_canonical_decimal_equivalent_text() -> None:
    # 数值相等但文本非 canonical（如 100.00 / 1E+2）必须拒绝：canonical 文本
    # 是唯一合法表示，不能静默改写文本形态。
    for text in ("100.00", "1E+2", "0.000", "10.0"):
        with pytest.raises(ValidationFailedError):
            structured_value_from_dict({"kind": "decimal", "text": text},
                                       "field")


def test_parse_rejects_bad_enum_content() -> None:
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "enum", "code": "Negro",
             "label_es": {"locale": "es-CL", "value": "Negro"}}, "field")
    assert any(i.code == "invalid_value" and i.field == "field.code"
               for i in exc.value.issues)
    # 缺失显示值。
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "enum", "code": "negro"}, "field")
    assert any(i.code == "missing_field" for i in exc.value.issues)
    # label 内容非法（中文）→ invalid_value，正文不回显。
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "enum", "code": "negro",
             "label_es": {"locale": "es-CL", "value": "黑色"}}, "field")
    assert any(i.code == "invalid_value" for i in exc.value.issues)
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert "黑色" not in rendered


def test_multi_enum_deep_wrong_nesting_fails_fast_with_domain_error() -> None:
    # 任意深层错误嵌套（multi 内 multi）必须立即抛 ValidationFailedError，
    # 不能递归解析非 enum 节点直到 RecursionError。
    marker = "workspace/secrets/deep-nested-token"
    leaf = {"kind": "multi_enum", "items": [{marker: 1}]}
    nested: object = leaf
    for _ in range(1200):
        nested = {"kind": "multi_enum", "items": [nested]}
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(nested, "field")
    issues = exc.value.issues
    # 顶层 items[0] 的 kind 不是 enum：立即以 invalid_type 拒绝，不递归。
    assert any(i.code == "invalid_type" and i.field == "field.items[0]"
               for i in issues)
    assert exc.value.code is ErrorCode.VALIDATION_FAILED
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert "RecursionError" not in rendered
    assert marker not in rendered
    assert "workspace/secrets" not in rendered


def test_multi_enum_deep_wrong_nesting_via_measurement_fails_fast() -> None:
    # 其它结构化节点内的 amount/minimum/maximum 同样只接受 decimal 节点：
    # 深嵌套错误结构不得递归成 RecursionError。
    nested: object = {"kind": "multi_enum",
                      "items": [{"kind": "enum", "code": "negro",
                                 "label_es": {"locale": "es-CL",
                                               "value": "Negro"}}]}
    for _ in range(1200):
        nested = {"kind": "multi_enum", "items": [nested]}
    node = {"kind": "measurement", "amount": nested, "unit_code": "g"}
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(node, "field")
    assert any(i.code == "invalid_type" for i in exc.value.issues)
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert "RecursionError" not in rendered


def test_parse_multi_enum_rejects_duplicates_empty_and_wrong_kind() -> None:
    items = [
        {"kind": "enum", "code": "negro",
         "label_es": {"locale": "es-CL", "value": "Negro"}},
        {"kind": "enum", "code": "negro",
         "label_es": {"locale": "es-CL", "value": "Negro intenso"}},
    ]
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict({"kind": "multi_enum", "items": items},
                                   "field")
    assert any(i.code == "duplicate_enum_code" for i in exc.value.issues)
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict({"kind": "multi_enum", "items": []},
                                   "field")
    assert any(i.code == "invalid_value" for i in exc.value.issues)
    # 项类型必须是 enum 节点。
    wrong = {"kind": "multi_enum",
             "items": [{"kind": "decimal", "text": "1"}]}
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(wrong, "field")
    assert any(i.code == "invalid_type" for i in exc.value.issues)
    # 非 dict 项。
    with pytest.raises(ValidationFailedError):
        structured_value_from_dict(
            {"kind": "multi_enum", "items": ["negro"]}, "field")


def test_parse_measurement_duration_and_range_negatives() -> None:
    # 嵌套 amount 非 decimal 节点。
    for kind, node in (
        ("measurement",
         {"kind": "measurement",
          "amount": {"kind": "enum", "code": "negro",
                     "label_es": {"locale": "es-CL", "value": "Negro"}},
          "unit_code": "g"}),
        ("duration",
         {"kind": "duration",
          "amount": {"kind": "enum", "code": "negro",
                     "label_es": {"locale": "es-CL", "value": "Negro"}},
          "unit_code": "min"}),
    ):
        with pytest.raises(ValidationFailedError):
            structured_value_from_dict(node, "field")  # type: ignore[arg-type]
    # 单位非法。
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "measurement",
             "amount": {"kind": "decimal", "text": "180"},
             "unit_code": "G"}, "field")
    assert any(i.code == "invalid_value" and i.field == "field.unit_code"
               for i in exc.value.issues)
    # 范围 minimum > maximum。
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "range",
             "minimum": {"kind": "decimal", "text": "90"},
             "maximum": {"kind": "decimal", "text": "60"},
             "unit_code": "cm"}, "field")
    assert any(i.code == "invalid_value" for i in exc.value.issues)


def test_parse_identifier_negatives_do_not_echo_content() -> None:
    bad_value = "secret-token-with-129-characters-" + "x" * 100
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "identifier", "value": bad_value, "scheme": None},
            "field")
    assert any(i.code == "invalid_value" for i in exc.value.issues)
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert bad_value not in rendered
    # scheme 非法：内容不回显。
    with pytest.raises(ValidationFailedError) as exc:
        structured_value_from_dict(
            {"kind": "identifier", "value": "007", "scheme": "EAN13"},
            "field")
    assert any(i.code == "invalid_value" for i in exc.value.issues)
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert "EAN13" not in rendered


# --------------------------------------------------------------------------
# S2-01B1 边界：不实现 B2 Registry / B3 Validator 能力
# --------------------------------------------------------------------------


def test_structured_value_types_are_all_exported_from_values() -> None:
    assert STRUCTURED_VALUE_TYPES == (
        DecimalValue, EnumValue, MultiEnumValue, MeasurementValue, RangeValue,
        DurationValue, IdentifierValue,
    )
    assert all(hasattr(core.v2, cls.__name__)
               for cls in STRUCTURED_VALUE_TYPES)


def test_values_module_does_not_implement_b2_b3_or_sku_capability() -> None:
    for name in ("Registry", "ProductTypeDefinition", "convert_unit",
                 "to_base_unit", "unit_registry", "validate_product",
                 "generate_identifier", "generate_gtin", "allocate_sku",
                 "parse_sku"):
        assert not hasattr(core.v2.values, name), name
