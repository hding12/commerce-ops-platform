"""默认生产注册组合测试（S7-01f CLI registration）。

覆盖：默认 ``main()`` 的 Registrar 只注册已实现的
``credential / system / user / deploy / backup / restore / migration / web / worker``
九个顶层叶命令（S7-01v 起含 ``web``、S7-01af 起含 ``worker``）；``system`` 子树
自 S7-05A 起接线唯一 Admin 人工写叶 ``system enable-writes``（证据驱动授权，
只接受受控 final-gate bundle / source-root / reason，**不接受调用方提供的
migration_complete / schema_current 等布尔门禁真值**）；帮助 / 版本零
env / 文件 / 网络副作用；命令上下文
惰性构造（导入、帮助、根帮助不解析 env，只有实际执行叶命令才构造）；
未接线服务 fail-closed（``dependency_unavailable`` → 3，零写运行态）；注入 fake
上下文 / 服务时默认组合可分派且不执行任何生产写、服务管理与正式迁移；显式传入
registrar 的兼容行为保持不变。

纪律：只使用 ``tmp_path`` / ``monkeypatch`` / 内存 fake；不设置或依赖正式数据根；
不触碰 secrets / 正式 state / 网络。子进程用例显式继承运行环境（含
``PYTHONPATH``），不依赖任何安装布局。
"""

from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.cli import Command, DuplicateCommandError, Registrar
from commerce_ops.cli import bootstrap
from commerce_ops.cli import credential as credential_cli
from commerce_ops.cli import migration as migration_cli
from commerce_ops.cli import worker as worker_cli
from commerce_ops.cli.main import (
    DEFAULT_COMMAND_NAMES,
    main,
    register_default_commands,
)
from commerce_ops.cli.user import UserCommandContext

FROZEN_COMMANDS = ("backup", "credential", "deploy", "migration", "restore", "system", "user", "web", "worker")

#: 旧/危险接口的调用方布尔门禁真值参数名（``system enable-writes`` 的证据驱动
#: 授权拒绝这类参数，见 ``application.system.write_authorization``；``schema_current``
#: / ``migration_complete`` 等为 WriteGate 前置事实）。这些 token（及 CLI 连字符
#: 拼写）绝不作为命令或能力暴露于根帮助——出现即代表回归到可被伪造授权的布尔
#: 门禁形态或未授权调试入口。
_FORBIDDEN_BOOL_GATE_TOKENS = (
    "maintenance_complete",
    "migration_complete",
    "schema_current",
    "data_root_verified",
    "write_lock_verified",
    "maintenance-complete",
    "migration-complete",
    "schema-current",
)

_ENV_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_ENV_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"
_ENV_DEPLOY_PREFIX = "COMMERCE_OPS_DEPLOY_PREFIX"

_OCCURRED_AT = "2026-09-08T00:00:00+00:00"


def _strip_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    """删除两个数据根环境变量（直接调用用例的确定性前提）。"""
    monkeypatch.delenv(_ENV_DATA_ROOT, raising=False)
    monkeypatch.delenv(_ENV_SECRETS_ROOT, raising=False)


def _sentinel_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env[_ENV_DATA_ROOT] = str(root / "data")
    env[_ENV_SECRETS_ROOT] = str(root / "secrets")
    return env


# --------------------------------------------------------------------------- #
# 默认注册集合（含 web/worker；system 子树含 S7-05A enable-writes Admin 写叶；
# 顶层无独立 enable-writes 命令）
# --------------------------------------------------------------------------- #


def test_default_command_names_frozen() -> None:
    assert DEFAULT_COMMAND_NAMES == FROZEN_COMMANDS
    assert len(DEFAULT_COMMAND_NAMES) == len(set(DEFAULT_COMMAND_NAMES))


