"""全局跨进程写锁（S1-04B；V2 6.2 全局写锁）。

角色与边界：

- ``GlobalWriteLock`` 提供**只覆盖最终本地提交的短时跨进程互斥**。构造时接收
  明确的 lock file 路径（``pathlib.Path``，调用方通常取自已初始化
  ``DataPaths`` 的真实布局），**必须是绝对路径**——相对路径会让不同 cwd 的
  CLI/Worker 落到不同文件，破坏全局互斥，故构造即拒绝（``InvalidArgumentError``
  / ``lock_path_not_absolute``，不回显路径值）。本模块**不读取任何环境变量、
  不导入或修改 ``DataPaths``**，不包含 AI、上传、渠道 API、业务校验或任意耗时
  工作。
- 互斥基于 ``fcntl.flock(LOCK_EX)``（POSIX；开发机 macOS / 服务器 Linux），
  锁文件按需创建（``0o600``，进入后对 fd ``fchmod`` 收紧）并验证为常规文件。
- 上下文管理器进入后**返回锁对象自身**：其 ``wait_seconds`` 为本次获取实际等待
  的有限非负秒数（``time.monotonic`` 度量；默认 0.0，无竞争时接近 0，时钟异常
  防御性归零以保持不变量）。竞争方语义为**等待而非失败**；默认 ``timeout=None``
  无限等待，可传有限秒数把过长等待转为稳定错误（``WriteLockError`` /
  ``wait_timeout``），避免调用方死锁。``timeout`` 只接受 ``None`` 或有限正数
  （int/float 均可；非有限值、非正值及大整数超出 float 可表示范围 → 稳定
  ``invalid_timeout``，内部归一为 float）。
- 安全约束（fail-closed，公开错误**永不携带路径、errno 或底层异常 repr**）：
  锁文件与父目录必须为真实目录 / 常规文件；符号链接、目录占位、获取期间路径被
  替换（inode 变化）一律拒绝。
- 生命周期：fd 每次进入时打开、退出时关闭（close 即释放 flock），实例可反复
  ``with`` 复用；**同实例重入 fail-closed**（``reentrant``）；业务回调抛错、获取
  过程抛错、上下文退出、持有进程被杀都不会遗留本进程锁。同一实例的多线程并发
  进入不受支持：进入步骤串行化，首个持有者进入临界区后的并发进入者收到
  ``reentrant`` 错误（不会阻塞等待临界区）。
- 稳定 reason 常量（本模块冻结；新增须 Codex 审核）：``reentrant``、``not_held``、
  ``wait_timeout``、``symlink_lock_file``、``lock_file_not_regular``、
  ``lock_file_replaced``、``lock_parent_missing``、``symlink_lock_parent``、
  ``lock_parent_not_directory``、``lock_operation_failed``、``invalid_timeout``、
  ``lock_path_not_absolute``。
  全部锁失败统一为 ``WriteLockError``（``internal_error``），由 reason 区分；
  ``lock_path_not_absolute`` / ``invalid_timeout`` 属构造期参数错误，抛稳定
  ``InvalidArgumentError``（``invalid_argument``）。

本模块只使用 Python 标准库（``fcntl`` / ``os`` / ``threading`` / ``time``）。
"""

from __future__ import annotations

import errno
import fcntl
import math
import os
import pathlib
import stat
import threading
import time

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ErrorCode,
    InvalidArgumentError,
)

_FILE_MODE = 0o600
_POLL_SECONDS = 0.01

# 稳定 details reason（本模块冻结；新增须 Codex 审核）
REASON_REENTRANT = "reentrant"
REASON_NOT_HELD = "not_held"
REASON_WAIT_TIMEOUT = "wait_timeout"
REASON_SYMLINK_LOCK_FILE = "symlink_lock_file"
REASON_LOCK_FILE_NOT_REGULAR = "lock_file_not_regular"
REASON_LOCK_FILE_REPLACED = "lock_file_replaced"
REASON_LOCK_PARENT_MISSING = "lock_parent_missing"
REASON_SYMLINK_LOCK_PARENT = "symlink_lock_parent"
REASON_LOCK_PARENT_NOT_DIRECTORY = "lock_parent_not_directory"
REASON_LOCK_OPERATION_FAILED = "lock_operation_failed"
REASON_INVALID_TIMEOUT = "invalid_timeout"
REASON_LOCK_PATH_NOT_ABSOLUTE = "lock_path_not_absolute"

_REENTRANT_MESSAGE = "the global write lock is already held by this instance"


class WriteLockError(CommerceOpsError):
    """全局写锁稳定错误（``internal_error``；details.reason 区分具体情形）。

    公开输出（``str`` / ``repr`` / ``to_public``）只含稳定 message + reason，
    不携带 lock file 路径、errno 或底层异常 ``repr``；``__cause__`` 仅供受控日志。
    """

    default_code = ErrorCode.INTERNAL_ERROR


def _operation_failed() -> WriteLockError:
    return WriteLockError(
        "the global write lock operation failed",
        details={"reason": REASON_LOCK_OPERATION_FAILED},
    )


