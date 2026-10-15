from __future__ import annotations

import datetime as dt

import pytest

from commerce_ops.application.ai import AiRunResult, AiRunStatus, ProfileSnapshot
from commerce_ops.application.ai.contracts import AiCapability, ProviderKind
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.channel.optional_attributes import OptionalAttributeInputSnapshot
from commerce_ops.application.channel.size_grid_guidance import ChannelSizeGridGuidanceService
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConfigurationError, ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError

NOW = dt.datetime(2026, 10, 15, tzinfo=dt.timezone.utc)


def _profile() -> ProfileSnapshot:
    return ProfileSnapshot(profile_key="size-guidance", task_type="size-guidance",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE, base_url="https://example.test/v1", model="fake-model",
        prompt_version="size-guidance.v1", schema_version="size-guidance.v1",
        capabilities=(AiCapability.TEXT,), credential_ref="fake-ref")


def _ctx(*caps: Capability) -> ExecutionContext:
    return ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset(caps))


def _account(channel=Channel.MERCADO_LIBRE, status=ChannelAccountStatus.ENABLED):
    return ChannelAccount(channel=channel, channel_account_key="acct", display_name="Demo",
                          credential_ref="fake-ref", status=status)


class _Accounts:
    def __init__(self, account=None):
        self.account = account or _account()

    def get_account(self, context, channel_account_key):
        assert context.has_capability(Capability.READ)
        return self.account


class _Inputs:
    def __init__(self, revision="rev-1"):
        self.revision = revision
        self.calls = []
        self.raw = {
            "product": {"product_name": "Camisa", "product_type_key": "clothing",
                        "facts": [{"field": "material", "value": "algodón"},
                      {"field": "capacity", "value": 5},
                                  {"field": "api_key", "value": "never-send"}]},
            "variants": [{"variant_key": "v1", "style_name": "Classic",
                          "dimensions": {"size": "M", "color": "azul", "credential_token": "never-send"}},
                         {"variant_key": "v2", "style_name": "Unused", "dimensions": {"size": "L"}}],
            "source_description": "RAW DESCRIPTION MUST NEVER LEAVE",
        }

    def load_text(self, context, *, product_key, source_revision_id, hero_version_id=None):
        self.calls.append((product_key, source_revision_id))
        return OptionalAttributeInputSnapshot(source_revision_id=self.revision, hero_version_id="",
            context=self.raw, media=(), source_description="RAW DESCRIPTION MUST NEVER LEAVE")


class _MeasurementView:
    def __init__(self, revision="rev-1", records=None):
        self.revision = revision
        self.records = records if records is not None else [
            {"record_key": "m1", "sku_refs": ["SKU-1"], "size_label": "M", "measurement_type": "body",
             "values": [{"dimension": "chest", "label_es": "Pecho", "unit": "cm", "minimum": "82", "maximum": "82"}]},
            {"record_key": "m-unused", "sku_refs": ["SKU-2"], "size_label": "XL", "measurement_type": "flat",
             "values": [{"dimension": "waist", "label_es": "Cintura", "unit": "cm", "minimum": "70", "maximum": "78"}]},
        ]

    def to_public(self):
        return {"revision_id": self.revision, "records": self.records,
                "sku_options": [{"internal_sku": "SKU-1", "variant_key": "v1", "active": True},
                                {"internal_sku": "SKU-2", "variant_key": "v2", "active": True}]}


class _Measurements:
    def __init__(self, view=None): self.view = view or _MeasurementView()
    def get(self, product_key, context): return self.view


class _Revisions:
    def __init__(self, ids=None): self.ids = iter(ids or ["rev-1", "rev-1"])
    def latest(self, product_key): return type("Revision", (), {"revision_id": next(self.ids, "rev-1")})()


