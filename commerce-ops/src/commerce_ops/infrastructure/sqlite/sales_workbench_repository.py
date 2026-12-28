"""Cross-account local projections for the Sales workbench."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from commerce_ops.application.sales.paris_status import PARIS_STATUS_CATEGORIES
from commerce_ops.application.sales.paris_dates import paris_dispatch_status, paris_order_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from .sales_repository import _bucket_params, _santiago_boundary, _shipment_bucket_sql, _awaiting_merchant_sql
from .sales_repository import SQLiteSalesRepository


class SQLiteSalesWorkbenchRepository:
    def __init__(self, database: SQLiteDatabase) -> None:
        self._database = database
        self._sales_repository = SQLiteSalesRepository(database)

    def has_paris_suborders(self, account_key: str, suborder_numbers: Sequence[str]) -> bool:
        conn = self._database.connect()
        try:
            columns = self._columns(conn, "paris_sales_suborders")
            category_sql = self._paris_category_sql(columns)
            rows = conn.execute(
                f"SELECT suborder_number,{category_sql},remote_suborder_id FROM paris_sales_suborders WHERE account_key=? AND suborder_number IN (" +
                ",".join("?" for _ in suborder_numbers) + ")", [account_key, *suborder_numbers]).fetchall()
            if len(rows) != len(suborder_numbers) or {row[0] for row in rows} != set(suborder_numbers):
                return False
            return all(row[1] == "needs_action" and isinstance(row[2], str) and row[2] for row in rows)
        finally:
            conn.close()

    @staticmethod
    def _columns(conn: object, table: str) -> set[str]:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    @staticmethod
    def _paris_category_sql(columns: set[str]) -> str:
        fallback = "COALESCE(status_category,'unknown')" if "status_category" in columns else "'unknown'"
        if not {"status_mapping", "status_label"}.issubset(columns):
            return fallback
        # Only compile trusted source constants, never request or stored strings.
        cases = " ".join(f"WHEN '{name}' THEN '{category}'" for name, category in PARIS_STATUS_CATEGORIES.items())
        return f"(CASE WHEN status_mapping='legacy_v1' THEN CASE status_label {cases} ELSE {fallback} END ELSE {fallback} END)"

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
        conn.create_function("paris_order_datetime", 1, paris_order_datetime, deterministic=True)
        try:
            if date_field not in {"date_created","date_closed"}: raise ValueError("invalid date field")
            acc = {a["channel_account_key"]: a for a in accounts}
            paris_ids = [k for k, a in acc.items() if a["channel"] == "paris"]
            ids = [k for k, a in acc.items() if a["channel"] == "mercado_libre"]
            def timestamp(value):
                try: return datetime.fromisoformat(str(value).replace("Z","+00:00")).timestamp()
                except (TypeError,ValueError,OverflowError): return float("-inf")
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
                # Rank both channels before expanding any ML order lines or pictures.
                conn.create_function("order_time", 1, timestamp)
                sql = f"SELECT account_key,shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,last_updated,expected_dispatch_date,sla_status,history_json,{_shipment_stage_sql(now or datetime.now(timezone.utc))} FROM {table} WHERE account_key IN ({marks})"
                order = "_order_time DESC,account_key DESC,shipment_id DESC"
                if bucket and bucket != "all":
                    if bucket == "pending":
                        sql += f" AND {_awaiting_merchant_sql(query_now,'sales_shipments')}"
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
                    sql += f" AND EXISTS (SELECT 1 FROM sales_shipments sh WHERE sh.account_key=sales_orders.account_key AND sh.shipment_id=sales_orders.shipment_id AND {_awaiting_merchant_sql(qnow,'sh')})"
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
                if view == "shipments":
                    # No per-shipment correlated scan of sales_orders. Keep rank
                    # calculation out of the count and scoped to authorized accounts.
                    sql = (
                        f"SELECT filtered.*, ranked._order_time FROM ({sql}) filtered "
                        "LEFT JOIN (SELECT account_key,shipment_id,MAX(order_time(date_created)) AS _order_time "
                        f"FROM sales_orders WHERE account_key IN ({marks}) GROUP BY account_key,shipment_id) ranked "
                        "USING(account_key,shipment_id)"
                    )
                    params.extend(ids)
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
                    keys=("account_key","shipment_id","status","substatus","logistic_type","mode","tracking_number","tracking_method","date_created","last_updated","expected_dispatch_date","sla_status","history_json","logistics_stage","_order_time")
                    v=v if isinstance(v,dict) else dict(zip(keys,v)); v["history"]=json.loads(v.pop("history_json") or "[]"); row_id=v["shipment_id"]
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
                category_expr=self._paris_category_sql(pcols)
                label_expr="status_label" if "status_label" in pcols else "NULL"
                dispatch_expr="dispatch_date" if "dispatch_date" in pcols else "NULL"
                query_now=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
                conn.create_function("paris_dispatch_status",1,lambda value: paris_dispatch_status(value,now=query_now),deterministic=True)
                dispatch_status_expr=f"paris_dispatch_status({dispatch_expr})"
                pmarks=",".join("?" for _ in paris_ids)
                pwhere=[f"account_key IN ({pmarks})"]; pparams:list[Any]=list(paris_ids)
                if date_from: pwhere.append("julianday(paris_order_datetime(created_at))>=julianday(?)"); pparams.append(_santiago_boundary(date_from,end=False))
                if date_to: pwhere.append("julianday(paris_order_datetime(created_at))<julianday(?)"); pparams.append(_santiago_boundary(date_to,end=True))
                if statuses:
                    status_terms=[f"{category_expr} IN ("+','.join('?' for _ in statuses)+")"]
                    pparams.extend(statuses)
                    for col in ("status_raw","status_label"):
                        if col in pcols:
                            status_terms.append(f"{col} IN ("+','.join('?' for _ in statuses)+")")
                            pparams.extend(statuses)
                    pwhere.append("("+" OR ".join(status_terms)+")")
                if search: pwhere.append("(origin_order_number LIKE ? OR suborder_number LIKE ? OR items_json LIKE ?)"); pparams.extend((f"%{search}%",f"%{search}%",f"%{search}%"))
                if bucket=="pending": pwhere.append(f"{category_expr}='needs_action'")
                if (view=="orders" and payment_status) or (view in {"orders","shipments"} and date_field=="date_closed"): pwhere.append("1=0")
                if logistic_type: pwhere.append("1=0")
                categories={"awaiting_shipment":("needs_action",),"in_transit":("in_transit",),"completed":("completed","cancelled"),"unknown":("unknown",),"attention":("unknown",)}
                if bucket in categories:
                    values=categories[bucket]
                    pwhere.append(f"{category_expr} IN ("+','.join('?' for _ in values)+")")
                    pparams.extend(values)
                if bucket in {"overdue","due_soon"}:
                    pwhere.append(f"{category_expr}='needs_action' AND {dispatch_status_expr}=?")
                    pparams.append(bucket)
                pfilter=" AND ".join(pwhere)
                if view=="orders":
                    grouped_count=conn.execute(f"SELECT count(*) FROM (SELECT account_key,origin_order_number FROM paris_sales_suborders WHERE {pfilter} GROUP BY account_key,origin_order_number)",pparams).fetchone()[0]
                    total+=int(grouped_count)
                    grouped=conn.execute(f"SELECT account_key,origin_order_number FROM paris_sales_suborders WHERE {pfilter} GROUP BY account_key,origin_order_number ORDER BY min(julianday(paris_order_datetime(created_at))) DESC,account_key DESC,origin_order_number DESC LIMIT ?",[*pparams,candidate_limit]).fetchall()
                    selected=[(r[0],r[1]) for r in grouped]
                    if selected:
                        clauses=" OR ".join("(account_key=? AND origin_order_number=?)" for _ in selected)
                        flat=[v for pair in selected for v in pair]
                        subrows=conn.execute(f"SELECT account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,{category_expr},{label_expr},{dispatch_expr},paris_order_datetime(created_at),updated_at,items_json,fetched_at FROM paris_sales_suborders WHERE {clauses} ORDER BY paris_order_datetime(created_at),suborder_number",flat).fetchall()
                    else: subrows=[]
                else:
                    paris_filter=pfilter
                    grouped_count=conn.execute(f"SELECT count(*) FROM paris_sales_suborders WHERE {paris_filter}",pparams).fetchone()[0]
                    total+=int(grouped_count)
                    subrows=conn.execute(f"SELECT account_key,origin_order_number,suborder_number,remote_suborder_id,status_raw,status_mapping,{category_expr},{label_expr},{dispatch_expr},paris_order_datetime(created_at),updated_at,items_json,fetched_at FROM paris_sales_suborders WHERE {paris_filter} ORDER BY julianday(paris_order_datetime(created_at)) DESC,account_key DESC,origin_order_number DESC,suborder_number DESC LIMIT ?",[*pparams,candidate_limit]).fetchall()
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
                               "last_updated":s["date_updated"],"dispatch_date":s["dispatch_date"],"expected_dispatch_date":None,
                               "sla_status":paris_dispatch_status(s["dispatch_date"],now=query_now) if s["status"]=="needs_action" else "unknown",
                               "item_rows":s["item_rows"],"suborder_number":s["suborder_number"],
                               "order_ids":[origin],"orders":[{"order_id":origin,"date_created":s["date_created"]}]}
                            v.update(channel="paris",account_display_name=a["display_name"],row_key=f"paris:{sk}:{origin}:{s['suborder_number']}")
                            items.append(v)
            def sort_key(item):
                value=item.get("last_updated") if view=="aftersales" else item.get(date_field if view=="orders" else "date_created")
                if view=="shipments" and item.get("channel")=="mercado_libre":
                    moment = item["_order_time"]
                    return (moment if moment is not None else float("-inf"), str(item["row_key"]))
                return (timestamp(value),str(item.get("row_key") or ""))
            items.sort(key=sort_key,reverse=True)
            offset=(page-1)*page_size
            selected = items[offset:offset+page_size]
            if view == "shipments":
                ml_page = [item for item in selected if item["channel"] == "mercado_libre"]
                self._sales_repository._hydrate_shipments(conn, ml_page)
                for shipment in ml_page:
                    del shipment["_order_time"]
                    # Preserve the order_items contract without reopening each order.
                    shipment["order_items"] = [
                        {k: value for k, value in line.items() if k != "inventory_item"}
                        for line in shipment["item_rows"]
                    ]
            return {"items":selected,"total":total}
        finally: conn.close()

    def summary(self, accounts: Sequence[dict[str, str]], *, now: datetime | None = None) -> dict[str, Any]:
        """Count the same fulfillment units as the picking list, not order lines."""
        ml_ids=[a["channel_account_key"] for a in accounts if a["channel"]=="mercado_libre"]
        paris_ids=[a["channel_account_key"] for a in accounts if a["channel"]=="paris"]
        counts={"mercado_libre":0,"paris":0}; unknown=overdue=soon=0
        qnow=now or datetime.now(timezone.utc)
        conn=self._database.connect()
        try:
            if ml_ids:
                marks=",".join("?" for _ in ml_ids)
                awaiting=_awaiting_merchant_sql(qnow,"sh")
                unidentified=_shipment_bucket_sql("unknown",qnow,"sh")
                late=_shipment_bucket_sql("overdue",qnow,"sh")
                upcoming=_shipment_bucket_sql("due_soon",qnow,"sh")
                row=conn.execute(f"SELECT count(*) FILTER (WHERE {awaiting}),count(*) FILTER (WHERE {unidentified}),count(*) FILTER (WHERE {late}),count(*) FILTER (WHERE {upcoming}) FROM sales_shipments sh WHERE sh.account_key IN ({marks})",[*_bucket_params("overdue",qnow),*_bucket_params("due_soon",qnow),*ml_ids]).fetchone()
                counts["mercado_libre"],unknown,overdue,soon=map(int,row)
                # Missing shipment links need investigation, never count as ready to fulfill.
                unknown+=int(conn.execute(f"SELECT count(*) FROM sales_orders o WHERE o.account_key IN ({marks}) AND NOT EXISTS (SELECT 1 FROM sales_shipments sh WHERE sh.account_key=o.account_key AND sh.shipment_id=o.shipment_id) AND EXISTS (SELECT 1 FROM json_each(o.warnings_json) w WHERE w.value='shipment_association_unavailable')",ml_ids).fetchone()[0])
            if paris_ids:
                marks=",".join("?" for _ in paris_ids)
                pcols=self._columns(conn,"paris_sales_suborders")
                category=self._paris_category_sql(pcols)
                dispatch="dispatch_date" if "dispatch_date" in pcols else "NULL"
                conn.create_function("paris_dispatch_status",1,lambda value: paris_dispatch_status(value,now=qnow),deterministic=True)
                status=f"paris_dispatch_status({dispatch})"
                row=conn.execute(f"SELECT count(*) FILTER (WHERE {category}='needs_action'),count(*) FILTER (WHERE {category}='unknown'),count(*) FILTER (WHERE {category}='needs_action' AND {status}='overdue'),count(*) FILTER (WHERE {category}='needs_action' AND {status}='due_soon') FROM paris_sales_suborders WHERE account_key IN ({marks})",paris_ids).fetchone()
                counts["paris"]=int(row[0]);unknown+=int(row[1]);overdue+=int(row[2]);soon+=int(row[3])
            return {"pending_orders":sum(counts.values()),"platform_counts":counts,
                    "overdue_orders":overdue if ml_ids or paris_ids else None,
                    "due_soon_orders":soon if ml_ids or paris_ids else None,"unknown_orders":unknown,
                    "deadline_scope":"all" if ml_ids and paris_ids else "mercado_libre" if ml_ids else "paris" if paris_ids else "none"}
        finally: conn.close()

    def order_detail(self, account_key: str, order_id: str) -> dict[str, Any] | None:
        conn=self._database.connect()
        conn.create_function("paris_order_datetime", 1, paris_order_datetime, deterministic=True)
        try:
            row=conn.execute("SELECT order_id,status,date_created,date_closed,date_last_updated,total_amount,paid_amount,currency_id,shipment_id,pack_id,item_rows_json,payments_json FROM sales_orders WHERE account_key=? AND order_id=?",(account_key,order_id)).fetchone()
            if row is None:
                exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paris_sales_suborders'").fetchone()
                if not exists: return None
                pcols=self._columns(conn,"paris_sales_suborders")
                category=self._paris_category_sql(pcols)
                label="status_label" if "status_label" in pcols else "NULL"
                dispatch="COALESCE(effective_dispatch_date,dispatch_date)" if "effective_dispatch_date" in pcols and "dispatch_date" in pcols else "NULL"
                subs=conn.execute(f"SELECT suborder_number,remote_suborder_id,status_raw,status_mapping,{category},{label},{dispatch},paris_order_datetime(created_at),updated_at,items_json,fetched_at FROM paris_sales_suborders WHERE account_key=? AND origin_order_number=? ORDER BY paris_order_datetime(created_at),suborder_number",(account_key,order_id)).fetchall()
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

    def paris_performance_skus(self, account_key, listing_keys):
        from .channel_repository import SQLiteObservedSnapshotRepository
        snapshots = SQLiteObservedSnapshotRepository(self._database).get_many(account_key, sorted(listing_keys))
        result = {}
        for link, snapshot in snapshots.items():
            if not snapshot or snapshot.channel.value != "paris" or snapshot.channel_account_key != account_key:
                continue
            values = snapshot.values or {}
            parent = snapshot.external_listing_id
            if not parent or values.get("paris.product.external_id") != parent:
                continue
            count = values.get("paris.variant.count")
            if type(count) is not int or not 1 <= count <= 100:
                continue
            for index in range(count):
                prefix = f"paris.variant.{index}."
                variant, seller, official = (values.get(prefix + field) for field in
                                             ("external_id", "seller_sku", "official_sku"))
                if all(isinstance(x, str) and x.strip() for x in (variant, seller, official)):
                    identity = (link, parent, variant, seller)
                    result[identity] = None if identity in result else official
        return result

    def catalog_refunds(self, key, ids):
        conn = self._database.connect()
        try:
            return {str(r[0]) for r in conn.execute("""
                SELECT order_id FROM sales_orders WHERE account_key=?
                AND order_id IN (SELECT value FROM json_each(?))
                AND (lower(status)='partially_refunded' OR EXISTS(
                    SELECT 1 FROM json_each(payments_json) p
                    WHERE lower(json_extract(p.value,'$.status'))='refunded'))""",
                (key,json.dumps(sorted(ids))))}
        finally:
            conn.close()

    def stock_readbacks(self, keys):
        conn = self._database.connect()
        try:
            return {(a,i,v):(t,q,status,reason) for a,i,v,t,q,status,reason in conn.execute(
                "SELECT shop,item,variant,observed,quantity,status,reason FROM stock_readback "
                "WHERE shop IN (SELECT value FROM json_each(?))", (json.dumps(sorted(keys)),))}
        finally:
            conn.close()

    def catalog_stock_snapshots(self, keys):
        conn = self._database.connect()
        try:
            rows = conn.execute("""
                SELECT l.channel_account_key,l.listing_key,l.external_listing_id,
                       s.observed_at,l.created_at,s.values_json
                FROM channel_listings l LEFT JOIN channel_observed_snapshots s
                  USING(channel_account_key,listing_key,channel,external_listing_id)
                WHERE l.channel_account_key IN (SELECT value FROM json_each(?))
                  AND l.channel='mercado_libre' AND l.lifecycle_status='active'
                  AND l.external_listing_id LIKE 'MLC%'
            """, (json.dumps(sorted(keys)),))
            return {(a,k,i):(t,c,json.loads(v or '{}')) for a,k,i,t,c,v in rows}
        finally:
            conn.close()

    def catalog_members(self, keys, as_of):

        """Project only the fields required for authorized store sales attribution."""
        conn = self._database.connect()
        try:
            return [dict(row) for row in conn.execute("""
            WITH allowed AS (SELECT value FROM json_each(?)),
            versions AS (
              SELECT channel_account_key, listing_key, member_key, target_product_key,
                     target_internal_sku, effective_at FROM existing_listing_binding_versions
              UNION ALL
              SELECT channel_account_key, listing_key, member_key, target_product_key,
                     target_internal_sku, effective_at FROM existing_listing_binding_batch_versions
            ), latest AS (
              SELECT *,row_number() OVER (PARTITION BY channel_account_key,listing_key,member_key
                                          ORDER BY effective_at DESC) AS seq
              FROM versions WHERE effective_at<=?
            )
            SELECT l.channel_account_key AS account,l.listing_key AS link,
                   l.external_listing_id AS item,coalesce(b.target_product_key,l.product_key) AS product,
                   coalesce(b.target_internal_sku,m.internal_sku) AS sku,
                   coalesce(nullif(m.seller_sku,''),m.internal_sku) AS seller,m.external_variant_id AS variation
            FROM channel_listings l JOIN channel_listing_members m USING(channel_account_key,listing_key)
            LEFT JOIN latest b ON b.channel_account_key=l.channel_account_key AND b.listing_key=l.listing_key
                AND b.member_key=m.member_key AND b.seq=1
            WHERE l.channel_account_key IN allowed AND l.external_listing_id IS NOT NULL
            UNION ALL
            SELECT a.channel_account_key,'external:'||a.association_id,a.external_listing_id,a.product_key,
                   json_extract(j.value,'$.internal_sku'),NULL,json_extract(j.value,'$.external_variation_id')
            FROM external_listing_associations a,json_each(a.mapping_json) j
            WHERE a.channel_account_key IN allowed
            """, (json.dumps(sorted(keys)), as_of))]
        finally:
            conn.close()

    def performance_returns(self, key, order_ids):
        conn = self._database.connect()
        try:
            records = conn.execute("""
                SELECT fetch_status,projection_json FROM sales_aftersales_cases c
                WHERE account_key=? AND EXISTS (
                  SELECT 1 FROM json_each(c.projection_json,'$.order_ids') ids
                  WHERE ids.value IN (SELECT value FROM json_each(?)))""",
                (key, json.dumps(sorted(order_ids)))).fetchall()
            return [dict(json.loads(payload), _partial=status != "complete") for status, payload in records]
        finally:
            conn.close()

    def performance_orders(self, accounts, listings, start, end):
        """Read just the matching order lines in a single local snapshot."""
        conn = self._database.connect()
        try:
            conn.create_function("paris_order_datetime", 1, paris_order_datetime, deterministic=True)
            conn.execute("BEGIN")
            result = []
            for account in accounts:
                key = account["channel_account_key"]
                paris = account["channel"] == "paris"
                fields = ("sku", "seller") if paris else ("item",)
                ids = {l[f] for l in listings if l["account"] == key for f in fields if l[f]}
                if not ids:
                    continue
                params = (key, _santiago_boundary(start.isoformat(), end=False),
                          _santiago_boundary(end.isoformat(), end=True), json.dumps(sorted(ids)))
                if paris:
                    official = {l["official_sku"] for l in listings if l["account"] == key and l.get("official_sku")}
                    params += (json.dumps(sorted(official)),)
                    status = self._paris_category_sql(self._columns(conn, "paris_sales_suborders"))
                    if {"status_mapping", "status_label"}.issubset(self._columns(conn, "paris_sales_suborders")):
                        status = f"CASE WHEN status_mapping='legacy_v1' AND status_label='returned_to_seller' THEN 'returned_to_seller' ELSE {status} END"
                    sql = f"""SELECT origin_order_number,{status},paris_order_datetime(created_at),items_json,suborder_number
                         FROM paris_sales_suborders WHERE account_key=?
                         AND julianday(paris_order_datetime(created_at))>=julianday(?)
                         AND julianday(paris_order_datetime(created_at))<julianday(?)
                         AND EXISTS (SELECT 1 FROM json_each(items_json) j WHERE
                         coalesce(json_extract(j.value,'$.seller_sku'),json_extract(j.value,'$.sku'))
                         IN (SELECT value FROM json_each(?))
                         OR json_extract(j.value,'$.product_sku') IN (SELECT value FROM json_each(?)))"""
                    for oid, state, moment, lines, sub in conn.execute(sql, params):
                        part = dict(sub=sub,status=state, date_created=moment, item_rows=self._paris_items(lines))
                        result.append(dict(account_key=key, channel="paris", order_id=oid, suborders=[part]))
                else:
                    sql = """SELECT order_id,status,date_created,currency_id,item_rows_json,
                         CASE WHEN status IN ('cancelled','canceled') THEN (
                           SELECT json_extract(s.payload_json,'$.resource.cancel_detail')
                           FROM sales_resource_observations obs JOIN sales_resource_snapshots s
                             ON s.account_key=obs.account_key AND s.resource_kind=obs.resource_kind
                             AND s.resource_id=obs.resource_id AND s.version=obs.snapshot_version
                           WHERE obs.account_key=o.account_key AND obs.resource_kind='order'
                             AND obs.resource_id=o.order_id AND (s.source='orders_search' OR (s.source='order_detail' AND s.is_complete=1))
                             AND json_type(s.payload_json,'$.resource.cancel_detail')='object'
                             AND (o.date_last_updated IS NULL OR s.upstream_updated_at>=o.date_last_updated)
                           ORDER BY s.upstream_updated_at DESC, obs.observation_id DESC LIMIT 1) END,
                         (SELECT sh.status FROM sales_shipments sh
                          WHERE sh.account_key=o.account_key AND sh.shipment_id=o.shipment_id)
                         FROM sales_orders o WHERE account_key=? AND julianday(date_created)>=julianday(?)
                         AND julianday(date_created)<julianday(?) AND EXISTS (
                         SELECT 1 FROM json_each(item_rows_json) j WHERE json_extract(j.value,'$.item_id')
                         IN (SELECT value FROM json_each(?)))"""
                    for oid, state, moment, currency, lines, detail, shipping in conn.execute(sql, params):
                        raw = json.loads(detail) if isinstance(detail, str) and detail.startswith("{") else {}
                        cancel = {f:raw[f] for f in ("group","code","requested_by")
                                  if isinstance(raw.get(f), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw[f])}
                        result.append(dict(account_key=key, channel="mercado_libre", order_id=oid,
                                           status=state, date_created=moment, currency_id=currency,
                                           cancel_detail=cancel, shipment_status=shipping,
                                           item_rows=json.loads(lines)))
            return result
        finally:
            conn.close()
