"""HTTP client for Walmart Chile Marketplace API.

Authentication headers are built by ``build_marketplace_api_headers()``
(single source of truth).  All business API calls go through this class.
Uses ``http_transport`` (urllib3) instead of ``requests``.
"""

from __future__ import annotations

from typing import Any

from walmart_ops.walmart.auth import build_marketplace_api_headers, derive_base_url, load_app_secret
from walmart_ops.walmart.http_transport import (
    TransportError,
    TransportResponse,
    _request,
    http_get,
    http_post_json,
    http_put_json,
)


class ApiClientError(Exception):
    """Raised on API call failures."""


class ApiClient:
    """HTTP client for Walmart Chile Marketplace API."""

    def __init__(
        self,
        store_key: str,
        environment: str | None = None,
        workspace_dir: str | None = None,
        base_url: str | None = None,
        timeout: int = 30,
    ) -> None:
        self._store_key = store_key
        self._environment = environment
        self._workspace_dir = workspace_dir
        self._timeout = timeout

        if base_url:
            self._base_url = base_url.rstrip("/")
        else:
            secret = load_app_secret(store_key, environment, workspace_dir)
            env = environment or secret.get("environment", "production")
            self._base_url = derive_base_url(env)

    def _request_headers(self) -> dict[str, str]:
        """Build auth headers via the unified builder."""
        return build_marketplace_api_headers(
            self._store_key, self._environment, self._workspace_dir
        )

    def _full_url(self, path: str) -> str:
        path = path.lstrip("/")
        return f"{self._base_url}/{path}"

    def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Perform an authenticated GET request."""
        headers = self._request_headers()
        if extra_headers:
            headers.update(extra_headers)

        url = self._full_url(path)
        try:
            resp = http_get(url, params=params, headers=headers, timeout=self._timeout)
        except TransportError as exc:
            raise ApiClientError(f"GET {url} failed: {exc}") from exc

        return self._handle_response(resp, url)

    def post(
        self,
        path: str,
        json_body: dict[str, Any] | None = None,
        data_body: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Perform an authenticated POST request.

        If ``data_body`` is provided, sends as ``application/x-www-form-urlencoded``.
        Otherwise sends as ``application/json``.
        """
        headers = self._request_headers()
        if extra_headers:
            headers.update(extra_headers)

        url = self._full_url(path)

        try:
            if data_body is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                body_bytes = data_body.encode("utf-8") if isinstance(data_body, str) else data_body
                resp = _request("POST", url, body=body_bytes, headers=headers, timeout=self._timeout)
            else:
                headers["Content-Type"] = "application/json"
                resp = http_post_json(url, json_body=json_body, headers=headers, timeout=self._timeout)
        except TransportError as exc:
            raise ApiClientError(f"POST {url} failed: {exc}") from exc

        return self._handle_response(resp, url)

    def put(
        self,
        path: str,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Perform an authenticated PUT request."""
        headers = self._request_headers()
        if extra_headers:
            headers.update(extra_headers)
        headers["Content-Type"] = "application/json"

        url = self._full_url(path)
        try:
            resp = http_put_json(url, json_body=json_body, headers=headers, timeout=self._timeout)
        except TransportError as exc:
            raise ApiClientError(f"PUT {url} failed: {exc}") from exc

        return self._handle_response(resp, url)

    @staticmethod
    def _handle_response(resp: TransportResponse, url: str) -> dict[str, Any]:
        """Parse the response, raising on non-2xx status."""
        if resp.status_code >= 400:
            body = resp.text[:1000]
            raise ApiClientError(
                f"API {url} returned HTTP {resp.status_code}: {body}"
            )

        try:
            return resp.json() if resp.content else {}
        except ValueError:
            return {"raw_response": resp.text, "status_code": resp.status_code}
