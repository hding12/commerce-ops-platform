"""SQLite persistence for manual finance synchronization and immutable snapshots."""
from __future__ import annotations
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.infrastructure.audit.sqlite_repository import SQLiteAuditEventRepository

def _stamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise InvalidArgumentError("Finance timestamp must include timezone")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


class SQLiteFinanceRepository:
    def __init__(self, database: SQLiteDatabase):
        self._database=database
        self._audit=SQLiteAuditEventRepository(database)
    @staticmethod
    def _json(x): return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)
    @staticmethod
    def _gate(g,c,conn):
        fn=getattr(g,"require_write_allowed_in_transaction",None)
        if not callable(fn): raise InvalidArgumentError("Finance write gate is invalid")
        fn(c,"finance.sync",conn)
    def _audit_event(self,conn,context,action,job_id,now,details=None):
        event=AuditEvent(str(uuid.uuid4()),context.actor,context.source,action,"finance.sync.job",job_id,AuditResult.SUCCESS,request_id=context.request_id,triggered_by=context.triggered_by,change_summary=details or {},occurred_at=now)
        self._audit.append_locked(conn,event)
    @staticmethod
    def _job(r):
        d=dict(r); d["account_keys"]=json.loads(d.pop("account_keys_json")); d["months"]=json.loads(d.pop("months_json")); return d
    def create_job(self,*,context,account_keys,period,months,idempotency_key,now,write_gate):
        keys=sorted(set(account_keys)); fp=hashlib.sha256(self._json([keys,period,months]).encode()).hexdigest(); stamp=_stamp(now); jid=str(uuid.uuid4()); lease=_stamp(now+timedelta(minutes=30)); conn=self._database.connect()
        try:
            with self._database.transaction(conn):
                self._gate(write_gate,context,conn)
                prior=conn.execute("SELECT * FROM finance_sync_jobs WHERE actor=? AND idempotency_key=?",(context.actor,idempotency_key)).fetchone()
                if prior:
                    if prior["request_fingerprint"]!=fp: raise ConflictError("Idempotency key conflicts")
                    return {**self._job(prior),"replayed":True}
                active=conn.execute("SELECT * FROM finance_sync_jobs WHERE status IN ('queued','running') AND lease_until>? ORDER BY created_at DESC LIMIT 1",(stamp,)).fetchone()
                if active: raise ConflictError("Finance sync already active")
                stale=conn.execute("SELECT job_id FROM finance_sync_jobs WHERE status IN ('queued','running') AND lease_until<=?",(stamp,)).fetchall()
                for old in stale:
                    conn.execute("UPDATE finance_sync_jobs SET status='interrupted',updated_at=?,last_error_code='lease_expired' WHERE job_id=?",(stamp,old[0]))
                    self._audit_event(conn,context,"finance.sync.interrupted",old[0],now)
                conn.execute("INSERT INTO finance_sync_jobs VALUES(?,?,?,?,'queued',0,?,?,?,?,?,?,?,?)",(jid,period,self._json(keys),self._json(months),len(keys)*len(months),None,lease,fp,context.actor,idempotency_key,stamp,stamp))
                row=conn.execute("SELECT * FROM finance_sync_jobs WHERE job_id=?",(jid,)).fetchone()
                self._audit_event(conn,context,"finance.sync.queued",jid,now,{"period":period,"account_count":len(keys)})
                return {**self._job(row),"replayed":False}
        finally: conn.close()
    def claim_job(self,*,context,job_id,now,write_gate):
        c=self._database.connect()
        try:
            with self._database.transaction(c):
                self._gate(write_gate,context,c); row=c.execute("SELECT actor,status,lease_until FROM finance_sync_jobs WHERE job_id=?",(job_id,)).fetchone()
                if row is None or row["actor"]!=context.actor or row["status"]!="queued" or row["lease_until"]<=_stamp(now): return False
                cur=c.execute("UPDATE finance_sync_jobs SET status='running',updated_at=?,lease_until=? WHERE job_id=? AND actor=? AND status='queued' AND lease_until>?",(_stamp(now),_stamp(now+timedelta(minutes=30)),job_id,context.actor,_stamp(now)))
                if cur.rowcount==1:self._audit_event(c,context,"finance.sync.claimed",job_id,now)
                return cur.rowcount==1
        finally:c.close()
    def progress_job(self,*,context,job_id,completed_months,now,write_gate):
        c=self._database.connect()
        try:
            with self._database.transaction(c):
                self._gate(write_gate,context,c)
                cur=c.execute("UPDATE finance_sync_jobs SET completed_months=?,updated_at=?,lease_until=? WHERE job_id=? AND actor=? AND status='running' AND lease_until>? AND completed_months<=? AND total_months>=?",(completed_months,_stamp(now),_stamp(now+timedelta(minutes=30)),job_id,context.actor,_stamp(now),completed_months,completed_months))
                if cur.rowcount!=1: raise ConflictError("Finance job progress changed")
                self._audit_event(c,context,"finance.sync.progress",job_id,now,{"completed_months":completed_months})
        finally:c.close()
    def finish_job(self,*,context,job_id,status,last_error_code,now,write_gate):
        if status not in {"succeeded","partial","failed"}: raise InvalidArgumentError("Finance terminal status is invalid")
        c=self._database.connect()
        try:
            with self._database.transaction(c):
                self._gate(write_gate,context,c); cur=c.execute("UPDATE finance_sync_jobs SET status=?,last_error_code=?,updated_at=?,lease_until=? WHERE job_id=? AND actor=? AND status='running' AND lease_until>?",(status,last_error_code,_stamp(now),_stamp(now),job_id,context.actor,_stamp(now)))
                if cur.rowcount!=1: raise ConflictError("Finance job cannot be finished")
                self._audit_event(c,context,"finance.sync."+status,job_id,now)
                return self._job(c.execute("SELECT * FROM finance_sync_jobs WHERE job_id=?",(job_id,)).fetchone())
        finally:c.close()
    def get_job(self,job_id):
        c=self._database.connect()
        try:r=c.execute("SELECT * FROM finance_sync_jobs WHERE job_id=?",(job_id,)).fetchone(); return None if r is None else self._job(r)
        finally:c.close()
    def latest_job(self,account_keys,period):
        c=self._database.connect()
        try:
            row=c.execute("SELECT * FROM finance_sync_jobs WHERE period=? AND account_keys_json=? ORDER BY created_at DESC,job_id DESC LIMIT 1",(period,self._json(sorted(set(account_keys))))).fetchone()
            return self._job(row) if row is not None else None
        finally:c.close()
    def save_month(self,*,context,job_id,account_key,month,payload,now,write_gate):
        if not isinstance(payload,dict) or payload.get("account_key")!=account_key or payload.get("month")!=month or not isinstance(payload.get("complete"),bool):
            raise InvalidArgumentError("Finance snapshot identity is invalid")
        raw=self._json(payload); fp=hashlib.sha256(raw.encode()).hexdigest(); sid=str(uuid.uuid4()); complete=bool(payload.get("complete")); stamp=_stamp(now); c=self._database.connect()
        try:
            with self._database.transaction(c):
                self._gate(write_gate,context,c)
                job=c.execute("SELECT account_keys_json,months_json,status,actor,lease_until FROM finance_sync_jobs WHERE job_id=?",(job_id,)).fetchone()
                if job is None or job["actor"]!=context.actor or job["status"]!="running" or job["lease_until"]<=stamp or account_key not in json.loads(job["account_keys_json"]) or month not in json.loads(job["months_json"]): raise ConflictError("Finance snapshot is outside active job")
                c.execute("INSERT INTO finance_month_snapshots VALUES(?,?,?,?,?,?,?,?,?)",(sid,job_id,account_key,month,raw,fp,int(complete),payload.get("fetched_at",stamp),stamp)); prev=c.execute("SELECT s.snapshot_id,s.complete FROM finance_month_current p JOIN finance_month_snapshots s USING(snapshot_id) WHERE p.account_key=? AND p.month=?",(account_key,month)).fetchone()
                chosen=sid if complete or prev is None or not prev["complete"] else prev["snapshot_id"]; c.execute("INSERT INTO finance_month_current VALUES(?,?,?,?,?) ON CONFLICT(account_key,month) DO UPDATE SET snapshot_id=excluded.snapshot_id,last_attempt_at=excluded.last_attempt_at,last_attempt_complete=excluded.last_attempt_complete",(account_key,month,chosen,stamp,int(complete))); self._audit_event(c,context,"finance.snapshot.saved",job_id,now,{"account_key":account_key,"month":month,"complete":complete,"fingerprint":fp})
        finally:c.close()
    def load_months(self,account_keys,months):
        c=self._database.connect()
        try:
            accounts=sorted(set(account_keys)); wanted=sorted(set(months))
            if not accounts or not wanted:return []
            sql="SELECT p.account_key,p.month,s.payload_json,s.fetched_at,p.last_attempt_at,p.last_attempt_complete FROM finance_month_current p JOIN finance_month_snapshots s USING(snapshot_id) WHERE p.account_key IN ("+",".join("?" for _ in accounts)+") AND p.month IN ("+",".join("?" for _ in wanted)+")"
            rows=c.execute(sql,(*accounts,*wanted)).fetchall(); return [dict(account_key=r[0],month=r[1],payload=json.loads(r[2]),fetched_at=r[3],last_attempt_at=r[4],last_attempt_complete=bool(r[5])) for r in rows]
        finally:c.close()
    def local_cost_facts(self,account_key,order_ids):
        ids=sorted(set(order_ids))
        if not ids: return []
        if not isinstance(account_key,str) or not account_key: raise InvalidArgumentError("account_key is invalid")
        c=self._database.connect()
        try:
            facts=[]
            for offset in range(0,len(ids),500):
                batch=ids[offset:offset+500]; marks=",".join("?" for _ in batch)
                rows=c.execute(f"""SELECT i.order_id,i.item_id,i.variation_id,i.internal_sku,i.units_per_sale,
                    i.source_quantity,i.line_cost_amount,i.cost_record_id,i.cost_status,
                    p.product_key,b.product_key
                    FROM sales_inventory_order_items i
                    LEFT JOIN sku_assignments a ON a.internal_sku=i.internal_sku
                    LEFT JOIN sku_product_allocations p ON p.product_id=a.product_id
                    LEFT JOIN sales_inventory_bundle_facts b ON b.account_key=i.account_key AND b.order_id=i.order_id
                      AND b.item_id=i.item_id AND b.variation_id=i.variation_id
                    WHERE i.account_key=? AND i.order_id IN ({marks}) ORDER BY i.order_id,i.item_id,i.variation_id""",(account_key,*batch)).fetchall()
                facts.extend(dict(order_id=r[0],item_id=r[1],variation_id=r[2],internal_sku=r[3],units_per_sale=r[4],quantity=r[5],line_cost_amount=r[6],cost_record_id=r[7],cost_status=r[8],product_key=r[10] or r[9]) for r in rows)
            return facts
        finally:c.close()
