"""Unified HTTP client with Paris-specific error handling.

Handles:
- HTTP 4xx/5xx errors
- HTTP 200 but body contains status:400 or error fields
- Paris body-with-error semantics (partial writes)

All responses are wrapped in a ApiResult model.
"""

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass
class ApiResult:
    """Unified API result for all Paris endpoints."""

    success: bool
    status_code: int
    data: Any = None
    raw_body: str = ""
    error: Optional[str] = None
    errors: dict[str, list[str]] = field(default_factory=dict)
    parsed_errors: list[str] = field(default_factory=list)
    request_info: dict[str, Any] = field(default_factory=dict)

    def save_raw(self, output_dir: str | Path) -> Path:
        """Save raw request/response info to disk."""
        from datetime import datetime
        from pathlib import Path
        p = Path(output_dir)
        p.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = p / f"api_{ts}.json"
        import json as _json
        _json.dump({
            "success": self.success,
            "status_code": self.status_code,
            "error": self.error,
            "errors": self.errors,
            "parsed_errors": self.parsed_errors,
            "request": self.request_info,
            "raw_body": self.raw_body[:50000],
        }, open(path, "w"), ensure_ascii=False, indent=2)
        return path

    @property
    def ok(self) -> bool:
        """True if the request was fully successful."""
        return self.success and not self.error

    @property
    def has_business_error(self) -> bool:
        """True if HTTP 200 but body contains error semantics."""
        return bool(self.error) or bool(self.errors)


def _parse_response(
    resp: urllib.request.Request,
    body_bytes: bytes,
) -> ApiResult:
    """Parse an HTTP response into ApiResult, handling Paris error semantics."""
    status_code = getattr(resp, "status", 200)
    raw_body = body_bytes.decode("utf-8", errors="replace")

    # Try to parse JSON body
    data: Any = None
    try:
        data = json.loads(raw_body)
    except (json.JSONDecodeError, ValueError):
        data = raw_body

    # Check for Paris-style errors in body
    errors: dict[str, list[str]] = {}
    parsed_errors: list[str] = []
    error_msg: Optional[str] = None

    if isinstance(data, dict):
        # Pattern 1: body has "status": 400 or 500 (Paris BFF)
        body_status = data.get("status")
        if isinstance(body_status, int) and body_status >= 400:
            error_msg = data.get("message") or data.get("error") or str(data)
            parsed_errors.append(str(error_msg))

        # Pattern 2: body has "error" field
        body_error = data.get("error")
        if body_error:
            if isinstance(body_error, str):
                parsed_errors.append(body_error)
                error_msg = body_error
            elif isinstance(body_error, dict):
                for k, v in body_error.items():
                    if isinstance(v, list):
                        errors[k] = v
                        parsed_errors.extend(f"{k}: {e}" for e in v)
                    else:
                        errors[k] = [str(v)]
                        parsed_errors.append(f"{k}: {v}")

        # Pattern 3: body has "errors" dict with field-level messages
        body_errors = data.get("errors")
        if isinstance(body_errors, dict):
            for k, v in body_errors.items():
                if isinstance(v, list):
                    errors[k] = v
                    parsed_errors.extend(f"{k}: {e}" for e in v)
                else:
                    errors[k] = [str(v)]
                    parsed_errors.append(f"{k}: {v}")

        # Pattern 4: body has "message" with nested errors (stock endpoint)
        message = data.get("message")
        if isinstance(message, dict):
            for sku, msgs in message.items():
                if isinstance(msgs, list):
                    errors[sku] = msgs
                    parsed_errors.extend(f"{sku}: {m}" for m in msgs)

    # Determine overall success
    if status_code >= 400:
        success = False
        if not error_msg:
            error_msg = f"HTTP {status_code}"
    elif parsed_errors:
        success = True  # HTTP 200, but with business errors
        if not error_msg:
            error_msg = "; ".join(parsed_errors[:5])
    else:
        success = True

    return ApiResult(
        success=success,
        status_code=status_code,
        data=data,
        raw_body=raw_body,
        error=error_msg,
        errors=errors,
        parsed_errors=parsed_errors,
    )


