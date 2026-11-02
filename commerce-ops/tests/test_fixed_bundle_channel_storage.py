"""Fixed-bundle plan/listing snapshot persistence (schema 38)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import sqlite3

import pytest

import commerce_ops.application.channel as ch
from core.sales_packaging import BundleComponent
from commerce_ops.application.contracts.errors import ConfigurationError, ConflictError, InvalidStateError
from commerce_ops.infrastructure.sqlite import (
    SQLiteChannelAccountRepository,
    SQLiteChannelListingRepository,
    SQLiteDatabase,
    SQLiteListingPlanRepository,
    SQLiteChannelStore,
)
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.channel_repository import resolve_confirmed_bundle_mapping
from commerce_ops.application.channel.adapter import ListingPublishResult, ListingStatusResult, ListingUpdateResult
from commerce_ops.application.channel.inventory_port import InventoryAvailability
from commerce_ops.application.inventory.contracts import (
    InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType,
)
from commerce_ops.infrastructure.sqlite.inventory_repository import SQLiteInventoryLedgerRepository
from commerce_ops.worker import ChannelWorker


_HEX = "a" * 64
_HERO = "b" * 64
_DETAIL = "c" * 64


def t(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _seed(path: str, *, schema_versions: int | None = None) -> SQLiteDatabase:
    database = SQLiteDatabase(path)
    if schema_versions is None:
        database.migrate()
    else:
        registry = migrations_module.get_migrations()
        migrations_module.MIGRATIONS = registry[:schema_versions]
        try:
            database.migrate()
        finally:
            migrations_module.MIGRATIONS = registry
    conn = sqlite3.connect(path, autocommit=True)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            conn.execute(
                "INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,"
                "payload_ref,created_at,updated_at,completed_at,needs_review_reason)"
                " VALUES('mut','product.apply','completed','idem',NULL,?,?,?,NULL)",
                ("2026-01-01T00:00:00.000000+00:00", "2026-01-01T00:00:00.000000+00:00", "2026-01-01T00:00:00.000000+00:00"),
            )
            conn.execute(
                "INSERT INTO sku_product_allocations(product_id,product_key,product_type_key,"
                "category_code,product_number,legacy_key,created_at)"
                " VALUES('p1','pkey-1','chal','CHA',1,0,?)",
                ("2026-01-01T00:00:00.000000+00:00",),
            )
            conn.execute(
                "INSERT INTO product_revisions(revision_id,product_key,revision_number,parent_revision_id,"
                "product_sha256,media_manifest_sha256,mutation_id,changed_by,change_reason,"
                "restored_from_revision_id,created_at) VALUES('rev-1','pkey-1',1,NULL,?,?,'mut',"
                "'alice',NULL,NULL,?)",
                (_HEX, _HEX, "2026-01-01T00:00:00.000000+00:00"),
            )
            for digest, basename in ((_HERO, "hero.jpg"), (_DETAIL, "detail.jpg")):
                conn.execute(
                    "INSERT INTO media_asset_facts(sha256,image_format,width,height,byte_size,created_at)"
                    " VALUES(?,'jpeg',100,100,1000,?)",
                    (digest, "2026-01-01T00:00:00.000000+00:00"),
                )
                conn.execute(
                    "INSERT INTO product_gallery_assets(product_key,sha256,basename,created_by,created_at)"
                    " VALUES('pkey-1',?,?, 'alice',?)",
                    (digest, basename, "2026-01-01T00:00:00.000000+00:00"),
                )
            for sku, variant, variant_key in (
                ("SKU-A", "var-a", "vkey-a"), ("SKU-B", "var-b", "vkey-b"),
            ):
                conn.execute(
                    "INSERT INTO sku_assignments(internal_sku,product_id,variant_id,variant_key,"
                    "variant_legacy_key,basis_json,created_at) VALUES(?,'p1',?,?,0,'{}',?)",
                    (sku, variant, variant_key, "2026-01-01T00:00:00.000000+00:00"),
                )
    finally:
        conn.close()

    SQLiteChannelAccountRepository(database).create(ch.ChannelAccount(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="acct-1",
        display_name="Tienda",
        credential_ref="cred-ref",
        status=ch.ChannelAccountStatus.ENABLED,
        config_profile={"listing_type_id": "gold_pro"},
        created_at=t(),
    ))
    return database


def _save_bundle_config(database: SQLiteDatabase, *, bundle_id: str = "bundle-1", version: int = 1,
                        name: str = "Pack mixto", components: tuple[BundleComponent, ...] | None = None,
                        hero_sha256: str = _HERO, detail_sha256s: tuple[str, ...] = (_DETAIL,)) -> None:
    components = components or (BundleComponent("SKU-A", 1), BundleComponent("SKU-B", 1))
    doc = [item.to_public() for item in components]
    conn = database.connect()
    try:
        with database.transaction(conn):
            identity = conn.execute(
                "SELECT 1 FROM fixed_bundle_identities WHERE bundle_id=?", (bundle_id,)
            ).fetchone()
            if identity is None:
                conn.execute(
                    "INSERT INTO fixed_bundle_identities(bundle_id,product_key,kind,current_version,created_at,updated_at)"
                    " VALUES(?, 'pkey-1','fixed_bundle',0,?,?)",
                    (bundle_id, "2026-01-01T00:00:00.000000+00:00", "2026-01-01T00:00:00.000000+00:00"),
                )
            conn.execute(
                "INSERT INTO fixed_bundle_versions(bundle_id,product_key,version,name,components_json,"
                "units_per_sale,internal_skus_json,hero_sha256,detail_sha256s_json,active,created_at,"
                "updated_at,created_by,source_revision_id,unit_basis_revision_id,basis_evidence_json)"
                " VALUES(?,'pkey-1',?,?,?,?,?,?,?,1,?,?, 'alice','rev-1','rev-1','{}')",
                (bundle_id, version, name, json.dumps(doc, separators=(",", ":")),
                 sum(item.quantity for item in components),
                 json.dumps([item.internal_sku for item in components], separators=(",", ":")),
                 hero_sha256, json.dumps(list(detail_sha256s)),
                 "2026-01-01T00:00:00.000000+00:00", "2026-01-01T00:00:00.000000+00:00"),
            )
            conn.execute(
                "UPDATE fixed_bundle_identities SET current_version=?,updated_at=? WHERE bundle_id=?",
                (version, "2026-01-01T00:00:00.000000+00:00", bundle_id),
            )
    finally:
        conn.close()


def _bundle_plan(*, plan_id: str = "plan-bundle", packaging_id: str = "bundle-1",
                 components: tuple[BundleComponent, ...] | None = None,
                 hero_sha256: str = _HERO,
                 detail_sha256s: tuple[str, ...] = (_DETAIL,)) -> ch.ListingPlan:
    member = ch.PlanMember(
        internal_sku=None,
        variant_key=None,
        price_clp=19990,
        publish_quantity=2,
        sale_identity="sale-pack-red",
        components=components or (BundleComponent("SKU-A", 1), BundleComponent("SKU-B", 1)),
        packaging_kind="fixed_bundle",
        packaging_name="Pack mixto",
        hero_sha256=hero_sha256,
        detail_sha256s=detail_sha256s,
    )
    plan = ch.ListingPlan(
        plan_id=plan_id,
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="acct-1",
        product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(member,),
        content=ch.ListingContent(
            category_id="CAT-1", title="Pack", description="Pack mixto",
            attributes={}, catalog_snapshot_hash=None,
        ),
        hero_version_refs=("hero-v1",),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="adapter.v1",
        rules_version="rules.v1",
        schema_version="mercado.publish.v1",
        created_by="alice",
        created_at=t(1),
        packaging_id=packaging_id,
        packaging_version=1,
    )
    return plan.update_draft(
        validation=ch.PlanValidation()
        .append(ch.PlanCheck(check="category_schema", ok=True, checked_at=t(2)))
        .append(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(2))),
        at=t(2),
    )


def _confirm_plan(
    repo: SQLiteListingPlanRepository, plan: ch.ListingPlan, *, payload_price: int = 19990,
) -> ch.ListingPlan:
    stored = repo.create(plan)
    confirmed = stored.confirm(
        ch.freeze_payload({"title": "Pack", "price": payload_price},
                          payload_schema_version=stored.schema_version, frozen_at=t(3)),
        by="alice", at=t(3),
    )
    return repo.save(stored, confirmed)


def _listing(plan: ch.ListingPlan, *, listing_key: str = "listing-bundle") -> ch.ChannelListing:
    member = plan.members[0]
    return ch.ChannelListing(
        listing_key=listing_key,
        channel=plan.channel,
        channel_account_key=plan.channel_account_key,
        listing_mode=plan.listing_mode,
        members=(ch.ListingMember(
            member_key="bundle-member", product_key=plan.product_key,
            variant_key=None, internal_sku=None,
            sale_identity=member.sale_identity, components=member.components,
            packaging_kind="fixed_bundle", packaging_name=member.packaging_name,
        ),),
        product_key=plan.product_key,
        source_revision_id=plan.source_revision_id,
        created_from_plan_id=plan.plan_id,
        created_by="alice",
        created_at=t(4),
        lifecycle_status=ch.ListingLifecycleStatus.ACTIVE,
    )


def test_fixed_bundle_plan_listing_round_trip_confirmed_mapping_and_external_id_backfill(tmp_path) -> None:
    database = _seed(str(tmp_path / "bundle.db"))
    _save_bundle_config(database)
    plans = SQLiteListingPlanRepository(database)
    confirmed = _confirm_plan(plans, _bundle_plan())
    assert plans.get("plan-bundle") == confirmed
    assert plans.create(confirmed) == confirmed
    assert plans.history("plan-bundle")[-1] == confirmed
    assert confirmed.members[0].required_inventory() == {"SKU-A": 2, "SKU-B": 2}

    listings = SQLiteChannelListingRepository(database)
    draft_listing = _listing(confirmed)
    stored_listing = listings.create(draft_listing)
    assert listings.create(draft_listing) == stored_listing
    assert stored_listing == draft_listing
    _save_bundle_config(
        database, version=2, name="Pack actualizado",
        components=(BundleComponent("SKU-A", 2), BundleComponent("SKU-B", 1)),
    )
    conn = database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM channel_listing_members WHERE listing_key='listing-bundle'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM fixed_bundle_listing_members WHERE listing_key='listing-bundle'").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO channel_listing_members(channel_account_key,listing_key,member_key,product_key,variant_key,internal_sku)"
                " VALUES('acct-1','listing-bundle','scalar','pkey-1','vkey-a','SKU-A')"
            )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()

    linked = dataclasses.replace(stored_listing, external_listing_id="remote-listing")
    listings.save(stored_listing, linked)
    mapping = SQLiteChannelStore(database).get_confirmed_bundle_mapping(
        "acct-1", "remote-listing", None
    )
    assert mapping is not None
    assert mapping["sale_identity"] == "sale-pack-red"
    assert mapping["packaging_id"] == "bundle-1"
    assert mapping["packaging_version"] == 1
    assert mapping["plan_id"] == "plan-bundle"
    assert mapping["snapshot_seq"] == 2
    assert mapping["components"] == [
        {"internal_sku": "SKU-A", "quantity": 1},
        {"internal_sku": "SKU-B", "quantity": 1},
    ]
    assert mapping["hero_sha256"] == _HERO
    assert mapping["detail_sha256s"] == [_DETAIL]
    conn = database.connect()
    try:
        with database.transaction(conn):
            assert resolve_confirmed_bundle_mapping(
                conn, "acct-1", "remote-listing", None
            ) == mapping
    finally:
        conn.close()
    assert len(str(mapping["mapping_fingerprint"])) == 64
    assert SQLiteChannelStore(database).get_confirmed_bundle_mapping("acct-1", "missing", None) is None


class _SyntheticChannelAdapter:
    def __init__(self, publish_result=None):
        self.publish_result = publish_result
        self.publish_calls = 0

    def check_account(self, account):
        return None

    def search_categories(self, account, search_term):
        raise NotImplementedError

    def get_attribute_schema(self, account, category_id):
        raise NotImplementedError

    def preflight(self, account, plan):
        raise NotImplementedError

    def publish(self, account, listing, payload):
        self.publish_calls += 1
        if isinstance(self.publish_result, BaseException):
            raise self.publish_result
        return self.publish_result or ListingPublishResult(
            external_listing_id="EXT-BUNDLE",
            external_variant_ids={},
            platform_status="active",
        )

    def update(self, account, listing, payload):
        raise NotImplementedError

    def sync_status(self, account, listing):
        return ListingStatusResult(
            found=True, external_listing_id="EXT-BUNDLE", observed_at=t(10),
            values={"platform_status": "active"},
        )

    def read_listing(self, account, listing):
        return self.sync_status(account, listing)


class _SyntheticAvailability:
    def check_available_units(self, internal_sku):
        return InventoryAvailability(internal_sku, 20, checked_at=t(5))


class _SyntheticWriteGate:
    def require_write_allowed(self, context, operation):
        return None


def _queued_bundle_worker(
    tmp_path, *, publish_result=None, stock_by_sku=None, frozen_payload_price=19990,
    schema_versions=None, bundle_components=None,
):
    from commerce_ops.application.channel.submissions import Submission, SubmissionOperation, SubmissionStatus
    from commerce_ops.application.channel.jobs import Job
    from commerce_ops.infrastructure.sqlite import SQLiteChannelStore

    database = _seed(str(tmp_path / "worker-bundle.db"), schema_versions=schema_versions)
    _save_bundle_config(database, components=bundle_components)
    plans = SQLiteListingPlanRepository(database)
    confirmed = _confirm_plan(plans, _bundle_plan(components=bundle_components), payload_price=frozen_payload_price)
    listing = _listing(confirmed)
    SQLiteChannelListingRepository(database).create(listing)
    ledger = SQLiteInventoryLedgerRepository(database)
    stock_by_sku = stock_by_sku or {"SKU-A": 10, "SKU-B": 10}
    for index, sku in enumerate(("SKU-A", "SKU-B")):
        ledger.commit_adjustment(InventoryAdjustmentRequest(
            operation_id=f"receipt-{sku}", actor_id="test", reason="synthetic stock",
            idempotency_key=f"receipt-key-{sku}", occurred_at=t(4 + index), lines=(
                InventoryAdjustmentLine(sku, MovementType.RECEIPT, stock_by_sku[sku]),
            ),
        ))
    store = SQLiteChannelStore(database)
    submission = Submission(
        submission_id="send-bundle", channel=confirmed.channel,
        channel_account_key=confirmed.channel_account_key,
        operation=SubmissionOperation.PUBLISH, listing_key=listing.listing_key,
        payload=confirmed.frozen_payload, created_by="alice", created_at=t(5),
        status=SubmissionStatus.QUEUED, plan_id=confirmed.plan_id,
        source_revision_id=confirmed.source_revision_id,
        idempotency_key="send-bundle-key", queued_at=t(5), updated_at=t(5),
    )
    store.save_submission(submission)
    store.create_job(Job(
        job_id="job-send-bundle", job_type="channel.publish",
        submission_id=submission.submission_id, created_by="alice", created_at=t(5),
    ))
    adapter = _SyntheticChannelAdapter(publish_result)
    worker = ChannelWorker(
        store=store, adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=_SyntheticAvailability(), write_gate=_SyntheticWriteGate(),
        clock=lambda: t(10),
    )
    return database, store, worker, adapter


def test_sqlite_claim_send_reserves_all_components_atomically(tmp_path):
    database, store, _worker, adapter = _queued_bundle_worker(tmp_path)
    submission = store.get_submission("send-bundle")
    job = store.get_job("job-send-bundle")
    store.claim_send(job.start(at=t(6)), submission.send_started(at=t(6)))

    conn = database.connect()
    try:
        allocations = dict(conn.execute(
            "SELECT internal_sku,unknown_exposure_quantity FROM channel_allocations WHERE channel_account_key='acct-1'"
        ).fetchall())
        components = conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku"
        ).fetchall()
    finally:
        conn.close()
    assert allocations == {"SKU-A": 2, "SKU-B": 2}
    assert [tuple(row) for row in components] == [
        ("SKU-A", 2, "reserved"), ("SKU-B", 2, "reserved"),
    ]
    assert adapter.publish_calls == 0


def test_sqlite_bundle_claim_failure_rolls_back_every_component(tmp_path):
    from commerce_ops.application.contracts.errors import ConflictError

    database, store, _worker, adapter = _queued_bundle_worker(
        tmp_path, stock_by_sku={"SKU-A": 10, "SKU-B": 1}
    )
    submission = store.get_submission("send-bundle")
    job = store.get_job("job-send-bundle")
    with pytest.raises(ConflictError):
        store.claim_send(job.start(at=t(6)), submission.send_started(at=t(6)))

    assert store.get_submission("send-bundle").status.value == "queued"
    assert store.get_job("job-send-bundle").status.value == "pending"
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM channel_allocations WHERE confirmed_quantity != 0 OR unknown_exposure_quantity != 0"
        ).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM fixed_bundle_channel_occupancy").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM occupancy_change_history WHERE status='reserved'"
        ).fetchone()[0] == 0
    finally:
        conn.close()
    assert adapter.publish_calls == 0


def test_unknown_bundle_reservation_blocks_legacy_single_sku_claim(tmp_path):
    from commerce_ops.application.contracts.errors import ConflictError
    from commerce_ops.application.channel.submissions import Submission, SubmissionOperation, SubmissionStatus
    from commerce_ops.application.channel.jobs import Job

    database, store, worker, adapter = _queued_bundle_worker(
        tmp_path, stock_by_sku={"SKU-A": 2, "SKU-B": 10}
    )
    bundle_submission = store.get_submission("send-bundle")
    bundle_job = store.get_job("job-send-bundle")
    store.claim_send(bundle_job.start(at=t(6)), bundle_submission.send_started(at=t(6)))
    assert worker.recover(at=t(7)) == 1
    assert store.get_submission("send-bundle").status.value == "unknown"
    assert adapter.publish_calls == 0
    conn = database.connect()
    try:
        assert [tuple(row) for row in conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku"
        ).fetchall()] == [
            ("SKU-A", 2, "unknown"), ("SKU-B", 2, "unknown"),
        ]
    finally:
        conn.close()

    scalar_plan = ch.ListingPlan(
        plan_id="plan-single", channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="acct-1", product_key="pkey-1", source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(ch.PlanMember("SKU-A", "vkey-a", 1000, publish_quantity=1),),
        content=ch.ListingContent(category_id="CAT-1", title="Single", description="Single",
                                  attributes={}, catalog_snapshot_hash=None),
        hero_version_refs=("hero-v1",), account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="adapter.v1", rules_version="rules.v1", schema_version="mercado.publish.v1",
        created_by="alice", created_at=t(8),
    ).update_draft(
        validation=ch.PlanValidation()
        .append(ch.PlanCheck(check="category_schema", ok=True, checked_at=t(8)))
        .append(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(8))),
        at=t(8),
    )
    plans = SQLiteListingPlanRepository(database)
    stored = plans.create(scalar_plan)
    confirmed = plans.save(stored, stored.confirm(
        ch.freeze_payload({"title": "Single", "price_clp": 1000},
                          payload_schema_version=stored.schema_version, frozen_at=t(9)),
        by="alice", at=t(9),
    ))
    listing = ch.ChannelListing(
        listing_key="listing-single", channel=confirmed.channel,
        channel_account_key=confirmed.channel_account_key,
        listing_mode=confirmed.listing_mode,
        members=(ch.ListingMember("single-member", confirmed.product_key, "vkey-a", "SKU-A"),),
        product_key=confirmed.product_key, source_revision_id=confirmed.source_revision_id,
        created_from_plan_id=confirmed.plan_id, created_by="alice", created_at=t(9),
    )
    SQLiteChannelListingRepository(database).create(listing)
    single = Submission(
        submission_id="send-single", channel=confirmed.channel,
        channel_account_key=confirmed.channel_account_key,
        operation=SubmissionOperation.PUBLISH, listing_key=listing.listing_key,
        payload=confirmed.frozen_payload, created_by="alice", created_at=t(10),
        status=SubmissionStatus.QUEUED, plan_id=confirmed.plan_id,
        source_revision_id=confirmed.source_revision_id, idempotency_key="send-single-key",
        queued_at=t(10), updated_at=t(10),
    )
    store.save_submission(single)
    single_job = Job(
        job_id="job-send-single", job_type="channel.publish", submission_id=single.submission_id,
        created_by="alice", created_at=t(10),
    )
    store.create_job(single_job)

    with pytest.raises(ConflictError):
        store.claim_send(single_job.start(at=t(11)), single.send_started(at=t(11)))
    assert store.get_submission("send-single").status.value == "queued"
    assert store.get_job("job-send-single").status.value == "pending"
    conn = database.connect()
    try:
        allocation = conn.execute(
            "SELECT unknown_exposure_quantity FROM channel_allocations "
            "WHERE internal_sku='SKU-A' AND channel_account_key='acct-1'"
        ).fetchone()
        assert allocation is not None and int(allocation[0]) == 2
        assert conn.execute(
            "SELECT count(*) FROM occupancy_change_history WHERE operation_id LIKE '%send-single%'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_real_worker_reserves_all_bundle_components_then_confirms_them(tmp_path):
    database, store, worker, adapter = _queued_bundle_worker(tmp_path)
    assert worker.run_once(at=t(10)) is True
    assert adapter.publish_calls == 1
    assert store.get_submission("send-bundle").status.value == "succeeded"
    conn = database.connect()
    try:
        allocations = dict(conn.execute(
            "SELECT internal_sku,confirmed_quantity FROM channel_allocations WHERE channel_account_key='acct-1'"
        ).fetchall())
        components = conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku"
        ).fetchall()
        states = [row[0] for row in conn.execute(
            "SELECT status FROM occupancy_change_history ORDER BY rowid"
        )]
    finally:
        conn.close()
    assert allocations == {"SKU-A": 2, "SKU-B": 2}
    assert [tuple(row) for row in components] == [
        ("SKU-A", 2, "confirmed"), ("SKU-B", 2, "confirmed"),
    ]
    assert states == ["reserved", "reserved", "succeeded", "succeeded"]
    store = SQLiteChannelStore(database)
    assert store.get_fixed_bundle_link_occupancy(
        "acct-1", "listing-bundle", "bundle-member", "SKU-A"
    ) == {
        "channel_account_key": "acct-1", "listing_key": "listing-bundle",
        "member_key": "bundle-member", "internal_sku": "SKU-A",
        "sale_identity": "sale-pack-red", "plan_id": "plan-bundle",
        "snapshot_seq": 2, "component_quantity": 1,
        "confirmed_base_units": 2, "unknown_base_units": 0,
    }
    assert store.get_fixed_bundle_link_occupancy(
        "acct-1", "listing-bundle", "bundle-member", "SKU-NOT-IN-BUNDLE"
    ) is None


class _UnprovenFailure(RuntimeError):
    def __init__(self):
        from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind

        self.channel_error = ChannelError(
            kind=ChannelFailureKind.LISTING, message="synthetic unproven failure",
            code="REMOTE-ERROR", occurred_at=t(10), no_remote_side_effect=False,
        )


def test_real_fixed_bundle_unproven_failure_cannot_be_resubmitted(tmp_path):
    from test_channel_services import AllowWriteGate, ctx_for
    from commerce_ops.application.channel.services import ChannelCommandService
    from commerce_ops.application.contracts import Role

    _, store, worker, _ = _queued_bundle_worker(
        tmp_path, publish_result=_UnprovenFailure(),
    )
    assert worker.run_once(at=t(10)) is True
    failed = store.get_submission("send-bundle")
    assert failed.status.value == "failed"
    assert failed.attempts[-1].error.no_remote_side_effect is False
    command = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    with pytest.raises(InvalidStateError, match="proven absence"):
        command.resubmit_submission(ctx_for(Role.PUBLISHER), submission_id=failed.submission_id, at=t(11))
    assert store.get_submission(failed.submission_id).status.value == "failed"
    assert worker.run_once(at=t(12)) is False


def test_real_worker_timeout_keeps_every_component_unknown_and_never_replays(tmp_path):
    database, store, worker, adapter = _queued_bundle_worker(
        tmp_path, publish_result=TimeoutError("synthetic timeout")
    )
    assert worker.run_once(at=t(10)) is True
    assert adapter.publish_calls == 1
    assert store.get_submission("send-bundle").status.value == "unknown"
    # Repeated run cannot send a terminal UNKNOWN submission again.
    assert worker.run_once(at=t(11)) is False
    assert adapter.publish_calls == 1
    conn = database.connect()
    try:
        exposure = dict(conn.execute(
            "SELECT internal_sku,unknown_exposure_quantity FROM channel_allocations "
            "WHERE channel_account_key='acct-1'"
        ).fetchall())
        components = conn.execute(
            "SELECT internal_sku,base_units,state FROM fixed_bundle_channel_occupancy "
            "WHERE listing_key='listing-bundle' ORDER BY internal_sku"
        ).fetchall()
    finally:
        conn.close()
    assert exposure == {"SKU-A": 2, "SKU-B": 2}
    assert [tuple(row) for row in components] == [
        ("SKU-A", 2, "unknown"), ("SKU-B", 2, "unknown"),
    ]


def test_real_worker_blocks_fixed_bundle_when_frozen_document_price_differs(tmp_path):
    database, store, worker, adapter = _queued_bundle_worker(
        tmp_path, frozen_payload_price=19991,
    )
    assert worker.run_once(at=t(10)) is True
    assert adapter.publish_calls == 0
    submission = store.get_submission("send-bundle")
    assert submission.status.value == "blocked"
    assert submission.blocked_reason is not None
    assert "售价发生变化" in submission.blocked_reason
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM channel_allocations WHERE confirmed_quantity != 0 OR unknown_exposure_quantity != 0"
        ).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM fixed_bundle_channel_occupancy").fetchone()[0] == 0
    finally:
        conn.close()


class _ProvenNoSideEffectFailure(RuntimeError):
    def __init__(self):
        from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind

        self.channel_error = ChannelError(
            kind=ChannelFailureKind.SKU, message="validated local rejection",
            code="LOCAL-REJECT", occurred_at=t(10), no_remote_side_effect=True,
        )


def test_proven_no_side_effect_release_allows_explicit_resubmission(tmp_path):
    from commerce_ops.application.channel.submissions import Submission, SubmissionOperation, SubmissionStatus
    from commerce_ops.application.channel.jobs import Job
    from commerce_ops.infrastructure.sqlite import SQLiteChannelStore

    database, store, worker, adapter = _queued_bundle_worker(
        tmp_path, publish_result=_ProvenNoSideEffectFailure(),
    )
    assert worker.run_once(at=t(10)) is True
    failed = store.get_submission("send-bundle")
    assert failed.status.value == "failed"
    assert failed.attempts[-1].error.no_remote_side_effect is True
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM channel_allocations WHERE confirmed_quantity != 0 OR unknown_exposure_quantity != 0"
        ).fetchone()[0] == 0
        assert [row[0] for row in conn.execute(
            "SELECT state FROM fixed_bundle_channel_occupancy ORDER BY internal_sku"
        )] == ["released_no_side_effect", "released_no_side_effect"]
    finally:
        conn.close()

    adapter.publish_result = None
    retry = Submission(
        submission_id="send-bundle-retry", channel=failed.channel,
        channel_account_key=failed.channel_account_key,
        operation=SubmissionOperation.PUBLISH, listing_key=failed.listing_key,
        payload=failed.payload, created_by=failed.created_by, created_at=t(11),
        status=SubmissionStatus.QUEUED, plan_id=failed.plan_id,
        source_revision_id=failed.source_revision_id,
        idempotency_key="send-bundle-retry-key", queued_at=t(11), updated_at=t(11),
    )
    store.save_submission(retry)
    store.create_job(Job(
        job_id="job-send-bundle-retry", job_type="channel.publish",
        submission_id=retry.submission_id, created_by="alice", created_at=t(11),
    ))
    assert worker.run_once(at=t(12)) is True
    assert store.get_submission(retry.submission_id).status.value == "succeeded"
    assert adapter.publish_calls == 2
    conn = database.connect()
    try:
        assert [row[0] for row in conn.execute(
            "SELECT state FROM fixed_bundle_channel_occupancy ORDER BY internal_sku"
        )] == ["confirmed", "confirmed"]
        assert [row[0] for row in conn.execute(
            "SELECT effect_kind FROM fixed_bundle_channel_occupancy_effects ORDER BY rowid"
        )].count("release_no_side_effect") == 2
        assert [row[0] for row in conn.execute(
            "SELECT effect_kind FROM fixed_bundle_channel_occupancy_effects ORDER BY rowid"
        )].count("reserve") == 4
    finally:
        conn.close()

def test_fixed_bundle_listing_variation_identity_is_exact_and_ambiguous_none_fails_closed(tmp_path) -> None:
    database = _seed(str(tmp_path / "variation.db"))
    _save_bundle_config(database)
    plans = SQLiteListingPlanRepository(database)
    confirmed = _confirm_plan(plans, _bundle_plan())
    listings = SQLiteChannelListingRepository(database)
    stored = listings.create(_listing(confirmed))
    with_variant = dataclasses.replace(
        stored,
        external_listing_id="remote-variation",
        members=(dataclasses.replace(stored.members[0], external_variant_id="remote-v1"),),
    )
    listings.save(stored, with_variant)
    store = SQLiteChannelStore(database)
    assert store.get_confirmed_bundle_mapping("acct-1", "remote-variation", "remote-v1") is not None
    with pytest.raises(ConflictError):
        store.get_confirmed_bundle_mapping("acct-1", "remote-variation", None)
    with pytest.raises(ConflictError):
        store.get_confirmed_bundle_mapping("acct-1", "remote-variation", "remote-v2")
    with pytest.raises(ConflictError):
        listings.save(
            with_variant,
            dataclasses.replace(
                with_variant,
                members=(dataclasses.replace(with_variant.members[0], external_variant_id="remote-v2"),),
            ),
        )


def test_fixed_bundle_snapshot_is_immutable_and_cas_stale_write_rejected(tmp_path) -> None:
    database = _seed(str(tmp_path / "immutable.db"))
    _save_bundle_config(database)
    plans = SQLiteListingPlanRepository(database)
    draft = _bundle_plan()
    plans.create(draft)
    stale = draft.update_draft(content=dataclasses.replace(draft.content, title="stale"), at=t(3))
    fresh = plans.get("plan-bundle").update_draft(
        content=dataclasses.replace(draft.content, title="fresh"), at=t(4)
    )
    plans.save(draft, fresh)
    with pytest.raises(ConflictError):
        plans.save(stale, stale.update_draft(content=dataclasses.replace(stale.content, title="staler"), at=t(5)))
    conn = database.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE fixed_bundle_plan_members SET sale_identity='tampered' WHERE plan_id='plan-bundle'"
            )
    finally:
        conn.close()


def test_fixed_bundle_draft_delete_removes_only_draft_snapshot_members(tmp_path) -> None:
    database = _seed(str(tmp_path / "draft-delete.db"))
    _save_bundle_config(database)
    plans = SQLiteListingPlanRepository(database)
    plans.create(_bundle_plan())
    plans.delete_draft("plan-bundle")
    assert plans.get("plan-bundle") is None
    conn = database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM fixed_bundle_plan_members").fetchone()[0] == 0
    finally:
        conn.close()


def test_fixed_bundle_requires_same_product_and_confirmed_snapshot_for_listing(tmp_path) -> None:
    database = _seed(str(tmp_path / "binding.db"))
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO sku_product_allocations(product_id,product_key,product_type_key,category_code,product_number,legacy_key,created_at)"
                " VALUES('p2','pkey-2','chal','CHA',2,0,?)", ("2026-01-01T00:00:00.000000+00:00",)
            )
            conn.execute(
                "INSERT INTO sku_assignments(internal_sku,product_id,variant_id,variant_key,variant_legacy_key,basis_json,created_at)"
                " VALUES('SKU-X','p2','var-x','vkey-x',0,'{}',?)", ("2026-01-01T00:00:00.000000+00:00",)
            )
    finally:
        conn.close()
    _save_bundle_config(database, components=(BundleComponent("SKU-A", 1), BundleComponent("SKU-X", 1)))
    plans = SQLiteListingPlanRepository(database)
    foreign_components = (BundleComponent("SKU-A", 1), BundleComponent("SKU-X", 1))
    with pytest.raises(ConflictError):
        plans.create(_bundle_plan(components=foreign_components))

    _save_bundle_config(database, bundle_id="bundle-draft")
    draft = _bundle_plan(plan_id="unconfirmed-plan", packaging_id="bundle-draft")
    plans.create(draft)
    with pytest.raises(InvalidStateError):
        SQLiteChannelListingRepository(database).create(_listing(draft, listing_key="unconfirmed-listing"))


def test_fixed_bundle_media_refs_must_belong_to_product_gallery(tmp_path) -> None:
    database = _seed(str(tmp_path / "gallery-binding.db"))
    orphan = "d" * 64
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO media_asset_facts(sha256,image_format,width,height,byte_size,created_at)"
            " VALUES(?,'jpeg',100,100,1000,?)",
            (orphan, "2026-01-01T00:00:00.000000+00:00"),
        )
    finally:
        conn.close()
    _save_bundle_config(database, bundle_id="bundle-orphan-media", hero_sha256=orphan)
    with pytest.raises(ConflictError):
        SQLiteListingPlanRepository(database).create(
            _bundle_plan(plan_id="orphan-media", packaging_id="bundle-orphan-media", hero_sha256=orphan)
        )


@pytest.mark.parametrize("old_schema", [36, 37])
def test_schema_36_and_37_scalar_plan_upgrade_remains_readable(tmp_path, monkeypatch, old_schema) -> None:
    registry = migrations_module.get_migrations()
    path = str(tmp_path / f"legacy-{old_schema}.db")
    database = _seed(path, schema_versions=old_schema)
    plan = ch.ListingPlan(
        plan_id="legacy-scalar",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="acct-1",
        product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(ch.PlanMember("SKU-A", "vkey-a", 12345),),
        content=ch.ListingContent(category_id="CAT-1", title="T", description="D", attributes={}),
        hero_version_refs=("hero-v1",),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="adapter.v1", rules_version="rules.v1",
        schema_version="mercado.publish.v1", created_by="alice", created_at=t(1),
    )
    plan = plan.update_draft(validation=ch.PlanValidation()
        .append(ch.PlanCheck(check="category_schema", ok=True, checked_at=t(2)))
        .append(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(2))), at=t(2))
    repo = SQLiteListingPlanRepository(database)
    repo.create(plan)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registry)
    database.migrate()
    assert database.schema_version() >= 39
    assert SQLiteListingPlanRepository(database).get("legacy-scalar") == plan
    conn = database.connect()
    try:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def test_schema_38_failure_rolls_back_bundle_tables(tmp_path, monkeypatch) -> None:
    registry = migrations_module.get_migrations()
    database = _seed(str(tmp_path / "migration-rollback.db"), schema_versions=37)
    broken = (*registry[:37], migrations_module.SchemaMigration(
        version=38, name="broken-fixed-bundle-channel", statements=(
            "CREATE TABLE fixed_bundle_probe(id INTEGER PRIMARY KEY)",
            "CREATE TABLE fixed_bundle_plan_members(id INTEGER)",
            "INVALID SQL",
        ),
    ))
    monkeypatch.setattr(migrations_module, "MIGRATIONS", broken)
    with pytest.raises(ConfigurationError):
        database.migrate()
    assert database.schema_version() == 37
    conn = database.connect()
    try:
        names = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "fixed_bundle_probe" not in names
        assert "fixed_bundle_plan_members" not in names
    finally:
        conn.close()


def test_schema_39_preserves_occupancy_and_reallocation_history_and_triggers(tmp_path, monkeypatch) -> None:
    registry = tuple(
        migration for migration in migrations_module.get_migrations() if migration.version <= 39
    )
    assert registry[-1].version == 39
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registry)
    database = _seed(str(tmp_path / "schema-39-preserve.db"), schema_versions=38)
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO occupancy_change_history(change_id,status,operation_id,internal_sku,"
                "channel_account_key,quantity_delta,confirmed_after,unknown_after,request_fingerprint) "
                "VALUES('occ-legacy','succeeded','submission:legacy','SKU-A','acct-1',1,1,0,?)",
                (_HEX,),
            )
            conn.execute(
                "INSERT INTO reallocation_plan_history(plan_id,status,step_index,channel_account_key,"
                "confirmed_after,unknown_after,request_fingerprint) VALUES('realloc-legacy','draft',0,NULL,NULL,NULL,?)",
                (_HEX,),
            )
    finally:
        conn.close()


    broken = (*registry[:-1], migrations_module.SchemaMigration(
        version=39,
        name=registry[-1].name,
        statements=(*registry[-1].statements, "INVALID SQL"),
    ))
    monkeypatch.setattr(migrations_module, "MIGRATIONS", broken)
    with pytest.raises(ConfigurationError):
        database.migrate()
    assert database.schema_version() == 38

    monkeypatch.setattr(migrations_module, "MIGRATIONS", registry)
    database.migrate()
    assert database.schema_version() == 39
    conn = database.connect()
    try:
        assert tuple(conn.execute(
            "SELECT status,confirmed_after,unknown_after FROM occupancy_change_history WHERE change_id='occ-legacy'"
        ).fetchone()) == ("succeeded", 1, 0)
        assert tuple(conn.execute(
            "SELECT status,step_index FROM reallocation_plan_history WHERE plan_id='realloc-legacy'"
        ).fetchone()) == ("draft", 0)
        trigger_names = {str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )}
        assert {
            "occupancy_change_history_no_update",
            "occupancy_change_history_no_delete",
            "reallocation_plans_guarded_delete",
            "reallocation_plan_steps_guarded_delete",
            "reallocation_plan_history_guarded_delete",
        }.issubset(trigger_names)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM occupancy_change_history WHERE change_id='occ-legacy'")
    finally:
        conn.close()


def test_schema_41_preserves_fixed_bundle_occupancy_and_allows_zero_units(tmp_path, monkeypatch) -> None:
    registry = migrations_module.get_migrations()
    migration_41_index = next(i for i, migration in enumerate(registry) if migration.version == 41)
    assert registry[migration_41_index].version == 41
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registry[:migration_41_index])
    database, _store, worker, _adapter = _queued_bundle_worker(tmp_path, schema_versions=40)
    assert worker.run_once() is True
    conn = database.connect()
    try:
        before_rows = [tuple(row) for row in conn.execute(
            "SELECT * FROM fixed_bundle_channel_occupancy ORDER BY internal_sku")]
        before_effects = [tuple(row) for row in conn.execute(
            "SELECT * FROM fixed_bundle_channel_occupancy_effects ORDER BY rowid")]
        assert len(before_rows) == 2 and len(before_effects) == 4
    finally:
        conn.close()

    through_41 = registry[:migration_41_index + 1]
    monkeypatch.setattr(migrations_module, "MIGRATIONS", through_41)
    database.migrate()
    assert database.schema_version() == 41
    conn = database.connect()
    try:
        assert [tuple(row) for row in conn.execute(
            "SELECT * FROM fixed_bundle_channel_occupancy ORDER BY internal_sku")] == before_rows
        assert [tuple(row) for row in conn.execute(
            "SELECT * FROM fixed_bundle_channel_occupancy_effects ORDER BY rowid")] == before_effects
        conn.execute("UPDATE fixed_bundle_channel_occupancy SET base_units=0 WHERE internal_sku='SKU-A'")
        assert conn.execute(
            "SELECT base_units FROM fixed_bundle_channel_occupancy WHERE internal_sku='SKU-A'"
        ).fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", registry)
    database.migrate()
    assert database.schema_version() == registry[-1].version
