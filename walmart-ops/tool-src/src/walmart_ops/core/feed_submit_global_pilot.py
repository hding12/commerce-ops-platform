from __future__ import annotations

from datetime import datetime, timezone
import json

from walmart_ops.core.environment_gate import require_confirm_live_write
from walmart_ops.core.feed_builder import FeedBuilderError, build_feed_payload
from walmart_ops.core.feed_xml import build_feed_header_values
from walmart_ops.runtime.feed_state_store_global_pilot import (
    GlobalPilotFeedStateStore,
)
from walmart_ops.runtime.listing_draft_store import ListingDraftStore
from walmart_ops.walmart.feeds import FeedsApiError, submit_feed_global_json_file


_ALLOWED_PRODUCT_KEY = "shawl-acrylic-black-001"


class GlobalPilotFeedSubmitError(Exception):
    """Raised when the isolated Walmart Global pilot submit fails."""


def submit_item_feed_global_pilot(
    product_key: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, object]:
    """Submit the isolated Walmart Global pilot feed for the shawl product."""
    if environment != "production":
        raise GlobalPilotFeedSubmitError(
            "Walmart Global pilot submit is production only. "
            "Pass --environment production --confirm-live-write."
        )

    require_confirm_live_write(environment, confirm_live_write)

    if product_key != _ALLOWED_PRODUCT_KEY:
        raise GlobalPilotFeedSubmitError(
            f"Walmart Global pilot only supports {_ALLOWED_PRODUCT_KEY} in v1."
        )

    draft_store = ListingDraftStore(store_key, environment, workspace_dir)
    if not draft_store.exists(product_key):
        raise GlobalPilotFeedSubmitError(
            f"No listing draft for {product_key}. Run `walmart-ops publish prepare` first."
        )

    draft = draft_store.read(product_key)
    if not draft.get("walmart_raw_contract"):
        raise GlobalPilotFeedSubmitError(
            f"Listing draft for {product_key} is missing walmart_raw_contract."
        )

    try:
        payload = build_feed_payload(
            product_key, store_key, environment, workspace_dir, draft=draft
        )
    except FeedBuilderError as exc:
        raise GlobalPilotFeedSubmitError(str(exc)) from exc

    if payload.get("transport_format") != "json":
        raise GlobalPilotFeedSubmitError(
            "Walmart Global pilot requires raw-contract JSON feed payload."
        )

    feed_type = str(payload.get("feed_type", "MP_ITEM_INTL"))
    items = payload.get("items", [])
    if not isinstance(items, list) or not items:
        raise GlobalPilotFeedSubmitError(
            f"Feed payload for {product_key} has no items."
        )

    feed_body = {
        "MPItemFeedHeader": build_feed_header_values(),
        "MPItem": items,
    }
    debug_snippet = json.dumps(feed_body, ensure_ascii=False)[:500]

    try:
        api_response = submit_feed_global_json_file(
            feed_body, feed_type, store_key, environment, workspace_dir
        )
    except FeedsApiError as exc:
        raise GlobalPilotFeedSubmitError(str(exc)) from exc

    feed_id = api_response.get("feedId") or api_response.get("feed_id")
    if not feed_id:
        raise GlobalPilotFeedSubmitError(
            f"Global pilot feed submit response missing feedId: {api_response}"
        )

    state = GlobalPilotFeedStateStore.new_submission(
        product_key, feed_type, str(feed_id)
    )
    state["submitted_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state["api_response"] = api_response
    state["feed_json_snippet"] = debug_snippet
    state["transport_contract"] = "multipart_json_file"
    state["request_contract"] = {
        "endpoint": f"/v3/feeds?feedType={feed_type}",
        "content_type": "multipart/form-data",
        "file_content_type": "application/json",
        "global_version": "3.1",
    }

    GlobalPilotFeedStateStore(store_key, environment, workspace_dir).write(
        product_key, state
    )
    return state
