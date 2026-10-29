from __future__ import annotations

import json

import pytest

from commerce_ops.application.contracts import ExecutionContext, Source, Capability
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.channel.paris_content_recovery import ParisContentRecoveryService
from test_paris_content import _admin_context, _integrated_service


def _cli_context(key=None):
    return ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE, Capability.CHANNEL_PUBLISH, Capability.ADMIN}),
        idempotency_key=key)


def _make_old_unknown(tmp_path):
    service, _legacy, gateway, db = _integrated_service(tmp_path)
    read = service.read(_admin_context(), "acct", "listing-1")
    preview = service.preview(_admin_context("old-preview"), "acct", "listing-1",
        expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
        reason="Original content update", changes={"title": "Target title"})
    conn = db.connect()
    try:
        plan = json.loads(conn.execute("SELECT plan_json FROM published_content_plans WHERE plan_id=?", (preview["plan_id"],)).fetchone()[0])
        row = plan["rows"][0]
        row.pop("transport", None); row.pop("bff_fingerprint", None); row.pop("bff_patch_document", None)
        row["remote_snapshot"] = gateway.current
        conn.execute("UPDATE published_content_plans SET plan_json=? WHERE plan_id=?", (json.dumps(plan), preview["plan_id"]))
    finally:
        conn.close()
    gateway.fail_write = True
    unknown = service.confirm(_admin_context("old-confirm"), "acct", preview["plan_id"], expected_version=1)
    assert unknown["rows"][0]["status"] == "UNKNOWN"
    gateway.fail_write = False
    return service, gateway, db, preview["plan_id"]


def test_manual_recovery_preview_is_cli_only_and_does_not_accept_new_changes(tmp_path):
    service, gateway, db, plan_id = _make_old_unknown(tmp_path)
    recovery = ParisContentRecoveryService(content_service=service)
    current = service.get(_admin_context(), "acct", plan_id)
    preview = recovery.preview(_cli_context("manual-preview"), "acct", plan_id,
        expected_version=current["version"], reason="Operator approved one recovery attempt")
    assert preview["manual_recovery"]["status"] == "PREVIEW"
    assert preview["manual_recovery"]["transport"] == "bff"
    assert gateway.writes == 1
    replay = recovery.preview(_cli_context("manual-preview"), "acct", plan_id,
        expected_version=current["version"], reason="Operator approved one recovery attempt")
    assert replay["manual_recovery"]["recovery_id"] == preview["manual_recovery"]["recovery_id"]
    with pytest.raises(ConflictError):
        recovery.preview(_cli_context("manual-preview"), "acct", plan_id,
            expected_version=current["version"], reason="Changed request")
    with pytest.raises(InvalidArgumentError):
        recovery.preview(_admin_context("not-cli"), "acct", plan_id,
            expected_version=preview["version"], reason="Not an Admin CLI context")
    with pytest.raises(PermissionDeniedError):
        recovery.preview(ExecutionContext(actor="viewer", source=Source.CLI,
            capabilities=frozenset({Capability.READ}), idempotency_key="viewer-preview"), "acct", plan_id,
            expected_version=preview["version"], reason="Not an Admin")
    class DeniedGate:
        def require_write_allowed(self, *_):
            raise PermissionDeniedError("maintenance read only", details={"reason": "maintenance_read_only"})
        def require_write_allowed_in_transaction(self, *_):
            raise PermissionDeniedError("maintenance read only", details={"reason": "maintenance_read_only"})
    service._gate = DeniedGate()
    with pytest.raises(PermissionDeniedError):
        recovery.preview(_cli_context("maintenance-denied"), "acct", plan_id,
            expected_version=preview["version"], reason="Maintenance gate")
    with pytest.raises(InvalidArgumentError):
        recovery.preview(_cli_context("manual-new-changes"), "acct", plan_id,
            expected_version=preview["version"], reason="No arbitrary changes", changes={"title": "Injected"})


