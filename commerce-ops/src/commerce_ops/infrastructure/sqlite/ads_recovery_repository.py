"""Atomic local Ads fact recovery. This repository never performs network IO."""
from __future__ import annotations

import json
import sqlite3
from uuid import uuid4
from typing import Any

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import ConflictError, InvalidArgumentError, InvalidStateError
from commerce_ops.application.ads.recovery_service import canonical_hash, metric_total
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


class SQLiteAdsRecoveryRepository:
    def __init__(self, database: SQLiteDatabase, *, accounts: Any, audit=None):
        self.db, self.accounts = database, accounts
        self.audit = audit or SQLiteAuditEventRepository(database)

    def preview_recovery(self, context, *, account_key, metric_date, source_version, expected_version, group_keys):
        return self._preview(context, account_key, metric_date, source_version, expected_version, group_keys)

    def _preview(self, context, account_key, metric_date, source_version, expected_version, group_keys, conn=None):
        close = conn is None
        conn = conn or self.db.connect()
        try:
            latest = conn.execute("SELECT COALESCE(MAX(version),0) FROM ads_dataset_versions WHERE channel_account_key=?", (account_key,)).fetchone()[0]
            if int(latest) != expected_version:
                raise ConflictError("Ads dataset version changed", details={"reason": "version_conflict"})
            src = conn.execute("SELECT run_id,time_zone,currency_id FROM ads_dataset_versions WHERE channel_account_key=? AND version=?", (account_key, source_version)).fetchone()
            if src is None:
                raise InvalidStateError("Recovery source version is unavailable", details={"reason": "source_unavailable"})
            records = []
            for key in group_keys:
                hist = conn.execute("SELECT entity_json,metrics_json,observed_at FROM ads_daily_versions WHERE channel_account_key=? AND entity_key=? AND metric_date=? AND dataset_version=?", (account_key,key,metric_date,source_version)).fetchone()
                now = conn.execute("SELECT v.entity_json FROM ads_daily_heads h JOIN ads_daily_versions v USING(version_id) WHERE h.channel_account_key=? AND h.entity_key=? AND h.metric_date=?", (account_key,key,metric_date)).fetchone()
                if hist is None or now is None or not _tombstone(now[0]) or _tombstone(hist[0]):
                    raise InvalidStateError("Only existing tombstoned facts can be recovered", details={"reason": "not_recoverable"})
                entity, metrics = json.loads(hist[0]), json.loads(hist[1])
                if entity.get("type") not in ("group", "ad_group"):
                    raise InvalidStateError("Recovery whitelist must contain groups", details={"reason": "invalid_group"})
                records.append({"key":key,"entity":entity,"metrics":metrics,"observed_at":hist[2]})
            candidates=[]
            for group in records:
                gkey=group["key"]
                current_group=self._current(conn,account_key,gkey,metric_date,expected_version)
                if not current_group or current_group.get("entity") != group["entity"]:
                    raise InvalidStateError("Group identity changed", details={"reason":"identity_changed"})
                parent = group["entity"].get("campaign_key") or group["entity"].get("campaign_id")
                if not parent: raise InvalidStateError("Group campaign identity is missing", details={"reason":"parent_missing"})
                parent_cur=self._current(conn,account_key,str(parent),metric_date,expected_version)
                parent_old=self._historical(conn,account_key,str(parent),metric_date,source_version)
                if not parent_cur or not parent_old or parent_cur["entity"] != parent_old["entity"]:
                    raise InvalidStateError("Campaign identity is unavailable", details={"reason":"parent_identity"})
                items=self._children(conn,account_key,gkey,metric_date,source_version,expected_version)
                # Require exact target-group aggregate consistency against its current group fact.
                combined=items+[group]
                item_total=metric_total(items)
                group_total=metric_total([current_group])
                if item_total != group_total:
                    raise InvalidStateError("Historical items do not reconcile to current group", details={"reason":"group_total_mismatch"})
                candidates.extend(items)
            body={"account_key":account_key,"date":metric_date,"source_version":source_version,
                  "current_version":expected_version,"group_keys":group_keys,"records":candidates}
            return {"account_key":account_key,"date":metric_date,"source_version":source_version,
                    "current_version":expected_version,"group_keys":group_keys,"recovery_keys":[r["key"] for r in candidates],
                    "fingerprint":canonical_hash(candidates),"preview_hash":canonical_hash(body),"count":len(candidates)}
        finally:
            if close: conn.close()

    def execute_recovery(self, context, *, account_key, metric_date, source_version, expected_version, group_keys,
                         preview_hash, idempotency_key, write_gate, occurred_at):
        request=canonical_hash({"account":account_key,"date":metric_date,"source":source_version,"expected":expected_version,"groups":group_keys,"preview":preview_hash})
        conn=self.db.connect()
        try:
            with self.db.transaction(conn):
                prior=conn.execute("SELECT identity_metadata_json FROM ads_dataset_versions WHERE channel_account_key=? ORDER BY version DESC",(account_key,)).fetchall()
                for row in prior:
                    meta=json.loads(row[0])
                    idem=meta.get("recovery_idempotency",{})
                    if idempotency_key in idem:
                        if idem[idempotency_key]["request"] != request: raise ConflictError("Idempotency key was reused",details={"reason":"idempotency_conflict"})
                        return idem[idempotency_key]["result"]
                gate=getattr(write_gate,"require_write_allowed_in_transaction",None)
                if not callable(gate): raise InvalidArgumentError("Ads recovery write gate is invalid",details={"reason":"dependency_invalid"})
                gate(context,"ads.analytics.recover",conn)
                if conn.execute("SELECT 1 FROM ads_analytics_runs WHERE channel_account_key=? AND status IN ('queued','running') LIMIT 1",(account_key,)).fetchone():
                    raise InvalidStateError("Ads collection is active",details={"reason":"active_collection"})
                preview=self._preview(context,account_key,metric_date,source_version,expected_version,group_keys,conn)
                if preview["preview_hash"] != preview_hash: raise ConflictError("Recovery preview changed",details={"reason":"preview_conflict"})
                current=expected_version+1
                ds=conn.execute("SELECT time_zone,currency_id FROM ads_dataset_versions WHERE channel_account_key=? AND version=?",(account_key,expected_version)).fetchone()
                if ds is None: raise InvalidStateError("Current dataset is unavailable",details={"reason":"dataset_unavailable"})
                run_id="recovery-"+uuid4().hex
                conn.execute("INSERT INTO ads_analytics_runs(run_id,channel_account_key,date_from,date_to,trigger_kind,trigger_is_admin,triggered_by,status,generation,request_key,requested_at,started_at,finished_at) VALUES(?,?,?,?, 'manual',1,?,'complete',1,?,?,?,?)",(run_id,account_key,metric_date,metric_date,context.actor,"recovery:"+request,occurred_at,occurred_at,occurred_at))
                result={"version":current,"recovered_keys":preview["recovery_keys"],"source_version":source_version}
                metadata={"kind":"historical_recovery","recovery_idempotency":{idempotency_key:{"request":request,"result":result}}}
                conn.execute("INSERT INTO ads_dataset_versions(channel_account_key,version,run_id,published_at,time_zone,currency_id,identity_metadata_json,coverage_json) VALUES(?,?,?,?,?,?,?,?)",(account_key,current,run_id,occurred_at,ds[0],ds[1],json.dumps(metadata,separators=(",",":")),"{}"))
                # no daily rows are synthesized here unless the caller's historical facts are explicitly represented by the preview set
                for key in preview["recovery_keys"]:
                    old=self._historical(conn,account_key,key,metric_date,source_version)
                    conn.execute("INSERT INTO ads_daily_versions(channel_account_key,entity_key,metric_date,dataset_version,previous_version_id,entity_json,metrics_json,time_zone,currency_id,source_segment,observed_at) SELECT ?,?,?,?,version_id,entity_json,metrics_json,?,?,?,observed_at FROM ads_daily_versions WHERE channel_account_key=? AND entity_key=? AND metric_date=? AND dataset_version=?",(account_key,key,metric_date,current,ds[0],ds[1],"recovery",account_key,key,metric_date,source_version))
                    vid=conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                    conn.execute("INSERT INTO ads_daily_heads(channel_account_key,entity_key,metric_date,version_id) VALUES(?,?,?,?) ON CONFLICT(channel_account_key,entity_key,metric_date) DO UPDATE SET version_id=excluded.version_id",(account_key,key,metric_date,vid))
                self.audit.append_locked(conn,AuditEvent(event_id=uuid4().hex,actor=context.actor,source=context.source,action="ads.analytics.recover",object_type="ads.history",object_id=account_key,result=AuditResult.SUCCESS,request_id=context.request_id,change_summary={"source_version":source_version,"recovery_keys":preview["recovery_keys"],"group_keys":group_keys},occurred_at=__import__('datetime').datetime.fromisoformat(occurred_at)))
                return result
        finally: conn.close()

    def _current(self,conn,account,key,day,version):
        row=conn.execute("SELECT entity_json,metrics_json,observed_at FROM ads_daily_heads h JOIN ads_daily_versions v USING(version_id) WHERE h.channel_account_key=? AND h.entity_key=? AND h.metric_date=?",(account,key,day)).fetchone()
        if not row or _tombstone(row[0]): return None
        return {"key":key,"entity":json.loads(row[0]),"metrics":json.loads(row[1]),"observed_at":row[2]}
    def _historical(self,conn,account,key,day,version):
        row=conn.execute("SELECT entity_json,metrics_json,observed_at FROM ads_daily_versions WHERE channel_account_key=? AND entity_key=? AND metric_date=? AND dataset_version=?",(account,key,day,version)).fetchone()
        return None if not row or _tombstone(row[0]) else {"key":key,"entity":json.loads(row[0]),"metrics":json.loads(row[1]),"observed_at":row[2]}
    def _children(self,conn,account,group,day,source,current):
        rows=conn.execute("SELECT entity_key FROM ads_daily_versions WHERE channel_account_key=? AND metric_date=? AND dataset_version=?",(account,day,source)).fetchall()
        out=[]
        for (key,) in rows:
            old=self._historical(conn,account,str(key),day,source)
            if not old or old["entity"].get("type") not in ("item","ad") or str(old["entity"].get("group_key") or old["entity"].get("group_id")) != group: continue
            cur=conn.execute("SELECT entity_json FROM ads_daily_heads h JOIN ads_daily_versions v USING(version_id) WHERE h.channel_account_key=? AND h.entity_key=? AND h.metric_date=?",(account,key,day)).fetchone()
            if cur and _tombstone(cur[0]): out.append(old)
        return out

def _tombstone(entity_json):
    try:return json.loads(entity_json).get("_ads_tombstone") is True
    except (ValueError,AttributeError):return False

__all__=["SQLiteAdsRecoveryRepository"]
