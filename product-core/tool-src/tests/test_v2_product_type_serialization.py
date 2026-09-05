"""S2-01B2 Product Type Definition canonical 序列化与严格反序列化测试
（先写后实现）。

覆盖：canonical dict 精确字段集合与稳定顺序；输入顺序变化（字段列表/
枚举选项/允许单位/状态/维度引用/对象键序）不改变 canonical JSON；
serialize→deserialize→serialize 逐字相同；严格 loader 拒绝未知/缺失字段、
重复 JSON key、坏 enum/版本/引用、错误类型、约束形状与字段类型不符、
非 canonical B1 十进制文本与 float 数字、媒体门槛降低；公开错误不回显
任意 object key、路径片段或输入正文。

本测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
模块级 fixture 只为数据根纪律显式声明临时数据根（纯内存，不读取）。
"""

from __future__ import annotations

import copy
import json
import os
from collections import UserDict
from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType

import pytest

from core.v2.enums import DimensionKey, FieldScope, FieldState
from core.v2.errors import ErrorCode, InvalidArgumentError, ValidationFailedError
from core.v2.fields import FormalText
from core.v2.values import DecimalValue
from core.product_types import (
    BooleanConstraint,
    CopyRules,
    DecimalConstraint,
    DimensionPolicy,
    DimensionUsage,
    DurationConstraint,
    EnumConstraint,
    EnumOptionDefinition,
    FieldDefinition,
    FieldType,
    IdentifierConstraint,
    IntegerConstraint,
    MeasurementConstraint,
    MediaRequirements,
    MultiEnumConstraint,
    ProductTypeDefinition,
    RangeConstraint,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
    definition_from_dict,
    definition_from_json,
    definition_to_dict,
    definition_to_json,
)


@pytest.fixture(scope="module", autouse=True)
def _explicit_temp_data_roots(tmp_path_factory: pytest.TempPathFactory) -> None:
    root = tmp_path_factory.mktemp("v2-b2-serialization-data-roots")
    previous = {
        key: os.environ.get(key)
        for key in ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT")
    }
    os.environ["COMMERCE_OPS_DATA_ROOT"] = str(root / "data")
    os.environ["COMMERCE_OPS_SECRETS_ROOT"] = str(root / "secrets")
    yield
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


# ---------------------------------------------------------------------------
# 与 definition 测试一致的合成定义构建器（本模块自包含）
# ---------------------------------------------------------------------------


def es(text: str) -> FormalText:
    return FormalText(text)


def dec(text: str) -> DecimalValue:
    return DecimalValue(Decimal(text))


def opt(code: str, label_es: str) -> EnumOptionDefinition:
    return EnumOptionDefinition(code=code, label_es=label_es)


def pol(scope: FieldScope, required: bool,
        *allowed: FieldState) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required,
                            allowed_states=frozenset(allowed))


def field(field_key: str, field_type: FieldType, constraints: object, *,
          label_es: str, label_zh: str, explanation_zh: str = "说明",
          policies: tuple[ScopeFieldPolicy, ...]) -> FieldDefinition:
    return FieldDefinition(
        field_key=field_key, field_type=field_type, constraints=constraints,
        label_es=es(label_es), label_zh=label_zh,
        explanation_zh=explanation_zh, scope_policies=policies)


