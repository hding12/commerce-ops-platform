"""人工商品入库接管与失败 AI raw 恢复的纯 Application 辅助。

本模块只构造不可变 Proposal/审计值，不访问模型、文件或数据库。Product Type
Registry/生成 Resolver 由组合层注入，恢复的 raw 先经过与 AI 成功路径相同的
解析、敏感字段过滤、归一化和严格映射。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from commerce_ops.application.ai.validation import (
    filter_forbidden_decision_fields,
    parse_single_json_object,
    strip_sensitive_fields,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError
from core.product_types import ProductTypeDefinition
from core.v2.enums import FieldScope

from .codec import canonical_object_text
from .contracts import (
    AiRunAudit,
    AiRunAuditStatus,
    Confidence,
    DraftStyle,
    DraftVariant,
    IntakeSession,
    PENDING_PRODUCT_TYPE_KEY,
    PENDING_ADAPTER_VERSION,
    ProposalDraft,
    ProposalField,
    ProductTypeMatchStatus,
)
from .normalization import normalize_intake_output
from .workflow_ai import INTAKE_PROPOSAL_SCHEMA, map_ai_proposal, resolve_vlm_product_type

_MANIFEST_TOP_KEYS = frozenset({
    "schema_version", "manifest_kind", "media", "exact_duplicates", "near_duplicates",
})
_MEDIA_ENTRY_KEYS = frozenset({
    "index", "media_id", "original_path", "staging_relative_path", "detected_mime",
    "width", "height", "raw_sha256", "normalized_sha256",
})
_OPAQUE_MEDIA_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _strict_json_object(raw: bytes) -> Mapping[str, Any]:
    """Decode a manifest with duplicate-key and non-finite-number rejection."""
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate manifest key")
            result[key] = value
        return result

    def constant(value: str) -> object:
        raise ValueError(value)

    parsed = json.loads(
        raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant,
    )
    if not isinstance(parsed, Mapping):
        raise ValueError("manifest must be an object")
    return parsed

MANUAL_PROFILE_SUMMARY = json.dumps(
    {
        "base_url": "manual",
        "capabilities": [],
        "model": "manual",
        "profile_key": "manual",
        "prompt_version": "manual",
        "provider_kind": "manual",
        "schema_version": "manual",
        "task_type": "intake_proposal",
    },
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=False,
)


def manual_audit(*, run_id: object, at: datetime) -> AiRunAudit:
    """构造明确无模型调用的人工来源审计。"""
    return AiRunAudit(
        run_id=run_id,
        profile_summary=MANUAL_PROFILE_SUMMARY,
        status=AiRunAuditStatus.MANUAL,
        started_at=at,
        finished_at=at,
    )


def _manifest_media_ids(session: IntakeSession) -> tuple[str, ...]:
    """只读取已持久的 strict manifest 元数据，不读取任何媒体字节。"""
    try:
        document = _strict_json_object(session.input_manifest_json)
        if set(document) != _MANIFEST_TOP_KEYS:
            raise ValueError("manifest keys")
        if document.get("manifest_kind") != "product_ingest.intake.v1":
            raise ValueError("manifest kind")
        if document.get("schema_version") != 1:
            raise ValueError("manifest version")
        for key in ("media", "exact_duplicates", "near_duplicates"):
            if not isinstance(document.get(key), list):
                raise ValueError("manifest list")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, RecursionError):
        raise InvalidStateError(
            "the intake manifest cannot be used for manual media recovery",
            details={"reason": "manual_manifest_unavailable"},
        ) from None
    media = document["media"]
    result: list[str] = []
    seen: set[str] = set()
    for item in media:
        valid = isinstance(item, Mapping) and set(item) == _MEDIA_ENTRY_KEYS
        if valid:
            index = item["index"]
            valid = isinstance(index, int) and not isinstance(index, bool) and index >= 0
        if valid:
            media_id = item["media_id"]
            valid = isinstance(media_id, str) and bool(_OPAQUE_MEDIA_ID.fullmatch(media_id))
        if valid:
            for key in ("original_path", "detected_mime", "staging_relative_path"):
                if not isinstance(item[key], str) or not item[key]:
                    valid = False
            rel = item["staging_relative_path"]
            if valid:
                parts = rel.split("/")
                valid = (
                    len(parts) == 2 and parts[0] == "media"
                    and parts[1] not in ("", ".", "..")
                    and "\\" not in parts[1]
                )
        if valid:
            for key in ("width", "height"):
                value = item[key]
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    valid = False
            for key in ("raw_sha256", "normalized_sha256"):
                if not isinstance(item[key], str) or not _SHA256.fullmatch(item[key]):
                    valid = False
        if not valid:
            raise InvalidStateError(
                "the intake manifest cannot be used for manual media recovery",
                details={"reason": "manual_manifest_unavailable"},
            )
        media_id = item["media_id"]
        if media_id in seen:
            raise InvalidStateError(
                "the intake manifest cannot be used for manual media recovery",
                details={"reason": "manual_manifest_unavailable"},
            )
        seen.add(media_id)
        result.append(media_id)
    return tuple(result)


def _definition(
    product_types: object,
    product_type_key: object,
    adapter_version: object,
) -> ProductTypeDefinition:
    try:
        resolved = product_types.require(product_type_key, adapter_version)  # type: ignore[attr-defined]
    except Exception:
        raise InvalidArgumentError(
            "the selected product type is not registered",
            details={"field": "product_type_key", "reason": "product_type_not_registered"},
        ) from None
    if type(resolved) is not ProductTypeDefinition:
        raise InvalidArgumentError(
            "the selected product type is not registered",
            details={"field": "product_type_key", "reason": "product_type_not_registered"},
        )
    return resolved


def _field_slot(field: object) -> ProposalField:
    """创建人工待填槽位；canonical UNSET 不是业务事实。"""
    value = canonical_object_text({"state": "unset", "value": None})
    return ProposalField(
        field_key=field.field_key,
        value_json=value,
        original_ai_value_json=value,
        label_zh=field.label_zh,
        explanation_zh=field.explanation_zh,
        confidence=Confidence.LOW,
        evidence=(),
        warning_codes=("manual_field_pending",),
        manually_edited=False,
    )


def _fields_for_scope(definition: ProductTypeDefinition, scope: FieldScope) -> tuple[ProposalField, ...]:
    from .generic_adapter import GENERIC_FACT_FIELD_KEYS, GENERIC_FACT_PRIMARY_FIELDS
    fields = tuple(field for field in definition.fields if any(policy.scope is scope for policy in field.scope_policies))
    by_key = {field.field_key: field for field in fields}
    if scope is FieldScope.PRODUCT and set(GENERIC_FACT_FIELD_KEYS) <= by_key.keys():
        # 兼容别名用于读取旧稿，不应在人工表单重复生成同一事实。
        fields = tuple(by_key[key] for key, *_ in GENERIC_FACT_PRIMARY_FIELDS)
    return tuple(_field_slot(field) for field in fields)


def _complete_field_slots(proposal: ProposalDraft, definition: ProductTypeDefinition) -> ProposalDraft:
    """使恢复草稿的缺失事实也可人工填写；已有建议原样保留。"""
    def complete(fields, scope):
        keys = {field.field_key for field in fields}
        if scope is FieldScope.PRODUCT:
            from .generic_adapter import GENERIC_FACT_ALIASES
            keys.update(canonical for alias, canonical in GENERIC_FACT_ALIASES if alias in keys)
        return tuple(fields) + tuple(field for field in _fields_for_scope(definition, scope) if field.field_key not in keys)
    return replace(proposal,
        product_fields=complete(proposal.product_fields, FieldScope.PRODUCT),
        styles=tuple(replace(style, fields=complete(style.fields, FieldScope.STYLE),
            variants=tuple(replace(variant, fields=complete(variant.fields, FieldScope.VARIANT))
                           for variant in style.variants)) for style in proposal.styles))


def build_manual_proposal(
    session: IntakeSession,
    *,
    manual_run_id: object,
    product_types: object,
    product_type_key: object,
    adapter_version: object,
    name_es: object,
    product_key_candidate: object,
    style_name: object,
    variant_name: object,
    at: datetime,
) -> tuple[ProposalDraft, AiRunAudit]:
    """从用户提供的真实名称和类型创建首个 Style/Variant。"""
    definition = _definition(product_types, product_type_key, adapter_version)
    style = DraftStyle(
        style_id="manual-style",
        name_es=style_name,
        fields=_fields_for_scope(definition, FieldScope.STYLE),
        variants=(
            DraftVariant(
                variant_id="manual-variant",
                review_name=variant_name,
                fields=_fields_for_scope(definition, FieldScope.VARIANT),
            ),
        ),
    )
    proposal = ProposalDraft(
        ai_run_id=manual_run_id,
        product_type_key=product_type_key,
        adapter_version=adapter_version,
        product_key_candidate=product_key_candidate,
        name_es=name_es,
        product_fields=_fields_for_scope(definition, FieldScope.PRODUCT),
        styles=(style,),
        unused_media_ids=_manifest_media_ids(session),
        product_type_match_status=ProductTypeMatchStatus.MANUAL,
        generated_at=at,
    )
    return proposal, manual_audit(run_id=manual_run_id, at=at)


def _resolve_recovery_identity(
    session: IntakeSession,
    *,
    raw: Mapping[str, Any],
    product_types: object,
    type_resolver: object,
) -> tuple[str, str]:
    if session.proposal is not None:
        return session.proposal.product_type_key, session.proposal.adapter_version
    candidate = raw.get("product_type_candidate")
    resolver = getattr(type_resolver, "resolve_product_type_candidate", None)
    if callable(resolver):
        try:
            matched = resolver(candidate)
        except Exception:
            matched = None
        if isinstance(matched, tuple) and len(matched) == 2:
            return matched[0], matched[1]
    # 若 raw 没有可解析候选，使用已配置的通用兼容类型；其 adapter 版本由
    # Registry/生成 Resolver 提供，绝不把浏览器输入当作 adapter_version。
    resolver_fn = getattr(type_resolver, "resolve", None)
    if callable(resolver_fn):
        try:
            config = resolver_fn(
                product_type_key=PENDING_PRODUCT_TYPE_KEY,
                has_media=bool(_manifest_media_ids(session)),
            )
            version = getattr(config, "adapter_version", None)
            if isinstance(version, str):
                return PENDING_PRODUCT_TYPE_KEY, version
        except Exception:
            pass
    versions = getattr(product_types, "versions", None)
    if callable(versions):
        try:
            candidates = versions(PENDING_PRODUCT_TYPE_KEY)
        except Exception:
            candidates = ()
        if candidates:
            return PENDING_PRODUCT_TYPE_KEY, candidates[-1]
    return PENDING_PRODUCT_TYPE_KEY, PENDING_ADAPTER_VERSION


def recover_proposal(
    session: IntakeSession,
    *,
    manual_run_id: object,
    product_types: object,
    type_resolver: object,
    at: datetime,
) -> tuple[ProposalDraft, AiRunAudit]:
    """从失败/取消审计 raw 恢复有效 Proposal，保留原失败审计在 Session 上。"""
    audit = session.ai_run_audit
    if audit is None or audit.status not in (AiRunAuditStatus.FAILED, AiRunAuditStatus.CANCELLED):
        raise InvalidStateError(
            "only a failed or cancelled ai run can be recovered",
            details={"reason": "manual_recovery_unavailable"},
        )
    if not audit.raw_text:
        raise InvalidStateError(
            "the failed ai run has no recoverable response; create the proposal manually",
            details={"reason": "manual_recovery_unavailable"},
        )
    try:
        raw = parse_single_json_object(audit.raw_text)
        filtered, _ = filter_forbidden_decision_fields(raw)
        filtered, _ = strip_sensitive_fields(filtered)
        normalized, normalization_warnings = normalize_intake_output(
            value=filtered, schema=INTAKE_PROPOSAL_SCHEMA
        )
        type_key, adapter_version = _resolve_recovery_identity(
            session,
            raw=normalized,
            product_types=product_types,
            type_resolver=type_resolver,
        )
        proposal = map_ai_proposal(
            normalized,
            ai_run_id=manual_run_id,
            product_type_key=type_key,
            adapter_version=adapter_version,
            generated_at=at,
        )
        proposal = resolve_vlm_product_type(proposal, type_resolver)
        proposal = _complete_field_slots(proposal, _definition(product_types, proposal.product_type_key, proposal.adapter_version))
        manifest_media_ids = _manifest_media_ids(session)
        manifest_media_set = set(manifest_media_ids)
        bound = {
            media_id
            for style in proposal.styles
            for variant in style.variants
            for media_id in (*variant.hero_media_ids, *variant.detail_media_ids)
        }
        if not (bound | set(proposal.unused_media_ids)) <= manifest_media_set:
            raise InvalidStateError(
                "the recovered proposal references media outside the intake manifest",
                details={"reason": "manual_recovery_unavailable"},
            )
        unused = list(proposal.unused_media_ids)
        for media_id in manifest_media_ids:
            if media_id not in bound and media_id not in unused:
                unused.append(media_id)
        warning_codes = tuple(dict.fromkeys(
            (*proposal.warnings, *(issue.code for issue in normalization_warnings))
        ))
        proposal = replace(proposal, ai_run_id=manual_run_id, unused_media_ids=tuple(unused),
                           warnings=warning_codes,
                           product_type_match_status=(proposal.product_type_match_status
                                                      or ProductTypeMatchStatus.MANUAL))
    except Exception:
        raise InvalidStateError(
            "the failed ai response cannot be safely recovered; create the proposal manually",
            details={"reason": "manual_recovery_unavailable"},
        ) from None
    return proposal, manual_audit(run_id=manual_run_id, at=at)


__all__ = ["MANUAL_PROFILE_SUMMARY", "manual_audit", "build_manual_proposal", "recover_proposal"]
