"""固定组合可售套数真实页面夹具（仅合成数据、loopback）。

启动：

    COMMERCE_OPS_DATA_ROOT=/private/tmp/bundle-quantity-data \
    COMMERCE_OPS_SECRETS_ROOT=/private/tmp/bundle-quantity-secrets \
    uv run --project commerce-ops python \
      commerce-ops/tests/support/bundle_quantity_browser_fixture.py --port 8884 --actor dana

访问 http://127.0.0.1:8884/products/calzas-rojas/inventory；默认 bob 可预览，传 --actor dana 可确认。
默认确认返回 UNKNOWN，可点“对账当前渠道状态”验证结果恢复；添加 --mode success 可直接回读成功。
所有渠道数量与库存为合成值；fixture 不连接渠道、Worker 或正式数据。
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path
from typing import Any

from fastapi import Depends
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse

from commerce_ops.application.contracts import Capability, ExecutionContext, NotFoundError, PermissionDeniedError
from commerce_ops.web.deps import web_execution_context


_BASE_PATH = Path(__file__).resolve().parents[1] / "support" / "fixed_bundle_inventory_browser_fixture.py"
_SPEC = importlib.util.spec_from_file_location("bundle_quantity_inventory_base_fixture", _BASE_PATH)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError("the fixed bundle inventory base fixture could not be loaded")
base = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = base
_SPEC.loader.exec_module(base)

PRODUCT_KEY = base.PRODUCT_KEY
SINGLE_ACCOUNT = base.ACCOUNT_SINGLE
THIRD_COMPONENT_SKU = base.base.SKU_NEG
COMPONENTS = [
    {"internal_sku": base.BUNDLE_SKU, "quantity": 2},
    {"internal_sku": base.SECOND_COMPONENT_SKU, "quantity": 1},
    {"internal_sku": THIRD_COMPONENT_SKU, "quantity": 1},
]
CURRENT_OCCUPATION = {base.BUNDLE_SKU: 8, base.SECOND_COMPONENT_SKU: 4, THIRD_COMPONENT_SKU: 4}
ON_HAND = {base.BUNDLE_SKU: 20, base.SECOND_COMPONENT_SKU: 10, THIRD_COMPONENT_SKU: 5}


class BundleQuantityDistribution(base.FixedBundleDemoDistribution):
    latest: "BundleQuantityDistribution | None" = None

    def __init__(self, state: Any, mode: str = "unknown") -> None:
        super().__init__(state)
        self.mode = mode
        self.plan: dict[str, Any] | None = None
        BundleQuantityDistribution.latest = self
        state.rows[THIRD_COMPONENT_SKU] = [base.base.ChannelAllocation(
            internal_sku=THIRD_COMPONENT_SKU,
            channel_account_key=SINGLE_ACCOUNT,
            confirmed_quantity=CURRENT_OCCUPATION[THIRD_COMPONENT_SKU],
            unknown_exposure_quantity=0,
        )]

    def channels(self, ctx: ExecutionContext, product_key: str) -> dict[str, Any]:
        result = super().channels(ctx, product_key)
        for row in result["skus"]:
            sku = row["internal_sku"]
            channels = row["channels"]
            bundle = next((item for item in channels if item.get("packaging_kind") == "fixed_bundle"), None)
            if sku == THIRD_COMPONENT_SKU and bundle is None:
                bundle = base._bundle_row(sku, 1, 4, CURRENT_OCCUPATION[sku])
                bundle["channel_account_key"] = SINGLE_ACCOUNT
                bundle["confirmed_quantity"] = CURRENT_OCCUPATION[sku]
                channels.append(bundle)
            if bundle is not None:
                bundle["can_adjust_bundle"] = True
                bundle["bundle_adjust_reason"] = None
                bundle["bundle_components"] = COMPONENTS
                bundle["confirmed_base_units"] = CURRENT_OCCUPATION[sku]
                bundle["confirmed_quantity"] = 11 if sku == base.BUNDLE_SKU else CURRENT_OCCUPATION[sku]
        result["distributions"] = ([{
            "distribution_id": self.plan["distribution_id"],
            "status": self.plan["status"], "reason": self.plan["reason"],
            "created_at": self.plan["created_at"], "target_kind": "fixed_bundle",
            "bundle_target": self.plan["bundle_target"],
        }] if self.plan else [])
        return result

    def preview(self, ctx: ExecutionContext, product_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_plan_owner(ctx, product_key)
        if not ctx.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("editor capability required")
        target = payload.get("bundle_target", {})
        if payload.get("target_kind") != "fixed_bundle" or target.get("channel_account_key") != SINGLE_ACCOUNT \
                or target.get("listing_key") != "fixture-fixed-bundle-listing" \
                or target.get("member_key") != "fixture-fixed-bundle-member":
            raise ValueError("fixture target identity mismatch")
        quantity = target.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
            raise ValueError("fixture quantity must be a nonnegative integer")
        other_occupation = {base.BUNDLE_SKU: 3, base.SECOND_COMPONENT_SKU: 0, THIRD_COMPONENT_SKU: 0}
        max_sets = min((ON_HAND[sku] - other_occupation[sku]) // item["quantity"]
                       for sku, item in zip((base.BUNDLE_SKU, base.SECOND_COMPONENT_SKU, THIRD_COMPONENT_SKU), COMPONENTS))
        target_projection = {
            "channel_account_key": SINGLE_ACCOUNT, "listing_key": target["listing_key"],
            "member_key": target["member_key"], "external_listing_id": "fixture-external-listing",
            "sale_identity": "fixture-sale-identity", "packaging_id": "fixture-fixed-bundle",
            "plan_id": "fixture-confirmed-plan", "snapshot_seq": 2,
            "packaging_name": "红M蓝L混合组合", "current_quantity": 4,
            "target_quantity": quantity, "max_available_sets": max_sets,
        }
        components = []
        for item in COMPONENTS:
            sku = item["internal_sku"]
            components.append({
                "internal_sku": sku, "variant_id": f"variant-{sku}",
                "quantity_per_set": item["quantity"], "on_hand": ON_HAND[sku],
                "balance_revision": 4, "current_link_occupation": CURRENT_OCCUPATION[sku],
                "target_required": quantity * item["quantity"],
                "available": ON_HAND[sku] - other_occupation[sku],
                "reserve_delta": quantity * item["quantity"] - CURRENT_OCCUPATION[sku],
            })
        self.plan = {
            "distribution_id": "fixture-bundle-quantity-001", "version": 1,
            "product_key": product_key, "target_kind": "fixed_bundle", "status": "PREVIEW",
            "reason": payload["reason"], "created_at": "2026-10-11T00:00:00+00:00",
            "bundle_target": target_projection, "components": components,
            "items": [], "steps": [],
        }
        return dict(self.plan)

    def confirm(self, ctx: ExecutionContext, product_key: str, distribution_id: str) -> dict[str, Any]:
        if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
            raise PermissionDeniedError("publisher capability required")
        if not self.plan or self.plan["distribution_id"] != distribution_id:
            raise NotFoundError("fixture distribution not found")
        self._require_plan_owner(ctx, product_key)
        self.plan["status"] = "SUCCEEDED" if self.mode == "success" else "UNKNOWN"
        return dict(self.plan)

    def get(self, ctx: ExecutionContext, product_key: str, distribution_id: str) -> dict[str, Any]:
        self._require_plan_owner(ctx, product_key)
        if not self.plan or self.plan["distribution_id"] != distribution_id:
            raise NotFoundError("fixture distribution not found")
        return dict(self.plan)

    def reconcile(self, ctx: ExecutionContext, product_key: str, distribution_id: str) -> dict[str, Any]:
        if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
            raise PermissionDeniedError("publisher capability required")
        self._require_plan_owner(ctx, product_key)
        if not self.plan or self.plan["distribution_id"] != distribution_id:
            raise NotFoundError("fixture distribution not found")
        self.plan["status"] = "SUCCEEDED"
        return dict(self.plan)

    def _require_plan_owner(self, ctx: ExecutionContext, product_key: str) -> None:
        base.base._require_read(ctx)
        if product_key != self._state.product_key:
            raise NotFoundError("synthetic product was not found")


def _insert_fixture_routes(app) -> None:
    async def preview(product_key: str, payload: dict[str, Any], ctx: ExecutionContext = Depends(web_execution_context)):
        distribution = BundleQuantityDistribution.latest
        if distribution is None:
            raise RuntimeError("fixture distribution is unavailable")
        return JSONResponse({"data": distribution.preview(ctx, product_key, payload)})

    async def confirm(product_key: str, distribution_id: str,
                      ctx: ExecutionContext = Depends(web_execution_context)):
        distribution = BundleQuantityDistribution.latest
        if distribution is None:
            raise RuntimeError("fixture distribution is unavailable")
        return JSONResponse({"data": distribution.confirm(ctx, product_key, distribution_id)})

    async def get_state(product_key: str, distribution_id: str,
                        ctx: ExecutionContext = Depends(web_execution_context)):
        distribution = BundleQuantityDistribution.latest
        if distribution is None:
            raise RuntimeError("fixture distribution is unavailable")
        return JSONResponse({"data": distribution.get(ctx, product_key, distribution_id)})

    async def reconcile(product_key: str, distribution_id: str,
                        ctx: ExecutionContext = Depends(web_execution_context)):
        distribution = BundleQuantityDistribution.latest
        if distribution is None:
            raise RuntimeError("fixture distribution is unavailable")
        return JSONResponse({"data": distribution.reconcile(ctx, product_key, distribution_id)})

    routes = [
        APIRoute("/api/v1/products/{product_key}/inventory/distributions/preview", preview, methods=["POST"]),
        APIRoute("/api/v1/products/{product_key}/inventory/distributions/{distribution_id}/confirm", confirm, methods=["POST"]),
        APIRoute("/api/v1/products/{product_key}/inventory/distributions/{distribution_id}/reconcile", reconcile, methods=["POST"]),
        APIRoute("/api/v1/products/{product_key}/inventory/distributions/{distribution_id}", get_state, methods=["GET"]),
    ]
    app.router.routes[0:0] = routes


def build_bundle_quantity_browser_fixture(*, port: int = 8884, mode: str = "unknown", actor: str = "bob"):
    original = base.FixedBundleDemoDistribution
    original_identity = base.base.demo_identity_app

    class _SelectedDistribution(BundleQuantityDistribution):
        def __init__(self, state: Any) -> None:
            super().__init__(state, mode)

    base.FixedBundleDemoDistribution = _SelectedDistribution
    base.base.demo_identity_app = lambda app, *, actor: app
    try:
        app, composition = base.build_fixed_bundle_inventory_fixture(port=port)
    finally:
        base.FixedBundleDemoDistribution = original
        base.base.demo_identity_app = original_identity
    _insert_fixture_routes(app)
    demo_app = original_identity(app, actor=actor)
    demo_app.test_app = app
    return demo_app, composition


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="固定组合可售套数真实浏览器合成夹具")
    parser.add_argument("--port", type=int, default=8884)
    parser.add_argument("--mode", choices=("unknown", "success"), default="unknown")
    parser.add_argument("--actor", choices=("bob", "dana"), default="bob")
    args = parser.parse_args(argv)
    base.base.validate_fixture_environment()
    app, composition = build_bundle_quantity_browser_fixture(port=args.port, mode=args.mode, actor=args.actor)
    import uvicorn

    print(f"固定组合可售套数合成页面运行在 http://127.0.0.1:{args.port}/products/{PRODUCT_KEY}/inventory")
    print(f"测试账号：{args.actor}；确认结果模式：{args.mode}；仅合成数据，不连接渠道或库存 Worker。")
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    finally:
        composition.close()


if __name__ == "__main__":
    main()
