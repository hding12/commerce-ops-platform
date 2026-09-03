"""Tests for the Task 10 product detail read model (identity / inventory / gallery).

These tests only use temporary workspaces and never touch the real
``workspace/state``, ``secrets`` or product media content.  They verify:

- uninitialized inventory reads return uninitialized semantics (``total=None``)
  with zero storage side effects (no inventory dir / SQLite / WAL / SHM / lock);
- initialized reads return canonical balances, totals, in-stock/out-of-stock
  counts and a recent-movements preview;
- read failures become a recoverable error view;
- management cover selection (explicit key, canonical fallback, role priority,
  registered+file-exists gate, Chinese placeholder);
- per-variant inventory thumbnails (active hero version first, then canonical
  hero / detail / size_chart, else Chinese placeholder);
- gallery cards with per-asset hero-version reference counts;
- field isolation (identity / gallery / inventory never expose product_key,
  asset_key, absolute paths or db paths; diagnostics may carry internals);
- the legacy summary / styles / texts / hero_versions contract stays intact;
- the product.json SHA256 never changes and routes_pages performs no SQL.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from core.inventory.models import InventoryError
from product_core_app.config import AppConfig
from product_core_app.main import create_app
from product_core_app.services.cache_service import BrowserCacheService
from product_core_app.services.inventory_read_model_service import (
    InventoryReadModelService,
)
from product_core_app.services.product_read_model_service import (
    build_product_read_model,
)

PRODUCT_KEY = "p1"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _url_builder(source_path: str) -> str:
    """Mimic the page's safe media URL assembly (encoded path, version query)."""
    return f"/api/media-file?path={quote(source_path, safe='')}&v=1"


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
    product_key: str = PRODUCT_KEY,
    product_type: str = "test",
    status: str = "active",
    title: str = "Producto de prueba",
    styles: list[dict] | None = None,
    assets: list[dict] | None = None,
    hero_version_sets: dict | None = None,
    management_cover_asset_key: str | None = None,
    extra: dict | None = None,
) -> dict:
    """Build a product dict with a matching catalog_structure and real files.

    ``styles`` mirrors ``catalog_model.styles``; sizes carry their own
    hero/detail/size_chart asset keys.
    """
    product = {
        "product_key": product_key,
        "product_type": product_type,
        "status": status,
        "localized_texts": {"title": {"es-CL": title}},
        "attributes": {"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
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
    if hero_version_sets is not None:
        product["hero_version_sets"] = hero_version_sets
    if management_cover_asset_key is not None:
        product["management_cover_asset_key"] = management_cover_asset_key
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
    """Two styles; style-1/negro has hero+detail+size_chart, style-2/rojo hero."""
    assets = [
        _media(tmp_path, "s1-negro-hero.jpg", asset_key="a-hero",
               sub_role="hero", sort_order=1),
        _media(tmp_path, "s1-negro-detail.jpg", asset_key="a-detail",
               sub_role="detail", sort_order=2),
        _media(tmp_path, "s1-negro-chart.jpg", asset_key="a-chart",
               sub_role="size_chart", sort_order=3),
        _media(tmp_path, "s2-rojo-hero.jpg", asset_key="b-hero",
               sub_role="hero", sort_order=1),
    ]
    styles = [
        {
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"},
                    "sort_order": 1,
                    "hero_asset_keys": ["a-hero"],
                    "detail_asset_keys": ["a-detail"],
                    "size_chart_asset_keys": ["a-chart"],
                }],
            }],
        },
        {
            "style_key": "style-2", "style_label": "Style 2", "sort_order": 2,
            "colors": [{
                "color_key": "rojo", "color_label": "Rojo", "sort_order": 1,
                "sizes": [{
                    "size_key": "rojo", "variant_key": "rojo",
                    "size_label": "Única", "axes": {"color": "Rojo"},
                    "sort_order": 1,
                    "hero_asset_keys": ["b-hero"],
                    "detail_asset_keys": [],
                    "size_chart_asset_keys": [],
                }],
            }],
        },
    ]
    overrides = {"styles": styles, "assets": assets}
    overrides.update(kwargs)
    return _make_product(tmp_path, **overrides)


def _make_app(tmp_path: Path, product: dict):
    product_dir = tmp_path / "state" / "products" / product["product_key"]
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "product.json").write_text(json.dumps(product), encoding="utf-8")
    return create_app(AppConfig(workspace_dir=tmp_path))


def _init_inventory(app, product_key: str = PRODUCT_KEY) -> None:
    report = app.state.inventory_service.reconcile(product_key, apply=True)
    assert not report.blocking


def _adjust(
    app,
    product_key: str = PRODUCT_KEY,
    style_key: str = "style-1",
    variant_key: str = "negro",
    delta: int = 1,
    idempotency_key: str = "idem-1",
    expected_revision: int = 1,
) -> None:
    result = app.state.inventory_service.adjust(
        product_key,
        style_key,
        variant_key,
        delta,
        "increase",
        "purchase_receipt",
        note="restock",
        actor="test-user",
        idempotency_key=idempotency_key,
        expected_revision=expected_revision,
    )
    assert result.movement.quantity_after == delta


