"""Application strict P2 text advisory contract tests."""
from __future__ import annotations

import json
import hashlib

import pytest

from commerce_ops.application.contracts import (
    Capability, ConfigurationError, InvalidArgumentError, InvalidStateError,
)
from commerce_ops.application.channel.adapter import (
    CategoryAttribute, CategoryAttributeValueLabel, AttributeSchemaResult,
)
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.attribute_advisory import PARIS_COMPLETE_ADVISORY_PROMPT
from commerce_ops.application.channel.optional_attributes import (
    OptionalAttributeInputSnapshot, _advisory_output_schema, _request_attribute_metadata, _variant_keys,
)
from commerce_ops.application.ai import (
    AiRunMedia, AiRunResult, ProviderTextResponse, ProviderTransportError,
)
from commerce_ops.application.ai.service import AiService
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


class BoundInputs:
    def __init__(self, *, source="Mujer", first_color="Rojo"):
        first, second = b"synthetic-first-hero", b"synthetic-second-hero"
        sha_first, sha_second = hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest()
        self.bound = OptionalAttributeInputSnapshot(
            source_revision_id="rev-2", hero_version_id="hero-ready",
            context={
                "product": {"product_key": "p-1", "product_name": "Producto", "facts": []},
                "variants": [
                    {"variant_key": "v-1", "style_key": "style-secret", "style_name": "Estilo",
                     "dimensions": {"color": first_color} if first_color else {}, "image_id": sha_first},
                    {"variant_key": "v-2", "style_key": "style-secret", "style_name": "Estilo",
                     "dimensions": {}, "image_id": sha_second},
                ],
                "images": [
                    {"position": 1, "image_id": sha_first, "variant_keys": ["v-1"]},
                    {"position": 2, "image_id": sha_second, "variant_keys": ["v-2"]},
                ],
            },
            media=(AiRunMedia(sha_first, "image/png", sha_first, first),
                   AiRunMedia(sha_second, "image/png", sha_second, second)),
        )
        self.text = OptionalAttributeInputSnapshot(
            source_revision_id="rev-2", hero_version_id="", context={
                "product": {"product_key": "p-1", "product_name": "Producto", "facts": []},
                "variants": [
                    {"variant_key": "v-1", "style_key": "style-secret", "style_name": "Estilo",
                     "dimensions": {"color": first_color} if first_color else {}},
                    {"variant_key": "v-2", "style_key": "style-secret", "style_name": "Estilo",
                     "dimensions": {}},
                ], "images": [],
            }, media=(), source_description=source,
        )
        self.calls = []

    def load(self, context, **kwargs):
        self.calls.append(("bound", dict(kwargs)))
        return self.bound

    def load_text(self, context, **kwargs):
        self.calls.append(("text", dict(kwargs)))
        return self.text


class BoundProvider:
    def __init__(self):
        self.calls = []

    def complete(self, request, *, timeout_seconds):
        self.calls.append((request, timeout_seconds))
        context = request.context
        visual = context.get("visual_evidence", [])
        ledger = context["evidence_ledger"]
        product_rows = []
        for item in context["request"]["product_attributes"]:
            claim = next((claim for claim in ledger if claim["attribute_id"] == item["attribute_id"]), None)
            if claim:
                product_rows.append({"attribute_id": item["attribute_id"],
                    "value": claim["value_or_span"], "evidence_ids": [claim["evidence_id"]],
                    "confidence": "high", "state": "suggested", "blank_reason": ""})
            else:
                product_rows.append({"attribute_id": item["attribute_id"], "value": "",
                    "evidence_ids": [], "confidence": "none", "state": "blank",
                    "blank_reason": "no_evidence"})
        variant_rows = []
        for item in context["request"]["variant_attributes"]:
            aid, key = item["attribute_id"], item["variant_key"]
            visual_ref = next((row["evidence_id"] for row in visual
                               if row["attribute_id"] == aid and row["variant_key"] == key), None)
            text_claim = next((claim for claim in ledger if claim["attribute_id"] == aid
                               and claim["scope"] == "variant" and claim["variant_key"] == key), None)
            if visual_ref:
                value, refs = ("Rayas" if aid == "PATTERN" else "Azul"), [visual_ref]
                confidence, state, reason = "high", "suggested", ""
            elif text_claim:
                value, refs = text_claim["value_or_span"], [text_claim["evidence_id"]]
                confidence, state, reason = "high", "suggested", ""
            else:
                value, refs = "", []
                confidence, state, reason = "none", "blank", "no_evidence"
            variant_rows.append({"attribute_id": aid, "variant_key": key, "value": value,
                "evidence_ids": refs, "confidence": confidence, "state": state,
                "blank_reason": reason})
        return ProviderTextResponse(raw_text=json.dumps({
            "schema_version": "attribute-advisory.v1", "product_attributes": product_rows,
            "variant_attributes": variant_rows, "conflicts": [],
        }))


def test_paris_large_enum_metadata_compresses_against_safe_facts_and_reports_incomplete_search():
    labels = tuple(CategoryAttributeValueLabel(f"id-{index}", name) for index, name in enumerate((
        "Marca sin relación", "Alfombra decorativa", "Genérica", "No aplica", "Marca alternativa",
        *[f"Opción sin relación {index}" for index in range(2000)],
    )))
    attribute = CategoryAttribute(
        attribute_id="BRAND", name="Marca", value_type="list",
        domain=tuple(item.value_id for item in labels), value_labels=labels,
    )
    context = {"product": {"product_name": "Alfombra decorativa", "facts": []}, "variants": []}

    metadata = _request_attribute_metadata(
        attribute, include_required=True, paris=True, product_context=context)

    search = metadata["domain_candidate_search"]
    assert metadata.get("value_labels")
    assert search["complete"] is False
    assert search["official_option_count"] == len(labels)
    assert search["candidate_count"] < len(labels)
    assert {item["label"] for item in metadata["value_labels"]} >= {
        "Alfombra decorativa", "Genérica", "No aplica"}
    assert metadata["domain"] == [item["value_id"] for item in metadata["value_labels"]]
    assert len(metadata["domain"]) < len(attribute.domain)
    assert search["unmatched_fact_tokens"] is False
    # The model projection is compressed, while the official full domain stays
    # intact for the output parser's strict validation.
    assert len(attribute.domain) == len(labels)

    unmatched = _request_attribute_metadata(
        attribute, include_required=True, paris=True,
        product_context={"product": {"product_name": "Sin coincidencia"}, "variants": []})
    assert unmatched["domain_candidate_search"]["unmatched_fact_tokens"] is True
    assert "No aplica" in {item["label"] for item in unmatched["value_labels"]}
    assert "candidate_retrieval_incomplete" in PARIS_COMPLETE_ADVISORY_PROMPT

    ordinary = CategoryAttribute(
        attribute_id="COLOR", value_type="list",
        domain=tuple(f"color-{index}" for index in range(100)),
    )
    ordinary_metadata = _request_attribute_metadata(
        ordinary, include_required=True, paris=True, product_context={})
    assert "domain_candidate_search" not in ordinary_metadata
    assert len(ordinary_metadata["domain"]) == 100

    unlabeled = CategoryAttribute(
        attribute_id="CODE", value_type="list",
        domain=tuple(f"code-{index}" for index in range(1005)),
    )
    unlabeled_metadata = _request_attribute_metadata(
        unlabeled, include_required=True, paris=True, product_context={})
    assert len(unlabeled_metadata["domain"]) == 64
    assert unlabeled_metadata["domain_candidate_search"]["complete"] is False


def test_paris_large_enum_candidates_stay_within_limit_and_match_generic_labels_exactly():
    from commerce_ops.application.channel.optional_attributes import _PARIS_DOMAIN_CANDIDATE_LIMIT

    labels = tuple(CategoryAttributeValueLabel(f"id-{index}", label) for index, label in enumerate((
        *[f"CERRAMIENTOS SIN MARCA modelo {index}" for index in range(100)],
        "Marca alternativa", "Sin marca", "Acme",
        *[f"Opción {index}" for index in range(2000)],
    )))
    attribute = CategoryAttribute(
        attribute_id="BRAND", name="Marca", value_type="list",
        domain=tuple(item.value_id for item in labels), value_labels=labels,
    )

    metadata = _request_attribute_metadata(
        attribute, include_required=True, paris=True,
        product_context={"product": {"product_name": "Camiseta", "facts": [
            {"value": "Acme"}]}, "variants": []})
    candidates = {item["label"] for item in metadata["value_labels"]}

    assert metadata["domain_candidate_search"]["candidate_count"] <= _PARIS_DOMAIN_CANDIDATE_LIMIT
    assert len(metadata["domain"]) <= _PARIS_DOMAIN_CANDIDATE_LIMIT
    assert "Sin marca" in candidates
    assert "Acme" in candidates
    assert not any(label.startswith("CERRAMIENTOS SIN MARCA") for label in candidates)


def test_paris_large_enum_candidates_prioritize_exact_generic_brand_synonyms():
    labels = tuple(CategoryAttributeValueLabel(f"id-{index}", label) for index, label in enumerate((
        "Marca genérica", "Generic brand", "Sin marca comercial",
        "CERRAMIENTOS SIN MARCA modelo",
        *[f"Opción {index}" for index in range(2000)],
    )))
    attribute = CategoryAttribute(
        "BRAND", name="Marca", value_type="list",
        domain=tuple(item.value_id for item in labels), value_labels=labels,
    )

    metadata = _request_attribute_metadata(
        attribute, include_required=True, paris=True,
        product_context={"product": {"product_name": "Producto", "facts": []},
                         "variants": []})

    candidates = {item["label"] for item in metadata["value_labels"]}
    assert {"Marca genérica", "Generic brand", "Sin marca comercial"} <= candidates
    assert not any(label.startswith("CERRAMIENTOS SIN MARCA") for label in candidates)


def test_paris_generic_brand_policy_requires_unknown_brand_and_official_generic_candidates():
    from commerce_ops.application.channel.optional_attributes import (
        _generic_brand_operator_policy, _has_explicit_brand_fact,
    )

    attribute = CategoryAttribute(
        "brand-uuid", name="Marca", value_type="list",
        domain=("generic-id", "fake-id", "category-no-brand"),
        value_labels=(CategoryAttributeValueLabel("generic-id", "Genérica"),
                      CategoryAttributeValueLabel("fake-id", "Marca especial"),
                      CategoryAttributeValueLabel("category-no-brand", "CERRAMIENTOS SIN MARCA")),
    )
    policy = _generic_brand_operator_policy(attribute)
    assert policy is not None
    assert policy["source_type"] == "operator_policy"
    assert policy["allowed_values"] == [{"value_id": "generic-id", "label": "Genérica"}]
    assert not _has_explicit_brand_fact(attribute, {"product": {"facts": []}}, ())
    assert _has_explicit_brand_fact(attribute, {
        "product": {"facts": [{"field": "brand-uuid", "value": "unmapped brand"}]},
    }, ())


@pytest.mark.parametrize(("policy_attribute_id", "selected_value"), [
    ("brand-uuid", "fake-id"),
    ("other-brand-uuid", "generic-id"),
])
def test_paris_operator_policy_rejects_non_generic_values_and_cross_target(
        policy_attribute_id, selected_value):
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output

    attribute = CategoryAttribute(
        "brand-uuid", name="Marca", value_type="list", domain=("generic-id", "fake-id"),
    )
    policy = {"policy_id": "op_brand", "source_type": "operator_policy",
              "attribute_id": policy_attribute_id, "scope": "product", "variant_key": "",
              "policy": "brand_generic_default",
              "allowed_values": [{"value_id": "generic-id", "label": "Genérica"}]}
    proposal = {"schema_version": "attribute-advisory.v1", "product_attributes": [{
        "attribute_id": "brand-uuid", "value": selected_value, "evidence_ids": ["op_brand"],
        "confidence": "medium", "state": "suggested", "blank_reason": "",
    }], "variant_attributes": [], "conflicts": []}

    with pytest.raises(InvalidArgumentError, match="evidence contract"):
        parse_advisory_output(
            proposal, product_attributes=(attribute,), variant_attributes=(), variant_keys=(),
            claims=(), operator_policies={"op_brand": policy},
        )


def test_paris_domain_fields_require_official_ids_even_when_custom_values_are_allowed():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "PATTERN", name="Diseño", value_type="list", allow_custom_value=True,
        domain=("pattern-stripes-id",),
    )
    invented_claim = EvidenceClaim("ve-pattern-custom", "PATTERN", "invented-pattern", "synthetic")
    official_claim = EvidenceClaim("ve-pattern-official", "PATTERN", "pattern-stripes-id", "synthetic")

    def proposal(value):
        return {"schema_version": "attribute-advisory.v1", "product_attributes": [{
            "attribute_id": "PATTERN", "value": value, "evidence_ids": [
                official_claim.evidence_id if value == "pattern-stripes-id" else invented_claim.evidence_id],
            "confidence": "high", "state": "suggested", "blank_reason": "",
        }], "variant_attributes": [], "conflicts": []}

    paris = parse_advisory_output(
        proposal("invented-pattern"), product_attributes=(attribute,), variant_attributes=(),
        variant_keys=(), claims=(invented_claim,), lenient_value_validation=True,
        paris_text_attribute_types=True,
    )
    assert paris[0] == {}
    assert paris[1] == {"PATTERN": "schema_mismatch"}
    official = parse_advisory_output(
        proposal("pattern-stripes-id"), product_attributes=(attribute,), variant_attributes=(),
        variant_keys=(), claims=(official_claim,), lenient_value_validation=True,
        paris_text_attribute_types=True,
    )
    assert official[0] == {"PATTERN": "pattern-stripes-id"}

    mercado_libre = parse_advisory_output(
        proposal("invented-pattern"), product_attributes=(attribute,), variant_attributes=(),
        variant_keys=(), claims=(invented_claim,),
    )
    assert mercado_libre[0] == {"PATTERN": "invented-pattern"}


