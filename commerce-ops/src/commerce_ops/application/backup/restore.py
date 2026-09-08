"""只读校验后的 Files+SQLite 根级原子恢复内核（S7-02 restore，C2）。

角色与边界：

- 本模块实现**恢复内核**：只接受调用方显式传入的 ``backup_root`` /
  ``target_data_root`` / ``secrets_root`` / ``forbidden_roots`` / ``evidence_dir``
  与注入的写锁/门禁/审计；**绝不读取环境变量、不创建或读取 secrets、不触碰任何
  正式运行态**。目标数据根必须是全新空目录（或与 manifest 整树精确一致），本内核
  不实现 CLI、迁移或对备份创建逻辑的任何修改。
- 冻结顺序（接受标准 §4.4/§4.5 恢复语义）：CLI Admin + ``system.restore`` 门禁
  （在任何目标写入/创建 staging 之前）→ 复用既有 ``verify_backup`` 对备份做完整
  只读重算确认（含落盘 verify-report 逐字节比对）→ 在**目标父目录**创建 sibling
  staging → 逐文件 ``O_NOFOLLOW`` 复制并按 manifest 校验 → 整树自洽 + SQLite
  integrity/FK/schema 三查 + DB 行↔Revision↔blob 引用校验 → **只经一次根级
  ``os.rename`` 激活完整目标**（禁止逐组件激活；``os.replace`` 目录语义与
  ``os.rename`` 一致，均为单次目录交换）。
- 目标约束（fail-closed）：目标必须不存在或为**空真实目录**；目标自身与**任一既存
  祖先**（从文件系统根逐级向下 lstat，不只查直接父目录）不得是符号链接、父目录
  必须为已存在真实目录，拒绝非空/隐藏内容与未知类型；目标与备份/secrets/forbidden
  root 的 realpath 重叠一律拒绝（``target_overlap``）。既有目标与 manifest **整树
  精确一致**
  （文件集合/大小/哈希一致、目录集合与恢复产物形状一致、无多余目录/未知占位）→
  ``already_restored`` 零写；任何漂移 → ``activation_conflict``，绝不覆盖。
- 祖先链检查同义覆盖 ``evidence_dir``：报告只写入显式证据目录，且该目录连同全部
  既存祖先必须是真实目录（无中间符号链接），防止证据经中间 symlink 逃逸到非预期
  位置。调用方应传解析后的真实路径（开发机 macOS 的 ``/tmp``/``/var`` 属系统
  别名 symlink，传 ``/private/tmp``/``/private/var`` 形态的真实路径）。
- 原子边界：复制/校验/rename 前的任意故障都清理 sibling staging、不留半根；
  ``os.rename`` 是单次原子目录交换——激活后故障（父目录 fsync/证据/审计失败）由
  **重复调用**经整树精确比对识别为 ``already_restored`` 收敛；rename 因目标被并发
  写方占用而失败时按目标现状分类（精确一致 → ``already_restored``；漂移 →
  ``activation_conflict``）。备份目录在 restore 前后内容/mtime/树结构完全不变
  （本模块对备份只读）；证据只写显式 ``evidence_dir``（确定性 restore-report）或
  经 ``RestoreResult.report`` 交回调用方输出。
- 恢复产物的树形状 = manifest 锚定的 payload 树 + 固定受管空目录
  （``db`` / ``revisions`` / ``media-blobs``）：不含 manifest/verify-report 等备份
  元数据，也不含 ``staging``（非权威、从不备份）。目录按平台约定 ``0o700``、
  文件 ``0o600``。
- 门禁边界：本内核只**消费**注入门禁的 ``require_write_allowed(context,
  "system.restore")`` 判定并原样传播其拒绝。``system.restore`` 是否进入
  ``MAINTENANCE_READ_ONLY_ALLOWLIST`` 属 Stage 7 门禁/CLI 组合波次决策（本模块
  不修改 ``write_gate``）；注入的写锁用于串行化整段目标写区间（并发 restore /
  平台写方互斥，锁对象由组合根构造——本服务不创建/不写任何数据根）。
- 稳定 reason token：复用 ``contracts`` 既有 token（``cli_source_required`` /
  ``admin_capability_required`` / ``storage_failure`` / ``corrupt_backup`` /
  ``manifest_mismatch`` / SQLite 三查 token 等）。恢复专属 token
  （``activation_conflict`` / ``target_overlap`` / ``unsafe_target`` /
  ``unsafe_target_parent`` / ``target_parent_missing`` / ``invalid_evidence_dir``）
  为本模块局部冻结，待后续波次升入 ``contracts`` 前由 Codex 审核。公开错误
  message 稳定、details 只含 reason，不携带路径/正文/哈希对应内容。

只使用 Python 标准库 + 既有 Application 合同/路径布局常量/备份内核只读原语。
"""

from __future__ import annotations

import os
import secrets
import stat
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Source,
    ensure_aware_datetime,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.system import MaintenanceWriteGate
from commerce_ops.infrastructure.paths import (
    atomic_write_bytes,
    fsync_directory,
    read_regular_file,
    write_file_synced,
)

