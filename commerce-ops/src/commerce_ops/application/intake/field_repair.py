"""Proposal 字段作用域整理（纯函数、无持久化副作用）。

该模块只处理审核稿边界上的确定性整理：保留未知或冲突事实、把唯一可确定
的字段移到合法容器，并在通用类型中把受控 color/size 字段归并到唯一维度。
它不解析 review_name、普通颜色文本、测量范围或其它自然语言来生成身份。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Final

from core.product_types import FieldType, ProductTypeDefinition, DimensionUsage
from core.v2.enums import FieldScope, FieldState
from core.v2.fields import FormalText
from core.v2.values import (
    DecimalValue,
    DurationValue,
    EnumValue,
    IdentifierValue,
    MeasurementValue,
    MultiEnumValue,
    RangeValue,
    structured_value_from_dict,
)

from commerce_ops.application.intake.contracts import (
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    ProposalDimension,
    ProposalDraft,
    ProposalField,
)

from .generic_adapter import GENERIC_FACT_ALIASES, is_generic_product_type

__all__ = [
    "FieldRepairIssue",
    "FieldRepairRecord",
    "RepairResult",
    "repair_proposal",
    "resolve_field",
]

_SYSTEM_NORMALIZATION: Final[str] = "system_normalization"
_SYSTEM_SOURCE_ID: Final[str] = "field_repair"
_DIMENSION_KEYS: Final[frozenset[str]] = frozenset({"color", "size"})
_ACTIONS: Final[frozenset[str]] = frozenset({"map", "note", "ignore", "defer"})
_DEFER_PROTECTED_KEYS: Final[frozenset[str]] = frozenset({
    "categoria", "category", "estructura", "structure", "hechos_inmutables",
    "immutable_facts", "color", "size", "embalaje_accesorios",
})
_PROTECTED_FACT_TOKENS: Final[frozenset[str]] = frozenset({
    "amount", "bundle", "bundles", "count", "kit", "kits", "item", "items",
    "pack", "packs", "package", "packaging", "piece", "pieces", "qty",
    "quantity", "set", "sets", "unit", "units", "unidad", "unidades",
    "cantidad", "conjunto", "piezas", "tamano", "size",
})
_DEFER_DIAGNOSTIC_CODES: Final[frozenset[str]] = frozenset({
    "unknown_field", "field_conflict",
})


@dataclass(frozen=True, slots=True)
class FieldRepairRecord:
    """一条可审计的字段处置记录；保留完整原始 ``ProposalField``。"""

    original_field: ProposalField
    source_scope: FieldScope
    source_style_id: str | None
    source_variant_id: str | None
    action: str
    target_scope: FieldScope | None = None
    target_style_id: str | None = None
    target_variant_id: str | None = None
    target_field_key: str | None = None

    @property
    def field(self) -> ProposalField:
        """兼容调用方使用的原始字段别名。"""
        return self.original_field

    @property
    def target_owner_id(self) -> str | None:
        if self.target_scope is FieldScope.STYLE:
            return self.target_style_id
        if self.target_scope is FieldScope.VARIANT:
            return self.target_variant_id
        return None

    @property
    def target_key(self) -> str | None:
        return self.target_field_key


@dataclass(frozen=True, slots=True)
class FieldRepairIssue:
    """可定位、稳定的整理问题；问题不会导致原字段被静默删除。"""

    code: str
    field_key: str
    source_scope: FieldScope
    source_style_id: str | None
    source_variant_id: str | None
    message_zh: str
    target_scope: FieldScope | None = None
    target_style_id: str | None = None
    target_variant_id: str | None = None
    target_field_key: str | None = None


@dataclass(frozen=True, slots=True)
class RepairResult:
    """字段整理结果；Proposal、记录和问题均为不可变值。"""

    proposal: ProposalDraft
    records: tuple[FieldRepairRecord, ...]
    issues: tuple[FieldRepairIssue, ...]


@dataclass(frozen=True, slots=True)
class _Location:
    scope: FieldScope
    style_id: str | None
    variant_id: str | None
    field: ProposalField


@dataclass(slots=True)
class _MutableVariant:
    source: DraftVariant
    fields: list[ProposalField]


@dataclass(slots=True)
class _MutableStyle:
    source: DraftStyle
    fields: list[ProposalField]
    variants: list[_MutableVariant]


class _WorkingProposal:
    """只在本次纯函数调用内使用的可变副本。"""

    def __init__(self, proposal: ProposalDraft) -> None:
        self.product_fields = list(proposal.product_fields)
        self.styles = [
            _MutableStyle(
                source=style,
                fields=list(style.fields),
                variants=[_MutableVariant(variant, list(variant.fields))
                          for variant in style.variants],
            )
            for style in proposal.styles
        ]

    def locations(self) -> Iterable[_Location]:
        for field in self.product_fields:
            yield _Location(FieldScope.PRODUCT, None, None, field)
        for style in self.styles:
            for field in style.fields:
                yield _Location(FieldScope.STYLE, style.source.style_id,
                                None, field)
            for variant in style.variants:
                for field in variant.fields:
                    yield _Location(FieldScope.VARIANT, style.source.style_id,
                                    variant.source.variant_id, field)

    def fields_for(self, location: _Location) -> list[ProposalField]:
        if location.scope is FieldScope.PRODUCT:
            return self.product_fields
        for style in self.styles:
            if style.source.style_id != location.style_id:
                continue
            if location.scope is FieldScope.STYLE:
                return style.fields
            for variant in style.variants:
                if variant.source.variant_id == location.variant_id:
                    return variant.fields
        return []

    def container_exists(self, location: _Location) -> bool:
        """Return whether a target scope/owner exists, including empty containers."""
        if location.scope is FieldScope.PRODUCT:
            return True
        for style in self.styles:
            if style.source.style_id != location.style_id:
                continue
            if location.scope is FieldScope.STYLE:
                return True
            return any(
                variant.source.variant_id == location.variant_id
                for variant in style.variants
            )
        return False

    def variant(self, style_id: str, variant_id: str) -> _MutableVariant | None:
        for style in self.styles:
            if style.source.style_id != style_id:
                continue
            for variant in style.variants:
                if variant.source.variant_id == variant_id:
                    return variant
        return None

    def to_proposal(self, original: ProposalDraft) -> ProposalDraft:
        return replace(
            original,
            product_fields=tuple(self.product_fields),
            styles=tuple(
                replace(
                    style.source,
                    fields=tuple(style.fields),
                    variants=tuple(
                        replace(variant.source, fields=tuple(variant.fields))
                        for variant in style.variants
                    ),
                )
                for style in self.styles
            ),
        )


def _issue(
    issues: list[FieldRepairIssue],
    location: _Location,
    code: str,
    message_zh: str,
    *,
    target_scope: FieldScope | None = None,
    target_style_id: str | None = None,
    target_variant_id: str | None = None,
    target_field_key: str | None = None,
) -> None:
    issues.append(FieldRepairIssue(
        code=code,
        field_key=location.field.field_key,
        source_scope=location.scope,
        source_style_id=location.style_id,
        source_variant_id=location.variant_id,
        message_zh=message_zh,
        target_scope=target_scope,
        target_style_id=target_style_id,
        target_variant_id=target_variant_id,
        target_field_key=target_field_key,
    ))


def _record(
    records: list[FieldRepairRecord],
    location: _Location,
    action: str,
    *,
    target_scope: FieldScope | None = None,
    target_style_id: str | None = None,
    target_variant_id: str | None = None,
    target_field_key: str | None = None,
) -> None:
    records.append(FieldRepairRecord(
        original_field=location.field,
        source_scope=location.scope,
        source_style_id=location.style_id,
        source_variant_id=location.variant_id,
        action=action,
        target_scope=target_scope,
        target_style_id=target_style_id,
        target_variant_id=target_variant_id,
        target_field_key=target_field_key,
    ))


def _find_location(
    working: _WorkingProposal,
    *,
    scope: FieldScope,
    style_id: str | None,
    variant_id: str | None,
    field_key: str,
) -> _Location | None:
    for location in working.locations():
        if (
            location.scope is scope
            and location.style_id == style_id
            and location.variant_id == variant_id
            and location.field.field_key == field_key
        ):
            return location
    return None


def _remove(working: _WorkingProposal, location: _Location) -> None:
    fields = working.fields_for(location)
    for index, field in enumerate(fields):
        if field is location.field or field == location.field:
            fields.pop(index)
            return


def _append(working: _WorkingProposal, location: _Location, field: ProposalField) -> None:
    working.fields_for(location).append(field)


def _replace_at(working: _WorkingProposal, location: _Location, field: ProposalField) -> None:
    fields = working.fields_for(location)
    for index, item in enumerate(fields):
        if item is location.field or item == location.field:
            fields[index] = field
            return


def _scope_allowed(definition: ProductTypeDefinition, key: str,
                   scope: FieldScope) -> bool:
    field = next((item for item in definition.fields if item.field_key == key), None)
    return field is not None and any(
        policy.scope is scope for policy in field.scope_policies)


def _field_map(definition: ProductTypeDefinition) -> dict[str, object]:
    return {field.field_key: field for field in definition.fields}


def _ensure_definition_matches(
    proposal: ProposalDraft, definition: ProductTypeDefinition,
) -> None:
    if (proposal.product_type_key != definition.product_type_key
            or proposal.adapter_version != definition.adapter_version):
        raise ValueError("proposal and definition identity must match exactly")


def _dimension_usage(
    definition: ProductTypeDefinition, key: str,
) -> DimensionUsage | None:
    if key == "color":
        return definition.dimension_policy.color
    if key == "size":
        return definition.dimension_policy.size
    return None


def _canonical_key(
    definition: ProductTypeDefinition, key: str, *, generic: bool,
) -> str:
    if not generic:
        return key
    # 0.1/0.2 preserve their original alias contract for exact replay.
    if definition.adapter_version in {"0.1.0", "0.2.0"} and key == "material":
        return "material_visual"
    aliases = dict(GENERIC_FACT_ALIASES)
    canonical = aliases.get(key, key)
    return canonical if canonical in _field_map(definition) else key


def _json_object(field: ProposalField) -> Mapping[str, object] | None:
    try:
        value = json.loads(field.value_json)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, Mapping) else None


def _controlled_from_field(field: ProposalField) -> ControlledValue | None:
    raw = _json_object(field)
    if raw is None:
        return None
    node: object = raw
    if set(raw) == {"state", "value"} and raw.get("state") == FieldState.VALUE.value:
        node = raw.get("value")
    if not isinstance(node, Mapping) or set(node) != {"code", "label_es"}:
        return None
    try:
        return ControlledValue(code=node["code"], label_es=node["label_es"])
    except Exception:  # noqa: BLE001 - invalid candidate becomes a visible issue
        return None


def _typed_value(
    field: ProposalField,
    field_definition: object,
    *,
    scope: FieldScope | None = None,
) -> tuple[bool, object | None]:
    """使用公开 core 值对象解析，并校验 Definition 约束与目标 scope。"""
    raw = _json_object(field)
    if raw is None or "state" not in raw:
        return False, None
    try:
        state = FieldState(raw["state"])
    except (TypeError, ValueError):
        return False, None
    if state is not FieldState.VALUE:
        if set(raw) != {"state", "value"} or raw.get("value") is not None:
            return False, None
        if scope is not None:
            policy = next((item for item in field_definition.scope_policies
                           if item.scope is scope), None)
            if policy is None or state not in policy.allowed_states:
                return False, None
        return True, None
    if set(raw) != {"state", "value"}:
        return False, None
    node = raw.get("value")
    field_type = field_definition.field_type
    try:
        if field_type is FieldType.TEXT:
            if not isinstance(node, Mapping) or set(node) != {"locale", "value"}:
                return False, None
            if node.get("locale") != "es-CL":
                return False, None
            parsed = FormalText(node.get("value"))
            if len(parsed.value) > field_definition.constraints.max_length:
                return False, None
        elif field_type is FieldType.INTEGER:
            if type(node) is not int:
                return False, None
            parsed = node
            bounds = field_definition.constraints
            if bounds.minimum is not None and parsed < bounds.minimum:
                return False, None
            if bounds.maximum is not None and parsed > bounds.maximum:
                return False, None
        elif field_type is FieldType.BOOLEAN:
            if type(node) is not bool:
                return False, None
            parsed = node
        else:
            if not isinstance(node, Mapping):
                return False, None
            parsed = structured_value_from_dict(dict(node))
            expected = {
                FieldType.DECIMAL: DecimalValue,
                FieldType.ENUM: EnumValue,
                FieldType.MULTI_ENUM: MultiEnumValue,
                FieldType.MEASUREMENT: MeasurementValue,
                FieldType.RANGE: RangeValue,
                FieldType.DURATION: DurationValue,
                FieldType.IDENTIFIER: IdentifierValue,
            }[field_type]
            if type(parsed) is not expected:
                return False, None
            if field_type is FieldType.DECIMAL:
                bounds = field_definition.constraints
                if bounds.minimum is not None and parsed.value < bounds.minimum.value:
                    return False, None
                if bounds.maximum is not None and parsed.value > bounds.maximum.value:
                    return False, None
            elif field_type is FieldType.ENUM:
                option = next((item for item in field_definition.constraints.options
                               if item.code == parsed.code), None)
                if option is None or parsed.label_es.value != option.label_es.value:
                    return False, None
            elif field_type is FieldType.MULTI_ENUM:
                by_code = {item.code: item for item in field_definition.constraints.options}
                for item in parsed.items:
                    option = by_code.get(item.code)
                    if option is None or item.label_es.value != option.label_es.value:
                        return False, None
            elif field_type in (FieldType.MEASUREMENT, FieldType.RANGE,
                                FieldType.DURATION):
                if parsed.unit_code != field_definition.constraints.unit_code:
                    return False, None
            elif field_type is FieldType.IDENTIFIER:
                allowed = field_definition.constraints.allowed_schemes
                if parsed.scheme is not None and allowed \
                        and parsed.scheme not in allowed:
                    return False, None
        if scope is not None:
            policy = next((item for item in field_definition.scope_policies
                           if item.scope is scope), None)
            if policy is None:
                return False, None
        return True, parsed
    except Exception:  # noqa: BLE001 - all invalid values stay in the Proposal
        return False, None


def _merge_evidence(first: Iterable[EvidenceItem], second: Iterable[EvidenceItem]) -> tuple[EvidenceItem, ...]:
    result: list[EvidenceItem] = []
    for item in (*tuple(first), *tuple(second)):
        if item not in result:
            result.append(item)
    return tuple(result)


def _merge_warnings(first: Iterable[str], second: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    for item in (*tuple(first), *tuple(second)):
        if item not in result:
            result.append(item)
    return tuple(result)


def _merge_fields(target: ProposalField, source: ProposalField) -> ProposalField:
    return replace(
        target,
        evidence=_merge_evidence(target.evidence, source.evidence),
        warning_codes=_merge_warnings(target.warning_codes, source.warning_codes),
    )


def _normalization_evidence(field_key: str) -> EvidenceItem:
    return EvidenceItem(
        evidence_type=_SYSTEM_NORMALIZATION,
        source_id=_SYSTEM_SOURCE_ID,
        summary_zh=f"字段 {field_key} 已整理为受控身份维度",
    )


def _dimension_with_source(
    field: ProposalField,
    controlled: ControlledValue,
    existing: ProposalDimension | None,
) -> ProposalDimension:
    system_evidence = _normalization_evidence(field.field_key)
    evidence = _merge_evidence(
        () if existing is None else existing.evidence,
        (*field.evidence, system_evidence),
    )
    warnings = _merge_warnings(
        () if existing is None else existing.warning_codes,
        (*field.warning_codes, _SYSTEM_NORMALIZATION),
    )
    if existing is None:
        return ProposalDimension(
            current=controlled,
            original_ai_value=controlled,
            confidence=field.confidence,
            evidence=evidence,
            warning_codes=warnings,
            manually_edited=False,
        )
    return ProposalDimension(
        current=existing.current,
        original_ai_value=existing.original_ai_value,
        confidence=existing.confidence,
        evidence=evidence,
        warning_codes=warnings,
        manually_edited=existing.manually_edited,
    )


def _dimension_normalize(
    working: _WorkingProposal,
    location: _Location,
    field: ProposalField,
    controlled: ControlledValue,
    records: list[FieldRepairRecord],
    issues: list[FieldRepairIssue],
) -> bool:
    if location.scope is not FieldScope.VARIANT or location.variant_id is None \
            or location.style_id is None:
        return False
    variant = working.variant(location.style_id, location.variant_id)
    if variant is None:
        return False
    dimension_name = field.field_key
    current = variant.source.color_dimension if dimension_name == "color" \
        else variant.source.size_dimension
    if field.manually_edited:
        _issue(issues, location, "dimension_manual_edit",
               "人工编辑字段不能自动替换身份维度")
        return True
    if current is not None and current.current is None:
        _issue(issues, location, "dimension_manual_edit",
               "已有维度对象不能被自动替换")
        return True
    if current is not None and current.current != controlled:
        _issue(issues, location, "dimension_conflict",
               "字段受控值与已有身份维度冲突")
        return True
    merged = _dimension_with_source(field, controlled, current)
    if dimension_name == "color":
        variant.source = replace(variant.source, color_dimension=merged)
    else:
        variant.source = replace(variant.source, size_dimension=merged)
    _remove(working, location)
    _record(
        records, location, "normalize_dimension",
        target_scope=FieldScope.VARIANT,
        target_style_id=location.style_id,
        target_variant_id=location.variant_id,
        target_field_key=dimension_name,
    )
    return True


def _target_locations(
    working: _WorkingProposal,
    source: _Location,
    definition: ProductTypeDefinition,
    key: str,
) -> list[_Location]:
    field_definition = _field_map(definition).get(key)
    if field_definition is None:
        return []
    locations: list[_Location] = []
    scopes = {policy.scope for policy in field_definition.scope_policies}
    if FieldScope.PRODUCT in scopes:
        locations.append(_Location(FieldScope.PRODUCT, None, None, ProposalField(
            field_key=key,
            value_json=source.field.value_json,
            original_ai_value_json=source.field.original_ai_value_json,
            label_zh=source.field.label_zh,
            explanation_zh=source.field.explanation_zh,
            confidence=source.field.confidence,
            evidence=source.field.evidence,
            warning_codes=source.field.warning_codes,
            manually_edited=source.field.manually_edited,
        )))
    if FieldScope.STYLE in scopes:
        locations.extend(
            _Location(FieldScope.STYLE, style.source.style_id, None, source.field)
            for style in working.styles
        )
    if FieldScope.VARIANT in scopes:
        locations.extend(
            _Location(FieldScope.VARIANT, style.source.style_id,
                      variant.source.variant_id, source.field)
            for style in working.styles for variant in style.variants
        )
    return [location for location in locations if not (
        location.scope is source.scope
        and location.style_id == source.style_id
        and location.variant_id == source.variant_id
    )]


def _move_or_merge(
    working: _WorkingProposal,
    source: _Location,
    *,
    target_scope: FieldScope,
    target_style_id: str | None,
    target_variant_id: str | None,
    target_key: str,
    action: str,
    records: list[FieldRepairRecord],
    issues: list[FieldRepairIssue],
) -> None:
    target_container = _Location(
        target_scope, target_style_id, target_variant_id, source.field)
    if not working.container_exists(target_container):
        _issue(issues, source, "target_not_found", "整理目标容器不存在",
               target_scope=target_scope, target_style_id=target_style_id,
               target_variant_id=target_variant_id, target_field_key=target_key)
        return
    if (target_scope is source.scope
            and target_style_id == source.style_id
            and target_variant_id == source.variant_id
            and target_key == source.field.field_key):
        return
    fields = working.fields_for(target_container)
    existing = next((field for field in fields if field.field_key == target_key), None)
    if existing is not None:
        if existing.value_json != source.field.value_json:
            _issue(issues, source, "field_conflict", "目标字段已有不同值，保留双方事实",
                   target_scope=target_scope, target_style_id=target_style_id,
                   target_variant_id=target_variant_id, target_field_key=target_key)
            return
        existing_location = _Location(target_scope, target_style_id,
                                       target_variant_id, existing)
        _replace_at(working, existing_location, _merge_fields(existing, source.field))
        if not (target_scope is source.scope
                and target_style_id == source.style_id
                and target_variant_id == source.variant_id
                and target_key == source.field.field_key):
            _remove(working, source)
        _record(records, source, "merge", target_scope=target_scope,
                target_style_id=target_style_id,
                target_variant_id=target_variant_id,
                target_field_key=target_key)
        return
    renamed = replace(source.field, field_key=target_key)
    _remove(working, source)
    _append(working, target_container, renamed)
    _record(records, source, action, target_scope=target_scope,
            target_style_id=target_style_id, target_variant_id=target_variant_id,
            target_field_key=target_key)


def _repair_one(
    working: _WorkingProposal,
    location: _Location,
    definition: ProductTypeDefinition,
    *,
    generic: bool,
    records: list[FieldRepairRecord],
    issues: list[FieldRepairIssue],
) -> None:
    current = _find_location(
        working, scope=location.scope, style_id=location.style_id,
        variant_id=location.variant_id, field_key=location.field.field_key)
    if current is None:
        return
    field_map = _field_map(definition)
    target_key = _canonical_key(definition, current.field.field_key, generic=generic)

    # Generic color/size fields are identity candidates even when the legacy
    # Definition did not declare that key at the Variant scope (and ``size``
    # has no generic TEXT field at all).  Only an explicit controlled value is
    # eligible; ordinary text remains an ordinary fact or unknown field.
    usage = _dimension_usage(definition, target_key)
    if (generic and current.scope is FieldScope.VARIANT
            and target_key in _DIMENSION_KEYS):
        controlled = _controlled_from_field(current.field)
        if controlled is not None:
            if usage is DimensionUsage.NOT_USED:
                _issue(issues, current, "dimension_not_used",
                       "当前 Product Type 不使用该身份维度")
                return
            if _dimension_normalize(working, current, current.field, controlled,
                                    records, issues):
                return

    field_definition = field_map.get(target_key)
    if field_definition is None:
        _issue(issues, current, "unknown_field", "字段未在当前 Product Type 定义中注册")
        return

    valid, _ = _typed_value(current.field, field_definition, scope=None)
    if not valid:
        _issue(issues, current, "invalid_value", "字段值与 Definition 类型不兼容")
        return

    if _scope_allowed(definition, target_key, current.scope):
        if not _typed_value(current.field, field_definition,
                            scope=current.scope)[0]:
            _issue(issues, current, "invalid_state",
                   "字段状态未被当前作用域允许")
            return
        if target_key != current.field.field_key:
            _move_or_merge(
                working, current, target_scope=current.scope,
                target_style_id=current.style_id,
                target_variant_id=current.variant_id,
                target_key=target_key, action="map",
                records=records, issues=issues)
        return

    # Automatic scope repair is deliberately conservative for non-TEXT
    # fields.  The explicit API may grow a complete typed-map path later;
    # silently relocating an unverified structured value is unsafe.
    if field_definition.field_type is not FieldType.TEXT:
        _issue(issues, current, "scope_requires_review",
               "非文本字段的作用域整理需要人工审核",
               target_field_key=target_key)
        return

    candidates = _target_locations(working, current, definition, target_key)
    if len(candidates) != 1:
        code = "scope_ambiguous" if len(candidates) > 1 else "scope_not_allowed"
        message = "存在多个合法目标容器，需人工选择" if len(candidates) > 1 \
            else "没有唯一合法目标容器，保留原字段"
        _issue(issues, current, code, message, target_field_key=target_key)
        return
    target = candidates[0]
    if not _typed_value(current.field, field_definition,
                        scope=target.scope)[0]:
        _issue(issues, current, "invalid_state",
               "字段状态未被目标作用域允许",
               target_scope=target.scope, target_style_id=target.style_id,
               target_variant_id=target.variant_id,
               target_field_key=target_key)
        return
    _move_or_merge(
        working, current, target_scope=target.scope,
        target_style_id=target.style_id, target_variant_id=target.variant_id,
        target_key=target_key, action="map", records=records, issues=issues)


def repair_proposal(
    proposal: ProposalDraft,
    definition: ProductTypeDefinition,
) -> RepairResult:
    """确定性整理 Proposal；无可唯一确定的动作就保留原字段并报告 issue。"""
    if type(proposal) is not ProposalDraft:
        raise TypeError("proposal must be a ProposalDraft")
    if type(definition) is not ProductTypeDefinition:
        raise TypeError("definition must be a ProductTypeDefinition")
    _ensure_definition_matches(proposal, definition)
    working = _WorkingProposal(proposal)
    records: list[FieldRepairRecord] = []
    issues: list[FieldRepairIssue] = []
    generic = is_generic_product_type(definition)
    for location in tuple(working.locations()):
        _repair_one(working, location, definition, generic=generic,
                    records=records, issues=issues)
    return RepairResult(working.to_proposal(proposal), tuple(records), tuple(issues))


def _source_for_explicit(
    working: _WorkingProposal,
    *,
    scope: FieldScope,
    style_id: str | None,
    variant_id: str | None,
    field_key: str,
) -> _Location | None:
    matches = [location for location in working.locations()
               if location.scope is scope
               and (style_id is None and scope is FieldScope.VARIANT
                    or location.style_id == style_id)
               and location.variant_id == variant_id
               and location.field.field_key == field_key]
    return matches[0] if len(matches) == 1 else None


def _style_ids_for_variant(
    working: _WorkingProposal, variant_id: str,
) -> tuple[str, ...]:
    return tuple(
        style.source.style_id
        for style in working.styles
        if any(variant.source.variant_id == variant_id
               for variant in style.variants)
    )


def _defer_allowed(
    proposal: ProposalDraft,
    definition: ProductTypeDefinition,
    source: _Location,
    *,
    generic: bool,
) -> bool:
    """Only diagnosed optional supplemental facts may be deferred."""
    if not generic:
        return False
    key = _canonical_key(definition, source.field.field_key, generic=generic)
    if _is_protected_critical_fact(key, source.field.field_key):
        return False
    field_definition = _field_map(definition).get(key)
    if field_definition is not None and any(
        policy.required for policy in field_definition.scope_policies
    ):
        return False
    diagnosed = repair_proposal(proposal, definition)
    return any(
        issue.code in _DEFER_DIAGNOSTIC_CODES
        and
        issue.source_scope is source.scope
        and issue.source_style_id == source.style_id
        and issue.source_variant_id == source.variant_id
        and issue.field_key == source.field.field_key
        for issue in diagnosed.issues
    )


def _is_protected_critical_fact(*keys: str) -> bool:
    if any(key in _DEFER_PROTECTED_KEYS for key in keys):
        return True
    return any(
        frozenset(re.findall(r"[a-z0-9]+", key.lower())) & _PROTECTED_FACT_TOKENS
        for key in keys
    )


def resolve_field(
    proposal: ProposalDraft,
    definition: ProductTypeDefinition,
    *,
    source_scope: FieldScope,
    source_field_key: str,
    source_style_id: str | None = None,
    source_variant_id: str | None = None,
    action: str = "map",
    target_scope: FieldScope | None = None,
    target_style_id: str | None = None,
    target_variant_id: str | None = None,
    target_field_key: str | None = None,
) -> RepairResult:
    """执行一条显式 map/note/ignore 审核动作，失败时保留原 Proposal。"""
    if action not in _ACTIONS:
        raise ValueError("action must be map, note or ignore")
    if type(proposal) is not ProposalDraft:
        raise TypeError("proposal must be a ProposalDraft")
    if type(definition) is not ProductTypeDefinition:
        raise TypeError("definition must be a ProductTypeDefinition")
    _ensure_definition_matches(proposal, definition)
    working = _WorkingProposal(proposal)
    records: list[FieldRepairRecord] = []
    issues: list[FieldRepairIssue] = []
    source = _source_for_explicit(
        working, scope=source_scope, style_id=source_style_id,
        variant_id=source_variant_id, field_key=source_field_key)
    if source is None:
        placeholder = ProposalField(
            field_key=source_field_key,
            value_json=json.dumps({"state": "unset"}, separators=(",", ":")),
            original_ai_value_json=json.dumps({"state": "unset"}, separators=(",", ":")),
            label_zh="字段", explanation_zh="字段", confidence="low")
        _issue(issues, _Location(source_scope, source_style_id,
                                  source_variant_id, placeholder),
               "source_not_found", "找不到待处置字段")
        return RepairResult(proposal, (), tuple(issues))
    generic = is_generic_product_type(definition)
    canonical = _canonical_key(definition, source.field.field_key, generic=generic)
    field_map = _field_map(definition)

    if action == "defer":
        if not _defer_allowed(proposal, definition, source, generic=generic):
            _issue(issues, source, "defer_not_allowed",
                   "稍后补充仅适用于存在诊断问题的非必填附加事实")
        else:
            _remove(working, source)
            _record(records, source, "defer")
        return RepairResult(working.to_proposal(proposal), tuple(records), tuple(issues))

    if action == "ignore":
        if _is_protected_critical_fact(canonical, source.field.field_key):
            _issue(issues, source, "ignore_not_allowed",
                   "不能忽略件数、包装或其它关键商品事实")
        elif source.field.field_key in _DIMENSION_KEYS \
                and source.scope is FieldScope.VARIANT:
            _issue(issues, source, "ignore_not_allowed", "不能忽略可售身份维度字段")
        elif canonical in field_map:
            field_definition = field_map[canonical]
            if any(policy.required for policy in field_definition.scope_policies):
                _issue(issues, source, "ignore_not_allowed", "不能忽略必填字段")
            elif (_scope_allowed(definition, canonical, source.scope)
                  and _typed_value(source.field, field_definition,
                                   scope=source.scope)[0]):
                _issue(issues, source, "ignore_not_allowed", "不能忽略合法字段")
            else:
                _remove(working, source)
                _record(records, source, "ignore")
        else:
            _remove(working, source)
            _record(records, source, "ignore")
        return RepairResult(working.to_proposal(proposal), tuple(records), tuple(issues))

    if action == "note":
        source_definition = field_map.get(canonical)
        source_valid = False
        if source_definition is not None:
            source_valid = _typed_value(
                source.field, source_definition, scope=source.scope)[0]
        if (_is_protected_critical_fact(canonical, source.field.field_key)
                or source.field.field_key in _DIMENSION_KEYS
                and source.scope is FieldScope.VARIANT
                or source_definition is not None
                and any(policy.required for policy in source_definition.scope_policies)
                or source_definition is not None
                and source_valid
                and _scope_allowed(definition, canonical, source.scope)):
            _issue(issues, source, "note_not_allowed",
                   "note 只允许处置通用类型的未知或非法附加字段")
            return RepairResult(proposal, (), tuple(issues))
        # note is an audit disposition only.  It deliberately does not inject
        # a formal description and has no formal target location.
        _remove(working, source)
        _record(records, source, "note")
        return RepairResult(working.to_proposal(proposal), tuple(records), tuple(issues))

    if target_scope is None:
        target_scope = source.scope
    if target_style_id is None and target_scope is FieldScope.STYLE:
        target_style_id = source.style_id
    if target_scope is FieldScope.VARIANT:
        if target_variant_id is None:
            target_variant_id = source.variant_id
        if target_style_id is None:
            if (source.scope is FieldScope.VARIANT
                    and target_variant_id == source.variant_id):
                target_style_id = source.style_id
            elif target_variant_id is not None:
                style_ids = _style_ids_for_variant(working, target_variant_id)
                if len(style_ids) == 1:
                    target_style_id = style_ids[0]
                else:
                    code = "target_not_found" if not style_ids else "target_ambiguous"
                    message = "目标 Variant 不存在" if not style_ids else \
                        "目标 Variant 所属 Style 不唯一，需人工选择"
                    _issue(issues, source, code, message,
                           target_scope=target_scope,
                           target_variant_id=target_variant_id)
                    return RepairResult(proposal, (), tuple(issues))
    target_key = target_field_key or canonical
    target_key = _canonical_key(definition, target_key, generic=generic)
    # Mapping may only preserve the same registered semantic fact. Unknown
    # source keys cannot be repurposed as arbitrary TEXT facts.
    if canonical not in field_map or target_key != canonical:
        _issue(issues, source, "target_not_allowed", "映射目标必须与来源字段语义一致",
               target_scope=target_scope, target_style_id=target_style_id,
               target_variant_id=target_variant_id, target_field_key=target_key)
        return RepairResult(proposal, (), tuple(issues))
    target_definition = field_map.get(target_key)
    if target_definition is None or not _scope_allowed(definition, target_key, target_scope):
        _issue(issues, source, "target_not_allowed", "目标字段或作用域未注册",
               target_scope=target_scope, target_style_id=target_style_id,
               target_variant_id=target_variant_id, target_field_key=target_key)
        return RepairResult(proposal, (), tuple(issues))
    if target_definition.field_type is not FieldType.TEXT:
        _issue(issues, source, "unsupported_type",
               "显式字段整理暂不自动处理非文本类型",
               target_scope=target_scope, target_style_id=target_style_id,
               target_variant_id=target_variant_id, target_field_key=target_key)
        return RepairResult(proposal, (), tuple(issues))
    if not _typed_value(source.field, target_definition,
                        scope=target_scope)[0]:
        _issue(issues, source, "invalid_value", "字段值与目标字段类型不兼容",
               target_scope=target_scope, target_style_id=target_style_id,
               target_variant_id=target_variant_id, target_field_key=target_key)
        return RepairResult(proposal, (), tuple(issues))
    _move_or_merge(
        working, source, target_scope=target_scope,
        target_style_id=target_style_id, target_variant_id=target_variant_id,
        target_key=target_key, action=action, records=records, issues=issues)
    return RepairResult(working.to_proposal(proposal), tuple(records), tuple(issues))