def _asset_path(product: dict, asset_key: str) -> str:
    return next(
        asset["source_path"]
        for asset in product["media_assets"]
        if asset["asset_key"] == asset_key
    )


def _collect_keys(value, keys: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(key)
            _collect_keys(item, keys)
    elif isinstance(value, list):
        for item in value:
            _collect_keys(item, keys)


# ── Uninitialized semantics & zero side effects ───────────────────────────


def test_uninitialized_read_has_no_side_effects_and_uninitialized_semantics(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    inventory_dir = tmp_path / "state" / "inventory"
    client = TestClient(app)

    resp = client.get(f"/products/{PRODUCT_KEY}")
    assert resp.status_code == 200
    assert not inventory_dir.exists()
    for name in (
        "inventory.sqlite3",
        "inventory.sqlite3-wal",
        "inventory.sqlite3-shm",
        "inventory.lock",
    ):
        assert not (inventory_dir / name).exists()

    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    view = svc.build_inventory_view(product)
    assert not inventory_dir.exists()
    assert view["initialized"] is False
    assert view["status"] == "uninitialized"
    assert "尚未初始化" in view["status_message"]
    assert view["total"] is None
    assert view["revision"] is None
    assert view["updated_at"] is None
    assert view["in_stock_count"] is None
    assert view["out_of_stock_count"] is None
    assert view["balances"] == []
    assert view["recent_movements"] == []


def test_page_model_inventory_defaults_to_uninitialized_without_service(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    model = build_product_read_model(product, product_path="/tmp/product.json")
    inventory = model["inventory"]
    assert inventory["initialized"] is False
    assert inventory["status"] == "uninitialized"
    assert inventory["total"] is None


# ── Initialized aggregation ───────────────────────────────────────────────


def test_initialized_view_aggregates_canonical_balances_and_movements(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    _adjust(app, style_key="style-1", variant_key="negro", delta=5,
            idempotency_key="adj-1", expected_revision=1)
    _adjust(app, style_key="style-2", variant_key="rojo", delta=3,
            idempotency_key="adj-2", expected_revision=1)

    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    view = svc.build_inventory_view(product, media_url_builder=_url_builder)

    assert view["initialized"] is True
    assert view["status"] == "ready"
    assert view["total"] == 8
    assert view["in_stock_count"] == 2
    assert view["out_of_stock_count"] == 0
    assert view["revision"] == 2
    assert view["updated_at"] is not None

    balances = view["balances"]
    assert [b["style_key"] for b in balances] == ["style-1", "style-2"]
    assert balances[0]["variant_key"] == "negro"
    assert balances[0]["style_label"] == "Style 1"
    assert balances[0]["variant_label"] == "Negro · Única"
    assert balances[0]["on_hand"] == 5
    assert balances[0]["status"] == "active"
    assert balances[0]["revision"] == 2
    assert balances[1]["on_hand"] == 3

    # Recent movements preview: matches repository ordering, domain labels,
    # never exposes product_key.
    movements = view["recent_movements"]
    assert len(movements) == 2
    repo_items = app.state.inventory_repository.list_movements(PRODUCT_KEY)
    assert [m["movement_id"] for m in movements] == [
        item.movement_id for item in repo_items
    ]
    assert {m["variant_key"] for m in movements} == {"negro", "rojo"}
    assert {m["quantity_after"] for m in movements} == {5, 3}
    assert all(m["reason"] == "purchase_receipt" for m in movements)
    assert all(m["reason_label"] == "采购入库" for m in movements)
    assert all(m["direction"] == "increase" for m in movements)
    assert all("product_key" not in m for m in movements)
    assert "product_key" not in balances[0]


def test_initialized_view_counts_zero_stock_variants(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    _adjust(app, style_key="style-1", variant_key="negro", delta=5,
            idempotency_key="adj-1", expected_revision=1)

    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    view = svc.build_inventory_view(product)
    assert view["initialized"] is True
    assert view["total"] == 5
    assert view["in_stock_count"] == 1
    assert view["out_of_stock_count"] == 1


def test_initialized_zero_total_is_allowed(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    view = svc.build_inventory_view(product)
    assert view["initialized"] is True
    assert view["total"] == 0
    assert view["out_of_stock_count"] == 2


def test_inventory_read_error_returns_recoverable_error_view(
    monkeypatch, tmp_path: Path
) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )

    def _boom(*args, **kwargs):
        raise InventoryError("inventory_integrity_error", "模拟损坏")

    monkeypatch.setattr(app.state.inventory_repository, "list_balances", _boom)
    view = svc.build_inventory_view(product)
    assert view["initialized"] is None
    assert view["status"] == "error"
    assert view["code"] == "inventory_integrity_error"
    assert view["total"] is None
    assert view["balances"] == []
    assert view["recent_movements"] == []

    # The page must still render a recoverable error state (no exception).
    resp = TestClient(app).get(f"/products/{PRODUCT_KEY}")
    assert resp.status_code == 200


def test_inventory_error_when_is_initialized_raises(
    monkeypatch, tmp_path: Path
) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )

    def _boom(*args, **kwargs):
        raise InventoryError("inventory_integrity_error", "schema 损坏")

    monkeypatch.setattr(app.state.inventory_repository, "is_initialized", _boom)
    view = svc.build_inventory_view(product)
    assert view["status"] == "error"
    assert view["code"] == "inventory_integrity_error"
    assert view["total"] is None


# ── Management cover selection ────────────────────────────────────────────


def test_management_cover_uses_valid_explicit_key(tmp_path: Path) -> None:
    product = _standard_style_product(
        tmp_path,
        management_cover_asset_key="b-hero",
    )
    model = build_product_read_model(
        product,
        product_path="/tmp/product.json",
        media_url_builder=_url_builder,
    )
    cover = model["management_cover"]
    assert cover["available"] is True
    assert cover["status"] == "ready"
    assert cover["source"] == "explicit"
    assert cover["role"] == "hero"
    assert cover["role_label"] == "主图"
    assert cover["style_label"] == "Style 2"
    assert cover["variant_label"] == "Rojo · Única"
    assert cover["media_url"] == _url_builder(_asset_path(product, "b-hero"))
    assert cover["note"] == "仅后台识别"
    assert cover["backend_only"] is True

    cover_cards = [card for card in model["gallery"] if card["is_management_cover"]]
    assert len(cover_cards) == 1
    assert cover_cards[0]["role"] == "hero"
    assert cover_cards[0]["style_label"] == "Style 2"


def test_management_cover_fallback_uses_canonical_order_and_role_priority(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    model = build_product_read_model(
        product,
        product_path="",
        media_url_builder=_url_builder,
    )
    cover = model["management_cover"]
    assert cover["available"] is True
    assert cover["source"] == "fallback"
    assert cover["role"] == "hero"
    assert cover["style_label"] == "Style 1"
    assert cover["variant_label"] == "Negro · Única"
    assert cover["media_url"] == _url_builder(_asset_path(product, "a-hero"))


def test_management_cover_hero_wins_over_earlier_sort_order_detail(
    tmp_path: Path,
) -> None:
    hero = _media(tmp_path, "late-hero.jpg", asset_key="h1", sub_role="hero", sort_order=99)
    detail = _media(tmp_path, "early-detail.jpg", asset_key="d1", sub_role="detail", sort_order=1)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": ["h1"], "detail_asset_keys": ["d1"],
                    "size_chart_asset_keys": [],
                }],
            }],
        }],
        assets=[hero, detail],
    )
    cover = build_product_read_model(
        product, "", media_url_builder=_url_builder,
    )["management_cover"]
    assert cover["role"] == "hero"
    assert cover["media_url"] == _url_builder(_asset_path(product, "h1"))


