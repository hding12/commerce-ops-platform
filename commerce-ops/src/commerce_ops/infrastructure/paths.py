"""统一数据根真实布局、符号链接防护与原子写原语（S1-03；V2 4.2 / 16.2）。

角色与边界：

- ``DataPaths`` 把**已校验**的 ``RuntimeConfig`` 展开为唯一真实布局：在真实
  data_root（``os.path.realpath`` 解析后）下固定为 ``db/commerce-ops.sqlite3``、
  ``revisions``、``media-blobs``、``staging/revisions``、``staging/intake``。构造与只读属性
  **零文件系统写副作用**；目录由显式 ``initialize()`` 创建（幂等、限制性权限 ``0o700``、创建后
  fsync 父目录）。``intake_session_root`` 只做会话 token 校验与路径解析，**不创建目录**。
  本模块**从不创建或写入 secrets_root**。
- 真实路径再次校验：构造时解析 data_root / secrets_root 的真实路径，解析后相同或
  相互嵌套一律 fail-closed（``ConfigurationError``）；``require_ready`` 与目录创建
  前再次 lstat：受管根与受管后代**不得是符号链接**，不得出现文件占位；repo 使用的
  每个目标路径都经 ``require_within`` 确认解析结果保持在真实 data_root 内。
- 原子写原语：目标**同目录**创建 ``O_EXCL|O_NOFOLLOW`` 临时文件，完整写入 +
  ``fsync`` 文件与父目录，``os.replace`` 原子落位；``replace`` 前的失败清理临时文件
  且不覆盖旧目标，``replace`` 成功后的父目录 fsync 失败则新完整内容已落位（错误照常
  上抛；读取面只能看到旧完整或新完整目标，绝不半成品）。目录级原子安装（stage / promote 的临时目录整体 rename）由调用方用
  ``make_private_temp_directory`` + 本模块原语组装。
- 路径组件校验：``validate_single_component`` 使 product_key / revision_id 可作为
  单路径组件使用（拒绝空值、``.``/``..``、``/``、``\\``、控制字符、非 ASCII 与超长）；
  ``validate_opaque_ref`` 按合同不透明 token 模式校验 payload_ref。

公开错误不携带路径或输入值：只含稳定 message + 稳定 details reason。本模块只使用
Python 标准库。
"""

from __future__ import annotations

import os
import re
import secrets
import stat
import tempfile

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.config import RuntimeConfig

# 真实布局（相对真实 data_root 的固定相对路径；V2 6.3 / 10.1 / 4.2）
DB_RELATIVE = os.path.join("db", "commerce-ops.sqlite3")
REVISIONS_RELATIVE = "revisions"
MEDIA_BLOBS_RELATIVE = "media-blobs"
STAGING_RELATIVE = "staging"
STAGING_REVISIONS_RELATIVE = os.path.join(STAGING_RELATIVE, "revisions")
STAGING_INTAKE_RELATIVE = os.path.join(STAGING_RELATIVE, "intake")

# initialize() 创建的全部受管目录（相对真实 data_root）
_MANAGED_DIR_RELATIVES: tuple[str, ...] = (
    os.path.dirname(DB_RELATIVE),  # db
    REVISIONS_RELATIVE,
    MEDIA_BLOBS_RELATIVE,
    STAGING_RELATIVE,
    STAGING_REVISIONS_RELATIVE,
    STAGING_INTAKE_RELATIVE,
)

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_MAX_PATH_COMPONENT_LENGTH = 200

# 稳定 details reason（本层冻结；新增须 Codex 审核）
REASON_NOT_INITIALIZED = "not_initialized"
REASON_INVALID_RELATIVE = "invalid_relative"
REASON_SYMLINK_MANAGED_DIR = "symlink_managed_dir"
REASON_NOT_A_DIRECTORY = "not_a_directory"
REASON_UNSAFE_DESTINATION = "unsafe_destination"
REASON_UNSAFE_DIRECTORY = "unsafe_directory"
REASON_PATH_ESCAPE = "path_escape"
REASON_STORAGE_FAILURE = "storage_failure"
REASON_INVALID_PATH_COMPONENT = "invalid_path_component"
REASON_TOO_LONG = "too_long"