def _invalid_timeout() -> InvalidArgumentError:
    return InvalidArgumentError(
        "timeout must be a finite positive number of seconds or None",
        details={"field": "timeout", "reason": REASON_INVALID_TIMEOUT},
    )


def _relative_lock_path() -> InvalidArgumentError:
    return InvalidArgumentError(
        "the global write lock path must be absolute",
        details={"reason": REASON_LOCK_PATH_NOT_ABSOLUTE},
    )


def _normalize_timeout(timeout: object) -> float | None:
    """校验并归一 ``timeout``：``None``（无限等待）或有限正数秒 → float。

    bool 拒绝；int/float 均可。大整数超出 float 可表示范围（如 ``10**10000``）、
    非有限浮点（inf/nan）与 <= 0 一律 → 稳定 ``invalid_timeout``（绝不把
    ``OverflowError`` 泄漏给调用方）。归一后的有限 float 由 ``_flock_exclusive``
    安全使用。
    """
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise _invalid_timeout()
    try:
        value = float(timeout)
    except (OverflowError, ValueError):
        raise _invalid_timeout() from None
    if not math.isfinite(value) or value <= 0.0:
        raise _invalid_timeout()
    return value


def _close_fd(fd: int) -> None:
    """关闭 fd（close 即释放 flock）；失败静默（不掩盖调用方异常）。"""
    try:
        os.close(fd)
    except OSError:
        pass


def _flock_exclusive(fd: int, timeout: float | None) -> float:
    """以 ``LOCK_EX|LOCK_NB`` 轮询获取排他锁并返回等待秒数。

    - 竞争方语义为等待：阻塞重试直到成功；``timeout`` 有限时超时抛
      ``WriteLockError``（``wait_timeout``），不遗留任何锁。
    - ``EINTR`` 直接重试；其它非“已被占用”OSError 包装为稳定错误（不泄漏 errno）。
    """
    start = time.monotonic()
    deadline: float | None = None if timeout is None else start + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError as exc:
            if exc.errno == errno.EINTR:
                continue
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    raise WriteLockError(
                        "timed out waiting for the global write lock",
                        details={"reason": REASON_WAIT_TIMEOUT},
                    ) from None
                time.sleep(_POLL_SECONDS)
                continue
            raise _operation_failed() from exc
    wait = time.monotonic() - start
    if not math.isfinite(wait) or wait < 0.0:
        # 防御：monotonic 时钟异常（负增量/nan）时把可观察 wait 归零，
        # 保证任何成功路径返回的 wait_seconds 都有限且非负
        return 0.0
    return wait


