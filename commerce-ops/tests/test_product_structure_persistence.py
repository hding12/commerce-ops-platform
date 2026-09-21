from datetime import datetime, timezone
import sqlite3

import pytest
from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import (
    Capability, ExecutionContext, MutationJournalRecord, MutationStatus,
    RevisionMetadata, Source, StagedRevisionArtifact,
)
from commerce_ops.application.contracts.errors import ConfigurationError, ConflictError, InvalidArgumentError, InvalidStateError
from commerce_ops.application.mutation import MutationIntent, build_completion_audit_event
from commerce_ops.application.product import encode_sku_allocation_request
from commerce_ops.application.product.sku import (
    SkuAllocationRequest, SkuGenerationBasis, SkuVariantRequest,
)
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.mutation_uow import SQLiteMutationUnitOfWork
from commerce_ops.infrastructure.sqlite.sku_repository import (
    allocate_additions_in_transaction, allocate_batch_in_transaction, fetch_allocation_on_connection,
)


def _request(*, variant_id: str, variant_key: str, product_type_key: str = "shoes", size: str | None = None):
    return SkuAllocationRequest(
        product_id="p-1", product_key="product-1", product_type_key=product_type_key,
        category_code="CAL", variants=(SkuVariantRequest(
            variant_id=variant_id, variant_key=variant_key,
            basis=SkuGenerationBasis(style_key="style-a", style_code="STA", color="rojo", color_code="ROJ", size=size, size_code="42" if size else None),
        ),),
    )


def _context() -> ExecutionContext:
    return ExecutionContext(
        actor="alice", source=Source.WEB,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id="req-structure", idempotency_key="idem-structure",
    )


def _intent() -> MutationIntent:
    return MutationIntent(
        mutation_id="mut-structure", operation="product.structure.add", context=_context(),
        product_key="product-1", revision_id="rev-2", revision_number=2,
        parent_revision_id="rev-1", product_sha256="a" * 64,
        media_manifest_sha256="b" * 64, change_reason="add style", restored_from_revision_id=None,
    )


def _journal() -> MutationJournalRecord:
    now = datetime(2026, 9, 21, tzinfo=timezone.utc)
    return MutationJournalRecord(
        mutation_id="mut-structure", operation="product.structure.add", status=MutationStatus.PENDING,
        idempotency_key="idem-structure", payload_ref="stage-structure", created_at=now,
    )


def _artifact() -> StagedRevisionArtifact:
    return StagedRevisionArtifact(
        payload_ref="stage-structure", product_key="product-1", revision_id="rev-2",
        product_sha256="a" * 64, media_manifest_sha256="b" * 64,
    )


def _metadata(intent: MutationIntent, journal: MutationJournalRecord) -> RevisionMetadata:
    return RevisionMetadata(
        revision_id=intent.revision_id, product_key=intent.product_key,
        revision_number=intent.revision_number, parent_revision_id=intent.parent_revision_id,
        product_sha256=intent.product_sha256, media_manifest_sha256=intent.media_manifest_sha256,
        mutation_id=intent.mutation_id, changed_by=intent.context.actor,
        change_reason=intent.change_reason, restored_from_revision_id=None,
        created_at=journal.created_at,
    )


def _seed_existing(db: SQLiteDatabase) -> None:
    now = datetime(2026, 9, 21, tzinfo=timezone.utc)
    conn = db.connect()
    try:
        with db.transaction(conn):
            allocate_batch_in_transaction(conn, _request(variant_id="v-existing", variant_key="existing"), now)
            encoded = "2026-09-21T00:00:00.000000+00:00"
            conn.execute("INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key, payload_ref, created_at, updated_at, completed_at, needs_review_reason) VALUES ('mut-parent','product.apply','completed',NULL,'stage-parent',?,?,?,?)", (encoded, encoded, encoded, None))
            conn.execute("INSERT INTO product_revisions (revision_id, product_key, revision_number, parent_revision_id, product_sha256, media_manifest_sha256, mutation_id, changed_by, change_reason, restored_from_revision_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", ("rev-1", "product-1", 1, None, "a" * 64, "b" * 64, "mut-parent", "alice", "parent", None, encoded))
    finally:
        conn.close()


def _structure_pending(db: SQLiteDatabase):
    _seed_existing(db)
    uow = SQLiteMutationUnitOfWork(db)
    intent, journal = _intent(), _journal()
    request = _request(variant_id="v-new", variant_key="new", size="42")
    uow.create_structure_pending(intent, journal, _artifact(), request)
    return uow, intent, journal, request


