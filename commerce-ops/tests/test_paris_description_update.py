from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.paris_description_update import (
    ParisDescriptionUpdateService, _digest, _normalize_description_linebreaks, _writable_document,
)
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError, NotFoundError
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.channel.submissions import SubmissionOperation, SubmissionStatus
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
from commerce_ops.cli.channel_accounts import run
from commerce_ops.application.contracts import Capability


ATTR_ID = "5682e0f6-0c29-11ec-a00e-0242ac140002"
SIZE_RECORD = SimpleNamespace(
    sku_refs=("SKU-OS",), size_label="Talla única", measurement_type="body",
    values=(SimpleNamespace(label_es="Pecho", unit="cm", minimum="81", maximum="96"),),
)


def remote_product():
    return {
        "id": "paris-product", "name": "Blusa", "sellerSku": "seller-family",
        "sellerId": "seller-account", "family": {"id": "family", "name": "family"},
        "category": {"id": "category", "name": "category", "src": "category"},
        "channels": [{"id": "1", "url": "https://example.invalid", "name": "Paris"}],
        "status": "DISABLED", "statusApproval": "pending",
        "attributes": [
            {"id": "color", "value": "Black", "optionId": "option-black", "optionName": "Black"},
            {"id": ATTR_ID, "value": "Texto original", "name": "Descripción"},
        ],
        "variants": [{"id": "variant-1", "sku": "remote-sku", "skuSeller": "SKU-OS",
            "status": "LOCKED", "attributes": [{"id": "size", "value": "Única", "optionId": "size-os", "optionName": "Única"}],
            "medias": [{"position": 1, "src": "https://img.invalid/one.jpg"}],
            "prices": [{"id": "price", "value": 1234, "type": {"id": "sale", "name": "sale"}}],
            "stock": 9}],
    }


class FakeGate:
    def require_write_allowed(self, context, operation):
        assert operation == "channel.write"


class FakeStore:
    def __init__(self):
        self.plans = {}
        self.confirmations = {}
        self.locks = set()

    def save_preview(self, context, plan, *, fingerprint, write_gate):
        self.plans[plan["plan_id"]] = deepcopy(plan)
        return deepcopy(plan)

    def get_plan(self, plan_id):
        return deepcopy(self.plans.get(plan_id))

    @contextmanager
    def execution_guard(self, plan_id):
        yield

    def confirm_plan(self, context, plan_id, *, expected_version, fingerprint, now, write_gate):
        prior = self.confirmations.get((context.actor, context.idempotency_key))
        if prior:
            if prior != (plan_id, fingerprint):
                raise ConflictError("idempotency conflict")
            result = deepcopy(self.plans[plan_id]); result["_confirm_replay"] = True
            return result
        plan = self.plans[plan_id]
        if plan["version"] != expected_version or plan["status"] != "PREVIEW":
            raise ConflictError("plan is no longer confirmable")
        plan["status"] = "RUNNING"; plan["version"] += 1
        self.confirmations[(context.actor, context.idempotency_key)] = (plan_id, fingerprint)
        return deepcopy(plan)

    def claim_next(self, context, plan_id, *, write_gate):
        plan = self.plans[plan_id]
        for row in plan["rows"]:
            if row["status"] == "READY":
                lock = (plan["account_key"], row["content_identity"])
                if lock in self.locks:
                    row["status"] = "BLOCKED"
                    continue
                self.locks.add(lock); row["status"] = "SENDING"
                return {"plan": deepcopy(plan), "row": deepcopy(row)}
        return None

    def finish_row(self, context, plan_id, row_id, *, status, reason, observed, now, release_lock, reconcile=False, write_gate):
        plan = self.plans[plan_id]
        row = next(row for row in plan["rows"] if row["row_id"] == row_id)
        row.update(status=status, reason=reason, observed=deepcopy(observed))
        if release_lock:
            self.locks.discard((plan["account_key"], row["content_identity"]))
        return deepcopy(plan)


