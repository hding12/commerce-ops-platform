"""一致备份编排服务（S7-02 backup core，B1：create + 自动 verify）。

角色与边界：

- ``BackupCreateService`` 实现 §3.1/§3.2/§3.3/§3.4 冻结顺序：CLI Admin + 维护门禁
  （``system.backup`` 精确 token，不扩展 allowlist）+ 静止点扫描 → GlobalWriteLock
  内复核静止点、源 DB 侧车/布局检查、sqlite3 在线备份、权威文件树枚举 → 锁外按
  inode/size/hash 复制 → manifest/manifest.sha256 → 自动 verify（确定性
  verify-report）→ 原子提升为正式备份目录。
- **只接受显式依赖与显式路径**：数据根经注入的 DataPaths 读面、备份根由调用方
  显式给出；本模块不读取任何环境变量、不创建正式数据根、不改动任何冻结模块。
- 备份范围 = 源数据根受管权威内容（db 快照 + revisions + media-blobs）；staging、
  secrets、日志、``.env``、原始响应等**绝不读取/复制**；任何未知条目/符号链接/
  DB 侧车/非终态行/并发漂移一律 fail-closed（稳定 reason，见 ``contracts``）。
- 只读非终态扫描表清单（**实现波次列出，供 Codex 审核**；状态值以各阶段冻结
  schema 为准）：
  - ``recovery_required``：``mutation_journal.status = 'pending'``、
    ``migration_run_intents.status = 'pending'``、
    ``migration_product_evidence.status = 'pending'``（崩溃/中断残留，先跑既有
    启动恢复/doctor）；
  - ``in_flight_work``：``channel_jobs.status IN ('pending','running')``、
    ``submissions.status IN ('queued','sending','reconciling')``（先停止 Worker 并
    让在途作业收敛）；
  - 无需新增其它表：``product_apply_intents`` / ``product_initial_hero_intents`` /
    ``mutation_intents`` 等不可变 intent 与 ``mutation_journal`` 一一对应，其
    in-flight 语义由 ``mutation_journal.pending`` 覆盖；``submission_attempts`` /
    ``media_mutations`` 是纯终态台账（无 pending 行）；交互态草稿
    （intake_sessions、hero/gallery/listing 草稿、reallocation 计划等）不属非终态
    集合：备份按原样捕获静止快照，不影响权威数据一致性。
- 幂等/冲突（§4.3，**字面完全一致**）：同 ``backup_id`` 已存在且其
  ``manifest.sha256`` 与本次候选**完全相同**（manifest canonical 字节逐字节一致，
  含 ``created_at``）→ 幂等 no-op 零写返回既有备份；已存在但
  ``manifest.sha256`` 不同（含同一备份目录内容但创建时刻不同）或无法验证 →
  ``ConflictError``（``backup_exists``），绝不覆盖。
- 审计（§3.2 证据面）：每次尝试经显式注入的管理审计端口追加一条（action
  ``backup.create``、object_type ``backup``、object_id=backup_id）；审计可用性不是
  前置条件——未注入时照常执行。失败路径的审计追加为 best-effort（绝不掩盖原始
  错误）；成功路径追加失败则上抛（备份已成立，重试走幂等 no-op 收敛）。
- 错误纪律：公开错误只含稳定 message + JSON 安全 details（reason token），不携带
  路径/正文/哈希对应内容；锁失败（``wait_timeout`` 等）原样传播既有
  ``WriteLockError``。

本模块不实现 restore/migration/CLI；正式备份目录布局与校验语义见 ``verify.py``。
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import stat
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Source,
    ensure_aware_datetime,
    to_iso8601,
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
from commerce_ops.application.system import MaintenanceWriteGate, SystemRuntimeMode
from commerce_ops.infrastructure.paths import (
    fsync_directory,
    read_regular_file,
    validate_single_component,
    write_file_synced,
)

from .contracts import (
    EXCLUSIONS,
    FILE_KIND_DB,
    FILE_KIND_MEDIA_BLOB,
    FILE_KIND_REVISION_DOC,
    MANIFEST_FILENAME,
    MANIFEST_SHA256_FILENAME,
    VERIFY_REPORT_FILENAME,
    DB_FILENAME,
    DB_LOCK_FILENAME,
    DB_RELATIVE,
    DB_SIDECAR_SUFFIXES,
    MEDIA_BLOBS_RELATIVE,
    REVISION_DOC_FILENAMES,
    REVISIONS_RELATIVE,
    SOURCE_MANAGED_DIRS,
    BackupDatabaseInfo,
    BackupFileEntry,
    BackupManifest,
    clean_backup_id,
    clean_event_id,
    sha256_hex,
)
from .contracts import (
    REASON_ADMIN_CAPABILITY_REQUIRED,
    REASON_BACKUP_EXISTS,
    REASON_CLI_SOURCE_REQUIRED,
    REASON_DB_SIDECAR_PRESENT,
    REASON_IN_FLIGHT_WORK,
    REASON_RECOVERY_REQUIRED,
    REASON_SOURCE_DRIFT,
    REASON_STORAGE_FAILURE,
    REASON_UNKNOWN_SOURCE_CONTENT,
)
from .verify import (
    check_database_three,
    compute_backup_verify_report,
    inspect_database_file,
    require_ledger_matches_software,
)

_ACTION_BACKUP_CREATE = "backup.create"
_OBJECT_TYPE_BACKUP = "backup"

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_STAGING_PREFIX = ".backup-staging-"
_BUSY_TIMEOUT_MS = 5_000

# 每个 SQLite 在线备份阶段的最大页数（-1 = 一次完成；保持默认语义为一次全量）。
_BACKUP_PAGES = -1


def _internal_storage() -> CommerceOpsError:
    return CommerceOpsError(
        "backup storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": REASON_STORAGE_FAILURE},
    )


def _blocked(reason: str, message: str) -> None:
    raise InvalidStateError(message, details={"reason": reason})


@dataclass(frozen=True, slots=True)
class BackupCreateResult:
    """一次备份 create 的确定性结果（新建与幂等 no-op 共用）。"""

    status: str  # created | idempotent_noop
    backup_id: str
    backup_dir: str
    manifest_sha256: str
    verify_report_sha256: str | None

    def to_jsonable(self) -> dict[str, object]:
        return {
            "status": self.status,
            "backup_id": self.backup_id,
            "backup_dir": self.backup_dir,
            "manifest_sha256": self.manifest_sha256,
            "verify_report_sha256": self.verify_report_sha256,
        }


@dataclass(frozen=True, slots=True)
class _SourceEntry:
    """锁内枚举出的一个受管权威文件（stat 级；随后锁外读取）。"""

    relpath: str
    kind: str
    source_path: str
    size: int
    dev: int
    ino: int


def _clean_explicit_path(value: object, *, field: str) -> str:
    """显式路径的调用方清洗：绝对、非空、无控制字符（词法；不触碰文件系统）。"""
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
    """备份只接受 CLI Admin 上下文（与写门禁切换同语义）。"""
    if context.source is not Source.CLI:
        raise PermissionDeniedError(
            "backup requires a cli execution context",
            details={"reason": REASON_CLI_SOURCE_REQUIRED},
        )
    if not context.has_capability(Capability.ADMIN):
        raise PermissionDeniedError(
            "backup requires the admin capability",
            details={"reason": REASON_ADMIN_CAPABILITY_REQUIRED},
        )


def _ls_kind(path: str) -> str:
    """lstat 分类（'missing'/'dir'/'file'/'symlink'/'other'）；IO 失败 → 内部错误。"""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise _internal_storage() from exc
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        return "file"
    return "other"


def _is_within_or_equal(base: str, candidate: str) -> bool:
    return candidate == base or candidate.startswith(base + os.sep)


def _require_disjoint(*, backup_real: str, data_real: str, secrets_real: str) -> None:
    """备份目录必须与数据根/secrets 根 realpath 严格不相交（§4.2）。"""
    for label, root in (("data", data_real), ("secrets", secrets_real)):
        if backup_real == root:
            raise ConfigurationError(
                "the backup directory must be outside the managed data and secrets roots",
                details={"reason": "identical"},
            )
        if _is_within_or_equal(root, backup_real) or _is_within_or_equal(backup_real, root):
            raise ConfigurationError(
                "the backup directory must be outside the managed data and secrets roots",
                details={"reason": "nested"},
            )


def _open_read_only_uri(db_path: str) -> str:
    """SQLite 只读 URI（mode=ro，不创建文件；路径安全引号）。"""
    return f"file:{quote(os.path.abspath(db_path), safe='/')}?mode=ro"


# ---------------------------------------------------------------------------
# 静止点扫描（只读；reason 清单见模块 docstring）
# ---------------------------------------------------------------------------

# (表名, 非终态状态值集合)
_RECOVERY_REQUIRED_SCANS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("mutation_journal", ("pending",)),
    ("migration_run_intents", ("pending",)),
    ("migration_product_evidence", ("pending",)),
)

_IN_FLIGHT_WORK_SCANS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("channel_jobs", ("pending", "running")),
    ("submissions", ("queued", "sending", "reconciling")),
)


def _scan_quiescence(db_path: str) -> str | None:
    """只读扫描冻结非终态集合；存在任一非终态行返回对应 reason，否则 None。

    查询失败（表缺失/IO）→ 稳定内部错误（schema 对齐已在调用前经台账判定）。
    """
    try:
        conn = sqlite3.connect(_open_read_only_uri(db_path), uri=True, autocommit=True)
    except sqlite3.Error as exc:
        raise _internal_storage() from exc
    try:
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        for table, states in _RECOVERY_REQUIRED_SCANS:
            placeholders = ",".join("?" for _ in states)
            row = conn.execute(
                f"SELECT count(*) FROM {table} WHERE status IN ({placeholders})",
                tuple(states),
            ).fetchone()
            if int(row[0]) > 0:
                return REASON_RECOVERY_REQUIRED
        for table, states in _IN_FLIGHT_WORK_SCANS:
            placeholders = ",".join("?" for _ in states)
            row = conn.execute(
                f"SELECT count(*) FROM {table} WHERE status IN ({placeholders})",
                tuple(states),
            ).fetchone()
            if int(row[0]) > 0:
                return REASON_IN_FLIGHT_WORK
        return None
    except sqlite3.Error as exc:
        raise _internal_storage() from exc
    finally:
        conn.close()


def _read_source_runtime_mode(snapshot_path: str) -> str:
    """从 DB 快照副本读 system_state 的 mode（无行 → 默认 maintenance_read_only）。"""
    try:
        conn = sqlite3.connect(_open_read_only_uri(snapshot_path), uri=True, autocommit=True)
    except sqlite3.Error as exc:
        raise _internal_storage() from exc
    try:
        row = conn.execute("SELECT mode FROM system_state WHERE id = 1").fetchone()
    except sqlite3.Error as exc:
        raise _internal_storage() from exc
    finally:
        conn.close()
    if row is None or row[0] is None:
        return SystemRuntimeMode.MAINTENANCE_READ_ONLY.value
    try:
        return SystemRuntimeMode(str(row[0])).value
    except ValueError as exc:
        raise _internal_storage() from exc


# ---------------------------------------------------------------------------
# 源侧检查 / 枚举（锁内 stat 级；锁外读取）
# ---------------------------------------------------------------------------


def _check_promotions_lock_directory(path: str) -> None:
    """Recognize only transient empty plan flock files; never read their contents."""
    if _ls_kind(path) == "missing":
        return
    descriptor = None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        for name in os.listdir(descriptor):
            if len(name) != 64 or any(char not in "0123456789abcdef" for char in name):
                _blocked(REASON_UNKNOWN_SOURCE_CONTENT, "the promotions lock directory carries unexpected content")
            entry = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISREG(entry.st_mode) or entry.st_size != 0 or entry.st_nlink != 1:
                _blocked(REASON_UNKNOWN_SOURCE_CONTENT, "the promotions lock entry must be an empty regular file")
    except OSError as exc:
        raise InvalidStateError(
            "the promotions lock directory is not safe to inspect",
            details={"reason": REASON_UNKNOWN_SOURCE_CONTENT},
        ) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _check_source_db_directory(db_path: str) -> None:
    """db 目录检查：只允许 {db 文件, 全局写锁文件, Worker 进程锁文件, 销售同步锁文件、活动进程锁目录}；出现任何 SQLite 侧车 → 拒绝。

    - ``-wal`` / ``-shm`` / 热 ``-journal`` 侧车 → ``db_sidecar_present``
      （不执行 checkpoint/恢复动作，拒绝在侧车未决状态下备份）；
    - 未知条目/符号链接/非目录占位 → ``unknown_source_content``。
    """
    directory = os.path.dirname(db_path)
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError as exc:
        raise ConfigurationError(
            "the data root is not initialized",
            details={"reason": "not_initialized"},
        ) from exc
    except OSError as exc:
        raise _internal_storage() from exc
    process_lock_names = ("worker-process.lock", "sales-sync.lock")
    allowed = {DB_FILENAME, DB_LOCK_FILENAME, *process_lock_names, "promotions-locks", "direct-stock-locks", "published-content-locks"}
    for name in names:
        if name.startswith(DB_FILENAME) and name[len(DB_FILENAME):] in DB_SIDECAR_SUFFIXES:
            _blocked(
                REASON_DB_SIDECAR_PRESENT,
                "the source database has pending journal sidecar files",
            )
        if name not in allowed:
            _blocked(
                REASON_UNKNOWN_SOURCE_CONTENT,
                "the source db directory carries unexpected content",
            )
    _check_promotions_lock_directory(os.path.join(directory, "promotions-locks"))
    _check_promotions_lock_directory(os.path.join(directory, "direct-stock-locks"))
    _check_promotions_lock_directory(os.path.join(directory, "published-content-locks"))
    for lock_name in process_lock_names:
        lock_kind = _ls_kind(os.path.join(directory, lock_name))
        if lock_kind not in ("missing", "file"):
            _blocked(REASON_UNKNOWN_SOURCE_CONTENT, f"the {lock_name} entry must be a regular file")
    kind = _ls_kind(os.path.join(directory, DB_FILENAME))
    if kind != "file":
        raise ConfigurationError(
            "the source database file is missing or not a regular file",
            details={"reason": "missing_database"},
        )
    lock_kind = _ls_kind(os.path.join(directory, DB_LOCK_FILENAME))
    if lock_kind == "symlink":
        _blocked(
            REASON_UNKNOWN_SOURCE_CONTENT,
            "the source db lock entry must not be a symbolic link",
        )


def _require_real_directory(path: str, *, what: str) -> None:
    kind = _ls_kind(path)
    if kind == "missing":
        raise ConfigurationError(
            "the data root is not initialized",
            details={"reason": "not_initialized"},
        )
    if kind == "symlink" or kind != "dir":
        _blocked(
            REASON_UNKNOWN_SOURCE_CONTENT,
            f"{what} must be a real directory without symbolic links",
        )


def _enumerate_source(paths: object) -> list[_SourceEntry]:
    """锁内枚举受管权威文件树（stat 级：relpath/size/dev/ino）。

    - 数据根顶层只允许受管目录集合；每个受管根必须是真实目录（无符号链接）；
    - ``revisions/<pk>/<rid>/{product.json, media-manifest.json}`` 与
      ``media-blobs/<sha256>`` 名称/形状严格校验；任何未知/损坏/符号链接条目 →
      ``unknown_source_content``；
    - ``staging`` 属非权威暂存：允许存在（真实目录）但不遍历、不备份。
    """
    data_root = paths.real_data_root
    _require_real_directory(data_root, what="the source data root")
    try:
        top_names = sorted(os.listdir(data_root))
    except OSError as exc:
        raise _internal_storage() from exc
    unknown = [name for name in top_names if name not in SOURCE_MANAGED_DIRS]
    if unknown:
        _blocked(
            REASON_UNKNOWN_SOURCE_CONTENT,
            "the source data root carries content outside the managed layout",
        )
    for name in ("db", REVISIONS_RELATIVE, MEDIA_BLOBS_RELATIVE, "staging"):
        _require_real_directory(
            os.path.join(data_root, name), what=f"the managed {name} directory"
        )

    _check_source_db_directory(paths.db_path)

    entries: list[_SourceEntry] = []

    def add(path: str, relpath: str, kind: str) -> None:
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise _internal_storage() from exc
        if not stat.S_ISREG(info.st_mode):
            _blocked(
                REASON_UNKNOWN_SOURCE_CONTENT,
                "the source tree carries an unsafe entry where a file is expected",
            )
        entries.append(
            _SourceEntry(
                relpath=relpath,
                kind=kind,
                source_path=path,
                size=int(info.st_size),
                dev=int(info.st_dev),
                ino=int(info.st_ino),
            )
        )

    # revisions / <pk> / <rid> / {product.json, media-manifest.json}
    try:
        product_names = sorted(os.listdir(paths.revisions_root))
    except OSError as exc:
        raise _internal_storage() from exc
    for product_name in product_names:
        product_dir = os.path.join(paths.revisions_root, product_name)
        kind = _ls_kind(product_dir)
        if kind == "symlink" or kind != "dir":
            _blocked(
                REASON_UNKNOWN_SOURCE_CONTENT,
                "the source revisions tree carries an unsafe entry",
            )
        try:
            validate_single_component(product_name, field="product_key")
        except InvalidArgumentError:
            _blocked(
                REASON_UNKNOWN_SOURCE_CONTENT,
                "the source revisions tree carries an invalid product key",
            )
        try:
            revision_names = sorted(os.listdir(product_dir))
        except OSError as exc:
            raise _internal_storage() from exc
        for revision_name in revision_names:
            revision_dir = os.path.join(product_dir, revision_name)
            rkind = _ls_kind(revision_dir)
            if rkind == "symlink" or rkind != "dir":
                _blocked(
                    REASON_UNKNOWN_SOURCE_CONTENT,
                    "the source revisions tree carries an unsafe entry",
                )
            try:
                validate_single_component(revision_name, field="revision_id")
            except InvalidArgumentError:
                _blocked(
                    REASON_UNKNOWN_SOURCE_CONTENT,
                    "the source revisions tree carries an invalid revision id",
                )
            try:
                revision_files = sorted(os.listdir(revision_dir))
            except OSError as exc:
                raise _internal_storage() from exc
            if set(revision_files) != REVISION_DOC_FILENAMES:
                _blocked(
                    REASON_UNKNOWN_SOURCE_CONTENT,
                    "an authoritative revision in the source is damaged",
                )
            for doc_name in sorted(REVISION_DOC_FILENAMES):
                relpath = os.path.join(
                    REVISIONS_RELATIVE, product_name, revision_name, doc_name
                )
                add(os.path.join(revision_dir, doc_name), relpath, FILE_KIND_REVISION_DOC)

    # media-blobs / <sha256>
    try:
        blob_names = sorted(os.listdir(paths.media_blobs_root))
    except OSError as exc:
        raise _internal_storage() from exc
    for blob_name in blob_names:
        blob_path = os.path.join(paths.media_blobs_root, blob_name)
        kind = _ls_kind(blob_path)
        if kind == "symlink" or kind != "file" or len(blob_name) != 64 or any(
            ch not in "0123456789abcdef" for ch in blob_name
        ):
            _blocked(
                REASON_UNKNOWN_SOURCE_CONTENT,
                "the source media-blobs tree carries an unsafe entry",
            )
        add(blob_path, os.path.join(MEDIA_BLOBS_RELATIVE, blob_name), FILE_KIND_MEDIA_BLOB)

    entries.sort(key=lambda entry: entry.relpath)
    return entries


def _source_drift() -> None:
    _blocked(REASON_SOURCE_DRIFT, "the source content changed while the backup was being read")


def _read_source_entry_bytes(entry: _SourceEntry) -> bytes:
    """锁外读取单个源文件：读前/读后 (dev, ino, size) 复核，变化 → source_drift。"""

    def snapshot() -> tuple[int, int, int]:
        kind = _ls_kind(entry.source_path)
        if kind != "file":
            _source_drift()
        try:
            info = os.lstat(entry.source_path)
        except OSError as exc:
            raise _internal_storage() from exc
        return (int(info.st_dev), int(info.st_ino), int(info.st_size))

    before = snapshot()
    if before != (entry.dev, entry.ino, entry.size):
        _source_drift()
    content = read_regular_file(entry.source_path)
    if len(content) != entry.size:
        _source_drift()
    after = snapshot()
    if after != (entry.dev, entry.ino, entry.size):
        _source_drift()
    return content


def _make_dirs(root: str, relative_dir: str) -> None:
    """在 ``root`` 下逐级创建目录（root 已存在；全部由本实现新建，无符号链接风险）。"""
    current = root
    for part in relative_dir.split("/"):
        if not part:
            continue
        current = os.path.join(current, part)
        kind = _ls_kind(current)
        if kind == "dir":
            continue
        if kind != "missing":
            raise _internal_storage()
        try:
            os.mkdir(current, _DIR_MODE)
        except OSError as exc:
            raise _internal_storage() from exc


def _remove_staging_tree(staging_root: str) -> None:
    """best-effort 受限递归删除本实现创建的 staging 目录（拒绝符号链接/未知条目）。

    只处理常规文件与目录；遇到符号链接/其它占位即停止该分支（不跟随、不删除），
    绝不对 staging 根以外的路径做任何操作。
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
                continue  # 符号链接/未知：不删除、不遍历
        try:
            os.rmdir(directory)
        except OSError:
            pass

    remove_directory(staging_root)


