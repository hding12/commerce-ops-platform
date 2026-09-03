"""Review pull command — fetch rejection/pending status from PIM.

Migrated from: workspace/tmp/paris_rejection_probe.sh

Fetches PIM product search with status filters:
- statusApproval=rejected
- statusApprovalVariant=rejected
- statusApproval=pending
- statusApprovalVariant=pending
"""

from datetime import datetime, timezone
from typing import Any

from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.clients.public_api import PublicApiClient
from paris_ops.models.result import ReviewSummary
from paris_ops.runtime.output import format_output, write_state_json


def register(subparsers):
    """Register review pull subcommand."""
    parser = subparsers.add_parser("review", help="Review/rejection commands")
    review_sub = parser.add_subparsers(dest="review_command")

    p = review_sub.add_parser("pull", help="Pull rejection/pending review data")
    p.add_argument(
        "--save",
        action="store_true",
        help="Save results to state/<store>/rejections/",
    )
    p.set_defaults(func=run_review_pull)


def run_review_pull(args) -> int:
    """Execute review pull."""
    store = args.store
    fmt = args.format

    # Auth via public API first
    public = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = public.authenticate()
    if not auth_result.ok:
        print(format_output(
            {"error": f"Auth failed: {auth_result.error}"},
            fmt,
        ))
        return 1

    # Extract seller_id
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

    summary = ReviewSummary(store=store, timestamp=_now())

    # Fetch all products (limit=100)
    all_result = pim.search_products({
        "sellerId": seller_id,
        "limit": "100",
        "sort": "-createdAt",
    })
    if all_result.ok and isinstance(all_result.data, dict):
        summary.total_products = all_result.data.get("total", 0)

    # Fetch rejected products
    rejected = pim.search_products({
        "sellerId": seller_id,
        "statusApproval": "rejected",
        "limit": "100",
    })
    rejected_results = []
    if rejected.ok and isinstance(rejected.data, dict):
        rejected_results = rejected.data.get("results", [])
        summary.rejected_products = len(rejected_results)

    # Fetch rejected variants
    rejected_v = pim.search_products({
        "sellerId": seller_id,
        "statusApprovalVariant": "rejected",
        "limit": "100",
    })
    if rejected_v.ok and isinstance(rejected_v.data, dict):
        summary.rejected_variants = rejected_v.data.get("total", 0)

    # Fetch pending products
    pending = pim.search_products({
        "sellerId": seller_id,
        "statusApproval": "pending",
        "limit": "100",
    })
    if pending.ok and isinstance(pending.data, dict):
        summary.pending_products = pending.data.get("total", 0)

    # Fetch pending variants
    pending_v = pim.search_products({
        "sellerId": seller_id,
        "statusApprovalVariant": "pending",
        "limit": "100",
    })
    if pending_v.ok and isinstance(pending_v.data, dict):
        summary.pending_variants = pending_v.data.get("total", 0)

    # Collect rejection codes from rejected results
    codes: dict[str, int] = {}
    for prod in rejected_results:
        variants = prod.get("variants", [])
        for v in variants:
            reasons = v.get("rejectionReasons", [])
            for r in reasons:
                code = r.get("code", "UNKNOWN")
                codes[code] = codes.get(code, 0) + 1
    summary.rejection_codes = codes

    # Save if requested
    if args.save:
        write_state_json(
            store,
            _summary_to_dict(summary),
            "rejections",
            filename="summary.latest.production.json",
        )

    _report(summary, fmt)
    return 0


def _summary_to_dict(summary: ReviewSummary) -> dict[str, Any]:
    return {
        "store": summary.store,
        "total_products": summary.total_products,
        "rejected_products": summary.rejected_products,
        "pending_products": summary.pending_products,
        "rejected_variants": summary.rejected_variants,
        "pending_variants": summary.pending_variants,
        "rejection_codes": summary.rejection_codes,
        "errors": summary.errors,
        "timestamp": summary.timestamp,
    }


def _report(summary: ReviewSummary, fmt: str):
    headers = ["Check", "Result"]
    rows = [
        ["Store", summary.store],
        ["Total products", str(summary.total_products)],
        ["Rejected (product)", str(summary.rejected_products)],
        ["Pending (product)", str(summary.pending_products)],
        ["Rejected (variant)", str(summary.rejected_variants)],
        ["Pending (variant)", str(summary.pending_variants)],
        ["Timestamp", summary.timestamp],
    ]
    if summary.rejection_codes:
        codes_str = ", ".join(
            f"{k}={v}" for k, v in sorted(summary.rejection_codes.items())
        )
        rows.append(["Rejection codes", codes_str])

    if summary.errors:
        rows.append(["Errors", "; ".join(summary.errors)])

    print(
        format_output(summary, fmt, title="Review Pull", headers=headers, rows=rows)
    )


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
