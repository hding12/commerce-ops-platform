"""S3-04B Intake AI 工作流与严格 Proposal 映射测试（纯 Application，无 IO）。

覆盖（plans/2026-09-06-v2-s3-04-web-intake.md §4/§5 + 任务合同）：

- ``map_ai_proposal``：生成既有 ``ProposalDraft`` —— es-CL 主值 / 中文解释与依据 /
  high·medium·low 置信度 / 受控 code+label_es；越权 identity 不来自模型；缺失 /
  未知 / 重复 Style·Variant·media / 非法 value_json（binary float、非 object、
  重复键由上游拒绝）/ 非法 enum 一律拒绝且不覆盖旧稿；不含 raw text / 正文 / 媒体
  bytes；``repr`` 恒 ``<redacted>``。
- ``IntakeAiWorkflowService``：``start`` 先持久 AI_RUNNING 再返回；``complete`` 对
  ``AiService`` **恰调用一次**，成功严格映射并 ``finish_ai_run_success``，失败 /
  映射拒绝 ``finish_ai_run_failed`` 且保留原稿；``cancel`` 保留旧稿；取消后的迟到
  ``complete`` 因 run/version 不匹配在调用 Provider 之前拒绝；CAS 冲突不覆盖。
- Viewer（无 ``ai.invoke``）拒绝 start/complete/cancel。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from commerce_ops.application.ai.contracts import (
    AiCapability,
    AiRunMedia,
    AiRunRequest,
    ProfileSnapshot,
    ProviderTransportError,
    ProviderKind,
    ProviderTextResponse,
)
from commerce_ops.application.ai.service import AiService
from commerce_ops.application.contracts.capabilities import Capability
from commerce_ops.application.contracts.context import ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)

from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.contracts import (
    AiRunAuditStatus,
    Confidence,
    IntakeSession,
    IntakeSessionStatus,
    PENDING_ADAPTER_VERSION,
    PENDING_PRODUCT_TYPE_KEY,
    ProposalDraft,
    ProductTypeMatchStatus,
)
from commerce_ops.application.intake.workflow_ai import (
    INTAKE_PROPOSAL_SCHEMA,
    REASON_MAPPING_FAILED,
    IntakeAiWorkflowService,
    map_ai_proposal,
    missing_media_bindings,
    profile_summary_text,
    resolve_vlm_product_type,
)
from commerce_ops.application.intake.normalization import normalize_intake_output

UTC = timezone.utc

T0 = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)   # 创建
T1 = datetime(2026, 9, 5, 8, 5, 0, tzinfo=UTC)   # start
T2 = datetime(2026, 9, 5, 8, 6, 0, tzinfo=UTC)   # cancel

RUN = "run-0001"
PT_KEY = "footwear"
ADAPTER = "v1"
SHA = "a" * 64


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_bytes() -> bytes:
    return json.dumps({"lang": "es-CL"}).encode("utf-8")


def _profile(**overrides: object) -> ProfileSnapshot:
    defaults: dict[str, object] = {
        "profile_key": "intake_classify",
        "task_type": "classify",
        "provider_kind": ProviderKind.OPENAI_COMPATIBLE,
        "base_url": "https://api.example.com/v1",
        "model": "gpt-4o",
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": (AiCapability.TEXT, AiCapability.VISION),
    }
    defaults.update(overrides)
    return ProfileSnapshot(**defaults)  # type: ignore[arg-type]


def evid(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "evidence_type": "image",
        "source_id": "sha_" + "a" * 60,
        "summary_zh": "主图可见该信息。",
    }
    out.update(kw)
    return out


def ai_field(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "field_key": "material",
        "value": {"es": "cuero"},
        "label_zh": "材质",
        "explanation_zh": "来自商品面料描述。",
        "confidence": "high",
        "evidence": [],
        "warning_codes": [],
    }
    out.update(kw)
    return out


def ai_variant(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "variant_id": "va_1",
        "review_name": "Rojo / 42",
        "color": {"code": "rojo", "label_es": "Rojo"},
        "size": {"code": "42", "label_es": "42"},
        "fields": [ai_field()],
        "hero_media_ids": ["m_0001"],
        "detail_media_ids": ["m_0002"],
    }
    out.update(kw)
    return out


def ai_style(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "style_id": "st_1",
        "name_es": "Zapatilla",
        "fields": [],
        "variants": [ai_variant()],
    }
    out.update(kw)
    return out


def ai_proposal(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "name_es": "Zapatilla deportiva",
        "product_key_candidate": "zapatilla-deportiva",
        "product_fields": [
            {
                "field_key": "brand",
                "value": {"code": "nike", "label_es": "Nike"},
                "label_zh": "品牌",
                "explanation_zh": "来源主图品牌标志。",
                "confidence": "medium",
                "evidence": [evid()],
            }
        ],
        "styles": [ai_style()],
        "unused_media_ids": ["m_0003"],
    }
    out.update(kw)
    return out


def _map(data: object, **kw: object) -> ProposalDraft:
    base: dict[str, object] = {
        "ai_run_id": RUN,
        "product_type_key": PT_KEY,
        "adapter_version": ADAPTER,
    }
    base.update(kw)
    return map_ai_proposal(data, **base)  # type: ignore[arg-type]


def editor() -> ExecutionContext:
    return ExecutionContext(
        actor="editor-42",
        source=Source.WEB,
        capabilities=[Capability.AI_INVOKE, Capability.READ],
        request_id="req_1",
    )


def viewer() -> ExecutionContext:
    return ExecutionContext(
        actor="viewer-1",
        source=Source.WEB,
        capabilities=[Capability.READ],
        request_id="req_v",
    )


class _FakeProvider:
    """记录调用次数；返回给定 raw_text 或抛错。"""

    def __init__(self, raw_text: str | None = None) -> None:
        self.raw_text = raw_text
        self.calls: list[tuple[AiRunRequest, float]] = []

    def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
        self.calls.append((request, timeout_seconds))
        return ProviderTextResponse(raw_text=self.raw_text if self.raw_text is not None else "")


class _Repo:
    """内存 IntakeSessionRepository（线性 CAS）。"""

    def __init__(self) -> None:
        self._store: dict[str, IntakeSession] = {}
        self.gets = 0
        self.saves = 0

    def create(self, session: IntakeSession) -> None:
        if session.session_id in self._store:
            raise ConflictError("duplicate", details={"reason": "duplicate_session_id"})
        self._store[session.session_id] = session

    def get(self, session_id: str) -> IntakeSession | None:
        self.gets += 1
        return self._store.get(session_id)

    def save(self, session: IntakeSession, expected_version: int) -> None:
        stored = self._store.get(session.session_id)
        if stored is None:
            raise NotFoundError("missing", details={"reason": "missing_session"})
        if stored.version != expected_version or session.version != expected_version + 1:
            raise ConflictError("version mismatch", details={"reason": "version_mismatch"})
        self.saves += 1
        self._store[session.session_id] = session

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        return None

    def store_applied(self, session: IntakeSession) -> None:
        """测试用：并发写者直接替换存储中的会话。"""
        self._store[session.session_id] = session

    def drop(self, session_id: str) -> None:
        self._store.pop(session_id, None)


def _service(repo: _Repo, provider: _FakeProvider) -> IntakeAiWorkflowService:
    return IntakeAiWorkflowService(sessions=repo, ai_service=AiService(provider=provider))


def _draft_session(repo: _Repo, *, at: datetime = T0) -> IntakeSession:
    draft = review_mod.create_intake_session(
        session_id="isn_1",
        created_by="editor-42",
        input_manifest_json=manifest_bytes(),
        input_text="Zapatilla deportiva roja.",
        at=at,
    )
    repo.create(draft)
    return draft


def _success_audit(run_id: str) -> object:
    from commerce_ops.application.intake.contracts import AiRunAudit

    return AiRunAudit(
        run_id=run_id,
        profile_summary=profile_summary_text(_profile()),
        status=AiRunAuditStatus.SUCCESS,
        started_at=T0,
        finished_at=T1,
    )


def _old_proposal(run_id: str = "run-old") -> ProposalDraft:
    return _map(ai_proposal(name_es="Zapatilla vieja", product_key_candidate="zapatilla-vieja"), ai_run_id=run_id)


def _review_session(repo: _Repo, *, version: int = 1) -> IntakeSession:
    old = _old_proposal()
    session = IntakeSession(
        session_id="isn_1",
        created_by="editor-42",
        input_manifest_json=manifest_bytes(),
        status=IntakeSessionStatus.REVIEW,
        version=version,
        proposal=old,
        proposal_ai_run_audit=_success_audit(old.ai_run_id),
        input_text="Zapatilla deportiva roja.",
        created_at=T0,
        updated_at=T0,
    )
    repo.create(session)
    return session


def _request(run_id: str = RUN, **kw: object) -> AiRunRequest:
    defaults: dict[str, object] = {
        "run_id": run_id,
        "profile": _profile(),
        "prompt": "Describe el calzado.",
        "schema": INTAKE_PROPOSAL_SCHEMA,
    }
    defaults.update(kw)
    return AiRunRequest(**defaults)  # type: ignore[arg-type]


def _media(media_id: str) -> AiRunMedia:
    blob = b"\x89PNG\r\n\x1a\n" + media_id.encode("utf-8")
    return AiRunMedia(
        media_id=media_id,
        mime_type="image/png",
        sha256=hashlib.sha256(blob).hexdigest(),
        content=blob,
    )


# ---------------------------------------------------------------------------
# map_ai_proposal：正确映射
# ---------------------------------------------------------------------------


def test_map_valid_proposal_generates_existing_draft() -> None:
    draft = _map(ai_proposal())
    assert isinstance(draft, ProposalDraft)
    assert draft.ai_run_id == RUN
    assert draft.product_type_key == PT_KEY
    assert draft.adapter_version == ADAPTER
    # es-CL 主值
    assert draft.name_es == "Zapatilla deportiva"
    assert draft.product_key_candidate == "zapatilla-deportiva"
    assert draft.initial_hero_version_name == "首版主图"  # 默认
    assert draft.styles[0].name_es == "Zapatilla"
    assert draft.styles[0].variants[0].review_name == "Rojo / 42"
    # 中文解释 / 依据
    assert draft.styles[0].variants[0].fields[0].label_zh == "材质"
    assert draft.styles[0].variants[0].fields[0].explanation_zh == "来自商品面料描述。"
    assert draft.styles[0].variants[0].fields[0].evidence == ()
    # 置信度
    assert draft.styles[0].variants[0].fields[0].confidence is Confidence.HIGH
    assert draft.product_fields[0].confidence is Confidence.MEDIUM
    # 受控 code + label_es
    assert draft.styles[0].variants[0].color_dimension is not None
    assert draft.styles[0].variants[0].color_dimension.current.code == "rojo"
    assert draft.styles[0].variants[0].color_dimension.current.label_es == "Rojo"
    assert draft.product_fields[0].value_json == canon({"code": "nike", "label_es": "Nike"})
    # 未人工编辑：value == original
    assert draft.styles[0].variants[0].fields[0].value_json == draft.styles[0].variants[0].fields[0].original_ai_value_json
    assert not draft.styles[0].variants[0].fields[0].manually_edited
    # 校验刷新前 warnings/errors 为空
    assert draft.warnings == () and draft.errors == ()
    assert draft.unused_media_ids == ("m_0003",)


def test_map_generic_singleton_styles_are_collapsed_to_variants() -> None:
    second_variant = ai_variant(
        variant_id="va_2", review_name="Azul / 42",
        color={"code": "azul", "label_es": "Azul"},
    )
    draft = _map(
        ai_proposal(styles=[ai_style(), ai_style(
            style_id="st_2", name_es="Otro diseño",
            variants=[second_variant],
        )]),
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=PENDING_ADAPTER_VERSION,
    )
    assert len(draft.styles) == 1
    assert [variant.variant_id for variant in draft.styles[0].variants] == [
        "va_1", "va_2"
    ]


def test_map_product_type_candidate_optional_and_stable_unknown_for_generic() -> None:
    """AI 新类目候选：已登记类型可选；通用保留类型缺候选时回退稳定 unknown。"""
    from commerce_ops.application.intake.contracts import (
        PENDING_ADAPTER_VERSION,
        PENDING_PRODUCT_TYPE_KEY,
        UNKNOWN_PRODUCT_TYPE_CANDIDATE,
    )

    # 已登记类型：缺候选不阻断
    assert _map(ai_proposal()).product_type_candidate is None
    # 提供候选：严格校验并持久化（machine token + 可选西语 label）
    data = ai_proposal()
    data["product_type_candidate"] = "calzado_deportivo"
    data["product_type_candidate_label_es"] = "Calzado deportivo"
    draft = _map(data)
    assert draft.product_type_candidate == "calzado_deportivo"
    assert draft.product_type_candidate_label_es == "Calzado deportivo"

    # 通用保留类型：模型省略候选 → 回退稳定 unknown 候选（草稿仍可持久化）
    generic_default = _map(ai_proposal(),
                           product_type_key=PENDING_PRODUCT_TYPE_KEY,
                           adapter_version=PENDING_ADAPTER_VERSION)
    assert generic_default.product_type_candidate == \
        UNKNOWN_PRODUCT_TYPE_CANDIDATE

    # 通用保留类型 + 候选 → 通过，候选随草稿持久化
    data = ai_proposal()
    data["product_type_candidate"] = "categoria_generica"
    generic = _map(data, product_type_key=PENDING_PRODUCT_TYPE_KEY,
                   adapter_version=PENDING_ADAPTER_VERSION)
    assert generic.product_type_key == PENDING_PRODUCT_TYPE_KEY
    assert generic.product_type_candidate == "categoria_generica"

    # 非法候选形状（渠道 ID / 大写 / 空格 / 符号）→ 拒绝，不把渠道 ID 当候选
    for bad in ("MLC1234", "Categoria Generica", "categoria:1", ""):
        data = ai_proposal()
        data["product_type_candidate"] = bad
        with pytest.raises(InvalidArgumentError):
            _map(data)
    # 有 label 无候选 → 拒绝
    data = ai_proposal()
    data["product_type_candidate_label_es"] = "Categoría"
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_optional_initial_hero_and_empty_product_fields() -> None:
    data = ai_proposal()
    data["initial_hero_version_name"] = "主图 v1"
    data["product_fields"] = []
    data.pop("unused_media_ids", None)
    draft = _map(data)
    assert draft.initial_hero_version_name == "主图 v1"
    assert draft.product_fields == ()
    assert draft.unused_media_ids == ()


def test_map_missing_brand_is_a_low_confidence_typed_default() -> None:
    data = ai_proposal(product_fields=[])
    normalized, _warnings = normalize_intake_output(value=data, schema=INTAKE_PROPOSAL_SCHEMA)
    draft = _map(normalized)
    brand = next(item for item in draft.product_fields if item.field_key == "brand")
    assert json.loads(brand.value_json) == {
        "state": "value",
        "value": {"locale": "es-CL", "value": "Genérica"},
    }
    assert brand.confidence is Confidence.LOW
    assert brand.evidence == ()
    assert brand.warning_codes == ("default_brand",)


@pytest.mark.parametrize("empty_value", [None, "", "   ", {"state": "unset"}])
def test_map_empty_or_unset_brand_uses_the_same_default(empty_value: object) -> None:
    data = ai_proposal(product_fields=[ai_field(field_key="brand", value=empty_value)])
    normalized, _warnings = normalize_intake_output(value=data, schema=INTAKE_PROPOSAL_SCHEMA)
    draft = _map(normalized)
    brand = next(item for item in draft.product_fields if item.field_key == "brand")
    assert json.loads(brand.value_json)["value"]["value"] == "Genérica"


def test_map_existing_brand_is_preserved_without_default_warning() -> None:
    existing = ai_field(
        field_key="brand",
        value={"state": "value", "value": {"locale": "es-CL", "value": "Nike"}},
        confidence="high",
        evidence=[evid()],
    )
    draft = _map(ai_proposal(product_fields=[existing]))
    brand = next(item for item in draft.product_fields if item.field_key == "brand")
    assert json.loads(brand.value_json)["value"]["value"] == "Nike"
    assert brand.warning_codes == ()


def test_map_duplicate_brand_is_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _map(ai_proposal(product_fields=[ai_field(field_key="brand"), ai_field(field_key="brand")]))
    assert excinfo.value.details["reason"] == "duplicate_field_key"


def test_map_dimension_not_applicable_when_null_or_absent() -> None:
    data = ai_proposal()
    variant = ai_variant()
    variant["color"] = None
    variant.pop("size", None)
    data["styles"] = [ai_style(variants=[variant])]
    draft = _map(data)
    var = draft.styles[0].variants[0]
    assert var.color_dimension is None
    assert var.size_dimension is None


def test_map_identity_is_orchestrator_controlled_not_from_model() -> None:
    # data 中携带任何身份相关键都算未知字段而拒绝（模型不能伪造 run/product_type）。
    data = ai_proposal()
    data["ai_run_id"] = RUN
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_repr_is_redacted_and_holds_no_raw_media_text() -> None:
    data = ai_proposal()
    draft = _map(data)
    text = repr(draft)
    assert "cuero" not in text and "Zapatilla" not in text
    # 不含媒体 bytes / 原始正文
    assert "input" not in text.lower()


# ---------------------------------------------------------------------------
# map_ai_proposal：严格拒绝（不覆盖旧稿；details 不回显内容）
# ---------------------------------------------------------------------------


def test_map_rejects_missing_required() -> None:
    data = ai_proposal()
    data.pop("name_es")
    with pytest.raises(InvalidArgumentError) as ei:
        _map(data)
    assert ei.value.details["reason"] in ("missing_field",)


def test_map_rejects_unknown_field_at_proposal_level() -> None:
    data = ai_proposal()
    data["extra"] = {"x": 1}
    with pytest.raises(InvalidArgumentError) as ei:
        _map(data)
    assert ei.value.details["reason"] == "unknown_field"
    assert "extra" not in str(ei.value)


def test_map_rejects_unknown_field_inside_field() -> None:
    data = ai_proposal()
    f = ai_field()
    f["sneaky"] = "value"
    data["styles"] = [ai_style(variants=[ai_variant(fields=[f])])]
    with pytest.raises(InvalidArgumentError) as ei:
        _map(data)
    assert ei.value.details["reason"] == "unknown_field"


def test_map_rejects_duplicate_style_id() -> None:
    data = ai_proposal(styles=[ai_style(), ai_style()])
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_rejects_duplicate_variant_id_across_styles() -> None:
    data = ai_proposal(
        styles=[
            ai_style(),
            ai_style(style_id="st_2", variants=[ai_variant()]),
        ]
    )
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_rejects_duplicate_media_within_role() -> None:
    variant = ai_variant(hero_media_ids=["m_0001", "m_0001"])
    data = ai_proposal(styles=[ai_style(variants=[variant])])
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_rejects_bound_media_in_unused() -> None:
    data = ai_proposal(unused_media_ids=["m_0001"])
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_rejects_binary_float_value() -> None:
    f = ai_field(value={"es": 1.5})
    data = ai_proposal(styles=[ai_style(variants=[ai_variant(fields=[f])])])
    with pytest.raises(InvalidArgumentError) as ei:
        _map(data)
    assert ei.value.details["reason"] == "binary_float"


def test_map_rejects_non_object_value() -> None:
    f = ai_field(value="cuero")
    data = ai_proposal(styles=[ai_style(variants=[ai_variant(fields=[f])])])
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_rejects_unknown_confidence_enum() -> None:
    f = ai_field(confidence="certain")
    data = ai_proposal(styles=[ai_style(variants=[ai_variant(fields=[f])])])
    with pytest.raises(InvalidArgumentError) as ei:
        _map(data)
    assert ei.value.details["reason"] == "unknown_enum"


def test_map_rejects_non_kebab_key_candidate() -> None:
    data = ai_proposal(product_key_candidate="Zapatilla Deportiva")
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_rejects_missing_style() -> None:
    data = ai_proposal(styles=[])
    with pytest.raises(InvalidArgumentError):
        _map(data)


def test_map_raises_on_non_object_input() -> None:
    with pytest.raises(InvalidArgumentError):
        _map("not-a-proposal")


# ---------------------------------------------------------------------------
# IntakeAiWorkflowService：start
# ---------------------------------------------------------------------------


def test_start_persists_ai_running_and_bumps_version() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider()
    service = _service(repo, provider)

    started = service.start(
        session_id="isn_1", expected_version=0, context=editor(),
        profile=_profile(), run_id=RUN, at=T1,
    )
    assert started.status is IntakeSessionStatus.AI_RUNNING
    assert started.ai_run_id == RUN
    assert started.version == 1
    assert started.ai_run_audit is not None
    assert started.ai_run_audit.status is AiRunAuditStatus.RUNNING
    assert started.resume_status is IntakeSessionStatus.DRAFT
    # 已持久化（repository.get 返回 AI_RUNNING）
    persisted = repo.get("isn_1")
    assert persisted is not None and persisted.status is IntakeSessionStatus.AI_RUNNING
    # 不调用 Provider
    assert provider.calls == []


def test_start_viewer_rejected_before_any_state_change() -> None:
    repo = _Repo()
    draft = _draft_session(repo)
    service = _service(repo, _FakeProvider())
    with pytest.raises(PermissionDeniedError):
        service.start(session_id="isn_1", expected_version=0, context=viewer(),
                      profile=_profile(), run_id=RUN)
    assert repo.get("isn_1").version == draft.version  # 未变更


def test_start_version_mismatch_conflicts() -> None:
    repo = _Repo()
    _draft_session(repo)
    service = _service(repo, _FakeProvider())
    with pytest.raises(ConflictError):
        service.start(session_id="isn_1", expected_version=5, context=editor(),
                      profile=_profile(), run_id=RUN)


def test_start_missing_session_not_found() -> None:
    repo = _Repo()
    service = _service(repo, _FakeProvider())
    with pytest.raises(NotFoundError):
        service.start(session_id="missing", expected_version=0, context=editor(),
                      profile=_profile(), run_id=RUN)


# ---------------------------------------------------------------------------
# IntakeAiWorkflowService：complete
# ---------------------------------------------------------------------------


def test_complete_success_maps_and_finishes_review_single_provider_call() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)

    finished = service.complete(
        session_id="isn_1", expected_version=1, context=editor(),
        request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
    )
    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.version == 2
    assert finished.proposal is not None
    assert finished.proposal.name_es == "Zapatilla deportiva"
    assert finished.proposal.ai_run_id == RUN
    assert finished.ai_run_audit is not None
    assert finished.ai_run_audit.status is AiRunAuditStatus.SUCCESS
    # 恰一次 Provider 调用
    assert len(provider.calls) == 1
    # 持久化
    persisted = repo.get("isn_1")
    assert persisted is not None and persisted.status is IntakeSessionStatus.REVIEW


def test_complete_multiple_media_calls_provider_once_in_input_order() -> None:
    """多图 complete：全部 media 保持输入顺序，同一次 Provider 调用。"""
    repo = _Repo()
    _draft_session(repo)
    media = (_media("m_0001"), _media("m_0002"), _media("m_0003"))
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)

    finished = service.complete(
        session_id="isn_1", expected_version=1, context=editor(),
        request=_request(media=media), product_type_key=PT_KEY,
        adapter_version=ADAPTER, timeout_seconds=900.0,
    )

    assert finished.status is IntakeSessionStatus.REVIEW
    # 恰一次 Provider 调用，且同一次请求携带全部媒体（原顺序、原 media_id）。
    assert len(provider.calls) == 1
    called, timeout = provider.calls[0]
    assert [item.media_id for item in called.media] == ["m_0001", "m_0002", "m_0003"]
    assert timeout == 900.0
    # 输入媒体对象与媒体清单未被压缩/替换/重排。
    assert [item.media_id for item in media] == ["m_0001", "m_0002", "m_0003"]
    # 审核稿把输入媒体全部绑定或显式声明 unused（完整性门禁通过）。
    assert finished.proposal is not None
    variant = finished.proposal.styles[0].variants[0]
    assert variant.hero_media_ids == ("m_0001",)
    assert variant.detail_media_ids == ("m_0002",)
    assert finished.proposal.unused_media_ids == ("m_0003",)


def test_complete_unbound_input_media_is_mapping_failure_and_keeps_draft() -> None:
    """输入 media_id 既未绑定也未列入 unused → mapping failure，保留旧稿。"""
    repo = _Repo()
    _review_session(repo)
    old_proposal = repo.get("isn_1").proposal
    # Proposal 只绑定 m_0001/m_0002 并把 m_0003 列入 unused；输入多出 m_0004。
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=1, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    media = (_media("m_0001"), _media("m_0002"), _media("m_0003"), _media("m_0004"))

    finished = service.complete(
        session_id="isn_1", expected_version=2, context=editor(),
        request=_request(media=media), product_type_key=PT_KEY,
        adapter_version=ADAPTER,
    )

    assert finished.status is IntakeSessionStatus.REVIEW  # 回到运行前状态
    assert finished.proposal is old_proposal  # 旧稿保留
    assert finished.ai_run_audit is not None
    assert finished.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert REASON_MAPPING_FAILED in finished.ai_run_audit.errors
    assert len(provider.calls) == 1


def test_complete_media_explicitly_unused_is_accepted() -> None:
    """输入 media_id 列入 unused 视为已声明，不算静默丢失。"""
    repo = _Repo()
    _draft_session(repo)
    data = ai_proposal(
        styles=[ai_style(variants=[ai_variant(hero_media_ids=[], detail_media_ids=[])])],
        unused_media_ids=["m_0001", "m_0002"],
    )
    provider = _FakeProvider(raw_text=json.dumps(data))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)

    finished = service.complete(
        session_id="isn_1", expected_version=1, context=editor(),
        request=_request(media=(_media("m_0001"), _media("m_0002"))),
        product_type_key=PT_KEY, adapter_version=ADAPTER,
    )

    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.proposal is not None
    assert finished.proposal.unused_media_ids == ("m_0001", "m_0002")
    assert len(provider.calls) == 1


def test_missing_media_bindings_reports_unbound_media_in_order() -> None:
    """门禁助手：保序、去重、只报告既未绑定也未列入 unused 的输入媒体。"""
    draft = _map(ai_proposal())  # 绑定 m_0001/m_0002，unused m_0003
    assert missing_media_bindings(draft, []) == ()
    assert missing_media_bindings(draft, ["m_0001", "m_0002", "m_0003"]) == ()
    assert missing_media_bindings(
        draft, ["m_0004", "m_0001", "m_0004", "m_0005"]
    ) == ("m_0004", "m_0005")


def test_media_gate_only_constrains_input_media_ids() -> None:
    """门禁只约束本次 ``request.media``：文本-only 与额外 AI 引用都不受影响。"""
    # (a) 文本-only：无输入 media，Proposal 引用任意 media_id 仍成功。
    repo = _Repo()
    _draft_session(repo)
    service = _service(repo, _FakeProvider(raw_text=json.dumps(ai_proposal())))
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    finished = service.complete(
        session_id="isn_1", expected_version=1, context=editor(),
        request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
    )
    assert finished.status is IntakeSessionStatus.REVIEW

    # (b) 有输入 media：Proposal 额外引用非输入 id 不触发失败，只要输入全部被绑定。
    repo2 = _Repo()
    _draft_session(repo2)
    data = ai_proposal(
        styles=[
            ai_style(
                variants=[
                    ai_variant(hero_media_ids=["m_0001"], detail_media_ids=["m_9999"])
                ]
            )
        ],
        unused_media_ids=[],
    )
    service2 = _service(repo2, _FakeProvider(raw_text=json.dumps(data)))
    service2.start(session_id="isn_1", expected_version=0, context=editor(),
                   profile=_profile(), run_id=RUN, at=T1)
    finished2 = service2.complete(
        session_id="isn_1", expected_version=1, context=editor(),
        request=_request(media=(_media("m_0001"),)),
        product_type_key=PT_KEY, adapter_version=ADAPTER,
    )
    assert finished2.status is IntakeSessionStatus.REVIEW


def test_complete_provider_failure_keeps_old_draft_and_finishes_failed() -> None:
    repo = _Repo()
    _review_session(repo)  # REVIEW with old proposal
    old_proposal = repo.get("isn_1").proposal
    # 非法 JSON → AiService 失败（保留原稿）
    provider = _FakeProvider(raw_text="not-json")
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=1, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)

    finished = service.complete(
        session_id="isn_1", expected_version=2, context=editor(),
        request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
    )
    assert finished.status is IntakeSessionStatus.REVIEW  # 回到运行前状态
    assert finished.proposal is old_proposal  # 原稿对象保留
    assert finished.ai_run_audit is not None
    assert finished.ai_run_audit.status is AiRunAuditStatus.FAILED
    # 原成功来源审计不被覆盖
    assert finished.proposal_ai_run_audit is not None
    assert finished.proposal_ai_run_audit.status is AiRunAuditStatus.SUCCESS
    assert len(provider.calls) == 1


def test_complete_mapping_rejection_finishes_failed_and_keeps_draft() -> None:
    repo = _Repo()
    _review_session(repo)
    old_proposal = repo.get("isn_1").proposal
    # AiService 形状校验通过（宽松），但严格映射因重复 style_id 拒绝
    bad = ai_proposal(styles=[ai_style(), ai_style()])
    provider = _FakeProvider(raw_text=json.dumps(bad))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=1, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    finished = service.complete(
        session_id="isn_1", expected_version=2, context=editor(),
        request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
    )
    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.proposal is old_proposal
    assert finished.ai_run_audit is not None
    assert finished.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert "proposal_mapping_failed" in finished.ai_run_audit.errors
    assert len(provider.calls) == 1


def test_complete_persists_schema_field_error_code_in_audit() -> None:
    repo = _Repo()
    _review_session(repo)
    provider = _FakeProvider(
        raw_text=json.dumps({
            "name_es": None,
            "product_key_candidate": "zapatilla-deportiva",
            "styles": [],
        })
    )
    service = _service(repo, provider)
    service.start(
        session_id="isn_1", expected_version=1, context=editor(),
        profile=_profile(), run_id=RUN, at=T1,
    )
    finished = service.complete(
        session_id="isn_1", expected_version=2, context=editor(),
        request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
    )
    assert finished.ai_run_audit is not None
    assert finished.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert "invalid_type" in finished.ai_run_audit.errors
    assert "field_error.invalid_type.name_es" in finished.ai_run_audit.errors
    assert len(provider.calls) == 1


def test_target_generation_failure_keeps_provider_error_codes_in_audit() -> None:
    """目标类型二次生成失败时保留 Provider 的稳定错误码。"""
    repo = _Repo()
    _review_session(repo)

    class _SecondCallFailureProvider:
        def __init__(self) -> None:
            self.calls: list[tuple[AiRunRequest, float]] = []

        def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
            self.calls.append((request, timeout_seconds))
            if len(self.calls) == 2:
                raise ProviderTransportError(
                    "remote details must not escape",
                    details={"status": 503},
                )
            return ProviderTextResponse(
                raw_text=json.dumps(ai_proposal(product_type_candidate="alfombra"))
            )

    class _TargetResolver(_CandidateDefaults):
        def proposal_is_compatible(self, proposal: object, key: object, version: object) -> bool:
            return False

        def build_target_request(self, request: AiRunRequest, key: object, version: object) -> AiRunRequest:
            return request

    provider = _SecondCallFailureProvider()
    service = IntakeAiWorkflowService(
        sessions=repo,
        ai_service=AiService(provider=provider),
        product_type_defaults=_TargetResolver(("alfombras", "0.1.0")),
    )
    service.start(
        session_id="isn_1", expected_version=1, context=editor(),
        profile=_profile(), run_id=RUN, at=T1,
    )
    finished = service.complete(
        session_id="isn_1", expected_version=2, context=editor(),
        request=_request(), product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=PENDING_ADAPTER_VERSION,
    )
    assert finished.ai_run_audit is not None
    assert finished.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert "proposal_mapping_failed" in finished.ai_run_audit.errors
    assert "provider_http_503" in finished.ai_run_audit.errors
    assert len(provider.calls) == 2


def test_complete_viewer_rejected() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    with pytest.raises(PermissionDeniedError):
        service.complete(
            session_id="isn_1", expected_version=1, context=viewer(),
            request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
        )
    assert provider.calls == []


def test_complete_when_not_running_rejected_before_provider() -> None:
    repo = _Repo()
    _draft_session(repo)  # never started
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    service = _service(repo, provider)
    with pytest.raises(InvalidStateError):
        service.complete(
            session_id="isn_1", expected_version=0, context=editor(),
            request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
        )
    assert provider.calls == []


def test_complete_request_run_mismatch_rejected() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    with pytest.raises(InvalidStateError):
        service.complete(
            session_id="isn_1", expected_version=1, context=editor(),
            request=_request(run_id="run-other"), product_type_key=PT_KEY,
            adapter_version=ADAPTER,
        )
    assert provider.calls == []


def test_complete_success_replaces_old_draft() -> None:
    repo = _Repo()
    _review_session(repo)
    old_proposal = repo.get("isn_1").proposal
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal(name_es="Nueva")))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=1, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    finished = service.complete(
        session_id="isn_1", expected_version=2, context=editor(),
        request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
    )
    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.proposal is not None
    assert finished.proposal is not old_proposal  # 整体替换
    assert finished.proposal.name_es == "Nueva"


# ---------------------------------------------------------------------------
# cancel / 迟到
# ---------------------------------------------------------------------------


def test_cancel_keeps_old_draft_and_records_cancelled() -> None:
    repo = _Repo()
    _review_session(repo)
    old_proposal = repo.get("isn_1").proposal
    service = _service(repo, _FakeProvider())
    service.start(session_id="isn_1", expected_version=1, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    cancelled = service.cancel(
        session_id="isn_1", expected_version=2, context=editor(), run_id=RUN, at=T2,
    )
    assert cancelled.status is IntakeSessionStatus.REVIEW
    assert cancelled.proposal is old_proposal
    assert cancelled.ai_run_audit is not None
    assert cancelled.ai_run_audit.status is AiRunAuditStatus.CANCELLED
    assert cancelled.version == 3


def test_late_complete_after_cancel_rejected_before_provider() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    service = _service(repo, provider)
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    service.cancel(session_id="isn_1", expected_version=1, context=editor(),
                   run_id=RUN, at=T2)
    # 迟到 complete：expected_version 仍是运行期版本(1)，当前已 v2 → 版本冲突，
    # Provider 不被调用，原稿不被覆盖。
    with pytest.raises(ConflictError):
        service.complete(
            session_id="isn_1", expected_version=1, context=editor(),
            request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
        )
    assert provider.calls == []
    persisted = repo.get("isn_1")
    assert persisted is not None and persisted.status is IntakeSessionStatus.DRAFT
    assert persisted.proposal is None


def test_cancel_wrong_run_id_rejected() -> None:
    repo = _Repo()
    _draft_session(repo)
    service = _service(repo, _FakeProvider())
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    with pytest.raises(InvalidStateError):
        service.cancel(session_id="isn_1", expected_version=1, context=editor(),
                       run_id="run-other")


def test_cancel_not_running_rejected() -> None:
    repo = _Repo()
    _draft_session(repo)  # 从未启动
    service = _service(repo, _FakeProvider())
    with pytest.raises(InvalidStateError):
        service.cancel(session_id="isn_1", expected_version=0, context=editor(),
                       run_id=RUN)


def test_cancel_viewer_rejected() -> None:
    repo = _Repo()
    _draft_session(repo)
    service = _service(repo, _FakeProvider())
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    with pytest.raises(PermissionDeniedError):
        service.cancel(session_id="isn_1", expected_version=1, context=viewer(),
                       run_id=RUN)


def test_complete_cas_conflict_does_not_overwrite_concurrent_state() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    service = _service(repo, provider)
    running = service.start(session_id="isn_1", expected_version=0, context=editor(),
                            profile=_profile(), run_id=RUN, at=T1)
    # 并发写者已在同 Session 上推进过版本（如另一场域完成的编辑），存储版本漂移。
    concurrent = review_mod.cancel_ai_run(running, run_id=RUN, at=T2)
    repo.store_applied(concurrent)
    with pytest.raises(ConflictError):
        service.complete(
            session_id="isn_1", expected_version=1, context=editor(),
            request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
        )
    persisted = repo.get("isn_1")
    assert persisted is not None and persisted.status is IntakeSessionStatus.DRAFT
    assert persisted.version == 2  # 不被迟到结果覆盖


# ---------------------------------------------------------------------------
# 公开面安全
# ---------------------------------------------------------------------------


def test_session_repr_never_leaks_raw_text_or_input() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps({"name_es": "SECRETBODY",
                                                  "product_key_candidate": "x",
                                                  "styles": [{"style_id": "s", "name_es": "N",
                                                              "variants": []}]}))
    service = _service(repo, provider)
    started = service.start(session_id="isn_1", expected_version=0,
                            context=editor(), profile=_profile(), run_id=RUN, at=T1)
    text = repr(started)
    assert "SECRETBODY" not in text
    assert "Zapatilla" not in text
    assert "<redacted>" in text


def test_invalid_timeout_rejected() -> None:
    repo = _Repo()
    _draft_session(repo)
    service = _service(repo, _FakeProvider())
    service.start(session_id="isn_1", expected_version=0, context=editor(),
                  profile=_profile(), run_id=RUN, at=T1)
    with pytest.raises(InvalidArgumentError):
        service.complete(
            session_id="isn_1", expected_version=1, context=editor(),
            request=_request(), product_type_key=PT_KEY, adapter_version=ADAPTER,
            timeout_seconds=0,
        )


class _CandidateDefaults:
    def __init__(self, result: tuple[str, str] | None) -> None:
        self.result = result

    def resolve_product_type_candidate(self, candidate: object) -> tuple[str, str] | None:
        return self.result


def test_vlm_candidate_alias_resolves_to_controlled_registry_identity() -> None:
    draft = _map(
        ai_proposal(product_type_candidate="alfombra",
                    product_type_candidate_label_es="Alfombra",
                    product_type_confidence="high",
                    product_type_reason="visible floor textile"),
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=PENDING_ADAPTER_VERSION,
    )
    resolved = resolve_vlm_product_type(
        draft, _CandidateDefaults(("alfombras", "0.1.0")))
    assert resolved.product_type_key == "alfombras"
    assert resolved.adapter_version == "0.1.0"
    assert resolved.product_type_match_status is ProductTypeMatchStatus.MATCHED
    assert resolved.product_type_candidate == "alfombra"
    assert resolved.product_type_reason == "visible floor textile"


def test_vlm_unknown_and_explicit_type_never_overwrite_identity() -> None:
    unknown = _map(
        ai_proposal(product_type_candidate="producto_nuevo"),
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=PENDING_ADAPTER_VERSION,
    )
    unresolved = resolve_vlm_product_type(
        unknown, _CandidateDefaults(("alfombras", "0.1.0")))
    assert unresolved.product_type_key == PENDING_PRODUCT_TYPE_KEY
    assert unresolved.product_type_match_status is ProductTypeMatchStatus.UNKNOWN

    explicit = _map(
        ai_proposal(product_type_candidate="alfombra",
                    product_type_reason="model reason"),
        product_type_key="leggings", adapter_version="1.0.0",
    )
    kept = resolve_vlm_product_type(
        explicit, _CandidateDefaults(("alfombras", "0.1.0")))
    assert kept.product_type_key == "leggings"
    assert kept.adapter_version == "1.0.0"
    assert kept.product_type_match_status is ProductTypeMatchStatus.MANUAL
    assert kept.product_type_reason == "model reason"
