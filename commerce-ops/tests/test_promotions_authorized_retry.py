from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.promotions.service import PromotionsService
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.promotions_repository import SQLitePromotionsRepository


NOW = datetime(2026, 10, 12, 15, 30, tzinfo=timezone.utc)
ADMIN_CLI = ExecutionContext(
    "admin",
    Source.CLI,
    frozenset({Capability.ADMIN, Capability.READ, Capability.PRODUCT_WRITE}),
)


class Gate:
    def require_write_allowed(self, *args):
        pass

    def require_write_allowed_in_transaction(self, context, action, conn):
        assert conn.in_transaction


class Accounts:
    def __init__(self):
        self.account = ChannelAccount(
            Channel.MERCADO_LIBRE,
            "acct-1",
            "Synthetic",
            "invalid-test-ref",
            status=ChannelAccountStatus.ENABLED,
        )

    def get_account(self, key):
        return self.account if key == "acct-1" else None

    def list_accounts(self):
        return [self.account]


class Gateway:
    def __init__(self, *, joined=False, price=10000, broken=False, activity_status=None,
                 activities_complete=True, max_price=9500):
        self.joined = joined
        self.price = price
        self.broken = broken
        self.activity_status = activity_status
        self.activities_complete = activities_complete
        self.max_price = max_price
        self.join_after_write = True
        self.writes = []

    def inspect(self, account, item_id):
        if self.broken:
            raise RuntimeError("synthetic read failure")
        status = "started" if self.joined else (self.activity_status or "candidate")
        return {
            "item_id": item_id,
            "seller_id": "seller-synthetic",
            "site_id": "MLC",
            "status": "active",
            "current_price": self.price,
            "original_price": 10000,
            "available_quantity": 10,
            "identity_valid": True,
            "activities_complete": self.activities_complete,
            "activities": [
                {
                    "id": None,
                    "type": "PRICE_DISCOUNT",
                    "status": status,
                    "original_price": 10000,
                    "price": 9000 if self.joined else None,
                    "min_discounted_price": 5000,
                    "max_discounted_price": self.max_price,
                    "start_date": "2026-10-12",
                    "finish_date": "2026-10-14",
                }
            ],
        }

    def catalog(self, *args, **kwargs):
        return {"items": []}

    def write(self, *args):
        self.writes.append(args)
        if self.join_after_write:
            self.joined = True
        return {"http_status": 200}


def make_plan():
    params = {
        "deal_price": 9000,
        "start_date": "2026-10-12",
        "finish_date": "2026-10-14",
    }
    activity = {
        "id": None,
        "type": "PRICE_DISCOUNT",
        "status": "candidate",
        "original_price": 10000,
        "price": None,
        "min_discounted_price": 5000,
        "max_discounted_price": 9500,
        "start_date": "2026-10-12",
        "finish_date": "2026-10-14",
    }
    return {
        "plan_id": "plan-1",
        "account_key": "acct-1",
        "promotion_id": "",
        "promotion_type": "PRICE_DISCOUNT",
        "action": "join",
        "version": 1,
        "state": "READY",
        "created_at": (NOW - timedelta(hours=1)).isoformat(),
        "expires_at": (NOW - timedelta(minutes=20)).isoformat(),
        "can_execute": False,
        "rows": [
            {
                "row_id": "row-1",
                "item_id": "MLC100",
                "state": "READY",
                "parameters": params,
                "promotion": activity.copy(),
                "proposed_price": 9000,
                "proposed_top_price": None,
                "fingerprint": "a" * 64,
                "observed": {
                    "item_id": "MLC100",
                    "seller_id": "seller-synthetic",
                    "site_id": "MLC",
                    "current_price": 10000,
                    "original_price": 10000,
                    "activity": activity,
                },
                "claimed_at": None,
            }
        ],
    }


