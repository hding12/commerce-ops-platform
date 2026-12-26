"""S6-04C ``SQLiteChannelStore``（ChannelStore Port 的统一 SQLite 实现）测试。

覆盖（真实 tmp_path SQLite + migration 12/13；确定性小规模正反例，无 fuzz）：

- 运行时符合性：``isinstance(store, ChannelStore)`` 通过；确定性读取顺序与
  身份不可覆盖；简单写（account/price/plan/listing/submission/job）同内容重放
  幂等、内容/状态漂移稳定冲突、draft 删除幂等。
- **成功发布主链路**：真实 SQLite Store + Application 服务 + 真实 Worker
  （fake Adapter / 只读 SQLite Availability Port）——领取原子（Job RUNNING +
  Submission SENDING）、冻结 payload 逐字节发送、终态 + Listing 外部 ID 回填 +
  CONFIRM 占用与 Attempt **同事务**落库；不二次执行；可用量随占用消耗。
- **精确重放幂等**：同内容 finalize 重放零变化（占用历史行数与占用行数量不
  增加）；状态/内容漂移稳定 ``ConflictError`` 且零变化。
- **超时 UNKNOWN 与对账**：超时 → Submission/Job UNKNOWN + MARK_UNKNOWN 安全占用
  （change 历史 status ``unknown``）；不自动重发；只读对账确认 → SUCCEEDED，同一
  change 沿历史推进到 ``succeeded``（unknown 转移 confirmed，不重复占用）；
  reconcile not found → FAILED 且占用保留。
- **多 SKU 第二项失败整笔回滚**：第二个 SKU 容量复核失败时，前一个 SKU 的占用、
  Submission/Job/Listing/Attempt 全部零变化。
- **事务注入失败回滚**：子类覆写占用批次叶方法在事务中途抛错 → 同库全部状态零
  变化、错误上抛（不吞异常）。
- **并发/CAS**：双连接双线程 claim_send 同一 Job 恰一个赢家；已取消的
  Submission/Job 再领取稳定冲突；陈旧终态 finalize 稳定冲突。
- **崩溃恢复幂等**：真实 Worker.recover 把遗留 RUNNING+SENDING 落为 UNKNOWN
  （Attempt response_lost + 安全占用）；再次扫描 zero、不重复效果；对账中断 →
  NEEDS_REVIEW。
- 发送前门禁：库存不足 → BLOCKED + PENDING Job CANCELED（零发送零占用）；补货后
  显式 requeue → 执行成功；售价漂移 → BLOCKED 且计划进入 blocked_price_changed。

敏感路径声明：所有测试只用 ``tmp_path`` 临时数据库与合成值；不触碰正式 data
root / workspace / state / secrets / 日志 / 网络。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import itertools
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.plans import InventoryPolicy
from commerce_ops.application.channel import services as svc_mod
from commerce_ops.application.channel.adapter import (
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
)
from commerce_ops.application.channel.services import (
    ChannelCommandService,
    ChannelQueryService,
    ChannelStore,
    OccupancyEffectKind,
    SkuOccupancyEffect,
)
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.inventory import (
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    MovementType,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteChannelAllocationRepository,
    SQLiteChannelStore,
    SQLiteDatabase,
    SQLiteInventoryLedgerRepository,
)

from commerce_ops.infrastructure.sqlite.channel_repository import (
    _store_occupancy_change_id,
)

from commerce_ops.worker import ChannelWorker, build_occupancy_effects

_SKU = "sku-1"
_SKU2 = "sku-2"
_ACCOUNT = "ml-main-01"
_HEX64 = "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"
_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"


def change_id_for(submission_id: str, sku: str = _SKU, account: str = _ACCOUNT) -> str:
    """按 store 同一定性规则派生占用 change_id（哈希、定长、域隔离）。"""
    derived, _ = _store_occupancy_change_id(submission_id, sku, account)
    return derived


def t(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(
        seconds=seconds
    )


def make_account(key: str = _ACCOUNT, **overrides: object) -> ch.ChannelAccount:
    defaults: dict[str, object] = {
        "channel": ch.Channel.MERCADO_LIBRE,
        "channel_account_key": key,
        "display_name": "Tienda Principal",
        "credential_ref": "cred-ref-001",
        "status": ch.ChannelAccountStatus.ENABLED,
        "config_profile": {"listing_type_id": "gold_pro"},
        "created_at": t(0),
    }
    defaults.update(overrides)
    return ch.ChannelAccount(**defaults)  # type: ignore[arg-type]


def make_payload(doc: object = None) -> ch.FrozenPayload:
    if doc is None:
        doc = {"title": "Polerón Azul", "price_clp": 10990, "publish": True}
    return ch.freeze_payload(doc, payload_schema_version="mercado.publish.v1", frozen_at=t(5))


def make_member(sku: str = _SKU, price: int = 10990, quantity: int = 5) -> ch.PlanMember:
    return ch.PlanMember(
        internal_sku=sku,
        variant_key=f"var-{sku}",
        price_clp=price,
        publish_quantity=quantity,
        units_per_sale=1,
    )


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

def green_validation() -> ch.PlanValidation:
    validation = ch.PlanValidation()
    for check in ("category_schema", "prices_set", "final_preflight"):
        validation = validation.append(ch.PlanCheck(check=check, ok=True, checked_at=t(3)))
    return validation



class AllowWriteGate:
    """维护只读门禁放行（测试默认）。"""

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        return None


_request_key_counter = itertools.count(1)


def ctx_for(role: Role, actor: str = "alice") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=capabilities_for_role(role),
        idempotency_key=f"idem-{actor}-{next(_request_key_counter)}",
    )


def ctx_writer(actor: str = "publisher-1") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=frozenset(
            {
                Capability.READ,
                Capability.PRODUCT_WRITE,
                Capability.PRICING_WRITE,
                Capability.CHANNEL_PUBLISH,
                Capability.CHANNEL_SYNC,
            }
        ),
        idempotency_key=f"idem-{actor}-{next(_request_key_counter)}",
    )


def _request_context(context: ExecutionContext, request_suffix: str) -> ExecutionContext:
    return ExecutionContext(
        actor=context.actor,
        source=context.source,
        capabilities=context.capabilities,
        request_id=context.request_id,
        idempotency_key=f"{context.idempotency_key}:{request_suffix}",
        triggered_by=context.triggered_by,
    )


def _raw(path: str):
    import sqlite3

    return sqlite3.connect(path, autocommit=True)


def seed_graph(db_path: str, *, skus: tuple[str, ...] = (_SKU, _SKU2)) -> None:
    """权威 FK 链：mutation → product → revision → 每 SKU（v11 trigger 开户 0）。"""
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
                " VALUES ('mut-1', 'product.apply', 'completed', 'idem-mut-1',"
                " NULL, ?, ?, ?, NULL)",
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
            for sku in skus:
                conn.execute(
                    "INSERT INTO sku_assignments (internal_sku, product_id,"
                    " variant_id, variant_key, variant_legacy_key, basis_json,"
                    " created_at) VALUES (?, 'p1', ?, ?, 0, '{}', ?)",
                    (sku, f"var-{sku}", f"vk-{sku}", _FIXED_TS),
                )
    finally:
        conn.close()


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "channel-store.db")


def set_on_hand(db: SQLiteDatabase, sku: str, value: int, suffix: str) -> None:
    """把 SKU 余额设到目标值（确定性 MANUAL_ADJUSTMENT；0 差额不提交）。"""
    ledger = SQLiteInventoryLedgerRepository(db)
    balance = ledger.get_balance(sku)
    if balance is None:
        raise AssertionError(f"sku {sku} has no ledger account")
    delta = value - balance.on_hand
    if delta == 0:
        return
    ledger.commit_adjustment(
        InventoryAdjustmentRequest(
            operation_id=f"op-onhand-{suffix}",
            actor_id="alice",
            reason="fixture sets on hand",
            idempotency_key=f"idem-onhand-{suffix}",
            occurred_at=t(1),
            lines=(
                InventoryAdjustmentLine(
                    internal_sku=sku,
                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                    quantity_delta=delta,
                ),
            ),
        )
    )


def build_env(
    db_path: str, *, on_hand: dict[str, int] | None = None
) -> tuple[SQLiteDatabase, SQLiteChannelStore]:
    """种子完整 FK 图 + 账号 + 指定 on_hand，返回 (db, store)。"""
    seed_graph(db_path)
    db = SQLiteDatabase(db_path)
    for sku, value in (on_hand or {}).items():
        set_on_hand(db, sku, value, suffix=sku)
    store = SQLiteChannelStore(db)
    store.save_account(make_account())
    return db, store


# ---------------------------------------------------------------------------
# 只读 SQLite Availability Port（发送前检查；读取与 store 同一数据库）
# ---------------------------------------------------------------------------


class SqliteAvailabilityPort:
    """实现 ``InventoryAvailabilityPort``：on_hand − 该 SKU 全部账号占用合计。"""

    def __init__(self, db: SQLiteDatabase) -> None:
        self._ledger = SQLiteInventoryLedgerRepository(db)
        self._allocations = SQLiteChannelAllocationRepository(db)

    def check_available_units(self, internal_sku: str) -> ch.InventoryAvailability:
        balance = self._ledger.get_balance(internal_sku)
        if balance is None:
            raise InvalidStateError(
                "sku ledger is unavailable",
                details={"field": "internal_sku", "reason": "not_found"},
            )
        exposure = sum(
            row.total_exposure_quantity
            for row in self._allocations.get_allocations(internal_sku)
        )
        return ch.InventoryAvailability(
            internal_sku=internal_sku,
            available_base_units=max(balance.on_hand - exposure, 0),
            checked_at=t(9),
        )


# ---------------------------------------------------------------------------
# Fake ChannelAdapter（记录调用；可注入成功/失败行为）
# ---------------------------------------------------------------------------


class AdapterHarness:
    def __init__(
        self,
        *,
        on_publish: object = None,
        on_update: object = None,
        on_status: object = None,
    ) -> None:
        self.calls: list[tuple[str, str, str, object]] = []
        self.on_publish = on_publish
        self.on_update = on_update
        self.on_status = on_status

    def _dispatch(self, behavior: object, *args: object) -> object:
        if isinstance(behavior, BaseException):
            raise behavior
        if callable(behavior):
            return behavior(*args)
        return behavior

    # -- 其余 Port 方法（测试不使用；实现存在以满足 runtime_checkable 结构检查） --
    def check_account(self, account: ch.ChannelAccount) -> object:
        self.calls.append(("check_account", account.channel_account_key, "", None))
        from commerce_ops.application.channel.adapter import AccountCheckResult

        return AccountCheckResult(ok=True, authorized=True)

    def search_categories(self, account: ch.ChannelAccount, search_term: str) -> object:
        raise NotImplementedError("not used in worker tests")

    def get_attribute_schema(self, account: ch.ChannelAccount, category_id: str) -> object:
        raise NotImplementedError("not used in worker tests")

    def preflight(self, account: ch.ChannelAccount, plan: ch.ListingPlan) -> object:
        raise NotImplementedError("not used in worker tests")

    def read_listing(self, account: ch.ChannelAccount, listing: ch.ChannelListing) -> ListingStatusResult:
        return self.sync_status(account, listing)

    def publish(
        self,
        account: ch.ChannelAccount,
        listing: ch.ChannelListing,
        payload: ch.FrozenPayload,
    ) -> ListingPublishResult:
        self.calls.append(("publish", account.channel_account_key, listing.listing_key, payload))
        if self.on_publish is None:
            return ListingPublishResult(
                external_listing_id="EXT-1",
                external_variant_ids={m.member_key: f"EV-{m.member_key}" for m in listing.members},
                platform_status="active",
            )
        result = self._dispatch(self.on_publish, account, listing, payload)
        if isinstance(result, ListingPublishResult):
            return result
        raise TypeError("adapter publish returned an invalid result")

    def update(
        self,
        account: ch.ChannelAccount,
        listing: ch.ChannelListing,
        payload: ch.FrozenPayload,
    ) -> ListingUpdateResult:
        self.calls.append(("update", account.channel_account_key, listing.listing_key, payload))
        if self.on_update is None:
            return ListingUpdateResult(external_listing_id=listing.external_listing_id or "EXT-1")
        result = self._dispatch(self.on_update, account, listing, payload)
        if isinstance(result, ListingUpdateResult):
            return result
        raise TypeError("adapter update returned an invalid result")

    def sync_status(
        self, account: ch.ChannelAccount, listing: ch.ChannelListing
    ) -> ListingStatusResult:
        self.calls.append(("status", account.channel_account_key, listing.listing_key, None))
        if self.on_status is None:
            return ListingStatusResult(
                found=True,
                external_listing_id=listing.external_listing_id or "EXT-1",
                observed_at=t(9),
                values={"channel_status": "active"},
            )
        result = self._dispatch(self.on_status, account, listing)
        if isinstance(result, ListingStatusResult):
            return result
        raise TypeError("adapter status returned an invalid result")


class _MonotonicClock:
    def __init__(self, start: int) -> None:
        self._next = t(start)

    def __call__(self) -> dt.datetime:
        now = self._next
        self._next = now + dt.timedelta(seconds=1)
        return now


class WorkerBundle:
    """(worker, adapter) 捆绑，便于测试取用。"""

    def __init__(self, worker: ChannelWorker, adapter: AdapterHarness) -> None:
        self.worker = worker
        self.adapter = adapter


def make_worker(db: SQLiteDatabase, store: SQLiteChannelStore) -> WorkerBundle:
    adapter = AdapterHarness()
    worker = ChannelWorker(
        store=store,
        adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=SqliteAvailabilityPort(db),
        write_gate=AllowWriteGate(),
        clock=_MonotonicClock(1000),
    )
    return WorkerBundle(worker, adapter)


def create_policy_fixture(svc, writer, *, inventory_policy=InventoryPolicy.LEGACY_LOCAL, **kwargs):
    """在首次持久化前选择历史策略，不修改已存计划的不可变策略。"""
    original = svc_mod.create_plan_draft
    def factory(*args, **fields):
        return dataclasses.replace(original(*args, **fields), inventory_policy=inventory_policy)
    with patch.object(svc_mod, "create_plan_draft", side_effect=factory):
        return svc.create_plan_draft(writer, **kwargs)


def confirm_scenario(
    store: SQLiteChannelStore,
    svc: ChannelCommandService,
    *,
    plan_id: str = "plan-1",
    members: tuple[ch.PlanMember, ...] = (make_member(),),
    price_amount: int = 10990,
    account_key: str = _ACCOUNT,
    inventory_policy: InventoryPolicy = InventoryPolicy.LEGACY_LOCAL,
) -> svc_mod.PlanConfirmResult:
    """草稿 → 全绿验证 → 售价 → 确认发布（variations 单 Listing）。"""
    writer = ctx_writer()
    for member in members:
        svc.set_channel_price(
            _request_context(writer, f"price:{member.internal_sku}:{member.price_clp}"),
            channel_account_key=account_key,
            internal_sku=member.internal_sku,
            amount=price_amount,
            occurred_at=t(5),
        )
    create_policy_fixture(
        svc, writer, inventory_policy=inventory_policy,
        plan_id=plan_id,
        channel_account_key=account_key,
        product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=members,
        content=make_content(),
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",),
        created_at=t(2),
    )
    validation = ch.PlanValidation()
    for check in ("category_schema", "prices_set", "final_preflight"):
        validation = validation.append(ch.PlanCheck(check=check, ok=True, checked_at=t(3)))
    svc.update_plan_draft(writer, plan_id=plan_id, validation=validation, at=t(4))
    result = svc.confirm_plan(
        writer,
        plan_id=plan_id,
        payload_document={
            "title": "Polerón Azul",
            "members": [{"sku": m.internal_sku, "price_clp": m.price_clp} for m in members],
            "publish": True,
        },
        at=t(6),
    )
    return result


def per_sku_confirm_scenario(
    store: SQLiteChannelStore,
    svc: ChannelCommandService,
    *,
    plan_id: str,
    members: tuple[ch.PlanMember, ...],
    docs: dict[str, dict[str, object]],
    inventory_policy: InventoryPolicy = InventoryPolicy.LEGACY_LOCAL,
) -> svc_mod.PlanConfirmResult:
    """多成员 per-sku 确认：售价 → 草稿 → 全绿验证 → 逐 Listing payload 集确认。"""
    writer = ctx_writer()
    for member in members:
        svc.set_channel_price(
            _request_context(writer, f"price:{member.internal_sku}:{member.price_clp}"),
            channel_account_key=_ACCOUNT, internal_sku=member.internal_sku,
            amount=member.price_clp, occurred_at=t(5),
        )
    create_policy_fixture(
        svc, writer, inventory_policy=inventory_policy,
        plan_id=plan_id,
        channel_account_key=_ACCOUNT,
        product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=members,
        content=make_content(),
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",),
        created_at=t(2),
    )
    svc.update_plan_draft(writer, plan_id=plan_id, validation=green_validation(), at=t(4))
    return svc.confirm_plan(
        writer,
        plan_id=plan_id,
        payloads=ch.ComposedPlanPayloads.per_sku(
            [(m.internal_sku, docs[m.internal_sku]) for m in members]
        ),
        at=t(6),
    )


def _per_sku_docs() -> dict[str, dict[str, object]]:
    return {
        _SKU: {
            "title": "Polerón Azul Marino", "price_clp": 10990, "quantity": 5,
            "pictures": ["img-a-1"],
        },
        _SKU2: {
            "title": "Polerón Negro Rayado", "price_clp": 9990, "quantity": 2,
            "pictures": ["img-b-1", "img-b-2"],
        },
    }


def test_store_per_sku_payload_set_freeze_replay_and_drift(db_path: str) -> None:
    """真实 SQLite：per-sku 多成员确认持久化整组清单与逐 Listing 冻结文档；
    同整组重放幂等（不产生第二个 Job）；单子文档漂移 Conflict 且零新增。"""
    _, store = build_env(db_path)
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    members = (make_member(_SKU, price=10990, quantity=5),
               make_member(_SKU2, price=9990, quantity=2))
    docs = _per_sku_docs()
    result = per_sku_confirm_scenario(
        store, svc, plan_id="plan-psk", members=members, docs=docs
    )
    assert len(result.submissions) == 2 and len(result.jobs) == 2
    plan = store.get_plan("plan-psk")
    assert plan.status is ch.ListingPlanStatus.CONFIRMED
    assert plan.frozen_payload is not None
    # 计划持久化的是整组清单（SKU 归属 + 顺序），不是任何单个 Listing 文档。
    expected_set = ch.ComposedPlanPayloads.per_sku(
        [(m.internal_sku, docs[m.internal_sku]) for m in members]
    )
    assert plan.frozen_payload.payload_bytes == ch.canonical_json_bytes(
        ch.compose_plan_freeze_document(expected_set.items)
    )
    by_listing = {s.listing_key: s for s in result.submissions}
    assert set(by_listing) == {"lst-plan-psk-sku-1", "lst-plan-psk-sku-2"}
    # 每个 Submission 持久化自己的冻结文档（roundtrip 逐字节一致、互不串线）。
    sub_a = store.get_submission(by_listing["lst-plan-psk-sku-1"].submission_id)
    sub_b = store.get_submission(by_listing["lst-plan-psk-sku-2"].submission_id)
    assert sub_a.payload.payload_bytes == ch.canonical_json_bytes(docs[_SKU])
    assert sub_b.payload.payload_bytes == ch.canonical_json_bytes(docs[_SKU2])
    assert sub_a.payload.payload_bytes != sub_b.payload.payload_bytes
    assert sub_a.payload.payload_bytes != plan.frozen_payload.payload_bytes
    # 同整组重放（不同 at）→ 同一批身份，Job 数量不变（不产生半批）。
    replay = svc.confirm_plan(
        ctx_writer(), plan_id="plan-psk",
        payloads=ch.ComposedPlanPayloads.per_sku(
            [(m.internal_sku, docs[m.internal_sku]) for m in members]
        ),
        at=t(9),
    )
    assert [s.submission_id for s in replay.submissions] == \
        [s.submission_id for s in result.submissions]

    assert len(replay.jobs) == 2
    assert sum(len(store.list_jobs_for_submission(s.submission_id))
               for s in store.list_submissions_for_plan("plan-psk")) == 2

    # 单个子文档漂移 → Conflict；既存行与开放 Job 完全不变。
    drifted = dict(docs)
    drifted[_SKU2] = {"title": "Otro Título", "price_clp": 1, "publish": True}
    with pytest.raises(ConflictError) as exc:
        svc.confirm_plan(
            ctx_writer(), plan_id="plan-psk",
            payloads=ch.ComposedPlanPayloads.per_sku(
                [(m.internal_sku, drifted[m.internal_sku]) for m in members]
            ),
            at=t(9),
        )
    assert exc.value.details == {"field": "payloads", "reason": "content_drift"}
    assert [s.submission_id for s in store.list_submissions_for_plan("plan-psk")] == \
        [s.submission_id for s in result.submissions]
    assert sum(len(store.list_jobs_for_submission(s.submission_id))
               for s in store.list_submissions_for_plan("plan-psk")) == 2


def test_sqlite_finalize_scopes_expected_effects_to_persisted_listing_member(
    db_path: str,
) -> None:
    """真实 SQLite finalize 从持久 Listing 成员推导逐 SKU 期望批次。"""
    db, store = build_env(db_path, on_hand={_SKU: 10, _SKU2: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    members = (make_member(_SKU, quantity=5), make_member(_SKU2, quantity=2))
    result = per_sku_confirm_scenario(
        store, svc, plan_id="plan-psk-finalize", members=members, docs=_per_sku_docs()
    )
    first = store.get_submission(result.submissions[0].submission_id)
    sending, running = _to_sending(store, first)
    listing = store.get_listing(_ACCOUNT, sending.listing_key)
    plan = store.get_plan(result.plan.plan_id)
    assert listing is not None and plan is not None
    succeeded = sending.succeed(
        make_attempt(sending, ch.AttemptKind.SEND, ch.AttemptOutcome.SUCCEEDED, sec=30)
    )
    final_job = running.succeed(at=t(30))
    listing_after = listing.record_external_ids(
        external_listing_id="EXT-PSK-1",
        external_variant_ids={listing.members[0].member_key: "EV-PSK-1"},
        recorded_at=t(30),
    )
    effects = build_occupancy_effects(
        sending, plan, OccupancyEffectKind.CONFIRM, listing
    )
    assert effects == (
        SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),
    )
    with pytest.raises(ConflictError) as exc:
        store.finalize_execution(
            submission=succeeded,
            job=final_job,
            listing=listing_after,
            occupancy_effects=effects + (
                SkuOccupancyEffect(_SKU2, _ACCOUNT, 2, OccupancyEffectKind.CONFIRM),
            ),
        )
    assert exc.value.details["reason"] == "occupancy_effects_drift"
    assert occupancy(db_path, _SKU) == (0, 0)
    assert occupancy(db_path, _SKU2) == (0, 0)
    assert history_count(db_path) == 0
    store.finalize_execution(
        submission=succeeded,
        job=final_job,
        listing=listing_after,
        occupancy_effects=effects,
    )
    assert occupancy(db_path, _SKU) == (5, 0)
    assert occupancy(db_path, _SKU2) == (0, 0)
def test_store_per_sku_single_document_fail_closed(db_path: str) -> None:
    """多成员 per-sku 传单文档 → fail-closed（稳定 invalid_argument，零写入）；
    改用逐 Listing payload 集后正常确认。"""
    _, store = build_env(db_path, on_hand={_SKU: 10, _SKU2: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    writer = ctx_writer()
    members = (make_member(_SKU), make_member(_SKU2, price=9990))
    for member in members:
        svc.set_channel_price(_request_context(writer, f"price:{member.internal_sku}"),
                              channel_account_key=_ACCOUNT,
                              internal_sku=member.internal_sku,
                              amount=member.price_clp, occurred_at=t(5))
    create_policy_fixture(
        svc, writer, plan_id="plan-psk-single", channel_account_key=_ACCOUNT,
        product_key="pkey-1", source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU, members=members,
        content=make_content(), adapter_version="mercado.adapter.v1",
        rules_version="rules.v3", schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",), created_at=t(2),
    )
    svc.update_plan_draft(writer, plan_id="plan-psk-single",
                          validation=green_validation(), at=t(4))
    with pytest.raises(InvalidArgumentError) as exc:
        svc.confirm_plan(
            writer, plan_id="plan-psk-single",
            payload_document={"title": "Una sola", "publish": True},
            at=t(6),
        )
    assert exc.value.details == {"field": "payload_document", "reason": "payload_set_required"}
    assert store.get_plan("plan-psk-single").status is ch.ListingPlanStatus.DRAFT
    assert store.list_submissions_for_plan("plan-psk-single") == ()
    # 同一计划改用逐 Listing payload 集 → 每个 SKU 一份，正常确认。
    docs = {_SKU: {"title": "A"}, _SKU2: {"title": "B"}}
    ok = svc.confirm_plan(
        writer, plan_id="plan-psk-single",
        payloads=ch.ComposedPlanPayloads.per_sku(
            [(m.internal_sku, docs[m.internal_sku]) for m in members]
        ),
        at=t(7),
    )
    assert len(ok.submissions) == 2
    assert {s.listing_key for s in ok.submissions} == {
        "lst-plan-psk-single-sku-1", "lst-plan-psk-single-sku-2"
    }
    # Each listing is a strict one-member projection of the multi-SKU plan.
    # Claim and settle both through the SQLite store to protect legacy per-SKU sends.
    for index, confirmed_submission in enumerate(ok.submissions, 1):
        queued = store.get_submission(confirmed_submission.submission_id)
        (pending_job,) = store.list_jobs_for_submission(queued.submission_id)
        started = t(20 + index)
        store.claim_send(pending_job.start(at=started), queued.send_started(at=started))
        sending = store.get_submission(queued.submission_id)
        running = store.get_job(pending_job.job_id)
        plan = store.get_plan(ok.plan.plan_id)
        listing = store.get_listing(_ACCOUNT, sending.listing_key)
        succeeded = sending.succeed(
            make_attempt(sending, ch.AttemptKind.SEND, ch.AttemptOutcome.SUCCEEDED,
                         sec=30 + index)
        )
        listing_after = listing.record_external_ids(
            external_listing_id=f"EXT-LEGACY-{index}",
            external_variant_ids={member.member_key: f"EV-{index}" for member in listing.members},
            recorded_at=t(30 + index),
        )
        effects = build_occupancy_effects(
            sending, plan, OccupancyEffectKind.CONFIRM, listing
        )
        assert len(effects) == 1
        store.finalize_execution(
            submission=succeeded, job=running.succeed(at=t(30 + index)),
            listing=listing_after, occupancy_effects=effects,
        )
        assert store.get_submission(sending.submission_id).status is ch.SubmissionStatus.SUCCEEDED
        assert occupancy(db_path, effects[0].internal_sku) == (effects[0].base_units, 0)


def occupancy(db_path: str, sku: str = _SKU, account: str = _ACCOUNT) -> tuple[int, int]:
    """读 (sku, account) 当前占用行 (confirmed, unknown)；无行 (0, 0)。"""
    db = SQLiteDatabase(db_path)
    row = SQLiteChannelAllocationRepository(db).get_allocation(sku, account)
    if row is None:
        return (0, 0)
    return (row.confirmed_quantity, row.unknown_exposure_quantity)


def change_history(db_path: str, change_id: str) -> list[tuple[str, int, int]]:
    """某 change 的全部历史行：(status, confirmed_after, unknown_after) 按写入序。"""
    conn = _raw(db_path)
    try:
        rows = conn.execute(
            "SELECT status, confirmed_after, unknown_after"
            " FROM occupancy_change_history WHERE change_id = ? ORDER BY rowid",
            (change_id,),
        ).fetchall()
        return [(str(r[0]), int(r[1]), int(r[2])) for r in rows]
    finally:
        conn.close()


def history_count(db_path: str) -> int:
    conn = _raw(db_path)
    try:
        row = conn.execute("SELECT count(*) FROM occupancy_change_history").fetchone()
        return int(row[0])
    finally:
        conn.close()


def allocation_row_count(db_path: str) -> int:
    conn = _raw(db_path)
    try:
        row = conn.execute("SELECT count(*) FROM channel_allocations").fetchone()
        return int(row[0])
    finally:
        conn.close()


def make_attempt(
    submission: ch.Submission,
    kind: ch.AttemptKind,
    outcome: ch.AttemptOutcome,
    *,
    sec: int = 30,
    uncertain: ch.UncertainReason | None = None,
    error: ch.ChannelError | None = None,
) -> ch.SubmissionAttempt:
    from commerce_ops.application.channel.exchange import sanitize_body

    body = sanitize_body(submission.payload.payload_bytes)
    return ch.SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.1",
        submission_id=submission.submission_id,
        sequence=1,
        kind=kind,
        outcome=outcome,
        started_at=t(sec - 1),
        finished_at=t(sec),
        exchange=ch.SanitizedExchange(
            request_headers={},
            request_body=body,
            response_headers=None,
            response_body=None,
            occurred_at=t(sec),
            request_id=submission.submission_id,
        ),
        uncertain_reason=uncertain,
        error=error,
    )


def effects_for(
    submission: ch.Submission, plan: ch.ListingPlan | None, kind: OccupancyEffectKind
) -> tuple:
    if submission.operation is not ch.SubmissionOperation.PUBLISH or plan is None:
        return ()
    return build_occupancy_effects(submission, plan, kind)


# ---------------------------------------------------------------------------
# 1. 运行时符合性 / 确定性读取 / 简单写幂等
# ---------------------------------------------------------------------------


def test_store_conforms_to_runtime_channelstore_protocol(db_path: str) -> None:
    _, store = build_env(db_path)
    assert isinstance(store, ChannelStore)


def test_channel_query_keeps_listing_identity_and_exposes_effective_member(db_path: str) -> None:
    db, store = build_env(db_path)
    command = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    confirmed = confirm_scenario(store, command)
    member = make_member()
    listing = ch.ChannelListing(
        listing_key="listing-source-1",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=_ACCOUNT,
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(ch.ListingMember(
            member_key="member-source-1", product_key="pkey-1",
            variant_key=member.variant_key, internal_sku=member.internal_sku,
        ),),
        product_key="pkey-1",
        source_revision_id="rev-1",
        created_from_plan_id=confirmed.plan.plan_id,
        created_by="alice",
        created_at=t(7),
    )
    store.save_listing(listing)
    existing_draft = command.create_plan_draft(
        ctx_writer(), plan_id="source-draft-before-merge",
        channel_account_key=_ACCOUNT, product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(member,), content=make_content(),
        adapter_version="mercado.adapter.v1", rules_version="rules.v3",
        schema_version="mercado.publish.v1", created_at=t(8),
    )
    conn = db.connect()
    try:
        source_snapshot_seq = conn.execute(
            "SELECT snapshot_seq FROM listing_plan_snapshots WHERE plan_id=? AND status='confirmed'",
            (confirmed.plan.plan_id,),
        ).fetchone()[0]
    finally:
        conn.close()
    binding = SimpleNamespace(
        binding_version_id="binding-v2",
        effective_at=t(8),
        channel_account_key=_ACCOUNT,
        listing_key=listing.listing_key,
        member_key="member-source-1",
        source_product_key="pkey-1",
        source_variant_key=member.variant_key,
        source_internal_sku=member.internal_sku,
        source_plan_id=confirmed.plan.plan_id,
        source_snapshot_seq=source_snapshot_seq,
        source_units_per_sale=1,
        target_product_key="pkey-target",
        target_variant_key="variant-target",
        target_internal_sku="sku-target",
        target_packaging_id="pack-target",
        target_packaging_version=3,
        target_units_per_sale=5,
        remote_units_per_sale=1,
    )

    class Resolver:
        def canonical_product_key(self, product_key: str) -> str:
            return "pkey-target" if product_key in {"pkey-1", "pkey-target"} else product_key

        def list_for_product(self, product_key: str, *, as_of: dt.datetime):
            assert product_key == "pkey-target"
            return (binding,)

        def resolve_member(self, account: str, listing_key: str, member_key: str, *, as_of: dt.datetime):
            assert (account, listing_key, member_key) == (
                _ACCOUNT, listing.listing_key, "member-source-1",
            )
            return binding

    binding_store = SQLiteChannelStore(SQLiteDatabase(db_path), binding_resolver=Resolver())
    query = ChannelQueryService(store=binding_store)
    effective_packaging = binding_store.get_confirmed_member_packaging(
        _ACCOUNT, listing.listing_key, "member-source-1",
    )
    assert effective_packaging["product_key"] == "pkey-target"
    assert effective_packaging["variant_key"] == "variant-target"
    assert effective_packaging["origin_product_key"] == "pkey-1"
    assert effective_packaging["internal_sku"] == "sku-target"
    assert effective_packaging["units_per_sale"] == 5
    assert effective_packaging["binding_version_id"] == "binding-v2"
    (result,) = query.list_listings_for_product(ctx_for(Role.VIEWER), "pkey-target")
    assert result == listing
    assert result.product_key == "pkey-1"
    assert result.members[0].product_key == "pkey-1"
    (projected,) = query.effective_listing_bindings(ctx_for(Role.VIEWER), "pkey-target")
    assert projected["origin_product_key"] == "pkey-1"
    assert projected["target_product_key"] == "pkey-target"
    assert projected["source_internal_sku"] == _SKU
    assert projected["target_internal_sku"] == "sku-target"
    assert projected["target_packaging_id"] == "pack-target"
    assert projected["target_units_per_sale"] == 5
    assert projected["source_plan_id"] == confirmed.plan.plan_id

    command_with_binding = ChannelCommandService(
        store=binding_store, write_gate=AllowWriteGate(),
    )
    with pytest.raises(InvalidArgumentError) as create_error:
        command_with_binding.create_plan_draft(
            ctx_writer(), plan_id="source-draft-after-merge",
            channel_account_key=_ACCOUNT, product_key="pkey-1",
            source_revision_id="rev-1",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(member,), content=make_content(),
            adapter_version="mercado.adapter.v1", rules_version="rules.v3",
            schema_version="mercado.publish.v1", created_at=t(9),
        )
    assert create_error.value.details == {
        "field": "product_key", "reason": "merged_product",
        "target_product_key": "pkey-target",
    }
    with pytest.raises(InvalidArgumentError) as update_error:
        command_with_binding.update_plan_draft(
            ctx_writer(), plan_id=existing_draft.plan_id,
            validation=green_validation(), at=t(10),
        )
    assert update_error.value.details["reason"] == "merged_product"
    with pytest.raises(InvalidArgumentError) as clone_error:
        command_with_binding.clone_plan(
            ctx_writer(), plan_id=confirmed.plan.plan_id,
            new_plan_id="source-clone-after-merge", at=t(11),
        )
    assert clone_error.value.details["reason"] == "merged_product"
    with pytest.raises(InvalidArgumentError) as confirm_error:
        command_with_binding.confirm_plan(
            ctx_writer(), plan_id=existing_draft.plan_id,
            payload_document={"publish": True}, at=t(12),
        )
    assert confirm_error.value.details["reason"] == "merged_product"


def test_store_simple_entity_write_replay_and_drift(db_path: str) -> None:
    _, store = build_env(db_path)
    account = make_account()
    store.save_account(account)  # 幂等
    assert store.get_account(_ACCOUNT) == account
    disabled = make_account(status=ch.ChannelAccountStatus.DISABLED)
    store.save_account(disabled)
    assert store.get_account(_ACCOUNT).status is ch.ChannelAccountStatus.DISABLED
    with pytest.raises(ConflictError):  # 身份漂移（channel 不可改写）
        store.save_account(make_account(channel=ch.Channel.PARIS, key=_ACCOUNT))

    # Plan：新建 DRAFT + 同内容重放幂等。
    draft = ch.ListingPlan(
        plan_id="plan-1",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=_ACCOUNT,
        product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),),
        content=make_content(),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",),
        validation=green_validation(),
        created_by="alice",
        created_at=t(2),
    )
    store.save_plan(draft)
    store.save_plan(draft)
    assert store.get_plan("plan-1") == draft
    # 陈旧状态锚点（CONFIRMED 期望但存行仍 DRAFT）→ 稳定冲突。
    confirmed = draft.confirm(payload=make_payload(), by="alice", at=t(4))
    with pytest.raises(ConflictError):
        store.save_plan(confirmed, expected_status=ch.ListingPlanStatus.CONFIRMED)
    store.save_plan(confirmed, expected_status=ch.ListingPlanStatus.DRAFT)
    assert store.get_plan("plan-1").status is ch.ListingPlanStatus.CONFIRMED

    # Listing：新建（外部 ID 必须为空）；同内容重放幂等。
    listing = ch.ChannelListing(
        listing_key="lst-plan-1",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=_ACCOUNT,
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(
            ch.ListingMember(
                member_key="lst-plan-1-sku-1",
                product_key="pkey-1",
                variant_key="var-sku-1",
                internal_sku=_SKU,
                seller_sku=None,
            ),
        ),
        product_key="pkey-1",
        source_revision_id="rev-1",
        created_from_plan_id="plan-1",
        created_by="alice",
        created_at=t(2),
    )
    store.save_listing(listing)
    store.save_listing(listing)
    assert store.get_listing(_ACCOUNT, "lst-plan-1") == listing

    # Submission：首个快照即 QUEUED（服务确认路径语义）；同内容重放幂等。
    queued = ch.Submission(
        submission_id="sub-lst-plan-1",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=_ACCOUNT,
        operation=ch.SubmissionOperation.PUBLISH,
        listing_key="lst-plan-1",
        payload=make_payload(),
        created_by="alice",
        created_at=t(2),
        plan_id="plan-1",
        source_revision_id="rev-1",
    ).queue(at=t(3))
    store.save_submission(queued)
    store.save_submission(queued)
    assert store.get_submission("sub-lst-plan-1") == queued

    # Job：创建幂等；同一 Submission 第二个开放 Job 冲突；save_job 带期望状态 CAS。
    job = ch.Job(
        job_id="sub-lst-plan-1.job.1",
        job_type="channel.publish",
        submission_id="sub-lst-plan-1",
        created_by="alice",
        created_at=t(4),
        status=ch.JobStatus.PENDING,
    )
    store.create_job(job)
    store.create_job(job)
    assert store.get_job(job.job_id) == job
    second = ch.Job(
        job_id="sub-lst-plan-1.job.2",
        job_type="channel.publish",
        submission_id="sub-lst-plan-1",
        created_by="alice",
        created_at=t(5),
        status=ch.JobStatus.PENDING,
    )
    with pytest.raises(ConflictError):
        store.create_job(second)
    canceled = job.cancel(by="alice", at=t(6))
    with pytest.raises(ConflictError):
        store.save_job(canceled, expected_status=ch.JobStatus.RUNNING)
    store.save_job(canceled, expected_status=ch.JobStatus.PENDING)
    assert store.get_job(job.job_id).status is ch.JobStatus.CANCELED


def test_store_reads_deterministic_ordering_and_missing(db_path: str) -> None:
    _, store = build_env(db_path)
    store.save_plan(
        ch.ListingPlan(
            plan_id="plan-a",
            channel=ch.Channel.MERCADO_LIBRE,
            channel_account_key=_ACCOUNT,
            product_key="pkey-1",
            source_revision_id="rev-1",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(make_member(),),
            content=make_content(),
            account_config_snapshot={"listing_type_id": "gold_pro"},
            adapter_version="mercado.adapter.v1",
            rules_version="rules.v3",
            schema_version="mercado.publish.v1",
            created_by="alice",
            created_at=t(1),
        )
    )
    store.save_plan(
        ch.ListingPlan(
            plan_id="plan-b",
            channel=ch.Channel.MERCADO_LIBRE,
            channel_account_key=_ACCOUNT,
            product_key="pkey-1",
            source_revision_id="rev-1",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(make_member(),),
            content=make_content(),
            account_config_snapshot={"listing_type_id": "gold_pro"},
            adapter_version="mercado.adapter.v1",
            rules_version="rules.v3",
            schema_version="mercado.publish.v1",
            created_by="alice",
            created_at=t(2),
        )
    )
    assert [p.plan_id for p in store.list_plans_for_account(_ACCOUNT)] == ["plan-a", "plan-b"]
    assert store.list_plans_for_account("missing") == ()
    assert store.get_plan("missing") is None
    assert store.list_accounts()[0].channel_account_key == _ACCOUNT


def test_store_delete_draft_plan_is_idempotent(db_path: str) -> None:
    _, store = build_env(db_path)
    draft = ch.ListingPlan(
        plan_id="plan-del",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=_ACCOUNT,
        product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),),
        content=make_content(),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",),
        validation=green_validation(),
        created_by="alice",
        created_at=t(2),
    )
    store.save_plan(draft)
    store.delete_draft_plan("plan-del")
    store.delete_draft_plan("plan-del")  # 幂等：不存在视为已删除
    assert store.get_plan("plan-del") is None
    store.save_plan(draft)
    store.save_plan(
        draft.confirm(payload=make_payload(), by="alice", at=t(4)),
        expected_status=ch.ListingPlanStatus.DRAFT,
    )
    with pytest.raises(InvalidStateError):
        store.delete_draft_plan("plan-del")


def _store_va_content() -> ch.ListingContent:
    return make_content(
        title="Polerón Niño Azul",
        variation_attributes={  # type: ignore[arg-type]
            "sku-1": {"COLOR": "Azul Marino", "SIZE": "Talle 10"},
            "sku-2": {"COLOR": "Negro", "SIZE": "Talle 12"},
        },
    )


def test_store_plan_variation_attributes_roundtrip_and_freeze(db_path: str) -> None:
    """SQLiteChannelStore 全链路：新建/重放/草稿编辑/确认/克隆保留每 SKU 变体
    组合；确认后内容（含组合）冻结不可改写；价格/库存/发布决定不变。"""
    _, store = build_env(db_path)
    draft = ch.ListingPlan(
        plan_id="plan-va",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=_ACCOUNT,
        product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(_SKU), make_member(_SKU2, price=11990)),
        content=_store_va_content(),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",),
        validation=green_validation(),
        created_by="alice",
        created_at=t(2),
    )
    store.save_plan(draft)
    store.save_plan(draft)  # 同内容重放幂等
    assert store.get_plan("plan-va").content.variation_attributes["sku-1"]["SIZE"] == "Talle 10"
    # 草稿编辑：替换内容（新组合）→ 新快照，读回一致；旧快照保留。
    edited = draft.update_draft(
        content=make_content(
            title="Polerón Azul Marino",
            variation_attributes={  # type: ignore[arg-type]
                "sku-1": {"COLOR": "Azul Marino"},
                "sku-2": {"COLOR": "Negro"},
            },
        ),
        at=t(5),
    )
    store.save_plan(edited, expected_status=ch.ListingPlanStatus.DRAFT)
    loaded = store.get_plan("plan-va")
    assert loaded.content.variation_attributes == {
        "sku-1": {"COLOR": "Azul Marino"}, "sku-2": {"COLOR": "Negro"}
    }
    # 确认冻结（草稿 → confirmed；组合随快照保留）。
    confirmed = edited.confirm(payload=make_payload(), by="alice", at=t(6))
    store.save_plan(confirmed, expected_status=ch.ListingPlanStatus.DRAFT)
    stored_confirmed = store.get_plan("plan-va")
    assert stored_confirmed.status is ch.ListingPlanStatus.CONFIRMED
    assert stored_confirmed.content.variation_attributes == loaded.content.variation_attributes
    # 确认后改内容 → 冻结冲突（组合不可改写）；价格/数量等 member 数值也未变化。
    import dataclasses

    with pytest.raises(ConflictError) as exc:
        store.save_plan(
            dataclasses.replace(
                stored_confirmed,
                content=make_content(
                    title="Otro",
                    variation_attributes={"sku-1": {"COLOR": "Rojo"}},  # type: ignore[arg-type]
                ),
            ),
            expected_status=ch.ListingPlanStatus.CONFIRMED,
        )
    assert exc.value.details["reason"] == "plan_frozen_after_confirm"
    assert store.get_plan("plan-va") == stored_confirmed
    assert stored_confirmed.members[0].price_clp == 10990
    assert stored_confirmed.members[1].price_clp == 11990
    # 克隆新草稿：组合随内容复制；克隆可继续编辑且不改原计划。
    clone = stored_confirmed.clone_as_draft(new_plan_id="plan-va-clone", by="alice", at=t(7))
    store.save_plan(clone)
    stored_clone = store.get_plan("plan-va-clone")
    assert stored_clone.content.variation_attributes == stored_confirmed.content.variation_attributes
    assert store.get_plan("plan-va").content.variation_attributes == stored_confirmed.content.variation_attributes


def test_store_list_prices_for_account_is_account_scoped_and_stable(db_path: str) -> None:
    """账号级售价聚合：occurred_at / internal_sku / price_record_seq 稳定排序，
    只含该账号记录，且不改单 SKU 追加式历史语义。"""
    _, store = build_env(db_path)
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    writer = ctx_writer()
    svc.set_channel_price(_request_context(writer, "price:sku-1:first"), channel_account_key=_ACCOUNT, internal_sku=_SKU,
                          amount=10000, occurred_at=t(5))
    svc.set_channel_price(_request_context(writer, "price:sku-2:first"), channel_account_key=_ACCOUNT, internal_sku=_SKU2,
                          amount=11000, occurred_at=t(6))
    # 同刻同 SKU 追加：同 occurred_at 两条 → 以 price_record_seq 稳定定序。
    svc.set_channel_price(_request_context(writer, "price:sku-1:second"), channel_account_key=_ACCOUNT, internal_sku=_SKU,
                          amount=12000, occurred_at=t(7))
    svc.set_channel_price(_request_context(writer, "price:sku-1:third"), channel_account_key=_ACCOUNT, internal_sku=_SKU,
                          amount=99999, note="dup-time", occurred_at=t(7))

    rows = store.list_prices_for_account(_ACCOUNT)
    assert [(r.internal_sku, r.amount, r.note) for r in rows] == [
        (_SKU, 10000, None),
        (_SKU2, 11000, None),
        (_SKU, 12000, None),
        (_SKU, 99999, "dup-time"),
    ]
    assert store.list_prices_for_account("missing-acct") == ()
    # 单 (账号, SKU) 历史 API 语义不被账号级聚合改写：
    single = store.list_price_records(_ACCOUNT, _SKU)
    assert [r.amount for r in single] == [10000, 12000, 99999]


# ---------------------------------------------------------------------------
# 2. 成功发布主链路（真实 SQLite Store + Application 服务 + 真实 Worker）
# ---------------------------------------------------------------------------


def test_worker_publish_mainline_with_real_sqlite_store(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc)
    submission_id = result.submissions[0].submission_id
    job_id = result.jobs[0].job_id

    assert bundle.worker.run_once() is True
    submission = store.get_submission(submission_id)
    job = store.get_job(job_id)
    listing = store.get_listing(_ACCOUNT, submission.listing_key)
    assert submission.status is ch.SubmissionStatus.SUCCEEDED
    assert len(submission.attempts) == 1
    assert submission.attempts[0].kind is ch.AttemptKind.SEND
    assert submission.attempts[0].outcome is ch.AttemptOutcome.SUCCEEDED
    assert job.status is ch.JobStatus.SUCCEEDED
    assert listing is not None and listing.external_listing_id == "EXT-1"
    # 占用与终态同事务落库：confirmed 5 / unknown 0；change 历史恰一条 succeeded。
    assert occupancy(db_path) == (5, 0)
    change_id = change_id_for(submission_id, _SKU, _ACCOUNT)
    assert change_history(db_path, change_id) == [("reserved", 0, 5), ("succeeded", 5, 0)]
    # 冻结 payload 逐字节发送、不二次执行、可用量随占用消耗。
    name, acct, key, payload = bundle.adapter.calls[0]
    assert name == "publish" and payload is not None
    assert payload.payload_bytes == submission.payload.payload_bytes
    assert bundle.worker.run_once() is False
    assert len(bundle.adapter.calls) == 1
    assert SqliteAvailabilityPort(db).check_available_units(_SKU).available_base_units == 5


def test_worker_attempt_exchange_is_sanitized(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc)
    submission_id = result.submissions[0].submission_id
    assert bundle.worker.run_once() is True
    submission = store.get_submission(submission_id)
    public = submission.attempts[0].to_public()
    assert "payload_bytes" not in public["exchange"]
    assert public["exchange"]["request_body"]["stored_sha256"] is not None


def test_exact_finalize_replay_is_idempotent(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc)
    submission_id = result.submissions[0].submission_id
    assert bundle.worker.run_once() is True
    plan = store.get_plan(result.plan.plan_id)
    final_sub = store.get_submission(submission_id)
    final_job = store.get_job(result.jobs[0].job_id)
    listing = store.get_listing(_ACCOUNT, final_sub.listing_key)
    effects = effects_for(final_sub, plan, OccupancyEffectKind.CONFIRM)
    history_before = history_count(db_path)
    # 精确同内容终结重放：成功返回、零变化（占用不重复、attempt 不追加）。
    store.finalize_execution(
        submission=final_sub,
        job=final_job,
        listing=listing,
        occupancy_effects=effects,
    )
    assert store.get_submission(submission_id) == final_sub
    assert store.get_job(result.jobs[0].job_id) == final_job
    assert history_count(db_path) == history_before
    assert occupancy(db_path) == (5, 0)
    assert len(store.get_submission(submission_id).attempts) == 1


def test_finalize_replay_with_drifted_content_conflicts_without_changes(db_path: str) -> None:
    """同内容终结重放成功；同身份但携带漂移内容的终结重放 → 稳定冲突、零变化。"""
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc)
    submission_id = result.submissions[0].submission_id
    assert bundle.worker.run_once() is True
    final_sub = store.get_submission(submission_id)
    final_job = store.get_job(result.jobs[0].job_id)
    final_listing = store.get_listing(_ACCOUNT, final_sub.listing_key)
    effects = effects_for(final_sub, store.get_plan(result.plan.plan_id),
                          OccupancyEffectKind.CONFIRM)
    # 漂移：Listing 内容与存行不一致（生命周期被外部改动；纯 DTO 差异，不经领域
    # 方法改写真实行 —— finalize 的重放复核必须以存行为准拒绝）。
    import dataclasses

    drifted_listing = dataclasses.replace(
        final_listing, lifecycle_status=ch.ListingLifecycleStatus.STOPPED
    )
    with pytest.raises(ConflictError):
        store.finalize_execution(
            submission=final_sub,
            job=final_job,
            listing=drifted_listing,
            occupancy_effects=effects,
        )
    assert store.get_submission(submission_id) == final_sub
    assert store.get_job(result.jobs[0].job_id) == final_job
    assert store.get_listing(_ACCOUNT, final_sub.listing_key) == final_listing
    assert occupancy(db_path) == (5, 0)
    assert history_count(db_path) == 2
    assert len(final_sub.attempts) == 1


# ---------------------------------------------------------------------------
# 3. 超时 UNKNOWN 与只读对账
# ---------------------------------------------------------------------------


def _to_unknown(
    db: SQLiteDatabase,
    store: SQLiteChannelStore,
    submission: ch.Submission,
    *,
    claim: int,
    final: int,
) -> None:
    """模拟 Worker 崩溃现场并把终态 UNKNOWN 经真实 store 落库。"""
    sending = submission.send_started(at=t(claim))
    store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = store.list_jobs_for_submission(submission.submission_id)
    store.save_job(job.start(at=t(claim)), expected_status=ch.JobStatus.PENDING)
    unknown = sending.mark_unknown(
        make_attempt(
            sending,
            ch.AttemptKind.SEND,
            ch.AttemptOutcome.UNKNOWN,
            sec=final,
            uncertain=ch.UncertainReason.TIMEOUT,
        )
    )
    final_job = store.get_job(job.job_id).mark_unknown(at=t(final))
    effects = effects_for(
        sending, store.get_plan(submission.plan_id), OccupancyEffectKind.MARK_UNKNOWN
    )
    store.finalize_execution(submission=unknown, job=final_job, occupancy_effects=effects)


def test_timeout_unknown_then_reconcile_confirms_same_change_history(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc, plan_id="plan-unk")
    submission_id = result.submissions[0].submission_id
    worker, adapter = bundle.worker, bundle.adapter
    adapter.on_publish = TimeoutError("channel timed out")

    assert worker.run_once() is True
    submission = store.get_submission(submission_id)
    job = store.get_job(result.jobs[0].job_id)
    assert submission.status is ch.SubmissionStatus.UNKNOWN
    assert job.status is ch.JobStatus.UNKNOWN
    assert submission.attempts[0].uncertain_reason is ch.UncertainReason.TIMEOUT
    change_id = change_id_for(submission_id, _SKU, _ACCOUNT)
    assert occupancy(db_path) == (0, 5)  # 安全占用：unknown 5
    assert change_history(db_path, change_id) == [("reserved", 0, 5), ("unknown", 0, 5)]

    # UNKNOWN 不自动重发。
    assert worker.run_once() is False
    assert len(adapter.calls) == 1

    # 显式只读对账（Viewer channel.sync）→ Worker 查询确认 → SUCCEEDED：同一
    # change 沿历史推进 unknown → confirmed（不重复占用）。
    action = svc.reconcile_submission(ctx_for(Role.VIEWER, actor="viewer-1"),
                                      submission_id=submission_id, at=t(50))
    assert action.submission.status is ch.SubmissionStatus.RECONCILING
    assert worker.run_once() is True
    reconciled = store.get_submission(submission_id)
    assert reconciled.status is ch.SubmissionStatus.SUCCEEDED
    assert reconciled.attempts[-1].kind is ch.AttemptKind.RECONCILE
    assert store.get_listing(_ACCOUNT, submission.listing_key).external_listing_id == "EXT-1"
    assert occupancy(db_path) == (5, 0)
    assert change_history(db_path, change_id) == [
        ("reserved", 0, 5),
        ("unknown", 0, 5),
        ("succeeded", 5, 0),
    ]
    assert worker.run_once() is False
    assert history_count(db_path) == 3


def test_legacy_unknown_reconcile_preserves_proven_aggregate_without_attribution(
    db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-schema-36 UNKNOWN history may reconcile, but remains explicitly unattributed."""
    from commerce_ops.infrastructure.sqlite import packaging_occupancy

    real_apply = packaging_occupancy.apply_packaging_occupancy_effect_locked
    monkeypatch.setattr(packaging_occupancy, "apply_packaging_occupancy_effect_locked", lambda *args, **kwargs: None)
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc, plan_id="plan-legacy-unknown")
    submission_id = result.submissions[0].submission_id
    bundle.adapter.on_publish = TimeoutError("channel timed out")
    assert bundle.worker.run_once() is True
    unknown = store.get_submission(submission_id)
    listing = store.get_listing(_ACCOUNT, unknown.listing_key)
    assert listing is not None and len(listing.members) == 1
    assert unknown.status is ch.SubmissionStatus.UNKNOWN
    assert occupancy(db_path) == (0, 5)
    assert store.get_link_occupancy(_ACCOUNT, unknown.listing_key, listing.members[0].member_key) is None

    # 从这一点开始模拟升级后新代码；历史 UNKNOWN 只有聚合 change history。
    monkeypatch.setattr(packaging_occupancy, "apply_packaging_occupancy_effect_locked", real_apply)
    svc.reconcile_submission(ctx_for(Role.VIEWER, actor="viewer-legacy"),
                             submission_id=submission_id, at=t(50))
    bundle.worker.run_once()
    reconciled = store.get_submission(submission_id)
    assert reconciled.status is ch.SubmissionStatus.SUCCEEDED
    assert occupancy(db_path) == (5, 0)
    assert store.get_link_occupancy(_ACCOUNT, unknown.listing_key, listing.members[0].member_key) is None


