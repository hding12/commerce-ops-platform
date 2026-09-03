"""SQLite persistence for the inventory domain."""

from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import fcntl

from core.inventory.models import InventoryBalance, InventoryError, InventoryMovement
from runtime.paths import inventory_db_path


SCHEMA_VERSION: Final[int] = 1
INVENTORY_SCHEMA_VERSION: Final[int] = SCHEMA_VERSION
DEFAULT_BUSY_TIMEOUT_MS: Final[int] = 5_000
DEFAULT_LOCK_TIMEOUT_SECONDS: Final[float] = 0.5

_BALANCE_COLUMNS: Final[tuple[str, ...]] = (
    "product_key",
    "style_key",
    "variant_key",
    "on_hand",
    "status",
    "archived_at",
    "revision",
    "updated_at",
)
_MOVEMENT_COLUMNS: Final[tuple[str, ...]] = (
    "movement_id",
    "product_key",
    "style_key",
    "variant_key",
    "delta",
    "direction",
    "quantity_before",
    "quantity_after",
    "reason",
    "note",
    "actor",
    "idempotency_key",
    "occurred_at",
    "revision_after",
)
_BALANCE_IDENTITY: Final[tuple[str, ...]] = (
    "product_key",
    "style_key",
    "variant_key",
)
_MOVEMENT_IDENTITY: Final[tuple[str, ...]] = (
    "product_key",
    "style_key",
    "variant_key",
    "idempotency_key",
)

_BALANCE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS inventory_balances (
    product_key TEXT NOT NULL
        CHECK (typeof(product_key) = 'text' AND length(trim(product_key)) > 0),
    style_key TEXT NOT NULL
        CHECK (typeof(style_key) = 'text' AND length(trim(style_key)) > 0),
    variant_key TEXT NOT NULL
        CHECK (typeof(variant_key) = 'text' AND length(trim(variant_key)) > 0),
    on_hand INTEGER NOT NULL
        CHECK (typeof(on_hand) = 'integer' AND on_hand >= 0),
    status TEXT NOT NULL
        CHECK (status IN ('active', 'archived')),
    archived_at TEXT,
    revision INTEGER NOT NULL
        CHECK (typeof(revision) = 'integer' AND revision > 0),
    updated_at TEXT NOT NULL
        CHECK (typeof(updated_at) = 'text' AND length(trim(updated_at)) > 0),
    PRIMARY KEY (product_key, style_key, variant_key),
    CHECK (
        (status = 'active' AND archived_at IS NULL)
        OR (
            status = 'archived'
            AND typeof(archived_at) = 'text'
            AND length(trim(archived_at)) > 0
        )
    )
)
"""

_MOVEMENT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS inventory_movements (
    movement_id TEXT NOT NULL PRIMARY KEY
        CHECK (typeof(movement_id) = 'text' AND length(trim(movement_id)) > 0),
    product_key TEXT NOT NULL
        CHECK (typeof(product_key) = 'text' AND length(trim(product_key)) > 0),
    style_key TEXT NOT NULL
        CHECK (typeof(style_key) = 'text' AND length(trim(style_key)) > 0),
    variant_key TEXT NOT NULL
        CHECK (typeof(variant_key) = 'text' AND length(trim(variant_key)) > 0),
    delta INTEGER NOT NULL
        CHECK (typeof(delta) = 'integer' AND delta > 0),
    direction TEXT NOT NULL
        CHECK (direction IN ('increase', 'decrease')),
    quantity_before INTEGER NOT NULL
        CHECK (typeof(quantity_before) = 'integer' AND quantity_before >= 0),
    quantity_after INTEGER NOT NULL
        CHECK (typeof(quantity_after) = 'integer' AND quantity_after >= 0),
    reason TEXT NOT NULL
        CHECK (
            reason IN (
                'opening_balance',
                'purchase_receipt',
                'customer_return',
                'stock_count',
                'manual_correction',
                'damage',
                'loss',
                'other'
            )
        ),
    note TEXT,
    actor TEXT NOT NULL
        CHECK (typeof(actor) = 'text' AND length(trim(actor)) > 0),
    idempotency_key TEXT NOT NULL
        CHECK (
            typeof(idempotency_key) = 'text'
            AND length(trim(idempotency_key)) > 0
        ),
    occurred_at TEXT NOT NULL
        CHECK (typeof(occurred_at) = 'text' AND length(trim(occurred_at)) > 0),
    revision_after INTEGER NOT NULL
        CHECK (typeof(revision_after) = 'integer' AND revision_after > 0),
    UNIQUE (product_key, style_key, variant_key, idempotency_key),
    FOREIGN KEY (product_key, style_key, variant_key)
        REFERENCES inventory_balances (product_key, style_key, variant_key),
    CHECK (
        (direction = 'increase' AND quantity_after = quantity_before + delta)
        OR (
            direction = 'decrease'
            AND quantity_before >= delta
            AND quantity_after = quantity_before - delta
        )
    )
)
"""

