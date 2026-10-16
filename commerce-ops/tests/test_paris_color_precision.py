"""Paris color values stay inside the official domain and preserve color meaning."""
from __future__ import annotations

import pytest

from commerce_ops.application.channel.adapter import CategoryAttribute, CategoryAttributeValueLabel
from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
from commerce_ops.application.channel.attribute_evidence import EvidenceClaim
from commerce_ops.application.channel.optional_attributes import (
    OptionalAttributeInputSnapshot, _visual_claim_blocklist,
)
from commerce_ops.application.contracts import InvalidArgumentError


def _color_attribute(*, allow_custom: bool = False, labels=None) -> CategoryAttribute:
    labels = labels or (
        CategoryAttributeValueLabel("color-rojo", "Rojo"),
        CategoryAttributeValueLabel("color-rojo-oscuro", "Rojo Oscuro"),
        CategoryAttributeValueLabel("color-multicolor", "Multicolor"),
        CategoryAttributeValueLabel("color-rosa", "Rosa"),
    )
    return CategoryAttribute(
        "705bb298-6558-425c-9a4c-3e1b65c73060", name="Color", value_type="list",
        allow_custom_value=allow_custom, allow_variations=True,
        domain=tuple(item.value_id for item in labels), value_labels=tuple(labels),
    )


def _claim(attribute, value: str, *, key: str = "v-1") -> EvidenceClaim:
    return EvidenceClaim(
        "ve_current_" + key, attribute.attribute_id, value, "current_attribute",
        scope="variant", variant_key=key, source_type="current_attribute",
    )


def _parse(attribute, *, value: str, evidence_ids, claims=(), visual_evidence=None,
           confidence="medium", variant_keys=("v-1",), paris=True, lenient=True):
    proposal = {
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [],
        "variant_attributes": [{
            "attribute_id": attribute.attribute_id, "variant_key": "v-1", "value": value,
            "evidence_ids": list(evidence_ids), "confidence": confidence,
            "state": "suggested", "blank_reason": "",
        }],
        "conflicts": [],
    }
    return parse_advisory_output(
        proposal, product_attributes=(), variant_attributes=(attribute,),
        variant_keys=variant_keys, claims=tuple(claims),
        visual_evidence=visual_evidence, lenient_value_validation=lenient,
        paris_text_attribute_types=paris,
    )


def test_exact_color_label_and_spelling_normalization_map_to_official_id():
    attribute = _color_attribute()
    claim = _claim(attribute, " RÓJO__oscuro ")

    result = _parse(attribute, value="color-rojo-oscuro", evidence_ids=(claim.evidence_id,), claims=(claim,))

    assert result[2] == {"v-1": {attribute.attribute_id: "color-rojo-oscuro"}}
    assert result[3] == {}


def test_pure_color_does_not_collapse_to_a_nearby_official_color():
    attribute = _color_attribute()
    claim = _claim(attribute, "rojo_oscuro")

    result = _parse(attribute, value="color-rojo", evidence_ids=(claim.evidence_id,), claims=(claim,))

    assert result[2] == {}
    assert result[3] == {"v-1": {attribute.attribute_id: "schema_mismatch"}}


def test_color_must_remain_an_official_value_even_when_custom_values_are_enabled():
    attribute = _color_attribute(allow_custom=True)
    claim = _claim(attribute, "Rojo oscuro artesanal")

    result = _parse(attribute, value=claim.value, evidence_ids=(claim.evidence_id,), claims=(claim,))

    assert result[2] == {}
    assert result[3] == {"v-1": {attribute.attribute_id: "schema_mismatch"}}


def test_multicolor_claim_allows_only_bound_image_main_color_and_marks_review():
    attribute = _color_attribute()
    claim = _claim(attribute, "Multicolor")
    metadata = {"product": set(), "variant": {}}
    result = parse_advisory_output(
        {
            "schema_version": "attribute-advisory.v1", "product_attributes": [],
            "variant_attributes": [{
                "attribute_id": attribute.attribute_id, "variant_key": "v-1",
                "value": "color-rojo", "evidence_ids": ["ve_image_v1"],
                "confidence": "medium", "state": "suggested", "blank_reason": "",
            }],
            "conflicts": [],
        }, product_attributes=(), variant_attributes=(attribute,), variant_keys=("v-1",),
        claims=(claim,), visual_evidence={
            "ve_image_v1": (attribute.attribute_id, "variant", "v-1"),
        }, metadata_collector=metadata, lenient_value_validation=True,
        paris_text_attribute_types=True,
    )

    assert result[2] == {"v-1": {attribute.attribute_id: "color-rojo"}}
    assert metadata["variant"] == {"v-1": {attribute.attribute_id}}


