"""S2-04C2 ProductApplyExecutor 测试（application/product/apply.py）。

覆盖（全部为纯内存 fake，按调用序列断言；零 IO）：

- 公共导出与冻结 Port；executor 构造类型校验。
- 成功链：锁外唯一零 IO ``plan``；锁内 Capability(PRODUCT_WRITE) → 维护门禁
  （operation = ``product.apply``，持锁实时）→ 幂等判定 → 线性 Revision（首版）
  → 业务 precondition → ``create_product_pending``（intent+journal+SKU intent
  单事务；先于任何文件写入）→ stage（== plan）→ promote → 显式时钟
  ``completed_at`` → ``finalize_product_success`` → 锁释放后 best-effort discard。
- 维护只读门禁拒绝普通 Product Apply（operation ``product.apply`` 不在
  MAINTENANCE_READ_ONLY_ALLOWLIST）；executor 自身不扩展 allowlist、不读环境/路径。
- 幂等与终态重放：相同 mutation_id+idempotency+Product+SKU 重放返回同一完成结果
  （不重复 create/finalize/stage/promote、不新增 SKU）；相同 mutation/idempotency
  对应不同 SKU basis 或 Variant 集合稳定冲突；缺 product apply intent /
  intent 损坏 / journal 持久语义漂移全部 fail-closed。
- 阶段故障证据保留：pending 前 / stage / promote / finalize / 时钟 各失败点
  不产生伪造完成；时钟 fail-closed；清理失败不回滚完成结果。
- 公开错误与 repr 不含动态内容。

本测试只用内存对象与模块源码 AST 静态检查，不做任何 IO；不读取或写入任何正式
data root / workspace / state / secrets / 日志 / 媒体。
"""

from __future__ import annotations

import ast
import datetime as dt
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.v2 import ItemStatus, Product, Style, Variant, VariantDims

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
    MutationIntent,
    MutationWriteGate,
    MutationWriteLock,
    build_completion_audit_event,
)
from commerce_ops.application.product import (
    PRODUCT_APPLY_OPERATION,
    HeroVersionBinding,
    InitialHeroVersionIntent,
    ProductApplyExecutor,
    ProductApplyHeroIntentRepository,
    ProductApplyIntentRepository,
    ProductApplyPreconditionChecker,
    ProductApplyRequest,
    ProductApplyResult,
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    SkuVariantRequest,
    build_internal_sku,
    encode_sku_allocation_request,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_APPLY_PATH = _SRC / "commerce_ops" / "application" / "product" / "apply.py"

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
_MANIFEST = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")

CATEGORY = "CAL"
PRODUCT_TYPE_KEY = "calzado-calcetin"
PRODUCT_ID = "pid-cal-0001"
PRODUCT_KEY = "cal-0001"


def _fixed_time(seconds: int = 0) -> dt.datetime:
    return _T0 + dt.timedelta(seconds=seconds)


def _product_json(product_key: str = PRODUCT_KEY) -> bytes:
    return json.dumps(
        {"product_key": product_key, "title": "Calcetines algodón"},
        ensure_ascii=False,
    ).encode("utf-8")


def _snapshot(product_key: str = PRODUCT_KEY, revision_id: str = "rev-0001") -> RevisionSnapshot:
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


def _core_variant(style_key: str, variant_key: str, variant_id: str, *, size: str = "m") -> Variant:
    return Variant(
        variant_id,
        variant_key,
        legacy_key=True,
        status=ItemStatus.ACTIVE,
        dimensions=VariantDims(color="negro", size=size),
    )


def _product() -> Product:
    style = Style(
        "style-id-1",
        "style-1",
        name="Estilo clasico",
        variants=[
            _core_variant("style-1", "NEGRO-42", "v-1"),
            _core_variant("style-1", "NEGRO-40", "v-2", size="l"),
        ],
    )
    return Product(
        product_id=PRODUCT_ID,
        product_key=PRODUCT_KEY,
        product_type_key=PRODUCT_TYPE_KEY,
        adapter_version="1.0",
        legacy_key=True,
        name="Calcetines algodón",
        styles=[style],
    )


def _basis(**overrides: object) -> SkuGenerationBasis:
    defaults: dict[str, object] = {
        "style_key": "default",
        "color": "negro",
        "size": "talla 42",
        "style_code": None,
        "color_code": "NEG",
        "size_code": "42",
    }
    defaults.update(overrides)
    return SkuGenerationBasis(**defaults)  # type: ignore[arg-type]


def _sku_variant(**overrides: object) -> SkuVariantRequest:
    basis_fields: dict[str, object] = {}
    for key in ("style_key", "style_code", "color", "color_code", "size", "size_code"):
        if key in overrides:
            basis_fields[key] = overrides.pop(key)  # type: ignore[arg-type]
    defaults: dict[str, object] = {
        "variant_id": "v-1",
        "variant_key": "NEGRO-42",
        "basis": _basis(**basis_fields),
        "variant_legacy_key": True,
    }
    defaults.update(overrides)
    return SkuVariantRequest(**defaults)  # type: ignore[arg-type]


def _sku_request(**overrides: object) -> SkuAllocationRequest:
    defaults: dict[str, object] = {
        "product_id": PRODUCT_ID,
        "product_key": PRODUCT_KEY,
        "product_type_key": PRODUCT_TYPE_KEY,
        "category_code": CATEGORY,
        "variants": [
            _sku_variant(),
            _sku_variant(variant_id="v-2", variant_key="NEGRO-40", size="talla 40", size_code="40"),
        ],
        "product_legacy_key": True,
    }
    defaults.update(overrides)
    return SkuAllocationRequest(**defaults)  # type: ignore[arg-type]


def _other_key_product(product_key: str = "pk-9999") -> Product:
    """与默认商品形状一致但使用另一 product_key/product_id 的商品。"""
    style = Style(
        "style-id-9",
        "style-9",
        name="Estilo otro",
        variants=[
            _core_variant("style-9", "ROJO-42", "v-9"),
            _core_variant("style-9", "ROJO-40", "v-10", size="l"),
        ],
    )
    return Product(
        product_id=f"pid-{product_key}",
        product_key=product_key,
        product_type_key=PRODUCT_TYPE_KEY,
        adapter_version="1.0",
        legacy_key=True,
        name="Calcetines otro",
        styles=[style],
    )


def _apply_request(**overrides: object) -> ProductApplyRequest:
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "context": _context(),
        "product": _product(),
        "snapshot": _snapshot(),
        "sku_request": _sku_request(),
        "change_reason": "Aplicar producto",
    }
    defaults.update(overrides)
    return ProductApplyRequest(**defaults)  # type: ignore[arg-type]


