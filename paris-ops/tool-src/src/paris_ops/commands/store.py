"""Store probe command — multi-capability store probe with verdict.

Migrated from: workspace/tmp/paris_store_probe.sh

Probes each capability separately and computes a verdict:
- Public API: auth, products/search, products/{id}
- PIM BFF: auth, products/search
- Capability dict records per-probe status
- Verdict: all_ok, public_ok_bff_issues, auth_failed, mixed
"""

import json
from datetime import datetime, timezone
from typing import Any

from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.clients.public_api import PublicApiClient
from paris_ops.models.result import StoreStatus
from paris_ops.runtime.output import format_output, write_state_json


def register(subparsers):
    """Register store probe subcommand."""
    parser = subparsers.add_parser("store", help="Store operations")
    store_sub = parser.add_subparsers(dest="store_command")

    # store probe
    p = store_sub.add_parser("probe", help="Run multi-capability store probe")
    p.add_argument(
        "--save",
        action="store_true",
        help="Save results to state/<store>/reports/",
    )
    p.add_argument(
        "--known-product-id",
        type=str,
        default=None,
        help="Known product ID for probing public_product_read_ok",
    )
    p.add_argument(
        "--known-seller-sku",
        type=str,
        default=None,
        help="Known seller SKU for probing public product read by SKU",
    )
    p.set_defaults(func=run_store_probe)


def _probe_capability(
    label: str,
    status: StoreStatus,
    ok: bool,
    status_code: int = 0,
    detail: str = "",
) -> None:
    """Record a capability probe result and append a note."""
    status.capabilities[label] = ok
    note = f"{label}: status={status_code}"
    if detail:
        note += f" {detail}"
    status.notes.append(note)