def test_reconcile_not_found_fails_keeping_safe_occupancy(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc, plan_id="plan-nf")
    submission_id = result.submissions[0].submission_id
    submission = store.get_submission(submission_id)
    _to_unknown(db, store, submission, claim=6, final=7)
    bundle.adapter.on_status = ListingStatusResult(
        found=False, external_listing_id="EXT-1", observed_at=t(9)
    )
    svc.reconcile_submission(ctx_for(Role.VIEWER, actor="viewer-1"),
                             submission_id=submission_id, at=t(8))
    assert bundle.worker.run_once() is True
    failed = store.get_submission(submission_id)
    assert failed.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert failed.needs_review_reason
    assert failed.attempts[-1].kind is ch.AttemptKind.RECONCILE
    # 对账失败不自动释放 UNKNOWN 暴露量。
    assert occupancy(db_path) == (0, 5)


# ---------------------------------------------------------------------------
# 4. 原子性：多 SKU 第二项失败 / 事务注入失败 → 整笔回滚
# ---------------------------------------------------------------------------


def _to_sending(
    store: SQLiteChannelStore, submission: ch.Submission
) -> tuple[ch.Submission, ch.Job]:
    """把 QUEUED submission + PENDING job 推到 SENDING + RUNNING（worker 领取形态）。"""
    sending = submission.send_started(at=t(20))
    store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = store.list_jobs_for_submission(submission.submission_id)
    store.save_job(job.start(at=t(20)), expected_status=ch.JobStatus.PENDING)
    return store.get_submission(submission.submission_id), store.get_job(job.job_id)


