from datetime import datetime, timezone

import copy

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.channel.published_content import PublishedContentService
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError


class Gate:
    def __init__(self): self.denied = False
    def require_write_allowed(self, ctx, operation):
        assert operation == "channel.write"
        if self.denied: raise PermissionDeniedError("write disabled", details={"reason": "maintenance_read_only"})
    def require_write_allowed_in_transaction(self, ctx, operation, conn):
        assert operation == "channel.write"


class Accounts:
    def get_account(self, ctx, key):
        return ChannelAccount(Channel.MERCADO_LIBRE, key, "Synthetic", "fake-ref", ChannelAccountStatus.ENABLED) if key == "acct" else None
    def list_accounts(self, ctx): return (self.get_account(ctx, "acct"),)


class Gateway:
    def __init__(self):
        self.rows = {}
        self.writes = []
        self.unknown = False
        self.reject_fields = set()
        self.batch_reads = 0
    def add(self, item, scope="scope", mode="traditional"):
        self.rows[item] = {"item_id": item, "mode": mode, "title": "old title", "family_name": "old family" if mode == "user_product" else None,
            "description": "old description", "description_exists": True, "status": "active", "title_scope_id": scope,
            "affected_item_ids": [item], "title_editable": True, "description_editable": True, "max_title_length": 200,
            "title_fingerprint": "a" * 64, "description_fingerprint": "b" * 64, "fingerprint": "c" * 64,
            "observed_at": "2026-10-13T00:00:00+00:00"}
    def read(self, account, item):
        return dict(self.rows[item])
    def read_many(self, account, item_ids):
        self.batch_reads += 1
        return [dict(self.rows[item]) for item in item_ids]
    def write(self, account, row):
        self.writes.append(dict(row))
        if row["api_field"] in self.reject_fields: return {"status": "rejected", "reason_code": "synthetic_rejection"}
        if self.unknown: return {"status": "unknown"}
        live = self.rows[row["item_id"]]
        if row["field"] == "description":
            live["description"] = row["after"]
            live["description_fingerprint"] = "d" * 64
        else:
            for item_id in row.get("affected_item_ids", [row["item_id"]]):
                self.rows[item_id][row["api_field"]] = row["after"]
                self.rows[item_id]["title_fingerprint"] = "e" * 64
        return {"status": "accepted"}
    def verify(self, account, row):
        live = self.rows[row["item_id"]]
        api_field = row["api_field"]
        actual = live.get("description") if row["field"] == "description" else live.get(api_field)
        all_match = all((self.rows[item].get("description") if row["field"] == "description" else self.rows[item].get(api_field)) == row["after"] for item in row.get("affected_item_ids", [row["item_id"]]))
        return {"matches": actual == row["after"] and all_match, "observed": dict(live)}


class Store:
    def __init__(self): self.plans = {}; self.locks = set(); self.confirm_keys = {}
    def execution_guard(self, plan_id):
        from contextlib import nullcontext
        return nullcontext()
    def save_preview(self, ctx, plan, *, fingerprint, write_gate):
        self.plans[plan["plan_id"]] = copy.deepcopy(plan); return copy.deepcopy(plan)
    def get_plan(self, pid): return copy.deepcopy(self.plans[pid]) if pid in self.plans else None
    def list_plans(self, key, limit=50): return [p for p in self.plans.values() if p["account_key"] == key][:limit]
    def confirm_plan(self, ctx, pid, *, expected_version, fingerprint, now, write_gate):
        plan = self.plans[pid]
        prior = self.confirm_keys.get((ctx.actor, ctx.idempotency_key))
        if prior:
            if prior != (pid, fingerprint): raise ConflictError("idempotency", details={"reason": "idempotency_conflict"})
            return {**plan, "_confirm_replay": True}
        if plan["version"] != expected_version: raise ConflictError("version", details={"reason": "version_conflict"})
        if plan["status"] != "PREVIEW" or not any(row["status"] == "READY" for row in plan["rows"]): raise InvalidStateError("no ready rows", details={"reason": "no_ready_rows"})
        plan.update(status="RUNNING", version=plan["version"] + 1)
        self.confirm_keys[(ctx.actor, ctx.idempotency_key)] = (pid, fingerprint)
        return plan
    def claim_next(self, ctx, pid, *, write_gate):
        plan = self.plans[pid]
        for row in plan["rows"]:
            if row["status"] != "READY": continue
            if row["content_identity"] in self.locks:
                row["status"] = "BLOCKED"; return {"row": row}
            self.locks.add(row["content_identity"]); row["status"] = "SENDING"; return {"row": row}
        if all(row["status"] in {"UNCHANGED", "SUCCEEDED"} for row in plan["rows"]): plan["status"] = "SUCCEEDED"
        return None
    def finish_row(self, ctx, pid, row_id, *, status, reason, observed, now, release_lock, reconcile=False, write_gate):
        plan = self.plans[pid]; row = next(x for x in plan["rows"] if x["row_id"] == row_id)
        row.update(status=status, reason=reason, observed=observed)
        if release_lock: self.locks.discard(row["content_identity"])
        states = [x["status"] for x in plan["rows"]]
        plan["status"] = "UNKNOWN" if "UNKNOWN" in states else "SUCCEEDED" if all(x == "SUCCEEDED" for x in states) else "PARTIAL"
        plan["version"] += 1
        return plan


