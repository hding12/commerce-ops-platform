from datetime import datetime, timezone
from types import SimpleNamespace

from commerce_ops.adapters.channel.inventory_source import ChannelInventorySource
from commerce_ops.application.channel.fixed_bundle import PACKAGING_KIND_FIXED_BUNDLE
from commerce_ops.application.channel.inventory_adapter import InventoryChannelRead
from commerce_ops.application.channel.listings import ListingLifecycleStatus
from commerce_ops.application.inventory.allocation import ChannelAllocation
from commerce_ops.application.inventory.distribution import InventoryDistributionService


NOW = datetime(2026, 10, 11, tzinfo=timezone.utc)


class _Clock:
    def now(self):
        return NOW


class _Store:
    def __init__(self, account, listing):
        self.account = account
        self.listing = listing

    def list_accounts(self):
        return (self.account,)

    def list_listings_for_account(self, _account_key):
        return (self.listing,)


class _Source:
    def __init__(self, mapping, occupancy):
        self.mapping = mapping
        self.occupancy = occupancy

    def get_confirmed_bundle_mapping(self, *_args):
        return self.mapping

    def get_fixed_bundle_link_occupancy(self, *_args):
        return self.occupancy

    def read(self, account, listing, sku):
        return InventoryChannelRead("unsupported", 7, listing.external_listing_id,
                                    None, NOW, "fixed_bundle_inventory_read_only")


def _bundle_fixture():
    account = SimpleNamespace(channel_account_key="acct-1")
    components = (
        SimpleNamespace(internal_sku="SKU-RED-M", quantity=2),
        SimpleNamespace(internal_sku="SKU-BLUE-L", quantity=4),
    )
    member = SimpleNamespace(
        member_key="bundle-member", internal_sku=None, components=components,
        packaging_kind=PACKAGING_KIND_FIXED_BUNDLE, packaging_name="红M蓝L组合",
        sale_identity="bundle-sale", external_variant_id=None,
    )
    listing = SimpleNamespace(
        listing_key="listing-1", external_listing_id="MLC1234", members=(member,),
        product_key="product-1", lifecycle_status=ListingLifecycleStatus.ACTIVE,
    )
    mapping = {
        "channel_account_key": "acct-1",
        "listing_key": "listing-1", "member_key": "bundle-member",
        "external_listing_id": "MLC1234", "external_variant_id": None,
        "sale_identity": "bundle-sale", "plan_id": "plan-1", "snapshot_seq": 3,
        "packaging_id": "bundle-1", "packaging_name": "红M蓝L组合",
        "components": [
            {"internal_sku": "SKU-RED-M", "quantity": 2},
            {"internal_sku": "SKU-BLUE-L", "quantity": 4},
        ],
    }
    occupancy = {
        "identity": {"channel_account_key": "acct-1", "listing_key": "listing-1",
                     "member_key": "bundle-member", "internal_sku": "SKU-RED-M"},
        "sale_identity": "bundle-sale", "plan_id": "plan-1", "snapshot_seq": 3,
        "component_quantity": 2, "confirmed_base_units": 14, "unknown_base_units": 0,
    }
    return account, listing, member, mapping, occupancy


def test_bundle_component_index_keeps_real_member_and_never_scalarizes_it():
    account, listing, member, _mapping, _occupancy = _bundle_fixture()
    source = ChannelInventorySource(store=_Store(account, listing), adapters={}, clock=_Clock())
    links = source.list_links("product-1", "SKU-RED-M")
    assert links == ((account, listing, member),)
    assert member.internal_sku is None
    assert source.list_links("product-1", "SKU-OTHER") == ()


def test_bundle_source_write_path_refuses_before_calling_adapter():
    account, listing, _member, _mapping, _occupancy = _bundle_fixture()
    account.channel = "synthetic-channel"

    class _Adapter:
        writes = 0

        def write_inventory_quantity(self, *_args, **_kwargs):
            self.writes += 1
            raise AssertionError("fixed bundle write must be blocked by the source")

    adapter = _Adapter()
    source = ChannelInventorySource(store=_Store(account, listing),
                                    adapters={account.channel: adapter}, clock=_Clock())
    result = source.write(account, listing, "SKU-RED-M", 1, expected_quantity=7)
    assert result.outcome == "unsupported"
    assert result.reason == "fixed_bundle_inventory_read_only"
    assert adapter.writes == 0


def test_bundle_projection_uses_exact_mapping_and_nested_occupancy_identity():
    account, listing, member, mapping, occupancy = _bundle_fixture()
    service = object.__new__(InventoryDistributionService)
    service._source = _Source(mapping, occupancy)
    service._clock = _Clock()
    row = service._fixed_bundle_channel_row(
        account, listing, member, "SKU-RED-M", ChannelAllocation("SKU-RED-M", "acct-1", 14, 0), True,
    )
    assert row["packaging_kind"] == "fixed_bundle"
    assert row["packaging_name"] == "红M蓝L组合"
    assert row["component_quantity_per_set"] == 2
    assert row["quantity"] == 7
    assert row["confirmed_base_units"] == 14
    assert row["unknown_base_units"] == 0
    assert row["bundle_components"] == mapping["components"]
    assert row["can_sync"] is False
    assert row["can_adjust_bundle"] is False
    assert row["reason"] == "fixed_bundle_inventory_read_only"

    archived_row = service._fixed_bundle_channel_row(
        account, listing, member, "SKU-RED-M", ChannelAllocation("SKU-RED-M", "acct-1", 14, 0), False,
    )
    assert archived_row["can_adjust_bundle"] is False
    assert archived_row["reason"] == "product_or_variant_archived"


def test_bundle_projection_fails_closed_when_four_key_identity_differs():
    account, listing, member, mapping, occupancy = _bundle_fixture()
    occupancy["identity"]["member_key"] = "different-member"
    service = object.__new__(InventoryDistributionService)
    service._source = _Source(mapping, occupancy)
    service._clock = _Clock()
    row = service._fixed_bundle_channel_row(
        account, listing, member, "SKU-RED-M", ChannelAllocation("SKU-RED-M", "acct-1", 14, 0), True,
    )
    assert row["confirmed_base_units"] is None
    assert row["unknown_base_units"] is None
    assert row["can_sync"] is False
