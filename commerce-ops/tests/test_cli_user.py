"""user add/update/disable CLI 子树定向测试（test_cli_user，S7-01a6b）。

覆盖（真实 tmp_path SQLite + 真实 users.caddy 文件 + fake Caddy runner/hash/
授权/prompt；**不调用真实 caddy/systemctl**、不修改 main.py/正式配置）：

- 参数合同：add 必填 role + 口令来源（--password-file/--prompt 互斥）；update
  支持 role/--enabled/--disabled/口令；disable 只接受 username；非法 role/未知
  动作/缺参 → 用法错误（退出 2）。
- 叶子到 Application 的参数透传与状态透出：成功 → stdout 单行 canonical JSON
  （state applied / **pending_apply**（inactive 不 reload）/ noop）；actor 默认
  取已授权 OS 主身份、``--actor`` 可覆盖；DB 与 users.caddy 两侧副作用与既有
  service 语义一致（disable 保留 snippet 行等）。
- 口令纪律：明文只来自 prompt 或 ``--password-file``（拒绝符号链接（含祖先）/
  非普通文件/宽权限/超限/多行/非 UTF-8/空）；明文与 hash 绝不进入 stdout/stderr/
  异常；hash 只经注入 hash provider，CLI 不实现散列。
- 授权：显式 OS 用户/root 检查在每个叶子最先执行，未授权 fail-closed
  （``os_user_not_authorized`` → 退出 3），且不触碰 hasher/service。
- 错误映射：配置类 3 / 运行态 1 / 用法 2；受控错误只输出安全 message。
- registrar 接线：``user_command`` 返回的冻结 ``Command`` 可直接注册进 main
  Registrar 并经 ``main`` 正常分派。

本文件只用 tmp_path 与标准库；不读取或写入任何正式 data root / workspace /
state / secrets / 日志。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.application.system.user_management import (
    CaddyRunResult,
    UserChangeState,
    UserManagementService,
)
from commerce_ops.cli.user import (
    UserCommandContext,
    interactive_password,
    read_password_file,
    run,
    user_command,
)
from commerce_ops.infrastructure.caddy import CaddyUsersStore, parse_snippet_bytes
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteUserRepository,
    SQLiteUserTransaction,
)

HASH_A = "$2a$10$abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123"
HASH_B = "$2b$12$0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUV"
SECRET = "correct horse battery staple"
ROOT = "root"


class FakeCaddy:
    """注入的 Caddy 生命周期 fake：记录调用顺序；可注入 inactive。"""

    def __init__(self, *, active: bool = True) -> None:
        self._active = active
        self.events: list[str] = []

    def validate(self) -> CaddyRunResult:
        self.events.append("validate")
        return CaddyRunResult(ok=True)

    def active(self) -> bool:
        self.events.append("active")
        return self._active

    def reload(self) -> CaddyRunResult:
        self.events.append("reload")
        return CaddyRunResult(ok=True)

    def sequence(self) -> list[str]:
        return [event for event in self.events if event != "active"]


class FakeHasher:
    """注入的 hash provider：记录明文（测试内存）；返回固定受限 hash。"""

    def __init__(self, token: str = HASH_A) -> None:
        self.token = token
        self.plaintexts: list[str] = []

    def hash_password(self, plaintext: object) -> str:
        assert isinstance(plaintext, str)
        self.plaintexts.append(plaintext)
        return self.token


class FakeAuthorization:
    """注入的 OS 用户/root 门禁 fake：默认放行；可注入拒绝。"""

    def __init__(self, *, denied: bool = False) -> None:
        self.denied = denied
        self.checks = 0

    def require_system_operator(self) -> None:
        self.checks += 1
        if self.denied:
            raise ConfigurationError(
                "this operation must be run by an authorized OS user",
                details={"reason": "os_user_not_authorized"},
            )


class Env:
    """真实 SQLite + 真实 users.caddy + fake runner 的组合测试环境。"""

    def __init__(self, root: str, *, active: bool = True) -> None:
        root = os.path.realpath(root)
        caddy_dir = os.path.join(root, "etc", "caddy")
        os.makedirs(caddy_dir, exist_ok=True)
        self.snippet_path = os.path.join(caddy_dir, "users.caddy")
        self.db = SQLiteDatabase(os.path.join(root, "db.sqlite3"))
        self.db.migrate()
        self.transaction = SQLiteUserTransaction(self.db)
        self.store = CaddyUsersStore(self.snippet_path)
        self.caddy = FakeCaddy(active=active)
        self.service = UserManagementService(self.transaction, self.store, self.caddy)

    def file_bytes(self) -> bytes:
        with open(self.snippet_path, "rb") as handle:
            return handle.read()

    def accounts(self) -> list:
        return list(SQLiteUserRepository(self.db).list())

    def file_rows(self):
        return parse_snippet_bytes(self.file_bytes())


def make_context(
    env: Env,
    *,
    hasher: FakeHasher | None = None,
    authorization: FakeAuthorization | None = None,
    actor: str = ROOT,
    prompt=None,
) -> UserCommandContext:
    return UserCommandContext(
        service=env.service,
        hasher=hasher if hasher is not None else FakeHasher(),
        authorization=authorization if authorization is not None else FakeAuthorization(),
        actor=lambda: actor,
        prompt=prompt if prompt is not None else interactive_password,
    )


@pytest.fixture
def env_factory():
    def make(root, **kwargs) -> Env:
        return Env(str(root), **kwargs)

    return make


def _write_password_file(root: str, content: bytes, *, mode: int = 0o600) -> str:
    path = os.path.join(os.path.realpath(root), "pw.bin")
    with open(path, "wb") as handle:
        handle.write(content)
    os.chmod(path, mode)
    return path


def _stdout_json(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip())


# ---------------------------------------------------------------------------
# 解析 / 用法（退出 2 或 0）
# ---------------------------------------------------------------------------


def test_no_action_prints_help_and_exits_zero(env_factory, tmp_path, capsys) -> None:
    env = env_factory(tmp_path)
    assert run([], context=make_context(env)) == 0
    assert "user" in capsys.readouterr().out


def test_add_requires_role_and_password_source(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path)
    ctx = make_context(env)
    assert run(["add", "alice"], context=ctx) == 2  # 缺 role 与口令来源
    assert run(["add", "alice", "--role", "editor"], context=ctx) == 2  # 缺口令
    assert run(["add", "alice", "--prompt"], context=ctx) == 2  # 缺 role
    assert run(["add", "alice", "--role", "superuser", "--prompt"],
               context=ctx) == 2  # 非法 role


def test_add_password_file_and_prompt_are_mutually_exclusive(
    env_factory, tmp_path
) -> None:
    env = env_factory(tmp_path)
    ctx = make_context(env)
    code = run(
        ["add", "alice", "--role", "editor",
         "--password-file", _write_password_file(tmp_path, b"pw\n"),
         "--prompt"],
        context=ctx,
    )
    assert code == 2


def test_unknown_action_is_usage_error(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path)
    assert run(["rename", "alice"], context=make_context(env)) == 2


# ---------------------------------------------------------------------------
# add 成功路径（applied / pending_apply / disabled / actor）
# ---------------------------------------------------------------------------


def test_add_applied_with_password_file(env_factory, tmp_path, capsys) -> None:
    env = env_factory(tmp_path, active=True)
    pw = _write_password_file(tmp_path, (SECRET + "\n").encode())
    code = run(
        ["add", "alice", "--role", "editor", "--password-file", pw,
         "--actor", "ops-lead"],
        context=make_context(env),
    )
    assert code == 0
    payload = _stdout_json(capsys)
    assert payload["action"] == "add"
    assert payload["username"] == "alice"
    assert payload["state"] == UserChangeState.APPLIED
    assert payload["changed"] is True
    assert payload["snippet_updated"] is True
    assert payload["reloaded"] is True
    assert payload["consistent"] is True
    # 两侧已提交；actor 与 hash 落地正确
    (account,) = env.accounts()
    assert account.username == "alice"
    assert account.role is Role.EDITOR
    assert account.updated_by == "ops-lead"
    assert account.created_by == "ops-lead"
    rows = env.file_rows()
    assert rows[0].username == "alice"
    assert rows[0].hash == HASH_A
    # DB 不保存 hash；hash 只出现在 users.caddy
    with open(env.db.path, "rb") as handle:
        assert HASH_A.encode() not in handle.read()
    assert env.file_bytes().count(HASH_A.encode()) == 1
    # 明文/hash 绝不进入 stdout/stderr
    captured = capsys.readouterr()
    assert SECRET not in captured.out
    assert HASH_A not in captured.out
    assert SECRET not in captured.err
    assert env.caddy.sequence() == ["validate", "reload"]


def test_add_inactive_returns_pending_apply_without_reload(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path, active=False)
    pw = _write_password_file(tmp_path, b"pw-123\n")
    code = run(
        ["add", "bob", "--role", "admin", "--password-file", pw],
        context=make_context(env),
    )
    assert code == 0
    payload = _stdout_json(capsys)
    assert payload["state"] == UserChangeState.PENDING_APPLY
    assert payload["reloaded"] is False
    assert payload["snippet_updated"] is True
    assert env.caddy.sequence() == ["validate"]  # 只 validate，不 reload
    assert len(env.accounts()) == 1


def test_add_disabled_creates_inactive_account(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path)
    pw = _write_password_file(tmp_path, b"pw-456\n")
    code = run(
        ["add", "carol", "--role", "viewer", "--disabled", "--password-file", pw],
        context=make_context(env),
    )
    assert code == 0
    (account,) = env.accounts()
    assert account.enabled is False
    assert len(env.file_rows()) == 1  # snippet 行仍写入


def test_add_via_prompt_uses_injected_prompt_and_hasher(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path, active=True)
    hasher = FakeHasher(token=HASH_B)
    prompt_log: list[str] = []

    def prompt(account: str) -> str:
        prompt_log.append(account)
        return SECRET

    ctx = make_context(env, hasher=hasher, prompt=prompt)
    code = run(["add", "dave", "--role", "editor", "--prompt"], context=ctx)
    assert code == 0
    assert prompt_log == ["dave"]
    assert hasher.plaintexts == [SECRET]
    payload = _stdout_json(capsys)
    assert payload["username"] == "dave"
    (row,) = env.file_rows()
    assert row.hash == HASH_B
    captured = capsys.readouterr()
    assert SECRET not in captured.out and SECRET not in captured.err
    assert HASH_B not in captured.out


# ---------------------------------------------------------------------------
# update / disable
# ---------------------------------------------------------------------------


def test_update_role_only_never_touches_snippet(env_factory, tmp_path, capsys) -> None:
    env = env_factory(tmp_path, active=True)
    ctx = make_context(env)
    assert run(
        ["add", "alice", "--role", "viewer",
         "--password-file", _write_password_file(tmp_path, b"pw-a\n")],
        context=ctx,
    ) == 0
    capsys.readouterr()
    before = env.file_bytes()
    env.caddy.events.clear()
    code = run(["update", "alice", "--role", "publisher"], context=ctx)
    assert code == 0
    payload = _stdout_json(capsys)
    assert payload["action"] == "update"
    assert payload["state"] == UserChangeState.APPLIED
    assert payload["snippet_updated"] is False
    assert payload["reloaded"] is False
    assert env.file_bytes() == before  # users.caddy 未触碰
    assert env.caddy.sequence() == []
    (account,) = env.accounts()
    assert account.role is Role.PUBLISHER
    assert account.updated_by == ROOT  # 默认 actor 取已授权 OS 主身份


def test_update_password_rewrites_snippet_row(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path, active=True)
    assert run(
        ["add", "alice", "--role", "editor",
         "--password-file", _write_password_file(tmp_path, b"pw-old\n")],
        context=make_context(env),  # 默认 hasher → HASH_A
    ) == 0
    env.caddy.events.clear()
    pw = _write_password_file(tmp_path, (SECRET + "\n").encode())
    ctx = make_context(env, hasher=FakeHasher(token=HASH_B))
    code = run(
        ["update", "alice", "--password-file", pw, "--actor", "ops"],
        context=ctx,
    )
    assert code == 0
    (row,) = env.file_rows()
    assert row.hash == HASH_B
    assert env.caddy.sequence() == ["validate", "reload"]
    (account,) = env.accounts()
    assert account.role is Role.EDITOR  # 身份字段未变
    # 只换 hash：DB 无写入 → 审计元数据不推进（hash 只存在于 users.caddy）。
    assert account.updated_by == "root"


def test_update_enabled_reactivates_disabled_account(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path, active=True)
    ctx = make_context(env)
    assert run(
        ["add", "alice", "--role", "viewer", "--disabled",
         "--password-file", _write_password_file(tmp_path, b"pw-a\n")],
        context=ctx,
    ) == 0
    capsys.readouterr()
    env.caddy.events.clear()
    assert run(["update", "alice", "--enabled"], context=ctx) == 0
    (account,) = env.accounts()
    assert account.enabled is True
    payload = _stdout_json(capsys)
    assert payload["snippet_updated"] is False  # 启用只改 DB，不碰 snippet
    assert env.caddy.sequence() == []


def test_update_without_any_change_is_application_error(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path)
    ctx = make_context(env)
    assert run(["update", "ghost"], context=ctx) == 1  # missing_change
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert captured.err.strip()  # 稳定 message 已输出


def test_disable_keeps_snippet_row_and_disables_db(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path, active=True)
    ctx = make_context(env)
    assert run(
        ["add", "alice", "--role", "viewer",
         "--password-file", _write_password_file(tmp_path, b"pw-a\n")],
        context=ctx,
    ) == 0
    capsys.readouterr()
    before = env.file_bytes()
    env.caddy.events.clear()
    code = run(["disable", "alice", "--actor", "ops"], context=ctx)
    assert code == 0
    payload = _stdout_json(capsys)
    assert payload["action"] == "disable"
    assert payload["state"] == UserChangeState.APPLIED
    assert payload["snippet_updated"] is False
    assert env.file_bytes() == before  # snippet 行保留
    assert len(env.file_rows()) == 1
    (account,) = env.accounts()
    assert account.enabled is False
    assert account.updated_by == "ops"
    assert env.caddy.sequence() == []  # 未触碰 Caddy


def test_disable_unknown_user_maps_to_error_1(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path)
    code = run(["disable", "ghost"], context=make_context(env))
    assert code == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# 口令文件安全边界（read_password_file / CLI 层）
# ---------------------------------------------------------------------------


def test_password_file_rejects_symlink(tmp_path) -> None:
    real = _write_password_file(tmp_path, b"pw\n")
    link = os.path.join(os.path.realpath(tmp_path), "pw-link")
    os.symlink(real, link)
    with pytest.raises(ConfigurationError) as err:
        read_password_file(link)
    assert err.value.details["reason"] == "password_file_symlink"
    # 符号链接祖先同样拒绝（realpath != normpath）
    link_dir = os.path.join(os.path.realpath(tmp_path), "link-dir")
    os.symlink(os.path.realpath(tmp_path), link_dir)
    nested = os.path.join(link_dir, "pw.bin")
    with open(nested, "rb") as handle:
        assert handle.read() == b"pw\n"
    with pytest.raises(ConfigurationError) as err:
        read_password_file(nested)
    assert err.value.details["reason"] == "password_file_symlink"


def test_password_file_rejects_wide_permissions(tmp_path) -> None:
    for mode in (0o644, 0o664, 0o666, 0o600 | 0o040):
        path = _write_password_file(tmp_path, b"pw\n", mode=mode)
        with pytest.raises(ConfigurationError) as err:
            read_password_file(path)
        assert err.value.details["reason"] == "password_file_wide_permissions"
    # 0600 放行；读取单行并去掉尾部换行
    good = _write_password_file(tmp_path, b"pw\xe4\xb8\xad\n", mode=0o600)
    assert read_password_file(good) == "pw中"


def test_password_file_rejects_empty_multiline_and_non_utf8(tmp_path) -> None:
    with pytest.raises(ConfigurationError) as err:
        read_password_file(_write_password_file(tmp_path, b""))
    assert err.value.details["reason"] == "password_file_empty"
    with pytest.raises(ConfigurationError) as err:
        read_password_file(_write_password_file(tmp_path, b"pw\npw2\n"))
    assert err.value.details["reason"] == "password_file_multiline"
    with pytest.raises(ConfigurationError) as err:
        read_password_file(_write_password_file(tmp_path, b"pw\xff\n"))
    assert err.value.details["reason"] == "password_file_encoding"
    with pytest.raises(ConfigurationError) as err:
        read_password_file(_write_password_file(tmp_path, b"a" * 5000 + b"\n"))
    assert err.value.details["reason"] == "password_file_too_large"


def test_password_file_rejects_non_regular_and_relative_paths(tmp_path) -> None:
    directory = os.path.join(os.path.realpath(tmp_path), "adir")
    os.makedirs(directory)
    with pytest.raises(ConfigurationError) as err:
        read_password_file(directory)
    assert err.value.details["reason"] == "password_file_not_regular"
    with pytest.raises(ConfigurationError) as err:
        read_password_file("relative/pw.txt")
    assert err.value.details["reason"] == "password_file_required"
    # 错误绝不回显路径值
    with pytest.raises(ConfigurationError) as exc:
        read_password_file(os.path.join(os.path.realpath(tmp_path), "missing.bin"))
    assert "missing.bin" not in str(exc.value)


def test_cli_password_file_error_has_safe_surface(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path)
    link_dir = os.path.join(os.path.realpath(tmp_path), "link-dir")
    os.symlink(os.path.realpath(tmp_path), link_dir)
    pw = os.path.join(link_dir, "pw.bin")
    with open(pw, "wb") as handle:
        handle.write(b"pw\n")
    code = run(
        ["add", "alice", "--role", "editor", "--password-file", pw],
        context=make_context(env),
    )
    assert code == 3  # 配置类错误
    captured = capsys.readouterr()
    assert "link-dir" not in captured.err
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# 授权 / 错误映射 / 幂等
# ---------------------------------------------------------------------------


def test_authorization_denied_blocks_before_hasher_and_service(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path)
    authorization = FakeAuthorization(denied=True)
    hasher = FakeHasher()
    pw = _write_password_file(tmp_path, b"pw\n")
    code = run(
        ["add", "alice", "--role", "editor", "--password-file", pw],
        context=make_context(env, hasher=hasher, authorization=authorization),
    )
    assert code == 3
    assert authorization.checks == 1
    assert hasher.plaintexts == []  # 未授权不读取/不哈希口令
    assert env.accounts() == []
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "os_user_not_authorized" in captured.err or "authorized" in captured.err


def test_authorization_checked_for_all_leaves(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path)
    authorization = FakeAuthorization()
    ctx = make_context(env, authorization=authorization)
    pw = _write_password_file(tmp_path, b"pw\n")
    assert run(["add", "x1", "--role", "viewer", "--password-file", pw],
               context=ctx) == 0
    assert run(["update", "x1", "--role", "editor"], context=ctx) == 0
    assert run(["disable", "x1"], context=ctx) == 0
    assert authorization.checks == 3


def test_duplicate_add_conflict_no_side_effects(env_factory, tmp_path, capsys) -> None:
    env = env_factory(tmp_path, active=True)
    ctx = make_context(env)
    pw = _write_password_file(tmp_path, b"pw\n")
    assert run(["add", "alice", "--role", "viewer", "--password-file", pw],
               context=ctx) == 0
    capsys.readouterr()
    before = env.file_bytes()
    env.caddy.events.clear()
    code = run(["add", "alice", "--role", "admin", "--password-file", pw],
               context=ctx)
    assert code == 1
    assert env.caddy.events == []
    assert env.file_bytes() == before
    assert len(env.accounts()) == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert HASH_A not in captured.err


def test_update_missing_user_is_not_found_error(env_factory, tmp_path) -> None:
    env = env_factory(tmp_path)
    code = run(["update", "ghost", "--role", "admin"],
               context=make_context(env))
    assert code == 1


def test_idempotent_update_is_noop_state(env_factory, tmp_path, capsys) -> None:
    env = env_factory(tmp_path, active=True)
    ctx = make_context(env)
    pw = _write_password_file(tmp_path, b"pw\n")
    assert run(["add", "alice", "--role", "viewer", "--password-file", pw],
               context=ctx) == 0
    capsys.readouterr()
    code = run(["update", "alice", "--role", "viewer"],
               context=ctx)
    assert code == 0
    payload = _stdout_json(capsys)
    assert payload["state"] == UserChangeState.NOOP
    assert payload["changed"] is False
    (account,) = env.accounts()
    assert account.role is Role.VIEWER


def test_interactive_password_requires_tty(monkeypatch) -> None:
    class _NoTty:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(sys, "stdin", _NoTty())
    with pytest.raises(ConfigurationError) as err:
        interactive_password("alice")
    assert err.value.details["reason"] == "interactive_password_unavailable"


# ---------------------------------------------------------------------------
# registrar 接线（不修改 main.py；Command 可直接注册并分派）
# ---------------------------------------------------------------------------


def test_user_command_returns_wireable_frozen_command(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path, active=True)
    context = make_context(env)
    command = user_command(context)
    assert command.name == "user"
    assert command.help
    # 注册进既有 Registrar 后经 main 正常分派（完整接线面）。
    from commerce_ops.cli import Registrar
    from commerce_ops.cli.main import main as cli_main

    registrar = Registrar()
    registrar.register(command)
    pw = _write_password_file(tmp_path, b"pw-x\n")
    code = cli_main(
        ["user", "add", "alice", "--role", "editor", "--password-file", pw],
        registrar=registrar,
    )
    assert code == 0
    payload = _stdout_json(capsys)
    assert payload["username"] == "alice"
    assert payload["state"] == UserChangeState.APPLIED
    (account,) = env.accounts()
    assert account.role is Role.EDITOR


def test_hash_sha256_and_state_are_deterministic_json(
    env_factory, tmp_path, capsys
) -> None:
    env = env_factory(tmp_path)
    pw = _write_password_file(tmp_path, b"pw\n")
    ctx = make_context(env)
    assert run(["add", "alice", "--role", "editor", "--password-file", pw],
               context=ctx) == 0
    payload = _stdout_json(capsys)
    assert set(payload) == {
        "action",
        "changed",
        "consistent",
        "reloaded",
        "snippet_sha256",
        "snippet_updated",
        "state",
        "username",
    }
    assert payload["snippet_sha256"] == hashlib.sha256(env.file_bytes()).hexdigest()