def test_manual_recovery_claim_writes_once_keeps_original_unknown_lock_and_old_reconcile_readonly(tmp_path):
    service, gateway, db, plan_id = _make_old_unknown(tmp_path)
    before = service._store.get_plan(plan_id)["rows"][0]
    recovery = ParisContentRecoveryService(content_service=service)
    current = service.get(_admin_context(), "acct", plan_id)
    preview = recovery.preview(_cli_context("manual-preview"), "acct", plan_id,
        expected_version=current["version"], reason="One deliberate recovery")
    result = recovery.confirm(_cli_context("manual-confirm"), "acct", plan_id,
        expected_version=preview["version"], accept_unknown_risk=True, reason="I accept the delayed original write risk")
    assert result["manual_recovery"]["status"] == "SUCCEEDED"
    assert "bff_patch_document" not in result["manual_recovery"] and "remote_snapshot" not in result["manual_recovery"]
    assert "patch_document" not in result["rows"][0] and "changes" not in result["rows"][0]
    assert gateway.writes == 2
    replay = recovery.confirm(_cli_context("manual-confirm"), "acct", plan_id,
        expected_version=preview["version"], accept_unknown_risk=True, reason="I accept the delayed original write risk")
    assert replay["manual_recovery"]["status"] == "SUCCEEDED" and gateway.writes == 2
    with pytest.raises(ConflictError):
        recovery.confirm(_cli_context("manual-confirm"), "acct", plan_id,
            expected_version=preview["version"], accept_unknown_risk=False, reason="Changed replay request")
    with pytest.raises(ConflictError):
        recovery.confirm(_cli_context("different-confirm-key"), "acct", plan_id,
            expected_version=preview["version"], accept_unknown_risk=True, reason="No second attempt")
    gateway.paris_content_update_verify = lambda *_: pytest.fail("original reconcile must not infer success")
    original = service.reconcile(_admin_context("old-reconcile"), "acct", plan_id)
    assert original["rows"][0]["status"] == "UNKNOWN" and gateway.writes == 2
    conn = db.connect()
    try:
        lock = conn.execute("SELECT plan_id,row_id,state FROM published_content_locks WHERE content_identity=?", (f"paris-description:{gateway.current['id']}",)).fetchone()
        assert lock is not None and lock[0] == plan_id and lock[2] == "UNKNOWN"
        audit = conn.execute("SELECT COUNT(*) FROM published_content_audit WHERE plan_id=? AND action LIKE 'manual_recovery_%'", (plan_id,)).fetchone()[0]
        assert audit >= 3
        row = json.loads(conn.execute("SELECT plan_json FROM published_content_plans WHERE plan_id=?", (plan_id,)).fetchone()[0])["rows"][0]
        assert row["status"] == "UNKNOWN"
        assert "manual_recovery" not in row
        assert row == before
    finally:
        conn.close()


def test_claim_interruption_and_unknown_reconcile_never_patch_again(tmp_path):
    service, gateway, db, plan_id = _make_old_unknown(tmp_path)
    recovery = ParisContentRecoveryService(content_service=service)
    current = service.get(_admin_context(), "acct", plan_id)
    preview = recovery.preview(_cli_context("manual-preview"), "acct", plan_id,
        expected_version=current["version"], reason="One deliberate recovery")
    gateway.paris_content_update_write = lambda *_: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        recovery.confirm(_cli_context("manual-interrupted"), "acct", plan_id,
            expected_version=preview["version"], accept_unknown_risk=True, reason="Accept delayed request")
    assert service._store.get_plan(plan_id)["manual_recovery"]["status"] == "SENDING"
    replay = recovery.confirm(_cli_context("manual-interrupted"), "acct", plan_id,
        expected_version=preview["version"], accept_unknown_risk=True, reason="Accept delayed request")
    assert replay["manual_recovery"]["status"] == "SENDING"
    with pytest.raises(ConflictError):
        recovery.confirm(_cli_context("manual-second-key"), "acct", plan_id,
            expected_version=preview["version"], accept_unknown_risk=True, reason="Second attempt")
    assert gateway.writes == 1
    calls = []
    gateway.paris_content_update_verify = lambda *_: (calls.append(1) or {"matches": False})
    result = recovery.reconcile(_cli_context(), "acct", plan_id)
    assert result["manual_recovery"]["status"] == "UNKNOWN"
    assert calls == [1] and gateway.writes == 1
    assert service._store.get_plan(plan_id)["rows"][0]["status"] == "UNKNOWN"


