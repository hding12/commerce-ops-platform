"""字段整理 workflow 接缝：history、显式升级和 Review CAS。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from dataclasses import replace

import pytest

from core.product_types import ProductTypeRegistry
from core.v2.enums import FieldScope

from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError
from commerce_ops.application.intake import (
    AiRunAudit,
    AiRunAuditStatus,
    Confidence,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    ProposalDraft,
    ProposalField,
)
from commerce_ops.application.intake.codec import decode_session, encode_session
from commerce_ops.application.intake.field_repair_workflow import (
    normalize_review_proposal,
    project_repair,
)
from commerce_ops.application.intake.generic_adapter import (
    GENERIC_ADAPTER_VERSION,
    GENERIC_ADAPTER_VERSION_V2,
    GENERIC_LEGACY_ADAPTER_VERSION,
    build_generic_definition,
)
from commerce_ops.application.intake.contracts import PENDING_ADAPTER_VERSION, PENDING_PRODUCT_TYPE_KEY
from commerce_ops.application.intake.workflow_review import (
    IntakeReviewService,
    ReviewAction,
    ReviewCommand,
)
from commerce_ops.infrastructure.intake.production_ports import (
    ConfiguredIntakeGenerationResolver,
    IntakeGenerationSettings,
)
from test_intake_workflow_ai import (
    _FakeProvider as _AiFakeProvider,
    _Repo as _AiRepo,
    _draft_session as _ai_draft_session,
    _profile as _ai_profile,
    _request as _ai_request,
    T1 as _AI_T1,
    ai_proposal as _ai_proposal,
    editor as _ai_editor,
)


UTC = timezone.utc
T0 = datetime(2026, 9, 29, 9, 0, tzinfo=UTC)


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _text(value: str) -> str:
    return _canon({"state": "value", "value": {"locale": "es-CL", "value": value}})


def _field(key: str, value: str = "algodón", *, warnings=()) -> ProposalField:
    return ProposalField(
        field_key=key,
        value_json=_text(value),
        original_ai_value_json=_text(value),
        label_zh="材质",
        explanation_zh="审核稿字段",
        confidence=Confidence.HIGH,
        evidence=(EvidenceItem("image", "media_1", "图片证据"),),
        warning_codes=tuple(warnings),
    )


def _proposal(*, product_type_key="alfombras", version: str = GENERIC_ADAPTER_VERSION,
              fields=(), style_fields=(), variant_fields=(), errors=(), history=None) -> ProposalDraft:
    return ProposalDraft(
        ai_run_id="run_1",
        product_type_key=product_type_key,
        adapter_version=version,
        product_key_candidate="alfombra",
        name_es="Alfombra",
        product_fields=tuple(fields),
        styles=(DraftStyle(
            style_id="st_1",
            name_es="Único",
            fields=tuple(style_fields),
            variants=(DraftVariant(
                variant_id="va_1",
                review_name="Rojo",
                fields=tuple(variant_fields),
                hero_media_ids=("hero_1",),
                detail_media_ids=("detail_1",),
            ),),
        ),),
        errors=tuple(errors),
        field_repair_history_json=history,
        generated_at=T0,
    )


def _registry():
    return ProductTypeRegistry((
        build_generic_definition(
            product_type_key="alfombras", name_es="Alfombras", name_zh="地毯",
            sku_category_code="ALF", adapter_version=GENERIC_LEGACY_ADAPTER_VERSION,
        ),
        build_generic_definition(
            product_type_key="alfombras", name_es="Alfombras", name_zh="地毯",
            sku_category_code="ALF", adapter_version=GENERIC_ADAPTER_VERSION_V2,
        ),
        build_generic_definition(
            product_type_key="alfombras", name_es="Alfombras", name_zh="地毯",
            sku_category_code="ALF", adapter_version=GENERIC_ADAPTER_VERSION,
        ),
    ))


def _pending_registry():
    return ProductTypeRegistry((
        build_generic_definition(
            product_type_key=PENDING_PRODUCT_TYPE_KEY, name_es="Pendiente", name_zh="待定",
            sku_category_code="GNR", adapter_version=GENERIC_LEGACY_ADAPTER_VERSION,
        ),
        build_generic_definition(
            product_type_key=PENDING_PRODUCT_TYPE_KEY, name_es="Pendiente", name_zh="待定",
            sku_category_code="GNR", adapter_version=GENERIC_ADAPTER_VERSION_V2,
        ),
        build_generic_definition(
            product_type_key=PENDING_PRODUCT_TYPE_KEY, name_es="Pendiente", name_zh="待定",
            sku_category_code="GNR", adapter_version=GENERIC_ADAPTER_VERSION,
        ),
    ))


def _production_pending_resolver() -> ConfiguredIntakeGenerationResolver:
    settings = IntakeGenerationSettings(
        profile_key="intake_proposal_e2e",
        provider_kind="openai_compatible",
        base_url="https://models.example.invalid/v1",
        model="intake-model",
        capabilities=("text", "vision"),
        prompt="Devuelve el Proposal JSON de prueba.",
        adapter_versions={PENDING_PRODUCT_TYPE_KEY: GENERIC_ADAPTER_VERSION},
    )
    return ConfiguredIntakeGenerationResolver(settings, _pending_registry())


class _Repo(IntakeSessionRepository):
    def __init__(self, session: IntakeSession):
        self.session = session
        self.save_count = 0

    def get(self, session_id: str):
        return self.session if session_id == self.session.session_id else None

    def create(self, session: IntakeSession):
        self.session = session

    def get_by_mutation_id(self, mutation_id: str):
        return None

    def save(self, session: IntakeSession, *, expected_version: int):
        assert expected_version == self.session.version
        self.save_count += 1
        self.session = session


def _ctx(actor: str = "alice", *, write: bool = True) -> ExecutionContext:
    capabilities = ["read"] + (["product.write"] if write else [])
    return ExecutionContext(
        actor=actor, source=Source.WEB, capabilities=capabilities, request_id="req_1",
    )


def _session(proposal: ProposalDraft, *, status=IntakeSessionStatus.REVIEW) -> IntakeSession:
    now = datetime.now(UTC)
    audit = AiRunAudit(
        run_id=proposal.ai_run_id,
        profile_summary=_canon({
            "profile_key": "intake_classify", "task_type": "classify",
            "provider_kind": "test", "base_url": "http://127.0.0.1:1234/v1",
            "model": "test", "prompt_version": "v1", "schema_version": "v1",
            "capabilities": ["text"],
        }),
        status=AiRunAuditStatus.SUCCESS,
        started_at=T0,
        finished_at=T0,
    )
    return IntakeSession(
        session_id="isn_1",
        created_by="owner",
        input_manifest_json=b'{"lang":"es-CL","media":[]}',
        status=status,
        version=4,
        proposal=proposal,
        proposal_ai_run_audit=audit,
        created_at=now,
        updated_at=now,
    )


def _command(action, params, *, version=4, context=None):
    return ReviewCommand(
        session_id="isn_1", expected_version=version, action=action,
        params=params, context=context or _ctx(),
    )


def test_history_roundtrip_preserves_original_field_and_is_canonical():
    assert _proposal(history='{"entries":[]}').field_repair_history_json is None
    proposal = _proposal(version=GENERIC_LEGACY_ADAPTER_VERSION, fields=(_field("material"),))
    result = normalize_review_proposal(proposal, _registry())
    assert result.proposal.adapter_version == GENERIC_ADAPTER_VERSION
    assert result.records[0].original_field == proposal.product_fields[0]
    assert result.records[0].action == "preserve_upgrade"
    assert result.proposal.product_fields[0].field_key == "material"
    history = json.loads(result.proposal.field_repair_history_json)
    assert history["entries"][0]["action"] == "generic_upgrade"
    assert history["entries"][0]["old_adapter_version"] == GENERIC_LEGACY_ADAPTER_VERSION
    assert history["entries"][1]["original_field"]["field_key"] == "material"
    assert history["entries"][1]["target_field_key"] == "material"
    payload = encode_session(_session(result.proposal))
    decoded = decode_session(payload)
    assert decoded.proposal.field_repair_history_json == result.proposal.field_repair_history_json
    assert decoded.proposal.styles[0].variants[0].hero_media_ids == ("hero_1",)


def test_upgrade_clears_only_resolved_repair_errors():
    proposal = _proposal(
        version=GENERIC_ADAPTER_VERSION_V2,
        fields=(_field("material"),),
        errors=("unknown_field", "field_conflict", "unrelated_error"),
    )
    result = normalize_review_proposal(proposal, _registry())
    assert result.proposal.adapter_version == GENERIC_ADAPTER_VERSION
    assert result.proposal.errors == ("unrelated_error",)


def test_upgrade_preserves_material_and_visual_texture_without_collision():
    base = _proposal(
        version=GENERIC_ADAPTER_VERSION_V2,
        style_fields=(_field("material", "Poliéster"),
                      _field("material_visual", "Tela de malla")),
    )
    style = base.styles[0]
    variants = (style.variants[0], DraftVariant("va_2", "Rojo"),
                DraftVariant("va_3", "Azul"))
    old_draft = replace(base, styles=(replace(style, variants=variants),))

    result = normalize_review_proposal(old_draft, _registry())

    assert result.proposal.adapter_version == GENERIC_ADAPTER_VERSION
    assert result.issues == ()
    assert [(field.field_key, json.loads(field.value_json)["value"]["value"])
            for field in result.proposal.styles[0].fields] == [
        ("material", "Poliéster"), ("material_visual", "Tela de malla"),
    ]
    assert len(result.proposal.styles[0].variants) == 3
    preserve_entries = [
        entry for entry in json.loads(result.proposal.field_repair_history_json)["entries"]
        if entry["action"] == "preserve_upgrade"
    ]
    assert [(entry["original_field"]["field_key"], entry["source_scope"])
            for entry in preserve_entries] == [
        ("material", "style"), ("material_visual", "style"),
    ]


def test_pending_ai_generic_is_upgraded_and_repaired_before_review():
    proposal = _proposal(
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        version=PENDING_ADAPTER_VERSION,
        variant_fields=(_field("categoria", "alfombras"), _field("material"),
                        _field("future_fact")),
    )
    result = normalize_review_proposal(proposal, _pending_registry())
    assert result.proposal.adapter_version == GENERIC_ADAPTER_VERSION
    assert [field.field_key for field in result.proposal.product_fields] == ["categoria"]
    assert {field.field_key for field in result.proposal.styles[0].variants[0].fields} == {
        "material", "future_fact",
    }
    assert {record.action for record in result.records} == {"map", "preserve_upgrade"}
    assert "unknown_field" in {issue.code for issue in result.issues}
    assert json.loads(result.proposal.field_repair_history_json)["entries"]


def test_pending_ai_workflow_runs_normalization_hook_before_review():
    from commerce_ops.application.ai.service import AiService
    from commerce_ops.application.intake.workflow_ai import IntakeAiWorkflowService

    data = _ai_proposal(
        product_type_candidate="producto_nuevo",
        styles=[{
            "style_id": "st_1",
            "name_es": "Alfombra",
            "variants": [{
                "variant_id": "va_1",
                "review_name": "Rojo",
                "fields": [
                    {"field_key": "categoria", "value": {"state": "value", "value": {"locale": "es-CL", "value": "alfombras"}},
                     "label_zh": "类别", "explanation_zh": "类别", "confidence": "high", "evidence": []},
                    {"field_key": "material", "value": {"state": "value", "value": {"locale": "es-CL", "value": "algodón"}},
                     "label_zh": "材质", "explanation_zh": "材质", "confidence": "high", "evidence": []},
                    {"field_key": "future_fact", "value": {"state": "value", "value": {"locale": "es-CL", "value": "dato"}},
                     "label_zh": "未知", "explanation_zh": "未知", "confidence": "low", "evidence": []},
                ],
                "hero_media_ids": [], "detail_media_ids": [],
            }],
        }],
        product_fields=[
            {"field_key": "material", "value": {"state": "value", "value": {"locale": "es-CL", "value": "producto"}},
             "label_zh": "材质", "explanation_zh": "商品材质", "confidence": "high", "evidence": []},
        ],
        unused_media_ids=[],
    )
    repo = _AiRepo()
    _ai_draft_session(repo)
    provider = _AiFakeProvider(raw_text=json.dumps(data))
    service = IntakeAiWorkflowService(
        sessions=repo,
        ai_service=AiService(provider=provider),
        product_type_defaults=_production_pending_resolver(),
    )
    service.start(
        session_id="isn_1", expected_version=0, context=_ai_editor(),
        profile=_ai_profile(), run_id="run-0001", at=_AI_T1,
    )
    finished = service.complete(
        session_id="isn_1", expected_version=1, context=_ai_editor(),
        request=_ai_request(), product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=PENDING_ADAPTER_VERSION,
    )
    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.proposal is not None
    assert finished.proposal.adapter_version == GENERIC_ADAPTER_VERSION
    assert [field.field_key for field in finished.proposal.product_fields] == [
        "material", "categoria",
    ]
    assert finished.proposal.product_fields[0].value_json == _text("producto")
    variant_fields = finished.proposal.styles[0].variants[0].fields
    assert {field.field_key for field in variant_fields} == {"material", "future_fact"}
    assert "unknown_field" in finished.proposal.errors
    assert finished.proposal.field_repair_history_json is not None
    assert len(provider.calls) == 1


def test_brand_normalization_only_changes_brand_and_removes_system_default():
    from commerce_ops.application.intake.workflow_ai import _normalize_resolved_brand

    resolver = _production_pending_resolver()
    raw = _ai_proposal(
        product_fields=[
            {"field_key": "material", "value": {"state": "value", "value": {"locale": "es-CL", "value": "raw"}},
             "label_zh": "材质", "explanation_zh": "原始材质", "confidence": "high", "evidence": []},
        ],
    )
    request = _ai_request()
    system_default = _proposal(
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        fields=(_field("brand", "Genérica", warnings=("default_brand",)),
                _field("material_visual", "canonical", warnings=("kept",))),
    )
    cleaned = _normalize_resolved_brand(system_default, raw, request, resolver)
    assert [field.field_key for field in cleaned.product_fields] == ["material_visual"]
    assert cleaned.product_fields[0].warning_codes == ("kept",)

    real_brand = _proposal(
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        fields=(_field("brand", "Nike"), _field("material_visual", "canonical")),
    )
    preserved = _normalize_resolved_brand(real_brand, raw, request, resolver)
    assert [field.field_key for field in preserved.product_fields] == [
        "brand", "material_visual",
    ]
    assert preserved.product_fields[0].value_json == _text("Nike")


def test_formal_registered_type_workflow_stays_compatible_without_repair_hook():
    from commerce_ops.application.ai.service import AiService
    from commerce_ops.application.intake.workflow_ai import IntakeAiWorkflowService
    repo = _AiRepo()
    _ai_draft_session(repo)
    provider = _AiFakeProvider(raw_text=json.dumps(_ai_proposal()))
    service = IntakeAiWorkflowService(
        sessions=repo, ai_service=AiService(provider=provider),
    )
    service.start(
        session_id="isn_1", expected_version=0, context=_ai_editor(),
        profile=_ai_profile(), run_id="run-0001", at=_AI_T1,
    )
    finished = service.complete(
        session_id="isn_1", expected_version=1, context=_ai_editor(),
        request=_ai_request(), product_type_key="footwear", adapter_version="v1",
    )
    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.proposal is not None
    assert finished.proposal.product_type_key == "footwear"
    assert finished.proposal.adapter_version == "v1"


def test_projection_exposes_legal_targets_and_formal_unknown_note_is_history_only():
    proposal = _proposal(fields=(_field("not_a_declared_fact"),))
    definition = _registry().require("alfombras", GENERIC_ADAPTER_VERSION)
    projection = project_repair(proposal, definition)
    assert projection.issues
    assert projection.history_json is None
    assert projection.targets == ()

    from commerce_ops.application.intake.field_repair import repair_proposal
    noted = repair_proposal(proposal, definition)
    assert noted.proposal.product_fields == proposal.product_fields
    assert all(record.action != "note" for record in noted.records)


def test_variant_projection_keeps_targets_in_its_style_chain():
    base = _proposal(variant_fields=(_field("future_fact"),))
    first = base.styles[0].variants[0]
    many = replace(base, styles=(replace(base.styles[0], variants=(
        first,
        DraftVariant(variant_id="va_2", review_name="Azul"),
        DraftVariant(variant_id="va_3", review_name="Verde"),
    )),))
    definition = _registry().require("alfombras", GENERIC_ADAPTER_VERSION)
    targets = project_repair(many, definition).targets
    assert targets == ()


def test_diagnose_fields_is_json_safe_and_does_not_preview_write_history():
    proposal = _proposal(
        version=GENERIC_LEGACY_ADAPTER_VERSION,
        fields=(_field("material", "producto"),),
        style_fields=(_field("material", "estilo"),),
    )
    repo = _Repo(_session(proposal))
    service = IntakeReviewService(sessions=repo, product_types=_registry())
    diagnosis = service.diagnose_fields(repo.session)
    assert diagnosis["upgrade_available"] is True
    assert diagnosis["auto_change_count"] == 2
    assert diagnosis["history"] == {"entries": []}
    assert len(diagnosis["issues"]) == 1
    assert diagnosis["issues"][0]["original_field"]["value_json"] == _text("estilo")
    assert "defer" in diagnosis["issues"][0]["allowed_actions"]
    assert "map" in diagnosis["issues"][0]["allowed_actions"]
    assert diagnosis["targets"][0]["target_label_zh"] == "视觉材质/纹理"
    assert repo.save_count == 0
    json.dumps(diagnosis)


def test_auto_repair_is_one_cas_and_second_run_is_noop():
    repo = _Repo(_session(_proposal(version=GENERIC_LEGACY_ADAPTER_VERSION, fields=(_field("material"),))))
    service = IntakeReviewService(sessions=repo, product_types=_registry())
    updated = service.execute(_command(ReviewAction.AUTO_REPAIR_FIELDS, {}))
    assert repo.save_count == 1
    assert updated.version == 5
    assert updated.proposal.adapter_version == GENERIC_ADAPTER_VERSION
    second = service.execute(_command(ReviewAction.AUTO_REPAIR_FIELDS, {}, version=5))
    assert second == repo.session
    assert repo.save_count == 1


def test_resolve_field_manual_history_and_conflict_zero_save():
    proposal = _proposal(fields=(_field("not_a_declared_fact"),))
    repo = _Repo(_session(proposal))
    service = IntakeReviewService(sessions=repo, product_types=_registry())
    updated = service.execute(_command(
        ReviewAction.RESOLVE_FIELD,
        {
            "source_scope": "product", "source_field_key": "not_a_declared_fact",
            "action": "note",
        },
    ))
    assert repo.save_count == 1
    entry = json.loads(updated.proposal.field_repair_history_json)["entries"][0]
    assert entry["kind"] == "manual" and entry["actor"] == "alice"
    assert entry["target_field_key"] is None
    assert updated.proposal.product_fields == ()

    deferred_repo = _Repo(_session(_proposal(fields=(_field("extra_fact"),))))
    deferred_service = IntakeReviewService(sessions=deferred_repo, product_types=_registry())
    deferred = deferred_service.execute(_command(
        ReviewAction.RESOLVE_FIELD,
        {"source_scope": "product", "source_field_key": "extra_fact", "action": "defer"},
    ))
    deferred_entry = json.loads(deferred.proposal.field_repair_history_json)["entries"][0]
    assert deferred_entry["action"] == "defer"
    assert deferred_entry["actor"] == "alice"
    assert deferred_entry["source_scope"] == "product"
    assert deferred_entry["original_field"]["field_key"] == "extra_fact"
    assert deferred.proposal.product_fields == ()

    conflict_repo = _Repo(_session(_proposal(
        version=GENERIC_ADAPTER_VERSION_V2,
        fields=(_field("material_visual", "Tela de malla"),
                _field("material", "Polyester")),
    )))
    conflict_service = IntakeReviewService(
        sessions=conflict_repo, product_types=_registry())
    resolved = conflict_service.execute(_command(
        ReviewAction.RESOLVE_FIELD,
        {"source_scope": "product", "source_field_key": "material", "action": "defer"},
    ))
    resolved_entry = json.loads(resolved.proposal.field_repair_history_json)["entries"][0]
    assert resolved_entry["action"] == "defer"
    assert resolved_entry["original_field"]["field_key"] == "material"
    assert resolved_entry["actor"] == "alice"
    assert [field.field_key for field in resolved.proposal.product_fields] == [
        "material_visual",
    ]

    conflict_repo = _Repo(_session(_proposal(fields=(_field("material", "algodón"), _field("material_visual", "lino")))))
    conflict_service = IntakeReviewService(sessions=conflict_repo, product_types=_registry())
    with pytest.raises(InvalidArgumentError):
        conflict_service.execute(_command(
            ReviewAction.RESOLVE_FIELD,
            {
                "source_scope": "product", "source_field_key": "material",
                "action": "map", "target_scope": "product", "target_field_key": "material_visual",
            },
        ))
    assert conflict_repo.save_count == 0


def test_viewer_and_bad_action_are_rejected_without_save():
    repo = _Repo(_session(_proposal(fields=(_field("material"),))))
    service = IntakeReviewService(sessions=repo, product_types=_registry())
    with pytest.raises(PermissionDeniedError):
        service.execute(_command(ReviewAction.AUTO_REPAIR_FIELDS, {}, context=_ctx(write=False)))
    assert repo.save_count == 0
    with pytest.raises(InvalidArgumentError):
        service.execute(_command(
            ReviewAction.RESOLVE_FIELD,
            {"source_scope": "product", "source_field_key": "material", "action": "wat"},
        ))
    assert repo.save_count == 0
