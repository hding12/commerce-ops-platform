"""``worker run`` 进程叶定向测试（``test_cli_worker_run``，S7-01a4）。

范围与边界（本文件即任务契约测试面）：

- 命令面：``worker run [--poll-seconds N] [--once]``；默认 poll 2 秒；非有限/
  非正数 poll、未知参数/未知叶/缺叶 → 用法错误（退出 2）。
- 导入、注册、帮助（根与 run 叶）零 env/文件/线程副作用（隔离子进程 + 进程内
  断言）；只有实际 run 才解析 env / 显式幂等初始化数据根 / 打开 Runtime / 触碰
  运行态。
- 固定启动顺序（冻结）：resolve → initialize（幂等；新空根引导、既有落后库
  fail-closed、绝不自动迁移/不 enable-writes）→ open → 单实例进程锁 → 启动
  恢复（先 recover_pending，再经注入窄 worker_factory(Runtime.worker_bundle())
  构造执行环并对其执行一次 recover()）→ 之后才按模式轮询/领取。
- 单实例：db 受管目录内独立 ``worker-process.lock`` 非阻塞 flock；第二实例退出
  1；与 mutation 全局写锁（``<db>.lock``）互不复用/不长期占有；退出/异常释放。
- 领取门禁：每次领取前实时读持久 system runtime state；maintenance_read_only
  绝不调用 ``run_once``/不领取（只等待并响应停止）；write_enabled 才调用既有
  ``run_once``；``--once`` 只读零领取成功退出、可写至多一次。不 enable-writes、
  不自动重试。
- 停止：SIGTERM/SIGINT 设停止标记、当前 ``run_once`` 返回后退出（退出码
  130/143）；finally 释放单实例锁并恢复 signal handler。
- 安全错误面：错误输出不含路径/凭证/payload/原始异常（traceback/repr）。
- S7-01ab 生产组合接线：``worker_factory`` 未注入时默认路由到真实生产组合工厂
  （``cli.worker_composition.build_channel_worker``，收到真实 ``WorkerBundle``）；
  默认 run 在临时空库 + **不存在**的 secrets_root 上零凭证 IO 成功退出（任何
  构造/领取期读取都会在缺失根上 fail-closed）；显式注入的窄工厂仍优先。
- 只使用临时数据根 + 合成 worker/gate/state + 无等待 sleeper/合成时钟；不调用
  真实渠道/凭证/正式运行态；真实既有执行环只以空库装配验证（不造渠道 Job），
  默认生产组合测试不访问真实凭证/渠道网络。

本文件只用 ``tmp_path``/monkeypatch 与标准库；不读取/写入任何正式 data root /
workspace / state / secrets / 日志。
"""

from __future__ import annotations

import datetime as dt
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from commerce_ops.application.channel import Channel
from commerce_ops.application.channel.inventory_port import InventoryAvailability
from commerce_ops.application.system import SystemRuntimeMode, SystemRuntimeState
from commerce_ops.cli import ExitCode, Registrar
from commerce_ops.cli import worker as worker_mod
from commerce_ops.cli.main import main
from commerce_ops.cli.worker import WORKER_PROCESS_LOCK_FILE, WorkerProcessLock
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelStore
from commerce_ops.infrastructure.system import SQLiteSystemStateRepository
from commerce_ops.worker.channel import ChannelWorker

_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

_T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
_MARKER = "SENSITIVE-WORKER-MARKER-9f31"  # 伪装路径/凭据文本：只作泄漏探针

_POLL = "--poll-seconds"


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _config(tmp_path) -> RuntimeConfig:
    """显式临时数据根（data/secrets 分置、绝不嵌套）。"""
    data_root = str(tmp_path / "worker-data")
    secrets_root = str(tmp_path / "worker-secrets")
    return RuntimeConfig(data_root=data_root, secrets_root=secrets_root)


def _env(config: RuntimeConfig) -> dict[str, str]:
    return {_DATA_ROOT: config.data_root, _SECRETS_ROOT: config.secrets_root}


def _init_root(tmp_path, *, write_enabled: bool = False):
    """初始化数据根并打开真实 Runtime（可切到持久 write_enabled）。"""
    from commerce_ops.cli import bootstrap

    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    if write_enabled:
        state = SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=_T0,
            updated_by="worker-test",
            reason="worker-run-test",
        )
        SQLiteSystemStateRepository(runtime.database).replace(state)
    return config, runtime


