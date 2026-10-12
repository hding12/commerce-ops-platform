"""渠道库存真实浏览器验收夹具（仅合成数据与 loopback）。

启动前设置任务临时数据/凭证根：

    COMMERCE_OPS_DATA_ROOT=/private/tmp/channel-stock-ui-data \
    COMMERCE_OPS_SECRETS_ROOT=/private/tmp/channel-stock-ui-secrets \
    uv run --project commerce-ops python \
      commerce-ops/tests/fixtures/inventory/channel_stock_browser_fixture.py --port 8894

浏览器打开 http://127.0.0.1:8894/channel/inventory 。默认身份 peter；传 --actor bob
可验收 Editor 预览，peter 可 Publisher 确认。所有渠道 API 均由本文件的假路由提供，
不读取商品库、不读凭证、不访问外部平台。
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import Response

_SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
_TEST_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))
if str(_TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEST_ROOT))

from commerce_ops.application.contracts import Role  # noqa: E402
from commerce_ops.web import FixedUserAccessResolver, create_app  # noqa: E402
from commerce_ops.web.pages import channel as channel_pages  # noqa: E402


ACCOUNT = "synthetic-ml-inventory"
ACTORS = {"bob": Role.EDITOR, "peter": Role.PUBLISHER, "dana": Role.ADMIN}
_PENDING: dict[str, dict[str, Any]] = {}
_QUANTITIES: dict[tuple[str, str | None], int | None] = {}
_ROWS: list[dict[str, Any]] = []
_CATALOG: list[dict[str, Any]] = []


def _build_rows() -> None:
    global _ROWS, _CATALOG
    _ROWS, _CATALOG = [], []
    _PENDING.clear()
    _QUANTITIES.clear()
    definitions: list[tuple[str | None, str, int, str, int | None, str]] = []
    for family, listing, count, label in (
        ("family-rojas", "listing-rojas", 6, "Calzas Rojas"),
        ("family-azul", "listing-azul-a", 4, "Polera Azul"),
        ("family-azul", "listing-azul-b", 4, "Polera Azul"),
    ):
        for i in range(count):
            quantity = 0 if family == "family-rojas" and i == 0 else 5 if family == "family-rojas" and i == 1 else 17 + i
            if family == "family-rojas" and i == 2:
                quantity = None
            member_id = f"variation-{listing}-{i}" if count > 1 else None
            definitions.append((family, listing, i, label, quantity, member_id or ""))
    for i in range(11):
        listing = f"listing-loose-{i}"
        label = f"Item demostración {i + 1:02d}"
        quantity = [9, 11, 2, 0, 5, None, 24, 8, 14, 3, 6][i]
        if i == 6:
            label = "Demo confirmación parcial · demo-fail"
        if i == 7:
            label = "Demo resultado UNKNOWN · demo-unknown"
        if i == 10:
            label = "Combinación fija · venta por套"
        listing_status = "deleted" if i == 8 else "paused" if i == 9 else "active"
        definitions.append((None, listing, 0, label, quantity, listing_status))

    for index, (family, listing, member_index, title, quantity, member_or_status) in enumerate(definitions):
        if family is None:
            listing_status = member_or_status
            external_member_id = None
        else:
            listing_status = "active"
            external_member_id = member_or_status or None
        item_id = f"demo-fail" if "demo-fail" in title else f"demo-unknown" if "demo-unknown" in title else f"item-{listing}"
        variation_id = external_member_id
        row_key = f"row-{index:02d}"
        sales = None if index == 5 else max(0, 35 - index * 2)
        catalog = {
            "row_key": row_key,
            "product_key": f"synthetic-product-{index:02d}",
            "listing_key": listing,
            "member_key": f"member-{index:02d}",
            "external_listing_id": item_id,
            "external_member_id": variation_id,
            "internal_sku": f"SYN-SKU-{index:02d}",
            "packaging_kind": "fixed_bundle" if "Combinación fija" in title else "pack" if index == 1 else "single",
            "target_kind": "fixed_bundle" if "Combinación fija" in title else "sku",
            "packaging_name": "固定组合销售包" if "Combinación fija" in title else "三件装" if index == 1 else None,
            "units_per_sale": None if "Combinación fija" in title else 3 if index == 1 else 1,
            "bundle_components": [],
            "family_id": family,
            "title": title,
            "label": f"Talla {member_index + 1}" if family else title,
            "thumbnail": (
                "/api/v1/products/synthetic-product/gallery/missing-demo-photo" if index == 8
                else "" if index == 9
                else "/api/v1/products/synthetic-product/gallery/demo-photo"
            ),
            "lifecycle_status": "active",
            "listing_status": listing_status,
            "sold_quantity_30d": sales,
            "sales_as_of": "2026-10-12T00:00:00Z",
            "sales_complete": sales is not None,
        }
        _CATALOG.append(catalog)
        _QUANTITIES[(item_id, variation_id)] = quantity
        read_reason = "stock_model_unavailable" if quantity is None else ""
        read_status = "deleted" if listing_status == "deleted" else "paused" if listing_status == "paused" else listing_status
        _ROWS.append({
            "item_id": item_id,
            "variation_id": variation_id,
            "quantity": quantity,
            "can_write": quantity is not None and listing_status == "active",
            "reason": read_reason,
            "observed_at": "2026-10-12T00:00:00Z",
            "fingerprint": f"synthetic-fingerprint-{index:02d}",
            "stock_identity": f"synthetic-stock-{index:02d}",
            "listing_status": read_status,
            "title": title,
            "label": catalog["label"],
            "thumbnail": catalog["thumbnail"],
            "family_id": family,
        })


def _response(data: Any) -> dict[str, Any]:
    return {"data": data}


def _role(request: Request) -> Role:
    return request.state.role


def _account(account_key: str) -> None:
    if account_key != ACCOUNT:
        raise HTTPException(status_code=404, detail="not_found")


def _find_row(item_id: str, variation_id: str | None) -> dict[str, Any] | None:
    return next((row for row in _ROWS if row["item_id"] == item_id and row["variation_id"] == variation_id), None)


def build_app(port: int = 8894, actor: str = "peter") -> FastAPI:
    _build_rows()
    api = APIRouter(prefix="/api/v1/channel/inventory")

    @api.get("/accounts")
    def accounts():
        return _response({"accounts": [{"channel_account_key": ACCOUNT, "display_name": "合成美客多店铺", "channel": "mercado_libre"}]})

    @api.get("/accounts/{account_key}/catalog")
    def catalog(account_key: str):
        _account(account_key)
        return _response({"account": {"channel_account_key": ACCOUNT}, "rows": _CATALOG})

    @api.post("/accounts/{account_key}/read")
    async def read(account_key: str, request: Request):
        _account(account_key)
        body = await request.json()
        targets = body.get("targets", [])
        if len(targets) > 100:
            raise HTTPException(status_code=400, detail="too_many_targets")
        result = []
        for target in targets:
            row = _find_row(target.get("item_id"), target.get("variation_id"))
            if row:
                result.append({**row, "quantity": _QUANTITIES[(row["item_id"], row["variation_id"])]})
        return _response({"rows": result})

    @api.post("/accounts/{account_key}/preview")
    async def preview(account_key: str, request: Request):
        _account(account_key)
        if _role(request) not in (Role.EDITOR, Role.PUBLISHER, Role.ADMIN):
            raise HTTPException(status_code=403, detail="forbidden")
        body = await request.json()
        plan_id = f"synthetic-plan-{len(_PENDING) + 1:03d}"
        plan_rows = []
        for index, target in enumerate(body.get("targets", [])):
            before = _QUANTITIES.get((target.get("item_id"), target.get("variation_id")))
            plan_rows.append({
                "row_id": f"{plan_id}-row-{index:03d}", "item_id": target["item_id"],
                "variation_id": target.get("variation_id"), "before_quantity": before,
                "target_quantity": target["quantity"], "status": "READY", "reason": "",
                "title": next((row["title"] for row in _CATALOG if row["external_listing_id"] == target["item_id"]), target["item_id"]),
            })
        plan = {"plan_id": plan_id, "account_key": ACCOUNT, "status": "PREVIEW", "version": 1,
                "created_at": "2026-10-12T12:00:00Z", "expires_at": "2026-10-12T12:20:00Z",
                "reason": body.get("reason", "合成演示"), "rows": plan_rows}
        _PENDING[plan_id] = plan
        return _response({"plan": plan})

    @api.get("/accounts/{account_key}/plans")
    def plans(account_key: str):
        _account(account_key)
        return _response({"plans": list(reversed(list(_PENDING.values())))})

    @api.get("/accounts/{account_key}/plans/{plan_id}")
    def plan(account_key: str, plan_id: str):
        _account(account_key)
        found = _PENDING.get(plan_id)
        if found is None:
            raise HTTPException(status_code=404, detail="not_found")
        return _response({"plan": found})

    @api.post("/accounts/{account_key}/plans/{plan_id}/confirm")
    async def confirm(account_key: str, plan_id: str, request: Request):
        _account(account_key)
        if _role(request) not in (Role.PUBLISHER, Role.ADMIN):
            raise HTTPException(status_code=403, detail="forbidden")
        plan = _PENDING.get(plan_id)
        if plan is None or plan["status"] != "PREVIEW":
            raise HTTPException(status_code=409, detail="invalid_state")
        body = await request.json()
        if body.get("expected_version") != plan["version"]:
            raise HTTPException(status_code=409, detail="conflict")
        has_unknown = any(row["item_id"] == "demo-unknown" for row in plan["rows"])
        has_failure = any(row["item_id"] == "demo-fail" for row in plan["rows"])
        for row in plan["rows"]:
            if row["item_id"] == "demo-unknown":
                row["status"] = "UNKNOWN"
            elif row["item_id"] == "demo-fail":
                row["status"] = "FAILED"; row["reason"] = "synthetic_failure"
            else:
                row["status"] = "SUCCEEDED"
                _QUANTITIES[(row["item_id"], row["variation_id"])] = row["target_quantity"]
                row["observed"] = {"item_id": row["item_id"], "variation_id": row["variation_id"], "quantity": row["target_quantity"], "observed_at": "2026-10-12T12:01:00Z"}
        plan["status"] = "UNKNOWN" if has_unknown else "PARTIAL" if has_failure else "SUCCEEDED"
        plan["version"] += 1
        return _response({"plan": plan})

    @api.post("/accounts/{account_key}/plans/{plan_id}/reconcile")
    def reconcile(account_key: str, plan_id: str):
        _account(account_key)
        plan = _PENDING.get(plan_id)
        if plan is None:
            raise HTTPException(status_code=404, detail="not_found")
        if plan["status"] != "UNKNOWN":
            raise HTTPException(status_code=409, detail="invalid_state")
        for row in plan["rows"]:
            if row["status"] == "UNKNOWN":
                row["status"] = "SUCCEEDED"
                _QUANTITIES[(row["item_id"], row["variation_id"])] = row["target_quantity"]
                row["observed"] = {"item_id": row["item_id"], "variation_id": row["variation_id"], "quantity": row["target_quantity"], "observed_at": "2026-10-12T12:01:00Z"}
        plan["status"] = "PARTIAL" if any(row["status"] == "FAILED" for row in plan["rows"]) else "SUCCEEDED"
        plan["version"] += 1
        return _response({"plan": plan})

    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(ACTORS)),
        csrf_secret="synthetic-channel-stock-csrf-0123456789abcdef",
        trusted_proxy_hosts={"127.0.0.1", "::1", "testclient"},
        allowed_hosts={"127.0.0.1", "::1", "localhost", "testserver",
                       f"127.0.0.1:{port}", f"localhost:{port}"},
    )
    app.include_router(channel_pages.router)
    app.include_router(api)
    @app.get("/api/v1/products/synthetic-product/gallery/demo-photo")
    def synthetic_image():
        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="240"><rect width="240" height="240" fill="#d4e7dc"/><circle cx="120" cy="92" r="48" fill="#287d69"/><path d="M36 226c8-61 42-91 84-91s76 30 84 91" fill="#287d69"/></svg>'
        return Response(svg, media_type="image/svg+xml")
    from fixtures.channel.browser_fixture import demo_identity_app
    return demo_identity_app(app, actor=actor)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "::1"))
    parser.add_argument("--port", type=int, default=8894)
    parser.add_argument("--actor", choices=tuple(ACTORS), default="peter")
    args = parser.parse_args()
    for name, suffix in (("COMMERCE_OPS_DATA_ROOT", "data"), ("COMMERCE_OPS_SECRETS_ROOT", "secrets")):
        configured = os.environ.get(name)
        if not configured:
            configured = str(Path(tempfile.mkdtemp(prefix=f"channel-stock-{suffix}-", dir="/private/tmp")))
            os.environ[name] = configured
        path = Path(configured).resolve()
        if not path.is_relative_to(Path("/private/tmp")):
            raise SystemExit(f"{name} must point inside /private/tmp for this synthetic fixture")
        path.mkdir(parents=True, exist_ok=True)
    import uvicorn
    print(f"合成渠道库存页面：http://127.0.0.1:{args.port}/channel/inventory（仅本机假 API）", flush=True)
    uvicorn.run(build_app(args.port, args.actor), host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
