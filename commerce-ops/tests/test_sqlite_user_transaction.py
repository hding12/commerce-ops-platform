"""SQLiteUserTransaction 显式用户事务定向测试（S7-01a6a）。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- 事务边界状态机：未 begin 时任何操作/提交 → InvalidStateError
  （user_transaction_not_active）；重复 begin → InvalidStateError；commit/rollback
  后事务结束（可再次 begin）。
- staged 语义：add/update/disable 在 begin 后同一未提交事务内执行——提交前外部
  连接看不到 staged 行，事务内 get/list 可见；commit 后持久化。
- **回滚即真实 ROLLBACK**：staged add 后 rollback → 无任何行残留；DB trigger
  从机制上禁止 DELETE（``users_no_delete``），因此“用 DELETE 补偿新用户”在
  存储层不可能发生。
- Repository 同款语义：重复 add → 稳定 ConflictError（user_already_exists）；
  不存在用户 update/disable → NotFoundError（user_not_found）；无实际变化幂等
  no-op（不推进元数据）；审计时间单调（实际变化且 updated_at 早于存储行 →
  ConflictError stale_updated_at；相等时间确定性写入）。
- commit 失败（确定性注入 sqlite OperationalError）→ 稳定 storage_failure、
  事务结束、**无任何行被提交**；rollback 失败被容忍（连接关闭即回滚）。
- 未迁移 schema → begin fail-closed；损坏/篡改行读取 fail-closed
  （corrupt_stored_record）；公开错误不回显 SQL/路径/值。

本文件只用 tmp_path SQLite 与标准库；不读取或写入任何正式 data root /
workspace / state / secrets / 日志。
"""

from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.system.users import UserAccount
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, SQLiteUserTransaction
from commerce_ops.infrastructure.sqlite import user_transaction as ut_module

_TS0 = dt.datetime(2026, 2, 1, tzinfo=dt.timezone.utc)


def _at(seconds: int = 0) -> dt.datetime:
    return _TS0 + dt.timedelta(seconds=seconds)


def _account(
    username: str = "alice",
    role: Role = Role.VIEWER,
    enabled: bool = True,
) -> UserAccount:
    return UserAccount(
        username=username,
        role=role,
        enabled=enabled,
        created_at=_at(0),
        created_by="bootstrap",
        updated_at=_at(0),
        updated_by="bootstrap",
    )


