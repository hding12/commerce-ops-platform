"""全局跨进程写锁测试（S1-04B；V2 6.2 全局写锁）。

覆盖：单进程互斥与对象复用、异常释放（业务回调抛错 / 获取失败 / 上下文退出 /
进程被杀均不遗留锁）、同实例重入 fail-closed、相对 lock_path 拒绝（不回显路径）、
timeout 超大整数/inf/nan 归一为稳定 invalid_timeout、wait_seconds 有限非负不变量
（时钟异常防御性归零）、锁文件权限收紧、符号链接 / 目录占位 / 获取期间不安全替换
拒绝、父目录形态拒绝、等待时间有限非负、真实子进程竞争（第二进程持锁期间不能
进入、释放后进入；等待超时；两进程串行无死锁无僵尸）、公开错误不泄漏路径与底层
异常 repr。测试只用 tmp_path，不访问任何正式运行态。
"""

from __future__ import annotations

import errno
import fcntl
import math
import os
import pathlib
import stat
import subprocess
import sys
import time

import pytest

from commerce_ops.application.contracts.errors import ErrorCode, InvalidArgumentError
from commerce_ops.infrastructure.locking import GlobalWriteLock, WriteLockError
from commerce_ops.infrastructure.locking.global_write_lock import (
    REASON_LOCK_FILE_NOT_REGULAR,
    REASON_LOCK_FILE_REPLACED,
    REASON_LOCK_OPERATION_FAILED,
    REASON_LOCK_PARENT_MISSING,
    REASON_LOCK_PARENT_NOT_DIRECTORY,
    REASON_LOCK_PATH_NOT_ABSOLUTE,
    REASON_NOT_HELD,
    REASON_REENTRANT,
    REASON_SYMLINK_LOCK_FILE,
    REASON_SYMLINK_LOCK_PARENT,
    REASON_WAIT_TIMEOUT,
)

# 子进程脚本：由独立解释器运行，验证真实跨进程 flock 互斥。
# argv: [script, mode, lock_path, started_path, result_path, timeout, hold_seconds]
# mode "hold": 获取锁后把 wait_seconds 写入 result，再 sleep hold。
# mode "acquire_or_timeout": 获取成功写 "acquired:<wait>"；等待超时写 "timeout" 并退出码 3。
_CHILD_SCRIPT = """\
import sys
import time
from pathlib import Path

from commerce_ops.infrastructure.locking import GlobalWriteLock, WriteLockError
from commerce_ops.infrastructure.locking.global_write_lock import REASON_WAIT_TIMEOUT

mode = sys.argv[1]
lock_path = Path(sys.argv[2])
started_path = Path(sys.argv[3])
result_path = Path(sys.argv[4])
timeout = float(sys.argv[5]) if sys.argv[5] else None
hold = float(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] else 0.0

started_path.write_text("started\\n")
lock = GlobalWriteLock(lock_path, timeout=timeout)
if mode == "hold":
    with lock:
        result_path.write_text("%.9f\\n" % lock.wait_seconds)
        if hold > 0.0:
            time.sleep(hold)
    sys.exit(0)
if mode == "acquire_or_timeout":
    try:
        with lock:
            result_path.write_text("acquired:%.9f\\n" % lock.wait_seconds)
            if hold > 0.0:
                time.sleep(hold)
    except WriteLockError as exc:
        if exc.details.get("reason") == REASON_WAIT_TIMEOUT:
            result_path.write_text("timeout\\n")
            sys.exit(3)
        raise
    sys.exit(0)
sys.exit(9)
"""


def _src_dir() -> pathlib.Path:
    """commerce-ops 源码 src 目录（子进程 PYTHONPATH 用）。"""
    return pathlib.Path(__file__).resolve().parents[1] / "src"


