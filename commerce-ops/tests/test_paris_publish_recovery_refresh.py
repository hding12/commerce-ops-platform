"""Narrow prefix proof tests for recovery binding refresh."""
from dataclasses import replace
import pytest

from commerce_ops.application.channel.paris_publish_recovery import _reconcile_prefix
from test_channel_sqlite_repository import make_send_attempt, make_submission
from commerce_ops.application.channel.submissions import AttemptKind, SubmissionStatus


@pytest.mark.parametrize("failure", [None, "source_race", "gate", "audit"])
def test_sqlite_reconcile_prefix_confirmation_preserves_binding_and_history(tmp_path, monkeypatch, failure):
    import test_channel_sqlite_repository as helpers
    from commerce_ops.application.channel.accounts import Channel
    from commerce_ops.application.channel.paris_publish_recovery import ParisPublishRecoveryService
    from commerce_ops.application.channel.services import _derive_listing_keys
    from commerce_ops.infrastructure.sqlite.channel_repository import (
        SQLiteChannelAccountRepository, SQLiteChannelStore,
    )
    from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
    from commerce_ops.application.contracts import Role

    class Gate(helpers._AllowChannelWrites):
        def require_write_allowed_in_transaction(self, context, operation, conn):
            assert operation == "channel.publish" and conn.in_transaction

    account_key, source_id = "paris-refresh-test", "paris-refresh-source"
    database = SQLiteDatabase(str(tmp_path / "refresh.sqlite3"))
    database.migrate()
    helpers.seed_graph(database.path)
    store = SQLiteChannelStore(database)
    SQLiteChannelAccountRepository(database).create(helpers.make_account(channel=Channel.PARIS, key=account_key))
    source = helpers.validated_plan(plan_id=source_id, channel=Channel.PARIS,
        channel_account_key=account_key, listing_mode=helpers.ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        content=helpers.make_content(category_id="cat", paris_classification=helpers.ParisClassification("cat", "cat"),
            paris_pricing=helpers.ParisPricing("price", "type")), adapter_version="paris.adapter.v1",
        rules_version="rules.v3", schema_version="paris.publish.v2")
    store.save_plan(source)
    store.save_plan(source.confirm(helpers.make_payload({"category_id":"cat"}, "paris.publish.v2"), by="admin", at=helpers.t(5)), expected_status=helpers.ListingPlanStatus.DRAFT)
    listing_key = _derive_listing_keys(source)[0][0]
    store.save_listing(helpers.make_listing(listing_key=listing_key, plan_id=source_id, channel=Channel.PARIS,
        channel_account_key=account_key, listing_mode=helpers.ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(helpers.ListingMember(member_key="member", product_key="pkey-1", variant_key="var-SKU-1", internal_sku="SKU-1"),)))
    failed = helpers.make_submission(submission_id="sub-refresh-db", listing_key=listing_key, plan_id=source_id,
        channel=Channel.PARIS, channel_account_key=account_key, payload=helpers.make_payload({"category_id":"cat"}, "paris.publish.v2"),
        status=SubmissionStatus.FAILED, queued_at=helpers.t(20), sending_started_at=helpers.t(39),
        attempts=(make_send_attempt("sub-refresh-db", outcome="failed"),))
    queued = replace(failed, status=SubmissionStatus.QUEUED, attempts=(), sending_started_at=None)
    store.save_submission(queued)
    store.save_submission(queued.send_started(at=helpers.t(39)))
    store.save_submission(failed)
    from commerce_ops.application.contracts import Source
    admin = replace(helpers._command_context(actor="admin", role=Role.ADMIN, key="prepare-refresh"), source=Source.CLI)
    recovery = ParisPublishRecoveryService(store=store, write_gate=Gate())
    prepared = recovery.create_draft(admin, source_id, [failed.submission_id], plan_id="paris-refresh-child",
        idempotency_key=admin.idempotency_key, at=helpers.t(42))
    from commerce_ops.application.channel.paris_publish_recovery import _fingerprint
    before_plan = store.get_plan(source_id)
    before_rows = store.list_submissions_for_plan(source_id)
    before_listings = store.list_listings_for_plan(source_id)
    assert _fingerprint(before_plan, before_rows, before_listings, [failed.submission_id]) == store.get_publish_recovery(prepared["plan"].plan_id)["source_fingerprint"]
    reconciling = failed.reconcile_start(at=helpers.t(50))
    store.save_submission(reconciling)
    unknown = replace(make_send_attempt("sub-refresh-db", sequence=2, outcome="unknown", sec=51), kind=AttemptKind.RECONCILE)
    reviewed = reconciling.needs_review(reason="reconcile unresolved", attempt=unknown)
    store.save_submission(reviewed)
    current_rows = store.list_submissions_for_plan(source_id)
    prefix_row = _reconcile_prefix(current_rows[0])
    assert before_plan.to_public() == store.get_plan(source_id).to_public()
    assert before_listings == store.list_listings_for_plan(source_id)
    assert [a.to_public() for a in before_rows[0].attempts] == [a.to_public() for a in prefix_row.attempts]
    import pytest
    from commerce_ops.application.contracts import ConflictError, PermissionDeniedError
    from commerce_ops.application.channel.services import ChannelCommandService
    from commerce_ops.application.channel.payload import ComposedPlanPayloads
    child_id = prepared["plan"].plan_id
    preview = recovery.preview(admin, child_id)
    assert preview["source_reconcile_only"] and not preview["source_changed_since_draft"]
    assert preview["source_fingerprint"] != preview["original_source_fingerprint"]
    confirmation = {"expected_source_fingerprint": preview["source_fingerprint"],
                    "manual_not_found": True, "duplicate_risk_acknowledged": True, "reason": "approved once"}
    with pytest.raises(ConflictError):
        recovery.validate_confirmation(admin, child_id, {**confirmation, "expected_source_fingerprint": preview["original_source_fingerprint"]})
    for field in ("manual_not_found", "duplicate_risk_acknowledged"):
        with pytest.raises(PermissionDeniedError):
            recovery.validate_confirmation(admin, child_id, {**confirmation, field: False})
    for context in (replace(admin, source=Source.WEB), replace(admin, actor="machine:synthetic")):
        if not context.actor.startswith("machine:"):
            assert recovery.preview(context, child_id)["source_changed_since_draft"]
        with pytest.raises((ConflictError, PermissionDeniedError)):
            recovery.validate_confirmation(context, child_id, confirmation)
    recovery.validate_confirmation(admin, child_id, confirmation)
    child = replace(store.get_plan(child_id), validation=source.validation)
    store.save_plan(child, expected_status=helpers.ListingPlanStatus.DRAFT)
    commands = ChannelCommandService(store=store, write_gate=Gate())
    if failure == "source_race":
        original_commit = store.confirm_publish_recovery
        def racing_commit(self, **kwargs):
            listing = store.list_listings_for_plan(source_id)[0]
            store.save_listing(replace(listing, external_listing_id="remote-found"))
            return original_commit(**kwargs)
        monkeypatch.setattr(type(store), "confirm_publish_recovery", racing_commit)
    if failure == "gate":
        def deny(*args):
            raise PermissionDeniedError("synthetic maintenance")
        monkeypatch.setattr(Gate, "require_write_allowed_in_transaction", deny)
    if failure == "audit":
        from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
        def audit_fail(*args):
            raise RuntimeError("synthetic audit failure")
        monkeypatch.setattr(SQLiteAuditEventRepository, "append_locked", audit_fail)
    if failure:
        with pytest.raises((ConflictError, PermissionDeniedError, RuntimeError)):
            commands.confirm_plan(admin, plan_id=child_id,
                payloads=ComposedPlanPayloads.single({"category_id": "cat", "price_clp": 10990}),
                recovery_confirmation=confirmation, at=helpers.t(55))
        assert store.get_plan(child_id).status is helpers.ListingPlanStatus.DRAFT
        assert store.list_submissions_for_plan(child_id) == ()
        assert store.list_listings_for_plan(child_id) == ()
        assert store.get_publish_recovery(child_id)["confirmed_at"] is None
        return
    result = commands.confirm_plan(admin, plan_id=child_id,
        payloads=ComposedPlanPayloads.single({"category_id": "cat", "price_clp": 10990}),
        recovery_confirmation=confirmation, at=helpers.t(55))
    assert store.get_plan(child_id).status is helpers.ListingPlanStatus.CONFIRMED
    metadata = store.get_publish_recovery(child_id)
    assert metadata["source_fingerprint"] == preview["original_source_fingerprint"]
    assert store.get_submission(failed.submission_id) == current_rows[0]
    assert len(store.list_submissions_for_plan(child_id)) == 1
    # Repeating the same confirmation cannot queue another channel request.
    try:
        commands.confirm_plan(admin, plan_id=child_id,
            payloads=ComposedPlanPayloads.single({"category_id": "cat", "price_clp": 10990}),
            recovery_confirmation=confirmation, at=helpers.t(56))
    except (ConflictError, helpers.InvalidStateError):
        pass
    assert len(store.list_submissions_for_plan(child_id)) == 1