def _journal_record(
    *,
    mutation_id: str = "mut-0001",
    operation: str = PRODUCT_APPLY_OPERATION,
    status: MutationStatus = MutationStatus.PENDING,
    idempotency_key: str | None = None,
    payload_ref: str | None = "stage-0001",
    created_at: dt.datetime | None = None,
    updated_at: dt.datetime | None = None,
    completed_at: dt.datetime | None = None,
    needs_review_reason: str | None = None,
) -> MutationJournalRecord:
    created = created_at if created_at is not None else _fixed_time(seconds=5)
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


def _allocation(product_number: int = 1, assigned_at: dt.datetime | None = None) -> SkuAllocationResult:
    at = assigned_at if assigned_at is not None else _fixed_time(seconds=20)
    request = _sku_request()
    assignments = tuple(
        SkuAssignment(
            internal_sku=build_internal_sku(CATEGORY, product_number, variant.basis),
            product_id=request.product_id,
            product_key=request.product_key,
            product_type_key=request.product_type_key,
            variant_id=variant.variant_id,
            variant_key=variant.variant_key,
            category_code=CATEGORY,
            product_number=product_number,
            basis=variant.basis,
            product_legacy_key=True,
            variant_legacy_key=variant.variant_legacy_key,
            assigned_at=at,
        )
        for variant in request.variants
    )
    return SkuAllocationResult(
        product_id=request.product_id,
        product_key=request.product_key,
        product_type_key=request.product_type_key,
        category_code=CATEGORY,
        product_number=product_number,
        product_legacy_key=True,
        assignments=assignments,
    )


def _metadata_for(intent: MutationIntent, journal: MutationJournalRecord) -> RevisionMetadata:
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


def _payload_ref(snapshot: RevisionSnapshot) -> str:
    import hashlib

    digest = hashlib.sha256(
        f"{snapshot.product_key}\0{snapshot.revision_id}".encode("utf-8")
    ).hexdigest()
    return f"stage-{digest}"


# ---------------------------------------------------------------------------
# 纯内存 fake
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


class _FakeIntentRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.intents: dict[str, MutationIntent] = {}

    def get(self, mutation_id: str) -> MutationIntent | None:
        held = self.probe()
        self.trace.append(("intent.get", held))
        return self.intents.get(mutation_id)


class _FakeProductApplyIntentRepository:
    def __init__(self, trace: list[tuple[str, object]], probe: Any) -> None:
        self.trace = trace
        self.probe = probe
        self.sku_intents: dict[str, SkuAllocationRequest] = {}
        self.corrupt: set[str] = set()
        # S3-03D1a：可选 Hero intent 存储 + 读取面（同一仓储对象同时满足
        # ProductApplyIntentRepository 与 ProductApplyHeroIntentRepository）。
        self.hero_intents: dict[str, InitialHeroVersionIntent] = {}
        self.hero_corrupt: set[str] = set()

    def get(self, mutation_id: str) -> SkuAllocationRequest | None:
        held = self.probe()
        self.trace.append(("sku_intent.get", held))
        if mutation_id in self.corrupt:
            raise ConfigurationError(
                "a stored product apply intent is corrupt",
                details={"reason": "corrupt_stored_record"},
            )
        return self.sku_intents.get(mutation_id)

    def get_hero_intent(self, mutation_id: str) -> InitialHeroVersionIntent | None:
        held = self.probe()
        self.trace.append(("hero_intent.get", held))
        if mutation_id in self.hero_corrupt:
            raise ConfigurationError(
                "a stored hero intent is corrupt",
                details={"reason": "corrupt_stored_hero_intent"},
            )
        return self.hero_intents.get(mutation_id)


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
        candidates = [m for m in self._by_id.values() if m.product_key == product_key]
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
        self.calls: list[tuple[ProductApplyRequest, RevisionMetadata | None, bool]] = []

    def check(self, request: ProductApplyRequest, latest: RevisionMetadata | None) -> None:
        held = self.probe()
        self.calls.append((request, latest, held))
        self.trace.append(("precondition", held))
        if self.error is not None:
            raise self.error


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


class _FakeProductApplyUnitOfWork:
    """ProductApplyUnitOfWork 假实现：记录调用序列并把成功写入共享 store
    （与真实 UoW 的单事务持久语义同形）。S3-03D1a：可选 Hero intent 与
    intent/SKU intent 同事务写入（None 时不写 Hero 行）。"""

    def __init__(
        self,
        trace: list[tuple[str, object]],
        probe: Any,
        journal_store: dict[str, MutationJournalRecord],
        intent_store: dict[str, MutationIntent],
        sku_intent_store: dict[str, SkuAllocationRequest],
        hero_intent_store: dict[str, InitialHeroVersionIntent],
    ) -> None:
        self.trace = trace
        self.probe = probe
        self.journal_store = journal_store
        self.intent_store = intent_store
        self.sku_intent_store = sku_intent_store
        self.hero_intent_store = hero_intent_store
        self.create_error: CommerceOpsError | None = None
        self.finalize_error: CommerceOpsError | None = None
        self.bad_create_result = False
        self.bad_finalize_result = False
        self.pending_rewrite: Callable[[MutationJournalRecord], MutationJournalRecord] | None = None
        self.create_calls: list[tuple[MutationIntent, MutationJournalRecord, StagedRevisionArtifact, SkuAllocationRequest, bool]] = []
        self.create_hero_intents: list[InitialHeroVersionIntent | None] = []
        self.finalize_calls: list[tuple[RevisionMetadata, AuditEvent, dt.datetime, bool]] = []
        self.metadata_written: list[RevisionMetadata] = []
        self.audit_written: list[AuditEvent] = []

    def create_product_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
        sku_request: SkuAllocationRequest,
        hero_intent: InitialHeroVersionIntent | None = None,
    ) -> MutationJournalRecord:
        held = self.probe()
        self.create_calls.append((intent, journal, artifact, sku_request, held))
        self.create_hero_intents.append(hero_intent)
        self.trace.append(("create_product_pending", held))
        if self.create_error is not None:
            raise self.create_error
        if self.bad_create_result:
            return journal.mark_completed(completed_at=_fixed_time(seconds=30))
        if self.pending_rewrite is not None:
            return self.pending_rewrite(journal)
        self.intent_store[journal.mutation_id] = intent
        self.sku_intent_store[journal.mutation_id] = sku_request
        if hero_intent is not None:
            self.hero_intent_store[journal.mutation_id] = hero_intent
        self.journal_store[journal.mutation_id] = journal
        return journal

    def finalize_product_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> tuple[MutationJournalRecord, SkuAllocationResult]:
        held = self.probe()
        self.finalize_calls.append((metadata, audit_event, completed_at, held))
        self.trace.append(("finalize_product", held))
        if self.finalize_error is not None:
            raise self.finalize_error
        self.metadata_written.append(metadata)
        self.audit_written.append(audit_event)
        pending = self.journal_store.get(metadata.mutation_id)
        if pending is None:
            created = metadata.created_at
            pending = _journal_record(
                mutation_id=metadata.mutation_id,
                operation=PRODUCT_APPLY_OPERATION,
                status=MutationStatus.PENDING,
                idempotency_key=metadata.changed_by,
                payload_ref="stage-0001",
                created_at=created,
            )
        completed = pending.mark_completed(completed_at=completed_at)
        if self.bad_finalize_result:
            return pending, _allocation(assigned_at=completed_at)
        self.journal_store[completed.mutation_id] = completed
        return completed, _allocation(assigned_at=completed_at)


