"""确定性 source_description 证据预览过滤。"""

from commerce_ops.application.channel.attribute_evidence import (
    build_evidence_preview,
)


def test_preview_extracts_only_short_attribute_claims_with_opaque_ids() -> None:
    preview = build_evidence_preview(
        source_description="Mujer; material: algodón; color rojo; 3 unidades por paquete",
        product_key="p-1", source_revision_id="rev-4", category_id="cat-1",
    )

    assert [claim.attribute_id for claim in preview.claims] == [
        "GENDER", "MATERIAL", "COLOR", "UNITS_PER_PACK",
    ]
    assert preview.claims[-1].value == "3"
    assert all(claim.scope == "product" for claim in preview.claims)
    assert all(claim.evidence_id.startswith("ev_") for claim in preview.claims)
    assert preview.excluded_count == 0
    assert "material: algodón" not in repr(preview.claims[-1])


def test_preview_fails_closed_on_sensitive_or_mixed_claims() -> None:
    preview = build_evidence_preview(
        source_description=(
            "precio 20; contacto ventas@example.test; algodón y poliéster; "
            "link https://example.test; stock 10"
        ),
        product_key="p-1", source_revision_id="rev-4", category_id="cat-1",
    )

    assert preview.claims == ()
    assert preview.excluded_count >= 5


def test_preview_hash_binds_scope_and_complete_claim_set() -> None:
    args = dict(source_description="Mujer", product_key="p-1",
                source_revision_id="rev-4", category_id="cat-1")
    first = build_evidence_preview(**args)
    changed_revision = build_evidence_preview(**{**args, "source_revision_id": "rev-5"})
    changed_product = build_evidence_preview(**{**args, "product_key": "p-2"})

    assert first.preview_id != changed_revision.preview_id
    assert first.preview_id != changed_product.preview_id


def test_chinese_short_phrases_are_extracted_but_negated_or_mixed_claims_are_rejected() -> None:
    allowed = build_evidence_preview(
        source_description="女士内裤，材质：棉，每包3件",
        product_key="p-1", source_revision_id="rev-4", category_id="cat-1",
    )
    rejected = build_evidence_preview(
        source_description="不含棉；材质：棉/聚酯；女士或男士",
        product_key="p-1", source_revision_id="rev-4", category_id="cat-1",
    )

    assert [(claim.attribute_id, claim.value) for claim in allowed.claims] == [
        ("GENDER", "Mujer"), ("MATERIAL", "Algodón"), ("UNITS_PER_PACK", "3"),
    ]
    assert rejected.claims == ()
    assert rejected.excluded_count == 3


def test_existing_current_values_keep_unknown_lineage_and_variant_scope() -> None:
    preview = build_evidence_preview(
        source_description=None, product_key="p-1", source_revision_id="rev-4",
        category_id="cat-1", context={
            "product": {"facts": [{"field": "material", "value": "Cotton"}]},
            "variants": [{"variant_key": "v-1", "dimensions": {"color": "rojo", "size": "S"}}],
        },
    )

    assert [(claim.attribute_id, claim.scope, claim.variant_key, claim.value, claim.confirmed)
            for claim in preview.claims] == [
        ("MATERIAL", "product", None, "Algodón", False),
        ("COLOR", "variant", "v-1", "Rojo", False),
        ("SIZE", "variant", "v-1", "S", False),
    ]