def test_refresh_prefix_accepts_only_one_trailing_unknown_reconcile():
    original = make_submission(
        submission_id="sub-refresh", listing_key="listing-refresh", plan_id="plan-refresh",
        status=SubmissionStatus.FAILED,
        attempts=(make_send_attempt("sub-refresh", outcome="failed"),),
    )
    reconcile = replace(make_send_attempt("sub-refresh", sequence=2, outcome="unknown", sec=50),
                        kind=AttemptKind.RECONCILE)
    current = replace(original, status=SubmissionStatus.NEEDS_REVIEW,
                      attempts=original.attempts + (reconcile,), updated_at=reconcile.finished_at,
                      needs_review_reason="unknown reconcile")
    prefix = _reconcile_prefix(current)
    assert prefix is not None
    assert prefix.status is SubmissionStatus.FAILED
    assert prefix.attempts == original.attempts
    assert prefix.updated_at == original.attempts[-1].finished_at

    extra_attempt = replace(reconcile, attempt_id="att-sub-refresh-3", sequence=3)
    extra = replace(current, attempts=current.attempts + (extra_attempt,))
    assert _reconcile_prefix(extra) is None
    assert _reconcile_prefix(original) is None
    for outcome in ("succeeded", "unknown"):
        altered = replace(current, attempts=(make_send_attempt("sub-refresh", outcome=outcome), reconcile))
        assert _reconcile_prefix(altered) is None