def run_store_probe(args) -> int:
    """Execute store probe with per-capability probing and verdict."""
    store = args.store
    fmt = args.format

    client = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    pim = PimBffClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))

    status = StoreStatus(store=store, timestamp=_now())

    # ── Step 1: Public API Auth ────────────────────────────────────────
    auth_result = client.authenticate()
    _probe_capability(
        "public_auth_ok",
        status,
        auth_result.ok,
        auth_result.status_code,
    )
    if not auth_result.ok:
        status.errors.append(f"Auth failed: {auth_result.error}")
        status.verdict = "auth_failed"
        status.notes.append("Public API auth failed — cannot proceed")
        _report(status, fmt)
        return 1

    status.authenticated = True
    # Extract seller_id from auth
    if isinstance(auth_result.data, dict):
        jwt = auth_result.data.get("jwtPayload", {})
        status.seller_id = str(jwt.get("seller_id", ""))

    # ── Step 2: Set up PIM BFF with token ──────────────────────────────
    token = client._token
    bff_auth_ok = False
    if token and status.seller_id:
        pim.set_token(token)
        pim.set_seller_id(status.seller_id)
        bff_auth_ok = True
    _probe_capability(
        "bff_auth_ok",
        status,
        bff_auth_ok,
        0 if bff_auth_ok else 0,
        "token+seller_id set on PimBffClient" if bff_auth_ok else "token or seller_id missing",
    )
    if not bff_auth_ok:
        status.notes.append("PIM BFF cannot be set up — missing token or seller_id")

    # ── Step 3: Families (public) ──────────────────────────────────────
    fam_result = client.get_families(limit=50)
    if fam_result.ok and isinstance(fam_result.data, dict):
        status.families_count = len(fam_result.data.get("data", []))

    # ── Step 4: Public products search ─────────────────────────────────
    prod_result = client.search_products({"limit": "10", "prices": "false"})
    public_search_ok = prod_result.ok and prod_result.status_code == 200
    _probe_capability(
        "public_products_search_ok",
        status,
        public_search_ok,
        prod_result.status_code,
    )
    if prod_result.ok and isinstance(prod_result.data, dict):
        status.products_count = prod_result.data.get("total", 0)

    # ── Step 5: Public product read (by known product ID) ──────────────
    known_product_id = args.known_product_id
    known_seller_sku = args.known_seller_sku
    product_read_ok = False
    if known_product_id:
        product_result = client.get_product(known_product_id)
        product_read_ok = (
            product_result.ok
            and product_result.status_code == 200
            and product_result.data is not None
        )
        _probe_capability(
            "public_product_read_ok",
            status,
            product_read_ok,
            product_result.status_code,
        )
        if product_read_ok:
            status.notes.append(
                f"Known product {known_product_id} is readable via public GET /v2/products/{known_product_id}"
            )
            if status.products_count == 0:
                status.notes.append(
                    "Known product readable even though public search returned 0 items"
                )
        else:
            status.notes.append(
                f"Known product {known_product_id} is NOT readable via public GET /v2/products/{known_product_id} "
                f"(status={product_result.status_code})"
            )
    elif known_seller_sku:
        # Fallback: try to find product by searching via seller SKU
        # Public API doesn't have a direct SKU lookup, so we search
        sku_result = client.search_products({"identifier": known_seller_sku, "typeFilter": "REF_ID"})
        sku_search_ok = sku_result.ok and sku_result.status_code == 200
        sku_resolved = False
        if sku_search_ok and isinstance(sku_result.data, dict):
            items = sku_result.data.get("results", sku_result.data.get("data", []))
            if items and isinstance(items, list) and len(items) > 0:
                pid = items[0].get("id") or items[0].get("productId", "")
                if pid:
                    sku_resolved = True
                    product_result = client.get_product(str(pid))
                    product_read_ok = (
                        product_result.ok
                        and product_result.status_code == 200
                        and product_result.data is not None
                    )
                    _probe_capability(
                        "public_product_read_ok",
                        status,
                        product_read_ok,
                        product_result.status_code,
                    )
                    if product_read_ok:
                        status.notes.append(
                            f"Known seller SKU {known_seller_sku} resolved to product {pid}, readable"
                        )
                    else:
                        status.notes.append(
                            f"Known seller SKU {known_seller_sku} resolved to product {pid} but NOT readable "
                            f"(status={product_result.status_code})"
                        )
        if not sku_resolved:
            _probe_capability(
                "public_product_read_ok",
                status,
                False,
                sku_result.status_code,
                f"Seller SKU {known_seller_sku} not resolved via public API",
            )
            status.notes.append(
                f"Seller SKU {known_seller_sku} not resolved via public API (status={sku_result.status_code})"
            )
    # If neither --known-product-id nor --known-seller-sku was provided,
    # public_product_read_ok is simply not probed — don't write it.
    # ── Step 6: Stock (public) ─────────────────────────────────────────
    stock_result = client.get_stock({"limit": "10"})
    if stock_result.ok and isinstance(stock_result.data, dict):
        status.stock_count = stock_result.data.get("total", 0)

    # ── Step 7: Orders (public) ────────────────────────────────────────
    orders_result = client.list_orders(limit=10)
    if orders_result.ok and isinstance(orders_result.data, dict):
        status.orders_count = orders_result.data.get("total", 0)

    # ── Step 8: Orders simple (public) ─────────────────────────────────
    simple_result = client.list_orders_simple(limit=10)
    if simple_result.ok and isinstance(simple_result.data, dict):
        status.orders_simple_count = simple_result.data.get("total", 0)

    # ── Step 9: Sub-orders (public) ────────────────────────────────────
    sub_orders_result = client.list_sub_orders(limit=10)
    if sub_orders_result.ok and isinstance(sub_orders_result.data, dict):
        status.sub_orders_count = sub_orders_result.data.get("total", 0)

    # ── Step 10: PIM BFF products search ───────────────────────────────
    bff_search_ok = False
    bff_search_empty = False
    bff_search_forbidden = False
    if status.seller_id and bff_auth_ok:
        pim_result = pim.search_products({
            "sellerId": status.seller_id,
            "limit": "10",
            "sort": "-createdAt",
        })
        total = 0
        if pim_result.ok and isinstance(pim_result.data, dict):
            total = pim_result.data.get("total", 0)
            status.pim_products_count = total

        # BFF search: 200 is ok
        if pim_result.status_code == 200:
            bff_search_ok = True
            if isinstance(pim_result.data, dict):
                results = pim_result.data.get("data") or pim_result.data.get("results") or []
                if total == 0 or (isinstance(results, list) and len(results) == 0):
                    bff_search_empty = True
        elif pim_result.status_code == 403:
            bff_search_forbidden = True

        _probe_capability(
            "bff_products_search_ok",
            status,
            bff_search_ok,
            pim_result.status_code,
        )
        if bff_search_empty:
            _probe_capability(
                "bff_products_search_empty",
                status,
                True,
                pim_result.status_code,
                "total=0 or results=[]",
            )
        else:
            _probe_capability(
                "bff_products_search_empty",
                status,
                False,
                pim_result.status_code,
            )
        if bff_search_forbidden:
            _probe_capability(
                "bff_products_search_forbidden",
                status,
                True,
                403,
            )
        else:
            _probe_capability(
                "bff_products_search_forbidden",
                status,
                False,
                pim_result.status_code,
            )

    # upload_temp_capable: inferred from BFF auth
    _probe_capability(
        "upload_temp_capable",
        status,
        bff_auth_ok,
        0,
        "inferred from BFF auth status" if bff_auth_ok else "BFF not authenticated",
    )

    # ── Compute verdict ────────────────────────────────────────────────
    status.verdict = _compute_verdict(status)

    # Save if requested
    if args.save:
        write_state_json(
            store,
            _status_to_dict(status),
            "reports",
            filename="store-status.latest.json",
        )

    _report(status, fmt)
    return 0


