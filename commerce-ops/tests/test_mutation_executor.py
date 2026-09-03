"""S1-04C Mutation 正常提交执行器测试（application/mutation/executor.py）。

覆盖（全部为纯内存 fake，按调用序列断言）：

- 公共导出：``MutationExecutor`` 与四个最小 runtime_checkable Port
  （``MutationWriteLock`` / ``MutationWriteGate`` / ``MutationPreconditionChecker`` /
  ``MutationClock``）从 ``application.mutation`` 公共面导出；executor 只导入
  标准库与既有 Application DTO/Protocol，绝不导入 infrastructure / SQLite / Files
  实现 / 锁或门禁具体实现（AST 导入审计）。
- 成功链：锁外唯一零 IO ``plan``；锁内 Capability → 维护门禁 → 幂等判定 →
  线性 Revision 重查 → 业务 precondition → create_pending（先于任何文件写入）→
  stage（与 plan 严格相等）→ promote → 确定性完成 Audit/RevisionMetadata →
  finalize_success；锁释放后 best-effort discard_staged。Web/CLI/Worker 三种来源。
- 授权与实时门禁失败零写：缺 ``product.write`` → ``PermissionDeniedError``；
  维护只读拒绝在持锁时实时发生；任一失败不产生 pending/journal/stage/promote。
- 线性 Revision 乐观并发：首版要求 latest=None、非首版要求
  latest(product_key/revision_id/revision_number) == 请求(product_key/
  parent_revision_id/revision_number-1)；冲突零写。
- 幂等与终态重放：mutation_id 与非空 idempotency_key 同时覆盖；既有记录必须有
  immutable intent 且与请求持久语义完全一致（含 record 的 mutation_id /
  operation / idempotency_key 与 intent 一致、payload_ref 非空且等于
  planned.payload_ref），否则按冲突来源 fail-closed（``ConflictError`` /
  ``ConfigurationError``）；completed/needs_review 返回
  ``replayed=True`` 终态；pending 明确抛 ``InvalidStateError`` 留给恢复服务；
  重放不重复 stage/promote/finalize、不读时钟；重放早于线性 Revision 检查
  （头部已被后继修订占据时重放仍成功）。
- 阶段故障证据保留：stage 与 plan 不一致 → 不 promote；create_pending 返回的
  pending 必须与调用时 journal 完全相等（字段被改写一律 ``InvalidStateError``
  ``invalid_pending_result``，不得 stage）；promote/finalize/clock
  失败 → 保留 pending + staged 证据、不伪造 completed、不主动删除 staging；
  create_pending 成功后才 stage；cleanup 失败不得把已完成结果改成失败、不重写
  journal/audit。
- 显式时钟 fail-closed：返回非 datetime / naive / 早于 created_at / 抛错一律
  稳定错误；成功路径结果携带显式时钟确定的 completed_at。
- 锁语义：失败路径全部释放锁；锁获取失败原样传播；``wait_seconds`` 写入结果
  （有限非负，负值/NaN fail-closed）。
- 错误公开安全：executor 抛出的错误不含任何动态 token / 内容 / 路径 / 异常 repr。

本测试只用内存对象与模块源码 AST 静态检查，不执行任何 IO；不读取或写入任何
正式 data root、workspace、state、secrets、日志或媒体文件；不使用
``except Exception/pass``、条件 skip 或 monkeypatch 掉核心不变量。
"""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import importlib
import json
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    MutationJournalRecord,
    MutationStatus,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionSnapshot,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.mutation import (
    MutationClock,
    MutationExecutor,
    MutationIntent,
    MutationPreconditionChecker,
    MutationRequest,
    MutationUnitOfWork,
    MutationWriteGate,
    MutationWriteLock,
    build_completion_audit_event,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_EXECUTOR_PATH = _SRC / "commerce_ops" / "application" / "mutation" / "executor.py"

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
_NAIVE = dt.datetime(2026, 1, 1, 0, 0, 0)

_MANIFEST = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")


def _fixed_time(seconds: int = 0) -> dt.datetime:
    return _T0 + dt.timedelta(seconds=seconds)


def _product_json(product_key: str, title: str = "Calcetines algodón", price: int = 5990) -> bytes:
    return json.dumps(
        {"product_key": product_key, "title": title, "price": price},
        ensure_ascii=False,
    ).encode("utf-8")


def _snapshot(product_key: str = "cal-0001", revision_id: str = "rev-0001") -> RevisionSnapshot:
    return RevisionSnapshot(
        product_key=product_key,
        revision_id=revision_id,
        product_json=_product_json(product_key),
        media_manifest_json=_MANIFEST,
    )


def _context(
    *,
    actor: str = "alice",
    source: Source = Source.WEB,
    capabilities: tuple[Capability, ...] = (Capability.READ, Capability.PRODUCT_WRITE),
    request_id: str | None = "req-0001",
    idempotency_key: str | None = None,
    triggered_by: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=list(capabilities),
        request_id=request_id,
        idempotency_key=idempotency_key,
        triggered_by=triggered_by,
    )


def _request(
    *,
    mutation_id: str = "mut-0001",
    operation: str = "product.apply",
    context: ExecutionContext | None = None,
    snapshot: RevisionSnapshot | None = None,
    revision_number: int = 1,
    parent_revision_id: str | None = None,
    change_reason: str | None = "Actualizar producto",
    restored_from_revision_id: str | None = None,
) -> MutationRequest:
    return MutationRequest(
        mutation_id=mutation_id,
        operation=operation,
        context=context if context is not None else _context(),
        snapshot=snapshot if snapshot is not None else _snapshot(),
        revision_number=revision_number,
        parent_revision_id=parent_revision_id,
        change_reason=change_reason,
        restored_from_revision_id=restored_from_revision_id,
    )


def _second_request(
    *, mutation_id: str = "mut-0002", context: ExecutionContext | None = None, **overrides: Any
) -> MutationRequest:
    kwargs = dict(overrides)
    kwargs.setdefault("mutation_id", mutation_id)
    kwargs.setdefault("snapshot", _snapshot(revision_id="rev-0002"))
    kwargs.setdefault("revision_number", 2)
    kwargs.setdefault("parent_revision_id", "rev-0001")
    kwargs.setdefault("change_reason", "Actualizar precio")
    return _request(**kwargs)


def _journal_record(
    *,
    mutation_id: str = "mut-0001",
    operation: str = "product.apply",
    status: MutationStatus = MutationStatus.PENDING,
    idempotency_key: str | None = None,
    payload_ref: str | None = "stage-0001",
    created_at: dt.datetime | None = None,
    updated_at: dt.datetime | None = None,
    completed_at: dt.datetime | None = None,
    needs_review_reason: str | None = None,
) -> MutationJournalRecord:
    created = created_at if created_at is not None else _T0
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


def _metadata_seed(
    *,
    revision_id: str = "rev-0001",
    product_key: str = "cal-0001",
    revision_number: int = 1,
    parent_revision_id: str | None = None,
    mutation_id: str = "seed-mut",
) -> RevisionMetadata:
    return RevisionMetadata(
        revision_id=revision_id,
        product_key=product_key,
        revision_number=revision_number,
        parent_revision_id=parent_revision_id,
        product_sha256="a" * 64,
        media_manifest_sha256="a" * 64,
        mutation_id=mutation_id,
        changed_by="seeder",
        change_reason="seed",
        restored_from_revision_id=None,
        created_at=_T0,
    )


# ---------------------------------------------------------------------------
# 纯内存 fake（全部为类方法形式，保证 runtime_checkable isinstance 成立）
# ---------------------------------------------------------------------------


class _FakeWriteLock:
    def __init__(self, trace: list[tuple[str, object]], wait_seconds: float = 0.0) -> None:
        self.trace = trace
        self._wait_seconds = wait_seconds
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
        return self._wait_seconds


class _FakeWriteGate:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.error: CommerceOpsError | None = None
        self.calls: list[tuple[ExecutionContext, str, bool]] = []

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        held = self.probe()
        self.calls.append((context, operation, held))
        self.trace.append(("gate", held))
        if self.error is not None:
            raise self.error


class _FakeClock:
    def __init__(self, trace: list[tuple[str, object]], probe: Any, values: list[object]) -> None:
        self.trace = trace
        self.probe = probe
        self._values = list(values)
        self.calls: list[tuple[object, bool]] = []

    def now(self) -> object:
        if not self._values:
            raise AssertionError("unexpected clock read during this execution path")
        value = self._values.pop(0)
        held = self.probe()
        self.calls.append((value, held))
        self.trace.append(("clock.now", held))
        if isinstance(value, BaseException):
            raise value
        return value


class _FakeJournalRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any, store: dict[str, MutationJournalRecord]) -> None:
        self.trace = trace
        self.probe = probe
        self.store = store

    def create(self, record: MutationJournalRecord) -> MutationJournalRecord:
        self.store[record.mutation_id] = record
        return record

    def get(self, mutation_id: str) -> MutationJournalRecord | None:
        held = self.probe()
        self.trace.append(("journal.get", held))
        return self.store.get(mutation_id)

    def get_by_idempotency_key(self, idempotency_key: str) -> MutationJournalRecord | None:
        held = self.probe()
        self.trace.append(("journal.key", held))
        for record in self.store.values():
            if record.idempotency_key == idempotency_key:
                return record
        return None

    def list_pending(self) -> list[MutationJournalRecord]:
        return [r for r in self.store.values() if r.status is MutationStatus.PENDING]

    def mark_completed(self, mutation_id: str, *, completed_at: dt.datetime) -> MutationJournalRecord:
        record = self.store[mutation_id]
        completed = record.mark_completed(completed_at=completed_at)
        self.store[mutation_id] = completed
        return completed

    def mark_needs_review(self, mutation_id: str, *, reason: str, at: dt.datetime) -> MutationJournalRecord:
        record = self.store[mutation_id]
        reviewed = record.mark_needs_review(reason=reason, at=at)
        self.store[mutation_id] = reviewed
        return reviewed


