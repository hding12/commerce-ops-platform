"""统一安全 Credential File Store / 服务只读 Reader（S7-01c1/S7-01l）。

物理布局与安全边界（真实 secrets_root 之下；本模块**不触碰数据根、不解析
RuntimeConfig、不导入 ``paths.py``/``sqlite``/CLI/Web/Worker**）：

- 布局：``secrets_root/credentials/<credential_ref>.json``。``credential_ref`` 为
  单路径组件不透明 token（见 ``_common``），文件路径由 ref 唯一确定，不存在第二
  种映射；ref 带路径分隔符/空白/超长即拒绝（``invalid_argument``）。
- **安全模式按显式 ``CredentialSecurityProfile`` 选择（S7-01l）**：
  * 私有模式（缺省；单用户本地开发/管理员自持）：``initialize()`` 只允许在
    **已存在且安全**的 secrets_root 下创建 0700 ``credentials`` 目录
    （``os.mkdir(path, 0o700)``，umask 只会收紧，不做按路径 ``chmod``，避免目录
    被替换为符号链接后跟随修改链接目标）；属主=当前用户、无组/其他权限位。
  * 服务组模式（生产部署 root:commerce-ops）：目录 0750、凭证文件 0640（仅
    owner 写、组只读、other 零权限）；``initialize`` 对新建或既有（属主为调用者
    的）目录把组与模式校正到矩阵，每次原子提交先把临时文件 ``fchown``/``chmod``
    到矩阵再 ``os.replace``——**管理员写入后目录与文件的 group 与模式恒符合矩阵**。
  两种模式共同的 fail-closed：构造/目录/文件或任一路径链元素为符号链接、非常规
  文件、错误属主/组、组写位、other 位一律拒绝；store 从不自动创建 secrets_root，
  也不在未初始化状态下写任何文件。
- **每次公开操作（读/写/inspect）都重新验证** ``credentials`` 目录路径链（无符号
  链接、真实目录、矩阵属主/组/模式），防 TOCTOU 换链。
- **写/读分离**：管理员经 ``CredentialStore``（initialize/put/rotate，需 OS
  授权）写入；Web/Worker 等专用服务进程经只读 ``ServiceCredentialReader``
  （只提供 read/inspect，initialize/put/rotate 调用即拒绝、零文件系统副作用）
  解析 root 写入的 root:commerce-ops 凭证——OS 层组无写位与类型面无写入口双保险，
  服务模式**绝无改写凭证的路径**。
- 读取限制 64 KiB；只接受规范可解析且字段白名单完全匹配的文档。拒绝非 UTF-8、
  非法 JSON、任意层级重复键、顶层非 object、未知/缺失键、schema/kind/secret
  类型或内容漂移——全部映射为稳定 ConfigurationError，错误**不回显 ref/路径/
  secret/正文/未知键原文**，只带固定 message 与稳定 reason token。
- 文件级：写入一律先写**同目录**矩阵临时文件（私有 0600；服务组 0640 且提交前
  先 ``fchown`` 到服务组）→ fsync 文件 → ``os.replace`` 原子落位 → 目录 fsync。
  **成功路径不落旧 secret 副本**（旧内容只读入内存）；仅当
  **后替换**目录 fsync 失败时才把内存中的旧内容写入同目录 0600 临时恢复文件并
  原子换回（``put`` 移除新目标），随后重试目录 fsync——恢复成功则旧值保留并持久化
  （抛稳定 storage 错误）；恢复本身失败则抛 ``outcome_unknown`` 内部错误，**绝不
  声称旧值已保留**。replace 前任何失败都不改变旧文件；所有失败路径清理临时文件
  （无可读残留）。``put`` 创建（已存在同内容幂等、异内容 ``conflict``）；
  ``rotate`` 替换已有文件（缺失 ``not_found``；旧目标只需结构安全，矩阵漂移随
  替换校正）。读取/落位都拒绝符号链接与非常规文件目标。并发写同一 ref 时每个
  提交原子且结果为完整旧态或完整新态（后者胜）；如需跨进程互斥由上层全局写锁
  协调，本层不承担。
- ``inspect`` 返回合同非敏感 metadata：脱敏 ref 指纹（SHA-256 截断）、存在性、
  kind、schema、权限状态与更新时间，不含原 ref/路径/secret 值；文件缺失/损坏/
  过大/不安全都通过 exists + permission_status 表达，不抛配置错误（ref 语法非法
  仍抛 ``invalid_argument``）。所有 DTO、Store、Resolver 的 repr 不泄漏
  secret/路径。

本模块只用 Python 标准库 + ``application.contracts.errors``/本包 model；
不做任何网络、shell、SQLite 或数据根写入。
"""

from __future__ import annotations

import datetime as _dt
import os
import stat
import tempfile
from dataclasses import dataclass

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    ErrorCode,
    NotFoundError,
)

