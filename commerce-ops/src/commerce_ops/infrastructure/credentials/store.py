"""统一安全 Credential File Store（S7-01c1）。

物理布局与安全边界（真实 secrets_root 之下；本模块**不触碰数据根、不解析
RuntimeConfig、不导入 ``paths.py``/``sqlite``/CLI/Web/Worker**）：

- 布局：``secrets_root/credentials/<credential_ref>.json``。``credential_ref`` 为
  单路径组件不透明 token（见 ``_common``），文件路径由 ref 唯一确定，不存在第二
  种映射；ref 带路径分隔符/空白/超长即拒绝（``invalid_argument``）。
- ``initialize()`` 是**显式**初始化：只允许在**已存在且安全**的 secrets_root 下
  创建 0700 ``credentials`` 目录（``os.mkdir(path, 0o700)``，umask 只会收紧，
  不做按路径 ``chmod``，避免目录被替换为符号链接后跟随修改链接目标）。构造/
  目录/文件或任一路径链元素为符号链接、非当前用户属主、权限过宽（组/其他位非
  零）一律 fail-closed；store 从不自动创建 secrets_root，也不在未初始化状态下写
  任何文件。
- 每次公开操作（读/写/inspect）都重新验证 ``credentials`` 目录路径链（无符号
  链接、真实目录、属主为当前用户、无组/其他权限位），防 TOCTOU 换链。
- 读取限制 64 KiB；只接受规范可解析且字段白名单完全匹配的文档。拒绝非 UTF-8、
  非法 JSON、任意层级重复键、顶层非 object、未知/缺失键、schema/kind/secret
  类型或内容漂移——全部映射为稳定 ConfigurationError，错误**不回显 ref/路径/
  secret**，只带固定 message 与稳定 reason token。
- 文件级：写入一律先写**同目录** 0600 临时文件 → fsync 文件 → ``os.replace``
  原子落位 → 目录 fsync。目录 fsync 失败（后替换）时恢复旧状态：``put``
  （原本不存在）移除新目标；``rotate``（原本存在）用**同目录安全备份**原子恢复
  旧内容，随后重试目录 fsync——恢复成功则旧值保留并持久化（抛稳定 storage
  错误）；恢复本身失败则抛 ``outcome_unknown`` 内部错误，**绝不声称旧值已保留**。
  replace 前任何失败都不改变旧文件；所有失败路径清理临时/备份文件（无可读残留）。
  ``put`` 创建（已存在同内容幂等、异内容 ``conflict``）；``rotate`` 替换已有文件
  （缺失 ``not_found``）。读取/落位都拒绝符号链接与非常规文件目标。并发写同一
  ref 时每个提交原子且结果为完整旧态或完整新态（后者胜）；如需跨进程互斥由上层
  全局写锁协调，本层不承担。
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

#: 稳定 message（公开错误只含固定文案 + reason token，不携带 ref/路径/secret）。
_MESSAGES = {
    REASON_NOT_INITIALIZED: "the credential store has not been initialized",
    REASON_SECRETS_ROOT_MISSING: "the secrets root does not exist",
    REASON_UNSAFE_SYMLINK: "a credential path element must not be a symbolic link",
    REASON_NOT_A_DIRECTORY: "a credential directory path element is not a directory",
    REASON_NOT_A_REGULAR_FILE: "a credential entry is not a regular file",
    REASON_UNSAFE_OWNER: "a credential path element is not owned by the current user",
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
    """统一安全 Credential File Store（构造零 IO；须显式 ``initialize``）。

    构造只做词法校验（secrets_root 必须为绝对路径，不解析符号链接、不创建目录、
    不读取内容）；所有目录/文件安全与写入都发生在显式 ``initialize`` 或后续
    公开操作中。repr 不包含任何路径。
    """

    __slots__ = ("_secrets_root", "_credentials_root")

    def __init__(self, secrets_root: str | os.PathLike[str]) -> None:
        root = ensure_absolute_lexical_root(secrets_root)
        self._secrets_root = root
        self._credentials_root = os.path.join(root, CREDENTIALS_DIRNAME)

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    # ------------------------------------------------------------ 初始化

    def initialize(self) -> None:
        """显式初始化：在已存在且安全的 secrets_root 下创建 0700 credentials 目录。

        幂等：目录已存在且安全时直接通过。根/目录/文件/任一路径链元素为符号链接、
        非当前用户、权限过宽均 fail-closed；secrets_root 缺失时抛
        ``configuration_error``。绝不创建或修改 secrets_root 之外的内容。
        """
        self._require_secure_root()
        credentials = self._credentials_root
        try:
            info = os.lstat(credentials)
        except FileNotFoundError:
            # mkdir(0o700)：umask 只会收紧权限，因此落位目录天然不宽于 0700；
            # **不做按路径 os.chmod**，避免目录被替换为符号链接后跟随修改链接
            # 目标。最终安全状态由下方 _require_ready 整体复核。
            try:
                os.mkdir(credentials, 0o700)
            except FileExistsError:
                pass  # 并发 initialize：走下方统一校验
            except OSError as exc:
                raise _internal_error(REASON_STORAGE_FAILURE) from exc
            try:
                self._fsync_directory(self._secrets_root)
            except OSError as exc:
                raise _internal_error(REASON_STORAGE_FAILURE) from exc
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        # 落位后整体复核（含链、目录、属主、权限）
        self._require_ready()

    # ------------------------------------------------------------ 安全路径校验

    def _require_secure_root(self) -> None:
        """secrets_root 必须已存在、为真实目录、属主当前用户、无组/其他权限位。"""
        root = self._secrets_root
        self._walk_chain(root, missing_reason=REASON_SECRETS_ROOT_MISSING)
        try:
            info = os.lstat(root)
        except FileNotFoundError as exc:
            raise _config_error(REASON_SECRETS_ROOT_MISSING) from exc
        except OSError as exc:
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        self._verify_private_directory(info)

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
        self._verify_private_directory(info)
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

    @staticmethod
    def _verify_private_directory(info: os.stat_result) -> None:
        """目录必须为真实目录、属主当前用户、无组/其他权限位（fail-closed）。"""
        if stat.S_ISLNK(info.st_mode):
            raise _config_error(REASON_UNSAFE_SYMLINK)
        if not stat.S_ISDIR(info.st_mode):
            raise _config_error(REASON_NOT_A_DIRECTORY)
        if info.st_uid != os.geteuid():
            raise _config_error(REASON_UNSAFE_OWNER)
        if stat.S_IMODE(info.st_mode) & 0o077:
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
        self._verify_private_file(info)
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

    @staticmethod
    def _verify_private_file(info: os.stat_result) -> None:
        """凭证文件必须属主当前用户且无组/其他权限位（读取即校验，fail-closed）。"""
        if info.st_uid != os.geteuid():
            raise _config_error(REASON_UNSAFE_OWNER)
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise _config_error(REASON_UNSAFE_PERMISSIONS)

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
        """轮换凭证：原子替换已有文件（文档先完整校验；缺失 ``not_found``）。"""
        ref = validate_credential_ref(credential_ref)
        _require_credential_object(credential)
        payload = encode_document(credential)
        self._assert_encoded_size(payload)
        existing = self._read_raw_bytes(ref)
        if existing is None:
            raise NotFoundError(
                "no credential exists under this reference to rotate",
                details={"reason": REASON_MISSING},
            )
        self._atomic_commit(ref, payload)

    def _atomic_commit(self, ref: str, payload: bytes) -> None:
        """同目录 0600 临时文件 + fsync + os.replace + 目录 fsync 的原子提交。

        后替换目录 fsync 失败（新文件已落位但持久性未确认）时恢复旧状态：
        ``put``（目标原本不存在）移除新目标；``rotate``（目标原本存在）用同目录
        安全备份原子恢复旧内容；随后重试目录 fsync。恢复成功才抛稳定
        storage 错误（此时旧值已保留且持久化）；恢复本身失败（最终落盘状态无法
        确定）抛 ``outcome_unknown`` 内部错误，**绝不声称旧值已被保留**。replace
        之前任何失败都不触碰旧文件；所有失败路径尽力清理临时/备份文件。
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
        fd: int = -1
        tmp_path: str | None = None
        backup_path: str | None = None
        try:
            # 临时文件只要求同目录 + 0600 + 随机唯一名；名称**不得依赖 ref**，
            # 避免超长 ref 使临时文件名越过 NAME_MAX。
            fd, tmp_path = tempfile.mkstemp(prefix=".cred-", suffix=".tmp", dir=credentials)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            tmp_info = os.lstat(tmp_path)
            if not stat.S_ISREG(tmp_info.st_mode) or tmp_info.st_size != len(payload):
                raise _internal_error(REASON_STORAGE_FAILURE)
            # 既有目标：先在同目录落一份 fsync 过的安全备份（0600），供后替换
            # 目录 fsync 失败时原子恢复。
            if had_old:
                backup_path = self._write_backup(credentials, old_bytes or b"")
            os.replace(tmp_path, target)
            tmp_path = None  # 已消费（不再单独清理）
            try:
                self._fsync_directory(credentials)
            except OSError as exc:
                # 新文件已落位但持久性未确认：恢复旧状态；恢复失败 → outcome_unknown
                try:
                    self._restore_after_sync_failure(credentials, target, backup_path, had_old)
                except CommerceOpsError:
                    raise
                except OSError as exc2:
                    raise _internal_error(REASON_OUTCOME_UNKNOWN) from exc2
                raise _internal_error(REASON_STORAGE_FAILURE) from exc
        except OSError as exc:
            # replace 前失败：旧文件从未被触碰
            raise _internal_error(REASON_STORAGE_FAILURE) from exc
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            for leftover in (tmp_path, backup_path):
                if leftover is None:
                    continue
                try:
                    os.unlink(leftover)
                except OSError:
                    pass

    @staticmethod
    def _read_target_bytes(path: str, info: os.stat_result) -> bytes:
        """读取既有目标原始字节（inspect 同款有界读，64 KiB 上限）。"""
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

    def _write_backup(self, credentials: str, content: bytes) -> str:
        """同目录写 0600 备份（fsync 内容后返回路径，供恢复）。

        失败时不留可读残留：写入/fsync 异常先清理自身临时文件再向上抛。
        """
        fd = -1
        backup_path: str | None = None
        try:
            fd, backup_path = tempfile.mkstemp(
                prefix=".cred-bak-", suffix=".tmp", dir=credentials
            )
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            return backup_path
        except BaseException:
            if backup_path is not None:
                try:
                    os.unlink(backup_path)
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
    def _restore_after_sync_failure(
        credentials: str, target: str, backup_path: str | None, had_old: bool
    ) -> None:
        """后替换目录 fsync 失败后的旧状态恢复（失败向上抛 OSError）。

        ``had_old``：rotate 用备份原子换回旧内容；``put`` 直接移除新目标。随后
        重试目录 fsync 使恢复持久化。任何一步失败由调用方映射为
        ``outcome_unknown``。
        """
        if had_old:
            if backup_path is None:
                raise OSError("backup missing while restoring previous credential")
            os.replace(backup_path, target)
        else:
            os.unlink(target)
        CredentialStore._fsync_directory(credentials)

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
        - 常规文件：owner/mode 决定 permission_status（OK/UNSAFE_OWNER/
          UNSAFE_PERMISSIONS）；大小超限或文档损坏时 kind/schema 为 None，
          但 exists=True 且保留更新时间/权限状态，供运维诊断。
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
        if info.st_uid != os.geteuid():
            permission_status = CredentialPermissionStatus.UNSAFE_OWNER
        elif stat.S_IMODE(info.st_mode) & 0o077:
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


# 便于外部仅作类型判定的别名（不加其它符号）。
__all__ = ["CredentialStore"]