def prepare_unknown(tmp_path, *, other_row=None, claim_minutes=20):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = SQLiteDatabase(tmp_path / "test.sqlite")
    db.migrate()
    SQLiteChannelAccountRepository(db).create(
        ChannelAccount(
            Channel.MERCADO_LIBRE,
            "acct-1",
            "Synthetic",
            "invalid-test-ref",
            config_profile={"listing_type_id": "gold_special"},
        )
    )
    store = SQLitePromotionsRepository(db)
    gate = Gate()
    plan = make_plan()
    if other_row:
        plan["rows"].append(other_row)
    store.save_plan(
        ADMIN_CLI,
        plan,
        actor="admin",
        idempotency_key="preview-test",
        fingerprint="b" * 64,
        write_gate=gate,
    )
    confirmed = store.confirm_plan(
        ADMIN_CLI,
        "plan-1",
        expected_version=1,
        idempotency_key="confirm-test",
        fingerprint="c" * 64,
        now=(NOW - timedelta(minutes=30)).isoformat(),
        write_gate=gate,
    )
    claim = store.claim_next(
        ADMIN_CLI,
        "plan-1",
        now=(NOW - timedelta(minutes=claim_minutes)).isoformat(),
        write_gate=gate,
    )
    assert claim and claim["row"]["row_id"] == "row-1"
    unknown = store.finish_row(
        ADMIN_CLI,
        "plan-1",
        "row-1",
        state="UNKNOWN",
        reason="响应中断，尚未确认结果。",
        observed=plan["rows"][0]["observed"],
        now=(NOW - timedelta(minutes=max(0, claim_minutes - 1))).isoformat(),
        release_lock=False,
        write_gate=gate,
    )
    return db, store, gate, unknown


def service(store, gate, gateway, *, clock=lambda: NOW, allow_grant=False):
    return PromotionsService(
        Accounts(),
        type("Grants", (), {"can_access": lambda self, actor, key: allow_grant})(),
        gateway,
        store,
        gate,
        clock=clock,
    )


def retry(svc, plan, *, key="retry-key", reason="我确认只重新准备该单行"):
    return svc.authorize_unknown_retry(
        ADMIN_CLI,
        "plan-1",
        "row-1",
        plan["version"],
        key,
        confirm=True,
        acknowledge_unknown=True,
        reason=reason,
    )


def test_authorized_retry_reprepares_once_preserves_history_and_claims_once(tmp_path):
    db, store, gate, unknown = prepare_unknown(tmp_path)
    gateway = Gateway()
    svc = service(store, gate, gateway)

    ready = retry(svc, unknown)
    row = ready["rows"][0]
    assert row["state"] == "READY"
    assert row["parameters"] == make_plan()["rows"][0]["parameters"]
    assert row["retry_authorization"]["confirmed_by"] == "admin"
    assert row["retry_history"][0]["previous"]["state"] == "UNKNOWN"
    assert row["retry_history"][0]["previous"]["reason"] == "响应中断，尚未确认结果。"
    assert ready["state"] == "SENDING"
    assert ready["expires_at"] > unknown["expires_at"]
    assert gateway.writes == []

    replay = retry(svc, unknown)
    assert replay["version"] == ready["version"]
    assert replay["rows"][0]["state"] == "READY"
    assert store.get_authorized_retry("admin", "retry-key", _retry_fingerprint()) == ready
    with pytest.raises(ConflictError, match="different request"):
        retry(svc, unknown, key="retry-key", reason="不同的授权理由")

    claim = store.claim_next(
        ADMIN_CLI, "plan-1", now=NOW.isoformat(), write_gate=gate
    )
    assert claim and claim["row"]["state"] == "SENDING"
    assert len(gateway.writes) == 0
    with pytest.raises(InvalidStateError):
        retry(svc, ready, key="retry-second")
    conn = db.connect()
    audit = conn.execute(
        "SELECT action,state,details_json FROM promotions_audit WHERE action='authorize_unknown_retry'"
    ).fetchone()
    conn.close()
    assert audit and audit[0] == "authorize_unknown_retry" and audit[1] == "READY"