def ctx(role, key):
    caps = {"editor": {Capability.READ, Capability.PRODUCT_WRITE},
            "publisher": {Capability.READ, Capability.CHANNEL_PUBLISH}}
    source = role["source"] if isinstance(role, dict) else Source.WEB
    role_name = role["role"] if isinstance(role, dict) else role
    actor = "system:test" if source is Source.WORKER else role_name
    return ExecutionContext(actor, source, frozenset(caps[role_name]), idempotency_key=key,
                            triggered_by="admin" if source is Source.WORKER else None)


def setup():
    gateway, store = Gateway(), Store()
    for item in ("MLC1", "MLC2"): gateway.add(item)
    service = PublishedContentService(Accounts(), gateway, store, Gate(), lambda: datetime(2026, 10, 13, tzinfo=timezone.utc))
    return service, gateway, store


def test_title_scope_deduplicates_and_description_has_independent_fingerprint():
    service, gateway, _ = setup()
    gateway.rows["MLC2"]["affected_item_ids"] = ["MLC1", "MLC2"]
    target = {"item_id": "MLC1", "title": "new title", "description": "new description", "expected_fingerprint": "c" * 64}
    second = {"item_id": "MLC2", "title": "new title", "expected_fingerprint": "c" * 64}
    plan = service.preview(ctx("editor", "p1"), "acct", [target, second], "correction")
    assert len([r for r in plan["rows"] if r["field"] in {"title", "family_name"}]) == 1
    assert len([r for r in plan["rows"] if r["field"] == "description"]) == 1
    pub = ctx("publisher", "c1")
    result = service.confirm(pub, "acct", plan["plan_id"], plan["version"])
    assert result["status"] == "SUCCEEDED"
    assert {w["field"] for w in gateway.writes} == {"title", "description"}


def test_conflicting_targets_for_shared_title_scope_are_blocked():
    service, _, _ = setup()
    rows = [{"item_id": item, "title": title, "expected_fingerprint": "c" * 64} for item, title in (("MLC1", "first"), ("MLC2", "second"))]
    plan = service.preview(ctx("editor", "p2"), "acct", rows, "correction")
    assert all(row["status"] == "BLOCKED" and row["reason"] == "title_scope_conflict" for row in plan["rows"])


def test_unknown_write_keeps_claim_until_reconcile_confirms():
    service, gateway, store = setup(); gateway.unknown = True
    target = {"item_id": "MLC1", "description": "new description", "expected_fingerprint": "c" * 64}
    plan = service.preview(ctx("editor", "p3"), "acct", [target], "correction")
    result = service.confirm(ctx("publisher", "c3"), "acct", plan["plan_id"], plan["version"])
    assert result["status"] == "UNKNOWN"
    assert store.locks == {"description:MLC1"}
    gateway.rows["MLC1"]["description"] = "new description"
    assert service.reconcile(ctx("publisher", "r3"), "acct", plan["plan_id"])["status"] == "SUCCEEDED"
    assert not store.locks


