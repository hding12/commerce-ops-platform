"""SQLiteHeroMutationSubmitter（S4-02F4A，migration 10 之上）测试。

覆盖（真实 tmp_path SQLite + 显式迁移 + 合成 Hero 数据；确定性小规模正反例，
无 fuzz、无线程竞态）：

- 运行合同：``HeroMutationSubmitter`` runtime Protocol conform；提交器 repr 恒
  ``<redacted>``（不回显路径/依赖/请求值）；构造拒绝错误依赖类型。
- Audit event_id 派生：固定 purpose + mutation_id 的 UTF-8 SHA-256（小写 64
  hex），重算稳定且**不直接拼接**动态 ID；独立函数与提交器内派生一致。
- ``resolve_replay``：严格 DTO 校验（非 ReplayRequest 稳定拒绝）；独立 BEGIN
  IMMEDIATE 内恰一次 ``resolve_locked``；未命中返回 None 且零 clock / 零
  ledger/Hero/Audit 写入；命中返回 ``replayed=True`` 终态结果（保留原状态与
  身份、首次 request_id 不覆盖）；request_id 改变仍重放；连接关闭。
- ``execute`` 首次提交（八动作正确 locked 分支 + 三类记录同事务原子可见）：
  CREATE_DRAFT / CLONE_DRAFT（``create_draft_locked`` 且
  ``source_hero_mutation_id=mutation_id``）、RENAME / SET_BINDING /
  REMOVE_BINDING / PROMOTE / ARCHIVE（``save_locked``）、DELETE_DRAFT
  （``delete_draft_locked``）；先插 ledger（create/clone 来源 FK 前提）；
  clock 仅 miss 后恰一次；occurred_at 规范化 UTC；首次只产生 COMPLETED。
- execute 内重放：相同请求 / 新 request_id → 直接返回原终态，clock/Hero/Audit/
  insert 全零调用、零追加行；promote 后版本已 READY、delete 后版本已消失仍可
  重放（不重跑 CAS）；账本已有 NEEDS_REVIEW 记录忠实投影（不发明、不改写）。
- 冲突：同 (operation, idempotency_key) 但 actor / fingerprint 不同 →
  稳定 ``IdempotencyConflictError``；mutation_id 被占用 → 稳定冲突；CAS 旧快照
  冲突（``ConflictError``）整体回滚零半状态，修正快照同 key 重试成功；重复版本
  ID / 重复名称冲突整体回滚。
- 各写阶段故障整体回滚：clock 抛错 / 返回 naive / 非 datetime、ledger insert、
  Hero locked 写、Audit append 各自失败 → 事务整体回滚零 ledger/Hero/Audit 半
  状态；sqlite3/clock 故障映射为固定 ConfigurationError（不回显 SQL/路径/ID/
  actor/名称/SHA/底层正文）；稳定业务/CAS 错误原样透传不包装。
- Audit：event_id 稳定派生；身份（actor/source/request_id/triggered_by）全部
  派生自 ExecutionContext（含 worker）；action = ``media.hero.<action>``；
  object_type = ``hero.version``；object_id = hero_version_id；occurred_at 与
  ledger 相同；change_summary 只含 action/status 机器事实（不含名称/SHA/绑定/
  路径/请求体/凭证）；result = success。
- 连接纪律：execute / resolve_replay 成功、重放、冲突与故障路径全部关闭连接。

本文件只用 tmp_path SQLite 与合成数据；不读取或写入任何正式 data root /
workspace / state / secrets / 日志 / 媒体文件。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import sqlite3

import pytest

from commerce_ops.application.audit import AuditResult
from commerce_ops.application.contracts import (
    ConfigurationError,
    ConflictError,
    ErrorCode,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    MutationStatus,
    Source,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.media.hero_service import (
    HERO_MUTATION_OPERATION,
    HeroMutationAction,
    HeroMutationRequest,
    HeroMutationReplayRequest,
    HeroMutationSubmitter,
    HeroSubmitResult,
)
from commerce_ops.application.product.hero import HeroVersionBinding
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteHeroVersionRepository,
)
from commerce_ops.infrastructure.sqlite.hero_mutation_submitter import (
    HERO_AUDIT_PURPOSE,
    SQLiteHeroMutationSubmitter,
    derive_hero_audit_event_id,
)
from commerce_ops.infrastructure.sqlite.media_mutation_ledger import (
    HERO_MUTATE_OPERATION,
    MediaMutationIdentity,
    MediaMutationRecord,
    SQLiteMediaMutationLedger,
)

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)
T1 = T0 + dt.timedelta(seconds=1)
T2 = T0 + dt.timedelta(seconds=2)
T3 = T0 + dt.timedelta(seconds=3)

PRODUCT_KEY = "cal-0001"
FP_A = "a" * 64
FP_B = "b" * 64
FP_C = "c" * 64

#: 构造器辅助（用于审计派生重算）。
_PURPOSE = HERO_AUDIT_PURPOSE

_CLOCK_FAILED_MESSAGE = "the hero mutation clock failed"
_CLOCK_TYPE_MESSAGE = "the hero mutation clock must return a datetime"
_CLOCK_NAIVE_MESSAGE = \
    "the hero mutation clock must return a timezone-aware datetime"
_STORAGE_MESSAGE = "hero mutation submitter storage is not available"

_TABLES = ("media_mutations", "hero_versions",
           "hero_version_bindings", "audit_events")


# ---------------------------------------------------------------- 构造器辅助


def _sha(tag: int) -> str:
    """唯一小写 sha256（tag 0..255 → 'XY' + '0'*62）。"""
    assert 0 <= tag <= 255
    return f"{tag:02x}" + "0" * 62


def _binding(variant_id: str, tag: int = 1) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=_sha(tag))


def _context(
    *,
    actor: str = "alice",
    key: str = "idem-1",
    request_id: str = "req-1",
    source: Source = Source.WEB,
    triggered_by: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        request_id=request_id,
        idempotency_key=key,
        triggered_by=triggered_by,
    )


def _draft(
    *,
    hero_version_id: str = "hv-1",
    product_key: str = PRODUCT_KEY,
    version_name: str = "alpha",
    created_by: str = "alice",
    created_at: dt.datetime = T0,
    bindings: tuple[HeroVersionBinding, ...] = (),
    updated_at: dt.datetime | None = None,
) -> HeroVersion:
    return HeroVersion(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        created_by=created_by,
        created_at=created_at,
        status=HeroVersionStatus.DRAFT,
        bindings=bindings,
        updated_at=updated_at,
    )


def _create_request(
    *,
    mutation_id: str,
    context: ExecutionContext,
    current: HeroVersion,
    fingerprint: str = FP_A,
    action: HeroMutationAction = HeroMutationAction.CREATE_DRAFT,
    source_version_id: str | None = None,
) -> HeroMutationRequest:
    return HeroMutationRequest(
        mutation_id=mutation_id,
        operation=HERO_MUTATION_OPERATION,
        action=action,
        context=context,
        previous=None,
        current=current,
        source_version_id=source_version_id,
        request_fingerprint=fingerprint,
    )


def _save_request(
    *,
    mutation_id: str,
    context: ExecutionContext,
    previous: HeroVersion,
    current: HeroVersion,
    action: HeroMutationAction,
    fingerprint: str = FP_A,
) -> HeroMutationRequest:
    return HeroMutationRequest(
        mutation_id=mutation_id,
        operation=HERO_MUTATION_OPERATION,
        action=action,
        context=context,
        previous=previous,
        current=current,
        source_version_id=None,
        request_fingerprint=fingerprint,
    )


def _delete_request(
    *,
    mutation_id: str,
    context: ExecutionContext,
    previous: HeroVersion,
    fingerprint: str = FP_A,
) -> HeroMutationRequest:
    return HeroMutationRequest(
        mutation_id=mutation_id,
        operation=HERO_MUTATION_OPERATION,
        action=HeroMutationAction.DELETE_DRAFT,
        context=context,
        previous=previous,
        current=None,
        source_version_id=None,
        request_fingerprint=fingerprint,
    )


def _probe(
    *,
    mutation_id: str,
    context: ExecutionContext,
    action: HeroMutationAction,
    hero_version_id: str,
    product_key: str = PRODUCT_KEY,
    fingerprint: str = FP_A,
) -> HeroMutationReplayRequest:
    return HeroMutationReplayRequest(
        mutation_id=mutation_id,
        operation=HERO_MUTATION_OPERATION,
        action=action,
        context=context,
        product_key=product_key,
        hero_version_id=hero_version_id,
        request_fingerprint=fingerprint,
    )


def _expected_identity(
    *,
    mutation_id: str,
    action: str,
    context: ExecutionContext,
    fingerprint: str,
    product_key: str = PRODUCT_KEY,
    hero_version_id: str = "hv-1",
) -> MediaMutationIdentity:
    """与提交器内部派生一致的独立期望身份（用于读回断言）。"""
    return MediaMutationIdentity.from_context(
        context,
        mutation_id=mutation_id,
        operation=HERO_MUTATE_OPERATION,
        action=action,
        request_fingerprint=fingerprint,
        product_key=product_key,
        object_id=hero_version_id,
    )


class _ClockRecorder:
    """显式 clock：按序返回给定 aware 时间并记录调用次数。

    ``calls`` 记录每次调用；超过给定序列长度后抛 ``AssertionError``（防意外
    多次读取掩盖测试意图），测试亦可注入一次性错误 factory。
    """

    def __init__(self, *values: object) -> None:
        self._values = list(values)
        self.calls: list[dt.datetime | Exception] = []

    def __call__(self) -> dt.datetime:
        if len(self.calls) >= len(self._values):
            raise AssertionError("clock called more times than expected")
        value = self._values[len(self.calls)]
        self.calls.append(value)  # type: ignore[arg-type]
        if isinstance(value, Exception):
            raise value
        return value  # type: ignore[return-value]


def _submitter(
    database: SQLiteDatabase,
    ledger: SQLiteMediaMutationLedger,
    hero: SQLiteHeroVersionRepository,
    audit: SQLiteAuditEventRepository,
    clock: _ClockRecorder,
) -> SQLiteHeroMutationSubmitter:
    return SQLiteHeroMutationSubmitter(
        database=database, ledger=ledger, hero=hero, audit=audit, clock=clock,
    )


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "hero-submitter.db")


@pytest.fixture
def database(db_path) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


@pytest.fixture
def ledger(database) -> SQLiteMediaMutationLedger:
    return SQLiteMediaMutationLedger(database)


@pytest.fixture
def hero(database) -> SQLiteHeroVersionRepository:
    return SQLiteHeroVersionRepository(database)


@pytest.fixture
def audit(database) -> SQLiteAuditEventRepository:
    return SQLiteAuditEventRepository(database)


# ---------------------------------------------------------------- 原始 SQL 辅助


def _counts(db_path: str) -> dict[str, int]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            table: int(conn.execute(
                f"SELECT count(*) FROM {table}").fetchone()[0])
            for table in _TABLES
        }
    finally:
        conn.close()


def _spy_connect(database: SQLiteDatabase) -> list[sqlite3.Connection]:
    """把 ``database.connect`` 换成记录连接实例的 spy；返回被跟踪连接列表。"""
    original = database.connect
    tracked: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        conn = original()
        tracked.append(conn)
        return conn

    database.connect = connect
    return tracked


def _assert_all_closed(connections: list[sqlite3.Connection]) -> None:
    assert connections, "no connections were tracked"
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


# ---------------------------------------------------------------- 运行合同


def test_runtime_protocol_conformance(
    database, ledger, hero, audit,
) -> None:
    """SQLiteHeroMutationSubmitter 结构 conform HeroMutationSubmitter Protocol。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    assert isinstance(submitter, HeroMutationSubmitter)
    import inspect

    signature = inspect.signature(SQLiteHeroMutationSubmitter.execute)
    assert list(signature.parameters) == ["self", "request"]
    resolve = inspect.signature(SQLiteHeroMutationSubmitter.resolve_replay)
    assert list(resolve.parameters) == ["self", "probe"]