def test_management_cover_picks_smallest_asset_sort_order_within_role(
    tmp_path: Path,
) -> None:
    hero_late = _media(tmp_path, "h-late.jpg", asset_key="h-late", sub_role="hero", sort_order=2)
    hero_early = _media(tmp_path, "h-early.jpg", asset_key="h-early",
                        sub_role="hero", sort_order=1)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": ["h-late", "h-early"],
                    "detail_asset_keys": [], "size_chart_asset_keys": [],
                }],
            }],
        }],
        assets=[hero_late, hero_early],
    )
    cover = build_product_read_model(
        product, "", media_url_builder=_url_builder,
    )["management_cover"]
    assert cover["media_url"] == _url_builder(_asset_path(product, "h-early"))


def test_management_cover_falls_back_for_unregistered_or_missing_explicit(
    tmp_path: Path,
) -> None:
    # Explicit key unregistered → fallback.
    product = _standard_style_product(tmp_path, management_cover_asset_key="ghost")
    cover = build_product_read_model(product, "")["management_cover"]
    assert cover["source"] == "fallback"
    assert cover["available"] is True

    # Explicit key registered but file missing → fallback.
    missing = {
        "asset_key": "gone",
        "sub_role": "hero",
        "source_path": str(tmp_path / "media" / "gone.jpg"),
    }
    product2 = _standard_style_product(
        tmp_path,
        assets=product["media_assets"] + [missing],
        management_cover_asset_key="gone",
    )
    cover2 = build_product_read_model(product2, "")["management_cover"]
    assert cover2["source"] == "fallback"
    assert cover2["available"] is True


def test_management_cover_canonical_other_before_listing_and_remaining(tmp_path: Path) -> None:
    # No hero/detail/size_chart anywhere; a variant-associated ``other`` asset
    # must win over listing-level and remaining registered assets.
    negro_other = _media(tmp_path, "n-other.png", asset_key="n-other",
                         sub_role="other", sort_order=1)
    negro_other["style_key"] = "style-1"
    negro_other["variant_key"] = "negro"
    listing = _media(tmp_path, "listing.png", asset_key="l-other",
                     sub_role="listing", sort_order=1)
    remaining = _media(tmp_path, "extra.png", asset_key="x-other",
                       sub_role="other", sort_order=9)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": [], "detail_asset_keys": [],
                    "size_chart_asset_keys": [],
                }],
            }],
        }],
        assets=[negro_other, listing, remaining],
    )
    product["catalog_structure"]["listing_level_asset_keys"] = ["l-other"]
    cover = build_product_read_model(
        product, "", media_url_builder=_url_builder,
    )["management_cover"]
    assert cover["available"] is True
    assert cover["role"] == "other"
    assert cover["style_label"] == "Style 1"
    assert cover["variant_label"] == "Negro · Única"
    assert cover["media_url"] == _url_builder(_asset_path(product, "n-other"))