def make_type_a() -> ProductTypeDefinition:
    fields = [
        field("marca", FieldType.TEXT, TextConstraint(max_length=120),
              label_es="Marca", label_zh="品牌",
              policies=(pol(FieldScope.PRODUCT, True),
                        pol(FieldScope.STYLE, False, FieldState.INHERIT),
                        pol(FieldScope.VARIANT, False,
                            FieldState.INHERIT))),
        field("descripcion_uso", FieldType.TEXT,
              TextConstraint(max_length=400), label_es="Descripción de uso",
              label_zh="穿着说明",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET,
                            FieldState.NOT_APPLICABLE),)),
        field("nivel_compresion", FieldType.ENUM,
              EnumConstraint(options=(
                  opt("baja", "Compresión baja"),
                  opt("media", "Compresión media"),
                  opt("alta", "Compresión alta"))),
              label_es="Nivel de compresión", label_zh="压缩等级",
              policies=(pol(FieldScope.VARIANT, True),)),
        field("composicion", FieldType.MULTI_ENUM,
              MultiEnumConstraint(options=(
                  opt("algodon", "Algodón"), opt("poliester", "Poliéster"),
                  opt("elastano", "Elastano"))),
              label_es="Composición", label_zh="材质成分",
              policies=(pol(FieldScope.PRODUCT, True),
                        pol(FieldScope.STYLE, False, FieldState.INHERIT),
                        pol(FieldScope.VARIANT, False,
                            FieldState.INHERIT))),
        field("peso_neto", FieldType.DECIMAL,
              DecimalConstraint(minimum=dec("0"), maximum=dec("20")),
              label_es="Peso neto", label_zh="净重（千克）",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("talla_cintura", FieldType.INTEGER,
              IntegerConstraint(minimum=50, maximum=160),
              label_es="Talla de cintura", label_zh="腰围尺码",
              policies=(pol(FieldScope.VARIANT, False, FieldState.UNSET),)),
        field("costura_reforzada", FieldType.BOOLEAN, BooleanConstraint(),
              label_es="Costura reforzada", label_zh="加固缝线",
              policies=(pol(FieldScope.VARIANT, True),)),
        field("gramaje_tejido", FieldType.MEASUREMENT,
              MeasurementConstraint(unit_code="g", allowed_units=("g",)),
              label_es="Gramaje del tejido", label_zh="面料克重",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("rango_largo", FieldType.RANGE,
              RangeConstraint(unit_code="cm", allowed_units=("cm",)),
              label_es="Rango de largo", label_zh="长度范围",
              policies=(pol(FieldScope.VARIANT, True),)),
        field("plazo_garantia", FieldType.DURATION,
              DurationConstraint(unit_code="mes", allowed_units=("mes",)),
              label_es="Plazo de garantía", label_zh="质保期限",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
    ]
    return ProductTypeDefinition(
        product_type_key="calzas_deportivas", sku_category_code="CZD",
        name_es="Calzas deportivas", name_zh="运动紧身裤",
        adapter_version="1.0.0", fields=fields,
        dimension_policy=DimensionPolicy(color=DimensionUsage.REQUIRED,
                                         size=DimensionUsage.REQUIRED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(name_template_fields=("marca",),
                             description_fields=("descripcion_uso",)),
        media_requirements=MediaRequirements(),
    )


def canonical_a() -> dict[str, object]:
    return definition_to_dict(make_type_a())


def deep(node: dict[str, object]) -> dict[str, object]:
    return copy.deepcopy(node)


def field_node(doc: dict[str, object], key: str) -> dict[str, object]:
    for item in doc["fields"]:  # type: ignore[union-attr]
        if isinstance(item, dict) and item.get("field_key") == key:
            return item
    raise AssertionError(f"field {key!r} not found")  # pragma: no cover


def raise_validation(node: object) -> ValidationFailedError:
    try:
        definition_from_dict(node)
    except ValidationFailedError as exc:
        return exc
    raise AssertionError("expected ValidationFailedError")  # pragma: no cover


# ---------------------------------------------------------------------------
# canonical 输出：精确字段集合与稳定顺序
# ---------------------------------------------------------------------------


def test_canonical_top_level_key_set_is_exact() -> None:
    doc = canonical_a()
    assert list(doc) == [
        "definition_schema_version", "product_type_key", "sku_category_code",
        "name_es", "name_zh", "adapter_version", "fields",
        "dimension_policy", "uniqueness", "copy_rules",
        "media_requirements"]
    assert doc["name_es"] == {"locale": "es-CL",
                              "value": "Calzas deportivas"}
    assert doc["dimension_policy"] == {"color": "required",
                                       "size": "required"}
    assert doc["uniqueness"] == {"identity_dimensions": ["color", "size"],
                                 "multiple_styles_allowed": True}
    assert doc["media_requirements"] == {
        "hero_images_per_variant": 1, "min_detail_images": 1,
        "min_image_side_px": 800, "orientation": "square_or_portrait"}


def test_canonical_field_node_shape_and_sorting() -> None:
    doc = canonical_a()
    keys = [item["field_key"] for item in doc["fields"]]  # type: ignore[index]
    assert keys == sorted(keys)
    marca = field_node(doc, "marca")
    assert list(marca) == [
        "field_key", "field_type", "constraints", "label_es", "label_zh",
        "explanation_zh", "scope_policies"]
    assert marca["field_type"] == "text"
    assert marca["constraints"] == {"max_length": 120}
    assert marca["scope_policies"] == [
        {"scope": "product", "required": True, "allowed_states": []},
        {"scope": "style", "required": False,
         "allowed_states": ["inherit"]},
        {"scope": "variant", "required": False,
         "allowed_states": ["inherit"]}]
    descripcion = field_node(doc, "descripcion_uso")
    assert descripcion["scope_policies"] == [
        {"scope": "product", "required": False,
         "allowed_states": ["not_applicable", "unset"]}]
    composicion = field_node(doc, "composicion")
    options = composicion["constraints"]["options"]  # type: ignore[index]
    assert [item["code"] for item in options] == [
        "algodon", "elastano", "poliester"]
    assert options[0]["label_es"] == {"locale": "es-CL",
                                      "value": "Algodón"}


def test_canonical_constraint_nodes_are_exact_per_type() -> None:
    doc = canonical_a()
    assert field_node(doc, "costura_reforzada")["constraints"] == {}
    assert field_node(doc, "nivel_compresion")["constraints"].keys() == \
        {"options"}
    assert field_node(doc, "peso_neto")["constraints"] == {
        "minimum": "0", "maximum": "20"}
    assert field_node(doc, "talla_cintura")["constraints"] == {
        "minimum": 50, "maximum": 160}
    assert field_node(doc, "gramaje_tejido")["constraints"] == {
        "unit_code": "g", "allowed_units": ["g"]}


# ---------------------------------------------------------------------------
# 确定性：输入顺序变化与往返
# ---------------------------------------------------------------------------


def test_canonical_json_is_order_independent() -> None:
    doc = canonical_a()
    # 字段列表倒序；对象键插入顺序打乱；列表成员乱序不影响规范输出。
    shuffled = deep(doc)
    fields = shuffled["fields"]
    assert isinstance(fields, list)
    fields.reverse()
    for node in fields:
        assert isinstance(node, dict)
        policies = node["scope_policies"]
        if isinstance(policies, list) and len(policies) > 1:
            policies.reverse()
        constraints = node["constraints"]
        if isinstance(constraints, dict):
            if "allowed_units" in constraints:
                allowed = constraints["allowed_units"]
                assert isinstance(allowed, list)
                allowed.reverse()
            if "options" in constraints:
                options = constraints["options"]
                assert isinstance(options, list)
                options.reverse()
    first = definition_from_json(definition_to_json(make_type_a()))
    second = definition_from_dict(shuffled)
    assert definition_to_json(first) == definition_to_json(second)
    assert definition_to_dict(first) == definition_to_dict(second)


def test_serialize_deserialize_serialize_is_byte_stable() -> None:
    definition = make_type_a()
    once = definition_to_json(definition)
    reloaded = definition_from_json(once)
    twice = definition_to_json(reloaded)
    assert twice == once
    assert definition_from_json(twice) == reloaded
    assert definition_to_json(definition_from_json(twice)) == once


def test_json_output_is_deterministic_compact() -> None:
    text = definition_to_json(make_type_a())
    assert text == json.dumps(definition_to_dict(make_type_a()),
                              ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"))
    assert text.count("\n") == 0
    assert ", " not in text


# ---------------------------------------------------------------------------
# 严格反序列化：未知/缺失字段与坏枚举
# ---------------------------------------------------------------------------


def test_unknown_fields_are_rejected_everywhere() -> None:
    doc = deep(canonical_a())
    doc["producto"] = "extra"
    exc = raise_validation(doc)
    codes = {issue.code for issue in exc.issues}
    assert "unknown_field" in codes
    # 未知字段一律使用掩码路径（"*" 或 "….*"），不回显任意输入 key。
    assert any(issue.field == "" or issue.field.endswith("*")
               for issue in exc.issues)

    nested = deep(canonical_a())
    marca = field_node(nested, "marca")
    marca["campo_extra"] = True
    exc = raise_validation(nested)
    assert "unknown_field" in {issue.code for issue in exc.issues}

    in_policy = deep(canonical_a())
    field_node(in_policy, "marca")["scope_policies"][1]["extra"] = 1  # type: ignore[index]
    exc = raise_validation(in_policy)
    assert "unknown_field" in {issue.code for issue in exc.issues}

    in_media = deep(canonical_a())
    in_media["media_requirements"]["hero_count"] = 1  # type: ignore[index]
    exc = raise_validation(in_media)
    assert "unknown_field" in {issue.code for issue in exc.issues}


def test_missing_required_keys_are_rejected() -> None:
    for key in ("product_type_key", "sku_category_code", "name_es",
                "adapter_version", "fields", "dimension_policy",
                "uniqueness", "copy_rules", "media_requirements"):
        doc = deep(canonical_a())
        del doc[key]  # type: ignore[misc]
        exc = raise_validation(doc)
        assert any(issue.code == "missing_field" for issue in exc.issues)

    doc = deep(canonical_a())
    del field_node(doc, "marca")["field_key"]
    exc = raise_validation(doc)
    assert any(issue.code == "missing_field" for issue in exc.issues)

    doc = deep(canonical_a())
    del field_node(doc, "marca")["constraints"]
    exc = raise_validation(doc)
    assert any(issue.code == "missing_field" for issue in exc.issues)

    doc = deep(canonical_a())
    del field_node(doc, "peso_neto")["constraints"]["maximum"]  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "missing_field" for issue in exc.issues)


def test_bad_enums_are_rejected() -> None:
    doc = deep(canonical_a())
    field_node(doc, "marca")["scope_policies"][0]["scope"] = "producto"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_enum" for issue in exc.issues)

    doc = deep(canonical_a())
    field_node(doc, "marca")["field_type"] = "texto"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_enum" for issue in exc.issues)

    doc = deep(canonical_a())
    field_node(doc, "marca")["scope_policies"][0]["required"] = "si"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_type" for issue in exc.issues)

    doc = deep(canonical_a())
    doc["dimension_policy"]["color"] = "a veces"  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_enum" for issue in exc.issues)

    doc = deep(canonical_a())
    doc["uniqueness"]["identity_dimensions"].append("color2")  # type: ignore[index,union-attr]
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_enum" for issue in exc.issues)

    doc = deep(canonical_a())
    doc["media_requirements"]["orientation"] = "panoramica"  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_enum" for issue in exc.issues)

    doc = deep(canonical_a())
    marca = field_node(doc, "marca")
    marca["scope_policies"][1]["allowed_states"].append("inherit")  # type: ignore[index,union-attr]
    exc = raise_validation(doc)
    assert any(issue.code == "duplicate_allowed_state"
               for issue in exc.issues)

    doc = deep(canonical_a())
    marca = field_node(doc, "marca")
    marca["scope_policies"][1]["allowed_states"].append("inherit")  # type: ignore[index,union-attr]
    del marca["scope_policies"][1]["allowed_states"][1]  # 恢复唯一
    marca["scope_policies"][1]["allowed_states"][0] = "valor"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_enum" for issue in exc.issues)

    doc = deep(canonical_a())
    field_node(doc, "marca")["scope_policies"][0]["allowed_states"] = \
        ["inherit"]
    exc = raise_validation(doc)
    # PRODUCT 作用域不得允许 INHERIT：构造器拒绝，loader 包装为稳定
    # invalid_value（不回显细节）。
    assert any(issue.code == "invalid_value" for issue in exc.issues)


def test_duplicate_scope_and_schema_version_are_rejected() -> None:
    doc = deep(canonical_a())
    marca = field_node(doc, "marca")
    marca["scope_policies"].append(  # type: ignore[union-attr]
        copy.deepcopy(marca["scope_policies"][0]))
    exc = raise_validation(doc)
    assert any(issue.code == "duplicate_policy_scope"
               for issue in exc.issues)

    doc = deep(canonical_a())
    doc["definition_schema_version"] = "9.9"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value"
               for issue in exc.issues)


def test_bad_versions_and_identifiers_are_rejected() -> None:
    doc = deep(canonical_a())
    doc["adapter_version"] = "banana"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    doc["product_type_key"] = "Calzas!"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    doc["sku_category_code"] = "C9"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    field_node(doc, "marca")["field_key"] = "Marca"
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)


# ---------------------------------------------------------------------------
# 约束形状与字段类型不匹配 / 数值边界（B1 规范十进制）
# ---------------------------------------------------------------------------


def test_wrong_constraint_shape_for_field_type_is_rejected() -> None:
    doc = deep(canonical_a())
    text = field_node(doc, "marca")
    text["constraints"] = {"minimum": 0, "maximum": 10}  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "unknown_field" for issue in exc.issues)

    doc = deep(canonical_a())
    text = field_node(doc, "marca")
    text["constraints"] = {"max_length": 120, "min_length": 2}  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "unknown_field" for issue in exc.issues)

    doc = deep(canonical_a())
    boolean = field_node(doc, "costura_reforzada")
    boolean["constraints"] = {"max_length": 5}  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "unknown_field" for issue in exc.issues)

    doc = deep(canonical_a())
    integer = field_node(doc, "talla_cintura")
    integer["constraints"] = {"max_length": 5}  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "unknown_field" for issue in exc.issues)

    doc = deep(canonical_a())
    enum = field_node(doc, "nivel_compresion")
    enum["constraints"] = {"unit_code": "g",  # type: ignore[index]
                           "allowed_units": ["g"]}
    exc = raise_validation(doc)
    assert any(issue.code == "unknown_field" for issue in exc.issues)