_OPAQUE_TOKEN_RE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$"


def _storage_failure() -> CommerceOpsError:
    return CommerceOpsError(
        "filesystem storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": REASON_STORAGE_FAILURE},
    )


def _is_within_or_equal(base: str, candidate: str) -> bool:
    """``candidate`` 词法上等于 ``base`` 或位于其下。"""
    return candidate == base or candidate.startswith(base + os.sep)


# ---------------------------------------------------------------- DataPaths


class DataPaths:
    """数据根真实布局的不可变展开（构造与属性零写副作用；显式 initialize()）。

    只接受 ``RuntimeConfig``（其词法校验在构造 DataPaths 前已完成）；构造时对
    data_root / secrets_root 解析真实路径并再次做相同/嵌套 fail-closed 检查，
    防止符号链接别名绕过词法校验。托管布局固定且只位于真实 data_root 之下；
    secrets_root 只在构造期被解析（realpath），从不被创建或写入。
    """

    __slots__ = ("_config", "_real_data_root", "_real_secrets_root")

    def __init__(self, config: RuntimeConfig) -> None:
        if not isinstance(config, RuntimeConfig):
            raise TypeError("config must be a RuntimeConfig instance")
        real_data = os.path.realpath(config.data_root)
        real_secrets = os.path.realpath(config.secrets_root)
        if real_data == real_secrets:
            raise ConfigurationError(
                "COMMERCE_OPS_DATA_ROOT and COMMERCE_OPS_SECRETS_ROOT resolve to the same real directory",
                details={"reason": "identical"},
            )
        if _is_within_or_equal(real_data, real_secrets) or _is_within_or_equal(
            real_secrets, real_data
        ):
            raise ConfigurationError(
                "COMMERCE_OPS_DATA_ROOT and COMMERCE_OPS_SECRETS_ROOT resolve to nested real directories",
                details={"reason": "nested"},
            )
        self._config = config
        self._real_data_root = real_data
        self._real_secrets_root = real_secrets

    # ---- 词法视图（来自 RuntimeConfig，未解析符号链接） ----

    @property
    def data_root(self) -> str:
        """规范化绝对词法 data_root（与 RuntimeConfig 一致；不做解析）。"""
        return self._config.data_root

    @property
    def secrets_root(self) -> str:
        return self._config.secrets_root

    # ---- 真实路径视图（构造时解析） ----

    @property
    def real_data_root(self) -> str:
        return self._real_data_root

    @property
    def real_secrets_root(self) -> str:
        return self._real_secrets_root

    # ---- 固定托管布局（全部位于真实 data_root 之下） ----

    @property
    def db_path(self) -> str:
        """SQLite 数据库文件真实路径（``<real_data_root>/db/commerce-ops.sqlite3``）。"""
        return os.path.join(self._real_data_root, DB_RELATIVE)

    @property
    def revisions_root(self) -> str:
        """权威 Revision 根：``revisions/<product_key>/<revision_id>/{product.json, media-manifest.json}``。"""
        return os.path.join(self._real_data_root, REVISIONS_RELATIVE)

    @property
    def media_blobs_root(self) -> str:
        """媒体 Blob 内容寻址根：``media-blobs/<sha256>``。"""
        return os.path.join(self._real_data_root, MEDIA_BLOBS_RELATIVE)

    @property
    def staging_revisions_root(self) -> str:
        """Revision 暂存根：``staging/revisions/<payload_ref>/``（非权威）。"""
        return os.path.join(self._real_data_root, STAGING_REVISIONS_RELATIVE)

    @property
    def intake_staging_root(self) -> str:
        """Intake 会话暂存根：``staging/intake/``（非权威；子目录按 session_id 命名）。"""
        return os.path.join(self._real_data_root, STAGING_INTAKE_RELATIVE)

    def intake_session_root(self, session_id: object) -> str:
        """安全解析单个 Intake Session 的暂存目录真实路径 ``staging/intake/<session_id>``。

        ``session_id`` 按既有不透明 token 规则（``validate_opaque_ref``，模式
        ``^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$``）校验：拒绝路径分隔符（``/`` ``\\`` ``:``）、
        点段/目录遍历形态、空白、控制字符、非 ASCII 与超长值；``.`` / ``..`` 因不以字母数字
        开头而天然被拒。本方法只做校验与路径拼接，**不创建目录、零写副作用**；目录由调用方在
        具备受管布局后显式创建。公开错误（``invalid_argument``）不回显输入值或任何真实路径。
        """
        token = validate_opaque_ref(session_id, field="session_id")
        return os.path.join(
            self._real_data_root, STAGING_INTAKE_RELATIVE, token
        )

    @property
    def managed_dirs(self) -> tuple[str, ...]:
        """initialize() 管理的全部目录真实路径（db、revisions、media-blobs、staging、staging/revisions、staging/intake）。"""
        return tuple(os.path.join(self._real_data_root, rel) for rel in _MANAGED_DIR_RELATIVES)

    # ---- 初始化与就绪检查 ----

    def initialize(self) -> None:
        """显式创建 data_root 与全部受管目录（幂等）。

        - 逐级创建缺失目录（``0o700``，受 umask 收紧）；已存在的组件必须是真实目录，
          符号链接 / 文件占位一律 fail-closed（``ConfigurationError``）。
        - 每个新目录创建后 fsync 其父目录；重复 initialize 幂等且不触碰已有内容。
        - 绝不创建或写入 secrets_root。
        """
        _ensure_directory_tree(self._real_data_root, mode=_DIR_MODE)
        for relative in _MANAGED_DIR_RELATIVES:
            _ensure_directory_tree(os.path.join(self._real_data_root, relative), mode=_DIR_MODE)

    def require_ready(self, relative: str) -> str:
        """校验受管目录就绪并返回真实路径；未初始化 / 符号链接 / 非目录 → ConfigurationError。

        ``relative`` **只接受固定受管相对路径集合**（``_MANAGED_DIR_RELATIVES``，
        即 db、revisions、media-blobs、staging、staging/revisions、staging/intake）：未知、绝对路径、
        点段（``.`` / ``..``）、冗余分隔符与任何其它形态一律 fail-closed
        （``ConfigurationError`` / ``invalid_relative``，公开错误不含输入值），
        从结构上排除 ``../`` 走出 real_data_root 的可能。通过后逐级 lstat：缺失 →
        ``not_initialized``；符号链接 → ``symlink_managed_dir``；非目录 →
        ``not_a_directory``。
        """
        if not isinstance(relative, str) or not relative.strip():
            raise ConfigurationError(
                "a managed directory relative path is required",
                details={"reason": REASON_INVALID_RELATIVE},
            )
        if relative not in _MANAGED_DIR_RELATIVES:
            raise ConfigurationError(
                "managed directory relative path is not supported",
                details={"reason": REASON_INVALID_RELATIVE},
            )
        probe = self._real_data_root
        for part in relative.split("/"):
            probe = os.path.join(probe, part)
            try:
                info = os.lstat(probe)
            except FileNotFoundError as exc:
                raise ConfigurationError(
                    "data root is not initialized; call DataPaths.initialize() first",
                    details={"reason": REASON_NOT_INITIALIZED},
                ) from exc
            except OSError as exc:
                raise _storage_failure() from exc
            if stat.S_ISLNK(info.st_mode):
                raise ConfigurationError(
                    "managed directories must not be symbolic links",
                    details={"reason": REASON_SYMLINK_MANAGED_DIR},
                )
            if not stat.S_ISDIR(info.st_mode):
                raise ConfigurationError(
                    "a managed directory path is not a directory",
                    details={"reason": REASON_NOT_A_DIRECTORY},
                )
        return probe

    def __repr__(self) -> str:
        # repr 不泄漏路径（与 RuntimeConfig 一致）
        return "DataPaths()"


