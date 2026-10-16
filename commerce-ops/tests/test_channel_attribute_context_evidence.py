from __future__ import annotations

import pytest

from commerce_ops.application.channel.adapter import CategoryAttribute, CategoryAttributeValueLabel
from commerce_ops.application.channel.attribute_context_evidence import (
    CONTEXT_EVIDENCE_POLICY_REVISION,
    build_attribute_context_evidence,
)


def _attrs():
    return (
        CategoryAttribute("GENDER", required=True, domain=("Mujer", "Hombre")),
        CategoryAttribute("GARMENT_TYPE", domain=("Polera", "Pantalón")),
        CategoryAttribute("FIT", domain=("Regular", "Slim")),
        CategoryAttribute("PURPOSE", domain=("Deportivo", "Casual")),
        CategoryAttribute("DESIGN", domain=("Rayas", "Liso")),
        CategoryAttribute("MAIN_MATERIAL", domain=("Algodón", "Poliéster")),
        CategoryAttribute("MATERIAL_VISUAL", domain=("Algodón", "Poliéster")),
        CategoryAttribute("BARCODE", domain=("x",)),
        CategoryAttribute("CERTIFICATION", domain=("x",)),
        CategoryAttribute("FREEFORM", value_type="string"),
    )


def _build(context, attributes=None):
    return build_attribute_context_evidence(
        context, product_key="product-1", revision="rev-2", category_id="MLC1051",
        issued_at=100, secret=b"synthetic-test-key",
        product_attributes=_attrs() if attributes is None else attributes,
    )


def test_context_evidence_targets_every_writable_field_and_is_policy_versioned():
    refs = _build({
        "product": {
            "product_name": "Mujer polera deportiva",
            "facts": [
                {"field": "funcion", "value": "Entrenamiento"},
                {"field": "diseño", "value": "Rayas"},
                {"field": "categoria", "value": "Prenda"},
                {"field": "material", "value": "Algodón"},
            ],
        },
        "variants": [{"variant_key": "v-a", "dimensions": {"color": "Rojo"}}],
    })
    by_field = {ref.source_field: ref for ref in refs}
    assert by_field["product_name"].source_scope == "product"
    all_targets = {(item.attribute_id, "product", None) for item in _attrs()}
    assert set(by_field["product_name"].eligible_targets) == all_targets
    assert set(by_field["funcion"].eligible_targets) == all_targets
    assert set(by_field["diseño"].eligible_targets) == all_targets
    assert set(by_field["categoria"].eligible_targets) == all_targets
    assert set(by_field["material"].eligible_targets) == all_targets
    assert all(ref.source_variant_key is None for ref in refs)
    assert all(scope == "product" and key is None
               for ref in refs for _, scope, key in ref.eligible_targets)
    assert CONTEXT_EVIDENCE_POLICY_REVISION == "attribute-context-eligibility-v4"