def _build_rig() -> tuple[ProductApplyExecutor, SimpleNamespace]:
    trace: list[tuple[str, object]] = []
    lock = _FakeWriteLock(trace)
    probe = lambda: lock.held
    gate = _FakeWriteGate(trace, probe)
    clock = _FakeClock(trace, probe, [_fixed_time(seconds=10), _fixed_time(seconds=20)])
    store: dict[str, MutationJournalRecord] = {}
    journal = _FakeJournalRepository(trace, probe, store)
    intents = _FakeIntentRepository(trace, probe)
    sku_intents = _FakeProductApplyIntentRepository(trace, probe)
    files = _FakeFileRepository(trace, probe)
    revisions = _FakeRevisionRepository(trace, probe)
    uow = _FakeProductApplyUnitOfWork(
        trace, probe, store, intents.intents, sku_intents.sku_intents,
        sku_intents.hero_intents)
    precondition = _FakePreconditionChecker(trace, probe)
    executor = ProductApplyExecutor(
        write_lock=lock,
        maintenance_gate=gate,
        journal_repository=journal,
        intent_repository=intents,
        product_apply_intent_repository=sku_intents,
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
        intents=intents,
        sku_intents=sku_intents,
        files=files,
        revisions=revisions,
        uow=uow,
        precondition=precondition,
        trace=trace,
    )
    return executor, rig


def _stored_journal(
    request: ProductApplyRequest,
    *,
    status: MutationStatus = MutationStatus.COMPLETED,
    **field_overrides: object,
) -> MutationJournalRecord:
    created = _fixed_time(seconds=5)
    completed = _fixed_time(seconds=6)
    values: dict[str, object] = {
        "mutation_id": request.mutation_id,
        "operation": PRODUCT_APPLY_OPERATION,
        "status": status,
        "idempotency_key": request.context.idempotency_key,
        "payload_ref": _payload_ref(request.snapshot),
        "created_at": created,
        "updated_at": completed,
        "completed_at": completed if status is MutationStatus.COMPLETED else None,
    }
    values.update(field_overrides)
    return _journal_record(**values)  # type: ignore[arg-type]


def _seed(rig: SimpleNamespace, journal: MutationJournalRecord, intent: MutationIntent,
          sku_request: SkuAllocationRequest,
          hero_intent: InitialHeroVersionIntent | None = None) -> None:
    rig.journal.store[journal.mutation_id] = journal
    rig.intents.intents[journal.mutation_id] = intent
    rig.sku_intents.sku_intents[journal.mutation_id] = sku_request
    if hero_intent is not None:
        rig.sku_intents.hero_intents[journal.mutation_id] = hero_intent


def _no_durable_writes(rig: SimpleNamespace) -> None:
    assert rig.journal.store == {}
    assert rig.uow.create_calls == []
    assert rig.uow.finalize_calls == []
    assert rig.files.stages == []
    assert rig.files.promoted == []
    assert rig.files.discarded == []


# ================================================================ 公共面 / 纪律


def test_executor_symbols_and_ports_are_runtime_checkable() -> None:
    assert ProductApplyPreconditionChecker.__name__ == "ProductApplyPreconditionChecker"
    import typing

    assert issubclass(ProductApplyPreconditionChecker, typing.Protocol)
    assert getattr(ProductApplyPreconditionChecker, "_is_runtime_protocol", False)


def test_apply_source_does_not_touch_infrastructure_or_read_env() -> None:
    source = _APPLY_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            module = node.module or ""
            assert not module.startswith("commerce_ops.infrastructure"), module
            assert not module.startswith("commerce_ops.adapters"), module
            assert not module.startswith("commerce_ops.cli"), module
            assert module != "os"
    assert "getenv" not in source
    assert "environ" not in source
    # 门禁只经注入的 MutationWriteGate Port 消费（实时 require_write_allowed），
    # 不导入 MaintenanceWriteGate 具体实现，也不扩展维护只读 allowlist。
    assert "require_write_allowed" in source
    assert "MaintenanceWriteGate" not in source


def test_executor_constructor_rejects_wrong_dependency_types() -> None:
    _, rig = _build_rig()
    fields = (
        "write_lock",
        "maintenance_gate",
        "journal_repository",
        "intent_repository",
        "product_apply_intent_repository",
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
            "intent_repository": rig.intents,
            "product_apply_intent_repository": rig.sku_intents,
            "revision_metadata_repository": rig.revisions,
            "snapshot_repository": rig.files,
            "unit_of_work": rig.uow,
            "precondition_checker": rig.precondition,
            "clock": rig.clock,
        }
        kwargs[field] = object()  # type: ignore[assignment]
        with pytest.raises(InvalidArgumentError) as exc:
            ProductApplyExecutor(**kwargs)  # type: ignore[arg-type]
        assert exc.value.details["field"] == field
        assert exc.value.details["reason"] == "invalid_type"


