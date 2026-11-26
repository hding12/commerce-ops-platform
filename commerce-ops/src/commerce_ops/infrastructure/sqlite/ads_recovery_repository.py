"""Atomic local Ads fact recovery; no network access."""
from __future__ import annotations
import json, sqlite3
from datetime import datetime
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

    def preview_recovery(self, context, **scope):
        return self._preview(context, **scope)

    def _preview(self, context, *, account_key, metric_date, source_version, expected_version, group_keys, conn=None):
        close = conn is None
        conn = conn or self.db.connect()
        try:
            if close: conn.execute("BEGIN")
            self._require_enabled_account(conn,account_key)
            latest = conn.execute("SELECT COALESCE(MAX(version),0) FROM ads_dataset_versions WHERE channel_account_key=?", (account_key,)).fetchone()[0]
            if int(latest) != expected_version: raise ConflictError("Ads dataset version changed", details={"reason":"version_conflict"})
            source_ds=conn.execute("SELECT identity_metadata_json,time_zone,currency_id FROM ads_dataset_versions WHERE channel_account_key=? AND version=?",(account_key,source_version)).fetchone()
            current_ds=conn.execute("SELECT identity_metadata_json,time_zone,currency_id FROM ads_dataset_versions WHERE channel_account_key=? AND version=?",(account_key,expected_version)).fetchone()
            if source_ds is None or current_ds is None: raise InvalidStateError("Recovery source version is unavailable",details={"reason":"source_unavailable"})
            if tuple(source_ds[1:]) != tuple(current_ds[1:]):
                raise InvalidStateError("Ads metric dimensions differ",details={"reason":"metric_dimensions_changed"})
            source_identity=json.loads(source_ds[0]);current_identity=json.loads(current_ds[0])
            if any(not isinstance(source_identity.get(k),str) or source_identity.get(k)!=current_identity.get(k) for k in ("advertiser_id","site_id","ad_product")):
                raise InvalidStateError("Ads account identity changed",details={"reason":"account_identity_changed"})
            candidates=[]
            for group_key in group_keys:
                current_group=self._asof(conn,account_key,group_key,metric_date,expected_version)
                if not current_group or current_group["entity"].get("level") != "group":
                    raise InvalidStateError("Recovery target must be a current group",details={"reason":"invalid_group"})
                hist_group=self._asof(conn,account_key,group_key,metric_date,source_version)
                if not hist_group or not _same_identity(hist_group["entity"],current_group["entity"]):
                    raise InvalidStateError("Historical group identity is unavailable",details={"reason":"identity_changed"})
                parent_key=current_group["entity"].get("parent_key")
                if not isinstance(parent_key,str) or not parent_key:
                    raise InvalidStateError("Group campaign identity is missing",details={"reason":"parent_missing"})
                campaign=self._asof(conn,account_key,parent_key,metric_date,expected_version)
                old_campaign=self._asof(conn,account_key,parent_key,metric_date,source_version)
                if not campaign or campaign["entity"].get("level") != "campaign" or not old_campaign or not _same_identity(campaign["entity"],old_campaign["entity"]):
                    raise InvalidStateError("Campaign identity is unavailable",details={"reason":"parent_identity"})
                old_items=self._children_asof(conn,account_key,group_key,metric_date,source_version)
                current_items=self._children_asof(conn,account_key,group_key,metric_date,expected_version)
                if not old_items: raise InvalidStateError("Source version does not contain recoverable items",details={"reason":"source_incomplete"})
                live_items=[]; missing=[]
                for current_item in current_items:
                    head=self._head(conn,account_key,current_item["key"],metric_date)
                    if head is None or _tombstone(head["entity"]): continue
                    if head["entity"].get("parent_key") != group_key: raise InvalidStateError("Current item group identity changed",details={"reason":"identity_changed"})
                    live_items.append(head)
                for old in old_items:
                    head=self._head(conn,account_key,old["key"],metric_date)
                    if head is None:
                        raise InvalidStateError("Current item history is unavailable",details={"reason":"item_history_missing"})
                    if _tombstone(head["entity"]):
                        previous = conn.execute("SELECT entity_json FROM ads_daily_versions WHERE version_id=(SELECT previous_version_id FROM ads_daily_versions WHERE version_id=?)", (head["version_id"],)).fetchone()
                        if previous is None or not _same_identity(json.loads(previous[0]),old["entity"]):
                            raise InvalidStateError("Item identity changed before removal",details={"reason":"identity_changed"})
                        missing.append(old)
                    elif not _same_identity(head["entity"],old["entity"]):
                        raise InvalidStateError("Current item identity changed",details={"reason":"identity_changed"})
                if not missing: raise InvalidStateError("Selected group has no tombstoned items",details={"reason":"no_missing_items"})
                dimensions=(current_group["time_zone"],current_group["currency_id"])
                if dimensions != tuple(current_ds[1:]):
                    raise InvalidStateError("Ads metric dimensions differ",details={"reason":"metric_dimensions_changed"})
                if any((fact["time_zone"],fact["currency_id"]) != dimensions for fact in [hist_group,campaign,old_campaign,*live_items,*missing]):
                    raise InvalidStateError("Ads metric dimensions differ",details={"reason":"metric_dimensions_changed"})
                if metric_total(live_items + missing) != metric_total([current_group]):
                    raise InvalidStateError("Group metrics do not reconcile",details={"reason":"group_total_mismatch"})
                candidates.extend(missing)
                # Campaign summaries must reconcile to current group summaries, including groups
                # whose items will be repaired in a later source-version batch.
                groups=self._children_asof(conn,account_key,parent_key,metric_date,expected_version,level="group")
                if any((fact["time_zone"],fact["currency_id"]) != dimensions for fact in groups):
                    raise InvalidStateError("Ads metric dimensions differ",details={"reason":"metric_dimensions_changed"})
                if metric_total(groups) != metric_total([campaign]):
                    raise InvalidStateError("Campaign metrics do not reconcile to groups",details={"reason":"campaign_total_mismatch"})
            candidates.sort(key=lambda x:x["key"])
            body={"account_key":account_key,"date":metric_date,"source_version":source_version,"current_version":expected_version,"group_keys":sorted(group_keys),"records":candidates}
            return {"account_key":account_key,"date":metric_date,"source_version":source_version,"current_version":expected_version,
                    "group_keys":sorted(group_keys),"recovery_keys":[r["key"] for r in candidates],"fingerprint":canonical_hash(candidates),
                    "preview_hash":canonical_hash(body),"count":len(candidates)}
        finally:
            if close: conn.close()

    def execute_recovery(self, context, *, account_key, metric_date, source_version, expected_version, group_keys, preview_hash, idempotency_key, write_gate, occurred_at):
        request=canonical_hash({"account":account_key,"date":metric_date,"source":source_version,"expected":expected_version,"groups":sorted(group_keys),"preview":preview_hash})
        conn=self.db.connect()
        try:
            with self.db.transaction(conn):
                latest=int(conn.execute("SELECT COALESCE(MAX(version),0) FROM ads_dataset_versions WHERE channel_account_key=?",(account_key,)).fetchone()[0])
                # Scan immutable dataset identity records for replay before CAS/gate to return original success.
                for row in conn.execute("SELECT identity_metadata_json FROM ads_dataset_versions WHERE channel_account_key=? ORDER BY version DESC",(account_key,)).fetchall():
                    idem=json.loads(row[0]).get("recovery_idempotency",{}).get(idempotency_key)
                    if idem:
                        if idem.get("request") != request: raise ConflictError("Idempotency key was reused",details={"reason":"idempotency_conflict"})
                        return idem["result"]
                gate=getattr(write_gate,"require_write_allowed_in_transaction",None)
                if not callable(gate): raise InvalidArgumentError("Ads recovery write gate is invalid",details={"reason":"dependency_invalid"})
                gate(context,"ads.analytics.recover",conn)
                self._require_enabled_account(conn,account_key)
                if conn.execute("SELECT 1 FROM ads_analytics_runs WHERE channel_account_key=? AND status IN ('queued','running') LIMIT 1",(account_key,)).fetchone():
                    raise InvalidStateError("Ads collection is active",details={"reason":"active_collection"})
                preview=self._preview(context,account_key=account_key,metric_date=metric_date,source_version=source_version,expected_version=expected_version,group_keys=group_keys,conn=conn)
                if preview["preview_hash"] != preview_hash: raise ConflictError("Recovery preview changed",details={"reason":"preview_conflict"})
                current=latest+1
                ds=conn.execute("SELECT run_id,time_zone,currency_id,identity_metadata_json,coverage_json FROM ads_dataset_versions WHERE channel_account_key=? AND version=?",(account_key,latest)).fetchone()
                if ds is None: raise InvalidStateError("Current dataset is unavailable",details={"reason":"dataset_unavailable"})
                result={"version":current,"recovered_keys":preview["recovery_keys"],"source_version":source_version}
                meta=json.loads(ds[3]);idem=meta.setdefault("recovery_idempotency",{});idem[idempotency_key]={"request":request,"result":result}
                history=meta.setdefault("historical_recoveries",[]);history.append({"source_version":source_version,"group_keys":sorted(group_keys),"recovery_keys":preview["recovery_keys"],"actor":context.actor,"recovered_at":occurred_at})
                conn.execute("INSERT INTO ads_dataset_versions(channel_account_key,version,run_id,published_at,time_zone,currency_id,identity_metadata_json,coverage_json) VALUES(?,?,?,?,?,?,?,?)",(account_key,current,ds[0],occurred_at,ds[1],ds[2],json.dumps(meta,separators=(",",":")),ds[4]))
                for key in preview["recovery_keys"]:
                    tomb=self._head(conn,account_key,key,metric_date)
                    old=self._asof(conn,account_key,key,metric_date,source_version)
                    cur=conn.execute("INSERT INTO ads_daily_versions(channel_account_key,entity_key,metric_date,dataset_version,previous_version_id,entity_json,metrics_json,time_zone,currency_id,source_segment,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",(account_key,key,metric_date,current,tomb["version_id"],json.dumps(old["entity"],sort_keys=True,separators=(",",":")),json.dumps(old["metrics"],sort_keys=True,separators=(",",":")),old["time_zone"],old["currency_id"],"recovery",old["observed_at"]))
                    conn.execute("UPDATE ads_daily_heads SET version_id=? WHERE channel_account_key=? AND entity_key=? AND metric_date=?",(cur.lastrowid,account_key,key,metric_date))
                self.audit.append_locked(conn,AuditEvent(event_id=uuid4().hex,actor=context.actor,source=context.source,action="ads.analytics.recover",object_type="ads.history",object_id=account_key,result=AuditResult.SUCCESS,request_id=context.request_id,change_summary={"source_version":source_version,"recovery_keys":preview["recovery_keys"],"group_keys":sorted(group_keys)},occurred_at=datetime.fromisoformat(occurred_at)))
                return result
        finally: conn.close()

    def _require_enabled_account(self,conn,account):
        row=conn.execute("SELECT channel,status FROM channel_accounts WHERE channel_account_key=?",(account,)).fetchone()
        if row is None or row[0] != "mercado_libre" or row[1] != "enabled":
            raise InvalidStateError("Ads account is unavailable",details={"reason":"account_unavailable"})
    def _head(self,conn,account,key,day):
        row=conn.execute("SELECT v.version_id,v.entity_json,v.metrics_json,v.observed_at,v.time_zone,v.currency_id FROM ads_daily_heads h JOIN ads_daily_versions v USING(version_id) WHERE h.channel_account_key=? AND h.entity_key=? AND h.metric_date=?",(account,key,day)).fetchone()
        return None if row is None else {"version_id":int(row[0]),"key":key,"entity":json.loads(row[1]),"metrics":json.loads(row[2]),"observed_at":row[3],"time_zone":row[4],"currency_id":row[5]}
    def _asof(self,conn,account,key,day,version):
        row=conn.execute("SELECT version_id,entity_json,metrics_json,observed_at,time_zone,currency_id FROM ads_daily_versions WHERE channel_account_key=? AND entity_key=? AND metric_date=? AND dataset_version<=? ORDER BY dataset_version DESC LIMIT 1",(account,key,day,version)).fetchone()
        if row is None or _tombstone(row[1]): return None
        return {"version_id":int(row[0]),"key":key,"entity":json.loads(row[1]),"metrics":json.loads(row[2]),"observed_at":row[3],"time_zone":row[4],"currency_id":row[5]}
    def _children_asof(self,conn,account,parent,day,version,level="item"):
        keys=[r[0] for r in conn.execute("SELECT DISTINCT entity_key FROM ads_daily_versions WHERE channel_account_key=? AND metric_date=? AND dataset_version<=?",(account,day,version))]
        rows=[]
        for key in keys:
            fact=self._asof(conn,account,key,day,version)
            if fact and fact["entity"].get("level")==level and fact["entity"].get("parent_key")==parent: rows.append(fact)
        return rows

def _tombstone(entity):
    if isinstance(entity,str):
        try: entity=json.loads(entity)
        except (ValueError,TypeError): return False
    return isinstance(entity,dict) and entity.get("_ads_tombstone") is True
def _same_identity(a,b):
    return all(a.get(k)==b.get(k) for k in ("key","level","id","parent_key"))
__all__=["SQLiteAdsRecoveryRepository"]
