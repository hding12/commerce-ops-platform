"""S2-01A/01B1 core.v2 确定性 canonical 序列化/严格反序列化测试（先写后实现）。

覆盖：正式身份（product_type_key/adapter_version/legacy_key）往返、层级/声明态/
维度/生命周期/媒体引用/补充事实保留、输入顺序无关确定性、未知字段/坏 enum/
重复键/类型漂移 fail-closed、duplicate_key 不回显输入、FieldValue 无 raw_input、
S2-01B1 结构化值嵌入 Product fields 后的 canonical kind 判别与严格反序列化。
测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
"""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from core.v2.enums import (
    Confidence,
    DimensionKey,
    FieldScope,
    FieldState,
    ItemStatus,
    Locale,
    ProductStatus,
)
from core.v2.errors import (
    ErrorCode,
    InvalidArgumentError,
    ValidationFailedError,
)
from core.v2.fields import FieldValue, FormalText
from core.v2.models import (
    DEFAULT_KEY,
    MediaRef,
    Product,
    SkuBasis,
    SkuRef,
    Style,
    SupplementalFact,
    Variant,
    VariantDims,
)
from core.v2.serialization import (
    product_from_dict,
    product_from_json,
    product_to_dict,
    product_to_json,
)
from core.v2.size_measurements import SizeMeasurementRecord, SizeMeasurementValue
from core.v2.values import (
    DecimalValue,
    DurationValue,
    EnumValue,
    IdentifierValue,
    MeasurementValue,
    MultiEnumValue,
    RangeValue,
)


def fv(state: FieldState, value: object = None) -> FieldValue:
    return FieldValue(state, value=value)


def media(sha: str, filename: str | None = None) -> MediaRef:
    return MediaRef(sha256=sha, filename=filename)


def fact(key: str, name_es: str, value_es: str,
         explanation_zh: str | None = None) -> SupplementalFact:
    return SupplementalFact(key=key, name_es=name_es, value_es=value_es,
                            explanation_zh=explanation_zh, source="user",
                            confidence=Confidence.MEDIUM)


def rich_variant_azul() -> Variant:
    return Variant(
        variant_id="v-1001",
        variant_key="v-azul",
        dimensions=VariantDims(color="azul", size="m"),
        fields={
            "etiqueta_cuidado": fv(FieldState.VALUE,
                                   FormalText("Lavar a máquina")),
            "color_heredado": fv(FieldState.INHERIT),
        },
        sku=SkuRef(internal_sku="CAL-0001-AZO-UNI",
                   basis=SkuBasis(style_key="din", color="azul", size="m")),
        detail_media_refs=(media("a" * 64, "detalle-azul-1.jpg"),
                           media("b" * 64, "detalle-azul-2.jpg")),
    )


def rich_variant_negro_archived() -> Variant:
    return Variant(
        variant_id="v-1002",
        variant_key="v-negro",
        status=ItemStatus.ARCHIVED,
        dimensions=VariantDims(color="negro"),
        fields={"not_applicable_ejemplo": fv(FieldState.NOT_APPLICABLE)},
        sku=SkuRef(internal_sku="CAL-0002-NEG-UNI",
                   basis=SkuBasis(style_key="din", color="negro", size=None)),
    )


def rich_product() -> Product:
    return Product(
        product_id="p-1001",
        product_key="leggings-deportivos",
        product_type_key="leggings",
        adapter_version="1.2.0",
        name=FormalText("Leggings deportivos"),
        status=ProductStatus.STOPPING,
        fields={
            "marca": fv(FieldState.VALUE, FormalText("Nike")),
            "temporada": fv(FieldState.UNSET),
            "genero": fv(FieldState.NOT_APPLICABLE),
        },
        supplementary_facts=(
            fact("etiqueta", "Etiqueta", "Tejido suave", "柔软面料"),
            fact("uso", "Uso", "Deportivo"),
        ),
        styles=(
            Style(
                style_id="s-1001",
                style_key="din",
                name="Dinosaurio",
                fields={"descripcion": fv(FieldState.VALUE,
                                          FormalText("Dinosaurio"))},
                variants=(rich_variant_azul(), rich_variant_negro_archived()),
            ),
            Style(
                style_id="s-1002",
                style_key="cir",
                name="Círculo",
                fields={"estado": fv(FieldState.UNSET)},
                variants=(Variant(
                    variant_id="v-1003",
                    variant_key="v-circulo",
                    dimensions=VariantDims(color="blanco", size="one_size"),
                    fields={"contorno": fv(FieldState.VALUE,
                                            DecimalValue(Decimal("2.5")))},
                ),),
            ),
        ),
    )


def single_default() -> Product:
    return Product(
        product_id="p-2",
        product_key="bufanda-algodon",
        product_type_key="shawl",
        adapter_version="1",
        name="Bufanda de algodón",
        styles=(Style(style_id="s-2", style_key=DEFAULT_KEY, name="Base",
                      variants=(
            Variant(variant_id="v-2", variant_key=DEFAULT_KEY),
        ),),),
    )


def legacy_product() -> Product:
    """legacy 商品：key 原样保留（空格/括号），单 Style 保留原 key。"""
    return Product(
        product_id="p-2001",
        product_key="Toalla de playa [2024-verano]",
        legacy_key=True,
        product_type_key="toalla-y-toallon",
        adapter_version="2024.1",
        name="Toalla de playa",
        fields={"detalle": fv(FieldState.VALUE, FormalText("Estampado clásico"))},
        supplementary_facts=(fact("uso", "Uso", "Playa"),),
        styles=(Style(style_id="s-2001", style_key="playa",
                      name="Diseño playa", variants=(
            Variant(variant_id="v-2001", variant_key="Azul [Talla única]",
                    legacy_key=True,
                    dimensions=VariantDims(color="azul"),
                    fields={"borde": fv(FieldState.VALUE,
                                        FormalText("Flecos"))}),
            Variant(variant_id="v-2002", variant_key="Verde",
                    legacy_key=True,
                    dimensions=VariantDims(color="verde")),
        ),),),
    )


