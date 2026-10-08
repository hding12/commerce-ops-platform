"""Mercado restricted deletion Bridge mapping (synthetic account and listing only)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from commerce_ops.adapters.channel.bridge import ChannelBridgeError, ChannelBridgeTransportError
from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.adapter import ListingUpdateResult
from commerce_ops.application.channel.listings import ChannelListing, ListingMember
from commerce_ops.application.channel.payload import freeze_payload
from mercado_ops.adapters.v2 import MercadoChannelAdapter
from mercado_ops.adapters.v2.transport import FakeHttpTransport

ACCOUNT_KEY = "synthetic-account"
ITEM_ID = "MLC123456789"
TARGETS = ((ACCOUNT_KEY, ITEM_ID),)
NOW = datetime(2026, 10, 8, tzinfo=timezone.utc)


class FakeTokenProvider:
    def token_for(self, credential_ref: str) -> str:
        return "fake-token"


def inputs():
    account = ChannelAccount(
        channel=Channel.MERCADO_LIBRE,
        channel_account_key=ACCOUNT_KEY,
        display_name="Synthetic account",
        credential_ref="synthetic-credential-ref",
        created_at=NOW,
    )
    listing = ChannelListing(
        listing_key="synthetic-listing",
        channel=Channel.MERCADO_LIBRE,
        channel_account_key=ACCOUNT_KEY,
        listing_mode="one_listing_per_sku",
        members=(ListingMember("synthetic-member", "synthetic-product", "synthetic-variant", "synthetic-sku"),),
        product_key="synthetic-product",
        source_revision_id="synthetic-revision",
        created_from_plan_id="synthetic-plan",
        created_by="synthetic-operator",
        created_at=NOW,
        external_listing_id=ITEM_ID,
    )
    payload = freeze_payload(
        {"deleted": "true"},
        payload_schema_version="mercado.forbidden-delete.v1",
        frozen_at=NOW,
    )
    return account, listing, payload


def bridge(transport: FakeHttpTransport) -> MercadoChannelAdapterBridge:
    adapter = MercadoChannelAdapter(
        transport=transport,
        token_provider=FakeTokenProvider(),
        api_base_url="https://api.mercadolibre.test",
        forbidden_delete_targets=TARGETS,
    )
    return MercadoChannelAdapterBridge(adapter=adapter)


def test_bridge_rebuilds_delete_result_as_platform_dto() -> None:
    transport = FakeHttpTransport(
        responses=[
            (200, {}, {"id": ITEM_ID, "status": "under_review", "sub_status": ["forbidden"]}),
            (200, {}, {"id": ITEM_ID, "status": "updated"}),
            (200, {}, {"id": ITEM_ID, "status": "closed", "sub_status": ["deleted"]}),
        ]
    )
    account, listing, payload = inputs()
    result = bridge(transport).delete_forbidden_listing(account, listing, payload)
    assert isinstance(result, ListingUpdateResult)
    assert result.to_public() == {"external_listing_id": ITEM_ID, "platform_status": "deleted"}


def test_bridge_normalizes_readback_uncertainty() -> None:
    transport = FakeHttpTransport(
        responses=[
            (200, {}, {"id": ITEM_ID, "status": "under_review", "sub_status": ["forbidden"]}),
            (200, {}, {"id": ITEM_ID, "status": "updated"}),
            (200, {}, b"{"),
        ]
    )
    account, listing, payload = inputs()
    with pytest.raises(ChannelBridgeTransportError):
        bridge(transport).delete_forbidden_listing(account, listing, payload)


def test_bridge_normalizes_rejected_state_as_classified_listing_error() -> None:
    transport = FakeHttpTransport(responses=[(200, {}, {"id": ITEM_ID, "status": "active", "sub_status": []})])
    account, listing, payload = inputs()
    with pytest.raises(ChannelBridgeError) as exc:
        bridge(transport).delete_forbidden_listing(account, listing, payload)
    assert exc.value.channel_error.code == "forbidden_delete_state_rejected"
