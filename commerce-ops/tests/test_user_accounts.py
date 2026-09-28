"""S7-01 生产用户权威存储测试（migration 14 ``create-user-accounts``）。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- migration 14：首建幂等/重复执行空元组；v14 不再为尾版（当前尾版为
  migration 19 ``enable-aborted-product-apply-mutations``），仍验证 v14 台账
  name/checksum
  不被改写、users 表与 no-delete/username-immutable trigger 存在、checksum 漂移
  fail-closed、DB CHECK 防御（角色白名单、enabled 0/1、username 冻结规则、时间线）。
- Application DTO/清洗规则：username 冻结规则边界（首字符允许点/下划线/连字符、
  字符集 [A-Za-z0-9._-] 不含 @/+、1–64 长度、空白/控制/非 ASCII）、
  created_by/updated_by 身份清洗、时间必填 aware。
- Repository：四角色 add/get/list、重复 add → 稳定 ConflictError、不存在用户
  get → None / update/disable → 稳定 NotFoundError、update role/enabled、disable
  幂等 no-op 与恢复、无实际变化幂等 no-op（不推进元数据）、**审计时间单调**
  （实际变化的 update/disable 若 updated_at 早于存储行 → 稳定 ConflictError
  stale_updated_at；相等时间确定性写入）、写操作单事务原子
  （失败不残留半行）、时间元数据原样写入（不读时钟）。
- resolve（Web UserAccessResolver）：存在且 enabled → Role；未知/禁用/非法
  actor → None；损坏行全行 fail-closed（ConfigurationError corrupt_stored_record，
  不静默授权）。
- 并发：双连接同 username add 恰好一个成功、另一个稳定 ConflictError。

本文件只用 tmp_path SQLite 与标准库线程；不读取或写入任何正式 data root /
workspace / state / secrets / 日志。
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading

import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    NotFoundError,
)
from commerce_ops.application.system.users import (
    _USERNAME_RE,
    UserAccount,
    UserRepository,
    clean_actor,
    clean_username,
    is_valid_username,
    require_aware_datetime,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteUserRepository,
    current_schema_version,
    get_migrations,
)
from commerce_ops.web.security.roles import UserAccessResolver

_TS0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
_ROLES = (Role.VIEWER, Role.EDITOR, Role.PUBLISHER, Role.ADMIN)


def _at(seconds: int = 0) -> dt.datetime:
    return _TS0 + dt.timedelta(seconds=seconds)


def _account(
    username: str = "alice",
    role: Role = Role.VIEWER,
    enabled: bool = True,
    created_at: dt.datetime | None = None,
    created_by: str = "bootstrap",
    updated_at: dt.datetime | None = None,
    updated_by: str = "bootstrap",
) -> UserAccount:
    created_at = _at(0) if created_at is None else created_at
    updated_at = created_at if updated_at is None else updated_at
    return UserAccount(
        username=username,
        role=role,
        enabled=enabled,
        created_at=created_at,
        created_by=created_by,
        updated_at=updated_at,
        updated_by=updated_by,
    )


def _raw(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "users.db")


@pytest.fixture
def db(db_path) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


@pytest.fixture
def repo(db) -> SQLiteUserRepository:
    return SQLiteUserRepository(db)


# ---------------------------------------------------------------- migration 14


def test_migration_14_applies_idempotently_and_no_longer_tail(db_path) -> None:
    """migration 14（users）不再是尾版：完整升级应用到当前尾版 migration 17
    write_authorization 幂等；v14 台账 name/checksum 与注册表一致且不被改写，
    users 表及 trigger 齐备。"""
    db = SQLiteDatabase(db_path)
    real = get_migrations()
    assert db.schema_version() == 0
    expected = tuple(migration.version for migration in get_migrations())
    assert db.migrate() == expected
    assert db.schema_version() == expected[-1]
    assert db.migrate() == ()  # 幂等：重复执行不重复写
    assert current_schema_version() == expected[-1]
    # migration 14（users）仍冻结在 index 13，名称不被改写。
    assert real[13].version == 14
    assert real[13].name == "create-user-accounts"
    # 当前尾版已推进到 migration 19（Product Apply aborted journal）。
    tail = get_migrations()[-1]
    assert tail.version == 19
    assert tail.name == "enable-aborted-product-apply-mutations"
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT version, name, checksum FROM schema_migrations"
            " WHERE version = 14"
        ).fetchone()
        assert int(row[0]) == 14
        assert str(row[1]) == real[13].name
        assert str(row[2]) == real[13].checksum  # 台账 checksum 与注册表一致
        # migration 17 追加的 write_authorization 单行表随完整升级建立。
        row17 = conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type = 'table' AND name = 'write_authorization'"
        ).fetchone()
        assert row17 is not None
        names = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master"
                " WHERE type IN ('table', 'trigger') AND name LIKE 'users%'"
            ).fetchall()
        }
        assert names == {"users", "users_username_immutable", "users_no_delete"}
    finally:
        conn.close()


def test_migration_14_checksum_drift_fails_closed(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE schema_migrations SET checksum = ? WHERE version = 14",
            ("0" * 64,),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        SQLiteDatabase(db_path).migrate()
    assert exc_info.value.details == {"reason": "checksum_drift", "version": 14}


def test_users_table_db_constraints(db_path) -> None:
    """users 表 DB CHECK/trigger 防御：角色白名单、enabled、username 冻结规则、
    时间线、username 不可改写、无 delete 路径。"""
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    base = (
        "INSERT INTO users (username, role, enabled, created_at, created_by,"
        " updated_at, updated_by)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)"
    )
    values = (
        "alice",
        "viewer",
        1,
        "2026-01-01T00:00:00.000000+00:00",
        "bootstrap",
        "2026-01-01T00:00:00.000000+00:00",
        "bootstrap",
    )
    try:
        conn.execute(base, values)  # 规范行可写入
        invalid_rows = [
            ("role-unknown", "superuser", 1),
            ("enabled-two", "viewer", 2),
            ("enabled-text", "viewer", "yes"),
            ("at-sign", "a@b", 1),
            ("leading-at", "@alice", 1),
            ("plus-sign", "a+b", 1),
            ("interior-space", "ali ce", 1),
            ("non-ascii", "alicé", 1),
            ("too-long", "a" * 65, 1),
            ("empty-name", "", 1),
        ]
        for username, role, enabled in invalid_rows:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(base, (username, role, enabled, *_times()))
        # 时间线：updated_at 不得早于 created_at。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                base,
                (
                    "chronology",
                    "viewer",
                    1,
                    "2026-01-02T00:00:00.000000+00:00",
                    "bootstrap",
                    "2026-01-01T00:00:00.000000+00:00",
                    "bootstrap",
                ),
            )
        # 64 字符边界用户名，以及点/下划线/连字符开头（均允许）。
        conn.execute(base, ("a" * 64, "viewer", 1, *_times()))
        conn.execute(base, ("1st-user", "editor", 1, *_times()))
        conn.execute(base, (".hidden", "viewer", 1, *_times()))
        conn.execute(base, ("_svc", "editor", 1, *_times()))
        conn.execute(base, ("-svc", "admin", 1, *_times()))
        # 无 delete 路径：trigger 拒绝 DELETE。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM users WHERE username = 'alice'")
        # username 一经写入不可改写。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE users SET username = 'bob' WHERE username = 'alice'"
            )
        # 身份列 created_by 拒绝空白/控制字符。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                base,
                (
                    "bad-actor",
                    "viewer",
                    1,
                    "2026-01-01T00:00:00.000000+00:00",
                    "bad actor",
                    "2026-01-01T00:00:00.000000+00:00",
                    "bootstrap",
                ),
            )
    finally:
        conn.close()


def _times() -> tuple[str, str, str, str]:
    return (
        "2026-01-01T00:00:00.000000+00:00",
        "bootstrap",
        "2026-01-01T00:00:00.000000+00:00",
        "bootstrap",
    )


# ---------------------------------------------------------------- DTO / 清洗规则


def test_username_frozen_regex_is_pinned() -> None:
    """用户名正则必须**精确**为 ^[A-Za-z0-9._-]{1,64}$（冻结合同，防漂移）。

    允许首字符为点/下划线/连字符；不允许 @/+；最长 64。直接断言模式文本与
    关键边界，任何对冻结正则的改动都会在此暴露。
    """
    assert _USERNAME_RE.pattern == r"^[A-Za-z0-9._-]{1,64}$"
    # 首字符为点/下划线/连字符（或字母/数字）均允许。
    for name in (".a", "_a", "-a", "alice", "1a", "a.b_c-d"):
        assert _USERNAME_RE.fullmatch(name) is not None, name
    # 最长 64；@/+ 任意位置不允许。
    assert _USERNAME_RE.fullmatch("a" * 64) is not None
    assert _USERNAME_RE.fullmatch("a" * 65) is None
    assert _USERNAME_RE.fullmatch("a@b") is None
    assert _USERNAME_RE.fullmatch("a+b") is None


def test_username_frozen_rule_boundaries() -> None:
    assert is_valid_username("alice")
    assert is_valid_username("a")
    assert is_valid_username("a" * 64)
    assert is_valid_username("1st-user")
    assert is_valid_username("a.b_c-d")
    assert is_valid_username("A-9")
    # 首字符允许点/下划线/连字符。
    assert is_valid_username(".alice")
    assert is_valid_username("_alice")
    assert is_valid_username("-alice")
    assert not is_valid_username("")
    assert not is_valid_username("a" * 65)
    # 不允许 @ / +（任意位置）。
    assert not is_valid_username("@alice")
    assert not is_valid_username("a@b")
    assert not is_valid_username("+alice")
    assert not is_valid_username("a+b")
    # 不允许空白/控制字符/非 ASCII/首尾空白。
    assert not is_valid_username("ali ce")
    assert not is_valid_username("ali\tce")
    assert not is_valid_username("alicé")
    assert not is_valid_username(" alice")
    assert not is_valid_username("alice ")
    assert not is_valid_username(None)
    assert not is_valid_username(123)
    assert clean_username(" alice ") == "alice"  # 首尾空白归一为规范值
    assert clean_username("admin-1") == "admin-1"
    assert clean_username("-alice") == "-alice"
    with pytest.raises(InvalidArgumentError) as exc_info:
        clean_username("@alice")
    assert exc_info.value.details == {
        "field": "username",
        "reason": "invalid_username",
    }


def test_actor_fields_and_time_validation() -> None:
    assert clean_actor("bootstrap", field="updated_by") == "bootstrap"
    assert clean_actor("system:provisioner", field="updated_by") == "system:provisioner"
    with pytest.raises(InvalidArgumentError) as exc_info:
        clean_actor("  ", field="updated_by")
    assert exc_info.value.details == {"field": "updated_by", "reason": "empty"}
    with pytest.raises(InvalidArgumentError) as exc_info:
        clean_actor("has space", field="created_by")
    assert exc_info.value.details == {
        "field": "created_by",
        "reason": "invalid_characters",
    }
    aware = require_aware_datetime(_at(1), field="updated_at")
    assert aware == _at(1)
    with pytest.raises(InvalidArgumentError):
        require_aware_datetime(dt.datetime(2026, 1, 1), field="updated_at")  # naive
    with pytest.raises(InvalidArgumentError):
        require_aware_datetime("2026-01-01", field="updated_at")


def test_user_account_dto_validation() -> None:
    account = _account(role="admin")  # 角色 token 字符串被规范为 Role 成员
    assert account.role is Role.ADMIN
    assert account.username == "alice"
    assert account.enabled is True
    assert account.to_public() == {
        "username": "alice",
        "role": "admin",
        "enabled": True,
        "created_at": _at(0).isoformat(),
        "created_by": "bootstrap",
        "updated_at": _at(0).isoformat(),
        "updated_by": "bootstrap",
    }
    with pytest.raises(InvalidArgumentError):
        _account(username="not valid!")  # 冻结规则
    with pytest.raises(InvalidArgumentError):
        _account(role="superuser")
    with pytest.raises(InvalidArgumentError):
        _account(enabled=1)  # 必须为 bool
    with pytest.raises(InvalidArgumentError):
        _account(created_at=_at(5), updated_at=_at(0))  # 时间线倒置


def test_user_account_dto_rejects_chronology_inversion() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _account(created_at=_at(5), updated_at=_at(0))
    assert exc_info.value.details == {
        "field": "updated_at",
        "reason": "invalid_chronology",
    }


# ---------------------------------------------------------------- add / get / list


def test_protocol_conformance(repo) -> None:
    """repo 同时满足 UserRepository Port 与 Web UserAccessResolver Protocol。"""
    assert isinstance(repo, UserRepository)
    assert isinstance(repo, UserAccessResolver)


def test_add_get_list_four_roles(db, repo) -> None:
    for index, role in enumerate(_ROLES):
        repo.add(_account(username=f"user{index}", role=role, created_at=_at(index)))
    assert repo.list() == tuple(
        repo.get(username)
        for username in ("user0", "user1", "user2", "user3")
    )
    # 确定性排序：username 升序。
    assert [account.username for account in repo.list()] == sorted(
        ["user0", "user1", "user2", "user3"]
    )
    for index, role in enumerate(_ROLES):
        stored = repo.get(f"user{index}")
        assert stored is not None
        assert stored.role is role
        assert stored.enabled is True
        assert stored.created_at == _at(index)
        assert stored.created_by == "bootstrap"
        assert stored.updated_at == stored.created_at  # 新建：更新时间=创建时间
    # 时间元数据原样写入（不读时钟）。
    conn = _raw(db.path)
    try:
        row = conn.execute(
            "SELECT updated_at, updated_by FROM users WHERE username = 'user0'"
        ).fetchone()
        assert str(row[0]) == "2026-01-01T00:00:00.000000+00:00"
        assert str(row[1]) == "bootstrap"
    finally:
        conn.close()


def test_add_stores_disabled_flag_and_get_missing_is_none(repo) -> None:
    repo.add(_account(username="offline", enabled=False))
    stored = repo.get("offline")
    assert stored is not None
    assert stored.enabled is False
    assert repo.get("ghost") is None  # 不存在返回 None，不抛错


def test_duplicate_add_conflicts_stably(repo) -> None:
    first = _account(username="alice", role=Role.ADMIN)
    repo.add(first)
    with pytest.raises(ConflictError) as exc_info:
        repo.add(first)  # 同内容重复 add 也拒绝（非幂等伪装新建）
    assert exc_info.value.details == {
        "field": "username",
        "reason": "user_already_exists",
    }
    assert repo.list() == (repo.get("alice"),)  # 失败不残留、不覆盖既有行


def test_username_boundaries_via_repository(repo) -> None:
    repo.add(_account(username="a"))
    repo.add(_account(username="a" * 64))
    repo.add(_account(username="1st-user"))
    repo.add(_account(username="a.b_c-d"))
    repo.add(_account(username=".hidden"))
    repo.add(_account(username="_svc"))
    repo.add(_account(username="-svc"))
    assert repo.get("a") is not None
    assert repo.get("a" * 64) is not None
    assert repo.get("1st-user") is not None
    assert repo.get("a.b_c-d") is not None
    assert repo.get(".hidden") is not None
    assert repo.get("_svc") is not None
    assert repo.get("-svc") is not None
    for invalid in ("", "@x", "a@b", "+x", "a+b", "x y", "x" * 65, "xé", 123):
        with pytest.raises(InvalidArgumentError):
            repo.add(_account(username=invalid))
    with pytest.raises(InvalidArgumentError):
        repo.get("@x")  # 查询键同样按冻结规则拒绝
    with pytest.raises(InvalidArgumentError):
        repo.update("@x", role=Role.EDITOR, updated_at=_at(1), updated_by="root")
    # 合法格式但未注册 → NotFoundError（非 InvalidArgumentError）。
    with pytest.raises(NotFoundError):
        repo.update("-ghost", role=Role.EDITOR, updated_at=_at(1), updated_by="root")


# ---------------------------------------------------------------- update / disable


def test_update_role_and_metadata(repo) -> None:
    created = repo.add(_account(username="alice", role=Role.VIEWER))
    updated = repo.update(
        "alice",
        role=Role.PUBLISHER,
        updated_at=_at(10),
        updated_by="root",
    )
    assert updated.role is Role.PUBLISHER
    assert updated.enabled is True
    assert updated.created_at == created.created_at  # 创建元数据不变
    assert updated.updated_at == _at(10)
    assert updated.updated_by == "root"
    assert repo.get("alice") == updated  # 持久化回读一致


def test_update_role_accepts_token_string(repo) -> None:
    repo.add(_account(username="alice", role=Role.VIEWER))
    updated = repo.update(
        "alice", role="admin", updated_at=_at(1), updated_by="root"
    )
    assert updated.role is Role.ADMIN


def test_update_enabled_flag_and_noop(repo) -> None:
    repo.add(_account(username="alice", role=Role.VIEWER))
    disabled = repo.update(
        "alice", enabled=False, updated_at=_at(2), updated_by="root"
    )
    assert disabled.enabled is False
    assert disabled.updated_at == _at(2)
    # 无实际变化：幂等 no-op，不写入、不推进更新元数据。
    before = repo.get("alice")
    noop = repo.update(
        "alice", enabled=False, updated_at=_at(99), updated_by="other"
    )
    assert noop == before
    assert noop.updated_at == _at(2)
    assert repo.get("alice").updated_at == _at(2)


def test_update_requires_change_and_valid_values(repo) -> None:
    repo.add(_account(username="alice"))
    with pytest.raises(InvalidArgumentError) as exc_info:
        repo.update("alice", updated_at=_at(1), updated_by="root")
    assert exc_info.value.details == {"reason": "missing_change"}
    with pytest.raises(InvalidArgumentError):
        repo.update("alice", role="superuser", updated_at=_at(1), updated_by="root")
    with pytest.raises(InvalidArgumentError):
        repo.update("alice", enabled=1, updated_at=_at(1), updated_by="root")
    with pytest.raises(InvalidArgumentError):
        repo.update("alice", role=Role.EDITOR, updated_at=_at(1), updated_by="")
    with pytest.raises(InvalidArgumentError):
        repo.update("alice", role=Role.EDITOR, updated_at="now", updated_by="root")


def test_update_and_disable_missing_user_not_found(repo) -> None:
    repo.add(_account(username="alice"))
    with pytest.raises(NotFoundError) as exc_info:
        repo.update("ghost", role=Role.EDITOR, updated_at=_at(1), updated_by="root")
    assert exc_info.value.details == {"field": "username", "reason": "user_not_found"}
    with pytest.raises(NotFoundError):
        repo.disable("ghost", updated_at=_at(1), updated_by="root")
    assert repo.get("alice") is not None  # 失败操作不影响既有用户


def test_disable_idempotent_and_reenable_restores(repo) -> None:
    repo.add(_account(username="alice", role=Role.ADMIN))
    assert repo.resolve("alice") is Role.ADMIN
    first = repo.disable("alice", updated_at=_at(1), updated_by="root")
    assert first.enabled is False
    assert first.updated_at == _at(1)
    assert repo.resolve("alice") is None  # 禁用即拒绝授权
    # 已禁用再 disable：幂等 no-op，不推进元数据、不报错。
    again = repo.disable("alice", updated_at=_at(2), updated_by="root")
    assert again == first
    assert again.updated_at == _at(1)
    # 恢复：重新启用后 resolve 重新返回角色。
    restored = repo.update(
        "alice", enabled=True, updated_at=_at(3), updated_by="root"
    )
    assert restored.enabled is True
    assert restored.updated_at == _at(3)
    assert repo.resolve("alice") is Role.ADMIN


def test_update_rejects_stale_updated_at_when_actual_change(repo) -> None:
    """实际字段变化的 update 若 updated_at 早于存储行 → 稳定业务错误。"""
    repo.add(_account(username="alice", role=Role.VIEWER))  # stored updated_at = t0
    repo.update("alice", role=Role.EDITOR, updated_at=_at(10), updated_by="root-a")
    with pytest.raises(ConflictError) as exc_info:
        repo.update("alice", role=Role.ADMIN, updated_at=_at(9), updated_by="root-b")
    assert exc_info.value.details == {
        "field": "updated_at",
        "reason": "stale_updated_at",
    }
    # 拒绝后存储行保持原状（editor @ t10），零半写、时间不回退。
    stored = repo.get("alice")
    assert stored.role is Role.EDITOR
    assert stored.updated_at == _at(10)
    assert stored.updated_by == "root-a"


def test_disable_stale_rejected_and_equal_time_applies_deterministically(
    repo,
) -> None:
    """disable 同样受 updated_at 单调约束；相等时间实际变化照常写入。"""
    repo.add(_account(username="alice", role=Role.VIEWER))  # enabled @ t0
    repo.update("alice", role=Role.EDITOR, updated_at=_at(5), updated_by="root-a")
    # 早于存储行（t5）且实际变化（enable→disable）→ 稳定拒绝。
    with pytest.raises(ConflictError) as exc_info:
        repo.disable("alice", updated_at=_at(4), updated_by="root-b")
    assert exc_info.value.details == {
        "field": "updated_at",
        "reason": "stale_updated_at",
    }
    stored = repo.get("alice")
    assert stored.enabled is True
    assert stored.updated_at == _at(5)
    # 相等时间：实际变化照常写入，updated_at 保留同刻、updated_by 更新。
    disabled = repo.disable("alice", updated_at=_at(5), updated_by="root-c")
    assert disabled.enabled is False
    assert disabled.updated_at == _at(5)
    assert disabled.updated_by == "root-c"
    # 已禁用后再 disable（即使时间更早）：无实际变化 → 幂等 no-op，不报错不推进。
    again = repo.disable("alice", updated_at=_at(2), updated_by="root-d")
    assert again == disabled
    assert repo.get("alice").updated_at == _at(5)


# ---------------------------------------------------------------- resolve


def test_resolve_enabled_unknown_and_invalid(repo) -> None:
    repo.add(_account(username="alice", role=Role.VIEWER))
    repo.add(_account(username="admin-1", role=Role.ADMIN))
    repo.add(_account(username="-svc", role=Role.EDITOR))
    assert repo.resolve("alice") is Role.VIEWER
    assert repo.resolve("admin-1") is Role.ADMIN
    assert repo.resolve("-svc") is Role.EDITOR
    # 未知用户（含合法格式未注册）/ 非法 actor / 非字符串一律 None（fail-closed）。
    for actor in (
        "ghost", "-ghost", "bad name", "bad\tname", "", " alice",
        "alicé", "@bad", 123, None,
    ):
        assert repo.resolve(actor) is None
    # 大小写敏感：只有精确匹配存在。
    assert repo.resolve("Alice") is None
    assert repo.resolve("ADMIN-1") is None


def test_resolve_returns_none_for_disabled_even_when_role_stored(repo) -> None:
    repo.add(_account(username="alice", role=Role.ADMIN, enabled=False))
    assert repo.get("alice").role is Role.ADMIN  # 角色仍被权威保存
    assert repo.resolve("alice") is None


def test_unmigrated_database_fails_closed(db_path) -> None:
    repo = SQLiteUserRepository(SQLiteDatabase(db_path))
    with pytest.raises(ConfigurationError) as exc_info:
        repo.add(_account())
    assert exc_info.value.details == {"reason": "schema_not_initialized"}
    with pytest.raises(ConfigurationError):
        repo.get("alice")
    with pytest.raises(ConfigurationError):
        repo.resolve("alice")


# ---------------------------------------------------------------- 损坏行 fail-closed


def _corrupt_updated_at(db_path: str, username: str = "alice") -> None:
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE users SET updated_at = 'tampered-not-a-time'"
            " WHERE username = ?",
            (username,),
        )
    finally:
        conn.close()


def test_corrupt_row_fails_closed_in_resolve(db, repo, db_path) -> None:
    repo.add(_account(username="alice", role=Role.ADMIN))
    _corrupt_updated_at(db_path)
    # 损坏行绝不静默授权，也不静默当作未知用户 → fail-closed 抛错。
    with pytest.raises(ConfigurationError) as exc_info:
        repo.resolve("alice")
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    # 读路径同样 fail-closed；错误文本不回显损坏值。
    message = str(exc_info.value)
    assert "tampered-not-a-time" not in message


def test_corrupt_row_fails_closed_in_get_and_list(db, repo, db_path) -> None:
    repo.add(_account(username="alice", role=Role.ADMIN))
    repo.add(_account(username="bob", role=Role.VIEWER))
    _corrupt_updated_at(db_path)
    with pytest.raises(ConfigurationError):
        repo.get("alice")
    with pytest.raises(ConfigurationError):
        repo.list()  # 任意损坏行使整表读取 fail-closed
    with pytest.raises(ConfigurationError):
        repo.update("alice", role=Role.EDITOR, updated_at=_at(1), updated_by="root")
    with pytest.raises(ConfigurationError):
        repo.disable("alice", updated_at=_at(1), updated_by="root")


# ---------------------------------------------------------------- 并发


def test_concurrent_duplicate_add_allows_only_one_success(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    first = SQLiteUserRepository(db)
    second = SQLiteUserRepository(db)
    results: list[str] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(repository: SQLiteUserRepository) -> None:
        try:
            barrier.wait(timeout=10)
            repository.add(_account(username="alice", role=Role.ADMIN))
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append("ok")

    threads = [
        threading.Thread(target=run, args=(first,)),
        threading.Thread(target=run, args=(second,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 1  # 竞争同一 username：恰好一个成功
    assert len(errors) == 1
    assert isinstance(errors[0], ConflictError)
    assert errors[0].details == {
        "field": "username",
        "reason": "user_already_exists",
    }
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT count(*) FROM users WHERE username = 'alice'"
        ).fetchone()
        assert int(row[0]) == 1  # 零半写、零重复行
    finally:
        conn.close()
