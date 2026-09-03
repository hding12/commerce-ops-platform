from __future__ import annotations

import hashlib
import importlib
import multiprocessing
import json
import os
import sqlite3
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

import fcntl
import pytest

from core.inventory.models import Direction, InventoryBalance, InventoryError, Reason
from core.inventory.service import InventoryService
from core.inventory.backup import (
    DATABASE_FILE,
    InventoryBackupManifest,
    InventoryBackupProbe,
    InventoryBackupResult,
    InventoryBackupService,
    InventoryRestoreResult,
    MANIFEST_VERSION,
)
from runtime.inventory_repository import InventoryRepository
from runtime.product_store import CatalogRepository


FIXED_TIME = "2026-09-01T00:00:00.000000Z"


def _product() -> dict[str, object]:
    return {
        "product_key": "p1",
        "catalog_model": {
            "schema_version": "2",
            "product_key": "p1",
            "styles": [
                {
                    "style_key": "style-a",
                    "colors": [
                        {
                            "color_key": "red",
                            "sizes": [
                                {
                                    "size_key": "m",
                                    "variant_key": "red-m",
                                    "axes": {"size": "m"},
                                }
                            ],
                        }
                    ],
                }
            ],
        },
    }


def _repositories(
    tmp_path: Path,
) -> tuple[InventoryService, CatalogRepository, InventoryRepository]:
    products_root = tmp_path / "products"
    product_path = products_root / "p1" / "product.json"
    product_path.parent.mkdir(parents=True)
    product_path.write_text(
        json.dumps(_product()) + "\n", encoding="utf-8"
    )
    catalog = CatalogRepository(products_root)
    inventory = InventoryRepository(
        db_path=tmp_path / "workspace" / "state" / "inventory" / "inventory.sqlite3",
        lock_timeout=0.1,
    )
    service = InventoryService(
        catalog,
        inventory,
        clock=lambda: FIXED_TIME,
        movement_id_factory=lambda: "movement-1",
    )
    return service, catalog, inventory


def _initialized_repository(
    tmp_path: Path,
) -> tuple[InventoryService, CatalogRepository, InventoryRepository]:
    service, catalog, inventory = _repositories(tmp_path)
    reconcile_report = service.reconcile("p1", apply=True)
    assert reconcile_report.blocking is False
    service.adjust(
        "p1",
        "style-a",
        "red-m",
        3,
        Direction.INCREASE,
        Reason.PURCHASE_RECEIPT,
        actor="tester",
        idempotency_key="idem-1",
        expected_revision=1,
    )
    return service, catalog, inventory


def _assert_error(callable_object, code: str) -> None:
    with pytest.raises(InventoryError) as caught:
        callable_object()
    assert caught.value.code == code


def _backup_service(
    inventory: InventoryRepository,
    tmp_path: Path,
    *,
    clock: object = lambda: FIXED_TIME,
    backup_id_factory=None,
    catalog_repository: CatalogRepository | None = None,
    operation_id_factory=None,
) -> InventoryBackupService:
    return InventoryBackupService(
        inventory,
        backup_root=tmp_path / "backups" / "inventory",
        log_root=tmp_path / "logs" / "inventory",
        tmp_root=tmp_path / "tmp" / "inventory",
        clock=clock,  # type: ignore[arg-type]
        backup_id_factory=backup_id_factory,
        catalog_repository=catalog_repository,
        operation_id_factory=operation_id_factory,
    )


def _published_backup(
    tmp_path: Path,
) -> tuple[InventoryBackupService, InventoryBackupResult, Path]:
    _, _, inventory = _initialized_repository(tmp_path)
    service = _backup_service(inventory, tmp_path)
    result = service.backup()
    manifest_path = Path(result.backup_dir) / "manifest.json"
    return service, result, manifest_path


