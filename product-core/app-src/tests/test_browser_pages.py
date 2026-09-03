"""Tests for the browser web pages.

These page tests are migrated onto the current V2 Product Browser contract:

- the product detail page is a six-zone layout
  (``product-data`` / ``inventory`` / ``hero-versions`` / ``detail-media`` /
  ``attributes`` / ``diagnostics``) with a read-only asset Gallery inside the
  product-data zone;
- hero images and detail images are edited through the independent
  ``hero-versions`` and ``detail-media`` management zones, never inline on the
  read page;
- the URL-hash / interaction behaviour lives in the external
  ``/static/product_detail.js`` contract, not in inline HTML/JS.

Only temporary workspaces are used; no production state, secrets or media are
touched.
"""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app

TAB_ZONES = [
    "product-data",
    "inventory",
    "hero-versions",
    "detail-media",
    "attributes",
    "diagnostics",
]

_PANEL_RE = re.compile(
    r'<section role="tabpanel" class="product-section-panel" '
    r'data-product-panel="(?P<panel>[\w-]+)"[^>]*>(?P<body>.*?)</section>',
    re.DOTALL,
)


class _MediaBindingCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.data_attributes: list[dict[str, str | None]] = []
        self.actions: list[str] = []
        self.image_sources: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        values = dict(attrs)
        if any(key.startswith("data-") for key in values):
            self.data_attributes.append(values)
        if tag == "form" and values.get("action"):
            self.actions.append(values["action"] or "")
        if tag == "img" and values.get("src"):
            self.image_sources.append(values["src"] or "")


# ── Shared product / render helpers (current six-zone contract) ─────────


def _media(
    tmp_path: Path,
    name: str,
    *,
    asset_key: str,
    sub_role: str = "hero",
    sort_order: int = 0,
) -> dict:
    """Create a real image file and return its media_assets record."""
    path = tmp_path / "media" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"image-data")
    return {
        "asset_key": asset_key,
        "sub_role": sub_role,
        "sort_order": sort_order,
        "source_path": str(path.resolve()),
    }


def _make_product(
    tmp_path: Path,
    *,
    product_key: str = "p1",
    product_type: str = "test",
    status: str = "active",
    title: str = "Producto de prueba",
    attributes: dict | None = None,
    assets: list[dict] | None = None,
    styles: list[dict] | None = None,
    extra: dict | None = None,
) -> dict:
    """Build a product dict with a matching catalog_structure and real files."""
    product = {
        "product_key": product_key,
        "product_type": product_type,
        "status": status,
        "localized_texts": {"title": {"es-CL": title}},
        "attributes": attributes or {},
        "media_assets": assets or [],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": product_type,
            "product_key": product_key,
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": styles or [],
        },
    }
    if extra:
        product.update(extra)

    structure_styles: list[dict] = []
    for style in product["catalog_model"]["styles"]:
        structure_variants: list[dict] = []
        for color in style.get("colors", []):
            sizes = color.get("sizes") or []
            if sizes:
                for size in sizes:
                    structure_variants.append({
                        "variant_key": size["variant_key"],
                        "variant_label": size.get("size_label") or size["variant_key"],
                        "hero_asset_keys": size.get("hero_asset_keys", []),
                        "detail_asset_keys": size.get("detail_asset_keys", []),
                        "size_chart_asset_keys": size.get("size_chart_asset_keys", []),
                        "sort_order": size.get("sort_order", 0),
                    })
            else:
                structure_variants.append({
                    "variant_key": f"{color['color_key']}-default",
                    "variant_label": color.get("color_label") or color["color_key"],
                    "hero_asset_keys": color.get("hero_asset_keys", []),
                    "detail_asset_keys": color.get("detail_asset_keys", []),
                    "size_chart_asset_keys": color.get("size_chart_asset_keys", []),
                    "sort_order": 0,
                })
        structure_styles.append({
            "style_key": style["style_key"],
            "style_label": style.get("style_label") or style["style_key"],
            "sort_order": style.get("sort_order", 0),
            "variants": structure_variants,
        })
    product["catalog_structure"] = {
        "schema_version": "1",
        "mapping_status": "ready",
        "category_key": product_type,
        "product_key": product_key,
        "styles": structure_styles,
        "listing_level_asset_keys": [],
    }
    return product