def test_constructor_rejects_wrong_dependency_types(
    database, ledger, hero, audit,
) -> None:
    """构造注入类型违约：稳定 TypeError（编程错误，不含动态值）。"""
    with pytest.raises(TypeError):
        SQLiteHeroMutationSubmitter(
            database=object(), ledger=ledger, hero=hero, audit=audit,
            clock=lambda: T0,
        )
    with pytest.raises(TypeError):
        SQLiteHeroMutationSubmitter(
            database=database, ledger=object(), hero=hero, audit=audit,
            clock=lambda: T0,
        )
    with pytest.raises(TypeError):
        SQLiteHeroMutationSubmitter(
            database=database, ledger=ledger, hero=object(), audit=audit,
            clock=lambda: T0,
        )
    with pytest.raises(TypeError):
        SQLiteHeroMutationSubmitter(
            database=database, ledger=ledger, hero=hero, audit=object(),
            clock=lambda: T0,
        )
    with pytest.raises(TypeError):
        SQLiteHeroMutationSubmitter(
            database=database, ledger=ledger, hero=hero, audit=audit,
            clock=None,
        )


def test_submitter_repr_redacted(
    database, ledger, hero, audit,
) -> None:
    """提交器 repr 恒为静态脱敏标记，不泄漏数据库路径/依赖值。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    rendered = repr(submitter)
    assert "SQLiteHeroMutationSubmitter(<redacted>)" == rendered
    assert database.path not in rendered


def test_derive_event_id_stable_sha256_not_concatenation(db_path) -> None:
    """Audit event_id：固定 purpose + mutation_id 的 UTF-8 SHA-256 稳定派生。"""
    del db_path
    mutation_id = "m-hero-0001"
    expected = hashlib.sha256(
        f"{_PURPOSE}:{mutation_id}".encode("utf-8")).hexdigest()
    assert derive_hero_audit_event_id(mutation_id) == expected
    assert len(expected) == 64
    # 不直接拼接动态 ID：event_id 不是 purpose+mutation_id 的可见拼接。
    assert expected != f"{_PURPOSE}:{mutation_id}"
    assert mutation_id not in expected
    # 同 mutation_id 稳定；不同 mutation_id 不同。
    assert derive_hero_audit_event_id(mutation_id) == expected
    assert derive_hero_audit_event_id("m-hero-0002") != expected


def test_execute_and_resolve_validate_dto_types(
    database, ledger, hero, audit,
) -> None:
    """DTO 类型违约：probe/request 交叉与空值稳定拒绝（零写入）。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    context = _context()
    request = _create_request(
        mutation_id="m-x1", context=context, current=_draft(),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        submitter.execute(request=None)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "request", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        submitter.execute(object())  # type: ignore[arg-type]
    # probe 传给 execute / request 传给 resolve_replay 都拒绝。
    with pytest.raises(InvalidArgumentError) as exc:
        submitter.execute(_probe(
            mutation_id="m-x1", context=context,
            action=HeroMutationAction.CREATE_DRAFT, hero_version_id="hv-1",
        ))  # type: ignore[arg-type]
    assert exc.value.details == {"field": "request", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError) as exc:
        submitter.resolve_replay(request)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "probe", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        submitter.resolve_replay(object())  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        submitter.resolve_replay(None)  # type: ignore[arg-type]
    # 类型违约发生在任何 SQL/连接之前：零写入、零 clock。
    assert _counts(database.path) == {
        "media_mutations": 0, "hero_versions": 0,
        "hero_version_bindings": 0, "audit_events": 0,
    }
    assert clock.calls == []


# ---------------------------------------------------------------- resolve_replay


def test_resolve_replay_miss_returns_none_zero_clock_zero_writes(
    database, ledger, hero, audit,
) -> None:
    """未命中：返回 None；零 clock；零 ledger/Hero/Audit 写入。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    probe = _probe(
        mutation_id="m-miss", context=_context(),
        action=HeroMutationAction.CREATE_DRAFT, hero_version_id="hv-miss",
    )
    result = submitter.resolve_replay(probe)
    assert result is None
    assert clock.calls == []
    assert _counts(database.path) == {
        "media_mutations": 0, "hero_versions": 0,
        "hero_version_bindings": 0, "audit_events": 0,
    }


def test_resolve_replay_hit_returns_terminal_result(
    database, ledger, hero, audit,
) -> None:
    """命中：返回 replayed=True 终态结果，保留原状态/身份/首次 request_id。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    context = _context(request_id="req-first")
    request = _create_request(
        mutation_id="m-create", context=context,
        current=_draft(hero_version_id="hv-1", bindings=(_binding("v-1"),)),
    )
    first = submitter.execute(request)
    assert first.replayed is False
    assert first.status is MutationStatus.COMPLETED

    times_calls = list(clock.calls)
    probe = _probe(
        mutation_id="m-create", context=context,
        action=HeroMutationAction.CREATE_DRAFT, hero_version_id="hv-1",
    )
    resolved = submitter.resolve_replay(probe)
    assert isinstance(resolved, HeroSubmitResult)
    assert resolved.replayed is True
    assert resolved.status is MutationStatus.COMPLETED
    assert resolved.mutation_id == "m-create"
    assert resolved.product_key == PRODUCT_KEY
    assert resolved.hero_version_id == "hv-1"
    # 命中路径零 clock 读取（与首次提交无关）。
    assert clock.calls == times_calls
    stored = ledger.get_by_mutation_id("m-create")
    assert stored is not None and stored.identity.request_id == "req-first"
    assert _counts(database.path)["audit_events"] == 1


def test_resolve_replay_hit_with_new_request_id(
    database, ledger, hero, audit,
) -> None:
    """request_id 变化（Web 重试新生成）不阻断预检命中重放。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-c1", context=_context(request_id="req-A"),
        current=_draft(),
    ))
    probe = _probe(
        mutation_id="m-c1", context=_context(request_id="req-B"),
        action=HeroMutationAction.CREATE_DRAFT, hero_version_id="hv-1",
    )
    resolved = submitter.resolve_replay(probe)
    assert resolved is not None and resolved.replayed is True
    assert clock.calls == [T0]  # 只有首次提交读了一次 clock
    # 首次 request_id 保留、不追加行。
    stored = ledger.get_by_mutation_id("m-c1")
    assert stored is not None and stored.identity.request_id == "req-A"
    assert ledger.get_by_idempotency(HERO_MUTATE_OPERATION,
                                     "idem-1") == stored
    assert _counts(database.path)["media_mutations"] == 1


# ---------------------------------------------------------------- execute 首提


def test_execute_create_draft_first_commit_atomic(
    database, ledger, hero, audit,
) -> None:
    """CREATE_DRAFT 首次提交：三类记录同事务原子可见；clock 恰一次。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    context = _context()
    bindings = (_binding("v-1", 1), _binding("v-2", 2))
    created = _draft(hero_version_id="hv-c1", version_name="beta",
                     bindings=bindings)
    request = _create_request(
        mutation_id="m-c1", context=context, current=created,
        fingerprint=FP_A,
    )
    result = submitter.execute(request)
    assert isinstance(result, HeroSubmitResult)
    assert result.replayed is False
    assert result.status is MutationStatus.COMPLETED
    assert result.mutation_id == "m-c1"
    assert result.product_key == PRODUCT_KEY
    assert result.hero_version_id == "hv-c1"
    # clock 恰一次并规范化 UTC（时间为 UTC aware，直接可比较）。
    assert clock.calls == [T0]

    counts = _counts(database.path)
    assert counts == {
        "media_mutations": 1, "hero_versions": 1,
        "hero_version_bindings": 2, "audit_events": 1,
    }
    # ledger 记录：COMPLETED、occurred_at = 首次时钟、身份完整。
    stored = ledger.get_by_mutation_id("m-c1")
    assert stored is not None
    assert stored.status is MutationStatus.COMPLETED
    assert stored.occurred_at == T0
    assert stored.identity == _expected_identity(
        mutation_id="m-c1", action="create_draft", context=context,
        fingerprint=FP_A, hero_version_id="hv-c1",
    )
    # Hero 行可读（来源 provenance 满足），快照与请求一致。
    loaded = hero.get("hv-c1")
    assert loaded is not None
    assert loaded == created
    assert loaded.status is HeroVersionStatus.DRAFT
    assert loaded.version_name == "beta"
    assert loaded.bindings == bindings
    # Audit：稳定派生 event_id、身份字段、action/object_type、时间与摘要。
    event = audit.get(derive_hero_audit_event_id("m-c1"))
    assert event is not None
    assert event.event_id == derive_hero_audit_event_id("m-c1")
    assert event.actor == "alice"
    assert event.source is Source.WEB
    assert event.request_id == "req-1"
    assert event.triggered_by is None
    assert event.action == "media.hero.create_draft"
    assert event.object_type == "hero.version"
    assert event.object_id == "hv-c1"
    assert event.result is AuditResult.SUCCESS
    assert event.occurred_at == T0 == stored.occurred_at
    assert event.change_summary == {
        "action": "media.hero.create_draft", "status": "completed",
    }


def test_execute_clone_draft_source_fk_and_provenance(
    database, ledger, hero, audit,
) -> None:
    """CLONE_DRAFT：先插 ledger（来源 FK），create_draft_locked 成功落行。"""
    clock = _ClockRecorder(T0, T1, T2)
    submitter = _submitter(database, ledger, hero, audit, clock)
    # 1) 建来源 READY（create + promote）。
    bindings = (_binding("v-1", 3),)
    submitter.execute(_create_request(
        mutation_id="m-src", context=_context(key="idem-src"),
        current=_draft(hero_version_id="hv-src", version_name="src",
                       bindings=bindings),
    ))
    snap = hero.get("hv-src")
    assert snap is not None
    promoted = snap.promote(active_variant_ids=["v-1"], at=T1)
    submitter.execute(_save_request(
        mutation_id="m-promote", context=_context(key="idem-promote"),
        previous=snap, current=promoted, action=HeroMutationAction.PROMOTE,
        fingerprint=FP_B,
    ))
    assert hero.get("hv-src").status is HeroVersionStatus.READY

    # 2) CLONE_DRAFT 提交。
    source_ready = hero.get("hv-src")
    assert source_ready is not None
    cloned = source_ready.clone(
        new_hero_version_id="hv-clone", new_version_name="clone-01",
        new_created_by="bob", new_created_at=T2,
    )
    context = _context(key="idem-clone", actor="bob")
    result = submitter.execute(_create_request(
        mutation_id="m-clone", context=context, current=cloned,
        action=HeroMutationAction.CLONE_DRAFT,
        source_version_id="hv-src", fingerprint=FP_C,
    ))
    assert result.replayed is False
    assert result.hero_version_id == "hv-clone"
    clone = hero.get("hv-clone")
    assert clone is not None
    assert clone.status is HeroVersionStatus.DRAFT
    assert clone.version_name == "clone-01"
    assert clone.bindings == bindings
    assert clone.created_by == "bob"
    # 来源台账 = 本 clone mutation 的 completed clone_draft 行（provenance）。
    clone_src = ledger.get_by_mutation_id("m-clone")
    assert clone_src is not None
    assert clone_src.status is MutationStatus.COMPLETED
    assert clone_src.identity.action == "clone_draft"
    assert clone_src.identity.product_key == PRODUCT_KEY
    assert clone_src.identity.object_id == "hv-clone"
    event = audit.get(derive_hero_audit_event_id("m-clone"))
    assert event is not None and event.action == "media.hero.clone_draft"


def test_execute_rename_save_branch(database, ledger, hero, audit) -> None:
    """RENAME_DRAFT 走 save_locked：名称/updated_at 更新，三条记录一致。"""
    clock = _ClockRecorder(T0, T1)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-r0", context=_context(key="idem-r0"),
        current=_draft(hero_version_id="hv-r", version_name="old-name"),
    ))
    snap = hero.get("hv-r")
    assert snap is not None
    renamed = snap.rename("new-name", at=T1)
    result = submitter.execute(_save_request(
        mutation_id="m-r1", context=_context(key="idem-r1"),
        previous=snap, current=renamed, action=HeroMutationAction.RENAME_DRAFT,
    ))
    assert result.replayed is False
    assert result.status is MutationStatus.COMPLETED
    loaded = hero.get("hv-r")
    assert loaded is not None and loaded.version_name == "new-name"
    assert loaded.updated_at == T1
    stored = ledger.get_by_mutation_id("m-r1")
    assert stored is not None and stored.status is MutationStatus.COMPLETED
    assert stored.identity.action == "rename_draft"
    assert stored.occurred_at == T1
    event = audit.get(derive_hero_audit_event_id("m-r1"))
    assert event is not None
    assert event.action == "media.hero.rename_draft"
    assert event.occurred_at == T1


