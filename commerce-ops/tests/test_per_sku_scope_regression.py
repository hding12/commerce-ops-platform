"""逐项发布不可消费兄弟 SKU 库存；所有外部操作使用内存 fake。"""
import pytest
import commerce_ops.application.channel as ch
from commerce_ops.application.contracts import Capability
from test_channel_services import (
    AllowWriteGate, FakeAvailabilityPort, LedgerInventory, confirm_scenario,
    ctx_with_capabilities, make_member, make_store_with_account, t,
)
from test_channel_worker import AdapterHarness, ChannelWorker


@pytest.mark.parametrize('count', [1, 3])
def test_each_sku_can_publish_with_exact_stock_without_sibling_exposure(count):
    skus = [f'sku-{i}' for i in range(count)]
    ledger = LedgerInventory({sku: 5 for sku in skus})
    store = make_store_with_account(ledger=ledger)
    ctx = ctx_with_capabilities(Capability.READ, Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE, Capability.CHANNEL_PUBLISH, actor='publisher')
    result, _ = confirm_scenario(store, ctx, plan_id='scope-test',
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=tuple(make_member(sku, quantity=5) for sku in skus))
    adapter = AdapterHarness()
    worker = ChannelWorker(store=store, adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=FakeAvailabilityPort(ledger), write_gate=AllowWriteGate(), clock=lambda: t(7))
    for i in range(count):
        assert worker.run_once()
        sent_skus = {store.get_listing(call[1], call[2]).members[0].internal_sku
                     for call in adapter.calls if call[0] == 'publish'}
        assert len(sent_skus) == i + 1
        for sku in skus:
            assert ledger.exposure(sku) == ((5, 0) if sku in sent_skus else (0, 0))
    assert all(store.get_submission(s.submission_id).status is ch.SubmissionStatus.SUCCEEDED
               for s in result.submissions)
    assert not worker.run_once()
    assert len(adapter.calls) == count
