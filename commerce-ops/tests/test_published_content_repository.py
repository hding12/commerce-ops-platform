import json
from datetime import datetime, timezone

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidStateError
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.published_content_migration import PUBLISHED_CONTENT_MIGRATION
from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository


class Gate:
    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert operation == "channel.write"


def setup(tmp_path):
    db = SQLiteDatabase(tmp_path / "published-content.sqlite")
    db.migrate()
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.MERCADO_LIBRE, "acct", "Synthetic", "fake-ref", ChannelAccountStatus.ENABLED))
    conn = db.connect()
    try:
        with db.transaction(conn):
            for statement in PUBLISHED_CONTENT_MIGRATION: conn.execute(statement)
    finally: conn.close()
    return db, SQLitePublishedContentRepository(db)


def ctx(actor, key):
    return ExecutionContext(actor, Source.WEB, frozenset({Capability.READ, Capability.PRODUCT_WRITE, Capability.CHANNEL_PUBLISH}), idempotency_key=key)


def plan(pid, content_identity):
    return {"plan_id": pid, "account_key": "acct", "status": "PREVIEW", "version": 1,
        "created_at": "2026-10-13T00:00:00+00:00", "expires_at": "2026-10-14T00:00:00+00:00", "reason": "synthetic",
        "rows": [{"row_id": pid + "-row", "item_id": "MLC1", "field": "description", "content_identity": content_identity,
            "before": "old", "after": "new", "fingerprint": "a" * 64, "status": "READY", "affected_item_ids": ["MLC1"]}]}


def test_persists_plan_audit_cas_and_unknown_lock(tmp_path):
    db, repo = setup(tmp_path); gate = Gate(); editor = ctx("editor", "preview-key")
    draft = plan("plan-1", "description:MLC1")
    saved = repo.save_preview(editor, draft, fingerprint="a" * 64, write_gate=gate)
    assert repo.get_plan("plan-1") == saved
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM published_content_audit WHERE action='preview_row'").fetchone()[0] == 1
    finally: conn.close()
    try:
        repo.confirm_plan(ctx("publisher", "confirm-key"), "plan-1", expected_version=99, fingerprint="b" * 64, now="2026-10-13T00:00:00+00:00", write_gate=gate)
        assert False, "stale version must fail"
    except Exception as exc:
        assert getattr(exc, "details", {}).get("reason") == "version_conflict"
    repo.confirm_plan(ctx("publisher", "confirm-key"), "plan-1", expected_version=1, fingerprint="b" * 64, now="2026-10-13T00:00:00+00:00", write_gate=gate)
    claim = repo.claim_next(ctx("publisher", "confirm-key"), "plan-1", write_gate=gate)
    assert claim["row"]["status"] == "SENDING"
    repo.finish_row(ctx("publisher", "confirm-key"), "plan-1", "plan-1-row", status="UNKNOWN", reason="timeout", observed={"matches": False, "observed": {"fingerprint": "f" * 64, "observed_at": "2026-10-13T00:01:00+00:00", "description": "still old"}}, now="2026-10-13T00:01:00+00:00", release_lock=False, write_gate=gate)
    # The outstanding identity remains durably reserved for reconciliation.
    conn = db.connect()
    try:
        lock = conn.execute("SELECT state,content_identity FROM published_content_locks").fetchone()
        assert tuple(lock) == ("UNKNOWN", "description:MLC1")
        details = conn.execute("SELECT details_json FROM published_content_audit WHERE action='result'").fetchone()[0]
        recorded = json.loads(details)
        assert recorded["reason"] == "timeout"
        assert recorded["observed_fingerprint"] == "f" * 64
        assert recorded["observed"]["description"] == "still old"
    finally: conn.close()


def test_idempotency_key_reuse_with_changed_payload_conflicts(tmp_path):
    _, repo = setup(tmp_path); gate = Gate(); editor = ctx("editor", "same")
    repo.save_preview(editor, plan("plan-a", "description:MLC1"), fingerprint="a" * 64, write_gate=gate)
    try:
        repo.save_preview(editor, plan("plan-b", "description:MLC1"), fingerprint="b" * 64, write_gate=gate)
        assert False, "reused key with a new request must fail"
    except Exception as exc:
        assert getattr(exc, "details", {}).get("reason") == "idempotency_conflict"


def test_execution_guard_serializes_same_plan(tmp_path):
    import pytest
    from commerce_ops.application.contracts.errors import ConflictError
    _, repo = setup(tmp_path)
    with repo.execution_guard("same-plan"):
        with pytest.raises(ConflictError) as exc:
            with repo.execution_guard("same-plan"):
                pass
    assert exc.value.details["reason"] == "execution_in_progress"


def test_unchanged_plan_can_be_confirmed_without_creating_claim(tmp_path):
    _, repo = setup(tmp_path); gate = Gate(); editor = ctx("editor", "preview-unchanged")
    draft = plan("plan-unchanged", "description:MLC1")
    draft["rows"][0]["status"] = "UNCHANGED"
    repo.save_preview(editor, draft, fingerprint="a" * 64, write_gate=gate)
    try:
        repo.confirm_plan(ctx("publisher", "confirm-unchanged"), "plan-unchanged", expected_version=1, fingerprint="b" * 64, now="2026-10-13T00:00:00+00:00", write_gate=gate)
        assert False, "unchanged plans have no confirmable rows"
    except InvalidStateError as exc:
        assert exc.details["reason"] == "no_ready_rows"
