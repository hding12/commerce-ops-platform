"""Synthetic Sales browser fixture for packaging-aware picking display.

Uses the existing ``test_sales_web_api.FakeSalesService`` behind the production
``create_app`` Sales routes/pages. It serves only local fixed DTOs and never
contacts a platform or reads a database. For browser use, set both roots to a
disposable temporary directory before launch:

    tmp_root=$(mktemp -d /private/tmp/sales-packaging.XXXXXX)
    COMMERCE_OPS_DATA_ROOT="$tmp_root/data" COMMERCE_OPS_SECRETS_ROOT="$tmp_root/secrets" \
      uv run --project commerce-ops python commerce-ops/tests/support/sales_packaging_sales_fixture.py

Then open http://127.0.0.1:8882/sales?view=pending as the loopback-only
synthetic ``sales-editor`` actor.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app
from commerce_ops.web.api.sales import create_sales_router
from commerce_ops.web.pages.sales import create_sales_pages


_TESTS_DIR = Path(__file__).resolve().parents[1]
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from test_sales_web_api import FakeSalesService  # noqa: E402


ACCOUNT_KEY = "ml-sales-packaging-synthetic"
SHIPMENT_ID = "SYNTH-SHIP-001"
ORDER_PACK_ID = "SYNTH-ORDER-PACK-2X3"
ORDER_SINGLE_ID = "SYNTH-ORDER-SINGLE-1"
ACTOR = "sales-editor"
NOW = "2026-10-09T12:00:00+00:00"


def validate_fixture_environment() -> None:
    """Require explicit disposable roots; this fake-only service never opens them."""
    for name in ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT"):
        value = os.environ.get(name)
        if not isinstance(value, str) or not value.startswith(("/private/tmp/", "/tmp/", "/private/var/folders/")):
            raise RuntimeError(f"{name} must point to a temporary disposable directory")


def _order(order_id: str, *, item_id: str, sku: str, title: str,
           quantity: int, units_per_sale: int, issue_quantity: int,
           packaging_id: str, listing_key: str, member_key: str,
           plan_id: str, variation_id: str | None = None) -> dict[str, Any]:
    item = {
        "item_id": item_id,
        "variation_id": variation_id,
        "quantity": quantity,
        "seller_sku": sku,
        "title": title,
        "unit_price": "12000" if quantity > 1 else "6000",
        "currency_id": "CLP",
        "picture_url": None,
    }
    inventory_item = {
        "item_id": item_id,
        "variation_id": variation_id or "",
        "internal_sku": sku,
        "issue_quantity": issue_quantity,
        "packaging_id": packaging_id,
        "listing_key": listing_key,
        "member_key": member_key,
        "plan_id": plan_id,
        "snapshot_seq": 1,
        "mapping_fingerprint": "a" * 64,
        "units_per_sale": units_per_sale,
        "sale_occurred_at": NOW,
        "cost_record_id": None,
        "unit_cost_amount": None,
        "cost_effective_at": None,
        "line_cost_amount": None,
        "cost_status": "unknown",
    }
    return {
        "order_id": order_id,
        "status": "paid",
        "date_created": NOW,
        "date_last_updated": NOW,
        "shipment_id": SHIPMENT_ID,
        "currency_id": "CLP",
        "item_rows": [item],
        "inventory_status": {"status": "issued", "items": [inventory_item]},
        "shipment_status": "ready_to_ship",
        "shipment_substatus": "ready_to_ship",
    }


class PackagingSalesService(FakeSalesService):
    """The Sales API test fake with a fixed two-order synthetic shipment."""

    def __init__(self) -> None:
        super().__init__()
        self._orders = {
            ORDER_PACK_ID: _order(
                ORDER_PACK_ID, item_id="SYNTH-ITEM-PACK", sku="SKU-PACK-3",
                title="Synthetic pack of three", quantity=2, units_per_sale=3,
                issue_quantity=6, packaging_id="synthetic-pack-3",
                listing_key="synthetic-listing-pack-3", member_key="synthetic-member-pack-3",
                plan_id="synthetic-plan-pack-3",
            ),
            ORDER_SINGLE_ID: _order(
                ORDER_SINGLE_ID, item_id="SYNTH-ITEM-SINGLE", sku="SKU-SINGLE-1",
                title="Synthetic single item", quantity=1, units_per_sale=1,
                issue_quantity=1, packaging_id="synthetic-pack-1",
                listing_key="synthetic-listing-pack-1", member_key="synthetic-member-pack-1",
                plan_id="synthetic-plan-pack-1",
            ),
        }
        self._shipment = {
            "shipment_id": SHIPMENT_ID,
            "status": "ready_to_ship",
            "substatus": "ready_to_ship",
            "logistic_type": "self_service",
            "mode": "me2",
            "tracking_number": "SYNTH-TRACK-001",
            "tracking_method": "synthetic",
            "date_created": NOW,
            "last_updated": NOW,
            "expected_dispatch_date": "2026-10-10T18:00:00+00:00",
            "sla_status": "on_time",
            "order_ids": [ORDER_PACK_ID, ORDER_SINGLE_ID],
            "orders": [
                {"order_id": ORDER_PACK_ID, "date_created": NOW},
                {"order_id": ORDER_SINGLE_ID, "date_created": NOW},
            ],
            "item_rows": [
                {**self._orders[ORDER_PACK_ID]["item_rows"][0], "order_id": ORDER_PACK_ID,
                 "inventory_item": self._orders[ORDER_PACK_ID]["inventory_status"]["items"][0]},
                {**self._orders[ORDER_SINGLE_ID]["item_rows"][0], "order_id": ORDER_SINGLE_ID,
                 "inventory_item": self._orders[ORDER_SINGLE_ID]["inventory_status"]["items"][0]},
            ],
            "contents_check": {
                "status": "complete", "checked_at": NOW,
                "platform_line_count": 2, "local_line_count": 2, "issues": [],
            },
            "history": [],
        }

    def accounts(self, context: object) -> list[dict[str, object]]:
        self.calls.append(("accounts", (context,), {}))
        return [{"channel_account_key": ACCOUNT_KEY, "display_name": "合成销售测试店",
                 "coverage": {"status": "complete", "last_success_at": NOW,
                              "shipment_refresh_at": NOW, "shipment_refresh_complete": True}}]

    def orders(self, context: object, account_key: str, **filters: object) -> dict[str, object]:
        self.calls.append(("orders", (context, account_key), filters))
        rows = list(self._orders.values())
        return {"items": rows, "page": filters.get("page", 1),
                "page_size": filters.get("page_size", 50), "total": len(rows),
                "coverage": {"status": "complete", "last_success_at": NOW}}

    def shipments(self, context: object, account_key: str, **filters: object) -> dict[str, object]:
        self.calls.append(("shipments", (context, account_key), filters))
        return {"items": [self._shipment], "page": filters.get("page", 1),
                "page_size": filters.get("page_size", 50), "total": 1,
                "coverage": {"status": "complete", "last_success_at": NOW,
                             "shipment_refresh_at": NOW, "shipment_refresh_complete": True}}

    def detail(self, context: object, account_key: str, order_id: str) -> dict[str, object]:
        self.calls.append(("detail", (context, account_key, order_id), {}))
        order = self._orders.get(order_id)
        if order is None:
            return {"order": {"order_id": order_id, "item_rows": []}, "shipment": None, "pictures": []}
        return {"order": order, "shipment": self._shipment, "pictures": []}


def _loopback_identity(app: Any, actor: str):
    async def wrapper(scope, receive, send):
        client = scope.get("client")
        if scope.get("type") == "http" and client and client[0] in {"127.0.0.1", "::1"}:
            headers = scope.setdefault("headers", [])
            headers = [(key, value) for key, value in headers if key.lower() != b"x-authenticated-user"]
            headers.append((b"x-authenticated-user", actor.encode("utf-8")))
            scope["headers"] = headers
        await app(scope, receive, send)
    return wrapper


def build_sales_packaging_fixture(*, port: int = 8882, actor: str = ACTOR):
    if actor != ACTOR:
        raise ValueError("actor must be the synthetic sales editor")
    service = PackagingSalesService()
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({ACTOR: Role.EDITOR}),
        csrf_secret="synthetic-sales-packaging-fixture-csrf-0123456789",
        trusted_proxy_hosts={"testclient", "127.0.0.1", "::1"},
        allowed_hosts={"testserver", "127.0.0.1", "::1", "localhost",
                       f"127.0.0.1:{port}", f"[::1]:{port}", f"localhost:{port}"},
    )
    app.include_router(create_sales_router(service))
    app.include_router(create_sales_pages())
    return _loopback_identity(app, actor), service


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Synthetic Sales packaging browser fixture (loopback only)")
    parser.add_argument("--host", choices=("127.0.0.1", "::1"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8882)
    parser.add_argument("--actor", choices=(ACTOR,), default=ACTOR)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    validate_fixture_environment()
    app, _service = build_sales_packaging_fixture(port=args.port, actor=args.actor)
    import uvicorn

    print(f"Synthetic Sales packaging fixture listening at http://127.0.0.1:{args.port}/sales?view=pending")
    print(f"Synthetic actor: {args.actor}; shipment {SHIPMENT_ID}; no platform requests are made.")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    _SRC = Path(__file__).resolve().parents[2] / "src"
    if str(_SRC) not in sys.path:
        sys.path.insert(0, str(_SRC))
    main()
