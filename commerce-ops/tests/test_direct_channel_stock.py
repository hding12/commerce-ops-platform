from datetime import datetime, timezone
import json

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConfigurationError, ConflictError, InvalidArgumentError, PermissionDeniedError
from commerce_ops.application.inventory.direct_stock import DirectChannelStockService
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.direct_stock_repository import SQLiteDirectChannelStockRepository


class Gate:
    def require_write_allowed(self, ctx, action):
        assert action == "channel.write"

    def require_write_allowed_in_transaction(self, ctx, action, conn):
        assert action == "channel.write"


class Accounts:
    def __init__(self):
        self.account = ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic", "fake-ref", ChannelAccountStatus.ENABLED)

    def get_account(self, ctx, key):
        return self.account if key == "acct-1" else None

    def list_accounts(self, ctx):
        return (self.account,)


class Gateway:
    def __init__(self):
        self.quantities = {("MLC1", "1"): 8, ("MLC2", None): 2}
        self.writes = []
        self.unknown = False

    def read(self, account, item_id, variation_id):
        key = (item_id, variation_id)
        return {"item_id": item_id, "variation_id": variation_id, "quantity": self.quantities[key], "can_write": True, "reason": None, "observed_at": "2026-10-12T12:00:00+00:00", "fingerprint": f"fp-{self.quantities[key]}", "stock_identity": f"seller/site/{item_id}/{variation_id}", "listing_status": "active", "title": "Synthetic", "thumbnail": None, "family_id": None}

    def write(self, account, item_id, variation_id, quantity, expected_fingerprint):
        self.writes.append((item_id, variation_id, quantity, expected_fingerprint))
        if self.unknown:
            return {"status": "unknown", "reason": "timeout"}
        self.quantities[(item_id, variation_id)] = quantity
        return {"status": "accepted"}


def setup(tmp_path):
    db = SQLiteDatabase(tmp_path / "direct-stock.sqlite")
    db.migrate()
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.MERCADO_LIBRE, "acct-1", "Synthetic", "fake-ref"))
    gateway = Gateway()
    service = DirectChannelStockService(Accounts(), gateway, SQLiteDirectChannelStockRepository(db), Gate(), clock=lambda: datetime(2026, 10, 12, 12, tzinfo=timezone.utc))
    return service, gateway, service._store


def context(actor, capabilities, idem=None):
    return ExecutionContext(actor, Source.WEB, frozenset(capabilities), idempotency_key=idem)


def test_preview_confirm_rechecks_and_writes_only_channel_quantity(tmp_path):
    service, gateway, _ = setup(tmp_path)
    editor = context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-1")
    plan = service.preview(editor, "acct-1", [{"item_id": "MLC1", "variation_id": "1", "quantity": 3, "expected_quantity": 8}], "counted channel stock")
    assert plan["rows"][0]["status"] == "READY"
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-1")
    result = service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])
    assert result["status"] == "SUCCEEDED"
    assert gateway.quantities[("MLC1", "1")] == 3
    assert len(gateway.writes) == 1
    replay = service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])
    assert replay["status"] == "SUCCEEDED"
    assert len(gateway.writes) == 1
    conn = service._store._database.connect()
    try:
        events = conn.execute("SELECT action,details_json FROM direct_stock_audit ORDER BY audit_id").fetchall()
    finally:
        conn.close()
    preview_row = next(json.loads(row[1]) for row in events if row[0] == "preview_row")
    result_event = next(json.loads(row[1]) for row in events if row[0] == "result")
    assert preview_row["item_id"] == "MLC1" and preview_row["variation_id"] == "1"
    assert preview_row["before_quantity"] == 8 and preview_row["target_quantity"] == 3
    assert preview_row["stock_identity"]
    assert result_event["observed_quantity"] == 3 and result_event["observed_at"]
    other = service.preview(context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-other"), "acct-1", [{"item_id": "MLC2", "quantity": 1, "expected_quantity": 2}], "counted")
    with pytest.raises(ConflictError):
        service.confirm(publisher, "acct-1", other["plan_id"], other["version"])


def test_preflight_change_makes_stale_and_duplicate_remote_identity_rejected(tmp_path):
    service, gateway, _ = setup(tmp_path)
    editor = context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-2")
    plan = service.preview(editor, "acct-1", [{"item_id": "MLC1", "variation_id": "1", "quantity": 4, "expected_quantity": 8}], "counted")
    gateway.quantities[("MLC1", "1")] = 9
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-2")
    result = service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])
    assert result["rows"][0]["status"] == "STALE"
    assert gateway.writes == []

    gateway.read = lambda account, item, variation: {"item_id": item, "variation_id": variation, "quantity": 1, "can_write": True, "fingerprint": "fp", "stock_identity": "same-identity", "listing_status": "active"}
    with pytest.raises(InvalidArgumentError, match="duplicate"):
        service.read(context("viewer", {Capability.READ}), "acct-1", [{"item_id": "MLC1"}, {"item_id": "MLC2"}])


