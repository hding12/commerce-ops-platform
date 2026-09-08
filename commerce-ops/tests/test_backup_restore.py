"""S7-02 restore 内核测试（依 plans/2026-09-08-v2-s7-02-backup-migration-contract.md §5）。

只使用 ``tmp_path`` 与合成临时根（显式 ``COMMERCE_OPS_DATA_ROOT`` /
``COMMERCE_OPS_SECRETS_ROOT``）；不读取正式运行态/secrets/媒体/日志。覆盖：

- 成功：缺失目标与空真实目录目标 → ``restored``（空壳经受限 rmdir 移除后单次
  rename，绝不 rename 覆盖）；空数据根备份恢复；manifest 整树精确一致；证据报告
  只写显式 evidence_dir（缺失父目录安全创建）；备份目录零写。
- 幂等/漂移（合同 §5.1）：既有非空目标（垃圾/隐藏/多余空目录/文件占位）→
  ``target_not_empty``；既有目标整树与 manifest 精确一致 → ``already_restored``
  零写；激活期 rename 竞态（非精确现状）→ ``activation_conflict``。
- 离线命令模型（合同 §5.1/§7.1，冻结）：RestoreService **不消费
  ``MaintenanceWriteGate``**（无 gate 依赖、无伪造 gate；allowlist 未扩展）；只要求
  CLI + Admin；在默认 maintenance（无 system_state 行）下照常执行。
- 符号链接/重叠：目标自身 symlink → ``target_symlink``；父目录/中间祖先 symlink →
  ``target_ancestor_symlink``；目标/证据目录与备份、secrets、forbidden root 及
  相互之间 realpath 重叠 → ``target_overlap``；证据祖先 symlink → 拒绝。
- 篡改与故障：备份 payload/verify-report 篡改 → restore 前 verify 阻断；copy 中断
  / staging SQLite 三查失败 → 清理 staging、不留半根；空壳复核与受限 rmdir 之间
  出现条目 → ``target_not_empty`` 中止（绝不 rename 覆盖）；rmdir 不可执行 →
  fail-closed；rename 竞态占用 → 按现状分类；激活后 fsync 故障 → 重复调用识别
  ``already_restored``。
- 不实现 CLI / 迁移；不执行正式恢复。
"""

from __future__ import annotations

import errno
import hashlib
import inspect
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
import commerce_ops.application.backup.restore as restore_module
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    PermissionDeniedError,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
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
_EVENT_SEQUENCE = [0]


def _at(seconds: int) -> datetime:
    return _T0 + timedelta(seconds=seconds)


def _iso(seconds: int) -> str:
    value = _at(seconds).astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _hex(n: int) -> str:
    return f"{n:064x}"


def _next_event() -> str:
    _EVENT_SEQUENCE[0] += 1
    return f"evt-restore-{_EVENT_SEQUENCE[0]:04d}"


# ---------------------------------------------------------------------------
# 合成栈
# ---------------------------------------------------------------------------


class _FakeAudit:
    """内存管理审计端口（记录事件；与源 DB 完全隔离）。"""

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


@dataclass
class Stack:
    base: Path
    paths: DataPaths
    database: SQLiteDatabase
    gate: MaintenanceWriteGate  # 真实门禁：仅用于 fixture 栈（备份 create）；恢复不消费
    audit: _FakeAudit
    service: BackupCreateService
    backups_dir: Path
    secrets_root: Path
    lock_root: Path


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
    lock_root = base / "locks"
    lock_root.mkdir(exist_ok=True)
    return Stack(
        base=base,
        paths=paths,
        database=database,
        gate=gate,
        audit=fake_audit,
        service=service,
        backups_dir=backups_dir,
        secrets_root=secrets_root,
        lock_root=lock_root,
    )


@pytest.fixture
def stack(tmp_path) -> Stack:
    # macOS 的 /tmp 与 /var 是系统级 symlink（/private/tmp、/private/var）；祖先链
    # 检查逐级拒绝 symlink，测试基座须用解析后的真实路径。
    return _make_stack(Path(os.path.realpath(tmp_path)))


@pytest.fixture
def empty_stack(tmp_path) -> Stack:
    return _make_stack(Path(os.path.realpath(tmp_path)))


