"""S6-04A 渠道运营 SQLite Repository 测试（migration 13 之上）。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- Account：多账号（无 tenant_id）、create/get/list、CAS save（启停/显示名/配置/
  credential_ref 轮换）；身份改写冲突；真实 secret 缺席（config 敏感键由合同拒绝、
  DB 只有 credential_ref 引用列）。
- 售价：CLP 追加式 append/current/list、尾部重放幂等、时间回退拒绝、缺失 = None、
  0/float/文本/bool 在构造层拒绝；篡改行 fail-closed。
- Plan：create（首个快照必须 draft）/draft 编辑追加快照/confirm 冻结/blocked/cancel/
  clone；确认后内容与 payload 不可覆盖（冲突）；历史顺序；delete_draft 只删纯 draft；
  未知 SKU/修订拒绝；不可变快照（同 plan 多次 save 幂等重放）。
- Listing：create/save 外部 ID 只回填一次、lifecycle 变更；supersede（新 listing_key
  + supersedes、旧外部 ID 保留）；member 集合不可改。
- Submission：create 只 draft / queue→sending→succeed（Attempt 追加式）/ 非法迁移
  拒绝 / payload 不可覆盖 / delete_draft 只 draft / resubmit 新 id 引用旧记录。
- Job：create 只 pending、claim 原子 CAS（并发双线程单赢家）、同 SKU 串行（running
  未过期时第二个 claim 返回 None；finish 后放行）、heartbeat 续租、租约过期恢复
  （expire_lost_leases → unknown）、finish 校验 owner、cancel 只 pending。
- Snapshot：只覆盖同 Listing 且仅更新 observed_at 更新；更早/同刻异内容拒绝；旧
  快照不因“失败”删除（无 delete API；stale put 后旧值仍在）。
- 读回复核：payload sha、状态/枚举/时间/哈希损坏一律 ConfigurationError。
- 敏感路径声明：所有测试只用 tmp_path；不触碰正式 data root / workspace / secrets。

本文件用到的 contract 构造 helper 与 S6-01 纯合同测试保持一致。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import sqlite3
import threading

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.plans import InventoryPolicy, ParisClassification, ParisPricing
from commerce_ops.application.channel import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
    ChannelError,
    ChannelFailureKind,
    ChannelListing,
    ChannelPriceRecord,
    Job,
    JobStatus,
    ListingLifecycleStatus,
    ListingMember,
    ListingPlan,
    ListingPlanStatus,
    ObservedSnapshot,
    PlanValidation,
    SanitizedBody,
    SanitizedExchange,
    Submission,
    SubmissionAttempt,
    SubmissionStatus,
    UncertainReason,
    sanitize_body,
)
from commerce_ops.application.contracts import ExecutionContext, Role, Source
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.channel.services import ChannelCommandService
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.infrastructure.sqlite import (
    SQLiteChannelAccountRepository,
    SQLiteChannelJobRepository,
    SQLiteChannelListingRepository,
    SQLiteChannelPriceRepository,
    SQLiteDatabase,
    SQLiteListingPlanRepository,
    SQLiteObservedSnapshotRepository,
    SQLiteSubmissionRepository,
    SQLiteChannelStore,
)
from commerce_ops.infrastructure.sqlite import channel_repository as channel_repository_module
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.packaging_channel_migration import PACKAGING_CHANNEL_MIGRATION

_HEX64 = "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"
_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def make_account(
    channel: Channel = Channel.MERCADO_LIBRE,
    key: str = "acct-1",
    **overrides: object,
) -> ChannelAccount:
    defaults: dict[str, object] = {
        "channel": channel,
        "channel_account_key": key,
        "display_name": "Tienda Principal",
        "credential_ref": "cred-ref-001",
        "status": ChannelAccountStatus.ENABLED,
        "config_profile": {"listing_type_id": "gold_pro"},
        "created_at": t(0),
    }
    defaults.update(overrides)
    return ChannelAccount(**defaults)  # type: ignore[arg-type]


def make_payload(doc: object = None, schema: str = "mercado.publish.v1", sec: int = 5) -> ch.FrozenPayload:
    if doc is None:
        doc = {"title": "Polerón Azul", "price_clp": 10990, "publish": True}
    return ch.freeze_payload(doc, payload_schema_version=schema, frozen_at=t(sec))


def make_content(**overrides: object) -> ch.ListingContent:
    defaults: dict[str, object] = {
        "category_id": "MLU465187",
        "title": "Polerón Niño Azul",
        "description": "Polerón de algodón para niños",
        "attributes": {"color": "azul", "size": "10"},
        "catalog_snapshot_hash": None,
    }
    defaults.update(overrides)
    return ch.ListingContent(**defaults)  # type: ignore[arg-type]


def make_member(sku: str = "SKU-1", **overrides: object) -> ch.PlanMember:
    defaults: dict[str, object] = {
        "internal_sku": sku,
        "variant_key": f"var-{sku}",
        "price_clp": 10990,
        "publish_quantity": 5,
        "units_per_sale": 1,
    }
    defaults.update(overrides)
    return ch.PlanMember(**defaults)  # type: ignore[arg-type]


def validated_plan(plan_id: str = "plan-1", **overrides: object) -> ListingPlan:
    kwargs: dict[str, object] = {
        "plan_id": plan_id,
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": "acct-1",
        "product_key": "pkey-1",
        "source_revision_id": "rev-1",
        "listing_mode": ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        "members": (make_member(),),
        "content": make_content(),
        "hero_version_refs": ("hero-v1",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": "mercado.publish.v1",
        "inventory_policy": InventoryPolicy.LEGACY_LOCAL,
        "created_by": "alice",
        "created_at": t(1),
    }
    kwargs.update(overrides)
    plan = ListingPlan(**kwargs)  # type: ignore[arg-type]
    return plan.update_draft(
        validation=PlanValidation()
        .append(ch.PlanCheck(check="category_schema", ok=True, checked_at=t(3)))
        .append(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(3))),
        at=t(4),
    )


def make_listing(
    listing_key: str = "L-1",
    plan_id: str = "plan-1",
    **overrides: object,
) -> ChannelListing:
    defaults: dict[str, object] = {
        "listing_key": listing_key,
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": "acct-1",
        "listing_mode": ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        "members": (
            ListingMember(
                member_key=f"m-{listing_key}-SKU-1",
                product_key="pkey-1",
                variant_key="var-SKU-1",
                internal_sku="SKU-1",
                seller_sku=None,
            ),
        ),
        "product_key": "pkey-1",
        "source_revision_id": "rev-1",
        "created_from_plan_id": plan_id,
        "created_by": "alice",
        "created_at": t(10),
        "lifecycle_status": ListingLifecycleStatus.ACTIVE,
        "external_listing_id": None,
        "supersedes_listing_key": None,
    }
    defaults.update(overrides)
    return ChannelListing(**defaults)  # type: ignore[arg-type]


def make_submission(
    submission_id: str = "sub-1",
    listing_key: str = "L-1",
    plan_id: str = "plan-1",
    **overrides: object,
) -> Submission:
    payload = make_payload()
    defaults: dict[str, object] = {
        "submission_id": submission_id,
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": "acct-1",
        "operation": ch.SubmissionOperation.PUBLISH,
        "listing_key": listing_key,
        "payload": payload,
        "created_by": "alice",
        "created_at": t(20),
        "plan_id": plan_id,
        "source_revision_id": "rev-1",
    }
    defaults.update(overrides)
    return Submission(**defaults)  # type: ignore[arg-type]


def make_exchange(sec: int = 30) -> SanitizedExchange:
    return SanitizedExchange(
        request_headers={"content-type": "application/json", "accept": "application/json"},
        request_body=sanitize_body(b'{"title":"Poleron"}'),
        response_headers={"x-request-id": "req-1"},
        response_body=sanitize_body(
            b'{"id":"MLA123","token":"abc","price":10990,"status":"active"}'
        ),
        occurred_at=t(sec),
        request_id="req-1",
    )


def make_send_attempt(
    submission_id: str = "sub-1",
    sequence: int = 1,
    outcome: str = "succeeded",
    sec: int = 40,
) -> SubmissionAttempt:
    started = t(sec)
    finished = t(sec + 1)
    error: ChannelError | None = None
    uncertain: UncertainReason | None = None
    if outcome == "failed":
        error = ChannelError(
            kind=ChannelFailureKind.SKU,
            message="el SKU no puede publicarse",
            code="sku.rejected",
            details={"sku": "SKU-1"},
            occurred_at=finished,
        )
    elif outcome == "unknown":
        uncertain = UncertainReason.TIMEOUT
    return SubmissionAttempt(
        attempt_id=f"att-{submission_id}-{sequence}",
        submission_id=submission_id,
        sequence=sequence,
        kind=ch.AttemptKind.SEND,
        outcome=ch.AttemptOutcome(outcome),
        started_at=started,
        finished_at=finished,
        exchange=make_exchange(sec=sec),
        error=error,
        uncertain_reason=uncertain,
        note=None,
    )


# ---------------------------------------------------------------- 种子


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "channel.db")


def _raw(path: str) -> sqlite3.Connection:
    return sqlite3.connect(path, autocommit=True)


def seed_graph(db_path: str, *, account_key: str = "acct-1") -> None:
    """建立权威链：mutation → product → revision → SKU → 账号（账号用 Repository）。"""
    database = SQLiteDatabase(db_path)
    database.migrate()
    conn = _raw(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            conn.execute(
                "INSERT INTO mutation_journal (mutation_id, operation, status,"
                " idempotency_key, payload_ref, created_at, updated_at,"
                " completed_at, needs_review_reason)"
                " VALUES ('mut-1', 'product.apply', 'completed', 'idem-mut-1', NULL,"
                " ?, ?, ?, NULL)",
                (_FIXED_TS, _FIXED_TS, _FIXED_TS),
            )
            conn.execute(
                "INSERT INTO sku_product_allocations (product_id, product_key,"
                " product_type_key, category_code, product_number, legacy_key,"
                " created_at) VALUES ('p1', 'pkey-1', 'chal', 'CHA', 1, 0, ?)",
                (_FIXED_TS,),
            )
            conn.execute(
                "INSERT INTO product_revisions (revision_id, product_key,"
                " revision_number, parent_revision_id, product_sha256,"
                " media_manifest_sha256, mutation_id, changed_by, change_reason,"
                " restored_from_revision_id, created_at)"
                " VALUES ('rev-1', 'pkey-1', 1, NULL, ?, ?, 'mut-1', 'alice',"
                " NULL, NULL, ?)",
                (_HEX64, _HEX64, _FIXED_TS),
            )
            conn.execute(
                "INSERT INTO sku_assignments (internal_sku, product_id, variant_id,"
                " variant_key, variant_legacy_key, basis_json, created_at)"
                " VALUES ('SKU-1', 'p1', 'var-1', 'vk-1', 0, '{}', ?)",
                (_FIXED_TS,),
            )
    finally:
        conn.close()
    account = make_account(key=account_key)
    SQLiteChannelAccountRepository(database).create(account)


@pytest.fixture
def database(db_path):
    seed_graph(db_path)
    return SQLiteDatabase(db_path)


class _AllowChannelWrites:
    def require_write_allowed(self, context, operation):
        return None


def _command_context(*, actor="alice", role=Role.EDITOR, key="request-1"):
    return ExecutionContext(
        actor=actor, source=Source.WEB, capabilities=capabilities_for_role(role),
        idempotency_key=key,
    )


def _channel_command(database):
    return ChannelCommandService(store=SQLiteChannelStore(database), write_gate=_AllowChannelWrites())


def _draft_request(plan_id="plan-command"):
    base = validated_plan(plan_id=plan_id)
    return {
        "plan_id": plan_id,
        "channel_account_key": "acct-1",
        "product_key": "pkey-1",
        "source_revision_id": "rev-1",
        "listing_mode": base.listing_mode.value,
        "members": base.members,
        "content": base.content,
        "adapter_version": base.adapter_version,
        "rules_version": base.rules_version,
        "schema_version": base.schema_version,
        "hero_version_refs": base.hero_version_refs,
    }


def test_sqlite_channel_request_receipts_replay_originals_and_isolate_actor(database, monkeypatch):
    from commerce_ops.application.channel import plans as plans_module
    from commerce_ops.application.channel import prices as prices_module
    from commerce_ops.application.contracts import dto as contracts_dto

    clock = iter(t(index) for index in range(10, 40))
    monkeypatch.setattr(plans_module, "utc_now", lambda: next(clock))
    monkeypatch.setattr(prices_module, "utc_now", lambda: next(clock))
    monkeypatch.setattr(contracts_dto, "utc_now", lambda: next(clock))
    command = _channel_command(database)
    store = SQLiteChannelStore(database)

    create_ctx = _command_context(key="create-key")
    created = command.create_plan_draft(create_ctx, **_draft_request())
    assert command.create_plan_draft(create_ctx, **_draft_request()) == created
    with pytest.raises(ConflictError):
        command.create_plan_draft(
            create_ctx, **{**_draft_request(), "content": make_content(title="Changed")}
        )
    assert len(SQLiteListingPlanRepository(database).history("plan-command")) == 1

    first_edit_ctx = _command_context(key="patch-key")
    first_edit_content = make_content(title="First edit")
    first_edit = command.update_plan_draft(
        first_edit_ctx, plan_id="plan-command", content=first_edit_content
    )
    later = command.update_plan_draft(
        _command_context(key="later-patch"), plan_id="plan-command",
        content=make_content(title="Later edit"),
    )
    # The confirmation preflight is an internal validation-only update and keeps
    # using the caller context key without colliding with the prior PATCH receipt.
    with_validation = command.update_plan_draft(
        first_edit_ctx, plan_id="plan-command",
        validation=validated_plan().validation, at=t(14),
    )
    repository = SQLiteListingPlanRepository(database)
    confirmed_later = with_validation.confirm(payload=make_payload(), by="alice", at=t(15))
    repository.save(with_validation, confirmed_later)
    assert command.update_plan_draft(
        first_edit_ctx, plan_id="plan-command", content=first_edit_content
    ) == first_edit
    assert store.get_plan("plan-command") == confirmed_later
    assert len(SQLiteListingPlanRepository(database).history("plan-command")) == 5

    price_ctx = _command_context(key="price-key")
    first_price = command.set_channel_price(
        price_ctx, channel_account_key="acct-1", internal_sku="SKU-1", amount=12000
    )
    assert command.set_channel_price(
        price_ctx, channel_account_key="acct-1", internal_sku="SKU-1", amount=12000
    ) == first_price
    newer = command.set_channel_price(
        _command_context(key="price-new"), channel_account_key="acct-1",
        internal_sku="SKU-1", amount=13000,
    )
    assert command.set_channel_price(
        price_ctx, channel_account_key="acct-1", internal_sku="SKU-1", amount=12000
    ) == first_price
    assert store.list_price_records("acct-1", "SKU-1") == (first_price, newer)
    with pytest.raises(ConflictError):
        command.set_channel_price(
            price_ctx, channel_account_key="acct-1", internal_sku="SKU-1", amount=12500
        )
    # Receipt identity includes actor, so the same key from another actor is a new command.
    other_actor_price = command.set_channel_price(
        _command_context(actor="bob", key="price-key"), channel_account_key="acct-1",
        internal_sku="SKU-1", amount=14000,
    )
    assert other_actor_price.set_by == "bob"
    assert len(store.list_price_records("acct-1", "SKU-1")) == 3


def test_sqlite_clone_receipt_fingerprints_source_plan(database):
    plans = SQLiteListingPlanRepository(database)
    source_a = plans.create(validated_plan(plan_id="source-a"))
    source_b = plans.create(validated_plan(plan_id="source-b"))
    confirmed_a = plans.save(source_a, source_a.confirm(payload=make_payload(), by="alice", at=t(6)))
    plans.save(source_b, source_b.confirm(payload=make_payload(), by="alice", at=t(6)))
    command = _channel_command(database)
    ctx = _command_context(role=Role.PUBLISHER, key="clone-key")
    clone = command.clone_plan(ctx, plan_id="source-a", new_plan_id="clone-a")
    assert command.clone_plan(ctx, plan_id="source-a", new_plan_id="clone-a") == clone
    with pytest.raises(ConflictError):
        command.clone_plan(ctx, plan_id="source-b", new_plan_id="clone-a")
    assert plans.history("clone-a") == (clone,)
    assert plans.get("source-a") == confirmed_a


def test_sqlite_command_receipt_insert_failure_rolls_back_business_write(database, monkeypatch):
    command = _channel_command(database)

    def fail_receipt(*args, **kwargs):
        raise RuntimeError("injected receipt failure")

    monkeypatch.setattr(channel_repository_module, "_insert_command_receipt", fail_receipt)
    with pytest.raises(RuntimeError, match="injected receipt failure"):
        command.create_plan_draft(_command_context(key="rollback-key"), **_draft_request("rollback-plan"))
    assert SQLiteListingPlanRepository(database).get("rollback-plan") is None
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM channel_command_idempotency WHERE idempotency_key='rollback-key'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_sqlite_plan_update_command_rejects_stale_expected_snapshot(database):
    store = SQLiteChannelStore(database)
    repository = SQLiteListingPlanRepository(database)
    initial = repository.create(validated_plan(plan_id="stale-command"))
    stale_update = initial.update_draft(content=make_content(title="Stale"), at=t(10))
    current = initial.update_draft(content=make_content(title="Current"), at=t(11))
    repository.save(initial, current)
    with pytest.raises(ConflictError):
        store.update_plan_command(
            initial, stale_update, "alice", "plan.update", "stale-key", "a" * 64
        )
    assert repository.get("stale-command") == current
    assert store.get_plan_command_replay("alice", "plan.update", "stale-key", "a" * 64) is None


def test_sqlite_channel_commands_keep_legacy_none_key_calls(database):
    command = _channel_command(database)
    context = _command_context(key=None)
    request = {**_draft_request("legacy-no-key"), "created_at": t(2)}
    created = command.create_plan_draft(context, **request)
    assert command.create_plan_draft(context, **request) == created
    record = command.set_channel_price(
        context, channel_account_key="acct-1", internal_sku="SKU-1",
        amount=12500, occurred_at=t(3),
    )
    assert command.set_channel_price(
        context, channel_account_key="acct-1", internal_sku="SKU-1",
        amount=12500, occurred_at=t(3),
    ) == record
    assert SQLiteChannelPriceRepository(database).list("acct-1", "SKU-1") == (record,)


def test_schema21_backup_upgrade_preserves_channel_plan_and_price_rows(tmp_path, monkeypatch):
    import shutil

    path = str(tmp_path / "legacy-channel.db")
    backup = str(tmp_path / "legacy-channel-backup.db")
    real = migrations_module.get_migrations()
    # Build canonical synthetic rows with the current writer, then project only
    # columns that existed in schema 21. New writers must not run on old schemas.
    source_path = str(tmp_path / "current-synthetic.db")
    seed_graph(source_path)
    source_db = SQLiteDatabase(source_path)
    original_plan = SQLiteListingPlanRepository(source_db).create(validated_plan(plan_id="legacy-plan"))
    original_price = ch.ChannelPriceRecord(
        channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        internal_sku="SKU-1", amount=12990, set_by="alice", occurred_at=t(20),
    )
    SQLiteChannelPriceRepository(source_db).append(original_price)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:21])
    seed_graph(path)
    database = SQLiteDatabase(path)
    snapshots = {}
    with sqlite3.connect(source_path) as source, sqlite3.connect(path) as legacy:
        for table in ("listing_plans", "listing_plan_snapshots", "listing_plan_members", "channel_price_records"):
            columns = [row[1] for row in legacy.execute(f"PRAGMA table_info({table})")]
            names = ",".join(columns)
            rows = source.execute(f"SELECT {names} FROM {table}").fetchall()
            legacy.executemany(f"INSERT INTO {table} ({names}) VALUES ({','.join('?' for _ in columns)})", rows)
            snapshots[table] = (names, rows)
    shutil.copy2(path, backup)

    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    assert database.migrate() == tuple(migration.version for migration in real[21:])
    assert SQLiteListingPlanRepository(database).history("legacy-plan") == (original_plan,)
    assert SQLiteChannelPriceRepository(database).list("acct-1", "SKU-1") == (original_price,)
    assert database.schema_version() == real[-1].version
    assert database.integrity_check()[0].detail == "ok"
    # The old backup remains usable by its matching old release; compare its
    # original persisted columns without trying to run the new reader against it.
    assert SQLiteDatabase(backup).schema_version() == 21
    for file in (path, backup):
        with sqlite3.connect(file) as conn:
            for table, (columns, rows) in snapshots.items():
                assert conn.execute(f"SELECT {columns} FROM {table}").fetchall() == rows


# ===========================================================================
# Channel Account
# ===========================================================================


def test_account_create_get_list_multi_no_tenant(database) -> None:
    repo = SQLiteChannelAccountRepository(database)
    paris = make_account(
        channel=Channel.PARIS, key="acct-paris", display_name="Paris Store",
        config_profile={"seller_id": "p-1"},
    )
    repo.create(paris)
    stored = repo.get("acct-paris")
    assert stored == paris
    keys = [account.channel_account_key for account in repo.list()]
    assert keys == ["acct-1", "acct-paris"]
    assert repo.get("missing") is None


def test_account_create_replay_idempotent_and_conflict(database) -> None:
    repo = SQLiteChannelAccountRepository(database)
    account = make_account()
    assert repo.create(account) == account
    assert repo.create(account) == account  # 同内容重放幂等
    changed = dataclasses.replace(account, display_name="Otra Tienda")
    with pytest.raises(ConflictError) as exc:
        repo.create(changed)
    assert exc.value.details["reason"] == "account_content_mismatch"


def test_account_save_cas_toggle_status_and_config(database) -> None:
    repo = SQLiteChannelAccountRepository(database)
    account = repo.get("acct-1")
    assert account is not None
    disabled = dataclasses.replace(
        account, status=ChannelAccountStatus.DISABLED
    )
    saved = repo.save(account, disabled)
    assert saved.status is ChannelAccountStatus.DISABLED
    # 旧快照 CAS：用过期 previous 保存 → conflict
    with pytest.raises(ConflictError) as exc:
        repo.save(account, disabled)
    assert exc.value.details["reason"] == "account_state_conflict"
    # 身份/渠道/创建时间不可改写
    with pytest.raises(ConflictError) as exc:
        repo.save(saved, dataclasses.replace(saved, channel=Channel.PARIS))
    assert exc.value.details["reason"] == "account_identity_changed"
    # credential_ref 轮换合法（只更新引用）
    rotated = dataclasses.replace(saved, credential_ref="cred-ref-002")
    assert repo.save(saved, rotated).credential_ref == "cred-ref-002"


def test_account_config_rejects_sensitive_keys(database) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        make_account(config_profile={"api_token": "dGVzdC1zZWNyZXQ="})
    assert exc.value.details["reason"] == "sensitive_key"


def test_account_row_tamper_fails_closed(database, db_path) -> None:
    repo = SQLiteChannelAccountRepository(database)
    # 篡改成 DB CHECK 放行但非 canonical JSON 文档（float 无法 canonical 往返）。
    conn = _raw(db_path)
    conn.execute(
        "UPDATE channel_accounts SET config_profile ="
        " '{\"listing_type_id\":\"gold_pro\",\"x\":1.5}'"
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("acct-1")
    assert exc.value.details["reason"] == "corrupt_stored_record"
    with pytest.raises(ConfigurationError):
        repo.list()


# ===========================================================================
# Channel price history
# ===========================================================================


def test_price_append_current_list_and_replay(database) -> None:
    repo = SQLiteChannelPriceRepository(database)
    first = ChannelPriceRecord(
        channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        internal_sku="SKU-1", amount=10990, set_by="alice", occurred_at=t(0),
        note="precio inicial",
    )
    got = repo.append(first)
    assert got == first
    assert repo.current("acct-1", "SKU-1") == first
    second = ChannelPriceRecord(
        channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        internal_sku="SKU-1", amount=12990, set_by="bob", occurred_at=t(60),
        note=None,
    )
    repo.append(second)
    assert repo.current("acct-1", "SKU-1") == second
    history = repo.list("acct-1", "SKU-1")
    assert [record.amount for record in history] == [10990, 12990]
    recent = repo.list("acct-1", "SKU-1", limit=1)
    assert [record.amount for record in recent] == [12990]
    # 尾部重放幂等
    assert repo.append(second) == second
    assert len(repo.list("acct-1", "SKU-1")) == 2
    # 无记录 → None（绝不返回 0）
    assert repo.current("acct-1", "SKU-MISSING") is None


def test_packaging_price_scopes_interleave_and_plan_snapshot_roundtrips(database) -> None:
    conn = database.connect()
    try:
        plan_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(listing_plan_snapshots)")}
        price_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(channel_price_records)")}
        if "packaging_id" not in plan_columns or "packaging_id" not in price_columns:
            for statement in PACKAGING_CHANNEL_MIGRATION:
                conn.execute(statement)
    finally:
        conn.close()

    repo = SQLiteChannelPriceRepository(database)
    single1 = ChannelPriceRecord(
        channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        internal_sku="SKU-1", amount=10990, set_by="alice", occurred_at=t(1),
    )
    pack = dataclasses.replace(
        single1, amount=65940, packaging_id="pack-6", occurred_at=t(2)
    )
    single2 = dataclasses.replace(single1, amount=11990, occurred_at=t(3))
    assert repo.append(single1) == single1
    assert repo.append(pack) == pack
    assert repo.append(single2) == single2
    assert repo.current("acct-1", "SKU-1").amount == 11990
    assert repo.current("acct-1", "SKU-1", packaging_id="pack-6").amount == 65940
    assert [row.amount for row in repo.list("acct-1", "SKU-1")] == [10990, 11990]
    assert [row.amount for row in repo.list("acct-1", "SKU-1", packaging_id="pack-6")] == [65940]
    conn = database.connect()
    try:
        assert [row[0] for row in conn.execute(
            "SELECT price_record_seq FROM channel_price_records"
            " WHERE channel_account_key='acct-1' AND internal_sku='SKU-1' ORDER BY price_record_seq"
        )] == [1, 2, 3]
    finally:
        conn.close()

    plans = SQLiteListingPlanRepository(database)
    roundtrip_validation = PlanValidation(checks=(
        ch.PlanCheck(check="category_schema", ok=True, checked_at=t(3),
                     supported_packaging_attributes=("SALE_FORMAT", "UNITS_PER_PACK")),
        ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(3)),
    ))
    draft = validated_plan(
        "plan-packaging-roundtrip", members=(make_member("SKU-1", units_per_sale=6),),
        packaging_id="pack-6", packaging_version=3,
    )
    draft = draft.update_draft(validation=roundtrip_validation, at=t(5))
    assert plans.create(draft).packaging_id == "pack-6"
    reloaded = plans.get(draft.plan_id)
    assert reloaded.to_public()["packaging_version"] == 3
    category_check = next(check for check in reloaded.validation.checks
                          if check.check == "category_schema")
    assert category_check.supported_packaging_attributes == ("SALE_FORMAT", "UNITS_PER_PACK")


def test_price_rejects_regression_and_unknown_targets(database) -> None:
    repo = SQLiteChannelPriceRepository(database)
    first = ChannelPriceRecord(
        channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        internal_sku="SKU-1", amount=10990, set_by="alice", occurred_at=t(100),
    )
    repo.append(first)
    older = ChannelPriceRecord(
        channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        internal_sku="SKU-1", amount=9000, set_by="alice", occurred_at=t(0),
    )
    with pytest.raises(InvalidStateError) as exc:
        repo.append(older)
    assert exc.value.details["reason"] == "price_history_regression"
    with pytest.raises(InvalidStateError):
        repo.append(dataclasses.replace(first, internal_sku="SKU-NOPE"))
    # 跨账号不混入（append_price_history 语义由合同层保证；repo 幂等按对键）
    repo2 = SQLiteChannelAccountRepository(database)
    repo2.create(make_account(key="acct-2"))
    other = dataclasses.replace(first, channel_account_key="acct-2")
    repo.append(other)
    assert len(repo.list("acct-1", "SKU-1")) == 1
    assert len(repo.list("acct-2", "SKU-1")) == 1


def test_price_amount_rejects_zero_bool_text_float(database) -> None:
    with pytest.raises(InvalidArgumentError):
        ChannelPriceRecord(
            channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
            internal_sku="SKU-1", amount=0, set_by="alice", occurred_at=t(0),
        )
    with pytest.raises(InvalidArgumentError):
        ChannelPriceRecord(
            channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
            internal_sku="SKU-1", amount=True, set_by="alice", occurred_at=t(0),
        )
    with pytest.raises(InvalidArgumentError):
        ChannelPriceRecord(
            channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
            internal_sku="SKU-1", amount=10990.5, set_by="alice", occurred_at=t(0),
        )
    with pytest.raises(InvalidArgumentError):
        ChannelPriceRecord(
            channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
            internal_sku="SKU-1", amount="10990", set_by="alice", occurred_at=t(0),
        )
    with pytest.raises(InvalidArgumentError):
        ChannelPriceRecord(
            channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
            internal_sku="SKU-1", amount=10, currency="usd", set_by="alice",
            occurred_at=t(0),
        )
    # DB 层同样拒绝 0 / 负 / 文本金额 / 未知币种（STRICT + CHECK）。
    conn = _raw(db_path_for(database))
    for statement in (
        "INSERT INTO channel_price_records (channel_account_key, channel,"
        " internal_sku, price_record_seq, amount, currency, set_by, occurred_at,"
        " note) VALUES ('acct-1','mercado_libre','SKU-1',1,0,'CLP','alice','"
        + _FIXED_TS + "',NULL)",
        "INSERT INTO channel_price_records (channel_account_key, channel,"
        " internal_sku, price_record_seq, amount, currency, set_by, occurred_at,"
        " note) VALUES ('acct-1','mercado_libre','SKU-1',1,10990,'USD','alice','"
        + _FIXED_TS + "',NULL)",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(statement)
    conn.close()


def db_path_for(database: SQLiteDatabase) -> str:
    return database.path


def test_price_tamper_fails_closed(database, db_path) -> None:
    repo = SQLiteChannelPriceRepository(database)
    first = ChannelPriceRecord(
        channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        internal_sku="SKU-1", amount=10990, set_by="alice", occurred_at=t(0),
    )
    repo.append(first)
    # append-only：任何 UPDATE/DELETE 都被 trigger 拒绝。
    conn = _raw(db_path)
    for statement in (
        "UPDATE channel_price_records SET amount = 1 WHERE price_record_seq = 1",
        "DELETE FROM channel_price_records",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(statement)
    # 直接插入 DB 放行但解码失败的行（note 控制字符）→ 读回 fail-closed。
    conn.execute(
        "INSERT INTO channel_price_records (channel_account_key, channel,"
        " internal_sku, price_record_seq, amount, currency, set_by, occurred_at,"
        " note) VALUES ('acct-1','mercado_libre','SKU-1',2,12990,'CLP','alice','"
        + _FIXED_TS + "', char(1))"
    )
    conn.close()
    with pytest.raises(ConfigurationError):
        repo.current("acct-1", "SKU-1")


# ===========================================================================
# Listing Plan
# ===========================================================================


def test_plan_create_draft_edit_confirm_history_and_delete(database) -> None:
    repo = SQLiteListingPlanRepository(database)
    draft = validated_plan()
    created = repo.create(draft)
    assert created == draft
    assert repo.create(draft) == draft  # 重放幂等
    assert repo.get("plan-1") == draft
    # draft 编辑 = 新快照追加（历史长度 2），原快照不可改写。
    edited = draft.update_draft(
        content=make_content(title="Polerón Azul Oscuro"), at=t(5)
    )
    saved = repo.save(draft, edited)
    assert saved == edited
    history = repo.history("plan-1")
    assert [snapshot.status for snapshot in history] == [
        ListingPlanStatus.DRAFT,
        ListingPlanStatus.DRAFT,
    ]
    # 确认即冻结（payload schema 与计划一致；非 draft 快照不再允许内容变化）。
    confirmed = edited.confirm(payload=make_payload(), by="alice", at=t(6))
    confirmed_stored = repo.save(edited, confirmed)
    assert confirmed_stored.status is ListingPlanStatus.CONFIRMED
    assert confirmed_stored.frozen_payload == make_payload()
    assert len(repo.history("plan-1")) == 3
    # 确认后再改内容 → conflict（计划冻结）。
    with pytest.raises(ConflictError) as exc:
        repo.save(
            confirmed_stored,
            dataclasses.replace(confirmed_stored, content=make_content(title="Otro")),
        )
    assert exc.value.details["reason"] == "plan_frozen_after_confirm"
    # payload 不同 → conflict（payload 不可覆盖）。
    with pytest.raises(ConflictError):
        repo.save(
            confirmed_stored,
            dataclasses.replace(
                confirmed_stored,
                frozen_payload=make_payload({"other": True}, sec=99),
            ),
        )
    # 价格变化语义：confirmed → blocked_price_changed（内容不变，payload 保留）。
    blocked = confirmed_stored.mark_blocked_price_changed(at=t(7))
    blocked_stored = repo.save(confirmed_stored, blocked)
    assert blocked_stored.status is ListingPlanStatus.BLOCKED_PRICE_CHANGED
    assert blocked_stored.frozen_payload == make_payload()
    canceled = blocked_stored.cancel(reason="usuario canceló", by="alice", at=t(8))
    canceled_stored = repo.save(blocked_stored, canceled)
    assert canceled_stored.status is ListingPlanStatus.CANCELED
    assert canceled_stored.canceled_reason == "usuario canceló"
    # 终态计划不可删除（delete_draft 拒绝非 draft）。
    with pytest.raises(InvalidStateError) as exc:
        repo.delete_draft("plan-1")
    assert exc.value.details["reason"] == "plan_not_draft"


def test_plan_draft_delete_only_removes_pure_draft(database) -> None:
    repo = SQLiteListingPlanRepository(database)
    draft = validated_plan(plan_id="plan-draft")
    repo.create(draft)
    repo.delete_draft("plan-draft")
    assert repo.get("plan-draft") is None
    assert repo.history("plan-draft") == ()


def test_plan_rejects_unknown_sku_and_revision(database) -> None:
    repo = SQLiteListingPlanRepository(database)
    draft = validated_plan(plan_id="plan-bad-sku")
    draft = dataclasses.replace(draft, members=(make_member(sku="SKU-NOPE"),))
    with pytest.raises(InvalidStateError) as exc:
        repo.create(draft)
    assert exc.value.details["reason"] == "unknown_internal_sku"
    bad_rev = dataclasses.replace(
        validated_plan(plan_id="plan-bad-rev"), source_revision_id="rev-404"
    )
    with pytest.raises(InvalidStateError) as exc:
        repo.create(bad_rev)
    assert exc.value.details["reason"] == "revision_not_found"


def test_plan_illegal_transition_and_cas_conflict(database) -> None:
    repo = SQLiteListingPlanRepository(database)
    draft = validated_plan()
    stored = repo.create(draft)
    edited = stored.update_draft(content=make_content(title="Azul Marino"), at=t(5))
    latest = repo.save(stored, edited)
    # 非法迁移：draft → blocked（无 DTO 方法路径；伪造快照）→ repo InvalidState。
    forged_blocked = dataclasses.replace(
        latest,
        status=ListingPlanStatus.BLOCKED_PRICE_CHANGED,
        updated_at=t(6),
        frozen_payload=make_payload(),
    )
    with pytest.raises(InvalidStateError) as exc:
        repo.save(latest, forged_blocked)
    assert exc.value.details["reason"] == "illegal_plan_transition"
    # 过期 previous（旧草稿快照）→ CAS 冲突。
    stale_edit = stored.update_draft(content=make_content(title="X"), at=t(5))
    with pytest.raises(ConflictError) as exc:
        repo.save(stored, stale_edit)
    assert exc.value.details["reason"] == "plan_state_conflict"


def test_plan_list_latest_orders_and_filters(database) -> None:
    repo = SQLiteListingPlanRepository(database)
    first = validated_plan(plan_id="plan-a", created_at=t(0))
    repo.create(first)
    repo.create(validated_plan(plan_id="plan-b", created_at=t(2)))
    plans = repo.list_latest(channel_account_key="acct-1")
    assert [plan.plan_id for plan in plans] == ["plan-b", "plan-a"]
    assert [plan.plan_id for plan in repo.list_latest(product_key="pkey-1")] == [
        "plan-b",
        "plan-a",
    ]
    assert repo.list_latest(channel_account_key="acct-2") == ()


# ---------------------------------------------------------------------------
# ListingContent variation_attributes 持久化（S7-01t）
# ---------------------------------------------------------------------------


def _canonical_text(doc: object) -> str:
    """与存储 canonical 序列化器完全一致的文本（紧凑分隔符 + 键排序 + UTF-8）。"""
    import json as _json

    return _json.dumps(doc, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _variation_content(
    mapping: object = None, skus: tuple[str, ...] = ("SKU-1", "SKU-2")
) -> ch.ListingContent:
    if mapping is None:
        mapping = {
            "SKU-1": {"COLOR": "Azul Marino", "SIZE": "Talle 10"},
            "SKU-2": {"COLOR": "Negro", "SIZE": "Talle 12"},
        }
    return make_content(
        category_id="MLU465187",
        title="Polerón Niño Azul",
        description="Polerón de algodón",
        attributes={"color": "azul", "size": "10"},
        variation_attributes=mapping,  # type: ignore[arg-type]
    )


def _register_second_sku(database: SQLiteDatabase) -> None:
    """注册 SKU-2（与 seed_graph 同一确定性形态：v11 trigger 自动开户）。"""
    conn = _raw(db_path_for(database))
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            conn.execute(
                "INSERT INTO sku_assignments (internal_sku, product_id, variant_id,"
                " variant_key, variant_legacy_key, basis_json, created_at)"
                " VALUES ('SKU-2', 'p1', 'var-SKU-2', 'vk-SKU-2', 0, '{}', ?)",
                (_FIXED_TS,),
            )
    finally:
        conn.close()


def _content_doc_for(content: ch.ListingContent) -> dict[str, object]:
    return {
        "category_id": content.category_id,
        "title": content.title,
        "description": content.description,
        "attributes": dict(content.attributes),
        "catalog_snapshot_hash": content.catalog_snapshot_hash,
        "variation_attributes": {
            sku: dict(per_sku) for sku, per_sku in content.variation_attributes.items()
        },
    }


def _insert_plan_rows(
    database: SQLiteDatabase,
    plan_id: str,
    *,
    content_doc: object,
    status: str = "draft",
    member_skus: tuple[str, ...] = ("SKU-1",),
) -> None:
    """以 v13 形状直接落身份 + 快照 + 成员行（模拟旧版/被篡改写入，绕过 Repository）。"""
    conn = _raw(db_path_for(database))
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            conn.execute(
                "INSERT INTO listing_plans (plan_id, channel, channel_account_key,"
                " product_key, source_revision_id, listing_mode, adapter_version,"
                " rules_version, schema_version, created_by, created_at)"
                " VALUES (?, 'mercado_libre', 'acct-1', 'pkey-1', 'rev-1',"
                " 'one_listing_with_variations', 'mercado.adapter.v1', 'rules.v3',"
                " 'mercado.publish.v1', 'alice', ?)",
                (plan_id, _FIXED_TS),
            )
            has_payload = status != "draft"
            conn.execute(
                "INSERT INTO listing_plan_snapshots (plan_id, snapshot_seq, status,"
                " stale, stale_reasons_json, content_json, account_config_json,"
                " hero_version_refs_json, validation_json, updated_at,"
                " frozen_payload_bytes, frozen_payload_sha256, payload_schema_version,"
                " payload_frozen_at, confirmed_by, confirmed_at, canceled_reason,"
                " canceled_by, canceled_at) VALUES (?, 1, ?, 0, '[]', ?, '{}',"
                " '[]', '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    plan_id,
                    status,
                    _canonical_text(content_doc),
                    _FIXED_TS,
                    b'{"price_clp":10990}' if has_payload else None,
                    _HEX64 if has_payload else None,
                    "mercado.publish.v1" if has_payload else None,
                    _FIXED_TS if has_payload else None,
                    "alice" if status == "confirmed" else None,
                    _LATER_TS if status == "confirmed" else None,
                    None,
                    None,
                    None,
                ),
            )
            for ordinal, sku in enumerate(member_skus, start=1):
                conn.execute(
                    "INSERT INTO listing_plan_members (plan_id, snapshot_seq,"
                    " member_ordinal, internal_sku, variant_key, price_clp,"
                    " publish_quantity, units_per_sale, seller_sku)"
                    " VALUES (?, 1, ?, ?, ?, 10990, 5, 1, NULL)",
                    (plan_id, ordinal, sku, f"var-{sku}"),
                )
    finally:
        conn.close()


def test_plan_content_doc_is_canonical_six_keys_and_deterministic(database, db_path) -> None:
    """content_json 以**六键 canonical 文本**落库：键序确定、与输入顺序无关。"""
    repo = SQLiteListingPlanRepository(database)
    _register_second_sku(database)
    content = _variation_content(skus=("SKU-1", "SKU-2"))
    draft = validated_plan(
        plan_id="plan-va", members=(make_member("SKU-1"), make_member("SKU-2")), content=content
    )
    repo.create(draft)
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT content_json FROM listing_plan_snapshots WHERE plan_id = 'plan-va'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    text = str(row[0])
    parsed = json.loads(text)
    # canonical 顺序：顶层六键升序、嵌套 SKU/attribute id 升序。
    assert list(parsed) == [
        "attributes", "catalog_snapshot_hash", "category_id",
        "description", "title", "variation_attributes",
    ]
    assert list(parsed["variation_attributes"]) == ["SKU-1", "SKU-2"]
    assert list(parsed["variation_attributes"]["SKU-1"]) == ["COLOR", "SIZE"]
    # 文本即 canonical 重编码（无空白/无转义漂移），读回 == 原草稿。
    assert text == _canonical_text(json.loads(text))
    assert repo.get("plan-va") == draft
    # 任意输入顺序 → 逐字节相同 content_json（规范化顺序 + canonical 序列化）。
    reordered = validated_plan(
        plan_id="plan-va-reordered",
        members=(make_member("SKU-1"), make_member("SKU-2")),
        content=_variation_content(
            {"SKU-2": {"SIZE": "Talle 12", "COLOR": "Negro"},
             "SKU-1": {"SIZE": "Talle 10", "COLOR": "Azul Marino"}},
            skus=("SKU-1", "SKU-2"),
        ),
    )
    assert reordered.content == draft.content
    repo.create(reordered)
    conn = _raw(db_path)
    try:
        row2 = conn.execute(
            "SELECT content_json FROM listing_plan_snapshots WHERE plan_id = 'plan-va-reordered'"
        ).fetchone()
    finally:
        conn.close()
    assert row2 is not None and str(row2[0]) == text


def test_plan_content_variation_attributes_draft_edit_confirm_clone_freeze(database) -> None:
    """草稿编辑/确认/克隆保留变体组合；确认后内容改动被存储层冻结拒绝。"""
    repo = SQLiteListingPlanRepository(database)
    _register_second_sku(database)
    draft = validated_plan(
        plan_id="plan-va2",
        members=(make_member("SKU-1"), make_member("SKU-2")),
        content=_variation_content(skus=("SKU-1", "SKU-2")),
    )
    created = repo.create(draft)
    assert created.content.variation_attributes["SKU-1"]["COLOR"] == "Azul Marino"
    # 草稿编辑（内容替换，含新变体组合）→ 新快照、读回一致。
    edited = created.update_draft(
        content=_variation_content(
            {"SKU-1": {"COLOR": "Verde"}, "SKU-2": {"COLOR": "Negro"}},
            skus=("SKU-1", "SKU-2"),
        ),
        at=t(5),
    )
    stored_edit = repo.save(created, edited)
    assert repo.get("plan-va2").content.variation_attributes == {
        "SKU-1": {"COLOR": "Verde"}, "SKU-2": {"COLOR": "Negro"}
    }
    # 确认冻结：变体组合随快照保留。
    confirmed = stored_edit.confirm(payload=make_payload(sec=6), by="alice", at=t(6))
    stored_confirmed = repo.save(stored_edit, confirmed)
    assert stored_confirmed.content.variation_attributes["SKU-1"]["COLOR"] == "Verde"
    with pytest.raises(ConflictError) as exc:
        repo.save(
            stored_confirmed,
            dataclasses.replace(
                stored_confirmed,
                content=_variation_content(
                    {"SKU-1": {"COLOR": "Rojo"}, "SKU-2": {"COLOR": "Negro"}},
                    skus=("SKU-1", "SKU-2"),
                ),
            ),
        )
    assert exc.value.details["reason"] == "plan_frozen_after_confirm"
    # 克隆新草稿：变体组合随内容复制且可再次编辑（原计划不变）。
    clone = stored_confirmed.clone_as_draft(new_plan_id="plan-va2-clone", by="alice", at=t(7))
    stored_clone = repo.create(clone)
    assert stored_clone.content.variation_attributes == stored_confirmed.content.variation_attributes
    assert repo.get("plan-va2").content.variation_attributes == {
        "SKU-1": {"COLOR": "Verde"}, "SKU-2": {"COLOR": "Negro"}
    }


def test_plan_legacy_five_key_content_doc_reads_losslessly(database) -> None:
    """v13-v16 历史**五键** content_json → 按空映射升级读取（不丢任何既有值）。"""
    repo = SQLiteListingPlanRepository(database)
    legacy = make_content()  # 历史五键内容（无 variation_attributes）
    _insert_plan_rows(database, "plan-legacy", content_doc=_content_doc_for(legacy))
    loaded = repo.get("plan-legacy")
    assert loaded is not None
    assert loaded.content.variation_attributes == {}
    assert loaded.content == legacy
    assert loaded.status is ch.ListingPlanStatus.DRAFT
    assert loaded.inventory_policy is InventoryPolicy.LEGACY_LOCAL


def test_plan_inventory_policy_roundtrips_and_old_json_defaults_to_legacy(database, db_path) -> None:
    repo = SQLiteListingPlanRepository(database)
    direct = dataclasses.replace(
        validated_plan(plan_id="plan-direct-policy"),
        inventory_policy=InventoryPolicy.CHANNEL_DIRECT,
    )

    repo.create(direct)

    loaded = repo.get(direct.plan_id)
    assert loaded == direct
    assert loaded.inventory_policy is InventoryPolicy.CHANNEL_DIRECT
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT content_json FROM listing_plan_snapshots WHERE plan_id = ?",
            (direct.plan_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert json.loads(row[0])["inventory_policy"] == "channel_direct"


def test_plan_rejects_unknown_inventory_policy_in_stored_json(database) -> None:
    repo = SQLiteListingPlanRepository(database)
    content = _content_doc_for(make_content())
    _insert_plan_rows(
        database,
        "plan-invalid-policy",
        content_doc={**content, "inventory_policy": "unrecognized"},
    )

    with pytest.raises(ConfigurationError):
        repo.get("plan-invalid-policy")


def test_plan_six_key_content_doc_roundtrips_multi_sku_isolation(database) -> None:
    """新**六键**行 roundtrip：两 SKU 各自组合独立、互不串值。"""
    repo = SQLiteListingPlanRepository(database)
    _register_second_sku(database)
    content = _variation_content(skus=("SKU-1", "SKU-2"))
    _insert_plan_rows(
        database,
        "plan-six",
        content_doc=_content_doc_for(content),
        member_skus=("SKU-1", "SKU-2"),
    )
    loaded = repo.get("plan-six")
    assert loaded is not None
    assert loaded.content == content
    assert loaded.content.variation_attributes["SKU-1"]["SIZE"] == "Talle 10"
    assert loaded.content.variation_attributes["SKU-2"]["SIZE"] == "Talle 12"
    assert loaded.content.variation_attributes["SKU-1"] != loaded.content.variation_attributes["SKU-2"]


def test_paris_content_contract_roundtrips_and_omits_absent_optional_fields() -> None:
    legacy = make_content()
    legacy_doc = channel_repository_module._content_doc(legacy)
    assert "paris_classification" not in legacy_doc
    assert "paris_pricing" not in legacy_doc
    assert "paris_description_attribute_id" not in legacy_doc
    assert channel_repository_module._decode_content_doc(legacy_doc) == legacy

    paris = make_content(
        category_id="family-1",
        paris_classification=ParisClassification("family-1", "leaf-1"),
        paris_pricing=ParisPricing(
            "store-1", "type-1", ("store-2",), {"store-2": {"sale-1": 14990}},
        ),
        paris_description_attribute_id="DESC-1",
        variation_attributes={"sale-1": {"SIZE": "M"}},
    )
    doc = channel_repository_module._content_doc(paris)
    assert doc["paris_classification"] == {"family_id": "family-1", "category_id": "leaf-1"}
    assert doc["paris_pricing"] == {
        "store_price_id": "store-1", "price_type_id": "type-1",
        "additional_store_price_ids": ["store-2"],
        "price_overrides": {"store-2": {"sale-1": 14990}},
    }
    assert doc["paris_description_attribute_id"] == "DESC-1"
    assert channel_repository_module._decode_content_doc(doc) == paris


def test_plan_content_doc_rejects_unknown_and_malformed_variation_shapes(database) -> None:
    """严格解码：未知键 / 坏形状 / 越界 SKU / 非法值一律 corrupt，不静默丢值。"""
    repo = SQLiteListingPlanRepository(database)
    base = _content_doc_for(make_content())
    bad_docs: dict[str, dict[str, object]] = {
        "unknown_seventh_key": {**base, "future_field": 1},
        "variation_not_mapping": {**base, "variation_attributes": []},
        "variation_value_not_string": {
            **base, "variation_attributes": {"SKU-1": {"COLOR": 7}}
        },
        "variation_value_empty": {
            **base, "variation_attributes": {"SKU-1": {"COLOR": ""}}
        },
        "variation_attribute_whitespace_token": {
            **base, "variation_attributes": {"SKU-1": {"COLOR AZUL": "Azul"}}
        },
        "variation_unknown_sku": {
            **base, "variation_attributes": {"SKU-NOPE": {"COLOR": "Azul"}}
        },
        "variation_inner_not_mapping": {
            **base, "variation_attributes": {"SKU-1": "Azul"}
        },
        "variation_duplicate_normalized_attribute": {
            **base, "variation_attributes": {"SKU-1": {"COLOR": "Azul", " COLOR": "Negro"}}
        },
    }
    for name, doc in bad_docs.items():
        plan_id = f"plan-bad-{name}"
        _insert_plan_rows(database, plan_id, content_doc=doc)
        with pytest.raises(ConfigurationError) as exc:
            repo.get(plan_id)
        assert exc.value.details == {"reason": "corrupt_stored_record"}, name
        with pytest.raises(ConfigurationError):
            repo.history(plan_id)
    # 缺失必填键也拒绝（不静默丢值）。
    missing_title = {k: v for k, v in base.items() if k != "title"}
    _insert_plan_rows(database, "plan-bad-missing-title", content_doc=missing_title)
    with pytest.raises(ConfigurationError) as exc:
        repo.get("plan-bad-missing-title")
    assert exc.value.details["reason"] == "corrupt_stored_record"


# ===========================================================================
# Channel Listing
# ===========================================================================

_CONFIRMED_PLAN_CACHE: dict[str, ListingPlan] = {}


def _seed_confirmed_plan(database, plan_id: str = "plan-1") -> ListingPlan:
    repo = SQLiteListingPlanRepository(database)
    existing = repo.get(plan_id)
    if existing is not None:
        return existing
    draft = validated_plan(plan_id=plan_id)
    stored = repo.create(draft)
    confirmed = stored.confirm(payload=make_payload(sec=6), by="alice", at=t(6))
    return repo.save(stored, confirmed)


def test_listing_create_external_backfill_once_and_lifecycle(database) -> None:
    confirmed = _seed_confirmed_plan(database)
    repo = SQLiteChannelListingRepository(database)
    listing = make_listing()
    stored = repo.create(listing)
    assert stored == listing
    assert repo.create(listing) == listing
    assert repo.get("acct-1", "L-1") == listing
    # 发布成功回填外部 ID（member 变体 ID 一并回填一次）。
    with_external = listing.record_external_ids(
        external_listing_id="MLA123",
        external_variant_ids={"m-L-1-SKU-1": "MLA123-1"},
    )
    saved = repo.save(listing, with_external)
    assert saved.external_listing_id == "MLA123"
    assert saved.members[0].external_variant_id == "MLA123-1"
    # 不可覆盖：把外部 ID 改成别的 → conflict。
    with pytest.raises(ConflictError) as exc:
        repo.save(saved, dataclasses.replace(saved, external_listing_id="MLA999"))
    assert exc.value.details["reason"] == "listing_external_id_not_rewritable"
    # lifecycle 变更允许（服务层冻结迁移语义；Repository 校验 token）。
    archived = saved.with_lifecycle_status(ListingLifecycleStatus.ARCHIVED)
    assert repo.save(saved, archived).lifecycle_status is ListingLifecycleStatus.ARCHIVED
    # seller_sku / 成员身份不可改；成员集合收缩/新增也拒绝。
    with pytest.raises(ConflictError):
        repo.save(
            archived,
            dataclasses.replace(
                archived,
                members=(
                    dataclasses.replace(archived.members[0], seller_sku="EXT-1"),
                ),
            ),
        )
    with pytest.raises(ConflictError):
        repo.save(
            archived,
            dataclasses.replace(
                archived,
                members=(
                    dataclasses.replace(archived.members[0], member_key="other-key"),
                ),
            ),
        )


def test_listing_supersede_keeps_old_terminal_and_external_ids(database) -> None:
    confirmed = _seed_confirmed_plan(database)
    del confirmed
    repo = SQLiteChannelListingRepository(database)
    first = make_listing(listing_key="L-1")
    stored = repo.create(first)
    with_external = stored.record_external_ids(
        external_listing_id="MLA111",
        external_variant_ids={"m-L-1-SKU-1": "MLA111-1"},
    )
    stored = repo.save(stored, with_external)
    # 外部删除：旧记录进终态（不删除、外部 ID 保留），新建 supersedes 记录。
    deleted = stored.with_lifecycle_status(ListingLifecycleStatus.EXTERNAL_DELETED)
    repo.save(stored, deleted)
    superseded = stored.supersede(new_listing_key="L-2", by="alice", at=t(30))
    new_stored = repo.create(superseded)
    assert new_stored.lifecycle_status is ListingLifecycleStatus.ACTIVE
    assert new_stored.external_listing_id is None
    assert new_stored.supersedes_listing_key == "L-1"
    old = repo.get("acct-1", "L-1")
    assert old is not None
    assert old.lifecycle_status is ListingLifecycleStatus.EXTERNAL_DELETED
    assert old.external_listing_id == "MLA111"
    by_sku = repo.list_by_sku("SKU-1")
    assert {item.listing_key for item in by_sku} == {"L-1", "L-2"}
    # 新记录发布后回填自身外部 ID，不影响旧记录（supersede 沿用旧 member key）。
    new_external = new_stored.record_external_ids(
        external_listing_id="MLA222",
        external_variant_ids={"m-L-1-SKU-1": "MLA222-1"},
    )
    repo.save(new_stored, new_external)
    assert repo.get("acct-1", "L-1").external_listing_id == "MLA111"


# ===========================================================================
# Submission + Attempt
# ===========================================================================


def _seed_submission_context(database) -> ChannelListing:
    _seed_confirmed_plan(database)
    listing_repo = SQLiteChannelListingRepository(database)
    listing = make_listing()
    return listing_repo.create(listing)


def test_submission_create_queue_send_succeed_with_attempt(database) -> None:
    _seed_submission_context(database)
    repo = SQLiteSubmissionRepository(database)
    draft = make_submission()
    created = repo.create(draft)
    assert created == draft
    assert repo.create(draft) == draft
    queued = draft.queue(at=t(21))
    queued_stored = repo.save(draft, queued)
    assert queued_stored.status is SubmissionStatus.QUEUED
    sending = queued.send_started(at=t(22))
    sending_stored = repo.save(queued_stored, sending)
    attempt = make_send_attempt(sequence=1)
    succeeded = sending_stored.succeed(attempt)
    succeeded_stored = repo.save(sending_stored, succeeded)
    assert succeeded_stored.status is SubmissionStatus.SUCCEEDED
    assert len(succeeded_stored.attempts) == 1
    assert succeeded_stored.attempts[0] == attempt
    assert repo.get("sub-1") == succeeded_stored
    # 同状态保存幂等。
    assert repo.save(succeeded_stored, succeeded_stored) == succeeded_stored


def test_submission_payload_and_identity_immutable(database) -> None:
    _seed_submission_context(database)
    repo = SQLiteSubmissionRepository(database)
    draft = make_submission()
    stored = repo.create(draft)
    other_payload = dataclasses.replace(
        draft, payload=make_payload({"title": "Hackeado"}, sec=99)
    )
    with pytest.raises(ConflictError) as exc:
        repo.save(stored, other_payload)
    assert exc.value.details["reason"] == "submission_identity_or_payload_changed"
    with pytest.raises(ConflictError):
        repo.save(stored, dataclasses.replace(stored, listing_key="L-2"))


def test_plan_manifest_envelope_payload_roundtrip(database) -> None:
    """计划冻结 payload 可以是逐 Listing 整组清单 envelope（嵌套数组/映射）：
    Repository 持久化逐字节一致，不限制 payload 形状。"""
    repo = SQLiteListingPlanRepository(database)
    draft = validated_plan(plan_id="plan-manifest")
    repo.create(draft)
    edited = draft.update_draft(content=make_content(title="Manifesto"), at=t(5))
    repo.save(draft, edited)
    envelope = {
        "listing_payloads": [
            {"internal_sku": "SKU-1",
             "payload": {"title": "A", "pictures": ["p1", "p2"], "attrs": {"x": 1}}},
            {"internal_sku": "SKU-2",
             "payload": {"title": "B", "pictures": ["p3"], "attrs": {"y": 2}}},
        ]
    }
    confirmed = edited.confirm(payload=make_payload(doc=envelope, sec=6), by="alice", at=t(6))
    stored = repo.save(edited, confirmed)
    assert stored.status is ListingPlanStatus.CONFIRMED
    loaded = repo.get("plan-manifest")
    assert loaded is not None and loaded.frozen_payload is not None
    assert loaded.frozen_payload.payload_bytes == ch.canonical_json_bytes(envelope)
    assert loaded.frozen_payload.payload_bytes == stored.frozen_payload.payload_bytes
    # 不同 envelope（任一子文档漂移）→ payload 不可覆盖。
    drifted_envelope = dataclasses.replace(
        stored,
        frozen_payload=make_payload(
            doc={"listing_payloads": [{"internal_sku": "SKU-1",
                                        "payload": {"title": "C", "pictures": []}}]},
            sec=7,
        ),
    )
    with pytest.raises(ConflictError):
        repo.save(stored, drifted_envelope)


def test_submission_per_listing_documents_roundtrip_byte_exact(database) -> None:
    """不同 Listing 的 Submission 携带各自逐 Listing 文档（含图片数组等嵌套）：
    Repository roundtrip 逐字节一致、互不串线；payload 一经写入不可覆盖。"""
    listing = _seed_submission_context(database)
    listing_repo = SQLiteChannelListingRepository(database)
    listing_repo.create(make_listing(listing_key="L-2", plan_id="plan-1"))
    assert listing is not None
    repo = SQLiteSubmissionRepository(database)
    doc_a = {"title": "A", "price_clp": 10990, "quantity": 5,
             "pictures": ["img-a-1", "img-a-2"], "attrs": {"color": "azul"}}
    doc_b = {"title": "B", "price_clp": 9990, "quantity": 2,
             "pictures": ["img-b-1"], "attrs": {"color": "negro"}}
    sub_a = make_submission(submission_id="sub-per-a", listing_key="L-1", plan_id="plan-1",
                            payload=make_payload(doc=doc_a, sec=5))
    sub_b = make_submission(submission_id="sub-per-b", listing_key="L-2", plan_id="plan-1",
                            payload=make_payload(doc=doc_b, sec=6))
    stored_a = repo.create(sub_a)
    stored_b = repo.create(sub_b)
    assert stored_a.payload.payload_bytes == ch.canonical_json_bytes(doc_a)
    assert stored_b.payload.payload_bytes == ch.canonical_json_bytes(doc_b)
    assert stored_a.payload.payload_bytes != stored_b.payload.payload_bytes
    assert repo.get("sub-per-a").payload.payload_bytes == ch.canonical_json_bytes(doc_a)
    assert repo.get("sub-per-b").payload.payload_bytes == ch.canonical_json_bytes(doc_b)
    # 各自 payload 一经写入不可覆盖（内容漂移 → conflict）。
    with pytest.raises(ConflictError):
        repo.save(stored_a, dataclasses.replace(stored_a, payload=make_payload(doc_b, sec=9)))


def test_submission_illegal_transitions_and_attempt_rules(database) -> None:
    _seed_submission_context(database)
    repo = SQLiteSubmissionRepository(database)
    draft = make_submission()
    stored = repo.create(draft)
    # draft → succeeded 非法。
    with pytest.raises(InvalidStateError):
        repo.save(stored, dataclasses.replace(stored, status=SubmissionStatus.SUCCEEDED))
    # 同状态 attempt 追加非法（attempt 必须随状态迁移）。
    with pytest.raises(InvalidStateError) as exc:
        repo.save(stored, dataclasses.replace(stored, attempts=(make_send_attempt(),)))
    assert exc.value.details["reason"] == "attempts_require_status_transition"
    queued = stored.queue(at=t(21))
    queued_s = repo.save(stored, queued)
    sending = queued_s.send_started(at=t(22))
    sending_s = repo.save(queued_s, sending)
    succeeded_s = repo.save(sending_s, sending_s.succeed(make_send_attempt(sequence=1)))
    # 非法回退：attempts 收缩（succeeded 后保存去掉 attempt）→ 拒绝。
    with pytest.raises(InvalidStateError):
        repo.save(
            succeeded_s,
            dataclasses.replace(succeeded_s, attempts=(), updated_at=t(50)),
        )


def test_submission_unknown_and_resubmit_new_identity(database) -> None:
    _seed_submission_context(database)
    repo = SQLiteSubmissionRepository(database)
    draft = make_submission(submission_id="sub-1")
    repo.create(draft)
    queued_s = repo.save(draft, draft.queue(at=t(21)))
    sending_s = repo.save(queued_s, queued_s.send_started(at=t(22)))
    unknown = repo.save(
        sending_s, sending_s.mark_unknown(make_send_attempt(sequence=1, outcome="unknown"))
    )
    assert unknown.status is SubmissionStatus.UNKNOWN
    assert unknown.attempts[0].uncertain_reason is UncertainReason.TIMEOUT
    # UNKNOWN 必须先对账；reconciling → failed（明确失败，带 classify 错误）。
    reconciling = repo.save(unknown, unknown.reconcile_start(at=t(25)))
    reconcile_attempt = SubmissionAttempt(
        attempt_id="att-sub-1-2",
        submission_id="sub-1",
        sequence=2,
        kind=ch.AttemptKind.RECONCILE,
        outcome=ch.AttemptOutcome.FAILED,
        started_at=t(26),
        finished_at=t(27),
        exchange=make_exchange(sec=26),
        error=ChannelError(
            kind=ChannelFailureKind.LISTING,
            message="el listing no existe",
            occurred_at=t(27),
        ),
    )
    failed = repo.save(reconciling, reconciling.reconcile_failed(reconcile_attempt))
    assert failed.status is SubmissionStatus.FAILED
    # 显式重新提交 → 新 Submission（新 id、引用旧记录）；旧记录保持终态。
    from commerce_ops.application.channel.operations import resubmit_submission

    ctx = ExecutionContext(
        actor="alice",
        source=Source.WEB,
        capabilities=capabilities_for_role(Role.PUBLISHER),
        request_id="r-1",
    )
    new_draft = resubmit_submission(
        ctx, failed, new_submission_id="sub-2", created_at=t(30)
    )
    assert new_draft.resubmits_submission_id == "sub-1"
    repo.create(new_draft)
    assert repo.get("sub-2") == new_draft
    assert repo.get("sub-1").status is SubmissionStatus.FAILED


def test_submission_delete_draft_only(database) -> None:
    _seed_submission_context(database)
    repo = SQLiteSubmissionRepository(database)
    draft = make_submission(submission_id="sub-del")
    repo.create(draft)
    repo.delete_draft("sub-del")
    assert repo.get("sub-del") is None
    kept = make_submission(submission_id="sub-keep")
    repo.create(kept)
    queued = repo.save(kept, kept.queue(at=t(21)))
    assert queued.status is SubmissionStatus.QUEUED
    with pytest.raises(InvalidStateError):
        repo.delete_draft("sub-keep")


def test_submission_list_queued_and_by_listing(database) -> None:
    _seed_submission_context(database)
    repo = SQLiteSubmissionRepository(database)
    one = make_submission(submission_id="sub-1")
    two = make_submission(submission_id="sub-2")
    repo.create(one)
    one_q = repo.save(one, one.queue(at=t(21)))
    two_d = repo.create(two)
    queued = repo.list_queued()
    assert [item.submission_id for item in queued] == ["sub-1"]
    # list_by_listing：created_at / submission_id 升序（同刻 sub-1 在前）；tuple 返回。
    assert repo.list_by_listing("acct-1", "L-1") == (one_q, two_d)


def test_submission_tamper_fails_closed(database, db_path) -> None:
    _seed_submission_context(database)
    repo = SQLiteSubmissionRepository(database)
    draft = make_submission(submission_id="sub-t")
    stored = repo.create(draft)
    assert stored == draft
    # payload/身份列由 trigger 锁定；对**可变**状态元数据列灌控制字符 → 读回损坏。
    conn = _raw(db_path)
    conn.execute(
        "UPDATE submissions SET blocked_reason = char(1)"
        " WHERE submission_id = 'sub-t'"
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("sub-t")
    assert exc.value.details["reason"] == "corrupt_stored_record"
    # 恢复合法值后可正常读回（draft 允许带 blocked_reason？draft 语义：不携带——
    # decode 由 Submission 构造器按 status 校验 blocked 元数据与 draft 组合无约束，
    # 但为保持行形状一致，这里直接验证损坏路径后不再读取）。


# ===========================================================================
# Job（claim/finish/租约/串行/恢复）
# ===========================================================================


def _seed_queued_submission(database, submission_id: str = "sub-1") -> Submission:
    _seed_submission_context(database)
    repo = SQLiteSubmissionRepository(database)
    draft = make_submission(submission_id=submission_id)
    repo.create(draft)
    return repo.save(draft, draft.queue(at=t(21)))


def make_job(job_id: str = "job-1", submission_id: str = "sub-1",
             job_type: str = "channel.publish", **overrides: object) -> Job:
    defaults: dict[str, object] = {
        "job_id": job_id,
        "job_type": job_type,
        "submission_id": submission_id,
        "created_by": "system:channel-worker",
        "created_at": t(22),
    }
    defaults.update(overrides)
    return Job(**defaults)  # type: ignore[arg-type]


def test_job_create_claim_finish_cycle(database) -> None:
    _seed_queued_submission(database)
    repo = SQLiteChannelJobRepository(database)
    job = make_job()
    created = repo.create(job)
    assert created == job
    assert repo.create(job) == job
    # 领取（原子 CAS）：返回 running Job（started_at=claimed_at）。
    claimed = repo.claim("job-1", worker_id="worker-1", claimed_at=t(23))
    assert claimed is not None
    assert claimed.status is JobStatus.RUNNING
    assert claimed.started_at == t(23)
    # 二次领取返回 None（不是 pending）。
    assert repo.claim("job-1", worker_id="worker-1", claimed_at=t(24)) is None
    # finish：running → succeeded（校验 lease owner）。
    done = claimed.succeed(at=t(25))
    finished = repo.finish(claimed, done, worker_id="worker-1")
    assert finished.status is JobStatus.SUCCEEDED
    assert finished.finished_at == t(25)
    # 错误 worker 或过期 previous → 冲突。
    with pytest.raises(ConflictError):
        repo.finish(claimed, done, worker_id="worker-2")


@pytest.mark.parametrize("entry", ["repository", "store"])
def test_channel_job_insert_rejects_sku_with_pending_inventory_distribution(database, entry) -> None:
    _seed_queued_submission(database)
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO inventory_distributions VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("synthetic-dist", "synthetic-op", "synthetic-product", "tester", "synthetic-key",
                 "synthetic pending lock", "UNKNOWN",
                 json.dumps({"items": [{"internal_sku": "SKU-1", "status": "UNKNOWN"}]}),
                 t(22).isoformat(), t(22).isoformat()),
            )
        with pytest.raises(ConflictError):
            if entry == "repository":
                SQLiteChannelJobRepository(database).create(make_job())
            else:
                SQLiteChannelStore(database).create_job(make_job())
        assert conn.execute("SELECT count(*) FROM channel_jobs").fetchone()[0] == 0
    finally:
        conn.close()


def test_job_concurrent_claim_single_winner(database) -> None:
    _seed_queued_submission(database)
    repo = SQLiteChannelJobRepository(database)
    job = make_job()
    repo.create(job)
    results: list[Job | None] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(worker: str) -> None:
        try:
            barrier.wait(timeout=10)
            claimed = repo.claim("job-1", worker_id=worker, claimed_at=t(23))
        except Exception as exc:  # noqa: BLE001
            with lock:
                results.append(exc)
            return
        with lock:
            results.append(claimed)

    threads = [threading.Thread(target=run, args=(f"worker-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(isinstance(item, Exception) for item in results)
    winners = [item for item in results if item is not None]
    assert len(winners) == 1
    assert winners[0].status is JobStatus.RUNNING


def test_job_same_sku_serialization(database) -> None:
    """同 SKU：第二个 Job 在第一个 running（租约未过期）期间 claim 返回 None；
    finish 之后放行。"""
    _seed_queued_submission(database, submission_id="sub-1")
    submission_repo = SQLiteSubmissionRepository(database)
    second_draft = make_submission(submission_id="sub-2")
    second_draft = dataclasses.replace(second_draft, listing_key="L-1")
    submission_repo.create(second_draft)
    second_q = submission_repo.save(second_draft, second_draft.queue(at=t(21)))
    assert second_q.status is SubmissionStatus.QUEUED
    job_repo = SQLiteChannelJobRepository(database)
    job_a = job_repo.create(make_job(job_id="job-a", submission_id="sub-1"))
    job_b = job_repo.create(make_job(job_id="job-b", submission_id="sub-2"))
    claimed_a = job_repo.claim("job-a", worker_id="worker-1", claimed_at=t(23))
    assert claimed_a is not None
    # 同 SKU 的 job-b 在 A 未结束时不可领取（稳定串行）。
    assert job_repo.claim("job-b", worker_id="worker-1", claimed_at=t(23)) is None
    done_a = claimed_a.succeed(at=t(25))
    job_repo.finish(claimed_a, done_a, worker_id="worker-1")
    claimed_b = job_repo.claim("job-b", worker_id="worker-1", claimed_at=t(26))
    assert claimed_b is not None
    assert claimed_b.job_id == "job-b"


def test_job_heartbeat_and_expired_lease_recovery(database) -> None:
    """Worker 崩溃：租约过期后 expire_lost_leases 原子恢复 unknown，且不再阻塞
    同 SKU 工作（重启后可领新 Job）。"""
    _seed_queued_submission(database, submission_id="sub-1")
    submission_repo = SQLiteSubmissionRepository(database)
    second_draft = make_submission(submission_id="sub-2")
    submission_repo.create(second_draft)
    second_q = submission_repo.save(second_draft, second_draft.queue(at=t(21)))
    job_repo = SQLiteChannelJobRepository(database)
    job_a = job_repo.create(make_job(job_id="job-a", submission_id="sub-1"))
    job_b = job_repo.create(make_job(job_id="job-b", submission_id="sub-2"))
    claimed = job_repo.claim("job-a", worker_id="worker-1", claimed_at=t(23))
    assert claimed is not None
    # 心跳续租后仍然阻塞同 SKU（lease 未过期）。
    job_repo.heartbeat("job-a", worker_id="worker-1", at=t(29))
    assert job_repo.claim("job-b", worker_id="worker-1", claimed_at=t(30)) is None
    # 租约在 heartbeat 后延长到 t(329)；过期（t(330)）→ 原子恢复 unknown。
    expired = job_repo.expire_lost_leases(at=t(29 + 301))
    assert [job.job_id for job in expired] == ["job-a"]
    assert expired[0].status is JobStatus.UNKNOWN
    assert expired[0].finished_at == t(29 + 301)
    # 语义列原样（started_at 保留），租约已清（DB 层断言）。
    conn = _raw(db_path_for(database))
    try:
        row = conn.execute(
            "SELECT lease_owner, lease_expires_at, status FROM channel_jobs"
            " WHERE job_id = 'job-a'"
        ).fetchone()
    finally:
        conn.close()
    assert row[0] is None and row[1] is None and row[2] == "unknown"
    claimed_b = job_repo.claim("job-b", worker_id="worker-1", claimed_at=t(29 + 302))
    assert claimed_b is not None
    assert second_q.status is SubmissionStatus.QUEUED


def test_job_cancel_pending_only(database) -> None:
    _seed_queued_submission(database)
    repo = SQLiteChannelJobRepository(database)
    job = make_job()
    repo.create(job)
    canceled = job.cancel(by="alice", at=t(24))
    stored = repo.cancel(job, canceled)
    assert stored.status is JobStatus.CANCELED
    with pytest.raises(InvalidStateError):
        repo.cancel(stored, stored)  # 终态不可再迁移


def test_job_list_ready_orders_by_creation(database) -> None:
    _seed_queued_submission(database, submission_id="sub-1")
    submission_repo = SQLiteSubmissionRepository(database)
    second = make_submission(submission_id="sub-2")
    submission_repo.create(second)
    second_q = submission_repo.save(second, second.queue(at=t(21)))
    del second_q
    repo = SQLiteChannelJobRepository(database)
    repo.create(make_job(job_id="job-2", submission_id="sub-2", created_at=t(25)))
    repo.create(make_job(job_id="job-1", submission_id="sub-1", created_at=t(23)))
    ready = repo.list_ready()
    assert [job.job_id for job in ready] == ["job-1", "job-2"]
    assert [job.job_id for job in SQLiteChannelStore(database).list_pending_jobs()] == [
        "job-1",
        "job-2",
    ]


def test_job_state_machine_rejected_writes(database) -> None:
    _seed_queued_submission(database)
    repo = SQLiteChannelJobRepository(database)
    job = make_job()
    repo.create(job)
    # create 只接受 pending（DTO 先构造 running，repo 拒绝）。
    with pytest.raises(InvalidStateError):
        repo.create(job.start(at=t(23)))
    # finish 非 running（pending 直接伪造成功收尾）→ ConflictError。
    forged_done = dataclasses.replace(
        job,
        status=JobStatus.SUCCEEDED,
        started_at=t(23),
        finished_at=t(25),
        updated_at=t(25),
    )
    with pytest.raises(ConflictError):
        repo.finish(job, forged_done, worker_id="worker-1")
    # heartbeat 未 running → conflict。
    with pytest.raises(ConflictError):
        repo.heartbeat("job-1", worker_id="worker-1", at=t(24))


def test_job_tamper_fails_closed(database, db_path) -> None:
    _seed_queued_submission(database)
    repo = SQLiteChannelJobRepository(database)
    job = make_job()
    repo.create(job)
    claimed = repo.claim("job-1", worker_id="worker-1", claimed_at=t(23))
    assert claimed is not None
    conn = _raw(db_path)
    conn.execute("UPDATE channel_jobs SET lease_owner = 'worker-2' WHERE job_id = 'job-1'")
    conn.close()
    with pytest.raises(ConflictError):
        repo.finish(claimed, claimed.succeed(at=t(25)), worker_id="worker-1")
    # 状态列有 DB CHECK 兜底（bogus 直接被拒）；对可变 note 列灌控制字符 → 读回损坏。
    conn = _raw(db_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE channel_jobs SET status = 'bogus' WHERE job_id = 'job-1'"
        )
    conn.execute(
        "UPDATE channel_jobs SET note = char(1) WHERE job_id = 'job-1'"
    )
    conn.close()
    with pytest.raises(ConfigurationError):
        repo.get("job-1")


# ===========================================================================
# Observed Snapshot
# ===========================================================================


def make_snapshot(listing_key: str = "L-1", sec: int = 50, **overrides: object) -> ObservedSnapshot:
    defaults: dict[str, object] = {
        "listing_key": listing_key,
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": "acct-1",
        "observed_at": t(sec),
        "external_listing_id": "MLA123",
        "values": {"channel_status": "active", "price_clp": 10990, "available_units": 3},
    }
    defaults.update(overrides)
    return ObservedSnapshot(**defaults)  # type: ignore[arg-type]


def _seed_listing(database, listing_key: str = "L-1") -> ChannelListing:
    _seed_confirmed_plan(database)
    listing_repo = SQLiteChannelListingRepository(database)
    listing = make_listing(listing_key=listing_key)
    return listing_repo.create(listing)


def test_snapshot_put_get_overwrite_newer_only(database) -> None:
    _seed_listing(database)
    repo = SQLiteObservedSnapshotRepository(database)
    first = make_snapshot(sec=50, values={"channel_status": "active"})
    stored = repo.put(first)
    assert stored == first
    assert repo.get("acct-1", "L-1") == first
    newer = make_snapshot(sec=70, values={"channel_status": "paused", "price_clp": 12000})
    updated = repo.put(newer)
    assert updated == newer
    # 更旧的成功观测不会覆盖（stale write 拒绝，旧值仍在 —— 不删除、不降级）。
    with pytest.raises(InvalidStateError) as exc:
        repo.put(make_snapshot(sec=60))
    assert exc.value.details["reason"] == "stale_snapshot_write"
    assert repo.get("acct-1", "L-1") == newer
    # 同刻同内容幂等；同刻异内容冲突。
    assert repo.put(newer) == newer
    with pytest.raises(ConflictError):
        repo.put(make_snapshot(sec=70, values={"channel_status": "active"}))
    # 每个 Listing 独立缓存：另一 Listing 的记录互不影响。
    _seed_listing(database, listing_key="L-2")
    other = make_snapshot(listing_key="L-2", sec=80)
    repo.put(other)
    assert repo.get("acct-1", "L-1").observed_at == t(70)
    assert repo.get("acct-1", "L-2") == other
    # 查询失败不删除旧 snapshot：本类没有 delete；两次失败后仍返回最近成功记录。
    assert repo.get("acct-1", "L-1").observed_at == t(70)
    assert repo.get("acct-1", "L-missing") is None


def test_snapshot_must_reference_local_listing(database) -> None:
    _seed_listing(database)
    repo = SQLiteObservedSnapshotRepository(database)
    with pytest.raises(InvalidStateError):
        repo.put(make_snapshot(listing_key="L-ghost"))
    with pytest.raises(InvalidArgumentError) as exc:
        repo.put(make_snapshot(channel=Channel.PARIS))
    assert exc.value.details["reason"] == "channel_mismatch"


def test_snapshot_values_scalar_and_tamper(database, db_path) -> None:
    _seed_listing(database)
    repo = SQLiteObservedSnapshotRepository(database)
    repo.put(make_snapshot())
    # 观测值只允许 int/str（bool/嵌套由构造层拒绝）。
    with pytest.raises(InvalidArgumentError):
        make_snapshot(values={"ok": True})
    with pytest.raises(InvalidArgumentError):
        make_snapshot(values={"nested": {"a": 1}})
    # 篡改 values_json → fail-closed（非 JSON 安全标量：浮点无法 canonical 往返）。
    conn = _raw(db_path)
    conn.execute(
        "UPDATE channel_observed_snapshots SET values_json ="
        " '{\"channel_status\":\"active\",\"tampered\":1.5}'"
    )
    conn.close()
    with pytest.raises(ConfigurationError):
        repo.get("acct-1", "L-1")


# ===========================================================================
# 完整链路（Browser 一次发布动作的持久化形状）
# ===========================================================================


def test_snapshot_rejects_sensitive_value_keys_zero_write(database) -> None:
    """ObservedSnapshot.values 敏感命名键在任何 DB 写入前拒绝（零写入）；
    已有最近成功快照不被破坏；普通观测键不受影响。"""
    _seed_listing(database)
    repo = SQLiteObservedSnapshotRepository(database)
    baseline = make_snapshot(
        sec=50, values={"channel_status": "active", "price_clp": 10990,
                        "available_units": 3}
    )
    stored = repo.put(baseline)
    assert stored == baseline
    sensitive_keys = (
        "access_token",
        "client_secret",
        "password",
        "credential",
        "private_key",
        "api_key",
        "authorization",
        "auth",
        "session",
        "cookie",
        "AccessToken",
        "client-secret",
    )
    for key in sensitive_keys:
        hostile = make_snapshot(sec=200, values={key: "dGVzdC1zZWNyZXQ="})
        with pytest.raises(InvalidArgumentError) as exc:
            repo.put(hostile)
        assert exc.value.details == {"field": "values", "reason": "sensitive_key"}
        # 零写入：旧快照原样保留，无新行/覆盖。
        assert repo.get("acct-1", "L-1") == baseline
    conn = _raw(db_path_for(database))
    try:
        count = conn.execute(
            "SELECT count(*) FROM channel_observed_snapshots"
            " WHERE channel_account_key = 'acct-1' AND listing_key = 'L-1'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1
    # 无敏感键的普通观测照常可写（含大小写无关的合法键）。
    normal = make_snapshot(
        sec=210, values={"channel_status": "paused", "price_clp": 12990}
    )
    assert repo.put(normal) == normal


def test_snapshot_tampered_sensitive_value_keys_fail_closed(database, db_path) -> None:
    """绕过 Repository 篡改入库的敏感命名键：读回报稳定 corrupt 错误。"""
    _seed_listing(database)
    repo = SQLiteObservedSnapshotRepository(database)
    repo.put(make_snapshot(sec=50, values={"channel_status": "active"}))
    conn = _raw(db_path)
    conn.execute(
        "UPDATE channel_observed_snapshots SET values_json ="
        " '{\"channel_status\":\"active\",\"access_token\":\"x\"}'"
        " WHERE channel_account_key = 'acct-1' AND listing_key = 'L-1'"
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("acct-1", "L-1")
    assert exc.value.details["reason"] == "corrupt_stored_record"


def test_full_publish_chain_persistence_shape(database, db_path) -> None:
    """Plan 确认 → Listing → Submission → Job → Attempt/观测 —— 全部经 Repository
    持久化且读回一致（追踪链 FK/唯一约束保持）。"""
    confirmed = _seed_confirmed_plan(database)
    assert confirmed.status is ListingPlanStatus.CONFIRMED
    listing_repo = SQLiteChannelListingRepository(database)
    listing = listing_repo.create(make_listing())
    submission_repo = SQLiteSubmissionRepository(database)
    draft = make_submission()
    submission_repo.create(draft)
    queued = submission_repo.save(draft, draft.queue(at=t(21)))
    job_repo = SQLiteChannelJobRepository(database)
    job_repo.create(make_job())
    claimed = job_repo.claim("job-1", worker_id="worker-1", claimed_at=t(23))
    assert claimed is not None
    # Submission 同步 sending（Worker 事务外执行渠道 IO，先簿记后收尾）。
    sending = submission_repo.save(queued, queued.send_started(at=t(22)))
    listing = listing_repo.save(
        listing,
        listing.record_external_ids(
            external_listing_id="MLA123",
            external_variant_ids={"m-L-1-SKU-1": "MLA123-1"},
        ),
    )
    assert listing.external_listing_id == "MLA123"
    attempt = make_send_attempt(sequence=1)
    succeeded = submission_repo.save(sending, sending.succeed(attempt))
    assert succeeded.status is SubmissionStatus.SUCCEEDED
    done = claimed.succeed(at=t(25))
    job_repo.finish(claimed, done, worker_id="worker-1")
    snap_repo = SQLiteObservedSnapshotRepository(database)
    snap_repo.put(
        make_snapshot(external_listing_id="MLA123",
                      values={"channel_status": "active", "price_clp": 10990})
    )
    # 读回一致性 + DB 引用完整。
    assert SQLiteDatabase(db_path).foreign_key_check() == ()
    assert listing_repo.get("acct-1", "L-1").external_listing_id == "MLA123"
    assert submission_repo.get("sub-1").status is SubmissionStatus.SUCCEEDED
    assert job_repo.get("job-1").status is JobStatus.SUCCEEDED
    assert snap_repo.get("acct-1", "L-1").external_listing_id == "MLA123"


def test_repositories_fail_closed_before_migration(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "unmigrated.db"))
    reads = (
        lambda: SQLiteChannelAccountRepository(database).list(),
        lambda: SQLiteChannelPriceRepository(database).current("acct-1", "SKU-1"),
        lambda: SQLiteListingPlanRepository(database).get("plan-1"),
        lambda: SQLiteChannelListingRepository(database).get("acct-1", "L-1"),
        lambda: SQLiteSubmissionRepository(database).get("sub-1"),
        lambda: SQLiteChannelJobRepository(database).get("job-1"),
        lambda: SQLiteObservedSnapshotRepository(database).get("acct-1", "L-1"),
    )
    for read in reads:
        with pytest.raises(ConfigurationError) as exc:
            read()
        assert exc.value.details["reason"] == "schema_not_initialized"


def test_paris_publish_recovery_prepares_and_confirms_linked_child_atomically(database) -> None:
    from dataclasses import replace

    from commerce_ops.application.channel.paris_publish_recovery import ParisPublishRecoveryService
    from commerce_ops.application.channel.payload import ComposedPlanPayloads

    class RecoveryWriteGate(_AllowChannelWrites):
        def require_write_allowed_in_transaction(self, context, operation, conn):
            assert operation == "channel.publish"
            assert conn.in_transaction

    gate = RecoveryWriteGate()
    store = SQLiteChannelStore(database)
    account = make_account(channel=Channel.PARIS, key="paris-recovery")
    SQLiteChannelAccountRepository(database).create(account)
    source_id = "paris-source-recovery-test"
    content = make_content(
        category_id="source-category",
        paris_classification=ParisClassification("source-category", "source-category"),
        paris_pricing=ParisPricing("store-price-1", "price-type-1"),
    )
    source = validated_plan(
        plan_id=source_id, channel=Channel.PARIS, channel_account_key="paris-recovery",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, content=content,
        adapter_version="paris.adapter.v1", rules_version="rules.v3",
        schema_version="paris.publish.v2",
    )
    store.save_plan(source)
    source = source.confirm(
        make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        by="alice", at=t(5),
    )
    store.save_plan(source, expected_status=ListingPlanStatus.DRAFT)
    from commerce_ops.application.channel.services import _derive_listing_keys
    listing_key, _ = _derive_listing_keys(source)[0]
    source_listing = make_listing(
        listing_key=listing_key, plan_id=source_id, channel=Channel.PARIS,
        channel_account_key="paris-recovery", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(ListingMember(
            member_key=f"m-{listing_key}-SKU-1", product_key="pkey-1",
            variant_key="var-SKU-1", internal_sku="SKU-1",
        ),),
    )
    store.save_listing(source_listing)
    failed = make_submission(
        submission_id="sub-paris-failed", listing_key=listing_key, plan_id=source_id,
        channel=Channel.PARIS, channel_account_key="paris-recovery",
        payload=make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        created_at=t(20),
    )
    store.save_submission(failed)
    failed_queued = failed.queue(at=t(21))
    store.save_submission(failed_queued, expected_status=SubmissionStatus.DRAFT)
    failed_sending = failed_queued.send_started(at=t(39))
    store.save_submission(failed_sending, expected_status=SubmissionStatus.QUEUED)
    failed_attempt = dataclasses.replace(make_send_attempt("sub-paris-failed", outcome="failed"),
        error=ChannelError(
            kind=ChannelFailureKind.SKU,
            message="la configuración de producto no es válida",
            code="product.validation_failed",
            details={"http_status": 400, "validation_errors": [{
                "field": "product",
                "message": 'La categoría "source-category" no está disponible para la familia "source-category". Verifique category_family.',
            }]},
            occurred_at=t(41),
            no_remote_side_effect=True,
        ),
    )
    failed = failed_sending.fail(failed_attempt)
    store.save_submission(failed)
    generic_bad_request = make_submission(
        submission_id="sub-paris-generic-400", listing_key=listing_key, plan_id=source_id,
        channel=Channel.PARIS, channel_account_key="paris-recovery",
        payload=make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        created_at=t(19),
    )
    store.save_submission(generic_bad_request)
    generic_queued = generic_bad_request.queue(at=t(20))
    store.save_submission(generic_queued, expected_status=SubmissionStatus.DRAFT)
    generic_sending = generic_queued.send_started(at=t(39))
    store.save_submission(generic_sending, expected_status=SubmissionStatus.QUEUED)
    generic_attempt = dataclasses.replace(make_send_attempt("sub-paris-generic-400", outcome="failed"), error=ChannelError(
        kind=ChannelFailureKind.ACCOUNT, message="request rejected", code="bad_request",
        details={"http_status": 400}, occurred_at=t(42), no_remote_side_effect=True,
    ))
    store.save_submission(generic_sending.fail(generic_attempt))
    frozen_source_submission = store.get_submission(failed.submission_id)
    ctx = _command_context(actor="publisher", role=Role.PUBLISHER, key="recovery-request")
    recovery = ParisPublishRecoveryService(store=store, write_gate=gate)
    units = recovery.list_units(ctx, source_id)
    assert units["units"][0]["eligible"] is True
    prepared = recovery.create_draft(
        ctx, source_id, [failed.submission_id], plan_id="paris-recovery-child",
        idempotency_key=ctx.idempotency_key, at=t(10),
    )
    replayed = recovery.create_draft(
        ctx, source_id, [failed.submission_id], plan_id="paris-recovery-child",
        idempotency_key=ctx.idempotency_key, at=t(10),
    )
    assert replayed["replayed"] is True
    assert replayed["plan"].plan_id == prepared["plan"].plan_id
    child = prepared["plan"]
    child_content = replace(
        child.content, category_id="correct-category",
        paris_classification=ParisClassification("correct-category", "correct-category"),
    )
    child = replace(child, content=child_content, validation=source.validation, updated_at=t(11))
    store.save_plan(child, expected_status=ListingPlanStatus.DRAFT)
    preview = recovery.preview(ctx, child.plan_id)
    assert preview["category_rejection_history"] == [{
        "channel_account_key": "paris-recovery", "product_key": "pkey-1",
        "family_id": "source-category", "category_id": "source-category",
        "reason": "category_family_unavailable", "occurred_at": t(41).isoformat(),
        "source_plan_id": source_id,
    }]
    metadata = store.get_publish_recovery(child.plan_id)
    assert metadata is not None
    confirmation = {"expected_source_fingerprint": metadata["source_fingerprint"]}
    tampered_child = replace(
        child, members=(replace(child.members[0], price_clp=19990),), updated_at=t(11),
    )
    store.save_plan(tampered_child, expected_status=ListingPlanStatus.DRAFT)
    with pytest.raises(ConflictError):
        recovery.validate_confirmation(ctx, child.plan_id, confirmation)
    store.save_plan(child, expected_status=ListingPlanStatus.DRAFT)
    recovery.validate_confirmation(ctx, child.plan_id, confirmation)
    commands = ChannelCommandService(store=store, write_gate=gate)
    from types import SimpleNamespace
    from commerce_ops.application.contracts import ExecutionContext, Source, capabilities_for_role
    from commerce_ops.cli.paris_publish_recovery import run_action, _json_value
    cli_ctx = ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), idempotency_key="cli-recovery-confirm")
    before_preview_plan = store.get_plan(child.plan_id)
    preview_result = run_action(SimpleNamespace(action="preview", plan_id=child.plan_id),
        recovery=recovery, commands=commands,
        query=SimpleNamespace(get_plan=lambda *_: store.get_plan(child.plan_id)),
        plan_checks=SimpleNamespace(run=lambda plan: plan.validation),
        payload_composer=SimpleNamespace(compose=lambda plan: ComposedPlanPayloads.single({
            "category_id": "correct-category", "price_clp": 10990,
        })), context=cli_ctx)
    assert preview_result["recovery"]["source_fingerprint"] == confirmation["expected_source_fingerprint"]
    assert preview_result["payload_count"] == 1
    assert store.get_plan(child.plan_id) == before_preview_plan
    cli_args = SimpleNamespace(action="confirm", plan_id=child.plan_id,
        expected_source_fingerprint=confirmation["expected_source_fingerprint"],
        manual_not_found=False, accept_duplicate_risk=False, reason="not ambiguous; synthetic test",
        idempotency_key=cli_ctx.idempotency_key, at=t(12))
    cli_result = run_action(cli_args, recovery=recovery, commands=commands,
        query=SimpleNamespace(get_plan=lambda *_: store.get_plan(child.plan_id)),
        plan_checks=SimpleNamespace(run=lambda plan: plan.validation),
        payload_composer=SimpleNamespace(compose=lambda plan: ComposedPlanPayloads.single({
            "category_id": "correct-category", "price_clp": 10990,
        })), context=cli_ctx)
    import json
    serialized = json.loads(json.dumps(_json_value(cli_result)))
    assert serialized["result"]["plan"]["status"] == "confirmed"
    confirmed = cli_result["result"]
    assert confirmed.plan.status is ListingPlanStatus.CONFIRMED
    assert len(confirmed.submissions) == len(confirmed.jobs) == 1
    new_submission = confirmed.submissions[0]
    assert new_submission.resubmits_submission_id == failed.submission_id
    assert new_submission.payload.payload_schema_version == "paris.publish.v2"
    assert store.get_submission(failed.submission_id) == frozen_source_submission
    assert store.get_listing("paris-recovery", listing_key) == source_listing
    assert store.get_plan(child.plan_id).members == source.members
    assert store.get_publish_recovery(child.plan_id)["confirmed_at"] is not None
    child_submission_count = len(store.list_submissions_for_plan(child.plan_id))
    later_source_attempt = make_submission(
        submission_id="sub-paris-later-failure", listing_key=listing_key, plan_id=source_id,
        channel=Channel.PARIS, channel_account_key="paris-recovery",
        payload=make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        status=SubmissionStatus.FAILED, queued_at=t(70), sending_started_at=t(79),
        created_at=t(70), attempts=(make_send_attempt("sub-paris-later-failure", outcome="failed", sec=80),),
    )
    store.save_submission(later_source_attempt)
    with pytest.raises(ConflictError):
        commands.confirm_plan(
            ctx, plan_id=child.plan_id,
            payloads=ComposedPlanPayloads.single({
                "category_id": "correct-category", "price_clp": 10990,
            }),
            recovery_confirmation=confirmation, at=t(81),
        )
    assert len(store.list_submissions_for_plan(child.plan_id)) == child_submission_count
    queued_child = new_submission
    sending_child = queued_child.send_started(at=t(14))
    store.save_submission(sending_child, expected_status=SubmissionStatus.QUEUED)
    failed_child = sending_child.fail(make_send_attempt(
        queued_child.submission_id, outcome="failed", sec=15,
    ))
    store.save_submission(failed_child, expected_status=SubmissionStatus.SENDING)
    child_job = store.get_job(confirmed.jobs[0].job_id)
    running_job = child_job.start(at=t(14))
    store.save_job(running_job, expected_status=JobStatus.PENDING)
    failed_job = running_job.fail(at=t(16))
    store.save_job(failed_job, expected_status=JobStatus.RUNNING)
    chain_ctx = _command_context(actor="publisher", role=Role.PUBLISHER, key="chain-recovery-request")
    chained = recovery.create_draft(
        chain_ctx, child.plan_id, [failed_child.submission_id],
        plan_id="paris-recovery-grandchild", idempotency_key=chain_ctx.idempotency_key, at=t(17),
    )
    assert chained["recovery"]["source_plan_id"] == child.plan_id
    assert chained["recovery"]["source_submission_ids"] == (failed_child.submission_id,)
    queued_source_id = "paris-source-queued-recovery-test"
    queued_source = validated_plan(
        plan_id=queued_source_id, channel=Channel.PARIS, channel_account_key="paris-recovery",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, content=content,
        adapter_version="paris.adapter.v1", rules_version="rules.v3",
        schema_version="paris.publish.v2",
    )
    store.save_plan(queued_source)
    queued_source = queued_source.confirm(
        make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        by="alice", at=t(90),
    )
    store.save_plan(queued_source, expected_status=ListingPlanStatus.DRAFT)
    queued_listing_key, _ = _derive_listing_keys(queued_source)[0]
    store.save_listing(make_listing(
        listing_key=queued_listing_key, plan_id=queued_source_id, channel=Channel.PARIS,
        channel_account_key="paris-recovery", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(ListingMember(
            member_key=f"m-{queued_listing_key}-SKU-1", product_key="pkey-1",
            variant_key="var-SKU-1", internal_sku="SKU-1",
        ),),
    ))
    queued = make_submission(
        submission_id="sub-paris-queued", listing_key=queued_listing_key,
        plan_id=queued_source_id, channel=Channel.PARIS, channel_account_key="paris-recovery",
        payload=make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        created_at=t(91),
    ).queue(at=t(92))
    store.save_submission(queued)
    pending = make_job("job-paris-queued", queued.submission_id, created_at=t(92))
    store.create_job(pending)
    queued_ctx = _command_context(actor="publisher", role=Role.PUBLISHER, key="queued-recovery-request")
    queued_child = recovery.create_draft(
        queued_ctx, queued_source_id, [queued.submission_id],
        plan_id="paris-recovery-queued-child", idempotency_key=queued_ctx.idempotency_key, at=t(93),
    )
    assert queued_child["plan"].status is ListingPlanStatus.DRAFT
    canceled_source = store.get_submission(queued.submission_id)
    canceled_job = store.get_job(pending.job_id)
    assert canceled_source.status is SubmissionStatus.CANCELED
    assert canceled_source.canceled_reason == "category_recovery"
    assert canceled_job.status is JobStatus.CANCELED
    queued_replay = recovery.create_draft(
        queued_ctx, queued_source_id, [queued.submission_id],
        plan_id="paris-recovery-queued-child", idempotency_key=queued_ctx.idempotency_key, at=t(93),
    )
    assert queued_replay["replayed"] is True
    with pytest.raises((ConflictError, InvalidStateError)):
        recovery.create_draft(
            _command_context(actor="publisher", role=Role.PUBLISHER, key="new-recovery-attempt"),
            source_id, [failed.submission_id], plan_id="paris-recovery-child-2",
            idempotency_key="new-recovery-attempt", at=t(13),
        )


def test_paris_publish_recovery_unknown_requires_admin_dual_attestation(database) -> None:
    from dataclasses import replace

    from commerce_ops.application.channel.paris_publish_recovery import ParisPublishRecoveryService
    from commerce_ops.application.contracts.errors import PermissionDeniedError

    class RecoveryWriteGate(_AllowChannelWrites):
        def require_write_allowed_in_transaction(self, context, operation, conn):
            assert operation == "channel.publish"
            assert conn.in_transaction

    store = SQLiteChannelStore(database)
    SQLiteChannelAccountRepository(database).create(
        make_account(channel=Channel.PARIS, key="paris-unknown-recovery")
    )
    source_id = "paris-source-unknown-recovery-test"
    source = validated_plan(
        plan_id=source_id, channel=Channel.PARIS, channel_account_key="paris-unknown-recovery",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        content=make_content(
            category_id="source-category",
            paris_classification=ParisClassification("source-category", "source-category"),
            paris_pricing=ParisPricing("store-price-1", "price-type-1"),
        ), adapter_version="paris.adapter.v1", rules_version="rules.v3",
        schema_version="paris.publish.v2",
    )
    store.save_plan(source)
    source = source.confirm(
        make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        by="alice", at=t(5),
    )
    store.save_plan(source, expected_status=ListingPlanStatus.DRAFT)
    from commerce_ops.application.channel.services import _derive_listing_keys
    listing_key = _derive_listing_keys(source)[0][0]
    store.save_listing(make_listing(
        listing_key=listing_key, plan_id=source_id, channel=Channel.PARIS,
        channel_account_key="paris-unknown-recovery",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(ListingMember(
            member_key=f"m-{listing_key}-SKU-1", product_key="pkey-1",
            variant_key="var-SKU-1", internal_sku="SKU-1",
        ),),
    ))
    unknown = make_submission(
        submission_id="sub-paris-unknown", listing_key=listing_key, plan_id=source_id,
        channel=Channel.PARIS, channel_account_key="paris-unknown-recovery",
        payload=make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        status=SubmissionStatus.UNKNOWN, queued_at=t(20), sending_started_at=t(39),
        attempts=(make_send_attempt("sub-paris-unknown", outcome="unknown"),),
    )
    store.save_submission(unknown)
    recovery = ParisPublishRecoveryService(store=store, write_gate=RecoveryWriteGate())
    publisher = _command_context(actor="publisher", role=Role.PUBLISHER, key="unknown-recovery-request")
    assert recovery.list_units(publisher, source_id)["units"][0]["unknown"] is True
    prepared = recovery.create_draft(
        publisher, source_id, [unknown.submission_id], plan_id="paris-unknown-child",
        idempotency_key=publisher.idempotency_key, at=t(40),
    )
    child = prepared["plan"]
    changed_content = replace(
        child.content,
        paris_classification=ParisClassification("source-category", "correct-category"),
        paris_pricing=ParisPricing("store-price-2", "price-type-2"),
        paris_description_attribute_id="description-attribute-2",
    )
    child = replace(child, content=changed_content, updated_at=t(41))
    store.save_plan(child, expected_status=ListingPlanStatus.DRAFT)
    preview = recovery.preview(publisher, prepared["plan"].plan_id)
    assert preview["attestation_required"] is True
    assert preview["unknown_submission_ids"] == [unknown.submission_id]
    field_diffs = {item["field"]: item for item in preview["differences"]}
    assert field_diffs["paris_classification.category_id"]["before"] == "source-category"
    assert field_diffs["paris_classification.category_id"]["after"] == "correct-category"
    assert field_diffs["paris_pricing.store_price_id"]["after"] == "store-price-2"
    assert field_diffs["paris_pricing.price_type_id"]["after"] == "price-type-2"
    assert field_diffs["paris_description_attribute_id"]["after"] == "description-attribute-2"
    fingerprint = preview["source_fingerprint"]
    for role, confirmation in (
        (Role.PUBLISHER, {"expected_source_fingerprint": fingerprint,
                          "manual_not_found": True, "duplicate_risk_acknowledged": True,
                          "reason": "verified manually"}),
        (Role.ADMIN, {"expected_source_fingerprint": fingerprint,
                      "manual_not_found": True, "duplicate_risk_acknowledged": False,
                      "reason": "verified manually"}),
        (Role.ADMIN, {"expected_source_fingerprint": fingerprint,
                      "manual_not_found": False, "duplicate_risk_acknowledged": True,
                      "reason": "verified manually"}),
    ):
        with pytest.raises(PermissionDeniedError):
            recovery.validate_confirmation(
                _command_context(actor=role.value, role=role, key=f"confirm-{role.value}"),
                prepared["plan"].plan_id, confirmation,
            )
    admin = _command_context(actor="admin", role=Role.ADMIN, key="unknown-admin-confirm")
    from types import SimpleNamespace
    from commerce_ops.application.contracts import ExecutionContext, Source, capabilities_for_role
    from commerce_ops.cli.paris_publish_recovery import run_action
    cli_admin = ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), idempotency_key="missing-attestation")
    with pytest.raises(PermissionDeniedError):
        run_action(SimpleNamespace(action="confirm", plan_id=prepared["plan"].plan_id,
            expected_source_fingerprint=fingerprint, manual_not_found=True,
            accept_duplicate_risk=False, reason="synthetic refusal"), recovery=recovery,
            commands=object(), query=object(), plan_checks=object(), payload_composer=object(),
            context=cli_admin)
    assert recovery.validate_confirmation(
        admin, prepared["plan"].plan_id,
        {"expected_source_fingerprint": fingerprint, "manual_not_found": True,
         "duplicate_risk_acknowledged": True, "reason": "verified absence and accepted duplicate risk"},
    )["unknown_submission_ids"] == (unknown.submission_id,)


def test_paris_publish_recovery_source_attempt_drift_keeps_child_draft_without_writes(database) -> None:
    from dataclasses import replace

    from commerce_ops.application.channel.paris_publish_recovery import ParisPublishRecoveryService
    from commerce_ops.application.channel.payload import ComposedPlanPayloads

    class RecoveryWriteGate(_AllowChannelWrites):
        def require_write_allowed_in_transaction(self, context, operation, conn):
            assert operation == "channel.publish"
            assert conn.in_transaction

    store = SQLiteChannelStore(database)
    account_key = "paris-source-drift-recovery"
    SQLiteChannelAccountRepository(database).create(
        make_account(channel=Channel.PARIS, key=account_key)
    )
    source_id = "paris-source-drift-recovery-test"
    content = make_content(
        category_id="source-category",
        paris_classification=ParisClassification("source-category", "source-category"),
        paris_pricing=ParisPricing("store-price-1", "price-type-1"),
    )
    source = validated_plan(
        plan_id=source_id, channel=Channel.PARIS, channel_account_key=account_key,
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, content=content,
        adapter_version="paris.adapter.v1", rules_version="rules.v3",
        schema_version="paris.publish.v2",
    )
    store.save_plan(source)
    source = source.confirm(
        make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        by="alice", at=t(5),
    )
    store.save_plan(source, expected_status=ListingPlanStatus.DRAFT)
    from commerce_ops.application.channel.services import _derive_listing_keys
    listing_key = _derive_listing_keys(source)[0][0]
    store.save_listing(make_listing(
        listing_key=listing_key, plan_id=source_id, channel=Channel.PARIS,
        channel_account_key=account_key,
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(ListingMember(
            member_key=f"m-{listing_key}-SKU-1", product_key="pkey-1",
            variant_key="var-SKU-1", internal_sku="SKU-1",
        ),),
    ))
    original = make_submission(
        submission_id="sub-paris-source-drift-original", listing_key=listing_key,
        plan_id=source_id, channel=Channel.PARIS, channel_account_key=account_key,
        payload=make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        status=SubmissionStatus.FAILED, queued_at=t(20), sending_started_at=t(39),
        attempts=(make_send_attempt("sub-paris-source-drift-original", outcome="failed"),),
    )
    store.save_submission(original)
    publisher = _command_context(actor="publisher", role=Role.PUBLISHER, key="source-drift-recovery")
    gate = RecoveryWriteGate()
    recovery = ParisPublishRecoveryService(store=store, write_gate=gate)
    prepared = recovery.create_draft(
        publisher, source_id, [original.submission_id], plan_id="paris-source-drift-child",
        idempotency_key=publisher.idempotency_key, at=t(40),
    )
    child = prepared["plan"]
    child = replace(
        child,
        content=replace(
            child.content, category_id="correct-category",
            paris_classification=ParisClassification("correct-category", "correct-category"),
        ),
        validation=source.validation,
        updated_at=t(41),
    )
    store.save_plan(child, expected_status=ListingPlanStatus.DRAFT)
    fingerprint = prepared["recovery"]["source_fingerprint"]

    # A newer source attempt lands after the preview/draft. The old fingerprint
    # must block confirmation before any child listing, submission, job, or
    # inventory occupancy is written.
    later = make_submission(
        submission_id="sub-paris-source-drift-later", listing_key=listing_key,
        plan_id=source_id, channel=Channel.PARIS, channel_account_key=account_key,
        payload=make_payload({"category_id": "source-category"}, "paris.publish.v2"),
        status=SubmissionStatus.FAILED, queued_at=t(50), sending_started_at=t(59),
        created_at=t(50), attempts=(make_send_attempt(
            "sub-paris-source-drift-later", outcome="failed", sec=60,
        ),),
    )
    store.save_submission(later)
    conn = database.connect()
    try:
        jobs_before = int(conn.execute("SELECT COUNT(*) FROM channel_jobs").fetchone()[0])
        occupancy_before = tuple(
            int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("channel_allocations", "fixed_bundle_channel_occupancy",
                          "fixed_bundle_channel_occupancy_effects")
        )
    finally:
        conn.close()
    commands = ChannelCommandService(store=store, write_gate=gate)
    with pytest.raises(ConflictError):
        commands.confirm_plan(
            publisher, plan_id=child.plan_id,
            payloads=ComposedPlanPayloads.single({
                "category_id": "correct-category", "price_clp": 10990,
            }),
            recovery_confirmation={"expected_source_fingerprint": fingerprint}, at=t(61),
        )
    assert store.get_plan(child.plan_id).status is ListingPlanStatus.DRAFT
    assert store.get_publish_recovery(child.plan_id)["confirmed_at"] is None
    assert store.list_submissions_for_plan(child.plan_id) == ()
    assert store.list_jobs_for_submission("sub-paris-source-drift-child") == ()
    child_listing_key = _derive_listing_keys(child)[0][0]
    assert store.get_listing(account_key, child_listing_key) is None
    conn = database.connect()
    try:
        jobs_after = int(conn.execute("SELECT COUNT(*) FROM channel_jobs").fetchone()[0])
        occupancy_after = tuple(
            int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("channel_allocations", "fixed_bundle_channel_occupancy",
                          "fixed_bundle_channel_occupancy_effects")
        )
    finally:
        conn.close()
    assert jobs_after == jobs_before
    assert occupancy_after == occupancy_before


def test_listing_product_scope_is_applied_before_decoding(database):
    _seed_confirmed_plan(database)
    repo = SQLiteChannelListingRepository(database)
    listing = repo.create(make_listing())
    assert repo.list_by_account("acct-1", product_key=listing.product_key) == (listing,)
    assert repo.list_by_account("acct-1", product_key="unrelated") == ()
    assert repo.list_by_account("other", product_key=listing.product_key) == ()


def test_packaging_batch_reuses_only_request_local_validated_plan(database, monkeypatch):
    import commerce_ops.infrastructure.sqlite.channel_repository as module
    _seed_confirmed_plan(database)
    listing = SQLiteChannelListingRepository(database).create(make_listing())
    from commerce_ops.infrastructure.sqlite.existing_listing_binding import SQLiteExistingListingBindingRepository
    resolver = SQLiteExistingListingBindingRepository(database)
    store = SQLiteChannelStore(database, binding_resolver=resolver)
    member_key = listing.members[0].member_key
    expected = store.get_confirmed_member_packaging("acct-1", "L-1", member_key)
    assert expected is not None
    connect = type(database).connect
    connections = []
    def counted(db):
        connections.append(db)
        return connect(db)
    monkeypatch.setattr(type(database), "connect", counted)
    original = module._decode_plan_snapshot
    decoded = []
    def decode(*args):
        decoded.append(1)
        return original(*args)
    monkeypatch.setattr(module, "_decode_plan_snapshot", decode)
    load = module._load_listing
    loaded = []
    def track(*args):
        loaded.append(1)
        return load(*args)
    monkeypatch.setattr(module, "_load_listing", track)
    pairs = [("L-1", member_key), ("L-1", member_key), ("L-1", "missing")]
    result = store.get_confirmed_member_packaging_many("acct-1", pairs)
    assert result[("L-1", member_key)] == expected
    assert result[("L-1", "missing")] is None
    assert connections == [database]
    assert len(decoded) == 1
    assert store.get_confirmed_member_packaging_many("acct-1", pairs) == result
    assert len(loaded) == 2
    assert len(decoded) == 2  # never reuse a previous request's data
    assert store.get_confirmed_member_packaging_many("other", pairs)[("L-1", member_key)] is None


def test_inventory_catalog_fetches_member_sets_per_page_not_per_listing(database, monkeypatch):
    _seed_confirmed_plan(database)
    repo = SQLiteChannelListingRepository(database)
    expected = [repo.create(make_listing(f"L-{i}")) for i in range(8)]
    pairs = [(row.listing_key, row.members[0].member_key) for row in expected]
    store = SQLiteChannelStore(database)
    facts = {pair: store.get_confirmed_member_packaging("acct-1", *pair) for pair in pairs}
    calls = []
    connect = type(database).connect
    def trace(db):
        conn = connect(db)
        conn.set_trace_callback(calls.append)
        return conn
    monkeypatch.setattr(type(database), "connect", trace)
    assert list(repo.list_by_account("acct-1", product_key="pkey-1")) == expected
    assert store.get_confirmed_member_packaging_many("acct-1", pairs) == facts
    assert sum(" FROM channel_listing_members WHERE" in q for q in calls) == 2
    assert sum(" FROM channel_listings WHERE" in q for q in calls) == 2


def test_snapshot_batch_one_select_preserves_missing_and_scope(database, monkeypatch):
    _seed_listing(database)
    repo = SQLiteObservedSnapshotRepository(database)
    first = repo.put(make_snapshot())
    calls = []
    connect = type(database).connect

    def traced(self):
        conn = connect(self)
        conn.set_trace_callback(calls.append)
        return conn

    monkeypatch.setattr(type(database), "connect", traced)
    result = repo.get_many("acct-1", ["missing", "L-1", "L-1"])
    assert list(result) == ["missing", "L-1"]
    assert result == {"missing": None, "L-1": first}
    assert sum("FROM channel_observed_snapshots" in q for q in calls) == 1
    assert repo.get_many("acct-2", ["L-1"]) == {"L-1": None}
    assert repo.get_many("acct-1", []) == {}


def test_snapshot_batch_rejects_new_sensitive_field(database, db_path):
    _seed_listing(database)
    repo = SQLiteObservedSnapshotRepository(database)
    repo.put(make_snapshot())
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("""UPDATE channel_observed_snapshots SET values_json =
                     '{"access_token":"synthetic","channel_status":"active"}'""")
    conn.close()
    with pytest.raises(ConfigurationError):
        repo.get_many("acct-1", ["L-1"])