def test_bool_quantity_and_editor_confirmation_are_rejected(tmp_path):
    service, _, _ = setup(tmp_path)
    editor = context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-3")
    with pytest.raises(InvalidArgumentError):
        service.preview(editor, "acct-1", [{"item_id": "MLC1", "variation_id": "1", "quantity": True, "expected_quantity": 8}], "counted")
    plan = service.preview(context("editor2", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-4"), "acct-1", [{"item_id": "MLC1", "variation_id": "1", "quantity": 4, "expected_quantity": 8}], "counted")
    with pytest.raises(PermissionDeniedError):
        service.confirm(editor, "acct-1", plan["plan_id"], plan["version"])


def test_unknown_result_is_never_retried_and_reconcile_only_reads(tmp_path):
    service, gateway, _ = setup(tmp_path)
    gateway.unknown = True
    plan = service.preview(context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-5"), "acct-1", [{"item_id": "MLC1", "variation_id": "1", "quantity": 7, "expected_quantity": 8}], "counted")
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-5")
    result = service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])
    assert result["rows"][0]["status"] == "UNKNOWN"
    assert len(gateway.writes) == 1
    service.reconcile(publisher, "acct-1", plan["plan_id"])
    assert len(gateway.writes) == 1


def test_preview_idempotency_and_plan_cas(tmp_path):
    service, _, _ = setup(tmp_path)
    editor = context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "same-key")
    args = [{"item_id": "MLC1", "variation_id": "1", "quantity": 4, "expected_quantity": 8}]
    first = service.preview(editor, "acct-1", args, "counted")
    replay = service.preview(editor, "acct-1", args, "counted")
    assert replay["plan_id"] == first["plan_id"]
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-cas")
    with pytest.raises(ConflictError):
        service.confirm(publisher, "acct-1", first["plan_id"], first["version"] + 1)


def test_preview_keeps_other_rows_when_one_channel_read_fails(tmp_path):
    service, gateway, _ = setup(tmp_path)
    original_read = gateway.read

    def read(account, item, variation):
        if item == "MLC1":
            raise TimeoutError("synthetic read timeout")
        return original_read(account, item, variation)

    gateway.read = read
    plan = service.preview(context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-partial"), "acct-1", [
        {"item_id": "MLC1", "variation_id": "1", "quantity": 3, "expected_quantity": 8},
        {"item_id": "MLC2", "quantity": 1, "expected_quantity": 2},
    ], "counted")
    assert [row["status"] for row in plan["rows"]] == ["BLOCKED", "READY"]
    assert plan["rows"][0]["reason_code"] == "channel_read_failed"


