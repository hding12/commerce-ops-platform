"""确定性备份校验内核（S7-02 backup core：verify / auto-verify 共用）。

角色与边界：

- 本模块实现 §3.5/§4.1/§4.4 的**确定性 verify 内核**：对一份正式备份目录（或
  create 阶段的 staging 目录）执行全部 §4.4 校验项并生成**确定性 verify-report**
  （canonical JSON，无易变字段）。只读、幂等：绝不写备份目录、不改变任何 mtime/
  内容；对同一备份重复执行字节一致。
- 校验方**只信任 manifest + manifest.sha256**。``verify-report.json`` 的完整性由
  **可重算等价性证明**保证：每次 verify 依 manifest + payload 重算同一确定性结果，
  再与落盘 ``verify-report.json`` 逐字节比较；报告缺失/不可解析/与重算结果不一致
  → ``corrupt_backup``（fail-closed，无“尽力恢复”）。
- 目录不变量（§4.1）：正式备份目录内只有 manifest.json / manifest.sha256 / db /
  revisions / media-blobs / verify-report.json。任何额外未知条目 → ``corrupt_backup``；
  manifest 锚定的 payload 缺文件/尺寸/哈希漂移 → ``manifest_mismatch``；SQLite
  三查失败 → ``integrity_failure`` / ``foreign_key_violation`` / ``schema_mismatch`` /
  ``schema_checksum_drift``；DB 行→Revision 目录/文档引用缺失 → ``reference_missing``；
  media-manifest 引用的 blob 缺失/内容哈希失效 → ``missing_blob``。
- 本模块不实现 restore/migration/CLI；restore 波次可直接复用
  ``inspect_database_file`` / 台账判定与 manifest 解析（只读，无备份目录假设）。
- 只使用 Python 标准库 + 既有 Application 合同/路径布局常量 + 软件 schema 注册表
  （只读），不读取环境变量、不触碰正式运行态。

失败映射（稳定 reason，全部为 details.reason；公开 message 不含路径/正文）：

- ``verify_backup`` 独立校验 / create 自动校验：结构/锚点/报告问题 → ``corrupt_backup``；
- §4.4 单项：见上；DB 台账/版本对软件注册表不一致 → ``schema_mismatch`` /
  ``schema_checksum_drift``。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from dataclasses import dataclass
from typing import Final
from urllib.parse import quote

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.infrastructure.paths import validate_single_component
from commerce_ops.infrastructure.sqlite.migrations import get_migrations

from .contracts import (
    EXCLUSIONS,
    FILE_KIND_DB,
    FILE_KIND_MEDIA_BLOB,
    FILE_KIND_REVISION_DOC,
    KIND_VERIFY_REPORT,
    MANIFEST_FILENAME,
    MANIFEST_SHA256_FILENAME,
    MEDIA_BLOBS_RELATIVE,
    MEDIA_MANIFEST_DOC_FILENAME,
    PRODUCT_DOC_FILENAME,
    REVISION_DOC_FILENAMES,
    REVISIONS_RELATIVE,
    VERIFY_REPORT_FILENAME,
    VERIFY_REPORT_SCHEMA_VERSION,
    DB_FILENAME,
    DB_RELATIVE,
    BackupManifest,
    LedgerEntry,
    canonical_json_bytes,
    clean_backup_id,
    decode_machine_json_object,
    sha256_hex,
)
from .contracts import (
    REASON_CORRUPT_BACKUP,
    REASON_FOREIGN_KEY_VIOLATION,
    REASON_INTEGRITY_FAILURE,
    REASON_MANIFEST_MISMATCH,
    REASON_MISSING_BLOB,
    REASON_REFERENCE_MISSING,
    REASON_SCHEMA_CHECKSUM_DRIFT,
    REASON_SCHEMA_MISMATCH,
)

_BUSY_TIMEOUT_MS: Final[int] = 5_000
_READ_CHUNK: Final[int] = 1 << 20

# 媒体 manifest 冻结 schema 版本（只读识别；与 product-core 保持一致）。
_MEDIA_MANIFEST_SCHEMA_VERSION: Final[int] = 1

_KIND_FILE = "file"
_KIND_DIR = "dir"
_KIND_SYMLINK = "symlink"
_KIND_OTHER = "other"
_KIND_MISSING = "missing"


def _storage_error() -> CommerceOpsError:
    return CommerceOpsError(
        "backup storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "storage_failure"},
    )


def _corrupt(reason: str, message: str = "the backup failed its read-only verification") -> None:
    raise InvalidStateError(message, details={"reason": reason})


# ---------------------------------------------------------------------------
# 低层只读 IO（lstat 分类 / O_NOFOLLOW；全部映射到 corrupt_backup）
# ---------------------------------------------------------------------------


def _lstat(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _storage_error() from exc


def _kind_of(path: str) -> str:
    info = _lstat(path)
    if info is None:
        return _KIND_MISSING
    if stat.S_ISLNK(info.st_mode):
        return _KIND_SYMLINK
    if stat.S_ISDIR(info.st_mode):
        return _KIND_DIR
    if stat.S_ISREG(info.st_mode):
        return _KIND_FILE
    return _KIND_OTHER


def _entries_of(directory: str) -> list[str]:
    try:
        return sorted(os.listdir(directory))
    except OSError as exc:
        raise _storage_error() from exc


def _read_regular_bytes(path: str, *, what: str) -> bytes:
    """O_NOFOLLOW 读取常规文件全部字节；失败 → 稳定 ``storage_failure`` 内部错误。

    非 bytes 目标（目录/符号链接/FIFO 等，含打开与分类之间的竞态换型）一律
    fail-closed，**不** ``from`` 引用任何 except 局部变量。
    """
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _storage_error() from exc
    try:
        try:
            mode = os.fstat(fd).st_mode
        except OSError as exc:
            raise _storage_error() from exc
        if not stat.S_ISREG(mode):
            raise _storage_error() from None
        chunks: list[bytes] = []
        while True:
            try:
                chunk = os.read(fd, _READ_CHUNK)
            except OSError as exc:
                raise _storage_error() from exc
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 低层只读 SQLite（DB 三查数据源）
# ---------------------------------------------------------------------------


def _open_read_only(db_path: str) -> sqlite3.Connection:
    """mode=ro URI 只读连接（不创建文件；busy_timeout 防瞬时竞争）。"""
    uri = f"file:{quote(os.path.abspath(db_path), safe='/')}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, autocommit=True)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    except sqlite3.Error as exc:
        raise _storage_error() from exc
    return conn


@dataclass(frozen=True, slots=True)
class DatabaseFacts:
    """一次只读 DB 三查事实集合（确定性；来自给定 db 文件字节）。"""

    integrity: tuple[str, ...]
    foreign_key_violations: tuple[tuple[str, str, str, int], ...]
    schema_version: int
    ledger: tuple[LedgerEntry, ...]

    def to_jsonable(self) -> dict[str, object]:
        return {
            "integrity": list(self.integrity),
            "foreign_keys": [
                {"table": table, "rowid": rowid, "parent": parent, "fkid": fkid}
                for (table, rowid, parent, fkid) in self.foreign_key_violations
            ],
            "schema_version": self.schema_version,
            "ledger": [entry.to_jsonable() for entry in self.ledger],
        }


def inspect_database_file(db_path: str) -> DatabaseFacts:
    """读取 db 文件的三查事实（integrity_check / foreign_key_check / 台账）。

    低层只读：不判定好坏；SQLite 打开/查询失败 → 稳定 ``storage_failure`` 内部
    错误（调用方按上下文映射）；文件缺失 → ``ConfigurationError`` missing_database。
    """
    if _kind_of(db_path) != _KIND_FILE:
        raise ConfigurationError(
            "the database file does not exist",
            details={"reason": "missing_database"},
        )
    conn = _open_read_only(db_path)
    try:
        integrity = tuple(
            str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()
        )
        fk_rows: list[tuple[str, str, str, int]] = []
        for row in conn.execute("PRAGMA foreign_key_check").fetchall():
            fk_rows.append(
                (
                    str(row["table"]),
                    "null" if row["rowid"] is None else str(row["rowid"]),
                    str(row["parent"]),
                    int(row["fkid"]),
                )
            )
        ledger_rows = conn.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        ledger: list[LedgerEntry] = []
        for row in ledger_rows:
            try:
                ledger.append(
                    LedgerEntry(version=int(row["version"]), name=str(row["name"]), checksum=str(row["checksum"]))
                )
            except InvalidArgumentError as exc:
                raise _storage_error() from exc
        schema_version = ledger[-1].version if ledger else 0
        return DatabaseFacts(
            integrity=integrity,
            foreign_key_violations=tuple(fk_rows),
            schema_version=schema_version,
            ledger=tuple(ledger),
        )
    except sqlite3.Error as exc:
        raise _storage_error() from exc
    finally:
        conn.close()


def require_ledger_matches_software(facts: DatabaseFacts) -> None:
    """台账与当前软件注册表一致性判定（fail-closed；§4.4 第 1 项后半）。

    - 版本集合与注册表不一致（未知版本/空洞/缺失/多余）→ ``schema_mismatch``；
    - 逐版本 name/checksum 漂移 → ``schema_checksum_drift``。
    """
    registered = tuple(get_migrations())
    expected: list[tuple[int, str, str]] = [
        (migration.version, migration.name, migration.checksum) for migration in registered
    ]
    actual: list[tuple[int, str, str]] = [
        (entry.version, entry.name, entry.checksum) for entry in facts.ledger
    ]
    actual_versions = [entry.version for entry in facts.ledger]
    if actual_versions != [version for (version, _, _) in expected]:
        _corrupt(
            REASON_SCHEMA_MISMATCH,
            "the database schema ledger does not match this software",
        )
    for (version, name, checksum), (exp_version, exp_name, exp_checksum) in zip(actual, expected):
        if name != exp_name or checksum != exp_checksum:
            _corrupt(
                REASON_SCHEMA_CHECKSUM_DRIFT,
                "an applied schema migration no longer matches this software",
            )


def check_database_three(db_path: str) -> DatabaseFacts:
    """§4.4 第 1 项：SQLite 三查（integrity 全 ok / FK 空 / 台账对齐软件注册表）。"""
    try:
        facts = inspect_database_file(db_path)
    except CommerceOpsError as exc:
        # 副本文件无法干净读取（页损坏/被篡改到无法解析）→ 确定性 integrity_failure。
        if exc.details.get("reason") == "storage_failure" and exc.code is ErrorCode.INTERNAL_ERROR:
            _corrupt(REASON_INTEGRITY_FAILURE, "the database payload is not readable")
        raise
    if list(facts.integrity) != ["ok"]:
        _corrupt(REASON_INTEGRITY_FAILURE, "the database integrity check failed")
    if facts.foreign_key_violations:
        _corrupt(REASON_FOREIGN_KEY_VIOLATION, "the database has dangling foreign key references")
    require_ledger_matches_software(facts)
    return facts


# ---------------------------------------------------------------------------
# 目录结构扫描（只读）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BackupTree:
    """一次备份目录扫描结果：文件 relpath→(size, kind) 与 revision 目录计数。"""

    files: dict[str, tuple[int, str]]
    revision_dirs: int


def _scan_file_tree(
    root: str,
    *,
    expected_top: frozenset[str],
    db_allowed: frozenset[str],
) -> BackupTree:
    """只读扫描 payload 布局（含顶层 db/revisions/media-blobs）。

    - 顶层只允许 ``expected_top``；db 目录只允许 ``db_allowed``；
    - revisions 必须形如 ``revisions/<pk>/<rid>/{product.json, media-manifest.json}``，
      且 pk/rid 是安全单路径组件（否则目录命名损坏 → corrupt_backup）；
    - media-blobs 内每个条目必须是 64 位小写 hex 文件名；
    - 任何符号链接/非常规占位/未知文件名/IO 失败 → ``corrupt_backup``。
    """
    files: dict[str, tuple[int, str]] = {}
    revision_dirs = 0

    def require_dir(directory: str, *, what: str) -> None:
        kind = _kind_of(directory)
        if kind == _KIND_MISSING:
            _corrupt(REASON_CORRUPT_BACKUP, f"{what} is missing from the backup")
        if kind == _KIND_SYMLINK:
            _corrupt(REASON_CORRUPT_BACKUP, f"{what} must not be a symbolic link")
        if kind != _KIND_DIR:
            _corrupt(REASON_CORRUPT_BACKUP, f"{what} must be a directory")

    def add_file(path: str, relpath: str, kind: str) -> None:
        info = _lstat(path)
        if info is None or not stat.S_ISREG(info.st_mode):
            _corrupt(REASON_CORRUPT_BACKUP, "an unexpected entry exists in the backup")
        files[relpath] = (int(info.st_size), kind)

    # 顶层
    require_dir(root, what="the backup root")
    top_kind = {name: _kind_of(os.path.join(root, name)) for name in _entries_of(root)}
    unknown = set(top_kind) - set(expected_top)
    if unknown or set(expected_top) - set(top_kind):
        _corrupt(REASON_CORRUPT_BACKUP, "the backup contains unexpected or missing top-level entries")
    for name, kind in top_kind.items():
        if kind == _KIND_SYMLINK:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup must not contain symbolic links")
    for name in ("db", "revisions", "media-blobs"):
        if top_kind.get(name) != _KIND_DIR:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup payload layout is incomplete")

    # db 目录
    db_dir = os.path.join(root, "db")
    db_entries = {name: _kind_of(os.path.join(db_dir, name)) for name in _entries_of(db_dir)}
    if set(db_entries) != set(db_allowed) or any(kind != _KIND_FILE for kind in db_entries.values()):
        _corrupt(REASON_CORRUPT_BACKUP, "the backup db directory carries unexpected entries")
    for name in db_allowed:
        add_file(os.path.join(db_dir, name), os.path.join("db", name), FILE_KIND_DB)

    # media-blobs
    blobs_dir = os.path.join(root, MEDIA_BLOBS_RELATIVE)
    for name in _entries_of(blobs_dir):
        kind = _kind_of(os.path.join(blobs_dir, name))
        if kind == _KIND_SYMLINK:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup media-blobs must not contain symbolic links")
        if kind != _KIND_FILE or len(name) != 64 or any(ch not in "0123456789abcdef" for ch in name):
            _corrupt(REASON_CORRUPT_BACKUP, "the backup media-blobs carries an unexpected entry")
        add_file(os.path.join(blobs_dir, name), os.path.join(MEDIA_BLOBS_RELATIVE, name), FILE_KIND_MEDIA_BLOB)

    # revisions
    revisions_dir = os.path.join(root, REVISIONS_RELATIVE)
    for product_name in _entries_of(revisions_dir):
        product_dir = os.path.join(revisions_dir, product_name)
        kind = _kind_of(product_dir)
        if kind == _KIND_SYMLINK:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup revisions tree must not contain symbolic links")
        if kind != _KIND_DIR:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup revisions tree carries an unexpected entry")
        try:
            validate_single_component(product_name, field="product_key")
        except InvalidArgumentError:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup revisions tree carries an invalid product key")
        for revision_name in _entries_of(product_dir):
            revision_dir = os.path.join(product_dir, revision_name)
            rkind = _kind_of(revision_dir)
            if rkind == _KIND_SYMLINK:
                _corrupt(REASON_CORRUPT_BACKUP, "the backup revisions tree must not contain symbolic links")
            if rkind != _KIND_DIR:
                _corrupt(REASON_CORRUPT_BACKUP, "the backup revisions tree carries an unexpected entry")
            try:
                validate_single_component(revision_name, field="revision_id")
            except InvalidArgumentError:
                _corrupt(REASON_CORRUPT_BACKUP, "the backup revisions tree carries an invalid revision id")
            revision_files = {name: _kind_of(os.path.join(revision_dir, name)) for name in _entries_of(revision_dir)}
            if set(revision_files) != REVISION_DOC_FILENAMES or any(
                kind != _KIND_FILE for kind in revision_files.values()
            ):
                _corrupt(REASON_CORRUPT_BACKUP, "an authoritative revision in the backup is damaged")
            revision_dirs += 1
            for doc_name in sorted(REVISION_DOC_FILENAMES):
                relpath = os.path.join(REVISIONS_RELATIVE, product_name, revision_name, doc_name)
                add_file(os.path.join(revision_dir, doc_name), relpath, FILE_KIND_REVISION_DOC)

    return BackupTree(files=files, revision_dirs=revision_dirs)


# ---------------------------------------------------------------------------
# verify-report DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BackupVerifyReport:
    """确定性 verify-report（schema_version 1；字段冻结于本模块 docstring）。

    ``canonical_bytes`` 即落盘 ``verify-report.json`` 的字节：只含由 manifest +
    payload 完全决定的字段（无时间/耗时/随机 id），重复执行字节一致。
    """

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
            "schema_version": VERIFY_REPORT_SCHEMA_VERSION,
            "kind": KIND_VERIFY_REPORT,
            "backup_id": self.backup_id,
            "manifest_sha256": self.manifest_sha256,
            "status": "verified",
            "sqlite": {
                "integrity": "ok",
                "foreign_keys": [
                    {"table": t, "rowid": r, "parent": p, "fkid": f}
                    for (t, r, p, f) in self.sqlite_foreign_keys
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
            "exclusions": list(EXCLUSIONS),
        }

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_jsonable())


# ---------------------------------------------------------------------------
# 统一校验项（§4.4）
# ---------------------------------------------------------------------------


def _verify_files_against_manifest(root: str, manifest: BackupManifest) -> int:
    """§4.4 第 2 项：逐文件 size + sha256 与 manifest 条目一致（读 O_NOFOLLOW）。

    - 缺失 / 尺寸 / 内容哈希漂移 → ``manifest_mismatch``；
    - media-blob 文件内容哈希与其文件名（内容寻址不变量）不一致 →
      ``manifest_mismatch``。
    返回校验文件数（等于 manifest.files 条数）。
    """
    entries = sorted(manifest.files, key=lambda entry: entry.relpath)
    for entry in entries:
        path = os.path.join(root, entry.relpath)
        kind = _kind_of(path)
        if kind == _KIND_SYMLINK:
            _corrupt(REASON_MANIFEST_MISMATCH, "a payload path must not be a symbolic link")
        if kind != _KIND_FILE:
            _corrupt(REASON_MANIFEST_MISMATCH, "a manifest payload file is missing")
        info = _lstat(path)
        if info is None or int(info.st_size) != entry.size:
            _corrupt(REASON_MANIFEST_MISMATCH, "a payload file size does not match the manifest")
        content = _read_regular_bytes(path, what=entry.relpath)
        if len(content) != entry.size:
            _corrupt(REASON_MANIFEST_MISMATCH, "a payload file size does not match the manifest")
        digest = hashlib.sha256(content).hexdigest()
        if digest != entry.sha256:
            _corrupt(REASON_MANIFEST_MISMATCH, "a payload file hash does not match the manifest")
        if entry.kind == FILE_KIND_MEDIA_BLOB:
            # 内容寻址不变量：blob 文件名必须等于内容 sha256（备份面在创建时同样强制）。
            basename = entry.relpath.rsplit("/", 1)[1]
            if basename != digest:
                _corrupt(
                    REASON_MANIFEST_MISMATCH,
                    "a media blob content does not match its content-addressed name",
                )
    return len(entries)


class _MalformedMediaManifest(Exception):
    """内部：media-manifest 引用结构不可解码（携带原因不外泄正文）。"""


def _extract_referenced_blobs(media_manifest_bytes: bytes) -> tuple[str, ...]:
    """从 media-manifest 文档提取排序去重的被引用 blob sha256 集合。

    只读取产品侧冻结的引用结构（schema_version=1 且 ``blobs[].sha256`` 为 64 位
    小写 hex）；形状非法抛 ``_MalformedMediaManifest``（调用方映射为
    reference_missing）。合法但零引用的 manifest 返回空元组（不混淆）。
    不实现 product-core 语义校验（读路径由 product-core codec 负责）。
    """
    try:
        data = decode_machine_json_object(media_manifest_bytes)
    except InvalidArgumentError:
        raise _MalformedMediaManifest() from None
    schema = data.get("schema_version")
    if schema is not None and schema != _MEDIA_MANIFEST_SCHEMA_VERSION:
        raise _MalformedMediaManifest()
    blobs = data.get("blobs")
    if not isinstance(blobs, list):
        raise _MalformedMediaManifest()
    result: list[str] = []
    for entry in blobs:
        if not isinstance(entry, dict):
            raise _MalformedMediaManifest()
        sha = entry.get("sha256")
        if not isinstance(sha, str) or len(sha) != 64 or any(
            ch not in "0123456789abcdef" for ch in sha
        ):
            raise _MalformedMediaManifest()
        result.append(sha)
    return tuple(sorted(set(result)))


def _verify_references(root: str, db_path: str, manifest: BackupManifest) -> tuple[int, int]:
    """§4.4 第 3 项：引用完整性（DB 行 ↔ 权威 Revision ↔ 媒体 blob）。

    - 逐 ``product_revisions`` 行：对应权威 Revision 目录的两份文档必须存在且为
      RevisionSnapshot 自洽内容（内容哈希 == 行内哈希，否则 ``reference_missing``）；
    - 每个 Revision 的 media-manifest 被引用 blob 必须存在于 ``media-blobs/`` 且
      内容哈希与引用一致（缺失 → ``missing_blob``）；
    - 返回 (复核 Revision 行数, 复核去重 blob 引用数)。
    """
    conn = _open_read_only(db_path)
    try:
        rows = conn.execute(
            "SELECT product_key, revision_id, product_sha256, media_manifest_sha256"
            " FROM product_revisions ORDER BY product_key, revision_id"
        ).fetchall()
    except sqlite3.Error as exc:
        raise _storage_error() from exc
    finally:
        conn.close()

    referenced_blobs: set[str] = set()
    for row in rows:
        product_key = str(row["product_key"])
        revision_id = str(row["revision_id"])
        row_product_sha = str(row["product_sha256"])
        row_manifest_sha = str(row["media_manifest_sha256"])
        try:
            validate_single_component(product_key, field="product_key")
            validate_single_component(revision_id, field="revision_id")
        except InvalidArgumentError:
            _corrupt(REASON_REFERENCE_MISSING, "a database revision reference is not decodable")
        revision_dir = os.path.join(root, REVISIONS_RELATIVE, product_key, revision_id)
        if _kind_of(revision_dir) != _KIND_DIR:
            _corrupt(REASON_REFERENCE_MISSING, "a revision referenced by the database is missing")
        doc_names = {name: _kind_of(os.path.join(revision_dir, name)) for name in _entries_of(revision_dir)}
        if set(doc_names) != REVISION_DOC_FILENAMES or any(kind != _KIND_FILE for kind in doc_names.values()):
            _corrupt(REASON_REFERENCE_MISSING, "a revision referenced by the database is damaged")
        product_bytes = _read_regular_bytes(
            os.path.join(revision_dir, PRODUCT_DOC_FILENAME), what="product.json"
        )
        manifest_bytes = _read_regular_bytes(
            os.path.join(revision_dir, MEDIA_MANIFEST_DOC_FILENAME), what="media-manifest.json"
        )
        # RevisionSnapshot 语义的文档自洽校验（严格 JSON object + 内容哈希）。
        from commerce_ops.application.contracts import RevisionSnapshot

        try:
            snapshot = RevisionSnapshot(
                product_key=product_key,
                revision_id=revision_id,
                product_json=product_bytes,
                media_manifest_json=manifest_bytes,
            )
        except InvalidArgumentError:
            _corrupt(REASON_REFERENCE_MISSING, "a revision referenced by the database is not decodable")
        if (
            snapshot.product_sha256 != row_product_sha
            or snapshot.media_manifest_sha256 != row_manifest_sha
        ):
            _corrupt(REASON_REFERENCE_MISSING, "a revision document hash does not match its database row")
        try:
            blob_refs = _extract_referenced_blobs(manifest_bytes)
        except _MalformedMediaManifest:
            _corrupt(REASON_REFERENCE_MISSING, "a revision media manifest is not decodable")
        referenced_blobs.update(blob_refs)

    blob_paths: dict[str, str] = {
        os.path.join(root, MEDIA_BLOBS_RELATIVE, sha): sha for sha in sorted(referenced_blobs)
    }
    for path, sha in blob_paths.items():
        if _kind_of(path) != _KIND_FILE:
            _corrupt(REASON_MISSING_BLOB, "a media blob referenced by a revision is missing")
        content = _read_regular_bytes(path, what="media blob")
        if hashlib.sha256(content).hexdigest() != sha:
            _corrupt(REASON_MISSING_BLOB, "a referenced media blob content does not match its hash")
    return len(rows), len(referenced_blobs)


def _load_manifest_anchors(root: str) -> tuple[bytes, str, BackupManifest]:
    """读取并校验 manifest.json + manifest.sha256 锚点；失败 → corrupt_backup。"""
    manifest_path = os.path.join(root, MANIFEST_FILENAME)
    sha_path = os.path.join(root, MANIFEST_SHA256_FILENAME)
    if _kind_of(manifest_path) != _KIND_FILE or _kind_of(sha_path) != _KIND_FILE:
        _corrupt(REASON_CORRUPT_BACKUP, "the backup manifest anchors are missing")
    manifest_bytes = _read_regular_bytes(manifest_path, what=MANIFEST_FILENAME)
    sha_bytes = _read_regular_bytes(sha_path, what=MANIFEST_SHA256_FILENAME)
    stored_sha = sha_bytes.decode("ascii", errors="strict").strip()
    if len(stored_sha) != 64 or any(ch not in "0123456789abcdef" for ch in stored_sha):
        _corrupt(REASON_CORRUPT_BACKUP, "the backup manifest.sha256 is not a valid sha256")
    if sha256_hex(manifest_bytes) != stored_sha:
        _corrupt(REASON_CORRUPT_BACKUP, "the backup manifest does not match manifest.sha256")
    try:
        manifest = BackupManifest.parse_bytes(manifest_bytes)
    except InvalidArgumentError:
        _corrupt(REASON_CORRUPT_BACKUP, "the backup manifest is not decodable")
    return manifest_bytes, stored_sha, manifest


# ---------------------------------------------------------------------------
# 校验入口
# ---------------------------------------------------------------------------


def _run_verification(
    root: str, *, require_report: bool, require_directory_name: bool
) -> BackupVerifyReport:
    """对给定备份目录执行完整 §4.4 校验并返回确定性 report。

    - ``require_report=True``（独立 ``verify_backup``）：目录必须含
      ``verify-report.json`` 且其字节与重算结果完全一致（否则 corrupt_backup）；
    - ``require_report=False``（create 自动校验）：目录**不得**含
      ``verify-report.json``（staging 尚未写 report），只返回重算 report；
    - ``require_directory_name``：正式备份目录的 basename 必须等于 manifest 的
      ``backup_id``（staging 目录名是随机 nonce，不适用该检查）。
    """
    if not isinstance(root, str) and not isinstance(root, os.PathLike):
        raise TypeError("backup root must be a path")
    root_path = os.fspath(root)
    top_allowed = frozenset(
        {MANIFEST_FILENAME, MANIFEST_SHA256_FILENAME, "db", REVISIONS_RELATIVE, MEDIA_BLOBS_RELATIVE}
    )
    if require_report:
        top_allowed = frozenset(top_allowed | {VERIFY_REPORT_FILENAME})
    tree = _scan_file_tree(
        root_path,
        expected_top=top_allowed,
        db_allowed=frozenset({DB_FILENAME}),
    )

    # 锚点：manifest + manifest.sha256
    _manifest_bytes, stored_sha, manifest = _load_manifest_anchors(root_path)
    if require_directory_name:
        directory_name = os.path.basename(os.path.normpath(root_path))
        try:
            if clean_backup_id(directory_name) != manifest.backup_id:
                _corrupt(REASON_CORRUPT_BACKUP, "the backup directory does not match its manifest backup_id")
        except InvalidArgumentError:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup directory does not match its manifest backup_id")

    # payload 文件集合必须与 manifest.files 完全一致（§4.1/§4.4 第 2 项前置）。
    payload_entries = [entry.relpath for entry in manifest.files]
    tree_files = set(tree.files)
    expected_files = set(payload_entries)
    if tree_files != expected_files:
        extra = tree_files - expected_files
        if extra:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup contains files not anchored by the manifest")
        _corrupt(REASON_MANIFEST_MISMATCH, "manifest payload files are missing from the backup")

    # SQLite 三查（第 1 项）
    db_path = os.path.join(root_path, DB_RELATIVE)
    facts = check_database_three(db_path)
    if (
        facts.schema_version != manifest.database.schema_version
        or facts.ledger != manifest.database.ledger
    ):
        _corrupt(REASON_SCHEMA_MISMATCH, "the backup manifest database facts do not match the payload")

    # 文件哈希全量复核（第 2 项）
    files_checked = _verify_files_against_manifest(root_path, manifest)
    files_bytes = sum(entry.size for entry in manifest.files)

    # 引用完整性（第 3 项）
    revisions_checked, blobs_checked = _verify_references(root_path, db_path, manifest)

    report = BackupVerifyReport(
        backup_id=manifest.backup_id,
        manifest_sha256=stored_sha,
        sqlite_integrity=facts.integrity,
        sqlite_foreign_keys=facts.foreign_key_violations,
        sqlite_schema_version=facts.schema_version,
        sqlite_ledger=facts.ledger,
        files_expected=len(manifest.files),
        files_checked=files_checked,
        files_bytes=files_bytes,
        references_revisions=revisions_checked,
        references_blobs=blobs_checked,
    )

    if require_report:
        report_path = os.path.join(root_path, VERIFY_REPORT_FILENAME)
        if _kind_of(report_path) != _KIND_FILE:
            _corrupt(REASON_CORRUPT_BACKUP, "the backup verify-report is missing")
        stored_report = _read_regular_bytes(report_path, what=VERIFY_REPORT_FILENAME)
        recomputed = report.canonical_bytes
        if stored_report != recomputed:
            _corrupt(
                REASON_CORRUPT_BACKUP,
                "the backup verify-report does not match the recomputed verification",
            )
    else:
        report_path = os.path.join(root_path, VERIFY_REPORT_FILENAME)
        if _kind_of(report_path) != _KIND_MISSING:
            _corrupt(REASON_CORRUPT_BACKUP, "unexpected verify-report exists before verification")
    return report


def compute_backup_verify_report(backup_root: str | os.PathLike[str]) -> BackupVerifyReport:
    """重算校验结果（自动校验 / create 用）：目录不含 verify-report.json。

    只读；返回的 report.canonical_bytes 是随后落盘 verify-report.json 的字节。
    """
    return _run_verification(
        os.fspath(backup_root), require_report=False, require_directory_name=False
    )


def verify_backup(backup_root: str | os.PathLike[str]) -> BackupVerifyReport:
    """独立只读校验一份正式备份目录（含 verify-report 逐字节重算比对）。

    幂等且零写：重复执行输出字节一致、不改变备份目录任何内容/mtime。
    """
    return _run_verification(
        os.fspath(backup_root), require_report=True, require_directory_name=True
    )


__all__ = [
    "DatabaseFacts",
    "BackupTree",
    "BackupVerifyReport",
    "inspect_database_file",
    "require_ledger_matches_software",
    "check_database_three",
    "compute_backup_verify_report",
    "verify_backup",
]