from ._common import (
    CREDENTIALS_DIRNAME,
    MAX_CREDENTIAL_FILE_BYTES,
    REASON_ALREADY_EXISTS,
    REASON_CORRUPT,
    REASON_DUPLICATE_KEY,
    REASON_EMPTY,
    REASON_INVALID_CHARACTERS,
    REASON_INVALID_DATETIME,
    REASON_INVALID_JSON,
    REASON_INVALID_TYPE,
    REASON_INVALID_UTF8,
    REASON_MISSING,
    REASON_MISSING_FIELD,
    REASON_NOT_A_DIRECTORY,
    REASON_NOT_A_REGULAR_FILE,
    REASON_NOT_INITIALIZED,
    REASON_NOT_OBJECT,
    REASON_OUTCOME_UNKNOWN,
    REASON_SECRETS_ROOT_MISSING,
    REASON_STORAGE_FAILURE,
    REASON_TOO_LARGE,
    REASON_TOO_LONG,
    REASON_UNKNOWN_FIELD,
    REASON_UNKNOWN_KIND,
    REASON_UNKNOWN_SCHEMA,
    REASON_UNSAFE_OWNER,
    REASON_UNSAFE_PERMISSIONS,
    REASON_UNSAFE_SYMLINK,
    ensure_absolute_lexical_root,
    ref_fingerprint,
    validate_credential_ref,
)
from .model import (
    AICredential,
    CREDENTIAL_SCHEMA_VERSION,
    CredentialDocument,
    CredentialKind,
    CredentialMetadata,
    CredentialPermissionStatus,
    MercadoToken,
    ParisCredential,
    _InvalidDocument,
    decode_document,
    encode_document,
    kind_of,
)

# ---------------------------------------------------------------------------
# S7-01l：安全模式（私有 0700/0600 与 root:commerce-ops 服务组 0750/0640）
# 本模块冻结；新增须 Codex 审核。
# ---------------------------------------------------------------------------

#: 私有模式目录/文件模式（无组/其他位；与既有测试与合同一致）。
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

#: 服务组模式目录/文件模式（组只读遍历；other 零权限；无 setuid/setgid/sticky）。
SERVICE_GROUP_DIR_MODE = 0o750
SERVICE_GROUP_FILE_MODE = 0o640

#: S7-01l 新增稳定 reason token：路径元素组与矩阵不符（冻结集合见 _common；
#: 本 token 只由本模块新增的组校验使用，作为错误 details 的机器 token）。
REASON_UNSAFE_GROUP = "unsafe_group"

#: S7-01l 新增稳定 reason token：写面身份与矩阵 owner 不符（服务进程即使误构造
#: 管理员 Store 也立即 fail-closed，不能借组权限改写凭证）。
REASON_WRITER_MISMATCH = "writer_mismatch"


@dataclass(frozen=True, slots=True)
class CredentialSecurityProfile:
    """凭证目录/文件安全矩阵（S7-01l；构造后不可变）。

    - ``dir_mode``/``file_mode``：目录与凭证文件必须符合的模式位组合。
    - ``owner_uid``：要求属主 uid；``None`` 表示“属主必须等于进程 euid”（管理员
      以自身身份写入/读取）。
    - ``group_gid``：要求组 gid；``None`` 表示私有模式——不校验组（组/其他位
      必须为零）；固定 gid 表示服务组模式——目录/文件组必须精确匹配。

    repr 不含任何路径/secret。两种工厂即唯一受支持矩阵：
    ``private_owner_profile()``（0700/0600）与
    ``service_group_profile(owner_uid=..., group_gid=...)``（0750/0640）。
    """

    dir_mode: int
    file_mode: int
    owner_uid: int | None
    group_gid: int | None

    def __post_init__(self) -> None:
        for name, value in (("dir_mode", self.dir_mode), ("file_mode", self.file_mode)):
            if type(value) is not int or not 0 <= value <= 0o777:
                raise ValueError(f"{name} must be an int mode within 0o000..0o777")
        for name, value in (("owner_uid", self.owner_uid), ("group_gid", self.group_gid)):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a non-negative int or None")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(owner_uid={self.owner_uid}, group_gid={self.group_gid})"


#: 缺省私有模式（单用户本地开发/管理员自持）：目录 0700、文件 0600、属主=当前
#: euid、无组/其他位（``CredentialStore`` 缺省即此模式，保持既有行为不变）。
def private_owner_profile() -> CredentialSecurityProfile:
    return CredentialSecurityProfile(
        dir_mode=PRIVATE_DIR_MODE,
        file_mode=PRIVATE_FILE_MODE,
        owner_uid=None,
        group_gid=None,
    )


#: 生产服务组模式（部署矩阵 root:commerce-ops）：目录 0750、文件 0640、属主与组
#: 精确校验；owner 固定（生产 root 写者为 0）、组固定为专用服务组 gid。
def service_group_profile(
    *, owner_uid: int, group_gid: int
) -> CredentialSecurityProfile:
    return CredentialSecurityProfile(
        dir_mode=SERVICE_GROUP_DIR_MODE,
        file_mode=SERVICE_GROUP_FILE_MODE,
        owner_uid=owner_uid,
        group_gid=group_gid,
    )