def test_register_default_commands_wires_exactly_frozen_set(
    capsys: pytest.CaptureFixture[str],
) -> None:
    registrar = register_default_commands(Registrar())
    assert [command.name for command in registrar.commands] == list(FROZEN_COMMANDS)
    # S7-01af：worker 进程叶已注册。enable-writes 不是独立顶层命令（顶层只含
    # FROZEN 九叶），而是 S7-05A 已接线的 ``system`` Admin 写叶——作为**允许且
    # 必须存在**的人工授权命令须经 system 子树可达。未授权/危险调试命令则由
    # 顶层命令集与 FROZEN 严格相等排除。
    assert "worker" in [command.name for command in registrar.commands]
    assert "system" in [command.name for command in registrar.commands]
    assert "enable-writes" not in [command.name for command in registrar.commands]
    # 命令面可达：system enable-writes --help 退出 0（叶已注册），零副作用。
    assert main(["system", "enable-writes", "--help"]) == 0
    capsys.readouterr()


def test_default_worker_binds_frozen_worker_command() -> None:
    """默认组合注册 worker 经冻结 ``worker_command()`` 接入：handler 是
    ``worker.dispatch`` 的 partial（worker_factory=None → 真实生产组合工厂），
    configure 为 ``worker.configure``；``worker run --help`` 可达且零副作用。"""
    registrar = register_default_commands(Registrar())
    worker = {command.name: command for command in registrar.commands}["worker"]
    assert worker.name == "worker"
    assert worker.help == worker_cli.HELP
    assert isinstance(worker.handler, functools.partial)
    assert worker.handler.func is worker_cli.dispatch
    assert worker.handler.keywords.get("worker_factory") is None
    assert worker.configure is worker_cli.configure
    # 命令面可达：worker run --help 退出 0，不解析 env/不触碰文件系统。
    assert main(["worker", "run", "--help"]) == 0


def test_register_default_commands_duplicate_conflict() -> None:
    registrar = Registrar()

    def handler(_ns: object) -> int:
        return int(0)

    registrar.register(
        Command(name="system", help="占位", handler=handler)
    )
    with pytest.raises(DuplicateCommandError):
        register_default_commands(registrar)


# --------------------------------------------------------------------------- #
# 帮助 / 版本 / 无副作用
# --------------------------------------------------------------------------- #


