"""Intake Session canonical codec（S3-03A；细化合同 §5 + 任务合同第 3 点）。

纯 Application（标准库 + ``application.contracts`` + 同包 ``contracts``），
**不含** 任何 IO / 存储 / SQLite。

canonical JSON 规则（冻结）：

- UTF-8 文本；object 键按码点排序；无空白；紧凑分隔符；数组顺序即用户审核
  顺序（**绝不重排** Style / Variant / 媒体 / 字段 / 证据）；
- 数字只允许 JSON 整数：任何 float 字面量（binary float，含 ``1.5`` /
  ``42.0`` / ``1e999``）与 NaN/Infinity/-Infinity 一律拒绝；
- 任意层级重复键拒绝；顶层必须为 object；
- 时间统一 UTC ISO-8601（``+00:00``，无 ``Z``）；字符串不转义非 ASCII；
- 会话文档还保存**内部值**：可选 ``input_text``（原始自然语言）与可选
  ``ai_run_audit``（当前/最近 AI Run 最小审计，含 run_id / 冻结 Profile
  摘要 / 终态 / 起止时间 / errors·warnings / 模型 raw_text）。它们只进
  SQLite canonical JSON（供页面刷新恢复与质量评估），**不进入**正式
  Revision / 公开错误 / 普通日志；
- 会话文档还保存 Apply 计划检查点四项：``product_key`` /
  ``revision_id`` / ``hero_version_id`` / ``apply_plan_sha256``（仅
  APPLYING/APPLIED 成套携带）。
  ``decode_session`` 对**旧版**无这两个新键的文档只做向前兼容：状态无需
  计划检查点（非 APPLYING/APPLIED）时按旧键集解码并逐字节复核，旧
  APPLYING/APPLIED 文档缺计划检查点一律 fail-closed，不猜测补值；
- 结构化字段值 ``value_json`` 以**字符串**内嵌（其本身也是 canonical JSON
  object 文本，由 DTO 构造校验）。

``decode_session`` 拒绝：坏 JSON / 非 object 顶层 / 重复键 / binary float /
非有限数 / 未知 ``doc_type`` / 任意层级**未知字段**或缺失字段 / 未知 enum /
非法时间 / 破坏结构不变量的内容 / 任何**非 canonical** 书写（含未排序键、
空白缩进、非规范时间或转义写法）。失败抛 ``InvalidArgumentError``，details
只含固定 ``field`` / ``reason``，永不回显内容 —— 失败即整体拒绝，无半状态。

公开 API：

- ``encode_session(session) -> bytes``：确定性 canonical JSON。
- ``decode_session(payload: bytes | str) -> IntakeSession``。
- ``canonical_object_text(value) -> str``：把 JSON-safe Python 结构转换为
  canonical JSON object 文本（供人工编辑值 / 外部转换使用）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from commerce_ops.application.contracts.errors import InvalidArgumentError

from . import contracts as _contracts
from .contracts import (
    AiRunAudit,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDimension,
    ProposalDraft,
    ProposalField,
)

DOC_TYPE = "intake_session"

_SESSION_KEYS = frozenset(
    {
        "doc_type",
        "session_id",
        "created_by",
        "status",
        "version",
        "input_manifest_json",
        "source_revision_id",
        "ai_run_id",
        "resume_status",
        "product_key",
        "revision_id",
        "hero_version_id",
        "apply_plan_sha256",
        "mutation_id",
        "apply_idempotency_key",
        "recovery_of_session_id",
        "recovery_of_mutation_id",
        "recovery_of_apply_plan_sha256",
        "created_at",
        "updated_at",
        "input_text",
        "ai_run_audit",
        "proposal_ai_run_audit",
        "proposal",
    }
)
_AUDIT_KEYS = frozenset(
    {
        "run_id",
        "profile_summary",
        "status",
        "started_at",
        "finished_at",
        "errors",
        "warnings",
        "raw_text",
    }
)
_PROPOSAL_KEYS = frozenset(
    {
        "ai_run_id",
        "product_type_key",
        "adapter_version",
        "product_key_candidate",
        "name_es",
        "initial_hero_version_name",
        "generated_at",
        "unused_media_ids",
        "warnings",
        "errors",
        "product_fields",
        "styles",
    }
)
#: 可选 Proposal 键（AI 新类目候选）：仅当有值时编码写入；缺失时解码为 None，
#: 旧文档（无此键）保持逐字节兼容（不重编码出空键）。
_PROPOSAL_OPTIONAL_KEYS = frozenset(
    {
        "product_type_candidate",
        "product_type_candidate_label_es",
        "product_type_confidence",
        "product_type_reason",
        "product_type_match_status",
        "field_repair_history_json",
    })
_STYLE_KEYS = frozenset({"style_id", "name_es", "fields", "variants"})
_VARIANT_KEYS = frozenset(
    {
        "variant_id",
        "review_name",
        "color_dimension",
        "size_dimension",
        "fields",
        "hero_media_ids",
        "detail_media_ids",
    }
)
_DIMENSION_KEYS = frozenset(
    {
        "current",
        "original_ai_value",
        "confidence",
        "evidence",
        "warning_codes",
        "manually_edited",
    }
)
_FIELD_KEYS = frozenset(
    {
        "field_key",
        "value_json",
        "original_ai_value_json",
        "label_zh",
        "explanation_zh",
        "confidence",
        "evidence",
        "warning_codes",
        "manually_edited",
    }
)
_EVIDENCE_KEYS = frozenset({"evidence_type", "source_id", "summary_zh"})
_CONTROLLED_KEYS = frozenset({"code", "label_es"})

_NULLABLE_STR_KEYS = frozenset(
    {
        "source_revision_id",
        "ai_run_id",
        "resume_status",
        "product_key",
        "revision_id",
        "hero_version_id",
        "apply_plan_sha256",
        "mutation_id",
        "recovery_of_session_id",
        "recovery_of_mutation_id",
        "recovery_of_apply_plan_sha256",
    }
)


#: 无 Apply 计划检查点键的旧版会话文档键集（向前兼容解码用）。
_SESSION_KEYS_LEGACY = frozenset(
    _SESSION_KEYS
    - {
        "hero_version_id",
        "apply_plan_sha256",
        "recovery_of_session_id",
        "recovery_of_mutation_id",
        "recovery_of_apply_plan_sha256",
    }
)
_SESSION_KEYS_LEGACY_WITH_RECOVERY = frozenset(
    _SESSION_KEYS - {"hero_version_id", "apply_plan_sha256"}
)
_SESSION_KEYS_WITHOUT_RECOVERY = frozenset(
    _SESSION_KEYS
    - {
        "recovery_of_session_id",
        "recovery_of_mutation_id",
        "recovery_of_apply_plan_sha256",
    }
)


def _fail(field: str, reason: str, message: str) -> None:
    raise InvalidArgumentError(message, details={"field": field, "reason": reason})


def _expect_object(value: object, allowed: frozenset[str], where: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        _fail(where, "invalid_type", f"{where} must be a JSON object")
    if set(value.keys()) != set(allowed):
        _fail(where, "unknown_field", f"{where} contains unknown or missing fields")
    return dict(value)


def _expect_object_with_optional(
    value: object, required: frozenset[str], optional: frozenset[str], where: str
) -> dict[str, Any]:
    """必填键集 + 可选键集：允许多选键缺失/存在，但未知键仍 fail-closed。"""
    if not isinstance(value, Mapping):
        _fail(where, "invalid_type", f"{where} must be a JSON object")
    keys = set(value.keys())
    if not required <= keys or not keys <= required | optional:
        _fail(where, "unknown_field", f"{where} contains unknown or missing fields")
    return dict(value)


def _expect_str(value: object, where: str) -> str:
    if not isinstance(value, str):
        _fail(where, "invalid_type", f"{where} must be a string")
    return value


def _expect_nullable_str(value: object, where: str) -> str | None:
    if value is None:
        return None
    return _expect_str(value, where)


def _expect_str_list(value: object, where: str) -> list[str]:
    if not isinstance(value, list):
        _fail(where, "invalid_type", f"{where} must be a JSON array")
    return [_expect_str(item, where) for item in value]


def _expect_int(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(where, "invalid_type", f"{where} must be an integer")
    return value


def _expect_bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        _fail(where, "invalid_type", f"{where} must be a boolean")
    return value


def _iso_to_datetime(value: object, where: str) -> datetime:
    text = _expect_str(value, where)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        _fail(where, "invalid_datetime", f"{where} must be an ISO-8601 datetime")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        _fail(where, "invalid_datetime", f"{where} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def canonical_object_text(value: object) -> str:
    """把 JSON-safe Python 结构转换为 canonical JSON object 文本。

    顶层必须是 Mapping；递归值只允许 None/bool/int/str/dict/list；
    任何 float（含 NaN/Infinity）都拒绝（canonical 数字只允许整数）。
    """
    structure = _contracts._json_safe_structure(value, field="value")
    if not isinstance(structure, dict):
        _fail("value", "not_json_object", "canonical JSON must be an object")
    return _contracts._canonical_dumps(structure)


# ---------------------------------------------------------------------------
# decode：形状校验 + DTO 构造 + canonical 逐字节复核
# ---------------------------------------------------------------------------


def _evidence_from_raw(raw: Mapping[str, Any], where: str) -> EvidenceItem:
    obj = _expect_object(raw, _EVIDENCE_KEYS, where)
    return EvidenceItem(
        evidence_type=_expect_str(obj["evidence_type"], f"{where}.evidence_type"),
        source_id=_expect_str(obj["source_id"], f"{where}.source_id"),
        summary_zh=_expect_str(obj["summary_zh"], f"{where}.summary_zh"),
    )


def _controlled_from_raw(raw: Mapping[str, Any], where: str) -> ControlledValue:
    obj = _expect_object(raw, _CONTROLLED_KEYS, where)
    return ControlledValue(
        code=_expect_str(obj["code"], f"{where}.code"),
        label_es=_expect_str(obj["label_es"], f"{where}.label_es"),
    )


def _controlled_or_null(value: object, where: str) -> ControlledValue | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        _fail(where, "invalid_type", f"{where} must be a controlled object or null")
    return _controlled_from_raw(value, where)


def _dimension_from_raw(raw: Mapping[str, Any], where: str) -> ProposalDimension:
    obj = _expect_object(raw, _DIMENSION_KEYS, where)
    evidence_raw = obj["evidence"]
    if not isinstance(evidence_raw, list):
        _fail(f"{where}.evidence", "invalid_type", "evidence must be a JSON array")
    current_raw = obj["current"]
    original_raw = obj["original_ai_value"]
    return ProposalDimension(
        current=_controlled_or_null(current_raw, f"{where}.current"),
        original_ai_value=_controlled_or_null(original_raw, f"{where}.original_ai_value"),
        confidence=obj["confidence"],
        evidence=[_evidence_from_raw(item, f"{where}.evidence") for item in evidence_raw],
        warning_codes=_expect_str_list(obj["warning_codes"], f"{where}.warning_codes"),
        manually_edited=_expect_bool(obj["manually_edited"], f"{where}.manually_edited"),
    )


def _dimension_or_null(value: object, where: str) -> ProposalDimension | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        _fail(where, "invalid_type", f"{where} must be a dimension object or null")
    return _dimension_from_raw(value, where)


def _field_from_raw(raw: Mapping[str, Any], where: str) -> ProposalField:
    obj = _expect_object(raw, _FIELD_KEYS, where)
    evidence_raw = obj["evidence"]
    if not isinstance(evidence_raw, list):
        _fail(f"{where}.evidence", "invalid_type", "evidence must be a JSON array")
    evidence = [_evidence_from_raw(item, f"{where}.evidence") for item in evidence_raw]
    return ProposalField(
        field_key=_expect_str(obj["field_key"], f"{where}.field_key"),
        value_json=_expect_str(obj["value_json"], f"{where}.value_json"),
        original_ai_value_json=_expect_str(obj["original_ai_value_json"], f"{where}.original_ai_value_json"),
        label_zh=_expect_str(obj["label_zh"], f"{where}.label_zh"),
        explanation_zh=_expect_str(obj["explanation_zh"], f"{where}.explanation_zh"),
        confidence=_expect_str(obj["confidence"], f"{where}.confidence"),
        evidence=evidence,
        warning_codes=_expect_str_list(obj["warning_codes"], f"{where}.warning_codes"),
        manually_edited=_expect_bool(obj["manually_edited"], f"{where}.manually_edited"),
    )


def _fields_from_raw(value: object, where: str) -> tuple[ProposalField, ...]:
    if not isinstance(value, list):
        _fail(where, "invalid_type", f"{where} must be a JSON array")
    return tuple(_field_from_raw(item, f"{where}[{index}]") for index, item in enumerate(value))


def _variant_from_raw(raw: Mapping[str, Any], where: str) -> DraftVariant:
    obj = _expect_object(raw, _VARIANT_KEYS, where)
    return DraftVariant(
        variant_id=_expect_str(obj["variant_id"], f"{where}.variant_id"),
        review_name=_expect_str(obj["review_name"], f"{where}.review_name"),
        color_dimension=_dimension_or_null(obj["color_dimension"], f"{where}.color_dimension"),
        size_dimension=_dimension_or_null(obj["size_dimension"], f"{where}.size_dimension"),
        fields=_fields_from_raw(obj["fields"], f"{where}.fields"),
        hero_media_ids=_expect_str_list(obj["hero_media_ids"], f"{where}.hero_media_ids"),
        detail_media_ids=_expect_str_list(obj["detail_media_ids"], f"{where}.detail_media_ids"),
    )


def _style_from_raw(raw: Mapping[str, Any], where: str) -> DraftStyle:
    obj = _expect_object(raw, _STYLE_KEYS, where)
    variants = obj["variants"]
    if not isinstance(variants, list):
        _fail(f"{where}.variants", "invalid_type", "variants must be a JSON array")
    return DraftStyle(
        style_id=_expect_str(obj["style_id"], f"{where}.style_id"),
        name_es=_expect_str(obj["name_es"], f"{where}.name_es"),
        fields=_fields_from_raw(obj["fields"], f"{where}.fields"),
        variants=tuple(_variant_from_raw(item, f"{where}.variants") for item in variants),
    )


def _proposal_from_raw(raw: Mapping[str, Any], where: str) -> ProposalDraft:
    obj = _expect_object_with_optional(raw, _PROPOSAL_KEYS,
                                      _PROPOSAL_OPTIONAL_KEYS, where)
    product_fields = obj["product_fields"]
    styles = obj["styles"]
    if not isinstance(product_fields, list) or not isinstance(styles, list):
        _fail(f"{where}.product_fields", "invalid_type", "product_fields/styles must be JSON arrays")
    return ProposalDraft(
        ai_run_id=_expect_str(obj["ai_run_id"], f"{where}.ai_run_id"),
        product_type_key=_expect_str(obj["product_type_key"], f"{where}.product_type_key"),
        adapter_version=_expect_str(obj["adapter_version"], f"{where}.adapter_version"),
        product_type_candidate=_expect_nullable_str(
            obj.get("product_type_candidate"),
            f"{where}.product_type_candidate"),
        product_type_candidate_label_es=_expect_nullable_str(
            obj.get("product_type_candidate_label_es"),
            f"{where}.product_type_candidate_label_es"),
        product_type_confidence=(
            None if obj.get("product_type_confidence") is None
            else _expect_str(obj["product_type_confidence"],
                             f"{where}.product_type_confidence")
        ),
        product_type_reason=_expect_nullable_str(
            obj.get("product_type_reason"), f"{where}.product_type_reason"),
        product_type_match_status=(
            None if obj.get("product_type_match_status") is None
            else _expect_str(obj["product_type_match_status"],
                             f"{where}.product_type_match_status")
        ),
        field_repair_history_json=_expect_nullable_str(
            obj.get("field_repair_history_json"),
            f"{where}.field_repair_history_json",
        ),
        product_key_candidate=_expect_str(obj["product_key_candidate"], f"{where}.product_key_candidate"),
        name_es=_expect_str(obj["name_es"], f"{where}.name_es"),
        initial_hero_version_name=_expect_str(obj["initial_hero_version_name"], f"{where}.initial_hero_version_name"),
        product_fields=_fields_from_raw(product_fields, f"{where}.product_fields"),
        styles=tuple(_style_from_raw(item, f"{where}.styles") for item in styles),
        unused_media_ids=_expect_str_list(obj["unused_media_ids"], f"{where}.unused_media_ids"),
        warnings=_expect_str_list(obj["warnings"], f"{where}.warnings"),
        errors=_expect_str_list(obj["errors"], f"{where}.errors"),
        generated_at=_iso_to_datetime(obj["generated_at"], f"{where}.generated_at"),
    )


def _audit_from_raw(raw: Mapping[str, Any], where: str) -> AiRunAudit:
    obj = _expect_object(raw, _AUDIT_KEYS, where)
    return AiRunAudit(
        run_id=_expect_str(obj["run_id"], f"{where}.run_id"),
        profile_summary=_expect_str(obj["profile_summary"], f"{where}.profile_summary"),
        status=_expect_str(obj["status"], f"{where}.status"),
        started_at=_iso_to_datetime(obj["started_at"], f"{where}.started_at"),
        finished_at=(
            None if obj["finished_at"] is None else _iso_to_datetime(obj["finished_at"], f"{where}.finished_at")
        ),
        errors=_expect_str_list(obj["errors"], f"{where}.errors"),
        warnings=_expect_str_list(obj["warnings"], f"{where}.warnings"),
        raw_text=_expect_nullable_str(obj["raw_text"], f"{where}.raw_text"),
    )


def _session_from_raw(raw: Mapping[str, Any]) -> IntakeSession:
    doc_keys = frozenset(raw.keys())
    if doc_keys == _SESSION_KEYS:
        legacy = False
    elif doc_keys == _SESSION_KEYS_WITHOUT_RECOVERY:
        legacy = False
    elif doc_keys == _SESSION_KEYS_LEGACY_WITH_RECOVERY:
        legacy = True
    elif doc_keys == _SESSION_KEYS_LEGACY:
        legacy = True
    else:
        _fail("session", "unknown_field", "session contains unknown or missing fields")
    status_raw = raw.get("status")
    if legacy and status_raw in (
        IntakeSessionStatus.APPLYING.value,
        IntakeSessionStatus.APPLIED.value,
    ):
        # 旧 APPLYING/APPLIED 文档缺计划检查点：fail-closed，不猜测补值。
        _fail(
            "session.status",
            "missing_apply_checkpoint",
            "legacy applying/applied sessions lack the frozen apply plan checkpoint",
        )
    obj = dict(raw)
    doc_type = _expect_str(obj["doc_type"], "session.doc_type")
    if doc_type != DOC_TYPE:
        _fail("session.doc_type", "unknown_doc_type", "unknown intake session document type")
    manifest_text = _expect_str(obj["input_manifest_json"], "session.input_manifest_json")
    proposal_raw = obj["proposal"]
    proposal: ProposalDraft | None
    if proposal_raw is None:
        proposal = None
    else:
        proposal = _proposal_from_raw(proposal_raw, "session.proposal")
    audit_raw = obj["ai_run_audit"]
    audit: AiRunAudit | None
    if audit_raw is None:
        audit = None
    else:
        audit = _audit_from_raw(audit_raw, "session.ai_run_audit")
    proposal_audit_raw = obj["proposal_ai_run_audit"]
    proposal_audit: AiRunAudit | None
    if proposal_audit_raw is None:
        proposal_audit = None
    else:
        proposal_audit = _audit_from_raw(proposal_audit_raw, "session.proposal_ai_run_audit")
    return IntakeSession(
        session_id=_expect_str(obj["session_id"], "session.session_id"),
        created_by=_expect_str(obj["created_by"], "session.created_by"),
        status=_expect_str(obj["status"], "session.status"),
        version=_expect_int(obj["version"], "session.version"),
        input_manifest_json=manifest_text.encode("utf-8"),
        proposal=proposal,
        source_revision_id=_expect_nullable_str(obj["source_revision_id"], "session.source_revision_id"),
        ai_run_id=_expect_nullable_str(obj["ai_run_id"], "session.ai_run_id"),
        resume_status=_expect_nullable_str(obj["resume_status"], "session.resume_status"),
        ai_run_audit=audit,
        proposal_ai_run_audit=proposal_audit,
        input_text=_expect_nullable_str(obj["input_text"], "session.input_text"),
        product_key=_expect_nullable_str(obj["product_key"], "session.product_key"),
        revision_id=_expect_nullable_str(obj["revision_id"], "session.revision_id"),
        hero_version_id=_expect_nullable_str(obj.get("hero_version_id"), "session.hero_version_id"),
        apply_plan_sha256=_expect_nullable_str(obj.get("apply_plan_sha256"), "session.apply_plan_sha256"),
        mutation_id=_expect_nullable_str(obj["mutation_id"], "session.mutation_id"),
        apply_idempotency_key=_expect_nullable_str(obj["apply_idempotency_key"], "session.apply_idempotency_key"),
        recovery_of_session_id=_expect_nullable_str(
            obj.get("recovery_of_session_id"), "session.recovery_of_session_id"
        ),
        recovery_of_mutation_id=_expect_nullable_str(
            obj.get("recovery_of_mutation_id"), "session.recovery_of_mutation_id"
        ),
        recovery_of_apply_plan_sha256=_expect_nullable_str(
            obj.get("recovery_of_apply_plan_sha256"),
            "session.recovery_of_apply_plan_sha256",
        ),
        created_at=_iso_to_datetime(obj["created_at"], "session.created_at"),
        updated_at=_iso_to_datetime(obj["updated_at"], "session.updated_at"),
    )


def decode_session(payload: bytes | str) -> IntakeSession:
    """严格解码 canonical JSON Session 文档；任何违规整体拒绝（无半状态）。

    当前 canonical 格式保存完整的 Apply 计划检查点（``hero_version_id`` /
    ``apply_plan_sha256`` 与 ``product_key`` / ``revision_id``）。向前兼容：
    没有这两个键的**旧版**文档只有在状态无需计划检查点（非 APPLYING/APPLIED）
    时才允许解码（键集精确匹配旧版、并按旧版键集做 canonical 逐字节复核）；
    旧 APPLYING/APPLIED 文档缺计划检查点一律 fail-closed，不猜测补值。"""
    if isinstance(payload, bytes):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            _fail("payload", "invalid_utf8", "payload must be UTF-8 encoded JSON")
        original_bytes = payload
    elif isinstance(payload, str):
        text = payload
        original_bytes = payload.encode("utf-8")
    else:
        _fail("payload", "invalid_type", "payload must be bytes or str")

    parsed = _contracts._decode_strict_object(text, field="payload", reject_float=True)
    doc_keys = frozenset(parsed.keys())
    legacy = doc_keys in (_SESSION_KEYS_LEGACY, _SESSION_KEYS_LEGACY_WITH_RECOVERY)
    missing_recovery = doc_keys in (_SESSION_KEYS_WITHOUT_RECOVERY, _SESSION_KEYS_LEGACY)
    session = _session_from_raw(parsed)
    canonical = encode_session(session)
    has_recovery_keys = {
        "recovery_of_session_id",
        "recovery_of_mutation_id",
        "recovery_of_apply_plan_sha256",
    } <= set(parsed)
    if has_recovery_keys and not any(
        (
            session.recovery_of_session_id,
            session.recovery_of_mutation_id,
            session.recovery_of_apply_plan_sha256,
        )
    ):
        # Null association keys are accepted for a transition period while
        # encode_session omits them for byte-compatible old documents.
        canonical_doc = _contracts._decode_strict_object(
            canonical.decode("utf-8"), field="payload", reject_float=True
        )
        canonical_doc.update(
            {
                "recovery_of_session_id": None,
                "recovery_of_mutation_id": None,
                "recovery_of_apply_plan_sha256": None,
            }
        )
        canonical = _contracts._canonical_dumps(canonical_doc).encode("utf-8")
    if missing_recovery:
        # 兼容缺少恢复关联键的旧文档；真正旧版还缺两个计划检查点。
        legacy_doc = _contracts._decode_strict_object(
            canonical.decode("utf-8"), field="payload", reject_float=True
        )
        legacy_doc.pop("recovery_of_session_id", None)
        legacy_doc.pop("recovery_of_mutation_id", None)
        legacy_doc.pop("recovery_of_apply_plan_sha256", None)
        legacy_doc.pop("hero_version_id", None)
        legacy_doc.pop("apply_plan_sha256", None)
        if not legacy:
            # 当前版本的旧文档保留 Apply 检查点，只移除恢复关联键。
            legacy_doc["hero_version_id"] = parsed.get("hero_version_id")
            legacy_doc["apply_plan_sha256"] = parsed.get("apply_plan_sha256")
        canonical = _contracts._canonical_dumps(legacy_doc).encode("utf-8")
    if canonical != original_bytes:
        _fail("payload", "non_canonical", "payload must be canonical JSON")
    return session


# ---------------------------------------------------------------------------
# encode：确定性 canonical 序列化（DTO 构造已保证不变量成立）
# ---------------------------------------------------------------------------


def _time_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _evidence_doc(item: EvidenceItem) -> dict[str, str]:
    return {"evidence_type": item.evidence_type, "source_id": item.source_id, "summary_zh": item.summary_zh}


def _controlled_doc(item: ControlledValue) -> dict[str, str]:
    return {"code": item.code, "label_es": item.label_es}


def _field_doc(field: ProposalField) -> dict[str, Any]:
    return {
        "field_key": field.field_key,
        "value_json": field.value_json,
        "original_ai_value_json": field.original_ai_value_json,
        "label_zh": field.label_zh,
        "explanation_zh": field.explanation_zh,
        "confidence": field.confidence.value,
        "evidence": [_evidence_doc(item) for item in field.evidence],
        "warning_codes": list(field.warning_codes),
        "manually_edited": field.manually_edited,
    }


def _dimension_doc(dimension: ProposalDimension) -> dict[str, Any]:
    return {
        "current": None if dimension.current is None else _controlled_doc(dimension.current),
        "original_ai_value": None if dimension.original_ai_value is None else _controlled_doc(dimension.original_ai_value),
        "confidence": None if dimension.confidence is None else dimension.confidence.value,
        "evidence": [_evidence_doc(item) for item in dimension.evidence],
        "warning_codes": list(dimension.warning_codes),
        "manually_edited": dimension.manually_edited,
    }


def _variant_doc(variant: DraftVariant) -> dict[str, Any]:
    return {
        "variant_id": variant.variant_id,
        "review_name": variant.review_name,
        "color_dimension": None if variant.color_dimension is None else _dimension_doc(variant.color_dimension),
        "size_dimension": None if variant.size_dimension is None else _dimension_doc(variant.size_dimension),
        "fields": [_field_doc(field) for field in variant.fields],
        "hero_media_ids": list(variant.hero_media_ids),
        "detail_media_ids": list(variant.detail_media_ids),
    }


def _style_doc(style: DraftStyle) -> dict[str, Any]:
    return {
        "style_id": style.style_id,
        "name_es": style.name_es,
        "fields": [_field_doc(field) for field in style.fields],
        "variants": [_variant_doc(variant) for variant in style.variants],
    }


def _proposal_doc(proposal: ProposalDraft) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "ai_run_id": proposal.ai_run_id,
        "product_type_key": proposal.product_type_key,
        "adapter_version": proposal.adapter_version,
        "product_key_candidate": proposal.product_key_candidate,
        "name_es": proposal.name_es,
        "initial_hero_version_name": proposal.initial_hero_version_name,
        "generated_at": _time_iso(proposal.generated_at),
        "unused_media_ids": list(proposal.unused_media_ids),
        "warnings": list(proposal.warnings),
        "errors": list(proposal.errors),
        "product_fields": [_field_doc(field) for field in proposal.product_fields],
        "styles": [_style_doc(style) for style in proposal.styles],
    }
    # AI 新类目候选（可选）：无值时不写键（旧文档逐字节兼容）。
    if proposal.product_type_candidate is not None:
        doc["product_type_candidate"] = proposal.product_type_candidate
    if proposal.product_type_candidate_label_es is not None:
        doc["product_type_candidate_label_es"] = \
            proposal.product_type_candidate_label_es
    if proposal.product_type_confidence is not None:
        doc["product_type_confidence"] = proposal.product_type_confidence.value
    if proposal.product_type_reason is not None:
        doc["product_type_reason"] = proposal.product_type_reason
    if proposal.product_type_match_status is not None:
        doc["product_type_match_status"] = proposal.product_type_match_status.value
    if proposal.field_repair_history_json is not None:
        doc["field_repair_history_json"] = proposal.field_repair_history_json
    return doc


def _audit_doc(audit: AiRunAudit) -> dict[str, Any]:
    return {
        "run_id": audit.run_id,
        "profile_summary": audit.profile_summary,
        "status": audit.status.value,
        "started_at": _time_iso(audit.started_at),
        "finished_at": None if audit.finished_at is None else _time_iso(audit.finished_at),
        "errors": list(audit.errors),
        "warnings": list(audit.warnings),
        "raw_text": audit.raw_text,
    }


def _session_doc(session: IntakeSession) -> dict[str, Any]:
    proposal_doc: dict[str, Any] | None = None if session.proposal is None else _proposal_doc(session.proposal)
    audit_doc: dict[str, Any] | None = None if session.ai_run_audit is None else _audit_doc(session.ai_run_audit)
    proposal_audit_doc: dict[str, Any] | None = (
        None if session.proposal_ai_run_audit is None else _audit_doc(session.proposal_ai_run_audit)
    )
    doc: dict[str, Any] = {
        "doc_type": DOC_TYPE,
        "session_id": session.session_id,
        "created_by": session.created_by,
        "status": session.status.value,
        "version": session.version,
        "input_manifest_json": session.input_manifest_json.decode("utf-8"),
        "source_revision_id": session.source_revision_id,
        "ai_run_id": session.ai_run_id,
        "resume_status": None if session.resume_status is None else session.resume_status.value,
        "product_key": session.product_key,
        "revision_id": session.revision_id,
        "hero_version_id": session.hero_version_id,
        "apply_plan_sha256": session.apply_plan_sha256,
        "mutation_id": session.mutation_id,
        "apply_idempotency_key": session.apply_idempotency_key,
        "created_at": _time_iso(session.created_at),
        "updated_at": _time_iso(session.updated_at),
        "input_text": session.input_text,
        "ai_run_audit": audit_doc,
        "proposal_ai_run_audit": proposal_audit_doc,
        "proposal": proposal_doc,
    }
    if any(
        (
            session.recovery_of_session_id,
            session.recovery_of_mutation_id,
            session.recovery_of_apply_plan_sha256,
        )
    ):
        doc.update(
            {
                "recovery_of_session_id": session.recovery_of_session_id,
                "recovery_of_mutation_id": session.recovery_of_mutation_id,
                "recovery_of_apply_plan_sha256": session.recovery_of_apply_plan_sha256,
            }
        )
    return doc


def encode_session(session: IntakeSession) -> bytes:
    """确定性 canonical JSON（键排序、紧凑、UTF-8 原样；数组顺序保留）。"""
    if not isinstance(session, IntakeSession):
        _fail("session", "invalid_type", "session must be an IntakeSession")
    doc = _session_doc(session)
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8")


__all__ = ["encode_session", "decode_session", "canonical_object_text"]