def _standard_style_product(tmp_path: Path, **kwargs) -> dict:
    """One style with a hero, a detail and a size-chart asset."""
    assets = [
        _media(tmp_path, "hero.jpg", asset_key="a-hero", sub_role="hero", sort_order=1),
        _media(tmp_path, "detail.jpg", asset_key="a-detail", sub_role="detail", sort_order=2),
        _media(tmp_path, "chart.jpg", asset_key="a-chart", sub_role="size_chart", sort_order=3),
    ]
    styles = [{
        "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
        "colors": [{
            "color_key": "negro", "color_label": "Negro", "sort_order": 1,
            "sizes": [{
                "size_key": "negro", "variant_key": "negro",
                "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                "hero_asset_keys": ["a-hero"],
                "detail_asset_keys": ["a-detail"],
                "size_chart_asset_keys": ["a-chart"],
            }],
        }],
    }]
    overrides = {"styles": styles, "assets": assets}
    overrides.update(kwargs)
    return _make_product(tmp_path, **overrides)


def _render_client(tmp_path: Path, product: dict) -> TestClient:
    product_dir = tmp_path / "state" / "products" / product["product_key"]
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "product.json").write_text(json.dumps(product), encoding="utf-8")
    return TestClient(create_app(AppConfig(workspace_dir=tmp_path)))


def _render_html(tmp_path: Path, product: dict, product_key: str = "p1") -> str:
    client = _render_client(tmp_path, product)
    response = client.get(f"/products/{quote(product_key, safe='')}")
    assert response.status_code == 200, response.text[:400]
    return response.text


def _panels(html: str) -> dict[str, str]:
    return {
        match.group("panel"): match.group("body")
        for match in _PANEL_RE.finditer(html)
    }


def _zones_html(html: str) -> str:
    panels = _panels(html)
    return "".join(panels.get(zone, "") for zone in TAB_ZONES)


def _strip_tags(fragment: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", fragment).split())


def _assert_read_only_gallery(html: str, product_key: str = "p1") -> None:
    """The product-data Gallery renders cards/dialog but no media write UI."""
    zones = _zones_html(html)
    assert "商品素材库" in zones
    assert '<div class="gallery-panel" data-gallery>' in zones
    assert 'data-gallery-card' in zones
    assert 'data-gallery-filter="role"' in zones
    # Read-only: no media write endpoints, uploads or inline add/activate UI.
    assert f"/api/products/{product_key}/media/" not in zones
    assert 'type="file"' not in zones
    for legacy in (
        "Add Hero",
        "Add Detail",
        "Choose replacement",
        "Activate all variants",
        'class="variant-toolbar"',
        'class="hero-controls"',
        'class="media-xhr-form"',
        "moveDetail",
    ):
        assert legacy not in zones
    rendered = _MediaBindingCollector()
    rendered.feed(html)
    assert any("/api/media-file?path=" in source for source in rendered.image_sources)


def _assert_six_zone_page(html: str) -> None:
    for zone in TAB_ZONES:
        assert f'data-product-tab="{zone}"' in html
        assert f'data-product-panel="{zone}"' in html
    # Old four-zone panel names must not come back.
    assert 'data-product-panel="media"' not in html
    assert 'data-product-panel="info"' not in html


def _assert_no_inline_behavior_js(html: str) -> None:
    """Detail behaviour is delegated to the external product_detail.js."""
    assert '<script defer src="/static/product_detail.js?v=' in html
    assert html.count("<script") == 1
    for inline in (
        "function initSectionTabs",
        "function initProductDetailUI",
        "function initDetailPointerSort",
        "function rememberSelection",
        "function reloadToSelection",
    ):
        assert inline not in html


# ── Catalog page ─────────────────────────────────────────────────────────


def test_catalog_page_renders_product_key(tmp_path: Path) -> None:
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
                "media_assets": [{"asset_key": "a1", "sub_role": "hero", "source_path": str(image_path)}],
                "catalog_structure": {
                    "schema_version": "1",
                    "mapping_status": "ready",
                    "category_key": "shawl",
                    "product_key": "p1",
                    "styles": [{
                        "style_key": "style-1", "style_label": "S1", "sort_order": 1,
                        "variants": [{
                            "variant_key": "default-variant", "variant_label": "Default",
                            "hero_asset_keys": ["a1"], "detail_asset_keys": [], "sort_order": 1,
                        }],
                    }],
                },
            }
        ),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/")
    assert resp.status_code == 200
    assert "p1" in resp.text
    assert "Chal negro" in resp.text
    expected_url = (
        f"/api/media-file?path={quote(str(image_path), safe='')}"
        f"&v={image_path.stat().st_mtime_ns}"
    )
    assert expected_url in resp.text


