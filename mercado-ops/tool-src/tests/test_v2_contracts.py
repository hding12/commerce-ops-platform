"""Mercado V2 镜像合同定向测试（S7-01s；纯合同层，无网络/凭证/运行态）。

覆盖 S6-01 镜像 DTO 中 ``CategoryAttribute`` 的变体维度事实字段
``allow_variations``（与平台 ``commerce_ops`` S6-01 合同一致）：

- 向后兼容：既有未传调用保持 ``False``。
- 构造严格拒绝非 bool（int/None/字符串/序列等），不静默强制转换。
- ``to_public()`` 固定输出该字段（含 False，不省略）。
- 其余既有字段（attribute_id/required/domain）语义不变。
"""

from __future__ import annotations

import pytest

from mercado_ops.adapters.v2._clean import InvalidArgumentError
from mercado_ops.adapters.v2.contracts import (
    AttributeSchemaResult,
    CategoryAttribute,
    CategoryAttributeValueLabel,
    CategoryCandidate,
)


def test_category_attribute_allow_variations_backward_compatible_bool() -> None:
    # 既有未传 allow_variations 的构造保持 False（向后兼容）。
    assert CategoryAttribute(attribute_id="TITLE", required=True).allow_variations is False
    assert CategoryAttribute(attribute_id="TITLE").allow_variations is False
    # 显式 bool 接受；既有字段语义不变。
    attribute = CategoryAttribute(
        attribute_id="SIZE",
        required=True,
        domain=("M", "L"),
        allow_variations=True,
    )
    assert attribute.allow_variations is True
    assert attribute.required is True
    assert attribute.domain == ("M", "L")
    # to_public 固定输出该字段（False 也不省略）。
    assert CategoryAttribute(attribute_id="TITLE").to_public() == {
        "attribute_id": "TITLE",
        "required": False,
        "conditional_required": False,
        "allow_variations": False,
        "read_only": False,
        "value_type": None,
        "allow_custom_value": False,
        "domain": None,
    }
    assert CategoryAttribute(
        attribute_id="SIZE", required=True, domain=("M", "L"), allow_variations=True
    ).to_public() == {
        "attribute_id": "SIZE",
        "required": True,
        "conditional_required": False,
        "allow_variations": True,
        "read_only": False,
        "value_type": None,
        "allow_custom_value": False,
        "domain": ["M", "L"],
    }


def test_category_attribute_rejects_non_bool_allow_variations() -> None:
    # 构造严格拒绝非 bool（不把 1/0/"yes" 等当 bool，也不静默回落 False）。
    for bad in (None, 0, 1, "yes", "true", [], ()):
        with pytest.raises(InvalidArgumentError) as excinfo:
            CategoryAttribute(attribute_id="A", allow_variations=bad)  # type: ignore[arg-type]
        assert excinfo.value.details["field"] == "allow_variations"
        assert excinfo.value.details["reason"] == "not_a_bool"


def test_category_attribute_read_only_is_strict_and_public() -> None:
    assert CategoryAttribute(attribute_id="TITLE").read_only is False
    assert CategoryAttribute(attribute_id="TITLE", read_only=True).to_public()["read_only"] is True
    for bad in (None, 0, 1, "yes", [], ()):
        with pytest.raises(InvalidArgumentError) as excinfo:
            CategoryAttribute(attribute_id="A", read_only=bad)  # type: ignore[arg-type]
        assert excinfo.value.details["field"] == "read_only"
        assert excinfo.value.details["reason"] == "not_a_bool"


def test_category_attribute_metadata_is_optional_and_strict() -> None:
    # 缺失新字段维持旧公开结构；有官方数据时保留原样字段。
    legacy = CategoryAttribute(attribute_id="A")
    assert legacy.name is None and legacy.allowed_units is None
    assert "allowed_units" not in legacy.to_public()
    attribute = CategoryAttribute(
        attribute_id="LENGTH", name="Largo",
        value_labels=(CategoryAttributeValueLabel(value_id="SHORT", label="Corto"),),
        allowed_units=["cm", "mm"], default_unit="cm", value_max_length=24,
    )
    assert attribute.to_public()["allowed_units"] == ["cm", "mm"]
    assert attribute.to_public()["value_labels"] == [{"value_id": "SHORT", "label": "Corto"}]
    for field, value in (("allowed_units", "cm"), ("allowed_units", ["cm", 1]),
                         ("default_unit", 1), ("value_max_length", True),
                         ("value_max_length", 0), ("value_max_length", "24")):
        with pytest.raises(InvalidArgumentError):
            CategoryAttribute(attribute_id="A", **{field: value})


def test_attribute_schema_result_public_preserves_allow_variations() -> None:
    # Schema 结果 to_public 逐项保留 allow_variations（AttributeSchemaResult 组合）。
    from datetime import datetime, timezone

    result = AttributeSchemaResult(
        category_id="MLC412051",
        attributes=(
            CategoryAttribute(attribute_id="SIZE", required=True, allow_variations=True),
            CategoryAttribute(attribute_id="BRAND", required=True),
        ),
        retrieved_at=datetime(2026, 9, 9, 12, 0, 0, tzinfo=timezone.utc),
    )
    public = result.to_public()
    by_id = {item["attribute_id"]: item for item in public["attributes"]}
    assert by_id["SIZE"]["allow_variations"] is True
    assert by_id["BRAND"]["allow_variations"] is False
    assert "allow_variations" in by_id["BRAND"]


def test_category_candidate_path_is_optional_verified_and_leaf_bound() -> None:
    legacy = CategoryCandidate(category_id="MLC123", name="Zapatos")
    assert legacy.path_from_root is None and legacy.path_status == "unavailable"
    assert legacy.to_public() == {"category_id": "MLC123", "name": "Zapatos", "path_status": "unavailable"}
    verified = CategoryCandidate(category_id="MLC123", name="Zapatos",
                                 path_from_root=(("MLC1", "Moda"), ("MLC123", "Zapatos")),
                                 path_status="verified")
    assert verified.to_public()["path_from_root"] == [
        {"id": "MLC1", "name": "Moda"}, {"id": "MLC123", "name": "Zapatos"}]
    for invalid_path in (
        (("MLC1", "Moda"), ("MLC123", "Wrong leaf")),
        (("MLC1", "Moda"),),
    ):
        with pytest.raises(InvalidArgumentError):
            CategoryCandidate(category_id="MLC123", name="Zapatos",
                              path_from_root=invalid_path, path_status="verified")
