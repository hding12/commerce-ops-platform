"""30 SKU 渠道分配长表的本地浏览器验收夹具。

本夹具复用 ``browser_fixture.py`` 的合成状态、真实 ``create_app``、库存页面模板、
静态资源、安全中间件和库存 API；只在组合内替换商品工作区/库存查询，并将本地
``DemoDistribution`` 注入正式库存分配服务接口。分配预览与确认均为假结果，不连接渠道、不调用 Worker，
因此**不能用于 Worker 执行验收**。服务只监听回环地址，全部数据和缩略图为合成值。

真实浏览器启动（数据根必须是临时路径）：

.. code-block:: console

    COMMERCE_OPS_DATA_ROOT=/private/tmp/inventory-distribution-data \\
    COMMERCE_OPS_SECRETS_ROOT=/private/tmp/inventory-distribution-secrets \\
    uv run --project commerce-ops python \\
      commerce-ops/tests/fixtures/inventory/distribution_browser_fixture.py \\
      --port 8879 --actor bob

然后打开 ``http://127.0.0.1:8879/products/calzas-rojas/inventory``。
"""

from __future__ import annotations

import argparse
import hashlib
from dataclasses import replace
from datetime import timedelta
from typing import Any

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
)

try:  # direct script execution puts this directory on sys.path
    import browser_fixture as base
except ModuleNotFoundError:  # test-module import through the namespace package
    from fixtures.inventory import browser_fixture as base


SKU_COUNT = 30
SYNTHETIC_SKUS = tuple(base.REGISTRY_SKUS) + tuple(
    f"DIST-{index:04d}" for index in range(4, SKU_COUNT + 1)
)
# One row intentionally demonstrates two packaging identities for the same SKU
# and account. The two remote quantities are sale packs; occupancy is base units.
PACKAGING_DEMO_SKU = SYNTHETIC_SKUS[0]
PACKAGING_DEMO_LINKS = (
    {"channel_account_key": "ml-account-01", "listing_key": "fixture-listing-single",
     "member_key": "fixture-member-single", "packaging_id": "fixture-pack-single",
     "plan_id": "fixture-plan-single", "snapshot_seq": 1, "units_per_sale": 1,
     "quantity": 4, "confirmed_base_units": 4, "unknown_base_units": 0},
    {"channel_account_key": "ml-account-01", "listing_key": "fixture-listing-three",
     "member_key": "fixture-member-three", "packaging_id": "fixture-pack-three",
     "plan_id": "fixture-plan-three", "snapshot_seq": 1, "units_per_sale": 3,
     "quantity": 2, "confirmed_base_units": 6, "unknown_base_units": 0},
)
ACCOUNT_ROWS = (
    {"channel_account_key": "ml-account-01", "account_label": "ML 主店", "channel": "mercado_libre"},
    {"channel_account_key": "ml-account-02", "account_label": "ML 备用店", "channel": "mercado_libre"},
    {"channel_account_key": "paris-account-01", "account_label": "Paris 店", "channel": "paris"},
)
SYNTHETIC_NOTICE = (
    '<p class="fixture-notice" role="note">合成长表验收数据：渠道预览与确认均为本地合成结果，'
    '不调用渠道 Worker，不用于 Worker 验收。</p>'
)