def test_management_cover_listing_before_remaining_other(tmp_path: Path) -> None:
    # No canonical or variant-associated assets: listing-level asset is picked
    # before any remaining registered ``other`` asset.
    listing = _media(tmp_path, "listing.png", asset_key="l-other",
                     sub_role="listing", sort_order=1)
    remaining = _media(tmp_path, "extra.png", asset_key="x-other",
                       sub_role="other", sort_order=9)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": [], "detail_asset_keys": [],
                    "size_chart_asset_keys": [],
                }],
            }],
        }],
        assets=[listing, remaining],
    )
    product["catalog_structure"]["listing_level_asset_keys"] = ["l-other"]
    cover = build_product_read_model(
        product, "", media_url_builder=_url_builder,
    )["management_cover"]
    assert cover["available"] is True
    assert cover["role"] == "listing"
    assert cover["media_url"] == _url_builder(_asset_path(product, "l-other"))


def test_management_cover_falls_back_to_remaining_registered_asset(
    tmp_path: Path,
) -> None:
    # No canonical, variant-associated or listing assets: the remaining usable
    # registered asset becomes the cover.
    remaining = _media(tmp_path, "extra.png", asset_key="x-other",
                       sub_role="other", sort_order=5)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": [], "detail_asset_keys": [],
                    "size_chart_asset_keys": [],
                }],
            }],
        }],
        assets=[remaining],
    )
    cover = build_product_read_model(
        product, "", media_url_builder=_url_builder,
    )["management_cover"]
    assert cover["available"] is True
    assert cover["role"] == "other"
    assert cover["media_url"] == _url_builder(_asset_path(product, "x-other"))


def test_management_cover_placeholder_when_no_usable_asset(tmp_path: Path) -> None:
    missing_hero = {
        "asset_key": "a-missing",
        "sub_role": "hero",
        "source_path": str(tmp_path / "media" / "a-missing.jpg"),
    }
    directory_asset = {
        "asset_key": "a-dir",
        "sub_role": "hero",
        "source_path": str((tmp_path / "media" / "dir.png").resolve()),
    }
    (tmp_path / "media" / "dir.png").mkdir(parents=True)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": ["a-missing", "a-dir"],
                    "detail_asset_keys": [], "size_chart_asset_keys": [],
                }],
            }],
        }],
        assets=[missing_hero, directory_asset],
        management_cover_asset_key="a-missing",
    )
    cover = build_product_read_model(product, "")["management_cover"]
    assert cover["available"] is False
    assert cover["status"] == "placeholder"
    assert cover["status_message"] == "无可用封面素材"
    assert cover["source"] is None
    assert cover["role"] is None
    assert cover["media_url"] == ""
    assert cover["note"] == "仅后台识别"
    assert cover["backend_only"] is True


# ── Per-variant inventory thumbnails ──────────────────────────────────────


def test_variant_thumbnail_prefers_active_compatible_hero_version(
    tmp_path: Path,
) -> None:
    a_current = _media(tmp_path, "current.jpg", asset_key="a-current",
                       sub_role="hero", sort_order=1)
    a_stale = _media(tmp_path, "stale.jpg", asset_key="a-stale",
                     sub_role="hero", sort_order=2)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": ["a-current"],
                    "detail_asset_keys": [], "size_chart_asset_keys": [],
                }],
            }],
        }],
        assets=[a_current, a_stale],
        hero_version_sets={
            "schema_version": "1",
            "active_version_id": "hvs-active",
            "versions": [{
                "version_id": "hvs-active", "name": "Current", "status": "active",
                "created_at": "2026-07-07T00:00:00+00:00",
                "updated_at": "2026-07-07T00:00:00+00:00",
                "variant_assets": [{
                    "style_key": "style-1",
                    "variant_key": "negro",
                    "asset_key": "a-current",
                }],
            }],
        },
    )
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    view = svc.build_inventory_view(product, media_url_builder=_url_builder)
    thumbnail = view["balances"][0]["thumbnail"]
    assert thumbnail["status"] == "ready"
    assert thumbnail["role"] == "hero_version"
    assert thumbnail["role_label"] == "Hero 版本"
    assert thumbnail["media_url"] == _url_builder(_asset_path(product, "a-current"))


