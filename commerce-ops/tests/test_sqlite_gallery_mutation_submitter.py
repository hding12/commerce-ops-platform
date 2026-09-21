"""SQLiteGalleryMutationSubmitter（S4-02F4 Gallery 上传登记原子提交器）测试。

覆盖（真实 tmp_path SQLite + 显式迁移 + 合成请求；确定性小规模正反例，无 fuzz）：

- 公共面与纪律：runtime conform ``GalleryMutationSubmitter`` Port；构造注入
  五个依赖并拒绝类型违约；submit 严格 DTO 校验（类型/operation，其余字段已在
  DTO 构造期校验）且校验失败不触碰存储、不读 clock；未迁移库 fail-closed
  （schema_not_initialized）；提交器 repr 脱敏；模块源码不读环境变量/系统默认
  时钟（AST 文本审计）。
- 首次提交：resolve miss 后 clock **恰一次**并规范化 UTC；单个 BEGIN IMMEDIATE
  内固定顺序 ledger COMPLETED insert → gallery register（新 SHA 先事实后关联）→
  audit append，三类记录**同事务可见**、提交后各一行且时间一致；clock 返回
  timezone-aware 非 UTC 时刻 → 存储/结果规范化 UTC。
- 幂等重放：同请求与 Web 重试（request_id A→B/None，其余身份/指纹不变）返回账本
  首次 occurred_at + ``replayed=True``，不读 clock、不推进 created_at、不追加行、
  首次 request_id 保留；重放路径对 Gallery/Audit/insert 全零调用；同 key 但
  mutation_id/actor/source/字段（fingerprint）/product 任一不同 → 稳定
  IdempotencyConflictError（request_id 放宽不改变冲突）；mutation_id 被其它
  key 占用 → mutation_id_conflict；同 (product, sha) 新请求字段漂移在 Gallery
  阶段冲突并整体回滚（含新 ledger/audit 行）。
- NEEDS_REVIEW 终态重放 fail-closed（结果不表达复核状态）：稳定 InvalidStateError
  （replay_needs_review），不读 clock、零 Gallery/Audit 写入。
- 跨 Product 同 SHA：复用单份全局事实、只追加关联行；ledger/audit 各自成行。
- worker 来源：身份全部从 ExecutionContext 派生（actor=system:*、
  triggered_by 入 ledger/audit/asset.created_by）；同 worker job 重试重放、不同
  triggered_by 冲突。
- 故障矩阵：ledger insert / gallery register / audit append 各阶段注入 sqlite3
  故障、事务 BEGIN/COMMIT 故障 → 固定 ConfigurationError ``storage_failure``，
  四类记录零半状态、故障解除后可恢复成功；clock 抛错/非 datetime/naive 各稳定
  映射且不回显底层正文。
- 并发同 key：双线程提交恰一个首次、一个重放，单行单效果。
- Audit：event_id 由固定 purpose + mutation_id UTF-8 SHA-256 稳定派生（evt- +
  64 hex，不拼接动态 ID）；action/object_type/object_id/result/occurred_at 固定；
  change_summary 只含非敏感确定性事实（无 basename/路径/请求体/凭证/内容）。
- 指纹：稳定紧凑键排序 JSON+SHA-256 纯派生——只含固定 operation/product_key/
  sha256/basename/image_format/width/height/byte_size；mutation_id/context/
  request_id/idempotency_key/actor/capabilities/时间不影响指纹；任一语义字段变化
  改变指纹。
- 错误脱敏：冲突/存储/clock/replay 状态错误公开输出不回显 product/sha/basename/
  actor/时间正文/路径/SQL/底层异常。

本文件只用 tmp_path SQLite、合成 bytes 与标准库线程；不读取或写入任何正式 data
root / workspace / state / secrets / 日志 / 媒体文件 / Blob。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import threading
from pathlib import Path

import pytest

from commerce_ops.application.audit import AuditResult
from commerce_ops.application.contracts import (
    ExecutionContext,
    MutationStatus,
    Source,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.media.assets import ProductGalleryAsset
from commerce_ops.application.media.gallery_service import (
    GalleryMutationSubmitter,
    GalleryRegistrationRequest,
    GalleryRegistrationResult,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import gallery_mutation_submitter as module
from commerce_ops.infrastructure.sqlite.gallery_mutation_submitter import (
    SQLiteGalleryMutationSubmitter,
)
from commerce_ops.infrastructure.sqlite.gallery_repository import (
    SQLiteProductGalleryRepository,
)
from commerce_ops.infrastructure.sqlite.media_mutation_ledger import (
    GALLERY_REGISTER_OPERATION,
    MediaMutationIdentity,
    MediaMutationRecord,
    SQLiteMediaMutationLedger,
)

UTC = dt.timezone.utc
PLUS8 = dt.timezone(dt.timedelta(hours=8))
T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
T1 = T0 + dt.timedelta(seconds=1)
TS0 = "2026-01-01T00:00:00.000000+00:00"
# 本地 2026-02-01T00:00:00+08:00 → UTC 2026-01-31T16:00:00。
TS_P8 = "2026-01-31T16:00:00.000000+00:00"

PRODUCT_A = "calzas-deportivas"
PRODUCT_B = "poleras-algodon"
ACTOR_ALICE = "alice@example.com"
ACTOR_BOB = "bob@example.com"

# 四类提交目标表（本提交器同一事务写入的三类记录 + 全局事实表）。
_TABLES = ("media_mutations", "media_asset_facts",
           "product_gallery_assets", "audit_events")


def _sha_tag(seed: int) -> str:
    """可排序唯一小写 sha256（seed 0..255 → '00'..'ff' + '0'*62）。"""
    assert 0 <= seed <= 255
    return f"{seed:02x}" + "0" * 62


def _web_context(**overrides: object) -> ExecutionContext:
    fields: dict[str, object] = {
        "actor": ACTOR_ALICE,
        "source": Source.WEB,
        "request_id": "req-gallery-1",
        "idempotency_key": "idem-gallery-1",
        "triggered_by": None,
    }
    fields.update(overrides)
    return ExecutionContext(**fields)  # type: ignore[arg-type]


def _worker_context(**overrides: object) -> ExecutionContext:
    fields: dict[str, object] = {
        "actor": "system:media-job",
        "source": Source.WORKER,
        "request_id": "req-gallery-worker-1",
        "idempotency_key": "idem-gallery-worker-1",
        "triggered_by": ACTOR_ALICE,
    }
    fields.update(overrides)
    return ExecutionContext(**fields)  # type: ignore[arg-type]


def _request(**overrides: object) -> GalleryRegistrationRequest:
    """合法 gallery register 登记请求（web；默认语义与指纹基准）。"""
    fields: dict[str, object] = {
        "mutation_id": "mm-gallery-0001",
        "operation": GALLERY_REGISTER_OPERATION,
        "context": _web_context(),
        "product_key": PRODUCT_A,
        "sha256": _sha_tag(1),
        "basename": "foto-principal.jpg",
        "image_format": "jpeg",
        "width": 1200,
        "height": 1600,
        "byte_size": 8192,
    }
    fields.update(overrides)
    return GalleryRegistrationRequest(**fields)  # type: ignore[arg-type]


class _Clock:
    """循环固定时钟：记录调用次数；超出配置时间时循环复用（不抛错）。

    重放测试通过 ``calls`` 断言「不读 clock」；坏时钟测试注入专用 callable。
    """

    def __init__(self, *times: dt.datetime) -> None:
        self._times = list(times) or [T0]
        self.calls = 0

    def __call__(self) -> dt.datetime:
        self.calls += 1
        return self._times[(self.calls - 1) % len(self._times)]


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "gallery-mutation-submitter.db")


@pytest.fixture
def database(db_path) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


@pytest.fixture
def ledger(database) -> SQLiteMediaMutationLedger:
    return SQLiteMediaMutationLedger(database)


@pytest.fixture
def gallery(database) -> SQLiteProductGalleryRepository:
    return SQLiteProductGalleryRepository(database)


@pytest.fixture
def audit(database) -> SQLiteAuditEventRepository:
    return SQLiteAuditEventRepository(database)


def _submitter(database: SQLiteDatabase, ledger: SQLiteMediaMutationLedger,
               gallery: SQLiteProductGalleryRepository,
               audit: SQLiteAuditEventRepository,
               clock: object) -> SQLiteGalleryMutationSubmitter:
    return SQLiteGalleryMutationSubmitter(database, ledger, gallery, audit, clock)


def _counts(database: SQLiteDatabase) -> dict[str, int]:
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        counts: dict[str, int] = {}
        for table in _TABLES:
            counts[table] = int(
                conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            )
        return counts
    finally:
        conn.close()


def _rows(database: SQLiteDatabase, sql: str,
          params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(database.path, autocommit=True)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def _assert_no_echo(error: CommerceOpsError, *values: object) -> None:
    """公开错误不回显给定动态值（含路径/SQL/底层异常正文）。"""
    public = json.dumps(error.to_public(), ensure_ascii=False)
    blob = f"{error} | {error!r} | {public}"
    for value in values:
        if isinstance(value, str) and value:
            assert value not in blob, f"error echoed {value!r}"


def _install_oneshot_sql_failure(monkeypatch, database: SQLiteDatabase,
                                 prefix: str) -> None:
    """连接级 one-shot SQL 故障代理：首个以 ``prefix`` 开头的语句抛 sqlite3 错误
    （之后全部透明转发），用于在真实 SQLite 事务**内部**注入边界失败。"""
    real_connect = database.connect
    state = {"armed": True}

    class _ProxyConnection:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

        def execute(self, sql: object, *parameters: object):
            if state["armed"] and isinstance(sql, str) \
                    and sql.lstrip().startswith(prefix):
                state["armed"] = False
                raise sqlite3.OperationalError("injected failure")
            return self._conn.execute(sql, *parameters)

    def failing_connect():
        return _ProxyConnection(real_connect())

    monkeypatch.setattr(database, "connect", failing_connect)


def _zero_counts() -> dict[str, int]:
    return {table: 0 for table in _TABLES}


def _one_each() -> dict[str, int]:
    return {table: 1 for table in _TABLES}


# ================================================================ 公共面与纪律


def test_conforms_to_gallery_mutation_submitter_protocol(
    database, ledger, gallery, audit,
) -> None:
    submitter = _submitter(database, ledger, gallery, audit, _Clock())
    assert isinstance(submitter, GalleryMutationSubmitter)
    assert callable(submitter.submit)


def test_constructor_rejects_invalid_dependencies(
    database, ledger, gallery, audit,
) -> None:
    with pytest.raises(TypeError):
        SQLiteGalleryMutationSubmitter(
            object(), ledger, gallery, audit, _Clock())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        SQLiteGalleryMutationSubmitter(
            database, object(), gallery, audit, _Clock())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        SQLiteGalleryMutationSubmitter(
            database, ledger, object(), audit, _Clock())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        SQLiteGalleryMutationSubmitter(
            database, ledger, gallery, object(), _Clock())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        SQLiteGalleryMutationSubmitter(
            database, ledger, gallery, audit, "not-a-clock")  # type: ignore[arg-type]


def test_submit_rejects_non_request_values(
    database, ledger, gallery, audit,
) -> None:
    """submit 严格 DTO 校验：非 GalleryRegistrationRequest → 稳定
    InvalidArgumentError（request_invalid），不触碰存储、不读 clock。"""
    clock = _Clock()
    submitter = _submitter(database, ledger, gallery, audit, clock)
    for bad in (object(), "not-a-request", None, GalleryRegistrationResult(
        mutation_id="mm-x", product_key=PRODUCT_A, sha256=_sha_tag(1),
        created_at=T0, replayed=True,
    )):
        with pytest.raises(InvalidArgumentError) as exc:
            submitter.submit(bad)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
        assert exc.value.details == {"field": "request",
                                     "reason": "request_invalid"}
        _assert_no_echo(exc.value, "not-a-request", PRODUCT_A, _sha_tag(1),
                        ACTOR_ALICE)
    assert clock.calls == 0
    assert _counts(database) == _zero_counts()


def test_submitter_repr_is_redacted(
    database, ledger, gallery, audit,
) -> None:
    clock = _Clock()
    submitter = _submitter(database, ledger, gallery, audit, clock)
    text = repr(submitter)
    assert text == "SQLiteGalleryMutationSubmitter(<redacted>)"
    for value in (database.path, ACTOR_ALICE, PRODUCT_A, "alice", "gallery",
                  "media_mutations"):
        assert value not in text


def test_module_does_not_read_env_or_default_clock() -> None:
    """提交器不读环境变量/数据根/系统默认时钟（源码文本审计）。"""
    source = Path(module.__file__ or "").read_text(encoding="utf-8")
    for banned in ("os.environ", "environ", "getenv", "utc_now",
                   "datetime.now", "datetime.utcnow", "time.monotonic",
                   "time.time()", "MAINTENANCE_READ_ONLY"):
        assert banned not in source, f"module references {banned!r}"


def test_unmigrated_database_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    ledger = SQLiteMediaMutationLedger(database)
    gallery = SQLiteProductGalleryRepository(database)
    audit = SQLiteAuditEventRepository(database)
    submitter = _submitter(database, ledger, gallery, audit, _Clock())
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "schema_not_initialized"}
    _assert_no_echo(exc.value, PRODUCT_A, _sha_tag(1), ACTOR_ALICE, db_path)


# ================================================================ 首次提交


def test_first_submit_commits_three_record_types_atomically(
    database, ledger, gallery, audit,
) -> None:
    """首次提交：clock 恰一次；ledger/Gallery/Audit 各一行且 occurred_at /
    created_at 文本一致；结果 replayed=False。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request()
    result = submitter.submit(request)
    assert isinstance(result, GalleryRegistrationResult)
    assert result.replayed is False
    assert result.mutation_id == request.mutation_id
    assert result.product_key == PRODUCT_A
    assert result.sha256 == request.sha256
    assert result.created_at == T0
    assert clock.calls == 1
    assert _counts(database) == _one_each()
    # 三类记录的时间锚一致（同事务同一首次时间）。
    stored_time_rows = _rows(
        database,
        "SELECT occurred_at FROM media_mutations"
        " UNION ALL SELECT created_at FROM product_gallery_assets"
        " UNION ALL SELECT occurred_at FROM audit_events",
    )
    assert [str(row[0]) for row in stored_time_rows] == [TS0, TS0, TS0]