def _inventory_module() -> Any:
    from commerce_ops.application.inventory import contracts as contracts
    from commerce_ops.application.inventory.allocation import (
        derive_availability_snapshot,
    )

    class LongInventoryQuery(base.FixtureInventoryQuery):
        def _product_skus(self, key: str) -> list[str]:
            if key != self._state.product_key:
                return super()._product_skus(key)
            return list(SYNTHETIC_SKUS)

        def get_sku_movements(self, product_key: object, internal_sku: object,
                              context: object, limit: int):
            base._require_read(context)
            sku = str(internal_sku)
            if sku not in SYNTHETIC_SKUS:
                return super().get_sku_movements(product_key, internal_sku, context, limit)
            items = self._state.movements_for(sku)
            return tuple(items[-int(limit):] if limit is not None else items)

    class LongAllocationQuery(base.FixtureAllocationQuery):
        def _views(self, product_key: object, context: object):
            base._require_read(context)
            self._require_product(str(product_key))
            views = []
            for sku in SYNTHETIC_SKUS:
                rows = self._state.allocation_rows(sku)
                snapshot = derive_availability_snapshot(sku, self._state.on_hand(sku), rows)
                views.append(base.SkuAllocationView(sku, snapshot, rows))
            return tuple(views)

        def get_product_availability(self, product_key: object, context: object):
            return self._views(product_key, context)

        def get_sku_availability(self, product_key: object, internal_sku: object,
                                 context: object):
            base._require_read(context)
            self._require_product(str(product_key))
            sku = str(internal_sku)
            if sku not in SYNTHETIC_SKUS:
                return super().get_sku_availability(product_key, internal_sku, context)
            rows = self._state.allocation_rows(sku)
            snapshot = derive_availability_snapshot(sku, self._state.on_hand(sku), rows)
            return base.SkuAllocationDetailView(sku, snapshot, rows, ())

    class LongWorkspaceQuery:
        def __init__(self, state: Any) -> None:
            self._state = state

        def query(self, product_key: object, context: object):
            base._require_read(context)
            if str(product_key) != self._state.product_key:
                return base.FixtureWorkspaceQuery(self._state).query(product_key, context)
            variants = []
            for index, sku in enumerate(SYNTHETIC_SKUS, start=1):
                color = "Rojo" if index % 2 else "Negro"
                size = f"T{((index - 1) % 12) + 1:02d}"
                media = base.MediaWorkspaceMediaView(
                    sha256=self._state.thumbnail_sha[sku], filename=f"synthetic-{index:02d}.png"
                )
                variants.append(base.MediaWorkspaceVariantView(
                    variant_id=f"distribution-variant-{index:02d}",
                    variant_key=f"variant-{index:02d}", status="active",
                    dimensions={"color": color, "size": size}, internal_sku=sku,
                    detail_media=(media,),
                ))
            style = base.MediaWorkspaceStyleView(
                style_id="distribution-style", style_key="LONG-TABLE",
                name="Calzas de muestra sintética", status="active", variants=tuple(variants),
            )
            return base.MediaWorkspaceView(
                product_key=self._state.product_key,
                product_name="Calzas de prueba · 30 SKU sintéticos",
                product_status="active", product_type_key=self._state.product_type_key,
                revision_id="distribution-browser-revision", revision_number=1,
                style_count=1, variant_count=SKU_COUNT, active_variant_count=SKU_COUNT,
                styles=(style,),
            )

    return contracts.InventoryBalance, LongInventoryQuery, LongAllocationQuery, LongWorkspaceQuery


InventoryBalance, LongInventoryQuery, LongAllocationQuery, LongWorkspaceQuery = _inventory_module()


def _synthetic_state(composition: Any) -> None:
    """扩展基 fixture 到 30 个 SKU；不创建或读取运行态文件。"""
    state = composition.state
    accounts = [row["channel_account_key"] for row in ACCOUNT_ROWS]
    for index, sku in enumerate(SYNTHETIC_SKUS, start=1):
        if sku == PACKAGING_DEMO_SKU:
            state.balances[sku] = InventoryBalance(
                internal_sku=sku, on_hand=18, revision=1,
                updated_at=base._T0 + timedelta(minutes=index),
            )
        if sku not in state.balances:
            state.balances[sku] = InventoryBalance(
                internal_sku=sku, on_hand=12 + (index % 9), revision=1,
                updated_at=base._T0 + timedelta(minutes=index),
            )
        if sku not in state.thumbnail_sha:
            image = base._synthetic_png_bytes(f"distribution-long-table:{sku}")
            digest = hashlib.sha256(image).hexdigest()
            state.thumbnail_bytes[sku] = image
            state.thumbnail_sha[sku] = digest
        if sku == PACKAGING_DEMO_SKU:
            state.rows[sku] = [base.ChannelAllocation(
                internal_sku=sku, channel_account_key=accounts[0],
                confirmed_quantity=sum(row["confirmed_base_units"] for row in PACKAGING_DEMO_LINKS),
                unknown_exposure_quantity=0,
            )]
            continue
        if sku in state.rows:
            continue
        confirmed = index % 4 + 1
        rows = [base.ChannelAllocation(
            internal_sku=sku, channel_account_key=accounts[0],
            confirmed_quantity=confirmed, unknown_exposure_quantity=1 if index % 11 == 0 else 0,
        )]
        if index % 3 == 0:
            rows.append(base.ChannelAllocation(
                internal_sku=sku, channel_account_key=accounts[1],
                confirmed_quantity=2, unknown_exposure_quantity=0,
            ))
        if index % 5 == 0:
            rows.append(base.ChannelAllocation(
                internal_sku=sku, channel_account_key=accounts[2],
                confirmed_quantity=1, unknown_exposure_quantity=0,
            ))
        state.rows[sku] = rows


def _channel_status(sku: str, account: str) -> tuple[str, int | None, bool, str]:
    index = SYNTHETIC_SKUS.index(sku) + 1
    if account == "paris-account-01" and index % 5 == 0:
        return "unsupported", None, False, "unsupported"
    if account == "ml-account-02" and index % 7 == 0:
        return "error", None, False, "account_unavailable"
    return "ok", None, True, ""