class _FakeUnitOfWork:
    """同时满足 MutationIntentRepository（get）与 MutationUnitOfWork 两个 Port。"""

    def __init__(
        self,
        trace: list[tuple[str, object]],
        probe: Any,
        store: dict[str, MutationJournalRecord],
    ) -> None:
        self.trace = trace
        self.probe = probe
        self.store = store
        self.intents: dict[str, MutationIntent] = {}
        self.create_error: CommerceOpsError | None = None
        self.finalize_error: CommerceOpsError | None = None
        self.bad_create_result = False
        self.bad_finalize_result = False
        self.pending_rewrite: Callable[[MutationJournalRecord], MutationJournalRecord] | None = None
        self.create_calls: list[tuple[MutationIntent, MutationJournalRecord, StagedRevisionArtifact, bool]] = []
        self.finalize_calls: list[tuple[RevisionMetadata, AuditEvent, dt.datetime, bool]] = []
        self.metadata_written: list[RevisionMetadata] = []
        self.audit_written: list[AuditEvent] = []

    def get(self, mutation_id: str) -> MutationIntent | None:
        return self.intents.get(mutation_id)

    def create_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
    ) -> MutationJournalRecord:
        held = self.probe()
        self.create_calls.append((intent, journal, artifact, held))
        self.trace.append(("create_pending", held))
        if self.create_error is not None:
            raise self.create_error
        self.intents[journal.mutation_id] = intent
        self.store[journal.mutation_id] = journal
        if self.bad_create_result:
            return journal.mark_completed(completed_at=journal.created_at)
        if self.pending_rewrite is not None:
            rewritten = self.pending_rewrite(journal)
            self.store[rewritten.mutation_id] = rewritten
            return rewritten
        return journal

    def finalize_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> MutationJournalRecord:
        held = self.probe()
        self.finalize_calls.append((metadata, audit_event, completed_at, held))
        self.trace.append(("finalize", held))
        if self.finalize_error is not None:
            raise self.finalize_error
        pending = self.store[metadata.mutation_id]
        completed = pending.mark_completed(completed_at=completed_at)
        if self.bad_finalize_result:
            return pending
        self.store[metadata.mutation_id] = completed
        self.metadata_written.append(metadata)
        self.audit_written.append(audit_event)
        return completed


def _payload_ref(snapshot: RevisionSnapshot) -> str:
    digest = hashlib.sha256(f"{snapshot.product_key}\0{snapshot.revision_id}".encode("utf-8")).hexdigest()
    return f"stage-{digest}"


