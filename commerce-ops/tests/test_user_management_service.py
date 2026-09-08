"""用户管理可恢复事务内核服务定向测试（test_user_management_service，S7-01a6a）。

覆盖（真实 tmp_path SQLite + 真实 users.caddy 文件 + 注入 fake Caddy runner；
确定性小规模正反例，无 fuzz、无真实 Caddy/systemctl）：

- 成功路径：add（active → validate 先于 reload、committed、一致）；add（inactive
  → ``pending_apply``、不 reload）；update 只改角色（不碰 snippet、不调
  validate/reload）；update 换 hash（原子改写 snippet 行并 validate/reload）；
  disable 只更新 SQLite enabled=false、不删除/不改写 snippet 行。
- 幂等与错误：无实际变化 update/disable → ``noop``（零副作用）；重复 add →
  稳定 ConflictError 且两侧零副作用；不存在用户/非法输入 → 稳定错误。
- **故障点反例（validate / reload / 文件替换 / DB commit）**：任一失败都
  补偿恢复（旧 snippet 字节级还原、真实回滚 DB、必要时 reload 回旧配置并复验
  validate），**不记 pending_apply、绝不伪称成功**；错误 details 机器可判定
  （reason/compensation token），补偿后 check_consistency 一致。
- **补偿失败**：`user_compensation_failed` + doctor 一致性判定不一致；此后写
  入口 fail-closed（``users_inconsistent``）拒绝直至人工修复/幂等重跑收敛。
- 提交前一致性自检 fail-closed；hash/密码不落 SQLite（DB 字节不含 hash）；
  repr/错误/公开结构不回显 hash、密码、路径或命令输出。
- 并发重复 add（双实例）恰一个成功、另一个稳定 ConflictError。

本文件只用 tmp_path SQLite/文件与注入 fake runner；不读取正式 env/secrets/state，
不执行真实 Caddy/systemctl。
"""

from __future__ import annotations

import datetime as dt
import os
import sqlite3

import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    NotFoundError,
)
from commerce_ops.application.system.user_management import (
    CaddyRunResult,
    UserChangeState,
    UserManagementService,
)
from commerce_ops.infrastructure.caddy import CaddyUsersStore, parse_snippet_bytes
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteUserRepository,
    SQLiteUserTransaction,
)
from commerce_ops.infrastructure.sqlite import user_transaction as ut_module

_TS0 = dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc)

# 受限单行 hash token 示例（合成占位值，非真实凭据）。
HASH_A = "$2a$10$abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123"
HASH_B = "$2b$12$0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUV"


def _at(seconds: int = 0) -> dt.datetime:
    return _TS0 + dt.timedelta(seconds=seconds)


class FakeCaddy:
    """注入的 Caddy 生命周期 fake：记录调用顺序；可按次数注入 validate/reload 失败。"""

    def __init__(
        self,
        *,
        active: bool = True,
        validate_failures: int = 0,
        reload_failures: int = 0,
    ) -> None:
        self._active = active
        self._validate_failures = validate_failures
        self._reload_failures = reload_failures
        self.events: list[str] = []

    def validate(self) -> CaddyRunResult:
        self.events.append("validate")
        if self._validate_failures > 0:
            self._validate_failures -= 1
            return CaddyRunResult(ok=False, reason="validate_failed")
        return CaddyRunResult(ok=True)

    def active(self) -> bool:
        self.events.append("active")
        return self._active

    def reload(self) -> CaddyRunResult:
        self.events.append("reload")
        if self._reload_failures > 0:
            self._reload_failures -= 1
            return CaddyRunResult(ok=False, reason="reload_failed")
        return CaddyRunResult(ok=True)

    def sequence(self) -> list[str]:
        """去掉 active 探测后的严格调用序列（validate/reload 相对顺序可判定）。"""
        return [event for event in self.events if event != "active"]

    def reload_count(self) -> int:
        return self.events.count("reload")


