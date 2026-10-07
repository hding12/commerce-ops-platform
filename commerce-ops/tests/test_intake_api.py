"""S3-04D1 Intake FastAPI 薄 API 回归测试（7 API + 受控 GET 媒体端点）。

范围与边界（覆盖 Codex 验收修正点）：

- **真实 Application 装配**：B3（IntakeReviewService）/ B4（StartGenerationService /
  CompleteGenerationService）/ B5（IntakeSubmissionService + IntakeSubmissionCommand）/
  B6（IntakeQueryService / IntakeValidationService）用**真实合入服务**注入；
  create 走与 B1 同形状的 fake（真实 CreateIntakeCommand / CreateIntakeResult
  DTO）；media / product_types 为注入 Protocol。
- 创建 multipart 与读取上限、确定性 session_id/run_id 派生（actor 可为
  ``alice@example.com``）、请求严格形状、投影脱敏（manifest / raw_text /
  credential / 路径 / bytes 不泄漏；字段名 ``version``）。
- review：浏览器只提交用户可理解字段——switch_product_type 只收
  product_type_key（adapter_version 由注入选项内部解析）、create_style 只收
  name_es、create_variant 只收现有 style_id+review_name、split_variant 只收现有
  variant_id+new_review_name（+可选媒体列表）；新建内部 ID 由 actor+key 派生；
  提交内部字段一律 400。
- AI start 顺序纪律：投影依赖在 start 前准备（失败 → start 零调用）；start 成功
  后 schedule 恰一次；AI_RUNNING 已持久化。Viewer 写全部被 Application
  Capability 拒绝（零 IO）。媒体 GET 先过 READ/Session 门禁（缺失 Session 不
  探测媒体）；MediaContent 拒绝空 bytes。
- 错误卫生：只回 {data}/{error}，不回显输入值、路径、repr 或 secret。

只使用 TestClient（ASGI 进程内）+ 内存 repo/fake；不访问网络、不读取/写入正式
运行态。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    create_app,
)
from commerce_ops.web.api import IntakeApiServices, create_intake_router
from commerce_ops.web.api.intake import (
    MAX_UPLOAD_BYTES_PER_FILE,
    MAX_UPLOAD_FILES,
    MAX_UPLOAD_TOTAL_BYTES,
    MediaAsset,
    MediaContent,
    ProductTypeOption,
    derive_intake_token,
)

from commerce_ops.application.ai.contracts import (
    AiCapability,
    AiRunRequest,
    ProfileSnapshot,
    ProviderKind,
)
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
    Role,
    utc_now,
)
from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake import apply as apply_mod
from commerce_ops.application.intake.compile import (
    IntakeIdentityPlan,
    MediaFact,
    StyleIdentity,
    VariantIdentity,
)
from commerce_ops.application.intake.contracts import (
    AiRunAudit,
    AiRunAuditStatus,
    Confidence,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    ProposalDimension,
    ProposalDraft,
)
from commerce_ops.application.intake.workflow_ai import (
    IntakeAiWorkflowService,
    map_ai_proposal,
)
from commerce_ops.application.intake.workflow_generation import (
    CompleteGenerationService,
    IntakeAiInput,
    IntakeGenerationConfig,
    StartGenerationCommand,
    StartGenerationService,
    StartedGenerationJob,
)
from commerce_ops.application.intake.workflow_query import IntakeQueryService
from commerce_ops.application.intake.workflow_review import (
    IntakeReviewService,
    ReviewAction,
    ReviewCommand,
)
from commerce_ops.application.intake.workflow_submission import (
    IntakeSubmissionCommand,
    IntakeSubmissionService,
    PreparedSubmission,
)
from commerce_ops.application.intake.workflow_upload import (
    AcceptedUpload,
    AppendMediaResult,
    CreateIntakeCommand,
    CreateIntakeResult,
    DuplicateUpload,
    RejectedUpload,
    UploadIssueCode,
    UploadWarning,
)
from commerce_ops.application.intake.workflow_validation import (
    IntakeProposalValidationPort,
    IntakeValidationService,
    ValidationFindings,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 6, 8, 5, 0, tzinfo=UTC)
T2 = datetime(2026, 9, 6, 8, 6, 0, tzinfo=UTC)

SID = "sess-0001"
SID_2 = "sess-0002"
RUN = "run-0001"
PT_KEY = "calzas_deportivas"
PT_KEY_2 = "lamina_decorativa"
ADAPTER = "v1"
ADAPTER_2 = "v2"
MODEL = "gpt-4o"

SECRET = "s3-04d1-intake-api-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "alice@example.com": Role.EDITOR,
}

# 脱敏测试标记（任何公开响应 / 错误都不得出现）。
MARKER_MANIFEST = "manifest-internal-staging-path/x.jpg"
MARKER_RAW = "model-raw-text-marker-9f31"
MARKER_CREDENTIAL = "credential_ref-leak-check"
MARKER_INTERNAL_URL = "https://internal-model.example/v1"


# ---------------------------------------------------------------------------
# 冻结常量
# ---------------------------------------------------------------------------


def test_frozen_limit_constants() -> None:
    assert MAX_UPLOAD_FILES == 40
    assert MAX_UPLOAD_BYTES_PER_FILE == 20 * 1024 * 1024
    assert MAX_UPLOAD_TOTAL_BYTES == 300 * 1024 * 1024


# ---------------------------------------------------------------------------
# 确定性派生
# ---------------------------------------------------------------------------


def test_derive_token_deterministic_one_way_and_scoped() -> None:
    first = derive_intake_token("session", actor="bob", idempotency_key="req-0001")
    again = derive_intake_token("session", actor="bob", idempotency_key="req-0001")
    other_key = derive_intake_token("session", actor="bob", idempotency_key="req-0002")
    other_actor = derive_intake_token("session", actor="alice", idempotency_key="req-0001")
    other_kind = derive_intake_token("ai-run", actor="bob", idempotency_key="req-0001")
    assert first == again
    assert first != other_key
    assert first != other_actor
    assert first != other_kind
    assert re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$", first)
    assert first.startswith("session-")
    assert other_kind.startswith("ai-run-")
    assert "req-0001" not in first  # 不回显原始 key


def test_derive_token_accepts_email_actor() -> None:
    """SecurityGate actor 可为 email/@/+；派生只要求已验证非空 str。"""
    token = derive_intake_token("session", actor="alice@example.com", idempotency_key="req-9")
    assert token.startswith("session-")
    assert derive_intake_token("session", actor="alice@example.com", idempotency_key="req-9") == token
    # 与另一 actor / key 域隔离
    assert derive_intake_token("session", actor="alice@example.com", idempotency_key="req-8") != token
    assert derive_intake_token("ai-run", actor="alice@example.com", idempotency_key="req-9") != token


def test_derive_token_rejects_missing_or_invalid_inputs() -> None:
    from commerce_ops.application.contracts import InvalidArgumentError as AppInvalid

    with pytest.raises(AppInvalid):
        derive_intake_token("session", actor="bob", idempotency_key=None)
    with pytest.raises(AppInvalid):
        derive_intake_token("session", actor="", idempotency_key="k1")
    with pytest.raises(AppInvalid):
        derive_intake_token("session", actor=None, idempotency_key="k1")  # type: ignore[arg-type]
    with pytest.raises(AppInvalid):
        derive_intake_token("session", actor="bob", idempotency_key="bad key!")


# ---------------------------------------------------------------------------
# fixture：manifest / profile 摘要 / Session
# ---------------------------------------------------------------------------


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _manifest_bytes() -> bytes:
    """含内部 staging 路径 / sha 的 canonical manifest（投影不得回显）。"""
    doc = {
        "manifest_kind": "intake",
        "schema_version": 1,
        "media": [
            {
                "index": 0,
                "media_id": "m-0001",
                "original_path": "Zapatilla roja.jpg",
                "staging_relative_path": MARKER_MANIFEST,
                "detected_mime": "image/jpeg",
                "width": 1200,
                "height": 1600,
                "raw_sha256": "a" * 64,
                "normalized_sha256": "b" * 64,
            }
        ],
        "exact_duplicates": [],
        "near_duplicates": [],
    }
    return _canon(doc).encode("utf-8")


def _profile_summary() -> str:
    doc: dict[str, object] = {
        "profile_key": "intake_classify",
        "task_type": "classify",
        "provider_kind": "openai_compatible",
        "base_url": MARKER_INTERNAL_URL,
        "model": MODEL,
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": ["text", "vision"],
    }
    return _canon(doc)


def _profile(*, vision: bool = True) -> ProfileSnapshot:
    caps = [AiCapability.TEXT]
    if vision:
        caps.append(AiCapability.VISION)
    return ProfileSnapshot(
        profile_key="intake_classify",
        task_type="classify",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url=MARKER_INTERNAL_URL,
        model=MODEL,
        prompt_version="v1",
        schema_version="v1",
        capabilities=tuple(caps),
    )


def _draft_session(*, session_id: str = SID, text: str | None = "Zapatilla deportiva roja.") -> IntakeSession:
    return review_mod.create_intake_session(
        session_id=session_id,
        created_by="bob",
        input_manifest_json=_manifest_bytes(),
        input_text=text,
        at=None,  # 解析为当前 UTC（真实服务 mutation 的时钟基准）
    )


def _ai_proposal_data() -> dict[str, object]:
    return {
        "name_es": "Calza deportiva",
        "product_key_candidate": "calza-deportiva",
        "product_fields": [
            {
                "field_key": "brand",
                "value": {"code": "nike", "label_es": "Nike"},
                "label_zh": "品牌",
                "explanation_zh": "来源主图品牌标志。",
                "confidence": "medium",
                "evidence": [],
                "warning_codes": [],
            }
        ],
        "styles": [
            {
                "style_id": "st-1",
                "name_es": "Calza",
                "fields": [],
                "variants": [
                    {
                        "variant_id": "va-1",
                        "review_name": "Negro / S",
                        "color": {"code": "black", "label_es": "Negro"},
                        "size": {"code": "s", "label_es": "S"},
                        "fields": [
                            {
                                "field_key": "material",
                                "value": {"es": "cuero"},
                                "label_zh": "材质",
                                "explanation_zh": "来自面料描述。",
                                "confidence": "high",
                                "evidence": [
                                    {
                                        "evidence_type": "image",
                                        "source_id": "sha_" + "a" * 60,
                                        "summary_zh": "主图可见该信息。",
                                    }
                                ],
                                "warning_codes": [],
                            }
                        ],
                        "hero_media_ids": ["m-0001"],
                        "detail_media_ids": [],
                    }
                ],
            }
        ],
        "unused_media_ids": [],
    }


def _mapped_proposal(
    *,
    ai_run_id: str = RUN,
    errors: tuple[str, ...] = (),
    warnings: tuple[str, ...] = (),
) -> ProposalDraft:
    mapped = map_ai_proposal(
        _ai_proposal_data(),
        ai_run_id=ai_run_id,
        product_type_key=PT_KEY,
        adapter_version=ADAPTER,
        generated_at=None,
    )
    return ProposalDraft(
        ai_run_id=mapped.ai_run_id,
        product_type_key=mapped.product_type_key,
        adapter_version=mapped.adapter_version,
        product_key_candidate=mapped.product_key_candidate,
        name_es=mapped.name_es,
        initial_hero_version_name=mapped.initial_hero_version_name,
        product_fields=mapped.product_fields,
        styles=mapped.styles,
        unused_media_ids=mapped.unused_media_ids,
        warnings=warnings,
        errors=errors,
        generated_at=mapped.generated_at,
    )


def _success_audit(run_id: str = RUN, *, raw: str | None = None) -> AiRunAudit:
    now = utc_now()
    return AiRunAudit(
        run_id=run_id,
        profile_summary=_profile_summary(),
        status=AiRunAuditStatus.SUCCESS,
        started_at=now - timedelta(minutes=1),
        finished_at=now,
        errors=(),
        warnings=(),
        raw_text=raw,
    )


def _review_session(
    *,
    session_id: str = SID,
    version: int = 2,
    errors: tuple[str, ...] = (),
    warnings: tuple[str, ...] = (),
    ai_audit: AiRunAudit | None = None,
    proposal: ProposalDraft | None = None,
) -> IntakeSession:
    resolved = proposal if proposal is not None else _mapped_proposal(errors=errors, warnings=warnings, ai_run_id=RUN)
    audit = ai_audit if ai_audit is not None else _success_audit(raw=MARKER_RAW)
    now = utc_now()
    return IntakeSession(
        session_id=session_id,
        created_by="bob",
        input_manifest_json=_manifest_bytes(),
        status=IntakeSessionStatus.REVIEW,
        version=version,
        proposal=resolved,
        ai_run_audit=audit,
        proposal_ai_run_audit=_success_audit(),
        input_text="Zapatilla deportiva roja.",
        created_at=now - timedelta(minutes=2),
        updated_at=now,
    )


def _dimension_audit_proposal() -> ProposalDraft:
    """va-1 的 color 已被人工改为 azul：保留 AI 原建议 + 置信度 + 依据 + 警告。

    构造时 color ``current != original_ai_value`` 且 ``manually_edited=True``
    （满足 ProposalDimension 结构不变量），供公开投影审计字段断言。
    """
    base = _mapped_proposal()
    style = base.styles[0]
    variant = style.variants[0]
    new_variant = DraftVariant(
        variant_id=variant.variant_id,
        review_name=variant.review_name,
        color_dimension=ProposalDimension(
            current=ControlledValue(code="azul", label_es="Azul"),
            original_ai_value=ControlledValue(code="black", label_es="Negro"),
            confidence=Confidence.LOW,
            evidence=(EvidenceItem("image", "src_dim_1", "主图可见该颜色。"),),
            warning_codes=("w_dim_low_confidence",),
            manually_edited=True,
        ),
        size_dimension=variant.size_dimension,
        fields=variant.fields,
        hero_media_ids=variant.hero_media_ids,
        detail_media_ids=variant.detail_media_ids,
    )
    new_style = DraftStyle(
        style_id=style.style_id,
        name_es=style.name_es,
        fields=style.fields,
        variants=tuple(new_variant if v.variant_id == variant.variant_id else v for v in style.variants),
    )
    return ProposalDraft(
        ai_run_id=base.ai_run_id,
        product_type_key=base.product_type_key,
        adapter_version=base.adapter_version,
        product_key_candidate=base.product_key_candidate,
        name_es=base.name_es,
        initial_hero_version_name=base.initial_hero_version_name,
        product_fields=base.product_fields,
        styles=tuple(new_style if s.style_id == style.style_id else s for s in base.styles),
        unused_media_ids=base.unused_media_ids,
        warnings=base.warnings,
        errors=base.errors,
        generated_at=base.generated_at,
    )


# ---------------------------------------------------------------------------
# 内存 Repository（真实 IntakeSessionRepository 语义：create/CAS save/get）
# ---------------------------------------------------------------------------


class MemRepo:
    """内存 IntakeSessionRepository（B3/B4/B5/B6 真实服务共用）。"""

    def __init__(self) -> None:
        self._store: dict[str, IntakeSession] = {}
        self.gets = 0
        self.saves = 0
        self.creates = 0

    def create(self, session: IntakeSession) -> None:
        if session.session_id in self._store:
            raise ConflictError(
                "duplicate session",
                details={"field": "session_id", "reason": "duplicate_session"},
            )
        self.creates += 1
        self._store[session.session_id] = session

    def get(self, session_id: str) -> IntakeSession | None:
        self.gets += 1
        return self._store.get(session_id)

    def save(self, session: IntakeSession, expected_version: int) -> None:
        stored = self._store.get(session.session_id)
        if stored is None:
            raise NotFoundError("missing session", details={"reason": "session_not_found"})
        if stored.version != expected_version or session.version != expected_version + 1:
            raise ConflictError("version mismatch", details={"reason": "version_mismatch"})
        self.saves += 1
        self._store[session.session_id] = session

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        return None


# ---------------------------------------------------------------------------
# fake 注入面（media / product types / create / AI 输入·配置·Provider）
# ---------------------------------------------------------------------------


class FakeMedia:
    def __init__(self) -> None:
        self.assets: dict[str, tuple[MediaAsset, ...]] = {}
        self.list_calls: list[str] = []
        self.read_calls: list[tuple[str, str]] = []
        self.list_failure: Exception | None = None

    def register(self, session_id: str, assets: tuple[MediaAsset, ...]) -> None:
        self.assets[session_id] = assets

    def list_assets(self, *, session_id: str) -> tuple[MediaAsset, ...]:
        self.list_calls.append(session_id)
        if self.list_failure is not None:
            raise self.list_failure
        return self.assets.get(session_id, ())

    def read(self, *, session_id: str, media_id: str) -> MediaContent | None:
        self.read_calls.append((session_id, media_id))
        for asset in self.assets.get(session_id, ()):
            if asset.media_id == media_id:
                return MediaContent(
                    content=b"\xff\xd8fake-jpeg-" + media_id.encode("ascii"),
                    mime_type="image/jpeg",
                )
        return None


class FakeMediaUpload:
    """追加详情图端点的最小注入替身（只验证 multipart 映射与投影）。"""

    def __init__(self, session: IntakeSession) -> None:
        self.session = session
        self.calls: list[Any] = []

    def upload(self, command: Any) -> AppendMediaResult:
        self.calls.append(command)
        return AppendMediaResult(
            session=self.session,
            accepted=(),
            duplicates=(),
            rejected=(),
            warnings=(),
        )


class FakeProductTypes:
    def __init__(self) -> None:
        self.calls = 0

    def list_product_types(self) -> tuple[ProductTypeOption, ...]:
        self.calls += 1
        return (
            ProductTypeOption(product_type_key=PT_KEY, label_es="Calzas deportivas", adapter_version=ADAPTER),
            ProductTypeOption(product_type_key=PT_KEY_2, label_es="Lámina decorativa", adapter_version=ADAPTER_2),
        )


class FakeCreate:
    """与 B1 同形状的创建 fake：真实 DTO + capability/重复门禁 + 持久化 DRAFT。"""

    def __init__(
        self,
        repo: MemRepo,
        *,
        result_factory: Callable[[CreateIntakeCommand], CreateIntakeResult] | None = None,
    ) -> None:
        self.repo = repo
        self.calls: list[CreateIntakeCommand] = []
        self.result_factory = result_factory or self._default_result

    def _default_result(self, command: CreateIntakeCommand) -> CreateIntakeResult:
        accepted: list[AcceptedUpload] = []
        for index, upload in enumerate(command.uploads, start=1):
            accepted.append(
                AcceptedUpload(
                    file_ref=upload.file_ref,
                    fact=MediaFact(
                        media_id=f"m-{index:04d}",
                        sha256=hashlib.sha256(upload.content).hexdigest(),
                        filename=upload.client_filename,
                        image_format="jpeg",
                        width=800,
                        height=1200,
                    ),
                )
            )
        return CreateIntakeResult(
            session_id=command.session_id,
            accepted=tuple(accepted),
            duplicates=(),
            rejected=(),
            warnings=(),
        )

    def create(self, command: CreateIntakeCommand) -> CreateIntakeResult:
        if not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        if self.repo.get(command.session_id) is not None:
            raise ConflictError(
                "an intake session with this id already exists; not overwriting it",
                details={"field": "session_id", "reason": "duplicate_session"},
            )
        self.calls.append(command)
        result = self.result_factory(command)
        self.repo.create(_draft_session(session_id=command.session_id, text=command.natural_language))
        return result


class _DuckAiService:
    """B2 的 ai_service 消费面（run）；本测试不触发完整 Provider 管线。"""

    def run(self, request: AiRunRequest, *, timeout_seconds: float) -> Any:
        raise AssertionError("the api tests never execute the ai provider pipeline")


class _FakeAiInputPort:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def load(self, *, session_id: str) -> IntakeAiInput:
        self.calls.append(session_id)
        return IntakeAiInput(context={"input_text": "Zapatilla deportiva roja."}, media=())


class _FakeConfigResolver:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    def resolve(self, *, product_type_key: str, has_media: bool) -> IntakeGenerationConfig:
        self.calls.append((product_type_key, has_media))
        return IntakeGenerationConfig(
            profile=_profile(vision=False),
            prompt="Genera una propuesta de producto.",
            adapter_version=ADAPTER,
            timeout_seconds=30.0,
        )


class _ReviewRecorder:
    """包装真实 IntakeReviewService：成功后记录 command（不改变语义）。"""

    def __init__(self, delegate: IntakeReviewService) -> None:
        self.delegate = delegate
        self.calls: list[ReviewCommand] = []

    def execute(self, command: ReviewCommand) -> IntakeSession:
        updated = self.delegate.execute(command)
        self.calls.append(command)
        return updated


class _FakeProposalValidator:
    def __init__(self) -> None:
        self.calls: list[IntakeSession] = []
        self.findings = ValidationFindings(errors=("missing_sku_reference",), warnings=("low_confidence",))

    def validate(self, session: IntakeSession) -> ValidationFindings:
        self.calls.append(session)
        return self.findings


class _FakePreparation:
    def __init__(self, prepared: PreparedSubmission | None = None) -> None:
        self.prepared = prepared if prepared is not None else _prepared_submission()
        self.calls: list[tuple[IntakeSession, str]] = []

    def prepare(self, *, session: IntakeSession, idempotency_key: str) -> PreparedSubmission:
        self.calls.append((session, idempotency_key))
        return self.prepared


class _FakeApply:
    def __init__(self, result: Any = None) -> None:
        self.result = result if result is not None else _apply_result()
        self.calls: list[Any] = []

    def execute(self, command: Any) -> Any:
        self.calls.append(command)
        return self.result


def _identity_plan() -> IntakeIdentityPlan:
    return IntakeIdentityPlan(
        product_id="p-9001",
        revision_id="rev-9001",
        hero_version_id="hero-9001",
        styles=(StyleIdentity("st_1", "s-9001", "DEFAULT"),),
        variants=(VariantIdentity("va_1", "v-9001", "rojo-m", color_code="ROJ", size_code="M"),),
    )


def _media_fact(media_id: str = "h_0001", *, content: bytes = b"hero-bytes") -> MediaFact:
    return MediaFact(
        media_id=media_id,
        sha256=hashlib.sha256(content).hexdigest(),
        filename=f"{media_id}.jpg",
        image_format="jpeg",
        width=1200,
        height=1600,
    )


def _prepared_submission() -> PreparedSubmission:
    return PreparedSubmission(
        mutation_id="mutation-9001",
        identity_plan=_identity_plan(),
        media_facts=(_media_fact(),),
    )


def _apply_result() -> apply_mod.IntakeApplyResult:
    return apply_mod.IntakeApplyResult(
        session_id=SID,
        status=apply_mod.IntakeApplyResultStatus.APPLIED,
        product_key="calza-deportiva",
        revision_id="rev-9001",
        hero_version_id="hero-9001",
        mutation_id="mutation-9001",
        cleanup_warning=False,
    )


class Services:
    """把真实 B3–B6 Application 服务装配进 IntakeApiServices。"""

    def __init__(self) -> None:
        self.repo = MemRepo()
        self.query = IntakeQueryService(sessions=self.repo)
        self.create = FakeCreate(self.repo)
        self.ai_workflow = IntakeAiWorkflowService(
            sessions=self.repo,
            ai_service=_DuckAiService(),
        )
        self.input_port = _FakeAiInputPort()
        self.config_resolver = _FakeConfigResolver()
        self.generation_start = StartGenerationService(
            sessions=self.repo,
            input=self.input_port,
            config=self.config_resolver,
            workflow=self.ai_workflow,
        )
        self.generation_complete = CompleteGenerationService(workflow=self.ai_workflow)
        self.review = _ReviewRecorder(IntakeReviewService(sessions=self.repo))
        self.validator = _FakeProposalValidator()
        self.validation = IntakeValidationService(sessions=self.repo, validator=self.validator)
        self.preparation = _FakePreparation()
        self.apply = _FakeApply()
        self.submission = IntakeSubmissionService(
            sessions=self.repo,
            preparation=self.preparation,
            apply=self.apply,
        )
        self.media = FakeMedia()
        self.media_upload: FakeMediaUpload | None = None
        self.product_types = FakeProductTypes()


class RecordingScheduler:
    """记录 schedule 调用（可同步转发到 complete 以观察「恰一次」）。"""

    def __init__(self, *, complete: Any = None, run_sync: bool = False) -> None:
        self.complete = complete
        self.run_sync = run_sync
        self.calls: list[tuple[StartedGenerationJob, ExecutionContext]] = []

    def schedule(self, *, job: StartedGenerationJob, context: ExecutionContext) -> None:
        self.calls.append((job, context))
        if self.run_sync and self.complete is not None:
            self.complete.complete(job=job, context=context)


def _session_assets() -> tuple[MediaAsset, ...]:
    return (
        MediaAsset(
            media_id="m-0001",
            filename="Zapatilla roja.jpg",
            mime_type="image/jpeg",
            width=1200,
            height=1600,
        ),
    )


# ---------------------------------------------------------------------------
# Web 壳与请求辅助
# ---------------------------------------------------------------------------


def _build(services: Services | None = None, *, scheduler: RecordingScheduler | None = None) -> Any:
    services = services or Services()
    bundle = IntakeApiServices(
        query=services.query,
        create=services.create,
        generation_start=services.generation_start,
        generation_complete=services.generation_complete,
        review=services.review,
        validation=services.validation,
        submission=services.submission,
        media=services.media,
        media_upload=services.media_upload,
        product_types=services.product_types,
    )
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_intake_router(bundle, ai_scheduler=scheduler))
    return app


def _client(app: Any, user: str, *, raise_server_exceptions: bool = True) -> Any:
    return TestClient(
        app,
        headers={X_AUTHENTICATED_USER: user},
        raise_server_exceptions=raise_server_exceptions,
    )


def _csrf(app: Any, actor: str) -> str:
    token = app.state.csrf.issue(actor=actor, host="testserver")
    assert token is not None
    return token


def _write_headers(app: Any, actor: str, *, idem: str = "req-0001") -> dict[str, str]:
    return {
        X_CSRF_TOKEN: _csrf(app, actor),
        X_IDEMPOTENCY_KEY: idem,
        "Origin": "http://testserver",
    }


def _error(client: Any, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code < 500
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    return err


def _post_json(client: Any, path: str, payload: dict[str, Any], headers: dict[str, str]) -> Any:
    return client.post(path, json=payload, headers=headers)


# ---------------------------------------------------------------------------
# GET Session 投影（字段名 version；脱敏）
# ---------------------------------------------------------------------------


def test_viewer_get_draft_session_projection_without_leaks() -> None:
    services = Services()
    services.repo.create(_draft_session())
    services.media.register(SID, _session_assets())
    app = _build(services)
    with _client(app, "alice") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert set(data) == {
            "session_id",
            "status",
            "version",
            "created_at",
            "updated_at",
            "natural_language",
            "proposal_source",
            "ai",
            "proposal",
            "media",
            "diagnostics",
            "product_types",
            "category_catalog",
            "capabilities",
        }
        assert data["session_id"] == SID
        assert data["status"] == "draft"
        assert data["version"] == 0
        assert "expected_version" not in data
        assert data["natural_language"] == "Zapatilla deportiva roja."
        assert data["ai"]["status"] == "idle"
        assert data["proposal"] is None
        assert data["diagnostics"] == {
            "errors": [], "warnings": [], "structure_issues": []
        }
        assert data["product_types"] == [
            {"product_type_key": PT_KEY, "label_es": "Calzas deportivas"},
            {"product_type_key": PT_KEY_2, "label_es": "Lámina decorativa"},
        ]
        assert len(data["category_catalog"]) == 17
        assert data["category_catalog"][0] == {
            "key": "alfombras",
            "label_es": "ALFOMBRA LIMPIA PIE",
            "label_zh": "地垫",
            "adapter_available": False,
        }
        assert "adapter_version" not in str(data["product_types"])
        assert data["capabilities"] == ["channel.sync", "read"]
        asset = data["media"]["assets"][0]
        assert asset["media_id"] == "m-0001"
        assert asset["mime_type"] == "image/jpeg"
        assert asset["width"] == 1200 and asset["height"] == 1600
        assert asset["thumbnail_url"] == f"/api/v1/intake/sessions/{SID}/media/m-0001"
        for marker in (MARKER_MANIFEST, MARKER_RAW, MARKER_CREDENTIAL, MARKER_INTERNAL_URL, "raw_sha256"):
            assert marker not in resp.text


def test_draft_projection_does_not_call_field_diagnosis_without_proposal() -> None:
    services = Services()
    services.repo.create(_draft_session())
    services.media.register(SID, _session_assets())

    def fail_diagnosis(session: IntakeSession) -> dict[str, Any]:
        raise AssertionError("draft diagnosis must not be called")

    services.review.diagnose_fields = fail_diagnosis
    with _client(_build(services), "bob") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")

    assert resp.status_code == 200
    assert "field_repair" not in resp.json()["data"]


def test_review_projection_is_complete_and_sanitized() -> None:
    services = Services()
    services.repo.create(_review_session(errors=("missing_hero_media",), warnings=("low_confidence",)))
    services.media.register(SID, _session_assets())
    app = _build(services)
    with _client(app, "alice") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["status"] == "review"
        assert data["version"] == 2
        ai = data["ai"]
        assert ai["status"] == "success"
        assert ai["run_id"] == RUN
        assert ai["model"] == MODEL
        assert ai["errors"] == [] and ai["warnings"] == []
        proposal = data["proposal"]
        assert proposal is not None
        assert proposal["product_type_key"] == PT_KEY
        # AI 新类目候选公开面（可选；无候选为 null，绝不是渠道 category ID）
        assert proposal["product_type_candidate"] is None
        assert proposal["product_type_candidate_label_es"] is None
        assert proposal["name_es"] == "Calza deportiva"
        field = proposal["product_fields"][0]
        assert field["field_key"] == "brand"
        assert json.loads(field["value_json"]) == {"code": "nike", "label_es": "Nike"}
        variant = proposal["styles"][0]["variants"][0]
        assert variant["variant_id"] == "va-1"
        assert variant["hero_media_ids"] == ["m-0001"]
        # color/size 公开投影：current/original_ai_value/confidence/evidence/
        # warning_codes/manually_edited（AI 映射稿未人工编辑，无置信度/依据/警告）。
        assert variant["color"] == {
            "current": {"code": "black", "label_es": "Negro"},
            "original_ai_value": {"code": "black", "label_es": "Negro"},
            "confidence": None,
            "evidence": [],
            "warning_codes": [],
            "manually_edited": False,
        }
        assert variant["size"] == {
            "current": {"code": "s", "label_es": "S"},
            "original_ai_value": {"code": "s", "label_es": "S"},
            "confidence": None,
            "evidence": [],
            "warning_codes": [],
            "manually_edited": False,
        }
        assert data["diagnostics"] == {
            "errors": ["variant_missing_detail_media", "missing_hero_media"],
            "warnings": ["low_confidence"],
            "structure_issues": [{
                "code": "variant_missing_detail_media",
                "style_id": "st-1",
                "variant_id": "va-1",
            }],
        }
        for marker in (MARKER_MANIFEST, MARKER_RAW, MARKER_CREDENTIAL, MARKER_INTERNAL_URL, "staging_relative_path"):
            assert marker not in resp.text


def test_get_projection_includes_optional_sku_preflight_diagnostics() -> None:
    services = Services()
    services.repo.create(_review_session())
    services.media.register(SID, _session_assets())
    services.validator.preflight_proposal_sku = lambda proposal: SimpleNamespace(
        code="sku_preflight_duplicate",
        collisions=(SimpleNamespace(variant_ids=("va-1", "va-2")),),
    )

    with _client(_build(services), "bob") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")

    assert resp.status_code == 200
    diagnostics = resp.json()["data"]["diagnostics"]
    assert "sku_preflight_duplicate" in diagnostics["errors"]
    assert diagnostics["sku_preflight"] == [{
        "code": "sku_preflight_duplicate",
        "variant_ids": ["va-1", "va-2"],
    }]


def test_get_projection_drops_stale_sku_preflight_code_without_collision() -> None:
    services = Services()
    services.repo.create(_review_session(errors=("sku_preflight_duplicate",)))
    services.media.register(SID, _session_assets())

    with _client(_build(services), "bob") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")

    assert resp.status_code == 200
    diagnostics = resp.json()["data"]["diagnostics"]
    assert "sku_preflight_duplicate" not in diagnostics["errors"]
    assert "sku_preflight" not in diagnostics


def test_get_projection_includes_field_repair_diagnostics() -> None:
    services = Services()
    services.repo.create(_review_session())
    services.media.register(SID, _session_assets())
    expected = {
        "issues": [{
            "source_scope": "variant",
            "source_style_id": "st-1",
            "source_variant_id": "va-1",
            "field_key": "material",
            "code": "field_wrong_scope",
            "message_zh": "字段应归入款式",
            "original_field": {"field_key": "material", "value_json": '{"text":"棉"}'},
        }],
        "targets": [{
            "source_scope": "variant",
            "source_style_id": "st-1",
            "source_variant_id": "va-1",
            "source_field_key": "material",
            "target_scope": "style",
            "target_style_id": "st-1",
            "target_variant_id": None,
            "target_field_key": "material",
        }],
        "history": {"entries": [{"action": "map", "source_field_key": "material", "original_field": {"value_json": '{"text":"棉"}'}}]},
        "auto_change_count": 1,
        "upgrade_available": True,
    }
    services.review.diagnose_fields = lambda session: expected

    with _client(_build(services), "bob") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")

    assert resp.status_code == 200
    assert resp.json()["data"]["field_repair"] == expected


def test_field_repair_diagnostic_failure_is_not_reported_as_empty() -> None:
    services = Services()
    services.repo.create(_review_session())
    services.media.register(SID, _session_assets())

    def fail_diagnosis(session: IntakeSession) -> dict[str, Any]:
        raise RuntimeError("diagnostic backend unavailable")

    services.review.diagnose_fields = fail_diagnosis
    with pytest.raises(RuntimeError, match="diagnostic backend unavailable"):
        with _client(_build(services), "bob") as client:
            client.get(f"/api/v1/intake/sessions/{SID}")


def test_review_projection_reports_current_structure_and_drops_stale_structure_codes() -> None:
    """GET projection derives current media structure without persisting validation."""
    services = Services()
    services.repo.create(
        _review_session(
            errors=(
                "variant_missing_hero_media",
                "variant_missing_detail_media",
                "missing_sku_reference",
            )
        )
    )
    services.media.register(SID, _session_assets())
    app = _build(services)

    with _client(app, "bob") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")

    assert resp.status_code == 200
    diagnostics = resp.json()["data"]["diagnostics"]
    assert diagnostics["errors"] == ["variant_missing_detail_media", "missing_sku_reference"]
    assert diagnostics["warnings"] == []
    assert diagnostics["structure_issues"] == [
        {
            "code": "variant_missing_detail_media",
            "style_id": "st-1",
            "variant_id": "va-1",
        }
    ]

    # 模拟用户在结构页补图：旧 Proposal errors 仍携带结构码，但公开投影必须
    # 以当前结构为准并只保留其它未解决问题。
    stored = services.repo.get(SID)
    assert stored is not None
    fixed = review_mod.assign_media(
        stored, media_id="m-0001", variant_id="va-1", role="detail"
    )
    services.repo.save(fixed, expected_version=stored.version)
    with _client(app, "bob") as client:
        refreshed = client.get(f"/api/v1/intake/sessions/{SID}")
    assert refreshed.status_code == 200
    refreshed_diagnostics = refreshed.json()["data"]["diagnostics"]
    assert refreshed_diagnostics["errors"] == ["missing_sku_reference"]
    assert refreshed_diagnostics["structure_issues"] == []


def test_type_assessment_survives_public_review_projection() -> None:
    from dataclasses import replace
    proposal = replace(
        _mapped_proposal(), product_type_key="alfombras",
        product_type_candidate="alfombra", product_type_confidence="high",
        product_type_reason="图片显示地垫", product_type_match_status="matched",
    )
    services = Services()
    services.repo.create(_review_session(proposal=proposal))
    services.media.register(SID, _session_assets())
    with _client(_build(services), "alice") as client:
        for _ in range(2):
            response = client.get(f"/api/v1/intake/sessions/{SID}")
            assert response.status_code == 200
            result = response.json()["data"]["proposal"]
            assert result["product_type_key"] == "alfombras"
            assert result["product_type_candidate"] == "alfombra"
            assert result["product_type_confidence"] == "high"
            assert result["product_type_reason"] == "图片显示地垫"
            assert result["product_type_match_status"] == "matched"


def test_missing_session_is_404() -> None:
    app = _build(Services())
    with _client(app, "alice") as client:
        err = _error(client, "get", f"/api/v1/intake/sessions/{SID}")
        assert err["code"] == "not_found"
        assert err["details"]["reason"] == "session_not_found"


def test_malformed_session_id_is_404_and_not_echoed() -> None:
    app = _build(Services())
    with _client(app, "alice") as client:
        resp = client.get("/api/v1/intake/sessions/..%2F..%2Fetc%2Fpasswd")
        assert resp.status_code == 404
        assert "passwd" not in resp.text and "etc" not in resp.text


# ---------------------------------------------------------------------------
# 创建（multipart）
# ---------------------------------------------------------------------------


def test_create_multipart_with_files_and_description() -> None:
    services = Services()
    app = _build(services)
    idem = "create-key-77"
    files = [
        ("files", ("a.jpg", b"\xff\xd8fake-jpeg-a", "image/jpeg")),
        ("files", ("b.png", b"\x89PNGfake-png-b", "image/png")),
    ]
    with _client(app, "bob") as client:
        resp = client.post(
            "/api/v1/intake/sessions",
            data={"description": "Calza deportiva negra."},
            files=files,
            headers=_write_headers(app, "bob", idem=idem),
        )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"data"}
    data = body["data"]
    expected = derive_intake_token("session", actor="bob", idempotency_key=idem)
    assert data["session_id"] == expected
    assert data["status"] == "created"
    files_out = data["files"]
    assert [item["file_ref"] for item in files_out["accepted"]] == ["file-1", "file-2"]
    first = files_out["accepted"][0]
    assert first["media_id"] == "m-0001"
    assert first["filename"] == "a.jpg"
    assert first["format"] == "jpeg"
    assert files_out["duplicates"] == [] and files_out["rejected"] == [] and files_out["warnings"] == []
    assert idem not in resp.text
    command = services.create.calls[0]
    assert isinstance(command, CreateIntakeCommand)
    assert command.natural_language == "Calza deportiva negra."
    assert command.session_id == expected
    assert [u.file_ref for u in command.uploads] == ["file-1", "file-2"]
    # 创建后 GET 可读（fake 已持久化 DRAFT）
    with _client(app, "alice") as client:
        session = client.get(f"/api/v1/intake/sessions/{expected}")
        assert session.status_code == 200
        assert session.json()["data"]["natural_language"] == "Calza deportiva negra."


def test_create_with_email_actor_derives_session_id() -> None:
    services = Services()
    app = _build(services)
    actor = "alice@example.com"
    idem = "create-email-1"
    with _client(app, actor) as client:
        resp = client.post(
            "/api/v1/intake/sessions",
            data={"description": "solo texto"},
            files=[],
            headers=_write_headers(app, actor, idem=idem),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["session_id"] == derive_intake_token("session", actor=actor, idempotency_key=idem)
    assert services.create.calls[0].context.actor == actor
    assert idem not in resp.text


def test_create_returns_rejected_and_duplicate_outcomes() -> None:
    services = Services()

    def factory(command: CreateIntakeCommand) -> CreateIntakeResult:
        return CreateIntakeResult(
            session_id=command.session_id,
            accepted=(
                AcceptedUpload(
                    file_ref="file-2",
                    fact=MediaFact(
                        media_id="m-0001",
                        sha256="c" * 64,
                        filename="ok.jpg",
                        image_format="jpeg",
                        width=800,
                        height=1200,
                    ),
                ),
            ),
            duplicates=(DuplicateUpload(file_ref="file-1", media_id="m-0001"),),
            rejected=(
                RejectedUpload(
                    file_ref="file-3",
                    issues=(UploadIssueCode.DECODE_FAILED, UploadIssueCode.FORMAT_UNSUPPORTED),
                ),
            ),
            warnings=(UploadWarning(left_media_id="m-1", right_media_id="m-2", distance=3),),
        )

    services.create = FakeCreate(services.repo, result_factory=factory)
    app = _build(services)
    files = [
        ("files", ("dup.jpg", b"same-bytes", "image/jpeg")),
        ("files", ("ok.jpg", b"ok-bytes", "image/jpeg")),
        ("files", ("bad.gif", b"bad", "image/gif")),
    ]
    with _client(app, "bob") as client:
        resp = client.post(
            "/api/v1/intake/sessions",
            data={"description": "texto"},
            files=files,
            headers=_write_headers(app, "bob", idem="create-key-88"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["files"]["accepted"] == [
        {"file_ref": "file-2", "media_id": "m-0001", "filename": "ok.jpg", "format": "jpeg", "width": 800, "height": 1200}
    ]
    assert data["files"]["duplicates"] == [{"file_ref": "file-1", "media_id": "m-0001"}]
    assert data["files"]["rejected"] == [
        {"file_ref": "file-3", "issues": ["decode_failed", "format_unsupported"]}
    ]
    assert data["files"]["warnings"] == [{"left_media_id": "m-1", "right_media_id": "m-2", "distance": 3}]


def test_create_description_only() -> None:
    services = Services()
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            "/api/v1/intake/sessions",
            data={"description": "Solo texto, sin imagenes."},
            files=[],
            headers=_write_headers(app, "bob", idem="create-key-text"),
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["files"]["accepted"] == []
    assert services.create.calls[0].uploads == ()


def test_create_rejects_viewer_by_capability() -> None:
    services = Services()
    app = _build(services)
    with _client(app, "alice") as client:
        err = _error(
            client,
            "post",
            "/api/v1/intake/sessions",
            data={"description": "x"},
            files=[("files", ("a.jpg", b"xx", "image/jpeg"))],
            headers=_write_headers(app, "alice", idem="req-viewer-create"),
        )
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "product_write_required"
    assert services.create.calls == []


def test_create_rejects_empty_input() -> None:
    app = _build(Services())
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/api/v1/intake/sessions",
            data={},
            files=[],
            headers=_write_headers(app, "bob", idem="req-empty"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "empty_input"


def test_create_rejects_too_many_files(monkeypatch: pytest.MonkeyPatch) -> None:
    import commerce_ops.web.api.intake as api_mod

    monkeypatch.setattr(api_mod, "MAX_UPLOAD_FILES", 2)
    app = _build(Services())
    files = [("files", (f"f{i}.jpg", b"x" * 16, "image/jpeg")) for i in range(3)]
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/api/v1/intake/sessions",
            data={"description": "x"},
            files=files,
            headers=_write_headers(app, "bob", idem="req-many"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "too_many_files"


def test_create_rejects_per_file_size_breach(monkeypatch: pytest.MonkeyPatch) -> None:
    import commerce_ops.web.api.intake as api_mod

    monkeypatch.setattr(api_mod, "MAX_UPLOAD_BYTES_PER_FILE", 8)
    app = _build(Services())
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/api/v1/intake/sessions",
            data={"description": "x"},
            files=[("files", ("big.jpg", b"x" * 9, "image/jpeg"))],
            headers=_write_headers(app, "bob", idem="req-big"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "too_large"


def test_create_rejects_total_size_breach(monkeypatch: pytest.MonkeyPatch) -> None:
    import commerce_ops.web.api.intake as api_mod

    monkeypatch.setattr(api_mod, "MAX_UPLOAD_BYTES_PER_FILE", 100 * 1024)
    monkeypatch.setattr(api_mod, "MAX_UPLOAD_TOTAL_BYTES", 40)
    app = _build(Services())
    files = [
        ("files", ("a.jpg", b"y" * 30, "image/jpeg")),
        ("files", ("b.jpg", b"y" * 30, "image/jpeg")),
    ]
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            "/api/v1/intake/sessions",
            data={"description": "x"},
            files=files,
            headers=_write_headers(app, "bob", idem="req-total"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "batch_too_large"


def test_create_rejects_path_like_client_filename() -> None:
    app = _build(Services())
    with _client(app, "bob") as client:
        resp = client.post(
            "/api/v1/intake/sessions",
            data={"description": "x"},
            files=[("files", ("../../etc/passwd", b"x", "image/jpeg"))],
            headers=_write_headers(app, "bob", idem="req-path"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
        assert "passwd" not in resp.text and "etc" not in resp.text


def test_create_idempotency_reuse_maps_to_same_session() -> None:
    """同一 (actor, key) 重复创建 → 同一 session_id → 冲突拒绝（零覆盖）。"""
    services = Services()
    app = _build(services)
    headers = _write_headers(app, "bob", idem="same-key-001")
    with _client(app, "bob") as client:
        first = client.post(
            "/api/v1/intake/sessions",
            data={"description": "primero"},
            files=[],
            headers=headers,
        )
        assert first.status_code == 200
        second = client.post(
            "/api/v1/intake/sessions",
            data={"description": "segundo"},
            files=[],
            headers=headers,
        )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "conflict"
    assert len(services.create.calls) == 1
    assert services.create.calls[0].session_id == first.json()["data"]["session_id"]


# ---------------------------------------------------------------------------
# AI 生成启动 / 取消（真实 B4；投影依赖先于 start；start 后 schedule 恰一次）
# ---------------------------------------------------------------------------


def test_ai_start_returns_running_projection_and_schedules_once() -> None:
    services = Services()
    services.repo.create(_draft_session())
    services.media.register(SID, _session_assets())
    scheduler = RecordingScheduler()
    app = _build(services, scheduler=scheduler)
    idem = "ai-key-11"
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/ai-runs",
            {"expected_version": 0, "product_type_key": PT_KEY},
            _write_headers(app, "bob", idem=idem),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "ai_running"
    assert data["version"] == 1
    assert data["ai"]["status"] == "running"
    assert data["ai"]["model"] == MODEL
    run_id = data["ai"]["run_id"]
    assert run_id == derive_intake_token("ai-run", actor="bob", idempotency_key=idem)
    assert idem not in resp.text
    # AI_RUNNING 已持久化；后台调度恰一次（spy 不执行 complete）
    stored = services.repo.get(SID)
    assert stored.status is IntakeSessionStatus.AI_RUNNING
    assert stored.version == 1
    assert len(scheduler.calls) == 1
    job, ctx = scheduler.calls[0]
    assert job.running_session.session_id == SID
    assert job.running_session.ai_run_id == run_id
    assert job.request.run_id == run_id
    assert ctx.actor == "bob"
    assert ctx.idempotency_key == idem
    # 投影依赖在 start 前各准备一次
    assert services.media.list_calls == [SID]
    assert services.input_port.calls == [SID]
    assert services.config_resolver.calls == [(PT_KEY, False)]


def test_ai_start_without_product_type_uses_generic_auto_category_entrypoint() -> None:
    services = Services()
    services.repo.create(_draft_session())
    services.media.register(SID, _session_assets())
    scheduler = RecordingScheduler()
    app = _build(services, scheduler=scheduler)
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/ai-runs",
            {"expected_version": 0},
            _write_headers(app, "bob", idem="ai-auto-category"),
        )

    assert resp.status_code == 200
    assert scheduler.calls[0][0].product_type_key == "ai-unclassified"


def test_ai_start_projection_dependency_failure_never_calls_start() -> None:
    """media 投影依赖失败 → start 零调用、schedule 零调用、AI_RUNNING 未持久化。"""
    services = Services()
    services.repo.create(_draft_session())
    services.media.list_failure = RuntimeError("leak-secret-path /var/lib/intake/creds")
    scheduler = RecordingScheduler()
    app = _build(services, scheduler=scheduler)
    with _client(app, "bob", raise_server_exceptions=False) as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/ai-runs",
            {"expected_version": 0, "product_type_key": PT_KEY},
            _write_headers(app, "bob", idem="ai-dep-fail"),
        )
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "internal_error"
    for leak in ("leak-secret-path", "/var/lib/intake/creds", "RuntimeError"):
        assert leak not in resp.text
    assert services.input_port.calls == []
    assert scheduler.calls == []
    assert services.repo.get(SID).status is IntakeSessionStatus.DRAFT  # 未进入 AI_RUNNING


def test_ai_start_missing_session_is_404_and_never_schedules() -> None:
    services = Services()
    scheduler = RecordingScheduler()
    app = _build(services, scheduler=scheduler)
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/ai-runs",
            json={"expected_version": 0, "product_type_key": PT_KEY},
            headers=_write_headers(app, "bob", idem="ai-missing"),
        )
        assert err["code"] == "not_found"
        assert err["details"]["reason"] == "session_not_found"
    assert scheduler.calls == []
    assert services.input_port.calls == []


def test_ai_start_viewer_rejected_before_any_io() -> None:
    services = Services()
    services.repo.create(_draft_session())
    scheduler = RecordingScheduler()
    app = _build(services, scheduler=scheduler)
    gets_before = services.repo.gets
    with _client(app, "alice") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/ai-runs",
            json={"expected_version": 0, "product_type_key": PT_KEY},
            headers=_write_headers(app, "alice", idem="ai-viewer"),
        )
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "ai_invoke_required"
    assert scheduler.calls == []
    assert services.input_port.calls == []
    # web 层为准备投影依赖预读一次（READ 允许）；B4 capability 仍在任何输入/写 IO 前拒绝
    assert services.repo.gets == gets_before + 1


def test_ai_start_strict_shape_rejects_unknown_fields_and_types() -> None:
    services = Services()
    services.repo.create(_draft_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/ai-runs",
            json={"expected_version": 0, "product_type_key": PT_KEY, "prompt": "pwn-me"},
            headers=_write_headers(app, "bob", idem="ai-extra"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
        assert "pwn-me" not in resp.text
        for bad in ("3", True):
            resp2 = client.post(
                f"/api/v1/intake/sessions/{SID}/ai-runs",
                json={"expected_version": bad, "product_type_key": PT_KEY},
                headers=_write_headers(app, "bob", idem="ai-badtype"),
            )
            assert resp2.status_code == 400
            assert resp2.json()["error"]["code"] == "invalid_argument"


def _running_store(services: Services, *, session_id: str = SID) -> None:
    draft = _draft_session(session_id=session_id)
    services.repo.create(draft)
    running = review_mod.start_ai_run(draft, run_id=RUN, profile_summary=_profile_summary(), at=None)
    services.repo.save(running, expected_version=draft.version)


def test_ai_cancel_returns_cancelled_projection() -> None:
    services = Services()
    _running_store(services)
    services.media.register(SID, _session_assets())
    app = _build(services)
    gets_before = services.repo.gets
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/ai-runs/{RUN}/cancel",
            {"expected_version": 1},
            _write_headers(app, "bob", idem="ai-cancel-1"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "draft"
    assert data["version"] == 2
    assert data["ai"]["status"] == "cancelled"
    assert data["ai"]["run_id"] == RUN
    assert services.repo.gets == gets_before + 1  # B2 cancel 本身读取一次
    stored = services.repo.get(SID)
    assert stored.status is IntakeSessionStatus.DRAFT
    assert stored.version == 2
    assert stored.ai_run_audit is not None and stored.ai_run_audit.status is AiRunAuditStatus.CANCELLED


def test_ai_cancel_strict_shape_and_viewer_rejection() -> None:
    services = Services()
    _running_store(services)
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/ai-runs/{RUN}/cancel",
            json={"expected_version": 1, "force": True},
            headers=_write_headers(app, "bob", idem="ai-cancel-extra"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
    gets_before = services.repo.gets
    with _client(app, "alice") as client:
        err2 = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/ai-runs/{RUN}/cancel",
            json={"expected_version": 1},
            headers=_write_headers(app, "alice", idem="ai-cancel-viewer"),
        )
        assert err2["code"] == "forbidden"
        assert err2["details"]["reason"] == "capability_required"
    assert services.repo.gets == gets_before  # viewer 取消零 IO


# ---------------------------------------------------------------------------
# 审核动作（真实 B3 + 浏览器字段白名单 / 内部派生）
# ---------------------------------------------------------------------------


def test_review_edit_product_name_passthrough_exact_payload() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "edit_product_name", "params": {"name_es": "Calza nueva"}},
            _write_headers(app, "bob", idem="rev-1"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "review"
    assert data["version"] == 3
    assert data["proposal"]["name_es"] == "Calza nueva"
    command = services.review.calls[0]
    assert isinstance(command, ReviewCommand)
    assert command.session_id == SID
    assert command.expected_version == 2
    assert command.action is ReviewAction.EDIT_PRODUCT_NAME
    assert command.params == {"name_es": "Calza nueva"}
    assert command.context.actor == "bob"


def test_review_batch_detail_media_action_passes_through_application_allowlist() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        response = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "assign_detail_media_batch",
             "params": {"media_id": "m-0001", "variant_ids": ["va-1"]}},
            _write_headers(app, "bob", idem="rev-batch-detail"),
        )
    assert response.status_code == 200
    assert response.json()["data"]["proposal"]["styles"][0]["variants"][0]["detail_media_ids"] == ["m-0001"]
    command = services.review.calls[0]
    assert command.action is ReviewAction.ASSIGN_DETAIL_MEDIA_BATCH
    assert command.params == {"media_id": "m-0001", "variant_ids": ["va-1"]}


def test_review_rename_style_allows_existing_style_id_click_target() -> None:
    """非派生动作按 ReviewAction 白名单透传；现有对象 ID 作为点击目标可提交。"""
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "rename_style", "params": {"style_id": "st-1", "name_es": "Calza pro"}},
            _write_headers(app, "bob", idem="rev-rename"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["version"] == 3
    assert data["proposal"]["styles"][0]["name_es"] == "Calza pro"
    command = services.review.calls[0]
    assert command.action is ReviewAction.RENAME_STYLE
    assert command.params == {"style_id": "st-1", "name_es": "Calza pro"}


def test_review_create_style_derives_internal_style_id() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    idem = "rev-create-style"
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "create_style", "params": {"name_es": "Calza slim"}},
            _write_headers(app, "bob", idem=idem),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    expected_id = derive_intake_token("style", actor="bob", idempotency_key=idem)
    style_ids = [style["style_id"] for style in data["proposal"]["styles"]]
    assert expected_id in style_ids
    command = services.review.calls[0]
    assert command.action is ReviewAction.CREATE_STYLE
    assert command.params == {"style_id": expected_id, "name_es": "Calza slim"}


def test_review_create_style_rejects_browser_style_id() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "create_style", "params": {"name_es": "X", "style_id": "st-9"}},
            headers=_write_headers(app, "bob", idem="rev-style-id"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "unknown_param"
    assert services.review.calls == []


def test_review_create_variant_derives_internal_variant_id() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    idem = "rev-create-variant"
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "create_variant", "params": {"style_id": "st-1", "review_name": "Negro / M"}},
            _write_headers(app, "bob", idem=idem),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    expected_vid = derive_intake_token("variant", actor="bob", idempotency_key=idem)
    variant_ids = [v["variant_id"] for v in data["proposal"]["styles"][0]["variants"]]
    assert expected_vid in variant_ids
    command = services.review.calls[0]
    assert command.action is ReviewAction.CREATE_VARIANT
    assert command.params == {"style_id": "st-1", "variant_id": expected_vid, "review_name": "Negro / M"}


def test_review_create_variant_rejects_browser_variant_id() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "create_variant", "params": {"style_id": "st-1", "review_name": "M", "variant_id": "va-99"}},
            headers=_write_headers(app, "bob", idem="rev-var-id"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "unknown_param"
    assert services.review.calls == []


def test_review_split_variant_derives_internal_new_variant_id() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    idem = "rev-split"
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "split_variant", "params": {"variant_id": "va-1", "new_review_name": "Negro / XL", "move_hero_media": []}},
            _write_headers(app, "bob", idem=idem),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    expected_new = derive_intake_token("variant-split", actor="bob", idempotency_key=idem)
    command = services.review.calls[0]
    assert command.action is ReviewAction.SPLIT_VARIANT
    assert command.params == {
        "variant_id": "va-1",
        "new_variant_id": expected_new,
        "new_review_name": "Negro / XL",
        "move_hero_media": [],
    }
    variant_ids = [v["variant_id"] for v in data["proposal"]["styles"][0]["variants"]]
    assert expected_new in variant_ids


def test_review_switch_product_type_resolves_adapter_version_internally() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "switch_product_type", "params": {"product_type_key": PT_KEY_2}},
            _write_headers(app, "bob", idem="rev-switch"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "needs_regeneration"
    assert data["proposal"]["product_type_key"] == PT_KEY_2
    assert data["proposal"]["adapter_version"] == ADAPTER_2  # 内部选项解析，浏览器未提交
    command = services.review.calls[0]
    assert command.action is ReviewAction.SWITCH_PRODUCT_TYPE
    assert command.params == {"product_type_key": PT_KEY_2, "adapter_version": ADAPTER_2}


def test_review_switch_rejects_browser_adapter_version_and_unknown_type() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "switch_product_type", "params": {"product_type_key": PT_KEY_2, "adapter_version": "v9"}},
            headers=_write_headers(app, "bob", idem="rev-switch-adv"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "unknown_param"
        err2 = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "switch_product_type", "params": {"product_type_key": "no_such_type"}},
            headers=_write_headers(app, "bob", idem="rev-switch-unk"),
        )
        assert err2["code"] == "invalid_argument"
        assert err2["details"]["reason"] == "unknown_product_type"
    assert services.review.calls == []


def test_review_special_actions_reject_missing_required_params() -> None:
    """四类特殊动作缺必填键 → 稳定 400 missing_param（绝不 500 / KeyError）。"""
    cases: list[tuple[str, dict[str, Any]]] = [
        ("switch_product_type", {}),
        ("create_style", {}),
        ("create_variant", {}),
        ("create_variant", {"style_id": "st-1"}),
        ("create_variant", {"review_name": "M"}),
        ("split_variant", {}),
        ("split_variant", {"variant_id": "va-1"}),
        ("split_variant", {"new_review_name": "M"}),
    ]
    for action, params in cases:
        services = Services()
        services.repo.create(_review_session())
        app = _build(services)
        with _client(app, "bob", raise_server_exceptions=False) as client:
            resp = _post_json(
                client,
                f"/api/v1/intake/sessions/{SID}/review/actions",
                {"expected_version": 2, "action": action, "params": params},
                _write_headers(app, "bob", idem="rev-missing-" + action.replace("_", "-")),
            )
        assert resp.status_code == 400, (action, params, resp.text)
        err = resp.json()["error"]
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "missing_param", (action, params, err)
        assert services.review.calls == []
        assert "KeyError" not in resp.text and "missing_param" in resp.text


def test_review_viewer_switch_is_rejected_before_any_query_or_io() -> None:
    """Viewer switch：纯能力预检先于 Product Type query / ID 派生 / repo IO。"""
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    gets_before = services.repo.gets
    with _client(app, "alice") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "switch_product_type", "params": {"product_type_key": PT_KEY_2}},
            headers=_write_headers(app, "alice", idem="rev-switch-viewer"),
        )
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "product_write_required"
    assert services.product_types.calls == 0  # 未查询 Product Type 选项
    assert services.review.calls == []
    assert services.repo.gets == gets_before  # 零 repository IO


def test_review_rejects_unknown_action_before_service() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "drop_database", "params": {}},
            headers=_write_headers(app, "bob", idem="rev-unknown"),
        )
        assert err["code"] == "invalid_argument"
        assert err["details"]["reason"] == "unknown_action"
    assert services.review.calls == []


def test_review_strict_shape_and_viewer_rejection() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "delete_style", "params": {}, "zzz-extra-key": "zzz-extra-value"},
            headers=_write_headers(app, "bob", idem="rev-extra"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
        assert "zzz-extra-value" not in resp.text
    gets_before = services.repo.gets
    with _client(app, "alice") as client:
        err2 = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "delete_style", "params": {"style_id": "st-1"}},
            headers=_write_headers(app, "alice", idem="rev-viewer"),
        )
        assert err2["code"] == "forbidden"
        assert err2["details"]["reason"] == "product_write_required"
    assert services.review.calls == []
    assert services.repo.gets == gets_before  # viewer 审核零 IO


def test_review_session_not_found_404() -> None:
    app = _build(Services())
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 0, "action": "delete_style", "params": {"style_id": "st-1"}},
            headers=_write_headers(app, "bob", idem="rev-404"),
        )
        assert err["code"] == "not_found"


# ---------------------------------------------------------------------------
# 校验（真实 B6）
# ---------------------------------------------------------------------------


def test_validate_refreshes_diagnostics_with_real_b6() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/validate",
            {"expected_version": 2},
            _write_headers(app, "bob", idem="val-1"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "review"
    assert data["version"] == 3
    # validator（B6 Port）输出并入 diagnostics
    assert "missing_sku_reference" in data["diagnostics"]["errors"]
    assert "low_confidence" in data["diagnostics"]["warnings"]
    assert len(services.validator.calls) == 1
    stored = services.repo.get(SID)
    assert stored.version == 3
    assert "missing_sku_reference" in stored.proposal.errors  # type: ignore[union-attr]


def test_validate_strict_shape_and_viewer_rejection() -> None:
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/validate",
            json={"expected_version": 2, "errors": ["x"]},
            headers=_write_headers(app, "bob", idem="val-extra"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
    gets_before = services.repo.gets
    with _client(app, "alice") as client:
        err2 = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/validate",
            json={"expected_version": 2},
            headers=_write_headers(app, "alice", idem="val-viewer"),
        )
        assert err2["code"] == "forbidden"
        assert err2["details"]["reason"] == "product_write_required"
    assert services.validator.calls == []
    assert services.repo.gets == gets_before  # viewer 校验零 IO


# ---------------------------------------------------------------------------
# Apply（真实 B5：本层构造 IntakeSubmissionCommand 并恰一次 execute(command)）
# ---------------------------------------------------------------------------


def test_apply_uses_real_b5_submission_facade() -> None:
    services = Services()
    services.repo.create(_review_session())
    services.submission = IntakeSubmissionService(
        sessions=services.repo,
        preparation=services.preparation,
        apply=services.apply,
    )
    app = _build(services)
    idem = "apply-key-42"
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/apply",
            {"expected_version": 2, "warnings_confirmed": True},
            _write_headers(app, "bob", idem=idem),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data == {
        "session_id": SID,
        "status": "applied",
        "product_key": "calza-deportiva",
        "product_url": "/products/calza-deportiva",
        "cleanup_warning": False,
    }
    # B5 门面：prepare 恰一次（session + Header 幂等键），apply 恰一次（真实 IntakeApplyCommand）
    assert len(services.preparation.calls) == 1
    prep_session, prep_key = services.preparation.calls[0]
    assert prep_session.session_id == SID
    assert prep_session.version == 2
    assert prep_key == idem
    assert len(services.apply.calls) == 1
    apply_command = services.apply.calls[0]
    assert apply_command.session_id == SID
    assert apply_command.mutation_id == "mutation-9001"
    assert apply_command.identity_plan.product_id == "p-9001"
    assert [fact.media_id for fact in apply_command.media_facts] == ["h_0001"]
    assert apply_command.context.idempotency_key == idem
    assert idem not in resp.text


def test_apply_strict_shape_and_viewer_rejection() -> None:
    services = Services()
    services.repo.create(_review_session())
    services.submission = IntakeSubmissionService(
        sessions=services.repo,
        preparation=services.preparation,
        apply=services.apply,
    )
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/apply",
            json={"expected_version": 2, "warnings_confirmed": True, "zzz-extra-key": "zzz-extra-value"},
            headers=_write_headers(app, "bob", idem="apply-extra"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
        assert "zzz-extra-value" not in resp.text
    gets_before = services.repo.gets
    with _client(app, "alice") as client:
        err2 = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/apply",
            json={"expected_version": 2, "warnings_confirmed": True},
            headers=_write_headers(app, "alice", idem="apply-viewer"),
        )
        assert err2["code"] == "forbidden"
        assert err2["details"]["reason"] == "product_write_required"
    assert services.preparation.calls == []
    assert services.apply.calls == []
    assert services.repo.gets == gets_before  # viewer apply 零 IO


# ---------------------------------------------------------------------------
# 受控媒体（READ/Session 门禁先于读取；空 bytes 拒绝）
# ---------------------------------------------------------------------------


def test_media_append_multipart_returns_projection_and_outcomes() -> None:
    services = Services()
    session = _review_session()
    services.repo.create(session)
    services.media.register(SID, _session_assets())
    services.media_upload = FakeMediaUpload(session)
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/media",
            data={"expected_version": "2", "variant_id": "va-1", "role": "detail"},
            files=[("files", ("detail.jpg", b"fake-image", "image/jpeg"))],
            headers=_write_headers(app, "bob", idem="append-media-1"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["session_id"] == SID
    assert data["upload"] == {"accepted": [], "duplicates": [], "rejected": [], "warnings": []}
    command = services.media_upload.calls[0]
    assert command.session_id == SID
    assert command.expected_version == 2
    assert command.variant_id == "va-1"
    assert command.role == "detail"
    assert len(command.uploads) == 1


def test_media_append_without_variant_keeps_upload_unbound() -> None:
    services = Services()
    session = _review_session()
    services.repo.create(session)
    services.media.register(SID, _session_assets())
    services.media_upload = FakeMediaUpload(session)
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/media",
            data={"expected_version": "2", "role": "detail"},
            files=[("files", ("unassigned.jpg", b"fake-image", "image/jpeg"))],
            headers=_write_headers(app, "bob", idem="append-media-unassigned"),
        )
    assert resp.status_code == 200
    command = services.media_upload.calls[0]
    assert command.variant_id is None


def test_media_get_requires_existing_session_before_probe() -> None:
    services = Services()
    services.media.register(SID, _session_assets())
    app = _build(services)
    # 缺失 Session：media.read 不得被调用（query.get 先失败）
    with _client(app, "alice") as client:
        err = _error(client, "get", f"/api/v1/intake/sessions/{SID}/media/m-0001")
        assert err["code"] == "not_found"
    assert services.media.read_calls == []


def test_media_get_returns_bytes_mime_and_etag() -> None:
    services = Services()
    services.repo.create(_draft_session())
    services.media.register(SID, _session_assets())
    app = _build(services)
    expected_body = b"\xff\xd8fake-jpeg-m-0001"
    for user in ("alice", "bob"):
        with _client(app, user) as client:
            resp = client.get(f"/api/v1/intake/sessions/{SID}/media/m-0001")
        assert resp.status_code == 200
        assert resp.content == expected_body
        assert resp.headers["content-type"].startswith("image/jpeg")
        assert resp.headers["etag"] == '"' + hashlib.sha256(expected_body).hexdigest() + '"'
    assert services.media.read_calls == [(SID, "m-0001"), (SID, "m-0001")]


def test_media_missing_media_id_is_404_without_echo() -> None:
    services = Services()
    services.repo.create(_draft_session())
    app = _build(services)
    with _client(app, "alice") as client:
        err = _error(client, "get", f"/api/v1/intake/sessions/{SID}/media/nope")
        assert err["code"] == "not_found"
        assert err["details"]["reason"] == "media_not_found"
        resp = client.get(f"/api/v1/intake/sessions/{SID}/media/..%2F..%2Fx")
        assert resp.status_code == 404
        assert "x" not in resp.text


def test_media_content_rejects_empty_bytes_and_redacts() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        MediaContent(content=b"")  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "empty"
    assert "MediaContent" in repr(MediaContent(content=b"abc"))
    assert "abc" not in repr(MediaContent(content=b"abc"))


# ---------------------------------------------------------------------------
# 错误卫生 / 全局门禁
# ---------------------------------------------------------------------------


def test_write_without_csrf_or_idempotency_rejected_by_gate() -> None:
    services = Services()
    services.repo.create(_draft_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/validate",
            json={"expected_version": 0},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "forbidden"
        assert resp.json()["error"]["details"]["reason"] == "csrf_missing"
    assert services.validator.calls == []


class _ExplodingReview:
    """模拟未知 Application 服务错误（route 层不得泄漏 repr/路径）。"""

    def execute(self, command: ReviewCommand) -> IntakeSession:
        if not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        raise RuntimeError("secret-path /var/lib/creds.db")


def test_unhandled_service_error_is_sanitized() -> None:
    services = Services()
    services.review = _ExplodingReview()  # type: ignore[assignment]
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob", raise_server_exceptions=False) as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "rename_style", "params": {"style_id": "st-1", "name_es": "X"}},
            headers=_write_headers(app, "bob", idem="rev-boom"),
        )
        assert resp.status_code == 500
        body = resp.json()
        assert body["error"]["code"] == "internal_error"
        for leak in ("secret-path", "/var/lib/creds.db", "RuntimeError", "Traceback"):
            assert leak not in resp.text


def test_intake_api_surface_exported() -> None:
    from commerce_ops.web.api import IntakeApiServices, create_intake_router  # noqa: F401

    assert create_intake_router is not None
    assert IntakeApiServices is not None


# ---------------------------------------------------------------------------
# Variant color/size 维度人工编辑 API（Codex follow-up #3；透传 + 严格形状）
# ---------------------------------------------------------------------------


def test_review_edit_variant_color_passthrough_exact_payload() -> None:
    """edit_variant_color 纯透传：variant_id 为现有对象点击目标，不派生新内部 ID。"""
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "edit_variant_color",
             "params": {"variant_id": "va-1", "current": {"code": "azul", "label_es": "Azul"}}},
            _write_headers(app, "bob", idem="rev-color"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "review"
    assert data["version"] == 3
    color = data["proposal"]["styles"][0]["variants"][0]["color"]
    assert color["current"] == {"code": "azul", "label_es": "Azul"}
    assert color["original_ai_value"] == {"code": "black", "label_es": "Negro"}
    assert color["confidence"] is None
    assert color["manually_edited"] is True
    command = services.review.calls[0]
    assert isinstance(command, ReviewCommand)
    assert command.action is ReviewAction.EDIT_VARIANT_COLOR
    assert command.params == {"variant_id": "va-1", "current": {"code": "azul", "label_es": "Azul"}}
    assert command.expected_version == 2
    assert command.context.actor == "bob"


def test_review_edit_variant_size_clear_passthrough_exact_payload() -> None:
    """edit_variant_size current=null：清空为不适用，保留 AI 原建议。"""
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "edit_variant_size",
             "params": {"variant_id": "va-1", "current": None}},
            _write_headers(app, "bob", idem="rev-size-clear"),
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["version"] == 3
    size = data["proposal"]["styles"][0]["variants"][0]["size"]
    assert size["current"] is None
    assert size["original_ai_value"] == {"code": "s", "label_es": "S"}
    assert size["manually_edited"] is True
    command = services.review.calls[0]
    assert command.action is ReviewAction.EDIT_VARIANT_SIZE
    assert command.params == {"variant_id": "va-1", "current": None}


def test_review_dimension_projection_audit_fields_after_manual_edit() -> None:
    """公开投影完整输出维度审计字段且不泄漏路径 / raw / 内部版本。"""
    services = Services()
    services.repo.create(_review_session(proposal=_dimension_audit_proposal()))
    services.media.register(SID, _session_assets())
    app = _build(services)
    with _client(app, "alice") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        color = data["proposal"]["styles"][0]["variants"][0]["color"]
        assert color == {
            "current": {"code": "azul", "label_es": "Azul"},
            "original_ai_value": {"code": "black", "label_es": "Negro"},
            "confidence": "low",
            "evidence": [{"evidence_type": "image", "source_id": "src_dim_1", "summary_zh": "主图可见该颜色。"}],
            "warning_codes": ["w_dim_low_confidence"],
            "manually_edited": True,
        }
        assert color["current"] != color["original_ai_value"]
        # 维度对象自身不含 adapter_version / 路径 / raw / manifest 原文。
        color_text = json.dumps(color, ensure_ascii=False)
        for marker in ("adapter_version", "staging_relative_path", "raw_sha256"):
            assert marker not in color_text
        for marker in (MARKER_MANIFEST, MARKER_RAW, MARKER_CREDENTIAL, MARKER_INTERNAL_URL,
                       "staging_relative_path", "raw_sha256"):
            assert marker not in resp.text
        # adapter_version 是 Proposal 顶层标识（Product Type 选项内部值仍不公开）。
        proposal = data["proposal"]
        assert proposal["adapter_version"] == ADAPTER
        assert data["product_types"] == [
            {"product_type_key": PT_KEY, "label_es": "Calzas deportivas"},
            {"product_type_key": PT_KEY_2, "label_es": "Lámina decorativa"},
        ]


def test_review_dimension_actions_reject_bad_current_shapes_before_io() -> None:
    """严格形状：额外键 / 缺键 / 错误类型 / 非法 token 在 Session IO 前 400。"""
    cases: list[tuple[str, dict[str, Any], str]] = [
        ("edit_variant_color", {"variant_id": "va-1", "current": {"code": "azul", "label_es": "Azul", "x": "boom"}}, "unknown_param"),
        ("edit_variant_color", {"variant_id": "va-1", "current": {"code": "azul"}}, "missing_param"),
        ("edit_variant_color", {"variant_id": "va-1", "current": {"label_es": "Azul"}}, "missing_param"),
        ("edit_variant_color", {"variant_id": "va-1", "current": "azul"}, "invalid_type"),
        ("edit_variant_color", {"variant_id": "va-1", "current": ["azul"]}, "invalid_type"),
        ("edit_variant_color", {"variant_id": "va-1", "current": 7}, "invalid_type"),
        ("edit_variant_color", {"variant_id": "va-1", "current": {"code": 7, "label_es": "Azul"}}, "invalid_type"),
        ("edit_variant_color", {"variant_id": "va-1", "current": {"code": "Azul oscuro", "label_es": "Azul"}}, "invalid_token"),
        ("edit_variant_color", {"variant_id": "va-1"}, "missing_param"),
        ("edit_variant_size", {"current": {"code": "m", "label_es": "M"}}, "missing_param"),
        ("edit_variant_size", {"variant_id": "va-1", "current": {"code": "m", "label_es": "M"}, "scope": "variant"}, "unknown_param"),
    ]
    for index, (action, params, reason) in enumerate(cases):
        services = Services()
        services.repo.create(_review_session())
        app = _build(services)
        gets_before = services.repo.gets
        with _client(app, "bob", raise_server_exceptions=False) as client:
            resp = _post_json(
                client,
                f"/api/v1/intake/sessions/{SID}/review/actions",
                {"expected_version": 2, "action": action, "params": params},
                _write_headers(app, "bob", idem=f"rev-dim-bad-{index}"),
            )
        assert resp.status_code == 400, (action, params, resp.text)
        err = resp.json()["error"]
        assert err["code"] == "invalid_argument", (action, params, err)
        assert err["details"]["reason"] == reason, (action, params, err)
        assert "KeyError" not in resp.text
        assert "boom" not in resp.text and "Azul oscuro" not in resp.text
        assert services.review.calls == []
        assert services.repo.gets == gets_before  # 校验先于任何 Session IO


def test_review_dimension_action_viewer_rejected_before_any_io() -> None:
    """Viewer 维度编辑：纯能力预检先于 Service 调用 / ID 派生 / repo IO。"""
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    gets_before = services.repo.gets
    with _client(app, "alice") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "edit_variant_color",
                  "params": {"variant_id": "va-1", "current": {"code": "azul", "label_es": "Azul"}}},
            headers=_write_headers(app, "alice", idem="rev-dim-viewer"),
        )
        assert err["code"] == "forbidden"
        assert err["details"]["reason"] == "product_write_required"
    assert services.review.calls == []
    assert services.product_types.calls == 0
    assert services.repo.gets == gets_before  # 零 repository IO


def test_review_dimension_action_version_conflict_is_409() -> None:
    """expected_version 漂移 → 409 version_mismatch（零保存，原样抛回）。"""
    services = Services()
    services.repo.create(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 1, "action": "edit_variant_color",
                  "params": {"variant_id": "va-1", "current": {"code": "azul", "label_es": "Azul"}}},
            headers=_write_headers(app, "bob", idem="rev-dim-version"),
        )
        assert err["code"] == "conflict"
        assert err["details"]["reason"] == "version_mismatch"
    assert services.review.calls == []
    stored = services.repo.get(SID)
    assert stored is not None and stored.version == 2
