"""机器身份 SQLite 持久层（migration 21）。"""

from __future__ import annotations

import json
import math
import secrets
import sqlite3

from commerce_ops.application.contracts import parse_role
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    NotFoundError,
)
from commerce_ops.application.system.machine_identity import (
    MAX_CREDENTIAL_LIFETIME_SECONDS,
    MachineCredential,
    validate_name,
    validate_scopes,
)

from .database import SQLiteDatabase


def _storage_error() -> ConfigurationError:
    return ConfigurationError("machine identity storage is unavailable", details={"reason": "storage_failure"})


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError("a stored machine credential is corrupt", details={"reason": "corrupt_stored_record"})


def _credential_not_found() -> NotFoundError:
    return NotFoundError("machine credential does not exist", details={"reason": "credential_not_found"})


def _select(conn: sqlite3.Connection, credential_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT credential_id, name, role, scopes_json, issued_at, expires_at, revoked_at"
        " FROM machine_credentials WHERE credential_id = ?",
        (credential_id,),
    ).fetchone()


def _decode(row: sqlite3.Row) -> MachineCredential:
    try:
        credential_id = row["credential_id"]
        if not isinstance(credential_id, str) or not 16 <= len(credential_id) <= 64 or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for c in credential_id):
            raise ValueError
        name = validate_name(row["name"])
        role = parse_role(row["role"])
        scopes_raw = row["scopes_json"]
        if not isinstance(scopes_raw, str):
            raise ValueError
        scopes_value = json.loads(scopes_raw)
        if not isinstance(scopes_value, list) or scopes_value != sorted(set(scopes_value)):
            raise ValueError
        scopes = validate_scopes(scopes_value, role, stored=True)
        issued_at, expires_at, revoked_at = row["issued_at"], row["expires_at"], row["revoked_at"]
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in (issued_at, expires_at)):
            raise ValueError
        if issued_at < 0 or expires_at <= issued_at or expires_at - issued_at > MAX_CREDENTIAL_LIFETIME_SECONDS:
            raise ValueError
        if revoked_at is not None and (isinstance(revoked_at, bool) or not isinstance(revoked_at, (int, float)) or not math.isfinite(revoked_at) or revoked_at < issued_at):
            raise ValueError
        return MachineCredential(credential_id, name, role, scopes, float(issued_at), float(expires_at), None if revoked_at is None else float(revoked_at))
    except Exception as exc:
        if isinstance(exc, ConfigurationError) and exc.details.get("reason") == "corrupt_stored_record":
            raise
        raise _corrupt_record() from exc


class SQLiteMachineIdentityStore:
    """每次调用独立连接；签发/吊销与生命周期审计各自原子提交。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        from .machine_grants import SQLiteGrantStore
        self.grant_store = SQLiteGrantStore(database)
        self._database = database

    @staticmethod
    def _require_schema(conn: sqlite3.Connection) -> None:
        try:
            conn.execute("SELECT credential_id FROM machine_credentials LIMIT 0")
            conn.execute("SELECT event_id FROM machine_credential_audit LIMIT 0")
        except sqlite3.Error as exc:
            raise ConfigurationError("machine identity schema is not initialized", details={"reason": "schema_not_initialized"}) from exc

    def issue(self, credential: MachineCredential, token_digest: str, *, actor: str, reason: str) -> None:
        if not isinstance(credential, MachineCredential):
            raise TypeError("credential must be MachineCredential")
        if len(token_digest) != 64 or any(c not in "0123456789abcdef" for c in token_digest):
            raise ValueError("token digest is invalid")
        scopes_json = json.dumps(sorted(credential.scopes), ensure_ascii=True, separators=(",", ":"))
        conn = self._database.connect()
        try:
            self._require_schema(conn)
            with self._database.transaction(conn):
                if _select(conn, credential.credential_id) is not None:
                    raise ConflictError("machine credential id already exists", details={"reason": "credential_id_conflict"})
                conn.execute(
                    "INSERT INTO machine_credentials"
                    " (credential_id, name, role, scopes_json, token_sha256, issued_at, expires_at, revoked_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                    (credential.credential_id, credential.name, credential.role.value, scopes_json, token_digest, credential.issued_at, credential.expires_at),
                )
                conn.execute(
                    "INSERT INTO machine_credential_audit (event_id, credential_id, event_type, actor, reason, occurred_at)"
                    " VALUES (?, ?, 'issued', ?, ?, ?)",
                    (secrets.token_urlsafe(18), credential.credential_id, actor, reason, credential.issued_at),
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def revoke(self, credential_id: str, *, at: float, actor: str, reason: str) -> MachineCredential:
        conn = self._database.connect()
        try:
            self._require_schema(conn)
            try:
                with self._database.transaction(conn):
                    row = _select(conn, credential_id)
                    if row is None:
                        raise _credential_not_found()
                    current = _decode(row)
                    if current.revoked_at is not None:
                        raise ConflictError("machine credential is already revoked", details={"reason": "credential_already_revoked"})
                    if not math.isfinite(at) or at < current.issued_at:
                        raise ConfigurationError("machine identity clock is invalid", details={"reason": "invalid_clock"})
                    conn.execute("UPDATE machine_credentials SET revoked_at = ? WHERE credential_id = ? AND revoked_at IS NULL", (at, credential_id))
                    conn.execute(
                        "INSERT INTO machine_credential_audit (event_id, credential_id, event_type, actor, reason, occurred_at)"
                        " VALUES (?, ?, 'revoked', ?, ?, ?)",
                        (secrets.token_urlsafe(18), credential_id, actor, reason, at),
                    )
                    after = _select(conn, credential_id)
                    if after is None:
                        raise _corrupt_record()
                    return _decode(after)
            except sqlite3.Error as exc:
                raise _storage_error() from exc
        finally:
            conn.close()

    def get(self, credential_id: str) -> MachineCredential | None:
        conn = self._database.connect()
        try:
            self._require_schema(conn)
            row = _select(conn, credential_id)
            return None if row is None else _decode(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list(self) -> tuple[MachineCredential, ...]:
        conn = self._database.connect()
        try:
            self._require_schema(conn)
            rows = conn.execute(
                "SELECT credential_id, name, role, scopes_json, issued_at, expires_at, revoked_at"
                " FROM machine_credentials ORDER BY name, credential_id"
            ).fetchall()
            return tuple(_decode(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def authenticate_record(self, credential_id: str) -> tuple[MachineCredential, str] | None:
        conn = self._database.connect()
        try:
            self._require_schema(conn)
            row = conn.execute(
                "SELECT credential_id, name, role, scopes_json, issued_at, expires_at, revoked_at, token_sha256"
                " FROM machine_credentials WHERE credential_id = ?",
                (credential_id,),
            ).fetchone()
            if row is None:
                return None
            credential = _decode(row)
            digest = row["token_sha256"]
            if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise _corrupt_record()
            return credential, digest
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


__all__ = ["SQLiteMachineIdentityStore"]