def test_first_submit_stored_ledger_identity_and_asset_facts(
    database, ledger, gallery, audit,
) -> None:
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request()
    submitter.submit(request)
    # ledger：COMPLETED；身份逐字段（operation/action/idem/指纹/actor/source/
    # request_id/triggered_by/product/object_id=sha256）。
    record = ledger.get_by_mutation_id(request.mutation_id)
    assert record is not None
    assert record.status is MutationStatus.COMPLETED
    assert record.needs_review_reason is None
    assert record.occurred_at == T0
    identity = record.identity
    assert identity.operation == GALLERY_REGISTER_OPERATION
    assert identity.action == "register"
    assert identity.idempotency_key == "idem-gallery-1"
    assert identity.request_fingerprint == module._derive_request_fingerprint(
        request)
    assert re.fullmatch(r"[0-9a-f]{64}", identity.request_fingerprint)
    assert identity.actor == ACTOR_ALICE
    assert identity.source == "web"
    assert identity.request_id == "req-gallery-1"
    assert identity.triggered_by is None
    assert identity.product_key == PRODUCT_A
    assert identity.object_id == request.sha256
    # Gallery：素材落库（created_by=actor、created_at=首次时间、事实完整）。
    asset = gallery.get(PRODUCT_A, request.sha256)
    assert isinstance(asset, ProductGalleryAsset)
    assert asset.basename == "foto-principal.jpg"
    assert asset.image_format == "jpeg"
    assert (asset.width, asset.height, asset.byte_size) == (1200, 1600, 8192)
    assert asset.created_by == ACTOR_ALICE
    assert asset.created_at == T0


