"""SKU preflight tests: identity collisions are rejected before Product Apply."""

from __future__ import annotations

from commerce_ops.application.product.sku import (
    SkuGenerationBasis,
    SkuVariantRequest,
)
from commerce_ops.application.intake.sku_preflight import (
    SKU_PREFLIGHT_DUPLICATE_CODE,
    preflight_sku_allocation,
)


def variant(variant_id: str, basis: SkuGenerationBasis) -> SkuVariantRequest:
    return SkuVariantRequest(
        variant_id=variant_id,
        variant_key=variant_id,
        basis=basis,
    )


def test_same_basis_is_reported_with_stable_variant_ids() -> None:
    basis = SkuGenerationBasis(style_key="default")

    result = preflight_sku_allocation(
        category_code="GNR",
        variants=(variant("v-red", basis), variant("v-blue", basis)),
    )

    assert result.code == SKU_PREFLIGHT_DUPLICATE_CODE
    assert len(result.collisions) == 1
    assert result.collisions[0].variant_ids == ("v-red", "v-blue")
    assert result.collisions[0].internal_sku == "GNR-0001-STD"


def test_different_facts_with_same_short_code_are_reported() -> None:
    red = SkuGenerationBasis(
        style_key="default", color="Rojo", color_code="ROJ",
    )
    red_variant = SkuGenerationBasis(
        style_key="default", color="Rojo claro", color_code="ROJ",
    )

    result = preflight_sku_allocation(
        category_code="GNR",
        variants=(variant("v-red", red), variant("v-light", red_variant)),
    )

    assert result.collisions[0].variant_ids == ("v-red", "v-light")


def test_single_empty_variant_is_legal() -> None:
    result = preflight_sku_allocation(
        category_code="GNR",
        variants=(variant("v-only", SkuGenerationBasis(style_key="default")),),
    )

    assert result.collisions == ()


def test_different_colors_are_legal() -> None:
    result = preflight_sku_allocation(
        category_code="GNR",
        variants=(
            variant("v-red", SkuGenerationBasis(
                style_key="default", color="Rojo", color_code="ROJ",
            )),
            variant("v-blue", SkuGenerationBasis(
                style_key="default", color="Azul", color_code="AZU",
            )),
        ),
    )

    assert result.collisions == ()


def test_different_styles_are_legal() -> None:
    result = preflight_sku_allocation(
        category_code="GNR",
        variants=(
            variant("v-a", SkuGenerationBasis(
                style_key="style-a", style_code="A",
            )),
            variant("v-b", SkuGenerationBasis(
                style_key="style-b", style_code="B",
            )),
        ),
    )

    assert result.collisions == ()