@pytest.mark.parametrize("provider_returns_value", [False, True])
def test_paris_generic_brand_requires_model_output_and_repairs_from_policy(monkeypatch,
                                                                          provider_returns_value):
    calls = []
    brand = CategoryAttribute(
        "brand-uuid", name="Marca", required=True, value_type="list",
        domain=("generic-id", "acme-id"),
        value_labels=(CategoryAttributeValueLabel("generic-id", "Genérica"),
                      CategoryAttributeValueLabel("acme-id", "Acme")),
    )

    def run_ai(self, run_context, media, products, variants, keys, **kwargs):
        calls.append((run_context, kwargs))
        policy = run_context.get("operator_policy", [])[0]
        should_return = provider_returns_value and len(calls) == 2
        row = ({"attribute_id": brand.attribute_id, "value": "generic-id",
                "evidence_ids": [policy["policy_id"]], "confidence": "medium",
                "state": "suggested", "blank_reason": ""} if should_return else
               {"attribute_id": brand.attribute_id, "value": "", "evidence_ids": [],
                "confidence": "none", "state": "blank", "blank_reason": "no_evidence"})
        return {"schema_version": "attribute-advisory.v1", "product_attributes": [row],
                "variant_attributes": [], "conflicts": []}

    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "synthetic", "product_name": "Producto", "facts": []},
            "variants": [],
        }, media=(), source_description=None,
    ))
    h = Harness(catalog=FakeCatalog(attributes=(brand,)), inputs=inputs)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    monkeypatch.setattr(type(h.service), "_run_ai", run_ai)
    account = _account(channel=Channel.PARIS)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = h.service.preview_evidence(account, context, "synthetic", "rev-2", "MLC1051")
    result = h.service.suggest(
        account, context, product_key="synthetic", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert len(calls) == 2
    assert calls[0][0]["operator_policy"][0]["allowed_values"] == [
        {"value_id": "generic-id", "label": "Genérica"},
    ]
    assert calls[1][0]["completion_feedback"] == [{
        "attribute_id": "brand-uuid", "scope": "product", "variant_key": "",
        "previous_reason": "no_evidence",
        "evidence_ids": [calls[1][0]["operator_policy"][0]["policy_id"]],
    }]
    if provider_returns_value:
        assert result.attributes == (("brand-uuid", "generic-id"),)
        assert result.unfilled_attributes == ()
    else:
        assert result.attributes == ()
        assert result.unfilled_attributes == (("brand-uuid", "model_output_missing"),)


def test_paris_model_completion_returns_color_only_after_model_uses_same_variant_fact(monkeypatch):
    calls = []
    color = CategoryAttribute(
        "color-uuid", name="Color", value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("pink-dark-id",),
        value_labels=(CategoryAttributeValueLabel("pink-dark-id", "Rosado Oscuro"),),
    )

    def run_ai(self, run_context, media, products, variants, keys, **kwargs):
        calls.append((run_context, kwargs))
        target = run_context["request"]["variant_attributes"][0]
        row = {"attribute_id": color.attribute_id, "variant_key": target["variant_key"],
               "value": "", "evidence_ids": [], "confidence": "none",
               "state": "blank", "blank_reason": "no_evidence"}
        if len(calls) == 2:
            claim = next(item for item in run_context["evidence_ledger"]
                         if item["attribute_id"] == color.attribute_id
                         and item["scope"] == "variant"
                         and item["variant_key"] == target["variant_key"])
            row = {"attribute_id": color.attribute_id, "variant_key": target["variant_key"],
                   "value": "pink-dark-id", "evidence_ids": [claim["evidence_id"]],
                   "confidence": "medium", "state": "suggested", "blank_reason": ""}
        return {"schema_version": "attribute-advisory.v1", "product_attributes": [],
                "variant_attributes": [row], "conflicts": []}

    snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "synthetic-pink", "product_name": "Prenda", "facts": []},
            "variants": [{"variant_key": "sku-pink", "dimensions": {"color": "rosa_oscuro"}}],
        }, media=(), source_description=None,
    )
    catalog = FakeCatalog(attributes=())
    catalog.variant_attribute_schema = lambda account, category_id: AttributeSchemaResult(
        category_id=category_id, attributes=(color,))
    h = Harness(catalog=catalog, inputs=TextInputs(snapshot))
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    monkeypatch.setattr(type(h.service), "_run_ai", run_ai)
    account = _account(channel=Channel.PARIS)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = h.service.preview_evidence(
        account, context, "synthetic-pink", "rev-2", "MLC1051")
    result = h.service.suggest(
        account, context, product_key="synthetic-pink", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert len(calls) == 2
    assert calls[0][0]["evidence_ledger"] == calls[1][0]["evidence_ledger"]
    assert calls[1][0]["completion_feedback"] == [{
        "attribute_id": "color-uuid", "scope": "variant", "variant_key": "sku-pink",
        "previous_reason": "no_evidence",
        "evidence_ids": [calls[1][0]["evidence_ledger"][0]["evidence_id"]],
    }]
    assert dict(dict(result.variant_attributes)["sku-pink"]) == {"color-uuid": "pink-dark-id"}


def test_paris_feedback_does_not_turn_unsubstantiated_target_into_a_value(monkeypatch):
    calls = []
    fit = CategoryAttribute("FIT", name="Ajuste", required=True, value_type="string",
                            allow_custom_value=True)
    pattern = CategoryAttribute("PATTERN", name="Diseño", required=True, value_type="string",
                                allow_custom_value=True)

    def run_ai(self, run_context, media, products, variants, keys, **kwargs):
        calls.append(run_context)
        rows = []
        for target in run_context["request"]["product_attributes"]:
            aid = target["attribute_id"]
            if aid == "FIT":
                fit_claim = next(row for row in run_context["evidence_ledger"]
                                 if row["attribute_id"] == "FIT")
                rows.append({"attribute_id": "FIT", "value": "Regular",
                             "evidence_ids": [fit_claim["evidence_id"]],
                             "confidence": "high", "state": "suggested", "blank_reason": ""})
            else:
                rows.append({"attribute_id": "PATTERN", "value": "", "evidence_ids": [],
                             "confidence": "none", "state": "blank",
                             "blank_reason": "input_missing"})
        return {"schema_version": "attribute-advisory.v1", "product_attributes": rows,
                "variant_attributes": [], "conflicts": []}

    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "synthetic", "product_name": "Producto",
                        "facts": [{"field": "FIT", "value": "Regular"}]},
            "variants": [],
        }, media=(), source_description=None,
    ))
    h = Harness(catalog=FakeCatalog(attributes=(fit, pattern)), inputs=inputs)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    monkeypatch.setattr(type(h.service), "_run_ai", run_ai)
    account = _account(channel=Channel.PARIS)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = h.service.preview_evidence(account, context, "synthetic", "rev-2", "MLC1051")
    result = h.service.suggest(
        account, context, product_key="synthetic", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert len(calls) == 2
    assert all(not row["attribute_id"] == "PATTERN"
               for row in calls[1].get("completion_feedback", []))
    assert dict(result.attributes) == {"FIT": "Regular"}
    assert dict(result.unfilled_attributes)["PATTERN"] == "input_missing"


def test_paris_one_size_context_keeps_official_unique_size_option_in_large_domain():
    labels = tuple(CategoryAttributeValueLabel(f"id-{index}", label) for index, label in enumerate((
        "S", "M", "L", "Talla Única", *[f"Talla {index}" for index in range(2000)],
    )))
    attribute = CategoryAttribute(
        attribute_id="7bb60a8d-3c51-4bf8-9e57-1f99ab257a00", name="Talla",
        allow_variations=True, value_type="list",
        domain=tuple(item.value_id for item in labels), value_labels=labels,
    )

    metadata = _request_attribute_metadata(
        attribute, include_required=True, paris=True,
        product_context={"product": {"product_name": "Camiseta", "facts": []},
                         "variants": [{"dimensions": {"size": "one_size"}}]})

    assert "Talla Única" in {item["label"] for item in metadata["value_labels"]}

    non_size_variant = CategoryAttribute(
        attribute_id="9a722856-c0bd-4958-b4b8-b6a28ebce37e", name="Talla Maleta",
        allow_variations=False, value_type="list",
        domain=tuple(item.value_id for item in labels), value_labels=labels,
    )
    non_size_metadata = _request_attribute_metadata(
        non_size_variant, include_required=True, paris=True,
        product_context={"product": {"product_name": "Camiseta", "facts": []},
                         "variants": [{"dimensions": {"size": "one_size"}}]})
    assert "Talla Única" not in {item["label"] for item in non_size_metadata["value_labels"]}


def test_candidate_retrieval_incomplete_is_a_valid_explicit_blank_diagnostic():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output

    parsed = parse_advisory_output({
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [{
            "attribute_id": "BRAND", "value": "", "evidence_ids": [],
            "confidence": "none", "state": "blank",
            "blank_reason": "candidate_retrieval_incomplete",
        }],
        "variant_attributes": [], "conflicts": [],
    }, product_attributes=(CategoryAttribute("BRAND", required=True),),
       variant_attributes=(), variant_keys=(), claims=())

    assert parsed[1] == {"BRAND": "candidate_retrieval_incomplete"}


def test_paris_candidate_repair_expands_only_complete_official_domains_up_to_limit():
    from commerce_ops.application.channel.optional_attributes import (
        _PARIS_DOMAIN_REPAIR_LIMIT,
    )

    labels = tuple(CategoryAttributeValueLabel(f"id-{index}", f"Opción {index}")
                   for index in range(289))
    attribute = CategoryAttribute(
        "COLOR", name="Color", value_type="list", allow_variations=True,
        domain=tuple(label.value_id for label in labels), value_labels=labels,
    )
    expanded = _request_attribute_metadata(
        attribute, include_required=True, paris=True, expand_domain_for_repair=True,
    )

    assert len(expanded["domain"]) == len(labels) <= _PARIS_DOMAIN_REPAIR_LIMIT
    assert expanded["domain"] == [label.value_id for label in labels]
    assert expanded["value_labels"] == [label.to_public() for label in labels]
    assert expanded["domain_candidate_search"] == {
        "complete": True, "official_option_count": len(labels),
        "candidate_count": len(labels), "unmatched_fact_tokens": False,
    }

    too_large_labels = tuple(
        CategoryAttributeValueLabel(f"large-{index}", f"Opción {index}")
        for index in range(1756)
    )
    too_large = CategoryAttribute(
        "COLOR", name="Color", value_type="list", allow_variations=True,
        domain=tuple(label.value_id for label in too_large_labels), value_labels=too_large_labels,
    )
    unchanged = _request_attribute_metadata(
        too_large, include_required=True, paris=True,
        product_context={"product": {"product_name": "Opción"}},
        expand_domain_for_repair=True,
    )
    assert len(unchanged["domain"]) == 64
    assert unchanged["domain_candidate_search"]["complete"] is False


class ContextInferenceProvider:
    def __init__(self):
        self.calls = []

    def complete(self, request, *, timeout_seconds):
        self.calls.append((request, timeout_seconds))
        context = request.context
        ledger = context["evidence_ledger"]
        context_rows = context.get("context_evidence", [])
        product_rows = []
        for item in context["request"]["product_attributes"]:
            aid = item["attribute_id"]
            direct = next((row for row in ledger if row["attribute_id"] == aid
                           and row["scope"] == "product"), None)
            if direct:
                product_rows.append({"attribute_id": aid, "value": direct["value_or_span"],
                    "evidence_ids": [direct["evidence_id"]], "confidence": "high",
                    "state": "suggested", "blank_reason": ""})
                continue
            context_candidates = [row for row in context_rows if any(
                target["attribute_id"] == aid and target["scope"] == "product"
                and target["variant_key"] == "" for target in row["eligible_targets"])]
            context_pair = next(((row, candidate) for row in context_candidates
                                 for candidate in (item.get("domain") or ())
                                 if candidate.casefold() in row["value"].casefold()), None)
            if context_pair:
                context_row, value = context_pair
            elif context_candidates and item.get("allow_custom_value") \
                    and item.get("value_type") in {None, "string"}:
                context_row = next((row for row in context_candidates
                                    if row["source_type"] != "product_name"), None)
                value = context_row["value"] if context_row else None
            else:
                context_row, value = None, None
            if context_row and value:
                product_rows.append({"attribute_id": aid, "value": value,
                    "evidence_ids": [context_row["evidence_id"]], "confidence": "medium",
                    "state": "suggested", "blank_reason": ""})
            else:
                product_rows.append({"attribute_id": aid, "value": "", "evidence_ids": [],
                    "confidence": "none", "state": "blank", "blank_reason": "no_evidence"})
        variant_rows = [{"attribute_id": item["attribute_id"], "variant_key": item["variant_key"],
            "value": "", "evidence_ids": [], "confidence": "none", "state": "blank",
            "blank_reason": "no_evidence"} for item in context["request"]["variant_attributes"]]
        return ProviderTextResponse(raw_text=json.dumps({
            "schema_version": "attribute-advisory.v1", "product_attributes": product_rows,
            "variant_attributes": variant_rows, "conflicts": [],
        }))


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


def _all_product_candidates(h):
    return [item.attribute_id for item in h.catalog.attributes
            if not item.allow_variations and not item.read_only
            and item.attribute_id not in {"BRAND", "PRICE", "SALE_PRICE", "UNIT_COST"}]


def test_advisory_schema_limits_rows_to_request_candidates_without_empty_enums():
    schema = _advisory_output_schema(
        (CategoryAttribute("MATERIAL"),),
        (CategoryAttribute("COLOR", allow_variations=True),),
        ("variant-a", "variant-b"),
    )
    product_row = schema["properties"]["product_attributes"]["items"]
    variant_row = schema["properties"]["variant_attributes"]["items"]
    assert product_row["properties"]["attribute_id"]["enum"] == ["MATERIAL"]
    assert variant_row["properties"]["attribute_id"]["enum"] == ["COLOR"]
    assert variant_row["properties"]["variant_key"]["enum"] == ["variant-a", "variant-b"]
    assert product_row["properties"]["blank_reason"]["enum"] == [
        "", "no_evidence", "input_missing", "weak_visual_only", "conflicting_evidence",
        "not_applicable", "schema_mismatch", "candidate_retrieval_incomplete",
        "manual_value_locked",
    ]
    assert product_row["properties"]["value"]["maxLength"] == 2000
    assert product_row["properties"]["evidence_ids"]["maxItems"] == 200

    empty = _advisory_output_schema((), (), ())
    empty_row = empty["properties"]["product_attributes"]["items"]
    assert "enum" not in empty_row["properties"]["attribute_id"]


def test_advisory_prompt_spells_out_state_field_combinations():
    from commerce_ops.application.channel.attribute_advisory import TEXT_PROMPT

    assert "suggested 时 value 是非空字符串" in TEXT_PROMPT
    assert "blank 时 value 必须为空字符串" in TEXT_PROMPT
    assert "不得混搭两种状态的字段" in TEXT_PROMPT


def _suggest(h, context, preview, claim_id, payload):
    h.provider.raw_text = json.dumps(payload)
    return h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(claim_id,),
    )


def test_selected_evidence_claims_revalidates_revision_category_and_ttl():
    h, _inputs, context, preview = _harness("Mujer")
    claim_id = preview["claims"][0]["evidence_id"]
    claims = h.service.selected_evidence_claims(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(claim_id,),
    )
    assert len(claims) == 1
    assert {key: claims[0][key] for key in ("evidence_id", "attribute_id", "value")} == {
        "evidence_id": claim_id, "attribute_id": "GENDER", "value": "Mujer",
    }

    with pytest.raises((InvalidArgumentError, InvalidStateError)) as wrong_binding:
        h.service.selected_evidence_claims(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1052", evidence_preview_id=preview["evidence_preview_id"],
            approved_evidence_ids=(claim_id,),
        )
    assert wrong_binding.value.details["reason"] in {"evidence_preview_mismatch", "category_mismatch"}

    expired = preview["evidence_preview_id"].split("_", 2)
    expired_id = f"{expired[0]}_1_{expired[2]}"
    with pytest.raises(InvalidArgumentError) as expired_error:
        h.service.selected_evidence_claims(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=expired_id,
            approved_evidence_ids=(claim_id,),
        )
    assert expired_error.value.details["reason"] == "evidence_preview_expired"

    with pytest.raises(InvalidArgumentError) as unknown_id:
        h.service.selected_evidence_claims(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
            approved_evidence_ids=("ev-not-in-preview",),
        )
    assert unknown_id.value.details["reason"] == "unknown_evidence"


def test_text_preview_requires_explicit_approval_and_keeps_source_local():
    h, inputs, context, preview = _harness("Mujer")
    assert preview["claims"][0]["attribute_id"] == "GENDER"
    assert h.provider.calls == []
    claim_id = preview["claims"][0]["evidence_id"]
    payload = _payload(_all_product_candidates(h), claim_id)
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
    payload = _payload(_all_product_candidates(h), claim_id)
    payload["top"] = True
    h.provider.raw_text = json.dumps(payload)
    with pytest.raises(InvalidArgumentError) as error:
        h.service.suggest(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
            approved_evidence_ids=(claim_id,),
        )
    assert error.value.details["reason"] == "model_output_invalid"
    assert len(h.provider.calls) == 1


@pytest.mark.parametrize("row_mutation", [
    lambda rows, claim: [{**row, "attribute_id": "UNKNOWN"} if row["attribute_id"] == "GENDER" else row for row in rows],
    lambda rows, claim: [{**row, "evidence_ids": ["ev_forged"]} if row["attribute_id"] == "GENDER" else row for row in rows],
    lambda rows, claim: [{**row, "value": "Hombre"} if row["attribute_id"] == "GENDER" else row for row in rows],
])
def test_rejects_unknown_fields_and_evidence_with_current_preview(row_mutation):
    h, _, context, preview = _harness()
    claim_id = preview["claims"][0]["evidence_id"]
    payload = _payload(_all_product_candidates(h), claim_id)
    payload["product_attributes"] = row_mutation(payload["product_attributes"], claim_id)
    h.provider.raw_text = json.dumps(payload)
    with pytest.raises(InvalidArgumentError) as error:
        h.service.suggest(
            _account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
            approved_evidence_ids=(claim_id,),
        )
    assert error.value.details["reason"] == "model_output_invalid"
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
    payload = _payload(_all_product_candidates(h), current.evidence_id,
                       gender=None)
    payload["product_attributes"][0] = {
        "attribute_id": "GENDER", "value": "", "evidence_ids": [],
        "confidence": "none", "state": "blank", "blank_reason": "no_evidence",
    }
    material_row = next(row for row in payload["product_attributes"]
                        if row["attribute_id"] == "MATERIAL")
    material_row.update({
        "value": "Algodón",
        "evidence_ids": [current.evidence_id], "confidence": "high",
        "state": "suggested", "blank_reason": "",
    })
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
    payload = _payload(_all_product_candidates(h), claim_id)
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