def test_first_submit_clock_normalizes_non_utc_aware_time(
    database, ledger, gallery, audit,
) -> None:
    """clock 返回 timezone-aware 非 UTC 时刻 → 规范化 UTC 存储与返回。"""
    local = dt.datetime(2026, 2, 1, 0, 0, 0, tzinfo=PLUS8)
    clock = _Clock(local)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    result = submitter.submit(_request())
    assert clock.calls == 1
    assert result.created_at == local.astimezone(UTC)
    assert result.created_at.utcoffset() == dt.timedelta(0)
    row = _rows(database,
                "SELECT occurred_at FROM media_mutations").pop()
    assert str(row["occurred_at"]) == TS_P8


def test_three_record_types_are_visible_in_one_transaction_in_fixed_order(
    database, ledger, gallery, audit, monkeypatch,
) -> None:
    """固定顺序 ledger insert → gallery register → audit append；每阶段在**同一
    未提交事务连接**上可见之前阶段写入（同事务原子提交）。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    snapshots: list[tuple[object, ...]] = []

    def _counts_on(conn: sqlite3.Connection) -> tuple[int, int, int, int]:
        def n(sql: str) -> int:
            return int(conn.execute(sql).fetchone()[0])
        return (n("SELECT count(*) FROM media_mutations"),
                n("SELECT count(*) FROM media_asset_facts"),
                n("SELECT count(*) FROM product_gallery_assets"),
                n("SELECT count(*) FROM audit_events"))

    real_insert = ledger.insert_locked

    def insert_locked(conn, record):
        real_insert(conn, record)
        snapshots.append(("ledger",) + _counts_on(conn))

    real_register = gallery.register_locked

    def register_locked(conn, asset):
        returned = real_register(conn, asset)
        snapshots.append(("gallery",) + _counts_on(conn))
        return returned

    real_append = audit.append_locked

    def append_locked(conn, event):
        snapshots.append(("audit_before",) + _counts_on(conn))
        real_append(conn, event)
        snapshots.append(("audit_after",) + _counts_on(conn))

    monkeypatch.setattr(ledger, "insert_locked", insert_locked)
    monkeypatch.setattr(gallery, "register_locked", register_locked)
    monkeypatch.setattr(audit, "append_locked", append_locked)
    result = submitter.submit(_request())
    assert result.replayed is False
    assert snapshots == [
        ("ledger", 1, 0, 0, 0),
        ("gallery", 1, 1, 1, 0),
        ("audit_before", 1, 1, 1, 0),
        ("audit_after", 1, 1, 1, 1),
    ]
    assert clock.calls == 1
    # 提交后从新连接观察：四张表各一行（同一 COMMIT 可见）。
    assert _counts(database) == _one_each()


# ================================================================ 幂等重放


def test_same_request_replay_returns_first_record_without_clock_or_rows(
    database, ledger, gallery, audit,
) -> None:
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request()
    first = submitter.submit(request)
    second = submitter.submit(request)
    assert second.replayed is True
    assert second.created_at == first.created_at == T0
    assert second.mutation_id == first.mutation_id
    assert clock.calls == 1  # 重放不读 clock
    assert _counts(database) == _one_each()  # 不追加行
    # created_at 不推进：ledger 仍为首次时间。
    record = ledger.get_by_mutation_id(request.mutation_id)
    assert record is not None and record.occurred_at == T0
    row = _rows(database,
                "SELECT created_at FROM product_gallery_assets").pop()
    assert str(row["created_at"]) == TS0


def test_web_retry_with_new_request_id_replays_and_keeps_first_request_id(
    database, ledger, gallery, audit,
) -> None:
    """request_id A → B：同一幂等请求的 Web 重试 → 重放；首次 request_id 保留，
    不覆盖、不追加行、不读 clock、created_at 不推进。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request()
    submitter.submit(request)
    retry = _request(context=_web_context(request_id="req-gallery-2"))
    assert retry.context.request_id != request.context.request_id
    result = submitter.submit(retry)
    assert result.replayed is True
    assert result.created_at == T0
    assert clock.calls == 1
    assert _counts(database) == _one_each()
    record = ledger.get_by_mutation_id(request.mutation_id)
    assert record is not None
    assert record.identity.request_id == "req-gallery-1"
    assert record.occurred_at == T0