from . import verify as _verify
from .contracts import (
    MANIFEST_FILENAME,
    BackupManifest,
    LedgerEntry,
    canonical_json_bytes,
    clean_backup_id,
    clean_event_id,
    sha256_hex,
)
from .contracts import (
    REASON_ADMIN_CAPABILITY_REQUIRED,
    REASON_CLI_SOURCE_REQUIRED,
    REASON_CORRUPT_BACKUP,
    REASON_MANIFEST_MISMATCH,
    REASON_STORAGE_FAILURE,
)
from .verify import check_database_three, verify_backup

# ---------------------------------------------------------------------------
# 冻结常量（本模块局部；见模块 docstring）
# ---------------------------------------------------------------------------

#: 注入门禁消费的操作 token（精确字符串；门禁判定原样传播）。
RESTORE_OPERATION: Final[str] = "system.restore"

#: 审计 action / object token（与 backup.create 同族）。
ACTION_RESTORE: Final[str] = "backup.restore"
OBJECT_TYPE_BACKUP: Final[str] = "backup"

#: restore-report 机器 schema（确定性证据；新增字段须 Codex 审核）。
RESTORE_REPORT_SCHEMA_VERSION: Final[int] = 1
KIND_RESTORE_REPORT: Final[str] = "commerce-ops-restore-report"

#: 结果状态 token（frozen；``already_restored`` = 幂等零写）。
STATUS_RESTORED: Final[str] = "restored"
STATUS_ALREADY_RESTORED: Final[str] = "already_restored"

#: 恢复专属稳定 reason token（本模块局部冻结；升入 contracts 前由 Codex 审核）。
REASON_ACTIVATION_CONFLICT: Final[str] = "activation_conflict"
REASON_TARGET_OVERLAP: Final[str] = "target_overlap"
REASON_UNSAFE_TARGET: Final[str] = "unsafe_target"
REASON_UNSAFE_TARGET_PARENT: Final[str] = "unsafe_target_parent"
REASON_TARGET_PARENT_MISSING: Final[str] = "target_parent_missing"
REASON_INVALID_EVIDENCE_DIR: Final[str] = "invalid_evidence_dir"

#: sibling staging 前缀（与备份 create 的 ``.backup-staging-`` 区分）。
_STAGING_PREFIX: Final[str] = ".restore-staging-"
_DIR_MODE: Final[int] = 0o700
_FILE_MODE: Final[int] = 0o600

#: 恢复专属机器证据文件名前缀（``<prefix><backup_id>.json``；backup_id 已按
#: 不透明 token 校验，可安全作单文件名组件）。
RESTORE_REPORT_FILENAME_PREFIX: Final[str] = "restore-report-"

#: 目标前置评估的内部状态 token（非公开机器码）。
_TARGET_PROCEED: Final[str] = "proceed"
_TARGET_CONFLICT: Final[str] = "conflict"
_TARGET_UNSAFE: Final[str] = "unsafe"


# ---------------------------------------------------------------------------
# 低层只读/受限写原语（本模块局部；镜像同包内核既有关闭纪律）
# ---------------------------------------------------------------------------


def _storage_error() -> CommerceOpsError:
    return CommerceOpsError(
        "restore storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": REASON_STORAGE_FAILURE},
    )


def _ls_kind(path: str) -> str:
    """lstat 分类（'missing'/'dir'/'file'/'symlink'/'other'）；IO 失败 → 内部错误。"""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise _storage_error() from exc
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        return "file"
    return "other"


def _require_real_directory_chain(
    path: str, *, what: str, missing_reason: str, unsafe_reason: str
) -> None:
    """要求 ``path`` 存在且其自身与**全部既存祖先**都是真实目录（无符号链接）。

    从文件系统根向 ``path`` 逐级 ``lstat``：任一既存组件是符号链接或非目录 →
    ``ConfigurationError``（``unsafe_reason``）——直接父目录与任意**中间祖先**
    symlink 都被拒绝，不依赖 ``os.path.realpath`` 的最长既存前缀解析，防止写入经
    中间 symlink 逃逸到调用方未指定的位置。

    - 只接受已 ``normpath`` 的绝对路径；逐级向下的过程中第一个缺失组件即说明
      ``path`` 不存在 → ``ConfigurationError``（``missing_reason``）；
    - 检查窗口与路径写操作之间的 TOCTOU 竞态与同仓其它路径式写入原语同风险
      （写方应持全局写锁并配合 forbidden/backup realpath 重叠收口）。
    """
    components = path.split(os.sep)
    if not components or components[0] != "":
        raise _storage_error()
    probe = os.sep
    for part in components[1:]:
        if not part:
            continue
        probe = os.path.join(probe, part)
        try:
            info = os.lstat(probe)
        except FileNotFoundError:
            raise ConfigurationError(
                f"{what} does not exist",
                details={"reason": missing_reason},
            ) from None
        except OSError as exc:
            raise _storage_error() from exc
        if stat.S_ISLNK(info.st_mode):
            raise ConfigurationError(
                f"{what} must not have symbolic-link ancestors",
                details={"reason": unsafe_reason},
            )
        if not stat.S_ISDIR(info.st_mode):
            raise ConfigurationError(
                f"{what} must be a real directory",
                details={"reason": unsafe_reason},
            )


