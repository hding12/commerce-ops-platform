"""Application strict P2 text advisory contract tests."""
from __future__ import annotations

import json

import pytest

from commerce_ops.application.contracts import Capability, InvalidArgumentError
from commerce_ops.application.channel.adapter import CategoryAttribute
from commerce_ops.application.channel.optional_attributes import OptionalAttributeInputSnapshot
from test_channel_optional_attributes import (
    Harness, _catalog_attributes, _ctx, _profile, _snapshot, _account, FakeCatalog, FakeInputs,
)


class TextInputs(FakeInputs):
    def __init__(self, snapshot=None):
        super().__init__(snapshot)
        self.text_calls = []

    def load_text(self, context, **kwargs):
        self.text_calls.append(dict(kwargs))
        return self.snapshot


def _harness(source="Mujer"):
    base = _snapshot(context={
        "product": {"product_key": "p-1", "facts": []}, "variants": [],
    }, media=())
    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id=base.source_revision_id, hero_version_id="", context=base.context,
        media=(), source_description=source,
    ))
    catalog = FakeCatalog(attributes=(
        CategoryAttribute("GENDER", required=True), *_catalog_attributes(),
    ))
    h = Harness(catalog=catalog, inputs=inputs)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v1",
        schema_version="channel_attributes_evidence_v1",
    )
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert preview["mode"] == "text"
    return h, inputs, context, preview


def _payload(candidates, claim_id, *, gender="Mujer", changes=None):
    rows = []
    for attribute_id in candidates:
        if attribute_id == "GENDER" and gender is not None:
            row = {"attribute_id": attribute_id, "value": gender,
                   "evidence_ids": [claim_id], "confidence": "high",
                   "state": "suggested", "blank_reason": ""}
        else:
            row = {"attribute_id": attribute_id, "value": "", "evidence_ids": [],
                   "confidence": "none", "state": "blank", "blank_reason": "no_evidence"}
        rows.append(row)
    if changes:
        for key, value in changes.items():
            if key == "rows":
                rows = value
    return {"schema_version": "attribute-advisory.v1", "product_attributes": rows,
            "variant_attributes": [], "conflicts": []}


def _candidates(h):
    return [item.attribute_id for item in h.catalog.attributes
            if not item.required and not item.allow_variations and not item.read_only
            and item.attribute_id not in {"PRICE", "SALE_PRICE", "UNIT_COST"}]


def _suggest(h, context, preview, claim_id, payload):
    h.provider.raw_text = json.dumps(payload)
    return h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(claim_id,),
    )


def test_text_preview_requires_explicit_approval_and_keeps_source_local():
    h, inputs, context, preview = _harness("Mujer")
    assert preview["claims"][0]["attribute_id"] == "GENDER"
    assert h.provider.calls == []
    claim_id = preview["claims"][0]["evidence_id"]
    payload = _payload(["GENDER", "MLC-MATERIAL", "MLC-FIT"], claim_id)
    result = _suggest(h, context, preview, claim_id, payload)
    assert dict(result.attributes)["GENDER"] == "Mujer"
    assert inputs.text_calls
    request = h.provider.calls[0][0]
    assert "source_description" not in request.context
    assert "Mujer" in repr(request.context)
    assert "rev-2" not in repr(request.context)


def test_text_advisory_rejects_bad_contract_after_valid_preview():
    h, _, context, preview = _harness()
    claim_id = preview["claims"][0]["evidence_id"]
    payload = _payload(["GENDER", "MLC-MATERIAL", "MLC-FIT"], claim_id)
    payload["top"] = True
    h.provider.raw_text = json.dumps(payload)
    with pytest.raises(InvalidArgumentError) as error:
        h.service.suggest(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
            approved_evidence_ids=(claim_id,),
        )
    assert error.value.details["reason"] == "schema_mismatch"
    assert len(h.provider.calls) == 1


