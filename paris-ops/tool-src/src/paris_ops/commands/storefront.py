"""Storefront commands — approved product links export.

Migrated from: workspace/tmp/paris_export_approved_storefront_links.py

Commands:
- storefront export-approved — export approved product storefront links
"""

from datetime import datetime, timezone
from typing import Any

from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.clients.public_api import PublicApiClient
from paris_ops.runtime.output import format_output, write_state_json, write_state_text


def register(subparsers):
    """Register storefront subcommands."""
    parser = subparsers.add_parser("storefront", help="Storefront link commands")
    sf_sub = parser.add_subparsers(dest="storefront_command")

    p = sf_sub.add_parser(
        "export-approved",
        help="Export approved products with storefront links",
    )
    p.add_argument(
        "--save",
        action="store_true",
        help="Save results to state/<store>/pdp-links/",
    )
    p.set_defaults(func=run_export_approved)


def run_export_approved(args) -> int:
    """Execute export-approved command."""
    store = args.store
    fmt = args.format

    # Auth via public API
    public = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = public.authenticate()
    if not auth_result.ok:
        print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
        return 1

    seller_id = ""
    if isinstance(auth_result.data, dict):
        jwt = auth_result.data.get("jwtPayload", {})
        seller_id = str(jwt.get("seller_id", ""))

    if not seller_id:
        print(format_output({"error": "Could not extract seller_id"}, fmt))
        return 1

    # Set up PIM client
    pim = PimBffClient(store, seller_id=seller_id, save_raw_dir=getattr(args, 'save_raw_dir', None))
    pim.set_token(public._token)

    # Fetch approved products
    result = pim.search_products({
        "sellerId": seller_id,
        "statusApproval": "approved",
        "limit": "200",
        "sort": "-createdAt",
    })

    if not result.ok:
        print(format_output({"error": f"PIM search failed: {result.error}"}, fmt))
        return 1

    data = result.data if isinstance(result.data, dict) else {}
    products = data.get("results", [])

    # Build export data
    export_items = []

    # Load historical PDP resolutions
    import json as _json
    from pathlib import Path
    from paris_ops.runtime.paths import state_dir
    historical: dict[str, str] = {}
    hist_path = state_dir(store) / "pdp-links" / "historical.resolutions.json"
    if hist_path.exists():
        try:
            hist_data = _json.loads(hist_path.read_text(encoding="utf-8"))
            entries = hist_data if isinstance(hist_data, list) else hist_data.get("entries", [])
            for entry in entries:
                psku = entry.get("parentSku", entry.get("parent_sku", ""))
                url = entry.get("final_url", entry.get("resolved", entry.get("url", "")))
                if psku and url:
                    historical[psku] = url
        except Exception:
            pass

    for prod in products:
        parent_sku = prod.get("sellerSku", "")
        pid = prod.get("id", "")
        name = prod.get("name", "")
        variants = prod.get("variants", [])

        # Two-level URL strategy: historical first, slug fallback
        if parent_sku in historical:
            storefront_url = historical[parent_sku]
            url_source = "historical"
        else:
            import re
            slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
            slug = re.sub(r"-{2,}", "-", slug)
            storefront_url = f"https://www.paris.cl/{slug}-{parent_sku}.html"
            url_source = "generated_slug"

        export_items.append({
            "product_id": pid,
            "parent_sku": parent_sku,
            "name": name,
            "storefront_url": storefront_url,
            "url_source": url_source,
            "variants_count": len(variants),
            "status": prod.get("status", ""),
        })

    # Build text output (one URL per line)
    txt_lines = [item["storefront_url"] for item in export_items]

    # Mark products that can't auto-generate (non-test slugs)
    manual_review = [
        item for item in export_items
        if not item["parent_sku"] or " " in item["parent_sku"]
    ]

    if args.save:
        write_state_json(store, export_items, "pdp-links",
                         filename="approved-storefront-links.latest.json")
        write_state_text(store, "\n".join(txt_lines), "pdp-links",
                         filename="approved-storefront-links.latest.txt")
        if manual_review:
            write_state_json(store, manual_review, "pdp-links",
                             filename="approved-storefront-links.manual-review.txt")

    headers = ["Product ID", "Parent SKU", "Name", "Storefront URL", "Variants"]
    rows = []
    for item in export_items:
        rows.append([
            str(item["product_id"]),
            item["parent_sku"],
            item["name"][:40] + "..." if len(item["name"]) > 40 else item["name"],
            item["storefront_url"],
            str(item["variants_count"]),
        ])

    print(
        format_output(
            export_items,
            fmt,
            title=f"Approved Products ({len(export_items)} total)",
            headers=headers,
            rows=rows,
        )
    )
    return 0