def test_invalid_target_and_editor_cannot_confirm():
    service, _, _ = setup()
    with pytest.raises(InvalidArgumentError):
        service.preview(ctx("editor", "bad"), "acct", [{"item_id": "MLC1", "title": "  ", "expected_fingerprint": "c" * 64}], "reason")
    plan = service.preview(ctx("editor", "p4"), "acct", [{"item_id": "MLC1", "title": "new", "expected_fingerprint": "c" * 64}], "reason")
    with pytest.raises(PermissionDeniedError): service.confirm(ctx("editor", "e4"), "acct", plan["plan_id"], plan["version"])


def test_user_product_title_uses_family_name_and_shows_all_affected_items():
    service, gateway, _ = setup()
    gateway.rows["MLC1"].update(mode="user_product", family_name="old family", affected_item_ids=["MLC1", "MLC2"])
    gateway.rows["MLC2"].update(mode="user_product", family_name="old family", affected_item_ids=["MLC1", "MLC2"])
    target = {"item_id": "MLC1", "title": "new family", "expected_fingerprint": "c" * 64}
    plan = service.preview(ctx("editor", "p-up"), "acct", [target], "family title correction")
    row = plan["rows"][0]
    assert row["field"] == "title"
    assert row["api_field"] == "family_name"
    assert row["title_scope_id"] == "scope"
    assert row["content_identity"] == "title:scope"
    assert row["affected_item_ids"] == ["MLC1", "MLC2"]
    result = service.confirm(ctx("publisher", "c-up"), "acct", plan["plan_id"], plan["version"])
    assert result["status"] == "SUCCEEDED"
    assert gateway.rows["MLC2"]["family_name"] == "new family"
    assert gateway.writes[0]["field"] == "title" and gateway.writes[0]["api_field"] == "family_name"


def test_partial_result_keeps_field_outcomes_independent():
    service, gateway, _ = setup()
    gateway.reject_fields.add("description")
    target = {"item_id": "MLC1", "title": "new title", "description": "new description", "expected_fingerprint": "c" * 64}
    plan = service.preview(ctx("editor", "p-partial"), "acct", [target], "partial case")
    result = service.confirm(ctx("publisher", "c-partial"), "acct", plan["plan_id"], plan["version"])
    assert result["status"] == "PARTIAL"
    assert {row["field"]: row["status"] for row in result["rows"]} == {"title": "SUCCEEDED", "description": "FAILED"}


def test_same_scope_stale_sibling_blocks_shared_title_row():
    service, gateway, _ = setup()
    gateway.rows["MLC1"]["affected_item_ids"] = ["MLC1", "MLC2"]
    gateway.rows["MLC2"]["affected_item_ids"] = ["MLC1", "MLC2"]
    gateway.rows["MLC2"]["fingerprint"] = "d" * 64
    targets = [{"item_id": item, "title": "new title", "expected_fingerprint": "c" * 64} for item in ("MLC1", "MLC2")]
    plan = service.preview(ctx("editor", "p-sibling-stale"), "acct", targets, "correction")
    assert len(plan["rows"]) == 1
    assert plan["rows"][0]["status"] == "STALE"
    assert plan["rows"][0]["affected_item_ids"] == ["MLC1", "MLC2"]


def test_unknown_stops_later_rows_and_reconcile_stales_unclaimed_rows():
    service, gateway, _ = setup(); gateway.unknown = True
    target = {"item_id": "MLC1", "title": "new title", "description": "new description", "expected_fingerprint": "c" * 64}
    plan = service.preview(ctx("editor", "p-stop"), "acct", [target], "unknown case")
    result = service.confirm(ctx("publisher", "c-stop"), "acct", plan["plan_id"], plan["version"])
    assert len(gateway.writes) == 2
    assert result["status"] == "UNKNOWN"
    gateway.unknown = False
    gateway.rows["MLC1"]["description"] = "new description"
    gateway.rows["MLC1"]["title"] = "new title"
    reconciled = service.reconcile(ctx("publisher", "r-stop"), "acct", plan["plan_id"])
    assert {row["status"] for row in reconciled["rows"]} == {"SUCCEEDED"}


