"""Fixed-bundle draft HTTP regression using only the synthetic browser fixture."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from fixtures.channel import browser_fixture as channel_fixture
from sales_packaging_channel_fixture import build_fixture


def test_fixed_bundle_http_create_accepts_component_order_from_query_dto() -> None:
    composition, app = build_fixture(fixed_bundle=True)
    try:
        with TestClient(
            app, raise_server_exceptions=False, client=("127.0.0.1", 1234),
        ) as client:
            actor_headers = {"x-authenticated-user": "bob"}
            page = client.get("/channel/plans/new", headers=actor_headers)
            assert page.status_code == 200
            token_match = re.search(r'<meta name="csrf-token" content="([^"]+)', page.text)
            assert token_match is not None

            package_response = client.get(
                f"/api/v1/products/{channel_fixture.PRODUCT_ROJAS}/sales-packagings",
                headers=actor_headers,
            )
            assert package_response.status_code == 200
            packages = package_response.json()["data"]["items"]
            package = next(item for item in packages if item.get("kind") == "fixed_bundle")
            assert "sale_identity" not in package  # real query DTO has no client identity

            # Reverse the public DTO component order. PlanMember canonicalizes by real SKU,
            # so Application must compare canonical compositions rather than list positions.
            components = list(reversed(package["components"]))
            sale_identity = f"{package['packaging_id']}-v{package['version']}"
            payload = {
                "channel_account_key": channel_fixture.ACCOUNT_ML,
                "product_key": channel_fixture.PRODUCT_ROJAS,
                "source_revision_id": channel_fixture.REVISION_ROJAS,
                "listing_mode": "one_listing_per_sku",
                "packaging_id": package["packaging_id"],
                "packaging_version": package["version"],
                "hero_version_refs": [],
                "members": [{
                    "internal_sku": None,
                    "variant_key": None,
                    "packaging_kind": "fixed_bundle",
                    "sale_identity": sale_identity,
                    "packaging_name": package["name"],
                    "components": components,
                    "price_clp": 25990,
                    "publish_quantity": 2,
                    "units_per_sale": package["units_per_sale"],
                }],
                "content": {
                    "category_id": channel_fixture.CATEGORY_ML_BUNDLE,
                    "title": "Pack de 3 unidades",
                    "description": "",
                    "attributes": {},
                    "variation_attributes": {sale_identity: {"COLOR": "rojo"}},
                },
            }
            response = client.post(
                "/api/v1/channel/plans",
                json=payload,
                headers={
                    **actor_headers,
                    "x-csrf-token": token_match.group(1),
                    "idempotency-key": "fixed-bundle-http-reversed-order",
                    "origin": "http://testserver",
                },
            )

        assert response.status_code == 200, response.text
        plan = response.json()["data"]["plan"]
        assert plan["members"][0]["sale_identity"] == sale_identity
        assert plan["members"][0]["components"] == sorted(
            components, key=lambda row: row["internal_sku"],
        )
        assert plan["content"]["variation_attributes"] == {
            sale_identity: {"COLOR": "rojo"},
        }
    finally:
        composition.close()
