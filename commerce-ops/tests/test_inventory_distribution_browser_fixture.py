"""UI demonstration data for packaging-aware per-listing inventory rows."""

from __future__ import annotations

import importlib.util
import pathlib
import sys

from commerce_ops.application.inventory.allocation import derive_availability_snapshot


_FIXTURE_FILE = (pathlib.Path(__file__).resolve().parent / "fixtures" / "inventory"
                 / "distribution_browser_fixture.py")
_SPEC = importlib.util.spec_from_file_location("inventory_distribution_browser_fixture", _FIXTURE_FILE)
assert _SPEC is not None and _SPEC.loader is not None
fixture = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = fixture
_SPEC.loader.exec_module(fixture)


def test_distribution_fixture_exposes_two_packaging_links_for_one_sku():
    composition = fixture.base.build_fixture_composition(use_sqlite=False)
    try:
        fixture._synthetic_state(composition)
        payload = fixture._channel_snapshot(composition)
        sku = next(row for row in payload["skus"]
                   if row["internal_sku"] == fixture.PACKAGING_DEMO_SKU)

        assert len(sku["channels"]) == 2
        single, triple = sku["channels"]
        assert (single["channel_account_key"], single["units_per_sale"],
                single["quantity"], single["confirmed_base_units"]) == (
                    "ml-account-01", 1, 4, 4)
        assert (triple["channel_account_key"], triple["units_per_sale"],
                triple["quantity"], triple["confirmed_base_units"]) == (
                    "ml-account-01", 3, 2, 6)
        assert single["listing_key"] != triple["listing_key"]
        assert single["member_key"] != triple["member_key"]
        assert single["confirmed_quantity"] == triple["confirmed_quantity"] == 10
        assert composition.state.on_hand(fixture.PACKAGING_DEMO_SKU) == 18
        allocation_rows = composition.state.allocation_rows(fixture.PACKAGING_DEMO_SKU)
        snapshot = derive_availability_snapshot(fixture.PACKAGING_DEMO_SKU, 18, allocation_rows)
        assert snapshot.confirmed_allocated == 10
        assert snapshot.remaining_publishable == 8
        assert all(row["can_sync"] and row["unknown_base_units"] == 0
                   for row in sku["channels"])
    finally:
        composition.close()
