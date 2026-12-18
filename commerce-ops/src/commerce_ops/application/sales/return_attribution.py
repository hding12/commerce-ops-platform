"""Manually verified historical Paris lines. No listing or inventory mutation."""
import json
from hashlib import sha256
from datetime import timedelta
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Capability, Source
from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError

RESOURCE = "historical_return_lines_v1"


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def prepare(ctx, w, media, approved, *, expected=None):
    if ctx.source != Source.CLI or ctx.actor.startswith("machine:") or not ctx.has_capability(Capability.ADMIN):
        raise PermissionDeniedError("Interactive admin required")
    svc = w._sales
    now = w._clock()
    batches = []
    for key, pairs in sorted(approved.items()):
        svc._require_identity(ctx, "sync", key)
        accounts = [a for a in w.accounts(ctx) if a["channel_account_key"]==key and a["channel"]=="paris"]
        if len(accounts)!=1 or not pairs:
            raise InvalidStateError("Paris account required")
        snap = w.feedback_snapshots(ctx,key,["return_links"])["return_links"]
        target = {(x["sub"],x["item"]) for x in snap["data"] if x["linked"]}
        members = w.catalog_members(ctx,[key])
        records = []
        for off,seller,product,sku,color,count in pairs:
            parent = off.rsplit("-",1)[0]
            if any(l["item"]==parent or l["seller"]==seller for l in members):
                raise InvalidStateError("Existing listing requires review")
            styles = media.query(product,ctx).to_public()["styles"]
            matches = [(s,v) for s in styles for v in s["variants"] if v["internal_sku"]==sku]
            if len(matches)!=1 or matches[0][1]["dimensions"]["color"]!=color:
                raise InvalidStateError("Variant changed")
            style,v = matches[0]
            link = dict(account=key,platform="paris",product=product,item=parent,seller=seller,
                        sku=sku,official_sku=off,variation=off,link="historical-"+off,
                        style=style["name"],variant_id=v["variant_id"],color=color,size=v["dimensions"].get("size"),
                        linked=None,started=None,since=None,family=None)
            orders = w.performance_orders(ctx,accounts,[link],now.date()-timedelta(days=366),now.date()+timedelta(days=1))
            lines = [digest([part["sub"],line["item_id"]]) for order in orders for part in order["suborders"]
                     for line in part["item_rows"] if (part["sub"],line.get("item_id")) in target
                     and line.get("product_sku")==off and (line.get("seller_sku") or line.get("sku"))==seller]
            if len(set(lines))!=count or len(lines)!=count or count<1:
                raise InvalidStateError("Historical order line count changed")
            records.append(dict(link,_history=sorted(lines)))
        all_lines = [h for rec in records for h in rec["_history"]]
        if len(set(all_lines))!=len(all_lines):
            raise InvalidStateError("Duplicate attribution")
        batches.append((key,RESOURCE,snap["observed"],now.isoformat(),records))
    fingerprint = digest([b[-1] for b in batches])
    if expected is None:
        return fingerprint
    if expected!=fingerprint or not batches:
        raise InvalidStateError("Preview changed")
    svc._write_gate.require_write_allowed(ctx,"sales.sync")
    event = AuditEvent.from_context(ctx,event_id=svc._event_id_factory(),action="sales.return_attribution",
        object_type="sales.return_lines",object_id=fingerprint,result=AuditResult.SUCCESS,
        change_summary={"line_count":sum(len(x["_history"]) for b in batches for x in b[-1])},
        reason="operator_verified",occurred_at=now)
    return svc._store.insert_return_links(ctx,svc._write_gate,batches,event)


def historical(ctx,sales,accounts,listings,product=None):
    if not getattr(sales,"feedback",None):
        return []
    result = []
    for key,a in accounts.items():
        if a["channel"]!="paris":
            continue
        snapshot = sales.feedback_snapshots(ctx,key,[RESOURCE]).get(RESOURCE)
        for link in (snapshot or {}).get("data") or []:
            if link["account"]!=key or (product and product!=link["product"]):
                continue
            if not any(l["account"]==key and l["item"]==link["item"] for l in listings):
                result.append(dict(link))
    return result
