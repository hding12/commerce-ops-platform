"""Intake 商品入库 —— AI 工作流与严格 Proposal 映射（V2 S3-04B，plans/2026-09-06-v2-s3-04-web-intake.md §4/§5）。

本模块是纯 Application（标准库 + 已冻结 ``application.contracts`` + ``application.ai``
公共面 + 同包 ``contracts`` / ``review`` / ``codec``），**不含** 任何 Web / 线程 /
文件 / SQLite / infrastructure / 渠道实现，不读取或写入数据根、环境变量、路径或
媒体字节（媒体内容只经 ``AiRunRequest`` 受控 ``bytes`` 传递，不进入本模块）。

职责边界：

- 冻结 **Intake Proposal AI 输出 Schema**（``INTAKE_PROPOSAL_SCHEMA``），作为
  ``AiRunRequest.schema`` 交给 ``AiService`` 做第一道（宽松、禁止/敏感字段过滤后）
  形状校验。
- ``map_ai_proposal``：把 ``AiService`` 返回的**结构化 Proposal JSON**严格映射为既有
  ``ProposalDraft`` 审核稿 —— 只生成 es-CL 主值 + 中文解释/依据 + high/medium/low
  置信度 + 受控 code/label；未知/缺失字段、重复 Style/Variant/media、非法
  value_json（binary float / 重复键 / 非 object）、非法 enum、非法 token 全部拒绝，
  **不猜测、不回显内容**。
- ``IntakeAiWorkflowService.start``（先持久 ``AI_RUNNING`` 再返回）／``complete``
  （无论文本/单图/多图都对注入 ``AiService`` **恰调用一次**，全部媒体保持输入顺序
  在同一次 Vision 请求中发送；成功严格映射、校验输入媒体完整性并
  ``finish_ai_run_success``，失败/映射拒绝/媒体静默丢失 ``finish_ai_run_failed``，
  随后一次 CAS）／``cancel``。所有写操作都经
  ``IntakeSessionRepository.save`` 线性化 CAS；取消后的迟到 ``complete`` 因
  run/version 不匹配在**调用 Provider 之前**拒绝。失败/取消保留原审核稿。
  原始模型 raw_text、输入正文与媒体 bytes 一律不进入本模块公开输出（只经最小审计
  ``AiRunAudit.raw_text`` 保存，repr 恒 ``<redacted>``）。

Web 使用：先 ``start``（返回已持久化的 ``AI_RUNNING`` Session），再由后台调度在同一
Session 上调用 ``complete``；刷新后经 ``IntakeSessionRepository.get`` 从持久 Session
恢复状态，迟到结果不得覆盖。Web/CLI/Worker 本身不在本模块实现。

错误约定（与 review/apply 一致）：capability 缺失抛 ``PermissionDeniedError``；
Session 不存在抛 ``NotFoundError``；状态机/迟到 run 违规抛 ``InvalidStateError`` /
``ConflictError``；参数不合法抛 ``InvalidArgumentError``。公开错误 details 只含稳定
``field`` / ``reason`` 与稳定机器值，绝不回显输入值、正文、repr、路径或 raw text。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable

from commerce_ops.application.ai.contracts import (
    AiRunRequest,
    AiRunStatus,
    ProfileSnapshot,
)
from commerce_ops.application.ai.service import AiService
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts.capabilities import Capability
from commerce_ops.application.contracts.context import ExecutionContext

from . import review as _review
from .codec import canonical_object_text
from .contracts import (
    DEFAULT_HERO_VERSION_NAME,
    PENDING_PRODUCT_TYPE_KEY,
    PROFILE_SUMMARY_KEYS,
    UNKNOWN_PRODUCT_TYPE_CANDIDATE,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    ProposalDimension,
    ProposalDraft,
    ProposalField,
    ProductTypeMatchStatus,
    collapse_ai_singleton_styles,
)
from .category_catalog import resolve_product_type_candidate
from .normalization import normalize_intake_output
from .field_repair import FieldRepairIssue

#: ``AiService.run`` 的默认基础超时（秒）；视觉媒体的追加预算由编排层按数量计算。
DEFAULT_TIMEOUT_SECONDS = 60.0

#: 映射被严格拒绝（AiService 成功但内容非法/缺失/重复等）时写入审计的稳定 issue code。
REASON_MAPPING_FAILED = "proposal_mapping_failed"

# 多图在同一次 Vision 请求中发送：Provider 在传输层对每张超限媒体生成不落盘的
# 内存压缩副本（压缩后**二进制图片**严格小于 500000 bytes，不含 Base64/data URL
# 前缀开销；整批 body 另由 Provider 的 64MB 上限单独校验），全部 media 保持输入顺序。
# 不再逐图调用后再做无媒体汇总，避免 N+1 次往返与“汇总阶段丢失图片证据”的语义回归。


def _fail(field: str, reason: str, message: str) -> None:
    raise InvalidArgumentError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# Intake Proposal AI 输出 Schema（冻结；作 AiRunRequest.schema）
# ---------------------------------------------------------------------------

#: evidence 项 Schema。
_EVIDENCE_AI_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["evidence_type", "source_id", "summary_zh"],
    "properties": {
        "evidence_type": {"type": "string"},
        "source_id": {"type": "string"},
        "summary_zh": {"type": "string"},
    },
}

#: 字段建议 Schema（value 必须为 JSON object —— 最终编码为 canonical value_json）。
_FIELD_AI_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["field_key", "value", "label_zh", "explanation_zh", "confidence"],
    "properties": {
        "field_key": {"type": "string"},
        "value": {"type": "object"},
        "label_zh": {"type": "string"},
        "explanation_zh": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "evidence": {"type": "array", "items": _EVIDENCE_AI_SCHEMA},
        "warning_codes": {"type": "array", "items": {"type": "string"}},
    },
}

#: 维度为可选受控对象；无维度时省略。归一化先删除可选 null，严格映射仍兼容历史 null。
_CONTROLLED_AI_SCHEMA = {
    "type": "object",
    "required": ["code", "label_es"],
    "properties": {"code": {"type": "string"}, "label_es": {"type": "string"}},
}
_VARIANT_AI_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["variant_id", "review_name"],
    "properties": {
        "variant_id": {"type": "string"},
        "review_name": {"type": "string"},
        "color": _CONTROLLED_AI_SCHEMA,
        "size": _CONTROLLED_AI_SCHEMA,
        "fields": {"type": "array", "items": _FIELD_AI_SCHEMA},
        "hero_media_ids": {"type": "array", "items": {"type": "string"}},
        "detail_media_ids": {"type": "array", "items": {"type": "string"}},
    },
}

_STYLE_AI_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["style_id", "name_es"],
    "properties": {
        "style_id": {"type": "string"},
        "name_es": {"type": "string"},
        "fields": {"type": "array", "items": _FIELD_AI_SCHEMA},
        "variants": {"type": "array", "items": _VARIANT_AI_SCHEMA},
    },
}

#: 冻结的 Intake Proposal AI 输出 Schema（顶层 JSON object）。
#:
#: 内容性主值（es-CL）：``name_es`` / ``product_key_candidate`` / Style ``name_es`` /
#: Variant ``review_name``；中文只出现在 ``label_zh`` / ``explanation_zh`` /
#: ``summary_zh``。受控候选以 ``{code,label_es}`` 表达；字段 ``value`` 必须是 JSON
#: object（可含受控 code/label 或 es 值对象），最终经 canonical 编码为
#: ``ProposalField.value_json``。
#:
#: 该 Schema 是第一道宽松形状校验（``PureSchemaValidator``，允许多余键）；**严格**
#: 的 token / 未知字段 / 重复 / enum / canonical value_json 校验由 ``map_ai_proposal``
#: 在生成 ``ProposalDraft`` 时执行，任何拒绝都回到失败路径并保留旧稿。
INTAKE_PROPOSAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["name_es", "product_key_candidate", "styles"],
    "properties": {
        "name_es": {"type": "string"},
        "product_key_candidate": {"type": "string"},
        "product_type_candidate": {"type": "string"},
        "product_type_candidate_label_es": {"type": "string"},
        "product_type_confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "product_type_reason": {"type": "string"},
        "initial_hero_version_name": {"type": "string"},
        "product_fields": {"type": "array", "items": _FIELD_AI_SCHEMA},
        "styles": {"type": "array", "items": _STYLE_AI_SCHEMA},
        "unused_media_ids": {"type": "array", "items": {"type": "string"}},
    },
}


# ---------------------------------------------------------------------------
# Profile 摘要（冻结配置；白名单，不含 credential/secret/parameters）
# ---------------------------------------------------------------------------


def profile_summary_text(profile: ProfileSnapshot) -> str:
    """把 Profile 快照转成冻结审计摘要（只含 ``PROFILE_SUMMARY_KEYS`` 白名单键）。

    不含 credential_ref / parameters / 其它敏感键；结果须能被
    ``contracts.AiRunAudit`` / ``review.start_ai_run`` 校验通过。
    """
    if not isinstance(profile, ProfileSnapshot):
        raise InvalidArgumentError(
            "profile must be a ProfileSnapshot",
            details={"field": "profile", "reason": "invalid_type"},
        )
    allowed = PROFILE_SUMMARY_KEYS
    doc: dict[str, object] = {
        "profile_key": profile.profile_key,
        "task_type": profile.task_type,
        "provider_kind": profile.provider_kind.value,
        "base_url": profile.base_url,
        "model": profile.model,
        "prompt_version": profile.prompt_version,
        "schema_version": profile.schema_version,
        "capabilities": sorted(cap.value for cap in profile.capabilities),
    }
    if set(doc) != set(allowed):  # pragma: no cover - 防御：白名单漂移 fail-closed
        raise InvalidArgumentError(
            "profile summary key set drift",
            details={"field": "profile_summary", "reason": "invalid_type"},
        )
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 严格 Proposal 映射（纯函数；不持久化）
# ---------------------------------------------------------------------------

# 自然 AI 输出的 object 允许键集合（未知键一律拒绝）。
_PROPOSAL_AI_KEYS = frozenset(
    {
        "name_es",
        "product_key_candidate",
        "product_type_candidate",
        "product_type_candidate_label_es",
        "product_type_confidence",
        "product_type_reason",
        "initial_hero_version_name",
        "product_fields",
        "styles",
        "unused_media_ids",
    }
)
_FIELD_AI_KEYS = frozenset(
    {
        "field_key",
        "value",
        "label_zh",
        "explanation_zh",
        "confidence",
        "evidence",
        "warning_codes",
    }
)
_EVIDENCE_AI_KEYS = frozenset({"evidence_type", "source_id", "summary_zh"})
_CONTROLLED_AI_KEYS = frozenset({"code", "label_es"})
_STYLE_AI_KEYS = frozenset({"style_id", "name_es", "fields", "variants"})
_VARIANT_AI_KEYS = frozenset(
    {
        "variant_id",
        "review_name",
        "color",
        "size",
        "fields",
        "hero_media_ids",
        "detail_media_ids",
    }
)

_REQUIRED_PROPOSAL_AI = frozenset({"name_es", "product_key_candidate", "styles"})


def _require_object(value: object, allowed: frozenset[str], *, where: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        _fail(where, "invalid_type", f"{where} must be a JSON object")
    keys = set(value.keys())
    unknown = keys - allowed
    if unknown:
        _fail(where, "unknown_field", f"{where} contains an unknown field")
    return {key: value[key] for key in value}


def _require_present(obj: Mapping[str, Any], key: str, *, where: str) -> Any:
    if key not in obj:
        _fail(f"{where}.{key}", "missing_field", f"{where} is missing a required field")
    return obj[key]


def _require_str_list(value: object, *, where: str) -> list[object]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        _fail(where, "invalid_type", f"{where} must be a JSON array")
    if not all(isinstance(item, str) for item in value):
        _fail(where, "invalid_type", f"{where} must be a string array")
    return list(value)


def _require_obj_list(value: object, *, where: str) -> list[dict[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        _fail(where, "invalid_type", f"{where} must be a JSON array")
    if not all(isinstance(item, Mapping) for item in value):
        _fail(where, "invalid_type", f"{where} must be an array of objects")
    return [dict(item) for item in value]


def _controlled_from_ai(value: Mapping[str, Any], *, where: str) -> ControlledValue:
    obj = _require_object(value, _CONTROLLED_AI_KEYS, where=where)
    return ControlledValue(
        code=_require_present(obj, "code", where=where),
        label_es=_require_present(obj, "label_es", where=where),
    )


def _evidence_from_ai(value: object, *, where: str) -> EvidenceItem:
    raw = _require_object(value, _EVIDENCE_AI_KEYS, where=where)
    return EvidenceItem(
        evidence_type=_require_present(raw, "evidence_type", where=where),
        source_id=_require_present(raw, "source_id", where=where),
        summary_zh=_require_present(raw, "summary_zh", where=where),
    )


def _evidence_list_from_ai(value: object, *, where: str) -> tuple[EvidenceItem, ...]:
    if value is None:
        return ()
    return tuple(_evidence_from_ai(item, where=f"{where}[{index}]") for index, item in enumerate(_require_obj_list(value, where=where)))


def _field_from_ai(value: object, *, where: str) -> ProposalField:
    raw = _require_object(value, _FIELD_AI_KEYS, where=where)
    field_key = _require_present(raw, "field_key", where=where)
    value_object = _require_present(raw, "value", where=where)
    label_zh = _require_present(raw, "label_zh", where=where)
    explanation_zh = _require_present(raw, "explanation_zh", where=where)
    confidence = _require_present(raw, "confidence", where=where)
    # value 必须可编码为 canonical JSON object 文本（非 object / binary float /
    # 重复键在此拒绝，不回显内容）。
    value_json = canonical_object_text(value_object)
    warning_raw = raw.get("warning_codes")
    warning_codes = _require_str_list(warning_raw, where=f"{where}.warning_codes")
    return ProposalField(
        field_key=field_key,
        value_json=value_json,
        original_ai_value_json=value_json,
        label_zh=label_zh,
        explanation_zh=explanation_zh,
        confidence=confidence,
        evidence=_evidence_list_from_ai(raw.get("evidence"), where=f"{where}.evidence"),
        warning_codes=warning_codes,
        manually_edited=False,
    )


def _fields_from_ai(value: object, *, where: str) -> tuple[ProposalField, ...]:
    if value is None:
        return ()
    items = _require_obj_list(value, where=where)
    return tuple(_field_from_ai(item, where=f"{where}[{index}]") for index, item in enumerate(items))


def _dimension_from_ai(value: object, *, where: str) -> ProposalDimension | None:
    """Variant 的 color/size 维度：``None``/缺失 = 维度不适用；否则 ``{code,label_es}``。

    构造 ``ProposalDimension`` 时 current 与 original_ai_value 相同、confidence 为
    None（AI 只给唯一受控选择；维度由后续确定性校验 / 人工编辑补充置信度与证据）。
    """
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, Mapping):
        _fail(where, "invalid_type", f"{where} must be a controlled object or null")
    controlled = _controlled_from_ai(value, where=where)
    return ProposalDimension(
        current=controlled,
        original_ai_value=controlled,
        confidence=None,
        manually_edited=False,
    )


def _variant_from_ai(value: object, *, where: str) -> DraftVariant:
    raw = _require_object(value, _VARIANT_AI_KEYS, where=where)
    return DraftVariant(
        variant_id=_require_present(raw, "variant_id", where=where),
        review_name=_require_present(raw, "review_name", where=where),
        color_dimension=_dimension_from_ai(raw.get("color"), where=f"{where}.color"),
        size_dimension=_dimension_from_ai(raw.get("size"), where=f"{where}.size"),
        fields=_fields_from_ai(raw.get("fields"), where=f"{where}.fields"),
        hero_media_ids=_require_str_list(raw.get("hero_media_ids"), where=f"{where}.hero_media_ids"),
        detail_media_ids=_require_str_list(raw.get("detail_media_ids"), where=f"{where}.detail_media_ids"),
    )


def _style_from_ai(value: object, *, where: str) -> DraftStyle:
    raw = _require_object(value, _STYLE_AI_KEYS, where=where)
    variants = _require_obj_list(raw.get("variants"), where=f"{where}.variants")
    return DraftStyle(
        style_id=_require_present(raw, "style_id", where=where),
        name_es=_require_present(raw, "name_es", where=where),
        fields=_fields_from_ai(raw.get("fields"), where=f"{where}.fields"),
        variants=tuple(_variant_from_ai(item, where=f"{where}.variants[{index}]") for index, item in enumerate(variants)),
    )


def map_ai_proposal(
    data: object,
    *,
    ai_run_id: object,
    product_type_key: object,
    adapter_version: object,
    generated_at: object = None,
) -> ProposalDraft:
    """把 AI 结构化 Proposal JSON 严格映射为 ``ProposalDraft``（不可变；纯函数）。

    入参：

    - ``data``：``AiRunResult.proposal``（经 ``AiService`` 禁止/敏感字段过滤与第一道
      Schema 校验后的 JSON object）。**只表达内容**；正式身份 ``ai_run_id`` 与
      ``product_type_key`` / ``adapter_version`` 由编排方控制注入，模型不得伪造。
    - ``generated_at``：显式生成时间（None → 当前 UTC）。

    返回的审核稿所有 ``value_json == original_ai_value_json``、``manually_edited``
    全为 False（未人工编辑）；``warnings``/``errors`` 为空（由后续确定性校验
    ``review.refresh_validation`` 刷新）。

    任何未知/缺失字段、重复 Style/Variant/media、越权 identity 漂移、非法 token /
    enum / 非 object value / binary float / 重复键 value 一律抛 ``InvalidArgumentError``
    （details 只含稳定 field/reason，不回显内容），**不产生半状态、不覆盖旧稿**。
    """
    if not isinstance(data, Mapping):
        _fail("proposal", "invalid_type", "proposal must be a JSON object")
    obj = _require_object(data, _PROPOSAL_AI_KEYS, where="proposal")
    name_es = _require_present(obj, "name_es", where="proposal")
    product_key_candidate = _require_present(obj, "product_key_candidate", where="proposal")
    initial_hero = obj.get("initial_hero_version_name")
    if initial_hero is None:
        initial_hero = DEFAULT_HERO_VERSION_NAME
    styles = _require_obj_list(_require_present(obj, "styles", where="proposal"), where="proposal.styles")
    product_fields = _fields_from_ai(obj.get("product_fields"), where="proposal.product_fields")
    unused = _require_str_list(obj.get("unused_media_ids"), where="proposal.unused_media_ids")
    # AI 新类目候选（可选）：machine token + 可选西语 label（由 ProposalDraft
    # 安全校验，绝不允许渠道 category ID）。通用保留类型优先使用模型给出的
    # 候选；模型省略时回退到稳定 unknown 候选（保证草稿总有可持久化候选）；
    # 已登记类型由用户选择的正式类型控制，候选可选参考。
    candidate = obj.get("product_type_candidate")
    candidate_label = obj.get("product_type_candidate_label_es")
    candidate_confidence = obj.get("product_type_confidence")
    candidate_reason = obj.get("product_type_reason")
    if isinstance(product_type_key, str) \
            and product_type_key.strip() == PENDING_PRODUCT_TYPE_KEY \
            and candidate is None:
        candidate = UNKNOWN_PRODUCT_TYPE_CANDIDATE

    # 正式身份（ai_run_id / product_type_key / adapter_version）由编排方控制；
    # ProposalDraft 构造器校验其 token 格式并归一。构造器同时强制执行：至少一个
    # Style/Variant、style/variant/media 全局唯一、容器内 field_key 唯一、已绑定媒体
    # 不得进 unused。
    proposal = ProposalDraft(
        ai_run_id=ai_run_id,
        product_type_key=product_type_key,
        adapter_version=adapter_version,
        product_type_candidate=candidate,
        product_type_candidate_label_es=candidate_label,
        product_type_confidence=candidate_confidence,
        product_type_reason=candidate_reason,
        product_key_candidate=product_key_candidate,
        name_es=name_es,
        initial_hero_version_name=initial_hero,
        product_fields=product_fields,
        styles=tuple(_style_from_ai(item, where=f"proposal.styles[{index}]") for index, item in enumerate(styles)),
        unused_media_ids=unused,
        warnings=(),
        errors=(),
        generated_at=generated_at,
    )
    # 视觉模型把同一通用商品的多个图案误拆成多个 singleton Style 时，
    # 在审核稿落盘前就归一为一个 Style + 多个 Variant；旧会话在 Apply
    # 编译阶段走同一纯规则，因此不会要求用户重复运行 AI。
    return collapse_ai_singleton_styles(proposal)


def _normalize_resolved_brand(
    draft: ProposalDraft, proposal: object, request: AiRunRequest, resolver: object,
) -> ProposalDraft:
    """类型解析后本地补品牌；复用目标 schema，不增加模型请求。"""
    build_request = getattr(resolver, "build_target_request", None)
    if not callable(build_request) or not isinstance(proposal, Mapping):
        return draft
    target_request = build_request(request, draft.product_type_key, draft.adapter_version)
    if not isinstance(target_request, AiRunRequest):
        raise InvalidArgumentError("invalid target request", details={"reason": "invalid_type"})
    normalized, _warnings = normalize_intake_output(
        value=dict(proposal), schema=target_request.schema,
    )
    normalized_fields = _fields_from_ai(
        normalized.get("product_fields"), where="proposal.product_fields",
    )
    # Brand normalization may be based on the original model document, while
    # ``draft`` may already contain deterministic field repair results. Merge
    # by the target field key so the normalized brand replaces its prior value
    # without discarding repaired facts or their history.
    # normalization.py owns the brand/marca choice and default cleanup. Its
    # output may also contain raw product facts; those are intentionally not
    # re-applied here because field repair may already have moved or
    # canonicalized them. Only the two brand contract keys participate.
    normalized_brands = tuple(
        field for field in normalized_fields if field.field_key in {"brand", "marca"}
    )
    merged = [
        field for field in draft.product_fields
        if not (
            field.field_key in {"brand", "marca"}
            and "default_brand" in field.warning_codes
        )
    ]
    indexes = {field.field_key: index for index, field in enumerate(merged)}
    for field in normalized_brands:
        index = indexes.get(field.field_key)
        if index is None:
            indexes[field.field_key] = len(merged)
            merged.append(field)
        else:
            merged[index] = field
    return replace(draft, product_fields=tuple(merged))


def _normalize_review_fields(draft: ProposalDraft, resolver: object) -> ProposalDraft:
    """调用 resolver 的纯 repair hook；repair issues 留在 Review errors。"""
    hook = getattr(resolver, "normalize_review_proposal", None)
    if not callable(hook):
        return draft
    result = hook(draft)
    normalized = getattr(result, "proposal", None)
    issues = getattr(result, "issues", ())
    if not isinstance(normalized, ProposalDraft):
        raise InvalidArgumentError(
            "review normalization returned an invalid proposal",
            details={"field": "proposal", "reason": "invalid_type"},
        )
    codes = tuple(issue.code for issue in issues if isinstance(issue, FieldRepairIssue))
    if not codes:
        return normalized
    merged = tuple(dict.fromkeys((*normalized.errors, *codes)))
    return replace(normalized, errors=merged)


def resolve_vlm_product_type(
    proposal: ProposalDraft,
    product_type_resolver: object = None,
) -> ProposalDraft:
    """将待分类 Proposal 的候选解析为受控类型身份。

    该步骤只处理 ``ai-unclassified``。任何显式用户类型都保持原 key 与
    adapter_version，避免后续 VLM 输出覆盖人工选择；候选仍作为参考保留。
    未知/歧义候选继续使用 pending 身份，交由后续人工/类型修正流程处理。
    """
    if proposal.product_type_key != PENDING_PRODUCT_TYPE_KEY:
        return replace(
            proposal,
            product_type_match_status=ProductTypeMatchStatus.MANUAL,
        )
    if product_type_resolver is None:
        return proposal
    match = resolve_product_type_candidate(proposal.product_type_candidate)
    if match.key is None:
        return replace(
            proposal,
            product_type_match_status=match.status,
        )
    resolver_method = getattr(product_type_resolver, "resolve_product_type_candidate", None)
    if not callable(resolver_method):
        return proposal
    resolved = resolver_method(match.key)
    if resolved is None:
        return replace(
            proposal,
            product_type_match_status=ProductTypeMatchStatus.UNKNOWN,
        )
    if not isinstance(resolved, tuple) or len(resolved) != 2:
        return proposal
    resolved_key, resolved_version = resolved
    if not isinstance(resolved_key, str) or not isinstance(resolved_version, str):
        return proposal
    return replace(
        proposal,
        product_type_key=resolved_key,
        adapter_version=resolved_version,
        product_type_candidate_label_es=(
            proposal.product_type_candidate_label_es or match.label_es
        ),
        product_type_match_status=ProductTypeMatchStatus.MATCHED,
    )


def missing_media_bindings(
    proposal: ProposalDraft,
    media_ids: Iterable[object],
) -> tuple[str, ...]:
    """返回输入 ``media_ids`` 中未被审核稿绑定且未列入 ``unused`` 的媒体（保序）。

    绑定 = 出现在任意 Variant 的 ``hero_media_ids`` / ``detail_media_ids``。
    ``complete`` 在成功映射后调用本函数作为**媒体完整性门禁**：每个输入
    ``media_id`` 都必须被绑定到 hero/detail 或显式列入 ``unused_media_ids``，
    否则按 mapping failure 处理（保留旧稿），不允许媒体静默丢失。

    纯函数：重复输入只报告一次；非字符串/空值忽略；不读取媒体内容。
    """
    bound: set[str] = set()
    for style in proposal.styles:
        for variant in style.variants:
            bound.update(variant.hero_media_ids)
            bound.update(variant.detail_media_ids)
    declared = set(proposal.unused_media_ids)
    missing: list[str] = []
    seen: set[str] = set()
    for media_id in media_ids:
        if not isinstance(media_id, str) or not media_id or media_id in seen:
            continue
        seen.add(media_id)
        if media_id not in bound and media_id not in declared:
            missing.append(media_id)
    return tuple(missing)


# ---------------------------------------------------------------------------
# 清洗助手
# ---------------------------------------------------------------------------


def _clean_opaque_token(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(field, "invalid_token", f"{field} must be an opaque token")
    return value.strip()


def _clean_expected_version(value: object) -> int:
    """乐观版本：必须为非负整数（拒绝 bool / float / 负数 / 非数值）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgumentError(
            "expected_version must be a non-negative integer",
            details={"field": "expected_version", "reason": "invalid_type"},
        )
    if value < 0:
        raise InvalidArgumentError(
            "expected_version must be a non-negative integer",
            details={"field": "expected_version", "reason": "out_of_range"},
        )
    return value


