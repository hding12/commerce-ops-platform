"""Tests for the shared urllib3 HTTP transport layer."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from walmart_ops.walmart.http_transport import (
    TransportError,
    TransportResponse,
    http_get,
    http_post_form,
    http_post_json,
    http_post_multipart,
    http_put_json,
)


class TransportResponseTest(unittest.TestCase):
    """TransportResponse wrapper behaviour."""

    def test_json_parses_valid(self) -> None:
        from urllib3 import HTTPResponse
        raw = HTTPResponse(body=b'{"key": "value"}', preload_content=True)
        resp = TransportResponse(raw)
        self.assertEqual(resp.json(), {"key": "value"})

    def test_content_and_text(self) -> None:
        from urllib3 import HTTPResponse
        raw = HTTPResponse(body=b"hello world", preload_content=True)
        resp = TransportResponse(raw)
        self.assertEqual(resp.content, b"hello world")
        self.assertEqual(resp.text, "hello world")

    def test_status_code(self) -> None:
        from urllib3 import HTTPResponse
        raw = HTTPResponse(body=b"", status=404, preload_content=True)
        resp = TransportResponse(raw)
        self.assertEqual(resp.status_code, 404)


class HttpGetTest(unittest.TestCase):
    @patch("walmart_ops.walmart.http_transport._http")
    def test_get_no_params(self, mock_http) -> None:
        mock_http.request.return_value.status = 200
        mock_http.request.return_value.data = b"ok"

        resp = http_get("https://example.com/api")
        self.assertEqual(resp.status_code, 200)
        mock_http.request.assert_called_once_with(
            "GET", "https://example.com/api",
            fields=None, body=None, headers=None, timeout=30,
        )

    @patch("walmart_ops.walmart.http_transport._http")
    def test_get_with_params(self, mock_http) -> None:
        mock_http.request.return_value.status = 200
        mock_http.request.return_value.data = b"ok"

        resp = http_get("https://example.com/api", params={"a": "1", "b": "2"})
        self.assertEqual(resp.status_code, 200)
        # params should be appended to URL
        call_args = mock_http.request.call_args
        url = call_args[0][1]
        self.assertIn("a=1", url)
        self.assertIn("b=2", url)


class HttpPostFormTest(unittest.TestCase):
    @patch("walmart_ops.walmart.http_transport._http")
    def test_post_form_uses_body_not_fields(self, mock_http) -> None:
        """http_post_form sends url-encoded body, not fields=."""
        mock_http.request.return_value.status = 201
        mock_http.request.return_value.data = b"created"

        resp = http_post_form("https://example.com/token",
                               data={"grant_type": "client_credentials"},
                               headers={"Authorization": "Basic xxx"})
        self.assertEqual(resp.status_code, 201)
        call_args = mock_http.request.call_args
        self.assertEqual(call_args[0][0], "POST")
        self.assertEqual(call_args[0][1], "https://example.com/token")
        self.assertIsNone(call_args[1]["fields"])  # no fields
        self.assertEqual(call_args[1]["body"], b"grant_type=client_credentials")
        # Content-Type auto-injected
        self.assertEqual(
            call_args[1]["headers"]["Content-Type"],
            "application/x-www-form-urlencoded",
        )
        # Original headers preserved
        self.assertEqual(call_args[1]["headers"]["Authorization"], "Basic xxx")

    @patch("walmart_ops.walmart.http_transport._http")
    def test_post_form_auto_content_type(self, mock_http) -> None:
        """Content-Type injected when caller provides none."""
        mock_http.request.return_value.status = 200
        mock_http.request.return_value.data = b"ok"

        http_post_form("https://example.com/token", data={"key": "val"})
        call_args = mock_http.request.call_args
        self.assertEqual(
            call_args[1]["headers"]["Content-Type"],
            "application/x-www-form-urlencoded",
        )

    @patch("walmart_ops.walmart.http_transport._http")
    def test_post_form_same_content_type_ok(self, mock_http) -> None:
        """Same CT in caller headers is accepted (deduped)."""
        mock_http.request.return_value.status = 200
        mock_http.request.return_value.data = b"ok"

        http_post_form(
            "https://example.com/token",
            data={"key": "val"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        call_args = mock_http.request.call_args
        # Only one Content-Type entry
        self.assertEqual(
            call_args[1]["headers"]["Content-Type"],
            "application/x-www-form-urlencoded",
        )

    @patch("walmart_ops.walmart.http_transport._http")
    def test_post_form_conflicting_content_type_raises(self, mock_http) -> None:
        """Conflicting CT raises TransportError."""
        with self.assertRaises(TransportError) as ctx:
            http_post_form(
                "https://example.com/token",
                data={"key": "val"},
                headers={"Content-Type": "application/json"},
            )
        self.assertIn("conflicting Content-Type", str(ctx.exception))


class HttpPostJsonTest(unittest.TestCase):
    @patch("walmart_ops.walmart.http_transport._http")
    def test_post_json(self, mock_http) -> None:
        mock_http.request.return_value.status = 200
        mock_http.request.return_value.data = b'{"result":"ok"}'

        resp = http_post_json("https://example.com/api",
                               json_body={"key": "value"},
                               headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 200)
        call_args = mock_http.request.call_args
        self.assertEqual(call_args[0][0], "POST")
        self.assertIn(b"key", call_args[1]["body"])
        self.assertIn(b"value", call_args[1]["body"])
        self.assertEqual(call_args[1]["headers"]["Content-Type"], "application/json")


class HttpPutJsonTest(unittest.TestCase):
    @patch("walmart_ops.walmart.http_transport._http")
    def test_put_json(self, mock_http) -> None:
        mock_http.request.return_value.status = 200
        mock_http.request.return_value.data = b"updated"

        resp = http_put_json("https://example.com/item/1",
                              json_body={"price": 100},
                              headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 200)
        call_args = mock_http.request.call_args
        self.assertEqual(call_args[0][0], "PUT")
        self.assertIn(b"price", call_args[1]["body"])


class HttpPostMultipartTest(unittest.TestCase):
    @patch("walmart_ops.walmart.http_transport._http")
    def test_post_multipart(self, mock_http) -> None:
        mock_http.request.return_value.status = 200
        mock_http.request.return_value.data = b"done"

        fields = {
            "file": ("test.xml", b"<xml/>", "application/xml"),
        }
        resp = http_post_multipart(
            "https://example.com/feeds",
            fields=fields,
            headers={"Accept": "application/json"},
        )
        self.assertEqual(resp.status_code, 200)
        call_args = mock_http.request.call_args
        self.assertEqual(call_args[0][0], "POST")
        # Must have multipart Content-Type with boundary
        self.assertIn("multipart/form-data", call_args[1]["headers"]["Content-Type"])
        # XML content must be in the body
        self.assertIn(b"<xml/>", call_args[1]["body"])


class TransportErrorTest(unittest.TestCase):
    @patch("walmart_ops.walmart.http_transport._http")
    def test_transport_error_on_connection_failure(self, mock_http) -> None:
        from urllib3.exceptions import MaxRetryError
        mock_http.request.side_effect = MaxRetryError("pool", "https://example.com/api")

        with self.assertRaises(TransportError) as ctx:
            http_get("https://example.com/api")
        self.assertIn("failed", str(ctx.exception))
