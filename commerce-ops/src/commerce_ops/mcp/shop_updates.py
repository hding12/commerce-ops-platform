"""渠道更新使用原业务预览计划，确认绑定预览返回的版本和调用身份。"""

from dataclasses import replace
from typing import Literal
from fastmcp.exceptions import ToolError
from ..application.contracts import Capability as Cap
from ..web.api import channel_inventory as stock_api, channel_content as content_api, family_append as fam
from .maintenance import digest, tool
from .edit import Key
from .operations import Code


def register_updates(server, ops, stock, content, hero, family):
    services = {"stock": stock, "content": content, "hero": hero, "family": family}

    def preview(shop, kind, request_id, action, product_key=None, paused=None):
        def run(c):
            key = digest([c.actor, shop, kind, "preview", request_id])
            plan = action(replace(c, idempotency_key=key))
            if plan.get("account_key") != shop:
                raise ToolError("请核实计划所属店铺")
            if plan.get("status") != "PREVIEW":
                return {"plan": plan}
            proposal = dict(
                kind=kind,
                plan_id=plan["plan_id"],
                expected_version=plan["version"],
                product_key=product_key,
                paused_action=paused,
            )
            result = ops.confirm(c, "shop_update_confirm", shop, proposal, None, None)
            return {**result, "plan": plan}

        return ops.run(
            "shop_" + kind + "_preview",
            int(kind == "family"),
            shop,
            run,
            Cap.PRODUCT_WRITE,
            Cap.CHANNEL_PUBLISH,
            *([Cap.ADMIN] if kind == "family" else []),
        )

    if stock:

        @server.tool(**tool(0))
        def shop_stock_read(shop: Key, request: stock_api._Read) -> dict:
            """实时查 MLC 可售数量与暂停状态。targets 逐项传 item_id，变体传 variation_id。未知不能按零件处理。"""
            return ops.run(
                "shop_stock_read",
                0,
                shop,
                lambda c: stock.read(c, shop, [t.model_dump() for t in request.targets]),
            )

        @server.tool(**tool(0, True))
        def shop_stock_preview(shop: Key, request_id: Key, request: stock_api._Preview) -> dict:
            """先查实时库存，expected_quantity 为现值，quantity 为目标绝对数量。手动暂停是否恢复要单独明确。预览后用 shop_update_confirm。"""
            return preview(
                shop,
                "stock",
                request_id,
                lambda c: stock.preview(
                    c,
                    shop,
                    [t.model_dump() for t in request.targets],
                    request.reason,
                    paused_action=request.paused_action,
                ),
                paused=request.paused_action,
            )

    if content:

        @server.tool(**tool(0))
        def shop_content_read(shop: Key, request: content_api._Read) -> dict:
            """读取已刊登标题、描述及指纹。item_ids 传 1–50 个 MLC 编号。"""
            return ops.run("shop_content_read", 0, shop, lambda c: content.read(c, shop, request.item_ids))

        @server.tool(**tool(0, True))
        def shop_content_preview(shop: Key, request_id: Key, request: content_api._Preview) -> dict:
            """按 shop_content_read 指纹预览标题或描述。标题可能影响整个 Family。核对影响范围后用 shop_update_confirm。"""
            return preview(
                shop,
                "content",
                request_id,
                lambda c: content.preview(
                    c, shop, [t.model_dump(exclude_none=True) for t in request.targets], request.reason
                ),
            )

    if hero:

        @server.tool(**tool(0, True))
        def shop_hero_preview(
            shop: Key,
            request_id: Key,
            product_key: Key,
            hero_version_id: Key,
            listing_keys: list[Key] | None = None,
        ) -> dict:
            """预览将已定稿主图更新至本店刊登。省略 listing_keys 覆盖该商品本店全部适用链接，核实影响后 shop_update_confirm。"""
            return preview(
                shop,
                "hero",
                request_id,
                lambda c: hero.preview(c, product_key, hero_version_id, shop, listing_keys=listing_keys),
                product_key=product_key,
            )

    if family:

        @server.tool(**tool(1, True))
        def shop_family_preview(shop: Key, request_id: Key, request: fam.Preview) -> dict:
            """预览把已刊登新款加入同商品指定 Family，仅满足条件的零销量单件 UP。已同族不写，核对后 shop_update_confirm。"""
            return preview(
                shop, "family", request_id, lambda c: family.preview(c, shop, request.model_dump())
            )

    if not any(services.values()):
        return

    def access(c, shop, kind, plan_id, product_key):
        service = services[kind]
        if not service or (kind == "hero") != bool(product_key):
            raise ToolError("检查工具和 product_key，仅 hero 需要商品键")
        target = product_key if kind == "hero" else shop
        plan = service.get(c, target, plan_id)
        if plan.get("account_key") != shop or plan.get("plan_id") != plan_id:
            raise ToolError("非本店计划")
        return service, target, plan

    def authorized(obj):
        return permit(0)(obj) or permit(1)(obj)

    from .maintenance import permit
    from .operations import WRITE

    @server.tool(auth=authorized, annotations={**WRITE, "openWorldHint": True})
    def shop_update_confirm(
        shop: Key,
        kind: Literal["stock", "content", "hero", "family"],
        plan_id: Key,
        expected_version: int,
        confirmation_id: Code,
        confirm: Literal[True],
        product_key: Key | None = None,
        paused_action: Literal["resume", "keep_paused"] | None = None,
    ) -> dict:
        """真实执行对应预览。运营确认后原样传 proposal 各字段、shop、confirmation_id 和 confirm=true。断线查 shop_update_status，禁止重发。"""

        def run(c):
            service, target, plan = access(c, shop, kind, plan_id, product_key)
            proposal = dict(
                kind=kind,
                plan_id=plan_id,
                expected_version=expected_version,
                product_key=product_key,
                paused_action=paused_action,
            )
            if plan.get("version") != expected_version or plan.get("status") != "PREVIEW":
                raise ToolError("计划已变更，请先用 shop_update_status 核对")
            return ops.confirm(
                c,
                "shop_update_confirm",
                shop,
                proposal,
                confirmation_id,
                lambda checked: service.confirm(
                    checked,
                    target,
                    plan_id,
                    expected_version,
                    **({"paused_action": paused_action} if kind == "stock" else {}),
                ),
            )

        return ops.run(
            "shop_update_confirm",
            int(kind == "family"),
            shop,
            run,
            Cap.CHANNEL_PUBLISH,
            *([Cap.ADMIN] if kind == "family" else []),
        )

    @server.tool(auth=authorized, annotations={**WRITE, "openWorldHint": True})
    def shop_update_status(
        shop: Key,
        kind: Literal["stock", "content", "hero", "family"],
        plan_id: Key,
        product_key: Key | None = None,
        reconcile: bool = False,
    ) -> dict:
        """读取已预览计划。hero 需商品键。仅结果不明时设 reconcile=true 核对并记录结果，不重复发起原写入。"""

        def run(c):
            service, target, plan = access(c, shop, kind, plan_id, product_key)
            if not reconcile:
                return plan
            checked = replace(
                c, idempotency_key=digest([c.actor, shop, kind, plan_id, "reconcile", plan.get("version")])
            )
            return service.reconcile(checked, target, plan_id)

        return ops.run(
            "shop_update_status",
            int(kind == "family"),
            shop,
            run,
            Cap.CHANNEL_PUBLISH,
            Cap.CHANNEL_SYNC,
            *([Cap.ADMIN] if kind == "family" else []),
        )