def test_execute_set_and_remove_binding_save_branches(
    database, ledger, hero, audit,
) -> None:
    """SET_BINDING / REMOVE_BINDING 走 save_locked：绑定整体替换原子。"""
    clock = _ClockRecorder(T0, T1, T2)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-s0", context=_context(key="idem-s0"),
        current=_draft(hero_version_id="hv-b", bindings=(_binding("v-1", 1),)),
    ))
    snap = hero.get("hv-b")
    assert snap is not None
    bound = snap.set_binding(_binding("v-1", 4), at=T1)
    assert bound.bindings == (_binding("v-1", 4),)
    submitter.execute(_save_request(
        mutation_id="m-s1", context=_context(key="idem-s1"),
        previous=snap, current=bound, action=HeroMutationAction.SET_BINDING,
    ))
    loaded = hero.get("hv-b")
    assert loaded is not None and loaded.bindings == (_binding("v-1", 4),)
    assert ledger.get_by_mutation_id("m-s1").identity.action == "set_binding"

    snap2 = hero.get("hv-b")
    assert snap2 is not None
    unbound = snap2.remove_binding("v-1", at=T2)
    assert unbound.bindings == ()
    submitter.execute(_save_request(
        mutation_id="m-s2", context=_context(key="idem-s2"),
        previous=snap2, current=unbound,
        action=HeroMutationAction.REMOVE_BINDING,
    ))
    loaded2 = hero.get("hv-b")
    assert loaded2 is not None and loaded2.bindings == ()
    event = audit.get(derive_hero_audit_event_id("m-s2"))
    assert event is not None and event.action == "media.hero.remove_binding"
    assert _counts(database.path)["media_mutations"] == 3


