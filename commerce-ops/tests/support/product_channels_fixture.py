"""商品工作台渠道模块的真实浏览器合成 fixture。

复用 ``fixtures.channel.browser_fixture`` 的真实 SQLite、Application、Worker 和
fake Adapter；商品详情页由正式 ``create_app`` 渲染，渠道查询由正式 API 调用。
fixture 只在临时数据根中运行，不读取正式数据、凭证或媒体。

启动：

    uv run --project commerce-ops python \
      commerce-ops/tests/support/product_channels_fixture.py --port 8891

打开终端打印的 ``/products/calzas-rojas#detail-channels``。默认 demo 身份是
``alice``（Viewer）。终端每次打印 ``read_listing``，可据此确认切换标签只查询
当前渠道；也可在 Python 中读取 ``fixture_query_counts(composition)``。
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

from fixtures.channel import browser_fixture as channel_fixture  # noqa: E402


PRODUCT_KEY = channel_fixture.PRODUCT_ROJAS


def _patch_paused_zero_listing(composition: Any, moderation_scenario: str = "success") -> None:
    """给一个真实多变体 Listing 注入安全的暂停/零库存只读响应。"""
    listing = composition.store.get_listing(
        channel_fixture.ACCOUNT_ML, f"lst-{channel_fixture.PLAN_ML_OK}"
    )
    if listing is None or listing.external_listing_id is None:
        raise RuntimeError("synthetic paused listing seed is missing")
    adapter = composition.adapters[channel_fixture.Channel.MERCADO_LIBRE]
    original = adapter.read_listing
    target_id = listing.external_listing_id

    def read_listing(account: Any, current: Any) -> Any:
        result = original(account, current)
        if str(current.external_listing_id) != str(target_id):
            return result
        doc = result.to_public()
        values = dict(doc.get("values") or {})
        values.update({
            "channel_status": "under_review",
            "sub_status": "forbidden",
            "available_quantity": 0,
            "available_units": 0,
            "currency_id": "CLP",
            "price": 15990,
            "sold_quantity": 3,
            "permalink": "https://www.mercadolibre.cl/synthetic-paused-listing",
            "user_product_id": "UP-SYNTHETIC-001",
            "family_id": "FAMILY-SYNTHETIC-001",
            "catalog_product_id": "CAT-SYNTHETIC-001",
            "tags": "paused_by_seller,out_of_stock",
            "moderation.query_status": "succeeded",
            "moderation.observed_at": "2026-10-08T02:14:00+00:00",
            "moderation.is_stale": 0,
            "moderation.count": 2,
            "moderation.0.code": "BRAND_NOT_AUTHORIZED",
            "moderation.0.id": "SYNTHETIC-REASON-001",
            "moderation.0.date_created": "2026-10-08T02:10:00+00:00",
            "moderation.0.reason": "No tenías acreditación para vender esta marca.",
            "moderation.0.remedy": "Submit documentation proving authorization to sell the brand.",
            "moderation.0.evidence_count": 1,
            "moderation.0.evidence.0.section": "image",
            "moderation.0.evidence.0.text": "Brand authorization could not be verified.",
            "moderation.1.code": "WRONG_CATEGORY",
            "moderation.1.id": "SYNTHETIC-REASON-002",
            "moderation.1.date_created": "2026-10-08T02:11:00+00:00",
            "moderation.1.reason": "The item is in the wrong category.",
            "moderation.1.remedy": "Choose the category that best matches the product.",
            "moderation.1.evidence_count": 1,
            "moderation.1.evidence.0.section": "category_id",
            "moderation.1.evidence.0.text": "Current category does not match item type.",
            # 合成 fixture URL，特意使用不对应真实商品的图片路径；前端仍直接请求官方 CDN host。
            "picture_ids": "fixture-listing-picture",
            "pictures_count": 1,
            "picture.fixture-listing-picture.url": "https://http2.mlstatic.com/D_NQ_NP_fixture-listing-picture.jpg",
        })
        if moderation_scenario == "stale":
            values["moderation.query_status"] = "failed"
            values["moderation.queried_at"] = "2026-10-08T02:20:00+00:00"
            values["moderation.is_stale"] = 1
        elif moderation_scenario == "empty":
            values["moderation.query_status"] = "succeeded"
            values["moderation.count"] = 0
            values["moderation.is_stale"] = 0
        elif moderation_scenario != "success":
            raise ValueError(f"unknown moderation scenario: {moderation_scenario}")
        for index, member in enumerate(current.members):
            if member.external_variant_id:
                picture_a = f"fixture-variant-{index}-front"
                picture_b = f"fixture-variant-{index}-back"
                values[f"variation.{member.external_variant_id}.available_quantity"] = 0
                values[f"variation.{member.external_variant_id}.price"] = 15990
                values[f"variation.{member.external_variant_id}.seller_sku"] = member.effective_seller_sku
                values[f"variation.{member.external_variant_id}.picture_ids"] = f"{picture_a},{picture_b}"
                values[f"variation.{member.external_variant_id}.pictures_count"] = 2
                values[f"picture.{picture_a}.url"] = f"https://http2.mlstatic.com/D_NQ_NP_fixture-variant-{index}-front.jpg"
                values[f"picture.{picture_b}.url"] = f"https://http2.mlstatic.com/D_NQ_NP_fixture-variant-{index}-back.jpg"
        doc["values"] = values
        return channel_fixture.ChannelResult(doc)

    adapter.read_listing = read_listing
    composition.synthetic_paused_listing_key = listing.listing_key


def _patch_disclosure_scenario(composition: Any) -> None:
    """提供合成的删除历史、在线审核 not_found 与暂停状态供浏览器验收。"""
    from commerce_ops.application.channel import ObservedSnapshot

    ml = composition.adapters[channel_fixture.Channel.MERCADO_LIBRE]
    deleted = composition.store.get_listing(
        channel_fixture.ACCOUNT_ML, f"lst-{channel_fixture.PLAN_ML_OK}"
    )
    online = composition.store.get_listing(
        channel_fixture.ACCOUNT_ML, f"lst-{channel_fixture.PLAN_ML_LIVEFAIL}"
    )
    paris_listing = composition.store.get_listing(
        channel_fixture.ACCOUNT_PARIS, f"lst-{channel_fixture.PLAN_PARIS_OK}"
    )
    if not deleted or not deleted.external_listing_id or not online or not online.external_listing_id or not paris_listing or not paris_listing.external_listing_id:
        raise RuntimeError("synthetic disclosure listings are missing")

    composition.store.save_listing(replace(
        deleted, lifecycle_status=channel_fixture.ListingLifecycleStatus.EXTERNAL_DELETED
    ))
    composition.snapshot_repo.put(ObservedSnapshot(
        listing_key=deleted.listing_key,
        channel=deleted.channel,
        channel_account_key=deleted.channel_account_key,
        observed_at=channel_fixture.t(300),
        external_listing_id=deleted.external_listing_id,
        values={
            "channel_status": "active",
            "available_units": 10,
            "family_id": "FAMILY-SYNTHETIC-MIXED-001",
        },
    ))
    ml.read_behavior[str(deleted.external_listing_id)] = "classified"

    ml.read_behavior[str(online.external_listing_id)] = "ok"
    original_ml_read = ml.read_listing

    def read_active_not_found(account: Any, listing: Any) -> Any:
        result = original_ml_read(account, listing)
        if listing.listing_key != online.listing_key:
            return result
        doc = result.to_public()
        values = dict(doc.get("values") or {})
        values.update({
            "channel_status": "active",
            "family_id": "FAMILY-SYNTHETIC-MIXED-001",
            "moderation.query_status": "failed",
            "moderation.error_code": "not_found",
            "moderation.count": 0,
            "moderation.is_stale": 0,
            "moderation.queried_at": channel_fixture.t(3601).isoformat(),
        })
        doc["values"] = values
        return channel_fixture.ChannelResult(doc)

    ml.read_listing = read_active_not_found

    paris = composition.adapters[channel_fixture.Channel.PARIS]
    original_paris_read = paris.read_listing

    def read_paused(account: Any, listing: Any) -> Any:
        result = original_paris_read(account, listing)
        if listing.listing_key != paris_listing.listing_key:
            return result
        doc = result.to_public()
        values = dict(doc.get("values") or {})
        values.update({"channel_status": "paused", "sub_status": "paused_by_seller"})
        doc["values"] = values
        return channel_fixture.ChannelResult(doc)

    paris.read_listing = read_paused
    composition.synthetic_deleted_listing_key = deleted.listing_key
    composition.synthetic_online_not_found_listing_key = online.listing_key
    composition.synthetic_paused_listing_key = paris_listing.listing_key


def _patch_read_logging(composition: Any) -> None:
    """输出每次真实实时读取，便于浏览器验证选中渠道隔离。"""
    for channel, adapter in composition.adapters.items():
        original = adapter.read_listing

        def read_listing(account: Any, listing: Any, *, _original=original, _channel=channel, _adapter=adapter) -> Any:
            result = _original(account, listing)
            count = _adapter.calls.count("read_listing")
            print(
                f"[channel-fixture] read_listing channel={_channel.value} "
                f"account={account.channel_account_key} listing={listing.listing_key} "
                f"count={count}",
                flush=True,
            )
            return result

        adapter.read_listing = read_listing


def fixture_query_counts(composition: Any) -> dict[str, int]:
    """返回 fake Adapter 的实时 Listing 查询次数（仅合成 fixture 辅助面）。"""
    return {
        channel.value: adapter.calls.count("read_listing")
        for channel, adapter in composition.adapters.items()
    }


def build_fixture(*, port: int = 8891, actor: str = "alice", moderation_scenario: str = "success") -> tuple[Any, Any]:
    """构造真实组合与商品详情 Web App；所有数据来自合成临时 SQLite。"""
    composition = channel_fixture.build_fixture_composition()
    if moderation_scenario == "disclosure":
        _patch_disclosure_scenario(composition)
    else:
        _patch_paused_zero_listing(composition, moderation_scenario)
    _patch_read_logging(composition)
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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="商品工作台渠道链接与状态合成浏览器 fixture")
    parser.add_argument("--host", choices=("127.0.0.1", "::1"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8891)
    parser.add_argument("--actor", choices=tuple(channel_fixture.DEMO_USERS), default="alice")
    parser.add_argument("--moderation-scenario", choices=("success", "stale", "empty", "disclosure"), default="success")
    return parser.parse_args(argv)


def run_fixture_server(*, host: str = "127.0.0.1", port: int = 8891, actor: str = "alice", moderation_scenario: str = "success") -> None:
    channel_fixture.validate_fixture_environment()
    composition, app = build_fixture(port=port, actor=actor, moderation_scenario=moderation_scenario)
    import uvicorn

    print("商品工作台渠道合成 fixture 已启动（真实临时 SQLite + fake Adapter）。")
    print(f"打开：http://{host}:{port}/products/{PRODUCT_KEY}#detail-channels")
    print(f"审核场景：{moderation_scenario}；美客多有 under_review + forbidden；Paris 有独立 Listing。")
    print("查询计数：每次真实 read_listing 会打印到本终端；Python 辅助：fixture_query_counts(composition)。")
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        composition.close()


if __name__ == "__main__":
    args = parse_args()
    run_fixture_server(host=args.host, port=args.port, actor=args.actor, moderation_scenario=args.moderation_scenario)
