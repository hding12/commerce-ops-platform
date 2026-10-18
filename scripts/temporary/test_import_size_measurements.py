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
    height = subject._measure_pair({"measurements": {
        "PERSON_HEIGHT_FROM": [{"struct": {"number": 150, "unit": "cm"}}],
        "PERSON_HEIGHT_TO": [{"struct": {"number": 180, "unit": "cm"}}],
    }}, "BODY_MEASURE")
    assert body[0]["dimension"] == "bust" and body[0]["minimum"] == "80"
    assert garment[0]["dimension"] == "chest_width" and garment[0]["label_es"] == "Ancho de pecho"
    assert height[0]["dimension"] == "height" and height[0]["label_es"] == "Estatura"
    assert subject._measurement_type("CLOTHING_MEASURE") == "garment"
    with pytest.raises(ValueError, match="measurement_bounds_unpaired"):
        subject._measure_pair({"measurements": {
            "WAIST_CIRCUMFERENCE_FROM": [{"struct": {"number": 70, "unit": "cm"}}],
        }}, "BODY_MEASURE")
    with pytest.raises(ValueError, match="measurement_bounds_unpaired"):
        subject._measure_pair({"measurements": {
            "HIP_CIRCUMFERENCE_TO": [{"struct": {"number": 100, "unit": "cm"}}],
        }}, "BODY_MEASURE")
    with pytest.raises(ValueError, match="unknown_measurement_dimension"):
        subject._measure_pair({"measurements": {
            "UNRECOGNIZED_FROM": [{"struct": {"number": 1, "unit": "cm"}}],
            "UNRECOGNIZED_TO": [{"struct": {"number": 2, "unit": "cm"}}],
        }}, "BODY_MEASURE")


def test_exact_facts_dedupe_and_conflicting_type_blocks_product():
    candidate = subject._record_fact(record_key="meli-a", sku_refs=["SYN-0001-RED-M"], size_label="M",
        measurement_type="body", values=[{"dimension": "bust", "label_es": "Pecho", "unit": "cm", "minimum": "80", "maximum": "90"}])
    manual_record = {key: value for key, value in candidate.items() if key != "record_key"}
    manual_record["record_key"] = "manual-record"
    assert subject._merge_candidates([manual_record], [candidate]) == ()
    conflict = {**candidate, "record_key": "meli-b", "measurement_type": "garment"}
    with pytest.raises(ValueError, match="overlapping_measurement_type_conflict"):
        subject._merge_candidates([candidate], [conflict])
    garment_width = subject._record_fact(record_key="meli-c", sku_refs=["SYN-0001-RED-M"], size_label="M",
        measurement_type="garment", values=[{"dimension": "chest_width", "label_es": "Ancho de pecho", "unit": "cm", "minimum": "40", "maximum": "45"}])
    with pytest.raises(ValueError, match="overlapping_measurement_type_conflict"):
        subject._merge_candidates([candidate], [garment_width])
    body_chest = subject._record_fact(record_key="meli-d", sku_refs=["SYN-0001-RED-M"], size_label="M",
        measurement_type="body", values=[{"dimension": "chest", "label_es": "Pecho", "unit": "cm", "minimum": "80", "maximum": "90"}])
    with pytest.raises(ValueError, match="overlapping_measurement_dimension_conflict"):
        subject._merge_candidates([candidate], [body_chest])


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


def test_same_sku_with_different_grid_rows_blocks_product_even_when_facts_match():
    importer, _grid = _importer()
    plan = importer.query.plan
    second_content = SimpleNamespace(category_id=plan.content.category_id,
        attributes=plan.content.attributes,
        variation_attributes={"SYN-0001": {"SIZE_GRID_ROW_ID": "grid-1:8"}})
    second_plan = SimpleNamespace(**{**vars(plan), "plan_id": "plan-2", "content": second_content})
    listing = importer.query.listing
    second_listing = SimpleNamespace(**{**vars(listing), "created_from_plan_id": "plan-2"})

    class Query(_Query):
        def list_plans_for_account(self, _context, _key):
            return (plan, second_plan)

        def list_listings_for_account(self, _context, _key):
            return (listing, second_listing)

    importer.query = Query(plan, listing)
    result = importer.plan("acct-1")
    assert result.products == ()
    assert result.counts["sku_row_mapping_conflict"] == 1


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


