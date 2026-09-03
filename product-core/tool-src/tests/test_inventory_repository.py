from __future__ import annotations

import hashlib
import multiprocessing
import sqlite3
import time
from pathlib import Path

import pytest

from core.inventory.models import Direction, InventoryBalance, InventoryError, InventoryMovement, Reason
from runtime.inventory_repository import InventoryRepository, SCHEMA_VERSION


def _balance(
    *,
    product_key: str = "p1",
    style_key: str = "style-a",
    variant_key: str = "red-m",
    on_hand: int = 5,
    status: str = "active",
    archived_at: str | None = None,
    revision: int = 1,
    updated_at: str = "2026-08-31T00:00:00Z",
) -> InventoryBalance:
    return InventoryBalance(
        product_key,
        style_key,
        variant_key,
        on_hand,
        status,
        archived_at,
        revision,
        updated_at,
    )


def _movement(
    *,
    movement_id: str = "m1",
    product_key: str = "p1",
    style_key: str = "style-a",
    variant_key: str = "red-m",
    delta: int = 2,
    direction: Direction = Direction.INCREASE,
    before: int = 5,
    after: int = 7,
    reason: Reason = Reason.PURCHASE_RECEIPT,
    note: str | None = None,
    actor: str = "tester",
    idempotency_key: str = "idem-1",
    occurred_at: str = "2026-08-31T00:00:00Z",
    revision_after: int = 2,
) -> InventoryMovement:
    return InventoryMovement(
        movement_id,
        product_key,
        style_key,
        variant_key,
        delta,
        direction,
        reason,
        before,
        after,
        note,
        actor,
        idempotency_key,
        occurred_at,
        revision_after,
    )


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / "workspace" / "state" / "inventory" / "inventory.sqlite3"