def _raw(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    conn.row_factory = sqlite3.Row
    return conn


@pytest.fixture
def db(tmp_path) -> SQLiteDatabase:
    path = str(tmp_path / "tx.db")
    database = SQLiteDatabase(path)
    database.migrate()
    return database


@pytest.fixture
def tx(db) -> SQLiteUserTransaction:
    return SQLiteUserTransaction(db)


# ---------------------------------------------------------------------------
# 事务边界状态机
# ---------------------------------------------------------------------------


def test_operations_require_active_transaction(tx) -> None:
    for op in (
        lambda: tx.add(_account()),
        lambda: tx.update("alice", role=Role.EDITOR, updated_at=_at(1),
                          updated_by="admin"),
        lambda: tx.disable("alice", updated_at=_at(1), updated_by="admin"),
        lambda: tx.get("alice"),
        lambda: tx.list(),
        lambda: tx.commit(),
        lambda: tx.rollback(),
    ):
        with pytest.raises(InvalidStateError) as err:
            op()
        assert err.value.details["reason"] == "user_transaction_not_active"


def test_nested_begin_rejected(tx) -> None:
    tx.begin()
    try:
        with pytest.raises(InvalidStateError) as err:
            tx.begin()
        assert err.value.details["reason"] == "user_transaction_already_active"
    finally:
        tx.rollback()
    assert not tx.active


def test_commit_and_rollback_end_transaction(tx) -> None:
    tx.begin()
    tx.add(_account("alice"))
    tx.commit()
    assert not tx.active
    tx.begin()
    assert tx.get("alice") is not None
    tx.rollback()
    assert not tx.active
    # 结束后可再次 begin（单实例顺序复用）。
    tx.begin()
    tx.commit()


# ---------------------------------------------------------------------------
# staged 语义与提交边界
# ---------------------------------------------------------------------------


def test_staged_add_invisible_until_commit(db, tx) -> None:
    tx.begin()
    tx.add(_account("alice"))
    # 同一事务内可见；外部新连接不可见（未提交）。
    assert tx.get("alice") is not None
    conn = _raw(db.path)
    try:
        row = conn.execute(
            "SELECT username FROM users WHERE username = 'alice'"
        ).fetchone()
        assert row is None
    finally:
        conn.close()
    tx.commit()
    conn = _raw(db.path)
    try:
        row = conn.execute(
            "SELECT username FROM users WHERE username = 'alice'"
        ).fetchone()
        assert str(row[0]) == "alice"
    finally:
        conn.close()


def test_rollback_discards_staged_writes_without_delete(db, tx) -> None:
    """回滚即真实 ROLLBACK：staged add/update 后 rollback → 无任何残留。"""
    tx.begin()
    tx.add(_account("alice"))
    tx.update("alice", role=Role.ADMIN, updated_at=_at(2), updated_by="admin")
    assert tx.get("alice").role is Role.ADMIN
    tx.rollback()
    assert not tx.active
    conn = _raw(db.path)
    try:
        count = int(
            conn.execute("SELECT count(*) FROM users").fetchone()[0]
        )
        assert count == 0
    finally:
        conn.close()


def test_delete_is_impossible_by_schema(db) -> None:
    """users_no_delete trigger：DELETE 从机制上被拒绝 → 补偿绝不可能是 DELETE。"""
    tx = SQLiteUserTransaction(db)
    tx.begin()
    tx.add(_account("alice"))
    tx.commit()
    conn = _raw(db.path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM users")
    finally:
        conn.close()


def test_staged_update_seen_within_tx_but_not_externally(db, tx) -> None:
    tx.begin()
    tx.add(_account("alice"))
    tx.commit()

    tx.begin()
    tx.update("alice", role=Role.PUBLISHER, enabled=False,
              updated_at=_at(3), updated_by="admin")
    assert tx.get("alice").role is Role.PUBLISHER
    conn = _raw(db.path)
    try:
        row = conn.execute(
            "SELECT role FROM users WHERE username = 'alice'"
        ).fetchone()
        assert str(row[0]) == "viewer"  # 外部仍见旧值
    finally:
        conn.close()
    tx.rollback()
    conn = _raw(db.path)
    try:
        row = conn.execute(
            "SELECT role FROM users WHERE username = 'alice'"
        ).fetchone()
        assert str(row[0]) == "viewer"
    finally:
        conn.close()


def test_list_includes_staged_rows(tx) -> None:
    tx.begin()
    tx.add(_account("alice", role=Role.VIEWER))
    tx.add(_account("bob", role=Role.ADMIN))
    accounts = list(tx.list())
    assert [a.username for a in accounts] == ["alice", "bob"]
    tx.commit()
    tx.begin()
    assert [a.username for a in tx.list()] == ["alice", "bob"]
    tx.rollback()


# ---------------------------------------------------------------------------
# Repository 同款语义（事务内）
# ---------------------------------------------------------------------------


def test_duplicate_add_conflict_within_tx(tx) -> None:
    tx.begin()
    tx.add(_account("alice"))
    with pytest.raises(ConflictError) as err:
        tx.add(_account("alice"))
    assert err.value.details["reason"] == "user_already_exists"
    # 冲突后事务仍可继续并干净结束（未提交任何重复行）。
    tx.rollback()
    assert not tx.active
    tx.begin()
    tx.add(_account("alice"))
    tx.commit()


def test_update_and_disable_missing_user_not_found(tx) -> None:
    tx.begin()
    with pytest.raises(NotFoundError) as err:
        tx.update("ghost", role=Role.EDITOR, updated_at=_at(1),
                  updated_by="admin")
    assert err.value.details["reason"] == "user_not_found"
    with pytest.raises(NotFoundError):
        tx.disable("ghost", updated_at=_at(1), updated_by="admin")
    tx.rollback()


def test_idempotent_noop_update_does_not_advance_metadata(tx) -> None:
    tx.begin()
    tx.add(_account("alice", role=Role.VIEWER, enabled=True))
    tx.commit()

    tx.begin()
    stored = tx.get("alice")
    same = tx.update("alice", role=Role.VIEWER, enabled=True,
                     updated_at=_at(99), updated_by="intruder")
    assert same == stored
    assert same.updated_at == stored.updated_at  # 未推进
    tx.rollback()

    tx.begin()
    current = tx.get("alice")
    assert current.updated_at == stored.updated_at
    tx.rollback()


def test_stale_updated_at_conflict_and_equal_time_write(tx) -> None:
    tx.begin()
    tx.add(_account("alice"))
    tx.commit()

    tx.begin()
    with pytest.raises(ConflictError) as err:
        tx.update("alice", role=Role.ADMIN, updated_at=_at(-5),
                  updated_by="admin")
    assert err.value.details["reason"] == "stale_updated_at"
    # 相等时间按确定性语义照常写入。
    after = tx.update("alice", role=Role.ADMIN, updated_at=_at(0),
                      updated_by="admin")
    assert after.role is Role.ADMIN
    assert after.updated_at == _at(0)
    tx.commit()

    tx.begin()
    stored = tx.get("alice")
    assert stored.role is Role.ADMIN
    with pytest.raises(ConflictError):
        tx.disable("alice", updated_at=_at(-1), updated_by="admin")
    tx.rollback()


def test_disable_idempotent_noop(tx) -> None:
    tx.begin()
    tx.add(_account("alice"))
    tx.disable("alice", updated_at=_at(1), updated_by="admin")
    tx.commit()

    tx.begin()
    stored = tx.get("alice")
    assert stored.enabled is False
    same = tx.disable("alice", updated_at=_at(99), updated_by="admin")
    assert same == stored
    assert same.updated_at == _at(1)  # no-op 不推进
    tx.rollback()


def test_invalid_inputs_raise_stable_errors(tx) -> None:
    tx.begin()
    with pytest.raises(InvalidArgumentError):
        tx.add(_account("bad@name"))
    with pytest.raises(InvalidArgumentError):
        tx.update("alice", updated_at=_at(1), updated_by="admin")  # 无变更字段
    with pytest.raises(InvalidArgumentError):
        tx.update("alice", role=Role.ADMIN, enabled="yes",
                  updated_at=_at(1), updated_by="admin")
    tx.rollback()


# ---------------------------------------------------------------------------
# commit/rollback 失败确定性注入
# ---------------------------------------------------------------------------


def test_commit_failure_raises_stable_error_and_commits_nothing(
    db, tx, monkeypatch
) -> None:
    real_commit = ut_module._execute_commit
    state = {"left": 1}

    def flaky_commit(conn):
        if state["left"] > 0:
            state["left"] -= 1
            raise sqlite3.OperationalError("injected commit failure")
        return real_commit(conn)

    monkeypatch.setattr(ut_module, "_execute_commit", flaky_commit)
    tx.begin()
    tx.add(_account("alice"))
    with pytest.raises(ConfigurationError) as err:
        tx.commit()
    assert err.value.details["reason"] == "storage_failure"
    assert not tx.active  # 事务已结束；未提交内容未持久化

    conn = _raw(db.path)
    try:
        count = int(conn.execute("SELECT count(*) FROM users").fetchone()[0])
        assert count == 0  # 绝不留下已提交的半变更
    finally:
        conn.close()


def test_rollback_failure_is_tolerated(db, tx, monkeypatch) -> None:
    real_rollback = ut_module._execute_rollback
    state = {"left": 1}

    def flaky_rollback(conn):
        if state["left"] > 0:
            state["left"] -= 1
            raise sqlite3.OperationalError("injected rollback failure")
        return real_rollback(conn)

    monkeypatch.setattr(ut_module, "_execute_rollback", flaky_rollback)
    tx.begin()
    tx.add(_account("alice"))
    tx.rollback()  # 不抛错；连接关闭自动回滚
    assert not tx.active
    conn = _raw(db.path)
    try:
        count = int(conn.execute("SELECT count(*) FROM users").fetchone()[0])
        assert count == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# schema / 损坏行 fail-closed
# ---------------------------------------------------------------------------


def test_begin_fails_closed_on_unmigrated_schema(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "fresh.db"))
    tx = SQLiteUserTransaction(database)
    with pytest.raises(ConfigurationError) as err:
        tx.begin()
    assert err.value.details["reason"] == "schema_not_initialized"
    assert not tx.active


def test_corrupt_row_fails_closed(db, tx) -> None:
    tx.begin()
    tx.add(_account("alice"))
    tx.commit()
    conn = _raw(db.path)
    try:
        conn.execute(
            "UPDATE users SET updated_at = 'tampered-not-a-time'"
            " WHERE username = 'alice'"
        )
    finally:
        conn.close()
    tx.begin()
    with pytest.raises(ConfigurationError) as err:
        tx.get("alice")
    assert err.value.details["reason"] == "corrupt_stored_record"
    with pytest.raises(ConfigurationError):
        tx.list()
    tx.rollback()
    # 错误不回显篡改内容/SQL。
    assert "tampered-not-a-time" not in str(err.value)
    assert "UPDATE" not in str(err.value)