class _Clock:
    """合成单调时钟（可注入；测试用无等待 sleeper 推进）。"""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _Sleeper:
    """无等待 sleeper：只推进合成时钟并计数；可按调用次数触发回调。"""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.calls = 0
        self.on_call = None

    def __call__(self, seconds: float) -> None:
        self.calls += 1
        self.clock.t += float(seconds)
        if self.on_call is not None:
            self.on_call()


class _Installer:
    """注入的 signal installer：记录 on_signal 处理器；不触碰真实信号。"""

    def __init__(self) -> None:
        self.handler = None
        self.restore_called = False

    def __call__(self, on_signal):
        self.handler = on_signal
        return self._restore

    def _restore(self) -> None:
        self.restore_called = True

    def stop(self, signum: int) -> None:
        if self.handler is not None:
            self.handler(signum, None)


class _Ring:
    """合成执行环（recover/run_once 记录；可注入停止/异常行为）。"""

    def __init__(self, installer: _Installer | None = None) -> None:
        self.installer = installer
        self.events: list[str] = []
        self.stop_after: int | None = None
        self.stop_signal = int(signal.SIGTERM)
        self.error_on: int | None = None

    def recover(self) -> int:
        self.events.append("ring-recover")
        return 0

    def run_once(self) -> bool:
        self.events.append("run_once")
        calls = self.events.count("run_once")
        if self.error_on is not None and calls == self.error_on:
            raise RuntimeError("boom")
        if (
            self.stop_after is not None
            and calls == self.stop_after
            and self.installer is not None
        ):
            self.installer.stop(self.stop_signal)
        return True


def _drive(
    argv: list[str],
    *,
    environ: dict[str, str] | None = None,
    worker_factory=None,
    sleeper: _Sleeper | None = None,
    clock: _Clock | None = None,
    installer: _Installer | None = None,
    recovery_runner=None,
    revalidate=None,
    release_root: str | None = None,
) -> int:
    """注册 worker 命令并经 ``main`` 驱动（冻结退出码路径）。"""
    registrar = Registrar()
    registrar.register(
        worker_mod.worker_command(
            worker_factory=worker_factory,
            environ=environ,
            sleeper=sleeper,
            clock=clock,
            signal_installer=installer,
            recovery_runner=recovery_runner,
            revalidate=revalidate,
            release_root=release_root,
        )
    )
    return main(argv, registrar=registrar)


def _noop_revalidate(runtime, release_root: str | None = None):
    """启动授权复验替身：保持既有持久模式不动（预置 write_enabled 的领取语义
    测试用；新接线语义（默认真实复验）由 test_write_authorization_startup 覆盖）。"""
    return None


# ---------------------------------------------------------------------------
# 1. 导入 / 注册 / 帮助零副作用与命令面
# ---------------------------------------------------------------------------


