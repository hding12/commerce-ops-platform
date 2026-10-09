from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from commerce_ops.adapters.channel.external_listing_reader import (
    MercadoExternalListingReader,
    MercadoExternalListingReaderError,
)


class Tokens:
    def token_for(self, ref):
        assert ref == "synthetic-ref"
        return "fake-token"


class Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
        self.calls.append({"method": method, "url": url, "headers": headers,
                           "body": body_bytes, "timeout": timeout_seconds})
        status, payload = self.responses.pop(0)
        return SimpleNamespace(status=status, body_bytes=json.dumps(payload).encode())


def account():
    return SimpleNamespace(credential_ref="synthetic-ref")


def listing(**extra):
    return {"id": "MLC123456", "seller_id": 42, "site_id": "MLC", "title": "Synthetic item",
            "status": "active", "sub_status": [], "price": 12.5, "currency_id": "CLP",
            "available_quantity": 3, "sold_quantity": 8, "permalink": "https://www.mercadolibre.cl/item/MLC123456",
            "category_id": "MLC1234", "thumbnail": "https://http2.mlstatic.com/thumb.jpg",
            "condition": "new", "listing_type_id": "gold_special",
            "pictures": [{"id": "P1", "url": "https://http2.mlstatic.com/p.jpg"}],
            "attributes": [{"id": "BRAND", "name": "Marca", "value_name": "Marca falsa"}],
            "variations": [{"id": 7, "attribute_combinations": [{"id": "SIZE", "name": "Talla", "value_name": "40"}],
                            "seller_custom_field": "SKU-40", "attributes": [{"id": "SELLER_SKU", "value_name": "SKU-40"}],
                            "picture_ids": ["P1"], "available_quantity": 2}],
            "user_product_id": "UP-1", "family_id": "F-1", "seller_address": {"address_line": "private"}, **extra}


def test_fetch_verifies_owner_and_preserves_listing_fields_without_unallowlisted_data():
    transport = Transport([(200, {"id": 42, "nickname": "private"}), (200, listing())])
    result = MercadoExternalListingReader(Tokens(), transport).fetch(account(), "MLC123456")
    assert result["owner_id"] == result["seller_id"] == "42"
    assert result["variations"][0]["attributes"][0]["id"] == "SELLER_SKU"
    assert result["variations"][0]["picture_ids"] == ["P1"]
    assert result["pictures"][0]["id"] == "P1"
    assert result["observed_values"]["category_id"] == "MLC1234"
    assert result["observed_values"]["thumbnail"] == "https://http2.mlstatic.com/thumb.jpg"
    assert result["observed_values"]["variation.7.picture_ids"] == "P1"
    assert "seller_address" not in result
    assert len(transport.calls) == 2
    assert [c["method"] for c in transport.calls] == ["GET", "GET"]
    assert transport.calls[0]["url"] == "https://api.mercadolibre.com/users/me"
    assert transport.calls[1]["url"] == "https://api.mercadolibre.com/items/MLC123456?include_attributes=all"
    assert all(c["body"] is None and c["headers"]["Authorization"] == "Bearer fake-token" for c in transport.calls)


@pytest.mark.parametrize("bad_id", ["123", "MLA123", "MLC", "MLC1/../users/me", "https://evil.test/MLC1", "MLC１２"])
def test_invalid_listing_id_is_rejected_before_token_or_network(bad_id):
    transport = Transport([])
    with pytest.raises(MercadoExternalListingReaderError) as exc:
        MercadoExternalListingReader(Tokens(), transport).fetch(account(), bad_id)
    assert exc.value.code == "invalid_listing_id"
    assert transport.calls == []


def test_owner_mismatch_is_rejected():
    transport = Transport([(200, {"id": "42"}), (200, listing(seller_id=99))])
    with pytest.raises(MercadoExternalListingReaderError) as exc:
        MercadoExternalListingReader(Tokens(), transport).fetch(account(), "MLC123456")
    assert exc.value.code == "listing_owner_mismatch"


def test_invalid_responses_are_static_and_do_not_leak_remote_body():
    transport = Transport([(200, {"id": "42", "nickname": "private-user"}),
                           (200, {"id": "MLC123456", "site_id": "MLC", "seller_id": 42,
                                  "error": "secret-body-marker"})])
    # Valid shape is still normalized; unexpected keys are discarded.
    got = MercadoExternalListingReader(Tokens(), transport).fetch(account(), "MLC123456")
    assert "error" not in got
    assert "secret-body-marker" not in repr(got)

    bad = Transport([(200, {"id": "42"}), (200, {"error": "secret-body-marker"})])
    with pytest.raises(MercadoExternalListingReaderError) as exc:
        MercadoExternalListingReader(Tokens(), bad).fetch(account(), "MLC123456")
    assert "secret-body-marker" not in str(exc.value)
    assert exc.value.code == "invalid_listing_response"