def _conn(db: SQLiteDatabase) -> sqlite3.Connection:
    conn = sqlite3.connect(db.path, autocommit=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _run_sql(db: SQLiteDatabase, sql: str) -> None:
    conn = _conn(db)
    try:
        conn.execute(sql)
    finally:
        conn.close()


def _cli(actor: str = "admin-restore-1", **overrides: object) -> ExecutionContext:
    values: dict[str, object] = {
        "actor": actor,
        "source": Source.CLI,
        "capabilities": capabilities_for_role(Role.ADMIN),
        "request_id": "req-restore-1",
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
) -> None:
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
    media_manifest = _canonical({"schema_version": 1, "product_key": product_key, "blobs": blobs})
    (revision_dir / "product.json").write_bytes(product_json)
    (revision_dir / "media-manifest.json").write_bytes(media_manifest)

    mutation_id = f"mut-{mutation_seq}"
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
                f"idem-{mutation_seq}",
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
    """内容/大小/mtime 快照（含目录与文件；用于零写断言）。"""
    rows: list[tuple[str, int, int]] = []
    for base, dirs, files in os.walk(root, followlinks=False):
        for name in sorted(dirs):
            path = os.path.join(base, name)
            info = os.lstat(path)
            rows.append((os.path.relpath(path, root), int(info.st_size), int(info.st_mtime_ns)))
        for name in sorted(files):
            path = os.path.join(base, name)
            info = os.lstat(path)
            rows.append((os.path.relpath(path, root), int(info.st_size), int(info.st_mtime_ns)))
    return tuple(sorted(rows))


def _entries(directory: Path) -> set[str]:
    if not directory.exists():
        return set()
    return set(os.listdir(directory))


def _staging_leftovers(parent: Path) -> list[str]:
    return [name for name in _entries(parent) if name.startswith(".restore-staging-")]


def _reason(exc: BaseException) -> str:
    assert isinstance(exc, CommerceOpsError)
    details = exc.details
    reason = details.get("reason")
    assert isinstance(reason, str)
    return reason


def _create_backup(stack: Stack, backup_id: str = "bck-restore-001") -> Path:
    _seed_default(stack)
    result = stack.service.create(
        _cli(),
        backup_dir=str(stack.backups_dir),
        backup_id=backup_id,
        occurred_at=_at(100),
        event_id=f"evt-create-{backup_id}",
    )
    return Path(result.backup_dir)


def _make_restore_service(stack: Stack) -> restore_module.RestoreService:
    """恢复服务：只注入短时互斥锁 + 审计；**不注入/不消费任何 MaintenanceWriteGate**。"""
    lock = GlobalWriteLock(Path(stack.lock_root / "restore.lock"))
    return restore_module.RestoreService(
        write_lock=lock,
        audit_repository=stack.audit,
    )


def _restore_env(stack: Stack) -> tuple[Path, Path]:
    """目标父目录 + 证据目录（均已建好）。"""
    target_parent = stack.base / "targets"
    target_parent.mkdir(parents=True, exist_ok=True)
    evidence_dir = stack.base / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    return target_parent, evidence_dir


def _call_restore(
    stack: Stack,
    service: restore_module.RestoreService,
    backup: Path,
    target: Path,
    evidence_dir: Path | None = None,
    **overrides: object,
) -> restore_module.RestoreResult:
    values: dict[str, object] = {
        "backup_root": str(backup),
        "target_data_root": str(target),
        "secrets_root": str(stack.secrets_root),
        "evidence_dir": str(evidence_dir) if evidence_dir is not None else None,
        "occurred_at": _at(300),
        "event_id": _next_event(),
    }
    values.update(overrides)
    return service.restore(_cli(), **values)  # type: ignore[arg-type]


def _restore_events(stack: Stack) -> list[object]:
    return [
        event for event in stack.audit.events if getattr(event, "action") == "restore"
    ]


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------


class TestRestoreSuccess:
    def test_restore_into_missing_target_restores_exact_tree(
        self, stack: Stack
    ) -> None:
        backup = _create_backup(stack)
        backup_before = _tree_snapshot(backup)
        target_parent, evidence_dir = _restore_env(stack)
        target = target_parent / "restored-root"

        service = _make_restore_service(stack)
        result = _call_restore(stack, service, backup, target, evidence_dir)

        assert result.status == "restored"
        assert result.backup_id == "bck-restore-001"
        assert result.manifest_sha256
        assert (backup / MANIFEST_SHA256_FILENAME).read_text().strip() == result.manifest_sha256
        assert Path(result.target_data_root) == target
        # 树形状 = manifest payload 树（无备份元数据/staging）。
        manifest = BackupManifest.parse_bytes((backup / MANIFEST_FILENAME).read_bytes())
        assert _entries(target) == {"db", "revisions", "media-blobs"}
        assert not (target / MANIFEST_FILENAME).exists()
        assert not (target / VERIFY_REPORT_FILENAME).exists()
        # 整树精确一致（目录集合 + 文件集合/大小/sha256 与 manifest 相符）。
        assert restore_module._tree_matches_manifest(str(target), manifest)
        # payload 文件字节保真：Revision 文档/media blob 与源数据根逐字节一致；
        # db 是 sqlite3 在线备份快照，布局字节可与在线源不同 → 与备份 db 一致并做语义核对。
        for entry in manifest.files:
            restored_bytes = (target / entry.relpath).read_bytes()
            assert _sha256(restored_bytes) == entry.sha256
            if entry.kind == "db":
                assert restored_bytes == (backup / entry.relpath).read_bytes()
            else:
                source_path = Path(stack.paths.real_data_root) / entry.relpath
                assert restored_bytes == source_path.read_bytes()
        # 恢复后的 DB 语义与源一致。
        target_db = target / "db" / "commerce-ops.sqlite3"
        conn = sqlite3.connect(str(target_db), autocommit=True)
        try:
            row = conn.execute("SELECT count(*) FROM product_revisions").fetchone()
            assert row is not None and row[0] == 2
        finally:
            conn.close()
        # 证据只写显式 evidence_dir；内容与返回报告一致。
        evidence_file = evidence_dir / "restore-report-bck-restore-001.json"
        assert evidence_file.read_bytes() == result.report.canonical_bytes
        assert _sha256(result.report.canonical_bytes) == result.restore_report_sha256
        assert result.report.status == "restored"
        assert result.report.files_expected == len(manifest.files)
        assert result.report.references_revisions == 2
        assert result.report.references_blobs == 2
        # 审计成功事件（action/object_type = restore；仅本恢复尝试追加 1 条）。
        events = _restore_events(stack)
        assert len(events) == 1
        event = events[0]
        assert event.action == "restore"
        assert event.object_type == "restore"
        assert event.object_id == "bck-restore-001"
        assert event.result.value == "success"
        # 备份零写：内容/mtime/树结构完全不变；父目录无残留 staging。
        assert _tree_snapshot(backup) == backup_before
        assert _entries(target_parent) == {"restored-root"}
        assert _staging_leftovers(target_parent) == []

    def test_restore_into_existing_empty_directory(self, stack: Stack) -> None:
        """空真实目录目标：空壳经受限 rmdir 移除后单次 rename 激活。"""
        backup = _create_backup(stack, backup_id="bck-restore-empty-target")
        target_parent, evidence_dir = _restore_env(stack)
        target = target_parent / "precreated-empty"
        target.mkdir()
        assert _entries(target) == set()

        result = _call_restore(stack, _make_restore_service(stack), backup, target, evidence_dir)
        assert result.status == "restored"
        manifest = BackupManifest.parse_bytes((backup / MANIFEST_FILENAME).read_bytes())
        assert restore_module._tree_matches_manifest(str(target), manifest)

    def test_activation_removes_empty_shell_via_restricted_rmdir_before_rename(
        self, stack: Stack, monkeypatch
    ) -> None:
        """反例：空壳必须在 rename 前经受限 rmdir 移除——绝不允许 rename 覆盖。

        以调用计数包装 ``os.rmdir``：正确流程在激活期对目标空壳恰好调用一次
        ``rmdir``（随后 rename 落在缺失目标上）；若实现直接 rename 覆盖既有空目录
        则不会调用 ``rmdir(target)`` → 断言失败（red）。
        """
        backup = _create_backup(stack, backup_id="bck-restore-rmdir-flow")
        target_parent, evidence_dir = _restore_env(stack)
        target = target_parent / "shell-root"
        target.mkdir()
        real_rmdir = restore_module.os.rmdir
        calls: list[str] = []

        def recording_rmdir(path: str) -> None:
            calls.append(path)
            return real_rmdir(path)

        monkeypatch.setattr(restore_module.os, "rmdir", recording_rmdir)
        result = _call_restore(stack, _make_restore_service(stack), backup, target, evidence_dir)
        assert result.status == "restored"
        assert calls.count(str(target)) == 1  # 空壳只经一次受限 rmdir 移除

    def test_activation_fails_closed_if_empty_shell_cannot_be_removed(
        self, stack: Stack, monkeypatch
    ) -> None:
        """反例：空壳无法 rmdir（注入 EACCES）→ 恢复必须 fail-closed（绝不 rename
        覆盖）；目标空壳原样保留、staging 清理干净。"""
        backup = _create_backup(stack, backup_id="bck-restore-rmdir-denied")
        backup_before = _tree_snapshot(backup)
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "denied-shell-root"
        target.mkdir()
        real_rmdir = restore_module.os.rmdir

        def denying_rmdir(path: str) -> None:
            if os.path.normpath(path) == str(target):
                raise OSError(errno.EACCES, "permission denied")
            return real_rmdir(path)

        monkeypatch.setattr(restore_module.os, "rmdir", denying_rmdir)
        with pytest.raises(CommerceOpsError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert caught.value.code is ErrorCode.INTERNAL_ERROR
        # 空壳未被 rename 覆盖：原样保留（仍为空目录）；无 staging 残留；备份零写。
        assert target.is_dir()
        assert _entries(target) == set()
        assert _entries(target_parent) == {"denied-shell-root"}
        assert _staging_leftovers(target_parent) == []
        assert _tree_snapshot(backup) == backup_before

    def test_entry_appearing_between_recheck_and_rmdir_aborts_target_not_empty(
        self, stack: Stack, monkeypatch
    ) -> None:
        """反例（合同 §5.1）：空壳复核与受限 rmdir 之间出现条目 → 中止
        ``target_not_empty``，绝不 rename 覆盖；既有内容原样保留。"""
        backup = _create_backup(stack, backup_id="bck-restore-rmdir-race")
        backup_before = _tree_snapshot(backup)
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "race-shell-root"
        target.mkdir()
        real_rmdir = restore_module.os.rmdir

        def filling_rmdir(path: str) -> None:
            if os.path.normpath(path) == str(target):
                with open(os.path.join(path, "racer.txt"), "w") as handle:
                    handle.write("concurrent writer")
            return real_rmdir(path)  # 非空 → ENOTEMPTY

        monkeypatch.setattr(restore_module.os, "rmdir", filling_rmdir)
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert _reason(caught.value) == "target_not_empty"
        # 空壳内容（racer.txt）保留；无半根/staging 残留；备份零写。
        assert _entries(target) == {"racer.txt"}
        assert _staging_leftovers(target_parent) == []
        assert _tree_snapshot(backup) == backup_before

    def test_restore_of_empty_data_root_backup(self, empty_stack: Stack) -> None:
        """空数据根备份：恢复产物 = db payload + 空受管目录 revisions/media-blobs。"""
        result = empty_stack.service.create(
            _cli(actor="admin-empty-1"),
            backup_dir=str(empty_stack.backups_dir),
            backup_id="bck-empty-root",
            occurred_at=_at(100),
            event_id="evt-create-bck-empty-root",
        )
        backup = Path(result.backup_dir)
        target_parent, evidence_dir = _restore_env(empty_stack)
        target = target_parent / "restored-empty"
        service = _make_restore_service(empty_stack)

        outcome = _call_restore(empty_stack, service, backup, target, evidence_dir)
        assert outcome.status == "restored"
        manifest = BackupManifest.parse_bytes((backup / MANIFEST_FILENAME).read_bytes())
        assert restore_module._tree_matches_manifest(str(target), manifest)
        assert _entries(target) == {"db", "revisions", "media-blobs"}
        assert _entries(target / "revisions") == set()
        assert _entries(target / "media-blobs") == set()
        # 重复恢复 → already_restored（空目录形状也要能精确识别）。
        second = _call_restore(empty_stack, service, backup, target, evidence_dir)
        assert second.status == "already_restored"

    def test_repeated_restore_returns_already_restored_zero_write(
        self, stack: Stack
    ) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-repeat")
        target_parent, evidence_dir = _restore_env(stack)
        target = target_parent / "repeat-root"
        service = _make_restore_service(stack)

        first = _call_restore(stack, service, backup, target, evidence_dir)
        assert first.status == "restored"
        target_before = _tree_snapshot(target)
        backup_before = _tree_snapshot(backup)

        second = _call_restore(stack, service, backup, target, evidence_dir)
        assert second.status == "already_restored"
        assert second.manifest_sha256 == first.manifest_sha256
        assert second.report.status == "already_restored"
        # 证据确定性：already_restored 的报告与 restored 报告仅 status 不同，其余一致。
        restored_json = json.loads(first.report.canonical_bytes)
        again_json = json.loads(second.report.canonical_bytes)
        restored_json.pop("status")
        again_json.pop("status")
        assert again_json == restored_json
        # 零写：目标/备份树快照完全不变；父目录无残留 staging/重复目录。
        assert _tree_snapshot(target) == target_before
        assert _tree_snapshot(backup) == backup_before
        # 证据内容确定：证据文件 = 最近一次完成尝试（already_restored）的确定性报告。
        evidence_file = evidence_dir / "restore-report-bck-restore-repeat.json"
        assert evidence_file.read_bytes() == second.report.canonical_bytes
        assert _entries(target_parent) == {"repeat-root"}
        assert _staging_leftovers(target_parent) == []

    def test_evidence_report_is_deterministic_across_restores(
        self, stack: Stack
    ) -> None:
        """同一备份两次恢复到全新目标：报告字节完全一致。"""
        backup = _create_backup(stack, backup_id="bck-restore-determinism")
        target_parent, evidence_dir = _restore_env(stack)
        service = _make_restore_service(stack)

        first_target = target_parent / "det-a"
        second_target = target_parent / "det-b"
        first = _call_restore(stack, service, backup, first_target, evidence_dir)
        second = _call_restore(stack, service, backup, second_target, evidence_dir)
        assert first.report.canonical_bytes == second.report.canonical_bytes
        assert first.restore_report_sha256 == second.restore_report_sha256
        evidence_file = evidence_dir / "restore-report-bck-restore-determinism.json"
        assert evidence_file.read_bytes() == first.report.canonical_bytes
        # 证据目录里只有本实现的证据文件。
        assert _entries(evidence_dir) == {"restore-report-bck-restore-determinism.json"}


# ---------------------------------------------------------------------------
# 离线命令模型（合同 §5.1/§7.1：不消费 MaintenanceWriteGate、只要求 CLI Admin）
# ---------------------------------------------------------------------------


class TestOfflineCommandNoGate:
    def test_restore_service_has_no_gate_dependency(self) -> None:
        """冻结：RestoreService 不依赖 MaintenanceWriteGate（构造面与执行面都没有）。"""
        signature = inspect.signature(restore_module.RestoreService.__init__)
        assert "gate" not in signature.parameters
        parameters = set(signature.parameters)
        assert {"self", "write_lock", "audit_repository"} <= parameters

    def test_offline_restore_runs_in_maintenance_mode_without_gate(
        self, stack: Stack
    ) -> None:
        """真实反例：默认 maintenance（源 DB 无 system_state 行、真实 gate 若被调用会
        拒绝 system.restore）下，恢复作为离线命令仍照常成功——证明不读门禁/模式、
        不依赖 allowlist。"""
        backup = _create_backup(stack, backup_id="bck-restore-offline")
        # 明确：源 DB 不写 system_state 行 → 持久状态为 maintenance_read_only 默认；
        # 真实 MaintenanceWriteGate（供备份 create 使用）若被 restore 消费将拒绝。
        row = stack.database
        conn = sqlite3.connect(row.path, autocommit=True)
        try:
            count = conn.execute("SELECT count(*) FROM system_state").fetchone()[0]
        finally:
            conn.close()
        assert count == 0  # maintenance_read_only（无显式 enable-writes）
        target_parent, evidence_dir = _restore_env(stack)
        target = target_parent / "offline-root"
        service = _make_restore_service(stack)

        result = _call_restore(stack, service, backup, target, evidence_dir)
        assert result.status == "restored"
        manifest = BackupManifest.parse_bytes((backup / MANIFEST_FILENAME).read_bytes())
        assert restore_module._tree_matches_manifest(str(target), manifest)

    def test_non_cli_and_non_admin_contexts_denied_with_audit(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-auth")
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "auth-root"
        service = _make_restore_service(stack)
        events_before = len(_restore_events(stack))

        web_admin = _cli(source=Source.WEB)
        with pytest.raises(PermissionDeniedError) as caught:
            service.restore(
                web_admin,
                backup_root=str(backup),
                target_data_root=str(target),
                occurred_at=_at(300),
                event_id=_next_event(),
            )
        assert _reason(caught.value) == "cli_source_required"

        viewer = _cli(capabilities=frozenset({Capability.READ}))
        with pytest.raises(PermissionDeniedError) as caught:
            service.restore(
                viewer,
                backup_root=str(backup),
                target_data_root=str(target),
                occurred_at=_at(300),
                event_id=_next_event(),
            )
        assert _reason(caught.value) == "admin_capability_required"
        # 两次 denied 均审计（仅本恢复尝试新增 2 条）；零写。
        assert len(_restore_events(stack)) == events_before + 2
        assert not target.exists()
        assert _entries(target_parent) == set()

    def test_failure_audit_never_masks_original_error(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-audit-fail")
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "audit-fail-root"
        target.mkdir()
        (target / "stray.txt").write_text("drift")

        class _FailingAudit(_FakeAudit):
            def append(self, event: object) -> None:
                raise ConflictError("duplicate event_id", details={"reason": "duplicate_event_id"})

        failing_service = restore_module.RestoreService(
            write_lock=GlobalWriteLock(Path(stack.lock_root / "restore-fail.lock")),
            audit_repository=_FailingAudit(),
        )
        with pytest.raises(ConfigurationError) as caught:
            failing_service.restore(
                _cli(),
                backup_root=str(backup),
                target_data_root=str(target),
                secrets_root=str(stack.secrets_root),
                occurred_at=_at(300),
                event_id="evt-dup-fixed-1",
            )
        assert _reason(caught.value) == "target_not_empty"
        # 失败审计抛错被吞掉；目标未被触碰。
        assert (target / "stray.txt").read_text() == "drift"


# ---------------------------------------------------------------------------
# 目标形态与符号链接
# ---------------------------------------------------------------------------


class TestTargetShapes:
    def test_target_with_drift_content_rejected_target_not_empty(self, stack: Stack) -> None:
        """合同 §5.1：既有非空目标（未精确一致）→ target_not_empty，绝不覆盖。"""
        backup = _create_backup(stack, backup_id="bck-restore-drift")
        target_parent, evidence_dir = _restore_env(stack)
        target = target_parent / "drift-root"
        target.mkdir()
        (target / "unexpected.txt").write_text("user data")
        backup_before = _tree_snapshot(backup)

        with pytest.raises(ConfigurationError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target, evidence_dir)
        assert _reason(caught.value) == "target_not_empty"
        # 既有内容原样保留（绝不覆盖）；无 staging 残留；备份零写。
        assert _entries(target) == {"unexpected.txt"}
        assert _entries(target_parent) == {"drift-root"}
        assert _staging_leftovers(target_parent) == []
        assert _tree_snapshot(backup) == backup_before

    def test_target_with_hidden_content_rejected(self, stack: Stack) -> None:
        """空目录复核包含隐藏文件：`.hidden` 使目录非空 → target_not_empty。"""
        backup = _create_backup(stack, backup_id="bck-restore-hidden")
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "hidden-root"
        target.mkdir()
        (target / ".hidden").write_text("metadata")
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert _reason(caught.value) == "target_not_empty"

    def test_target_with_extra_empty_dir_is_not_empty(self, stack: Stack) -> None:
        """整树精确一致含目录集合：多出 staging 等空目录即不精确 → target_not_empty。"""
        backup = _create_backup(stack, backup_id="bck-restore-extra-dir")
        target_parent, evidence_dir = _restore_env(stack)
        target = target_parent / "extra-dir-root"
        service = _make_restore_service(stack)
        _call_restore(stack, service, backup, target, evidence_dir)
        # 模拟平台启动后在目标根创建了 staging 目录。
        (target / "staging").mkdir()
        backup_before = _tree_snapshot(backup)

        with pytest.raises(ConfigurationError) as caught:
            _call_restore(stack, service, backup, target, evidence_dir)
        assert _reason(caught.value) == "target_not_empty"
        assert (target / "staging").is_dir()
        assert _tree_snapshot(backup) == backup_before

    def test_target_occupied_by_regular_file_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-file-target")
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "file-target"
        target.write_text("occupied")
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert _reason(caught.value) == "target_not_empty"

    def test_target_symlink_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-link-target")
        target_parent, _evidence_dir = _restore_env(stack)
        link_target = stack.base / "outside-dir"
        link_target.mkdir()
        target = target_parent / "link-root"
        os.symlink(link_target, target)
        backup_before = _tree_snapshot(backup)
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert _reason(caught.value) == "target_symlink"
        # 链接本身与目标内容都未被触碰。
        assert os.path.islink(target)
        assert _tree_snapshot(backup) == backup_before
        assert _entries(link_target) == set()

    def test_target_parent_symlink_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-parent-link")
        real_parent = stack.base / "real-parent"
        real_parent.mkdir()
        fake_parent = stack.base / "fake-parent"
        os.symlink(real_parent, fake_parent)
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                fake_parent / "restored-root",
            )
        assert _reason(caught.value) == "target_ancestor_symlink"
        assert _entries(real_parent) == set()

    def test_target_with_intermediate_ancestor_symlink_rejected(
        self, stack: Stack
    ) -> None:
        """反例：直接父目录是真实目录、但其祖先含 symlink → 逐级祖先检查拒绝。

        修复前 ``_require_target_parent`` 只 lstat 直接父目录会放行此类路径，staging
        创建与 rename 会经中间 symlink 逃逸到链接指向处。
        """
        backup = _create_backup(stack, backup_id="bck-restore-ancestor-link")
        backup_before = _tree_snapshot(backup)
        real_area = stack.base / "real-area"
        real_area.mkdir()
        (real_area / "mid").mkdir()
        alias = stack.base / "alias-area"
        os.symlink(real_area, alias)
        # parent（alias/mid）在词法上是真实目录，但中间祖先 alias 是 symlink。
        target = alias / "mid" / "restored-root"
        assert os.path.isdir(target.parent)  # 直接父目录本身确为真实目录

        with pytest.raises(ConfigurationError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert _reason(caught.value) == "target_ancestor_symlink"
        # 链接指向处零写（无 staging/目标）；链接本身与备份不变。
        assert _entries(real_area / "mid") == set()
        assert os.path.islink(alias)
        assert _tree_snapshot(backup) == backup_before

    def test_target_parent_missing_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-parent-missing")
        missing_parent = stack.base / "does-not-exist"
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                missing_parent / "restored-root",
            )
        assert _reason(caught.value) == "target_parent_missing"


# ---------------------------------------------------------------------------
# 重叠防护
# ---------------------------------------------------------------------------


class TestOverlapProtection:
    def test_target_overlapping_backup_root_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-overlap-backup")
        for target in (backup, backup / "nested-target"):
            with pytest.raises(ConfigurationError) as caught:
                _call_restore(
                    stack,
                    _make_restore_service(stack),
                    backup,
                    target,
                )
            assert _reason(caught.value) == "target_overlap"
        # 备份目录零写且无残留 staging。
        assert _entries(backup) == {
            "manifest.json",
            "manifest.sha256",
            "verify-report.json",
            "db",
            "revisions",
            "media-blobs",
        }

    def test_target_overlapping_secrets_root_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-overlap-secrets")
        secrets = stack.base / "secrets-root"
        secrets.mkdir(parents=True, exist_ok=True)
        (secrets / "credential.txt").write_text("synthetic-fixture")
        for target in (secrets, secrets / "restored-root"):
            with pytest.raises(ConfigurationError) as caught:
                _call_restore(
                    stack,
                    _make_restore_service(stack),
                    backup,
                    target,
                )
            assert _reason(caught.value) == "target_overlap"

    def test_target_overlapping_forbidden_root_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-overlap-forbidden")
        forbidden = stack.base / "forbidden-area"
        forbidden.mkdir()
        nested = forbidden / "restored-root"
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                nested,
                forbidden_roots=(str(forbidden),),
            )
        assert _reason(caught.value) == "target_overlap"
        # 目标父目录内正常目标不受 forbidden 影响。
        target_parent, _evidence_dir = _restore_env(stack)
        ok_target = target_parent / "ok-root"
        result = _call_restore(
            stack,
            _make_restore_service(stack),
            backup,
            ok_target,
            forbidden_roots=(str(forbidden),),
        )
        assert result.status == "restored"

    def test_evidence_dir_overlapping_backup_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-ev-overlap-backup")
        backup_entries = _entries(backup)
        target_parent, _evidence_dir = _restore_env(stack)
        evidence_inside_backup = backup / "evidence"  # 父目录不存在：创建前必须先拒绝
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                target_parent / "ok-root",
                evidence_dir=evidence_inside_backup,
            )
        assert _reason(caught.value) == "target_overlap"
        # 绝不在备份目录内创建任何目录。
        assert _entries(backup) == backup_entries

    def test_evidence_dir_overlapping_secrets_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-ev-overlap-secrets")
        secrets = stack.base / "secrets-root"
        secrets.mkdir(parents=True, exist_ok=True)
        target_parent, _evidence_dir = _restore_env(stack)
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                target_parent / "ok-root",
                evidence_dir=secrets,  # 证据目录 == secrets 根
            )
        assert _reason(caught.value) == "target_overlap"
        assert _entries(secrets) == set()

    def test_evidence_dir_overlapping_target_rejected(self, stack: Stack) -> None:
        """反例：证据目录 == 目标 或 为目标的祖先（嵌套）→ target_overlap。"""
        backup = _create_backup(stack, backup_id="bck-restore-ev-overlap-target")
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "overlap-root"
        cases = [target, target_parent]  # 相等 / 证据为包含目标的祖先目录
        for evidence in cases:
            with pytest.raises(ConfigurationError) as caught:
                _call_restore(
                    stack,
                    _make_restore_service(stack),
                    backup,
                    target,
                    evidence_dir=evidence,
                )
            assert _reason(caught.value) == "target_overlap"