def _parse_direct_variant_enum(attribute, claims, *, value, evidence_ids, lenient=True,
                               confidence="high", variant_key="v-1", paris=True,
                               metadata_collector=None, visual_evidence=None,
                               paris_reviewed_inference=False,
                               paris_secondary_color_baselines=None, variant_keys=None):
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output

    output = {
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [],
        "variant_attributes": [{
            "attribute_id": attribute.attribute_id, "variant_key": variant_key, "value": value,
            "evidence_ids": list(evidence_ids), "confidence": confidence,
            "state": "suggested", "blank_reason": "",
        }],
        "conflicts": [],
    }
    return parse_advisory_output(
        output, product_attributes=(), variant_attributes=(attribute,),
        variant_keys=variant_keys or (variant_key,),
        claims=tuple(claims), visual_evidence=visual_evidence,
        lenient_value_validation=lenient, paris_text_attribute_types=paris,
        paris_reviewed_inference=paris_reviewed_inference,
        paris_secondary_color_baselines=paris_secondary_color_baselines,
        metadata_collector=metadata_collector,
    )


def test_direct_claim_official_enum_label_maps_to_unique_paris_uuid_value_id():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "paris-color-uuid", name="Color", value_type="list", allow_variations=True,
        domain=("color-red-uuid", "color-blue-uuid"),
        value_labels=(CategoryAttributeValueLabel("color-red-uuid", "Rojo"),
                      CategoryAttributeValueLabel("color-blue-uuid", "Azul")),
    )
    claim = EvidenceClaim("ve_color", attribute.attribute_id, "RÓJO", "color",
                          scope="variant", variant_key="v-1")

    result = _parse_direct_variant_enum(
        attribute, (claim,), value="COLOR-RED-UUID", evidence_ids=(claim.evidence_id,))

    assert result[2] == {"v-1": {attribute.attribute_id: "color-red-uuid"}}
    assert result[3] == {}


def test_direct_enum_label_mapping_rejects_ambiguous_official_labels():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "paris-color-uuid", name="Color", value_type="list", allow_variations=True,
        domain=("color-red-uuid", "paint-red-uuid"),
        value_labels=(CategoryAttributeValueLabel("color-red-uuid", "Rojo"),
                      CategoryAttributeValueLabel("paint-red-uuid", "RÓJO")),
    )
    claim = EvidenceClaim("ve_color", attribute.attribute_id, "Rojo", "color",
                          scope="variant", variant_key="v-1")

    with pytest.raises(InvalidArgumentError) as error:
        _parse_direct_variant_enum(
            attribute, (claim,), value="color-red-uuid", evidence_ids=(claim.evidence_id,),
            lenient=False)

    assert error.value.details["reason"] == "evidence_scope_mismatch"


def test_paris_current_attribute_semantic_enum_mapping_is_medium_and_reviewable():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim
    from commerce_ops.application.channel.attribute_advisory import PARIS_COMPLETE_ADVISORY_PROMPT

    attribute = CategoryAttribute(
        "paris-style-uuid", name="Style", value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("style-casual-uuid", "style-formal-uuid"),
        value_labels=(CategoryAttributeValueLabel("style-casual-uuid", "Casual"),
                      CategoryAttributeValueLabel("style-formal-uuid", "Formal")),
    )
    claim = EvidenceClaim("ve_current_style", attribute.attribute_id, "uso diario",
                          "current_attribute", scope="variant", variant_key="v-1",
                          source_type="current_attribute")
    metadata = {"product": set(), "variant": {}}

    result = _parse_direct_variant_enum(
        attribute, (claim,), value="STYLE-CASUAL-UUID", evidence_ids=(claim.evidence_id,),
        confidence="medium", metadata_collector=metadata,
    )

    assert result[2] == {"v-1": {attribute.attribute_id: "style-casual-uuid"}}
    assert result[3] == {}
    assert metadata["variant"] == {"v-1": {attribute.attribute_id}}
    assert "medium 待确认映射" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "品牌/商标、标识/编码、认证/证书、产地、尺码" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "不表示已确认事实" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "paris_category_context" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "最合理的官方选项供人审核" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "不得只取最大值或只留一个组成" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "普通商品建议字段（如材质/材料类别、包装类型或材料、可洗护属性）" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "不要仅因缺少该证明而留空" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "不得编造精确成分百分比或纤维比例" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "证书、条码、原产国家/地区和其他精确数值也不得编造" in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "不得猜造品牌、材质成分" not in PARIS_COMPLETE_ADVISORY_PROMPT


def test_paris_material_recommendation_uses_official_option_and_omitted_origin_stays_missing():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output

    material = CategoryAttribute(
        "material-uuid", name="Composición Material", value_type="list",
        domain=("cotton-id", "polyester-id"),
        value_labels=(CategoryAttributeValueLabel("cotton-id", "Algodón"),
                      CategoryAttributeValueLabel("polyester-id", "Poliéster")),
    )
    origin = CategoryAttribute(
        "origin-uuid", name="Origen", value_type="list", domain=("local-id", "imported-id"),
        value_labels=(CategoryAttributeValueLabel("local-id", "Nacional"),
                      CategoryAttributeValueLabel("imported-id", "Importado")),
    )
    metadata = {"product": set(), "variant": {}}
    parsed = parse_advisory_output({
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [{
            "attribute_id": material.attribute_id, "value": "cotton-id", "evidence_ids": [],
            "confidence": "medium", "state": "suggested", "blank_reason": "",
        }],
        "variant_attributes": [], "conflicts": [],
    }, product_attributes=(material, origin), variant_attributes=(), variant_keys=(), claims=(),
        lenient_value_validation=True, paris_text_attribute_types=True,
        paris_reviewed_inference=True, metadata_collector=metadata)

    assert parsed[0] == {"material-uuid": "cotton-id"}
    assert parsed[1] == {"origin-uuid": "model_output_missing"}
    assert metadata["product"] == {"material-uuid"}


def test_paris_current_attribute_semantic_enum_mapping_rejects_high_confidence():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "paris-color-uuid", name="Color", value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("color-red-uuid",),
        value_labels=(CategoryAttributeValueLabel("color-red-uuid", "Rojo"),),
    )
    claim = EvidenceClaim("ve_current_color", attribute.attribute_id, "rojo_oscuro",
                          "current_attribute", scope="variant", variant_key="v-1",
                          source_type="current_attribute")

    result = _parse_direct_variant_enum(
        attribute, (claim,), value="color-red-uuid", evidence_ids=(claim.evidence_id,),
        confidence="high",
    )

    assert result[2] == {}
    assert result[3] == {"v-1": {attribute.attribute_id: "schema_mismatch"}}


@pytest.mark.parametrize("name", [
    "Marca", "Código de barras", "Certificación", "País de origen", "Talla", "Largo",
    "Circunferencia", "Número de Piezas", "Cantidad de Unidades",
])
def test_paris_current_attribute_semantic_enum_mapping_rejects_sensitive_targets(name):
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "attribute-uuid", name=name, value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("option-uuid",),
        value_labels=(CategoryAttributeValueLabel("option-uuid", "Opción"),),
    )
    claim = EvidenceClaim("ve_current", attribute.attribute_id, "dato actual",
                          "current_attribute", scope="variant", variant_key="v-1",
                          source_type="current_attribute")

    result = _parse_direct_variant_enum(
        attribute, (claim,), value="option-uuid", evidence_ids=(claim.evidence_id,),
        confidence="medium",
    )

    assert result[2] == {}
    assert result[3] == {"v-1": {attribute.attribute_id: "schema_mismatch"}}


def test_paris_current_attribute_semantic_enum_mapping_requires_unique_official_label():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "paris-color-uuid", name="Color", value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("color-red-uuid", "paint-red-uuid"),
        value_labels=(CategoryAttributeValueLabel("color-red-uuid", "Rojo"),
                      CategoryAttributeValueLabel("paint-red-uuid", "Rojo")),
    )
    claim = EvidenceClaim("ve_current_color", attribute.attribute_id, "rojo_oscuro",
                          "current_attribute", scope="variant", variant_key="v-1",
                          source_type="current_attribute")

    result = _parse_direct_variant_enum(
        attribute, (claim,), value="color-red-uuid", evidence_ids=(claim.evidence_id,),
        confidence="medium",
    )

    assert result[2] == {}
    assert result[3] == {"v-1": {attribute.attribute_id: "schema_mismatch"}}


def test_paris_color_synonyms_map_only_to_unique_exact_hue_and_keep_shades_distinct():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "paris-color-uuid", name="Color", value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("pink-id", "red-id"),
        value_labels=(CategoryAttributeValueLabel("pink-id", "Rosa"),
                      CategoryAttributeValueLabel("red-id", "Rojo")),
    )
    claim = EvidenceClaim("ve_pink", attribute.attribute_id, "Pink", "dimensions.color",
                          scope="variant", variant_key="v-1", source_type="current_attribute")

    result = _parse_direct_variant_enum(
        attribute, (claim,), value="Rosa", evidence_ids=(claim.evidence_id,),
        confidence="medium",
    )
    assert result[2] == {"v-1": {attribute.attribute_id: "pink-id"}}
    assert result[3] == {}

    shade = EvidenceClaim("ve_pink_shade", attribute.attribute_id, "Rosa claro",
                          "dimensions.color", scope="variant", variant_key="v-1",
                          source_type="current_attribute")
    shade_result = _parse_direct_variant_enum(
        attribute, (shade,), value="Rosa", evidence_ids=(shade.evidence_id,),
        confidence="medium",
    )
    assert shade_result[2] == {}
    assert shade_result[3] == {"v-1": {attribute.attribute_id: "schema_mismatch"}}

    official_shades = CategoryAttribute(
        "paris-color-shades", name="Color", value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("pink-light", "pink-dark"),
        value_labels=(CategoryAttributeValueLabel("pink-light", "Rosado Claro"),
                      CategoryAttributeValueLabel("pink-dark", "Rosado Oscuro")),
    )
    light = EvidenceClaim("ve_light", official_shades.attribute_id, "rosa_claro",
                          "dimensions.color", scope="variant", variant_key="v-1",
                          source_type="current_attribute")
    dark = EvidenceClaim("ve_dark", official_shades.attribute_id, "rosa_oscuro",
                         "dimensions.color", scope="variant", variant_key="v-2",
                         source_type="current_attribute")
    light_result = _parse_direct_variant_enum(
        official_shades, (light,), value="pink-light", evidence_ids=(light.evidence_id,))
    dark_result = _parse_direct_variant_enum(
        official_shades, (dark,), value="pink-dark", evidence_ids=(dark.evidence_id,),
        variant_key="v-2")
    assert light_result[2] == {"v-1": {official_shades.attribute_id: "pink-light"}}
    assert dark_result[2] == {"v-2": {official_shades.attribute_id: "pink-dark"}}


@pytest.mark.parametrize(
    ("value", "evidence_ids", "visual_scope", "expected_value", "expected_reason"),
    [
        ("blue-id", ("ve_own",), ("COLOR", "variant", "v-1"), "blue-id", None),
        ("blue-id", ("ve_other",), ("COLOR", "variant", "v-2"), None, "schema_mismatch"),
        ("blue-id", (), None, None, "schema_mismatch"),
        ("red-id", ("ve_own",), ("COLOR", "variant", "v-1"), None, "weak_visual_only"),
    ],
)
def test_paris_repeated_primary_color_requires_own_image_and_a_distinct_official_value(
        value, evidence_ids, visual_scope, expected_value, expected_reason):
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "COLOR", name="Color", value_type="list", allow_variations=True,
        allow_custom_value=False, domain=("red-id", "blue-id"),
        value_labels=(CategoryAttributeValueLabel("red-id", "Rojo"),
                      CategoryAttributeValueLabel("blue-id", "Azul")),
    )
    claim = EvidenceClaim("ve_primary", "COLOR", "Rojo", "dimensions.color",
                          scope="variant", variant_key="v-1", source_type="current_attribute")
    visual_refs = ({evidence_ids[0]: visual_scope} if visual_scope is not None else {})
    result = _parse_direct_variant_enum(
        attribute, (claim,), value=value, evidence_ids=evidence_ids,
        confidence="medium", visual_evidence=visual_refs, paris_reviewed_inference=True,
        paris_secondary_color_baselines={("COLOR", "variant", "v-1"): "red-id"},
        variant_keys=("v-1", "v-2"),
    )

    if expected_value is not None:
        assert result[2] == {"v-1": {"COLOR": expected_value}}
        assert result[3] == {"v-2": {"COLOR": "model_output_missing"}}
    else:
        assert result[2] == {}
        assert result[3]["v-1"]["COLOR"] == expected_reason
        assert result[3]["v-2"]["COLOR"] == "model_output_missing"


def test_paris_current_attribute_semantic_enum_mapping_rejects_missing_label_and_ml_stays_exact():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "paris-color-uuid", name="Color", value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("color-red-uuid",), value_labels=None,
    )
    claim = EvidenceClaim("ve_current_color", attribute.attribute_id, "rojo_oscuro",
                          "current_attribute", scope="variant", variant_key="v-1",
                          source_type="current_attribute")

    result = _parse_direct_variant_enum(
        attribute, (claim,), value="color-red-uuid", evidence_ids=(claim.evidence_id,),
        confidence="medium",
    )
    assert result[3] == {"v-1": {attribute.attribute_id: "schema_mismatch"}}

    with pytest.raises(InvalidArgumentError) as error:
        _parse_direct_variant_enum(
            attribute, (claim,), value="color-red-uuid", evidence_ids=(claim.evidence_id,),
            confidence="medium", paris=False, lenient=False,
        )
    assert error.value.details["reason"] == "evidence_scope_mismatch"


def test_paris_current_attribute_semantic_enum_mapping_keeps_conflicts_and_exact_variant_scope():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "paris-color-uuid", name="Color", value_type="list", allow_custom_value=False,
        allow_variations=True, domain=("color-red-uuid", "color-blue-uuid"),
        value_labels=(CategoryAttributeValueLabel("color-red-uuid", "Rojo"),
                      CategoryAttributeValueLabel("color-blue-uuid", "Azul")),
    )
    red = EvidenceClaim("ve_current_red", attribute.attribute_id, "rojo_oscuro",
                        "current_attribute", scope="variant", variant_key="v-1",
                        source_type="current_attribute")
    blue = EvidenceClaim("ve_current_blue", attribute.attribute_id, "azul_oscuro",
                         "current_attribute", scope="variant", variant_key="v-1",
                         source_type="current_attribute")

    conflicted = _parse_direct_variant_enum(
        attribute, (red, blue), value="color-red-uuid", evidence_ids=(red.evidence_id,),
        confidence="medium",
    )
    assert conflicted[2] == {}
    assert conflicted[3] == {"v-1": {attribute.attribute_id: "conflicting_evidence"}}

    foreign = EvidenceClaim("ve_foreign", attribute.attribute_id, "rojo_oscuro",
                            "current_attribute", scope="variant", variant_key="v-2",
                            source_type="current_attribute")
    with pytest.raises(InvalidArgumentError) as error:
        _parse_direct_variant_enum(
            attribute, (foreign,), value="color-red-uuid", evidence_ids=(foreign.evidence_id,),
            confidence="medium", lenient=False,
        )
    assert error.value.details["reason"] == "evidence_scope_mismatch"


