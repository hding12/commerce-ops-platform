"""Minimal seller-side Mirakl HTTP client."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib import error, request


class SellerApiError(RuntimeError):
    """Raised when the seller API cannot be reached."""


@dataclass
class ApiResponse:
    status_code: int
    headers: dict[str, str]
    raw_text: str
    data: Any | None


class SellerApiClient:
    """Small JSON-first HTTP client for Ripley/Mirakl seller APIs."""

    def __init__(self, *, base_url: str, api_key: str, timeout_seconds: int = 30) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds

    def get_json(self, path: str) -> ApiResponse:
        return self._request("GET", path)

    def _request(self, method: str, path: str) -> ApiResponse:
        url = f"{self._base_url}{path}"
        req = request.Request(
            url,
            method=method,
            headers={
                "Authorization": self._api_key,
                "Accept": "application/json",
            },
        )
        try:
            with request.urlopen(req, timeout=self._timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return ApiResponse(
                    status_code=resp.status,
                    headers=dict(resp.headers.items()),
                    raw_text=raw,
                    data=_safe_json(raw),
                )
        except error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return ApiResponse(
                status_code=exc.code,
                headers=dict(exc.headers.items()),
                raw_text=raw,
                data=_safe_json(raw),
            )
        except error.URLError as exc:
            raise SellerApiError(f"{method} {url} failed: {exc.reason}") from exc


def _safe_json(raw: str) -> Any | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None
