"""MaintenanceWriteGate / WriteEnablePreconditions 测试（S1-05B，V2 16.2/17.3）。

覆盖：只读 allowlist 精确匹配与伪装拒绝、require_write_allowed 每次实时读取持久
SystemStateRepository、write_enabled 仅解除维护门禁（Capability 归 Use Case）、
enable_writes/enter_maintenance 只接受 CLI Admin、显式 event_id/aware-at/非空
reason、注入的确定性 WriteEnablePreconditions（任一 false 阻止 enable，公开错误
不含路径/报告内容）、denied/failure 审计追加、成功切换只经
SystemStateAuditRepository.replace_with_audit、幂等 no-op、环境无关与真实 SQLite
重启持久化/并发集成。测试只用内存 fake 与 tmp_path SQLite。
"""

from __future__ import annotations

import datetime as dt
import json
import threading

import pytest

from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.system import (
    MAINTENANCE_READ_ONLY_ALLOWLIST,
    MaintenanceWriteGate,
    SystemRuntimeMode,
    SystemRuntimeState,
    SystemStateAuditRepository,
    SystemStateRepository,
    WriteEnablePreconditions,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.system import (
    SQLiteSystemStateAuditRepository,
    SQLiteSystemStateRepository,
)

_ENABLE = "system.enable_writes"
_MAINTENANCE = "system.enter_maintenance"
_OBJECT_TYPE = "system.state"
_OBJECT_ID = "runtime"
_SHA = "a" * 64


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _cli_admin(actor: str = "admin-1", **overrides: object) -> ExecutionContext:
    values: dict[str, object] = {
        "actor": actor,
        "source": Source.CLI,
        "capabilities": capabilities_for_role(Role.ADMIN),
        "request_id": "req-1",
    }
    values.update(overrides)
    return ExecutionContext(**values)  # type: ignore[arg-type]


def _cli_viewer(actor: str = "viewer-1") -> ExecutionContext:
    return _cli_admin(actor=actor, capabilities=frozenset({Capability.READ}))


def _web_admin(actor: str = "web-admin-1") -> ExecutionContext:
    return _cli_admin(actor=actor, source=Source.WEB)


def _preconditions(**overrides: object) -> WriteEnablePreconditions:
    values: dict[str, object] = {
        "migration_complete": True,
        "migration_report_sha256": _SHA,
        "schema_current": True,
        "data_root_verified": True,
        "write_lock_verified": True,
    }
    values.update(overrides)
    return WriteEnablePreconditions(**values)  # type: ignore[arg-type]


def _write_enabled_state(**overrides: object) -> SystemRuntimeState:
    values: dict[str, object] = {
        "mode": SystemRuntimeMode.WRITE_ENABLED,
        "updated_at": _at(30),
        "updated_by": "admin-1",
        "reason": "stage 1 gates passed",
    }
    values.update(overrides)
    return SystemRuntimeState(**values)  # type: ignore[arg-type]


# ------------------------------------------------------------ fakes


class _FakeSystemStateRepository:
    """记录读取/替换调用的 SystemStateRepository 桩。"""

    def __init__(self, state: SystemRuntimeState | None = None) -> None:
        self._state = state if state is not None else SystemRuntimeState.default()
        self.get_calls = 0
        self.replace_calls: list[SystemRuntimeState] = []

    def get(self) -> SystemRuntimeState:
        self.get_calls += 1
        return self._state

    def replace(self, state: SystemRuntimeState) -> None:
        self.replace_calls.append(state)
        self._state = state

    def set(self, state: SystemRuntimeState) -> None:
        self._state = state

    @property
    def state(self) -> SystemRuntimeState:
        return self._state


class _FakeSystemStateAuditRepository:
    """记录 replace_with_audit 调用；可注入失败。

    绑定 ``state_repo`` 时成功写入会同步推进只读状态源（模拟真实 SQLite 下两个
    Repository 共享同一数据库的可见性）。
    """

    def __init__(
        self,
        *,
        error: Exception | None = None,
        state_repo: "_FakeSystemStateRepository | None" = None,
    ) -> None:
        self.calls: list[tuple[SystemRuntimeState, AuditEvent]] = []
        self._error = error
        self._state_repo = state_repo

    def replace_with_audit(self, state: SystemRuntimeState, event: AuditEvent) -> None:
        if self._error is not None:
            raise self._error
        self.calls.append((state, event))
        if self._state_repo is not None:
            self._state_repo.set(state)


class _FakeAuditRepository:
    """最小追加式审计桩（重复 event_id 抛 ConflictError）。"""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.events: list[AuditEvent] = []
        self._error = error

    def append(self, event: AuditEvent) -> None:
        if self._error is not None:
            raise self._error
        if any(existing.event_id == event.event_id for existing in self.events):
            raise ConflictError(
                "audit event already exists",
                details={"reason": "duplicate_event_id"},
            )
        self.events.append(event)

    def get(self, event_id: str) -> AuditEvent | None:
        for event in self.events:
            if event.event_id == event_id:
                return event
        return None

    def list(self, *, limit: int) -> list[AuditEvent]:
        return self.events[:limit]


def _gate(
    state_repo: _FakeSystemStateRepository | None = None,
    state_audit_repo: _FakeSystemStateAuditRepository | None = None,
    audit_repo: _FakeAuditRepository | None = None,
) -> tuple[
    MaintenanceWriteGate,
    _FakeSystemStateRepository,
    _FakeSystemStateAuditRepository,
    _FakeAuditRepository,
]:
    states = state_repo if state_repo is not None else _FakeSystemStateRepository()
    audits = audit_repo if audit_repo is not None else _FakeAuditRepository()
    if state_audit_repo is None:
        atomic = _FakeSystemStateAuditRepository(state_repo=states)
    else:
        atomic = state_audit_repo
    gate = MaintenanceWriteGate(
        system_state_repository=states,
        state_audit_repository=atomic,
        audit_repository=audits,
    )
    return gate, states, atomic, audits


def _assert_public_safe(error: CommerceOpsError) -> None:
    blob = f"{error} | {error!r} | {json.dumps(error.to_public(), sort_keys=True)}"
    for forbidden in (_SHA, "/", "C:", "\\", "report.json", "workspace", "secrets"):
        assert forbidden not in blob


# ------------------------------------------------------------ 公共常量与 DTO


def test_allowlist_is_exact_read_only_maintenance_tokens() -> None:
    assert MAINTENANCE_READ_ONLY_ALLOWLIST == frozenset(
        {"system.status", "system.doctor", "system.backup"}
    )


def test_write_enable_preconditions_is_frozen_named_dto_with_slots() -> None:
    preconditions = _preconditions()
    assert not hasattr(preconditions, "__dict__")
    assert preconditions.migration_complete is True
    assert preconditions.migration_report_sha256 == _SHA
    assert preconditions.schema_current is True
    assert preconditions.data_root_verified is True
    assert preconditions.write_lock_verified is True
    with pytest.raises(Exception):
        preconditions.migration_complete = False  # type: ignore[misc]


def test_preconditions_repr_is_redacted() -> None:
    assert "WriteEnablePreconditions(<redacted>)" == repr(_preconditions())
    assert _SHA not in repr(_preconditions())


def test_preconditions_rejects_non_bool_facts() -> None:
    for field in ("migration_complete", "schema_current", "data_root_verified", "write_lock_verified"):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _preconditions(**{field: "yes"})  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": field, "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        _preconditions(migration_complete=None)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _preconditions(schema_current=1)  # type: ignore[arg-type]


def test_preconditions_validates_and_normalizes_report_sha256() -> None:
    # 大写十六进制输入归一化为小写（与 sha256 统一小写约定一致）
    assert _preconditions(migration_report_sha256="AB" * 32).migration_report_sha256 == "ab" * 32
    assert _preconditions(migration_report_sha256="A" * 64).migration_report_sha256 == "a" * 64
    # None 表示「尚无迁移报告」
    assert _preconditions(migration_report_sha256=None).migration_report_sha256 is None
    # 非法字符串形态一律拒绝，且不回显输入值（空串是任何串的子串，跳过包含断言）
    for bad in ("", "not-a-hash", "z" * 64, "g" + "a" * 63):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _preconditions(migration_report_sha256=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {
            "field": "migration_report_sha256",
            "reason": "invalid_sha256",
        }
        if bad:
            assert bad not in str(exc_info.value)
    # 非字符串输入 → invalid_type
    for bad in (42, b"a" * 64, object()):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _preconditions(migration_report_sha256=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {
            "field": "migration_report_sha256",
            "reason": "invalid_type",
        }


# ------------------------------------------------------------ 协议面


class _StubStateAuditRepository:
    def replace_with_audit(self, state: SystemRuntimeState, event: AuditEvent) -> None: ...


def test_system_state_audit_repository_protocol_surface() -> None:
    assert set(SystemStateAuditRepository.__protocol_attrs__) == {"replace_with_audit"}
    assert isinstance(_StubStateAuditRepository(), SystemStateAuditRepository)


def test_gate_constructor_requires_injected_repositories() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        MaintenanceWriteGate(
            system_state_repository=None,  # type: ignore[arg-type]
            state_audit_repository=_FakeSystemStateAuditRepository(),
            audit_repository=_FakeAuditRepository(),
        )
    assert exc_info.value.details == {"field": "system_state_repository", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        MaintenanceWriteGate(
            system_state_repository=_FakeSystemStateRepository(),
            state_audit_repository=object(),  # type: ignore[arg-type]
            audit_repository=_FakeAuditRepository(),
        )
    with pytest.raises(InvalidArgumentError):
        MaintenanceWriteGate(
            system_state_repository=_FakeSystemStateRepository(),
            state_audit_repository=_FakeSystemStateAuditRepository(),
            audit_repository=None,  # type: ignore[arg-type]
        )


# ------------------------------------------------------------ require_write_allowed


def test_require_write_allowed_allows_only_allowlist_in_maintenance() -> None:
    gate, _, _, _ = _gate()  # 默认 maintenance_read_only
    for operation in ("system.status", "system.doctor", "system.backup"):
        gate.require_write_allowed(_cli_viewer(), operation)


@pytest.mark.parametrize(
    "operation",
    [
        "system.status.evil",  # 后缀伪装
        "system.status.extra",
        "notsystem.status",  # 前缀伪装
        "system_doctor",
        "system.status2",
        "product.apply",  # 普通写操作
        "backup",  # 裸 token（非完整点分形态）
    ],
)
def test_require_write_allowed_denies_spoofed_or_unknown_tokens_in_maintenance(operation: str) -> None:
    gate, states, _, audit_repo = _gate()
    with pytest.raises(PermissionDeniedError) as exc_info:
        gate.require_write_allowed(_cli_admin(), operation)
    assert exc_info.value.code is ErrorCode.FORBIDDEN
    assert exc_info.value.details == {"reason": "maintenance_read_only"}
    # deny 是纯检查：不改状态、不追加审计
    assert states.replace_calls == []
    assert audit_repo.events == []


def test_require_write_allowed_reads_fresh_persistent_state_every_call() -> None:
    states = _FakeSystemStateRepository()
    gate, states, _, _ = _gate(state_repo=states)
    # 第一次：maintenance → 写操作被拒
    with pytest.raises(PermissionDeniedError):
        gate.require_write_allowed(_cli_admin(), "product.apply")
    # 第二次：同一 gate 实例，状态已被持久切换为 write_enabled → 放行
    states.set(_write_enabled_state())
    gate.require_write_allowed(_cli_admin(), "product.apply")
    assert states.get_calls == 2  # 每次都实时读取，不缓存


def test_write_enabled_only_lifts_maintenance_gate() -> None:
    states = _FakeSystemStateRepository(state=_write_enabled_state())
    gate, _, _, _ = _gate(state_repo=states)
    # 任意写操作（含未知 token）在 write_enabled 下放行——Capability 授权由 Use Case 负责
    for operation in ("product.apply", "channel.publish", "system.status"):
        gate.require_write_allowed(_cli_viewer(), operation)


def test_require_write_allowed_still_validates_operation_shape() -> None:
    gate, _, _, _ = _gate()
    for operation in ("", "   ", None, 42, "Product.apply", "product. apply", "product..apply", "product."):
        with pytest.raises(InvalidArgumentError) as exc_info:
            gate.require_write_allowed(_cli_admin(), operation)  # type: ignore[arg-type]
        assert exc_info.value.details["field"] == "operation"


def test_require_write_allowed_requires_execution_context() -> None:
    gate, _, _, _ = _gate()
    with pytest.raises(InvalidArgumentError) as exc_info:
        gate.require_write_allowed(None, "system.status")  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "context", "reason": "invalid_type"}


def test_require_write_allowed_propagates_storage_failure_fail_closed(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "unmigrated.db"))
    gate = MaintenanceWriteGate(
        system_state_repository=SQLiteSystemStateRepository(database),
        state_audit_repository=_FakeSystemStateAuditRepository(),
        audit_repository=_FakeAuditRepository(),
    )
    with pytest.raises(CommerceOpsError) as exc_info:
        gate.require_write_allowed(_cli_admin(), "product.apply")
    assert exc_info.value.code is ErrorCode.CONFIGURATION


# ------------------------------------------------------------ enable_writes：参数与授权


def test_enable_writes_requires_valid_arguments_before_authorization() -> None:
    gate, states, _, audit_repo = _gate()
    with pytest.raises(InvalidArgumentError) as exc_info:
        gate.enable_writes(
            _web_admin(), reason="", event_id="evt-1", occurred_at=_at(1), preconditions=_preconditions()
        )
    assert exc_info.value.details == {"field": "reason", "reason": "empty"}
    with pytest.raises(InvalidArgumentError):
        gate.enable_writes(
            _web_admin(), reason="go", event_id="evt 1", occurred_at=_at(1), preconditions=_preconditions()
        )
    with pytest.raises(ValueError):  # naive 时间与既有 DTO 约定一致
        gate.enable_writes(
            _web_admin(),
            reason="go",
            event_id="evt-1",
            occurred_at=dt.datetime(2026, 1, 1),
            preconditions=_preconditions(),
        )
    with pytest.raises(InvalidArgumentError):
        gate.enable_writes(
            _web_admin(), reason="go", event_id="evt-1", occurred_at=None, preconditions=_preconditions()  # type: ignore[arg-type]
        )
    with pytest.raises(InvalidArgumentError):
        gate.enable_writes(
            _web_admin(), reason="go", event_id=None, occurred_at=_at(1), preconditions=_preconditions()  # type: ignore[arg-type]
        )
    with pytest.raises(InvalidArgumentError) as exc_info:
        gate.enable_writes(
            _web_admin(), reason="go", event_id="evt-1", occurred_at=_at(1), preconditions=None  # type: ignore[arg-type]
        )
    assert exc_info.value.details == {"field": "preconditions", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        gate.enable_writes(  # type: ignore[arg-type]
            None, reason="go", event_id="evt-1", occurred_at=_at(1), preconditions=_preconditions()
        )
    # 参数错误不产生任何审计或状态写入
    assert states.replace_calls == []
    assert audit_repo.events == []


def test_enable_writes_rejects_non_cli_source_and_keeps_state() -> None:
    gate, states, _, audit_repo = _gate()
    with pytest.raises(PermissionDeniedError) as exc_info:
        gate.enable_writes(
            _web_admin(), reason="go live", event_id="evt-1", occurred_at=_at(1), preconditions=_preconditions()
        )
    assert exc_info.value.code is ErrorCode.FORBIDDEN
    assert exc_info.value.details == {"reason": "cli_source_required"}
    assert states.state == SystemRuntimeState.default()
    assert states.replace_calls == []
    # denied 审计事件：确定性、不含调用方自由文本 reason、不含 secret/路径
    assert len(audit_repo.events) == 1
    denied = audit_repo.events[0]
    assert denied.event_id == "evt-1"
    assert denied.actor == "web-admin-1"
    assert denied.source is Source.WEB
    assert denied.action == _ENABLE
    assert denied.object_type == _OBJECT_TYPE
    assert denied.object_id == _OBJECT_ID
    assert denied.result is AuditResult.DENIED
    assert denied.reason == "system mode switches require the cli source"
    assert denied.occurred_at == _at(1)
    assert denied.change_summary is None
    _assert_public_safe(exc_info.value)


def test_enable_writes_rejects_missing_admin_capability_and_keeps_state() -> None:
    gate, states, _, audit_repo = _gate()
    with pytest.raises(PermissionDeniedError) as exc_info:
        gate.enable_writes(
            _cli_viewer(), reason="go live", event_id="evt-1", occurred_at=_at(1), preconditions=_preconditions()
        )
    assert exc_info.value.details == {"reason": "admin_capability_required"}
    assert states.state == SystemRuntimeState.default()
    assert len(audit_repo.events) == 1
    assert audit_repo.events[0].result is AuditResult.DENIED
    assert audit_repo.events[0].reason == "actor lacks the admin capability"
    _assert_public_safe(exc_info.value)


def test_worker_source_cannot_enable_writes() -> None:
    gate, _, _, _ = _gate()
    worker = ExecutionContext(
        actor="system:nightly",
        source=Source.WORKER,
        capabilities=frozenset({Capability.ADMIN}),
        request_id="req-1",
        triggered_by="admin-1",
    )
    with pytest.raises(PermissionDeniedError) as exc_info:
        gate.enable_writes(
            worker, reason="go", event_id="evt-1", occurred_at=_at(1), preconditions=_preconditions()
        )
    assert exc_info.value.details == {"reason": "cli_source_required"}


def test_worker_denied_switch_still_appends_valid_audit_event(sqlite_gate) -> None:
    """worker 来源的 denied 事件本身必须是合法可持久化审计事件（actor=system:<job>
    且带 triggered_by），证明所有结果路径都产生可存事件。"""
    database, gate = sqlite_gate
    worker = ExecutionContext(
        actor="system:nightly",
        source=Source.WORKER,
        capabilities=frozenset({Capability.ADMIN}),
        request_id="req-1",
        triggered_by="admin-1",
    )
    with pytest.raises(PermissionDeniedError):
        gate.enable_writes(
            worker, reason="go", event_id="evt-worker-denied", occurred_at=_at(1), preconditions=_preconditions()
        )
    stored = SQLiteAuditEventRepository(database).get("evt-worker-denied")
    assert stored is not None
    assert stored.source is Source.WORKER
    assert stored.actor == "system:nightly"
    assert stored.triggered_by == "admin-1"
    assert stored.result is AuditResult.DENIED
    assert SQLiteSystemStateRepository(database).get() == SystemRuntimeState.default()


# ------------------------------------------------------------ enable_writes：preconditions


@pytest.mark.parametrize(
    ("field", "expected_precondition"),
    [
        ("migration_complete", "migration_complete"),
        ("schema_current", "schema_current"),
        ("data_root_verified", "data_root_verified"),
        ("write_lock_verified", "write_lock_verified"),
        ("migration_report_sha256", "migration_report_sha256"),
    ],
)
def test_enable_writes_blocks_on_any_false_precondition(
    field: str, expected_precondition: str
) -> None:
    gate, states, atomic, audit_repo = _gate()
    overrides: dict[str, object] = {field: None if field == "migration_report_sha256" else False}
    with pytest.raises(InvalidStateError) as exc_info:
        gate.enable_writes(
            _cli_admin(),
            reason="go live",
            event_id="evt-1",
            occurred_at=_at(1),
            preconditions=_preconditions(**overrides),  # type: ignore[arg-type]
        )
    assert exc_info.value.code is ErrorCode.INVALID_STATE
    assert exc_info.value.details == {
        "reason": "precondition_failed",
        "precondition": expected_precondition,
    }
    # 保持原状态（无任何 replace_with_audit / replace）
    assert states.state == SystemRuntimeState.default()
    assert states.replace_calls == []
    assert atomic.calls == []
    # failure 审计事件
    assert len(audit_repo.events) == 1
    event = audit_repo.events[0]
    assert event.result is AuditResult.FAILURE
    assert event.reason == f"write enablement precondition failed: {expected_precondition}"
    _assert_public_safe(exc_info.value)


def test_enable_writes_authorization_failure_precedes_preconditions() -> None:
    """授权失败先于 precondition 评估：web admin 即使全部条件通过也先被拒。"""
    gate, _, _, _ = _gate()
    with pytest.raises(PermissionDeniedError) as exc_info:
        gate.enable_writes(
            _web_admin(), reason="go", event_id="evt-1", occurred_at=_at(1), preconditions=_preconditions()
        )
    assert exc_info.value.details == {"reason": "cli_source_required"}


# ------------------------------------------------------------ enable_writes：成功路径


def test_enable_writes_transitions_atomically_and_returns_new_state() -> None:
    gate, states, atomic, audit_repo = _gate()
    result = gate.enable_writes(
        _cli_admin(),
        reason="  stage 1 gates passed  ",
        event_id="evt-enable-1",
        occurred_at=_at(1),
        preconditions=_preconditions(),
    )
    # 目标状态：write_enabled + 完整更新元数据（reason 清洗后）
    expected = _write_enabled_state(updated_at=_at(1), reason="stage 1 gates passed")
    assert result == expected
    # 状态只经 replace_with_audit 写入，绝不经普通 replace/append
    assert len(atomic.calls) == 1
    written_state, written_event = atomic.calls[0]
    assert written_state == expected
    assert states.replace_calls == []
    assert audit_repo.events == []
    # 成功审计事件确定性：字段齐全、含旧→新模式摘要、reason 与状态一致
    assert written_event.event_id == "evt-enable-1"
    assert written_event.actor == "admin-1"
    assert written_event.source is Source.CLI
    assert written_event.request_id == "req-1"
    assert written_event.action == _ENABLE
    assert written_event.object_type == _OBJECT_TYPE
    assert written_event.object_id == _OBJECT_ID
    assert written_event.result is AuditResult.SUCCESS
    assert written_event.occurred_at == _at(1)
    assert written_event.reason == "stage 1 gates passed"
    assert written_event.change_summary == {
        "previous_mode": "maintenance_read_only",
        "new_mode": "write_enabled",
    }


def test_enable_writes_from_explicit_maintenance_state_records_previous_mode() -> None:
    previous = SystemRuntimeState(
        mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
        updated_at=_at(9),
        updated_by="admin-0",
        reason="entered maintenance",
    )
    states = _FakeSystemStateRepository(state=previous)
    gate, _, atomic, _ = _gate(state_repo=states)
    gate.enable_writes(
        _cli_admin(),
        reason="gates passed",
        event_id="evt-enable-2",
        occurred_at=_at(10),
        preconditions=_preconditions(),
    )
    assert atomic.calls[0][1].change_summary == {
        "previous_mode": "maintenance_read_only",
        "new_mode": "write_enabled",
    }


def test_enable_writes_storage_failure_never_opens_writes() -> None:
    storage_error = ConfigurationError(
        "system state storage is not available",
        details={"reason": "storage_unavailable"},
    )
    atomic = _FakeSystemStateAuditRepository(error=storage_error)
    states = _FakeSystemStateRepository()
    gate, states, _, audit_repo = _gate(state_repo=states, state_audit_repo=atomic)
    with pytest.raises(CommerceOpsError) as exc_info:
        gate.enable_writes(
            _cli_admin(),
            reason="go live",
            event_id="evt-enable-1",
            occurred_at=_at(1),
            preconditions=_preconditions(),
        )
    assert exc_info.value is storage_error
    # 旧状态保持、无成功审计、无任何写入渠道被触碰
    assert states.state == SystemRuntimeState.default()
    assert states.replace_calls == []
    assert audit_repo.events == []


def test_enable_writes_audit_failure_on_denied_path_keeps_state_closed() -> None:
    """审计存储失败时仍不得开放写入：denied 事件无法追加 → 异常向上传播，状态不变。"""
    audit_error = ConfigurationError("audit storage is not available", details={"reason": "storage_unavailable"})
    audit_repo = _FakeAuditRepository(error=audit_error)
    states = _FakeSystemStateRepository()
    gate, states, atomic, _ = _gate(state_repo=states, audit_repo=audit_repo)
    with pytest.raises(CommerceOpsError) as exc_info:
        gate.enable_writes(
            _web_admin(), reason="go", event_id="evt-1", occurred_at=_at(1), preconditions=_preconditions()
        )
    assert exc_info.value is audit_error
    assert states.state == SystemRuntimeState.default()
    assert atomic.calls == []
    assert states.replace_calls == []


def test_enable_writes_idempotent_noop_when_already_enabled() -> None:
    current = _write_enabled_state()
    states = _FakeSystemStateRepository(state=current)
    gate, states, atomic, audit_repo = _gate(state_repo=states)
    result = gate.enable_writes(
        _cli_admin(),
        reason="repeat request",
        event_id="evt-repeat",
        occurred_at=_at(40),
        preconditions=_preconditions(),
    )
    # 幂等 no-op：返回当前状态；不写状态、不追加任何审计
    assert result == current
    assert states.get_calls == 1
    assert states.replace_calls == []
    assert atomic.calls == []
    assert audit_repo.events == []


# ------------------------------------------------------------ enter_maintenance


def test_enter_maintenance_requires_cli_admin() -> None:
    gate, states, _, audit_repo = _gate(state_repo=_FakeSystemStateRepository(state=_write_enabled_state()))
    denied_reasons = []
    for index, bad_context in enumerate((_web_admin(), _cli_viewer())):
        with pytest.raises(PermissionDeniedError) as exc_info:
            gate.enter_maintenance(
                bad_context, reason="emergency", event_id=f"evt-maint-denied-{index}", occurred_at=_at(2)
            )
        assert exc_info.value.code is ErrorCode.FORBIDDEN
        denied_reasons.append(audit_repo.events[-1].reason)
    assert states.state == _write_enabled_state()
    assert [e.action for e in audit_repo.events] == [_MAINTENANCE, _MAINTENANCE]
    assert [e.result for e in audit_repo.events] == [AuditResult.DENIED, AuditResult.DENIED]
    assert denied_reasons == [
        "system mode switches require the cli source",
        "actor lacks the admin capability",
    ]


def test_enter_maintenance_requires_non_empty_reason() -> None:
    gate, _, _, _ = _gate()
    with pytest.raises(InvalidArgumentError) as exc_info:
        gate.enter_maintenance(
            _cli_admin(), reason="   ", event_id="evt-maint-1", occurred_at=_at(2)
        )
    assert exc_info.value.details == {"field": "reason", "reason": "empty"}


def test_enter_maintenance_transitions_atomically_from_write_enabled() -> None:
    states = _FakeSystemStateRepository(state=_write_enabled_state())
    gate, _, atomic, audit_repo = _gate(state_repo=states)
    result = gate.enter_maintenance(
        _cli_admin(), reason="emergency window", event_id="evt-maint-1", occurred_at=_at(2)
    )
    expected = SystemRuntimeState(
        mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
        updated_at=_at(2),
        updated_by="admin-1",
        reason="emergency window",
    )
    assert result == expected
    assert len(atomic.calls) == 1
    written_state, written_event = atomic.calls[0]
    assert written_state == expected
    assert written_event.action == _MAINTENANCE
    assert written_event.result is AuditResult.SUCCESS
    assert written_event.change_summary == {
        "previous_mode": "write_enabled",
        "new_mode": "maintenance_read_only",
    }
    assert audit_repo.events == []


def test_enter_maintenance_idempotent_noop_on_any_maintenance_state() -> None:
    for current in (SystemRuntimeState.default(), _write_enabled_state(mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY)):
        states = _FakeSystemStateRepository(state=current)
        gate, _, atomic, audit_repo = _gate(state_repo=states)
        result = gate.enter_maintenance(
            _cli_admin(), reason="noop", event_id="evt-maint-x", occurred_at=_at(3)
        )
        assert result == current
        assert atomic.calls == []
        assert audit_repo.events == []


def test_enter_maintenance_is_not_blocked_by_current_read_only_state() -> None:
    """紧急进入只读不被当前只读/可写状态阻塞：default（只读）也能显式成功 no-op。"""
    gate, _, _, _ = _gate()
    result = gate.enter_maintenance(
        _cli_admin(), reason="explicit", event_id="evt-maint-0", occurred_at=_at(1)
    )
    assert result == SystemRuntimeState.default()


def test_enter_maintenance_after_enable_records_full_cycle() -> None:
    gate, states, atomic, audit_repo = _gate()
    gate.enable_writes(
        _cli_admin(), reason="go", event_id="evt-a", occurred_at=_at(1), preconditions=_preconditions()
    )
    gate.enter_maintenance(_cli_admin(), reason="stop", event_id="evt-b", occurred_at=_at(2))
    assert [state.mode for state, _ in atomic.calls] == [
        SystemRuntimeMode.WRITE_ENABLED,
        SystemRuntimeMode.MAINTENANCE_READ_ONLY,
    ]
    assert [event.action for _, event in atomic.calls] == [_ENABLE, _MAINTENANCE]
    assert audit_repo.events == []
    assert states.state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY


# ------------------------------------------------------------ 环境无关与真实 SQLite 集成


def test_gate_never_reads_environment_variables(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets"))
    gate, _, _, _ = _gate()
    with pytest.raises(PermissionDeniedError):
        gate.require_write_allowed(_cli_admin(), "product.apply")


@pytest.fixture
def sqlite_gate(tmp_path) -> tuple[SQLiteDatabase, MaintenanceWriteGate]:
    database = SQLiteDatabase(str(tmp_path / "gate.db"))
    database.migrate()
    gate = MaintenanceWriteGate(
        system_state_repository=SQLiteSystemStateRepository(database),
        state_audit_repository=SQLiteSystemStateAuditRepository(database),
        audit_repository=SQLiteAuditEventRepository(database),
    )
    return database, gate


def test_enable_writes_persists_across_restart(sqlite_gate) -> None:
    database, gate = sqlite_gate
    result = gate.enable_writes(
        _cli_admin(), reason="gates passed", event_id="evt-sqlite-1", occurred_at=_at(1), preconditions=_preconditions()
    )
    # 重启：全新连接/实例读到同一持久状态；门禁按持久事实放行
    reopened_db = SQLiteDatabase(database.path)
    reopened = SQLiteSystemStateRepository(reopened_db).get()
    assert reopened == result
    assert reopened.mode is SystemRuntimeMode.WRITE_ENABLED
    reboot_gate = MaintenanceWriteGate(
        system_state_repository=SQLiteSystemStateRepository(reopened_db),
        state_audit_repository=SQLiteSystemStateAuditRepository(reopened_db),
        audit_repository=SQLiteAuditEventRepository(reopened_db),
    )
    reboot_gate.require_write_allowed(_cli_admin(), "product.apply")
    # 成功状态存在对应审计（同一事务写入）
    audit = SQLiteAuditEventRepository(reopened_db).get("evt-sqlite-1")
    assert audit is not None
    assert audit.result is AuditResult.SUCCESS
    assert audit.action == _ENABLE
    assert audit.change_summary == {
        "previous_mode": "maintenance_read_only",
        "new_mode": "write_enabled",
    }


def test_direct_storage_replace_is_not_a_sanctioned_enable(sqlite_gate) -> None:
    """普通 Repository replace 不是授权通道：绕过 gate 的 write_enabled 无审计证据。"""
    database, gate = sqlite_gate
    rogue_state = _write_enabled_state()
    SQLiteSystemStateRepository(database).replace(rogue_state)
    # 门禁不因绕过而失效：切换方法仍强制 CLI Admin + precondition
    with pytest.raises(PermissionDeniedError):
        gate.enter_maintenance(_web_admin(), reason="x", event_id="evt-x", occurred_at=_at(1))
    # 审计日志没有 enable 成功事件 → 绕过可被检测（合法切换必经 replace_with_audit）
    audit = SQLiteAuditEventRepository(database)
    events = audit.list(limit=10)
    assert not [e for e in events if e.action == _ENABLE and e.result is AuditResult.SUCCESS]
    # 但真实语义必须走完整门禁：无 precondition 的直接 replace 不允许授权使用
    assert SQLiteSystemStateRepository(database).get() == rogue_state


def test_retry_after_denied_attempt_requires_fresh_event_id(sqlite_gate) -> None:
    """同一 event_id 的失败尝试已被记录；重试使用相同 id 得到 ConflictError 且不开放写入。"""
    database, gate = sqlite_gate
    with pytest.raises(PermissionDeniedError):
        gate.enable_writes(
            _cli_viewer(), reason="go", event_id="evt-dup", occurred_at=_at(1), preconditions=_preconditions()
        )
    with pytest.raises(ConflictError):
        gate.enable_writes(
            _cli_admin(), reason="go", event_id="evt-dup", occurred_at=_at(1), preconditions=_preconditions()
        )
    assert SQLiteSystemStateRepository(database).get() == SystemRuntimeState.default()
    # 换新 event_id 后成功
    result = gate.enable_writes(
        _cli_admin(), reason="go", event_id="evt-fresh", occurred_at=_at(1), preconditions=_preconditions()
    )
    assert result.mode is SystemRuntimeMode.WRITE_ENABLED


def test_concurrent_switches_via_real_sqlite_single_complete_state(sqlite_gate) -> None:
    """并发 enable(admin-a) 与 enter_maintenance(admin-b)：

    无论交错顺序如何（enable 先提交 → maintenance 真实切换；maintenance 先 no-op
    → enable 提交），最终都只有一行完整持久状态，且终态的元数据恰与一条对应成功
    审计一致；不存在状态/审计半写或悬挂事务。
    """
    database, gate = sqlite_gate
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def enable_worker() -> None:
        try:
            barrier.wait(timeout=10)
            gate.enable_writes(
                _cli_admin(actor="admin-a"),
                reason="gate admin-a",
                event_id="evt-a",
                occurred_at=_at(1),
                preconditions=_preconditions(),
            )
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    def maintenance_worker() -> None:
        try:
            barrier.wait(timeout=10)
            gate.enter_maintenance(
                _cli_admin(actor="admin-b"),
                reason="gate admin-b",
                event_id="evt-b",
                occurred_at=_at(2),
            )
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=enable_worker), threading.Thread(target=maintenance_worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    final = SQLiteSystemStateRepository(SQLiteDatabase(database.path)).get()
    assert final.mode in (SystemRuntimeMode.WRITE_ENABLED, SystemRuntimeMode.MAINTENANCE_READ_ONLY)
    # 终态元数据必须与某条成功审计精确一致（last-write-wins；no-op 不产生事件）
    audit = SQLiteAuditEventRepository(database)
    matches = [
        e
        for e in audit.list(limit=10)
        if e.result is AuditResult.SUCCESS
        and e.actor == final.updated_by
        and e.reason == final.reason
        and e.occurred_at == final.updated_at
    ]
    assert len(matches) == 1
    # 单行完整状态，无悬挂事务
    import sqlite3

    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        assert conn.execute("SELECT count(*) FROM system_state").fetchone()[0] == 1
        assert not conn.in_transaction
    finally:
        conn.close()
