import json
from datetime import timezone, datetime

import pytest

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite.catalog_classification import CatalogCategory, SQLiteCatalogClassificationStore, request_fingerprint
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


class FailingAudit:
    def append_locked(self, conn, event):
        raise RuntimeError("synthetic audit failure")


def _db(tmp_path):
    db = SQLiteDatabase(tmp_path / "catalog.db")
    db.migrate()
    return db


def _event(ctx, event_id="evt-test", change_summary=None):
    return AuditEvent.from_context(ctx, event_id=event_id, action="catalog.classification.assign", object_type="catalog.classification", object_id="batch", result=AuditResult.SUCCESS, change_summary=change_summary, occurred_at=datetime.now(timezone.utc))


def test_assignment_is_atomic_and_idempotent(tmp_path):
    db = _db(tmp_path)
    store = SQLiteCatalogClassificationStore(db)
    ctx = ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}), idempotency_key="k1")
    updates = ({"product_key": "p1", "category_id": "floor-mats", "expected_version": 0},)
    payload = {"items": [], "replayed": False}
    result, replayed = store.apply_assignments(updates=updates, operation="catalog.classification.assign", idempotency_key="k1", fingerprint=request_fingerprint(updates), event=_event(ctx, change_summary={"updates": [{"product_key": "p1", "category_id": "floor-mats", "expected_version": 0}]}), response=payload, occurred_at=datetime.now(timezone.utc))
    assert not replayed and result["items"][0]["category_path"] == ["home-textiles", "floor-mats"]
    result2, replayed2 = store.apply_assignments(updates=updates, operation="catalog.classification.assign", idempotency_key="k1", fingerprint=request_fingerprint(updates), event=_event(ctx, "evt-other"), response={"items": []}, occurred_at=datetime.now(timezone.utc))
    assert replayed2 and result2 == result

    audit = db.connect().execute(
        "SELECT change_summary FROM audit_events WHERE action = ? ORDER BY occurred_at",
        ("catalog.classification.assign",),
    ).fetchall()
    assert len(audit) == 1
    summary = json.loads(audit[0][0])
    assert summary["updates"] == [{"product_key": "p1", "category_id": "floor-mats", "expected_version": 0}]


def test_audit_failure_rolls_back_assignment(tmp_path):
    db = _db(tmp_path)
    store = SQLiteCatalogClassificationStore(db, FailingAudit())
    ctx = ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}), idempotency_key="k1")
    with pytest.raises(RuntimeError):
        store.apply_assignments(updates=({"product_key": "p1", "category_id": "floor-mats", "expected_version": 0},), operation="catalog.classification.assign", idempotency_key="k1", fingerprint=request_fingerprint({"p": 1}), event=_event(ctx), response={"items": []}, occurred_at=datetime.now(timezone.utc))
    _, _, assignments = store.snapshot(("p1",))
    assert assignments == {}


def test_batch_cas_conflict_rolls_back_every_assignment(tmp_path):
    db = _db(tmp_path)
    store = SQLiteCatalogClassificationStore(db)
    ctx = ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}), idempotency_key="k1")
    first = {"product_key": "p1", "category_id": "floor-mats", "expected_version": 0}
    store.apply_assignments(updates=(first,), operation="catalog.classification.assign", idempotency_key="first", fingerprint=request_fingerprint(first), event=_event(ctx), response={"items": []}, occurred_at=datetime.now(timezone.utc))
    batch = (
        {"product_key": "p1", "category_id": "home-textiles", "expected_version": 1},
        {"product_key": "p2", "category_id": "floor-mats", "expected_version": 1},
    )
    with pytest.raises(ConflictError):
        store.apply_assignments(updates=batch, operation="catalog.classification.assign", idempotency_key="batch", fingerprint=request_fingerprint(batch), event=_event(ctx), response={"items": []}, occurred_at=datetime.now(timezone.utc))
    _, _, assignments = store.snapshot(("p1", "p2"))
    assert assignments["p1"].category_id == "floor-mats"
    assert assignments["p1"].classification_version == 1
    assert "p2" not in assignments