def issue_list(err: ValidationFailedError) -> list[tuple[str, str]]:
    return [(i.field, i.code) for i in err.issues]


# --------------------------------------------------------------------------
# canonical dict 往返与确定性
# --------------------------------------------------------------------------


def test_rich_product_dict_roundtrip() -> None:
    p = rich_product()
    d = product_to_dict(p)
    assert set(d) == {"product_id", "product_key", "legacy_key",
                      "product_type_key", "adapter_version", "name", "status",
                      "fields", "styles", "supplementary_facts"}
    assert d["product_type_key"] == "leggings"
    assert d["adapter_version"] == "1.2.0"
    assert d["legacy_key"] is False
    assert d["name"] == {"locale": "es-CL", "value": "Leggings deportivos"}
    assert d["status"] == "stopping"
    restored = product_from_dict(d)
    assert restored == p
    assert product_to_dict(restored) == d


def test_product_identity_and_legacy_roundtrip() -> None:
    p = legacy_product()
    assert p.legacy_key is True
    assert p.styles[0].style_key == "playa"  # legacy 单 Style 保留原 key
    d = product_to_dict(p)
    assert d["legacy_key"] is True
    assert d["product_key"] == "Toalla de playa [2024-verano]"
    assert d["styles"][0]["variants"][0]["variant_key"] == "Azul [Talla única]"
    assert d["styles"][0]["variants"][0]["legacy_key"] is True
    restored = product_from_dict(d)
    assert restored == p
    assert product_from_json(product_to_json(p)) == p
    # 非 legacy 变体/商品显式携带 false。
    d2 = product_to_dict(single_default())
    assert d2["legacy_key"] is False
    assert d2["styles"][0]["variants"][0]["legacy_key"] is False


def test_variant_name_is_optional_and_old_json_roundtrips_byte_for_byte() -> None:
    old_json = product_to_json(legacy_product())
    restored = product_from_json(old_json)
    assert product_to_json(restored) == old_json

    named = Variant(variant_id="v-named", variant_key=DEFAULT_KEY, name="Tallaje regular")
    named_product = Product(
        product_id="p-named", product_key="named", product_type_key="apparel",
        adapter_version="1", name="Producto", styles=(Style(
            style_id="s-named", style_key=DEFAULT_KEY, name="Base", variants=(named,)
        ),),
    )
    assert product_to_dict(named_product)["styles"][0]["variants"][0]["name"] == {
        "locale": "es-CL", "value": "Tallaje regular"
    }


def test_canonical_preserves_hierarchy_states_and_refs() -> None:
    d = product_to_dict(rich_product())
    assert d["fields"]["marca"] == {"state": "value",
                                    "value": {"locale": "es-CL", "value": "Nike"}}
    assert d["fields"]["temporada"] == {"state": "unset", "value": None}
    style = d["styles"][0]
    assert style["style_key"] == "din"
    assert style["variants"][0]["dimensions"] == {"color": "azul", "size": "m"}
    assert style["variants"][0]["sku"]["internal_sku"] == "CAL-0001-AZO-UNI"
    assert style["variants"][0]["sku"]["basis"] == {
        "style_key": "din", "color": "azul", "size": "m"}
    assert style["variants"][0]["status"] == "active"
    assert style["variants"][1]["status"] == "archived"
    assert [r["sha256"] for r in style["variants"][0]["detail_media_refs"]] == [
        "a" * 64, "b" * 64]
    facts = d["supplementary_facts"]
    assert [f["key"] for f in facts] == ["etiqueta", "uso"]  # 稳定排序
    assert facts[0]["name_es"] == {"locale": "es-CL", "value": "Etiqueta"}
    assert facts[0]["explanation_zh"] == "柔软面料"


def test_roundtrip_is_stable_under_input_order_changes() -> None:
    p = rich_product()
    # 字段 dict 插入顺序、facts 顺序变化不影响模型与 canonical 输出。
    p2 = Product(
        product_id="p-1001",
        product_key="leggings-deportivos",
        product_type_key="leggings",
        adapter_version="1.2.0",
        name=FormalText("Leggings deportivos"),
        status=ProductStatus.STOPPING,
        fields={k: p.fields[k] for k in reversed(list(p.fields))},
        supplementary_facts=tuple(reversed(p.supplementary_facts)),
        styles=p.styles,
    )
    assert p2 == p
    assert product_to_dict(p2) == product_to_dict(p)
    assert product_to_json(p2) == product_to_json(p)


def test_json_output_is_deterministic_compact() -> None:
    p = rich_product()
    s = product_to_json(p)
    assert "\n" not in s
    assert s == product_to_json(product_from_json(s))
    assert json.loads(s) == product_to_dict(p)
    # 再次序列化稳定。
    assert product_to_json(product_from_dict(product_to_dict(p))) == s


def test_style_name_is_canonical_and_byte_stable() -> None:
    p = multi_style_no_dims_product()
    assert p.styles[0].name == FormalText("Base")
    assert p.styles[1].name == FormalText("Dinosaurio")
    d = product_to_dict(p)
    # Style 节点固定 name 字段且位置在稳定身份之后。
    assert list(d["styles"][0]) == ["style_id", "style_key", "name",
                                     "status", "fields", "variants"]
    assert d["styles"][0]["name"] == {"locale": "es-CL", "value": "Base"}
    assert d["styles"][1]["name"] == {"locale": "es-CL",
                                        "value": "Dinosaurio"}
    restored = product_from_json(product_to_json(p))
    assert restored == p
    assert product_to_json(restored) == product_to_json(p)
    # serialize-deserialize-serialize 逐字稳定。
    assert product_to_json(product_from_json(product_to_json(p))) == \
        product_to_json(p)