def _spawn_child(
    tmp_path: pathlib.Path,
    mode: str,
    lock_path: pathlib.Path,
    *,
    timeout: float | None = None,
    hold: float = 0.0,
) -> tuple[subprocess.Popen[str], pathlib.Path, pathlib.Path]:
    """启动真实子进程竞争者；返回 (proc, started, result)。"""
    script = tmp_path / f"child_{mode}_{time.monotonic_ns()}.py"
    script.write_text(_CHILD_SCRIPT, encoding="utf-8")
    started = tmp_path / f"started_{time.monotonic_ns()}.txt"
    result = tmp_path / f"result_{time.monotonic_ns()}.txt"
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(_src_dir()) if not existing else str(_src_dir()) + os.pathsep + existing
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            str(script),
            mode,
            str(lock_path),
            str(started),
            str(result),
            "" if timeout is None else f"{timeout:.6f}",
            f"{hold:.6f}",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc, started, result


def _wait_for_file(path: pathlib.Path, deadline_seconds: float = 8.0) -> None:
    """有限轮询等待文件出现；超时抛断言（保证测试有界）。"""
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path.name}")


def _terminate(proc: subprocess.Popen[str] | None) -> None:
    """可靠清理子进程：先 SIGTERM 再 SIGKILL，并 wait 回收（无僵尸）。"""
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3.0)


# ---------------------------------------------------------------- 构造与单进程


def test_construction_has_no_side_effects_and_validates_arguments(tmp_path) -> None:
    lock_path = tmp_path / "nested" / "global.lock"
    lock = GlobalWriteLock(lock_path)
    # 构造零写副作用：不创建文件或目录
    assert not lock_path.exists()
    assert not lock_path.parent.exists()
    assert not lock.held
    assert lock.wait_seconds == 0.0
    assert "tmp" not in repr(lock) and "GlobalWriteLock" in repr(lock)
    with pytest.raises(TypeError):
        GlobalWriteLock(str(lock_path))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        GlobalWriteLock(None)  # type: ignore[arg-type]
    for bad in (0, -1, True, math.inf, "5", 0.0):
        with pytest.raises(InvalidArgumentError) as exc_info:
            GlobalWriteLock(lock_path, timeout=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "timeout", "reason": "invalid_timeout"}
    # None（无限等待）与正有限值合法
    GlobalWriteLock(lock_path, timeout=None)
    GlobalWriteLock(lock_path, timeout=0.001)
    assert not lock_path.exists()


def test_relative_lock_path_rejected_without_echoing_value(tmp_path) -> None:
    """相对 lock_path 会随 cwd 落到不同文件、破坏全局互斥，构造必须拒绝。"""
    relatives = [
        pathlib.Path("global.lock"),
        pathlib.Path("sub") / "global.lock",
        pathlib.Path(".") / "relative.lock",
    ]
    for relative in relatives:
        with pytest.raises(InvalidArgumentError) as exc_info:
            GlobalWriteLock(relative)
        error = exc_info.value
        assert error.code == ErrorCode.INVALID_ARGUMENT
        assert error.details == {"reason": REASON_LOCK_PATH_NOT_ABSOLUTE}
        shown = str(relative)
        # 公开输出不回显路径值（含 "global.lock" / "relative.lock" 字样）
        assert shown not in str(error)
        assert shown not in repr(error)
        assert shown not in error.to_public()["message"]
        for word in ("global.lock", "relative.lock"):
            assert word not in error.to_public()["message"]
    # 拒绝发生在任何文件系统访问之前（cwd 不产生锁文件等副作用）
    assert not pathlib.Path("global.lock").exists()
    # 绝对路径构造不受影响
    assert GlobalWriteLock(tmp_path / "ok.lock").wait_seconds == 0.0