def test_execute_rejects_unvalidated_input() -> None:
    _, rig = _build_rig()
    with pytest.raises(InvalidArgumentError) as exc:
        rig.executor.execute({"not": "a request"})  # type: ignore[arg-type]
    assert exc.value.details == {"field": "request", "reason": "invalid_type"}


# ================================================================ 成功链


def test_success_chain_order_and_lock_discipline() -> None:
    _, rig = _build_rig()
    request = _apply_request()
    result = rig.executor.execute(request)
    assert result.replayed is False
    assert result.status is MutationStatus.COMPLETED
    assert result.allocation is not None
    assert result.allocation.product_number == 1
    expected_trace = [
        ("plan", False),
        ("lock.enter", None),
        ("gate", True),
        ("journal.get", True),
        ("latest", True),
        ("precondition", True),
        ("clock.now", True),  # created_at
        ("create_product_pending", True),
        ("stage", True),
        ("promote", True),
        ("clock.now", True),  # completed_at
        ("finalize_product", True),
        ("lock.exit", None),
        ("discard", False),
    ]
    assert rig.trace == expected_trace
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False
    assert rig.files.plans == [False]
    # SKU intent 随 create_product_pending 传入（单事务持久化给 UoW）。
    intent = request.to_intent()
    created = _fixed_time(seconds=10)
    assert rig.uow.create_calls[0][0] == intent
    assert rig.uow.create_calls[0][1].status is MutationStatus.PENDING
    assert rig.uow.create_calls[0][3] == request.sku_request
    assert rig.uow.create_calls[0][4] is True


def test_success_result_metadata_and_audit_are_deterministic() -> None:
    _, rig = _build_rig()
    request = _apply_request()
    result = rig.executor.execute(request)
    created = _fixed_time(seconds=10)
    completed = _fixed_time(seconds=20)
    intent = request.to_intent()
    pending = _journal_record(
        mutation_id="mut-0001",
        operation=PRODUCT_APPLY_OPERATION,
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        created_at=created,
    )
    expected_metadata = _metadata_for(intent, pending)
    expected_audit = build_completion_audit_event(intent, pending)
    assert rig.uow.metadata_written == [expected_metadata]
    assert rig.uow.audit_written == [expected_audit]
    (metadata_call, audit_call, completed_at, _held) = rig.uow.finalize_calls[0]
    assert metadata_call == expected_metadata
    assert audit_call == expected_audit
    assert completed_at == completed
    assert result.completed_at == completed
    assert result.product_key == PRODUCT_KEY
    assert result.revision_id == "rev-0001"
    assert result.mutation_id == "mut-0001"
    assert result.operation == PRODUCT_APPLY_OPERATION


def test_success_for_each_entry_source() -> None:
    for source, actor, triggered_by in (
        (Source.WEB, "alice", None),
        (Source.CLI, "alice", None),
        (Source.WORKER, "system:migrate", "alice"),
    ):
        _, rig = _build_rig()
        context = _context(source=source, actor=actor, triggered_by=triggered_by)
        result = rig.executor.execute(_apply_request(context=context))
        assert result.status is MutationStatus.COMPLETED
        assert result.replayed is False


def test_lock_wait_seconds_recorded_and_repr_redacted() -> None:
    _, rig = _build_rig()
    rig.lock._wait_seconds = 0.25  # type: ignore[attr-defined]
    result = rig.executor.execute(_apply_request())
    assert result.lock_wait_seconds == 0.25
    text = repr(result)
    assert PRODUCT_KEY not in text
    assert "<redacted>" in text


# ================================================================ 授权与门禁


def test_missing_product_write_capability_denied_before_gate_or_write() -> None:
    _, rig = _build_rig()
    context = _context(capabilities=(Capability.READ,))
    with pytest.raises(PermissionDeniedError) as exc:
        rig.executor.execute(_apply_request(context=context))
    assert exc.value.details == {"reason": "product_write_required"}
    assert rig.gate.calls == []
    _no_durable_writes(rig)
    assert rig.clock.calls == []
    assert rig.lock.enters == 1 and rig.lock.exits == 1


def test_maintenance_read_only_denies_plain_product_apply() -> None:
    """普通 Product Apply 在维护只读必须拒绝：operation ``product.apply`` 持锁实时
    经门禁被拒（不在 MAINTENANCE_READ_ONLY_ALLOWLIST）；executor 不扩展 allowlist。"""
    _, rig = _build_rig()
    error = PermissionDeniedError(
        "operation is not allowed while the system is in maintenance read-only mode",
        details={"reason": "maintenance_read_only"},
    )
    rig.gate.error = error
    request = _apply_request()
    with pytest.raises(PermissionDeniedError) as exc:
        rig.executor.execute(request)
    assert exc.value is error
    assert rig.gate.calls == [(request.context, PRODUCT_APPLY_OPERATION, True)]
    _no_durable_writes(rig)
    assert rig.clock.calls == []
    assert rig.lock.exits == 1


def test_first_apply_rejects_when_product_already_has_revision() -> None:
    _, rig = _build_rig()
    from commerce_ops.application.contracts import RevisionMetadata

    rig.revisions.create(
        RevisionMetadata(
            revision_id="rev-0001",
            product_key=PRODUCT_KEY,
            revision_number=1,
            parent_revision_id=None,
            product_sha256="a" * 64,
            media_manifest_sha256="b" * 64,
            mutation_id="other",
            changed_by="seeder",
            change_reason="seed",
            restored_from_revision_id=None,
            created_at=_fixed_time(seconds=1),
        )
    )
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value.details == {"reason": "latest_revision_exists"}
    _no_durable_writes(rig)


def test_precondition_failure_blocks_pending_and_files() -> None:
    _, rig = _build_rig()
    error = InvalidStateError(
        "business precondition failed",
        details={"reason": "change_reason_required"},
    )
    rig.precondition.error = error
    request = _apply_request(change_reason=None)
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(request)
    assert exc.value is error
    assert rig.precondition.calls == [(request, None, True)]
    _no_durable_writes(rig)


# ================================================================ 幂等 / 重放 / 冲突