# ------------------------------------------------------------ 路径组件校验


def validate_single_component(value: object, *, field: str) -> str:
    """把标识校验为安全的**单路径组件**（product_key / revision_id 用）。

    在合同级 token 清洗之上追加路径约束：拒绝空值（``empty``）、非 ASCII / 空格 /
    控制字符、``.`` / ``..``、``/`` / ``\\`` 分隔符（``invalid_path_component``）
    与超过单组件长度上限（``too_long``）。公开错误不回显输入值。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    token = value.strip()
    if not token:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token):
        raise InvalidArgumentError(
            f"{field} must be a safe ASCII path component",
            details={"field": field, "reason": REASON_INVALID_PATH_COMPONENT},
        )
    if token in (".", "..") or "/" in token or "\\" in token or "\x00" in token:
        raise InvalidArgumentError(
            f"{field} must not contain path separators or dot segments",
            details={"field": field, "reason": REASON_INVALID_PATH_COMPONENT},
        )
    if len(token) > _MAX_PATH_COMPONENT_LENGTH:
        raise InvalidArgumentError(
            f"{field} exceeds the maximum single path component length",
            details={"field": field, "reason": REASON_TOO_LONG},
        )
    return token


def validate_opaque_ref(value: object, *, field: str) -> str:
    """按合同校验不透明 token（payload_ref）：``^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$``。

    不含 ``/``、``\\``、``:`` 与空白，天然排除绝对路径 / 目录遍历形态；不做大小写或
    空白归一（与存储名称必须逐字一致）。公开错误不含输入值。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    if not value:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if re.fullmatch(_OPAQUE_TOKEN_RE_PATTERN, value) is None:
        raise InvalidArgumentError(
            f"{field} must be an opaque token without path separators, colons or whitespace",
            details={"field": field, "reason": "invalid_token"},
        )
    return value