def test_timeout_rejects_overflowing_and_non_finite_values(tmp_path) -> None:
    """超大整数 / inf / nan / 非正值必须归一为稳定 invalid_timeout。"""
    lock_path = tmp_path / "global.lock"
    huge = 10**10000
    bad_values: list[object] = [
        huge,
        -huge,
        10**400,  # 超出 float 最大可表示范围
        -10**400,
        float("inf"),
        float("-inf"),
        float("nan"),
        0,
        0.0,
        -0.5,
        True,
        "5",
    ]
    for bad in bad_values:
        with pytest.raises(InvalidArgumentError) as exc_info:
            GlobalWriteLock(lock_path, timeout=bad)  # type: ignore[arg-type]
        error = exc_info.value
        assert error.code == ErrorCode.INVALID_ARGUMENT
        assert error.details == {"field": "timeout", "reason": "invalid_timeout"}
    # 巨大但可表示的正值合法，且内部归一为有限 float（绝不抛 OverflowError）
    assert GlobalWriteLock(lock_path, timeout=10**100).wait_seconds == 0.0
    assert GlobalWriteLock(lock_path, timeout=sys.maxsize).wait_seconds == 0.0
    assert GlobalWriteLock(lock_path, timeout=1.5).wait_seconds == 0.0
    # 非法超时构造不产生文件副作用
    assert not lock_path.exists()