class GlobalWriteLock:
    """全局跨进程写锁（短时提交互斥；V2 6.2）。

    典型用法：:

        lock = GlobalWriteLock(lock_path)          # lock_path: pathlib.Path
        with lock as acquired:                     # 进入返回锁对象自身
            ...   # 最终本地提交；wait_seconds 可读
        # 退出（含回调抛错）必然释放；实例可复用

    构造零文件系统副作用；锁文件在首次进入时创建（``0o600``）。``lock_path``
    必须是**绝对** ``pathlib.Path``（相对路径 → ``InvalidArgumentError`` /
    ``lock_path_not_absolute``，不回显路径值）。``timeout`` 为每次进入等待获取的
    秒数上限（默认 ``None`` 无限等待；只接受有限正数，超时抛稳定 ``WriteLockError``
    ``wait_timeout``）。同一实例不可重入；多线程并发进入同一实例的后来者收到
    ``reentrant`` 错误。
    """

    __slots__ = ("_path", "_timeout", "_fd", "_held", "_last_wait_seconds", "_state_lock")

    def __init__(self, lock_path: pathlib.Path, *, timeout: float | None = None) -> None:
        if not isinstance(lock_path, pathlib.Path):
            raise TypeError("lock_path must be a pathlib.Path instance")
        if not lock_path.is_absolute():
            raise _relative_lock_path()
        self._path = lock_path
        self._timeout = _normalize_timeout(timeout)
        self._fd: int | None = None
        self._held = False
        self._last_wait_seconds = 0.0
        self._state_lock = threading.Lock()

    # ------------------------------------------------------------ 状态视图

    @property
    def held(self) -> bool:
        """本实例当前是否持有锁（只读视图）。"""
        return self._held

    @property
    def wait_seconds(self) -> float:
        """最近一次成功获取的实际等待秒数（有限非负；未获取过为 0.0）。

        无竞争进入时接近 0；有竞争时为从开始尝试到获取成功的真实等待。退出后
        仍保留上次取值，供调用方记录“锁等待时间”（V2 6.2）。
        """
        return self._last_wait_seconds

    # ------------------------------------------------------------ 获取与释放

    def acquire(self) -> None:
        """获取排他锁；已被本实例持有（重入）或等待超时 → ``WriteLockError``。

        获取成功前若发生任何失败，本实例不持锁、无残留 fd。锁文件与父目录在每次
        获取时重新校验（符号链接 / 目录占位 / 被替换 → fail-closed）。
        """
        with self._state_lock:
            if self._held:
                raise WriteLockError(
                    _REENTRANT_MESSAGE,
                    details={"reason": REASON_REENTRANT},
                )
            fd = self._open_lock_file()
            try:
                wait = _flock_exclusive(fd, self._timeout)
                _verify_lock_file_identity(fd, self._path)
            except BaseException:
                _close_fd(fd)
                raise
            self._fd = fd
            self._held = True
            self._last_wait_seconds = wait

    def release(self) -> None:
        """释放排他锁；未持有 → ``WriteLockError``（``not_held``）。

        显式调用后实例仍可再次 ``acquire``；上下文管理器退出对已释放状态静默
        （保证 ``with`` 体内的显式 release 不会在退出时抛错）。
        """
        with self._state_lock:
            if not self._held:
                raise WriteLockError(
                    "the global write lock is not held",
                    details={"reason": REASON_NOT_HELD},
                )
            fd = self._fd
            self._fd = None
            self._held = False
        if fd is not None:
            _close_fd(fd)

    # ------------------------------------------------------------ 上下文协议

    def __enter__(self) -> GlobalWriteLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        # 已由显式 release() 释放时静默；绝不吞掉业务异常
        with self._state_lock:
            if not self._held:
                return False
            fd = self._fd
            self._fd = None
            self._held = False
        if fd is not None:
            _close_fd(fd)
        return False

    def __repr__(self) -> str:
        # repr 不泄漏锁文件路径
        return "GlobalWriteLock()"

    # ------------------------------------------------------------ 内部校验

    def _open_lock_file(self) -> int:
        """校验父目录并打开/创建锁文件（``O_NOFOLLOW``，模式 ``0o600``）。

        父目录必须已存在且为真实目录（非符号链接）；锁文件已存在为符号链接 /
        目录占位时拒绝。打开成功后 fstat 验证为常规文件并 ``fchmod 0o600``。
        """
        parent = self._path.parent
        path_str = os.fspath(self._path)
        try:
            parent_info = os.lstat(parent)
        except FileNotFoundError as exc:
            raise WriteLockError(
                "the global write lock directory does not exist",
                details={"reason": REASON_LOCK_PARENT_MISSING},
            ) from exc
        except OSError as exc:
            raise _operation_failed() from exc
        if stat.S_ISLNK(parent_info.st_mode):
            raise WriteLockError(
                "refusing to use a symbolic link as the global write lock directory",
                details={"reason": REASON_SYMLINK_LOCK_PARENT},
            )
        if not stat.S_ISDIR(parent_info.st_mode):
            raise WriteLockError(
                "the global write lock path parent is not a directory",
                details={"reason": REASON_LOCK_PARENT_NOT_DIRECTORY},
            )
        try:
            fd = os.open(path_str, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, _FILE_MODE)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise WriteLockError(
                    "refusing to use a symbolic link as the global write lock file",
                    details={"reason": REASON_SYMLINK_LOCK_FILE},
                ) from exc
            if exc.errno == errno.EISDIR:
                raise WriteLockError(
                    "the global write lock path is not a regular file",
                    details={"reason": REASON_LOCK_FILE_NOT_REGULAR},
                ) from exc
            raise _operation_failed() from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise WriteLockError(
                    "the global write lock path is not a regular file",
                    details={"reason": REASON_LOCK_FILE_NOT_REGULAR},
                )
            # 无论文件是新创建还是预先存在，持有期间权限恒为 0o600
            os.fchmod(fd, _FILE_MODE)
        except BaseException:
            _close_fd(fd)
            raise
        return fd


def _verify_lock_file_identity(fd: int, lock_path: pathlib.Path) -> None:
    """校验 fd 与路径当前指向同一常规文件（拒绝获取期间的符号链接/目录/替换）。

    锁文件从不被本仓库删除或替换；此校验把外部把路径换成符号链接、目录或新
    inode 的竞态转为 fail-closed，避免在“不再对应当前路径文件”的陈旧 inode 上持锁。
    """
    path_str = os.fspath(lock_path)
    try:
        path_info = os.lstat(path_str)
    except FileNotFoundError as exc:
        raise WriteLockError(
            "the global write lock file was removed while being acquired",
            details={"reason": REASON_LOCK_FILE_REPLACED},
        ) from exc
    except OSError as exc:
        raise _operation_failed() from exc
    if stat.S_ISLNK(path_info.st_mode):
        raise WriteLockError(
            "refusing to use a symbolic link as the global write lock file",
            details={"reason": REASON_SYMLINK_LOCK_FILE},
        )
    if not stat.S_ISREG(path_info.st_mode):
        raise WriteLockError(
            "the global write lock path is not a regular file",
            details={"reason": REASON_LOCK_FILE_NOT_REGULAR},
        )
    try:
        opened_info = os.fstat(fd)
    except OSError as exc:
        raise _operation_failed() from exc
    if (opened_info.st_dev, opened_info.st_ino) != (path_info.st_dev, path_info.st_ino):
        raise WriteLockError(
            "the global write lock file changed while being acquired",
            details={"reason": REASON_LOCK_FILE_REPLACED},
        )
