"""Cross-account local projections for the Sales workbench."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from .sales_repository import _bucket_params, _santiago_boundary, _shipment_bucket_sql, _awaiting_merchant_sql
from .sales_repository import SQLiteSalesRepository


class SQLiteSalesWorkbenchRepository:
    def __init__(self, database: SQLiteDatabase) -> None:
        self._database = database
        self._sales_repository = SQLiteSalesRepository(database)

    @staticmethod
    def _columns(conn: object, table: str) -> set[str]:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    @staticmethod
    def _paris_items(value: object) -> list[dict[str, Any]]:
        try: rows=json.loads(value) if isinstance(value,str) else value
        except (TypeError,ValueError): return []
        if not isinstance(rows,list): return []
        result=[]
        for row in rows:
            if not isinstance(row,dict): continue
            item=dict(row)
            if "title" not in item and isinstance(item.get("name"),str): item["title"]=item["name"]
            if "seller_sku" not in item and isinstance(item.get("sku"),str): item["seller_sku"]=item["sku"]
            if "picture_url" not in item and isinstance(item.get("image_path"),str) and item["image_path"].startswith("https://"):
                item["picture_url"]=item["image_path"]
            result.append(item)
        return result

    def paris_sync_state(self, account_key: str) -> dict[str, Any] | None:
        conn=self._database.connect()
        try:
            exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paris_sales_sync_state'").fetchone()
            if not exists: return None
            row=conn.execute("SELECT status,coverage_start,coverage_end,watermark,last_attempt_at,last_success_at,last_error_code FROM paris_sales_sync_state WHERE account_key=?",(account_key,)).fetchone()
            if row is None: return None
            return dict(zip(("status","coverage_start","coverage_end","watermark","last_attempt_at","last_success_at","last_error_code"),row))
        finally: conn.close()

    def query(self, accounts: Sequence[dict[str, str]], *, view: str, page: int, page_size: int,
              bucket: str | None = None, needs_attention: bool = False,
              date_from: str | None = None, date_to: str | None = None,
              statuses: Sequence[str] | None = None, search: str | None = None,
              payment_status: str | None = None, logistic_type: str | None = None,
              date_field: str = "date_created", now: datetime | None = None) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            if date_field not in {"date_created","date_closed"}: raise ValueError("invalid date field")
            acc = {a["channel_account_key"]: a for a in accounts}
            paris_ids = [k for k, a in acc.items() if a["channel"] == "paris"]
            ids = [k for k, a in acc.items() if a["channel"] == "mercado_libre"]
            candidate_limit = (page - 1) * page_size + page_size
            total = 0
            bucket_params = []
            query_now = now or datetime.now(timezone.utc)
            if not ids:
                ids = []
            marks = ",".join("?" for _ in ids) or "NULL"
            if view == "aftersales":
                table, datecol = "sales_aftersales_cases", "last_updated"
                sql = f"SELECT account_key,claim_id,status,date_created,last_updated,needs_attention,projection_json FROM {table} WHERE account_key IN ({marks})"
                if needs_attention: sql += " AND needs_attention=1"
                order = "julianday(last_updated) DESC,account_key DESC,claim_id DESC"
            elif view == "shipments":
                table, datecol = "sales_shipments", "date_created"
                from .sales_repository import _shipment_stage_sql
                sql = f"SELECT account_key,shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,last_updated,expected_dispatch_date,sla_status,history_json,{_shipment_stage_sql(now or datetime.now(timezone.utc))} FROM {table} WHERE account_key IN ({marks})"
                order = "(SELECT MAX(julianday(o.date_created)) FROM sales_orders o WHERE o.account_key=sales_shipments.account_key AND o.shipment_id=sales_shipments.shipment_id) DESC,account_key DESC,shipment_id DESC"
                if bucket and bucket != "all":
                    if bucket == "pending":
                        sql += f" AND ({_awaiting_merchant_sql(query_now,'sales_shipments')} OR {_shipment_bucket_sql('unknown',query_now,'sales_shipments')})"
                    else:
                        sql += " AND (" + _shipment_bucket_sql(bucket,query_now) + ")"
                        bucket_params.extend(_bucket_params(bucket,query_now))
            else:
                datecol=date_field
                if datecol not in {"date_created","date_closed"}: raise ValueError("invalid date field")
                sql = f"SELECT account_key,order_id,status,date_created,date_closed,date_last_updated,total_amount,currency_id,shipment_id,pack_id,item_rows_json FROM sales_orders WHERE account_key IN ({marks})"
                order = f"julianday({datecol}) DESC,account_key DESC,order_id DESC"
                if needs_attention: sql += " AND status NOT IN ('delivered','cancelled','canceled','returned')"
                if bucket == "pending":
                    qnow=now or datetime.now(timezone.utc)
                    sql += f" AND (EXISTS (SELECT 1 FROM sales_shipments sh WHERE sh.account_key=sales_orders.account_key AND sh.shipment_id=sales_orders.shipment_id AND {_awaiting_merchant_sql(qnow,'sh')}) OR EXISTS (SELECT 1 FROM sales_shipments sh WHERE sh.account_key=sales_orders.account_key AND sh.shipment_id=sales_orders.shipment_id AND {_shipment_bucket_sql('unknown',qnow,'sh')}) OR EXISTS (SELECT 1 FROM json_each(sales_orders.warnings_json) w WHERE w.value='shipment_association_unavailable'))"
            params: list[Any] = [*ids, *bucket_params]
            date_terms=[]
            target=f"date_order.{date_field}" if view=="shipments" else datecol
            if date_from:
                date_terms.append(f"julianday({target})>=julianday(?)")
                params.append(_santiago_boundary(date_from,end=False))
            if date_to:
                date_terms.append(f"julianday({target})<julianday(?)")
                params.append(_santiago_boundary(date_to,end=True))
            if date_terms:
                condition=" AND ".join(date_terms)
                if view=="shipments":
                    sql += " AND EXISTS (SELECT 1 FROM sales_orders date_order WHERE date_order.account_key=sales_shipments.account_key AND date_order.shipment_id=sales_shipments.shipment_id AND "+condition+")"
                else: sql += " AND "+condition
            if statuses:
                sql += " AND status IN (" + ",".join("?" for _ in statuses) + ")"; params.extend(statuses)
            if search:
                if view == "orders": sql += " AND (order_id LIKE ? OR item_rows_json LIKE ?)"; params.extend((f"%{search}%",f"%{search}%"))
                elif view == "aftersales": sql += " AND (claim_id LIKE ? OR projection_json LIKE ?)"; params.extend((f"%{search}%",f"%{search}%"))
                else:
                    sql += " AND (shipment_id LIKE ? OR tracking_number LIKE ? OR EXISTS (SELECT 1 FROM sales_orders so WHERE so.account_key=sales_shipments.account_key AND so.shipment_id=sales_shipments.shipment_id AND (so.order_id LIKE ? OR so.item_rows_json LIKE ? OR so.pack_id LIKE ?)))"
                    params.extend([f"%{search}%"]*5)
            if logistic_type:
                if view == "shipments": sql += " AND logistic_type=?"; params.append(logistic_type)
                elif view == "orders":
                    sql += " AND EXISTS (SELECT 1 FROM sales_shipments sh WHERE sh.account_key=sales_orders.account_key AND sh.shipment_id=sales_orders.shipment_id AND sh.logistic_type=?)"
                    params.append(logistic_type)
            if payment_status and view == "orders": sql += " AND payments_json LIKE ?"; params.append(f"%{payment_status}%")
            if ids:
                total += int(conn.execute(f"SELECT count(*) FROM ({sql})", params).fetchone()[0])
                rows = conn.execute(sql + " ORDER BY " + order + " LIMIT ?", [*params, candidate_limit]).fetchall()
            else:
                rows=[]
            items = []
            for row in rows:
                v = dict(row) if hasattr(row, "keys") else row
                if view == "orders":
                    keys = ("account_key","order_id","status","date_created","date_closed","date_last_updated","total_amount","currency_id","shipment_id","pack_id","item_rows_json")
                    v = v if isinstance(v,dict) else dict(zip(keys,v)); v["item_rows"] = json.loads(v.pop("item_rows_json"))
                    row_id = v["order_id"]
                elif view == "shipments":
                    keys=("account_key","shipment_id","status","substatus","logistic_type","mode","tracking_number","tracking_method","date_created","last_updated","expected_dispatch_date","sla_status","history_json","logistics_stage")
                    v=v if isinstance(v,dict) else dict(zip(keys,v)); v["history"]=json.loads(v.pop("history_json") or "[]"); row_id=v["shipment_id"]
                    v=self._sales_repository._with_shipment_orders(conn,v)
                    v["order_items"]=[{**line,"order_id":order["order_id"]}
                        for oid in v.get("order_ids",())
                        for order in [self._sales_repository.get_order(v["account_key"],oid)] if order
                        for line in order.get("item_rows",()) if isinstance(line,dict)]
                else:
                    keys=("account_key","claim_id","status","date_created","last_updated","needs_attention","projection_json")
                    v=v if isinstance(v,dict) else dict(zip(keys,v)); v.update(json.loads(v.pop("projection_json"))); row_id=v["claim_id"]
                a=acc[v["account_key"]]
                v.update(channel=a["channel"],account_display_name=a["display_name"],row_key=f'{a["channel"]}:{v["account_key"]}:{row_id}')
                items.append(v)
            # Paris persists suborders separately to preserve one canonical order identity.
            # This table is introduced by the Paris sync migration; older databases simply
            # have no Paris projection yet.
            table_exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paris_sales_suborders'").fetchone()
            if paris_ids and table_exists and view in {"orders","shipments"}:
                pcols=self._columns(conn,"paris_sales_suborders")
                category_expr="COALESCE(status_category,'unknown')" if "status_category" in pcols else "'unknown'"
                label_expr="status_label" if "status_label" in pcols else "NULL"
                dispatch_expr="dispatch_date" if "dispatch_date" in pcols else "NULL"
                query_now=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
                pmarks=",".join("?" for _ in paris_ids)
                pwhere=[f"account_key IN ({pmarks})"]; pparams:list[Any]=list(paris_ids)
                if date_from: pwhere.append("julianday(created_at)>=julianday(?)"); pparams.append(_santiago_boundary(date_from,end=False))
                if date_to: pwhere.append("julianday(created_at)<julianday(?)"); pparams.append(_santiago_boundary(date_to,end=True))
                if statuses:
                    status_terms=[f"{category_expr} IN ("+','.join('?' for _ in statuses)+")"]
                    pparams.extend(statuses)
                    for col in ("status_raw","status_label"):
                        if col in pcols:
                            status_terms.append(f"{col} IN ("+','.join('?' for _ in statuses)+")")
                            pparams.extend(statuses)
                    pwhere.append("("+" OR ".join(status_terms)+")")
                if search: pwhere.append("(origin_order_number LIKE ? OR suborder_number LIKE ? OR items_json LIKE ?)"); pparams.extend((f"%{search}%",f"%{search}%",f"%{search}%"))
                if bucket=="pending": pwhere.append(f"{category_expr} IN ('needs_action','unknown')")
                if (view=="orders" and payment_status) or (view in {"orders","shipments"} and date_field=="date_closed"): pwhere.append("1=0")
                if logistic_type: pwhere.append("1=0")
                categories={"awaiting_shipment":("needs_action",),"in_transit":("in_transit",),"completed":("completed","cancelled"),"unknown":("unknown",),"attention":("unknown",)}
                if bucket in categories:
                    values=categories[bucket]
                    pwhere.append(f"{category_expr} IN ("+','.join('?' for _ in values)+")")
                    pparams.extend(values)
                if view=="shipments" and bucket in {"overdue","due_soon"}: pwhere.append("1=0")
                pfilter=" AND ".join(pwhere)
                if view=="orders":
                    grouped_count=conn.execute(f"SELECT count(*) FROM (SELECT account_key,origin_order_number FROM paris_sales_suborders WHERE {pfilter} GROUP BY account_key,origin_order_number)",pparams).fetchone()[0]
                    total+=int(grouped_count)
                    grouped=conn.execute(f"SELECT account_key,origin_order_number FROM paris_sales_suborders WHERE {pfilter} GROUP BY account_key,origin_order_number ORDER BY min(julianday(created_at)) DESC,account_key DESC,origin_order_number DESC LIMIT ?",[*pparams,candidate_limit]).fetchall()
                    selected=[(r[0],r[1]) for r in grouped]
                    if selected:
                        clauses=" OR ".join("(account_key=? AND origin_order_number=?)" for _ in selected)
                        flat=[v for pair in selected for v in pair]
                        subrows=conn.execute(f"SELECT account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,{category_expr},{label_expr},{dispatch_expr},created_at,updated_at,items_json,fetched_at FROM paris_sales_suborders WHERE {clauses} ORDER BY created_at,suborder_number",flat).fetchall()
                    else: subrows=[]
                else:
                    paris_filter=pfilter
                    grouped_count=conn.execute(f"SELECT count(*) FROM paris_sales_suborders WHERE {paris_filter}",pparams).fetchone()[0]
                    total+=int(grouped_count)
                    subrows=conn.execute(f"SELECT account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,{category_expr},{label_expr},{dispatch_expr},created_at,updated_at,items_json,fetched_at FROM paris_sales_suborders WHERE {paris_filter} ORDER BY julianday(created_at) DESC,account_key DESC,origin_order_number DESC,suborder_number DESC LIMIT ?",[*pparams,candidate_limit]).fetchall()
                grouped: dict[tuple[str,str],list[dict[str,Any]]]={}
                for sr in subrows:
                    sk,origin,subid,remote,status_raw,status_map,status_category,status_label,dispatch,created,updated,items_json,fetched=sr
                    if search and search not in str(origin) and search not in str(subid) and search not in str(items_json): continue
                    sub={"suborder_number":subid,"remote_suborder_id":remote,"status":status_category,
                         "status_label":status_label,"dispatch_date":dispatch,
                         "status_raw":status_raw,"date_created":created,"date_updated":updated,
                         "item_rows":self._paris_items(items_json),"fetched_at":fetched}
                    grouped.setdefault((sk,origin),[]).append(sub)
                for (sk,origin),subs in grouped.items():
                    a=acc[sk]
                    if view=="orders":
                        status_values=list(dict.fromkeys(str(s["status"]) for s in subs))
                        line_items=[line for s in subs for line in s["item_rows"] if isinstance(line,dict)]
                        v={"account_key":sk,"order_id":origin,"status":status_values[0] if len(status_values)==1 else "partial",
                           "status_raw":[s["status_raw"] for s in subs],"suborders":subs,
                           "date_created":min((s["date_created"] for s in subs if s["date_created"]),default=None),
                           "date_closed":None,"date_last_updated":max((s["date_updated"] for s in subs if s["date_updated"]),default=None),
                           "total_amount":None,"currency_id":"","shipment_id":None,"pack_id":None,"item_rows":line_items}
                        v.update(channel="paris",account_display_name=a["display_name"],row_key=f"paris:{sk}:{origin}")
                        items.append(v)
                    else:
                        for s in subs:
                            v={"account_key":sk,"shipment_id":s["suborder_number"],"order_id":origin,
                               "status":s["status"],"status_raw":s["status_raw"],"date_created":s["date_created"],
                               "last_updated":s["date_updated"],"dispatch_date":s["dispatch_date"],"expected_dispatch_date":None,"sla_status":"unknown",
                               "item_rows":s["item_rows"],"suborder_number":s["suborder_number"],
                               "order_ids":[origin],"orders":[{"order_id":origin,"date_created":s["date_created"]}]}
                            v.update(channel="paris",account_display_name=a["display_name"],row_key=f"paris:{sk}:{origin}:{s['suborder_number']}")
                            items.append(v)
            def timestamp(value):
                try: return datetime.fromisoformat(str(value).replace("Z","+00:00")).timestamp()
                except (TypeError,ValueError,OverflowError): return float("-inf")
            def sort_key(item):
                value=item.get("last_updated") if view=="aftersales" else item.get(date_field if view=="orders" else "date_created")
                if view=="shipments" and item.get("channel")=="mercado_libre":
                    moments=[timestamp(o.get("date_created")) for o in item.get("orders",[]) if isinstance(o,dict)]
                    return (max(moments,default=float("-inf")),str(item.get("row_key") or ""))
                return (timestamp(value),str(item.get("row_key") or ""))
            items.sort(key=sort_key,reverse=True)
            offset=(page-1)*page_size
            return {"items":items[offset:offset+page_size],"total":total}
        finally: conn.close()

    def summary(self, accounts: Sequence[dict[str, str]], *, now: datetime | None = None) -> dict[str, Any]:
        ids=[a["channel_account_key"] for a in accounts]
        if not ids: return {"pending_orders":0,"platform_counts":{"mercado_libre":0,"paris":0},"overdue_orders":0,"due_soon_orders":0,"unknown_orders":0}
        marks=",".join("?" for _ in ids); conn=self._database.connect()
        try:
            done={"delivered","cancelled","canceled","returned"}; known={"ready_to_ship","handling","shipped","in_transit","out_for_delivery","delayed",*done}
            counts={"mercado_libre":0,"paris":0}; pending=unknown=0
            # Database aggregates count identities directly; no full-order read for badges.
            if any(a["channel"]=="mercado_libre" for a in accounts):
                ml_ids=[a["channel_account_key"] for a in accounts if a["channel"]=="mercado_libre"]
                mlmarks=",".join("?" for _ in ml_ids)
                qnow=(now or datetime.now(timezone.utc))
                awaiting=_awaiting_merchant_sql(qnow,"sh")
                unknown_condition=_shipment_bucket_sql("unknown",qnow,"sh")
                row=conn.execute(f"SELECT count(*) FILTER (WHERE EXISTS (SELECT 1 FROM sales_shipments sh WHERE sh.account_key=o.account_key AND sh.shipment_id=o.shipment_id AND ({awaiting} OR {unknown_condition})) OR EXISTS (SELECT 1 FROM json_each(o.warnings_json) w WHERE w.value='shipment_association_unavailable')),count(*) FILTER (WHERE EXISTS (SELECT 1 FROM sales_shipments sh WHERE sh.account_key=o.account_key AND sh.shipment_id=o.shipment_id AND {unknown_condition}) OR EXISTS (SELECT 1 FROM json_each(o.warnings_json) w WHERE w.value='shipment_association_unavailable')) FROM sales_orders o WHERE account_key IN ({mlmarks})",ml_ids).fetchone()
                counts["mercado_libre"]=int(row[0]); pending+=int(row[0]); unknown+=int(row[1])
            paris_ids=[a["channel_account_key"] for a in accounts if a["channel"]=="paris"]
            paris_has_deadlines=False
            if paris_ids and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paris_sales_suborders'").fetchone():
                pm=",".join("?" for _ in paris_ids)
                pcols=self._columns(conn,"paris_sales_suborders")
                category="COALESCE(status_category,'unknown')" if "status_category" in pcols else "'unknown'"
                paris=conn.execute(f"WITH per_order AS (SELECT account_key,origin_order_number,max(CASE WHEN {category} IN ('needs_action','unknown') THEN 1 ELSE 0 END) AS pending,max(CASE WHEN {category}='unknown' THEN 1 ELSE 0 END) AS unknown FROM paris_sales_suborders WHERE account_key IN ({pm}) GROUP BY account_key,origin_order_number) SELECT coalesce(sum(pending),0),coalesce(sum(unknown),0) FROM per_order",paris_ids).fetchone()
                counts["paris"]=int(paris[0]); pending+=int(paris[0]); unknown+=int(paris[1])
                paris_has_deadlines=False
                paris_overdue=paris_due_soon=None
            ml_ids=[a["channel_account_key"] for a in accounts if a["channel"]=="mercado_libre"]
            if ml_ids:
                mlmarks=",".join("?" for _ in ml_ids)
                overdue=conn.execute(f"SELECT count(*) FROM (SELECT o.account_key,o.order_id FROM sales_orders o JOIN sales_shipments sh ON sh.account_key=o.account_key AND sh.shipment_id=o.shipment_id WHERE o.account_key IN ({mlmarks}) AND sh.sla_status='overdue' AND lower(sh.status) IN ('ready_to_ship','handling') GROUP BY o.account_key,o.order_id)",ml_ids).fetchone()[0]
                soon=conn.execute(f"SELECT count(*) FROM (SELECT o.account_key,o.order_id FROM sales_orders o JOIN sales_shipments sh ON sh.account_key=o.account_key AND sh.shipment_id=o.shipment_id WHERE o.account_key IN ({mlmarks}) AND sh.sla_status='due_soon' AND lower(sh.status) IN ('ready_to_ship','handling') GROUP BY o.account_key,o.order_id)",ml_ids).fetchone()[0]
            else: overdue=soon=0
            paris_has_no_deadline=bool(paris_ids) and not paris_has_deadlines
            return {"pending_orders":pending,"platform_counts":counts,
                    "overdue_orders":None if paris_has_no_deadline else int(overdue),
                    "due_soon_orders":None if paris_has_no_deadline else int(soon),"unknown_orders":unknown}
        finally: conn.close()

    def order_detail(self, account_key: str, order_id: str) -> dict[str, Any] | None:
        conn=self._database.connect()
        try:
            row=conn.execute("SELECT order_id,status,date_created,date_closed,date_last_updated,total_amount,paid_amount,currency_id,shipment_id,pack_id,item_rows_json,payments_json FROM sales_orders WHERE account_key=? AND order_id=?",(account_key,order_id)).fetchone()
            if row is None:
                exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paris_sales_suborders'").fetchone()
                if not exists: return None
                pcols=self._columns(conn,"paris_sales_suborders")
                category="status_category" if "status_category" in pcols else "'unknown'"
                label="status_label" if "status_label" in pcols else "NULL"
                dispatch="COALESCE(effective_dispatch_date,dispatch_date)" if "effective_dispatch_date" in pcols and "dispatch_date" in pcols else "NULL"
                subs=conn.execute(f"SELECT suborder_number,remote_suborder_id,status_raw,status_mapping,{category},{label},{dispatch},created_at,updated_at,items_json,fetched_at FROM paris_sales_suborders WHERE account_key=? AND origin_order_number=? ORDER BY created_at,suborder_number",(account_key,order_id)).fetchall()
                if not subs: return None
                suborders=[]; item_rows=[]
                for sub in subs:
                    sn,remote,raw,mapping,cat,status_label,dispatch_date,created,updated,items_json,fetched=sub
                    lines=self._paris_items(items_json)
                    item_rows.extend(line for line in lines if isinstance(line,dict))
                    suborders.append({"suborder_number":sn,"remote_suborder_id":remote,"status":cat,"status_label":status_label,"dispatch_date":dispatch_date,"status_raw":raw,"date_created":created,"date_updated":updated,"item_rows":lines,"fetched_at":fetched})
                statuses=list(dict.fromkeys(str(sub["status"]) for sub in suborders))
                order={"order_id":order_id,"status":statuses[0] if len(statuses)==1 else "partial","date_created":min((s["date_created"] for s in suborders if s["date_created"]),default=None),"date_closed":None,"date_last_updated":max((s["date_updated"] for s in suborders if s["date_updated"]),default=None),"total_amount":None,"paid_amount":None,"currency_id":"","shipment_id":None,"pack_id":None,"item_rows":item_rows,"payments":[],"suborders":suborders,"status_raw":[s["status_raw"] for s in suborders]}
                pictures=[{"item_id":i.get("item_id"),"variation_id":i.get("variation_id"),"url":i.get("picture_url")} for i in item_rows if i.get("picture_url")]
                return {"order":order,"shipment":{"status":"unknown","suborders":suborders},"pictures":pictures}
            keys=("order_id","status","date_created","date_closed","date_last_updated","total_amount","paid_amount","currency_id","shipment_id","pack_id","item_rows_json","payments_json")
            order=dict(zip(keys,row)); order["item_rows"]=json.loads(order.pop("item_rows_json")); order["payments"]=json.loads(order.pop("payments_json"))
            ship=conn.execute("SELECT shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,last_updated,expected_dispatch_date,sla_status,history_json FROM sales_shipments WHERE account_key=? AND shipment_id=?",(account_key,order.get("shipment_id"))).fetchone() if order.get("shipment_id") else None
            shipment=None
            if ship:
                sk=("shipment_id","status","substatus","logistic_type","mode","tracking_number","tracking_method","date_created","last_updated","expected_dispatch_date","sla_status","history_json")
                shipment=dict(zip(sk,ship)); shipment["history"]=json.loads(shipment.pop("history_json"))
            pictures=[{"item_id":i.get("item_id"),"variation_id":i.get("variation_id"),"url":i.get("picture_url")} for i in order["item_rows"] if i.get("picture_url")]
            return {"order":order,"shipment":shipment,"pictures":pictures}
        finally: conn.close()
