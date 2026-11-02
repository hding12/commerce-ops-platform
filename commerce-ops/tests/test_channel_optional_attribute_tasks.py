"""Durable async optional attribute task behavior with synthetic dependencies."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading

import pytest

from commerce_ops.application.channel import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.channel.optional_attribute_tasks import (
    OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION,
    OptionalAttributeTask,
    OptionalAttributeTaskService,
    OptionalAttributeTaskStatus,
)
from commerce_ops.application.channel.optional_attributes import OptionalAttributeSuggestion
from commerce_ops.application.contracts import Capability, ConflictError, ExecutionContext, NotFoundError, PermissionDeniedError, Source
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.optional_attribute_task_repository import SQLiteOptionalAttributeTaskRepository


T0 = dt.datetime(2026, 10, 18, 10, 0, tzinfo=dt.timezone.utc)


def account() -> ChannelAccount:
    return ChannelAccount(
        channel=Channel.PARIS,
        channel_account_key="paris-test",
        display_name="Synthetic Paris",
        credential_ref="invalid-placeholder",
        status=ChannelAccountStatus.ENABLED,
        config_profile={},
        created_at=T0,
    )


def context(actor: str = "editor") -> ExecutionContext:
    return ExecutionContext(
        actor=actor, source=Source.WEB,
        capabilities=frozenset({Capability.READ, Capability.AI_INVOKE}),
    )


class Gate:
    def __init__(self) -> None:
        self.enabled = True
        self.calls = 0

    def require_write_allowed(self, _ctx: ExecutionContext, _operation: str) -> None:
        self.calls += 1
        if not self.enabled:
            raise PermissionDeniedError("writes are disabled", details={"reason": "maintenance_read_only"})

    def require_write_allowed_in_transaction(self, ctx: ExecutionContext, operation: str, _conn: object) -> None:
        self.require_write_allowed(ctx, operation)


class Suggest:
    def __init__(self, *, rejected: bool = False) -> None:
        self.calls = 0
        self.rejected = rejected

    def suggest(self, *_args: object, **_kwargs: object) -> OptionalAttributeSuggestion:
        self.calls += 1
        rejected = ()
        if self.rejected:
            from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
            from commerce_ops.application.channel.adapter import CategoryAttribute
            metadata = {}
            output = {"schema_version": "attribute-advisory.v1", "product_attributes": [], "variant_attributes": [{
                "variant_key": "STD", "attribute_id": "SIZE", "value": "XXXL", "evidence_ids": [],
                "confidence": "medium", "state": "suggested", "blank_reason": ""}], "conflicts": []}
            parsed = parse_advisory_output(output, product_attributes=[],
                variant_attributes=[CategoryAttribute("SIZE", domain=("S", "M", "L"))],
                variant_keys=["STD"], claims=[], lenient_value_validation=True, metadata_collector=metadata)
            assert parsed[2] == {}
            rejected = tuple((key, tuple((aid, item["value"], item["reason"]) for aid, item in values.items()))
                for key, values in metadata["rejected_variant_suggestions"].items())
        return OptionalAttributeSuggestion(
            attributes=(("COLOR", "azul"),), hero_version_id="hero-v1",
            source_revision_id="revision-v1", rejected_variant_suggestions=rejected,
        )


class MemoryRepo:
    def __init__(self) -> None:
        self.rows: dict[str, OptionalAttributeTask] = {}
        self.keys: dict[tuple[str, str, str], str] = {}
        self.lock = threading.Lock()

    def create_or_get(self, task: OptionalAttributeTask, **_kwargs: object) -> tuple[OptionalAttributeTask, bool]:
        _gate_transaction(_kwargs)
        with self.lock:
            key = (task.actor, task.account_key, task.request_key)
            existing_id = self.keys.get(key)
            if existing_id:
                return self.rows[existing_id], False
            self.keys[key] = task.task_id
            self.rows[task.task_id] = task
            return task, True

    def claim(self, task_id: str, *, owner_id: str, at: dt.datetime, **_kwargs: object) -> OptionalAttributeTask | None:
        _gate_transaction(_kwargs)
        with self.lock:
            row = self.rows[task_id]
            if row.status is not OptionalAttributeTaskStatus.PENDING:
                return None
            claimed = _replace(row, status=OptionalAttributeTaskStatus.RUNNING, owner_id=owner_id, updated_at=at, version=1)
            self.rows[task_id] = claimed
            return claimed

    def get(self, task_id: str) -> OptionalAttributeTask | None:
        return self.rows.get(task_id)

    def complete(self, task_id: str, *, owner_id: str, at: dt.datetime, result_json: str, **_kwargs: object) -> bool:
        _gate_transaction(_kwargs)
        with self.lock:
            row = self.rows[task_id]
            if row.status is not OptionalAttributeTaskStatus.RUNNING or row.owner_id != owner_id:
                return False
            self.rows[task_id] = _replace(row, status=OptionalAttributeTaskStatus.SUCCEEDED,
                                          updated_at=at, finished_at=at, result_json=result_json, version=row.version + 1)
            return True

    def fail(self, task_id: str, *, owner_id: str, at: dt.datetime, error_code: str, **_kwargs: object) -> bool:
        _gate_transaction(_kwargs)
        with self.lock:
            row = self.rows[task_id]
            if row.status is not OptionalAttributeTaskStatus.RUNNING or row.owner_id != owner_id:
                return False
            self.rows[task_id] = _replace(row, status=OptionalAttributeTaskStatus.FAILED,
                                          updated_at=at, finished_at=at, error_code=error_code, version=row.version + 1)
            return True

def _replace(row: OptionalAttributeTask, **kwargs: object) -> OptionalAttributeTask:
    from dataclasses import replace
    return replace(row, **kwargs)


def _gate_transaction(kwargs: dict[str, object]) -> None:
    gate = kwargs.get("write_gate")
    context_value = kwargs.get("context")
    operation = kwargs.get("operation")
    if gate is not None and context_value is not None and isinstance(operation, str):
        gate.require_write_allowed_in_transaction(context_value, operation, object())


class InlineThread:
    def __init__(self, *, target: object, args: tuple[object, ...], **_kwargs: object) -> None:
        self.target = target
        self.args = args

    def start(self) -> None:
        self.target(*self.args)  # type: ignore[operator]


class BufferedThread(InlineThread):
    pending: list["BufferedThread"] = []

    def start(self) -> None:
        self.pending.append(self)


def make_service(repo: object, sugg: Suggest, gate: Gate, *, clock: object = lambda: T0,
                 owner_id: str = "owner-one", thread_factory: object = InlineThread) -> OptionalAttributeTaskService:
    return OptionalAttributeTaskService(
        suggestions=sugg, repository=repo, write_gate=gate, clock=clock,
        id_factory=lambda: "task-" + str(len(getattr(repo, "rows", {})) + 1),
        owner_id=owner_id, thread_factory=thread_factory,
    )


def start(service: OptionalAttributeTaskService, *, request_key: str = "req-1", description: str = "private description",
          evidence_preview_id: str = "preview-1"):
    return service.start(
        account(), context(), request_key=request_key, product_key="product-1",
        source_revision_id="revision-v1", category_id="family-1", paris_category_id="leaf-1",
        hero_version_id="hero-v1", description=description,
        evidence_preview_id=evidence_preview_id, approved_evidence_ids=["evidence-1"],
        locked_attributes=["COLOR"], locked_variant_attributes={"sku-1": ["SIZE"]},
    )


def test_idempotency_returns_persisted_result_and_rejects_request_drift() -> None:
    repo, sugg, gate = MemoryRepo(), Suggest(), Gate()
    service = make_service(repo, sugg, gate)

    first = start(service)
    again = start(service)
    assert first.task.task_id == again.task.task_id
    assert again.created is False
    assert sugg.calls == 1
    assert first.task.status is OptionalAttributeTaskStatus.RUNNING
    stored = service.get(first.task.task_id, account(), context())
    assert stored.status is OptionalAttributeTaskStatus.SUCCEEDED
    assert json.loads(stored.result_json or "{}")["attributes"] == {"COLOR": "azul"}
    with pytest.raises(ConflictError) as exc:
        start(service, description="changed description")
    assert getattr(exc.value, "details", {}).get("reason") == "idempotency_conflict"


def test_actor_scope_gate_and_deadline_never_dispatch_again() -> None:
    BufferedThread.pending.clear()
    repo, sugg, gate = MemoryRepo(), Suggest(), Gate()
    current_time = [T0]
    service = make_service(repo, sugg, gate, clock=lambda: current_time[0], thread_factory=BufferedThread)
    started = start(service)
    assert started.task.status is OptionalAttributeTaskStatus.RUNNING
    with pytest.raises(NotFoundError):
        service.get(started.task.task_id, account(), context("another-actor"))

    expired_service = make_service(repo, sugg, gate, clock=lambda: current_time[0],
                                  owner_id="owner-two", thread_factory=BufferedThread)
    assert start(expired_service).task.task_id == started.task.task_id
    assert len(BufferedThread.pending) == 1
    current_time[0] = T0 + dt.timedelta(seconds=601)
    gate_calls = gate.calls
    expired = expired_service.get(started.task.task_id, account(), context())
    assert expired.status is OptionalAttributeTaskStatus.INTERRUPTED
    assert gate.calls == gate_calls
    assert repo.rows[started.task.task_id].status is OptionalAttributeTaskStatus.RUNNING
    duplicate = start(expired_service)
    assert duplicate.task.task_id == started.task.task_id
    assert duplicate.task.status is OptionalAttributeTaskStatus.INTERRUPTED
    assert len(BufferedThread.pending) == 1
    pending = BufferedThread.pending.pop()
    pending.target(*pending.args)  # expired claim must not invoke the suggestion service
    assert sugg.calls == 0
    with pytest.raises(PermissionDeniedError):
        gate.enabled = False
        start(make_service(repo, sugg, gate), request_key="req-2")
    assert OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION == "channel.optional_attribute_task"


def test_maintenance_gate_during_provider_call_prevents_terminal_success() -> None:
    repo, gate = MemoryRepo(), Gate()

    class ProviderThenDisable:
        calls = 0

        def suggest(self, *_args: object, **_kwargs: object) -> OptionalAttributeSuggestion:
            self.calls += 1
            gate.enabled = False
            return OptionalAttributeSuggestion(
                attributes=(("COLOR", "azul"),), hero_version_id="hero-v1",
                source_revision_id="revision-v1",
            )

    sugg = ProviderThenDisable()
    service = make_service(repo, sugg, gate)
    started = start(service)
    assert started.task.status is OptionalAttributeTaskStatus.RUNNING
    assert repo.rows[started.task.task_id].status is OptionalAttributeTaskStatus.RUNNING
    assert sugg.calls == 1


def test_sqlite_result_is_persisted_without_description(tmp_path) -> None:
    database = SQLiteDatabase(tmp_path / "tasks.sqlite3")
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO channel_accounts (channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("paris-test", "paris", "Synthetic Paris", "enabled", "invalid-placeholder", "{}", "2026-10-18T10:00:00.000000+00:00"),
        )
    finally:
        conn.close()
    repo = SQLiteOptionalAttributeTaskRepository(database)
    sugg, gate = Suggest(rejected=True), Gate()
    service = make_service(repo, sugg, gate, thread_factory=InlineThread)
    result = start(service)
    stored = repo.get(result.task.task_id)
    assert stored is not None and stored.status is OptionalAttributeTaskStatus.SUCCEEDED
    persisted = json.loads(stored.result_json or "{}")
    assert persisted["rejected_variant_suggestions"] == {"STD": {
        "SIZE": {"value": "XXXL", "reason": "model_output_invalid"}}}
    assert persisted["variant_attributes"] == {}
    conn = database.connect()
    try:
        raw = conn.execute("SELECT * FROM optional_attribute_tasks WHERE task_id=?", (stored.task_id,)).fetchone()
        assert "private description" not in " ".join(str(raw[key]) for key in raw.keys() if raw[key] is not None)
        assert raw["request_fingerprint"] and raw["evidence_binding_sha256"]
        assert raw["status"] == "succeeded"
    finally:
        conn.close()
    assert sugg.calls == 1
    replay_sugg = Suggest()
    replay = OptionalAttributeTaskService(
        suggestions=replay_sugg, repository=SQLiteOptionalAttributeTaskRepository(database),
        write_gate=gate, clock=lambda: T0, id_factory=lambda: "different-task-id",
        owner_id="owner-after-restart", thread_factory=InlineThread,
    )
    replay_result = start(replay)
    assert replay_result.created is False
    assert replay_result.task.task_id == stored.task_id
    assert replay_sugg.calls == 0


def test_sqlite_expired_claim_is_read_only_projection_even_in_maintenance(tmp_path) -> None:
    BufferedThread.pending.clear()
    database = SQLiteDatabase(tmp_path / "expired.sqlite3")
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO channel_accounts (channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("paris-test", "paris", "Synthetic Paris", "enabled", "invalid-placeholder", "{}", "2026-10-18T10:00:00.000000+00:00"),
        )
    finally:
        conn.close()
    repo, sugg, gate = SQLiteOptionalAttributeTaskRepository(database), Suggest(), Gate()
    current = [T0]
    service = make_service(repo, sugg, gate, clock=lambda: current[0], thread_factory=BufferedThread)
    started = start(service)
    current[0] += dt.timedelta(seconds=601)
    gate.enabled = False
    gate_calls = gate.calls
    interrupted = service.get(started.task.task_id, account(), context())
    assert interrupted.status is OptionalAttributeTaskStatus.INTERRUPTED
    assert gate.calls == gate_calls
    assert repo.get(started.task.task_id).status is OptionalAttributeTaskStatus.RUNNING
    queued = BufferedThread.pending.pop()
    queued.target(*queued.args)
    assert sugg.calls == 0
    final = repo.get(started.task.task_id)
    assert final is not None and final.status is OptionalAttributeTaskStatus.RUNNING


def test_evidence_preview_token_matches_issued_format() -> None:
    # OptionalAttributesService issues ep_<unix-seconds>_<32 lowercase hex chars>.
    issued_preview_id = "ep_1792317600_" + "a" * 32
    assert len(issued_preview_id) == 46
    service = make_service(MemoryRepo(), Suggest(), Gate())
    result = start(service, evidence_preview_id=issued_preview_id)
    assert result.task.evidence_preview_id == issued_preview_id