def test_unchanged_fields_are_reported_and_never_written():
    service, gateway, _ = setup()
    plan = service.preview(ctx("editor", "p-same"), "acct", [{"item_id": "MLC1", "description": "old description", "expected_fingerprint": "c" * 64}], "no change")
    assert plan["rows"][0]["status"] == "UNCHANGED"
    with pytest.raises(InvalidStateError): service.confirm(ctx("publisher", "c-same"), "acct", plan["plan_id"], plan["version"])
    assert not gateway.writes


def test_confirmation_replay_and_gate_and_read_only_source():
    service, gateway, _ = setup()
    plan = service.preview(ctx("editor", "p-replay"), "acct", [{"item_id": "MLC1", "description": "new", "expected_fingerprint": "c" * 64}], "correction")
    publisher = ctx("publisher", "same-confirm")
    first = service.confirm(publisher, "acct", plan["plan_id"], plan["version"])
    replay = service.confirm(publisher, "acct", plan["plan_id"], plan["version"])
    assert first["status"] == replay["status"] == "SUCCEEDED" and len(gateway.writes) == 1
    gate = service._write_gate; gate.denied = True
    with pytest.raises(PermissionDeniedError):
        service.preview(ctx("editor", "p-gate"), "acct", [{"item_id": "MLC1", "description": "again", "expected_fingerprint": "c" * 64}], "blocked")
    worker = ExecutionContext("system:test", Source.WORKER, frozenset({Capability.READ}), triggered_by="admin")
    with pytest.raises(PermissionDeniedError): service.read(worker, "acct", ["MLC1"])


def test_read_preserves_channel_listing_status_and_accounts_shape():
    service, _, _ = setup()
    editor = ctx("editor", "read")
    result = service.read(editor, "acct", ["MLC1"])
    assert result["rows"][0]["status"] == "active"
    assert result["rows"][0]["read_state"] == "READY"
    accounts = service.accounts(editor)
    assert accounts["accounts"][0] == {"channel_account_key": "acct", "channel": "mercado_libre", "display_name": "Synthetic", "status": "enabled"}


def test_preview_batches_reads_but_confirmation_reloads_each_target():
    service, gateway, _ = setup()
    plan = service.preview(ctx("editor", "p-batch"), "acct", [{"item_id": "MLC1", "description": "new", "expected_fingerprint": "c" * 64}], "batch read")
    assert gateway.batch_reads == 1
    assert len(gateway.writes) == 0
    service.confirm(ctx("publisher", "c-batch"), "acct", plan["plan_id"], plan["version"])
    assert gateway.batch_reads == 1


def test_reconcile_stales_unclaimed_ready_rows_after_interrupted_execution():
    service, gateway, store = setup()
    target = {"item_id": "MLC1", "title": "new title", "description": "new description", "expected_fingerprint": "c" * 64}
    plan = service.preview(ctx("editor", "p-crash"), "acct", [target], "interrupted")
    saved = store.plans[plan["plan_id"]]
    saved["status"] = "RUNNING"
    saved["rows"][0]["status"] = "UNKNOWN"
    saved["rows"][0]["content_identity"] = "description:MLC1"
    store.locks.add("description:MLC1")
    reconciled = service.reconcile(ctx("publisher", "r-crash"), "acct", plan["plan_id"])
    assert any(row["status"] == "STALE" for row in reconciled["rows"])


def test_legacy_published_content_service_cannot_read_or_list_typed_paris_plans():
    from commerce_ops.application.contracts.errors import NotFoundError

    service, _, store = setup()
    store.plans["paris-plan"] = {
        "schema": "paris-content-update-plan.v1", "plan_id": "paris-plan", "account_key": "acct",
        "status": "UNKNOWN", "version": 2, "rows": [{"status": "UNKNOWN", "remote_snapshot": {"sensitive": "internal"}}],
    }
    with pytest.raises(NotFoundError):
        service._plan("acct", "paris-plan")
    assert all(plan.get("schema") is None for plan in service.list(ctx("editor", "legacy-list"), "acct"))