def test_execute_promote_and_archive_save_branches(
    database, ledger, hero, audit,
) -> None:
    """PROMOTE / ARCHIVE 走 save_locked：状态机单向推进。"""
    clock = _ClockRecorder(T0, T1, T2)
    submitter = _submitter(database, ledger, hero, audit, clock)
    bindings = (_binding("v-1", 1), _binding("v-2", 2))
    submitter.execute(_create_request(
        mutation_id="m-p0", context=_context(key="idem-p0"),
        current=_draft(hero_version_id="hv-p", bindings=bindings),
    ))
    draft_snap = hero.get("hv-p")
    assert draft_snap is not None
    ready = draft_snap.promote(active_variant_ids=["v-1", "v-2"], at=T1)
    result = submitter.execute(_save_request(
        mutation_id="m-p1", context=_context(key="idem-p1"),
        previous=draft_snap, current=ready, action=HeroMutationAction.PROMOTE,
        fingerprint=FP_B,
    ))
    assert result.replayed is False
    assert hero.get("hv-p").status is HeroVersionStatus.READY
    assert ledger.get_by_mutation_id("m-p1").identity.action == "promote"

    ready_snap = hero.get("hv-p")
    assert ready_snap is not None
    archived = ready_snap.archive(at=T2)
    result2 = submitter.execute(_save_request(
        mutation_id="m-p2", context=_context(key="idem-p2"),
        previous=ready_snap, current=archived,
        action=HeroMutationAction.ARCHIVE, fingerprint=FP_C,
    ))
    assert result2.replayed is False
    loaded = hero.get("hv-p")
    assert loaded is not None and loaded.status is HeroVersionStatus.ARCHIVED
    assert loaded.bindings == bindings  # 归档不删除绑定
    event = audit.get(derive_hero_audit_event_id("m-p2"))
    assert event is not None and event.action == "media.hero.archive"
    assert event.change_summary == {
        "action": "media.hero.archive", "status": "completed",
    }


def test_execute_delete_draft_cas_branch(database, ledger, hero, audit) -> None:
    """DELETE_DRAFT 走 delete_draft_locked：绑定行与版本行一起消失。"""
    clock = _ClockRecorder(T0, T1)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-d0", context=_context(key="idem-d0"),
        current=_draft(hero_version_id="hv-d",
                       bindings=(_binding("v-1", 1),)),
    ))
    snap = hero.get("hv-d")
    assert snap is not None
    result = submitter.execute(_delete_request(
        mutation_id="m-d1", context=_context(key="idem-d1"), previous=snap,
    ))
    assert result.replayed is False
    assert result.status is MutationStatus.COMPLETED
    assert hero.get("hv-d") is None
    stored = ledger.get_by_mutation_id("m-d1")
    assert stored is not None and stored.identity.action == "delete_draft"
    assert stored.occurred_at == T1
    assert clock.calls == [T0, T1]
    counts = _counts(database.path)
    assert counts["hero_versions"] == 0
    assert counts["hero_version_bindings"] == 0
    assert counts["media_mutations"] == 2
    assert counts["audit_events"] == 2
    event = audit.get(derive_hero_audit_event_id("m-d1"))
    assert event is not None and event.action == "media.hero.delete_draft"