def test_style_name_strict_parse_requires_field_and_rejects_bad_content() -> None:
    # 缺失 name：missing_field（严格反序列化不按 style_key/任何默认回退）。
    d = product_to_dict(rich_product())
    d["styles"][1].pop("name")
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("styles[1].name", "missing_field") in issue_list(exc.value)

    # 裸字符串（非 {locale, value} 对象）→ invalid_type。
    d = product_to_dict(rich_product())
    d["styles"][0]["name"] = "Dinosaurio"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("styles[0].name", "invalid_type") in issue_list(exc.value)

    # 非受控 locale → invalid_enum；受控但非 es-CL（zh-CN）→ invalid_value。
    d = product_to_dict(rich_product())
    d["styles"][0]["name"]["locale"] = "fr-FR"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("styles[0].name.locale", "invalid_enum") in issue_list(exc.value)

    d = product_to_dict(rich_product())
    d["styles"][0]["name"]["locale"] = "zh-CN"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("styles[0].name", "invalid_value") in issue_list(exc.value)

    # 中文正文 / 空正文 → invalid_value（公开错误不泄露输入正文）。
    d = product_to_dict(rich_product())
    d["styles"][0]["name"]["value"] = "中文款式名"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("styles[0].name", "invalid_value") in issue_list(exc.value)

    d = product_to_dict(rich_product())
    d["styles"][0]["name"]["value"] = "   "
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("styles[0].name", "invalid_value") in issue_list(exc.value)


def test_renamed_style_name_survives_full_roundtrip() -> None:
    p = multi_style_no_dims_product().rename_style("din", "Dinosaurio Rex")
    s = product_to_json(p)
    assert '"value":"Dinosaurio Rex"' in s
    restored = product_from_json(s)
    assert restored == p
    assert product_to_json(restored) == s


def test_json_roundtrip_for_default_archived_and_legacy_products() -> None:
    archived = (rich_product()
                .transition_status(ProductStatus.STOPPED)
                .transition_status(ProductStatus.ARCHIVED))
    for p in (single_default(), archived, legacy_product()):
        s = product_to_json(p)
        restored = product_from_json(s)
        assert restored == p
        assert product_to_json(restored) == s


def test_inherit_and_unset_and_not_applicable_survive_roundtrip() -> None:
    p = rich_product()
    assert p.styles[0].variants[0].fields["color_heredado"].state is FieldState.INHERIT
    for _ in range(2):  # 两次往返幂等
        p = product_from_dict(product_to_dict(p))
    assert p.fields["temporada"].state is FieldState.UNSET
    assert p.fields["genero"].state is FieldState.NOT_APPLICABLE
    assert p.styles[0].variants[1].fields["not_applicable_ejemplo"].state is \
        FieldState.NOT_APPLICABLE
    assert p.styles[0].variants[0].fields["color_heredado"].state is FieldState.INHERIT


def test_field_value_canonical_never_contains_raw_input() -> None:
    p = rich_product()
    d = product_to_dict(p)
    marca = d["fields"]["marca"]
    assert list(marca) == ["state", "value"]
    raw_doc = dict(marca)
    raw_doc["raw_input"] = "耐克 nike 尼龙"  # 旧 schema 不允许
    fields_doc = {k: v for k, v in d["fields"].items() if k != "marca"}
    fields_doc["marca"] = raw_doc
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict({**d, "fields": fields_doc})
    # 只断言 unknown_field，且公开输出不泄露淘汰字段值/键文本。
    assert any(code == "unknown_field" for _, code in issue_list(exc.value))
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert "耐克" not in rendered and "nike" not in rendered
    # 模型对象与 JSON 均无 raw_input。
    assert not hasattr(p.fields["marca"], "raw_input")
    assert "raw_input" not in product_to_json(p)


# --------------------------------------------------------------------------
# 未知字段 / 缺失字段 fail-closed
# --------------------------------------------------------------------------

_UNKNOWN_CASES = [
    {"path": "top-level", "edit": lambda d: d.update({"unknown": 1})},
    {"path": "style", "edit": lambda d: d["styles"][0].update({"extra": 1})},
    {"path": "variant", "edit": lambda d: d["styles"][0]["variants"][0].update({"x": 1})},
    {"path": "product field", "edit": lambda d: d["fields"]["marca"].update({"zzz": 1})},
    {"path": "fact", "edit": lambda d: d["supplementary_facts"][0].update({"zz": 1})},
    {"path": "media", "edit": lambda d: d["styles"][0]["variants"][0]
        ["detail_media_refs"][0].update({"zz": 1})},
    {"path": "sku", "edit": lambda d: d["styles"][0]["variants"][0]["sku"].update({"zz": 1})},
    {"path": "basis", "edit": lambda d: d["styles"][0]["variants"][0]["sku"]
        ["basis"].update({"zz": 1})},
    {"path": "dims", "edit": lambda d: d["styles"][0]["variants"][0]
        ["dimensions"].update({"talla": "xl"})},
    {"path": "formal-text", "edit": lambda d: d["name"].update({"zz": 1})},
]


@pytest.mark.parametrize("case", _UNKNOWN_CASES, ids=[c["path"] for c in _UNKNOWN_CASES])
def test_unknown_fields_are_rejected(case: dict) -> None:
    d = product_to_dict(rich_product())
    case["edit"](d)  # type: ignore[operator]
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    issues = issue_list(exc.value)
    assert any(code == "unknown_field" for _, code in issues)
    assert all(code in {"unknown_field", "duplicate_key"} for _, code in issues)