def test_variant_thumbnail_falls_back_when_active_version_incompatible(
    tmp_path: Path,
) -> None:
    # Active version maps to a-stale while catalog_model binds a-current:
    # binding mismatch makes the version sets invalid, so thumbnails fall back
    # to the canonical variant hero.
    a_current = _media(tmp_path, "current.jpg", asset_key="a-current",
                       sub_role="hero", sort_order=1)
    a_stale = _media(tmp_path, "stale.jpg", asset_key="a-stale",
                     sub_role="hero", sort_order=2)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [{
                "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                "sizes": [{
                    "size_key": "negro", "variant_key": "negro",
                    "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                    "hero_asset_keys": ["a-current"],
                    "detail_asset_keys": [], "size_chart_asset_keys": [],
                }],
            }],
        }],
        assets=[a_current, a_stale],
        hero_version_sets={
            "schema_version": "1",
            "active_version_id": "hvs-stale",
            "versions": [{
                "version_id": "hvs-stale", "name": "Stale", "status": "active",
                "created_at": "2026-07-07T00:00:00+00:00",
                "updated_at": "2026-07-07T00:00:00+00:00",
                "variant_assets": [{
                    "style_key": "style-1",
                    "variant_key": "negro",
                    "asset_key": "a-stale",
                }],
            }],
        },
    )
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    view = svc.build_inventory_view(product, media_url_builder=_url_builder)
    thumbnail = view["balances"][0]["thumbnail"]
    assert thumbnail["role"] == "hero"
    assert thumbnail["media_url"] == _url_builder(_asset_path(product, "a-current"))


def test_variant_thumbnail_role_cascade_and_placeholder(tmp_path: Path) -> None:
    detail = _media(tmp_path, "d.jpg", asset_key="d1", sub_role="detail", sort_order=1)
    chart = _media(tmp_path, "c.jpg", asset_key="c1", sub_role="size_chart", sort_order=1)
    missing_hero = {
        "asset_key": "h1",
        "sub_role": "hero",
        "source_path": str(tmp_path / "media" / "missing-hero.jpg"),
    }
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [
                {
                    "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                    "sizes": [{
                        "size_key": "negro", "variant_key": "negro",
                        "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                        "hero_asset_keys": ["h1"], "detail_asset_keys": ["d1"],
                        "size_chart_asset_keys": [],
                    }],
                },
                {
                    "color_key": "rojo", "color_label": "Rojo", "sort_order": 2,
                    "sizes": [{
                        "size_key": "rojo", "variant_key": "rojo",
                        "size_label": "Única", "axes": {"color": "Rojo"}, "sort_order": 1,
                        "hero_asset_keys": [], "detail_asset_keys": [],
                        "size_chart_asset_keys": ["c1"],
                    }],
                },
                {
                    "color_key": "azul", "color_label": "Azul", "sort_order": 3,
                    "sizes": [{
                        "size_key": "azul", "variant_key": "azul",
                        "size_label": "Única", "axes": {"color": "Azul"}, "sort_order": 1,
                        "hero_asset_keys": [], "detail_asset_keys": [],
                        "size_chart_asset_keys": [],
                    }],
                },
            ],
        }],
        assets=[detail, chart, missing_hero],
    )
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    view = svc.build_inventory_view(product, media_url_builder=_url_builder)
    thumbnails = {b["variant_key"]: b["thumbnail"] for b in view["balances"]}
    assert thumbnails["negro"]["role"] == "detail"
    assert thumbnails["negro"]["media_url"] == _url_builder(_asset_path(product, "d1"))
    assert thumbnails["rojo"]["role"] == "size_chart"
    assert thumbnails["rojo"]["media_url"] == _url_builder(_asset_path(product, "c1"))
    placeholder = thumbnails["azul"]
    assert placeholder["status"] == "placeholder"
    assert placeholder["status_message"] == "暂无缩略图"
    assert placeholder["role"] is None
    assert placeholder["media_url"] == ""


# ── Gallery & hero-version reference counts ───────────────────────────────


def test_variant_thumbnail_uses_exact_canonical_other_asset_not_other_variant(
    tmp_path: Path,
) -> None:
    # Variants have no hero/detail/size_chart.  Each variant's thumbnail must
    # use the ``other`` asset explicitly associated with its canonical
    # (style_key, variant_key), never another variant's asset.
    negro_other = _media(tmp_path, "negro-other.png", asset_key="n-other",
                         sub_role="other", sort_order=1)
    rojo_other = _media(tmp_path, "rojo-other.png", asset_key="r-other",
                        sub_role="other", sort_order=1)
    azul_other = _media(tmp_path, "azul-other.png", asset_key="z-other",
                        sub_role="other", sort_order=1)
    for asset, sk, vk in ((negro_other, "style-1", "negro"),
                          (rojo_other, "style-1", "rojo"),
                          (azul_other, "style-1", "azul")):
        asset["style_key"] = sk
        asset["variant_key"] = vk
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [
                {
                    "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                    "sizes": [{
                        "size_key": "negro", "variant_key": "negro",
                        "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                        "hero_asset_keys": [], "detail_asset_keys": [],
                        "size_chart_asset_keys": [],
                    }],
                },
                {
                    "color_key": "rojo", "color_label": "Rojo", "sort_order": 2,
                    "sizes": [{
                        "size_key": "rojo", "variant_key": "rojo",
                        "size_label": "Única", "axes": {"color": "Rojo"}, "sort_order": 1,
                        "hero_asset_keys": [], "detail_asset_keys": [],
                        "size_chart_asset_keys": [],
                    }],
                },
            ],
        }],
        assets=[negro_other, rojo_other, azul_other],
    )
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    view = svc.build_inventory_view(product, media_url_builder=_url_builder)
    thumbnails = {b["variant_key"]: b["thumbnail"] for b in view["balances"]}
    assert thumbnails["negro"]["status"] == "ready"
    assert thumbnails["negro"]["role"] == "other"
    assert thumbnails["negro"]["media_url"] == _url_builder(
        _asset_path(product, "n-other")
    )
    assert thumbnails["rojo"]["role"] == "other"
    assert thumbnails["rojo"]["media_url"] == _url_builder(
        _asset_path(product, "r-other")
    )
    # azul is not a canonical variant, so its asset must never be reused.
    azul_url = _url_builder(_asset_path(product, "z-other"))
    assert thumbnails["negro"]["media_url"] != azul_url
    assert thumbnails["rojo"]["media_url"] != azul_url