def _hold_exclusive_lock(
    lock_path: str,
    ready: multiprocessing.synchronize.Event,
    release: multiprocessing.synchronize.Event,
) -> None:
    with open(lock_path, "a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        ready.set()
        release.wait(5)


def _hold_shared_lock(
    lock_path: str,
    ready: multiprocessing.synchronize.Event,
    release: multiprocessing.synchronize.Event,
) -> None:
    with open(lock_path, "a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
        ready.set()
        release.wait(5)


class _FailingBackupConnection:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.closed = False

    def execute(self, *args: object, **kwargs: object):
        return self.connection.execute(*args, **kwargs)

    def backup(self, target: sqlite3.Connection) -> None:
        del target
        raise sqlite3.OperationalError("injected backup failure")

    def close(self) -> None:
        self.closed = True
        self.connection.close()


def test_online_wal_snapshot_round_trips_public_inventory_data(tmp_path: Path) -> None:
    service, _, inventory = _repositories(tmp_path)
    reconcile_report = service.reconcile("p1", apply=True)
    assert reconcile_report.blocking is False
    destination_parent = tmp_path / "staging" / "inventory"
    destination_parent.mkdir(parents=True)
    destination = destination_parent / "snapshot.sqlite3"
    guard_connection = sqlite3.connect(inventory.db_path)

    try:
        assert guard_connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        guard_connection.execute("BEGIN")
        guard_connection.execute(
            "SELECT on_hand FROM inventory_balances "
            "WHERE product_key = 'p1' AND style_key = 'style-a' "
            "AND variant_key = 'red-m'"
        ).fetchone()
        service.adjust(
            "p1",
            "style-a",
            "red-m",
            3,
            Direction.INCREASE,
            Reason.PURCHASE_RECEIPT,
            actor="tester",
            idempotency_key="idem-1",
            expected_revision=1,
        )
        live_wal = Path(f"{inventory.db_path}-wal")
        assert live_wal.is_file()
        assert live_wal.stat().st_size > 0
        result = inventory.backup_to(destination)
    finally:
        if guard_connection.in_transaction:
            guard_connection.rollback()
        guard_connection.close()

    assert result == destination
    assert destination.is_file()
    assert not Path(f"{destination}-wal").exists()
    assert not Path(f"{destination}-shm").exists()

    snapshot = InventoryRepository(db_path=destination)
    assert snapshot.get_schema_version() == 1
    balance = snapshot.get_balance("p1", "style-a", "red-m")
    assert balance is not None
    assert balance.on_hand == 3
    assert balance.revision == 2
    movements = snapshot.list_movements("p1")
    assert len(movements) == 1
    assert movements[0].movement_id == "movement-1"
    assert movements[0].delta == 3
    assert movements[0].revision_after == 2


def test_backup_source_connection_is_query_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    destination_parent = tmp_path / "staging"
    destination_parent.mkdir()
    destination = destination_parent / "snapshot.sqlite3"
    original_connect_read = inventory._connect_read

    def tracked_connect_read() -> sqlite3.Connection:
        connection = original_connect_read()
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        return connection

    monkeypatch.setattr(inventory, "_connect_read", tracked_connect_read)
    assert inventory.backup_to(destination) == destination


def test_missing_source_returns_not_initialized_without_storage_side_effects(
    tmp_path: Path,
) -> None:
    inventory = InventoryRepository(
        db_path=tmp_path / "workspace" / "state" / "inventory" / "inventory.sqlite3"
    )
    destination = tmp_path / "staging" / "snapshot.sqlite3"

    _assert_error(lambda: inventory.backup_to(destination), "inventory_not_initialized")

    assert not inventory.inventory_dir.exists()
    assert not inventory.db_path.exists()
    assert not inventory.lock_path.exists()
    assert not destination.parent.exists()
    assert not destination.exists()


def test_destination_parent_must_be_precreated(tmp_path: Path) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    destination = tmp_path / "not-created" / "snapshot.sqlite3"

    _assert_error(lambda: inventory.backup_to(destination), "invalid_request")
    assert not destination.parent.exists()
    assert not destination.exists()


def test_existing_destination_is_not_overwritten(tmp_path: Path) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    destination_parent = tmp_path / "staging"
    destination_parent.mkdir()
    destination = destination_parent / "snapshot.sqlite3"
    original = b"do not overwrite"
    destination.write_bytes(original)

    _assert_error(lambda: inventory.backup_to(destination), "invalid_request")

    assert destination.read_bytes() == original


def test_live_database_cannot_be_used_as_destination(tmp_path: Path) -> None:
    _, _, inventory = _initialized_repository(tmp_path)

    _assert_error(lambda: inventory.backup_to(inventory.db_path), "invalid_request")


def test_assumes_lock_helper_requires_explicit_exclusive_lock(tmp_path: Path) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    destination_parent = tmp_path / "staging"
    destination_parent.mkdir()
    destination = destination_parent / "snapshot.sqlite3"

    with inventory.operation_lock(exclusive=True):
        result = inventory._backup_to_assuming_lock(destination)

    assert result == destination
    assert destination.is_file()


def test_normal_snapshot_conflicts_with_existing_exclusive_holder(tmp_path: Path) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    destination_parent = tmp_path / "staging"
    destination_parent.mkdir()
    destination = destination_parent / "snapshot.sqlite3"
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    release = context.Event()
    process = context.Process(
        target=_hold_exclusive_lock,
        args=(str(inventory.lock_path), ready, release),
    )
    process.start()
    try:
        assert ready.wait(5)
        _assert_error(lambda: inventory.backup_to(destination), "concurrency_conflict")
        assert not destination.exists()
    finally:
        release.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)
    assert process.exitcode == 0


def test_backup_failure_cleans_partial_target_and_source_remains_usable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    destination_parent = tmp_path / "staging"
    destination_parent.mkdir()
    destination = destination_parent / "snapshot.sqlite3"
    original_connect_read = inventory._connect_read
    holder: dict[str, _FailingBackupConnection] = {}

    def failing_connect_read() -> _FailingBackupConnection:
        connection = _FailingBackupConnection(original_connect_read())
        holder["connection"] = connection
        return connection

    monkeypatch.setattr(inventory, "_connect_read", failing_connect_read)
    _assert_error(lambda: inventory.backup_to(destination), "inventory_integrity_error")

    assert not destination.exists()
    assert holder["connection"].closed is True
    monkeypatch.undo()
    assert inventory.get_schema_version() == 1
    assert inventory.count_movements("p1") == 1


def test_unsupported_source_schema_does_not_leave_target(tmp_path: Path) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    with sqlite3.connect(inventory.db_path) as connection:
        connection.execute("PRAGMA user_version = 2")
    destination_parent = tmp_path / "staging"
    destination_parent.mkdir()
    destination = destination_parent / "snapshot.sqlite3"

    _assert_error(lambda: inventory.backup_to(destination), "inventory_integrity_error")
    assert not destination.exists()


def test_probe_and_backup_missing_source_have_no_side_effects(tmp_path: Path) -> None:
    _, _, inventory = _repositories(tmp_path)
    facade = _backup_service(inventory, tmp_path)

    probe = facade.probe()
    assert probe.initialized is False
    assert probe.schema_version is None
    assert _json_round_trip(probe) == probe.to_dict()
    _assert_error(facade.backup, "inventory_not_initialized")

    assert not inventory.db_path.exists()
    assert not inventory.inventory_dir.exists()
    assert not inventory.lock_path.exists()
    assert not facade.backup_root.exists()
    assert not facade.log_root.exists()
    assert not facade.tmp_root.exists()


def test_workspace_repository_derives_backup_paths_without_creating_them(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    inventory = InventoryRepository(workspace_dir=workspace)
    facade = InventoryBackupService(inventory)

    assert facade.backup_root == workspace / "backups" / "inventory"
    assert facade.log_root == workspace / "logs" / "inventory"
    assert facade.tmp_root == workspace / "tmp" / "inventory"
    assert not workspace.exists()


def test_custom_repository_requires_explicit_non_formal_roots(tmp_path: Path) -> None:
    inventory = InventoryRepository(db_path=tmp_path / "custom.sqlite3")

    with pytest.raises(ValueError):
        InventoryBackupService(inventory)

    facade = _backup_service(inventory, tmp_path)
    assert str(tmp_path) in str(facade.backup_root)
    assert "product-core/workspace" not in str(facade.backup_root)


def test_success_publishes_exact_manifest_files_and_safe_log(tmp_path: Path) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    product_path = tmp_path / "products" / "p1" / "product.json"
    product_before = product_path.read_bytes()
    product_hash_before = hashlib.sha256(product_before).hexdigest()
    product_mtime_before = product_path.stat().st_mtime_ns
    facade = _backup_service(inventory, tmp_path)

    result = facade.backup()

    backup_dir = Path(result.backup_dir)
    snapshot_path = backup_dir / DATABASE_FILE
    manifest_path = backup_dir / "manifest.json"
    assert backup_dir.name == "20260901T000000.000000Z"
    assert {path.name for path in backup_dir.iterdir()} == {
        DATABASE_FILE,
        "manifest.json",
    }
    assert result.manifest.database_file == DATABASE_FILE
    assert result.manifest.manifest_version == MANIFEST_VERSION
    assert result.manifest.schema_version == 1
    assert result.manifest.backup_at == FIXED_TIME
    assert result.manifest.file_size == snapshot_path.stat().st_size
    assert result.manifest.sha256 == _sha256(snapshot_path)
    assert json.loads(manifest_path.read_text(encoding="utf-8")) == result.manifest.to_dict()
    assert not Path(f"{snapshot_path}-wal").exists()
    assert not Path(f"{snapshot_path}-shm").exists()

    log_lines = facade.log_path.read_text(encoding="utf-8").splitlines()
    assert len(log_lines) == 1
    log_event = json.loads(log_lines[0])
    assert set(log_event) == {
        "event",
        "status",
        "backup_at",
        "backup_id",
        "schema",
        "size",
        "sha",
    }
    assert log_event == {
        "event": "inventory_backup",
        "status": "success",
        "backup_at": FIXED_TIME,
        "backup_id": result.backup_id,
        "schema": 1,
        "size": result.manifest.file_size,
        "sha": result.manifest.sha256,
    }
    assert str(tmp_path) not in manifest_path.read_text(encoding="utf-8")
    assert str(tmp_path) not in facade.log_path.read_text(encoding="utf-8")
    assert product_path.read_bytes() == product_before
    assert hashlib.sha256(product_path.read_bytes()).hexdigest() == product_hash_before
    assert product_path.stat().st_mtime_ns == product_mtime_before
    assert not facade.tmp_root.exists()
    assert _json_round_trip(result) == result.to_dict()


def test_validate_manifest_round_trip_is_read_only(tmp_path: Path) -> None:
    facade, result, manifest_path = _published_backup(tmp_path)
    snapshot_path = Path(result.snapshot_path)
    manifest_before = manifest_path.read_bytes()
    snapshot_before = snapshot_path.read_bytes()
    snapshot_mtime_before = snapshot_path.stat().st_mtime_ns

    validated = facade.validate_manifest(manifest_path)

    assert validated == result.manifest
    assert manifest_path.read_bytes() == manifest_before
    assert snapshot_path.read_bytes() == snapshot_before
    assert snapshot_path.stat().st_mtime_ns == snapshot_mtime_before
    assert not Path(f"{snapshot_path}-wal").exists()
    assert not Path(f"{snapshot_path}-shm").exists()
    assert facade.log_path.read_text(encoding="utf-8").count("\n") == 1


@pytest.mark.parametrize(
    "tamper",
    [
        "json",
        "hash",
        "size",
        "schema",
        "database_file",
        "timestamp",
        "missing_snapshot",
    ],
)
def test_validate_manifest_rejects_json_snapshot_and_metadata_tampering(
    tmp_path: Path,
    tamper: str,
) -> None:
    facade, result, manifest_path = _published_backup(tmp_path)
    snapshot_path = Path(result.snapshot_path)
    if tamper == "json":
        manifest_path.write_text("{not-json", encoding="utf-8")
    elif tamper == "missing_snapshot":
        snapshot_path.unlink()
    else:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if tamper == "hash":
            payload["sha256"] = "0" * 64
        elif tamper == "size":
            payload["file_size"] += 1
        elif tamper == "schema":
            payload["schema_version"] = 99
        elif tamper == "database_file":
            payload["database_file"] = "../inventory.sqlite3"
        elif tamper == "timestamp":
            payload["backup_at"] = "2026-09-01T08:00:00.000000+08:00"
        manifest_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    _assert_error(
        lambda: facade.validate_manifest(manifest_path),
        "inventory_integrity_error",
    )


def test_validate_manifest_accepts_external_complete_backup(tmp_path: Path) -> None:
    facade, result, manifest_path = _published_backup(tmp_path)
    outside = tmp_path / "outside" / "manifest.json"
    outside.parent.mkdir()
    outside.write_bytes(manifest_path.read_bytes())
    outside_snapshot = outside.parent / DATABASE_FILE
    outside_snapshot.write_bytes(Path(result.snapshot_path).read_bytes())

    validated = facade.validate_manifest(outside)

    assert validated == result.manifest
    assert outside.read_bytes() == manifest_path.read_bytes()
    assert outside_snapshot.read_bytes() == Path(result.snapshot_path).read_bytes()
    assert not Path(f"{outside_snapshot}-wal").exists()
    assert not Path(f"{outside_snapshot}-shm").exists()


def test_validate_manifest_rejects_other_filename_and_database_traversal(
    tmp_path: Path,
) -> None:
    facade, _, manifest_path = _published_backup(tmp_path)
    other_name = manifest_path.parent / "other.json"
    other_name.write_bytes(manifest_path.read_bytes())

    _assert_error(
        lambda: facade.validate_manifest(other_name),
        "inventory_integrity_error",
    )

    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["database_file"] = "../inventory.sqlite3"
    manifest_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _assert_error(
        lambda: facade.validate_manifest(manifest_path),
        "inventory_integrity_error",
    )


def test_backup_collision_does_not_overwrite_or_append_log(tmp_path: Path) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    facade = _backup_service(
        inventory,
        tmp_path,
        backup_id_factory=lambda backup_at: "fixed-backup",
    )
    first = facade.backup()
    snapshot_before = Path(first.snapshot_path).read_bytes()
    log_before = facade.log_path.read_bytes()

    _assert_error(facade.backup, "invalid_request")

    assert Path(first.snapshot_path).read_bytes() == snapshot_before
    assert facade.log_path.read_bytes() == log_before
    assert not (facade.backup_root / ".fixed-backup.staging").exists()


@pytest.mark.parametrize(
    "clock",
    [
        lambda: datetime(2026, 9, 1, 0, 0, 0),
        lambda: "not-a-time",
        lambda: None,
    ],
)
def test_backup_rejects_naive_or_invalid_clock_without_artifacts(
    tmp_path: Path,
    clock: object,
) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    facade = _backup_service(inventory, tmp_path, clock=clock)

    _assert_error(facade.backup, "internal_error")

    assert not facade.backup_root.exists()
    assert not facade.log_root.exists()
    assert not facade.tmp_root.exists()


def test_snapshot_failure_cleans_staging_and_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    facade = _backup_service(inventory, tmp_path)

    def fail(destination: Path) -> Path:
        del destination
        raise InventoryError("inventory_integrity_error", "injected snapshot failure")

    monkeypatch.setattr(inventory, "backup_to", fail)
    _assert_error(facade.backup, "inventory_integrity_error")

    assert not facade.backup_root.exists()
    assert not facade.log_root.exists()
    assert not facade.tmp_root.exists()


def test_manifest_write_and_validation_failures_leave_no_published_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, inventory = _initialized_repository(tmp_path / "write")
    facade = _backup_service(inventory, tmp_path / "write")
    backup_module = importlib.import_module("core.inventory.backup")

    def fail_write(path: Path, value: Mapping[str, object]) -> None:
        del path, value
        raise OSError("injected manifest write failure")

    with monkeypatch.context() as patch:
        patch.setattr(backup_module, "_atomic_write_json", fail_write)
        _assert_error(facade.backup, "inventory_integrity_error")
    assert not facade.backup_root.exists()

    _, _, inventory = _initialized_repository(tmp_path / "validate")
    facade = _backup_service(inventory, tmp_path / "validate")

    def fail_validation(manifest_path: Path, expected_parent: Path) -> InventoryBackupManifest:
        del manifest_path, expected_parent
        raise InventoryError("inventory_integrity_error", "injected validation failure")

    monkeypatch.setattr(facade, "_validate_manifest_at", fail_validation)
    _assert_error(facade.backup, "inventory_integrity_error")
    assert not facade.backup_root.exists()


def test_log_failure_removes_new_final_backup_and_does_not_report_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    facade = _backup_service(inventory, tmp_path)

    def fail_log(backup_id: str, manifest: InventoryBackupManifest) -> None:
        del backup_id, manifest
        raise InventoryError("inventory_integrity_error", "injected log failure")

    monkeypatch.setattr(facade, "_append_log", fail_log)
    _assert_error(facade.backup, "inventory_integrity_error")

    assert not facade.backup_root.exists()
    assert not facade.log_path.exists()


def test_backup_public_types_are_frozen_and_stably_serializable() -> None:
    manifest = InventoryBackupManifest(
        manifest_version=1,
        schema_version=1,
        backup_at=FIXED_TIME,
        database_file=DATABASE_FILE,
        file_size=12,
        sha256="0" * 64,
    )
    probe = InventoryBackupProbe(initialized=True, schema_version=1)
    result = InventoryBackupResult(
        backup_id="fixed-backup",
        manifest=manifest,
        backup_dir="backup-dir",
        snapshot_path="snapshot-path",
        log_path="log-path",
    )

    with pytest.raises(FrozenInstanceError):
        manifest.file_size = 13  # type: ignore[misc]
    assert _json_round_trip(manifest) == manifest.to_dict()
    assert _json_round_trip(probe) == probe.to_dict()
    assert _json_round_trip(result) == result.to_dict()
    assert manifest.to_json() == manifest.to_json()
    assert probe.to_json() == probe.to_json()
    assert result.to_json() == result.to_json()


def test_probe_and_result_have_minimal_type_invariants() -> None:
    valid_manifest = InventoryBackupManifest(
        1,
        1,
        FIXED_TIME,
        DATABASE_FILE,
        1,
        "0" * 64,
    )
    with pytest.raises(TypeError):
        InventoryBackupProbe(initialized=1, schema_version=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        InventoryBackupProbe(initialized=True, schema_version=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        InventoryBackupResult(
            backup_id="fixed-backup",
            manifest={"not": "a manifest"},  # type: ignore[arg-type]
            backup_dir="backup-dir",
            snapshot_path="snapshot-path",
            log_path="log-path",
        )
    with pytest.raises(ValueError):
        InventoryBackupResult(
            backup_id="",
            manifest=valid_manifest,
            backup_dir="backup-dir",
            snapshot_path="snapshot-path",
            log_path="log-path",
        )
    with pytest.raises(TypeError):
        InventoryBackupResult(
            backup_id="fixed-backup",
            manifest=valid_manifest,
            backup_dir="",
            snapshot_path="snapshot-path",
            log_path="log-path",
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_round_trip(value: object) -> dict[str, object]:
    to_dict = getattr(value, "to_dict")
    to_json = getattr(value, "to_json")
    return json.loads(to_json()) if json.loads(to_json()) == to_dict() else {}


def _published_restore_fixture(
    tmp_path: Path,
) -> tuple[InventoryBackupService, InventoryBackupResult, Path, CatalogRepository, InventoryRepository]:
    _, catalog, inventory = _initialized_repository(tmp_path)
    backup_service = _backup_service(inventory, tmp_path)
    backup_result = backup_service.backup()
    manifest_path = Path(backup_result.backup_dir) / "manifest.json"
    restore_service = _backup_service(
        inventory,
        tmp_path,
        catalog_repository=catalog,
        operation_id_factory=lambda _: "restore-op",
    )
    return restore_service, backup_result, manifest_path, catalog, inventory


def _portable_backup(
    tmp_path: Path,
    result: InventoryBackupResult,
) -> Path:
    portable_dir = tmp_path / "portable"
    portable_dir.mkdir(parents=True, exist_ok=False)
    manifest_path = portable_dir / "manifest.json"
    manifest_path.write_bytes(
        (Path(result.backup_dir) / "manifest.json").read_bytes()
    )
    (portable_dir / DATABASE_FILE).write_bytes(Path(result.snapshot_path).read_bytes())
    return manifest_path


def _apply_restore_service(
    inventory: InventoryRepository,
    catalog_repository: CatalogRepository,
    tmp_path: Path,
    *,
    backup_id_factory=None,
    operation_id_factory=None,
) -> InventoryBackupService:
    return InventoryBackupService(
        inventory,
        backup_root=tmp_path / "restore-backups" / "inventory",
        log_root=tmp_path / "restore-logs" / "inventory",
        tmp_root=tmp_path / "restore-tmp" / "inventory",
        clock=lambda: FIXED_TIME,
        backup_id_factory=backup_id_factory,
        catalog_repository=catalog_repository,
        operation_id_factory=operation_id_factory or (lambda _: "restore-op"),
    )


def _apply_restore_fixture(
    tmp_path: Path,
) -> tuple[InventoryBackupService, Path, CatalogRepository, InventoryRepository]:
    """Live inventory, one portable backup, and a fresh apply service."""
    _, catalog, inventory = _initialized_repository(tmp_path)
    backup_result = _backup_service(inventory, tmp_path).backup()
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    restore_service = _apply_restore_service(inventory, catalog, tmp_path)
    return restore_service, manifest_path, catalog, inventory


def _newer_live_fixture(
    tmp_path: Path,
) -> tuple[InventoryBackupService, Path, CatalogRepository, InventoryRepository]:
    """Live state newer than the portable backup (prebackup must capture it)."""
    service, catalog, inventory = _initialized_repository(tmp_path)
    backup_result = _backup_service(inventory, tmp_path).backup()
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    newer_service = InventoryService(
        catalog,
        inventory,
        clock=lambda: FIXED_TIME,
        movement_id_factory=lambda: "movement-2",
    )
    newer_service.adjust(
        "p1",
        "style-a",
        "red-m",
        2,
        Direction.INCREASE,
        Reason.PURCHASE_RECEIPT,
        actor="tester",
        idempotency_key="idem-2",
        expected_revision=2,
    )
    restore_service = _apply_restore_service(inventory, catalog, tmp_path)
    return restore_service, manifest_path, catalog, inventory


def _db_state(db_path: Path) -> tuple[str, tuple[int, int]]:
    """Stable logical state: sha of a full SQLite dump plus row counts."""
    with sqlite3.connect(db_path) as connection:
        dump = "\n".join(connection.iterdump())
        counts = (
            connection.execute("SELECT count(*) FROM inventory_balances").fetchone()[0],
            connection.execute("SELECT count(*) FROM inventory_movements").fetchone()[0],
        )
    return hashlib.sha256(dump.encode("utf-8")).hexdigest(), counts


def _live_state(inventory: InventoryRepository) -> tuple[str, tuple[int, int]]:
    return _db_state(inventory.db_path)


def _read_snapshot_state(db_path: Path) -> tuple[str, tuple[int, int]]:
    """Logical state of one immutable portable snapshot without sidecars.

    Unlike ``_db_state`` (which opens read-write and can materialize ``-wal`` /
    ``-shm`` next to a WAL-mode snapshot), this reads through an immutable,
    query-only connection so no sidecar is ever created.  The strict manifest
    directory validation rejects portable backup directories that contain any
    file other than ``inventory.sqlite3`` and ``manifest.json``.
    """
    connection = sqlite3.connect(
        f"{db_path.as_uri()}?mode=ro&immutable=1",
        uri=True,
        isolation_level=None,
    )
    try:
        connection.execute("PRAGMA query_only = ON")
        dump = "\n".join(connection.iterdump())
        counts = (
            connection.execute(
                "SELECT count(*) FROM inventory_balances"
            ).fetchone()[0],
            connection.execute(
                "SELECT count(*) FROM inventory_movements"
            ).fetchone()[0],
        )
    finally:
        connection.close()
    return hashlib.sha256(dump.encode("utf-8")).hexdigest(), counts


def _write_product(catalog: CatalogRepository, product_key: str) -> None:
    payload = _product()
    payload["product_key"] = product_key
    catalog_model = payload["catalog_model"]
    assert isinstance(catalog_model, dict)
    catalog_model["product_key"] = product_key
    path = catalog.products_root / product_key / "product.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


def test_restore_external_manifest_dry_run_is_read_only_and_doctor_healthy(
    tmp_path: Path,
) -> None:
    restore_service, backup_result, source_manifest, catalog, inventory = _published_restore_fixture(tmp_path)
    manifest_path = _portable_backup(tmp_path, backup_result)
    source_manifest_bytes = manifest_path.read_bytes()
    source_snapshot = manifest_path.parent / DATABASE_FILE
    source_snapshot_bytes = source_snapshot.read_bytes()
    source_snapshot_mtime = source_snapshot.stat().st_mtime_ns
    product_path = catalog.product_json_path("p1")
    product_before = product_path.read_bytes()
    product_mtime = product_path.stat().st_mtime_ns
    live_before = _live_state(inventory)

    result = restore_service.restore(manifest_path, apply=False)

    assert isinstance(result, InventoryRestoreResult)
    assert result.operation_id == "restore-op"
    assert result.apply_requested is False
    assert result.applied is False
    assert result.doctor_count == 1
    assert result.has_blocking_issues is False
    assert result.doctor_reports[0].issues == ()
    assert result.restored_at == FIXED_TIME
    assert not restore_service.tmp_root.exists()
    assert _live_state(inventory) == live_before
    assert manifest_path.read_bytes() == source_manifest_bytes
    assert source_snapshot.read_bytes() == source_snapshot_bytes
    assert source_snapshot.stat().st_mtime_ns == source_snapshot_mtime
    assert not Path(f"{source_snapshot}-wal").exists()
    assert not Path(f"{source_snapshot}-shm").exists()
    assert product_path.read_bytes() == product_before
    assert product_path.stat().st_mtime_ns == product_mtime
    event = json.loads(restore_service.log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert event == {
        "apply": False,
        "event": "inventory_restore",
        "operation_id": "restore-op",
        "restore_at": FIXED_TIME,
        "schema": 1,
        "sha": result.manifest.sha256,
        "size": result.manifest.file_size,
        "status": "validated",
    }
    assert str(tmp_path) not in result.to_json()
    assert str(tmp_path) not in json.dumps(event)
    assert source_manifest != manifest_path


def test_restore_missing_live_database_has_no_live_storage_side_effects(
    tmp_path: Path,
) -> None:
    _, backup_result, source_manifest, source_catalog, _ = _published_restore_fixture(tmp_path / "source")
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    target_root = tmp_path / "target"
    target_inventory = InventoryRepository(
        db_path=target_root / "state" / "inventory" / DATABASE_FILE
    )
    target_catalog = CatalogRepository(source_catalog.products_root)
    restore_service = _backup_service(
        target_inventory,
        target_root,
        catalog_repository=target_catalog,
        operation_id_factory=lambda _: "missing-live",
    )

    result = restore_service.restore(manifest_path)

    assert result.applied is False
    assert result.doctor_count == 1
    assert not target_inventory.db_path.exists()
    assert not target_inventory.inventory_dir.exists()
    assert not target_inventory.lock_path.exists()
    assert not restore_service.tmp_root.exists()
    assert source_manifest.is_file()


def test_restore_doctor_product_keys_are_catalog_and_database_union_with_warnings(
    tmp_path: Path,
) -> None:
    restore_service, backup_result, _, catalog, inventory = _published_restore_fixture(tmp_path)
    _write_product(catalog, "p2")
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)

    result = restore_service.restore(manifest_path)

    assert [report.product_key for report in result.doctor_reports] == ["p1", "p2"]
    assert result.doctor_reports[0].issues == ()
    assert [issue.code for issue in result.doctor_reports[1].issues] == ["missing_balance"]
    assert result.doctor_reports[1].issues[0].severity == "warning"
    assert inventory.count_movements("p1") == 1


def test_restore_empty_catalog_and_schema_only_database_passes(tmp_path: Path) -> None:
    source_root = tmp_path / "source"
    source_inventory = InventoryRepository(
        db_path=source_root / "state" / "inventory" / DATABASE_FILE
    )
    source_inventory.initialize()
    source_backup = _backup_service(source_inventory, source_root).backup()
    manifest_path = _portable_backup(tmp_path / "portable", source_backup)
    target_root = tmp_path / "target"
    target_inventory = InventoryRepository(
        db_path=target_root / "state" / "inventory" / DATABASE_FILE
    )
    restore_service = _backup_service(
        target_inventory,
        target_root,
        catalog_repository=CatalogRepository(tmp_path / "empty-products"),
        operation_id_factory=lambda _: "empty-op",
    )

    result = restore_service.restore(manifest_path)

    assert result.doctor_count == 0
    assert result.has_blocking_issues is False
    assert not restore_service.tmp_root.exists()
    assert not target_inventory.db_path.exists()


@pytest.mark.parametrize("catalog_kind", ["missing", "malformed"])
def test_restore_rejects_missing_or_malformed_catalog(
    tmp_path: Path,
    catalog_kind: str,
) -> None:
    _, backup_result, _, _, inventory = _published_restore_fixture(tmp_path)
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    catalog_root = tmp_path / f"{catalog_kind}-catalog"
    if catalog_kind == "malformed":
        product_path = catalog_root / "p1" / "product.json"
        product_path.parent.mkdir(parents=True)
        product_path.write_text("not-json\n", encoding="utf-8")
    restore_service = _backup_service(
        inventory,
        tmp_path,
        catalog_repository=CatalogRepository(catalog_root),
        operation_id_factory=lambda _: f"{catalog_kind}-op",
    )

    _assert_error(lambda: restore_service.restore(manifest_path), "inventory_integrity_error")

    assert not (restore_service.tmp_root / f"{catalog_kind}-op").exists()


def test_restore_rejects_unknown_database_product_without_touching_live_data(
    tmp_path: Path,
) -> None:
    _, catalog, inventory = _initialized_repository(tmp_path)
    with inventory.write_transaction() as connection:
        connection.execute(
            "INSERT INTO inventory_balances "
            "(product_key, style_key, variant_key, on_hand, status, archived_at, revision, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("p3", "style-a", "red-m", 0, "active", None, 1, FIXED_TIME),
        )
    backup_result = _backup_service(inventory, tmp_path).backup()
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    live_before = _live_state(inventory)
    restore_service = _backup_service(
        inventory,
        tmp_path,
        catalog_repository=catalog,
        operation_id_factory=lambda _: "unknown-product",
    )

    with pytest.raises(InventoryError) as caught:
        restore_service.restore(manifest_path)

    assert caught.value.code == "inventory_integrity_error"
    assert "p3" in str(caught.value.details["product_keys"])
    assert str(tmp_path) not in json.dumps(caught.value.details, default=str)
    assert _live_state(inventory) == live_before
    assert not restore_service.tmp_root.exists()


def test_restore_rejects_semantically_corrupt_recomputed_snapshot(
    tmp_path: Path,
) -> None:
    restore_service, backup_result, _, _, inventory = _published_restore_fixture(tmp_path)
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    snapshot_path = manifest_path.parent / DATABASE_FILE
    with sqlite3.connect(snapshot_path) as connection:
        connection.execute(
            "UPDATE inventory_balances SET on_hand = 99 "
            "WHERE product_key = 'p1' AND style_key = 'style-a' AND variant_key = 'red-m'"
        )
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    Path(f"{snapshot_path}-wal").unlink(missing_ok=True)
    Path(f"{snapshot_path}-shm").unlink(missing_ok=True)
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["file_size"] = snapshot_path.stat().st_size
    payload["sha256"] = _sha256(snapshot_path)
    manifest_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    live_before = _live_state(inventory)

    _assert_error(lambda: restore_service.restore(manifest_path), "inventory_integrity_error")

    assert _live_state(inventory) == live_before
    assert not restore_service.tmp_root.exists()


def test_restore_source_change_during_backup_is_integrity_error_and_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, backup_result, _, _, _ = _published_restore_fixture(tmp_path)
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    source_path = manifest_path.parent / DATABASE_FILE
    backup_module = importlib.import_module("core.inventory.backup")
    original_digest = backup_module._file_digest
    source_digest_calls = 0

    def changing_digest(path: Path) -> tuple[int, str]:
        nonlocal source_digest_calls
        digest = original_digest(path)
        if path == source_path:
            source_digest_calls += 1
            if source_digest_calls == 2:
                path.write_bytes(path.read_bytes() + b"changed")
        return digest

    monkeypatch.setattr(backup_module, "_file_digest", changing_digest)
    _assert_error(lambda: restore_service.restore(manifest_path), "inventory_integrity_error")

    assert source_digest_calls >= 3
    assert not restore_service.tmp_root.exists()


def test_restore_staging_doctor_and_log_failures_clean_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, backup_result, _, catalog, inventory = _published_restore_fixture(tmp_path)
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    backup_module = importlib.import_module("core.inventory.backup")

    def fail_copy(source_path: Path, stage_path: Path) -> None:
        del source_path, stage_path
        raise sqlite3.OperationalError("injected staging failure")

    monkeypatch.setattr(backup_module, "_copy_snapshot_to_stage", fail_copy)
    _assert_error(lambda: restore_service.restore(manifest_path), "inventory_integrity_error")
    assert not restore_service.tmp_root.exists()

    monkeypatch.undo()

    def fail_doctor(self: object, product_key: str):
        del self, product_key
        raise InventoryError("inventory_integrity_error", "injected doctor failure")

    monkeypatch.setattr(backup_module.InventoryDoctor, "check", fail_doctor)
    _assert_error(lambda: restore_service.restore(manifest_path), "inventory_integrity_error")
    assert not restore_service.tmp_root.exists()

    monkeypatch.undo()

    def fail_log(operation_id: str, restored_at: str, manifest: InventoryBackupManifest) -> None:
        del operation_id, restored_at, manifest
        raise InventoryError("inventory_integrity_error", "injected restore log failure")

    monkeypatch.setattr(restore_service, "_append_restore_log", fail_log)
    _assert_error(lambda: restore_service.restore(manifest_path), "inventory_integrity_error")
    assert not restore_service.tmp_root.exists()
    assert catalog.list() == ["p1"]


def test_restore_apply_requires_native_bool_and_rejects_unsafe_operation_id(
    tmp_path: Path,
) -> None:
    restore_service, backup_result, _, catalog, inventory = _published_restore_fixture(tmp_path)
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    live_before = _live_state(inventory)

    _assert_error(lambda: restore_service.restore(manifest_path, apply=1), "invalid_request")
    _assert_error(lambda: restore_service.restore(manifest_path, apply="true"), "invalid_request")
    assert not restore_service.tmp_root.exists()

    invalid_service = _backup_service(
        inventory,
        tmp_path,
        catalog_repository=catalog,
        operation_id_factory=lambda _: "../unsafe",
    )
    _assert_error(lambda: invalid_service.restore(manifest_path, apply=True), "invalid_request")
    assert not invalid_service.tmp_root.exists()
    assert _live_state(inventory) == live_before


def test_restore_operation_collision_does_not_overwrite_staging(tmp_path: Path) -> None:
    restore_service, backup_result, _, catalog, inventory = _published_restore_fixture(tmp_path)
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    restore_service.tmp_root.mkdir(parents=True)
    operation_dir = restore_service.tmp_root / "restore-op"
    operation_dir.mkdir()
    marker = operation_dir / "marker"
    marker.write_text("keep", encoding="utf-8")

    _assert_error(lambda: restore_service.restore(manifest_path), "invalid_request")

    assert marker.read_text(encoding="utf-8") == "keep"
    assert catalog.list() == ["p1"]
    assert inventory.count_movements("p1") == 1


def test_restore_result_is_frozen_and_stably_serializable(tmp_path: Path) -> None:
    restore_service, backup_result, _, _, _ = _published_restore_fixture(tmp_path)
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    result = restore_service.restore(manifest_path)

    with pytest.raises(FrozenInstanceError):
        result.applied = True  # type: ignore[misc]
    assert _json_round_trip(result) == result.to_dict()
    assert result.to_json() == result.to_json()
    assert result.pre_restore_backup_id is None
    assert result.restored_at.endswith(".000000Z")


def _log_events(service: InventoryBackupService) -> list[dict[str, object]]:
    if not service.log_path.exists():
        return []
    return [
        json.loads(line)
        for line in service.log_path.read_text(encoding="utf-8").splitlines()
    ]


def test_restore_apply_restores_old_snapshot_and_prebackup_captures_latest_live(
    tmp_path: Path,
) -> None:
    restore_service, manifest_path, catalog, inventory = _newer_live_fixture(tmp_path)
    source_snapshot = manifest_path.parent / DATABASE_FILE
    source_manifest_bytes = manifest_path.read_bytes()
    source_manifest_sha = hashlib.sha256(source_manifest_bytes).hexdigest()
    source_manifest_mtime = manifest_path.stat().st_mtime_ns
    source_snapshot_bytes = source_snapshot.read_bytes()
    source_snapshot_sha = hashlib.sha256(source_snapshot_bytes).hexdigest()
    source_snapshot_mtime = source_snapshot.stat().st_mtime_ns
    product_path = catalog.product_json_path("p1")
    product_before = product_path.read_bytes()
    product_sha = hashlib.sha256(product_before).hexdigest()
    product_mtime = product_path.stat().st_mtime_ns
    live_before = _live_state(inventory)
    prebackup_id = "20260901T000000.000000Z"

    result = restore_service.restore(manifest_path, apply=True)

    assert isinstance(result, InventoryRestoreResult)
    assert result.apply_requested is True
    assert result.applied is True
    assert result.operation_id == "restore-op"
    assert result.restored_at == FIXED_TIME
    assert result.pre_restore_backup_id == prebackup_id
    assert result.doctor_count == 1
    assert result.has_blocking_issues is False

    # The live inventory is restored to the OLD snapshot state.
    balance = inventory.get_balance("p1", "style-a", "red-m")
    assert balance is not None
    assert balance.on_hand == 3
    assert balance.revision == 2
    movements = inventory.list_movements("p1")
    assert [item.movement_id for item in movements] == ["movement-1"]

    # The prebackup captured the LATEST live state, including the WAL.
    prebackup_dir = restore_service.backup_root / prebackup_id
    assert prebackup_dir.is_dir()
    prebackup_snapshot = prebackup_dir / DATABASE_FILE
    assert (prebackup_dir / "manifest.json").is_file()
    assert _db_state(prebackup_snapshot) == live_before
    with sqlite3.connect(prebackup_snapshot) as connection:
        balance_row = connection.execute(
            "SELECT on_hand, revision FROM inventory_balances "
            "WHERE product_key = 'p1' AND style_key = 'style-a' AND variant_key = 'red-m'"
        ).fetchone()
        assert balance_row == (5, 3)
        movement_rows = connection.execute(
            "SELECT movement_id FROM inventory_movements ORDER BY movement_id"
        ).fetchall()
        assert [row[0] for row in movement_rows] == ["movement-1", "movement-2"]

    events = _log_events(restore_service)
    pre_events = [event for event in events if event["status"] == "pre_restore_backup"]
    applied_events = [event for event in events if event["status"] == "applied"]
    assert len(pre_events) == 1
    assert len(applied_events) == 1
    pre_event = pre_events[0]
    assert pre_event["purpose"] == "pre_restore"
    assert pre_event["backup_id"] == prebackup_id
    assert pre_event["operation_id"] == "restore-op"
    assert pre_event["original_existed"] is True
    assert pre_event["original_size"] > 0
    applied_event = applied_events[0]
    assert applied_event["apply"] is True
    assert applied_event["operation_id"] == "restore-op"
    assert applied_event["original_existed"] is True
    assert applied_event["original_size"] == pre_event["original_size"]
    assert applied_event["pre_restore_backup_id"] == prebackup_id
    assert applied_event["size"] > 0
    assert isinstance(applied_event["sha"], str)
    assert len(str(applied_event["sha"])) == 64

    # Portable source manifest and snapshot keep their own bytes/sha/mtime.
    assert manifest_path.read_bytes() == source_manifest_bytes
    assert hashlib.sha256(manifest_path.read_bytes()).hexdigest() == source_manifest_sha
    assert manifest_path.stat().st_mtime_ns == source_manifest_mtime
    assert source_snapshot.read_bytes() == source_snapshot_bytes
    assert hashlib.sha256(source_snapshot.read_bytes()).hexdigest() == source_snapshot_sha
    assert source_snapshot.stat().st_mtime_ns == source_snapshot_mtime
    assert not Path(f"{source_snapshot}-wal").exists()
    assert not Path(f"{source_snapshot}-shm").exists()
    # Product JSON keeps bytes/sha/mtime.
    assert product_path.read_bytes() == product_before
    assert hashlib.sha256(product_path.read_bytes()).hexdigest() == product_sha
    assert product_path.stat().st_mtime_ns == product_mtime
    assert not restore_service.tmp_root.exists()
    assert str(tmp_path) not in result.to_json()


def test_restore_apply_empty_target_initializes(tmp_path: Path) -> None:
    _, backup_result, source_manifest, source_catalog, _ = _published_restore_fixture(
        tmp_path / "source"
    )
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    source_snapshot = manifest_path.parent / DATABASE_FILE
    source_manifest_bytes = source_manifest.read_bytes()
    source_manifest_sha = hashlib.sha256(source_manifest_bytes).hexdigest()
    source_manifest_mtime = source_manifest.stat().st_mtime_ns
    source_snapshot_bytes = source_snapshot.read_bytes()
    source_snapshot_sha = hashlib.sha256(source_snapshot_bytes).hexdigest()
    source_snapshot_mtime = source_snapshot.stat().st_mtime_ns

    target_root = tmp_path / "target"
    target_inventory = InventoryRepository(
        db_path=target_root / "state" / "inventory" / DATABASE_FILE
    )
    restore_service = _apply_restore_service(
        target_inventory,
        CatalogRepository(source_catalog.products_root),
        target_root,
    )

    result = restore_service.restore(manifest_path, apply=True)

    assert result.applied is True
    assert result.apply_requested is True
    assert result.pre_restore_backup_id is None
    assert target_inventory.db_path.is_file()
    assert target_inventory.get_schema_version() == 1
    balance = target_inventory.get_balance("p1", "style-a", "red-m")
    assert balance is not None
    assert balance.on_hand == 3
    assert balance.revision == 2
    assert len(target_inventory.list_movements("p1")) == 1

    events = _log_events(restore_service)
    assert len(events) == 1
    applied = events[0]
    assert applied["status"] == "applied"
    assert applied["apply"] is True
    assert applied["original_existed"] is False
    assert applied["original_size"] == 0
    assert applied["pre_restore_backup_id"] is None

    assert source_manifest.read_bytes() == source_manifest_bytes
    assert hashlib.sha256(source_manifest.read_bytes()).hexdigest() == source_manifest_sha
    assert source_manifest.stat().st_mtime_ns == source_manifest_mtime
    assert source_snapshot.read_bytes() == source_snapshot_bytes
    assert hashlib.sha256(source_snapshot.read_bytes()).hexdigest() == source_snapshot_sha
    assert source_snapshot.stat().st_mtime_ns == source_snapshot_mtime
    assert not Path(f"{source_snapshot}-wal").exists()
    assert not Path(f"{source_snapshot}-shm").exists()
    assert not restore_service.tmp_root.exists()


def test_restore_apply_empty_target_removes_sentinel_sidecars(tmp_path: Path) -> None:
    _, backup_result, _, source_catalog, _ = _published_restore_fixture(tmp_path / "source")
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    target_root = tmp_path / "target"
    target_inventory = InventoryRepository(
        db_path=target_root / "state" / "inventory" / DATABASE_FILE
    )
    target_inventory.inventory_dir.mkdir(parents=True)
    wal_sentinel = Path(f"{target_inventory.db_path}-wal")
    shm_sentinel = Path(f"{target_inventory.db_path}-shm")
    wal_sentinel.write_bytes(b"stale-wal")
    shm_sentinel.write_bytes(b"stale-shm")
    restore_service = _apply_restore_service(
        target_inventory,
        CatalogRepository(source_catalog.products_root),
        target_root,
    )

    result = restore_service.restore(manifest_path, apply=True)

    assert result.applied is True
    # BEFORE any repository read: the stale sentinel sidecars are gone.
    assert not wal_sentinel.exists()
    assert not shm_sentinel.exists()
    # Normal repository reads may regenerate WAL files; never assert they stay
    # absent after a read.
    assert target_inventory.get_schema_version() == 1
    balance = target_inventory.get_balance("p1", "style-a", "red-m")
    assert balance is not None
    assert balance.on_hand == 3


def test_restore_apply_shared_lock_conflict_does_not_change_anything(
    tmp_path: Path,
) -> None:
    restore_service, manifest_path, catalog, inventory = _apply_restore_fixture(tmp_path)
    live_before = _live_state(inventory)
    sidecars_before = {
        "wal": Path(f"{inventory.db_path}-wal").exists(),
        "shm": Path(f"{inventory.db_path}-shm").exists(),
    }
    source_snapshot = manifest_path.parent / DATABASE_FILE
    source_snapshot_bytes = source_snapshot.read_bytes()
    source_snapshot_mtime = source_snapshot.stat().st_mtime_ns
    manifest_bytes = manifest_path.read_bytes()
    manifest_mtime = manifest_path.stat().st_mtime_ns
    prebackup_dir = restore_service.backup_root / "20260901T000000.000000Z"

    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    release = context.Event()
    process = context.Process(
        target=_hold_shared_lock,
        args=(str(inventory.lock_path), ready, release),
    )
    process.start()
    try:
        assert ready.wait(5)
        _assert_error(
            lambda: restore_service.restore(manifest_path, apply=True),
            "concurrency_conflict",
        )
    finally:
        release.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)
    assert process.exitcode == 0

    assert _live_state(inventory) == live_before
    assert Path(f"{inventory.db_path}-wal").exists() == sidecars_before["wal"]
    assert Path(f"{inventory.db_path}-shm").exists() == sidecars_before["shm"]
    assert not prebackup_dir.exists()
    assert not restore_service.tmp_root.exists()
    assert not restore_service.log_path.exists()
    assert source_snapshot.read_bytes() == source_snapshot_bytes
    assert source_snapshot.stat().st_mtime_ns == source_snapshot_mtime
    assert manifest_path.read_bytes() == manifest_bytes
    assert manifest_path.stat().st_mtime_ns == manifest_mtime
    assert catalog.list() == ["p1"]


def test_restore_apply_prebackup_failure_is_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, manifest_path, catalog, inventory = _apply_restore_fixture(tmp_path)
    live_before = _live_state(inventory)
    prebackup_dir = restore_service.backup_root / "20260901T000000.000000Z"

    def fail_backup(destination: Path) -> Path:
        del destination
        raise sqlite3.OperationalError("injected prebackup failure")

    monkeypatch.setattr(inventory, "_backup_to_assuming_lock", fail_backup)
    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "inventory_integrity_error",
    )

    assert _live_state(inventory) == live_before
    assert not prebackup_dir.exists()
    assert not (restore_service.backup_root / ".20260901T000000.000000Z.staging").exists()
    assert not restore_service.log_path.exists()
    assert not restore_service.tmp_root.exists()


def test_restore_apply_prebackup_collision_does_not_touch_live(tmp_path: Path) -> None:
    _, catalog, inventory = _initialized_repository(tmp_path)
    backup_result = _backup_service(inventory, tmp_path).backup()
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    restore_service = _apply_restore_service(
        inventory,
        catalog,
        tmp_path,
        backup_id_factory=lambda _: "pre-1",
    )
    restore_service.backup_root.mkdir(parents=True)
    (restore_service.backup_root / "pre-1").mkdir()
    live_before = _live_state(inventory)

    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "invalid_request",
    )

    assert _live_state(inventory) == live_before
    assert (restore_service.backup_root / "pre-1").is_dir()
    assert not restore_service.log_path.exists()
    assert not restore_service.tmp_root.exists()


def test_restore_apply_checkpoint_failure_before_replace_keeps_prebackup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, manifest_path, catalog, inventory = _apply_restore_fixture(tmp_path)
    live_before = _live_state(inventory)
    prebackup_dir = restore_service.backup_root / "20260901T000000.000000Z"

    def fail_checkpoint() -> None:
        raise InventoryError("inventory_integrity_error", "injected checkpoint failure")

    monkeypatch.setattr(inventory, "_checkpoint_wal", fail_checkpoint)
    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "inventory_integrity_error",
    )

    assert _live_state(inventory) == live_before
    assert prebackup_dir.is_dir()
    assert (prebackup_dir / DATABASE_FILE).is_file()
    assert (prebackup_dir / "manifest.json").is_file()
    events = _log_events(restore_service)
    assert [event["status"] for event in events] == ["pre_restore_backup"]
    assert not restore_service.tmp_root.exists()


def test_restore_apply_post_replace_fsync_failure_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, manifest_path, catalog, inventory = _newer_live_fixture(tmp_path)
    live_before = _live_state(inventory)
    original_fsync = inventory._fsync_directory
    calls = {"count": 0}

    def failing_fsync(directory: Path) -> None:
        if directory == inventory.inventory_dir:
            calls["count"] += 1
            if calls["count"] == 2:
                raise InventoryError(
                    "inventory_integrity_error",
                    "injected post-replace fsync failure",
                )
        return original_fsync(directory)

    monkeypatch.setattr(inventory, "_fsync_directory", failing_fsync)
    with pytest.raises(InventoryError) as caught:
        restore_service.restore(manifest_path, apply=True)

    assert caught.value.code == "inventory_integrity_error"
    assert "fsync" in caught.value.message
    assert _live_state(inventory) == live_before
    events = _log_events(restore_service)
    assert [event["status"] for event in events] == ["pre_restore_backup"]
    assert (restore_service.backup_root / "20260901T000000.000000Z").is_dir()
    assert not restore_service.tmp_root.exists()


def test_restore_apply_applied_log_failure_rolls_back_and_keeps_pre_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, manifest_path, catalog, inventory = _newer_live_fixture(tmp_path)
    live_before = _live_state(inventory)

    def fail_applied_log(**kwargs: object) -> None:
        del kwargs
        raise InventoryError("inventory_integrity_error", "injected applied log failure")

    monkeypatch.setattr(restore_service, "_append_applied_log", fail_applied_log)
    with pytest.raises(InventoryError) as caught:
        restore_service.restore(manifest_path, apply=True)

    assert caught.value.code == "inventory_integrity_error"
    assert _live_state(inventory) == live_before
    events = _log_events(restore_service)
    assert [event["status"] for event in events] == ["pre_restore_backup"]
    assert not restore_service.tmp_root.exists()


def test_restore_apply_empty_target_log_failure_restores_no_db_no_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, backup_result, _, source_catalog, _ = _published_restore_fixture(tmp_path / "source")
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    target_root = tmp_path / "target"
    target_inventory = InventoryRepository(
        db_path=target_root / "state" / "inventory" / DATABASE_FILE
    )
    restore_service = _apply_restore_service(
        target_inventory,
        CatalogRepository(source_catalog.products_root),
        target_root,
    )

    def fail_applied_log(**kwargs: object) -> None:
        del kwargs
        raise InventoryError("inventory_integrity_error", "injected applied log failure")

    monkeypatch.setattr(restore_service, "_append_applied_log", fail_applied_log)
    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "inventory_integrity_error",
    )

    assert not target_inventory.db_path.exists()
    assert not Path(f"{target_inventory.db_path}-wal").exists()
    assert not Path(f"{target_inventory.db_path}-shm").exists()
    assert not restore_service.log_path.exists()
    assert not restore_service.tmp_root.exists()