def test_module_import_has_zero_env_file_network_side_effects(tmp_path) -> None:
    """隔离子进程导入验证：零 env/文件/网络副作用，不引入 web/main/重依赖。"""
    src = str(Path(__file__).resolve().parents[1] / "src")
    assert os.path.isdir(os.path.join(src, "commerce_ops"))
    script = (
        "import os, sys, threading;"
        " env_before = dict(os.environ);"
        " modules_before = set(sys.modules);"
        " import importlib;"
        " module = importlib.import_module('commerce_ops.cli.worker');"
        " assert env_before == dict(os.environ), 'env changed on import';"
        " assert threading.active_count() == 1, 'thread started on import';"
        " assert 'commerce_ops.cli.bootstrap' not in sys.modules;"
        " assert 'commerce_ops.web' not in sys.modules;"
        " assert 'fastapi' not in sys.modules and 'starlette' not in sys.modules;"
        " third = {name for name in set(sys.modules) - modules_before"
        "          if not name.startswith('commerce_ops')"
        "          and name.split('.')[0] not in sys.stdlib_module_names"
        "          and not name.startswith('_')};"
        " assert third == set(), f'third-party imported: {third}';"
        " assert module.NAME == 'worker' and module.HELP;"
        " assert module.DEFAULT_POLL_SECONDS == 2;"
        " print('import-ok')"
    )
    probe_dir = tmp_path / "probe"
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTHON")
        and not key.startswith("COMMERCE_OPS_")
        and key not in ("VIRTUAL_ENV", "PYTHONHOME")
    }
    clean_env.update(
        {
            "PYTHONPATH": src,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": os.environ.get("PATH", ""),
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=clean_env,
        cwd=str(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout
    assert not probe_dir.exists()


def test_registration_and_help_are_side_effect_free(
    tmp_path, monkeypatch, capsys
) -> None:
    """注册与 -h 帮助零副作用：不解析 env、不创建任何文件。"""
    env_before = dict(os.environ)
    registrar = Registrar()
    registrar.register(worker_mod.worker_command())
    assert len(registrar) == 1

    for argv in (["worker", "-h"], ["worker", "--help"]):
        assert main(argv, registrar=registrar) == int(ExitCode.OK)
        out = capsys.readouterr().out
        assert "run" in out and "后台渠道 Worker" in out
    assert main(["worker", "run", "-h"], registrar=registrar) == int(ExitCode.OK)
    out = capsys.readouterr().out
    assert "--poll-seconds" in out and "--once" in out and "2 秒" in out
    assert dict(os.environ) == env_before
    assert [p.name for p in tmp_path.iterdir()] == []


def test_default_poll_and_argparse_surface(tmp_path) -> None:
    """默认 poll=2；参数面严格为 --poll-seconds/--once。"""
    registrar = Registrar()
    registrar.register(worker_mod.worker_command())
    namespace = registrar.build_parser().parse_args(["worker", "run"])
    assert namespace.worker_leaf == "run"
    assert namespace.once is False
    assert namespace.poll_seconds == worker_mod.DEFAULT_POLL_SECONDS
    namespace = registrar.build_parser().parse_args(
        ["worker", "run", "--poll-seconds", "2.5", "--once"]
    )
    assert namespace.poll_seconds == 2.5
    assert namespace.once is True


@pytest.mark.parametrize(
    "bad_value",
    ["0", "-1", "nan", "inf", "-inf", "abc", "", "1e999"],
)
def test_invalid_poll_seconds_is_usage_error(bad_value, capsys) -> None:
    registrar = Registrar()
    registrar.register(worker_mod.worker_command())
    code = main(
        ["worker", "run", "--poll-seconds", bad_value], registrar=registrar
    )
    assert code == int(ExitCode.USAGE)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "错误" in captured.err or "error" in captured.err.lower()


def test_unknown_argument_or_leaf_is_usage_error(capsys) -> None:
    registrar = Registrar()
    registrar.register(worker_mod.worker_command())
    for argv in (
        ["worker", "run", "--bogus"],
        ["worker", "run", "extra"],
        ["worker", "bogus-leaf"],
        ["worker"],  # 缺叶（required）
    ):
        assert main(argv, registrar=registrar) == int(ExitCode.USAGE)
        capsys.readouterr()


# ---------------------------------------------------------------------------
# 2. 接线/环境/数据根错误面（安全、稳定退出码）
# ---------------------------------------------------------------------------


def test_default_factory_routes_to_real_production_composition(
    tmp_path, monkeypatch
) -> None:
    """worker_factory 未注入 → worker run 惰性使用真实生产组合工厂
    （cli.worker_composition.build_channel_worker），并把真实 WorkerBundle 传给它；
    显式注入的窄工厂仍优先（不触碰默认组合）。"""
    import commerce_ops.cli.worker_composition as worker_composition_mod
    from commerce_ops.cli.bootstrap import WorkerBundle

    config = _config(tmp_path)
    received: list[object] = []
    ring = _Ring()

    def recorder(bundle):
        received.append(bundle)
        return ring

    monkeypatch.setattr(worker_composition_mod, "build_channel_worker", recorder)
    code = _drive(["worker", "run", "--once"], environ=_env(config))
    assert code == int(ExitCode.OK)
    # 默认工厂被调用一次、收到真实 WorkerBundle（同一数据根）；环 recover 一次
    assert len(received) == 1 and isinstance(received[0], WorkerBundle)
    from commerce_ops.infrastructure.paths import DataPaths

    assert received[0].data_paths.db_path == DataPaths(config).db_path
    assert received[0].config == config
    assert ring.events == ["ring-recover"]  # 只读下 --once 零领取
    # 显式注入的旧工厂优先：不调用默认生产组合
    explicit = _Ring()
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=lambda bundle: explicit,
    )
    assert code == int(ExitCode.OK)
    assert len(received) == 1 and explicit.events == ["ring-recover"]


def test_default_run_with_bad_env_fails_closed_before_composition(
    tmp_path, capsys
) -> None:
    """坏 env（缺 secrets 根 / data==secrets）：默认组合路径同样在解析阶段
    fail-closed（退出 3），不回显路径，不触碰运行态/凭证。"""
    config = _config(tmp_path)
    env_missing = {_DATA_ROOT: config.data_root}
    code = _drive(["worker", "run"], environ=env_missing)
    assert code == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert config.data_root not in blob
    assert config.secrets_root not in blob
    env_identical = {_DATA_ROOT: config.data_root, _SECRETS_ROOT: config.data_root}
    code = _drive(["worker", "run"], environ=env_identical)
    assert code == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert config.data_root not in blob


def test_default_production_composition_runs_with_zero_credential_io(
    tmp_path, capsys
) -> None:
    """默认生产组合（真实工厂，不做任何注入）在 secrets_root 不存在的空库上
    正常 run：构造零凭证 IO/零文件读（任何 build 期读取都会在缺失根上
    fail-closed 退出 3）、只读 --once 零领取；run 从不创建/写入 secrets 根。"""
    config = _config(tmp_path)
    assert not os.path.exists(config.secrets_root)
    code = _drive(["worker", "run", "--once"], environ=_env(config))
    assert code == int(ExitCode.OK)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert config.data_root not in blob and _MARKER not in blob
    assert not os.path.exists(config.secrets_root)  # 从不创建/写 secrets 根

    # write_enabled + --once：真实执行环 run_once 在空库上至多一次（空闲 False）
    config2, runtime2 = _init_root(tmp_path / "w", write_enabled=True)
    assert not os.path.exists(config2.secrets_root)
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config2),
        revalidate=_noop_revalidate,
    )
    assert code == int(ExitCode.OK)
    assert not os.path.exists(config2.secrets_root)
    # 持久模式未被 run 改动（仍 write_enabled；语义由既有 gate 决定）
    from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

    state = SQLiteSystemStateRepository(runtime2.database).get()
    assert state.mode is SystemRuntimeMode.WRITE_ENABLED


