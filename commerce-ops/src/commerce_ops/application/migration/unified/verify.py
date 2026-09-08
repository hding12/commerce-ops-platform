"""统一迁移编排 —— 目标 verify（S7-02 M1；只读、确定性）。

角色与边界：

- 对**已 apply 目标数据根**执行 §4.4 统一校验（SQLite 三查复用
  ``application.backup.verify`` 的既有原语，不重写判定）并叠加迁移语义的更严
  检查：唯一约束（自然键重复扫描）、Revision↔媒体引用与**孤立文件扫描**、
  未知文件/未解释状态拒绝、run/evidence 形状（单 run、全 completed）。
- 媒体引用面 = 权威 Revision 文档引用（media-manifest blobs + product.json
  变体详情图）。``extra_attributed`` 允许在**双目标独立跑**（§6.2）上下文中把
  对端目标确认的 blob 集合（product_v1 apply 按计划预置的未链接媒体，如未来
  hero 图，见模块内注）计入引用面——任何仍未被解释的磁盘 blob 以
  ``unreferenced_blob`` fail-closed。逐项差异与跨目标比对见 ``snapshot.py``/
  ``service.py``。
- 规范化业务快照抽取嵌入本模块结果（``business_snapshot``，字节确定性），供
  compare 与 report 使用。
- 本模块零写目标、零环境变量、不复制 product 转换/Mutation/Repository/锁逻辑。
"""

from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import dataclass
from typing import Final
from urllib.parse import quote

from commerce_ops.application.backup.verify import check_database_three
from commerce_ops.application.contracts import (
    InvalidArgumentError,
    InvalidStateError,
    RevisionSnapshot,
)
from commerce_ops.application.migration.product_v1.contracts import (
    canonical_json_bytes,
    is_safe_path_entry_name,
)

from .contracts import (
    DB_DIR_ALLOWED,
    DB_FILENAME,
    KIND_TARGET_VERIFY,
    MEDIA_MANIFEST_DOC_FILENAME,
    PRODUCT_DOC_FILENAME,
    REASON_INTEGRITY_FAILURE,
    REASON_MISSING_BLOB,
    REASON_REFERENCE_MISSING,
    REASON_UNEXPLAINED_DIFFERENCE,
    REASON_UNKNOWN_TARGET_CONTENT,
    REASON_UNREFERENCED_BLOB,
    REVISION_DOC_FILENAMES,
    ROOT_DIR_DB,
    ROOT_DIR_MEDIA_BLOBS,
    ROOT_DIR_REVISIONS,
    ROOT_DIR_STAGING,
    SCHEMA_VERSION,
    STAGING_ALLOWED_CHILDREN,
    STAGING_DIR_INTAKE,
    STAGING_DIR_REVISIONS,
    is_sha256_hex,
    sha256_hex,
)
from .snapshot import (
    BusinessSnapshot,
    _decode_document_file,
    _media_manifest_blobs,
    _walk_product_media_refs,
    extract_business_snapshot,
)

_ROOT_DIRS: Final[frozenset[str]] = frozenset(
    {ROOT_DIR_DB, ROOT_DIR_REVISIONS, ROOT_DIR_MEDIA_BLOBS, ROOT_DIR_STAGING}
)

_READ_CHUNK: Final[int] = 1 << 20

_KIND_FILE = "file"
_KIND_DIR = "dir"
_KIND_SYMLINK = "symlink"
_KIND_OTHER = "other"
_KIND_MISSING = "missing"


def _kind_of(path: str) -> str:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return _KIND_MISSING
    if stat.S_ISLNK(info.st_mode):
        return _KIND_SYMLINK
    if stat.S_ISDIR(info.st_mode):
        return _KIND_DIR
    if stat.S_ISREG(info.st_mode):
        return _KIND_FILE
    return _KIND_OTHER


def _fail(reason: str, message: str) -> None:
    raise InvalidStateError(message, details={"reason": reason})


def _entries_of(directory: str) -> list[str]:
    try:
        return sorted(os.listdir(directory))
    except OSError:
        _fail(REASON_UNKNOWN_TARGET_CONTENT, "a managed directory is unreadable")