_MISSING_CASES = [
    ("product_id", lambda d: d.pop("product_id")),
    ("product_type_key", lambda d: d.pop("product_type_key")),
    ("adapter_version", lambda d: d.pop("adapter_version")),
    ("legacy_key", lambda d: d.pop("legacy_key")),
    ("name", lambda d: d.pop("name")),
    ("style name", lambda d: d["styles"][0].pop("name")),
    ("fields", lambda d: d["styles"][0].pop("fields")),
    ("variant sku", lambda d: d["styles"][0]["variants"][0].pop("sku")),
    ("dims", lambda d: d["styles"][0]["variants"][0].pop("dimensions")),
    ("media sha", lambda d: d["styles"][0]["variants"][0]
        ["detail_media_refs"][0].pop("sha256")),
    ("fact key", lambda d: d["supplementary_facts"][0].pop("key")),
    ("fieldvalue state", lambda d: d["fields"]["marca"].pop("state")),
]


@pytest.mark.parametrize("case", _MISSING_CASES, ids=[c[0] for c in _MISSING_CASES])
def test_missing_required_keys_are_rejected(case: tuple[str, object]) -> None:
    d = product_to_dict(rich_product())
    case[1](d)  # type: ignore[operator]
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert any(code == "missing_field" for _, code in issue_list(exc.value))


# --------------------------------------------------------------------------
# 坏 enum / 类型漂移 fail-closed
# --------------------------------------------------------------------------


def test_bad_enums_are_rejected() -> None:
    d = product_to_dict(rich_product())
    d["status"] = "zombie"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("status", "invalid_enum") in issue_list(exc.value)

    d = product_to_dict(rich_product())
    d["name"]["locale"] = "fr-FR"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert any(code == "invalid_enum" for _, code in issue_list(exc.value))

    d = product_to_dict(rich_product())
    d["styles"][0]["variants"][0]["status"] = "stopped"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("styles[0].variants[0].status", "invalid_enum") in issue_list(exc.value)

    d = product_to_dict(rich_product())
    d["fields"]["marca"]["state"] = "maybe"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("fields.marca.state", "invalid_enum") in issue_list(exc.value)

    d = product_to_dict(rich_product())
    d["supplementary_facts"][0]["confidence"] = "very"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("supplementary_facts[0].confidence", "invalid_enum") in issue_list(exc.value)


def test_type_drift_is_rejected() -> None:
    cases: list[tuple[str, object]] = [
        ("name string", lambda d: d.update({"name": "Leggings"})),
        ("status int", lambda d: d.update({"status": 3})),
        ("legacy_key str", lambda d: d.update({"legacy_key": "yes"})),
        ("product_type_key int", lambda d: d.update({"product_type_key": 3})),
        ("adapter_version int", lambda d: d.update({"adapter_version": 3})),
        ("fields list", lambda d: d.update({"fields": []})),
        ("styles str", lambda d: d.update({"styles": "x"})),
        ("dims str", lambda d: d["styles"][0]["variants"][0]
            .update({"dimensions": "azul"})),
        ("sku int", lambda d: d["styles"][0]["variants"][0]
            .update({"sku": 123})),
        ("basis style int", lambda d: d["styles"][0]["variants"][0]["sku"]
            ["basis"].update({"style_key": 1})),
        ("sha int", lambda d: d["styles"][0]["variants"][0]
            ["detail_media_refs"][0].update({"sha256": 7})),
        ("fieldvalue value list-of-dict", lambda d: d["fields"]["marca"]
            .update({"value": [{"a": 1}]})),
        ("fact explanation int", lambda d: d["supplementary_facts"][0]
            .update({"explanation_zh": 9})),
        ("fact name int", lambda d: d["supplementary_facts"][0]
            .update({"name_es": 9})),
        ("variant list item str", lambda d: d["styles"][0]
            .update({"variants": ["v"]})),
    ]
    for name, mutate in cases:
        d = product_to_dict(rich_product())
        mutate(d)  # type: ignore[operator]
        with pytest.raises(ValidationFailedError) as exc:
            product_from_dict(d)
        codes = {code for _, code in issue_list(exc.value)}
        assert "invalid_type" in codes or "invalid_value" in codes, name


def test_product_identity_content_validation_on_input() -> None:
    d = product_to_dict(rich_product())
    d["product_type_key"] = "Leggings Deportivos"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("product_type_key", "invalid_value") in issue_list(exc.value)

    d = product_to_dict(rich_product())
    d["adapter_version"] = ""
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("adapter_version", "invalid_value") in issue_list(exc.value)


def test_formal_text_content_validation_on_input() -> None:
    d = product_to_dict(rich_product())
    d["name"] = {"locale": "es-CL", "value": "紧身裤 中文"}
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("name", "invalid_value") in issue_list(exc.value)

    d = product_to_dict(rich_product())
    d["fields"]["marca"]["value"] = {"locale": "es-CL", "value": ""}
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert ("fields.marca.value", "invalid_value") in issue_list(exc.value)


def test_duplicate_keys_in_json_are_rejected() -> None:
    doc = product_to_json(single_default())
    # 在顶层复制 "product_id" 键（compact 分隔符：冒号后无空格）。
    dup = doc.replace('"product_id":"p-2"',
                      '"product_id":"p-2","product_id":"p-3"', 1)
    with pytest.raises(ValidationFailedError) as exc:
        product_from_json(dup)
    issues = issue_list(exc.value)
    assert any(code == "duplicate_key" for _, code in issues)
    # 固定安全 message：不回显被复制的键名或值。
    rendered = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
    assert "p-3" not in rendered
    assert "product_id" not in exc.value.message

    # 嵌套对象内重复键同样拒绝。
    d = product_to_dict(single_default())
    nested = json.dumps(d)
    dup_nested = nested.replace('"style_id": "s-2"',
                                '"style_id": "s-2", "style_id": "s-3"', 1)
    with pytest.raises(ValidationFailedError):
        product_from_json(dup_nested)


