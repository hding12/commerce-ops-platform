"""Two independent SQLite connections compete for the same physical SKU."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from test_inventory_distribution import (
    AllowGate, Channel, ChannelAccount, ChannelListing, Capability, Clock,
    ConflictError, FakeInventoryAdapter, InventoryDistributionService,
    InventoryDistributionWorker, LinkStore, ListingMember, ListingMode, NOW,
    PRODUCT, ProductSource, RuntimeConfig, SQLiteInventoryDistributionStore,
    SQLiteReallocationStore, SQLiteReconciliationRepository, SQLiteSkuRegistryRepository,
    SkuAllocationRequest, SkuGenerationBasis, SkuVariantRequest, StocktakeLine,
    StocktakeRequest, AllocationQueryService, _context, _persist_channel_listing_fixture,
    bootstrap,
)
from commerce_ops.adapters.channel.inventory_source import ChannelInventorySource


@pytest.mark.parametrize('channel, pack_units', [(Channel.MERCADO_LIBRE, 3), (Channel.PARIS, 12)])
def test_two_accounts_packaging_cannot_double_spend_stock(tmp_path, channel, pack_units):
    config = RuntimeConfig(data_root=str(tmp_path / 'data'), secrets_root=str(tmp_path / 'secrets'))
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    clock = Clock()
    skus = SQLiteSkuRegistryRepository(runtime.database, clock=clock.now, write_guard=lambda: None)
    allocation = skus.allocate_batch(SkuAllocationRequest(
        product_id='synthetic-race', product_key=PRODUCT, product_type_key='apparel',
        category_code='APP', variants=(SkuVariantRequest('variant-1', 'variant-1', SkuGenerationBasis('default')),),
    ))
    sku = allocation.assignments[0].internal_sku
    runtime.inventory_ledger.commit_stocktake(StocktakeRequest(
        operation_id='stock-race', actor_id='tester', reason='synthetic race stock',
        idempotency_key='stock-race', occurred_at=NOW, lines=(StocktakeLine(sku, pack_units * 2 - 1),),
    ))
    pairs = []
    for index, units in enumerate((1, pack_units), 1):
        account = ChannelAccount(channel, f'account-{index}', 'Synthetic', 'fake-ref', created_at=NOW)
        listing = ChannelListing(
            listing_key=f'listing-{index}', channel=channel,
            channel_account_key=account.channel_account_key, listing_mode=ListingMode.ONE_LISTING_PER_SKU,
            members=(ListingMember(f'member-{index}', PRODUCT, 'variant-1', sku),),
            product_key=PRODUCT, source_revision_id='race-revision', created_from_plan_id=f'plan-{index}',
            created_by='tester', created_at=NOW, external_listing_id=f'MLA90000{index}',
        )
        _persist_channel_listing_fixture(runtime, account, listing, units=units)
        pairs.append((account, listing))
    links = LinkStore(*pairs[0], (pairs[1],), database=runtime.database)
    adapter = FakeInventoryAdapter()
    adapter.focus_sku = sku
    source = ChannelInventorySource(store=links, adapters={channel: adapter}, clock=clock)
    allocations = AllocationQueryService(skus=skus, ledger=runtime.inventory_ledger,
        store=SQLiteReallocationStore(runtime.database), reconciliations=SQLiteReconciliationRepository(runtime.database))
    store = SQLiteInventoryDistributionStore(runtime.database)
    service = InventoryDistributionService(store=store, source=source, products=ProductSource(),
        skus=skus, ledger=runtime.inventory_ledger, allocation=allocations, maintenance_gate=AllowGate(), clock=clock)
    plans = []
    for index, quantity in enumerate((pack_units, 1), 1):
        plans.append(service.preview(_context('editor', {Capability.READ, Capability.PRODUCT_WRITE}, f'preview-{index}'),
            PRODUCT, {'reason': 'synthetic competing allocation', 'rows': [{'internal_sku': sku, 'targets': [
                {'channel_account_key': f'account-{index}', 'listing_key': f'listing-{index}',
                 'member_key': f'member-{index}', 'quantity': quantity}]}]}))
    assert [p['items'][0]['steps'][0]['delta_base_units'] for p in plans] == [pack_units, pack_units]
    barrier = Barrier(2)
    def confirm(index):
        ctx = _context('publisher', {Capability.READ, Capability.CHANNEL_PUBLISH}, f'confirm-{index}')
        barrier.wait(timeout=5)
        try:
            return index, service.confirm(ctx, PRODUCT, plans[index]['distribution_id'])['status']
        except ConflictError:
            return index, 'CONFLICT'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, (0, 1)))
    assert sorted(status for _, status in results) == ['CONFLICT', 'QUEUED']
    winner = next(index for index, status in results if status == 'QUEUED')
    adapter.write_mode = 'unknown'
    worker = InventoryDistributionWorker(store=store, source=source, channel_store=links,
        products=ProductSource(), write_gate=AllowGate(), clock=clock)
    assert worker.run_once() is True
    ctx = _context('publisher', {Capability.READ, Capability.CHANNEL_PUBLISH}, f'confirm-{winner}')
    assert service.confirm(ctx, PRODUCT, plans[winner]['distribution_id'])['status'] == 'UNKNOWN'
    # Repeated confirmation does not resend or reserve twice; other account remains blocked.
    assert len(adapter.writes) == 1
    with pytest.raises(ConflictError):
        service.confirm(_context('publisher', {Capability.READ, Capability.CHANNEL_PUBLISH}, 'after-unknown'),
                        PRODUCT, plans[1-winner]['distribution_id'])
    conn = runtime.database.connect()
    try:
        row = conn.execute('SELECT SUM(confirmed_quantity),SUM(unknown_exposure_quantity) FROM channel_allocations WHERE internal_sku=?', (sku,)).fetchone()
        assert tuple(row) == (0, pack_units)
    finally:
        conn.close()
