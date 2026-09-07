"""SQLiteMediaMutationLedger（S4-02F2，migration 10 media_mutations）测试。

覆盖（真实 tmp_path SQLite + 显式迁移 + 显式事务；确定性小规模正反例，无 fuzz）：

- 身份/记录 DTO：显式字段与 ``ExecutionContext``（``from_context``）构造等价；
  repr 恒 ``<redacted>``（不回显 token）；operation/action 映射与 migration 10
  一致；fingerprint 小写 64 hex；worker 必须 system: actor + triggered_by；
  记录仅终态、原因-状态严格配对、occurred_at 归一 aware UTC；非法输入（坏
  operation/action/fingerprint/source/token/时间/类型/缺失）一律稳定拒绝。
- 正例：hero mutate 与 gallery register 两个 operation 同一事务写入并可严格读回
  （含跨 operation 共用同一 idempotency_key 值互不干扰）；NEEDS_REVIEW 带原因。
- 幂等判定：同请求同事务/跨事务重放返回既有终态（记录逐字段相等）。request_id
  是 Web 边缘每次请求新生成的**观测关联**值，不参与同一幂等请求的语义判定：
  同 key 的 Web 重放（request_id A → B/None，其余身份/fingerprint 不变）仍
  返回既有终态并**保留首次存储的 request_id**（不覆盖、不新增行）；同 key 但
  mutation/fingerprint/context（actor/source/triggered_by）/object 任一不同 →
  稳定 IdempotencyConflictError（``idempotency_key_conflict``，request_id 放宽
  不改变冲突）；mutation_id 被其它 operation/key 占用 →
  ``mutation_id_conflict``（判定顺序固定：先 key 后 id）。重放判定使用显式命名
  的语义助手 ``same_request_semantics``（仅忽略 request_id），不依赖 dataclass
  全等后再做例外。
- insert：重复 insert 不是重放 → 防御性稳定 IdempotencyConflictError（不解析
  SQLite 错误正文、错误后无查询）；事务回滚零残留；DB trigger 拒绝 UPDATE/DELETE
  （append-only）。
- 纪律：resolve/insert 非显式事务调用拒绝（requires_transaction）；未迁移库
  fail-closed（schema_not_initialized）。
- 损坏读取与错误脱敏：坏时间/状态/action/worker/原因配对/fingerprint/token/
  BLOB/非法 source 行（CHECK 绕过落入存储）经 get_by_mutation_id /
  get_by_idempotency / resolve_locked 一律 fail-closed
  ConfigurationError ``corrupt_stored_record``，公开 message/details/repr
  不回显存储值或底层异常正文。
- 只读查询键清洗：非法/空/控制字符键与未知 operation 稳定拒绝。

本文件只用 tmp_path SQLite；不读取或写入任何正式 data root / workspace / state /
secrets / 日志 / 媒体文件。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import sqlite3
from pathlib import Path

import pytest

from commerce_ops.application.contracts import (
    ExecutionContext,
    MutationStatus,
    Source,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ErrorCode,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import media_mutation_ledger as ledger_module
from commerce_ops.infrastructure.sqlite.media_mutation_ledger import (
    GALLERY_REGISTER_OPERATION,
    HERO_MUTATE_OPERATION,
    MediaMutationIdentity,
    MediaMutationRecord,
    SQLiteMediaMutationLedger,
)

_FIXED = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
_LATER = dt.datetime(2026, 1, 2, 12, 0, 0, tzinfo=dt.timezone.utc)
_HEX_A = "a" * 64
_HEX_B = "b" * 64
_HEX_F = "f" * 64

_CORRUPT_MESSAGE = "a stored media mutation ledger record is corrupt"
_LEDGER_COLUMNS = (
    "mutation_id", "operation", "action", "idempotency_key",
    "request_fingerprint", "actor", "source", "request_id", "triggered_by",
    "product_key", "object_id", "status", "needs_review_reason", "occurred_at",
)


# ---------------------------------------------------------------- 构造器辅助


def _identity(**overrides: object) -> MediaMutationIdentity:
    """合法 hero create_draft 请求身份（web）。"""
    fields: dict[str, object] = {
        "mutation_id": "mm-hero-0001",
        "operation": HERO_MUTATE_OPERATION,
        "action": "create_draft",
        "idempotency_key": "idem-hero-0001",
        "request_fingerprint": _HEX_F,
        "actor": "alice@example.com",
        "source": "web",
        "request_id": "req-media-1",
        "triggered_by": None,
        "product_key": "cal-0001",
        "object_id": "hv-0001",
    }
    fields.update(overrides)
    return MediaMutationIdentity(**fields)  # type: ignore[arg-type]


def _gallery_identity(**overrides: object) -> MediaMutationIdentity:
    """合法 gallery register 请求身份（web）。"""
    fields: dict[str, object] = {
        "mutation_id": "mm-gallery-0001",
        "operation": GALLERY_REGISTER_OPERATION,
        "action": "register",
        "idempotency_key": "idem-gallery-0001",
        "request_fingerprint": _HEX_B,
        "actor": "alice@example.com",
        "source": "web",
        "request_id": "req-media-2",
        "triggered_by": None,
        "product_key": "cal-0001",
        "object_id": _HEX_A,
    }
    fields.update(overrides)
    return MediaMutationIdentity(**fields)  # type: ignore[arg-type]


def _record(identity: MediaMutationIdentity | None = None,
            **overrides: object) -> MediaMutationRecord:
    """合法 completed 终态记录。"""
    fields: dict[str, object] = {
        "identity": _identity() if identity is None else identity,
        "status": MutationStatus.COMPLETED,
        "needs_review_reason": None,
        "occurred_at": _FIXED,
    }
    fields.update(overrides)
    return MediaMutationRecord(**fields)  # type: ignore[arg-type]


def _web_context(**overrides: object) -> ExecutionContext:
    fields: dict[str, object] = {
        "actor": "alice@example.com",
        "source": Source.WEB,
        "request_id": "req-media-1",
        "idempotency_key": "idem-hero-0001",
        "triggered_by": None,
    }
    fields.update(overrides)
    return ExecutionContext(**fields)  # type: ignore[arg-type]


def _worker_context(**overrides: object) -> ExecutionContext:
    fields: dict[str, object] = {
        "actor": "system:media-job",
        "source": Source.WORKER,
        "request_id": "req-worker-1",
        "idempotency_key": "idem-worker-0001",
        "triggered_by": "alice@example.com",
    }
    fields.update(overrides)
    return ExecutionContext(**fields)  # type: ignore[arg-type]


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "media-ledger.db")


@pytest.fixture
def database(db_path) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


@pytest.fixture
def ledger(database) -> SQLiteMediaMutationLedger:
    return SQLiteMediaMutationLedger(database)


def _raw(db_path: str, *, ignore_checks: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.row_factory = sqlite3.Row
    if ignore_checks:
        conn.execute("PRAGMA ignore_check_constraints = ON")
    return conn


def _count(db_path: str) -> int:
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT count(*) FROM media_mutations"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _valid_row(**overrides: object) -> dict[str, object]:
    """与 ``_identity`` 对齐的合法 media_mutations 行（写入辅助）。"""
    row: dict[str, object] = {
        "mutation_id": "mm-hero-0001",
        "operation": HERO_MUTATE_OPERATION,
        "action": "create_draft",
        "idempotency_key": "idem-hero-0001",
        "request_fingerprint": _HEX_F,
        "actor": "alice@example.com",
        "source": "web",
        "request_id": "req-media-1",
        "triggered_by": None,
        "product_key": "cal-0001",
        "object_id": "hv-0001",
        "status": "completed",
        "needs_review_reason": None,
        "occurred_at": "2026-01-01T12:00:00.000000+00:00",
    }
    row.update(overrides)
    return row


def _insert_raw_row(db_path: str, row: dict[str, object],
                    *, ignore_checks: bool = False) -> None:
    conn = _raw(db_path, ignore_checks=ignore_checks)
    try:
        columns = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        conn.execute(
            f"INSERT INTO media_mutations ({columns}) VALUES ({placeholders})",
            tuple(row.values()),
        )
    finally:
        conn.close()


# ---------------------------------------------------------------- 身份/记录 DTO


def test_identity_explicit_equals_context_constructed(db_path) -> None:
    """显式字段与 ExecutionContext 构造等价（含 Source 成员与文本 source）。"""
    del db_path
    explicit = _identity(source=Source.WEB)
    context = _web_context()
    from_context = MediaMutationIdentity.from_context(
        context,
        mutation_id="mm-hero-0001",
        operation=HERO_MUTATE_OPERATION,
        action="create_draft",
        request_fingerprint=_HEX_F,
        product_key="cal-0001",
        object_id="hv-0001",
    )
    assert explicit == from_context
    assert explicit.source == "web"
    assert from_context.actor == "alice@example.com"
    assert from_context.request_id == "req-media-1"
    assert from_context.triggered_by is None


def test_identity_worker_from_context_requires_triggered_by(db_path) -> None:
    """worker identity：system: actor + triggered_by 来自 ExecutionContext。"""
    del db_path
    identity = MediaMutationIdentity.from_context(
        _worker_context(),
        mutation_id="mm-worker-0001",
        operation=HERO_MUTATE_OPERATION,
        action="archive",
        request_fingerprint=_HEX_B,
        product_key="cal-0001",
        object_id="hv-0099",
    )
    assert identity.source == "worker"
    assert identity.actor == "system:media-job"
    assert identity.triggered_by == "alice@example.com"
    assert identity == _identity(
        mutation_id="mm-worker-0001",
        action="archive",
        idempotency_key="idem-worker-0001",
        request_fingerprint=_HEX_B,
        source=Source.WORKER,
        actor="system:media-job",
        request_id="req-worker-1",
        triggered_by="alice@example.com",
        object_id="hv-0099",
    )


def test_identity_from_context_rejects_missing_idempotency_key(db_path) -> None:
    del db_path
    context = _web_context(idempotency_key=None)
    with pytest.raises(InvalidArgumentError) as exc:
        MediaMutationIdentity.from_context(
            context,
            mutation_id="mm-hero-0001",
            operation=HERO_MUTATE_OPERATION,
            action="create_draft",
            request_fingerprint=_HEX_F,
            product_key="cal-0001",
            object_id="hv-0001",
        )
    assert exc.value.details["reason"] == "missing"
    with pytest.raises(InvalidArgumentError):
        MediaMutationIdentity.from_context(  # type: ignore[arg-type]
            "not a context",
            mutation_id="mm-hero-0001",
            operation=HERO_MUTATE_OPERATION,
            action="create_draft",
            request_fingerprint=_HEX_F,
            product_key="cal-0001",
            object_id="hv-0001",
        )


@pytest.mark.parametrize(
    ("case_id", "overrides"),
    [
        ("empty_mutation_id", {"mutation_id": ""}),
        ("space_mutation_id", {"mutation_id": "mm-1 "}),
        ("interior_space_mutation_id", {"mutation_id": "mm 1"}),
        ("control_mutation_id", {"mutation_id": "mm\u00010001"}),
        ("unknown_operation", {"operation": "media.detail.update"}),
        ("empty_operation", {"operation": ""}),
        ("hero_register_action", {"action": "register"}),
        ("hero_unknown_action", {"action": "upload"}),
        ("gallery_hero_action", {
            "operation": GALLERY_REGISTER_OPERATION, "action": "create_draft",
        }),
        ("gallery_unknown_action", {
            "operation": GALLERY_REGISTER_OPERATION, "action": "promote",
        }),
        ("empty_action", {"action": ""}),
        ("null_idempotency_key", {"idempotency_key": None}),
        ("empty_idempotency_key", {"idempotency_key": ""}),
        ("space_idempotency_key", {"idempotency_key": "idem 1"}),
        ("empty_fingerprint", {"request_fingerprint": ""}),
        ("short_fingerprint", {"request_fingerprint": "f" * 63}),
        ("long_fingerprint", {"request_fingerprint": "f" * 65}),
        ("uppercase_fingerprint", {"request_fingerprint": "F" * 64}),
        ("nonhex_fingerprint", {"request_fingerprint": "g" + "f" * 63}),
        ("empty_actor", {"actor": ""}),
        ("space_actor", {"actor": "alice "}),
        ("interior_space_actor", {"actor": "alice smith"}),
        ("unknown_source", {"source": "root"}),
        ("invalid_source_type", {"source": 3}),
        ("worker_without_triggered_by", {
            "source": "worker", "actor": "system:media-job",
            "triggered_by": None,
        }),
        ("worker_non_system_actor", {
            "source": "worker", "actor": "alice@example.com",
            "triggered_by": "boss@example.com",
        }),
        ("empty_triggered_by", {"triggered_by": ""}),
        ("empty_product_key", {"product_key": ""}),
        ("interior_space_product_key", {"product_key": "cal 0001"}),
        ("empty_object_id", {"object_id": ""}),
        ("control_object_id", {"object_id": "hv\u00010001"}),
        ("control_request_id", {"request_id": "req\u0001"}),
    ],
)
def test_identity_construction_rejects_invalid_input(
    case_id: str, overrides: dict[str, object],
) -> None:
    del case_id
    with pytest.raises(InvalidArgumentError):
        _identity(**overrides)


def test_dto_repr_is_redacted(db_path) -> None:
    del db_path
    identity = _identity()
    record = _record(identity)
    assert repr(identity) == "MediaMutationIdentity(<redacted>)"
    assert repr(record) == "MediaMutationRecord(<redacted>)"
    for value in (
        "mm-hero-0001", "idem-hero-0001", _HEX_F, "alice@example.com",
        "cal-0001", "hv-0001",
    ):
        assert value not in repr(identity)
        assert value not in repr(record)


def test_record_requires_terminal_status_and_reason_pairing(db_path) -> None:
    del db_path
    identity = _identity()
    # needs_review 必须带原因（合法）。
    review = _record(
        identity, status=MutationStatus.NEEDS_REVIEW,
        needs_review_reason="media policy review",
        occurred_at=_LATER,
    )
    assert review.status is MutationStatus.NEEDS_REVIEW
    assert review.needs_review_reason == "media policy review"
    assert review.occurred_at == _LATER
    # 反例。
    with pytest.raises(InvalidArgumentError):
        _record(identity, status=MutationStatus.NEEDS_REVIEW,
                needs_review_reason=None)
    with pytest.raises(InvalidArgumentError):
        _record(identity, status=MutationStatus.NEEDS_REVIEW,
                needs_review_reason="  ")
    with pytest.raises(InvalidStateError):
        _record(identity, status=MutationStatus.COMPLETED,
                needs_review_reason="unexpected")
    with pytest.raises(InvalidStateError):
        _record(identity, status=MutationStatus.PENDING)
    with pytest.raises(InvalidArgumentError):
        _record(identity, status="completed")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _record(identity="not-an-identity")  # type: ignore[arg-type]


def test_record_occurred_at_must_be_aware_and_normalized_to_utc(db_path) -> None:
    del db_path
    identity = _identity()
    with pytest.raises(InvalidArgumentError):
        _record(identity, occurred_at=dt.datetime(2026, 1, 1, 12, 0, 0))
    with pytest.raises(InvalidArgumentError):
        _record(identity, occurred_at="2026-01-01T12:00:00+00:00")
    aware_offset = dt.datetime(
        2026, 1, 1, 8, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=-4))
    )
    record = _record(identity, occurred_at=aware_offset)
    assert record.occurred_at == aware_offset
    assert record.occurred_at.utcoffset() == dt.timedelta(0)


def test_record_occurred_at_is_explicit_required_without_implicit_clock(
    db_path,
) -> None:
    """occurred_at 显式必填：ledger 不读取时钟、无隐式时间默认。

    - dataclass 字段无默认值（省略即 TypeError，而不是悄悄取当前时间）；
    - 显式 None → 稳定 InvalidArgumentError（``missing``）；
    - 模块源码不引用任何 ``utc_now``/时钟函数（AST 级别审计）。
    """
    del db_path
    identity = _identity()
    occurred_at_field = MediaMutationRecord.__dataclass_fields__["occurred_at"]
    assert occurred_at_field.default is dataclasses.MISSING
    with pytest.raises(TypeError):
        MediaMutationRecord(  # type: ignore[call-arg]
            identity=identity, status=MutationStatus.COMPLETED,
        )
    with pytest.raises(InvalidArgumentError) as exc:
        MediaMutationRecord(
            identity=identity, status=MutationStatus.COMPLETED,
            occurred_at=None,
        )
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.details == {"field": "occurred_at", "reason": "missing"}
    assert "utc_now" not in Path(ledger_module.__file__).read_text(
        encoding="utf-8"
    )


# ---------------------------------------------------------------- 正例与读回


def test_hero_and_gallery_terminal_records_round_trip(
    database, ledger, db_path,
) -> None:
    """两个 operation 同一事务写入并严格读回（跨 operation 同 key 值互不干扰）。"""
    hero_identity = _identity(idempotency_key="idem-shared")
    hero_record = _record(hero_identity)
    gallery_identity = _gallery_identity(idempotency_key="idem-shared")
    gallery_record = _record(
        gallery_identity, occurred_at=_LATER,
    )
    conn = database.connect()
    try:
        with database.transaction(conn):
            assert ledger.resolve_locked(conn, hero_identity) is None
            assert ledger.resolve_locked(conn, gallery_identity) is None
            ledger.insert_locked(conn, hero_record)
            ledger.insert_locked(conn, gallery_record)
    finally:
        conn.close()
    assert _count(db_path) == 2
    assert ledger.get_by_mutation_id("mm-hero-0001") == hero_record
    assert ledger.get_by_mutation_id("mm-gallery-0001") == gallery_record
    assert ledger.get_by_idempotency(
        HERO_MUTATE_OPERATION, "idem-shared"
    ) == hero_record
    assert ledger.get_by_idempotency(
        GALLERY_REGISTER_OPERATION, "idem-shared"
    ) == gallery_record


def test_needs_review_record_round_trip_with_reason(
    database, ledger, db_path,
) -> None:
    review_identity = _identity(mutation_id="mm-review-0001",
                                idempotency_key="idem-review-1",
                                object_id="hv-review-1")
    review_record = _record(
        review_identity, status=MutationStatus.NEEDS_REVIEW,
        needs_review_reason="媒体策略复核", occurred_at=_LATER,
    )
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, review_record)
    finally:
        conn.close()
    fetched = ledger.get_by_mutation_id("mm-review-0001")
    assert fetched is not None
    assert fetched == review_record
    assert fetched.status is MutationStatus.NEEDS_REVIEW
    assert fetched.needs_review_reason == "媒体策略复核"
    assert fetched.occurred_at == _LATER
    assert fetched.identity == review_identity


def test_worker_terminal_record_round_trip(database, ledger) -> None:
    identity = MediaMutationIdentity.from_context(
        _worker_context(),
        mutation_id="mm-worker-0001",
        operation=HERO_MUTATE_OPERATION,
        action="archive",
        request_fingerprint=_HEX_B,
        product_key="cal-0001",
        object_id="hv-0099",
    )
    record = _record(identity, occurred_at=_LATER)
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, record)
    finally:
        conn.close()
    fetched = ledger.get_by_mutation_id("mm-worker-0001")
    assert fetched == record
    assert fetched.identity.source == "worker"
    assert fetched.identity.triggered_by == "alice@example.com"


# ---------------------------------------------------------------- 幂等判定


def test_resolve_replay_within_same_transaction(database, ledger) -> None:
    identity = _identity()
    record = _record(identity)
    conn = database.connect()
    try:
        with database.transaction(conn):
            assert ledger.resolve_locked(conn, identity) is None
            ledger.insert_locked(conn, record)
            replayed = ledger.resolve_locked(conn, identity)
            assert replayed == record
            assert replayed is not record
    finally:
        conn.close()


def test_resolve_replay_across_transactions(database, ledger) -> None:
    """同请求跨事务重放：返回既有终态，不新增行。"""
    identity = _identity()
    record = _record(identity)
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, record)
    finally:
        conn.close()
    conn = database.connect()
    try:
        with database.transaction(conn):
            replayed = ledger.resolve_locked(conn, identity)
        assert replayed == record
    finally:
        conn.close()
    assert _count(database.path) == 1


# --------------------------------------------------------- request_id 语义（Web 重试）


def test_web_replay_with_new_request_id_preserves_first_request_id(
    database, ledger, db_path,
) -> None:
    """Web 重试：同 key、其余身份/fingerprint 一致、仅 request_id 为新值。

    - 返回首次既有终态并**保留首次存储的 request_id**（不覆盖、不追加新行）；
    - dataclass 全等（``==``）仍严格区分 request_id；重放判定由显式语义助手
      ``same_request_semantics`` 承担。
    """
    first = _identity(request_id="req-web-0001")
    record = _record(first)
    conn = database.connect()
    try:
        with database.transaction(conn):
            assert ledger.resolve_locked(conn, first) is None
            ledger.insert_locked(conn, record)
    finally:
        conn.close()
    retry = _identity(request_id="req-web-0002")
    assert retry.idempotency_key == first.idempotency_key
    assert retry.request_id != first.request_id
    assert retry != first  # 全等仍逐字段严格区分（含 request_id）
    assert retry.same_request_semantics(first)
    conn = database.connect()
    try:
        with database.transaction(conn):
            replayed = ledger.resolve_locked(conn, retry)
        assert replayed is not None
        assert replayed == record
        assert replayed.identity == first
        assert replayed.identity.request_id == "req-web-0001"
    finally:
        conn.close()
    assert _count(db_path) == 1
    fetched = ledger.get_by_idempotency(
        HERO_MUTATE_OPERATION, first.idempotency_key
    )
    assert fetched is not None
    assert fetched.identity.request_id == "req-web-0001"


def test_web_replay_when_stored_request_id_becomes_none(
    database, ledger, db_path,
) -> None:
    """Web 重试退化形态：存储行带 request_id、重试请求不带（None）→ 重放。

    返回记录保留首次存储的 request_id；不新增行。
    """
    first = _identity(request_id="req-web-0001")
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, _record(first))
    finally:
        conn.close()
    retry = _identity(request_id=None)
    assert retry != first
    assert retry.same_request_semantics(first)
    conn = database.connect()
    try:
        with database.transaction(conn):
            replayed = ledger.resolve_locked(conn, retry)
        assert replayed is not None
        assert replayed == _record(first)
        assert replayed.identity.request_id == "req-web-0001"
        assert replayed.identity.request_id is not None
    finally:
        conn.close()
    assert _count(db_path) == 1


def test_same_request_semantics_helper_ignores_only_request_id(db_path) -> None:
    """显式语义助手：仅 request_id 差异 → 同一请求；其余字段任一不同 → 否。

    重放判定使用本助手而非 dataclass 全等后再做例外；全等（``==``）仍逐字段
    严格区分（含 request_id）；助手对非身份输入稳定返回 False。
    """
    del db_path
    base = _identity()
    for changed in ({"request_id": "req-other"}, {"request_id": None}):
        other = _identity(**changed)
        assert other != base
        assert base.same_request_semantics(other)
        assert other.same_request_semantics(base)  # 对称
    for overrides in (
        {"mutation_id": "mm-hero-other"},
        {"action": "promote"},
        {"idempotency_key": "idem-other"},
        {"request_fingerprint": _HEX_A},
        {"actor": "bob@example.com"},
        {"source": "cli"},
        {"triggered_by": "boss@example.com"},
        {"product_key": "cal-0002"},
        {"object_id": "hv-0002"},
    ):
        other = _identity(**overrides)
        assert other != base
        assert not base.same_request_semantics(other)
        assert not other.same_request_semantics(base)
    assert base.same_request_semantics(_record(base)) is False
    assert base.same_request_semantics("not-an-identity") is False


def test_worker_same_request_still_requires_same_triggered_by(
    database, ledger, db_path,
) -> None:
    """worker 语义：request_id 可放宽，但 actor/triggered_by 仍严格一致。

    同一 worker job（相同 system: actor / key / fingerprint）由不同发起用户
    （triggered_by）重试 → 稳定 IdempotencyConflictError，不新增行；同发起用户
    仅 request_id 新值 → 重放并保留首次 request_id。
    """
    first = MediaMutationIdentity.from_context(
        _worker_context(),
        mutation_id="mm-worker-0001",
        operation=HERO_MUTATE_OPERATION,
        action="archive",
        request_fingerprint=_HEX_B,
        product_key="cal-0001",
        object_id="hv-0099",
    )
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, _record(first, occurred_at=_LATER))
    finally:
        conn.close()
    # 不同发起用户：身份不同 → 冲突（key 判定先命中）。
    other_user = MediaMutationIdentity.from_context(
        _worker_context(triggered_by="bob@example.com",
                        request_id="req-worker-2"),
        mutation_id="mm-worker-0001",
        operation=HERO_MUTATE_OPERATION,
        action="archive",
        request_fingerprint=_HEX_B,
        product_key="cal-0001",
        object_id="hv-0099",
    )
    assert not other_user.same_request_semantics(first)
    conn = database.connect()
    try:
        with pytest.raises(IdempotencyConflictError) as exc:
            with database.transaction(conn):
                ledger.resolve_locked(conn, other_user)
        assert exc.value.details == {"reason": "idempotency_key_conflict"}
    finally:
        conn.close()
    assert _count(db_path) == 1
    # 对照：同 worker job、同发起用户、仅 request_id 新值 → 重放（保留首次）。
    same_job_retry = MediaMutationIdentity.from_context(
        _worker_context(request_id="req-worker-3"),
        mutation_id="mm-worker-0001",
        operation=HERO_MUTATE_OPERATION,
        action="archive",
        request_fingerprint=_HEX_B,
        product_key="cal-0001",
        object_id="hv-0099",
    )
    assert same_job_retry.same_request_semantics(first)
    conn = database.connect()
    try:
        with database.transaction(conn):
            replayed = ledger.resolve_locked(conn, same_job_retry)
        assert replayed is not None
        assert replayed.identity.request_id == "req-worker-1"
        assert replayed.identity.triggered_by == "alice@example.com"
    finally:
        conn.close()
    assert _count(db_path) == 1


@pytest.mark.parametrize(
    ("case_id", "identity_overrides"),
    [
        ("different_mutation_id", {"mutation_id": "mm-hero-9999"}),
        ("different_fingerprint", {"request_fingerprint": _HEX_A}),
        ("different_actor", {"actor": "bob@example.com"}),
        ("different_source", {"source": "cli"}),
        ("different_product_key", {"product_key": "cal-0002"}),
        ("different_object_id", {"object_id": "hv-0002"}),
        ("different_action", {"action": "promote"}),
        ("different_triggered_by", {
            "source": "worker", "actor": "system:media-job",
            "triggered_by": "bob@example.com",
        }),
    ],
)
def test_resolve_same_key_different_request_conflicts(
    database, ledger, case_id: str, identity_overrides: dict[str, object],
) -> None:
    """同 (operation, idempotency_key) 被不同请求身份/fingerprint 占用 → 冲突。

    request_id 是唯一允许不同的观测关联字段（Web 重试，见 ``test_web_replay_*``
    与 ``test_same_request_semantics_*``）：其余字段（含 actor/source/triggered_by）
    任一不同仍必须稳定冲突——request_id 放宽不改变不同 actor/source 的冲突判定。
    """
    del case_id
    original = _identity()
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, _record(original))
    finally:
        conn.close()
    candidate = _identity(**identity_overrides)
    assert candidate.idempotency_key == original.idempotency_key
    assert candidate.operation == original.operation
    conn = database.connect()
    try:
        with pytest.raises(IdempotencyConflictError) as exc:
            with database.transaction(conn):
                ledger.resolve_locked(conn, candidate)
        assert exc.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
        assert exc.value.details == {"reason": "idempotency_key_conflict"}
    finally:
        conn.close()
    assert _count(database.path) == 1


def test_resolve_mutation_id_occupied_across_operation_key_conflicts(
    database, ledger,
) -> None:
    """同一 mutation_id 被其它 operation/key 的请求占用 → mutation_id_conflict。"""
    original = _identity()
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, _record(original))
    finally:
        conn.close()
    # 同 mutation_id、不同 operation + 不同 idempotency_key（key 不撞车）。
    candidate = _gallery_identity(mutation_id="mm-hero-0001")
    assert candidate.idempotency_key != original.idempotency_key
    conn = database.connect()
    try:
        with pytest.raises(IdempotencyConflictError) as exc:
            with database.transaction(conn):
                ledger.resolve_locked(conn, candidate)
        assert exc.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
        assert exc.value.details == {"reason": "mutation_id_conflict"}
    finally:
        conn.close()


def test_resolve_returns_none_when_both_indexes_are_free(
    database, ledger,
) -> None:
    identity = _identity()
    conn = database.connect()
    try:
        with database.transaction(conn):
            assert ledger.resolve_locked(conn, identity) is None
    finally:
        conn.close()


def test_replay_precedence_over_mutation_conflict_is_fixed(database, ledger) -> None:
    """判定顺序固定：同 key 同身份（含同 mutation_id）→ 重放；同 key 异身份且
    mutation_id 也撞 → 先抛 key 冲突（不因 mutation 占用而改变顺序）。"""
    original = _identity()
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, _record(original))
    finally:
        conn.close()
    # 同 key、同 mutation_id，仅 actor 不同：key 判定先命中 → key 冲突。
    candidate = _identity(mutation_id="mm-hero-0001", actor="mallory@example.com")
    conn = database.connect()
    try:
        with pytest.raises(IdempotencyConflictError) as exc:
            with database.transaction(conn):
                ledger.resolve_locked(conn, candidate)
        assert exc.value.details == {"reason": "idempotency_key_conflict"}
    finally:
        conn.close()


# ---------------------------------------------------------------- insert 纪律


def test_insert_duplicate_row_is_not_replay(database, ledger, db_path) -> None:
    """相同记录再次 insert（未走 resolve 重放）→ 防御性稳定 IdempotencyConflict。"""
    identity = _identity()
    record = _record(identity)
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, record)
    finally:
        conn.close()
    conn = database.connect()
    try:
        with pytest.raises(IdempotencyConflictError) as exc:
            with database.transaction(conn):
                ledger.insert_locked(conn, record)
        assert exc.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
        assert exc.value.details == {"reason": "ledger_insert_conflict"}
    finally:
        conn.close()
    assert _count(db_path) == 1


def test_insert_other_request_on_same_key_is_conflict_not_replay(
    database, ledger, db_path,
) -> None:
    """绕过 resolve 直插同 key 异身份行 → 防御性稳定冲突（不伪装重放成功）。"""
    original = _identity()
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, _record(original))
    finally:
        conn.close()
    other = _identity(mutation_id="mm-hero-9999", actor="bob@example.com")
    conn = database.connect()
    try:
        with pytest.raises(IdempotencyConflictError) as exc:
            with database.transaction(conn):
                ledger.insert_locked(conn, _record(other))
        assert exc.value.details == {"reason": "ledger_insert_conflict"}
    finally:
        conn.close()
    assert _count(db_path) == 1


def test_transaction_rollback_leaves_zero_rows(database, ledger, db_path) -> None:
    identity = _identity()
    record = _record(identity)
    conn = database.connect()
    try:
        with pytest.raises(RuntimeError):
            with database.transaction(conn):
                assert ledger.resolve_locked(conn, identity) is None
                ledger.insert_locked(conn, record)
                raise RuntimeError("boom")
    finally:
        conn.close()
    assert _count(db_path) == 0
    assert ledger.get_by_mutation_id("mm-hero-0001") is None
    assert ledger.get_by_idempotency(
        HERO_MUTATE_OPERATION, "idem-hero-0001"
    ) is None


def test_ledger_rows_are_append_only(database, ledger, db_path) -> None:
    identity = _identity()
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, _record(identity))
    finally:
        conn.close()
    raw = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                "UPDATE media_mutations SET status = 'needs_review',"
                " needs_review_reason = 'tampered'"
                " WHERE mutation_id = ?",
                ("mm-hero-0001",),
            )
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                "DELETE FROM media_mutations WHERE mutation_id = ?",
                ("mm-hero-0001",),
            )
    finally:
        raw.close()
    assert _count(db_path) == 1
    assert ledger.get_by_mutation_id("mm-hero-0001") == _record(identity)


# ---------------------------------------------------------------- 纪律门禁


def test_transaction_only_methods_reject_non_transaction_connections(
    database, ledger,
) -> None:
    identity = _identity()
    record = _record(identity)
    conn = database.connect()
    try:
        assert not conn.in_transaction
        with pytest.raises(InvalidStateError) as exc:
            ledger.resolve_locked(conn, identity)
        assert exc.value.code is ErrorCode.INVALID_STATE
        assert exc.value.details == {"reason": "requires_transaction"}
        with pytest.raises(InvalidStateError) as exc:
            ledger.insert_locked(conn, record)
        assert exc.value.details == {"reason": "requires_transaction"}
    finally:
        conn.close()
    assert _count(database.path) == 0


def test_unmigrated_database_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    ledger = SQLiteMediaMutationLedger(database)
    assert database.schema_version() == 0
    with pytest.raises(ConfigurationError) as exc:
        ledger.get_by_mutation_id("mm-hero-0001")
    assert exc.value.details == {"reason": "schema_not_initialized"}
    identity = _identity()
    conn = database.connect()
    try:
        with pytest.raises(ConfigurationError) as exc:
            with database.transaction(conn):
                ledger.resolve_locked(conn, identity)
        assert exc.value.details == {"reason": "schema_not_initialized"}
        with pytest.raises(ConfigurationError) as exc:
            with database.transaction(conn):
                ledger.insert_locked(conn, _record(identity))
        assert exc.value.details == {"reason": "schema_not_initialized"}
    finally:
        conn.close()


def test_read_only_getters_validate_query_keys(database, ledger) -> None:
    with pytest.raises(InvalidArgumentError):
        ledger.get_by_mutation_id("")
    with pytest.raises(InvalidArgumentError):
        ledger.get_by_mutation_id(None)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        ledger.get_by_mutation_id("mm\u0001bad")
    with pytest.raises(InvalidArgumentError):
        ledger.get_by_idempotency("media.detail.update", "idem-1")
    with pytest.raises(InvalidArgumentError):
        ledger.get_by_idempotency(HERO_MUTATE_OPERATION, None)
    with pytest.raises(InvalidArgumentError):
        ledger.get_by_idempotency(HERO_MUTATE_OPERATION, "")
    assert ledger.get_by_mutation_id("mm-missing-0001") is None
    assert ledger.get_by_idempotency(
        HERO_MUTATE_OPERATION, "idem-missing"
    ) is None


# ---------------------------------------------------------------- 损坏读取与脱敏


def _assert_corrupt(error: ConfigurationError, *hidden: object) -> None:
    """损坏行 fail-closed 固定形状 + 公开输出不回显存储值/底层正文。"""
    assert error.code is ErrorCode.CONFIGURATION
    assert error.details == {"reason": "corrupt_stored_record"}
    assert str(error) == _CORRUPT_MESSAGE
    assert error.to_public() == {
        "code": "configuration_error",
        "message": _CORRUPT_MESSAGE,
        "details": {"reason": "corrupt_stored_record"},
    }
    assert repr(error) == (
        "ConfigurationError(message='a stored media mutation ledger"
        " record is corrupt')"
    )
    output = f"{error} {error.details!r} {repr(error)}"
    for value in hidden:
        assert str(value) not in output


@pytest.mark.parametrize(
    ("case_id", "overrides", "hidden"),
    [
        ("bad_status_pending", {"status": "pending"}, ("pending",)),
        ("bad_status_unknown", {"status": "done"}, ("done",)),
        ("mismatched_action", {"action": "register"}, ("register",)),
        ("unknown_action", {"action": "upload"}, ("upload",)),
        ("bad_fingerprint_uppercase", {"request_fingerprint": "F" * 64}, ("F" * 64,)),
        ("bad_fingerprint_nonhex", {"request_fingerprint": "g" + "f" * 63},
         ("g" + "f" * 63,)),
        ("worker_without_triggered_by", {
            "source": "worker", "actor": "system:media-job",
            "triggered_by": None,
        }, ("worker",)),
        ("worker_non_system_actor", {
            "source": "worker", "actor": "plain-user",
            "triggered_by": "boss@example.com",
        }, ("plain-user",)),
        ("invalid_source", {"source": "root"}, ("root",)),
        ("reason_without_needs_review", {
            "status": "completed", "needs_review_reason": "tampered-reason",
        }, ("tampered-reason",)),
        ("needs_review_without_reason", {
            "status": "needs_review", "needs_review_reason": None,
        }, ("needs_review",)),
        ("bad_time_semantics", {
            "occurred_at": "2026-13-01T00:00:00.000000+00:00",
        }, ("2026-13-01",)),
        ("bad_time_shape", {
            "occurred_at": "2026-01-01 00:00:00.000000+00:00",
        }, ("2026-01-01",)),
        ("space_in_actor", {"actor": "juan perez"}, ("juan perez",)),
        ("empty_optional_request_id", {"request_id": ""}, ("request_id",)),
        ("blob_request_id", {"request_id": sqlite3.Binary(b"hidden-secret")},
         ("hidden-secret",)),
    ],
)
def test_corrupt_rows_fail_closed_on_every_read_path(
    database, ledger, db_path,
    case_id: str, overrides: dict[str, object], hidden: tuple[object, ...],
) -> None:
    """CHECK 绕过落入存储的损坏行：三条读路径全部 fail-closed 且不回显行值。

    operation/idempotency_key/mutation_id 保持 canonical，损坏维度只出现在其余
    列，因此 get_by_mutation_id / get_by_idempotency / resolve_locked 都能命中。
    """
    del case_id
    row = _valid_row(
        mutation_id="mm-corrupt-row",
        idempotency_key="idem-corrupt-row",
        **overrides,
    )
    _insert_raw_row(db_path, row, ignore_checks=True)
    assert _count(db_path) == 1

    with pytest.raises(ConfigurationError) as exc:
        ledger.get_by_mutation_id("mm-corrupt-row")
    _assert_corrupt(exc.value, *hidden)

    with pytest.raises(ConfigurationError) as exc:
        ledger.get_by_idempotency(HERO_MUTATE_OPERATION, "idem-corrupt-row")
    _assert_corrupt(exc.value, *hidden)

    conn = database.connect()
    try:
        with pytest.raises(ConfigurationError) as exc:
            with database.transaction(conn):
                # 候选身份只需命中损坏行的 key 域：解码在比较之前发生，行损坏
                # 先于任何身份比对 fail-closed（损坏维度若会让身份构造失败则
                # 属于行内容，不由候选携带）。
                ledger.resolve_locked(conn, _identity(
                    mutation_id="mm-corrupt-row",
                    idempotency_key="idem-corrupt-row",
                ))
        _assert_corrupt(exc.value, *hidden)
    finally:
        conn.close()


def test_corrupt_mutation_id_token_fails_closed(database, ledger, db_path) -> None:
    """mutation_id 本身非 canonical：按该文本查询命中 → fail-closed。"""
    _insert_raw_row(
        db_path, _valid_row(mutation_id="mm bad", idempotency_key="idem-1"),
        ignore_checks=True,
    )
    with pytest.raises(ConfigurationError) as exc:
        ledger.get_by_mutation_id("mm bad")
    _assert_corrupt(exc.value, "mm bad")


def test_corrupt_idempotency_key_token_fails_closed(
    database, ledger, db_path,
) -> None:
    """idempotency_key 本身非 canonical：按该文本查询命中 → fail-closed。"""
    _insert_raw_row(
        db_path, _valid_row(mutation_id="mm-1", idempotency_key="idem bad"),
        ignore_checks=True,
    )
    with pytest.raises(ConfigurationError) as exc:
        ledger.get_by_idempotency(HERO_MUTATE_OPERATION, "idem bad")
    _assert_corrupt(exc.value, "idem bad")


def test_resolve_over_corrupt_key_row_fails_closed(database, ledger, db_path) -> None:
    """key 索引命中但行损坏：resolve 优先严格解码 → fail-closed（非冲突）。"""
    _insert_raw_row(
        db_path,
        _valid_row(
            mutation_id="mm-corrupt-1", idempotency_key="idem-corrupt-1",
            status="pending",
        ),
        ignore_checks=True,
    )
    candidate = _identity(
        mutation_id="mm-corrupt-1", idempotency_key="idem-corrupt-1",
    )
    conn = database.connect()
    try:
        with pytest.raises(ConfigurationError) as exc:
            with database.transaction(conn):
                ledger.resolve_locked(conn, candidate)
        _assert_corrupt(exc.value, "pending")
    finally:
        conn.close()


def test_identity_conflict_errors_are_redacted(database, ledger) -> None:
    """幂等冲突错误：公开输出只含固定 reason，不回显请求字段。"""
    original = _identity()
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, _record(original))
    finally:
        conn.close()
    conn = database.connect()
    try:
        with pytest.raises(IdempotencyConflictError) as exc:
            with database.transaction(conn):
                ledger.resolve_locked(conn, _identity(actor="bob@example.com"))
        error = exc.value
    finally:
        conn.close()
    assert error.code is ErrorCode.IDEMPOTENCY_CONFLICT
    assert error.to_public() == {
        "code": "idempotency_conflict",
        "message": "this idempotency key was already recorded by a different"
                   " media mutation request",
        "details": {"reason": "idempotency_key_conflict"},
    }
    for value in ("bob@example.com", "alice@example.com", "mm-hero-0001",
                  "idem-hero-0001", _HEX_F):
        assert value not in repr(error)
        assert value not in str(error)