@pytest.mark.parametrize(("row_mutation", "reason"), [
    (lambda rows, claim: [{**row, "attribute_id": "UNKNOWN"} if row["attribute_id"] == "GENDER" else row for row in rows], "unknown_or_missing_attribute"),
    (lambda rows, claim: [{**row, "evidence_ids": ["ev_forged"]} if row["attribute_id"] == "GENDER" else row for row in rows], "unknown_evidence"),
    (lambda rows, claim: [{**row, "value": "Hombre"} if row["attribute_id"] == "GENDER" else row for row in rows], "evidence_scope_mismatch"),
])
def test_rejects_unknown_fields_and_evidence_with_current_preview(row_mutation, reason):
    h, _, context, preview = _harness()
    claim_id = preview["claims"][0]["evidence_id"]
    payload = _payload(["GENDER", "MLC-MATERIAL", "MLC-FIT"], claim_id)
    payload["product_attributes"] = row_mutation(payload["product_attributes"], claim_id)
    h.provider.raw_text = json.dumps(payload)
    with pytest.raises(InvalidArgumentError) as error:
        h.service.suggest(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
            approved_evidence_ids=(claim_id,),
        )
    assert error.value.details["reason"] == reason
    assert len(h.provider.calls) == 1


def test_locked_required_gender_is_not_sent_or_returned():
    h, _, context, preview = _harness()
    claim_id = preview["claims"][0]["evidence_id"]
    payload = _payload(["MLC-MATERIAL", "MLC-FIT"], claim_id)
    h.provider.raw_text = json.dumps(payload)
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(claim_id,),
        locked_attributes=("GENDER", "MLC-MATERIAL", "MLC-FIT", "MLC-REQUIRED"),
    )
    assert "GENDER" not in dict(result.attributes)
    assert dict(result.unfilled_attributes)["GENDER"] == "manual_value_locked"
    assert h.provider.calls == []


def test_no_evidence_returns_diagnostics_without_calling_ai():
    h, inputs, context, _ = _harness(source=None)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert h.provider.calls == []
    assert set(dict(result.unfilled_attributes).values()) == {"no_evidence"}
    assert inputs.text_calls


def test_current_attribute_is_local_allowlisted_evidence_without_human_provenance():
    from commerce_ops.application.channel.attribute_evidence import build_evidence_preview

    h, inputs, context, _ = _harness(source=None)
    input_context = {"product": {"product_key": "p-1", "facts": [
        {"field": "material", "value": "Cotton"},
    ]}, "variants": []}
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context=input_context,
        media=(), source_description=None,
    )
    h.catalog.attributes = (
        CategoryAttribute("GENDER", required=True),
        CategoryAttribute("MATERIAL", domain=("Algodón",), value_type="list"),
        CategoryAttribute("MLC-FIT"),
    )
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    current = build_evidence_preview(
        source_description=None, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", context=input_context,
    ).claims[0]
    assert preview["claims"] == []
    payload = _payload(["GENDER", "MATERIAL", "MLC-FIT"], current.evidence_id,
                       gender=None)
    payload["product_attributes"][1] = {
        "attribute_id": "MATERIAL", "value": "Algodón",
        "evidence_ids": [current.evidence_id], "confidence": "high",
        "state": "suggested", "blank_reason": "",
    }
    h.provider.raw_text = json.dumps(payload)
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )
    assert dict(result.attributes)["MATERIAL"] == "Algodón"
    ledger = h.provider.calls[0][0].context["evidence_ledger"]
    assert ledger[0]["source_type"] == "current_attribute"
    assert ledger[0]["author_kind"] == "unknown"
    assert ledger[0]["confirmed"] is False
    assert ledger[0]["recorded_at"] is None and ledger[0]["model_id"] is None
    assert ledger[0]["revision_id"].startswith("rv_")
    assert ledger[0]["revision_id"] != "rev-2"


def test_brand_stays_out_of_text_model_candidate_allowlist():
    h, _, context, _ = _harness()
    h.catalog.attributes = (*h.catalog.attributes, CategoryAttribute("BRAND"))
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    claim_id = preview["claims"][0]["evidence_id"]
    payload = _payload(["GENDER", "MLC-MATERIAL", "MLC-FIT"], claim_id)
    h.provider.raw_text = json.dumps(payload)
    h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(claim_id,),
    )
    request_context = h.provider.calls[0][0].context
    assert all(item["attribute_id"] != "BRAND"
               for item in request_context["request"]["product_attributes"])


