"""Inventory backup facade with validated manifests and append-only logs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from core.inventory.doctor import InventoryDoctor, InventoryDoctorReport
from core.inventory.models import InventoryError
from runtime.inventory_repository import InventoryRepository, SCHEMA_VERSION
from runtime.product_store import CatalogRepository, ProductStoreError


MANIFEST_VERSION = 1
DATABASE_FILE = "inventory.sqlite3"
LOG_FILE = "inventory-backups.jsonl"
_BACKUP_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_BALANCE_COLUMNS = (
    "product_key",
    "style_key",
    "variant_key",
    "on_hand",
    "status",
    "archived_at",
    "revision",
    "updated_at",
)
_MOVEMENT_COLUMNS = (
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

Clock = Callable[[], str | datetime]
BackupIdFactory = Callable[[str], str]
OperationIdFactory = Callable[[str], str]


@dataclass(frozen=True, slots=True)
class InventoryBackupManifest:
    """The portable metadata for one published inventory snapshot."""

    manifest_version: int
    schema_version: int
    backup_at: str
    database_file: str
    file_size: int
    sha256: str

    def __post_init__(self) -> None:
        if type(self.manifest_version) is not int or self.manifest_version != MANIFEST_VERSION:
            raise ValueError("manifest_version is unsupported")
        if type(self.schema_version) is not int or self.schema_version <= 0:
            raise ValueError("schema_version must be a positive integer")
        if not _is_canonical_utc_timestamp(self.backup_at):
            raise ValueError("backup_at must be canonical UTC ISO timestamp")
        if self.database_file != DATABASE_FILE:
            raise ValueError("database_file is fixed")
        if type(self.file_size) is not int or self.file_size < 0:
            raise ValueError("file_size must be a non-negative integer")
        if (
            not isinstance(self.sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", self.sha256) is None
        ):
            raise ValueError("sha256 must be a lowercase SHA-256 digest")

    def to_dict(self) -> dict[str, object]:
        return {
            "manifest_version": self.manifest_version,
            "schema_version": self.schema_version,
            "backup_at": self.backup_at,
            "database_file": self.database_file,
            "file_size": self.file_size,
            "sha256": self.sha256,
        }

    as_dict = to_dict

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> InventoryBackupManifest:
        if not isinstance(value, Mapping):
            raise ValueError("manifest must be an object")
        required = {
            "manifest_version",
            "schema_version",
            "backup_at",
            "database_file",
            "file_size",
            "sha256",
        }
        if set(value) != required:
            raise ValueError("manifest fields are invalid")
        return cls(
            manifest_version=value["manifest_version"],  # type: ignore[arg-type]
            schema_version=value["schema_version"],  # type: ignore[arg-type]
            backup_at=value["backup_at"],  # type: ignore[arg-type]
            database_file=value["database_file"],  # type: ignore[arg-type]
            file_size=value["file_size"],  # type: ignore[arg-type]
            sha256=value["sha256"],  # type: ignore[arg-type]
        )


@dataclass(frozen=True, slots=True)
class InventoryBackupProbe:
    """Read-only inventory availability information."""

    initialized: bool
    schema_version: int | None

    def __post_init__(self) -> None:
        if type(self.initialized) is not bool:
            raise TypeError("initialized must be a boolean")
        if self.schema_version is not None:
            if type(self.schema_version) is not int:
                raise TypeError("schema_version must be an integer or None")
            if self.schema_version < 0:
                raise ValueError("schema_version must be non-negative")

    def to_dict(self) -> dict[str, object]:
        return {
            "initialized": self.initialized,
            "schema_version": self.schema_version,
        }

    as_dict = to_dict

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class InventoryBackupResult:
    """The immutable result of a published inventory backup."""

    backup_id: str
    manifest: InventoryBackupManifest
    backup_dir: str
    snapshot_path: str
    log_path: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.backup_id, str)
            or _BACKUP_ID_PATTERN.fullmatch(self.backup_id) is None
        ):
            raise ValueError("backup_id must be a safe non-empty string")
        if not isinstance(self.manifest, InventoryBackupManifest):
            raise TypeError("manifest must be an InventoryBackupManifest")
        for field_name, value in (
            ("backup_dir", self.backup_dir),
            ("snapshot_path", self.snapshot_path),
            ("log_path", self.log_path),
        ):
            if not isinstance(value, str) or not value.strip():
                raise TypeError(f"{field_name} must be a non-empty string")

    def to_dict(self) -> dict[str, object]:
        return {
            "backup_id": self.backup_id,
            "manifest": self.manifest.to_dict(),
            "backup_dir": self.backup_dir,
            "snapshot_path": self.snapshot_path,
            "log_path": self.log_path,
        }

    as_dict = to_dict

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class InventoryRestoreResult:
    """The immutable result of a validated or applied inventory restore."""

    operation_id: str
    manifest: InventoryBackupManifest
    apply_requested: bool
    applied: bool
    restored_at: str
    doctor_reports: tuple[InventoryDoctorReport, ...]
    pre_restore_backup_id: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.operation_id, str)
            or _BACKUP_ID_PATTERN.fullmatch(self.operation_id) is None
        ):
            raise ValueError("operation_id must be a safe non-empty string")
        if not isinstance(self.manifest, InventoryBackupManifest):
            raise TypeError("manifest must be an InventoryBackupManifest")
        if type(self.apply_requested) is not bool:
            raise TypeError("apply_requested must be a boolean")
        if type(self.applied) is not bool:
            raise TypeError("applied must be a boolean")
        if self.apply_requested != self.applied:
            raise ValueError("apply_requested must equal applied")
        if not self.applied and self.pre_restore_backup_id is not None:
            raise ValueError("non-applied result cannot have a pre_restore_backup_id")
        if not _is_canonical_utc_timestamp(self.restored_at):
            raise ValueError("restored_at must be canonical UTC timestamp")
        if not isinstance(self.doctor_reports, tuple):
            object.__setattr__(self, "doctor_reports", tuple(self.doctor_reports))
        if any(not isinstance(report, InventoryDoctorReport) for report in self.doctor_reports):
            raise TypeError("doctor_reports must contain InventoryDoctorReport values")
        if self.pre_restore_backup_id is not None and (
            not isinstance(self.pre_restore_backup_id, str)
            or _BACKUP_ID_PATTERN.fullmatch(self.pre_restore_backup_id) is None
        ):
            raise ValueError("pre_restore_backup_id must be safe or None")

    @property
    def doctor_count(self) -> int:
        return len(self.doctor_reports)

    @property
    def has_blocking_issues(self) -> bool:
        return any(report.has_blocking_issues for report in self.doctor_reports)

    def to_dict(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "manifest": self.manifest.to_dict(),
            "apply_requested": self.apply_requested,
            "applied": self.applied,
            "restored_at": self.restored_at,
            "doctor_count": self.doctor_count,
            "has_blocking_issues": self.has_blocking_issues,
            "doctor_reports": [report.to_dict() for report in self.doctor_reports],
            "pre_restore_backup_id": self.pre_restore_backup_id,
        }

    as_dict = to_dict

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


class InventoryBackupService:
    """Create and validate inventory snapshots without changing products."""

    def __init__(
        self,
        inventory_repository: InventoryRepository,
        *,
        backup_root: str | os.PathLike[str] | None = None,
        log_root: str | os.PathLike[str] | None = None,
        tmp_root: str | os.PathLike[str] | None = None,
        clock: Clock | None = None,
        backup_id_factory: BackupIdFactory | None = None,
        catalog_repository: CatalogRepository | None = None,
        operation_id_factory: OperationIdFactory | None = None,
    ) -> None:
        if not isinstance(inventory_repository, InventoryRepository):
            raise TypeError("inventory_repository must be an InventoryRepository")
        self.inventory_repository = inventory_repository
        if inventory_repository.workspace_dir is not None:
            workspace = inventory_repository.workspace_dir
            resolved_backup_root = backup_root or workspace / "backups" / "inventory"
            resolved_log_root = log_root or workspace / "logs" / "inventory"
            resolved_tmp_root = tmp_root or workspace / "tmp" / "inventory"
        else:
            if backup_root is None or log_root is None or tmp_root is None:
                raise ValueError(
                    "backup_root, log_root, and tmp_root are required for a custom repository"
                )
            resolved_backup_root = backup_root
            resolved_log_root = log_root
            resolved_tmp_root = tmp_root

        self.backup_root = _resolve_directory_path(resolved_backup_root, "backup_root")
        self.log_root = _resolve_directory_path(resolved_log_root, "log_root")
        self.tmp_root = _resolve_directory_path(resolved_tmp_root, "tmp_root")
        self.log_path = self.log_root / LOG_FILE
        self.clock = _default_clock if clock is None else clock
        if not callable(self.clock):
            raise TypeError("clock must be callable")
        self.backup_id_factory = backup_id_factory
        if backup_id_factory is not None and not callable(backup_id_factory):
            raise TypeError("backup_id_factory must be callable")
        if catalog_repository is not None and not isinstance(catalog_repository, CatalogRepository):
            raise TypeError("catalog_repository must be a CatalogRepository")
        if operation_id_factory is not None and not callable(operation_id_factory):
            raise TypeError("operation_id_factory must be callable")
        self.catalog_repository = catalog_repository
        self.operation_id_factory = operation_id_factory

    def probe(self) -> InventoryBackupProbe:
        """Return inventory availability without creating any storage."""
        schema_version = self.inventory_repository.get_schema_version()
        if schema_version is None:
            return InventoryBackupProbe(initialized=False, schema_version=None)
        return InventoryBackupProbe(
            initialized=self.inventory_repository.is_initialized(),
            schema_version=schema_version,
        )

    def backup(self) -> InventoryBackupResult:
        """Publish one validated online SQLite backup and append its log entry."""
        probe = self.probe()
        if not probe.initialized:
            raise _not_initialized()
        backup_at = _normalize_backup_timestamp(self.clock())
        backup_id = self._make_backup_id(backup_at)
        final_dir = self.backup_root / backup_id
        staging_dir = self.backup_root / f".{backup_id}.staging"
        if final_dir.exists() or staging_dir.exists():
            raise _invalid_request("inventory backup id 已存在")

        created_roots: list[Path] = []
        log_existed = self.log_path.exists()
        published = False
        log_written = False
        succeeded = False
        try:
            for root in (self.backup_root, self.log_root):
                root_was_present = root.exists()
                _ensure_directory(root)
                if not root_was_present:
                    created_roots.append(root)

            staging_dir.mkdir()
            snapshot_path = staging_dir / DATABASE_FILE
            self.inventory_repository.backup_to(snapshot_path)
            file_size, sha256 = _file_digest(snapshot_path)
            manifest = InventoryBackupManifest(
                manifest_version=MANIFEST_VERSION,
                schema_version=SCHEMA_VERSION,
                backup_at=backup_at,
                database_file=DATABASE_FILE,
                file_size=file_size,
                sha256=sha256,
            )
            manifest_path = staging_dir / "manifest.json"
            _atomic_write_json(manifest_path, manifest.to_dict())
            self._validate_manifest_at(manifest_path, staging_dir)

            os.replace(staging_dir, final_dir)
            published = True
            self._append_log(backup_id, manifest)
            log_written = True
            result = InventoryBackupResult(
                backup_id=backup_id,
                manifest=manifest,
                backup_dir=str(final_dir),
                snapshot_path=str(final_dir / DATABASE_FILE),
                log_path=str(self.log_path),
            )
            succeeded = True
            return result
        except InventoryError:
            raise
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
            raise _integrity_error("创建库存备份失败", exc) from exc
        finally:
            if not succeeded:
                if staging_dir.exists():
                    _remove_tree(staging_dir)
                if published and not log_written and final_dir.exists():
                    # A log failure must not leave an unlogged successful backup.
                    _remove_tree(final_dir)
                if not log_existed and self.log_path.exists():
                    try:
                        self.log_path.unlink()
                    except OSError:
                        pass
                for root in reversed(created_roots):
                    _remove_empty_directory(root)

    def restore(
        self,
        manifest_path: str | os.PathLike[str],
        apply: object = False,
    ) -> InventoryRestoreResult:
        """Validate a portable backup, then dry-run or apply its restore."""
        if type(apply) is not bool:
            raise _invalid_request("restore apply 必须为布尔值")
        if self.catalog_repository is None:
            raise _invalid_request("restore 需要 catalog_repository")

        manifest = self.validate_manifest(manifest_path)
        restored_at = _normalize_backup_timestamp(self.clock())
        operation_id = self._make_operation_id(restored_at)
        operation_dir = self.tmp_root / operation_id
        if operation_dir.exists():
            raise _invalid_request("restore operation id 已存在")

        tmp_root_was_present = self.tmp_root.exists()
        operation_created = False
        try:
            _ensure_directory(self.tmp_root)
            operation_dir.mkdir()
            operation_created = True
            source_path = _resolve_path(manifest_path, "manifest_path").parent / DATABASE_FILE
            stage_path = operation_dir / DATABASE_FILE
            _copy_snapshot_to_stage(source_path, stage_path)
            _validate_snapshot_database(stage_path, manifest.schema_version)
            _validate_snapshot_logical_read(stage_path)
            staging_size, staging_sha = _file_digest(stage_path)

            product_keys = _restore_product_keys(self.catalog_repository, stage_path)
            stage_repository = InventoryRepository(db_path=stage_path)
            doctor_reports = tuple(
                InventoryDoctor(
                    catalog_repository=self.catalog_repository,
                    inventory_repository=stage_repository,
                    clock=lambda: restored_at,
                ).check(product_key)
                for product_key in product_keys
            )
            blocking_codes = tuple(
                (report.product_key, tuple(issue.code for issue in report.issues if issue.severity == "blocking"))
                for report in doctor_reports
                if report.has_blocking_issues
            )
            if blocking_codes:
                raise _integrity_error(
                    "restore dry-run Doctor gate 未通过",
                    details={
                        "product_keys": product_keys,
                        "blocking": blocking_codes,
                    },
                )

            if not apply:
                self._append_restore_log(operation_id, restored_at, manifest)
                return InventoryRestoreResult(
                    operation_id=operation_id,
                    manifest=manifest,
                    apply_requested=False,
                    applied=False,
                    restored_at=restored_at,
                    doctor_reports=doctor_reports,
                    pre_restore_backup_id=None,
                )

            return self._apply_restore(
                manifest=manifest,
                restored_at=restored_at,
                operation_id=operation_id,
                operation_dir=operation_dir,
                stage_path=stage_path,
                staging_size=staging_size,
                staging_sha=staging_sha,
                doctor_reports=doctor_reports,
                tmp_root_was_present=tmp_root_was_present,
            )
        except InventoryError:
            raise
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
            message = "restore apply 失败" if apply else "restore dry-run 失败"
            raise _integrity_error(message, exc) from exc
        finally:
            if operation_created or operation_dir.exists():
                _remove_tree(operation_dir)
            if not tmp_root_was_present:
                _remove_empty_directory(self.tmp_root)

    def _apply_restore(
        self,
        *,
        manifest: InventoryBackupManifest,
        restored_at: str,
        operation_id: str,
        operation_dir: Path,
        stage_path: Path,
        staging_size: int,
        staging_sha: str,
        doctor_reports: tuple[InventoryDoctorReport, ...],
        tmp_root_was_present: bool,
    ) -> InventoryRestoreResult:
        """Install the validated staging snapshot under the exclusive lock.

        The exclusive lock is acquired after the Doctor gate so no shared-lock
        Doctor call ever runs after the live database is replaced.
        """
        repository = self.inventory_repository
        backup_at = _normalize_backup_timestamp(self.clock())
        live_existed = False
        original_size = 0
        prebackup_id: str | None = None
        prebackup_snapshot: Path | None = None
        replaced = False

        with repository.operation_lock(exclusive=True, create=True):
            try:
                repository._require_same_filesystem(stage_path)
                live_existed = repository.db_path.is_file()
                if live_existed:
                    try:
                        original_size = repository.db_path.stat().st_size
                    except OSError as exc:
                        raise _integrity_error("读取库存数据库文件大小失败", exc) from exc
                    prebackup_id, prebackup_snapshot = self._publish_pre_restore_backup(
                        repository,
                        backup_at=backup_at,
                        operation_id=operation_id,
                        restored_at=restored_at,
                        original_size=original_size,
                    )
                    repository._checkpoint_wal()
                    repository._remove_sidecars()
                else:
                    repository._remove_sidecars()

                repository._replace_db_file(stage_path)
                replaced = True
                repository._fsync_directory(repository.inventory_dir)

                _strict_remove_tree(operation_dir)
                if not tmp_root_was_present:
                    _strict_remove_empty_directory(self.tmp_root)

                result = InventoryRestoreResult(
                    operation_id=operation_id,
                    manifest=manifest,
                    apply_requested=True,
                    applied=True,
                    restored_at=restored_at,
                    doctor_reports=doctor_reports,
                    pre_restore_backup_id=prebackup_id,
                )

                self._append_applied_log(
                    operation_id=operation_id,
                    restored_at=restored_at,
                    manifest=manifest,
                    staging_size=staging_size,
                    staging_sha=staging_sha,
                    original_existed=live_existed,
                    original_size=original_size,
                    pre_restore_backup_id=prebackup_id,
                )
                return result
            except (InventoryError, OSError, sqlite3.DatabaseError, TypeError, ValueError) as primary:
                if replaced:
                    rollback_error = self._attempt_rollback(
                        repository,
                        prebackup_snapshot,
                        operation_id,
                    )
                    if rollback_error is not None:
                        raise _double_failure_error(primary, rollback_error)
                if isinstance(primary, InventoryError):
                    raise
                raise _integrity_error("restore apply 失败", primary) from primary

    def _publish_pre_restore_backup(
        self,
        repository: InventoryRepository,
        *,
        backup_at: str,
        operation_id: str,
        restored_at: str,
        original_size: int,
    ) -> tuple[str, Path]:
        """Create, verify, publish, and log the pre-restore live backup.

        Runs while the exclusive operation lock is held and before any live
        mutation.  A fully published pre-restore backup is never removed even
        when a later step fails.
        """
        backup_id = self._make_backup_id(backup_at)
        final_dir = self.backup_root / backup_id
        staging_dir = self.backup_root / f".{backup_id}.staging"
        if final_dir.exists() or staging_dir.exists():
            raise _invalid_request("inventory backup id 已存在")

        backup_root_created = not self.backup_root.exists()
        log_root_created = not self.log_root.exists()
        published = False
        try:
            _ensure_directory(self.backup_root)
            _ensure_directory(self.log_root)
            staging_dir.mkdir()
            snapshot_path = staging_dir / DATABASE_FILE
            repository._backup_to_assuming_lock(snapshot_path)
            file_size, sha256 = _file_digest(snapshot_path)
            premanifest = InventoryBackupManifest(
                manifest_version=MANIFEST_VERSION,
                schema_version=SCHEMA_VERSION,
                backup_at=backup_at,
                database_file=DATABASE_FILE,
                file_size=file_size,
                sha256=sha256,
            )
            manifest_path = staging_dir / "manifest.json"
            try:
                _atomic_write_json(manifest_path, premanifest.to_dict())
            except (OSError, TypeError, ValueError) as exc:
                raise _integrity_error("写入 pre-restore manifest 失败", exc) from exc
            self._validate_manifest_at(manifest_path, staging_dir)
            os.replace(staging_dir, final_dir)
            published = True
            repository._fsync_directory(self.backup_root)
            self._append_pre_restore_log(
                backup_id,
                premanifest,
                operation_id,
                restored_at,
                original_existed=True,
                original_size=original_size,
            )
            return backup_id, final_dir / DATABASE_FILE
        except InventoryError:
            if not published:
                _cleanup_unpublished_prebackup(staging_dir, final_dir, backup_root_created, self.backup_root, log_root_created, self.log_root)
            raise
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
            if not published:
                _cleanup_unpublished_prebackup(staging_dir, final_dir, backup_root_created, self.backup_root, log_root_created, self.log_root)
            raise _integrity_error("创建 pre-restore backup 失败", exc) from exc

    def _attempt_rollback(
        self,
        repository: InventoryRepository,
        prebackup_snapshot: Path | None,
        operation_id: str,
    ) -> BaseException | None:
        """Restore the pre-restore live state; return the rollback error or None."""
        if prebackup_snapshot is None:
            try:
                repository._delete_db()
            except (InventoryError, OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
                return exc
            return None

        rollback_dir = self.tmp_root / f".{operation_id}-rollback"
        rollback_stage = rollback_dir / DATABASE_FILE
        try:
            rollback_dir.mkdir(parents=True, exist_ok=True)
            repository._rollback_from_snapshot(prebackup_snapshot, rollback_stage)
        except (InventoryError, OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
            return exc
        finally:
            _remove_tree(rollback_dir)
        return None

    def _make_operation_id(self, restored_at: str) -> str:
        if self.operation_id_factory is None:
            return f"{restored_at.replace('-', '').replace(':', '').replace('+', '')}-restore"
        operation_id = self.operation_id_factory(restored_at)
        if not isinstance(operation_id, str) or _BACKUP_ID_PATTERN.fullmatch(operation_id) is None:
            raise _invalid_request("restore operation id 必须是安全文件名")
        return operation_id

    def _append_restore_log(
        self,
        operation_id: str,
        restored_at: str,
        manifest: InventoryBackupManifest,
    ) -> None:
        event = {
            "event": "inventory_restore",
            "status": "validated",
            "apply": False,
            "restore_at": restored_at,
            "operation_id": operation_id,
            "schema": manifest.schema_version,
            "size": manifest.file_size,
            "sha": manifest.sha256,
        }
        line = json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        self._append_log_line(line, "写入 restore 日志失败")

    def _append_pre_restore_log(
        self,
        backup_id: str,
        manifest: InventoryBackupManifest,
        operation_id: str,
        restored_at: str,
        *,
        original_existed: bool,
        original_size: int,
    ) -> None:
        event = {
            "event": "inventory_restore",
            "status": "pre_restore_backup",
            "purpose": "pre_restore",
            "backup_id": backup_id,
            "backup_at": manifest.backup_at,
            "restore_at": restored_at,
            "operation_id": operation_id,
            "schema": manifest.schema_version,
            "size": manifest.file_size,
            "sha": manifest.sha256,
            "original_existed": original_existed,
            "original_size": original_size,
        }
        line = json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        self._append_log_line(line, "写入 pre-restore 日志失败")

    def _append_applied_log(
        self,
        *,
        operation_id: str,
        restored_at: str,
        manifest: InventoryBackupManifest,
        staging_size: int,
        staging_sha: str,
        original_existed: bool,
        original_size: int,
        pre_restore_backup_id: str | None,
    ) -> None:
        event = {
            "event": "inventory_restore",
            "status": "applied",
            "apply": True,
            "restore_at": restored_at,
            "operation_id": operation_id,
            "schema": manifest.schema_version,
            "size": staging_size,
            "sha": staging_sha,
            "original_existed": original_existed,
            "original_size": original_size,
            "pre_restore_backup_id": pre_restore_backup_id,
        }
        line = json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        self._append_log_line(line, "写入 restore applied 日志失败")

    def _append_log_line(self, line: str, failure_message: str) -> None:
        """Append one durable log line, truncating back on write/flush/fsync failure.

        Any failure while appending restores the file to its pre-append length
        and persists the truncation so no complete or partial fake event is
        ever left behind.
        """
        try:
            _ensure_directory(self.log_root)
            with self.log_path.open("a", encoding="utf-8") as handle:
                before = handle.tell()
                try:
                    handle.write(line)
                    handle.flush()
                    os.fsync(handle.fileno())
                except (OSError, ValueError, TypeError):
                    try:
                        handle.seek(before)
                        handle.truncate()
                        handle.flush()
                        os.fsync(handle.fileno())
                    except OSError:
                        pass
                    raise
        except (OSError, ValueError, TypeError) as exc:
            raise _integrity_error(failure_message, exc) from exc

    def validate_manifest(
        self,
        manifest_path: str | os.PathLike[str],
    ) -> InventoryBackupManifest:
        """Validate a portable manifest and its fixed sibling snapshot."""
        path = _resolve_path(manifest_path, "manifest_path")
        if path.name != "manifest.json":
            raise _integrity_error("inventory backup manifest 路径无效")
        return self._validate_manifest_at(path, path.parent)

    def _validate_manifest_at(
        self,
        manifest_path: Path,
        expected_parent: Path,
    ) -> InventoryBackupManifest:
        if manifest_path.name != "manifest.json" or manifest_path.parent != expected_parent:
            raise _integrity_error("inventory backup manifest 路径无效")
        manifest = _read_manifest(manifest_path)
        if manifest.schema_version != SCHEMA_VERSION:
            raise _integrity_error("inventory backup manifest schema 版本不匹配")
        snapshot_path = manifest_path.parent / DATABASE_FILE
        if not snapshot_path.is_file():
            raise _integrity_error("inventory backup snapshot 不存在")
        actual_size, actual_sha256 = _file_digest(snapshot_path)
        if actual_size != manifest.file_size or actual_sha256 != manifest.sha256:
            raise _integrity_error("inventory backup snapshot 校验失败")
        _validate_snapshot_database(snapshot_path, manifest.schema_version)
        try:
            names = {child.name for child in manifest_path.parent.iterdir()}
        except OSError as exc:
            raise _integrity_error("inventory backup 目录无法读取", exc) from exc
        if names != {DATABASE_FILE, "manifest.json"}:
            raise _integrity_error("inventory backup 目录内容不完整")
        return manifest

    def _make_backup_id(self, backup_at: str) -> str:
        if self.backup_id_factory is None:
            return backup_at.replace("-", "").replace(":", "").replace("+", "")
        backup_id = self.backup_id_factory(backup_at)
        if not isinstance(backup_id, str) or _BACKUP_ID_PATTERN.fullmatch(backup_id) is None:
            raise _invalid_request("inventory backup id 必须是安全文件名")
        return backup_id

    def _append_log(
        self,
        backup_id: str,
        manifest: InventoryBackupManifest,
    ) -> None:
        event = {
            "event": "inventory_backup",
            "status": "success",
            "backup_at": manifest.backup_at,
            "backup_id": backup_id,
            "schema": manifest.schema_version,
            "size": manifest.file_size,
            "sha": manifest.sha256,
        }
        line = json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        self._append_log_line(line, "写入库存备份日志失败")


def _default_clock() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_path(value: str | os.PathLike[str], field_name: str) -> Path:
    try:
        raw = os.fspath(value)
        if isinstance(raw, bytes) or not isinstance(raw, str) or not raw.strip():
            raise TypeError
        return Path(raw).expanduser().resolve(strict=False)
    except (OSError, TypeError, ValueError) as exc:
        raise _invalid_request(f"{field_name} 路径无效") from exc


def _resolve_directory_path(value: str | os.PathLike[str], field_name: str) -> Path:
    path = _resolve_path(value, field_name)
    if path == Path(path.anchor):
        raise _invalid_request(f"{field_name} 路径无效")
    return path


def _ensure_directory(path: Path) -> None:
    if path.exists() and not path.is_dir():
        raise _invalid_request("库存备份目录不是目录")
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)


def _normalize_backup_timestamp(value: str | datetime) -> str:
    parsed: datetime
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        source = value.strip()
        try:
            parsed = datetime.fromisoformat(
                source[:-1] + "+00:00" if source.endswith("Z") else source
            )
        except ValueError as exc:
            raise _internal_error("clock 返回了无效 ISO-8601 时间") from exc
    else:
        raise _internal_error("clock 返回了无效 ISO-8601 时间")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _internal_error("clock 不得返回无时区时间")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def _parse_aware_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    source = value.strip()
    try:
        parsed = datetime.fromisoformat(
            source[:-1] + "+00:00" if source.endswith("Z") else source
        )
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _is_canonical_utc_timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", value) is None:
        return False
    parsed = _parse_aware_timestamp(value)
    if parsed is None:
        return False
    return parsed.isoformat(timespec="microseconds").replace("+00:00", "Z") == value


def _file_digest(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
    except OSError as exc:
        raise _integrity_error("库存备份文件无法读取", exc) from exc
    return size, digest.hexdigest()


def _open_immutable_snapshot(path: Path) -> sqlite3.Connection:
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


def _copy_snapshot_to_stage(source_path: Path, stage_path: Path) -> None:
    source_before = _file_digest(source_path)
    source: sqlite3.Connection | None = None
    target: sqlite3.Connection | None = None
    try:
        source = _open_immutable_snapshot(source_path)
        target = sqlite3.connect(str(stage_path), isolation_level=None)
        source.backup(target)
    finally:
        if target is not None:
            target.close()
        if source is not None:
            source.close()
    source_after = _file_digest(source_path)
    if source_after != source_before:
        raise _integrity_error("restore source snapshot 在复制期间发生变化")


def _validate_snapshot_logical_read(path: Path) -> None:
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_immutable_snapshot(path)
        connection.execute("SELECT count(*) FROM inventory_balances").fetchone()
        connection.execute("SELECT count(*) FROM inventory_movements").fetchone()
    except InventoryError:
        raise
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
        raise _integrity_error("restore staging snapshot 无法读取", exc) from exc
    finally:
        if connection is not None:
            connection.close()


def _restore_product_keys(
    catalog_repository: CatalogRepository,
    stage_path: Path,
) -> tuple[str, ...]:
    try:
        catalog_keys = catalog_repository.list()
    except (ProductStoreError, OSError, TypeError, ValueError) as exc:
        raise _integrity_error("restore catalog 无法读取", exc) from exc

    connection: sqlite3.Connection | None = None
    try:
        connection = _open_immutable_snapshot(stage_path)
        database_keys = {
            row[0]
            for row in connection.execute(
                "SELECT product_key FROM inventory_balances "
                "UNION SELECT product_key FROM inventory_movements"
            )
        }
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
        raise _integrity_error("restore staging product keys 无法读取", exc) from exc
    finally:
        if connection is not None:
            connection.close()

    all_keys = set(catalog_keys) | database_keys
    if any(not isinstance(product_key, str) or not product_key.strip() for product_key in all_keys):
        raise _integrity_error("restore product key 无效")
    return tuple(sorted(all_keys))


def _atomic_write_json(path: Path, value: Mapping[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except (OSError, TypeError, ValueError):
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_manifest(path: Path) -> InventoryBackupManifest:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        return InventoryBackupManifest.from_dict(value)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise _integrity_error("inventory backup manifest 无效", exc) from exc


def _validate_snapshot_database(path: Path, schema_version: int) -> None:
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_immutable_snapshot(path)
        version_row = connection.execute("PRAGMA user_version").fetchone()
        if version_row is None or int(version_row[0]) != schema_version:
            raise _integrity_error("inventory backup SQLite schema 版本不匹配")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not {"inventory_balances", "inventory_movements"}.issubset(tables):
            raise _integrity_error("inventory backup SQLite schema 缺少表")
        balance_columns = tuple(
            row[1]
            for row in connection.execute("PRAGMA table_info('inventory_balances')")
        )
        movement_columns = tuple(
            row[1]
            for row in connection.execute("PRAGMA table_info('inventory_movements')")
        )
        if balance_columns != _BALANCE_COLUMNS or movement_columns != _MOVEMENT_COLUMNS:
            raise _integrity_error("inventory backup SQLite schema 列不匹配")
    except InventoryError:
        raise
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as exc:
        raise _integrity_error("inventory backup SQLite 无法读取", exc) from exc
    finally:
        if connection is not None:
            connection.close()


def _strict_remove_tree(path: Path) -> None:
    """Recursively remove one directory tree and propagate failures.

    The restore apply success path uses this so leftover staging triggers a
    rollback instead of being silently swallowed.
    """
    try:
        if not path.exists():
            return
        if not path.is_dir() or path.is_symlink():
            path.unlink(missing_ok=True)
            return
        for child in path.iterdir():
            _strict_remove_tree(child)
        path.rmdir()
    except OSError as exc:
        raise _integrity_error("清理 restore 暂存失败", exc) from exc


def _strict_remove_empty_directory(path: Path) -> None:
    """Remove one empty directory created by the operation, propagating failures."""
    try:
        if path.exists():
            path.rmdir()
    except OSError as exc:
        raise _integrity_error("清理 restore 暂存失败", exc) from exc


def _remove_tree(path: Path) -> None:
    try:
        if not path.exists():
            return
        if not path.is_dir() or path.is_symlink():
            path.unlink(missing_ok=True)
            return
        for child in path.iterdir():
            _remove_tree(child)
        path.rmdir()
    except OSError:
        pass


def _remove_empty_directory(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


def _not_initialized() -> InventoryError:
    return InventoryError("inventory_not_initialized", "库存尚未初始化")


def _invalid_request(message: str) -> InventoryError:
    return InventoryError("invalid_request", message)


def _cleanup_unpublished_prebackup(
    staging_dir: Path,
    final_dir: Path,
    backup_root_created: bool,
    backup_root: Path,
    log_root_created: bool,
    log_root: Path,
) -> None:
    """Remove a pre-restore backup that was never published."""
    if staging_dir.exists():
        _remove_tree(staging_dir)
    if backup_root_created and not final_dir.exists():
        _remove_empty_directory(backup_root)
    if log_root_created:
        _remove_empty_directory(log_root)


def _non_sensitive_error_info(exc: BaseException) -> dict[str, str]:
    """Return a stable, non-sensitive ``{code, message}`` description."""
    if isinstance(exc, InventoryError):
        return {"code": exc.code, "message": exc.message}
    if isinstance(exc, OSError):
        return {"code": "os_error", "message": exc.strerror or exc.__class__.__name__}
    if isinstance(exc, sqlite3.DatabaseError):
        return {"code": "sqlite_error", "message": exc.__class__.__name__}
    if isinstance(exc, TypeError):
        return {"code": "type_error", "message": ""}
    if isinstance(exc, ValueError):
        return {"code": "value_error", "message": ""}
    return {"code": "unknown_error", "message": ""}


def _double_failure_error(
    primary: BaseException,
    rollback_error: BaseException,
) -> InventoryError:
    return _integrity_error(
        "restore 回滚失败",
        details={
            "primary": _non_sensitive_error_info(primary),
            "rollback": _non_sensitive_error_info(rollback_error),
        },
    )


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


def _internal_error(message: str) -> InventoryError:
    return InventoryError("internal_error", message)


__all__ = [
    "DATABASE_FILE",
    "InventoryBackupManifest",
    "InventoryBackupProbe",
    "InventoryBackupResult",
    "InventoryBackupService",
    "InventoryRestoreResult",
    "MANIFEST_VERSION",
]