def test_direct_enum_mapping_preserves_conflicts_and_variant_scope():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute(
        "paris-color-uuid", name="Color", value_type="list", allow_variations=True,
        domain=("color-red-uuid", "color-blue-uuid"),
        value_labels=(CategoryAttributeValueLabel("color-red-uuid", "Rojo"),
                      CategoryAttributeValueLabel("color-blue-uuid", "Azul")),
    )
    red = EvidenceClaim("ve_red", attribute.attribute_id, "Rojo", "color",
                        scope="variant", variant_key="v-1")
    blue = EvidenceClaim("ve_blue", attribute.attribute_id, "Azul", "color",
                         scope="variant", variant_key="v-1")
    conflicted = _parse_direct_variant_enum(
        attribute, (red, blue), value="color-red-uuid", evidence_ids=(red.evidence_id,))
    assert conflicted[2] == {}
    assert conflicted[3] == {"v-1": {attribute.attribute_id: "conflicting_evidence"}}

    wrong_scope_claim = EvidenceClaim("ve_other", attribute.attribute_id, "Rojo", "color",
                                      scope="variant", variant_key="v-2")
    with pytest.raises(InvalidArgumentError) as error:
        _parse_direct_variant_enum(
            attribute, (wrong_scope_claim,), value="color-red-uuid",
            evidence_ids=(wrong_scope_claim.evidence_id,), lenient=False)
    assert error.value.details["reason"] == "evidence_scope_mismatch"


def test_mercado_libre_direct_claim_domain_value_still_parses_without_label_mapping():
    from commerce_ops.application.channel.attribute_evidence import EvidenceClaim

    attribute = CategoryAttribute("COLOR", value_type="list", allow_variations=True,
                                  domain=("Rojo", "Azul"))
    claim = EvidenceClaim("ve_red", "COLOR", "Rojo", "color",
                          scope="variant", variant_key="v-1")

    result = _parse_direct_variant_enum(
        attribute, (claim,), value="Rojo", evidence_ids=(claim.evidence_id,),
        lenient=False, paris=False)

    assert result[2] == {"v-1": {"COLOR": "Rojo"}}


def test_semantically_invalid_suggestion_is_safely_classified_without_retry():
    h, _inputs, context, preview = _harness()
    claim_id = preview["claims"][0]["evidence_id"]
    payload = _payload(_all_product_candidates(h), claim_id)
    row = payload["product_attributes"][0]
    row.update(value="PRIVATE_SENTINEL", confidence="none")
    h.provider.raw_text = json.dumps(payload)

    with pytest.raises(InvalidArgumentError) as error:
        _suggest(h, context, preview, claim_id, payload)

    assert error.value.details == {"field": "ai", "reason": "model_output_invalid"}
    assert "PRIVATE_SENTINEL" not in f"{error.value!r} {error.value} {error.value.details}"
    assert len(h.provider.calls) == 1


def test_preview_is_actor_bound_and_expires():
    h, _, context, preview = _harness()
    claim_id = preview["claims"][0]["evidence_id"]
    h.provider.raw_text = json.dumps(_payload(_all_product_candidates(h), claim_id))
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


def test_unmatched_numeric_fact_stays_blank_without_model_call():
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
    assert dict(result.unfilled_attributes)["MATERIAL"] == "no_evidence"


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


def test_model_request_contains_every_writable_product_candidate():
    unsupported_ids = (
        "CASING_TYPE", "INCLUDES_INNER_STRAPS", "SUITCASE_SIZE", "WITH_TSA_PADLOCK",
        "WHEELS_COUNT", "CLOSURE_TYPE", "HANDLE_TYPE", "WATER_RESISTANT",
        "CAPACITY", "DEPTH", "HEIGHT", "WIDTH",
    )
    h, _inputs, context, _ = _harness("color: Negro")
    h.catalog.attributes = (
        CategoryAttribute("GENDER", required=True), CategoryAttribute("COLOR"),
        CategoryAttribute("MAIN_COLOR"),
        *(CategoryAttribute(attribute_id) for attribute_id in unsupported_ids),
    )
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    color_claim = next(claim for claim in preview["claims"] if claim["attribute_id"] == "COLOR")
    provider = BoundProvider()
    h.provider = provider
    h.service._ai = AiService(provider=provider)

    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(color_claim["evidence_id"],),
    )

    request_context = provider.calls[0][0].context
    assert [item["attribute_id"] for item in request_context["request"]["product_attributes"]] == [
        "GENDER", "COLOR", "MAIN_COLOR", *unsupported_ids,
    ]
    assert [(claim["attribute_id"], claim["scope"], claim["variant_key"])
            for claim in request_context["evidence_ledger"]] == [("COLOR", "product", None)]
    assert dict(result.attributes) == {"COLOR": "Negro"}
    unfilled = dict(result.unfilled_attributes)
    assert set(unfilled) == {"GENDER", "MAIN_COLOR", *unsupported_ids}
    assert set(unfilled.values()) == {"no_evidence"}


def test_conflict_and_lock_reasons_survive_when_no_supported_subject_reaches_model():
    h, _, context, _ = _harness("材质：棉；材质：聚酯")
    h.catalog.attributes = (
        CategoryAttribute("GENDER", required=True), CategoryAttribute("MATERIAL"),
    )
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=tuple(claim["evidence_id"] for claim in preview["claims"]),
        locked_attributes=("GENDER",),
    )
    assert h.provider.calls == []
    assert dict(result.unfilled_attributes) == {
        "GENDER": "manual_value_locked", "MATERIAL": "conflicting_evidence",
    }


def _bound_harness(attributes, *, source="Mujer", first_color="Rojo"):
    inputs = BoundInputs(source=source, first_color=first_color)
    h = Harness(catalog=FakeCatalog(attributes=tuple(attributes)), inputs=inputs)
    h.provider = BoundProvider()
    h.service._ai = AiService(provider=h.provider)
    h.service._profile = _profile(
        prompt_version="channel_attributes_bound_p2_v1",
        schema_version="channel_attributes_evidence_v1",
    )
    return h, inputs, _ctx(Capability.READ, Capability.AI_INVOKE)


def test_bound_mode_sends_only_supported_visual_candidates_and_approved_short_text():
    h, _inputs, context = _bound_harness((
        CategoryAttribute("GENDER", required=True),
        CategoryAttribute("MAIN_MATERIAL", required=True),
        CategoryAttribute("COMPOSITION", required=True),
        CategoryAttribute("COLOR", allow_variations=True, domain=("Rojo", "Azul")),
        CategoryAttribute("PATTERN", allow_variations=True, value_type="string", allow_custom_value=True),
        CategoryAttribute("BRAND", required=True),
    ), source="Mujer;材质：棉;成分：聚酯; precio $999")
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert preview["mode"] == "bound_vision"
    assert preview["visual_status"] == "ready" and preview["image_count"] == 2
    assert {(item["attribute_id"], item["value"]) for item in preview["claims"]} == {
        ("GENDER", "Mujer"), ("MAIN_MATERIAL", "Algodón"), ("COMPOSITION", "Poliéster"),
    }
    approved = tuple(item["evidence_id"] for item in preview["claims"])
    result = h.service.suggest(_account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=approved)
    assert dict(result.attributes)["GENDER"] == "Mujer"
    assert dict(result.attributes)["MAIN_MATERIAL"] == "Algodón"
    assert dict(result.attributes)["COMPOSITION"] == "Poliéster"
    assert dict(dict(result.variant_attributes)["v-1"])["PATTERN"] == "Rayas"
    request = h.provider.calls[0][0]
    serialized = json.dumps(request.context, ensure_ascii=False)
    assert "source_description" not in serialized and "precio" not in serialized
    assert "style-secret" not in serialized and "p-1" not in serialized
    assert all(item["attribute_id"] not in {"BRAND", "MAIN_MATERIAL", "COMPOSITION"}
               for item in request.context["visual_evidence"])
    assert {item["attribute_id"] for item in request.context["request"]["product_attributes"]} == {
        "GENDER", "MAIN_MATERIAL", "COMPOSITION",
    }
    assert "图片均不随请求发送" not in request.prompt
    assert len(request.media) == 2


def test_paris_vision_request_carries_full_schema_semantics_and_required_review_flags():
    product = CategoryAttribute(
        "USE_CASE", name="Uso", value_type="list", required=None,
        domain=("daily", "sport"),
        value_labels=(CategoryAttributeValueLabel("daily", "Diario"),
                      CategoryAttributeValueLabel("sport", "Deportivo")),
    )
    variant = CategoryAttribute(
        "COLOR", name="Color principal", value_type="list", required=True,
        allow_variations=True, domain=("Azul", "Rojo"),
        value_labels=(CategoryAttributeValueLabel("Azul", "Azul"),
                      CategoryAttributeValueLabel("Rojo", "Rojo")),
    )

    class ParisCatalog:
        def attribute_schema(self, _account, category_id):
            return AttributeSchemaResult(category_id=category_id, attributes=(product,))

        def variant_attribute_schema(self, _account, category_id):
            return AttributeSchemaResult(category_id=category_id, attributes=(variant,))

    h, _inputs, context = _bound_harness((product, variant), first_color=None)
    h.catalog = ParisCatalog()
    h.service._catalog = h.catalog
    preview = h.service.preview_evidence(
        _account(channel=Channel.PARIS), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(channel=Channel.PARIS), context, product_key="p-1",
        source_revision_id="rev-2", category_id="MLC1051",
        evidence_preview_id=preview["evidence_preview_id"], approved_evidence_ids=(),
    )

    request = h.provider.calls[0][0].context["request"]
    assert request["product_attributes"] == [{
        "attribute_id": "USE_CASE", "name": "Uso", "value_type": "list",
        "allow_custom_value": False, "domain": ["daily", "sport"],
        "value_labels": [{"value_id": "daily", "label": "Diario"},
                         {"value_id": "sport", "label": "Deportivo"}],
        "required": None, "conditional_required": False,
    }]
    assert len(h.provider.calls) == 3
    variant_request = h.provider.calls[1][0].context["request"]
    assert request["variant_attributes"] == []
    assert variant_request["product_attributes"] == []
    assert variant_request["variant_attributes"][0]["required"] is True
    for call, _ in h.provider.calls[:2]:
        expected = {row["attribute_id"] for scope in ("product_attributes", "variant_attributes")
                    for row in call.context["request"][scope]}
        assert {row["attribute_id"] for row in call.context["visual_evidence"]} == expected
    assert request["product_attributes"][0]["name"] == "Uso"
    assert variant_request["variant_attributes"][0]["name"] == "Color principal"
    assert result.review_required_variant_attributes == (
        ("v-1", ("COLOR",)), ("v-2", ("COLOR",)))
    assert "Paris 官方类目属性建议助手" in h.provider.calls[0][0].prompt


def test_v2_context_inference_is_scoped_reviewed_and_keeps_unknown_required_blank():
    from commerce_ops.application.channel.attribute_advisory import CONTEXT_TEXT_PROMPT

    h, inputs, context, _ = _harness("SOURCE_DESC_PRIVATE_9f")
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Mujer polera",
                        "facts": [{"field": "funcion", "value": "Entrenamiento"}]},
            "variants": [],
        }, media=(), source_description="SOURCE_DESC_PRIVATE_9f",
    )
    h.catalog.attributes = (
        CategoryAttribute("GENDER", required=True, domain=("Mujer", "Hombre")),
        CategoryAttribute("GARMENT_TYPE", required=True, domain=("Polera", "Pantalón")),
        CategoryAttribute("PURPOSE", required=True, domain=("Entrenamiento", "Casual")),
        CategoryAttribute("FIT", required=True, domain=("Regular", "Slim")),
        CategoryAttribute("BARCODE", required=True, domain=("x",)),
        CategoryAttribute("CERTIFICATION", required=True, domain=("x",)),
        CategoryAttribute("HEIGHT", required=True, value_type="number"),
        CategoryAttribute("PIECES_NUMBER", required=True, value_type="number"),
        CategoryAttribute("MATERIAL_VISUAL", required=True, domain=("Algodón",)),
        CategoryAttribute("UNKNOWN_REQUIRED", required=True, domain=("x",)),
        CategoryAttribute("MAIN_MATERIAL", required=True, domain=("Algodón",)),
    )
    provider = ContextInferenceProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )
    assert dict(result.attributes) == {
        "GENDER": "Mujer", "GARMENT_TYPE": "Polera", "PURPOSE": "Entrenamiento",
    }
    assert result.review_required_attributes == ("GENDER", "GARMENT_TYPE", "PURPOSE")
    public = result.to_public()
    assert public["review_required_attributes"] == ["GENDER", "GARMENT_TYPE", "PURPOSE"]
    assert public["prompt_revision"] == "channel_attributes_p2_v2"
    assert dict(result.unfilled_attributes)["UNKNOWN_REQUIRED"] == "no_evidence"
    assert dict(result.unfilled_attributes)["HEIGHT"] == "no_evidence"
    assert dict(result.unfilled_attributes)["PIECES_NUMBER"] == "no_evidence"
    assert dict(result.unfilled_attributes)["MATERIAL_VISUAL"] == "no_evidence"
    request = provider.calls[0][0]
    assert request.prompt == CONTEXT_TEXT_PROMPT
    assert "_paris_product_context_variant_keys" not in request.context
    assert "SOURCE_DESC_PRIVATE_9f" not in json.dumps(request.context)
    assert {item["attribute_id"] for item in request.context["request"]["product_attributes"]} == {
        item.attribute_id for item in h.catalog.attributes
        if not item.allow_variations and not item.read_only and item.attribute_id != "BRAND"
    }
    assert all(target["attribute_id"] in {item.attribute_id for item in h.catalog.attributes}
               for ref in request.context["context_evidence"]
               for target in ref["eligible_targets"])


@pytest.mark.parametrize("suggested_domain", [None, ("Pantalón", "Pollera", "Short")])
def test_v2_pack_qualitative_fields_are_reviewed_but_piece_count_stays_blank(suggested_domain):
    class PackInferenceProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append((request, timeout_seconds))
            rows = []
            evidence = request.context["context_evidence"]
            for attribute in request.context["request"]["product_attributes"]:
                aid = attribute["attribute_id"]
                if aid not in {"PIECES_INCLUDED", "IS_A_NEWBORN_SET"}:
                    rows.append({"attribute_id": aid, "value": "", "evidence_ids": [],
                                 "confidence": "none", "state": "blank",
                                 "blank_reason": "no_evidence"})
                    continue
                source = "estructura" if aid == "PIECES_INCLUDED" else "categoria"
                ref = next(row for row in evidence if row["source_field"] == source)
                rows.append({
                    "attribute_id": aid,
                    "value": "Pantalón, Pollera, Short" if aid == "PIECES_INCLUDED" else "Sí",
                    "evidence_ids": [ref["evidence_id"]], "confidence": "medium",
                    "state": "suggested", "blank_reason": "",
                })
            return ProviderTextResponse(raw_text=json.dumps({
                "schema_version": "attribute-advisory.v1", "product_attributes": rows,
                "variant_attributes": [], "conflicts": [],
            }))

    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Pack bebé recién nacido",
                        "facts": [
                            {"field": "categoria", "value": "conjunto de recién nacido"},
                            {"field": "estructura", "value": "polera, pantalón, short"},
                        ]},
            "variants": [],
        }, media=(), source_description="private description is not sent",
    )
    h.catalog.attributes = (
        CategoryAttribute("PIECES_INCLUDED", required=True, value_type="string",
                          allow_custom_value=True, domain=suggested_domain),
        CategoryAttribute("IS_A_NEWBORN_SET", required=True, value_type="boolean",
                          domain=("Sí", "No")),
        CategoryAttribute("PIECES_NUMBER", required=True, value_type="number"),
    )
    provider = PackInferenceProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert dict(result.attributes) == {
        "PIECES_INCLUDED": "Pantalón, Pollera, Short", "IS_A_NEWBORN_SET": "Sí",
    }
    assert result.review_required_attributes == ("PIECES_INCLUDED", "IS_A_NEWBORN_SET")
    assert dict(result.unfilled_attributes)["PIECES_NUMBER"] == "no_evidence"
    request = provider.calls[0][0]
    assert "PIECES_NUMBER" in {
        item["attribute_id"] for item in request.context["request"]["product_attributes"]
    }
    assert "private description is not sent" not in json.dumps(request.context)


