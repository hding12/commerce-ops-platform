from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlencode


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _generate_state() -> str:
    return _b64url(secrets.token_bytes(24))


def _generate_code_verifier() -> str:
    return _b64url(secrets.token_bytes(64))


def _generate_code_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("utf-8")).digest()
    return _b64url(digest)


def _store_secret_path(workspace_dir: Path, store_key: str) -> Path:
    return workspace_dir / "secrets" / store_key / "meli-app.json"


def _store_state_dir(workspace_dir: Path, store_key: str) -> Path:
    return workspace_dir / "state" / store_key


def _session_path(workspace_dir: Path, store_key: str) -> Path:
    return _store_state_dir(workspace_dir, store_key) / "meli-auth-session.json"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def prepare_auth_session(
    workspace_dir: Path,
    store_key: str,
    auth_base_url: str,
    scope: str,
) -> dict[str, Any]:
    app_path = _store_secret_path(workspace_dir=workspace_dir, store_key=store_key)
    if not app_path.exists():
        raise FileNotFoundError(f"missing app secret file: {app_path}")

    app_data = _load_json(app_path)
    session_path = _session_path(workspace_dir=workspace_dir, store_key=store_key)
    existing_session = _load_json(session_path) if session_path.exists() else {}

    redirect_uri = app_data.get("redirect_uri") or existing_session.get("redirect_uri")
    if not redirect_uri:
        raise ValueError(f"missing redirect_uri in {app_path}")

    app_id = app_data.get("app_id")
    if not app_id:
        raise ValueError(f"missing app_id in {app_path}")

    site_id = existing_session.get("site_id") or app_data.get("site_id") or _infer_site_id(store_key)
    shop_name = existing_session.get("shop_name") or app_data.get("shop_name") or store_key

    state = _generate_state()
    code_verifier = _generate_code_verifier()
    code_challenge = _generate_code_challenge(code_verifier)

    payload = {
        "store_key": store_key,
        "shop_name": shop_name,
        "site_id": site_id,
        "app_id": app_id,
        "redirect_uri": redirect_uri,
        "authorization": {
            "auth_base_url": auth_base_url,
            "response_type": "code",
            "scope": scope,
        },
        "pkce": {
            "state": state,
            "code_verifier": code_verifier,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        },
        "status": "ready_for_authorization",
        "updated_at": str(date.today()),
    }
    _write_json(session_path, payload)
    return payload


def build_authorization_url(workspace_dir: Path, store_key: str) -> str:
    session_path = _session_path(workspace_dir=workspace_dir, store_key=store_key)
    if not session_path.exists():
        raise FileNotFoundError(f"missing auth session file: {session_path}")

    session = _load_json(session_path)
    auth = session["authorization"]
    pkce = session["pkce"]
    query = urlencode(
        {
            "response_type": auth["response_type"],
            "client_id": session["app_id"],
            "redirect_uri": session["redirect_uri"],
            "scope": auth["scope"],
            "state": pkce["state"],
            "code_challenge": pkce["code_challenge"],
            "code_challenge_method": pkce["code_challenge_method"],
        }
    )
    return f"{auth['auth_base_url']}?{query}"


def _infer_site_id(store_key: str) -> str:
    maybe = store_key.rsplit("-", 1)[-1]
    return maybe.upper()
