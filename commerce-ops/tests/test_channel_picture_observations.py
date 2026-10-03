"""真实 Adapter 图片投影可通过平台快照合同；不访问渠道或正式数据。"""
from datetime import datetime, timezone

import pytest

from commerce_ops.application.channel import Channel, ObservedSnapshot
from mercado_ops.adapters.v2.contracts import ListingStatusResult
from mercado_ops.adapters.v2.rules import observed_item_values


@pytest.mark.parametrize("document", [
    {"pictures": [], "variations": [{"id": 21, "picture_ids": []}, {"id": 22}]},
    {"pictures": [{"id": "IMG_B", "secure_url": "https://http2.mlstatic.com/b.jpg"},
                  {"id": "IMG_A", "secure_url": "https://http2.mlstatic.com/a.jpg"}],
     "variations": [{"id": 22, "picture_ids": ["IMG_A"]},
                    {"id": 21, "picture_ids": ["IMG_B", "MISSING"]}]},
    {"pictures": [{"id": str(i).zfill(128)} for i in range(105)],
     "variations": [{"id": 21, "picture_ids": [str(i).zfill(128) for i in range(105)]}]},
])
def test_picture_projection_survives_adapter_and_platform_snapshot(document):
    values = observed_item_values(document)
    adapter = ListingStatusResult(found=True, external_listing_id="MLC000001", values=values)
    snapshot = ObservedSnapshot(
        listing_key="synthetic-listing", channel=Channel.MERCADO_LIBRE,
        channel_account_key="synthetic-account", external_listing_id="MLC000001",
        observed_at=datetime(2026, 10, 3, tzinfo=timezone.utc), values=adapter.values,
    )
    assert snapshot.to_public()["values"] == values
    assert all(isinstance(value, (str, int)) and not isinstance(value, bool) for value in values.values())
    if not document["pictures"]:
        assert values["pictures_count"] == values["variation.21.pictures_count"] == 0
        assert "variation.22.pictures_count" not in values
    elif len(document["pictures"]) == 2:
        assert values["variation.22.picture_ids"] == "IMG_A"
        assert values["variation.21.picture_ids"] == "IMG_B,MISSING"
        assert "picture.MISSING.url" not in values
    else:
        assert len(values["variation.21.picture_ids"].split(",")) == 100
        assert values["variation.21.pictures_truncated"] == 1