def test_bare_mix_does_not_select_a_main_color_without_visual_evidence():
    attribute = _color_attribute()
    claim = _claim(attribute, "Mix")

    result = _parse(attribute, value="color-rojo", evidence_ids=(claim.evidence_id,), claims=(claim,))

    assert result[2] == {}
    assert result[3] == {"v-1": {attribute.attribute_id: "schema_mismatch"}}


def test_mix_image_must_belong_to_exact_sku_and_pure_color_claim_cannot_be_overridden():
    attribute = _color_attribute()
    mix = _claim(attribute, "Multicolor")
    with pytest.raises(InvalidArgumentError) as cross_sku:
        parse_advisory_output(
            {
                "schema_version": "attribute-advisory.v1", "product_attributes": [],
                "variant_attributes": [{
                    "attribute_id": attribute.attribute_id, "variant_key": "v-1",
                    "value": "color-rojo", "evidence_ids": ["ve_image_v2"],
                    "confidence": "medium", "state": "suggested", "blank_reason": "",
                }], "conflicts": [],
            }, product_attributes=(), variant_attributes=(attribute,),
            variant_keys=("v-1",), claims=(mix,),
            visual_evidence={"ve_image_v2": (attribute.attribute_id, "variant", "v-2")},
            lenient_value_validation=False, paris_text_attribute_types=True,
        )
    assert cross_sku.value.details["reason"] == "invalid_visual_evidence"

    pure = _claim(attribute, "Rojo")
    with pytest.raises(InvalidArgumentError) as override:
        parse_advisory_output(
            {
                "schema_version": "attribute-advisory.v1", "product_attributes": [],
                "variant_attributes": [{
                    "attribute_id": attribute.attribute_id, "variant_key": "v-1",
                    "value": "color-rosa", "evidence_ids": ["ve_image_v1"],
                    "confidence": "medium", "state": "suggested", "blank_reason": "",
                }], "conflicts": [],
            }, product_attributes=(), variant_attributes=(attribute,), variant_keys=("v-1",),
            claims=(pure,), visual_evidence={
                "ve_image_v1": (attribute.attribute_id, "variant", "v-1"),
            }, lenient_value_validation=False, paris_text_attribute_types=True,
        )
    assert override.value.details["reason"] == "evidence_scope_mismatch"


def test_unrecorded_visual_color_requires_medium_review_and_ml_contract_is_unchanged():
    attribute = _color_attribute()
    metadata = {"product": set(), "variant": {}}
    result = parse_advisory_output(
        {
            "schema_version": "attribute-advisory.v1", "product_attributes": [],
            "variant_attributes": [{
                "attribute_id": attribute.attribute_id, "variant_key": "v-1",
                "value": "color-rojo", "evidence_ids": ["ve_image_v1"],
                "confidence": "high", "state": "suggested", "blank_reason": "",
            }], "conflicts": [],
        }, product_attributes=(), variant_attributes=(attribute,), variant_keys=("v-1",),
        claims=(), visual_evidence={"ve_image_v1": (attribute.attribute_id, "variant", "v-1")},
        metadata_collector=metadata, lenient_value_validation=False,
        paris_text_attribute_types=True,
    )
    assert result[2] == {"v-1": {attribute.attribute_id: "color-rojo"}}
    assert metadata["variant"] == {"v-1": {attribute.attribute_id}}

    dark_claim = _claim(attribute, "rojo_oscuro")
    with pytest.raises(InvalidArgumentError) as ml:
        _parse(attribute, value="color-rojo", evidence_ids=(dark_claim.evidence_id,),
               claims=(dark_claim,), paris=False, lenient=False)
    assert ml.value.details["reason"] == "evidence_scope_mismatch"


def test_multicolor_visual_exception_reaches_only_official_color_sku_blocklist():
    attribute = _color_attribute()
    snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-synthetic", hero_version_id="hero-synthetic",
        context={"product": {"facts": []}, "variants": [{
            "variant_key": "v-1", "dimensions": {"color": "Multicolor"},
        }]}, media=(), source_description=None,
    )
    subject = (attribute.attribute_id, "variant", "v-1")

    blocklist = _visual_claim_blocklist(
        snapshot, product_key="product-synthetic", revision="rev-synthetic",
        category_id="category-synthetic", attribute_specs=(attribute,),
        multicolor_color_attributes=(attribute,),
    )

    assert subject not in blocklist

    pure_snapshot = OptionalAttributeInputSnapshot(
        source_revision_id="rev-synthetic", hero_version_id="hero-synthetic",
        context={"product": {"facts": []}, "variants": [{
            "variant_key": "v-1", "dimensions": {"color": "Rojo"},
        }]}, media=(), source_description=None,
    )
    pure_blocklist = _visual_claim_blocklist(
        pure_snapshot, product_key="product-synthetic", revision="rev-synthetic",
        category_id="category-synthetic", attribute_specs=(attribute,),
        multicolor_color_attributes=(attribute,),
    )
    assert subject in pure_blocklist
