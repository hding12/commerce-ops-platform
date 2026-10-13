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
        issued_at=100, secret=b"synthetic-test-key", product_attributes=attributes or _attrs(),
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
    assert CONTEXT_EVIDENCE_POLICY_REVISION == "attribute-context-eligibility-v1"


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