def test_multi_sku_second_effect_capacity_failure_rolls_back_everything(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10, _SKU2: 2})  # SKU-2 容量不足
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    result = confirm_scenario(
        store, svc, plan_id="plan-two", members=(make_member(_SKU), make_member(_SKU2))
    )
    submission_id = result.submissions[0].submission_id
    sending_sub, running_job = _to_sending(store, store.get_submission(submission_id))
    listing = store.get_listing(_ACCOUNT, sending_sub.listing_key)
    plan = store.get_plan(result.plan.plan_id)
    # 手工构造“发布成功”终态 + 外部 ID 回填 + 双 SKU CONFIRM 效果批次。
    succeeded = sending_sub.succeed(
        make_attempt(sending_sub, ch.AttemptKind.SEND, ch.AttemptOutcome.SUCCEEDED, sec=30)
    )
    listing_after = listing.record_external_ids(
        external_listing_id="EXT-2",
        external_variant_ids={m.member_key: f"EV-{m.member_key}" for m in listing.members},
        recorded_at=t(30),
    )
    final_job = running_job.succeed(at=t(30))
    effects = effects_for(sending_sub, plan, OccupancyEffectKind.CONFIRM)
    assert len(effects) == 2  # SKU-1 与 SKU-2
    with pytest.raises(ConflictError):
        store.finalize_execution(
            submission=succeeded,
            job=final_job,
            listing=listing_after,
            occupancy_effects=effects,
        )
    # 整笔回滚：Submission/Job/Listing 全部零变化，两个 SKU 都无占用/历史。
    assert store.get_submission(submission_id) == sending_sub
    assert store.get_job(result.jobs[0].job_id) == running_job
    assert store.get_listing(_ACCOUNT, sending_sub.listing_key) == listing
    assert store.get_submission(submission_id).status is ch.SubmissionStatus.SENDING
    assert store.get_submission(submission_id).attempts == ()
    assert occupancy(db_path, _SKU) == (0, 0)
    assert occupancy(db_path, _SKU2) == (0, 0)
    assert allocation_row_count(db_path) == 0
    assert history_count(db_path) == 0