def _clean_explicit_path(value: object, *, field: str) -> str:
    """显式路径的调用方清洗：字符串、非空、无控制字符、绝对路径、normpath。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            details={"field": field, "reason": "control_characters"},
        )
    if not os.path.isabs(stripped):
        raise InvalidArgumentError(
            f"{field} must be an absolute path",
            details={"field": field, "reason": "not_absolute"},
        )
    return os.path.normpath(stripped)


def _require_cli_admin(context: ExecutionContext) -> None:
    """恢复只接受 CLI Admin 上下文（与备份/写门禁切换同语义）。"""
    if context.source is not Source.CLI:
        raise PermissionDeniedError(
            "restore requires a cli execution context",
            details={"reason": REASON_CLI_SOURCE_REQUIRED},
        )
    if not context.has_capability(Capability.ADMIN):
        raise PermissionDeniedError(
            "restore requires the admin capability",
            details={"reason": REASON_ADMIN_CAPABILITY_REQUIRED},
        )


def _is_within_or_equal(base: str, candidate: str) -> bool:
    """``candidate`` 词法上等于 ``base`` 或位于其下。"""
    return candidate == base or candidate.startswith(base + os.sep)


def _overlaps(real_a: str, real_b: str) -> bool:
    """两个 realpath 相同或相互嵌套 → True（重叠）；否则 False。"""
    return real_a == real_b or _is_within_or_equal(real_a, real_b) or _is_within_or_equal(
        real_b, real_a
    )


def _remove_tree(root: str) -> None:
    """best-effort 受限递归删除本实现创建的 staging（拒绝符号链接/未知条目）。

    只处理常规文件与真实目录；符号链接/其它占位分支不跟随、不删除，绝不对
    staging 根以外路径做任何操作。与备份内核同纪律。
    """

    def remove_directory(directory: str) -> None:
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            return
        for name in names:
            path = os.path.join(directory, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                try:
                    os.unlink(path)
                except OSError:
                    pass
            elif stat.S_ISDIR(info.st_mode):
                remove_directory(path)
            else:
                continue
        try:
            os.rmdir(directory)
        except OSError:
            pass

    remove_directory(root)


def _fsync_staging_directories(staging_root: str, directories: frozenset[str]) -> None:
    """把 staging 树内全部目录（含根）逐级 fsync（rename 前持久化目录项）。"""
    ordered = [""] + sorted(directories, key=lambda relative: relative.count("/"))
    for relative in ordered:
        path = staging_root if not relative else os.path.join(staging_root, relative)
        try:
            fsync_directory(path)
        except CommerceOpsError:
            raise
        except OSError as exc:
            raise _storage_error() from exc


# ---------------------------------------------------------------------------
# 恢复树形状 / 只读整树扫描（manifest 整树精确比对的数据源）
# ---------------------------------------------------------------------------


def _expected_restored_shape(manifest: BackupManifest) -> frozenset[str]:
    """manifest 决定的恢复树目录集合（含空受管目录 db/revisions/media-blobs）。

    恢复产物不含备份元数据（manifest/verify-report）与 staging：目录 = 全部
    payload 文件祖先目录 ∪ {revisions, media-blobs}（空备份也产出空受管目录，
    与 ``DataPaths`` 受管布局一致；db 目录由 db payload 文件隐含）。
    """
    directories: set[str] = {"revisions", "media-blobs"}
    for entry in manifest.files:
        relative_dir = os.path.dirname(entry.relpath)
        parts = relative_dir.split("/") if relative_dir else ()
        for index in range(1, len(parts) + 1):
            directories.add("/".join(parts[:index]))
    return frozenset(directories)


def _scan_tree(root: str) -> tuple[frozenset[str], dict[str, tuple[int, str]]] | None:
    """只读扫描 ``root``：返回 (目录 relpath 集合, 文件 relpath→(size, sha256))。

    根必须已确认为真实目录。任何符号链接/未知占位 → ``None``（不匹配）；IO 失败
    → 稳定内部错误。逐文件 ``O_NOFOLLOW`` 读取并计算 sha256。
    """
    directories: set[str] = set()
    files: dict[str, tuple[int, str]] = {}
    unsafe = False

    def walk(directory: str, relative: str) -> None:
        nonlocal unsafe
        try:
            names = sorted(os.listdir(directory))
        except OSError as exc:
            raise _storage_error() from exc
        for name in names:
            path = os.path.join(directory, name)
            child_relative = f"{relative}/{name}" if relative else name
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                unsafe = True
                continue
            except OSError as exc:
                raise _storage_error() from exc
            if stat.S_ISLNK(info.st_mode):
                unsafe = True
                continue
            if stat.S_ISDIR(info.st_mode):
                directories.add(child_relative)
                walk(path, child_relative)
            elif stat.S_ISREG(info.st_mode):
                files[child_relative] = (int(info.st_size), "")
            else:
                unsafe = True

    walk(root, "")
    if unsafe:
        return None
    finalized: dict[str, tuple[int, str]] = {}
    for relative, (size, _digest) in files.items():
        content = read_regular_file(os.path.join(root, relative))
        if len(content) != size:
            raise _storage_error()
        finalized[relative] = (size, sha256_hex(content))
    return frozenset(directories), finalized


def _tree_matches_manifest(root: str, manifest: BackupManifest) -> bool:
    """整树精确一致判定：文件集合+大小+sha256 与 manifest 完全一致、目录集合与
    恢复产物形状完全一致，且无符号链接/未知占位/多余目录（含隐藏内容与
    ``staging`` 等空目录 → 不匹配，fail-closed）。"""
    scan = _scan_tree(root)
    if scan is None:
        return False
    directories, files = scan
    if directories != _expected_restored_shape(manifest):
        return False
    if set(files) != {entry.relpath for entry in manifest.files}:
        return False
    expected = {entry.relpath: (entry.size, entry.sha256) for entry in manifest.files}
    for relative, (size, digest) in files.items():
        expected_size, expected_digest = expected[relative]
        if size != expected_size or digest != expected_digest:
            return False
    return True


# ---------------------------------------------------------------------------
# staging 目录准备 / 复制
# ---------------------------------------------------------------------------


def _new_sibling_staging(parent: str) -> str:
    """在目标父目录内创建随机私有 sibling staging（``0o700``；命名带稳定前缀）。"""
    for _ in range(100):
        candidate = os.path.join(parent, f"{_STAGING_PREFIX}{secrets.token_hex(8)}")
        try:
            os.mkdir(candidate, _DIR_MODE)
        except FileExistsError:
            continue
        except OSError as exc:
            raise _storage_error() from exc
        try:
            fsync_directory(parent)
        except OSError as exc:
            raise _storage_error() from exc
        return candidate
    raise _storage_error()


def _make_restored_dirs(staging_root: str, directories: frozenset[str]) -> None:
    """在 staging 内创建恢复产物目录（按深度排序；全部为本实现新建）。"""
    ordered = sorted(directories, key=lambda relative: relative.count("/"))
    for relative in ordered:
        path = os.path.join(staging_root, relative)
        kind = _ls_kind(path)
        if kind == "dir":
            continue
        if kind != "missing":
            raise _storage_error()
        try:
            os.mkdir(path, _DIR_MODE)
        except OSError as exc:
            raise _storage_error() from exc


def _copy_payload_verified(staging_root: str, backup_root: str, manifest: BackupManifest) -> None:
    """逐文件从备份复制到 staging 并按 manifest 校验（``O_NOFOLLOW``，不跟随链接）。

    每个源文件全量读取（``O_NOFOLLOW``）；尺寸或内容 sha256 与 manifest 不一致 →
    ``manifest_mismatch``（备份在验证后漂移，fail-closed）。副本以
    ``O_EXCL|O_NOFOLLOW`` 新建并 fsync；副本字节随后由整树复核兜底。
    """
    for entry in sorted(manifest.files, key=lambda item: item.relpath):
        source = os.path.join(backup_root, entry.relpath)
        content = read_regular_file(source)
        if len(content) != entry.size or sha256_hex(content) != entry.sha256:
            raise InvalidStateError(
                "a restore source file no longer matches its manifest",
                details={"reason": REASON_MANIFEST_MISMATCH},
            )
        destination = os.path.join(staging_root, entry.relpath)
        try:
            write_file_synced(destination, content, mode=_FILE_MODE)
        except CommerceOpsError:
            raise
        except OSError as exc:
            raise _storage_error() from exc


# ---------------------------------------------------------------------------
# 机器证据 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RestoreReport:
    """确定性 restore-report（schema_version 1；字段冻结于本模块 docstring）。

    ``canonical_bytes`` 即证据文件的字节：只含由 manifest + 恢复树完全决定的字段
    （无时间/耗时/随机 id），同备份同结果重复执行字节一致。
    """

    status: str
    backup_id: str
    manifest_sha256: str
    sqlite_integrity: tuple[str, ...]
    sqlite_foreign_keys: tuple[tuple[str, str, str, int], ...]
    sqlite_schema_version: int
    sqlite_ledger: tuple[LedgerEntry, ...]
    files_expected: int
    files_checked: int
    files_bytes: int
    references_revisions: int
    references_blobs: int

    def to_jsonable(self) -> dict[str, object]:
        return {
            "schema_version": RESTORE_REPORT_SCHEMA_VERSION,
            "kind": KIND_RESTORE_REPORT,
            "status": self.status,
            "backup_id": self.backup_id,
            "manifest_sha256": self.manifest_sha256,
            "sqlite": {
                "integrity": "ok",
                "foreign_keys": [
                    {"table": table, "rowid": rowid, "parent": parent, "fkid": fkid}
                    for (table, rowid, parent, fkid) in self.sqlite_foreign_keys
                ],
                "schema_version": self.sqlite_schema_version,
                "ledger": [entry.to_jsonable() for entry in self.sqlite_ledger],
            },
            "files": {
                "expected": self.files_expected,
                "checked": self.files_checked,
                "bytes": self.files_bytes,
            },
            "references": {
                "revisions": self.references_revisions,
                "blobs": self.references_blobs,
            },
        }

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_jsonable())


@dataclass(frozen=True, slots=True)
class RestoreResult:
    """一次恢复的确定性结果（``restored`` 与幂等 ``already_restored`` 共用）。

    ``report`` / ``restore_report_sha256`` 为调用方可持久化的机器证据；证据文件
    只写显式 ``evidence_dir``。
    """

    status: str
    backup_id: str
    manifest_sha256: str
    target_data_root: str
    restore_report_sha256: str
    report: RestoreReport

    def to_jsonable(self) -> dict[str, object]:
        return {
            "status": self.status,
            "backup_id": self.backup_id,
            "manifest_sha256": self.manifest_sha256,
            "target_data_root": self.target_data_root,
            "restore_report_sha256": self.restore_report_sha256,
            "report": self.report.to_jsonable(),
        }


def _build_report(
    *,
    status: str,
    manifest: BackupManifest,
    facts: object,
    references_revisions: int,
    references_blobs: int,
) -> RestoreReport:
    """由 manifest + 恢复树 DB 事实装配确定性报告。"""
    return RestoreReport(
        status=status,
        backup_id=manifest.backup_id,
        manifest_sha256=manifest.sha256,
        sqlite_integrity=tuple(getattr(facts, "integrity")),
        sqlite_foreign_keys=tuple(getattr(facts, "foreign_key_violations")),
        sqlite_schema_version=int(getattr(facts, "schema_version")),
        sqlite_ledger=tuple(getattr(facts, "ledger")),
        files_expected=len(manifest.files),
        files_checked=len(manifest.files),
        files_bytes=sum(entry.size for entry in manifest.files),
        references_revisions=references_revisions,
        references_blobs=references_blobs,
    )


# ---------------------------------------------------------------------------
# 恢复服务
# ---------------------------------------------------------------------------


class RestoreService:
    """根级原子恢复服务：只读确认备份 → sibling staging → 整树校验 → 一次 rename。

    依赖注入（真实对象在组合根注入，结构满足即可）：

    - ``gate``：``MaintenanceWriteGate``（消费 ``require_write_allowed`` 的
      ``system.restore`` 判定；判定失败原样传播，不扩展 allowlist）。
    - ``write_lock``：全局跨进程写锁（进入/退出上下文；真实实现
      ``infrastructure.locking.GlobalWriteLock``，锁文件路径由组合根提供——本服务
      不创建/不写任何数据根，锁父目录须已存在）。
    - ``audit_repository``（可选）：管理审计端口（``AuditEventRepository``）；未注入
      时照常执行（审计可用性不是恢复前置条件）。

    本服务不构造 ``DataPaths``/``RuntimeConfig``、不读环境变量、不读 secrets。
    """

    def __init__(
        self,
        *,
        gate: MaintenanceWriteGate,
        write_lock: object,
        audit_repository: AuditEventRepository | None = None,
    ) -> None:
        if not isinstance(gate, MaintenanceWriteGate):
            raise TypeError("gate must be a MaintenanceWriteGate instance")
        if write_lock is None or not hasattr(write_lock, "acquire"):
            raise TypeError("write_lock must provide the global write lock protocol")
        if audit_repository is not None and not isinstance(audit_repository, AuditEventRepository):
            raise TypeError("audit_repository must implement the AuditEventRepository protocol")
        self._gate = gate
        self._write_lock = write_lock
        self._audit_repository = audit_repository

    # ------------------------------------------------------------ 公开入口

    def restore(
        self,
        context: ExecutionContext,
        *,
        backup_root: str,
        target_data_root: str,
        secrets_root: str | None = None,
        forbidden_roots: tuple[str, ...] = (),
        evidence_dir: str | None = None,
        occurred_at: datetime | None = None,
        event_id: str | None = None,
    ) -> RestoreResult:
        """执行一次根级原子恢复（模块 docstring 的冻结顺序）。

        - 只接受显式路径；``secrets_root``/``forbidden_roots`` 未提供时跳过对应
          重叠检查（调用方仍负责不传入敏感路径）。
        - ``evidence_dir`` 提供时必须是已存在真实目录（含全部既存祖先无符号链接）；
          成功结果（含幂等 ``already_restored``）把确定性 restore-report 原子写入
          该目录。
        - 注入审计端口时要求显式 ``event_id`` 与 timezone-aware ``occurred_at``
          （每次尝试必须使用新的 ``event_id``，审计为追加式）。
        """
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        cleaned_backup = _clean_explicit_path(backup_root, field="backup_root")
        cleaned_target = _clean_explicit_path(target_data_root, field="target_data_root")
        if not os.path.basename(cleaned_target):
            raise InvalidArgumentError(
                "target_data_root must not be a filesystem root",
                details={"field": "target_data_root", "reason": "invalid_target"},
            )
        if not isinstance(forbidden_roots, tuple):
            raise InvalidArgumentError(
                "forbidden_roots must be a tuple of paths",
                details={"field": "forbidden_roots", "reason": "invalid_type"},
            )
        cleaned_forbidden = tuple(
            _clean_explicit_path(root, field="forbidden_root") for root in forbidden_roots
        )
        cleaned_secrets: str | None = None
        if secrets_root is not None:
            cleaned_secrets = _clean_explicit_path(secrets_root, field="secrets_root")
        cleaned_evidence: str | None = None
        if evidence_dir is not None:
            cleaned_evidence = _clean_explicit_path(evidence_dir, field="evidence_dir")
            _require_real_directory_chain(
                cleaned_evidence,
                what="the evidence directory",
                missing_reason=REASON_INVALID_EVIDENCE_DIR,
                unsafe_reason=REASON_INVALID_EVIDENCE_DIR,
            )

        # 审计参数（event_id/occurred_at 只在注入审计端口时必需；逐次尝试唯一）。
        cleaned_event_id: str | None = None
        aware_at: datetime | None = None
        if self._audit_repository is not None:
            if event_id is None:
                raise InvalidArgumentError(
                    "event_id is required when a management audit repository is injected",
                    details={"field": "event_id", "reason": "missing"},
                )
            cleaned_event_id = clean_event_id(event_id)
            if occurred_at is None:
                raise InvalidArgumentError(
                    "occurred_at is required when a management audit repository is injected",
                    details={"field": "occurred_at", "reason": "missing"},
                )
            try:
                aware_at = ensure_aware_datetime(occurred_at, field="occurred_at")
            except (TypeError, ValueError) as exc:
                raise InvalidArgumentError(
                    "occurred_at must be a timezone-aware datetime",
                    details={"field": "occurred_at", "reason": "not_a_datetime"},
                ) from exc

        # 目标写区间（目标 realpath 及其父目录内 staging）与备份、secrets、forbidden
        # root 的 realpath 严格不相交（fail-closed；词法+解析，零写）。
        self._require_no_overlap(
            target=cleaned_target,
            backup=cleaned_backup,
            secrets=cleaned_secrets,
            forbidden=cleaned_forbidden,
        )
        # 目标父目录必须已存在且为真实目录（staging 建在其内；含最近祖先符号链接拒绝）。
        self._require_target_parent(os.path.dirname(cleaned_target))

        # CLI Admin + system.restore 门禁（任何目标写入/创建 staging 之前）。
        try:
            _require_cli_admin(context)
        except PermissionDeniedError:
            if self._audit_repository is not None and cleaned_event_id is not None:
                self._append_denied(
                    context,
                    event_id=cleaned_event_id,
                    occurred_at=aware_at,  # type: ignore[arg-type]
                    backup_id=_backup_id_or_none(cleaned_backup),
                )
            raise
        self._gate.require_write_allowed(context, RESTORE_OPERATION)

        # 尝试主体：任何目标写入前的失败不产生 staging/目标（零写）。
        result: RestoreResult | None = None
        try:
            # 1. 只读重算并确认备份（既有 verify_backup；含 verify-report 比对）。
            verify_backup(cleaned_backup)
            manifest = self._load_manifest(cleaned_backup)

            # 2-6. 目标前置评估 + staging 构建/校验 + 单次根级激活（写锁内串行）。
            outcome = self._restore_under_lock(
                backup_root=cleaned_backup,
                target_data_root=cleaned_target,
                manifest=manifest,
            )
            state = outcome

            # 证据只写显式 evidence_dir（确定性 restore-report；原子落位）。
            report = _build_report(
                status=state["status"],
                manifest=manifest,
                facts=state["facts"],
                references_revisions=state["references_revisions"],
                references_blobs=state["references_blobs"],
            )
            result = RestoreResult(
                status=state["status"],
                backup_id=manifest.backup_id,
                manifest_sha256=manifest.sha256,
                target_data_root=cleaned_target,
                restore_report_sha256=sha256_hex(report.canonical_bytes),
                report=report,
            )
            if cleaned_evidence is not None:
                self._write_evidence(cleaned_evidence, manifest, report)
        except BaseException as exc:
            if (
                isinstance(exc, Exception)
                and self._audit_repository is not None
                and cleaned_event_id is not None
            ):
                self._append_failure(
                    context,
                    event_id=cleaned_event_id,
                    occurred_at=aware_at,  # type: ignore[arg-type]
                    backup_id=_backup_id_or_none(cleaned_backup),
                    reason=_failure_reason(exc),
                )
            raise
        if self._audit_repository is not None and cleaned_event_id is not None:
            self._append_success(
                context,
                event_id=cleaned_event_id,
                occurred_at=aware_at,  # type: ignore[arg-type]
                result=result,  # type: ignore[return-value]
            )
        return result  # type: ignore[return-value]

    # ------------------------------------------------------------ 只读确认

    def _load_manifest(self, backup_root: str) -> BackupManifest:
        """读取 manifest 并严格解析（verify_backup 已校验锚点；解析失败 → corrupt）。"""
        manifest_path = os.path.join(backup_root, MANIFEST_FILENAME)
        content = read_regular_file(manifest_path)
        try:
            return BackupManifest.parse_bytes(content)
        except InvalidArgumentError:
            raise InvalidStateError(
                "the restore source manifest is not decodable",
                details={"reason": REASON_CORRUPT_BACKUP},
            ) from None

    # ------------------------------------------------------------ 路径安全

    def _require_no_overlap(
        self,
        *,
        target: str,
        backup: str,
        secrets: str | None,
        forbidden: tuple[str, ...],
    ) -> None:
        """目标（含其父目录内 staging 写区间）与备份/secrets/forbidden 根 realpath
        相同或嵌套一律拒绝（``target_overlap``；绝不向备份或敏感根写入）。"""
        target_real = os.path.realpath(target)
        if _overlaps(target_real, os.path.realpath(backup)):
            raise ConfigurationError(
                "the restore target must not overlap the backup directory",
                details={"reason": REASON_TARGET_OVERLAP},
            )
        if secrets is not None and _overlaps(target_real, os.path.realpath(secrets)):
            raise ConfigurationError(
                "the restore target must not overlap a forbidden root",
                details={"reason": REASON_TARGET_OVERLAP},
            )
        for root in forbidden:
            if _overlaps(target_real, os.path.realpath(root)):
                raise ConfigurationError(
                    "the restore target must not overlap a forbidden root",
                    details={"reason": REASON_TARGET_OVERLAP},
                )

    def _require_target_parent(self, parent: str) -> None:
        """目标父目录必须已存在且为真实目录，且连同全部既存祖先都无符号链接
        （staging 建在其内；不自动创建）。"""
        _require_real_directory_chain(
            parent,
            what="the restore target parent",
            missing_reason=REASON_TARGET_PARENT_MISSING,
            unsafe_reason=REASON_UNSAFE_TARGET_PARENT,
        )

    # ------------------------------------------------------------ 目标评估

    def _evaluate_target(self, target: str, manifest: BackupManifest) -> str:
        """目标前置/激活期状态评估（只读）。

        - 符号链接/文件/未知占位 → ``_TARGET_UNSAFE``；
        - 缺失或空真实目录 → ``_TARGET_PROCEED``（staging 激活的前置）；
        - 非空真实目录：整树与 manifest 精确一致 → ``already_restored``；
          任何漂移/多余目录/隐藏内容/未知类型 → ``_TARGET_CONFLICT``。
        """
        kind = _ls_kind(target)
        if kind == "symlink" or kind == "file" or kind == "other":
            return _TARGET_UNSAFE
        if kind == "missing":
            return _TARGET_PROCEED
        try:
            names = os.listdir(target)
        except OSError as exc:
            raise _storage_error() from exc
        if not names:
            return _TARGET_PROCEED
        if _tree_matches_manifest(target, manifest):
            return STATUS_ALREADY_RESTORED
        return _TARGET_CONFLICT

    # ------------------------------------------------------------ 核心流程

    def _restore_under_lock(
        self, *, backup_root: str, target_data_root: str, manifest: BackupManifest
    ) -> dict[str, object]:
        """写锁内：目标评估 → sibling staging → 整树校验 → 单次根级激活。

        返回 ``state`` dict：``{"status", "facts", "references_revisions",
        "references_blobs"}``（``facts`` 为已校验 DB 的三查事实）。staging 的清理
        由本方法内部保证：任何故障都不留 sibling staging/半根；``already_restored``
        是零写路径（不创建 staging）。
        """
        parent = os.path.dirname(target_data_root)
        with self._write_lock:  # type: ignore[attr-defined]
            # 目标前置评估（fail-fast；already_restored/漂移在创建 staging 前判定）。
            state = self._evaluate_target(target_data_root, manifest)
            if state == STATUS_ALREADY_RESTORED:
                facts, references = self._inspect_restored_tree(target_data_root, manifest)
                return self._state(
                    STATUS_ALREADY_RESTORED, facts, references
                )
            if state == _TARGET_CONFLICT:
                raise ConflictError(
                    "the restore target carries content that drifts from the manifest",
                    details={"reason": REASON_ACTIVATION_CONFLICT},
                )
            if state == _TARGET_UNSAFE:
                raise ConfigurationError(
                    "the restore target must be a real directory or not exist",
                    details={"reason": REASON_UNSAFE_TARGET},
                )

            # sibling staging + 逐文件 O_NOFOLLOW 复制（按 manifest 校验）。
            staging_root = _new_sibling_staging(parent)
            try:
                _make_restored_dirs(staging_root, _expected_restored_shape(manifest))
                _copy_payload_verified(staging_root, backup_root, manifest)

                # 整树自洽 + SQLite 三查 + DB 行↔Revision↔blob 引用校验。
                facts, references = self._verify_staging_tree(staging_root, manifest)

                # 目录项持久化后单次根级 rename 激活完整目标（禁止逐组件激活）。
                _fsync_staging_directories(staging_root, _expected_restored_shape(manifest))
                try:
                    os.rename(staging_root, target_data_root)
                except OSError as exc:
                    # rename 原子失败（目标被并发写方占用等）：按目标现状分类。
                    current = self._evaluate_target(target_data_root, manifest)
                    if _ls_kind(staging_root) == "dir":
                        _remove_tree(staging_root)
                    if current == STATUS_ALREADY_RESTORED:
                        facts, references = self._inspect_restored_tree(
                            target_data_root, manifest
                        )
                        return self._state(STATUS_ALREADY_RESTORED, facts, references)
                    if current == _TARGET_CONFLICT:
                        raise ConflictError(
                            "the restore target carries content that drifts from the manifest",
                            details={"reason": REASON_ACTIVATION_CONFLICT},
                        ) from exc
                    if current == _TARGET_UNSAFE:
                        raise ConfigurationError(
                            "the restore target must be a real directory or not exist",
                            details={"reason": REASON_UNSAFE_TARGET},
                        ) from exc
                    raise _storage_error() from exc
            except BaseException:
                if _ls_kind(staging_root) == "dir":
                    _remove_tree(staging_root)
                raise
            # rename 已成功：持久化父目录目录项；失败上抛，重试经整树比对收敛。
            try:
                fsync_directory(parent)
            except OSError as exc:
                raise _storage_error() from exc
            return self._state(STATUS_RESTORED, facts, references)

    @staticmethod
    def _state(status: str, facts: object, references: tuple[int, int]) -> dict[str, object]:
        return {
            "status": status,
            "facts": facts,
            "references_revisions": references[0],
            "references_blobs": references[1],
        }

    def _verify_staging_tree(
        self, staging_root: str, manifest: BackupManifest
    ) -> tuple[object, tuple[int, int]]:
        """staging 整树复核：文件集合/尺寸/哈希 == manifest 且目录形状一致；随后
        SQLite 三查（integrity/FK/schema 台账）与 DB 行↔Revision↔blob 引用校验。

        三查/引用失败映射既有稳定 reason（``integrity_failure`` 等）并 fail-closed；
        整树自洽失败（本实现写入后仍不符）→ 稳定内部错误。
        """
        if not _tree_matches_manifest(staging_root, manifest):
            raise _storage_error()
        db_path = os.path.join(staging_root, self._db_relpath(manifest))
        facts = check_database_three(db_path)
        references = _verify._verify_references(staging_root, db_path, manifest)
        return facts, references

    def _inspect_restored_tree(
        self, target_data_root: str, manifest: BackupManifest
    ) -> tuple[object, tuple[int, int]]:
        """``already_restored`` 路径的只读复核：既有目标整树已与 manifest 精确一致，
        再对目标 DB 执行三查与引用复核（读面；零写）。"""
        db_path = os.path.join(target_data_root, self._db_relpath(manifest))
        facts = check_database_three(db_path)
        references = _verify._verify_references(target_data_root, db_path, manifest)
        return facts, references

    @staticmethod
    def _db_relpath(manifest: BackupManifest) -> str:
        return next(entry.relpath for entry in manifest.files if entry.kind == "db")

    # ------------------------------------------------------------ 证据

    def _write_evidence(
        self, evidence_dir: str, manifest: BackupManifest, report: RestoreReport
    ) -> None:
        """把确定性 restore-report 原子写入显式证据目录（幂等覆盖同字节内容）。"""
        filename = f"{RESTORE_REPORT_FILENAME_PREFIX}{manifest.backup_id}.json"
        destination = os.path.join(evidence_dir, filename)
        try:
            atomic_write_bytes(destination, report.canonical_bytes, mode=_FILE_MODE)
        except CommerceOpsError:
            raise
        except OSError as exc:
            raise _storage_error() from exc

    # ------------------------------------------------------------ 审计（可选）

    def _append_success(
        self,
        context: ExecutionContext,
        *,
        event_id: str,
        occurred_at: datetime,
        result: RestoreResult,
    ) -> None:
        event = AuditEvent.from_context(
            context,
            event_id=event_id,
            action=ACTION_RESTORE,
            object_type=OBJECT_TYPE_BACKUP,
            object_id=result.backup_id,
            result=AuditResult.SUCCESS,
            change_summary={
                "status": result.status,
                "manifest_sha256": result.manifest_sha256,
                "restore_report_sha256": result.restore_report_sha256,
            },
            reason="data root restored" if result.status == STATUS_RESTORED else "already restored",
            occurred_at=occurred_at,
        )
        self._audit_repository.append(event)  # type: ignore[union-attr]

    def _append_failure(
        self,
        context: ExecutionContext,
        *,
        event_id: str,
        occurred_at: datetime,
        backup_id: str | None,
        reason: str,
    ) -> None:
        """失败/阻断审计追加（best-effort：绝不掩盖原始错误；缺 backup_id 则跳过）。"""
        if backup_id is None:
            return
        try:
            event = AuditEvent.from_context(
                context,
                event_id=event_id,
                action=ACTION_RESTORE,
                object_type=OBJECT_TYPE_BACKUP,
                object_id=backup_id,
                result=AuditResult.FAILURE,
                change_summary={"backup_id": backup_id, "reason": reason},
                reason=reason,
                occurred_at=occurred_at,
            )
            self._audit_repository.append(event)  # type: ignore[union-attr]
        except Exception:
            pass

    def _append_denied(
        self,
        context: ExecutionContext,
        *,
        event_id: str,
        occurred_at: datetime,
        backup_id: str | None,
    ) -> None:
        if backup_id is None:
            return
        try:
            event = AuditEvent.from_context(
                context,
                event_id=event_id,
                action=ACTION_RESTORE,
                object_type=OBJECT_TYPE_BACKUP,
                object_id=backup_id,
                result=AuditResult.DENIED,
                reason="restore requires a cli admin context",
                occurred_at=occurred_at,
            )
            self._audit_repository.append(event)  # type: ignore[union-attr]
        except Exception:
            pass


def _backup_id_or_none(backup_root: str) -> str | None:
    """从备份目录 basename 词法推导 audit object_id；不合 token 规则则 None。"""
    basename = os.path.basename(backup_root)
    try:
        return clean_backup_id(basename)
    except InvalidArgumentError:
        return None


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, CommerceOpsError):
        details = exc.details
        reason = details.get("reason")
        if isinstance(reason, str) and reason:
            return reason
        return exc.public_code
    return "internal_error"


__all__ = [
    "RESTORE_OPERATION",
    "ACTION_RESTORE",
    "RESTORE_REPORT_SCHEMA_VERSION",
    "KIND_RESTORE_REPORT",
    "STATUS_RESTORED",
    "STATUS_ALREADY_RESTORED",
    "REASON_ACTIVATION_CONFLICT",
    "REASON_TARGET_OVERLAP",
    "REASON_UNSAFE_TARGET",
    "REASON_UNSAFE_TARGET_PARENT",
    "REASON_TARGET_PARENT_MISSING",
    "REASON_INVALID_EVIDENCE_DIR",
    "RESTORE_REPORT_FILENAME_PREFIX",
    "RestoreReport",
    "RestoreResult",
    "RestoreService",
    "_tree_matches_manifest",
    "_expected_restored_shape",
]