#: 稳定 message（公开错误只含固定文案 + reason token，不携带 ref/路径/secret）。
_MESSAGES = {
    REASON_NOT_INITIALIZED: "the credential store has not been initialized",
    REASON_SECRETS_ROOT_MISSING: "the secrets root does not exist",
    REASON_UNSAFE_SYMLINK: "a credential path element must not be a symbolic link",
    REASON_NOT_A_DIRECTORY: "a credential directory path element is not a directory",
    REASON_NOT_A_REGULAR_FILE: "a credential entry is not a regular file",
    REASON_UNSAFE_OWNER: "a credential path element is not owned by the expected user",
    REASON_UNSAFE_GROUP: "a credential path element does not belong to the expected group",
    REASON_WRITER_MISMATCH: "credential write operations require the profile owner identity",
    REASON_UNSAFE_PERMISSIONS: "a credential path element has overly wide permissions",
    REASON_STORAGE_FAILURE: "filesystem storage operation failed",
    REASON_OUTCOME_UNKNOWN: "the storage outcome cannot be guaranteed after a sync failure",
    REASON_TOO_LARGE: "a credential file exceeds the size limit",
    REASON_INVALID_UTF8: "a stored credential is not valid UTF-8",
    REASON_INVALID_JSON: "a stored credential is not valid JSON",
    REASON_DUPLICATE_KEY: "a stored credential contains duplicate keys",
    REASON_NOT_OBJECT: "a stored credential is not a JSON object",
    REASON_UNKNOWN_SCHEMA: "a stored credential uses an unsupported schema",
    REASON_UNKNOWN_KIND: "a stored credential uses an unsupported kind",
    REASON_UNKNOWN_FIELD: "a stored credential contains unknown fields",
    REASON_MISSING_FIELD: "a stored credential is missing required fields",
    REASON_INVALID_TYPE: "a stored credential field has an invalid type",
    REASON_INVALID_CHARACTERS: "a stored credential field contains invalid characters",
    REASON_INVALID_DATETIME: "a stored credential timestamp is invalid or lacks a timezone",
    REASON_EMPTY: "a stored credential field is empty",
    REASON_TOO_LONG: "a stored credential field is too long",
    REASON_MISSING: "the requested credential is not present",
    REASON_CORRUPT: "a stored credential could not be interpreted",
}


def _config_error(reason: str, *, field: str | None = None) -> ConfigurationError:
    details: dict[str, str] = {"reason": reason}
    if field is not None:
        details["field"] = field
    return ConfigurationError(_MESSAGES.get(reason, "credential configuration is not usable"), details=details)


def _internal_error(reason: str) -> CommerceOpsError:
    return CommerceOpsError(
        _MESSAGES.get(reason, "filesystem storage operation failed"),
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": reason},
    )