class _Grids:
    def __init__(self, schema=None): self.value = schema or {
        "category_id": "MLC123", "supported": True, "schema_fingerprint": "fp-123", "missing_template_attribute_ids": [],
        "validation_errors": [], "supported_measure_types": ["BODY_MEASURE"],
        "template_attributes": [{"id": "GENDER", "name": "Gender", "value_type": "list", "required": True,
            "read_only": False, "values": [{"id": "female", "name": "Female"}], "units": []}],
        "row_fields": [
            {"id": "CHEST", "name": "Chest", "value_type": "number_unit", "required": True,
             "units": ["cm"], "supported_measure_types": ["BODY_MEASURE"], "min_value": 1, "max_value": 200},
            {"id": "SIZE_ENUM", "name": "Size enum", "value_type": "list", "required": True,
             "values": [{"id": "M", "name": "Medium"}]},
            {"id": "SIZE", "name": "Size", "value_type": "string", "required": True},
            {"id": "FUTURE", "name": "Future", "value_type": "object", "required": True},
        ]}
    def schema(self, context, account_key, category_id, template_attributes=None): return self.value


class _Ai:
    def __init__(self, proposal): self.proposal = proposal; self.calls = []
    def run(self, request, *, timeout_seconds):
        self.calls.append((request, timeout_seconds))
        return AiRunResult(run_id=request.run_id, profile=request.profile, status=AiRunStatus.SUCCESS,
                           proposal=self.proposal, started_at=NOW, finished_at=NOW)


def _service(*, proposal=None, ai=None, account=None, revisions=None, measurements=None, grids=None, evidence=None, inputs=None):
    selected_ai = ai or _Ai(proposal or {"suggestions": [], "assumptions": []})
    return ChannelSizeGridGuidanceService(ai=selected_ai, profile=_profile(), accounts=_Accounts(account),
        inputs=inputs or _Inputs(), measurements=measurements or _Measurements(), grids=grids or _Grids(),
        revisions=revisions or _Revisions(), evidence=evidence,
        run_id_factory=lambda now: "run-1", clock=lambda: NOW)


def _request(**changes):
    value = {"channel_account_key": "acct", "product_key": "product-1", "expected_revision_id": "rev-1",
             "category_id": "MLC123", "template_attributes": {"GENDER": "female"}, "selected_skus": ["SKU-1"]}
    return {**value, **changes}


