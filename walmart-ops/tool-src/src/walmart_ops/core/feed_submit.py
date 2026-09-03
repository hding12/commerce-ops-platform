from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from walmart_ops.core.environment_gate import (
    require_confirm_live_write,
    sandbox_warning,
)
from walmart_ops.core.feed_builder import build_feed_payload, FeedBuilderError
from walmart_ops.core.feed_xml import (
    FeedContractError,
    FeedXmlError,
    build_feed_header_values,
    item_feed_xml,
    _validate_minimum_feed_contract,
)
from walmart_ops.runtime.feed_state_store import FeedStateStore
from walmart_ops.walmart.feeds import submit_feed, submit_feed_json, FeedsApiError


class FeedSubmitError(Exception):
    """Raised when feed submission fails."""


def _validate_minimum_feed_contract_json(feed_body: dict[str, Any], feed_type: str) -> None:
    """Minimal validation for raw JSON feed submissions."""
    if not isinstance(feed_body, dict):
        raise FeedSubmitError(f"JSON feed body for {feed_type} must be an object.")

    header = feed_body.get("MPItemFeedHeader")
    items = feed_body.get("MPItem")
    if not isinstance(header, dict):
        raise FeedSubmitError(
            f"JSON feed body for {feed_type} is missing MPItemFeedHeader."
        )
    if not isinstance(items, list) or not items:
        raise FeedSubmitError(
            f"JSON feed body for {feed_type} is missing non-empty MPItem array."
        )
    for field in ("subset", "locale", "sellingChannel", "processMode", "version"):
        value = header.get(field)
        if not isinstance(value, str) or not value.strip():
            raise FeedSubmitError(
                f"JSON feed body for {feed_type} has empty required MPItemFeedHeader field: {field}."
            )


def submit_item_feed(
    product_key: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, Any]:
    """Submit an item to Walmart via feed for *product_key*.

    Steps:
    1. Validate production gate
    2. Load the listing draft (must exist — run ``publish prepare`` first)
    3. Build the feed payload from the draft
    4. Serialize to XML
    5. POST to ``/v3/feeds``
    6. Persist feed state

    Returns the feed state dict including ``feed_id``.
    """
    # 0. Production gate
    if environment is None:
        raise FeedSubmitError(
            "submit-feed requires an explicit --environment.\n"
            "Pass --environment sandbox for transport smoke, or\n"
            "--environment production --confirm-live-write for live production submission."
        )

    require_confirm_live_write(environment, confirm_live_write)
    warn = sandbox_warning(environment)
    if warn:
        print(warn)

    # 1-2. Build feed payload from draft
    try:
        payload = build_feed_payload(product_key, store_key, environment, workspace_dir)
    except FeedBuilderError as exc:
        raise FeedSubmitError(str(exc)) from exc

    items = payload.get("items", [])
    if not items:
        raise FeedSubmitError(f"Feed payload for {product_key} has no items")

    feed_type = payload.get("feed_type", "MP_ITEM_INTL")
    transport_format = payload.get("transport_format", "xml")

    debug_snippet: str
    if transport_format == "json":
        feed_body = {
            "MPItemFeedHeader": build_feed_header_values(),
            "MPItem": items,
        }
        _validate_minimum_feed_contract_json(feed_body, feed_type)
        debug_snippet = json.dumps(feed_body, ensure_ascii=False)[:500]
        try:
            api_response = submit_feed_json(
                feed_body, feed_type, store_key, environment, workspace_dir
            )
        except FeedsApiError as exc:
            raise FeedSubmitError(str(exc)) from exc
    else:
        # 3. Serialize to XML
        try:
            xml_str = item_feed_xml(items, feed_type)
        except Exception as exc:
            raise FeedSubmitError(f"XML serialization failed: {exc}") from exc

        # 3b. Minimum feed contract preflight
        try:
            _validate_minimum_feed_contract(xml_str, feed_type)
        except FeedContractError as exc:
            raise FeedSubmitError(str(exc)) from exc

        debug_snippet = xml_str[:500]
        # 4. Submit via API
        try:
            api_response = submit_feed(xml_str, feed_type, store_key, environment, workspace_dir)
        except FeedsApiError as exc:
            raise FeedSubmitError(str(exc)) from exc

    feed_id = api_response.get("feedId") or api_response.get("feed_id")
    if not feed_id:
        raise FeedSubmitError(
            f"Feed submit response missing feedId: {api_response}"
        )

    # 5. Persist feed state
    state = FeedStateStore.new_submission(product_key, feed_type, feed_id)
    state["submitted_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state["api_response"] = api_response
    if transport_format == "json":
        state["feed_json_snippet"] = debug_snippet
    else:
        state["feed_xml_snippet"] = debug_snippet

    store = FeedStateStore(store_key, environment, workspace_dir)
    store.write(product_key, state)

    return state