def test_execute_worker_first_commit_and_audit_identity(
    database, ledger, hero, audit,
) -> None:
    """worker 来源：ledger/Audit 身份与 triggered_by 全部来自 context。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    context = _context(actor="system:hero-job", key="idem-w1",
                       request_id="req-w1", source=Source.WORKER,
                       triggered_by="alice")
    result = submitter.execute(_create_request(
        mutation_id="m-w1", context=context,
        current=_draft(hero_version_id="hv-w"),
    ))
    assert result.replayed is False
    stored = ledger.get_by_mutation_id("m-w1")
    assert stored is not None
    assert stored.identity.actor == "system:hero-job"
    assert stored.identity.source == "worker"
    assert stored.identity.triggered_by == "alice"
    event = audit.get(derive_hero_audit_event_id("m-w1"))
    assert event is not None
    assert event.actor == "system:hero-job"
    assert event.source is Source.WORKER
    assert event.triggered_by == "alice"
    # worker 重放仍命中。
    resolved = submitter.resolve_replay(_probe(
        mutation_id="m-w1", context=context,
        action=HeroMutationAction.CREATE_DRAFT, hero_version_id="hv-w",
    ))
    assert resolved is not None and resolved.replayed is True
    assert clock.calls == [T0]


# ---------------------------------------------------------------- execute 重放


def test_execute_replay_same_request_zero_side_effects(
    database, ledger, hero, audit,
) -> None:
    """execute 相同请求第二次：重放命中，clock/Hero/Audit/insert 全零调用。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    request = _create_request(
        mutation_id="m-e1", context=_context(),
        current=_draft(hero_version_id="hv-e1", bindings=(_binding("v-1",),)),
    )
    first = submitter.execute(request)
    assert first.replayed is False
    before = _counts(database.path)

    result = submitter.execute(request)
    assert isinstance(result, HeroSubmitResult)
    assert result.replayed is True
    assert result.status is MutationStatus.COMPLETED
    assert result.mutation_id == "m-e1"
    assert result.hero_version_id == "hv-e1"
    # clock 只被首次提交读取一次，重放零读取。
    assert clock.calls == [T0]
    # 零追加：ledger / hero / audit 行数与首次提交后完全一致。
    assert _counts(database.path) == before
    assert hero.get("hv-e1") is not None
    stored = ledger.get_by_mutation_id("m-e1")
    assert stored is not None and stored.identity.request_id == "req-1"


def test_execute_replay_with_new_request_id(database, ledger, hero, audit) -> None:
    """execute 重放容忍 Web 重试的新 request_id（首次 request_id 保留）。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    request_a = _create_request(
        mutation_id="m-e2", context=_context(request_id="req-A"),
        current=_draft(hero_version_id="hv-e2"),
    )
    assert submitter.execute(request_a).replayed is False
    request_b = _create_request(
        mutation_id="m-e2", context=_context(request_id="req-B"),
        current=_draft(hero_version_id="hv-e2"),
    )
    result = submitter.execute(request_b)
    assert result.replayed is True
    assert clock.calls == [T0]
    stored = ledger.get_by_mutation_id("m-e2")
    assert stored is not None and stored.identity.request_id == "req-A"
    assert _counts(database.path)["media_mutations"] == 1
    assert _counts(database.path)["audit_events"] == 1


def test_execute_replay_after_promote_state_changed(
    database, ledger, hero, audit,
) -> None:
    """版本已 READY 后：同一 promote 请求的预检与 execute 都重放（不重跑 CAS）。"""
    clock = _ClockRecorder(T0, T1)
    submitter = _submitter(database, ledger, hero, audit, clock)
    bindings = (_binding("v-1", 1),)
    submitter.execute(_create_request(
        mutation_id="m-pp0", context=_context(key="idem-pp0"),
        current=_draft(hero_version_id="hv-pp", bindings=bindings),
    ))
    snap = hero.get("hv-pp")
    assert snap is not None
    ready = snap.promote(active_variant_ids=["v-1"], at=T1)
    promote_request = _save_request(
        mutation_id="m-pp1", context=_context(key="idem-pp1"),
        previous=snap, current=ready, action=HeroMutationAction.PROMOTE,
    )
    assert submitter.execute(promote_request).replayed is False
    # 首次提交后 ledger 行数/审计固定。
    before = _counts(database.path)
    # 预检命中（版本现在已是 READY，但预检不读取版本）。
    resolved = submitter.resolve_replay(_probe(
        mutation_id="m-pp1", context=_context(key="idem-pp1"),
        action=HeroMutationAction.PROMOTE, hero_version_id="hv-pp",
    ))
    assert resolved is not None and resolved.replayed is True
    # execute 以陈旧 previous（DRAFT 快照）再次提交 → resolve 命中直接重放，
    # 不进入 CAS（否则会对已 READY 行抛冲突）。
    result = submitter.execute(promote_request)
    assert result.replayed is True
    assert clock.calls == [T0, T1]
    loaded = hero.get("hv-pp")
    assert loaded is not None and loaded.status is HeroVersionStatus.READY
    assert _counts(database.path) == before


def test_execute_replay_after_delete_state_changed(
    database, ledger, hero, audit,
) -> None:
    """版本已删除后：同一 delete 请求重放（不重跑删除 CAS，零半状态）。"""
    clock = _ClockRecorder(T0, T1)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-dd0", context=_context(key="idem-dd0"),
        current=_draft(hero_version_id="hv-dd"),
    ))
    snap = hero.get("hv-dd")
    assert snap is not None
    delete_request = _delete_request(
        mutation_id="m-dd1", context=_context(key="idem-dd1"), previous=snap,
    )
    assert submitter.execute(delete_request).replayed is False
    before = _counts(database.path)
    result = submitter.execute(delete_request)
    assert result.replayed is True
    assert hero.get("hv-dd") is None
    assert _counts(database.path) == before
    # 首次 create 与首次 delete 各读一次 clock；重放零读取。
    assert clock.calls == [T0, T1]


def test_replay_projects_existing_needs_review_row(
    database, ledger, hero, audit, db_path,
) -> None:
    """账本已有 NEEDS_REVIEW 行：resolve 与 execute 忠实投影（不发明不改写）。"""
    del db_path
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    # 先建一个真实 DRAFT（create completed）。
    submitter.execute(_create_request(
        mutation_id="m-nr0", context=_context(key="idem-nr0"),
        current=_draft(hero_version_id="hv-nr"),
    ))
    # 手动写入一条 NEEDS_REVIEW 终态台账（rename 语义；reason 与状态配对）。
    identity = _expected_identity(
        mutation_id="m-nr1", action="rename_draft",
        context=_context(key="idem-nr1"), fingerprint=FP_A,
        hero_version_id="hv-nr",
    )
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(conn, MediaMutationRecord(
                identity=identity, status=MutationStatus.NEEDS_REVIEW,
                needs_review_reason="manual review marker",
                occurred_at=T1,
            ))
    finally:
        conn.close()
    snap = hero.get("hv-nr")
    assert snap is not None
    renamed = snap.rename("reviewed-name", at=T1)
    rename_request = _save_request(
        mutation_id="m-nr1", context=_context(key="idem-nr1"),
        previous=snap, current=renamed, action=HeroMutationAction.RENAME_DRAFT,
    )
    # resolve 预检命中 NEEDS_REVIEW 终态。
    resolved = submitter.resolve_replay(_probe(
        mutation_id="m-nr1", context=_context(key="idem-nr1"),
        action=HeroMutationAction.RENAME_DRAFT, hero_version_id="hv-nr",
    ))
    assert isinstance(resolved, HeroSubmitResult)
    assert resolved.replayed is True
    assert resolved.status is MutationStatus.NEEDS_REVIEW
    assert resolved.hero_version_id == "hv-nr"
    # execute 同命中：重放投影，零写入/零 clock。
    result = submitter.execute(rename_request)
    assert result.replayed is True
    assert result.status is MutationStatus.NEEDS_REVIEW
    assert clock.calls == [T0]
    assert hero.get("hv-nr").version_name == "alpha"  # 未发生 rename 写入
    counts = _counts(database.path)
    assert counts["media_mutations"] == 2  # create + needs_review 行
    assert counts["audit_events"] == 1  # 只来自首次 create 提交
    # 首次提交路径只写 COMPLETED（上面的 create 行验证）。
    assert ledger.get_by_mutation_id("m-nr0").status is MutationStatus.COMPLETED


# ---------------------------------------------------------------- 冲突


def test_actor_conflict_same_key(database, ledger, hero, audit) -> None:
    """同 idempotency key 但 actor 不同：稳定 IdempotencyConflictError。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-a0", context=_context(key="idem-a"),
        current=_draft(hero_version_id="hv-a"),
    ))
    before = _counts(database.path)
    conflicting = _create_request(
        mutation_id="m-a1", context=_context(key="idem-a", actor="bob"),
        current=_draft(hero_version_id="hv-a2", created_by="bob"),
    )
    with pytest.raises(IdempotencyConflictError) as exc:
        submitter.execute(conflicting)
    assert exc.value.details == {"reason": "idempotency_key_conflict"}
    # 冲突在 resolve 阶段抛出：clock 零读取、零新行。
    assert clock.calls == [T0]
    assert _counts(database.path) == before
    assert hero.get("hv-a2") is None