def test_read_many_preserves_per_target_failures(tmp_path):
    service, gateway, _ = setup(tmp_path)
    calls = []

    def read_many(account, targets):
        calls.append(targets)
        first = gateway.read(account, "MLC1", "1")
        second = gateway.read(account, "MLC2", None)
        second["quantity"] = None
        second["can_write"] = False
        second["reason"] = "full"
        return [first, second]

    gateway.read_many = read_many
    rows = service.read(context("viewer", {Capability.READ}), "acct-1", [{"item_id": "MLC1", "variation_id": "1"}, {"item_id": "MLC2"}])["rows"]
    assert len(calls) == 1
    assert rows[0]["quantity"] == 8
    assert rows[1]["quantity"] is None and rows[1]["reason_code"] == "full"


@pytest.mark.parametrize("read_stage", ["related_items", "up_stock", "stock_check", "authentication", "product"])
def test_read_projects_explicit_safe_channel_metadata(tmp_path, read_stage):
    service, gateway, _ = setup(tmp_path)
    gateway.read = lambda account, item, variation: {
        "item_id": item, "variation_id": variation, "quantity": 8,
        "can_write": False, "reason": "http_error", "read_reason": "http_error",
        "read_stage": read_stage, "http_status": 503,
        "observed_at": "2026-10-12T12:00:00+00:00", "fingerprint": None,
        "stock_identity": None, "listing_status": "active", "title": "Synthetic listing",
        "thumbnail": "https://img.mlstatic.com/item.jpg", "label": "Azul / M",
        "family_id": "FAM_1", "family_name": "Synthetic family", "user_product_id": "MLCU8",
    }

    row = service.read(context("viewer", {Capability.READ}), "acct-1", [{"item_id": "MLC1", "variation_id": "1"}])["rows"][0]
    assert row["quantity"] == 8 and row["can_write"] is False
    assert row["title"] == "Synthetic listing" and row["thumbnail"] == "https://img.mlstatic.com/item.jpg"
    assert row["listing_status"] == "active" and row["label"] == "Azul / M"
    assert row["family_id"] == "FAM_1" and row["family_name"] == "Synthetic family"
    assert row["user_product_id"] == "MLCU8"
    assert row["reason_code"] == "http_error" and row["read_reason"] == "http_error"
    assert row["read_stage"] == read_stage and row["http_status"] == 503


def test_read_drops_invalid_projection_types_and_never_enables_without_fingerprint(tmp_path):
    service, gateway, _ = setup(tmp_path)
    gateway.read = lambda account, item, variation: {
        "item_id": item, "variation_id": variation, "quantity": 8,
        "can_write": True, "reason": None, "observed_at": "2026-10-12T12:00:00+00:00",
        "fingerprint": None, "stock_identity": "seller/site/item/variation", "listing_status": [],
        "title": {"untrusted": "object"}, "thumbnail": "javascript:alert(1)",
        "label": [], "family_id": {}, "family_name": True,
        "user_product_id": "not-an-id", "read_reason": {},
        "read_stage": "internal-detail", "http_status": True,
    }

    row = service.read(context("viewer", {Capability.READ}), "acct-1", [{"item_id": "MLC1", "variation_id": "1"}])["rows"][0]
    assert row["quantity"] == 8 and row["can_write"] is False
    assert row["fingerprint"] is None
    for field in ("listing_status", "title", "thumbnail", "label", "family_id", "family_name", "user_product_id", "read_reason", "read_stage", "http_status"):
        assert row[field] is None


def test_app_rejects_invalid_item_variation_extra_fields_and_overflow(tmp_path):
    service, _, _ = setup(tmp_path)
    editor = context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "bad-values")
    invalid_targets = [
        {"item_id": "MLC-nope", "quantity": 1, "expected_quantity": 0},
        {"item_id": "MLC1", "variation_id": "v1", "quantity": 1, "expected_quantity": 0},
        {"item_id": "MLC1", "quantity": 2_147_483_648, "expected_quantity": 0},
        {"item_id": "MLC1", "quantity": 1, "expected_quantity": 0, "internal_sku": "DO-NOT-ACCEPT"},
    ]
    for target in invalid_targets:
        with pytest.raises(InvalidArgumentError):
            service.preview(editor, "acct-1", [target], "counted")