def test_bad_env_fails_closed_without_leaking_paths(tmp_path, capsys) -> None:
    config = _config(tmp_path)
    ring = _Ring()

    def factory(bundle):  # 工厂在 env 解析之后才被调用
        return ring

    # 缺失 secrets 根
    env_missing = {_DATA_ROOT: config.data_root}
    code = _drive(["worker", "run"], environ=env_missing, worker_factory=factory)
    assert code == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert config.data_root not in blob
    assert config.secrets_root not in blob
    # data/secrets 相同 → fail-closed
    env_identical = {_DATA_ROOT: config.data_root, _SECRETS_ROOT: config.data_root}
    code = _drive(["worker", "run"], environ=env_identical, worker_factory=factory)
    assert code == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert config.data_root not in blob


def test_fresh_empty_root_is_idempotently_initialized_and_stays_read_only(
    tmp_path, capsys
) -> None:
    """全新空数据根：实际 run 显式幂等 initialize_runtime（引导新库）后正常启动；
    绝不自动 enable-writes（持久模式仍 maintenance_read_only）。"""
    config = _config(tmp_path)
    ring = _Ring()
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=lambda bundle: ring,
    )
    assert code == int(ExitCode.OK)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert config.data_root not in blob and _MARKER not in blob
    # 幂等初始化副作用：受管布局 + 新库已创建，模式保持只读（无自动 enable-writes）
    from commerce_ops.cli import bootstrap

    facts = bootstrap.inspect_runtime(config)
    assert facts.schema_status is bootstrap.SchemaStatus.CURRENT
    assert facts.persisted_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    # 已初始化后再次运行（worker 内 initialize 幂等 no-op）不改变状态
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=lambda bundle: ring,
    )
    assert code == int(ExitCode.OK)
    assert ring.events == ["ring-recover", "ring-recover"]  # 环 recover 每进程一次


