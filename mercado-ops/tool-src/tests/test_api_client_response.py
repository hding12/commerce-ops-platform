from __future__ import annotations

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from mercado_ops.meli.api_client import MeliApiError, meli_get, meli_get_response


class Response:
    def __init__(self, body, status=200, headers=None):
        self.body = body
        self.status = status
        self.headers = headers or {"X-Test": "yes"}

    def read(self):
        return json.dumps(self.body).encode()

    def getcode(self):
        return self.status


def prepare(tmp_path: Path):
    ws = tmp_path / "workspace"
    state = ws / "state" / "shop"
    state.mkdir(parents=True)
    (state / "meli-token.json").write_text(json.dumps({"access_token": "token", "refresh_token": "refresh"}))
    return ws, "shop"


def test_response_preserves_status_headers_and_custom_headers(tmp_path):
    ws, store = prepare(tmp_path)
    seen = {}

    def fake(req, context=None):
        seen.update(req.header_items())
        return Response({"ok": True})

    with patch("mercado_ops.meli.api_client.urlopen", fake):
        response = meli_get_response("/advertising/advertisers", ws, store, headers={"Api-Version": "1"})
    assert response.status == 200
    assert response.body == {"ok": True}
    assert seen["Api-version"] == "1"
    assert seen["Authorization"] == "Bearer token"


def test_response_preserves_non_2xx_json_body(tmp_path):
    ws, store = prepare(tmp_path)

    def fake(req, context=None):
        raise HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"message":"missing"}'))

    with patch("mercado_ops.meli.api_client.urlopen", fake):
        response = meli_get_response("/missing", ws, store)
    assert response.status == 404
    assert response.body == {"message": "missing"}


def test_meli_get_keeps_legacy_error_behavior(tmp_path):
    ws, store = prepare(tmp_path)

    def fake(req, context=None):
        raise HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error":"bad"}'))

    with patch("mercado_ops.meli.api_client.urlopen", fake):
        try:
            meli_get("/missing", ws, store)
        except MeliApiError as exc:
            assert "400" in str(exc)
        else:
            raise AssertionError("meli_get must preserve its exception behavior")


def test_refresh_retry_preserves_custom_headers_and_marks_response(tmp_path):
    ws, store = prepare(tmp_path)
    seen = []
    responses = [
        HTTPError("https://api.mercadolibre.com/test", 401, "Unauthorized", {}, io.BytesIO(b"{}")),
        Response({"ok": True}),
    ]

    def fake(req, context=None):
        seen.append(dict(req.header_items()))
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    with patch("mercado_ops.meli.api_client.urlopen", fake), patch(
        "mercado_ops.meli.api_client._refresh_token", return_value="new-token"
    ):
        response = meli_get_response("/advertising/advertisers", ws, store, headers={"Api-Version": "1"})

    assert response.retried is True
    assert seen[1]["Api-version"] == "1"
    assert seen[1]["Authorization"] == "Bearer new-token"


def test_refresh_retry_http_error_is_marked_retried(tmp_path):
    ws, store = prepare(tmp_path)
    responses = [
        HTTPError("https://api.mercadolibre.com/test", 401, "Unauthorized", {}, io.BytesIO(b"{}")),
        HTTPError("https://api.mercadolibre.com/test", 403, "Forbidden", {}, io.BytesIO(b'{"error":"forbidden"}')),
    ]

    def fake(req, context=None):
        raise responses.pop(0)

    with patch("mercado_ops.meli.api_client.urlopen", fake), patch(
        "mercado_ops.meli.api_client._refresh_token", return_value="new-token"
    ):
        response = meli_get_response("/test", ws, store)

    assert response.status == 403
    assert response.retried is True


class ApiClientResponseTests(unittest.TestCase):
    def test_status_headers(self):
        with TemporaryDirectory() as raw:
            test_response_preserves_status_headers_and_custom_headers(Path(raw))

    def test_error_body(self):
        with TemporaryDirectory() as raw:
            test_response_preserves_non_2xx_json_body(Path(raw))

    def test_legacy_behavior(self):
        with TemporaryDirectory() as raw:
            test_meli_get_keeps_legacy_error_behavior(Path(raw))

    def test_refresh_retry(self):
        with TemporaryDirectory() as raw:
            test_refresh_retry_preserves_custom_headers_and_marks_response(Path(raw))

    def test_refresh_retry_http_error(self):
        with TemporaryDirectory() as raw:
            test_refresh_retry_http_error_is_marked_retried(Path(raw))
