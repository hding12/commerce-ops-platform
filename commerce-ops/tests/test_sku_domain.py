"""S2-02A 语义 SKU 纯 Application 合同测试。

覆盖：确定性生成规则（默认 Style 省略 / 省略与完整三特征 / STD / 自然扩位 / 顺序 /
结果无空格与完整格式）、代码字符集（大小写 / 空格 / 分隔符 / 长度 / bool 伪装整数 /
静默修正拒绝）、不可变 DTO 与防御复制、批量首次分配请求/结果不变量（variant 唯一、
同一 Product 的全部 assignment 共用同一 product_number）、只读 SkuRegistryPort 方法面
（无 update/delete/reuse/parse）与文档化错误合同、错误不回显输入值、无文件系统副作用。

本测试只用内存值与 tmp_path，不做 SQLite / 锁 / Mutation / 文件 / 网络 / fuzz，
不读取或创建任何正式数据根、state、secrets 或媒体。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import get_type_hints

import pytest

import commerce_ops.application.product as product
import commerce_ops.application.product.sku as sku
from commerce_ops.application.contracts.errors import ErrorCode, InvalidArgumentError
from commerce_ops.application.product import (
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    SkuRegistryPort,
    SkuVariantRequest,
    build_internal_sku,
)

_SKU_RE = re.compile(r"^[A-Z]{2,5}[0-9]{4,}(?:STD|[A-Z0-9]+)$")

CATEGORY = "CAL"
PRODUCT_ID = "p-1001"
PRODUCT_KEY = "cal-0001"
PRODUCT_TYPE_KEY = "socks"
NUMBER = 7


def _basis(**overrides: object) -> SkuGenerationBasis:
    defaults: dict[str, object] = {
        "style_key": "clasico",
        "color": "rojo",
        "size": "talla-42",
        "style_code": None,
        "color_code": "RO",
        "size_code": "42",
    }
    defaults.update(overrides)
    return SkuGenerationBasis(**defaults)  # type: ignore[arg-type]


def _variant(**overrides: object) -> SkuVariantRequest:
    defaults: dict[str, object] = {
        "variant_id": "v-1",
        "variant_key": "cal-0001-v-1",
        "basis": _basis(),
        "legacy_key": None,
    }
    defaults.update(overrides)
    return SkuVariantRequest(**defaults)  # type: ignore[arg-type]


def _request(**overrides: object) -> SkuAllocationRequest:
    defaults: dict[str, object] = {
        "product_id": PRODUCT_ID,
        "product_key": PRODUCT_KEY,
        "product_type_key": PRODUCT_TYPE_KEY,
        "category_code": CATEGORY,
        "variants": [_variant()],
    }
    defaults.update(overrides)
    return SkuAllocationRequest(**defaults)  # type: ignore[arg-type]


_FIXED_ASSIGNED_AT = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


def _assignment(**overrides: object) -> SkuAssignment:
    basis = overrides.pop("basis", _basis()) if isinstance(overrides, dict) else _basis()
    number = overrides.pop("product_number", NUMBER) if isinstance(overrides, dict) else NUMBER
    category = overrides.pop("category_code", CATEGORY) if isinstance(overrides, dict) else CATEGORY
    defaults: dict[str, object] = {
        "internal_sku": build_internal_sku(category, number, basis),
        "product_id": PRODUCT_ID,
        "product_key": PRODUCT_KEY,
        "variant_id": "v-1",
        "variant_key": "cal-0001-v-1",
        "category_code": category,
        "product_number": number,
        "basis": basis,
        "legacy_key": None,
        "assigned_at": _FIXED_ASSIGNED_AT,
    }
    defaults.update(overrides)
    return SkuAssignment(**defaults)  # type: ignore[arg-type]


def _result(**overrides: object) -> SkuAllocationResult:
    defaults: dict[str, object] = {
        "product_id": PRODUCT_ID,
        "product_key": PRODUCT_KEY,
        "product_number": NUMBER,
        "assignments": [_assignment()],
    }
    defaults.update(overrides)
    return SkuAllocationResult(**defaults)  # type: ignore[arg-type]


class _FakeRegistry:
    """仅用于结构性检查与分配演练的最小桩：模拟分配 product_number 并逐 Variant 构造 assignment。"""

    def __init__(self, product_number: int = NUMBER, assigned_at: dt.datetime | None = None) -> None:
        self.product_number = product_number
        self.assigned_at = assigned_at

    def allocate_batch(self, request: SkuAllocationRequest) -> SkuAllocationResult:
        assigned_at = self.assigned_at if self.assigned_at is not None else dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        assignments = tuple(
            SkuAssignment(
                internal_sku=build_internal_sku(request.category_code, self.product_number, variant.basis),
                product_id=request.product_id,
                product_key=request.product_key,
                variant_id=variant.variant_id,
                variant_key=variant.variant_key,
                category_code=request.category_code,
                product_number=self.product_number,
                basis=variant.basis,
                legacy_key=variant.legacy_key,
                assigned_at=assigned_at,
            )
            for variant in request.variants
        )
        return SkuAllocationResult(
            product_id=request.product_id,
            product_key=request.product_key,
            product_number=self.product_number,
            assignments=assignments,
        )

    def get_by_internal_sku(self, internal_sku: str) -> SkuAssignment | None: ...
    def get_by_variant(self, variant_key: str) -> SkuAssignment | None: ...
    def get_product_allocation(self, product_key: str) -> SkuAllocationResult | None: ...


class _RegistryWithoutAllocate:
    def get_by_internal_sku(self, internal_sku: str) -> SkuAssignment | None: ...
    def get_by_variant(self, variant_key: str) -> SkuAssignment | None: ...
    def get_product_allocation(self, product_key: str) -> SkuAllocationResult | None: ...


def _assert_clean_error(excinfo: pytest.ExceptionInfo[InvalidArgumentError], field: str, reason: str) -> None:
    assert isinstance(excinfo.value, InvalidArgumentError)
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    assert excinfo.value.details == {"field": field, "reason": reason}


# =================================================== SkuGenerationBasis（事实快照 + 已确认代码）


def test_basis_stores_fact_snapshot_and_confirmed_codes() -> None:
    basis = _basis(style_code="DEP", color_code="RO", size_code="42")
    assert basis.style_key == "clasico"
    assert basis.color == "rojo"
    assert basis.size == "talla-42"
    assert basis.style_code == "DEP"
    assert basis.color_code == "RO"
    assert basis.size_code == "42"
    field_names = {field.name for field in dataclasses.fields(SkuGenerationBasis)}
    assert {"style_key", "color", "size", "style_code", "color_code", "size_code"} <= field_names


def test_default_style_is_style_code_none() -> None:
    # 默认 Style：style_code=None；事实快照仍存在
    basis = _basis(style_code=None)
    assert basis.style_code is None
    assert basis.style_key == "clasico"


def test_basis_code_defaults_are_none() -> None:
    basis = _basis()
    # _basis 默认只带 color/size 码；显式全 None 也是合法输入
    empty = _basis(style_code=None, color_code=None, size_code=None)
    assert empty.style_code is None
    assert empty.color_code is None
    assert empty.size_code is None


def test_facts_accept_unicode_and_inner_space_but_reject_empty() -> None:
    basis = _basis(style_key="calcetines-algodón", color="Rojo claro", size="Talla única")
    assert basis.color == "Rojo claro"
    with pytest.raises(InvalidArgumentError) as excinfo:
        _basis(color="   ")
    _assert_clean_error(excinfo, "color", "empty")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _basis(size="")
    _assert_clean_error(excinfo, "size", "empty")


@pytest.mark.parametrize("field", ["style_key", "color", "size"])
@pytest.mark.parametrize("bad", [None, 7, True, b"x", ["x"]])
def test_facts_reject_non_strings(field: str, bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _basis(**{field: bad})  # type: ignore[arg-type]
    _assert_clean_error(excinfo, field, "invalid_type")


@pytest.mark.parametrize("field", ["style_key", "color", "size"])
@pytest.mark.parametrize("bad", ["a\nb", "a\tb", "a\x00b", "a\x7fb"])
def test_facts_reject_control_characters(field: str, bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _basis(**{field: bad})
    _assert_clean_error(excinfo, field, "control_characters")


def test_feature_code_charset_upper_ascii_alnum_1_to_5() -> None:
    for field in ("style_code", "color_code", "size_code"):
        for value in ("A", "Z9", "AB12", "12345", "X"):
            assert getattr(_basis(**{field: value}), field) == value  # type: ignore[arg-type]


def test_codes_are_not_silently_corrected() -> None:
    # 不静默修正：小写输入绝不自动转大写，直接拒绝；合法大写原样保留
    with pytest.raises(InvalidArgumentError):
        _basis(color_code="ro")
    assert _basis(color_code="RO").color_code == "RO"


@pytest.mark.parametrize("field", ["style_code", "color_code", "size_code"])
@pytest.mark.parametrize("bad", ["", "  ", "ro", "RO ", " RO", "R.O", "RO-1", "RO_1", "RO/J", "ROJO12", "R" * 6])
def test_feature_codes_reject_invalid_values(field: str, bad: str) -> None:
    # 拒绝空白、小写、分隔符、超长、纯数字过长等；错误 reason 固定
    with pytest.raises(InvalidArgumentError) as excinfo:
        _basis(**{field: bad})
    assert excinfo.value.details["field"] == field
    assert excinfo.value.details["reason"] in {
        "empty", "whitespace", "lowercase", "invalid_length", "invalid_character",
    }


@pytest.mark.parametrize("field", ["style_code", "color_code", "size_code"])
def test_feature_codes_accept_none(field: str) -> None:
    # None 合法：默认 Style / 无此特征码
    assert getattr(_basis(**{field: None}), field) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("field", ["style_code", "color_code", "size_code"])
@pytest.mark.parametrize("bad", [True, 42, 4.2, b"RO"])
def test_feature_codes_reject_non_strings(field: str, bad: object) -> None:
    # bool 伪装整数等一律 invalid_type
    with pytest.raises(InvalidArgumentError) as excinfo:
        _basis(**{field: bad})  # type: ignore[arg-type]
    _assert_clean_error(excinfo, field, "invalid_type")


def test_basis_is_immutable() -> None:
    basis = _basis()
    with pytest.raises(FrozenInstanceError):
        basis.color_code = "XX"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        basis.style_key = "otro"  # type: ignore[misc]
    assert basis == _basis()
    assert hash(basis) == hash(_basis())


# =================================================== build_internal_sku（确定性生成规则）


def test_default_style_only_basis_generates_std() -> None:
    # 无任何特征代码 -> 使用 STD
    basis = _basis(style_code=None, color_code=None, size_code=None)
    assert build_internal_sku(CATEGORY, NUMBER, basis) == "CAL0007STD"
    assert build_internal_sku(CATEGORY, 1, basis) == "CAL0001STD"


def test_default_style_is_omitted_from_sku() -> None:
    # 默认 Style 从 SKU 省略：只拼接 color/size 码，不出现 STD 或 style 占位
    basis = _basis(style_code=None, color_code="RO", size_code="42")
    assert build_internal_sku(CATEGORY, NUMBER, basis) == "CAL0007RO42"
    assert "STD" not in build_internal_sku(CATEGORY, NUMBER, basis)


def test_omitted_individual_feature_codes() -> None:
    # 省略个别特征码：只拼现有码，缺省特征不参与
    only_color = _basis(style_code=None, color_code="RO", size_code=None)
    assert build_internal_sku(CATEGORY, NUMBER, only_color) == "CAL0007RO"
    only_size = _basis(style_code=None, color_code=None, size_code="42")
    assert build_internal_sku(CATEGORY, NUMBER, only_size) == "CAL000742"
    no_color = _basis(style_code="DEP", color_code=None, size_code="42")
    assert build_internal_sku(CATEGORY, NUMBER, no_color) == "CAL0007DEP42"


def test_three_features_combine_in_style_color_size_order() -> None:
    # 固定按 Style→Color→Size 组合
    basis = _basis(style_code="DEP", color_code="RO", size_code="42")
    sku_value = build_internal_sku(CATEGORY, NUMBER, basis)
    assert sku_value == "CAL0007DEPRO42"
    assert sku_value.endswith("DEPRO42")
    reordered = _basis(style_code=None, color_code="RO", size_code="42")
    assert build_internal_sku(CATEGORY, NUMBER, reordered).endswith("RO42")


def test_product_number_natural_expansion_and_minimum_four_digits() -> None:
    basis = _basis(style_code=None, color_code="RO", size_code="42")
    assert build_internal_sku(CATEGORY, 1, basis) == "CAL0001RO42"
    assert build_internal_sku(CATEGORY, 7, basis) == "CAL0007RO42"
    assert build_internal_sku(CATEGORY, 999, basis) == "CAL0999RO42"
    assert build_internal_sku(CATEGORY, 9999, basis) == "CAL9999RO42"
    # 超过 9999 自然扩位，不做截断或回绕
    assert build_internal_sku(CATEGORY, 10000, basis) == "CAL10000RO42"
    assert build_internal_sku(CATEGORY, 123456, basis) == "CAL123456RO42"


@pytest.mark.parametrize("bad", [0, -1, -9999, 1.5, True, False, "7", None])
def test_product_number_must_be_positive_integer(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        build_internal_sku(CATEGORY, bad, _basis())  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] in {"invalid_type", "out_of_range"}


def test_result_has_no_whitespace_and_full_format() -> None:
    for basis in [
        _basis(),
        _basis(style_code="DEP", color_code="RO", size_code="42"),
        _basis(style_code=None, color_code=None, size_code=None),
        _basis(style_code="X", color_code="1", size_code=None),
        _basis(style_code=None, color_code="RO", size_code=None),
    ]:
        for number in (1, 9999, 10000):
            generated = build_internal_sku(CATEGORY, number, basis)
            assert " " not in generated
            assert _SKU_RE.fullmatch(generated) is not None


def test_facts_never_leak_into_or_derive_from_sku() -> None:
    # 事实值不得从完整 SKU 字符串反推：SKU 只含已确认代码与 product_number
    marker = "sentinel-z9-маркер"
    basis = _basis(style_key=f"style-{marker}", color=f"color-{marker}", size=f"size-{marker}")
    generated = build_internal_sku(CATEGORY, NUMBER, basis)
    assert re.fullmatch(r"[A-Z0-9]+", generated) is not None
    assert marker.upper() not in generated
    assert marker not in generated


def test_builder_is_deterministic() -> None:
    basis = _basis(style_code="DEP", color_code="RO", size_code="42")
    first = build_internal_sku(CATEGORY, NUMBER, basis)
    second = build_internal_sku(CATEGORY, NUMBER, _basis(style_code="DEP", color_code="RO", size_code="42"))
    assert first == second == "CAL0007DEPRO42"


def test_builder_validates_category_code() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        build_internal_sku("cal", NUMBER, _basis())  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] == "lowercase"
    with pytest.raises(InvalidArgumentError) as excinfo:
        build_internal_sku("C", NUMBER, _basis())
    assert excinfo.value.details["reason"] == "invalid_length"
    with pytest.raises(InvalidArgumentError) as excinfo:
        build_internal_sku("CA1", NUMBER, _basis())
    assert excinfo.value.details["reason"] == "invalid_character"


def test_builder_rejects_non_basis() -> None:
    for bad in (None, "x", object(), {"style_key": "s"}):
        with pytest.raises(InvalidArgumentError) as excinfo:
            build_internal_sku(CATEGORY, NUMBER, bad)  # type: ignore[arg-type]
        _assert_clean_error(excinfo, "basis", "invalid_type")


def test_category_code_charset() -> None:
    for value in ("SO", "CAL", "ABCDE", "AB"):
        build_internal_sku(value, NUMBER, _basis())
    for bad in ("S", "CALCETIN", "ca", "CAL ", "CAL-1", "C4L", "SO\n", "  CA"):
        with pytest.raises(InvalidArgumentError) as excinfo:
            build_internal_sku(bad, NUMBER, _basis())  # type: ignore[arg-type]
        assert excinfo.value.details["field"] == "category_code"
        assert excinfo.value.details["reason"] in {
            "empty", "whitespace", "control_characters", "lowercase", "invalid_length", "invalid_character",
        }


# =================================================== SkuVariantRequest


def test_variant_request_stores_identities_and_optional_legacy_key() -> None:
    variant = _variant(legacy_key="ML12345678-0")
    assert variant.variant_id == "v-1"
    assert variant.variant_key == "cal-0001-v-1"
    assert variant.legacy_key == "ML12345678-0"
    assert variant.basis.color_code == "RO"
    assert _variant().legacy_key is None
    # 身份 token 沿用清洗语义（去首尾空白、拒绝控制字符）
    assert _variant(variant_id=" v-1 ", variant_key=" cal-0001-v-1 ").variant_id == "v-1"


def test_variant_request_rejects_bad_identity_tokens() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _variant(variant_id="")  # type: ignore[arg-type]
    _assert_clean_error(excinfo, "variant_id", "empty")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _variant(variant_key="a\nb")  # type: ignore[arg-type]
    _assert_clean_error(excinfo, "variant_key", "control_characters")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _variant(variant_id=7)  # type: ignore[arg-type]
    _assert_clean_error(excinfo, "variant_id", "invalid_type")


def test_variant_request_requires_basis_instance() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _variant(basis=None)  # type: ignore[arg-type]
    _assert_clean_error(excinfo, "basis", "invalid_type")


def test_variant_request_is_immutable() -> None:
    variant = _variant()
    with pytest.raises(FrozenInstanceError):
        variant.variant_key = "other"  # type: ignore[misc]
    assert variant == _variant()
    assert hash(variant) == hash(_variant())


# =================================================== SkuAllocationRequest（一次 Product 全量活动 Variant 的批量）


def test_request_fields_non_empty_and_variants_non_empty() -> None:
    request = _request()
    assert request.product_id == PRODUCT_ID
    assert request.product_key == PRODUCT_KEY
    assert request.product_type_key == PRODUCT_TYPE_KEY
    assert request.category_code == CATEGORY
    assert request.variants == (_variant(),)
    for bad_field in ("product_id", "product_key", "product_type_key"):
        with pytest.raises(InvalidArgumentError) as excinfo:
            _request(**{bad_field: ""})  # type: ignore[arg-type]
        _assert_clean_error(excinfo, bad_field, "empty")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _request(variants=[])
    _assert_clean_error(excinfo, "variants", "empty")


def test_request_rejects_invalid_category_code() -> None:
    for bad in ("cal", "", "CA1", "C", "CA L", None):
        with pytest.raises(InvalidArgumentError) as excinfo:
            _request(category_code=bad)  # type: ignore[arg-type]
        assert excinfo.value.details["field"] == "category_code"


def test_request_variant_ids_and_keys_must_be_unique() -> None:
    variants = [_variant(), _variant(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(color_code="NE"))]
    _request(variants=variants)
    with pytest.raises(InvalidArgumentError) as excinfo:
        _request(variants=[_variant(), _variant(variant_id="v-1", variant_key="cal-0001-v-2")])
    _assert_clean_error(excinfo, "variants", "duplicate_variant_id")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _request(variants=[_variant(), _variant(variant_id="v-2", variant_key="cal-0001-v-1")])
    _assert_clean_error(excinfo, "variants", "duplicate_variant_key")


def test_request_defensively_copies_variants_sequence() -> None:
    variants = [_variant(), _variant(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(color_code="NE"))]
    request = _request(variants=variants)
    variants.append(_variant(variant_id="v-3", variant_key="cal-0001-v-3"))
    variants[0] = _variant(variant_id="v-9", variant_key="cal-0001-v-9")
    assert isinstance(request.variants, tuple)
    assert len(request.variants) == 2
    assert request.variants[0].variant_id == "v-1"
    # tuple 输入同样被固定为内部 tuple
    assert _request(variants=tuple(variants)).variants == tuple(variants)


def test_request_rejects_non_sequence_or_non_variant_elements() -> None:
    for bad in (None, "x", 7, _basis()):
        with pytest.raises(InvalidArgumentError) as excinfo:
            _request(variants=bad)  # type: ignore[arg-type]
        _assert_clean_error(excinfo, "variants", "invalid_type")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _request(variants=[_variant(), "not-a-variant"])  # type: ignore[list-item]
    _assert_clean_error(excinfo, "variants", "invalid_type")


def test_request_is_immutable_and_hashable() -> None:
    request = _request(variants=[_variant(), _variant(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(color_code="NE"))])
    with pytest.raises(FrozenInstanceError):
        request.product_key = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        request.variants = ()  # type: ignore[misc]
    assert request == _request(
        variants=[_variant(), _variant(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(color_code="NE"))]
    )
    assert hash(request) == hash(
        _request(variants=[_variant(), _variant(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(color_code="NE"))])
    )


# =================================================== SkuAssignment（内部 SKU + 稳定身份 + 完整 basis）


def test_assignment_round_trip() -> None:
    basis = _basis(style_code="DEP", color_code="RO", size_code="42")
    assigned_at = dt.datetime(2026, 2, 3, 4, 5, 6, tzinfo=dt.timezone.utc)
    assignment = _assignment(
        basis=basis,
        product_number=42,
        variant_id="v-9",
        variant_key="cal-0001-v-9",
        legacy_key="LEG-9",
        assigned_at=assigned_at,
    )
    assert assignment.internal_sku == "CAL0042DEPRO42"
    assert assignment.product_id == PRODUCT_ID
    assert assignment.product_key == PRODUCT_KEY
    assert assignment.variant_id == "v-9"
    assert assignment.variant_key == "cal-0001-v-9"
    assert assignment.basis is basis
    assert assignment.legacy_key == "LEG-9"
    assert assignment.assigned_at == assigned_at


def test_assignment_validates_internal_sku_deterministically() -> None:
    # internal_sku 必须等于 category_code/product_number/basis 的确定性结果
    with pytest.raises(InvalidArgumentError) as excinfo:
        _assignment(internal_sku="CAL0008RO42", product_number=7)  # type: ignore[arg-type]
    _assert_clean_error(excinfo, "internal_sku", "sku_mismatch")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _assignment(internal_sku="CAL0007DEPRO42")  # 特征码与 basis 不符
    _assert_clean_error(excinfo, "internal_sku", "sku_mismatch")
    # 首尾空白按身份 token 清洗语义先行剥离，清洗后与确定性结果一致则接受
    assert _assignment(internal_sku=" CAL0007RO42 ").internal_sku == "CAL0007RO42"


def test_assignment_normalizes_identity_tokens() -> None:
    assignment = _assignment(product_id=" p-1001 ", variant_key=" cal-0001-v-1 ")
    assert assignment.product_id == PRODUCT_ID
    assert assignment.variant_key == "cal-0001-v-1"
    with pytest.raises(InvalidArgumentError) as excinfo:
        _assignment(product_key="")
    _assert_clean_error(excinfo, "product_key", "empty")


def test_assignment_validates_number_category_and_basis() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _assignment(product_number=0)
    _assert_clean_error(excinfo, "product_number", "out_of_range")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _assignment(product_number=True)  # type: ignore[arg-type]
    _assert_clean_error(excinfo, "product_number", "invalid_type")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _assignment(category_code="cal")  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] == "lowercase"
    with pytest.raises(InvalidArgumentError) as excinfo:
        _assignment(basis=None)  # type: ignore[arg-type]
    _assert_clean_error(excinfo, "basis", "invalid_type")


def test_assignment_assigned_at_defaults_to_aware_utc() -> None:
    assignment = SkuAssignment(
        internal_sku=build_internal_sku(CATEGORY, NUMBER, _basis()),
        product_id=PRODUCT_ID,
        product_key=PRODUCT_KEY,
        variant_id="v-1",
        variant_key="cal-0001-v-1",
        category_code=CATEGORY,
        product_number=NUMBER,
        basis=_basis(),
    )
    assert assignment.assigned_at is not None
    assert assignment.assigned_at.tzinfo is not None
    assert assignment.assigned_at.utcoffset() == dt.timedelta(0)


def test_assignment_rejects_naive_assigned_at() -> None:
    with pytest.raises(ValueError):
        _assignment(assigned_at=dt.datetime(2026, 1, 1))  # type: ignore[arg-type]


def test_assignment_is_immutable_and_hashable() -> None:
    assignment = _assignment()
    with pytest.raises(FrozenInstanceError):
        assignment.internal_sku = "CAL0007RO42"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        assignment.assigned_at = None  # type: ignore[misc]
    assert assignment == _assignment()
    assert hash(assignment) == hash(_assignment())


# =================================================== SkuAllocationResult（共享同一 product_number）


def test_result_defensive_copy_and_identity() -> None:
    assignments = [
        _assignment(variant_id="v-1", variant_key="cal-0001-v-1"),
        _assignment(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(color_code="NE")),
    ]
    result = _result(assignments=assignments)
    assignments.append(_assignment(variant_id="v-3", variant_key="cal-0001-v-3"))
    assert isinstance(result.assignments, tuple)
    assert len(result.assignments) == 2
    assert result.product_id == PRODUCT_ID
    assert result.product_key == PRODUCT_KEY
    assert result.product_number == NUMBER


def test_result_requires_non_empty_assignments() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _result(assignments=[])
    _assert_clean_error(excinfo, "assignments", "empty")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _result(assignments=None)  # type: ignore[arg-type]
    _assert_clean_error(excinfo, "assignments", "invalid_type")


def test_result_assignments_must_share_product_number() -> None:
    assignments = [
        _assignment(variant_id="v-1", variant_key="cal-0001-v-1"),
        _assignment(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(color_code="NE"), product_number=8),
    ]
    with pytest.raises(InvalidArgumentError) as excinfo:
        _result(assignments=assignments)
    _assert_clean_error(excinfo, "assignments", "product_number_mismatch")


def test_result_assignments_must_share_product_identity() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _result(assignments=[_assignment(product_key="other-0001")])
    _assert_clean_error(excinfo, "assignments", "product_mismatch")
    with pytest.raises(InvalidArgumentError) as excinfo:
        _result(assignments=[_assignment(product_id="p-9999")])
    _assert_clean_error(excinfo, "assignments", "product_mismatch")


def test_result_rejects_duplicate_variant_identities() -> None:
    assignments = [
        _assignment(variant_id="v-1", variant_key="cal-0001-v-1"),
        _assignment(variant_id="v-1", variant_key="cal-0001-v-2", basis=_basis(color_code="NE")),
    ]
    with pytest.raises(InvalidArgumentError) as excinfo:
        _result(assignments=assignments)
    _assert_clean_error(excinfo, "assignments", "duplicate_variant_id")
    assignments = [
        _assignment(variant_id="v-1", variant_key="cal-0001-v-1"),
        _assignment(variant_id="v-2", variant_key="cal-0001-v-1", basis=_basis(color_code="NE")),
    ]
    with pytest.raises(InvalidArgumentError) as excinfo:
        _result(assignments=assignments)
    _assert_clean_error(excinfo, "assignments", "duplicate_variant_key")


def test_result_is_immutable() -> None:
    result = _result()
    with pytest.raises(FrozenInstanceError):
        result.product_number = 9  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        result.assignments = ()  # type: ignore[misc]
    assert result == _result()
    assert hash(result) == hash(_result())


# =================================================== 整批分配演练（共享 product_number / 全量 Variant）


def test_allocate_batch_assigns_all_active_variants_sharing_product_number() -> None:
    variants = [
        _variant(variant_id="v-1", variant_key="cal-0001-v-1", basis=_basis(style_code=None, color_code="RO", size_code="42")),
        _variant(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(style_code=None, color_code="NE", size_code="42"), legacy_key="LEG-2"),
        _variant(variant_id="v-3", variant_key="cal-0001-v-3", basis=_basis(style_code="DEP", color_code="RO", size_code="40")),
    ]
    request = _request(variants=variants)
    registry = _FakeRegistry(product_number=42)
    result = registry.allocate_batch(request)

    assert result.product_id == PRODUCT_ID
    assert result.product_key == PRODUCT_KEY
    assert result.product_number == 42
    assert len(result.assignments) == 3
    # 全部结果共享同一 product_number，且 SKU 各 Variant 互不相同、与请求一一对应
    assert {assignment.product_number for assignment in result.assignments} == {42}
    assert {assignment.variant_key for assignment in result.assignments} == {
        "cal-0001-v-1", "cal-0001-v-2", "cal-0001-v-3",
    }
    generated = {assignment.internal_sku for assignment in result.assignments}
    assert generated == {"CAL0042RO42", "CAL0042NE42", "CAL0042DEPRO40"}
    for assignment in result.assignments:
        assert assignment.internal_sku == build_internal_sku(
            request.category_code, result.product_number, assignment.basis
        )
        assert _SKU_RE.fullmatch(assignment.internal_sku) is not None


# =================================================== SkuRegistryPort（只读 Port，无 update/delete/reuse/parse）


def test_registry_protocol_surface_is_frozen_without_mutation_interfaces() -> None:
    expected = {"allocate_batch", "get_by_internal_sku", "get_by_variant", "get_product_allocation"}
    assert set(SkuRegistryPort.__protocol_attrs__) == expected
    for forbidden in ("update", "delete", "reuse", "parse"):
        assert forbidden not in set(SkuRegistryPort.__protocol_attrs__)


def test_registry_protocol_is_runtime_checkable() -> None:
    assert isinstance(_FakeRegistry(), SkuRegistryPort)
    assert not isinstance(_RegistryWithoutAllocate(), SkuRegistryPort)


def test_registry_protocol_signatures_reference_frozen_dto_types() -> None:
    allocate_hints = get_type_hints(SkuRegistryPort.allocate_batch)
    assert allocate_hints["request"] is SkuAllocationRequest
    assert allocate_hints["return"] is SkuAllocationResult
    assert get_type_hints(SkuRegistryPort.get_by_internal_sku)["return"] == SkuAssignment | None
    assert get_type_hints(SkuRegistryPort.get_by_variant)["return"] == SkuAssignment | None
    assert get_type_hints(SkuRegistryPort.get_product_allocation)["return"] == SkuAllocationResult | None


def test_allocate_batch_documents_atomicity_errors_and_first_apply() -> None:
    allocate_doc = SkuRegistryPort.allocate_batch.__doc__ or ""
    assert "首次" in allocate_doc or "first" in allocate_doc
    assert "SQLite" in allocate_doc  # 原子性由后续 SQLite 实现承担
    assert "ConflictError" in allocate_doc
    assert "InvalidStateError" in allocate_doc
    assert "幂等" in allocate_doc or "原子" in allocate_doc


def test_read_methods_document_opaque_lookup_and_none_returns() -> None:
    for method in (SkuRegistryPort.get_by_internal_sku, SkuRegistryPort.get_by_variant, SkuRegistryPort.get_product_allocation):
        doc = method.__doc__ or ""
        assert "None" in doc
    assert "不透明" in (SkuRegistryPort.get_by_internal_sku.__doc__ or "")
    assert "解析" in (SkuRegistryPort.get_by_internal_sku.__doc__ or "")
    assert "不解析" in (SkuRegistryPort.get_by_internal_sku.__doc__ or "")
    assert "parse" not in " ".join(m.__name__ for m in (SkuRegistryPort.get_by_internal_sku, SkuRegistryPort.get_by_variant, SkuRegistryPort.get_product_allocation))


# =================================================== 公共面 / 错误卫生 / 无副作用


def test_public_surface_exports_frozen_symbols() -> None:
    expected = {
        "SkuGenerationBasis",
        "SkuVariantRequest",
        "SkuAllocationRequest",
        "SkuAssignment",
        "SkuAllocationResult",
        "SkuRegistryPort",
        "build_internal_sku",
    }
    assert expected <= set(product.__all__)
    for name in expected:
        assert getattr(product, name) is getattr(sku, name)


def test_all_contract_dtos_have_stable_identity_and_no_surprise_fields() -> None:
    for cls in (
        SkuGenerationBasis,
        SkuVariantRequest,
        SkuAllocationRequest,
        SkuAssignment,
        SkuAllocationResult,
    ):
        assert dataclasses.is_dataclass(cls)
        assert cls.__dataclass_params__.frozen  # type: ignore[attr-defined]
        assert cls.__dataclass_params__.slots  # type: ignore[attr-defined]


def test_errors_never_echo_input_values() -> None:
    marker = "ZZQ-SENTINEL-INPUT-913"
    cases: list[tuple[object, ...]] = [
        (SkuGenerationBasis, {"style_key": "s", "color": "c", "size": "z", "color_code": marker.lower()}),
        (
            SkuAllocationRequest,
            {
                "product_id": PRODUCT_ID,
                "product_key": PRODUCT_KEY,
                "product_type_key": PRODUCT_TYPE_KEY,
                "category_code": marker.lower(),
                "variants": [_variant()],
            },
        ),
        (
            SkuAssignment,
            {
                "internal_sku": marker,
                "product_id": PRODUCT_ID,
                "product_key": PRODUCT_KEY,
                "variant_id": "v-1",
                "variant_key": "cal-0001-v-1",
                "category_code": CATEGORY,
                "product_number": NUMBER,
                "basis": _basis(),
            },
        ),
    ]
    for cls, kwargs in cases:
        with pytest.raises(InvalidArgumentError) as excinfo:
            cls(**kwargs)  # type: ignore[arg-type, call-arg]
        error = excinfo.value
        assert marker.lower() not in str(error)
        assert marker.lower() not in repr(error)
        payload_text = json.dumps(error.to_public())
        assert marker.lower() not in payload_text
        assert set(error.details) == {"field", "reason"}


def test_no_contract_exercise_has_filesystem_side_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_root = tmp_path / "data-root"
    secrets_root = tmp_path / "secrets-root"
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data_root))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets_root))
    monkeypatch.chdir(tmp_path)

    request = _request(
        variants=[
            _variant(),
            _variant(variant_id="v-2", variant_key="cal-0001-v-2", basis=_basis(style_code="DEP", color_code="NE", size_code="40")),
        ]
    )
    result = _FakeRegistry(product_number=1).allocate_batch(request)
    assert result.product_number == 1
    assert build_internal_sku(CATEGORY, 9999, _basis(style_code=None, color_code=None, size_code=None)) == "CAL9999STD"
    assert isinstance(_FakeRegistry(), SkuRegistryPort)
    with pytest.raises(InvalidArgumentError):
        _basis(color_code="ro")
    with pytest.raises(InvalidArgumentError):
        _request(variants=[])

    assert list(tmp_path.iterdir()) == []
    assert not data_root.exists()
    assert not secrets_root.exists()