def test_completed_replay_returns_same_terminal_result_without_rewrites() -> None:
    _, rig = _build_rig()
    request = _apply_request(context=_context(idempotency_key="ik-0001"))
    first = rig.executor.execute(request)
    assert first.replayed is False
    second = rig.executor.execute(request)
    assert second.replayed is True
    assert second.status is MutationStatus.COMPLETED
    assert second.completed_at == first.completed_at
    assert second.mutation_id == first.mutation_id
    assert len(rig.clock.calls) == 2  # 两次全新/重放路径各一次；重放不读时钟 → 共 2
    assert len(rig.uow.create_calls) == 1
    assert len(rig.uow.finalize_calls) == 1
    assert len(rig.files.promoted) == 1
    assert len(rig.files.discarded) == 1
    # 重放仍然经过门禁（持锁实时）。
    assert rig.gate.calls[1][1] == PRODUCT_APPLY_OPERATION
    assert rig.gate.calls[1][2] is True


def test_replay_is_resolved_before_revision_recheck() -> None:
    _, rig = _build_rig()
    request = _apply_request()
    rig.executor.execute(request)
    # 头部被后续修订占据，重放仍然成功。
    from commerce_ops.application.contracts import RevisionMetadata

    rig.revisions.create(
        RevisionMetadata(
            revision_id="rev-0009",
            product_key=PRODUCT_KEY,
            revision_number=9,
            parent_revision_id="rev-0001",
            product_sha256="a" * 64,
            media_manifest_sha256="b" * 64,
            mutation_id="mut-0009",
            changed_by="alice",
            change_reason="later",
            restored_from_revision_id=None,
            created_at=_fixed_time(seconds=30),
        )
    )
    replay = rig.executor.execute(request)
    assert replay.replayed is True
    assert replay.status is MutationStatus.COMPLETED
    assert len(rig.files.promoted) == 1


def test_needs_review_replay_returns_terminal_without_extra_writes() -> None:
    _, rig = _build_rig()
    request = _apply_request()
    intent = request.to_intent()
    journal = _journal_record(
        status=MutationStatus.NEEDS_REVIEW,
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        needs_review_reason="conflicting_evidence",
    )
    _seed(rig, journal, intent, request.sku_request)
    result = rig.executor.execute(request)
    assert result.replayed is True
    assert result.status is MutationStatus.NEEDS_REVIEW
    assert result.completed_at is None
    assert rig.files.stages == []
    assert rig.files.promoted == []
    assert rig.clock.calls == []


def test_pending_record_delegates_to_recovery_service() -> None:
    """与持久 SKU intent 逐字段一致的 pending → 交给恢复服务（pending_recovery_required）。"""
    _, rig = _build_rig()
    request = _apply_request()
    journal = _journal_record(
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        created_at=_fixed_time(seconds=5),
    )
    _seed(rig, journal, request.to_intent(), request.sku_request)
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "pending_recovery_required"}
    assert rig.files.stages == []
    assert rig.files.promoted == []
    assert rig.files.discarded == []


def test_pending_with_different_sku_basis_conflicts_before_dispatch() -> None:
    """pending 也必须先在状态分派前核对持久 SKU intent：basis 不同 → 稳定冲突
    （不是 pending_recovery_required），且零文件/时钟/写入副作用。"""
    _, rig = _build_rig()
    request = _apply_request()
    stored_different = replace(
        request.sku_request,
        variants=tuple(
            replace(v, basis=_basis(color="rojo", color_code="ROJ"))
            for v in request.sku_request.variants
        ),
    )
    journal = _journal_record(
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        created_at=_fixed_time(seconds=5),
    )
    _seed(rig, journal, request.to_intent(), stored_different)
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "sku_request_mismatch"}
    assert rig.files.stages == []
    assert rig.files.promoted == []
    assert rig.files.discarded == []
    assert rig.clock.calls == []
    assert rig.uow.create_calls == []
    assert rig.uow.finalize_calls == []
    assert rig.lock.enters == 1 and rig.lock.exits == 1 and rig.lock.held is False


def test_pending_with_missing_sku_intent_fails_closed_before_dispatch() -> None:
    """pending 也无持久 SKU intent → 状态分派前 fail-closed（不是交给恢复服务）。"""
    _, rig = _build_rig()
    request = _apply_request()
    journal = _journal_record(
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        created_at=_fixed_time(seconds=5),
    )
    rig.journal.store[journal.mutation_id] = journal
    rig.intents.intents[journal.mutation_id] = request.to_intent()
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "missing_product_apply_intent"}
    assert rig.files.stages == []
    assert rig.clock.calls == []


def test_same_mutation_id_with_different_semantics_conflicts() -> None:
    _, rig = _build_rig()
    request = _apply_request()
    other = _apply_request(
        mutation_id="mut-0001",
        context=_context(idempotency_key=None, request_id="req-0099"),
        product=_other_key_product(),
        snapshot=_snapshot(product_key="pk-9999", revision_id="rev-0100"),
        sku_request=_sku_request(
            product_key="pk-9999",
            product_id="pid-pk-9999",
            variants=[
                _sku_variant(variant_id="v-9", variant_key="ROJO-42"),
                _sku_variant(variant_id="v-10", variant_key="ROJO-40", size="talla 40", size_code="40"),
            ],
        ),
    )
    journal = _journal_record(
        mutation_id="mut-0001",
        status=MutationStatus.COMPLETED,
        idempotency_key=other.context.idempotency_key,
        payload_ref=_payload_ref(other.snapshot),
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, other.to_intent(), other.sku_request)
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "duplicate_mutation_id"}
    assert rig.files.stages == []


def test_same_idempotency_key_with_different_mutation_conflicts() -> None:
    _, rig = _build_rig()
    other = _apply_request(mutation_id="mut-0099", context=_context(idempotency_key="ik-77"))
    journal = _journal_record(
        mutation_id="mut-0099",
        idempotency_key="ik-77",
        status=MutationStatus.COMPLETED,
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, other.to_intent(), other.sku_request)
    request = _apply_request(context=_context(idempotency_key="ik-77"))
    with pytest.raises(IdempotencyConflictError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "duplicate_idempotency_key"}
    assert rig.files.stages == []


def test_journal_without_intent_is_configuration_failure() -> None:
    _, rig = _build_rig()
    request = _apply_request()
    journal = _journal_record(
        status=MutationStatus.COMPLETED,
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    rig.journal.store[journal.mutation_id] = journal
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "missing_intent"}
    assert rig.files.stages == []


