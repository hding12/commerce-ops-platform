from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from walmart_ops.runtime.feed_state_store import FeedStateStore
from walmart_ops.walmart.feeds import (
    FeedsApiError,
    get_feed_error_summary,
    get_feed_status,
    get_feeds_by_type,
    get_item_status,
)
from walmart_ops.walmart.items import get_item_by_sku


class FeedMonitorError(Exception):
    """Raised when feed monitoring fails."""


# ── Feed status extraction ────────────────────────────────────────────────

_FEED_STATUS_MAP: dict[str, str] = {
    "RECEIVED": "RECEIVED",
    "INPROGRESS": "INPROGRESS",
    "PROCESSED": "PROCESSED",
    "ERROR": "ERROR",
    "PUBLISHED": "PUBLISHED",
    "UNPUBLISHED": "UNPUBLISHED",
}


def _extract_feed_status(feed_status_response: dict[str, Any]) -> str:
    """Extract the real feed business status from a Walmart feed list response.

    The Walmart ``/v3/feeds?feedId=...`` endpoint returns a list response
    with this shape::

        {
            "status": "OK",                           # transport-level
            "payload": {
                "totalResults": 0 | 1,
                "results": {
                    "feed": [
                        {
                            "feedStatus": "RECEIVED",
                            ...
                        }
                    ]
                }
            }
        }

    Rules:
    - ``totalResults == 0`` → ``"not_found"``
    - ``totalResults > 0`` → extract ``feedStatus`` from first feed result
    - Fallback to ``"UNKNOWN"`` if structure is unrecognized
    """
    payload = feed_status_response.get("payload", {})
    total = payload.get("totalResults", 0)

    if total == 0:
        return "not_found"

    results = payload.get("results", {})
    feeds = results.get("feed", []) if isinstance(results, dict) else []
    if not feeds:
        return "UNKNOWN"

    first = feeds[0] if isinstance(feeds, list) else feeds
    raw = first.get("feedStatus", "") if isinstance(first, dict) else ""
    return _FEED_STATUS_MAP.get(raw.upper(), raw)


def _find_feed_by_id_in_scan(
    scan_response: dict[str, Any], target_feed_id: str
) -> str | None:
    """Search a feed-type scan response for *target_feed_id*.

    Returns the ``feedStatus`` if found, else ``None``.
    """
    payload = scan_response.get("payload", {})
    results = payload.get("results", {})
    feeds = results.get("feed", []) if isinstance(results, dict) else []
    if not isinstance(feeds, list):
        return None
    for entry in feeds:
        if isinstance(entry, dict) and entry.get("feedId") == target_feed_id:
            return entry.get("feedStatus", "UNKNOWN")
    return None


