"""S3-03A Intake Session / Proposal 不可变数据合同测试（纯 Application，无 IO）。

覆盖（细化合同 §2/§3 + 任务合同第 2/3 点）：
- IntakeSession 状态、乐观并发 version、字段与状态间不变量；
- ProposalDraft / DraftStyle / DraftVariant / ProposalField / 证据 / 受控值
  构造即严格验证（token、文本、canonical JSON、enum、结构不变量）；
- 不可变性、repr 不泄漏动态内容、错误 details 稳定且不回显输入；
- IntakeSessionRepository 仅冻结 runtime_checkable Protocol。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta

import pytest

from commerce_ops.application.contracts.errors import InvalidArgumentError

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
    IntakeSessionRepository,
    IntakeSessionStatus,
    MediaRole,
    ProposalDraft,
    ProposalDimension,
    ProposalField,
    PROFILE_SUMMARY_KEYS,
)

UTC = timezone.utc


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_bytes(*, extra: dict | None = None) -> bytes:
    doc: dict = {"lang": "es-CL", "media": [{"media_id": "m_0001", "status": "accepted"}]}
    if extra:
        doc.update(extra)
    return json.dumps(doc).encode("utf-8")


def val_obj(**kw: object) -> str:
    base: dict[str, object] = {"code": "rojo", "label_es": "Rojo"}
    base.update(kw)
    return canon(base)


def evidence(*, source_id: str = "sha_" + "a" * 62) -> EvidenceItem:
    return EvidenceItem(
        evidence_type="product_image",
        source_id=source_id,
        summary_zh="主图显示颜色为红色",
    )


def proposal_field(
    *,
    field_key: str = "color",
    value: str | None = None,
    original: str | None = None,
    manually_edited: bool = False,
    confidence: object = Confidence.HIGH,
) -> ProposalField:
    value_text = value if value is not None else val_obj()
    original_text = original if original is not None else value_text
    return ProposalField(
        field_key=field_key,
        value_json=value_text,
        original_ai_value_json=original_text,
        label_zh="颜色",
        explanation_zh="商品主色。",
        confidence=confidence,
        evidence=(evidence(),),
        warning_codes=("low_confidence",),
        manually_edited=manually_edited,
    )


def draft_variant(
    *,
    variant_id: str = "va_1",
    review_name: str = "Rojo / M",
    hero: tuple[str, ...] = ("m_0001",),
    detail: tuple[str, ...] = ("m_0002",),
    with_fields: bool = True,
    color: str | None = "rojo",
    size: str | None = "m",
) -> DraftVariant:
    color_dimension = (
        ProposalDimension(
            current=ControlledValue(code=color, label_es=color.capitalize()),
            original_ai_value=ControlledValue(code=color, label_es=color.capitalize()),
            confidence=Confidence.HIGH,
        )
        if color is not None
        else None
    )
    size_dimension = (
        ProposalDimension(
            current=ControlledValue(code=size, label_es=size.upper()),
            original_ai_value=ControlledValue(code=size, label_es=size.upper()),
            confidence=Confidence.HIGH,
        )
        if size is not None
        else None
    )
    return DraftVariant(
        variant_id=variant_id,
        review_name=review_name,
        color_dimension=color_dimension,
        size_dimension=size_dimension,
        fields=(proposal_field(),) if with_fields else (),
        hero_media_ids=hero,
        detail_media_ids=detail,
    )


def draft_style(
    *,
    style_id: str = "st_1",
    name_es: str = "Camiseta",
    variants: tuple[DraftVariant, ...] = (draft_variant(),),
) -> DraftStyle:
    return DraftStyle(style_id=style_id, name_es=name_es, variants=variants)


def make_proposal(
    *,
    styles: tuple[DraftStyle, ...] = (draft_style(),),
    ai_run_id: str = "run_1",
    product_type_key: str = "apparel",
    adapter_version: str = "v1",
    key_candidate: str = "camiseta-roja",
    name_es: str = "Camiseta roja",
    unused: tuple[str, ...] = ("m_0003",),
    warnings: tuple[str, ...] = ("low_confidence_fields",),
    errors: tuple[str, ...] = (),
    initial_hero_version_name: str = "首版主图",
) -> ProposalDraft:
    return ProposalDraft(
        ai_run_id=ai_run_id,
        product_type_key=product_type_key,
        adapter_version=adapter_version,
        product_key_candidate=key_candidate,
        name_es=name_es,
        initial_hero_version_name=initial_hero_version_name,
        product_fields=(proposal_field(field_key="brand", value=canon({"code": "nike", "label_es": "Nike"}), original=canon({"code": "nike", "label_es": "Nike"})),),
        styles=styles,
        unused_media_ids=unused,
        warnings=warnings,
        errors=errors,
    )


def t(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


FULL_SUMMARY = canon(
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


def make_session(
    *,
    session_id: str = "isn_0001",
    created_by: str = "user-42",
    input_manifest: bytes | None = None,
    status: object = IntakeSessionStatus.DRAFT,
    version: int = 0,
    proposal: ProposalDraft | None = None,
    **kw: object,
) -> IntakeSession:
    """构造测试 Session：proposal 存在时自动补充匹配的 SUCCESS 来源审计；
    APPLIED 自动补全 mutation_id/apply_idempotency_key 与来源审计。"""
    payload = input_manifest if input_manifest is not None else manifest_bytes()
    proposal_audit = kw.pop("proposal_ai_run_audit", None)
    explicit_audit = kw.pop("ai_run_audit", None)
    resolved_status = None
    if isinstance(status, IntakeSessionStatus):
        resolved_status = status
    elif isinstance(status, str):
        try:
            resolved_status = IntakeSessionStatus(status)
        except ValueError:
            resolved_status = None  # 让 IntakeSession 构造器给出稳定 unknown_enum
    is_applied = resolved_status is IntakeSessionStatus.APPLIED
    if proposal is not None and proposal_audit is None:
        proposal_audit = _success_audit_for(proposal.ai_run_id)
    if proposal_audit is not None:
        kw["proposal_ai_run_audit"] = proposal_audit
    if explicit_audit is not None:
        kw["ai_run_audit"] = explicit_audit
    elif is_applied and proposal_audit is not None:
        kw["ai_run_audit"] = proposal_audit
    if is_applied:
        kw.setdefault("mutation_id", "mut_1")
        kw.setdefault("apply_idempotency_key", "ik_1")
    return IntakeSession(
        session_id=session_id,
        created_by=created_by,
        input_manifest_json=payload,
        status=status,
        version=version,
        proposal=proposal,
        **kw,
    )


def _success_audit_for(run_id: str) -> AiRunAudit:
    return audit_builder(
        run_id=run_id,
        status=AiRunAuditStatus.SUCCESS,
        started=datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC),
        finished=datetime(2026, 9, 5, 8, 5, 0, tzinfo=UTC),
    )


# Apply 计划检查点 fixture 值：APPLYING/APPLIED 必须成套携带，其余状态必须全空。
PLAN_PRODUCT_KEY = "camiseta-roja"
PLAN_REVISION_ID = "rev_1"
PLAN_HERO_VERSION_ID = "hero_1"
PLAN_SHA = "a" * 64


def plan_kwargs(**overrides: object) -> dict[str, object]:
    """返回一套合法 Apply 计划检查点 kwargs（可覆盖单个字段制造漂移）。"""
    kwargs: dict[str, object] = {
        "product_key": PLAN_PRODUCT_KEY,
        "revision_id": PLAN_REVISION_ID,
        "hero_version_id": PLAN_HERO_VERSION_ID,
        "apply_plan_sha256": PLAN_SHA,
    }
    kwargs.update(overrides)
    return kwargs


def review_session(proposal: ProposalDraft | None = None, **kw: object) -> IntakeSession:
    return make_session(
        status=IntakeSessionStatus.REVIEW,
        proposal=proposal if proposal is not None else make_proposal(),
        **kw,
    )


def audit_builder(
    *,
    run_id: str = "run_9",
    status: object = AiRunAuditStatus.RUNNING,
    started: datetime | None = None,
    finished: datetime | None = None,
    errors: object = (),
    warnings: object = (),
    raw_text: object = None,
    summary: str | None = None,
) -> AiRunAudit:
    summary_text = summary if summary is not None else FULL_SUMMARY
    started_at = started if started is not None else datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    return AiRunAudit(
        run_id=run_id,
        profile_summary=summary_text,
        status=status,
        started_at=started_at,
        finished_at=finished,
        errors=errors,
        warnings=warnings,
        raw_text=raw_text,
    )


# ---------------------------------------------------------------------------
# 会话构造与状态不变量
# ---------------------------------------------------------------------------


def test_new_session_defaults_to_draft_version_zero() -> None:
    session = make_session()
    assert session.status is IntakeSessionStatus.DRAFT
    assert session.version == 0
    assert session.proposal is None
    assert session.ai_run_id is None
    assert session.resume_status is None
    assert session.product_key is None
    assert session.source_revision_id is None
    assert session.created_at == session.updated_at
    assert session.created_at.tzinfo is not None


def test_session_status_tokens_are_frozen() -> None:
    assert [s.value for s in IntakeSessionStatus] == [
        "draft",
        "ai_running",
        "review",
        "needs_regeneration",
        "applying",
        "applied",
        "abandoned",
    ]
    assert Confidence.HIGH.value == "high"
    assert Confidence.MEDIUM.value == "medium"
    assert Confidence.LOW.value == "low"
    assert MediaRole.HERO.value == "hero"
    assert MediaRole.DETAIL.value == "detail"
    assert MediaRole.UNUSED.value == "unused"
    assert FieldScope.PRODUCT.value == "product"
    assert FieldScope.STYLE.value == "style"
    assert FieldScope.VARIANT.value == "variant"


def test_repr_never_leaks_dynamic_content() -> None:
    session = review_session()
    for obj in (
        session,
        session.proposal,
        session.proposal.styles[0],
        session.proposal.styles[0].variants[0],
        session.proposal.styles[0].variants[0].fields[0],
        session.proposal.styles[0].variants[0].fields[0].evidence[0],
    ):
        text = repr(obj)
        assert type(obj).__name__ in text
        assert "<redacted>" in text
        for leaked in ("isn_0001", "user-42", "rojo", "Rojo", "Camiseta", "m_0001"):
            assert leaked not in text


def test_session_draft_cannot_carry_a_proposal() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(status=IntakeSessionStatus.DRAFT, proposal=make_proposal())
    assert exc.value.details["reason"] == "proposal_not_allowed_in_draft"


def test_ai_running_requires_run_and_resume_status() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(status=IntakeSessionStatus.AI_RUNNING)
    assert exc.value.details["reason"] == "invalid_status_invariants"

    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.AI_RUNNING,
            ai_run_id="run_9",
            resume_status=IntakeSessionStatus.REVIEW,
            proposal=None,
        )

    session = make_session(
        status=IntakeSessionStatus.AI_RUNNING,
        ai_run_id="run_9",
        resume_status=IntakeSessionStatus.REVIEW,
        proposal=make_proposal(),
        ai_run_audit=audit_builder(run_id="run_9"),
    )
    assert session.ai_run_id == "run_9"
    assert session.resume_status is IntakeSessionStatus.REVIEW
    assert session.ai_run_audit is not None
    assert session.ai_run_audit.status is AiRunAuditStatus.RUNNING


def test_ai_running_requires_matching_running_audit() -> None:
    # 缺审计 / 审计 run_id 不匹配 / 终态审计 → 全部拒绝
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(
            status=IntakeSessionStatus.AI_RUNNING,
            ai_run_id="run_9",
            resume_status=IntakeSessionStatus.REVIEW,
            proposal=make_proposal(),
        )
    assert exc.value.details["reason"] == "invalid_status_invariants"
    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.AI_RUNNING,
            ai_run_id="run_9",
            resume_status=IntakeSessionStatus.REVIEW,
            proposal=make_proposal(),
            ai_run_audit=audit_builder(run_id="run_other"),
        )
    finished_audit = audit_builder(
        run_id="run_9",
        status=AiRunAuditStatus.SUCCESS,
        started=datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC),
        finished=datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC),
    )
    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.AI_RUNNING,
            ai_run_id="run_9",
            resume_status=IntakeSessionStatus.REVIEW,
            proposal=make_proposal(),
            ai_run_audit=finished_audit,
        )


def test_running_audit_only_allowed_while_ai_running() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(
            status=IntakeSessionStatus.REVIEW,
            proposal=make_proposal(),
            ai_run_audit=audit_builder(run_id="run_9"),
        )
    assert exc.value.details["reason"] == "invalid_status_invariants"


def test_resume_status_must_be_recoverable_status() -> None:
    for bad in (
        IntakeSessionStatus.AI_RUNNING,
        IntakeSessionStatus.APPLYING,
        IntakeSessionStatus.APPLIED,
        IntakeSessionStatus.ABANDONED,
    ):
        with pytest.raises(InvalidArgumentError):
            make_session(
                status=IntakeSessionStatus.AI_RUNNING,
                ai_run_id="run_9",
                resume_status=bad,
                proposal=make_proposal(),
                ai_run_audit=audit_builder(run_id="run_9"),
            )


def test_non_running_sessions_may_keep_finished_audit() -> None:
    finished_audit = audit_builder(
        run_id="run_9",
        status=AiRunAuditStatus.FAILED,
        started=datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC),
        finished=datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC),
        errors=("e1",),
    )
    session = make_session(status=IntakeSessionStatus.DRAFT, ai_run_audit=finished_audit)
    assert session.ai_run_audit.status is AiRunAuditStatus.FAILED


def test_applied_requires_matching_success_proposal_audit() -> None:
    proposal_draft = make_proposal(ai_run_id="run_7")
    success_audit = audit_builder(
        run_id="run_7",
        status=AiRunAuditStatus.SUCCESS,
        started=datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC),
        finished=datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC),
    )
    ok = make_session(
        status=IntakeSessionStatus.APPLIED,
        proposal=proposal_draft,
        product_key="camiseta-roja",
        revision_id="rev_1",
        hero_version_id="hero_1",
        apply_plan_sha256=PLAN_SHA,
        mutation_id="mut_1",
        ai_run_audit=success_audit,
        proposal_ai_run_audit=success_audit,
    )
    assert ok.ai_run_audit is success_audit
    assert ok.proposal_ai_run_audit is success_audit
    # APPLIED 必须存在与 proposal.ai_run_id 匹配的 SUCCESS proposal 审计，不允许 None
    # APPLIED 必须存在与 proposal.ai_run_id 匹配的 SUCCESS proposal 审计，不允许 None
    fixed = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    with pytest.raises(InvalidArgumentError):
        IntakeSession(
            session_id="isn_1",
            created_by="u",
            input_manifest_json=manifest_bytes(),
            status=IntakeSessionStatus.APPLIED,
            proposal=proposal_draft,
            product_key="camiseta-roja",
            revision_id="rev_1",
            hero_version_id="hero_1",
            apply_plan_sha256=PLAN_SHA,
            mutation_id="mut_1",
            apply_idempotency_key="ik_1",
            created_at=fixed,
            updated_at=fixed,
        )
    # proposal 审计 run 与 proposal.ai_run_id 不匹配 → 拒绝
    mismatched = audit_builder(
        run_id="run_other",
        status=AiRunAuditStatus.SUCCESS,
        started=datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC),
        finished=datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC),
    )
    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.APPLIED,
            proposal=proposal_draft,
            product_key="camiseta-roja",
            revision_id="rev_1",
            hero_version_id="hero_1",
            apply_plan_sha256=PLAN_SHA,
            mutation_id="mut_1",
            proposal_ai_run_audit=mismatched,
        )
    # ai_run_audit 与来源审计不一致 → 拒绝（APPLIED 只永久保留来源审计）
    failed_audit = audit_builder(
        run_id="run_7",
        status=AiRunAuditStatus.FAILED,
        started=datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC),
        finished=datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC),
        errors=("e1",),
    )
    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.APPLIED,
            proposal=proposal_draft,
            product_key="camiseta-roja",
            revision_id="rev_1",
            hero_version_id="hero_1",
            apply_plan_sha256=PLAN_SHA,
            mutation_id="mut_1",
            proposal_ai_run_audit=success_audit,
            ai_run_audit=failed_audit,
        )
    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.APPLIED,
            proposal=proposal_draft,
            product_key="camiseta-roja",
            revision_id="rev_1",
            hero_version_id="hero_1",
            apply_plan_sha256=PLAN_SHA,
            mutation_id="mut_1",
            proposal_ai_run_audit=success_audit,
            ai_run_audit=mismatched,
        )


def test_ai_run_id_only_while_running() -> None:
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.REVIEW, ai_run_id="run_9", proposal=make_proposal())


def test_applied_requires_apply_ids_and_proposal() -> None:
    # APPLIED 缺计划身份（product_key/revision_id/hero/plan sha）→ 拒绝。
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(status=IntakeSessionStatus.APPLIED, proposal=make_proposal())
    assert exc.value.details["reason"] == "invalid_status_invariants"
    # APPLYING 缺恢复身份成对 → 拒绝。
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.APPLYING, proposal=make_proposal())
    # APPLYING 有恢复身份但缺计划身份 → 拒绝。
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(
            status=IntakeSessionStatus.APPLYING,
            proposal=make_proposal(),
            mutation_id="mut_1",
            apply_idempotency_key="ik_1",
        )
    assert exc.value.details["reason"] == "invalid_status_invariants"


def test_apply_ids_are_kebab_or_opaque_and_lowercase_normalized() -> None:
    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.APPLIED,
            proposal=make_proposal(),
            product_key="Camiseta Roja",
            revision_id="rev_1",
            hero_version_id="hero_1",
            apply_plan_sha256=PLAN_SHA,
            mutation_id="mut_1",
        )
    # 大写 key 归一为小写
    session = make_session(
        status=IntakeSessionStatus.APPLIED,
        proposal=make_proposal(),
        product_key="CAMISETA-ROJA",
        revision_id="rev_1",
        hero_version_id="hero_1",
        apply_plan_sha256=PLAN_SHA,
        mutation_id="mut_1",
    )
    assert session.product_key == "camiseta-roja"
    assert session.hero_version_id == "hero_1"
    assert session.apply_plan_sha256 == PLAN_SHA


def test_source_revision_id_optional_but_validated() -> None:
    session = make_session(source_revision_id="rev_42")
    assert session.source_revision_id == "rev_42"
    with pytest.raises(InvalidArgumentError):
        make_session(source_revision_id="../rev/42")


def test_version_must_be_non_negative_int() -> None:
    with pytest.raises(InvalidArgumentError):
        make_session(version=-1)
    with pytest.raises(InvalidArgumentError):
        make_session(version=True)
    with pytest.raises(InvalidArgumentError):
        make_session(version=1.5)


def test_times_must_be_timezone_aware_and_normalized_to_utc() -> None:
    local = datetime(2026, 9, 5, 10, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    session = make_session(created_at=local, updated_at=local)
    assert session.created_at == datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    with pytest.raises(InvalidArgumentError):
        make_session(created_at=datetime(2026, 9, 5, 10, 0, 0))
    with pytest.raises(InvalidArgumentError):
        make_session(created_at="2026-09-05T10:00:00Z")


def test_input_manifest_requires_strict_json_object_bytes() -> None:
    session = make_session(input_manifest=b'{"lang": "es-CL"}')
    assert session.input_manifest_json == b'{"lang": "es-CL"}'

    with pytest.raises(InvalidArgumentError) as exc:
        make_session(input_manifest=b'{"a": 1, "a": 2}')
    assert exc.value.details["reason"] == "duplicate_key"

    for payload in (
        b"",
        "not bytes".encode("utf-8"),
        b"\xff\xfe",
        b"[]",
        b'"x"',
        b"42",
        b"null",
        b'{"a": NaN}',
        b'{"a": Infinity}',
        b'{"a": -Infinity}',
        b'{"a": 1e999}',
    ):
        with pytest.raises(InvalidArgumentError):
            make_session(input_manifest=payload)


def test_input_manifest_is_opaque_strict_object_but_not_required_sorted() -> None:
    # 有意的非排序键也允许（对齐 files.py 快照语义：strict object，非 canonical 排序）
    unsorted = b'{"z": 1, "a": 2, "media": [1.5, {"x": [true, null]}]}'
    assert make_session(input_manifest=unsorted).input_manifest_json == unsorted


def test_identity_fields_are_cleaned_and_validated() -> None:
    assert make_session(session_id="  isn_1  ").session_id == "isn_1"
    with pytest.raises(InvalidArgumentError):
        make_session(session_id="")
    with pytest.raises(InvalidArgumentError):
        make_session(session_id="has space")
    with pytest.raises(InvalidArgumentError):
        make_session(created_by="user\n42")
    assert make_session(created_by="  user-42  ").created_by == "user-42"


def test_unknown_status_token_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(status="teleported")
    assert exc.value.details["reason"] == "unknown_enum"


# ---------------------------------------------------------------------------
# 会话不可变性
# ---------------------------------------------------------------------------


def test_session_is_immutable() -> None:
    session = review_session()
    with pytest.raises(Exception):
        session.status = IntakeSessionStatus.ABANDONED  # type: ignore[misc]
    proposal = session.proposal
    assert proposal is not None
    with pytest.raises(Exception):
        proposal.styles = ()  # type: ignore[misc]
    variant = session.proposal.styles[0].variants[0]
    with pytest.raises(Exception):
        variant.hero_media_ids = ("other",)  # type: ignore[misc]
    field = variant.fields[0]
    with pytest.raises(Exception):
        field.value_json = "{}"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Proposal / Style / Variant / Field / 证据构造校验
# ---------------------------------------------------------------------------


def test_proposal_requires_structure() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ProposalDraft(
            ai_run_id="run_1",
            product_type_key="apparel",
            adapter_version="v1",
            product_key_candidate="camiseta-roja",
            name_es="Camiseta roja",
            styles=(),
        )
    assert exc.value.details["reason"] == "requires_style"

    with pytest.raises(InvalidArgumentError) as exc:
        ProposalDraft(
            ai_run_id="run_1",
            product_type_key="apparel",
            adapter_version="v1",
            product_key_candidate="camiseta-roja",
            name_es="Camiseta roja",
            styles=(DraftStyle(style_id="st_1", name_es="Sin variantes"),),
        )
    assert exc.value.details["reason"] == "requires_variant"


def test_proposal_defaults_hero_version_name() -> None:
    proposal = make_proposal()
    assert proposal.initial_hero_version_name == "首版主图"
    assert proposal.generated_at.tzinfo is not None
    assert proposal.product_fields[0].field_key == "brand"


def test_product_key_candidate_must_be_lowercase_kebab() -> None:
    for bad in ("Camiseta Roja", "camiseta_roja", "camiseta roja", "camiseta.Roja", "-camiseta", "camiseta-"):
        with pytest.raises(InvalidArgumentError):
            make_proposal(key_candidate=bad)


def test_names_and_texts_are_cleaned_and_capped() -> None:
    proposal = make_proposal(name_es="  Camiseta roja  ")
    assert proposal.name_es == "Camiseta roja"
    assert proposal.initial_hero_version_name == "首版主图"
    with pytest.raises(InvalidArgumentError):
        make_proposal(name_es="")
    with pytest.raises(InvalidArgumentError):
        make_proposal(name_es="bad\x01name")
    with pytest.raises(InvalidArgumentError):
        make_proposal(name_es="x" * 2001)
    with pytest.raises(InvalidArgumentError):
        make_proposal(initial_hero_version_name="x" * 401)


def test_duplicate_ids_rejected() -> None:
    two_styles = (draft_style(style_id="st_1"), draft_style(style_id="st_1", variants=(draft_variant(variant_id="va_2"),)))
    with pytest.raises(InvalidArgumentError) as exc:
        make_proposal(styles=two_styles)
    assert exc.value.details["reason"] == "duplicate_style_id"

    style = DraftStyle(
        style_id="st_1",
        name_es="A",
        variants=(draft_variant(variant_id="va_1"), draft_variant(variant_id="va_1", hero=("m_0009",), detail=("m_0008",))),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        make_proposal(styles=(style,))
    assert exc.value.details["reason"] == "duplicate_variant_id"

    cross_style = DraftStyle(
        style_id="st_2",
        name_es="B",
        variants=(draft_variant(variant_id="va_1", hero=("m_0009",), detail=("m_0008",)),),
    )
    with pytest.raises(InvalidArgumentError):
        make_proposal(styles=(draft_style(), cross_style))


def test_media_role_duplicates_and_unused_conflicts_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        draft_variant(hero=("m_0001", "m_0001"))
    assert exc.value.details["reason"] == "duplicate_media_id"

    with pytest.raises(InvalidArgumentError):
        draft_variant(detail=("m_0002", "m_0002"))

    with pytest.raises(InvalidArgumentError) as exc:
        make_proposal(unused=("m_0001",))  # m_0001 同时被 va_1 主图绑定
    assert exc.value.details["reason"] == "bound_media_in_unused"

    with pytest.raises(InvalidArgumentError):
        make_proposal(unused=("m_0003", "m_0003"))

    with pytest.raises(InvalidArgumentError):
        make_proposal(unused=("../escape",))


def test_cross_role_and_cross_variant_media_reuse_is_allowed() -> None:
    variant = draft_variant(hero=("m_0001",), detail=("m_0001", "m_0002"))
    style = draft_style(variants=(variant, draft_variant(variant_id="va_2", hero=("m_0001",), detail=("m_0004",))))
    proposal = make_proposal(styles=(style,))
    assert proposal.styles[0].variants[1].hero_media_ids == ("m_0001",)


def test_field_value_json_must_be_canonical_object_text() -> None:
    good = val_obj()
    with pytest.raises(InvalidArgumentError):
        proposal_field(value='"just a string"')
    with pytest.raises(InvalidArgumentError):
        proposal_field(value="[1,2]")
    with pytest.raises(InvalidArgumentError):
        proposal_field(value='{"code": "rojo", "code": "azul"}')
    with pytest.raises(InvalidArgumentError):
        proposal_field(value='{"code": NaN}')
    with pytest.raises(InvalidArgumentError):
        proposal_field(value='{"code": 1e999}')
    with pytest.raises(InvalidArgumentError):
        proposal_field(value='{"num": 1.5}')
    with pytest.raises(InvalidArgumentError):
        proposal_field(value='{"num": 42.0}')
    with pytest.raises(InvalidArgumentError):
        proposal_field(value='{"b": 2, "a": 1}')  # 非排序 = 非 canonical
    assert proposal_field(value=good).value_json == good


def test_field_original_must_be_canonical_too() -> None:
    with pytest.raises(InvalidArgumentError):
        proposal_field(original='{"z": 1, "a": 1}')
    assert proposal_field(value=val_obj(code="azul", label_es="Azul"), original=val_obj(code="rojo", label_es="Rojo"), manually_edited=True)


def test_manual_edit_flag_invariant() -> None:
    # 未人工编辑时 value 必须等于 AI 原始建议
    with pytest.raises(InvalidArgumentError) as exc:
        proposal_field(value=val_obj(code="azul", label_es="Azul"), original=val_obj(code="rojo", label_es="Rojo"))
    assert exc.value.details["reason"] == "manually_edited_invariant"


def test_confidence_enum_validation() -> None:
    assert proposal_field(confidence="low").confidence is Confidence.LOW
    with pytest.raises(InvalidArgumentError) as exc:
        proposal_field(confidence="certain")
    assert exc.value.details["reason"] == "unknown_enum"


def test_warning_codes_must_be_unique_machine_tokens() -> None:
    with pytest.raises(InvalidArgumentError):
        ProposalField(
            field_key="color",
            value_json=val_obj(),
            original_ai_value_json=val_obj(),
            label_zh="颜色",
            explanation_zh="x",
            confidence=Confidence.HIGH,
            warning_codes=("low_confidence", "low_confidence"),
        )
    with pytest.raises(InvalidArgumentError):
        ProposalField(
            field_key="color",
            value_json=val_obj(),
            original_ai_value_json=val_obj(),
            label_zh="颜色",
            explanation_zh="x",
            confidence=Confidence.HIGH,
            warning_codes=("bad code",),
        )


def test_evidence_validation() -> None:
    with pytest.raises(InvalidArgumentError):
        EvidenceItem(evidence_type="Bad Type", source_id="s1", summary_zh="x")
    with pytest.raises(InvalidArgumentError):
        EvidenceItem(evidence_type="image", source_id="../s1", summary_zh="x")
    with pytest.raises(InvalidArgumentError):
        EvidenceItem(evidence_type="image", source_id="s1", summary_zh="")


def test_controlled_value_validation() -> None:
    assert ControlledValue(code="rojo", label_es="Rojo").code == "rojo"
    with pytest.raises(InvalidArgumentError):
        ControlledValue(code="../rojo", label_es="Rojo")
    with pytest.raises(InvalidArgumentError):
        ControlledValue(code="rojo", label_es="")


def test_duplicate_field_keys_within_a_container_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        DraftVariant(
            variant_id="va_1",
            review_name="Rojo",
            fields=(proposal_field(), proposal_field(field_key="color", value=val_obj(code="azul", label_es="Azul"))),
            hero_media_ids=("m_1",),
            detail_media_ids=("m_2",),
        )
    assert exc.value.details["reason"] == "duplicate_field_key"


def test_proposal_level_warnings_errors_are_ordered_unique_tokens() -> None:
    proposal = make_proposal(warnings=("w1", "w2"), errors=("e1",))
    assert proposal.warnings == ("w1", "w2")
    assert proposal.errors == ("e1",)
    with pytest.raises(InvalidArgumentError):
        make_proposal(warnings=("w1", "w1"))
    with pytest.raises(InvalidArgumentError):
        make_proposal(errors=("bad error",))


def test_review_session_requires_proposal() -> None:
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.REVIEW)
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.NEEDS_REGENERATION)
    assert make_session(status=IntakeSessionStatus.ABANDONED).status is IntakeSessionStatus.ABANDONED


def test_session_and_proposal_equality_is_structural() -> None:
    fixed = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    assert make_session(created_at=fixed, updated_at=fixed) == make_session(created_at=fixed, updated_at=fixed)
    shared = make_proposal()
    a = review_session(created_at=fixed, updated_at=fixed, proposal=shared)
    b = review_session(created_at=fixed, updated_at=fixed, proposal=shared)
    assert a == b
    other2 = review_session(created_at=fixed, updated_at=fixed, proposal=make_proposal(warnings=("different",)))
    assert a != other2


# ---------------------------------------------------------------------------
# Repository Protocol（只冻结接口）
# ---------------------------------------------------------------------------


def test_intake_session_repository_is_runtime_checkable_protocol() -> None:
    assert isinstance(IntakeSessionRepository, type)
    assert hasattr(IntakeSessionRepository, "__protocol_attrs__") or hasattr(IntakeSessionRepository, "_is_protocol")


def test_repository_protocol_members_exist() -> None:
    for method in ("create", "get", "save", "get_by_mutation_id"):
        assert method in IntakeSessionRepository.__protocol_attrs__


def test_protocol_annotations_mention_session_and_version() -> None:
    import typing

    hints = typing.get_type_hints(IntakeSessionRepository.create)
    assert "IntakeSession" in repr(hints["session"]) or "session" in hints
    hints_save = typing.get_type_hints(IntakeSessionRepository.save)
    assert hints_save["expected_version"] is int




# ---------------------------------------------------------------------------
# 临时 input_text / AI Run 最小审计 / Apply 身份 / 维度 / 时间单调
# （Codex 严格验收 follow-up：先写失败测试）
# ---------------------------------------------------------------------------


def test_input_text_is_temporary_and_validated() -> None:
    session = make_session(input_text="  Camiseta roja\n参考图已上传  ")
    assert session.input_text == "Camiseta roja\n参考图已上传"
    assert make_session(input_text="").input_text is None
    assert make_session(input_text="   ").input_text is None
    assert make_session().input_text is None
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(input_text="a\x00b")
    assert exc.value.details["reason"] == "control_characters"
    with pytest.raises(InvalidArgumentError):
        make_session(input_text="x" * 200_001)


def test_session_and_audit_repr_never_leak_inputs_or_raw_text() -> None:
    running = audit_builder(run_id="run_1")
    assert "run_1" not in repr(running) and "<redacted>" in repr(running)
    with_input = IntakeSession(
        session_id="isn_1",
        created_by="u",
        input_manifest_json=manifest_bytes(),
        status=IntakeSessionStatus.AI_RUNNING,
        ai_run_id="run_1",
        resume_status=IntakeSessionStatus.DRAFT,
        input_text="secret-input-7",
        ai_run_audit=running,
    )
    assert "secret-input-7" not in repr(with_input)
    assert "secret-input-7" not in str(with_input)
    finished = audit_builder(
        run_id="run_1", status=AiRunAuditStatus.SUCCESS, raw_text="secret-raw-8",
        started=datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC),
        finished=datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC),
    )
    assert "secret-raw-8" not in repr(finished)
    assert "secret-raw-8" not in str(finished)


def test_audit_profile_summary_requires_all_whitelisted_keys() -> None:
    started = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    # 合法：恰好全部白名单键
    ok_audit = AiRunAudit(run_id="r1", profile_summary=FULL_SUMMARY, status=AiRunAuditStatus.RUNNING, started_at=started)
    assert ok_audit.profile_summary == FULL_SUMMARY
    assert set(PROFILE_SUMMARY_KEYS) == {
        "profile_key", "task_type", "provider_kind", "base_url", "model",
        "prompt_version", "schema_version", "capabilities",
    }
    # 空对象 / 缺键拒绝
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(run_id="r1", profile_summary="{}", status=AiRunAuditStatus.RUNNING, started_at=started)
    assert exc.value.details["reason"] == "missing_profile_key"
    missing = canon({"profile_key": "p", "provider_kind": "lm_studio", "model": "m"})
    with pytest.raises(InvalidArgumentError) as exc2:
        AiRunAudit(run_id="r1", profile_summary=missing, status=AiRunAuditStatus.RUNNING, started_at=started)
    assert exc2.value.details["reason"] == "missing_profile_key"
    # 多余键（含敏感键）拒绝
    with pytest.raises(InvalidArgumentError) as exc3:
        AiRunAudit(
            run_id="r1",
            profile_summary=canon(dict(__import__("json").loads(FULL_SUMMARY), credential_ref="x")),
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
        )
    assert exc3.value.details["reason"] == "unknown_profile_key"
    # capabilities 值类型校验
    broken = canon(dict(__import__("json").loads(FULL_SUMMARY), capabilities=["text", 1]))
    with pytest.raises(InvalidArgumentError) as exc4:
        AiRunAudit(run_id="r1", profile_summary=broken, status=AiRunAuditStatus.RUNNING, started_at=started)
    assert exc4.value.details["reason"] == "invalid_type"


def test_audit_errors_and_warnings_use_stable_machine_codes() -> None:
    started = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    finished = datetime(2026, 9, 5, 8, 5, 0, tzinfo=UTC)
    audit = AiRunAudit(
        run_id="r1", profile_summary=FULL_SUMMARY, status=AiRunAuditStatus.FAILED,
        started_at=started, finished_at=finished,
        errors=("schema_error", "schema_error"), warnings=("w1",),
    )
    assert audit.errors == ("schema_error", "schema_error")  # 保序允许重复
    for bad in ("has space", "Upper", "1start", "free text"):
        with pytest.raises(InvalidArgumentError) as exc:
            AiRunAudit(
                run_id="r1", profile_summary=FULL_SUMMARY, status=AiRunAuditStatus.FAILED,
                started_at=started, finished_at=finished, errors=(bad,),
            )
        assert exc.value.details["reason"] == "invalid_token"


def test_audit_status_and_running_invariants() -> None:
    assert [s.value for s in AiRunAuditStatus] == ["running", "success", "failed", "cancelled", "manual"]
    started = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    finished = datetime(2026, 9, 5, 8, 5, 0, tzinfo=UTC)
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1", profile_summary=FULL_SUMMARY, status=AiRunAuditStatus.RUNNING,
            started_at=started, finished_at=finished,
        )
    assert exc.value.details["reason"] == "invalid_running_audit"
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1", profile_summary=FULL_SUMMARY, status=AiRunAuditStatus.SUCCESS, started_at=started,
        )
    assert exc.value.details["reason"] == "requires_finished_at"
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1", profile_summary=FULL_SUMMARY, status=AiRunAuditStatus.SUCCESS,
            started_at=finished, finished_at=started,
        )
    assert exc.value.details["reason"] == "invalid_time"
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(run_id="r1", profile_summary=FULL_SUMMARY, status="teleported", started_at=started)
    assert exc.value.details["reason"] == "unknown_enum"


# ---------------------------------------------------------------------------
# ProposalDimension（唯一 color/size 选择；Codex follow-up #3）
# ---------------------------------------------------------------------------


def test_proposal_dimension_validation() -> None:
    red = ControlledValue(code="rojo", label_es="Rojo")
    dim = ProposalDimension(current=red, original_ai_value=red, confidence=Confidence.HIGH)
    assert dim.current == red
    assert dim.original_ai_value == red
    assert dim.manually_edited is False
    # 未人工编辑时 current == original（不变量）
    with pytest.raises(InvalidArgumentError) as exc:
        ProposalDimension(
            current=ControlledValue(code="azul", label_es="Azul"),
            original_ai_value=red,
            confidence=Confidence.HIGH,
        )
    assert exc.value.details["reason"] == "manually_edited_invariant"
    # 人工编辑允许与 original 不同并保留 original
    edited = ProposalDimension(
        current=ControlledValue(code="azul", label_es="Azul"),
        original_ai_value=red,
        confidence=Confidence.HIGH,
        manually_edited=True,
    )
    assert edited.manually_edited is True
    # 允许不适用（current/original None 且相互一致）
    none_dim = ProposalDimension(current=None, original_ai_value=None, confidence=None)
    assert none_dim.current is None
    # warning_codes 唯一 machine token；空 code 拒绝
    with pytest.raises(InvalidArgumentError):
        ProposalDimension(
            current=red, original_ai_value=red, confidence=Confidence.HIGH,
            warning_codes=("low", "low"),
        )
    with pytest.raises(InvalidArgumentError):
        ProposalDimension(current=red, original_ai_value=red, confidence=Confidence.HIGH, warning_codes=("bad code",))
    # repr 不泄漏
    assert "rojo" not in repr(edited)


def test_variant_carries_single_color_and_size_dimensions() -> None:
    variant = draft_variant()
    assert variant.color_dimension is not None
    assert variant.color_dimension.current.code == "rojo"
    assert variant.size_dimension is not None
    assert variant.size_dimension.current.code == "m"
    # 无 color_candidates / size_candidates 字段
    assert not hasattr(variant, "color_candidates")
    # 维度不适用时可 None
    bare = DraftVariant(variant_id="va_2", review_name="Sin color", color_dimension=None, size_dimension=None)
    assert bare.color_dimension is None
    assert bare.size_dimension is None


# ---------------------------------------------------------------------------
# Apply 身份（Codex follow-up #1）
# ---------------------------------------------------------------------------


def test_apply_identity_only_allowed_when_applying_or_applied() -> None:
    proposal_draft = make_proposal()
    # 恢复身份（mutation_id / apply_idempotency_key）与计划身份（product_key /
    # revision_id / hero_version_id / apply_plan_sha256）都只允许 APPLYING/APPLIED。
    for status_kwargs in (
        dict(status=IntakeSessionStatus.REVIEW, proposal=proposal_draft),
        dict(status=IntakeSessionStatus.NEEDS_REGENERATION, proposal=proposal_draft),
        dict(status=IntakeSessionStatus.DRAFT),
        dict(status=IntakeSessionStatus.ABANDONED),
    ):
        with pytest.raises(InvalidArgumentError):
            make_session(**status_kwargs, mutation_id="mut_1")
        with pytest.raises(InvalidArgumentError):
            make_session(**status_kwargs, mutation_id="mut_1", apply_idempotency_key="ik_1")
        with pytest.raises(InvalidArgumentError):
            make_session(**status_kwargs, **plan_kwargs())
    # AI_RUNNING 也不得携带任何 Apply 身份。
    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.AI_RUNNING,
            ai_run_id="run_9",
            resume_status=IntakeSessionStatus.DRAFT,
            proposal=None,
            mutation_id="mut_1",
            apply_idempotency_key="ik_1",
        )
    # 半套恢复身份拒绝
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.APPLYING, proposal=proposal_draft, mutation_id="mut_1")
    # 其它状态只夹带单个计划字段也拒绝（夹带任何一项即 fail-closed）。
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.REVIEW, proposal=proposal_draft, hero_version_id="hero_1")
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.DRAFT, apply_plan_sha256=PLAN_SHA)
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.ABANDONED, product_key=PLAN_PRODUCT_KEY)
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.NEEDS_REGENERATION, proposal=proposal_draft, revision_id="rev_1")


def test_applying_requires_complete_plan_checkpoint() -> None:
    """APPLYING 必须成套携带计划四项 + 恢复身份成对；任何半套组合 fail-closed。"""
    proposal_draft = make_proposal()
    base_identity = dict(status=IntakeSessionStatus.APPLYING, proposal=proposal_draft, mutation_id="mut_1", apply_idempotency_key="ik_1")
    for incomplete in (
        plan_kwargs(product_key=None),
        plan_kwargs(revision_id=None),
        plan_kwargs(hero_version_id=None),
        plan_kwargs(apply_plan_sha256=None),
        {"product_key": PLAN_PRODUCT_KEY},
        {"product_key": PLAN_PRODUCT_KEY, "revision_id": PLAN_REVISION_ID},
        {"hero_version_id": PLAN_HERO_VERSION_ID, "apply_plan_sha256": PLAN_SHA},
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            make_session(**base_identity, **incomplete)
        assert exc.value.details["reason"] == "invalid_status_invariants"
    ok = make_session(**base_identity, **plan_kwargs())
    assert ok.status is IntakeSessionStatus.APPLYING


def test_apply_plan_sha256_accepts_only_lowercase_64_hex_without_normalization() -> None:
    """apply_plan_sha256：只接受 64 位小写十六进制，绝不归一化/改写输入。"""
    proposal_draft = make_proposal()
    base_identity = dict(status=IntakeSessionStatus.APPLYING, proposal=proposal_draft, mutation_id="mut_1", apply_idempotency_key="ik_1", product_key=PLAN_PRODUCT_KEY, revision_id=PLAN_REVISION_ID, hero_version_id=PLAN_HERO_VERSION_ID)
    session = make_session(**base_identity, apply_plan_sha256="a" * 64)
    assert session.apply_plan_sha256 == "a" * 64
    # 大写输入不会被静默小写（归一化）→ 拒绝。
    for bad in ("A" * 64, "a" * 63, "a" * 65, "z" * 64, "a" * 32 + " " * 32, " " + "a" * 63, "", "a" * 64 + "\n"):
        with pytest.raises(InvalidArgumentError) as exc:
            make_session(**base_identity, apply_plan_sha256=bad)
        assert exc.value.details == {"field": "apply_plan_sha256", "reason": "invalid_sha256"}
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(**base_identity, apply_plan_sha256=42)  # type: ignore[arg-type]
    assert exc.value.details == {"field": "apply_plan_sha256", "reason": "invalid_type"}
    # 合法（小写 hex）值按原样保存。
    mixed = "0123456789abcdef" * 4
    kept = make_session(**base_identity, apply_plan_sha256=mixed)
    assert kept.apply_plan_sha256 == mixed


def test_hero_version_id_and_plan_ids_are_validated_tokens() -> None:
    proposal_draft = make_proposal()
    base_identity = dict(status=IntakeSessionStatus.APPLYING, proposal=proposal_draft, mutation_id="mut_1", apply_idempotency_key="ik_1")
    ok = make_session(**base_identity, **plan_kwargs())
    assert ok.hero_version_id == PLAN_HERO_VERSION_ID
    for bad in ("../hero", "hero id", "héroe", "", 7):
        with pytest.raises(InvalidArgumentError):
            make_session(**base_identity, **plan_kwargs(hero_version_id=bad))  # type: ignore[arg-type]


def test_applying_session_keeps_frozen_plan_checkpoint() -> None:
    proposal_draft = make_proposal()
    applying = make_session(
        status=IntakeSessionStatus.APPLYING,
        proposal=proposal_draft,
        mutation_id="mut_9",
        apply_idempotency_key="ik_9",
        **plan_kwargs(product_key="calzas-rojas", revision_id="rev_9", hero_version_id="hero_9"),
    )
    assert applying.mutation_id == "mut_9"
    assert applying.apply_idempotency_key == "ik_9"
    # APPLYING 即固定正式 product/revision/hero 身份与计划哈希（崩溃检查点）。
    assert applying.product_key == "calzas-rojas"
    assert applying.revision_id == "rev_9"
    assert applying.hero_version_id == "hero_9"
    assert applying.apply_plan_sha256 == PLAN_SHA


def test_applied_keeps_frozen_plan_checkpoint() -> None:
    proposal_draft = make_proposal()
    applied = make_session(
        status=IntakeSessionStatus.APPLIED,
        proposal=proposal_draft,
        product_key="calzas-rojas",
        revision_id="rev_9",
        hero_version_id="hero_9",
        apply_plan_sha256=PLAN_SHA,
    )
    assert applied.product_key == "calzas-rojas"
    assert applied.revision_id == "rev_9"
    assert applied.hero_version_id == "hero_9"
    assert applied.apply_plan_sha256 == PLAN_SHA


# ---------------------------------------------------------------------------
# 时间单调（Codex follow-up #4：updated_at >= created_at）
# ---------------------------------------------------------------------------


def test_session_requires_monotonic_times() -> None:
    early = datetime(2026, 9, 5, 9, 0, 0, tzinfo=UTC)
    later = datetime(2026, 9, 5, 10, 0, 0, tzinfo=UTC)
    # updated_at 早于 created_at → 拒绝
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(created_at=later, updated_at=early)
    assert exc.value.details["reason"] == "invalid_time"
    # updated_at >= created_at（相等允许）
    session = make_session(created_at=early, updated_at=early)
    assert session.updated_at == session.created_at
