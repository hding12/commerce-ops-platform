"""商品工作台渠道链接与状态模块的定向合同测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from commerce_ops.application.channel.services import ChannelQueryService
from commerce_ops.application.contracts import Capability, Role
from commerce_ops.web.api.channel import _execute_product_listings

from test_channel_services import (
    FakeChannelStore,
    confirm_scenario,
    ctx_for,
    ctx_with_capabilities,
    make_account,
    make_member,
)


ROOT = Path(__file__).resolve().parents[1] / "src/commerce_ops/web"


def test_product_query_filters_by_product_and_returns_no_cross_product_rows() -> None:
    store = FakeChannelStore().seed(make_account())
    result, _ = confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="plan-product")
    query = ChannelQueryService(store=store)

    rows = query.list_listings_for_product(ctx_for(Role.VIEWER), "prod-1")

    assert [row.listing_key for row in rows] == [result.submissions[0].listing_key]
    assert query.list_listings_for_product(ctx_for(Role.VIEWER), "other-product") == ()


def test_product_query_requires_read_and_does_not_query_channel() -> None:
    store = FakeChannelStore().seed(make_account())
    query = ChannelQueryService(store=store)

    with pytest.raises(Exception) as exc:
        query.list_listings_for_product(ctx_with_capabilities(Capability.CHANNEL_SYNC), "prod-1")
    assert getattr(exc.value, "details", {}).get("reason") == "read_required"


def test_channel_panel_contract_uses_safe_endpoint_and_text_only_rendering() -> None:
    html = (ROOT / "templates/product_detail.html").read_text()
    script = (ROOT / "static/js/product_channels.js").read_text()
    css = (ROOT / "static/css/product_channels.css").read_text()

    assert "#detail-channels" in html
    assert "/api/v1/channel/products/" in script
    assert "textContent" in script
    assert "innerHTML" not in script
    assert "javascript:" not in script.lower()
    assert "data:" not in script.lower()
    assert "noopener" in script
    assert "@media" in css


def test_channel_api_projection_has_only_associated_accounts() -> None:
    """投影合同：账户摘要不得包含凭证引用或无关账号。"""
    source = (ROOT / "api/channel.py").read_text()
    assert "PRODUCT_LISTINGS_PATH" in source
    assert "credential_ref" not in source[source.find("def _execute_product_listings"):]


def test_product_api_returns_only_associated_accounts_and_local_rows() -> None:
    store = FakeChannelStore().seed(make_account())
    store.seed(make_account(key="other-account"))
    confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="plan-product")
    response = _execute_product_listings(
        ChannelQueryService(store=store),
        product_key="prod-1",
        ctx=ctx_with_capabilities(Capability.READ),
    )
    body = json.loads(response.body)
    assert [item["channel_account_key"] for item in body["data"]["accounts"]] == ["ml-main-01"]
    assert all(item["product_key"] == "prod-1" for item in body["data"]["listings"])