def test_gallery_counts_hero_version_refs_including_historical(
    tmp_path: Path,
) -> None:
    a_current = _media(tmp_path, "a-current.jpg", asset_key="a-current",
                       sub_role="hero", sort_order=1)
    b_current = _media(tmp_path, "b-current.jpg", asset_key="b-current",
                       sub_role="hero", sort_order=1)
    a_stale = _media(tmp_path, "a-stale.jpg", asset_key="a-stale",
                     sub_role="hero", sort_order=1)
    product = _make_product(
        tmp_path,
        styles=[{
            "style_key": "style-1", "style_label": "Style 1", "sort_order": 1,
            "colors": [
                {
                    "color_key": "negro", "color_label": "Negro", "sort_order": 1,
                    "sizes": [{
                        "size_key": "negro", "variant_key": "negro",
                        "size_label": "Única", "axes": {"color": "Negro"}, "sort_order": 1,
                        "hero_asset_keys": ["a-current"],
                        "detail_asset_keys": [], "size_chart_asset_keys": [],
                    }],
                },
                {
                    "color_key": "rojo", "color_label": "Rojo", "sort_order": 2,
                    "sizes": [{
                        "size_key": "rojo", "variant_key": "rojo",
                        "size_label": "Única", "axes": {"color": "Rojo"}, "sort_order": 1,
                        "hero_asset_keys": ["b-current"],
                        "detail_asset_keys": [], "size_chart_asset_keys": [],
                    }],
                },
            ],
        }],
        assets=[a_current, b_current, a_stale],
        hero_version_sets={
            "schema_version": "1",
            "active_version_id": "hvs-active",
            "versions": [
                {
                    "version_id": "hvs-active", "name": "Current", "status": "active",
                    "created_at": "2026-07-07T00:00:00+00:00",
                    "updated_at": "2026-07-07T00:00:00+00:00",
                    "variant_assets": [
                        {"style_key": "style-1", "variant_key": "negro", "asset_key": "a-current"},
                        {"style_key": "style-1", "variant_key": "rojo", "asset_key": "b-current"},
                    ],
                },
                {
                    "version_id": "hvs-old", "name": "Before blue", "status": "inactive",
                    "created_at": "2026-07-06T00:00:00+00:00",
                    "updated_at": "2026-07-06T00:00:00+00:00",
                    "variant_assets": [
                        {"style_key": "style-1", "variant_key": "negro", "asset_key": "a-stale"},
                    ],
                },
            ],
        },
    )
    before = deepcopy(product)
    model = build_product_read_model(product, "", media_url_builder=_url_builder)

    # Counting must never mutate the product.
    assert product == before

    gallery = model["gallery"]
    by_asset = {card["media_url"]: card for card in gallery}
    a_current_card = by_asset[_url_builder(_asset_path(product, "a-current"))]
    b_current_card = by_asset[_url_builder(_asset_path(product, "b-current"))]
    a_stale_card = by_asset[_url_builder(_asset_path(product, "a-stale"))]
    assert a_current_card["hero_version_refs"] == 1
    assert b_current_card["hero_version_refs"] == 1
    # Historical version references are counted too.
    assert a_stale_card["hero_version_refs"] == 1
    assert a_stale_card["role"] == "hero"
    assert a_current_card["role"] == "hero"
    assert a_current_card["style_label"] == "Style 1"
    assert a_current_card["variant_label"] == "Negro · Única"

    # One card per registered asset, deterministic ids.
    assert len(gallery) == 3
    assert [card["id"] for card in gallery] == ["gallery-0", "gallery-1", "gallery-2"]

    # Legacy hero_versions view regression: active compatible, historical not.
    versions = {
        version["version_id"]: version
        for version in model["hero_versions"]["versions"]
    }
    assert model["hero_versions"]["valid"] is True
    assert model["hero_versions"]["active_version_id"] == "hvs-active"
    assert versions["hvs-active"]["compatible_with_current"] is True
    assert versions["hvs-old"]["compatible_with_current"] is False