def test_web_retry_without_request_id_replays(
    database, ledger, gallery, audit,
) -> None:
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    submitter.submit(_request())
    retry = _request(context=_web_context(request_id=None))
    result = submitter.submit(retry)
    assert result.replayed is True
    assert result.created_at == T0
    assert clock.calls == 1
    assert _counts(database) == _one_each()
    record = ledger.get_by_mutation_id("mm-gallery-0001")
    assert record is not None
    assert record.identity.request_id == "req-gallery-1"


def test_replay_path_makes_zero_gallery_audit_and_insert_calls(
    database, ledger, gallery, audit, monkeypatch,
) -> None:
    """重放只走 resolve：Gallery/Audit/ledger-insert 全零调用（守护写入函数在
    重放被调用即失败），也不读 clock。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    submitter.submit(_request())
    monkeypatch.setattr(
        ledger, "insert_locked",
        lambda conn, record: pytest.fail("replay must not insert ledger rows"))
    monkeypatch.setattr(
        gallery, "register_locked",
        lambda conn, asset: pytest.fail("replay must not touch gallery"))
    monkeypatch.setattr(
        audit, "append_locked",
        lambda conn, event: pytest.fail("replay must not append audit events"))
    retry = _request(context=_web_context(request_id="req-gallery-9"))
    result = submitter.submit(retry)
    assert result.replayed is True
    assert result.created_at == T0
    assert clock.calls == 1
    assert _counts(database) == _one_each()


# ================================================================ 冲突（fail-closed）


@pytest.mark.parametrize(
    ("case_id", "request_overrides"),
    [
        ("different_actor", {"context": _web_context(actor=ACTOR_BOB)}),
        ("different_source", {"context": _web_context(source=Source.CLI)}),
        ("different_mutation_id", {"mutation_id": "mm-gallery-0002"}),
        ("different_width_fingerprint", {"width": 900}),
        ("different_basename_fingerprint", {"basename": "otro-nombre.jpg"}),
        ("different_product_key", {"product_key": PRODUCT_B}),
        ("different_sha256", {"sha256": _sha_tag(2)}),
    ],
)
def test_same_key_different_request_conflicts_without_clock_or_rows(
    database, ledger, gallery, audit,
    case_id: str, request_overrides: dict[str, object],
) -> None:
    """同 (operation, idempotency_key) 被不同请求占用 → 稳定
    IdempotencyConflictError（request_id 是唯一允许不同的字段）：冲突发生在
    resolve（不读 clock、不写任何行）。"""
    del case_id
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    submitter.submit(_request())
    candidate = _request(**request_overrides)
    with pytest.raises(IdempotencyConflictError) as exc:
        submitter.submit(candidate)
    assert exc.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    assert exc.value.details == {"reason": "idempotency_key_conflict"}
    assert clock.calls == 1  # 冲突不读 clock
    assert _counts(database) == _one_each()
    _assert_no_echo(exc.value, ACTOR_ALICE, ACTOR_BOB, PRODUCT_A, PRODUCT_B,
                    _sha_tag(1), _sha_tag(2), "foto-principal.jpg",
                    "otro-nombre.jpg", "idem-gallery-1")


def test_mutation_id_occupied_by_other_key_conflicts(
    database, ledger, gallery, audit,
) -> None:
    """mutation_id 被其它 key 的请求占用 → mutation_id_conflict（零写入）。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    submitter.submit(_request())
    candidate = _request(context=_web_context(
        idempotency_key="idem-gallery-other",
        request_id="req-other",
    ))
    with pytest.raises(IdempotencyConflictError) as exc:
        submitter.submit(candidate)
    assert exc.value.details == {"reason": "mutation_id_conflict"}
    assert clock.calls == 1
    assert _counts(database) == _one_each()


