"""商品详情渠道卡片的固定组合浏览器 fixture。

通过真实商品详情页面与渠道查询 API 展示四类本地冻结证据：单件、已删除单件、
同规格 3 件装和混合固定 3 件装。两个单件 Listing 逐条投影自同一个双成员计划，
用于核验多 Listing 计划按销售身份匹配冻结成员。所有记录均为内存合成 DTO，
不会写入商品/渠道存储，也不触发 Worker 或平台请求。

启动：

    uv run --project commerce-ops python \
      commerce-ops/tests/support/product_channel_cards_fixture.py --port 8892

打开 http://127.0.0.1:8892/products/calzas-rojas#detail-channels 。
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

_TEST_ROOT = Path(__file__).resolve().parents[1]
if str(_TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEST_ROOT))

from commerce_ops.application.channel.fixed_bundle import BundleComponent  # noqa: E402
from commerce_ops.application.channel.listings import (  # noqa: E402
    ChannelListing,
    ListingLifecycleStatus,
    ListingMember,
)
from commerce_ops.application.channel.plans import (  # noqa: E402
    ListingMode,
    ListingPlan,
    PlanMember,
)
from commerce_ops.application.channel.services import ChannelQueryService  # noqa: E402
from commerce_ops.web import FixedUserAccessResolver  # noqa: E402
from fixtures.channel import browser_fixture as channel_fixture  # noqa: E402


class _SyntheticCardQuery(ChannelQueryService):
    """保留真实账号读取，仅将此 fixture 商品的 Listing 查询替换为合成 DTO。"""

    def __init__(self, store: Any, listings: tuple[ChannelListing, ...], plans: dict[str, ListingPlan]) -> None:
        super().__init__(store=store)
        self._listings = listings
        self._plans = plans

    def list_listings_for_product(self, context: object, product_key: object) -> tuple[ChannelListing, ...]:
        super().list_listings_for_product(context, product_key)
        if str(product_key) == channel_fixture.PRODUCT_ROJAS:
            return self._listings
        return ()

    def get_plan(self, context: object, plan_id: object) -> ListingPlan:
        if str(plan_id) in self._plans:
            return self._plans[str(plan_id)]
        return super().get_plan(context, plan_id)

    def get_listing(self, context: object, channel_account_key: object, listing_key: object) -> ChannelListing | None:
        if str(channel_account_key) == channel_fixture.ACCOUNT_ML:
            match = next((row for row in self._listings if row.listing_key == str(listing_key)), None)
            if match is not None:
                return match
        return super().get_listing(context, channel_account_key, listing_key)

    def list_submissions_for_listing(self, context: object, channel_account_key: object, listing_key: object) -> tuple[()]:
        if any(row.listing_key == str(listing_key) for row in self._listings):
            return ()
        return super().list_submissions_for_listing(context, channel_account_key, listing_key)


class _SyntheticCardSnapshots:
    """为内存卡片提供 fake live query 可写入的临时快照面。"""

    def __init__(self, delegate: Any, listing_keys: frozenset[str]) -> None:
        self._delegate = delegate
        self._listing_keys = listing_keys
        self._rows: dict[tuple[str, str], Any] = {}

    def put(self, snapshot: Any) -> None:
        if snapshot.listing_key in self._listing_keys:
            self._rows[(snapshot.channel_account_key, snapshot.listing_key)] = snapshot
            return
        self._delegate.put(snapshot)

    def get(self, channel_account_key: str, listing_key: str) -> Any:
        key = (channel_account_key, listing_key)
        if listing_key in self._listing_keys:
            return self._rows.get(key)
        return self._delegate.get(channel_account_key, listing_key)


def _card_records(composition: Any) -> tuple[tuple[ChannelListing, ...], dict[str, ListingPlan]]:
    base_plan = composition.store.get_plan(channel_fixture.PLAN_ML_OK)
    base_listing = composition.store.get_listing(
        channel_fixture.ACCOUNT_ML, f"lst-{channel_fixture.PLAN_ML_OK}"
    )
    if base_plan is None or base_listing is None or len(base_plan.members) < 2 or len(base_listing.members) < 2:
        raise RuntimeError("synthetic confirmed multi-member plan seed is missing")

    first, second = base_plan.members[:2]
    multi_plan_id = "fixture-cards-multi-member-plan"
    multi_plan = replace(
        base_plan,
        plan_id=multi_plan_id,
        listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        members=(replace(first, units_per_sale=1, price_clp=15990, publish_quantity=3),
                 replace(second, units_per_sale=1, price_clp=16990, publish_quantity=3)),
        content=replace(base_plan.content, variation_attributes={}),
    )
    single_listing = replace(
        base_listing,
        listing_key="fixture-cards-single-active",
        external_listing_id="EXT-FIXTURE-SINGLE-ACTIVE",
        created_from_plan_id=multi_plan_id,
        listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        members=(replace(base_listing.members[0], member_key="fixture-single-active",
                         external_variant_id="EXT-FIXTURE-SINGLE-ACTIVE-VAR"),),
    )
    deleted_listing = replace(
        base_listing,
        listing_key="fixture-cards-single-deleted",
        external_listing_id="EXT-FIXTURE-SINGLE-DELETED",
        created_from_plan_id=multi_plan_id,
        listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        lifecycle_status=ListingLifecycleStatus.EXTERNAL_DELETED,
        members=(replace(base_listing.members[1], member_key="fixture-single-deleted",
                         external_variant_id="EXT-FIXTURE-SINGLE-DELETED-VAR"),),
    )

    uniform_member = PlanMember(
        internal_sku=first.internal_sku,
        variant_key=first.variant_key,
        price_clp=29990,
        publish_quantity=4,
        units_per_sale=3,
    )
    uniform_plan_id = "fixture-cards-uniform-3-pack-plan"
    uniform_plan = replace(
        base_plan,
        plan_id=uniform_plan_id,
        members=(uniform_member,),
        content=replace(base_plan.content, variation_attributes={first.internal_sku: {}}),
    )
    uniform_source_member = next(
        (member for member in base_listing.members if member.internal_sku == first.internal_sku),
        None,
    )
    if uniform_source_member is None:
        raise RuntimeError("synthetic uniform pack SKU is missing from the listing seed")
    uniform_listing = replace(
        base_listing,
        listing_key="fixture-cards-uniform-3-pack",
        external_listing_id="EXT-FIXTURE-UNIFORM-3-PACK",
        created_from_plan_id=uniform_plan_id,
        members=(replace(uniform_source_member, member_key="fixture-uniform-3-pack",
                         external_variant_id=None),),
    )

    components = (
        BundleComponent(internal_sku=first.internal_sku, quantity=2),
        BundleComponent(internal_sku=second.internal_sku, quantity=1),
    )
    identity = "fixture-mixed-bundle-v7"
    fixed_member = PlanMember(
        internal_sku=None,
        variant_key=None,
        price_clp=25990,
        publish_quantity=2,
        units_per_sale=3,
        sale_identity=identity,
        components=components,
        packaging_kind="fixed_bundle",
        packaging_name="Kit mixto sintético",
        hero_sha256="a" * 64,
        detail_sha256s=("b" * 64,),
    )
    fixed_plan_id = "fixture-cards-fixed-bundle-plan"
    fixed_plan = replace(
        base_plan,
        plan_id=fixed_plan_id,
        members=(fixed_member,),
        content=replace(base_plan.content, variation_attributes={}),
        packaging_id="fixture-mixed-bundle",
        packaging_version=7,
    )
    fixed_listing_member = ListingMember(
        member_key="fixture-fixed-bundle-member",
        product_key=base_listing.product_key,
        variant_key=None,
        internal_sku=None,
        seller_sku=identity,
        sale_identity=identity,
        components=components,
        packaging_kind="fixed_bundle",
        packaging_name="Kit mixto sintético",
    )
    fixed_listing = replace(
        base_listing,
        listing_key="fixture-cards-fixed-bundle",
        external_listing_id="EXT-FIXTURE-FIXED-BUNDLE",
        created_from_plan_id=fixed_plan_id,
        members=(fixed_listing_member,),
    )

    listings = (single_listing, deleted_listing, uniform_listing, fixed_listing)
    plans = {
        multi_plan_id: multi_plan,
        uniform_plan_id: uniform_plan,
        fixed_plan_id: fixed_plan,
    }
    return listings, plans


def build_fixture(*, port: int = 8892, actor: str = "alice") -> tuple[Any, Any]:
    """构造回环浏览器应用；所有卡片来源都是合成内存 DTO。"""
    channel_fixture.validate_fixture_environment()
    composition = channel_fixture.build_fixture_composition()
    listings, plans = _card_records(composition)
    composition.query = _SyntheticCardQuery(composition.store, listings, plans)
    composition.read_services._snapshot_store = _SyntheticCardSnapshots(
        composition.snapshot_repo,
        frozenset(row.listing_key for row in listings),
    )
    app = channel_fixture.build_fixture_app(
        composition,
        allowed_hosts={
            "127.0.0.1", "::1", "localhost", "testserver",
            f"127.0.0.1:{port}", f"[::1]:{port}", f"localhost:{port}",
        },
        demo_identity=True,
        demo_actor=actor,
        with_media=False,
    )
    return composition, app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("127.0.0.1", "::1"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8892)
    parser.add_argument("--actor", choices=tuple(channel_fixture.DEMO_USERS), default="alice")
    args = parser.parse_args()
    channel_fixture.validate_loopback_host(args.host)
    composition, app = build_fixture(port=args.port, actor=args.actor)
    import uvicorn

    print("渠道卡片合成 fixture 已启动；四个 Listing 均来自内存 DTO，不写存储、不调用渠道。")
    print("覆盖：单件 active、同计划逐成员单件历史（含 deleted）、均匀 3 件装、混合固定 3 件装。")
    print(f"打开：http://{args.host}:{args.port}/products/{channel_fixture.PRODUCT_ROJAS}#detail-channels")
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        composition.close()


if __name__ == "__main__":
    main()
