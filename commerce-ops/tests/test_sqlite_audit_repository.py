"""SQLiteAuditEventRepository 测试（S1-05A）。

覆盖：append/get/list roundtrip、追加式（trigger 拒绝 UPDATE/DELETE）、
重复 event_id 冲突、确定排序（occurred_at DESC, event_id DESC）、
list limit 校验、损坏行 fail-closed、未迁移库 fail-closed、重启持久化、
并发追加冲突与安全公开错误（不泄漏路径/表名/事件值）。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading

import pytest

from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import Source
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteDatabase


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _event(event_id: str = "evt-1", *, occurred_at: dt.datetime | None = None, **overrides: object) -> AuditEvent:
    return AuditEvent(
        event_id=event_id,
        actor=overrides.get("actor", "alice"),  # type: ignore[arg-type]
        source=overrides.get("source", Source.WEB),  # type: ignore[arg-type]
        request_id=overrides.get("request_id", "req-1"),  # type: ignore[arg-type]
        triggered_by=overrides.get("triggered_by", None),  # type: ignore[arg-type]
        action=overrides.get("action", "product.apply"),  # type: ignore[arg-type]
        object_type=overrides.get("object_type", "variant"),  # type: ignore[arg-type]
        object_id=overrides.get("object_id", "var-1"),  # type: ignore[arg-type]
        change_summary=overrides.get("change_summary", {"price": 100}),  # type: ignore[arg-type]
        result=overrides.get("result", AuditResult.SUCCESS),  # type: ignore[arg-type]
        reason=overrides.get("reason", None),  # type: ignore[arg-type]
        occurred_at=occurred_at or _at(),
    )


@pytest.fixture
def repo(tmp_path) -> tuple[SQLiteDatabase, SQLiteAuditEventRepository]:
    database = SQLiteDatabase(str(tmp_path / "audit.db"))
    database.migrate()
    return database, SQLiteAuditEventRepository(database)


def _raw(database: SQLiteDatabase) -> sqlite3.Connection:
    return sqlite3.connect(database.path, autocommit=True)


def _assert_public_safe(error: CommerceOpsError, database: SQLiteDatabase) -> None:
    """公开输出不得含路径、SQL、表名、列名、事件值或模块名。"""
    serialized = json.dumps(error.to_public(), sort_keys=True)
    blob = f"{error} | {error!r} | {serialized}"
    for forbidden in (
        database.path,
        "INSERT",
        "SELECT",
        "sqlite3",
        "audit_events",
        "evt-",
        "alice",
        "var-1",
        "product.apply",
    ):
        assert forbidden not in blob


def test_append_writes_inside_database_transaction(repo, monkeypatch) -> None:
    """写操作必须经 database.transaction（S1-02 冻结不变量，非 autocommit 第二套语义）。"""
    database, audit = repo
    counter: dict[str, int] = {"calls": 0}
    real_transaction = type(database).transaction

    def counting_transaction(self, conn):
        counter["calls"] += 1
        return real_transaction(self, conn)

    monkeypatch.setattr(type(database), "transaction", counting_transaction)
    audit.append(_event(event_id="evt-tx", occurred_at=_at(1)))
    assert counter["calls"] == 1
    assert audit.get("evt-tx") == _event(event_id="evt-tx", occurred_at=_at(1))


def test_append_conflict_rolls_back_leaving_no_partial_state(repo) -> None:
    database, audit = repo
    audit.append(
        _event(event_id="evt-1", occurred_at=_at(1), change_summary={"v": 1})
    )
    with pytest.raises(ConflictError):
        audit.append(
            _event(event_id="evt-1", occurred_at=_at(2), change_summary={"v": 2})
        )
    # 失败整体回滚：表只有首次事件，冲突写入未留下任何部分/新行
    conn = _raw(database)
    try:
        rows = conn.execute(
            "SELECT event_id, change_summary, occurred_at FROM audit_events"
        ).fetchall()
        assert [(str(row[0]), str(row[1])) for row in rows] == [
            ("evt-1", '{"v": 1}')
        ]
        assert not conn.in_transaction  # 无悬挂事务
    finally:
        conn.close()
    assert audit.get("evt-1") == _event(
        event_id="evt-1", occurred_at=_at(1), change_summary={"v": 1}
    )
    # 失败后同一数据库可继续正常写入（无残留锁/半状态）
    audit.append(_event(event_id="evt-2", occurred_at=_at(3)))
    assert audit.get("evt-2") == _event(event_id="evt-2", occurred_at=_at(3))


# ------------------------------------------------------------ 事务内 append_locked


def test_append_locked_rejects_connection_without_transaction(repo) -> None:
    """原语要求连接当前处于显式事务：非事务调用一律稳定拒绝且零写入。"""
    database, audit = repo
    conn = database.connect()
    try:
        with pytest.raises(InvalidStateError) as exc_info:
            audit.append_locked(conn, _event(event_id="evt-notx"))
        assert exc_info.value.code is ErrorCode.INVALID_STATE
        assert exc_info.value.details == {"reason": "no_active_transaction"}
        assert not conn.in_transaction  # 拒绝后无悬挂事务
        # 被拒调用零写入
        assert audit.get("evt-notx") is None
        # 同一连接随后仍可正常开启事务写入
        with database.transaction(conn):
            audit.append_locked(conn, _event(event_id="evt-yes", occurred_at=_at(1)))
        assert audit.get("evt-yes") == _event(event_id="evt-yes", occurred_at=_at(1))
    finally:
        conn.close()


def test_append_locked_rejects_non_connection(repo) -> None:
    _, audit = repo
    with pytest.raises(InvalidArgumentError) as exc_info:
        audit.append_locked(object(), _event())  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "conn", "reason": "invalid_type"}


def test_append_locked_rejects_non_audit_event(repo) -> None:
    """事务内同样执行与 append 完全相同的严格类型校验。"""
    database, audit = repo
    conn = database.connect()
    try:
        with database.transaction(conn):
            with pytest.raises(InvalidArgumentError) as exc_info:
                audit.append_locked(conn, object())  # type: ignore[arg-type]
            assert exc_info.value.details == {"field": "event", "reason": "invalid_type"}
    finally:
        conn.close()


def test_append_locked_commits_with_outer_transaction(repo) -> None:
    """外部事务内多次 append_locked：随外层 COMMIT 一并可见；原语自身不提交。"""
    database, audit = repo
    conn = database.connect()
    try:
        with database.transaction(conn):
            audit.append_locked(conn, _event(event_id="evt-l1", occurred_at=_at(1)))
            assert conn.in_transaction  # 原语不提交连接
            audit.append_locked(conn, _event(event_id="evt-l2", occurred_at=_at(2)))
            assert conn.in_transaction
        assert not conn.in_transaction  # 提交由外层事务控制
    finally:
        conn.close()
    assert audit.get("evt-l1") == _event(event_id="evt-l1", occurred_at=_at(1))
    assert audit.get("evt-l2") == _event(event_id="evt-l2", occurred_at=_at(2))


def test_append_locked_outer_failure_rolls_back_everything(repo) -> None:
    """外层异常整体回滚：原语写入不残留，已提交基线不受影响。"""
    database, audit = repo
    audit.append(_event(event_id="evt-baseline", occurred_at=_at(1)))
    conn = database.connect()
    try:
        with pytest.raises(RuntimeError):
            with database.transaction(conn):
                audit.append_locked(conn, _event(event_id="evt-a", occurred_at=_at(2)))
                audit.append_locked(conn, _event(event_id="evt-b", occurred_at=_at(3)))
                raise RuntimeError("outer failure")
        assert not conn.in_transaction  # 无悬挂事务
    finally:
        conn.close()
    assert audit.get("evt-a") is None
    assert audit.get("evt-b") is None
    assert audit.get("evt-baseline") == _event(event_id="evt-baseline", occurred_at=_at(1))


def test_append_locked_duplicate_event_id_raises_conflict(repo) -> None:
    """重复 event_id（外部已提交 / 同事务内自重复）一律稳定 ConflictError。"""
    database, audit = repo
    audit.append(_event(event_id="evt-dup", occurred_at=_at(1), change_summary={"v": 1}))
    conn = database.connect()
    try:
        with pytest.raises(ConflictError) as exc_info:
            with database.transaction(conn):
                audit.append_locked(
                    conn,
                    _event(event_id="evt-dup", occurred_at=_at(2), change_summary={"v": 2}),
                )
        error = exc_info.value
        assert error.code is ErrorCode.CONFLICT
        assert error.details == {"reason": "duplicate_event_id"}
        _assert_public_safe(error, database)
        assert not conn.in_transaction  # 冲突整体回滚、无悬挂事务
        # 同事务内自重复同样拒绝且整体回滚（追加式日志不做幂等重放）
        with pytest.raises(ConflictError):
            with database.transaction(conn):
                audit.append_locked(conn, _event(event_id="evt-inner"))
                audit.append_locked(conn, _event(event_id="evt-inner"))
        assert audit.get("evt-inner") is None
    finally:
        conn.close()
    assert audit.get("evt-dup") == _event(
        event_id="evt-dup", occurred_at=_at(1), change_summary={"v": 1}
    )


def test_append_locked_encoding_failure_writes_nothing(repo, monkeypatch) -> None:
    """canonical 编码失败：稳定 encoding_failed、零写入、外层事务整体回滚。"""
    database, audit = repo

    def _fail_dumps(*args: object, **kwargs: object) -> str:
        raise ValueError("injected encoding failure")

    monkeypatch.setattr(json, "dumps", _fail_dumps)
    conn = database.connect()
    try:
        with pytest.raises(ConfigurationError) as exc_info:
            with database.transaction(conn):
                audit.append_locked(conn, _event(event_id="evt-enc"))
        assert exc_info.value.code is ErrorCode.CONFIGURATION
        assert exc_info.value.details == {"reason": "encoding_failed"}
        assert not conn.in_transaction
    finally:
        conn.close()
    assert audit.get("evt-enc") is None


def test_append_encoding_failure_writes_nothing_and_recovers(repo, monkeypatch) -> None:
    """append 委托同一编码路径：编码失败零写入，恢复后独立事务可继续。"""
    database, audit = repo

    def _fail_dumps(*args: object, **kwargs: object) -> str:
        raise ValueError("injected encoding failure")

    with monkeypatch.context() as context:
        context.setattr(json, "dumps", _fail_dumps)
        with pytest.raises(ConfigurationError) as exc_info:
            audit.append(_event(event_id="evt-enc2"))
        assert exc_info.value.code is ErrorCode.CONFIGURATION
        assert exc_info.value.details == {"reason": "encoding_failed"}
        assert audit.get("evt-enc2") is None
    # 编码路径恢复后可继续正常追加
    audit.append(_event(event_id="evt-after", occurred_at=_at(1)))
    assert audit.get("evt-after") == _event(event_id="evt-after", occurred_at=_at(1))


def test_append_locked_row_is_identical_to_append(repo) -> None:
    """append 与 append_locked 落库行逐列一致（单一编码路径，无两套漂移编码）。"""
    database, audit = repo
    summary = {"n": [1, {"k": "v"}], "ok": True, "price": 4990}
    locked_event = _event(
        event_id="evt-locked", occurred_at=_at(7), change_summary=summary, reason="motivo"
    )
    plain_event = _event(
        event_id="evt-plain", occurred_at=_at(7), change_summary=summary, reason="motivo"
    )
    conn = database.connect()
    try:
        with database.transaction(conn):
            audit.append_locked(conn, locked_event)
    finally:
        conn.close()
    audit.append(plain_event)
    raw = _raw(database)
    try:
        columns = (
            "actor, source, request_id, triggered_by, action, object_type,"
            " object_id, change_summary, result, reason, occurred_at"
        )
        locked = raw.execute(
            f"SELECT {columns} FROM audit_events WHERE event_id = 'evt-locked'"
        ).fetchone()
        plain = raw.execute(
            f"SELECT {columns} FROM audit_events WHERE event_id = 'evt-plain'"
        ).fetchone()
    finally:
        raw.close()
    assert locked == plain
    assert audit.get("evt-locked") == locked_event
    assert audit.get("evt-plain") == plain_event
    # 原语写入的行可被 list 确定性读回（排序/解码路径不受影响）
    listed = [
        event.event_id
        for event in audit.list(limit=10)
        if event.event_id in {"evt-locked", "evt-plain"}
    ]
    assert listed == ["evt-plain", "evt-locked"]


# ------------------------------------------------------------ append / get


def test_append_get_roundtrip_is_lossless(repo) -> None:
    database, audit = repo
    event = _event(
        event_id="evt-42",
        occurred_at=_at(1),
        change_summary={"price": 4990, "nested": {"list": [1, 2]}},
        reason="corrección de precio",
    )
    audit.append(event)
    stored = audit.get("evt-42")
    assert stored is not None
    assert stored == event
    assert stored.occurred_at == _at(1)
    assert stored.change_summary == {"price": 4990, "nested": {"list": [1, 2]}}


def test_get_missing_event_returns_none(repo) -> None:
    _, audit = repo
    assert audit.get("does-not-exist") is None


def test_append_duplicate_event_id_raises_conflict(repo) -> None:
    database, audit = repo
    audit.append(_event(event_id="evt-dup"))
    with pytest.raises(ConflictError) as exc_info:
        audit.append(_event(event_id="evt-dup", change_summary={"different": True}))
    error = exc_info.value
    assert error.code is ErrorCode.CONFLICT
    assert error.details == {"reason": "duplicate_event_id"}
    _assert_public_safe(error, database)


def test_append_identical_event_is_still_conflict(repo) -> None:
    _, audit = repo
    audit.append(_event(event_id="evt-same"))
    # 追加式日志不做幂等重放：同 event_id 再次追加即冲突
    with pytest.raises(ConflictError):
        audit.append(_event(event_id="evt-same"))


def test_append_rejects_non_audit_event(repo) -> None:
    _, audit = repo
    with pytest.raises(InvalidArgumentError) as exc_info:
        audit.append(object())  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "event", "reason": "invalid_type"}


def test_constructor_requires_sqlite_database(tmp_path) -> None:
    for bad in (None, str(tmp_path / "audit.db"), 42, object()):
        with pytest.raises(InvalidArgumentError) as exc_info:
            SQLiteAuditEventRepository(bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "database", "reason": "invalid_type"}


def test_events_survive_restart(repo, tmp_path) -> None:
    database, audit = repo
    audit.append(_event(event_id="evt-persist", occurred_at=_at(3)))
    reopened = SQLiteAuditEventRepository(SQLiteDatabase(str(tmp_path / "audit.db")))
    assert reopened.get("evt-persist") == _event(event_id="evt-persist", occurred_at=_at(3))


# ------------------------------------------------------------ list 排序


def test_list_is_empty_when_no_events(repo) -> None:
    _, audit = repo
    assert audit.list(limit=10) == []


def test_list_returns_newest_first_with_deterministic_order(repo) -> None:
    _, audit = repo
    audit.append(_event(event_id="evt-old", occurred_at=_at(1)))
    audit.append(_event(event_id="evt-new", occurred_at=_at(9)))
    audit.append(_event(event_id="evt-mid", occurred_at=_at(5)))
    audit.append(_event(event_id="evt-newest", occurred_at=_at(11)))
    assert [event.event_id for event in audit.list(limit=10)] == [
        "evt-newest",
        "evt-new",
        "evt-mid",
        "evt-old",
    ]
    # 稳定性：重复读取顺序一致
    assert [event.event_id for event in audit.list(limit=10)] == [
        "evt-newest",
        "evt-new",
        "evt-mid",
        "evt-old",
    ]


def test_list_respects_limit(repo) -> None:
    _, audit = repo
    for index in range(5):
        audit.append(_event(event_id=f"evt-{index}", occurred_at=_at(index)))
    assert [event.event_id for event in audit.list(limit=2)] == ["evt-4", "evt-3"]
    assert [event.event_id for event in audit.list(limit=100)] == [
        "evt-4",
        "evt-3",
        "evt-2",
        "evt-1",
        "evt-0",
    ]


def test_list_tie_breaks_by_event_id_descending(repo) -> None:
    _, audit = repo
    audit.append(_event(event_id="evt-b", occurred_at=_at(1)))
    audit.append(_event(event_id="evt-a", occurred_at=_at(1)))
    assert [event.event_id for event in audit.list(limit=10)] == ["evt-b", "evt-a"]


@pytest.mark.parametrize("bad_limit", [None, 0, -1, 1.5, True, "3"])
def test_list_rejects_invalid_limit(repo, bad_limit: object) -> None:
    _, audit = repo
    with pytest.raises(InvalidArgumentError) as exc_info:
        audit.list(limit=bad_limit)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "limit", "reason": "invalid_limit"}


# ------------------------------------------------------------ 公开参数校验


@pytest.mark.parametrize("bad_id", [None, "", "   ", "\t"])
def test_get_rejects_empty_or_none_tokens(repo, bad_id: object) -> None:
    _, audit = repo
    with pytest.raises(InvalidArgumentError):
        audit.get(bad_id)  # type: ignore[arg-type]


# ------------------------------------------------------------ 未迁移库


def test_usage_before_migration_fails_closed(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "not-migrated.db"))
    audit = SQLiteAuditEventRepository(database)
    event = _event(event_id="evt-1")
    with pytest.raises(CommerceOpsError) as exc_info:
        audit.append(event)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert "not-migrated.db" not in str(exc_info.value)
    with pytest.raises(CommerceOpsError) as exc_info:
        audit.get("evt-1")
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    with pytest.raises(CommerceOpsError) as exc_info:
        audit.list(limit=5)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    # 非法输入永远先抛稳定 InvalidArgumentError，绝不绕过校验
    with pytest.raises(InvalidArgumentError):
        audit.get(None)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        audit.list(limit=0)  # type: ignore[arg-type]


# ------------------------------------------------------------ 追加式数据库防御


def test_database_rejects_update_and_delete_via_triggers(repo) -> None:
    database, audit = repo
    audit.append(_event(event_id="evt-1", occurred_at=_at(1)))
    conn = _raw(database)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE audit_events SET actor = 'mallory' WHERE event_id = 'evt-1'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM audit_events WHERE event_id = 'evt-1'")
        # 追加仍然允许
        conn.execute(
            "INSERT INTO audit_events (event_id, actor, source, request_id, triggered_by,"
            " action, object_type, object_id, change_summary, result, reason, occurred_at)"
            " VALUES ('raw-ok', 'bob', 'cli', NULL, NULL, 'backup.create', 'backup', 'b-1',"
            " NULL, 'success', NULL, ?)",
            ("2026-01-01T00:00:05.000000+00:00",),
        )
    finally:
        conn.close()
    assert audit.get("raw-ok") is not None
    assert audit.get("evt-1") is not None


def test_database_rejects_duplicate_event_id_at_storage_level(repo) -> None:
    database, _ = repo
    conn = _raw(database)
    try:
        conn.execute(
            "INSERT INTO audit_events (event_id, actor, source, request_id, triggered_by,"
            " action, object_type, object_id, change_summary, result, reason, occurred_at)"
            " VALUES ('raw-dup', 'bob', 'cli', NULL, NULL, 'backup.create', 'backup', 'b-1',"
            " NULL, 'success', NULL, ?)",
            ("2026-01-01T00:00:05.000000+00:00",),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO audit_events (event_id, actor, source, request_id, triggered_by,"
                " action, object_type, object_id, change_summary, result, reason, occurred_at)"
                " VALUES ('raw-dup', 'bob', 'cli', NULL, NULL, 'backup.create', 'backup', 'b-1',"
                " NULL, 'success', NULL, ?)",
                ("2026-01-01T00:00:05.000000+00:00",),
            )
    finally:
        conn.close()


# ------------------------------------------------------------ 损坏行 fail-closed


def _raw_insert_event(conn: sqlite3.Connection, *, event_id: str, **values: str | None) -> None:
    """绕过仓库直接 INSERT：必填列给默认值，参数覆盖后可模拟损坏行。"""
    base: dict[str, str | None] = {
        "actor": "bob",
        "source": "cli",
        "request_id": None,
        "triggered_by": None,
        "action": "backup.create",
        "object_type": "backup",
        "object_id": "b-1",
        "change_summary": None,
        "result": "success",
        "reason": None,
        "occurred_at": "2026-01-01T00:00:05.000000+00:00",
    }
    row = base | values
    row["event_id"] = event_id
    conn.execute(
        "INSERT INTO audit_events (event_id, actor, source, request_id, triggered_by,"
        " action, object_type, object_id, change_summary, result, reason, occurred_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row["event_id"],
            row["actor"],
            row["source"],
            row["request_id"],
            row["triggered_by"],
            row["action"],
            row["object_type"],
            row["object_id"],
            row["change_summary"],
            row["result"],
            row["reason"],
            row["occurred_at"],
        ),
    )


# 只能注入能通过数据库 CHECK、但仓库解码会 fail-closed 的损坏形态：
# source/result/mode 等枚举列与空文本由 DB CHECK 直接拦截（属数据库层防御）。
@pytest.mark.parametrize(
    "corruption",
    [
        {"change_summary": "{not json"},  # type: ignore[dict-item]
        {"change_summary": '{"n": Infinity}'},  # type: ignore[dict-item]
        {"change_summary": '{"n": NaN}'},  # type: ignore[dict-item]
        {"change_summary": '{"a": 1, "a": 2}'},  # type: ignore[dict-item]  # 重复键不得 last-key-wins
        {"change_summary": '{"n": 1e999}'},  # type: ignore[dict-item]
        {"actor": "ali\nce"},
        {"action": "Product Apply"},
        {"request_id": " req-1 "},
        {"reason": " "},
        {"occurred_at": "2026-01-01"},  # type: ignore[dict-item]
    ],
)
def test_corrupt_rows_fail_closed_on_get_and_list(repo, corruption: dict[str, str]) -> None:
    database, audit = repo
    audit.append(_event(event_id="evt-good", occurred_at=_at(1)))
    conn = _raw(database)
    try:
        _raw_insert_event(conn, event_id="evt-bad", **corruption)
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        audit.get("evt-bad")
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "corrupt_audit_row"}
    with pytest.raises(ConfigurationError) as exc_info:
        audit.list(limit=10)
    assert exc_info.value.details == {"reason": "corrupt_audit_row"}
    # fail-closed 不泄漏损坏值或路径
    blob = f"{exc_info.value} | {exc_info.value!r} | {json.dumps(exc_info.value.to_public())}"
    assert database.path not in blob
    assert "not json" not in blob
    # 未损坏行仍可正常读取
    assert audit.get("evt-good") == _event(event_id="evt-good", occurred_at=_at(1))


# ------------------------------------------------------------ 并发


def test_concurrent_append_same_event_id_keeps_one_row(repo) -> None:
    database, audit = repo
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            audit.append(_event(event_id="evt-race"))
            outcome = "ok"
        except Exception as exc:  # noqa: BLE001 - 收集后统一断言
            outcome = type(exc).__name__
        with lock:
            results.append(outcome)

    start = threading.Event()
    threads = [threading.Thread(target=lambda: (start.wait(10), worker())) for _ in range(2)]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(results) == ["ConflictError", "ok"]
    conn = _raw(database)
    try:
        count = conn.execute(
            "SELECT count(*) FROM audit_events WHERE event_id = 'evt-race'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


# ------------------------------------------------------------ 协议


def test_repository_satisfies_frozen_protocol(repo) -> None:
    _, audit = repo
    assert isinstance(audit, AuditEventRepository)
    assert set(AuditEventRepository.__protocol_attrs__) == {"append", "get", "list"}