def monitor_feed(
    product_key: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    check_item: bool = True,
) -> dict[str, Any]:
    """Poll feed status for *product_key* and update persisted state.

    Steps:
    1. Load current feed state from workspace
    2. Try direct lookup: ``GET /v3/feeds?feedId=<feedId>``
    3. If not found, fallback scan: ``GET /v3/feeds?feedType=<feed_type>``
       and match by feedId
    4. Parse status and persist
    5. If feed is ``PROCESSED`` and ``check_item=True``, also query item status

    The ``lookup_mode`` field in state evidence distinguishes:
    - ``by_feed_id`` — direct hit
    - ``by_feed_type_scan`` — found via scan fallback
    """
    store = FeedStateStore(store_key, environment, workspace_dir)
    if not store.exists(product_key):
        raise FeedMonitorError(
            f"No feed state for {product_key}. "
            f"Run `walmart-ops publish submit-feed` first."
        )

    state = store.read(product_key)
    feed_id = state.get("feed_id")
    if not feed_id:
        raise FeedMonitorError(f"Feed state for {product_key} has no feed_id")

    # 2a. Try direct feedId lookup
    try:
        feed_status = get_feed_status(feed_id, store_key, environment, workspace_dir)
    except FeedsApiError as exc:
        raise FeedMonitorError(str(exc)) from exc

    wfs = _extract_feed_status(feed_status)
    lookup_mode = "by_feed_id"

    # 2b. Fallback to feed-type scan if direct lookup missed
    if wfs == "not_found":
        feed_type = state.get("feed_type", "MP_ITEM_INTL")
        try:
            scan = get_feeds_by_type(feed_type, store_key, environment, workspace_dir)
            scan_status = _find_feed_by_id_in_scan(scan, feed_id)
            if scan_status is not None:
                wfs = _FEED_STATUS_MAP.get(scan_status.upper(), scan_status)
                feed_status = scan  # use the scan response as evidence
                lookup_mode = "by_feed_type_scan"
            else:
                wfs = "submitted_unverified"
                lookup_mode = "by_feed_id+by_feed_type_scan:both_missed"
        except FeedsApiError:
            wfs = "submitted_unverified"
            lookup_mode = "by_feed_id+by_feed_type_scan:scan_error"

    # 3. Update state
    state["status"] = wfs
    state["feed_status_response"] = feed_status
    state["lookup_mode"] = lookup_mode

    # Track check history
    checks = state.setdefault("status_checks", [])
    checks.append({
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "feed_status": wfs,
    })
    state["status_checks"] = checks

    # 4. If processed, optionally check item status
    if wfs.upper() in ("PROCESSED", "PUBLISHED") and check_item:
        sku = product_key
        try:
            item_data = get_item_status(sku, store_key, environment, workspace_dir)
            state["item_status"] = item_data.get(
                "publishedStatus", item_data.get("status", "UNKNOWN")
            )
            state["item_status_response"] = item_data
        except FeedsApiError as exc:
            state["item_status"] = f"ERROR: {exc}"

    # 5. Auto-fetch error summary for terminal non-ok states
    if wfs.upper() in ("ERROR", "PROCESSED", "PUBLISHED"):
        _fetch_feed_error_summary(state, feed_id, store_key, environment, workspace_dir)

    store = FeedStateStore(store_key, environment, workspace_dir)
    store.write(product_key, state)

    return state


# ── Feed error summary (best-effort diagnostic) ───────────────────────────