def test_uncontended_acquire_release_and_object_reuse(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    lock = GlobalWriteLock(lock_path)
    for _ in range(3):  # 对象复用：多次 enter/exit
        with lock:
            assert lock.held
        assert not lock.held
    # 显式 acquire/release 对
    lock.acquire()
    assert lock.held
    lock.release()
    assert not lock.held
    # 锁文件已创建为常规文件且权限为 0o600
    info = lock_path.lstat()
    assert stat.S_ISREG(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o600


def test_enter_returns_self_with_finite_non_negative_wait_seconds(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    lock = GlobalWriteLock(lock_path)
    with lock as entered:
        assert entered is lock
        assert isinstance(lock.wait_seconds, float)
        assert math.isfinite(lock.wait_seconds)
        assert lock.wait_seconds >= 0.0
        assert lock.wait_seconds < 1.0  # 无竞争时接近 0
        first = lock.wait_seconds
    # 退出后仍可读，且为上次获取的值（有限非负）
    assert lock.wait_seconds == first
    assert 0.0 <= lock.wait_seconds < 1.0


def test_wait_seconds_clamped_when_monotonic_regresses(tmp_path, monkeypatch) -> None:
    """时钟负增量（结束早于开始）不得产生负 wait_seconds：防御性归零。"""
    lock_path = tmp_path / "global.lock"
    calls = {"n": 0}

    def fake_monotonic() -> float:
        calls["n"] += 1
        return 100.0 if calls["n"] == 1 else 99.0  # 结束时刻早于开始时刻

    monkeypatch.setattr(
        "commerce_ops.infrastructure.locking.global_write_lock.time.monotonic",
        fake_monotonic,
    )
    lock = GlobalWriteLock(lock_path)
    with lock:
        assert lock.wait_seconds == 0.0  # 不变量：非负
        assert math.isfinite(lock.wait_seconds)  # 不变量：有限


def test_wait_seconds_clamped_when_monotonic_returns_nan(tmp_path, monkeypatch) -> None:
    """monotonic 返回 nan 不得让 wait_seconds 成为 nan：防御性归零。"""
    lock_path = tmp_path / "global.lock"
    calls = {"n": 0}

    def fake_monotonic() -> float:
        calls["n"] += 1
        return 100.0 if calls["n"] == 1 else float("nan")

    monkeypatch.setattr(
        "commerce_ops.infrastructure.locking.global_write_lock.time.monotonic",
        fake_monotonic,
    )
    with GlobalWriteLock(lock_path) as lock:
        assert lock.wait_seconds == 0.0
        assert math.isfinite(lock.wait_seconds)
    # 真实时钟恢复后成功路径仍满足有限非负不变量
    with GlobalWriteLock(lock_path) as lock:
        assert math.isfinite(lock.wait_seconds) and lock.wait_seconds >= 0.0


def test_reentrant_same_instance_fails_closed(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    lock = GlobalWriteLock(lock_path)
    with lock:
        assert lock.held
        with pytest.raises(WriteLockError) as exc_info:
            lock.acquire()
        error = exc_info.value
        assert error.code == ErrorCode.INTERNAL_ERROR
        assert error.details == {"reason": REASON_REENTRANT}
        # 嵌套 with 进入同样被拒
        with pytest.raises(WriteLockError):
            with lock:
                raise AssertionError("reentrant enter must not succeed")
    # 外层退出后实例仍可复用
    with lock:
        assert lock.held


def test_release_without_hold_fails_closed(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    lock = GlobalWriteLock(lock_path)
    with pytest.raises(WriteLockError) as exc_info:
        lock.release()
    assert exc_info.value.details == {"reason": REASON_NOT_HELD}
    # 失败后上下文管理器仍可正常工作
    with lock:
        assert lock.held
    with pytest.raises(WriteLockError) as exc_info2:
        lock.release()
    assert exc_info2.value.details == {"reason": REASON_NOT_HELD}


def test_business_exception_releases_lock(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    lock = GlobalWriteLock(lock_path)
    with pytest.raises(RuntimeError, match="boom"):
        with lock:
            raise RuntimeError("boom")
    assert not lock.held
    # 同实例可重新获取；另一实例（同进程不同 fd）也能获取：无本进程残留锁
    with lock:
        assert lock.held
    other = GlobalWriteLock(lock_path)
    with other:
        assert other.held


def test_same_process_contention_wait_then_timeout_leaves_no_lock(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    holder = GlobalWriteLock(lock_path)
    with holder:
        waiter = GlobalWriteLock(lock_path, timeout=0.3)
        started = time.monotonic()
        with pytest.raises(WriteLockError) as exc_info:
            waiter.acquire()
        elapsed = time.monotonic() - started
        assert exc_info.value.details == {"reason": REASON_WAIT_TIMEOUT}
        assert elapsed >= 0.2  # 确实等待了有限时间
        assert not waiter.held
    # 持有者退出后：等待者实例可复用获取；全新实例也立即可获取（无残留 fd/锁）
    waiter.acquire()
    assert waiter.held
    waiter.release()
    fresh = GlobalWriteLock(lock_path)
    with fresh:
        assert fresh.held


def test_repeated_failed_acquires_leak_no_fds(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    holder = GlobalWriteLock(lock_path)
    with holder:
        for _ in range(5):
            waiter = GlobalWriteLock(lock_path, timeout=0.05)
            with pytest.raises(WriteLockError):
                waiter.acquire()
            assert not waiter.held
    # 全部失败后仍可正常获取
    with GlobalWriteLock(lock_path):
        pass


def test_cross_instance_sequential_mutual_exclusion(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    first = GlobalWriteLock(lock_path)
    second = GlobalWriteLock(lock_path)
    with first:
        # 同进程第二个 fd 与第一个 fd 互斥（flock 按打开文件描述独立）
        third = GlobalWriteLock(lock_path, timeout=0.15)
        with pytest.raises(WriteLockError) as exc_info:
            with third:
                raise AssertionError("must not enter while another instance holds")
        assert exc_info.value.details == {"reason": REASON_WAIT_TIMEOUT}
    with second:
        assert second.held


# ---------------------------------------------------------------- 安全与路径形态


def test_symlink_lock_file_rejected(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    target = tmp_path / "elsewhere"
    target.write_text("payload", encoding="utf-8")
    os.symlink(target, lock_path)
    with pytest.raises(WriteLockError) as exc_info:
        with GlobalWriteLock(lock_path):
            raise AssertionError("symlink lock file must be rejected")
    assert exc_info.value.details == {"reason": REASON_SYMLINK_LOCK_FILE}
    assert not lock_path.is_symlink() or target.read_text(encoding="utf-8") == "payload"
    # 悬挂符号链接同样拒绝
    dangling = tmp_path / "dangling.lock"
    os.symlink(tmp_path / "missing-target", dangling)
    with pytest.raises(WriteLockError) as exc_info2:
        with GlobalWriteLock(dangling):
            raise AssertionError("dangling symlink must be rejected")
    assert exc_info2.value.details == {"reason": REASON_SYMLINK_LOCK_FILE}


def test_symlink_replacing_lock_while_held_is_rejected(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    holder = GlobalWriteLock(lock_path)
    with holder:
        # 持锁期间把路径换成符号链接：新进入者必须拒绝而不是跟随
        os.unlink(lock_path)
        os.symlink(tmp_path / "elsewhere", lock_path)
        contender = GlobalWriteLock(lock_path, timeout=0.5)
        with pytest.raises(WriteLockError) as exc_info:
            contender.acquire()
        assert exc_info.value.details == {"reason": REASON_SYMLINK_LOCK_FILE}
        assert not contender.held


def test_directory_occupying_lock_path_rejected(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    lock_path.mkdir()
    with pytest.raises(WriteLockError) as exc_info:
        with GlobalWriteLock(lock_path):
            raise AssertionError("directory lock path must be rejected")
    assert exc_info.value.details == {"reason": REASON_LOCK_FILE_NOT_REGULAR}


def test_directory_replacing_lock_while_held_is_rejected(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    holder = GlobalWriteLock(lock_path)
    with holder:
        os.unlink(lock_path)
        lock_path.mkdir()
        contender = GlobalWriteLock(lock_path, timeout=0.5)
        with pytest.raises(WriteLockError) as exc_info:
            contender.acquire()
        assert exc_info.value.details == {"reason": REASON_LOCK_FILE_NOT_REGULAR}


def test_lock_parent_variants_rejected(tmp_path) -> None:
    # 父目录缺失
    missing = tmp_path / "no-such-dir" / "global.lock"
    with pytest.raises(WriteLockError) as exc_info:
        with GlobalWriteLock(missing):
            raise AssertionError("missing parent must be rejected")
    assert exc_info.value.details == {"reason": REASON_LOCK_PARENT_MISSING}
    # 父路径是普通文件
    parent_file = tmp_path / "parent-is-file"
    parent_file.write_text("x", encoding="utf-8")
    under_file = parent_file / "global.lock"
    with pytest.raises(WriteLockError) as exc_info2:
        with GlobalWriteLock(under_file):
            raise AssertionError("file parent must be rejected")
    assert exc_info2.value.details == {"reason": REASON_LOCK_PARENT_NOT_DIRECTORY}
    # 父目录是符号链接
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    link_parent = tmp_path / "link-parent"
    os.symlink(real_parent, link_parent)
    with pytest.raises(WriteLockError) as exc_info3:
        with GlobalWriteLock(link_parent / "global.lock"):
            raise AssertionError("symlink parent must be rejected")
    assert exc_info3.value.details == {"reason": REASON_SYMLINK_LOCK_PARENT}


def test_lock_file_permissions_restricted(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    # 预先放宽权限创建：进入后必须被收紧到 0o600
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    os.close(fd)
    assert stat.S_IMODE(lock_path.lstat().st_mode) == 0o644
    lock = GlobalWriteLock(lock_path)
    with lock:
        assert stat.S_IMODE(lock_path.lstat().st_mode) == 0o600
    assert stat.S_IMODE(lock_path.lstat().st_mode) == 0o600


def test_acquire_fails_closed_when_directory_not_writable(tmp_path) -> None:
    if os.geteuid() == 0:
        pytest.skip("running as root: permission checks do not apply")
    lock_path = tmp_path / "readonly" / "global.lock"
    lock_path.parent.mkdir()
    os.chmod(lock_path.parent, 0o500)
    try:
        with pytest.raises(WriteLockError) as exc_info:
            with GlobalWriteLock(lock_path):
                raise AssertionError("must not acquire inside read-only directory")
        assert exc_info.value.details == {"reason": REASON_LOCK_OPERATION_FAILED}
        assert isinstance(exc_info.value.__cause__, OSError)
    finally:
        os.chmod(lock_path.parent, 0o700)
    # 权限恢复后可正常获取：失败未遗留任何锁/状态
    with GlobalWriteLock(lock_path):
        pass


def test_unsafe_replacement_during_acquisition_detected(tmp_path, monkeypatch) -> None:
    lock_path = tmp_path / "global.lock"
    replacement = tmp_path / "replacement"
    replacement.write_text("replacement-inode", encoding="utf-8")
    real_flock = fcntl.flock
    swapped = False

    def swap_after_first_success(fd: int, operation: int) -> None:
        nonlocal swapped
        real_flock(fd, operation)
        if not swapped and operation & fcntl.LOCK_EX:
            swapped = True
            os.replace(replacement, lock_path)  # 在 flock 成功与身份校验之间换 inode

    monkeypatch.setattr("commerce_ops.infrastructure.locking.global_write_lock.fcntl.flock", swap_after_first_success)
    lock = GlobalWriteLock(lock_path, timeout=1.0)
    with pytest.raises(WriteLockError) as exc_info:
        lock.acquire()
    assert exc_info.value.details == {"reason": REASON_LOCK_FILE_REPLACED}
    assert not lock.held
    # 失败后路径是新的常规文件：全新实例可获取（无残留锁/fd）
    assert stat.S_ISREG(lock_path.lstat().st_mode)
    with GlobalWriteLock(lock_path):
        pass


# ---------------------------------------------------------------- 公开错误安全


def test_public_errors_never_leak_path_or_underlying_repr(tmp_path) -> None:
    path_text = str(tmp_path)
    cases: list[WriteLockError] = []

    lock = GlobalWriteLock(tmp_path / "reentrant.lock")
    with lock:
        try:
            lock.acquire()
        except WriteLockError as exc:  # noqa: PERF203
            cases.append(exc)
    os.symlink(tmp_path / "target", tmp_path / "symlink.lock")
    try:
        with GlobalWriteLock(tmp_path / "symlink.lock"):
            raise AssertionError
    except WriteLockError as exc:
        cases.append(exc)
    lock_path_dir = tmp_path / "as-dir.lock"
    lock_path_dir.mkdir()
    try:
        with GlobalWriteLock(lock_path_dir):
            raise AssertionError
    except WriteLockError as exc:
        cases.append(exc)
    holder = GlobalWriteLock(tmp_path / "timeout.lock")
    with holder:
        try:
            GlobalWriteLock(tmp_path / "timeout.lock", timeout=0.05).acquire()
        except WriteLockError as exc:
            cases.append(exc)
    assert len(cases) == 4
    for error in cases:
        assert isinstance(error, WriteLockError)
        assert path_text not in str(error)
        assert path_text not in repr(error)
        assert path_text not in error.to_public()["message"]
        # 不泄漏底层异常类型/repr（类名本身含 "Error"，故只查底层类型与调用形态）
        for marker in ("OSError", "FileNotFoundError", "PermissionError", "Traceback", "  File "):
            assert marker not in str(error)
            assert marker not in repr(error)
        # details 只含稳定 reason
        assert set(error.details) == {"reason"}
        assert isinstance(error.details["reason"], str) and error.details["reason"]
        assert "reason" in error.to_public()["details"]


def test_reentrant_error_message_is_stable_and_contains_no_path(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    lock = GlobalWriteLock(lock_path)
    with lock:
        with pytest.raises(WriteLockError) as exc_info:
            lock.acquire()
    # 再次确认跨两种错误展示均稳定（不依赖构造参数）
    error = exc_info.value
    assert str(error) == str(error)  # 确定性
    assert str(error) == "the global write lock is already held by this instance"
    assert repr(error) == 'WriteLockError(message=\'the global write lock is already held by this instance\')'
    assert str(tmp_path) not in repr(error)


# ---------------------------------------------------------------- 真实子进程竞争


def test_cross_process_waits_then_enters_after_release(tmp_path) -> None:
    """第二进程在首进程持锁时不能进入，首进程释放后成功进入并记录正等待时间。"""
    lock_path = tmp_path / "global.lock"
    holder = GlobalWriteLock(lock_path)
    proc: subprocess.Popen[str] | None = None
    try:
        with holder:
            proc, started, result = _spawn_child(tmp_path, "hold", lock_path, hold=0.2)
            _wait_for_file(started)
            time.sleep(0.25)  # 子进程此刻已阻塞在 flock 上
            assert not result.exists(), "second process entered while first still holds"
            assert proc.poll() is None, "child exited while parent still holds the lock"
        # 首进程已释放：子进程应在有界时间内进入
        _wait_for_file(result)
        wait = float(result.read_text(encoding="utf-8").strip())
        assert wait > 0.05, f"contended wait must be positive, got {wait}"
        assert proc.wait(timeout=5.0) == 0
        proc = None
    finally:
        _terminate(proc)


def test_cross_process_waiter_times_out_cleanly(tmp_path) -> None:
    """第二进程在首进程长时间持锁时有限等待后干净超时（退出码 3，无残留）。"""
    lock_path = tmp_path / "global.lock"
    holder = GlobalWriteLock(lock_path)
    proc: subprocess.Popen[str] | None = None
    try:
        with holder:
            proc, started, result = _spawn_child(
                tmp_path, "acquire_or_timeout", lock_path, timeout=0.3
            )
            _wait_for_file(started)
            time.sleep(0.15)
            assert not result.exists()
            assert proc.poll() is None
            assert proc.wait(timeout=8.0) == 3
            assert result.read_text(encoding="utf-8").strip() == "timeout"
            proc = None
        # 首进程释放后锁可正常被全新进程获取
        with GlobalWriteLock(lock_path):
            pass
    finally:
        _terminate(proc)


def test_two_child_processes_serialize_without_deadlock_or_zombies(tmp_path) -> None:
    lock_path = tmp_path / "global.lock"
    first_proc, first_started, first_result = _spawn_child(
        tmp_path, "hold", lock_path, hold=0.2
    )
    second_proc, second_started, second_result = _spawn_child(
        tmp_path, "hold", lock_path, hold=0.2
    )
    try:
        _wait_for_file(first_started)
        _wait_for_file(second_started)
        _wait_for_file(first_result)
        _wait_for_file(second_result)
        # 两个进程都成功进入且退出（flock 串行化，无死锁）
        assert first_proc.wait(timeout=8.0) == 0
        assert second_proc.wait(timeout=8.0) == 0
        first_wait = float(first_result.read_text(encoding="utf-8").strip())
        second_wait = float(second_result.read_text(encoding="utf-8").strip())
        for value in (first_wait, second_wait):
            assert value >= 0.0 and math.isfinite(value)
        # 至少一个进程经历了真实等待（两者都写 result 前不可能同时持锁）
        assert first_wait > 0.0 or second_wait > 0.0
        assert not first_proc.poll() and not second_proc.poll()
    finally:
        _terminate(first_proc)
        _terminate(second_proc)


def test_lock_released_after_holder_process_is_killed(tmp_path) -> None:
    """持有进程被 SIGTERM/SIGKILL 后，内核自动释放 flock，新进程立即可获取。"""
    lock_path = tmp_path / "global.lock"
    proc: subprocess.Popen[str] | None = None
    try:
        proc, started, result = _spawn_child(tmp_path, "hold", lock_path, hold=30.0)
        _wait_for_file(started)
        _wait_for_file(result)  # 子进程已进入临界区
        assert float(result.read_text(encoding="utf-8").strip()) >= 0.0
        _terminate(proc)  # 杀掉持锁进程
        proc = None
        # 有界时间内可重新获取：内核已释放 flock，无陈旧锁
        with GlobalWriteLock(lock_path, timeout=3.0):
            pass
    finally:
        _terminate(proc)