# ---------------------------------------------------------------------------
# IntakeAiWorkflowService
# ---------------------------------------------------------------------------


class IntakeAiWorkflowService:
    """Intake AI 生命周期组合服务（S3-04B）。

    依赖：

    - ``sessions``：``IntakeSessionRepository``。
    - ``ai_service``：``application.ai.AiService``（每次 ``complete`` 恰调用一次；
      多图保持输入顺序在同一次 Vision 请求内发送）。
    - ``clock``：可选显式时钟（aware UTC）；None → 当前 UTC。

    行为（Web 主链路）：

    - ``start``：检查 ``ai.invoke`` → 读取并核对 ``expected_version`` → 经
      ``review.start_ai_run`` 构造 AI_RUNNING（携带 RUNNING 最小审计）→ **一次 CAS**
      持久化，返回已持久化的 AI_RUNNING Session。
    - ``complete``：检查 ``ai.invoke`` → 读取并核对当前确实在跑同一 run 且版本匹配
      （不匹配/迟到在调用 Provider **之前**拒绝）→ 对 ``ai_service`` **恰调用一次**
      （全部媒体保持输入顺序在同一次请求内发送）→ 成功则 ``map_ai_proposal``、
      校验每个输入 media_id 已被绑定或列入 unused 并 ``finish_ai_run_success``；
      映射拒绝、媒体静默丢失或 run 失败则 ``finish_ai_run_failed``（保留原稿）→
      **一次 CAS**。CAS 冲突（并发取消/其它变更）抛 ``ConflictError``，绝不覆盖。
    - ``cancel``：检查 ``ai.invoke`` → 读取并核对 run 匹配 → ``review.cancel_ai_run``
      （保留旧稿、记录 CANCELLED 审计）→ 一次 CAS。

    本服务不实现 Web/线程/文件；请求由调用方提供（已封装
    profile/prompt/context/media/schema）。返回对象均为不可变 ``IntakeSession``
    （repr 恒 ``<redacted>``，不携带公开正文/媒体 bytes；模型 raw_text 只进审计）。
    """

    __slots__ = ("_sessions", "_ai_service", "_clock", "_product_type_defaults")

    def __init__(
        self,
        *,
        sessions: IntakeSessionRepository,
        ai_service: object,
        clock: Callable[[], datetime] | None = None,
        product_type_defaults: object = None,
    ) -> None:
        if sessions is None or not isinstance(sessions, IntakeSessionRepository):
            raise InvalidArgumentError(
                "sessions must be an IntakeSessionRepository",
                details={"field": "sessions", "reason": "invalid_type"},
            )
        if ai_service is None or not hasattr(ai_service, "run"):
            raise InvalidArgumentError(
                "ai_service must expose a run(request, *, timeout_seconds) method",
                details={"field": "ai_service", "reason": "invalid_type"},
            )
        if clock is not None and not callable(clock):
            raise InvalidArgumentError(
                "clock must be callable or None",
                details={"field": "clock", "reason": "invalid_type"},
            )
        self._sessions = sessions
        self._ai_service: AiService = ai_service
        self._clock = clock
        self._product_type_defaults = product_type_defaults

    # -- helpers -----------------------------------------------------------

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return utc_now()

    def _resolve_at(self, at: object | None) -> datetime:
        if at is not None:
            return at
        return self._now()

    def _require_ai_invoke(self, context: object) -> None:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "ai workflow requires an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        if not context.has_capability(Capability.AI_INVOKE):
            raise PermissionDeniedError(
                "ai.invoke is required to run or cancel an ai job",
                details={"reason": "capability_required"},
            )

    def _require_run_active(self, session: IntakeSession, *, run_id: object) -> None:
        if session.status is not IntakeSessionStatus.AI_RUNNING:
            raise InvalidStateError(
                "session is not running an ai job",
                details={"reason": "not_ai_running"},
            )
        if session.ai_run_id is None or session.ai_run_id != run_id:
            raise InvalidStateError(
                "ai run result is stale (run_id mismatch)",
                details={"reason": "stale_ai_run_result"},
            )

    # -- 生命周期 ----------------------------------------------------------

    def start(
        self,
        *,
        session_id: object,
        expected_version: object,
        context: object,
        profile: object,
        run_id: object,
        at: object = None,
    ) -> IntakeSession:
        """启动一次 AI Run：先持久 AI_RUNNING 再返回（可立即响应浏览器）。

        ``profile`` 为本次 run 使用的 ``ProfileSnapshot``（其冻结摘要写入 RUNNING
        审计白名单）；``run_id`` 由调用方生成并在后续 ``complete`` 的
        ``AiRunRequest.run_id`` 复用。只接受 DRAFT / REVIEW / NEEDS_REGENERATION。
        """
        self._require_ai_invoke(context)
        if not isinstance(profile, ProfileSnapshot):
            raise InvalidArgumentError(
                "start requires a ProfileSnapshot",
                details={"field": "profile", "reason": "invalid_type"},
            )
        expected = _clean_expected_version(expected_version)
        session = self._sessions.get(_clean_opaque_token(session_id, field="session_id"))
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": "session_not_found"},
            )
        _require_version(session, expected)
        resolved_at = self._resolve_at(at)
        running = _review.start_ai_run(
            session,
            run_id=run_id,
            profile_summary=profile_summary_text(profile),
            at=resolved_at,
        )
        self._sessions.save(running, expected_version=session.version)
        return running

    def complete(
        self,
        *,
        session_id: object,
        expected_version: object,
        context: object,
        request: object,
        product_type_key: object,
        adapter_version: object,
        timeout_seconds: object = DEFAULT_TIMEOUT_SECONDS,
        at: object = None,
    ) -> IntakeSession:
        """后台完成 AI Run 并持久化终态。

        ``request`` 必须为 ``AiRunRequest``（封装本次 run 的 profile/prompt/context/
        media/schema）；其 ``run_id`` 必须等于 Session 当前 ``ai_run_id``。无论文本/
        单图/多图都只调用一次 Provider（多图保持输入顺序在同一次请求内发送；传输层
        对超限媒体在内存生成压缩副本）。成功（映射通过且每个输入 media_id 已被绑定
        或列入 unused）→ REVIEW（整体替换审核稿）；失败 / 映射拒绝 / 媒体静默丢失
        → 回到运行前状态并保留旧稿。迟到（Session 已取消/离开运行态或版本漂移）在
        调用 Provider **之前**拒绝。
        """
        self._require_ai_invoke(context)
        if not isinstance(request, AiRunRequest):
            raise InvalidArgumentError(
                "complete requires an AiRunRequest",
                details={"field": "request", "reason": "invalid_type"},
            )
        expected = _clean_expected_version(expected_version)
        session = self._sessions.get(_clean_opaque_token(session_id, field="session_id"))
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": "session_not_found"},
            )
        # 迟到 / 版本漂移 / run 不匹配：调用 Provider 之前拒绝（不产生副作用）。
        _require_version(session, expected)
        run_id = session.ai_run_id
        if run_id is None:
            raise InvalidStateError(
                "session is not running an ai job",
                details={"reason": "not_ai_running"},
            )
        self._require_run_active(session, run_id=run_id)
        if request.run_id != run_id:
            raise InvalidStateError(
                "request run_id does not match the running ai job",
                details={"reason": "stale_ai_run_result"},
            )
        timeout = _normalize_timeout(timeout_seconds)
        # 全部媒体保持输入顺序；命中不同 schema 的正式类型时，最多追加一次
        # 目标类型生成，仍受同一 active run 与最终 CAS 保护。
        result = self._ai_service.run(request, timeout_seconds=timeout)
        result_schema: object = request.schema

        finished_at = self._resolve_at(at)
        if result.status is AiRunStatus.SUCCESS:
            draft: ProposalDraft | None
            try:
                draft = map_ai_proposal(
                    result.proposal,
                    ai_run_id=run_id,
                    product_type_key=product_type_key,
                    adapter_version=adapter_version,
                    generated_at=result.finished_at,
                )
                product_type_resolver = self._product_type_defaults
                draft = _normalize_review_fields(draft, product_type_resolver)
                draft = resolve_vlm_product_type(draft, product_type_resolver)
                draft = _normalize_resolved_brand(draft, result.proposal, request, product_type_resolver)
                draft = _normalize_review_fields(draft, product_type_resolver)
                # 候选命中后，只有目标 Definition 与通用稿字段兼容时才直接
                # 转移身份；不兼容时以同一 active run 生成一次目标稿，严禁
                # 再次分类或无限重试。Resolver 负责提供目标 schema/context。
                compatible = getattr(
                    product_type_resolver, "proposal_is_compatible", None)
                build_target_request = getattr(
                    product_type_resolver, "build_target_request", None)
                if (
                    draft is not None
                    and draft.product_type_match_status is ProductTypeMatchStatus.MATCHED
                    and callable(compatible)
                    and callable(build_target_request)
                    and not compatible(
                        draft, draft.product_type_key, draft.adapter_version)
                ):
                    original_candidate = draft.product_type_candidate
                    original_candidate_label = draft.product_type_candidate_label_es
                    original_confidence = draft.product_type_confidence
                    original_reason = draft.product_type_reason
                    current = self._sessions.get(session.session_id)
                    if current is None:
                        draft = None
                    else:
                        _require_version(current, expected)
                        self._require_run_active(current, run_id=run_id)
                        target_request = build_target_request(
                            request, draft.product_type_key, draft.adapter_version)
                        target_result = self._ai_service.run(
                            target_request, timeout_seconds=timeout)
                        result = target_result
                        result_schema = target_request.schema
                        finished_at = self._resolve_at(at)
                        if target_result.status is not AiRunStatus.SUCCESS:
                            draft = None
                        else:
                            draft = map_ai_proposal(
                                target_result.proposal,
                                ai_run_id=run_id,
                                product_type_key=draft.product_type_key,
                                adapter_version=draft.adapter_version,
                                generated_at=target_result.finished_at,
                            )
                            draft = replace(
                                draft,
                                product_type_candidate=original_candidate,
                                product_type_candidate_label_es=(
                                    original_candidate_label
                                    or draft.product_type_candidate_label_es
                                ),
                                product_type_confidence=original_confidence,
                                product_type_reason=original_reason,
                                product_type_match_status=ProductTypeMatchStatus.MATCHED,
                            )
                            draft = _normalize_review_fields(
                                draft, product_type_resolver)
                            validate_target = getattr(
                                product_type_resolver,
                                "validate_target_proposal",
                                None,
                            )
                            if callable(validate_target):
                                findings = validate_target(draft)
                                repairable = {
                                    "unknown_field",
                                    "missing_scope_policy",
                                    "state_not_allowed",
                                }
                                if findings.errors:
                                    if all(code in repairable for code in findings.errors):
                                        draft = replace(
                                            draft,
                                            errors=tuple(dict.fromkeys(
                                                (*draft.errors, *findings.errors))),
                                        )
                                    else:
                                        draft = None
                # 媒体完整性门禁：输入 media_id 必须被绑定到 hero/detail 或显式列入
                # unused；否则按 mapping failure 拒绝，不允许媒体静默丢失。
                if draft is not None and missing_media_bindings(
                    draft, (m.media_id for m in request.media)):
                    draft = None
            except InvalidArgumentError as exc:
                draft = None
                mapping_issue = _mapping_issue_code(exc, schema=result_schema)
            else:
                mapping_issue = None
            if draft is None:
                # 映射严格拒绝（内容非法/缺失/重复/媒体丢失）：保留旧稿并记为失败。
                mapping_errors = [REASON_MAPPING_FAILED]
                if result.status is not AiRunStatus.SUCCESS:
                    # 目标类型二次生成失败时，保留 Provider 的稳定终态错误码，
                    # 否则会被外层 mapping failure 覆盖而丢失可操作原因。
                    mapping_errors.extend(
                        _clean_issue_codes(result.errors, schema=result_schema)
                    )
                elif mapping_issue is not None:
                    mapping_errors.append(mapping_issue)
                finished = _review.finish_ai_run_failed(
                    session,
                    run_id=run_id,
                    errors=tuple(mapping_errors),
                    warnings=_clean_issue_codes(result.warnings, schema=result_schema, kind="warning"),
                    raw_text=result.raw_text,
                    finished_at=result.finished_at,
                    at=finished_at,
                )
            else:
                finished = _review.finish_ai_run_success(
                    session,
                    run_id=run_id,
                    proposal=draft,
                    warnings=_clean_issue_codes(result.warnings, schema=result_schema, kind="warning"),
                    raw_text=result.raw_text,
                    finished_at=result.finished_at,
                    at=finished_at,
                )
        else:
            finished = _review.finish_ai_run_failed(
                session,
                run_id=run_id,
                errors=_clean_issue_codes(result.errors, schema=result_schema),
                warnings=_clean_issue_codes(result.warnings, schema=result_schema, kind="warning"),
                raw_text=result.raw_text,
                finished_at=result.finished_at,
                at=finished_at,
            )
        self._sessions.save(finished, expected_version=session.version)
        return finished

    def cancel(
        self,
        *,
        session_id: object,
        expected_version: object,
        context: object,
        run_id: object,
        at: object = None,
    ) -> IntakeSession:
        """取消一次 AI Run：保留旧稿，记录 CANCELLED 审计并回到运行前状态。

        只接受当前运行中的 session 且 ``run_id`` 匹配；否则拒绝。
        """
        self._require_ai_invoke(context)
        expected = _clean_expected_version(expected_version)
        session = self._sessions.get(_clean_opaque_token(session_id, field="session_id"))
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": "session_not_found"},
            )
        _require_version(session, expected)
        self._require_run_active(session, run_id=run_id)
        resolved_at = self._resolve_at(at)
        cancelled = _review.cancel_ai_run(session, run_id=run_id, at=resolved_at)
        self._sessions.save(cancelled, expected_version=session.version)
        return cancelled