class FakeGateway:
    def __init__(self, *, fail_write=False):
        self.current = remote_product()
        self.writes = 0
        self.fail_write = fail_write
        self.change_on_read = False
        self.reads = 0

    def description_update_read(self, account, listing):
        self.reads += 1
        if self.change_on_read and self.reads == 2:
            self.current["name"] = "Changed remotely"
        return deepcopy(self.current)

    def description_update_write(self, account, listing, document, expected_fingerprint):
        assert _digest(self.current) == expected_fingerprint
        self.writes += 1
        if self.fail_write:
            raise TimeoutError("no response")
        attrs = {item["id"]: item["value"] for item in document["product"]["attributes"]}
        for item in self.current["attributes"]:
            if item["id"] == ATTR_ID:
                item["value"] = attrs[ATTR_ID]

    def description_update_verify(self, account, listing, expected_description, expected_snapshot):
        expected = deepcopy(expected_snapshot); actual = deepcopy(self.current)
        for value in (expected, actual):
            next(item for item in value["attributes"] if item["id"] == ATTR_ID)["value"] = "<description>"
        matches = expected == actual and next(item["value"] for item in self.current["attributes"] if item["id"] == ATTR_ID) == expected_description
        return {"matches": matches, "observed": {"other_facts_match": expected == actual}}


class SafeChannelFailure(Exception):
    def __init__(self):
        super().__init__("do not persist credential-like raw exception text")
        self.channel_error = SimpleNamespace(to_public=lambda: {
            "kind": "listing", "scope": "item", "code": "invalid_product",
            "details": {"http_status": 422, "reason": "description_attribute_invalid"},
        })


def make_service(gateway=None, *, listing_account="acct"):
    account = SimpleNamespace(channel=SimpleNamespace(value="paris"), status=SimpleNamespace(value="enabled"))
    member = SimpleNamespace(internal_sku="SKU-OS", product_key="product-1", packaging_kind="uniform", external_variant_id="variant-1")
    listing = SimpleNamespace(channel=SimpleNamespace(value="paris"), channel_account_key=listing_account,
        listing_key="listing-1", external_listing_id="paris-product", members=(member,), created_from_plan_id="source-plan")
    query = published_query(listing, lambda ctx, account_key, listing_key: listing if account_key == listing_account else None)
    accounts = SimpleNamespace(get_account=lambda ctx, account_key: account if account_key == listing_account else None)
    measurements = SimpleNamespace(get=lambda product_key, ctx: SimpleNamespace(revision_id="revision-current", records=(SIZE_RECORD,)))
    gateway = gateway or FakeGateway()
    store = FakeStore()
    service = ParisDescriptionUpdateService(accounts=accounts, query=query, gateway=gateway, store=store,
        write_gate=FakeGate(), measurements=measurements, clock=lambda: datetime(2026, 10, 18, tzinfo=timezone.utc))
    return service, store, gateway


def published_query(listing, get_listing):
    source = SimpleNamespace(channel=Channel.PARIS, operation=SubmissionOperation.PUBLISH,
        plan_id="source-plan", status=SubmissionStatus.SUCCEEDED,
        attempts=(SimpleNamespace(outcome=SimpleNamespace(value="succeeded")),),
        resubmits_submission_id=None, submission_id="source-submission")
    job = SimpleNamespace(status=SimpleNamespace(value="succeeded"))
    return SimpleNamespace(get_listing=get_listing,
        list_submissions_for_listing=lambda ctx, account_key, listing_key: (source,),
        list_jobs_for_submission=lambda ctx, submission_id: (job,))


def admin(key):
    return ExecutionContext(actor="admin", source=Source.CLI, capabilities=capabilities_for_role(Role.ADMIN), idempotency_key=key)


class RealGate(FakeGate):
    def require_write_allowed_in_transaction(self, context, operation, connection):
        assert operation == "channel.write"


