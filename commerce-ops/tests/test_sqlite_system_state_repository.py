"""SQLiteSystemStateRepository / SystemRuntimeState 测试（S1-05A）。

覆盖：SystemRuntimeState DTO（frozen+slots、两种模式 token、default 只读、
元数据一致性、to_public 确定性）、SystemStateRepository Port、
状态缺失时默认 maintenance_read_only、replace 原子持久化、重启与环境无关、
并发 replace 单行、损坏值 fail-closed、未迁移库 fail-closed 与数据库级防御。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from dataclasses import FrozenInstanceError
from enum import StrEnum

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
)
from commerce_ops.application.system import (
    SystemRuntimeMode,
    SystemRuntimeState,
    SystemStateRepository,
)
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

_MAINTENANCE = "maintenance_read_only"
_WRITE_ENABLED = "write_enabled"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _write_enabled_state(**overrides: object) -> SystemRuntimeState:
    values: dict[str, object] = {
        "mode": SystemRuntimeMode.WRITE_ENABLED,
        "updated_at": _at(5),
        "updated_by": "admin-1",
        "reason": "stage 1 gates passed",
    }
    values.update(overrides)
    return SystemRuntimeState(**values)  # type: ignore[arg-type]


@pytest.fixture
def repo(tmp_path) -> tuple[SQLiteDatabase, SQLiteSystemStateRepository]:
    database = SQLiteDatabase(str(tmp_path / "state.db"))
    database.migrate()
    return database, SQLiteSystemStateRepository(database)


def _raw(database: SQLiteDatabase) -> sqlite3.Connection:
    return sqlite3.connect(database.path, autocommit=True)


def _assert_public_safe(error: CommerceOpsError, database: SQLiteDatabase) -> None:
    blob = f"{error} | {error!r} | {json.dumps(error.to_public(), sort_keys=True)}"
    for forbidden in (database.path, "INSERT", "SELECT", "sqlite3", "system_state", "write_enabled"):
        assert forbidden not in blob


# ------------------------------------------------------------ DTO：模式与结构


def test_system_runtime_mode_tokens_are_frozen() -> None:
    assert issubclass(SystemRuntimeMode, StrEnum)
    assert {mode.value for mode in SystemRuntimeMode} == {_MAINTENANCE, _WRITE_ENABLED}


def test_system_runtime_state_is_frozen_with_slots() -> None:
    state = SystemRuntimeState.default()
    assert not hasattr(state, "__dict__")
    with pytest.raises(FrozenInstanceError):
        state.mode = SystemRuntimeMode.WRITE_ENABLED  # type: ignore[misc]


def test_default_state_is_maintenance_read_only_without_metadata() -> None:
    state = SystemRuntimeState.default()
    assert state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert state.updated_at is None
    assert state.updated_by is None
    assert state.reason is None
    assert state.is_read_only


def test_default_is_equivalent_to_explicit_read_only_state() -> None:
    explicit = SystemRuntimeState(mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY)
    assert explicit == SystemRuntimeState.default()
    assert explicit.is_read_only


def test_mode_accepts_token_string_and_normalizes() -> None:
    state = SystemRuntimeState(
        mode=_WRITE_ENABLED,
        updated_at=_at(1),
        updated_by="admin-1",
        reason="gates passed",
    )
    assert state.mode is SystemRuntimeMode.WRITE_ENABLED
    assert not state.is_read_only


@pytest.mark.parametrize("bad", ["read_write", "MAINTENANCE_READ_ONLY", "write", 1, None])
def test_invalid_mode_rejected(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        SystemRuntimeState(mode=bad)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "mode", "reason": "invalid_mode"}


def test_write_enabled_requires_update_metadata() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        SystemRuntimeState(mode=SystemRuntimeMode.WRITE_ENABLED)
    assert exc_info.value.details == {"field": "updated_at", "reason": "missing"}
    with pytest.raises(InvalidArgumentError) as exc_info:
        SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=_at(1),
            updated_by=None,
            reason="gates passed",
        )
    assert exc_info.value.details == {"field": "updated_by", "reason": "missing"}


def test_write_enabled_requires_non_empty_reason() -> None:
    # reason 缺失（None）
    with pytest.raises(InvalidArgumentError) as exc_info:
        SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=_at(1),
            updated_by="admin-1",
        )
    assert exc_info.value.details == {"field": "reason", "reason": "missing"}
    # reason 显式空白同样被拒（empty）
    with pytest.raises(InvalidArgumentError) as exc_info:
        SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=_at(1),
            updated_by="admin-1",
            reason="   ",
        )
    assert exc_info.value.details == {"field": "reason", "reason": "empty"}
    # maintenance_read_only 无需 reason
    assert SystemRuntimeState(
        mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
        updated_at=_at(1),
        updated_by="admin-1",
    ).reason is None


def test_metadata_must_be_all_present_or_all_absent() -> None:
    with pytest.raises(InvalidArgumentError):
        SystemRuntimeState(
            mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
            updated_at=_at(1),
            updated_by=None,
        )
    with pytest.raises(InvalidArgumentError):
        SystemRuntimeState(
            mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
            updated_at=None,
            updated_by="admin-1",
        )


def test_maintenance_state_with_metadata_is_valid() -> None:
    state = SystemRuntimeState(
        mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
        updated_at=_at(9),
        updated_by="admin-1",
        reason="disabling writes for maintenance window",
    )
    assert state.is_read_only
    assert state.updated_by == "admin-1"


def test_naive_updated_at_rejected() -> None:
    with pytest.raises(ValueError):
        SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=dt.datetime(2026, 1, 1),
            updated_by="admin-1",
        )


def test_blank_updated_by_and_reason_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _write_enabled_state(updated_by="   ")
    assert exc_info.value.details == {"field": "updated_by", "reason": "empty"}
    with pytest.raises(InvalidArgumentError):
        _write_enabled_state(reason="   ")
    with pytest.raises(InvalidArgumentError):
        _write_enabled_state(updated_by="adm in")  # 内部空白


def test_to_public_is_json_safe_and_deterministic() -> None:
    state = _write_enabled_state()
    payload = state.to_public()
    assert payload == {
        "mode": _WRITE_ENABLED,
        "updated_at": "2026-01-01T00:00:05+00:00",
        "updated_by": "admin-1",
        "reason": "stage 1 gates passed",
    }
    assert json.loads(json.dumps(payload)) == payload
    assert state.to_public() == payload
    assert SystemRuntimeState.default().to_public() == {
        "mode": _MAINTENANCE,
        "updated_at": None,
        "updated_by": None,
        "reason": None,
    }


def test_dto_equality_compares_content() -> None:
    assert SystemRuntimeState.default() == SystemRuntimeState.default()
    assert _write_enabled_state() == _write_enabled_state()
    assert _write_enabled_state(updated_by="admin-2") != _write_enabled_state()


# ------------------------------------------------------------ Repository：读取


def test_missing_state_returns_default_maintenance_read_only(repo) -> None:
    _, system = repo
    state = system.get()
    assert state == SystemRuntimeState.default()
    assert state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert state.is_read_only


def test_read_is_deterministic_across_repeated_calls(repo) -> None:
    _, system = repo
    first = system.get()
    for _ in range(5):
        assert system.get() == first


def test_reopen_without_any_row_still_defaults_to_read_only(tmp_path) -> None:
    path = str(tmp_path / "state.db")
    database = SQLiteDatabase(path)
    database.migrate()
    SQLiteSystemStateRepository(database).get()
    # 重启（新连接/新实例）不会自动启用写入：无行时永远 maintenance_read_only
    reopened = SQLiteSystemStateRepository(SQLiteDatabase(path))
    assert reopened.get() == SystemRuntimeState.default()
    assert reopened.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY


# ------------------------------------------------------------ Repository：replace


def test_replace_persists_write_enabled_state(repo) -> None:
    database, system = repo
    target = _write_enabled_state()
    system.replace(target)
    assert system.get() == target
    # 重启后仍为 write_enabled：持久化模式不被重启重置
    reopened = SQLiteSystemStateRepository(SQLiteDatabase(database.path))
    assert reopened.get() == target


def test_replace_default_after_write_enabled_returns_to_read_only(repo) -> None:
    _, system = repo
    system.replace(_write_enabled_state())
    assert system.get().mode is SystemRuntimeMode.WRITE_ENABLED
    system.replace(SystemRuntimeState.default())
    assert system.get() == SystemRuntimeState.default()
    assert system.get().is_read_only


def test_replace_read_only_with_metadata_after_write_enabled(repo) -> None:
    _, system = repo
    system.replace(_write_enabled_state())
    read_only = SystemRuntimeState(
        mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
        updated_at=_at(9),
        updated_by="admin-1",
        reason="entering maintenance",
    )
    system.replace(read_only)
    assert system.get() == read_only


def test_environment_variables_never_enable_writes(tmp_path, monkeypatch) -> None:
    # 存储层不读取任何环境变量；即使设置了数据根环境变量，无行/只读行也不会变成 write_enabled
    data_root = tmp_path / "data"
    secrets_root = tmp_path / "secrets"
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data_root))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets_root))
    path = str(tmp_path / "unrelated-state.db")
    database = SQLiteDatabase(path)
    database.migrate()
    system = SQLiteSystemStateRepository(database)
    assert system.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert system.get().is_read_only


def test_replace_writes_inside_database_transaction(repo, monkeypatch) -> None:
    """写操作必须经 database.transaction（S1-02 冻结不变量，非 autocommit 第二套语义）。"""
    database, system = repo
    counter: dict[str, int] = {"calls": 0}
    real_transaction = type(database).transaction

    def counting_transaction(self, conn):
        counter["calls"] += 1
        return real_transaction(self, conn)

    monkeypatch.setattr(type(database), "transaction", counting_transaction)
    target = _write_enabled_state()
    system.replace(target)
    assert counter["calls"] == 1
    assert system.get() == target


def test_replace_failure_rolls_back_leaving_no_partial_state(tmp_path) -> None:
    """replace 在存储失败时整体回滚：不留下任何 system_state 行/半写状态。"""
    path = str(tmp_path / "state.db")
    database = SQLiteDatabase(path)  # 未 migrate：system_state 表不存在
    system = SQLiteSystemStateRepository(database)
    with pytest.raises(CommerceOpsError) as exc_info:
        system.replace(_write_enabled_state())
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    # 迁移后再读：失败的写入没有留下任何部分状态
    database.migrate()
    assert system.get() == SystemRuntimeState.default()
    conn = _raw(database)
    try:
        count = conn.execute("SELECT count(*) FROM system_state").fetchone()[0]
        assert count == 0
        assert not conn.in_transaction
    finally:
        conn.close()
    # 失败后同一数据库可正常替换
    system.replace(_write_enabled_state())
    assert system.get() == _write_enabled_state()


def test_usage_before_migration_fails_closed(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "not-migrated.db"))
    system = SQLiteSystemStateRepository(database)
    with pytest.raises(CommerceOpsError) as exc_info:
        system.get()
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert "not-migrated.db" not in str(exc_info.value)
    with pytest.raises(CommerceOpsError) as exc_info:
        system.replace(_write_enabled_state())
    assert exc_info.value.code is ErrorCode.CONFIGURATION


def test_constructor_requires_sqlite_database(tmp_path) -> None:
    for bad in (None, str(tmp_path / "state.db"), 42, object()):
        with pytest.raises(InvalidArgumentError) as exc_info:
            SQLiteSystemStateRepository(bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "database", "reason": "invalid_type"}


# ------------------------------------------------------------ 损坏值 fail-closed


def _raw_replace_row(conn: sqlite3.Connection, **values: str | None) -> None:
    row = {
        "mode": values.get("mode"),
        "updated_at": values.get("updated_at"),
        "updated_by": values.get("updated_by"),
        "reason": values.get("reason"),
    }
    conn.execute(
        "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
        " VALUES (1, ?, ?, ?, ?)",
        (row["mode"], row["updated_at"], row["updated_by"], row["reason"]),
    )


@pytest.mark.parametrize(
    "corruption",
    [
        # 非法 mode / 元数据不配对 / 空 reason 由数据库 CHECK 直接拒绝（见
        # test_database_requires_single_row_and_valid_values）；此处覆盖能通过 DB
        # CHECK、但在 DTO 解码阶段 fail-closed 的损坏形态。
        {"mode": "write_enabled", "updated_at": "not-a-time", "updated_by": "admin-1", "reason": "garbage"},
        {"mode": "maintenance_read_only", "updated_at": "2026-01-01", "updated_by": "admin-1"},
        {"mode": "maintenance_read_only", "updated_at": "2026-01-01T00:00:00.000000+00:00", "updated_by": "adm in"},
        {"mode": "maintenance_read_only", "updated_at": "2026-01-01T00:00:00.000000+00:00", "updated_by": "admin-1", "reason": " "},
    ],
)
def test_corrupt_stored_row_fails_closed(repo, corruption: dict[str, str]) -> None:
    database, system = repo
    # 通过 DB CHECK 但解码非法的行必须 fail-closed（configuration），不得静默归一
    conn = _raw(database)
    try:
        _raw_replace_row(conn, **corruption)
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        system.get()
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "corrupt_system_state"}
    blob = f"{exc_info.value} | {exc_info.value!r}"
    assert database.path not in blob


# ------------------------------------------------------------ 数据库级防御


def test_database_requires_single_row_and_valid_values(repo) -> None:
    database, _ = repo
    conn = _raw(database)
    try:
        values = ("maintenance_read_only", None, None, None)
        # id 必须为 1
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                " VALUES (2, ?, ?, ?, ?)",
                values,
            )
        # 只允许两种模式 token
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                " VALUES (1, 'read_write', NULL, NULL, NULL)"
            )
        # 元数据必须成对出现
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                " VALUES (1, 'maintenance_read_only', '2026-01-01T00:00:00.000000+00:00', NULL, NULL)"
            )
        # reason 非 NULL 时不得为空文本
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                " VALUES (1, 'maintenance_read_only', NULL, NULL, '')"
            )
        # write_enabled 必须带更新元数据
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                " VALUES (1, 'write_enabled', NULL, NULL, NULL)"
            )
        # write_enabled 必须带非空 reason（元数据齐全但 reason 缺失/为空文本）
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                " VALUES (1, 'write_enabled', '2026-01-01T00:00:00.000000+00:00', 'admin-1', NULL)"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                " VALUES (1, 'write_enabled', '2026-01-01T00:00:00.000000+00:00', 'admin-1', '')"
            )
        # 合法 write_enabled 行（含非空 reason）
        conn.execute(
            "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
            " VALUES (1, 'write_enabled', '2026-01-01T00:00:00.000000+00:00', 'admin-1', 'gates passed')"
        )
        # 单行：第二次 id=1 直接冲突
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                " VALUES (1, 'maintenance_read_only', NULL, NULL, NULL)"
            )
    finally:
        conn.close()


# ------------------------------------------------------------ 并发


def test_concurrent_replace_is_last_write_wins_with_single_row(repo) -> None:
    database, system = repo
    state_a = _write_enabled_state(updated_by="admin-a", reason="gate a")
    state_b = _write_enabled_state(updated_by="admin-b", reason="gate b")
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def worker(state: SystemRuntimeState) -> None:
        try:
            barrier.wait(timeout=10)
            system.replace(state)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(state_a,)),
        threading.Thread(target=worker, args=(state_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    final = system.get()
    assert final in (state_a, state_b)
    conn = _raw(database)
    try:
        count = conn.execute("SELECT count(*) FROM system_state").fetchone()[0]
    finally:
        conn.close()
    assert count == 1


# ------------------------------------------------------------ 协议


class _FakeSystemStateRepository:
    """仅用于 isinstance 结构性检查的最小桩。"""

    def get(self) -> SystemRuntimeState:
        return SystemRuntimeState.default()

    def replace(self, state: SystemRuntimeState) -> None: ...


def test_system_state_repository_protocol_surface() -> None:
    assert set(SystemStateRepository.__protocol_attrs__) == {"get", "replace"}
    assert isinstance(_FakeSystemStateRepository(), SystemStateRepository)
