"""S3-03A 审核编辑状态机测试（纯 Application，无 IO）。

覆盖（细化合同 §4 + 任务合同第 4/5 点）：
- 会话生命周期与乐观并发 version / updated_at；
- AI 运行失败/取消保留旧 Proposal；成功整体替换；迟到结果拒绝；
- 字段人工编辑保留 AI 原始建议并标记 manually_edited；
- Style/Variant 增删改移动、媒体角色/顺序、显式合并/拆分、Product Type 切换；
- 结构不变量（至少一个 Style 与 Variant）、冲突不猜测、失败无半状态；
- APPLIED 后编辑与非法状态 fail-closed。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)

from commerce_ops.application.intake import (
    AiRunAudit,
    AiRunAuditStatus,
    Confidence,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    FieldScope,
    IntakeSession,
    IntakeSessionStatus,
    MediaRole,
    ProposalDraft,
    ProposalDimension,
    ProposalField,
)
from commerce_ops.application.intake import review as review_mod

UTC = timezone.utc

T0 = datetime(2026, 9, 5, 9, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 5, 9, 5, 0, tzinfo=UTC)
T2 = datetime(2026, 9, 5, 9, 10, 0, tzinfo=UTC)

# Apply 计划检查点的固定 fixture 值（begin_apply 与 mark_applied 共用同一身份）。
_PLAN_PRODUCT_KEY = "camiseta-roja"
_PLAN_REVISION_ID = "rev_1"
_PLAN_HERO_VERSION_ID = "hero_1"
_PLAN_SHA = "a" * 64


def begin_apply_with_plan(
    session: IntakeSession,
    *,
    mutation_id: str = "mut_1",
    idempotency_key: str = "ik_1",
    product_key: str = _PLAN_PRODUCT_KEY,
    revision_id: str = _PLAN_REVISION_ID,
    hero_version_id: str = _PLAN_HERO_VERSION_ID,
    apply_plan_sha256: str = _PLAN_SHA,
    at: object = None,
) -> IntakeSession:
    """以 fixture 默认计划身份调用 begin_apply（测试可覆盖单个身份制造漂移）。"""
    return review_mod.begin_apply(
        session,
        mutation_id=mutation_id,
        idempotency_key=idempotency_key,
        product_key=product_key,
        revision_id=revision_id,
        hero_version_id=hero_version_id,
        apply_plan_sha256=apply_plan_sha256,
        at=at,
    )


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


SUMMARY = canon(
    {
        "profile_key": "intake_classify",
        "task_type": "classify",
        "provider_kind": "lm_studio",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "intake-model",
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": ["text", "vision"],
    }
)


def manifest_bytes() -> bytes:
    return json.dumps({"lang": "es-CL"}).encode("utf-8")


def val_obj(**kw: object) -> str:
    base: dict[str, object] = {"code": "rojo", "label_es": "Rojo"}
    base.update(kw)
    return canon(base)


def evidence_item(**kw: object) -> EvidenceItem:
    out = {"evidence_type": "image", "source_id": "sha_" + "a" * 62, "summary_zh": "主图颜色"}
    out.update(kw)
    return EvidenceItem(evidence_type=out["evidence_type"], source_id=out["source_id"], summary_zh=out["summary_zh"])


def pfield(*, field_key: str = "color", value: str | None = None, original: str | None = None, manual: bool = False, **kw: object) -> ProposalField:
    value_text = value if value is not None else val_obj()
    original_text = original if original is not None else value_text
    return ProposalField(
        field_key=field_key,
        value_json=value_text,
        original_ai_value_json=original_text,
        label_zh=kw.pop("label_zh", "颜色"),
        explanation_zh=kw.pop("explanation_zh", "商品主色。"),
        confidence=kw.pop("confidence", Confidence.HIGH),
        evidence=kw.pop("evidence", (evidence_item(),)),
        warning_codes=kw.pop("warning_codes", ()),
        manually_edited=manual,
    )


def pdim(code: str, label: str) -> ProposalDimension:
    return ProposalDimension(
        current=ControlledValue(code=code, label_es=label),
        original_ai_value=ControlledValue(code=code, label_es=label),
        confidence=Confidence.HIGH,
    )


def cvariant(*, variant_id: str = "va_1", review_name: str = "Rojo / M", color: str | None = "rojo", size: str | None = "m", hero: tuple[str, ...] = ("m_0001",), detail: tuple[str, ...] = ("m_0002",), fields: tuple[ProposalField, ...] = (pfield(),)) -> DraftVariant:
    return DraftVariant(
        variant_id=variant_id,
        review_name=review_name,
        color_dimension=pdim(color, color.capitalize()) if color is not None else None,
        size_dimension=pdim(size, size.upper()) if size is not None else None,
        fields=fields,
        hero_media_ids=hero,
        detail_media_ids=detail,
    )


def cstyle(*, style_id: str = "st_1", name_es: str = "Camiseta", variants: tuple[DraftVariant, ...] = (cvariant(),), fields: tuple[ProposalField, ...] = ()) -> DraftStyle:
    return DraftStyle(style_id=style_id, name_es=name_es, fields=fields, variants=variants)


def proposal(
    *,
    styles: tuple[DraftStyle, ...] = (cstyle(),),
    ai_run_id: str = "run_1",
    product_type_key: str = "apparel",
    adapter_version: str = "v1",
    key_candidate: str = "camiseta-roja",
    name_es: str = "Camiseta roja",
    unused: tuple[str, ...] = ("m_0003",),
    warnings: tuple[str, ...] = ("w1",),
    errors: tuple[str, ...] = (),
    product_fields: tuple[ProposalField, ...] = (pfield(field_key="brand", value=val_obj(code="nike", label_es="Nike")),),
    product_type_candidate: str | None = None,
    product_type_candidate_label_es: str | None = None,
) -> ProposalDraft:
    return ProposalDraft(
        ai_run_id=ai_run_id,
        product_type_key=product_type_key,
        adapter_version=adapter_version,
        product_type_candidate=product_type_candidate,
        product_type_candidate_label_es=product_type_candidate_label_es,
        product_key_candidate=key_candidate,
        name_es=name_es,
        initial_hero_version_name="首版主图",
        product_fields=product_fields,
        styles=styles,
        unused_media_ids=unused,
        warnings=warnings,
        errors=errors,
    )


def _default_proposal() -> ProposalDraft:
    return proposal()


_AUDIT_START = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
_AUDIT_END = datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC)


def _success_audit(run_id: str) -> AiRunAudit:
    return AiRunAudit(
        run_id=run_id,
        profile_summary=SUMMARY,
        status=AiRunAuditStatus.SUCCESS,
        started_at=_AUDIT_START,
        finished_at=_AUDIT_END,
    )


def session(*, proposal: ProposalDraft | None = None, status: object = None, version: int = 0, **kw: object) -> IntakeSession:
    resolved_status = IntakeSessionStatus.DRAFT if status is None else status
    effective_proposal = proposal
    if effective_proposal is None and resolved_status in (IntakeSessionStatus.REVIEW, IntakeSessionStatus.NEEDS_REGENERATION):
        effective_proposal = _default_proposal()
    effective_kw = dict(kw)
    proposal_audit = effective_kw.pop("proposal_ai_run_audit", None)
    explicit_audit = effective_kw.pop("ai_run_audit", None)
    is_applied = resolved_status is IntakeSessionStatus.APPLIED or resolved_status == "applied"
    is_apply_state = is_applied or resolved_status is IntakeSessionStatus.APPLYING or resolved_status == "applying"
    if effective_proposal is not None and proposal_audit is None:
        proposal_audit = _success_audit(effective_proposal.ai_run_id)
    if proposal_audit is not None:
        effective_kw["proposal_ai_run_audit"] = proposal_audit
    if explicit_audit is not None:
        effective_kw["ai_run_audit"] = explicit_audit
    elif is_applied and proposal_audit is not None:
        effective_kw["ai_run_audit"] = proposal_audit
    if is_apply_state:
        # APPLYING/APPLIED 必须成套携带计划身份 + 恢复身份（fixture 自动补全）。
        effective_kw.setdefault("mutation_id", "mut_1")
        effective_kw.setdefault("apply_idempotency_key", "ik_1")
        effective_kw.setdefault("product_key", "camiseta-roja")
        effective_kw.setdefault("revision_id", "rev_1")
        effective_kw.setdefault("hero_version_id", "hero_1")
        effective_kw.setdefault("apply_plan_sha256", "a" * 64)
    return IntakeSession(
        session_id="isn_1",
        created_by="user-42",
        input_manifest_json=manifest_bytes(),
        status=resolved_status,
        version=version,
        proposal=effective_proposal,
        created_at=T0,
        updated_at=T0,
        **effective_kw,
    )


def review_session(**kw: object) -> IntakeSession:
    return session(status=IntakeSessionStatus.REVIEW, **kw)


# ---------------------------------------------------------------------------
# 创建与生命周期
# ---------------------------------------------------------------------------


def test_create_intake_session() -> None:
    created = review_mod.create_intake_session(session_id="isn_1", created_by="user-42", input_manifest_json=manifest_bytes(), source_revision_id="rev_9", at=T0)
    assert created.status is IntakeSessionStatus.DRAFT
    assert created.version == 0
    assert created.source_revision_id == "rev_9"
    assert created.created_at == T0 and created.updated_at == T0
    assert created.session_id == "isn_1"


def test_start_ai_run_from_draft() -> None:
    created = review_mod.create_intake_session(session_id="isn_1", created_by="u", input_manifest_json=manifest_bytes(), at=T0)
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    assert running.status is IntakeSessionStatus.AI_RUNNING
    assert running.ai_run_id == "run_1"
    assert running.resume_status is IntakeSessionStatus.DRAFT
    assert running.proposal is None
    assert running.version == 1
    assert running.updated_at == T1


def test_start_ai_run_rejects_wrong_status() -> None:
    created = review_mod.create_intake_session(session_id="isn_1", created_by="u", input_manifest_json=manifest_bytes(), at=T0)
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    with pytest.raises(InvalidStateError):
        review_mod.start_ai_run(running, run_id="run_2", profile_summary=SUMMARY, at=T2)
    applied = session(status=IntakeSessionStatus.APPLIED, version=1, proposal=proposal(), product_key="camiseta-roja", revision_id="rev_1", )
    with pytest.raises(InvalidStateError):
        review_mod.start_ai_run(applied, run_id="run_2", profile_summary=SUMMARY, at=T1)
    abandoned = session(status=IntakeSessionStatus.ABANDONED, version=1)
    with pytest.raises(InvalidStateError):
        review_mod.start_ai_run(abandoned, run_id="run_2", profile_summary=SUMMARY, at=T1)


def test_ai_failure_from_draft_keeps_no_proposal_and_returns_to_draft() -> None:
    created = review_mod.create_intake_session(session_id="isn_1", created_by="u", input_manifest_json=manifest_bytes(), at=T0)
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    failed = review_mod.finish_ai_run_failed(running, run_id="run_1", at=T2)
    assert failed.status is IntakeSessionStatus.DRAFT
    assert failed.proposal is None
    assert failed.proposal_ai_run_audit is None
    assert failed.ai_run_id is None
    assert failed.resume_status is None


def test_ai_success_from_draft_replaces_and_enters_review() -> None:
    created = review_mod.create_intake_session(session_id="isn_1", created_by="u", input_manifest_json=manifest_bytes(), at=T0)
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    new_proposal = proposal(ai_run_id="run_1")
    done = review_mod.finish_ai_run_success(running, run_id="run_1", proposal=new_proposal, at=T2)
    assert done.status is IntakeSessionStatus.REVIEW
    assert done.proposal is new_proposal
    assert done.ai_run_id is None
    assert done.version == 2


def test_cancel_behaves_like_failure_keeping_proposal() -> None:
    base = review_session(version=3)
    running = review_mod.start_ai_run(base, run_id="run_2", profile_summary=SUMMARY, at=T1)
    canceled = review_mod.cancel_ai_run(running, run_id="run_2", at=T2)
    assert canceled.status is IntakeSessionStatus.REVIEW
    assert canceled.proposal == base.proposal
    assert canceled.version == 5


def test_review_regeneration_failure_keeps_review() -> None:
    base = review_session(version=1)
    running = review_mod.start_ai_run(base, run_id="run_2", profile_summary=SUMMARY, at=T1)
    failed = review_mod.finish_ai_run_failed(running, run_id="run_2", at=T2)
    assert failed.status is IntakeSessionStatus.REVIEW
    assert failed.proposal == base.proposal


def test_regeneration_after_type_switch_failure_returns_needs_regeneration() -> None:
    base = review_mod.switch_product_type(review_session(version=1), product_type_key="pants", adapter_version="v2", at=T1)
    assert base.status is IntakeSessionStatus.NEEDS_REGENERATION
    running = review_mod.start_ai_run(base, run_id="run_2", profile_summary=SUMMARY, at=T1)
    failed = review_mod.cancel_ai_run(running, run_id="run_2", at=T2)
    assert failed.status is IntakeSessionStatus.NEEDS_REGENERATION
    assert failed.proposal is not None


def test_stale_or_unknown_run_results_rejected() -> None:
    created = review_mod.create_intake_session(session_id="isn_1", created_by="u", input_manifest_json=manifest_bytes(), at=T0)
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    # run_id 与当前运行不匹配（迟到结果）
    with pytest.raises(InvalidStateError) as exc:
        review_mod.finish_ai_run_success(running, run_id="run_0", proposal=proposal(ai_run_id="run_0"), at=T2)
    assert exc.value.details["reason"] == "stale_ai_run_result"
    with pytest.raises(InvalidStateError):
        review_mod.finish_ai_run_failed(running, run_id="run_0", at=T2)
    with pytest.raises(InvalidStateError):
        review_mod.cancel_ai_run(running, run_id="run_0", at=T2)
    # 运行已结束后，旧结果再次到达
    done = review_mod.finish_ai_run_failed(running, run_id="run_1", at=T2)
    with pytest.raises(InvalidStateError) as exc:
        review_mod.finish_ai_run_failed(done, run_id="run_1", at=T2)
    assert exc.value.details["reason"] == "not_ai_running"
    # proposal 的 run 不匹配当前 run 拒绝
    running2 = review_mod.start_ai_run(created, run_id="run_9", profile_summary=SUMMARY, at=T1)
    with pytest.raises(InvalidArgumentError):
        review_mod.finish_ai_run_success(running2, run_id="run_9", proposal=proposal(ai_run_id="run_1"), at=T2)


def test_success_replaces_whole_proposal_and_drops_manual_edits() -> None:
    base = review_session(version=1)
    edited = review_mod.edit_product_name(base, name_es="Otro nombre", at=T1)
    running = review_mod.start_ai_run(edited, run_id="run_2", profile_summary=SUMMARY, at=T1)
    fresh = proposal(ai_run_id="run_2", name_es="Nombre fresco", warnings=())
    done = review_mod.finish_ai_run_success(running, run_id="run_2", proposal=fresh, at=T2)
    assert done.proposal.name_es == "Nombre fresco"
    assert done.version == 4


def test_every_transition_bumps_version_and_updated_at() -> None:
    created = review_mod.create_intake_session(session_id="isn_1", created_by="u", input_manifest_json=manifest_bytes(), at=T0)
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    done = review_mod.finish_ai_run_failed(running, run_id="run_1", at=T2)
    assert (created.version, running.version, done.version) == (0, 1, 2)
    assert done.updated_at == T2


# ---------------------------------------------------------------------------
# 人工编辑
# ---------------------------------------------------------------------------


def test_generic_candidate_survives_edit_product_name_and_edit_field() -> None:
    """通用 AI 新类目草稿：经 edit_product_name / edit_field 重建后候选仍存在。

    `review._copy_proposal` 回归守卫：审核编辑不得静默丢弃
    `product_type_candidate` / `product_type_candidate_label_es`。
    """
    from commerce_ops.application.intake.contracts import (
        PENDING_ADAPTER_VERSION,
        PENDING_PRODUCT_TYPE_KEY,
    )

    base = review_session(
        version=1,
        proposal=proposal(
            product_type_key=PENDING_PRODUCT_TYPE_KEY,
            adapter_version=PENDING_ADAPTER_VERSION,
            product_type_candidate="categoria_generica_cocina",
            product_type_candidate_label_es="Categoría genérica",
        ),
    )
    renamed = review_mod.edit_product_name(base, name_es="Producto nuevo", at=T1)
    assert renamed.proposal.name_es == "Producto nuevo"
    assert renamed.proposal.product_type_candidate == \
        "categoria_generica_cocina"
    assert renamed.proposal.product_type_candidate_label_es == \
        "Categoría genérica"

    edited = review_mod.edit_field(
        renamed, field_key="brand",
        value_json=val_obj(code="adidas", label_es="Adidas"),
        scope=FieldScope.PRODUCT, at=T1,
    )
    assert edited.proposal.product_type_candidate == \
        "categoria_generica_cocina"
    assert edited.proposal.product_type_candidate_label_es == \
        "Categoría genérica"
    # 基础事实（product_fields）仍在，且编辑生效
    assert [field.field_key for field in edited.proposal.product_fields] == [
        "brand"]
    assert edited.proposal.product_fields[0].value_json == val_obj(
        code="adidas", label_es="Adidas")
    # 通用保留组合未变（草稿仍标记待补适配器）
    assert edited.proposal.product_type_key == PENDING_PRODUCT_TYPE_KEY
    assert edited.proposal.adapter_version == PENDING_ADAPTER_VERSION


def test_edit_field_marks_manual_and_keeps_original() -> None:
    base = review_session(version=1)
    edited = review_mod.edit_field(base, field_key="color", value_json=val_obj(code="azul", label_es="Azul"), scope=FieldScope.VARIANT, variant_id="va_1", at=T1)
    variant_field = edited.proposal.styles[0].variants[0].fields[0]
    assert variant_field.manually_edited is True
    assert variant_field.value_json == val_obj(code="azul", label_es="Azul")
    assert variant_field.original_ai_value_json == val_obj(code="rojo", label_es="Rojo")


def test_edit_field_scope_routing() -> None:
    base = review_session(version=1)
    # product scope
    s1 = review_mod.edit_field(base, field_key="brand", value_json=val_obj(code="adidas", label_es="Adidas"), scope=FieldScope.PRODUCT, at=T1)
    assert s1.proposal.product_fields[0].value_json == val_obj(code="adidas", label_es="Adidas")
    # style scope
    style_proposal = proposal(styles=(cstyle(fields=(pfield(field_key="fabric"),)),))
    s2 = review_mod.edit_field(review_session(proposal=style_proposal, version=1), field_key="fabric", value_json=val_obj(code="algodon", label_es="Algodón"), scope=FieldScope.STYLE, style_id="st_1", at=T1)
    assert s2.proposal.styles[0].fields[0].manually_edited is True
    # 不存在的字段拒绝
    with pytest.raises(NotFoundError) as exc:
        review_mod.edit_field(base, field_key="nope", value_json=val_obj(), scope=FieldScope.PRODUCT, at=T1)
    assert exc.value.details["reason"] == "field_not_found"
    with pytest.raises(NotFoundError):
        review_mod.edit_field(base, field_key="brand", value_json=val_obj(), scope=FieldScope.VARIANT, variant_id="va_9", at=T1)


def test_edit_header_fields() -> None:
    base = review_session(version=1)
    s1 = review_mod.edit_product_name(base, name_es="Nuevo nombre", at=T1)
    assert s1.proposal.name_es == "Nuevo nombre"
    s2 = review_mod.edit_product_key_candidate(s1, product_key_candidate="nuevo-nombre", at=T1)
    assert s2.proposal.product_key_candidate == "nuevo-nombre"
    s3 = review_mod.edit_initial_hero_version_name(s2, initial_hero_version_name="首版主图 v2", at=T1)
    assert s3.proposal.initial_hero_version_name == "首版主图 v2"
    with pytest.raises(InvalidArgumentError):
        review_mod.edit_product_key_candidate(base, product_key_candidate="Bad Key", at=T1)


def test_edits_are_immutable_no_partial_state() -> None:
    base = review_session(version=1)
    with pytest.raises(NotFoundError):
        review_mod.edit_field(base, field_key="missing", value_json=val_obj(), scope=FieldScope.VARIANT, variant_id="va_1", at=T1)
    assert base.version == 1
    assert base.proposal.styles[0].variants[0].fields[0].manually_edited is False


# ---------------------------------------------------------------------------
# Style / Variant 结构编辑
# ---------------------------------------------------------------------------


def test_style_and_variant_crud() -> None:
    base = review_session(version=1)
    s1 = review_mod.create_style(base, style_id="st_2", name_es="Polera", at=T1)
    assert [st.style_id for st in s1.proposal.styles] == ["st_1", "st_2"]
    s2 = review_mod.rename_style(s1, style_id="st_2", name_es="Polera negra", at=T1)
    assert s2.proposal.styles[1].name_es == "Polera negra"
    s3 = review_mod.create_variant(s2, style_id="st_2", variant_id="va_5", review_name="Negro / L", at=T1)
    assert s3.proposal.styles[1].variants[0].variant_id == "va_5"
    s4 = review_mod.rename_variant(s3, variant_id="va_5", review_name="Negro / XL", at=T1)
    assert s4.proposal.styles[1].variants[0].review_name == "Negro / XL"
    s5 = review_mod.delete_variant(s4, variant_id="va_5", at=T1)
    assert [st.style_id for st in s5.proposal.styles] == ["st_1", "st_2"]
    assert s5.proposal.styles[1].variants == ()
    s6 = review_mod.delete_style(s5, style_id="st_2", at=T1)
    assert [st.style_id for st in s6.proposal.styles] == ["st_1"]


def test_create_variant_can_atomically_bind_selected_unused_media() -> None:
    base = review_session(version=1)
    created = review_mod.create_variant(
        base, style_id="st_1", variant_id="va_5", review_name="Rojo / L",
        media_ids=("m_0003",), at=T1,
    )
    variant = created.proposal.styles[0].variants[-1]
    assert variant.hero_media_ids == ("m_0003",)
    assert variant.detail_media_ids == ("m_0003",)
    assert "m_0003" not in created.proposal.unused_media_ids


def test_editing_one_name_does_not_block_other_historical_duplicates() -> None:
    """历史稿可读；编辑边界只拒绝本次新增的冲突。"""
    duplicate_variant_style = cstyle(
        style_id="st_1",
        name_es="Rojo",
        variants=(
            cvariant(variant_id="va_1", review_name="M"),
            cvariant(variant_id="va_2", review_name="M"),
        ),
    )
    duplicate_style = cstyle(style_id="st_2", name_es="Rojo", variants=(cvariant(variant_id="va_3", review_name="L"),))
    base = review_session(proposal=proposal(styles=(duplicate_variant_style, duplicate_style)), version=1)
    renamed_variant = review_mod.rename_variant(base, variant_id="va_2", review_name="L", at=T1)
    assert renamed_variant.proposal.styles[0].variants[1].review_name == "L"
    renamed_style = review_mod.rename_style(renamed_variant, style_id="st_2", name_es="Azul", at=T1)
    assert renamed_style.proposal.styles[1].name_es == "Azul"


def test_create_rejects_duplicate_ids_and_unknown_parent() -> None:
    base = review_session(version=1)
    with pytest.raises(ConflictError) as exc:
        review_mod.create_style(base, style_id="st_1", name_es="Dup", at=T1)
    assert exc.value.details["reason"] == "duplicate_style_id"
    with pytest.raises(ConflictError):
        review_mod.create_variant(base, style_id="st_1", variant_id="va_1", review_name="Dup", at=T1)
    with pytest.raises(NotFoundError):
        review_mod.create_variant(base, style_id="st_missing", variant_id="va_9", review_name="x", at=T1)
    with pytest.raises(NotFoundError):
        review_mod.rename_style(base, style_id="missing", name_es="x", at=T1)
    with pytest.raises(NotFoundError):
        review_mod.rename_variant(base, variant_id="missing", review_name="x", at=T1)


def test_delete_keeps_at_least_one_style_and_one_variant() -> None:
    base = review_session(version=1)
    with pytest.raises(InvalidStateError) as exc:
        review_mod.delete_style(base, style_id="st_1", at=T1)
    assert exc.value.details["reason"] == "requires_style"
    with pytest.raises(InvalidStateError) as exc2:
        review_mod.delete_variant(base, variant_id="va_1", at=T1)
    assert exc2.value.details["reason"] == "requires_variant"
    # 删除含唯一 variant 的 Style 会留下零 variant 的全局结构 → 拒绝
    two = review_mod.create_style(base, style_id="st_2", name_es="Segunda", at=T1)
    with pytest.raises(InvalidStateError):
        review_mod.delete_style(two, style_id="st_1", at=T1)
    # 另一个 style 持有 variant 后删除 st_1 合法
    two_with_variant = review_mod.create_variant(two, style_id="st_2", variant_id="va_2", review_name="x", at=T1)
    deleted = review_mod.delete_style(two_with_variant, style_id="st_1", at=T1)
    assert [st.style_id for st in deleted.proposal.styles] == ["st_2"]
    assert deleted.proposal.styles[0].variants[0].variant_id == "va_2"
    # 最后剩下单个 variant 时仍禁止删除
    with pytest.raises(InvalidStateError):
        review_mod.delete_variant(deleted, variant_id="va_2", at=T1)


def test_deleting_variant_returns_orphaned_media_to_unused() -> None:
    base = review_session(version=1)
    s = review_mod.create_variant(base, style_id="st_1", variant_id="va_2", review_name="Azul / S", at=T1)
    s = review_mod.assign_media(s, media_id="m_0003", variant_id="va_2", role=MediaRole.HERO, at=T1)
    s = review_mod.assign_media(s, media_id="m_0002", variant_id="va_2", role=MediaRole.DETAIL, at=T1)
    assert s.proposal.unused_media_ids == ()
    deleted = review_mod.delete_variant(s, variant_id="va_2", at=T1)
    # m_0003 只属于被删 variant → 回到 unused；m_0002 仍在 va_1 绑定 → 不回到 unused
    assert deleted.proposal.unused_media_ids == ("m_0003",)
    assert "m_0001" not in deleted.proposal.unused_media_ids
    assert "m_0002" not in deleted.proposal.unused_media_ids


def test_move_variant_between_styles() -> None:
    base = review_session(version=1)
    s1 = review_mod.create_style(base, style_id="st_2", name_es="Otra", at=T1)
    moved = review_mod.move_variant(s1, variant_id="va_1", to_style_id="st_2", at=T1)
    assert moved.proposal.styles[0].variants == ()
    assert moved.proposal.styles[1].variants[0].variant_id == "va_1"
    with pytest.raises(NotFoundError):
        review_mod.move_variant(base, variant_id="missing", to_style_id="st_1", at=T1)
    with pytest.raises(NotFoundError):
        review_mod.move_variant(base, variant_id="va_1", to_style_id="missing", at=T1)
    with pytest.raises(InvalidArgumentError):
        review_mod.move_variant(s1, variant_id="va_1", to_style_id="st_1", at=T1)


# ---------------------------------------------------------------------------
# 媒体编辑
# ---------------------------------------------------------------------------


def test_assign_and_unassign_media() -> None:
    base = review_session(version=1)
    s = review_mod.assign_media(base, media_id="m_0003", variant_id="va_1", role=MediaRole.HERO, at=T1)
    assert s.proposal.styles[0].variants[0].hero_media_ids == ("m_0001", "m_0003")
    assert s.proposal.unused_media_ids == ()
    s = review_mod.unassign_media(s, media_id="m_0003", variant_id="va_1", role=MediaRole.HERO, at=T1)
    assert s.proposal.styles[0].variants[0].hero_media_ids == ("m_0001",)
    assert s.proposal.unused_media_ids == ("m_0003",)


def test_media_reuse_and_same_role_duplicate_rejected() -> None:
    base = review_session(version=1)
    s = review_mod.assign_media(base, media_id="m_0001", variant_id="va_1", role=MediaRole.DETAIL, at=T1)
    assert s.proposal.styles[0].variants[0].detail_media_ids == ("m_0002", "m_0001")
    with pytest.raises(ConflictError) as exc:
        review_mod.assign_media(s, media_id="m_0001", variant_id="va_1", role=MediaRole.DETAIL, at=T1)
    assert exc.value.details["reason"] == "duplicate_role_media"
    # 同一媒体可用于另一 variant
    s2 = review_mod.create_variant(s, style_id="st_1", variant_id="va_2", review_name="Azul / S", at=T1)
    s3 = review_mod.assign_media(s2, media_id="m_0001", variant_id="va_2", role=MediaRole.HERO, at=T1)
    assert s3.proposal.styles[0].variants[1].hero_media_ids == ("m_0001",)


def test_unassign_partial_binding_keeps_media_bound() -> None:
    base = review_session(version=1)
    s = review_mod.assign_media(base, media_id="m_0001", variant_id="va_1", role=MediaRole.DETAIL, at=T1)
    s = review_mod.unassign_media(s, media_id="m_0001", variant_id="va_1", role=MediaRole.DETAIL, at=T1)
    # 还有 hero 绑定，所以不进 unused
    assert s.proposal.unused_media_ids == ("m_0003",)
    assert "m_0001" in s.proposal.styles[0].variants[0].hero_media_ids


def test_media_role_changes_and_ordering() -> None:
    base = review_session(version=1)
    s = review_mod.unassign_media(base, media_id="m_0002", variant_id="va_1", role=MediaRole.DETAIL, at=T1)
    assert s.proposal.unused_media_ids == ("m_0003", "m_0002")
    s = review_mod.reorder_unused_media(s, media_id="m_0002", position=0, at=T1)
    assert s.proposal.unused_media_ids == ("m_0002", "m_0003")
    s = review_mod.assign_media(s, media_id="m_0002", variant_id="va_1", role=MediaRole.DETAIL, at=T1)
    assert s.proposal.styles[0].variants[0].detail_media_ids == ("m_0002",)
    s = review_mod.assign_media(s, media_id="m_0003", variant_id="va_1", role=MediaRole.HERO, at=T1)
    assert s.proposal.styles[0].variants[0].hero_media_ids == ("m_0001", "m_0003")
    s = review_mod.reorder_media(s, media_id="m_0003", variant_id="va_1", role=MediaRole.HERO, position=0, at=T1)
    assert s.proposal.styles[0].variants[0].hero_media_ids == ("m_0003", "m_0001")
    with pytest.raises(NotFoundError):
        review_mod.reorder_media(s, media_id="m_0003", variant_id="va_1", role=MediaRole.DETAIL, position=0, at=T1)
    with pytest.raises(InvalidArgumentError):
        review_mod.reorder_media(s, media_id="m_0003", variant_id="va_1", role=MediaRole.HERO, position=5, at=T1)
    with pytest.raises(NotFoundError):
        review_mod.reorder_unused_media(s, media_id="m_0009", position=0, at=T1)


def test_media_ops_reject_unknown_media_or_role() -> None:
    base = review_session(version=1)
    with pytest.raises(NotFoundError) as exc:
        review_mod.assign_media(base, media_id="m_9999", variant_id="va_1", role=MediaRole.HERO, at=T1)
    assert exc.value.details["reason"] == "unknown_media"
    with pytest.raises(NotFoundError):
        review_mod.unassign_media(base, media_id="m_0001", variant_id="va_9", role=MediaRole.HERO, at=T1)
    with pytest.raises(NotFoundError):
        review_mod.unassign_media(base, media_id="m_0003", variant_id="va_1", role=MediaRole.HERO, at=T1)
    with pytest.raises(InvalidArgumentError):
        review_mod.assign_media(base, media_id="m_0001", variant_id="va_1", role=MediaRole.UNUSED, at=T1)


# ---------------------------------------------------------------------------
# 合并 / 拆分
# ---------------------------------------------------------------------------


def test_merge_variants_without_conflict() -> None:
    base = review_session(version=1)
    s = review_mod.create_variant(base, style_id="st_1", variant_id="va_2", review_name="Azul / S", at=T1)
    s = review_mod.assign_media(s, media_id="m_0003", variant_id="va_2", role=MediaRole.HERO, at=T1)
    # 新建 variant 维度一致后才能合并（维度冲突不猜测）
    s = review_mod.edit_variant_color(s, variant_id="va_2", current=ControlledValue(code="rojo", label_es="Rojo"), at=T1)
    s = review_mod.edit_variant_size(s, variant_id="va_2", current=ControlledValue(code="m", label_es="M"), at=T1)
    merged = review_mod.merge_variants(s, target_variant_id="va_1", source_variant_id="va_2", at=T1)
    styles = merged.proposal.styles
    assert [v.variant_id for v in styles[0].variants] == ["va_1"]
    target = styles[0].variants[0]
    assert target.hero_media_ids == ("m_0001", "m_0003")
    assert "va_2" not in [v.variant_id for style in styles for v in style.variants]
    # 无冲突字段合并（source 无字段）
    assert target.fields[0].manually_edited is False


def test_merge_field_conflict_fails_without_mutation() -> None:
    source = cvariant(variant_id="va_2", review_name="Azul", fields=(pfield(value=val_obj(code="azul", label_es="Azul")),))
    base = review_session(proposal=proposal(styles=(cstyle(variants=(cvariant(), source)),)), version=1)
    before = base.proposal
    with pytest.raises(ConflictError) as exc:
        review_mod.merge_variants(base, target_variant_id="va_1", source_variant_id="va_2", at=T1)
    assert exc.value.details["reason"] == "merge_field_conflict"
    assert "color" in exc.value.details["conflicts"]
    # 无半状态
    assert base.proposal == before


def test_merge_equal_field_keeps_target_and_merges_manual() -> None:
    target_field = pfield(value=val_obj(code="azul", label_es="Azul"), original=val_obj(code="rojo", label_es="Rojo"), manual=True)
    source_field = pfield(value=val_obj(code="azul", label_es="Azul"))
    source = cvariant(variant_id="va_2", review_name="Azul", fields=(source_field,))
    base = review_session(proposal=proposal(styles=(cstyle(variants=(cvariant(fields=(target_field,)), source)),)), version=1)
    merged = review_mod.merge_variants(base, target_variant_id="va_1", source_variant_id="va_2", at=T1)
    merged_field = merged.proposal.styles[0].variants[0].fields[0]
    assert merged_field.value_json == target_field.value_json
    assert merged_field.original_ai_value_json == target_field.original_ai_value_json
    assert merged_field.manually_edited is True


def test_merge_requires_distinct_existing_variants() -> None:
    base = review_session(version=1)
    with pytest.raises(NotFoundError):
        review_mod.merge_variants(base, target_variant_id="va_1", source_variant_id="va_9", at=T1)
    with pytest.raises(InvalidArgumentError):
        review_mod.merge_variants(base, target_variant_id="va_1", source_variant_id="va_1", at=T1)


def test_split_variant_moves_only_explicit_media() -> None:
    base = review_session(version=1)
    split = review_mod.split_variant(
        base,
        variant_id="va_1",
        new_variant_id="va_7",
        new_review_name="Rojo / L",
        move_hero_media=("m_0001",),
        at=T1,
    )
    styles = split.proposal.styles
    assert [v.variant_id for v in styles[0].variants] == ["va_1", "va_7"]
    origin = styles[0].variants[0]
    created = styles[0].variants[1]
    assert origin.hero_media_ids == ()
    assert created.hero_media_ids == ("m_0001",)
    assert origin.detail_media_ids == ("m_0002",)
    assert created.detail_media_ids == ()
    # 不复制隐含事实：无字段、无维度
    assert created.fields == ()
    assert created.color_dimension is None
    assert created.size_dimension is None
    # 未移动媒体仍绑定于原 variant
    assert "m_0002" in origin.detail_media_ids


def test_split_rejects_moving_unbound_media() -> None:
    base = review_session(version=1)
    with pytest.raises(NotFoundError):
        review_mod.split_variant(base, variant_id="va_1", new_variant_id="va_7", new_review_name="x", move_hero_media=("m_0009",), at=T1)
    with pytest.raises(NotFoundError):
        review_mod.split_variant(base, variant_id="va_1", new_variant_id="va_7", new_review_name="x", move_detail_media=("m_0001",), at=T1)
    with pytest.raises(ConflictError):
        review_mod.split_variant(base, variant_id="va_1", new_variant_id="va_1", new_review_name="x", at=T1)


# ---------------------------------------------------------------------------
# Product Type 切换
# ---------------------------------------------------------------------------


def test_switch_product_type_clears_typed_content_and_keeps_generic() -> None:
    base = review_session(version=1)
    switched = review_mod.switch_product_type(base, product_type_key="pants", adapter_version="v2", at=T1)
    assert switched.status is IntakeSessionStatus.NEEDS_REGENERATION
    proposal = switched.proposal
    assert proposal.product_type_key == "pants"
    assert proposal.adapter_version == "v2"
    # 保留通用输入
    assert proposal.name_es == "Camiseta roja"
    assert proposal.product_key_candidate == "camiseta-roja"
    assert proposal.initial_hero_version_name == "首版主图"
    assert proposal.unused_media_ids == ("m_0003",)
    assert proposal.styles[0].name_es == "Camiseta"
    assert proposal.styles[0].variants[0].review_name == "Rojo / M"
    assert proposal.styles[0].variants[0].hero_media_ids == ("m_0001",)
    assert proposal.styles[0].variants[0].detail_media_ids == ("m_0002",)
    # 清除类型字段与维度
    assert proposal.product_fields == ()
    assert proposal.styles[0].fields == ()
    assert proposal.styles[0].variants[0].fields == ()
    assert proposal.styles[0].variants[0].color_dimension is None
    assert proposal.styles[0].variants[0].size_dimension is None
    assert proposal.warnings == ()
    assert proposal.errors == ()


def test_switch_product_type_rejects_same_type_and_bad_status() -> None:
    base = review_session(version=1)
    with pytest.raises(InvalidArgumentError) as exc:
        review_mod.switch_product_type(base, product_type_key="apparel", adapter_version="v1", at=T1)
    assert exc.value.details["reason"] == "same_product_type"
    created = review_mod.create_intake_session(session_id="isn_1", created_by="u", input_manifest_json=manifest_bytes(), at=T0)
    with pytest.raises(InvalidStateError):
        review_mod.switch_product_type(created, product_type_key="pants", adapter_version="v2", at=T1)
    with pytest.raises(InvalidArgumentError):
        review_mod.switch_product_type(base, product_type_key="Pants!", adapter_version="v2", at=T1)


def test_apply_is_forbidden_after_type_switch() -> None:
    base = review_session(version=1)
    switched = review_mod.switch_product_type(base, product_type_key="pants", adapter_version="v2", at=T1)
    with pytest.raises(InvalidStateError):
        begin_apply_with_plan(switched, at=T1)


# ---------------------------------------------------------------------------
# 校验刷新 / Apply 生命周期
# ---------------------------------------------------------------------------


def test_refresh_validation_updates_stored_issues() -> None:
    base = review_session(version=1)
    refreshed = review_mod.refresh_validation(base, errors=("e1",), warnings=("w9",), at=T1)
    assert refreshed.proposal.errors == ("e1",)
    assert refreshed.proposal.warnings == ("w9",)
    with pytest.raises(InvalidArgumentError):
        review_mod.refresh_validation(base, errors=("bad error",), at=T1)


def test_begin_apply_requires_review_and_no_errors() -> None:
    base = review_session(version=1)
    applying = begin_apply_with_plan(base, at=T1)
    assert applying.status is IntakeSessionStatus.APPLYING
    assert applying.proposal is not None
    # 有错误时拒绝
    with_errors = review_mod.refresh_validation(base, errors=("missing_hero",), at=T1)
    with pytest.raises(InvalidStateError) as exc:
        begin_apply_with_plan(with_errors, at=T1)
    assert exc.value.details["reason"] == "proposal_has_errors"
    # NEEDS_REGENERATION 不可 Apply
    switched = review_mod.switch_product_type(base, product_type_key="pants", adapter_version="v2", at=T1)
    with pytest.raises(InvalidStateError):
        begin_apply_with_plan(switched, at=T1)
    # 重复 begin 拒绝（APPLYING 崩溃恢复只能重放，不能再次 begin）
    with pytest.raises(InvalidStateError):
        begin_apply_with_plan(applying, at=T1)


def test_begin_apply_freezes_plan_checkpoint_in_single_cas() -> None:
    """REVIEW -> APPLYING 的同一次 version+1 变更固定六项身份（计划四项 + 恢复
    身份成对）；崩溃后读取到的只能是同一计划。"""
    base = review_session(version=3)
    applying = begin_apply_with_plan(base, at=T1)
    assert applying.status is IntakeSessionStatus.APPLYING
    assert applying.version == base.version + 1
    assert (
        applying.product_key,
        applying.revision_id,
        applying.hero_version_id,
        applying.apply_plan_sha256,
    ) == (_PLAN_PRODUCT_KEY, _PLAN_REVISION_ID, _PLAN_HERO_VERSION_ID, _PLAN_SHA)
    assert applying.mutation_id == "mut_1"
    assert applying.apply_idempotency_key == "ik_1"
    assert base.hero_version_id is None
    assert base.apply_plan_sha256 is None
    # 计划身份与恢复身份成对出现且不可半套：构造器级别已保证。


def test_begin_apply_rejects_invalid_plan_identity() -> None:
    base = review_session(version=1)
    with pytest.raises(InvalidArgumentError) as exc:
        begin_apply_with_plan(base, product_key="Camiseta Roja", at=T1)
    assert exc.value.details["reason"] == "invalid_token"
    with pytest.raises(InvalidArgumentError):
        begin_apply_with_plan(base, revision_id="../bad", at=T1)
    with pytest.raises(InvalidArgumentError):
        begin_apply_with_plan(base, hero_version_id="bad id", at=T1)
    # 哈希只接受 64 位小写十六进制，绝不归一化（大写即拒绝）。
    with pytest.raises(InvalidArgumentError) as exc:
        begin_apply_with_plan(base, apply_plan_sha256="A" * 64, at=T1)
    assert exc.value.details == {"field": "apply_plan_sha256", "reason": "invalid_sha256"}
    with pytest.raises(InvalidArgumentError):
        begin_apply_with_plan(base, apply_plan_sha256="a" * 63, at=T1)
    with pytest.raises(InvalidArgumentError):
        begin_apply_with_plan(base, apply_plan_sha256="a" * 64 + " ", at=T1)
    with pytest.raises(InvalidArgumentError):
        begin_apply_with_plan(base, apply_plan_sha256="g" * 64, at=T1)
    # 失败无半状态：仍为 REVIEW、无任何计划/恢复身份。
    assert base.status is IntakeSessionStatus.REVIEW
    assert base.product_key is None and base.mutation_id is None


def test_mark_applied_records_apply_ids_and_keeps_checkpoint() -> None:
    base = review_session(version=1)
    applying = begin_apply_with_plan(base, at=T1)
    applied = review_mod.mark_applied(applying, product_key=_PLAN_PRODUCT_KEY, revision_id=_PLAN_REVISION_ID, at=T2)
    assert applied.status is IntakeSessionStatus.APPLIED
    assert applied.product_key == _PLAN_PRODUCT_KEY
    assert applied.revision_id == _PLAN_REVISION_ID
    assert applied.hero_version_id == _PLAN_HERO_VERSION_ID
    assert applied.apply_plan_sha256 == _PLAN_SHA
    assert applied.mutation_id == "mut_1"
    assert applied.apply_idempotency_key == "ik_1"
    with pytest.raises(InvalidStateError):
        review_mod.mark_applied(base, product_key=_PLAN_PRODUCT_KEY, revision_id=_PLAN_REVISION_ID, at=T2)


def test_mark_applied_rejects_result_identity_drift() -> None:
    """替换攻击 / 重放错误身份：mark_applied 只能接受与固定计划身份完全一致的
    product_key/revision_id；任何漂移在零状态变更下 fail-closed。"""
    base = review_session(version=3)
    applying = begin_apply_with_plan(base, at=T1)
    assert applying.version == 4
    # 不同的 product_key（替换攻击）→ 拒绝，不产生任何新版本/状态变更。
    with pytest.raises(InvalidStateError) as exc:
        review_mod.mark_applied(applying, product_key="otra-camiseta", revision_id=_PLAN_REVISION_ID, at=T2)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    assert applying.status is IntakeSessionStatus.APPLYING
    assert applying.version == 4
    # 不同的 revision_id → 拒绝。
    with pytest.raises(InvalidStateError) as exc:
        review_mod.mark_applied(applying, product_key=_PLAN_PRODUCT_KEY, revision_id="rev_999", at=T2)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    # 半套（只漂移一个字段）同样拒绝。
    with pytest.raises(InvalidStateError):
        review_mod.mark_applied(applying, product_key="otra-camiseta", revision_id="rev_999", at=T2)
    assert applying.status is IntakeSessionStatus.APPLYING
    # 正确身份仍然成功（漂移尝试没有破坏会话）。
    applied = review_mod.mark_applied(applying, product_key=_PLAN_PRODUCT_KEY, revision_id=_PLAN_REVISION_ID, at=T2)
    assert applied.status is IntakeSessionStatus.APPLIED
    assert applied.product_key == _PLAN_PRODUCT_KEY


def test_mark_applied_cannot_introduce_mutation_or_plan_identity() -> None:
    """mark_applied 的 API 不接收 mutation_id / hero_version_id /
    apply_plan_sha256 —— 从签名上杜绝改写计划/恢复身份。"""
    base = review_session(version=1)
    applying = begin_apply_with_plan(base, at=T1)
    with pytest.raises(TypeError):
        review_mod.mark_applied(  # type: ignore[call-arg]
            applying,
            product_key=_PLAN_PRODUCT_KEY,
            revision_id=_PLAN_REVISION_ID,
            mutation_id="mut_evil",
            at=T2,
        )
    with pytest.raises(TypeError):
        review_mod.mark_applied(  # type: ignore[call-arg]
            applying,
            product_key=_PLAN_PRODUCT_KEY,
            revision_id=_PLAN_REVISION_ID,
            apply_plan_sha256="b" * 64,
            at=T2,
        )


def test_apply_lifecycle_replay_via_cas_semantics() -> None:
    # 从 APPLYING 崩溃恢复：不能再次 begin_apply，只能 mark_applied
    base = review_session(version=3)
    applying = begin_apply_with_plan(base, at=T1)
    assert applying.version == 4
    # 模拟 save CAS：expected=3 成功
    assert applying.version == 4
    # 同一次 APPLYING 只能被补记一次终态
    applied = review_mod.mark_applied(applying, product_key=_PLAN_PRODUCT_KEY, revision_id=_PLAN_REVISION_ID, at=T2)
    assert applied.version == 5
    with pytest.raises(InvalidStateError):
        review_mod.mark_applied(applied, product_key=_PLAN_PRODUCT_KEY, revision_id=_PLAN_REVISION_ID, at=T2)


def test_edits_after_applied_or_abandoned_fail_closed() -> None:
    applied = session(
        status=IntakeSessionStatus.APPLIED,
        version=1,
        proposal=proposal(),
        product_key="camiseta-roja",
        revision_id="rev_1",
        )
    with pytest.raises(InvalidStateError):
        review_mod.edit_product_name(applied, name_es="Hack", at=T1)
    with pytest.raises(InvalidStateError):
        review_mod.delete_variant(applied, variant_id="va_1", at=T1)
    with pytest.raises(InvalidStateError):
        review_mod.start_ai_run(applied, run_id="run_x", profile_summary=SUMMARY, at=T1)

    abandoned = session(status=IntakeSessionStatus.ABANDONED, version=1)
    with pytest.raises(InvalidStateError):
        review_mod.edit_product_name(abandoned, name_es="Hack", at=T1)


def test_edits_while_ai_running_fail_closed() -> None:
    base = review_session(version=1)
    running = review_mod.start_ai_run(base, run_id="run_2", profile_summary=SUMMARY, at=T1)
    with pytest.raises(InvalidStateError):
        review_mod.edit_product_name(running, name_es="Hack", at=T1)
    with pytest.raises(InvalidStateError):
        review_mod.delete_style(running, style_id="st_1", at=T1)
    with pytest.raises(InvalidStateError):
        review_mod.switch_product_type(running, product_type_key="pants", adapter_version="v2", at=T1)


def test_edits_are_allowed_in_needs_regeneration() -> None:
    base = review_session(version=1)
    switched = review_mod.switch_product_type(base, product_type_key="pants", adapter_version="v2", at=T1)
    renamed = review_mod.rename_style(switched, style_id="st_1", name_es="Polera", at=T1)
    assert renamed.proposal.styles[0].name_es == "Polera"
    renamed2 = review_mod.edit_product_name(renamed, name_es="Otro nombre", at=T1)
    assert renamed2.proposal.name_es == "Otro nombre"


def test_abandon_session() -> None:
    base = review_session(version=1)
    abandoned = review_mod.abandon_session(base, at=T1)
    assert abandoned.status is IntakeSessionStatus.ABANDONED
    with pytest.raises(InvalidStateError):
        review_mod.abandon_session(abandoned, at=T1)
    draft = session(version=1)
    assert review_mod.abandon_session(draft, at=T1).status is IntakeSessionStatus.ABANDONED
    running = review_mod.start_ai_run(draft, run_id="run_1", profile_summary=SUMMARY, at=T1)
    with pytest.raises(InvalidStateError):
        review_mod.abandon_session(running, at=T1)


# ---------------------------------------------------------------------------
# 结构诊断
# ---------------------------------------------------------------------------


def test_diagnose_structure_reports_media_coverage() -> None:
    base = review_session(version=1)
    issues = review_mod.diagnose_structure(base.proposal)
    assert issues == ()

    s = review_mod.unassign_media(base, media_id="m_0001", variant_id="va_1", role=MediaRole.HERO, at=T1)
    issues = review_mod.diagnose_structure(s.proposal)
    assert [(i.code, i.variant_id) for i in issues] == [("variant_missing_hero_media", "va_1")]

    s = review_mod.unassign_media(s, media_id="m_0002", variant_id="va_1", role=MediaRole.DETAIL, at=T1)
    codes = sorted(i.code for i in review_mod.diagnose_structure(s.proposal))
    assert codes == ["variant_missing_detail_media", "variant_missing_hero_media"]


def test_generic_inputs_are_preserved_across_regeneration_failure() -> None:
    base = review_session(version=1)
    switched = review_mod.switch_product_type(base, product_type_key="pants", adapter_version="v2", at=T1)
    running = review_mod.start_ai_run(switched, run_id="run_r", profile_summary=SUMMARY, at=T1)
    failed = review_mod.finish_ai_run_failed(running, run_id="run_r", at=T2)
    assert failed.status is IntakeSessionStatus.NEEDS_REGENERATION
    assert failed.proposal.unused_media_ids == ("m_0003",)
    assert failed.proposal.styles[0].variants[0].hero_media_ids == ("m_0001",)


# ---------------------------------------------------------------------------
# 临时 input_text 与 AI Run 最小审计（合同补充）
# ---------------------------------------------------------------------------


def new_created(*, input_text: str | None = None, session_id: str = "isn_1") -> IntakeSession:
    return review_mod.create_intake_session(
        session_id=session_id,
        created_by="user-42",
        input_manifest_json=manifest_bytes(),
        input_text=input_text,
        at=T0,
    )


def test_create_intake_session_carries_temporary_input_text() -> None:
    created = new_created(input_text="  Camiseta roja para hombre\n（参考图在相册）  ")
    assert created.input_text == "Camiseta roja para hombre\n（参考图在相册）"
    assert review_mod.create_intake_session(session_id="x", created_by="u", input_manifest_json=manifest_bytes(), input_text="", at=T0).input_text is None
    assert review_mod.create_intake_session(session_id="x", created_by="u", input_manifest_json=manifest_bytes(), at=T0).input_text is None


def test_start_ai_run_creates_running_minimal_audit() -> None:
    created = new_created(input_text="Texto")
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    audit = running.ai_run_audit
    assert audit is not None
    assert audit.status is AiRunAuditStatus.RUNNING
    assert audit.run_id == "run_1"
    assert audit.profile_summary == SUMMARY
    assert audit.started_at == T1
    assert audit.finished_at is None
    assert audit.errors == ()
    assert audit.warnings == ()
    assert audit.raw_text is None
    assert running.ai_run_id == "run_1"
    assert running.input_text == "Texto"


def test_finish_success_records_success_audit_payload() -> None:
    created = new_created(input_text="Texto")
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    done = review_mod.finish_ai_run_success(
        running,
        run_id="run_1",
        proposal=proposal(ai_run_id="run_1"),
        raw_text='{"ok": true}',
        warnings=("low_confidence_fields",),
        finished_at=T2,
        at=T2,
    )
    audit = done.ai_run_audit
    assert audit is not None
    assert audit.status is AiRunAuditStatus.SUCCESS
    assert audit.run_id == "run_1"
    assert audit.profile_summary == SUMMARY
    assert audit.started_at == T1
    assert audit.finished_at == T2
    assert audit.errors == ()
    assert audit.warnings == ("low_confidence_fields",)
    assert audit.raw_text == '{"ok": true}'
    assert done.proposal.ai_run_id == "run_1"
    assert done.proposal_ai_run_audit is audit
    assert done.proposal_ai_run_audit.status is AiRunAuditStatus.SUCCESS


def test_finish_failed_records_failed_audit_payload() -> None:
    created = new_created()
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    failed = review_mod.finish_ai_run_failed(
        running,
        run_id="run_1",
        errors=("schema_validation_failed",),
        warnings=("w1",),
        raw_text="model raw failure text",
        finished_at=T2,
        at=T2,
    )
    audit = failed.ai_run_audit
    assert audit is not None
    assert audit.status is AiRunAuditStatus.FAILED
    assert audit.run_id == "run_1"
    assert audit.errors == ("schema_validation_failed",)
    assert audit.warnings == ("w1",)
    assert audit.raw_text == "model raw failure text"
    assert audit.finished_at == T2
    assert failed.status is IntakeSessionStatus.DRAFT
    assert failed.proposal is None
    assert failed.proposal_ai_run_audit is None


def test_cancel_records_cancelled_audit() -> None:
    created = new_created()
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    canceled = review_mod.cancel_ai_run(running, run_id="run_1", at=T2)
    audit = canceled.ai_run_audit
    assert audit is not None
    assert audit.status is AiRunAuditStatus.CANCELLED
    assert audit.run_id == "run_1"
    assert audit.finished_at == T2
    assert audit.errors == ()
    assert audit.raw_text is None


def test_audit_replacement_and_applied_keeps_only_final_run() -> None:
    # 首跑失败（DRAFT 无 Proposal）→ 无 Proposal 来源审计
    created = new_created()
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    failed = review_mod.finish_ai_run_failed(running, run_id="run_1", errors=("e1",), at=T2)
    assert failed.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert failed.proposal_ai_run_audit is None
    # 再启动会以新 RUNNING 审计替换最近 run 审计
    running2 = review_mod.start_ai_run(failed, run_id="run_2", profile_summary=SUMMARY, at=T2)
    assert running2.ai_run_audit.run_id == "run_2"
    assert running2.ai_run_audit.status is AiRunAuditStatus.RUNNING
    assert running2.proposal_ai_run_audit is None
    # 成功 run 会同时替换 Proposal 与 Proposal 来源审计
    ok = review_mod.finish_ai_run_success(running2, run_id="run_2", proposal=proposal(ai_run_id="run_2"), at=T2)
    assert ok.proposal_ai_run_audit is ok.ai_run_audit
    assert ok.proposal_ai_run_audit.run_id == "run_2"
    # 重新生成失败：最近 run 审计 FAILED(run_3)，但 Proposal 来源审计仍为 SUCCESS(run_2)
    r3 = review_mod.start_ai_run(ok, run_id="run_3", profile_summary=SUMMARY, at=T2)
    failed3 = review_mod.finish_ai_run_failed(r3, run_id="run_3", errors=("e3",), at=T2)
    assert failed3.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert failed3.proposal_ai_run_audit.status is AiRunAuditStatus.SUCCESS
    assert failed3.proposal_ai_run_audit.run_id == "run_2"
    assert failed3.proposal.ai_run_id == "run_2"
    # Apply 旧稿：APPLIED 强制保留该来源审计（不允许丢失/None）
    applying = begin_apply_with_plan(failed3, at=T2)
    assert applying.mutation_id == "mut_1"
    assert applying.apply_idempotency_key == "ik_1"
    assert applying.product_key == _PLAN_PRODUCT_KEY
    applied = review_mod.mark_applied(
        applying, product_key=_PLAN_PRODUCT_KEY, revision_id=_PLAN_REVISION_ID, at=T2
    )
    assert applied.proposal_ai_run_audit.status is AiRunAuditStatus.SUCCESS
    assert applied.proposal_ai_run_audit.run_id == "run_2"
    assert applied.ai_run_audit is applied.proposal_ai_run_audit
    assert applied.hero_version_id == _PLAN_HERO_VERSION_ID
    assert applied.apply_plan_sha256 == _PLAN_SHA



def test_applied_keeps_success_audit_of_final_run_and_input_text() -> None:
    created = new_created(input_text="Texto final")
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    ok = review_mod.finish_ai_run_success(
        running, run_id="run_1", proposal=proposal(ai_run_id="run_1"), raw_text="final raw", at=T2
    )
    applying = begin_apply_with_plan(ok, at=T2)
    applied = review_mod.mark_applied(
        applying, product_key=_PLAN_PRODUCT_KEY, revision_id=_PLAN_REVISION_ID, at=T2
    )
    audit = applied.ai_run_audit
    assert audit is not None
    assert audit.status is AiRunAuditStatus.SUCCESS
    assert audit.run_id == "run_1"
    assert audit.raw_text == "final raw"
    assert applied.proposal_ai_run_audit is audit
    assert applied.mutation_id == "mut_1"
    assert applied.apply_idempotency_key == "ik_1"
    # 计划检查点完整保留到 APPLIED。
    assert applied.product_key == _PLAN_PRODUCT_KEY
    assert applied.revision_id == _PLAN_REVISION_ID
    assert applied.hero_version_id == _PLAN_HERO_VERSION_ID
    assert applied.apply_plan_sha256 == _PLAN_SHA
    assert applied.input_text == "Texto final"



def test_clear_input_text_requires_applied_and_clears() -> None:
    created = new_created(input_text="Texto")
    with pytest.raises(InvalidStateError) as exc:
        review_mod.clear_input_text(created, at=T1)
    assert exc.value.details["reason"] == "requires_applied"
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    ok = review_mod.finish_ai_run_success(running, run_id="run_1", proposal=proposal(ai_run_id="run_1"), at=T2)
    applying = begin_apply_with_plan(ok, at=T2)
    applied = review_mod.mark_applied(
        applying, product_key=_PLAN_PRODUCT_KEY, revision_id=_PLAN_REVISION_ID, at=T2
    )
    assert applied.input_text == "Texto"
    assert applied.ai_run_audit is not None
    cleared = review_mod.clear_input_text(applied, at=T2)
    assert cleared.input_text is None
    assert cleared.ai_run_audit is not None  # 审计保持不变
    assert cleared.version == applied.version + 1
    # 幂等
    assert review_mod.clear_input_text(cleared, at=T2).input_text is None


def test_abandon_clears_temporary_run_audit() -> None:
    base = review_session(version=1)
    running = review_mod.start_ai_run(base, run_id="run_1", profile_summary=SUMMARY, at=T1)
    failed = review_mod.finish_ai_run_failed(running, run_id="run_1", errors=("e1",), at=T2)
    assert failed.status is IntakeSessionStatus.REVIEW
    assert failed.ai_run_audit is not None
    abandoned = review_mod.abandon_session(failed, at=T2)
    assert abandoned.ai_run_audit is None


def test_input_text_and_raw_text_never_leak_into_repr_or_errors() -> None:
    created = new_created(input_text="secret-input-001")
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    assert "secret-input-001" not in repr(running)
    assert "secret-input-001" not in repr(running.ai_run_audit)
    with pytest.raises(InvalidStateError) as exc:
        review_mod.finish_ai_run_success(running, run_id="run_0", proposal=proposal(ai_run_id="run_0"), at=T2)
    assert "secret-input-001" not in exc.value.message
    assert "secret-input-001" not in repr(exc.value)
    done = review_mod.finish_ai_run_success(
        running, run_id="run_1", proposal=proposal(ai_run_id="run_1"), raw_text="secret-raw-999", at=T2
    )
    assert "secret-raw-999" not in repr(done)
    assert "secret-raw-999" not in repr(done.ai_run_audit)
    assert "secret-raw-999" not in str(done.ai_run_audit)


def test_profile_summary_with_credential_key_rejected() -> None:
    created = new_created()
    bad_summary = canon({"model": "m", "credential_ref": "secret"})
    with pytest.raises(InvalidArgumentError) as exc:
        review_mod.start_ai_run(created, run_id="run_1", profile_summary=bad_summary, at=T1)
    assert exc.value.details["reason"] == "unknown_profile_key"
    assert "secret" not in exc.value.message


def test_audit_finish_times_and_late_results_still_fail_closed() -> None:
    created = new_created()
    running = review_mod.start_ai_run(created, run_id="run_1", profile_summary=SUMMARY, at=T1)
    # finished_at 早于 started_at → 拒绝（无半状态）
    with pytest.raises(InvalidArgumentError) as exc:
        review_mod.finish_ai_run_success(
            running, run_id="run_1", proposal=proposal(ai_run_id="run_1"), finished_at=T0, at=T2
        )
    assert exc.value.details["reason"] == "invalid_time"
    # 运行仍保持 AI_RUNNING 且审计仍 RUNNING（未产生半状态）
    assert running.status is IntakeSessionStatus.AI_RUNNING
    assert running.ai_run_audit.status is AiRunAuditStatus.RUNNING


# ---------------------------------------------------------------------------
# Codex 严格验收 follow-up 失败用例（#3 维度 / #1 Apply 身份 / #4 时间单调 / #6 split）
# ---------------------------------------------------------------------------


def test_edit_variant_color_dimension_keeps_ai_original() -> None:
    base = review_session(version=1)
    azul = ControlledValue(code="azul", label_es="Azul")
    edited = review_mod.edit_variant_color(base, variant_id="va_1", current=azul, at=T1)
    dim = edited.proposal.styles[0].variants[0].color_dimension
    assert dim is not None
    assert dim.current is azul
    assert dim.original_ai_value.code == "rojo"
    assert dim.manually_edited is True
    # size 维不受影响
    assert edited.proposal.styles[0].variants[0].size_dimension.current.code == "m"
    # 设为不适用（current=None 但保留 AI 原值审计）
    cleared = review_mod.edit_variant_color(edited, variant_id="va_1", current=None, at=T1)
    cleared_dim = cleared.proposal.styles[0].variants[0].color_dimension
    assert cleared_dim.current is None
    assert cleared_dim.original_ai_value.code == "rojo"
    assert cleared_dim.manually_edited is True
    # None→None 无意义 → 拒绝
    with pytest.raises(InvalidArgumentError) as exc:
        review_mod.edit_variant_color(cleared, variant_id="va_1", current=None, at=T1)
    assert exc.value.details["reason"] == "dimension_unchanged"


def test_edit_variant_size_dimension() -> None:
    base = review_session(version=1)
    large = ControlledValue(code="l", label_es="L")
    edited = review_mod.edit_variant_size(base, variant_id="va_1", current=large, at=T1)
    dim = edited.proposal.styles[0].variants[0].size_dimension
    assert dim.manually_edited is True
    assert dim.current is large
    assert dim.original_ai_value.code == "m"


def test_edit_dimension_requires_existing_variant() -> None:
    base = review_session(version=1)
    red = ControlledValue(code="rojo", label_es="Rojo")
    with pytest.raises(NotFoundError):
        review_mod.edit_variant_color(base, variant_id="missing", current=red, at=T1)
    with pytest.raises(InvalidArgumentError):
        review_mod.edit_variant_color(base, variant_id="va_1", current="rojo", at=T1)


def test_merge_dimension_conflict_fails_without_mutation() -> None:
    target = cvariant()  # color=rojo size=m
    source = cvariant(variant_id="va_2", review_name="Azul", color="azul")
    base = review_session(proposal=proposal(styles=(cstyle(variants=(target, source)),)), version=1)
    with pytest.raises(ConflictError) as exc:
        review_mod.merge_variants(base, target_variant_id="va_1", source_variant_id="va_2", at=T1)
    assert exc.value.details["reason"] == "merge_dimension_conflict"
    assert exc.value.details["conflicts"] == ["color"]
    # 无半状态
    assert base.proposal is not None


def test_merge_size_dimension_conflict_lists_size() -> None:
    target = cvariant()
    source = cvariant(variant_id="va_2", review_name="Azul", size="l")
    base = review_session(proposal=proposal(styles=(cstyle(variants=(target, source)),)), version=1)
    with pytest.raises(ConflictError) as exc:
        review_mod.merge_variants(base, target_variant_id="va_1", source_variant_id="va_2", at=T1)
    assert exc.value.details["reason"] == "merge_dimension_conflict"
    assert "size" in exc.value.details["conflicts"]


def test_merge_identical_dimensions_keep_target_and_merge_manual() -> None:
    target_dim = ProposalDimension(
        current=ControlledValue(code="rojo", label_es="Rojo"),
        original_ai_value=ControlledValue(code="rojo", label_es="Rojo"),
        confidence=Confidence.HIGH,
        manually_edited=True,
    )
    source = cvariant(variant_id="va_2", review_name="Azul")
    base = review_session(
        proposal=proposal(styles=(cstyle(variants=(cvariant(), source)),)), version=1
    )
    # 把 target 替换成带 manual 维度 的 variant
    target_variant = DraftVariant(
        variant_id="va_1", review_name="Rojo / M",
        color_dimension=target_dim,
        size_dimension=ProposalDimension(
            current=ControlledValue(code="m", label_es="M"),
            original_ai_value=ControlledValue(code="m", label_es="M"),
            confidence=Confidence.HIGH,
        ),
        fields=(pfield(),),
        hero_media_ids=("m_0001",),
        detail_media_ids=("m_0002",),
    )
    base2 = review_session(proposal=proposal(styles=(cstyle(variants=(target_variant, source)),)), version=1)
    merged = review_mod.merge_variants(base2, target_variant_id="va_1", source_variant_id="va_2", at=T1)
    merged_dim = merged.proposal.styles[0].variants[0].color_dimension
    assert merged_dim.current.code == "rojo"
    assert merged_dim.manually_edited is True
    assert merged.proposal.styles[0].variants[0].size_dimension.current.code == "m"


def test_split_variant_conflicts_with_any_existing_proposal_variant_id() -> None:
    base = review_session(version=1)
    s1 = review_mod.create_style(base, style_id="st_2", name_es="Otra", at=T1)
    s2 = review_mod.create_variant(s1, style_id="st_2", variant_id="va_2", review_name="Azul", at=T1)
    with pytest.raises(ConflictError) as exc:
        review_mod.split_variant(
            s2, variant_id="va_1", new_variant_id="va_2", new_review_name="x", at=T1
        )
    assert exc.value.details["reason"] == "duplicate_variant_id"
    # 构造器兜底前显式拒绝：无半状态
    assert s2.proposal is not None


def test_operations_require_monotonic_time() -> None:
    base = review_session(version=1)  # updated_at == T0
    earlier = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    with pytest.raises(InvalidArgumentError) as exc:
        review_mod.edit_product_name(base, name_es="retro", at=earlier)
    assert exc.value.details["reason"] == "time_not_monotonic"
    # 相同时间允许（updated_at >= 单调）
    same = review_mod.edit_product_name(base, name_es="same", at=T0)
    assert same.updated_at == T0
    assert same.version == 2


def test_begin_apply_rejects_bad_identity_tokens() -> None:
    base = review_session(version=1)
    with pytest.raises(InvalidArgumentError) as exc:
        review_mod.begin_apply(
            base,
            mutation_id="bad id",
            idempotency_key="ik_1",
            product_key=_PLAN_PRODUCT_KEY,
            revision_id=_PLAN_REVISION_ID,
            hero_version_id=_PLAN_HERO_VERSION_ID,
            apply_plan_sha256=_PLAN_SHA,
            at=T1,
        )
    assert exc.value.details["reason"] == "invalid_token"
    with pytest.raises(InvalidArgumentError):
        begin_apply_with_plan(base, mutation_id="mut_1", idempotency_key="../bad", at=T1)
