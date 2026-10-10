from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.sales_packaging import MAX_UNITS_PER_SALE, BundleComponent, FixedBundleComposition
from commerce_ops.application.sales.bundle_facts import BundleComponentCost, SalesBundleFacts


SALE_TIME = datetime(2026, 10, 11, 1, 2, 3, tzinfo=timezone.utc)


def _facts(*, components=None, sold_quantity=3, component_costs=None, packaging_version=2, **overrides):
    values = dict(
        sale_identity="variant-blue-m",
        packaging_id="pack-mixed-fixed",
        packaging_version=packaging_version,
        name="Conjunto azul",
        components=components or [
            {"internal_sku": "SKU-SCARF-BLUE", "quantity": 1},
            {"internal_sku": "SKU-LEGGING-M", "quantity": 2},
        ],
        sold_quantity=sold_quantity,
        listing_key="listing-1",
        member_key="member-1",
        plan_id="plan-1",
        snapshot_seq=7,
        component_costs=component_costs,
    )
    values.update(overrides)
    return SalesBundleFacts.create(**values)


def test_sales_bundle_facts_calculate_mixed_component_inventory_and_costs():
    facts = _facts(component_costs={
        "SKU-LEGGING-M": {
            "cost_record_id": "cost-legging",
            "effective_at": SALE_TIME,
            "amount_clp": 1000,
        },
        "SKU-SCARF-BLUE": BundleComponentCost(
            "SKU-SCARF-BLUE", "cost-scarf", SALE_TIME, 2500,
        ),
    })

    assert facts.required_inventory == {"SKU-LEGGING-M": 6, "SKU-SCARF-BLUE": 3}
    assert facts.total_cost_clp == 13_500
    assert facts.component_cost_lines_clp == {"SKU-LEGGING-M": 6000, "SKU-SCARF-BLUE": 7500}
    assert facts.missing_cost_skus == ()
    assert [component.internal_sku for component in facts.composition.components] == [
        "SKU-LEGGING-M", "SKU-SCARF-BLUE",
    ]


def test_sales_bundle_cost_absence_is_unknown_and_zero_is_a_known_amount():
    unknown = _facts(component_costs={
        "SKU-LEGGING-M": None,
        "SKU-SCARF-BLUE": {
            "cost_record_id": "cost-scarf-free",
            "effective_at": SALE_TIME,
            "amount_clp": 0,
        },
    })
    assert unknown.total_cost_clp is None
    assert unknown.missing_cost_skus == ("SKU-LEGGING-M",)

    known_zero = _facts(component_costs={
        "SKU-LEGGING-M": {
            "cost_record_id": "cost-legging-zero",
            "effective_at": SALE_TIME,
            "amount_clp": 0,
        },
        "SKU-SCARF-BLUE": {
            "cost_record_id": "cost-scarf-zero",
            "effective_at": SALE_TIME,
            "amount_clp": 0,
        },
    })
    assert known_zero.total_cost_clp == 0
    assert known_zero.missing_cost_skus == ()


def test_sales_bundle_facts_round_trip_canonically_and_fingerprint_versions():
    facts = _facts(component_costs={
        "SKU-LEGGING-M": {
            "cost_record_id": "cost-legging",
            "effective_at": SALE_TIME,
            "amount_clp": 1000,
        },
        "SKU-SCARF-BLUE": None,
    })
    decoded = SalesBundleFacts.from_json(facts.to_json())
    assert decoded.to_json() == facts.to_json()
    assert decoded.fingerprint == facts.fingerprint
    assert decoded.required_inventory == facts.required_inventory
    assert _facts(component_costs={
        "SKU-LEGGING-M": {
            "cost_record_id": "cost-legging",
            "effective_at": SALE_TIME,
            "amount_clp": 1000,
        },
        "SKU-SCARF-BLUE": None,
    }, packaging_version=3).fingerprint != facts.fingerprint


