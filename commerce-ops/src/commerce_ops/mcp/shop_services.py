"""店铺查询、关联、恢复、核销和费用核算。"""

from dataclasses import replace
from typing import Annotated, Literal
from fastmcp.exceptions import ToolError
from pydantic import Field

from ..application.contracts import Capability as Cap
from ..application.system.product_access import CostingGrantContext
from ..web.api import (
    size_grids as grids,
    channel as api,
    costing as costs,
    external_listing_association as links,
)
from .edit import Key
from .listing import data, public_plan
from .maintenance import digest, tool
from .operations import Code


def register_services(server, ops, release, costing, content, catalog):
    services = ops.services
    q = services.query

    @server.tool(**tool(1, False, False))
    def listing_search(
        shop: Key,
        kind: Literal["listings", "plans", "submissions", "jobs"] = "listings",
        item_id: Key | None = None,
        product_key: Key | None = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
    ) -> dict:
        """按店铺分页查本地刊登、计划、提交和任务。item_id 反查 MLC 编号仅用于 listings，未命中不证明远端不存在。"""

        def run(c):
            if kind != "listings" and item_id or kind in ("jobs", "submissions") and product_key:
                raise ToolError("item_id 仅筛选刊登，product_key 仅筛选刊登和计划")
            if kind == "listings":
                rows = [
                    api._project_listing(r)
                    for r in q.list_listings_for_account(c, shop)
                    if r.channel_account_key == shop
                    and (not item_id or r.external_listing_id == item_id)
                    and (not product_key or r.product_key == product_key)
                ]
                if catalog:
                    known = {r["listing_key"] for r in rows}
                    for r in catalog.catalog(c, shop)["rows"]:
                        if (
                            r["listing_key"] not in known
                            and (not item_id or r["external_listing_id"] == item_id)
                            and (not product_key or r["product_key"] == product_key)
                        ):
                            rows.append(
                                {
                                    k: r.get(k)
                                    for k in (
                                        "listing_key",
                                        "product_key",
                                        "external_listing_id",
                                        "internal_sku",
                                        "origin",
                                        "external_member_id",
                                        "listing_status",
                                        "lifecycle_status",
                                    )
                                }
                            )
            elif kind == "plans":
                rows = [
                    public_plan(p)
                    for p in q.list_plans_for_account(c, shop)
                    if p.channel_account_key == shop and (not product_key or p.product_key == product_key)
                ]
            elif kind == "submissions":
                rows = [
                    api._project_submission(s)
                    for s in q.list_submissions_for_account(c, shop)
                    if s.channel_account_key == shop and s.operation.value == "publish"
                ]
            else:
                ids = {
                    s.submission_id
                    for s in q.list_submissions_for_account(c, shop)
                    if s.channel_account_key == shop and s.operation.value == "publish"
                }
                rows = [
                    api._project_job(j) for j in q.list_jobs_for_account(c, shop) if j.submission_id in ids
                ]
            end = offset + limit
            return dict(items=rows[offset:end], total=len(rows), next_offset=end if end < len(rows) else None)

        return ops.run("listing_search", 1, shop, run)

    @server.tool(**tool(1, True))
    def listing_associate(
        shop: Key,
        product_key: Key,
        item_id: Key,
        mappings: list[links._Mapping],
        confirmation_id: Code | None = None,
    ) -> dict:
        """关联已有 MLC 链接到 SKU。先传映射预览，完整后经确认原样重传。不会修改远端或补扣库存。"""

        def run(c):
            svc = services.external_listing_associations
            args = dict(
                product_key=product_key,
                channel_account_key=shop,
                external_listing_id=item_id,
                mappings=[m.model_dump() for m in mappings],
            )
            preview = svc.preview(c, **args)
            if not preview["mapping_complete"]:
                return {"preview": preview, "blocked": True}
            args.update(
                expected_revision_id=preview["product_revision_id"],
                remote_fingerprint=preview["remote_fingerprint"],
            )
            result = ops.confirm(
                c,
                "listing_associate",
                shop,
                args,
                confirmation_id,
                lambda checked: svc.confirm(checked, **args),
            )
            return result if confirmation_id else {**result, "preview": preview}

        return ops.run("listing_associate", 1, shop, run, Cap.ADMIN, Cap.CHANNEL_SYNC)

    @server.tool(**tool(1, True))
    def listing_description_backfill(
        shop: Key, submission_id: Key, confirmation_id: Code | None = None
    ) -> dict:
        """预览本授权成功刊登的原描述，确认缺失后原样重传编号补写。编辑新文案用 shop_content_preview。"""

        def run(c):
            ops.submission(c, shop, submission_id)
            body = data(
                api._execute_description_preview(services.commands, submission_id=submission_id, ctx=c)
            )
            item = body["external_listing_id"]
            observed = content.read(c, shop, [item])["rows"] if content else []
            if (
                len(observed) != 1
                or observed[0].get("item_id") != item
                or observed[0].get("read_state") != "READY"
                or observed[0].get("description_exists") is not False
                or observed[0].get("description") != ""
                or not observed[0].get("description_fingerprint")
            ):
                raise ToolError("描述已存在或无法核实缺失，请先查看刊登文案")
            return ops.confirm(
                c,
                "listing_description_backfill",
                shop,
                [submission_id, body, observed[0]["description_fingerprint"]],
                confirmation_id,
                lambda checked: data(
                    api._execute_description_backfill(
                        services.commands,
                        submission_id=submission_id,
                        payload={"expected_description_sha256": body["description_sha256"]},
                        ctx=checked,
                    )
                ),
            )

        return ops.run("listing_description_backfill", 1, shop, run, Cap.CHANNEL_PUBLISH, Cap.CHANNEL_SYNC)

    @server.tool(**tool(1, True))
    def listing_recovery_draft(shop: Key, plan_id: Key, confirmation_id: Code | None = None) -> dict:
        """克隆本授权已确认或价格阻断的 MLC 计划到新草稿。先预览再确认。保留原计划，不发布。结果未知须先对账。"""

        def run(c):
            plan = ops.own(c, shop, plan_id)
            subs = [
                s
                for s in q.list_submissions_for_account(c, shop)
                if s.plan_id == plan_id and s.channel_account_key == shop
            ]
            if plan.status.value not in ("confirmed", "blocked_price_changed") or any(
                s.status.value not in ("failed", "canceled") for s in subs
            ):
                raise ToolError("请先核对原提交状态")
            return ops.confirm(
                c,
                "listing_recovery_draft",
                shop,
                public_plan(plan),
                confirmation_id,
                lambda checked: data(
                    api._execute_clone_plan(
                        q, services.commands, payload={"clone_of_plan_id": plan_id}, ctx=checked
                    )
                ),
            )

        return ops.run(
            "listing_recovery_draft", 1, shop, run, Cap.CHANNEL_PUBLISH, Cap.PRODUCT_WRITE, Cap.CHANNEL_SYNC
        )

    if release:

        @server.tool(**tool(1, True))
        def listing_release_closed(
            shop: Key, listing_key: Key, reason: Key, confirmation_id: Code | None = None
        ) -> dict:
            """核销已关闭且零销量链接的确认占用。预览后确认，不释放 UNKNOWN，不改实物或渠道数量。"""

            def run(c):
                proposal = release.preview(c, shop, listing_key)
                return ops.confirm(
                    c,
                    "listing_release_closed",
                    shop,
                    [reason, proposal],
                    confirmation_id,
                    lambda checked: release.confirm(
                        checked, shop, listing_key, proposal["expected_fingerprint"], reason
                    ),
                )

            return ops.run("listing_release_closed", 1, shop, run, Cap.ADMIN)

    if costing:

        def scoped(c, shop):
            return CostingGrantContext(
                actor=c.actor,
                source=c.source,
                request_id=c.request_id,
                capabilities=c.capabilities,
                idempotency_key=c.idempotency_key,
                account_key=shop,
            )

        @server.tool(**tool(1, True))
        def costing_calculate(
            shop: Key, subject: costs._Subject, inputs: costs._Inputs, confirmation_id: Code | None = None
        ) -> dict:
            """计划或已有刊登试算，预览后原样附编号确认请求官方报价并保存结果。inputs 可传空对象。估算不等于实际结算。"""

            def run(c):
                args = [subject.model_dump(exclude_none=True), inputs.model_dump(exclude_none=True)]
                return ops.confirm(
                    c,
                    "costing_calculate",
                    shop,
                    args,
                    confirmation_id,
                    lambda checked: costing.calculate(
                        scoped(checked, shop), shop, *args, checked.idempotency_key
                    ),
                )

            return ops.run("costing_calculate", 1, shop, run, Cap.ADMIN)

        @server.tool(**tool(1, False, False))
        def costing_history(shop: Key, subject: costs._Subject) -> dict:
            """按计划或刊登查费用核算历史。"""
            return ops.run(
                "costing_history",
                1,
                shop,
                lambda c: {
                    "history": costing.history(scoped(c, shop), shop, subject.model_dump(exclude_none=True))
                },
                Cap.ADMIN,
            )

        @server.tool(**tool(1, True, False))
        def costing_rules(
            shop: Key,
            rules: list[costs._Rule] | None = None,
            expected_revision: int | None = None,
            confirmation_id: Code | None = None,
        ) -> dict:
            """不传 rules 查询扣款规则。修改需完整规则和当前版本，空列表会清空。先预览再确认。"""

            def run(c):
                before = costing.rules(scoped(c, shop), shop)
                if rules is None:
                    return before
                if expected_revision != before["revision"] or len(rules) > 50:
                    raise ToolError("核对最新 revision，最多 50 条规则")
                items = [r.model_dump() for r in rules]
                return ops.confirm(
                    c,
                    "costing_rules",
                    shop,
                    [before, items],
                    confirmation_id,
                    lambda checked: costing.save_rules(
                        scoped(checked, shop), shop, items, expected_revision, checked.idempotency_key
                    ),
                )

            return ops.run("costing_rules", 1, shop, run, Cap.ADMIN)

    if getattr(services, "size_grid_management", None):
        register_grids(server, ops, services.size_grid_management)