def test_duplicate_key_error_never_echoes_sensitive_input() -> None:
    # 重复键含 token/路径形态的超长/敏感输入：str/repr/to_public 一律不得回显。
    sensitive = "".join(
        ("workspace/secrets/.env-", "AKIAIO",
         "SFODNN7EXAMPL", "E-token-0123456789")
    )
    key_json = json.dumps(sensitive)
    doc = "{" + key_json + ":\"x\"," + key_json + ":\"y\"}"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_json(doc)
    err = exc.value
    assert err.code is ErrorCode.VALIDATION_FAILED
    rendered = "\n".join((str(err), repr(err), err.message,
                          json.dumps(err.to_public())))
    assert sensitive not in rendered
    assert "AKIA" not in rendered
    assert "workspace/secrets" not in rendered
    assert issue_list(err) == [("", "duplicate_key")]


def test_malformed_json_and_bad_root_input() -> None:
    with pytest.raises(ValidationFailedError):
        product_from_json('{"product_id": 1,')
    with pytest.raises(InvalidArgumentError):
        product_from_json(123)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        product_from_dict(["not", "a", "dict"])  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        product_from_json("[]")


def test_semantic_validation_surfaces_on_import() -> None:
    # 语义级不变量（如重复活动身份）在反序列化末端同样 fail-closed。
    d = product_to_dict(rich_product())
    dup = dict(d["styles"][0]["variants"][0])
    dup["variant_id"] = "v-dup"
    dup["variant_key"] = "v-dup"
    d["styles"][0]["variants"].append(dup)
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert any(code == "duplicate_active_identity" for _, code in issue_list(exc.value))


def test_legacy_duplicate_identity_on_import() -> None:
    # legacy 变体 key 原样进入反序列化与唯一性校验（含空格/括号 key）。
    d = product_to_dict(legacy_product())
    dup = dict(d["styles"][0]["variants"][0])
    dup["variant_id"] = "v-dup"
    d["styles"][0]["variants"].append(dup)  # 相同 identity (azul, None)
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert any(code == "duplicate_active_identity" for _, code in issue_list(exc.value))


# --------------------------------------------------------------------------
# canonical 结构不变量
# --------------------------------------------------------------------------


def test_canonical_mapping_outputs_are_sorted_and_dim_order_fixed() -> None:
    d = product_to_dict(rich_product())
    assert list(d["fields"]) == sorted(d["fields"])
    assert list(d["styles"][0]["fields"]) == sorted(d["styles"][0]["fields"])
    assert [k for k in d["styles"][0]["variants"][0]["dimensions"]] == ["color", "size"]
    assert list(d["supplementary_facts"][0]) == ["key", "name_es", "value_es",
                                                 "explanation_zh", "source",
                                                 "confidence"]
    assert list(d["styles"][0]["variants"][0]["sku"]["basis"]) == [
        "style_key", "color", "size"]
    assert list(d["fields"]["marca"]) == ["state", "value"]


def test_sku_is_passthrough_reference_not_parsed() -> None:
    d = product_to_dict(rich_product())
    sku_d = d["styles"][0]["variants"][0]["sku"]
    assert sku_d["internal_sku"] == "CAL-0001-AZO-UNI"
    assert "parsed" not in sku_d and "parts" not in sku_d


# --------------------------------------------------------------------------
# S2-01B1：结构化值嵌入 Product fields 的 canonical 往返与确定性
# --------------------------------------------------------------------------


def structured_value_product() -> Product:
    """字段声明覆盖全部结构化值类型（PRODUCT/STYLE/VARIANT 三级），
    并携带 UNSET/INHERIT/NOT_APPLICABLE 四态样例。"""
    return Product(
        product_id="p-4001",
        product_key="leggings-tecnicos",
        product_type_key="leggings",
        adapter_version="1.0.0",
        name="Leggings técnicos",
        fields={
            "gramaje": fv(FieldState.VALUE,
                           MeasurementValue(DecimalValue(Decimal("180")),
                                            "g")),
            "material_principal": fv(FieldState.VALUE,
                                      EnumValue("algodon",
                                                FormalText("Algodón"))),
            "temporadas": fv(
                FieldState.VALUE,
                MultiEnumValue([
                    EnumValue("verano", FormalText("Verano")),
                    EnumValue("invierno", FormalText("Invierno")),
                    EnumValue("primavera", FormalText("Primavera")),
                ])),
            "contenido_neto": fv(FieldState.VALUE,
                                  DecimalValue(Decimal("12.50"))),
            "talla_faja": fv(
                FieldState.VALUE,
                RangeValue(DecimalValue(Decimal("60")),
                           DecimalValue(Decimal("90")), unit_code="cm")),
            "tiempo_lavado": fv(FieldState.VALUE,
                                 DurationValue(DecimalValue(Decimal("30")),
                                               "min")),
            "codigo_barras": fv(FieldState.VALUE,
                                 IdentifierValue("0012345678905",
                                                 scheme="ean13")),
            "largo_ignorado": fv(FieldState.UNSET),
            "genero": fv(FieldState.NOT_APPLICABLE),
        },
        styles=(
            Style(
                style_id="s-4001",
                style_key=DEFAULT_KEY,
                name="Base",
                fields={"elastico_heredado": fv(FieldState.INHERIT)},
                variants=(
                    Variant(
                        variant_id="v-4001",
                        variant_key="v-negro-m",
                        dimensions=VariantDims(color="negro", size="m"),
                        fields={
                            "color_factura": fv(FieldState.VALUE,
                                                 EnumValue("negro",
                                                           FormalText("Negro"))),
                            "rango_contorno": fv(
                                FieldState.VALUE,
                                RangeValue(DecimalValue(Decimal("60")),
                                           DecimalValue(Decimal("90")),
                                           unit_code="cm")),
                        },
                    ),
                ),
            ),
        ),
    )