def test_terminal_journal_missing_product_apply_intent_fails_closed() -> None:
    """既有终态记录没有持久 SKU intent：不能作为 Product Apply 重放（无 SKU 状态）。"""
    _, rig = _build_rig()
    request = _apply_request()
    journal = _journal_record(
        status=MutationStatus.COMPLETED,
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    rig.journal.store[journal.mutation_id] = journal
    rig.intents.intents[journal.mutation_id] = request.to_intent()
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "missing_product_apply_intent"}
    assert rig.files.stages == []


def test_terminal_replay_with_different_sku_basis_stably_conflicts() -> None:
    _, rig = _build_rig()
    request = _apply_request(context=_context(idempotency_key="ik-0001"))
    rig.executor.execute(request)
    # 相同 mutation / idempotency，但 Variant basis 改变 → 稳定冲突。
    tampered = replace(
        request.sku_request,
        variants=tuple(
            [replace(v, basis=_basis(color="rojo", color_code="ROJ")) for v in request.sku_request.variants]
        ),
    )
    different = _apply_request(
        mutation_id="mut-0001",
        context=_context(idempotency_key="ik-0001"),
        sku_request=tampered,
    )
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(different)
    assert exc.value.details == {"reason": "sku_request_mismatch"}
    assert len(rig.uow.finalize_calls) == 1


def test_terminal_replay_with_different_variant_set_stably_conflicts() -> None:
    _, rig = _build_rig()
    request = _apply_request(context=_context(idempotency_key="ik-0001"))
    rig.executor.execute(request)
    # 相同 mutation / idempotency，但 Variant 集合改变（Product 与 SKU 一致缩小）
    # → 持久 SKU intent 与当前请求冲突，稳定拒绝且不产生第二次 finalize。
    single_style = Style(
        "style-id-1",
        "style-1",
        name="Estilo clasico",
        variants=[_core_variant("style-1", "NEGRO-42", "v-1")],
    )
    single_product = Product(
        product_id=PRODUCT_ID,
        product_key=PRODUCT_KEY,
        product_type_key=PRODUCT_TYPE_KEY,
        adapter_version="1.0",
        legacy_key=True,
        name="Calcetines algodón",
        styles=[single_style],
    )
    reduced = _apply_request(
        mutation_id="mut-0001",
        context=_context(idempotency_key="ik-0001"),
        sku_request=_sku_request(variants=[_sku_variant()]),
        product=single_product,
    )
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(reduced)
    assert exc.value.details == {"reason": "sku_request_mismatch"}
    assert len(rig.uow.finalize_calls) == 1


def test_terminal_replay_with_corrupt_sku_intent_fails_closed() -> None:
    _, rig = _build_rig()
    request = _apply_request(context=_context(idempotency_key="ik-0001"))
    rig.executor.execute(request)
    rig.sku_intents.corrupt.add("mut-0001")
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    assert len(rig.uow.finalize_calls) == 1


def test_journal_persistent_semantics_mismatch_fails_closed() -> None:
    _, rig = _build_rig()
    request = _apply_request(context=_context(idempotency_key="ik-0001"))
    journal = _stored_journal(request, operation="product.publish")
    _seed(rig, journal, request.to_intent(), request.sku_request)
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"field": "operation", "reason": "journal_operation_mismatch"}

    _, rig = _build_rig()
    request = _apply_request(context=_context(idempotency_key="ik-0001"))
    journal = _stored_journal(request, payload_ref="stage-other")
    _seed(rig, journal, request.to_intent(), request.sku_request)
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "payload_ref_mismatch"}


