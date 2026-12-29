"""已授权运营动作。每个工具固定业务入口、账号、执行能力与确认范围。"""

from dataclasses import replace
from hashlib import sha256
import json
import secrets
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import Field

from ..application.contracts import Capability as Cap, Role
from ..application.product.edit import PreviewCache
from ..application.system.product_access import COST_WRITE, MOVEMENTS, OPS_LEVELS
from ..web.api import channel as api, inventory as inv
from .edit import Key
from .listing import accounts, data, public_plan
from .operations import Code, READ, WRITE


def scopes(state):
    if (
        state.role is not Role.ADMIN
        or not state.grant_owner_admin
        or not state.grant_owner
        or not state.actor.startswith("machine:grant:")
    ):
        return set()
    allowed = {prefix + shop for shop in accounts(state) for prefix in OPS_LEVELS}
    return state.machine_scopes & (allowed | {COST_WRITE, MOVEMENTS})


def permit(level):
    def authorized(_):
        granted = scopes(get_http_request().state)
        if isinstance(level, str):
            return level in granted
        return any(key.startswith(OPS_LEVELS[level]) for key in granted)

    return authorized


def tool(level, write=False, remote=True):
    return dict(auth=permit(level), annotations={**(WRITE if write else READ), "openWorldHint": remote})


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


class Actions:
    def __init__(self, services, call):
        self.services = services
        self.call = call
        self.cache = PreviewCache()

    def run(self, name, level, shop, fn, *capabilities):
        def execute(ctx, state):
            required = level if isinstance(level, str) else OPS_LEVELS[level] + shop
            if required not in scopes(state):
                raise ToolError("操作或店铺未获授权")
            if shop is not None:
                account = self.services.query.get_account(ctx, shop)
                if (
                    account.channel_account_key != shop
                    or not account.enabled
                    or account.channel.value != "mercado_libre"
                    or (account.config_profile or {}).get("site_id", "MLC") != "MLC"
                ):
                    raise ToolError("仅支持已启用的 MLC 店铺")
            return fn(replace(ctx, capabilities=frozenset({Cap.READ, *capabilities})))

        return self.call(name, execute)

    def confirm(self, ctx, action, shop, payload, code, execute):
        stamp = digest([ctx.actor, action, shop, payload])
        key = code or secrets.token_hex(24)
        self.cache.bind(key, stamp, preview=code is None)
        if code is None:
            return dict(
                operation=action, shop=shop, proposal=payload, confirmation_id=key, expires_in_seconds=300
            )
        return execute(replace(ctx, idempotency_key=digest([ctx.actor, action, key])))

    def own(self, ctx, shop, plan_id):
        p = self.services.query.get_plan(ctx, plan_id)
        if (
            p.channel_account_key != shop
            or p.plan_id != plan_id
            or p.created_by != ctx.actor
            or p.channel.value != "mercado_libre"
        ):
            raise ToolError("仅支持本店当前授权创建的计划")
        return p

    def submission(self, ctx, shop, submission_id):
        sub = self.services.query.get_submission(ctx, submission_id)
        if (
            sub.channel_account_key != shop
            or sub.submission_id != submission_id
            or sub.operation.value != "publish"
        ):
            raise ToolError("提交不属于本店刊登")
        self.own(ctx, shop, sub.plan_id)
        return sub


