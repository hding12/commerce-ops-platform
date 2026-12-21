"""实时系统健康事实采集（S7-05A；``infrastructure.system``）。

实现 ``application.system.write_authorization.RuntimeHealthSource``：从真实
数据根 / SQLite / 全局写锁**实时**采集 enable-writes 前置核验所需的只读健康
事实（``RuntimeHealth``）。全部为原始事实（版本号/计数/布尔），结论判定由
``WriteAuthorizationService`` 完成；任何读取失败都以 ``None``（不可判定）
返回，绝不猜测为健康。

覆盖（对齐 S7-03 合同 §5.4「完整性」与本任务验收边界）：

- ``layout_safe``：受管目录（DataPaths.managed_dirs）形态——缺失/符号链接/
  非目录 → False；探测 IO 失败 → None。
- ``schema_current`` / ``database_version`` / ``registry_version``：数据库
  迁移台账尾版与软件迁移注册表是否一致（注册表从 ``migrations.get_migrations``
  派生；一致性判定由服务完成）。
- ``integrity_ok`` / ``foreign_keys_ok``：只读 ``PRAGMA integrity_check`` 与
  ``PRAGMA foreign_key_check``（失败 → None，fail-closed）。
- ``pending_journal_count`` / ``needs_review_journal_count``：mutation_journal
  遗留 pending / needs_review 计数（读取失败 → None）。
- ``write_lock_free``：全局写锁（``<db>.lock``）非阻塞 flock 探测——锁文件缺失
  = 空闲 True；被其它进程持有 = False；锁路径被符号链接/目录占位替换或不可
  打开探测 = None（不可判定，fail-closed）；本探测**不创建锁文件**。

本模块只读、零写副作用；不读取 env/secrets/正式业务内容。
"""

from __future__ import annotations

import errno
import fcntl
import os
import stat

from . import startup_integrity

from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.system.write_authorization import (
    RuntimeHealth,
    RuntimeHealthSource,
)
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.migrations import get_migrations

_LOCK_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _probe_lock_free(lock_path: str) -> bool | None:
    """非阻塞 flock 探测全局写锁（不创建文件）；True=空闲，False=被占用，
    None=不可判定（路径被替换/不可读）。"""
    try:
        os.lstat(lock_path)
    except FileNotFoundError:
        return True  # 锁文件不存在 → 无活动锁
    except OSError:
        return None
    try:
        fd = os.open(lock_path, _LOCK_FLAGS)
    except FileNotFoundError:
        return True  # 竞态删除 → 视为空闲
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            return None  # 锁路径被符号链接/目录占位替换 → 不可判定
        return None
    try:
        try:
            info = os.fstat(fd)
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return False  # 被另一进程持有
            return None  # EINTR 等 → 不可判定
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class RuntimeHealthSource:
    """真实健康事实采集（构造零副作用；``snapshot()`` 每次实时采集）。"""

    def __init__(
        self,
        *,
        database: SQLiteDatabase,
        lock_path: str,
        managed_dirs: tuple[str, ...],
        startup: bool = False,
    ) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        if not isinstance(lock_path, str) or not lock_path:
            raise TypeError("lock_path must be a non-empty string")
        if not isinstance(managed_dirs, tuple) or not managed_dirs:
            raise TypeError("managed_dirs must be a non-empty tuple")
        self._startup = startup
        self._database = database
        self._lock_path = lock_path
        self._managed_dirs = managed_dirs
        registry = get_migrations()
        self._registry_version = registry[-1].version

    # ------------------------------------------------------------ snapshot

    def snapshot(self) -> RuntimeHealth:
        layout_safe = self._layout_safe()
        db_version = self._database_version()
        registry = self._registry_version
        # 数据库文件缺失时业务检查全部不可判定（fail-closed，绝不创建/触碰文件）。
        db_missing = not os.path.isfile(self._database.path)
        return RuntimeHealth(
            schema_current=(
                True if db_version is not None and db_version == registry else (False if db_version is not None else None)
            ),
            database_version=db_version,
            registry_version=registry,
            layout_safe=layout_safe,
            integrity_ok=None if db_missing else (
                startup_integrity.scan(self._database.path, self._integrity_ok)
                if self._startup else self._integrity_ok()
            ),
            foreign_keys_ok=None if db_missing else self._foreign_keys_ok(),
            pending_journal_count=None if db_missing else self._journal_count("pending"),
            needs_review_journal_count=None if db_missing else self._journal_count("needs_review"),
            write_lock_free=_probe_lock_free(self._lock_path),
        )

    # ------------------------------------------------------------ 内部

    def _layout_safe(self) -> bool | None:
        """受管目录形态：任何缺失/符号链接/非目录 → False；探测失败 → None。"""
        saw_io_error = False
        for directory in self._managed_dirs:
            try:
                info = os.lstat(directory)
            except FileNotFoundError:
                return False
            except OSError:
                saw_io_error = True
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                return False
        return None if saw_io_error else True

    def _database_version(self) -> int | None:
        try:
            return self._database.schema_version()
        except CommerceOpsError:
            return None

    def _integrity_ok(self) -> bool | None:
        try:
            issues = self._database.integrity_check()
        except CommerceOpsError:
            return None
        return len(issues) == 1 and issues[0].detail == "ok"

    def _foreign_keys_ok(self) -> bool | None:
        try:
            violations = self._database.foreign_key_check()
        except CommerceOpsError:
            return None
        return not violations

    def _journal_count(self, status: str) -> int | None:
        try:
            conn = self._database.connect()
        except Exception:  # noqa: BLE001 —— 只读探测：不可判定 → fail-closed
            return None
        try:
            row = conn.execute(
                "SELECT count(*) FROM mutation_journal WHERE status = ?", (status,)
            ).fetchone()
            return int(row[0]) if row is not None else 0
        except Exception:  # noqa: BLE001 —— 只读探测：不可判定 → fail-closed
            return None
        finally:
            conn.close()