_INDEX_SQL: Final[tuple[str, ...]] = (
    """
    CREATE INDEX IF NOT EXISTS idx_inventory_movements_product_occurred
    ON inventory_movements (product_key, occurred_at DESC, movement_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_inventory_movements_variant
    ON inventory_movements (
        product_key,
        style_key,
        variant_key,
        occurred_at DESC,
        movement_id DESC
    )
    """,
)


class InventoryRepository:
    """Repository for the versioned inventory SQLite database.

    The repository never creates its path during construction. Only explicit
    initialization or an initializing write transaction may create storage.
    """

    def __init__(
        self,
        db_path: str | os.PathLike[str] | None = None,
        *,
        workspace_dir: str | os.PathLike[str] | None = None,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        if db_path is not None and workspace_dir is not None:
            raise ValueError("db_path and workspace_dir are mutually exclusive")

        if busy_timeout_ms <= 0 or isinstance(busy_timeout_ms, bool):
            raise ValueError("busy_timeout_ms must be a positive integer")
        if isinstance(lock_timeout, bool) or lock_timeout < 0:
            raise ValueError("lock_timeout must be non-negative")

        if workspace_dir is not None:
            workspace = _resolve_path(workspace_dir, "workspace_dir")
            resolved_db_path = (
                workspace / "state" / "inventory" / "inventory.sqlite3"
            ).resolve(strict=False)
            self.workspace_dir: Path | None = workspace
        elif db_path is not None:
            resolved_db_path = _resolve_path(db_path, "db_path")
            self.workspace_dir = None
        else:
            resolved_db_path = inventory_db_path().resolve(strict=False)
            self.workspace_dir = None

        self.db_path = resolved_db_path
        self.inventory_dir = self.db_path.parent
        self.lock_path = self.inventory_dir / "inventory.lock"
        self.busy_timeout_ms = busy_timeout_ms
        self.lock_timeout = float(lock_timeout)

    def initialize(self) -> None:
        """Create or migrate the inventory database explicitly."""
        with self.write_transaction(initialize=True):
            pass

    def get_schema_version(self) -> int | None:
        """Return the SQLite schema version, or ``None`` when no DB exists."""
        with self._read_connection() as connection:
            if connection is None:
                return None
            return _read_user_version(connection)

    def is_initialized(self) -> bool:
        """Return whether the database exists with a valid current schema."""
        with self._read_connection() as connection:
            if connection is None:
                return False
            version = _read_user_version(connection)
            if version == 0:
                return False
            _validate_schema_version(connection, version)
            return True

    def get_balance(
        self,
        product_key: str,
        style_key: str,
        variant_key: str,
    ) -> InventoryBalance | None:
        _require_key(product_key, "product_key")
        _require_key(style_key, "style_key")
        _require_key(variant_key, "variant_key")
        with self._read_connection() as connection:
            if connection is None or _read_user_version(connection) == 0:
                return None
            _validate_schema_version(connection, SCHEMA_VERSION)
            row = connection.execute(
                """
                SELECT product_key, style_key, variant_key, on_hand, status,
                       archived_at, revision, updated_at
                FROM inventory_balances
                WHERE product_key = ? AND style_key = ? AND variant_key = ?
                """,
                (product_key, style_key, variant_key),
            ).fetchone()
            return _balance_from_row(row) if row is not None else None

    def list_balances(
        self,
        product_key: str,
        include_archived: bool = False,
    ) -> list[InventoryBalance]:
        _require_key(product_key, "product_key")
        if not isinstance(include_archived, bool):
            raise _invalid_request("include_archived 必须为布尔值")
        with self._read_connection() as connection:
            if connection is None or _read_user_version(connection) == 0:
                return []
            _validate_schema_version(connection, SCHEMA_VERSION)
            sql = """
                SELECT product_key, style_key, variant_key, on_hand, status,
                       archived_at, revision, updated_at
                FROM inventory_balances
                WHERE product_key = ?
            """
            params: list[object] = [product_key]
            if not include_archived:
                sql += " AND status = 'active'"
            sql += " ORDER BY style_key ASC, variant_key ASC"
            return [
                _balance_from_row(row)
                for row in connection.execute(sql, params).fetchall()
            ]

    def get_movement_by_idempotency(
        self,
        product_key: str,
        style_key: str,
        variant_key: str,
        idempotency_key: str,
    ) -> InventoryMovement | None:
        _require_key(product_key, "product_key")
        _require_key(style_key, "style_key")
        _require_key(variant_key, "variant_key")
        _require_key(idempotency_key, "idempotency_key")
        with self._read_connection() as connection:
            if connection is None or _read_user_version(connection) == 0:
                return None
            _validate_schema_version(connection, SCHEMA_VERSION)
            row = connection.execute(
                """
                SELECT movement_id, product_key, style_key, variant_key, delta,
                       direction, quantity_before, quantity_after, reason, note,
                       actor, idempotency_key, occurred_at, revision_after
                FROM inventory_movements
                WHERE product_key = ? AND style_key = ? AND variant_key = ?
                  AND idempotency_key = ?
                """,
                (product_key, style_key, variant_key, idempotency_key),
            ).fetchone()
            return _movement_from_row(row) if row is not None else None

    def get_balance_in_transaction(
        self,
        conn: sqlite3.Connection,
        product_key: str,
        style_key: str,
        variant_key: str,
    ) -> InventoryBalance | None:
        """Read one balance using a caller-owned write transaction."""
        _require_connection(conn)
        _require_key(product_key, "product_key")
        _require_key(style_key, "style_key")
        _require_key(variant_key, "variant_key")
        row = conn.execute(
            """
            SELECT product_key, style_key, variant_key, on_hand, status,
                   archived_at, revision, updated_at
            FROM inventory_balances
            WHERE product_key = ? AND style_key = ? AND variant_key = ?
            """,
            (product_key, style_key, variant_key),
        ).fetchone()
        return _balance_from_row(row) if row is not None else None

    def list_balances_in_transaction(
        self,
        conn: sqlite3.Connection,
        product_key: str,
        include_archived: bool = False,
    ) -> list[InventoryBalance]:
        """Read balances using a caller-owned write transaction."""
        _require_connection(conn)
        _require_key(product_key, "product_key")
        if not isinstance(include_archived, bool):
            raise _invalid_request("include_archived 必须为布尔值")
        sql = """
            SELECT product_key, style_key, variant_key, on_hand, status,
                   archived_at, revision, updated_at
            FROM inventory_balances
            WHERE product_key = ?
        """
        params: list[object] = [product_key]
        if not include_archived:
            sql += " AND status = 'active'"
        sql += " ORDER BY style_key ASC, variant_key ASC"
        return [
            _balance_from_row(row)
            for row in conn.execute(sql, params).fetchall()
        ]

    def get_movement_by_idempotency_in_transaction(
        self,
        conn: sqlite3.Connection,
        product_key: str,
        style_key: str,
        variant_key: str,
        idempotency_key: str,
    ) -> InventoryMovement | None:
        """Read one movement using a caller-owned write transaction."""
        _require_connection(conn)
        _require_key(product_key, "product_key")
        _require_key(style_key, "style_key")
        _require_key(variant_key, "variant_key")
        _require_key(idempotency_key, "idempotency_key")
        row = conn.execute(
            """
            SELECT movement_id, product_key, style_key, variant_key, delta,
                   direction, quantity_before, quantity_after, reason, note,
                   actor, idempotency_key, occurred_at, revision_after
            FROM inventory_movements
            WHERE product_key = ? AND style_key = ? AND variant_key = ?
              AND idempotency_key = ?
            """,
            (product_key, style_key, variant_key, idempotency_key),
        ).fetchone()
        return _movement_from_row(row) if row is not None else None

    def list_movements(
        self,
        product_key: str,
        style_key: str | None = None,
        variant_key: str | None = None,
        limit: int = 50,
        offset: int = 0,
        occurred_from: str | None = None,
        occurred_to: str | None = None,
    ) -> list[InventoryMovement]:
        clauses, params = _movement_filter_parts(
            product_key,
            style_key,
            variant_key,
            occurred_from,
            occurred_to,
        )
        _validate_pagination(limit, offset)

        with self._read_connection() as connection:
            if connection is None or _read_user_version(connection) == 0:
                return []
            _validate_schema_version(connection, SCHEMA_VERSION)
            params.extend((limit, offset))
            rows = connection.execute(
                f"""
                SELECT movement_id, product_key, style_key, variant_key, delta,
                       direction, quantity_before, quantity_after, reason, note,
                       actor, idempotency_key, occurred_at, revision_after
                FROM inventory_movements
                WHERE {' AND '.join(clauses)}
                ORDER BY occurred_at DESC, movement_id DESC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
            return [_movement_from_row(row) for row in rows]

    def count_movements(
        self,
        product_key: str,
        style_key: str | None = None,
        variant_key: str | None = None,
        occurred_from: str | None = None,
        occurred_to: str | None = None,
    ) -> int:
        """Count movements using the same filters as ``list_movements``."""
        clauses, params = _movement_filter_parts(
            product_key,
            style_key,
            variant_key,
            occurred_from,
            occurred_to,
        )
        with self._read_connection() as connection:
            if connection is None or _read_user_version(connection) == 0:
                return 0
            _validate_schema_version(connection, SCHEMA_VERSION)
            row = connection.execute(
                f"""
                SELECT COUNT(*) AS movement_count
                FROM inventory_movements
                WHERE {' AND '.join(clauses)}
                """,
                params,
            ).fetchone()
            return int(row["movement_count"])

    @contextmanager
    def operation_lock(
        self,
        *,
        exclusive: bool = False,
        timeout: float | None = None,
        create: bool = False,
    ) -> Iterator[None]:
        """Hold the inventory operation lock for one complete operation."""
        if not isinstance(exclusive, bool):
            raise ValueError("exclusive must be a boolean")
        if timeout is None:
            timeout = self.lock_timeout
        if isinstance(timeout, bool) or timeout < 0:
            raise ValueError("timeout must be non-negative")

        if not create and not self.db_path.is_file():
            raise _not_initialized()
        if create:
            try:
                self.inventory_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise _internal_error("无法创建库存目录", exc) from exc

        try:
            lock_file = self.lock_path.open("a+b")
        except OSError as exc:
            raise _internal_error("无法打开库存操作锁", exc) from exc

        lock_flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        acquired = False
        deadline = time.monotonic() + float(timeout)
        try:
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), lock_flags | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise _internal_error("无法获取库存操作锁", exc) from exc
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _concurrency_error() from exc
                    time.sleep(min(0.01, remaining))

            yield
        finally:
            if acquired:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_file.close()
            else:
                lock_file.close()

    def backup_to(self, destination_path: str | os.PathLike[str]) -> Path:
        """Create a consistent SQLite snapshot at a new destination path.

        The source is read through SQLite's backup API while the repository's
        shared operation lock is held.  Restore code that already owns the
        exclusive lock may call ``_backup_to_assuming_lock`` directly.
        """
        if not self.db_path.is_file():
            raise _not_initialized()

        destination = _resolve_path(destination_path, "destination_path")
        if destination == self.db_path:
            raise _invalid_request("snapshot 目标不得是 live inventory 数据库")
        if destination.exists():
            raise _invalid_request("snapshot 目标必须不存在")
        if not destination.parent.is_dir():
            raise _invalid_request("snapshot 目标父目录必须已存在")

        with self.operation_lock():
            return self._backup_to_assuming_lock(destination)

    snapshot_to = backup_to

    def _backup_to_assuming_lock(self, destination: Path) -> Path:
        """Back up the database without acquiring ``operation_lock``.

        This private helper is intentionally named for callers that already
        hold the required exclusive lock, such as a future restore workflow.
        """
        if not isinstance(destination, Path):
            raise TypeError("destination must be a pathlib.Path")
        if destination == self.db_path:
            raise _invalid_request("snapshot 目标不得是 live inventory 数据库")
        if destination.exists():
            raise _invalid_request("snapshot 目标必须不存在")
        if not destination.parent.is_dir():
            raise _invalid_request("snapshot 目标父目录必须已存在")
        if not self.db_path.is_file():
            raise _not_initialized()

        source: sqlite3.Connection | None = None
        target: sqlite3.Connection | None = None
        destination_reserved = False
        completed = False
        try:
            source = self._connect_read()
            query_only = source.execute("PRAGMA query_only").fetchone()
            if query_only is None or int(query_only[0]) != 1:
                raise _integrity_error("库存 snapshot source 必须为 query-only")

            version = _read_user_version(source)
            _ensure_supported_version(version)
            _validate_schema_version(source, version)

            try:
                descriptor = os.open(
                    destination,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError as exc:
                raise _invalid_request("snapshot 目标必须不存在") from exc
            except OSError as exc:
                raise _internal_error("无法创建库存 snapshot 目标", exc) from exc
            destination_reserved = True
            os.close(descriptor)

            target = sqlite3.connect(
                str(destination),
                isolation_level=None,
                timeout=self.busy_timeout_ms / 1000,
            )
            source.backup(target)
            target_version = _read_user_version(target)
            if target_version != SCHEMA_VERSION:
                raise _integrity_error("库存 snapshot schema 版本不匹配")
            completed = True
            return destination
        except InventoryError:
            raise
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
            raise _integrity_error("创建库存 snapshot 失败", exc) from exc
        finally:
            if target is not None:
                target.close()
            if source is not None:
                source.close()
            if destination_reserved and not completed:
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass

    def _require_same_filesystem(self, other_path: Path) -> None:
        """Require ``other_path`` to live on the same device as the inventory dir.

        Assumes the caller holds the exclusive operation lock.  Restore calls
        this as its first live gate so a cross-device staging can never create
        a pre-restore backup or touch the live database.
        """
        if not isinstance(other_path, Path):
            raise TypeError("other_path must be a pathlib.Path")
        try:
            inventory_device = os.stat(self.inventory_dir).st_dev
            other_device = os.stat(other_path).st_dev
        except OSError as exc:
            raise _internal_error("无法读取库存文件系统设备信息", exc) from exc
        if inventory_device != other_device:
            raise _integrity_error("restore staging 与库存目录不在同一文件系统")

    def _checkpoint_wal(self) -> None:
        """TRUNCATE-checkpoint the live WAL and require a fully idle checkpoint.

        Assumes the caller holds the exclusive operation lock.  Raises when the
        checkpoint reports a busy connection so restore aborts before it can
        replace the live database.
        """
        if not self.db_path.is_file():
            raise _not_initialized()
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect_write(create=False)
            _configure_write_connection(connection, self.busy_timeout_ms)
            row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row is None or int(row[0]) != 0:
                raise _integrity_error("库存 WAL checkpoint 未完成")
        except InventoryError:
            raise
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
            raise _integrity_error("库存 WAL checkpoint 失败", exc) from exc
        finally:
            if connection is not None:
                connection.close()

    def _remove_sidecars(self) -> None:
        """Remove the ``-wal`` and ``-shm`` sidecars next to the live database.

        Assumes the caller holds the exclusive operation lock.  The inventory
        directory is durable-fsynced after the removal.
        """
        for sidecar in (Path(f"{self.db_path}-wal"), Path(f"{self.db_path}-shm")):
            if not sidecar.exists():
                continue
            try:
                sidecar.unlink()
            except OSError as exc:
                raise _integrity_error("删除库存 WAL sidecar 失败", exc) from exc
        self._fsync_directory(self.inventory_dir)

    def _fsync_directory(self, directory: Path) -> None:
        """Durably fsync one directory so earlier renames and removals survive.

        Assumes the caller holds the exclusive operation lock.
        """
        try:
            descriptor = os.open(directory, os.O_RDONLY)
        except OSError as exc:
            raise _internal_error("无法打开目录以持久化", exc) from exc
        try:
            os.fsync(descriptor)
        except OSError as exc:
            raise _integrity_error("库存目录 fsync 失败", exc) from exc
        finally:
            os.close(descriptor)

    def _replace_db_file(self, source: Path) -> None:
        """Atomically replace the live database path with ``source`` via os.replace.

        Assumes the caller holds the exclusive operation lock.  This helper only
        performs the replace; the caller separately fsyncs the inventory
        directory so it always knows whether the replacement already happened.
        """
        if not isinstance(source, Path):
            raise TypeError("source must be a pathlib.Path")
        if source == self.db_path:
            raise _invalid_request("replace 源不得是 live inventory 数据库")
        if not source.is_file():
            raise _integrity_error("replace 源必须存在")
        try:
            os.replace(source, self.db_path)
        except OSError as exc:
            raise _integrity_error("替换库存数据库失败", exc) from exc

    def _delete_db(self) -> None:
        """Delete the live database and its sidecars (empty-target rollback).

        Assumes the caller holds the exclusive operation lock.
        """
        for path in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            if not path.exists():
                continue
            try:
                path.unlink()
            except OSError as exc:
                raise _integrity_error("删除库存数据库失败", exc) from exc
        self._fsync_directory(self.inventory_dir)

    def _snapshot_copy_to(self, snapshot_path: Path, destination: Path) -> None:
        """Create a fresh SQLite file at ``destination`` from a verified snapshot.

        Assumes the caller holds the exclusive operation lock.  Uses the SQLite
        backup API (never shutil/copy) and detects source changes during the
        copy with digests before and after.
        """
        if not isinstance(destination, Path):
            raise TypeError("destination must be a pathlib.Path")
        if destination == self.db_path:
            raise _invalid_request("snapshot 目标不得是 live inventory 数据库")
        if destination.exists():
            raise _invalid_request("snapshot 目标必须不存在")
        if not destination.parent.is_dir():
            raise _invalid_request("snapshot 目标父目录必须已存在")
        source_before = _file_digest(snapshot_path)
        source: sqlite3.Connection | None = None
        target: sqlite3.Connection | None = None
        destination_reserved = False
        completed = False
        try:
            source = _open_immutable_snapshot(snapshot_path)
            try:
                descriptor = os.open(
                    destination,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError as exc:
                raise _invalid_request("snapshot 目标必须不存在") from exc
            except OSError as exc:
                raise _internal_error("无法创建库存 snapshot 目标", exc) from exc
            destination_reserved = True
            os.close(descriptor)

            target = sqlite3.connect(
                str(destination),
                isolation_level=None,
                timeout=self.busy_timeout_ms / 1000,
            )
            # Schema validation reads columns by name, so the rollback target
            # must expose rows as mapping-style before validation runs.
            target.row_factory = sqlite3.Row
            source.backup(target)
            target_version = _read_user_version(target)
            _ensure_supported_version(target_version)
            _validate_schema_version(target, target_version)
            completed = True
        except InventoryError:
            raise
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
            raise _integrity_error("复制库存 snapshot 失败", exc) from exc
        finally:
            if target is not None:
                target.close()
            if source is not None:
                source.close()
            if destination_reserved and not completed:
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass
        source_after = _file_digest(snapshot_path)
        if source_after != source_before:
            raise _integrity_error("restore snapshot 在复制期间发生变化")

    def _rollback_from_snapshot(self, snapshot_path: Path, staging_path: Path) -> None:
        """Replace the live database with a consistent copy of a snapshot.

        Assumes the caller holds the exclusive operation lock.  The copy is made
        with the SQLite backup API into ``staging_path``, validated, and then
        installed with os.replace; the inventory directory is fsynced afterwards.
        """
        self._snapshot_copy_to(snapshot_path, staging_path)
        self._remove_sidecars()
        self._replace_db_file(staging_path)
        self._fsync_directory(self.inventory_dir)

    @contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection | None]:
        if not self.db_path.is_file():
            yield None
            return

        with self.operation_lock():
            if not self.db_path.is_file():
                yield None
                return
            connection: sqlite3.Connection | None = None
            try:
                connection = self._connect_read()
                version = _read_user_version(connection)
                _ensure_supported_version(version)
                yield connection
            except InventoryError:
                raise
            except (sqlite3.DatabaseError, ValueError, TypeError) as exc:
                raise _integrity_error("读取库存数据库失败", exc) from exc
            finally:
                if connection is not None:
                    connection.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection | None]:
        """Expose the locked read connection for repository-internal callers."""
        with self._read_connection() as connection:
            yield connection

    @contextmanager
    def raw_read_connection(self) -> Iterator[sqlite3.Connection | None]:
        """Yield a query-only connection without validating the schema.

        Integrity tooling needs to inspect malformed and future-version
        databases without routing rows through strict domain constructors.
        This context is intentionally read-only and never initializes storage.
        """
        if not self.db_path.is_file():
            yield None
            return

        with self.operation_lock():
            if not self.db_path.is_file():
                yield None
                return
            connection: sqlite3.Connection | None = None
            try:
                connection = self._connect_read()
                yield connection
            finally:
                if connection is not None:
                    connection.close()

    @contextmanager
    def write_transaction(self, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
        """Yield a transaction connection without opening nested transactions."""
        if not isinstance(initialize, bool):
            raise ValueError("initialize must be a boolean")
        if not initialize and not self.db_path.is_file():
            raise _not_initialized()

        with self.operation_lock(create=initialize):
            if not initialize and not self.db_path.is_file():
                raise _not_initialized()
            connection: sqlite3.Connection | None = None
            body_raised = False
            try:
                connection = self._connect_write(create=initialize)
                _configure_write_connection(connection, self.busy_timeout_ms)
                current_version = _read_user_version(connection)
                _ensure_supported_version(current_version)
                if not initialize and current_version == 0:
                    raise _not_initialized()
                _enable_wal(connection)
                connection.execute("BEGIN IMMEDIATE")
                if initialize:
                    _migrate(connection, current_version)
                else:
                    _validate_schema_version(connection, SCHEMA_VERSION)

                try:
                    yield connection
                except BaseException:
                    body_raised = True
                    raise
                connection.commit()
            except InventoryError:
                if connection is not None:
                    connection.rollback()
                raise
            except sqlite3.DatabaseError as exc:
                if connection is not None:
                    connection.rollback()
                if body_raised:
                    raise
                raise _integrity_error("写入库存数据库失败", exc) from exc
            except BaseException:
                if connection is not None:
                    connection.rollback()
                raise
            finally:
                if connection is not None:
                    connection.close()

    def insert_balance(self, conn: sqlite3.Connection, balance: InventoryBalance) -> None:
        _require_connection(conn)
        if not isinstance(balance, InventoryBalance):
            raise TypeError("balance must be an InventoryBalance")
        conn.execute(
            """
            INSERT INTO inventory_balances (
                product_key, style_key, variant_key, on_hand, status,
                archived_at, revision, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                balance.product_key,
                balance.style_key,
                balance.variant_key,
                balance.on_hand,
                balance.status,
                balance.archived_at,
                balance.revision,
                balance.updated_at,
            ),
        )

    def update_balance_cas(
        self,
        conn: sqlite3.Connection,
        balance: InventoryBalance,
        expected_revision: int,
    ) -> bool:
        _require_connection(conn)
        if not isinstance(balance, InventoryBalance):
            raise TypeError("balance must be an InventoryBalance")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
            raise TypeError("expected_revision must be an integer")
        if expected_revision <= 0:
            raise ValueError("expected_revision must be positive")
        cursor = conn.execute(
            """
            UPDATE inventory_balances
            SET on_hand = ?, status = ?, archived_at = ?, revision = ?, updated_at = ?
            WHERE product_key = ? AND style_key = ? AND variant_key = ?
              AND revision = ?
            """,
            (
                balance.on_hand,
                balance.status,
                balance.archived_at,
                balance.revision,
                balance.updated_at,
                balance.product_key,
                balance.style_key,
                balance.variant_key,
                expected_revision,
            ),
        )
        return cursor.rowcount == 1

    def insert_movement(self, conn: sqlite3.Connection, movement: InventoryMovement) -> None:
        _require_connection(conn)
        if not isinstance(movement, InventoryMovement):
            raise TypeError("movement must be an InventoryMovement")
        conn.execute(
            """
            INSERT INTO inventory_movements (
                movement_id, product_key, style_key, variant_key, delta, direction,
                quantity_before, quantity_after, reason, note, actor,
                idempotency_key, occurred_at, revision_after
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                movement.movement_id,
                movement.product_key,
                movement.style_key,
                movement.variant_key,
                movement.delta,
                movement.direction.value,
                movement.quantity_before,
                movement.quantity_after,
                movement.reason.value,
                movement.note,
                movement.actor,
                movement.idempotency_key,
                movement.occurred_at,
                movement.revision_after,
            ),
        )

    def _connect_read(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            f"{self.db_path.as_uri()}?mode=ro",
            uri=True,
            isolation_level=None,
            timeout=self.busy_timeout_ms / 1000,
        )
        _configure_read_connection(connection, self.busy_timeout_ms)
        return connection

    def _connect_write(self, *, create: bool) -> sqlite3.Connection:
        if create:
            return sqlite3.connect(
                str(self.db_path),
                isolation_level=None,
                timeout=self.busy_timeout_ms / 1000,
            )
        return sqlite3.connect(
            f"{self.db_path.as_uri()}?mode=rw",
            uri=True,
            isolation_level=None,
            timeout=self.busy_timeout_ms / 1000,
        )


def _resolve_path(value: str | os.PathLike[str], field_name: str) -> Path:
    try:
        raw = os.fspath(value)
        if isinstance(raw, bytes):
            raise TypeError
        return Path(raw).expanduser().resolve(strict=False)
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a valid path") from exc


def _file_digest(path: Path) -> tuple[int, str]:
    """Return ``(size, sha256)`` for one file without exposing its path."""
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
    except OSError as exc:
        raise _integrity_error("库存 snapshot 文件无法读取", exc) from exc
    return size, digest.hexdigest()


def _open_immutable_snapshot(path: Path) -> sqlite3.Connection:
    """Open one snapshot file immutable and query-only."""
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode=ro&immutable=1",
            uri=True,
            isolation_level=None,
        )
        connection.execute("PRAGMA query_only = ON")
        query_only = connection.execute("PRAGMA query_only").fetchone()
        if query_only is None or int(query_only[0]) != 1:
            raise sqlite3.DatabaseError("snapshot connection is not query-only")
        return connection
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError):
        if connection is not None:
            connection.close()
        raise


def _require_key(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid_request(f"{field_name} 必须为非空字符串")
    return value


def _validate_pagination(limit: object, offset: object) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise _invalid_request("limit 必须在 1 到 200 之间")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise _invalid_request("offset 必须为非负整数")


def _movement_filter_parts(
    product_key: str,
    style_key: str | None,
    variant_key: str | None,
    occurred_from: str | None,
    occurred_to: str | None,
) -> tuple[list[str], list[object]]:
    _require_key(product_key, "product_key")
    if style_key is not None:
        _require_key(style_key, "style_key")
    if variant_key is not None:
        _require_key(variant_key, "variant_key")
    if occurred_from is not None:
        _require_key(occurred_from, "occurred_from")
    if occurred_to is not None:
        _require_key(occurred_to, "occurred_to")

    clauses = ["product_key = ?"]
    params: list[object] = [product_key]
    if style_key is not None:
        clauses.append("style_key = ?")
        params.append(style_key)
    if variant_key is not None:
        clauses.append("variant_key = ?")
        params.append(variant_key)
    if occurred_from is not None:
        clauses.append("occurred_at >= ?")
        params.append(occurred_from)
    if occurred_to is not None:
        clauses.append("occurred_at <= ?")
        params.append(occurred_to)
    return clauses, params


def _require_connection(connection: object) -> None:
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("conn must be a sqlite3.Connection")


def _read_user_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("PRAGMA user_version").fetchone()
    if row is None:
        raise _integrity_error("无法读取库存 schema 版本")
    return int(row[0])


def _ensure_supported_version(version: int) -> None:
    if version not in (0, SCHEMA_VERSION):
        raise _integrity_error(
            "不支持的库存 schema 版本",
            details={"user_version": version, "supported_version": SCHEMA_VERSION},
        )


def _migrate(connection: sqlite3.Connection, current_version: int) -> None:
    if current_version == 0:
        connection.execute(_BALANCE_TABLE_SQL)
        connection.execute(_MOVEMENT_TABLE_SQL)
        for statement in _INDEX_SQL:
            connection.execute(statement)
        _validate_schema_version(connection, SCHEMA_VERSION, allow_unversioned=True)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return
    _validate_schema_version(connection, SCHEMA_VERSION)


def _validate_schema_version(
    connection: sqlite3.Connection,
    version: int,
    *,
    allow_unversioned: bool = False,
) -> None:
    if version == 0 and allow_unversioned:
        expected_version = 0
    else:
        expected_version = SCHEMA_VERSION
    if version not in (expected_version, SCHEMA_VERSION):
        _ensure_supported_version(version)
    if version == 0 and not allow_unversioned:
        raise _not_initialized()

    if not _table_exists(connection, "inventory_balances"):
        raise _integrity_error("缺少 inventory_balances 表")
    if not _table_exists(connection, "inventory_movements"):
        raise _integrity_error("缺少 inventory_movements 表")
    if _table_columns(connection, "inventory_balances") != _BALANCE_COLUMNS:
        raise _integrity_error("inventory_balances 列定义不匹配")
    if _table_columns(connection, "inventory_movements") != _MOVEMENT_COLUMNS:
        raise _integrity_error("inventory_movements 列定义不匹配")

    balance_pk = tuple(
        row["name"]
        for row in connection.execute("PRAGMA table_info('inventory_balances')")
        if row["pk"]
    )
    if balance_pk != _BALANCE_IDENTITY:
        raise _integrity_error("inventory_balances 复合主键不匹配")

    fk_groups: dict[int, list[tuple[int, str, str, str]]] = {}
    for row in connection.execute("PRAGMA foreign_key_list('inventory_movements')"):
        fk_groups.setdefault(row["id"], []).append(
            (row["seq"], row["table"], row["from"], row["to"])
        )
    expected_fk = [
        (sequence, "inventory_balances", source, target)
        for sequence, (source, target) in enumerate(
            zip(_BALANCE_IDENTITY, _BALANCE_IDENTITY)
        )
    ]
    has_ordered_composite_fk = any(
        sorted(rows, key=lambda item: item[0]) == expected_fk
        for rows in fk_groups.values()
    )
    if not has_ordered_composite_fk:
        raise _integrity_error("inventory_movements 复合外键不匹配")

    index_names = {
        row["name"]
        for row in connection.execute("PRAGMA index_list('inventory_movements')")
    }
    if not {
        "idx_inventory_movements_product_occurred",
        "idx_inventory_movements_variant",
    }.issubset(index_names):
        raise _integrity_error("inventory_movements 索引定义不完整")

    unique_identity_found = False
    for row in connection.execute("PRAGMA index_list('inventory_movements')"):
        if not row["unique"]:
            continue
        index_columns = tuple(
            index_row["name"]
            for index_row in connection.execute(
                f"PRAGMA index_info('{row['name']}')"
            )
        )
        if index_columns == _MOVEMENT_IDENTITY:
            unique_identity_found = True
            break
    if not unique_identity_found:
        raise _integrity_error("inventory_movements 幂等唯一约束缺失")


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(connection: sqlite3.Connection, table_name: str) -> tuple[str, ...]:
    return tuple(
        row["name"]
        for row in connection.execute(f"PRAGMA table_info('{table_name}')")
    )


def _configure_read_connection(connection: sqlite3.Connection, timeout_ms: int) -> None:
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {timeout_ms}")
    connection.execute("PRAGMA query_only = ON")


def _configure_write_connection(connection: sqlite3.Connection, timeout_ms: int) -> None:
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {timeout_ms}")


def _enable_wal(connection: sqlite3.Connection) -> None:
    row = connection.execute("PRAGMA journal_mode = WAL").fetchone()
    if row is None or str(row[0]).lower() != "wal":
        raise _integrity_error("库存数据库未启用 WAL")


def _balance_from_row(row: Mapping[str, object]) -> InventoryBalance:
    return InventoryBalance(
        product_key=row["product_key"],  # type: ignore[arg-type]
        style_key=row["style_key"],  # type: ignore[arg-type]
        variant_key=row["variant_key"],  # type: ignore[arg-type]
        on_hand=row["on_hand"],  # type: ignore[arg-type]
        status=row["status"],  # type: ignore[arg-type]
        archived_at=row["archived_at"],  # type: ignore[arg-type]
        revision=row["revision"],  # type: ignore[arg-type]
        updated_at=row["updated_at"],  # type: ignore[arg-type]
    )


def _movement_from_row(row: Mapping[str, object]) -> InventoryMovement:
    return InventoryMovement(
        movement_id=row["movement_id"],  # type: ignore[arg-type]
        product_key=row["product_key"],  # type: ignore[arg-type]
        style_key=row["style_key"],  # type: ignore[arg-type]
        variant_key=row["variant_key"],  # type: ignore[arg-type]
        delta=row["delta"],  # type: ignore[arg-type]
        direction=row["direction"],  # type: ignore[arg-type]
        reason=row["reason"],  # type: ignore[arg-type]
        quantity_before=row["quantity_before"],  # type: ignore[arg-type]
        quantity_after=row["quantity_after"],  # type: ignore[arg-type]
        note=row["note"],  # type: ignore[arg-type]
        actor=row["actor"],  # type: ignore[arg-type]
        idempotency_key=row["idempotency_key"],  # type: ignore[arg-type]
        occurred_at=row["occurred_at"],  # type: ignore[arg-type]
        revision_after=row["revision_after"],  # type: ignore[arg-type]
    )


def _invalid_request(message: str) -> InventoryError:
    return InventoryError("invalid_request", message)


def _not_initialized() -> InventoryError:
    return InventoryError("inventory_not_initialized", "库存尚未初始化")


def _concurrency_error() -> InventoryError:
    return InventoryError("concurrency_conflict", "库存操作锁获取超时")


def _integrity_error(
    message: str,
    cause: BaseException | None = None,
    *,
    details: Mapping[str, object] | None = None,
) -> InventoryError:
    error = InventoryError("inventory_integrity_error", message, details)
    if cause is not None:
        error.__cause__ = cause
    return error


def _internal_error(message: str, cause: BaseException | None = None) -> InventoryError:
    error = InventoryError("internal_error", message)
    if cause is not None:
        error.__cause__ = cause
    return error


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "DEFAULT_LOCK_TIMEOUT_SECONDS",
    "INVENTORY_SCHEMA_VERSION",
    "InventoryRepository",
    "SCHEMA_VERSION",
]