def register(
    server,
    services,
    call,
    *,
    inventory=None,
    hero=None,
    content=None,
    family=None,
    release=None,
    costing=None,
):
    ops = Actions(services, call)
    q, cmd = services.query, services.commands
    if inventory:

        @server.tool(**tool(COST_WRITE, True, False))
        def sku_cost_record(
            product_key: Key, change: inv._RecordCostBody, confirmation_id: Code | None = None
        ) -> dict:
            """按实物 SKU 追加采购成本。action=record_cost，CLP 正整数，set_as_current 决定是否设为当前成本。省略编号预览，确认后原样重传。不改历史订单。"""

            def run(ctx):
                payload = change.model_dump()
                rows = inventory.inventory_query.get_product_inventory(product_key, ctx)
                row = next((r for r in rows if r.internal_sku == change.internal_sku), None)
                if row is None:
                    raise ToolError("SKU 不属于该商品")
                old = row.cost_current
                return ops.confirm(
                    ctx,
                    "sku_cost_record",
                    None,
                    dict(product_key=product_key, change=payload, previous=inv._project_cost_current(old)),
                    confirmation_id,
                    lambda c: data(
                        inv._execute_action(
                            inventory.inventory_commands,
                            product_key=product_key,
                            payload=payload,
                            ctx=c,
                            clock=inventory.clock or inv._SystemClock(),
                        )
                    ),
                )

            return ops.run("sku_cost_record", COST_WRITE, None, run, Cap.PRICING_WRITE)

        @server.tool(**tool(MOVEMENTS, False, False))
        def sku_movements(
            product_key: Key, internal_sku: Key, limit: Annotated[int, Field(ge=1, le=500)] = 100
        ) -> dict:
            """查本地 SKU 库存流水，最多 500 行。历史流水不能作为实时可售库存。"""
            return ops.run(
                "sku_movements",
                MOVEMENTS,
                None,
                lambda c: {
                    "items": data(
                        inv._execute_sku_movements(
                            inventory.inventory_query,
                            product_key=product_key,
                            internal_sku=internal_sku,
                            limit=limit,
                            ctx=c,
                        )
                    )
                },
            )

    @server.tool(**tool(0, True))
    def listing_media_retry(shop: Key, plan_id: Key, confirmation_id: Code | None = None) -> dict:
        """仅重传本授权有效草稿明确 FAILED 的图片。先 listing_status，省略编号预览，运营确认后原样重传。UNKNOWN 和 PENDING 不重发。"""

        def run(c):
            p = ops.own(c, shop, plan_id)
            status = api._media_status_or_none(services.media_preparation, p)
            if (
                p.stale
                or p.status.value != "draft"
                or not status
                or not status["retryable_failed"]
                or status["unknown"]
                or status["pending"]
                or not status["retry_token"]
            ):
                raise ToolError("当前计划没有可安全重试的失败图片，请核实 listing_status")
            return ops.confirm(
                c,
                "listing_media_retry",
                shop,
                status,
                confirmation_id,
                lambda checked: dict(
                    media=api._media_public(
                        services.media_preparation.retry_failed(
                            checked, p, expected_retry_token=status["retry_token"]
                        ),
                        plan=p,
                    )
                ),
            )

        return ops.run("listing_media_retry", 0, shop, run, Cap.CHANNEL_PUBLISH)

    @server.tool(**tool(0))
    def listing_live(shop: Key, listing_key: Key) -> dict:
        """查询本店已有刊登的渠道状态与审核证据。listing_key 从 listing_context 或 listing_search 取得。未知不推断为可售。"""
        return ops.run(
            "listing_live",
            0,
            shop,
            lambda c: data(
                api._execute_listing_detail(
                    q,
                    services.live_queries,
                    channel_account_key=shop,
                    listing_key=listing_key,
                    ctx=c,
                    clock=services.clock or api._SystemClock(),
                    association_service=services.external_listing_associations,
                )
            ),
            Cap.CHANNEL_SYNC,
        )

    @server.tool(**tool(0, False, False))
    def listing_job(shop: Key, job_id: Key) -> dict:
        """查本店刊登队列任务和对应提交。任务完成不表示在售。"""

        def run(c):
            job = q.get_job(c, job_id)
            sub = q.get_submission(c, job.submission_id)
            if sub.channel_account_key != shop or sub.operation.value != "publish":
                raise ToolError("非本店刊登任务")
            return dict(job=api._project_job(job), submission=api._project_submission(sub))

        return ops.run("listing_job", 0, shop, run)

    @server.tool(**tool(0, True, False))
    def listing_plan_cancel(
        shop: Key, plan_id: Key, reason: Key, confirmation_id: Code | None = None
    ) -> dict:
        """取消本授权的计划，先预览再确认。不会下架已发布链接。"""

        def run(c):
            plan = ops.own(c, shop, plan_id)
            return ops.confirm(
                c,
                "listing_plan_cancel",
                shop,
                [public_plan(plan), reason],
                confirmation_id,
                lambda checked: data(
                    api._execute_plan_action(
                        q,
                        cmd,
                        services.plan_checks,
                        services.payload_composer,
                        services.media_preparation,
                        services.publish_recovery,
                        plan_id=plan_id,
                        ctx=checked,
                        payload={"action": "cancel", "reason": reason},
                        expected_plan=plan,
                    )
                ),
            )

        return ops.run("listing_plan_cancel", 0, shop, run, Cap.CHANNEL_PUBLISH)

    @server.tool(**tool(0, True))
    def listing_submission_action(
        shop: Key,
        submission_id: Key,
        action: Literal["cancel", "requeue", "resubmit"],
        reason: Key | None = None,
        confirmation_id: Code | None = None,
    ) -> dict:
        """本授权刊登提交。取消须原因，阻塞任务重排队，明确失败修复后重提。先预览再确认，UNKNOWN 只用 listing_reconcile。"""

        def run(c):
            sub = ops.submission(c, shop, submission_id)
            if sub.status.value not in {
                "cancel": ("blocked", "queued", "confirmed"),
                "requeue": ("blocked", "queued"),
                "resubmit": ("failed",),
            }[action] or (action == "cancel") != bool(reason):
                raise ToolError("提交状态或原因与动作不匹配，禁止重发不确定的提交")
            body = dict(action=action, reason=reason)
            return ops.confirm(
                c,
                "listing_submission_action",
                shop,
                [api._project_submission(sub), body],
                confirmation_id,
                lambda checked: data(
                    api._execute_submission_action(
                        q, cmd, submission_id=submission_id, payload=body, ctx=checked
                    )
                ),
            )

        return ops.run("listing_submission_action", 0, shop, run, Cap.CHANNEL_SYNC, Cap.CHANNEL_PUBLISH)

    from .shop_updates import register_updates
    from .shop_services import register_services

    register_updates(server, ops, getattr(inventory, "channel_stock", None), content, hero, family)
    register_services(
        server, ops, release, costing, content, getattr(inventory, "channel_stock_catalog", None)
    )