def test_structured_values_canonical_dict_shapes_in_product() -> None:
    d = product_to_dict(structured_value_product())
    fields = d["fields"]
    assert fields["gramaje"]["value"] == {
        "kind": "measurement",
        "amount": {"kind": "decimal", "text": "180"},
        "unit_code": "g",
    }
    assert fields["material_principal"]["value"] == {
        "kind": "enum", "code": "algodon",
        "label_es": {"locale": "es-CL", "value": "Algodón"}}
    # 多枚举按 code 确定性排序（输入为乱序）。
    items = fields["temporadas"]["value"]["items"]
    assert [item["code"] for item in items] == [
        "invierno", "primavera", "verano"]
    assert fields["contenido_neto"]["value"] == {
        "kind": "decimal", "text": "12.5"}
    assert fields["talla_faja"]["value"] == {
        "kind": "range",
        "minimum": {"kind": "decimal", "text": "60"},
        "maximum": {"kind": "decimal", "text": "90"},
        "unit_code": "cm",
    }
    assert fields["tiempo_lavado"]["value"] == {
        "kind": "duration",
        "amount": {"kind": "decimal", "text": "30"},
        "unit_code": "min",
    }
    assert fields["codigo_barras"]["value"] == {
        "kind": "identifier", "value": "0012345678905", "scheme": "ean13"}
    # 非 VALUE 状态仍不带业务值。
    assert fields["largo_ignorado"] == {"state": "unset", "value": None}
    assert fields["genero"] == {"state": "not_applicable", "value": None}
    assert d["styles"][0]["fields"]["elastico_heredado"] == {
        "state": "inherit", "value": None}


def test_structured_values_product_roundtrip_and_byte_stability() -> None:
    p = structured_value_product()
    d = product_to_dict(p)
    restored = product_from_dict(d)
    assert restored == p
    s = product_to_json(p)
    assert product_to_json(product_from_json(s)) == s
    assert product_to_json(product_from_dict(d)) == s
    # 两次序列化逐字相同。
    assert product_to_json(product_from_json(s)) == \
        product_to_json(product_from_json(product_to_json(p)))


def test_structured_value_product_canonical_is_order_independent() -> None:
    p = structured_value_product()
    # 输入映射/枚举顺序/等值 decimal 表示变化不改变规范输出。
    p2 = Product(
        product_id="p-4001",
        product_key="leggings-tecnicos",
        product_type_key="leggings",
        adapter_version="1.0.0",
        name="Leggings técnicos",
        fields={k: p.fields[k] for k in reversed(list(p.fields))},
        supplementary_facts=p.supplementary_facts,
        styles=p.styles,
    )
    assert p2 == p
    assert product_to_json(p2) == product_to_json(p)
    # 等值 decimal 文本形态输入（180.00 / 1.8E+2）产出同一 canonical。
    same = Product(
        product_id="p-4001",
        product_key="leggings-tecnicos",
        product_type_key="leggings",
        adapter_version="1.0.0",
        name="Leggings técnicos",
        fields={
            "gramaje": fv(FieldState.VALUE,
                           MeasurementValue(
                               DecimalValue(Decimal("1.8E+2")), "g")),
            **{k: v for k, v in p.fields.items() if k != "gramaje"},
        },
        supplementary_facts=p.supplementary_facts,
        styles=p.styles,
    )
    assert same == p
    assert product_to_json(same) == product_to_json(p)


def test_structured_value_deep_json_duplicate_keys_rejected() -> None:
    p = structured_value_product()
    s = product_to_json(p)
    dup = s.replace('"code":"verano"', '"code":"verano","code":"x"', 1)
    with pytest.raises(ValidationFailedError) as exc:
        product_from_json(dup)
    assert any(i.code == "duplicate_key" for i in exc.value.issues)
    rendered = "\n".join((str(exc.value), repr(exc.value),
                           json.dumps(exc.value.to_public())))
    assert "verano" not in rendered


def test_product_structured_strict_parse_rejects_unknown_kind() -> None:
    d = product_to_dict(structured_value_product())
    d["fields"]["gramaje"]["value"] = {"kind": "bogus", "x": 1}
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    issues = exc.value.issues
    assert any(i.code == "unknown_kind" and i.field == "fields.gramaje.value"
               for i in issues)
    rendered = "\n".join((str(exc.value), repr(exc.value),
                           json.dumps(exc.value.to_public())))
    assert "bogus" not in rendered
    assert "AKIA" not in rendered


def test_product_structured_strict_parse_rejects_bad_content() -> None:
    d = product_to_dict(structured_value_product())
    # 非 canonical 十进制文本（含路径/token 形态内容不回显）。
    d["fields"]["contenido_neto"]["value"] = {
        "kind": "decimal", "text": "workspace/secrets-token-1.50"}
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    issues = exc.value.issues
    assert all(i.code in {"invalid_value", "invalid_type"} for i in issues)
    rendered = "\n".join((str(exc.value), repr(exc.value),
                           json.dumps(exc.value.to_public())))
    assert "workspace/secrets" not in rendered
    assert "1.50" not in rendered

    # 重复枚举 code。
    d = product_to_dict(structured_value_product())
    d["fields"]["temporadas"]["value"]["items"].append(
        {"kind": "enum", "code": "verano",
         "label_es": {"locale": "es-CL", "value": "Verano largo"}})
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert any(i.code == "duplicate_enum_code" for i in exc.value.issues)

    # float 数字嵌入结构化 decimal 节点。
    d = product_to_dict(structured_value_product())
    d["fields"]["gramaje"]["value"]["amount"] = 180.5
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    assert any(i.code == "invalid_type" for i in exc.value.issues)