def _channel_snapshot(composition: Any, plans: dict[str, dict[str, Any]] | None = None,
                     ctx: ExecutionContext | None = None) -> dict[str, Any]:
    skus = []
    for index, sku in enumerate(SYNTHETIC_SKUS, start=1):
        channels = []
        if sku == PACKAGING_DEMO_SKU:
            channels.extend({
                **link,
                "status": "ok",
                "queried_at": base._T0.isoformat(),
                # Legacy account aggregate is repeated on both link rows; the
                # per-link attribution remains in confirmed_base_units.
                "confirmed_quantity": sum(row["confirmed_base_units"] for row in PACKAGING_DEMO_LINKS),
                "unknown_exposure_quantity": link["unknown_base_units"],
                "can_sync": True,
                "reason": "",
                "external_member_id": f"synthetic-{link['member_key']}",
            } for link in PACKAGING_DEMO_LINKS)
            skus.append({"internal_sku": sku, "channels": channels})
            continue
        allocations = {row.channel_account_key: row for row in composition.state.allocation_rows(sku)}
        for account in ACCOUNT_ROWS:
            key = account["channel_account_key"]
            row = allocations.get(key)
            if row is None:
                continue  # 仅返回已有链接/占用；缺失链接由页面显示为“未上架”
            status, quantity, can_sync, reason = _channel_status(sku, key)
            if status != "error":
                quantity = row.confirmed_quantity
            channels.append({
                "channel_account_key": key, "quantity": quantity, "status": status,
                "queried_at": base._T0.isoformat(),
                "confirmed_quantity": row.confirmed_quantity,
                "unknown_exposure_quantity": row.unknown_exposure_quantity,
                "can_sync": can_sync, "reason": reason, "listing_key": f"listing-{index:02d}-{key}",
            })
        entry: dict[str, Any] = {"internal_sku": sku, "channels": channels}
        if index in (7, 19):
            entry["pending_distribution"] = True
            entry["pending_distribution_id"] = f"synthetic-pending-{index:02d}"
        skus.append(entry)
    recent = list((plans or {}).values())[-20:]
    recent.reverse()
    return {"product_key": composition.state.product_key, "accounts": list(ACCOUNT_ROWS),
            "skus": skus,
            "capabilities": {
                "preview": bool(ctx and ctx.has_capability(Capability.PRODUCT_WRITE)),
                "confirm": bool(ctx and ctx.has_capability(Capability.CHANNEL_PUBLISH)),
            },
            "distributions": recent}