class _FakeFileRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.plan_error: CommerceOpsError | None = None
        self.stage_error: CommerceOpsError | None = None
        self.stage_override = False
        self.promote_error: CommerceOpsError | None = None
        self.discard_error: CommerceOpsError | None = None
        self.plans: list[bool] = []
        self.stages: list[tuple[RevisionSnapshot, bool]] = []
        self.promoted: list[tuple[StagedRevisionArtifact, bool]] = []
        self.discarded: list[tuple[str, bool]] = []
        self._authority: dict[tuple[str, str], StagedRevisionArtifact] = {}

    def plan(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        held = self.probe()
        self.plans.append(held)
        self.trace.append(("plan", held))
        if self.plan_error is not None:
            raise self.plan_error
        return self._artifact(snapshot, _payload_ref(snapshot))

    def _artifact(self, snapshot: RevisionSnapshot, payload_ref: str) -> StagedRevisionArtifact:
        return StagedRevisionArtifact(
            payload_ref=payload_ref,
            product_key=snapshot.product_key,
            revision_id=snapshot.revision_id,
            product_sha256=snapshot.product_sha256,
            media_manifest_sha256=snapshot.media_manifest_sha256,
        )

    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        held = self.probe()
        self.stages.append((snapshot, held))
        self.trace.append(("stage", held))
        if self.stage_error is not None:
            raise self.stage_error
        if self.stage_override:
            return self._artifact(snapshot, "stage-override-0001")
        return self._artifact(snapshot, _payload_ref(snapshot))

    def promote(self, artifact: StagedRevisionArtifact) -> None:
        held = self.probe()
        self.promoted.append((artifact, held))
        self.trace.append(("promote", held))
        if self.promote_error is not None:
            raise self.promote_error
        self._authority[(artifact.product_key, artifact.revision_id)] = artifact

    def discard_staged(self, payload_ref: str) -> None:
        held = self.probe()
        self.discarded.append((payload_ref, held))
        self.trace.append(("discard", held))
        if self.discard_error is not None:
            raise self.discard_error

    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None:
        return None

    def get(self, product_key: str, revision_id: str) -> RevisionSnapshot | None:
        return None


class _FakeRevisionRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self._by_id: dict[str, RevisionMetadata] = {}

    def create(self, metadata: RevisionMetadata) -> None:
        self._by_id[metadata.revision_id] = metadata

    def get(self, revision_id: str) -> RevisionMetadata | None:
        return self._by_id.get(revision_id)

    def latest(self, product_key: str) -> RevisionMetadata | None:
        held = self.probe()
        self.trace.append(("latest", held))
        candidates = [
            m for m in self._by_id.values() if m.product_key == product_key
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda m: m.revision_number)

    def list_for_product(self, product_key: str, *, limit: int | None = None) -> list[RevisionMetadata]:
        ordered = sorted(
            (m for m in self._by_id.values() if m.product_key == product_key),
            key=lambda m: m.revision_number,
            reverse=True,
        )
        if limit is not None:
            return ordered[:limit]
        return ordered


class _FakePreconditionChecker:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.error: CommerceOpsError | None = None
        self.calls: list[tuple[MutationRequest, RevisionMetadata | None, bool]] = []

    def check(self, request: MutationRequest, latest: RevisionMetadata | None) -> None:
        held = self.probe()
        self.calls.append((request, latest, held))
        self.trace.append(("precondition", held))
        if self.error is not None:
            raise self.error


def _build_rig() -> tuple[MutationExecutor, SimpleNamespace]:
    trace: list[tuple[str, object]] = []
    lock = _FakeWriteLock(trace)
    probe = lambda: lock.held
    gate = _FakeWriteGate(trace, probe)
    clock = _FakeClock(trace, probe, [_fixed_time(seconds=10), _fixed_time(seconds=20)])
    store: dict[str, MutationJournalRecord] = {}
    journal = _FakeJournalRepository(trace, probe, store)
    uow = _FakeUnitOfWork(trace, probe, store)
    files = _FakeFileRepository(trace, probe)
    revisions = _FakeRevisionRepository(trace, probe)
    precondition = _FakePreconditionChecker(trace, probe)
    executor = MutationExecutor(
        write_lock=lock,
        maintenance_gate=gate,
        journal_repository=journal,
        intent_repository=uow,
        revision_metadata_repository=revisions,
        snapshot_repository=files,
        unit_of_work=uow,
        precondition_checker=precondition,
        clock=clock,
    )
    rig = SimpleNamespace(
        executor=executor,
        lock=lock,
        gate=gate,
        clock=clock,
        journal=journal,
        uow=uow,
        files=files,
        revisions=revisions,
        precondition=precondition,
        trace=trace,
    )
    return executor, rig


def _stored_journal(
    request: MutationRequest,
    *,
    status: MutationStatus = MutationStatus.COMPLETED,
    **field_overrides: object,
) -> MutationJournalRecord:
    """构造与 request 持久语义一致的存储记录（用于幂等预置）。"""
    created = _fixed_time(seconds=5)
    completed = _fixed_time(seconds=6)
    values: dict[str, object] = {
        "mutation_id": request.mutation_id,
        "operation": request.operation,
        "status": status,
        "idempotency_key": request.context.idempotency_key,
        "payload_ref": _payload_ref(request.snapshot),
        "created_at": created,
        "updated_at": completed,
        "completed_at": completed if status is MutationStatus.COMPLETED else None,
    }
    values.update(field_overrides)
    return _journal_record(**values)  # type: ignore[arg-type]


def _seed(rig: SimpleNamespace, journal: MutationJournalRecord, intent: MutationIntent | None) -> None:
    rig.journal.store[journal.mutation_id] = journal
    if intent is not None:
        rig.uow.intents[journal.mutation_id] = intent


def _no_durable_writes(rig: SimpleNamespace) -> None:
    """断言失败路径没有产生 pending/journal、stage/promote/discard 或 finalize。

    不在此断言时钟读取次数：门禁/Revision/precondition 失败发生在时钟之前（应
    零读取，由各测试单独断言），而时钟自身 fail-closed 用例确实发生过一次读取。
    """
    assert rig.journal.store == {}
    assert rig.uow.intents == {}
    assert rig.uow.create_calls == []
    assert rig.uow.finalize_calls == []
    assert rig.files.stages == []
    assert rig.files.promoted == []
    assert rig.files.discarded == []


def _no_stage_or_promote(rig: SimpleNamespace) -> None:
    assert rig.files.stages == []
    assert rig.files.promoted == []
    assert rig.files.discarded == []


# ---------------------------------------------------------------------------
# 1. 公共导出与模块依赖纪律
# ---------------------------------------------------------------------------


def test_executor_symbols_exported_from_mutation_public_surface() -> None:
    import commerce_ops.application.mutation as mutation

    for name in (
        "MutationExecutor",
        "MutationWriteLock",
        "MutationWriteGate",
        "MutationPreconditionChecker",
        "MutationClock",
    ):
        assert name in mutation.__all__
        assert getattr(mutation, name) is getattr(importlib.import_module("commerce_ops.application.mutation.executor"), name)


def test_executor_module_adds_no_third_party_modules() -> None:
    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.mutation.executor")
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []


def test_executor_imports_only_stdlib_and_application_dto_protocols() -> None:
    """AST 导入审计：executor 只允许标准库 / 既有 Application DTO/Protocol 包。"""
    tree = ast.parse(_EXECUTOR_PATH.read_text(encoding="utf-8"), filename=str(_EXECUTOR_PATH))
    allowed_prefixes = (
        "commerce_ops.application.contracts",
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


def test_executor_ports_are_runtime_checkable_protocols() -> None:
    import typing

    from commerce_ops.application.mutation.executor import (
        MutationClock,
        MutationPreconditionChecker,
        MutationWriteGate,
        MutationWriteLock,
    )

    for protocol in (MutationWriteLock, MutationWriteGate, MutationPreconditionChecker, MutationClock):
        assert isinstance(protocol, type)
        assert issubclass(protocol, typing.Protocol)
        assert getattr(protocol, "_is_protocol", False)
        assert getattr(protocol, "_is_runtime_protocol", False)


def test_real_shaped_objects_conform_to_ports() -> None:
    """类方法形态的对象（与 GlobalWriteLock / MaintenanceWriteGate 同形状）conform。"""
    from commerce_ops.application.mutation.executor import (
        MutationClock,
        MutationPreconditionChecker,
        MutationWriteGate,
        MutationWriteLock,
    )

    assert isinstance(_FakeWriteLock([]), MutationWriteLock)
    assert isinstance(_FakeWriteGate([], lambda: False), MutationWriteGate)
    assert isinstance(_FakePreconditionChecker([], lambda: False), MutationPreconditionChecker)
    assert isinstance(_FakeClock([], lambda: False, []), MutationClock)
    assert isinstance(_FakeJournalRepository([], lambda: False, {}), _FakeJournalRepository)


def test_executor_constructor_rejects_wrong_dependency_types() -> None:
    _, rig = _build_rig()
    fields = (
        "write_lock",
        "maintenance_gate",
        "journal_repository",
        "intent_repository",
        "revision_metadata_repository",
        "snapshot_repository",
        "unit_of_work",
        "precondition_checker",
        "clock",
    )
    for field in fields:
        kwargs = {
            "write_lock": rig.lock,
            "maintenance_gate": rig.gate,
            "journal_repository": rig.journal,
            "intent_repository": rig.uow,
            "revision_metadata_repository": rig.revisions,
            "snapshot_repository": rig.files,
            "unit_of_work": rig.uow,
            "precondition_checker": rig.precondition,
            "clock": rig.clock,
        }
        kwargs[field] = object()  # type: ignore[assignment]
        with pytest.raises(InvalidArgumentError) as exc:
            MutationExecutor(**kwargs)  # type: ignore[arg-type]
        assert exc.value.details["field"] == field
        assert exc.value.details["reason"] == "invalid_type"


def test_execute_rejects_unvalidated_input() -> None:
    _, rig = _build_rig()
    with pytest.raises(InvalidArgumentError) as exc:
        rig.executor.execute({"not": "a request"})  # type: ignore[arg-type]
    assert exc.value.details == {"field": "request", "reason": "invalid_type"}


# ---------------------------------------------------------------------------
# 2. 成功链：顺序 / 持锁范围 / 结果字段
# ---------------------------------------------------------------------------


def test_success_chain_order_and_lock_discipline() -> None:
    _, rig = _build_rig()
    request = _request()
    result = rig.executor.execute(request)
    assert result.replayed is False
    assert result.status is MutationStatus.COMPLETED
    expected_trace = [
        ("plan", False),  # 锁外唯一零 IO 计算
        ("lock.enter", None),
        ("gate", True),
        ("journal.get", True),
        ("latest", True),
        ("precondition", True),
        ("clock.now", True),  # created_at
        ("create_pending", True),
        ("stage", True),  # create_pending 之后才允许文件写入
        ("promote", True),
        ("clock.now", True),  # completed_at
        ("finalize", True),
        ("lock.exit", None),
        ("discard", False),  # 锁释放后 best-effort 清理
    ]
    assert rig.trace == expected_trace
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False
    assert rig.files.plans == [False]


def test_success_with_idempotency_key_queries_key_port() -> None:
    _, rig = _build_rig()
    context = _context(idempotency_key="ik-0001")
    result = rig.executor.execute(_request(context=context))
    assert result.replayed is False
    events = [name for name, _ in rig.trace]
    assert events.index("journal.get") < events.index("journal.key")
    assert events.index("journal.key") < events.index("latest")


@pytest.mark.parametrize(
    ("source", "actor", "triggered_by"),
    [
        (Source.WEB, "alice", None),
        (Source.CLI, "alice", None),
        (Source.WORKER, "system:nightly-sync", "alice"),
    ],
)
def test_success_for_each_entry_source(source: Source, actor: str, triggered_by: str | None) -> None:
    _, rig = _build_rig()
    context = _context(source=source, actor=actor, triggered_by=triggered_by)
    result = rig.executor.execute(_request(context=context))
    assert result.status is MutationStatus.COMPLETED
    assert result.replayed is False
    completed = rig.journal.store["mut-0001"]
    assert completed.status is MutationStatus.COMPLETED


def test_success_result_carries_identities_wait_and_clocked_completion() -> None:
    _, rig = _build_rig()
    rig.lock._wait_seconds = 0.25  # type: ignore[attr-defined]
    result = rig.executor.execute(_request())
    assert result.mutation_id == "mut-0001"
    assert result.operation == "product.apply"
    assert result.product_key == "cal-0001"
    assert result.revision_id == "rev-0001"
    assert result.status is MutationStatus.COMPLETED
    assert result.replayed is False
    assert result.lock_wait_seconds == 0.25
    assert result.completed_at == _fixed_time(seconds=20)
    public = result.to_public()
    assert public["status"] == "completed"
    assert public["replayed"] is False
    assert public["completed_at"] == "2026-01-01T00:00:20+00:00"


def test_success_persists_intent_metadata_and_deterministic_audit() -> None:
    _, rig = _build_rig()
    request = _request()
    result = rig.executor.execute(request)
    created = _fixed_time(seconds=10)
    completed = _fixed_time(seconds=20)
    assert result.completed_at == completed

    pending = _journal_record(
        mutation_id="mut-0001",
        operation="product.apply",
        payload_ref=_payload_ref(request.snapshot),
        created_at=created,
    )
    intent = request.to_intent()
    assert rig.uow.intents["mut-0001"] == intent
    assert rig.uow.metadata_written == [
        RevisionMetadata(
            revision_id="rev-0001",
            product_key="cal-0001",
            revision_number=1,
            parent_revision_id=None,
            product_sha256=intent.product_sha256,
            media_manifest_sha256=intent.media_manifest_sha256,
            mutation_id="mut-0001",
            changed_by="alice",
            change_reason="Actualizar producto",
            restored_from_revision_id=None,
            created_at=created,
        )
    ]
    assert rig.uow.audit_written == [build_completion_audit_event(intent, pending)]
    stored = rig.journal.store["mut-0001"]
    assert stored.status is MutationStatus.COMPLETED
    assert stored.completed_at == completed
    assert rig.files.promoted == [(_payload_ref_snapshot(request.snapshot), True)]
    assert rig.files.discarded == [(_payload_ref(request.snapshot), False)]


def _payload_ref_snapshot(snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
    return StagedRevisionArtifact(
        payload_ref=_payload_ref(snapshot),
        product_key=snapshot.product_key,
        revision_id=snapshot.revision_id,
        product_sha256=snapshot.product_sha256,
        media_manifest_sha256=snapshot.media_manifest_sha256,
    )


def test_second_revision_chains_from_latest_under_lock() -> None:
    _, rig = _build_rig()
    rig.revisions.create(_metadata_seed(revision_id="rev-0001", revision_number=1))
    request = _second_request()
    result = rig.executor.execute(request)
    assert result.status is MutationStatus.COMPLETED
    # precondition 收到的是持锁时重查的 latest
    latest = rig.revisions.latest("cal-0001")
    assert rig.precondition.calls == [(request, latest, True)]
    assert rig.files.promoted[0][0].revision_id == "rev-0002"


# ---------------------------------------------------------------------------
# 3. 授权 / 维护门禁 / precondition 失败零写
# ---------------------------------------------------------------------------


def test_missing_product_write_capability_denied_before_any_gate_or_write() -> None:
    _, rig = _build_rig()
    context = _context(capabilities=(Capability.READ,))
    with pytest.raises(PermissionDeniedError) as exc:
        rig.executor.execute(_request(context=context))
    assert exc.value.details == {"reason": "product_write_required"}
    assert rig.gate.calls == []  # Capability 检查先于门禁
    _no_durable_writes(rig)
    assert rig.clock.calls == []
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False


def test_maintenance_gate_denial_happens_under_lock_with_zero_writes() -> None:
    _, rig = _build_rig()
    error = PermissionDeniedError(
        "operation is not allowed while the system is in maintenance read-only mode",
        details={"reason": "maintenance_read_only"},
    )
    rig.gate.error = error
    request = _request()
    with pytest.raises(PermissionDeniedError) as exc:
        rig.executor.execute(request)
    assert exc.value is error
    assert rig.gate.calls == [(request.context, "product.apply", True)]  # 持锁实时门禁
    _no_durable_writes(rig)
    assert rig.lock.exits == 1


def test_first_revision_conflicts_when_latest_already_exists() -> None:
    _, rig = _build_rig()
    rig.revisions.create(_metadata_seed(revision_id="rev-0001", revision_number=1))
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(_request(snapshot=_snapshot(revision_id="rev-0009")))
    assert exc.value.details == {"reason": "latest_revision_exists"}
    _no_durable_writes(rig)


def test_non_first_revision_conflicts_when_no_latest_exists() -> None:
    _, rig = _build_rig()
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(_second_request())
    assert exc.value.details == {"reason": "parent_revision_missing"}
    _no_durable_writes(rig)


def test_stale_parent_revision_is_rejected_optimistically() -> None:
    _, rig = _build_rig()
    rig.revisions.create(_metadata_seed(revision_id="rev-0001", revision_number=1))
    rig.revisions.create(_metadata_seed(revision_id="rev-0002", revision_number=2, parent_revision_id="rev-0001"))
    request = _second_request()  # 仍声明 parent=rev-0001 / number=2，但 head 已到 rev-0002
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "revision_chain_mismatch"}
    _no_durable_writes(rig)
    assert rig.lock.exits == 1


def test_business_precondition_failure_blocks_pending_and_files() -> None:
    _, rig = _build_rig()
    error = InvalidStateError(
        "business precondition failed",
        details={"reason": "change_reason_required"},
    )
    rig.precondition.error = error
    request = _request(change_reason=None)
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(request)
    assert exc.value is error
    assert rig.precondition.calls == [(request, None, True)]
    _no_durable_writes(rig)


# ---------------------------------------------------------------------------
# 4. 幂等 / 冲突 / 终态重放 / pending
# ---------------------------------------------------------------------------


def test_replay_of_completed_mutation_returns_terminal_replayed_result() -> None:
    _, rig = _build_rig()
    request = _request(context=_context(idempotency_key="ik-0001"))
    first = rig.executor.execute(request)
    assert first.replayed is False
    first_completed = rig.journal.store["mut-0001"]
    # 第二次完全相同请求：零时钟读取、不重复 stage/promote/finalize
    second = rig.executor.execute(request)
    assert second.replayed is True
    assert second.status is MutationStatus.COMPLETED
    assert second.completed_at == first.completed_at
    assert second.mutation_id == "mut-0001"
    assert len(rig.clock.calls) == 2  # 两次执行共两次时钟读取 → 重放路径零时钟读取
    assert rig.lock.exits == 2
    assert len(rig.files.stages) == 1
    assert len(rig.files.promoted) == 1
    assert len(rig.uow.create_calls) == 1
    assert len(rig.uow.finalize_calls) == 1
    assert rig.journal.store["mut-0001"] is first_completed
    assert rig.gate.calls[1][2] is True  # 重放仍实时经过门禁且持锁


def test_replay_is_resolved_before_linear_revision_recheck() -> None:
    """已完成重放先于 Revision 重查：即便头部已被后继修订占据仍返回 replayed。"""
    _, rig = _build_rig()
    rig.revisions.create(_metadata_seed(revision_id="rev-0001", revision_number=1))
    request = _second_request()
    rig.executor.execute(request)  # 提交 rev-0002
    # 另一条 mutation 已把 head 推到 rev-0003
    rig.revisions.create(_metadata_seed(revision_id="rev-0003", revision_number=3, parent_revision_id="rev-0002"))
    replay = rig.executor.execute(request)
    assert replay.replayed is True
    assert replay.status is MutationStatus.COMPLETED
    assert len(rig.files.promoted) == 1  # 未重复 promote


def test_replay_of_needs_review_returns_terminal_needs_review_result() -> None:
    _, rig = _build_rig()
    request = _request()
    intent = request.to_intent()
    journal = _journal_record(
        mutation_id="mut-0001",
        operation="product.apply",
        status=MutationStatus.NEEDS_REVIEW,
        idempotency_key=None,
        payload_ref=_payload_ref(request.snapshot),
        needs_review_reason="conflicting_evidence",
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, intent)
    result = rig.executor.execute(request)
    assert result.replayed is True
    assert result.status is MutationStatus.NEEDS_REVIEW
    assert result.completed_at is None
    _no_stage_or_promote(rig)


def test_pending_record_raises_invalid_state_for_recovery_service() -> None:
    _, rig = _build_rig()
    request = _request()
    journal = _journal_record(
        mutation_id="mut-0001",
        operation="product.apply",
        status=MutationStatus.PENDING,
        idempotency_key=None,
        payload_ref=_payload_ref(request.snapshot),
        created_at=_fixed_time(seconds=5),
    )
    _seed(rig, journal, request.to_intent())
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "pending_recovery_required"}
    _no_stage_or_promote(rig)
    assert rig.files.discarded == []


def test_same_mutation_id_with_different_semantics_conflicts() -> None:
    _, rig = _build_rig()
    request = _request()
    other = _request(snapshot=_snapshot(product_key="pk-9999", revision_id="rev-0100"))
    journal = _journal_record(
        mutation_id="mut-0001",
        status=MutationStatus.COMPLETED,
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, other.to_intent())
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "duplicate_mutation_id"}
    _no_stage_or_promote(rig)