def test_decimal_bounds_require_canonical_b1_text() -> None:
    doc = deep(canonical_a())
    peso = field_node(doc, "peso_neto")
    peso["constraints"] = {"minimum": "0.0",  # type: ignore[index]
                           "maximum": "20"}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    peso = field_node(doc, "peso_neto")
    peso["constraints"] = {"minimum": "1e1",  # type: ignore[index]
                           "maximum": "20"}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    peso = field_node(doc, "peso_neto")
    peso["constraints"] = {"minimum": 1.5,  # type: ignore[index] binary float
                           "maximum": "20"}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_type" for issue in exc.issues)

    doc = deep(canonical_a())
    peso = field_node(doc, "peso_neto")
    peso["constraints"] = {"minimum": 0,  # type: ignore[index] int
                           "maximum": "20"}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_type" for issue in exc.issues)

    doc = deep(canonical_a())
    peso = field_node(doc, "peso_neto")
    peso["constraints"] = {"minimum": "30",  # type: ignore[index] 越界
                           "maximum": "20"}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    # 合法：null 表示无边界；canonical 文本与等值边界。
    doc = deep(canonical_a())
    peso = field_node(doc, "peso_neto")
    peso["constraints"] = {"minimum": None, "maximum": "-0.5"}  # type: ignore[index]
    definition = definition_from_dict(doc)
    result = definition_to_dict(definition)
    result_peso = field_node(result, "peso_neto")
    assert result_peso["constraints"] == {"minimum": None,
                                          "maximum": "-0.5"}


