"""Tests for the ApiClient transport layer."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.walmart.api_client import ApiClient, ApiClientError


def _make_secrets(temp_dir: Path, store_key: str = "test-store") -> Path:
    secrets_dir = temp_dir / "secrets" / store_key
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "walmart-app.sandbox.json").write_text(
        json.dumps({
            "client_id": "cid", "client_secret": "csecret",
            "market": "cl", "environment": "sandbox",
        }),
        encoding="utf-8",
    )
    return secrets_dir


class ApiClientMockHttpTransportTest(unittest.TestCase):
    """Test ApiClient by mocking the transport layer."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "test-store"
        _make_secrets(self.temp_dir, self.store_key)

    @patch("walmart_ops.walmart.api_client.http_get")
    @patch("walmart_ops.walmart.api_client.build_marketplace_api_headers")
    def test_get_success(self, mock_headers, mock_get) -> None:
        mock_headers.return_value = {"Authorization": "Basic x"}
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b'{"items": ["a"]}'
        mock_get.return_value.json.return_value = {"items": ["a"]}

        client = ApiClient(self.store_key, "sandbox", str(self.temp_dir), base_url="https://sandbox.walmartapis.com")
        result = client.get("/v3/items")

        self.assertEqual(result, {"items": ["a"]})
        mock_get.assert_called_once()

    @patch("walmart_ops.walmart.api_client.http_post_json")
    @patch("walmart_ops.walmart.api_client.build_marketplace_api_headers")
    def test_post_json_success(self, mock_headers, mock_post_json) -> None:
        mock_headers.return_value = {"Authorization": "Basic x"}
        mock_post_json.return_value.status_code = 201
        mock_post_json.return_value.content = b'{"id": "new-item"}'
        mock_post_json.return_value.json.return_value = {"id": "new-item"}

        client = ApiClient(self.store_key, "sandbox", str(self.temp_dir), base_url="https://sandbox.walmartapis.com")
        result = client.post("/v3/items", json_body={"sku": "test"})

        self.assertEqual(result, {"id": "new-item"})
        mock_post_json.assert_called_once()

    @patch("walmart_ops.walmart.api_client.http_put_json")
    @patch("walmart_ops.walmart.api_client.build_marketplace_api_headers")
    def test_put_success(self, mock_headers, mock_put) -> None:
        mock_headers.return_value = {"Authorization": "Basic x"}
        mock_put.return_value.status_code = 200
        mock_put.return_value.content = b'{"status": "updated"}'
        mock_put.return_value.json.return_value = {"status": "updated"}

        client = ApiClient(self.store_key, "sandbox", str(self.temp_dir), base_url="https://sandbox.walmartapis.com")
        result = client.put("/v3/items/sku-1", json_body={"price": 100})

        self.assertEqual(result, {"status": "updated"})
        mock_put.assert_called_once()

    @patch("walmart_ops.walmart.api_client.http_get")
    @patch("walmart_ops.walmart.api_client.build_marketplace_api_headers")
    def test_http_4xx_raises_api_client_error(self, mock_headers, mock_get) -> None:
        mock_headers.return_value = {"Authorization": "Basic x"}
        mock_get.return_value.status_code = 404
        mock_get.return_value.text = "Not Found"

        client = ApiClient(self.store_key, "sandbox", str(self.temp_dir), base_url="https://sandbox.walmartapis.com")
        with self.assertRaises(ApiClientError) as ctx:
            client.get("/v3/nonexistent")
        self.assertIn("404", str(ctx.exception))
        self.assertIn("Not Found", str(ctx.exception))