def _compute_verdict(status: StoreStatus) -> str:
    """Compute a verdict string from capabilities."""
    caps = status.capabilities

    public_auth = caps.get("public_auth_ok", False)
    public_search = caps.get("public_products_search_ok", False)
    bff_search = caps.get("bff_products_search_ok", False)
    bff_forbidden = caps.get("bff_products_search_forbidden", False)
    upload_temp = caps.get("upload_temp_capable", False)

    if not public_auth:
        return "auth_failed"

    # If known-product-id or known-seller-sku was provided and read failed, downgrade
    product_read_probed = "public_product_read_ok" in caps
    product_read_ok = caps.get("public_product_read_ok", False)

    all_ok = (
        public_search
        and bff_search
        and upload_temp
        and (not product_read_probed or product_read_ok)
    )
    if all_ok:
        return "all_ok"

    public_ok = public_search
    bff_issues = not bff_search or not upload_temp or bff_forbidden
    if public_ok and bff_issues:
        return "public_ok_bff_issues"

    return "mixed"


def _status_to_dict(status: StoreStatus) -> dict[str, Any]:
    return {
        "store": status.store,
        "authenticated": status.authenticated,
        "seller_id": status.seller_id,
        "families_count": status.families_count,
        "products_count": status.products_count,
        "stock_count": status.stock_count,
        "orders_count": status.orders_count,
        "orders_simple_count": status.orders_simple_count,
        "sub_orders_count": status.sub_orders_count,
        "pim_products_count": status.pim_products_count,
        "capabilities": status.capabilities,
        "verdict": status.verdict,
        "notes": status.notes,
        "errors": status.errors,
        "timestamp": status.timestamp,
    }


def _report(status: StoreStatus, fmt: str):
    headers = ["Check", "Result"]
    rows = [
        ["Store", status.store],
        ["Authenticated", "✅" if status.authenticated else "❌"],
        ["Seller ID", status.seller_id or "N/A"],
        ["Families", str(status.families_count)],
        ["Products (public)", str(status.products_count)],
        ["Stock items", str(status.stock_count)],
        ["Orders", str(status.orders_count)],
        ["Orders (simple)", str(status.orders_simple_count)],
        ["Sub-orders", str(status.sub_orders_count)],
        ["PIM products", str(status.pim_products_count)],
        ["Verdict", status.verdict or "N/A"],
        ["Timestamp", status.timestamp],
    ]
    if status.capabilities:
        for cap, ok in status.capabilities.items():
            rows.append([f"  cap: {cap}", "✅" if ok else "❌"])
    if status.notes:
        for note in status.notes:
            rows.append([f"  note", note])
    if status.errors:
        rows.append(["Errors", "; ".join(status.errors)])

    print(format_output(status, fmt, title="Store Probe", headers=headers, rows=rows))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
