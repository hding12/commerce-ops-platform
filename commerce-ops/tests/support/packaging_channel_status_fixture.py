"""销售包装渠道状态浏览器 fixture（仅合成账号、链接与实时状态）。

启动时必须设置新的临时 COMMERCE_OPS_DATA_ROOT 和 COMMERCE_OPS_SECRETS_ROOT：

    uv run --project commerce-ops python \
      commerce-ops/tests/support/packaging_channel_status_fixture.py --port 8898

打开 http://127.0.0.1:8898/products/calzas-rojas/sales-packaging 。频道状态 API
由本文件的 ASGI 包装器直接返回合成 JSON；不会调用渠道服务或平台。
浏览器可以读取 GET /__fixture__/query-counts 查看只读请求计数，用来确认展开账号详情不会重复查询。
"""
from __future__ import annotations

import argparse
from typing import Any

from starlette.responses import JSONResponse

from sales_packaging_channel_fixture import build_fixture


PRODUCT_KEY = "calzas-rojas"
ACCOUNTS = [
    {"channel": "mercado_libre", "channel_account_key": "ml-account-01", "display_name": "Mercado 1", "status": "enabled"},
    {"channel": "mercado_libre", "channel_account_key": "ml-account-02", "display_name": "Mercado 2", "status": "enabled"},
    {"channel": "paris", "channel_account_key": "paris-account-01", "display_name": "Paris 1", "status": "enabled"},
    {"channel": "mercado_libre", "channel_account_key": "ml-account-disabled", "display_name": "Mercado paused account", "status": "disabled"},
]


def _listing(key: str, account: str, external_id: str, package: str, version: int, kind: str, lifecycle: str = "active") -> dict[str, Any]:
    return {
        "listing_key": key,
        "channel": "mercado_libre" if account.startswith("ml-") else "paris",
        "channel_account_key": account,
        "product_key": PRODUCT_KEY,
        "external_listing_id": external_id,
        "lifecycle_status": lifecycle,
        "frozen_packaging": {"packaging_id": package, "packaging_version": version, "kind": kind},
    }


LISTINGS = [
    _listing("synthetic-active", "ml-account-01", "EXT-ACTIVE", "pkg-rojas-3", 1, "uniform"),
    _listing("synthetic-duplicate", "ml-account-01", "EXT-DUPLICATE", "pkg-rojas-3", 1, "uniform"),
    _listing("synthetic-failed", "ml-account-01", "EXT-FAILED", "pkg-rojas-3", 1, "uniform"),
    _listing("synthetic-paused", "paris-account-01", "EXT-PAUSED", "pkg-rojas-3", 1, "uniform"),
    _listing("synthetic-deleted", "ml-account-disabled", "EXT-DELETED", "pkg-rojas-3", 1, "uniform", "external_deleted"),
    _listing("synthetic-history", "ml-account-02", "EXT-HISTORY", "pkg-rojas-3", 1, "uniform"),
    _listing("synthetic-bundle", "ml-account-02", "EXT-BUNDLE", "bundle-rojas-mixed", 7, "fixed_bundle"),
    {"listing_key": "legacy-unknown-package", "channel": "mercado_libre",
     "channel_account_key": "ml-account-disabled", "product_key": PRODUCT_KEY,
     "external_listing_id": "EXT-LEGACY", "lifecycle_status": "active"},
]


class SyntheticChannelStatusASGI:
    """用明确合成投影替代真实渠道 API 请求，其余请求进入真实合成 fixture。"""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.query_counts: dict[str, int] = {}

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("method") == "GET":
            path = scope.get("path", "")
            if path == "/__fixture__/query-counts":
                await JSONResponse({"data": dict(self.query_counts)})(scope, receive, send)
                return
            if path == f"/api/v1/products/{PRODUCT_KEY}/sales-packagings":
                response = JSONResponse({"data": {
                    "product_key": PRODUCT_KEY,
                    "current_product_revision_id": "rev-calzas-rojas-4",
                    "unit_basis_blocked_reason": None,
                    "unit_basis_confirmation_required": False,
                    "base_unit_confirmation_required": False,
                    "can_write": False,
                    "items": [
                        {"packaging_id": "pkg-rojas-3", "product_key": PRODUCT_KEY,
                         "units_per_sale": 3, "internal_skus": ["SKU-CALZAS-STD", "SKU-CALZAS-ROJ"],
                         "hero_version_id": "hero-synthetic-ml", "active": True, "version": 2,
                         "unit_basis_revision_id": "rev-calzas-rojas-4"},
                        {"packaging_id": "pkg-rojas-5", "product_key": PRODUCT_KEY,
                         "units_per_sale": 5, "internal_skus": ["SKU-CALZAS-STD", "SKU-CALZAS-ROJ"],
                         "hero_version_id": None, "active": True, "version": 1,
                         "unit_basis_revision_id": "rev-calzas-rojas-4"},
                        {"packaging_id": "bundle-rojas-mixed", "product_key": PRODUCT_KEY,
                         "kind": "fixed_bundle", "name": "Kit mixto sintético", "units_per_sale": 3,
                         "components": [{"internal_sku": "SKU-CALZAS-STD", "quantity": 2},
                                        {"internal_sku": "SKU-CALZAS-ROJ", "quantity": 1}],
                         "active": True, "version": 8,
                         "publish_readiness": {"ready": True, "issues": []}},
                    ],
                }})
                await response(scope, receive, send)
                return
            if path == f"/api/v1/channel/products/{PRODUCT_KEY}/listings":
                self.query_counts["product_listings"] = self.query_counts.get("product_listings", 0) + 1
                response = JSONResponse({"data": {
                    "product_key": PRODUCT_KEY,
                    "accounts": ACCOUNTS[:3],
                    "visible_accounts": ACCOUNTS,
                    "listings": LISTINGS,
                }})
                await response(scope, receive, send)
                return
            if path.startswith("/api/v1/channel/listings/"):
                key = path.rsplit("/", 1)[-1]
                self.query_counts[key] = self.query_counts.get(key, 0) + 1
                row = next((listing for listing in LISTINGS if listing["listing_key"] == key), None)
                if row is None:
                    await JSONResponse({"error": {"code": "not_found"}}, status_code=404)(scope, receive, send)
                    return
                if key == "synthetic-paused":
                    status = "paused"
                elif key == "synthetic-history":
                    status = "active"
                else:
                    status = "active"
                if key == "synthetic-failed":
                    await JSONResponse({"data": {
                        "listing": row,
                        "query": {"query_status": "failed", "snapshot_is_stale": True,
                                  "snapshot": None},
                    }})(scope, receive, send)
                    return
                await JSONResponse({"data": {
                    "listing": row,
                    "query": {"query_status": "succeeded", "snapshot_is_stale": False,
                              "snapshot": {"values": {"channel_status": status}}},
                }})(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_status_fixture(*, port: int = 8898, actor: str = "peter"):
    composition, app = build_fixture(port=port, actor=actor, fixed_bundle=True)
    return composition, SyntheticChannelStatusASGI(app)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8898)
    parser.add_argument("--actor", default="peter")
    args = parser.parse_args()
    composition, app = build_status_fixture(port=args.port, actor=args.actor)
    import uvicorn
    print(f"销售包装渠道状态合成 fixture：http://127.0.0.1:{args.port}/products/{PRODUCT_KEY}/sales-packaging")
    print("所有 visible_accounts、Listing 与实时状态均由合成 JSON 返回；未连接渠道服务。")
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        composition.close()