def test_restore_apply_result_construction_failure_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, manifest_path, catalog, inventory = _newer_live_fixture(tmp_path)
    live_before = _live_state(inventory)
    backup_module = importlib.import_module("core.inventory.backup")

    def failing_result(*args: object, **kwargs: object) -> InventoryRestoreResult:
        del args, kwargs
        raise InventoryError(
            "inventory_integrity_error",
            "injected result construction failure",
        )

    monkeypatch.setattr(backup_module, "InventoryRestoreResult", failing_result)
    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "inventory_integrity_error",
    )

    assert _live_state(inventory) == live_before
    events = _log_events(restore_service)
    assert [event["status"] for event in events] == ["pre_restore_backup"]
    assert not restore_service.tmp_root.exists()


def test_restore_apply_rollback_double_failure_preserves_both_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, manifest_path, catalog, inventory = _newer_live_fixture(tmp_path)
    source_snapshot = manifest_path.parent / DATABASE_FILE
    # Read the portable snapshot immutable/query-only: a normal read-write
    # connection would create ``-wal`` / ``-shm`` sidecars that the strict
    # manifest directory validation (exactly inventory.sqlite3 + manifest.json)
    # correctly rejects before any apply logic runs.
    source_state = _read_snapshot_state(source_snapshot)
    assert not Path(f"{source_snapshot}-wal").exists()
    assert not Path(f"{source_snapshot}-shm").exists()
    original_fsync = inventory._fsync_directory
    calls = {"count": 0}

    def failing_fsync(directory: Path) -> None:
        if directory == inventory.inventory_dir:
            calls["count"] += 1
            if calls["count"] >= 2:
                raise InventoryError(
                    "inventory_integrity_error",
                    "injected fsync failure",
                )
        return original_fsync(directory)

    monkeypatch.setattr(inventory, "_fsync_directory", failing_fsync)
    with pytest.raises(InventoryError) as caught:
        restore_service.restore(manifest_path, apply=True)

    assert caught.value.code == "inventory_integrity_error"
    details = caught.value.details
    assert "primary" in details and "rollback" in details
    assert "fsync" in str(details["primary"]["message"])
    assert details["rollback"]["code"] == "inventory_integrity_error"
    # The replace happened but the rollback failed: live stays on staging content.
    assert _db_state(inventory.db_path) == source_state
    events = _log_events(restore_service)
    assert [event["status"] for event in events] == ["pre_restore_backup"]
    assert not restore_service.tmp_root.exists()