def test_shared_product_facts_and_measurements_target_each_exact_variant_candidate():
    product_attributes = ()
    variant_attributes = (
        CategoryAttribute("LENGTH", allow_variations=True, value_type="number_unit",
                          allowed_units=("cm",)),
        CategoryAttribute("WIDTH", allow_variations=True, value_type="number_unit",
                          allowed_units=("cm",)),
        CategoryAttribute("MATERIAL", allow_variations=True, value_type="string",
                          allow_custom_value=True),
        CategoryAttribute("FINISH_TYPE", allow_variations=True, value_type="string",
                          allow_custom_value=True),
    )
    context = {"product": {"product_name": "Funda", "facts": [
        {"field": "material", "value": "Microfibra"},
        {"field": "medidas", "value": "35 x 55 cm"},
    ]}, "variants": [
        {"variant_key": "v-a", "style_name": "Flores", "dimensions": {"color": "Rojo"}},
        {"variant_key": "v-b", "style_name": "Rayas", "dimensions": {"color": "Azul"}},
    ]}
    refs = build_attribute_context_evidence(
        context, product_key="product-1", revision="rev-2", category_id="MLC1051",
        issued_at=100, secret=b"synthetic-test-key", product_attributes=product_attributes,
        variant_attributes=variant_attributes,
    )
    measurement = next(ref for ref in refs if ref.source_type == "product_measurement")
    assert set(measurement.eligible_targets) == {
        ("LENGTH", "variant", "v-a"), ("WIDTH", "variant", "v-a"),
        ("LENGTH", "variant", "v-b"), ("WIDTH", "variant", "v-b"),
    }
    material = next(ref for ref in refs if ref.source_field == "material")
    assert set(material.eligible_targets) == {
        ("LENGTH", "variant", "v-a"), ("WIDTH", "variant", "v-a"),
        ("MATERIAL", "variant", "v-a"), ("FINISH_TYPE", "variant", "v-a"),
        ("LENGTH", "variant", "v-b"), ("WIDTH", "variant", "v-b"),
        ("MATERIAL", "variant", "v-b"), ("FINISH_TYPE", "variant", "v-b"),
    }
    style_a = next(ref for ref in refs if ref.source_type == "variant_style_name"
                   and ref.source_variant_key == "v-a")
    assert set(style_a.eligible_targets) == {
        (aid, "variant", "v-a") for aid in ("LENGTH", "WIDTH", "MATERIAL", "FINISH_TYPE")
    }
    assert all(key != "v-b" for _, _, key in style_a.eligible_targets)


def test_unsafe_title_is_filtered_but_other_official_candidates_remain_targetable():
    attrs = (
        CategoryAttribute("GENDER", domain=("Mujer", "Hombre")),
        CategoryAttribute("MATERIAL_VISUAL", domain=("Algodón",)),
        CategoryAttribute("HEIGHT", value_type="number"),
        CategoryAttribute("BARCODE", domain=("x",)),
        CategoryAttribute("CERTIFICATION", domain=("x",)),
    )
    refs = _build({
        "product": {"product_name": "Mujer polera precio $999",
                    "facts": [{"field": "diseño", "value": "Rayas"}]},
    }, attrs)
    assert len(refs) == 1 and refs[0].source_type == "product_fact"
    assert {aid for aid, _, _ in refs[0].eligible_targets} == {
        "GENDER", "MATERIAL_VISUAL", "HEIGHT", "BARCODE", "CERTIFICATION",
    }


def test_unknown_required_field_can_receive_scoped_context_evidence():
    refs = _build({"product": {"product_name": "Mujer polera", "facts": []}}, (
        CategoryAttribute("UNKNOWN_REQUIRED", required=True, domain=("A", "B")),
    ))
    assert len(refs) == 1
    assert refs[0].eligible_targets == (("UNKNOWN_REQUIRED", "product", None),)


def test_formal_context_is_available_to_all_schema_fields_but_not_source_description():
    attrs = (
        CategoryAttribute("PIECES_INCLUDED", value_type="string", allow_custom_value=True),
        CategoryAttribute("IS_A_NEWBORN_SET", value_type="boolean", domain=("Sí", "No")),
        CategoryAttribute("MODEL", value_type="string", allow_custom_value=True),
        CategoryAttribute("BAD_BOOLEAN", value_type="boolean"),
        CategoryAttribute("PIECES_INCLUDED_BAD", value_type="string"),
    )
    refs = _build({"product": {
        "product_name": "Pack ropa bebé para niña",
        "facts": [
            {"field": "categoria", "value": "ropa bebé"},
            {"field": "estructura", "value": "polera, pantalón, short"},
            {"field": "source_description", "value": "must not be used"},
        ],
    }}, attrs)
    by_field = {ref.source_field: ref for ref in refs}
    expected = {"PIECES_INCLUDED", "IS_A_NEWBORN_SET", "MODEL", "BAD_BOOLEAN",
                "PIECES_INCLUDED_BAD"}
    assert set(by_field["product_name"].eligible_targets) == {
        (attribute_id, "product", None) for attribute_id in expected
    }
    assert set(by_field["categoria"].eligible_targets) == {
        (attribute_id, "product", None) for attribute_id in expected
    }
    assert set(by_field["estructura"].eligible_targets) == {
        (attribute_id, "product", None) for attribute_id in expected
    }
    assert "source_description" not in by_field
    assert all({aid for aid, _, _ in ref.eligible_targets} == expected for ref in refs)