class Env:
    """真实 SQLite + 真实 users.caddy 文件 + fake runner 的组合测试环境。"""

    def __init__(self, root: str, *, active: bool = True,
                 validate_failures: int = 0, reload_failures: int = 0) -> None:
        root = os.path.realpath(root)
        caddy_dir = os.path.join(root, "etc", "caddy")
        os.makedirs(caddy_dir, exist_ok=True)
        self.snippet_path = os.path.join(caddy_dir, "users.caddy")
        self.db = SQLiteDatabase(os.path.join(root, "db.sqlite3"))
        self.db.migrate()
        self.users = SQLiteUserTransaction(self.db)
        self.store = CaddyUsersStore(self.snippet_path)
        self.caddy = FakeCaddy(
            active=active,
            validate_failures=validate_failures,
            reload_failures=reload_failures,
        )
        self.service = UserManagementService(self.users, self.store, self.caddy)

    def file_bytes(self) -> bytes:
        with open(self.snippet_path, "rb") as handle:
            return handle.read()

    def accounts(self) -> list:
        return list(SQLiteUserRepository(self.db).list())

    def file_rows(self):
        return parse_snippet_bytes(self.file_bytes())


@pytest.fixture
def env_factory():
    def make(root, **kwargs) -> Env:
        return Env(str(root), **kwargs)

    return make


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------