def _fsync_tree_directories(staging_root: str) -> None:
    """把 staging 树内全部目录逐级 fsync（提升前持久化目录项）。"""
    queue = [staging_root]
    index = 0
    while index < len(queue):
        directory = queue[index]
        index += 1
        try:
            fsync_directory(directory)
        except OSError as exc:
            raise _internal_storage() from exc
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            path = os.path.join(directory, name)
            if _ls_kind(path) == "dir":
                queue.append(path)


# ---------------------------------------------------------------------------
# 备份编排服务
# ---------------------------------------------------------------------------


class BackupCreateService:
    """一致备份服务（create）：写屏障内快照 + 锁外复制 + manifest + 自动 verify。

    依赖注入（真实对象在组合根注入，结构满足即可）：

    - ``paths``：DataPaths 只读读面（``real_data_root`` / ``real_secrets_root`` /
      ``db_path`` / ``revisions_root`` / ``media_blobs_root``）。
    - ``gate``：``MaintenanceWriteGate``（只消费 ``require_write_allowed``；
      ``system.backup`` 精确 token，不扩展 allowlist）。
    - ``write_lock``：全局跨进程写锁（进入/退出上下文；真实实现
      ``infrastructure.locking.GlobalWriteLock``，锁文件位于 db 目录内，见平台约定）。
    - ``audit_repository``（可选）：管理审计端口（``AuditEventRepository``）；未注入
      时照常执行（审计可用性不是备份前置条件）。
    """

    def __init__(
        self,
        *,
        paths: object,
        gate: MaintenanceWriteGate,
        write_lock: object,
        audit_repository: AuditEventRepository | None = None,
    ) -> None:
        if not hasattr(paths, "real_data_root") or not hasattr(paths, "real_secrets_root"):
            raise TypeError("paths must provide the managed real roots")
        for attr in ("db_path", "revisions_root", "media_blobs_root"):
            if not hasattr(paths, attr):
                raise TypeError(f"paths must provide {attr}")
        if not isinstance(gate, MaintenanceWriteGate):
            raise TypeError("gate must be a MaintenanceWriteGate instance")
        if write_lock is None or not hasattr(write_lock, "acquire"):
            raise TypeError("write_lock must provide the global write lock protocol")
        if audit_repository is not None and not isinstance(audit_repository, AuditEventRepository):
            raise TypeError("audit_repository must implement the AuditEventRepository protocol")
        self._paths = paths
        self._gate = gate
        self._write_lock = write_lock
        self._audit_repository = audit_repository

    # ------------------------------------------------------------ 公开入口

    def create(
        self,
        context: ExecutionContext,
        *,
        backup_dir: str,
        backup_id: str,
        occurred_at: datetime,
        event_id: str | None = None,
    ) -> BackupCreateResult:
        """执行一次一致备份（§3.2 冻结顺序）；见各私有方法 docstring。"""
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        cleaned_backup_dir = _clean_explicit_path(backup_dir, field="backup_dir")
        cleaned_backup_id = clean_backup_id(backup_id)
        try:
            aware_at = ensure_aware_datetime(occurred_at, field="occurred_at")
        except (TypeError, ValueError) as exc:
            raise InvalidArgumentError(
                "occurred_at must be a timezone-aware datetime",
                details={"field": "occurred_at", "reason": "not_a_datetime"},
            ) from exc
        cleaned_event_id = clean_event_id(event_id) if event_id is not None else None
        if self._audit_repository is not None and cleaned_event_id is None:
            raise InvalidArgumentError(
                "event_id is required when a management audit repository is injected",
                details={"field": "event_id", "reason": "missing"},
            )

        # 备份目录与数据根/secrets 根必须 realpath 严格不相交（§4.2）。
        _require_disjoint(
            backup_real=os.path.realpath(cleaned_backup_dir),
            data_real=self._paths.real_data_root,
            secrets_real=self._paths.real_secrets_root,
        )

        # CLI Admin + 维护门禁（零写；§3.1）。
        try:
            _require_cli_admin(context)
        except PermissionDeniedError:
            if self._audit_repository is not None and cleaned_event_id is not None:
                self._append_denied(
                    context,
                    event_id=cleaned_event_id,
                    occurred_at=aware_at,
                    backup_id=cleaned_backup_id,
                )
            raise
        self._gate.require_write_allowed(context, "system.backup")

        # 尝试主体：任何写入前的只读前置（源 db 目录/侧车、台账与软件注册表一致、
        # 静止点扫描）→ staging → 锁内快照/枚举 → 锁外复制 → manifest → 自动
        # verify → 原子提升。前置失败不产生备份目录/staging（零写）。
        result: BackupCreateResult | None = None
        staging_root: str | None = None
        try:
            _check_source_db_directory(self._paths.db_path)
            source_facts = inspect_database_file(self._paths.db_path)
            require_ledger_matches_software(source_facts)
            blocked_reason = _scan_quiescence(self._paths.db_path)
            if blocked_reason is not None:
                _blocked(
                    blocked_reason,
                    "the source is not at a quiet point; stop workers and run recovery first",
                )

            final_root = self._ensure_backup_dir(cleaned_backup_dir, cleaned_backup_id)
            staging_root = self._new_staging_dir(cleaned_backup_dir)
            manifest = self._perform_backup_under_lock(
                staging_root=staging_root,
                backup_id=cleaned_backup_id,
                occurred_at=aware_at,
            )
            result = self._finalize(
                staging_root=staging_root,
                final_root=final_root,
                manifest=manifest,
                backup_dir=cleaned_backup_dir,
            )
        except BaseException as exc:
            if staging_root is not None and _ls_kind(staging_root) == "dir":
                _remove_staging_tree(staging_root)
            if isinstance(exc, Exception) and self._audit_repository is not None:
                self._append_failure(
                    context,
                    event_id=cleaned_event_id,  # type: ignore[arg-type]
                    occurred_at=aware_at,
                    backup_id=cleaned_backup_id,
                    reason=_failure_reason(exc),
                )
            raise
        if self._audit_repository is not None and cleaned_event_id is not None:
            self._append_success(
                context,
                event_id=cleaned_event_id,
                occurred_at=aware_at,
                result=result,  # type: ignore[arg-type]
            )
        return result  # type: ignore[return-value]

    # ------------------------------------------------------------ 锁内阶段

    def _perform_backup_under_lock(
        self,
        *,
        staging_root: str,
        backup_id: str,
        occurred_at: datetime,
    ) -> BackupManifest:
        """§3.2 步骤 2-6 + 步骤 9（manifest 装配）：在写屏障内完成快照与枚举。"""
        with self._write_lock:  # type: ignore[attr-defined]
            # 3. 锁内复核静止点（并发窗口新行 → 拒绝）。
            blocked_reason = _scan_quiescence(self._paths.db_path)
            if blocked_reason is not None:
                _blocked(
                    blocked_reason,
                    "the source is not at a quiet point; stop workers and run recovery first",
                )
            # 侧车必须在打开源只读连接前复核（热 journal 下 ro 打开会失败）。
            _check_source_db_directory(self._paths.db_path)
            # 4. SQLite 在线备份：源只读连接 → sqlite3 backup API → staging db 文件。
            #    受管布局目录先行就位（空数据根也产出 db/revisions/media-blobs）。
            for relative_dir in (os.path.dirname(DB_RELATIVE), REVISIONS_RELATIVE, MEDIA_BLOBS_RELATIVE):
                _make_dirs(staging_root, relative_dir)
            snapshot_path = os.path.join(staging_root, DB_RELATIVE)
            self._snapshot_database(snapshot_path)
            # 复制后立即校验（§3.3）：integrity/FK/schema 台账。
            check_database_three(snapshot_path)
            # 5. 锁内枚举权威文件树（stat 级）。
            entries = _enumerate_source(self._paths)

        # 锁外逐文件复制 + 哈希（§3.2 步骤 7-8），返回 payload 哈希清单。
        staged_files = self._copy_payload(staging_root, entries)
        return self._assemble_manifest(
            staging_root=staging_root,
            snapshot_path=snapshot_path,
            backup_id=backup_id,
            occurred_at=occurred_at,
            staged_files=staged_files,
        )

    def _snapshot_database(self, snapshot_path: str) -> None:
        """sqlite3 在线备份薄封装：源只读连接 → staging 新文件（§3.3）。"""
        try:
            source = sqlite3.connect(_open_read_only_uri(self._paths.db_path), uri=True, autocommit=True)
            source.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        except sqlite3.Error as exc:
            raise _internal_storage() from exc
        try:
            destination = sqlite3.connect(snapshot_path)
        except sqlite3.Error as exc:
            source.close()
            raise _internal_storage() from exc
        try:
            source.backup(destination, pages=_BACKUP_PAGES)
        except sqlite3.Error as exc:
            raise _internal_storage() from exc
        finally:
            try:
                destination.close()
            except sqlite3.Error:
                pass
            source.close()
        try:
            os.chmod(snapshot_path, _FILE_MODE)
            fd = os.open(snapshot_path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise _internal_storage() from exc

    # ------------------------------------------------------------ 锁外复制

    def _copy_payload(
        self, staging_root: str, entries: list[_SourceEntry]
    ) -> tuple[tuple[str, int, str, str], ...]:
        """锁外按清单复制并哈希（读前/读后 inode+size 复核；blob 内容寻址校验）。

        返回 (relpath, size, sha256, kind) 元组（不含 db payload——db 由快照产生，
        其哈希在 manifest 装配时对 staging 副本计算）。
        """
        staged: list[tuple[str, int, str, str]] = []
        for entry in entries:
            content = _read_source_entry_bytes(entry)
            digest = sha256_hex(content)
            if entry.kind == FILE_KIND_MEDIA_BLOB:
                basename = entry.relpath.rsplit("/", 1)[1]
                if basename != digest:
                    _blocked(
                        REASON_UNKNOWN_SOURCE_CONTENT,
                        "a source media blob content does not match its content-addressed name",
                    )
            relative_dir = os.path.dirname(entry.relpath)
            _make_dirs(staging_root, relative_dir)
            destination = os.path.join(staging_root, entry.relpath)
            try:
                write_file_synced(destination, content, mode=_FILE_MODE)
            except CommerceOpsError:
                raise
            except OSError as exc:
                raise _internal_storage() from exc
            # 复制后对副本复核哈希（§3.2 步骤 8）。
            copy_content = read_regular_file(destination)
            if sha256_hex(copy_content) != digest or len(copy_content) != entry.size:
                raise _internal_storage()
            staged.append((entry.relpath, entry.size, digest, entry.kind))
        return tuple(staged)

    # ------------------------------------------------------------ manifest

    def _assemble_manifest(
        self,
        *,
        staging_root: str,
        snapshot_path: str,
        backup_id: str,
        occurred_at: datetime,
        staged_files: tuple[tuple[str, int, str, str], ...],
    ) -> BackupManifest:
        """装配不可变 manifest（§8.2）；db 哈希/大小来自 staging 快照副本。"""
        snapshot_bytes = read_regular_file(snapshot_path)
        snapshot_size = len(snapshot_bytes)
        snapshot_sha = sha256_hex(snapshot_bytes)
        facts = inspect_database_file(snapshot_path)
        mode = _read_source_runtime_mode(snapshot_path)
        db_entry = BackupFileEntry(
            relpath=DB_RELATIVE, size=snapshot_size, sha256=snapshot_sha, kind=FILE_KIND_DB
        )
        file_entries = [db_entry]
        for relpath, size, digest, kind in staged_files:
            file_entries.append(
                BackupFileEntry(relpath=relpath, size=size, sha256=digest, kind=kind)
            )
        file_entries.sort(key=lambda entry: entry.relpath)
        database = BackupDatabaseInfo(
            relpath=DB_RELATIVE,
            size=snapshot_size,
            sha256=snapshot_sha,
            schema_version=facts.schema_version,
            ledger=facts.ledger,
        )
        return BackupManifest(
            schema_version=1,
            kind="commerce-ops-backup",
            backup_id=backup_id,
            created_at=to_iso8601(occurred_at),
            source_data_root=self._paths.real_data_root,
            source_runtime_mode=mode,
            database=database,
            files=tuple(file_entries),
            exclusions=EXCLUSIONS,
        )

    # ------------------------------------------------------------ 收尾

    def _finalize(
        self,
        *,
        staging_root: str,
        final_root: str,
        manifest: BackupManifest,
        backup_dir: str,
    ) -> BackupCreateResult:
        """幂等/冲突判定 → 写锚点 → 自动 verify → 落 verify-report → 原子提升。"""
        final_exists = _ls_kind(final_root) != "missing"
        if final_exists:
            existing_sha = self._existing_backup_matches(final_root, manifest)
            if existing_sha is not None:
                # 幂等 no-op（§4.3）：既有 manifest.sha256 与候选完全相同 → 零写。
                _remove_staging_tree(staging_root)
                return self._noop_result(final_root, manifest, existing_sha)
            raise ConflictError(
                "a backup with this backup_id already exists with different content",
                details={"reason": REASON_BACKUP_EXISTS},
            )

        manifest_bytes = manifest.canonical_bytes
        write_file_synced(os.path.join(staging_root, MANIFEST_FILENAME), manifest_bytes)
        write_file_synced(
            os.path.join(staging_root, MANIFEST_SHA256_FILENAME),
            manifest.sha256.encode("ascii"),
        )
        fsync_directory(staging_root)

        # 10. 自动 verify（依据 manifest + staging payload；确定性 report 在内存）。
        report = compute_backup_verify_report(staging_root)
        # 11. 通过 → 落 verify-report.json → 原子提升正式备份目录。
        write_file_synced(
            os.path.join(staging_root, VERIFY_REPORT_FILENAME), report.canonical_bytes
        )
        fsync_directory(staging_root)
        _fsync_tree_directories(staging_root)
        try:
            os.replace(staging_root, final_root)
        except OSError as exc:
            raise _internal_storage() from exc
        try:
            fsync_directory(backup_dir)
        except OSError as exc:
            raise _internal_storage() from exc
        return BackupCreateResult(
            status="created",
            backup_id=manifest.backup_id,
            backup_dir=final_root,
            manifest_sha256=manifest.sha256,
            verify_report_sha256=sha256_hex(report.canonical_bytes),
        )

    def _existing_backup_matches(self, final_root: str, manifest: BackupManifest) -> str | None:
        """同 backup_id 已存在时的 §4.3 判定：既有 ``manifest.sha256``（= manifest
        canonical 字节的 sha，含 ``created_at``）与候选完全一致才返回既有锚点，
        否则 None（→ ``backup_exists`` 冲突，绝不覆盖）。

        先验证既有 manifest.json 字节与其 manifest.sha256 自洽（不可验证 → None），
        再比较既有锚点与候选 ``manifest.sha256`` 字面一致；同 id 不同创建时刻的
        候选因 ``created_at`` 在 manifest 内而必然不同 → 冲突。
        """
        manifest_path = os.path.join(final_root, MANIFEST_FILENAME)
        sha_path = os.path.join(final_root, MANIFEST_SHA256_FILENAME)
        report_path = os.path.join(final_root, VERIFY_REPORT_FILENAME)
        if _ls_kind(manifest_path) != "file" or _ls_kind(sha_path) != "file":
            return None
        if _ls_kind(report_path) != "file":
            return None
        try:
            existing_bytes = read_regular_file(manifest_path)
            existing_sha_bytes = read_regular_file(sha_path)
            existing_sha = existing_sha_bytes.decode("ascii", errors="strict").strip()
            if len(existing_sha) != 64 or any(
                ch not in "0123456789abcdef" for ch in existing_sha
            ):
                return None
            if sha256_hex(existing_bytes) != existing_sha:
                return None
        except (CommerceOpsError, ValueError):
            return None
        if existing_sha != manifest.sha256:
            return None
        return existing_sha

    @staticmethod
    def _noop_result(final_root: str, manifest: BackupManifest, existing_sha: str) -> BackupCreateResult:
        return BackupCreateResult(
            status="idempotent_noop",
            backup_id=manifest.backup_id,
            backup_dir=final_root,
            manifest_sha256=existing_sha,
            verify_report_sha256=None,
        )

    # ------------------------------------------------------------ 目录准备

    def _ensure_backup_dir(self, backup_dir: str, backup_id: str) -> str:
        """创建/校验备份根（真实目录；父目录必须已存在），返回最终备份目录路径。"""
        parent = os.path.dirname(backup_dir)
        kind = _ls_kind(parent)
        if kind == "missing" or kind == "symlink" or kind != "dir":
            raise ConfigurationError(
                "the backup directory parent is missing or unsafe",
                details={"reason": "invalid_backup_dir"},
            )
        existing_kind = _ls_kind(backup_dir)
        if existing_kind == "symlink" or existing_kind == "file" or existing_kind == "other":
            raise ConfigurationError(
                "the backup directory is occupied by an unsafe entry",
                details={"reason": "invalid_backup_dir"},
            )
        if existing_kind == "missing":
            try:
                os.mkdir(backup_dir, _DIR_MODE)
            except OSError as exc:
                raise _internal_storage() from exc
            try:
                fsync_directory(parent)
            except OSError as exc:
                raise _internal_storage() from exc
        final_root = os.path.join(backup_dir, backup_id)
        kind = _ls_kind(final_root)
        if kind != "missing" and kind != "dir":
            raise ConfigurationError(
                "the final backup path is occupied by an unsafe entry",
                details={"reason": "invalid_backup_dir"},
            )
        return final_root

    def _new_staging_dir(self, backup_dir: str) -> str:
        """在备份根内创建随机私有 staging 目录（``0o700``；命名带稳定前缀）。"""
        for _ in range(100):
            candidate = os.path.join(backup_dir, f"{_STAGING_PREFIX}{secrets.token_hex(8)}")
            try:
                os.mkdir(candidate, _DIR_MODE)
                return candidate
            except FileExistsError:
                continue
            except OSError as exc:
                raise _internal_storage() from exc
        raise _internal_storage()

    # ------------------------------------------------------------ 审计（可选）

    def _append_success(
        self,
        context: ExecutionContext,
        *,
        event_id: str,
        occurred_at: datetime,
        result: BackupCreateResult,
    ) -> None:
        event = AuditEvent.from_context(
            context,
            event_id=event_id,
            action=_ACTION_BACKUP_CREATE,
            object_type=_OBJECT_TYPE_BACKUP,
            object_id=result.backup_id,
            result=AuditResult.SUCCESS,
            change_summary={
                "status": result.status,
                "manifest_sha256": result.manifest_sha256,
            },
            reason="backup created" if result.status == "created" else "idempotent no-op",
            occurred_at=occurred_at,
        )
        self._audit_repository.append(event)  # type: ignore[union-attr]

    def _append_failure(
        self,
        context: ExecutionContext,
        *,
        event_id: str,
        occurred_at: datetime,
        backup_id: str,
        reason: str,
    ) -> None:
        """失败/阻断审计追加（best-effort：绝不掩盖原始错误）。"""
        try:
            event = AuditEvent.from_context(
                context,
                event_id=event_id,
                action=_ACTION_BACKUP_CREATE,
                object_type=_OBJECT_TYPE_BACKUP,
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
        backup_id: str,
    ) -> None:
        try:
            event = AuditEvent.from_context(
                context,
                event_id=event_id,
                action=_ACTION_BACKUP_CREATE,
                object_type=_OBJECT_TYPE_BACKUP,
                object_id=backup_id,
                result=AuditResult.DENIED,
                reason="backup requires a cli admin context",
                occurred_at=occurred_at,
            )
            self._audit_repository.append(event)  # type: ignore[union-attr]
        except Exception:
            pass


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, CommerceOpsError):
        details = exc.details
        reason = details.get("reason")
        if isinstance(reason, str) and reason:
            return reason
        return exc.public_code
    return "internal_error"


__all__ = [
    "BackupCreateService",
    "BackupCreateResult",
]