def test_structure_append_reuses_existing_product_number(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.sqlite3")
    db.migrate()
    first = _request(variant_id="v-1", variant_key="v-a")
    second = _request(variant_id="v-2", variant_key="v-b", size="42")
    now = datetime(2026, 9, 21, tzinfo=timezone.utc)
    conn = db.connect()
    try:
        with db.transaction(conn):
            initial = allocate_batch_in_transaction(conn, first, now)
            appended = allocate_additions_in_transaction(conn, second, now.replace(second=10))
            cumulative = fetch_allocation_on_connection(conn, "product-1")
    finally:
        conn.close()
    assert initial.product_number == appended.product_number == 1
    assert appended.assignments[0].internal_sku.startswith("CAL-0001-")
    assert appended.assignments[0].variant_id == "v-2"
    assert cumulative is not None
    assert {item.assigned_at.second for item in cumulative.assignments} == {0, 10}


def test_structure_schema_is_immutable(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.sqlite3")
    db.migrate()
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute("INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key, payload_ref, created_at, updated_at, completed_at, needs_review_reason) VALUES ('m-1','product.structure.add','pending',NULL,'payload','2026-09-21T00:00:00.000000Z','2026-09-21T00:00:00.000000Z',NULL,NULL)")
            conn.execute("INSERT INTO mutation_intents (mutation_id, operation, actor, source, capabilities_json, request_id, idempotency_key, triggered_by, product_key, revision_id, revision_number, parent_revision_id, product_sha256, media_manifest_sha256, change_reason, restored_from_revision_id) VALUES ('m-1','product.structure.add','actor','web','[]',NULL,NULL,NULL,'product-1','r-1',2,'r-0',?,?,'x',NULL)", ("0" * 64, "0" * 64))
            conn.execute("INSERT INTO product_structure_intents (mutation_id, sku_request_json) VALUES ('m-1','{}')")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE product_structure_intents SET sku_request_json='{\"changed\":true}' WHERE mutation_id='m-1'")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM product_structure_intents WHERE mutation_id='m-1'")
            assert conn.execute("SELECT sku_request_json FROM product_structure_intents WHERE mutation_id='m-1'").fetchone()[0] == "{}"
    finally:
        conn.close()


def test_structure_uow_finalize_is_atomic_and_preserves_old_sku(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.sqlite3")
    db.migrate()
    uow, intent, journal, request = _structure_pending(db)
    completed_at = datetime(2026, 9, 21, 0, 0, 10, tzinfo=timezone.utc)
    completed, allocation = uow.finalize_structure_success(
        _metadata(intent, journal), build_completion_audit_event(intent, journal), completed_at
    )
    assert completed.status is MutationStatus.COMPLETED
    assert allocation.assignments[0].variant_id == "v-new"
    assert allocation.product_number == 1
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM sku_assignments").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM product_revisions").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM product_structure_intents").fetchone()[0] == 1
    finally:
        conn.close()


def test_structure_uow_recovery_fills_missing_sku_and_is_idempotent(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.sqlite3")
    db.migrate()
    uow, intent, journal, request = _structure_pending(db)
    metadata = _metadata(intent, journal)
    audit = build_completion_audit_event(intent, journal)
    completed_at = datetime(2026, 9, 21, 0, 0, 20, tzinfo=timezone.utc)
    resumed = uow.resume_success(metadata, audit, completed_at)
    assert resumed.status is MutationStatus.COMPLETED
    conn = db.connect()
    try:
        count_after_first = conn.execute("SELECT count(*) FROM sku_assignments").fetchone()[0]
    finally:
        conn.close()
    # Simulate a recovery retry after the first recovery committed.  The UoW
    # contract rejects non-pending rows, so retry is a safe no-op at the service
    # boundary and cannot duplicate assignments.
    with pytest.raises(InvalidStateError):
        uow.resume_success(metadata, audit, completed_at)
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM sku_assignments").fetchone()[0] == count_after_first
    finally:
        conn.close()


def test_structure_recovery_rejects_wrong_request_identity_and_partial_allocation(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.sqlite3")
    db.migrate()
    uow, intent, journal, request = _structure_pending(db)
    metadata, audit = _metadata(intent, journal), build_completion_audit_event(intent, journal)
    conn = db.connect()
    try:
        with db.transaction(conn):
            # The persisted request is immutable; tampering requires dropping its trigger
            # in a test-only database and must be detected by recovery's SKU identity checks.
            conn.execute("DROP TRIGGER product_structure_intents_no_update")
            conn.execute("UPDATE product_structure_intents SET sku_request_json = ? WHERE mutation_id = ?", ("{}", intent.mutation_id))
    finally:
        conn.close()
    with pytest.raises(ConfigurationError):
        uow.resume_success(metadata, audit, datetime(2026, 9, 21, 0, 0, 30, tzinfo=timezone.utc))

    db2 = SQLiteDatabase(tmp_path / "partial.sqlite3")
    db2.migrate()
    uow2, intent2, journal2, request2 = _structure_pending(db2)
    conn = db2.connect()
    try:
        with db2.transaction(conn):
            # Insert the requested new assignment with the wrong identity, leaving a
            # pending journal. Recovery must fail closed and retain pending evidence.
            conn.execute("INSERT INTO sku_assignments (internal_sku, product_id, variant_id, variant_key, variant_legacy_key, basis_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", ("CAL-0001-STA-ROJ-42", "p-1", "v-new", "wrong-key", 0, '{"color":"rojo","color_code":"ROJ","size":"42","size_code":"42","style_code":"STA","style_key":"style-a"}', "2026-09-21T00:00:30.000000+00:00"))
    finally:
        conn.close()
    with pytest.raises(ConflictError):
        uow2.resume_success(_metadata(intent2, journal2), build_completion_audit_event(intent2, journal2), datetime(2026, 9, 21, 0, 0, 30, tzinfo=timezone.utc))


def test_structure_uow_rejects_wrong_operation_and_missing_intent(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.sqlite3")
    db.migrate()
    _seed_existing(db)
    uow = SQLiteMutationUnitOfWork(db)
    bad_intent = MutationIntent(
        mutation_id="mut-bad", operation="product.apply", context=_context(),
        product_key="product-1", revision_id="rev-2", revision_number=2,
        parent_revision_id="rev-1", product_sha256="a" * 64,
        media_manifest_sha256="b" * 64, change_reason="bad", restored_from_revision_id=None,
    )
    bad_journal = MutationJournalRecord(
        mutation_id="mut-bad", operation="product.apply", status=MutationStatus.PENDING,
        idempotency_key="idem-bad", payload_ref="stage-structure",
        created_at=datetime(2026, 9, 21, tzinfo=timezone.utc),
    )
    with pytest.raises(InvalidArgumentError):
        uow.create_structure_pending(bad_intent, bad_journal, _artifact(), _request(variant_id="v-bad", variant_key="bad", size="40"))

    db_apply = SQLiteDatabase(tmp_path / "apply-reject.sqlite3")
    db_apply.migrate()
    uow_apply, intent_apply, journal_apply, _ = _structure_pending(db_apply)
    with pytest.raises(ConflictError):
        uow_apply.finalize_product_success(
            _metadata(intent_apply, journal_apply),
            build_completion_audit_event(intent_apply, journal_apply),
            datetime(2026, 9, 21, 0, 0, 40, tzinfo=timezone.utc),
        )

    # A structure operation without its immutable structure intent is invalid
    # recovery evidence, even though the generic mutation tables are present.
    db2 = SQLiteDatabase(tmp_path / "missing.sqlite3")
    db2.migrate()
    uow2, intent2, journal2, request2 = _structure_pending(db2)
    conn = db2.connect()
    try:
        with db2.transaction(conn):
            conn.execute("DROP TRIGGER product_structure_intents_no_delete")
            conn.execute("DELETE FROM product_structure_intents WHERE mutation_id = ?", (intent2.mutation_id,))
    finally:
        conn.close()
    with pytest.raises(ConflictError):
        uow2.resume_success(_metadata(intent2, journal2), build_completion_audit_event(intent2, journal2), datetime(2026, 9, 21, 0, 0, 40, tzinfo=timezone.utc))


def test_structure_operation_cannot_use_generic_finalize_when_intent_is_missing(tmp_path):
    db = SQLiteDatabase(tmp_path / "generic-finalize.sqlite3")
    db.migrate()
    uow, intent, journal, request = _structure_pending(db)
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute("DROP TRIGGER product_structure_intents_no_delete")
            conn.execute(
                "DELETE FROM product_structure_intents WHERE mutation_id = ?",
                (intent.mutation_id,),
            )
    finally:
        conn.close()

    with pytest.raises(ConflictError) as exc_info:
        uow.finalize_success(
            _metadata(intent, journal),
            build_completion_audit_event(intent, journal),
            datetime(2026, 9, 21, 0, 0, 50, tzinfo=timezone.utc),
        )
    assert exc_info.value.details["reason"] == "structure_intent_missing"


def test_structure_finalize_rejects_ordinary_mutation_with_injected_intent(tmp_path):
    db = SQLiteDatabase(tmp_path / "mixed-finalize.sqlite3")
    db.migrate()
    _seed_existing(db)
    uow = SQLiteMutationUnitOfWork(db)
    ordinary_intent = MutationIntent(
        mutation_id="mut-ordinary", operation="product.apply", context=_context(),
        product_key="product-1", revision_id="rev-2", revision_number=2,
        parent_revision_id="rev-1", product_sha256="a" * 64,
        media_manifest_sha256="b" * 64, change_reason="ordinary", restored_from_revision_id=None,
    )
    ordinary_journal = MutationJournalRecord(
        mutation_id="mut-ordinary", operation="product.apply", status=MutationStatus.PENDING,
        idempotency_key="idem-structure", payload_ref="stage-structure",
        created_at=datetime(2026, 9, 21, tzinfo=timezone.utc),
    )
    uow.create_pending(ordinary_intent, ordinary_journal, _artifact())
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO product_structure_intents (mutation_id, sku_request_json) VALUES (?, ?)",
                (ordinary_intent.mutation_id, encode_sku_allocation_request(
                    _request(variant_id="v-injected", variant_key="injected", size="40")
                )),
            )
    finally:
        conn.close()

    with pytest.raises(ConflictError) as exc_info:
        uow.finalize_structure_success(
            _metadata(ordinary_intent, ordinary_journal),
            build_completion_audit_event(ordinary_intent, ordinary_journal),
            datetime(2026, 9, 21, 0, 1, 0, tzinfo=timezone.utc),
        )
    assert exc_info.value.details["reason"] == "structure_intent_present"