@pytest.mark.parametrize("drift", ["plan", "payload", "external", "members", "extra_reconcile", "web", "publisher", "missing"])
def test_source_binding_proof_rejects_unrelated_drift(drift):
    import test_channel_sqlite_repository as h
    from commerce_ops.application.channel.paris_publish_recovery import _fingerprint, _source_binding_matches
    from commerce_ops.application.contracts import Role, Source, capabilities_for_role
    original = make_submission(status=SubmissionStatus.FAILED,
        attempts=(make_send_attempt("sub-1", outcome="failed"),))
    plan = h.validated_plan()
    listing = h.make_listing(listing_key=original.listing_key)
    selected = [original.submission_id]
    fingerprint = _fingerprint(plan, [original], [listing], selected)
    reconcile = replace(make_send_attempt(original.submission_id, sequence=2, outcome="unknown", sec=50), kind=AttemptKind.RECONCILE)
    row = replace(original, status=SubmissionStatus.NEEDS_REVIEW, attempts=original.attempts+(reconcile,), needs_review_reason="unresolved")
    context = replace(h._command_context(role=Role.ADMIN), source=Source.CLI)
    assert _source_binding_matches(plan, [row], [listing], selected, fingerprint, context=context)
    rows = [row]
    if drift == "plan": plan = replace(plan, content=replace(plan.content, title="changed title"))
    if drift == "payload": rows = [replace(row, payload=h.make_payload({"changed": True}))]
    if drift == "external": listing = replace(listing, external_listing_id="found")
    if drift == "members": listing = replace(listing, members=(replace(listing.members[0], internal_sku="SKU-other"),))
    if drift == "extra_reconcile": rows = [replace(row, attempts=row.attempts+(replace(reconcile, attempt_id="third", sequence=3),))]
    if drift == "web": context = replace(context, source=Source.WEB)
    if drift == "publisher": context = replace(context, capabilities=capabilities_for_role(Role.PUBLISHER))
    if drift == "missing": rows = []
    assert not _source_binding_matches(plan, rows, [listing], selected, fingerprint, context=context)