# ---------------------------------------------------------------------------
# 内部助手
# ---------------------------------------------------------------------------


def _require_version(session: IntakeSession, expected_version: int) -> None:
    """乐观并发：调用方期望版本必须等于当前存储版本（漂移即冲突）。"""
    if session.version != expected_version:
        raise ConflictError(
            "optimistic version mismatch",
            details={"reason": "version_mismatch"},
        )


_MACHINE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_MAX_MACHINE_TOKEN = 128


def _clean_issue_codes(
    issues: Iterable[object],
    *,
    schema: object,
    kind: str = "error",
) -> tuple[str, ...]:
    """转成兼容的原始码，并为已知 Schema 路径追加安全字段码。

    审计存储只接受 machine token（``contracts._clean_machine``）。字段路径先
    沿 Schema 的 ``properties`` / ``items`` 逐段核对，只输出属性名与数字下标；
    未知路径直接省略追加码，避免把模型或异常带来的原始值泄漏到审计。
    ``kind`` 仅允许固定的 ``error`` / ``warning``，调用方不能把动态文本带入代码。
    """
    codes: list[str] = []
    for issue in issues:
        code = getattr(issue, "code", None)
        if isinstance(code, str) and code:
            codes.append(code)
            field = getattr(issue, "field", None)
            safe_path = _safe_schema_path(field, schema)
            if safe_path is not None and kind in {"error", "warning"}:
                derived = f"field_{kind}.{code}.{safe_path}"
                if (
                    len(derived) <= _MAX_MACHINE_TOKEN
                    and _MACHINE_TOKEN_RE.fullmatch(derived) is not None
                ):
                    codes.append(derived)
    return tuple(codes)