def test_integer_and_list_duplicates_are_rejected() -> None:
    doc = deep(canonical_a())
    integer = field_node(doc, "talla_cintura")
    integer["constraints"] = {"minimum": 200,  # type: ignore[index]
                              "maximum": 50}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    integer = field_node(doc, "talla_cintura")
    integer["constraints"] = {"minimum": 1.5,  # type: ignore[index]
                              "maximum": 50}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_type" for issue in exc.issues)

    doc = deep(canonical_a())
    enum = field_node(doc, "nivel_compresion")
    enum["constraints"]["options"].append(  # type: ignore[index,union-attr]
        copy.deepcopy(enum["constraints"]["options"][0]))  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "duplicate_enum_code"
               for issue in exc.issues)

    doc = deep(canonical_a())
    enum = field_node(doc, "nivel_compresion")
    enum["constraints"]["options"] = []  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    gramaje = field_node(doc, "gramaje_tejido")
    gramaje["constraints"] = {"unit_code": "g",  # type: ignore[index]
                              "allowed_units": ["g", "g"]}
    exc = raise_validation(doc)
    assert any(issue.code == "duplicate_unit_code"
               for issue in exc.issues)

    doc = deep(canonical_a())
    gramaje = field_node(doc, "gramaje_tejido")
    gramaje["constraints"] = {"unit_code": "kg",  # type: ignore[index]
                              "allowed_units": ["g"]}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    gramaje = field_node(doc, "gramaje_tejido")
    gramaje["constraints"] = {"unit_code": "g",  # type: ignore[index]
                              "allowed_units": []}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)