def test_suggest_uses_dynamic_schema_verified_selected_sku_sources_and_reports_every_missing_field():
    proposal = {"suggestions": [
        {"sku_ref": "sku_1", "field_id": "CHEST", "source_id": "sku_1_m_1_1_minimum", "value": "82", "assumption": ""},
        {"sku_ref": "sku_1", "field_id": "SIZE_ENUM", "source_id": "sku_1_m_1_size", "value": "M", "assumption": ""},
        {"sku_ref": "sku_1", "field_id": "SIZE", "source_id": "sku_1_m_1_size", "value": "M", "assumption": ""},
    ], "assumptions": []}
    ai = _Ai(proposal)
    service = _service(ai=ai)
    result = service.suggest(_ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert result["schema_fingerprint"] == "fp-123"
    assert result["candidate_template_fields"][0]["field_id"] == "GENDER"
    assert [row["internal_sku"] for row in result["suggested_rows"]] == ["SKU-1"]
    assert result["suggested_rows"][0]["values"] == {"CHEST": {"value": 82, "unit": "cm"}, "SIZE_ENUM": "M", "SIZE": "M"}
    assert {item["field_id"] for item in result["missing"]} == {"FUTURE"}
    sent = ai.calls[0][0].context
    assert "RAW DESCRIPTION MUST NEVER LEAVE" not in repr(sent)
    assert "never-send" not in repr(sent)
    assert "credential_token" not in repr(sent)
    assert "SKU-2" not in repr(sent)
    assert "flat" not in repr(sent)
    measurement_source = next(item for item in sent["sources"] if item["source_id"] == "sku_1_m_1_1_minimum")
    assert {key: measurement_source[key] for key in ("unit", "measurement_type", "dimension", "label_es", "minimum", "maximum", "bound")} == {
        "unit": "cm", "measurement_type": "body", "dimension": "chest", "label_es": "Pecho",
        "minimum": "82", "maximum": "82", "bound": "minimum",
    }
    assert result["suggested_measure_type"] == "BODY_MEASURE"


def test_measurement_type_mismatch_is_rejected_and_range_fields_require_bound_choice():
    wrong = _Grids()
    wrong.value["row_fields"][0]["supported_measure_types"] = ["CLOTHING_MEASURE"]
    proposal = {"suggestions": [{"sku_ref": "sku_1", "field_id": "CHEST", "source_id": "sku_1_m_1_1_minimum", "value": "82", "assumption": ""}], "assumptions": []}
    with pytest.raises(InvalidStateError):
        _service(proposal=proposal, grids=wrong).suggest(_ctx(Capability.READ, Capability.AI_INVOKE), **_request())

    ranged_view = _MeasurementView(records=[{"record_key": "m1", "sku_refs": ["SKU-1"], "size_label": "M", "measurement_type": "body",
        "values": [{"dimension": "waist", "label_es": "Cintura", "unit": "cm", "minimum": "70", "maximum": "78"}]}])
    schema = _Grids()
    schema.value["row_fields"] = [{"id": "WAIST", "name": "Waist", "value_type": "number_unit", "required": True, "units": ["cm"], "supported_measure_types": ["BODY_MEASURE"]}]
    result = _service(measurements=_Measurements(ranged_view), grids=schema).suggest(_ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert result["missing"] == [{"internal_sku": "SKU-1", "field_id": "WAIST", "reason": "range_requires_user_choice"}]

    lower_schema = _Grids()
    lower_schema.value["row_fields"] = [{"id": "WAIST_FROM", "name": "Waist from", "value_type": "number_unit",
        "required": True, "units": ["cm"], "supported_measure_types": ["BODY_MEASURE"]}]
    accepted_range = _service(proposal={"suggestions": [{"sku_ref": "sku_1", "field_id": "WAIST_FROM",
        "source_id": "sku_1_m_1_1_minimum", "value": "70", "assumption": "lower endpoint from source"}],
        "assumptions": []}, measurements=_Measurements(ranged_view), grids=lower_schema).suggest(
            _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert accepted_range["suggested_rows"][0]["values"]["WAIST_FROM"] == {"value": 70, "unit": "cm"}


def test_mixed_flat_and_body_measurements_do_not_reach_ai_as_one_grid():
    view = _MeasurementView(records=[
        {"record_key": "body", "sku_refs": ["SKU-1"], "size_label": "M", "measurement_type": "body",
         "values": [{"dimension": "chest", "label_es": "Pecho", "unit": "cm", "minimum": "82", "maximum": "82"}]},
        {"record_key": "flat", "sku_refs": ["SKU-1"], "size_label": "M", "measurement_type": "flat",
         "values": [{"dimension": "waist", "label_es": "Cintura", "unit": "cm", "minimum": "38", "maximum": "38"}]},
    ])
    ai = _Ai({"suggestions": [], "assumptions": []})
    result = _service(ai=ai, measurements=_Measurements(view)).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert not ai.calls
    assert result["suggested_measure_type"] is None
    assert "choose_measure_type" in {item["reason"] for item in result["missing"]}


def test_authorization_revision_schema_and_sku_boundaries_fail_closed():
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    with pytest.raises(PermissionDeniedError):
        _service().suggest(_ctx(Capability.READ), **_request())
    with pytest.raises(InvalidArgumentError):
        _service().suggest(context, **_request(selected_skus=[]))
    with pytest.raises(InvalidArgumentError):
        _service().suggest(context, **_request(selected_skus=["SKU-404"]))
    with pytest.raises(InvalidArgumentError):
        _service(account=_account(Channel.PARIS)).suggest(context, **_request())
    with pytest.raises(InvalidArgumentError):
        _service(account=_account(status=ChannelAccountStatus.DISABLED)).suggest(context, **_request())
    with pytest.raises(InvalidArgumentError):
        _service(account=ChannelAccount(channel=Channel.MERCADO_LIBRE, channel_account_key="other",
            display_name="Demo", credential_ref="fake-ref")).suggest(context, **_request())
    with pytest.raises(ConflictError):
        _service(revisions=_Revisions(["rev-2"])).suggest(context, **_request())
    with pytest.raises(ConflictError):
        _service(measurements=_Measurements(_MeasurementView("rev-2"))).suggest(context, **_request())
    unsupported = _Grids({"category_id": "MLC123", "supported": False, "schema_fingerprint": "fp",
        "missing_template_attribute_ids": ["GENDER"], "template_attributes": [], "row_fields": []})
    result = _service(grids=unsupported).suggest(context, **_request())
    assert result["missing"] == [{"internal_sku": "", "field_id": "GENDER", "reason": "template_selection_required"}]


def test_model_cannot_invent_numeric_values_or_use_unknown_skus_or_unknown_fields():
    base = {"sku_ref": "sku_1", "field_id": "CHEST", "source_id": "sku_1_m_1_1_minimum", "value": "83", "assumption": ""}
    for item in (base, {**base, "value": "82", "sku_ref": "sku_unknown"}):
        with pytest.raises(InvalidStateError):
            _service(proposal={"suggestions": [item], "assumptions": []}).suggest(
                _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    unverified = _service(proposal={"suggestions": [{**base, "value": "82", "source_id": "fact_1"}],
                                    "assumptions": []}).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert unverified["suggested_rows"][0]["values"] == {}
    for key, malformed in (("sku_ref", ["sku_1"]), ("field_id", {"id": "CHEST"}), ("source_id", ["fact_name"])):
        with pytest.raises(InvalidStateError):
            _service(proposal={"suggestions": [{**base, key: malformed}], "assumptions": []}).suggest(
                _ctx(Capability.READ, Capability.AI_INVOKE), **_request())


def test_cross_revision_during_ai_and_invalid_model_profile_are_rejected():
    ai = _Ai({"suggestions": [], "assumptions": []})
    with pytest.raises(ConflictError):
        _service(ai=ai, revisions=_Revisions(["rev-1", "rev-2"])).suggest(
            _ctx(Capability.READ, Capability.AI_INVOKE), **_request())

    class WrongProfile:
        def run(self, request, *, timeout_seconds):
            other = ProfileSnapshot(profile_key="other", task_type="other",
                provider_kind=ProviderKind.OPENAI_COMPATIBLE, base_url="https://example.test/v1",
                model="fake-model", prompt_version="other.v1", schema_version="other.v1",
                capabilities=(AiCapability.TEXT,), credential_ref="fake-ref")
            return AiRunResult(run_id=request.run_id, profile=other, status=AiRunStatus.SUCCESS,
                proposal={"suggestions": [], "assumptions": []}, started_at=NOW, finished_at=NOW)
    with pytest.raises(ConfigurationError):
        _service(ai=WrongProfile()).suggest(_ctx(Capability.READ, Capability.AI_INVOKE), **_request())


def test_plain_number_values_keep_server_value_and_obey_official_bounds():
    grid = _Grids()
    grid.value["row_fields"] = [{"id": "CAPACITY", "name": "Capacity", "value_type": "number",
        "required": True, "min_value": 1, "max_value": 10}]
    accepted = _service(grids=grid, proposal={"suggestions": [{"sku_ref": "sku_1", "field_id": "CAPACITY",
        "source_id": "fact_2", "value": "5", "assumption": ""}], "assumptions": []}).suggest(
            _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert accepted["suggested_rows"][0]["values"]["CAPACITY"] == 5
    grid.value["row_fields"][0]["max_value"] = 4
    with pytest.raises(InvalidStateError):
        _service(grids=grid, proposal={"suggestions": [{"sku_ref": "sku_1", "field_id": "CAPACITY",
            "source_id": "fact_2", "value": "5", "assumption": ""}], "assumptions": []}).suggest(
                _ctx(Capability.READ, Capability.AI_INVOKE), **_request())


def test_source_evidence_is_revalidated_only_when_explicitly_selected():
    class Evidence:
        def __init__(self): self.calls = []
        def selected_evidence_claims(self, account, context, **kwargs):
            self.calls.append(kwargs)
            return ({"evidence_id": "ev-selected", "attribute_id": "COLOR", "value": "rojo", "label": "Color",
                     "scope": "product", "variant_key": None},)

    evidence = Evidence()
    ai = _Ai({"suggestions": [], "assumptions": []})
    service = _service(ai=ai, evidence=evidence)
    service.suggest(_ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert evidence.calls == []
    service.suggest(_ctx(Capability.READ, Capability.AI_INVOKE), **_request(
        evidence_preview_id="preview-valid", approved_evidence_ids=["ev-selected"]))
    assert evidence.calls[0]["approved_evidence_ids"] == ["ev-selected"]
    request = ai.calls[-1][0]
    assert any(item.get("source_id") == "evidence_1" and item.get("value") == "rojo"
               for item in request.context["sources"])
    assert "RAW DESCRIPTION MUST NEVER LEAVE" not in repr(request.context)
    with pytest.raises(InvalidArgumentError):
        service.suggest(_ctx(Capability.READ, Capability.AI_INVOKE), **_request(
            evidence_preview_id="preview-valid", approved_evidence_ids=[]))


def test_variant_source_evidence_is_limited_to_matching_selected_skus():
    class Evidence:
        def selected_evidence_claims(self, account, context, **kwargs):
            return ({"evidence_id": "ev-v1", "attribute_id": "COLOR", "value": "rojo", "label": "Color",
                     "scope": "variant", "variant_key": "v1"},)

    measurements = _Measurements(_MeasurementView(records=[]))
    grid = _Grids()
    grid.value["row_fields"] = [{"id": "COLOR", "name": "Color", "value_type": "string", "required": True}]
    params = _request(selected_skus=["SKU-1", "SKU-2"], evidence_preview_id="preview-valid",
                      approved_evidence_ids=["ev-v1"])
    ai = _Ai({"suggestions": [], "assumptions": []})
    result = _service(ai=ai, evidence=Evidence(), measurements=measurements, grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **params)
    evidence_sources = [item for item in ai.calls[0][0].context["sources"]
                       if item["source"] == "approved_original_evidence"]
    assert len(evidence_sources) == 1
    assert evidence_sources[0]["sku_ref"] == "sku_1"
    assert evidence_sources[0]["scope"] == "variant"
    assert evidence_sources[0]["variant_key"] == "v1"
    assert result["missing"] == [{"internal_sku": "SKU-1", "field_id": "COLOR", "reason": "model_omitted"},
                                 {"internal_sku": "SKU-2", "field_id": "COLOR", "reason": "no_confirmed_source"}]

    cross_variant = _service(ai=_Ai({"suggestions": [{"sku_ref": "sku_2", "field_id": "COLOR",
        "source_id": "evidence_1_sku_1", "value": "rojo", "assumption": ""}], "assumptions": []}),
        evidence=Evidence(), measurements=measurements, grids=grid)
    with pytest.raises(InvalidStateError):
        cross_variant.suggest(_ctx(Capability.READ, Capability.AI_INVOKE), **params)


def test_unknown_selected_evidence_scope_is_rejected():
    class Evidence:
        def selected_evidence_claims(self, account, context, **kwargs):
            return ({"evidence_id": "ev-unknown", "attribute_id": "COLOR", "value": "rojo", "label": "Color",
                     "scope": "global", "variant_key": None},)

    with pytest.raises(InvalidStateError):
        _service(evidence=Evidence()).suggest(
            _ctx(Capability.READ, Capability.AI_INVOKE),
            **_request(evidence_preview_id="preview-valid", approved_evidence_ids=["ev-unknown"]))


def test_complete_unit_bearing_formal_facts_fill_exact_and_explicit_range_fields():
    inputs = _Inputs()
    inputs.raw["product"]["facts"] = [{"field": "waist", "value": "70–78 cm"}]
    grid = _Grids()
    grid.value["supported_measure_types"] = ["BODY_MEASURE"]
    grid.value["row_fields"] = [{"id": "WAIST_FROM", "name": "Waist from", "value_type": "number_unit",
        "required": True, "units": ["cm"], "supported_measure_types": [], "min_value": 1, "max_value": 200}]
    ai = _Ai({"suggestions": [{"sku_ref": "sku_1", "field_id": "WAIST_FROM",
        "source_id": "fact_1_numeric_minimum", "value": "70", "assumption": ""}], "assumptions": []})
    result = _service(ai=ai, inputs=inputs, grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **_request(confirmed_measure_type="BODY_MEASURE"))
    assert result["suggested_rows"][0]["values"]["WAIST_FROM"] == {"value": 70, "unit": "cm"}
    source = next(item for item in ai.calls[0][0].context["sources"]
                  if item["source_id"] == "fact_1_numeric_minimum")
    assert source["source"] == "formal_product_fact"
    assert source["value"] == "70–78 cm"
    assert (source["numeric_value"], source["unit"], source["bound"]) == ("70", "cm", "minimum")

    inputs.raw["product"]["facts"] = [{"field": "chest", "value": "82 cm"}]
    grid.value["row_fields"] = [{"id": "CHEST", "name": "Chest", "value_type": "number_unit",
        "required": True, "units": ["cm"], "supported_measure_types": []}]
    exact = _service(ai=_Ai({"suggestions": [{"sku_ref": "sku_1", "field_id": "CHEST",
        "source_id": "fact_1_numeric_exact", "value": "82", "assumption": ""}], "assumptions": []}),
        inputs=inputs, grids=grid).suggest(_ctx(Capability.READ, Capability.AI_INVOKE),
                                           **_request(confirmed_measure_type="BODY_MEASURE"))
    assert exact["suggested_rows"][0]["values"]["CHEST"] == {"value": 82, "unit": "cm"}

    needs_type = _service(ai=_Ai({"suggestions": [], "assumptions": []}), inputs=inputs, grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert needs_type["missing"] == [{"internal_sku": "SKU-1", "field_id": "CHEST",
                                       "reason": "measurement_type_requires_user_choice"}]


@pytest.mark.parametrize("fact_value", ["about 82 cm", "82", "cotton 82 cm"])
def test_prose_or_unitless_numbers_cannot_become_measurements(fact_value):
    inputs = _Inputs()
    inputs.raw["product"]["facts"] = [{"field": "chest", "value": fact_value}]
    grid = _Grids()
    grid.value["row_fields"] = [{"id": "CHEST", "name": "Chest", "value_type": "number_unit",
        "required": True, "units": ["cm"], "supported_measure_types": []}]
    ai = _Ai({"suggestions": [{"sku_ref": "sku_1", "field_id": "CHEST",
        "source_id": "fact_1", "value": fact_value, "assumption": ""}], "assumptions": []})
    result = _service(ai=ai, inputs=inputs, grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert result["suggested_rows"][0]["values"] == {}
    assert result["missing"] == [{"internal_sku": "SKU-1", "field_id": "CHEST",
                                   "reason": "source_not_exact_numeric"}]


def test_exact_numeric_source_requires_explicit_field_semantic_match():
    inputs = _Inputs()
    inputs.raw["product"]["facts"] = [{"field": "material", "value": "82 cm"}]
    grid = _Grids()
    grid.value["supported_measure_types"] = []
    grid.value["row_fields"] = [{"id": "CHEST", "name": "Chest", "value_type": "number_unit",
        "required": True, "units": ["cm"], "supported_measure_types": []}]
    result = _service(ai=_Ai({"suggestions": [], "assumptions": []}), inputs=inputs, grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert result["missing"] == [{"internal_sku": "SKU-1", "field_id": "CHEST",
                                   "reason": "no_confirmed_source"}]


def test_explicit_numeric_range_stays_missing_when_field_has_no_endpoint_semantics():
    inputs = _Inputs()
    inputs.raw["product"]["facts"] = [{"field": "waist", "value": "70–78 cm"}]
    grid = _Grids()
    grid.value["supported_measure_types"] = []
    grid.value["row_fields"] = [{"id": "WAIST", "name": "Waist", "value_type": "number_unit",
        "required": True, "units": ["cm"], "supported_measure_types": []}]
    result = _service(ai=_Ai({"suggestions": [], "assumptions": []}), inputs=inputs, grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **_request())
    assert result["missing"] == [{"internal_sku": "SKU-1", "field_id": "WAIST",
                                   "reason": "range_requires_user_choice"}]


def test_approved_numeric_evidence_keeps_variant_scope_and_requires_schema_unit():
    class Evidence:
        def selected_evidence_claims(self, account, context, **kwargs):
            return ({"evidence_id": "ev-chest", "attribute_id": "CHEST", "value": "82 cm",
                     "label": "Chest", "scope": "variant", "variant_key": "v1"},)

    grid = _Grids()
    grid.value["supported_measure_types"] = ["BODY_MEASURE"]
    grid.value["row_fields"] = [{"id": "CHEST", "name": "Chest", "value_type": "number_unit",
        "required": True, "units": ["cm"], "supported_measure_types": []}]
    ai = _Ai({"suggestions": [{"sku_ref": "sku_1", "field_id": "CHEST",
        "source_id": "evidence_1_sku_1_numeric_exact", "value": "82", "assumption": ""}], "assumptions": []})
    params = _request(evidence_preview_id="preview-valid", approved_evidence_ids=["ev-chest"])
    params["confirmed_measure_type"] = "BODY_MEASURE"
    result = _service(ai=ai, evidence=Evidence(), grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **params)
    assert result["suggested_rows"][0]["values"]["CHEST"] == {"value": 82, "unit": "cm"}
    used = next(item for item in result["sources"] if item["field_id"] == "CHEST")
    assert (used["source"], used["scope"], used["variant_key"]) == (
        "approved_original_evidence", "variant", "v1")

    grid.value["row_fields"][0]["units"] = ["in"]
    missing = _service(ai=_Ai({"suggestions": [], "assumptions": []}), evidence=Evidence(), grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE), **params)
    assert missing["missing"] == [{"internal_sku": "SKU-1", "field_id": "CHEST",
                                    "reason": "unit_not_supported_by_schema"}]


def test_confirmed_measure_type_is_user_selected_schema_bound_and_never_overrides_records():
    inputs = _Inputs()
    inputs.raw["product"]["facts"] = [{"field": "chest", "value": "82 cm"}]
    grid = _Grids()
    grid.value["supported_measure_types"] = ["BODY_MEASURE", "CLOTHING_MEASURE"]
    grid.value["row_fields"] = [{"id": "CHEST", "name": "Chest", "value_type": "number_unit",
        "required": True, "units": ["cm"], "supported_measure_types": ["BODY_MEASURE", "CLOTHING_MEASURE"]}]

    for invalid in ("BODY", ["BODY_MEASURE"], {"type": "BODY_MEASURE"}):
        with pytest.raises(InvalidArgumentError):
            _service(inputs=inputs, grids=grid).suggest(
                _ctx(Capability.READ, Capability.AI_INVOKE), **_request(confirmed_measure_type=invalid))

    unsupported_grid = _Grids()
    unsupported_grid.value["supported_measure_types"] = ["BODY_MEASURE"]
    with pytest.raises(InvalidArgumentError) as unsupported:
        _service(inputs=inputs, grids=unsupported_grid).suggest(
            _ctx(Capability.READ, Capability.AI_INVOKE),
            **_request(confirmed_measure_type="CLOTHING_MEASURE"))
    assert unsupported.value.details["reason"] == "unsupported_by_schema"

    ai = _Ai({"suggestions": [{"sku_ref": "sku_1", "field_id": "CHEST",
        "source_id": "fact_1_numeric_exact", "value": "82", "assumption": ""}], "assumptions": []})
    result = _service(ai=ai, inputs=inputs, grids=grid).suggest(
        _ctx(Capability.READ, Capability.AI_INVOKE),
        **_request(confirmed_measure_type="BODY_MEASURE"))
    sources = ai.calls[0][0].context["sources"]
    fact = next(item for item in sources if item["source_id"] == "fact_1_numeric_exact")
    assert (fact["measurement_type"], fact["measure_type_source"]) == (
        "BODY_MEASURE", "user_confirmed_measure_type")
    existing = next(item for item in sources if item["source_id"] == "sku_1_m_1_1_minimum")
    assert existing["measurement_type"] == "body"
    assert "measure_type_source" not in existing
    assert result["suggested_rows"][0]["values"]["CHEST"] == {"value": 82, "unit": "cm"}
    used = next(item for item in result["sources"] if item["field_id"] == "CHEST")
    assert (used["measurement_type"], used["measure_type_source"]) == (
        "BODY_MEASURE", "user_confirmed_measure_type")

    with pytest.raises(InvalidArgumentError) as conflict:
        _service(inputs=inputs, grids=grid).suggest(
            _ctx(Capability.READ, Capability.AI_INVOKE),
            **_request(confirmed_measure_type="CLOTHING_MEASURE"))
    assert conflict.value.details["reason"] == "conflicts_with_measurements"