def make_sqlite_service(tmp_path, gateway=None):
    db = SQLiteDatabase(tmp_path / "paris-description.sqlite")
    db.migrate()
    account = ChannelAccount(Channel.PARIS, "acct", "Synthetic Paris", "fake-ref", ChannelAccountStatus.ENABLED)
    SQLiteChannelAccountRepository(db).create(account)
    owner = SimpleNamespace(channel=SimpleNamespace(value="paris"), status=SimpleNamespace(value="enabled"))
    member = SimpleNamespace(internal_sku="SKU-OS", product_key="product-1", packaging_kind="uniform", external_variant_id="variant-1")
    listing = SimpleNamespace(channel=SimpleNamespace(value="paris"), channel_account_key="acct",
        listing_key="listing-1", external_listing_id="paris-product", members=(member,), created_from_plan_id="source-plan")
    query = published_query(listing, lambda ctx, account_key, listing_key: listing if (account_key, listing_key) == ("acct", "listing-1") else None)
    accounts = SimpleNamespace(get_account=lambda ctx, account_key: owner if account_key == "acct" else None)
    measurements = SimpleNamespace(get=lambda product_key, ctx: SimpleNamespace(revision_id="revision-current", records=(SIZE_RECORD,)))
    gateway = gateway or FakeGateway()
    service = ParisDescriptionUpdateService(accounts=accounts, query=query, gateway=gateway,
        store=SQLitePublishedContentRepository(db), write_gate=RealGate(), measurements=measurements,
        clock=lambda: datetime(2026, 10, 18, tzinfo=timezone.utc))
    return service, gateway, db


def test_full_patch_preserves_option_ids_and_all_get_facts_except_description():
    current = remote_product()
    appended = "---\nGuía de tallas\nTalla única — Medidas corporales: Pecho: 81–96 cm"
    document, before = _writable_document(current, appended)
    assert before == "Texto original"
    assert document["product"]["attributes"] == [
        {"id": "color", "value": "option-black"}, {"id": ATTR_ID, "value": "Texto original\n\n" + appended}
    ]
    assert document["variants"] == [{"skuSeller": "SKU-OS", "attributes": [{"id": "size", "value": "size-os"}],
        "medias": [{"position": 1, "src": "https://img.invalid/one.jpg"}]}]
    assert "status" not in document["variants"][0]
    assert "prices" not in document["variants"][0] and "stock" not in document["variants"][0]


@pytest.mark.parametrize("br", ["<br>", "<br/>", "<br />"])
def test_duplicate_footer_detection_treats_linebreak_encodings_as_equivalent(br):
    appended = "---\nGuía de tallas\nTalla única — Medidas corporales: Pecho: 81–96 cm"
    current = remote_product()
    current["attributes"][1]["value"] = appended.replace("\n", br)
    with pytest.raises(InvalidStateError, match="already includes"):
        _writable_document(current, appended)


def test_description_linebreak_normalization_does_not_strip_other_html():
    assert _normalize_description_linebreaks("A\r\nB\rC<br><br/>D<br />E") == "A\nB\nC\n\nD\nE"
    assert _normalize_description_linebreaks("<p>A</p>") != "A"


def test_confirm_writes_once_and_readback_covers_non_description_values():
    service, store, gateway = make_service()
    plan = service.preview(admin("preview-1"), "acct", "listing-1", reason="size measurements")
    result = service.confirm(admin("confirm-1"), "acct", plan["plan_id"], expected_version=1)
    assert gateway.writes == 1
    assert result["rows"][0]["status"] == "SUCCEEDED"
    assert next(item["value"] for item in gateway.current["attributes"] if item["id"] == ATTR_ID).endswith("Pecho: 81–96 cm")
    assert gateway.current["status"] == "DISABLED"
    assert gateway.current["variants"][0]["status"] == "LOCKED"
    assert gateway.current["variants"][0]["prices"] == remote_product()["variants"][0]["prices"]
    assert gateway.current["variants"][0]["stock"] == 9
    assert "remote_snapshot" not in result["rows"][0]


def test_stale_remote_snapshot_blocks_patch():
    gateway = FakeGateway(); gateway.change_on_read = True
    service, _, gateway = make_service(gateway)
    plan = service.preview(admin("preview-2"), "acct", "listing-1", reason="size measurements")
    result = service.confirm(admin("confirm-2"), "acct", plan["plan_id"], expected_version=1)
    assert result["rows"][0]["status"] == "STALE"
    assert gateway.writes == 0


def test_unknown_write_is_never_retried_and_reconcile_is_read_only():
    gateway = FakeGateway(fail_write=True)
    service, _, gateway = make_service(gateway)
    plan = service.preview(admin("preview-3"), "acct", "listing-1", reason="size measurements")
    result = service.confirm(admin("confirm-3"), "acct", plan["plan_id"], expected_version=1)
    assert result["rows"][0]["status"] == "UNKNOWN"
    assert gateway.writes == 1


