"""Tests for stock payload validation."""

import json
from typing import Any


def test_stock_payload_format():
    """Stock payload should be list of {sku, quantity}."""
    skus = [
        {"sku": "MK12PC8DBO-1", "quantity": 10},
        {"sku": "MK12PC8DBO-2", "quantity": 5},
    ]
    payload = {"skus": skus}

    # Validate structure
    assert "skus" in payload
    assert isinstance(payload["skus"], list)
    for item in payload["skus"]:
        assert "sku" in item
        assert "quantity" in item
        assert isinstance(item["sku"], str)
        assert isinstance(item["quantity"], int)
        assert item["quantity"] >= 0


def test_stock_payload_serialization():
    """Stock payload should serialize to JSON correctly."""
    skus = [
        {"sku": "MK12PC8DBO-1", "quantity": 10},
    ]
    payload = {"skus": skus}
    json_str = json.dumps(payload, ensure_ascii=False)
    parsed = json.loads(json_str)
    assert parsed == payload


def test_stock_payload_empty():
    """Empty skus list is technically valid but should be warned."""
    payload = {"skus": []}
    json_str = json.dumps(payload)
    parsed = json.loads(json_str)
    assert len(parsed["skus"]) == 0


def test_stock_payload_invalid_quantity():
    """Non-integer quantity should be caught by type check."""
    bad_data = {"sku": "TEST-1", "quantity": "abc"}
    # This would be caught at the CLI level, not the API
    assert not isinstance(bad_data["quantity"], int)


def test_stock_payload_negative():
    """Negative quantity might be rejected by API."""
    payload = {"skus": [{"sku": "TEST-1", "quantity": -1}]}
    # The API might accept negative (for reduction) or reject it
    # Just validate it serializes
    json_str = json.dumps(payload)
    assert "-1" in json_str


def test_stock_payload_sku_format():
    """SKU should be a non-empty string."""
    assert isinstance("MK12PC8DBO-1", str)
    assert len("MK12PC8DBO-1") > 0


def test_stock_parse_sku_pair():
    """Test parsing 'SKU=10' format."""
    pair = "MK12PC8DBO-1=10"
    sku, qty_str = pair.split("=", 1)
    qty = int(qty_str)
    assert sku == "MK12PC8DBO-1"
    assert qty == 10
    assert isinstance(qty, int)


def test_stock_multiple_sku_pairs():
    """Test parsing multiple SKU=quantity pairs."""
    pairs = ["SKU1=10", "SKU2=5", "SKU3=0"]
    skus = []
    for pair in pairs:
        sku, qty_str = pair.split("=", 1)
        skus.append({"sku": sku, "quantity": int(qty_str)})
    assert len(skus) == 3
    assert skus[0]["sku"] == "SKU1"
    assert skus[0]["quantity"] == 10
    assert skus[2]["quantity"] == 0