def test_same_idempotency_key_with_different_mutation_conflicts() -> None:
    _, rig = _build_rig()
    other = _request(mutation_id="mut-0099", context=_context(idempotency_key="ik-77"))
    journal = _journal_record(
        mutation_id="mut-0099",
        idempotency_key="ik-77",
        status=MutationStatus.COMPLETED,
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, other.to_intent())
    request = _request(context=_context(idempotency_key="ik-77"))
    with pytest.raises(IdempotencyConflictError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "duplicate_idempotency_key"}
    _no_stage_or_promote(rig)


def test_journal_without_intent_is_configuration_failure() -> None:
    _, rig = _build_rig()
    journal = _journal_record(
        mutation_id="mut-0001",
        status=MutationStatus.COMPLETED,
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, None)  # intent 缺失 = 存储损坏
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "missing_intent"}
    _no_stage_or_promote(rig)


# ---------------------------------------------------------------------------
# 4b. 既有记录 journal 持久语义核对（任何终态重放 / pending 分派之前）
# ---------------------------------------------------------------------------


def _assert_replay_failure_side_effects(rig: SimpleNamespace) -> None:
    """journal 一致性失败：零文件写、零时钟、零 UoW 写、锁已释放。"""
    assert rig.files.stages == []
    assert rig.files.promoted == []
    assert rig.files.discarded == []
    assert rig.clock.calls == []
    assert rig.uow.create_calls == []
    assert rig.uow.finalize_calls == []
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False


