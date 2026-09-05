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
    ProposalField,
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
) -> DraftVariant:
    return DraftVariant(
        variant_id=variant_id,
        review_name=review_name,
        color_candidates=(ControlledValue(code="rojo", label_es="Rojo"),),
        size_candidates=(ControlledValue(code="m", label_es="M"),),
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
    payload = input_manifest if input_manifest is not None else manifest_bytes()
    return IntakeSession(
        session_id=session_id,
        created_by=created_by,
        input_manifest_json=payload,
        status=status,
        version=version,
        proposal=proposal,
        **kw,
    )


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
    summary_text = summary if summary is not None else canon(
        {"profile_key": "intake_classify", "provider_kind": "lm_studio", "model": "m"}
    )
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


def test_applied_audit_must_match_final_proposal_run() -> None:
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
        mutation_id="mut_1",
        ai_run_audit=success_audit,
    )
    assert ok.ai_run_audit is success_audit
    # 与最终 Apply 的 run 不匹配 → 拒绝（只保留最终 Apply 对应审计）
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
            mutation_id="mut_1",
            ai_run_audit=mismatched,
        )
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
            mutation_id="mut_1",
            ai_run_audit=failed_audit,
        )


def test_ai_run_id_only_while_running() -> None:
    with pytest.raises(InvalidArgumentError):
        make_session(status=IntakeSessionStatus.REVIEW, ai_run_id="run_9", proposal=make_proposal())


def test_applied_requires_apply_ids_and_proposal() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        make_session(status=IntakeSessionStatus.APPLIED, proposal=make_proposal())
    assert exc.value.details["reason"] == "invalid_status_invariants"


def test_apply_ids_are_kebab_or_opaque_and_lowercase_normalized() -> None:
    with pytest.raises(InvalidArgumentError):
        make_session(
            status=IntakeSessionStatus.APPLIED,
            proposal=make_proposal(),
            product_key="Camiseta Roja",
            revision_id="rev_1",
            mutation_id="mut_1",
        )
    # 大写 key 归一为小写
    session = make_session(
        status=IntakeSessionStatus.APPLIED,
        proposal=make_proposal(),
        product_key="CAMISETA-ROJA",
        revision_id="rev_1",
        mutation_id="mut_1",
    )
    assert session.product_key == "camiseta-roja"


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
# 临时 input_text 与 AI Run 最小审计（合同补充）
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


def test_audit_repr_and_session_repr_never_leak_inputs() -> None:
    running = audit_builder(run_id="run_1")
    text = repr(running)
    assert "run_1" not in text and "<redacted>" in text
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


def test_audit_status_tokens_and_profile_whitelist() -> None:
    assert [s.value for s in AiRunAuditStatus] == ["running", "success", "failed", "cancelled"]
    started = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    finished = datetime(2026, 9, 5, 8, 5, 0, tzinfo=UTC)
    # 白名单外键（含敏感键）拒绝
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1",
            profile_summary=canon({"model": "m", "credential_ref": "x"}),
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
        )
    assert exc.value.details["reason"] == "unknown_profile_key"
    with pytest.raises(InvalidArgumentError):
        AiRunAudit(
            run_id="r1",
            profile_summary=canon({"model": "m", "parameters": {"temperature": 0}}),
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
        )
    with pytest.raises(InvalidArgumentError):
        AiRunAudit(
            run_id="r1",
            profile_summary=canon({"model": 1}),
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
        )
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1",
            profile_summary=canon({"model": "m", "capabilities": ["text", 1]}),
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
        )
    assert exc.value.details["reason"] == "invalid_type"
    # canonical / 合法白名单
    good = canon({"profile_key": "intake_classify", "model": "m", "capabilities": ["text", "vision"]})
    assert AiRunAudit(run_id="r1", profile_summary=good, status=AiRunAuditStatus.RUNNING, started_at=started).profile_summary == good
    # 非 canonical 摘要拒绝
    with pytest.raises(InvalidArgumentError):
        AiRunAudit(
            run_id="r1",
            profile_summary='{"b": 1, "a": 1, "model": "m"}',
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
        )
    # 未知 status token
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1",
            profile_summary=good,
            status="teleported",
            started_at=started,
        )
    assert exc.value.details["reason"] == "unknown_enum"


def test_audit_finished_status_invariants() -> None:
    started = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    finished = datetime(2026, 9, 5, 8, 5, 0, tzinfo=UTC)
    good = canon({"profile_key": "p", "provider_kind": "lm_studio", "model": "m"})
    # RUNNING 不得携带终态字段
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1",
            profile_summary=good,
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
            finished_at=finished,
        )
    assert exc.value.details["reason"] == "invalid_running_audit"
    with pytest.raises(InvalidArgumentError):
        AiRunAudit(
            run_id="r1",
            profile_summary=good,
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
            errors=("e1",),
        )
    with pytest.raises(InvalidArgumentError):
        AiRunAudit(
            run_id="r1",
            profile_summary=good,
            status=AiRunAuditStatus.RUNNING,
            started_at=started,
            raw_text="raw",
        )
    # 终态必须 finished_at 且不得早于 started_at
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1",
            profile_summary=good,
            status=AiRunAuditStatus.SUCCESS,
            started_at=started,
        )
    assert exc.value.details["reason"] == "requires_finished_at"
    with pytest.raises(InvalidArgumentError) as exc:
        AiRunAudit(
            run_id="r1",
            profile_summary=good,
            status=AiRunAuditStatus.SUCCESS,
            started_at=finished,
            finished_at=started,
        )
    assert exc.value.details["reason"] == "invalid_time"


def test_audit_issue_codes_and_raw_text_validation() -> None:
    started = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
    finished = datetime(2026, 9, 5, 8, 5, 0, tzinfo=UTC)
    good = canon({"profile_key": "p", "model": "m"})
    audit = AiRunAudit(
        run_id="r1",
        profile_summary=good,
        status=AiRunAuditStatus.FAILED,
        started_at=started,
        finished_at=finished,
        errors=("schema_error", "schema_error"),
        warnings=("w1",),
        raw_text="  raw output  ",
    )
    assert audit.errors == ("schema_error", "schema_error")  # 保真允许重复
    assert audit.raw_text == "raw output"
    with pytest.raises(InvalidArgumentError):
        AiRunAudit(
            run_id="r1",
            profile_summary=good,
            status=AiRunAuditStatus.FAILED,
            started_at=started,
            finished_at=finished,
            errors=("",),
        )
    with pytest.raises(InvalidArgumentError):
        AiRunAudit(
            run_id="r1",
            profile_summary=good,
            status=AiRunAuditStatus.FAILED,
            started_at=started,
            finished_at=finished,
            raw_text="a\x00b",
        )