def test_copy_rules_and_uniqueness_references_via_json() -> None:
    doc = deep(canonical_a())
    doc["copy_rules"] = {"name_template_fields": ["marca", "inexistente"],
                         "description_fields": ["descripcion_uso"]}
    exc = raise_validation(doc)
    assert any(issue.code == "unknown_copy_reference"
               for issue in exc.issues)

    doc = deep(canonical_a())
    doc["uniqueness"] = {"identity_dimensions": ["color"],
                         "multiple_styles_allowed": True}
    exc = raise_validation(doc)
    assert any(issue.code == "identity_dimension_mismatch"
               for issue in exc.issues)


def test_duplicate_field_keys_in_json_are_rejected() -> None:
    doc = deep(canonical_a())
    fields = doc["fields"]
    assert isinstance(fields, list)
    fields.append(copy.deepcopy(fields[0]))
    exc = raise_validation(doc)
    assert any(issue.code == "duplicate_field_key"
               for issue in exc.issues)


def test_media_lowering_via_json_is_rejected() -> None:
    doc = deep(canonical_a())
    doc["media_requirements"]["min_detail_images"] = 0  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "media_lowered" for issue in exc.issues)

    doc = deep(canonical_a())
    doc["media_requirements"]["min_image_side_px"] = 799  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "media_lowered" for issue in exc.issues)

    doc = deep(canonical_a())
    doc["media_requirements"]["hero_images_per_variant"] = 2  # type: ignore[index]
    exc = raise_validation(doc)
    assert any(issue.code == "media_hero_not_exact"
               for issue in exc.issues)

    doc = deep(canonical_a())
    doc["media_requirements"] = {  # type: ignore[index]
        "hero_images_per_variant": 1, "min_detail_images": 3,
        "min_image_side_px": 1200, "orientation": "square_only"}
    parsed = definition_from_dict(doc)
    result = definition_to_dict(parsed)
    assert result["media_requirements"] == {  # type: ignore[index]
        "hero_images_per_variant": 1, "min_detail_images": 3,
        "min_image_side_px": 1200, "orientation": "square_only"}


