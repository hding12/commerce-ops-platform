"""Shared HTTP transport layer for Walmart Chile Marketplace API.

Replaces ``requests`` with ``urllib3.PoolManager`` to work around
SSL/EOF issues observed on macOS / Python / LibreSSL with requests.

Design principles:
- Single ``PoolManager`` instance (no per-request setup)
- TLS verification ON (never ``verify=False``)
- No automatic retries (``retries=False``)
- Explicit content-type handling (no guessing)
- Clean error wrapping into ``TransportError``
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

import urllib3
from urllib3.filepost import encode_multipart_formdata


# Reusable connection pool — one instance shared across all modules
_http = urllib3.PoolManager(retries=False)


class TransportError(Exception):
    """Raised when an HTTP transport operation fails."""


class TransportResponse:
    """Wrapper around ``urllib3.HTTPResponse`` with a ``json()`` helper."""

    def __init__(self, resp: urllib3.HTTPResponse) -> None:
        self._resp = resp

    @property
    def status_code(self) -> int:
        return self._resp.status

    @property
    def content(self) -> bytes:
        return self._resp.data

    @property
    def text(self) -> str:
        return self._resp.data.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self._resp.data)


def _request(
    method: str,
    url: str,
    fields: dict[str, Any] | None = None,
    body: bytes | str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> TransportResponse:
    """Low-level request wrapper.

    Args:
        method: HTTP method (GET, POST, PUT).
        url: Full request URL.
        fields: Form-encoded or multipart fields (urllib3 encodes).
        body: Raw request body (bytes or str). Used when ``fields`` is set.
        headers: Optional HTTP headers.
        timeout: Request timeout in seconds.
    """
    try:
        resp = _http.request(
            method,
            url,
            fields=fields,
            body=body,
            headers=headers,
            timeout=timeout,
        )
        return TransportResponse(resp)
    except urllib3.exceptions.HTTPError as exc:
        raise TransportError(f"{method} {url} failed: {exc}") from exc


def http_get(
    url: str,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> TransportResponse:
    """Perform an HTTP GET request.

    Args:
        url: Base URL.
        params: Query parameters appended to the URL.
        headers: Request headers.
        timeout: Request timeout.
    """
    if params:
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.urlencode(params, doseq=True)
        url = urllib.parse.urlunparse(parsed._replace(query=query))
    return _request("GET", url, headers=headers, timeout=timeout)


_FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"


def http_post_form(
    url: str,
    data: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> TransportResponse:
    """Perform an ``application/x-www-form-urlencoded`` POST.

    Body encoding and ``Content-Type`` header are managed by this function.
    Callers must NOT set ``Content-Type`` in *headers*.

    Args:
        url: Full request URL.
        data: Form fields, url-encoded into the body by this function.
        headers: Request headers. If present, ``Content-Type`` is validated
                 against ``application/x-www-form-urlencoded`` and merged;
                 a conflicting value raises ``TransportError``.
        timeout: Request timeout.

    Raises:
        TransportError: If *headers* contain a ``Content-Type`` that is
            not ``application/x-www-form-urlencoded``.
    """
    req_headers: dict[str, str] = dict(headers) if headers else {}
    existing_ct = req_headers.get("Content-Type")
    if existing_ct is not None and existing_ct != _FORM_CONTENT_TYPE:
        raise TransportError(
            f"http_post_form received conflicting Content-Type: "
            f"{existing_ct!r}. Expected {_FORM_CONTENT_TYPE!r}."
        )
    req_headers["Content-Type"] = _FORM_CONTENT_TYPE

    body_bytes: bytes | None = None
    if data:
        body_bytes = urllib.parse.urlencode(data, doseq=True).encode("utf-8")

    return _request("POST", url, body=body_bytes, headers=req_headers, timeout=timeout)


def http_post_json(
    url: str,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> TransportResponse:
    """Perform a ``Content-Type: application/json`` POST.

    Args:
        url: Full request URL.
        json_body: JSON-serialisable dict for the request body.
        headers: Request headers. ``Content-Type: application/json``
                 must be set explicitly in headers.
        timeout: Request timeout.
    """
    body = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body else b"{}"
    return _request("POST", url, body=body, headers=headers, timeout=timeout)


def http_put_json(
    url: str,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> TransportResponse:
    """Perform a ``Content-Type: application/json`` PUT.

    Args:
        url: Full request URL.
        json_body: JSON-serialisable dict for the request body.
        headers: Request headers. ``Content-Type: application/json``
                 must be set explicitly in headers.
        timeout: Request timeout.
    """
    body = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body else b"{}"
    return _request("PUT", url, body=body, headers=headers, timeout=timeout)


def http_post_multipart(
    url: str,
    fields: dict[str, tuple[str, bytes, str]] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> TransportResponse:
    """Perform a ``multipart/form-data`` POST.

    Args:
        url: Full request URL.
        fields: Dict mapping field name → ``(filename, data, content_type)``.
        headers: Request headers. ``Content-Type`` is set automatically
                 with the correct boundary.
        timeout: Request timeout.
    """
    if fields:
        body_bytes, content_type = encode_multipart_formdata(
            [
                (name, (filename, data, ct))
                for name, (filename, data, ct) in fields.items()
            ]
        )
        req_headers = dict(headers or {})
        req_headers["Content-Type"] = content_type
        return _request("POST", url, body=body_bytes, headers=req_headers, timeout=timeout)
    return _request("POST", url, headers=headers, timeout=timeout)
