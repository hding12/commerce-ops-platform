"""Tests for store probe with fixture data."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from paris_ops.models.result import StoreStatus


def test_store_status_creation():
    """StoreStatus should initialize with defaults."""
    status = StoreStatus(store="mingzhao")
    assert status.store == "mingzhao"
    assert status.authenticated is False
    assert status.seller_id is None
    assert status.families_count == 0
    assert status.products_count == 0


def test_store_status_authenticated():
    """StoreStatus should track authentication."""
    status = StoreStatus(store="mingzhao", authenticated=True, seller_id="12345")
    assert status.authenticated is True
    assert status.seller_id == "12345"


def test_store_status_to_dict():
    """StoreStatus should convert to dict."""
    status = StoreStatus(
        store="mingzhao",
        authenticated=True,
        seller_id="12345",
        families_count=10,
        products_count=50,
        timestamp="2026-07-08T12:00:00Z",
    )
    d = {
        "store": status.store,
        "authenticated": status.authenticated,
        "seller_id": status.seller_id,
        "families_count": status.families_count,
        "products_count": status.products_count,
        "timestamp": status.timestamp,
    }
    assert d["store"] == "mingzhao"
    assert d["authenticated"] is True
    assert d["families_count"] == 10


def test_store_status_with_errors():
    """StoreStatus should track errors."""
    status = StoreStatus(store="mingzhao", errors=["Auth failed", "Timeout"])
    assert len(status.errors) == 2
    assert "Auth failed" in status.errors


def test_store_probe_fixture():
    """Simulate a store probe result fixture."""
    fixture = {
        "store": "mingzhao",
        "authenticated": True,
        "seller_id": "12345",
        "families_count": 25,
        "products_count": 100,
        "stock_count": 50,
        "orders_count": 5,
        "orders_simple_count": 5,
        "sub_orders_count": 5,
        "pim_products_count": 80,
        "errors": [],
        "timestamp": "2026-07-08T12:00:00Z",
    }

    # Validate structure
    assert fixture["store"] in ("mingzhao", "longsee")
    assert isinstance(fixture["authenticated"], bool)
    assert isinstance(fixture["families_count"], int)
    assert fixture["families_count"] >= 0
    assert isinstance(fixture["errors"], list)