def test_unknown_persists_safe_channel_diagnostic_only():
    gateway = FakeGateway()
    gateway.description_update_write = lambda *args: (_ for _ in ()).throw(SafeChannelFailure())
    service, store, gateway = make_service(gateway)
    plan = service.preview(admin("preview-diagnostic"), "acct", "listing-1", reason="size measurements")
    result = service.confirm(admin("confirm-diagnostic"), "acct", plan["plan_id"], expected_version=1)
    row = result["rows"][0]
    assert row["status"] == "UNKNOWN"
    assert row["observed"]["error"]["details"] == {"http_status": 422, "reason": "description_attribute_invalid"}
    assert "credential-like" not in repr(row)


def test_real_sqlite_plan_confirm_replay_and_unknown_lock(tmp_path):
    service, gateway, db = make_sqlite_service(tmp_path)
    plan = service.preview(admin("sqlite-preview"), "acct", "listing-1", reason="size measurements")
    assert service._store.get_plan(plan["plan_id"])["schema"] == "paris-description-update-plan.v1"
    result = service.confirm(admin("sqlite-confirm"), "acct", plan["plan_id"], expected_version=1)
    assert result["rows"][0]["status"] == "SUCCEEDED" and gateway.writes == 1
    replay = service.confirm(admin("sqlite-confirm"), "acct", plan["plan_id"], expected_version=1)
    assert replay["status"] == "SUCCEEDED" and gateway.writes == 1
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM published_content_audit WHERE action='confirm'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM published_content_locks").fetchone()[0] == 0
    finally:
        conn.close()

    (tmp_path / "unknown").mkdir()
    unknown_service, unknown_gateway, unknown_db = make_sqlite_service(tmp_path / "unknown", FakeGateway(fail_write=True))
    unknown_plan = unknown_service.preview(admin("unknown-preview"), "acct", "listing-1", reason="size measurements")
    unknown = unknown_service.confirm(admin("unknown-confirm"), "acct", unknown_plan["plan_id"], expected_version=1)
    assert unknown["rows"][0]["status"] == "UNKNOWN" and unknown_gateway.writes == 1
    unknown_replay = unknown_service.confirm(admin("unknown-confirm"), "acct", unknown_plan["plan_id"], expected_version=1)
    assert unknown_replay["rows"][0]["status"] == "UNKNOWN" and unknown_gateway.writes == 1
    with pytest.raises(ConflictError):
        unknown_service.confirm(admin("unknown-confirm-again"), "acct", unknown_plan["plan_id"], expected_version=1)
    recovered = unknown_service.reconcile(admin("unknown-reconcile"), "acct", unknown_plan["plan_id"])
    assert recovered["rows"][0]["status"] == "UNKNOWN" and unknown_gateway.writes == 1
    conn = unknown_db.connect()
    try:
        lock = conn.execute("SELECT state FROM published_content_locks").fetchone()
        assert lock[0] == "UNKNOWN"
    finally:
        conn.close()


def test_cross_account_listing_is_rejected_before_remote_read():
    gateway = FakeGateway()
    service, _, _ = make_service(gateway, listing_account="other")
    with pytest.raises(NotFoundError):
        service.preview(admin("preview-4"), "acct", "listing-1", reason="size measurements")
    assert gateway.reads == 0


def test_cli_parser_routes_preview_with_admin_cli_context(capsys):
    calls = []
    service = SimpleNamespace(preview=lambda ctx, account, listing, *, reason: calls.append((ctx, account, listing, reason)) or {"plan_id": "synthetic-plan"})
    context = SimpleNamespace(
        authorization=SimpleNamespace(require_system_operator=lambda: None),
        actor=lambda: "synthetic-admin", paris_description_updates=service,
    )
    assert run(["paris-description-update", "preview", "--account-key", "acct",
                "--listing-key", "listing-1", "--reason", "measurements",
                "--idempotency-key", "synthetic-preview"], context=context) == 0
    execution, account, listing, reason = calls[0]
    assert execution.actor == "synthetic-admin" and execution.source is Source.CLI
    assert execution.has_capability(Capability.ADMIN)
    assert execution.idempotency_key == "synthetic-preview"
    assert (account, listing, reason) == ("acct", "listing-1", "measurements")
