from __future__ import annotations

import datetime as dt
import json
import sqlite3

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.contracts import (
    Capability, ExecutionContext, MutationJournalRecord, RevisionMetadata, Source,
)
from commerce_ops.application.product.sku import (
    SkuAllocationRequest, SkuGenerationBasis, SkuVariantRequest,
)
from commerce_ops.application.contracts.errors import ConflictError
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase, SQLiteChannelAccountRepository, SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository, SQLiteSkuRegistryRepository,
)
from commerce_ops.infrastructure.sqlite.external_listing_association import (
    SQLiteExternalListingAssociationRepository,
)

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
ACCOUNT_KEY = "synthetic-mercado"
PRODUCT_KEY = "synthetic-product"
SKU = "CAL-0001-STD"
VARIANT_KEY = "variant-1"
REVISION_ID = "revision-1"
LISTING_ID = "MLC123456"
MAPPINGS = ({"external_variation_id": None, "internal_sku": SKU},)
ACTIVE_VARIANTS = frozenset({VARIANT_KEY})
EVIDENCE = {"seller_id": "42", "site_id": "MLC", "title": "Synthetic listing"}
FINGERPRINT = "a" * 64
REQUEST_FINGERPRINT = "b" * 64


class _WriteGate:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def require_write_allowed_in_transaction(self, _context, _operation, _conn):
        self.calls += 1
        if self.fail:
            raise RuntimeError("synthetic maintenance gate")


@pytest.fixture
def seeded(tmp_path):
    return _seeded(tmp_path / "external-association.db")