class _BoomStore(SQLiteChannelStore):
    """测试注入：占用批次叶方法先提交首条效果再抛错 → 验证整笔回滚。"""

    def __init__(self, db: SQLiteDatabase) -> None:
        super().__init__(db)
        self.armed = False

    def _apply_occupancy_effects_locked(self, conn, submission, effects) -> None:
        if not self.armed:
            return super()._apply_occupancy_effects_locked(conn, submission, effects)
        if effects:
            super()._apply_occupancy_effects_locked(conn, submission, effects[:1])
        raise RuntimeError("injected mid-transaction failure")


def test_transaction_injection_failure_rolls_back_partial_writes(db_path: str) -> None:
    db, base = build_env(db_path, on_hand={_SKU: 10, _SKU2: 10})
    svc = ChannelCommandService(store=base, write_gate=AllowWriteGate())
    result = confirm_scenario(
        base, svc, plan_id="plan-boom", members=(make_member(_SKU), make_member(_SKU2))
    )
    submission_id = result.submissions[0].submission_id
    sending_sub, running_job = _to_sending(base, base.get_submission(submission_id))
    succeeded = sending_sub.succeed(
        make_attempt(sending_sub, ch.AttemptKind.SEND, ch.AttemptOutcome.SUCCEEDED, sec=30)
    )
    final_job = running_job.succeed(at=t(30))
    effects = effects_for(
        sending_sub, base.get_plan(result.plan.plan_id), OccupancyEffectKind.CONFIRM
    )
    boom = _BoomStore(db)
    boom.armed = True
    with pytest.raises(RuntimeError, match="injected"):
        boom.finalize_execution(
            submission=succeeded,
            job=final_job,
            listing=None,
            occupancy_effects=effects,
        )
    # 首条效果已“提交”+ 实体行已写入同一事务 → 回滚后一切零变化。
    assert base.get_submission(submission_id).status is ch.SubmissionStatus.SENDING
    assert base.get_job(result.jobs[0].job_id).status is ch.JobStatus.RUNNING
    assert base.get_submission(submission_id).attempts == ()
    assert occupancy(db_path, _SKU) == (0, 0)
    assert occupancy(db_path, _SKU2) == (0, 0)
    assert history_count(db_path) == 0