def require_within(root_real: str, path: str) -> str:
    """断言 ``path`` 解析（realpath）后仍保持在 ``root_real`` 之内；越界 fail-closed。

    用于对每个即将创建 / 读取的目标做真实路径收口：若中间组件已被换成指向外部的
    符号链接，realpath 会解析出根外路径并在此拒绝（``invalid_state`` /
    ``path_escape``）。
    """
    resolved = os.path.realpath(path)
    if not _is_within_or_equal(root_real, resolved):
        raise InvalidStateError(
            "a resolved path escaped the data root",
            details={"reason": REASON_PATH_ESCAPE},
        )
    return resolved


# ------------------------------------------------------------ 目录原语


def _ensure_directory_tree(path: str, *, mode: int) -> None:
    """逐级创建 ``path``（含缺失父级）；已存在组件必须为真实目录（幂等）。

    每创建一级即 fsync 其父目录；符号链接 / 文件占位 → ConfigurationError。
    """
    missing: list[str] = []
    probe = path
    while True:
        try:
            info = os.lstat(probe)
        except FileNotFoundError:
            missing.append(probe)
            parent = os.path.dirname(probe)
            if parent == probe:  # 已到文件系统根仍缺失（正常环境不可能）
                raise ConfigurationError(
                    "data root path is not creatable",
                    details={"reason": REASON_NOT_A_DIRECTORY},
                ) from None
            probe = parent
            continue
        except OSError as exc:
            raise _storage_failure() from exc
        if stat.S_ISLNK(info.st_mode):
            raise ConfigurationError(
                "managed directories must not be symbolic links",
                details={"reason": REASON_SYMLINK_MANAGED_DIR},
            )
        if not stat.S_ISDIR(info.st_mode):
            raise ConfigurationError(
                "a directory path is occupied by a non-directory entry",
                details={"reason": REASON_NOT_A_DIRECTORY},
            )
        break
    # missing 从最深到最浅收集；反转后从最外层开始创建
    for created in reversed(missing):
        try:
            os.mkdir(created, mode)
        except FileExistsError:
            # 并发创建：已存在即可，仍须为真实目录
            try:
                info = os.lstat(created)
            except OSError as exc:
                raise _storage_failure() from exc
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ConfigurationError(
                    "a directory path is occupied by an unsafe entry",
                    details={"reason": REASON_NOT_A_DIRECTORY},
                ) from None
        except OSError as exc:
            raise _storage_failure() from exc
        try:
            fsync_directory(os.path.dirname(created))
        except CommerceOpsError:
            raise
        except OSError as exc:
            raise _storage_failure() from exc


