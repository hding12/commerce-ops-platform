"""SQLite persistence for manual finance synchronization and immutable snapshots."""
from __future__ import annotations
import hashlib, json, sqlite3, uuid
from datetime import datetime, timedelta
from typing import Any
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase

class SQLiteFinanceRepository:
    def __init__(self, database: SQLiteDatabase): self._database=database
    @staticmethod
    def _json(x): return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)
    @staticmethod
    def _gate(g,c,conn):
        fn=getattr(g,"require_write_allowed_in_transaction",None) or getattr(g,"require_write_allowed",None)
        if not callable(fn): raise InvalidArgumentError("Finance write gate is invalid")
        try: fn(c,"finance.sync",conn)
        except TypeError: fn(c,"finance.sync")
    @staticmethod
    def _job(r):
        d=dict(r); d["account_keys"]=json.loads(d.pop("account_keys_json")); d["months"]=json.loads(d.pop("months_json")); return d
    def create_job(self,*,context,account_keys,period,months,idempotency_key,now,write_gate):
        keys=sorted(set(account_keys)); fp=hashlib.sha256(self._json([keys,period,months]).encode()).hexdigest(); stamp=now.isoformat(); jid=str(uuid.uuid4()); lease=(now+timedelta(minutes=30)).isoformat(); conn=self._database.connect()
        try:
            with self._database.transaction(conn):
                self._gate(write_gate,context,conn)
                prior=conn.execute("SELECT * FROM finance_sync_jobs WHERE actor=? AND idempotency_key=?",(context.actor,idempotency_key)).fetchone()
                if prior:
                    if prior["request_fingerprint"]!=fp: raise ConflictError("Idempotency key conflicts")
                    return self._job(prior)
                active=conn.execute("SELECT * FROM finance_sync_jobs WHERE status IN ('queued','running') AND lease_until>? ORDER BY created_at DESC LIMIT 1",(stamp,)).fetchone()
                if active: raise ConflictError("Finance sync already active")
                stale=conn.execute("SELECT job_id FROM finance_sync_jobs WHERE status IN ('queued','running') AND lease_until<=?",(stamp,)).fetchall()
                for old in stale:
                    conn.execute("UPDATE finance_sync_jobs SET status='interrupted',updated_at=?,last_error_code='lease_expired' WHERE job_id=?",(stamp,old[0]))
                    conn.execute("INSERT INTO finance_audit VALUES(?,?,?,?,?,?,?)",(stamp,context.actor,"finance.sync.interrupted",old[0],None,None,'{}'))
                conn.execute("INSERT INTO finance_sync_jobs VALUES(?,?,?,?,'queued',0,?,?,?,?,?,?,?,?)",(jid,period,self._json(keys),self._json(months),len(keys)*len(months),None,lease,fp,context.actor,idempotency_key,stamp,stamp))
                row=conn.execute("SELECT * FROM finance_sync_jobs WHERE job_id=?",(jid,)).fetchone()
                conn.execute("INSERT INTO finance_audit VALUES(?,?,?,?,?,?,?)",(stamp,context.actor,"finance.sync.queued",jid,None,None,"{}")); return self._job(row)
        finally: conn.close()
    def claim_job(self,*,context,job_id,now,write_gate):
        c=self._database.connect()
        try:
            with self._database.transaction(c):
                self._gate(write_gate,context,c); cur=c.execute("UPDATE finance_sync_jobs SET status='running',updated_at=?,lease_until=? WHERE job_id=? AND status='queued'",(now.isoformat(),(now+timedelta(minutes=30)).isoformat(),job_id)); return cur.rowcount==1
        finally:c.close()
    def progress_job(self,*,context,job_id,completed_months,now,write_gate):
        c=self._database.connect()
        try:
            with self._database.transaction(c):
                self._gate(write_gate,context,c)
                cur=c.execute("UPDATE finance_sync_jobs SET completed_months=?,updated_at=?,lease_until=? WHERE job_id=? AND status='running' AND completed_months<=? AND total_months>=?",(completed_months,now.isoformat(),(now+timedelta(minutes=30)).isoformat(),job_id,completed_months,completed_months))
            if cur.rowcount!=1: raise ConflictError("Finance job progress changed")
        finally:c.close()
    def finish_job(self,*,context,job_id,status,last_error_code,now,write_gate):
        c=self._database.connect()
        try:
            with self._database.transaction(c): self._gate(write_gate,context,c); c.execute("UPDATE finance_sync_jobs SET status=?,last_error_code=?,updated_at=?,lease_until=? WHERE job_id=? AND status='running'",(status,last_error_code,now.isoformat(),now.isoformat(),job_id)); row=c.execute("SELECT * FROM finance_sync_jobs WHERE job_id=?",(job_id,)).fetchone(); return None if row is None else self._job(row)
        finally:c.close()
    def get_job(self,job_id):
        c=self._database.connect()
        try:r=c.execute("SELECT * FROM finance_sync_jobs WHERE job_id=?",(job_id,)).fetchone(); return None if r is None else self._job(r)
        finally:c.close()
    def latest_job(self,account_keys,period):
        c=self._database.connect()
        try:
            for r in c.execute("SELECT * FROM finance_sync_jobs WHERE period=? ORDER BY created_at DESC",(period,)).fetchall():
                d=self._job(r)
                if sorted(account_keys)==d["account_keys"]: return d
            return None
        finally:c.close()
    def save_month(self,*,context,job_id,account_key,month,payload,now,write_gate):
        raw=self._json(payload); fp=hashlib.sha256(raw.encode()).hexdigest(); sid=str(uuid.uuid4()); complete=bool(payload.get("complete")); stamp=now.isoformat(); c=self._database.connect()
        try:
            with self._database.transaction(c):
                self._gate(write_gate,context,c)
                job=c.execute("SELECT account_keys_json,months_json,status FROM finance_sync_jobs WHERE job_id=?",(job_id,)).fetchone()
                if job is None or job["status"]!="running" or account_key not in json.loads(job["account_keys_json"]) or month not in json.loads(job["months_json"]): raise ConflictError("Finance snapshot is outside claimed job")
                c.execute("INSERT INTO finance_month_snapshots VALUES(?,?,?,?,?,?,?,?,?)",(sid,job_id,account_key,month,raw,fp,int(complete),payload.get("fetched_at",stamp),stamp)); prev=c.execute("SELECT s.snapshot_id,s.complete FROM finance_month_current p JOIN finance_month_snapshots s USING(snapshot_id) WHERE p.account_key=? AND p.month=?",(account_key,month)).fetchone()
                chosen=sid if complete or prev is None else prev["snapshot_id"]; c.execute("INSERT INTO finance_month_current VALUES(?,?,?,?,?) ON CONFLICT(account_key,month) DO UPDATE SET snapshot_id=excluded.snapshot_id,last_attempt_at=excluded.last_attempt_at,last_attempt_complete=excluded.last_attempt_complete",(account_key,month,chosen,stamp,int(complete))); c.execute("INSERT INTO finance_audit VALUES(?,?,?,?,?,?,?)",(stamp,context.actor,"finance.snapshot.saved",job_id,account_key,month,self._json({"complete":complete,"fingerprint":fp})))
        finally:c.close()
    def load_months(self,account_keys,months):
        c=self._database.connect()
        try:
            rows=c.execute("SELECT p.account_key,p.month,s.payload_json,s.fetched_at,p.last_attempt_at,p.last_attempt_complete FROM finance_month_current p JOIN finance_month_snapshots s USING(snapshot_id)").fetchall(); allowed=set(account_keys); wanted=set(months); return [dict(account_key=r[0],month=r[1],payload=json.loads(r[2]),fetched_at=r[3],last_attempt_at=r[4],last_attempt_complete=bool(r[5])) for r in rows if r[0] in allowed and r[1] in wanted]
        finally:c.close()
    def local_cost_facts(self,account_key,order_ids):
        ids=sorted(set(order_ids))
        if not ids: return []
        if not isinstance(account_key,str) or not account_key: raise InvalidArgumentError("account_key is invalid")
        c=self._database.connect()
        try:
            marks=",".join("?" for _ in ids)
            rows=c.execute(f"""SELECT i.order_id,i.item_id,i.variation_id,i.internal_sku,i.units_per_sale,
                i.source_quantity AS quantity,i.line_cost_amount,i.cost_record_id,i.cost_status,
                sa.product_key,b.facts_json
                FROM sales_inventory_order_items i
                LEFT JOIN sku_assignments sa ON sa.internal_sku=i.internal_sku
                LEFT JOIN sales_inventory_bundle_facts b ON b.account_key=i.account_key AND b.order_id=i.order_id
                  AND b.item_id=i.item_id AND b.variation_id=i.variation_id
                WHERE i.account_key=? AND i.order_id IN ({marks}) ORDER BY i.order_id,i.item_id,i.variation_id""",(account_key,*ids)).fetchall()
            return [dict(order_id=r[0],item_id=r[1],variation_id=r[2],internal_sku=r[3],units_per_sale=r[4],quantity=r[5],line_cost_amount=r[6],cost_record_id=r[7],cost_status=r[8],product_key=(json.loads(r[10]).get("product_key") if r[10] else r[9])) for r in rows]
        finally:c.close()
