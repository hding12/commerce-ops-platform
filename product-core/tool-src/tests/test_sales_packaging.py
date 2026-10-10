import pytest

from core.sales_packaging import SalesPackaging, validate_internal_skus, validate_units_per_sale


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