def test_one_size_placeholder_context_is_exact_variant_scoped_and_domain_checked():
    attrs = (CategoryAttribute("UNRELATED", domain=("A",)),)
    variants = (CategoryAttribute("SIZE", value_type="string", allow_variations=True,
                                  allow_custom_value=True),)
    context = {"product": {"product_name": "Pack"}, "variants": [
        {"variant_key": "v-a", "dimensions": {"size": "one_size"}},
        {"variant_key": "v-b", "dimensions": {"size": "Talla única"}},
        {"variant_key": "v-c", "dimensions": {"size": "M"}},
    ]}
    refs = build_attribute_context_evidence(
        context, product_key="product-1", revision="rev-2", category_id="MLC1051",
        issued_at=100, secret=b"synthetic-test-key", product_attributes=attrs,
        variant_attributes=variants,
    )
    size_refs = [ref for ref in refs if ref.source_type == "variant_size_placeholder"]
    assert {(ref.source_variant_key, ref.value, ref.eligible_targets) for ref in size_refs} == {
        ("v-a", "Única", (("SIZE", "variant", "v-a"),)),
        ("v-b", "Única", (("SIZE", "variant", "v-b"),)),
    }
    enum_refs = build_attribute_context_evidence(
        context, product_key="product-1", revision="rev-2", category_id="MLC1051",
        issued_at=100, secret=b"synthetic-test-key", product_attributes=attrs,
        variant_attributes=(CategoryAttribute("SIZE", value_type="enum", allow_variations=True,
                                              domain=("S", "M")),),
    )
    assert not any(ref.source_type == "variant_size_placeholder" for ref in enum_refs)


def test_paris_uuid_size_axes_receive_exact_variant_scoped_placeholder_targets():
    talla_id = "7bb60a8d-3c51-4bf8-9e57-1f99ab257a00"
    size_id = "9a722856-c0bd-4958-b4b8-b6a28ebce37e"
    paris_size_axes = (
        CategoryAttribute(talla_id, name="Talla", value_type="list", allow_variations=True,
                          domain=("S", "M", "Única")),
        CategoryAttribute(size_id, name="Size", value_type="enum", allow_variations=True,
                          domain=("XS", "M", "Única")),
        CategoryAttribute("60e6bb32-43d4-4e02-bbaa-0d5b47a5e108", name="Talla Maleta",
                          value_type="list", allow_variations=False,
                          domain=("S", "M", "Única")),
    )
    context = {"product": {"product_name": "Camiseta"}, "variants": [
        {"variant_key": "v-one", "dimensions": {"size": "one_size"}},
        {"variant_key": "v-alias", "dimensions": {"size": "Talla única"}},
        {"variant_key": "v-medium", "dimensions": {"size": "M"}},
    ]}

    refs = build_attribute_context_evidence(
        context, product_key="p-1", revision="rev-2", category_id="family-1",
        issued_at=100, secret=b"synthetic-test-key", product_attributes=(),
        variant_attributes=paris_size_axes,
    )
    size_refs = [ref for ref in refs if ref.source_type == "variant_size_placeholder"]

    assert {(ref.source_variant_key, ref.value, ref.eligible_targets) for ref in size_refs} == {
        ("v-one", "Única", ((talla_id, "variant", "v-one"),
                              (size_id, "variant", "v-one"))),
        ("v-alias", "Única", ((talla_id, "variant", "v-alias"),
                                (size_id, "variant", "v-alias"))),
    }


