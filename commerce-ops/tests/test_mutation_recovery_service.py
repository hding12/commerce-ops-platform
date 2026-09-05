"""S1-04D pending journal 启动恢复服务测试（application/mutation/recovery_service.py）。

覆盖（全部为纯内存 fake，按调用序列与持久状态断言）：

- 公共导出：``MutationRecoveryService`` / ``MutationRecoverySummary`` /
  ``MutationRecoveryItemResult`` / ``MutationRecoveryStatus`` 从
  ``application.mutation`` 公共面导出；服务模块只导入标准库与既有 Application
  DTO/Protocol（``application.contracts`` / ``application.audit`` /
  ``application.mutation`` 包内），**绝不导入** infrastructure / SQLite / Files
  实现 / 锁或门禁具体实现 / Web / CLI / Worker / 渠道代码（AST 导入审计 +
  模块文本审计），构造签名**不含** maintenance gate（恢复服务不注入、不调用
  维护写门禁，但每条仍持全局写锁）。
- 构造注入冻结的八个最小 Port；错误类型拒绝；runtime structural conformance。
- 汇总与逐项结果 DTO：深度不可变、reason code 稳定 token、completed 必须携带
  aware completed_at、cleanup_warning 只允许 completed 携带；计数全部由 items
  派生（scanned/completed/needs_review/skipped/failed/cleanup_warning +
  requires_attention），不接收调用方伪造（无计数构造参数、未知 kwarg 抛
  TypeError）；to_public JSON 安全往返；repr 静态无内容。
- 空扫描：只调用一次 list_pending（锁外零锁）；scanned=0、requires_attention=False。
- 稳定顺序与逐条独立锁区间：按 list_pending 冻结顺序（created_at ASC、
  mutation_id ASC 为 Repository 合同）逐条处理，不自行重排；每条独立
  lock.enter/exit；锁内按 mutation_id 重读 journal。
- 三种动作与四个子状态：ready_to_commit（authority 缺失时 promote → 确定性
  metadata/audit → aware clock completed_at → resume_success → completed）、
  metadata_pending / audit_pending（authority 已存在**不重复 promote** →
  resume_success 幂等补齐）、durable_complete（不 promote、不直接
  mark_completed，走同一 recovery_uow.resume_success 复核既有 metadata/audit 后
  完成）；RESUME 与 MARK_COMPLETED 完成返回值严格核对
  mutation_id/status/completed_at；完成后锁外 best-effort discard_staged。
- 纯决策 needs_review：以稳定 reason_code + aware clock 调
  journal_repository.mark_needs_review；不删除 staged/authority/metadata/audit
  冲突证据；基础 journal↔intent 关联冲突（intent 缺失 / operation 不一致）时
  **不**强行构造 completion audit（audit 存储零读取），由纯决策给出稳定 reason。
- 锁内重读竞态：候选已被其他合规执行者转为终态 → skipped/already_resolved，
  不重读证据、不重复写、零时钟。
- 重入幂等：重复 recover_pending 不重复 promote/resume/mark。
- 可预期 CommerceOpsError（读取/决策/恢复任一步）：目标 journal 仍可证明
  pending 时在同一锁区间以 recovery_processing_error 标 needs_review 并继续；
  标记失败 → failed 后继续；未知非 CommerceOpsError fail-fast 传播（锁已释放、
  后续候选不处理）。错误详情 / 异常 repr / 动态值绝不进入结构化结果。
- 阶段故障：promote 失败、resume_success 失败、resume_success 返回错误
  mutation_id / 非 completed / 错误 completed_at、清理失败 → completed +
  cleanup_warning（不回滚、不重写 journal）、清理只在完成后锁外发生。
- 显式时钟 fail-closed：非 datetime / naive / 早于 journal.created_at / 抛错
  一律转稳定 CommerceOpsError，绝不伪造 completed/needs_review；处理后继续。
- list_pending 自身失败直接传播；锁退出必须释放（enter/exit 配对、held False）。

本测试只用内存对象与模块源码静态检查，不执行任何 IO；不读取或写入任何正式
data root、workspace、state、secrets、日志或媒体文件；不使用
``except Exception/pass``、条件 skip 或 monkeypatch 掉核心不变量。
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib
import json
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MutationJournalRecord,
    NotFoundError,
    MutationStatus,
    RevisionMetadata,
    RevisionSnapshot,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.mutation import (
    MutationIntent,
    MutationRecoveryItemResult,
    MutationRecoveryService,
    MutationRecoveryStatus,
    MutationRecoverySummary,
    build_completion_audit_event,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "application" / "mutation" / "recovery_service.py"

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
_NAIVE = dt.datetime(2026, 1, 1, 0, 0, 0)

_MANIFEST = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")


def _at(seconds: int = 0) -> dt.datetime:
    return _T0 + dt.timedelta(seconds=seconds)


def _product_doc(product_key: str = "cal-0001", title: str = "Calcetines algodón") -> bytes:
    return json.dumps(
        {"product_key": product_key, "title": title, "price": 5990},
        ensure_ascii=False,
    ).encode("utf-8")


def _snapshot(
    product_key: str = "cal-0001",
    revision_id: str = "rev-0001",
    title: str = "Calcetines algodón",
) -> RevisionSnapshot:
    return RevisionSnapshot(
        product_key=product_key,
        revision_id=revision_id,
        product_json=_product_doc(product_key, title),
        media_manifest_json=_MANIFEST,
    )


def _context(*, idempotency_key: str = "idem-0001") -> ExecutionContext:
    return ExecutionContext(
        actor="alice",
        source=Source.WEB,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id="req-0001",
        idempotency_key=idempotency_key,
    )


def _payload_ref(snapshot: RevisionSnapshot) -> str:
    import hashlib

    digest = hashlib.sha256(
        f"{snapshot.product_key}\0{snapshot.revision_id}".encode("utf-8")
    ).hexdigest()
    return f"stage-{digest}"


def _intent(
    snapshot: RevisionSnapshot | None = None,
    *,
    mutation_id: str = "mut-0001",
    operation: str = "product.apply",
    context: ExecutionContext | None = None,
    revision_number: int = 1,
    parent_revision_id: str | None = None,
    change_reason: str = "Actualizar producto",
    restored_from_revision_id: str | None = None,
) -> MutationIntent:
    source = snapshot if snapshot is not None else _snapshot()
    return MutationIntent(
        mutation_id=mutation_id,
        operation=operation,
        context=context if context is not None else _context(),
        product_key=source.product_key,
        revision_id=source.revision_id,
        revision_number=revision_number,
        parent_revision_id=parent_revision_id,
        product_sha256=source.product_sha256,
        media_manifest_sha256=source.media_manifest_sha256,
        change_reason=change_reason,
        restored_from_revision_id=restored_from_revision_id,
    )


def _artifact(snapshot: RevisionSnapshot, payload_ref: str | None = None) -> StagedRevisionArtifact:
    return StagedRevisionArtifact(
        payload_ref=payload_ref if payload_ref is not None else _payload_ref(snapshot),
        product_key=snapshot.product_key,
        revision_id=snapshot.revision_id,
        product_sha256=snapshot.product_sha256,
        media_manifest_sha256=snapshot.media_manifest_sha256,
    )


def _journal(
    *,
    mutation_id: str = "mut-0001",
    operation: str = "product.apply",
    status: MutationStatus = MutationStatus.PENDING,
    idempotency_key: str = "idem-0001",
    payload_ref: str | None = None,
    created_at: dt.datetime | None = None,
    updated_at: dt.datetime | None = None,
    completed_at: dt.datetime | None = None,
    needs_review_reason: str | None = None,
) -> MutationJournalRecord:
    created = created_at if created_at is not None else _at(0)
    return MutationJournalRecord(
        mutation_id=mutation_id,
        operation=operation,
        status=status,
        idempotency_key=idempotency_key,
        payload_ref=payload_ref,
        created_at=created,
        updated_at=updated_at if updated_at is not None else created,
        completed_at=completed_at,
        needs_review_reason=needs_review_reason,
    )


def _metadata_for(intent: MutationIntent, journal: MutationJournalRecord) -> RevisionMetadata:
    """由 intent + journal 确定性重建的 RevisionMetadata（恢复时间锚）。"""
    return RevisionMetadata(
        revision_id=intent.revision_id,
        product_key=intent.product_key,
        revision_number=intent.revision_number,
        parent_revision_id=intent.parent_revision_id,
        product_sha256=intent.product_sha256,
        media_manifest_sha256=intent.media_manifest_sha256,
        mutation_id=intent.mutation_id,
        changed_by=intent.context.actor,
        change_reason=intent.change_reason,
        restored_from_revision_id=intent.restored_from_revision_id,
        created_at=journal.created_at,
    )


def _audit_for(intent: MutationIntent, journal: MutationJournalRecord) -> AuditEvent:
    return build_completion_audit_event(intent, journal)


# ---------------------------------------------------------------------------
# 纯内存 fake（全部为类方法形态，保证 runtime_checkable isinstance 成立）
# ---------------------------------------------------------------------------


class _FakeWriteLock:
    def __init__(self, trace: list[tuple[str, object]]) -> None:
        self.trace = trace
        self.enter_error: BaseException | None = None
        self.held = False
        self.enters = 0
        self.exits = 0

    def __enter__(self) -> "_FakeWriteLock":
        self.enters += 1
        if self.enter_error is not None:
            raise self.enter_error
        self.held = True
        self.trace.append(("lock.enter", None))
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        self.exits += 1
        self.held = False
        self.trace.append(("lock.exit", None))
        return False

    @property
    def wait_seconds(self) -> float:
        return 0.0


class _FakeClock:
    def __init__(self, trace: list[tuple[str, object]], probe: Any, values: list[object]) -> None:
        self.trace = trace
        self.probe = probe
        self._values = list(values)
        self.raise_error: BaseException | None = None
        self.always_naive = False
        self.always_early = False
        self.calls: list[tuple[object, bool]] = []

    def now(self) -> object:
        if self.raise_error is not None:
            raise self.raise_error
        if self.always_naive:
            value: object = _NAIVE
        elif self.always_early:
            value = _T0 - dt.timedelta(days=1)
        else:
            if not self._values:
                raise AssertionError("unexpected clock read during this recovery path")
            value = self._values.pop(0)
        held = self.probe()
        self.calls.append((value, held))
        self.trace.append(("clock.now", held))
        return value


class _FakeJournalRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.store: dict[str, MutationJournalRecord] = {}
        self._get_overrides: dict[str, MutationJournalRecord] = {}
        self.list_error: CommerceOpsError | None = None
        self.get_error: CommerceOpsError | None = None
        self.mark_review_error: CommerceOpsError | None = None
        self.mark_review_error_for: dict[str, CommerceOpsError] = {}
        self.list_calls = 0
        self.mark_calls: list[tuple[str, str, object, bool]] = []

    def create(self, record: MutationJournalRecord) -> MutationJournalRecord:
        self.store[record.mutation_id] = record
        return record

    def get(self, mutation_id: str) -> MutationJournalRecord | None:
        held = self.probe()
        self.trace.append(("journal.get", held))
        if self.get_error is not None:
            raise self.get_error
        if mutation_id in self._get_overrides:
            return self._get_overrides[mutation_id]
        return self.store.get(mutation_id)

    def get_by_idempotency_key(self, idempotency_key: str) -> MutationJournalRecord | None:
        for record in self.store.values():
            if record.idempotency_key == idempotency_key:
                return record
        return None

    def list_pending(self) -> tuple[MutationJournalRecord, ...]:
        self.list_calls += 1
        self.trace.append(("journal.list_pending", self.probe()))
        if self.list_error is not None:
            raise self.list_error
        return tuple(
            sorted(
                (record for record in self.store.values() if record.status is MutationStatus.PENDING),
                key=lambda record: (record.created_at, record.mutation_id),
            )
        )

    def mark_completed(self, mutation_id: str, *, completed_at: dt.datetime) -> MutationJournalRecord:
        record = self.store[mutation_id]
        completed = record.mark_completed(completed_at=completed_at)
        self.store[mutation_id] = completed
        return completed

    def mark_needs_review(self, mutation_id: str, *, reason: str, at: dt.datetime) -> MutationJournalRecord:
        held = self.probe()
        self.mark_calls.append((mutation_id, reason, at, held))
        self.trace.append(("journal.mark", held))
        error = self.mark_review_error_for.get(mutation_id, self.mark_review_error)
        if error is not None:
            raise error
        record = self.store[mutation_id]
        reviewed = record.mark_needs_review(reason=reason, at=at)
        self.store[mutation_id] = reviewed
        return reviewed


class _FakeIntentRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.store: dict[str, MutationIntent] = {}
        self.error_for: dict[str, CommerceOpsError] = {}

    def get(self, mutation_id: str) -> MutationIntent | None:
        held = self.probe()
        self.trace.append(("intent.get", held))
        if mutation_id in self.error_for:
            raise self.error_for[mutation_id]
        return self.store.get(mutation_id)


class _FakeSnapshotRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.staged: dict[str, StagedRevisionArtifact] = {}
        self.authority: dict[tuple[str, str], RevisionSnapshot] = {}
        self.get_staged_error: CommerceOpsError | None = None
        self.get_error: CommerceOpsError | None = None
        self.promote_error: CommerceOpsError | None = None
        self.discard_error: BaseException | None = None
        self.promoted: list[tuple[StagedRevisionArtifact, bool]] = []
        self.discarded: list[tuple[str, bool]] = []

    def plan(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        return _artifact(snapshot)

    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        return _artifact(snapshot)

    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None:
        held = self.probe()
        self.trace.append(("snapshot.get_staged", held))
        if self.get_staged_error is not None:
            raise self.get_staged_error
        return self.staged.get(payload_ref)

    def get(self, product_key: str, revision_id: str) -> RevisionSnapshot | None:
        held = self.probe()
        self.trace.append(("snapshot.get", held))
        if self.get_error is not None:
            raise self.get_error
        return self.authority.get((product_key, revision_id))

    def promote(self, artifact: StagedRevisionArtifact) -> None:
        held = self.probe()
        self.promoted.append((artifact, held))
        self.trace.append(("promote", held))
        if self.promote_error is not None:
            raise self.promote_error

    def discard_staged(self, payload_ref: str) -> None:
        held = self.probe()
        self.discarded.append((payload_ref, held))
        self.trace.append(("discard", held))
        if self.discard_error is not None:
            raise self.discard_error


class _FakeRevisionMetadataRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.store: dict[str, RevisionMetadata] = {}
        self.get_error: CommerceOpsError | None = None

    def create(self, metadata: RevisionMetadata) -> None:
        self.store[metadata.revision_id] = metadata

    def get(self, revision_id: str) -> RevisionMetadata | None:
        held = self.probe()
        self.trace.append(("metadata.get", held))
        if self.get_error is not None:
            raise self.get_error
        return self.store.get(revision_id)

    def latest(self, product_key: str) -> RevisionMetadata | None:
        return None

    def list_for_product(self, product_key: str, *, limit: int | None = None) -> list[RevisionMetadata]:
        return []


class _FakeAuditRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.store: dict[str, AuditEvent] = {}
        self.get_error: CommerceOpsError | None = None
        self.calls: list[tuple[str, bool]] = []

    def append(self, event: AuditEvent) -> None:
        self.store[event.event_id] = event

    def get(self, event_id: str) -> AuditEvent | None:
        held = self.probe()
        self.calls.append((event_id, held))
        self.trace.append(("audit.get", held))
        if self.get_error is not None:
            raise self.get_error
        return self.store.get(event_id)

    def list(self, *, limit: int) -> list[AuditEvent]:
        return []


class _FakeRecoveryUnitOfWork:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.resume_error: CommerceOpsError | None = None
        self.bad_mutation_id = False
        self.bad_status = False
        self.bad_completed_at = False
        self.resume_calls: list[tuple[RevisionMetadata, AuditEvent, dt.datetime, bool]] = []
        self.journal_store: dict[str, MutationJournalRecord] = {}

    def resume_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> MutationJournalRecord:
        held = self.probe()
        self.resume_calls.append((metadata, audit_event, completed_at, held))
        self.trace.append(("resume", held))
        if self.resume_error is not None:
            raise self.resume_error
        pending = self.journal_store[metadata.mutation_id]
        completed = pending.mark_completed(completed_at=completed_at)
        if self.bad_status:
            return pending  # 返回非 completed（存储保持 pending，供后续标记）
        if self.bad_mutation_id:
            return _journal(
                mutation_id="mut-9999",
                operation=pending.operation,
                status=MutationStatus.COMPLETED,
                idempotency_key=pending.idempotency_key,
                payload_ref=pending.payload_ref,
                created_at=pending.created_at,
                updated_at=completed_at,
                completed_at=completed_at,
            )
        if self.bad_completed_at:
            # 返回错误 completed_at 的 completed 记录（不改写存储 → 仍可标记）
            return _journal(
                mutation_id=completed.mutation_id,
                operation=completed.operation,
                status=MutationStatus.COMPLETED,
                idempotency_key=completed.idempotency_key,
                payload_ref=completed.payload_ref,
                created_at=completed.created_at,
                updated_at=completed_at + dt.timedelta(seconds=1),
                completed_at=completed_at + dt.timedelta(seconds=1),
            )
        self.journal_store[metadata.mutation_id] = completed
        return completed


def _rig(
    *,
    clock_values: list[object] | None = None,
) -> tuple[MutationRecoveryService, SimpleNamespace]:
    trace: list[tuple[str, object]] = []
    lock = _FakeWriteLock(trace)
    probe = lambda: lock.held
    clock = _FakeClock(trace, probe, list(clock_values) if clock_values is not None else [_at(100)])
    journal = _FakeJournalRepository(trace, probe)
    intents = _FakeIntentRepository(trace, probe)
    files = _FakeSnapshotRepository(trace, probe)
    metadata = _FakeRevisionMetadataRepository(trace, probe)
    audit = _FakeAuditRepository(trace, probe)
    uow = _FakeRecoveryUnitOfWork(trace, probe)
    uow.journal_store = journal.store
    service = MutationRecoveryService(
        write_lock=lock,
        journal_repository=journal,
        intent_repository=intents,
        revision_metadata_repository=metadata,
        snapshot_repository=files,
        audit_event_repository=audit,
        recovery_unit_of_work=uow,
        clock=clock,
    )
    rig = SimpleNamespace(
        service=service,
        lock=lock,
        clock=clock,
        journal=journal,
        intents=intents,
        files=files,
        metadata=metadata,
        audit=audit,
        uow=uow,
        trace=trace,
    )
    return service, rig


def _seed(
    rig: SimpleNamespace,
    *,
    journal: MutationJournalRecord,
    intent: MutationIntent | None,
    staged: StagedRevisionArtifact | None = None,
    authority: RevisionSnapshot | None = None,
    metadata: RevisionMetadata | None = None,
    audit: AuditEvent | None = None,
) -> None:
    rig.journal.store[journal.mutation_id] = journal
    if intent is not None:
        rig.intents.store[intent.mutation_id] = intent
    if staged is not None:
        rig.files.staged[staged.payload_ref] = staged
    if authority is not None:
        rig.files.authority[(authority.product_key, authority.revision_id)] = authority
    if metadata is not None:
        rig.metadata.store[metadata.revision_id] = metadata
    if audit is not None:
        rig.audit.store[audit.event_id] = audit


def _default_journal_payload(mutation_id: str = "mut-0001") -> str:
    return _payload_ref(_snapshot(revision_id="rev-0001"))


def _seed_ready(
    rig: SimpleNamespace, *, mutation_id: str = "mut-0001"
) -> tuple[MutationJournalRecord, MutationIntent, StagedRevisionArtifact]:
    snapshot = _snapshot()
    intent = _intent(snapshot, mutation_id=mutation_id)
    journal = _journal(
        mutation_id=mutation_id,
        payload_ref=_payload_ref(snapshot),
    )
    staged = _artifact(snapshot, journal.payload_ref)
    _seed(rig, journal=journal, intent=intent, staged=staged)
    return journal, intent, staged


def _seed_metadata_pending(
    rig: SimpleNamespace, *, mutation_id: str = "mut-0001"
) -> tuple[MutationJournalRecord, MutationIntent, RevisionSnapshot]:
    journal, intent, _ = _seed_ready(rig, mutation_id=mutation_id)
    authority = _snapshot(revision_id=intent.revision_id)
    _seed(rig, journal=journal, intent=intent, authority=authority)
    return journal, intent, authority


def _seed_audit_pending(
    rig: SimpleNamespace, *, mutation_id: str = "mut-0001"
) -> tuple[MutationJournalRecord, MutationIntent]:
    journal, intent, authority = _seed_metadata_pending(rig, mutation_id=mutation_id)
    metadata = _metadata_for(intent, journal)
    _seed(rig, journal=journal, intent=intent, authority=authority, metadata=metadata)
    return journal, intent


def _seed_durable(
    rig: SimpleNamespace, *, mutation_id: str = "mut-0001"
) -> tuple[MutationJournalRecord, MutationIntent]:
    journal, intent, authority = _seed_metadata_pending(rig, mutation_id=mutation_id)
    metadata = _metadata_for(intent, journal)
    audit = _audit_for(intent, journal)
    _seed(rig, journal=journal, intent=intent, authority=authority, metadata=metadata, audit=audit)
    return journal, intent


# ---------------------------------------------------------------------------
# 1. 公共导出 / 模块边界 / 注入
# ---------------------------------------------------------------------------


def test_recovery_service_symbols_exported_from_mutation_public_surface() -> None:
    import commerce_ops.application.mutation as mutation

    for name in (
        "MutationRecoveryService",
        "MutationRecoverySummary",
        "MutationRecoveryItemResult",
        "MutationRecoveryStatus",
    ):
        assert name in mutation.__all__
        assert getattr(mutation, name) is getattr(
            importlib.import_module("commerce_ops.application.mutation.recovery_service"), name
        )


def test_recovery_service_module_imports_only_stdlib_and_application_packages() -> None:
    """AST 导入审计：服务模块只允许标准库 / application.contracts / application.audit /
    application.mutation 包；绝无 infrastructure / system / SQLite / Files / 门禁。"""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"), filename=str(_MODULE_PATH))
    allowed_prefixes = (
        "commerce_ops.application.contracts",
        "commerce_ops.application.audit",
        "commerce_ops.application.mutation",
    )
    seen: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                seen.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                assert node.module == "__future__" or (
                    node.module is not None and node.module in sys.stdlib_module_names
                ), f"absolute import outside stdlib: {node.module}"
                seen.append(node.module or "")
            else:
                parts = "commerce_ops.application.mutation".split(".")
                assert node.level <= len(parts)
                base = ".".join(parts[: len(parts) - node.level + 1])
                resolved = f"{base}.{node.module}" if node.module else base
                assert resolved.startswith(allowed_prefixes), (
                    f"import outside allowed Application packages: {resolved}"
                )
                seen.append(resolved)
    assert len(seen) >= 4
    assert all(not name.startswith("commerce_ops.infrastructure") for name in seen)
    assert all(not name.startswith("commerce_ops.application.system") for name in seen)
    assert "sqlite" not in [name.lower() for name in seen]


def test_recovery_service_source_has_no_gate_or_maintenance_write_path() -> None:
    """恢复服务明确不注入、不调用 MaintenanceWriteGate：模块文本不含门禁符号 /
    require_write_allowed，构造签名也没有 maintenance_gate 参数（普通写入口无法经
    恢复服务绕过门禁）。"""
    source = _MODULE_PATH.read_text(encoding="utf-8")
    assert "MaintenanceWriteGate" not in source
    assert "require_write_allowed" not in source
    import inspect

    signature = inspect.signature(MutationRecoveryService.__init__)
    assert "maintenance_gate" not in signature.parameters
    assert "write_lock" in signature.parameters


def test_recovery_service_constructor_accepts_only_frozen_dependencies() -> None:
    service, rig = _rig()
    fields = (
        "write_lock",
        "journal_repository",
        "intent_repository",
        "revision_metadata_repository",
        "snapshot_repository",
        "audit_event_repository",
        "recovery_unit_of_work",
        "clock",
    )
    for field in fields:
        kwargs = {
            "write_lock": rig.lock,
            "journal_repository": rig.journal,
            "intent_repository": rig.intents,
            "revision_metadata_repository": rig.metadata,
            "snapshot_repository": rig.files,
            "audit_event_repository": rig.audit,
            "recovery_unit_of_work": rig.uow,
            "clock": rig.clock,
        }
        kwargs[field] = object()  # type: ignore[assignment]
        with pytest.raises(InvalidArgumentError) as exc:
            MutationRecoveryService(**kwargs)  # type: ignore[arg-type]
        assert exc.value.details == {"field": field, "reason": "invalid_type"}


def test_fakes_conform_to_frozen_protocols() -> None:
    """类方法形态对象（与 SQLite/File/lock 真实实现同形状）runtime conformance。"""
    trace: list[tuple[str, object]] = []
    lock = _FakeWriteLock(trace)
    probe = lambda: lock.held
    from commerce_ops.application.audit import AuditEventRepository
    from commerce_ops.application.contracts import (
        MutationJournalRepository,
        RevisionMetadataRepository,
        RevisionSnapshotRepository,
    )
    from commerce_ops.application.mutation import (
        MutationClock,
        MutationIntentRepository,
        MutationRecoveryUnitOfWork,
        MutationWriteLock,
    )

    assert isinstance(lock, MutationWriteLock)
    assert isinstance(_FakeClock(trace, probe, []), MutationClock)
    assert isinstance(_FakeJournalRepository(trace, probe), MutationJournalRepository)
    assert isinstance(_FakeIntentRepository(trace, probe), MutationIntentRepository)
    assert isinstance(_FakeSnapshotRepository(trace, probe), RevisionSnapshotRepository)
    assert isinstance(_FakeRevisionMetadataRepository(trace, probe), RevisionMetadataRepository)
    assert isinstance(_FakeAuditRepository(trace, probe), AuditEventRepository)
    assert isinstance(_FakeRecoveryUnitOfWork(trace, probe), MutationRecoveryUnitOfWork)


# ---------------------------------------------------------------------------
# 2. 结果 DTO：不可变 / 派生计数 / 公开结构
# ---------------------------------------------------------------------------


def _item(
    mutation_id: str = "mut-0001",
    status: MutationRecoveryStatus = MutationRecoveryStatus.COMPLETED,
    reason_code: str = "durable_complete",
    completed_at: dt.datetime | None = _at(100),
    cleanup_warning: bool = False,
) -> MutationRecoveryItemResult:
    return MutationRecoveryItemResult(
        mutation_id=mutation_id,
        status=status,
        reason_code=reason_code,
        completed_at=completed_at,
        cleanup_warning=cleanup_warning,
    )


def test_item_result_is_deeply_immutable() -> None:
    item = _item()
    with pytest.raises(FrozenInstanceError):
        item.status = MutationRecoveryStatus.FAILED  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        item.completed_at = _at(1)  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        item.cleanup_warning = True  # type: ignore[misc]
    public = item.to_public()
    public["cleanup_warning"] = True  # 副本改动不影响内部
    assert item.cleanup_warning is False


def test_item_result_status_semantics_validated() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        MutationRecoveryItemResult(  # type: ignore[arg-type]
            mutation_id="mut-1",
            status="completed",
            reason_code="x",
            completed_at=None,
            cleanup_warning=False,
        )
    assert exc.value.details == {"field": "status", "reason": "invalid_status"}

    with pytest.raises(InvalidStateError) as exc:
        _item(status=MutationRecoveryStatus.COMPLETED, completed_at=None)
    assert exc.value.details == {"field": "completed_at", "reason": "missing"}

    with pytest.raises(InvalidStateError) as exc:
        _item(status=MutationRecoveryStatus.NEEDS_REVIEW, completed_at=_at(1))
    assert exc.value.details == {"field": "completed_at", "reason": "invalid_status"}

    with pytest.raises(InvalidStateError) as exc:
        _item(status=MutationRecoveryStatus.SKIPPED, completed_at=None, cleanup_warning=True)
    assert exc.value.details == {"field": "cleanup_warning", "reason": "requires_completed"}

    with pytest.raises(InvalidArgumentError) as exc:
        MutationRecoveryItemResult(  # type: ignore[arg-type]
            mutation_id="mut-1",
            status=MutationRecoveryStatus.COMPLETED,
            reason_code="durable_complete",
            completed_at=_NAIVE,
            cleanup_warning=False,
        )
    assert exc.value.details == {"field": "completed_at", "reason": "naive_datetime"}


def test_item_result_reason_code_must_be_stable_token() -> None:
    for bad in ("", "Bad Code", "needs-review!", None):
        with pytest.raises(InvalidArgumentError):
            MutationRecoveryItemResult(  # type: ignore[arg-type]
                mutation_id="mut-1",
                status=MutationRecoveryStatus.NEEDS_REVIEW,
                reason_code=bad,  # type: ignore[arg-type]
                completed_at=None,
                cleanup_warning=False,
            )


def test_summary_counts_are_derived_from_items_only() -> None:
    items = [
        _item(mutation_id="mut-1", reason_code="durable_complete"),
        _item(mutation_id="mut-2", reason_code="durable_complete", cleanup_warning=True),
        _item(
            mutation_id="mut-3",
            status=MutationRecoveryStatus.NEEDS_REVIEW,
            reason_code="staged_missing",
            completed_at=None,
        ),
        _item(
            mutation_id="mut-4",
            status=MutationRecoveryStatus.SKIPPED,
            reason_code="already_resolved",
            completed_at=None,
        ),
        _item(
            mutation_id="mut-5",
            status=MutationRecoveryStatus.FAILED,
            reason_code="recovery_failed",
            completed_at=None,
        ),
    ]
    summary = MutationRecoverySummary(items=tuple(items))
    assert summary.scanned == 5
    assert summary.completed == 2
    assert summary.needs_review == 1
    assert summary.skipped == 1
    assert summary.failed == 1
    assert summary.cleanup_warning == 1
    assert summary.requires_attention is True
    assert summary.completed + summary.needs_review + summary.skipped + summary.failed == summary.scanned
    # 计数无存储：调用方无法直接传入
    with pytest.raises(TypeError):
        MutationRecoverySummary(items=tuple(items), completed=99)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        MutationRecoverySummary(items=tuple(items), scanned=99)  # type: ignore[call-arg]


def test_summary_clean_run_has_no_attention() -> None:
    summary = MutationRecoverySummary(
        items=(_item(mutation_id="mut-1"), _item(mutation_id="mut-2", cleanup_warning=False))
    )
    assert summary.requires_attention is False
    assert summary.cleanup_warning == 0


def test_summary_rejects_non_item_elements_and_is_frozen() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        MutationRecoverySummary(items=("mut-1",))  # type: ignore[arg-type]
    assert exc.value.details == {"field": "items", "reason": "invalid_item"}
    summary = MutationRecoverySummary(items=())
    with pytest.raises(FrozenInstanceError):
        summary.items = ("x",)  # type: ignore[misc]


def test_summary_and_items_public_serialization_is_json_safe_and_independent() -> None:
    summary = MutationRecoverySummary(
        items=(
            _item(mutation_id="mut-1", completed_at=_at(100)),
            _item(
                mutation_id="mut-2",
                status=MutationRecoveryStatus.NEEDS_REVIEW,
                reason_code="intent_missing",
                completed_at=None,
            ),
        )
    )
    public = summary.to_public()
    assert public["scanned"] == 2
    assert public["completed"] == 1
    assert public["needs_review"] == 1
    assert public["skipped"] == 0
    assert public["failed"] == 0
    assert public["cleanup_warning"] == 0
    assert public["requires_attention"] is True
    assert [item["mutation_id"] for item in public["items"]] == ["mut-1", "mut-2"]
    assert public["items"][0]["completed_at"] == "2026-01-01T00:01:40+00:00"
    serialized = json.dumps(public, sort_keys=True)
    assert json.loads(serialized) == public  # JSON 安全往返
    # 深拷贝独立性
    public["items"][0]["cleanup_warning"] = True
    assert summary.items[0].cleanup_warning is False
    assert summary.to_public()["items"][0]["cleanup_warning"] is False
    assert "path" not in serialized.lower()
    assert "sql" not in serialized.lower()
    assert "exception" not in serialized.lower()


def test_result_dto_repr_contains_no_dynamic_content() -> None:
    item = _item(mutation_id="mut-zz-99", reason_code="ready_to_commit")
    assert "mut-zz-99" not in repr(item)
    assert "ready_to_commit" not in repr(item)
    summary = MutationRecoverySummary(items=(item,))
    assert "mut-zz-99" not in repr(summary)
    assert repr(item).startswith("MutationRecoveryItemResult(")
    assert repr(summary).startswith("MutationRecoverySummary(")


# ---------------------------------------------------------------------------
# 3. 空扫描 / 稳定顺序 / 独立锁区间 / 单次 list_pending
# ---------------------------------------------------------------------------


def test_empty_scan_calls_list_pending_once_without_lock() -> None:
    service, rig = _rig(clock_values=[])
    summary = service.recover_pending()
    assert summary.scanned == 0
    assert summary.completed == 0
    assert summary.needs_review == 0
    assert summary.skipped == 0
    assert summary.failed == 0
    assert summary.cleanup_warning == 0
    assert summary.requires_attention is False
    assert summary.items == ()
    assert rig.journal.list_calls == 1
    assert rig.trace == [("journal.list_pending", False)]
    assert rig.lock.enters == 0 and rig.lock.exits == 0


def test_candidates_processed_in_repository_frozen_order_with_own_lock_intervals() -> None:
    """三条 pending：created_at 升序（与 mutation_id 字母序无关），服务不得自行
    重排；每条独立 lock.enter/exit；整轮只调一次 list_pending。"""
    service, rig = _rig(clock_values=[_at(10), _at(11), _at(12)])
    ordered_ids = ["mut-c", "mut-a", "mut-b"]  # 冻结排序由 Repository 合同给出
    for index, mutation_id in enumerate(ordered_ids):
        journal = _journal(
            mutation_id=mutation_id,
            payload_ref=None,  # missing_payload_ref → needs_review（需要 mark 时钟）
            created_at=_at(index),
        )
        _seed(rig, journal=journal, intent=None)
    summary = service.recover_pending()
    assert [item.mutation_id for item in summary.items] == ordered_ids
    assert [item.status for item in summary.items] == [MutationRecoveryStatus.NEEDS_REVIEW] * 3
    assert [item.reason_code for item in summary.items] == ["missing_payload_ref"] * 3
    assert rig.journal.list_calls == 1
    assert rig.lock.enters == 3 and rig.lock.exits == 3 and rig.lock.held is False
    events = [name for name, _ in rig.trace]
    assert events[0] == "journal.list_pending"
    # 每个候选（payload_ref=None → intent 缺失）：enter → journal.get → intent.get
    # → clock（mark 时间）→ journal.mark → exit
    per_candidate = ["lock.enter", "journal.get", "intent.get", "clock.now", "journal.mark", "lock.exit"]
    assert events[1:] == per_candidate * 3
    assert [call[0] for call in rig.journal.mark_calls] == ordered_ids
    assert [call[3] for call in rig.journal.mark_calls] == [True, True, True]  # 持锁标记
    assert [call[2] for call in rig.journal.mark_calls] == [_at(10), _at(11), _at(12)]


def test_list_pending_failure_propagates_directly() -> None:
    service, rig = _rig(clock_values=[])
    error = CommerceOpsError(
        "storage operation failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "storage_failure"}
    )
    rig.journal.list_error = error
    with pytest.raises(CommerceOpsError) as exc:
        service.recover_pending()
    assert exc.value is error
    assert rig.lock.enters == 0


# ---------------------------------------------------------------------------
# 4. 三种动作与四个子状态
# ---------------------------------------------------------------------------


def test_ready_to_commit_promotes_then_resumes_and_cleans_up_out_of_lock() -> None:
    service, rig = _rig(clock_values=[_at(100)])
    journal, intent, staged = _seed_ready(rig)
    expected_metadata = _metadata_for(intent, journal)
    expected_audit = _audit_for(intent, journal)

    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.COMPLETED
    assert item.reason_code == "ready_to_commit"
    assert item.completed_at == _at(100)
    assert item.cleanup_warning is False
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.COMPLETED
    assert rig.files.promoted == [(staged, True)]
    assert rig.uow.resume_calls == [(expected_metadata, expected_audit, _at(100), True)]
    assert rig.files.discarded == [(journal.payload_ref, False)]  # 锁外清理
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False
    expected_trace = [
        ("journal.list_pending", False),
        ("lock.enter", None),
        ("journal.get", True),
        ("intent.get", True),
        ("snapshot.get_staged", True),
        ("snapshot.get", True),
        ("metadata.get", True),
        ("audit.get", True),
        ("promote", True),
        ("clock.now", True),
        ("resume", True),
        ("lock.exit", None),
        ("discard", False),
    ]
    assert rig.trace == expected_trace


def test_metadata_pending_resumes_without_promote() -> None:
    service, rig = _rig(clock_values=[_at(100)])
    journal, intent, _authority = _seed_metadata_pending(rig)
    expected_metadata = _metadata_for(intent, journal)
    expected_audit = _audit_for(intent, journal)

    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.COMPLETED
    assert item.reason_code == "metadata_pending"
    assert item.completed_at == _at(100)
    assert rig.files.promoted == []  # authority 已存在：不重复 promote
    assert rig.uow.resume_calls == [(expected_metadata, expected_audit, _at(100), True)]
    assert rig.files.discarded == [(journal.payload_ref, False)]


def test_audit_pending_resumes_without_promote() -> None:
    service, rig = _rig(clock_values=[_at(100)])
    journal, intent = _seed_audit_pending(rig)
    expected_audit = _audit_for(intent, journal)

    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.COMPLETED
    assert item.reason_code == "audit_pending"
    assert rig.files.promoted == []
    assert rig.uow.resume_calls == [(_metadata_for(intent, journal), expected_audit, _at(100), True)]


def test_durable_complete_goes_through_recovery_uow_without_promote_or_direct_mark() -> None:
    service, rig = _rig(clock_values=[_at(100)])
    journal, intent = _seed_durable(rig)
    expected_metadata = _metadata_for(intent, journal)
    expected_audit = _audit_for(intent, journal)

    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.COMPLETED
    assert item.reason_code == "durable_complete"
    assert item.completed_at == _at(100)
    assert rig.files.promoted == []  # 不 promote
    assert rig.journal.mark_calls == []  # 不直接 mark_completed
    assert rig.uow.resume_calls == [(expected_metadata, expected_audit, _at(100), True)]
    stored = rig.journal.store[journal.mutation_id]
    assert stored.status is MutationStatus.COMPLETED
    assert stored.completed_at == _at(100)
    assert rig.files.discarded == [(journal.payload_ref, False)]


def test_pure_needs_review_marks_with_decision_reason_and_preserves_evidence() -> None:
    service, rig = _rig(clock_values=[_at(50)])
    journal, intent, staged = _seed_ready(rig)
    # staged 内容哈希与 intent 冲突 → staged_hash_conflict
    conflicting = StagedRevisionArtifact(
        payload_ref=journal.payload_ref,
        product_key=intent.product_key,
        revision_id=intent.revision_id,
        product_sha256="b" * 64,
        media_manifest_sha256=intent.media_manifest_sha256,
    )
    _seed(rig, journal=journal, intent=intent, staged=conflicting)

    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "staged_hash_conflict"
    assert item.completed_at is None
    stored = rig.journal.store[journal.mutation_id]
    assert stored.status is MutationStatus.NEEDS_REVIEW
    assert stored.needs_review_reason == "staged_hash_conflict"
    assert rig.journal.mark_calls == [(journal.mutation_id, "staged_hash_conflict", _at(50), True)]
    assert rig.files.promoted == [] and rig.uow.resume_calls == []
    assert rig.files.discarded == []  # 冲突证据不删除、不清理
    assert rig.files.staged[journal.payload_ref] is conflicting  # staged 保留


@pytest.mark.parametrize(
    ("conflict_name", "seed_fn", "reason_code"),
    [
        ("authority_hash_conflict", lambda rig, j, i: _conflict_authority(rig, j, i), "authority_hash_conflict"),
        ("audit_identity_mismatch", lambda rig, j, i: _conflict_audit(rig, j, i), "audit_identity_mismatch"),
    ],
)
def test_conflicting_evidence_marked_needs_review_with_stable_reason(
    conflict_name: str, seed_fn: Any, reason_code: str
) -> None:
    service, rig = _rig(clock_values=[_at(50)])
    journal, intent = _seed_durable(rig)
    seed_fn(rig, journal, intent)
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW, conflict_name
    assert item.reason_code == reason_code, conflict_name
    stored = rig.journal.store[journal.mutation_id]
    assert stored.needs_review_reason == reason_code
    assert rig.uow.resume_calls == []
    assert rig.files.discarded == []
    assert rig.files.promoted == []


def _conflict_authority(rig: SimpleNamespace, journal: MutationJournalRecord, intent: MutationIntent) -> None:
    """同 (product_key, revision_id) 但内容不同的权威快照 → authority_hash_conflict。"""
    authority = _snapshot(product_key=intent.product_key, revision_id=intent.revision_id, title="Otra cosa")
    rig.files.authority[(intent.product_key, intent.revision_id)] = authority


def _conflict_audit(rig: SimpleNamespace, journal: MutationJournalRecord, intent: MutationIntent) -> None:
    """event_id 与确定性派生一致但 actor 不同 → audit_identity_mismatch。"""
    expected = _audit_for(intent, journal)
    conflicting = AuditEvent(
        event_id=expected.event_id,
        actor="mallory",
        source=intent.context.source,
        action=intent.operation,
        object_type="mutation",
        object_id=intent.mutation_id,
        result=AuditResult.SUCCESS,
        request_id=intent.context.request_id,
        triggered_by=intent.context.triggered_by,
        change_summary=None,
        reason=None,
        occurred_at=journal.created_at,
    )
    rig.audit.store[expected.event_id] = conflicting


def test_missing_payload_ref_skips_staged_read_and_marks_needs_review() -> None:
    service, rig = _rig(clock_values=[_at(50)])
    journal = _journal(mutation_id="mut-0001", payload_ref=None)
    _seed(rig, journal=journal, intent=None)
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "missing_payload_ref"
    events = [name for name, _ in rig.trace]
    assert "snapshot.get_staged" not in events  # payload_ref 缺失不查询 staged
    assert rig.audit.calls == []


def test_intent_missing_skips_identity_and_audit_reads() -> None:
    """intent 缺失：无法确定 authority/metadata 身份、无法派生完成审计 event_id，
    直接由纯决策给 intent_missing；不得强行 build audit。"""
    service, rig = _rig(clock_values=[_at(50)])
    journal = _journal(mutation_id="mut-0001", payload_ref=_default_journal_payload())
    staged = _artifact(_snapshot(), journal.payload_ref)
    _seed(rig, journal=journal, intent=None, staged=staged)
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "intent_missing"
    events = [name for name, _ in rig.trace]
    assert "snapshot.get" not in events
    assert "metadata.get" not in events
    assert "audit.get" not in events
    assert rig.journal.store["mut-0001"].needs_review_reason == "intent_missing"


def test_journal_intent_basic_mismatch_never_forces_audit_builder() -> None:
    """journal↔intent operation 冲突：不读审计（无法安全重建 event_id），纯决策
    给出 operation_mismatch。"""
    service, rig = _rig(clock_values=[_at(50)])
    snapshot = _snapshot()
    intent = _intent(snapshot, mutation_id="mut-0001", operation="product.apply")
    journal = _journal(mutation_id="mut-0001", operation="product.publish", payload_ref=_payload_ref(snapshot))
    staged = _artifact(snapshot, journal.payload_ref)
    _seed(rig, journal=journal, intent=intent, staged=staged)
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "operation_mismatch"
    assert rig.audit.calls == []


# ---------------------------------------------------------------------------
# 5. 锁内重读竞态 / 重入幂等
# ---------------------------------------------------------------------------


def test_candidate_resolved_by_other_executor_between_scan_and_lock_is_skipped() -> None:
    service, rig = _rig(clock_values=[])
    journal, intent, staged = _seed_ready(rig)
    # 另一合规执行者在 list_pending 之后持锁前完成了该 mutation
    resolved = journal.mark_completed(completed_at=_at(5))
    rig.journal._get_overrides[journal.mutation_id] = resolved

    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.SKIPPED
    assert item.reason_code == "already_resolved"
    assert item.completed_at is None
    assert item.cleanup_warning is False
    # 不重读证据、不重复写、零时钟
    events = [name for name, _ in rig.trace]
    assert events == [
        "journal.list_pending",
        "lock.enter",
        "journal.get",
        "lock.exit",
    ]
    assert rig.clock.calls == []
    assert rig.files.promoted == [] and rig.uow.resume_calls == [] and rig.journal.mark_calls == []
    assert rig.files.discarded == []
    # 终态视图原样保留（另一执行者的完成结果未被触碰）
    assert rig.journal._get_overrides[journal.mutation_id].status is MutationStatus.COMPLETED
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.PENDING  # 本服务零写入


def test_recovery_is_idempotent_on_reentry() -> None:
    service, rig = _rig(clock_values=[_at(100), _at(200)])
    journal, intent = _seed_durable(rig)
    first = service.recover_pending()
    assert first.completed == 1
    second = service.recover_pending()
    assert second.scanned == 0
    assert rig.files.promoted == []
    assert len(rig.uow.resume_calls) == 1  # 第二次零 resume
    assert rig.journal.list_calls == 2
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.COMPLETED


def test_reviewed_journal_not_rescanned_on_reentry() -> None:
    service, rig = _rig(clock_values=[_at(50)])
    journal = _journal(mutation_id="mut-0001", payload_ref=None)
    _seed(rig, journal=journal, intent=None)
    first = service.recover_pending()
    assert first.needs_review == 1
    second = service.recover_pending()
    assert second.scanned == 0
    assert len(rig.journal.mark_calls) == 1


# ---------------------------------------------------------------------------
# 6. 可预期错误 → needs_review(recovery_processing_error) / failed / fail-fast
# ---------------------------------------------------------------------------


def test_expected_error_marks_needs_review_recovery_processing_error_and_continues() -> None:
    service, rig = _rig(clock_values=[_at(10), _at(20)])
    # 候选 A：intent 读取抛可预期错误（存储损坏）
    journal_a = _journal(mutation_id="mut-a", payload_ref=_default_journal_payload("mut-a"))
    intent_a = _intent(_snapshot(), mutation_id="mut-a")
    _seed(rig, journal=journal_a, intent=intent_a)
    rig.intents.error_for["mut-a"] = ConfigurationError(
        "a stored record is corrupt", details={"reason": "corrupt_stored_record"}
    )
    # 候选 B：正常 needs_review 项（继续处理证明不静默漏项）
    journal_b = _journal(mutation_id="mut-b", payload_ref=None)
    _seed(rig, journal=journal_b, intent=None)

    summary = service.recover_pending()
    item_a, item_b = summary.items
    assert item_a.mutation_id == "mut-a"
    assert item_a.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item_a.reason_code == "recovery_processing_error"
    assert rig.journal.store["mut-a"].status is MutationStatus.NEEDS_REVIEW
    assert rig.journal.store["mut-a"].needs_review_reason == "recovery_processing_error"
    assert item_b.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item_b.reason_code == "missing_payload_ref"
    assert summary.completed == 0 and summary.needs_review == 2 and summary.failed == 0
    # 结构化结果不含底层错误细节（异常 message / repr / code）
    public = json.dumps(summary.to_public(), sort_keys=True)
    for token in ("corrupt", "record", "ConfigurationError", "exception"):
        assert token not in public


def test_mark_failure_after_expected_error_records_failed_and_continues() -> None:
    service, rig = _rig(clock_values=[_at(10), _at(20)])
    # 候选 A：证据读取可预期失败（intent 损坏）→ 尝试 recovery_processing_error 标记
    # 也失败（仅 mut-a 的 mark 失败）→ failed；A 保持 pending
    journal_a = _journal(mutation_id="mut-a", payload_ref=None)
    _seed(rig, journal=journal_a, intent=None)
    rig.intents.error_for["mut-a"] = ConfigurationError(
        "a stored record is corrupt", details={"reason": "corrupt_stored_record"}
    )
    rig.journal.mark_review_error_for["mut-a"] = CommerceOpsError(
        "storage operation failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "storage_failure"}
    )
    # 候选 B：正常项仍继续处理（缺 payload_ref → needs_review 标记成功）
    journal_b = _journal(mutation_id="mut-b", payload_ref=None)
    _seed(rig, journal=journal_b, intent=None)

    summary = service.recover_pending()
    item_a, item_b = summary.items
    assert item_a.status is MutationRecoveryStatus.FAILED
    assert item_a.reason_code == "recovery_failed"
    assert rig.journal.store["mut-a"].status is MutationStatus.PENDING  # 未能标记
    assert item_b.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item_b.reason_code == "missing_payload_ref"
    assert rig.journal.store["mut-b"].status is MutationStatus.NEEDS_REVIEW
    assert summary.failed == 1 and summary.needs_review == 1
    public = json.dumps(summary.to_public(), sort_keys=True)
    assert "corrupt" not in public
    assert "storage_failure" not in public
    assert "exception" not in public


def test_unknown_non_commerce_ops_error_fails_fast_with_lock_released() -> None:
    service, rig = _rig(clock_values=[])
    journal_a = _journal(mutation_id="mut-a", payload_ref=_default_journal_payload("mut-a"))
    _seed(rig, journal=journal_a, intent=_intent(_snapshot(), mutation_id="mut-a"))
    journal_b = _journal(mutation_id="mut-b", payload_ref=None)
    _seed(rig, journal=journal_b, intent=None)
    rig.intents.error_for["mut-a"] = RuntimeError("boom-recovery")  # 未知编程异常

    with pytest.raises(RuntimeError) as exc:
        service.recover_pending()
    assert "boom-recovery" in str(exc.value)
    # A 未被标记、B 未被处理、锁已释放
    assert rig.journal.store["mut-a"].status is MutationStatus.PENDING
    assert rig.journal.store["mut-b"].status is MutationStatus.PENDING
    assert rig.journal.mark_calls == []
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False
    assert rig.files.promoted == [] and rig.uow.resume_calls == []
    assert rig.files.discarded == []


# ---------------------------------------------------------------------------
# 7. 阶段故障：promote / resume / 错误返回 / cleanup
# ---------------------------------------------------------------------------


def test_promote_failure_marks_recovery_processing_error_and_preserves_staged() -> None:
    service, rig = _rig(clock_values=[_at(10), _at(20)])
    journal, intent, staged = _seed_ready(rig)
    rig.files.promote_error = ConflictError(
        "revision already exists with different content", details={"reason": "authority_conflict"}
    )
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "recovery_processing_error"
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.NEEDS_REVIEW
    assert rig.files.staged[journal.payload_ref] is staged  # 冲突证据保留
    assert rig.files.discarded == []
    assert rig.uow.resume_calls == []


def test_resume_failure_marks_recovery_processing_error_and_keeps_pending() -> None:
    service, rig = _rig(clock_values=[_at(10), _at(20)])
    journal, intent = _seed_durable(rig)
    rig.uow.resume_error = CommerceOpsError(
        "storage operation failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "storage_failure"}
    )
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "recovery_processing_error"
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.NEEDS_REVIEW
    assert len(rig.uow.resume_calls) == 1  # 失败过一次
    assert rig.files.discarded == []


@pytest.mark.parametrize(
    "bad_mode",
    ["bad_status", "bad_mutation_id", "bad_completed_at"],
)
def test_wrong_recovery_uow_return_is_rejected_fail_closed(bad_mode: str) -> None:
    service, rig = _rig(clock_values=[_at(10), _at(20)])
    journal, _intent_unused = _seed_durable(rig)
    setattr(rig.uow, bad_mode, True)
    summary = service.recover_pending()
    (item,) = summary.items
    # resume 返回不可接受 → 不产生 completed；journal 仍可证明 pending → 标处理错误
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW, bad_mode
    assert item.reason_code == "recovery_processing_error", bad_mode
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.NEEDS_REVIEW
    assert len(rig.uow.resume_calls) == 1
    assert rig.files.discarded == []


def test_resume_returning_completed_with_wrong_timestamp_rejected() -> None:
    """坏 UoW 已把 journal 落成 completed 却返回错误时间：服务拒绝伪造完成结果；
    无法再标记 needs_review（记录已终态）→ failed；不执行清理。"""
    service, rig = _rig(clock_values=[_at(10), _at(20)])
    journal, intent = _seed_durable(rig)

    def bad_resume(
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> MutationJournalRecord:
        rig.uow.resume_calls.append((metadata, audit_event, completed_at, True))
        rig.uow.trace.append(("resume", True))
        pending = rig.uow.journal_store[journal.mutation_id]
        completed = pending.mark_completed(completed_at=completed_at)
        rig.uow.journal_store[journal.mutation_id] = completed  # 已落 completed
        # 返回 completed_at 与调用方不一致的记录
        return _journal(
            mutation_id=completed.mutation_id,
            operation=completed.operation,
            status=MutationStatus.COMPLETED,
            idempotency_key=completed.idempotency_key,
            payload_ref=completed.payload_ref,
            created_at=completed.created_at,
            updated_at=completed_at + dt.timedelta(seconds=1),
            completed_at=completed_at + dt.timedelta(seconds=1),
        )

    rig.uow.resume_success = bad_resume  # type: ignore[method-assign]
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.FAILED
    assert item.reason_code == "recovery_failed"
    assert item.completed_at is None  # 绝不携带伪造的完成时间
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.COMPLETED
    assert rig.files.discarded == []  # 未确认完成结果 → 不清理
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False


def test_cleanup_failure_records_warning_without_rolling_back_completed() -> None:
    service, rig = _rig(clock_values=[_at(100)])
    journal, intent = _seed_durable(rig)
    rig.files.discard_error = CommerceOpsError(
        "cleanup failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "discard_failed"}
    )
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.COMPLETED
    assert item.cleanup_warning is True
    assert item.completed_at == _at(100)
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.COMPLETED  # 不回滚
    assert rig.uow.resume_calls == [(_metadata_for(intent, journal), _audit_for(intent, journal), _at(100), True)]
    assert summary.cleanup_warning == 1
    assert summary.requires_attention is True
    assert summary.completed == 1
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False
    public = json.dumps(summary.to_public(), sort_keys=True)
    assert "discard_failed" not in public
    assert "cleanup" in public  # 只有固定 token 与计数


def test_cleanup_only_happens_after_completed_items() -> None:
    service, rig = _rig(clock_values=[_at(10), _at(20), _at(30)])
    # mut-1：durable → completed（允许清理）
    journal_1, intent_1 = _seed_durable(rig, mutation_id="mut-1")
    # mut-2：staged 哈希冲突 → needs_review（不得清理 staged 证据）
    snapshot_2 = _snapshot(revision_id="rev-0002")
    journal_2 = _journal(mutation_id="mut-2", payload_ref=_payload_ref(snapshot_2))
    conflicting = StagedRevisionArtifact(
        payload_ref=journal_2.payload_ref,
        product_key=snapshot_2.product_key,
        revision_id=snapshot_2.revision_id,
        product_sha256="b" * 64,
        media_manifest_sha256=snapshot_2.media_manifest_sha256,
    )
    _seed(
        rig,
        journal=journal_2,
        intent=_intent(snapshot_2, mutation_id="mut-2"),
        staged=conflicting,
    )
    # mut-3：竞态已解决 → skipped（不清理）
    snapshot_3 = _snapshot(revision_id="rev-0003")
    journal_3 = _journal(mutation_id="mut-3", payload_ref=_payload_ref(snapshot_3))
    _seed(rig, journal=journal_3, intent=_intent(snapshot_3, mutation_id="mut-3"))
    rig.journal._get_overrides[journal_3.mutation_id] = journal_3.mark_completed(completed_at=_at(1))

    summary = service.recover_pending()
    assert [item.status for item in summary.items] == [
        MutationRecoveryStatus.COMPLETED,
        MutationRecoveryStatus.NEEDS_REVIEW,
        MutationRecoveryStatus.SKIPPED,
    ]
    discarded = [call[0] for call in rig.files.discarded]
    assert discarded == [journal_1.payload_ref]  # 只清理 completed 项
    assert [call[1] for call in rig.files.discarded] == [False]  # 锁外
    assert rig.files.staged[journal_2.payload_ref] is conflicting  # 冲突证据保留


# ---------------------------------------------------------------------------
# 8. 显式时钟 fail-closed
# ---------------------------------------------------------------------------


def test_naive_clock_is_converted_and_never_forges_completion() -> None:
    service, rig = _rig(clock_values=[])
    rig.clock.always_naive = True
    journal, intent, staged = _seed_ready(rig)
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.FAILED  # 标记也需时钟 → 无法标记
    assert item.reason_code == "recovery_failed"
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.PENDING
    assert rig.uow.resume_calls == []  # 绝不伪造 completed
    assert rig.journal.mark_calls == []  # 绝不伪造 needs_review 时间
    assert rig.files.discarded == []


def test_non_datetime_clock_is_converted_and_never_forges_completion() -> None:
    """时钟返回非 datetime → 转稳定 CommerceOpsError；尝试标记也失败 → failed，
    绝不伪造 completed / needs_review。"""
    service, rig = _rig(clock_values=[])

    class _NonDatetimeClock:
        def now(self) -> object:
            return "2026-01-01T00:00:00+00:00"

    rig.clock.now = _NonDatetimeClock().now  # type: ignore[method-assign]
    journal, intent = _seed_durable(rig)
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.FAILED
    assert item.reason_code == "recovery_failed"
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.PENDING
    assert rig.uow.resume_calls == []
    assert rig.journal.mark_calls == []
    assert rig.files.discarded == []


def test_early_clock_is_converted_and_never_forges_needs_review() -> None:
    service, rig = _rig(clock_values=[])
    rig.clock.always_early = True
    journal = _journal(mutation_id="mut-0001", payload_ref=None)
    _seed(rig, journal=journal, intent=None)
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.FAILED
    assert item.reason_code == "recovery_failed"
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING
    assert rig.journal.mark_calls == []


def test_clock_raise_is_converted_and_continue_to_next_candidate() -> None:
    service, rig = _rig(clock_values=[])
    rig.clock.raise_error = RuntimeError("boom-clock")
    journal_a = _journal(mutation_id="mut-a", payload_ref=None)
    _seed(rig, journal=journal_a, intent=None)
    journal_b = _journal(mutation_id="mut-b", payload_ref=None)
    _seed(rig, journal=journal_b, intent=None)
    summary = service.recover_pending()
    assert [item.status for item in summary.items] == [
        MutationRecoveryStatus.FAILED,
        MutationRecoveryStatus.FAILED,
    ]
    assert [item.reason_code for item in summary.items] == ["recovery_failed", "recovery_failed"]
    assert rig.journal.store["mut-a"].status is MutationStatus.PENDING
    assert rig.journal.store["mut-b"].status is MutationStatus.PENDING
    assert rig.uow.resume_calls == []
    assert rig.lock.enters == 2 and rig.lock.exits == 2 and rig.lock.held is False
    # 时钟错误原因绝不进入结构化结果
    public = json.dumps(summary.to_public(), sort_keys=True)
    assert "boom-clock" not in public
    assert "clock" not in public
    assert "RuntimeError" not in public


# ---------------------------------------------------------------------------
# 9. 锁纪律与证据读取边界
# ---------------------------------------------------------------------------


def test_lock_is_released_and_evidence_preserved_on_every_failure_path() -> None:
    def assert_released(prepare: Any, expected_status: MutationStatus) -> None:
        service, rig = _rig(clock_values=[_at(1), _at(2)])
        prepare(rig)
        summary = service.recover_pending()
        assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False
        assert summary.scanned == 1
        assert rig.files.discarded == []  # 失败路径绝不清理恢复证据
        assert rig.journal.store["mut-0001"].status is expected_status

    def promote_failure(rig: SimpleNamespace) -> None:
        _seed_ready(rig)
        rig.files.promote_error = ConflictError("conflict", details={"reason": "authority_conflict"})

    def resume_failure(rig: SimpleNamespace) -> None:
        _seed_durable(rig)
        rig.uow.resume_error = CommerceOpsError(
            "storage failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "storage_failure"}
        )

    def mark_failure(rig: SimpleNamespace) -> None:
        journal = _journal(mutation_id="mut-0001", payload_ref=None)
        _seed(rig, journal=journal, intent=None)
        rig.journal.mark_review_error = CommerceOpsError(
            "storage failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "storage_failure"}
        )

    # promote/resume 失败后可标 recovery_processing_error → needs_review（锁已释放）
    assert_released(promote_failure, MutationStatus.NEEDS_REVIEW)
    assert_released(resume_failure, MutationStatus.NEEDS_REVIEW)
    # 标记本身失败 → failed（journal 原样 pending，锁已释放）
    assert_released(mark_failure, MutationStatus.PENDING)


def test_lock_enter_failure_propagates_unchanged_without_side_effects() -> None:
    service, rig = _rig(clock_values=[])
    journal = _journal(mutation_id="mut-0001", payload_ref=None)
    _seed(rig, journal=journal, intent=None)
    error = CommerceOpsError(
        "timed out waiting for the global write lock",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "wait_timeout"},
    )
    rig.lock.enter_error = error
    with pytest.raises(CommerceOpsError) as exc:
        service.recover_pending()
    assert exc.value is error
    assert rig.lock.enters == 1 and rig.lock.exits == 0 and rig.lock.held is False
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.PENDING
    assert rig.journal.mark_calls == []


def test_evidence_reads_happen_under_lock_and_decide_uses_complete_facts() -> None:
    """durable 项的全部证据读取（intent/staged/authority/metadata/audit）都在持锁时
    发生一次；成功后不重读。"""
    service, rig = _rig(clock_values=[_at(100)])
    journal, intent = _seed_durable(rig)
    summary = service.recover_pending()
    assert summary.completed == 1
    events = [name for name, _ in rig.trace]
    assert events.count("journal.get") == 1
    assert events.count("intent.get") == 1
    assert events.count("snapshot.get_staged") == 1
    assert events.count("snapshot.get") == 1
    assert events.count("metadata.get") == 1
    assert events.count("audit.get") == 1
    assert rig.audit.calls == [(_audit_for(intent, journal).event_id, True)]


def test_audit_repository_read_failure_falls_back_to_recovery_processing_error() -> None:
    service, rig = _rig(clock_values=[_at(10), _at(20)])
    journal, intent, _authority = _seed_metadata_pending(rig)
    rig.audit.get_error = ConfigurationError(
        "a stored record is corrupt", details={"reason": "corrupt_stored_record"}
    )
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "recovery_processing_error"
    assert rig.journal.store[journal.mutation_id].needs_review_reason == "recovery_processing_error"


def test_worker_and_cli_contexts_flow_through_completion() -> None:
    """恢复不改变身份重建：worker/cli context 的确定性 metadata/audit 仍正确传给 UoW。"""
    service, rig = _rig(clock_values=[_at(100)])
    snapshot = _snapshot()
    context = ExecutionContext(
        actor="system:startup-recovery",
        source=Source.WORKER,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE, Capability.ADMIN],
        request_id="req-0001",
        idempotency_key="idem-0001",
        triggered_by="bob",
    )
    intent = _intent(snapshot, mutation_id="mut-0001", context=context)
    journal = _journal(mutation_id="mut-0001", payload_ref=_payload_ref(snapshot))
    staged = _artifact(snapshot, journal.payload_ref)
    _seed(rig, journal=journal, intent=intent, staged=staged)
    summary = service.recover_pending()
    (item,) = summary.items
    assert item.status is MutationRecoveryStatus.COMPLETED
    assert item.reason_code == "ready_to_commit"
    metadata, audit_event, completed_at, held = rig.uow.resume_calls[0]
    assert metadata.changed_by == "system:startup-recovery"
    assert audit_event.actor == "system:startup-recovery"
    assert audit_event.triggered_by == "bob"
    assert completed_at == _at(100) and held is True


# ---------------------------------------------------------------------------
# 10. recover_one：单条定向恢复入口（复用 _recover_candidate，不另写恢复算法）
# ---------------------------------------------------------------------------


def test_recover_one_completes_ready_to_commit_reusing_candidate_flow() -> None:
    """recover_one 命中一条 pending 候选时复用 _recover_candidate 的完整流程：
    独立全局写锁、锁内按 id 重读、证据 + decide_recovery、resume_success、锁外
    best-effort 清理；绝不调用 list_pending；返回单条 completed item。"""
    service, rig = _rig(clock_values=[_at(100)])
    journal, intent, staged = _seed_ready(rig)
    expected_metadata = _metadata_for(intent, journal)
    expected_audit = _audit_for(intent, journal)

    item = service.recover_one(journal.mutation_id)

    assert isinstance(item, MutationRecoveryItemResult)
    assert item.status is MutationRecoveryStatus.COMPLETED
    assert item.reason_code == "ready_to_commit"
    assert item.completed_at == _at(100)
    assert item.cleanup_warning is False
    # 复用 _recover_candidate：一次锁内重读 + 一次 resume + 锁外 discard
    assert rig.journal.list_calls == 0  # 定向入口不扫描 list_pending
    events = [name for name, _ in rig.trace]
    assert events == [
        "journal.get",          # 锁外按 id 发现候选
        "lock.enter",
        "journal.get",          # 锁内重读 journal
        "intent.get",
        "snapshot.get_staged",
        "snapshot.get",
        "metadata.get",
        "audit.get",
        "promote",
        "clock.now",
        "resume",
        "lock.exit",
        "discard",
    ]
    assert rig.uow.resume_calls == [(expected_metadata, expected_audit, _at(100), True)]
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.COMPLETED
    assert rig.files.discarded == [(journal.payload_ref, False)]


def test_recover_one_matches_recover_pending_semantics_for_same_candidate() -> None:
    """同一 pending 记录经 recover_one 与 recover_pending 得到完全一致的单条结果
    （保证定向入口与全量恢复共享同一恢复实现与语义）。"""
    # 两个独立 rig，避免 recover_one 与 recover_pending 相互污染状态
    one_service, one_rig = _rig(clock_values=[_at(100)])
    _, one_intent = _seed_durable(one_rig, mutation_id="mut-0001")
    sweep_service, sweep_rig = _rig(clock_values=[_at(100)])
    _, sweep_intent = _seed_durable(sweep_rig, mutation_id="mut-0001")

    one_item = one_service.recover_one("mut-0001")
    (sweep_item,) = sweep_service.recover_pending().items

    assert one_item.status is sweep_item.status is MutationRecoveryStatus.COMPLETED
    assert one_item.reason_code == sweep_item.reason_code == "durable_complete"
    assert one_item.completed_at == sweep_item.completed_at == _at(100)
    assert one_item.cleanup_warning is sweep_item.cleanup_warning is False
    # 两条路径走同一 resume_success 复核既有 metadata/audit 后完成
    assert one_rig.uow.resume_calls == sweep_rig.uow.resume_calls
    assert one_rig.files.discarded == sweep_rig.files.discarded


def test_recover_one_not_found_raises_stable_not_found_without_lock() -> None:
    """记录不存在：抛稳定 NotFoundError，且不进入写锁、不调用 list_pending、
    不读任何证据。"""
    service, rig = _rig(clock_values=[])
    with pytest.raises(NotFoundError) as exc:
        service.recover_one("mut-does-not-exist")
    assert exc.value.details == {"field": "mutation_id", "reason": "not_found"}
    assert rig.lock.enters == 0 and rig.lock.exits == 0 and rig.lock.held is False
    assert rig.journal.list_calls == 0
    # 只有一次锁外按 id 的读取尝试；未进入任何恢复动作
    assert rig.trace == [("journal.get", False)]
    assert rig.files.promoted == [] and rig.uow.resume_calls == []
    assert rig.journal.mark_calls == []


def test_recover_one_rejects_invalid_mutation_id_before_any_read() -> None:
    """mutation_id 严格清洗：非字符串 / 空 / 纯空白 / 含控制字符 → InvalidArgumentError，
    在按 id 读取与写锁之前直接拒绝。"""
    service, rig = _rig(clock_values=[])
    for bad in (None, "", "   ", "mut\n0001", "mut\x00x", 123):
        with pytest.raises(InvalidArgumentError) as exc:
            service.recover_one(bad)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "mutation_id"
    assert rig.lock.enters == 0 and rig.lock.exits == 0 and rig.lock.held is False
    assert rig.journal.list_calls == 0
    assert rig.trace == []  # 校验失败 → 零读取、零锁、零写入


def test_recover_one_concurrent_terminal_between_discovery_and_lock_is_skipped() -> None:
    """并发终态代表例：候选在锁外按 id 发现后、锁内重读前已被另一合规执行者转为
    终态 → skipped/already_resolved，不重读证据、不重复写、零时钟。"""
    service, rig = _rig(clock_values=[])
    journal, intent, staged = _seed_ready(rig)
    resolved = journal.mark_completed(completed_at=_at(5))
    call = {"count": 0}

    def racing_get(mutation_id: str) -> MutationJournalRecord | None:
        call["count"] += 1
        held = rig.lock.held
        if call["count"] == 1:
            assert held is False  # 锁外发现
            result: MutationJournalRecord | None = rig.journal.store.get(mutation_id)  # 仍 pending
        else:
            assert held is True  # 锁内重读
            result = resolved  # 已是另一执行者的终态
        rig.trace.append(("journal.get", held))
        return result

    rig.journal.get = racing_get  # type: ignore[method-assign]
    item = service.recover_one(journal.mutation_id)

    assert item.status is MutationRecoveryStatus.SKIPPED
    assert item.reason_code == "already_resolved"
    assert item.completed_at is None
    assert item.cleanup_warning is False
    # 锁外按 id 发现一次 + 锁内重读一次；之后直接结束：不重读证据、零时钟
    assert call["count"] == 2
    events = [name for name, _ in rig.trace]
    assert events == ["journal.get", "lock.enter", "journal.get", "lock.exit"]
    assert "intent.get" not in events and "snapshot.get" not in events
    assert rig.clock.calls == []
    assert rig.files.promoted == [] and rig.uow.resume_calls == []
    assert rig.journal.mark_calls == [] and rig.files.discarded == []
    # 本服务零写入：终态视图原样保留、存储仍为另一执行者写入前的 pending（本服务未触碰）
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.PENDING


def test_recover_one_terminal_already_persisted_is_skipped_without_rewrite() -> None:
    """记录已是终态（不再 pending）：skipped/already_resolved，不重读证据、不重复写。"""
    service, rig = _rig(clock_values=[])
    journal, intent, staged = _seed_ready(rig)
    rig.journal.store[journal.mutation_id] = journal.mark_completed(completed_at=_at(5))

    item = service.recover_one(journal.mutation_id)

    assert item.status is MutationRecoveryStatus.SKIPPED
    assert item.reason_code == "already_resolved"
    events = [name for name, _ in rig.trace]
    assert events == [
        "journal.get",
        "lock.enter",
        "journal.get",
        "lock.exit",
    ]
    assert rig.files.promoted == [] and rig.uow.resume_calls == []
    assert rig.journal.mark_calls == [] and rig.files.discarded == []
    assert rig.journal.store[journal.mutation_id].status is MutationStatus.COMPLETED  # 原样保留


def test_recover_one_needs_review_and_fail_fast_match_recover_pending() -> None:
    """pending 冲突语义与未知异常 fail-fast 语义与 recover_pending 逐条处理一致。"""
    # needs_review：staged 内容哈希冲突 → 稳定 reason 标记，冲突证据保留
    service, rig = _rig(clock_values=[_at(50)])
    journal, intent, staged = _seed_ready(rig)
    conflicting = StagedRevisionArtifact(
        payload_ref=journal.payload_ref,
        product_key=intent.product_key,
        revision_id=intent.revision_id,
        product_sha256="b" * 64,
        media_manifest_sha256=intent.media_manifest_sha256,
    )
    rig.files.staged[journal.payload_ref] = conflicting
    item = service.recover_one(journal.mutation_id)
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "staged_hash_conflict"
    stored = rig.journal.store[journal.mutation_id]
    assert stored.status is MutationStatus.NEEDS_REVIEW
    assert stored.needs_review_reason == "staged_hash_conflict"
    assert rig.journal.mark_calls == [(journal.mutation_id, "staged_hash_conflict", _at(50), True)]
    assert rig.files.discarded == []
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False

    # fail-fast：未知非 CommerceOpsError 直接传播，锁已释放、不标记不清理
    service2, rig2 = _rig(clock_values=[])
    journal2, _intent2, _staged2 = _seed_ready(rig2)
    rig2.intents.error_for[journal2.mutation_id] = RuntimeError("boom-recover-one")
    with pytest.raises(RuntimeError) as exc:
        service2.recover_one(journal2.mutation_id)
    assert "boom-recover-one" in str(exc.value)
    assert rig2.journal.store[journal2.mutation_id].status is MutationStatus.PENDING
    assert rig2.journal.mark_calls == []
    assert rig2.files.discarded == []
    assert rig2.lock.enters == 1 and rig2.lock.exits == 1 and rig2.lock.held is False