# ---------------------------------------------------------------------------
# JSON 文本层：重复键 / 语法 / 不回显
# ---------------------------------------------------------------------------


def test_duplicate_json_keys_are_rejected_at_any_depth() -> None:
    for text in (
        '{"product_type_key": "a", "product_type_key": "b"}',
        '{"fields": [{"field_key": "a", "field_key": "a"}]}',
        '{"a": {"b": {"c": 1, "c": 2}}}',
    ):
        try:
            definition_from_json(text)
        except ValidationFailedError as exc:
            assert any(issue.code == "duplicate_key"
                       for issue in exc.issues)
        else:  # pragma: no cover
            pytest.fail("duplicate JSON key was accepted")


def test_malformed_json_is_rejected_safely() -> None:
    try:
        definition_from_json('{"definition_schema_version":')
    except ValidationFailedError as exc:
        assert any(issue.code == "malformed_json"
                   for issue in exc.issues)
    else:  # pragma: no cover
        pytest.fail("malformed JSON was accepted")
    try:
        definition_from_json('{"a": 1} trailing')  # type: ignore[arg-type]
    except ValidationFailedError as exc:
        assert any(issue.code == "malformed_json"
                   for issue in exc.issues)
    else:  # pragma: no cover
        pytest.fail("trailing JSON was accepted")