def test_reconcile_does_not_confirm_target_quantity_for_different_stock_identity(tmp_path):
    service, gateway, _ = setup(tmp_path)
    gateway.unknown = True
    plan = service.preview(context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-identity"), "acct-1", [{"item_id": "MLC1", "variation_id": "1", "quantity": 7, "expected_quantity": 8}], "counted")
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-identity")
    service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])
    gateway.quantities[("MLC1", "1")] = 7
    original_read = gateway.read

    def changed_identity(account, item, variation):
        row = original_read(account, item, variation)
        row["stock_identity"] = "different-stock"
        return row

    gateway.read = changed_identity
    result = service.reconcile(publisher, "acct-1", plan["plan_id"])
    assert result["rows"][0]["status"] == "UNKNOWN"


def test_zero_remote_stock_can_be_previewed_without_local_inventory_dependency(tmp_path):
    service, gateway, _ = setup(tmp_path)
    gateway.quantities[("MLC2", None)] = 0
    plan = service.preview(context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-zero"), "acct-1", [{"item_id": "MLC2", "quantity": 3, "expected_quantity": 0}], "counted")
    assert plan["rows"][0]["status"] == "READY"


def test_remote_increase_needs_no_local_sku_and_maintenance_still_blocks(tmp_path):
    service, gateway, _ = setup(tmp_path)
    editor = context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "increase")
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "increase-confirm")
    plan = service.preview(editor, "acct-1", [{"item_id": "MLC2", "quantity": 100, "expected_quantity": 2}], "店铺补库存")

    class ClosedGate(Gate):
        def require_write_allowed(self, ctx, action):
            raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})

    service._write_gate = ClosedGate()
    with pytest.raises(PermissionDeniedError):
        service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])
    assert gateway.writes == []
    assert service.get(publisher, "acct-1", plan["plan_id"])["status"] == "PREVIEW"
    service._write_gate = Gate()
    assert service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])["status"] == "SUCCEEDED"
    assert gateway.quantities[("MLC2", None)] == 100


def test_execution_guard_rejects_symlinked_lock_directory(tmp_path):
    _, _, repo = setup(tmp_path)
    (tmp_path / "lock-target").mkdir()
    (tmp_path / "direct-stock-locks").symlink_to(tmp_path / "lock-target", target_is_directory=True)
    with pytest.raises(ConfigurationError):
        with repo.execution_guard("plan-symlink"):
            pass


