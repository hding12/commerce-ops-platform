"""受限的 Mercado Libre 新 User Product AGE_GROUP 归组修正。"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError

SCHEMA = "channel.family_age_alignment.v1"
ATTRIBUTE = "AGE_GROUP"
VALUE_ID = "6725189"
CONTENT_FIELD = "attributes"


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def snapshot_fingerprint(snapshot):
    # Family membership is eventually consistent after an earlier authorized UP move.
    # Revalidate its authorized bounds on each read, but freeze this UP and parent attributes.
    return digest({k:v for k,v in snapshot.items() if k not in {"source_ups", "target_ups"}})


class FamilyAgeAlignmentService:
    """Application orchestration over the existing published-content SQLite ports."""

    def __init__(self, *, accounts: Any, query: Any, gateway: Any, store: Any, write_gate: Any, products: Any, clock=None):
        self.accounts, self.query, self.gateway, self.store, self.write_gate = accounts, query, gateway, store, write_gate
        self.products = products
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _inspect(self, *args, **kwargs):
        from commerce_ops.infrastructure.published_content_gateway import ContentGatewayError
        for attempt in range(2):
            try:
                return self.gateway.inspect(*args, **kwargs)
            except ContentGatewayError as exc:
                if attempt or exc.reason not in {"request_failed", "response_unknown"}:
                    raise
        raise AssertionError("unreachable")

    @staticmethod
    def _authorize(ctx: ExecutionContext, write=False):
        needed = {Capability.ADMIN, Capability.READ}
        if write:
            needed |= {Capability.PRODUCT_WRITE, Capability.CHANNEL_PUBLISH}
        if not isinstance(ctx, ExecutionContext) or ctx.source != Source.CLI or not needed.issubset(ctx.capabilities):
            from commerce_ops.application.contracts import PermissionDeniedError
            raise PermissionDeniedError("Admin CLI authorization required")

    def preview(self, ctx, *, account_key, product_key, sku, item_id, user_product_id, from_family, to_family,
                revision_id, target_item_id, price=7990, quantity=50, allowed_source_ups=None):
        self._authorize(ctx, write=True)
        if not ctx.idempotency_key:
            raise InvalidArgumentError("预览需要幂等键")
        if price != 7990 or quantity != 50:
            raise InvalidArgumentError("冻结价格或数量不匹配")
        local = self.query.list_listings_for_product(ctx, product_key)
        matches = [x for x in local if x.external_listing_id == item_id and x.channel_account_key == account_key
                   and len(x.members) == 1 and x.members[0].internal_sku == sku]
        targets = [x for x in local if x.external_listing_id == target_item_id and x.channel_account_key == account_key]
        if self.products.get_product(product_key, ctx).revision_id != revision_id:
            raise ConflictError("商品 Revision 已变化")
        if len(matches) != 1 or len(targets) != 1:
            raise InvalidStateError("本地 SKU 刊登或目标 Family 参考刊登不唯一")
        self.write_gate.require_write_allowed(ctx, "channel.write")
        account = self.accounts.get_account(ctx, account_key)
        if str(account.status) != "enabled":
            raise InvalidStateError("渠道账号未启用")
        snap = self._inspect(account, item_id=item_id, user_product_id=user_product_id, target_item_id=target_item_id)
        allowed = allowed_source_ups or [user_product_id]
        if not isinstance(allowed, list) or not 1 <= len(allowed) <= 17 or user_product_id not in allowed or len(set(allowed)) != len(allowed):
            raise InvalidArgumentError("新款 UP 范围无效")
        self._validate(snap, from_family, to_family, allowed)
        if snap.get("sku") != sku or snap.get("price") != price or snap.get("quantity") != quantity:
            raise InvalidStateError("SKU、价格或数量不符")
        now = self.clock()
        row = {"row_id": uuid.uuid4().hex, "field": CONTENT_FIELD, "api_field": ATTRIBUTE,
               "content_identity": f"title:family:{from_family}", "item_id": item_id,
               "before": None, "after": {"id": ATTRIBUTE, "value_id": VALUE_ID}, "status": "READY",
               "fingerprint": snapshot_fingerprint(snap), "snapshot": snap, "target_item_id": target_item_id,
               "user_product_id": user_product_id, "sku": sku, "revision_id": revision_id,
               "from_family": from_family, "to_family": to_family, "price": price, "quantity": quantity, "allowed_source_ups": allowed}
        plan = {"schema": SCHEMA, "channel": "mercado_libre", "plan_id": uuid.uuid4().hex,
                "account_key": account_key, "product_key": product_key, "status": "PREVIEW", "version": 1,
                "created_at": now.isoformat(), "expires_at": (now+timedelta(minutes=15)).isoformat(), "rows": [row]}
        fp = digest({"account_key":account_key,"product_key":product_key,"sku":sku,"item_id":item_id,"up":user_product_id,
          "allowed_source_ups":allowed,"from":from_family,"to":to_family,"revision":revision_id,"target_item":target_item_id,"price":price,"quantity":quantity})
        return self.store.save_preview(ctx, plan, fingerprint=fp, write_gate=self.write_gate)

    @staticmethod
    def _validate(s, old, target, allowed_source_ups):
        if not isinstance(s, dict) or s.get("source_family") != old or s.get("target_family") != target:
            raise InvalidStateError("Family 快照与确认目标不符")
        if s.get("source_members") != [s.get("item_id")] or (not s.get("source_ups") or not set(s["source_ups"]).issubset(allowed_source_ups) or s.get("user_product_id") not in s["source_ups"]) or s.get("sold") != 0 or s.get("status") != "active" or s.get("catalog_listing"):
            raise InvalidStateError("新刊登不满足单 item、零销量的保护条件")
        if s.get("target_age_group") != VALUE_ID or s.get("new_age_group") is not None:
            raise InvalidStateError("AGE_GROUP 当前值不符合修正前提")
        if not s.get("schema_hidden") or s.get("schema_fixed") or s.get("schema_read_only"):
            raise InvalidStateError("AGE_GROUP schema 不符合已核对形状")
        if (s.get("source_parents_without_age") != s.get("target_parents")
                or s.get("source_name") != s.get("target_name") or s.get("source_domain") != s.get("target_domain")):
            raise InvalidStateError("Family 父属性不一致")

    def confirm(self, ctx, *, plan_id, expected_version):
        self._authorize(ctx, write=True)
        self.write_gate.require_write_allowed(ctx, "channel.write")
        self._plan(plan_id)
        if not ctx.idempotency_key:
            raise InvalidArgumentError("确认需要幂等键")
        with self.store.execution_guard(plan_id):
            plan = self.store.confirm_plan(ctx, plan_id, expected_version=expected_version,
                fingerprint=digest({"plan_id":plan_id,"version":expected_version}), now=self.clock().isoformat(), write_gate=self.write_gate)
            if plan.pop("_confirm_replay", False):
                return plan
            claim = self.store.claim_next(ctx, plan_id, write_gate=self.write_gate)
            if claim is None:
                return self.store.get_plan(plan_id)
            row = claim["row"]
            try:
                if self.products.get_product(plan["product_key"], ctx).revision_id != row["revision_id"]:
                    raise ConflictError("商品 Revision 已变化")
                fresh = self._inspect(self.accounts.get_account(ctx, plan["account_key"]), item_id=row["item_id"], user_product_id=row["user_product_id"], target_item_id=row["target_item_id"])
                self._validate(fresh, row["from_family"], row["to_family"], row["allowed_source_ups"])
                if snapshot_fingerprint(fresh) != row["fingerprint"]:
                    raise ConflictError("远端快照变化")
            except Exception as exc:
                code = getattr(exc, "reason", type(exc).__name__)
                self.store.finish_row(ctx, plan_id, row["row_id"], status="STALE", reason="预检未通过，未写入", observed={"preflight_error": code}, now=self.clock().isoformat(), release_lock=True, write_gate=self.write_gate)
                return self.store.get_plan(plan_id)
            try:
                result = self.gateway.set_age_group(self.accounts.get_account(ctx, plan["account_key"]), row["item_id"])
            except Exception:
                result = {"status":"unknown"}
            if result.get("status") == "rejected":
                state, release = "FAILED", True
                observed = None
            else:
                try:
                    observed = self._inspect(self.accounts.get_account(ctx, plan["account_key"]), item_id=row["item_id"], user_product_id=row["user_product_id"], target_item_id=row["target_item_id"])
                    success = observed.get("source_family") == row["to_family"] and observed.get("age_group") == VALUE_ID and self._preserved(row["snapshot"], observed)
                    state, release = ("SUCCEEDED", True) if success else ("UNKNOWN", False)
                except Exception:
                    observed, state, release = None, "UNKNOWN", False
            self.store.finish_row(ctx, plan_id, row["row_id"], status=state, reason=None if state == "SUCCEEDED" else "需只读对账", observed=observed, now=self.clock().isoformat(), release_lock=release, write_gate=self.write_gate)
            return self.store.get_plan(plan_id)


    @staticmethod
    def _preserved(before, after):
        return all(before.get(k) == after.get(k) for k in ("item_id","user_product_id","sku","price","quantity","status","pictures","sold","category_id","source_members","source_parents_without_age","source_name","source_domain","target_name","target_domain","target_parents"))

    def reconcile(self, ctx, *, plan_id):
        self._authorize(ctx, write=True)
        self.write_gate.require_write_allowed(ctx, "channel.write")
        with self.store.execution_guard(plan_id):
            plan = self._plan(plan_id)
            row = plan["rows"][0]
            if row["status"] not in {"SENDING", "UNKNOWN"}:
                return plan
            observed = self._inspect(self.accounts.get_account(ctx, plan["account_key"]), item_id=row["item_id"], user_product_id=row["user_product_id"], target_item_id=row["target_item_id"])
            ok = observed.get("source_family") == row["to_family"] and observed.get("age_group") == VALUE_ID and self._preserved(row["snapshot"], observed)
            self.store.finish_row(ctx, plan_id, row["row_id"], status="SUCCEEDED" if ok else "UNKNOWN", reason=None if ok else "未观察到完整目标状态", observed=observed, now=self.clock().isoformat(), release_lock=ok, reconcile=True, write_gate=self.write_gate)
            return self.store.get_plan(plan_id)

    def _plan(self, plan_id):
        plan = self.store.get_plan(plan_id)
        if not plan or plan.get("schema") != SCHEMA or len(plan.get("rows", [])) != 1:
            raise InvalidStateError("不是 AGE_GROUP 修正计划")
        return plan


class MercadoFamilyAgeGateway:
    """固定 Mercado endpoints；复用已配置 token provider 和 transport。"""
    def __init__(self, published_gateway):
        self.base = published_gateway

    def inspect(self, account, *, item_id, user_product_id, target_item_id):
        import re
        if not re.fullmatch(r"MLCU[0-9]{1,24}", user_product_id):
            raise InvalidStateError("无效 UP ID")
        headers, seller = self.base._identity(account)
        item = self.base._item(item_id, headers, seller)
        target_item = self.base._item(target_item_id, headers, seller)
        def up_for(i):
            uid = i.get("user_product_id", "")
            if not isinstance(uid, str) or not re.fullmatch(r"MLCU[0-9]{1,24}", uid):
                raise InvalidStateError("非 User Product 刊登")
            u = self.base._request("GET", "/user-products/" + uid, headers)
            if u.get("id") != uid or str(u.get("user_id")) != seller or u.get("site_id") != "MLC":
                raise InvalidStateError("UP 归属不符")
            fid = str(u.get("family_id", ""))
            if not re.fullmatch(r"[0-9]{1,30}", fid):
                raise InvalidStateError("Family ID 缺失")
            f = self.base._request("GET", "/user-products-families/" + fid, headers)
            if str(f.get("family_id")) != fid or str(f.get("user_id")) != seller:
                raise InvalidStateError("Family 归属不符")
            return u, f
        up, family = up_for(item)
        _, target = up_for(target_item)
        if up["id"] != user_product_id:
            raise InvalidStateError("UP 身份变化")
        def members(fid):
            r = self.base._request("GET", "/user-products-families/" + fid + "/user-products", headers)
            ids = r.get("user_products_ids")
            if str(r.get("family_id")) != fid or not isinstance(ids, list) or not ids or not all(isinstance(x,str) for x in ids):
                raise InvalidStateError("Family 成员不完整")
            return sorted(ids)
        source_ups = members(str(up["family_id"]))
        target_ups = members(str(target["family_id"]))
        found = self.base._request("GET", "/users/" + seller + "/items/search", headers,
            params={"user_product_id":user_product_id,"offset":0,"limit":100})
        ids = found.get("results")
        if not isinstance(ids,list) or found.get("paging",{}).get("total") != len(ids) or item_id not in ids:
            raise InvalidStateError("UP 刊登成员不完整")
        category = item.get("category_id", "")
        if not re.fullmatch(r"MLC[0-9]{1,24}", category):
            raise InvalidStateError("类目无效")
        reply = self.base._transport.request("GET", "https://api.mercadolibre.com/categories/"+category+"/attributes",
            headers=headers, body_bytes=None, timeout_seconds=15.0)
        if reply.status != 200 or len(reply.body_bytes) > 2*1024*1024:
            raise InvalidStateError("类目 schema 不可用")
        schema = json.loads(reply.body_bytes)
        if not isinstance(schema,list):
            raise InvalidStateError("类目 schema 格式不符")
        age_schema = next((a for a in schema if a.get("id") == ATTRIBUTE), {})
        tags = age_schema.get("tags", {})
        def attrs(f):
            rows = f.get("attributes")
            if not isinstance(rows,list) or not rows:
                raise InvalidStateError("Family 父属性缺失")
            return {a["id"]: [{"id":v.get("id"),"name":v.get("name")} for v in a["values"]] for a in rows}
        source_attrs, target_attrs = attrs(family), attrs(target)
        def age(a):
            values = a.get(ATTRIBUTE, [])
            return str(values[0]["id"]) if len(values)==1 and values[0].get("id") is not None else None
        ia = {a["id"]:a for a in item.get("attributes",[])}
        return {"item_id":item_id,"user_product_id":user_product_id,"seller_id":seller,"site_id":item.get("site_id"),
            "source_family":str(up["family_id"]),"target_family":str(target["family_id"]),
            "source_ups":source_ups,"target_ups":target_ups,"source_members":sorted(ids),
            "source_name":family.get("family_name"),"target_name":target.get("family_name"),
            "source_domain":family.get("domain_id"),"target_domain":target.get("domain_id"),
            "sold":item.get("sold_quantity"),"status":item.get("status"),"catalog_listing":item.get("catalog_listing",False),
            "target_age_group":age(target_attrs),"new_age_group":age(source_attrs),
            "age_group":ia.get(ATTRIBUTE,{}).get("value_id"),
            "schema_hidden":bool(tags.get("hidden")),"schema_fixed":bool(tags.get("fixed")),
            "schema_read_only":bool(tags.get("read_only")),
            "source_parents_without_age":{k:v for k,v in source_attrs.items() if k!=ATTRIBUTE},
            "target_parents":{k:v for k,v in target_attrs.items() if k!=ATTRIBUTE},
            "price":item.get("price"),"quantity":item.get("available_quantity"),
            "pictures":[p.get("id") for p in item.get("pictures",[])],
            "sku":ia.get("SELLER_SKU",{}).get("value_name"),"category_id":category}

    def set_age_group(self, account, item_id):
        headers, seller = self.base._identity(account)
        body = {"attributes":[{"id":ATTRIBUTE,"value_id":VALUE_ID}]}
        try:
            self.base._request("PUT", "/items/"+item_id, headers, body=body)
            return {"status":"accepted"}
        except Exception:
            # The transport outcome may be uncertain. Never retry here.
            return {"status":"unknown"}


def build_default_service():
    from commerce_ops.infrastructure.caddy.lifecycle import SystemOperatorAuthorization
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.cli.channel_composition import _default_credential_resolver
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.infrastructure.published_content_gateway import MercadoPublishedContentGateway
    from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    runtime = open_runtime(resolve_config())
    remote = MercadoPublishedContentGateway(MercadoStringTokenProvider(_default_credential_resolver(runtime)), UrllibJsonTransport())
    service = FamilyAgeAlignmentService(accounts=ChannelQueryService(store=runtime.channel_store), query=ChannelQueryService(store=runtime.channel_store),
      gateway=MercadoFamilyAgeGateway(remote), store=SQLitePublishedContentRepository(runtime.database), write_gate=runtime.maintenance_gate, products=runtime.product_catalog_query)
    return service, authorization


def main():
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "confirm", "reconcile", "get"))
    parser.add_argument("--request")
    parser.add_argument("--plan-id")
    parser.add_argument("--expected-version", type=int)
    parser.add_argument("--idempotency-key")
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args()
    if args.action == "confirm" and (not args.confirm or args.expected_version is None):
        parser.error("confirm 需要 --confirm 和 --expected-version")
    service, auth = build_default_service()
    ctx = ExecutionContext(actor=auth.principal_username(), source=Source.CLI,
        capabilities=frozenset({Capability.ADMIN,Capability.READ,Capability.PRODUCT_WRITE,Capability.CHANNEL_PUBLISH}),
        idempotency_key=args.idempotency_key)
    if args.action == "preview":
        result = service.preview(ctx, **json.loads(Path(args.request).read_text()))
    elif args.action == "confirm":
        result = service.confirm(ctx, plan_id=args.plan_id, expected_version=args.expected_version)
    elif args.action == "reconcile":
        result = service.reconcile(ctx, plan_id=args.plan_id)
    else:
        result = service._plan(args.plan_id)
    print(json.dumps(result, ensure_ascii=False))

if __name__ == "__main__":
    main()
