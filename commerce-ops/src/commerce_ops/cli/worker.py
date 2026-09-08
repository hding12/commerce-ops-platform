"""S7-01 A6b ``worker run`` 后台 Worker 进程叶命令（``commerce_ops.cli.worker``）。

定位与边界（本文件即任务合同契约面；本模块**不修改共享 CLI 注册器**，注册由
后续接线任务在正式树完成）：

- 提供独立命令模块：``NAME`` / ``HELP`` / ``configure`` / ``dispatch`` 与
  ``worker_command(...)``（返回可注册进 ``cli.main.Registrar`` 的 ``Command``）。
  命令面严格为 ``worker run [--poll-seconds N] [--once]``：默认 poll 2 秒；
  非有限/非正数 poll 与未知参数由 argparse 用法错误拒绝（退出 2）。
- **导入/注册/帮助零副作用**：模块导入、构造 ``Command``、任何 ``-h/--help``
  都不解析环境变量、不触碰数据根/secrets、不初始化 SQLite、不安装 signal handler、
  不启动线程/网络。环境与 Runtime 只在 ``run`` 实际分派时解析。
- 进程语义（单实例 / 恢复 / 领取 / 停止），固定顺序：

  ``resolve_config`` → ``initialize_runtime``（幂等）→ ``open_runtime`` →
  单实例进程锁 → 启动恢复 → 工厂构造执行环 → 环启动恢复 → 轮询/领取。

  1. 解析并**显式初始化**同一真实数据根（``resolve_config`` →
     ``bootstrap.initialize_runtime(config)``（幂等；只允许新空数据根迁移，
     既有落后 DB 一律 fail-closed，**绝不自动迁移既有库、绝不 enable-writes**）
     → ``open_runtime``）。
  2. 获取 **db 受管目录内独立 ``worker-process.lock``** 的单实例排他锁（非阻塞
     POSIX ``flock``；第二实例稳定退出 1）。锁路径经 ``DataPaths.require_ready``
     （固定受管相对路径 + lstat 符号链接/目录占位防护）派生；本锁**绝不复用、
     不长期占有 mutation 全局写锁**（``<db>.lock`` 只由既有
     ``GlobalWriteLock`` 在每次提交/恢复时短时取得）。
  3. 启动恢复（每个进程运行恰好一次）：先执行既有
     ``MutationRecoveryService.recover_pending``（pending journal 一致性恢复，
     Worker bundle 既有启动恢复入口）；再从显式窄 ``worker_factory``
     （``worker_factory(Runtime.worker_bundle())``）构造真实既有执行环
     （``ChannelWorker`` 形态：``recover()`` + ``run_once()``），随后对环执行
     一次 ``recover()``（遗留 RUNNING Job fail-safe 为 UNKNOWN，**不重放不确定
     写、不自动重试**）。默认（未接线）工厂一律稳定 ``configuration_error``
     （``dependency_unavailable``，blockers 见 ``worker_composition_blockers``），
     禁止 fake / 空成功。
  4. 轮询（每次领取前**实时读持久 system runtime state**）：
     ``write_enabled`` 才调用既有 ``run_once``；``maintenance_read_only``
     不领取任何渠道写 Job，只按 poll 等待/响应停止。``--once`` 只做至多一次
     领取判定：只读下零领取后成功退出，可写下至多调用一次 ``run_once`` 后退出。
  5. SIGTERM/SIGINT 只设置停止标记（不中断当前 ``run_once``）；当前调用返回后
     退出，``finally`` 释放单实例锁并**恢复进程 signal handler**；退出码按冻结
     语义 130/143（``ExitCode.SIGINT``/``ExitCode.SIGTERM``）。
- **已知集成边界（后续接线关注，本叶不发明 schema）**：Worker 心跳/运行状态
  上报、health 探针与监控集成属部署层后续任务（``WorkerBundle`` 不携带心跳
  schema）；本叶正常输出为空、不写心跳文件/状态端点，只以退出码与安全错误面
  表达进程结果。
- 轮询 sleep / clock / signal 安装可注入（测试用无等待 sleeper 与合成时钟/
  installer）；本模块正常输出为空，错误只经统一 CLI 安全错误面输出——**日志/输出
  不含路径、凭证、payload 或原始异常**（不输出 traceback / repr）。
- 本模块只使用 Python 标准库 + 既有冻结合同/bootstrap 面；不直接操作
  Repository、不导入渠道 SDK、不读取任何 secrets 文件布局。

公开符号（本模块契约面）：``NAME`` / ``HELP`` / ``RUN_COMMAND`` /
``DEFAULT_POLL_SECONDS`` / ``WORKER_PROCESS_LOCK_FILE`` / ``poll_seconds_type`` /
``configure`` / ``dispatch`` / ``worker_command`` / ``WorkerProcessLock`` /
``worker_composition_blockers``。
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import functools
import math
import os
import signal
import stat
import sys
import time
from collections.abc import Callable, Mapping
from typing import Any

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.application.system import SystemRuntimeMode
from commerce_ops.cli._errors import ExitCode
from commerce_ops.infrastructure.paths import DB_RELATIVE, DataPaths

# ---------------------------------------------------------------------------
# 命令常量（冻结；新增/改动须 Codex 审核）
# ---------------------------------------------------------------------------

NAME = "worker"
"""顶层子命令名。"""

HELP = "后台渠道 Worker 进程命令（worker run 轮询领取渠道 Job）"
"""根帮助一行中文说明。"""

RUN_COMMAND = "run"
"""``worker`` 下的叶命令名。"""

DEFAULT_POLL_SECONDS = 2
"""默认轮询间隔（秒；正数）。"""

POLL_SLICE_SECONDS = 0.2
"""轮询睡眠的最大分片（秒）：分片睡眠使停止信号及时被响应。"""

WORKER_PROCESS_LOCK_FILE = "worker-process.lock"
"""db 受管目录内的单实例进程锁文件名（独立于 mutation 全局写锁 ``<db>.lock``）。"""

#: ``worker-process.lock`` 所在受管目录（db 目录，与数据库文件同目录）。
_DB_MANAGED_DIR_RELATIVE = os.path.dirname(DB_RELATIVE)

_LOCK_FILE_MODE = 0o600

# 稳定 details reason token（本模块冻结；新增须 Codex 审核）
_REASON_DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
_REASON_DEPENDENCY_INVALID = "dependency_invalid"
_REASON_WORKER_ALREADY_RUNNING = "worker_already_running"
_REASON_WORKER_LOCK_SYMLINK = "worker_lock_symlink"
_REASON_WORKER_LOCK_NOT_REGULAR = "worker_lock_not_regular"
_REASON_WORKER_LOCK_FAILED = "worker_lock_failed"
_REASON_INVALID_POLL = "invalid_poll_seconds"
_REASON_INVALID_LEAF = "unknown_leaf"

_USAGE_NO_RUN_LEAF = "用法错误：worker 需要 run 子命令。\n"
_USAGE_BAD_POLL = "用法错误：--poll-seconds 必须是有限正数（秒）。\n"

__all__ = [
    "NAME",
    "HELP",
    "RUN_COMMAND",
    "DEFAULT_POLL_SECONDS",
    "WORKER_PROCESS_LOCK_FILE",
    "poll_seconds_type",
    "configure",
    "dispatch",
    "worker_command",
    "WorkerProcessLock",
    "worker_composition_blockers",
]


def worker_composition_blockers() -> tuple[str, ...]:
    """worker 生产组合的**阻塞符号表**（只读、确定性；见模块 docstring）。

    在当前仓库生产代码（``src/``）中，从 ``Runtime.worker_bundle()`` 组合出真实
    ``ChannelWorker`` 仍缺少的可核实生产实现/装配（可读名）。将来对应实现落地后
    由接线任务从本表移除并装配默认工厂；未注入显式工厂时本叶保持 fail-closed。
    """
    return (
        "InventoryAvailabilityPort(库存可分配件数只读实现)",
        "ChannelAdapter(账号→marketplace 生产 SDK 适配器装配)",
    )


def _dependency_unavailable_error() -> ConfigurationError:
    """稳定 ``configuration_error``：生产 worker 组合未接线（无 fake/空成功）。"""
    return ConfigurationError(
        "worker run 的生产 worker 组合未接线：需要显式注入真实 worker factory"
        "（经 worker_factory(Runtime.worker_bundle()) 构造既有 ChannelWorker 执行环）",
        details={
            "reason": _REASON_DEPENDENCY_UNAVAILABLE,
            "blockers": list(worker_composition_blockers()),
        },
    )


# ---------------------------------------------------------------------------
# 参数类型与命令面
# ---------------------------------------------------------------------------


def poll_seconds_type(value: str) -> float:
    """argparse 类型：接受有限正数秒（int/float 文本）；否则用法错误（退出 2）。"""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            "--poll-seconds 必须是有限正数（秒）"
        ) from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("--poll-seconds 必须是有限正数（秒）")
    return seconds


def _poll_seconds_value(value: object) -> float:
    """程序化校验 poll 秒数（bool/非有限/非正数 → ``ValueError``）。"""
    if isinstance(value, bool):
        raise ValueError("invalid poll seconds")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        seconds = poll_seconds_type(value)
    else:
        raise ValueError("invalid poll seconds")
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid poll seconds")
    return seconds


def configure(parser: Any) -> None:
    """为 ``worker`` 命令追加 ``run`` 叶与参数（argparse 嵌套）。"""
    leaves = parser.add_subparsers(
        dest="worker_leaf",
        metavar="LEAF",
        title="worker 子命令",
        description="后台渠道 Worker 进程。",
        required=True,
    )
    run_parser = leaves.add_parser(
        RUN_COMMAND,
        help="以同一数据根单实例轮询领取渠道 Job（优雅响应 SIGTERM/SIGINT）",
        description=(
            "以单实例进程方式运行既有 ChannelWorker 执行环：启动恢复一次后按"
            " 持久运行模式轮询领取渠道写 Job（维护只读期间不领取），直到收到"
            " SIGTERM/SIGINT 优雅停止或 --once 完成单次领取判定。"
        ),
    )
    run_parser.add_argument(
        "--poll-seconds",
        type=poll_seconds_type,
        default=DEFAULT_POLL_SECONDS,
        metavar="N",
        help="轮询间隔秒数（有限正数；默认 2 秒）。",
    )
    run_parser.add_argument(
        "--once",
        action="store_true",
        help="只做一次领取判定后退出（只读下零领取成功退出；可写下至多领取一次）。",
    )


# ---------------------------------------------------------------------------
# 单实例进程锁（独立 worker-process.lock；非阻塞 flock）
# ---------------------------------------------------------------------------


class WorkerProcessLock:
    """同一真实数据根的**单实例进程锁**（非阻塞 POSIX flock）。

    - 锁文件位于 db 受管目录（``DataPaths.require_ready(db)`` 返回的受管真实
      目录）内的固定名 ``worker-process.lock``；构造**零副作用**，只有
      ``acquire()`` 才创建/打开锁文件。
    - 路径受 ``DataPaths`` 边界与符号链接防护约束：受管目录经固定相对路径
      whitelist 校验并逐级 lstat（符号链接/目录占位 fail-closed）；锁文件以
      ``O_NOFOLLOW`` 打开并 fstat 校验为常规文件（``0o600``）。
    - 非阻塞：竞争方（已持有进程）→ 稳定 ``ConflictError``
      （``worker_already_running``，CLI 退出 1）；本锁与 mutation 全局写锁
      （``<db>.lock``）完全独立，进程生命期内**不占有**后者。
    - 生命周期：``acquire`` 打开 fd 并 flock；``release``/上下文退出/进程退出
      （close 自动释放）/任何异常路径都释放；同一实例不可重入。
    - 公开错误不携带路径/errno/repr。
    """

    __slots__ = ("_path", "_fd")

    def __init__(self, paths: DataPaths) -> None:
        if not isinstance(paths, DataPaths):
            raise TypeError("paths must be a DataPaths instance")
        db_dir = paths.require_ready(_DB_MANAGED_DIR_RELATIVE)
        self._path = os.path.join(db_dir, WORKER_PROCESS_LOCK_FILE)
        self._fd: int | None = None

    # ------------------------------------------------------------ 状态

    @property
    def held(self) -> bool:
        """本实例当前是否持有单实例锁（只读视图）。"""
        return self._fd is not None

    @property
    def lock_path(self) -> str:
        """锁文件真实路径（受管 db 目录内；仅用于测试核对，公开不输出）。"""
        return self._path

    # ------------------------------------------------------------ 获取/释放

    def acquire(self) -> None:
        """获取排他单实例锁；已被占用/路径被替换 → 稳定错误（无残留 fd）。"""
        if self._fd is not None:
            raise InvalidArgumentError(
                "the worker process lock is already held by this instance",
                details={"reason": "worker_lock_reentrant"},
            )
        try:
            fd = os.open(
                self._path,
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                _LOCK_FILE_MODE,
            )
        except OSError as exc:
            raise self._open_failure(exc) from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CommerceOpsError(
                    "the worker process lock path is not a regular file",
                    details={"reason": _REASON_WORKER_LOCK_NOT_REGULAR},
                )
            # 无论新创建还是既有文件，持有期间权限恒为 0o600
            os.fchmod(fd, _LOCK_FILE_MODE)
            self._flock_exclusive(fd)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        self._fd = fd

    def release(self) -> None:
        """释放单实例锁（close 即释放 flock）；未持有 → 稳定错误。"""
        if self._fd is None:
            raise InvalidArgumentError(
                "the worker process lock is not held",
                details={"reason": "worker_lock_not_held"},
            )
        fd = self._fd
        self._fd = None
        try:
            os.close(fd)
        except OSError:
            pass

    # ------------------------------------------------------------ 上下文协议

    def __enter__(self) -> WorkerProcessLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                os.close(fd)
            except OSError:
                pass
        return False

    def __repr__(self) -> str:
        # repr 不泄漏锁文件路径
        return "WorkerProcessLock()"

    # ------------------------------------------------------------ 内部

    def _open_failure(self, exc: OSError) -> CommerceOpsError:
        """打开失败映射（不回显路径/errno）：符号链接/目录占位/其它。"""
        if exc.errno == errno.ELOOP:
            return CommerceOpsError(
                "the worker process lock path must not be a symbolic link",
                details={"reason": _REASON_WORKER_LOCK_SYMLINK},
            )
        if exc.errno == errno.EISDIR:
            return CommerceOpsError(
                "the worker process lock path is not a regular file",
                details={"reason": _REASON_WORKER_LOCK_NOT_REGULAR},
            )
        return CommerceOpsError(
            "the worker process lock could not be opened",
            details={"reason": _REASON_WORKER_LOCK_FAILED},
        )

    @staticmethod
    def _flock_exclusive(fd: int) -> None:
        """非阻塞排他 flock；已被另一进程/文件描述持有 → 稳定 ``worker_already_running``。

        ``EINTR`` 直接重试（非阻塞调用几乎不中断）；其余“已被占用”OSError
        （``EAGAIN``/``EACCES``）→ 第二实例稳定退出 1。
        """
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                if exc.errno in (errno.EAGAIN, errno.EACCES):
                    raise ConflictError(
                        "another worker process is already running against the same"
                        " data root",
                        details={"reason": _REASON_WORKER_ALREADY_RUNNING},
                    ) from None
                raise CommerceOpsError(
                    "the worker process lock operation failed",
                    details={"reason": _REASON_WORKER_LOCK_FAILED},
                ) from exc


# ---------------------------------------------------------------------------
# 停止状态与 signal 安装（可注入）
# ---------------------------------------------------------------------------


class _StopState:
    """信号停止标记：只记录首个停止信号编号（不输出、不做 IO）。"""

    __slots__ = ("_signal_number",)

    def __init__(self) -> None:
        self._signal_number: int | None = None

    def __call__(self, signum: int, frame: Any) -> None:
        if self._signal_number is None:
            self._signal_number = int(signum)

    @property
    def signal_number(self) -> int | None:
        return self._signal_number

    @property
    def requested(self) -> bool:
        return self._signal_number is not None


def _default_signal_installer(
    on_signal: Callable[[int, Any], None],
) -> Callable[[], None]:
    """默认 signal 安装：SIGTERM/SIGINT → ``on_signal``；返回恢复函数。

    恢复函数把先前处理器（含 SIG_DFL/SIG_IGN/既有函数）逐一还原。
    """
    previous: dict[int, Any] = {}
    for signum in (int(signal.SIGTERM), int(signal.SIGINT)):
        previous[signum] = signal.signal(signum, on_signal)

    def restore() -> None:
        for signum, handler in previous.items():
            signal.signal(signum, handler)

    return restore


def _stop_exit_code(stop_state: _StopState) -> int:
    """停止信号 → 冻结退出码（130 SIGINT / 143 SIGTERM；未知信号按 1）。"""
    if stop_state.signal_number == int(signal.SIGINT):
        return int(ExitCode.SIGINT)
    if stop_state.signal_number == int(signal.SIGTERM):
        return int(ExitCode.SIGTERM)
    return int(ExitCode.ERROR)


# ---------------------------------------------------------------------------
# 轮询循环
# ---------------------------------------------------------------------------


def _sleep_interruptible(
    seconds: float,
    *,
    sleeper: Callable[[float], None],
    clock: Callable[[], float],
    stop_state: _StopState,
) -> None:
    """按 poll 分片睡眠；期间收到停止信号即尽早返回（停止由外层循环判定）。"""
    deadline = clock() + seconds
    while not stop_state.requested:
        remaining = deadline - clock()
        if remaining <= 0:
            return
        sleeper(min(remaining, POLL_SLICE_SECONDS))


def _poll_loop(
    *,
    bundle: Any,
    ring: Any,
    stop_state: _StopState,
    once: bool,
    poll_seconds: float,
    sleeper: Callable[[float], None],
    clock: Callable[[], float],
) -> int:
    """轮询主循环。

    - 每次领取前**实时读持久 system runtime state**（``bundle.runtime_mode``）；
      ``write_enabled`` 才调用既有 ``run_once``；只读/模式不可读一律不领取。
    - ``--once``：至多一次领取判定后成功退出（可写下至多一次 ``run_once``；
      只读下零领取成功退出）。
    - 收到停止信号 → 退出；``run_once`` 抛错直接传播（不自动重试），由
      ``finally`` 释放锁并恢复 signal handler。
    """
    while True:
        if stop_state.requested:
            return _stop_exit_code(stop_state)
        mode = bundle.runtime_mode  # 持久 system runtime state 的实时读取
        if mode is SystemRuntimeMode.WRITE_ENABLED:
            ring.run_once()
        if once:
            return int(ExitCode.OK)
        _sleep_interruptible(
            poll_seconds, sleeper=sleeper, clock=clock, stop_state=stop_state
        )


def _require_worker_ring(ring: object) -> None:
    """窄环面校验：工厂结果必须暴露可调用的 ``recover`` 与 ``run_once``。"""
    if not callable(getattr(ring, "recover", None)) or not callable(
        getattr(ring, "run_once", None)
    ):
        raise ConfigurationError(
            "worker factory must return the real worker execution ring exposing"
            " recover() and run_once()",
            details={"reason": _REASON_DEPENDENCY_INVALID},
        )


def _run_worker_run(
    ns: Any,
    *,
    worker_factory: Callable[[Any], Any] | None,
    environ: Mapping[str, str] | None,
    sleeper: Callable[[float], None] | None,
    clock: Callable[[], float] | None,
    signal_installer: Callable[[Callable[[int, Any], None]], Any] | None,
    recovery_runner: Callable[[Any], Any] | None,
) -> int:
    """``worker run`` 实际执行（才解析环境 / 初始化数据根 / 触碰运行态）。

    固定启动顺序（冻结）：工厂未接线 fail-closed → poll 参数校验 →
    ``resolve_config`` → ``initialize_runtime``（幂等：只允许新空数据根引导迁移，
    既有落后 DB 一律 fail-closed，绝不自动迁移既有库/绝不 enable-writes）→
    ``open_runtime`` → 单实例进程锁 → 启动恢复 → 工厂构造环 → 环启动恢复 →
    轮询/领取。
    """
    # 工厂未接线优先 fail-closed（不触碰 env/数据根/恢复）。
    if worker_factory is None:
        raise _dependency_unavailable_error()
    try:
        poll_seconds = _poll_seconds_value(getattr(ns, "poll_seconds", None))
    except (TypeError, ValueError, argparse.ArgumentTypeError):
        sys.stderr.write(_USAGE_BAD_POLL)
        return int(ExitCode.USAGE)
    once = bool(getattr(ns, "once", False))

    from commerce_ops.cli import bootstrap

    config = bootstrap.resolve_config(environ)
    # 显式幂等初始化（与 A3 web serve 同一冻结约定）：只迁移新空数据根；
    # 既有落后/损坏库由 initialize_runtime 本身 fail-closed，绝不自动迁移。
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    stop_state = _StopState()
    lock = WorkerProcessLock(runtime.data_paths)
    lock.acquire()
    restore_signals: Callable[[], None] | None = None
    try:
        installer = (
            _default_signal_installer if signal_installer is None else signal_installer
        )
        installed = installer(stop_state)
        if installed is not None:
            restore_signals = _installed_restorer(installed)

        bundle = runtime.worker_bundle()
        # 启动恢复（每个进程运行恰好一次）：pending journal 一致性恢复。
        if recovery_runner is None:
            bundle.recovery_service.recover_pending()
        else:
            recovery_runner(bundle)
        # 从显式窄工厂构造真实既有执行环，再执行一次环启动恢复。
        ring = worker_factory(bundle)
        _require_worker_ring(ring)
        ring.recover()
        if stop_state.requested:
            return _stop_exit_code(stop_state)
        return _poll_loop(
            bundle=bundle,
            ring=ring,
            stop_state=stop_state,
            once=once,
            poll_seconds=poll_seconds,
            sleeper=sleeper if sleeper is not None else time.sleep,
            clock=clock if clock is not None else time.monotonic,
        )
    finally:
        if restore_signals is not None:
            restore_signals()
        lock.release()


def _installed_restorer(installed: Any) -> Callable[[], None] | None:
    """把安装器返回值归一为恢复函数；不可调用则按无恢复处理（防御）。"""
    if callable(installed):
        return installed
    return None


# ---------------------------------------------------------------------------
# 公开分派入口 / 命令工厂
# ---------------------------------------------------------------------------


def dispatch(
    ns: Any,
    *,
    worker_factory: Callable[[Any], Any] | None = None,
    environ: Mapping[str, str] | None = None,
    sleeper: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    signal_installer: Callable[[Callable[[int, Any], None]], Any] | None = None,
    recovery_runner: Callable[[Any], Any] | None = None,
) -> int:
    """``worker`` 命令分派（当前只有 ``run`` 叶；未知叶 → 用法错误 2）。

    注入面（供生产接线/确定性测试；均为可选）：

    - ``worker_factory``：``Callable[[WorkerBundle], ring]``；``None`` 表示生产
      组合未接线 → 稳定 ``configuration_error``（退出 3）。
    - ``environ``：数据根环境 Mapping（``None`` = 读进程环境）。
    - ``sleeper`` / ``clock`` / ``signal_installer``：轮询与信号安装注入。
    - ``recovery_runner``：启动恢复注入（``None`` = 默认
      ``bundle.recovery_service.recover_pending()``）。
    """
    leaf = getattr(ns, "worker_leaf", None)
    if leaf != RUN_COMMAND:
        sys.stderr.write(_USAGE_NO_RUN_LEAF)
        return int(ExitCode.USAGE)
    return _run_worker_run(
        ns,
        worker_factory=worker_factory,
        environ=environ,
        sleeper=sleeper,
        clock=clock,
        signal_installer=signal_installer,
        recovery_runner=recovery_runner,
    )


def worker_command(
    *,
    worker_factory: Callable[[Any], Any] | None = None,
    environ: Mapping[str, str] | None = None,
    sleeper: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    signal_installer: Callable[[Callable[[int, Any], None]], Any] | None = None,
    recovery_runner: Callable[[Any], Any] | None = None,
) -> Any:
    """构造可注册的 ``worker`` ``Command``（``cli.main.Command``；惰性导入）。

    注册与帮助零副作用；注入参数经 ``functools.partial`` 绑定到 ``dispatch``，
    与其它叶命令的接线形态一致。
    """
    from commerce_ops.cli.main import Command

    handler = functools.partial(
        dispatch,
        worker_factory=worker_factory,
        environ=environ,
        sleeper=sleeper,
        clock=clock,
        signal_installer=signal_installer,
        recovery_runner=recovery_runner,
    )
    return Command(
        name=NAME,
        help=HELP,
        description=(
            "后台渠道 Worker 进程命令：以同一数据根单实例运行既有 ChannelWorker"
            " 执行环，启动恢复一次后按持久运行模式轮询领取渠道 Job。"
        ),
        handler=handler,
        configure=configure,
    )