def test_new_key_same_product_content_reuses_first_gallery_association(
    database, ledger, gallery, audit,
) -> None:
    """用户再次上传同一图片时，新幂等键仍复用素材身份并保留首份元数据。"""
    clock = _Clock(T0, T1)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    first = submitter.submit(_request())
    duplicate = _request(
        context=_web_context(idempotency_key="idem-gallery-new",
                             request_id="req-new"),
        mutation_id="mm-gallery-0200",
        basename="same-content-new-name.jpg",
    )

    result = submitter.submit(duplicate)

    assert result.mutation_id == "mm-gallery-0200"
    assert result.sha256 == first.sha256
    assert result.created_at == T1
    assert result.replayed is False
    assert clock.calls == 2
    assert _counts(database) == {
        "media_mutations": 2,
        "media_asset_facts": 1,
        "product_gallery_assets": 1,
        "audit_events": 2,
    }
    stored = gallery.get(PRODUCT_A, _sha_tag(1))
    assert stored is not None
    assert stored.basename == "foto-principal.jpg"
    assert stored.created_by == ACTOR_ALICE
    assert stored.created_at == T0


def test_same_product_content_fact_drift_under_new_key_rolls_back_everything(
    database, ledger, gallery, audit,
) -> None:
    """同 (product_key, sha256) 的新请求（新幂等键/新 mutation）在 Gallery 阶段
    内容事实冲突：稳定 ConflictError，且**整个事务回滚**（新 ledger/audit 行不留）。"""
    clock = _Clock(T0, T1)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    submitter.submit(_request())
    assert _counts(database) == _one_each()
    drifted = _request(
        context=_web_context(idempotency_key="idem-gallery-new",
                             request_id="req-new"),
        mutation_id="mm-gallery-0200",
        width=900,
    )
    with pytest.raises(ConflictError) as exc:
        submitter.submit(drifted)
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details == {"reason": "media_asset_fact_conflict"}
    assert clock.calls == 2  # 冲突尝试读到一次 clock（resolve miss 后、写入前）
    # 零半状态：四张表仍只有首次提交的单行。
    assert _counts(database) == _one_each()
    assert ledger.get_by_mutation_id("mm-gallery-0200") is None
    _assert_no_echo(exc.value, PRODUCT_A, _sha_tag(1), "foto-principal.jpg",
                    "otro-nombre.jpg", ACTOR_ALICE, "900")


# ================================================================ NEEDS_REVIEW / worker