# ---------------------------------------------------------------------------
# 5. 并发 / CAS
# ---------------------------------------------------------------------------


def test_claim_send_same_sku_serialized_until_terminal(db_path: str) -> None:
    """同 SKU 串行：未终态的第一 Job 持租约时第二 Job 领取被拒；终态（租约
    释放）后放行。"""
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    result_a = confirm_scenario(store, svc, plan_id="plan-s1")
    result_b = confirm_scenario(store, svc, plan_id="plan-s2")
    sub_a = store.get_submission(result_a.submissions[0].submission_id)
    job_a = store.get_job(result_a.jobs[0].job_id)
    sub_b = store.get_submission(result_b.submissions[0].submission_id)
    job_b = store.get_job(result_b.jobs[0].job_id)

    store.claim_send(job_a.start(at=t(30)), sub_a.send_started(at=t(30)))
    # 同 SKU（sku-1）第二个 Job 在第一个未终态时领取 → 稳定冲突。
    with pytest.raises(ConflictError):
        store.claim_send(job_b.start(at=t(31)), sub_b.send_started(at=t(31)))
    assert store.get_submission(sub_b.submission_id).status is ch.SubmissionStatus.QUEUED
    assert store.get_job(job_b.job_id).status is ch.JobStatus.PENDING
    # 第一 Job 终态（UNKNOWN + 安全占用；租约释放）→ 第二 Job 可领取。
    sending_a = store.get_submission(sub_a.submission_id)
    unknown_a = sending_a.mark_unknown(
        make_attempt(
            sending_a,
            ch.AttemptKind.SEND,
            ch.AttemptOutcome.UNKNOWN,
            sec=32,
            uncertain=ch.UncertainReason.TIMEOUT,
        )
    )
    effects = effects_for(
        sending_a, store.get_plan("plan-s1"), OccupancyEffectKind.MARK_UNKNOWN
    )
    store.finalize_execution(
        submission=unknown_a,
        job=store.get_job(job_a.job_id).mark_unknown(at=t(32)),
        occupancy_effects=effects,
    )
    store.claim_send(job_b.start(at=t(33)), sub_b.send_started(at=t(33)))
    assert store.get_job(job_b.job_id).status is ch.JobStatus.RUNNING
    assert store.get_submission(sub_b.submission_id).status is ch.SubmissionStatus.SENDING
    assert occupancy(db_path) == (0, 10)