def _seeded(db_path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = SQLiteDatabase(db_path)
    db.migrate()
    account = ChannelAccount(Channel.MERCADO_LIBRE, ACCOUNT_KEY, "Synthetic account", "synthetic-ref",
                             config_profile={"site_id": "MLC"}, created_at=NOW)
    SQLiteChannelAccountRepository(db).create(account)
    SQLiteSkuRegistryRepository(db, clock=lambda: NOW, write_guard=lambda: None).allocate_batch(
        SkuAllocationRequest(
            product_id="synthetic-product-id", product_key=PRODUCT_KEY,
            product_type_key="SYNTHETIC-TYPE", category_code="CAL",
            variants=(SkuVariantRequest("variant-id-1", VARIANT_KEY, SkuGenerationBasis("default")),),
        )
    )
    journal = SQLiteMutationJournalRepository(db)
    journal.create(MutationJournalRecord("synthetic-mutation", "product.apply", created_at=NOW))
    SQLiteRevisionMetadataRepository(db).create(RevisionMetadata(
        revision_id=REVISION_ID, product_key=PRODUCT_KEY, revision_number=1,
        parent_revision_id=None, product_sha256="c" * 64, media_manifest_sha256="d" * 64,
        mutation_id="synthetic-mutation", changed_by="synthetic-admin", change_reason=None,
        restored_from_revision_id=None, created_at=NOW,
    ))
    return db, SQLiteExternalListingAssociationRepository(db)


def _context(*, actor="synthetic-admin", idem="idem-1"):
    return ExecutionContext(actor=actor, source=Source.CLI,
                            capabilities=frozenset({Capability.ADMIN}),
                            request_id="request-1", idempotency_key=idem)


def _confirm(repo, gate, *, listing_id=LISTING_ID, association_id="assoc-1", idem="idem-1",
             request_fingerprint=REQUEST_FINGERPRINT):
    return repo.confirm(
        context=_context(idem=idem), product_key=PRODUCT_KEY, channel_account_key=ACCOUNT_KEY,
        external_listing_id=listing_id, source_revision_id=REVISION_ID, mappings=MAPPINGS,
        active_variant_keys=ACTIVE_VARIANTS, evidence=EVIDENCE, fingerprint=FINGERPRINT,
        association_id=association_id, idempotency_key=idem,
        request_fingerprint=request_fingerprint, occurred_at=NOW, write_gate=gate,
    )


def _count(db, table):
    conn = db.connect()
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def test_real_database_inspect_confirm_and_readbacks_are_atomic_and_audited(seeded):
    db, repo = seeded
    gate = _WriteGate()
    before = {name: _count(db, name) for name in
              ("inventory_distributions", "channel_allocations", "listing_plans", "audit_events")}
    preview = repo.inspect(product_key=PRODUCT_KEY, channel_account_key=ACCOUNT_KEY,
                           external_listing_id=LISTING_ID, mappings=MAPPINGS,
                           active_variant_keys=ACTIVE_VARIANTS)
    assert preview["mapping_validation"] == "valid"
    assert preview["valid_mapped_skus"] == [SKU]
    assert preview["duplicate_native_listing"] is False
    assert preview["already_associated"] is False

    result = _confirm(repo, gate)
    assert result["origin"] == "external_association"
    assert result["members"] == [{"member_key": "single", "product_key": PRODUCT_KEY,
                                  "variant_key": VARIANT_KEY, "internal_sku": SKU,
                                  "external_variant_id": None}]
    assert result["inventory_management_status"] == "unreconciled"
    assert repo.get(channel_account_key=ACCOUNT_KEY, association_id="assoc-1") == result
    assert repo.list_for_product(PRODUCT_KEY) == (result,)
    assert repo.get_idempotent_result(actor="synthetic-admin", idempotency_key="idem-1",
                                      request_fingerprint=REQUEST_FINGERPRINT) == result
    assert gate.calls == 1

    conn = db.connect()
    try:
        audit = conn.execute("SELECT actor,source,request_id,action,object_type,object_id,result,change_summary "
                             "FROM audit_events WHERE event_id=?", ("external-association:assoc-1",)).fetchone()
    finally:
        conn.close()
    assert tuple(audit[:7]) == ("synthetic-admin", "cli", "request-1", "channel.listing.associate",
                                "external_listing_association", "assoc-1", "success")
    summary = json.loads(audit[7])
    assert summary == {"association_id": "assoc-1", "channel_account_key": ACCOUNT_KEY,
                      "external_listing_id": LISTING_ID, "product_key": PRODUCT_KEY,
                      "source_revision_id": REVISION_ID}
    after = {name: _count(db, name) for name in before}
    assert after["inventory_distributions"] == before["inventory_distributions"]
    assert after["channel_allocations"] == before["channel_allocations"]
    assert after["listing_plans"] == before["listing_plans"]
    assert after["audit_events"] == before["audit_events"] + 1


def test_idempotent_replay_is_stable_and_duplicate_association_is_rejected(seeded):
    _db, repo = seeded
    gate = _WriteGate()
    created = _confirm(repo, gate)
    replay = _confirm(repo, gate, association_id="must-not-be-used")
    assert replay == created
    assert gate.calls == 2
    assert _count(_db, "external_listing_associations") == 1
    assert _count(_db, "external_listing_association_idempotency") == 1

    with pytest.raises(ConflictError):
        _confirm(repo, gate, listing_id=LISTING_ID, association_id="assoc-2", idem="idem-2",
                 request_fingerprint="e" * 64)
    assert repo.inspect(product_key=PRODUCT_KEY, channel_account_key=ACCOUNT_KEY,
                        external_listing_id=LISTING_ID, mappings=MAPPINGS,
                        active_variant_keys=ACTIVE_VARIANTS)["already_associated"] is True


def test_native_listing_duplicate_is_detected_and_schema_blocks_reverse_duplicate(seeded, tmp_path):
    db, repo = seeded
    conn = db.connect()
    try:
        # This synthetic native row isolates duplicate detection. Its plan FK is deliberately
        # not enabled on this fixture connection; no production rows or APIs are involved.
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("INSERT INTO channel_listings(channel_account_key,listing_key,channel,listing_mode,"
                     "product_key,source_revision_id,created_from_plan_id,created_by,created_at,"
                     "lifecycle_status,external_listing_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (ACCOUNT_KEY, "native-listing", "mercado_libre", "one_listing_with_variations",
                      PRODUCT_KEY, REVISION_ID, "synthetic-plan", "synthetic-admin",
                      "2026-10-09T12:00:00.000000+00:00", "active", LISTING_ID))
    finally:
        conn.close()
    assert repo.inspect(product_key=PRODUCT_KEY, channel_account_key=ACCOUNT_KEY,
                        external_listing_id=LISTING_ID, mappings=MAPPINGS,
                        active_variant_keys=ACTIVE_VARIANTS)["duplicate_native_listing"] is True
    with pytest.raises(ConflictError):
        _confirm(repo, _WriteGate())

    # Conversely, once an association exists, the DB trigger rejects a native listing row
    # that attempts to claim its external identity.
    db2, repo2 = _seeded(tmp_path / "reverse-duplicate.db")
    _confirm(repo2, _WriteGate())
    conn = db2.connect()
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO channel_listings(channel_account_key,listing_key,channel,listing_mode,"
                         "product_key,source_revision_id,created_from_plan_id,created_by,created_at,"
                         "lifecycle_status,external_listing_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (ACCOUNT_KEY, "native-listing", "mercado_libre", "one_listing_with_variations",
                          PRODUCT_KEY, REVISION_ID, "synthetic-plan", "synthetic-admin",
                          "2026-10-09T12:00:00.000000+00:00", "active", LISTING_ID))
    finally:
        conn.close()


def test_write_gate_failure_rolls_back_association_idempotency_and_audit(seeded):
    db, repo = seeded
    gate = _WriteGate(fail=True)
    with pytest.raises(RuntimeError, match="synthetic maintenance gate"):
        _confirm(repo, gate)
    assert gate.calls == 1
    assert _count(db, "external_listing_associations") == 0
    assert _count(db, "external_listing_association_idempotency") == 0
    assert _count(db, "audit_events") == 0


def test_account_projection_is_local_and_scoped(seeded):
    _, repo = seeded
    row = _confirm(repo, _WriteGate())
    assert repo.list_for_account(ACCOUNT_KEY, product_key=PRODUCT_KEY) == (row,)
    assert repo.list_for_account(ACCOUNT_KEY) == (row,)
    assert repo.list_for_account("other") == ()
    assert repo.list_for_account(ACCOUNT_KEY, product_key="other") == ()
