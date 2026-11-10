"""Serve content-addressed React assets with narrow compression and cache headers."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles


_HASHED_FRONTEND_ASSET = re.compile(
    r"^/(?:static/)?frontend/assets/[A-Za-z0-9][A-Za-z0-9._-]*-[A-Za-z0-9_-]{8}\.(?:js|css)$"
)
_IMMUTABLE_CACHE_CONTROL = "private, max-age=31536000, immutable"
_QUALITY_VALUE = re.compile(r"^(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)$")


def _accepts_gzip(scope: dict[str, Any]) -> bool:
    """Accept only an explicit, lowercase gzip token with a valid q-value."""
    raw = next((value for name, value in scope.get("headers", []) if name.lower() == b"accept-encoding"), b"")
    try:
        encodings = raw.decode("ascii")
    except UnicodeDecodeError:
        return False
    for item in encodings.split(","):
        parts = [part.strip() for part in item.split(";")]
        if parts[0] != "gzip":
            continue
        if len(parts) == 1:
            return True
        if len(parts) != 2 or not parts[1].startswith("q="):
            return False
        quality = parts[1][2:]
        return _QUALITY_VALUE.fullmatch(quality) is not None and float(quality) > 0.0
    return False


class FrontendStaticFiles(StaticFiles):
    """Apply gzip and immutable caching only to Vite-hashed JS/CSS build assets."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Wrap the existing StaticFiles callable, not the entire application. The
        # wrapper is entered only after the mounted request path passes our allowlist.
        self._gzip_app = GZipMiddleware(self._serve_static, minimum_size=500, compresslevel=6)

    async def _serve_static(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        await super().__call__(scope, receive, send)

    @staticmethod
    def _is_hashed_frontend_asset(scope: dict[str, Any]) -> bool:
        return (
            scope.get("type") == "http"
            and scope.get("method", "").upper() in {"GET", "HEAD"}
            and _HASHED_FRONTEND_ASSET.fullmatch(scope.get("path", "")) is not None
        )

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if not self._is_hashed_frontend_asset(scope):
            await super().__call__(scope, receive, send)
            return

        async def add_immutable_cache_header(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                vary = next((value for name, value in headers if name.lower() == b"vary"), b"")
                vary_values = [value.strip().lower() for value in vary.split(b",") if value.strip()]
                if b"*" not in vary_values and b"accept-encoding" not in vary_values:
                    vary = (vary + b", " if vary else b"") + b"Accept-Encoding"
                    headers = [(name, value) for name, value in headers if name.lower() != b"vary"]
                    headers.append((b"vary", vary))
                if message.get("status") in {200, 304}:
                    headers = [(name, value) for name, value in headers if name.lower() != b"cache-control"]
                    headers.append((b"cache-control", _IMMUTABLE_CACHE_CONTROL.encode("ascii")))
                # The same source file can be served as identity or gzip. Use a
                # weak validator for either representation so conditional GETs
                # remain equivalent without claiming byte identity across encodings.
                headers = [
                    (name, b"W/" + value if name.lower() == b"etag" and not value.startswith(b"W/") else value)
                    for name, value in headers
                ]
                message["headers"] = headers
            await send(message)

        can_compress = (
            scope.get("method", "").upper() == "GET"
            and not any(name.lower() == b"range" for name, _ in scope.get("headers", []))
            and _accepts_gzip(scope)
        )
        if can_compress:
            await self._gzip_app(scope, receive, add_immutable_cache_header)
        else:
            await self._serve_static(scope, receive, add_immutable_cache_header)
