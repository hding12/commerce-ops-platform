"""Tests for product read model service."""
from product_core_app.services.product_read_model_service import build_product_read_model


def _product_cs(pk="p1", pt="shawl", mapping_status="ready", styles=None, assets=None):
    """Helper to build a product with catalog_structure."""
    assets = assets or [{"asset_key": "a1", "variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"}]
    styles = styles or [{
        "style_key": "style-1", "style_label": "S1", "sort_order": 1,
        "variants": [{
            "variant_key": "negro", "variant_label": "Negro",
            "hero_asset_keys": ["a1"], "detail_asset_keys": [], "sort_order": 1,
        }],
    }]
    return {
        "product_key": pk,
        "product_type": pt,
        "catalog_structure": {
            "schema_version": "1",
            "mapping_status": mapping_status,
            "category_key": pt,
            "product_key": pk,
            "styles": styles,
        },
        "media_assets": assets,
    }


def test_build_product_read_model_exposes_summary_texts_and_styles() -> None:
    product = _product_cs()
    product["status"] = "active"
    product["localized_texts"] = {"title": {"es-CL": "Chal negro"}}
    product["attributes"] = {"main_material": {"value": "acrylic", "raw_value": "acrylic"}}
    model = build_product_read_model(
        product,
        product_path="/tmp/product.json",
    )
    assert model["product_key"] == "p1"
    assert model["summary"]["primary_title"] == "Chal negro"
    assert model["styles"][0]["variants"][0]["hero_assets"]


def test_build_read_model_falls_back_title_to_product_key() -> None:
    product = _product_cs(assets=[])
    product["catalog_structure"]["styles"] = []
    model = build_product_read_model(
        product,
        product_path="",
    )
    assert model["summary"]["primary_title"] == "p1"


def test_build_read_model_includes_diagnostics() -> None:
    product = _product_cs(assets=[])
    product["catalog_structure"]["styles"] = []
    product["title_debug"] = {"template": "P-M"}
    model = build_product_read_model(
        product,
        product_path="",
    )
    assert model["diagnostics"]["title_debug"] == {"template": "P-M"}


def test_build_read_model_includes_origin() -> None:
    product = _product_cs(assets=[])
    product["catalog_structure"]["styles"] = []
    product["origin"] = {"approved_by": "reviewer"}
    model = build_product_read_model(
        product,
        product_path="/path/to/product.json",
    )
    assert model["source_refs"]["origin"]["approved_by"] == "reviewer"
    assert model["source_refs"]["product_path"] == "/path/to/product.json"


def test_build_read_model_counts_size_chart_assets_in_media_total() -> None:
    product = _product_cs(
        assets=[
            {"asset_key": "a1", "variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"},
            {"asset_key": "a2", "variant_key": "negro", "sub_role": "detail", "source_path": "/tmp/b.png"},
            {"asset_key": "a3", "variant_key": "negro", "sub_role": "size_chart", "source_path": "/tmp/c.png"},
        ],
        styles=[{
            "style_key": "style-1",
            "style_label": "S1",
            "sort_order": 1,
            "variants": [{
                "variant_key": "negro",
                "variant_label": "Negro",
                "hero_asset_keys": ["a1"],
                "detail_asset_keys": ["a2"],
                "size_chart_asset_keys": ["a3"],
                "sort_order": 1,
            }],
        }],
    )
    model = build_product_read_model(
        product,
        product_path="/tmp/product.json",
    )
    variant = model["styles"][0]["variants"][0]
    assert model["summary"]["media_count"] == 3
    assert variant["size_chart_assets"][0]["asset_key"] == "a3"


def test_build_read_model_projects_paris_color_mapping_from_catalog_model() -> None:
    product = _product_cs(
        styles=[{
            "style_key": "style-1",
            "style_label": "S1",
            "sort_order": 1,
            "variants": [{
                "variant_key": "darkred",
                "variant_label": "Dark Red",
                "hero_asset_keys": ["a1"],
                "detail_asset_keys": [],
                "sort_order": 1,
            }],
        }],
    )
    product["catalog_model"] = {
        "schema_version": "2",
        "catalog_version": "1",
        "category_key": "shawl",
        "product_key": "p1",
        "axes_order": ["color"],
        "listing_assets": {},
        "styles": [{
            "style_key": "style-1",
            "colors": [{
                "color_key": "darkred",
                "color_label": "darkred",
                "paris_color_mapping": {
                    "chosen_option": {
                        "option_id": "6f337378-e251-4ccf-931b-fe8876b0415d",
                        "option_label": "Rojo",
                    },
                    "status": "confirmed",
                    "confidence": "high",
                },
                "sizes": [{
                    "size_key": "darkred",
                    "variant_key": "darkred",
                    "axes": {"color": "darkred"},
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": [],
                }],
            }],
        }],
    }

    model = build_product_read_model(product, product_path="/tmp/product.json")
    variant = model["styles"][0]["variants"][0]
    assert variant["color_key"] == "darkred"
    assert variant["color_label"] == "darkred"
    assert variant["paris_color_mapping"]["selected"]["label"] == "Rojo"
    assert variant["paris_color_mapping"]["selected"]["option_id"] == "6f337378-e251-4ccf-931b-fe8876b0415d"
    assert variant["paris_color_mapping"]["status"] == "confirmed"
