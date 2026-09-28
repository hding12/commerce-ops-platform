"""Proposal 字段作用域整理 helper 的纯函数合同测试。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from dataclasses import replace

from core.product_types import (
    CopyRules,
    DimensionPolicy,
    DimensionUsage,
    FieldDefinition,
    FieldType,
    MediaRequirements,
    ProductTypeDefinition,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)
from core.v2.enums import DimensionKey, FieldScope, FieldState
from core.v2.fields import FormalText

from commerce_ops.application.intake.contracts import (
    Confidence,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    ProposalDimension,
    ProposalDraft,
    ProposalField,
)
from commerce_ops.application.intake.field_repair import (
    repair_proposal,
    resolve_field,
)
from commerce_ops.application.intake.generic_adapter import (
    GENERIC_ADAPTER_VERSION,
    build_generic_definition,
    build_generic_definition_v1,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 28, 9, 0, tzinfo=UTC)


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def text_value(value: str) -> str:
    return canon({"state": "value", "value": {"locale": "es-CL", "value": value}})


def controlled_value(code: str, label: str) -> str:
    return canon({"state": "value", "value": {"code": code, "label_es": label}})


def evidence(source: str = "media_a") -> EvidenceItem:
    return EvidenceItem("image", source, "图片证据")


def field(
    key: str,
    value: str,
    *,
    manual: bool = False,
    original: str | None = None,
    evidences: tuple[EvidenceItem, ...] = ((),)[0],
    warnings: tuple[str, ...] = (),
) -> ProposalField:
    return ProposalField(
        field_key=key,
        value_json=value,
        original_ai_value_json=value if original is None else original,
        label_zh="字段",
        explanation_zh="说明",
        confidence=Confidence.HIGH,
        evidence=evidences,
        warning_codes=warnings,
        manually_edited=manual,
    )


def proposal(
    *,
    product_fields: tuple[ProposalField, ...] = (),
    style_fields: tuple[ProposalField, ...] = (),
    variant_fields: tuple[ProposalField, ...] = (),
    color_dimension: ProposalDimension | None = None,
    styles: tuple[DraftStyle, ...] | None = None,
) -> ProposalDraft:
    if styles is None:
        styles = (
            DraftStyle(
                style_id="st_1",
                name_es="Único",
                fields=style_fields,
                variants=(DraftVariant(
                    variant_id="va_1",
                    review_name="Rojo",
                    color_dimension=color_dimension,
                    fields=variant_fields,
                    hero_media_ids=("h_1",),
                    detail_media_ids=("d_1",),
                ),),
            ),
        )
    return ProposalDraft(
        ai_run_id="run_1",
        product_type_key="alfombras",
        adapter_version=GENERIC_ADAPTER_VERSION,
        product_key_candidate="alfombra",
        name_es="Alfombra",
        product_fields=product_fields,
        styles=styles,
        generated_at=T0,
    )


def generic_definition():
    return build_generic_definition(
        product_type_key="alfombras",
        name_es="Alfombras",
        name_zh="地毯",
        sku_category_code="ALF",
    )


def style_only_definition() -> ProductTypeDefinition:
    return ProductTypeDefinition(
        product_type_key="scope-test",
        sku_category_code="SCT",
        name_es=FormalText("Scope test"),
        name_zh="作用域测试",
        adapter_version="1.0.0",
        fields=(FieldDefinition(
            field_key="material",
            field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=100),
            label_es=FormalText("Material"),
            label_zh="材质",
            explanation_zh="材质",
            scope_policies=(ScopeFieldPolicy(
                scope=FieldScope.STYLE,
                required=False,
                allowed_states=frozenset({FieldState.UNSET}),
            ),),
        ),),
        dimension_policy=DimensionPolicy(
            color=DimensionUsage.OPTIONAL, size=DimensionUsage.OPTIONAL),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(),
        media_requirements=MediaRequirements(),
    )


def required_style_definition() -> ProductTypeDefinition:
    definition = style_only_definition()
    return replace(
        definition,
        fields=(replace(
            definition.fields[0],
            scope_policies=(ScopeFieldPolicy(
                scope=FieldScope.STYLE,
                required=True,
                allowed_states=frozenset(),
            ),),
        ),),
    )


def test_alias_maps_to_canonical_and_is_idempotent() -> None:
    original = field("material", text_value("algodón"), evidences=(evidence(),))
    first = repair_proposal(proposal(product_fields=(original,)), generic_definition())
    assert [item.field_key for item in first.proposal.product_fields] == ["material_visual"]
    assert first.records[0].original_field == original
    assert first.records[0].action == "map"
    assert first.issues == ()

    second = repair_proposal(first.proposal, generic_definition())
    assert second.proposal == first.proposal
    assert second.records == ()
    assert second.issues == ()


def test_illegal_scope_moves_only_to_unique_legal_existing_container() -> None:
    original = field("material", text_value("algodón"))
    moved = repair_proposal(
        proposal(product_fields=(original,)), style_only_definition())
    assert moved.proposal.product_fields == ()
    assert moved.proposal.styles[0].fields[0].field_key == "material"
    assert moved.records[0].target_scope is FieldScope.STYLE

    ambiguous = proposal(
        product_fields=(original,),
        styles=(
            DraftStyle("st_1", "A", variants=(DraftVariant("va_1", "A"),)),
            DraftStyle("st_2", "B", variants=(DraftVariant("va_2", "B"),)),
        ),
    )
    blocked = repair_proposal(ambiguous, style_only_definition())
    assert blocked.proposal.product_fields == (original,)
    assert any(issue.code == "scope_ambiguous" for issue in blocked.issues)


def test_collision_same_value_merges_and_different_value_is_retained() -> None:
    canonical = field("material_visual", text_value("algodón"), evidences=(evidence("m1"),))
    alias = field("material", text_value("algodón"), evidences=(evidence("m2"),))
    merged = repair_proposal(
        proposal(product_fields=(canonical, alias)), generic_definition())
    assert len(merged.proposal.product_fields) == 1
    assert {item.source_id for item in merged.proposal.product_fields[0].evidence} == {"m1", "m2"}
    assert merged.records[0].action == "merge"

    different = field("material", text_value("lana"), evidences=(evidence("m3"),))
    conflict = repair_proposal(
        proposal(product_fields=(canonical, different)), generic_definition())
    assert [item.field_key for item in conflict.proposal.product_fields] == [
        "material_visual", "material"]
    assert any(issue.code == "field_conflict" for issue in conflict.issues)


def test_dimension_normalization_requires_controlled_unedited_value() -> None:
    source = field("color", controlled_value("rojo", "Rojo"), evidences=(evidence(),))
    result = repair_proposal(
        proposal(variant_fields=(source,)), generic_definition())
    variant = result.proposal.styles[0].variants[0]
    assert variant.fields == ()
    assert variant.color_dimension is not None
    assert variant.color_dimension.current == ControlledValue("rojo", "Rojo")
    assert variant.color_dimension.original_ai_value == variant.color_dimension.current
    assert "system_normalization" in variant.color_dimension.warning_codes
    assert any(item.evidence_type == "system_normalization" for item in variant.color_dimension.evidence)
    assert result.records[0].action == "normalize_dimension"

    plain = field("color", text_value("azul marino"))
    kept = repair_proposal(proposal(variant_fields=(plain,)), generic_definition())
    assert kept.proposal.styles[0].variants[0].fields == (plain,)
    assert kept.proposal.styles[0].variants[0].color_dimension is None
    assert kept.records == ()


def test_dimension_conflict_and_manual_value_are_not_overwritten() -> None:
    source = field("color", controlled_value("rojo", "Rojo"))
    existing = ProposalDimension(
        current=ControlledValue("azul", "Azul"),
        original_ai_value=ControlledValue("azul", "Azul"),
        manually_edited=False,
    )
    conflict = repair_proposal(
        proposal(variant_fields=(source,), color_dimension=existing), generic_definition())
    assert conflict.proposal.styles[0].variants[0].fields == (source,)
    assert conflict.proposal.styles[0].variants[0].color_dimension == existing
    assert any(issue.code == "dimension_conflict" for issue in conflict.issues)

    unset_manual = ProposalDimension(current=None, original_ai_value=None, manually_edited=True)
    manual = repair_proposal(
        proposal(variant_fields=(source,), color_dimension=unset_manual), generic_definition())
    assert manual.proposal.styles[0].variants[0].fields == (source,)
    assert any(issue.code == "dimension_manual_edit" for issue in manual.issues)

    edited_field = field("color", controlled_value("rojo", "Rojo"), manual=True)
    edited = repair_proposal(
        proposal(variant_fields=(edited_field,)), generic_definition())
    assert edited.proposal.styles[0].variants[0].fields == (edited_field,)
    assert edited.proposal.styles[0].variants[0].color_dimension is None
    assert any(issue.code == "dimension_manual_edit" for issue in edited.issues)


def test_unknown_and_invalid_values_stay_visible_and_formal_definition_does_not_widen() -> None:
    unknown = field("not_known", text_value("dato"))
    result = repair_proposal(proposal(product_fields=(unknown,)), generic_definition())
    assert result.proposal.product_fields == (unknown,)
    assert any(issue.code == "unknown_field" for issue in result.issues)

    invalid = field("material_visual", controlled_value("x", "X"))
    invalid_result = repair_proposal(proposal(product_fields=(invalid,)), generic_definition())
    assert invalid_result.proposal.product_fields == (invalid,)
    assert any(issue.code == "invalid_value" for issue in invalid_result.issues)

    legacy = build_generic_definition_v1(
        product_type_key="alfombras", name_es="Alfombras", name_zh="地毯",
        sku_category_code="ALF")
    style_field = field("material_visual", text_value("algodón"))
    formal_result = repair_proposal(proposal(style_fields=(style_field,)), legacy)
    assert formal_result.proposal.styles[0].fields == ()
    assert formal_result.proposal.product_fields == (style_field,)
    assert formal_result.issues == ()
    assert tuple(policy.scope for policy in legacy.fields[
        next(index for index, item in enumerate(legacy.fields)
             if item.field_key == "material_visual")
    ].scope_policies) == (FieldScope.PRODUCT,)


def test_resolve_field_actions_are_explicit_and_safe() -> None:
    source = field("unknown_note", text_value("detalle"))
    noted = resolve_field(
        proposal(product_fields=(source,)), generic_definition(),
        source_scope=FieldScope.PRODUCT,
        source_field_key="unknown_note",
        action="note",
        target_scope=FieldScope.PRODUCT,
        target_field_key="descripcion_factual",
    )
    assert noted.proposal.product_fields == ()
    assert noted.records[0].action == "note"

    existing_description = field("descripcion_factual", text_value("existente"))
    conflict = resolve_field(
        proposal(product_fields=(existing_description, source)), generic_definition(),
        source_scope=FieldScope.PRODUCT,
        source_field_key="unknown_note",
        action="map",
        target_scope=FieldScope.PRODUCT,
        target_field_key="descripcion_factual",
    )
    assert conflict.proposal.product_fields == (existing_description, source)
    assert any(issue.code == "field_conflict" for issue in conflict.issues)

    ignored = resolve_field(
        proposal(product_fields=(source,)), generic_definition(),
        source_scope=FieldScope.PRODUCT,
        source_field_key="unknown_note",
        action="ignore",
    )
    assert ignored.proposal.product_fields == ()
    assert ignored.records[0].action == "ignore"

    required = field("material", text_value("algodón"))
    required_result = resolve_field(
        proposal(style_fields=(required,)), required_style_definition(),
        source_scope=FieldScope.STYLE,
        source_style_id="st_1",
        source_field_key="material",
        action="ignore",
    )
    assert required_result.proposal.styles[0].fields == (required,)
    assert any(issue.code == "ignore_not_allowed" for issue in required_result.issues)

    identity = field("color", text_value("rojo"))
    rejected = resolve_field(
        proposal(variant_fields=(identity,)), generic_definition(),
        source_scope=FieldScope.VARIANT,
        source_variant_id="va_1",
        source_field_key="color",
        action="ignore",
    )
    assert rejected.proposal.styles[0].variants[0].fields == (identity,)
    assert any(issue.code == "ignore_not_allowed" for issue in rejected.issues)