def test_materialized_provenance_roundtrips_composite_row_id():
    from core.v2.size_measurements import records_from_public

    raw = {"record_key": "meli-composite-row", "sku_refs": ["SYN-0001-RED-M"], "size_label": "M",
        "measurement_type": "body", "values": [{"dimension": "height", "label_es": "Estatura",
            "unit": "cm", "minimum": "150", "maximum": "180"}],
        "_source": {"channel": "mercado_libre", "grid_id": "grid-1", "row_id": "12345:1",
            "original_size_label": "M"}}
    imported_at = "2026-10-18T12:00:00Z"
    plan = subject.ImportPlan("fingerprint", (), {}, "acct-1")
    record = subject._materialize_record(raw, plan, imported_at)
    public = record.to_public()
    assert public["source"] == {"channel": "mercado_libre", "grid_id": "grid-1", "row_id": "12345:1",
        "original_size_label": "M", "imported_at": "2026-10-18T12:00:00+00:00"}
    assert records_from_public([public])[0].to_public() == public


def test_readback_must_match_expected_records_after_update(monkeypatch):
    from core.v2.size_measurements import SizeMeasurementRecord, SizeMeasurementValue

    raw = {"record_key": "meli-readback", "sku_refs": ["SYN-0001-RED-M"], "size_label": "M",
        "measurement_type": "body", "values": [],
        "_source": {"grid_id": "grid-1", "row_id": "grid-1:7", "original_size_label": "M"}}
    plan = subject.ImportPlan("fingerprint", (subject.ImportProduct("product-1", "rev-1", (), (raw,)),), {}, "acct-1")
    calls = []

    class Service:
        records = ()

        def get(self, _product_key, _context):
            return SimpleNamespace(revision_id="rev-1", records=self.records)

        def update(self, command, _context):
            calls.append("update")
            self.records = command.records[:-1]

    service = Service()
    materialized = SizeMeasurementRecord(record_key="meli-readback", sku_refs=("SYN-0001-RED-M",),
        size_label="M", measurement_type="body", values=(SizeMeasurementValue(
            dimension="bust", label_es="Pecho", unit="cm", minimum="80", maximum="90"),))
    monkeypatch.setattr(subject, "_materialize_record", lambda *_args: materialized)
    importer = subject.MercadoMeasurementImporter(query=None, grids=None, catalog=None,
        measurements=service, context=_context())
    with pytest.raises(ValueError, match="post_write_readback_failed"):
        importer.apply(plan, batch_id="synthetic-batch", imported_at="2026-10-18T12:00:00+00:00")
    assert calls == ["update"]


def test_real_channel_composition_exposes_query_and_size_grid_application_service(tmp_path):
    from commerce_ops.application.ai import AiCapability, ProfileSnapshot, ProviderKind
    from commerce_ops.cli import bootstrap
    from commerce_ops.cli.channel_composition import build_channel_api_services
    from commerce_ops.config import RuntimeConfig

    class Resolver:
        calls = 0

        def token_for(self, _account):
            self.calls += 1
            raise AssertionError("composition must not resolve credentials")

        def paris_credentials_for(self, _account):
            self.calls += 1
            raise AssertionError("composition must not resolve credentials")

        def resolve(self, _ref):
            self.calls += 1
            raise AssertionError("composition must not resolve credentials")

    class Transport:
        calls = 0

        def post_json(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("composition must not call remote APIs")

    config = RuntimeConfig(data_root=str(tmp_path / "data"), secrets_root=str(tmp_path / "secrets"))
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    profile = ProfileSnapshot(profile_key="channel_category_assistance_v1",
        task_type="channel_category_assistance", provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://api.example.com/v1", model="synthetic-model", prompt_version="test",
        schema_version="test", capabilities=frozenset({AiCapability.TEXT, AiCapability.VISION}),
        parameters={"temperature": 0.1}, credential_ref="synthetic-ai-reference")
    resolver, transport = Resolver(), Transport()
    bundle = build_channel_api_services(runtime, ai_profile=profile,
        credential_resolver=resolver, ai_transport=transport)
    assert callable(bundle.query.list_plans_for_account)
    assert callable(bundle.size_grid_management.get_grid)
    assert resolver.calls == transport.calls == 0