def test_classification_does_not_touch_revision_or_sku_tables(tmp_path):
    db = _db(tmp_path)
    store = SQLiteCatalogClassificationStore(db)
    conn = db.connect()
    try:
        tables = ("product_revisions", "sku_counters", "sku_product_allocations", "sku_assignments")
        before = {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables}
    finally:
        conn.close()
    ctx = ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}), idempotency_key="revision-independent")
    store.apply_assignments(updates=({"product_key": "p1", "category_id": "floor-mats", "expected_version": 0},), operation="catalog.classification.assign", idempotency_key="revision-independent", fingerprint=request_fingerprint({"p": 1}), event=_event(ctx), response={"items": []}, occurred_at=datetime.now(timezone.utc))
    conn = db.connect()
    try:
        after = {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables}
    finally:
        conn.close()
    assert after == before


@pytest.mark.parametrize(
    ("category", "key"),
    [
        (CatalogCategory("home-textiles", "floor-mats", "家居家纺", 0), "cycle"),
        (CatalogCategory("duplicate-label", "clothing", "女士服装", 99), "duplicate"),
        (CatalogCategory("too-deep", "girls-cropped-tops", "过深", 99), "depth"),
    ],
)
def test_category_tree_rejects_cycle_depth_and_duplicate_sibling(category, key, tmp_path):
    db = _db(tmp_path)
    store = SQLiteCatalogClassificationStore(db)
    ctx = ExecutionContext(actor="admin", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE, Capability.ADMIN}), idempotency_key=key)
    with pytest.raises(InvalidArgumentError):
        store.update_category(category=category, expected_taxonomy_version=1, operation="catalog.category.update", idempotency_key=key, fingerprint=request_fingerprint(category.to_public()), event=_event(ctx), response={"categories": []}, occurred_at=datetime.now(timezone.utc))


def test_category_update_response_contains_new_tree(tmp_path):
    db = _db(tmp_path)
    store = SQLiteCatalogClassificationStore(db)
    ctx = ExecutionContext(actor="admin", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE, Capability.ADMIN}), idempotency_key="cat-1")
    category = CatalogCategory("new-category", "clothing", "新品类", 99)
    response, replayed = store.update_category(category=category, expected_taxonomy_version=1, operation="catalog.category.update", idempotency_key="cat-1", fingerprint=request_fingerprint(category.to_public()), event=AuditEvent.from_context(ctx, event_id="evt-category", action="catalog.category.update", object_type="catalog.category", object_id="new-category", result=AuditResult.SUCCESS, occurred_at=datetime.now(timezone.utc)), response={"taxonomy_version": 2, "categories": []}, occurred_at=datetime.now(timezone.utc))
    assert not replayed
    assert any(item["category_id"] == "new-category" for item in response["categories"])
    later = CatalogCategory("later-category", "clothing", "后续类目", 100)
    store.update_category(category=later, expected_taxonomy_version=2, operation="catalog.category.update", idempotency_key="cat-2", fingerprint=request_fingerprint(later.to_public()), event=AuditEvent.from_context(ctx, event_id="evt-category-2", action="catalog.category.update", object_type="catalog.category", object_id="later-category", result=AuditResult.SUCCESS, occurred_at=datetime.now(timezone.utc)), response={"taxonomy_version": 3, "categories": []}, occurred_at=datetime.now(timezone.utc))
    replay, replayed = store.update_category(category=category, expected_taxonomy_version=1, operation="catalog.category.update", idempotency_key="cat-1", fingerprint=request_fingerprint(category.to_public()), event=AuditEvent.from_context(ctx, event_id="evt-category-replay", action="catalog.category.update", object_type="catalog.category", object_id="new-category", result=AuditResult.SUCCESS, occurred_at=datetime.now(timezone.utc)), response={"taxonomy_version": 2, "categories": []}, occurred_at=datetime.now(timezone.utc))
    assert replayed and any(item["category_id"] == "new-category" for item in replay["categories"])