class DemoDistribution:
    """正式库存分配 router 的本地假服务；不调用渠道 API 或 Worker。"""

    def __init__(self, composition: Any) -> None:
        self._composition = composition
        self.plans: dict[str, dict[str, Any]] = {}
        self.next_plan = 0

    def channels(self, ctx: ExecutionContext, product_key: str) -> dict[str, Any]:
        self._require(ctx, Capability.READ)
        self._require_product(product_key)
        return _channel_snapshot(self._composition, self.plans, ctx)

    def preview(self, ctx: ExecutionContext, product_key: str,
                body: dict[str, Any]) -> dict[str, Any]:
        self._require(ctx, Capability.PRODUCT_WRITE)
        self._require_product(product_key)
        reason = body.get("reason") if isinstance(body, dict) else None
        source_rows = body.get("rows") if isinstance(body, dict) else None
        if not isinstance(reason, str) or not reason.strip() or not isinstance(source_rows, list) or not source_rows:
            raise InvalidArgumentError("synthetic preview requires reason and rows")
        self.next_plan += 1
        plan_id = f"synthetic-distribution-{self.next_plan:04d}"
        items = []
        composition = self._composition
        for source in source_rows:
            sku = source.get("internal_sku") if isinstance(source, dict) else None
            targets = source.get("targets") if isinstance(source, dict) else None
            if sku not in SYNTHETIC_SKUS or not isinstance(targets, list) or not targets:
                raise InvalidArgumentError("synthetic SKU targets are invalid")
            links = []
            steps = []
            for target in targets:
                key = target.get("channel_account_key") if isinstance(target, dict) else None
                quantity = target.get("quantity") if isinstance(target, dict) else None
                if key not in {row["channel_account_key"] for row in ACCOUNT_ROWS} \
                        or not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
                    raise InvalidArgumentError("synthetic account target is invalid")
                current = next((row.confirmed_quantity for row in composition.state.allocation_rows(sku)
                                if row.channel_account_key == key), 0)
                listing_key = f"listing-{sku}-{key}"
                delta = quantity - current
                links.append({"channel_account_key": key, "listing_key": listing_key,
                              "external_listing_id": f"synthetic-{sku}-{key}",
                              "member_id": None, "observed_quantity": current,
                              "target_quantity": quantity, "delta": delta,
                              "observed_at": base._T0.isoformat()})
                steps.append({"index": len(steps), "channel_account_key": key,
                              "listing_key": listing_key, "member_id": None,
                              "observed_quantity": current, "target_quantity": quantity,
                              "delta": delta, "status": "PREVIEW",
                              "observed_before": current, "observed_after": None})
            items.append({"internal_sku": sku, "status": "PREVIEW", "links": links, "steps": steps})
        plan = {"distribution_id": plan_id, "product_key": product_key, "status": "PREVIEW",
                "reason": reason.strip(), "created_at": base._T0.isoformat(), "items": items}
        self.plans[plan_id] = plan
        return plan

    def confirm(self, ctx: ExecutionContext, product_key: str,
                distribution_id: str) -> dict[str, Any]:
        # 与正式 Application 一致：Editor 可预览，只有 Publisher/Admin 可确认。
        self._require(ctx, Capability.CHANNEL_PUBLISH)
        plan = self._get_plan(product_key, distribution_id)
        plan["status"] = "SUCCEEDED"
        for item in plan["items"]:
            item["status"] = "SUCCEEDED"
            for step in item["steps"]:
                step["status"] = "SUCCEEDED"
                step["observed_after"] = step["target_quantity"]
        return plan

    def get(self, ctx: ExecutionContext, product_key: str,
            distribution_id: str) -> dict[str, Any]:
        self._require(ctx, Capability.READ)
        return self._get_plan(product_key, distribution_id)

    def reconcile(self, ctx: ExecutionContext, product_key: str,
                  distribution_id: str) -> dict[str, Any]:
        self._require(ctx, Capability.CHANNEL_PUBLISH)
        return self._get_plan(product_key, distribution_id)

    def _get_plan(self, product_key: str, distribution_id: str) -> dict[str, Any]:
        self._require_product(product_key)
        try:
            return self.plans[distribution_id]
        except KeyError as exc:
            raise NotFoundError("synthetic distribution was not found") from exc

    def _require_product(self, product_key: str) -> None:
        if product_key != self._composition.state.product_key:
            raise NotFoundError("synthetic product was not found")

    @staticmethod
    def _require(ctx: ExecutionContext, capability: Capability) -> None:
        if not isinstance(ctx, ExecutionContext):
            raise InvalidArgumentError("context must be an ExecutionContext")
        if not ctx.has_capability(capability):
            raise PermissionDeniedError(
                f"actor lacks the {capability.value} capability",
                details={"capability": capability.value},
            )


def build_distribution_fixture(*, actor: str = "bob", port: int = 8879):
    if actor not in base.DEMO_USERS:
        raise ValueError("actor must be one of the synthetic inventory fixture users")
    composition = base.build_fixture_composition(use_sqlite=False)
    _synthetic_state(composition)
    composition.inventory_query = LongInventoryQuery(composition.state)
    composition.allocation_query = LongAllocationQuery(composition.state)
    composition.workspace_query = LongWorkspaceQuery(composition.state)
    distributions = DemoDistribution(composition)
    inventory_services = replace(composition.inventory_bundle(), distributions=distributions)
    app = base.create_app(
        resolve_user_role=base.FixedUserAccessResolver(dict(base.DEMO_USERS)),
        csrf_secret=base.FIXTURE_CSRF_SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1", "::1"},
        allowed_hosts={
            "127.0.0.1", "::1", "localhost", f"127.0.0.1:{port}",
            f"[::1]:{port}", f"localhost:{port}", "testserver",
        },
        inventory_services=inventory_services,
        media_services=composition.media_bundle(),
    )
    app.add_middleware(_FixtureNoticeMiddleware)
    return base.demo_identity_app(app, actor=actor), composition


class _FixtureNoticeMiddleware:
    """在真实服务端页面模板中标注合成范围；不运行/修改页面 JS。"""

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
        headers = [(key, value) for key, value in start.get("headers", [])
                   if key.lower() != b"content-length"]
        start = {**start, "headers": headers}
        await send(start)
        await send({"type": "http.response.body", "body": body})


def validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    return port


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="30 SKU 合成库存/渠道分配长表夹具（仅回环；不用于 Worker 验收）"
    )
    parser.add_argument("--port", type=int, default=8879)
    parser.add_argument("--actor", choices=sorted(base.DEMO_USERS), default="bob")
    args = parser.parse_args(argv)
    port = validate_port(args.port)
    base.validate_fixture_environment()
    app, composition = build_distribution_fixture(actor=args.actor, port=port)
    import uvicorn

    print(f"30 SKU 合成长表运行在 http://127.0.0.1:{port}/products/{base.FIXTURE_PRODUCT_KEY}/inventory")
    print("渠道预览与确认均为合成结果，不调用渠道 Worker，不用于 Worker 验收。")
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
    finally:
        composition.close()


if __name__ == "__main__":
    main()