def test_default_root_help_lists_commands_and_no_forbidden(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([]) == 0
    out = capsys.readouterr().out
    for name in FROZEN_COMMANDS:
        assert name in out
    assert "web" in out
    assert "worker" in out
    # S7-05A：system enable-writes 是允许且必须存在的 Admin 人工授权命令。根帮助
    # 在 system 行的能力描述里明确体现（status / doctor / enable-writes），不再
    # 把 enable-writes 视为被禁止的条目。
    assert "system" in out
    assert "enable-writes" in out
    assert "usage: commerce-ops" in out
    # 仍拒绝旧布尔门禁真值 / 危险调试入口：下列 token 绝不作为命令或能力出现。
    for token in _FORBIDDEN_BOOL_GATE_TOKENS:
        assert token not in out


def test_default_help_and_version_do_not_touch_env_or_fs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """带哨兵数据根 env 直接调用：-h/--help/无参数帮助/--version 一律 0，
    哨兵目录不被创建，stderr 为空（不解析 env、不触碰文件系统）。"""
    root = tmp_path / "sentinel"
    monkeypatch.setenv(_ENV_DATA_ROOT, str(root / "data"))
    monkeypatch.setenv(_ENV_SECRETS_ROOT, str(root / "secrets"))
    for argv in (["--version"], ["-h"], ["--help"], []):
        assert main(argv) == 0
        out = capsys.readouterr().out
        assert out
        assert capsys.readouterr().err == ""
    assert not root.exists()


def test_default_subcommand_help_is_side_effect_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """七个默认命令的 ``--help`` 在哨兵 env 下退出 0、stderr 空、零文件副作用。"""
    root = tmp_path / "sentinel"
    monkeypatch.setenv(_ENV_DATA_ROOT, str(root / "data"))
    monkeypatch.setenv(_ENV_SECRETS_ROOT, str(root / "secrets"))
    for name in FROZEN_COMMANDS:
        assert main([name, "--help"]) == 0
        captured = capsys.readouterr()
        assert name in captured.out
        assert captured.err == ""
    assert not root.exists()


def test_default_version_subprocess_clean() -> None:
    """隔离子进程：默认 ``main(['--version'])`` 不解析 env、不新增任何非标准库/
    非 commerce_ops 模块、不改动环境变量、不创建哨兵数据根。"""
    probe = Path(
        subprocess.run(
            [sys.executable, "-c", "import tempfile; print(tempfile.mkdtemp())"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    code = (
        "import os, sys\n"
        "env_before = dict(os.environ)\n"
        "def third():\n"
        "    return {name for name in sys.modules\n"
        "            if not name.startswith('commerce_ops')\n"
        "            and name.split('.')[0] not in sys.stdlib_module_names\n"
        "            and not name.startswith('_')}\n"
        "third_before = third()\n"
        "import commerce_ops.cli.main as m\n"
        "result = m.main(['--version'])\n"
        "assert result == 0, result\n"
        "assert env_before == dict(os.environ), 'env changed'\n"
        "assert third() == third_before, 'unexpected module import'\n"
        "print('OK')\n"
    )
    env = _sentinel_env(probe)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout
    # --version 不解析数据根：哨兵目录绝不能被创建。
    assert not (probe / "data").exists()
    assert not (probe / "secrets").exists()


def test_default_root_help_subprocess_clean(tmp_path: Path) -> None:
    """隔离子进程：默认根帮助（空参数）在哨兵 env 下退出 0、列出全部命令、
    零文件副作用（注册组合本身不解析 env/不初始化数据根）。"""
    env = _sentinel_env(tmp_path / "sentinel")
    code = (
        "import commerce_ops.cli.main as m\n"
        "result = m.main([])\n"
        "assert result == 0, result\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "sentinel" / "data").exists()
    assert not (tmp_path / "sentinel" / "secrets").exists()


# --------------------------------------------------------------------------- #
# 惰性：注册与帮助零 env；只有实际执行叶命令才构造上下文
# --------------------------------------------------------------------------- #


def test_context_resolution_only_on_execution(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """默认组合的 user/credential/system 只在**执行**时经 bootstrap 解析 env。"""
    _strip_roots(monkeypatch)
    calls: list[object] = []

    def spy(environ: Any = None) -> None:
        calls.append(environ)
        raise ConfigurationError("惰性上下文被触发", details={"reason": "test_marker"})

    monkeypatch.setattr(bootstrap, "resolve_config", spy)

    # 帮助路径（根帮助、子树帮助）零调用。
    for argv in ([], ["--help"], ["user", "--help"], ["credential", "--help"], ["system", "--help"]):
        assert main(argv) == 0, argv
        capsys.readouterr()
    assert calls == []

    # 实际执行各触发一次惰性上下文构造，并走安全配置错误面（3，无 traceback）。
    assert main(["user", "add", "alice", "--role", "editor", "--password-file", "/nonexistent"]) == 3
    assert len(calls) == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "惰性上下文被触发" in captured.err

    assert main(["credential", "inspect", "some-ref"]) == 3
    assert len(calls) == 2
    capsys.readouterr()

    assert main(["system", "status"]) == 3
    assert len(calls) == 3
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err


def test_default_user_dispatch_without_env_is_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """默认 registrar 下执行 user 叶子：env 缺失 → 稳定配置错误（3），
    不读取口令文件、不触碰任何运行态。"""
    _strip_roots(monkeypatch)
    password = tmp_path / "pw"
    password.write_bytes(b"secret\n")
    assert main(["user", "add", "alice", "--role", "editor", "--password-file", str(password)]) == 3
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert captured.out == ""


def test_default_credential_dispatch_without_env_is_config_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _strip_roots(monkeypatch)
    assert main(["credential", "inspect", "some-ref"]) == 3
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "some-ref" not in captured.err  # 安全错误面不回显 ref


# --------------------------------------------------------------------------- #
# 默认离线维护组合（S7-01f2）：backup/restore/migration 缺省接真实内核（不再
# ``dependency_unavailable``），但全部依赖延迟到实际动作执行；帮助/其它命令仍零
# env/文件副作用，错误路径零写运行态 / 服务管理 / 正式迁移。
# --------------------------------------------------------------------------- #


def _json_error(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    payload = json.loads(capsys.readouterr().out.strip())
    return payload


def test_default_backup_create_resolves_config_only_on_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """默认 backup create 已真实接线：依赖在**实际执行**时才解析——缺 env 时
    resolve_config 抛稳定配置错误（退出 3，reason ``missing``），备份目录零写。"""
    _strip_roots(monkeypatch)
    out_dir = tmp_path / "backup-out"
    assert main(["backup", "create", "--backup-dir", str(out_dir), "--backup-id", "bk1"]) == 3
    payload = _json_error(capsys)
    assert payload["code"] == "configuration_error"
    assert payload["reason"] == "missing"
    assert payload["reason"] != "dependency_unavailable"
    assert not out_dir.exists()  # 配置失败在服务构造前 → 零写


def test_default_restore_missing_backup_fails_closed_real_kernel(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """默认 restore 走真实恢复内核（不再 dependency_unavailable）：备份缺失 → 受控
    ``corrupt_backup``（退出 1），目标不创建、父目录内不产生专用锁文件（备份只读
    确认先于取锁）。零 env 依赖（本测试不设数据根 env）。"""
    base = Path(os.path.realpath(tmp_path))
    target = base / "target"
    assert main(
        ["restore", "--backup-root", str(base / "bk"), "--target-data-root", str(target)]
    ) == 1
    payload = _json_error(capsys)
    assert payload["code"] == "invalid_state"
    assert payload["reason"] == "corrupt_backup"
    assert payload["reason"] != "dependency_unavailable"
    assert not target.exists()
    assert not (base / ".restore-lock-target").exists()


def test_default_migration_apply_uses_real_executor_after_input_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """默认 migration apply 已接真实执行器；请求仍先做源路径确定性校验。"""
    base = Path(os.path.realpath(tmp_path))
    source = base / "source"
    target = base / "target"
    mapping = base / "mapping.json"
    mapping.write_text('{"schema_version": 1}', encoding="utf-8")
    assert main(
        [
            "migration", "apply",
            "--source-products-root", str(source),
            "--target-data-root", str(target),
            "--mapping-file", str(mapping),
        ]
    ) == 1
    payload = _json_error(capsys)
    assert payload["code"] == "invalid_argument"
    assert payload["reason"] == "source_missing"
    assert payload["reason"] != "dependency_unavailable"
    blob = json.dumps(payload)
    assert str(base) not in blob
    assert "Traceback" not in capsys.readouterr().err
    assert not source.exists() and not target.exists()


def test_default_deploy_status_read_only_under_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """默认 registrar 执行 deploy status：前缀整体平移到临时根，只读、不调用
    systemctl、不创建任何目录，输出未安装（1）。"""
    prefix = tmp_path / "deploy-prefix"
    monkeypatch.setenv(_ENV_DEPLOY_PREFIX, str(prefix))
    assert main(["deploy", "status"]) == 1
    captured = capsys.readouterr()
    assert "未安装" in captured.out
    assert captured.err == ""
    assert not (prefix / "etc").exists()
    assert not (prefix / "var").exists()


# --------------------------------------------------------------------------- #
# 兼容：显式 registrar / 用法错误 / 重复命令 / 注入 dispatch 不漂移
# --------------------------------------------------------------------------- #


def test_default_unknown_and_missing_leaf_exit_codes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["bogus"]) == 2  # 未知命令
    capsys.readouterr()
    assert main(["backup"]) == 2  # 缺 ACTION（required）
    capsys.readouterr()
    assert main(["migration"]) == 2
    capsys.readouterr()
    assert main(["system"]) == 2  # 缺 LEAF（required）
    capsys.readouterr()
    assert main(["restore"]) == 2  # 缺必填参数
    capsys.readouterr()
    assert main(["deploy"]) == 2  # deploy 无动词
    capsys.readouterr()
    # credential/user 无动作 → 子树帮助（0），不解析 env（本测试未设置数据根）。
    assert main(["credential"]) == 0
    capsys.readouterr()
    assert main(["user"]) == 0
    capsys.readouterr()


def test_explicit_registrar_dispatch_unchanged(capsys: pytest.CaptureFixture[str]) -> None:
    """显式传入 registrar（含注入 dispatch）的行为与默认注册组合无关、不漂移。"""
    registrar = Registrar()

    def greet(_ns: object) -> int:
        print("hello")
        return 0

    registrar.register(
        Command(
            name="greet", help="打招呼", handler=greet
        )
    )
    assert main(["greet"], registrar=registrar) == 0
    assert "hello" in capsys.readouterr().out
    assert main(["greet"], registrar=registrar, dispatch=lambda _ns: 7) == 7


def test_injected_dispatch_mapping_not_drifted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    registrar = Registrar()

    def handler(_ns: object) -> int:
        return 0

    registrar.register(
        Command(
            name="run", help="执行", handler=handler
        )
    )

    def boom(_ns: object) -> int:
        raise ConfigurationError("配置错误：数据根未正确解析。")

    assert main(["run"], registrar=registrar, dispatch=boom) == 3
    captured = capsys.readouterr()
    assert "配置错误：数据根未正确解析。" in captured.err
    assert "Traceback" not in captured.err


# --------------------------------------------------------------------------- #
# 注入 fake：默认组合每条命令可分派，且不执行生产写 / 服务管理 / 正式迁移
# --------------------------------------------------------------------------- #


class _FakeBackupCreateService:
    """记录调用并返回 canned 结果的 create 服务替身（零磁盘/零审计副作用）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object, object, str]] = []

    def create(self, context: object, *, backup_dir: str, backup_id: str,
               occurred_at: object, event_id: object) -> object:
        self.calls.append((backup_dir, backup_id, occurred_at, event_id,
                           getattr(context, "actor", None)))
        return _CreateResult()


class _CreateResult:
    status = "created"
    backup_id = "bk1"
    manifest_sha256 = "m" * 64
    verify_report_sha256 = "v" * 64


def test_default_backup_create_dispatch_with_injected_service(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service = _FakeBackupCreateService()
    registrar = register_default_commands(Registrar(), backup_create_service=service)
    out_dir = tmp_path / "backup-out"
    assert main(
        ["backup", "create", "--backup-dir", str(out_dir), "--backup-id", "bk1",
         "--occurred-at", _OCCURRED_AT],
        registrar=registrar,
    ) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["kind"] == "commerce-ops-backup-create"
    assert payload["status"] == "created"
    assert payload["backup_id"] == "bk1"
    (backup_dir, backup_id, occurred_at, event_id, actor) = service.calls[0]
    assert backup_dir == str(out_dir)
    assert backup_id == "bk1"
    assert actor == "admin:cli"
    assert event_id is not None
    assert not out_dir.exists()  # fake 服务不做任何写


class _FakeRestoreReport:
    files_expected = 3
    files_checked = 3
    files_bytes = 128
    references_revisions = 2
    references_blobs = 3


class _FakeRestoreResult:
    status = "restored"
    backup_id = "bk1"
    manifest_sha256 = "x" * 64
    restore_report_sha256 = "y" * 64
    report = _FakeRestoreReport()


class _FakeRestoreService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def restore(self, context: object, *, backup_root: str, target_data_root: str,
                secrets_root: object, evidence_dir: object, occurred_at: object,
                event_id: object) -> _FakeRestoreResult:
        self.calls.append((backup_root, target_data_root))
        return _FakeRestoreResult()


def test_default_restore_dispatch_with_injected_service(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service = _FakeRestoreService()
    registrar = register_default_commands(Registrar(), restore_service=service)
    target = tmp_path / "target"
    assert main(
        ["restore", "--backup-root", str(tmp_path / "bk"), "--target-data-root", str(target)],
        registrar=registrar,
    ) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["kind"] == "commerce-ops-restore"
    assert payload["status"] == "restored"
    assert service.calls == [(str(tmp_path / "bk"), str(target))]
    assert not target.exists()  # 恢复全程零写（fake 服务）


def test_default_migration_executor_factory_binding(tmp_path: Path) -> None:
    """注入的 executor factory 绑定到默认 migration Command 的 dispatch 关键字
    （注册组合注入缝，注入优先）；缺省绑定真实迁移执行器工厂。"""
    marker = object()
    registrar = register_default_commands(
        Registrar(), migration_executor_factory=marker
    )
    migration = {c.name: c for c in registrar.commands}["migration"]
    assert isinstance(migration.handler, functools.partial)
    assert migration.handler.func is migration_cli.dispatch
    assert migration.handler.keywords == {"executor_factory": marker}

    plain = register_default_commands(Registrar())
    plain_migration = {c.name: c for c in plain.commands}["migration"]
    assert isinstance(plain_migration.handler, functools.partial)
    assert plain_migration.handler.func is migration_cli.dispatch
    assert plain_migration.configure is migration_cli.configure
    factory = plain_migration.handler.keywords.get("executor_factory")
    assert callable(factory)
    # 构造只绑定目标，不执行迁移或创建目标目录。
    target = tmp_path / "target"
    executor = factory(str(target))  # type: ignore[operator]
    assert callable(getattr(executor, "execute", None))
    assert not target.exists()


class _FakeAuthorization:
    def __init__(self) -> None:
        self.checks = 0

    def require_system_operator(self) -> None:
        self.checks += 1


class _FakeUserResult:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def to_public(self) -> dict[str, object]:
        return self._payload


class _FakeUserService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def disable(self, username: str, *, updated_by: str) -> _FakeUserResult:
        self.calls.append((username, updated_by))
        return _FakeUserResult({"username": username, "enabled": False})


def test_default_user_dispatch_with_injected_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """默认组合注入 fake user 上下文：authorization 先于业务，分派零生产副作用。"""
    authorization = _FakeAuthorization()
    service = _FakeUserService()
    context = UserCommandContext(
        service=service,  # type: ignore[arg-type]
        hasher=object(),
        authorization=authorization,  # type: ignore[arg-type]
        actor=lambda: "root",
        prompt=lambda _account: "pw",
    )
    registrar = register_default_commands(Registrar(), user_context=context)
    assert main(["user", "disable", "alice", "--actor", "root"], registrar=registrar) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload == {"enabled": False, "username": "alice"}
    assert authorization.checks == 1
    assert service.calls == [("alice", "root")]


class _FakeCredentialMeta:
    ref_fingerprint = "sha256:fake-fingerprint"
    exists = True
    kind = type("Kind", (), {"value": "credential_document"})()
    schema_version = 1
    permission_status = type("Permission", (), {"value": "ok"})()
    updated_at = None


class _FakeCredentialStore:
    def __init__(self) -> None:
        self.inspected: list[str] = []

    def inspect(self, ref: str) -> _FakeCredentialMeta:
        self.inspected.append(ref)
        return _FakeCredentialMeta()


def test_default_credential_dispatch_with_injected_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """默认组合注入 fake credential 上下文：inspect 只读、成功输出白名单 JSON，
    不回显原 ref，不读 stdin。"""
    authorization = _FakeAuthorization()
    store = _FakeCredentialStore()
    context = credential_cli.CredentialCommandContext(
        store=store,  # type: ignore[arg-type]
        authorization=authorization,  # type: ignore[arg-type]
        stdin_reader=lambda: b"",
    )
    registrar = register_default_commands(Registrar(), credential_context=context)
    ref = "some-ref-token"
    assert main(["credential", "inspect", ref], registrar=registrar) == 0
    out = capsys.readouterr().out
    payload = json.loads(out.strip())
    assert set(payload) == {
        "ref_fingerprint", "exists", "kind", "schema_version",
        "permission_status", "updated_at",
    }
    assert ref not in out  # 不回显原 ref
    assert store.inspected == [ref]
    assert authorization.checks == 1


class _TouchyRunner:
    """deploy runner 替身：任何方法被调用即失败（证明 status 不触发系统动作）。"""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"deploy runner 方法 {name} 不得被调用")


def test_default_deploy_status_with_injected_runner_and_prefix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prefix = tmp_path / "deploy-prefix"
    registrar = register_default_commands(
        Registrar(),
        deploy_runner=_TouchyRunner(),  # type: ignore[arg-type]
        deploy_prefix=str(prefix),
    )
    assert main(["deploy", "status"], registrar=registrar) == 1
    captured = capsys.readouterr()
    assert "未安装" in captured.out
    assert captured.err == ""
    assert not (prefix / "etc").exists()
    assert not (prefix / "var").exists()
