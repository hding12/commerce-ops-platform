from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from support.react_acceptance_fixture import (
    ACCOUNTS,
    PRODUCT_KEY,
    REVISION_ID,
    SKU_MATRIX,
    build_fixture,
)
from fixtures.channel import browser_fixture as channel_fixture


def test_react_acceptance_fixture_assembles_consistent_product_channel_contracts(
    tmp_path: Path, monkeypatch,
) -> None:
    static_dir = tmp_path / "static" / "frontend"
    static_dir.mkdir(parents=True)
    (static_dir / "manifest.json").write_text(
        '{"index.html":{"file":"assets/app.js","isEntry":true,"css":["assets/app.css"]}}', encoding="utf-8"
    )
    (static_dir / "assets").mkdir()
    (static_dir / "assets" / "app.js").write_text("export {};", encoding="utf-8")
    (static_dir / "assets" / "app.css").write_text("", encoding="utf-8")

    # build_fixture temporarily rebinds these module globals to the isolated
    # frontend build. Register their prior values so pytest restores them even
    # though build_fixture assigns directly instead of using this monkeypatch.
    from commerce_ops.web import app as web_app_module
    from commerce_ops.web import frontend_assets, pages

    monkeypatch.setattr(web_app_module, "STATIC_DIR", web_app_module.STATIC_DIR)
    monkeypatch.setattr(frontend_assets, "STATIC_DIR", frontend_assets.STATIC_DIR)
    monkeypatch.setattr(pages, "STATIC_DIR", pages.STATIC_DIR)

    composition, app = build_fixture(static_dir=static_dir)
    try:
        with TestClient(app) as client:
            headers = {"X-Authenticated-User": "peter"}
            catalog_response = client.get("/api/v1/products/catalog", headers=headers)
            detail_response = client.get(f"/api/v1/products/{PRODUCT_KEY}/detail", headers=headers)
            measurements_response = client.get(f"/api/v1/products/{PRODUCT_KEY}/size-measurements", headers=headers)
            overview_response = client.get("/api/v1/channel/overview", headers=headers)
            accounts_response = client.get("/api/v1/channel/accounts", headers=headers)
            workspace_response = client.get(f"/api/v1/products/{PRODUCT_KEY}/media-workspace", headers=headers)
            packaging_response = client.get(f"/api/v1/products/{PRODUCT_KEY}/sales-packagings", headers=headers)
            management_response = client.get(f"/api/v1/products/{PRODUCT_KEY}/management", headers=headers)
            source_response = client.get(f"/api/v1/products/{PRODUCT_KEY}/source-description", headers=headers)
            notes_response = client.get(f"/api/v1/products/{PRODUCT_KEY}/intake-notes", headers=headers)
            image_response = client.get("/fixture-assets/calzas-rojas.png", headers=headers)
            static_response = client.get("/preview/react/products/" + PRODUCT_KEY, headers=headers)
            js_response = client.get("/static/frontend/assets/app.js", headers=headers)

        assert catalog_response.status_code == 200
        item = next(row for row in catalog_response.json()["data"]["items"] if row["product_key"] == PRODUCT_KEY)
        assert item["revision_id"] == REVISION_ID
        assert item["variant_count"] == 4

        assert detail_response.status_code == 200
        detail = detail_response.json()["data"]
        assert detail["revision_id"] == REVISION_ID
        catalog_product = composition.product_catalog.get_product(PRODUCT_KEY, channel_fixture.demo_context(actor="peter"))
        variants = [variant for style in catalog_product.styles for variant in style.variants]
        assert len(variants) == 4
        assert {(variant.color, variant.size) for variant in variants} == {
            ("rojo", "S"), ("rojo", "M"), ("azul", "S"), ("azul", "M")
        }

        assert measurements_response.status_code == 200
        measurements = measurements_response.json()["data"]
        assert measurements["revision_id"] == REVISION_ID
        assert {sku for row in measurements["records"] for sku in row["sku_refs"]} == set(SKU_MATRIX)
        assert all(row["measurement_type"] == "flat" for row in measurements["records"])
        assert all({"dimension", "label_es", "unit", "minimum", "maximum"}.issubset(row) for record in measurements["records"] for row in record["values"])

        assert overview_response.status_code == 200
        account_keys = {row["channel_account_key"] for row in overview_response.json()["data"]["accounts"]}
        assert set(ACCOUNTS).issubset(account_keys)
        assert accounts_response.status_code == 200
        assert set(ACCOUNTS).issubset({row["channel_account_key"] for row in accounts_response.json()["data"]["accounts"]})
        assert workspace_response.status_code == 200
        workspace = workspace_response.json()["data"]
        assert workspace["revision_id"] == REVISION_ID
        assert {variant["internal_sku"] for style in workspace["styles"] for variant in style["variants"]} == set(SKU_MATRIX)
        assert packaging_response.status_code == 200
        packaging = packaging_response.json()["data"]
        assert packaging["product_key"] == PRODUCT_KEY
        assert packaging["current_product_revision_id"] == REVISION_ID
        assert packaging["items"] == []  # 单件商品默认值，无需构造包装实体。
        assert all(response.status_code == 200 for response in (management_response, source_response, notes_response))
        assert image_response.status_code == 200 and image_response.headers["content-type"].startswith("image/png")
        assert image_response.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert static_response.status_code == 200
        assert "id=\"root\"" in static_response.text
        assert js_response.status_code == 200 and js_response.text == "export {};"

        # The channel wizard's product source shares the exact same revision and SKU set.
        channel_product = composition.product_catalog.get_product(PRODUCT_KEY, channel_fixture.demo_context(actor="peter"))
        assert channel_product.revision_id == REVISION_ID
        assert channel_product.active_variant_count == 4
    finally:
        composition.close()
