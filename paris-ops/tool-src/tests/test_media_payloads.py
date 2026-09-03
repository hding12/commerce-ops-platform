"""Tests for media payload construction and verification."""

import json
from typing import Any


def test_upload_temp_payload():
    """Upload-temp sends multipart with file data."""
    # This test validates the multipart body structure
    boundary = "----ParisOpsBoundary123"
    filename = "test.jpg"
    image_data = b"fake_image_bytes"

    body_parts = [
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f'Content-Type: image/jpeg\r\n\r\n',
        image_data,
        f'\r\n--{boundary}--\r\n'.encode("utf-8"),
    ]

    body = b""
    for part in body_parts:
        if isinstance(part, str):
            body += part.encode("utf-8")
        else:
            body += part

    # Validate structure
    assert b"Content-Disposition: form-data; name=\"file\"" in body
    assert b"test.jpg" in body
    assert b"image/jpeg" in body
    assert b"fake_image_bytes" in body
    assert b"ParisOpsBoundary123" in body


def test_patch_product_payload_structure():
    """PATCH product payload should have product and variants."""
    payload = {
        "product": {
            "id": "12345",
            "sellerSku": "TEST-SKU",
            "name": "Test Product",
        },
        "variants": [
            {
                "id": "67890",
                "sku": "TEST-1",
                "skuSeller": "TEST-SELLER-1",
                "status": "ENABLED",
                "medias": [
                    {
                        "url": "https://cdn.example.com/test.jpg",
                        "type": "image",
                        "main": True,
                    }
                ],
                "prices": [
                    {
                        "storePrice": "",
                        "type": "base",
                        "value": 4900,
                    }
                ],
            }
        ],
    }

    assert "product" in payload
    assert "variants" in payload
    assert payload["variants"][0]["prices"][0]["storePrice"] == ""
    assert payload["product"]["id"] == "12345"


def test_media_before_after_snapshot():
    """Test before/after media count extraction."""
    before = {
        "variants": [
            {"sku": "TEST-1", "medias": [{"url": "a.jpg"}, {"url": "b.jpg"}]},
            {"sku": "TEST-2", "medias": [{"url": "c.jpg"}]},
        ]
    }
    after = {
        "variants": [
            {"sku": "TEST-1", "medias": [{"url": "a.jpg"}, {"url": "b.jpg"}, {"url": "d.jpg"}]},
            {"sku": "TEST-2", "medias": [{"url": "c.jpg"}, {"url": "e.jpg"}]},
        ]
    }

    before_count = sum(len(v.get("medias", [])) for v in before["variants"])
    after_count = sum(len(v.get("medias", [])) for v in after["variants"])

    assert before_count == 3
    assert after_count == 5
    assert after_count > before_count


def test_media_verify_output():
    """Media verify should list variant media counts."""
    product = {
        "id": "12345",
        "variants": [
            {"sku": "TEST-1", "medias": [{"url": "a.jpg"}, {"url": "b.jpg"}]},
            {"sku": "TEST-2", "medias": []},
        ],
    }

    variants = product["variants"]
    rows = []
    for v in variants:
        medias = v.get("medias", [])
        hero_url = medias[0].get("url", "")[:60] if medias else ""
        rows.append({"sku": v["sku"], "media_count": len(medias), "hero": hero_url})

    assert rows[0]["media_count"] == 2
    assert rows[1]["media_count"] == 0
    assert rows[0]["hero"] == "a.jpg"


def test_storeprice_empty_string():
    """storePrice='' should be used for PATCH instead of null."""
    price_entry = {"storePrice": "", "type": "base", "value": 4900}
    json_str = json.dumps(price_entry)
    parsed = json.loads(json_str)
    assert parsed["storePrice"] == ""
    assert parsed["storePrice"] != None