def test_needs_review_replay_fails_closed(
    database, ledger, gallery, audit,
) -> None:
    """ledger 命中 NEEDS_REVIEW 终态：结果不表达复核状态 → 稳定
    InvalidStateError（replay_needs_review），不读 clock、零 Gallery/Audit 写入。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request()
    identity = MediaMutationIdentity.from_context(
        request.context,
        mutation_id=request.mutation_id,
        operation=GALLERY_REGISTER_OPERATION,
        action="register",
        request_fingerprint=module._derive_request_fingerprint(request),
        product_key=request.product_key,
        object_id=request.sha256,
    )
    conn = database.connect()
    try:
        with database.transaction(conn):
            ledger.insert_locked(
                conn,
                MediaMutationRecord(
                    identity=identity,
                    status=MutationStatus.NEEDS_REVIEW,
                    needs_review_reason="policy review",
                    occurred_at=T0,
                ),
            )
    finally:
        conn.close()
    assert _counts(database) == {"media_mutations": 1,
                                 "media_asset_facts": 0,
                                 "product_gallery_assets": 0,
                                 "audit_events": 0}
    retry = _request(context=_web_context(request_id="req-gallery-3"))
    with pytest.raises(InvalidStateError) as exc:
        submitter.submit(retry)
    assert exc.value.code is ErrorCode.INVALID_STATE
    assert exc.value.details == {"reason": "replay_needs_review"}
    assert clock.calls == 0  # fail-closed 不读 clock
    assert _counts(database) == {"media_mutations": 1,
                                 "media_asset_facts": 0,
                                 "product_gallery_assets": 0,
                                 "audit_events": 0}
    _assert_no_echo(exc.value, ACTOR_ALICE, PRODUCT_A, _sha_tag(1),
                    "idem-gallery-1", "policy review")


def test_worker_submit_derives_identity_and_audit_from_context(
    database, ledger, gallery, audit,
) -> None:
    """worker 来源：actor/triggered_by 进入 ledger 身份与 Audit；asset.created_by
    取 context.actor（system:media-job）。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request(context=_worker_context(),
                       mutation_id="mm-gallery-worker-1")
    result = submitter.submit(request)
    assert result.replayed is False
    record = ledger.get_by_mutation_id("mm-gallery-worker-1")
    assert record is not None
    assert record.identity.actor == "system:media-job"
    assert record.identity.source == "worker"
    assert record.identity.triggered_by == ACTOR_ALICE
    asset = gallery.get(PRODUCT_A, request.sha256)
    assert asset is not None and asset.created_by == "system:media-job"
    event_row = _rows(
        database,
        "SELECT actor, source, triggered_by, action, object_type, object_id"
        " FROM audit_events",
    ).pop()
    assert event_row["actor"] == "system:media-job"
    assert event_row["source"] == "worker"
    assert event_row["triggered_by"] == ACTOR_ALICE


def test_worker_same_job_retry_replays_but_different_triggered_by_conflicts(
    database, ledger, gallery, audit,
) -> None:
    """worker：同 job（actor/system 身份一致）仅 request_id 变化 → 重放；
    不同 triggered_by → 稳定冲突（request_id 放宽不改变冲突）。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request(context=_worker_context(),
                       mutation_id="mm-gallery-worker-2")
    submitter.submit(request)
    retry = _request(
        context=_worker_context(request_id="req-gallery-worker-2"),
        mutation_id="mm-gallery-worker-2")
    result = submitter.submit(retry)
    assert result.replayed is True
    assert clock.calls == 1
    assert _counts(database) == _one_each()
    # 不同发起用户（triggered_by 不同）→ 身份不同 → key 冲突。
    other_user = _request(
        context=_worker_context(triggered_by=ACTOR_BOB,
                                request_id="req-gallery-worker-3"),
        mutation_id="mm-gallery-worker-2")
    with pytest.raises(IdempotencyConflictError) as exc:
        submitter.submit(other_user)
    assert exc.value.details == {"reason": "idempotency_key_conflict"}
    assert clock.calls == 1
    assert _counts(database) == _one_each()


# ================================================================ 跨 Product 复用


def test_same_sha_across_products_reuses_single_facts_row(
    database, ledger, gallery, audit,
) -> None:
    """同一 sha256 内容跨 Product 登记：复用单份全局事实，各 Product 一条关联；
    ledger/audit 各自成行；事实创建时间保持首次。"""
    clock = _Clock(T0, T1)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request_a = _request()
    result_a = submitter.submit(request_a)
    assert result_a.replayed is False
    request_b = _request(
        context=_web_context(idempotency_key="idem-gallery-b",
                             request_id="req-gallery-b"),
        mutation_id="mm-gallery-b-1",
        product_key=PRODUCT_B,
        basename="foto-secundaria.jpg",
    )
    result_b = submitter.submit(request_b)
    assert result_b.replayed is False
    assert result_b.created_at == T1
    assert clock.calls == 2
    counts = _counts(database)
    assert counts["media_asset_facts"] == 1
    assert counts["product_gallery_assets"] == 2
    assert counts["media_mutations"] == 2
    assert counts["audit_events"] == 2
    asset_a = gallery.get(PRODUCT_A, _sha_tag(1))
    asset_b = gallery.get(PRODUCT_B, _sha_tag(1))
    assert asset_a is not None and asset_a.basename == "foto-principal.jpg"
    assert asset_b is not None and asset_b.basename == "foto-secundaria.jpg"
    facts = _rows(database, "SELECT created_at FROM media_asset_facts").pop()
    assert str(facts["created_at"]) == TS0


# ================================================================ 故障矩阵与回滚


def test_ledger_insert_sqlite_failure_maps_to_storage_failure_and_rolls_back(
    database, ledger, gallery, audit, monkeypatch,
) -> None:
    """ledger 阶段泄漏的 sqlite3 故障：提交器外层稳定映射（storage_failure），
    事务整体回滚零残留；故障解除后可成功提交。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    real_insert = ledger.insert_locked

    def failing_insert(conn, record):
        raise sqlite3.OperationalError("injected ledger failure")

    monkeypatch.setattr(ledger, "insert_locked", failing_insert)
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    assert clock.calls == 1  # resolve miss 后读到一次 clock 才到写入阶段
    assert _counts(database) == _zero_counts()
    _assert_no_echo(exc.value, PRODUCT_A, _sha_tag(1), ACTOR_ALICE,
                    database.path, "injected ledger failure", "OperationalError")
    monkeypatch.setattr(ledger, "insert_locked", real_insert)
    result = submitter.submit(_request())
    assert result.replayed is False
    assert _counts(database) == _one_each()


