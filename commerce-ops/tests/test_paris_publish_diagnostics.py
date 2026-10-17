from __future__ import annotations

from datetime import datetime, timezone

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.payload import freeze_payload
from commerce_ops.application.channel.plans import (
    ListingContent, ListingMode, ListingPlan, ListingPlanStatus, PlanMember,
)
from commerce_ops.application.channel.paris_publish_diagnostics import ParisPublishDiagnosticsService
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError


_NOW = datetime(2026, 10, 18, tzinfo=timezone.utc)


def _plan() -> ListingPlan:
    return ListingPlan(
        plan_id="plan-paris-diagnostic", channel=Channel.PARIS,
        channel_account_key="paris-account-1", product_key="product-1",
        source_revision_id="revision-1", listing_mode=ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(PlanMember(internal_sku="internal-1", variant_key="variant-1", price_clp=4990,
                            seller_sku="GNR-0004-xxx-OS"),),
        content=ListingContent(category_id="cat-1", title="Prenda", description=""),
        account_config_snapshot={}, adapter_version="paris.v2", rules_version="r1",
        schema_version="paris.publish.v2", created_by="admin:test", created_at=_NOW,
        status=ListingPlanStatus.CONFIRMED, confirmed_by="admin:test", confirmed_at=_NOW,
        frozen_payload=freeze_payload({"product": {"sellerSku": "PCS-64hash"},
                                       "variants": [{"skuSeller": "GNR-0004-xxx-OS"}]},
                                      payload_schema_version="paris.publish.v2", frozen_at=_NOW),
    )


class _Store:
    def __init__(self):
        self.plan = _plan()
        self.account = ChannelAccount(channel=Channel.PARIS, channel_account_key="paris-account-1",
                                      display_name="Paris", credential_ref="fake-ref",
                                      config_profile={"public_base_url": "https://example.test"})

    def get_plan(self, plan_id):
        return self.plan if plan_id == self.plan.plan_id else None

    def get_account(self, account_key):
        return self.account if account_key == self.account.channel_account_key else None

    def list_submissions_for_plan(self, plan_id):
        return ()


class _Gateway:
    def __init__(self):
        self.calls = []

    def search_products_by_seller_sku(self, account, seller_sku):
        self.calls.append((account.channel_account_key, seller_sku))
        return {"products": [], "query_complete": True}


def _context(role=Role.ADMIN):
    return ExecutionContext(actor="admin:test", source=Source.CLI,
                            capabilities=capabilities_for_role(role))


def test_diagnostics_uses_only_frozen_plan_skus_and_never_infers_absence():
    store, gateway = _Store(), _Gateway()
    result = ParisPublishDiagnosticsService(store=store, gateway=gateway).inspect(
        _context(), plan_id=store.plan.plan_id,
    )
    assert gateway.calls == [("paris-account-1", "GNR-0004-xxx-OS"), ("paris-account-1", "PCS-64hash")]
    assert result["all_queries_complete"] is True
    assert result["absence_is_not_proven"] is True
    assert all(item["matches"] == [] for item in result["remote_queries"])


def test_diagnostics_refuses_sku_outside_frozen_plan_and_requires_capabilities():
    store, gateway = _Store(), _Gateway()
    service = ParisPublishDiagnosticsService(store=store, gateway=gateway)
    with pytest.raises(InvalidArgumentError):
        service.inspect(_context(), plan_id=store.plan.plan_id, seller_skus=("UNRELATED",))
    with pytest.raises(PermissionDeniedError):
        service.inspect(_context(Role.EDITOR), plan_id=store.plan.plan_id)
    assert gateway.calls == []