def test_fingerprint_conflict_same_key(database, ledger, hero, audit) -> None:
    """同 idempotency key 但 request_fingerprint 不同：稳定冲突。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-f0", context=_context(key="idem-f"),
        current=_draft(hero_version_id="hv-f", version_name="one"),
        fingerprint=FP_A,
    ))
    before = _counts(database.path)
    conflicting = _create_request(
        mutation_id="m-f1", context=_context(key="idem-f"),
        current=_draft(hero_version_id="hv-f2", version_name="two"),
        fingerprint=FP_B,
    )
    with pytest.raises(IdempotencyConflictError):
        submitter.execute(conflicting)
    assert clock.calls == [T0]
    assert _counts(database.path) == before


def test_mutation_id_conflict(database, ledger, hero, audit) -> None:
    """mutation_id 已被其它请求占用（不同 key/指纹）：稳定 mutation_id 冲突。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-dup", context=_context(key="idem-x1"),
        current=_draft(hero_version_id="hv-x1"),
    ))
    before = _counts(database.path)
    conflicting = _create_request(
        mutation_id="m-dup", context=_context(key="idem-x2"),
        current=_draft(hero_version_id="hv-x2", version_name="other"),
        fingerprint=FP_B,
    )
    with pytest.raises(IdempotencyConflictError) as exc:
        submitter.execute(conflicting)
    assert exc.value.details == {"reason": "mutation_id_conflict"}
    assert clock.calls == [T0]
    assert _counts(database.path) == before


def test_cas_conflict_rolls_back_zero_half_state_then_retry(
    database, ledger, hero, audit,
) -> None:
    """CAS 旧快照冲突：ledger/audit 全回滚零半状态；修正快照同 key 重试成功。"""
    clock = _ClockRecorder(T0, T1, T2, T3)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-cas0", context=_context(key="idem-cas0"),
        current=_draft(hero_version_id="hv-cas"),
    ))
    snap = hero.get("hv-cas")
    assert snap is not None
    # 另一请求先改名成功（把版本推进到 renamed-1）。
    first_rename = snap.rename("renamed-1", at=T1)
    submitter.execute(_save_request(
        mutation_id="m-cas1", context=_context(key="idem-cas1"),
        previous=snap, current=first_rename,
        action=HeroMutationAction.RENAME_DRAFT, fingerprint=FP_A,
    ))
    # 同 key 的竞争者携带**陈旧** previous（仍是原始快照）→ CAS 冲突。
    stale_rename = snap.rename("renamed-2", at=T1)
    competing = _save_request(
        mutation_id="m-cas2", context=_context(key="idem-cas2"),
        previous=snap, current=stale_rename,
        action=HeroMutationAction.RENAME_DRAFT, fingerprint=FP_B,
    )
    with pytest.raises(ConflictError) as exc:
        submitter.execute(competing)
    assert exc.value.details == {"reason": "hero_version_changed"}
    # 整体回滚：竞争者 mutation 的 ledger/audit 行不存在；版本保持 renamed-1。
    assert ledger.get_by_mutation_id("m-cas2") is None
    assert audit.get(derive_hero_audit_event_id("m-cas2")) is None
    loaded = hero.get("hv-cas")
    assert loaded is not None and loaded.version_name == "renamed-1"
    counts = _counts(database.path)
    assert counts["media_mutations"] == 2  # create + cas1 rename
    assert counts["audit_events"] == 2
    # 修正快照（读回当前）同 key 重试成功：不再冲突、行数正常增长。
    fresh = hero.get("hv-cas")
    assert fresh is not None
    retry_rename = fresh.rename("renamed-2", at=T2)
    retry_request = _save_request(
        mutation_id="m-cas2", context=_context(key="idem-cas2"),
        previous=fresh, current=retry_rename,
        action=HeroMutationAction.RENAME_DRAFT, fingerprint=FP_B,
    )
    result = submitter.execute(retry_request)
    assert result.replayed is False
    assert hero.get("hv-cas").version_name == "renamed-2"
    assert ledger.get_by_mutation_id("m-cas2") is not None
    assert audit.get(derive_hero_audit_event_id("m-cas2")) is not None
    # clock 只在 resolve 未命中后读取：create/cas1/竞争者（写入阶段冲突）/重试
    # 各一次；resolve 阶段的幂等冲突（actor/指纹）才零读取。
    assert clock.calls == [T0, T1, T2, T3]


