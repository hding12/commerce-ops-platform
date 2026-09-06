"""S3-04D1 Intake FastAPI 薄 API 定向测试（7 API + 受控 GET 媒体端点）。

范围与边界：

- 用 FastAPI 小壳（正式 ``create_app`` + 本 API router）+ fake services 覆盖：
  创建 multipart 与读取上限、确定性 session_id/run_id 派生、请求严格形状
  （未知字段 / 类型）、受保护 Session 公开投影与脱敏（manifest 原文 / 模型
  raw_text / credential / 路径 / bytes 不泄漏）、exact review action payload、
  AI start 先返回 AI_RUNNING 投影且后台调度**恰一次** complete、Viewer 读可用
  写被 Application Capability 拒绝、媒体 MIME/ETag、Apply 返回 product_url、
  错误卫生。
- **不修改 ``web/app.py``**：router 由工厂 ``create_intake_router`` 创建后挂到
  ``create_app`` 返回的应用上，复用正式安全中间件 / 依赖 / 异常处理器。
- 未合入本 worktree 的 Application 服务（S3-04B5 提交门面 / S3-04B6 query /
  validation）按任务合同冻结名字/形状以 fake 注入，**不复制 Application 逻辑**；
  已合入的真实 DTO/命令（CreateIntakeCommand、ReviewCommand、
  StartGenerationCommand、IntakeApplyResult 等）在测试中使用真实对象构造，
  以证明 web 层与冻结 Application 面兼容。
- 只使用 TestClient（ASGI 进程内），不访问网络、不读取/写入正式运行态。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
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
)
from commerce_ops.application.intake import apply as apply_mod
from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.compile import MediaFact
from commerce_ops.application.intake.contracts import (
    AiRunAudit,
    AiRunAuditStatus,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDraft,
)
from commerce_ops.application.intake.workflow_ai import (
    INTAKE_PROPOSAL_SCHEMA,
    map_ai_proposal,
)
from commerce_ops.application.intake.workflow_generation import (
    StartGenerationCommand,
    StartedGenerationJob,
)
from commerce_ops.application.intake.workflow_review import (
    ReviewAction,
    ReviewCommand,
)
from commerce_ops.application.intake.workflow_upload import (
    AcceptedUpload,
    CreateIntakeCommand,
    CreateIntakeResult,
    DuplicateUpload,
    RejectedUpload,
    UploadIssueCode,
    UploadWarning,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 6, 8, 5, 0, tzinfo=UTC)
T2 = datetime(2026, 9, 6, 8, 6, 0, tzinfo=UTC)

SID = "sess-0001"
RUN = "run-0001"
PT_KEY = "calzas_deportivas"
ADAPTER = "v1"
MODEL = "gpt-4o"

SECRET = "s3-04d1-intake-api-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {"alice": Role.VIEWER, "bob": Role.EDITOR}

# 脱敏测试标记（任何公开响应 / 错误都不得出现）。
MARKER_MANIFEST = "manifest-internal-staging-path/x.jpg"
MARKER_RAW = "model-raw-text-marker-9f31"
MARKER_CREDENTIAL = "credential_ref-leak-check"
MARKER_INTERNAL_URL = "https://internal-model.example/v1"


# ---------------------------------------------------------------------------
# 数值常量（与模块冻结值一致）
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


def test_derive_token_rejects_missing_or_invalid_inputs() -> None:
    from commerce_ops.application.contracts import InvalidArgumentError as AppInvalid

    with pytest.raises(AppInvalid):
        derive_intake_token("session", actor="bob", idempotency_key=None)
    with pytest.raises(AppInvalid):
        derive_intake_token("session", actor="bad actor", idempotency_key="k1")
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


def _profile() -> ProfileSnapshot:
    return ProfileSnapshot(
        profile_key="intake_classify",
        task_type="classify",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url=MARKER_INTERNAL_URL,
        model=MODEL,
        prompt_version="v1",
        schema_version="v1",
        capabilities=(AiCapability.TEXT, AiCapability.VISION),
    )


def _draft_session(*, session_id: str = SID, text: str | None = "Zapatilla deportiva roja.") -> IntakeSession:
    return review_mod.create_intake_session(
        session_id=session_id,
        created_by="bob",
        input_manifest_json=_manifest_bytes(),
        input_text=text,
        at=T0,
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
    """真实 map_ai_proposal 生成 ProposalDraft；errors/warnings 以受控码后置填充。"""
    mapped = map_ai_proposal(
        _ai_proposal_data(),
        ai_run_id=ai_run_id,
        product_type_key=PT_KEY,
        adapter_version=ADAPTER,
        generated_at=T1,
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
    return AiRunAudit(
        run_id=run_id,
        profile_summary=_profile_summary(),
        status=AiRunAuditStatus.SUCCESS,
        started_at=T1,
        finished_at=T2,
        errors=(),
        warnings=(),
        raw_text=raw,
    )


def _cancelled_audit(run_id: str = RUN) -> AiRunAudit:
    return AiRunAudit(
        run_id=run_id,
        profile_summary=_profile_summary(),
        status=AiRunAuditStatus.CANCELLED,
        started_at=T1,
        finished_at=T2,
    )


def _review_session(
    *,
    session_id: str = SID,
    version: int = 2,
    errors: tuple[str, ...] = ("missing_hero_media",),
    warnings: tuple[str, ...] = ("low_confidence",),
    ai_audit: AiRunAudit | None = None,
) -> IntakeSession:
    proposal = _mapped_proposal(errors=errors, warnings=warnings)
    audit = ai_audit if ai_audit is not None else _success_audit(raw=MARKER_RAW)
    return IntakeSession(
        session_id=session_id,
        created_by="bob",
        input_manifest_json=_manifest_bytes(),
        status=IntakeSessionStatus.REVIEW,
        version=version,
        proposal=proposal,
        ai_run_audit=audit,
        proposal_ai_run_audit=_success_audit(),
        input_text="Zapatilla deportiva roja.",
        created_at=T0,
        updated_at=T2,
    )


# ---------------------------------------------------------------------------
# fake services（只按冻结名字/形状实现；不复制 Application 逻辑）
# ---------------------------------------------------------------------------


class FakeQuery:
    def __init__(self) -> None:
        self.sessions: dict[str, IntakeSession] = {}
        self.calls: list[tuple[str, str]] = []

    def put(self, session: IntakeSession) -> None:
        self.sessions[session.session_id] = session

    def get(self, session_id: str, context: ExecutionContext) -> IntakeSession:
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                "read is required to view an intake session",
                details={"reason": "read_required"},
            )
        session = self.sessions.get(session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": "session_not_found"},
            )
        self.calls.append((session_id, context.actor))
        return session


class FakeCreate:
    def __init__(
        self,
        query: FakeQuery,
        *,
        result_factory: Callable[[CreateIntakeCommand], CreateIntakeResult] | None = None,
    ) -> None:
        self.query = query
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
        if self.query.sessions.get(command.session_id) is not None:
            raise ConflictError(
                "an intake session with this id already exists; not overwriting it",
                details={"field": "session_id", "reason": "duplicate_session"},
            )
        self.calls.append(command)
        result = self.result_factory(command)
        self.query.put(_draft_session(session_id=command.session_id, text=command.natural_language))
        return result


class FakeGenerationStart:
    def __init__(self, query: FakeQuery) -> None:
        self.query = query
        self.calls: list[StartGenerationCommand] = []

    def start(self, command: StartGenerationCommand, *, at: object = None) -> StartedGenerationJob:
        if not command.context.has_capability(Capability.AI_INVOKE):
            raise PermissionDeniedError(
                "ai.invoke is required to start an intake generation job",
                details={"reason": "ai_invoke_required"},
            )
        session = self.query.sessions.get(command.session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found",
                details={"field": "session_id", "reason": "session_not_found"},
            )
        if session.version != command.expected_version:
            raise ConflictError("optimistic version mismatch", details={"reason": "version_mismatch"})
        self.calls.append(command)
        running = review_mod.start_ai_run(
            session,
            run_id=command.run_id,
            profile_summary=_profile_summary(),
            at=T1,
        )
        self.query.put(running)
        request = AiRunRequest(
            run_id=command.run_id,
            profile=_profile(),
            prompt="Genera una propuesta de producto.",
            schema=INTAKE_PROPOSAL_SCHEMA,
            context={"input_text": session.input_text},
            media=(),
        )
        return StartedGenerationJob(
            running_session=running,
            request=request,
            product_type_key=command.product_type_key,
            adapter_version=ADAPTER,
            timeout_seconds=30.0,
        )


class FakeGenerationComplete:
    def __init__(
        self,
        query: FakeQuery,
        *,
        outcome: Callable[[IntakeSession], IntakeSession] | None = None,
    ) -> None:
        self.query = query
        self.outcome = outcome
        self.complete_calls: list[tuple[StartedGenerationJob, ExecutionContext]] = []
        self.cancel_calls: list[tuple[str, int, str, ExecutionContext]] = []

    def complete(self, job: StartedGenerationJob, *, context: ExecutionContext, at: object = None) -> IntakeSession:
        if not context.has_capability(Capability.AI_INVOKE):
            raise PermissionDeniedError(
                "ai.invoke is required to complete an ai job",
                details={"reason": "ai_invoke_required"},
            )
        self.complete_calls.append((job, context))
        updated = self.outcome(job.running_session) if self.outcome is not None else job.running_session
        self.query.put(updated)
        return updated

    def cancel(
        self,
        *,
        session_id: object,
        expected_version: object,
        context: ExecutionContext,
        run_id: object,
        at: object = None,
    ) -> IntakeSession:
        if not context.has_capability(Capability.AI_INVOKE):
            raise PermissionDeniedError(
                "ai.invoke is required to cancel an ai job",
                details={"reason": "ai_invoke_required"},
            )
        current = self.query.sessions.get(str(session_id))
        if current is None:
            raise NotFoundError("no session", details={"reason": "session_not_found"})
        self.cancel_calls.append((str(session_id), int(expected_version), str(run_id), context))
        updated = self.outcome(current) if self.outcome is not None else current
        self.query.put(updated)
        return updated


class FakeReview:
    def __init__(self, query: FakeQuery, *, outcome: Callable[[IntakeSession], IntakeSession] | None = None) -> None:
        self.query = query
        self.outcome = outcome
        self.calls: list[ReviewCommand] = []

    def execute(self, command: ReviewCommand) -> IntakeSession:
        if not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        session = self.query.sessions.get(command.session_id)
        if session is None:
            raise NotFoundError("no session", details={"reason": "session_not_found"})
        self.calls.append(command)
        updated = self.outcome(session) if self.outcome is not None else session
        self.query.put(updated)
        return updated


class FakeValidation:
    def __init__(self, query: FakeQuery, *, outcome: Callable[[IntakeSession], IntakeSession] | None = None) -> None:
        self.query = query
        self.outcome = outcome
        self.calls: list[tuple[str, int, ExecutionContext]] = []

    def execute(self, session_id: str, expected_version: int, context: ExecutionContext) -> IntakeSession:
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        session = self.query.sessions.get(session_id)
        if session is None:
            raise NotFoundError("no session", details={"reason": "session_not_found"})
        self.calls.append((session_id, expected_version, context))
        updated = self.outcome(session) if self.outcome is not None else session
        self.query.put(updated)
        return updated


class FakeSubmission:
    def __init__(self, *, result: Any = None) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def execute(
        self,
        *,
        session_id: str,
        expected_version: int,
        warnings_confirmed: bool,
        context: ExecutionContext,
    ) -> Any:
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        self.calls.append(
            {
                "session_id": session_id,
                "expected_version": expected_version,
                "warnings_confirmed": warnings_confirmed,
                "context": context,
            }
        )
        if self.result is None:
            raise InvalidArgumentError("not applied", details={"reason": "not_applied"})
        return self.result


class FakeMedia:
    def __init__(self) -> None:
        self.assets: dict[str, tuple[Any, ...]] = {}
        self.read_calls: list[tuple[str, str]] = []

    def register(self, session_id: str, assets: tuple[Any, ...]) -> None:
        self.assets[session_id] = assets

    def list_assets(self, *, session_id: str) -> tuple[Any, ...]:
        return self.assets.get(session_id, ())

    def read(self, *, session_id: str, media_id: str) -> Any | None:
        self.read_calls.append((session_id, media_id))
        for asset in self.assets.get(session_id, ()):
            if asset.media_id == media_id:
                return MediaContent(
                    content=b"\xff\xd8fake-jpeg-" + media_id.encode("ascii"),
                    mime_type="image/jpeg",
                )
        return None


class FakeProductTypes:
    def __init__(self) -> None:
        self.calls = 0

    def list_product_types(self) -> tuple[Any, ...]:
        self.calls += 1
        return (ProductTypeOption(product_type_key=PT_KEY, label_es="Calzas deportivas"),)


class RecordingScheduler:
    """记录 schedule；可选同步转发到 complete（用于「AI 后台单次」验证）。"""

    def __init__(self, *, complete: FakeGenerationComplete | None = None, run_sync: bool = False) -> None:
        self.complete = complete
        self.run_sync = run_sync
        self.calls: list[tuple[StartedGenerationJob, ExecutionContext]] = []

    def schedule(self, *, job: StartedGenerationJob, context: ExecutionContext) -> None:
        self.calls.append((job, context))
        if self.run_sync and self.complete is not None:
            self.complete.complete(job=job, context=context)


class Services:
    def __init__(self) -> None:
        self.query = FakeQuery()
        self.create = FakeCreate(self.query)
        self.generation_start = FakeGenerationStart(self.query)
        self.generation_complete = FakeGenerationComplete(self.query)
        self.review = FakeReview(self.query)
        self.validation = FakeValidation(self.query)
        self.submission = FakeSubmission()
        self.media = FakeMedia()
        self.product_types = FakeProductTypes()


def _session_assets() -> tuple[Any, ...]:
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
# GET Session 投影
# ---------------------------------------------------------------------------


def test_viewer_get_draft_session_projection_without_leaks() -> None:
    services = Services()
    services.query.put(_draft_session())
    services.media.register(SID, _session_assets())
    app = _build(services)
    with _client(app, "alice") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert set(data) == {
            "session_id",
            "status",
            "expected_version",
            "created_at",
            "updated_at",
            "natural_language",
            "ai",
            "proposal",
            "media",
            "diagnostics",
            "product_types",
            "capabilities",
        }
        assert data["session_id"] == SID
        assert data["status"] == "draft"
        assert data["expected_version"] == 0
        assert data["natural_language"] == "Zapatilla deportiva roja."
        assert data["ai"]["status"] == "idle"
        assert data["proposal"] is None
        assert data["diagnostics"] == {"errors": [], "warnings": []}
        assert data["product_types"] == [{"product_type_key": PT_KEY, "label_es": "Calzas deportivas"}]
        assert data["capabilities"] == ["channel.sync", "read"]
        asset = data["media"]["assets"][0]
        assert asset["media_id"] == "m-0001"
        assert asset["mime_type"] == "image/jpeg"
        assert asset["width"] == 1200 and asset["height"] == 1600
        assert asset["thumbnail_url"] == f"/api/v1/intake/sessions/{SID}/media/m-0001"
        for marker in (MARKER_MANIFEST, MARKER_RAW, MARKER_CREDENTIAL, MARKER_INTERNAL_URL, "raw_sha256"):
            assert marker not in resp.text


def test_review_projection_is_complete_and_sanitized() -> None:
    services = Services()
    services.query.put(_review_session())
    services.media.register(SID, _session_assets())
    app = _build(services)
    with _client(app, "alice") as client:
        resp = client.get(f"/api/v1/intake/sessions/{SID}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["status"] == "review"
        assert data["expected_version"] == 2
        ai = data["ai"]
        assert ai["status"] == "success"
        assert ai["run_id"] == RUN
        assert ai["model"] == MODEL
        assert ai["started_at"] == T1.isoformat()
        assert ai["finished_at"] == T2.isoformat()
        assert ai["errors"] == [] and ai["warnings"] == []
        proposal = data["proposal"]
        assert proposal is not None
        assert proposal["product_type_key"] == PT_KEY
        assert proposal["name_es"] == "Calza deportiva"
        assert proposal["product_key_candidate"] == "calza-deportiva"
        field = proposal["product_fields"][0]
        assert field["field_key"] == "brand"
        assert field["confidence"] == "medium"
        assert json.loads(field["value_json"]) == {"code": "nike", "label_es": "Nike"}
        variant = proposal["styles"][0]["variants"][0]
        assert variant["variant_id"] == "va-1"
        assert variant["color"] == {
            "current": {"code": "black", "label_es": "Negro"},
            "confidence": None,
            "manually_edited": False,
        }
        assert variant["hero_media_ids"] == ["m-0001"]
        assert data["diagnostics"] == {"errors": ["missing_hero_media"], "warnings": ["low_confidence"]}
        for marker in (MARKER_MANIFEST, MARKER_RAW, MARKER_CREDENTIAL, MARKER_INTERNAL_URL, "staging_relative_path"):
            assert marker not in resp.text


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
        text = resp.text
        assert "passwd" not in text and "etc" not in text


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
    assert first["width"] == 800 and first["height"] == 1200
    assert files_out["duplicates"] == [] and files_out["rejected"] == [] and files_out["warnings"] == []
    assert idem not in resp.text
    command = services.create.calls[0]
    assert isinstance(command, CreateIntakeCommand)
    assert command.natural_language == "Calza deportiva negra."
    assert command.session_id == expected
    assert [u.file_ref for u in command.uploads] == ["file-1", "file-2"]
    assert [u.client_filename for u in command.uploads] == ["a.jpg", "b.png"]
    assert [u.content for u in command.uploads] == [b"\xff\xd8fake-jpeg-a", b"\x89PNGfake-png-b"]
    assert command.context.actor == "bob"
    # 创建后 GET 可读（fake 已持久化 DRAFT）
    with _client(app, "alice") as client:
        session = client.get(f"/api/v1/intake/sessions/{expected}")
        assert session.status_code == 200
        assert session.json()["data"]["natural_language"] == "Calza deportiva negra."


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

    services.create = FakeCreate(services.query, result_factory=factory)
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
    data = resp.json()["data"]
    assert data["status"] == "created"
    assert data["files"]["accepted"] == []
    command = services.create.calls[0]
    assert command.natural_language == "Solo texto, sin imagenes."
    assert command.uploads == ()


def test_create_rejects_viewer_by_capability() -> None:
    app = _build(Services())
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
        text = resp.text
        assert "passwd" not in text and "etc" not in text
        assert resp.json()["error"]["code"] == "invalid_argument"


def test_create_idempotency_reuse_maps_to_same_session() -> None:
    """同一 (actor, key) 重复创建 → 同一 session_id → fake 以冲突拒绝（零覆盖）。"""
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
    # 第二次请求在冲突门禁处失败（零写入、零新增调用）；幂等键派生同一 session_id
    assert len(services.create.calls) == 1
    assert services.create.calls[0].session_id == first.json()["data"]["session_id"]


# ---------------------------------------------------------------------------
# AI 生成启动 / 取消
# ---------------------------------------------------------------------------


def test_ai_start_returns_running_projection_and_schedules_once() -> None:
    services = Services()
    services.query.put(_draft_session())
    scheduler = RecordingScheduler(complete=services.generation_complete, run_sync=True)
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
    assert data["expected_version"] == 1
    assert data["ai"]["status"] == "running"
    assert data["ai"]["model"] == MODEL
    run_id = data["ai"]["run_id"]
    assert run_id == derive_intake_token("ai-run", actor="bob", idempotency_key=idem)
    assert idem not in resp.text
    # 后台调度恰一次；同步转发下 complete 恰一次
    assert len(scheduler.calls) == 1
    job, ctx = scheduler.calls[0]
    assert job.running_session.session_id == SID
    assert job.request.run_id == run_id
    assert ctx.actor == "bob"
    assert ctx.idempotency_key == idem  # 后台 complete 携带同一 Header 幂等键
    assert len(services.generation_complete.complete_calls) == 1
    assert services.generation_complete.complete_calls[0][1].actor == "bob"
    assert services.generation_complete.complete_calls[0][1].idempotency_key == idem
    command = services.generation_start.calls[0]
    assert isinstance(command, StartGenerationCommand)
    assert command.product_type_key == PT_KEY
    assert command.run_id == run_id
    assert command.context.actor == "bob"


def test_ai_start_not_scheduled_when_start_fails_for_viewer() -> None:
    services = Services()
    services.query.put(_draft_session())
    scheduler = RecordingScheduler()
    app = _build(services, scheduler=scheduler)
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


def test_ai_start_strict_shape_rejects_unknown_fields_and_types() -> None:
    services = Services()
    services.query.put(_draft_session())
    app = _build(services)
    headers = _write_headers(app, "bob", idem="ai-extra")
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/ai-runs",
            json={"expected_version": 0, "product_type_key": PT_KEY, "prompt": "pwn-me"},
            headers=headers,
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


def test_ai_start_missing_session_is_404() -> None:
    app = _build(Services())
    with _client(app, "bob") as client:
        err = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/ai-runs",
            json={"expected_version": 0, "product_type_key": PT_KEY},
            headers=_write_headers(app, "bob", idem="ai-missing"),
        )
        assert err["code"] == "not_found"


def _running_store(services: Services) -> None:
    services.query.put(_draft_session())
    running = review_mod.start_ai_run(
        services.query.sessions[SID],
        run_id=RUN,
        profile_summary=_profile_summary(),
        at=T1,
    )
    services.query.put(running)


def test_ai_cancel_returns_cancelled_projection() -> None:
    services = Services()
    _running_store(services)

    def outcome(session: IntakeSession) -> IntakeSession:
        return review_mod.cancel_ai_run(session, run_id=RUN, at=T2)

    services.generation_complete = FakeGenerationComplete(services.query, outcome=outcome)
    app = _build(services)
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
    assert data["ai"]["status"] == "cancelled"
    assert data["ai"]["run_id"] == RUN
    assert len(services.generation_complete.cancel_calls) == 1
    assert services.generation_complete.cancel_calls[0][0] == SID
    assert services.generation_complete.cancel_calls[0][1] == 1
    assert services.generation_complete.cancel_calls[0][2] == RUN


def test_ai_cancel_strict_shape_and_viewer_rejection() -> None:
    services = Services()
    _running_store(services)
    services.generation_complete = FakeGenerationComplete(services.query)
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/ai-runs/{RUN}/cancel",
            json={"expected_version": 1, "force": True},
            headers=_write_headers(app, "bob", idem="ai-cancel-extra"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
    with _client(app, "alice") as client:
        err2 = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/ai-runs/{RUN}/cancel",
            json={"expected_version": 1},
            headers=_write_headers(app, "alice", idem="ai-cancel-viewer"),
        )
        assert err2["code"] == "forbidden"
    assert services.generation_complete.cancel_calls == []


# ---------------------------------------------------------------------------
# 审核动作（exact ReviewCommand payload）
# ---------------------------------------------------------------------------


def test_review_action_payload_is_exact() -> None:
    services = Services()
    services.query.put(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = _post_json(
            client,
            f"/api/v1/intake/sessions/{SID}/review/actions",
            {"expected_version": 2, "action": "edit_product_name", "params": {"name_es": "Calza nueva"}},
            _write_headers(app, "bob", idem="rev-1"),
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "review"
    assert "Calza nueva" not in resp.text  # 不编辑则原稿返回；用户文本不凭空出现
    command = services.review.calls[0]
    assert isinstance(command, ReviewCommand)
    assert command.session_id == SID
    assert command.expected_version == 2
    assert command.action is ReviewAction.EDIT_PRODUCT_NAME
    assert command.params == {"name_es": "Calza nueva"}
    assert command.context.actor == "bob"


def test_review_rejects_unknown_action_before_service() -> None:
    services = Services()
    services.query.put(_review_session())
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
    services.query.put(_review_session())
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
# 校验
# ---------------------------------------------------------------------------


def _validation_outcome(current: IntakeSession) -> IntakeSession:
    proposal = _mapped_proposal(errors=("missing_hero_media",), warnings=("low_confidence",))
    return IntakeSession(
        session_id=current.session_id,
        created_by=current.created_by,
        input_manifest_json=current.input_manifest_json,
        status=IntakeSessionStatus.REVIEW,
        version=current.version + 1,
        proposal=proposal,
        ai_run_audit=_success_audit(raw=MARKER_RAW),
        proposal_ai_run_audit=_success_audit(),
        input_text=current.input_text,
        created_at=current.created_at,
        updated_at=T2,
    )


def test_validate_refreshes_diagnostics() -> None:
    services = Services()
    services.query.put(_review_session(errors=(), warnings=()))
    services.validation = FakeValidation(services.query, outcome=_validation_outcome)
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
    assert data["expected_version"] == 3
    assert data["diagnostics"] == {"errors": ["missing_hero_media"], "warnings": ["low_confidence"]}
    assert len(services.validation.calls) == 1
    sid, version, ctx = services.validation.calls[0]
    assert sid == SID and version == 2 and ctx.actor == "bob"
    assert MARKER_RAW not in resp.text


def test_validate_strict_shape_and_viewer_rejection() -> None:
    services = Services()
    services.query.put(_review_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/validate",
            json={"expected_version": 2, "errors": ["x"]},
            headers=_write_headers(app, "bob", idem="val-extra"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
    with _client(app, "alice") as client:
        err2 = _error(
            client,
            "post",
            f"/api/v1/intake/sessions/{SID}/validate",
            json={"expected_version": 2},
            headers=_write_headers(app, "alice", idem="val-viewer"),
        )
        assert err2["code"] == "forbidden"
    assert services.validation.calls == []


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def test_apply_returns_product_url_and_uses_header_idempotency() -> None:
    services = Services()
    services.query.put(_review_session(errors=(), warnings=()))
    result = apply_mod.IntakeApplyResult(
        session_id=SID,
        status=apply_mod.IntakeApplyResultStatus.APPLIED,
        product_key="calza-deportiva",
        revision_id="rev-0001",
        hero_version_id="hv-0001",
        mutation_id="mutation-0001",
        cleanup_warning=False,
    )
    services.submission = FakeSubmission(result=result)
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
    call = services.submission.calls[0]
    assert call["session_id"] == SID
    assert call["expected_version"] == 2
    assert call["warnings_confirmed"] is True
    assert call["context"].actor == "bob"
    assert call["context"].idempotency_key == idem
    assert idem not in resp.text


def test_apply_strict_shape_and_viewer_rejection() -> None:
    services = Services()
    services.query.put(_review_session())
    result = apply_mod.IntakeApplyResult(
        session_id=SID,
        status=apply_mod.IntakeApplyResultStatus.APPLIED,
        product_key="calza-deportiva",
        revision_id="rev-0001",
        hero_version_id="hv-0001",
        mutation_id="mutation-0001",
    )
    services.submission = FakeSubmission(result=result)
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
    assert services.submission.calls == []


# ---------------------------------------------------------------------------
# 受控媒体
# ---------------------------------------------------------------------------


def test_media_get_returns_bytes_mime_and_etag() -> None:
    services = Services()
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


def test_media_missing_is_404_without_echo() -> None:
    app = _build(Services())
    with _client(app, "alice") as client:
        err = _error(client, "get", f"/api/v1/intake/sessions/{SID}/media/nope")
        assert err["code"] == "not_found"
        assert err["details"]["reason"] == "media_not_found"
        resp = client.get(f"/api/v1/intake/sessions/{SID}/media/..%2F..%2Fx")
        assert resp.status_code == 404
        assert "x" not in resp.text


# ---------------------------------------------------------------------------
# 错误卫生 / 全局门禁
# ---------------------------------------------------------------------------


def test_write_without_csrf_or_idempotency_rejected_by_gate() -> None:
    services = Services()
    services.query.put(_draft_session())
    app = _build(services)
    with _client(app, "bob") as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/validate",
            json={"expected_version": 0},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "forbidden"
        assert resp.json()["error"]["details"]["reason"] == "csrf_missing"
    assert services.validation.calls == []


def test_unhandled_service_error_is_sanitized() -> None:
    services = Services()

    def boom(session: IntakeSession) -> IntakeSession:
        raise RuntimeError("secret-path /var/lib/creds.db")

    services.review = FakeReview(services.query, outcome=boom)
    services.query.put(_review_session())
    app = _build(services)
    with _client(app, "bob", raise_server_exceptions=False) as client:
        resp = client.post(
            f"/api/v1/intake/sessions/{SID}/review/actions",
            json={"expected_version": 2, "action": "delete_style", "params": {"style_id": "st-1"}},
            headers=_write_headers(app, "bob", idem="rev-boom"),
        )
        assert resp.status_code == 500
        body = resp.json()
        assert body["error"]["code"] == "internal_error"
        for leak in ("secret-path", "/var/lib/creds.db", "RuntimeError", "Traceback"):
            assert leak not in resp.text
