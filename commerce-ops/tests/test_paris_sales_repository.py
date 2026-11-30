from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.paris_sales_migration import PARIS_SALES_MIGRATION
from commerce_ops.infrastructure.sqlite.paris_sales_repository import SQLiteParisSalesRepository


class _AllowGate:
    def require_write_allowed_in_transaction(self, context, capability, conn):
        assert capability == "sales.sync"
        assert context is not None


class _DenyGate:
    def require_write_allowed_in_transaction(self, _context, _capability, _conn):
        raise PermissionDeniedError("denied")


@pytest.fixture
def repository(tmp_path):
    database = SQLiteDatabase(tmp_path / "paris-sales.sqlite")
    conn = database.connect()
    try:
        conn.execute("CREATE TABLE channel_accounts(channel_account_key TEXT PRIMARY KEY) STRICT")
        conn.execute("INSERT INTO channel_accounts(channel_account_key) VALUES('paris-demo')")
        for statement in PARIS_SALES_MIGRATION:
            conn.execute(statement)
    finally:
        conn.close()
    return database, SQLiteParisSalesRepository(database)


def _row(*, updated="2026-11-30T10:00:00Z", name="Synthetic product"):
    return {
        "origin_order_number": "origin-demo",
        "suborder_number": "suborder-demo",
        "remote_suborder_id": "remote-suborder-demo",
        "bocbol_order_id": "bocbol-demo",
        "status_raw": 8,
        "status_source": "legacy_v1",
        "status_category": "needs_action",
        "status_name": "ready_to_ship",
        "status_description": "Synthetic status",
        "dispatch_date": "2026-12-01",
        "effective_dispatch_date": None,
        "effective_manifest_date": None,
        "created_at": "2026-11-29T10:00:00Z",
        "updated_at": updated,
        "fulfillment_items": [{"item_id": "item-demo", "quantity": 1, "name": name}],
    }


def _save(repo, rows, *, state=None, gate=None):
    repo.upsert_suborders(
        "paris-demo", rows, datetime(2026, 11, 30, 11, tzinfo=timezone.utc),
        context=object(), write_gate=gate or _AllowGate(), sync_state=state,
    )


def test_page_and_cursor_commit_in_one_transaction(repository):
    _database, repo = repository
    _save(repo, [_row()], state={"status":"running","next_offset":1,"window_total":2,
                                "window_end":"2026-11-30T11:00:00Z"})

    page = repo.list_suborders("paris-demo")
    state = repo.get_sync_state("paris-demo")
    assert page["total"] == 1
    assert page["items"][0]["status_category"] == "needs_action"
    assert page["items"][0]["status_name"] == "ready_to_ship"
    assert page["items"][0]["fulfillment_items"][0]["quantity"] == 1
    assert state["next_offset"] == 1 and state["window_total"] == 2

    # A state validation failure after the row INSERT must roll back both writes.
    with pytest.raises(InvalidArgumentError):
        _save(repo, [_row(name="must rollback")], state={"status":"not-a-state","next_offset":2})
    assert repo.get_sync_state("paris-demo")["next_offset"] == 1
    assert repo.list_suborders("paris-demo")["items"][0]["fulfillment_items"][0]["name"] == "Synthetic product"


def test_write_gate_rejection_writes_neither_rows_nor_cursor(repository):
    _database, repo = repository
    with pytest.raises(PermissionDeniedError):
        _save(repo, [_row()], state={"status":"running","next_offset":1}, gate=_DenyGate())
    assert repo.list_suborders("paris-demo")["total"] == 0
    assert repo.get_sync_state("paris-demo") is None


def test_replay_is_idempotent_and_older_update_cannot_overwrite_newer(repository):
    _database, repo = repository
    context = object()
    _save(repo, [_row(updated="2026-11-30T10:00:00Z")])
    _save(repo, [_row(updated="2026-11-30T10:00:00Z")])
    _save(repo, [_row(updated="2026-11-30T09:00:00Z",name="stale")])

    page = repo.list_suborders("paris-demo")
    assert page["total"] == 1
    assert page["items"][0]["fulfillment_items"][0]["name"] == "Synthetic product"
    assert page["items"][0]["updated_at"] == "2026-11-30T10:00:00Z"


def test_invalid_item_projection_is_rejected_before_any_insert(repository):
    _database, repo = repository
    invalid = _row()
    invalid["fulfillment_items"] = {"not":"an array"}
    with pytest.raises(InvalidArgumentError):
        _save(repo, [_row(),invalid], state={"status":"running","next_offset":2})
    assert repo.list_suborders("paris-demo")["total"] == 0
    assert repo.get_sync_state("paris-demo") is None