def test_v2_one_size_is_reviewable_per_variant_and_cannot_override_a_lock():
    class SizeInferenceProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append((request, timeout_seconds))
            context_refs = request.context["context_evidence"]
            rows = []
            for target in request.context["request"]["variant_attributes"]:
                aid, key = target["attribute_id"], target["variant_key"]
                ref = next((row for row in context_refs if any(
                    item["attribute_id"] == aid and item["scope"] == "variant"
                    and item["variant_key"] == key for item in row["eligible_targets"])), None)
                if aid == "SIZE":
                    ref = next((row for row in context_refs
                                if row["source_type"] == "variant_size_placeholder"
                                and any(item["attribute_id"] == aid and item["scope"] == "variant"
                                        and item["variant_key"] == key
                                        for item in row["eligible_targets"])), None)
                rows.append({
                    "attribute_id": aid, "variant_key": key,
                    "value": "Única" if ref else "",
                    "evidence_ids": [ref["evidence_id"]] if ref else [],
                    "confidence": "medium" if ref else "none",
                    "state": "suggested" if ref else "blank",
                    "blank_reason": "" if ref else "no_evidence",
                })
            return ProviderTextResponse(raw_text=json.dumps({
                "schema_version": "attribute-advisory.v1", "product_attributes": [],
                "variant_attributes": rows, "conflicts": [],
            }))

    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "facts": []},
            "variants": [
                {"variant_key": "v-one", "dimensions": {"size": "one_size"}},
                {"variant_key": "v-medium", "dimensions": {"size": "M"}},
            ],
        }, media=(), source_description=None,
    )
    h.catalog.attributes = (CategoryAttribute(
        "SIZE", required=True, allow_variations=True, value_type="string",
        allow_custom_value=True,
    ),)
    provider = SizeInferenceProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    suggested = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )
    assert dict(suggested.variant_attributes).get("v-one") == (("SIZE", "Única"),), \
        (suggested.to_public(), provider.calls[0][0].context["context_evidence"])
    assert dict(suggested.review_required_variant_attributes)["v-one"] == ("SIZE",)
    assert dict(dict(suggested.unfilled_variant_attributes)["v-medium"])["SIZE"] == "no_evidence"
    assert provider.calls[0][0].context["context_evidence"][0]["eligible_targets"] == [
        {"attribute_id": "SIZE", "scope": "variant", "variant_key": "v-one"},
    ]

    locked = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(), locked_variant_attributes={"v-one": ("SIZE",)},
    )
    assert dict(dict(locked.unfilled_variant_attributes)["v-one"])["SIZE"] == "manual_value_locked"
    assert len(provider.calls) == 2
    assert {item["variant_key"] for item in
            provider.calls[1][0].context["request"]["variant_attributes"]} == {"v-medium"}


def test_v2_out_of_domain_value_blanks_only_that_attribute():
    class OneBadValueProvider(ContextInferenceProvider):
        def complete(self, request, *, timeout_seconds):
            response = super().complete(request, timeout_seconds=timeout_seconds)
            payload = json.loads(response.raw_text)
            gender = next(row for row in payload["product_attributes"]
                          if row["attribute_id"] == "GENDER")
            gender["value"] = "No pertenece al dominio"
            return ProviderTextResponse(raw_text=json.dumps(payload))

    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Mujer polera",
                        "facts": [{"field": "funcion", "value": "Entrenamiento"}]},
            "variants": [],
        }, media=(), source_description=None,
    )
    h.catalog.attributes = (
        CategoryAttribute("GENDER", required=True, domain=("Mujer", "Hombre")),
        CategoryAttribute("PURPOSE", required=True, domain=("Entrenamiento", "Casual")),
    )
    provider = OneBadValueProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert dict(result.attributes) == {"PURPOSE": "Entrenamiento"}
    assert dict(result.unfilled_attributes)["GENDER"] == "schema_mismatch"
    assert result.review_required_attributes == ("PURPOSE",)


def test_v2_missing_model_row_is_reported_and_keeps_valid_review_metadata():
    class MissingGenderProvider(ContextInferenceProvider):
        def complete(self, request, *, timeout_seconds):
            response = super().complete(request, timeout_seconds=timeout_seconds)
            payload = json.loads(response.raw_text)
            payload["product_attributes"] = [row for row in payload["product_attributes"]
                                               if row["attribute_id"] != "GENDER"]
            return ProviderTextResponse(raw_text=json.dumps(payload))

    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Mujer polera",
                        "facts": [{"field": "funcion", "value": "Entrenamiento"}]},
            "variants": [],
        }, media=(), source_description=None,
    )
    h.catalog.attributes = (
        CategoryAttribute("GENDER", required=True, domain=("Mujer", "Hombre")),
        CategoryAttribute("PURPOSE", required=True, domain=("Entrenamiento", "Casual")),
    )
    h.service._ai = AiService(provider=MissingGenderProvider())
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert dict(result.attributes) == {"PURPOSE": "Entrenamiento"}
    assert dict(result.unfilled_attributes)["GENDER"] == "model_output_missing"
    assert result.review_required_attributes == ("PURPOSE",)


@pytest.mark.parametrize(
    "failure_mode", ["missing", "invalid", "duplicate", "no_evidence", "schema_mismatch"])
def test_paris_repairs_structural_or_evidence_backed_variant_blanks_once(monkeypatch, failure_mode):
    calls = []

    def run_ai(self, run_context, media, products, variants, keys, **kwargs):
        calls.append((run_context, kwargs))
        variant_rows = []
        for target in run_context["request"]["variant_attributes"]:
            key, aid = target["variant_key"], target["attribute_id"]
            if len(calls) == 1 and key == "sku-b":
                if failure_mode == "missing":
                    continue
                if failure_mode == "invalid":
                    variant_rows.append({"attribute_id": aid, "variant_key": key,
                                         "value": "Azul", "evidence_ids": [],
                                         "confidence": "none", "state": "blank"})
                    continue
            evidence = next(
                row for row in run_context["evidence_ledger"]
                if row["attribute_id"] == aid and row["scope"] == "variant"
                and row["variant_key"] == key
            )
            row = {
                "attribute_id": aid, "variant_key": key, "value": evidence["value_or_span"],
                "evidence_ids": [evidence["evidence_id"]], "confidence": "medium",
                "state": "suggested", "blank_reason": "",
            }
            if len(calls) == 1 and key == "sku-b" and failure_mode in {"no_evidence", "schema_mismatch"}:
                row = {"attribute_id": aid, "variant_key": key, "value": "",
                       "evidence_ids": [], "confidence": "none", "state": "blank",
                       "blank_reason": failure_mode}
            variant_rows.append(row)
            if len(calls) == 1 and key == "sku-b" and failure_mode == "duplicate":
                variant_rows.append(dict(row))
        return {
            "schema_version": "attribute-advisory.v1", "product_attributes": [],
            "variant_attributes": variant_rows, "conflicts": [],
        }

    context_data = {
        "product": {"product_key": "p-1", "product_name": "Prenda", "facts": []},
        "variants": [
            {"variant_key": "sku-a", "dimensions": {"style": "Casual"}},
            {"variant_key": "sku-b", "dimensions": {"style": "Formal"}},
        ],
    }
    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context=context_data,
        media=(), source_description=None,
    ))
    variant_attribute = CategoryAttribute(
        "STYLE", name="Style", value_type="string", allow_custom_value=True,
        allow_variations=True,
    )
    catalog = FakeCatalog(attributes=())
    catalog.variant_attribute_schema = lambda account, category_id: AttributeSchemaResult(
        category_id=category_id, attributes=(variant_attribute,))
    h = Harness(catalog=catalog, inputs=inputs)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    monkeypatch.setattr(type(h.service), "_run_ai", run_ai)
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    account = _account(channel=Channel.PARIS)
    preview = h.service.preview_evidence(account, context, "p-1", "rev-2", "MLC1051")

    result = h.service.suggest(
        account, context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert dict(result.variant_attributes) == {
        "sku-a": (("STYLE", "Casual"),), "sku-b": (("STYLE", "Formal"),),
    }
    assert len(calls) == 2
    first, repair = calls
    assert {row["variant_key"] for row in repair[0]["request"]["variant_attributes"]} == {"sku-b"}
    assert "只为本请求列出的目标各输出一行" in repair[1]["prompt"]
    assert "若上一轮对某目标没有输出行，本轮必须显式输出该目标的一行" in repair[1]["prompt"]
    assert "普通材质/包装类别或材料/可洗护属性不应仅因缺少直接书面证明而留空" in repair[1]["prompt"]
    assert repair[1]["retry_output_schema_once"] is False
    repair_evidence = repair[0]["evidence_ledger"]
    first_sku_b_evidence = [row for row in first[0]["evidence_ledger"]
                            if row["scope"] == "variant" and row["variant_key"] == "sku-b"]
    assert repair_evidence == first_sku_b_evidence
    assert all(row["variant_key"] == "sku-b" for row in repair_evidence)


def test_paris_failed_batch_repairs_only_its_targets_and_retains_successful_sibling(monkeypatch):
    calls = []

    def run_ai(self, run_context, media, products, variants, keys, **kwargs):
        calls.append(run_context)
        if len(calls) == 1:
            raise InvalidArgumentError("synthetic malformed completion", details={
                "field": "ai", "reason": "model_output_invalid"})
        evidence_by_target = {
            (row["variant_key"], row["attribute_id"]): row
            for row in run_context["evidence_ledger"]
            if row["scope"] == "variant"
        }
        rows = []
        for target in run_context["request"]["variant_attributes"]:
            claim = evidence_by_target[(target["variant_key"], target["attribute_id"])]
            rows.append({
                "attribute_id": target["attribute_id"],
                "variant_key": target["variant_key"],
                "value": claim["value_or_span"],
                "evidence_ids": [claim["evidence_id"]],
                "confidence": "high", "state": "suggested", "blank_reason": "",
            })
        return {"schema_version": "attribute-advisory.v1", "product_attributes": [],
                "variant_attributes": rows, "conflicts": []}

    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Prenda", "facts": []},
            "variants": [
                {"variant_key": f"sku-{index:02d}",
                 "dimensions": {"style": f"Style {index:02d}"}}
                for index in range(17)
            ],
        }, media=(), source_description=None,
    ))
    variant_attribute = CategoryAttribute(
        "STYLE", name="Style", value_type="string", allow_custom_value=True,
        allow_variations=True,
    )
    catalog = FakeCatalog(attributes=())
    catalog.variant_attribute_schema = lambda account, category_id: AttributeSchemaResult(
        category_id=category_id, attributes=(variant_attribute,))
    h = Harness(catalog=catalog, inputs=inputs)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    monkeypatch.setattr(type(h.service), "_run_ai", run_ai)
    context, account = _ctx(Capability.READ, Capability.AI_INVOKE), _account(channel=Channel.PARIS)
    preview = h.service.preview_evidence(account, context, "p-1", "rev-2", "MLC1051")

    result = h.service.suggest(
        account, context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert len(calls) == 3
    assert {row["variant_key"] for row in calls[0]["request"]["variant_attributes"]} == {
        f"sku-{index:02d}" for index in range(16)
    }
    assert {row["variant_key"] for row in calls[1]["request"]["variant_attributes"]} == {"sku-16"}
    assert {row["variant_key"] for row in calls[2]["request"]["variant_attributes"]} == {
        f"sku-{index:02d}" for index in range(16)
    }
    assert dict(result.variant_attributes)["sku-16"] == (("STYLE", "Style 16"),)
    assert len(result.variant_attributes) == 17


def test_paris_failed_initial_and_repair_batches_remain_model_output_invalid(monkeypatch):
    calls = []

    def run_ai(self, *args, **kwargs):
        calls.append(args[0])
        raise InvalidArgumentError("synthetic malformed completion", details={
            "field": "ai", "reason": "model_output_invalid"})

    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Prenda", "facts": []},
            "variants": [{"variant_key": "sku-1", "dimensions": {"style": "Casual"}}],
        }, media=(), source_description=None,
    ))
    variant_attribute = CategoryAttribute(
        "STYLE", name="Style", value_type="string", allow_custom_value=True,
        allow_variations=True,
    )
    catalog = FakeCatalog(attributes=())
    catalog.variant_attribute_schema = lambda account, category_id: AttributeSchemaResult(
        category_id=category_id, attributes=(variant_attribute,))
    h = Harness(catalog=catalog, inputs=inputs)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    monkeypatch.setattr(type(h.service), "_run_ai", run_ai)
    context, account = _ctx(Capability.READ, Capability.AI_INVOKE), _account(channel=Channel.PARIS)
    preview = h.service.preview_evidence(account, context, "p-1", "rev-2", "MLC1051")

    result = h.service.suggest(
        account, context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert len(calls) == 2
    assert dict(dict(result.unfilled_variant_attributes)["sku-1"]) == {
        "STYLE": "model_output_invalid",
    }


def test_paris_batch_output_schema_forbids_rows_from_the_other_scope():
    material = CategoryAttribute("MATERIAL", value_type="string")
    color = CategoryAttribute("COLOR", value_type="list", allow_variations=True)

    product_only = _advisory_output_schema(
        (material,), (), (), paris_reviewed_inference=True)
    variant_only = _advisory_output_schema(
        (), (color,), ("sku-a", "sku-b"), paris_reviewed_inference=True)

    assert product_only["properties"]["variant_attributes"]["maxItems"] == 0
    assert variant_only["properties"]["product_attributes"]["maxItems"] == 0
    variant_row = variant_only["properties"]["variant_attributes"]["items"]
    assert variant_row["properties"]["attribute_id"]["enum"] == ["COLOR"]
    assert variant_row["properties"]["variant_key"]["enum"] == ["sku-a", "sku-b"]
    assert product_only["properties"]["conflicts"]["items"]["properties"]["scope"]["enum"] == ["product"]
    assert variant_only["properties"]["conflicts"]["items"]["properties"]["scope"]["enum"] == ["variant"]
    assert variant_only["properties"]["conflicts"]["items"]["properties"]["variant_key"]["enum"] == [
        "sku-a", "sku-b",
    ]


@pytest.mark.parametrize("option_count", [289, 1756])
def test_paris_candidate_incomplete_expands_only_bounded_target_enum_once(monkeypatch, option_count):
    labels = (CategoryAttributeValueLabel("color-red", "Rojo"),) + tuple(
        CategoryAttributeValueLabel(f"color-{index}", f"Opción {index}")
        for index in range(option_count - 1)
    )
    variant_attribute = CategoryAttribute(
        "COLOR", name="Color", value_type="list", allow_variations=True,
        domain=tuple(label.value_id for label in labels), value_labels=labels,
    )
    calls = []

    def run_ai(self, run_context, media, products, variants, keys, **kwargs):
        calls.append(run_context)
        rows = []
        for target in run_context["request"]["variant_attributes"]:
            key, aid = target["variant_key"], target["attribute_id"]
            if len(calls) == 1 and key == "sku-a":
                rows.append({"attribute_id": aid, "variant_key": key, "value": "",
                             "evidence_ids": [], "confidence": "none", "state": "blank",
                             "blank_reason": "candidate_retrieval_incomplete"})
                continue
            claim = next(row for row in run_context["evidence_ledger"]
                         if row["attribute_id"] == aid and row["scope"] == "variant"
                         and row["variant_key"] == key)
            rows.append({"attribute_id": aid, "variant_key": key, "value": "Rojo",
                         "evidence_ids": [claim["evidence_id"]], "confidence": "high",
                         "state": "suggested", "blank_reason": ""})
        return {"schema_version": "attribute-advisory.v1", "product_attributes": [],
                "variant_attributes": rows, "conflicts": []}

    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Sombrero", "facts": []},
            "variants": [
                {"variant_key": key, "dimensions": {"color": "Rojo"}}
                for key in ("sku-a", "sku-b")
            ],
        }, media=(), source_description=None,
    ))
    catalog = FakeCatalog(attributes=())
    catalog.variant_attribute_schema = lambda account, category_id: AttributeSchemaResult(
        category_id=category_id, attributes=(variant_attribute,))
    h = Harness(catalog=catalog, inputs=inputs)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    monkeypatch.setattr(type(h.service), "_run_ai", run_ai)
    context, account = _ctx(Capability.READ, Capability.AI_INVOKE), _account(channel=Channel.PARIS)
    preview = h.service.preview_evidence(account, context, "p-1", "rev-2", "MLC1051")

    result = h.service.suggest(
        account, context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    if option_count <= 512:
        assert len(calls) == 2
        assert [(row["variant_key"], row["attribute_id"])
                for row in calls[1]["request"]["variant_attributes"]] == [("sku-a", "COLOR")]
        expanded = calls[1]["request"]["variant_attributes"][0]
        assert expanded["domain"] == [label.value_id for label in labels]
        assert expanded["value_labels"] == [label.to_public() for label in labels]
        assert expanded["domain_candidate_search"] == {
            "complete": True, "official_option_count": option_count,
            "candidate_count": option_count, "unmatched_fact_tokens": False,
        }
        assert dict(result.variant_attributes) == {
            "sku-a": (("COLOR", "color-red"),),
            "sku-b": (("COLOR", "color-red"),),
        }
    else:
        assert len(calls) == 1
        assert len(calls[0]["request"]["variant_attributes"][0]["domain"]) <= 64
        assert calls[0]["request"]["variant_attributes"][0]["domain_candidate_search"]["complete"] is False
        assert dict(result.variant_attributes) == {"sku-b": (("COLOR", "color-red"),)}
        assert dict(dict(result.unfilled_variant_attributes)["sku-a"]) == {
            "COLOR": "candidate_retrieval_incomplete",
        }


@pytest.mark.parametrize("repair_failure", ["provider", "result_mismatch"])
def test_paris_completion_failure_keeps_first_pass_or_propagates_integrity_error(
    monkeypatch, repair_failure,
):
    calls = []

    def run_ai(self, run_context, media, products, variants, keys, **kwargs):
        calls.append((run_context, kwargs))
        if len(calls) == 2:
            if repair_failure == "result_mismatch":
                raise ConfigurationError("mismatched AI result", details={
                    "field": "ai", "reason": "result_mismatch"})
            raise InvalidArgumentError("AI unavailable", details={
                "field": "ai", "reason": "provider_unavailable"})
        variant_rows = []
        for target in run_context["request"]["variant_attributes"]:
            if target["variant_key"] == "sku-b":
                continue
            evidence = run_context["evidence_ledger"][0]
            variant_rows.append({
                "attribute_id": target["attribute_id"], "variant_key": target["variant_key"],
                "value": evidence["value_or_span"], "evidence_ids": [evidence["evidence_id"]],
                "confidence": "high", "state": "suggested", "blank_reason": "",
            })
        return {
            "schema_version": "attribute-advisory.v1", "product_attributes": [],
            "variant_attributes": variant_rows, "conflicts": [],
        }

    inputs = TextInputs(OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Prenda", "facts": []},
            "variants": [
                {"variant_key": "sku-a", "dimensions": {"style": "Casual"}},
                {"variant_key": "sku-b", "dimensions": {"style": "Formal"}},
            ],
        }, media=(), source_description=None,
    ))
    variant_attribute = CategoryAttribute(
        "STYLE", name="Style", value_type="string", allow_custom_value=True,
        allow_variations=True,
    )
    catalog = FakeCatalog(attributes=())
    catalog.variant_attribute_schema = lambda account, category_id: AttributeSchemaResult(
        category_id=category_id, attributes=(variant_attribute,))
    h = Harness(catalog=catalog, inputs=inputs)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    monkeypatch.setattr(type(h.service), "_run_ai", run_ai)
    context, account = _ctx(Capability.READ, Capability.AI_INVOKE), _account(channel=Channel.PARIS)
    preview = h.service.preview_evidence(account, context, "p-1", "rev-2", "MLC1051")

    if repair_failure == "result_mismatch":
        with pytest.raises(ConfigurationError):
            h.service.suggest(
                account, context, product_key="p-1", source_revision_id="rev-2",
                category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
                approved_evidence_ids=(),
            )
        assert len(calls) == 2
        return
    result = h.service.suggest(
        account, context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert dict(result.variant_attributes) == {"sku-a": (("STYLE", "Casual"),)}
    assert dict(dict(result.unfilled_variant_attributes)["sku-b"])["STYLE"] == "provider_unavailable"
    assert len(calls) == 2


def test_v2_arbitrary_schema_fields_and_unit_metadata_are_evidence_driven():
    class SchemaEvidenceProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            refs = request.context["context_evidence"]
            ledger = request.context["evidence_ledger"]
            rows = []
            for attr in request.context["request"]["product_attributes"]:
                aid = attr["attribute_id"]
                if aid == "MATERIAL":
                    direct = next(row for row in ledger if row["attribute_id"] == aid)
                    value, refs_used, confidence, state, reason = (
                        direct["value_or_span"], [direct["evidence_id"]], "high", "suggested", "")
                elif aid == "FINISH_TYPE":
                    ref = next(row for row in refs if row["source_field"] == "acabado")
                    value, refs_used, confidence, state, reason = (
                        "Suave", [ref["evidence_id"]], "medium", "suggested", "")
                elif aid == "PACKAGE_WIDTH":
                    ref = next(row for row in refs if row["source_type"] == "product_fact"
                               and row["source_field"] == "medidas")
                    value, refs_used, confidence, state, reason = (
                        "55 cm", [ref["evidence_id"]], "medium", "suggested", "")
                elif aid == "CLOSED_FINISH":
                    ref = next(row for row in refs if row["source_field"] == "acabado")
                    value, refs_used, confidence, state, reason = (
                        "Fuera del dominio", [ref["evidence_id"]], "medium", "suggested", "")
                else:
                    value, refs_used, confidence, state, reason = "", [], "none", "blank", "no_evidence"
                rows.append({"attribute_id": aid, "value": value, "evidence_ids": refs_used,
                             "confidence": confidence, "state": state, "blank_reason": reason})
            return ProviderTextResponse(raw_text=json.dumps({
                "schema_version": "attribute-advisory.v1", "product_attributes": rows,
                "variant_attributes": [], "conflicts": [],
            }))

    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    private_source = "SOURCE_DESCRIPTION_PRIVATE_32b8"
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Cobertor", "facts": [
                {"field": "material", "value": "Microfibra"},
                {"field": "acabado", "value": "柔软包边"},
                {"field": "medidas", "value": "35 x 55cm"},
                {"field": "source_description", "value": private_source},
            ]}, "variants": [],
        }, media=(), source_description=private_source,
    )
    h.catalog.attributes = (
        CategoryAttribute("FINISH_TYPE", required=True, name="Tipo de acabado",
                          value_type="string", allow_custom_value=True),
        CategoryAttribute("HANGING_LOOP", required=True, name="Colgador",
                          value_type="string", allow_custom_value=True),
        CategoryAttribute("MATERIAL", required=True, name="Material", value_type="string",
                          allow_custom_value=True),
        CategoryAttribute("PACKAGE_WIDTH", required=True, name="Ancho del paquete",
                          value_type="number_unit", allowed_units=("cm",), default_unit="cm"),
        CategoryAttribute("CLOSED_FINISH", required=True, name="Acabado cerrado",
                          value_type="enum", domain=("Mate", "Brillante"), allow_custom_value=False),
    )
    provider = SchemaEvidenceProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    assert dict(result.attributes) == {
        "FINISH_TYPE": "Suave", "MATERIAL": "Microfibra", "PACKAGE_WIDTH": "55 cm",
    }
    assert dict(result.unfilled_attributes)["CLOSED_FINISH"] == "schema_mismatch"
    assert dict(result.unfilled_attributes)["HANGING_LOOP"] == "no_evidence"
    assert set(row["attribute_id"] for row in provider.calls[0].context["request"]["product_attributes"]) == {
        "FINISH_TYPE", "HANGING_LOOP", "MATERIAL", "PACKAGE_WIDTH", "CLOSED_FINISH",
    }
    assert "allowed_units" in next(row for row in provider.calls[0].context["request"]["product_attributes"]
                                   if row["attribute_id"] == "PACKAGE_WIDTH")
    sent = json.dumps(provider.calls[0].context, ensure_ascii=False)
    assert private_source not in sent
    assert "source_description" not in sent


