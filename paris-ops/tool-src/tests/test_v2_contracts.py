"""Paris V2 镜像合同定向测试（S7-01s；纯合同层，无网络/凭证/运行态）。

覆盖镜像 DTO 中 ``CategoryAttribute`` 的变体维度事实字段 ``allow_variations``
（与平台 ``commerce_ops`` S6-01 合同一致）：

- 向后兼容：既有未传调用保持 ``False``。
- 构造严格拒绝非 bool（int/None/字符串/序列等），不静默强制转换。
- ``to_public()`` 固定输出该字段（含 False，不省略）。
- 其余既有字段（attribute_id/required/domain）语义不变。
"""

from __future__ import annotations

import pytest

from paris_ops.adapters.v2.contracts import (
    AttributeSchemaResult,
    CategoryAttribute,
    InvalidArgumentError,
)

_FAMILY_ID = "fam-00000000-0000-0000-0000-000000000001"


def test_category_attribute_allow_variations_backward_compatible_bool() -> None:
    # 既有未传 allow_variations 的构造保持 False（向后兼容）。
    assert CategoryAttribute(attribute_id="attr-1", required=True).allow_variations is False
    assert CategoryAttribute(attribute_id="attr-1").allow_variations is False
    # 显式 bool 接受；既有字段语义不变。
    attribute = CategoryAttribute(
        attribute_id="attr-1",
        required=True,
        domain=("A", "B"),
        allow_variations=True,
    )
    assert attribute.allow_variations is True
    assert attribute.required is True
    assert attribute.domain == ("A", "B")
    # to_public 固定输出该字段（False 也不省略）。
    assert CategoryAttribute(attribute_id="attr-1").to_public() == {
        "attribute_id": "attr-1",
        "required": False,
        "conditional_required": False,
        "allow_variations": False,
        "read_only": False,
        "value_type": None,
        "allow_custom_value": False,
        "domain": None,
    }
    assert CategoryAttribute(
        attribute_id="attr-1", required=True, domain=("A", "B"), allow_variations=True
    ).to_public() == {
        "attribute_id": "attr-1",
        "required": True,
        "conditional_required": False,
        "allow_variations": True,
        "read_only": False,
        "value_type": None,
        "allow_custom_value": False,
        "domain": ["A", "B"],
    }


def test_category_attribute_rejects_non_bool_allow_variations() -> None:
    # 构造严格拒绝非 bool（不把 1/0/"yes" 等当 bool，也不静默回落 False）。
    for bad in (None, 0, 1, "yes", "true", [], ()):
        with pytest.raises(InvalidArgumentError) as excinfo:
            CategoryAttribute(attribute_id="attr-1", allow_variations=bad)  # type: ignore[arg-type]
        assert excinfo.value.details["field"] == "allow_variations"
        assert excinfo.value.details["reason"] == "not_a_bool"


def test_category_attribute_mirrors_optional_platform_fields_and_rejects_bad_types() -> None:
    attribute = CategoryAttribute(
        attribute_id="attr-1",
        required=True,
        conditional_required=True,
        domain=("A", "B"),
        value_type="string",
        allow_custom_value=True,
        allow_variations=True,
        read_only=True,
        hierarchy="COLOR",
    )
    assert attribute.to_public() == {
        "attribute_id": "attr-1",
        "required": True,
        "conditional_required": True,
        "allow_variations": True,
        "read_only": True,
        "value_type": "string",
        "allow_custom_value": True,
        "domain": ["A", "B"],
        "hierarchy": "COLOR",
    }
    for field in ("conditional_required", "allow_custom_value", "read_only"):
        with pytest.raises(InvalidArgumentError) as excinfo:
            CategoryAttribute(attribute_id="attr-1", **{field: 1})  # type: ignore[arg-type]
        assert excinfo.value.details["field"] == field
        assert excinfo.value.details["reason"] == "not_a_bool"
    with pytest.raises(InvalidArgumentError) as excinfo:
        CategoryAttribute(attribute_id="attr-1", hierarchy="color")
    assert excinfo.value.details["field"] == "hierarchy"
    with pytest.raises(InvalidArgumentError) as excinfo:
        CategoryAttribute(attribute_id="attr-1", value_type=" string ")
    assert excinfo.value.details["field"] == "value_type"


def test_attribute_schema_result_public_preserves_allow_variations() -> None:
    # Schema 结果 to_public 逐项保留 allow_variations（AttributeSchemaResult 组合）。
    from datetime import datetime, timezone

    result = AttributeSchemaResult(
        category_id=_FAMILY_ID,
        attributes=(
            CategoryAttribute(attribute_id="attr-1", required=True, allow_variations=True),
            CategoryAttribute(attribute_id="attr-2", required=False),
        ),
        retrieved_at=datetime(2026, 9, 9, 12, 0, 0, tzinfo=timezone.utc),
    )
    public = result.to_public()
    by_id = {item["attribute_id"]: item for item in public["attributes"]}
    assert by_id["attr-1"]["allow_variations"] is True
    assert by_id["attr-2"]["allow_variations"] is False
    assert "allow_variations" in by_id["attr-2"]
