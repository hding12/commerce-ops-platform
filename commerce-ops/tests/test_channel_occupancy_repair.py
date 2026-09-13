from __future__ import annotations

from dataclasses import dataclass

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.occupancy_repair import (
    OCCUPANCY_REPAIR_OPERATION,
    OccupancyRepairPreview,
    OccupancyRepairService,
    OccupancyRepairSku,
)
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.inventory.allocation import ChannelAllocation, OccupancyChange, OccupancyChangeStatus
from commerce_ops.infrastructure.sqlite import SQLiteChannelAllocationRepository, SQLiteDatabase
from commerce_ops.infrastructure.sqlite.channel_repository import _store_occupancy_change_id
from commerce_ops.infrastructure.sqlite.channel_occupancy_repair import SQLiteChannelOccupancyRepairRepository

# Reuse the existing synthetic FK graph builder only.  The polluted history below
# is inserted through the allocation repository itself, so these tests do not
# depend on the current worker's occupancy-effect implementation.
from test_channel_store_sqlite import (
    AllowWriteGate,
    _ACCOUNT,
    _per_sku_docs,
    build_env,
    make_member,
    make_attempt,
    per_sku_confirm_scenario,
    t,
)


class _Gate:
    def __init__(self) -> None:
        self.calls: list[tuple[ExecutionContext, str]] = []

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self.calls.append((context, operation))


@dataclass
class _Repo:
    preview_value: OccupancyRepairPreview
    preview_calls: int = 0
    apply_calls: list[tuple[str, str, str, str | None]] | None = None

    def __post_init__(self) -> None:
        self.apply_calls = []

    def preview(self, plan_id: str) -> OccupancyRepairPreview:
        self.preview_calls += 1
        assert plan_id == self.preview_value.plan_id
        return self.preview_value

    def apply(self, plan_id: str, *, expected_fingerprint: str | None, actor: str, reason: str) -> OccupancyRepairPreview:
        assert self.apply_calls is not None
        self.apply_calls.append((plan_id, actor, reason, expected_fingerprint))
        return self.preview_value


def _context(source: Source = Source.CLI) -> ExecutionContext:
    return ExecutionContext(
        actor="admin",
        source=source,
        capabilities=capabilities_for_role(Role.ADMIN),
        idempotency_key="repair-1",
    )


def _preview() -> OccupancyRepairPreview:
    return OccupancyRepairPreview(
        plan_id="plan-1",
        operation_id="occupancy-repair:plan-1",
        skus=(OccupancyRepairSku("SKU-A", 30, 30, -20, 10, ("orig-1",)),),
        fingerprint="a" * 64,
    )


def test_preview_is_read_only_and_apply_requires_cli_admin_and_write_gate() -> None:
    repo = _Repo(_preview())
    gate = _Gate()
    service = OccupancyRepairService(repository=repo, maintenance_gate=gate)

    assert service.preview(_context(), "plan-1").skus[0].after == 10
    assert gate.calls == []
    result = service.apply(_context(), "plan-1", reason="历史 per-SKU 错误补偿", expected_fingerprint="a" * 64)
    assert result == repo.preview_value
    assert gate.calls == [(_context(), OCCUPANCY_REPAIR_OPERATION)]
    assert repo.apply_calls == [("plan-1", "admin", "历史 per-SKU 错误补偿", "a" * 64)]

    with pytest.raises(PermissionDeniedError):
        service.preview(_context(Source.WEB), "plan-1")
    with pytest.raises(PermissionDeniedError):
        service.preview(ExecutionContext(actor="viewer", source=Source.CLI, capabilities=frozenset({Capability.READ})), "plan-1")


def test_repair_requires_explicit_mode_and_reason() -> None:
    service = OccupancyRepairService(repository=_Repo(_preview()), maintenance_gate=_Gate())
    with pytest.raises(InvalidArgumentError):
        service.repair(_context(), "plan-1", preview=False)
    assert service.repair(_context(), "plan-1", preview=True).fingerprint == "a" * 64