def register_grids(server, ops, svc):
    def checked(row, shop):
        if row.get("channel_account_key") != shop:
            raise ToolError("尺码表不属于授权店铺")
        return row

    @server.tool(**tool(1))
    def size_grid_query(
        shop: Key,
        category_id: Key,
        template_attributes: dict,
        mode: Literal["schema", "search", "managed", "get"] = "schema",
        grid_id: Key | None = None,
    ) -> dict:
        """查类目尺码模板、搜索尺码表、查已管理列表或用 get 查看单表。"""

        def run(c):
            grids._validate_draft_json(template_attributes, [])
            if mode == "schema":
                return svc.schema(c, shop, category_id, template_attributes)
            if mode == "managed":
                return {"items": svc.managed(c, shop, category_id)}
            if mode == "get":
                if not grid_id:
                    raise ToolError("缺少 grid_id")
                return svc.get_grid(c, shop, category_id, grid_id, template_attributes)
            return svc.discover(
                c, shop, category_id, grid_id=grid_id, template_attributes=template_attributes
            )

        return ops.run("size_grid_query", 1, shop, run, Cap.CHANNEL_SYNC)

    @server.tool(**tool(1, True))
    def size_grid_draft(
        shop: Key, draft: grids._SizeGridDraftBody, confirmation_id: Code | None = None
    ) -> dict:
        """按模板创建本地尺码草稿，channel_account_key 与 shop 必须相同。省略编号预览，确认后重传。"""

        def run(c):
            if draft.channel_account_key != shop:
                raise ToolError("草稿店铺不符")
            return ops.confirm(
                c,
                "size_grid_draft",
                shop,
                draft.model_dump(),
                confirmation_id,
                lambda checked: svc.create_draft(
                    checked, account_key=shop, **draft.model_dump(exclude={"channel_account_key"})
                ),
            )

        return ops.run("size_grid_draft", 1, shop, run, Cap.PRODUCT_WRITE)

    @server.tool(**tool(1, True))
    def size_grid_preview(shop: Key, draft_id: Key, expected_version: int, request_id: Key) -> dict:
        """校验尺码表草稿并保存预览。只有 valid=true 才能确认发布。"""

        def run(c):
            checked(svc.get_draft(c, draft_id), shop)
            return svc.preview(
                replace(c, idempotency_key=digest([c.actor, shop, draft_id, expected_version, request_id])),
                draft_id,
                expected_version=expected_version,
            )

        return ops.run("size_grid_preview", 1, shop, run, Cap.PRODUCT_WRITE)

    @server.tool(**tool(1, True))
    def size_grid_publish(
        shop: Key, draft_id: Key, expected_version: int, preview_id: Key, confirm: Literal[True]
    ) -> dict:
        """真实发布，必须核实 size_grid_preview 的版本与预览号并得到运营确认。结果不明用 size_grid_status。"""

        def run(c):
            checked(svc.get_draft(c, draft_id), shop)
            key = digest([c.actor, shop, "publish_grid", draft_id, expected_version, preview_id])
            return grids._operation_public(
                svc.publish(
                    replace(c, idempotency_key=key),
                    draft_id,
                    expected_version=expected_version,
                    preview_id=preview_id,
                )
            )

        return ops.run("size_grid_publish", 1, shop, run, Cap.CHANNEL_PUBLISH)

    @server.tool(**tool(1, True))
    def size_grid_status(shop: Key, operation_id: Key, reconcile_version: int | None = None) -> dict:
        """查尺码表发布结果。结果不明时传当前版本核对，不重发。"""

        def run(c):
            row = checked(svc.get_operation(c, operation_id), shop)
            if reconcile_version is not None:
                key = digest([c.actor, shop, "grid_check", operation_id, reconcile_version])
                row = svc.reconcile(
                    replace(c, idempotency_key=key), operation_id, expected_version=reconcile_version
                )
            return grids._operation_public(row)

        return ops.run("size_grid_status", 1, shop, run, Cap.CHANNEL_PUBLISH)