# ---------------------------------------------------------------------------
# 证据目录（合同 §5.3：显式指定、位于目标与备份之外、父目录可安全创建）
# ---------------------------------------------------------------------------


class TestEvidenceDirectory:
    def test_evidence_dir_with_missing_parents_created_safely(self, stack: Stack) -> None:
        """合同 §5.3：证据目录缺失时安全创建缺失父目录/目录（逐级真实目录创建）。"""
        backup = _create_backup(stack, backup_id="bck-restore-ev-create")
        target_parent, _evidence_dir = _restore_env(stack)
        evidence = stack.base / "evidence-deep" / "nested" / "out"  # 整条父链缺失
        assert not evidence.exists()

        result = _call_restore(
            stack,
            _make_restore_service(stack),
            backup,
            target_parent / "ev-created-root",
            evidence_dir=evidence,
        )
        assert result.status == "restored"
        # 缺失父链已逐级创建；报告落在显式证据目录内。
        assert evidence.is_dir()
        report = evidence / "restore-report-bck-restore-ev-create.json"
        assert report.read_bytes() == result.report.canonical_bytes
        assert _entries(evidence) == {"restore-report-bck-restore-ev-create.json"}

    def test_evidence_dir_occupied_by_file_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-ev-file")
        target_parent, _evidence_dir = _restore_env(stack)
        evidence = stack.base / "evidence-file"
        evidence.write_text("occupied")
        with pytest.raises(ConfigurationError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                target_parent / "ev-file-root",
                evidence_dir=evidence,
            )
        assert _reason(caught.value) == "invalid_evidence_dir"
        assert evidence.read_text() == "occupied"

    def test_evidence_dir_with_intermediate_ancestor_symlink_rejected(
        self, stack: Stack
    ) -> None:
        """反例：证据目录自身是真实目录、但其祖先含 symlink → 逐级检查拒绝
        （防止 restore-report 经中间 symlink 写入链接指向处）。"""
        backup = _create_backup(stack, backup_id="bck-restore-evidence-ancestor-link")
        real_area = stack.base / "real-evidence-area"
        real_area.mkdir()
        (real_area / "evidence").mkdir()
        alias = stack.base / "alias-evidence"
        os.symlink(real_area, alias)
        evidence = alias / "evidence"
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "ev-ancestor-root"

        with pytest.raises(ConfigurationError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                target,
                evidence_dir=evidence,
            )
        assert _reason(caught.value) == "invalid_evidence_dir"
        # 链接指向处未被写入任何报告；目标未创建；备份不变。
        assert _entries(real_area / "evidence") == set()
        assert not target.exists()
        assert _entries(target_parent) == set()


