"""MLC 单店、单 SKU 新刊登。只复用受控渠道操作，不提供任意动作入口。"""
from dataclasses import replace
from hashlib import sha256
import json
import secrets
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import Field

from ..application.contracts import Role, Capability
from ..application.contracts.capabilities import capabilities_for_role
from ..application.product.edit import PreviewCache
from ..application.system.product_access import listing_accounts
from ..web.api import channel as api
from .edit import Key, Strict
from .operations import Code, READ, WRITE

Amount = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
Category = Annotated[str, Field(pattern="^MLC[0-9]{1,12}$")]


class Draft(Strict):
    product_key: Key
    source_revision_id: Key
    internal_sku: Key
    variant_key: Key
    price_clp: Amount
    publish_quantity: Amount
    category_id: Category
    title: Key
    description: str
    attributes: dict[str, str]
    hero_version_refs: list[Key]
    catalog_snapshot_hash: str | None = None
    seller_sku: Key | None = None

    def payload(self, shop):
        return dict(channel_account_key=shop, product_key=self.product_key,
                    source_revision_id=self.source_revision_id, listing_mode="one_listing_per_sku",
                    hero_version_refs=self.hero_version_refs,
                    members=[dict(internal_sku=self.internal_sku, variant_key=self.variant_key,
                                  price_clp=self.price_clp, publish_quantity=self.publish_quantity,
                                  units_per_sale=1, seller_sku=self.seller_sku)],
                    content=self.model_dump(include={"category_id", "title", "description",
                                                     "attributes", "catalog_snapshot_hash"}))


class PackDraft(Strict):
    product_key: Key
    source_revision_id: Key
    packaging_id: Key
    packaging_version: Amount
    member: api._MemberRow
    category_id: Category
    title: Key
    description: str
    attributes: dict[str, str]
    hero_version_refs: list[Key]
    catalog_snapshot_hash: str | None = None

    def payload(self,shop):
        return dict(channel_account_key=shop,product_key=self.product_key,
                    source_revision_id=self.source_revision_id,listing_mode="one_listing_per_sku",
                    packaging_id=self.packaging_id,packaging_version=self.packaging_version,
                    members=[self.member.model_dump()],hero_version_refs=self.hero_version_refs,
                    content=self.model_dump(include={"category_id","title","description","attributes","catalog_snapshot_hash"}))


def require_pack(shop):
    from .maintenance import scopes
    if "mcp.mlc.p1:"+shop not in scopes(get_http_request().state):
        raise ToolError("该店未授权包装刊登")


def accounts(state):
    if (state.role is Role.ADMIN and state.grant_owner_admin and state.grant_owner
            and state.actor.startswith("machine:grant:")):
        return listing_accounts(state.machine_scopes)
    return set()


def permitted(_):
    return bool(accounts(get_http_request().state))


def data(response):
    return json.loads(response.body)["data"]


def public_plan(plan):
    row = api._project_plan(plan)
    return {k: row[k] for k in ("plan_id", "channel_account_key", "product_key", "members",
        "packaging_id", "packaging_version", "source_revision_id", "status", "stale", "hero_version_refs", "content", "updated_at")}


def _known_listings(rows, shop):
    result = []
    for row in rows:
        if row["channel_account_key"] != shop or not row.get("external_listing_id"):
            continue
        # 原发布身份保留在 members，合并后另取 Application 已校验的有效身份。
        allowed = ("listing_key", "channel_account_key", "external_listing_id", "product_key",
                   "created_from_plan_id", "members", "lifecycle_status", "origin",
                   "internal_sku", "seller_sku", "units_per_sale", "packaging_id",
                   "channel", "listing_mode", "source_revision_id", "supersedes_listing_key",
                   "created_by", "created_at", "association_id", "inventory_management_status")
        public = {k: row[k] for k in allowed if k in row}
        packaging = row.get("frozen_packaging") or {}
        public["packaging_id"] = row.get("packaging_id") or packaging.get("packaging_id")
        public["packaging_known"] = bool(packaging or row.get("frozen_plan_members") or
                                          row.get("units_per_sale") == 1)
        if "effective_members" in row:
            public["effective_members"] = [
                {k: m.get(k) for k in ("internal_sku", "variant_key", "units_per_sale", "packaging_id")}
                for m in row["effective_members"]]
        result.append(public)
    return result


def _conflict(known, member):
    keys = {member.internal_sku, member.effective_seller_sku}
    for row in known["listings"]:
        for group in ("members", "effective_members"):
            if group == "effective_members" and group not in row:
                continue
            members = row.get(group, [row])
            if not members or any(not m.get("internal_sku") or
                                  keys.intersection((m["internal_sku"], m.get("seller_sku")))
                                  for m in members):
                return True
    return any(p["status"] not in ("draft", "canceled") and
               (not p["skus"] or None in p["skus"] or keys.intersection(p["skus"]))
               for p in known["plans"])