def test_malformed_nested_model_fields_fail_with_contract_error():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    claim = EvidenceClaim("ev-1", "GENDER", "Mujer", "synthetic")
    row = {"attribute_id": "GENDER", "value": "Mujer", "evidence_ids": ["ev-1"],
           "confidence": [], "state": "suggested", "blank_reason": ""}
    output = {"schema_version": "attribute-advisory.v1", "product_attributes": [row],
              "variant_attributes": [], "conflicts": []}
    with pytest.raises(InvalidArgumentError) as error:
        parse_advisory_output(output, product_attributes=(CategoryAttribute("GENDER"),),
                              variant_attributes=(), variant_keys=(), claims=(claim,))
    assert error.value.details["reason"] == "invalid_suggestion"


def test_preview_is_actor_bound_and_expires():
    h, _, context, preview = _harness()
    claim_id = preview["claims"][0]["evidence_id"]
    h.provider.raw_text = json.dumps(_payload(["GENDER", "MLC-MATERIAL", "MLC-FIT"], claim_id))
    other_actor = _ctx(Capability.READ, Capability.AI_INVOKE)
    object.__setattr__(other_actor, "actor", "another-editor")
    with pytest.raises(InvalidArgumentError, match="evidence preview"):
        h.service.suggest(
            _account(), other_actor, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
            approved_evidence_ids=(claim_id,),
        )

    original_reads = len(h.inputs.text_calls)
    from datetime import timedelta
    from test_channel_optional_attributes import T0
    h.service._clock = lambda: T0 + timedelta(seconds=901)
    with pytest.raises(InvalidArgumentError) as error:
        h.service.suggest(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
            approved_evidence_ids=(claim_id,),
        )
    assert error.value.details["reason"] == "evidence_preview_expired"
    assert len(h.inputs.text_calls) == original_reads


def test_preview_timestamp_cannot_be_changed_to_extend_approval():
    from datetime import timedelta
    from test_channel_optional_attributes import T0
    h, _, context, preview = _harness()
    claim_id = preview["claims"][0]["evidence_id"]
    h.service._clock = lambda: T0 + timedelta(seconds=901)
    _, _, digest = preview["evidence_preview_id"].split("_", 2)
    changed_id = f"ep_{int(h.service._clock().timestamp())}_{digest}"
    with pytest.raises(InvalidArgumentError) as error:
        h.service.suggest(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=changed_id,
            approved_evidence_ids=(claim_id,),
        )
    assert error.value.details["reason"] == "evidence_preview_mismatch"
    assert h.provider.calls == []


def test_product_wide_color_does_not_become_variant_evidence():
    h, _, context, _ = _harness("color: Rojo")
    h.catalog.attributes = (*h.catalog.attributes,
        CategoryAttribute("COLOR", allow_variations=True))
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert preview["claims"] == []
    h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )
    assert h.provider.calls == []


def test_only_unsupported_numeric_evidence_skips_model_call():
    h, _, context, _ = _harness("材质：棉")
    h.catalog.attributes = (CategoryAttribute("MATERIAL", value_type="number"),
                            CategoryAttribute("GENDER", required=True))
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=tuple(c["evidence_id"] for c in preview["claims"]),
    )
    assert h.provider.calls == []
    assert dict(result.unfilled_attributes)["MATERIAL"] == "schema_mismatch"


def test_known_conflict_is_excluded_before_model_without_blocking_gender():
    h, _, context, _ = _harness('女款；材质：棉；材质：聚酯')
    h.catalog.attributes=(CategoryAttribute('GENDER',required=True),CategoryAttribute('MATERIAL'))
    preview=h.service.preview_evidence(_account(),context,'p-1','rev-2','MLC1051')
    gender=next(c for c in preview['claims'] if c['attribute_id']=='GENDER')
    h.provider.raw_text=json.dumps(_payload(['GENDER'],gender['evidence_id']))
    result=h.service.suggest(_account(),context,product_key='p-1',source_revision_id='rev-2',
        category_id='MLC1051',evidence_preview_id=preview['evidence_preview_id'],
        approved_evidence_ids=[c['evidence_id'] for c in preview['claims']])
    assert dict(result.attributes)=={'GENDER':'Mujer'}
    assert dict(result.unfilled_attributes)=={'MATERIAL':'conflicting_evidence'}
    request=h.provider.calls[0][0].context
    assert [a['attribute_id'] for a in request['request']['product_attributes']]==['GENDER']
    assert all(c['attribute_id']=='GENDER' for c in request['evidence_ledger'])