def test_create_duplicate_version_and_name_conflicts_rollback(
    database, ledger, hero, audit,
) -> None:
    """create 冲突（重复版本 ID / 重复名称）整体回滚、来源行不残留。"""
    clock = _ClockRecorder(T0, T0, T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    submitter.execute(_create_request(
        mutation_id="m-cd0", context=_context(key="idem-cd0"),
        current=_draft(hero_version_id="hv-cd", version_name="same"),
    ))
    # 重复 hero_version_id（不同名称）。
    dup_id = _create_request(
        mutation_id="m-cd1", context=_context(key="idem-cd1"),
        current=_draft(hero_version_id="hv-cd", version_name="other"),
    )
    with pytest.raises(ConflictError) as exc:
        submitter.execute(dup_id)
    assert exc.value.details == {"reason": "duplicate_hero_version_id"}
    # 同产品重复名称（不同版本 ID）。
    dup_name = _create_request(
        mutation_id="m-cd2", context=_context(key="idem-cd2"),
        current=_draft(hero_version_id="hv-cd2", version_name="same"),
    )
    with pytest.raises(ConflictError) as exc:
        submitter.execute(dup_name)
    assert exc.value.details == {"reason": "duplicate_hero_version_name"}
    # 冲突的 ledger 来源行与 audit 全部回滚。
    assert ledger.get_by_mutation_id("m-cd1") is None
    assert ledger.get_by_mutation_id("m-cd2") is None
    assert audit.get(derive_hero_audit_event_id("m-cd1")) is None
    counts = _counts(database.path)
    assert counts["hero_versions"] == 1
    assert counts["media_mutations"] == 1
    assert counts["audit_events"] == 1
    # resolve miss 后（写入阶段冲突前）每次各读一次 clock；冲突整体回滚。
    assert len(clock.calls) == 3 and all(call == T0 for call in clock.calls)


# ---------------------------------------------------------------- 故障回滚


def test_clock_exception_maps_config_error_zero_state(
    database, ledger, hero, audit,
) -> None:
    """clock 抛错：固定 ConfigurationError，零写入（不回显异常正文）。"""
    clock = _ClockRecorder(RuntimeError("clock-injected-secret"))
    submitter = _submitter(database, ledger, hero, audit, clock)
    request = _create_request(
        mutation_id="m-clk0", context=_context(),
        current=_draft(hero_version_id="hv-clk"),
    )
    with pytest.raises(ConfigurationError) as exc:
        submitter.execute(request)
    assert exc.value.message == _CLOCK_FAILED_MESSAGE
    assert exc.value.details == {"reason": "clock_failure"}
    assert "clock-injected-secret" not in str(exc.value)
    assert "clock-injected-secret" not in repr(exc.value)
    assert len(clock.calls) == 1 and isinstance(clock.calls[0], RuntimeError)
    assert _counts(database.path) == {
        "media_mutations": 0, "hero_versions": 0,
        "hero_version_bindings": 0, "audit_events": 0,
    }


def test_clock_naive_rejected_clock_once_zero_state(
    database, ledger, hero, audit,
) -> None:
    """clock 返回 naive：稳定拒绝；clock 仍只读一次；零写入。"""
    naive = dt.datetime(2026, 9, 6, 8, 0, 0)
    clock = _ClockRecorder(naive)
    submitter = _submitter(database, ledger, hero, audit, clock)
    with pytest.raises(ConfigurationError) as exc:
        submitter.execute(_create_request(
            mutation_id="m-clkn", context=_context(),
            current=_draft(hero_version_id="hv-clkn"),
        ))
    assert exc.value.message == _CLOCK_NAIVE_MESSAGE
    assert exc.value.details == {"reason": "clock_naive"}
    assert len(clock.calls) == 1
    assert _counts(database.path)["media_mutations"] == 0


def test_clock_wrong_type_rejected(database, ledger, hero, audit) -> None:
    """clock 返回非 datetime：稳定拒绝；零写入。"""
    clock = _ClockRecorder("not-a-datetime")  # type: ignore[arg-type]
    submitter = _submitter(database, ledger, hero, audit, clock)
    with pytest.raises(ConfigurationError) as exc:
        submitter.execute(_create_request(
            mutation_id="m-clkt", context=_context(),
            current=_draft(hero_version_id="hv-clkt"),
        ))
    assert exc.value.message == _CLOCK_TYPE_MESSAGE
    assert exc.value.details == {"reason": "clock_invalid_type"}
    assert _counts(database.path)["media_mutations"] == 0


def test_ledger_insert_failure_rolls_back(
    database, ledger, hero, audit, monkeypatch,
) -> None:
    """ledger insert 阶段 sqlite3 故障：固定 ConfigurationError 且零半状态。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)

    def boom(conn, record):
        raise sqlite3.OperationalError("injected-ledger-leak")

    monkeypatch.setattr(ledger, "insert_locked", boom)
    with pytest.raises(ConfigurationError) as exc:
        submitter.execute(_create_request(
            mutation_id="m-f1", context=_context(),
            current=_draft(hero_version_id="hv-f1"),
        ))
    assert exc.value.message == _STORAGE_MESSAGE
    assert exc.value.details == {"reason": "storage_failure"}
    assert "injected-ledger-leak" not in str(exc.value)
    assert _counts(database.path) == {
        "media_mutations": 0, "hero_versions": 0,
        "hero_version_bindings": 0, "audit_events": 0,
    }


def test_hero_write_failure_rolls_back(
    database, ledger, hero, audit, monkeypatch,
) -> None:
    """Hero locked 写失败：sqlite3 故障映射 + 稳定错误透传，均整体回滚。"""
    clock = _ClockRecorder(T0, T0, T0)
    submitter = _submitter(database, ledger, hero, audit, clock)

    def boom(conn, version, **kwargs):
        raise sqlite3.OperationalError("injected-hero-leak")

    monkeypatch.setattr(hero, "create_draft_locked", boom)
    with pytest.raises(ConfigurationError) as exc:
        submitter.execute(_create_request(
            mutation_id="m-f2", context=_context(),
            current=_draft(hero_version_id="hv-f2"),
        ))
    assert exc.value.details == {"reason": "storage_failure"}
    assert "injected-hero-leak" not in str(exc.value)
    # ledger 行已插入但随事务回滚（create 来源行不残留）。
    assert _counts(database.path) == {
        "media_mutations": 0, "hero_versions": 0,
        "hero_version_bindings": 0, "audit_events": 0,
    }
    monkeypatch.undo()

    # 稳定业务错误（ConflictError）原样透传不包装。
    def stable_conflict(conn, previous, current):
        raise ConflictError(
            "hero version changed since it was read",
            details={"reason": "hero_version_changed"},
        )

    monkeypatch.setattr(hero, "save_locked", stable_conflict)
    submitter.execute(_create_request(
        mutation_id="m-f3", context=_context(key="idem-f3"),
        current=_draft(hero_version_id="hv-f3"),
    ))
    snap = hero.get("hv-f3")
    assert snap is not None
    renamed = snap.rename("nope", at=T1)
    request = _save_request(
        mutation_id="m-f4", context=_context(key="idem-f4"),
        previous=snap, current=renamed, action=HeroMutationAction.RENAME_DRAFT,
    )
    with pytest.raises(ConflictError) as exc2:
        submitter.execute(request)
    assert exc2.value.details == {"reason": "hero_version_changed"}
    # ledger/audit 全回滚，版本保持原名。
    assert ledger.get_by_mutation_id("m-f4") is None
    assert audit.get(derive_hero_audit_event_id("m-f4")) is None
    assert hero.get("hv-f3").version_name == "alpha"
    counts = _counts(database.path)
    assert counts["media_mutations"] == 1  # 只有 m-f3 create 成功行
    assert counts["audit_events"] == 1


def test_audit_append_failure_rolls_back(
    database, ledger, hero, audit, monkeypatch,
) -> None:
    """Audit append 阶段 sqlite3 故障：ledger+Hero 已写内容整体回滚。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)

    def boom(conn, event):
        raise sqlite3.OperationalError("injected-audit-leak")

    monkeypatch.setattr(audit, "append_locked", boom)
    with pytest.raises(ConfigurationError) as exc:
        submitter.execute(_create_request(
            mutation_id="m-f5", context=_context(),
            current=_draft(hero_version_id="hv-f5",
                           bindings=(_binding("v-1", 1),)),
        ))
    assert exc.value.message == _STORAGE_MESSAGE
    assert exc.value.details == {"reason": "storage_failure"}
    assert "injected-audit-leak" not in str(exc.value)
    assert _counts(database.path) == {
        "media_mutations": 0, "hero_versions": 0,
        "hero_version_bindings": 0, "audit_events": 0,
    }


# ---------------------------------------------------------------- Audit/脱敏/连接