def test_existing_completed_journal_operation_mismatch_fails_closed() -> None:
    _, rig = _build_rig()
    request = _request()
    journal = _stored_journal(request, operation="product.publish")
    _seed(rig, journal, request.to_intent())
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"field": "operation", "reason": "journal_operation_mismatch"}
    _assert_replay_failure_side_effects(rig)


def test_existing_completed_journal_idempotency_key_mismatch_fails_closed() -> None:
    _, rig = _build_rig()
    request = _request(context=_context(idempotency_key="ik-0001"))
    journal = _stored_journal(request, idempotency_key="ik-0002")
    _seed(rig, journal, request.to_intent())
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"field": "idempotency_key", "reason": "journal_idempotency_mismatch"}
    _assert_replay_failure_side_effects(rig)


def test_existing_completed_journal_mutation_id_mismatch_fails_closed() -> None:
    """记录被按错误 mutation_id 存放到本 mutation 名下（存储损坏）→ fail-closed。"""
    _, rig = _build_rig()
    request = _request()
    journal = _stored_journal(request, mutation_id="mut-0099")
    rig.journal.store[request.mutation_id] = journal
    rig.uow.intents[request.mutation_id] = request.to_intent()
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"field": "mutation_id", "reason": "journal_mutation_mismatch"}
    _assert_replay_failure_side_effects(rig)


