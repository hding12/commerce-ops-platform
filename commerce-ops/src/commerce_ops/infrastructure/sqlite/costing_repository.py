"""SQLite repository for revisioned rules and immutable cost estimate snapshots."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConfigurationError, ConflictError, IdempotencyConflictError, InvalidArgumentError, NotFoundError,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite._time import encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _storage_error() -> ConfigurationError:
    return ConfigurationError("Costing storage is unavailable", details={"reason": "storage_unavailable"})


class SQLiteCostingRepository:
    """CAS rules and append-only estimate history; no network access."""

    def __init__(self, database: SQLiteDatabase, audit_repository: Any = None) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Costing repository requires SQLiteDatabase", details={"reason": "invalid_type"})
        self._database = database
        self._audit = audit_repository or SQLiteAuditEventRepository(database)

    def list_rules(self, account_key: str) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            row = conn.execute(
                "SELECT revision,rules_json,updated_by,updated_at FROM costing_account_rules WHERE account_key=?",
                (account_key,),
            ).fetchone()
            if row is None:
                return None
            return {"account_key": account_key, "revision": int(row[0]), "rules": json.loads(row[1]),
                    "updated_by": str(row[2]), "updated_at": str(row[3])}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise ConfigurationError("Costing rule record is invalid", details={"reason": "corrupt_record"}) from exc
        finally:
            conn.close()

    def save_rules(self, *, context: ExecutionContext, account_key: str, rules: list[dict[str, Any]],
                   expected_revision: int, idempotency_key: str, fingerprint: str, event: AuditEvent,
                   occurred_at: Any, write_gate: Any) -> dict[str, Any]:
        if not isinstance(context, ExecutionContext) or not isinstance(event, AuditEvent) or _SHA256.fullmatch(fingerprint) is None:
            raise InvalidArgumentError("Costing rule mutation is invalid", details={"reason": "invalid_value"})
        encoded_rules = self._json(rules)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "costing.rules.manage", conn)
                prior = conn.execute(
                    "SELECT request_fingerprint,response_json FROM costing_rule_idempotency WHERE actor=? AND idempotency_key=?",
                    (context.actor, idempotency_key),
                ).fetchone()
                if prior:
                    if str(prior[0]) != fingerprint:
                        raise IdempotencyConflictError("Costing idempotency key conflicts", details={"reason": "fingerprint_conflict"})
                    result = json.loads(prior[1])
                    result["replayed"] = True
                    return result
                account = conn.execute("SELECT channel,status FROM channel_accounts WHERE channel_account_key=?", (account_key,)).fetchone()
                if account is None or str(account[0]) != "mercado_libre" or str(account[1]) != "enabled":
                    raise NotFoundError("Costing account was not found", details={"reason": "account_not_found"})
                row = conn.execute("SELECT revision FROM costing_account_rules WHERE account_key=?", (account_key,)).fetchone()
                revision = int(row[0]) if row else 0
                if revision != expected_revision:
                    raise ConflictError("Costing rules changed; refresh and retry", details={"field": "expected_revision", "reason": "revision_conflict"})
                new_revision = revision + 1
                updated_at = encode_datetime(occurred_at)
                conn.execute(
                    "INSERT INTO costing_account_rules(account_key,revision,rules_json,updated_by,updated_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(account_key) DO UPDATE SET revision=excluded.revision,rules_json=excluded.rules_json,updated_by=excluded.updated_by,updated_at=excluded.updated_at",
                    (account_key, new_revision, encoded_rules, context.actor, updated_at),
                )
                conn.execute(
                    "INSERT INTO costing_rule_history(account_key,revision,rules_json,updated_by,updated_at) VALUES(?,?,?,?,?)",
                    (account_key, new_revision, encoded_rules, context.actor, updated_at),
                )
                self._audit.append_locked(conn, event)
                result = {"account_key": account_key, "revision": new_revision, "rules": rules,
                          "updated_by": context.actor, "updated_at": updated_at, "replayed": False}
                conn.execute(
                    "INSERT INTO costing_rule_idempotency(actor,idempotency_key,request_fingerprint,account_key,revision,response_json,created_at) VALUES(?,?,?,?,?,?,?)",
                    (context.actor, idempotency_key, fingerprint, account_key, new_revision, self._json(result), updated_at),
                )
                return result
        except (ConflictError, IdempotencyConflictError, NotFoundError, InvalidArgumentError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_calculation(self, *, context: ExecutionContext, account_key: str, subject_key: str,
                         scenario: str, snapshot: dict[str, Any], idempotency_key: str,
                         fingerprint: str, occurred_at: Any, write_gate: Any, event: AuditEvent,
                         expected_rule_revision: int) -> dict[str, Any]:
        if not isinstance(context, ExecutionContext) or not isinstance(event, AuditEvent) or _SHA256.fullmatch(fingerprint) is None:
            raise InvalidArgumentError("Cost calculation is invalid", details={"reason": "invalid_value"})
        encoded = self._json(snapshot)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "costing.estimate.create", conn)
                prior = conn.execute(
                    "SELECT request_fingerprint,calculation_id FROM costing_estimate_idempotency WHERE actor=? AND idempotency_key=?",
                    (context.actor, idempotency_key),
                ).fetchone()
                if prior:
                    if str(prior[0]) != fingerprint:
                        raise IdempotencyConflictError("Costing idempotency key conflicts", details={"reason": "fingerprint_conflict"})
                    row = conn.execute("SELECT snapshot_json FROM costing_estimates WHERE calculation_id=?", (prior[1],)).fetchone()
                    if row is None:
                        raise ConfigurationError("Costing snapshot is unavailable", details={"reason": "corrupt_record"})
                    result = json.loads(row[0])
                    result["replayed"] = True
                    return result
                current_rule = conn.execute(
                    "SELECT revision FROM costing_account_rules WHERE account_key=?", (account_key,),
                ).fetchone()
                current_revision = int(current_rule[0]) if current_rule else 0
                if current_revision != expected_rule_revision:
                    raise ConflictError("Costing rules changed during calculation", details={"reason": "rules_changed"})
                conn.execute(
                    "INSERT INTO costing_estimates(calculation_id,account_key,item_id,variation_id,subject_key,scenario,snapshot_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (snapshot["calculation_id"], account_key,
                     snapshot.get("subject", {}).get("item_id"),
                     snapshot.get("subject", {}).get("variation_id"),
                     subject_key, scenario, encoded, encode_datetime(occurred_at)),
                )
                conn.execute(
                    "INSERT INTO costing_estimate_idempotency(actor,idempotency_key,request_fingerprint,calculation_id,created_at) VALUES(?,?,?,?,?)",
                    (context.actor, idempotency_key, fingerprint, snapshot["calculation_id"], encode_datetime(occurred_at)),
                )
                self._audit.append_locked(conn, event)
                result = dict(snapshot)
                result["replayed"] = False
                return result
        except (ConflictError, IdempotencyConflictError, InvalidArgumentError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def latest(self, account_key: str, subject_key: str, scenario: str) -> dict[str, Any] | None:
        conn = self._database.connect()
        try:
            row = conn.execute(
                "SELECT snapshot_json FROM costing_estimates WHERE account_key=? AND subject_key=? AND scenario=? "
                "ORDER BY created_at DESC,calculation_id DESC LIMIT 1",
                (account_key, subject_key, scenario),
            ).fetchone()
            return json.loads(row[0]) if row else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise ConfigurationError("Costing snapshot is invalid", details={"reason": "corrupt_record"}) from exc
        finally:
            conn.close()

    def history(self, account_key: str, subject_key: str, scenario: str, limit: int = 100) -> list[dict[str, Any]]:
        conn = self._database.connect()
        try:
            rows = conn.execute(
                "SELECT snapshot_json FROM costing_estimates WHERE account_key=? AND subject_key=? AND scenario=? "
                "ORDER BY created_at DESC,calculation_id DESC LIMIT ?",
                (account_key, subject_key, scenario, min(100, max(1, int(limit)))),
            ).fetchall()
            return [json.loads(row[0]) for row in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise ConfigurationError("Costing snapshot is invalid", details={"reason": "corrupt_record"}) from exc
        finally:
            conn.close()

    def listing_estimates(self, account_key: str, item_ids: list[str]) -> list[dict[str, Any]]:
        conn = self._database.connect()
        try:
            placeholders = ",".join("?" for _ in item_ids)
            rows = conn.execute(
                "SELECT snapshot_json FROM ("
                "SELECT snapshot_json,ROW_NUMBER() OVER (PARTITION BY item_id,variation_id,scenario "
                "ORDER BY created_at DESC,calculation_id DESC) AS rank "
                "FROM costing_estimates WHERE account_key=? AND item_id IN (" + placeholders + ")"
                ") WHERE rank=1 ORDER BY json_extract(snapshot_json,'$.subject.item_id'),"
                "json_extract(snapshot_json,'$.subject.variation_id'),json_extract(snapshot_json,'$.scenario')",
                (account_key, *item_ids),
            ).fetchall()
            return [json.loads(row[0]) for row in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise ConfigurationError("Costing snapshot is invalid", details={"reason": "corrupt_record"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _json(value: Any) -> str:
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)
        except (TypeError, ValueError) as exc:
            raise InvalidArgumentError("Costing value is invalid", details={"reason": "invalid_value"}) from exc


__all__ = ["SQLiteCostingRepository"]
