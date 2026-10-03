"""只读商品状态投影：合成文档，不访问渠道。"""
import pytest

from mercado_ops.adapters.v2.rules import observed_item_values
from mercado_ops.adapters.v2.contracts import ListingStatusResult


def test_member_observations_use_exact_external_id_and_preserve_zero():
    values = observed_item_values({
        "id": "MLC000001", "status": "paused", "user_product_id": "MLCU000001",
        "family_id": "family1", "tags": ["moderation_penalty"], "sold_quantity": 0,
        "variations": [{"id": 123, "price": 12000, "available_quantity": 0,
                        "sold_quantity": 2, "attributes": [{"id": "SELLER_SKU", "value_name": "SKU-A"}]},
                       {"id": 456, "available_quantity": 8}],
    })
    assert values["variation.123.available_quantity"] == 0
    assert values["variation.123.seller_sku"] == "SKU-A"
    assert values["variation.456.available_quantity"] == 8
    assert "variation.456.price" not in values
    assert values["user_product_id"] == "MLCU000001"
    assert values["family_id"] == "family1"
    assert values["sold_quantity"] == 0
    assert values["tags"] == "moderation_penalty"
    ListingStatusResult(found=True, external_listing_id="MLC000001", values=values)


def test_malformed_variant_identifiers_and_booleans_are_not_observations():
    values = observed_item_values({"variations": [None, {"id": True, "available_quantity": 7},
        {"id": "../bad", "available_quantity": 4}, {"id": 10, "available_quantity": True}]})
    assert not any(k.startswith("variation.") for k in values)


def test_no_invented_variant_status_or_stock_for_user_product():
    values = observed_item_values({"id": "MLC000001", "status": "active", "user_product_id": "MLCU000001"})
    assert "available_quantity" not in values
    assert not any(k.startswith("variation.") for k in values)


def test_invalid_variant_quantities_are_not_rounded_into_inventory():
    values = observed_item_values({"variations": [{"id": 123, "available_quantity": 1.5,
                                                  "sold_quantity": -1}]})
    assert "variation.123.available_quantity" not in values
    assert "variation.123.sold_quantity" not in values


def test_picture_observations_keep_listing_and_variation_images_distinct():
    values = observed_item_values({
        "pictures": [
            {"id": "PIC_A", "secure_url": "https://a1.mlstatic.com/pic-a.jpg"},
            {"id": "PIC_B", "url": "https://http2.mlstatic.com/pic-b.jpg"},
            {"id": "PIC_A", "url": "https://a1.mlstatic.com/duplicate.jpg"},
            {"id": "bad/id", "secure_url": "https://mlstatic.com/bad.jpg"},
        ],
        "variations": [
            {"id": 456, "picture_ids": ["V456_B", "V456_A", "V456_B"]},
            {"id": 123, "picture_ids": ["V123_A"]},
            {"id": 789, "picture_ids": []},
            {"id": 999},
        ],
    })
    result = ListingStatusResult(found=True, external_listing_id="MLC000001", values=values)
    assert result.values["pictures_count"] == 4
    assert result.values["picture_ids"] == "PIC_A,PIC_B"
    assert result.values["picture.PIC_A.url"] == "https://a1.mlstatic.com/pic-a.jpg"
    assert result.values["picture.PIC_B.url"] == "https://http2.mlstatic.com/pic-b.jpg"
    assert result.values["variation.456.picture_ids"] == "V456_B,V456_A"
    assert result.values["variation.456.pictures_count"] == 2
    assert result.values["variation.123.picture_ids"] == "V123_A"
    assert result.values["variation.123.pictures_count"] == 1
    assert result.values["variation.789.pictures_count"] == 0
    assert "variation.789.picture_ids" not in result.values
    assert "variation.999.pictures_count" not in result.values
    assert "variation.999.picture_ids" not in result.values


@pytest.mark.parametrize("url", [
    "https://evil.example/mlstatic.com/image.jpg",
    "https://mlstatic.com.evil.example/image.jpg",
    "https://user:pass@mlstatic.com/image.jpg",
    "https://mlstatic.com:444/image.jpg",
    "//mlstatic.com/image.jpg",
])
def test_picture_urls_reject_non_secure_or_untrusted_origins(url):
    values = observed_item_values({"pictures": [{"id": "PIC1", "secure_url": url}]})
    assert values["picture_ids"] == "PIC1"
    assert "picture.PIC1.url" not in values


def test_picture_url_from_http_is_normalized_to_https():
    values = observed_item_values({"pictures": [{"id": "PIC1", "url": "http://mlstatic.com/image.jpg"}]})
    assert values["picture.PIC1.url"] == "https://mlstatic.com/image.jpg"


def test_picture_ids_are_bounded_and_report_truncation():
    ids = [f"PIC{i}" for i in range(105)]
    values = observed_item_values({
        "pictures": [{"id": item} for item in ids],
        "variations": [{"id": 42, "picture_ids": ids}],
    })
    assert len(values["picture_ids"].split(",")) == 100
    assert values["pictures_truncated"] == 1
    assert values["variation.42.pictures_count"] == 105
    assert len(values["variation.42.picture_ids"].split(",")) == 100
    assert values["variation.42.pictures_truncated"] == 1
    result = ListingStatusResult(found=True, external_listing_id="MLC000001", values=values)
