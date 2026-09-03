"""SQLiteRevisionMetadataRepository 测试（S1-02）。

覆盖：DTO roundtrip（含回滚链/父修订）、Revision→Mutation 审计链、同商品复合外键
（跨商品 parent/restored_from 拒绝、自引用拒绝）、唯一约束冲突、latest/list 排序
与 limit 校验、数据库级 CHECK/NOT NULL、公开参数校验与安全错误输出。

前提：product_revisions 通过外键引用 mutation_journal 与自身；因此每个测试在用
Repository 创建 Revision 前先创建对应 Mutation journal（fixture 提供 journal repo）。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
)
from commerce_ops.application.contracts.mutations import MutationJournalRecord
from commerce_ops.application.contracts.repositories import RevisionMetadataRepository
from commerce_ops.application.contracts.revisions import RevisionMetadata
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_SHA_A = "a" * 64
_SHA_B = "b" * 64

_REVISION_COLUMNS = (
    "revision_id",
    "product_key",
    "revision_number",
    "parent_revision_id",
    "product_sha256",
    "media_manifest_sha256",
    "mutation_id",
    "changed_by",
    "change_reason",
    "restored_from_revision_id",
    "created_at",
)


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _metadata(**overrides: object) -> RevisionMetadata:
    defaults: dict[str, object] = {
        "revision_id": "rev-0001",
        "product_key": "cal-0001",
        "revision_number": 1,
        "parent_revision_id": None,
        "product_sha256": _SHA_A,
        "media_manifest_sha256": _SHA_B,
        "mutation_id": "mut-1",
        "changed_by": "alice",
        "change_reason": None,
        "restored_from_revision_id": None,
        "created_at": _at(),
    }
    defaults.update(overrides)
    return RevisionMetadata(**defaults)  # type: ignore[arg-type]


@pytest.fixture
def repo(
    tmp_path,
) -> tuple[SQLiteDatabase, SQLiteRevisionMetadataRepository, SQLiteMutationJournalRepository]:
    database = SQLiteDatabase(str(tmp_path / "revisions.db"))
    database.migrate()
    revisions = SQLiteRevisionMetadataRepository(database)
    journal = SQLiteMutationJournalRepository(database)
    return database, revisions, journal


def _seed_mutation(journal: SQLiteMutationJournalRepository, mutation_id: str = "mut-1") -> None:
    journal.create(
        MutationJournalRecord(
            mutation_id=mutation_id,
            operation="product.apply",
            idempotency_key=None,
            created_at=_at(),
            updated_at=_at(),
        )
    )


def _raw(database: SQLiteDatabase, *, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(database.path, autocommit=True)
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _raw_revision_insert(
    conn: sqlite3.Connection,
    revision_id: str | None,
    *,
    product_key: str = "cal-0001",
    revision_number: object = 1,
    parent_revision_id: str | None = None,
    product_sha256: str = _SHA_A,
    media_manifest_sha256: str = _SHA_B,
    mutation_id: str = "mut-1",
    restored_from_revision_id: str | None = None,
    created_at: str = _FIXED_TS,
) -> None:
    conn.execute(
        "INSERT INTO product_revisions (revision_id, product_key, revision_number,"
        " parent_revision_id, product_sha256, media_manifest_sha256, mutation_id,"
        " changed_by, change_reason, restored_from_revision_id, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            revision_id,
            product_key,
            revision_number,
            parent_revision_id,
            product_sha256,
            media_manifest_sha256,
            mutation_id,
            "alice",
            None,
            restored_from_revision_id,
            created_at,
        ),
    )


def _assert_public_safe(error: CommerceOpsError, database: SQLiteDatabase) -> None:
    serialized = json.dumps(error.to_public(), sort_keys=True)
    blob = f"{error} | {error!r} | {serialized}"
    for forbidden in (database.path, "INSERT", "sqlite3", "product_revisions", "UNIQUE"):
        assert forbidden not in blob


# ------------------------------------------------------------ create / get


def test_create_and_get_roundtrip_is_lossless(repo) -> None:
    database, revisions, journal = repo
    _seed_mutation(journal)
    created_at = _at(seconds=3)
    # 先建立父修订与回滚源修订（自引用外键要求被引用行先存在）
    revisions.create(
        _metadata(
            revision_id="rev-001",
            product_key="buf-0001",
            revision_number=1,
            parent_revision_id=None,
        )
    )
    revisions.create(
        _metadata(
            revision_id="rev-099",
            product_key="buf-0001",
            revision_number=99,
            parent_revision_id="rev-001",
        )
    )
    metadata = _metadata(
        revision_id="rev-100",
        product_key="buf-0001",
        revision_number=100,
        parent_revision_id="rev-099",
        product_sha256="C" * 64,  # DTO 归一化为小写
        media_manifest_sha256="D" * 64,
        mutation_id="mut-1",
        changed_by="bob",
        change_reason="restore older snapshot",
        restored_from_revision_id="rev-001",
        created_at=created_at,
    )
    revisions.create(metadata)
    stored = revisions.get("rev-100")
    assert stored is not None
    assert stored.product_sha256 == "c" * 64
    assert stored.media_manifest_sha256 == "d" * 64
    assert stored.parent_revision_id == "rev-099"
    assert stored.restored_from_revision_id == "rev-001"
    assert stored.change_reason == "restore older snapshot"
    assert stored.created_at == created_at
    assert stored.created_at == created_at.astimezone(dt.timezone.utc)
    assert revisions.get("missing") is None


def test_public_queries_reject_empty_or_none_tokens(repo) -> None:
    database, revisions, _ = repo
    for empty in (None, "", "   "):
        with pytest.raises(InvalidArgumentError):
            revisions.get(empty)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            revisions.latest(empty)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            revisions.list_for_product(empty)  # type: ignore[arg-type]
    # 未迁移库 + 合法标识 fail-closed（configuration），非法 token 抛 InvalidArgumentError
    unmigrated = SQLiteDatabase(str(database.path) + ".unmigrated")
    unmigrated_repo = SQLiteRevisionMetadataRepository(unmigrated)
    with pytest.raises(CommerceOpsError) as exc_info:
        unmigrated_repo.latest("cal-0001")
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    with pytest.raises(InvalidArgumentError):
        unmigrated_repo.latest(None)  # type: ignore[arg-type]


def test_create_requires_existing_mutation(repo) -> None:
    database, revisions, journal = repo
    _seed_mutation(journal, mutation_id="mut-1")
    with pytest.raises(ConflictError) as exc_info:
        revisions.create(_metadata(mutation_id="missing-mutation"))
    error = exc_info.value
    assert error.code is ErrorCode.CONFLICT
    assert error.details["reason"] == "missing_mutation"
    _assert_public_safe(error, database)


def test_duplicate_revision_id_raises_conflict(repo) -> None:
    database, revisions, journal = repo
    _seed_mutation(journal)
    revisions.create(_metadata(revision_id="rev-dup"))
    with pytest.raises(ConflictError) as exc_info:
        revisions.create(_metadata(revision_id="rev-dup", revision_number=2))
    error = exc_info.value
    assert error.code is ErrorCode.CONFLICT
    _assert_public_safe(error, database)


def test_duplicate_revision_number_per_product_raises_conflict(repo) -> None:
    database, revisions, journal = repo
    _seed_mutation(journal)
    revisions.create(_metadata(revision_id="rev-1", revision_number=1))
    with pytest.raises(ConflictError) as exc_info:
        revisions.create(_metadata(revision_id="rev-other", revision_number=1))
    error = exc_info.value
    assert error.code is ErrorCode.CONFLICT
    assert error.details["reason"] == "duplicate_revision_number"
    _assert_public_safe(error, database)


def test_revision_number_may_repeat_across_products(repo) -> None:
    _, revisions, journal = repo
    _seed_mutation(journal)
    revisions.create(_metadata(revision_id="rev-p1", product_key="cal-0001", revision_number=1))
    revisions.create(_metadata(revision_id="rev-p2", product_key="buf-0001", revision_number=1))


def test_create_referencing_missing_parent_raises_conflict(repo) -> None:
    database, revisions, journal = repo
    _seed_mutation(journal)
    with pytest.raises(ConflictError) as exc_info:
        revisions.create(
            _metadata(
                revision_id="rev-child",
                revision_number=2,
                parent_revision_id="rev-does-not-exist",
            )
        )
    error = exc_info.value
    assert error.code is ErrorCode.CONFLICT
    assert error.details["reason"] == "invalid_revision_reference"
    _assert_public_safe(error, database)


def test_cross_product_parent_and_restored_from_are_rejected(repo) -> None:
    database, revisions, journal = repo
    _seed_mutation(journal)
    # rev-a-1 属于 cal-0001
    revisions.create(
        _metadata(revision_id="rev-a-1", product_key="cal-0001", revision_number=1)
    )
    # 跨商品 parent：buf-0001 引用属于 cal-0001 的 rev-a-1
    with pytest.raises(ConflictError) as exc_info:
        revisions.create(
            _metadata(
                revision_id="rev-b-2",
                product_key="buf-0001",
                revision_number=2,
                parent_revision_id="rev-a-1",
            )
        )
    error = exc_info.value
    assert error.details["reason"] == "invalid_revision_reference"
    _assert_public_safe(error, database)
    # 跨商品 restored_from：buf-0001 回滚到属于 cal-0001 的 rev-a-1
    with pytest.raises(ConflictError) as exc_info:
        revisions.create(
            _metadata(
                revision_id="rev-b-3",
                product_key="buf-0001",
                revision_number=3,
                restored_from_revision_id="rev-a-1",
            )
        )
    assert exc_info.value.details["reason"] == "invalid_revision_reference"
    # 同商品引用仍然成立
    revisions.create(
        _metadata(
            revision_id="rev-a-2",
            product_key="cal-0001",
            revision_number=2,
            parent_revision_id="rev-a-1",
        )
    )
    revisions.create(
        _metadata(
            revision_id="rev-a-3",
            product_key="cal-0001",
            revision_number=3,
            restored_from_revision_id="rev-a-1",
        )
    )


def test_self_reference_is_rejected(repo) -> None:
    database, revisions, journal = repo
    _seed_mutation(journal)
    revisions.create(_metadata(revision_id="rev-1", revision_number=1))
    # parent == 自身（同 product、同 revision_id）
    with pytest.raises(ConflictError) as exc_info:
        revisions.create(
            _metadata(
                revision_id="rev-1-self",
                revision_number=2,
                parent_revision_id="rev-1-self",
            )
        )
    assert exc_info.value.details["reason"] == "invalid_revision_reference"
    with pytest.raises(ConflictError):
        revisions.create(
            _metadata(
                revision_id="rev-1-self-restored",
                revision_number=3,
                restored_from_revision_id="rev-1-self-restored",
            )
        )


def test_create_referencing_existing_same_product_parent_succeeds(repo) -> None:
    _, revisions, journal = repo
    _seed_mutation(journal)
    revisions.create(_metadata(revision_id="rev-1", revision_number=1))
    revisions.create(
        _metadata(revision_id="rev-2", revision_number=2, parent_revision_id="rev-1")
    )
    assert revisions.get("rev-2").parent_revision_id == "rev-1"


# ------------------------------------------------------------ latest / list


def test_latest_returns_highest_revision_number(repo) -> None:
    _, revisions, journal = repo
    _seed_mutation(journal)
    assert revisions.latest("cal-0001") is None
    for number in (1, 3, 2):
        revisions.create(
            _metadata(
                revision_id=f"rev-{number}",
                revision_number=number,
                parent_revision_id=None if number == 1 else "rev-1",
            )
        )
    latest = revisions.latest("cal-0001")
    assert latest is not None
    assert latest.revision_number == 3
    assert latest.revision_id == "rev-3"
    assert revisions.latest("other-product") is None


def test_list_for_product_orders_by_revision_number_desc(repo) -> None:
    _, revisions, journal = repo
    _seed_mutation(journal)
    # 数字序而非字符串序：10 应排在最前
    for number in (1, 10, 2, 9):
        revisions.create(
            _metadata(
                revision_id=f"rev-{number}",
                product_key="cal-0001",
                revision_number=number,
                parent_revision_id=None if number == 1 else "rev-1",
            )
        )
    revisions.create(_metadata(revision_id="other-1", product_key="buf-0001", revision_number=1))
    listed = revisions.list_for_product("cal-0001")
    assert [r.revision_number for r in listed] == [10, 9, 2, 1]
    assert [r.revision_id for r in listed] == ["rev-10", "rev-9", "rev-2", "rev-1"]
    # 不跨商品泄漏
    assert [r.revision_id for r in revisions.list_for_product("buf-0001")] == ["other-1"]


def test_list_for_product_limit_is_top_n_and_validated(repo) -> None:
    _, revisions, journal = repo
    _seed_mutation(journal)
    for number in (1, 2, 3, 4):
        revisions.create(
            _metadata(
                revision_id=f"rev-{number}",
                product_key="cal-0001",
                revision_number=number,
                parent_revision_id=None if number == 1 else "rev-1",
            )
        )
    assert [r.revision_number for r in revisions.list_for_product("cal-0001", limit=2)] == [4, 3]
    assert [r.revision_number for r in revisions.list_for_product("cal-0001", limit=99)] == [4, 3, 2, 1]
    assert [r.revision_number for r in revisions.list_for_product("cal-0001", limit=None)] == [4, 3, 2, 1]
    for bad in (0, -1, True, 1.5, "2", []):
        with pytest.raises(InvalidArgumentError):
            revisions.list_for_product("cal-0001", limit=bad)  # type: ignore[arg-type]


# ------------------------------------------------------------ 数据库级防御


@pytest.mark.parametrize(
    ("case_name", "kwargs", "expected_text"),
    [
        ("product_sha non-hex", {"product_sha256": "z" * 64}, "CHECK constraint failed"),
        ("product_sha too short", {"product_sha256": "a" * 63}, "CHECK constraint failed"),
        ("product_sha uppercase", {"product_sha256": "A" * 64}, "CHECK constraint failed"),
        ("media_sha non-hex", {"media_manifest_sha256": "z" * 64}, "CHECK constraint failed"),
        ("media_sha too short", {"media_manifest_sha256": "b" * 63}, "CHECK constraint failed"),
        ("revision_number zero", {"revision_number": 0}, "CHECK constraint failed"),
        ("revision_number negative", {"revision_number": -1}, "CHECK constraint failed"),
        ("revision_number real", {"revision_number": 1.5}, "CHECK constraint failed"),
        ("revision_number text", {"revision_number": "abc"}, "CHECK constraint failed"),
        ("null revision_id", {"revision_id": None}, "NOT NULL constraint failed"),
        ("empty revision_id", {"revision_id": ""}, "CHECK constraint failed"),
    ],
)
def test_database_enforces_column_checks(
    repo, case_name: str, kwargs: dict[str, object], expected_text: str
) -> None:
    """每个 case 独立参数与 SQL：失败必须来自该 case 的目标约束，而非唯一冲突。"""
    database, _, _ = repo
    conn = _raw(database)
    revision_id = kwargs.pop("revision_id", f"raw-{case_name.replace(' ', '-')}")
    try:
        with pytest.raises(sqlite3.IntegrityError) as exc:
            _raw_revision_insert(conn, revision_id, **kwargs)  # type: ignore[arg-type]
        assert expected_text in str(exc.value), case_name
    finally:
        conn.close()


def test_database_enforces_product_revision_number_uniqueness(repo) -> None:
    database, _, _ = repo
    conn = _raw(database)
    try:
        _raw_revision_insert(conn, "raw-1", product_key="cal-0001", revision_number=1)
        with pytest.raises(sqlite3.IntegrityError) as exc:
            _raw_revision_insert(conn, "raw-2", product_key="cal-0001", revision_number=1)
        assert "UNIQUE constraint failed" in str(exc.value)
    finally:
        conn.close()


def test_database_rejects_self_reference_even_without_fk_enforcement(repo) -> None:
    """外键关闭时自引用仍被 DB CHECK 拒绝（parent/restored <> revision_id）。"""
    database, _, journal = repo
    _seed_mutation(journal)
    conn = _raw(database, foreign_keys=False)  # 复合 FK 关闭
    try:
        _raw_revision_insert(conn, "rev-1", product_key="cal-0001", revision_number=1)
        with pytest.raises(sqlite3.IntegrityError) as exc:
            _raw_revision_insert(
                conn,
                "rev-1-self",
                product_key="cal-0001",
                revision_number=2,
                parent_revision_id="rev-1-self",
            )
        assert "CHECK constraint failed" in str(exc.value)
        with pytest.raises(sqlite3.IntegrityError):
            _raw_revision_insert(
                conn,
                "rev-1-self-restored",
                product_key="cal-0001",
                revision_number=3,
                restored_from_revision_id="rev-1-self-restored",
            )
    finally:
        conn.close()


def test_database_enforces_self_referential_and_mutation_foreign_keys(repo) -> None:
    database, _, journal = repo
    _seed_mutation(journal)
    conn = _raw(database, foreign_keys=True)
    try:
        # mutation 缺失（Revision→Mutation 链）
        with pytest.raises(sqlite3.IntegrityError) as exc:
            _raw_revision_insert(conn, "raw-child", mutation_id="missing-mut")
        assert "FOREIGN KEY constraint failed" in str(exc.value)
        # 父修订缺失
        with pytest.raises(sqlite3.IntegrityError):
            _raw_revision_insert(
                conn,
                "raw-orphan",
                product_key="cal-0001",
                revision_number=2,
                parent_revision_id="raw-missing-parent",
            )
    finally:
        conn.close()


# ------------------------------------------------------------ 协议与门禁


def test_repository_satisfies_frozen_protocol(repo) -> None:
    _, revisions, _ = repo
    assert isinstance(revisions, RevisionMetadataRepository)