# ---------------------------------------------------------------------------
# 篡改 / 复制与校验故障
# ---------------------------------------------------------------------------


class TestBackupIntegrityGatesRestore:
    def test_tampered_payload_blocks_before_any_write(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-tamper-payload")
        doc = backup / "revisions/chal-azul-001/rev-0001/product.json"
        doc.write_bytes(doc.read_bytes() + b" ")
        tampered_snapshot = _tree_snapshot(backup)
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "tamper-root"

        with pytest.raises(CommerceOpsError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert _reason(caught.value) == "manifest_mismatch"
        # 未产生目标/staging；备份未被恢复过程进一步修改。
        assert not target.exists()
        assert _entries(target_parent) == set()
        assert _tree_snapshot(backup) == tampered_snapshot

    def test_tampered_verify_report_blocks(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-tamper-report")
        (backup / VERIFY_REPORT_FILENAME).write_bytes(b"{}")
        target_parent, _evidence_dir = _restore_env(stack)
        with pytest.raises(CommerceOpsError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                target_parent / "tamper-report-root",
            )
        assert _reason(caught.value) == "corrupt_backup"

    def test_missing_verify_report_blocks(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-missing-report")
        (backup / VERIFY_REPORT_FILENAME).unlink()
        target_parent, _evidence_dir = _restore_env(stack)
        with pytest.raises(CommerceOpsError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                target_parent / "missing-report-root",
            )
        assert _reason(caught.value) == "corrupt_backup"


class TestCopyAndStagingFailures:
    def test_copy_interruption_cleans_staging_and_no_half_root(
        self, stack: Stack, monkeypatch
    ) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-copy-interrupt")
        backup_before = _tree_snapshot(backup)
        original_write = restore_module.write_file_synced
        state = {"calls": 0}

        def flaky_write(path: str, content: bytes, *, mode: int = 0o600) -> None:
            if state["calls"] >= 1:
                raise OSError("injected disk-full during restore copy")
            state["calls"] += 1
            return original_write(path, content, mode=mode)

        monkeypatch.setattr(restore_module, "write_file_synced", flaky_write)
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "interrupt-root"
        with pytest.raises(CommerceOpsError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert caught.value.code is ErrorCode.INTERNAL_ERROR
        # 无目标、无半根、无残留 staging；备份零写。
        assert not target.exists()
        assert _entries(target_parent) == set()
        assert _staging_leftovers(target_parent) == []
        assert _tree_snapshot(backup) == backup_before

    def test_staging_sqlite_three_check_failure_cleans_up(
        self, stack: Stack, monkeypatch
    ) -> None:
        """staging 副本 SQLite 三查失败（注入）→ 稳定 reason 上抛 + 清理。"""
        backup = _create_backup(stack, backup_id="bck-restore-db-check")
        backup_before = _tree_snapshot(backup)

        def failing_three(db_path: str) -> object:
            raise InvalidStateError(
                "the database integrity check failed",
                details={"reason": "integrity_failure"},
            )

        monkeypatch.setattr(restore_module, "check_database_three", failing_three)
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "db-check-root"
        with pytest.raises(CommerceOpsError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert _reason(caught.value) == "integrity_failure"
        assert not target.exists()
        assert _entries(target_parent) == set()
        assert _tree_snapshot(backup) == backup_before


class TestActivationFailures:
    def test_activation_rename_failure_with_drift_target_conflicts(
        self, stack: Stack, monkeypatch
    ) -> None:
        """rename 前目标被并发写方占用（漂移）→ activation_conflict + staging 清理。"""
        backup = _create_backup(stack, backup_id="bck-restore-rename-race")
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "race-root"
        backup_before = _tree_snapshot(backup)

        def racing_rename(source: str, destination: str) -> None:
            os.mkdir(destination)
            with open(os.path.join(destination, "racer.txt"), "w") as handle:
                handle.write("concurrent writer")
            raise OSError(errno.ENOTEMPTY, "directory not empty")

        monkeypatch.setattr(restore_module.os, "rename", racing_rename)
        with pytest.raises(ConflictError) as caught:
            _call_restore(stack, _make_restore_service(stack), backup, target)
        assert _reason(caught.value) == "activation_conflict"
        # 竞态写入者的内容保留；本实现的 staging 已清理；备份零写。
        assert _entries(target) == {"racer.txt"}
        assert _staging_leftovers(target_parent) == []
        assert _tree_snapshot(backup) == backup_before

    def test_post_activation_failure_converges_on_retry(
        self, stack: Stack, monkeypatch
    ) -> None:
        """rename 成功后父目录 fsync 故障：目标已是完整树；重复调用 → already_restored。"""
        backup = _create_backup(stack, backup_id="bck-restore-post-activate")
        target_parent, evidence_dir = _restore_env(stack)
        target = target_parent / "post-activate-root"
        service = _make_restore_service(stack)
        real_fsync = restore_module.fsync_directory

        def flaky_fsync(directory: str) -> None:
            # 仅在 rename 之后（目标已存在且无 sibling staging）的父目录 fsync 注入失败。
            parent = str(target_parent)
            if (
                os.path.normpath(str(directory)) == parent
                and target.is_dir()
                and not _staging_leftovers(target_parent)
            ):
                raise OSError("injected post-activation fsync failure")
            real_fsync(directory)

        monkeypatch.setattr(restore_module, "fsync_directory", flaky_fsync)
        with pytest.raises(CommerceOpsError) as caught:
            _call_restore(stack, service, backup, target, evidence_dir)
        assert _reason(caught.value) == "storage_failure"
        # rename 已原子完成：目标 = 完整恢复树（非半根）。
        manifest = BackupManifest.parse_bytes((backup / MANIFEST_FILENAME).read_bytes())
        assert restore_module._tree_matches_manifest(str(target), manifest)
        monkeypatch.setattr(restore_module, "fsync_directory", real_fsync)
        backup_before = _tree_snapshot(backup)
        target_before = _tree_snapshot(target)

        # 重复调用识别 already_restored 且零写（目标/备份不变）。
        second = _call_restore(stack, service, backup, target, evidence_dir)
        assert second.status == "already_restored"
        assert _tree_snapshot(target) == target_before
        assert _tree_snapshot(backup) == backup_before
        assert _entries(target_parent) == {"post-activate-root"}
        assert _staging_leftovers(target_parent) == []

    def test_activation_into_empty_target_then_verify_backup_still_reads(
        self, stack: Stack
    ) -> None:
        """restore 全程后备份仍然可独立 verify（备份只读不变量）。"""
        backup = _create_backup(stack, backup_id="bck-restore-readonly")
        target_parent, _evidence_dir = _restore_env(stack)
        _call_restore(
            stack,
            _make_restore_service(stack),
            backup,
            target_parent / "readonly-root",
        )
        report = verify_backup(backup)
        assert report.backup_id == "bck-restore-readonly"


# ---------------------------------------------------------------------------
# 参数 / 合同表面
# ---------------------------------------------------------------------------


class TestArgumentValidation:
    def test_relative_or_invalid_paths_rejected(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-args")
        service = _make_restore_service(stack)
        target_parent, _evidence_dir = _restore_env(stack)
        target = target_parent / "args-root"
        for relative in ("relative/backup", "relative/target"):
            with pytest.raises(CommerceOpsError):
                service.restore(
                    _cli(),
                    backup_root=relative,
                    target_data_root=str(target),
                    secrets_root=str(stack.secrets_root),
                    occurred_at=_at(300),
                    event_id=_next_event(),
                )
        assert not target.exists()

    def test_audit_injected_requires_event_id_and_occurred_at(self, stack: Stack) -> None:
        backup = _create_backup(stack, backup_id="bck-restore-audit-required")
        target_parent, _evidence_dir = _restore_env(stack)
        service = _make_restore_service(stack)
        with pytest.raises(CommerceOpsError):
            service.restore(
                _cli(),
                backup_root=str(backup),
                target_data_root=str(target_parent / "missing-event-root"),
                secrets_root=str(stack.secrets_root),
                occurred_at=_at(300),
            )
        with pytest.raises(CommerceOpsError):
            service.restore(
                _cli(),
                backup_root=str(backup),
                target_data_root=str(target_parent / "missing-time-root"),
                secrets_root=str(stack.secrets_root),
                event_id=_next_event(),
            )


class TestContractSurface:
    def test_frozen_tokens_and_statuses(self) -> None:
        assert restore_module.STATUS_RESTORED == "restored"
        assert restore_module.STATUS_ALREADY_RESTORED == "already_restored"
        assert restore_module.REASON_TARGET_NOT_EMPTY == "target_not_empty"
        assert restore_module.REASON_TARGET_SYMLINK == "target_symlink"
        assert restore_module.REASON_TARGET_ANCESTOR_SYMLINK == "target_ancestor_symlink"
        assert restore_module.REASON_TARGET_OVERLAP == "target_overlap"
        assert restore_module.REASON_ACTIVATION_CONFLICT == "activation_conflict"
        assert restore_module.ACTION_RESTORE == "restore"
        assert restore_module.RESTORE_REPORT_SCHEMA_VERSION == 1
        # 冻结：本模块不得再出现 MaintenanceWriteGate / system.restore 依赖。
        assert not hasattr(restore_module, "RESTORE_OPERATION")

    def test_manifest_loaded_only_after_verification(self, stack: Stack) -> None:
        """篡改 manifest（不同步 manifest.sha256）→ 验证阶段 corrupt_backup。"""
        backup = _create_backup(stack, backup_id="bck-restore-manifest-forge")
        forged = json.loads((backup / MANIFEST_FILENAME).read_bytes())
        forged["created_at"] = "2020-01-01T00:00:00+00:00"
        (backup / MANIFEST_FILENAME).write_bytes(_canonical(forged))
        target_parent, _evidence_dir = _restore_env(stack)
        with pytest.raises(CommerceOpsError) as caught:
            _call_restore(
                stack,
                _make_restore_service(stack),
                backup,
                target_parent / "forged-root",
            )
        assert _reason(caught.value) == "corrupt_backup"