def register(server, services, call):
    q, commands = services.query, services.commands
    cache = PreviewCache()
    read = dict(auth=permitted, annotations=READ)
    sync = dict(auth=permitted, annotations={**READ, "openWorldHint": True})
    write = dict(auth=permitted, annotations=WRITE)
    external = dict(auth=permitted, annotations={**WRITE, "openWorldHint": True})

    def run(name, shop, action):
        def execute(ctx, state):
            if shop not in accounts(state):
                raise ToolError("店铺未获刊登授权")
            account = q.get_account(ctx, shop)
            if (account.channel_account_key != shop or not account.enabled or
                    account.channel.value != "mercado_libre" or
                    (account.config_profile or {}).get("site_id", "MLC") != "MLC"):
                raise ToolError("仅支持已启用的 MLC 店铺")
            # 仅在店铺与具体工具均已匹配时映射底层能力，旧 HTTP 入口保持原权限。
            caps = {Capability.READ}
            if name in {"listing_category_search", "listing_category_requirements",
                        "listing_status", "listing_reconcile", "listing_preview", "listing_publish"}:
                caps.add(Capability.CHANNEL_SYNC)
            if name == "listing_price_set":
                caps.add(Capability.PRICING_WRITE)
            if name in {"listing_draft_save", "listing_publish"}:
                caps.add(Capability.PRODUCT_WRITE)
            if name in {"listing_media_prepare", "listing_publish"}:
                caps.add(Capability.CHANNEL_PUBLISH)
            return action(replace(ctx, capabilities=capabilities_for_role(state.role).intersection(caps)))
        return call(name, execute)

    def bound(ctx, shop, plan_id, *, draft=False):
        p = q.get_plan(ctx, plan_id)
        if (p.channel_account_key != shop or p.plan_id != plan_id or
                p.channel.value != "mercado_libre" or p.created_by != ctx.actor or
                len(p.members) != 1 or (not p.packaging_id and p.members[0].units_per_sale != 1) or
                p.listing_mode.value != "one_listing_per_sku"):
            raise ToolError("仅能操作当前授权创建的本店单件计划")
        if p.packaging_id:
            require_pack(shop)
        if draft and (p.stale or p.status.value != "draft"):
            raise ToolError("请先回读计划，只有有效草稿可操作")
        return p

    def confirm(ctx, op, shop, body, code, apply):
        digest = sha256(json.dumps([ctx.actor, shop, op, body], sort_keys=True).encode()).digest()
        if code is None:
            identifier = secrets.token_hex(24)
            cache.bind(identifier, digest, preview=True)
            return dict(operation=op, shop=shop, proposal=body, confirmation_id=identifier,
                        expires_in_seconds=300)
        cache.bind(code, digest, preview=False)
        key = sha256((ctx.actor + ":" + code).encode()).hexdigest()
        return apply(replace(ctx, idempotency_key=key))

    def context(ctx, shop, product):
        result = data(api._execute_product_listings(q, product_key=product,
            ctx=ctx, association_service=services.external_listing_associations))
        plans = [dict(plan_id=p.plan_id, status=p.status.value, own=p.created_by == ctx.actor, packaging_id=p.packaging_id,
                      skus=list(dict.fromkeys(k for m in p.members for k in (m.internal_sku, m.effective_seller_sku))))
                 for p in q.list_plans_for_account(ctx, shop)
                 if p.channel_account_key == shop and p.product_key == product]
        return dict(plans=plans, listings=_known_listings(result["listings"], shop), coverage="仅平台已知记录，未全店远端查重")

    @server.tool(**read)
    def listing_context(shop: Key, product_key: Key) -> dict:
        """查本店已有计划和刊登，合并商品同时返回有效成员。按 SKU 查重，同商品可追加不同 SKU。先用 product_get 查版本、SKU、价格和图片。查重不完整时先核实。"""
        return run("listing_context", shop, lambda c: context(c, shop, product_key))

    @server.tool(**sync)
    def listing_category_search(shop: Key, query: Key) -> dict:
        """按西语品名实时查询 ML 官方类目候选。"""
        return run("listing_category_search", shop, lambda c: data(api._execute_category_search(
            q, services.catalog, channel_account_key=shop, search_term=query, ctx=c)))

    @server.tool(**sync)
    def listing_category_requirements(shop: Key, category_id: Category) -> dict:
        """查询 MLC 官方类目属性、必填项及候选值。不要猜测缺失事实。"""
        return run("listing_category_requirements", shop, lambda c: data(api._execute_category_attributes(
            q, services.catalog, channel_account_key=shop, category_id=category_id, ctx=c)))

    @server.tool(**write)
    def listing_price_set(shop: Key, internal_sku: Key, amount_clp: Amount,
                          confirmation_id: Code | None = None, product_key: Key | None=None,
                          packaging_id: Key | None=None) -> dict:
        """设置单件 SKU 店铺售价。多件装同时提供 product_key 与 packaging_id，固定组合在草稿直接填价。省略编号预览，确认后原样重传。可能使已有计划失效。"""
        def action(c):
            payload = dict(channel_account_key=shop, internal_sku=internal_sku, amount=amount_clp)
            if packaging_id or product_key:
                require_pack(shop)
                if not packaging_id or not product_key:
                    raise ToolError("包装价需要商品和包装编号")
                payload.update(product_key=product_key,packaging_id=packaging_id)
            return confirm(c, "price", shop, payload, confirmation_id, lambda checked:
                data(api._execute_set_price(q, commands, payload=payload, ctx=checked)))
        return run("listing_price_set", shop, action)

    @server.tool(**write)
    def listing_draft_save(shop: Key, draft: Draft | PackDraft, plan_id: Key | None = None,
                           confirmation_id: Code | None = None) -> dict:
        """单销售项 es-CL 草稿。包装需 P1，传包装编号、版本和 member。按 product_help 的 workflow 先分析类目 Trends，保持同族名称一致。新建省略 plan_id，编辑传原 ID。省略确认编号预览，确认后原样重传。"""
        def action(c):
            if isinstance(draft,PackDraft):
                require_pack(shop)
            payload = draft.payload(shop)
            api._PlanDraftBody.model_validate(payload)
            prior = bound(c, shop, plan_id, draft=True) if plan_id else None
            def save(checked):
                if prior:
                    return data(api._execute_update_plan(q, commands, plan_id=plan_id, payload=payload,
                                                         ctx=checked, expected_plan=prior))
                return data(api._execute_create_plan(q, commands, services.clock or api._SystemClock(), payload=payload, ctx=checked))
            return confirm(c, "draft", shop, dict(previous=public_plan(prior) if prior else None,
                           draft=payload), confirmation_id, save)
        return run("listing_draft_save", shop, action)

    @server.tool(**external)
    def listing_media_prepare(shop: Key, plan_id: Key, confirmation_id: Code | None = None) -> dict:
        """省略编号预览，确认后真实上传计划图片到 ML。失败或不明先核查，不自动重试。"""
        def action(c):
            p = bound(c, shop, plan_id, draft=True)
            return confirm(c, "media", shop, public_plan(p), confirmation_id, lambda checked:
                data(api._execute_media_action(q, services.media_preparation, plan_id=plan_id,
                    payload={"action":"prepare"}, ctx=checked, machine_request=True, expected_plan=p)))
        return run("listing_media_prepare", shop, action)

    def preview(c, shop, plan_id, code=None):
        p = bound(c, shop, plan_id, draft=True)
        known = context(c, shop, p.product_key)
        media = api._media_status_or_none(services.media_preparation, p)
        validation = services.plan_checks.run(p)
        member = p.members[0]
        prices = [r.amount for r in q.list_prices_for_account(c, shop)
                  if r.channel_account_key == shop and r.internal_sku == member.internal_sku
                  and r.packaging_id == p.packaging_id] if member.packaging_kind != "fixed_bundle" else [member.price_clp]
        blockers = []
        if p.packaging_id:
            # 同实物 SKU 的不同销售包装可共存，但同一销售身份、未知归属仍须阻断。
            identity = member.effective_seller_sku
            conflict = any(not row.get("packaging_known") or
                (row.get("packaging_id")==p.packaging_id and (member.packaging_kind=="fixed_bundle"
                 or _conflict({"listings":[row],"plans":[]},member))) or
                any(m.get("seller_sku")==identity for m in row.get("members",[]))
                for row in known["listings"]) or any(
                row["status"] not in ("canceled","draft") and (identity in row["skus"] or
                row["packaging_id"]==p.packaging_id and member.internal_sku in row["skus"])
                for row in known["plans"])
        else:
            conflict = _conflict(known, member)
        if conflict:
            blockers.append("本店已有同 SKU 刊登或已提交计划，或关联身份不完整，请核查")
        if not media or not media["overall_ready"]:
            blockers.append("渠道图片未就绪")
        if not validation.all_ok:
            blockers.append("计划检查未通过")
        if not prices or prices[-1] != member.price_clp:
            blockers.append("店铺售价缺失或不一致")
        body = dict(plan=public_plan(p), media=media, checks=[{k:v for k,v in row.items() if k != "checked_at"}
                    for row in validation.to_public()],
                    current_price_clp=prices[-1] if prices else None, blockers=blockers)
        if not blockers and code is None:
            # 仅在内存中使用刚得到的校验结果。提交时由原确认合同再次校验。
            docs = services.payload_composer.compose(replace(p, validation=validation))
            rows = commands.validate_official_payloads(c, plan_id=plan_id, payloads=docs)
            if len(rows) != 1 or rows[0].get("ok") is not True:
                codes = sorted({item for result in rows for item in result.get("cause_codes", ())})
                body["official_cause_codes"] = codes
                if "item.attribute.missing.seller.package.dimensions" in codes:
                    blockers.append("请在 attributes 补齐单件发货包装尺寸 SELLER_PACKAGE_LENGTH、"
                                    "SELLER_PACKAGE_WIDTH、SELLER_PACKAGE_HEIGHT（cm）和 "
                                    "SELLER_PACKAGE_WEIGHT（g）。不得用裸机或整箱数值代替。")
                else:
                    blockers.append("ML 官方校验未通过或不可用，核对原因后重新预览。")
            elif q.get_plan(c, plan_id) != p:
                raise ToolError("校验期间草稿已变化，请重新预览")
        if blockers:
            if code is not None:
                raise ToolError("发布条件已变化，请重新预览")
            return body

        def publish(checked):
            result = data(api._execute_plan_action(q, commands, services.plan_checks,
                services.payload_composer, services.media_preparation, services.publish_recovery,
                plan_id=plan_id, payload={"action":"confirm"}, ctx=checked, expected_plan=p))
            return dict(plan_id=plan_id, submissions=result["submissions"], jobs=result["jobs"],
                        next_action="用 listing_status 查验，任务提交不代表已可售")
        return confirm(c, "publish", shop, body, code, publish)

    @server.tool(**sync)
    def listing_preview(shop: Key, plan_id: Key) -> dict:
        """检查计划、图片和已知重复项，就绪后执行 ML 官方只读校验。展示预览，核实未重复刊登，取得明确授权后才能提交。"""
        return run("listing_preview", shop, lambda c: preview(c, shop, plan_id))

    @server.tool(**external)
    def listing_publish(shop: Key, plan_id: Key, confirmation_id: Code,
                        confirm_publish: Literal[True]) -> dict:
        """真实提交刊登。仅用 listing_preview 的有效编号。超时先查 listing_status，禁止盲目重发。"""
        return run("listing_publish", shop, lambda c: preview(c, shop, plan_id, confirmation_id))

    @server.tool(**sync)
    def listing_status(shop: Key, plan_id: Key) -> dict:
        """回读本计划任务，已创建时实时查审核和可售状态。查询失败保留未知。"""
        def action(c):
            p = bound(c, shop, plan_id)
            info = data(api._execute_get_plan(q, services.media_preparation, plan_id=plan_id, ctx=c))
            live = []
            for item in q.list_listings_for_product(c, p.product_key):
                if (item.channel_account_key == shop and item.created_from_plan_id == plan_id
                        and item.external_listing_id):
                    row = data(api._execute_listing_detail(q, services.live_queries,
                        channel_account_key=shop, listing_key=item.listing_key, ctx=c, clock=services.clock or api._SystemClock()))
                    live.append(dict(external_listing_id=item.external_listing_id, query=row["query"]))
            return dict(plan=public_plan(p), progress=info.get("progress"),
                        media=info["media_preparation"], live=live)
        return run("listing_status", shop, action)

    @server.tool(**external)
    def listing_reconcile(shop: Key, plan_id: Key, submission_id: Key,
                          confirmation_id: Code | None = None) -> dict:
        """仅对账本计划 UNKNOWN 发布任务。先预览再确认，只核查，不重发。"""
        def action(c):
            bound(c, shop, plan_id)
            sub = q.get_submission(c, submission_id)
            if (sub.channel_account_key != shop or sub.plan_id != plan_id or
                    sub.operation.value != "publish" or sub.status.value != "unknown"):
                raise ToolError("仅限本计划 UNKNOWN 刊登提交")
            return confirm(c, "reconcile", shop, [plan_id, submission_id], confirmation_id,
                lambda checked: data(api._execute_submission_action(q, commands,
                    submission_id=submission_id, payload={"action":"reconcile"}, ctx=checked)))
        return run("listing_reconcile", shop, action)