def _fetch_feed_error_summary(
    state: dict[str, Any],
    feed_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Best-effort fetch of feed error summary.

    Writes ``feed_error_summary_*`` fields to *state*.
    Never raises — failures are recorded as ``feed_error_summary_status="error"``.

    Status rules:
    - ``ok``: response has meaningful content (payload with keys/rows,
      or non-empty errors/items list)
    - ``empty``: response has no meaningful content (empty payload,
      empty errors/items, or missing all keys)
    - ``error``: API call failed
    """
    from datetime import datetime, timezone

    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Clear stale error field before attempting
    state.pop("feed_error_summary_error", None)
    try:
        raw = get_feed_error_summary(feed_id, store_key, environment, workspace_dir)
        # Determine if response has actual content, not just empty keys
        if _has_meaningful_error_content(raw):
            state["feed_error_summary_status"] = "ok"
        else:
            state["feed_error_summary_status"] = "empty"
        state["feed_error_summary_response"] = raw
        state["feed_error_summary_checked_at"] = ts
    except Exception as exc:
        state["feed_error_summary_status"] = "error"
        state["feed_error_summary_error"] = str(exc)
        state["feed_error_summary_checked_at"] = ts
    return state


def _has_meaningful_error_content(raw: dict[str, Any]) -> bool:
    """Check if the error summary response has real content.

    ``{"payload": {}}`` → False (empty payload dict)
    ``{"payload": {"totalResults": 0}}`` → False
    ``{"errors": []}`` → False
    ``{"errors": [{"sku": "s1", "error": "bad"}]}`` → True
    ``{"payload": {"totalResults": 1, "results": {"item": [...]}}}`` → True
    """
    if not raw:
        return False

    # If payload exists, it takes precedence over top-level helpers like
    # pagination metadata or an empty errors list.
    payload = raw.get("payload")
    if isinstance(payload, dict):
        total = payload.get("totalResults")
        if isinstance(total, (int, float)):
            return total > 0

        results = payload.get("results")
        if isinstance(results, list):
            return bool(results)
        if isinstance(results, dict):
            return any(bool(v) for v in results.values())
        return bool(payload)

    # A top-level errors key still counts as a reachable, non-empty
    # diagnostic response for backward compatibility with existing flows.
    if "errors" in raw:
        return True

    # Check items list — must be non-empty
    items = raw.get("items")
    if isinstance(items, list) and items:
        return True

    # Any other top-level key with a truthy value counts
    for key in ("payload", "errors", "items"):
        if key in raw:
            continue  # already handled above
    for k, v in raw.items():
        if v:
            return True

    return False


# ── Watch feed (polling loop) ──────────────────────────────────────────────

_TERMINAL_FEED_STATUSES = {"RECEIVED", "INPROGRESS", "PROCESSED", "ERROR", "PUBLISHED", "UNPUBLISHED"}


def watch_feed(
    product_key: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    max_attempts: int = 10,
    interval_seconds: int = 30,
    check_item: bool = True,
) -> dict[str, Any]:
    """Poll feed status in a loop until convergence or timeout.

    Each attempt:
    1. ``by_feed_id`` — direct lookup
    2. If miss: ``by_feed_type_scan`` — scan + feedId match
    3. Record attempt evidence

    Stops when a real business status is reached, or after
    ``max_attempts`` → ``submitted_unverified_timeout``.
    """
    store = FeedStateStore(store_key, environment, workspace_dir)

    for attempt in range(1, max_attempts + 1):
        state = store.read(product_key) if store.exists(product_key) else {}
        feed_id = state.get("feed_id")

        if not feed_id:
            state["status"] = "no_feed_id"
            store.write(product_key, state)
            return state

        # Try direct + fallback
        try:
            feed_status = get_feed_status(feed_id, store_key, environment, workspace_dir)
        except FeedsApiError as exc:
            state.setdefault("watch_attempts", []).append({
                "attempt": attempt,
                "error": str(exc),
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            store.write(product_key, state)
            time.sleep(interval_seconds)
            continue

        wfs = _extract_feed_status(feed_status)
        lookup_mode = "by_feed_id"

        if wfs == "not_found":
            feed_type = state.get("feed_type", "MP_ITEM_INTL")
            try:
                scan = get_feeds_by_type(feed_type, store_key, environment, workspace_dir)
                scan_status = _find_feed_by_id_in_scan(scan, feed_id)
                if scan_status is not None:
                    wfs = _FEED_STATUS_MAP.get(scan_status.upper(), scan_status)
                    feed_status = scan
                    lookup_mode = "by_feed_type_scan"
                else:
                    wfs = "not_found"
                    lookup_mode = "by_feed_id+by_feed_type_scan:both_missed"
            except FeedsApiError:
                wfs = "submitted_unverified"
                lookup_mode = "by_feed_id+by_feed_type_scan:scan_error"

        state["status"] = wfs
        state["feed_status_response"] = feed_status
        state["lookup_mode"] = lookup_mode
        state.setdefault("watch_attempts", []).append({
            "attempt": attempt,
            "status": wfs,
            "lookup_mode": lookup_mode,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        store.write(product_key, state)

        # If reached a real terminal business status, stop
        if wfs.upper() in _TERMINAL_FEED_STATUSES:
            # Auto-fetch error summary for ERROR/PROCESSED
            if wfs.upper() in ("ERROR", "PROCESSED", "PUBLISHED"):
                _fetch_feed_error_summary(state, feed_id, store_key, environment, workspace_dir)
                store.write(product_key, state)
            if wfs.upper() in ("PROCESSED", "PUBLISHED") and check_item:
                try:
                    item_data = get_item_status(product_key, store_key, environment, workspace_dir)
                    state["item_status"] = item_data.get(
                        "publishedStatus", item_data.get("status", "UNKNOWN")
                    )
                    state["item_status_response"] = item_data
                    store.write(product_key, state)
                except FeedsApiError:
                    pass
            return state

        # Wait before next attempt
        time.sleep(interval_seconds)

    # Timeout after max_attempts — try item-existence fallback
    state["status"] = "submitted_unverified_timeout"
    try:
        item = get_item_by_sku(product_key, store_key, environment, workspace_dir)
        if isinstance(item, dict) and item.get("sku") == product_key:
            state["item_exists"] = True
            state["publishedStatus"] = item.get("publishedStatus")
            state["lifecycleStatus"] = item.get("lifecycleStatus")
            state["status"] = "item_found_untracked"
    except Exception:
        pass
    store.write(product_key, state)
    return state