def test_existing_completed_journal_missing_payload_ref_fails_closed() -> None:
    _, rig = _build_rig()
    request = _request()
    journal = _stored_journal(request, payload_ref=None)
    _seed(rig, journal, request.to_intent())
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "missing_payload_ref"}
    _assert_replay_failure_side_effects(rig)


def test_existing_completed_journal_payload_ref_conflict_fails_closed() -> None:
    _, rig = _build_rig()
    request = _request()
    journal = _stored_journal(request, payload_ref="stage-other-0001")
    _seed(rig, journal, request.to_intent())
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "payload_ref_mismatch"}
    _assert_replay_failure_side_effects(rig)


def test_pending_journal_consistency_check_precedes_pending_dispatch() -> None:
    """journal 语义核对先于 pending 分派：payload_ref 冲突的 pending 不得落入
    InvalidStateError(pending)，必须先 fail-closed 为存储不一致。"""
    _, rig = _build_rig()
    request = _request()
    journal = _stored_journal(request, status=MutationStatus.PENDING, payload_ref="stage-other-0001")
    _seed(rig, journal, request.to_intent())
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "payload_ref_mismatch"}
    _assert_replay_failure_side_effects(rig)


def test_identical_completed_replay_still_succeeds_with_full_journal_consistency() -> None:
    """回归锁：与请求持久语义完全一致的 completed 记录仍正常 replayed（含 payload_ref）。"""
    _, rig = _build_rig()
    request = _request()
    journal = _stored_journal(request)
    _seed(rig, journal, request.to_intent())
    result = rig.executor.execute(request)
    assert result.replayed is True
    assert result.status is MutationStatus.COMPLETED
    assert rig.files.stages == []
    assert rig.files.promoted == []
    assert rig.files.discarded == []
    assert rig.lock.exits == 1


