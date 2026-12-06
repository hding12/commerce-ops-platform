from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.paris_stock_repair import ParisStockRepairService, SCHEMA, _hash
from commerce_ops.application.contracts import Capability, ExecutionContext, Source, InvalidStateError, ConflictError, PermissionDeniedError


def context(actor="admin", idem="idem", admin=True):
    caps = frozenset(Capability) if admin else frozenset({Capability.READ})
    return ExecutionContext(actor=actor, source=Source.CLI, capabilities=caps, idempotency_key=idem)


class Store:
    def __init__(self, plan): self.plan, self.submissions, self.created = plan, [], []
    def get_plan(self, _): return self.plan
    def list_submissions_for_listing(self, *_): return self.submissions
    def create_paris_stock_repair_step(self, submission, job, audit, ctx, gate):
        self.created.append((submission, job, audit)); self.submissions.append(submission); return True


class Gate:
    def __init__(self): self.calls = 0; self.block = False
    def require_write_allowed(self, *_):
        self.calls += 1
        if self.block: raise PermissionDeniedError("maintenance")


class Live:
    def __init__(self, rows): self.rows = rows
    def paris_stock_repair_snapshot(self, account, listing):
        body = {"external_listing_id": listing.external_listing_id, "rows": self.rows}
        return {**body, "fingerprint": _hash({"external_listing_id": body["external_listing_id"],
                                               "rows": sorted(self.rows, key=lambda r: r["marketplace_sku"])})}


@pytest.fixture
def setup(monkeypatch):
    import commerce_ops.application.channel.paris_stock_repair as module
    member = SimpleNamespace(internal_sku="sku-a", external_variant_id="variant-a", seller_sku="seller-a")
    listing = SimpleNamespace(listing_key="listing", external_listing_id="external", members=(member,))
    account = SimpleNamespace(channel_account_key="account")
    source = SimpleNamespace(submission_id="publish", plan_id="plan", channel_account_key="account",
        listing_key="listing", source_revision_id="revision")
    monkeypatch.setattr(module, "_source_submission", lambda *_: (source, account, listing, ()))
    plan = SimpleNamespace(plan_id="plan", members=(SimpleNamespace(internal_sku="sku-a", publish_quantity=8),))
    rows = [{"internal_sku":"sku-a", "seller_sku":"seller-a", "external_variant_id":"variant-a",
             "marketplace_sku":"market-a", "quantity":0}]
    store, gate, live = Store(plan), Gate(), Live(rows)
    svc = ParisStockRepairService(query=object(), live=live, store=store, write_gate=gate,
                                  clock=lambda: datetime(2026, 11, 20, tzinfo=timezone.utc))
    return svc, store, gate, live, listing


def test_preview_and_confirm_create_one_frozen_update(setup):
    svc, store, gate, _, _ = setup
    preview = svc.preview(context(), publish_submission_id="publish")
    assert preview["targets"][0]["target_quantity"] == 8
    result = svc.confirm(context(), publish_submission_id="publish", expected_fingerprint=preview["fingerprint"])
    assert result["replayed"] is False and len(store.created) == 1 and gate.calls == 1
    sub, job, _ = store.created[0]
    assert sub.payload.payload_schema_version == SCHEMA and job.submission_id == sub.submission_id


def test_preview_only_targets_zero_rows_and_empty_targets_cannot_confirm(setup):
    svc, _, _, live, _ = setup
    live.rows[0]["quantity"] = 3
    preview = svc.preview(context(), publish_submission_id="publish")
    assert preview["targets"] == []
    with pytest.raises(ConflictError):
        svc.confirm(context(), publish_submission_id="publish", expected_fingerprint=preview["fingerprint"])


def test_preview_rejects_unbound_or_invalid_source_quantity(setup):
    svc, store, _, live, listing = setup
    live.rows[0]["external_variant_id"] = "other"
    with pytest.raises(InvalidStateError): svc.preview(context(), publish_submission_id="publish")
    live.rows[0]["external_variant_id"] = listing.members[0].external_variant_id
    store.plan.members[0].publish_quantity = True
    with pytest.raises(InvalidStateError): svc.preview(context(), publish_submission_id="publish")


def test_admin_permission_gate_and_actor_checked_idempotency(setup):
    svc, store, gate, _, _ = setup
    with pytest.raises(PermissionDeniedError): svc.preview(context(admin=False), publish_submission_id="publish")
    preview = svc.preview(context(), publish_submission_id="publish")
    gate.block = True
    with pytest.raises(PermissionDeniedError): svc.confirm(context(), publish_submission_id="publish", expected_fingerprint=preview["fingerprint"])
    gate.block = False
    svc.confirm(context(), publish_submission_id="publish", expected_fingerprint=preview["fingerprint"])
    with pytest.raises(ConflictError): svc.confirm(context(actor="other"), publish_submission_id="publish", expected_fingerprint=preview["fingerprint"])
    assert len(store.created) == 1


def test_batch_plan_repairs_only_current_listing_members(setup):
    svc, store, _, _, _ = setup
    store.plan.members += (SimpleNamespace(internal_sku="sku-b", publish_quantity=99),)
    preview = svc.preview(context(), publish_submission_id="publish")
    assert [(r["internal_sku"], r["target_quantity"]) for r in preview["targets"]] == [("sku-a", 8)]
    svc.confirm(context(), publish_submission_id="publish", expected_fingerprint=preview["fingerprint"])
    assert len(store.created) == 1


@pytest.mark.parametrize("shape", ["other_sku", "duplicate", "unplanned"])
def test_batch_plan_rejects_wrong_duplicate_or_unplanned_remote_members(setup, shape):
    svc, store, _, live, listing = setup
    store.plan.members += (SimpleNamespace(internal_sku="sku-b", publish_quantity=99),)
    if shape == "other_sku":
        live.rows[0]["internal_sku"] = "sku-b"
    elif shape == "duplicate":
        live.rows.append(dict(live.rows[0]))
    else:
        listing.members[0].internal_sku = "sku-c"
        live.rows[0]["internal_sku"] = "sku-c"
    with pytest.raises(InvalidStateError):
        svc.preview(context(), publish_submission_id="publish")
