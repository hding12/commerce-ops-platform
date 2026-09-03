"""Feed submission and status tracking for Walmart Chile Marketplace.

Submits item feeds via multipart/form-data, polls feed status, and
retrieves item-level status.  Uses ``http_transport`` (urllib3) instead
of ``requests``.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from walmart_ops.walmart.api_client import ApiClient
from walmart_ops.walmart.auth import (
    build_global_marketplace_api_headers,
    build_marketplace_api_headers,
)
from walmart_ops.walmart.http_transport import (
    TransportError,
    http_get,
    http_post_json,
    http_post_multipart,
)


class FeedsApiError(Exception):
    """Raised when feed API calls fail."""


def submit_feed(
    feed_xml: str,
    feed_type: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Submit an item feed to Walmart Chile.

    POST ``/v3/feeds?feedType=<feed_type>`` with the XML payload
    as ``multipart/form-data``.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    path = f"/v3/feeds?feedType={feed_type}"

    fields = {
        "file": (f"{feed_type}.xml", feed_xml.encode("utf-8"), "application/xml"),
    }

    try:
        auth_headers = build_marketplace_api_headers(store_key, environment, workspace_dir)
        auth_headers["Accept"] = "application/json"
        url = client._full_url(path)
        resp = http_post_multipart(
            url, fields=fields, headers=auth_headers, timeout=client._timeout
        )
    except Exception as exc:
        raise FeedsApiError(f"Feed submit request failed: {exc}") from exc

    if resp.status_code >= 400:
        raise FeedsApiError(
            f"Feed submit returned HTTP {resp.status_code}: {resp.text[:1000]}"
        )

    try:
        return resp.json() if resp.content else {}
    except ValueError:
        return {"raw_response": resp.text}


def submit_feed_json(
    feed_payload: dict[str, Any],
    feed_type: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Submit a raw JSON item feed to Walmart Chile.

    POST ``/v3/feeds?feedType=<feed_type>`` with an
    ``application/json`` body.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    path = f"/v3/feeds?feedType={feed_type}"

    try:
        auth_headers = build_marketplace_api_headers(store_key, environment, workspace_dir)
        auth_headers["Accept"] = "application/json"
        auth_headers["Content-Type"] = "application/json"
        url = client._full_url(path)
        resp = http_post_json(
            url, json_body=feed_payload, headers=auth_headers, timeout=client._timeout
        )
    except Exception as exc:
        raise FeedsApiError(f"Feed submit request failed: {exc}") from exc

    if resp.status_code >= 400:
        raise FeedsApiError(
            f"Feed submit returned HTTP {resp.status_code}: {resp.text[:1000]}"
        )

    try:
        return resp.json() if resp.content else {}
    except ValueError:
        return {"raw_response": resp.text}


def submit_feed_global_json_file(
    feed_payload: dict[str, Any],
    feed_type: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Submit a Global pilot item feed as a JSON file attachment."""
    client = ApiClient(store_key, environment, workspace_dir)
    path = f"/v3/feeds?feedType={feed_type}"
    json_bytes = json.dumps(feed_payload, ensure_ascii=False).encode("utf-8")

    fields = {
        "file": (f"{feed_type}.json", json_bytes, "application/json"),
    }

    try:
        auth_headers = build_global_marketplace_api_headers(
            store_key, environment, workspace_dir
        )
        auth_headers["Accept"] = "application/json"
        url = client._full_url(path)
        resp = http_post_multipart(
            url, fields=fields, headers=auth_headers, timeout=client._timeout
        )
    except Exception as exc:
        raise FeedsApiError(f"Global pilot feed submit request failed: {exc}") from exc

    if resp.status_code >= 400:
        raise FeedsApiError(
            f"Global pilot feed submit returned HTTP {resp.status_code}: "
            f"{resp.text[:1000]}"
        )

    try:
        return resp.json() if resp.content else {}
    except ValueError:
        return {"raw_response": resp.text}


