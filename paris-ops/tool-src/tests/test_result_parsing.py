"""Tests for API result parsing from HTTP responses."""

import json
from io import BytesIO
from unittest.mock import MagicMock

from paris_ops.clients.http import HttpClient, ApiResult


# ── Fixtures (simulated responses) ────────────────────────────────────

SUCCESS_RESPONSE = json.dumps({
    "accessToken": "eyJhbGciOiJIUzI1NiJ9.test",
    "jwtPayload": {"seller_id": 12345},
}).encode("utf-8")

BUSINESS_ERROR_RESPONSE = json.dumps({
    "status": 400,
    "message": "Validation error",
    "error": {"field1": ["must not be null"]},
}).encode("utf-8")

STOCK_ERROR_RESPONSE = json.dumps({
    "message": {
        "MKTSKU-1": ["Sku not found"],
    },
    "skusUpdated": [],
}).encode("utf-8")

HTTP_400_RESPONSE = json.dumps({
    "error": "Bad Request",
    "message": "Invalid parameter",
}).encode("utf-8")

NESTED_ERROR_RESPONSE = json.dumps({
    "errors": {
        "price": ["storePrice must be a text", "El identificador de tienda no es válido"],
    },
}).encode("utf-8")


def _mock_response(status: int, body: bytes, method: str = "GET"):
    """Create a mock HTTP response."""
    resp = MagicMock()
    resp.status = status
    resp.read.return_value = body
    resp.__enter__.return_value = resp
    return resp


def test_parse_success():
    """Pure success response should parse cleanly."""
    resp = _mock_response(200, SUCCESS_RESPONSE)
    from paris_ops.clients.http import _parse_response
    result = _parse_response(resp, SUCCESS_RESPONSE)
    assert result.success is True
    assert result.ok is True
    assert result.status_code == 200
    assert result.error is None
    assert result.data["accessToken"] == "eyJhbGciOiJIUzI1NiJ9.test"


def test_parse_business_error():
    """HTTP 200 with status:400 body should detect business error."""
    from paris_ops.clients.http import _parse_response
    resp = _mock_response(200, BUSINESS_ERROR_RESPONSE)
    result = _parse_response(resp, BUSINESS_ERROR_RESPONSE)
    assert result.success is True  # HTTP 200
    assert result.has_business_error is True
    assert result.error is not None


def test_parse_stock_sku_error():
    """Stock endpoint with per-SKU errors."""
    from paris_ops.clients.http import _parse_response
    resp = _mock_response(200, STOCK_ERROR_RESPONSE)
    result = _parse_response(resp, STOCK_ERROR_RESPONSE)
    assert result.success is True
    assert result.has_business_error is True
    assert "MKTSKU-1" in result.errors
    assert "Sku not found" in result.errors["MKTSKU-1"][0]


def test_parse_http_400():
    """HTTP 400 should set success=False."""
    from paris_ops.clients.http import _parse_response
    resp = _mock_response(400, HTTP_400_RESPONSE)
    result = _parse_response(resp, HTTP_400_RESPONSE)
    assert result.success is False
    assert result.status_code == 400
    assert result.error is not None


def test_parse_nested_errors():
    """Nested errors dict should be extracted."""
    from paris_ops.clients.http import _parse_response
    resp = _mock_response(200, NESTED_ERROR_RESPONSE)
    result = _parse_response(resp, NESTED_ERROR_RESPONSE)
    assert result.has_business_error is True
    assert "price" in result.errors
    assert "storePrice" in result.errors["price"][0]


def test_parse_non_json():
    """Non-JSON response should still be accessible."""
    from paris_ops.clients.http import _parse_response
    body = b"Service Unavailable"
    resp = _mock_response(503, body)
    result = _parse_response(resp, body)
    assert result.success is False
    assert result.raw_body == "Service Unavailable"


def test_http_client_get():
    """HttpClient.get should work with valid URL."""
    # We test internal parsing, not real network
    client = HttpClient(base_url="https://api.example.com")
    assert client.base_url == "https://api.example.com"
    assert client.timeout == 30


def test_http_client_headers():
    """Default headers should be merged."""
    client = HttpClient(
        base_url="https://api.example.com",
        default_headers={"Authorization": "Bearer test"},
    )
    # Headers are passed through to request
    assert client.default_headers["Authorization"] == "Bearer test"