def _safe_schema_path(field: object, schema: object) -> str | None:
    """返回 Schema 已知字段的 canonical 点分路径（数组下标也是数字段）。"""
    if not isinstance(field, str) or not field:
        return None
    # PureSchemaValidator 使用 ``items[0]``；归一化 warning 使用 ``items.0``。
    flattened = field.replace("[", ".").replace("]", "")
    # 严格映射的稳定 details.field 以 ``proposal.`` 作为内部根前缀；审计
    # 路径仍以输出 Schema 的真实属性根开始。
    if flattened == "proposal":
        return None
    if flattened.startswith("proposal."):
        flattened = flattened[len("proposal."):]
    if not flattened or re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", flattened) is None:
        return None
    parts = flattened.split(".")
    node: object = schema
    safe: list[str] = []
    for part in parts:
        if not isinstance(node, Mapping):
            return None
        if node.get("type") == "object":
            properties = node.get("properties")
            if not isinstance(properties, Mapping) or part not in properties:
                return None
            safe.append(part)
            node = properties[part]
        elif node.get("type") == "array":
            if not part.isdigit() or (part.startswith("0") and len(part) > 1):
                return None
            items = node.get("items")
            if not isinstance(items, Mapping):
                return None
            safe.append(str(int(part)))
            node = items
        else:
            return None
    return ".".join(safe)


