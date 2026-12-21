"""只合并同时启动时重叠的 SQLite 完整性扫描。没有落盘结果或有效期。"""
from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
import errno
import os
import socket
import stat
import struct
import sys


def _identity(path: str) -> tuple | None:
    # 有活动日志时不能单凭主文件身份判断 SQLite 视图。
    try:
        for suffix in ("-wal", "-journal"):
            try:
                os.lstat(path + suffix)
            except FileNotFoundError:
                continue
            return None
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode):
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except OSError:
        pass
    return None


def _address(identity: tuple) -> bytes | None:
    if not sys.platform.startswith("linux") or not hasattr(socket, "SO_PEERCRED"):
        return None
    key = sha256(repr((os.geteuid(), __file__, identity)).encode()).hexdigest()
    return b"\0commerce-ops-integrity-v1-" + key.encode()


def _same_user(peer: socket.socket) -> bool:
    credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    return struct.unpack("iII", credentials)[1] == os.geteuid()


def scan(path: str, check: Callable[[], bool | None]) -> bool | None:
    """仅接受同一服务用户在本次重叠扫描完成后发出的成功信号。"""
    identity = _identity(path)
    address = _address(identity) if identity else None
    if address is None:
        return check()
    try:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError:
        return check()
    with listener:
        try:
            listener.bind(address)
            listener.listen(4)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                try:
                    listener.settimeout(180)
                    listener.connect(address)
                    if (_same_user(listener) and listener.recv(1) == b"1"
                            and _identity(path) == identity):
                        return True
                except OSError:
                    pass
            return check()

        result = check()
        if result is True and _identity(path) == identity:
            try:
                listener.setblocking(False)
                # 只通知已排队的启动进程。关闭监听即销毁 Linux 抽象地址。
                for _ in range(4):
                    peer, _ = listener.accept()
                    with peer:
                        peer.setblocking(False)
                        if _same_user(peer):
                            peer.sendall(b"1")
            except OSError:
                pass
        return result