class CredentialStore:
    """统一安全 Credential File Store（管理员写面；构造零 IO；须显式 ``initialize``）。

    构造只做词法校验（secrets_root 必须为绝对路径，不解析符号链接、不创建目录、
    不读取内容）；所有目录/文件安全与写入都发生在显式 ``initialize`` 或后续
    公开操作中。repr 不包含任何路径。

    安全模式（S7-01l）：``profile=None``（缺省）为**严格私有模式**（目录 0700、
    文件 0600、属主==当前 euid、无组/其他位——单用户本地开发）；显式传入
    ``service_group_profile`` 为**服务组模式**（生产 root:commerce-ops：目录
    0750、文件 0640，属主与组精确校验）。写面只供经 OS 授权（root/部署管理员）
    的管理 CLI 使用；Web/Worker 等专用服务进程一律使用无写入口的只读
    ``ServiceCredentialReader``。
    """

    __slots__ = ("_secrets_root", "_credentials_root", "_profile")

    def __init__(
        self,
        secrets_root: str | os.PathLike[str],
        *,
        profile: CredentialSecurityProfile | None = None,
    ) -> None:
        root = ensure_absolute_lexical_root(secrets_root)
        self._secrets_root = root
        self._credentials_root = os.path.join(root, CREDENTIALS_DIRNAME)
        # 安全模式：None（缺省）= 严格私有（0700/0600、owner==euid、无组/其他位），
        # 保持既有单用户行为不变；服务组模式由调用方显式传入。
        self._profile = profile if profile is not None else private_owner_profile()

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    # ------------------------------------------------------------ 初始化

    def initialize(self) -> None:
        """显式初始化：在已存在且安全且符合安全矩阵的 secrets_root 下就绪
        credentials 目录。

        私有模式（缺省）：创建 0700 目录（mkdir 受 umask 只会收紧；**不做按路径
        os.chmod**，避免目录被替换为符号链接后跟随修改链接目标）。服务组模式：
        新建目录立即把组与模式校正到矩阵（chown/chmod 前 lstat 复核非链接；随后
        ``_require_ready`` 整体复核）；目录已存在且属主为矩阵 owner 时同样校正组
        与模式——CLI 管理员写入路径由此保证**最终目录 group 为服务组且模式符合
        矩阵**。属主不符/符号链接/无法校正一律 fail-closed；secrets_root 缺失时
        抛 ``configuration_error``。绝不创建或修改 secrets_root 之外的内容。
        """
        self._require_writer_identity()
        self._require_secure_root()
        credentials = self._credentials_root
        try:
            info = os.lstat(credentials)
        except FileNotFoundError:
            try:
                os.mkdir(credentials, self._profile.dir_mode)
            except FileExistsError:
                pass  # 并发 initialize：走下方统一校正/复核
            except OSError as exc:
                raise _internal_error(REASON_STORAGE_FAILURE) from exc
            try:
                self._fsync_directory(self._secrets_root)
            except OSError as exc:
                raise _internal_error(REASON_STORAGE_FAILURE) from exc
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        # 服务组模式：校正新建/既有目录的组与模式（私有模式 no-op）
        self._repair_credentials_dir_matrix()
        # 落位后整体复核（含链、目录、属主、组、模式）
        self._require_ready()

    def _repair_credentials_dir_matrix(self) -> None:
        """服务组模式目录矩阵校正（私有模式 no-op）。

        目标目录属主为矩阵 owner（管理员/root）时，把组与模式校正到矩阵；
        chown/chmod 前 lstat 复核仍为真实目录且非符号链接（防 TOCTOU 换链后
        跟随修改链接目标），随后由 ``_require_ready`` 整体复核。属主不符或
        校正失败一律 fail-closed（前者由最终复核报 unsafe_owner，后者抛稳定
        storage 错误）。
        """
        profile = self._profile
        if profile.group_gid is None:
            return  # 私有模式：无组位要求，不做任何按路径 chown/chmod
        credentials = self._credentials_root
        try:
            info = os.lstat(credentials)
        except OSError:
            return  # 缺失/不可达：由 _require_ready 给出稳定原因
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return  # 不安全形态：由 _require_ready fail-closed
        if info.st_uid != self._expected_owner_uid():
            return  # 非本人属主：不代管，最终复核报 unsafe_owner
        if (
            info.st_gid == profile.group_gid
            and stat.S_IMODE(info.st_mode) == profile.dir_mode
        ):
            return
        try:
            probe = os.lstat(credentials)
            if stat.S_ISLNK(probe.st_mode) or not stat.S_ISDIR(probe.st_mode):
                return
            os.chown(credentials, -1, profile.group_gid)
            os.chmod(credentials, profile.dir_mode)
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc

    # ------------------------------------------------------------ 安全路径校验

    def _require_secure_root(self) -> None:
        """secrets_root 必须已存在、为真实目录，且符合安全矩阵的属主/组/模式。"""
        root = self._secrets_root
        self._walk_chain(root, missing_reason=REASON_SECRETS_ROOT_MISSING)
        try:
            info = os.lstat(root)
        except FileNotFoundError as exc:
            raise _config_error(REASON_SECRETS_ROOT_MISSING) from exc
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        self._verify_directory_security(info)

    def _require_ready(self) -> str:
        """返回已就绪的 credentials 目录；未初始化/不安全一律 fail-closed。"""
        credentials = self._credentials_root
        self._walk_chain(credentials, missing_reason=REASON_NOT_INITIALIZED)
        try:
            info = os.lstat(credentials)
        except FileNotFoundError as exc:
            raise _config_error(REASON_NOT_INITIALIZED) from exc
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        self._verify_directory_security(info)
        return credentials

    def _walk_chain(self, path: str, *, missing_reason: str) -> None:
        """逐组件 lstat 校验路径链：任一符号链接/非目录 fail-closed。"""
        parts = path.split(os.sep)
        current = os.sep
        for part in parts[1:]:
            current = os.path.join(current, part)
            try:
                info = os.lstat(current)
            except FileNotFoundError as exc:
                raise _config_error(missing_reason) from exc
            except OSError as exc:
                raise _internal_error(REASON_STORAGE_FAILURE) from exc
            if stat.S_ISLNK(info.st_mode):
                raise _config_error(REASON_UNSAFE_SYMLINK)
            if not stat.S_ISDIR(info.st_mode):
                raise _config_error(REASON_NOT_A_DIRECTORY)

    def _expected_owner_uid(self) -> int:
        """矩阵要求的目录/文件属主：profile 固定 owner uid，否则当前进程 euid。"""
        owner = self._profile.owner_uid
        return os.geteuid() if owner is None else owner

    def _require_writer_identity(self) -> None:
        """写面前置（initialize/put/rotate 最先调用）：固定 owner 矩阵只允许 owner
        身份本身执行写操作（fail-closed）。

        服务进程即使误把管理员 ``CredentialStore``（服务组矩阵、owner 固定为
        root）注入写路径，也会在任何文件系统访问前以稳定
        ``writer_mismatch`` 配置错误拒绝——配合 OS 组只读位，**不能借组权限改写
        凭证**。私有模式 owner=None（写者即属主）不额外检查，逐操作复核已覆盖。
        """
        owner = self._profile.owner_uid
        if owner is not None and os.geteuid() != owner:
            raise _config_error(REASON_WRITER_MISMATCH)

    def _mode_conforms(self, mode: int, *, directory: bool) -> bool:
        """模式是否符合安全矩阵：私有=无组/其他位；服务组=目录/文件恰为矩阵位。

        服务组模式用精确比较（``stat.S_IMODE`` 含 setuid/setgid/sticky 位，因此
        额外位一并拒绝），保证组只读、other 零权限且无组写。
        """
        profile = self._profile
        bits = stat.S_IMODE(mode)
        if profile.group_gid is None:
            return not (bits & 0o077)
        expected = profile.dir_mode if directory else profile.file_mode
        return bits == expected

    def _verify_directory_security(self, info: os.stat_result) -> None:
        """目录安全：真实目录 + 矩阵属主/组/模式（fail-closed；链由调用方先行）。"""
        if stat.S_ISLNK(info.st_mode):
            raise _config_error(REASON_UNSAFE_SYMLINK)
        if not stat.S_ISDIR(info.st_mode):
            raise _config_error(REASON_NOT_A_DIRECTORY)
        self._verify_identity_matrix(info, directory=True)

    def _verify_file_security(self, info: os.stat_result) -> None:
        """凭证文件安全：矩阵属主/组/模式（读取即校验，fail-closed）。"""
        self._verify_identity_matrix(info, directory=False)

    def _verify_identity_matrix(self, info: os.stat_result, *, directory: bool) -> None:
        """按安全矩阵校验属主/组/模式（私有：owner==euid、无组/其他位；
        服务组：owner/组精确匹配、模式恰为矩阵）。
        """
        profile = self._profile
        if info.st_uid != self._expected_owner_uid():
            raise _config_error(REASON_UNSAFE_OWNER)
        if profile.group_gid is not None and info.st_gid != profile.group_gid:
            raise _config_error(REASON_UNSAFE_GROUP)
        if not self._mode_conforms(info.st_mode, directory=directory):
            raise _config_error(REASON_UNSAFE_PERMISSIONS)

    # ------------------------------------------------------------ 读取

    def read(
        self, credential_ref: str
    ) -> "AICredential | MercadoToken | ParisCredential | None":
        """读取并完整校验凭证文档；不存在返回 None，损坏/不安全 fail-closed。

        读取路径与解析路径对已存储内容执行与写入等价的完整校验（64 KiB 上限、
        UTF-8、无重复键、字段白名单、schema/kind/secret 类型漂移等），损坏一律
        抛稳定 ``configuration_error``（不回显 ref/路径/secret）。
        """
        ref = validate_credential_ref(credential_ref)
        raw = self._read_raw_bytes(ref)
        if raw is None:
            return None
        return self._decode(raw)

    def _read_raw_bytes(self, ref: str) -> bytes | None:
        """读取 ref 文件原始字节（安全路径/文件校验 + 64 KiB 上限）。"""
        credentials = self._require_ready()
        path = os.path.join(credentials, f"{ref}.json")
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        if stat.S_ISLNK(info.st_mode):
            raise _config_error(REASON_UNSAFE_SYMLINK)
        if not stat.S_ISREG(info.st_mode):
            raise _config_error(REASON_NOT_A_REGULAR_FILE)
        self._verify_file_security(info)
        if info.st_size > MAX_CREDENTIAL_FILE_BYTES:
            raise _config_error(REASON_TOO_LARGE)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        try:
            with os.fdopen(fd, "rb") as handle:
                content = handle.read()
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        if len(content) > MAX_CREDENTIAL_FILE_BYTES:
            raise _config_error(REASON_TOO_LARGE)
        return content

    def _decode(self, raw: bytes) -> CredentialDocument:
        try:
            return decode_document(raw)
        except _InvalidDocument as exc:
            raise _config_error(exc.reason, field=exc.field) from exc

    # ------------------------------------------------------------ 写入

    def put(
        self, credential_ref: str, credential: "AICredential | MercadoToken | ParisCredential"
    ) -> None:
        """创建凭证：文档必须先完整解析/校验（对象构造即校验），再原子落位。

        目标已存在且字节完全一致 → 幂等成功（不重写）；已存在且内容不同 →
        ``conflict``（旧文件不变）。任何 replace 前失败都不改变既有文件且不遗留
        临时文件。未 initialize 或目录不安全一律 fail-closed。
        """
        self._require_writer_identity()
        ref = validate_credential_ref(credential_ref)
        _require_credential_object(credential)
        payload = encode_document(credential)
        self._assert_encoded_size(payload)
        existing = self._read_raw_bytes(ref)
        if existing is not None:
            if existing == payload:
                return  # 幂等同内容：不重复写
            raise ConflictError(
                "a credential already exists under this reference with different content",
                details={"reason": REASON_ALREADY_EXISTS},
            )
        self._atomic_commit(ref, payload)

    def rotate(
        self, credential_ref: str, credential: "AICredential | MercadoToken | ParisCredential"
    ) -> None:
        """轮换凭证：原子替换已有文件（文档先完整校验；缺失 ``not_found``）。

        旧目标只需**结构安全**（普通文件、非符号链接、≤64 KiB 可读）；旧目标的
        属主/组/模式漂移不阻塞轮换——替换落位的新文件恒符合安全矩阵（私有 0600
        或服务组 0640+组），轮换即把漂移文件校正回矩阵。未初始化/目录不安全/
        目标是符号链接或非常规文件一律 fail-closed。
        """
        self._require_writer_identity()
        ref = validate_credential_ref(credential_ref)
        _require_credential_object(credential)
        payload = encode_document(credential)
        self._assert_encoded_size(payload)
        existing = self._probe_target(ref)
        if existing is None:
            raise NotFoundError(
                "no credential exists under this reference to rotate",
                details={"reason": REASON_MISSING},
            )
        self._atomic_commit(ref, payload)

    def _probe_target(self, ref: str) -> bytes | None:
        """结构性目标探测（rotate 专用）：返回既有目标字节或 None。

        只做结构安全校验（目录已就绪、目标非常规文件/符号链接拒绝、≤64 KiB
        有界读），**不做**属主/组/模式矩阵校验——旧目标随轮换被矩阵文件整体
        替换，漂移不阻塞替换；旧字节只入内存供失败恢复回写。
        """
        credentials = self._require_ready()
        target = os.path.join(credentials, f"{ref}.json")
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        if stat.S_ISLNK(info.st_mode):
            raise _config_error(REASON_UNSAFE_SYMLINK)
        if not stat.S_ISREG(info.st_mode):
            raise _config_error(REASON_NOT_A_REGULAR_FILE)
        return self._read_target_bytes(target, info)

    def _atomic_commit(self, ref: str, payload: bytes) -> None:
        """同目录矩阵临时文件 + fsync + os.replace + 目录 fsync 的原子提交。

        临时文件按安全矩阵落位（私有 0600；服务组 0640 + 提交前先 ``fchown``
        到服务组），因此 replace 后目标即矩阵文件。**成功路径不落旧 secret
        副本**：既有目标内容只读入内存（≤64 KiB），目录里除目标外不出现旧
        secret 临时文件。仅当**后替换**目录 fsync 失败（新文件已落位但持久性未
        确认）进入恢复时才把 old_bytes 写入同目录矩阵临时恢复文件并原子
        ``os.replace`` 换回（``put`` 则直接移除新目标），随后重试目录 fsync。
        恢复成功才抛稳定 storage 错误（旧值已保留且持久化）；恢复本身失败（最终
        落盘状态无法确定）抛 ``outcome_unknown`` 内部错误，**绝不声称旧值已被
        保留**。replace 之前任何失败都不触碰旧文件；所有失败路径（含恢复）尽力
        清理临时文件。
        """
        credentials = self._require_ready()
        target = os.path.join(credentials, f"{ref}.json")
        # 目标预检：拒绝符号链接与非常规目标（绝不用 replace 覆盖链接或目录）
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            had_old = False
            old_bytes: bytes | None = None
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        else:
            if stat.S_ISLNK(info.st_mode):
                raise _config_error(REASON_UNSAFE_SYMLINK)
            if not stat.S_ISREG(info.st_mode):
                raise _config_error(REASON_NOT_A_REGULAR_FILE)
            had_old = True
            old_bytes = self._read_target_bytes(target, info)
        tmp_path: str | None = None
        try:
            # 新内容临时文件：同目录 + 0600 + 随机唯一名；名称不依赖 ref
            # （避免超长 ref 使临时文件名越过 NAME_MAX）。成功路径无其它落盘副本。
            tmp_path = self._stage_temp(credentials, payload)
            os.replace(tmp_path, target)
            tmp_path = None  # 已消费
            try:
                self._fsync_directory(credentials)
            except OSError as exc:
                # 新文件已落位但持久性未确认：恢复旧状态；恢复失败 → outcome_unknown
                self._restore_after_sync_failure(
                    credentials, target, had_old=had_old, old_bytes=old_bytes
                )
                raise _internal_error(REASON_STORAGE_FAILURE) from exc
        except OSError as exc:
            # replace 前失败：旧文件从未被触碰
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _stage_temp(self, credentials: str, content: bytes) -> str:
        """同目录写矩阵临时文件并 fsync 内容（供提交与恢复复用）。

        服务组模式在写入前先把临时文件组校正到服务组（``fchown``）并按矩阵
        ``fchmod``（私有模式只 ``fchmod`` 0600），使 replace 落位即矩阵文件。
        失败时清理自身临时文件后向上抛 OSError，不留可读残留。
        """
        fd = -1
        temp_path: str | None = None
        try:
            fd, temp_path = tempfile.mkstemp(prefix=".cred-", suffix=".tmp", dir=credentials)
            os.fchmod(fd, self._profile.file_mode)
            if self._profile.group_gid is not None:
                os.fchown(fd, -1, self._profile.group_gid)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
                if os.fstat(handle.fileno()).st_size != len(content):
                    raise OSError("short write to staged credential file")
            return temp_path
        except BaseException:
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            raise
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    @staticmethod
    def _read_target_bytes(path: str, info: os.stat_result) -> bytes:
        """读取既有目标原始字节（有界读，64 KiB 上限；只入内存，不落盘）。"""
        if info.st_size > MAX_CREDENTIAL_FILE_BYTES:
            raise _config_error(REASON_TOO_LARGE)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        try:
            with os.fdopen(fd, "rb") as handle:
                content = handle.read(MAX_CREDENTIAL_FILE_BYTES + 1)
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        if len(content) > MAX_CREDENTIAL_FILE_BYTES:
            raise _config_error(REASON_TOO_LARGE)
        return content

    def _restore_after_sync_failure(
        self,
        credentials: str,
        target: str,
        *,
        had_old: bool,
        old_bytes: bytes | None,
    ) -> None:
        """后替换目录 fsync 失败后的旧状态恢复；任何失败 → outcome_unknown。

        ``had_old``（rotate）：把内存中的 old_bytes 写入同目录矩阵临时恢复文件
        并原子 ``os.replace`` 换回旧内容；``put`` 直接移除新目标。随后重试目录
        fsync 使恢复持久化。每步失败都映射为 ``outcome_unknown`` 内部错误，绝不
        声称旧值保留；临时恢复文件在 finally 尽力清理。
        """
        restore_path: str | None = None
        try:
            if had_old:
                restore_path = self._stage_temp(credentials, old_bytes or b"")
                os.replace(restore_path, target)
                restore_path = None  # 已消费
            else:
                os.unlink(target)
            self._fsync_directory(credentials)
        except OSError as exc:
            raise _internal_error(REASON_OUTCOME_UNKNOWN) from exc
        finally:
            if restore_path is not None:
                try:
                    os.unlink(restore_path)
                except OSError:
                    pass

    @staticmethod
    def _assert_encoded_size(payload: bytes) -> None:
        """编码后文档不得超过 64 KiB（模型上限已保证；此处为纵深防御）。"""
        if len(payload) > MAX_CREDENTIAL_FILE_BYTES:
            raise _config_error(REASON_TOO_LARGE)

    @staticmethod
    def _fsync_directory(path: str) -> None:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    # ------------------------------------------------------------ inspect

    def inspect(self, credential_ref: str) -> CredentialMetadata:
        """返回合同非敏感 metadata（合同 §2.3），恒不抛配置错误。

        输出只含：脱敏 ref 指纹、存在性、kind、schema（schema_version）、权限
        状态与更新时间；**不含**原 ref/解析路径/secret 值。行为：

        - 目录/链未初始化或不安全：exists=False + 对应 permission_status，
          不跟随不可信路径读取。
        - 文件缺失：exists=False；文件为符号链接/非常规：exists=True + 不安全
          状态 token。
        - 常规文件：owner/group/mode 决定 permission_status（OK/UNSAFE_OWNER/
          UNSAFE_PERMISSIONS；组漂移以 UNSAFE_OWNER 表达——状态枚举冻结于
          model，无独立 group token）；大小超限或文档损坏时 kind/schema 为
          None，但 exists=True 且保留更新时间/权限状态，供运维诊断。
        - ref 语法非法仍抛 ``invalid_argument``；底层存储 IO 错误仍抛内部错误。
        """
        ref = validate_credential_ref(credential_ref)
        fingerprint = ref_fingerprint(ref)
        status, creds = self._directory_status()
        if status is not CredentialPermissionStatus.OK or creds is None:
            return self._inspect_metadata(
                fingerprint=fingerprint,
                exists=False,
                kind=None,
                schema_version=None,
                permission_status=status,
                updated_at=None,
            )
        path = os.path.join(creds, f"{ref}.json")
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return self._inspect_metadata(
                fingerprint=fingerprint,
                exists=False,
                kind=None,
                schema_version=None,
                permission_status=CredentialPermissionStatus.OK,
                updated_at=None,
            )
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        updated_at = _dt.datetime.fromtimestamp(info.st_mtime, tz=_dt.timezone.utc)
        if stat.S_ISLNK(info.st_mode):
            return self._inspect_metadata(
                fingerprint=fingerprint,
                exists=True,
                kind=None,
                schema_version=None,
                permission_status=CredentialPermissionStatus.UNSAFE_SYMLINK,
                updated_at=None,
            )
        if not stat.S_ISREG(info.st_mode):
            return self._inspect_metadata(
                fingerprint=fingerprint,
                exists=True,
                kind=None,
                schema_version=None,
                permission_status=CredentialPermissionStatus.NOT_A_REGULAR_FILE,
                updated_at=None,
            )
        permission_status = CredentialPermissionStatus.OK
        profile = self._profile
        if info.st_uid != self._expected_owner_uid():
            permission_status = CredentialPermissionStatus.UNSAFE_OWNER
        elif profile.group_gid is not None and info.st_gid != profile.group_gid:
            # 组漂移：状态枚举冻结于 model（无 UNSAFE_GROUP），以 UNSAFE_OWNER 表达
            permission_status = CredentialPermissionStatus.UNSAFE_OWNER
        elif not self._mode_conforms(info.st_mode, directory=False):
            permission_status = CredentialPermissionStatus.UNSAFE_PERMISSIONS
        if info.st_size > MAX_CREDENTIAL_FILE_BYTES:
            return self._inspect_metadata(
                fingerprint=fingerprint,
                exists=True,
                kind=None,
                schema_version=None,
                permission_status=permission_status,
                updated_at=updated_at,
            )
        raw = self._read_bounded(path)
        if len(raw) > MAX_CREDENTIAL_FILE_BYTES:
            return self._inspect_metadata(
                fingerprint=fingerprint,
                exists=True,
                kind=None,
                schema_version=None,
                permission_status=permission_status,
                updated_at=updated_at,
            )
        try:
            document = decode_document(raw)
        except _InvalidDocument:
            kind_value: CredentialKind | None = None
            schema_value: int | None = None
        else:
            kind_value = kind_of(document)
            schema_value = CREDENTIAL_SCHEMA_VERSION
        return self._inspect_metadata(
            fingerprint=fingerprint,
            exists=True,
            kind=kind_value,
            schema_version=schema_value,
            permission_status=permission_status,
            updated_at=updated_at,
        )

    @staticmethod
    def _inspect_metadata(
        *,
        fingerprint: str,
        exists: bool,
        kind: CredentialKind | None,
        schema_version: int | None,
        permission_status: CredentialPermissionStatus,
        updated_at: _dt.datetime | None,
    ) -> CredentialMetadata:
        return CredentialMetadata(
            ref_fingerprint=fingerprint,
            exists=exists,
            kind=kind,
            schema_version=schema_version,
            permission_status=permission_status,
            updated_at=updated_at,
        )

    def _directory_status(self) -> tuple[CredentialPermissionStatus, str | None]:
        """credentials 目录就绪状态：OK+目录路径，或策略拒绝状态+None。

        只读诊断用途：把 ConfigurationError 的稳定 reason 映射为权限状态 token，
        不抛配置错误；底层存储 IO 失败仍抛内部错误。
        """
        try:
            creds = self._require_ready()
        except ConfigurationError as exc:
            return (self._permission_from_reason(exc.details.get("reason")), None)
        return (CredentialPermissionStatus.OK, creds)

    @staticmethod
    def _permission_from_reason(reason: object) -> CredentialPermissionStatus:
        mapping: dict[object, CredentialPermissionStatus] = {
            REASON_NOT_INITIALIZED: CredentialPermissionStatus.NOT_INITIALIZED,
            REASON_UNSAFE_SYMLINK: CredentialPermissionStatus.UNSAFE_SYMLINK,
            REASON_NOT_A_DIRECTORY: CredentialPermissionStatus.NOT_A_DIRECTORY,
            REASON_UNSAFE_OWNER: CredentialPermissionStatus.UNSAFE_OWNER,
            # 组漂移：状态枚举冻结于 model（无 UNSAFE_GROUP），以 UNSAFE_OWNER 表达
            REASON_UNSAFE_GROUP: CredentialPermissionStatus.UNSAFE_OWNER,
            REASON_UNSAFE_PERMISSIONS: CredentialPermissionStatus.UNSAFE_PERMISSIONS,
        }
        status = mapping.get(reason)
        if status is None:
            return CredentialPermissionStatus.NOT_A_DIRECTORY
        return status

    def _read_bounded(self, path: str) -> bytes:
        """读文件但**不**做策略/解析校验（inspect 专用，上限 64 KiB）。"""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        try:
            with os.fdopen(fd, "rb") as handle:
                return handle.read(MAX_CREDENTIAL_FILE_BYTES + 1)
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc


