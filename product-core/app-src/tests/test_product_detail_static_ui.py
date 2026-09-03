"""Static contract tests for Task 11B.

Covers script separation (base.html no longer embeds the detail behavior,
catalog does not load product_detail.js, a ``block scripts`` hook exists) and
the key interaction protocols implemented by ``product_detail.js`` and
``styles.css``, plus the manually-bumped static asset version query that keeps
``/static/styles.css`` and ``/static/product_detail.js`` cache-busted together.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app

APP_SRC = Path(__file__).resolve().parents[1]
TEMPLATES = APP_SRC / "src" / "product_core_app" / "web" / "templates"
STATIC = APP_SRC / "src" / "product_core_app" / "web" / "static"

PRODUCT_DETAIL_JS = (STATIC / "product_detail.js").read_text(encoding="utf-8")
STYLES_CSS = (STATIC / "styles.css").read_text(encoding="utf-8")
BASE_HTML = (TEMPLATES / "base.html").read_text(encoding="utf-8")
PRODUCT_DETAIL_HTML = (TEMPLATES / "product_detail.html").read_text(encoding="utf-8")
CATALOG_HTML = (TEMPLATES / "catalog.html").read_text(encoding="utf-8")


def _static_version(html: str, asset: str) -> str:
    match = re.search(re.escape(asset) + r"\?v=([^\"']+)", html)
    assert match, f"missing versioned reference to {asset}"
    return match.group(1)


# ── Script separation ────────────────────────────────────────────────────


def test_base_html_removes_inline_behavior_script_and_provides_scripts_block() -> None:
    assert "<script" not in BASE_HTML
    assert "initProductSectionTabs" not in BASE_HTML
    assert "initDetailPointerSort" not in BASE_HTML
    assert "initHeroVersionCreateForms" not in BASE_HTML
    assert "{% block scripts %}{% endblock %}" in BASE_HTML


def test_base_html_links_versioned_static_stylesheet() -> None:
    assert 'href="/static/styles.css?v=' in BASE_HTML
    assert _static_version(BASE_HTML, "/static/styles.css")


def test_static_asset_versions_match_between_css_and_js() -> None:
    css_version = _static_version(BASE_HTML, "/static/styles.css")
    js_version = _static_version(PRODUCT_DETAIL_HTML, "/static/product_detail.js")
    assert css_version == js_version
    assert js_version


def test_catalog_page_does_not_load_product_detail_js() -> None:
    assert "product_detail.js" not in CATALOG_HTML


def test_static_scripts_are_served() -> None:
    client = TestClient(create_app(AppConfig(workspace_dir=APP_SRC.parent / "tmp-static")))
    js = client.get("/static/product_detail.js")
    assert js.status_code == 200
    assert b"data-product-tabs" in js.content
    css = client.get("/static/styles.css")
    assert css.status_code == 200
    assert b"--pd-bg" in css.content
    js_versioned = client.get("/static/product_detail.js?v=20260902-task11")
    assert js_versioned.status_code == 200
    assert js_versioned.content == js.content
    css_versioned = client.get("/static/styles.css?v=20260902-task11")
    assert css_versioned.status_code == 200
    assert css_versioned.content == css.content


# ── Rendered page separation ─────────────────────────────────────────────


def _write_product(tmp_path: Path) -> Path:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    image_path = tmp_path / "a.png"
    image_path.write_bytes(b"fake")
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {"title": {"es-CL": "Chal negro"}},
                "media_assets": [
                    {
                        "asset_key": "a1",
                        "variant_key": "negro",
                        "sub_role": "hero",
                        "source_path": str(image_path),
                    }
                ],
                "catalog_structure": {
                    "schema_version": "1",
                    "mapping_status": "ready",
                    "category_key": "shawl",
                    "product_key": "p1",
                    "styles": [
                        {
                            "style_key": "style-1",
                            "style_label": "S1",
                            "sort_order": 1,
                            "variants": [
                                {
                                    "variant_key": "negro",
                                    "variant_label": "Negro",
                                    "hero_asset_keys": ["a1"],
                                    "detail_asset_keys": [],
                                    "sort_order": 1,
                                }
                            ],
                        }
                    ],
                    "listing_level_asset_keys": [],
                },
            }
        ),
        encoding="utf-8",
    )
    return product_dir


def test_rendered_catalog_has_no_inline_behavior_script(tmp_path: Path) -> None:
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/")
    assert resp.status_code == 200
    assert "function initProductSectionTabs" not in resp.text
    assert "initDetailPointerSort" not in resp.text
    assert "product_detail.js" not in resp.text


def test_rendered_detail_keeps_script_separation_and_static_entry(
    tmp_path: Path,
) -> None:
    _write_product(tmp_path)
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/products/p1")
    assert resp.status_code == 200
    assert "function initProductSectionTabs" not in resp.text
    assert "function initDetailPointerSort" not in resp.text
    assert '<script defer src="/static/product_detail.js?v=20260902-task11"></script>' in resp.text
    assert _static_version(resp.text, "/static/styles.css") == _static_version(
        resp.text, "/static/product_detail.js"
    )


# ── product_detail.js key protocols ──────────────────────────────────────


def test_product_detail_js_is_single_entry_with_idempotent_init() -> None:
    assert "initProductDetailUI" in PRODUCT_DETAIL_JS
    assert "__productDetailUIInitialized" in PRODUCT_DETAIL_JS
    assert "DOMContentLoaded" in PRODUCT_DETAIL_JS


def test_product_detail_js_implements_six_zone_tab_protocol() -> None:
    for token in (
        "data-product-tabs",
        "data-product-tab",
        "data-product-panel",
        "'product-data'",
        "ArrowLeft",
        "ArrowRight",
        "Home",
        "End",
        "aria-selected",
    ):
        assert token in PRODUCT_DETAIL_JS
    assert "section" in PRODUCT_DETAIL_JS
    assert "updateHashParams" in PRODUCT_DETAIL_JS


def test_product_detail_js_implements_gallery_dialog_and_confirm_protocols() -> None:
    for token in (
        "data-gallery",
        "data-gallery-card",
        "data-gallery-filter",
        "data-gallery-empty",
        "data-dialog-open",
        "data-dialog-close",
        "data-dialog-focus",
        "data-confirm-message",
        "Escape",
    ):
        assert token in PRODUCT_DETAIL_JS


def test_product_detail_js_keeps_media_and_pointer_sort_migration() -> None:
    for token in (
        "media-xhr-form",
        "auto-submit-replace",
        "hero-version-create-form",
        "reorder-variant",
        "pointerInsertIndex",
        "restoreDetailOrder",
        "setPointerCapture",
    ):
        assert token in PRODUCT_DETAIL_JS
    assert "draggable" in PRODUCT_DETAIL_JS
    assert "'false'" in PRODUCT_DETAIL_JS
    assert "▲" not in PRODUCT_DETAIL_JS
    assert "▼" not in PRODUCT_DETAIL_JS
    for legacy in ("dragstart", "dragover", "dragleave", "dragend"):
        assert legacy not in PRODUCT_DETAIL_JS


# ── styles.css contract ──────────────────────────────────────────────────


REAL_TEMPLATE_SELECTORS = (
    ".product-detail-page",
    ".product-identity-bar",
    ".product-identity-cover",
    ".product-identity-main",
    ".product-data-panel",
    ".identity-facts-list",
    ".gallery-panel",
    ".gallery-grid",
    ".gallery-card",
    ".gallery-thumbnail",
    ".gallery-open",
    ".gallery-dialog",
    ".gallery-dialog-image",
    ".gallery-dialog-meta",
    ".gallery-dialog-close",
)


def test_styles_css_styles_real_template_selectors() -> None:
    for selector in REAL_TEMPLATE_SELECTORS:
        assert selector in STYLES_CSS, f"missing selector in styles.css: {selector}"


def test_styles_css_styles_native_gallery_dialog_backdrop() -> None:
    assert ".gallery-dialog" in STYLES_CSS
    assert "::backdrop" in STYLES_CSS


def test_styles_css_forbids_stale_gallery_contract_classes() -> None:
    assert ".product-gallery" not in STYLES_CSS
    assert ".product-dialog" not in STYLES_CSS


def test_base_html_drops_task11_ia_css_and_legacy_media_panel() -> None:
    assert 'data-product-panel="media"' not in BASE_HTML
    assert ".product-detail-header" not in BASE_HTML




def test_styles_css_uses_neutral_light_tokens_and_clear_sections() -> None:
    assert ":root" in STYLES_CSS
    assert "--pd-bg" in STYLES_CSS
    assert "--pd-surface" in STYLES_CSS
    assert "--pd-ink" in STYLES_CSS
    assert "/*" in STYLES_CSS  # documented sections
    assert "focus-visible" in STYLES_CSS
    assert "44px" in STYLES_CSS
    assert "@media (max-width: 768px)" in STYLES_CSS


def test_styles_css_avoids_purple_gradient_and_dark_default() -> None:
    lowered = STYLES_CSS.lower()
    assert "purple" not in lowered
    assert "gradient" not in lowered
    assert "dark" not in lowered