def _seed_polluted_plan(
    db_path: str, *, uncertain: bool = False
) -> tuple[SQLiteDatabase, object, tuple[str, ...]]:
    """Build two successful per-SKU submissions with old fan-out history.

    Both submissions are marked succeeded without calling ``finalize_execution``;
    the old bad occupancy is the explicit fixture under test: each submission has
    one +5 succeeded history row for *both* SKUs.
    """
    db, store = build_env(db_path, on_hand={"sku-1": 20, "sku-2": 20})
    from commerce_ops.application.channel.services import ChannelCommandService

    service = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    members = (make_member("sku-1", quantity=5), make_member("sku-2", quantity=5))
    result = per_sku_confirm_scenario(
        store,
        service,
        plan_id="plan-repair",
        members=members,
        docs=_per_sku_docs(),
    )
    for index, queued in enumerate(result.submissions, start=1):
        sending = queued.send_started(at=t(20 + index))
        store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
        succeeded = sending.succeed(make_attempt(sending, ch.AttemptKind.SEND, ch.AttemptOutcome.SUCCEEDED, sec=30 + index))
        store.save_submission(succeeded, expected_status=ch.SubmissionStatus.SENDING)
        job = store.get_job(result.jobs[index - 1].job_id)
        running = job.start(at=t(20 + index))
        store.save_job(running, expected_status=ch.JobStatus.PENDING)
        store.save_job(running.succeed(at=t(40 + index)), expected_status=ch.JobStatus.RUNNING)

    allocations = SQLiteChannelAllocationRepository(db)
    conn = db.connect()
    try:
        with db.transaction(conn):
            confirmed = {member.internal_sku: 0 for member in members}
            unknown = {member.internal_sku: 0 for member in members}
            source_index = 0
            for submission in result.submissions:
                for member in members:
                    change_id, operation_id = _store_occupancy_change_id(
                        submission.submission_id, member.internal_sku, _ACCOUNT
                    )
                    source_index += 1
                    source_status = (
                        OccupancyChangeStatus.UNKNOWN
                        if uncertain and source_index == 1
                        else OccupancyChangeStatus.SUCCEEDED
                    )
                    if source_status is OccupancyChangeStatus.UNKNOWN:
                        unknown[member.internal_sku] += member.required_base_units
                    else:
                        confirmed[member.internal_sku] += member.required_base_units
                    allocations._commit_change_locked(
                        conn,
                        OccupancyChange(
                            change_id=change_id,
                            operation_id=operation_id,
                            internal_sku=member.internal_sku,
                            channel_account_key=_ACCOUNT,
                            quantity_delta=member.required_base_units,
                            status=source_status,
                        ),
                        ChannelAllocation(
                            internal_sku=member.internal_sku,
                            channel_account_key=_ACCOUNT,
                            confirmed_quantity=confirmed[member.internal_sku],
                            unknown_exposure_quantity=unknown[member.internal_sku],
                        ),
                    )
    finally:
        conn.close()
    return db, store, tuple(member.internal_sku for member in members)


class _Audit:
    def __init__(self) -> None:
        self.events = {}

    def append(self, event: object) -> None:
        event_id = event.event_id
        if event_id in self.events:
            raise ConflictError("duplicate audit event")
        self.events[event_id] = event

    def get(self, event_id: str) -> object | None:
        return self.events.get(event_id)

    def list(self, *, limit: int) -> tuple[object, ...]:
        return tuple(self.events.values())[:limit]


def test_sqlite_repair_preserves_owner_and_is_idempotent(tmp_path) -> None:
    db, _store, skus = _seed_polluted_plan(str(tmp_path / "repair.db"))
    repository = SQLiteChannelOccupancyRepairRepository(db)
    before = repository.preview("plan-repair")
    assert [(row.internal_sku, row.original, row.correction, row.after) for row in before.skus] == [
        ("sku-1", 10, -5, 5),
        ("sku-2", 10, -5, 5),
    ]
    audit = _Audit()
    gate = _Gate()
    service = OccupancyRepairService(repository=repository, maintenance_gate=gate, audit_repository=audit)
    applied = service.apply(_context(), "plan-repair", reason="historical fan-out repair", expected_fingerprint=before.fingerprint)
    assert all(row.correction == 0 and row.after == 5 for row in applied.skus)
    assert len(audit.events) == 1
    after_history = _history_count(db)
    replay = service.apply(_context(), "plan-repair", reason="historical fan-out repair", expected_fingerprint=applied.fingerprint)
    assert replay == applied
    assert _history_count(db) == after_history
    assert len(audit.events) == 1
    assert skus == ("sku-1", "sku-2")


def test_sqlite_repair_rejects_uncertain_history(tmp_path) -> None:
    db, _store, _skus = _seed_polluted_plan(str(tmp_path / "unknown.db"), uncertain=True)
    with pytest.raises(InvalidStateError):
        SQLiteChannelOccupancyRepairRepository(db).preview("plan-repair")


def test_sqlite_repair_transaction_failure_rolls_back(tmp_path) -> None:
    db, _store, _skus = _seed_polluted_plan(str(tmp_path / "rollback.db"))
    repository = SQLiteChannelOccupancyRepairRepository(db)

    class FailingAllocations(SQLiteChannelAllocationRepository):
        calls = 0

        def _commit_change_locked(self, conn, change, resulting):
            super()._commit_change_locked(conn, change, resulting)
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("injected repair failure")

    repository._allocations = FailingAllocations(db)
    before = repository.preview("plan-repair")
    with pytest.raises(RuntimeError):
        repository.apply("plan-repair", expected_fingerprint=before.fingerprint, actor="admin", reason="rollback test")
    assert _history_count(db) == 4
    after = repository.preview("plan-repair")
    assert after == before


def _history_count(db: SQLiteDatabase) -> int:
    conn = db.connect()
    try:
        return int(conn.execute("SELECT count(*) FROM occupancy_change_history").fetchone()[0])
    finally:
        conn.close()