def test_v2_custom_values_can_be_semantically_extracted_from_formal_text_facts():
    class TextFactInferenceProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            refs = request.context["context_evidence"]
            rows = []
            for attr in request.context["request"]["product_attributes"]:
                material = attr["attribute_id"] == "MATERIAL"
                ref = next(row for row in refs if row["source_field"] == (
                    "descripcion" if material else "acabado"))
                value = "Microfibra" if material else "Borde suave"
                rows.append({"attribute_id": attr["attribute_id"], "value": value,
                    "evidence_ids": [ref["evidence_id"]], "confidence": "medium",
                    "state": "suggested", "blank_reason": ""})
            return ProviderTextResponse(raw_text=json.dumps({
                "schema_version": "attribute-advisory.v1", "product_attributes": rows,
                "variant_attributes": [], "conflicts": [],
            }))

    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    private_source = "PRIVATE_RAW_SOURCE_589e"
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "facts": [
                {"field": "descripcion", "value": "Tela de microfibra con borde cosido"},
                {"field": "acabado", "value": "柔软包边"},
            ]}, "variants": [],
        }, media=(), source_description=private_source,
    )
    h.catalog.attributes = (
        CategoryAttribute("MATERIAL", required=True, name="Material", value_type="string",
                          allow_custom_value=True),
        CategoryAttribute("FINISH_TYPE", required=True, name="Tipo de acabado", value_type="string",
                          allow_custom_value=True),
    )
    provider = TextFactInferenceProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )
    assert dict(result.attributes) == {"MATERIAL": "Microfibra", "FINISH_TYPE": "Borde suave"}
    assert result.review_required_attributes == ("MATERIAL", "FINISH_TYPE")
    serialized = json.dumps(provider.calls[0].context, ensure_ascii=False)
    assert private_source not in serialized
    assert "source_description" not in serialized


def test_v2_bound_prompt_replaces_legacy_context_restrictions():
    from commerce_ops.application.channel.attribute_advisory import CONTEXT_BOUND_PROMPT

    assert "视觉限制：仅可依据 visual_evidence" in CONTEXT_BOUND_PROMPT
    assert "medium 表示单一无歧义语义规范化" not in CONTEXT_BOUND_PROMPT
    assert "除独立列出的 context_evidence 外，其他来源状态 unknown 或 confirmed=false 的派生事实不能单独支撑非空值。" \
        in CONTEXT_BOUND_PROMPT
    assert "受限上下文推断" in CONTEXT_BOUND_PROMPT


def test_shared_product_context_supports_variant_schema_and_preserves_repeated_color_and_locks():
    class SharedVariantContextProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            refs = request.context["context_evidence"]
            rows = []
            for target in request.context["request"]["variant_attributes"]:
                aid, key = target["attribute_id"], target["variant_key"]
                eligible = lambda ref: any(
                    item["attribute_id"] == aid and item["scope"] == "variant"
                    and item["variant_key"] == key for item in ref["eligible_targets"]
                )
                if aid in {"LENGTH", "WIDTH"}:
                    ref = next(ref for ref in refs if ref["source_type"] == "product_measurement"
                               and eligible(ref))
                    value = "35 cm" if aid == "LENGTH" else "55 cm"
                elif aid == "MATERIAL":
                    ref = next(ref for ref in refs if ref["source_field"] == "material"
                               and eligible(ref))
                    value = "Microfibra"
                elif aid == "PATTERN_NAME":
                    ref = next(ref for ref in refs if ref["source_type"] == "variant_style_name"
                               and eligible(ref))
                    value = "Navideño" if key == "v-a" else "Floral"
                elif aid == "COLOR":
                    claim = next(row for row in request.context["evidence_ledger"]
                                 if row["attribute_id"] == "COLOR" and row["scope"] == "variant"
                                 and row["variant_key"] == key)
                    ref, value = claim, claim["value_or_span"]
                else:
                    ref, value = None, ""
                rows.append({"attribute_id": aid, "variant_key": key, "value": value,
                    "evidence_ids": [item["evidence_id"] for item in ref] if isinstance(ref, list)
                        else [ref["evidence_id"]] if ref else [],
                    "confidence": "high" if aid == "COLOR" and ref else "medium" if ref else "none",
                    "state": "suggested" if ref else "blank",
                    "blank_reason": "" if ref else "no_evidence"})
            return ProviderTextResponse(raw_text=json.dumps({
                "schema_version": "attribute-advisory.v1", "product_attributes": [],
                "variant_attributes": rows, "conflicts": [],
            }))

    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    private_source = "PRIVATE_RAW_SOURCE_SHARED_VARIANT_4f9a"
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Funda", "facts": [
                {"field": "material", "value": "Microfibra"},
                {"field": "medidas", "value": "35 x 55 cm"},
                {"field": "source_description", "value": private_source},
            ]},
            "variants": [
                {"variant_key": "v-a", "style_name": "Árboles y regalos navideños",
                 "dimensions": {"color": "Rojo"}},
                {"variant_key": "v-b", "style_name": "Flores",
                 "dimensions": {"color": "Rojo"}},
            ],
        }, media=(), source_description=private_source,
    )
    h.catalog.attributes = (
        CategoryAttribute("LENGTH", required=True, allow_variations=True,
                          value_type="number_unit", allowed_units=("cm",)),
        CategoryAttribute("WIDTH", required=True, allow_variations=True,
                          value_type="number_unit", allowed_units=("cm",)),
        CategoryAttribute("MATERIAL", required=True, allow_variations=True,
                          value_type="string", allow_custom_value=True),
        CategoryAttribute("PATTERN_NAME", required=True, allow_variations=True,
                          value_type="string", allow_custom_value=True),
        CategoryAttribute("COLOR", required=True, allow_variations=True,
                          value_type="string", allow_custom_value=True),
    )
    provider = SharedVariantContextProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(), locked_variant_attributes={"v-b": ("PATTERN_NAME",)},
    )

    assert dict(dict(result.variant_attributes)["v-a"]) == {
        "LENGTH": "35 cm", "WIDTH": "55 cm", "MATERIAL": "Microfibra",
        "PATTERN_NAME": "Navideño", "COLOR": "Rojo",
    }
    assert dict(dict(result.variant_attributes)["v-b"]) == {
        "LENGTH": "35 cm", "WIDTH": "55 cm", "MATERIAL": "Microfibra",
        "COLOR": "Rojo",
    }
    assert dict(dict(result.unfilled_variant_attributes)["v-b"])["PATTERN_NAME"] == "manual_value_locked"
    request = provider.calls[0]
    measurement = next(ref for ref in request.context["context_evidence"]
                       if ref["source_type"] == "product_measurement")
    assert {tuple((target["attribute_id"], target["scope"], target["variant_key"])
                  for target in measurement["eligible_targets"])} == {
        (("LENGTH", "variant", "v-a"), ("WIDTH", "variant", "v-a"),
         ("LENGTH", "variant", "v-b"), ("WIDTH", "variant", "v-b")),
    }
    sent = json.dumps(request.context, ensure_ascii=False)
    assert private_source not in sent and "source_description" not in sent