def test_behind_existing_db_is_never_auto_migrated(tmp_path, capsys) -> None:
    """既有落后 DB：显式 initialize 仍 fail-closed（needs_migration，退出 3），
    绝不自动迁移、绝不 enable-writes。"""
    import sqlite3

    config = _config(tmp_path)
    from commerce_ops.infrastructure.paths import DataPaths

    paths = DataPaths(config)
    paths.initialize()
    database_path = paths.db_path
    conn = sqlite3.connect(database_path)
    try:
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations (version) VALUES (2)")
        conn.commit()
    finally:
        conn.close()

    ring = _Ring()
    code = _drive(
        ["worker", "run"],
        environ=_env(config),
        worker_factory=lambda bundle: ring,
    )
    assert code == int(ExitCode.CONFIGURATION)
    blob = capsys.readouterr().out + capsys.readouterr().err
    assert config.data_root not in blob and _MARKER not in blob
    # 既有落后库未被自动迁移（版本仍为 2），且模式未被 enable-writes
    conn = sqlite3.connect(database_path)
    try:
        version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    finally:
        conn.close()
    assert version == 2
    assert ring.events == []


# ---------------------------------------------------------------------------
# 3. 单实例锁（独立 worker-process.lock；第二实例退出 1）
# ---------------------------------------------------------------------------


def test_single_instance_lock_file_is_independent_of_mutation_write_lock(
    tmp_path,
) -> None:
    """锁文件位于 db 受管目录；与 mutation 全局写锁（<db>.lock）互不复用。"""
    config, runtime = _init_root(tmp_path)
    db_dir = os.path.dirname(runtime.data_paths.db_path)
    # 空库启动恢复零 pending：绝不创建/长期占有 mutation 全局写锁文件
    assert not os.path.exists(runtime.data_paths.db_path + ".lock")
    process_lock_path = os.path.join(db_dir, WORKER_PROCESS_LOCK_FILE)
    with WorkerProcessLock(runtime.data_paths) as lock:
        assert lock.held
        assert os.path.isfile(process_lock_path)
        assert os.path.realpath(process_lock_path) == process_lock_path
        assert process_lock_path != runtime.data_paths.db_path + ".lock"
    # 退出即释放（close 释放 flock）；文件残留属正常（与既有锁语义一致）
    assert os.path.isfile(process_lock_path)


def test_second_instance_exits_one_while_lock_held(tmp_path, capsys) -> None:
    """同一数据根第二实例：非阻塞 flock 冲突 → 稳定退出 1，不做任何领取。"""
    config, runtime = _init_root(tmp_path, write_enabled=True)
    events: list[str] = []
    ring = _Ring()
    ring.events = events

    def factory(bundle):
        events.append("factory")
        return ring

    first_lock = WorkerProcessLock(runtime.data_paths)
    first_lock.acquire()
    try:
        code = _drive(["worker", "run"], environ=_env(config), worker_factory=factory)
        assert code == int(ExitCode.ERROR)
        captured = capsys.readouterr()
        blob = captured.out + captured.err
        assert "already running" in blob or "另一个 worker" in blob
        assert config.data_root not in blob and _MARKER not in blob
        assert events == []  # 第二实例不做恢复/构造/领取
        assert first_lock.held  # 首实例锁不受影响
    finally:
        first_lock.release()
    # 释放后同一根可正常运行（write_enabled --once：至多一次领取）
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=factory,
        revalidate=_noop_revalidate,
    )
    assert code == int(ExitCode.OK)
    assert events == ["factory", "ring-recover", "run_once"]