def test_product_detail_page_renders_media_and_attributes(tmp_path: Path) -> None:
    """Detail page is the six-zone layout with a read-only gallery.

    Media shows up as read-only Gallery cards in 商品资料; attribute values are
    owned by the independent 商品属性 zone. The old four-zone inline
    ``media``/``info`` panels (Size Charts / Paris color mapping) are gone.
    """
    product = _standard_style_product(
        tmp_path,
        title="Chal negro",
        product_type="shawl",
        attributes={"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
    )
    html = _render_html(tmp_path, product)
    panels = _panels(html)

    _assert_six_zone_page(html)
    _assert_read_only_gallery(html)
    assert "当前商品图片" not in html

    # Gallery shows hero and size-chart role labels for the real assets.
    product_data = _strip_tags(panels["product-data"])
    assert "主图" in product_data
    assert "尺码图" in product_data
    assert "主图版本引用" in product_data

    # Attributes are in the attributes zone, not duplicated in product-data.
    attributes_text = _strip_tags(panels["attributes"])
    assert "商品属性" in _strip_tags(panels["attributes"])
    assert "main_material" in attributes_text
    assert "acrylic" in attributes_text
    assert "main_material" not in product_data

    # Old inline media/info panels and their content must not be restored.
    assert "Size Charts" not in html
    assert "Paris color" not in html
    assert "opt-1" not in html

    _assert_no_inline_behavior_js(html)


def test_catalog_page_handles_no_products(tmp_path: Path) -> None:
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/")
    assert resp.status_code == 200
    assert "No products found" in resp.text


def test_product_detail_page_404(tmp_path: Path) -> None:
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/products/nonexistent")
    assert resp.status_code == 404


def test_product_detail_page_keeps_stale_hero_version_read_only(tmp_path: Path) -> None:
    """A stale/inactive hero version renders diagnostics, never inline controls."""
    a_red = _media(tmp_path, "red.jpg", asset_key="a-red", sub_role="hero", sort_order=1)
    a_blue = _media(tmp_path, "blue.jpg", asset_key="a-blue", sub_role="hero", sort_order=2)
    a_stale = _media(tmp_path, "stale.jpg", asset_key="a-stale", sub_role="hero", sort_order=3)
    product = _make_product(
        tmp_path,
        assets=[a_red, a_blue, a_stale],
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [
                {
                    "color_key": "red", "color_label": "Red", "sort_order": 1,
                    "sizes": [{
                        "size_key": "red", "variant_key": "red",
                        "axes": {"color": "Red"}, "sort_order": 1,
                        "hero_asset_keys": ["a-red"], "detail_asset_keys": [],
                    }],
                },
                {
                    "color_key": "blue", "color_label": "Blue", "sort_order": 2,
                    "sizes": [{
                        "size_key": "blue", "variant_key": "blue",
                        "axes": {"color": "Blue"}, "sort_order": 1,
                        "hero_asset_keys": ["a-blue"], "detail_asset_keys": [],
                    }],
                },
            ],
        }],
        extra={"hero_version_sets": {
            "schema_version": "1",
            "active_version_id": "hvs-active",
            "versions": [
                {
                    "version_id": "hvs-active", "name": "Current heroes", "status": "active",
                    "created_at": "2026-07-07T00:00:00+00:00",
                    "updated_at": "2026-07-07T00:00:00+00:00",
                    "variant_assets": [
                        {"style_key": "style-1", "variant_key": "red", "asset_key": "a-red"},
                        {"style_key": "style-1", "variant_key": "blue", "asset_key": "a-blue"},
                    ],
                },
                {
                    "version_id": "hvs-stale", "name": "Before blue", "status": "inactive",
                    "created_at": "2026-07-06T00:00:00+00:00",
                    "updated_at": "2026-07-06T00:00:00+00:00",
                    "variant_assets": [
                        {"style_key": "style-1", "variant_key": "red", "asset_key": "a-stale"},
                    ],
                },
            ],
        }},
    )
    html = _render_html(tmp_path, product)
    panels = _panels(html)

    _assert_six_zone_page(html)
    _assert_read_only_gallery(html)

    # Hero-version state is surfaced only in the diagnostics zone.
    diagnostics = _strip_tags(panels["diagnostics"])
    assert "主图版本校验" in diagnostics

    # Old inline hero-version management UI is not present anywhere on the page.
    zones = _zones_html(html)
    for legacy in (
        "Activate all variants",
        "Choose replacement",
        "Variant set changed",
        "Version history",
        "Hero changes are managed through complete versions above.",
        "/hero-versions/hvs-stale/activate",
        "/hero-versions/hvs-stale/rename",
        "/hero-versions/hvs-stale/archive",
        "confirm('Archive hero?')",
    ):
        assert legacy not in zones
    _assert_no_inline_behavior_js(html)