def _read_regular_bytes(path: str) -> bytes:
    """O_NOFOLLOW 读常规文件全量字节（防替换/符号链接竞态）。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        _fail(REASON_UNKNOWN_TARGET_CONTENT, "a managed file is unreadable")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise InvalidStateError(
                "a managed path is not a regular file",
                details={"reason": REASON_UNKNOWN_TARGET_CONTENT},
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, _READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# 布局 / 未知内容
# ---------------------------------------------------------------------------


def _verify_layout(root: str) -> tuple[dict[str, tuple[int, str]], list[str], set[str]]:
    """受管布局检查：根/db/staging/revisions/media-blobs 的形状与未知条目拒绝。

    返回 (权威文件 digest: relpath → (size, sha256), revision_dir 名清单,
    media-blobs 磁盘 blob sha 集合)。digest **只覆盖权威内容**（db 单文件 +
    revision 文档 + media blob）；锁文件/空 staging 属非权威受管条目，只做形状
    校验不进入字节比对（锁文件由 flock 语义管理、无业务内容）。
    """
    digest: dict[str, tuple[int, str]] = {}
    revision_dirs: list[str] = []
    blob_shas: set[str] = set()

    top_kind = {name: _kind_of(os.path.join(root, name)) for name in _entries_of(root)}
    if set(top_kind) != _ROOT_DIRS or any(kind != _KIND_DIR for kind in top_kind.values()):
        _fail(REASON_UNKNOWN_TARGET_CONTENT, "the target root layout is not the managed layout")

    # db 目录：必须含权威 DB 文件；锁文件（flock 受管、无业务内容）可有可无；
    # 其余条目/符号链接一律未知内容。
    db_dir = os.path.join(root, ROOT_DIR_DB)
    db_entries = {name: _kind_of(os.path.join(db_dir, name)) for name in _entries_of(db_dir)}
    if DB_FILENAME not in db_entries or db_entries[DB_FILENAME] != _KIND_FILE:
        _fail(REASON_UNKNOWN_TARGET_CONTENT, "the target database file is missing")
    if not set(db_entries).issubset(DB_DIR_ALLOWED) or any(
        kind != _KIND_FILE for kind in db_entries.values()
    ):
        _fail(REASON_UNKNOWN_TARGET_CONTENT, "the target db directory carries an unexpected entry")
    # db 内容不进入权威 digest：SQLite 字节一致性由 §4.4 三查与业务快照比对
    # 承担（权威 digest 只锚定 Revision 文档与 media blob 文件，字节确定性不依赖
    # SQLite 页分配实现细节）。

    # staging：只允许空桶 revisions/intake；内容/符号链接一律未解释状态。
    staging_root = os.path.join(root, ROOT_DIR_STAGING)
    staging_entries = {
        name: _kind_of(os.path.join(staging_root, name)) for name in _entries_of(staging_root)
    }
    if set(staging_entries) != STAGING_ALLOWED_CHILDREN or any(
        kind != _KIND_DIR for kind in staging_entries.values()
    ):
        _fail(REASON_UNKNOWN_TARGET_CONTENT, "the target staging layout is unexpected")
    for name in (STAGING_DIR_REVISIONS, STAGING_DIR_INTAKE):
        child = os.path.join(staging_root, name)
        if _entries_of(child):
            _fail(
                REASON_UNKNOWN_TARGET_CONTENT,
                "the target staging carries content after a completed migration",
            )

    # revisions 树 + media-blobs（条目命名/形状；未知内容 fail-closed）。
    revisions_root = os.path.join(root, ROOT_DIR_REVISIONS)
    for product_name in _entries_of(revisions_root):
        product_dir = os.path.join(revisions_root, product_name)
        kind = _kind_of(product_dir)
        if kind != _KIND_DIR:
            _fail(REASON_UNKNOWN_TARGET_CONTENT, "the revisions tree carries an unknown entry")
        if not is_safe_path_entry_name(product_name):
            _fail(REASON_UNKNOWN_TARGET_CONTENT, "the revisions tree carries an invalid product key")
        for revision_name in _entries_of(product_dir):
            revision_dir = os.path.join(product_dir, revision_name)
            rkind = _kind_of(revision_dir)
            if rkind != _KIND_DIR:
                _fail(REASON_UNKNOWN_TARGET_CONTENT, "the revisions tree carries an unknown entry")
            if not is_safe_path_entry_name(revision_name):
                _fail(REASON_UNKNOWN_TARGET_CONTENT, "the revisions tree carries an invalid revision id")
            files = {
                name: _kind_of(os.path.join(revision_dir, name))
                for name in _entries_of(revision_dir)
            }
            if set(files) != REVISION_DOC_FILENAMES or any(kind != _KIND_FILE for kind in files.values()):
                _fail(REASON_UNKNOWN_TARGET_CONTENT, "an authoritative revision is damaged")
            revision_dirs.append(f"{product_name}/{revision_name}")
            for doc_name in sorted(REVISION_DOC_FILENAMES):
                relpath = os.path.join(
                    ROOT_DIR_REVISIONS, product_name, revision_name, doc_name
                )
                data = _read_regular_bytes(os.path.join(root, relpath))
                digest[relpath] = (len(data), sha256_hex(data))
    blob_root = os.path.join(root, ROOT_DIR_MEDIA_BLOBS)
    for name in _entries_of(blob_root):
        kind = _kind_of(os.path.join(blob_root, name))
        if kind == _KIND_SYMLINK:
            _fail(REASON_UNKNOWN_TARGET_CONTENT, "the media-blobs must not contain symbolic links")
        if kind != _KIND_FILE or not is_sha256_hex(name):
            _fail(REASON_UNKNOWN_TARGET_CONTENT, "the media-blobs carries an unknown entry")
        data = _read_regular_bytes(os.path.join(blob_root, name))
        if sha256_hex(data) != name:
            _fail(
                REASON_UNKNOWN_TARGET_CONTENT,
                "a media blob content does not match its content-addressed name",
            )
        digest[os.path.join(ROOT_DIR_MEDIA_BLOBS, name)] = (len(data), name)
        blob_shas.add(name)
    return digest, sorted(revision_dirs), blob_shas


# ---------------------------------------------------------------------------
# 唯一约束（自然键重复扫描；integrity 层约束由 SQLite 三查覆盖，这里是迁移语义
# 的只读复核——即使触发器/索引被绕过也拒绝重复业务键）
# ---------------------------------------------------------------------------

_UNIQUE_KEY_TABLES: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("product_revisions", ("product_key", "revision_number")),
    ("sku_product_allocations", ("product_key",)),
    ("sku_assignments", ("internal_sku",)),
    ("sku_counters", ("product_type_key",)),
    ("migration_product_evidence", ("run_id", "product_key")),
)


def _verify_unique_keys(conn: sqlite3.Connection) -> None:
    for table, columns in _UNIQUE_KEY_TABLES:
        select = ", ".join(columns)
        row = conn.execute(
            f'SELECT count(*) FROM (SELECT {select} FROM "{table}"'
            f" GROUP BY {select} HAVING count(*) > 1)"
        ).fetchone()
        if int(row[0]) != 0:
            _fail(
                REASON_INTEGRITY_FAILURE,
                "the target database carries duplicate natural business keys",
            )


# ---------------------------------------------------------------------------
# run / evidence 形状（未解释状态）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RunEvidenceFacts:
    run_id: str
    status: str
    product_count: int
    evidence_items: int
    evidence_completed: int
    source_inventory_sha256: str
    source_facts_sha256: str
    conversion_plan_sha256: str
    run_sha256: str

    def to_jsonable(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "product_count": self.product_count,
            "evidence_items": self.evidence_items,
            "evidence_completed": self.evidence_completed,
            "source_inventory_sha256": self.source_inventory_sha256,
            "source_facts_sha256": self.source_facts_sha256,
            "conversion_plan_sha256": self.conversion_plan_sha256,
            "run_sha256": self.run_sha256,
        }


def _read_run_evidence(conn: sqlite3.Connection) -> RunEvidenceFacts:
    rows = conn.execute(
        "SELECT run_id, status, product_count, source_inventory_sha256,"
        " source_facts_sha256, conversion_plan_sha256, completed_at"
        " FROM migration_run_intents ORDER BY run_id"
    ).fetchall()
    if len(rows) != 1:
        _fail(
            REASON_UNEXPLAINED_DIFFERENCE,
            "the target must carry exactly one completed migration run",
        )
    run = rows[0]
    run_id, status = str(run["run_id"]), str(run["status"])
    if status != "completed" or run["completed_at"] is None:
        _fail(
            REASON_UNEXPLAINED_DIFFERENCE,
            "the target migration run is not completed",
        )
    items = conn.execute(
        "SELECT status, count(*) FROM migration_product_evidence GROUP BY status"
    ).fetchall()
    total = 0
    completed = 0
    for row in items:
        total += int(row[1])
        if str(row[0]) == "completed":
            completed = int(row[1])
    if completed != total:
        _fail(
            REASON_UNEXPLAINED_DIFFERENCE,
            "the target migration evidence carries non-completed items",
        )
    payload: dict[str, object] = {
        "run_id": run_id,
        "status": status,
        "product_count": int(run["product_count"]),
        "source_inventory_sha256": str(run["source_inventory_sha256"]),
        "source_facts_sha256": str(run["source_facts_sha256"]),
        "conversion_plan_sha256": str(run["conversion_plan_sha256"]),
    }
    return RunEvidenceFacts(
        run_id=run_id,
        status=status,
        product_count=int(run["product_count"]),
        evidence_items=total,
        evidence_completed=completed,
        source_inventory_sha256=str(run["source_inventory_sha256"]),
        source_facts_sha256=str(run["source_facts_sha256"]),
        conversion_plan_sha256=str(run["conversion_plan_sha256"]),
        run_sha256=sha256_hex(canonical_json_bytes(payload)),
    )


# ---------------------------------------------------------------------------
# Revision ↔ 文档 ↔ 媒体引用
# ---------------------------------------------------------------------------


def _verify_revision_references(
    conn: sqlite3.Connection, root: str
) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    """DB 行 ↔ 权威 Revision 目录 1:1 + 文档自洽 + 引用集合。

    返回 ({(product_key, revision_id): (product_sha256, media_manifest_sha256)},
    文档引用 blob sha 集合)；任何缺失/形状/哈希不一致 → reference_missing。
    """
    rows = conn.execute(
        "SELECT product_key, revision_id, product_sha256, media_manifest_sha256"
        " FROM product_revisions ORDER BY product_key, revision_id"
    ).fetchall()
    db_rows: dict[tuple[str, str], tuple[str, str]] = {}
    referenced_blobs: set[str] = set()
    for row in rows:
        product_key = str(row["product_key"])
        revision_id = str(row["revision_id"])
        db_rows[(product_key, revision_id)] = (
            str(row["product_sha256"]),
            str(row["media_manifest_sha256"]),
        )
    revision_root = os.path.join(root, ROOT_DIR_REVISIONS)
    seen_dirs: set[tuple[str, str]] = set()
    for product_name in _entries_of(revision_root):
        product_dir = os.path.join(revision_root, product_name)
        for revision_name in _entries_of(product_dir):
            seen_dirs.add((product_name, revision_name))
            if (product_name, revision_name) not in db_rows:
                _fail(
                    REASON_UNKNOWN_TARGET_CONTENT,
                    "the revisions tree carries a revision without a database row",
                )
    if seen_dirs != set(db_rows):
        _fail(
            REASON_REFERENCE_MISSING,
            "a database revision row has no authoritative revision directory",
        )
    for (product_key, revision_id), (row_product_sha, row_manifest_sha) in sorted(db_rows.items()):
        revision_dir = os.path.join(revision_root, product_key, revision_id)
        product_bytes = _read_regular_bytes(os.path.join(revision_dir, PRODUCT_DOC_FILENAME))
        manifest_bytes = _read_regular_bytes(
            os.path.join(revision_dir, MEDIA_MANIFEST_DOC_FILENAME)
        )
        try:
            snapshot = RevisionSnapshot(
                product_key=product_key,
                revision_id=revision_id,
                product_json=product_bytes,
                media_manifest_json=manifest_bytes,
            )
        except InvalidArgumentError:
            _fail(REASON_REFERENCE_MISSING, "an authoritative revision is not decodable")
        if (
            snapshot.product_sha256 != row_product_sha
            or snapshot.media_manifest_sha256 != row_manifest_sha
        ):
            _fail(
                REASON_REFERENCE_MISSING,
                "a revision document hash does not match its database row",
            )
        try:
            product_doc = _decode_document_file(os.path.join(revision_dir, PRODUCT_DOC_FILENAME))
            manifest_doc = _decode_document_file(
                os.path.join(revision_dir, MEDIA_MANIFEST_DOC_FILENAME)
            )
        except (InvalidArgumentError, InvalidStateError):
            _fail(REASON_REFERENCE_MISSING, "an authoritative revision is not decodable")
        referenced_blobs.update(_walk_product_media_refs(product_doc))
        referenced_blobs.update(_media_manifest_blobs(manifest_doc))
    return db_rows, referenced_blobs


def _verify_media_blobs(
    root: str, referenced_blobs: set[str], blob_shas: set[str], extra_attributed: frozenset[str]
) -> int:
    """引用存在/内容有效 + 孤立文件扫描（迁移语义比备份更严）。

    - 每个文档引用 blob 必须存在且内容哈希与引用一致（缺失/漂移 → missing_blob）。
    - 磁盘上仍无法被解释的 blob（不在引用面、也不在调用方提供的双目标对端
      attributed 集合内）→ unreferenced_blob。
    - 返回引用复核数。
    """
    blob_root = os.path.join(root, ROOT_DIR_MEDIA_BLOBS)
    checked = 0
    for sha in sorted(referenced_blobs):
        path = os.path.join(blob_root, sha)
        kind = _kind_of(path)
        if kind != _KIND_FILE:
            _fail(REASON_MISSING_BLOB, "a media blob referenced by a revision is missing")
        data = _read_regular_bytes(path)
        if sha256_hex(data) != sha:
            _fail(
                REASON_MISSING_BLOB,
                "a referenced media blob content does not match its hash",
            )
        checked += 1
    unexplained = blob_shas - referenced_blobs - set(extra_attributed)
    for sha in sorted(unexplained):
        _fail(
            REASON_UNREFERENCED_BLOB,
            "the target carries a media blob that is not referenced by any revision",
        )
    return checked


# ---------------------------------------------------------------------------
# 计数
# ---------------------------------------------------------------------------


def _counts_of(conn: sqlite3.Connection, blob_count: int) -> dict[str, int]:
    def _count(table: str) -> int:
        return int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])

    products = int(
        conn.execute("SELECT count(DISTINCT product_key) FROM product_revisions").fetchone()[0]
    )
    return {
        "products": products,
        "revisions": _count("product_revisions"),
        "skus": _count("sku_assignments"),
        "media_blobs": blob_count,
        "audit_events": _count("audit_events"),
        "evidence_items": _count("migration_product_evidence"),
    }


# ---------------------------------------------------------------------------
# 目标 verify 结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TargetVerifyReport:
    """单目标只读 verify 的确定性结果（成功路径；失败以稳定错误抛出）。

    ``payload`` 为确定性 JSON 面（无时间/路径外显；可重复执行字节一致）；
    ``business_snapshot`` 携带规范化业务快照（供逐项 compare）；
    ``authoritative_digest`` 为权威文件 digest（db/revision 文档/media blob，
    按 relpath → (size, sha256)），供跨目标树级比对。
    """

    target_data_root: str
    payload: dict[str, object]
    business_snapshot: BusinessSnapshot
    authoritative_digest: dict[str, tuple[int, str]]
    run: RunEvidenceFacts

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.payload)

    @property
    def sha256(self) -> str:
        return sha256_hex(self.canonical_bytes)

    def __repr__(self) -> str:
        return (
            f"TargetVerifyReport(status={self.payload.get('status')!r}, "
            f"run_id={self.run.run_id!r}, sha256={self.sha256})"
        )


def disk_blob_set(target_data_root: str) -> frozenset[str]:
    """只读读取目标 media-blobs 的磁盘 blob 集合（对端归因 / 快速预检用）。

    条目必须是常规 64 位 hex 文件（与 verify 布局规则一致）；符号链接/未知条目
    → ``unknown_target_content``。只读、零写。
    """
    root = os.fspath(target_data_root)
    blob_dir = os.path.join(root, ROOT_DIR_MEDIA_BLOBS)
    result: set[str] = set()
    for name in _entries_of(blob_dir):
        kind = _kind_of(os.path.join(blob_dir, name))
        if kind != _KIND_FILE or not is_sha256_hex(name):
            _fail(
                REASON_UNKNOWN_TARGET_CONTENT,
                "the target media-blobs carries an unknown entry",
            )
        result.add(name)
    return frozenset(result)


def verify_target(
    target_data_root: str,
    *,
    extra_attributed: frozenset[str] | None = None,
) -> TargetVerifyReport:
    """对已 apply 目标执行只读 verify（§4.4 + 迁移更严语义；零写、幂等、确定性）。

    ``extra_attributed``：双目标独立跑上下文中由对端目标确认的 media blob 集合
    （product_v1 apply 会按媒体计划预置尚未被 Revision 文档链接的 blob，如后续
    hero 流程使用的媒体；对端独立复现即其确定性证明）。未提供时采用纯文档引用
    面（更严）。
    """
    root = os.fspath(target_data_root)
    if extra_attributed is not None and (
        not isinstance(extra_attributed, frozenset)
        or any(not is_sha256_hex(sha) for sha in extra_attributed)
    ):
        raise InvalidArgumentError(
            "extra_attributed must be a frozenset of sha256 hex values",
            details={"field": "extra_attributed", "reason": "invalid_type"},
        )
    attributed = frozenset() if extra_attributed is None else extra_attributed

    digest, _revision_dirs, blob_shas = _verify_layout(root)
    db_path = os.path.join(root, ROOT_DIR_DB, DB_FILENAME)
    # §4.4 第 1 项：SQLite 三查（integrity/FK/schema 台账 vs 软件注册表）。
    facts = check_database_three(db_path)

    conn = sqlite3.connect(f"file:{quote(db_path)}?mode=ro", uri=True, autocommit=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        _verify_unique_keys(conn)
        run = _read_run_evidence(conn)
        _db_rows, referenced_blobs = _verify_revision_references(conn, root)
        counts = _counts_of(conn, blob_count=len(blob_shas))
    except sqlite3.Error as exc:
        raise InvalidStateError(
            "the target database could not be read during verification",
            details={"reason": REASON_INTEGRITY_FAILURE},
        ) from exc
    finally:
        conn.close()

    blobs_checked = _verify_media_blobs(root, referenced_blobs, blob_shas, attributed)
    snapshot = extract_business_snapshot(root)

    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND_TARGET_VERIFY,
        "status": "verified",
        "run": run.to_jsonable(),
        "sqlite": {
            "integrity": "ok",
            "foreign_keys": [
                {"table": table, "rowid": rowid, "parent": parent, "fkid": fkid}
                for (table, rowid, parent, fkid) in facts.foreign_key_violations
            ],
            "schema_version": facts.schema_version,
            "ledger": [entry.to_jsonable() for entry in facts.ledger],
        },
        "media": {
            "revisions_checked": len(_db_rows),
            "blobs_checked": blobs_checked,
            "blobs_referenced": len(referenced_blobs),
            "blobs_on_disk": len(blob_shas),
            "planned_unlinked": len(blob_shas - referenced_blobs),
            "unreferenced": 0,
        },
        "counts": counts,
        "business_snapshot_sha256": snapshot.sha256,
    }
    return TargetVerifyReport(
        target_data_root=os.path.realpath(root),
        payload=payload,
        business_snapshot=snapshot,
        authoritative_digest=digest,
        run=run,
    )


__all__ = [
    "RunEvidenceFacts",
    "TargetVerifyReport",
    "verify_target",
    "disk_blob_set",
]