def test_stock_identity_lock_blocks_a_second_plan_and_crash_stays_reconcilable(tmp_path):
    service, gateway, repo = setup(tmp_path)
    editor = {Capability.READ, Capability.PRODUCT_WRITE}
    first = service.preview(context("editor", editor, "preview-lock-a"), "acct-1", [
        {"item_id": "MLC1", "variation_id": "1", "quantity": 7, "expected_quantity": 8},
        {"item_id": "MLC2", "quantity": 1, "expected_quantity": 2},
    ], "counted")
    second = service.preview(context("editor2", editor, "preview-lock-b"), "acct-1", [{"item_id": "MLC1", "variation_id": "1", "quantity": 6, "expected_quantity": 8}], "counted")
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-lock-a")
    # Persist a claimed row without a result to simulate process death after claim.
    repo.confirm_plan(publisher, first["plan_id"], expected_version=first["version"], idempotency_key=publisher.idempotency_key, fingerprint="a" * 64, now="2026-10-12T12:01:00+00:00", write_gate=Gate())
    claim = repo.claim_next(publisher, first["plan_id"], write_gate=Gate())
    assert claim["row"]["status"] == "SENDING"
    assert service.get(context("viewer", {Capability.READ}), "acct-1", first["plan_id"])["rows"][0]["status"] == "SENDING"
    # Different plan cannot claim the same seller stock identity while the first is unresolved.
    publisher2 = context("publisher2", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-lock-b")
    result = service.confirm(publisher2, "acct-1", second["plan_id"], second["version"])
    assert result["rows"][0]["status"] == "BLOCKED"
    assert gateway.writes == []
    # A read-only reconcile of the unresolved old quantity preserves UNKNOWN and the lock.
    recovered = service.reconcile(publisher, "acct-1", first["plan_id"])
    assert recovered["rows"][0]["status"] == "UNKNOWN"
    assert recovered["rows"][1]["status"] == "STALE"
    assert gateway.writes == []


def test_shared_group_one_write_and_all_member_reconciliation(tmp_path):
    service, gateway, _ = setup(tmp_path)
    original = gateway.read
    propagated = [False]
    def read(account, item, variant):
        row = original(account, 'MLC2', None)
        return {**row, 'item_id':item, 'variation_id':variant,
                'stock_identity':'shared-up', 'affected_item_ids':['MLC2','MLC3','MLC4'],
                'closed_item_ids':['MLC4'], 'group_verified': row['quantity']==2 or propagated[0]}
    gateway.read = read
    targets=[{'item_id':item,'quantity':0,'expected_quantity':2} for item in ('MLC2','MLC3')]
    editor=context('editor',{Capability.READ,Capability.PRODUCT_WRITE},'shared-preview')
    plan=service.preview(editor,'acct-1',targets,'synthetic zero')
    assert len(plan['rows'])==1
    publisher=context('publisher',{Capability.READ,Capability.CHANNEL_PUBLISH},'shared-confirm')
    result=service.confirm(publisher,'acct-1',plan['plan_id'],plan['version'])
    assert result['rows'][0]['status']=='UNKNOWN' and len(gateway.writes)==1
    propagated[0]=True
    result=service.reconcile(publisher,'acct-1',plan['plan_id'])
    assert result['rows'][0]['status']=='SUCCEEDED' and len(gateway.writes)==1


def test_group_reconcile_rejects_changed_members_and_closed_status():
    row={'item_id':'MLC1','target_quantity':0,'stock_identity':'up','affected_item_ids':['MLC1','MLC2'],'closed_item_ids':['MLC2']}
    observed={'quantity':0,'stock_identity':'up','group_verified':True,'affected_item_ids':['MLC1','MLC2'],'closed_item_ids':['MLC2']}
    assert DirectChannelStockService._target_verified(row,observed)
    assert not DirectChannelStockService._target_verified(row,{**observed,'closed_item_ids':[]})
    assert not DirectChannelStockService._target_verified(row,{**observed,'affected_item_ids':['MLC1']})


def test_paris_variant_identity_and_zero_replay(tmp_path):
    service, gateway, store = setup(tmp_path)
    gateway.quantities[("MKTEST0001", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")] = 10
    ctx = context("admin", {Capability.READ, Capability.PRODUCT_WRITE, Capability.CHANNEL_PUBLISH})
    from dataclasses import replace
    ctx = replace(ctx, idempotency_key="paris-preview")
    targets = [{"item_id":"MKTEST0001","variation_id":"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee","quantity":0,"expected_quantity":10}]
    plan = service.preview(ctx, "acct-1", targets, "synthetic zero")
    ctx = replace(ctx, idempotency_key="paris-confirm")
    result = service.confirm(ctx,"acct-1",plan["plan_id"],1)
    assert result["status"] == "SUCCEEDED"
    assert result["rows"][0]["observed"]["quantity"] == 0
    assert service.confirm(ctx,"acct-1",plan["plan_id"],1)["status"] == "SUCCEEDED"
    assert len(gateway.writes) == 1


@pytest.mark.parametrize("item,variant",[("MKTEST/evil","abc"),("MKTEST0001","../abc"),("MLC1","a-b")])
def test_channel_stock_rejects_unsafe_or_wrong_ml_identity(tmp_path,item,variant):
    service, gateway, _ = setup(tmp_path)
    with pytest.raises(InvalidArgumentError):
        service.read(context("admin",{Capability.READ}),"acct-1",[{"item_id":item,"variation_id":variant}])
    assert gateway.writes == []


def test_read_projects_approval_reason_without_enabling_stock_writes(tmp_path):
    service, gateway, _ = setup(tmp_path)
    original = gateway.read
    gateway.read = lambda *args: {**original(*args), "can_write": False,
        "approval_status": "rejected", "variant_status": "LOCKED",
        "rejection_reason": "Imagen inválida", "reason": "listing_not_writable"}
    row = service.read(context("viewer", {Capability.READ}), "acct-1", [{"item_id": "MLC1", "variation_id": "1"}])["rows"][0]
    assert row["approval_status"] == "rejected" and row["variant_status"] == "LOCKED"
    assert row["rejection_reason"] == "Imagen inválida" and not row["can_write"]
    assert gateway.writes == []


@pytest.mark.parametrize("propagates", [True, False])
def test_background_confirm_only_sends_once_and_checks_delayed_stock(tmp_path, propagates):
    service, gateway, _ = setup(tmp_path)
    editor = context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview-async")
    plan = service.preview(editor, "acct-1", [{"item_id":"MLC1", "variation_id":"1",
        "quantity":3, "expected_quantity":8}], "test")
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm-async")
    jobs = []
    def enqueue(fn, *args):
        jobs.append((fn, args))
    for _ in range(2):
        running = service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"], enqueue=enqueue)
        assert running["status"] == "RUNNING"
    assert not gateway.writes and len(jobs) == 1
    gateway.unknown = True
    fn, args = jobs[0]
    fn(*args)
    assert len(gateway.writes) == 1
    assert service.get(publisher, "acct-1", plan["plan_id"])["status"] == "UNKNOWN"
    if propagates:
        gateway.quantities[("MLC1", "1")] = 3
    result = service.reconcile(publisher, "acct-1", plan["plan_id"])
    assert result["status"] == ("SUCCEEDED" if propagates else "UNKNOWN")
    assert len(gateway.writes) == 1


@pytest.mark.parametrize("action,target", [("resume",2),("keep_paused",7)])
def test_paused_action_requires_matching_confirm_and_exact_readback(tmp_path, action, target):
    service, gateway, _ = setup(tmp_path)
    original = gateway.read
    paused = True
    def read(*args):
        return dict(original(*args), listing_status="paused" if paused else "active",
                    pause_reason="paused_by_seller" if paused else None, can_manage_paused=paused,
                    can_write=not paused, user_product_id="MLCU1", group_verified=True, affected_item_ids=["MLC2"])
    def checked(*args, authorize_snapshot, paused_action):
        assert paused_action == action and authorize_snapshot(read(*args[:3]))
        gateway.writes.append(action)
        return {"status":"accepted"}
    gateway.read = read
    gateway.write_checked = checked
    editor = context("edit", {Capability.READ,Capability.PRODUCT_WRITE}, "paused-preview")
    publisher = context("publish", {Capability.READ,Capability.CHANNEL_PUBLISH}, "paused-confirm")
    plan = service.preview(editor,"acct-1",[dict(item_id="MLC2",quantity=target,expected_quantity=2)],"seller",paused_action=action)
    assert plan["rows"][0]["status"]=="READY"
    with pytest.raises(InvalidArgumentError):
        service.confirm(publisher,"acct-1",plan["plan_id"],1)
    result = service.confirm(publisher,"acct-1",plan["plan_id"],1,paused_action=action)
    assert result["status"]=="UNKNOWN"
    gateway.quantities[("MLC2",None)] = target
    paused = action=="keep_paused"
    assert service.reconcile(publisher,"acct-1",plan["plan_id"])["status"]=="SUCCEEDED"
    assert gateway.writes==[action]
