"""SQLiteSystemStateAuditRepository 测试（S1-05B）。

``SystemStateAuditRepository.replace_with_audit`` 必须在**同一
SQLiteDatabase.transaction** 内原子写 ``system_state`` 与 ``audit_events``：

- 成功：状态行与成功审计同时持久（重启可见）。
- 任一步失败（重复 event_id、缺表、DB 错误）整体回滚：旧状态保持、无成功审计、
  无部分行、无悬挂事务。
- 单行 system_state 语义（last-write-wins）+ append-only audit 共存；并发写入最终
  只有一个完整持久状态，每次成功写入都有对应审计。
- 损坏/存储错误 fail-closed；公开错误不泄漏路径/SQL/表名/事件值。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading

import pytest

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Source
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
)
from commerce_ops.application.system import SystemRuntimeMode, SystemRuntimeState
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.system import (
    SQLiteSystemStateAuditRepository,
    SQLiteSystemStateRepository,
)


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _state(**overrides: object) -> SystemRuntimeState:
    values: dict[str, object] = {
        "mode": SystemRuntimeMode.WRITE_ENABLED,
        "updated_at": _at(5),
        "updated_by": "admin-1",
        "reason": "gates passed",
    }
    values.update(overrides)
    return SystemRuntimeState(**values)  # type: ignore[arg-type]


def _event(event_id: str = "evt-1", *, occurred_at: dt.datetime | None = None, **overrides: object) -> AuditEvent:
    values: dict[str, object] = {
        "event_id": event_id,
        "actor": "admin-1",
        "source": Source.CLI,
        "request_id": "req-1",
        "action": "system.enable_writes",
        "object_type": "system.state",
        "object_id": "runtime",
        "result": AuditResult.SUCCESS,
        "change_summary": {"previous_mode": "maintenance_read_only", "new_mode": "write_enabled"},
        "reason": "gates passed",
        "occurred_at": occurred_at if occurred_at is not None else _at(5),
    }
    values.update(overrides)
    return AuditEvent(**values)  # type: ignore[arg-type]


@pytest.fixture
def repo(tmp_path) -> tuple[SQLiteDatabase, SQLiteSystemStateAuditRepository]:
    database = SQLiteDatabase(str(tmp_path / "gate.db"))
    database.migrate()
    return database, SQLiteSystemStateAuditRepository(database)


def _raw(database: SQLiteDatabase) -> sqlite3.Connection:
    return sqlite3.connect(database.path, autocommit=True)


def _assert_public_safe(error: CommerceOpsError, database: SQLiteDatabase) -> None:
    blob = f"{error} | {error!r} | {json.dumps(error.to_public(), sort_keys=True)}"
    for forbidden in (
        database.path,
        "INSERT",
        "SELECT",
        "sqlite3",
        "system_state",
        "audit_events",
        "evt-",
        "admin-1",
        "gate.db",
    ):
        assert forbidden not in blob


# ------------------------------------------------------------ 原子双写 roundtrip


def test_replace_with_audit_persists_state_and_event_together(repo) -> None:
    database, atomic = repo
    state = _state()
    event = _event()
    atomic.replace_with_audit(state, event)
    # 状态行与审计行同时存在
    assert SQLiteSystemStateRepository(database).get() == state
    assert SQLiteAuditEventRepository(database).get(event.event_id) == event
    # 重启后仍然可读（持久化）
    reopened = SQLiteSystemStateRepository(SQLiteDatabase(database.path)).get()
    assert reopened == state
    assert SQLiteAuditEventRepository(SQLiteDatabase(database.path)).get(event.event_id) == event


def test_replace_with_audit_writes_inside_single_database_transaction(repo, monkeypatch) -> None:
    """两表写入必须发生在同一次 database.transaction（S1-02 冻结不变量）。"""
    database, atomic = repo
    counter: dict[str, int] = {"calls": 0}
    real_transaction = type(database).transaction

    def counting_transaction(self, conn):
        counter["calls"] += 1
        return real_transaction(self, conn)

    monkeypatch.setattr(type(database), "transaction", counting_transaction)
    atomic.replace_with_audit(_state(), _event())
    assert counter["calls"] == 1


def test_replace_with_audit_can_write_maintenance_default_and_metadata(repo) -> None:
    database, atomic = repo
    maintenance = SystemRuntimeState(
        mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
        updated_at=_at(9),
        updated_by="admin-1",
        reason="entering maintenance",
    )
    atomic.replace_with_audit(maintenance, _event(event_id="evt-maint", action="system.enter_maintenance"))
    assert SQLiteSystemStateRepository(database).get() == maintenance
    assert SQLiteAuditEventRepository(database).get("evt-maint").action == "system.enter_maintenance"
    # 事件无 change_summary 时存 NULL
    atomic.replace_with_audit(
        SystemRuntimeState.default(),
        _event(event_id="evt-none", change_summary=None, action="system.enter_maintenance"),
    )
    conn = _raw(database)
    try:
        row = conn.execute(
            "SELECT change_summary FROM audit_events WHERE event_id = 'evt-none'"
        ).fetchone()
        assert row[0] is None
    finally:
        conn.close()


# ------------------------------------------------------------ 失败整体回滚


def test_duplicate_event_id_conflict_rolls_back_state_and_audit(repo) -> None:
    database, atomic = repo
    atomic.replace_with_audit(_state(updated_by="admin-1"), _event(event_id="evt-1", occurred_at=_at(5)))
    # 同 event_id + 不同状态 → ConflictError，且旧状态保持、无任何新审计/新状态
    with pytest.raises(ConflictError) as exc_info:
        atomic.replace_with_audit(
            _state(updated_by="admin-2", updated_at=_at(6), reason="second attempt"),
            _event(event_id="evt-1", occurred_at=_at(6), change_summary={"v": 2}),
        )
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert SQLiteSystemStateRepository(database).get() == _state(updated_by="admin-1")
    conn = _raw(database)
    try:
        rows = conn.execute("SELECT event_id FROM audit_events").fetchall()
        assert [str(row[0]) for row in rows] == ["evt-1"]
        assert not conn.in_transaction  # 无悬挂事务
    finally:
        conn.close()
    # 失败后同一数据库可继续正常写入
    atomic.replace_with_audit(_state(updated_by="admin-3", updated_at=_at(7)), _event(event_id="evt-3", occurred_at=_at(7)))
    assert SQLiteSystemStateRepository(database).get().updated_by == "admin-3"


def test_storage_failure_rolls_back_leaving_no_partial_state(tmp_path) -> None:
    """缺表（未 migrate）→ 事务整体失败：system_state 与 audit_events 都不落任何行。"""
    path = str(tmp_path / "unmigrated.db")
    database = SQLiteDatabase(path)
    atomic = SQLiteSystemStateAuditRepository(database)
    with pytest.raises(CommerceOpsError) as exc_info:
        atomic.replace_with_audit(_state(), _event())
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert "unmigrated.db" not in str(exc_info.value)
    # 迁移后读取：失败的写入没有留下任何部分状态/审计
    database.migrate()
    assert SQLiteSystemStateRepository(database).get() == SystemRuntimeState.default()
    conn = _raw(database)
    try:
        assert conn.execute("SELECT count(*) FROM system_state").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 0
        assert not conn.in_transaction
    finally:
        conn.close()
    # 失败后同一数据库可正常替换
    atomic.replace_with_audit(_state(), _event())
    assert SQLiteSystemStateRepository(database).get() == _state()
    assert SQLiteAuditEventRepository(database).get("evt-1") == _event()


def test_usage_before_migration_fails_closed(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "not-migrated.db"))
    atomic = SQLiteSystemStateAuditRepository(database)
    with pytest.raises(CommerceOpsError) as exc_info:
        atomic.replace_with_audit(_state(), _event())
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    _assert_public_safe(exc_info.value, database)


# ------------------------------------------------------------ 参数与构造校验


def test_constructor_requires_sqlite_database(tmp_path) -> None:
    for bad in (None, str(tmp_path / "x.db"), 42, object()):
        with pytest.raises(InvalidArgumentError) as exc_info:
            SQLiteSystemStateAuditRepository(bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "database", "reason": "invalid_type"}


def test_replace_with_audit_requires_dto_types(repo) -> None:
    _, atomic = repo
    with pytest.raises(InvalidArgumentError) as exc_info:
        atomic.replace_with_audit(object(), _event())  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "state", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        atomic.replace_with_audit(_state(), object())  # type: ignore[arg-type]


def test_append_only_triggers_still_reject_update_and_delete(repo) -> None:
    database, atomic = repo
    atomic.replace_with_audit(_state(), _event())
    conn = _raw(database)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE audit_events SET actor = 'attacker' WHERE event_id = 'evt-1'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM audit_events WHERE event_id = 'evt-1'")
    finally:
        conn.close()


# ------------------------------------------------------------ 单行 last-write-wins


def test_repeated_writes_keep_single_state_row_and_full_audit_history(repo) -> None:
    database, atomic = repo
    atomic.replace_with_audit(_state(updated_by="admin-1"), _event(event_id="evt-1", occurred_at=_at(5)))
    atomic.replace_with_audit(_state(updated_by="admin-2", updated_at=_at(6)), _event(event_id="evt-2", occurred_at=_at(6)))
    assert SQLiteSystemStateRepository(database).get().updated_by == "admin-2"
    conn = _raw(database)
    try:
        assert conn.execute("SELECT count(*) FROM system_state").fetchone()[0] == 1
        events = conn.execute("SELECT event_id FROM audit_events ORDER BY event_id").fetchall()
        assert [str(row[0]) for row in events] == ["evt-1", "evt-2"]
    finally:
        conn.close()


# ------------------------------------------------------------ 并发


def test_concurrent_replace_with_audit_single_state_with_matching_audits(repo) -> None:
    database, atomic = repo
    state_a = _state(updated_by="admin-a", updated_at=_at(1), reason="gate a")
    state_b = _state(updated_by="admin-b", updated_at=_at(2), reason="gate b")
    event_a = _event(
        event_id="evt-a", actor="admin-a", occurred_at=_at(1), reason="gate a"
    )
    event_b = _event(
        event_id="evt-b", actor="admin-b", occurred_at=_at(2), reason="gate b"
    )
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def worker(state: SystemRuntimeState, event: AuditEvent) -> None:
        try:
            barrier.wait(timeout=10)
            atomic.replace_with_audit(state, event)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(state_a, event_a)),
        threading.Thread(target=worker, args=(state_b, event_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    final = SQLiteSystemStateRepository(SQLiteDatabase(database.path)).get()
    assert final in (state_a, state_b)
    # 两次成功写入各有对应审计（append-only 全保留）；终态 = 最后提交者
    audit = SQLiteAuditEventRepository(database)
    events = audit.list(limit=10)
    assert {e.event_id for e in events} == {"evt-a", "evt-b"}
    winner_event = next(e for e in events if e.event_id == f"evt-{final.updated_by[-1]}")
    assert winner_event.actor == final.updated_by
    assert winner_event.reason == final.reason
    assert winner_event.occurred_at == final.updated_at
    conn = _raw(database)
    try:
        assert conn.execute("SELECT count(*) FROM system_state").fetchone()[0] == 1
        assert not conn.in_transaction
    finally:
        conn.close()


# ------------------------------------------------------------ 安全公开错误


def test_storage_errors_never_leak_path_table_or_values(repo) -> None:
    database, atomic = repo
    # 通过 trigger 让 audit 写入失败（audit_events 是 append-only：对已有 event_id 重复
    # 写入会失败；此处直接对 system_state 表做非法 CHECK 绕过不现实，改注入损坏行场景）。
    atomic.replace_with_audit(_state(), _event(event_id="evt-keep"))
    # 在 audit_events 上再写同 id → ConflictError；公开输出安全
    try:
        atomic.replace_with_audit(_state(updated_by="admin-x"), _event(event_id="evt-keep"))
    except CommerceOpsError as exc:
        _assert_public_safe(exc, database)
    else:  # pragma: no cover
        pytest.fail("duplicate event id must raise")
