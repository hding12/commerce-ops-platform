"""users.caddy snippet 存储（S7-01a6a；``infrastructure.caddy``）。

实现 ``application.system.user_management`` 冻结的 ``CaddyUsersStore`` Port：
平台 Caddy Basic Auth ``users.caddy`` 凭据片段文件的确定性读写与恢复。冻结
文件语法（S7-01 合同）：

- 文件内容 = 若干行 ``<username> <hash>``（单个空格分隔），**按 username 字节
  升序**（确定性排序），**无注释/无空行/无其它内容**；行只允许冻结 username
  规则（``^[A-Za-z0-9._-]{1,64}$``）与受限单行 hash token
  （``application.system.user_management.clean_hash_token``）；每个 username 至多
  一行。
- 空文件（0 字节）合法 = 无凭据行；多行注入 / 未知格式 / 乱序 / 重复行 /
  非 UTF-8 / 宽权限 / 符号链接一律 fail-closed（稳定 ``ConfigurationError``，
  不回显内容）。
- 写入固定为 0640，**同目录原子 replace + fsync**（文件与父目录），绝不留下
  半成品；hash/密码从不写入 SQLite（本模块只操作 snippet 文件）。
- ``restore(snapshot)`` 按字节确定性恢复（原缺失则删除回），供可恢复事务的
  补偿恢复使用。

本模块直接复用 ``infrastructure.paths`` 已验证的原子写/目录 fsync syscall
纪律；不读取环境变量、不执行真实 Caddy、不触碰正式运行态。
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Sequence

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.application.system.user_management import (
    SnippetRow,
    SnippetSnapshot,
    canonical_rows,
    is_valid_hash_token,
)
from commerce_ops.infrastructure.paths import (
    atomic_write_bytes,
    fsync_directory,
    read_regular_file,
)

# users.caddy 固定权限（root:commerce-ops 属主由安装层保证；本模块不校验属主）。
SNIPPET_FILE_MODE = 0o640

# 宽权限掩码：拒绝 属主可执行 / 组写与组执行 / 其它用户任何权限。
_WIDE_MODE_MASK = 0o137


# 稳定 details reason（本模块冻结；新增须 Codex 审核）。
REASON_DIRECTORY_MISSING = "user_snippet_directory_missing"
REASON_DIRECTORY_SYMLINK = "user_snippet_directory_symlink"
REASON_SYMLINK = "user_snippet_symlink"
REASON_NOT_REGULAR = "user_snippet_not_regular"
REASON_WIDE_PERMISSIONS = "user_snippet_wide_permissions"
REASON_INVALID_FORMAT = "user_snippet_invalid_format"
REASON_IO = "user_snippet_io"


def _config_error(reason: str, message: str) -> ConfigurationError:
    return ConfigurationError(message, details={"reason": reason})


# ---------------------------------------------------------------------------
# 纯文本语法（确定性；文件内容与行解析共用同一规范）
# ---------------------------------------------------------------------------


def render_snippet(rows: Sequence[SnippetRow]) -> bytes:
    """把行序列渲染为规范文件字节（按 username 升序；行尾单个换行）。"""
    canonical = canonical_rows(rows)
    return "".join(f"{row.username} {row.hash}\n" for row in canonical).encode(
        "ascii"
    )


def parse_snippet_bytes(data: bytes) -> tuple[SnippetRow, ...]:
    """严格解析文件字节为规范行元组（未知格式 → ConfigurationError）。

    - 空文件（0 字节）= 无凭据行。
    - 非 UTF-8/ASCII、多行注入、空行、注释、多余空白、非法 username/hash、
      乱序或重复行一律拒绝（``user_snippet_invalid_format``），不回显内容。
    """
    if data == b"":
        return ()
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError as exc:
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet is not valid ASCII text"
        ) from exc
    if not text.endswith("\n"):
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet must end with a newline"
        )
    body = text[:-1]
    if not body:
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet must not be blank lines"
        )
    rows: list[SnippetRow] = []
    for line in body.split("\n"):
        _parse_snippet_line(line, rows)
    return tuple(rows)


def _parse_snippet_line(line: str, rows: list[SnippetRow]) -> None:
    """解析单行 ``username hash``（单空格）；非法/重复/乱序 → fail-closed。"""
    if not line:
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet must not contain blank lines"
        )
    if "  " in line or line.startswith(" ") or line.endswith(" "):
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet contains invalid spacing"
        )
    username_part, separator, hash_part = line.partition(" ")
    if not separator or not username_part or not hash_part:
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet contains an invalid row"
        )
    if " " in hash_part:
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet contains an invalid hash"
        )
    if not is_valid_hash_token(hash_part):
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet contains an invalid hash"
        )
    try:
        row = SnippetRow(username_part, hash_part)
    except InvalidArgumentError as exc:
        raise _config_error(
            REASON_INVALID_FORMAT, "the users snippet contains an invalid row"
        ) from exc
    if rows and rows[-1].username >= row.username:
        # 文件必须确定性排序且不得重复（>= 覆盖重复与乱序两种损坏）。
        raise _config_error(
            REASON_INVALID_FORMAT,
            "the users snippet rows must be unique and sorted by username",
        )
    rows.append(row)


# ---------------------------------------------------------------------------
# 文件路径安全（lstat 分类；读取再以 O_NOFOLLOW 打开防换链竞态）
# ---------------------------------------------------------------------------


def _lstat_or_none(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _config_error(REASON_IO, "the users snippet is not accessible") from exc


def _require_regular_file(info: os.stat_result) -> None:
    """分类结果必须是常规文件（符号链接/目录/设备 → fail-closed）。"""
    if stat.S_ISLNK(info.st_mode):
        raise _config_error(
            REASON_SYMLINK, "refusing to use a symbolic link as the users file"
        )
    if not stat.S_ISREG(info.st_mode):
        raise _config_error(
            REASON_NOT_REGULAR, "the users file entry is not a regular file"
        )
    if info.st_mode & _WIDE_MODE_MASK:
        raise _config_error(
            REASON_WIDE_PERMISSIONS,
            "the users file permissions are too permissive",
        )


def _require_directory(path: str) -> None:
    """父目录必须存在且为真实目录（非符号链接）。"""
    info = _lstat_or_none(path)
    if info is None:
        raise _config_error(
            REASON_DIRECTORY_MISSING, "the users snippet directory does not exist"
        )
    if stat.S_ISLNK(info.st_mode):
        raise _config_error(
            REASON_DIRECTORY_SYMLINK,
            "refusing to use a symbolic link as the users directory",
        )
    if not stat.S_ISDIR(info.st_mode):
        raise _config_error(
            REASON_DIRECTORY_MISSING, "the users snippet directory is invalid"
        )


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


class CaddyUsersStore:
    """``CaddyUsersStore`` Port 的 users.caddy 文件实现。

    构造只接受显式文件路径（词法校验：非空、无控制字符）；错误消息不含路径值。
    读/写/恢复都在文件同目录原子完成（0640，replace + fsync），拒绝符号链接/
    未知格式/多行注入/宽权限（fail-closed，稳定 ``ConfigurationError``）。
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        if isinstance(path, os.PathLike):
            path = os.fspath(path)
        if not isinstance(path, str):
            raise _config_error(
                REASON_IO, "a users snippet file path is required"
            )
        stripped = path.strip()
        if not stripped:
            raise _config_error(
                REASON_IO, "a users snippet file path is required"
            )
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
            raise _config_error(
                REASON_IO, "the users snippet file path is invalid"
            )
        self._path = stripped

    @property
    def path(self) -> str:
        return self._path

    # ------------------------------------------------------------ 读取

    def snapshot(self) -> SnippetSnapshot:
        """确定性读取当前文件（存在/缺失、规范行、内容 SHA-256）。

        缺失文件 → ``present=False``（首次 add 之前的合法状态）；符号链接 /
        宽权限 / 非规范格式 → fail-closed ``ConfigurationError``。
        """
        info = _lstat_or_none(self._path)
        if info is None:
            return SnippetSnapshot(present=False, rows=(), sha256="")
        _require_regular_file(info)
        data = read_regular_file(self._path)  # O_NOFOLLOW，防换链竞态
        rows = parse_snippet_bytes(data)
        return SnippetSnapshot(
            present=True,
            rows=rows,
            sha256=hashlib.sha256(data).hexdigest(),
        )

    # ------------------------------------------------------------ 写入

    def write_rows(self, rows: Sequence[SnippetRow]) -> None:
        """把候选行**原子**写入（同目录 replace + fsync，0640）。

        输入行会被规范化为确定性排序；任何失败不留下半成品（目标保持旧完整或
        新完整内容）。父目录缺失/符号链接、目标为符号链接/目录 → fail-closed。
        """
        content = render_snippet(rows)
        self._write_bytes(content)

    def restore(self, snapshot: SnippetSnapshot) -> None:
        """把文件原子恢复到给定快照（原缺失则删除回；字节确定性）。

        供可恢复事务的补偿恢复使用：恢复后 ``snapshot()`` 的 SHA-256 与给定
        快照一致（``present=False`` 时文件再次缺失）。
        """
        if not isinstance(snapshot, SnippetSnapshot):
            raise TypeError("snapshot must be a SnippetSnapshot")
        if snapshot.present:
            self._write_bytes(render_snippet(snapshot.rows))
        else:
            self._remove_if_present()

    # ------------------------------------------------------------ 内部

    def _write_bytes(self, content: bytes) -> None:
        parent = os.path.dirname(self._path) or "."
        _require_directory(parent)
        info = _lstat_or_none(self._path)
        if info is not None:
            _require_regular_file(info)  # 拒绝符号链接/目录目标
        try:
            atomic_write_bytes(
                self._path, content, mode=SNIPPET_FILE_MODE
            )
            # 免除 umask 干扰：落位后显式固定 0640（内容已完成原子替换）。
            os.chmod(self._path, SNIPPET_FILE_MODE)
        except ConfigurationError:
            raise
        except OSError as exc:
            raise _config_error(
                REASON_IO, "failed to write the users snippet file"
            ) from exc

    def _remove_if_present(self) -> None:
        parent = os.path.dirname(self._path) or "."
        info = _lstat_or_none(self._path)
        if info is None:
            return
        _require_regular_file(info)
        try:
            os.unlink(self._path)
            fsync_directory(parent)
        except OSError as exc:
            raise _config_error(
                REASON_IO, "failed to remove the users snippet file"
            ) from exc