def test_product_detail_page_renders_structure_error(tmp_path: Path) -> None:
    """Renders error page when product has no catalog_structure."""
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "product_type": "shawl",
                "media_assets": [{"source_path": "/tmp/a.png"}],
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/products/p1")
    assert resp.status_code == 409
    assert "Catalog Structure Not Available" in resp.text
    assert "product structure rebuild" in resp.text


def test_no_per_variant_media_toolbar_in_product_data(tmp_path: Path) -> None:
    """Hero/detail media have no per-variant inline toolbar in the read page.

    Product-data only carries the read-only Gallery; hero and detail media are
    managed from the independent hero-versions / detail-media zones.
    """
    product = _standard_style_product(tmp_path, product_type="shawl")
    html = _render_html(tmp_path, product)
    zones = _zones_html(html)

    _assert_six_zone_page(html)
    assert "Add Media to" not in zones
    assert 'class="variant-toolbar"' not in zones
    assert 'class="variant-group"' not in zones
    assert '<span class="tag">read-only</span>' not in html
    _assert_read_only_gallery(html)


def test_hero_and_detail_editing_not_inline_on_read_page(tmp_path: Path) -> None:
    """Read page has no inline hero editor below a hero image.

    The old per-variant ``hero-controls`` inline editor is removed; media
    editing belongs to the independent hero-versions management zone.
    """
    product = _standard_style_product(tmp_path)
    html = _render_html(tmp_path, product)
    zones = _zones_html(html)

    _assert_six_zone_page(html)
    assert 'class="hero-img"' not in html
    assert 'class="hero-controls"' not in zones
    assert 'class="detail-controls"' not in zones
    assert "Choose hero image" not in zones
    # hero/detail management entry points are their own zones, not inline.
    panels = _panels(html)
    assert "主图版本" in _strip_tags(panels["hero-versions"])
    assert "详情图管理" in _strip_tags(panels["detail-media"])


def test_media_toolbars_live_in_independent_zones_not_variant_groups(
    tmp_path: Path,
) -> None:
    """No inline variant-group media toolbars; management zones are separate."""
    product = _standard_style_product(tmp_path)
    html = _render_html(tmp_path, product)
    zones = _zones_html(html)

    _assert_six_zone_page(html)
    assert 'class="variant-group"' not in zones
    assert 'class="variant-toolbar"' not in zones
    assert 'class="style-group"' not in zones
    assert 'class="detail-sortable"' not in zones
    assert "Add Media to" not in zones
    _assert_read_only_gallery(html)


def test_empty_hero_is_read_only_not_add_hero(tmp_path: Path) -> None:
    """A variant with no hero image still renders a read-only gallery."""
    product = _make_product(
        tmp_path,
        assets=[
            _media(tmp_path, "detail.jpg", asset_key="a-detail", sub_role="detail", sort_order=1),
        ],
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": [], "detail_asset_keys": ["a-detail"],
                }],
            }],
        }],
    )
    html = _render_html(tmp_path, product)
    zones = _zones_html(html)

    _assert_six_zone_page(html)
    assert "Add Hero" not in zones
    assert "Add Detail" not in zones
    assert 'type="file"' not in zones
    # 商品素材库 still lists the registered detail asset.
    assert "详情素材" in zones or "详情图" in zones


def test_empty_detail_has_no_inline_add_detail(tmp_path: Path) -> None:
    """Detail images are not added inline; detail-media is the management zone."""
    product = _make_product(
        tmp_path,
        assets=[
            _media(tmp_path, "hero.jpg", asset_key="a-hero", sub_role="hero", sort_order=1),
        ],
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": ["a-hero"], "detail_asset_keys": [],
                }],
            }],
        }],
    )
    html = _render_html(tmp_path, product)
    panels = _panels(html)
    zones = _zones_html(html)

    _assert_six_zone_page(html)
    assert "Add Hero" not in zones
    assert "Add Detail" not in zones
    assert 'type="file"' not in zones
    assert 'data-product-panel="detail-media"' in html
    assert "主图版本" in _strip_tags(panels["hero-versions"])


