"""字段整理与 Review history 的纯投影/序列化接缝。

本模块不读写 Session，也不执行 CAS。它把 ``field_repair`` 的不可变结果投影
成审核 UI 可用的合法目标列表，并把完整原字段与处置位置编码为 ProposalDraft
上的 canonical history JSON。正式导出链不会消费该 history。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from core.product_types import ProductTypeDefinition
from core.v2.enums import FieldScope

from . import codec as _codec
from .contracts import ProposalDraft, ProposalField
from .field_repair import (
    FieldRepairIssue,
    FieldRepairRecord,
    RepairResult,
    _WorkingProposal,
    _canonical_key,
    _field_map,
    _target_locations,
    _typed_value,
    repair_proposal,
    resolve_field,
)
from .generic_adapter import (
    GENERIC_ADAPTER_VERSION,
    GENERIC_ADAPTER_VERSION_V2,
    GENERIC_LEGACY_ADAPTER_VERSION,
    is_generic_product_type,
)
from .contracts import PENDING_ADAPTER_VERSION, PENDING_PRODUCT_TYPE_KEY

__all__ = [
    "FieldRepairTarget",
    "RepairProjection",
    "append_repair_history",
    "append_upgrade_history",
    "normalize_review_proposal",
    "project_repair",
    "repair_history_json",
]


@dataclass(frozen=True, slots=True)
class FieldRepairTarget:
    """UI 可选的合法字段迁移目标。"""

    source_scope: FieldScope
    source_style_id: str | None
    source_variant_id: str | None
    source_field_key: str
    target_scope: FieldScope
    target_style_id: str | None
    target_variant_id: str | None
    target_field_key: str


@dataclass(frozen=True, slots=True)
class RepairProjection:
    """纯整理结果、issues、合法目标和待写 history。"""

    result: RepairResult
    targets: tuple[FieldRepairTarget, ...]
    history_json: str | None
    auto_change_count: int = 0
    upgrade_available: bool = False

    @property
    def proposal(self) -> ProposalDraft:
        return self.result.proposal

    @property
    def records(self) -> tuple[FieldRepairRecord, ...]:
        return self.result.records

    @property
    def issues(self) -> tuple[FieldRepairIssue, ...]:
        return self.result.issues


def _history_entries(history_json: str | None) -> list[dict[str, Any]]:
    if history_json is None:
        return []
    parsed = json.loads(history_json)
    if not isinstance(parsed, dict) or set(parsed) != {"entries"} \
            or not isinstance(parsed["entries"], list):
        raise ValueError("invalid field repair history")
    entries = parsed["entries"]
    if any(not isinstance(entry, dict) for entry in entries):
        raise ValueError("invalid field repair history entry")
    return [dict(entry) for entry in entries]


def _record_doc(
    record: FieldRepairRecord, *, kind: str, actor: str | None,
) -> dict[str, Any]:
    return {
        "original_field": _codec._field_doc(record.original_field),
        "source_scope": record.source_scope.value,
        "source_style_id": record.source_style_id,
        "source_variant_id": record.source_variant_id,
        "action": record.action,
        "target_scope": None if record.target_scope is None else record.target_scope.value,
        "target_style_id": record.target_style_id,
        "target_variant_id": record.target_variant_id,
        "target_field_key": record.target_field_key,
        "kind": kind,
        "actor": actor,
    }


def repair_history_json(
    existing: str | None,
    records: tuple[FieldRepairRecord, ...],
    *,
    kind: str,
    actor: str | None = None,
    upgrade: tuple[str, str] | None = None,
) -> str | None:
    """追加 history 并返回 canonical JSON；无新增记录时原样返回。"""
    if not records and upgrade is None:
        return existing
    if kind not in {"system", "manual"}:
        raise ValueError("history kind must be system or manual")
    if kind == "system" and actor is not None:
        raise ValueError("system history cannot carry an actor")
    if kind == "manual" and not actor:
        raise ValueError("manual history requires an actor")
    entries = _history_entries(existing)
    entries.extend(_record_doc(record, kind=kind, actor=actor) for record in records)
    if upgrade is not None:
        old_version, new_version = upgrade
        entries.append({
            "original_field": None,
            "source_scope": None,
            "source_style_id": None,
            "source_variant_id": None,
            "action": "generic_upgrade",
            "target_scope": None,
            "target_style_id": None,
            "target_variant_id": None,
            "target_field_key": None,
            "kind": kind,
            "actor": actor,
            "old_adapter_version": old_version,
            "new_adapter_version": new_version,
        })
    return _codec.canonical_object_text({"entries": entries})


def append_repair_history(
    proposal: ProposalDraft,
    records: tuple[FieldRepairRecord, ...],
    *,
    kind: str = "system",
    actor: str | None = None,
) -> ProposalDraft:
    """把新增记录追加到 Proposal；无 records 时返回原对象。"""
    history = repair_history_json(
        proposal.field_repair_history_json,
        records,
        kind=kind,
        actor=actor,
    )
    if history == proposal.field_repair_history_json:
        return proposal
    return replace(proposal, field_repair_history_json=history)


def append_upgrade_history(
    proposal: ProposalDraft,
    *,
    old_version: str,
    new_version: str,
    kind: str = "system",
    actor: str | None = None,
) -> ProposalDraft:
    """记录 generic 版本升级；升级本身即使无字段移动也算一次变化。"""
    history = repair_history_json(
        proposal.field_repair_history_json,
        (),
        kind=kind,
        actor=actor,
        upgrade=(old_version, new_version),
    )
    return replace(proposal, field_repair_history_json=history)


def _targets_for_result(
    proposal: ProposalDraft,
    definition: ProductTypeDefinition,
    issues: tuple[FieldRepairIssue, ...],
) -> tuple[FieldRepairTarget, ...]:
    working = _WorkingProposal(proposal)
    fields = _field_map(definition)
    output: list[FieldRepairTarget] = []
    seen: set[tuple[object, ...]] = set()
    for issue in issues:
        source = next(
            (location for location in working.locations()
             if location.scope is issue.source_scope
             and location.style_id == issue.source_style_id
             and location.variant_id == issue.source_variant_id
             and location.field.field_key == issue.field_key),
            None,
        )
        if source is None:
            continue
        generic = is_generic_product_type(definition)
        # Map only to the same registered semantic field. Unknown keys are not
        # free-text hints that can be redirected to an arbitrary TEXT fact.
        source_key = _canonical_key(
            definition, source.field.field_key, generic=generic)
        candidate_keys = [source_key] if source_key in fields else []
        for key in candidate_keys:
            field_definition = fields.get(key)
            if field_definition is None:
                continue
            scopes = tuple(policy.scope for policy in field_definition.scope_policies)
            for target_scope in scopes:
                owners: tuple[tuple[str | None, str | None], ...]
                if target_scope is FieldScope.PRODUCT:
                    owners = ((None, None),)
                elif target_scope is FieldScope.STYLE:
                    if source.scope is FieldScope.PRODUCT:
                        owners = tuple((style.source.style_id, None) for style in working.styles)
                    else:
                        owners = ((source.style_id, None),)
                else:
                    if source.scope is FieldScope.PRODUCT:
                        owners = tuple(
                            (style.source.style_id, variant.source.variant_id)
                            for style in working.styles for variant in style.variants
                        )
                    elif source.scope is FieldScope.STYLE:
                        owners = tuple(
                            (source.style_id, variant.source.variant_id)
                            for style in working.styles
                            if style.source.style_id == source.style_id
                            for variant in style.variants
                        )
                    else:
                        owners = ((source.style_id, source.variant_id),)
                for style_id, variant_id in owners:
                    dry_run = resolve_field(
                        proposal, definition,
                        source_scope=source.scope,
                        source_style_id=source.style_id,
                        source_variant_id=source.variant_id,
                        source_field_key=source.field.field_key,
                        action="map",
                        target_scope=target_scope,
                        target_style_id=style_id,
                        target_variant_id=variant_id,
                        target_field_key=key,
                    )
                    if dry_run.issues or not dry_run.records:
                        continue
                    item = FieldRepairTarget(
                        source_scope=source.scope,
                        source_style_id=source.style_id,
                        source_variant_id=source.variant_id,
                        source_field_key=source.field.field_key,
                        target_scope=target_scope,
                        target_style_id=style_id,
                        target_variant_id=variant_id,
                        target_field_key=key,
                    )
                    marker = (
                        item.source_scope, item.source_style_id, item.source_variant_id,
                        item.source_field_key, item.target_scope, item.target_style_id,
                        item.target_variant_id, item.target_field_key,
                    )
                    if marker not in seen:
                        seen.add(marker)
                        output.append(item)
    return tuple(output)


def project_repair(
    proposal: ProposalDraft,
    definition: ProductTypeDefinition,
) -> RepairProjection:
    """纯投影：整理结果、issues、合法 mapping targets 与待追加 history。"""
    result = repair_proposal(proposal, definition)
    upgrade_available = (
        is_generic_product_type(definition)
        and definition.adapter_version in {
            GENERIC_LEGACY_ADAPTER_VERSION, GENERIC_ADAPTER_VERSION_V2,
        }
    )
    return RepairProjection(
        result=result,
        targets=_targets_for_result(proposal, definition, result.issues),
        # Projection is read-only: this is the history already on the draft,
        # never a preview of records that a later action may execute.
        history_json=proposal.field_repair_history_json,
        auto_change_count=len(result.records) + (1 if upgrade_available else 0),
        upgrade_available=upgrade_available,
    )


def normalize_review_proposal(
    draft: ProposalDraft,
    product_types: object,
) -> RepairResult:
    """按 Registry 精确 Definition 执行一次 system repair。

    旧 generic 0.1.0/0.2.0 只有在显式调用本函数时升级到已注册的 0.3.0；正式类型
    与其它版本保持原身份。升级记录先于字段整理记录进入 history。
    """
    if not isinstance(draft, ProposalDraft):
        raise TypeError("draft must be a ProposalDraft")
    getter = getattr(product_types, "get", None)
    if not callable(getter):
        raise TypeError("product_types must provide exact get")
    definition = getter(draft.product_type_key, draft.adapter_version)
    if (definition is None and draft.product_type_key == PENDING_PRODUCT_TYPE_KEY
            and draft.adapter_version == PENDING_ADAPTER_VERSION):
        # ``pending`` is the pre-classification token; the Registry still
        # supplies the exact current generic Definition for deterministic repair.
        definition = getter(draft.product_type_key, GENERIC_ADAPTER_VERSION)
    if definition is None:
        raise ValueError("proposal definition is not registered")
    upgrade = is_generic_product_type(definition) and draft.adapter_version in {
        GENERIC_LEGACY_ADAPTER_VERSION, GENERIC_ADAPTER_VERSION_V2,
        PENDING_ADAPTER_VERSION,
    }
    if upgrade:
        target_definition = getter(draft.product_type_key, GENERIC_ADAPTER_VERSION)
        if target_definition is None:
            raise ValueError("generic target definition is not registered")
        source_result = (
            repair_proposal(
                replace(draft, adapter_version=GENERIC_ADAPTER_VERSION),
                target_definition,
            )
            if draft.adapter_version == PENDING_ADAPTER_VERSION
            else repair_proposal(draft, definition)
        )
        ambiguous_material_conflict = any(
            issue.code == "field_conflict"
            and issue.field_key in {"material", "material_visual"}
            for issue in source_result.issues
        )
        if ambiguous_material_conflict:
            # Keep the draft on its historical contract until the user resolves
            # a collision whose old alias semantics differ from 0.3.0.
            normalized = append_repair_history(
                source_result.proposal, source_result.records)
            return RepairResult(normalized, source_result.records,
                                source_result.issues)
        draft_for_repair = replace(
            source_result.proposal, adapter_version=GENERIC_ADAPTER_VERSION)
        current_result = repair_proposal(draft_for_repair, target_definition)
        result = RepairResult(
            current_result.proposal,
            (*source_result.records, *current_result.records),
            (*source_result.issues, *current_result.issues),
        )
        repair_codes = {
            "unknown_field", "invalid_value", "invalid_state", "field_conflict",
            "scope_requires_review", "scope_ambiguous", "scope_not_allowed",
            "dimension_manual_edit", "dimension_conflict", "dimension_not_used",
            "target_not_found", "target_ambiguous",
        }
        unresolved_codes = {issue.code for issue in result.issues}
        retained_errors = tuple(
            error for error in draft.errors
            if error not in repair_codes or error in unresolved_codes
        )
        if retained_errors != result.proposal.errors:
            result = RepairResult(
                replace(result.proposal, errors=retained_errors),
                result.records,
                result.issues,
            )
        upgraded = append_upgrade_history(
            result.proposal,
            old_version=draft.adapter_version,
            new_version=GENERIC_ADAPTER_VERSION,
        )
        normalized = append_repair_history(upgraded, result.records)
        return RepairResult(normalized, result.records, result.issues)
    result = repair_proposal(draft, definition)
    normalized = append_repair_history(result.proposal, result.records)
    return RepairResult(normalized, result.records, result.issues)