def create_directory(path: str, *, mode: int = _DIR_MODE) -> None:
    """创建单级目录（父目录必须已存在）；已存在时必须为真实目录（幂等）。

    已存在符号链接 / 非目录 → ConfigurationError。``os.mkdir`` 并发返回
    FileExistsError 时**必须复核**竞争者留下的条目：只有常规真实目录才接受，文件 /
    符号链接占位一律 fail-closed。新目录（由本调用成功创建）才 fsync 父目录。
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise _storage_failure() from exc
    if info is not None:
        _reject_unsafe_directory_entry(info)
        return
    try:
        os.mkdir(path, mode)
    except FileExistsError:
        # 并发创建：必须复核竞争者创建的是常规真实目录
        try:
            info = os.lstat(path)
        except FileNotFoundError as exc:
            raise ConfigurationError(
                "a directory disappeared during creation",
                details={"reason": REASON_NOT_A_DIRECTORY},
            ) from exc
        except OSError as exc:
            raise _storage_failure() from exc
        _reject_unsafe_directory_entry(info)
        return
    except OSError as exc:
        raise _storage_failure() from exc
    try:
        fsync_directory(os.path.dirname(path))
    except OSError as exc:
        raise _storage_failure() from exc


def _reject_unsafe_directory_entry(info: os.stat_result) -> None:
    """lstat 结果必须是真实目录：符号链接 / 非目录占位 → ConfigurationError。"""
    if stat.S_ISLNK(info.st_mode):
        raise ConfigurationError(
            "refusing to use a symbolic link as a directory",
            details={"reason": REASON_SYMLINK_MANAGED_DIR},
        )
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigurationError(
            "refusing to use a non-directory entry as a directory",
            details={"reason": REASON_NOT_A_DIRECTORY},
        )


def require_directory(path: str) -> None:
    """要求 ``path`` 是已存在的真实目录（非符号链接）；否则 fail-closed。"""
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise InvalidStateError(
            "a required directory is missing",
            details={"reason": REASON_UNSAFE_DIRECTORY},
        ) from exc
    except OSError as exc:
        raise _storage_failure() from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise InvalidStateError(
            "a required directory is not a real directory",
            details={"reason": REASON_UNSAFE_DIRECTORY},
        )


def fsync_directory(directory: str) -> None:
    """对目录执行 fsync（持久化目录项变更；macOS/Linux 均支持目录 fd）。"""
    fd = -1
    try:
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            fd = os.open(directory, os.O_RDONLY)  # 平台兜底：不支持 O_DIRECTORY
        os.fsync(fd)
    except OSError as exc:
        raise _storage_failure() from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def make_private_temp_directory(parent: str) -> str:
    """在 ``parent`` 内创建随机私有临时目录（``0o700``），供目录级原子安装使用。

    调用方负责在失败时用 ``remove_private_directory`` 清理；成功路径由调用方 fsync
    目录内容后 ``os.replace`` 到目标。
    """
    try:
        return tempfile.mkdtemp(dir=parent)
    except OSError as exc:
        raise _storage_failure() from exc


def remove_private_directory(path: str) -> None:
    """删除本实现创建的私有临时目录（只处理单层常规文件，不做递归）。

    仅用于我们自己 mkdtemp 的目录：其内容只可能是本实现刚写入的常规文件；清理为
    best-effort（失败不掩盖原始异常）。
    """
    try:
        entries = os.listdir(path)
    except FileNotFoundError:
        return
    except OSError:
        return
    for name in entries:
        try:
            os.unlink(os.path.join(path, name))
        except OSError:
            pass
    try:
        os.rmdir(path)
    except OSError:
        pass


# ------------------------------------------------------------ 原子文件原语


def _reject_unsafe_destination(destination: str) -> None:
    """拒绝向符号链接或目录覆盖写入（替换会换掉链接本身或撞上目录）。"""
    try:
        info = os.lstat(destination)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise _storage_failure() from exc
    if stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode):
        raise InvalidStateError(
            "refusing to write through a symbolic link or over a directory",
            details={"reason": REASON_UNSAFE_DESTINATION},
        )


def _open_exclusive_temp(parent: str, mode: int) -> tuple[int, str]:
    """在 ``parent`` 同目录创建 ``O_CREAT|O_EXCL|O_NOFOLLOW`` 临时文件。"""
    for _ in range(100):
        candidate = os.path.join(parent, f".tmp-{secrets.token_hex(8)}")
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        except FileExistsError:
            continue
        except OSError as exc:
            raise _storage_failure() from exc
        return fd, candidate
    raise _storage_failure()


def _write_all(fd: int, content: bytes) -> None:
    view = memoryview(content)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def atomic_write_bytes(
    destination: str, content: bytes, *, mode: int = _FILE_MODE
) -> None:
    """把 ``content`` 原子写入 ``destination``。

    - 临时文件在目标**同目录**以 ``O_EXCL|O_NOFOLLOW`` 创建，完整写入后 ``fsync``
      文件本身与父目录，再 ``os.replace`` 原子落位。
    - ``os.replace`` 之前的任何失败：清理临时文件并重抛（包装为
      ``internal_error``/``storage_failure``），旧完整目标不被覆盖；目标已存在为
      符号链接或目录时拒绝（``invalid_state``）。
    - ``os.replace`` 已成功后父目录 fsync 失败：错误照常上抛，但目标此刻已是**完整
      新内容**（无临时文件残留）；重试幂等。读取面在任意失败后只能看到旧完整或新完整
      目标，绝不半成品。
    - 目录级原子安装（stage / promote）直接复用本原语的 syscall 纪律。
    """
    if not isinstance(destination, str) or not destination.strip():
        raise InvalidArgumentError(
            "a destination path is required",
            details={"reason": "invalid_destination"},
        )
    if not isinstance(content, bytes):
        raise TypeError("content must be bytes")
    if isinstance(mode, bool) or not isinstance(mode, int) or not 0 <= mode <= 0o777:
        raise InvalidArgumentError(
            "mode must be a permission integer",
            details={"field": "mode", "reason": "invalid_type"},
        )
    parent = os.path.dirname(destination) or "."
    require_directory(parent)
    _reject_unsafe_destination(destination)
    fd = -1
    tmp_path: str | None = None
    try:
        try:
            fd, tmp_path = _open_exclusive_temp(parent, mode)
            _write_all(fd, content)
            os.fsync(fd)
            os.close(fd)
            fd = -1
            os.replace(tmp_path, destination)
            tmp_path = None
            fsync_directory(parent)
        except CommerceOpsError:
            raise
        except OSError as exc:
            raise _storage_failure() from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def write_file_synced(path: str, content: bytes, *, mode: int = _FILE_MODE) -> None:
    """以 ``O_CREAT|O_EXCL|O_NOFOLLOW`` 新建文件并完整写入 + fsync。

    用于本实现私有临时目录内的全新文件（路径必不存在）；失败抛 ``internal_error``。
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    except OSError as exc:
        raise _storage_failure() from exc
    try:
        try:
            _write_all(fd, content)
            os.fsync(fd)
        except OSError as exc:
            raise _storage_failure() from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def read_regular_file(path: str) -> bytes:
    """以 ``O_NOFOLLOW`` 只读打开并返回全部字节；任何失败 → ``internal_error``。

    符号链接（含竞态换链）一律不跟随；调用方应先做 lstat 分类以给出更精确的存储
    损坏错误，本函数只在通过分类后使用。
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _storage_failure() from exc
    try:
        chunks: list[bytes] = []
        while True:
            try:
                chunk = os.read(fd, 1 << 20)
            except OSError as exc:
                raise _storage_failure() from exc
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def list_directory_entries(path: str) -> list[str]:
    """列出目录条目名（仅用于已确认的真实目录；失败 → ``internal_error``）。"""
    try:
        return sorted(os.listdir(path))
    except OSError as exc:
        raise _storage_failure() from exc


def path_mode(path: str) -> int:
    """返回 lstat 模式（供分类；缺失 / IO 失败 → ``internal_error``）。"""
    try:
        return stat.S_IFMT(os.lstat(path).st_mode)
    except OSError as exc:
        raise _storage_failure() from exc