def test_gallery_register_failure_rolls_back_ledger_row(
    database, ledger, gallery, audit, monkeypatch,
) -> None:
    """gallery 阶段失败（稳定 storage_failure 透传）：此前已写入的 ledger 行在
    同一事务回滚 → 零半状态；故障解除后可成功提交。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    real_register = gallery.register_locked

    def failing_register(conn, asset):
        raise ConfigurationError(
            "gallery asset storage is not available",
            details={"reason": "storage_failure"},
        )

    monkeypatch.setattr(gallery, "register_locked", failing_register)
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.details == {"reason": "storage_failure"}
    assert _counts(database) == _zero_counts()
    assert ledger.get_by_mutation_id("mm-gallery-0001") is None
    monkeypatch.setattr(gallery, "register_locked", real_register)
    result = submitter.submit(_request())
    assert result.replayed is False
    assert _counts(database) == _one_each()


def test_audit_append_failure_rolls_back_ledger_and_gallery(
    database, ledger, gallery, audit, monkeypatch,
) -> None:
    """audit 阶段失败（最后一步；audit Repository 自身的稳定错误原样透传）：
    此前 ledger/gallery 行整体回滚 → 零半状态；故障解除后可成功提交。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    real_append = audit.append_locked

    def failing_append(conn, event):
        raise ConfigurationError(
            "audit storage is not available",
            details={"reason": "storage_unavailable"},
        )

    monkeypatch.setattr(audit, "append_locked", failing_append)
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_unavailable"}
    assert _counts(database) == _zero_counts()
    assert ledger.get_by_mutation_id("mm-gallery-0001") is None
    assert gallery.get(PRODUCT_A, _sha_tag(1)) is None
    monkeypatch.setattr(audit, "append_locked", real_append)
    result = submitter.submit(_request())
    assert result.replayed is False
    assert _counts(database) == _one_each()


def test_transaction_begin_failure_maps_to_storage_failure(
    database, ledger, gallery, audit, monkeypatch,
) -> None:
    """BEGIN IMMEDIATE 故障（锁/存储层）：稳定 storage_failure、零写入。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    _install_oneshot_sql_failure(monkeypatch, database, "BEGIN IMMEDIATE")
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    assert str(exc.value) == "gallery registration storage is not available"
    assert clock.calls == 0
    _assert_no_echo(exc.value, PRODUCT_A, _sha_tag(1), "BEGIN",
                    "IMMEDIATE", "injected")
    assert _counts(database) == _zero_counts()


def _install_commit_failure(monkeypatch, database: SQLiteDatabase) -> None:
    """把 ``SQLiteDatabase.transaction`` 替换为真实 BEGIN IMMEDIATE + 成功路径
    COMMIT 注入 sqlite3 故障（回滚后抛错）的上下文：验证提交器对外层 sqlite3
    故障的稳定映射与零残留。"""
    def failing_transaction(conn: sqlite3.Connection):
        class _FailingTransaction:
            def __enter__(self):
                if conn.in_transaction:
                    raise InvalidStateError(
                        "a transaction is already active on this connection",
                        details={"reason": "nested_transaction"},
                    )
                conn.execute("BEGIN IMMEDIATE")
                return self

            def __exit__(self, exc_type, exc, tb):
                if exc_type is None:
                    # 模拟 COMMIT 存储故障：不提交，回滚并抛 sqlite3 错误。
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise sqlite3.OperationalError("injected commit failure")
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                return False

        return _FailingTransaction()

    monkeypatch.setattr(database, "transaction", failing_transaction)


def test_transaction_commit_failure_rolls_back_and_maps_to_storage_failure(
    database, ledger, gallery, audit, monkeypatch,
) -> None:
    """COMMIT 故障：三类记录均已写入但事务未提交 → 回滚零残留并稳定映射
    （提交器外层 sqlite3 故障防护）。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    _install_commit_failure(monkeypatch, database)
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    assert _counts(database) == _zero_counts()
    monkeypatch.undo()
    result = submitter.submit(_request())
    assert result.replayed is False
    assert _counts(database) == _one_each()


# ================================================================ clock 非法


def test_clock_naive_fails_closed(
    database, ledger, gallery, audit,
) -> None:
    clock = lambda: dt.datetime(2026, 1, 1, 0, 0, 0)  # noqa: E731
    submitter = _submitter(database, ledger, gallery, audit, clock)
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "clock_naive"}
    assert str(exc.value) == "the gallery mutation clock is not usable"
    assert _counts(database) == _zero_counts()
    _assert_no_echo(exc.value, PRODUCT_A, _sha_tag(1), "2026")


def test_clock_non_datetime_fails_closed(
    database, ledger, gallery, audit,
) -> None:
    clock = lambda: "not-a-datetime"  # noqa: E731
    submitter = _submitter(database, ledger, gallery, audit, clock)
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.details == {"reason": "clock_invalid_type"}
    assert _counts(database) == _zero_counts()
    _assert_no_echo(exc.value, "not-a-datetime")


def test_clock_exception_fails_closed_and_never_echoes_detail(
    database, ledger, gallery, audit,
) -> None:
    def clock() -> dt.datetime:
        raise RuntimeError("secret-clock-detail")

    submitter = _submitter(database, ledger, gallery, audit, clock)
    with pytest.raises(ConfigurationError) as exc:
        submitter.submit(_request())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "clock_failure"}
    assert _counts(database) == _zero_counts()
    _assert_no_echo(exc.value, "secret-clock-detail", "RuntimeError")


# ================================================================ 并发