def test_add_active_validate_then_reload_then_commit(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    result = env.service.add(
        "alice", role="editor", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    assert result.action == "add"
    assert result.username == "alice"
    assert result.state == UserChangeState.APPLIED
    assert result.changed is True
    assert result.snippet_updated is True
    assert result.reloaded is True
    assert result.consistent is True
    # 严格顺序：validate 先于 reload；无 reload 先于 validate。
    assert env.caddy.sequence() == ["validate", "reload"]
    # 两侧已提交：DB 行 + snippet 行
    (account,) = env.accounts()
    assert account.username == "alice"
    assert account.role is Role.EDITOR
    assert env.file_rows() == (parse_snippet_bytes(
        b"alice " + HASH_A.encode() + b"\n"
    ))
    assert result.snippet_sha256 == env.store.snapshot().sha256
    assert env.service.check_consistency().consistent is True


def test_add_inactive_returns_pending_apply_without_reload(
    env_factory, tmp_path
) -> None:
    env = env_factory(tmp_path, active=False)
    result = env.service.add(
        "alice", role="admin", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    assert result.state == UserChangeState.PENDING_APPLY
    assert result.reloaded is False
    assert result.snippet_updated is True
    assert result.consistent is True
    assert env.caddy.sequence() == ["validate"]  # 只 validate，不 reload
    # 已提交（DB + 文件两侧一致，待 deploy apply 加载）。
    assert len(env.accounts()) == 1
    assert len(env.file_rows()) == 1


def test_update_role_only_does_not_touch_snippet(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    env.caddy.events.clear()
    before_bytes = env.file_bytes()
    result = env.service.update(
        "alice", role="admin", updated_at=_at(1), updated_by="admin"
    )
    assert result.state == UserChangeState.APPLIED
    assert result.snippet_updated is False
    assert result.reloaded is False
    assert env.caddy.sequence() == []  # snippet 未变 → 不调 validate/reload
    assert env.file_bytes() == before_bytes  # users.caddy 字节不变
    (account,) = env.accounts()
    assert account.role is Role.ADMIN  # DB 变更即时生效（resolver 现读）


def test_update_hash_rewrites_snippet_row_and_reloads(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    env.service.add(
        "bob", role="editor", hash=HASH_B, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    env.caddy.events.clear()
    result = env.service.update(
        "alice", hash=HASH_B, updated_at=_at(2), updated_by="admin"
    )
    assert result.state == UserChangeState.APPLIED
    assert result.snippet_updated is True
    assert result.reloaded is True
    assert env.caddy.sequence() == ["validate", "reload"]
    rows = {row.username: row.hash for row in env.file_rows()}
    assert rows["alice"] == HASH_B  # 只换 alice 的 hash
    assert rows["bob"] == HASH_B
    (alice,) = [a for a in env.accounts() if a.username == "alice"]
    assert alice.role is Role.VIEWER  # DB 身份字段未变
    assert env.service.check_consistency().consistent is True


def test_disable_only_updates_sqlite_and_keeps_snippet_row(
    env_factory, tmp_path
) -> None:
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    env.caddy.events.clear()
    before_bytes = env.file_bytes()
    result = env.service.disable("alice", updated_at=_at(1), updated_by="admin")
    assert result.state == UserChangeState.APPLIED
    assert result.snippet_updated is False
    assert result.reloaded is False
    assert env.caddy.sequence() == []
    assert env.file_bytes() == before_bytes  # **不删除 snippet 行**
    assert len(env.file_rows()) == 1  # 行仍在（Basic Auth 凭据保留）
    (account,) = env.accounts()
    assert account.enabled is False
    assert env.service.check_consistency().consistent is True


# ---------------------------------------------------------------------------
# 幂等与稳定错误
# ---------------------------------------------------------------------------


def test_idempotent_update_is_noop(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    env.caddy.events.clear()
    before = env.file_bytes()
    stored = env.accounts()[0]
    result = env.service.update(
        "alice", role="viewer", enabled=True, updated_at=_at(99),
        updated_by="admin",
    )
    assert result.state == UserChangeState.NOOP
    assert result.changed is False
    assert result.snippet_updated is False
    assert env.caddy.sequence() == []
    assert env.file_bytes() == before
    after = env.accounts()[0]
    assert after.updated_at == stored.updated_at  # 元数据未推进


def test_disable_already_disabled_is_noop(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", enabled=False, hash=HASH_A,
        created_at=_at(0), created_by="bootstrap",
        updated_at=_at(0), updated_by="bootstrap",
    )
    env.caddy.events.clear()
    result = env.service.disable("alice", updated_at=_at(9), updated_by="admin")
    assert result.state == UserChangeState.NOOP
    assert env.caddy.sequence() == []
    assert env.accounts()[0].updated_at == _at(0)


def test_duplicate_add_conflict_without_any_side_effects(
    env_factory, tmp_path
) -> None:
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    env.caddy.events.clear()
    before_bytes = env.file_bytes()
    with pytest.raises(ConflictError) as err:
        env.service.add(
            "alice", role="admin", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_already_exists"
    assert env.caddy.sequence() == []  # 未触碰 Caddy
    assert env.file_bytes() == before_bytes  # 未触碰 snippet
    assert len(env.accounts()) == 1
    assert env.accounts()[0].role is Role.VIEWER  # DB 未变
    assert env.service.check_consistency().consistent is True


def test_concurrent_duplicate_add_across_instances(env_factory, tmp_path) -> None:
    """双服务实例同 DB：恰好一个成功，另一个稳定 ConflictError。"""
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    # 第二个实例指向同一 DB 文件与同一 users.caddy。
    users2 = SQLiteUserTransaction(env.db)
    store2 = CaddyUsersStore(env.snippet_path)
    caddy2 = FakeCaddy(active=True)
    service2 = UserManagementService(users2, store2, caddy2)
    with pytest.raises(ConflictError) as err:
        service2.add(
            "alice", role="admin", hash=HASH_B, created_at=_at(2),
            created_by="bootstrap", updated_at=_at(2), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_already_exists"
    assert len(env.accounts()) == 1
    assert env.accounts()[0].role is Role.VIEWER


def test_update_missing_user_not_found(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path)
    with pytest.raises(NotFoundError) as err:
        env.service.update("ghost", role="admin", updated_at=_at(1),
                           updated_by="admin")
    assert err.value.details["reason"] == "user_not_found"
    with pytest.raises(NotFoundError):
        env.service.disable("ghost", updated_at=_at(1), updated_by="admin")
    assert env.caddy.sequence() == []


def test_invalid_inputs_rejected_before_any_change(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    with pytest.raises(InvalidArgumentError):
        env.service.add(
            "bad@name", role="admin", hash=HASH_A, created_at=_at(0),
            created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
        )
    with pytest.raises(InvalidArgumentError) as err:
        env.service.add(
            "carol", role="admin", hash="plaintext-no-prefix",
            created_at=_at(0), created_by="bootstrap",
            updated_at=_at(0), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "invalid_hash_token"
    with pytest.raises(InvalidArgumentError) as err:
        env.service.update("carol", updated_at=_at(1), updated_by="admin")
    assert err.value.details["reason"] == "missing_change"
    assert env.caddy.sequence() == []
    assert env.accounts() == []
    assert env.store.snapshot().present is False


# ---------------------------------------------------------------------------
# 故障点反例：validate / reload / 文件替换 / DB commit
# ---------------------------------------------------------------------------


def test_validate_failure_compensates_cleanly(env_factory, tmp_path) -> None:
    """validate 失败（一次性注入）：恢复旧态、回滚 DB、不 reload、不伪称成功。"""
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    old_snap = env.store.snapshot()
    env.caddy.events.clear()
    env.caddy._validate_failures = 1  # 下一次 validate 失败
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "bob", role="editor", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_validate_failed"
    assert err.value.details["compensation"] == "ok"
    assert env.caddy.reload_count() == 0  # reload 从未发生
    # 旧 snippet 字节级还原 + DB 回滚（真实 rollback，非 DELETE）
    assert env.store.snapshot().sha256 == old_snap.sha256
    assert [a.username for a in env.accounts()] == ["alice"]
    # 两侧一致；无 pending_apply、无伪称成功
    assert env.service.check_consistency().consistent is True
    # 幂等重跑收敛：故障已过，重试成功
    env.service.add(
        "bob", role="editor", hash=HASH_B, created_at=_at(1),
        created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
    )
    assert len(env.accounts()) == 2


def test_reload_failure_compensates_cleanly(env_factory, tmp_path) -> None:
    """reload 失败（active）：补偿恢复旧 snippet + 回滚 DB + 复验 validate。"""
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    old_snap = env.store.snapshot()
    env.caddy.events.clear()
    env.caddy._reload_failures = 1
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "bob", role="editor", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_reload_failed"
    assert err.value.details["compensation"] == "ok"
    # validate 先于 reload；reload 只尝试一次（失败）；随后复验 validate。
    assert env.caddy.sequence() == ["validate", "reload", "validate"]
    assert env.store.snapshot().sha256 == old_snap.sha256
    assert [a.username for a in env.accounts()] == ["alice"]
    assert env.service.check_consistency().consistent is True


def test_file_write_failure_compensates_cleanly(env_factory, tmp_path,
                                                monkeypatch) -> None:
    """文件替换失败（注入 store.write_rows 一次性失败）：旧文件完好 + DB 回滚。"""
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    old_bytes = env.file_bytes()
    real_write = env.store.write_rows
    state = {"left": 1}
    env.caddy.events.clear()

    def flaky_write(rows):
        if state["left"] > 0:
            state["left"] -= 1
            raise ConfigurationError(
                "injected write failure",
                details={"reason": "user_snippet_io"},
            )
        return real_write(rows)

    monkeypatch.setattr(env.store, "write_rows", flaky_write)
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "bob", role="editor", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_file_write_failed"
    assert err.value.details["compensation"] == "ok"
    # 写入失败 → 从未 validate 候选；补偿只对恢复后的旧组合复验一次。
    assert env.caddy.sequence() == ["validate"]
    assert env.caddy.reload_count() == 0
    assert env.file_bytes() == old_bytes  # 旧文件保持完整
    assert [a.username for a in env.accounts()] == ["alice"]
    assert env.service.check_consistency().consistent is True


def test_commit_failure_compensates_and_reloads_old_config(
    env_factory, tmp_path, monkeypatch
) -> None:
    """DB commit 失败（active、reload 已成功）：恢复旧 snippet 并 reload 回旧配置。"""
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    old_snap = env.store.snapshot()
    real_commit = ut_module._execute_commit
    state = {"left": 1}

    def flaky_commit(conn):
        if state["left"] > 0:
            state["left"] -= 1
            raise sqlite3.OperationalError("injected commit failure")
        return real_commit(conn)

    monkeypatch.setattr(ut_module, "_execute_commit", flaky_commit)
    env.caddy.events.clear()
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "bob", role="editor", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_commit_failed"
    assert err.value.details["compensation"] == "ok"
    # validate → reload(新) → 补偿：复验 validate(旧) → reload(旧)
    assert env.caddy.sequence() == ["validate", "reload", "validate", "reload"]
    assert env.store.snapshot().sha256 == old_snap.sha256  # 旧 snippet 还原
    assert [a.username for a in env.accounts()] == ["alice"]  # DB 回滚
    assert env.service.check_consistency().consistent is True
    # 故障已过：幂等重跑成功收敛。
    result = env.service.add(
        "bob", role="editor", hash=HASH_B, created_at=_at(1),
        created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
    )
    assert result.state == UserChangeState.APPLIED
    assert len(env.accounts()) == 2


def test_commit_failure_inactive_no_reload_back(env_factory, tmp_path,
                                                monkeypatch) -> None:
    """DB commit 失败（inactive，从未 reload）：只还原 snippet + 回滚，无 reload。"""
    env = env_factory(tmp_path, active=False)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    old_snap = env.store.snapshot()
    real_commit = ut_module._execute_commit
    state = {"left": 1}

    def flaky_commit(conn):
        if state["left"] > 0:
            state["left"] -= 1
            raise sqlite3.OperationalError("injected commit failure")
        return real_commit(conn)

    monkeypatch.setattr(ut_module, "_execute_commit", flaky_commit)
    env.caddy.events.clear()
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "bob", role="editor", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_commit_failed"
    assert err.value.details["compensation"] == "ok"
    assert env.caddy.sequence() == ["validate", "validate"]  # 尝试 + 复验；无 reload
    assert env.caddy.reload_count() == 0
    assert env.store.snapshot().sha256 == old_snap.sha256
    assert [a.username for a in env.accounts()] == ["alice"]
    assert env.service.check_consistency().consistent is True


# ---------------------------------------------------------------------------
# 补偿失败 → doctor 一致性 + fail-closed
# ---------------------------------------------------------------------------


def test_restore_failure_reports_compensation_failed_and_blocks_writes(
    env_factory, tmp_path, monkeypatch
) -> None:
    """补偿恢复本身失败：稳定 user_compensation_failed + 一致性不一致 + fail-closed。"""
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    old_bytes = env.file_bytes()
    real_restore = env.store.restore
    state = {"left": 1}

    def flaky_restore(snapshot):
        if state["left"] > 0:
            state["left"] -= 1
            raise ConfigurationError(
                "injected restore failure",
                details={"reason": "user_snippet_io"},
            )
        return real_restore(snapshot)

    monkeypatch.setattr(env.store, "restore", flaky_restore)
    env.caddy._validate_failures = 1
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "bob", role="editor", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_compensation_failed"
    assert err.value.details["compensation"] == "failed"
    assert err.value.details["snippet_restored"] is False
    # DB 已回滚（旧态）而 snippet 停留在候选新态 → doctor 判定不一致。
    assert [a.username for a in env.accounts()] == ["alice"]
    assert env.file_bytes() != old_bytes
    verdict = env.service.check_consistency()
    assert verdict.consistent is False
    assert "bob" in verdict.snippet_rows_missing_db
    # 此后写入口前一致性自检 fail-closed。
    with pytest.raises(ConfigurationError) as blocked:
        env.service.add(
            "carol", role="editor", hash=HASH_A, created_at=_at(2),
            created_by="bootstrap", updated_at=_at(2), updated_by="bootstrap",
        )
    assert blocked.value.details["reason"] == "users_inconsistent"
    # 人工修复（把 snippet 恢复到与 DB 一致）后恢复可用。
    env.store.write_rows(parse_snippet_bytes(old_bytes))
    assert env.service.check_consistency().consistent is True
    result = env.service.add(
        "carol", role="editor", hash=HASH_A, created_at=_at(2),
        created_by="bootstrap", updated_at=_at(2), updated_by="bootstrap",
    )
    assert result.state == UserChangeState.APPLIED


def test_persistent_validate_breakage_reports_compensation_failed(
    env_factory, tmp_path
) -> None:
    """环境级 validate 持续失败（旧文件存在 → 恢复组合复验失败）：补偿失败。"""
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    old_snap = env.store.snapshot()
    env.caddy.events.clear()
    env.caddy._validate_failures = 10  # validate 持续失败（环境级故障）
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "bob", role="editor", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "user_compensation_failed"
    assert err.value.details["compensation"] == "failed"
    assert err.value.details["revalidate_ok"] is False
    # 候选 validate 失败一次 + 恢复后复验失败一次；从未 reload。
    assert env.caddy.sequence() == ["validate", "validate"]
    assert env.caddy.reload_count() == 0
    # 旧 snippet 已还原、DB 已回滚 → 两侧一致，但环境故障使补偿无法完整确认。
    assert env.store.snapshot().sha256 == old_snap.sha256
    assert [a.username for a in env.accounts()] == ["alice"]
    assert env.service.check_consistency().consistent is True


# ---------------------------------------------------------------------------
# 一致性自检 / doctor 判定 / 脱敏
# ---------------------------------------------------------------------------


def test_pre_existing_inconsistency_blocks_writes(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    # 手工造一个“DB 无账号但 snippet 有行”的半配置（0640，绕过宽权限检查）。
    with open(env.snippet_path, "wb") as handle:
        handle.write(b"ghost " + HASH_A.encode() + b"\n")
    os.chmod(env.snippet_path, 0o640)
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "alice", role="viewer", hash=HASH_A, created_at=_at(0),
            created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "users_inconsistent"
    assert env.caddy.sequence() == []
    assert env.accounts() == []  # 零写入
    # doctor 机器判定
    verdict = env.service.check_consistency()
    assert verdict.consistent is False
    assert verdict.snippet_rows_missing_db == ("ghost",)


def test_unreadable_snippet_file_blocks_writes(env_factory, tmp_path) -> None:
    """snippet 不可读（宽权限）时写入口同样 fail-closed（users_inconsistent）。"""
    env = env_factory(tmp_path, active=True)
    with open(env.snippet_path, "wb") as handle:
        handle.write(b"ghost " + HASH_A.encode() + b"\n")
    os.chmod(env.snippet_path, 0o644)  # 宽权限 → 读取 fail-closed
    with pytest.raises(ConfigurationError) as err:
        env.service.add(
            "alice", role="viewer", hash=HASH_A, created_at=_at(0),
            created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
        )
    assert err.value.details["reason"] == "users_inconsistent"
    consistency = err.value.details["consistency"]
    assert consistency["snippet_unreadable"] is True
    assert env.accounts() == []


def test_check_consistency_detects_missing_snippet_and_unreadable_file(
    env_factory, tmp_path
) -> None:
    env = env_factory(tmp_path)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    # DB 有账号但 snippet 缺失
    os.unlink(env.snippet_path)
    verdict = env.service.check_consistency()
    assert verdict.consistent is False
    assert verdict.db_accounts_missing_snippet == ("alice",)
    assert verdict.snippet_unreadable is False
    # 宽权限 → 不可读（fail-closed 不静默按一致处理）
    with open(env.snippet_path, "wb") as handle:
        handle.write(b"alice " + HASH_A.encode() + b"\n")
    os.chmod(env.snippet_path, 0o644)
    verdict = env.service.check_consistency()
    assert verdict.consistent is False
    assert verdict.snippet_unreadable is True
    # 空 DB + 缺失文件 → 一致（全新系统初始态）
    fresh = env_factory(os.path.join(str(tmp_path), "fresh"), active=True)
    assert fresh.service.check_consistency().consistent is True


def test_hash_never_reaches_sqlite(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    with open(env.db.path, "rb") as handle:
        db_bytes = handle.read()
    assert HASH_A.encode() not in db_bytes  # hash 不写 SQLite
    assert env.file_bytes().count(HASH_A.encode()) == 1  # 只出现在 users.caddy


def test_public_outputs_never_leak_hash_password_or_path(
    env_factory, tmp_path
) -> None:
    env = env_factory(tmp_path, active=True)
    result = env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    public = result.to_public()
    assert HASH_A not in repr(public)
    assert HASH_A not in str(result)
    assert HASH_A not in repr(result)
    assert env.snippet_path not in str(result)
    # 失败路径同样脱敏
    env.caddy._validate_failures = 10
    try:
        env.service.add(
            "bob", role="editor", hash=HASH_B, created_at=_at(1),
            created_by="bootstrap", updated_at=_at(1), updated_by="bootstrap",
        )
    except ConfigurationError as exc:
        text = f"{exc} | {repr(exc)} | {exc.details}"
        assert HASH_A not in text
        assert HASH_B not in text
        assert env.snippet_path not in text
        assert "\n" not in exc.message
    else:
        raise AssertionError("expected failure")


def test_actor_and_time_are_recorded_on_db(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="admin", hash=HASH_A, created_at=_at(0),
        created_by="ops-user", updated_at=_at(5), updated_by="ops-user",
    )
    (account,) = env.accounts()
    assert account.created_by == "ops-user"
    assert account.updated_at == _at(5)
    assert account.created_at == _at(0)


def test_rollback_never_uses_delete_compensation(env_factory, tmp_path) -> None:
    """DB 层删除被 trigger 禁止：补偿路径只能是真实 rollback。"""
    env = env_factory(tmp_path, active=True)
    env.service.add(
        "alice", role="viewer", hash=HASH_A, created_at=_at(0),
        created_by="bootstrap", updated_at=_at(0), updated_by="bootstrap",
    )
    conn = sqlite3.connect(env.db.path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM users")
    finally:
        conn.close()
    assert len(env.accounts()) == 1