def _require_credential_object(credential: object) -> None:
    """put/rotate 只接受三个已解析 DTO；其余类型为编程错误（TypeError）。"""
    if not isinstance(credential, (AICredential, MercadoToken, ParisCredential)):
        raise TypeError("credential must be an AICredential, MercadoToken or ParisCredential")


class ServiceCredentialReader(CredentialStore):
    """服务只读解析面（S7-01l）：Web/Worker 专用；**无任何写入口**。

    - 构造只接受显式 ``service_group_profile``（owner 固定 + 服务组 gid +
      0750/0640 矩阵）；``read``/``inspect`` 语义与管理员 ``CredentialStore``
      完全一致（逐操作复核路径链与矩阵、64 KiB 上限、严格文档解码）。
    - ``initialize``/``put``/``rotate`` 在类型面被覆盖为**调用即 TypeError**
      （零文件系统副作用、不触碰 secrets 目录）——服务进程不能借组权限创建、
      轮换或覆盖凭证；OS 层组位只有只读（目录 0750/文件 0640）作为第二重保险。
    - 与 ``CredentialStore`` 的继承关系仅为满足 ``FileCredentialResolver`` 的
      isinstance 注入面（其只调用 read）；类型名与写入口拒绝构成隔离边界。
    - repr 不泄漏路径/secret。
    """

    def __init__(
        self,
        secrets_root: str | os.PathLike[str],
        *,
        profile: CredentialSecurityProfile,
    ) -> None:
        if not isinstance(profile, CredentialSecurityProfile):
            raise TypeError("profile must be a CredentialSecurityProfile")
        if profile.group_gid is None or profile.owner_uid is None:
            raise TypeError(
                "ServiceCredentialReader requires an explicit service_group_profile "
                "(fixed owner uid + service group gid + 0750/0640 matrix)"
            )
        super().__init__(secrets_root, profile=profile)

    # ---- 写入口显式拒绝（类型面无写语义；调用即失败，零副作用） ----------

    def initialize(self) -> None:
        raise TypeError(
            "ServiceCredentialReader is a read-only service face and exposes "
            "no initialize entry; use the admin CredentialStore under OS authorization"
        )

    def put(
        self, credential_ref: str, credential: "AICredential | MercadoToken | ParisCredential"
    ) -> None:
        raise TypeError(
            "ServiceCredentialReader is a read-only service face and exposes "
            "no put entry; use the admin CredentialStore under OS authorization"
        )

    def rotate(
        self, credential_ref: str, credential: "AICredential | MercadoToken | ParisCredential"
    ) -> None:
        raise TypeError(
            "ServiceCredentialReader is a read-only service face and exposes "
            "no rotate entry; use the admin CredentialStore under OS authorization"
        )


__all__ = [
    "CredentialStore",
    "ServiceCredentialReader",
    "CredentialSecurityProfile",
    "private_owner_profile",
    "service_group_profile",
]
