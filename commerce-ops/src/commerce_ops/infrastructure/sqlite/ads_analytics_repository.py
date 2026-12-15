"""Durable, versioned Ads daily analytics storage (no network access)."""

from __future__ import annotations

import json
from hashlib import sha256
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Mapping
from uuid import uuid4

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import ConfigurationError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


def _storage_error() -> ConfigurationError:
    return ConfigurationError("Ads analytics storage is unavailable", details={"reason": "storage_unavailable"})


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class SQLiteAdsAnalyticsRepository:
    """Append-only daily history and atomic publication of complete segments."""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Ads analytics repository requires SQLiteDatabase", details={"field": "database", "reason": "invalid_type"})
        self._database = database
        # One worker-local, committed run only. No raw rows or metrics retained.
        self._published_days = None

    @staticmethod
    def _gate(write_gate: Any, context: ExecutionContext, conn: sqlite3.Connection) -> None:
        check = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(check):
            raise InvalidArgumentError("Ads analytics write gate is invalid", details={"reason": "dependency_invalid"})
        check(context, "ads.analytics.sync", conn)

    def enqueue(self, context: ExecutionContext, *, account_key: str, date_from: str, date_to: str,
                trigger_kind: str, trigger_is_admin: bool = False, triggered_by: str, requested_at: str, write_gate: Any) -> dict[str, Any]:
        request_key = f"{account_key}:{date_from}:{date_to}:{trigger_kind}"
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                self._gate(write_gate, context, conn)
                if not isinstance(trigger_is_admin, bool):
                    raise InvalidArgumentError("Ads refresh initiator identity is invalid", details={"reason": "invalid_value"})
                active_rows = conn.execute(
                    "SELECT run_id,generation,status,date_from,date_to,request_key FROM ads_analytics_runs "
                    "WHERE channel_account_key=? AND status IN ('queued','running') ORDER BY requested_at DESC", (account_key,),
                ).fetchall()
                start_day, end_day = date.fromisoformat(date_from), date.fromisoformat(date_to)
                active = next((row for row in active_rows if start_day <= date.fromisoformat(str(row[4])) and end_day >= date.fromisoformat(str(row[3]))), None)
                if active is not None:
                    union_start = min(start_day, date.fromisoformat(str(active[3])))
                    union_end = max(end_day, date.fromisoformat(str(active[4])))
                    conn.execute("UPDATE ads_analytics_runs SET date_from=?,date_to=? WHERE run_id=? AND status IN ('queued','running')",
                                 (union_start.isoformat(), union_end.isoformat(), str(active[0])))
                    return {"run_id": str(active[0]), "generation": int(active[1]), "status": str(active[2]),
                            "date_from": union_start.isoformat(), "date_to": union_end.isoformat(), "coalesced": True}
                conn.execute("INSERT INTO ads_analytics_fences(channel_account_key,generation) VALUES(?,0) ON CONFLICT DO NOTHING", (account_key,))
                generation = int(conn.execute("SELECT generation FROM ads_analytics_fences WHERE channel_account_key=?", (account_key,)).fetchone()[0])
                if not active_rows:
                    conn.execute("UPDATE ads_analytics_fences SET generation=generation+1 WHERE channel_account_key=?", (account_key,))
                    generation += 1
                run_id = str(uuid4())
                conn.execute(
                    "INSERT INTO ads_analytics_runs(run_id,channel_account_key,date_from,date_to,trigger_kind,trigger_is_admin,triggered_by,status,generation,request_key,requested_at) "
                    "VALUES(?,?,?,?,?,?,?,'queued',?,?,?)",
                    (run_id, account_key, date_from, date_to, trigger_kind, int(trigger_is_admin), triggered_by, generation, request_key, requested_at),
                )
                return {"run_id": run_id, "generation": generation, "status": "queued", "date_from": date_from, "date_to": date_to, "coalesced": False}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def claim_next(self, context: ExecutionContext, *, started_at: str, write_gate: Any) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                self._gate(write_gate, context, conn)
                conn.execute(
                    "UPDATE ads_analytics_runs SET status='failed',finished_at=?,error_summary='superseded' "
                    "WHERE status='queued' AND generation < COALESCE((SELECT generation FROM ads_analytics_fences f "
                    "WHERE f.channel_account_key=ads_analytics_runs.channel_account_key),0)", (started_at,),
                )
                row = conn.execute(
                    "SELECT r.run_id,r.channel_account_key,r.date_from,r.date_to,r.generation,r.trigger_kind,r.triggered_by,r.trigger_is_admin "
                    "FROM ads_analytics_runs r JOIN ads_analytics_fences f USING(channel_account_key) "
                    "WHERE r.generation=f.generation AND (r.status='queued' OR (r.status='running' AND r.lease_until<=?)) "
                    "ORDER BY CASE WHEN r.status='running' THEN r.lease_until ELSE r.requested_at END,r.run_id LIMIT 1", (started_at,),
                ).fetchone()
                if row is None:
                    return None
                lease_until = (datetime.fromisoformat(started_at) + timedelta(minutes=20)).isoformat()
                claim_token = str(uuid4())
                conn.execute("UPDATE ads_analytics_runs SET status='running',started_at=COALESCE(started_at,?),lease_until=?,claim_token=? WHERE run_id=? AND status IN ('queued','running')", (started_at, lease_until, claim_token, str(row[0])))
                return {"run_id": str(row[0]), "account_key": str(row[1]), "date_from": str(row[2]), "date_to": str(row[3]),
                        "generation": int(row[4]), "trigger_kind": str(row[5]), "triggered_by": str(row[6]), "trigger_is_admin": bool(row[7]),
                        "claim_token": claim_token}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_segment(self, context: ExecutionContext, *, run_id: str, generation: int, claim_token: str, segment_key: str, date_from: str,
                     date_to: str, payload: Mapping[str, Any] | None, warnings: list[str], error: str | None,
                     observed_at: str, write_gate: Any, verified_items=None) -> bool:
        conn = self._database.connect()
        try:
            # Prepare the large payload before acquiring the writer lock.
            encoded = None if payload is None else _json(payload)
            if payload is None and verified_items:
                encoded = _json({"verified_items": verified_items})
            encoded_warnings = _json(warnings)
            with self._database.transaction(conn):
                self._gate(write_gate, context, conn)
                run = conn.execute("SELECT status,generation,channel_account_key,claim_token,lease_until FROM ads_analytics_runs WHERE run_id=?", (run_id,)).fetchone()
                if run is None or str(run[0]) != "running" or int(run[1]) != generation or str(run[3]) != claim_token or not run[4] or str(run[4]) <= observed_at:
                    return False
                fence = conn.execute("SELECT generation FROM ads_analytics_fences WHERE channel_account_key=?", (str(run[2]),)).fetchone()
                if fence is None or int(fence[0]) != generation:
                    return False
                conn.execute(
                    "INSERT INTO ads_analytics_segments(run_id,segment_key,date_from,date_to,status,payload_json,warning_json,error_summary,observed_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id,segment_key) DO UPDATE SET "
                    "status=excluded.status,payload_json=excluded.payload_json,warning_json=excluded.warning_json,error_summary=excluded.error_summary,observed_at=excluded.observed_at",
                    (run_id, segment_key, date_from, date_to, "complete" if payload is not None else "failed",
                     encoded, encoded_warnings, error, observed_at),
                )
                renewed = (datetime.fromisoformat(observed_at) + timedelta(minutes=20)).isoformat()
                conn.execute("UPDATE ads_analytics_runs SET lease_until=? WHERE run_id=?", (renewed, run_id))
                return True
        except (sqlite3.Error, ValueError, TypeError) as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def publish(self, context: ExecutionContext, *, run_id: str, claim_token: str, finished_at: str, final: bool = True, write_gate: Any) -> dict[str, Any]:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                self._gate(write_gate, context, conn)
                run = conn.execute("SELECT channel_account_key,generation,status,date_from,date_to,claim_token,lease_until FROM ads_analytics_runs WHERE run_id=?", (run_id,)).fetchone()
                if run is None:
                    return {"status": "failed", "published": False, "reason": "run_not_found"}
                account, generation, run_status, range_start, range_end = str(run[0]), int(run[1]), str(run[2]), date.fromisoformat(str(run[3])), date.fromisoformat(str(run[4]))
                fence = conn.execute("SELECT generation FROM ads_analytics_fences WHERE channel_account_key=?", (account,)).fetchone()
                if run_status != "running" or str(run[5]) != claim_token or not run[6] or str(run[6]) <= finished_at:
                    return {"status": "stale", "published": False, "reason": "claim_lost"}
                if fence is None or int(fence[0]) != generation:
                    conn.execute("UPDATE ads_analytics_runs SET status='failed',finished_at=?,error_summary='stale_generation' WHERE run_id=? AND status IN ('queued','running')", (finished_at, run_id))
                    return {"status": "failed", "published": False, "reason": "stale_generation"}
                segments = conn.execute("SELECT segment_key,status,payload_json,warning_json,error_summary,observed_at,date_from,date_to FROM ads_analytics_segments WHERE run_id=? ORDER BY segment_key", (run_id,)).fetchall()
                complete = [s for s in segments if str(s[1]) == "complete" and s[2] is not None]
                failed = [s for s in segments if str(s[1]) != "complete"]
                if final:
                    saved_keys = {str(s[0]) for s in segments}
                    missing = [day.isoformat() for offset in range((range_end - range_start).days + 1)
                               if (day := range_start + timedelta(days=offset)).isoformat() + ":" + day.isoformat() not in saved_keys]
                else:
                    missing = []
                if not complete:
                    if final:
                        if missing:
                            conn.execute("UPDATE ads_analytics_runs SET lease_until=? WHERE run_id=?", (finished_at, run_id))
                            return {"status": "running", "published": False, "needs_more": True, "missing_segments": len(missing)}
                        conn.execute("UPDATE ads_analytics_runs SET status='failed',finished_at=?,error_summary=? WHERE run_id=?", (finished_at, "all_segments_failed", run_id))
                    return {"status": "failed", "published": False, "reason": "all_segments_failed", "failed_segments": len(failed)}
                latest = conn.execute("SELECT COALESCE(MAX(version),0) FROM ads_dataset_versions WHERE channel_account_key=?", (account,)).fetchone()
                next_version = int(latest[0]) + 1
                changed = 0
                coverage: dict[str, Any] = {"segments": [], "warnings": []}
                time_zone, currency_id = "America/Santiago", None
                identity_metadata: dict[str, Any] | None = None
                # A run expands one day at a time. Only skip an unchanged, already
                # committed day if the database still has the exact dataset version.
                prior = self._published_days
                scope = (account, generation, run_id)
                known = prior[2] if prior and prior[:2] == (scope, int(latest[0])) else {}
                summaries = {}
                for segment in complete:
                    segment_key, payload_text = str(segment[0]), str(segment[2])
                    digest = sha256(payload_text.encode()).digest()
                    day_key = (segment_key, segment[6], segment[7], digest)
                    summary = known.get(day_key)
                    payload = summary if summary is not None else json.loads(payload_text)
                    time_zone = str(payload.get("time_zone") or time_zone)
                    currency_id = payload.get("currency_id", currency_id)
                    payload_metadata = payload.get("metadata")
                    current_identity = ({key: payload_metadata.get(key) for key in ("advertiser_id", "site_id", "ad_product")}
                                        if isinstance(payload_metadata, dict) else {"advertiser_id": None, "site_id": None, "ad_product": None})
                    if identity_metadata is None:
                        identity_metadata = current_identity
                    elif identity_metadata != current_identity:
                        raise ValueError("analytics identity changed between segments")
                    coverage["segments"].append({"key": segment_key, "date_from": payload.get("date_from"), "date_to": payload.get("date_to"), "status": "complete"})
                    coverage["warnings"].extend(json.loads(str(segment[3])))
                    if summary is not None:
                        summaries[day_key] = summary
                        continue
                    entities = {str(item["key"]): item for item in payload.get("entities", [])}
                    segment_daily = payload.get("daily", [])
                    replacement_by_date: dict[str, set[str]] = {}
                    for daily in segment_daily:
                        replacement_by_date.setdefault(str(daily["date"]), set()).add(str(daily["entity_key"]))
                    segment_start = date.fromisoformat(str(payload.get("date_from") or segment[6]))
                    segment_end = date.fromisoformat(str(payload.get("date_to") or segment[7]))
                    if (segment_start == segment_end and segment_key == f"{segment_start}:{segment_end}"
                            and segment[6] == segment[7] == segment_start.isoformat()):
                        summaries[day_key] = {k: payload.get(k) for k in
                                              ("date_from", "date_to", "currency_id", "time_zone", "metadata")}
                    # The replacement scan already reads each day's current versions.
                    heads = {}
                    for offset in range((segment_end - segment_start).days + 1):
                        metric_date = (segment_start + timedelta(days=offset)).isoformat()
                        keep_keys = replacement_by_date.get(metric_date, set())
                        old_rows = conn.execute(
                            "SELECT h.entity_key,v.version_id,v.entity_json,v.metrics_json FROM ads_daily_heads h "
                            "JOIN ads_daily_versions v USING(version_id) "
                            "WHERE h.channel_account_key=? AND h.metric_date=?",
                            (account, metric_date),
                        ).fetchall()
                        for old in old_rows:
                            old_key, old_version_id, old_entity_json = str(old[0]), int(old[1]), str(old[2])
                            if old_key in keep_keys:
                                heads[(metric_date, old_key)] = (old_version_id, old[3], old_entity_json)
                                continue
                            if _is_tombstone(old_entity_json):
                                continue
                            cur = conn.execute(
                                "INSERT INTO ads_daily_versions(channel_account_key,entity_key,metric_date,dataset_version,previous_version_id,entity_json,metrics_json,time_zone,currency_id,source_segment,observed_at) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                (account, old_key, metric_date, next_version, old_version_id,
                                 '{"_ads_tombstone":true}', "{}", time_zone, currency_id,
                                 str(segment[0]), str(segment[5] or finished_at)),
                            )
                            conn.execute(
                                "UPDATE ads_daily_heads SET version_id=? WHERE channel_account_key=? AND entity_key=? AND metric_date=?",
                                (int(cur.lastrowid), account, old_key, metric_date),
                            )
                            changed += 1
                    for daily in segment_daily:
                        entity_key = str(daily["entity_key"])
                        metric_date = str(daily["date"])
                        entity = entities.get(entity_key)
                        if entity is None:
                            continue
                        metrics_json = _json(daily.get("metrics", {}))
                        entity_json = _json(entity)
                        if not segment_start.isoformat() <= metric_date <= segment_end.isoformat():
                            raise ValueError("daily metric outside segment")
                        head = heads.get((metric_date, entity_key))
                        if head is not None and str(head[1]) == metrics_json and str(head[2]) == entity_json:
                            continue
                        previous = None if head is None else int(head[0])
                        cur = conn.execute(
                            "INSERT INTO ads_daily_versions(channel_account_key,entity_key,metric_date,dataset_version,previous_version_id,entity_json,metrics_json,time_zone,currency_id,source_segment,observed_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (account, entity_key, metric_date, next_version, previous, entity_json, metrics_json,
                             time_zone, currency_id, segment_key, str(segment[5] or finished_at)),
                        )
                        version_id = int(cur.lastrowid)
                        conn.execute(
                            "INSERT INTO ads_daily_heads(channel_account_key,entity_key,metric_date,version_id) VALUES(?,?,?,?) "
                            "ON CONFLICT(channel_account_key,entity_key,metric_date) DO UPDATE SET version_id=excluded.version_id",
                            (account, entity_key, metric_date, version_id),
                        )
                        changed += 1
                coverage["failed_segments"] = [{"key": str(s[0]), "error": s[4]} for s in failed]
                if changed:
                    conn.execute("INSERT INTO ads_dataset_versions(channel_account_key,version,run_id,published_at,time_zone,currency_id,identity_metadata_json,coverage_json) VALUES(?,?,?,?,?,?,?,?)",
                                 (account, next_version, run_id, finished_at, time_zone, currency_id, _json(identity_metadata or {}), _json(coverage)))
                if final and missing:
                    conn.execute("UPDATE ads_analytics_runs SET lease_until=? WHERE run_id=?", (finished_at, run_id))
                    return {"status": "running", "published": bool(changed), "needs_more": True,
                            "missing_segments": len(missing), "changed_records": changed,
                            "version": next_version if changed else (int(latest[0]) or None)}
                status = "partial" if failed and final else ("complete" if final else "running")
                if final:
                    conn.execute("UPDATE ads_analytics_runs SET status=?,finished_at=?,lease_until=NULL,error_summary=? WHERE run_id=?",
                                 (status, finished_at, "some_segments_failed" if failed else None, run_id))
                else:
                    renewed = (datetime.fromisoformat(finished_at) + timedelta(minutes=20)).isoformat()
                    conn.execute("UPDATE ads_analytics_runs SET lease_until=? WHERE run_id=?", (renewed, run_id))
                version = next_version if changed else int(latest[0])
            # Commit must succeed before advancing this optional optimization.
            self._published_days = None if final else (scope, version, summaries)
            return {"status": status, "published": bool(changed), "version": version or None, "changed_records": changed,
                    "complete_segments": len(complete), "failed_segments": len(failed), "coverage": coverage}
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def fail_run(self, context: ExecutionContext, *, run_id: str, claim_token: str, finished_at: str, summary: str, write_gate: Any) -> None:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                self._gate(write_gate, context, conn)
                conn.execute("UPDATE ads_analytics_runs SET status='failed',finished_at=?,lease_until=NULL,error_summary=? WHERE run_id=? AND claim_token=? AND status='running'", (finished_at, summary[:240], run_id, claim_token))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def latest_version(self, account_key: str) -> int | None:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT MAX(version) FROM ads_dataset_versions WHERE channel_account_key=?", (account_key,)).fetchone()
            return None if row is None or row[0] is None else int(row[0])
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def completed_segments(self, run_id: str) -> set[str]:
        conn = self._database.connect()
        try:
            rows = conn.execute("SELECT segment_key FROM ads_analytics_segments WHERE run_id=? AND status='complete'", (run_id,)).fetchall()
            return {str(row[0]) for row in rows}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def finished_segments(self, run_id: str) -> set[str]:
        conn = self._database.connect()
        try:
            rows = conn.execute("SELECT segment_key FROM ads_analytics_segments WHERE run_id=?", (run_id,)).fetchall()
            return {str(row[0]) for row in rows}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def yield_run(self, context: ExecutionContext, *, run_id: str, generation: int, claim_token: str, available_at: str, write_gate: Any) -> None:
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                self._gate(write_gate, context, conn)
                conn.execute("UPDATE ads_analytics_runs SET lease_until=? WHERE run_id=? AND generation=? AND claim_token=? AND status='running'", (available_at, run_id, generation, claim_token))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def has_active(self, account_key: str) -> bool:
        conn = self._database.connect()
        try:
            return conn.execute("SELECT 1 FROM ads_analytics_runs WHERE channel_account_key=? AND status IN ('queued','running') LIMIT 1", (account_key,)).fetchone() is not None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def dataset(self, account_key: str, version: int | None = None) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            if version is None:
                row = conn.execute("SELECT version,run_id,published_at,time_zone,currency_id,identity_metadata_json,coverage_json FROM ads_dataset_versions WHERE channel_account_key=? ORDER BY version DESC LIMIT 1", (account_key,)).fetchone()
            else:
                row = conn.execute("SELECT version,run_id,published_at,time_zone,currency_id,identity_metadata_json,coverage_json FROM ads_dataset_versions WHERE channel_account_key=? AND version=?", (account_key, version)).fetchone()
            if row is None:
                return None
            return {"version": int(row[0]), "run_id": str(row[1]), "published_at": str(row[2]), "time_zone": str(row[3]), "currency_id": row[4],
                    "identity_metadata": json.loads(str(row[5])), "coverage": json.loads(str(row[6]))}
        except (sqlite3.Error, ValueError) as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def records(self, account_key: str, version: int, *, date_from: str | None = None, date_to: str | None = None, item_ids: set[str] | None = None) -> list[dict[str, Any]]:
        conn = self._database.connect()
        try:
            clauses = ["channel_account_key=?", "dataset_version<=?"]
            params: list[Any] = [account_key, version]
            if date_from is not None:
                clauses.append("metric_date>=?")
                params.append(date_from)
            if date_to is not None:
                clauses.append("metric_date<=?")
                params.append(date_to)
            where = " AND ".join(clauses)
            params.append(account_key)
            selected = ""
            if item_ids is not None:
                selected = " AND json_extract(v.entity_json,'$.id') IN (SELECT value FROM json_each(?))"
                params.append(json.dumps(sorted(item_ids)))
            rows = conn.execute(
                "SELECT v.entity_key,v.metric_date,v.entity_json,v.metrics_json,v.observed_at FROM ads_daily_versions v "
                "JOIN (SELECT entity_key,metric_date,MAX(dataset_version) AS dataset_version FROM ads_daily_versions "
                f"WHERE {where} GROUP BY entity_key,metric_date) latest "
                "ON v.entity_key=latest.entity_key AND v.metric_date=latest.metric_date AND v.dataset_version=latest.dataset_version "
                f"WHERE v.channel_account_key=?{selected} ORDER BY v.metric_date,v.entity_key", params,
            ).fetchall()
            records = []
            for row in rows:
                if _is_tombstone(str(row[2])):
                    continue
                records.append({"key": str(row[0]), "date": str(row[1]), "entity": json.loads(str(row[2])),
                                "metrics": json.loads(str(row[3])), "observed_at": str(row[4])})
            return records
        except (sqlite3.Error, ValueError) as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def verified_items(self, key, items, start, end):
        """Only supplement failed days newer than the last successful publication."""
        conn = self._database.connect()
        try:
            rows = conn.execute(
                """SELECT s.date_from,s.payload_json FROM ads_analytics_segments s
                   JOIN ads_analytics_runs r USING(run_id)
                   WHERE r.channel_account_key=? AND s.date_from BETWEEN ? AND ?
                     AND s.date_from=s.date_to AND s.status='failed' AND s.payload_json IS NOT NULL
                     AND ((r.status='failed' AND r.error_summary='all_segments_failed')
                          OR (r.status='partial' AND r.error_summary='some_segments_failed'))
                     AND NOT EXISTS (
                       SELECT 1 FROM ads_analytics_segments n JOIN ads_analytics_runs a USING(run_id)
                       WHERE a.channel_account_key=r.channel_account_key AND n.date_from=s.date_from
                         AND n.date_to=s.date_to AND n.rowid>s.rowid AND n.payload_json IS NOT NULL
                         AND (n.status='complete' OR a.error_summary IN ('all_segments_failed','some_segments_failed')))""",
                (key, start.isoformat(), end.isoformat()))
            return [row for day, payload in rows for row in json.loads(payload).get("verified_items", [])
                    if row["date"] == day and row["entity"]["id"] in items]
        except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def last_check(self, account_key: str, *, date_from: str, date_to: str) -> str | None:
        start, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
        conn = self._database.connect()
        try:
            checks: list[str] = []
            for offset in range((end - start).days + 1):
                day = (start + timedelta(days=offset)).isoformat()
                row = conn.execute(
                    "SELECT MAX(s.observed_at) FROM ads_analytics_segments s JOIN ads_analytics_runs r USING(run_id) "
                    "WHERE r.channel_account_key=? AND s.date_from=? AND s.date_to=? AND s.status='complete' AND r.status IN ('running','complete','partial')",
                    (account_key, day, day),
                ).fetchone()
                if row is None or row[0] is None:
                    return None
                checks.append(str(row[0]))
            return min(checks) if checks else None
        except (sqlite3.Error, ValueError) as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def run_status(self, account_key: str, run_id: str | None = None) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            if run_id:
                row = conn.execute("SELECT run_id,status,requested_at,started_at,finished_at,error_summary,date_from,date_to FROM ads_analytics_runs WHERE channel_account_key=? AND run_id=?", (account_key, run_id)).fetchone()
            else:
                row = conn.execute("SELECT run_id,status,requested_at,started_at,finished_at,error_summary,date_from,date_to FROM ads_analytics_runs WHERE channel_account_key=? ORDER BY requested_at DESC LIMIT 1", (account_key,)).fetchone()
            if row is None:
                return None
            segments = conn.execute("SELECT segment_key,date_from,date_to,status,error_summary,warning_json FROM ads_analytics_segments WHERE run_id=? ORDER BY segment_key", (str(row[0]),)).fetchall()
            completed_days = sum(1 for segment in segments if str(segment[3]) == "complete")
            failed = [segment for segment in segments if str(segment[3]) == "failed"]
            last_error = next((_safe_ads_error(segment[4]) for segment in reversed(failed) if segment[4]), None)
            failed_segments = [{"date_from": str(segment[1]), "date_to": str(segment[2]),
                                "error": _safe_ads_error(segment[4]),
                                "warnings": _safe_ads_warnings(segment[5])} for segment in failed]
            try:
                total_days = (date.fromisoformat(str(row[7])) - date.fromisoformat(str(row[6]))).days + 1
            except ValueError:
                total_days = 0
            status = str(row[1])
            return {"run_id": str(row[0]), "status": status, "requested_at": row[2], "started_at": row[3], "finished_at": row[4],
                    "date_from": str(row[6]), "date_to": str(row[7]),
                    "error": last_error if status == "running" and last_error else row[5], "completed_days": completed_days,
                    "failed_days": len(failed), "total_days": max(0, total_days), "last_error": last_error,
                    "failed_segments": failed_segments}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    _visit_links = """SELECT channel_account_key AS account_key, external_listing_id AS item
        FROM channel_listings WHERE channel='mercado_libre' AND lifecycle_status='active'
        UNION SELECT channel_account_key,external_listing_id FROM external_listing_associations"""

    def next_product(self, keys, *, today, now):
        conn = self._database.connect()
        try:
            # Materialize recent sales once, not a correlated order scan per listing.
            return conn.execute(f"""WITH links AS ({self._visit_links}), recent AS MATERIALIZED (
                SELECT DISTINCT o.account_key, json_extract(j.value,'$.item_id') AS item
                FROM sales_orders o, json_each(o.item_rows_json) j
                WHERE o.status='paid' AND o.date_created>=date(:now,'-14 days')
                  AND o.account_key IN (SELECT value FROM json_each(:keys))
            ) SELECT l.account_key,l.item,c.checked_at,c.last_success FROM links l
              LEFT JOIN product_performance_cursor c USING(account_key,item)
              LEFT JOIN product_visit_schedule q USING(account_key,item)
              LEFT JOIN recent r USING(account_key,item)
              WHERE l.account_key IN (SELECT value FROM json_each(:keys))
                AND l.item GLOB 'MLC[0-9]*' AND substr(l.item,4) NOT GLOB '*[^0-9]*'
                AND (q.retry_at IS NULL OR q.retry_at<=:now)
                AND (c.checked_at IS NULL OR c.last_success IS NULL OR c.last_success<:today)
              ORDER BY q.requested_at IS NULL,q.requested_at,
                CASE WHEN c.last_success IS NULL AND r.item IS NOT NULL THEN 0
                     WHEN c.last_success IS NULL THEN 1 ELSE 2 END,
                c.checked_at,l.account_key,l.item LIMIT 1""",
                dict(keys=_json(keys),today=today,now=now)).fetchone()
        finally:
            conn.close()

    def enqueue_products(self, ctx, groups, now, today, gate):
        from commerce_ops.application.audit import AuditEvent, AuditResult
        from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
        conn = self._database.connect()
        count = 0
        try:
            with self._database.transaction(conn):
                self._gate(gate,ctx,conn)
                for key, items in groups.items():
                    before = conn.total_changes
                    conn.execute(f"""WITH links AS ({self._visit_links})
                        INSERT INTO product_visit_schedule(account_key,item,requested_at)
                        SELECT l.account_key,l.item,? FROM links l
                        LEFT JOIN product_performance_cursor c USING(account_key,item)
                        WHERE l.account_key=? AND l.item IN (SELECT value FROM json_each(?))
                          AND (c.last_success IS NULL OR c.last_success<?)
                        ON CONFLICT(account_key,item) DO UPDATE SET requested_at=excluded.requested_at
                        WHERE requested_at IS NULL""",(now,key,_json(sorted(items)),today))
                    added = conn.total_changes-before
                    if added:
                        count += added
                        SQLiteAuditEventRepository(self._database).append_locked(conn,AuditEvent(
                            event_id=uuid4().hex,actor=ctx.actor,source=ctx.source,triggered_by=ctx.triggered_by,
                            action="ads.analytics.product.enqueue",object_type="ads.history",object_id=key,
                            result=AuditResult.SUCCESS,request_id=ctx.request_id,change_summary={"queued":added},
                            occurred_at=datetime.fromisoformat(now)))
            return count
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_product(self, ctx, key, item, previous, history, now, day, gate):
        from commerce_ops.application.audit import AuditEvent, AuditResult
        from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                self._gate(gate,ctx,conn)
                old = conn.execute("SELECT checked_at FROM product_performance_cursor WHERE account_key=? AND item=?",
                                   (key,item)).fetchone()
                if (old[0] if old else None) != previous:
                    return
                days = history.get("days",[])
                failure = None if days else history.get("failure") or "unverified"
                prior = conn.execute("SELECT attempts FROM product_visit_schedule WHERE account_key=? AND item=?",
                                     (key,item)).fetchone()
                attempts = 0 if days else (prior[0] if prior else 0)+1
                delay = 360 if failure=="not_found" else min(360,5*2**min(7,max(0,attempts-1)))
                retry = None if days else (datetime.fromisoformat(now)+timedelta(minutes=delay)).isoformat()
                conn.execute("""INSERT INTO product_visit_schedule
                    (account_key,item,succeeded_at,failure,attempts,retry_at) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(account_key,item) DO UPDATE SET
                    requested_at=CASE WHEN excluded.failure IS NULL THEN NULL ELSE requested_at END,
                    succeeded_at=coalesce(excluded.succeeded_at,succeeded_at),
                    failure=excluded.failure,attempts=excluded.attempts,retry_at=excluded.retry_at""",
                    (key,item,now if days else None,failure,attempts,retry))
                conn.execute("""INSERT INTO product_performance_cursor(account_key,item,checked_at,last_success,started,family)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,item) DO UPDATE SET checked_at=excluded.checked_at,
                    last_success=coalesce(excluded.last_success,last_success), started=coalesce(excluded.started,started),
                    family=coalesce(excluded.family,family)""",
                    (key,item,now,day if days else None,history.get("started"),history.get("family")))
                conn.executemany("""INSERT INTO product_performance_days(account_key,item,day,visits,window_start,window_end)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,item,day) DO UPDATE SET visits=excluded.visits,
                    window_start=excluded.window_start,window_end=excluded.window_end""",
                    [(key,item,*r) for r in days])
                if history.get("price") is not None or history.get("stock") is not None:
                    conn.execute("""INSERT INTO product_performance_days(account_key,item,day,price,stock,observed_at)
                        VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,item,day) DO UPDATE SET
                        price=excluded.price,stock=excluded.stock,observed_at=excluded.observed_at""",
                        (key,item,day,history.get("price"),history.get("stock"),now))
                SQLiteAuditEventRepository(self._database).append_locked(conn,AuditEvent(
                    event_id=uuid4().hex,actor=ctx.actor,source=ctx.source,triggered_by=ctx.triggered_by,
                    action="ads.analytics.product",object_type="ads.history",object_id=key,result=AuditResult.SUCCESS,
                    request_id=ctx.request_id,change_summary={"item":item,"days":len(days),"failure":failure},
                    occurred_at=datetime.fromisoformat(now)))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def product_history(self, key, items, start, end):
        conn = self._database.connect()
        try:
            ids = _json(sorted(items))
            meta = {i:dict(started=d,family=f,visit_success=ok,visit_failure=error,
                           visit_queued=bool(queued),visit_retry=retry,visit_until=until)
                    for i,d,f,ok,error,queued,retry,until in conn.execute("""
                SELECT ids.value,c.started,c.family,q.succeeded_at,q.failure,q.requested_at,q.retry_at,c.last_success
                FROM json_each(?) ids
                LEFT JOIN product_performance_cursor c ON c.account_key=? AND c.item=ids.value
                LEFT JOIN product_visit_schedule q ON q.account_key=? AND q.item=ids.value
                WHERE c.item IS NOT NULL OR q.item IS NOT NULL""",(ids,key,key))}
            records = conn.execute("""SELECT item,day,visits,window_start,window_end,price,stock
                FROM product_performance_days WHERE account_key=? AND item IN (SELECT value FROM json_each(?))
                AND day BETWEEN ? AND ? ORDER BY day""",(key,ids,start.isoformat(),end.isoformat())).fetchall()
            return meta,records
        finally:
            conn.close()

    def is_due(self, account_key: str, *, date_from: str, date_to: str, cutoff: str) -> bool:
        conn = self._database.connect()
        try:
            row = conn.execute("SELECT MAX(finished_at) FROM ads_analytics_runs WHERE channel_account_key=? AND date_from=? AND date_to=? AND status IN ('complete','partial','failed')", (account_key, date_from, date_to)).fetchone()
            return row is None or row[0] is None or str(row[0]) <= cutoff
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


def _safe_ads_error(value: Any) -> str:
    """Expose only stable error codes in read-only run diagnostics."""
    code = str(value) if value is not None else "read_failed"
    return code if re.fullmatch(r"[a-z0-9_.:-]{1,64}", code) else "read_failed"


def _is_tombstone(entity_json: str) -> bool:
    try:
        entity = json.loads(entity_json)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(entity, dict) and entity.get("_ads_tombstone") is True


def _safe_ads_warnings(value: Any) -> list[str]:
    try:
        warnings = json.loads(str(value)) if value is not None else []
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(warnings, list):
        return []
    safe: list[str] = []
    for warning in warnings:
        code = str(warning) if isinstance(warning, str) else ""
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", code):
            continue
        if code not in safe:
            safe.append(code)
    return safe[:100]