def test_restore_apply_cross_device_returns_integrity_error_without_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, manifest_path, catalog, inventory = _apply_restore_fixture(tmp_path)
    live_before = _live_state(inventory)
    source_snapshot = manifest_path.parent / DATABASE_FILE
    source_snapshot_bytes = source_snapshot.read_bytes()
    source_snapshot_mtime = source_snapshot.stat().st_mtime_ns
    manifest_bytes = manifest_path.read_bytes()
    manifest_mtime = manifest_path.stat().st_mtime_ns
    stage_path = restore_service.tmp_root / "restore-op" / DATABASE_FILE
    repository_module = importlib.import_module("runtime.inventory_repository")
    real_stat = os.stat

    def fake_stat(path, *args: object, **kwargs: object):
        result = real_stat(path, *args, **kwargs)
        if os.fspath(path) == str(stage_path):
            # stat_result tuple: (mode, ino, dev, nlink, uid, gid, size, atime, mtime, ctime)
            values = list(result)
            values[2] = result.st_dev + 1
            return os.stat_result(values)
        return result

    monkeypatch.setattr(repository_module.os, "stat", fake_stat)
    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "inventory_integrity_error",
    )

    assert _live_state(inventory) == live_before
    assert not (restore_service.backup_root / "20260901T000000.000000Z").exists()
    assert not restore_service.log_path.exists()
    assert not restore_service.tmp_root.exists()
    assert source_snapshot.read_bytes() == source_snapshot_bytes
    assert source_snapshot.stat().st_mtime_ns == source_snapshot_mtime
    assert manifest_path.read_bytes() == manifest_bytes
    assert manifest_path.stat().st_mtime_ns == manifest_mtime
    assert catalog.list() == ["p1"]