def test_audit_summary_never_contains_content(
    database, ledger, hero, audit,
) -> None:
    """Audit change_summary 只含机器事实：不含名称/SHA/绑定/请求体/凭证。"""
    clock = _ClockRecorder(T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    secret_name = "confidential-super-secret-name"
    secret_sha = _sha(9)
    submitter.execute(_create_request(
        mutation_id="m-aud", context=_context(),
        current=_draft(hero_version_id="hv-aud",
                       version_name=secret_name,
                       bindings=(HeroVersionBinding("v-1", secret_sha),)),
    ))
    event = audit.get(derive_hero_audit_event_id("m-aud"))
    assert event is not None
    public = event.to_public()
    assert public["change_summary"] == {
        "action": "media.hero.create_draft", "status": "completed",
    }
    # 名称/SHA/绑定/请求体与凭证键均不得出现在审计的任何公开结构里。
    serialized = str(public)
    assert secret_name not in serialized
    assert secret_sha not in serialized
    assert "variant" not in serialized
    for key in ("token", "password", "credential", "secret", "api_key"):
        assert key not in public["change_summary"]
    # AuditEvent repr 恒为 <redacted>。
    assert repr(event) == "AuditEvent(<redacted>)"


def test_error_public_output_never_echoes_values(
    database, ledger, hero, audit, monkeypatch,
) -> None:
    """sqlite/clock/冲突错误公开输出不回显 SQL/路径/ID/actor/名称/SHA/正文。"""
    secret_actor = "leaky-actor"
    secret_mutation = "m-leak-0009"
    secret_version = "hv-leak-name"
    secret_key = "idem-leak"
    markers = [secret_actor, secret_mutation, secret_version, secret_key,
               database.path]
    clock = _ClockRecorder(T0, T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    context = _context(actor=secret_actor, key=secret_key)
    request = _create_request(
        mutation_id=secret_mutation, context=context,
        current=_draft(hero_version_id=secret_version),
    )

    # sqlite3 故障（audit 阶段注入）→ 固定 ConfigurationError。
    def boom(conn, event):
        raise sqlite3.OperationalError("boom-body-leak")

    monkeypatch.setattr(audit, "append_locked", boom)
    with pytest.raises(ConfigurationError) as exc:
        submitter.execute(request)
    monkeypatch.undo()
    for rendered in (str(exc.value), repr(exc.value),
                     str(exc.value.to_public())):
        assert all(marker not in rendered for marker in markers)
        assert "boom-body-leak" not in rendered
    assert exc.value.code is ErrorCode.CONFIGURATION

    # clock 故障（异常正文）同样不回显。
    failing_clock = _ClockRecorder(RuntimeError("clock-body-leak"))
    submitter2 = _submitter(database, ledger, hero, audit, failing_clock)
    with pytest.raises(ConfigurationError) as exc2:
        submitter2.execute(request)
    for rendered in (str(exc2.value), str(exc2.value.to_public())):
        assert all(marker not in rendered for marker in markers)
        assert "clock-body-leak" not in rendered

    # 幂等冲突（稳定业务错误）：message 静态、不回显 key/actor/mutation。
    submitter.execute(_create_request(
        mutation_id="m-ok1", context=_context(actor="alice", key="idem-ok"),
        current=_draft(hero_version_id="hv-ok"),
    ))
    with pytest.raises(IdempotencyConflictError) as exc3:
        submitter.execute(_create_request(
            mutation_id="m-ok2",
            context=_context(actor=secret_actor, key="idem-ok"),
            current=_draft(hero_version_id=secret_version),
        ))
    assert exc3.value.details == {"reason": "idempotency_key_conflict"}
    for rendered in (str(exc3.value), repr(exc3.value),
                     str(exc3.value.to_public())):
        assert all(marker not in rendered for marker in markers)


def test_connections_closed_on_success_replay_and_failures(
    database, ledger, hero, audit, monkeypatch,
) -> None:
    """execute/resolve 的成功、重放、冲突与故障路径都关闭各自连接。"""
    clock = _ClockRecorder(T0, T0)
    submitter = _submitter(database, ledger, hero, audit, clock)
    # 首次提交成功路径。
    tracked = _spy_connect(database)
    request = _create_request(
        mutation_id="m-cc1", context=_context(key="idem-cc1"),
        current=_draft(hero_version_id="hv-cc1"),
    )
    submitter.execute(request)
    _assert_all_closed(tracked)
    # resolve_replay 命中路径。
    tracked2 = _spy_connect(database)
    submitter.resolve_replay(_probe(
        mutation_id="m-cc1", context=_context(key="idem-cc1"),
        action=HeroMutationAction.CREATE_DRAFT, hero_version_id="hv-cc1",
    ))
    _assert_all_closed(tracked2)
    # execute 重放路径。
    tracked3 = _spy_connect(database)
    submitter.execute(request)
    _assert_all_closed(tracked3)
    # 冲突路径（ledger resolve 抛稳定冲突）。
    tracked4 = _spy_connect(database)
    with pytest.raises(IdempotencyConflictError):
        submitter.execute(_create_request(
            mutation_id="m-cc2", context=_context(key="idem-cc1",
                                                   actor="bob"),
            current=_draft(hero_version_id="hv-cc2"),
        ))
    _assert_all_closed(tracked4)
    # clock 故障路径。
    bad_clock = _ClockRecorder(RuntimeError("boom"))
    submitter_bad = _submitter(database, ledger, hero, audit, bad_clock)
    tracked5 = _spy_connect(database)
    with pytest.raises(ConfigurationError):
        submitter_bad.execute(_create_request(
            mutation_id="m-cc3", context=_context(key="idem-cc3"),
            current=_draft(hero_version_id="hv-cc3"),
        ))
    _assert_all_closed(tracked5)
    # monkeypatch 型写阶段故障路径（audit append 注入 sqlite3 错误，
    # 使用正常 clock 的提交器，确保走到 audit 阶段）。
    def boom(conn, event):
        raise sqlite3.OperationalError("boom")

    monkeypatch.setattr(audit, "append_locked", boom)
    tracked6 = _spy_connect(database)
    with pytest.raises(ConfigurationError):
        submitter.execute(_create_request(
            mutation_id="m-cc4", context=_context(key="idem-cc4"),
            current=_draft(hero_version_id="hv-cc4", version_name="cc-four"),
        ))
    _assert_all_closed(tracked6)


def test_shared_binding_transaction_replay_and_failure_rollback(database, ledger, hero, audit):
    from commerce_ops.application.contracts import CommerceOpsError
    submitter = _submitter(database, ledger, hero, audit, _ClockRecorder(T0, T1, T2))
    submitter.execute(_create_request(mutation_id="shared-create", context=_context(key="shared-create"), current=_draft(hero_version_id="hv-shared")))
    source = hero.get("hv-shared")
    group = "mg-" + "a" * 64
    saved = source.set_group_binding(group, _sha(4), {"v-1", "v-2"}, at=T1)
    request = _save_request(mutation_id="shared-save", context=_context(key="shared-save"), previous=source, current=saved, action=HeroMutationAction.SET_GROUP_BINDING)
    submitter.execute(request)
    counts = _counts(database.path)
    assert submitter.execute(request).replayed
    assert _counts(database.path) == counts
    assert hero.get("hv-shared") == saved
    assert ledger.get_by_mutation_id("shared-save").identity.action == "set_group_binding"
    with database.connect() as conn:
        conn.execute("CREATE TRIGGER fail_shared_insert BEFORE INSERT ON hero_color_media_bindings BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    changed = saved.set_group_binding(group, _sha(5), {"v-1", "v-2"}, at=T2)
    with pytest.raises(CommerceOpsError):
        submitter.execute(_save_request(mutation_id="shared-failure", context=_context(key="shared-failure"), previous=saved, current=changed, action=HeroMutationAction.SET_GROUP_BINDING))
    assert hero.get("hv-shared") == saved
    assert ledger.get_by_mutation_id("shared-failure") is None
    assert _counts(database.path) == counts
