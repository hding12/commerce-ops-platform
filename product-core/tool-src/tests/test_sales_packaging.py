import pytest

from core.sales_packaging import (
    BundleComponent,
    FixedBundleComposition,
    SalesPackaging,
    required_base_units,
    validate_bundle_components,
    validate_internal_skus,
    validate_units_per_sale,
)


@pytest.mark.parametrize("value", [True, False, 1.0, 2.5, "2", 1, 2_147_483_648, 0, -1])
def test_units_per_sale_rejects_non_integer_or_out_of_range_values(value):
    with pytest.raises(ValueError):
        validate_units_per_sale(value)


@pytest.mark.parametrize("value", [2, 3, 2_147_483_647])
def test_units_per_sale_accepts_supported_exact_integers(value):
    assert validate_units_per_sale(value) == value


def test_members_are_non_empty_unique_and_stably_sorted():
    assert validate_internal_skus(["SKU-B", "SKU-A"]) == ("SKU-A", "SKU-B")
    with pytest.raises(ValueError):
        validate_internal_skus(["SKU-A", "SKU-A"])
    with pytest.raises(ValueError):
        validate_internal_skus([])


def test_packaging_value_object_keeps_stable_identity_and_version():
    value = SalesPackaging("pkg_1", "product-1", 3, ("SKU-1",), None, True, 1)
    assert value.to_public()["packaging_id"] == "pkg_1"
    assert value.to_public()["units_per_sale"] == 3


def test_fixed_bundle_accepts_cross_variant_components_and_sorts_by_sku():
    components = validate_bundle_components([
        {"internal_sku": "SKU-Z-XL", "quantity": 1},
        {"internal_sku": "SKU-A-S", "quantity": 2},
    ])
    assert components == (
        BundleComponent("SKU-A-S", 2),
        BundleComponent("SKU-Z-XL", 1),
    )
    bundle = FixedBundleComposition(components)
    assert bundle.units_per_sale == 3
    assert bundle.to_public() == [
        {"internal_sku": "SKU-A-S", "quantity": 2},
        {"internal_sku": "SKU-Z-XL", "quantity": 1},
    ]
    assert bundle.required_base_units(2) == {"SKU-A-S": 4, "SKU-Z-XL": 2}


def test_fixed_bundle_allows_one_sku_with_multiple_units():
    bundle = FixedBundleComposition((BundleComponent("SKU-1", 2),))
    assert bundle.units_per_sale == 2
    assert bundle.required_base_units(3) == {"SKU-1": 6}


@pytest.mark.parametrize("values", [
    [],
    [{"internal_sku": "SKU-1", "quantity": 1}, {"internal_sku": "SKU-1", "quantity": 1}],
    [{"internal_sku": "SKU-1", "quantity": True}, {"internal_sku": "SKU-2", "quantity": 1}],
    [{"internal_sku": "SKU-1", "quantity": 0}, {"internal_sku": "SKU-2", "quantity": 2}],
    [{"internal_sku": "SKU-1", "quantity": -1}, {"internal_sku": "SKU-2", "quantity": 3}],
    [{"internal_sku": "SKU-1", "quantity": 2_147_483_648}],
    [{"internal_sku": " SKU-1", "quantity": 2}],
    [{"internal_sku": "SKU-1", "quantity": 2, "extra": 1}],
    [{"internal_sku": "SKU-1", "quantity": 1}],
    [{"internal_sku": "SKU-1", "quantity": 2_147_483_647}, {"internal_sku": "SKU-2", "quantity": 1}],
])
def test_fixed_bundle_rejects_invalid_components(values):
    with pytest.raises(ValueError):
        validate_bundle_components(values)


@pytest.mark.parametrize("sale_quantity", [True, -1, 1.0, "1"])
def test_required_base_units_rejects_non_nonnegative_integer_sale_quantity(sale_quantity):
    with pytest.raises(ValueError):
        required_base_units([{"internal_sku": "SKU-1", "quantity": 2}], sale_quantity)


def test_required_base_units_returns_each_sku_and_guards_multiplication_overflow():
    bundle = [{"internal_sku": "SKU-B", "quantity": 3}, {"internal_sku": "SKU-A", "quantity": 2}]
    assert required_base_units(bundle, 0) == {"SKU-A": 0, "SKU-B": 0}
    assert required_base_units(bundle, 4) == {"SKU-A": 8, "SKU-B": 12}
    with pytest.raises(ValueError):
        required_base_units(
            [{"internal_sku": "SKU-A", "quantity": 2}], 1_073_741_824,
        )