# ---------------------------------------------------------------------------
# 5. 阶段故障与恢复证据保留
# ---------------------------------------------------------------------------


def test_stage_plan_mismatch_raises_without_promote_keeping_pending() -> None:
    _, rig = _build_rig()
    rig.files.stage_override = True
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "plan_stage_mismatch"}
    assert rig.uow.intents["mut-0001"] is not None  # pending 证据保留
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING
    assert rig.files.promoted == []
    assert rig.files.discarded == []
    assert rig.uow.finalize_calls == []


def test_promote_conflict_preserves_pending_evidence() -> None:
    _, rig = _build_rig()
    error = ConflictError("revision already exists with different content", details={"reason": "authority_conflict"})
    rig.files.promote_error = error
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(_request())
    assert exc.value is error
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING
    assert rig.uow.finalize_calls == []
    assert rig.files.discarded == []  # 不主动删除 staging


def test_finalize_failure_preserves_pending_evidence() -> None:
    _, rig = _build_rig()
    error = CommerceOpsError("storage operation failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "storage_failure"})
    rig.uow.finalize_error = error
    with pytest.raises(CommerceOpsError) as exc:
        rig.executor.execute(_request())
    assert exc.value is error
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING
    assert rig.uow.metadata_written == []
    assert rig.uow.audit_written == []
    assert rig.files.discarded == []


def test_create_pending_failure_propagates_before_any_stage() -> None:
    _, rig = _build_rig()
    error = CommerceOpsError("storage operation failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "storage_failure"})
    rig.uow.create_error = error
    with pytest.raises(CommerceOpsError) as exc:
        rig.executor.execute(_request())
    assert exc.value is error
    _no_stage_or_promote(rig)
    assert rig.files.plans == [False]


def test_create_pending_returning_non_pending_is_fail_closed() -> None:
    _, rig = _build_rig()
    rig.uow.bad_create_result = True
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "invalid_pending_result"}
    assert rig.files.stages == []  # 未伪造完成，绝不 stage
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING


@pytest.mark.parametrize(
    ("rewrite", "description"),
    [
        (lambda j: replace(j, operation="product.publish"), "operation 被改写"),
        (lambda j: replace(j, idempotency_key="ik-drift"), "idempotency_key 被改写"),
        (lambda j: replace(j, payload_ref="stage-drift-0001"), "payload_ref 被改写"),
        (
            lambda j: replace(
                j,
                created_at=j.created_at + dt.timedelta(seconds=1),
                updated_at=j.updated_at + dt.timedelta(seconds=1),
            ),
            "created_at 被改写",
        ),
        (lambda j: replace(j, updated_at=j.updated_at + dt.timedelta(seconds=1)), "updated_at 被改写"),
    ],
)
def test_create_pending_returning_rewritten_pending_is_rejected_before_stage(
    rewrite: Callable[[MutationJournalRecord], MutationJournalRecord], description: str
) -> None:
    """create_pending 返回与调用时 journal 不完全相等的记录 → InvalidStateError，
    不得 stage/promote/finalize/cleanup（只发生一次 created_at 时钟读取）。"""
    _, rig = _build_rig()
    rig.uow.pending_rewrite = rewrite
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "invalid_pending_result"}, description
    assert rig.files.stages == [], description
    assert rig.files.promoted == [], description
    assert rig.files.discarded == [], description
    assert rig.uow.finalize_calls == [], description
    assert len(rig.clock.calls) == 1, description  # 只有 created_at 一次读取
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False, description


def test_finalize_returning_non_completed_is_fail_closed() -> None:
    _, rig = _build_rig()
    rig.uow.bad_finalize_result = True
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "invalid_completed_result"}
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING
    assert rig.files.discarded == []


def test_cleanup_failure_does_not_fail_completed_result() -> None:
    _, rig = _build_rig()
    error = CommerceOpsError("cleanup failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "discard_failed"})
    rig.files.discard_error = error
    result = rig.executor.execute(_request())
    assert result.status is MutationStatus.COMPLETED
    assert result.replayed is False
    assert rig.files.discarded == [(_payload_ref(_snapshot()), False)]
    assert rig.journal.store["mut-0001"].status is MutationStatus.COMPLETED
    assert len(rig.uow.finalize_calls) == 1  # journal/audit 未被重写


def test_plan_failure_propagates_without_touching_lock() -> None:
    _, rig = _build_rig()
    error = CommerceOpsError("plan failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "plan_failed"})
    rig.files.plan_error = error
    with pytest.raises(CommerceOpsError) as exc:
        rig.executor.execute(_request())
    assert exc.value is error
    assert rig.lock.enters == 0 and rig.lock.exits == 0
    assert rig.journal.store == {}
    assert rig.files.plans == [False]


# ---------------------------------------------------------------------------
# 6. 显式时钟 fail-closed
# ---------------------------------------------------------------------------


def _clock_rig(values: list[object]) -> tuple[MutationExecutor, SimpleNamespace]:
    _, rig = _build_rig()
    rig.clock._values = list(values)  # type: ignore[attr-defined]
    return rig.executor, rig


def test_clock_returning_naive_created_at_fails_closed_before_writes() -> None:
    _, rig = _clock_rig([_NAIVE])
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "clock_naive"}
    _no_durable_writes(rig)
    assert rig.lock.exits == 1


def test_clock_returning_non_datetime_fails_closed() -> None:
    _, rig = _clock_rig(["2026-01-01"])
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "clock_invalid_type"}
    _no_durable_writes(rig)


def test_clock_raising_at_created_at_fails_closed_with_safe_error() -> None:
    _, rig = _clock_rig([RuntimeError("boom-clock")])
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "clock_failure"}
    assert exc.value.__cause__ is not None
    public = exc.value.to_public()
    assert "boom-clock" not in str(public)
    assert "RuntimeError" not in str(public)
    _no_durable_writes(rig)


