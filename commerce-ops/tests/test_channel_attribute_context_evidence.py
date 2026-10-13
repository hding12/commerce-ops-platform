from __future__ import annotations

from commerce_ops.application.channel.adapter import CategoryAttribute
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


def test_context_evidence_targets_are_qualitative_scoped_and_policy_versioned():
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
    assert set(by_field["product_name"].eligible_targets) == {
        ("DESIGN", "product", None), ("GENDER", "product", None),
        ("GARMENT_TYPE", "product", None), ("PURPOSE", "product", None),
    }
    assert set(by_field["funcion"].eligible_targets) == {("PURPOSE", "product", None)}
    assert set(by_field["diseño"].eligible_targets) == {("DESIGN", "product", None)}
    assert not {"categoria", "material"}.intersection(by_field)
    assert all(ref.source_variant_key is None for ref in refs)
    assert all(scope == "product" and key is None
               for ref in refs for _, scope, key in ref.eligible_targets)
    assert CONTEXT_EVIDENCE_POLICY_REVISION == "attribute-context-eligibility-v2"


def test_context_evidence_never_targets_material_visual_measurements_or_unsafe_title():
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
    assert refs == ()


def test_unknown_required_field_without_context_policy_has_no_inference_ref():
    refs = _build({"product": {"product_name": "Mujer polera", "facts": []}}, (
        CategoryAttribute("UNKNOWN_REQUIRED", required=True, domain=("A", "B")),
    ))
    assert refs == ()


def test_pack_fields_require_explicit_allowlisted_schema_and_formal_sources():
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
    expected = {"PIECES_INCLUDED", "IS_A_NEWBORN_SET"}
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
    assert all("MODEL" not in {aid for aid, _, _ in ref.eligible_targets} for ref in refs)
    assert all("BAD_BOOLEAN" not in {aid for aid, _, _ in ref.eligible_targets} for ref in refs)
    assert all("PIECES_INCLUDED_BAD" not in {aid for aid, _, _ in ref.eligible_targets}
               for ref in refs)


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