def test_journal_without_intent_matches_operation_flow() -> None:
    # missing_intent 与记录自身字段核对前的顺序：intent 缺失先 fail-closed。
    _, rig = _build_rig()
    request = _apply_request()
    journal = _journal_record(
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        status=MutationStatus.COMPLETED,
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    rig.journal.store[journal.mutation_id] = journal
    rig.sku_intents.sku_intents[journal.mutation_id] = request.sku_request
    with pytest.raises(ConfigurationError):
        rig.executor.execute(request)


# ================================================================ 阶段故障证据保留


def test_stage_plan_mismatch_raises_without_promote_keeping_pending() -> None:
    _, rig = _build_rig()
    rig.files.stage_override = True
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value.details == {"reason": "plan_stage_mismatch"}
    assert len(rig.uow.create_calls) == 1  # pending 已创建
    assert rig.files.promoted == []
    assert rig.files.discarded == []
    assert rig.uow.finalize_calls == []


def test_promote_failure_preserves_pending_evidence() -> None:
    _, rig = _build_rig()
    rig.files.promote_error = ConflictError(
        "revision already exists with different content",
        details={"reason": "authority_conflict"},
    )
    with pytest.raises(ConflictError):
        rig.executor.execute(_apply_request())
    assert rig.uow.finalize_calls == []
    assert rig.files.discarded == []


def test_finalize_failure_preserves_pending_evidence_without_sku_claims() -> None:
    _, rig = _build_rig()
    error = CommerceOpsError(
        "storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "storage_failure"},
    )
    rig.uow.finalize_error = error
    with pytest.raises(CommerceOpsError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value is error
    assert rig.uow.metadata_written == []
    assert rig.uow.audit_written == []
    assert rig.files.discarded == []


def test_create_product_pending_failure_propagates_before_any_stage() -> None:
    _, rig = _build_rig()
    error = CommerceOpsError(
        "storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "storage_failure"},
    )
    rig.uow.create_error = error
    with pytest.raises(CommerceOpsError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value is error
    assert rig.files.stages == []
    assert rig.files.promoted == []


def test_create_product_pending_returning_non_pending_is_fail_closed() -> None:
    _, rig = _build_rig()
    rig.uow.bad_create_result = True
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value.details == {"reason": "invalid_pending_result"}
    assert rig.files.stages == []


def test_create_product_pending_rewritten_record_rejected_before_stage() -> None:
    _, rig = _build_rig()
    rig.uow.pending_rewrite = lambda j: replace(j, operation="product.publish")
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value.details == {"reason": "invalid_pending_result"}
    assert rig.files.stages == []


def test_invalid_completed_result_rejected() -> None:
    """finalize 返回的 completed journal 与目标 mutation 不符 → fail-closed。"""
    _, rig = _build_rig()
    rig.uow.bad_finalize_result = True
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value.details == {"reason": "invalid_completed_result"}


def test_completed_at_earlier_than_created_at_rejected() -> None:
    _, rig = _build_rig()
    rig.clock = _FakeClock(
        rig.trace,
        lambda: rig.lock.held,
        [_fixed_time(seconds=10), _fixed_time(seconds=5)],
    )
    rig.executor._clock = rig.clock  # type: ignore[attr-defined]
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value.details == {"reason": "invalid_timeline"}
    assert rig.uow.finalize_calls == []
    assert rig.files.discarded == []


def test_clock_fail_closed_modes() -> None:
    for value in ("2026-01-01", _fixed_time(seconds=1).replace(tzinfo=None)):
        _, rig = _build_rig()
        rig.clock = _FakeClock(rig.trace, lambda: rig.lock.held, [value])
        rig.executor._clock = rig.clock  # type: ignore[attr-defined]
        with pytest.raises(ConfigurationError):
            rig.executor.execute(_apply_request())

    _, rig = _build_rig()
    rig.clock = _FakeClock(
        rig.trace,
        lambda: rig.lock.held,
        [RuntimeError("clock down"), _fixed_time(seconds=20)],
    )
    rig.executor._clock = rig.clock  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(_apply_request())
    assert exc.value.details == {"reason": "clock_failure"}


def test_cleanup_failure_does_not_turn_completed_into_failure() -> None:
    _, rig = _build_rig()
    rig.files.discard_error = RuntimeError("cleanup failed")
    result = rig.executor.execute(_apply_request())
    assert result.status is MutationStatus.COMPLETED
    assert result.replayed is False
    assert len(rig.uow.finalize_calls) == 1


def test_failure_paths_release_lock() -> None:
    for injection in ("stage_error", "promote_error", "finalize_error"):
        _, rig = _build_rig()
        setattr(rig.files, injection, CommerceOpsError(
            "storage failure",
            code=ErrorCode.INTERNAL_ERROR,
            details={"reason": "storage_failure"},
        ))
        if injection == "finalize_error":
            setattr(rig.uow, "finalize_error", CommerceOpsError(
                "storage failure",
                code=ErrorCode.INTERNAL_ERROR,
                details={"reason": "storage_failure"},
            ))
        with pytest.raises(CommerceOpsError):
            rig.executor.execute(_apply_request())
        assert rig.lock.held is False
        assert rig.lock.exits == rig.lock.enters == 1


# ================================================================ S3-03D1a 可选 Hero intent


def _hero_sha(tag: int) -> str:
    assert 0 <= tag <= 255
    return format(tag, "02x") * 32


def _hero_binding(variant_id: str, tag: int) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=_hero_sha(tag))


def _hero_intent(**overrides: object) -> InitialHeroVersionIntent:
    defaults: dict[str, object] = {
        "hero_version_id": "hero-9001",
        "product_key": PRODUCT_KEY,
        "version_name": "首版主图",
        "bindings": (_hero_binding("v-1", 1), _hero_binding("v-2", 2)),
    }
    defaults.update(overrides)
    return InitialHeroVersionIntent(**defaults)  # type: ignore[arg-type]


def _hero_request(**overrides: object) -> ProductApplyRequest:
    return _apply_request(  # type: ignore[call-overload]
        initial_hero_version_intent=_hero_intent(),
        **overrides,
    )


def test_executor_fake_repo_is_hero_capable() -> None:
    """同一仓储对象同时满足 SKU 与 Hero 两个 runtime Protocol（S3-03D1a 读取面）。"""
    _, rig = _build_rig()
    assert isinstance(rig.sku_intents, ProductApplyHeroIntentRepository)
    assert isinstance(rig.sku_intents, ProductApplyIntentRepository)


def test_new_commit_passes_hero_intent_through_to_pending() -> None:
    """新提交把 Hero intent 透传给 create_product_pending（与 intent/SKU 同 pending）。"""
    _, rig = _build_rig()
    hero = _hero_intent()
    request = _apply_request(initial_hero_version_intent=hero)
    result = rig.executor.execute(request)
    assert result.replayed is False
    assert result.status is MutationStatus.COMPLETED
    # 透传：UoW 收到的 hero_intent 与请求一致，且同一事务写入共享 store。
    assert rig.uow.create_hero_intents == [hero]
    assert rig.sku_intents.hero_intents[request.mutation_id] == hero
    assert len(rig.uow.finalize_calls) == 1


def test_legacy_no_hero_commit_keeps_legacy_call_shape() -> None:
    """无 Hero intent 的既有 Product Apply：create_product_pending 不带 Hero 参数
    （4 参旧调用形状），Hero 行零写入（普通/迁移栈行为不变）。"""
    _, rig = _build_rig()
    request = _apply_request()
    result = rig.executor.execute(request)
    assert result.replayed is False
    assert rig.uow.create_hero_intents == [None]
    assert rig.sku_intents.hero_intents == {}
    # 既有成功链 trace 不变（新提交不读 Hero 面）。
    assert ("create_product_pending", True) in rig.trace


def test_hero_commit_replay_is_idempotent_without_extra_writes() -> None:
    """相同 Hero 意图重放：completed 终态返回 replayed，不重复 create/finalize。"""
    _, rig = _build_rig()
    request = _hero_request(context=_context(idempotency_key="ik-hero-1"))
    first = rig.executor.execute(request)
    assert first.replayed is False
    second = rig.executor.execute(request)
    assert second.replayed is True
    assert second.status is MutationStatus.COMPLETED
    assert second.completed_at == first.completed_at
    assert len(rig.uow.create_calls) == 1
    assert len(rig.uow.finalize_calls) == 1
    assert len(rig.files.promoted) == 1


def test_pending_with_matching_hero_intent_delegates_to_recovery() -> None:
    """Hero 意图逐字段一致的 pending → 恢复服务（不重复提交）。"""
    _, rig = _build_rig()
    request = _hero_request()
    journal = _journal_record(
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        created_at=_fixed_time(seconds=5),
    )
    _seed(rig, journal, request.to_intent(), request.sku_request,
          request.initial_hero_version_intent)
    with pytest.raises(InvalidStateError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "pending_recovery_required"}
    assert rig.files.stages == []
    assert rig.files.promoted == []


def test_replay_without_hero_but_stored_hero_conflicts_before_dispatch() -> None:
    """既有 mutation 存有 Hero intent 而请求 None：状态分派前稳定冲突（fail-closed）。"""
    _, rig = _build_rig()
    stored_request = _hero_request(context=_context(idempotency_key="ik-h1"))
    journal = _journal_record(
        status=MutationStatus.COMPLETED,
        idempotency_key=stored_request.context.idempotency_key,
        payload_ref=_payload_ref(stored_request.snapshot),
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, stored_request.to_intent(), stored_request.sku_request,
          stored_request.initial_hero_version_intent)
    # 同一 mutation_id/意图，但请求不再携带 Hero 意图 → 语义漂移冲突。
    request = _apply_request(context=_context(idempotency_key="ik-h1"))
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "unexpected_stored_hero_intent"}
    assert rig.files.stages == []
    assert rig.clock.calls == []
    assert rig.uow.create_calls == []


def test_replay_with_hero_but_stored_none_conflicts_before_dispatch() -> None:
    """既有 mutation 无 Hero 行而请求携带 Hero 意图：稳定冲突（不静默补齐）。"""
    _, rig = _build_rig()
    request = _hero_request(context=_context(idempotency_key="ik-h2"))
    journal = _journal_record(
        status=MutationStatus.COMPLETED,
        idempotency_key=request.context.idempotency_key,
        payload_ref=_payload_ref(request.snapshot),
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, request.to_intent(), request.sku_request)  # 无 Hero 行
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "missing_stored_hero_intent"}
    assert rig.files.stages == []
    assert rig.clock.calls == []
    assert rig.uow.create_calls == []


