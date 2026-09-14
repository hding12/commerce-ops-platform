"""S3-03A canonical codec 测试（纯 Application，无 IO）。

覆盖（细化合同 §5 + 任务合同第 3 点）：
- strict canonical JSON roundtrip（字节级一致、确定性、有序序列不重排）；
- 拒绝未知字段、重复 key、binary float / 非有限数、未知 enum、
  坏 JSON / 非 object / 非法时间 / 破坏结构不变量内容；
- 解码失败永不回显内容；失败即整体拒绝（无半状态）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts.errors import InvalidArgumentError

from commerce_ops.application.intake import (
    Confidence,
    IntakeSession,
    IntakeSessionStatus,
    ProductTypeMatchStatus,
    ProposalDraft,
)
from commerce_ops.application.intake import codec as intake_codec

UTC = timezone.utc


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_bytes() -> bytes:
    return json.dumps({"lang": "es-CL", "media": []}).encode("utf-8")


def val_obj(**kw: object) -> str:
    base: dict[str, object] = {"code": "rojo", "label_es": "Rojo"}
    base.update(kw)
    return canon(base)


def t(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def evidence_item(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {"evidence_type": "image", "source_id": "sha_" + "a" * 62, "summary_zh": "主图颜色"}
    out.update(kw)
    return out


def field_obj(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "field_key": "color",
        "value_json": val_obj(),
        "original_ai_value_json": val_obj(),
        "label_zh": "颜色",
        "explanation_zh": "主色。",
        "confidence": "high",
        "evidence": [evidence_item()],
        "warning_codes": ["low_confidence"],
        "manually_edited": False,
    }
    out.update(kw)
    return out


def dim_obj(*, code: str = "rojo", label_es: str = "Rojo", confidence: str = "high", manual: bool = False) -> dict[str, object]:
    return {
        "current": {"code": code, "label_es": label_es},
        "original_ai_value": {"code": code, "label_es": label_es},
        "confidence": confidence,
        "evidence": [],
        "warning_codes": [],
        "manually_edited": manual,
    }


def variant_obj(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "variant_id": "va_1",
        "review_name": "Rojo / M",
        "color_dimension": dim_obj(),
        "size_dimension": dim_obj(code="m", label_es="M"),
        "fields": [field_obj()],
        "hero_media_ids": ["m_0001"],
        "detail_media_ids": ["m_0002"],
    }
    out.update(kw)
    return out


def style_obj(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "style_id": "st_1",
        "name_es": "Camiseta",
        "fields": [],
        "variants": [variant_obj()],
    }
    out.update(kw)
    return out


def proposal_obj(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "ai_run_id": "run_1",
        "product_type_key": "apparel",
        "adapter_version": "v1",
        "product_key_candidate": "camiseta-roja",
        "name_es": "Camiseta roja",
        "initial_hero_version_name": "首版主图",
        "generated_at": "2026-09-05T10:00:00.123456+00:00",
        "unused_media_ids": ["m_0003"],
        "warnings": ["low_confidence_fields"],
        "errors": [],
        "product_fields": [field_obj(field_key="brand", value_json=val_obj(code="nike", label_es="Nike"), original_ai_value_json=val_obj(code="nike", label_es="Nike"))],
        "styles": [style_obj()],
    }
    out.update(kw)
    return out


def audit_obj(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "run_id": "run_1",
        "profile_summary": '{"base_url":"http://127.0.0.1:1234/v1","capabilities":["text","vision"],"model":"intake-model","profile_key":"intake_classify","prompt_version":"v1","provider_kind":"lm_studio","schema_version":"v1","task_type":"classify"}',
        "status": "success",
        "started_at": "2026-09-05T09:00:00+00:00",
        "finished_at": "2026-09-05T09:05:00+00:00",
        "errors": [],
        "warnings": ["low_confidence_fields"],
        "raw_text": '{"ok": true}',
    }
    out.update(kw)
    return out


def session_obj(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "doc_type": "intake_session",
        "session_id": "isn_0001",
        "created_by": "user-42",
        "status": "review",
        "version": 3,
        "input_manifest_json": manifest_bytes().decode("utf-8"),
        "source_revision_id": None,
        "ai_run_id": None,
        "resume_status": None,
        "product_key": None,
        "revision_id": None,
        "hero_version_id": None,
        "apply_plan_sha256": None,
        "mutation_id": None,
        "created_at": "2026-09-05T09:00:00+00:00",
        "updated_at": "2026-09-05T09:30:00+00:00",
        "input_text": None,
        "ai_run_audit": None,
        "apply_idempotency_key": None,
        "proposal_ai_run_audit": audit_obj(),
        "proposal": proposal_obj(),
    }
    out.update(kw)
    return out


def encode(**kw: object) -> bytes:
    return intake_codec.encode_session(intake_codec.decode_session(canon(session_obj(**kw)).encode("utf-8")))


# ---------------------------------------------------------------------------
# roundtrip / 确定性
# ---------------------------------------------------------------------------


def test_roundtrip_is_lossless_and_canonical() -> None:
    payload = canon(session_obj()).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert isinstance(session, IntakeSession)
    assert session.status is IntakeSessionStatus.REVIEW
    assert session.version == 3
    assert session.proposal is not None
    assert session.proposal.styles[0].variants[0].fields[0].confidence is Confidence.HIGH

    assert intake_codec.encode_session(session) == payload


def test_roundtrip_preserves_product_type_candidate_optional() -> None:
    """AI 新类目候选 codec round-trip：有值持久化/恢复，无值不写键（旧文档兼容）。"""
    from_legacy = intake_codec.decode_session(
        canon(session_obj()).encode("utf-8"))
    assert from_legacy.proposal.product_type_candidate is None
    # 无候选：编码不出现新键（旧格式逐字节兼容）
    assert b"product_type_candidate" not in intake_codec.encode_session(
        from_legacy)

    # 有候选 + 西语 label：decode→encode 逐字节稳定，字段可恢复
    raw = proposal_obj()
    raw["product_type_candidate"] = "categoria_generica"
    raw["product_type_candidate_label_es"] = "Categoría genérica"
    raw["product_type_confidence"] = "medium"
    raw["product_type_reason"] = "visible en la imagen"
    raw["product_type_match_status"] = "unknown"
    payload = canon(session_obj(proposal=raw)).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert session.proposal.product_type_candidate == "categoria_generica"
    assert session.proposal.product_type_candidate_label_es == \
        "Categoría genérica"
    assert session.proposal.product_type_confidence is Confidence.MEDIUM
    assert session.proposal.product_type_reason == "visible en la imagen"
    assert session.proposal.product_type_match_status is ProductTypeMatchStatus.UNKNOWN
    assert intake_codec.encode_session(session) == payload

    # 非法候选（渠道 ID 形态）→ codec 拒绝（不静默修复）
    bad = proposal_obj()
    bad["product_type_candidate"] = "MLC1234"
    _assert_reason(canon(session_obj(proposal=bad)), "invalid_token")


def test_roundtrip_preserves_review_ordering_of_lists() -> None:
    # style / variant / 媒体 / 字段 / 证据顺序不能被排序破坏（仅 object 键排序）
    styles = [
        style_obj(
            style_id="st_2",
            name_es="Zeta",
            variants=[variant_obj(variant_id="va_9", hero_media_ids=["m_zz", "m_aa"], detail_media_ids=["m_qq"])],
        ),
        style_obj(style_id="st_1", name_es="Alfa"),
    ]
    payload = canon(session_obj(proposal=proposal_obj(styles=styles))).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert session.proposal.styles[0].style_id == "st_2"
    assert session.proposal.styles[1].style_id == "st_1"
    assert session.proposal.styles[0].variants[0].hero_media_ids == ("m_zz", "m_aa")


def test_encode_is_deterministic() -> None:
    payload = canon(session_obj()).encode("utf-8")
    assert encode() == payload
    assert encode() == encode()


def test_decode_accepts_str_and_bytes() -> None:
    payload = canon(session_obj())
    assert intake_codec.decode_session(payload) == intake_codec.decode_session(payload.encode("utf-8"))


def test_decode_builds_deep_equal_dto() -> None:
    raw = intake_codec.decode_session(canon(session_obj()).encode("utf-8"))
    again = intake_codec.decode_session(intake_codec.encode_session(raw))
    assert raw == again
    assert raw.proposal == again.proposal


def test_canonical_object_text_helper() -> None:
    value = {"z": [1, 2, {"y": "文本"}], "a": None, "b": True}
    text = intake_codec.canonical_object_text(value)
    assert text == '{"a":null,"b":true,"z":[1,2,{"y":"文本"}]}'
    assert intake_codec.canonical_object_text({}) == "{}"


def test_canonical_object_text_rejects_floats_and_bad_keys() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        intake_codec.canonical_object_text({"a": 1.5})
    assert exc.value.details["reason"] == "binary_float"
    with pytest.raises(InvalidArgumentError):
        intake_codec.canonical_object_text({"a": float("nan")})
    with pytest.raises(InvalidArgumentError):
        intake_codec.canonical_object_text({"a": float("inf")})
    with pytest.raises(InvalidArgumentError):
        intake_codec.canonical_object_text({1: "x"})  # type: ignore[dict-item]
    with pytest.raises(InvalidArgumentError):
        intake_codec.canonical_object_text([1, 2])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 拒绝：坏 JSON / 结构 / 键 / 值
# ---------------------------------------------------------------------------


def _decode(payload: str) -> IntakeSession:
    return intake_codec.decode_session(payload.encode("utf-8"))


def _assert_reason(payload: str, reason: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        _decode(payload)
    assert exc.value.details.get("reason") == reason


def test_rejects_invalid_json_and_non_object_documents() -> None:
    _assert_reason("{not json", "invalid_json")
    _assert_reason('{"a": 1} trailing', "invalid_json")
    _assert_reason("[]", "not_json_object")
    _assert_reason('"x"', "not_json_object")
    _assert_reason("42", "not_json_object")


def test_rejects_duplicate_keys_anywhere() -> None:
    _assert_reason('{"doc_type": "intake_session", "doc_type": "intake_session"}', "duplicate_key")
    payload = canon(session_obj()).replace('"variant_id":"va_1"', '"variant_id":"va_1","variant_id":"va_1"', 1)
    _assert_reason(payload, "duplicate_key")


def test_rejects_unknown_doc_type() -> None:
    _assert_reason(canon(session_obj(doc_type="other_kind")), "unknown_doc_type")


def test_rejects_unknown_fields_at_every_level() -> None:
    _assert_reason(canon(session_obj(extra_field=1)), "unknown_field")
    _assert_reason(canon(session_obj(proposal=proposal_obj(surprise=1))), "unknown_field")
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_obj(bogus=True)]))), "unknown_field")
    style_with_extra = style_obj(variants=[variant_obj(extra=1)])
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_with_extra]))), "unknown_field")
    field_extra = field_obj(extra=1)
    _assert_reason(canon(session_obj(proposal=proposal_obj(product_fields=[field_extra]))), "unknown_field")
    ev_extra = variant_obj(fields=[field_obj(evidence=[evidence_item(extra=1)])])
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_obj(variants=[ev_extra])]))), "unknown_field")
    dim_extra = dim_obj()
    dim_extra["extra"] = 1
    cv_extra = variant_obj(color_dimension=dim_extra)
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_obj(variants=[cv_extra])]))), "unknown_field")


def test_rejects_missing_required_keys() -> None:
    doc = session_obj()
    doc.pop("session_id")
    _assert_reason(canon(doc), "unknown_field")  # 键集严格相等 → 缺失也算 unknown_field


def test_rejects_wrong_scalar_types() -> None:
    _assert_reason(canon(session_obj(version="3")), "invalid_type")
    _assert_reason(canon(session_obj(proposal=[])), "invalid_type")
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles="not-list"))), "invalid_type")
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[42]))), "invalid_type")
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_obj(variants=["x"])]))), "invalid_type")
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_obj(name_es=7)]))), "invalid_type")
    _assert_reason(canon(session_obj(input_manifest_json=42)), "invalid_type")


def test_rejects_unknown_enums() -> None:
    _assert_reason(canon(session_obj(status="teleported")), "unknown_enum")
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_obj(variants=[variant_obj(fields=[field_obj(confidence="certain")])])]))), "unknown_enum")


def test_rejects_invalid_datetime() -> None:
    _assert_reason(canon(session_obj(created_at="2026-09-05T09:00:00")), "invalid_datetime")
    _assert_reason(canon(session_obj(created_at="not a time")), "invalid_datetime")
    _assert_reason(canon(session_obj(proposal=proposal_obj(generated_at="2026-09-05T10:00:00"))), "invalid_datetime")


def test_rejects_non_finite_and_binary_float_numbers_in_doc() -> None:
    # NaN / Infinity 在任何位置拒绝（parse_constant）
    _assert_reason('{"doc_type": "intake_session", "x": NaN}', "non_finite_number")
    _assert_reason('{"doc_type": "intake_session", "x": 1e999}', "binary_float")
    # 文档中任何 float 字面量（binary float）都拒绝 —— 数字只允许 canonical 整数
    _assert_reason(canon(session_obj(version=3.0)), "binary_float")


def test_rejects_non_canonical_documents() -> None:
    # 顶层键未排序
    unsorted = json.dumps(session_obj(), sort_keys=False)
    _assert_reason(unsorted, "non_canonical")
    # 带空白/缩进
    _assert_reason(canon(session_obj()).replace("{", "{\n  ", 1), "non_canonical")
    # 时间格式非规范（Z 结尾）
    _assert_reason(canon(session_obj(created_at="2026-09-05T09:00:00Z")), "non_canonical")
    # 转义 unicode 非规范
    escaped = canon(session_obj()).replace("首版主图", "\\u9996\\u7248\\u4e3b\\u56fe")
    _assert_reason(escaped, "non_canonical")
    # 深层 value_json 字符串非 canonical（未排序键）
    bad_value = json.dumps({"b": 2, "a": 1}, ensure_ascii=False)  # 未排序
    _assert_reason(canon(session_obj(proposal=proposal_obj(product_fields=[field_obj(value_json=bad_value)]))), "non_canonical")


def test_rejects_invariant_breaking_content() -> None:
    # 没有 style
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[]))), "requires_style")
    # style 没有 variant 且全稿无 variant
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_obj(variants=[])]))), "requires_variant")
    # 媒体既绑定又在 unused
    _assert_reason(canon(session_obj(proposal=proposal_obj(unused_media_ids=["m_0001"]))), "bound_media_in_unused")
    # 角色内重复媒体
    dup_variant = variant_obj(hero_media_ids=["m_1", "m_1"])
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=[style_obj(variants=[dup_variant])]))), "duplicate_media_id")
    # 重复 style id
    dup_styles = [style_obj(), style_obj(style_id="st_1", variants=[variant_obj(variant_id="va_9")])]
    _assert_reason(canon(session_obj(proposal=proposal_obj(styles=dup_styles))), "duplicate_style_id")
    # 人工编辑不变量破坏
    bad_field = field_obj(value_json=val_obj(code="azul", label_es="Azul"))
    _assert_reason(canon(session_obj(proposal=proposal_obj(product_fields=[bad_field]))), "manually_edited_invariant")


def test_failures_never_echo_content_in_message_or_repr() -> None:
    payload = canon(session_obj(proposal=proposal_obj(styles=[])))
    with pytest.raises(InvalidArgumentError) as exc:
        _decode(payload)
    error = exc.value
    assert "首版主图" not in error.message
    assert "isn_0001" not in repr(error)
    assert error.details["reason"] == "requires_style"
    # 公开输出稳定
    assert error.to_public()["code"] == "invalid_argument"


def test_deeply_nested_style_variant_field_survives() -> None:
    deep = proposal_obj(
        styles=[
            style_obj(
                variants=[
                    variant_obj(variant_id="va_1"),
                    variant_obj(variant_id="va_2", review_name="Azul / L", color_dimension=dim_obj(code="azul", label_es="Azul"), fields=[field_obj(field_key="material", value_json=val_obj(code="algodon", label_es="Algodón"), original_ai_value_json=val_obj(code="algodon", label_es="Algodón"))], hero_media_ids=["m_9"], detail_media_ids=["m_8"]),
                ]
            )
        ]
    )
    session = _decode(canon(session_obj(proposal=deep)))
    proposal = session.proposal
    assert proposal is not None
    assert len(proposal.styles[0].variants) == 2
    assert proposal.styles[0].variants[1].fields[0].label_zh == "颜色"


def test_session_without_proposal_roundtrips() -> None:
    payload = canon(session_obj(status="draft", version=0, proposal=None, proposal_ai_run_audit=None)).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert session.status is IntakeSessionStatus.DRAFT
    assert session.proposal is None
    assert intake_codec.encode_session(session) == payload


def test_input_text_and_ai_run_audit_roundtrip() -> None:
    payload = canon(
        session_obj(
            status="review",
            input_text="Camiseta roja de hombre\n（中文备注）",
            ai_run_audit=audit_obj(),
            version=5,
        )
    ).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert session.input_text == "Camiseta roja de hombre\n（中文备注）"
    assert session.ai_run_audit is not None
    assert session.ai_run_audit.status.value == "success"
    assert session.ai_run_audit.raw_text == '{"ok": true}'
    assert session.ai_run_audit.warnings == ("low_confidence_fields",)
    assert intake_codec.encode_session(session) == payload


def test_running_audit_roundtrip_in_ai_running_session() -> None:
    running_audit = {
        "run_id": "run_1",
        "profile_summary": '{"base_url":"http://127.0.0.1:1234/v1","capabilities":["text","vision"],"model":"intake-model","profile_key":"intake_classify","prompt_version":"v1","provider_kind":"lm_studio","schema_version":"v1","task_type":"classify"}',
        "status": "running",
        "started_at": "2026-09-05T09:00:00+00:00",
        "finished_at": None,
        "errors": [],
        "warnings": [],
        "raw_text": None,
    }
    payload = canon(
        session_obj(
            status="ai_running",
            version=1,
            ai_run_id="run_1",
            resume_status="draft",
            proposal=None,
            proposal_ai_run_audit=None,
            ai_run_audit=running_audit,
        )
    ).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert session.ai_run_audit is not None
    assert session.ai_run_audit.status.value == "running"
    assert session.ai_run_audit.finished_at is None
    assert intake_codec.encode_session(session) == payload


def test_audit_unknown_keys_and_unknown_status_rejected() -> None:
    bad_key = audit_obj(secret_field="x")
    with pytest.raises(InvalidArgumentError) as exc:
        _decode(canon(session_obj(ai_run_audit=bad_key)))
    assert exc.value.details["reason"] == "unknown_field"
    bad_status = audit_obj(status="teleported")
    with pytest.raises(InvalidArgumentError) as exc:
        _decode(canon(session_obj(ai_run_audit=bad_status)))
    assert exc.value.details["reason"] == "unknown_enum"
    # 审计内嵌 raw_text 的 canonical JSON 摘要也必须合法（unknown_profile_key）
    bad_profile = audit_obj(profile_summary=canon({"model": "m", "api_key": "x"}))
    with pytest.raises(InvalidArgumentError) as exc:
        _decode(canon(session_obj(ai_run_audit=bad_profile)))
    assert exc.value.details["reason"] == "unknown_profile_key"
    # running 审计不得带 finished_at（结构不变量，decode fail-closed）
    broken_running = audit_obj(status="running", finished_at="2026-09-05T09:05:00+00:00")
    with pytest.raises(InvalidArgumentError) as exc:
        _decode(
            canon(
                session_obj(
                    status="ai_running",
                    ai_run_id="run_1",
                    resume_status="draft",
                    proposal=None,
                    ai_run_audit=broken_running,
                )
            )
        )
    assert exc.value.details["reason"] == "invalid_running_audit"


def test_null_optional_fields_roundtrip() -> None:
    running_audit = {
        "run_id": "run_1",
        "profile_summary": '{"base_url":"http://127.0.0.1:1234/v1","capabilities":["text","vision"],"model":"intake-model","profile_key":"intake_classify","prompt_version":"v1","provider_kind":"lm_studio","schema_version":"v1","task_type":"classify"}',
        "status": "running",
        "started_at": "2026-09-05T09:00:00+00:00",
        "finished_at": None,
        "errors": [],
        "warnings": [],
        "raw_text": None,
    }
    payload = canon(
        session_obj(
            source_revision_id="rev_9",
            proposal=None,
            status="ai_running",
            ai_run_id="run_1",
            resume_status="draft",
            proposal_ai_run_audit=None,
            ai_run_audit=running_audit,
            version=1,
        )
    ).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert session.resume_status.value == "draft"
    assert session.source_revision_id == "rev_9"
    assert session.ai_run_audit is not None
    assert intake_codec.encode_session(session) == payload


# ---------------------------------------------------------------------------
# Apply 计划检查点（S3-03D 收紧）：APPLYING/APPLIED 保存并保留四项计划身份
# ---------------------------------------------------------------------------


def _applying_obj(**overrides: object) -> dict[str, object]:
    out = session_obj(
        status="applying",
        product_key="camiseta-roja",
        revision_id="rev_1",
        hero_version_id="hero_1",
        apply_plan_sha256="a" * 64,
        mutation_id="mut_1",
        apply_idempotency_key="ik_1",
        ai_run_audit=audit_obj(),
    )
    out.update(overrides)
    return out


def test_applying_checkpoint_roundtrips_canonically() -> None:
    """APPLYING 崩溃检查点（正式身份 + 计划哈希 + 恢复身份）canonical 逐字节往返。"""
    payload = canon(_applying_obj()).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert session.status.value == "applying"
    assert session.product_key == "camiseta-roja"
    assert session.revision_id == "rev_1"
    assert session.hero_version_id == "hero_1"
    assert session.apply_plan_sha256 == "a" * 64
    assert session.mutation_id == "mut_1"
    assert session.apply_idempotency_key == "ik_1"
    assert intake_codec.encode_session(session) == payload


def test_applied_checkpoint_is_retained_and_roundtrips() -> None:
    """APPLIED 仍成套保留计划检查点（不因终态而丢弃）。"""
    payload = canon(
        session_obj(
            status="applied",
            product_key="camiseta-roja",
            revision_id="rev_1",
            hero_version_id="hero_1",
            apply_plan_sha256="b" * 64,
            mutation_id="mut_1",
            apply_idempotency_key="ik_1",
            ai_run_audit=audit_obj(),
        )
    ).encode("utf-8")
    session = intake_codec.decode_session(payload)
    assert session.status.value == "applied"
    assert session.apply_plan_sha256 == "b" * 64
    assert session.hero_version_id == "hero_1"
    assert session.ai_run_audit == session.proposal_ai_run_audit
    assert intake_codec.encode_session(session) == payload


def _strip_checkpoint_keys(payload: bytes) -> bytes:
    doc = json.loads(payload)
    doc.pop("hero_version_id")
    doc.pop("apply_plan_sha256")
    return canon(doc).encode("utf-8")


def test_legacy_docs_without_apply_checkpoint_still_decode_for_non_apply_states() -> None:
    """旧版（无计划检查点键）REVIEW/DRAFT 文档继续可解码；缺字段不猜测补值。"""
    full = canon(session_obj(status="review", version=3)).encode("utf-8")
    legacy = _strip_checkpoint_keys(full)
    decoded = intake_codec.decode_session(legacy)
    assert decoded.status.value == "review"
    assert decoded.hero_version_id is None
    assert decoded.apply_plan_sha256 is None
    assert decoded.product_key is None
    assert decoded == intake_codec.decode_session(full)
    # draft 也一样（无 Apply 身份状态）。
    draft_full = canon(
        session_obj(status="draft", version=0, proposal=None, proposal_ai_run_audit=None)
    ).encode("utf-8")
    assert intake_codec.decode_session(_strip_checkpoint_keys(draft_full)).status.value == "draft"


def test_legacy_applying_doc_missing_checkpoint_fails_closed() -> None:
    """旧 APPLYING 文档缺计划检查点 → 整体拒绝（reason 稳定），不猜测补值。"""
    payload = canon(_applying_obj()).encode("utf-8")
    legacy = _strip_checkpoint_keys(payload)
    with pytest.raises(InvalidArgumentError) as exc:
        intake_codec.decode_session(legacy)
    assert exc.value.details == {
        "field": "session.status",
        "reason": "missing_apply_checkpoint",
    }


def test_checkpoint_identity_or_hash_drift_in_doc_fails_closed() -> None:
    """文档内计划检查点出现非法漂移（大写/非 hex 哈希、非法身份 token）→ 拒绝。"""
    base = canon(_applying_obj()).encode("utf-8")
    # 哈希大小写漂移（不做归一化）→ invalid_sha256。
    upper = base.replace(
        b'"apply_plan_sha256":"' + b"a" * 64 + b'"',
        b'"apply_plan_sha256":"' + b"A" * 64 + b'"',
    )
    with pytest.raises(InvalidArgumentError) as exc:
        intake_codec.decode_session(upper)
    assert exc.value.details == {"field": "apply_plan_sha256", "reason": "invalid_sha256"}
    # hero_version_id 路径穿越 token → invalid_token。
    traversed = base.replace(b'"hero_version_id":"hero_1"', b'"hero_version_id":"../hero_1"')
    with pytest.raises(InvalidArgumentError) as exc:
        intake_codec.decode_session(traversed)
    assert exc.value.details == {"field": "hero_version_id", "reason": "invalid_token"}
    # 半套检查点（缺一个键）→ 键集不匹配，unknown_field。
    doc = json.loads(base)
    doc.pop("hero_version_id")
    with pytest.raises(InvalidArgumentError) as exc:
        intake_codec.decode_session(canon(doc).encode("utf-8"))
    assert exc.value.details["reason"] == "unknown_field"
    # 原文档不受影响，仍可解码。
    assert intake_codec.decode_session(base).hero_version_id == "hero_1"