def test_reconcile_skips_verification_after_local_binding_changes(tmp_path):
    service, gateway, _db, plan_id = _make_old_unknown(tmp_path)
    recovery = ParisContentRecoveryService(content_service=service)
    current = service.get(_admin_context(), "acct", plan_id)
    preview = recovery.preview(_cli_context("manual-preview"), "acct", plan_id,
        expected_version=current["version"], reason="One deliberate recovery")
    gateway.paris_content_update_write = lambda *_: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        recovery.confirm(_cli_context("manual-interrupted"), "acct", plan_id,
            expected_version=preview["version"], accept_unknown_risk=True, reason="Accept delayed request")
    calls = []
    gateway.paris_content_update_verify = lambda *_: (calls.append(1) or {"matches": True})
    listing = service._query.get_listing(None, "acct", "listing-1")
    listing.external_listing_id = "different-product"
    result = recovery.reconcile(_cli_context(), "acct", plan_id)
    assert result["manual_recovery"]["status"] == "SENDING"
    assert not calls and gateway.writes == 1


def test_manual_recovery_bff_drift_is_zero_write_and_media_metadata_diff_remains_unknown(tmp_path):
    service, gateway, _db, plan_id = _make_old_unknown(tmp_path)
    recovery = ParisContentRecoveryService(content_service=service)
    current = service.get(_admin_context(), "acct", plan_id)
    preview = recovery.preview(_cli_context("manual-preview"), "acct", plan_id,
        expected_version=current["version"], reason="One deliberate recovery")
    original_read = gateway.paris_content_update_read
    def drift(account, listing):
        result = original_read(account, listing)
        result["bff_document"]["variants"][0]["medias"][0]["name"] = "normalized by BFF"
        result["bff_fingerprint"] = "0" * 64
        return result
    gateway.paris_content_update_read = drift
    result = recovery.confirm(_cli_context("manual-confirm"), "acct", plan_id,
        expected_version=preview["version"], accept_unknown_risk=True, reason="One recovery")
    assert result["manual_recovery"]["status"] == "STALE"
    assert gateway.writes == 1
    replay = recovery.confirm(_cli_context("manual-confirm"), "acct", plan_id,
        expected_version=preview["version"], accept_unknown_risk=True, reason="One recovery")
    assert replay["manual_recovery"]["status"] == "STALE" and gateway.writes == 1


def test_manual_recovery_expiry_and_failed_claim_do_not_release_original_lock(tmp_path):
    service, gateway, db, plan_id = _make_old_unknown(tmp_path)
    recovery = ParisContentRecoveryService(content_service=service)
    current = service.get(_admin_context(), "acct", plan_id)
    preview = recovery.preview(_cli_context("manual-preview"), "acct", plan_id,
        expected_version=current["version"], reason="One deliberate recovery")
    stored = service._store.get_plan(plan_id)
    stored["manual_recovery"]["expires_at"] = "2000-01-01T00:00:00+00:00"
    conn = db.connect()
    try:
        conn.execute("UPDATE published_content_plans SET plan_json=? WHERE plan_id=?", (json.dumps(stored), plan_id))
    finally:
        conn.close()
    with pytest.raises(InvalidStateError):
        recovery.confirm(_cli_context("manual-expired"), "acct", plan_id,
            expected_version=preview["version"], accept_unknown_risk=True, reason="Expired attempt")
    assert gateway.writes == 1