def test_context_refs_stay_bound_to_exact_variant_and_requested_keys():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
    from commerce_ops.application.channel.attribute_context_evidence import AttributeContextEvidence

    pattern = CategoryAttribute("PATTERN_NAME", allow_variations=True,
                                value_type="string", allow_custom_value=True)
    ref = AttributeContextEvidence(
        evidence_id="cx_style_v-a", source_type="variant_style_name", source_field="style_name",
        source_scope="variant", source_variant_key="v-a", value="Flores",
        eligible_targets=(("PATTERN_NAME", "variant", "v-a"),),
    )

    def row(key, value="", refs=()):
        return {"attribute_id": "PATTERN_NAME", "variant_key": key, "value": value,
                "evidence_ids": list(refs), "confidence": "medium" if value else "none",
                "state": "suggested" if value else "blank",
                "blank_reason": "" if value else "no_evidence"}

    with pytest.raises(InvalidArgumentError) as error:
        parse_advisory_output({
            "schema_version": "attribute-advisory.v1", "product_attributes": [],
            "variant_attributes": [row("v-a"), row("v-b", "Floral", ("cx_style_v-a",))],
            "conflicts": [],
        }, product_attributes=(), variant_attributes=(pattern,), variant_keys=("v-a", "v-b"),
           claims=(), context_evidence={ref.evidence_id: ref})
    assert error.value.details["reason"] == "evidence_scope_mismatch"

    with pytest.raises(InvalidArgumentError) as extra_error:
        parse_advisory_output({
            "schema_version": "attribute-advisory.v1", "product_attributes": [],
            "variant_attributes":[row("v-a"), row("v-b"), row("v-unrequested")], "conflicts": [],
        }, product_attributes=(), variant_attributes=(pattern,), variant_keys=("v-a", "v-b"),
           claims=(), context_evidence={ref.evidence_id: ref})
    assert extra_error.value.details["reason"] == "unknown_or_missing_variant"


def test_internal_space_variant_key_stays_exact_in_evidence_scope_and_parsed_output():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
    from commerce_ops.application.channel.attribute_context_evidence import (
        build_attribute_context_evidence,
    )

    variant_key = "legacy black size M"
    attribute = CategoryAttribute(
        "COLOR", allow_variations=True, value_type="string", allow_custom_value=True,
    )
    context = {
        "product": {"product_name": "Cojín sintético", "facts": []},
        "variants": [{
            "variant_key": variant_key,
            "style_name": "Azul marino",
            "dimensions": {"color": "Azul marino"},
        }],
    }
    keys = _variant_keys(context)
    assert keys == (variant_key,)
    refs = build_attribute_context_evidence(
        context, product_key="synthetic-product", revision="synthetic-revision",
        category_id="synthetic-category", issued_at=1, secret=b"synthetic-secret",
        product_attributes=(), variant_attributes=(attribute,),
    )
    ref = next(item for item in refs if item.source_field == "dimensions.color")
    assert ref.eligible_targets == (("COLOR", "variant", variant_key),)

    parsed = parse_advisory_output({
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [],
        "variant_attributes": [{
            "attribute_id": "COLOR", "variant_key": variant_key, "value": "Azul marino",
            "evidence_ids": [ref.evidence_id], "confidence": "medium",
            "state": "suggested", "blank_reason": "",
        }],
        "conflicts": [],
    }, product_attributes=(), variant_attributes=(attribute,), variant_keys=keys,
       claims=(), context_evidence={ref.evidence_id: ref}, lenient_value_validation=True)
    assert parsed[2] == {variant_key: {"COLOR": "Azul marino"}}


def test_shared_variant_measurement_keeps_exact_original_numbers_and_units():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
    from commerce_ops.application.channel.attribute_context_evidence import AttributeContextEvidence

    length = CategoryAttribute("LENGTH", allow_variations=True, value_type="number_unit",
                               allowed_units=("cm",))
    ref = AttributeContextEvidence(
        evidence_id="cx_measure", source_type="product_measurement", source_field="medidas",
        source_scope="product", source_variant_key=None, value="35 x 55 cm",
        eligible_targets=(("LENGTH", "variant", "v-a"), ("LENGTH", "variant", "v-b")),
    )
    parsed = parse_advisory_output({
        "schema_version": "attribute-advisory.v1", "product_attributes": [],
        "variant_attributes": [{"attribute_id": "LENGTH", "variant_key": "v-a",
            "value": "36 cm", "evidence_ids": ["cx_measure"], "confidence": "medium",
            "state": "suggested", "blank_reason": ""}], "conflicts": [],
    }, product_attributes=(), variant_attributes=(length,), variant_keys=("v-a",), claims=(),
       context_evidence={ref.evidence_id: ref}, lenient_value_validation=True)
    assert parsed[2] == {}
    assert parsed[3] == {"v-a": {"LENGTH": "schema_mismatch"}}


def test_paris_composite_measurements_keep_axis_order_and_reject_ambiguous_sizes():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
    from commerce_ops.application.channel.attribute_context_evidence import AttributeContextEvidence

    length = CategoryAttribute("LARGO", name="Largo", value_type="number_unit",
                               allowed_units=("cm",))
    width = CategoryAttribute("ANCHO", name="Ancho", value_type="number_unit",
                              allowed_units=("cm",))
    first = AttributeContextEvidence(
        evidence_id="cx_measure_1", source_type="product_measurement", source_field="largo x ancho",
        source_scope="product", source_variant_key=None, value="40 x 60 cm",
        eligible_targets=(("LARGO", "product", None), ("ANCHO", "product", None)),
    )
    second = AttributeContextEvidence(
        evidence_id="cx_measure_2", source_type="product_measurement", source_field="largo x ancho",
        source_scope="product", source_variant_key=None, value="40 x 120 cm",
        eligible_targets=(("LARGO", "product", None), ("ANCHO", "product", None)),
    )

    def parse(attribute, value, refs):
        result = parse_advisory_output({
            "schema_version": "attribute-advisory.v1",
            "product_attributes": [{"attribute_id": attribute.attribute_id, "value": value,
                "evidence_ids": [ref.evidence_id for ref in refs], "confidence": "medium",
                "state": "suggested", "blank_reason": ""}],
            "variant_attributes": [], "conflicts": [],
        }, product_attributes=(attribute,), variant_attributes=(), variant_keys=(), claims=(),
           context_evidence={ref.evidence_id: ref for ref in refs},
           lenient_value_validation=True, paris_text_attribute_types=True)
        return result[0], result[1]

    assert parse(length, "40 cm", (first,))[0] == {"LARGO": "40 cm"}
    assert parse(width, "40 cm", (first,))[1] == {"ANCHO": "schema_mismatch"}
    assert parse(width, "60 cm", (first,))[0] == {"ANCHO": "60 cm"}
    assert parse(width, "60 cm", (first, second))[1] == {"ANCHO": "schema_mismatch"}


def test_paris_reviewed_inference_keeps_valid_sibling_when_one_row_has_bad_metadata():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output

    color = CategoryAttribute("STYLE", name="Style", value_type="enum", domain=("casual", "formal"))
    material = CategoryAttribute("PATTERN", name="Pattern", value_type="enum",
                                 domain=("solid", "floral"))
    output = {
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [
            {"attribute_id": "PATTERN", "value": "solid", "evidence_ids": [],
             "confidence": "medium", "state": "maybe", "blank_reason": ""},
            {"attribute_id": "STYLE", "value": "casual", "evidence_ids": [],
             "confidence": "high", "state": "suggested", "blank_reason": ""},
        ],
        "variant_attributes": [], "conflicts": [],
    }
    metadata = {"product": set(), "variant": {}}
    parsed = parse_advisory_output(
        output, product_attributes=(color, material), variant_attributes=(), variant_keys=(),
        claims=(), lenient_value_validation=True, paris_text_attribute_types=True,
        paris_reviewed_inference=True, metadata_collector=metadata,
    )
    assert parsed[0] == {"STYLE": "casual"}
    assert parsed[1] == {"PATTERN": "model_output_invalid"}
    assert metadata["product"] == {"STYLE"}


def test_paris_reviewed_inference_accepts_composite_dimension_suggestion_without_internal_refs():
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output

    length = CategoryAttribute("LARGO", name="Largo", value_type="number_unit",
                               allowed_units=("cm",))
    width = CategoryAttribute("ANCHO", name="Ancho", value_type="number_unit",
                              allowed_units=("cm",))
    parsed = parse_advisory_output({
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [
            {"attribute_id": "LARGO", "value": "40 cm", "evidence_ids": [],
             "confidence": "medium", "state": "suggested", "blank_reason": ""},
            {"attribute_id": "ANCHO", "value": "60 cm", "evidence_ids": [],
             "confidence": "medium", "state": "suggested", "blank_reason": ""},
        ],
        "variant_attributes": [], "conflicts": [],
    }, product_attributes=(length, width), variant_attributes=(), variant_keys=(), claims=(),
       lenient_value_validation=True, paris_text_attribute_types=True,
       paris_reviewed_inference=True)
    assert parsed[0] == {"LARGO": "40 cm", "ANCHO": "60 cm"}
    assert parsed[1] == {}

    for invalid in ("not-a-number cm", "40 in"):
        rejected = parse_advisory_output({
            "schema_version": "attribute-advisory.v1",
            "product_attributes": [{"attribute_id": "LARGO", "value": invalid,
                "evidence_ids": [], "confidence": "medium", "state": "suggested",
                "blank_reason": ""}],
            "variant_attributes": [], "conflicts": [],
        }, product_attributes=(length,), variant_attributes=(), variant_keys=(), claims=(),
           lenient_value_validation=True, paris_text_attribute_types=True,
           paris_reviewed_inference=True)
        assert rejected[0] == {}
        assert rejected[1] == {"LARGO": "schema_mismatch"}


def test_paris_reviewed_output_schema_relaxes_row_metadata_but_keeps_target_ids_strict():
    attribute = CategoryAttribute("COLOR", value_type="enum", domain=("red", "blue"))
    reviewed = _advisory_output_schema((attribute,), (), (), paris_reviewed_inference=True)
    regular = _advisory_output_schema((attribute,), (), ())
    properties = reviewed["properties"]["product_attributes"]["items"]["properties"]
    assert "enum" not in properties["state"]
    assert "enum" not in properties["confidence"]
    assert "enum" not in properties["blank_reason"]
    assert properties["attribute_id"]["enum"] == ["COLOR"]
    assert regular["properties"]["product_attributes"]["items"]["properties"]["state"]["enum"] == [
        "suggested", "blank",
    ]


def test_paris_p2_uses_only_explicit_description_as_context_evidence():
    class DescriptionProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            ref = next(row for row in request.context["context_evidence"]
                       if row["source_field"] == "description")
            return ProviderTextResponse(raw_text=json.dumps({
                "schema_version": "attribute-advisory.v1",
                "product_attributes": [{"attribute_id": "COLOR", "value": "rojo-id",
                    "evidence_ids": [ref["evidence_id"]], "confidence": "medium",
                    "state": "suggested", "blank_reason": ""}],
                "variant_attributes": [], "conflicts": [],
            }))

    h, inputs, context, _ = _harness("PRIVATE_SOURCE_DESCRIPTION_NOT_ALLOWED")
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    h.catalog.attributes = (CategoryAttribute(
        "COLOR", value_type="enum", domain=("rojo-id", "azul-id"),
        value_labels=(CategoryAttributeValueLabel("rojo-id", "Rojo"),
                      CategoryAttributeValueLabel("azul-id", "Azul"))),)
    h.catalog.variant_attribute_schema = lambda _account, category_id: AttributeSchemaResult(
        category_id=category_id, attributes=())
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Alfombra", "facts": []},
            "variants": [],
        }, media=(), source_description="PRIVATE_SOURCE_DESCRIPTION_NOT_ALLOWED",
    )
    provider = DescriptionProvider()
    h.service._ai = AiService(provider=provider)
    account = _account(channel=Channel.PARIS)
    preview = h.service.preview_evidence(account, context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        account, context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(), description="Rojo",
    )

    assert dict(result.attributes) == {"COLOR": "rojo-id"}, (result.to_public(), provider.calls[0].context)
    sent = json.dumps(provider.calls[0].context, ensure_ascii=False)
    assert "Rojo" in sent and "PRIVATE_SOURCE_DESCRIPTION_NOT_ALLOWED" not in sent
    assert "source_description" not in sent


def test_context_prompts_explain_pattern_extraction_and_non_unique_color_values():
    from commerce_ops.application.channel.attribute_advisory import (
        CONTEXT_BOUND_PROMPT, CONTEXT_TEXT_PROMPT,
    )

    for prompt in (CONTEXT_TEXT_PROMPT, CONTEXT_BOUND_PROMPT):
        assert "普通款式编号、任意标签或不含图案语义的款式名不算图案证据" in prompt
        assert "COLOR 必须忠实于同一变体的正式颜色事实" in prompt
        assert "图案/主题应填入官方图案属性" in prompt
        assert "不同尺码或变体可以重复相同 COLOR" in prompt
        assert "source_scope=product 的共享正式资料可以支持其 eligible_targets 中列出的变体" in prompt


def test_visual_main_color_requires_an_official_finite_enum():
    from commerce_ops.application.channel.optional_attributes import _visual_candidate_ids

    candidates = (
        CategoryAttribute("MAIN_COLOR", value_type="enum", allow_variations=True,
                          domain=("Multicolor", "Rosa")),
        CategoryAttribute("MAIN_COLOR_FREE", value_type="string", allow_variations=True,
                          allow_custom_value=True),
        CategoryAttribute("COLOR", value_type="string", allow_variations=True,
                          allow_custom_value=True),
    )
    assert _visual_candidate_ids(candidates) == frozenset({"MAIN_COLOR", "MAIN_COLOR_FREE", "COLOR"})


def test_v2_request_includes_required_metadata_for_product_and_variant_targets():
    h, _inputs, context = _bound_harness((
        CategoryAttribute("GENDER", required=True, conditional_required=True,
                          domain=("Mujer", "Hombre")),
        CategoryAttribute("COLOR", required=True, conditional_required=True,
                          allow_variations=True, domain=("Rojo", "Azul")),
    ), source=None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_bound_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )

    request = h.provider.calls[0][0].context["request"]
    product_gender = next(row for row in request["product_attributes"]
                          if row["attribute_id"] == "GENDER")
    variant_color = next(row for row in request["variant_attributes"]
                         if row["attribute_id"] == "COLOR")
    assert product_gender["required"] is True
    assert product_gender["conditional_required"] is True
    assert variant_color["required"] is True
    assert variant_color["conditional_required"] is True


def test_direct_material_fact_maps_by_schema_and_wins_over_context_inference():
    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Mujer algodón polera",
                        "facts": [
                            {"field": "gender", "value": "Hombre"},
                            {"field": "material", "value": "Poliéster"},
                            {"field": "composition", "value": "Algodón"},
                        ]},
            "variants": [],
        }, media=(), source_description=None,
    )
    h.catalog.attributes = (
        CategoryAttribute("GENDER", required=True, domain=("Mujer", "Hombre")),
        CategoryAttribute("MAIN_MATERIAL", required=True, domain=("Algodón", "Poliéster")),
        CategoryAttribute("COMPOSITION", required=True, domain=("Algodón", "Poliéster")),
    )
    provider = ContextInferenceProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert preview["claims"] == []
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )
    assert dict(result.attributes) == {
        "GENDER": "Hombre", "MAIN_MATERIAL": "Poliéster", "COMPOSITION": "Algodón",
    }
    assert result.review_required_attributes == ()
    rows = provider.calls[0][0].context["evidence_ledger"]
    assert {(row["attribute_id"], row["value_or_span"]) for row in rows} == {
        ("GENDER", "Hombre"), ("MAIN_MATERIAL", "Poliéster"),
        ("COMPOSITION", "Algodón"),
    }
    retained = provider.calls[0][0].context["context_evidence"]
    assert retained
    direct_values = {}
    for row in rows:
        direct_values.setdefault(row["attribute_id"], set()).add(row["value_or_span"].casefold())
    assert all(row["value"].casefold() in direct_values[target["attribute_id"]]
               for row in retained for target in row["eligible_targets"])


