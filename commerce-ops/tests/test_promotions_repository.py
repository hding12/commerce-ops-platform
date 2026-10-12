from datetime import datetime, timezone
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError
from commerce_ops.infrastructure.sqlite.channel_repository import (
    SQLiteChannelAccountRepository,
)
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.promotions_repository import (
    SQLitePromotionsRepository,
)


class Gate:
    def __init__(self):
        self.actions = []

    def require_write_allowed_in_transaction(self, ctx, action, conn):
        self.actions.append(action)


def setup_db(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = SQLiteDatabase(tmp_path / "promotions.sqlite")
    db.migrate()
    SQLiteChannelAccountRepository(db).create(
        ChannelAccount(
            Channel.MERCADO_LIBRE,
            "acct-1",
            "Synthetic",
            "fake-ref",
            config_profile={"listing_type_id": "gold_special"},
        )
    )
    return db


def make_plan(plan_id="plan-1", item="MLC100"):
    return {
        "plan_id": plan_id,
        "account_key": "acct-1",
        "promotion_id": "P-1",
        "promotion_type": "DEAL",
        "action": "join",
        "version": 1,
        "state": "READY",
        "created_at": "2026-10-12T12:00:00+00:00",
        "expires_at": "2026-10-12T12:10:00+00:00",
        "can_execute": False,
        "rows": [
            {
                "row_id": "row-1",
                "item_id": item,
                "state": "READY",
                "parameters": {"deal_price": 9000},
                "fingerprint": "a" * 64,
            }
        ],
    }


def test_idempotent_preview_and_claim_lock_until_explicit_success(tmp_path):
    db = setup_db(tmp_path)
    repo = SQLitePromotionsRepository(db)
    gate = Gate()
    editor = ExecutionContext(
        "editor", Source.WEB, frozenset({Capability.READ, Capability.PRODUCT_WRITE})
    )
    admin = ExecutionContext("admin", Source.WEB, frozenset({Capability.ADMIN}))
    plan = make_plan()
    repo.save_plan(
        editor,
        plan,
        actor="editor",
        idempotency_key="idem-1",
        fingerprint="b" * 64,
        write_gate=gate,
    )
    replay = make_plan("other-id")
    assert (
        repo.save_plan(
            editor,
            replay,
            actor="editor",
            idempotency_key="idem-1",
            fingerprint="b" * 64,
            write_gate=gate,
        )["plan_id"]
        == "plan-1"
    )
    confirmed = repo.confirm_plan(
        admin,
        "plan-1",
        expected_version=1,
        idempotency_key="confirm-1",
        fingerprint="c" * 64,
        now="2026-10-12T12:01:00+00:00",
        write_gate=gate,
    )
    assert confirmed["state"] == "SENDING"
    claim = repo.claim_next(
        admin, "plan-1", now="2026-10-12T12:01:01+00:00", write_gate=gate
    )
    assert claim["row"]["state"] == "SENDING"
    result = repo.finish_row(
        admin,
        "plan-1",
        "row-1",
        state="SUCCEEDED",
        reason=None,
        observed={"ok": True},
        now="2026-10-12T12:01:02+00:00",
        release_lock=True,
        write_gate=gate,
    )
    assert result["rows"][0]["state"] == "SUCCEEDED"
    assert "promotions.preview" in gate.actions and "promotions.result" in gate.actions


def test_execution_guard_releases_after_exception(tmp_path):
    repo = SQLitePromotionsRepository(setup_db(tmp_path))

    with pytest.raises(RuntimeError):
        with repo.execution_guard("plan-guard"):
            raise RuntimeError("synthetic failure")

    with repo.execution_guard("plan-guard"):
        pass


def test_execution_guard_is_exclusive_across_processes(tmp_path):
    db = setup_db(tmp_path)
    repo = SQLitePromotionsRepository(db)
    script = """
import sys
from commerce_ops.application.contracts.errors import ConflictError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.promotions_repository import SQLitePromotionsRepository

repo = SQLitePromotionsRepository(SQLiteDatabase(sys.argv[1]))
try:
    with repo.execution_guard(sys.argv[2]):
        print('acquired')
except ConflictError as exc:
    print(exc.details['reason'])
"""

    with repo.execution_guard("plan-cross-process"):
        result = subprocess.run(
            [sys.executable, "-c", script, db.path, "plan-cross-process"],
            capture_output=True,
            text=True,
            check=False,
        )

    assert result.returncode == 0
    assert result.stdout.strip() == "execution_in_progress"


def test_idempotency_conflict_and_cas(tmp_path):
    db = setup_db(tmp_path)
    repo = SQLitePromotionsRepository(db)
    gate = Gate()
    ctx = ExecutionContext("admin", Source.CLI, frozenset({Capability.ADMIN}))
    plan = make_plan()
    repo.save_plan(
        ctx,
        plan,
        actor="admin",
        idempotency_key="same",
        fingerprint="d" * 64,
        write_gate=gate,
    )
    with pytest.raises(ConflictError):
        repo.save_plan(
            ctx,
            make_plan("plan-2"),
            actor="admin",
            idempotency_key="same",
            fingerprint="e" * 64,
            write_gate=gate,
        )
    with pytest.raises(ConflictError):
        repo.confirm_plan(
            ctx,
            "plan-1",
            expected_version=2,
            idempotency_key="confirm",
            fingerprint="f" * 64,
            now="2026-10-12T12:02:00+00:00",
            write_gate=gate,
        )


from concurrent.futures import ThreadPoolExecutor


def test_simultaneous_claims_and_cross_plan_item_lock(tmp_path):
    db = setup_db(tmp_path)
    repo = SQLitePromotionsRepository(db)
    gate = Gate()
    admin = ExecutionContext("admin", Source.WEB, frozenset({Capability.ADMIN}))
    repo.save_plan(
        admin,
        make_plan(),
        actor="admin",
        idempotency_key="one",
        fingerprint="1" * 64,
        write_gate=gate,
    )
    repo.confirm_plan(
        admin,
        "plan-1",
        expected_version=1,
        idempotency_key="confirm-one",
        fingerprint="2" * 64,
        now="2026-10-12T12:01:00+00:00",
        write_gate=gate,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = list(
            pool.map(
                lambda _: repo.claim_next(
                    admin, "plan-1", now="2026-10-12T12:01:01+00:00", write_gate=gate
                ),
                range(2),
            )
        )
    assert sum(value is not None for value in claimed) == 1
    second = make_plan("plan-2")
    repo.save_plan(
        admin,
        second,
        actor="admin",
        idempotency_key="two",
        fingerprint="3" * 64,
        write_gate=gate,
    )
    repo.confirm_plan(
        admin,
        "plan-2",
        expected_version=1,
        idempotency_key="confirm-two",
        fingerprint="4" * 64,
        now="2026-10-12T12:02:00+00:00",
        write_gate=gate,
    )
    assert (
        repo.claim_next(
            admin, "plan-2", now="2026-10-12T12:02:01+00:00", write_gate=gate
        )
        is None
    )
    blocked = repo.get_plan("plan-2")
    assert blocked["rows"][0]["state"] == "BLOCKED"
    assert blocked["state"] == "BLOCKED"


from commerce_ops.application.contracts.errors import InvalidStateError
from commerce_ops.application.promotions.service import PromotionsService
from commerce_ops.application.contracts.errors import PermissionDeniedError


class RuntimeGate(Gate):
    def __init__(self):
        super().__init__()
        self.closed = False

    def require_write_allowed(self, ctx, action):
        if self.closed:
            raise PermissionDeniedError(
                "maintenance gate is closed",
                details={"reason": "maintenance_read_only"},
            )

    def require_write_allowed_in_transaction(self, ctx, action, conn):
        super().require_write_allowed_in_transaction(ctx, action, conn)
        self.require_write_allowed(ctx, action)


class RuntimeAccounts:
    def __init__(self):
        self.account = ChannelAccount(
            Channel.MERCADO_LIBRE,
            "acct-1",
            "Synthetic",
            "fake-ref",
            config_profile={"listing_type_id": "gold_special"},
        )

    def list_accounts(self):
        return [self.account]

    def get_account(self, key):
        return self.account if key == "acct-1" else None


class RuntimeGrants:
    def can_access(self, actor, key):
        return False


class RuntimeGateway:
    def __init__(self, mode="applied-timeout"):
        self.mode = mode
        self.write_calls = 0
        self.price = 10000
        self.activity = {
            "id": "P-1",
            "type": "DEAL",
            "status": "candidate",
            "original_price": 10000,
            "price": 0,
            "min_discounted_price": 2000,
            "max_discounted_price": 9500,
        }

    def catalog(self, *args, **kwargs):
        return {"items": [], "complete": True}

    def inspect(self, account, item_id):
        return {
            "item_id": item_id,
            "seller_id": "acct-1",
            "site_id": "MLC",
            "status": "active",
            "original_price": 10000,
            "current_price": self.price,
            "available_quantity": 20,
            "activities_complete": True,
            "activities": [dict(self.activity)],
        }

    def write(self, account, item_id, action, promotion, parameters):
        self.write_calls += 1
        if self.mode == "applied-timeout":
            self.activity.update(
                status="started",
                price=parameters["deal_price"],
                top_deal_price=parameters.get("top_deal_price"),
            )
            raise TimeoutError("socket timeout")
        if self.mode == "no-effect-timeout":
            raise TimeoutError("socket timeout")
        if self.mode == "4xx":
            return {"http_status": 422, "known_no_effect": True}
        if self.mode == "5xx":
            return {"http_status": 503}
        return {"http_status": 200}


def runtime_service(tmp_path, gateway, gate=None):
    db = setup_db(tmp_path)
    repo = SQLitePromotionsRepository(db)
    gate = gate or RuntimeGate()
    clock = lambda: datetime(2026, 10, 12, 12, tzinfo=timezone.utc)
    svc = PromotionsService(
        RuntimeAccounts(), RuntimeGrants(), gateway, repo, gate, clock=clock
    )
    admin = ExecutionContext("admin", Source.WEB, frozenset(Capability))
    return svc, repo, gate, admin


def create_plan(svc, admin, plan_key="preview-1", item="MLC100"):
    plan = svc.preview(
        admin,
        "acct-1",
        promotion_id="P-1",
        promotion_type="DEAL",
        action="join",
        rows=[
            {
                "item_id": item,
                "parameters": {"deal_price": 9000, "top_deal_price": 8500},
            }
        ],
        idempotency_key=plan_key,
    )
    return svc.confirm(
        admin,
        plan["plan_id"],
        expected_version=plan["version"],
        idempotency_key="confirm-" + plan_key,
        confirm=True,
    )


def test_timeout_applied_is_reconciled_without_retry(tmp_path):
    gateway = RuntimeGateway("applied-timeout")
    svc, repo, _, admin = runtime_service(tmp_path, gateway)
    plan = create_plan(svc, admin)
    unknown = svc.execute_next(admin, plan["plan_id"])
    assert unknown["rows"][0]["state"] == "UNKNOWN"
    final = svc.reconcile(admin, plan["plan_id"])
    assert final["rows"][0]["state"] == "SUCCEEDED"
    assert gateway.write_calls == 1


def test_timeout_without_effect_keeps_lock_and_4xx_releases(tmp_path):
    gateway = RuntimeGateway("no-effect-timeout")
    svc, repo, _, admin = runtime_service(tmp_path, gateway)
    plan = create_plan(svc, admin)
    unknown = svc.execute_next(admin, plan["plan_id"])
    assert unknown["rows"][0]["state"] == "UNKNOWN"
    other = create_plan(svc, admin, "preview-2", "MLC100")
    assert svc.execute_next(admin, other["plan_id"])["rows"][0]["state"] == "BLOCKED"
    assert gateway.write_calls == 1
    # A definitive 4xx rejection is recorded as FAILED and releases its item lock.
    rejected_gateway = RuntimeGateway("4xx")
    rejected, _, _, admin2 = runtime_service(tmp_path / "second", rejected_gateway)
    rejected_plan = create_plan(rejected, admin2, "preview-3")
    assert (
        rejected.execute_next(admin2, rejected_plan["plan_id"])["rows"][0]["state"]
        == "FAILED"
    )


def test_price_change_and_closed_gate_prevent_network_write(tmp_path):
    gateway = RuntimeGateway("success")
    svc, repo, gate, admin = runtime_service(tmp_path, gateway)
    plan = create_plan(svc, admin)
    gateway.price = 9500
    stale = svc.execute_next(admin, plan["plan_id"])
    assert stale["rows"][0]["state"] == "STALE" and gateway.write_calls == 0
    other_gateway = RuntimeGateway("success")
    other, _, closed, admin2 = runtime_service(
        tmp_path / "closed", other_gateway, RuntimeGate()
    )
    other_plan = create_plan(other, admin2, "preview-closed")
    closed.closed = True
    with pytest.raises(PermissionDeniedError):
        other.execute_next(admin2, other_plan["plan_id"])
    assert other_gateway.write_calls == 0


def test_timeout_window_expiry_before_write_makes_row_stale(tmp_path):
    gateway = RuntimeGateway("success")
    gateway.activity = {
        "type": "LIGHTNING",
        "status": "candidate",
        "original_price": 10000,
        "min_discounted_price": 5000,
        "max_discounted_price": 9000,
        "stock": {"min": 1, "max": 15},
        "start_date": "2026-10-12T13:00:00+00:00",
    }
    svc, _, _, admin = runtime_service(tmp_path, gateway)
    now = [datetime(2026, 10, 12, 12, tzinfo=timezone.utc)]
    svc._clock = lambda: now[0]
    plan = svc.preview(
        admin,
        "acct-1",
        promotion_id=None,
        promotion_type="LIGHTNING",
        action="join",
        rows=[{"item_id": "MLC100", "parameters": {"deal_price": 8000, "stock": 10}}],
        idempotency_key="lightning-window",
    )
    plan = svc.confirm(
        admin,
        plan["plan_id"],
        expected_version=1,
        idempotency_key="lightning-confirm",
        confirm=True,
    )
    now[0] = datetime(2026, 10, 12, 13, 1, tzinfo=timezone.utc)
    result = svc.execute_next(admin, plan["plan_id"])
    assert result["rows"][0]["state"] == "STALE"
    assert gateway.write_calls == 0


def test_active_write_excludes_reconcile_until_worker_finishes(tmp_path):
    class BlockingGateway(RuntimeGateway):
        def __init__(self):
            super().__init__("success")
            self.write_started = Event()
            self.finish_write = Event()
            self.inspect_calls = 0

        def inspect(self, account, item_id):
            self.inspect_calls += 1
            return super().inspect(account, item_id)

        def write(self, account, item_id, action, promotion, parameters):
            self.write_calls += 1
            self.write_started.set()
            if not self.finish_write.wait(timeout=5):
                raise TimeoutError("test write wait timed out")
            self.activity.update(
                status="started", price=parameters["deal_price"],
                top_deal_price=parameters.get("top_deal_price"),
            )
            return {"http_status": 200}

    gateway = BlockingGateway()
    svc, repo, _, admin = runtime_service(tmp_path, gateway)
    plan = create_plan(svc, admin)

    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(svc.execute_next, admin, plan["plan_id"])
        assert gateway.write_started.wait(timeout=3)
        inspections_before_reconcile = gateway.inspect_calls

        with pytest.raises(ConflictError) as error:
            svc.reconcile(admin, plan["plan_id"])

        assert error.value.details["reason"] == "execution_in_progress"
        assert gateway.inspect_calls == inspections_before_reconcile
        conn = repo._database.connect()
        try:
            lock = conn.execute(
                "SELECT state FROM promotions_item_locks WHERE plan_id=?",
                (plan["plan_id"],),
            ).fetchone()
        finally:
            conn.close()
        assert lock is not None and lock["state"] == "SENDING"

        gateway.finish_write.set()
        completed = running.result(timeout=5)

    assert completed["rows"][0]["state"] == "SUCCEEDED"


@pytest.mark.parametrize(
    "mode,expected", [("4xx", "FAILED"), ("408", "UNKNOWN"), ("5xx", "UNKNOWN")]
)
def test_explicit_rejection_releases_but_timeout_and_server_error_keep_unknown(
    mode, expected, tmp_path
):
    gateway = RuntimeGateway(
        "4xx" if mode == "4xx" else ("timeout-408" if mode == "408" else "5xx")
    )
    if mode == "408":

        def write(*args):
            gateway.write_calls += 1
            return {"http_status": 408}

        gateway.write = write
    svc, _, _, admin = runtime_service(tmp_path / mode, gateway)
    plan = create_plan(svc, admin, "preview-" + mode)
    result = svc.execute_next(admin, plan["plan_id"])
    assert result["rows"][0]["state"] == expected
    assert gateway.write_calls == 1


def test_editor_plan_can_be_confirmed_by_admin(tmp_path):
    db = setup_db(tmp_path)
    repo = SQLitePromotionsRepository(db)
    gate = RuntimeGate()
    gateway = RuntimeGateway("success")

    class Grants:
        def can_access(self, actor, key):
            return actor == "editor" and key == "acct-1"

    svc = PromotionsService(
        RuntimeAccounts(),
        Grants(),
        gateway,
        repo,
        gate,
        clock=lambda: datetime(2026, 10, 12, 12, tzinfo=timezone.utc),
    )
    editor = ExecutionContext(
        "editor",
        Source.WEB,
        frozenset(
            {Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE}
        ),
    )
    admin = ExecutionContext("admin", Source.WEB, frozenset(Capability))
    plan = svc.preview(
        editor,
        "acct-1",
        promotion_id="P-1",
        promotion_type="DEAL",
        action="join",
        rows=[{"item_id": "MLC100", "parameters": {"deal_price": 9000}}],
        idempotency_key="editor-preview",
    )
    assert plan["can_execute"] is False
    shown = svc.get_plan(admin, plan["plan_id"])
    assert shown["can_execute"] is True
    confirmed = svc.confirm(
        admin,
        plan["plan_id"],
        expected_version=1,
        idempotency_key="admin-confirm",
        confirm=True,
    )
    assert confirmed["state"] == "SENDING" and confirmed["can_execute"] is True


def test_failed_row_does_not_stop_remaining_confirmed_rows(tmp_path):
    class BatchGateway(RuntimeGateway):
        def write(self, account, item_id, action, promotion, parameters):
            self.write_calls += 1
            if item_id == "MLC100":
                return {"http_status": 422, "known_no_effect": True}
            self.activity.update(status="started", price=parameters["deal_price"])
            return {"http_status": 200}

    gateway = BatchGateway()
    svc, _, _, admin = runtime_service(tmp_path, gateway)
    plan = svc.preview(
        admin,
        "acct-1",
        promotion_id="P-1",
        promotion_type="DEAL",
        action="join",
        rows=[
            {"item_id": "MLC100", "parameters": {"deal_price": 9000}},
            {"item_id": "MLC200", "parameters": {"deal_price": 9000}},
        ],
        idempotency_key="partial-preview",
    )
    plan = svc.confirm(
        admin,
        plan["plan_id"],
        expected_version=1,
        idempotency_key="partial-confirm",
        confirm=True,
    )
    first = svc.execute_next(admin, plan["plan_id"])
    assert (
        first["rows"][0]["state"] == "FAILED" and first["rows"][1]["state"] == "READY"
    )
    second = svc.execute_next(admin, plan["plan_id"])
    assert second["rows"][1]["state"] == "SUCCEEDED"
    assert gateway.write_calls == 2
