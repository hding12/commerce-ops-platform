from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from walmart_ops.core.feed_monitor import _extract_feed_status, _has_meaningful_error_content
from walmart_ops.runtime.feed_state_store_global_pilot import (
    GlobalPilotFeedStateStore,
)
from walmart_ops.walmart.feeds import (
    FeedsApiError,
    get_feed_error_summary_global,
    get_feed_status_global,
)


class GlobalPilotFeedMonitorError(Exception):
    """Raised when Walmart Global pilot monitoring fails."""


def _first_feed_entry(feed_status_response: dict[str, Any]) -> dict[str, Any]:
    if "feedStatus" in feed_status_response:
        return feed_status_response

    payload = feed_status_response.get("payload", {})
    results = payload.get("results", {})
    feeds = results.get("feed", []) if isinstance(results, dict) else []
    if isinstance(feeds, list) and feeds:
        first = feeds[0]
        if isinstance(first, dict):
            return first
    if isinstance(feeds, dict):
        return feeds
    return {}


def _extract_global_feed_status(feed_status_response: dict[str, Any]) -> str:
    if "feedStatus" in feed_status_response:
        raw = str(feed_status_response.get("feedStatus", ""))
        return raw.upper() if raw else "UNKNOWN"
    return _extract_feed_status(feed_status_response)


def _derive_diagnostic_outcome(status: str, feed_entry: dict[str, Any]) -> str:
    items_received = int(feed_entry.get("itemsReceived", 0) or 0)
    items_processing = int(feed_entry.get("itemsProcessing", 0) or 0)
    if items_received > 0 or items_processing > 0:
        return "item_ingestion_started"
    if status.upper() == "ERROR":
        return "terminal_error_before_item_ingestion"
    return "in_progress"


def monitor_feed_global_pilot(
    product_key: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Poll the isolated Walmart Global pilot feed status and persist evidence."""
    store = GlobalPilotFeedStateStore(store_key, environment, workspace_dir)
    if not store.exists(product_key):
        raise GlobalPilotFeedMonitorError(
            f"No global pilot feed state for {product_key}. "
            f"Run `walmart-ops publish submit-feed-global-pilot` first."
        )

    state = store.read(product_key)
    feed_id = state.get("feed_id")
    if not feed_id:
        raise GlobalPilotFeedMonitorError(
            f"Global pilot feed state for {product_key} has no feed_id."
        )

    try:
        status_response = get_feed_status_global(
            str(feed_id), store_key, environment, workspace_dir
        )
    except FeedsApiError as exc:
        raise GlobalPilotFeedMonitorError(str(exc)) from exc

    status = _extract_global_feed_status(status_response)
    feed_entry = _first_feed_entry(status_response)

    state["status"] = status
    state["latest_status_response"] = status_response
    state.setdefault("status_checks", []).append(
        {
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "feed_status": status,
        }
    )
    state["final_diagnostic_outcome"] = _derive_diagnostic_outcome(status, feed_entry)

    if status.upper() in ("ERROR", "PROCESSED", "PUBLISHED"):
        try:
            summary = get_feed_error_summary_global(
                str(feed_id), store_key, environment, workspace_dir
            )
            state["latest_error_summary_response"] = summary
            state["feed_error_summary_status"] = (
                "ok" if _has_meaningful_error_content(summary) else "empty"
            )
        except FeedsApiError as exc:
            state["feed_error_summary_status"] = "error"
            state["feed_error_summary_error"] = str(exc)

    store.write(product_key, state)
    return state