def test_worker_process_lock_rejects_symlink_and_reentrancy(tmp_path) -> None:
    """锁路径符号链接/目录占位 fail-closed；同实例重入拒绝；repr 不泄漏路径。"""
    from commerce_ops.application.contracts.errors import InvalidArgumentError

    config, runtime = _init_root(tmp_path)
    db_dir = os.path.dirname(runtime.data_paths.db_path)
    lock_path = os.path.join(db_dir, WORKER_PROCESS_LOCK_FILE)
    assert config.data_root not in repr(WorkerProcessLock(runtime.data_paths))

    # 目录占位 → 打开失败（not_regular fail-closed，不留 fd）
    if os.path.lexists(lock_path):
        os.unlink(lock_path)
    os.makedirs(lock_path, exist_ok=True)
    lock = WorkerProcessLock(runtime.data_paths)
    with pytest.raises(Exception) as exc_info:
        lock.acquire()
    assert "regular file" in str(exc_info.value)
    with pytest.raises(InvalidArgumentError):
        lock.release()  # 未持有：稳定错误
    os.rmdir(lock_path)

    # 符号链接 → O_NOFOLLOW 拒绝（ELOOP → symlink fail-closed）
    target = os.path.join(db_dir, "worker-process-lock-target")
    with open(target, "w", encoding="utf-8") as handle:
        handle.write("")
    os.symlink(target, lock_path)
    lock = WorkerProcessLock(runtime.data_paths)
    with pytest.raises(Exception) as exc_info:
        lock.acquire()
    assert "symbolic link" in str(exc_info.value)
    os.unlink(lock_path)
    os.unlink(target)

    # 同实例重入 → 稳定错误
    first = WorkerProcessLock(runtime.data_paths)
    first.acquire()
    try:
        with pytest.raises(Exception) as exc_info:
            first.acquire()
        assert "already held" in str(exc_info.value)
    finally:
        first.release()
    # 释放后可再次获取（fd 关闭即释放 flock）
    first.acquire()
    assert first.held
    first.release()
    assert not first.held


# ---------------------------------------------------------------------------
# 4. 启动恢复顺序 / 只读零领取 / write_enabled 领取
# ---------------------------------------------------------------------------


def test_startup_recovery_order_before_factory_before_any_claim(tmp_path) -> None:
    """真实 Runtime 固定启动顺序：单实例锁先于启动恢复；恢复先于启动授权复验；
    复验先于工厂构造；环 recover 先于 run_once；maintenance_read_only 下
    run_once 零调用。

    顺序（冻结）：resolve → initialize（幂等）→ open → 单实例锁 → recover →
    启动授权复验 → 工厂 → 环 recover → 轮询。"""
    config, runtime = _init_root(tmp_path)  # 默认 maintenance_read_only
    events: list[str] = []

    def recovery_runner(bundle):
        assert bundle.config == config
        # 单实例进程锁必须先于启动恢复取得：此刻第二把锁必须冲突
        probe = WorkerProcessLock(bundle.data_paths)
        with pytest.raises(Exception) as exc_info:
            probe.acquire()
        assert "already running" in str(exc_info.value)
        assert not probe.held
        events.append("recover")

    ring = _Ring()

    def record_revalidate(runtime, release_root: str | None = None):
        events.append("revalidate")
        assert release_root is None

    def factory(bundle):
        events.append("factory")
        assert bundle.data_paths.db_path == runtime.data_paths.db_path
        return ring

    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=factory,
        recovery_runner=recovery_runner,
        revalidate=record_revalidate,
    )
    assert code == int(ExitCode.OK)
    assert events == ["recover", "revalidate", "factory"]
    assert ring.events == ["ring-recover"]  # run_once 从未调用（只读零领取）
    # 环 recover 只执行一次
    assert ring.events.count("ring-recover") == 1


def test_read_only_wait_loop_claims_nothing_and_responds_to_stop(tmp_path) -> None:
    """maintenance_read_only 轮询：不领取任何 Job、只等待并响应 SIGTERM。"""
    config, runtime = _init_root(tmp_path)  # maintenance_read_only
    events: list[str] = []
    installer = _Installer()
    clock = _Clock()
    sleeper = _Sleeper(clock)
    sleeper.on_call = lambda: installer.stop(int(signal.SIGTERM))  # 首个 poll 触发停止
    ring = _Ring(installer)

    def factory(bundle):
        events.append("factory")
        return ring

    code = _drive(
        ["worker", "run"],
        environ=_env(config),
        worker_factory=factory,
        sleeper=sleeper,
        clock=clock,
        installer=installer,
    )
    assert code == int(ExitCode.SIGTERM)  # 143
    assert "run_once" not in ring.events  # 只读期间零领取
    assert ring.events == ["ring-recover"]
    assert installer.restore_called
    assert sleeper.calls >= 1