def test_completed_at_earlier_than_created_at_fails_closed_keeping_evidence() -> None:
    _, rig = _clock_rig([_fixed_time(seconds=100), _fixed_time(seconds=10)])
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "invalid_timeline"}
    # promote 已发生但 finalize 被阻止：pending + staged 证据原样保留
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING
    assert len(rig.files.stages) == 1
    assert len(rig.files.promoted) == 1
    assert rig.uow.finalize_calls == []
    assert rig.files.discarded == []


def test_naive_completed_at_fails_closed_before_finalize() -> None:
    _, rig = _clock_rig([_fixed_time(seconds=10), _NAIVE])
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "clock_naive"}
    assert rig.uow.finalize_calls == []
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING


def test_clock_failure_after_promote_preserves_recoverable_pending() -> None:
    _, rig = _clock_rig([_fixed_time(seconds=10), RuntimeError("boom-clock")])
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"reason": "clock_failure"}
    assert rig.journal.store["mut-0001"].status is MutationStatus.PENDING
    assert len(rig.files.promoted) == 1
    assert rig.uow.finalize_calls == []
    assert rig.files.discarded == []


# ---------------------------------------------------------------------------
# 7. 锁语义
# ---------------------------------------------------------------------------


def test_lock_is_released_on_every_failure_path() -> None:
    def assert_released(set_failure: Any) -> None:
        executor, rig = _build_rig()
        set_failure(rig)
        with pytest.raises(CommerceOpsError):
            executor.execute(_request())
        assert rig.lock.held is False
        assert rig.lock.exits == 1
        assert rig.files.discarded == []  # 失败路径绝不清理恢复证据

    assert_released(lambda rig: setattr(rig.gate, "error", PermissionDeniedError("denied", details={"reason": "maintenance_read_only"})))
    assert_released(lambda rig: setattr(rig.precondition, "error", InvalidStateError("precondition failed", details={"reason": "blocked"})))
    assert_released(lambda rig: setattr(rig.files, "promote_error", ConflictError("conflict", details={"reason": "authority_conflict"})))
    assert_released(lambda rig: setattr(rig.uow, "finalize_error", CommerceOpsError("storage failed", code=ErrorCode.INTERNAL_ERROR, details={"reason": "storage_failure"})))
    assert_released(lambda rig: setattr(rig.files, "stage_override", True))
    assert_released(lambda rig: setattr(rig.clock, "_values", [_NAIVE]))


def test_lock_enter_failure_propagates_unchanged_without_side_effects() -> None:
    _, rig = _build_rig()
    error = CommerceOpsError("timed out waiting for the global write lock", code=ErrorCode.INTERNAL_ERROR, details={"reason": "wait_timeout"})
    rig.lock.enter_error = error
    with pytest.raises(CommerceOpsError) as exc:
        rig.executor.execute(_request())
    assert exc.value is error
    assert rig.lock.enters == 1 and rig.lock.exits == 0 and rig.lock.held is False
    _no_durable_writes(rig)


def test_negative_lock_wait_is_fail_closed_before_writes() -> None:
    _, rig = _build_rig()
    rig.lock._wait_seconds = -1.0  # type: ignore[attr-defined]
    with pytest.raises(InvalidArgumentError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"field": "lock_wait_seconds", "reason": "negative"}
    _no_durable_writes(rig)


def test_non_finite_lock_wait_is_fail_closed() -> None:
    _, rig = _build_rig()
    rig.lock._wait_seconds = float("nan")  # type: ignore[attr-defined]
    with pytest.raises(InvalidArgumentError) as exc:
        rig.executor.execute(_request())
    assert exc.value.details == {"field": "lock_wait_seconds", "reason": "non_finite"}
    _no_durable_writes(rig)


# ---------------------------------------------------------------------------
# 8. 错误公开安全：executor 错误不含动态请求内容
# ---------------------------------------------------------------------------


def test_executor_errors_never_leak_dynamic_request_content() -> None:
    sensitive_tokens = ["mut-zz9", "pk-ax-77", "ik-qq-42", "rev-bb-11", "Actualizar producto"]
    errors: list[CommerceOpsError] = []

    executor, rig = _build_rig()
    context = _context(capabilities=(Capability.READ,))
    with pytest.raises(PermissionDeniedError) as exc:
        executor.execute(_request(mutation_id="mut-zz9", context=context))
    errors.append(exc.value)

    executor, rig = _build_rig()
    rig.revisions.create(_metadata_seed(product_key="pk-ax-77", revision_id="rev-bb-11", revision_number=1))
    with pytest.raises(ConflictError) as exc:
        executor.execute(
            _request(
                mutation_id="mut-zz9",
                context=_context(idempotency_key="ik-qq-42"),
                snapshot=_snapshot(product_key="pk-ax-77", revision_id="rev-cc-22"),
            )
        )
    errors.append(exc.value)

    executor, rig = _clock_rig([_NAIVE])
    with pytest.raises(ConfigurationError) as exc:
        executor.execute(_request(mutation_id="mut-zz9", context=_context(idempotency_key="ik-qq-42")))
    errors.append(exc.value)

    executor, rig = _build_rig()
    rig.files.stage_override = True
    with pytest.raises(InvalidStateError) as exc:
        executor.execute(
            _request(
                mutation_id="mut-zz9",
                snapshot=_snapshot(product_key="pk-ax-77", revision_id="rev-cc-22"),
            )
        )
    errors.append(exc.value)

    executor, rig = _build_rig()
    other = _request(mutation_id="mut-0099", context=_context(idempotency_key="ik-qq-42"))
    journal = _journal_record(
        mutation_id="mut-0099",
        idempotency_key="ik-qq-42",
        status=MutationStatus.COMPLETED,
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, other.to_intent())
    with pytest.raises(IdempotencyConflictError) as exc:
        executor.execute(_request(mutation_id="mut-zz9", context=_context(idempotency_key="ik-qq-42")))
    errors.append(exc.value)

    assert len(errors) == 5
    for error in errors:
        public = error.to_public()
        serialized = json.dumps(public, sort_keys=True)
        assert json.loads(serialized) == public  # JSON 安全往返
        for token in sensitive_tokens:
            assert token not in serialized
        assert "exception" not in serialized.lower()