def test_second_synthetic_type_json_roundtrip() -> None:
    """无维度类型（IDENTIFIER/多单位/NOT_APPLICABLE/空 identity）JSON 往返。"""
    document = {
        "definition_schema_version": "1.0",
        "product_type_key": "lamina_decorativa",
        "sku_category_code": "LAM",
        "name_es": {"locale": "es-CL", "value": "Lámina decorativa"},
        "name_zh": "装饰画芯",
        "adapter_version": "1.0.0",
        "fields": [
            {"field_key": "titulo_obra", "field_type": "text",
             "constraints": {"max_length": 200},
             "label_es": {"locale": "es-CL",
                           "value": "Título de la obra"},
             "label_zh": "作品标题", "explanation_zh": "说明",
             "scope_policies": [{"scope": "product", "required": True,
                                 "allowed_states": []}]},
            {"field_key": "ean_obra", "field_type": "identifier",
             "constraints": {"allowed_schemes": ["gtin14", "ean13"]},
             "label_es": {"locale": "es-CL", "value": "EAN de la obra"},
             "label_zh": "作品 EAN", "explanation_zh": "说明",
             "scope_policies": [{"scope": "product", "required": False,
                                 "allowed_states": ["unset"]}]},
            {"field_key": "gramaje_papel", "field_type": "measurement",
             "constraints": {"unit_code": "g",
                             "allowed_units": ["kg", "g"]},
             "label_es": {"locale": "es-CL",
                           "value": "Gramaje del papel"},
             "label_zh": "纸张克重", "explanation_zh": "说明",
             "scope_policies": [{"scope": "product", "required": False,
                                 "allowed_states": ["unset"]}]},
            {"field_key": "ancho_marco", "field_type": "range",
             "constraints": {"unit_code": "mm",
                             "allowed_units": ["cm", "mm"]},
             "label_es": {"locale": "es-CL",
                           "value": "Ancho del marco"},
             "label_zh": "画框宽度", "explanation_zh": "说明",
             "scope_policies": [{"scope": "variant", "required": False,
                                 "allowed_states": ["unset"]}]},
            {"field_key": "color_marco", "field_type": "enum",
             "constraints": {"options": [
                 {"code": "negro", "label_es": {"locale": "es-CL",
                                                  "value": "Negro"}},
                 {"code": "natural", "label_es": {"locale": "es-CL",
                                                     "value": "Natural"}},
                 {"code": "blanco", "label_es": {"locale": "es-CL",
                                                    "value": "Blanco"}}]},
             "label_es": {"locale": "es-CL", "value": "Color del marco"},
             "label_zh": "画框颜色", "explanation_zh": "说明",
             "scope_policies": [
                 {"scope": "product", "required": False,
                  "allowed_states": ["unset", "not_applicable"]}]},
        ],
        "dimension_policy": {"color": "not_used", "size": "not_used"},
        "uniqueness": {"identity_dimensions": [],
                        "multiple_styles_allowed": False},
        "copy_rules": {"name_template_fields": ["titulo_obra"],
                        "description_fields": []},
        "media_requirements": {"hero_images_per_variant": 1,
                                "min_detail_images": 1,
                                "min_image_side_px": 800,
                                "orientation": "square_or_portrait"},
    }
    parsed = definition_from_dict(copy.deepcopy(document))
    canonical = definition_to_dict(parsed)
    assert canonical["uniqueness"] == {"identity_dimensions": [],
                                       "multiple_styles_allowed": False}
    ean = field_node(canonical, "ean_obra")
    assert ean["constraints"] == {"allowed_schemes": ["ean13", "gtin14"]}
    gramaje = field_node(canonical, "gramaje_papel")
    assert gramaje["constraints"] == {"unit_code": "g",
                                       "allowed_units": ["g", "kg"]}
    marco = field_node(canonical, "color_marco")
    assert [option["code"] for option in marco["constraints"]["options"]] \
        == ["blanco", "natural", "negro"]
    assert marco["scope_policies"] == [
        {"scope": "product", "required": False,
         "allowed_states": ["not_applicable", "unset"]}]
    text = definition_to_json(parsed)
    assert definition_to_json(definition_from_json(text)) == text


def test_mapping_inputs_are_accepted_and_copied_safely() -> None:
    """definition_from_dict 及嵌套对象接受 collections.abc.Mapping。"""
    doc = deep(canonical_a())
    # 顶层 UserDict；各嵌套对象用 UserDict / MappingProxyType 包装。
    wrapped = UserDict(doc)
    fields = wrapped["fields"]
    assert isinstance(fields, list)
    fields[0] = UserDict(fields[0])
    node = fields[0]
    node["label_es"] = MappingProxyType(dict(node["label_es"]))
    wrapped["name_es"] = UserDict(dict(wrapped["name_es"]))
    wrapped["copy_rules"] = UserDict(dict(wrapped["copy_rules"]))
    wrapped["uniqueness"] = MappingProxyType(dict(wrapped["uniqueness"]))
    wrapped["media_requirements"] = UserDict(
        dict(wrapped["media_requirements"]))
    parsed = definition_from_dict(wrapped)
    assert definition_to_dict(parsed) == canonical_a()
    # MappingProxyType 顶层同样可用。
    parsed_proxy = definition_from_dict(MappingProxyType(canonical_a()))
    assert definition_to_dict(parsed_proxy) == canonical_a()


class _BoomMapping(Mapping):
    """确定性失败样例：迭代/读取即抛（内容不落入公开错误）。"""

    def __getitem__(self, key: object) -> object:
        raise RuntimeError("TOKEN-MAP-READ-SECRET")

    def __iter__(self):
        raise RuntimeError("TOKEN-MAP-ITER-SECRET")

    def __len__(self) -> int:
        return 3