def _retry_fingerprint():
    import hashlib
    import json

    payload = {
        "plan": "plan-1",
        "row": "row-1",
        "action": "authorize_unknown_retry",
        "version": 4,
        "confirm": True,
        "acknowledge_unknown": True,
        "reason": "我确认只重新准备该单行",
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@pytest.mark.parametrize(
    "gateway,reason",
    [
        (Gateway(joined=True), "already joined must reconcile"),
        (Gateway(price=9900), "changed price must reject"),
        (Gateway(broken=True), "read failure must reject"),
        (Gateway(activity_status="sync_requested"), "pending synchronization must reject"),
        (Gateway(activity_status="restore_requested"), "pending restoration must reject"),
        (Gateway(activity_status="eligible"), "eligible is not an explicit candidate"),
        (Gateway(activity_status="pending_start"), "pending_start is not an explicit candidate"),
        (Gateway(max_price=8500), "changed price qualification must reject"),
        (Gateway(activities_complete=False), "incomplete candidate query must reject"),
    ],
)
def test_non_candidate_states_do_not_retry(gateway, reason, tmp_path):
    _, store, gate, unknown = prepare_unknown(tmp_path)
    svc = service(store, gate, gateway)
    if gateway.joined:
        resolved = retry(svc, unknown)
        assert resolved["rows"][0]["state"] == "SUCCEEDED"
    else:
        with pytest.raises(InvalidStateError):
            retry(svc, unknown)
        assert store.get_plan("plan-1")["rows"][0]["state"] == "UNKNOWN"
    assert gateway.writes == [], reason


def test_rejects_wrong_identity_channel_and_pending_peer_row(tmp_path):
    _, store, gate, unknown = prepare_unknown(
        tmp_path,
        other_row={
            "row_id": "row-2",
            "item_id": "MLC200",
            "state": "READY",
            "parameters": {},
            "promotion": {},
            "fingerprint": "d" * 64,
        },
    )
    # The peer READY row must prevent authorization before it can be processed.
    svc = service(store, gate, Gateway())
    with pytest.raises(InvalidStateError, match="other plan rows"):
        retry(svc, unknown)

    web_admin = ExecutionContext("admin", Source.WEB, frozenset({Capability.ADMIN}))
    with pytest.raises(PermissionDeniedError):
        svc.authorize_unknown_retry(
            web_admin,
            "plan-1",
            "row-1",
            unknown["version"],
            "web-retry",
            confirm=True,
            acknowledge_unknown=True,
            reason="明确重试",
        )
    with pytest.raises(InvalidArgumentError, match="explicit confirmation"):
        svc.authorize_unknown_retry(
            ADMIN_CLI,
            "plan-1",
            "row-1",
            unknown["version"],
            "no-confirmation",
            reason="明确授权",
        )
    with pytest.raises(InvalidArgumentError, match="reason must not exceed"):
        svc.authorize_unknown_retry(
            ADMIN_CLI,
            "plan-1",
            "row-1",
            unknown["version"],
            "long-reason",
            confirm=True,
            acknowledge_unknown=True,
            reason="x" * 501,
        )


def test_rejects_recent_unknown_stale_cas_and_another_plans_lock(tmp_path):
    _, store, gate, recent = prepare_unknown(tmp_path, claim_minutes=5)
    svc = service(store, gate, Gateway())
    with pytest.raises(InvalidStateError, match="ten minutes"):
        retry(svc, recent)

    _, store, gate, unknown = prepare_unknown(tmp_path / "cas")
    svc = service(store, gate, Gateway())
    with pytest.raises(ConflictError, match="version"):
        svc.authorize_unknown_retry(
            ADMIN_CLI,
            "plan-1",
            "row-1",
            unknown["version"] - 1,
            "cas-retry",
            confirm=True,
            acknowledge_unknown=True,
            reason="明确授权",
        )
    assert store.get_plan("plan-1")["rows"][0]["state"] == "UNKNOWN"

    _, store, gate, unknown = prepare_unknown(tmp_path / "lock")
    other = make_plan()
    other["plan_id"] = "other-plan"
    store.save_plan(
        ADMIN_CLI,
        other,
        actor="admin",
        idempotency_key="other-preview",
        fingerprint="e" * 64,
        write_gate=gate,
    )
    conn = store._database.connect()
    with store._database.transaction(conn):
        conn.execute(
            "UPDATE promotions_item_locks SET plan_id='other-plan',row_id='other-row' WHERE account_key='acct-1' AND item_id='MLC100'"
        )
    conn.close()
    with pytest.raises(ConflictError, match="owns its item lock"):
        retry(service(store, gate, Gateway()), unknown)
    conn = store._database.connect()
    owner = conn.execute(
        "SELECT plan_id,row_id FROM promotions_item_locks WHERE account_key='acct-1' AND item_id='MLC100'"
    ).fetchone()
    conn.close()
    assert tuple(owner) == ("other-plan", "other-row")


def test_idempotency_key_namespace_does_not_collide_with_confirm(tmp_path):
    _, store, gate, unknown = prepare_unknown(tmp_path)
    svc = service(store, gate, Gateway())
    ready = retry(svc, unknown, key="shared-key")
    # The established confirmation operation has its own unprefixed key space.
    conn = store._database.connect()
    row = conn.execute(
        "SELECT operation,idempotency_key FROM promotions_idempotency WHERE actor='admin' ORDER BY idempotency_key"
    ).fetchall()
    conn.close()
    keys = {(item[0], item[1]) for item in row}
    assert ("confirm", "unknown-retry:shared-key") in keys
    assert ready["rows"][0]["state"] == "READY"


def test_expired_retry_confirmation_is_staled_before_platform_write(tmp_path):
    _, store, gate, unknown = prepare_unknown(tmp_path)
    gateway = Gateway()
    ready = retry(service(store, gate, gateway), unknown)
    expired_time = datetime.fromisoformat(ready["expires_at"]) + timedelta(seconds=1)
    expired = service(store, gate, gateway, clock=lambda: expired_time).execute_next(
        ADMIN_CLI, "plan-1"
    )
    assert expired["rows"][0]["state"] == "STALE"
    assert gateway.writes == []
    conn = store._database.connect()
    lock_count = conn.execute(
        "SELECT count(*) FROM promotions_item_locks WHERE plan_id='plan-1' AND row_id='row-1'"
    ).fetchone()[0]
    conn.close()
    assert lock_count == 0


def test_successful_retry_is_idempotent_after_execution(tmp_path):
    _, store, gate, unknown = prepare_unknown(tmp_path)
    gateway = Gateway()
    svc = service(store, gate, gateway)
    ready = retry(svc, unknown)
    succeeded = svc.execute_next(ADMIN_CLI, "plan-1")
    assert succeeded["rows"][0]["state"] == "SUCCEEDED"
    assert len(gateway.writes) == 1
    replay = retry(svc, unknown)
    assert replay["rows"][0]["state"] == "SUCCEEDED"
    assert replay["version"] == succeeded["version"]
    assert len(gateway.writes) == 1


def test_real_application_preview_confirm_execute_produces_retryable_unknown(tmp_path):
    db = SQLiteDatabase(tmp_path / "integrated.sqlite")
    db.migrate()
    SQLiteChannelAccountRepository(db).create(
        Accounts().account
    )
    store, gate, gateway = SQLitePromotionsRepository(db), Gate(), Gateway()
    gateway.join_after_write = False
    first_service = service(store, gate, gateway, clock=lambda: NOW - timedelta(minutes=30))
    plan = first_service.preview(
        ADMIN_CLI,
        "acct-1",
        promotion_id="",
        promotion_type="PRICE_DISCOUNT",
        action="join",
        rows=[
            {
                "item_id": "MLC100",
                "parameters": {
                    "deal_price": 9000,
                    "start_date": "2026-10-12",
                    "finish_date": "2026-10-14",
                },
            }
        ],
        idempotency_key="preview-integrated",
    )
    confirmed = first_service.confirm(
        ADMIN_CLI,
        plan["plan_id"],
        expected_version=plan["version"],
        idempotency_key="confirm-integrated",
        confirm=True,
    )
    unknown = first_service.execute_next(ADMIN_CLI, confirmed["plan_id"])
    assert unknown["rows"][0]["state"] == "UNKNOWN"
    assert unknown["rows"][0]["observed"]["activity"]["status"] == "candidate"
    assert unknown["rows"][0]["promotion"]["status"] == "candidate"

    recovery_service = service(store, gate, gateway, clock=lambda: NOW)
    ready = recovery_service.authorize_unknown_retry(
        ADMIN_CLI,
        unknown["plan_id"],
        unknown["rows"][0]["row_id"],
        unknown["version"],
        "retry-integrated",
        confirm=True,
        acknowledge_unknown=True,
        reason="用户明确授权再次尝试",
    )
    assert ready["rows"][0]["promotion"]["status"] == "candidate"
    gateway.join_after_write = True
    result = recovery_service.execute_next(ADMIN_CLI, ready["plan_id"])
    assert result["rows"][0]["state"] == "SUCCEEDED"
    assert len(gateway.writes) == 2


def test_second_unknown_keeps_same_key_replay_and_rejects_new_authorization(tmp_path):
    _, store, gate, unknown = prepare_unknown(tmp_path)
    gateway = Gateway()
    # This writer leaves the remote item as a candidate, so verification remains UNKNOWN.
    gateway.write = lambda *args: gateway.writes.append(args) or {"http_status": 200}
    svc = service(store, gate, gateway)
    retry(svc, unknown)
    still_unknown = svc.execute_next(ADMIN_CLI, "plan-1")
    assert still_unknown["rows"][0]["state"] == "UNKNOWN"
    assert len(gateway.writes) == 1
    replay = retry(svc, unknown)
    assert replay["rows"][0]["state"] == "UNKNOWN"
    assert len(gateway.writes) == 1
    later = service(store, gate, gateway, clock=lambda: NOW + timedelta(minutes=11))
    with pytest.raises(InvalidStateError, match="retry limit"):
        later.authorize_unknown_retry(
            ADMIN_CLI,
            "plan-1",
            "row-1",
            still_unknown["version"],
            "second-authorized-attempt",
            confirm=True,
            acknowledge_unknown=True,
            reason="再次授权",
        )
    assert store.get_plan("plan-1")["rows"][0]["state"] == "UNKNOWN"


def test_editor_transaction_gate_and_execution_guard_preserve_unknown(tmp_path):
    _, store, gate, unknown = prepare_unknown(tmp_path)
    editor = ExecutionContext(
        "editor", Source.CLI, frozenset({Capability.READ, Capability.PRODUCT_WRITE})
    )
    svc = service(store, gate, Gateway(), allow_grant=True)
    with pytest.raises(PermissionDeniedError):
        svc.authorize_unknown_retry(
            editor,
            "plan-1",
            "row-1",
            unknown["version"],
            "editor-retry",
            confirm=True,
            acknowledge_unknown=True,
            reason="editor cannot authorize",
        )

    class RejectingGate(Gate):
        def require_write_allowed_in_transaction(self, context, action, conn):
            raise PermissionDeniedError("maintenance gate is closed")

    rejecting = RejectingGate()
    with pytest.raises(PermissionDeniedError, match="maintenance gate"):
        retry(service(store, rejecting, Gateway()), unknown, key="closed-gate")
    current = store.get_plan("plan-1")
    assert current["rows"][0]["state"] == "UNKNOWN"
    conn = store._database.connect()
    lock = conn.execute(
        "SELECT plan_id,row_id,state FROM promotions_item_locks WHERE account_key='acct-1' AND item_id='MLC100'"
    ).fetchone()
    idem = conn.execute(
        "SELECT count(*) FROM promotions_idempotency WHERE actor='admin' AND idempotency_key='unknown-retry:closed-gate'"
    ).fetchone()[0]
    conn.close()
    assert tuple(lock) == ("plan-1", "row-1", "UNKNOWN")
    assert idem == 0

    with store.execution_guard("plan-1"):
        with pytest.raises(ConflictError):
            retry(svc, unknown, key="guarded-retry")
    assert store.get_plan("plan-1")["rows"][0]["state"] == "UNKNOWN"