class HttpClient:
    """Unified HTTP client for Paris API calls with error handling."""

    def __init__(
        self,
        base_url: str = "",
        default_headers: Optional[dict[str, str]] = None,
        timeout: int = 30,
        save_raw_dir: Optional[str] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.default_headers = default_headers or {}
        self.timeout = timeout
        self.save_raw_dir = Path(save_raw_dir) if save_raw_dir else None

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Optional[dict[str, str]] = None,
        body: Any = None,
        retries: int = 0,
        retry_delay: float = 1.0,
    ) -> ApiResult:
        """Make an HTTP request with Paris-specific error handling.

        Args:
            method: HTTP method (GET, POST, PATCH, etc.)
            path: URL path (appended to base_url)
            headers: Additional headers (merged with defaults)
            body: JSON-serializable body, or bytes, or str
            retries: Number of retries on failure
            retry_delay: Delay between retries in seconds

        Returns:
            ApiResult with parsed response
        """
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        merged_headers = dict(self.default_headers)
        if headers:
            merged_headers.update(headers)

        # Prepare body
        if body is not None and not isinstance(body, (bytes, str)):
            body_bytes = json.dumps(body, default=str).encode("utf-8")
            if "Content-Type" not in merged_headers:
                merged_headers["Content-Type"] = "application/json"
        elif isinstance(body, str):
            body_bytes = body.encode("utf-8")
        elif isinstance(body, bytes):
            body_bytes = body
        else:
            body_bytes = None

        # Build request metadata for save-raw
        request_info: dict[str, Any] = {
            "method": method,
            "url": url,
            "headers": {k: v for k, v in merged_headers.items() if k.lower() != "authorization"},
            "body_preview": (body_bytes or b"")[:5000].decode("utf-8", errors="replace"),
        }

        last_exception: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(
                    url,
                    data=body_bytes,
                    headers=merged_headers,
                    method=method,
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body_bytes_resp = resp.read()
                    result = _parse_response(resp, body_bytes_resp)
                    result.request_info = request_info
                    # Retry on "Sku not found" type errors
                    if (
                        result.has_business_error
                        and any(
                            "not found" in e.lower() or "sku not found" in e.lower()
                            for e in result.parsed_errors
                        )
                        and attempt < retries
                    ):
                        time.sleep(retry_delay)
                        continue
                    self._maybe_save_raw(result)
                return result

            except urllib.error.HTTPError as e:
                body_bytes_resp = e.read()
                result = _parse_response(e, body_bytes_resp)
                result.request_info = request_info
                last_exception = e
                if attempt < retries:
                    time.sleep(retry_delay)
                    continue
                self._maybe_save_raw(result)
                return result

            except urllib.error.URLError as e:
                last_exception = e
                if attempt < retries:
                    time.sleep(retry_delay)
                    continue
                return ApiResult(
                    success=False,
                    status_code=0,
                    error=f"Connection error: {e.reason}",
                )

        # Should not reach here, but just in case
        return ApiResult(
            success=False,
            status_code=0,
            error=f"Request failed after {retries + 1} attempts: {last_exception}",
        )

    def get(
        self,
        path: str,
        **kwargs,
    ) -> ApiResult:
        """HTTP GET."""
        return self.request("GET", path, **kwargs)

    def post(
        self,
        path: str,
        **kwargs,
    ) -> ApiResult:
        """HTTP POST."""
        return self.request("POST", path, **kwargs)

    def patch(
        self,
        path: str,
        **kwargs,
    ) -> ApiResult:
        """HTTP PATCH."""
        return self.request("PATCH", path, **kwargs)

    def put(
        self,
        path: str,
        **kwargs,
    ) -> ApiResult:
        """HTTP PUT."""
        return self.request("PUT", path, **kwargs)

    def delete(
        self,
        path: str,
        **kwargs,
    ) -> ApiResult:
        """HTTP DELETE."""
        return self.request("DELETE", path, **kwargs)

    def _maybe_save_raw(self, result: "ApiResult") -> None:
        """Auto-save raw result to disk if save_raw_dir is configured."""
        if not self.save_raw_dir:
            return
        from datetime import datetime
        p = self.save_raw_dir
        p.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        path = p / f"api_{ts}.json"
        import json as _json
        _json.dump({
            "success": result.success,
            "status_code": result.status_code,
            "error": result.error,
            "errors": result.errors,
            "request": result.request_info,
            "raw_body": result.raw_body[:100000],
        }, open(path, "w"), ensure_ascii=False, indent=2)
