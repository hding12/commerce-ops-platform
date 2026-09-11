"""S3-04B4 Intake AI 生成 Job 编排测试（纯 Application，无 IO）。

覆盖（任务合同 S3-04B4）：

- 类型与不变量：``IntakeAiInput``（JSON-safe context + 唯一 ``AiRunMedia``）、
  ``IntakeGenerationConfig``（ProfileSnapshot/prompt/adapter_version/timeout）、
  ``StartGenerationCommand``、``StartedGenerationJob`` 构造即校验；repr 恒
  ``<redacted>``，不泄漏正文、媒体、Prompt 或 credential_ref。
- ``StartGenerationService.start`` 固定顺序：capability ``ai.invoke`` 先于 Session /
  版本，且都先于 ``IntakeAiInputPort``；input Port 恰一次；按是否含媒体调用 config
  resolver 恰一次；构造 ``AiRunRequest(INTAKE_PROPOSAL_SCHEMA)``；最后
  ``IntakeAiWorkflowService.start`` 持久 AI_RUNNING。前置失败零 CAS / 零 Provider。
- product_type_key 只来自命令；Profile/Prompt/adapter_version 只来自受控 resolver；
  媒体存在但 Profile 不支持 vision 时在 AI_RUNNING **前**拒绝。
- ``StartedGenerationJob`` 携带已持久 running_session + request + product_type_key +
  adapter_version + timeout；``CompleteGenerationService.complete`` 只转调 B2 一次
  （用 running_session.version）；Provider 慢/失败/非法输出语义复用 B2。
- ``cancel`` 薄转调；迟到完成由 B2 的 run/version CAS 在 Provider 之前拒绝。
- 失败保留旧稿；viewer 拒绝；repr 脱敏。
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
    ProviderKind,
    ProviderTextResponse,
)
from commerce_ops.application.ai.service import AiService
from commerce_ops.application.contracts.capabilities import Capability
from commerce_ops.application.contracts.context import ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConflictError,
    ConfigurationError,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
)

from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.contracts import (
    AiRunAudit,
    AiRunAuditStatus,
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    ProposalDraft,
)
from commerce_ops.application.intake.workflow_ai import (
    INTAKE_PROPOSAL_SCHEMA,
    IntakeAiWorkflowService,
    map_ai_proposal,
    profile_summary_text,
)
from commerce_ops.application.intake.workflow_generation import (
    CompleteGenerationService,
    IntakeAiInput,
    IntakeGenerationConfig,
    StartGenerationCommand,
    StartedGenerationJob,
    StartGenerationService,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)   # 创建
T1 = datetime(2026, 9, 5, 8, 5, 0, tzinfo=UTC)   # start
T2 = datetime(2026, 9, 5, 8, 6, 0, tzinfo=UTC)   # cancel

RUN = "run-0001"
PT_KEY = "footwear"
ADAPTER = "v1"
SID = "isn_1"


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_bytes() -> bytes:
    return json.dumps({"lang": "es-CL"}).encode("utf-8")


def _profile(*, vision: bool = True, **overrides: object) -> ProfileSnapshot:
    caps = [AiCapability.TEXT]
    if vision:
        caps.append(AiCapability.VISION)
    defaults: dict[str, object] = {
        "profile_key": "intake_classify",
        "task_type": "classify",
        "provider_kind": ProviderKind.OPENAI_COMPATIBLE,
        "base_url": "https://api.example.com/v1",
        "model": "gpt-4o",
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": tuple(caps),
    }
    defaults.update(overrides)
    return ProfileSnapshot(**defaults)  # type: ignore[arg-type]


def _media(media_id: str = "m_0001", *, content: bytes | None = None) -> AiRunMedia:
    blob = content if content is not None else b"\x89PNG\r\n\x1a\n" + b"payload"
    return AiRunMedia(
        media_id=media_id,
        mime_type="image/png",
        sha256=hashlib.sha256(blob).hexdigest(),
        content=blob,
    )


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
        "fields": [ai_field()],
        "hero_media_ids": ["m_0001"],
        "detail_media_ids": [],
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
        "unused_media_ids": [],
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


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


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
        self.saves = 0
        self.gets = 0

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

    def has(self, session_id: str) -> bool:
        return session_id in self._store


class _FakeInputPort:
    """返回给定 IntakeAiInput；记录 load 次数。"""

    def __init__(self, value: IntakeAiInput) -> None:
        self.value = value
        self.calls: list[str] = []

    def load(self, *, session_id: str) -> IntakeAiInput:
        self.calls.append(session_id)
        return self.value


class _FakeConfigResolver:
    """按 has_media 返回文本 / 视觉 Profile；记录调用 (product_type_key, has_media)。"""

    def __init__(
        self,
        text_profile: ProfileSnapshot | None = None,
        visual_profile: ProfileSnapshot | None = None,
        *,
        adapter_version: str = ADAPTER,
        prompt: str = "Genera una propuesta.",
        timeout: float = 30.0,
        fail: str | None = None,
    ) -> None:
        self.text_profile = text_profile if text_profile is not None else _profile(vision=False)
        self.visual_profile = visual_profile if visual_profile is not None else _profile(vision=True)
        self.adapter_version = adapter_version
        self.prompt = prompt
        self.timeout = timeout
        self.calls: list[tuple[str, bool]] = []
        self.fail = fail

    def resolve(self, *, product_type_key: str, has_media: bool) -> IntakeGenerationConfig:
        self.calls.append((product_type_key, has_media))
        profile = self.visual_profile if has_media else self.text_profile
        if self.fail == "config":
            raise ConfigurationError("no config", details={"reason": "no_config"})
        if self.fail == "boom":
            raise RuntimeError("boom")
        return IntakeGenerationConfig(
            profile=profile,
            prompt=self.prompt,
            adapter_version=self.adapter_version,
            timeout_seconds=self.timeout,
        )


def _draft_session(repo: _Repo, *, at: datetime = T0, session_id: str = SID) -> IntakeSession:
    draft = review_mod.create_intake_session(
        session_id=session_id,
        created_by="editor-42",
        input_manifest_json=manifest_bytes(),
        input_text="Zapatilla deportiva roja.",
        at=at,
    )
    repo.create(draft)
    return draft


def _success_audit(run_id: str) -> AiRunAudit:
    return AiRunAudit(
        run_id=run_id,
        profile_summary=profile_summary_text(_profile()),
        status=AiRunAuditStatus.SUCCESS,
        started_at=T0,
        finished_at=T1,
    )


def _old_proposal(run_id: str = "run-old") -> ProposalDraft:
    return _map(
        ai_proposal(name_es="Zapatilla vieja", product_key_candidate="zapatilla-vieja"),
        ai_run_id=run_id,
    )


def _review_session(repo: _Repo, *, version: int = 1) -> IntakeSession:
    old = _old_proposal()
    session = IntakeSession(
        session_id=SID,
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


def _ai_input(*, context: object = None, media: object = ()) -> IntakeAiInput:
    return IntakeAiInput(
        context=context if context is not None else {"input_text": "Zapatilla roja."},
        media=media,
    )


def _command(**kw: object) -> StartGenerationCommand:
    defaults: dict[str, object] = {
        "session_id": SID,
        "expected_version": 0,
        "context": editor(),
        "run_id": RUN,
        "product_type_key": PT_KEY,
    }
    defaults.update(kw)
    return StartGenerationCommand(**defaults)  # type: ignore[arg-type]


class _Harness:
    """组装完整 service 链路（共享同一 repo / workflow）。"""

    def __init__(
        self,
        repo: _Repo,
        provider: _FakeProvider,
        ai_input: IntakeAiInput,
        *,
        config: _FakeConfigResolver | None = None,
    ) -> None:
        self.repo = repo
        self.provider = provider
        self.input = _FakeInputPort(ai_input)
        self.config = config if config is not None else _FakeConfigResolver()
        workflow = IntakeAiWorkflowService(
            sessions=repo, ai_service=AiService(provider=provider)
        )
        self.workflow = workflow
        self.start = StartGenerationService(
            sessions=repo, input=self.input, config=self.config, workflow=workflow
        )
        self.complete = CompleteGenerationService(workflow=workflow)


# ---------------------------------------------------------------------------
# 值类型构造校验 + repr 脱敏
# ---------------------------------------------------------------------------


def test_intake_ai_input_context_json_safe_and_immutable() -> None:
    inp = _ai_input()
    # context 属性返回独立可变副本
    copy = inp.context
    assert isinstance(copy, dict)
    copy["input_text"] = "mutated"
    assert inp.context["input_text"] == "Zapatilla roja."  # 不受影响


def test_intake_ai_input_rejects_non_mapping_or_sensitive_context() -> None:
    with pytest.raises(InvalidArgumentError):
        IntakeAiInput(context="text")  # 非 object
    with pytest.raises(InvalidArgumentError):
        IntakeAiInput(context={"api_key": "x"})  # 敏感键
    with pytest.raises(InvalidArgumentError):
        IntakeAiInput(context={"n": float("nan")})  # 非有限数


def test_intake_ai_input_rejects_duplicate_media_or_bad_type() -> None:
    m = _media("m_0001")
    with pytest.raises(InvalidArgumentError):
        IntakeAiInput(media=[m, _media("m_0001")])  # 重复 media_id
    with pytest.raises(InvalidArgumentError):
        IntakeAiInput(media=["not-a-media"])  # 非 AiRunMedia
    # has_media 推导
    assert not _ai_input().has_media
    assert _ai_input(media=[_media()]).has_media


def test_generation_config_validates_and_redacts() -> None:
    config = IntakeGenerationConfig(
        profile=_profile(), prompt="Describe.", adapter_version=ADAPTER, timeout_seconds=10
    )
    assert config.adapter_version == ADAPTER
    assert config.timeout_seconds == 10.0
    with pytest.raises(InvalidArgumentError):
        IntakeGenerationConfig(profile=_profile(), prompt="  ", adapter_version=ADAPTER)
    with pytest.raises(InvalidArgumentError):
        IntakeGenerationConfig(profile=_profile(), prompt="p", adapter_version="")
    with pytest.raises(InvalidArgumentError):
        IntakeGenerationConfig(profile=_profile(), prompt="p", adapter_version=ADAPTER,
                               timeout_seconds=0)
    # repr 不含 prompt / model / credential
    cfg = IntakeGenerationConfig(
        profile=_profile(credential_ref="cred-x"),
        prompt="SUPER-SECRET-PROMPT",
        adapter_version=ADAPTER,
    )
    text = repr(cfg)
    assert "SUPER-SECRET-PROMPT" not in text
    assert "cred-x" not in text
    assert "<redacted>" in text


def test_command_requires_execution_context_and_valid_tokens() -> None:
    with pytest.raises(InvalidArgumentError):
        _command(context="nope")
    with pytest.raises(InvalidArgumentError):
        _command(expected_version=1.5)
    with pytest.raises(InvalidArgumentError):
        _command(product_type_key="Bad Key")
    cmd = _command()
    assert cmd.product_type_key == PT_KEY
    assert "<redacted>" in repr(cmd)  # repr 脱敏
    assert "isn_1" not in repr(cmd)


# ---------------------------------------------------------------------------
# StartGenerationService.start：顺序 / 权限 / 版本 / CAS
# ---------------------------------------------------------------------------


def test_start_persists_ai_running_and_builds_job_single_input_and_config_calls() -> None:
    repo = _Repo()
    _draft_session(repo)
    harness = _Harness(repo, _FakeProvider(), _ai_input(media=[_media()]))

    job = harness.start.start(_command(expected_version=0), at=T1)
    assert isinstance(job, StartedGenerationJob)
    # input Port 恰一次；config resolver 恰一次（含媒体）
    assert harness.input.calls == [SID]
    assert harness.config.calls == [(PT_KEY, True)]
    # 已持久 AI_RUNNING
    running = repo.get(SID)
    assert running is not None and running.status is IntakeSessionStatus.AI_RUNNING
    assert running.version == 1
    # job 携带已持久 running_session + request + 正式身份 + timeout
    assert job.running_session is running
    assert job.request.run_id == RUN
    assert job.request.schema == INTAKE_PROPOSAL_SCHEMA
    assert job.product_type_key == PT_KEY
    assert job.adapter_version == ADAPTER
    # 视觉输入按图片数量追加预算（单图 300s）。
    assert job.timeout_seconds == 300.0
    # start 不调用 Provider
    assert harness.provider.calls == []


def test_start_text_only_selects_text_profile_and_passes_no_media() -> None:
    repo = _Repo()
    _draft_session(repo)
    harness = _Harness(repo, _FakeProvider(), _ai_input(media=()))
    job = harness.start.start(_command(expected_version=0), at=T1)
    assert harness.config.calls == [(PT_KEY, False)]
    assert harness.config.text_profile is not None
    assert job.request.media == ()
    assert job.running_session.status is IntakeSessionStatus.AI_RUNNING


def test_start_scales_timeout_with_media_count() -> None:
    repo = _Repo()
    _draft_session(repo)
    harness = _Harness(
        repo,
        _FakeProvider(),
        _ai_input(media=[_media("m_0001"), _media("m_0002"), _media("m_0003")]),
        config=_FakeConfigResolver(timeout=30.0),
    )

    job = harness.start.start(_command(expected_version=0), at=T1)

    # 单次 Vision 请求：3 张图 × 300 秒（不再为 n+1 次调用额外追加）。
    assert job.timeout_seconds == 900.0


def test_start_checks_ai_invoke_before_input_port() -> None:
    repo = _Repo()
    _draft_session(repo)
    harness = _Harness(repo, _FakeProvider(), _ai_input())
    with pytest.raises(PermissionDeniedError):
        harness.start.start(_command(expected_version=0, context=viewer()))
    # 权限先于 input：input / config / 无任何写入
    assert harness.input.calls == []
    assert harness.config.calls == []
    assert repo.get(SID).version == 0
    assert harness.provider.calls == []


def test_start_session_not_found_before_input_port() -> None:
    repo = _Repo()  # 无 Session
    harness = _Harness(repo, _FakeProvider(), _ai_input())
    with pytest.raises(NotFoundError):
        harness.start.start(_command(expected_version=0))
    assert harness.input.calls == []
    assert harness.config.calls == []


def test_start_version_mismatch_conflicts_before_input_port() -> None:
    repo = _Repo()
    _draft_session(repo)
    harness = _Harness(repo, _FakeProvider(), _ai_input())
    with pytest.raises(ConflictError):
        harness.start.start(_command(expected_version=5))
    assert harness.input.calls == []
    assert harness.config.calls == []
    assert repo.get(SID).version == 0  # 零写入


def test_start_media_with_non_vision_profile_rejected_before_persistence() -> None:
    repo = _Repo()
    _draft_session(repo)
    # config 对 has_media=True 也返回 text-only（无 vision）Profile
    harness = _Harness(
        repo,
        _FakeProvider(),
        _ai_input(media=[_media()]),
        config=_FakeConfigResolver(text_profile=_profile(vision=False),
                                   visual_profile=_profile(vision=False)),
    )
    with pytest.raises(InvalidArgumentError) as ei:
        harness.start.start(_command(expected_version=0))
    assert ei.value.details["reason"] == "vision_required"
    # AI_RUNNING 未被持久化
    persisted = repo.get(SID)
    assert persisted is not None and persisted.status is IntakeSessionStatus.DRAFT
    assert persisted.version == 0
    assert harness.provider.calls == []


def test_start_rejects_invalid_input_port_result_before_persistence() -> None:
    repo = _Repo()
    _draft_session(repo)

    class _BadInput:
        def __init__(self, value: object, exc: bool = False) -> None:
            self.value = value
            self.exc = exc

        def load(self, *, session_id: str) -> object:
            if self.exc:
                raise RuntimeError("boom")
            return self.value

    harness = _Harness(repo, _FakeProvider(), _ai_input())
    harness.start = StartGenerationService(
        sessions=repo,
        input=_BadInput("not-an-input"),  # type: ignore[arg-type]
        config=harness.config,
        workflow=harness.workflow,
    )
    with pytest.raises(ConfigurationError):
        harness.start.start(_command(expected_version=0))
    assert repo.get(SID).status is IntakeSessionStatus.DRAFT

    # Port 抛未知异常 → ConfigurationError，不透传
    harness.start = StartGenerationService(
        sessions=repo,
        input=_BadInput(_ai_input(), exc=True),  # type: ignore[arg-type]
        config=harness.config,
        workflow=harness.workflow,
    )
    with pytest.raises(ConfigurationError):
        harness.start.start(_command(expected_version=0))
    assert repo.get(SID).status is IntakeSessionStatus.DRAFT


def test_start_rejects_invalid_config_resolver_result() -> None:
    repo = _Repo()
    _draft_session(repo)
    harness = _Harness(
        repo,
        _FakeProvider(),
        _ai_input(),
        config=_FakeConfigResolver(fail="config"),
    )
    with pytest.raises(ConfigurationError):
        harness.start.start(_command(expected_version=0))
    assert repo.get(SID).status is IntakeSessionStatus.DRAFT

    harness2 = _Harness(
        repo,
        _FakeProvider(),
        _ai_input(),
        config=_FakeConfigResolver(fail="boom"),
    )
    with pytest.raises(ConfigurationError):
        harness2.start.start(_command(expected_version=0))
    assert repo.get(SID).status is IntakeSessionStatus.DRAFT


def test_start_cas_prevents_replay_overwrite_on_advanced_version() -> None:
    repo = _Repo()
    _draft_session(repo)
    harness = _Harness(repo, _FakeProvider(), _ai_input())
    # 第一次启动成功持久 AI_RUNNING（version 0 -> 1）。
    first = harness.start.start(_command(expected_version=0), at=T1)
    assert first.running_session.version == 1
    assert repo.get(SID).version == 1
    # 重放同一 command（expected_version=0 已过期）：在 input / config 之前即被
    # 版本门禁拒绝，不产生第二次 AI_RUNNING / 不覆盖已持久状态。
    input_before = len(harness.input.calls)
    with pytest.raises(ConflictError):
        harness.start.start(_command(expected_version=0))
    assert len(harness.input.calls) == input_before
    assert repo.get(SID).status is IntakeSessionStatus.AI_RUNNING
    assert repo.get(SID).version == 1


def test_command_and_job_are_redacted() -> None:
    cmd = _command()
    assert "<redacted>" in repr(cmd)
    assert "Zapatilla" not in repr(cmd)
    # IntakeAiInput repr 不含正文/媒体
    inp = _ai_input(context={"input_text": "SECRET-CONTENT"}, media=[_media()])
    assert "<redacted>" in repr(inp)
    assert "SECRET-CONTENT" not in repr(inp)


def test_job_repr_never_leaks_content_or_credentials() -> None:
    repo = _Repo()
    _draft_session(repo)
    cfg = _FakeConfigResolver(prompt="PRIVATE-PROMPT",
                              text_profile=_profile(credential_ref="cred-secret"))
    harness = _Harness(repo, _FakeProvider(), _ai_input(media=[_media()]), config=cfg)
    job = harness.start.start(_command(expected_version=0), at=T1)
    text = repr(job)
    assert "<redacted>" in text
    assert "PRIVATE-PROMPT" not in text
    assert "cred-secret" not in text
    # request / session repr 也脱敏
    assert "<redacted>" in repr(job.request)
    assert "<redacted>" in repr(job.running_session)


# ---------------------------------------------------------------------------
# CompleteGenerationService：后台单次 Provider / 失败保留旧稿 / 取消 / 迟到
# ---------------------------------------------------------------------------


def test_complete_success_single_provider_call_to_review() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    harness = _Harness(repo, provider, _ai_input(media=[_media()]))
    job = harness.start.start(_command(expected_version=0), at=T1)

    finished = harness.complete.complete(job, context=editor(), at=T2)
    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.version == 2
    assert finished.proposal is not None and finished.proposal.name_es == "Zapatilla deportiva"
    assert finished.proposal.ai_run_id == RUN
    assert len(provider.calls) == 1
    persisted = repo.get(SID)
    assert persisted is not None and persisted.status is IntakeSessionStatus.REVIEW


def test_complete_multiple_media_single_provider_call_preserves_order() -> None:
    repo = _Repo()
    _draft_session(repo)
    # 绑定两张输入媒体（hero/detail），确保媒体完整性门禁通过。
    proposal = ai_proposal(
        styles=[ai_style(variants=[ai_variant(detail_media_ids=["m_0002"])])]
    )
    provider = _FakeProvider(raw_text=json.dumps(proposal))
    media = [_media("m_0001"), _media("m_0002")]
    harness = _Harness(repo, provider, _ai_input(media=media))
    job = harness.start.start(_command(expected_version=0), at=T1)
    # 单次请求预算：2 张图 × 300 秒。
    assert job.timeout_seconds == 600.0

    finished = harness.complete.complete(job, context=editor(), at=T2)

    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.proposal is not None
    # 恰一次 Provider 调用，同一次请求携带全部媒体（原顺序、原 media_id）。
    assert len(provider.calls) == 1
    called, timeout = provider.calls[0]
    assert [item.media_id for item in called.media] == ["m_0001", "m_0002"]
    assert timeout == 600.0
    # 不再有逐图提取 / 无媒体汇总阶段。
    assert "逐图事实提取阶段" not in called.prompt
    assert "最终汇总阶段" not in called.prompt
    assert "image_observations" not in called.context
    assert [item.media_id for item in media] == ["m_0001", "m_0002"]


def test_complete_unbound_input_media_is_mapping_failure_and_keeps_draft() -> None:
    repo = _Repo()
    _review_session(repo)
    old_proposal = repo.get(SID).proposal
    # Proposal 只绑定 m_0001；输入 m_0002 既未绑定也未列入 unused。
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    harness = _Harness(
        repo, provider, _ai_input(media=[_media("m_0001"), _media("m_0002")])
    )
    job = harness.start.start(_command(expected_version=1), at=T1)

    finished = harness.complete.complete(job, context=editor(), at=T2)

    assert finished.status is IntakeSessionStatus.REVIEW
    assert finished.proposal is old_proposal
    assert finished.ai_run_audit is not None
    assert finished.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert "proposal_mapping_failed" in finished.ai_run_audit.errors
    assert len(provider.calls) == 1


def test_complete_uses_running_session_version_and_request() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    harness = _Harness(repo, provider, _ai_input())
    job = harness.start.start(_command(expected_version=0), at=T1)
    # job.request.run_id == running.ai_run_id（构造即校验）
    assert job.request.run_id == job.running_session.ai_run_id == RUN
    assert job.request.schema == INTAKE_PROPOSAL_SCHEMA
    finished = harness.complete.complete(job, context=editor())
    assert finished.proposal is not None
    assert len(provider.calls) == 1


def test_complete_provider_failure_keeps_old_draft() -> None:
    repo = _Repo()
    _review_session(repo)
    old_proposal = repo.get(SID).proposal
    provider = _FakeProvider(raw_text="not-json")  # AiService 失败
    harness = _Harness(repo, provider, _ai_input())
    job = harness.start.start(_command(expected_version=1), at=T1)

    finished = harness.complete.complete(job, context=editor(), at=T2)
    assert finished.status is IntakeSessionStatus.REVIEW  # 回到运行前状态
    assert finished.proposal is old_proposal  # 原稿保留
    assert finished.ai_run_audit is not None
    assert finished.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert len(provider.calls) == 1


def test_cancel_thin_forward_keeps_old_draft() -> None:
    repo = _Repo()
    _review_session(repo)
    old_proposal = repo.get(SID).proposal
    harness = _Harness(repo, _FakeProvider(), _ai_input())
    harness.start.start(_command(expected_version=1), at=T1)
    cancelled = harness.complete.cancel(
        session_id=SID, expected_version=2, context=editor(), run_id=RUN, at=T2,
    )
    assert cancelled.status is IntakeSessionStatus.REVIEW
    assert cancelled.proposal is old_proposal
    assert cancelled.ai_run_audit is not None
    assert cancelled.ai_run_audit.status is AiRunAuditStatus.CANCELLED


def test_late_complete_after_cancel_rejected_before_provider() -> None:
    repo = _Repo()
    _draft_session(repo)
    provider = _FakeProvider(raw_text=json.dumps(ai_proposal()))
    harness = _Harness(repo, provider, _ai_input())
    job = harness.start.start(_command(expected_version=0), at=T1)
    harness.complete.cancel(session_id=SID, expected_version=1,
                            context=editor(), run_id=RUN, at=T2)
    # 迟到 complete：job.running_session.version(1) 已过期 → B2 run/version CAS 拒绝
    with pytest.raises(ConflictError):
        harness.complete.complete(job, context=editor())
    assert provider.calls == []
    persisted = repo.get(SID)
    assert persisted is not None and persisted.status is IntakeSessionStatus.DRAFT


def test_cancel_viewer_rejected_and_no_state_change() -> None:
    repo = _Repo()
    _draft_session(repo)
    harness = _Harness(repo, _FakeProvider(), _ai_input())
    harness.start.start(_command(expected_version=0), at=T1)
    with pytest.raises(PermissionDeniedError):
        harness.complete.cancel(session_id=SID, expected_version=1,
                                context=viewer(), run_id=RUN)
    persisted = repo.get(SID)
    assert persisted is not None and persisted.status is IntakeSessionStatus.AI_RUNNING


def test_complete_requires_started_generation_job_and_context() -> None:
    harness = _Harness(_Repo(), _FakeProvider(), _ai_input())
    with pytest.raises(InvalidArgumentError):
        harness.complete.complete("not-a-job", context=editor())  # type: ignore[arg-type]


def test_repo_is_runtime_protocol_and_surfaces_version_semantics() -> None:
    # 仅做探针：IntakeSessionRepository 为 runtime_checkable，fake 可被 isinstance 通过
    repo = _Repo()
    assert isinstance(repo, IntakeSessionRepository)