def test_concurrent_claim_send_single_winner(db_path: str) -> None:
    _, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    result = confirm_scenario(store, svc, plan_id="plan-cc")
    submission_id = result.submissions[0].submission_id
    submission = store.get_submission(submission_id)
    job = store.get_job(result.jobs[0].job_id)

    outcomes: list[str] = []
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def claim(seconds: int) -> None:
        try:
            sending = submission.send_started(at=t(seconds))
            running = job.start(at=t(seconds))
            SQLiteChannelStore(SQLiteDatabase(db_path)).claim_send(running, sending)
            outcomes.append("won")
        except ConflictError:
            outcomes.append("conflict")
        except BaseException as exc:  # noqa: BLE001 —— 记录后释放屏障
            errors.append(exc)
            outcomes.append("error")
        finally:
            barrier.wait()

    threads = [threading.Thread(target=claim, args=(s,)) for s in (40, 41)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert sorted(outcomes) == ["conflict", "won"]
    final_sub = store.get_submission(submission_id)
    final_job = store.get_job(result.jobs[0].job_id)
    assert final_sub.status is ch.SubmissionStatus.SENDING
    assert final_job.status is ch.JobStatus.RUNNING


def test_claim_send_rejected_after_cancel_without_changes(db_path: str) -> None:
    _, store = build_env(db_path)
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    result = confirm_scenario(store, svc, plan_id="plan-cx")
    submission_id = result.submissions[0].submission_id
    action = svc.cancel_submission(ctx_for(Role.PUBLISHER, actor="publisher-1"),
                                   submission_id=submission_id, reason="不再需要", at=t(7))
    assert action.submission.status is ch.SubmissionStatus.CANCELED
    # 直接以确认时刻的 QUEUED/PENDING DTO（陈旧）构造领取目标；store CAS 以存行
    # 状态（已取消）拒绝，零变化。
    original = result.submissions[0]
    sending = original.send_started(at=t(8))
    running = result.jobs[0].start(at=t(8))  # 陈旧 PENDING DTO（存行已 CANCELED）
    with pytest.raises(ConflictError):
        store.claim_send(running, sending)
    assert store.get_submission(submission_id).status is ch.SubmissionStatus.CANCELED
    assert store.get_job(result.jobs[0].job_id).status is ch.JobStatus.CANCELED


def test_finalize_stale_running_job_conflicts(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc, plan_id="plan-stale")
    submission_id = result.submissions[0].submission_id
    assert bundle.worker.run_once() is True
    # worker B 仍持有领取前的 QUEUED/PENDING DTO（陈旧），尝试收尾为 UNKNOWN。
    stale_sending = result.submissions[0].send_started(at=t(60))
    stale_running = result.jobs[0].start(at=t(60))
    stale_unknown = stale_sending.mark_unknown(
        make_attempt(
            stale_sending,
            ch.AttemptKind.SEND,
            ch.AttemptOutcome.UNKNOWN,
            sec=60,
            uncertain=ch.UncertainReason.RESPONSE_LOST,
        )
    )
    with pytest.raises(ConflictError):
        store.finalize_execution(
            submission=stale_unknown,
            job=stale_running.mark_unknown(at=t(60)),
        )
    assert store.get_submission(submission_id).status is ch.SubmissionStatus.SUCCEEDED
    assert occupancy(db_path) == (5, 0)
    assert history_count(db_path) == 2


# ---------------------------------------------------------------------------
# 6. 崩溃恢复幂等（真实 Worker + 真实 SQLite Store）
# ---------------------------------------------------------------------------


def test_worker_recovery_fail_safe_idempotent_and_never_replays(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc, plan_id="plan-crash")
    submission_id = result.submissions[0].submission_id
    worker, adapter = bundle.worker, bundle.adapter
    # 崩溃现场：Job RUNNING + Submission SENDING（渠道写结果未知）。
    _to_sending(store, store.get_submission(submission_id))
    assert len(store.list_running_jobs()) == 1
    assert worker.recover() == 1
    recovered_sub = store.get_submission(submission_id)
    recovered_job = store.get_job(result.jobs[0].job_id)
    assert recovered_sub.status is ch.SubmissionStatus.UNKNOWN
    assert recovered_sub.attempts[0].uncertain_reason is ch.UncertainReason.RESPONSE_LOST
    assert recovered_job.status is ch.JobStatus.UNKNOWN
    change_id = change_id_for(submission_id, _SKU, _ACCOUNT)
    assert occupancy(db_path) == (0, 5)
    assert change_history(db_path, change_id) == [("unknown", 0, 5)]
    # 再次扫描不重复效果；不重放发送。
    assert worker.recover() == 0
    assert history_count(db_path) == 1
    assert occupancy(db_path) == (0, 5)
    assert len(adapter.calls) == 0
    assert worker.run_once() is False
    # 恢复后可只读对账正常推进（同一 change 历史）。
    svc.reconcile_submission(ctx_for(Role.VIEWER, actor="viewer-1"),
                             submission_id=submission_id, at=t(50))
    assert worker.run_once() is True
    assert store.get_submission(submission_id).status is ch.SubmissionStatus.SUCCEEDED
    assert change_history(db_path, change_id) == [("unknown", 0, 5), ("succeeded", 5, 0)]


def test_worker_recovery_of_interrupted_reconcile_marks_needs_review(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc, plan_id="plan-rc3")
    submission_id = result.submissions[0].submission_id
    worker = bundle.worker
    _to_unknown(db, store, store.get_submission(submission_id), claim=6, final=7)
    svc.reconcile_submission(ctx_for(Role.VIEWER, actor="viewer-1"),
                             submission_id=submission_id, at=t(8))
    reconcile_job = next(
        j for j in store.list_jobs_for_submission(submission_id)
        if j.job_type == "channel.reconcile"
    )
    store.save_job(reconcile_job.start(at=t(8)), expected_status=ch.JobStatus.PENDING)
    assert store.get_submission(submission_id).status is ch.SubmissionStatus.RECONCILING
    assert worker.recover() == 1
    final_sub = store.get_submission(submission_id)
    assert final_sub.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert final_sub.needs_review_reason
    assert store.get_job(reconcile_job.job_id).status is ch.JobStatus.UNKNOWN
    assert worker.recover() == 0
    assert occupancy(db_path) == (0, 5)  # UNKNOWN 占用保留（无自动释放）
    action = svc.reconcile_submission(ctx_for(Role.VIEWER, actor="viewer-1"),
                                      submission_id=submission_id, at=t(1001))
    assert action.submission.attempts == final_sub.attempts
    assert action.submission.payload == final_sub.payload
    assert worker.run_once() is True
    settled = store.get_submission(submission_id)
    assert settled.status is ch.SubmissionStatus.SUCCEEDED
    assert len(settled.attempts) == 2
    assert settled.attempts[0] == final_sub.attempts[0]
    assert occupancy(db_path) == (5, 0)
    assert store.get_job(reconcile_job.job_id).status is ch.JobStatus.UNKNOWN
    assert worker.run_once() is False


# ---------------------------------------------------------------------------
# 7. 发送前门禁（BLOCKED / 补货 requeue / 售价漂移阻断计划）
# ---------------------------------------------------------------------------


def test_worker_gate_blocks_stock_shortage_and_requeue_executes(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 8})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    confirm_scenario(store, svc, plan_id="plan-a")
    result_b = confirm_scenario(store, svc, plan_id="plan-b")
    worker, adapter = bundle.worker, bundle.adapter
    assert worker.run_once() is True  # A 成功（占用 5）
    assert occupancy(db_path) == (5, 0)
    assert worker.run_once() is True  # B 门禁阻断：可分配 3 < 5
    b_sub = store.get_submission(result_b.submissions[0].submission_id)
    b_job = store.get_job(result_b.jobs[0].job_id)
    assert b_sub.status is ch.SubmissionStatus.BLOCKED
    assert b_job.status is ch.JobStatus.CANCELED
    assert len(adapter.calls) == 1  # B 未发送
    assert occupancy(db_path) == (5, 0)  # 阻断零占用
    # 补货后显式「重新检查并执行」（新 PENDING Job；不自动重试）。
    set_on_hand(db, _SKU, 10, "refill")
    action = svc.requeue_submission(
        ctx_for(Role.PUBLISHER, actor="publisher-1"),
        submission_id=result_b.submissions[0].submission_id,
        at=t(8),
    )
    assert action.submission.status is ch.SubmissionStatus.QUEUED
    assert worker.run_once() is True
    assert store.get_submission(result_b.submissions[0].submission_id).status \
        is ch.SubmissionStatus.SUCCEEDED
    assert occupancy(db_path) == (10, 0)
    assert len(adapter.calls) == 2


