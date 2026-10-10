"""合成固定组合库存浏览器夹具的直接 smoke test。"""

import importlib.util
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from commerce_ops.web import X_AUTHENTICATED_USER


_FIXTURE_PATH = Path(__file__).resolve().parent / "support" / "fixed_bundle_inventory_browser_fixture.py"
_SPEC = importlib.util.spec_from_file_location("fixed_bundle_inventory_browser_fixture", _FIXTURE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
fixture = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = fixture
_SPEC.loader.exec_module(fixture)


def test_browser_fixture_serves_real_inventory_page_and_composition_dto():
    app, composition = fixture.build_fixed_bundle_inventory_fixture()
    try:
        with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"}) as client:
            page = client.get(f"/products/{fixture.PRODUCT_KEY}/inventory")
            assert page.status_code == 200
            assert "固定组合库存合成验收数据" in page.text
            assert 'id="inventory-workspace"' in page.text
            assert "/static/js/inventory.js" in page.text

            response = client.get(
                f"/api/v1/products/{fixture.PRODUCT_KEY}/inventory/channels"
            )
            assert response.status_code == 200
            rows = {item["internal_sku"]: item["channels"]
                    for item in response.json()["data"]["skus"]}
            same_sku_links = [row for row in rows[fixture.BUNDLE_SKU]
                              if row["channel_account_key"] == fixture.ACCOUNT_SINGLE]
            assert {row.get("packaging_kind") for row in same_sku_links} == {None, "fixed_bundle"}
            bundle = next(row for row in same_sku_links if row.get("packaging_kind") == "fixed_bundle")
            assert bundle["quantity"] == 4
            assert bundle["component_quantity_per_set"] == 2
            assert bundle["confirmed_base_units"] == 8
            second_component = next(row for row in rows[fixture.SECOND_COMPONENT_SKU]
                                    if row.get("packaging_kind") == "fixed_bundle")
            assert second_component["component_quantity_per_set"] == 1
            assert second_component["confirmed_base_units"] == 4
            failed = next(row for row in rows[fixture.BUNDLE_SKU]
                          if row["channel_account_key"] == fixture.ACCOUNT_FAILED)
            assert failed["status"] == "error"
            assert failed["reason"] == "inventory_query_failed"
    finally:
        composition.close()