def get_feed_status(
    feed_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Poll the status of a submitted feed.

    GET ``/v3/feeds?feedId=<feedId>``.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    try:
        return client.get("/v3/feeds", params={"feedId": feed_id})
    except Exception as exc:
        raise FeedsApiError(f"Feed status request failed: {exc}") from exc


def get_feed_status_global(
    feed_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Poll Global pilot feed status using Global headers.

    Tries ``/v3/feeds/{feed_id}`` first, then falls back to
    ``/v3/feeds?feedId=<feed_id>`` for compatibility.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    auth_headers = build_global_marketplace_api_headers(
        store_key, environment, workspace_dir
    )
    auth_headers["Accept"] = "application/json"

    direct_url = client._full_url(f"/v3/feeds/{quote(feed_id, safe='')}")
    try:
        resp = http_get(
            direct_url,
            params={"includeDetails": "true"},
            headers=auth_headers,
            timeout=client._timeout,
        )
        if resp.status_code < 400:
            return resp.json() if resp.content else {}
    except TransportError as exc:
        raise FeedsApiError(f"Global feed status request failed: {exc}") from exc

    fallback_url = client._full_url("/v3/feeds")
    try:
        resp = http_get(
            fallback_url,
            params={"feedId": feed_id, "includeDetails": "true"},
            headers=auth_headers,
            timeout=client._timeout,
        )
    except TransportError as exc:
        raise FeedsApiError(f"Global feed status request failed: {exc}") from exc

    if resp.status_code >= 400:
        raise FeedsApiError(
            f"Global feed status returned HTTP {resp.status_code}: {resp.text[:1000]}"
        )

    try:
        return resp.json() if resp.content else {}
    except ValueError:
        return {"raw_response": resp.text}


def get_feeds_by_type(
    feed_type: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """List recent feeds by feed type, for fallback feedId lookup."""
    client = ApiClient(store_key, environment, workspace_dir)
    try:
        return client.get("/v3/feeds", params={"feedType": feed_type, "limit": str(limit)})
    except Exception as exc:
        raise FeedsApiError(f"Feeds by type request failed: {exc}") from exc


def get_item_status(
    sku: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Get the remote status of an item by SKU.

    GET ``/v3/items/{sku}``.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    path = f"/v3/items/{sku}"
    try:
        return client.get(path)
    except Exception as exc:
        raise FeedsApiError(f"Item status request failed: {exc}") from exc


def get_feed_error_summary(
    feed_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Fetch error item details for a submitted feed.

    GET ``/v3/feeds/error/{feedId}/items`` — feedId is URL-encoded
    to handle ``@`` characters common in Walmart feed IDs.

    Returns the raw JSON response (schema is endpoint-specific).
    Raises ``FeedsApiError`` on HTTP or transport failure.
    """
    client = ApiClient(store_key, environment, workspace_dir)
    encoded = quote(feed_id, safe="")
    path = f"/v3/feeds/error/{encoded}/items"
    try:
        return client.get(path)
    except Exception as exc:
        raise FeedsApiError(f"Feed error summary request failed: {exc}") from exc


def get_feed_error_summary_global(
    feed_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Fetch Global pilot error item details using Global headers."""
    client = ApiClient(store_key, environment, workspace_dir)
    encoded = quote(feed_id, safe="")
    path = f"/v3/feeds/error/{encoded}/items"
    url = client._full_url(path)
    auth_headers = build_global_marketplace_api_headers(
        store_key, environment, workspace_dir
    )
    auth_headers["Accept"] = "application/json"

    try:
        resp = http_get(url, headers=auth_headers, timeout=client._timeout)
    except TransportError as exc:
        raise FeedsApiError(
            f"Global feed error summary request failed: {exc}"
        ) from exc

    if resp.status_code >= 400:
        raise FeedsApiError(
            f"Global feed error summary returned HTTP {resp.status_code}: "
            f"{resp.text[:1000]}"
        )

    try:
        return resp.json() if resp.content else {}
    except ValueError:
        return {"raw_response": resp.text}