def test_direct_legal_numeric_fact_is_requested_without_unit_invention():
    h, inputs, context, _ = _harness(None)
    h.service._profile = _profile(
        prompt_version="channel_attributes_p2_v2",
        schema_version="channel_attributes_evidence_v1",
    )
    inputs.snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-2", hero_version_id="", context={
            "product": {"product_key": "p-1", "product_name": "Medida", "facts": [
                {"field": "HEIGHT", "value": "12.5"},
            ]},
            "variants": [],
        }, media=(), source_description=None,
    )
    h.catalog.attributes = (CategoryAttribute(
        "HEIGHT", required=True, value_type="number", domain=("12.5",)),)
    provider = ContextInferenceProvider()
    h.service._ai = AiService(provider=provider)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        approved_evidence_ids=(),
    )
    assert dict(result.attributes) == {"HEIGHT": "12.5"}
    assert result.review_required_attributes == ()
    row = provider.calls[0][0].context["evidence_ledger"][0]
    assert row["attribute_id"] == "HEIGHT" and row["value_or_span"] == "12.5"


def test_material_schema_prefers_explicit_material_id_when_both_material_fields_exist():
    h, inputs, context, _ = _harness("材质：棉")
    h.catalog.attributes = (
        CategoryAttribute("MATERIAL"), CategoryAttribute("MAIN_MATERIAL"),
        CategoryAttribute("COMPOSITION"),
    )
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert [claim["attribute_id"] for claim in preview["claims"]] == ["MATERIAL"]


def test_bound_existing_color_text_does_not_block_pattern_image_evidence():
    h, _inputs, context = _bound_harness((
        CategoryAttribute("COLOR", allow_variations=True, domain=("Rojo", "Azul")),
        CategoryAttribute("PATTERN", allow_variations=True, value_type="string", allow_custom_value=True),
    ), source=None)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert preview["image_count"] == 2
    result = h.service.suggest(_account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"])
    assert h.provider.calls
    request = h.provider.calls[0][0]
    visual = request.context["visual_evidence"]
    assert {row["attribute_id"] for row in visual} == {"COLOR", "PATTERN"}
    # Existing explicit COLOR evidence for v-1 does not suppress image evidence for PATTERN.
    assert any(row["variant_key"] == "v-1" and row["attribute_id"] == "PATTERN" for row in visual)
    assert not any(row["variant_key"] == "v-1" and row["attribute_id"] == "COLOR" for row in visual)
    assert dict(dict(result.variant_attributes)["v-1"])["PATTERN"] == "Rayas"


def test_variant_request_keeps_subjects_scoped_per_variant_after_locks():
    h, _inputs, context = _bound_harness((
        CategoryAttribute("COLOR", allow_variations=True, domain=("Rojo", "Azul")),
        CategoryAttribute("PATTERN", allow_variations=True, value_type="string", allow_custom_value=True),
    ), source=None)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(
        _account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"],
        locked_variant_attributes={"v-2": ("PATTERN",)},
    )
    request = h.provider.calls[0][0].context["request"]["variant_attributes"]
    assert {(row["variant_key"], row["attribute_id"]) for row in request} == {
        ("v-1", "COLOR"), ("v-1", "PATTERN"), ("v-2", "COLOR"),
    }
    assert dict(dict(result.unfilled_variant_attributes)["v-2"])["PATTERN"] == "manual_value_locked"


def test_bound_pattern_image_triggers_model_when_text_ledger_is_empty():
    h, _inputs, context = _bound_harness((
        CategoryAttribute("PATTERN", allow_variations=True, value_type="string", allow_custom_value=True),
        CategoryAttribute("SURFACE_FINISH", value_type="string", allow_custom_value=True),
    ), source=None, first_color=None)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    result = h.service.suggest(_account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"])
    assert h.provider.calls
    request = h.provider.calls[0][0]
    assert request.context["evidence_ledger"] == []
    assert request.context["visual_evidence"]
    assert any(row["attribute_id"] == "SURFACE_FINISH" and row["scope"] == "product"
               for row in request.context["visual_evidence"])
    assert dict(dict(result.variant_attributes)["v-1"])["PATTERN"] == "Rayas"


def test_product_color_text_blocks_visual_color_from_becoming_variant_conflict():
    h, _inputs, context = _bound_harness((
        CategoryAttribute("COLOR", allow_variations=True, domain=("Rojo", "Azul")),
    ), source="color: Rojo", first_color=None)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert preview["visual_status"] == "text_only"
    assert preview["visual_reason"] == "no_visual_candidates" and preview["image_count"] == 0
    result = h.service.suggest(_account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"])
    assert not h.provider.calls
    assert dict(dict(result.unfilled_variant_attributes)["v-1"])["COLOR"] == "no_evidence"


def test_bound_projection_renumbers_a_later_image_and_binds_preview_to_media():
    h, inputs, context = _bound_harness((
        CategoryAttribute("COLOR", allow_variations=True, domain=("Rojo", "Azul")),
    ), source=None, first_color="Rojo")
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert preview["image_count"] == 1
    # Swap the second bound image after preview while preserving product revision and Hero id.
    old = inputs.bound
    second = old.media[1]
    changed = old.media[0]
    new_media = (old.media[0], AiRunMedia(second.media_id, second.mime_type,
                    hashlib.sha256(b"changed-second-image").hexdigest(), b"changed-second-image"))
    new_sha = new_media[1].sha256
    changed_context = dict(old.context)
    changed_context["variants"] = [dict(row) for row in old.context["variants"]]
    changed_context["variants"][1]["image_id"] = new_sha
    changed_context["images"] = [dict(row) for row in old.context["images"]]
    changed_context["images"][1]["image_id"] = new_sha
    inputs.bound = OptionalAttributeInputSnapshot(
        source_revision_id=old.source_revision_id, hero_version_id=old.hero_version_id,
        context=changed_context, media=new_media,
    )
    with pytest.raises(InvalidArgumentError) as error:
        h.service.suggest(_account(), context, product_key="p-1", source_revision_id="rev-2",
            category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"])
    assert error.value.details["reason"] == "evidence_preview_mismatch"

    # A fresh projection with v-1 COLOR grounded in text sends only v-2's image at position 1.
    inputs.bound = old
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    h.service.suggest(_account(), context, product_key="p-1", source_revision_id="rev-2",
        category_id="MLC1051", evidence_preview_id=preview["evidence_preview_id"])
    request = h.provider.calls[0][0]
    assert len(request.media) == 1 and request.media[0].sha256 == old.media[1].sha256
    assert len(request.context["images"]) == 1
    assert request.context["images"][0]["position"] == 1
    assert request.context["images"][0]["variant_keys"] == ["v-2"]
    assert request.context["images"][0]["image_id"].startswith("vi_")
    assert old.media[1].sha256 not in json.dumps(request.context)
    assert request.context["visual_evidence"][0]["variant_key"] == "v-2"
    assert request.context["visual_evidence"][0]["image_position"] == 1


def test_bound_missing_hero_falls_back_to_text_but_identity_errors_fail_closed():
    class MissingBinding(BoundInputs):
        def load(self, context, **kwargs):
            raise InvalidStateError("no usable hero", details={
                "field": "heroes", "reason": "hero_binding_missing"})

    inputs = MissingBinding(source="Mujer")
    h = Harness(catalog=FakeCatalog(attributes=(CategoryAttribute("GENDER", required=True),)), inputs=inputs)
    h.service._profile = _profile(prompt_version="channel_attributes_bound_p2_v1",
                                  schema_version="channel_attributes_evidence_v1")
    context = _ctx(Capability.READ, Capability.AI_INVOKE)
    preview = h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051",
                                         hero_version_id="hero-requested")
    assert preview["mode"] == "bound_vision" and preview["visual_status"] == "text_only"
    assert preview["visual_reason"] == "hero_binding_missing"
    assert preview["image_count"] == 0 and preview["hero_version_id"] == "hero-requested"

    class RevisionDrift(BoundInputs):
        def load(self, context, **kwargs):
            raise InvalidStateError("revision changed", details={
                "field": "revision", "reason": "revision_drift"})

    drift = RevisionDrift(source="Mujer")
    h.inputs = drift
    h.service._inputs = drift
    with pytest.raises(InvalidStateError) as error:
        h.service.preview_evidence(_account(), context, "p-1", "rev-2", "MLC1051")
    assert error.value.details["reason"] == "revision_drift"
    assert not any(kind == "text" for kind, _kwargs in drift.calls)


def _minimal_advisory_payload(confidence: str) -> str:
    return json.dumps({
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [{
            "attribute_id": "COLOR", "value": "", "evidence_ids": [],
            "confidence": confidence, "state": "blank", "blank_reason": "no_evidence",
        }],
        "variant_attributes": [], "conflicts": [],
    })


def test_paris_output_schema_error_gets_one_safe_full_repair_attempt():
    class RepairingProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            raw = (_minimal_advisory_payload("PRIVATE_SENTINEL") if len(self.calls) == 1
                   else _minimal_advisory_payload("none"))
            return ProviderTextResponse(raw_text=raw)

    h = Harness()
    provider = RepairingProvider()
    h.service._ai = AiService(provider=provider)
    attribute = CategoryAttribute("COLOR")
    schema = _advisory_output_schema((attribute,), (), ())
    proposal = h.service._run_ai(
        {"request": {"product_attributes": [{"attribute_id": "COLOR"}]}}, (), (attribute,),
        prompt="synthetic Paris prompt", schema=schema, retry_output_schema_once=True,
    )

    assert proposal["product_attributes"][0]["confidence"] == "none"
    assert len(provider.calls) == 2
    first, second = provider.calls
    assert first.run_id != second.run_id
    assert first.context == second.context
    assert first.schema == second.schema
    assert first.media == second.media
    assert "product_attributes[0].confidence (value_not_allowed)" in second.prompt
    assert "PRIVATE_SENTINEL" not in second.prompt
    assert "重新生成完整的全部商品与 SKU 属性行" in second.prompt


def test_paris_output_repair_does_not_retry_provider_failures():
    class FailedProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            raise ProviderTransportError("synthetic transport detail")

    h = Harness()
    provider = FailedProvider()
    h.service._ai = AiService(provider=provider)
    attribute = CategoryAttribute("COLOR")
    with pytest.raises(InvalidArgumentError) as error:
        h.service._run_ai(
            {}, (), (attribute,), schema=_advisory_output_schema((attribute,), (), ()),
            retry_output_schema_once=True,
        )
    assert error.value.details["reason"] == "provider_unavailable"
    assert len(provider.calls) == 1


def test_paris_invalid_repair_remains_fail_closed_after_exactly_one_retry():
    class InvalidProvider:
        def __init__(self):
            self.calls = []

        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            return ProviderTextResponse(raw_text=_minimal_advisory_payload("PRIVATE_SENTINEL"))

    h = Harness()
    provider = InvalidProvider()
    h.service._ai = AiService(provider=provider)
    attribute = CategoryAttribute("COLOR")
    with pytest.raises(InvalidArgumentError) as error:
        h.service._run_ai(
            {}, (), (attribute,), schema=_advisory_output_schema((attribute,), (), ()),
            retry_output_schema_once=True,
        )
    assert error.value.details["reason"] == "model_output_invalid"
    assert len(provider.calls) == 2
    assert provider.calls[0].run_id != provider.calls[1].run_id
    assert "PRIVATE_SENTINEL" not in str(error.value)


@pytest.mark.parametrize("mismatch", ["run_id", "profile_key", "result_type"])
def test_paris_rejects_result_not_bound_to_current_request(mismatch):
    class MismatchedService:
        def run(self, request, *, timeout_seconds):
            if mismatch == "result_type":
                return {"status": "success"}
            return AiRunResult(
                run_id=("wrong-run-id" if mismatch == "run_id" else request.run_id),
                profile=(_profile(profile_key="other-profile")
                         if mismatch == "profile_key" else request.profile),
                status="success",
                proposal=json.loads(_minimal_advisory_payload("none")),
            )

    h = Harness()
    h.service._ai = MismatchedService()
    attribute = CategoryAttribute("COLOR")
    with pytest.raises(ConfigurationError) as error:
        h.service._run_ai(
            {}, (), (attribute,), schema=_advisory_output_schema((attribute,), (), ()),
        )
    assert error.value.details["reason"] == (
        "invalid_result" if mismatch == "result_type" else "result_mismatch")


def test_paris_rejects_mismatched_repair_result_run_id():
    class InvalidThenWrongRunIdService:
        def __init__(self):
            self.calls = []
            self.first = AiService(provider=type("Provider", (), {
                "complete": lambda _self, request, *, timeout_seconds:
                    ProviderTextResponse(raw_text=_minimal_advisory_payload("PRIVATE_SENTINEL"))
            })())

        def run(self, request, *, timeout_seconds):
            self.calls.append(request)
            if len(self.calls) == 1:
                return self.first.run(request, timeout_seconds=timeout_seconds)
            return AiRunResult(
                run_id="wrong-repair-run-id", profile=request.profile, status="success",
                proposal=json.loads(_minimal_advisory_payload("none")),
            )

    h = Harness()
    ai = InvalidThenWrongRunIdService()
    h.service._ai = ai
    attribute = CategoryAttribute("COLOR")
    with pytest.raises(ConfigurationError) as error:
        h.service._run_ai(
            {}, (), (attribute,), schema=_advisory_output_schema((attribute,), (), ()),
            retry_output_schema_once=True,
        )
    assert error.value.details["reason"] == "result_mismatch"
    assert len(ai.calls) == 2
    assert ai.calls[0].run_id != ai.calls[1].run_id


def test_paris_trailing_explanation_regenerates_once_without_echoing_it():
    class Provider:
        def __init__(self): self.calls = []
        def complete(self, request, *, timeout_seconds):
            self.calls.append(request)
            raw = _minimal_advisory_payload("none")
            if len(self.calls) == 1: raw += " PRIVATE_TRAILING_SENTINEL"
            return ProviderTextResponse(raw_text=raw)
    h = Harness()
    provider = Provider()
    h.service._ai = AiService(provider=provider)
    attribute = CategoryAttribute("COLOR")
    result = h.service._run_ai(
        {"request": {"product_attributes": [{"attribute_id": "COLOR"}]}}, (), (attribute,),
        prompt="synthetic Paris prompt", schema=_advisory_output_schema((attribute,), (), ()),
        retry_output_schema_once=True,
    )
    assert result["product_attributes"][0]["confidence"] == "none"
    assert len(provider.calls) == 2
    assert "response (trailing_content)" in provider.calls[1].prompt
    assert "PRIVATE_TRAILING_SENTINEL" not in provider.calls[1].prompt


@pytest.mark.parametrize("paris,eligible,accepted", [(True,True,True),(False,True,False),(True,False,False)])
def test_paris_context_overconfidence_is_downgraded_without_widening_scope(paris, eligible, accepted):
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
    from commerce_ops.application.channel.attribute_context_evidence import AttributeContextEvidence
    attr = CategoryAttribute("DESIGN", name="Diseño", value_type="string", allow_variations=True)
    ref = AttributeContextEvidence(evidence_id="cx_fact", source_type="variant_dimension",
        source_field="pattern", source_scope="variant", source_variant_key="v1",
        value="rayas", eligible_targets=(("DESIGN", "variant", "v1" if eligible else "other"),))
    metadata = {}
    parsed = parse_advisory_output({"schema_version":"attribute-advisory.v1", "product_attributes":[],
        "variant_attributes":[{"attribute_id":"DESIGN","variant_key":"v1","value":"Rayas",
            "evidence_ids":["cx_fact"],"confidence":"high","state":"suggested","blank_reason":""}],
        "conflicts":[]}, product_attributes=(), variant_attributes=(attr,), variant_keys=("v1",),
        claims=(), context_evidence={ref.evidence_id:ref}, lenient_value_validation=True,
        paris_text_attribute_types=paris, metadata_collector=metadata)
    if accepted:
        assert parsed[2] == {"v1":{"DESIGN":"Rayas"}}
        assert metadata["variant"]["v1"] == {"DESIGN"}
    else:
        assert parsed[2] == {}
        assert parsed[3]["v1"]["DESIGN"] == "model_output_invalid"