def test_mapping_read_errors_are_wrapped_safely() -> None:
    exc = raise_validation(_BoomMapping())
    assert any(issue.code == "invalid_mapping" for issue in exc.issues)
    public = repr(exc.to_public())
    assert "TOKEN-MAP-READ-SECRET" not in public
    assert "TOKEN-MAP-ITER-SECRET" not in public
    assert "RuntimeError" not in public

    doc = deep(canonical_a())
    field_node(doc, "marca")["label_es"] = _BoomMapping()
    nested_exc = raise_validation(doc)
    assert any(issue.code == "invalid_mapping"
               for issue in nested_exc.issues)
    assert "TOKEN-MAP" not in repr(nested_exc.to_public())


def test_copy_rules_canonical_keys_are_enforced_by_loader() -> None:
    doc = deep(canonical_a())
    doc["copy_rules"] = {"name_template_fields": [" marca "],
                          "description_fields": []}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)
    assert not any(" marca " in issue.message for issue in exc.issues)

    doc = deep(canonical_a())
    doc["copy_rules"] = {"name_template_fields": ["Marca"],
                          "description_fields": []}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)

    doc = deep(canonical_a())
    doc["copy_rules"] = {"name_template_fields": ["marca", "marca"],
                          "description_fields": []}
    exc = raise_validation(doc)
    assert any(issue.code == "duplicate_copy_reference"
               for issue in exc.issues)

    doc = deep(canonical_a())
    doc["copy_rules"] = {"name_template_fields": [],
                          "description_fields": [" marca"]}
    exc = raise_validation(doc)
    assert any(issue.code == "invalid_value" for issue in exc.issues)


def test_serializer_rejects_subclassed_definitions_exactly() -> None:
    class EvilDef(ProductTypeDefinition):
        __slots__ = ("noise",)

        def self_check(self) -> None:  # 覆写校验入口
            return None

    base = make_type_a()
    evil = EvilDef(
        product_type_key=base.product_type_key,
        sku_category_code=base.sku_category_code, name_es=base.name_es,
        name_zh=base.name_zh, adapter_version=base.adapter_version,
        fields=base.fields, dimension_policy=base.dimension_policy,
        uniqueness=base.uniqueness, copy_rules=base.copy_rules,
        media_requirements=base.media_requirements)
    assert isinstance(evil, ProductTypeDefinition)
    for serializer in (definition_to_dict, definition_to_json):
        with pytest.raises(InvalidArgumentError) as exc:
            serializer(evil)  # type: ignore[arg-type]
        assert "EvilDef" not in repr(exc.value.to_public())


def test_recursion_error_from_json_is_wrapped_safely(
        monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object):
        raise RecursionError("TOKEN-DEEP-SECRET")

    monkeypatch.setattr(json, "loads", _boom)
    try:
        definition_from_json('{"definition_schema_version": "1.0"}')
    except ValidationFailedError as exc:
        assert any(issue.code == "nesting_too_deep"
                   for issue in exc.issues)
        assert not any("TOKEN-DEEP-SECRET" in issue.message
                       for issue in exc.issues)
        assert "TOKEN-DEEP-SECRET" not in repr(exc.to_public())
    else:  # pragma: no cover
        pytest.fail("RecursionError was not wrapped")


def test_errors_never_echo_arbitrary_keys_or_payload() -> None:
    secret_key = "".join(("x-SECRET", "-9f8e7d6c"))
    secret_value = "TOKEN-ABC-1234567890"
    doc = deep(canonical_a())
    doc[secret_key] = secret_value
    exc = raise_validation(doc)
    assert not any(secret_key in issue.field or secret_key in issue.message
                   for issue in exc.issues)
    assert not any(secret_value in issue.message for issue in exc.issues)
    public = exc.to_public()
    assert secret_key not in repr(public)
    assert secret_value not in repr(public)

    # 未知字段路径使用掩码，不回显任意 object key。
    assert all("*" in issue.field or issue.field == ""
               for issue in exc.issues)

    # 超长输入正文与特殊文本不出现在公开错误里（含 CJK 的正文必被拒绝）。
    huge = "中文" * 3000
    doc = deep(canonical_a())
    label = field_node(doc, "marca")["label_es"]
    assert isinstance(label, dict)
    label["value"] = huge + secret_value
    exc = raise_validation(doc)
    assert not any(secret_value in issue.message for issue in exc.issues)
    assert not any(huge[:50] in issue.message for issue in exc.issues)

    # canonical 往返不受正文影响；错误码保持既有 DomainError 家族。
    assert exc.code is ErrorCode.VALIDATION_FAILED