def test_restore_toctou_source_swap_with_legal_sqlite_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, catalog, live = _initialized_repository(tmp_path)
    backup_result = _backup_service(live, tmp_path).backup()
    manifest_path = _portable_backup(tmp_path / "portable", backup_result)
    source_snapshot = manifest_path.parent / DATABASE_FILE

    # Standby inventory: initialized via reconcile, then adjusted twice.  The
    # second adjust must use the real expected_revision=2 (never 1).
    standby_root = tmp_path / "standby"
    standby_inventory = InventoryRepository(
        db_path=standby_root / "state" / "inventory" / DATABASE_FILE
    )
    standby_service = InventoryService(
        catalog,
        standby_inventory,
        clock=lambda: FIXED_TIME,
        movement_id_factory=lambda: "standby-m1",
    )
    standby_service.reconcile("p1", apply=True)
    standby_service.adjust(
        "p1",
        "style-a",
        "red-m",
        7,
        Direction.INCREASE,
        Reason.PURCHASE_RECEIPT,
        actor="tester",
        idempotency_key="standby-1",
        expected_revision=1,
    )
    second_service = InventoryService(
        catalog,
        standby_inventory,
        clock=lambda: FIXED_TIME,
        movement_id_factory=lambda: "standby-m2",
    )
    second_service.adjust(
        "p1",
        "style-a",
        "red-m",
        1,
        Direction.INCREASE,
        Reason.PURCHASE_RECEIPT,
        actor="tester",
        idempotency_key="standby-2",
        expected_revision=2,
    )
    standby_balance = standby_inventory.get_balance("p1", "style-a", "red-m")
    assert standby_balance is not None
    assert standby_balance.revision == 3
    # Checkpoint so the standalone main DB file is a complete legal SQLite.
    with sqlite3.connect(standby_inventory.db_path) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    standby_bytes = standby_inventory.db_path.read_bytes()

    restore_service = _apply_restore_service(live, catalog, tmp_path)
    live_before = _live_state(live)
    backup_module = importlib.import_module("core.inventory.backup")
    original_digest = backup_module._file_digest
    calls = {"count": 0}

    def swapping_digest(path: Path) -> tuple[int, str]:
        digest = original_digest(path)
        if path == source_snapshot:
            calls["count"] += 1
            if calls["count"] == 2:
                source_snapshot.write_bytes(standby_bytes)
        return digest

    monkeypatch.setattr(backup_module, "_file_digest", swapping_digest)
    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "inventory_integrity_error",
    )

    assert calls["count"] >= 3
    assert _live_state(live) == live_before
    assert not restore_service.tmp_root.exists()
    assert not restore_service.log_path.exists()