@pytest.mark.parametrize("components", [
    [
        {"internal_sku": "SKU-A", "quantity": 1},
        {"internal_sku": "SKU-A", "quantity": 1},
    ],
    [
        {"internal_sku": "SKU-A", "quantity": True},
        {"internal_sku": "SKU-B", "quantity": 1},
    ],
])
def test_sales_bundle_facts_reject_duplicate_sku_and_boolean_component_quantity(components):
    with pytest.raises(ValueError):
        _facts(components=components)


@pytest.mark.parametrize("sold_quantity", [True, 0, MAX_UNITS_PER_SALE + 1])
def test_sales_bundle_facts_reject_invalid_sold_quantity(sold_quantity):
    with pytest.raises(ValueError):
        _facts(sold_quantity=sold_quantity)


def test_sales_bundle_facts_reject_component_quantity_overflow():
    with pytest.raises(ValueError, match="required base units"):
        _facts(
            components=[{"internal_sku": "SKU-A", "quantity": MAX_UNITS_PER_SALE}],
            sold_quantity=2,
        )


def test_sales_bundle_facts_reject_aggregate_required_units_overflow():
    with pytest.raises(ValueError, match="required base units"):
        _facts(
            components=[
                {"internal_sku": "SKU-A", "quantity": 1},
                {"internal_sku": "SKU-B", "quantity": 1},
            ],
            sold_quantity=MAX_UNITS_PER_SALE,
        )


def test_sales_bundle_facts_reject_clp_total_overflow_and_incomplete_cost_identity():
    unknown_huge = _facts(component_costs={
        "SKU-LEGGING-M": None,
        "SKU-SCARF-BLUE": None,
    })
    assert unknown_huge.total_cost_clp is None

    with pytest.raises(ValueError, match="component cost exceeds"):
        _facts(component_costs={
            "SKU-LEGGING-M": {
                "cost_record_id": "cost-huge",
                "effective_at": SALE_TIME,
                "amount_clp": 9_223_372_036_854_775_807,
            },
            "SKU-SCARF-BLUE": None,
        })

    with pytest.raises(ValueError, match="CLP storage range"):
        _facts(sold_quantity=1, component_costs={
            "SKU-LEGGING-M": {
                "cost_record_id": "cost-huge-legging",
                "effective_at": SALE_TIME,
                "amount_clp": 9_223_372_036_854_775_807,
            },
            "SKU-SCARF-BLUE": {
                "cost_record_id": "cost-huge-scarf",
                "effective_at": SALE_TIME,
                "amount_clp": 1,
            },
        })

    with pytest.raises(ValueError):
        _facts(component_costs={
            "SKU-LEGGING-M": {"cost_record_id": "incomplete"},
        })


def test_sales_bundle_facts_accepts_shared_fixed_composition_value():
    composition = FixedBundleComposition((
        BundleComponent("SKU-SCARF-BLUE", 1),
        BundleComponent("SKU-LEGGING-M", 2),
    ))
    facts = _facts(components=composition)
    assert facts.required_inventory == {"SKU-LEGGING-M": 6, "SKU-SCARF-BLUE": 3}


@pytest.mark.parametrize(("field", "value"), [
    ("sale_identity", True),
    ("packaging_id", "bad id"),
    ("packaging_version", True),
    ("listing_key", ""),
    ("member_key", "member\n1"),
    ("plan_id", None),
    ("snapshot_seq", False),
])
def test_sales_bundle_facts_reject_invalid_identity_and_version_values(field, value):
    with pytest.raises(ValueError):
        _facts(**{field: value})


def test_sales_bundle_facts_reject_naive_cost_time_and_non_clp_cost():
    with pytest.raises(ValueError, match="timezone-aware"):
        _facts(component_costs={
            "SKU-LEGGING-M": {
                "cost_record_id": "cost-naive",
                "effective_at": datetime(2026, 10, 11),
                "amount_clp": 10,
            },
        })
    with pytest.raises(ValueError, match="currency must be CLP"):
        _facts(component_costs={
            "SKU-LEGGING-M": {
                "cost_record_id": "cost-usd",
                "effective_at": SALE_TIME,
                "amount_clp": 10,
                "currency": "USD",
            },
        })