def test_read_only_once_claims_nothing_and_exits_zero(tmp_path) -> None:
    """--once 在只读下：零领取后成功退出（不 sleep、不 run_once）。"""
    config, runtime = _init_root(tmp_path)  # maintenance_read_only
    installer = _Installer()
    ring = _Ring(installer)
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=lambda bundle: ring,
        sleeper=_Sleeper(_Clock()),
        clock=_Clock(),
        installer=installer,
    )
    assert code == int(ExitCode.OK)
    assert ring.events == ["ring-recover"]
    assert installer.restore_called


def test_write_enabled_once_calls_run_once_at_most_once(tmp_path) -> None:
    """write_enabled + --once：至多一次 run_once 后成功退出。

    （本用例预置持久 write_enabled 只测领取门禁，故注入启动复验替身；默认真实
    启动复验接线见 test_write_authorization_startup。）"""
    config, runtime = _init_root(tmp_path, write_enabled=True)
    installer = _Installer()
    sleeper = _Sleeper(_Clock())
    ring = _Ring(installer)
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=lambda bundle: ring,
        sleeper=sleeper,
        clock=_Clock(),
        installer=installer,
        revalidate=_noop_revalidate,
    )
    assert code == int(ExitCode.OK)
    assert ring.events == ["ring-recover", "run_once"]
    assert sleeper.calls == 0  # --once 不轮询
    assert installer.restore_called


def test_write_enabled_loop_stops_after_current_run_once_returns(tmp_path) -> None:
    """write_enabled 轮询：持续领取直到停止信号；当前 run_once 返回后退出。

    （预置 write_enabled 只测领取门禁；注入启动复验替身。）"""
    config, runtime = _init_root(tmp_path, write_enabled=True)
    events: list[str] = []
    installer = _Installer()
    clock = _Clock()
    sleeper = _Sleeper(clock)
    ring = _Ring(installer)
    ring.events = events
    ring.stop_after = 2  # 第 2 次 run_once 内触发 SIGTERM

    def factory(bundle):
        events.append("factory")
        return ring

    code = _drive(
        ["worker", "run", "--poll-seconds", "0.3"],
        environ=_env(config),
        worker_factory=factory,
        sleeper=sleeper,
        clock=clock,
        installer=installer,
        revalidate=_noop_revalidate,
    )
    assert code == int(ExitCode.SIGTERM)  # 143
    assert events.count("run_once") == 2  # 停止信号后不再领取新 Job
    assert events[0] == "factory" and events[1] == "ring-recover"
    assert installer.restore_called


def test_sigint_stop_exits_130(tmp_path) -> None:
    """SIGINT 停止：退出码 130（128+2）。（预置 write_enabled；注入复验替身。）"""
    config, runtime = _init_root(tmp_path, write_enabled=True)
    installer = _Installer()
    ring = _Ring(installer)
    ring.stop_after = 1
    ring.stop_signal = int(signal.SIGINT)
    code = _drive(
        ["worker", "run", "--poll-seconds", "0.3"],
        environ=_env(config),
        worker_factory=lambda bundle: ring,
        sleeper=_Sleeper(_Clock()),
        clock=_Clock(),
        installer=installer,
        revalidate=_noop_revalidate,
    )
    assert code == int(ExitCode.SIGINT)  # 130
    assert ring.events.count("run_once") == 1


# ---------------------------------------------------------------------------
# 5. worker 异常 / 锁释放 / 安全错误面
# ---------------------------------------------------------------------------


def test_run_once_exception_releases_lock_restores_signals_and_is_safe(
    tmp_path, capsys
) -> None:
    """run_once 抛未知异常：finally 释放单实例锁、恢复 signal handler；
    公开输出只含固定安全文案（无 traceback/repr/路径）。"""
    config, runtime = _init_root(tmp_path, write_enabled=True)
    installer = _Installer()
    ring = _Ring(installer)
    ring.error_on = 1  # 第 1 次 run_once 抛 RuntimeError（未知异常）
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=lambda bundle: ring,
        sleeper=_Sleeper(_Clock()),
        clock=_Clock(),
        installer=installer,
        revalidate=_noop_revalidate,
    )
    assert code == int(ExitCode.ERROR)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert "boom" not in blob and _MARKER not in blob
    assert "Traceback" not in blob and "RuntimeError" not in blob
    assert installer.restore_called
    # 异常后单实例锁已释放：同一数据根可再次正常启动
    probe = WorkerProcessLock(runtime.data_paths)
    probe.acquire()
    assert probe.held
    probe.release()