def test_product_float_field_value_is_rejected() -> None:
    # 正式 Revision 禁止 binary float：裸 float VALUE fail-closed。
    d = product_to_dict(single_default())
    d["fields"] = {"tara": {"state": "value", "value": 2.5}}
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    issues = exc.value.issues
    assert any(i.code == "invalid_value" for i in issues)
    rendered = "\n".join((str(exc.value), repr(exc.value),
                           json.dumps(exc.value.to_public())))
    assert "2.5" not in rendered


def test_product_identifier_value_preserves_leading_zero_roundtrip() -> None:
    p = structured_value_product()
    d = product_to_dict(p)
    assert d["fields"]["codigo_barras"]["value"]["value"] == \
        "0012345678905"
    restored = product_from_dict(d)
    identifier = restored.fields["codigo_barras"].value
    assert isinstance(identifier, IdentifierValue)
    assert identifier.value == "0012345678905"
    assert identifier.scheme == "ean13"


def test_invalid_field_keys_never_leak_on_any_scope() -> None:
    """Product/Style/Variant 三层任意 field mapping key 不得进入公开错误路径。

    非法 key（非 lowercase snake_case）必须在拼入路径或解析 value 前被拒绝，
    错误路径固定为对应层级的 ``*.fields.*``，str/repr/to_public 均不含恶意
    key/路径/token。
    """
    malicious = "".join(
        ("workspace/secrets/", "AKIAIO",
         "SFODNN7EXAMPL", "E-token")
    )
    # value 选择“若被解析必然失败”的形态，用于证明 key 校验先于 value 解析。
    bad_value = {"state": "value", "value": 2.5}

    def rendered(err: Exception) -> str:
        return "\n".join((str(err), repr(err),
                          json.dumps(err.to_public())))

    # Product 作用域。
    doc = product_to_dict(single_default())
    doc["fields"][malicious] = bad_value
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(doc)
    issues = exc.value.issues
    assert any(i.code == "invalid_field_key" and i.field == "fields.*"
               for i in issues)
    text = rendered(exc.value)
    assert malicious not in text and "AKIA" not in text
    assert "workspace/secrets" not in text

    # Style 作用域。
    doc = product_to_dict(single_default())
    doc["styles"][0]["fields"][malicious] = bad_value
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(doc)
    issues = exc.value.issues
    assert any(i.code == "invalid_field_key"
               and i.field == "styles[0].fields.*" for i in issues)
    text = rendered(exc.value)
    assert malicious not in text and "AKIA" not in text
    assert "workspace/secrets" not in text

    # Variant 作用域。
    doc = product_to_dict(single_default())
    doc["styles"][0]["variants"][0]["fields"][malicious] = bad_value
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(doc)
    issues = exc.value.issues
    assert any(i.code == "invalid_field_key"
               and i.field == "styles[0].variants[0].fields.*"
               for i in issues)
    text = rendered(exc.value)
    assert malicious not in text and "AKIA" not in text
    assert "workspace/secrets" not in text


def test_invalid_field_key_shapes_are_rejected_safely() -> None:
    # 各类非法 key 形态：大写、内部/首尾空白、控制、超长、非 snake、非字符串。
    # canonical 反序列化不做 trim/归一：raw_key 必须本身完整匹配。
    for bad_key in ("Marca", "marca name", " marca", "marca ",
                    " marca ", "  marca  ", "marca\x00name",
                    "m" * 65, "1marca", "a/b", "a.b"):
        doc = product_to_dict(single_default())
        doc["fields"][bad_key] = {"state": "value", "value": 1}
        with pytest.raises(ValidationFailedError) as exc:
            product_from_dict(doc)
        assert any(i.code == "invalid_field_key" and i.field == "fields.*"
                   for i in exc.value.issues)
        text = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
        assert bad_key not in text

    # 非字符串 key（Python 层直接构造 dict）。
    doc = product_to_dict(single_default())
    doc["fields"][12345] = {"state": "value", "value": 1}
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(doc)  # type: ignore[dict-item]
    assert any(i.code == "invalid_field_key" and i.field == "fields.*"
               for i in exc.value.issues)
    assert "12345" not in str(exc.value)


def test_non_canonical_whitespace_field_keys_rejected_on_every_scope() -> None:
    # Product/Style/Variant 三层：首尾空白（strip 后看似合法）的 key 同样
    # 是非 canonical 输入，必须拒绝，不得在反序列化中归一。
    for scope_fields_path, fields_parent in (
        ("fields.*", lambda d: d),
        ("styles[0].fields.*", lambda d: d["styles"][0]),
        ("styles[0].variants[0].fields.*",
         lambda d: d["styles"][0]["variants"][0]),
    ):
        for bad_key in (" marca", "marca ", " marca ", "\t marca"):
            doc = product_to_dict(single_default())
            fields_parent(doc)["fields"][bad_key] = {
                "state": "value", "value": 1}
            with pytest.raises(ValidationFailedError) as exc:
                product_from_dict(doc)
            issues = exc.value.issues
            assert any(i.code == "invalid_field_key"
                       and i.field == scope_fields_path for i in issues)
            text = "\n".join((str(exc.value), repr(exc.value),
                              json.dumps(exc.value.to_public())))
            assert bad_key not in text


