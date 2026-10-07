"""Intake 审核编辑状态机（S3-03A；细化合同 §4 + 任务合同第 4/5 点）。

纯 Application（标准库 + 已冻结 ``application.contracts`` + 同包
``contracts`` / ``codec``），**不含** AI 编排 / Repository 实现 / Apply /
SQLite / Web / Worker。本模块提供：

- ``create_intake_session``：创建 DRAFT Session（version 0）。
- AI Run 生命周期：``start_ai_run`` / ``finish_ai_run_success`` /
  ``finish_ai_run_failed`` / ``cancel_ai_run``。每次运行携带**最小 AI Run 审计**
  （run_id / 冻结 Profile 摘要 / 终态 / 起止时间 / errors·warnings / 模型
  raw_text；不含 credential/secret；raw_text 与 input_text 属内部值，不入正式
  Revision / 公开错误 / 普通日志）。运行中禁止任何编辑；失败/取消保留旧 Proposal
  并精确回到运行前状态（DRAFT / REVIEW / NEEDS_REGENERATION）；
  **只有**成功且携带完整新 ``ProposalDraft``（调用方已先经 S3-02/S3-03
  转换与 Schema 校验）才整体替换旧稿；``run_id`` 与当前 ``ai_run_id`` 不匹配
  的迟到结果一律拒绝（``stale_ai_run_result``）。
- 编辑操作（状态 ∈ {REVIEW, NEEDS_REGENERATION}，全部不可变、无半状态）：
  商品名 / key 候选 / 初始主图版本名 / 任意字段人工编辑（保留 AI 原始建议并
  标记 ``manually_edited``）；Style 增删改；Variant 增删改、Style 间移动；
  媒体绑定/解绑/顺序移动（含 unused）；显式合并（字段/维度冲突不猜测、稳定
  报错）与拆分（只移动显式媒体，不复制隐含事实）；``switch_product_type``
  （清空类型字段与维度、进入 NEEDS_REGENERATION、禁止 Apply）；
  ``refresh_validation``（由确定性校验器刷新 Proposal 级问题码）。
- Apply 生命周期：``begin_apply``（仅 REVIEW 且 Proposal Error 为零，显式接收
  ``product_key`` / ``revision_id`` / ``hero_version_id`` /
  ``apply_plan_sha256`` 与 ``mutation_id`` / ``idempotency_key``，在进入
  APPLYING 的**同一次** version+1 变更中固定为 Apply 计划身份 + 恢复身份，
  使 Product pending 落库前的崩溃重试只能重建同一计划）、``mark_applied``
  （APPLYING → APPLIED；只接受与已固定 plan 身份完全一致的
  product_key/revision_id，**不得替换**计划身份或 mutation_id；只永久保留
  最终 Apply 对应 Proposal 来源 SUCCESS 审计 —— 重新生成失败不会覆盖它）、
  ``clear_input_text``（APPLIED 后清空临时 input_text）、
  ``abandon_session``（清理最近 Run 审计，保留来源审计）。
  AI_RUNNING / APPLYING / APPLIED / ABANDONED 后一切编辑与再次生命周期变更
  均 fail-closed。
- ``diagnose_structure``：只读、确定性的结构诊断（媒体覆盖），供 UI/测试使用，
  不写入 Proposal 持久化的问题码。

错误约定：状态/生命周期违规抛 ``InvalidStateError``；未知 Style / Variant /
媒体 / 字段抛 ``NotFoundError``；重复/冲突（重复 id、角色重复、合并字段冲突）
抛 ``ConflictError``；参数不合法抛 ``InvalidArgumentError``。公开错误 details
只含稳定 ``reason`` 与稳定机器值，绝不回显用户输入、正文、repr 或路径。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, utc_now
from core.v2 import normalize_display_name
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)

from .contracts import (
    AiRunAudit,
    AiRunAuditStatus,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    FieldScope,
    IntakeSession,
    IntakeSessionStatus,
    MediaRole,
    ProposalDraft,
    ProposalDimension,
    ProposalField,
    ProductTypeMatchStatus,
    _clean_kebab,
    _clean_machine,
    _clean_opaque,
    _coerce_enum,
    _validate_canonical_object_text,
)

_EDITABLE_STATUSES = frozenset(
    {IntakeSessionStatus.REVIEW, IntakeSessionStatus.NEEDS_REGENERATION}
)
_RUN_START_STATUSES = frozenset(
    {IntakeSessionStatus.DRAFT, IntakeSessionStatus.REVIEW, IntakeSessionStatus.NEEDS_REGENERATION}
)
_ABANDONABLE_STATUSES = frozenset(
    {IntakeSessionStatus.DRAFT, IntakeSessionStatus.REVIEW, IntakeSessionStatus.NEEDS_REGENERATION}
)
_MANUAL_PROPOSAL_STATUSES = frozenset({IntakeSessionStatus.DRAFT})
_BINDABLE_ROLES = frozenset({MediaRole.HERO, MediaRole.DETAIL})
MEDIA_COVERAGE_DIAGNOSTIC_CODES = frozenset({
    "variant_missing_hero_media",
    "variant_missing_detail_media",
})


def _invalid_state(message: str, *, reason: str) -> InvalidStateError:
    return InvalidStateError(message, details={"reason": reason})


def _not_found(message: str, *, reason: str) -> NotFoundError:
    return NotFoundError(message, details={"reason": reason})


def _conflict(message: str, *, reason: str, extra: dict[str, Any] | None = None) -> ConflictError:
    details: dict[str, Any] = {"reason": reason}
    if extra:
        details.update(extra)
    return ConflictError(message, details=details)


def _resolve_at(at: object | None) -> datetime:
    """规范化操作时间：None → 当前 UTC；否则必须为 timezone-aware。"""
    if at is None:
        return utc_now()
    if not isinstance(at, datetime):
        raise InvalidArgumentError("invalid operation time", details={"field": "at", "reason": "invalid_type"})
    try:
        ensured = ensure_aware_datetime(at, field="at")
    except (TypeError, ValueError):
        raise InvalidArgumentError(
            "invalid operation time", details={"field": "at", "reason": "invalid_datetime"}
        ) from None
    return ensured.astimezone(timezone.utc)


def _clean_id(value: object, field: str) -> str:
    """style/variant/media/run id 的统一不透明 token 校验。"""
    return _clean_opaque(value, field=field)


# ---------------------------------------------------------------------------
# 会话 / Proposal 重建与查找
# ---------------------------------------------------------------------------


def _rebuild(session: IntakeSession, *, at: object | None = None, **fields: object) -> IntakeSession:
    """每次操作返回 version+1、updated_at 刷新的全新 Session（不可变）。"""
    updated = _resolve_at(at)
    if updated < session.updated_at:
        raise InvalidArgumentError(
            "operation time must not be earlier than the session updated_at",
            details={"reason": "time_not_monotonic"},
        )
    kwargs: dict[str, object] = {
        "session_id": session.session_id,
        "created_by": session.created_by,
        "input_manifest_json": session.input_manifest_json,
        "status": session.status,
        "version": session.version + 1,
        "proposal": session.proposal,
        "source_revision_id": session.source_revision_id,
        "ai_run_id": session.ai_run_id,
        "resume_status": session.resume_status,
        "ai_run_audit": session.ai_run_audit,
        "proposal_ai_run_audit": session.proposal_ai_run_audit,
        "input_text": session.input_text,
        "product_key": session.product_key,
        "revision_id": session.revision_id,
        "hero_version_id": session.hero_version_id,
        "apply_plan_sha256": session.apply_plan_sha256,
        "mutation_id": session.mutation_id,
        "apply_idempotency_key": session.apply_idempotency_key,
        "recovery_of_session_id": session.recovery_of_session_id,
        "recovery_of_mutation_id": session.recovery_of_mutation_id,
        "recovery_of_apply_plan_sha256": session.recovery_of_apply_plan_sha256,
        "created_at": session.created_at,
        "updated_at": updated,
    }
    kwargs.update(fields)
    return IntakeSession(**kwargs)


def _require_status(session: IntakeSession, allowed: frozenset[IntakeSessionStatus], *, message: str, reason: str) -> None:
    if session.status not in allowed:
        raise _invalid_state(message, reason=reason)


def _require_editable(session: IntakeSession) -> None:
    _require_status(
        session,
        _EDITABLE_STATUSES,
        message="edits require a reviewable proposal (REVIEW or NEEDS_REGENERATION)",
        reason="invalid_status",
    )


def _proposal_of(session: IntakeSession) -> ProposalDraft:
    if session.proposal is None:
        raise _invalid_state("session has no proposal", reason="invalid_status")
    return session.proposal


def _find_style(proposal: ProposalDraft, style_id: str) -> tuple[int, DraftStyle]:
    for index, style in enumerate(proposal.styles):
        if style.style_id == style_id:
            return index, style
    raise _not_found("style not found in proposal", reason="unknown_style")


def _find_variant(proposal: ProposalDraft, variant_id: str) -> tuple[int, int, DraftStyle, DraftVariant]:
    for style_index, style in enumerate(proposal.styles):
        for variant_index, variant in enumerate(style.variants):
            if variant.variant_id == variant_id:
                return style_index, variant_index, style, variant
    raise _not_found("variant not found in proposal", reason="unknown_variant")


def _all_variant_ids(proposal: ProposalDraft) -> set[str]:
    return {variant.variant_id for style in proposal.styles for variant in style.variants}


def _variant_count(proposal: ProposalDraft) -> int:
    return sum(len(style.variants) for style in proposal.styles)


def _bound_media_ids(styles: tuple[DraftStyle, ...]) -> set[str]:
    bound: set[str] = set()
    for style in styles:
        for variant in style.variants:
            bound.update(variant.hero_media_ids)
            bound.update(variant.detail_media_ids)
    return bound


def _clean_media_ids(value: object, *, field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvalidArgumentError(
            "media_ids must be a sequence",
            details={"field": field, "reason": "invalid_type"},
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in value:
        media_id = _clean_id(item, "media_id")
        if media_id not in seen:
            seen.add(media_id)
            cleaned.append(media_id)
    if not cleaned:
        raise InvalidArgumentError(
            "media_ids must not be empty",
            details={"field": field, "reason": "empty"},
        )
    return tuple(cleaned)


def _replace_item(items: tuple, index: int, replacement: Any) -> tuple:
    return items[:index] + (replacement,) + items[index + 1 :]


def _copy_proposal(proposal: ProposalDraft, **overrides: object) -> ProposalDraft:
    """Proposal 重建：默认**穷举复制全部字段**（含可选 AI 新类目候选）。

    用 ``dataclasses.replace`` 而非手写字段清单：手写清单每遇新字段就必须同步，
    否则审核编辑 / 校验刷新会静默丢弃新字段（曾经丢掉
    ``product_type_candidate`` / ``product_type_candidate_label_es``）。
    ``overrides`` 仍按显式参数覆盖。
    """
    return replace(proposal, **overrides)


def _copy_style(style: DraftStyle, **overrides: object) -> DraftStyle:
    kwargs: dict[str, object] = {
        "style_id": style.style_id,
        "name_es": style.name_es,
        "fields": style.fields,
        "variants": style.variants,
    }
    kwargs.update(overrides)
    return DraftStyle(**kwargs)


def _copy_variant(variant: DraftVariant, **overrides: object) -> DraftVariant:
    kwargs: dict[str, object] = {
        "variant_id": variant.variant_id,
        "review_name": variant.review_name,
        "color_dimension": variant.color_dimension,
        "size_dimension": variant.size_dimension,
        "fields": variant.fields,
        "hero_media_ids": variant.hero_media_ids,
        "detail_media_ids": variant.detail_media_ids,
    }
    kwargs.update(overrides)
    return DraftVariant(**kwargs)


def _copy_field(field: ProposalField, **overrides: object) -> ProposalField:
    kwargs: dict[str, object] = {
        "field_key": field.field_key,
        "value_json": field.value_json,
        "original_ai_value_json": field.original_ai_value_json,
        "label_zh": field.label_zh,
        "explanation_zh": field.explanation_zh,
        "confidence": field.confidence,
        "evidence": field.evidence,
        "warning_codes": field.warning_codes,
        "manually_edited": field.manually_edited,
    }
    kwargs.update(overrides)
    return ProposalField(**kwargs)


def _orphaned_media(styles_after: tuple[DraftStyle, ...], removed_variants: list[DraftVariant]) -> tuple[str, ...]:
    """被删除 Variant 中、删除后不再被任何 Variant 绑定的媒体（按确定性顺序，去重）。"""
    remaining_bound = _bound_media_ids(styles_after)
    orphans: list[str] = []
    for variant in removed_variants:
        for media_id in variant.hero_media_ids:
            if media_id not in remaining_bound:
                orphans.append(media_id)
                remaining_bound.add(media_id)
        for media_id in variant.detail_media_ids:
            if media_id not in remaining_bound:
                orphans.append(media_id)
                remaining_bound.add(media_id)
    return tuple(orphans)


def _unused_appended(unused: tuple[str, ...], orphans: tuple[str, ...]) -> tuple[str, ...]:
    return unused + tuple(media_id for media_id in orphans if media_id not in unused)


# ---------------------------------------------------------------------------
# 创建 / AI Run 生命周期
# ---------------------------------------------------------------------------


def create_intake_session(
    *,
    session_id: object,
    created_by: object,
    input_manifest_json: object,
    source_revision_id: object = None,
    input_text: object = None,
    at: object = None,
) -> IntakeSession:
    """创建 DRAFT Session（version 0；created_at == updated_at == at）。

    ``input_text`` 为可选**临时**原始自然语言输入：不进入正式 Revision，
    仅随 Session 保存，供 AI 调用方使用；APPLIED 后可经 ``clear_input_text``
    清空。
    """
    resolved = _resolve_at(at)
    return IntakeSession(
        session_id=session_id,
        created_by=created_by,
        input_manifest_json=input_manifest_json,
        source_revision_id=source_revision_id,
        input_text=input_text,
        created_at=resolved,
        updated_at=resolved,
    )


def start_ai_run(
    session: IntakeSession,
    *,
    run_id: object,
    profile_summary: object,
    at: object = None,
) -> IntakeSession:
    """从 DRAFT / REVIEW / NEEDS_REGENERATION 启动一次 AI Run。

    状态进入 AI_RUNNING，记录 ``ai_run_id`` 与 ``resume_status``（运行前状态，
    供失败/取消时精确返回）；同时创建 **RUNNING 最小审计**（``run_id`` +
    冻结 ``profile_summary`` + 开始时间）。``profile_summary`` 必须为
    canonical JSON object 文本且只含 ``PROFILE_SUMMARY_KEYS`` 白名单键（不含
    credential/secret）。旧 Proposal 原样保留，运行期间禁止任何编辑；再次启动
    会以新审计替换旧审计（每 Session 至多保留一份当前/最近 Run 审计）。
    """
    _require_status(
        session,
        _RUN_START_STATUSES,
        message="ai runs can only start from DRAFT, REVIEW or NEEDS_REGENERATION",
        reason="invalid_status",
    )
    cleaned_run = _clean_id(run_id, "run_id")
    resolved = _resolve_at(at)
    running_audit = AiRunAudit(
        run_id=cleaned_run,
        profile_summary=profile_summary,
        status=AiRunAuditStatus.RUNNING,
        started_at=resolved,
    )
    return _rebuild(
        session,
        at=resolved,
        status=IntakeSessionStatus.AI_RUNNING,
        ai_run_id=cleaned_run,
        resume_status=session.status,
        ai_run_audit=running_audit,
    )


def _complete_ai_run(
    session: IntakeSession,
    *,
    run_id: object,
    at: object | None,
    status: AiRunAuditStatus,
    errors: object = (),
    warnings: object = (),
    raw_text: object = None,
    finished_at: object = None,
) -> IntakeSession:
    """失败/取消公共路径：校验当前 run 后把 RUNNING 审计补全为终态审计。

    保留旧 Proposal 与运行前状态；迟到结果（run_id 不匹配或已不在运行态）拒绝，
    不产生任何半状态。
    """
    if session.status is not IntakeSessionStatus.AI_RUNNING:
        raise _invalid_state("session is not running an ai job", reason="not_ai_running")
    if _clean_id(run_id, "run_id") != session.ai_run_id:
        raise _invalid_state("ai run result is stale (run_id mismatch)", reason="stale_ai_run_result")
    running = session.ai_run_audit
    if running is None or running.status is not AiRunAuditStatus.RUNNING:
        raise _invalid_state("running session lost its running audit", reason="invalid_status")
    finished = _resolve_at(finished_at) if finished_at is not None else _resolve_at(at)
    completed_audit = AiRunAudit(
        run_id=running.run_id,
        profile_summary=running.profile_summary,
        status=status,
        started_at=running.started_at,
        finished_at=finished,
        errors=errors,
        warnings=warnings,
        raw_text=raw_text,
    )
    if session.resume_status is None:  # AI_RUNNING 构造不变量保证非 None
        raise _invalid_state("running session lost its resume status", reason="invalid_status")
    return _rebuild(
        session,
        at=at,
        status=session.resume_status,
        ai_run_id=None,
        resume_status=None,
        ai_run_audit=completed_audit,
        proposal=session.proposal,  # 失败/取消保留旧 Proposal（首次运行为 None）
    )


def finish_ai_run_failed(
    session: IntakeSession,
    *,
    run_id: object,
    errors: object = (),
    warnings: object = (),
    raw_text: object = None,
    finished_at: object = None,
    at: object = None,
) -> IntakeSession:
    """AI Run 失败：保留旧 Proposal，回到运行前状态，记录 FAILED 审计。

    ``errors``/``warnings``/``raw_text``/``finished_at`` 来自调用方（S3-03D 从
    ``AiRunResult`` 提取稳定 code 与原始文本）；未提供时审计相应为空（最小审计
    仍含 run_id/摘要/终态/起止时间）。
    """
    return _complete_ai_run(
        session,
        run_id=run_id,
        at=at,
        status=AiRunAuditStatus.FAILED,
        errors=errors,
        warnings=warnings,
        raw_text=raw_text,
        finished_at=finished_at,
    )


def cancel_ai_run(session: IntakeSession, *, run_id: object, at: object = None) -> IntakeSession:
    """用户取消：语义与失败一致（保留旧稿、丢弃迟到结果），记录 CANCELLED 审计。"""
    return _complete_ai_run(
        session,
        run_id=run_id,
        at=at,
        status=AiRunAuditStatus.CANCELLED,
    )


def finish_ai_run_success(
    session: IntakeSession,
    *,
    run_id: object,
    proposal: object,
    raw_text: object = None,
    warnings: object = (),
    finished_at: object = None,
    at: object = None,
) -> IntakeSession:
    """AI Run 成功：**整体替换**当前审核稿并进入 REVIEW，记录 SUCCESS 审计。

    只接受当前运行（``run_id == session.ai_run_id``）且
    ``proposal.ai_run_id`` 与该 run 一致的完整 ``ProposalDraft``（调用方须
    先完成 S3-02 Schema 校验与确定性转换，本层不再重复 schema 校验）。
    成功审计 errors 恒为空；``raw_text``/``warnings`` 属内部审计值，不进入
    公开输出。任何失败抛稳定错误，不产生半状态。
    """
    if session.status is not IntakeSessionStatus.AI_RUNNING:
        raise _invalid_state("session is not running an ai job", reason="not_ai_running")
    provided_run = _clean_id(run_id, "run_id")
    if provided_run != session.ai_run_id:
        raise _invalid_state("ai run result is stale (run_id mismatch)", reason="stale_ai_run_result")
    if not isinstance(proposal, ProposalDraft):
        raise InvalidArgumentError(
            "proposal must be a ProposalDraft", details={"field": "proposal", "reason": "invalid_type"}
        )
    if proposal.ai_run_id != provided_run:
        raise InvalidArgumentError(
            "proposal ai_run_id must match the completed run",
            details={"field": "proposal", "reason": "ai_run_id_mismatch"},
        )
    running = session.ai_run_audit
    if running is None or running.status is not AiRunAuditStatus.RUNNING:
        raise _invalid_state("running session lost its running audit", reason="invalid_status")
    finished = _resolve_at(finished_at) if finished_at is not None else _resolve_at(at)
    completed_audit = AiRunAudit(
        run_id=running.run_id,
        profile_summary=running.profile_summary,
        status=AiRunAuditStatus.SUCCESS,
        started_at=running.started_at,
        finished_at=finished,
        errors=(),
        warnings=warnings,
        raw_text=raw_text,
    )
    return _rebuild(
        session,
        at=at,
        status=IntakeSessionStatus.REVIEW,
        proposal=proposal,
        ai_run_id=None,
        resume_status=None,
        ai_run_audit=completed_audit,
        proposal_ai_run_audit=completed_audit,
    )


def create_manual_proposal(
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
    at: object = None,
) -> IntakeSession:
    """从用户提供的真实名称创建人工 Proposal，不调用模型。"""
    _require_status(
        session,
        _MANUAL_PROPOSAL_STATUSES,
        message="manual proposal creation is unavailable in the current session state",
        reason="invalid_status",
    )
    resolved = _resolve_at(at)
    from .manual import build_manual_proposal

    proposal, audit = build_manual_proposal(
        session,
        manual_run_id=_clean_id(manual_run_id, "manual_run_id"),
        product_types=product_types,
        product_type_key=product_type_key,
        adapter_version=adapter_version,
        name_es=name_es,
        product_key_candidate=product_key_candidate,
        style_name=style_name,
        variant_name=variant_name,
        at=resolved,
    )
    return _rebuild(
        session,
        at=resolved,
        status=IntakeSessionStatus.REVIEW,
        proposal=proposal,
        ai_run_id=None,
        resume_status=None,
        ai_run_audit=session.ai_run_audit or audit,
        proposal_ai_run_audit=audit,
    )


def recover_manual_proposal(
    session: IntakeSession,
    *,
    manual_run_id: object,
    product_types: object,
    type_resolver: object,
    at: object = None,
) -> IntakeSession:
    """恢复失败/取消 AI 审计中的 raw；原失败审计仍保留为 ``ai_run_audit``。"""
    _require_status(
        session,
        _MANUAL_PROPOSAL_STATUSES,
        message="manual recovery is unavailable in the current session state",
        reason="invalid_status",
    )
    resolved = _resolve_at(at)
    from .manual import recover_proposal

    proposal, manual_audit_value = recover_proposal(
        session,
        manual_run_id=_clean_id(manual_run_id, "manual_run_id"),
        product_types=product_types,
        type_resolver=type_resolver,
        at=resolved,
    )
    # ai_run_audit intentionally remains the failed/cancelled AI audit (including
    # raw_text); proposal_ai_run_audit identifies the manual source separately.
    return _rebuild(
        session,
        at=resolved,
        status=IntakeSessionStatus.REVIEW,
        proposal=proposal,
        ai_run_id=None,
        resume_status=None,
        proposal_ai_run_audit=manual_audit_value,
    )


# ---------------------------------------------------------------------------
# 通用编辑（名称 / key 候选 / 主图版本名 / 字段人工编辑）
# ---------------------------------------------------------------------------


def edit_product_name(session: IntakeSession, *, name_es: object, at: object = None) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    return _rebuild(session, at=at, proposal=_copy_proposal(proposal, name_es=name_es))


def edit_product_key_candidate(session: IntakeSession, *, product_key_candidate: object, at: object = None) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    return _rebuild(session, at=at, proposal=_copy_proposal(proposal, product_key_candidate=product_key_candidate))


def edit_initial_hero_version_name(session: IntakeSession, *, initial_hero_version_name: object, at: object = None) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    return _rebuild(session, at=at, proposal=_copy_proposal(proposal, initial_hero_version_name=initial_hero_version_name))


def _find_field(fields: tuple[ProposalField, ...], field_key: str) -> tuple[int, ProposalField]:
    for index, field in enumerate(fields):
        if field.field_key == field_key:
            return index, field
    raise _not_found("field not found in the container", reason="field_not_found")


def edit_field(
    session: IntakeSession,
    *,
    field_key: object,
    value_json: object,
    scope: object,
    style_id: object = None,
    variant_id: object = None,
    at: object = None,
) -> IntakeSession:
    """人工编辑任意建议字段：只改 ``value_json`` 并标记 ``manually_edited=true``，
    保留 ``original_ai_value_json`` 及 label/explanation/evidence/confidence。"""
    _require_editable(session)
    proposal = _proposal_of(session)
    key = _clean_machine(field_key, field="field_key")
    new_value = _validate_canonical_object_text(value_json, field="value_json")
    normalized_scope = _coerce_enum(FieldScope, scope, field="scope")

    def edited_container(fields: tuple[ProposalField, ...]) -> tuple[ProposalField, ...]:
        index, field = _find_field(fields, key)
        return _replace_item(fields, index, _copy_field(field, value_json=new_value, manually_edited=True))

    if normalized_scope is FieldScope.PRODUCT:
        if style_id is not None or variant_id is not None:
            raise InvalidArgumentError(
                "product scope must not carry style/variant ids",
                details={"reason": "invalid_scope_refs"},
            )
        return _rebuild(
            session, at=at, proposal=_copy_proposal(proposal, product_fields=edited_container(proposal.product_fields))
        )

    if normalized_scope is FieldScope.STYLE:
        if style_id is None or variant_id is not None:
            raise InvalidArgumentError(
                "style scope requires style_id without variant_id",
                details={"reason": "invalid_scope_refs"},
            )
        style_index, style = _find_style(proposal, _clean_id(style_id, "style_id"))
        new_style = _copy_style(style, fields=edited_container(style.fields))
        return _rebuild(
            session,
            at=at,
            proposal=_copy_proposal(
                proposal, styles=_replace_item(proposal.styles, style_index, new_style)
            ),
        )

    # VARIANT scope
    if variant_id is None or style_id is not None:
        raise InvalidArgumentError(
            "variant scope requires variant_id without style_id",
            details={"reason": "invalid_scope_refs"},
        )
    style_index, variant_index, style, variant = _find_variant(proposal, _clean_id(variant_id, "variant_id"))
    new_variant = _copy_variant(variant, fields=edited_container(variant.fields))
    new_style = _copy_style(style, variants=_replace_item(style.variants, variant_index, new_variant))
    return _rebuild(
        session,
        at=at,
        proposal=_copy_proposal(proposal, styles=_replace_item(proposal.styles, style_index, new_style)),
    )


# ---------------------------------------------------------------------------
# 维度人工编辑（唯一 color/size 选择；Codex follow-up #3）
# ---------------------------------------------------------------------------


def _edited_dimension(old: ProposalDimension | None, current: object) -> ProposalDimension:
    if current is not None and not isinstance(current, ControlledValue):
        raise InvalidArgumentError(
            "current must be a ControlledValue or None",
            details={"field": "current", "reason": "invalid_type"},
        )
    unchanged = (old is None and current is None) or (old is not None and old.current == current)
    if unchanged:
        raise InvalidArgumentError(
            "dimension value is already set to this choice", details={"reason": "dimension_unchanged"}
        )
    if old is None:
        # 人工从“不适用”显式设置值：无 AI 原建议（original/confidence 为 None）
        return ProposalDimension(current=current, original_ai_value=None, confidence=None, manually_edited=True)
    return _copy_dimension(old, current=current, manually_edited=True)


def _edit_variant_dimension(
    session: IntakeSession, *, variant_id: object, attr: str, current: object, at: object | None
) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    style_index, variant_index, style, variant = _find_variant(proposal, _clean_id(variant_id, "variant_id"))
    new_dimension = _edited_dimension(getattr(variant, attr), current)
    new_variant = _copy_variant(variant, **{attr: new_dimension})
    new_style = _copy_style(style, variants=_replace_item(style.variants, variant_index, new_variant))
    return _styles_with(session, _replace_item(proposal.styles, style_index, new_style), at=at)


def edit_variant_color(session: IntakeSession, *, variant_id: object, current: object, at: object = None) -> IntakeSession:
    """人工编辑 Variant 的 color 维度：只改 ``current``（ControlledValue | None；
    None = 设为不适用）并标记 ``manually_edited=true``，保留 AI 原建议。"""
    return _edit_variant_dimension(session, variant_id=variant_id, attr="color_dimension", current=current, at=at)


def edit_variant_size(session: IntakeSession, *, variant_id: object, current: object, at: object = None) -> IntakeSession:
    """人工编辑 Variant 的 size 维度（语义同 ``edit_variant_color``）。"""
    return _edit_variant_dimension(session, variant_id=variant_id, attr="size_dimension", current=current, at=at)


# ---------------------------------------------------------------------------
# Style / Variant 结构编辑
# ---------------------------------------------------------------------------


def _styles_with(session: IntakeSession, styles: tuple[DraftStyle, ...], *, at: object | None) -> IntakeSession:
    proposal = _proposal_of(session)
    return _rebuild(session, at=at, proposal=_copy_proposal(proposal, styles=styles))


def _ensure_style_name_available(
    styles: tuple[DraftStyle, ...], name: object, *, exclude_style_id: str | None = None
) -> None:
    key = normalize_display_name(name, field="name_es")
    if any(style.style_id != exclude_style_id and normalize_display_name(style.name_es) == key for style in styles):
        raise _conflict("a style with this name already exists", reason="duplicate_style_name")


def _ensure_variant_name_available(
    style: DraftStyle, name: object, *, exclude_variant_id: str | None = None
) -> None:
    key = normalize_display_name(name, field="review_name")
    if any(variant.variant_id != exclude_variant_id and normalize_display_name(variant.review_name) == key for variant in style.variants):
        raise _conflict("a variant with this name already exists in the style", reason="duplicate_variant_name")


def create_style(session: IntakeSession, *, style_id: object, name_es: object, at: object = None) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    cleaned_id = _clean_id(style_id, "style_id")
    if any(style.style_id == cleaned_id for style in proposal.styles):
        raise _conflict("a style with this id already exists", reason="duplicate_style_id")
    _ensure_style_name_available(proposal.styles, name_es)
    new_style = DraftStyle(style_id=cleaned_id, name_es=name_es)
    return _styles_with(session, proposal.styles + (new_style,), at=at)


def rename_style(session: IntakeSession, *, style_id: object, name_es: object, at: object = None) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    index, style = _find_style(proposal, _clean_id(style_id, "style_id"))
    _ensure_style_name_available(proposal.styles, name_es, exclude_style_id=style.style_id)
    return _styles_with(session, _replace_item(proposal.styles, index, _copy_style(style, name_es=name_es)), at=at)


def delete_style(session: IntakeSession, *, style_id: object, at: object = None) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    index, style = _find_style(proposal, _clean_id(style_id, "style_id"))
    if len(proposal.styles) == 1:
        raise _invalid_state("a proposal must keep at least one style", reason="requires_style")
    styles_after = proposal.styles[:index] + proposal.styles[index + 1 :]
    if sum(len(item.variants) for item in styles_after) == 0:
        raise _invalid_state("a proposal must keep at least one variant", reason="requires_variant")
    orphans = _orphaned_media(styles_after, list(style.variants))
    new_proposal = _copy_proposal(
        proposal,
        styles=styles_after,
        unused_media_ids=_unused_appended(proposal.unused_media_ids, orphans),
    )
    return _rebuild(session, at=at, proposal=new_proposal)


def create_variant(
    session: IntakeSession,
    *,
    style_id: object,
    variant_id: object,
    review_name: object,
    media_ids: object = (),
    at: object = None,
) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    style_index, style = _find_style(proposal, _clean_id(style_id, "style_id"))
    cleaned_id = _clean_id(variant_id, "variant_id")
    if cleaned_id in _all_variant_ids(proposal):
        raise _conflict("a variant with this id already exists", reason="duplicate_variant_id")
    _ensure_variant_name_available(style, review_name)
    selected_media = () if media_ids == () else _clean_media_ids(media_ids, field="media_ids")
    known_media = _bound_media_ids(proposal.styles) | set(proposal.unused_media_ids)
    if any(media_id not in known_media for media_id in selected_media):
        raise _not_found("media is not available in this intake session", reason="media_not_found")
    new_variant = DraftVariant(
        variant_id=cleaned_id,
        review_name=review_name,
        hero_media_ids=selected_media[:1],
        detail_media_ids=selected_media,
    )
    new_style = _copy_style(style, variants=style.variants + (new_variant,))
    updated_proposal = _copy_proposal(
        proposal,
        styles=_replace_item(proposal.styles, style_index, new_style),
        unused_media_ids=tuple(media_id for media_id in proposal.unused_media_ids if media_id not in selected_media),
    )
    return _rebuild(session, at=at, proposal=updated_proposal)


def rename_variant(session: IntakeSession, *, variant_id: object, review_name: object, at: object = None) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    style_index, variant_index, style, variant = _find_variant(proposal, _clean_id(variant_id, "variant_id"))
    _ensure_variant_name_available(style, review_name, exclude_variant_id=variant.variant_id)
    new_style = _copy_style(
        style, variants=_replace_item(style.variants, variant_index, _copy_variant(variant, review_name=review_name))
    )
    return _styles_with(session, _replace_item(proposal.styles, style_index, new_style), at=at)


def delete_variant(session: IntakeSession, *, variant_id: object, at: object = None) -> IntakeSession:
    _require_editable(session)
    proposal = _proposal_of(session)
    style_index, variant_index, style, variant = _find_variant(proposal, _clean_id(variant_id, "variant_id"))
    if _variant_count(proposal) == 1:
        raise _invalid_state("a proposal must keep at least one variant", reason="requires_variant")
    styles_after_list = list(proposal.styles)
    styles_after_list[style_index] = _copy_style(
        style, variants=style.variants[:variant_index] + style.variants[variant_index + 1 :]
    )
    styles_after = tuple(styles_after_list)
    orphans = _orphaned_media(styles_after, [variant])
    new_proposal = _copy_proposal(
        proposal,
        styles=styles_after,
        unused_media_ids=_unused_appended(proposal.unused_media_ids, orphans),
    )
    return _rebuild(session, at=at, proposal=new_proposal)


def move_variant(session: IntakeSession, *, variant_id: object, to_style_id: object, at: object = None) -> IntakeSession:
    """把 Variant 移到目标 Style 的 Variant 列表尾部（归属变更，顺序显式）。"""
    _require_editable(session)
    proposal = _proposal_of(session)
    source_style_index, variant_index, source_style, variant = _find_variant(
        proposal, _clean_id(variant_id, "variant_id")
    )
    target_style_index, target_style = _find_style(proposal, _clean_id(to_style_id, "to_style_id"))
    if source_style_index == target_style_index:
        raise InvalidArgumentError(
            "variant already belongs to the target style", details={"reason": "same_style"}
        )
    _ensure_variant_name_available(target_style, variant.review_name)
    styles = list(proposal.styles)
    styles[source_style_index] = _copy_style(
        source_style, variants=source_style.variants[:variant_index] + source_style.variants[variant_index + 1 :]
    )
    styles[target_style_index] = _copy_style(target_style, variants=target_style.variants + (variant,))
    return _styles_with(session, tuple(styles), at=at)


# ---------------------------------------------------------------------------
# 媒体绑定 / 顺序
# ---------------------------------------------------------------------------


def _binding_role(value: object) -> MediaRole:
    role = _coerce_enum(MediaRole, value, field="role")
    if role not in _BINDABLE_ROLES:
        raise InvalidArgumentError("role must be hero or detail", details={"reason": "invalid_role"})
    return role


def _role_media_ids(variant: DraftVariant, role: MediaRole) -> tuple[str, ...]:
    return variant.hero_media_ids if role is MediaRole.HERO else variant.detail_media_ids


def _variant_with_media_ids(variant: DraftVariant, role: MediaRole, media_ids: tuple[str, ...]) -> DraftVariant:
    if role is MediaRole.HERO:
        return _copy_variant(variant, hero_media_ids=media_ids)
    return _copy_variant(variant, detail_media_ids=media_ids)


def assign_media(
    session: IntakeSession,
    *,
    media_id: object,
    variant_id: object,
    role: object,
    at: object = None,
) -> IntakeSession:
    """把媒体绑定到 (variant, role) 列表尾部。

    同一 (variant, role) 已有该媒体 → ConflictError（角色内不重复）；媒体可来自
    unused（自动移除）或复用既有绑定（跨角色 / 跨 Variant）；未知媒体拒绝。
    """
    _require_editable(session)
    proposal = _proposal_of(session)
    binding_role = _binding_role(role)
    media = _clean_id(media_id, "media_id")
    style_index, variant_index, style, variant = _find_variant(proposal, _clean_id(variant_id, "variant_id"))
    role_ids = _role_media_ids(variant, binding_role)
    if media in role_ids:
        raise _conflict("media is already bound to this role of the variant", reason="duplicate_role_media")
    bound = _bound_media_ids(proposal.styles)
    if media not in bound and media not in proposal.unused_media_ids:
        raise _not_found("media is not part of this proposal", reason="unknown_media")
    new_variant = _variant_with_media_ids(variant, binding_role, role_ids + (media,))
    new_style = _copy_style(style, variants=_replace_item(style.variants, variant_index, new_variant))
    new_unused = tuple(item for item in proposal.unused_media_ids if item != media)
    new_proposal = _copy_proposal(
        proposal,
        styles=_replace_item(proposal.styles, style_index, new_style),
        unused_media_ids=new_unused,
    )
    return _rebuild(session, at=at, proposal=new_proposal)


def assign_detail_media_batch(
    session: IntakeSession,
    *,
    media_id: object,
    variant_ids: object,
    at: object = None,
) -> IntakeSession:
    """将一张详情图一次性绑定到多个 Variant。

    所有 ID 和目标会在构造新 Proposal 前完整校验，避免部分更新。已存在于目标
    Variant 的绑定保持原位；新绑定按传入 Variant 顺序追加。该动作始终形成一次
    Session 变更，以便 UI 的确认操作具有单一 CAS/version 边界。
    """
    _require_editable(session)
    proposal = _proposal_of(session)
    media = _clean_id(media_id, "media_id")
    if isinstance(variant_ids, (str, bytes)) or not isinstance(variant_ids, (list, tuple)):
        raise InvalidArgumentError(
            "variant_ids must be a non-empty sequence",
            details={"field": "variant_ids", "reason": "invalid_type"},
        )
    if not variant_ids:
        raise InvalidArgumentError(
            "variant_ids must not be empty",
            details={"field": "variant_ids", "reason": "empty"},
        )
    cleaned_ids: list[str] = []
    seen: set[str] = set()
    for item in variant_ids:
        variant_token = _clean_id(item, "variant_id")
        if variant_token in seen:
            raise _conflict("variant_ids must not contain duplicates", reason="duplicate_variant")
        seen.add(variant_token)
        cleaned_ids.append(variant_token)

    # Resolve every target before creating any replacement object.
    target_indices: list[tuple[int, int]] = []
    for variant_token in cleaned_ids:
        style_index, variant_index, _style, _variant = _find_variant(proposal, variant_token)
        target_indices.append((style_index, variant_index))

    known_media = _bound_media_ids(proposal.styles) | set(proposal.unused_media_ids)
    if media not in known_media:
        raise _not_found("media is not part of this proposal", reason="unknown_media")

    styles = list(proposal.styles)
    for (style_index, variant_index), variant_token in zip(target_indices, cleaned_ids):
        style = styles[style_index]
        variant = style.variants[variant_index]
        if media in variant.detail_media_ids:
            continue
        updated_variant = _copy_variant(
            variant, detail_media_ids=variant.detail_media_ids + (media,)
        )
        styles[style_index] = _copy_style(
            style,
            variants=_replace_item(style.variants, variant_index, updated_variant),
        )

    new_proposal = _copy_proposal(
        proposal,
        styles=tuple(styles),
        unused_media_ids=tuple(item for item in proposal.unused_media_ids if item != media),
    )
    return _rebuild(session, at=at, proposal=new_proposal)


def append_media_to_variant(
    session: IntakeSession,
    *,
    input_manifest_json: object,
    media_ids: object,
    variant_id: object,
    role: object = MediaRole.DETAIL,
    at: object = None,
) -> IntakeSession:
    """把新上传（或重复上传命中的）媒体加入指定 Variant 的媒体角色。

    上传暂存与 Session CAS 由上层组合服务负责；本函数只更新不可变 Session。
    新上传详情图默认允许跨 Variant / 跨角色复用，且从 ``unused_media_ids`` 移除。
    """
    _require_editable(session)
    binding_role = _binding_role(role)
    cleaned_ids = _clean_media_ids(media_ids, field="media_ids")
    style_index, variant_index, style, variant = _find_variant(
        _proposal_of(session), _clean_id(variant_id, "variant_id")
    )
    role_ids = _role_media_ids(variant, binding_role)
    additions = tuple(media for media in cleaned_ids if media not in role_ids)
    if not additions:
        raise _conflict("media is already bound to this role of the variant", reason="duplicate_role_media")
    new_variant = _variant_with_media_ids(variant, binding_role, role_ids + additions)
    new_style = _copy_style(style, variants=_replace_item(style.variants, variant_index, new_variant))
    proposal = _proposal_of(session)
    new_proposal = _copy_proposal(
        proposal,
        styles=_replace_item(proposal.styles, style_index, new_style),
        unused_media_ids=tuple(item for item in proposal.unused_media_ids if item not in additions),
    )
    return _rebuild(
        session,
        at=at,
        input_manifest_json=input_manifest_json,
        proposal=new_proposal,
    )


def unassign_media(
    session: IntakeSession,
    *,
    media_id: object,
    variant_id: object,
    role: object,
    at: object = None,
) -> IntakeSession:
    """解绑 (variant, role) 上的媒体；解绑后不再被任何 Variant 绑定时回到 unused 尾部。"""
    _require_editable(session)
    proposal = _proposal_of(session)
    binding_role = _binding_role(role)
    media = _clean_id(media_id, "media_id")
    style_index, variant_index, style, variant = _find_variant(proposal, _clean_id(variant_id, "variant_id"))
    role_ids = _role_media_ids(variant, binding_role)
    if media not in role_ids:
        raise _not_found("media is not bound to this role of the variant", reason="not_bound")
    new_variant = _variant_with_media_ids(
        variant, binding_role, tuple(item for item in role_ids if item != media)
    )
    styles_after_list = list(proposal.styles)
    styles_after_list[style_index] = _copy_style(
        style, variants=_replace_item(style.variants, variant_index, new_variant)
    )
    styles_after = tuple(styles_after_list)
    bound_after = _bound_media_ids(styles_after)
    new_unused = proposal.unused_media_ids
    if media not in bound_after:
        new_unused = _unused_appended(proposal.unused_media_ids, (media,))
    new_proposal = _copy_proposal(
        proposal, styles=styles_after, unused_media_ids=new_unused
    )
    return _rebuild(session, at=at, proposal=new_proposal)


def _reorder(media_ids: tuple[str, ...], media_id: str, position: object) -> tuple[str, ...]:
    if isinstance(position, bool) or not isinstance(position, int):
        raise InvalidArgumentError("position must be an integer", details={"reason": "invalid_position"})
    if media_id not in media_ids:
        raise _not_found("item is not in the ordered list", reason="not_in_list")
    if position < 0 or position >= len(media_ids):
        raise InvalidArgumentError("position is out of range", details={"reason": "invalid_position"})
    remaining = [item for item in media_ids if item != media_id]
    remaining.insert(position, media_id)
    return tuple(remaining)


def reorder_media(
    session: IntakeSession,
    *,
    media_id: object,
    variant_id: object,
    role: object,
    position: object,
    at: object = None,
) -> IntakeSession:
    """在 (variant, role) 角色列表内把媒体移到显式 ``position``（0-based）。"""
    _require_editable(session)
    proposal = _proposal_of(session)
    binding_role = _binding_role(role)
    media = _clean_id(media_id, "media_id")
    style_index, variant_index, style, variant = _find_variant(proposal, _clean_id(variant_id, "variant_id"))
    reordered = _reorder(_role_media_ids(variant, binding_role), media, position)
    new_style = _copy_style(
        style,
        variants=_replace_item(
            style.variants, variant_index, _variant_with_media_ids(variant, binding_role, reordered)
        ),
    )
    return _styles_with(session, _replace_item(proposal.styles, style_index, new_style), at=at)


def reorder_unused_media(session: IntakeSession, *, media_id: object, position: object, at: object = None) -> IntakeSession:
    """在 unused 列表内把媒体移到显式 ``position``。"""
    _require_editable(session)
    proposal = _proposal_of(session)
    media = _clean_id(media_id, "media_id")
    reordered = _reorder(proposal.unused_media_ids, media, position)
    return _rebuild(session, at=at, proposal=_copy_proposal(proposal, unused_media_ids=reordered))


# ---------------------------------------------------------------------------
# 显式合并 / 拆分
# ---------------------------------------------------------------------------


def _dimension_current(dimension: ProposalDimension | None) -> ControlledValue | None:
    return None if dimension is None else dimension.current


def _merge_dimension_conflicts(target: DraftVariant, source: DraftVariant) -> list[str]:
    """返回 current 不一致的维度名（None 视作“不适用”，两边一致才算一致）。"""
    conflicts: list[str] = []
    for name, target_dim, source_dim in (
        ("color", target.color_dimension, source.color_dimension),
        ("size", target.size_dimension, source.size_dimension),
    ):
        if _dimension_current(target_dim) != _dimension_current(source_dim):
            conflicts.append(name)
    return conflicts


def _merged_dimension(
    target: ProposalDimension | None, source: ProposalDimension | None
) -> ProposalDimension | None:
    """current 已一致（含双双 None）：保留 target 维度并取 manually_edited 并集。"""
    if target is None and source is None:
        return None
    if target is None:
        return None
    if source is None:
        return target
    return _copy_dimension(target, manually_edited=target.manually_edited or source.manually_edited)


def _copy_dimension(dimension: ProposalDimension, **overrides: object) -> ProposalDimension:
    kwargs: dict[str, object] = {
        "current": dimension.current,
        "original_ai_value": dimension.original_ai_value,
        "confidence": dimension.confidence,
        "evidence": dimension.evidence,
        "warning_codes": dimension.warning_codes,
        "manually_edited": dimension.manually_edited,
    }
    kwargs.update(overrides)
    return ProposalDimension(**kwargs)


def _ordered_union(first: tuple[str, ...], second: tuple[str, ...]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for media_id in first + second:
        if media_id not in seen:
            seen.add(media_id)
            result.append(media_id)
    return tuple(result)


def merge_variants(
    session: IntakeSession,
    *,
    target_variant_id: object,
    source_variant_id: object,
    at: object = None,
) -> IntakeSession:
    """把 ``source_variant`` 显式合并进 ``target_variant``（target 保留）。

    合并规则（不猜测）：

    - 两 Variant 同 field_key 且内容不同 → ``ConflictError``
      （``merge_field_conflict`` + 冲突 field_key 列表，不回显值）；内容相同 →
      保留 target 字段并把 manually_edited 取并集；仅 source 独有的字段按顺序
      并入 target 尾部。
    - 两 Variant 的 color/size 维度 current 必须一致（``None`` 视为不适用且与
      ``None`` 一致），不一致 → ``ConflictError``（``merge_dimension_conflict``
      + 冲突维度名，**绝不静默保留 target**）；一致时保留 target 维度并取
      manually_edited 并集。
    - 媒体按角色有序并集（target 顺序在前）；review_name 一律保留 target。
    """
    _require_editable(session)
    proposal = _proposal_of(session)
    target_id = _clean_id(target_variant_id, "target_variant_id")
    source_id = _clean_id(source_variant_id, "source_variant_id")
    if target_id == source_id:
        raise InvalidArgumentError(
            "target and source variants must differ", details={"reason": "same_variant"}
        )
    target_si, target_vi, target_style, target = _find_variant(proposal, target_id)
    source_si, source_vi, source_style, source = _find_variant(proposal, source_id)

    source_by_key = {field.field_key: field for field in source.fields}
    conflicts = [
        field.field_key
        for field in target.fields
        if field.field_key in source_by_key and source_by_key[field.field_key].value_json != field.value_json
    ]
    if conflicts:
        raise _conflict(
            "merge requires explicit resolution of conflicting field values",
            reason="merge_field_conflict",
            extra={"conflicts": conflicts},
        )

    dimension_conflicts = _merge_dimension_conflicts(target, source)
    if dimension_conflicts:
        raise _conflict(
            "merge requires explicit resolution of conflicting color/size dimensions",
            reason="merge_dimension_conflict",
            extra={"conflicts": list(dimension_conflicts)},
        )

    merged_fields: list[ProposalField] = []
    for field in target.fields:
        source_field = source_by_key.get(field.field_key)
        if source_field is not None:
            merged_fields.append(
                _copy_field(field, manually_edited=field.manually_edited or source_field.manually_edited)
            )
        else:
            merged_fields.append(field)
    target_keys = {field.field_key for field in target.fields}
    merged_fields.extend(field for field in source.fields if field.field_key not in target_keys)

    merged_variant = _copy_variant(
        target,
        fields=tuple(merged_fields),
        color_dimension=_merged_dimension(target.color_dimension, source.color_dimension),
        size_dimension=_merged_dimension(target.size_dimension, source.size_dimension),
        hero_media_ids=_ordered_union(target.hero_media_ids, source.hero_media_ids),
        detail_media_ids=_ordered_union(target.detail_media_ids, source.detail_media_ids),
    )

    styles = list(proposal.styles)
    if source_si == target_si:
        items = [variant for variant in styles[target_si].variants if variant.variant_id != source_id]
        items = [
            merged_variant if variant.variant_id == target_id else variant for variant in items
        ]
        styles[target_si] = _copy_style(styles[target_si], variants=tuple(items))
    else:
        styles[source_si] = _copy_style(
            source_style,
            variants=source_style.variants[:source_vi] + source_style.variants[source_vi + 1 :],
        )
        target_items = list(styles[target_si].variants)
        target_items[target_vi] = merged_variant
        styles[target_si] = _copy_style(styles[target_si], variants=tuple(target_items))
    return _styles_with(session, tuple(styles), at=at)


def _moved_media(value: object, bound_ids: tuple[str, ...], field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvalidArgumentError(f"{field} must be a list of media ids", details={"field": field, "reason": "invalid_type"})
    result: list[str] = []
    for item in value:
        media_id = _clean_id(item, "media_id")
        if media_id not in bound_ids:
            raise _not_found(
                "media is not bound to this role of the source variant", reason="not_bound"
            )
        if media_id not in result:
            result.append(media_id)
    return tuple(result)


def split_variant(
    session: IntakeSession,
    *,
    variant_id: object,
    new_variant_id: object,
    new_review_name: object,
    move_hero_media: object = (),
    move_detail_media: object = (),
    at: object = None,
) -> IntakeSession:
    """把 Variant 拆成两个：新 Variant 显式接收要移动的媒体。

    不复制隐含事实：新 Variant 不继承字段 / color·size 候选 / AI 元数据，
    只携带给定 ``new_review_name`` 与显式移动的媒体（给定顺序即新角色顺序，
    跨角色重叠媒体允许复用）。要移动的媒体必须已绑定在源 Variant 的对应角色，
    否则整体拒绝且无半状态；新 Variant 追加在源 Variant 之后。
    """
    _require_editable(session)
    proposal = _proposal_of(session)
    source_id = _clean_id(variant_id, "variant_id")
    new_id = _clean_id(new_variant_id, "new_variant_id")
    # 显式检查全 Proposal 的 variant_id 冲突（不依赖构造器兜底；Codex follow-up #6）
    if new_id in _all_variant_ids(proposal):
        raise _conflict("a variant with this id already exists", reason="duplicate_variant_id")
    style_index, _, style, variant = _find_variant(proposal, source_id)
    _ensure_variant_name_available(style, new_review_name)

    hero_moves = _moved_media(move_hero_media, variant.hero_media_ids, "move_hero_media")
    detail_moves = _moved_media(move_detail_media, variant.detail_media_ids, "move_detail_media")
    new_variant = DraftVariant(
        variant_id=new_id,
        review_name=new_review_name,
        color_dimension=None,
        size_dimension=None,
        hero_media_ids=hero_moves,
        detail_media_ids=detail_moves,
    )
    remaining_hero = tuple(media_id for media_id in variant.hero_media_ids if media_id not in hero_moves)
    remaining_detail = tuple(media_id for media_id in variant.detail_media_ids if media_id not in detail_moves)
    replaced_source = _copy_variant(
        variant, hero_media_ids=remaining_hero, detail_media_ids=remaining_detail
    )
    items: list[DraftVariant] = []
    appended_new = False
    for item in style.variants:
        if item.variant_id == source_id:
            items.append(replaced_source)
            items.append(new_variant)
            appended_new = True
        else:
            items.append(item)
    if not appended_new:  # pragma: no cover - _find_variant 已保证存在
        raise _not_found("variant not found in proposal", reason="unknown_variant")
    new_style = _copy_style(style, variants=tuple(items))
    return _styles_with(session, _replace_item(proposal.styles, style_index, new_style), at=at)


# ---------------------------------------------------------------------------
# Product Type 切换 / 校验刷新
# ---------------------------------------------------------------------------


def switch_product_type(
    session: IntakeSession,
    *,
    product_type_key: object,
    adapter_version: object,
    at: object = None,
) -> IntakeSession:
    """更换 Product Type（仅 REVIEW / NEEDS_REGENERATION）。

    保留 name_es / product_key_candidate / 初始主图版本名 / Style·Variant 审核
    名称与结构 / 媒体绑定 / unused / Proposal ai_run_id·generated_at；清除
    Product / Style / Variant 的**类型字段**、Variant color·size 维度、旧校验
    问题码（warnings / errors）；写入调用方显式给出的新 ``product_type_key`` /
    ``adapter_version``，状态进入 NEEDS_REGENERATION（禁止 Apply；旧字段
    绝不静默映射到新类型）。相同 (product_type_key, adapter_version) 视为
    无意义切换并拒绝。
    """
    _require_editable(session)
    proposal = _proposal_of(session)
    if product_type_key == proposal.product_type_key and adapter_version == proposal.adapter_version:
        raise InvalidArgumentError(
            "switching to the same product type is a no-op", details={"reason": "same_product_type"}
        )
    cleared_styles = tuple(
        _copy_style(
            style,
            fields=(),
            variants=tuple(
                _copy_variant(variant, fields=(), color_dimension=None, size_dimension=None)
                for variant in style.variants
            ),
        )
        for style in proposal.styles
    )
    cleared = _copy_proposal(
        proposal,
        product_type_key=product_type_key,
        adapter_version=adapter_version,
        # 用户显式切换后保留 VLM 候选作为参考，但以后续生成不得覆盖该身份。
        product_type_candidate=proposal.product_type_candidate,
        product_type_candidate_label_es=proposal.product_type_candidate_label_es,
        product_type_confidence=proposal.product_type_confidence,
        product_type_reason=proposal.product_type_reason,
        product_type_match_status=ProductTypeMatchStatus.MANUAL,
        product_fields=(),
        styles=cleared_styles,
        warnings=(),
        errors=(),
    )
    return _rebuild(session, at=at, status=IntakeSessionStatus.NEEDS_REGENERATION, proposal=cleared)


def refresh_validation(
    session: IntakeSession,
    *,
    errors: object = (),
    warnings: object = (),
    at: object = None,
) -> IntakeSession:
    """用确定性校验器的输出刷新 Proposal 级问题码（warnings/errors 有序唯一）。"""
    _require_editable(session)
    proposal = _proposal_of(session)
    return _rebuild(session, at=at, proposal=_copy_proposal(proposal, errors=errors, warnings=warnings))


# ---------------------------------------------------------------------------
# Apply 生命周期
# ---------------------------------------------------------------------------


def begin_apply(
    session: IntakeSession,
    *,
    mutation_id: object,
    idempotency_key: object,
    product_key: object,
    revision_id: object,
    hero_version_id: object,
    apply_plan_sha256: object,
    at: object = None,
) -> IntakeSession:
    """受理一次 Apply：REVIEW（且 Proposal Error 为零）→ APPLYING。

    在进入 APPLYING 的**同一次** version+1 变更中一次性固定最小 Apply 计划
    检查点：正式 ``product_key`` / ``revision_id`` / ``hero_version_id`` 与
    canonical ``apply_plan_sha256``（覆盖 Product snapshot、SKU intent、Hero
    intent、mutation/context 的计划哈希），以及 Apply 恢复身份
    ``mutation_id`` 与 ``idempotency_key``（两者成对，其它状态禁止携带）。
    此后 ``IntakeSessionRepository.get_by_mutation_id`` 在 APPLYING 即可命中，
    重放编排必须按已保存的 product_key 重建计划并严格核对哈希；不同计划身份、
    不同哈希或不同 mutation/idempotency 的重试一律在任何正式写入前 fail-closed。

    四元计划身份 + 恢复身份成对都必须存在，且只允许 APPLYING/APPLIED 携带；
    非法 token / 半套 / 非 64 位小写十六进制 sha / APPLYING 后重复 begin 一律
    拒绝。NEEDS_REGENERATION / AI 运行中 / 终态拒绝。"""
    if session.status is not IntakeSessionStatus.REVIEW:
        raise _invalid_state("apply requires a REVIEW session", reason="requires_review")
    proposal = _proposal_of(session)
    if proposal.errors:
        raise _invalid_state("proposal has unresolved errors", reason="proposal_has_errors")
    return _rebuild(
        session,
        at=at,
        status=IntakeSessionStatus.APPLYING,
        mutation_id=_clean_id(mutation_id, "mutation_id"),
        apply_idempotency_key=_clean_id(idempotency_key, "idempotency_key"),
        product_key=product_key,
        revision_id=revision_id,
        hero_version_id=hero_version_id,
        apply_plan_sha256=apply_plan_sha256,
    )


def mark_applied(
    session: IntakeSession,
    *,
    product_key: object,
    revision_id: object,
    at: object = None,
) -> IntakeSession:
    """Product Apply 成功后记录 APPLIED 终态。

    **不得首次引入或替换计划身份/恢复身份**：product_key / revision_id /
    hero_version_id / apply_plan_sha256 与 mutation_id / idempotency_key 已在
    ``begin_apply`` 固定并随 APPLYING 保存。本函数只接受**与已固定 plan 身份
    完全一致**（按同一清洗规则归一后相等）的 product_key / revision_id —— 任何
    漂移（替换攻击 / 重放错误身份）在**不产生任何状态变更**的前提下抛
    ``InvalidStateError``（reason ``apply_identity_mismatch``），不回显调用方
    传入值。本函数从 API 上不接收 mutation_id 或 hero/plan 字段，杜绝改写。

    审计（plan §9.5「AI Run 留存」+ Codex follow-up #2）：当前 Proposal 来源
    SUCCESS 或 MANUAL 审计（``proposal_ai_run_audit``）始终保留 —— 即使最后一次重新生成
    失败（FAILED 最近 run 审计）也不能覆盖它；``ai_run_audit`` 归一为同一来源
    审计（只永久保留最终 Apply 对应审计）。``input_text`` 不在此处清除（由编排
    方在资料落盘后调用 ``clear_input_text``）。"""
    if session.status is not IntakeSessionStatus.APPLYING:
        raise _invalid_state(
            "session must be APPLYING before recording apply results",
            reason="requires_applying",
        )
    cleaned_product_key = _clean_kebab(product_key, field="product_key")
    cleaned_revision_id = _clean_opaque(revision_id, field="revision_id")
    if (
        cleaned_product_key != session.product_key
        or cleaned_revision_id != session.revision_id
    ):
        raise _invalid_state(
            "the applied result identity must match the frozen apply plan identity",
            reason="apply_identity_mismatch",
        )
    proposal = _proposal_of(session)
    source_audit = session.proposal_ai_run_audit
    if (
        source_audit is None
        or source_audit.status not in (AiRunAuditStatus.SUCCESS, AiRunAuditStatus.MANUAL)
        or source_audit.run_id != proposal.ai_run_id
    ):
        raise _invalid_state(
            "applied requires the SUCCESS or MANUAL audit of the final applied run",
            reason="missing_source_audit",
        )
    return _rebuild(
        session,
        at=at,
        status=IntakeSessionStatus.APPLIED,
        ai_run_audit=source_audit,
    )


def clear_input_text(session: IntakeSession, *, at: object = None) -> IntakeSession:
    """清空临时 ``input_text``（只允许 APPLIED 之后）。

    原始自然语言在正式 Revision 与媒体 manifest durable、Session 记录 APPLIED
    之后即可由编排方清理；原始文本不进入正式数据。审计保持不变。
    """
    if session.status is not IntakeSessionStatus.APPLIED:
        raise _invalid_state("input_text can only be cleared after apply succeeded", reason="requires_applied")
    return _rebuild(session, at=at, input_text=None)


def abandon_session(session: IntakeSession, *, at: object = None) -> IntakeSession:
    """放弃 Session：DRAFT / REVIEW / NEEDS_REGENERATION → ABANDONED。

    运行中（AI_RUNNING）须先取消；APPLYING / APPLIED / 已放弃不可再放弃。
    放弃时清理当前/最近 AI Run 的临时审计（plan §9.5：放弃后可清理临时 Run）；
    ``input_text`` 与 Proposal 保持调用方最后提交的值（由编排方按需处理）。
    """
    _require_status(
        session,
        _ABANDONABLE_STATUSES,
        message="only draft, review or needs_regeneration sessions can be abandoned",
        reason="invalid_status",
    )
    return _rebuild(session, at=at, status=IntakeSessionStatus.ABANDONED, ai_run_audit=None)


# ---------------------------------------------------------------------------
# 结构诊断（只读，不写入持久化问题码）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StructureIssue:
    """一条确定性结构诊断：稳定 ``code`` + 可选归属 id（不携带用户内容）。"""

    code: str
    variant_id: str | None = None
    style_id: str | None = None


def diagnose_structure(proposal: ProposalDraft) -> tuple[StructureIssue, ...]:
    """当前结构的确定性诊断（无需 Product Type Schema 即可判定）。

    覆盖 §6 Apply 前置：每个活动 Variant 至少 1 张主图与 1 张详情图。返回顺序
    确定（style → variant 顺序）；只读，不修改 Proposal。
    """
    issues: list[StructureIssue] = []
    for style in proposal.styles:
        for variant in style.variants:
            if not variant.hero_media_ids:
                issues.append(
                    StructureIssue(code="variant_missing_hero_media", variant_id=variant.variant_id, style_id=style.style_id)
                )
            if not variant.detail_media_ids:
                issues.append(
                    StructureIssue(code="variant_missing_detail_media", variant_id=variant.variant_id, style_id=style.style_id)
                )
    return tuple(issues)


__all__ = [
    "create_intake_session",
    "start_ai_run",
    "finish_ai_run_success",
    "finish_ai_run_failed",
    "cancel_ai_run",
    "clear_input_text",
    "switch_product_type",
    "refresh_validation",
    "edit_product_name",
    "edit_product_key_candidate",
    "edit_initial_hero_version_name",
    "edit_field",
    "edit_variant_color",
    "edit_variant_size",
    "create_style",
    "rename_style",
    "delete_style",
    "create_variant",
    "rename_variant",
    "delete_variant",
    "move_variant",
    "merge_variants",
    "split_variant",
    "assign_media",
    "assign_detail_media_batch",
    "append_media_to_variant",
    "unassign_media",
    "reorder_media",
    "reorder_unused_media",
    "begin_apply",
    "mark_applied",
    "abandon_session",
    "diagnose_structure",
    "MEDIA_COVERAGE_DIAGNOSTIC_CODES",
    "StructureIssue",
]