def test_restore_apply_cleanup_failure_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore_service, manifest_path, catalog, inventory = _newer_live_fixture(tmp_path)
    live_before = _live_state(inventory)
    backup_module = importlib.import_module("core.inventory.backup")
    original_strict_remove = backup_module._strict_remove_tree
    calls = {"count": 0}

    def failing_strict_remove(path: Path) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise InventoryError("inventory_integrity_error", "injected cleanup failure")
        return original_strict_remove(path)

    monkeypatch.setattr(backup_module, "_strict_remove_tree", failing_strict_remove)
    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "inventory_integrity_error",
    )

    assert _live_state(inventory) == live_before
    events = _log_events(restore_service)
    assert [event["status"] for event in events] == ["pre_restore_backup"]
    assert not restore_service.tmp_root.exists()


def test_restore_apply_operation_collision_does_not_touch_live(tmp_path: Path) -> None:
    restore_service, manifest_path, catalog, inventory = _apply_restore_fixture(tmp_path)
    restore_service.tmp_root.mkdir(parents=True)
    operation_dir = restore_service.tmp_root / "restore-op"
    operation_dir.mkdir()
    marker = operation_dir / "marker"
    marker.write_text("keep", encoding="utf-8")
    live_before = _live_state(inventory)

    _assert_error(
        lambda: restore_service.restore(manifest_path, apply=True),
        "invalid_request",
    )

    assert marker.read_text(encoding="utf-8") == "keep"
    assert _live_state(inventory) == live_before
    assert not restore_service.log_path.exists()


