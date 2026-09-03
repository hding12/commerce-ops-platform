"""Endpoint probe utilities for Walmart Chile Marketplace.

Probes send live HTTP requests to Walmart API endpoints with the current
auth/header model and return structured ``ProbeResult`` objects.

Uses ``http_transport`` (urllib3) instead of ``requests`` so that probe
results match the live production transport path.
"""

from __future__ import annotations

from typing import Any

from walmart_ops.walmart.auth import build_marketplace_api_headers, derive_base_url, load_app_secret
from walmart_ops.walmart.http_transport import (
    TransportError,
    _request,
    http_get,
    http_post_form,
    http_post_json,
    http_put_json,
)


class ProbeResult:
    """Result of a single endpoint probe."""

    def __init__(
        self,
        label: str,
        url: str,
        headers: dict[str, str],
        status_code: int,
        body_preview: str,
        error: str | None = None,
    ) -> None:
        self.label = label
        self.url = url
        self.headers = headers
        self.status_code = status_code
        self.body_preview = body_preview
        self.error = error

    def to_dict(self, safe: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {
            "label": self.label,
            "url": self.url,
            "header_keys": sorted(self.headers.keys()),
            "status_code": self.status_code,
            "body_preview": self.body_preview[:300],
        }
        if self.error:
            d["error"] = self.error
        return d


def probe_auth_token(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> ProbeResult:
    """Probe the OAuth2 token endpoint with token-request headers."""
    secret = load_app_secret(store_key, environment, workspace_dir)
    env = environment or secret.get("environment", "sandbox")
    base_url = derive_base_url(env)
    url = f"{base_url}/v3/token"

    from walmart_ops.walmart.auth import build_token_request_headers
    headers = build_token_request_headers(secret["client_id"], secret["client_secret"])
    safe_headers = dict(headers)
    if "Authorization" in safe_headers:
        safe_headers["Authorization"] = safe_headers["Authorization"][:15] + "..."

    try:
        resp = http_post_form(url, data={"grant_type": "client_credentials"},
                               headers=headers, timeout=15)
        return ProbeResult(
            label="auth-token",
            url=url,
            headers=safe_headers,
            status_code=resp.status_code,
            body_preview=resp.text[:300],
        )
    except Exception as exc:
        return ProbeResult(
            label="auth-token",
            url=url,
            headers=safe_headers,
            status_code=0,
            body_preview="",
            error=str(exc),
        )


def probe_api_endpoint(
    label: str,
    path: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    method: str = "GET",
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    data_body: str | None = None,
) -> ProbeResult:
    """Probe a Walmart Marketplace API endpoint with business API headers.

    Supports GET (with query params), POST (with query params + optional
    JSON body or raw data body), and PUT.
    """
    secret = load_app_secret(store_key, environment, workspace_dir)
    env = environment or secret.get("environment", "sandbox")
    base_url = derive_base_url(env)
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"

    headers = build_marketplace_api_headers(store_key, environment, workspace_dir)
    safe_headers = dict(headers)
    if "Authorization" in safe_headers:
        safe_headers["Authorization"] = safe_headers["Authorization"][:15] + "..."
    if "WM_SEC.ACCESS_TOKEN" in safe_headers:
        safe_headers["WM_SEC.ACCESS_TOKEN"] = safe_headers["WM_SEC.ACCESS_TOKEN"][:12] + "..."

    try:
        if method.upper() == "GET":
            resp = http_get(url, params=params, headers=headers, timeout=15)
        elif method.upper() == "PUT":
            headers["Content-Type"] = "application/json"
            resp = http_put_json(url, json_body=json_body, headers=headers, timeout=15)
        elif data_body is not None:
            body_bytes = data_body.encode("utf-8") if isinstance(data_body, str) else data_body
            resp = _request("POST", url, body=body_bytes, headers=headers, timeout=15)
        elif json_body is not None:
            headers["Content-Type"] = "application/json"
            resp = http_post_json(url, json_body=json_body, headers=headers, timeout=15)
        else:
            resp = http_post_form(url, headers=headers, timeout=15)
        return ProbeResult(
            label=label,
            url=url,
            headers=safe_headers,
            status_code=resp.status_code,
            body_preview=resp.text[:300],
        )
    except Exception as exc:
        return ProbeResult(
            label=label,
            url=url,
            headers=safe_headers,
            status_code=0,
            body_preview="",
            error=str(exc),
        )


def discover_endpoints(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Probe multiple known endpoint patterns to discover which are live."""
    results: list[ProbeResult] = []

    # ── Taxonomy candidates ────────────────────────────────────────────
    taxonomy_params_set = [
        {},
        {"version": "v3"},
        {"feedType": "MP_ITEM_INTL"},
        {"version": "v3", "feedType": "MP_ITEM_INTL"},
    ]
    for path, label_prefix in [
        ("/v3/taxonomy", "taxonomy-v3"),
        ("/v3/items/taxonomy", "taxonomy-items-v3"),
        ("/v3/categories", "categories-v3"),
    ]:
        for p in taxonomy_params_set:
            r = probe_api_endpoint(f"{label_prefix}@{p}", path, store_key, environment, workspace_dir, params=p)
            results.append(r)
            if r.status_code == 200:
                break
        else:
            continue
        break

    # ── Spec candidates ────────────────────────────────────────────────
    spec_payload = {
        "sku": "probe-dummy-sku",
        "productType": "shawl",
        "productName": "Dummy",
    }
    for path_template, label in [
        ("/v3/items/walmart/item-spec/shawl/4.1", "spec-walmart-v3-GET"),
        ("/v3/items/item-spec/shawl/4.1", "spec-items-v3-GET"),
        ("/v3/item-spec/shawl/4.1", "spec-v3-GET"),
        ("/v3/spec/shawl/4.1", "spec-simple-v3-GET"),
    ]:
        r = probe_api_endpoint(label, path_template, store_key, environment, workspace_dir)
        results.append(r)
        if r.status_code == 200:
            break

    for path_template, label in [
        ("/v3/items/walmart/item-spec", "spec-walmart-v3-POST"),
        ("/v3/items/item-spec", "spec-items-v3-POST"),
        ("/v3/item-spec", "spec-v3-POST2"),
        ("/v3/spec", "spec-simple-v3-POST"),
    ]:
        r = probe_api_endpoint(label, path_template, store_key, environment, workspace_dir,
                                method="POST", json_body=spec_payload)
        results.append(r)
        if r.status_code in (200, 201):
            break

    # ── Feed candidates ────────────────────────────────────────────────
    for path, label in [
        ("/v3/feeds", "feeds-v3"),
    ]:
        r = probe_api_endpoint(label, path, store_key, environment, workspace_dir)
        results.append(r)

    return [r.to_dict() for r in results]
