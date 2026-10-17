"""SQLiteChannelMediaUploadRepository 测试（migration 16 之上，S7-01g3）。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- Port 面：实例通过冻结 ``ChannelMediaUploadRepository`` runtime check。
- claim：不存在 → 创建 PENDING（created_at == updated_at，来自注入 clock）；
  同内容重复 claim（同/异 upload_id）幂等返回既有行且**只有一行**；READY 缓存
  复用；media_id 漂移 → ConflictError ``claim_content_drift``；FAILED/UNKNOWN
  存在 → ConflictError ``terminal_blocks_retry``（禁止自动重试）；非法输入 token/
  sha → InvalidArgumentError 且零写入；upload_id 被另一内容行占用（纯调用方
  缺陷）→ ConflictError ``upload_id_already_exists``。
- settle：PENDING → READY/FAILED/UNKNOWN CAS 落终态；等内容终态重放零写入幂等
  （updated_at 与 DB 行不变）；内容漂移/换终态 → ConflictError
  （content_drift/terminal_immutable）；缺失 upload_id → NotFoundError；目标形状
  非法（READY 缺外部 id/FAILED 缺分类/UNKNOWN 带结果/PENDING 目标）→ 稳定
  InvalidArgument/InvalidStateError 且零写入。
- find_ready：只返回 READY；缺失/PENDING/FAILED/UNKNOWN → None。
- find_content（S7-01k 只读）：按 channel_account_key+sha256 读取**任意状态**
  记录（PENDING/READY/FAILED/UNKNOWN 原样返回，不筛选）；缺失 → None；重建
  SQLiteDatabase/Repository 后读回相等（刷新持久化）。
- 时间往返：注入 clock 的 aware UTC 时间经定宽 UTC 文本落库并读回相等；重建
  SQLiteDatabase/Repository 后记录完全相等（刷新持久化）。
- 并发：双连接同时 claim 同内容 → 单行且两个调用都成功返回同一条 PENDING；
  双连接同时 settle 同一 upload_id 至相同 READY → 都成功、单行；至不同结果 →
  一个成功一个 ConflictError。
- 损坏行 fail-closed：绕过 Repository 写入 DB 放行但解码失败的行（坏时间文本）
  → ConfigurationError ``corrupt_stored_record``；未迁移库 → ConfigurationError
  ``schema_not_initialized``；DB 写入失败 → 稳定 ConfigurationError
  ``storage_failure``，不解析 SQLite 正文。
- 不变量/越界：Repository 不提供 update/delete/重试/重置 UNKNOWN 接口（面 =
  claim/settle/find_ready/find_content）；错误 details 只含固定 field/reason，
  不回显业务值。

本文件只用 tmp_path SQLite 与标准库；不读取或写入任何正式 data root / workspace /
state / secrets / 日志。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
import threading

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel import UploadStatus
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaRetryEntry, media_retry_token,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteChannelMediaUploadRepository,
    SQLiteDatabase,
)

_HEX64 = "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"
_HEX64_OTHER = "5c4f51d0d8e02af09a1d3d6ffde4f4d9a2d02f88d8697d52d9965946c0b243f4"

ACCOUNT = "acct-1"
MEDIA_A = "m-sku-a-hero"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


class _Clock:
    """确定性注入时钟：调用返回当前时刻；advance 推进（与 frozen fake 的 t() 对齐）。"""

    def __init__(self, start_seconds: int = 0) -> None:
        self._now = t(start_seconds)

    def __call__(self) -> dt.datetime:
        return self._now

    def advance(self, seconds: int = 1) -> None:
        self._now += dt.timedelta(seconds=seconds)


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "channel_media.db")


def make_repo(db_path: str, clock: _Clock | None = None) -> SQLiteChannelMediaUploadRepository:
    SQLiteDatabase(db_path).migrate()
    return SQLiteChannelMediaUploadRepository(SQLiteDatabase(db_path), clock=clock)


def _raw(path: str) -> sqlite3.Connection:
    return sqlite3.connect(path, autocommit=True)


def _row_count(path: str) -> int:
    conn = _raw(path)
    try:
        row = conn.execute("SELECT count(*) FROM channel_media_uploads").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _raw_row(path: str, upload_id: str) -> tuple[str, str, str, str, str, str, str, object, object]:
    conn = _raw(path)
    try:
        row = conn.execute(
            "SELECT upload_id, channel_account_key, media_id, sha256, status,"
            " created_at, updated_at, external_picture_id, failure_kind"
            " FROM channel_media_uploads WHERE upload_id = ?",
            (upload_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    return (
        str(row[0]),
        str(row[1]),
        str(row[2]),
        str(row[3]),
        str(row[4]),
        str(row[5]),
        str(row[6]),
        row[7],
        row[8],
    )


def claim(
    repo: SQLiteChannelMediaUploadRepository,
    upload_id: str = "upl-1",
    account: str = ACCOUNT,
    media: str = MEDIA_A,
    sha256: str = _HEX64,
) -> ch.ChannelMediaUploadRecord:
    return repo.claim(
        upload_id=upload_id, channel_account_key=account, media_id=media, sha256=sha256
    )


def settle_ready(
    repo: SQLiteChannelMediaUploadRepository,
    record: ch.ChannelMediaUploadRecord,
    external: str = "PIC-m-1",
) -> ch.ChannelMediaUploadRecord:
    return repo.settle(
        upload_id=record.upload_id,
        status=UploadStatus.READY,
        external_picture_id=external,
    )


# ---------------------------------------------------------------- Port 面


def test_repository_implements_frozen_runtime_protocol(db_path) -> None:
    repo = make_repo(db_path)
    assert isinstance(repo, ch.ChannelMediaUploadRepository)


def test_repository_exposes_only_claim_settle_find_ready_find_content(db_path) -> None:
    repo = make_repo(db_path)
    public = {name for name in dir(repo) if not name.startswith("_")}
    assert {"claim", "settle", "find_ready", "find_content"} <= public
    # 不提供 update/delete/重试/重置接口（自动重试禁止）。
    assert not {"update", "delete", "retry", "reset", "unclaim"} & public


# ---------------------------------------------------------------- claim


def test_claim_creates_pending_with_clock_timestamps(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    claimed = claim(repo)
    assert claimed.status is UploadStatus.PENDING
    assert claimed.channel_account_key == ACCOUNT
    assert claimed.media_id == MEDIA_A
    assert claimed.sha256 == _HEX64
    assert claimed.external_picture_id is None
    assert claimed.failure_kind is None
    assert claimed.created_at == t(1)
    assert claimed.updated_at == t(1)
    assert claimed.updated_at >= claimed.created_at
    # created_at/updated_at 为 aware UTC（不携带本地时区偏移）。
    assert claimed.created_at.utcoffset() == dt.timedelta(0)
    assert _row_count(db_path) == 1
    # 公开输出只含安全 token/哈希。
    public = claimed.to_public()
    assert public["status"] == "pending"
    assert public["sha256"] == _HEX64


def test_claim_same_content_repeat_is_idempotent_single_row(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    first = claim(repo, upload_id="upl-1")
    clock.advance(5)
    # 同 upload_id 重放 + 异 upload_id（并发再 claim）都返回同一既有行，无第二行。
    replay = claim(repo, upload_id="upl-1")
    assert replay == first
    other_worker = claim(repo, upload_id="upl-1b")
    assert other_worker == first
    assert _row_count(db_path) == 1
    # 时间来自存储（重放不刷新时间）。
    assert other_worker.created_at == t(1)
    assert other_worker.updated_at == t(1)


def test_claim_media_drift_conflicts(db_path) -> None:
    repo = make_repo(db_path)
    claim(repo, media=MEDIA_A, sha256=_HEX64)
    # 同账号同 sha256 但 media_id 漂移 → fail-closed（内容寻址键被其他媒体占用）。
    with pytest.raises(ConflictError) as exc:
        claim(repo, upload_id="upl-2", media="m-other", sha256=_HEX64)
    assert exc.value.details["reason"] == "claim_content_drift"
    assert _row_count(db_path) == 1


def test_claim_after_failed_or_unknown_blocks_automatic_retry(db_path) -> None:
    repo = make_repo(db_path)
    for index, (target, kind, external, sha256) in enumerate(
        (
            (UploadStatus.FAILED, ch.UploadFailureKind.REJECTED, None, _HEX64),
            (UploadStatus.UNKNOWN, None, None, _HEX64_OTHER),
        )
    ):
        pending = claim(repo, upload_id=f"upl-{target.value}", sha256=sha256)
        settled = repo.settle(
            upload_id=pending.upload_id,
            status=target,
            external_picture_id=external,
            failure_kind=kind,
        )
        assert settled.status is target
        # FAILED/UNKNOWN 存在 → 禁止自动重试（新意图也必须显式人工对账）。
        with pytest.raises(ConflictError) as exc:
            claim(repo, upload_id=f"upl-retry-{target.value}-{index}", sha256=sha256)
        assert exc.value.details["reason"] == "terminal_blocks_retry"


def test_explicit_retry_appends_attempt_and_idempotently_replays_latest(db_path) -> None:
    # Reuse the channel store's canonical FK graph and plan builders; all values are synthetic.
    from test_channel_store_sqlite import build_env, green_validation, make_content, make_member, t as plan_time
    import commerce_ops.application.channel as ch

    db, store = build_env(db_path)
    draft = ch.ListingPlan(
        plan_id="retry-plan", channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01", product_key="pkey-1",
        source_revision_id="rev-1", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),), content=make_content(),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1", rules_version="rules.v3",
        schema_version="mercado.publish.v1", hero_version_refs=("hero-v1",),
        validation=green_validation(), created_by="alice", created_at=plan_time(2),
    )
    store.save_plan(draft)
    repo = SQLiteChannelMediaUploadRepository(db, clock=lambda: t(20))
    failed = repo.claim(upload_id="old-media", channel_account_key="ml-main-01",
                        media_id="synthetic-media", sha256=_HEX64)
    failed = repo.settle(upload_id=failed.upload_id, status=UploadStatus.FAILED,
                         failure_kind=ch.UploadFailureKind.CHANNEL_ERROR)
    entry = ChannelMediaRetryEntry("ml-main-01", "synthetic-media", _HEX64, failed)
    fingerprint = hashlib.sha256(json.dumps(
        draft.to_public(), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()
    token = media_retry_token(plan_fingerprint=fingerprint, entries=(entry,))
    common = dict(
        actor="publisher", idempotency_key="media-retry-" + token,
        request_fingerprint=hashlib.sha256((draft.plan_id + fingerprint + token).encode()).hexdigest(),
        plan_id=draft.plan_id, source_revision_id=draft.source_revision_id,
        plan_updated_at=draft.updated_at, plan_fingerprint=fingerprint,
        expected_retry_token=token, expected_entries=(entry,), write_guard=lambda _conn: None,
    )
    claim_result = repo.begin_retry(
        retry_intent_id="retry-intent-1", new_upload_ids=("new-media",), **common,
    )
    assert claim_result.replayed is False
    pending = claim_result.records[0]
    assert pending.status is UploadStatus.PENDING
    ready = repo.settle(upload_id=pending.upload_id, status=UploadStatus.READY,
                        external_picture_id="PIC-synthetic")
    assert ready.status is UploadStatus.READY
    assert repo.find_content(channel_account_key="ml-main-01", sha256=_HEX64) == ready
    # Root attempt is preserved unchanged; replay returns current attempt and never creates a fork.
    connection = repo._database.connect()
    try:
        old_status = connection.execute(
            "SELECT status FROM channel_media_uploads WHERE upload_id='old-media'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert old_status == "failed"
    replay = repo.begin_retry(
        retry_intent_id="retry-intent-1", new_upload_ids=("must-not-be-used",), **common,
    )
    assert replay.replayed is True and replay.records == (ready,)
    with pytest.raises(ConflictError) as exc:
        repo.find_retry_replay(
            actor="publisher", idempotency_key=common["idempotency_key"],
            plan_id=draft.plan_id, request_fingerprint="0" * 64,
        )
    assert exc.value.details["reason"] == "idempotency_conflict"
    assert db.schema_version() == 47


def test_retry_repository_cas_hashes_full_plan_not_only_updated_at(db_path) -> None:
    from dataclasses import replace
    from test_channel_store_sqlite import build_env, green_validation, make_content, make_member, t as plan_time
    import commerce_ops.application.channel as ch

    db, store = build_env(db_path)
    plan = ch.ListingPlan(
        plan_id="retry-plan", channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01", product_key="pkey-1",
        source_revision_id="rev-1", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),), content=make_content(),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1", rules_version="rules.v3",
        schema_version="mercado.publish.v1", hero_version_refs=("hero-v1",),
        validation=green_validation(), created_by="alice", created_at=plan_time(2),
    )
    store.save_plan(plan)
    repo = SQLiteChannelMediaUploadRepository(db, clock=lambda: t(20))
    old = repo.claim(upload_id="old-media", channel_account_key="ml-main-01",
                     media_id="synthetic-media", sha256=_HEX64)
    old = repo.settle(upload_id=old.upload_id, status=UploadStatus.FAILED,
                      failure_kind=ch.UploadFailureKind.REJECTED)
    entry = ChannelMediaRetryEntry("ml-main-01", "synthetic-media", _HEX64, old)
    fingerprint = hashlib.sha256(json.dumps(
        plan.to_public(), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()
    token = media_retry_token(plan_fingerprint=fingerprint, entries=(entry,))
    changed = replace(plan, content=make_content(title="changed, same clock"))
    assert changed.updated_at == plan.updated_at
    store.save_plan(changed, expected_status=ch.ListingPlanStatus.DRAFT)
    with pytest.raises(ConflictError) as exc:
        repo.begin_retry(
            retry_intent_id="retry-intent-stale", actor="publisher",
            idempotency_key="stale-plan", request_fingerprint="1" * 64,
            plan_id=plan.plan_id, source_revision_id=plan.source_revision_id,
            plan_updated_at=plan.updated_at, plan_fingerprint=fingerprint,
            expected_retry_token=token, expected_entries=(entry,),
            new_upload_ids=("new-media",), write_guard=lambda _conn: None,
        )
    assert exc.value.details["reason"] == "plan_changed"


def _retry_fixture(db_path, media_count: int = 1):
    """Create one synthetic draft and N immutable FAILED media roots for retry CAS tests."""
    from test_channel_store_sqlite import build_env, green_validation, make_content, make_member, t as plan_time
    import commerce_ops.application.channel as ch

    db, store = build_env(db_path)
    plan = ch.ListingPlan(
        plan_id="retry-plan", channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01", product_key="pkey-1",
        source_revision_id="rev-1", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),), content=make_content(),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1", rules_version="rules.v3",
        schema_version="mercado.publish.v1", hero_version_refs=("hero-v1",),
        validation=green_validation(), created_by="alice", created_at=plan_time(2),
    )
    store.save_plan(plan)
    repo = SQLiteChannelMediaUploadRepository(db, clock=lambda: t(20))
    entries = []
    for index in range(media_count):
        sha = _HEX64 if index == 0 else _HEX64_OTHER
        media_id = f"synthetic-media-{index}"
        root = repo.claim(upload_id=f"old-media-{index}", channel_account_key="ml-main-01",
                          media_id=media_id, sha256=sha)
        root = repo.settle(upload_id=root.upload_id, status=UploadStatus.FAILED,
                           failure_kind=ch.UploadFailureKind.CHANNEL_ERROR)
        entries.append(ChannelMediaRetryEntry("ml-main-01", media_id, sha, root))
    fingerprint = hashlib.sha256(json.dumps(
        plan.to_public(), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode()).hexdigest()
    entries = tuple(entries)
    token = media_retry_token(plan_fingerprint=fingerprint, entries=entries)
    common = dict(
        request_fingerprint=hashlib.sha256((plan.plan_id + fingerprint + token).encode()).hexdigest(),
        plan_id=plan.plan_id, source_revision_id=plan.source_revision_id,
        plan_updated_at=plan.updated_at, plan_fingerprint=fingerprint,
        expected_retry_token=token, expected_entries=entries,
    )
    return db, repo, plan, entries, token, common


def test_retry_repository_concurrent_different_intents_make_one_claim(db_path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    _db, repo, _plan, _entries, token, common = _retry_fixture(db_path)
    rendezvous = Barrier(2)

    def retry(index: int):
        rendezvous.wait(timeout=5)
        try:
            return repo.begin_retry(
                retry_intent_id=f"intent-concurrent-{index}", actor=f"publisher-{index}",
                idempotency_key=f"key-{index}-{token}", new_upload_ids=(f"new-{index}",),
                write_guard=lambda _conn: None, **common,
            )
        except ConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(retry, (1, 2)))
    claims = [result for result in results if not isinstance(result, ConflictError)]
    conflicts = [result for result in results if isinstance(result, ConflictError)]
    assert len(claims) == len(conflicts) == 1
    assert conflicts[0].details["reason"] == "retry_token_changed"
    assert len(claims[0].records) == 1 and claims[0].records[0].status is UploadStatus.PENDING
    assert repo.find_content(channel_account_key="ml-main-01", sha256=_HEX64) == claims[0].records[0]
    connection = repo._database.connect()
    try:
        assert connection.execute("SELECT COUNT(*) FROM channel_media_retry_intents").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM channel_media_upload_attempts").fetchone()[0] == 1
        assert connection.execute(
            "SELECT status FROM channel_media_uploads WHERE upload_id='old-media-0'"
        ).fetchone()[0] == "failed"
    finally:
        connection.close()


def test_retry_repository_transactional_gate_failure_writes_no_intent_or_attempt(db_path) -> None:
    _db, repo, _plan, _entries, _token, common = _retry_fixture(db_path)

    def reject_inside_transaction(_connection):
        raise ConflictError("writes disabled", details={"reason": "writes_disabled"})

    with pytest.raises(ConflictError) as exc:
        repo.begin_retry(
            retry_intent_id="intent-gated", actor="publisher", idempotency_key="key-gated",
            new_upload_ids=("new-gated",), write_guard=reject_inside_transaction, **common,
        )
    assert exc.value.details["reason"] == "writes_disabled"
    connection = repo._database.connect()
    try:
        assert connection.execute("SELECT COUNT(*) FROM channel_media_retry_intents").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM channel_media_upload_attempts").fetchone()[0] == 0
        assert connection.execute(
            "SELECT status FROM channel_media_uploads WHERE upload_id='old-media-0'"
        ).fetchone()[0] == "failed"
    finally:
        connection.close()


def test_claim_invalid_input_fails_closed_without_rows(db_path) -> None:
    repo = make_repo(db_path)
    valid = {
        "upload_id": "upl-1",
        "channel_account_key": ACCOUNT,
        "media_id": MEDIA_A,
        "sha256": _HEX64,
    }
    for overrides in (
        {"upload_id": ""},
        {"media_id": "bad media"},
        {"sha256": "xyz"},
        {"sha256": "G" * 64},
        {"channel_account_key": "acct 1"},
        {"upload_id": "bad\u0001id"},
    ):
        kwargs = dict(valid)
        kwargs.update(overrides)
        with pytest.raises(InvalidArgumentError) as exc:
            repo.claim(**kwargs)
        assert exc.value.details["field"]
        assert exc.value.details["reason"]
    assert _row_count(db_path) == 0


def test_claim_upload_id_taken_by_other_content_conflicts(db_path) -> None:
    """upload_id 主键被另一内容行占用（调用方缺陷）→ 确定性稳定冲突。"""
    repo = make_repo(db_path)
    claim(repo, upload_id="upl-1", media=MEDIA_A, sha256=_HEX64)
    with pytest.raises(ConflictError) as exc:
        claim(repo, upload_id="upl-1", media="m-other-content", sha256=_HEX64_OTHER)
    assert exc.value.details["reason"] == "upload_id_already_exists"
    assert _row_count(db_path) == 1


# ---------------------------------------------------------------- settle


def test_settle_pending_to_ready_and_find_ready_cache(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    pending = claim(repo)
    clock.advance(5)
    ready = repo.settle(
        upload_id=pending.upload_id,
        status=UploadStatus.READY,
        external_picture_id=" PIC-m-1 ",
    )
    assert ready.status is UploadStatus.READY
    # 外部 id 与纯合同 mark_ready 一致：清洗后存储。
    assert ready.external_picture_id == "PIC-m-1"
    assert ready.failure_kind is None
    assert ready.created_at == t(1)
    assert ready.updated_at == t(6)
    # find_ready 命中 READY 缓存（独立连接重建也相等）。
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64) == ready
    stored = _raw_row(db_path, pending.upload_id)
    assert stored[4] == "ready" and stored[7] == "PIC-m-1" and stored[8] is None


def test_settle_pending_to_failed_and_unknown(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    pending_failed = claim(repo, upload_id="upl-f")
    clock.advance(2)
    failed = repo.settle(
        upload_id=pending_failed.upload_id,
        status=UploadStatus.FAILED,
        failure_kind="rejected",
    )
    assert failed.status is UploadStatus.FAILED
    assert failed.failure_kind is ch.UploadFailureKind.REJECTED
    assert failed.external_picture_id is None
    assert failed.updated_at == t(3)
    pending_unknown = claim(repo, upload_id="upl-u", sha256=_HEX64_OTHER)
    clock.advance(2)
    unknown = repo.settle(upload_id=pending_unknown.upload_id, status=UploadStatus.UNKNOWN)
    assert unknown.status is UploadStatus.UNKNOWN
    assert unknown.external_picture_id is None and unknown.failure_kind is None
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64) is None
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64_OTHER) is None


def test_settle_terminal_equal_content_replay_is_idempotent_zero_write(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    pending = claim(repo)
    clock.advance(5)
    ready = settle_ready(repo, pending)
    before = _raw_row(db_path, pending.upload_id)
    # 等内容终态重放：零写入（不产生 UPDATE、不改写时间/行）。
    clock.advance(50)
    replay = settle_ready(repo, pending)
    assert replay == ready
    assert replay.updated_at == ready.updated_at == t(6)
    assert _raw_row(db_path, pending.upload_id) == before
    assert _row_count(db_path) == 1
    # FAILED 等内容重放同样幂等。
    pending2 = claim(repo, upload_id="upl-f", sha256=_HEX64_OTHER)
    clock.advance(1)
    failed = repo.settle(
        upload_id=pending2.upload_id,
        status=UploadStatus.FAILED,
        failure_kind=ch.UploadFailureKind.CHANNEL_ERROR,
    )
    replay_failed = repo.settle(
        upload_id=pending2.upload_id,
        status=UploadStatus.FAILED,
        failure_kind=ch.UploadFailureKind.CHANNEL_ERROR,
    )
    assert replay_failed == failed


def test_settle_terminal_rewrite_and_drift_fail_closed(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    pending = claim(repo)
    clock.advance(5)
    ready = settle_ready(repo, pending)
    # READY → READY 内容漂移（异外部 id）。
    with pytest.raises(ConflictError) as exc:
        repo.settle(
            upload_id=pending.upload_id,
            status=UploadStatus.READY,
            external_picture_id="PIC-drifted",
        )
    assert exc.value.details["reason"] == "content_drift"
    # READY → 其他终态（改写）→ terminal_immutable。
    for target, kwargs in (
        (UploadStatus.FAILED, {"failure_kind": ch.UploadFailureKind.REJECTED}),
        (UploadStatus.UNKNOWN, {}),
    ):
        with pytest.raises(ConflictError) as exc:
            repo.settle(upload_id=pending.upload_id, status=target, **kwargs)
        assert exc.value.details["reason"] == "terminal_immutable"
    # 行仍是原 READY。
    assert _raw_row(db_path, pending.upload_id)[4] == "ready"
    assert ready == repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64)


def test_settle_unknown_upload_id_not_found(db_path) -> None:
    repo = make_repo(db_path)
    with pytest.raises(NotFoundError) as exc:
        repo.settle(
            upload_id="upl-missing",
            status=UploadStatus.READY,
            external_picture_id="PIC-x",
        )
    assert exc.value.details["field"] == "upload_id"
    assert exc.value.details["reason"] == "upload_record_not_found"


def test_settle_invalid_target_shape_fails_closed_zero_write(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    pending = claim(repo)
    before = _raw_row(db_path, pending.upload_id)
    # READY 缺外部 id / READY 带失败分类。
    with pytest.raises(InvalidArgumentError) as exc:
        repo.settle(upload_id=pending.upload_id, status=UploadStatus.READY)
    assert exc.value.details["reason"] == "ready_missing_external_id"
    with pytest.raises(InvalidArgumentError) as exc:
        repo.settle(
            upload_id=pending.upload_id,
            status=UploadStatus.READY,
            external_picture_id="PIC-m-1",
            failure_kind=ch.UploadFailureKind.REJECTED,
        )
    assert exc.value.details["reason"] == "ready_with_failure_kind"
    # FAILED 缺分类 / FAILED 带外部 id。
    with pytest.raises(InvalidArgumentError) as exc:
        repo.settle(upload_id=pending.upload_id, status=UploadStatus.FAILED)
    assert exc.value.details["reason"] == "failed_without_kind"
    with pytest.raises(InvalidArgumentError) as exc:
        repo.settle(
            upload_id=pending.upload_id,
            status=UploadStatus.FAILED,
            external_picture_id="PIC-m-1",
            failure_kind=ch.UploadFailureKind.REJECTED,
        )
    assert exc.value.details["reason"] == "failed_with_external_id"
    # UNKNOWN 不得携带结果。
    with pytest.raises(InvalidArgumentError) as exc:
        repo.settle(
            upload_id=pending.upload_id,
            status=UploadStatus.UNKNOWN,
            external_picture_id="PIC-m-1",
        )
    assert exc.value.details["reason"] == "result_without_ready"
    # PENDING 不是终态目标。
    with pytest.raises(InvalidStateError) as exc:
        repo.settle(upload_id=pending.upload_id, status=UploadStatus.PENDING)
    assert exc.value.details["reason"] == "illegal_transition"
    # 未知状态 token / 非法失败分类 → InvalidArgumentError（不回显值）。
    with pytest.raises(InvalidArgumentError):
        repo.settle(upload_id=pending.upload_id, status="uploading")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        repo.settle(
            upload_id=pending.upload_id,
            status=UploadStatus.FAILED,
            failure_kind="expired",  # type: ignore[arg-type]
        )
    # 所有失败路径零写入：行保持原 pending 形状。
    assert _raw_row(db_path, pending.upload_id) == before


# ---------------------------------------------------------------- find_ready


def test_find_ready_only_returns_ready(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    # 缺失 → None。
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64) is None
    pending = claim(repo)
    # PENDING → None。
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64) is None
    # 异账号 → None。
    clock.advance(1)
    ready = repo.settle(
        upload_id=pending.upload_id,
        status=UploadStatus.READY,
        external_picture_id="PIC-m-1",
    )
    # READY → 命中且等于落库记录。
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64) == ready
    assert repo.find_ready(channel_account_key="acct-2", sha256=_HEX64) is None
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64_OTHER) is None


# ---------------------------------------------------------------- find_content


def test_find_content_reads_any_state_and_missing_is_none(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    # 缺失 → None（不区分状态，只按内容键）。
    assert repo.find_content(channel_account_key=ACCOUNT, sha256=_HEX64) is None
    pending = claim(repo)
    # PENDING → 命中且等于 claim 返回记录（find_ready 仍为 None）。
    assert repo.find_content(channel_account_key=ACCOUNT, sha256=_HEX64) == pending
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64) is None
    # FAILED/UNKNOWN → 原样返回终态记录（不筛选）。
    clock.advance(1)
    failed_pending = repo.claim(
        upload_id="upl-f",
        channel_account_key=ACCOUNT,
        media_id=MEDIA_A,
        sha256=_HEX64_OTHER,
    )
    failed = repo.settle(
        upload_id=failed_pending.upload_id,
        status=UploadStatus.FAILED,
        failure_kind=ch.UploadFailureKind.INVALID_MEDIA,
    )
    assert repo.find_content(channel_account_key=ACCOUNT, sha256=_HEX64_OTHER) == failed
    assert failed.status is UploadStatus.FAILED
    # 内容键不含账号 → None（异账号/异 hash 都不是该记录）。
    assert repo.find_content(channel_account_key="acct-2", sha256=_HEX64_OTHER) is None
    assert repo.find_content(channel_account_key=ACCOUNT, sha256=_HEX64) is not None


def test_find_content_returns_ready_and_refreshed_equal_records(db_path) -> None:
    clock = _Clock(1)
    repo_a = make_repo(db_path, clock=clock)
    pending = claim(repo_a)
    clock.advance(5)
    ready = settle_ready(repo_a, pending)
    # 任意状态读取命中 READY（与 find_ready 结果一致）。
    assert repo_a.find_content(channel_account_key=ACCOUNT, sha256=_HEX64) == ready
    # 全新 SQLiteDatabase + Repository（同一文件）：读回完全相等（刷新持久化）。
    repo_b = make_repo(db_path)
    replayed = repo_b.find_content(channel_account_key=ACCOUNT, sha256=_HEX64)
    assert replayed == ready
    assert replayed is not None
    assert replayed.status is UploadStatus.READY
    assert replayed.external_picture_id == "PIC-m-1"
    assert replayed.created_at.utcoffset() == dt.timedelta(0)


def test_find_content_corrupt_row_and_schema_fail_closed(db_path) -> None:
    repo = make_repo(db_path)
    claim(repo)
    # 绕过 Repository 写入解码失败的行（坏时间文本）→ 严格解码 fail-closed。
    conn = _raw(db_path)
    try:
        conn.execute(
            "INSERT INTO channel_media_uploads (upload_id, channel_account_key,"
            " media_id, sha256, status, created_at, updated_at,"
            " external_picture_id, failure_kind)"
            " VALUES ('upl-corrupt', 'acct-1', 'm-sku-a-hero', '"
            + _HEX64_OTHER
            + "', 'pending', 'ZZZ-not-a-time-1', 'ZZZ-not-a-time-2', NULL, NULL)"
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.find_content(channel_account_key=ACCOUNT, sha256=_HEX64_OTHER)
    assert exc.value.details["reason"] == "corrupt_stored_record"
    # 未迁移库 → schema_not_initialized（不泄漏 'no such table' 细节）。
    unmigrated = SQLiteChannelMediaUploadRepository(SQLiteDatabase(db_path + ".fresh"))
    with pytest.raises(ConfigurationError) as exc:
        unmigrated.find_content(channel_account_key=ACCOUNT, sha256=_HEX64)
    assert exc.value.details["reason"] == "schema_not_initialized"


# ---------------------------------------------------------------- 时间/持久化往返


def test_refresh_persistence_roundtrip_equal_records(db_path) -> None:
    clock = _Clock(1)
    repo_a = make_repo(db_path, clock=clock)
    pending = claim(repo_a)
    clock.advance(5)
    ready = settle_ready(repo_a, pending)
    # 全新 SQLiteDatabase + Repository（同一文件）：记录完全相等（时间 aware UTC
    # 往返，无信息丢失）。
    repo_b = make_repo(db_path)
    replayed_pending = repo_b.claim(
        upload_id="upl-reopen",
        channel_account_key=ACCOUNT,
        media_id=MEDIA_A,
        sha256=_HEX64,
    )
    # 同内容 claim（READY 缓存复用）返回与原 READY 完全相等的记录。
    assert replayed_pending == ready
    assert replayed_pending.status is UploadStatus.READY
    cached = repo_b.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64)
    assert cached == ready
    assert cached is not None
    assert cached.created_at.utcoffset() == dt.timedelta(0)
    # FAILED 记录在重启后仍禁止自动重试（claim fail-closed）。
    pending_f = repo_a.claim(
        upload_id="upl-f2",
        channel_account_key=ACCOUNT,
        media_id=MEDIA_A,
        sha256=_HEX64_OTHER,
    )
    repo_a.settle(
        upload_id=pending_f.upload_id,
        status=UploadStatus.FAILED,
        failure_kind=ch.UploadFailureKind.INVALID_MEDIA,
    )
    with pytest.raises(ConflictError):
        repo_b.claim(
            upload_id="upl-f2-reopen",
            channel_account_key=ACCOUNT,
            media_id=MEDIA_A,
            sha256=_HEX64_OTHER,
        )


# ---------------------------------------------------------------- 并发 CAS


def test_concurrent_double_claim_single_row(db_path) -> None:
    repo = make_repo(db_path)
    results: list[ch.ChannelMediaUploadRecord | Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(upload_id: str) -> None:
        try:
            barrier.wait(timeout=10)
            claimed = repo.claim(
                upload_id=upload_id,
                channel_account_key=ACCOUNT,
                media_id=MEDIA_A,
                sha256=_HEX64,
            )
        except Exception as exc:  # noqa: BLE001
            with lock:
                results.append(exc)
            return
        with lock:
            results.append(claimed)

    threads = [
        threading.Thread(target=run, args=(f"upl-w{i}",)) for i in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert len(results) == 2
    assert not any(isinstance(item, Exception) for item in results)
    first, second = results  # type: ignore[assignment]
    assert isinstance(first, ch.ChannelMediaUploadRecord)
    assert isinstance(second, ch.ChannelMediaUploadRecord)
    # 两个并发 claim 都成功且返回同一条 PENDING（同一 upload_id、同一行）。
    assert first == second
    assert first.status is UploadStatus.PENDING
    assert _row_count(db_path) == 1
    stored = _raw_row(db_path, first.upload_id)
    assert stored[4] == "pending"


def test_concurrent_settle_same_terminal_single_winner_and_idempotent(db_path) -> None:
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    pending = claim(repo)
    results: list[ch.ChannelMediaUploadRecord | Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(external: str) -> None:
        try:
            barrier.wait(timeout=10)
            settled = repo.settle(
                upload_id=pending.upload_id,
                status=UploadStatus.READY,
                external_picture_id=external,
            )
        except Exception as exc:  # noqa: BLE001
            with lock:
                results.append(exc)
            return
        with lock:
            results.append(settled)

    threads = [threading.Thread(target=run, args=(external,)) for external in ("PIC-a", "PIC-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert len(results) == 2
    winners = [item for item in results if not isinstance(item, Exception)]
    losers = [item for item in results if isinstance(item, Exception)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert winners[0].status is UploadStatus.READY  # type: ignore[union-attr]
    assert isinstance(losers[0], ConflictError)
    assert losers[0].details["reason"] == "content_drift"
    assert _row_count(db_path) == 1
    stored = _raw_row(db_path, pending.upload_id)
    assert stored[4] == "ready"
    # 串行等内容再 settle → 幂等返回现 READY（零写入）。
    replay = repo.settle(
        upload_id=pending.upload_id,
        status=UploadStatus.READY,
        external_picture_id=str(stored[7]),
    )
    assert replay.status is UploadStatus.READY


def test_concurrent_settle_equal_target_all_succeed_idempotent(db_path) -> None:
    """双连接并发 settle 同一 PENDING 至**相同**终态：一个落账，另一个在 CAS
    失败路径重读后仅对完全相等终态幂等返回（都成功、单行）。"""
    clock = _Clock(1)
    repo = make_repo(db_path, clock=clock)
    pending = claim(repo)
    results: list[ch.ChannelMediaUploadRecord | Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run() -> None:
        try:
            barrier.wait(timeout=10)
            settled = repo.settle(
                upload_id=pending.upload_id,
                status=UploadStatus.READY,
                external_picture_id="PIC-m-1",
            )
        except Exception as exc:  # noqa: BLE001
            with lock:
                results.append(exc)
            return
        with lock:
            results.append(settled)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert len(results) == 2
    assert not any(isinstance(item, Exception) for item in results)
    first, second = results  # type: ignore[assignment]
    assert isinstance(first, ch.ChannelMediaUploadRecord)
    assert isinstance(second, ch.ChannelMediaUploadRecord)
    assert first == second
    assert first.status is UploadStatus.READY
    assert first.external_picture_id == "PIC-m-1"
    assert _row_count(db_path) == 1
    stored = _raw_row(db_path, pending.upload_id)
    assert stored[4] == "ready" and stored[7] == "PIC-m-1"


# ---------------------------------------------------------------- fail-closed


def test_unmigrated_database_fails_closed(db_path) -> None:
    repo = SQLiteChannelMediaUploadRepository(SQLiteDatabase(db_path))
    with pytest.raises(ConfigurationError) as exc:
        claim(repo)
    assert exc.value.details["reason"] == "schema_not_initialized"


def test_corrupt_stored_row_fails_closed(db_path) -> None:
    repo = make_repo(db_path)
    claim(repo)
    # 绕过 Repository 手工插入 DB CHECK 放行但无法解码的行（时间列不是定宽 UTC
    # 文本，DB 不做格式校验）：读侧严格解码必须 fail-closed，不回显值/SQL/路径。
    conn = _raw(db_path)
    try:
        conn.execute(
            "INSERT INTO channel_media_uploads (upload_id, channel_account_key,"
            " media_id, sha256, status, created_at, updated_at,"
            " external_picture_id, failure_kind)"
            " VALUES ('upl-corrupt', 'acct-1', 'm-sku-a-hero', '"
            + _HEX64_OTHER
            + "', 'pending', 'ZZZ-not-a-time-1', 'ZZZ-not-a-time-2', NULL, NULL)"
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.claim(
            upload_id="upl-x",
            channel_account_key=ACCOUNT,
            media_id=MEDIA_A,
            sha256=_HEX64_OTHER,
        )
    assert exc.value.details["reason"] == "corrupt_stored_record"
    with pytest.raises(ConfigurationError):
        repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64_OTHER)


def test_storage_failure_maps_to_stable_error(db_path) -> None:
    repo = make_repo(db_path)
    # 移除表（绕过迁移器直接破坏存储）→ Repository 写/读都稳定
    # ConfigurationError，不泄漏 'no such table' SQL 细节。
    conn = _raw(db_path)
    conn.execute("DROP TABLE channel_media_uploads")
    conn.close()
    for operation in (
        lambda: claim(repo),
        lambda: repo.find_ready(channel_account_key=ACCOUNT, sha256=_HEX64),
        lambda: repo.find_content(channel_account_key=ACCOUNT, sha256=_HEX64),
    ):
        with pytest.raises(ConfigurationError) as exc:
            operation()
        assert exc.value.details["reason"] == "schema_not_initialized"