def test_reads_of_missing_database_do_not_create_storage(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    repository = InventoryRepository(db_path=db_path)

    assert repository.get_schema_version() is None
    assert repository.is_initialized() is False
    assert repository.get_balance("p1", "style-a", "red-m") is None
    assert repository.list_balances("p1") == []
    assert repository.get_movement_by_idempotency("p1", "style-a", "red-m", "i") is None
    assert repository.list_movements("p1") == []
    assert not db_path.parent.exists()
    assert not db_path.exists()
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()
    assert not repository.lock_path.exists()


def test_count_movements_uses_filters_and_does_not_initialize_missing_db(tmp_path: Path) -> None:
    missing = InventoryRepository(db_path=_db_path(tmp_path / "missing"))
    assert missing.count_movements("p1") == 0
    assert not missing.db_path.parent.exists()
    assert not missing.lock_path.exists()

    repository = InventoryRepository(db_path=_db_path(tmp_path))
    repository.initialize()
    with repository.write_transaction() as connection:
        repository.insert_balance(connection, _balance())
        repository.insert_balance(
            connection,
            _balance(style_key="style-b", variant_key="blue-m"),
        )
        repository.insert_movement(
            connection,
            _movement(
                movement_id="m-old",
                idempotency_key="old",
                occurred_at="2026-08-30T00:00:00Z",
            ),
        )
        repository.insert_movement(
            connection,
            _movement(
                movement_id="m-new",
                idempotency_key="new",
                occurred_at="2026-08-31T00:00:00Z",
            ),
        )
        repository.insert_movement(
            connection,
            _movement(
                movement_id="m-other",
                style_key="style-b",
                variant_key="blue-m",
                idempotency_key="other",
                occurred_at="2026-08-31T00:00:00Z",
            ),
        )

    assert repository.count_movements("p1") == 3
    assert repository.count_movements("p1", style_key="style-a") == 2
    assert repository.count_movements("p1", variant_key="blue-m") == 1
    assert repository.count_movements(
        "p1",
        occurred_from="2026-08-31T00:00:00Z",
        occurred_to="2026-08-31T23:59:59Z",
    ) == 2
    with pytest.raises(InventoryError) as caught:
        repository.count_movements("p1", occurred_from="")
    assert caught.value.code == "invalid_request"


def test_constructor_paths_are_resolved_and_mutually_exclusive(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace" / ".." / "workspace"
    repository = InventoryRepository(workspace_dir=workspace)
    assert repository.db_path == (workspace.resolve() / "state/inventory/inventory.sqlite3")

    with pytest.raises(ValueError):
        InventoryRepository(db_path=tmp_path / "a", workspace_dir=tmp_path / "b")


def test_initialize_creates_schema_wal_and_is_idempotent(tmp_path: Path) -> None:
    repository = InventoryRepository(db_path=_db_path(tmp_path))

    repository.initialize()
    assert repository.db_path.is_file()
    assert repository.lock_path.is_file()
    assert repository.get_schema_version() == SCHEMA_VERSION
    assert repository.is_initialized()
    with sqlite3.connect(repository.db_path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1

    before = repository.db_path.read_bytes()
    repository.initialize()
    assert repository.get_schema_version() == 1
    assert repository.db_path.read_bytes() == before


def test_schema_columns_indexes_and_constraints(tmp_path: Path) -> None:
    repository = InventoryRepository(db_path=_db_path(tmp_path))
    repository.initialize()

    with sqlite3.connect(repository.db_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        balance_columns = [row[1] for row in connection.execute("PRAGMA table_info(inventory_balances)")]
        movement_columns = [row[1] for row in connection.execute("PRAGMA table_info(inventory_movements)")]
        assert balance_columns == [
            "product_key", "style_key", "variant_key", "on_hand",
            "status", "archived_at", "revision", "updated_at",
        ]
        assert movement_columns == [
            "movement_id", "product_key", "style_key", "variant_key", "delta",
            "direction", "quantity_before", "quantity_after", "reason", "note",
            "actor", "idempotency_key", "occurred_at", "revision_after",
        ]
        assert {row[1] for row in connection.execute("PRAGMA index_list(inventory_movements)")} >= {
            "idx_inventory_movements_product_occurred",
            "idx_inventory_movements_variant",
        }

        connection.execute(
            "INSERT INTO inventory_balances VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("p1", "style-a", "red-m", 5, "active", None, 1, "t"),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO inventory_balances VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("p1", "style-a", "red-m", -1, "active", None, 1, "t"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO inventory_balances VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("p1", "style-b", "blue-m", 0, "active", "t", 1, "t"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO inventory_balances VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("p1", "style-b", "blue-m", 0, "archived", None, 1, "t"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO inventory_balances VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("p1", "style-b", "blue-m", 0, "active", None, 0, "t"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO inventory_movements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("bad", "p1", "style-a", "red-m", 0, "increase", 5, 5,
                 "purchase_receipt", None, "tester", "bad", "t", 1),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO inventory_movements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("bad", "p1", "style-a", "red-m", 2, "increase", 5, 6,
                 "purchase_receipt", None, "tester", "bad-2", "t", 1),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO inventory_movements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("orphan", "p1", "style-a", "missing", 1, "increase", 0, 1,
                 "other", None, "tester", "orphan", "t", 1),
            )


def test_write_primitives_map_rows_and_cas(tmp_path: Path) -> None:
    repository = InventoryRepository(db_path=_db_path(tmp_path))
    repository.initialize()
    balance = _balance()
    movement = _movement()
    with repository.write_transaction() as connection:
        repository.insert_balance(connection, balance)
        repository.insert_movement(connection, movement)
        assert repository.update_balance_cas(
            connection,
            _balance(on_hand=7, revision=2),
            expected_revision=1,
        )

    assert repository.get_balance("p1", "style-a", "red-m") == _balance(on_hand=7, revision=2)
    assert repository.get_movement_by_idempotency("p1", "style-a", "red-m", "idem-1") == movement
    assert repository.update_balance_cas  # public CAS primitive exists
    assert not hasattr(repository, "update_movement")
    assert not hasattr(repository, "delete_movement")


def test_movement_unique_identity_and_rollback(tmp_path: Path) -> None:
    repository = InventoryRepository(db_path=_db_path(tmp_path))
    repository.initialize()
    with repository.write_transaction() as connection:
        repository.insert_balance(connection, _balance())
        repository.insert_movement(connection, _movement())

    with pytest.raises(sqlite3.IntegrityError):
        with repository.write_transaction() as connection:
            repository.insert_movement(connection, _movement(movement_id="m2"))
    assert repository.list_movements("p1") == [_movement()]

    with pytest.raises(RuntimeError):
        with repository.write_transaction() as connection:
            repository.insert_movement(connection, _movement(movement_id="m3", idempotency_key="i3"))
            raise RuntimeError("rollback")
    assert repository.get_movement_by_idempotency("p1", "style-a", "red-m", "i3") is None


def test_list_filters_order_and_pagination(tmp_path: Path) -> None:
    repository = InventoryRepository(db_path=_db_path(tmp_path))
    repository.initialize()
    with repository.write_transaction() as connection:
        repository.insert_balance(connection, _balance())
        repository.insert_balance(connection, _balance(style_key="style-b", variant_key="blue-m"))
        for movement in (
            _movement(movement_id="a", idempotency_key="a", occurred_at="2026-08-31T01:00:00Z"),
            _movement(movement_id="z", idempotency_key="z", occurred_at="2026-08-31T01:00:00Z"),
            _movement(movement_id="b", idempotency_key="b", occurred_at="2026-08-30T01:00:00Z"),
        ):
            repository.insert_movement(connection, movement)

    assert [item.movement_id for item in repository.list_movements("p1")] == ["z", "a", "b"]
    assert [item.movement_id for item in repository.list_movements("p1", limit=2, offset=1)] == ["a", "b"]
    assert [item.movement_id for item in repository.list_movements(
        "p1", occurred_from="2026-08-31T00:00:00Z", occurred_to="2026-08-31T23:59:59Z"
    )] == ["z", "a"]
    assert repository.list_movements("p1", style_key="style-a", variant_key="red-m")[0].movement_id == "z"
    assert [item.variant_key for item in repository.list_balances("p1")] == ["red-m", "blue-m"]
    with repository.write_transaction() as connection:
        repository.insert_balance(connection, _balance(style_key="style-c", variant_key="green-m", status="archived", archived_at="t"))
    assert len(repository.list_balances("p1", include_archived=True)) == 3

    for kwargs in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
        with pytest.raises(InventoryError) as caught:
            repository.list_movements("p1", **kwargs)
        assert caught.value.code == "invalid_request"


def test_unknown_higher_schema_version_is_rejected(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA user_version = 2")
    repository = InventoryRepository(db_path=db_path)

    with pytest.raises(InventoryError) as caught:
        repository.get_schema_version()
    assert caught.value.code == "inventory_integrity_error"
    with pytest.raises(InventoryError) as caught:
        repository.initialize()
    assert caught.value.code == "inventory_integrity_error"


def test_malformed_v1_independent_foreign_keys_are_rejected(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE inventory_balances (
                product_key TEXT NOT NULL,
                style_key TEXT NOT NULL,
                variant_key TEXT NOT NULL,
                on_hand INTEGER NOT NULL,
                status TEXT NOT NULL,
                archived_at TEXT,
                revision INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (product_key, style_key, variant_key)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE inventory_movements (
                movement_id TEXT NOT NULL PRIMARY KEY,
                product_key TEXT NOT NULL,
                style_key TEXT NOT NULL,
                variant_key TEXT NOT NULL,
                delta INTEGER NOT NULL,
                direction TEXT NOT NULL,
                quantity_before INTEGER NOT NULL,
                quantity_after INTEGER NOT NULL,
                reason TEXT NOT NULL,
                note TEXT,
                actor TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                revision_after INTEGER NOT NULL,
                UNIQUE (product_key, style_key, variant_key, idempotency_key),
                FOREIGN KEY (product_key) REFERENCES inventory_balances(product_key),
                FOREIGN KEY (style_key) REFERENCES inventory_balances(style_key),
                FOREIGN KEY (variant_key) REFERENCES inventory_balances(variant_key)
            )
            """
        )
        connection.execute(
            "CREATE INDEX idx_inventory_movements_product_occurred "
            "ON inventory_movements (product_key, occurred_at DESC, movement_id DESC)"
        )
        connection.execute(
            "CREATE INDEX idx_inventory_movements_variant "
            "ON inventory_movements (product_key, style_key, variant_key, occurred_at DESC, movement_id DESC)"
        )
        connection.execute("PRAGMA user_version = 1")
    repository = InventoryRepository(db_path=db_path)

    with pytest.raises(InventoryError) as caught:
        repository.is_initialized()
    assert caught.value.code == "inventory_integrity_error"


def _hold_exclusive_lock(lock_path: str, ready: multiprocessing.synchronize.Event, release: multiprocessing.synchronize.Event) -> None:
    with open(lock_path, "a+b") as lock_file:
        import fcntl
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        ready.set()
        release.wait(5)


def _hold_write_transaction(
    db_path: str,
    ready: multiprocessing.synchronize.Event,
    release: multiprocessing.synchronize.Event,
) -> None:
    repository = InventoryRepository(db_path=db_path, lock_timeout=0.2)
    with repository.write_transaction():
        ready.set()
        release.wait(5)


def _try_restore_lock(
    db_path: str,
    result: multiprocessing.queues.Queue,
) -> None:
    repository = InventoryRepository(db_path=db_path, lock_timeout=0.05)
    try:
        with repository.operation_lock(exclusive=True, timeout=0.05):
            result.put("acquired")
    except InventoryError as exc:
        result.put(exc.code)


def test_shared_operation_lock_blocks_exclusive_lock(tmp_path: Path) -> None:
    repository = InventoryRepository(db_path=_db_path(tmp_path), lock_timeout=0.05)
    repository.initialize()
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    release = context.Event()
    process = context.Process(target=_hold_exclusive_lock, args=(str(repository.lock_path), ready, release))
    process.start()
    try:
        assert ready.wait(5)
        with pytest.raises(InventoryError) as caught:
            repository.get_schema_version()
        assert caught.value.code == "concurrency_conflict"
    finally:
        release.set()
        process.join(5)
        assert process.exitcode == 0


def test_write_transaction_holds_shared_lock_for_complete_lifetime(tmp_path: Path) -> None:
    repository = InventoryRepository(db_path=_db_path(tmp_path))
    repository.initialize()
    context = multiprocessing.get_context("spawn")
    write_ready = context.Event()
    release_write = context.Event()
    result = context.Queue()
    writer = context.Process(
        target=_hold_write_transaction,
        args=(str(repository.db_path), write_ready, release_write),
    )
    restore = context.Process(
        target=_try_restore_lock,
        args=(str(repository.db_path), result),
    )
    writer.start()
    try:
        assert write_ready.wait(5)
        restore.start()
        assert result.get(timeout=5) == "concurrency_conflict"
    finally:
        release_write.set()
        writer.join(5)
        restore.join(5)
        if writer.is_alive():
            writer.terminate()
            writer.join(5)
        if restore.is_alive():
            restore.terminate()
            restore.join(5)
    assert writer.exitcode == 0
    assert restore.exitcode == 0


def test_product_json_hash_is_not_changed(tmp_path: Path) -> None:
    product_json = tmp_path / "products" / "p1" / "product.json"
    product_json.parent.mkdir(parents=True)
    product_json.write_text('{"product_key":"p1","inventory":99}\n', encoding="utf-8")
    before = hashlib.sha256(product_json.read_bytes()).hexdigest()

    repository = InventoryRepository(db_path=_db_path(tmp_path))
    repository.initialize()
    with repository.write_transaction() as connection:
        repository.insert_balance(connection, _balance())

    assert hashlib.sha256(product_json.read_bytes()).hexdigest() == before
