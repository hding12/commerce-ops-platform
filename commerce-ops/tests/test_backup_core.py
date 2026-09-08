"""S7-02 backup core 内核测试（B1 create + C0 合同 + 确定性 verify 内核）。

只使用 ``tmp_path`` 与合成临时根（显式 ``COMMERCE_OPS_DATA_ROOT`` /
``COMMERCE_OPS_SECRETS_ROOT``）；不读取正式运行态/secrets/媒体/日志。覆盖：

- 成功：合成数据根（多个 Revision + media blobs + 无主 blob）备份 → 自动 verify
  通过 → 独立 ``verify_backup`` 与落盘 verify-report 逐字节一致；重复 verify 字节
  一致且备份目录零写（内容/mtime 不变）。
- 幂等/冲突：同 backup_id 且 manifest.sha256 完全相同（同 occurred_at + 同内容）
  → 幂等 no-op 零写；同 id 但 occurred_at 不同或内容变化 → ``backup_exists``
  冲突且不覆盖既有备份。
- 前置阻断：锁等待超时（``wait_timeout``）、非终态行（``recovery_required`` /
  ``in_flight_work``）、DB 侧车（``db_sidecar_present``）、源符号链接/未知内容
  （``unknown_source_content``）、复制期间源漂移（``source_drift``）与复制中断清理
  （不产生正式备份、staging 清理干净）。
- 独立 verify fail-closed：integrity / FK / schema 台账漂移与版本不一致 / payload
  文件篡改与缺失（``manifest_mismatch``）/ verify-report 篡改与删除（``corrupt_backup``）
  / 目录额外未知文件（``corrupt_backup``）。
- 自动 verify 的引用失败（源 DB 行↔树不一致）：``reference_missing`` /
  ``missing_blob`` → create blocked（该备份不成立，不产生正式备份）。
- 授权/参数：非 CLI、非 Admin 拒绝；备份目录与数据根重叠拒绝；manifest 记录运行模式。
- 不实现 restore / migration / CLI。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from commerce_ops.application.backup import (
    MANIFEST_FILENAME,
    MANIFEST_SHA256_FILENAME,
    VERIFY_REPORT_FILENAME,
    BackupCreateService,
    BackupManifest,
    verify_backup,
)
import commerce_ops.application.backup.service as backup_service
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    PermissionDeniedError,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
    InvalidStateError,
)
from commerce_ops.application.system import MaintenanceWriteGate
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.system import (
    SQLiteSystemStateAuditRepository,
    SQLiteSystemStateRepository,
)

_T0 = datetime(2026, 9, 8, 2, 0, 0, tzinfo=timezone.utc)
_HEX64 = "0123456789abcdef" * 4


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _at(seconds: int) -> datetime:
    return _T0 + timedelta(seconds=seconds)


def _iso(seconds: int) -> str:
    # 定宽 UTC 文本（微秒 6 位）：与 infra `_time` 存储约定一致，满足 migration
    # evidence 表的时间 GLOB 约束。
    value = _at(seconds).astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _hex(n: int) -> str:
    return f"{n:064x}"


# ---------------------------------------------------------------------------
# 合成栈
# ---------------------------------------------------------------------------


@dataclass
class Stack:
    base: Path
    paths: DataPaths
    database: SQLiteDatabase
    gate: MaintenanceWriteGate
    lock: GlobalWriteLock
    audit: "_FakeAudit"
    service: BackupCreateService
    backups_dir: Path


class _FakeAudit:
    """内存管理审计端口（记录事件；与源 DB 完全隔离，保证备份字节稳定）。"""

    def __init__(self) -> None:
        self.events: list[object] = []

    def append(self, event: object) -> None:
        self.events.append(event)

    def get(self, event_id: str) -> object | None:
        for event in self.events:
            if getattr(event, "event_id") == event_id:
                return event
        return None

    def list(self, *, limit: int) -> list[object]:
        return list(reversed(self.events))[:limit]


def _make_stack(base: Path) -> Stack:
    data_root = base / "data-root"
    secrets_root = base / "secrets-root"
    config = RuntimeConfig(data_root=str(data_root), secrets_root=str(secrets_root))
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(paths.db_path)
    database.migrate()
    system = SQLiteSystemStateRepository(database)
    state_audit = SQLiteSystemStateAuditRepository(database)
    gate_audit = SQLiteAuditEventRepository(database)
    gate = MaintenanceWriteGate(
        system_state_repository=system,
        state_audit_repository=state_audit,
        audit_repository=gate_audit,
    )
    lock = GlobalWriteLock(Path(paths.db_path + ".lock"))
    fake_audit = _FakeAudit()
    service = BackupCreateService(
        paths=paths,
        gate=gate,
        write_lock=lock,
        audit_repository=fake_audit,
    )
    backups_dir = base / "backups"
    return Stack(
        base=base,
        paths=paths,
        database=database,
        gate=gate,
        lock=lock,
        audit=fake_audit,
        service=service,
        backups_dir=backups_dir,
    )


@pytest.fixture
def stack(tmp_path) -> Stack:
    return _make_stack(tmp_path)


def _conn(db: SQLiteDatabase) -> sqlite3.Connection:
    conn = sqlite3.connect(db.path, autocommit=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _count(db: SQLiteDatabase, sql: str) -> int:
    conn = _conn(db)
    try:
        row = conn.execute(sql).fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def _row(db: SQLiteDatabase, sql: str) -> sqlite3.Row | None:
    conn = _conn(db)
    try:
        return conn.execute(sql).fetchone()
    finally:
        conn.close()


def _run_sql(db: SQLiteDatabase, sql: str) -> None:
    conn = _conn(db)
    try:
        conn.execute(sql)
    finally:
        conn.close()


def _cli(actor: str = "admin-1", **overrides: object) -> ExecutionContext:
    values: dict[str, object] = {
        "actor": actor,
        "source": Source.CLI,
        "capabilities": capabilities_for_role(Role.ADMIN),
        "request_id": "req-1",
    }
    values.update(overrides)
    return ExecutionContext(**values)  # type: ignore[arg-type]


def _seed_revision(
    stack: Stack,
    *,
    product_key: str,
    revision_id: str,
    mutation_seq: int,
    blob_contents: dict[str, bytes] | None = None,
    extra_unreferenced_blob: bytes | None = None,
) -> dict[str, object]:
    """合成一个「DB 行 + 权威 Revision 文档 + media blobs」完整一致的数据根。"""
    blob_contents = blob_contents or {}
    root = stack.paths.real_data_root
    revision_dir = Path(root) / "revisions" / product_key / revision_id
    revision_dir.mkdir(parents=True, exist_ok=True)

    blobs: list[dict[str, object]] = []
    for basename, content in sorted(blob_contents.items()):
        sha = _sha256(content)
        (Path(root) / "media-blobs" / sha).write_bytes(content)
        blobs.append({"sha256": sha, "filenames": [basename]})
    blobs.sort(key=lambda entry: str(entry["sha256"]))

    product_payload = {"product_key": product_key, "revision_id": revision_id}
    product_json = _canonical(product_payload)
    media_manifest = _canonical(
        {
            "schema_version": 1,
            "product_key": product_key,
            "blobs": blobs,
        }
    )
    (revision_dir / "product.json").write_bytes(product_json)
    (revision_dir / "media-manifest.json").write_bytes(media_manifest)

    mutation_id = f"mut-{mutation_seq}"
    mutation_key = f"idem-{mutation_seq}"
    created = _iso(mutation_seq * 2)
    completed = _iso(mutation_seq * 2 + 1)
    conn = _conn(stack.database)
    try:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status,"
            " idempotency_key, payload_ref, created_at, updated_at, completed_at,"
            " needs_review_reason)"
            " VALUES (?, ?, 'completed', ?, ?, ?, ?, ?, NULL)",
            (
                mutation_id,
                "product.apply",
                mutation_key,
                f"stage-{_hex(mutation_seq)}",
                created,
                completed,
                completed,
            ),
        )
        conn.execute(
            "INSERT INTO product_revisions (revision_id, product_key, revision_number,"
            " parent_revision_id, product_sha256, media_manifest_sha256, mutation_id,"
            " changed_by, change_reason, created_at, restored_from_revision_id)"
            " VALUES (?, ?, 1, NULL, ?, ?, ?, 'seed-admin', 'fixture', ?, NULL)",
            (
                revision_id,
                product_key,
                _sha256(product_json),
                _sha256(media_manifest),
                mutation_id,
                created,
            ),
        )
    finally:
        conn.close()

    if extra_unreferenced_blob is not None:
        (Path(root) / "media-blobs" / _sha256(extra_unreferenced_blob)).write_bytes(
            extra_unreferenced_blob
        )
    return {
        "product_json": product_json,
        "media_manifest_json": media_manifest,
        "product_sha256": _sha256(product_json),
        "media_manifest_sha256": _sha256(media_manifest),
    }


def _seed_default(stack: Stack) -> None:
    _seed_revision(
        stack,
        product_key="chal-azul-001",
        revision_id="rev-0001",
        mutation_seq=1,
        blob_contents={"foto-frontal.jpg": b"\x89PNG-fake-frontal-001"},
    )
    _seed_revision(
        stack,
        product_key="chal-azul-002",
        revision_id="rev-0002",
        mutation_seq=2,
        blob_contents={"foto-frontal.jpg": b"\x89PNG-fake-frontal-002"},
        extra_unreferenced_blob=b"gallery-only-blob-bytes",
    )


def _tree_snapshot(root: Path) -> tuple[tuple[str, int, int], ...]:
    rows: list[tuple[str, int, int]] = []
    for base, _dirs, files in os.walk(root, followlinks=False):
        for name in sorted(files):
            path = os.path.join(base, name)
            info = os.lstat(path)
            rows.append(
                (
                    os.path.relpath(path, root),
                    int(info.st_size),
                    int(info.st_mtime_ns),
                )
            )
    return tuple(sorted(rows))


def _top_entries(root: Path) -> set[str]:
    return set(os.listdir(root))


def _reason(exc: BaseException) -> str:
    assert isinstance(exc, CommerceOpsError)
    details = exc.details
    reason = details.get("reason")
    assert isinstance(reason, str)
    return reason


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------


class TestCreateSuccess:
    def test_created_backup_verified_with_expected_layout(self, stack: Stack) -> None:
        _seed_default(stack)
        result = stack.service.create(
            _cli(),
            backup_dir=str(stack.backups_dir),
            backup_id="bck-main-001",
            occurred_at=_at(100),
            event_id="evt-bck-main-001",
        )
        assert result.status == "created"
        assert result.backup_id == "bck-main-001"
        assert result.manifest_sha256 and result.verify_report_sha256
        backup_root = Path(result.backup_dir)
        assert backup_root == stack.backups_dir / "bck-main-001"
        assert _top_entries(backup_root) == {
            "manifest.json",
            "manifest.sha256",
            "verify-report.json",
            "db",
            "revisions",
            "media-blobs",
        }
        # db 目录内只有 sqlite 文件（正式备份不含锁文件/侧车）。
        assert _top_entries(backup_root / "db") == {"commerce-ops.sqlite3"}
        # manifest 锚点自洽。
        manifest_bytes = (backup_root / MANIFEST_FILENAME).read_bytes()
        assert (backup_root / MANIFEST_SHA256_FILENAME).read_text().strip() == _sha256(
            manifest_bytes
        )
        manifest = BackupManifest.parse_bytes(manifest_bytes)
        assert manifest.backup_id == "bck-main-001"
        assert manifest.schema_version == 1
        assert manifest.kind == "commerce-ops-backup"
        assert manifest.source_runtime_mode == "maintenance_read_only"
        assert manifest.counts_jsonable() == {
            "files": 8,
            "revisions": 2,
            "media_blobs": 3,
        }
        assert list(manifest.exclusions) == ["staging", "secrets", "logs"]
        assert manifest.database.schema_version >= 13
        assert manifest.database.ledger
        # manifest.files 只锚定 payload。
        relpaths = [entry.relpath for entry in manifest.files]
        assert set(relpaths) == {
            "db/commerce-ops.sqlite3",
            "revisions/chal-azul-001/rev-0001/media-manifest.json",
            "revisions/chal-azul-001/rev-0001/product.json",
            "revisions/chal-azul-002/rev-0002/media-manifest.json",
            "revisions/chal-azul-002/rev-0002/product.json",
            "media-blobs/" + _sha256(b"gallery-only-blob-bytes"),
            "media-blobs/" + _sha256(b"\x89PNG-fake-frontal-001"),
            "media-blobs/" + _sha256(b"\x89PNG-fake-frontal-002"),
        }
        # 源与副本一致性：副本 DB 行数与源一致。
        assert _count(stack.database, "SELECT count(*) FROM product_revisions") == 2
        assert _count(
            sqlite_db_of(backup_root / "db" / "commerce-ops.sqlite3"),
            "SELECT count(*) FROM product_revisions",
        ) == 2
        # 副本文件的字节与源一致。
        source_doc = (
            Path(stack.paths.real_data_root)
            / "revisions/chal-azul-001/rev-0001/product.json"
        ).read_bytes()
        copied_doc = (backup_root / "revisions/chal-azul-001/rev-0001/product.json").read_bytes()
        assert copied_doc == source_doc

        # 独立 verify：重算结果与落盘 verify-report 逐字节一致。
        report = verify_backup(backup_root)
        assert report.canonical_bytes == (
            backup_root / VERIFY_REPORT_FILENAME
        ).read_bytes()
        assert report.backup_id == "bck-main-001"
        assert report.files_expected == 8
        assert report.references_revisions == 2
        assert report.references_blobs == 2

    def test_verify_is_read_only_and_repeatable_bytes_identical(
        self, stack: Stack
    ) -> None:
        _seed_default(stack)
        result = stack.service.create(
            _cli(),
            backup_dir=str(stack.backups_dir),
            backup_id="bck-main-002",
            occurred_at=_at(100),
            event_id="evt-bck-main-002",
        )
        backup_root = Path(result.backup_dir)
        before = _tree_snapshot(backup_root)
        first = verify_backup(backup_root)
        second = verify_backup(backup_root)
        assert first.canonical_bytes == second.canonical_bytes
        assert first.canonical_bytes == (backup_root / VERIFY_REPORT_FILENAME).read_bytes()
        # 零写：重复 verify 后备份目录内容与 mtime 完全不变。
        assert _tree_snapshot(backup_root) == before
        assert _top_entries(backup_root) == {
            "manifest.json",
            "manifest.sha256",
            "verify-report.json",
            "db",
            "revisions",
            "media-blobs",
        }

    def test_audit_success_event_recorded(self, stack: Stack) -> None:
        _seed_default(stack)
        result = stack.service.create(
            _cli(actor="admin-7"),
            backup_dir=str(stack.backups_dir),
            backup_id="bck-audit-001",
            occurred_at=_at(100),
            event_id="evt-audit-001",
        )
        assert len(stack.audit.events) == 1
        event = stack.audit.events[0]
        assert event.event_id == "evt-audit-001"
        assert event.action == "backup.create"
        assert event.object_type == "backup"
        assert event.object_id == result.backup_id
        assert event.result.value == "success"

    def test_manifest_records_write_enabled_source_mode(self, stack: Stack) -> None:
        _seed_default(stack)
        _run_sql(
            stack.database,
            "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
            " VALUES (1, 'write_enabled', '" + _iso(90) + "', 'admin-1', 'fixture switch')",
        )
        result = stack.service.create(
            _cli(),
            backup_dir=str(stack.backups_dir),
            backup_id="bck-mode-001",
            occurred_at=_at(100),
            event_id="evt-mode-001",
        )
        manifest = BackupManifest.parse_bytes(
            (Path(result.backup_dir) / MANIFEST_FILENAME).read_bytes()
        )
        assert manifest.source_runtime_mode == "write_enabled"


def sqlite_db_of(path: Path) -> SQLiteDatabase:
    return SQLiteDatabase(str(path))


# ---------------------------------------------------------------------------
# 幂等 / 冲突
# ---------------------------------------------------------------------------


class TestIdempotencyConflict:
    def test_repeated_backup_id_same_manifest_is_idempotent_noop_zero_write(
        self, stack: Stack
    ) -> None:
        """§4.3：同 backup_id 且 manifest.sha256 完全相同（同 occurred_at + 同内容）
        → 幂等 no-op，零写既有备份。"""
        _seed_default(stack)
        first = stack.service.create(
            _cli(),
            backup_dir=str(stack.backups_dir),
            backup_id="bck-reuse-001",
            occurred_at=_at(100),
            event_id="evt-reuse-001",
        )
        backup_root = Path(first.backup_dir)
        before = _tree_snapshot(backup_root)
        # 同一逻辑请求重试：同一 backup_id + 同一 occurred_at（manifest 逐字节一致）。
        second = stack.service.create(
            _cli(),
            backup_dir=str(stack.backups_dir),
            backup_id="bck-reuse-001",
            occurred_at=_at(100),
            event_id="evt-reuse-002",
        )
        assert second.status == "idempotent_noop"
        assert second.manifest_sha256 == first.manifest_sha256
        assert Path(second.backup_dir) == backup_root
        # 零写：既有备份内容/mtime 完全不变；没有重复目录或残留 staging。
        assert _tree_snapshot(backup_root) == before
        assert _top_entries(stack.backups_dir) == {"bck-reuse-001"}

    def test_same_backup_id_different_occurred_at_is_not_idempotent(self, stack: Stack) -> None:
        """§4.3：manifest 含 created_at；同 backup_id + 同内容但不同 occurred_at
        → manifest 不同（manifest.sha256 不同）→ backup_exists，绝不覆盖。"""
        _seed_default(stack)
        first = stack.service.create(
            _cli(),
            backup_dir=str(stack.backups_dir),
            backup_id="bck-time-001",
            occurred_at=_at(100),
            event_id="evt-time-001",
        )
        backup_root = Path(first.backup_dir)
        before = _tree_snapshot(backup_root)
        with pytest.raises(ConflictError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-time-001",
                occurred_at=_at(200),
                event_id="evt-time-002",
            )
        assert _reason(caught.value) == "backup_exists"
        # 绝不覆盖：既有备份原样，无残留 staging / 新目录。
        assert _tree_snapshot(backup_root) == before
        assert _top_entries(stack.backups_dir) == {"bck-time-001"}

    def test_same_backup_id_with_changed_content_conflicts_without_overwrite(
        self, stack: Stack
    ) -> None:
        _seed_default(stack)
        first = stack.service.create(
            _cli(),
            backup_dir=str(stack.backups_dir),
            backup_id="bck-conflict-001",
            occurred_at=_at(100),
            event_id="evt-conflict-001",
        )
        backup_root = Path(first.backup_dir)
        before = _tree_snapshot(backup_root)
        # 源内容变化：新增一个 Revision。
        _seed_revision(
            stack,
            product_key="chal-azul-003",
            revision_id="rev-0003",
            mutation_seq=3,
        )
        with pytest.raises(ConflictError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-conflict-001",
                occurred_at=_at(200),
                event_id="evt-conflict-002",
            )
        assert _reason(caught.value) == "backup_exists"
        # 绝不覆盖：既有备份原样，没有残留 staging / 新目录。
        assert _tree_snapshot(backup_root) == before
        assert _top_entries(stack.backups_dir) == {"bck-conflict-001"}
        verify_backup(backup_root)

    def test_failure_audit_append_never_masks_original_error(self, stack: Stack) -> None:
        """失败路径的审计追加为 best-effort：审计存储故障绝不掩盖原始阻断原因。"""
        _seed_default(stack)
        _seed_revision(
            stack,
            product_key="chal-azul-004",
            revision_id="rev-0004",
            mutation_seq=4,
        )
        _run_sql(
            stack.database,
            "UPDATE mutation_journal SET status = 'pending', completed_at = NULL"
            " WHERE mutation_id = 'mut-4'",
        )
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-ev-001",
                occurred_at=_at(100),
                event_id="evt-dup-001",
            )
        assert _reason(caught.value) == "recovery_required"
        assert len(stack.audit.events) == 1  # 失败审计已记录

        class _FailingAudit(_FakeAudit):
            def append(self, event: object) -> None:
                raise ConflictError(
                    "duplicate event_id", details={"reason": "duplicate_event_id"}
                )

        failing_service = BackupCreateService(
            paths=stack.paths,
            gate=stack.gate,
            write_lock=stack.lock,
            audit_repository=_FailingAudit(),
        )
        # 第二次尝试仍阻断；失败审计 append 抛错被吞掉，原始 reason 原样上抛。
        with pytest.raises(CommerceOpsError) as caught:
            failing_service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-ev-001",
                occurred_at=_at(100),
                event_id="evt-dup-001",
            )
        assert _reason(caught.value) == "recovery_required"


# ---------------------------------------------------------------------------
# 前置阻断（写屏障 / 静止点 / 源安全）
# ---------------------------------------------------------------------------


class TestCreateBlocked:
    def test_lock_wait_timeout_blocks_and_cleans_up(self, stack: Stack) -> None:
        _seed_default(stack)
        lock_path = Path(stack.paths.db_path + ".lock")
        competing = GlobalWriteLock(lock_path)
        with competing:
            service = BackupCreateService(
                paths=stack.paths,
                gate=stack.gate,
                write_lock=GlobalWriteLock(lock_path, timeout=0.05),
                audit_repository=stack.audit,
            )
            with pytest.raises(CommerceOpsError) as caught:
                service.create(
                    _cli(),
                    backup_dir=str(stack.backups_dir),
                    backup_id="bck-lock-001",
                    occurred_at=_at(100),
                    event_id="evt-lock-001",
                )
        assert _reason(caught.value) == "wait_timeout"
        # 不产生正式备份、无残留 staging（备份根为空或不存在）。
        if stack.backups_dir.exists():
            assert _top_entries(stack.backups_dir) == set()
        else:
            assert True
        # 失败审计 reason = wait_timeout。
        assert len(stack.audit.events) == 1

    def test_pending_journal_blocks_with_recovery_required(self, stack: Stack) -> None:
        _seed_default(stack)
        _seed_revision(
            stack,
            product_key="chal-azul-005",
            revision_id="rev-0005",
            mutation_seq=5,
        )
        _run_sql(
            stack.database,
            "UPDATE mutation_journal SET status = 'pending', completed_at = NULL"
            " WHERE mutation_id = 'mut-5'",
        )
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-pending-001",
                occurred_at=_at(100),
                event_id="evt-pending-001",
            )
        assert _reason(caught.value) == "recovery_required"
        assert not stack.backups_dir.exists() or _top_entries(stack.backups_dir) == set()

    def test_pending_migration_run_blocks(self, stack: Stack) -> None:
        _seed_default(stack)
        _run_sql(
            stack.database,
            "INSERT INTO migration_run_intents (run_id, source_inventory_sha256,"
            " source_facts_sha256, conversion_plan_sha256, product_count, status,"
            " created_at, updated_at, completed_at, needs_review_reason)"
            " VALUES ('run-pending-1', '" + _hex(1) + "', '" + _hex(2) + "', '" + _hex(3)
            + "', 1, 'pending', '" + _iso(50) + "', '" + _iso(50) + "', NULL, NULL)",
        )
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-run-001",
                occurred_at=_at(100),
                event_id="evt-run-001",
            )
        assert _reason(caught.value) == "recovery_required"

    def test_pending_channel_job_blocks_with_in_flight_work(self, stack: Stack) -> None:
        _seed_default(stack)
        # 合成 channel_jobs pending 行（fixture 连接不强制 FK；阻塞发生在任何 DB
        # 校验之前，reason = in_flight_work）。
        conn = sqlite3.connect(stack.database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO channel_jobs (job_id, job_type, submission_id, created_by,"
                " created_at, updated_at, status)"
                " VALUES ('job-pending-1', 'submit', 'sub-dangling', 'admin-1', '"
                + _iso(40)
                + "', '" + _iso(40) + "', 'pending')",
            )
        finally:
            conn.close()
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-job-001",
                occurred_at=_at(100),
                event_id="evt-job-001",
            )
        assert _reason(caught.value) == "in_flight_work"

    def test_db_sidecar_present_blocks(self, stack: Stack) -> None:
        _seed_default(stack)
        sidecar = Path(stack.paths.db_path + "-wal")
        sidecar.write_bytes(b"")
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-sidecar-001",
                occurred_at=_at(100),
                event_id="evt-sidecar-001",
            )
        assert _reason(caught.value) == "db_sidecar_present"

    def test_unknown_content_at_data_root_blocks(self, stack: Stack) -> None:
        _seed_default(stack)
        (Path(stack.paths.real_data_root) / "stray-file.txt").write_text("nope")
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-unknown-001",
                occurred_at=_at(100),
                event_id="evt-unknown-001",
            )
        assert _reason(caught.value) == "unknown_source_content"

    def test_symlink_in_source_blocks(self, stack: Stack) -> None:
        _seed_default(stack)
        target = stack.base / "outside-link-target"
        target.mkdir()
        os.symlink(target, Path(stack.paths.real_data_root) / "evil-link")
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-symlink-001",
                occurred_at=_at(100),
                event_id="evt-symlink-001",
            )
        assert _reason(caught.value) == "unknown_source_content"

    def test_symlink_replacing_revision_doc_blocks(self, stack: Stack) -> None:
        _seed_default(stack)
        doc = (
            Path(stack.paths.real_data_root)
            / "revisions/chal-azul-001/rev-0001/product.json"
        )
        doc.unlink()
        outside = stack.base / "outside-content"
        outside.write_bytes(b"{}")
        os.symlink(outside, doc)
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-symlink-doc-001",
                occurred_at=_at(100),
                event_id="evt-symlink-doc-001",
            )
        assert _reason(caught.value) == "unknown_source_content"

    def test_source_drift_during_copy_blocks_and_cleans(self, stack: Stack, monkeypatch) -> None:
        _seed_default(stack)
        original_enumerate = backup_service._enumerate_source

        def drifting_enumerate(paths: object):
            entries = original_enumerate(paths)
            # 枚举后、复制前模拟并发写入：篡改一个源文件（尺寸变化 → drift）。
            blob_sha = _sha256(b"\x89PNG-fake-frontal-001")
            target = Path(stack.paths.media_blobs_root) / blob_sha
            with target.open("ab") as handle:
                handle.write(b"late-writer-bytes")
            return entries

        monkeypatch.setattr(backup_service, "_enumerate_source", drifting_enumerate)
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-drift-001",
                occurred_at=_at(100),
                event_id="evt-drift-001",
            )
        assert _reason(caught.value) == "source_drift"
        # 复制中断：staging 清理干净，无正式备份、无残留。
        if stack.backups_dir.exists():
            assert _top_entries(stack.backups_dir) == set()

    def test_copy_interruption_cleans_staging_and_no_formal_backup(
        self, stack: Stack, monkeypatch
    ) -> None:
        _seed_default(stack)
        original_write = backup_service.write_file_synced
        state = {"calls": 0}

        def flaky_write(path: str, content: bytes, *, mode: int = 0o600) -> None:
            if state["calls"] >= 2:
                raise OSError("injected disk-full during copy")
            state["calls"] += 1
            return original_write(path, content, mode=mode)

        monkeypatch.setattr(backup_service, "write_file_synced", flaky_write)
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-interrupt-001",
                occurred_at=_at(100),
                event_id="evt-interrupt-001",
            )
        assert caught.value.code is ErrorCode.INTERNAL_ERROR
        # 不产生正式备份；备份根为空（staging 已清理、无部分内容）。
        assert _top_entries(stack.backups_dir) == set()

    def test_non_cli_and_non_admin_contexts_denied(self, stack: Stack) -> None:
        _seed_default(stack)
        web_admin = _cli(source=Source.WEB)
        with pytest.raises(PermissionDeniedError) as caught:
            stack.service.create(
                web_admin,
                backup_dir=str(stack.backups_dir),
                backup_id="bck-denied-001",
                occurred_at=_at(100),
                event_id="evt-denied-001",
            )
        assert _reason(caught.value) == "cli_source_required"
        viewer = _cli(capabilities=frozenset({Capability.READ}))
        with pytest.raises(PermissionDeniedError) as caught:
            stack.service.create(
                viewer,
                backup_dir=str(stack.backups_dir),
                backup_id="bck-denied-002",
                occurred_at=_at(100),
                event_id="evt-denied-002",
            )
        assert _reason(caught.value) == "admin_capability_required"
        assert len(stack.audit.events) == 2  # 两次 denied 均审计

    def test_backup_dir_overlapping_data_root_rejected(self, stack: Stack) -> None:
        _seed_default(stack)
        inside = Path(stack.paths.real_data_root) / "nested-backups"
        with pytest.raises(ConfigurationError):
            stack.service.create(
                _cli(),
                backup_dir=str(inside),
                backup_id="bck-overlap-001",
                occurred_at=_at(100),
                event_id="evt-overlap-001",
            )
        assert not inside.exists()


# ---------------------------------------------------------------------------
# 独立 verify：篡改/损坏 fail-closed
# ---------------------------------------------------------------------------


def _create_verified_backup(stack: Stack, backup_id: str) -> Path:
    _seed_default(stack)
    result = stack.service.create(
        _cli(),
        backup_dir=str(stack.backups_dir),
        backup_id=backup_id,
        occurred_at=_at(100),
        event_id=f"evt-{backup_id}",
    )
    return Path(result.backup_dir)


class TestVerifyFailClosed:
    def test_verify_report_tampered(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-tamper-report-001")
        report = root / VERIFY_REPORT_FILENAME
        report.write_bytes(report.read_bytes() + b"\n")
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "corrupt_backup"

    def test_verify_report_deleted(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-missing-report-001")
        (root / VERIFY_REPORT_FILENAME).unlink()
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "corrupt_backup"

    def test_manifest_sha256_tampered(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-tamper-sha-001")
        (root / MANIFEST_SHA256_FILENAME).write_text("0" * 64)
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "corrupt_backup"

    def test_manifest_supplanted(self, stack: Stack) -> None:
        """替换 manifest 但不同步 manifest.sha256 → corrupt_backup。"""
        root = _create_verified_backup(stack, "bck-tamper-manifest-001")
        original = BackupManifest.parse_bytes((root / MANIFEST_FILENAME).read_bytes())
        forged = json.loads((root / MANIFEST_FILENAME).read_bytes())
        forged["created_at"] = "2020-01-01T00:00:00+00:00"
        (root / MANIFEST_FILENAME).write_bytes(_canonical(forged))
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "corrupt_backup"

    def test_extra_unknown_file_at_top_level(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-extra-001")
        (root / "surprise.txt").write_text("junk")
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "corrupt_backup"

    def test_extra_unknown_file_inside_db_dir(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-extra-db-001")
        (root / "db" / "extra.sqlite3-wal").write_bytes(b"")
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "corrupt_backup"

    def test_extra_unknown_file_inside_revision_dir(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-extra-rev-001")
        (root / "revisions/chal-azul-001/rev-0001" / "extra.json").write_text("{}")
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "corrupt_backup"

    def test_payload_file_tampered_is_manifest_mismatch(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-tamper-payload-001")
        doc = root / "revisions/chal-azul-001/rev-0001/product.json"
        doc.write_bytes(doc.read_bytes() + b" ")
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "manifest_mismatch"

    def test_payload_file_deleted_is_manifest_mismatch(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-delete-payload-001")
        (root / "media-blobs" / _sha256(b"gallery-only-blob-bytes")).unlink()
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "manifest_mismatch"

    def test_db_integrity_corruption(self, stack: Stack) -> None:
        """确定性破坏 SQLite header（file-format magic），使 payload 不可读。

        header magic 固定位于文件首 16 字节，与数据库文件大小/页布局无关；逐字节
        篡改数据区可能落在 SQLite integrity_check 不校验的字节上（此时文件内容哈希
        变化先被 manifest 复核捕获 → manifest_mismatch）。覆盖 magic 后 SQLite 在
        任何查询时都判定 ``file is not a database``，而 SQLite 三查（第 1 项）位于
        manifest 文件哈希复核（第 2 项）之前，故 ``check_database_three`` 稳定映射
        为 ``integrity_failure``。
        """
        root = _create_verified_backup(stack, "bck-db-corrupt-001")
        db_file = root / "db" / "commerce-ops.sqlite3"
        content = bytearray(db_file.read_bytes())
        # SQLite header 前 16 字节为格式 magic（"SQLite format 3\x00"）。
        # 覆盖为无效值 → 文件被判不可读，与大小/页布局无关。
        content[0:16] = b"\x00" * 16
        db_file.write_bytes(bytes(content))
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "integrity_failure"

    def test_db_foreign_key_violation(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-db-fk-001")
        db_file = root / "db" / "commerce-ops.sqlite3"
        conn = sqlite3.connect(str(db_file), autocommit=True)
        try:
            conn.execute(
                "UPDATE product_revisions SET mutation_id = 'mut-does-not-exist'"
                " WHERE product_key = 'chal-azul-001'"
            )
        finally:
            conn.close()
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "foreign_key_violation"

    def test_db_schema_checksum_drift(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-db-checksum-001")
        db_file = root / "db" / "commerce-ops.sqlite3"
        conn = sqlite3.connect(str(db_file), autocommit=True)
        try:
            conn.execute(
                "UPDATE schema_migrations SET checksum = '" + _hex(99)
                + "' WHERE version = 13"
            )
        finally:
            conn.close()
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "schema_checksum_drift"

    def test_db_schema_version_mismatch(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-db-schema-001")
        db_file = root / "db" / "commerce-ops.sqlite3"
        conn = sqlite3.connect(str(db_file), autocommit=True)
        try:
            conn.execute("DELETE FROM schema_migrations WHERE version = 13")
        finally:
            conn.close()
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(root)
        assert _reason(caught.value) == "schema_mismatch"

    def test_directory_renamed_mismatches_backup_id(self, stack: Stack) -> None:
        root = _create_verified_backup(stack, "bck-rename-001")
        renamed = root.parent / "bck-rename-001-renamed"
        os.replace(root, renamed)
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(renamed)
        assert _reason(caught.value) == "corrupt_backup"

    def test_verify_of_non_backup_directory(self, stack: Stack) -> None:
        stack.backups_dir.mkdir()
        (stack.backups_dir / "bogus").mkdir()
        (stack.backups_dir / "bogus" / "manifest.json").write_text("{}")
        with pytest.raises(CommerceOpsError) as caught:
            verify_backup(stack.backups_dir / "bogus")
        assert _reason(caught.value) == "corrupt_backup"


class TestVerifyReadPrimitive:
    def test_read_regular_bytes_rejects_non_regular_target(self, stack: Stack) -> None:
        """反例：_read_regular_bytes 遇到非普通文件目标（目录）必须稳定 fail-closed
        （internal_error/storage_failure），不得引用未定义 except 变量（修复验收）。"""
        from commerce_ops.application.backup import verify as verify_module

        directory = stack.base / "non-regular-target"
        directory.mkdir()
        with pytest.raises(CommerceOpsError) as caught:
            verify_module._read_regular_bytes(str(directory), what="directory-target")
        assert caught.value.code is ErrorCode.INTERNAL_ERROR
        assert caught.value.details.get("reason") == "storage_failure"

    def test_read_regular_bytes_rejects_symlink_target(self, stack: Stack) -> None:
        """符号链接目标：O_NOFOLLOW 打开失败或类型不符 → 稳定 storage_failure。"""
        from commerce_ops.application.backup import verify as verify_module

        payload = stack.base / "payload.txt"
        payload.write_text("hello")
        link = stack.base / "payload-link"
        os.symlink(payload, link)
        with pytest.raises(CommerceOpsError) as caught:
            verify_module._read_regular_bytes(str(link), what="symlink-target")
        assert caught.value.code is ErrorCode.INTERNAL_ERROR


# ---------------------------------------------------------------------------
# 自动 verify 的引用失败（create 阶段，DB 行↔文件树不一致）
# ---------------------------------------------------------------------------


class TestAutoVerifyReferences:
    def test_source_db_row_references_missing_revision_blocks(self, stack: Stack) -> None:
        """DB 有 product_revisions 行但源树缺该 Revision → reference_missing。"""
        _seed_default(stack)
        # 只写 DB 行，不写文件树（伪造不一致源）。
        conn = _conn(stack.database)
        try:
            created = _iso(400)
            conn.execute(
                "INSERT INTO mutation_journal (mutation_id, operation, status,"
                " idempotency_key, payload_ref, created_at, updated_at, completed_at,"
                " needs_review_reason)"
                " VALUES ('mut-ghost', 'product.apply', 'completed', 'idem-ghost',"
                " 'stage-ghost', ?, ?, ?, NULL)",
                (created, _iso(401), _iso(401)),
            )
            conn.execute(
                "INSERT INTO product_revisions (revision_id, product_key, revision_number,"
                " parent_revision_id, product_sha256, media_manifest_sha256, mutation_id,"
                " changed_by, change_reason, created_at, restored_from_revision_id)"
                " VALUES ('rev-ghost', 'chal-azul-ghost', 1, NULL, '" + _hex(7) + "', '"
                + _hex(8) + "', 'mut-ghost', 'seed-admin', 'fixture', ?, NULL)",
                (created,),
            )
        finally:
            conn.close()
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-ref-missing-001",
                occurred_at=_at(100),
                event_id="evt-ref-missing-001",
            )
        assert _reason(caught.value) == "reference_missing"
        if stack.backups_dir.exists():
            assert _top_entries(stack.backups_dir) == set()

    def test_source_manifest_references_missing_blob_blocks(self, stack: Stack) -> None:
        """Revision 的 media-manifest 引用不存在 blob → missing_blob（自动 verify）。"""
        _seed_default(stack)
        # 篡改现有 Revision 的 media-manifest，加入一个不存在于 media-blobs 的引用。
        doc_dir = (
            Path(stack.paths.real_data_root)
            / "revisions/chal-azul-001/rev-0001"
        )
        manifest_path = doc_dir / "media-manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        ghost_sha = _hex(111)
        manifest["blobs"] = sorted(
            manifest["blobs"] + [{"sha256": ghost_sha, "filenames": ["ghost.jpg"]}],
            key=lambda entry: entry["sha256"],
        )
        manifest_path.write_bytes(_canonical(manifest))
        # DB 行哈希必须同步更新（源侧行↔文件自洽；引用缺失由备份面判定）。
        conn = _conn(stack.database)
        try:
            conn.execute(
                "UPDATE product_revisions SET media_manifest_sha256 = ?"
                " WHERE product_key = 'chal-azul-001' AND revision_id = 'rev-0001'",
                (_sha256(manifest_path.read_bytes()),),
            )
        finally:
            conn.close()
        with pytest.raises(CommerceOpsError) as caught:
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-missing-blob-001",
                occurred_at=_at(100),
                event_id="evt-missing-blob-001",
            )
        assert _reason(caught.value) == "missing_blob"
        if stack.backups_dir.exists():
            assert _top_entries(stack.backups_dir) == set()


# ---------------------------------------------------------------------------
# 参数 / 合同级
# ---------------------------------------------------------------------------


class TestArgumentValidation:
    def test_backup_id_token_validation(self, stack: Stack) -> None:
        _seed_default(stack)
        for bad_id in ("", "with space", "a/b", ".", "..", "ctl\x01char"):
            with pytest.raises(CommerceOpsError):
                stack.service.create(
                    _cli(),
                    backup_dir=str(stack.backups_dir),
                    backup_id=bad_id,
                    occurred_at=_at(100),
                    event_id="evt-badid-001",
                )

    def test_naive_occurred_at_rejected(self, stack: Stack) -> None:
        _seed_default(stack)
        with pytest.raises(CommerceOpsError):
            stack.service.create(
                _cli(),
                backup_dir=str(stack.backups_dir),
                backup_id="bck-naive-001",
                occurred_at=datetime(2026, 1, 1),  # naive
                event_id="evt-naive-001",
            )

    def test_relative_backup_dir_rejected(self, stack: Stack) -> None:
        _seed_default(stack)
        with pytest.raises(CommerceOpsError):
            stack.service.create(
                _cli(),
                backup_dir="relative/backups",
                backup_id="bck-rel-001",
                occurred_at=_at(100),
                event_id="evt-rel-001",
            )
