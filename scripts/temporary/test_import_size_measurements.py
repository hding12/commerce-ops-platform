from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import import_size_measurements as subject
from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.channel.listings import ListingLifecycleStatus
from commerce_ops.application.channel.plans import ListingPlanStatus
from commerce_ops.application.contracts import ConflictError, ExecutionContext, Role, Source, capabilities_for_role


def _row(row_id="grid-1:7", size="M", *, lower=80, upper=90, unit="cm", extra=None):
    measurements = {
        "CHEST_CIRCUMFERENCE_FROM": [{"struct": {"number": lower, "unit": unit}}],
        "CHEST_CIRCUMFERENCE_TO": [{"struct": {"number": upper, "unit": unit}}],
    }
    if extra:
        measurements.update(extra)
    return {"row_id": row_id, "size": size, "measurements": measurements}


def _context():
    return ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id="synthetic-test")


def test_measure_pair_preserves_measurement_semantics_and_rejects_incomplete_or_unknown_fields():
    body = subject._measure_pair(_row(), "BODY_MEASURE")
    garment = subject._measure_pair({"measurements": {
        "GARMENT_CHEST_WIDTH_FROM": [{"struct": {"number": "40.0", "unit": "cm"}}],
        "GARMENT_CHEST_WIDTH_TO": [{"struct": {"number": 42, "unit": "cm"}}],
    }}, "CLOTHING_MEASURE")
    assert body[0]["dimension"] == "chest" and body[0]["minimum"] == "80"
    assert garment[0]["dimension"] == "chest" and subject._measurement_type("CLOTHING_MEASURE") == "garment"
    with pytest.raises(ValueError, match="measurement_bounds_unpaired"):
        subject._measure_pair({"measurements": {
            "WAIST_CIRCUMFERENCE_FROM": [{"struct": {"number": 70, "unit": "cm"}}],
        }}, "BODY_MEASURE")
    with pytest.raises(ValueError, match="unknown_measurement_dimension"):
        subject._measure_pair({"measurements": {
            "UNRECOGNIZED_FROM": [{"struct": {"number": 1, "unit": "cm"}}],
            "UNRECOGNIZED_TO": [{"struct": {"number": 2, "unit": "cm"}}],
        }}, "BODY_MEASURE")


def test_exact_facts_dedupe_and_conflicting_type_blocks_product():
    candidate = subject._record_fact(record_key="meli-a", sku_refs=["SYN-0001"], size_label="M",
        measurement_type="body", values=[{"dimension": "chest", "label_es": "Pecho", "unit": "cm", "minimum": "80", "maximum": "90"}])
    assert subject._merge_candidates([candidate], [candidate]) == ()
    conflict = {**candidate, "record_key": "meli-b", "measurement_type": "garment"}
    with pytest.raises(ValueError, match="overlapping_measurement_type_conflict"):
        subject._merge_candidates([candidate], [conflict])
    alias_conflict = subject._record_fact(record_key="meli-c", sku_refs=["SYN-0001"], size_label="M",
        measurement_type="body", values=[{"dimension": "bust", "label_es": "Pecho", "unit": "cm", "minimum": "80", "maximum": "90"}])
    with pytest.raises(ValueError, match="overlapping_measurement_dimension_conflict"):
        subject._merge_candidates([candidate], [alias_conflict])


class _Query:
    def __init__(self, plan, listing):
        self.plan, self.listing = plan, listing

    def get_account(self, _context, _key):
        return SimpleNamespace(channel=Channel.MERCADO_LIBRE, status=ChannelAccountStatus.ENABLED)

    def list_plans_for_account(self, _context, _key):
        return (self.plan,)

    def list_listings_for_account(self, _context, _key):
        return (self.listing,)


class _Grid:
    def __init__(self, row):
        self.row = row
        self.calls = 0

    def get_grid(self, _context, _account, _category, _grid):
        self.calls += 1
        return {"grid_id": "grid-1", "measure_type": "BODY_MEASURE", "rows": [self.row],
                "retrieved_at": datetime.now(timezone.utc).isoformat()}


class _Measurements:
    def __init__(self, revision_id="rev-current", sku_options=(), records=()):
        self.revision_id, self.sku_options, self.records = revision_id, tuple(sku_options), tuple(records)

    def get(self, _product_key, _context):
        return SimpleNamespace(revision_id=self.revision_id, sku_options=self.sku_options, records=self.records)


