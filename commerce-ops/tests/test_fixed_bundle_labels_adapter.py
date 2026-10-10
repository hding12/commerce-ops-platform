from __future__ import annotations

from types import SimpleNamespace

import pytest
from core.v2 import ItemStatus, ProductStatus, VariantDims
from core.v2.fields import FormalText

from commerce_ops.adapters.product_core.fixed_bundle_labels import (
    ProductCoreFixedBundleLabelReader,
)
from commerce_ops.application.contracts import InvalidStateError


def _product(size_blue="m"):
    variants = (
        SimpleNamespace(
            variant_id="variant-blue", status=ItemStatus.ACTIVE,
            name=None, dimensions=VariantDims(color="azul", size=size_blue), sku=None,
        ),
        SimpleNamespace(
            variant_id="variant-red", status=ItemStatus.ACTIVE,
            name=None, dimensions=VariantDims(color="rojo", size="s"), sku=None,
        ),
    )
    style = SimpleNamespace(
        status=ItemStatus.ACTIVE, name=FormalText("Chaqueta"), variants=variants,
    )
    return SimpleNamespace(
        product_key="product-1", status=ProductStatus.ACTIVE, styles=(style,),
    )


class ProductReader:
    def __init__(self, product):
        self.product = product
        self.calls = []

    def get(self, product_key, revision_id):
        self.calls.append((product_key, revision_id))
        return self.product


class AllocationReader:
    def __init__(self, assignments):
        self.assignments = assignments
        self.calls = []

    def get_product_allocation(self, product_key):
        self.calls.append(product_key)
        return SimpleNamespace(product_key=product_key, assignments=self.assignments)


def _assignment(sku, variant_id):
    return SimpleNamespace(internal_sku=sku, variant_id=variant_id)


def test_fixed_bundle_labels_use_exact_revision_allocation_and_formal_dimensions():
    products = ProductReader(_product())
    allocations = AllocationReader((
        _assignment("real-sku-blue", "variant-blue"),
        _assignment("real-sku-red", "variant-red"),
    ))
    reader = ProductCoreFixedBundleLabelReader(
        products=products, sku_allocations=allocations,
    )

    result = reader.labels(
        "product-1", "revision-7", ("real-sku-red", "real-sku-blue"),
    )

    assert result == {
        "real-sku-red": "Chaqueta, color rojo, talla s",
        "real-sku-blue": "Chaqueta, color azul, talla m",
    }
    assert products.calls == [("product-1", "revision-7")]
    assert allocations.calls == ["product-1"]


@pytest.mark.parametrize(
    "assignments",
    [
        (_assignment("real-sku-blue", "missing-variant"),),
        (_assignment("real-sku-blue", "variant-blue"),),
    ],
)
def test_fixed_bundle_labels_fail_closed_on_incomplete_component_mapping(assignments):
    reader = ProductCoreFixedBundleLabelReader(
        products=ProductReader(_product()),
        sku_allocations=AllocationReader(assignments),
    )

    with pytest.raises(InvalidStateError) as error:
        reader.labels("product-1", "revision-7", ("real-sku-blue", "real-sku-red"))

    assert error.value.details["reason"] == "fixed_bundle_labels_unavailable"


def test_one_size_dimension_uses_the_existing_formal_display_label():
    reader = ProductCoreFixedBundleLabelReader(
        products=ProductReader(_product("one_size")),
        sku_allocations=AllocationReader((
            _assignment("real-sku-blue", "variant-blue"),
            _assignment("real-sku-red", "variant-red"),
        )),
    )

    result = reader.labels("product-1", "revision-7", ("real-sku-blue",))

    assert result == {"real-sku-blue": "Chaqueta, color azul, Talla única"}


def test_formal_multiline_labels_are_normalized_to_a_single_copy_line():
    product = _product()
    product.styles[0].name = FormalText("Chaqueta\nligera")
    reader = ProductCoreFixedBundleLabelReader(
        products=ProductReader(product),
        sku_allocations=AllocationReader((
            _assignment("real-sku-blue", "variant-blue"),
            _assignment("real-sku-red", "variant-red"),
        )),
    )

    result = reader.labels("product-1", "revision-7", ("real-sku-blue",))

    assert result == {"real-sku-blue": "Chaqueta ligera, color azul, talla m"}