def test_replay_with_different_hero_intent_conflicts_before_dispatch() -> None:
    """既有终态重放时 Hero 意图不同（版本名/绑定漂移）→ 稳定冲突。"""
    _, rig = _build_rig()
    stored_request = _hero_request(context=_context(idempotency_key="ik-h3"))
    journal = _journal_record(
        status=MutationStatus.COMPLETED,
        idempotency_key=stored_request.context.idempotency_key,
        payload_ref=_payload_ref(stored_request.snapshot),
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, stored_request.to_intent(), stored_request.sku_request,
          stored_request.initial_hero_version_intent)
    different = _hero_request(
        context=_context(idempotency_key="ik-h3"),
        mutation_id="mut-0001",
    )
    tampered = replace(different.initial_hero_version_intent,
                       version_name="Otra-versión")
    different = replace(different, initial_hero_version_intent=tampered)
    with pytest.raises(ConflictError) as exc:
        rig.executor.execute(different)
    assert exc.value.details == {"reason": "hero_intent_mismatch"}
    assert rig.files.stages == []
    assert rig.uow.create_calls == []
    assert len(rig.uow.finalize_calls) == 0


def test_stored_corrupt_hero_intent_fails_closed_before_dispatch() -> None:
    """既有 mutation 的持久 Hero 行损坏：ConfigurationError（不猜测、不重放）。"""
    _, rig = _build_rig()
    stored_request = _hero_request(context=_context(idempotency_key="ik-h4"))
    journal = _journal_record(
        status=MutationStatus.COMPLETED,
        idempotency_key=stored_request.context.idempotency_key,
        payload_ref=_payload_ref(stored_request.snapshot),
        created_at=_fixed_time(seconds=5),
        updated_at=_fixed_time(seconds=6),
        completed_at=_fixed_time(seconds=6),
    )
    _seed(rig, journal, stored_request.to_intent(), stored_request.sku_request,
          stored_request.initial_hero_version_intent)
    rig.sku_intents.hero_corrupt.add("mut-0001")
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(stored_request)
    assert exc.value.details == {"reason": "corrupt_stored_hero_intent"}
    assert rig.files.stages == []
    assert rig.uow.create_calls == []


class _SkuOnlyRepository:
    """只读 SKU 面（既有/离线迁移栈的仓储形状；无 Hero 读取面）。"""

    def get(self, mutation_id: str) -> SkuAllocationRequest | None:
        return None


def _base_repo_rig() -> SimpleNamespace:
    trace: list[tuple[str, object]] = []
    lock = _FakeWriteLock(trace)
    probe = lambda: lock.held
    gate = _FakeWriteGate(trace, probe)
    clock = _FakeClock(trace, probe, [_fixed_time(seconds=10), _fixed_time(seconds=20)])
    store: dict[str, MutationJournalRecord] = {}
    journal = _FakeJournalRepository(trace, probe, store)
    intents = _FakeIntentRepository(trace, probe)
    sku_intents = _SkuOnlyRepository()
    files = _FakeFileRepository(trace, probe)
    revisions = _FakeRevisionRepository(trace, probe)
    uow = _FakeProductApplyUnitOfWork(trace, probe, store, intents.intents, {}, {})
    precondition = _FakePreconditionChecker(trace, probe)
    executor = ProductApplyExecutor(
        write_lock=lock,
        maintenance_gate=gate,
        journal_repository=journal,
        intent_repository=intents,
        product_apply_intent_repository=sku_intents,
        revision_metadata_repository=revisions,
        snapshot_repository=files,
        unit_of_work=uow,
        precondition_checker=precondition,
        clock=clock,
    )
    return SimpleNamespace(executor=executor, files=files, uow=uow,
                           clock=clock, journal=journal)


def test_hero_request_on_legacy_base_repository_fails_closed() -> None:
    """仓储无 Hero 读取面时携带 Hero 的请求必须 ConfigurationError（不静默丢弃）。"""
    rig = _base_repo_rig()
    request = _hero_request()
    with pytest.raises(ConfigurationError) as exc:
        rig.executor.execute(request)
    assert exc.value.details == {"reason": "hero_intent_repository_required"}
    assert rig.files.stages == []
    assert rig.uow.create_calls == []
    assert rig.clock.calls == []


def test_legacy_base_repository_without_hero_keeps_old_behavior() -> None:
    """仓储无 Hero 读取面 + 无 Hero 请求：既有 Product Apply 行为完全不变。"""
    rig = _base_repo_rig()
    result = rig.executor.execute(_apply_request())
    assert result.replayed is False
    assert result.status is MutationStatus.COMPLETED
    assert len(rig.uow.finalize_calls) == 1
    # 锁外 best-effort 清理照常。
    assert rig.files.discarded
