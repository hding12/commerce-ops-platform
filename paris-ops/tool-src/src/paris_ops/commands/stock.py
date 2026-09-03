"""Stock commands — set and verify stock.

Migrated from: workspace/tmp/paris_set_stock.py, set_stock_v2.py

Commands:
- stock set    — POST /v2/stock (dry-run by default, requires --apply)
- stock verify — Verify stock by reading back via public API

All write operations default to dry-run. Must pass --apply to execute.
"""

from datetime import datetime, timezone
from typing import Any

from paris_ops.clients.public_api import PublicApiClient
from paris_ops.models.result import StockResult
from paris_ops.runtime.output import format_output, write_state_json


def register(subparsers):
    """Register stock subcommands."""
    parser = subparsers.add_parser("stock", help="Stock operations")
    stock_sub = parser.add_subparsers(dest="stock_command")

    # stock set
    p = stock_sub.add_parser("set", help="Set stock quantities (POST /v2/stock)")
    p.add_argument(
        "skus",
        nargs="+",
        help="SKU=quantity pairs (e.g. MK12PC8DBO-1=10 MK12PC8DBO-2=5)",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Actually execute the write (default: dry-run)",
    )
    p.add_argument(
        "--save",
        action="store_true",
        help="Save payload/response to state/<store>/stock/updates/",
    )
    p.set_defaults(func=run_stock_set)

    # stock verify
    p = stock_sub.add_parser(
        "verify",
        help="Verify stock was written (GET /v2/stock)",
    )
    p.add_argument(
        "sku",
        nargs="?",
        default=None,
        help="Specific SKU to verify (optional)",
    )
    p.add_argument(
        "--save",
        action="store_true",
        help="Save results to state/<store>/stock/",
    )
    p.set_defaults(func=run_stock_verify)


def run_stock_set(args) -> int:
    """Execute stock set command."""
    store = args.store
    fmt = args.format

    # Parse SKU=quantity pairs
    skus: list[dict[str, Any]] = []
    for pair in args.skus:
        if "=" not in pair:
            print(format_output(
                {"error": f"Invalid SKU pair: {pair} (use SKU=quantity)"},
                fmt,
            ))
            return 1
        sku, qty_str = pair.split("=", 1)
        try:
            qty = int(qty_str)
        except ValueError:
            print(format_output(
                {"error": f"Invalid quantity: {qty_str} (must be integer)"},
                fmt,
            ))
            return 1
        skus.append({"sku": sku.strip(), "quantity": qty})

    result = StockResult(
        store=store,
        dry_run=not args.apply,
        timestamp=_now(),
    )

    if not args.apply:
        # Dry-run: just print payload
        result.success = True
        _report_stock_set(result, skus, fmt)
        return 0

    # Execute
    client = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = client.authenticate()
    if not auth_result.ok:
        result.errors.append(f"Auth failed: {auth_result.error}")
        _report_stock_set(result, skus, fmt)
        return 1

    # Auto-retry for Sku not found propagation delay
    max_attempts = 3
    retry_delays = [0, 5.0, 15.0]  # first attempt immediate, then 5s, then 15s
    last_api_result = None

    for attempt in range(max_attempts):
        if attempt > 0:
            import time
            time.sleep(retry_delays[attempt])

        api_result = client.set_stock(skus)
        last_api_result = api_result

        attempt_log: dict = {
            "attempt": attempt + 1,
            "success": False,
            "skus_errors": {},
            "http_error": None,
        }

        # Try to extract per-SKU data even on HTTP 400
        per_sku_errors: dict[str, list[str]] = {}
        skus_updated: list[dict] = []
        if isinstance(api_result.data, dict):
            skus_updated = api_result.data.get("skusUpdated", [])
            message = api_result.data.get("message", {})
            if isinstance(message, dict):
                for sku_key, msgs in message.items():
                    if isinstance(msgs, list) and msgs:
                        per_sku_errors[sku_key] = msgs
            # Also check api_result.errors (from http.py parsing)
            if api_result.errors:
                for sku_key, msgs in api_result.errors.items():
                    if sku_key not in per_sku_errors:
                        per_sku_errors[sku_key] = msgs

        if api_result.ok:
            attempt_log["success"] = True
            attempt_log["skus_updated"] = skus_updated
            result.attempts.append(attempt_log)
            result.success = True
            result.skus_updated = skus_updated
            result.skus_errors = per_sku_errors
            for sku_key, msgs in per_sku_errors.items():
                result.errors.append(f"{sku_key}: {'; '.join(msgs)}")
            break
        else:
            attempt_log["success"] = False
            attempt_log["skus_errors"] = per_sku_errors
            attempt_log["api_error"] = api_result.error
            attempt_log["http_status"] = api_result.status_code
            result.attempts.append(attempt_log)

            # Determine if this is a SKU-not-found scenario (retryable)
            has_sku_not_found = any(
                any("not found" in e.lower() or "sku not found" in e.lower()
                    for e in errs)
                for errs in per_sku_errors.values()
            ) or (
                api_result.error and (
                    "not found" in api_result.error.lower()
                    or "sku not found" in api_result.error.lower()
                )
            )

            if has_sku_not_found and attempt < max_attempts - 1:
                # Retry on next loop iteration
                continue
            elif has_sku_not_found:
                # All retries exhausted — show per-SKU errors
                result.success = False
                result.skus_errors = per_sku_errors
                for sku_key, msgs in per_sku_errors.items():
                    result.errors.append(f"{sku_key}: {'; '.join(msgs)}")
                if not result.errors:
                    result.errors.append(api_result.error or "Sku not found after retries")
            else:
                # Non-retryable error
                result.success = False
                result.skus_errors = per_sku_errors
                result.errors.append(api_result.error or f"HTTP {api_result.status_code}")
            break

    if args.save:
        save_payload = {
            "dry_run": result.dry_run,
            "skus": skus,
            "attempts": result.attempts,
            "final_success": result.success,
            "errors": result.errors,
        }
        if last_api_result:
            save_payload["final_response"] = last_api_result.data if isinstance(last_api_result.data, (dict, list)) else {}
            save_payload["final_raw_body"] = last_api_result.raw_body[:50000]
        write_state_json(store, save_payload, "stock", "updates", filename=f"set.{_now()}.json")

    _report_stock_set(result, skus, fmt)
    return 0 if result.success else 1


