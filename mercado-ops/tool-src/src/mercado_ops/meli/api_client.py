"""Meli API HTTP client with automatic token refresh."""
from __future__ import annotations

import fcntl
import json
import os
import ssl
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


try:
    import certifi

    _SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL_CONTEXT = ssl.create_default_context()


# SSL/EOF errors that are safe to retry
_RETRYABLE_URLError_MESSAGES = (
    "ssl",
    "eof",
    "connection",
    "reset",
    "timeout",
    "timed out",
    "bad status line",
)


class MeliApiError(Exception):
    """Raised when a Meli API call fails after retries."""

    def __init__(self, *args: Any, attempts: int = 0, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.attempts = attempts


@dataclass(frozen=True)
class MeliApiResponse:
    """Decoded GET response with HTTP context retained for API adapters."""

    status: int
    body: Any
    headers: Any
    retried: bool = False


_ACTIVE_TOKEN_REQUIRED_FIELDS = ("access_token", "refresh_token")
_REFRESH_RESPONSE_REQUIRED_FIELDS = (
    "access_token",
    "refresh_token",
    "token_type",
    "expires_in",
    "user_id",
)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _token_path(state_dir: Path) -> Path:
    return state_dir / "meli-token.json"


def _last_good_token_path(state_dir: Path) -> Path:
    return state_dir / "meli-token.last-good.json"


def _refresh_error_path(state_dir: Path) -> Path:
    return state_dir / "meli-token.refresh-error.json"


@contextmanager
def _token_lock(state_dir: Path):
    lock_path = state_dir / "meli-token.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _load_active_token(state_dir: Path) -> dict[str, Any]:
    path = _token_path(state_dir)
    try:
        token = _read_json(path)
    except FileNotFoundError:
        raise
    except json.JSONDecodeError as exc:
        raise MeliApiError(f"Invalid Meli token file at {path}: not valid JSON") from exc

    if not isinstance(token, dict):
        raise MeliApiError(f"Invalid Meli token file at {path}: expected object payload")

    missing = [
        field for field in _ACTIVE_TOKEN_REQUIRED_FIELDS
        if field not in token or not token[field]
    ]
    if missing:
        recovery_hint = ""
        last_good = _last_good_token_path(state_dir)
        if last_good.exists():
            recovery_hint = f"; restore from {last_good}"
        raise MeliApiError(
            f"Invalid Meli token file at {path}: missing {', '.join(missing)}{recovery_hint}"
        )
    return token


def _normalize_token_response(payload: dict[str, Any], grant_type: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("expected object payload")

    missing = [
        field for field in _REFRESH_RESPONSE_REQUIRED_FIELDS
        if field not in payload or payload[field] in (None, "")
    ]
    if missing:
        raise ValueError(f"missing fields: {', '.join(missing)}")

    try:
        expires_in = int(payload["expires_in"])
    except (TypeError, ValueError) as exc:
        raise ValueError("expires_in is not an integer") from exc

    issued_at = _utc_now_iso()
    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    normalized = dict(payload)
    normalized["expires_in"] = expires_in
    normalized["grant_type"] = grant_type
    normalized["issued_at"] = issued_at
    normalized["expires_at"] = expires_at
    normalized["updated_at"] = issued_at
    return normalized


def _write_refresh_error(
    state_dir: Path,
    *,
    message: str,
    http_status: int | None = None,
    response_body: Any | None = None,
) -> None:
    payload: dict[str, Any] = {
        "operation": "refresh_token",
        "failed_at": _utc_now_iso(),
        "message": message,
    }
    if http_status is not None:
        payload["http_status"] = http_status
    if response_body is not None:
        payload["response_body"] = response_body
    _atomic_write_json(_refresh_error_path(state_dir), payload)


def _clear_refresh_error(state_dir: Path) -> None:
    try:
        _refresh_error_path(state_dir).unlink()
    except FileNotFoundError:
        pass


def _backup_last_good_token(state_dir: Path, token: dict[str, Any]) -> None:
    _atomic_write_json(_last_good_token_path(state_dir), token)


def _decode_http_error_body(exc: HTTPError) -> Any:
    raw = exc.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _refresh_token(workspace_dir: Path, store_key: str) -> str:
    """Refresh the Meli access token using the refresh token.

    Returns the new access_token and writes the full response to meli-token.json.
    """
    secrets_dir = workspace_dir / "secrets" / store_key
    state_dir = workspace_dir / "state" / store_key

    with _token_lock(state_dir):
        app = _read_json(secrets_dir / "meli-app.json")
        token = _load_active_token(state_dir)

        body = json.dumps(
            {
                "grant_type": "refresh_token",
                "client_id": app["app_id"],
                "client_secret": app["client_secret"],
                "refresh_token": token["refresh_token"],
            }
        ).encode("utf-8")

        req = Request(
            "https://api.mercadolibre.com/oauth/token",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            raw_resp = json.loads(urlopen(req, context=_SSL_CONTEXT).read().decode("utf-8"))
        except HTTPError as exc:
            error_body = _decode_http_error_body(exc)
            _write_refresh_error(
                state_dir,
                message=f"Meli token refresh failed with HTTP {exc.code}",
                http_status=exc.code,
                response_body=error_body,
            )
            raise MeliApiError(
                f"Meli token refresh failed: {exc.code} {error_body}"
            ) from exc
        except URLError as exc:
            _write_refresh_error(
                state_dir,
                message=f"Meli token refresh failed with network error: {exc.reason}",
            )
            raise MeliApiError(
                f"Meli token refresh failed: {exc.reason}"
            ) from exc

        try:
            resp = _normalize_token_response(raw_resp, "refresh_token")
        except ValueError as exc:
            _write_refresh_error(
                state_dir,
                message=f"Meli token refresh returned invalid payload: {exc}",
                response_body=raw_resp,
            )
            raise MeliApiError(
                f"Meli token refresh returned invalid payload: {exc}"
            ) from exc

        _backup_last_good_token(state_dir, token)
        _atomic_write_json(_token_path(state_dir), resp)
        _clear_refresh_error(state_dir)
        return resp["access_token"]


def meli_get(
    path: str, workspace_dir: Path, store_key: str
) -> dict[str, Any] | list[Any]:
    """Make a GET request to the Meli API. Auto-refreshes token on 401."""
    response = meli_get_response(path, workspace_dir, store_key)
    if response.status < 200 or response.status >= 300:
        raise MeliApiError(f"Meli API error {response.status}")
    return response.body


def meli_get_response(
    path: str,
    workspace_dir: Path,
    store_key: str,
    *,
    headers: dict[str, str] | None = None,
) -> MeliApiResponse:
    """Make a GET request while preserving status, decoded body, and headers."""
    state_dir = workspace_dir / "state" / store_key
    token = _load_active_token(state_dir)
    access_token = token["access_token"]

    url = f"https://api.mercadolibre.com{path}"
    request_headers = dict(headers or {})
    request_headers["Authorization"] = f"Bearer {access_token}"
    req = Request(url, headers=request_headers)

    try:
        resp = urlopen(req, context=_SSL_CONTEXT)
        return MeliApiResponse(
            status=getattr(resp, "status", None) or resp.getcode() or 200,
            body=json.loads(resp.read().decode("utf-8")),
            headers=getattr(resp, "headers", {}),
            retried=False,
        )
    except HTTPError as e:
        if e.code == 401:
            new_token = _refresh_token(workspace_dir, store_key)
            request_headers["Authorization"] = f"Bearer {new_token}"
            req = Request(url, headers=request_headers)
            try:
                resp = urlopen(req, context=_SSL_CONTEXT)
                return MeliApiResponse(
                    status=getattr(resp, "status", None) or resp.getcode() or 200,
                    body=json.loads(resp.read().decode("utf-8")),
                    headers=getattr(resp, "headers", {}),
                    retried=True,
                )
            except HTTPError as retry_error:
                return MeliApiResponse(
                    status=retry_error.code,
                    body=_decode_http_error_body(retry_error),
                    headers=retry_error.headers or {},
                    retried=True,
                )
        return MeliApiResponse(
            status=e.code,
            body=_decode_http_error_body(e),
            headers=e.headers or {},
        )
    except URLError as exc:
        raise MeliApiError(f"Meli API network error: {exc.reason}") from exc


def _api_request(
    workspace_dir: Path,
    store_key: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generic Meli API request with auto token refresh."""
    state_dir = workspace_dir / "state" / store_key
    token_data = _load_active_token(state_dir)
    token = token_data["access_token"]

    url = f"https://api.mercadolibre.com{path}"
    data = json.dumps(body).encode("utf-8") if body else None
    req = Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")

    try:
        resp = json.loads(urlopen(req, context=_SSL_CONTEXT, timeout=30).read().decode("utf-8"))
        return resp
    except HTTPError as e:
        if e.code == 401:
            # Refresh token once and retry
            new_token = _refresh_token(workspace_dir, store_key)
            req2 = Request(url, data=data, method=method)
            req2.add_header("Authorization", f"Bearer {new_token}")
            req2.add_header("Content-Type", "application/json")
            try:
                resp2 = json.loads(urlopen(req2, context=_SSL_CONTEXT, timeout=30).read().decode("utf-8"))
                return resp2
            except HTTPError as e2:
                error_body = e2.read().decode("utf-8")
                raise MeliApiError(f"Meli API {method} {path} failed: {e2.code} {error_body}")
        error_body = e.read().decode("utf-8")
        raise MeliApiError(f"Meli API {method} {path} failed: {e.code} {error_body}")


def meli_post(
    workspace_dir: Path, store_key: str, path: str, body: dict[str, Any]
) -> dict[str, Any]:
    """POST request with auto token refresh."""
    return _api_request(workspace_dir, store_key, "POST", path, body)


def meli_put(
    workspace_dir: Path, store_key: str, path: str, body: dict[str, Any]
) -> dict[str, Any]:
    """PUT request with auto token refresh."""
    return _api_request(workspace_dir, store_key, "PUT", path, body)


def _is_retryable_urlerror(exc: URLError) -> bool:
    """Check if a URLError should be retried (SSL, EOF, connection, timeout)."""
    msg = str(exc.reason).lower() if exc.reason else ""
    return any(keyword in msg for keyword in _RETRYABLE_URLError_MESSAGES)


def meli_multipart_post(
    workspace_dir: Path,
    store_key: str,
    url: str,
    body: bytes,
    content_type: str,
    max_retries: int = 3,
) -> dict[str, Any]:
    """Multipart POST with 401 refresh-once and SSL/URLError retry up to max_retries.

    Unlike ``meli_post`` which sends JSON, this sends raw ``body`` bytes
    with an explicit ``Content-Type`` header (typically ``multipart/form-data
    ; boundary=...``).

    Retry behaviour:
      - 401 → refresh token once, then retry (not retried again on second 401).
      - SSL/EOF/connection/timeout → retry up to ``max_retries`` times with
        a 1-second back-off.
    """
    state_dir = workspace_dir / "state" / store_key
    token_data = _load_active_token(state_dir)
    token = token_data["access_token"]

    def _do_request(auth_token: str) -> dict[str, Any]:
        req = Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {auth_token}",
                "Content-Type": content_type,
            },
        )
        resp = urlopen(req, context=_SSL_CONTEXT, timeout=30)
        return json.loads(resp.read().decode("utf-8"))

    # Attempt with retries for network errors (401 refresh is free — doesn't
    # consume a retry budget slot).
    last_error: Exception | None = None
    refreshed = False
    attempt = 0
    while attempt < max_retries:
        attempt += 1
        try:
            return _do_request(token)
        except HTTPError as e:
            if e.code == 401 and not refreshed:
                # Refresh token once; reset retry budget so the refreshed
                # request gets a full ``max_retries`` of network-error protection.
                logger = __import__("logging").getLogger(__name__)
                logger.info("meli_multipart_post: got 401, refreshing token once")
                token = _refresh_token(workspace_dir, store_key)
                refreshed = True
                attempt = 0  # decouple refresh from network-retry budget
                last_error = e
                continue
            raise MeliApiError(
                f"Meli API POST {url} failed: {e.code} {e.reason}",
                attempts=attempt,
            ) from e
        except URLError as e:
            if not _is_retryable_urlerror(e) or attempt == max_retries:
                raise MeliApiError(
                    f"Meli API POST {url} failed after {attempt} attempt(s): {e.reason}",
                    attempts=attempt,
                ) from e
            last_error = e
            __import__("time").sleep(1)
            continue

    # Should not be reached, but satisfy the type checker
    raise MeliApiError(
        f"Meli API POST {url} failed after {max_retries} retries: {last_error}",
        attempts=max_retries,
    )