@pytest.mark.parametrize("official_label", ["Única", "Talla Única"])
def test_paris_uuid_size_placeholder_uses_unique_official_label_for_domain_id(official_label):
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output

    talla_id = "7bb60a8d-3c51-4bf8-9e57-1f99ab257a00"
    unica_id = "size-one-option-uuid"
    attribute = CategoryAttribute(
        talla_id, name="Talla", value_type="list", allow_variations=True,
        domain=(unica_id, "size-medium-uuid"),
        value_labels=(CategoryAttributeValueLabel(unica_id, official_label),
                      CategoryAttributeValueLabel("size-medium-uuid", "Mediana")),
    )
    context = {"product": {"product_name": "Camiseta"}, "variants": [
        {"variant_key": "v-one", "dimensions": {"size": "one_size"}},
    ]}

    refs = build_attribute_context_evidence(
        context, product_key="p-1", revision="rev-2", category_id="family-1",
        issued_at=100, secret=b"synthetic-test-key", product_attributes=(),
        variant_attributes=(attribute,),
    )
    size_refs = [ref for ref in refs if ref.source_type == "variant_size_placeholder"]
    assert len(size_refs) == 1
    evidence = size_refs[0]
    assert evidence.value == "Única"
    assert evidence.eligible_targets == ((talla_id, "variant", "v-one"),)

    parsed = parse_advisory_output(
        {"schema_version": "attribute-advisory.v1", "product_attributes": [],
         "variant_attributes": [{
             "attribute_id": talla_id, "variant_key": "v-one", "value": official_label,
             "evidence_ids": [evidence.evidence_id], "confidence": "medium",
             "state": "suggested", "blank_reason": "",
         }], "conflicts": []},
        product_attributes=(), variant_attributes=(attribute,), variant_keys=("v-one",),
        claims=(), context_evidence={evidence.evidence_id: evidence},
        lenient_value_validation=True, paris_text_attribute_types=True,
    )
    assert parsed[2] == {"v-one": {talla_id: unica_id}}
    assert parsed[3] == {}


def test_paris_uuid_size_placeholder_rejects_ambiguous_or_out_of_domain_labels():
    talla_id = "7bb60a8d-3c51-4bf8-9e57-1f99ab257a00"
    variants = ({"variant_key": "v-one", "dimensions": {"size": "one_size"}},)
    context = {"product": {"product_name": "Camiseta"}, "variants": variants}
    invalid_attributes = (
        CategoryAttribute(
            talla_id, name="Talla", value_type="list", allow_variations=True,
            domain=("size-one-option-uuid", "size-unique-option-uuid"),
            value_labels=(CategoryAttributeValueLabel("size-one-option-uuid", "Única"),
                          CategoryAttributeValueLabel("size-unique-option-uuid", "Unica")),
        ),
        CategoryAttribute(
            talla_id, name="Talla", value_type="list", allow_variations=True,
            domain=("size-medium-uuid",),
            value_labels=(CategoryAttributeValueLabel("size-one-option-uuid", "Única"),),
        ),
    )
    for attribute in invalid_attributes:
        refs = build_attribute_context_evidence(
            context, product_key="p-1", revision="rev-2", category_id="family-1",
            issued_at=100, secret=b"synthetic-test-key", product_attributes=(),
            variant_attributes=(attribute,),
        )
        assert not any(ref.source_type == "variant_size_placeholder" for ref in refs)


def test_size_placeholder_aliases_are_not_misclassified_as_direct_factual_claims():
    from commerce_ops.application.channel.attribute_evidence import build_evidence_preview

    aliases = ("one_size", "one size", "Única", "Talla única")
    preview = build_evidence_preview(
        source_description=None, product_key="product-1", source_revision_id="rev-2",
        category_id="MLC1051", review_size_placeholders=True, context={"product": {"facts": []}, "variants": [
            {"variant_key": f"v-{index}", "dimensions": {"size": value}}
            for index, value in enumerate(aliases)
        ]},
    )
    assert not [claim for claim in preview.claims if claim.attribute_id == "SIZE"]


def test_legacy_explicit_one_size_claim_remains_compatible():
    from commerce_ops.application.channel.attribute_evidence import build_evidence_preview
    preview = build_evidence_preview(source_description=None, product_key="p-1",
        source_revision_id="r-1", category_id="MLC1051",
        context={"product": {"facts": []}, "variants": [
            {"variant_key": "v-1", "dimensions": {"size": "one size"}}]})
    assert [(c.attribute_id, c.value) for c in preview.claims] == [("SIZE", "one size")]