def test_worker_gate_blocks_price_change_and_marks_plan(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc, plan_id="plan-price")
    submission_id = result.submissions[0].submission_id
    # 确认后售价漂移（追加更高价；时间单调）。
    svc.set_channel_price(
        ctx_for(Role.EDITOR, actor="editor-2"),
        channel_account_key=_ACCOUNT,
        internal_sku=_SKU,
        amount=13990,
        occurred_at=t(7),
    )
    assert bundle.worker.run_once() is True
    b_sub = store.get_submission(submission_id)
    assert b_sub.status is ch.SubmissionStatus.BLOCKED
    assert "售价" in b_sub.blocked_reason
    assert store.get_job(result.jobs[0].job_id).status is ch.JobStatus.CANCELED
    # 计划进入 blocked_price_changed（block_before_send 的 plan 变化同事务）。
    plan = store.get_plan("plan-price")
    assert plan.status is ch.ListingPlanStatus.BLOCKED_PRICE_CHANGED
    assert occupancy(db_path) == (0, 0)
    assert len(bundle.adapter.calls) == 0


# ---------------------------------------------------------------------------
# 8. finalize effects 严格绑定持久状态（Codex 高风险验收修正）
# ---------------------------------------------------------------------------


def _assert_drift_conflict(exc: ConflictError) -> None:
    assert exc.details.get("reason") == "occupancy_effects_drift"


def test_finalize_rejects_drifted_effects_before_any_write(db_path: str) -> None:
    """CAS 路径：终态前携带“多 SKU / 改数量 / 错误 kind / 省略”effects 一律在
    任何实体写之前以稳定冲突拒绝；只接受与持久 Plan/Submission 严格等价的批次。"""
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    result = confirm_scenario(store, svc, plan_id="plan-efx")
    submission_id = result.submissions[0].submission_id
    sending_sub, running_job = _to_sending(store, store.get_submission(submission_id))
    plan = store.get_plan(result.plan.plan_id)
    succeeded = sending_sub.succeed(
        make_attempt(sending_sub, ch.AttemptKind.SEND, ch.AttemptOutcome.SUCCEEDED, sec=30)
    )
    final_job = running_job.succeed(at=t(30))
    correct = effects_for(sending_sub, plan, OccupancyEffectKind.CONFIRM)
    assert correct == (SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),)

    def expect_rejected(effects: tuple) -> None:
        with pytest.raises(ConflictError) as exc:
            store.finalize_execution(submission=succeeded, job=final_job,
                                     listing=None, occupancy_effects=effects)
        _assert_drift_conflict(exc.value)
        # 每次漂移尝试零变化：实体与占用/历史都保持在提交前状态。
        assert store.get_submission(submission_id) == sending_sub
        assert store.get_job(result.jobs[0].job_id) == running_job
        assert store.get_submission(submission_id).attempts == ()
        assert history_count(db_path) == 0
        assert allocation_row_count(db_path) == 0

    # 省略（空批次）。
    expect_rejected(())
    # 额外 SKU（sku-2 不在持久 Plan members）。
    expect_rejected(
        (
            SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),
            SkuOccupancyEffect(_SKU2, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),
        )
    )
    # 改数量（6 ≠ 持久 member.required_base_units=5）。
    expect_rejected((SkuOccupancyEffect(_SKU, _ACCOUNT, 6, OccupancyEffectKind.CONFIRM),))
    # 错误 kind（MARK_UNKNOWN 代替 CONFIRM）。
    expect_rejected((SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.MARK_UNKNOWN),))
    # 错误账号。
    expect_rejected((SkuOccupancyEffect(_SKU, "another-account", 5, OccupancyEffectKind.CONFIRM),))
    # 顺序颠倒无法构造（单元素），用重复元素验证去重/形状精确。
    expect_rejected(
        (
            SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),
            SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),
        )
    )
    # 只接受精确期望批次 → 成功落库。
    store.finalize_execution(submission=succeeded, job=final_job,
                             listing=None, occupancy_effects=correct)
    assert store.get_submission(submission_id).status is ch.SubmissionStatus.SUCCEEDED
    assert occupancy(db_path) == (5, 0)
    assert history_count(db_path) == 1


def test_finalize_replay_drift_rejects_empty_extra_and_changed_effects(db_path: str) -> None:
    """成功重放：省略 effects / 额外 SKU / 改数量 / 改 kind 的重放一律稳定冲突，
    占用、历史与实体零变化；精确同内容重放仍然成功且幂等。"""
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc)
    submission_id = result.submissions[0].submission_id
    assert bundle.worker.run_once() is True
    final_sub = store.get_submission(submission_id)
    final_job = store.get_job(result.jobs[0].job_id)
    final_listing = store.get_listing(_ACCOUNT, final_sub.listing_key)
    plan = store.get_plan(result.plan.plan_id)
    correct = effects_for(final_sub, plan, OccupancyEffectKind.CONFIRM)

    def expect_rejected(effects: tuple) -> None:
        with pytest.raises(ConflictError) as exc:
            store.finalize_execution(
                submission=final_sub,
                job=final_job,
                listing=final_listing,
                occupancy_effects=effects,
            )
        _assert_drift_conflict(exc.value)
        assert store.get_submission(submission_id) == final_sub
        assert occupancy(db_path) == (5, 0)
        assert history_count(db_path) == 2

    expect_rejected(())  # 省略 effects（原漏洞：可漏占用）
    expect_rejected(
        (
            SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),
            SkuOccupancyEffect(_SKU2, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),
        )
    )  # 额外 SKU（原漏洞：可额外占用）
    expect_rejected((SkuOccupancyEffect(_SKU, _ACCOUNT, 6, OccupancyEffectKind.CONFIRM),))
    expect_rejected((SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.MARK_UNKNOWN),))
    # 精确重放（含正确 effects）依然成功、零变化。
    store.finalize_execution(
        submission=final_sub,
        job=final_job,
        listing=final_listing,
        occupancy_effects=correct,
    )
    assert store.get_submission(submission_id) == final_sub
    assert occupancy(db_path) == (5, 0)
    assert history_count(db_path) == 2
    assert len(final_sub.attempts) == 1


def test_update_and_stop_finalize_require_empty_effects(db_path: str) -> None:
    """update 操作（持久 Plan 缺省/非 publish）：即使终态 SUCCEEDED 也强制空
    effects——携带任何占用批次都会在写前被拒绝。"""
    _, store = build_env(db_path)
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    result = confirm_scenario(store, svc, plan_id="plan-up-empty")
    submission_id = result.submissions[0].submission_id
    listing = store.get_listing(_ACCOUNT, store.get_submission(submission_id).listing_key)
    # 播种 UPDATE Submission（无 plan；与既有 S6-04B worker 测试同构）。
    payload = make_payload({"title": "Nuevo", "price_clp": 11990, "update": True})
    draft = ch.Submission(
        submission_id="sub-update-empty",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=_ACCOUNT,
        operation=ch.SubmissionOperation.UPDATE,
        listing_key=store.get_submission(submission_id).listing_key,
        payload=payload,
        created_by="alice",
        created_at=t(10),
        plan_id=None,
    )
    queued = draft.queue(at=t(10))
    store.save_submission(queued)
    update_job = ch.Job(
        job_id="sub-update-empty.job.1",
        job_type="channel.update",
        submission_id="sub-update-empty",
        created_by="alice",
        created_at=t(10),
        status=ch.JobStatus.PENDING,
    )
    store.create_job(update_job)
    sending, running = _to_sending(store, store.get_submission("sub-update-empty"))
    succeeded = sending.succeed(
        make_attempt(sending, ch.AttemptKind.SEND, ch.AttemptOutcome.SUCCEEDED, sec=30)
    )
    final_job = running.succeed(at=t(30))
    with pytest.raises(ConflictError) as exc:
        store.finalize_execution(
            submission=succeeded,
            job=final_job,
            listing=None,
            occupancy_effects=(
                SkuOccupancyEffect(_SKU, _ACCOUNT, 5, OccupancyEffectKind.CONFIRM),
            ),
        )
    _assert_drift_conflict(exc.value)
    assert store.get_submission("sub-update-empty") == sending
    assert history_count(db_path) == 0
    # update 成功终态必须空 effects → 成功落库。
    store.finalize_execution(submission=succeeded, job=final_job, listing=None)
    assert store.get_submission("sub-update-empty").status is ch.SubmissionStatus.SUCCEEDED
    assert occupancy(db_path) == (0, 0)
    del listing