def test_gallery_orders_cards_by_canonical_order_and_roles(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    model = build_product_read_model(
        product, "", media_url_builder=_url_builder,
    )
    gallery = model["gallery"]
    expected_order = ["a-hero", "a-detail", "a-chart", "b-hero"]
    assert [card["media_url"] for card in gallery] == [
        _url_builder(_asset_path(product, key)) for key in expected_order
    ]
    assert [card["role"] for card in gallery] == [
        "hero", "detail", "size_chart", "hero",
    ]
    assert [card["id"] for card in gallery] == [
        "gallery-0", "gallery-1", "gallery-2", "gallery-3",
    ]


# ── Identity ──────────────────────────────────────────────────────────────


def test_identity_exposes_title_status_type_and_counts(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    model = build_product_read_model(product, "/tmp/product.json")
    identity = model["identity"]
    assert identity["title"] == "Producto de prueba"
    assert identity["status"] == "active"
    assert identity["product_type"] == "test"
    assert identity["style_count"] == 2
    assert identity["canonical_variant_count"] == 2
    assert identity["media_count"] == 4
    assert identity["inventory_total"] is None
    assert identity["inventory_initialized"] is False
    assert identity["inventory_status"] == "uninitialized"


def test_identity_media_count_counts_registered_assets_not_only_bound(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    # Add a registered ``other`` asset that is not bound to any canonical
    # variant: identity must count it, while the legacy summary keeps counting
    # only variant-bound assets.
    extra = _media(tmp_path, "extra.png", asset_key="x-extra",
                   sub_role="other", sort_order=1)
    product["media_assets"] = product["media_assets"] + [extra]
    model = build_product_read_model(product, "")
    assert model["identity"]["media_count"] == 5
    assert model["summary"]["media_count"] == 4


def test_identity_reflects_initialized_inventory_total(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    _adjust(app, style_key="style-1", variant_key="negro", delta=7,
            idempotency_key="adj-1", expected_revision=1)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    model = build_product_read_model(
        product,
        "/tmp/product.json",
        inventory_service=svc,
        media_url_builder=_url_builder,
    )
    identity = model["identity"]
    assert identity["inventory_total"] == 7
    assert identity["inventory_initialized"] is True
    assert identity["inventory_status"] == "ready"
    assert model["inventory"]["total"] == 7


# ── Field isolation ───────────────────────────────────────────────────────


def test_identity_gallery_inventory_never_expose_internal_fields(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    _adjust(app, style_key="style-1", variant_key="negro", delta=5,
            idempotency_key="adj-1", expected_revision=1)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    model = build_product_read_model(
        product,
        product_path="/abs/workspace/state/products/p1/product.json",
        inventory_service=svc,
        media_url_builder=_url_builder,
    )

    forbidden_keys = {
        "product_key", "asset_key", "source_path", "inventory_db_path", "db_path",
    }
    for section in ("identity", "inventory", "gallery"):
        keys: set[str] = set()
        _collect_keys(model[section], keys)
        assert keys.isdisjoint(forbidden_keys), (
            f"{section} leaks internal keys: {keys & forbidden_keys}"
        )
        serialized = json.dumps(model[section], ensure_ascii=False)
        assert str(tmp_path) not in serialized
        assert "inventory.sqlite3" not in serialized
        assert "state/inventory" not in serialized

    # Diagnostics may keep internal identification for operators.
    assert model["diagnostics"]["source_refs"]["product_path"] == (
        "/abs/workspace/state/products/p1/product.json"
    )
    assert "product_key" in model  # legacy top-level contract is preserved


# ── Legacy contract & read-only guarantees ────────────────────────────────


def test_legacy_summary_styles_texts_and_hero_versions_preserved(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    model = build_product_read_model(product, "/tmp/product.json")
    assert model["product_key"] == "p1"
    assert model["summary"]["primary_title"] == "Producto de prueba"
    assert model["summary"]["style_count"] == 2
    assert model["summary"]["variant_count"] == 2
    assert model["summary"]["media_count"] == 4
    assert model["styles"][0]["variants"][0]["hero_assets"][0]["asset_key"] == "a-hero"
    assert model["texts"]["title"]["es-CL"] == "Producto de prueba"
    assert model["attributes"]["main_material"]["value"] == "acrylic"
    assert model["hero_versions"]["valid"] is True
    assert model["detail_content"] == {}
    assert model["diagnostics"]["title_debug"] is None


def test_product_json_sha256_unchanged_by_page_render(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    product_json = tmp_path / "state" / "products" / "p1" / "product.json"
    before = _sha256(product_json)
    resp = TestClient(app).get(f"/products/{PRODUCT_KEY}")
    assert resp.status_code == 200
    assert _sha256(product_json) == before


def test_read_model_does_not_mutate_product_dict(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    before = deepcopy(product)
    build_product_read_model(product, "", media_url_builder=_url_builder)
    assert product == before


def test_read_model_bypasses_cache_with_request_specific_media_url_builder(
    tmp_path: Path,
) -> None:
    product = _standard_style_product(tmp_path)
    cache = BrowserCacheService(AppConfig(workspace_dir=tmp_path))
    # Warm cache without a media URL builder (gallery URLs are empty).
    build_product_read_model(
        product, "/tmp/product.json",
        cache=cache, product_key=PRODUCT_KEY, source_mtime=1.0,
    )
    cached = cache.read_product_read_model(PRODUCT_KEY, 1.0)
    assert cached is not None
    assert cached["gallery"][0]["media_url"] == ""
    # A request-specific media_url_builder must bypass the stale cache.
    model = build_product_read_model(
        product, "/tmp/product.json",
        cache=cache, product_key=PRODUCT_KEY, source_mtime=1.0,
        media_url_builder=_url_builder,
    )
    assert model["gallery"][0]["media_url"] == _url_builder(
        _asset_path(product, "a-hero")
    )
    assert model["management_cover"]["media_url"] != ""


def test_read_model_bypasses_cache_with_inventory_service(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    _adjust(app, style_key="style-1", variant_key="negro", delta=5,
            idempotency_key="idem-1", expected_revision=1)
    cache = BrowserCacheService(AppConfig(workspace_dir=tmp_path))
    # Warm cache without inventory service → cached inventory is uninitialized.
    build_product_read_model(
        product, "/tmp/product.json",
        cache=cache, product_key=PRODUCT_KEY, source_mtime=1.0,
    )
    cached = cache.read_product_read_model(PRODUCT_KEY, 1.0)
    assert cached["inventory"]["initialized"] is False
    # A live inventory service must bypass the stale cache.
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    model = build_product_read_model(
        product, "/tmp/product.json",
        cache=cache, product_key=PRODUCT_KEY, source_mtime=1.0,
        inventory_service=svc, media_url_builder=_url_builder,
    )
    assert model["inventory"]["initialized"] is True
    assert model["inventory"]["total"] == 5
    assert model["identity"]["inventory_total"] == 5


class _CacheSpy:
    """Records cache read/write calls; optionally serves a canned hit.

    Used to prove dynamic builds (``inventory_service`` / ``media_url_builder``
    present) never read nor write the static read-model cache, while pure
    legacy static builds preserve the original read/write behaviour.
    """

    def __init__(self, hit: dict | None = None) -> None:
        self.read_count = 0
        self.write_count = 0
        self.hit = hit

    def read_product_read_model(self, product_key, source_mtime):
        self.read_count += 1
        return deepcopy(self.hit)

    def write_product_read_model(self, product_key, result, source_mtime):
        self.write_count += 1


# ── Cache bypass regression (dynamic vs pure legacy static builds) ────────


def test_dynamic_build_never_reads_or_writes_cache(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    _init_inventory(app)
    _adjust(app, style_key="style-1", variant_key="negro", delta=5,
            idempotency_key="idem-1", expected_revision=1)
    svc = InventoryReadModelService(
        app.state.inventory_repository,
        app.state.inventory_service,
    )
    # A canned hit that would poison gallery / inventory if it were served.
    spy = _CacheSpy(hit={
        "inventory": {"initialized": False, "total": None},
        "gallery": [{"media_url": "stale"}],
        "management_cover": {"media_url": "stale"},
    })
    model = build_product_read_model(
        product, "/tmp/product.json",
        cache=spy, product_key=PRODUCT_KEY, source_mtime=1.0,
        inventory_service=svc, media_url_builder=_url_builder,
    )
    assert spy.read_count == 0
    assert spy.write_count == 0
    # Fresh dynamic data wins, never the canned stale cache.
    assert model["inventory"]["initialized"] is True
    assert model["inventory"]["total"] == 5
    assert model["gallery"][0]["media_url"] == _url_builder(
        _asset_path(product, "a-hero")
    )


def test_legacy_static_cache_miss_reads_then_writes_once(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    spy = _CacheSpy()
    build_product_read_model(
        product, "/tmp/product.json",
        cache=spy, product_key=PRODUCT_KEY, source_mtime=1.0,
    )
    assert spy.read_count == 1
    assert spy.write_count == 1


def test_legacy_static_cache_hit_reads_without_writing(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    spy = _CacheSpy(hit={})
    build_product_read_model(
        product, "/tmp/product.json",
        cache=spy, product_key=PRODUCT_KEY, source_mtime=1.0,
    )
    assert spy.read_count == 1
    assert spy.write_count == 0


def test_routes_pages_only_assembles_model_and_urls_without_sqlite(
    tmp_path: Path,
) -> None:
    from product_core_app.web import routes_pages

    source = Path(routes_pages.__file__).resolve().read_text(encoding="utf-8")
    for forbidden in (
        "sqlite3.connect",
        "import sqlite3",
        "CREATE TABLE",
        "INSERT INTO",
        "UPDATE inventory",
        "DELETE FROM",
        ".initialize(",
        ".reconcile(",
        ".adjust(",
    ):
        assert forbidden not in source
    assert "InventoryReadModelService" in source
    assert "app.state.inventory_repository" in source
    assert "app.state.inventory_service" in source
    assert "media_url_builder" in source


def test_page_renders_hero_and_safe_media_urls(tmp_path: Path) -> None:
    product = _standard_style_product(tmp_path)
    app = _make_app(tmp_path, product)
    resp = TestClient(app).get(f"/products/{PRODUCT_KEY}")
    assert resp.status_code == 200
    hero_path = _asset_path(product, "a-hero")
    # The page renders the URL inside an HTML attribute, so jinja autoescape
    # turns the ``&`` query separator into ``&amp;``; assert against that
    # escaped contract.
    expected_url = (
        f"/api/media-file?path={quote(hero_path, safe='')}"
        f"&amp;v={Path(hero_path).stat().st_mtime_ns}"
    )
    assert expected_url in resp.text