def test_whitespace_duplicate_field_key_never_silently_overwritten() -> None:
    # "marca" 与 " marca " 并存（dict/JSON 均非重复键）必须 fail-closed：
    # 不得静默覆盖而只保留后值（strict canonical + 禁止无提示数据损失）。
    for layer in ("product", "style", "variant"):
        doc = product_to_dict(single_default())
        if layer == "product":
            fields_doc = doc["fields"]
            fields_path = "fields"
        elif layer == "style":
            fields_doc = doc["styles"][0]["fields"]
            fields_path = "styles[0].fields"
        else:
            fields_doc = doc["styles"][0]["variants"][0]["fields"]
            fields_path = "styles[0].variants[0].fields"
        fields_doc["marca"] = {"state": "value", "value": 1}
        fields_doc[" marca "] = {"state": "value", "value": 2}
        with pytest.raises(ValidationFailedError) as exc:
            product_from_dict(doc)
        issues = exc.value.issues
        assert any(i.code == "invalid_field_key"
                   and i.field == f"{fields_path}.*" for i in issues)
        text = "\n".join((str(exc.value), repr(exc.value),
                          json.dumps(exc.value.to_public())))
        assert " marca " not in text

        # JSON 文本层同样拒绝（object_pairs_hook 只查完全重复键，二者非重复）。
        json_doc = json.dumps(doc, ensure_ascii=False)
        with pytest.raises(ValidationFailedError) as exc:
            product_from_json(json_doc)
        assert any(i.code == "invalid_field_key"
                   for i in exc.value.issues)


# --------------------------------------------------------------------------
# 第二轮验收：多 Style 无 color/size 商品 / 长多段 es-CL 文本 / 未知 key 不泄露
# --------------------------------------------------------------------------


def multi_style_no_dims_product() -> Product:
    """多 Style（DEFAULT 基础款 + Dinosaurio 款式），均无 color/size，
    各有基础 SKU 引用。"""
    return Product(
        product_id="p-3001",
        product_key="alfombra-dinosaurio",
        product_type_key="alfombras",
        adapter_version="2",
        name="Alfombra dinosaurio",
        styles=(
            Style(style_id="s-3001", style_key=DEFAULT_KEY, name="Base",
                  variants=(
                Variant(variant_id="v-3001", variant_key=DEFAULT_KEY,
                        sku=SkuRef(internal_sku="ALF-0001-STD",
                                   basis=SkuBasis(style_key=DEFAULT_KEY,
                                                  color=None, size=None))),
            ),),
            Style(style_id="s-3002", style_key="din", name="Dinosaurio",
                  variants=(
                Variant(variant_id="v-3002", variant_key="v-din-base",
                        sku=SkuRef(internal_sku="ALF-0001-DIN-STD",
                                   basis=SkuBasis(style_key="din",
                                                  color=None, size=None))),
            ),),
        ),
    )


def test_multi_style_without_color_size_roundtrip() -> None:
    p = multi_style_no_dims_product()
    assert len(p.styles) == 2
    assert p.styles[0].style_key == DEFAULT_KEY
    assert p.styles[0].variants[0].variant_key == DEFAULT_KEY
    assert p.styles[0].variants[0].dimensions.is_empty
    assert p.styles[1].style_key == "din"
    assert p.styles[1].variants[0].dimensions.is_empty
    assert p.styles[1].variants[0].sku is not None
    d = product_to_dict(p)
    assert d["styles"][1]["variants"][0]["dimensions"] == {"color": None,
                                                           "size": None}
    assert product_from_dict(d) == p
    assert product_from_json(product_to_json(p)) == p


def test_long_multiline_es_cl_text_survives_roundtrip() -> None:
    paragraph = "Tejido de algodón suave y transpirable, ideal para el día a día.\n\n" * 25
    assert len(paragraph) > 300
    p = Product(
        product_id="p-3002",
        product_key="descripcion-larga",
        product_type_key="leggings",
        adapter_version="1",
        name="Leggings deportivos",
        fields={"descripcion": fv(FieldState.VALUE, FormalText(paragraph))},
        styles=(Style(style_id="s-3002", style_key=DEFAULT_KEY, name="Base",
                      variants=(
            Variant(variant_id="v-3002", variant_key=DEFAULT_KEY),
        ),),),
    )
    assert len(p.fields["descripcion"].value.value) > 300  # type: ignore[union-attr]
    assert "\n" in p.fields["descripcion"].value.value  # type: ignore[union-attr]
    restored = product_from_json(product_to_json(p))
    assert restored == p
    assert restored.fields["descripcion"].value == p.fields["descripcion"].value


def test_unknown_key_error_never_echoes_input() -> None:
    sensitive = "".join(
        ("workspace/secrets/.env-", "AKIAIO",
         "SFODNN7EXAMPL", "E-token-0123456789")
    )
    d = product_to_dict(rich_product())
    d[sensitive] = "x"
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d)
    err = exc.value
    assert any(code == "unknown_field" for _, code in issue_list(err))
    rendered = "\n".join((str(err), repr(err), err.message,
                          json.dumps(err.to_public())))
    assert sensitive not in rendered
    assert "AKIA" not in rendered
    assert "workspace/secrets" not in rendered

    # 嵌套节点同样不泄露任意未知 key。
    nested_sensitive = "config/credentials-token-value"
    d2 = product_to_dict(rich_product())
    d2["styles"][0][nested_sensitive] = 1
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(d2)
    err2 = exc.value
    rendered2 = "\n".join((str(err2), repr(err2), err2.message,
                           json.dumps(err2.to_public())))
    assert nested_sensitive not in rendered2
    assert "credentials" not in rendered2
    assert any(code == "unknown_field" for _, code in issue_list(err2))


def test_size_measurements_are_optional_and_roundtrip_canonically() -> None:
    base = rich_product()
    assert "size_measurements" not in product_to_dict(base)
    records = (SizeMeasurementRecord(
        "size-s", ("CAL-0001-AZO-UNI",), "S", "garment",
        (SizeMeasurementValue("bust", "Pecho", "cm", "70.0", "70.00"),),
    ),)
    encoded = product_to_json(replace(base, size_measurements=records))
    assert '"minimum":"70"' in encoded
    assert '"maximum":"70"' in encoded
    restored = product_from_json(encoded)
    assert restored.size_measurements == records
    assert product_to_json(restored) == encoded

    malformed = product_to_dict(restored)
    malformed["size_measurements"][0]["values"][0]["maximum"] = "NaN"
    with pytest.raises(ValidationFailedError):
        product_from_dict(malformed)