def test_controlled_worker_error_exits_one_with_safe_message(tmp_path, capsys) -> None:
    """受控 CommerceOpsError 冒泡：稳定退出 1，消息安全。"""
    from commerce_ops.application.contracts.errors import InvalidStateError

    config, runtime = _init_root(tmp_path, write_enabled=True)

    class _RaisingRing(_Ring):
        def run_once(self) -> bool:
            raise InvalidStateError(
                "channel store rejected the claim",
                details={"reason": "state_drift"},
            )

    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=lambda bundle: _RaisingRing(),
        revalidate=_noop_revalidate,
    )
    assert code == int(ExitCode.ERROR)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert "state_drift" not in blob and "channel store" in blob
    assert _MARKER not in blob


def test_invalid_factory_result_is_configuration_error(tmp_path, capsys) -> None:
    """工厂返回非执行环（无 recover/run_once）→ 稳定 configuration_error。"""
    config, runtime = _init_root(tmp_path)
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=lambda bundle: object(),
    )
    assert code == int(ExitCode.CONFIGURATION)
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert "worker factory" in blob and _MARKER not in blob


# ---------------------------------------------------------------------------
# 6. 真实既有执行环集成（空库装配；不造渠道 Job / 不调用真实渠道）
# ---------------------------------------------------------------------------


class _AdapterStub:
    """ChannelAdapter Port 形状 stub（空库下不会被调用）。"""

    def check_account(self, account):  # pragma: no cover —— 未调用
        raise NotImplementedError

    def search_categories(self, account, search_term):  # pragma: no cover
        raise NotImplementedError

    def get_attribute_schema(self, account, category_id):  # pragma: no cover
        raise NotImplementedError

    def preflight(self, account, plan):  # pragma: no cover
        raise NotImplementedError

    def publish(self, account, listing, payload):  # pragma: no cover
        raise NotImplementedError

    def update(self, account, listing, payload):  # pragma: no cover
        raise NotImplementedError

    def sync_status(self, account, listing):  # pragma: no cover
        raise NotImplementedError

    def read_listing(self, account, listing):  # pragma: no cover
        raise NotImplementedError


class _AvailabilityStub:
    """InventoryAvailabilityPort 形状 stub（只读；空库下不会被调用）。"""

    def check_available_units(self, internal_sku: str) -> InventoryAvailability:
        return InventoryAvailability(
            internal_sku=internal_sku, available_base_units=0
        )


def _real_ring_factory(bundle) -> ChannelWorker:
    """把真实既有执行环（ChannelWorker）从 Worker bundle 组合出来。"""
    return ChannelWorker(
        store=bundle.channel_store,
        adapters={Channel.MERCADO_LIBRE: _AdapterStub()},
        availability=_AvailabilityStub(),
        write_gate=bundle.maintenance_gate,
    )


def test_leaf_drives_real_channelworker_ring_on_empty_root(tmp_path) -> None:
    """真实 Runtime + 真实 ChannelWorker 环：只读 --once 零领取成功退出；
    write_enabled --once 至多一次真实 run_once（空库 False → 退出 0）。"""
    config, runtime = _init_root(tmp_path)  # maintenance_read_only
    assert isinstance(runtime.channel_store, SQLiteChannelStore)
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config),
        worker_factory=_real_ring_factory,
    )
    assert code == int(ExitCode.OK)

    # 可写模式（第二次初始化同 tmp_path 会幂等冲突，故用独立根）
    config2, runtime2 = _init_root(tmp_path / "w", write_enabled=True)
    code = _drive(
        ["worker", "run", "--once"],
        environ=_env(config2),
        worker_factory=_real_ring_factory,
        sleeper=_Sleeper(_Clock()),
        clock=_Clock(),
        revalidate=_noop_revalidate,
    )
    assert code == int(ExitCode.OK)
    # run_once 走真实环（SQLite next_pending_job → 空 → False）；recover 零项
    assert runtime2.worker_bundle().recovery_service is not None