def test_concurrent_same_key_submit_has_single_effect(
    database, ledger, gallery, audit,
) -> None:
    """双线程并发提交同一请求：恰一个首次（replayed=False）、一个重放
    （replayed=True）；ledger/facts/assoc/audit 各一行、created_at 一致。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request()
    barrier = threading.Barrier(3)
    outcomes: list[Exception | None] = [None, None]
    results: list[GalleryRegistrationResult | None] = [None, None]
    lock = threading.Lock()

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            result = submitter.submit(request)
        except Exception as exc:  # noqa: BLE001
            with lock:
                outcomes[index] = exc
            return
        with lock:
            results[index] = result

    threads = [threading.Thread(target=worker, args=(0,)),
               threading.Thread(target=worker, args=(1,))]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=10)
    for thread in threads:
        thread.join(timeout=30)
    assert outcomes == [None, None]
    assert results[0] is not None and results[1] is not None
    flags = {result.replayed for result in results if result is not None}
    assert flags == {False, True}  # type: ignore[arg-type]
    assert results[0].created_at == results[1].created_at == T0  # type: ignore[union-attr]
    assert _counts(database) == _one_each()
    record = ledger.get_by_mutation_id(request.mutation_id)
    assert record is not None and record.occurred_at == T0


# ================================================================ Audit 内容


def test_audit_event_fields_and_summary_are_safe(
    database, ledger, gallery, audit,
) -> None:
    """Audit 事件：event_id 稳定派生；action/object_type/object_id/result/时间
    固定；change_summary 只含非敏感确定性事实（无 basename/路径/请求体）。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    request = _request()
    submitter.submit(request)
    event_id = module._audit_event_id(request.mutation_id)
    assert event_id.startswith("evt-")
    assert re.fullmatch(r"evt-[0-9a-f]{64}", event_id) is not None
    assert request.mutation_id not in event_id  # 不直接拼接动态 ID
    row = _rows(database,
                "SELECT * FROM audit_events WHERE event_id = ?",
                (event_id,))
    assert len(row) == 1
    event = row[0]
    assert event["actor"] == ACTOR_ALICE
    assert event["source"] == "web"
    assert event["request_id"] == "req-gallery-1"
    assert event["triggered_by"] is None
    assert event["action"] == "media.gallery.register"
    assert event["object_type"] == "gallery.asset"
    assert event["object_id"] == request.sha256
    assert event["result"] == AuditResult.SUCCESS.value
    assert event["reason"] is None
    assert str(event["occurred_at"]) == TS0
    summary = json.loads(event["change_summary"])
    assert summary == {
        "product_key": PRODUCT_A,
        "image_format": "jpeg",
        "width": 1200,
        "height": 1600,
        "byte_size": 8192,
    }
    summary_text = event["change_summary"]
    for banned in ("foto-principal", "basename", "jpeg\x00"):
        assert banned not in summary_text


def test_audit_event_id_is_stable_and_scoped_by_mutation(
    database, ledger, gallery, audit,
) -> None:
    """同一 mutation 重放不追加事件；不同 mutation 派生不同 event_id。"""
    clock = _Clock(T0)
    submitter = _submitter(database, ledger, gallery, audit, clock)
    submitter.submit(_request())
    submitter.submit(_request())
    assert _counts(database)["audit_events"] == 1
    other = _request(context=_web_context(idempotency_key="idem-gallery-c",
                                          request_id="req-c"),
                     mutation_id="mm-gallery-c-1",
                     sha256=_sha_tag(3))
    submitter.submit(other)
    assert _counts(database)["audit_events"] == 2
    ids = {str(r["event_id"]) for r in _rows(database,
                                             "SELECT event_id FROM audit_events")}
    assert module._audit_event_id("mm-gallery-0001") in ids
    assert module._audit_event_id("mm-gallery-c-1") in ids
    assert module._audit_event_id("mm-gallery-0001") != \
        module._audit_event_id("mm-gallery-c-1")


# ================================================================ 指纹派生


def test_fingerprint_ignores_context_mutation_and_request_fields() -> None:
    """指纹语义只含固定 operation/product/sha/basename/格式/尺寸/字节数：
    mutation_id、actor/source/triggered_by、request_id、idempotency_key 等变化
    不改变指纹。"""
    base = _request()
    reference = module._derive_request_fingerprint(base)
    assert re.fullmatch(r"[0-9a-f]{64}", reference)
    for overrides in (
        {"mutation_id": "mm-gallery-9999"},
        {"context": _web_context(actor=ACTOR_BOB)},
        {"context": _web_context(source=Source.CLI)},
        {"context": _web_context(triggered_by=ACTOR_BOB)},
        {"context": _web_context(request_id="req-other")},
        {"context": _web_context(request_id=None)},
        {"context": _web_context(idempotency_key="idem-other")},
        {"context": _worker_context()},
    ):
        assert module._derive_request_fingerprint(
            _request(**overrides)) == reference


def test_fingerprint_changes_when_semantic_fields_change() -> None:
    """任一登记语义字段变化 → 指纹变化（重放判定依赖该区分）。"""
    base = _request()
    reference = module._derive_request_fingerprint(base)
    for overrides in (
        {"product_key": PRODUCT_B},
        {"sha256": _sha_tag(2)},
        {"basename": "otro-nombre.jpg"},
        {"image_format": "png"},
        {"width": 900},
        {"height": 2000},
        {"byte_size": 12345},
    ):
        other = _request(**overrides)
        assert other != base  # DTO 全等严格区分
        assert module._derive_request_fingerprint(other) != reference


def test_fingerprint_derivation_is_deterministic() -> None:
    first = module._derive_request_fingerprint(_request())
    second = module._derive_request_fingerprint(_request())
    assert first == second