def _importer(*, row=None, active_skus=("SYN-0001",)):
    member = SimpleNamespace(internal_sku="SYN-0001", variant_key="variant-1", sale_key="SYN-0001", packaging_kind="uniform")
    inactive_member = SimpleNamespace(internal_sku="SYN-0002", variant_key="variant-2", sale_key="SYN-0002", packaging_kind="uniform")
    content = SimpleNamespace(category_id="MLC123", attributes={"SIZE_GRID_ID": "grid-1"},
        variation_attributes={"SYN-0001": {"SIZE_GRID_ROW_ID": "grid-1:7"},
                              "SYN-0002": {"SIZE_GRID_ROW_ID": "grid-1:7"}})
    plan = SimpleNamespace(channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        status=ListingPlanStatus.CONFIRMED, stale=False, plan_id="plan-1", product_key="product-1",
        source_revision_id="rev-old", content=content, members=(member, inactive_member))
    listing_member = SimpleNamespace(internal_sku="SYN-0001", packaging_kind="uniform", product_key="product-1")
    listing_member_2 = SimpleNamespace(internal_sku="SYN-0002", packaging_kind="uniform", product_key="product-1")
    listing = SimpleNamespace(channel=Channel.MERCADO_LIBRE, channel_account_key="acct-1",
        lifecycle_status=ListingLifecycleStatus.ACTIVE, external_listing_id="listing-1",
        created_from_plan_id="plan-1", members=(listing_member, listing_member_2))
    detail = SimpleNamespace(status="active", revision_id="rev-current", styles=(SimpleNamespace(
        status="active", variants=(SimpleNamespace(variant_key="variant-1", size="one_size", status="active"),)),))
    grid = _Grid(row or _row())
    options = ({"internal_sku": "SYN-0001", "variant_key": "variant-1", "active": True},) if "SYN-0001" in active_skus else ()
    importer = subject.MercadoMeasurementImporter(query=_Query(plan, listing), grids=grid,
        catalog=SimpleNamespace(get_product=lambda _key, _ctx: detail),
        measurements=_Measurements(sku_options=options), context=_context())
    return importer, grid


def test_plan_uses_exact_linked_row_active_sku_and_product_size_label():
    importer, grid = _importer()
    plan = importer.plan("acct-1")
    assert grid.calls == 1
    assert plan.counts["inactive_or_unlabeled_sku"] == 1
    addition = plan.products[0].additions[0]
    assert addition["sku_refs"] == ["SYN-0001"]
    assert addition["size_label"] == "Talla única"
    assert addition["_source"] == {"channel": "mercado_libre", "grid_id": "grid-1",
        "row_id": "grid-1:7", "original_size_label": "M"}
    assert importer.plan("acct-1").fingerprint == plan.fingerprint


def test_wrong_remote_row_is_reported_without_import_and_source_timestamp_not_used_in_fingerprint():
    importer, _grid = _importer(row=_row(row_id="grid-1:8"))
    plan = importer.plan("acct-1")
    assert not plan.products
    assert plan.counts["remote_row_not_unique"] >= 1


def test_apply_stops_at_first_cas_failure_without_retry_or_later_product(monkeypatch):
    raw = {"record_key": "meli-a", "sku_refs": ["SYN-0001"], "size_label": "M",
        "measurement_type": "body", "values": [],
        "_source": {"grid_id": "grid-1", "row_id": "grid-1:7", "original_size_label": "M"}}
    products = (subject.ImportProduct("product-1", "rev-1", (), (raw,)),
                subject.ImportProduct("product-2", "rev-2", (), (raw,)))
    plan = subject.ImportPlan("stable", products, {}, "acct-1")
    calls = []

    class Service:
        def get(self, product_key, _context):
            return SimpleNamespace(revision_id={"product-1": "rev-1", "product-2": "rev-2"}[product_key])

        def update(self, _command, _context):
            calls.append("update")
            raise ConflictError("synthetic CAS conflict", details={"reason": "revision_conflict"})

    monkeypatch.setattr(subject, "_materialize_record", lambda *_args: object())
    monkeypatch.setattr(subject, "SizeMeasurementsCommand", lambda **kwargs: SimpleNamespace(**kwargs))
    importer = subject.MercadoMeasurementImporter(query=None, grids=None, catalog=None,
        measurements=Service(), context=_context())
    with pytest.raises(ConflictError):
        importer.apply(plan, batch_id="synthetic-batch", imported_at="2026-10-18T12:00:00+00:00")
    assert calls == ["update"]


def test_timestamp_requires_explicit_timezone():
    with pytest.raises(ValueError, match="timestamp_timezone_required"):
        subject._aware_timestamp("2026-10-18T12:00:00")
    assert subject._aware_timestamp("2026-10-18T12:00:00Z") == "2026-10-18T12:00:00Z"