def test_hero_and_detail_media_have_independent_read_only_zones(
    tmp_path: Path,
) -> None:
    """Hero and detail media coexist but are managed through separate zones."""
    product = _standard_style_product(tmp_path)
    html = _render_html(tmp_path, product)
    zones = _zones_html(html)
    panels = _panels(html)

    _assert_six_zone_page(html)
    # No inline "Add Hero"/"Add Detail" CTAs on the read page.
    assert "Add Hero" not in zones
    assert "Add Detail" not in zones
    # Both management zones exist as entries with distinct responsibilities.
    assert "主图版本" in _strip_tags(panels["hero-versions"])
    assert "详情图管理" in _strip_tags(panels["detail-media"])
    _assert_read_only_gallery(html)


def test_media_xhr_behaviour_is_external_not_rendered_inline(tmp_path: Path) -> None:
    """The rendered read page carries no ``.media-xhr-form`` element.

    Media XHR interception is part of the external product_detail.js contract,
    not inline HTML that must appear on the product page.
    """
    product = _standard_style_product(tmp_path)
    html = _render_html(tmp_path, product)
    zones = _zones_html(html)

    _assert_six_zone_page(html)
    assert 'class="media-xhr-form"' not in zones
    assert 'auto-submit-replace' not in zones
    assert "requestSubmit()" not in zones

    # The behaviour contract lives in the external static asset.
    js = TestClient(create_app(AppConfig(workspace_dir=tmp_path))).get(
        "/static/product_detail.js"
    )
    assert js.status_code == 200
    for token in ("media-xhr-form", "auto-submit-replace", "handleMediaXhrSubmit"):
        assert token in js.text
    _assert_no_inline_behavior_js(html)


def test_detail_pointer_sort_lives_in_external_js(tmp_path: Path) -> None:
    """Detail drag-sort code is no longer inlined into the read page HTML.

    The pointer-sort implementation is provided by the external
    ``product_detail.js`` contract; the read page stays server-rendered and
    behaviour-free.
    """
    product = _standard_style_product(tmp_path)
    html = _render_html(tmp_path, product)
    zones = _zones_html(html)

    _assert_six_zone_page(html)
    for inline in (
        "function initDetailPointerSort",
        "function persistDetailOrder",
        "function pointerInsertIndex",
        "initDetailPointerSort",
        "setPointerCapture",
        "releasePointerCapture",
    ):
        assert inline not in zones

    js = TestClient(create_app(AppConfig(workspace_dir=tmp_path))).get(
        "/static/product_detail.js"
    )
    assert js.status_code == 200
    for token in (
        "initDetailPointerSort",
        "persistDetailOrder",
        "pointerInsertIndex",
        "setPointerCapture",
        "restoreDetailOrder",
    ):
        assert token in js.text
    _assert_no_inline_behavior_js(html)


def test_page_escapes_payloads_and_keeps_internal_fields_out_of_ordinary_zones(
    tmp_path: Path,
) -> None:
    """Escaping and field isolation hold on the current six-zone page.

    Injected markup in authored text is HTML-escaped, and the old per-variant
    data bindings / move controls (which used to render internal asset keys
    inline) are gone.
    """
    payload_title = '<img src=x onerror=alert(1)>'
    payload_attr = '<svg onload=alert(2)>'
    product = _standard_style_product(
        tmp_path,
        title=payload_title,
        attributes={"desc": {"value": payload_attr, "raw_value": payload_attr}},
    )
    html = _render_html(tmp_path, product)
    panels = _panels(html)

    _assert_six_zone_page(html)
    # Raw payloads never appear unescaped.
    assert payload_title not in html
    assert payload_attr not in html
    # Escaped forms are rendered in the identity/product-data/attributes zones.
    assert "&lt;img" in html
    assert "&lt;svg" in html

    # Old per-asset edit controls/data bindings are not rendered.
    zones = _zones_html(html)
    for legacy in (
        "data-product-key=",
        "data-style-key=",
        "data-variant-key=",
        "data-asset-key=",
        "Move detail up",
        "Move detail down",
        "btn-move",
        "moveDetail",
        "onclick=\"return moveDetail",
    ):
        assert legacy not in zones
    _assert_no_inline_behavior_js(html)