def test_long_token_occupancy_identity_is_bounded_and_stable(db_path: str) -> None:
    """超长（仍合法）account/SKU/plan token 端到端发布成功：占用 change_id 与
    operation_id 固定有界（68/75 字符），同一 (submission, SKU, account) 派生稳定，
    精确重放同 ID 幂等、零重复占用。"""
    long_account = "acct-" + "m" * 1200
    long_sku = "sku-" + "s" * 1200
    long_plan = "plan-" + "p" * 1200
    seed_graph(db_path, skus=(long_sku,))
    db = SQLiteDatabase(db_path)
    set_on_hand(db, long_sku, 10, "long")
    store = SQLiteChannelStore(db)
    store.save_account(make_account(key=long_account))
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(
        store,
        svc,
        plan_id=long_plan,
        members=(make_member(long_sku),),
        account_key=long_account,
    )
    submission_id = result.submissions[0].submission_id
    # 长链派生（plan → listing_key → submission_id）确实超长：旧直拼身份会无界。
    assert len(submission_id) > 1000
    assert bundle.worker.run_once() is True
    assert store.get_submission(submission_id).status is ch.SubmissionStatus.SUCCEEDED
    assert occupancy(db_path, long_sku, long_account) == (5, 0)
    change_id = change_id_for(submission_id, long_sku, long_account)
    assert len(change_id) == len("occ-") + 64  # 固定有界（68）
    assert change_history(db_path, change_id) == [("reserved", 0, 5), ("succeeded", 5, 0)]
    # operation_id 同样有界（submission: + 64 hex）。
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT operation_id FROM occupancy_change_history WHERE change_id = ?",
            (change_id,),
        ).fetchone()
        assert row is not None and len(str(row[0])) == len("submission:") + 64
    finally:
        conn.close()
    # 派生稳定：同一输入重复得到同一固定长度 ID。
    again, op_again = _store_occupancy_change_id(submission_id, long_sku, long_account)
    assert again == change_id
    assert len(op_again) == len("submission:") + 64
    # 精确同内容重放（同 change_id 同指纹）→ 幂等 no-op、不重复占用。
    final_sub = store.get_submission(submission_id)
    final_job = store.get_job(result.jobs[0].job_id)
    final_listing = store.get_listing(long_account, final_sub.listing_key)
    effects = effects_for(final_sub, store.get_plan(long_plan), OccupancyEffectKind.CONFIRM)
    store.finalize_execution(
        submission=final_sub,
        job=final_job,
        listing=final_listing,
        occupancy_effects=effects,
    )
    assert history_count(db_path) == 2
    assert occupancy(db_path, long_sku, long_account) == (5, 0)


# ---------------------------------------------------------------------------
# 描述独立写步骤（2026-09-14 紧急修复）：真实 SQLite 原子生成 + 显式补齐
# ---------------------------------------------------------------------------


class _DescriptionAdapter(AdapterHarness):
    """描述能力版 fake Adapter（真实 SQLite 场景用；记录描述调用）。"""

    supports_description = True

    def write_description(
        self, account: ch.ChannelAccount, listing: ch.ChannelListing, payload: ch.FrozenPayload
    ) -> ch.DescriptionWriteResult:
        self.calls.append(
            ("write_description", account.channel_account_key, listing.listing_key, payload)
        )
        return ch.DescriptionWriteResult(
            external_listing_id=listing.external_listing_id or "EXT-1",
            plain_text=ch.description_plain_text(payload),
            changed=True,
            observed_at=t(9),
        )

    def read_description(
        self, account: ch.ChannelAccount, listing: ch.ChannelListing
    ) -> ch.DescriptionStatusResult:
        self.calls.append(
            ("read_description", account.channel_account_key, listing.listing_key, None)
        )
        return ch.DescriptionStatusResult(
            found=True,
            external_listing_id=listing.external_listing_id or "EXT-1",
            plain_text=None,
            observed_at=t(9),
        )


def _description_worker(db: SQLiteDatabase, store: SQLiteChannelStore) -> WorkerBundle:
    adapter = _DescriptionAdapter()
    worker = ChannelWorker(
        store=store,
        adapters={ch.Channel.MERCADO_LIBRE: adapter},  # type: ignore[dict-item]
        availability=SqliteAvailabilityPort(db),
        write_gate=AllowWriteGate(),
        clock=_MonotonicClock(2000),
    )
    return WorkerBundle(worker, adapter)


def _description_rows(store: SQLiteChannelStore) -> tuple[ch.Submission, ...]:
    return tuple(
        row
        for row in store.list_submissions_for_account(_ACCOUNT)
        if ch.is_description_submission(row)
    )


def test_sqlite_publish_generates_description_step_in_same_transaction(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = _description_worker(db, store)
    result = confirm_scenario(store, svc)
    publish_id = result.submissions[0].submission_id
    assert bundle.worker.run_once() is True
    publish = store.get_submission(publish_id)
    assert publish.status is ch.SubmissionStatus.SUCCEEDED
    listing = store.get_listing(_ACCOUNT, publish.listing_key)
    assert listing is not None and listing.external_listing_id == "EXT-1"
    # 描述步骤与 item 创建同事务落库（SQLite 真实持久化）。
    (description,) = _description_rows(store)
    assert description.payload.payload_bytes == ch.canonical_json_bytes(
        {ch.DESCRIPTION_PLAIN_TEXT_KEY: "Polerón de algodón para niños"}
    )
    jobs = store.list_jobs_for_submission(description.submission_id)
    assert [job.job_type for job in jobs] == [ch.JOB_TYPE_DESCRIPTION]
    assert jobs[0].status is ch.JobStatus.PENDING
    assert description.status is ch.SubmissionStatus.QUEUED
    # 占用与 item 创建已在同一事务确认（描述步骤不改变占用）。
    assert occupancy(db_path) == (5, 0)
    # 执行描述步骤：真实 SQLite 终态落库；占用/Listing 不变。
    assert bundle.worker.run_once() is True
    done = store.get_submission(description.submission_id)
    assert done.status is ch.SubmissionStatus.SUCCEEDED
    assert occupancy(db_path) == (5, 0)
    after = store.get_listing(_ACCOUNT, publish.listing_key)
    assert after is not None and after.external_listing_id == "EXT-1"
    assert [call[0] for call in bundle.adapter.calls] == ["publish", "write_description"]


def test_sqlite_description_step_insert_failure_never_loses_item_creation(db_path: str) -> None:
    """描述步骤植入冲突只回滚保存点：发布成功 + 外部 ID + 占用必须保留。"""
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = _description_worker(db, store)
    result = confirm_scenario(store, svc)
    publish_id = result.submissions[0].submission_id
    # 造一个冲突：预先占用同一个描述步骤 job_id（内容不同 → drift 冲突）。
    queued = store.get_submission(publish_id)
    assert queued is not None
    listing_key = queued.listing_key
    seed = ch.Submission(
        submission_id="seed-description",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key=_ACCOUNT,
        operation=ch.SubmissionOperation.UPDATE,
        listing_key=listing_key,
        payload=ch.build_description_payload("texto semilla"),
        created_by="alice",
        created_at=t(1),
        status=ch.SubmissionStatus.DRAFT,
    )
    store.save_submission(seed)
    seed_job = ch.Job(
        job_id=f"{publish_id}.description.job.1",
        job_type=ch.JOB_TYPE_DESCRIPTION,
        submission_id="seed-description",
        created_by="alice",
        created_at=t(1),
    )
    store.create_job(seed_job)
    # 第一个 PENDING 是 seed Job（先被取消），第二个才是发布 Job。
    assert bundle.worker.run_once() is True
    assert store.get_job(seed_job.job_id).status is ch.JobStatus.CANCELED
    # 发布：Worker 生成的描述步骤 job_id 与 seed 冲突 → 保存点回滚，item 创建保留。
    assert bundle.worker.run_once() is True
    publish = store.get_submission(publish_id)
    assert publish.status is ch.SubmissionStatus.SUCCEEDED
    listing = store.get_listing(_ACCOUNT, listing_key)
    assert listing is not None and listing.external_listing_id == "EXT-1"
    assert occupancy(db_path) == (5, 0)
    assert tuple(
        s for s in store.list_submissions_for_account(_ACCOUNT)
        if s.submission_id == f"{publish_id}.description"
    ) == ()


def test_sqlite_create_description_step_idempotent_and_drift_conflicts(db_path: str) -> None:
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = _description_worker(db, store)
    result = confirm_scenario(store, svc)
    publish_id = result.submissions[0].submission_id
    assert bundle.worker.run_once() is True
    (description,) = _description_rows(store)
    stored = store.get_submission(description.submission_id)
    stored_job = store.list_jobs_for_submission(description.submission_id)[0]
    # 同内容重放幂等（no-op，不新增行）。
    store.create_description_step(stored, stored_job)
    assert len(store.list_jobs_for_submission(description.submission_id)) == 1
    # 内容漂移 → ConflictError（不覆盖）。
    drifted = ch.build_description_payload("otro texto distinto")
    replacement = ch.Submission(
        submission_id=description.submission_id,
        channel=description.channel,
        channel_account_key=description.channel_account_key,
        operation=description.operation,
        listing_key=description.listing_key,
        payload=drifted,
        created_by=description.created_by,
        created_at=description.created_at,
        plan_id=description.plan_id,
    ).queue(at=t(3000))
    try:
        store.create_description_step(replacement, stored_job)
    except ConflictError:
        pass
    else:  # pragma: no cover - 必须冲突
        raise AssertionError("description step drift must conflict")
    assert store.get_submission(description.submission_id) == stored


def test_unknown_send_query_error_preserves_occupancy_without_crashing(db_path: str) -> None:
    from commerce_ops.adapters.channel.bridge import ChannelBridgeError
    db, store = build_env(db_path, on_hand={_SKU: 10})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    bundle = make_worker(db, store)
    result = confirm_scenario(store, svc, plan_id="query-failure-after-unknown")
    bundle.adapter.on_publish = TimeoutError("unknown send")
    assert bundle.worker.run_once()
    sub_id = result.submissions[0].submission_id
    original = store.get_submission(sub_id)
    bundle.adapter.on_status = ChannelBridgeError(ch.ChannelError(
        kind=ch.ChannelFailureKind.LISTING, message="listing has no external id yet",
        code="missing_external_id", occurred_at=t(1001)))
    svc.reconcile_submission(ctx_for(Role.VIEWER), submission_id=sub_id, at=t(1001))
    assert bundle.worker.run_once()
    final = store.get_submission(sub_id)
    assert final.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert final.attempts[0] == original.attempts[0]
    assert final.attempts[-1].kind is ch.AttemptKind.RECONCILE
    assert final.attempts[-1].outcome is ch.AttemptOutcome.UNKNOWN
    assert occupancy(db_path) == (0, 5)
    assert final.to_public()["recovery"]["can_resubmit"] is False


@pytest.mark.parametrize("on_hand", [0, 10])
@pytest.mark.parametrize("uncertain", [False, True])
def test_direct_publish_claim_and_finalize_without_local_reservation(db_path, on_hand, uncertain):
    db, store = build_env(db_path, on_hand={_SKU: on_hand})
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    result = confirm_scenario(store, svc, inventory_policy=InventoryPolicy.CHANNEL_DIRECT)
    class Eligibility:
        def require_product_skus(self, product_key, source_revision_id, sku_set):
            assert (product_key, source_revision_id, sku_set) == ("pkey-1", "rev-1", frozenset({_SKU}))

    adapter = AdapterHarness()
    bundle = WorkerBundle(ChannelWorker(
        store=store, adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=SqliteAvailabilityPort(db), write_gate=AllowWriteGate(),
        clock=_MonotonicClock(1000), sku_eligibility=Eligibility(),
    ), adapter)
    if uncertain:
        bundle.adapter.on_publish = TimeoutError("synthetic timeout")
    before_history = history_count(db_path)
    bundle.worker.run_once()
    submission = store.get_submission(result.submissions[0].submission_id)
    expected = ch.SubmissionStatus.UNKNOWN if uncertain else ch.SubmissionStatus.SUCCEEDED
    assert submission.status is expected
    assert len(submission.attempts) == 1
    assert occupancy(db_path) == (0, 0)
    assert history_count(db_path) == before_history
    assert SQLiteInventoryLedgerRepository(db).get_balance(_SKU).on_hand == on_hand
    bundle.worker.run_once()
    assert len([c for c in bundle.adapter.calls if c[0] == "publish"]) == 1
