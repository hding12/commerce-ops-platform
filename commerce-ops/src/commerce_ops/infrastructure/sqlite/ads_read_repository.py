"""SQLite grants and disposable Ads read-snapshot repository."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from typing import Any

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConflictError, ConfigurationError, IdempotencyConflictError, InvalidArgumentError,
    InvalidStateError, NotFoundError,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite._time import decode_datetime, encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")


def _storage_error() -> ConfigurationError:
    return ConfigurationError("Ads storage is unavailable", details={"reason": "storage_unavailable"})


class SQLiteAdsReadRepository:
    """Implements read grants, CAS grant changes, and complete-only query snapshots."""

    def __init__(self, database: SQLiteDatabase,
                 audit_repository: SQLiteAuditEventRepository | None = None) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Ads repository requires a SQLiteDatabase", details={"field": "database", "reason": "invalid_type"})
        self._database = database
        self._audit = audit_repository or SQLiteAuditEventRepository(database)

    def can_access(self, actor: str, channel_account_key: str) -> bool:
        actor_key = self._token(actor, "actor")
        account_key = self._token(channel_account_key, "channel_account_key")
        conn = self._database.connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM ads_account_grants WHERE username=? AND channel_account_key=? AND active=1",
                (actor_key, account_key),
            ).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def load_snapshot(self, account_key: str, query_key: str) -> dict[str, Any] | None:
        account = self._token(account_key, "channel_account_key")
        query = self._digest(query_key, "query_key")
        conn = self._database.connect()
        try:
            row = conn.execute(
                "SELECT snapshot_json,fetched_at FROM ads_read_snapshots WHERE channel_account_key=? AND query_key=?",
                (account, query),
            ).fetchone()
            if row is None:
                return None
            value = json.loads(str(row[0]))
            if not _valid_snapshot(value, account) or encode_datetime(datetime.fromisoformat(str(value["observed_at"]))) != str(row[1]):
                raise ConfigurationError("stored Ads snapshot is invalid", details={"reason": "corrupt_snapshot"})
            return value
        except ConfigurationError:
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        except (ValueError, TypeError) as exc:
            raise ConfigurationError("stored Ads snapshot is invalid", details={"reason": "corrupt_snapshot"}) from exc
        finally:
            conn.close()

    def save_snapshot(self, account_key: str, query_key: str, snapshot: dict[str, Any]) -> None:
        account = self._token(account_key, "channel_account_key")
        query = self._digest(query_key, "query_key")
        if not _valid_snapshot(snapshot, account):
            raise InvalidArgumentError("only complete Ads snapshots can be saved", details={"field": "snapshot", "reason": "incomplete"})
        try:
            encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)
            fetched_at = encode_datetime(datetime.fromisoformat(str(snapshot["observed_at"])))
        except (TypeError, ValueError, KeyError) as exc:
            raise InvalidArgumentError("Ads snapshot is invalid", details={"field": "snapshot", "reason": "invalid_value"}) from exc
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                conn.execute(
                    "INSERT INTO ads_read_snapshots(channel_account_key,query_key,snapshot_json,fetched_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(channel_account_key,query_key) DO UPDATE SET snapshot_json=excluded.snapshot_json,fetched_at=excluded.fetched_at "
                    "WHERE excluded.fetched_at >= ads_read_snapshots.fetched_at",
                    (account, query, encoded, fetched_at),
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def change_grant(self, *, context: ExecutionContext, username: str,
                     channel_account_key: str, active: bool, expected_revision: int,
                     idempotency_key: str, fingerprint: str, event: AuditEvent,
                     occurred_at: datetime, write_gate: object) -> dict[str, Any]:
        user = self._token(username, "username")
        account = self._token(channel_account_key, "channel_account_key")
        idem = self._token(idempotency_key, "idempotency_key")
        digest = self._digest(fingerprint, "fingerprint")
        if not isinstance(context, ExecutionContext) or not isinstance(event, AuditEvent):
            raise InvalidArgumentError("grant context and audit event are required", details={"reason": "invalid_type"})
        gate_check = getattr(write_gate, "require_write_allowed_in_transaction", None)
        if not callable(gate_check):
            raise InvalidArgumentError("Ads write gate lacks transactional check", details={"reason": "dependency_invalid"})
        operation = "grant" if active else "revoke"
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate_check(context, "ads.access.manage", conn)
                replay = conn.execute(
                    "SELECT request_fingerprint,username,channel_account_key,revision FROM ads_access_idempotency "
                    "WHERE actor=? AND operation=? AND idempotency_key=?",
                    (context.actor, operation, idem),
                ).fetchone()
                if replay is not None:
                    if str(replay[0]) != digest:
                        raise IdempotencyConflictError("idempotency key was used for another Ads access request", details={"reason": "fingerprint_conflict"})
                    return {"username": str(replay[1]), "channel_account_key": str(replay[2]),
                            "active": active, "revision": int(replay[3]), "replayed": True}
                current = conn.execute("SELECT active,revision FROM ads_account_grants WHERE username=? AND channel_account_key=?", (user, account)).fetchone()
                user_row = conn.execute("SELECT enabled FROM users WHERE username=?", (user,)).fetchone()
                account_row = conn.execute("SELECT channel,status FROM channel_accounts WHERE channel_account_key=?", (account,)).fetchone()
                if user_row is None:
                    raise NotFoundError("Ads user was not found", details={"reason": "user_not_found"})
                if active:
                    if not bool(user_row[0]):
                        raise NotFoundError("enabled Ads user was not found", details={"reason": "user_not_found"})
                    if account_row is None or str(account_row[0]) != "mercado_libre" or str(account_row[1]) != "enabled":
                        raise NotFoundError("enabled Mercado Libre account was not found", details={"reason": "account_not_found"})
                elif current is None:
                    raise NotFoundError("Ads access grant was not found", details={"reason": "grant_not_found"})
                if account_row is None:
                    raise NotFoundError("Ads account was not found", details={"reason": "account_not_found"})
                revision = 0 if current is None else int(current[1])
                if revision != expected_revision:
                    raise ConflictError("Ads access grant changed; refresh and retry", details={"field": "expected_revision", "reason": "revision_conflict"})
                new_revision = revision + 1
                conn.execute(
                    "INSERT INTO ads_account_grants(username,channel_account_key,active,revision,updated_by,updated_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(username,channel_account_key) DO UPDATE SET active=excluded.active,revision=excluded.revision,updated_by=excluded.updated_by,updated_at=excluded.updated_at",
                    (user, account, int(active), new_revision, context.actor, encode_datetime(occurred_at)),
                )
                self._audit.append_locked(conn, event)
                conn.execute(
                    "INSERT INTO ads_access_idempotency(actor,operation,idempotency_key,request_fingerprint,username,channel_account_key,revision,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (context.actor, operation, idem, digest, user, account, new_revision, encode_datetime(occurred_at)),
                )
                return {"username": user, "channel_account_key": account, "active": active,
                        "revision": new_revision, "replayed": False}
        except sqlite3.IntegrityError as exc:
            raise ConflictError("Ads access grant could not be stored", details={"reason": "storage_constraint"}) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_grants(self, channel_account_key: str | None = None) -> list[dict[str, Any]]:
        conn = self._database.connect()
        try:
            if channel_account_key is None:
                rows = conn.execute("SELECT username,channel_account_key,active,revision,updated_by,updated_at FROM ads_account_grants ORDER BY username,channel_account_key").fetchall()
            else:
                account = self._token(channel_account_key, "channel_account_key")
                rows = conn.execute("SELECT username,channel_account_key,active,revision,updated_by,updated_at FROM ads_account_grants WHERE channel_account_key=? ORDER BY username", (account,)).fetchall()
            return [{"username": str(row[0]), "channel_account_key": str(row[1]), "active": bool(row[2]),
                     "revision": int(row[3]), "updated_by": str(row[4]), "updated_at": decode_datetime(str(row[5])).isoformat()} for row in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _token(value: object, field: str) -> str:
        if not isinstance(value, str) or _TOKEN_RE.fullmatch(value) is None:
            raise InvalidArgumentError(f"{field} is invalid", details={"field": field, "reason": "invalid_token"})
        return value

    @staticmethod
    def _digest(value: object, field: str) -> str:
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise InvalidArgumentError(f"{field} must be a SHA-256 digest", details={"field": field, "reason": "invalid_digest"})
        return value


__all__ = ["SQLiteAdsReadRepository"]


def _valid_snapshot(value: object, account_key: str) -> bool:
    if not isinstance(value, dict) or value.get("status") != "fresh" or value.get("channel_account_key") != account_key:
        return False
    required = ("date_from", "date_to", "campaign_id", "observed_at", "site_id", "currency_id", "advertiser_id")
    if any(key not in value for key in required):
        return False
    if any(not isinstance(value.get(key), list) for key in ("campaigns", "groups", "items", "daily", "warnings")) or value["warnings"]:
        return False
    try:
        moment = datetime.fromisoformat(str(value["observed_at"]))
        return moment.tzinfo is not None and moment.utcoffset() is not None
    except (TypeError, ValueError):
        return False
