from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from mercado_ops.meli.api_client import MeliApiError, _refresh_token


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _prepare_workspace(tmp_path: Path) -> tuple[Path, str, Path]:
    workspace_dir = tmp_path / "workspace"
    store_key = "jingjing-mlc"
    secrets_dir = workspace_dir / "secrets" / store_key
    state_dir = workspace_dir / "state" / store_key

    _write_json(
        secrets_dir / "meli-app.json",
        {
            "app_id": "app-123",
            "client_secret": "secret-456",
            "redirect_uri": "https://example.com/callback",
        },
    )
    _write_json(
        state_dir / "meli-token.json",
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "token_type": "bearer",
            "expires_in": 21600,
            "user_id": 785287698,
        },
    )
    return workspace_dir, store_key, state_dir


def test_refresh_success_keeps_last_good_and_updates_active(tmp_path: Path) -> None:
    workspace_dir, store_key, state_dir = _prepare_workspace(tmp_path)

    def _fake_urlopen(req, context=None):  # noqa: ANN001
        body = json.loads(req.data.decode("utf-8"))
        assert body["grant_type"] == "refresh_token"
        assert body["client_id"] == "app-123"
        assert body["refresh_token"] == "old-refresh"
        return _FakeResponse(
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "token_type": "bearer",
                "expires_in": 21600,
                "user_id": 785287698,
                "scope": "offline_access read write",
            }
        )

    with patch("mercado_ops.meli.api_client.urlopen", _fake_urlopen):
        access_token = _refresh_token(workspace_dir, store_key)

    assert access_token == "new-access"

    active = _read_json(state_dir / "meli-token.json")
    assert active["access_token"] == "new-access"
    assert active["refresh_token"] == "new-refresh"
    assert active["grant_type"] == "refresh_token"
    assert "issued_at" in active
    assert "expires_at" in active
    assert "updated_at" in active

    last_good = _read_json(state_dir / "meli-token.last-good.json")
    assert last_good["access_token"] == "old-access"
    assert last_good["refresh_token"] == "old-refresh"

    assert not (state_dir / "meli-token.refresh-error.json").exists()


def test_refresh_http_error_does_not_overwrite_active_token(tmp_path: Path) -> None:
    workspace_dir, store_key, state_dir = _prepare_workspace(tmp_path)
    before = _read_json(state_dir / "meli-token.json")

    def _fake_urlopen(req, context=None):  # noqa: ANN001
        raise HTTPError(
            req.full_url,
            400,
            "Bad Request",
            hdrs=None,
            fp=io.BytesIO(b'{"error":"invalid_request","message":"missing client_id"}'),
        )

    with patch("mercado_ops.meli.api_client.urlopen", _fake_urlopen):
        with pytest.raises(MeliApiError, match="Meli token refresh failed"):
            _refresh_token(workspace_dir, store_key)

    after = _read_json(state_dir / "meli-token.json")
    assert after == before
    assert not (state_dir / "meli-token.last-good.json").exists()

    error_payload = _read_json(state_dir / "meli-token.refresh-error.json")
    assert error_payload["http_status"] == 400
    assert error_payload["response_body"]["error"] == "invalid_request"


def test_refresh_invalid_success_payload_does_not_overwrite_active_token(tmp_path: Path) -> None:
    workspace_dir, store_key, state_dir = _prepare_workspace(tmp_path)
    before = _read_json(state_dir / "meli-token.json")

    def _fake_urlopen(req, context=None):  # noqa: ANN001
        return _FakeResponse(
            {
                "access_token": "new-access",
                "token_type": "bearer",
                "expires_in": 21600,
                "user_id": 785287698,
            }
        )

    with patch("mercado_ops.meli.api_client.urlopen", _fake_urlopen):
        with pytest.raises(MeliApiError, match="invalid payload"):
            _refresh_token(workspace_dir, store_key)

    after = _read_json(state_dir / "meli-token.json")
    assert after == before

    error_payload = _read_json(state_dir / "meli-token.refresh-error.json")
    assert "missing fields" in error_payload["message"]
    assert error_payload["response_body"]["access_token"] == "new-access"