def _report_stock_set(result: StockResult, skus: list[dict], fmt: str):
    if result.dry_run:
        headers = ["SKU", "Quantity"]
        rows = [[s["sku"], str(s["quantity"])] for s in skus]
        print(
            format_output(
                {"dry_run": True, "skus": skus},
                fmt,
                title="Stock Set (DRY RUN — pass --apply to execute)",
                headers=headers,
                rows=rows,
            )
        )
    else:
        # Build per-SKU result rows
        sku_results: list[dict] = []
        for s in skus:
            sku_key = s["sku"]
            qty = s["quantity"]
            updated = any(
                u.get("sku") == sku_key and u.get("quantity") == qty
                for u in result.skus_updated
            )
            has_error = sku_key in result.skus_errors
            if updated:
                status = str(True)
                icon = "✅"
            elif has_error:
                status = "; ".join(result.skus_errors[sku_key])
                icon = f"❌ {status}"
            else:
                status = "unknown"
                icon = "⚠️"
            sku_results.append({"sku": sku_key, "quantity": qty, "success": updated, "status": status})

        output = {
            "success": result.success,
            "dry_run": False,
            "attempt_count": len(result.attempts),
            "attempts": result.attempts,
            "skus": sku_results,
            "errors": result.errors,
        }

        if fmt == "json":
            import json as _json
            print(_json.dumps(output, ensure_ascii=False, indent=2))
        else:
            # Table/md format: show attempt summary as text prefix
            if len(result.attempts) > 1:
                print(f"Attempts: {len(result.attempts)}")
                for att in result.attempts:
                    icon = "✅" if att["success"] else "❌"
                    errs = "; ".join(
                        f"{k}: {'; '.join(v)}" for k, v in att.get("skus_errors", {}).items()
                    ) or att.get("api_error", "")
                    print(f"  {icon} Attempt {att['attempt']}: {errs[:100]}")
                print()

            headers = ["SKU", "Quantity", "Result"]
            rows = [[r["sku"], str(r["quantity"]), "✅" if r["success"] else f"❌ {r['status']}"] for r in sku_results]
            print(
                format_output(
                    output,
                    fmt,
                    title="Stock Set Result",
                    headers=headers,
                    rows=rows,
                )
            )


def run_stock_verify(args) -> int:
    """Execute stock verify command."""
    store = args.store
    fmt = args.format

    client = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = client.authenticate()
    if not auth_result.ok:
        print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
        return 1

    if args.sku:
        result = client.get_stock_by_sku(args.sku)
        data = result.data if isinstance(result.data, (dict, list)) else {}
    else:
        result = client.get_stock({"limit": "50"})
        data = result.data if isinstance(result.data, dict) else {}

    if not result.ok:
        print(format_output({"error": result.error}, fmt))
        return 1

    if args.save:
        write_state_json(store, data, "stock",
                         filename="verify.latest.json")

    # Format output
    if isinstance(data, dict):
        items = data.get("data", [])
        headers = ["SKU", "Quantity", "Status"]
        rows = []
        for item in items:
            rows.append([
                str(item.get("sku", "")),
                str(item.get("quantity", "")),
                str(item.get("status", "")),
            ])
        print(
            format_output(
                data,
                fmt,
                title=f"Stock Verify ({len(items)} items)",
                headers=headers,
                rows=rows,
            )
        )
    else:
        print(format_output(data, fmt))

    return 0


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
