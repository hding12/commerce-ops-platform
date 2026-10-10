"""本机固定组合库存浏览器验收夹具。

装配真实库存商品页、静态资源和 Inventory API，仅注入合成渠道查询 DTO。页面包含
同账号同 SKU 的单件链接与固定混合组合、组合两组件各自的基础件占用，以及一条
平台查询失败的链接。服务仅监听 loopback，不连接渠道或生产数据。

启动：

    COMMERCE_OPS_DATA_ROOT=/private/tmp/fixed-bundle-inventory-data \
    COMMERCE_OPS_SECRETS_ROOT=/private/tmp/fixed-bundle-inventory-secrets \
    uv run --project commerce-ops python \
      commerce-ops/tests/support/fixed_bundle_inventory_browser_fixture.py --port 8883

浏览器访问 http://127.0.0.1:8883/products/calzas-rojas/inventory （默认演示身份 bob）。
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from commerce_ops.application.contracts import Capability, ExecutionContext, NotFoundError
from commerce_ops.web import FixedUserAccessResolver, create_app


_BASE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "inventory" / "browser_fixture.py"
_SPEC = importlib.util.spec_from_file_location("fixed_bundle_inventory_base_fixture", _BASE_PATH)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError("the synthetic inventory browser fixture could not be loaded")
base = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = base
_SPEC.loader.exec_module(base)

PRODUCT_KEY = base.FIXTURE_PRODUCT_KEY
ACCOUNT_SINGLE = "bundle-demo-ml-account"
ACCOUNT_FAILED = "bundle-demo-error-account"
BUNDLE_SKU = base.SKU_STD
SECOND_COMPONENT_SKU = base.SKU_ROJ
FAILED_QUERY_SKU = base.SKU_NEG
SYNTHETIC_NOTICE = (
    '<p class="fixture-notice" role="note">固定组合库存合成验收数据：查询为本地假结果，'
    '不连接渠道或库存 Worker。</p>'
)


class FixedBundleDemoDistribution:
    """返回与本次 Application overview DTO 同形的合成查询结果。"""

    def __init__(self, state: Any) -> None:
        self._state = state

    def channels(self, ctx: ExecutionContext, product_key: str) -> dict[str, Any]:
        base._require_read(ctx)
        if product_key != self._state.product_key:
            raise NotFoundError("synthetic product was not found")
        accounts = [
            {"channel_account_key": ACCOUNT_SINGLE, "account_label": "合成主店", "channel": "mercado_libre"},
            {"channel_account_key": ACCOUNT_FAILED, "account_label": "合成查询失败店", "channel": "mercado_libre"},
        ]
        std_rows = [
            {
                "channel_account_key": ACCOUNT_SINGLE, "listing_key": "fixture-single-listing",
                "member_key": "fixture-single-member", "external_member_id": None,
                "quantity": 3, "status": "ok", "queried_at": base._T0.isoformat(),
                "confirmed_base_units": 3, "unknown_base_units": 0,
                "confirmed_quantity": 11, "unknown_exposure_quantity": 0,
                "can_sync": True, "reason": None, "units_per_sale": 1,
            },
            {
                **_bundle_row(BUNDLE_SKU, 2, 4, 8),
                "confirmed_quantity": 11,
            },
            {
                "channel_account_key": ACCOUNT_FAILED, "listing_key": "fixture-failed-listing",
                "member_key": "fixture-failed-member", "external_member_id": None,
                "quantity": None, "status": "error", "queried_at": base._T0.isoformat(),
                "confirmed_base_units": 0, "unknown_base_units": 0,
                "confirmed_quantity": 0, "unknown_exposure_quantity": 0,
                "can_sync": False, "reason": "inventory_query_failed", "units_per_sale": 1,
            },
        ]
        second_rows = [{
            **_bundle_row(SECOND_COMPONENT_SKU, 1, 4, 4),
            "confirmed_quantity": 4,
        }]
        channels_by_sku = {
            BUNDLE_SKU: std_rows,
            SECOND_COMPONENT_SKU: second_rows,
            FAILED_QUERY_SKU: [],
        }
        skus = [{"internal_sku": sku, "channels": channels_by_sku.get(sku, [])}
                for sku in base.REGISTRY_SKUS]
        return {
            "product_key": product_key,
            "accounts": accounts,
            "skus": skus,
            "capabilities": {
                "preview": ctx.has_capability(Capability.PRODUCT_WRITE),
                "confirm": ctx.has_capability(Capability.CHANNEL_PUBLISH),
            },
            "distributions": [],
        }

    def preview(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the browser fixture does not execute distribution previews")

    def confirm(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the browser fixture does not execute distribution jobs")

    def get(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the browser fixture has no saved distribution jobs")

    def reconcile(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the browser fixture does not execute reconciliation")


def _bundle_row(internal_sku: str, units_per_set: int, platform_sets: int,
                confirmed_units: int) -> dict[str, Any]:
    return {
        "channel_account_key": ACCOUNT_SINGLE, "listing_key": "fixture-fixed-bundle-listing",
        "member_key": "fixture-fixed-bundle-member", "external_member_id": None,
        "quantity": platform_sets, "status": "unsupported", "queried_at": base._T0.isoformat(),
        "confirmed_base_units": confirmed_units, "unknown_base_units": 0,
        "confirmed_quantity": confirmed_units, "unknown_exposure_quantity": 0,
        "can_sync": False, "reason": "fixed_bundle_inventory_read_only",
        "packaging_id": "fixture-fixed-bundle", "plan_id": "fixture-confirmed-plan",
        "snapshot_seq": 2, "packaging_kind": "fixed_bundle", "packaging_name": "红M蓝L混合组合",
        "units_per_sale": units_per_set, "component_quantity_per_set": units_per_set,
        "bundle_components": [
            {"internal_sku": BUNDLE_SKU, "quantity": 2},
            {"internal_sku": SECOND_COMPONENT_SKU, "quantity": 1},
        ],
    }


def build_fixed_bundle_inventory_fixture(*, port: int = 8883):
    composition = base.build_fixture_composition(use_sqlite=False)
    state = composition.state
    for sku, quantity in ((BUNDLE_SKU, 20), (SECOND_COMPONENT_SKU, 10), (FAILED_QUERY_SKU, 5)):
        prior = state.balances[sku]
        state.balances[sku] = replace(prior, on_hand=quantity, revision=prior.revision + 1)
    state.rows[BUNDLE_SKU] = [base.ChannelAllocation(
        internal_sku=BUNDLE_SKU, channel_account_key=ACCOUNT_SINGLE,
        confirmed_quantity=11, unknown_exposure_quantity=0,
    )]
    state.rows[SECOND_COMPONENT_SKU] = [base.ChannelAllocation(
        internal_sku=SECOND_COMPONENT_SKU, channel_account_key=ACCOUNT_SINGLE,
        confirmed_quantity=4, unknown_exposure_quantity=0,
    )]
    state.rows[FAILED_QUERY_SKU] = []
    inventory_services = replace(
        composition.inventory_bundle(),
        distributions=FixedBundleDemoDistribution(state),
    )
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(base.DEMO_USERS)),
        csrf_secret=base.FIXTURE_CSRF_SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1", "::1"},
        allowed_hosts={
            "127.0.0.1", f"127.0.0.1:{port}", "::1", f"[::1]:{port}",
            "localhost", f"localhost:{port}", "testserver",
        },
        inventory_services=inventory_services,
        media_services=composition.media_bundle(),
    )
    app.add_middleware(_FixtureNoticeMiddleware)
    return base.demo_identity_app(app, actor="bob"), composition


class _FixtureNoticeMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not scope.get("path", "").endswith("/inventory"):
            await self.app(scope, receive, send)
            return
        messages = []

        async def capture(message):
            messages.append(message)

        await self.app(scope, receive, capture)
        body = b"".join(message.get("body", b"") for message in messages
                         if message.get("type") == "http.response.body")
        body = body.replace(b'<div id="inventory-workspace"',
                            (SYNTHETIC_NOTICE + '<div id="inventory-workspace"').encode(), 1)
        start = next((message for message in messages
                      if message.get("type") == "http.response.start"), None)
        if start is None:
            for message in messages:
                await send(message)
            return
        await send({**start, "headers": [(key, value) for key, value in start.get("headers", [])
                                         if key.lower() != b"content-length"]})
        await send({"type": "http.response.body", "body": body})


def run_fixture_server(*, port: int = 8883) -> None:
    base.validate_fixture_environment()
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    app, composition = build_fixed_bundle_inventory_fixture(port=port)
    import uvicorn

    print(f"固定组合库存合成页面运行在 http://127.0.0.1:{port}/products/{PRODUCT_KEY}/inventory")
    print("数据为本地合成查询结果，不连接渠道或库存 Worker。")
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
    finally:
        composition.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="固定组合库存合成浏览器验收夹具（仅 loopback）")
    parser.add_argument("--port", type=int, default=8883)
    args = parser.parse_args(argv)
    run_fixture_server(port=args.port)


if __name__ == "__main__":
    main()
