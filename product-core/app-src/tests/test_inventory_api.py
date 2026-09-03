"""API tests for the inventory routes (Task 9).

These tests only use temporary workspaces and never touch the real
``workspace/state`` or ``secrets``. They verify:

- create_app wires isolated, shared inventory repositories/services per workspace
  without creating any inventory storage at startup.
- Uninitialized summary/movements reads return ``initialized=false`` and never
  create the inventory directory, DB, WAL, SHM or lock.
- summary aggregates only canonical active balances.
- movements validate limit/offset/UTC from/to and keep repository ordering.
- POST adjustments accept only JSON objects, validate booleans, and map stable
  error codes/messages/details to the approved HTTP statuses.
- existing media/catalog/page APIs still work alongside the inventory routes.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.inventory.models import InventoryBalance
from core.inventory.service import InventoryService
from product_core_app.config import AppConfig
from product_core_app.main import create_app
from product_core_app.api import routes_inventory
from product_core_app.api import routes_media
from runtime.inventory_repository import InventoryRepository

PRODUCT_KEY = "p1"


def _write_product(tmp_path: Path, product_key: str = PRODUCT_KEY, extra=None) -> None:
    product_dir = tmp_path / "state" / "products" / product_key
    product_dir.mkdir(parents=True, exist_ok=True)
    product = {
        "product_key": product_key,
        "product_type": "test",
        "status": "active",
        "localized_texts": {"title": {"es-CL": "Producto de prueba"}},
        "media_assets": [],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "test",
            "product_key": product_key,
            "axes_order": ["color"],
            "listing_assets": {},
            "styles": [
                {
                    "style_key": "style-1",
                    "style_label": "Style 1",
                    "colors": [{
                        "color_key": "negro",
                        "color_label": "Negro",
                        "sizes": [{
                            "size_key": "negro",
                            "variant_key": "negro",
                            "axes": {"color": "Negro"},
                        }],
                    }],
                },
                {
                    "style_key": "style-2",
                    "style_label": "Style 2",
                    "colors": [{
                        "color_key": "rojo",
                        "color_label": "Rojo",
                        "sizes": [{
                            "size_key": "rojo",
                            "variant_key": "rojo",
                            "axes": {"color": "Rojo"},
                        }],
                    }],
                },
            ],
        },
        "catalog_structure": {
            "schema_version": "1",
            "mapping_status": "ready",
            "category_key": "test",
            "product_key": product_key,
            "styles": [
                {
                    "style_key": "style-1",
                    "style_label": "Style 1",
                    "sort_order": 1,
                    "variants": [{
                        "variant_key": "negro",
                        "variant_label": "Negro",
                        "hero_asset_keys": [],
                        "detail_asset_keys": [],
                        "sort_order": 1,
                    }],
                },
                {
                    "style_key": "style-2",
                    "style_label": "Style 2",
                    "sort_order": 2,
                    "variants": [{
                        "variant_key": "rojo",
                        "variant_label": "Rojo",
                        "hero_asset_keys": [],
                        "detail_asset_keys": [],
                        "sort_order": 1,
                    }],
                },
            ],
            "listing_level_asset_keys": [],
        },
    }
    if extra:
        product.update(extra)
    (product_dir / "product.json").write_text(json.dumps(product), encoding="utf-8")


def _make_app(tmp_path: Path, product_key: str = PRODUCT_KEY, extra=None):
    _write_product(tmp_path, product_key, extra=extra)
    return create_app(AppConfig(workspace_dir=tmp_path))


def _inventory_paths(tmp_path: Path) -> dict[str, Path]:
    inventory_dir = tmp_path / "state" / "inventory"
    return {
        "dir": inventory_dir,
        "db": inventory_dir / "inventory.sqlite3",
        "wal": inventory_dir / "inventory.sqlite3-wal",
        "shm": inventory_dir / "inventory.sqlite3-shm",
        "lock": inventory_dir / "inventory.lock",
    }


def _init_inventory(app) -> None:
    """Create canonical balances via the service reconcile (apply)."""
    report = app.state.inventory_service.reconcile(PRODUCT_KEY, apply=True)
    assert not report.blocking


def _adj_body(**overrides) -> dict:
    body = {
        "style_key": "style-1",
        "variant_key": "negro",
        "delta": 5,
        "direction": "increase",
        "reason": "purchase_receipt",
        "actor": "test-user",
        "idempotency_key": "idem-1",
        "expected_revision": 1,
        "note": "restock",
    }
    body.update(overrides)
    return body


# ── Wiring & storage side-effects ─────────────────────────────────────────


def test_create_app_wires_isolated_inventory_repositories(tmp_path: Path) -> None:
    left = _make_app(tmp_path / "left")
    right = _make_app(tmp_path / "right")

    assert isinstance(left.state.inventory_repository, InventoryRepository)
    assert isinstance(left.state.inventory_service, InventoryService)
    assert left.state.inventory_repository is not right.state.inventory_repository
    assert left.state.inventory_service is not right.state.inventory_service
    # Repositories are shared with the app-scoped catalog.
    assert left.state.inventory_service.catalog_repository is left.state.catalog_repository
    assert left.state.inventory_service.inventory_repository is left.state.inventory_repository
    assert (
        left.state.inventory_repository.db_path
        != right.state.inventory_repository.db_path
    )


def test_startup_and_uninitialized_reads_never_create_storage(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    client = TestClient(app)
    paths = _inventory_paths(tmp_path)

    assert client.get("/healthz").status_code == 200
    for path in paths.values():
        assert not path.exists()

    assert client.get(f"/api/products/{PRODUCT_KEY}/inventory/summary").status_code == 200
    assert (
        client.get(f"/api/products/{PRODUCT_KEY}/inventory/movements").status_code
        == 200
    )
    for path in paths.values():
        assert not path.exists()


def test_summary_uninitialized_returns_false(tmp_path: Path) -> None:
    client = TestClient(_make_app(tmp_path))
    resp = client.get(f"/api/products/{PRODUCT_KEY}/inventory/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert body["initialized"] is False
    assert body["total"] == 0
    assert body["variants"] == []
    assert body["revision"] is None
    assert body["updated_at"] is None


def test_movements_uninitialized_returns_false_and_empty(tmp_path: Path) -> None:
    client = TestClient(_make_app(tmp_path))
    resp = client.get(f"/api/products/{PRODUCT_KEY}/inventory/movements")
    assert resp.status_code == 200
    body = resp.json()
    assert body["initialized"] is False
    assert body["items"] == []


def test_movements_unknown_product_404_in_both_states(tmp_path: Path) -> None:
    # Uninitialized: unknown product must 404 and never create inventory storage.
    client = TestClient(_make_app(tmp_path))
    uninit = client.get("/api/products/ghost/inventory/movements")
    assert uninit.status_code == 404
    assert uninit.json()["detail"]["code"] == "unknown_product"
    for path in _inventory_paths(tmp_path).values():
        assert not path.exists()

    # Initialized: unknown product still 404 before consulting the DB.
    app = _make_app(tmp_path)
    _init_inventory(app)
    initialized = TestClient(app).get("/api/products/ghost/inventory/movements")
    assert initialized.status_code == 404
    assert initialized.json()["detail"]["code"] == "unknown_product"


# ── Summary ───────────────────────────────────────────────────────────────


def test_summary_initialized_returns_canonical_active_balances(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)

    resp = client.get(f"/api/products/{PRODUCT_KEY}/inventory/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert body["initialized"] is True
    assert body["total"] == 0
    assert len(body["variants"]) == 2
    assert body["revision"] == 1
    assert body["updated_at"] is not None
    for variant in body["variants"]:
        assert variant["on_hand"] == 0
        assert variant["status"] == "active"
        assert variant["revision"] == 1


def test_summary_reflects_adjustments_and_ignores_legacy_inventory_field(
    tmp_path: Path,
) -> None:
    # Stale "inventory" JSON field must never feed the summary total.
    app = _make_app(tmp_path, extra={"inventory": {"on_hand": 9999}})
    _init_inventory(app)
    client = TestClient(app)

    r = client.post(
        f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
        json=_adj_body(delta=7),
    )
    assert r.status_code == 200

    body = client.get(f"/api/products/{PRODUCT_KEY}/inventory/summary").json()
    assert body["initialized"] is True
    assert body["total"] == 7
    negro = next(
        v for v in body["variants"] if v["style_key"] == "style-1"
    )
    assert negro["on_hand"] == 7
    assert negro["revision"] == 2
    rojo = next(
        v for v in body["variants"] if v["style_key"] == "style-2"
    )
    assert rojo["on_hand"] == 0
    assert rojo["revision"] == 1
    assert body["revision"] == 2


def test_summary_excludes_non_canonical_active_balances(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    repository = app.state.inventory_repository
    with repository.write_transaction(initialize=True) as connection:
        repository.insert_balance(
            connection,
            InventoryBalance(
                product_key=PRODUCT_KEY,
                style_key="orphan",
                variant_key="x",
                on_hand=77,
                status="active",
                archived_at=None,
                revision=1,
                updated_at="2026-01-01T00:00:00Z",
            ),
        )

    body = TestClient(app).get(
        f"/api/products/{PRODUCT_KEY}/inventory/summary"
    ).json()
    assert body["initialized"] is True
    assert body["total"] == 0
    assert len(body["variants"]) == 2


# ── Movements ─────────────────────────────────────────────────────────────


def test_movements_return_repository_ordering_and_pagination(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)

    for index in range(5):
        resp = client.post(
            f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
            json=_adj_body(delta=1, idempotency_key=f"idem-{index}",
                           expected_revision=1 + index),
        )
        assert resp.status_code == 200

    all_items = client.get(
        f"/api/products/{PRODUCT_KEY}/inventory/movements"
    ).json()
    assert all_items["initialized"] is True
    assert len(all_items["items"]) == 5

    repo_items = app.state.inventory_repository.list_movements(PRODUCT_KEY)
    assert [item["movement_id"] for item in all_items["items"]] == [
        movement.movement_id for movement in repo_items
    ]

    limited = client.get(
        f"/api/products/{PRODUCT_KEY}/inventory/movements?limit=2"
    ).json()
    assert len(limited["items"]) == 2
    assert limited["items"][0]["movement_id"] == all_items["items"][0]["movement_id"]

    paginated = client.get(
        f"/api/products/{PRODUCT_KEY}/inventory/movements?offset=2&limit=2"
    ).json()
    assert [item["movement_id"] for item in paginated["items"]] == [
        item["movement_id"] for item in all_items["items"][2:4]
    ]


def test_movements_filter_by_style_key(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)

    # style-1/negro is adjusted twice so its revision advances 1 -> 2.
    for style_key, variant_key, idem, expected_revision in (
        ("style-1", "negro", "a", 1),
        ("style-2", "rojo", "b", 1),
        ("style-1", "negro", "c", 2),
    ):
        resp = client.post(
            f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
            json=_adj_body(style_key=style_key, variant_key=variant_key,
                           idempotency_key=f"idem-{idem}",
                           expected_revision=expected_revision),
        )
        assert resp.status_code == 200

    body = client.get(
        f"/api/products/{PRODUCT_KEY}/inventory/movements?style_key=style-1"
    ).json()
    assert body["initialized"] is True
    assert len(body["items"]) == 2
    assert all(item["style_key"] == "style-1" for item in body["items"])


def test_movements_validate_limit_offset_and_utc(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)
    base = f"/api/products/{PRODUCT_KEY}/inventory/movements"

    assert client.get(f"{base}?limit=0").status_code == 422
    assert client.get(f"{base}?limit=201").status_code == 422
    assert client.get(f"{base}?limit=abc").status_code == 422
    assert client.get(f"{base}?offset=-1").status_code == 422
    assert client.get(f"{base}?offset=x").status_code == 422
    # Naive (non-UTC) from/to must be rejected.
    assert client.get(f"{base}?from=2026-01-01T00:00:00").status_code == 422
    assert client.get(f"{base}?to=2026-01-01T00:00:00").status_code == 422
    # Valid UTC bounds are accepted.
    assert client.get(f"{base}?from=2026-01-01T00:00:00Z").status_code == 200
    assert client.get(f"{base}?to=2026-01-01T00:00:00Z").status_code == 200
    # A literal ``+`` in a URL query is decoded as a space by the server, so a
    # valid ``+00:00`` offset must be sent through params (properly %2B-encoded)
    # rather than an unencoded ``+`` in the path string.
    assert client.get(
        base, params={"from": "2026-01-01T00:00:00+00:00"}
    ).status_code == 200


# ── Adjustments ───────────────────────────────────────────────────────────


def test_adjust_returns_full_result_fields(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)

    resp = client.post(
        f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
        json=_adj_body(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["movement_id"]
    assert body["quantity_before"] == 0
    assert body["quantity_after"] == 5
    assert body["revision"] == 2
    assert body["replayed"] is False
    assert body["style_key"] == "style-1"
    assert body["variant_key"] == "negro"
    assert body["note"] == "restock"


def test_adjust_idempotent_replay_and_conflict(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)

    first = client.post(
        f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
        json=_adj_body(),
    )
    assert first.status_code == 200
    assert first.json()["replayed"] is False

    # Replay with identical payload returns the same result, replayed=True.
    replay = client.post(
        f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
        json=_adj_body(),
    )
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    assert replay.json()["movement_id"] == first.json()["movement_id"]
    assert replay.json()["revision"] == 2

    # Same idempotency key with a different delta must conflict.
    conflict = client.post(
        f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
        json=_adj_body(delta=9),
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "idempotency_conflict"


def test_adjust_requires_json_object_and_content_type(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)
    url = f"/api/products/{PRODUCT_KEY}/inventory/adjustments"

    text = client.post(
        url, content="plain", headers={"Content-Type": "text/plain"}
    )
    assert text.status_code == 422
    assert text.json()["detail"]["code"] == "invalid_request"

    not_json = client.post(
        url, content="{not json", headers={"Content-Type": "application/json"}
    )
    assert not_json.status_code == 422

    list_body = client.post(
        url, content=json.dumps([1, 2, 3]),
        headers={"Content-Type": "application/json"},
    )
    assert list_body.status_code == 422
    assert list_body.json()["detail"]["code"] == "invalid_request"


def test_adjust_content_type_accepts_charset_and_rejects_lookalikes(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)
    url = f"/api/products/{PRODUCT_KEY}/inventory/adjustments"
    body = json.dumps(_adj_body())

    # Charset/parameters after ``;`` are accepted.
    ok = client.post(
        url,
        content=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    assert ok.status_code == 200

    # Similar-but-not-identical media types must be rejected as invalid_request.
    for media_type in ("application/json-patch+json", "application/jsonfoo"):
        resp = client.post(
            url,
            content=body,
            headers={"Content-Type": media_type},
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "invalid_request"


def test_adjust_rejects_bool_as_integer_and_invalid_enums(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _init_inventory(app)
    client = TestClient(app)
    url = f"/api/products/{PRODUCT_KEY}/inventory/adjustments"

    delta_bool = client.post(url, json=_adj_body(delta=True))
    assert delta_bool.status_code == 422
    assert delta_bool.json()["detail"]["code"] == "invalid_delta"

    revision_bool = client.post(url, json=_adj_body(expected_revision=True))
    assert revision_bool.status_code == 422
    assert revision_bool.json()["detail"]["code"] == "invalid_request"

    bad_reason = client.post(url, json=_adj_body(reason="not-a-reason"))
    assert bad_reason.status_code == 422
    assert bad_reason.json()["detail"]["code"] == "invalid_reason"

    bad_direction = client.post(url, json=_adj_body(direction="sideways"))
    assert bad_direction.status_code == 422
    assert bad_direction.json()["detail"]["code"] == "invalid_request"

    missing = {k: v for k, v in _adj_body().items() if k != "actor"}
    missing_body = client.post(url, json=missing)
    assert missing_body.status_code == 422
    assert missing_body.json()["detail"]["code"] == "invalid_request"

    # note is optional.
    no_note = client.post(url, json=_adj_body(note=None))
    assert no_note.status_code == 200


def test_adjust_error_mapping_404_409_500(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    client = TestClient(app)
    url = f"/api/products/{PRODUCT_KEY}/inventory/adjustments"

    # unknown_product via summary for a missing product.
    missing = client.get("/api/products/does-not-exist/inventory/summary")
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "unknown_product"

    # unknown_variant is validated before inventory initialization.
    unknown_variant = client.post(
        url, json=_adj_body(variant_key="ghost", style_key="style-1")
    )
    assert unknown_variant.status_code == 404
    assert unknown_variant.json()["detail"]["code"] == "unknown_variant"

    # inventory_not_initialized: valid variant but no balances exist.
    not_init = client.post(url, json=_adj_body())
    assert not_init.status_code == 409
    assert not_init.json()["detail"]["code"] == "inventory_not_initialized"

    # concurrency_conflict on a stale expected_revision.
    _init_inventory(app)
    conflict = client.post(url, json=_adj_body(expected_revision=99))
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "concurrency_conflict"

    # negative_inventory: decrease more than on_hand.
    negative = client.post(
        url, json=_adj_body(direction="decrease", delta=10,
                            idempotency_key="neg", expected_revision=1)
    )
    assert negative.status_code == 409
    assert negative.json()["detail"]["code"] == "negative_inventory"

    # inventory_integrity_error maps to 500 after dropping a table.
    with app.state.inventory_repository.write_transaction(
        initialize=True
    ) as connection:
        connection.execute("DROP TABLE inventory_balances")
    integrity = client.post(
        url, json=_adj_body(idempotency_key="integrity", expected_revision=1)
    )
    assert integrity.status_code == 500
    assert integrity.json()["detail"]["code"] == "inventory_integrity_error"


def test_adjust_unexpected_error_goes_to_framework_500_without_leak(
    monkeypatch, tmp_path: Path
) -> None:
    # Unhandled (non-OSError/TypeError/ValueError) exceptions propagate to the
    # framework's generic 500 handler and must never leak internal details.
    app = _make_app(tmp_path)

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(app.state.inventory_service, "adjust", _boom)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
        json=_adj_body(),
    )
    assert resp.status_code == 500
    assert "boom" not in resp.text
    assert "internal_error" not in resp.text


def test_adjust_defensive_os_error_maps_to_internal_500(
    monkeypatch, tmp_path: Path
) -> None:
    # OSError/TypeError/ValueError are the only explicitly caught fallbacks and
    # map to the stable internal_error payload (not the raw message).
    app = _make_app(tmp_path)

    def _disk_fail(*args, **kwargs):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(app.state.inventory_service, "adjust", _disk_fail)
    resp = TestClient(app).post(
        f"/api/products/{PRODUCT_KEY}/inventory/adjustments",
        json=_adj_body(),
    )
    assert resp.status_code == 500
    assert resp.json()["detail"]["code"] == "internal_error"
    assert "simulated disk failure" not in resp.text


def test_error_payload_is_stable_and_hides_db_paths(tmp_path: Path) -> None:
    client = TestClient(_make_app(tmp_path))
    resp = client.get("/api/products/does-not-exist/inventory/summary")
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert set(detail.keys()) == {"code", "message", "details"}
    assert detail["code"] == "unknown_product"
    payload = json.dumps(detail)
    assert "inventory.sqlite3" not in payload
    assert "state/inventory" not in payload
    assert str(tmp_path) not in payload


# ── No SQL in router/main ─────────────────────────────────────────────────


def test_routers_and_main_do_not_open_sqlite(tmp_path: Path) -> None:
    main_source = Path(__file__).parent / ".." / "src" / "product_core_app" / "main.py"
    main_source = main_source.resolve()
    inventory_source = Path(routes_inventory.__file__).resolve()
    media_source = Path(routes_media.__file__).resolve()

    for source in (main_source, inventory_source):
        text = source.read_text(encoding="utf-8")
        assert "sqlite3.connect" not in text
        assert "import sqlite3" not in text
        assert "CREATE TABLE" not in text
        assert "INSERT INTO" not in text
        assert "UPDATE inventory" not in text
        assert "DELETE FROM" not in text

    # main must import the inventory repository but never open it.
    main_text = main_source.read_text(encoding="utf-8")
    assert "InventoryRepository" in main_text
    assert media_source.exists()


# ── Existing media/catalog/page API regression ────────────────────────────


def test_existing_catalog_media_and_page_apis_regression(tmp_path: Path) -> None:
    client = TestClient(_make_app(tmp_path))

    assert client.get("/api/catalog").status_code == 200
    assert client.get(f"/api/products/{PRODUCT_KEY}/media").status_code == 200
    assert client.get("/").status_code == 200

    # Inventory routes coexist with the existing product detail route.
    assert (
        client.get(f"/api/products/{PRODUCT_KEY}/inventory/summary").status_code
        == 200
    )