def test_restore_apply_result_invariants(tmp_path: Path) -> None:
    valid_manifest = InventoryBackupManifest(
        1,
        1,
        FIXED_TIME,
        DATABASE_FILE,
        1,
        "0" * 64,
    )
    dry_run = InventoryRestoreResult(
        operation_id="op-1",
        manifest=valid_manifest,
        apply_requested=False,
        applied=False,
        restored_at=FIXED_TIME,
        doctor_reports=(),
        pre_restore_backup_id=None,
    )
    assert _json_round_trip(dry_run) == dry_run.to_dict()
    assert dry_run.to_dict()["pre_restore_backup_id"] is None

    applied_with_live = InventoryRestoreResult(
        operation_id="op-2",
        manifest=valid_manifest,
        apply_requested=True,
        applied=True,
        restored_at=FIXED_TIME,
        doctor_reports=(),
        pre_restore_backup_id="pre-1",
    )
    assert _json_round_trip(applied_with_live) == applied_with_live.to_dict()

    applied_without_live = InventoryRestoreResult(
        operation_id="op-3",
        manifest=valid_manifest,
        apply_requested=True,
        applied=True,
        restored_at=FIXED_TIME,
        doctor_reports=(),
        pre_restore_backup_id=None,
    )
    assert _json_round_trip(applied_without_live) == applied_without_live.to_dict()
    assert applied_without_live.to_dict()["pre_restore_backup_id"] is None

    with pytest.raises(ValueError):
        InventoryRestoreResult(
            operation_id="op-4",
            manifest=valid_manifest,
            apply_requested=True,
            applied=False,
            restored_at=FIXED_TIME,
            doctor_reports=(),
        )
    with pytest.raises(ValueError):
        InventoryRestoreResult(
            operation_id="op-5",
            manifest=valid_manifest,
            apply_requested=False,
            applied=True,
            restored_at=FIXED_TIME,
            doctor_reports=(),
        )
    with pytest.raises(ValueError):
        InventoryRestoreResult(
            operation_id="op-6",
            manifest=valid_manifest,
            apply_requested=False,
            applied=False,
            restored_at=FIXED_TIME,
            doctor_reports=(),
            pre_restore_backup_id="pre-1",
        )
    with pytest.raises(FrozenInstanceError):
        applied_with_live.applied = False  # type: ignore[misc]


def test_restore_log_append_failure_truncates_to_pre_append_length(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, inventory = _initialized_repository(tmp_path)
    facade = _backup_service(inventory, tmp_path)
    facade._append_log_line("first-line\n", "写入测试日志失败")
    before = facade.log_path.read_bytes()

    backup_module = importlib.import_module("core.inventory.backup")
    original_fsync = backup_module.os.fsync
    calls = {"count": 0}

    def fail_once(fd: int) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("injected log fsync failure")
        return original_fsync(fd)

    monkeypatch.setattr(backup_module.os, "fsync", fail_once)
    with pytest.raises(InventoryError) as caught:
        facade._append_log_line("partial-applied\n", "写入 restore applied 日志失败")
    assert caught.value.code == "inventory_integrity_error"

    assert facade.log_path.read_bytes() == before
    assert calls["count"] >= 2