def _mapping_issue_code(error: InvalidArgumentError, *, schema: object) -> str | None:
    """把严格映射异常压缩为安全 reason/path machine code。"""
    details = error.details
    reason = details.get("reason")
    if not isinstance(reason, str) or _MACHINE_TOKEN_RE.fullmatch(reason) is None:
        reason = "invalid_argument"
    safe_path = _safe_schema_path(details.get("field"), schema)
    if safe_path is None:
        # 未知路径不把异常 details 带入审计；调用方保留稳定的
        # ``proposal_mapping_failed`` 原码。
        return None
    # 与 AiService FieldIssue 审计码保持同一字段码合同；兼容的
    # ``proposal_mapping_failed`` 由调用方另行保留。
    code = f"field_error.{reason}.{safe_path}"
    if len(code) > _MAX_MACHINE_TOKEN or _MACHINE_TOKEN_RE.fullmatch(code) is None:
        return None
    return code


def _normalize_timeout(value: object) -> float:
    """timeout 必须为有限正数；bool/非数值/非有限/<=0 拒绝（不回显输入）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgumentError(
            "timeout_seconds must be a positive finite number",
            details={"field": "timeout_seconds", "reason": "invalid_type"},
        )
    if isinstance(value, float) and not math.isfinite(value):
        raise InvalidArgumentError(
            "timeout_seconds must be a positive finite number",
            details={"field": "timeout_seconds", "reason": "non_finite"},
        )
    if value <= 0:
        raise InvalidArgumentError(
            "timeout_seconds must be a positive finite number",
            details={"field": "timeout_seconds", "reason": "out_of_range"},
        )
    return float(value)


__all__ = [
    "INTAKE_PROPOSAL_SCHEMA",
    "DEFAULT_TIMEOUT_SECONDS",
    "REASON_MAPPING_FAILED",
    "profile_summary_text",
    "map_ai_proposal",
    "resolve_vlm_product_type",
    "missing_media_bindings",
    "IntakeAiWorkflowService",
]
