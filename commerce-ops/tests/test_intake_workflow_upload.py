"""S3-04B1 上传 + 创建 Intake Session 用例测试（纯 Application，无 IO）。

覆盖（任务合同验收标准）：
- Viewer 拒绝写入（capability PRODUCT_WRITE 在任何 IO / Port 调用前判定）；
- 空输入（无自然语言且无上传）阻断；全部拒绝且无文本阻断；逐项拒绝仍随结果
  返回；
- 混合通过/拒绝、合格媒体或自然语言任一存在即可创建；manifest 为 strict JSON
  object（UTF-8/顶层 object/无重复键/拒绝 float·NaN·Infinity），且跨包回归直接
  接受 product-ingest ``ManifestDocument.to_json_bytes()`` 的权威确定性输出并
  逐字节原样保存；MediaFact 唯一且与 accepted 结果一致；
- 非法 Port 结果（非 PreparedUpload / 损坏 manifest / 重复 media_id / 未知
  file_ref）在任何持久化前失败；
- 重复 Session 不覆盖、不清理（零额外写入）；成功路径 Repository create 恰一次、
  upload port 只调用一次；
- 错误与 repr 不回显正文、文件名或 bytes。

只使用 tmp/fake（内存替身），不触碰任何数据根 / 敏感路径。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)

from commerce_ops.application.intake.compile import MediaFact
from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.contracts import (
    AiRunAudit,
    AiRunAuditStatus,
    DraftStyle,
    DraftVariant,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDraft,
)
from commerce_ops.application.intake.workflow_upload import (
    AcceptedUpload,
    AppendMediaCommand,
    IntakeMediaUploadService,
    CreateIntakeCommand,
    CreateIntakeResult,
    DuplicateUpload,
    IntakeSessionCreationService,
    PreparedUpload,
    RejectedUpload,
    UploadFileInput,
    UploadIssueCode,
    UploadWarning,
)

from product_ingest import (
    ControlledMediaEntry,
    ExactDuplicateRecord,
    ManifestDocument,
    NearDuplicateWarning,
)


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_bytes(**accepted: object) -> bytes:
    payload = {"schema": "intake.upload.manifest.v1", "accepted": dict(accepted)}
    return canon(payload).encode("utf-8")


def _sha256_hex(byte: str) -> str:
    return byte * 64


def _real_product_ingest_manifest_bytes() -> bytes:
    """含媒体 + 完全重复 + 近似重复(hamming_distance 整数) 的真实 manifest。"""
    m1 = "m_" + _sha256_hex("a")
    m2 = "m_" + _sha256_hex("b")
    media = (
        ControlledMediaEntry(
            index=0, media_id=m1, original_path="hero.jpg",
            staging_relative_path="media/" + m1 + ".jpg",
            detected_mime="image/jpeg", width=1000, height=1500,
            raw_sha256=_sha256_hex("1"), normalized_sha256=_sha256_hex("2"),
        ),
        ControlledMediaEntry(
            index=1, media_id=m2, original_path="detail.jpg",
            staging_relative_path="media/" + m2 + ".jpg",
            detected_mime="image/jpeg", width=900, height=1200,
            raw_sha256=_sha256_hex("3"), normalized_sha256=_sha256_hex("4"),
        ),
    )
    exact = (ExactDuplicateRecord(
        kept_media_id=m1, kept_original_path="hero.jpg",
        duplicate_original_paths=("hero-copy.jpg",)),)
    near = (NearDuplicateWarning(
        left_media_id=m1, right_media_id=m2, hamming_distance=3),)
    return ManifestDocument(
        media=media, exact_duplicates=exact, near_duplicates=near,
    ).to_json_bytes()


def sha_of(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def media_fact(
    media_id: str,
    *,
    seed: str | None = None,
    filename: str = "hero.jpg",
    fmt: str = "jpeg",
    width: int = 1000,
    height: int = 1500,
) -> MediaFact:
    return MediaFact(
        media_id=media_id,
        sha256=sha_of(seed if seed is not None else media_id),
        filename=filename,
        image_format=fmt,
        width=width,
        height=height,
    )


def editor_context(*, actor: str = "alice") -> ExecutionContext:
    caps = ["read", "product.write", "ai.invoke", "pricing.write", "channel.sync"]
    return ExecutionContext(
        actor=actor, source=Source.WEB, capabilities=caps,
        request_id="req-0001", idempotency_key="ik-0001",
    )


def viewer_context() -> ExecutionContext:
    # 未显式提供 capabilities → fail-closed 取 viewer 能力集（无 product.write）。
    return ExecutionContext(actor="bob", source=Source.WEB)


def upload_input(
    file_ref: str,
    content: bytes = b"image-bytes",
    *,
    client_filename: str = "foto.jpg",
    declared_mime: str = "image/jpeg",
) -> UploadFileInput:
    return UploadFileInput(
        file_ref=file_ref,
        client_filename=client_filename,
        declared_mime=declared_mime,
        content=content,
    )


def duplicate(file_ref: str, media_id: str) -> DuplicateUpload:
    return DuplicateUpload(file_ref=file_ref, media_id=media_id)


def warning(left: str, right: str, distance: object) -> UploadWarning:
    return UploadWarning(left_media_id=left, right_media_id=right, distance=distance)


def make_command(
    *,
    session_id: str = "isn-9001",
    natural_language: object = None,
    uploads: tuple[UploadFileInput, ...] = (),
    context: ExecutionContext | None = None,
) -> CreateIntakeCommand:
    return CreateIntakeCommand(
        session_id=session_id,
        natural_language=natural_language,
        uploads=uploads,
        context=context if context is not None else editor_context(),
    )


def accepted(file_ref: str, media_id: str) -> AcceptedUpload:
    return AcceptedUpload(file_ref=file_ref, fact=media_fact(media_id, seed=media_id))


def rejected(file_ref: str, *codes: UploadIssueCode) -> RejectedUpload:
    return RejectedUpload(file_ref=file_ref, issues=codes or (UploadIssueCode.DECODE_FAILED,))


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class _Sessions:
    """内存 IntakeSessionRepository 替身：记录 create/get/save 调用。"""

    def __init__(self) -> None:
        self.data: dict[str, object] = {}
        self.create_count = 0
        self.save_count = 0
        self.get_count = 0

    def create(self, session) -> None:  # noqa: ANN001
        self.create_count += 1
        if session.session_id in self.data:
            raise ConflictError(
                "duplicate session", details={"reason": "duplicate_session"})
        self.data[session.session_id] = session

    def get(self, session_id):  # noqa: ANN001
        self.get_count += 1
        return self.data.get(session_id)

    def save(self, *args, **kwargs):  # noqa: ANN001,ANN002,ANN003
        self.save_count += 1

    def get_by_mutation_id(self, mutation_id):  # noqa: ANN001
        return None


class _Upload:
    """IntakeUploadPort 替身：脚本化结果/异常，并记录每次调用。"""

    def __init__(self, result: object = None, exc: Exception | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[tuple[str, tuple[UploadFileInput, ...]]] = []

    def upload(self, session_id: str, uploads: tuple[UploadFileInput, ...]):
        self.calls.append((session_id, uploads))
        if self.exc is not None:
            raise self.exc
        if self.result is None:
            raise AssertionError("upload fake was not scripted")
        return self.result


class _AppendSessions(_Sessions):
    def save(self, session, expected_version):  # noqa: ANN001
        self.save_count += 1
        assert expected_version + 1 == session.version
        self.data[session.session_id] = session


class _AppendUpload:
    def __init__(self, result: PreparedUpload) -> None:
        self.result = result
        self.calls: list[tuple[str, tuple[UploadFileInput, ...]]] = []

    def append(self, session_id: str, uploads: tuple[UploadFileInput, ...]) -> PreparedUpload:
        self.calls.append((session_id, uploads))
        return self.result


_PROFILE_SUMMARY = canon({
    "profile_key": "intake_classify",
    "task_type": "classify",
    "provider_kind": "test",
    "base_url": "http://127.0.0.1:1234/v1",
    "model": "test-model",
    "prompt_version": "v1",
    "schema_version": "v1",
    "capabilities": ["text", "vision"],
})
_T0 = datetime(2026, 9, 21, 9, 0, tzinfo=timezone.utc)
_T1 = datetime(2026, 9, 21, 9, 1, tzinfo=timezone.utc)


def _append_review_session(*, status: IntakeSessionStatus = IntakeSessionStatus.REVIEW) -> IntakeSession:
    proposal = ProposalDraft(
        ai_run_id="run-upload",
        product_type_key="apparel",
        adapter_version="v1",
        product_key_candidate="camiseta-roja",
        name_es="Camiseta roja",
        styles=(DraftStyle("style-1", "Rojo", variants=(DraftVariant("variant-1", "Rojo / M"),)),),
    )
    audit = AiRunAudit(
        run_id="run-upload",
        profile_summary=_PROFILE_SUMMARY,
        status=AiRunAuditStatus.SUCCESS,
        started_at=_T0,
        finished_at=_T1,
    )
    session = IntakeSession(
        session_id="append-session",
        created_by="alice",
        input_manifest_json=b'{"schema":"intake.upload.manifest.v1"}',
        status=IntakeSessionStatus.REVIEW,
        version=2,
        proposal=proposal,
        proposal_ai_run_audit=audit,
        created_at=_T0,
        updated_at=_T1,
    )
    if status is IntakeSessionStatus.REVIEW:
        return session
    if status is IntakeSessionStatus.AI_RUNNING:
        return review_mod.start_ai_run(
            session, run_id="run-running", profile_summary=_PROFILE_SUMMARY, at=_T1
        )
    applying = review_mod.begin_apply(
        session,
        mutation_id="mutation-upload",
        idempotency_key="idem-upload",
        product_key="camiseta-roja",
        revision_id="revision-upload",
        hero_version_id="hero-upload",
        apply_plan_sha256="a" * 64,
        at=_T1,
    )
    return review_mod.mark_applied(
        applying, product_key="camiseta-roja", revision_id="revision-upload", at=_T1
    )


def service(sessions: _Sessions | None = None, upload: _Upload | None = None):
    return IntakeSessionCreationService(
        sessions=sessions if sessions is not None else _Sessions(),
        upload=upload if upload is not None else _Upload(),
    )


# ---------------------------------------------------------------------------
# 门禁：Viewer / 空输入 / 重复
# ---------------------------------------------------------------------------


def test_viewer_is_rejected_before_any_io() -> None:
    sessions = _Sessions()
    uploader = _Upload()
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    command = make_command(
        natural_language="Camiseta roja",
        uploads=(upload_input("f1"),),
        context=viewer_context(),
    )
    with pytest.raises(PermissionDeniedError) as exc:
        svc.create(command)
    assert exc.value.details["reason"] == "product_write_required"
    assert uploader.calls == []
    assert sessions.create_count == 0
    assert sessions.get_count == 0


def test_append_without_variant_persists_manifest_and_unused_media() -> None:
    sessions = _AppendSessions()
    session = _append_review_session()
    sessions.data[session.session_id] = session
    manifest = manifest_bytes(m_new={"sha256": _sha256_hex("c")})
    uploader = _AppendUpload(
        PreparedUpload(manifest_json=manifest, accepted=(accepted("f-new", "m-new"),))
    )
    service = IntakeMediaUploadService(sessions=sessions, upload=uploader)
    result = service.upload(AppendMediaCommand(
        session_id=session.session_id,
        expected_version=session.version,
        variant_id=None,
        uploads=(upload_input("f-new"),),
        context=editor_context(),
    ))
    assert len(uploader.calls) == 1
    assert result.session.input_manifest_json == manifest
    assert result.session.proposal is not None
    assert result.session.proposal.unused_media_ids == ("m-new",)
    assert sessions.data[session.session_id].input_manifest_json == manifest


@pytest.mark.parametrize("status", [IntakeSessionStatus.AI_RUNNING, IntakeSessionStatus.APPLIED])
def test_append_rejects_non_editable_status_before_upload_port(status: IntakeSessionStatus) -> None:
    sessions = _AppendSessions()
    session = _append_review_session(status=status)
    sessions.data[session.session_id] = session
    uploader = _AppendUpload(
        PreparedUpload(manifest_json=manifest_bytes(), accepted=(accepted("f", "m"),))
    )
    service = IntakeMediaUploadService(sessions=sessions, upload=uploader)
    with pytest.raises(InvalidStateError) as exc:
        service.upload(AppendMediaCommand(
            session_id=session.session_id,
            expected_version=session.version,
            variant_id=None,
            uploads=(upload_input("f"),),
            context=editor_context(),
        ))
    assert exc.value.details["reason"] == "invalid_status"
    assert uploader.calls == []


def test_empty_input_is_blocked_before_any_io() -> None:
    sessions = _Sessions()
    uploader = _Upload()
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    command = make_command(natural_language=None, uploads=())
    with pytest.raises(InvalidArgumentError) as exc:
        svc.create(command)
    assert exc.value.details["reason"] == "empty_input"
    assert uploader.calls == []
    assert sessions.create_count == 0
    assert sessions.get_count == 0


def test_duplicate_session_is_not_overwritten_and_adds_no_writes() -> None:
    sessions = _Sessions()
    uploader = _Upload()
    # 预置同名 DRAFT Session，模拟既有会话。
    existing = review_mod.create_intake_session(
        session_id="isn-9001", created_by="carol",
        input_manifest_json=manifest_bytes(),
        input_text="existent",
    )
    sessions.create(existing)
    sessions.create_count = 0
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    command = make_command(
        natural_language="Camiseta roja",
        uploads=(upload_input("f1"),),
    )
    with pytest.raises(ConflictError) as exc:
        svc.create(command)
    assert exc.value.details["reason"] == "duplicate_session"
    # 零额外写入：不调用 upload port、不再次 create、不 save。
    assert uploader.calls == []
    assert sessions.create_count == 0
    assert sessions.save_count == 0
    assert sessions.data["isn-9001"] is existing


# ---------------------------------------------------------------------------
# 正常创建：混合通过/拒绝
# ---------------------------------------------------------------------------


def test_mixed_pass_reject_creates_draft_and_returns_per_file_results() -> None:
    sessions = _Sessions()
    prep = PreparedUpload(
        manifest_json=manifest_bytes(m1="a" * 64, m2="b" * 64),
        accepted=(accepted("f1", "m1"), accepted("f2", "m2")),
        rejected=(rejected("f3", UploadIssueCode.DECODE_FAILED),),
    )
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    natural = "   Camiseta roja manga corta  "
    command = make_command(
        natural_language=natural,
        uploads=(upload_input("f1"), upload_input("f2"), upload_input("f3")),
    )
    result = svc.create(command)

    # upload port 只调用一次，并携带 session_id 与本次 uploads。
    assert len(uploader.calls) == 1
    call_session, call_uploads = uploader.calls[0]
    assert call_session == "isn-9001"
    assert [u.file_ref for u in call_uploads] == ["f1", "f2", "f3"]

    # Repository.create 恰一次；无 save / 额外写入。
    assert sessions.create_count == 1
    assert sessions.save_count == 0

    created = sessions.data["isn-9001"]
    assert created.session_id == "isn-9001"
    assert created.status.value == "draft"
    assert created.version == 0
    assert created.input_manifest_json == prep.manifest_json
    assert created.input_text == "Camiseta roja manga corta"  # trimmed

    # 结果携带逐文件结果（逐项拒绝随结果返回）。
    assert result.session_id == "isn-9001"
    assert result.status.value == "created"
    assert [a.file_ref for a in result.accepted] == ["f1", "f2"]
    assert result.rejected[0].file_ref == "f3"
    assert result.rejected[0].issues == (UploadIssueCode.DECODE_FAILED,)


def test_manifest_is_canonical_object_and_facts_unique() -> None:
    prep = PreparedUpload(
        manifest_json=manifest_bytes(m1="a" * 64, m2="b" * 64),
        accepted=(accepted("f1", "m1"), accepted("f2", "m2")),
        rejected=(),
    )
    parsed = json.loads(prep.manifest_json.decode("utf-8"))
    assert isinstance(parsed, dict)
    # canonical 形式：重编码（排序、无空白）应逐字节等于原样。
    assert canon(parsed).encode("utf-8") == prep.manifest_json
    assert prep.manifest_json.startswith(b"{") and prep.manifest_json.endswith(b"}")
    # media_facts 唯一且与 accepted 结果一致。
    facts = prep.media_facts
    assert [f.media_id for f in facts] == ["m1", "m2"]
    assert len({f.media_id for f in facts}) == len(facts)
    assert [a.fact for a in prep.accepted] == list(facts)


def test_natural_language_only_creates_with_empty_accepted() -> None:
    sessions = _Sessions()
    prep = PreparedUpload(
        manifest_json=manifest_bytes(), accepted=(), rejected=())
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    result = svc.create(make_command(natural_language="Solo descripción"))
    assert sessions.create_count == 1
    assert sessions.data["isn-9001"].status.value == "draft"
    assert result.accepted == ()
    assert result.rejected == ()


def test_all_rejected_with_text_still_creates() -> None:
    sessions = _Sessions()
    prep = PreparedUpload(
        manifest_json=manifest_bytes(),
        accepted=(),
        rejected=(rejected("f1", UploadIssueCode.DECODE_FAILED),
                  rejected("f2", UploadIssueCode.DIMENSIONS_TOO_SMALL)),
    )
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    result = svc.create(make_command(
        natural_language="Texto sin imagen",
        uploads=(upload_input("f1"), upload_input("f2"))))
    assert sessions.create_count == 1
    # 逐项拒绝仍随结果返回。
    assert len(result.rejected) == 2
    assert sessions.data["isn-9001"].input_manifest_json == prep.manifest_json


def test_all_rejected_without_text_is_blocked_without_creation() -> None:
    sessions = _Sessions()
    prep = PreparedUpload(
        manifest_json=manifest_bytes(),
        accepted=(),
        rejected=(rejected("f1", UploadIssueCode.DECODE_FAILED),),
    )
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    command = make_command(
        natural_language=None, uploads=(upload_input("f1"),))
    with pytest.raises(InvalidArgumentError) as exc:
        svc.create(command)
    assert exc.value.details["reason"] == "all_rejected_no_text"
    # upload port 仍被调用一次（执行门禁），但绝不 create（无 Repository 写入）。
    assert len(uploader.calls) == 1
    assert sessions.create_count == 0


# ---------------------------------------------------------------------------
# 非法 Port 结果（任何持久化前失败）
# ---------------------------------------------------------------------------


def test_port_returning_non_prepared_upload_is_rejected() -> None:
    sessions = _Sessions()
    uploader = _Upload(result=object())  # 非 PreparedUpload
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    with pytest.raises(ConfigurationError) as exc:
        svc.create(make_command(natural_language="Hola",
                                uploads=(upload_input("f1"),)))
    assert exc.value.details["reason"] == "upload_result_invalid"
    assert sessions.create_count == 0


def test_port_referencing_unsubmitted_file_is_rejected() -> None:
    sessions = _Sessions()
    prep = PreparedUpload(
        manifest_json=manifest_bytes(m1="a" * 64),
        accepted=(accepted("ghost", "m1"),),  # file_ref 未提交
        rejected=(),
    )
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    with pytest.raises(ConfigurationError) as exc:
        svc.create(make_command(natural_language="Hola",
                                uploads=(upload_input("f1"),)))
    assert exc.value.details["reason"] == "upload_result_invalid"
    assert sessions.create_count == 0


def test_port_raising_is_wrapped_into_configuration_error() -> None:
    sessions = _Sessions()
    uploader = _Upload(exc=RuntimeError("boom"))
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    with pytest.raises(ConfigurationError) as exc:
        svc.create(make_command(natural_language="Hola",
                                uploads=(upload_input("f1"),)))
    assert exc.value.details["reason"] == "upload_result_invalid"
    assert sessions.create_count == 0


def test_prepared_upload_accepts_non_sorted_pretty_strict_object() -> None:
    # 不再强制“键按码点排序 + 紧凑”格式：任何 strict JSON object（含多行、未排序）
    # 都逐字节原样接受；接近 product-ingest 的 indent=2 权威输出形态。
    unsorted = b'{"b":1,"a":2}'
    pretty = (
        b'{\n  "schema_version": 1,\n  "media": [],\n  "notes": "a"\n}\n'
    )
    prep = PreparedUpload(manifest_json=unsorted, accepted=(), rejected=())
    assert prep.manifest_json == unsorted
    prep2 = PreparedUpload(manifest_json=pretty, accepted=(), rejected=())
    assert prep2.manifest_json == pretty


def test_prepared_upload_rejects_non_object_manifest() -> None:
    for raw in (b"[]", b"null", b'"a string"', b"123"):
        with pytest.raises(ConfigurationError):
            PreparedUpload(manifest_json=raw, accepted=(), rejected=())


def test_prepared_upload_rejects_float_nan_infinity_manifest() -> None:
    for raw in (b'{"x":1.5}', b'{"x":NaN}', b'{"x":Infinity}',
                b'{"x":-Infinity}', b'{"x":1e2}'):
        with pytest.raises(ConfigurationError):
            PreparedUpload(manifest_json=raw, accepted=(), rejected=())


def test_prepared_upload_rejects_duplicate_key_manifest() -> None:
    with pytest.raises(ConfigurationError):
        PreparedUpload(manifest_json=b'{"a":1,"a":2}', accepted=(), rejected=())


def test_prepared_upload_rejects_invalid_utf8_or_broken_json_manifest() -> None:
    for raw in (b'{"a":"\xff\xfe"}', b'{"a":', b'not-json', b'{"a":1,}'):
        with pytest.raises(ConfigurationError):
            PreparedUpload(manifest_json=raw, accepted=(), rejected=())


# ---------------------------------------------------------------------------
# 跨包回归：product-ingest 权威 manifest 原样保存
# ---------------------------------------------------------------------------


def test_prepared_upload_accepts_empty_product_ingest_manifest_bytes() -> None:
    payload = ManifestDocument().to_json_bytes()
    assert isinstance(payload, bytes)
    prep = PreparedUpload(manifest_json=payload, accepted=(), rejected=())
    # 权威输出逐字节原样保存（本层不重编码 / 不排序）。
    assert prep.manifest_json == payload
    assert json.loads(payload.decode("utf-8"))["manifest_kind"] == (
        "product_ingest.intake.v1")


def test_service_persists_product_ingest_manifest_with_media_byte_for_byte() -> None:
    payload = _real_product_ingest_manifest_bytes()
    sessions = _Sessions()
    prep = PreparedUpload(manifest_json=payload, accepted=(), rejected=())
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    result = svc.create(make_command(natural_language="Texto", uploads=()))
    assert sessions.create_count == 1
    assert sessions.data["isn-9001"].input_manifest_json == payload
    assert prep.manifest_json == payload
    assert result.accepted == ()


def test_prepared_upload_rejects_duplicate_media_id() -> None:
    with pytest.raises(ConfigurationError) as exc:
        PreparedUpload(
            manifest_json=manifest_bytes(m1="a" * 64),
            accepted=(accepted("f1", "m1"), accepted("f2", "m1")),
            rejected=(),
        )
    assert exc.value.details["reason"] == "prepared_upload_invalid"


def test_prepared_upload_rejects_duplicate_file_ref_across_outcomes() -> None:
    with pytest.raises(ConfigurationError) as exc:
        PreparedUpload(
            manifest_json=manifest_bytes(m1="a" * 64),
            accepted=(accepted("f1", "m1"),),
            rejected=(rejected("f1"),),
        )
    assert exc.value.details["reason"] == "prepared_upload_invalid"


def test_accepted_upload_rejects_decode_failed_media() -> None:
    bad = MediaFact(media_id="m9", sha256=sha_of("m9"),
                    decode_failed=True)
    with pytest.raises(InvalidArgumentError):
        AcceptedUpload(file_ref="f1", fact=bad)


def test_rejected_upload_requires_at_least_one_issue() -> None:
    with pytest.raises(InvalidArgumentError):
        RejectedUpload(file_ref="f1", issues=())


def test_upload_issue_code_exposes_new_batch_and_processing_codes() -> None:
    # 稳定机器 token（适配需区分“总字节超限”与“内部处理失败”）。
    assert UploadIssueCode.BATCH_TOO_LARGE.value == "batch_too_large"
    assert UploadIssueCode.PROCESSING_FAILED.value == "processing_failed"
    assert UploadIssueCode.TOO_MANY_FILES.value == "too_many_files"
    assert UploadIssueCode.TOO_LARGE.value == "too_large"


def test_rejected_upload_carries_batch_and_processing_codes() -> None:
    rej = RejectedUpload(
        file_ref="f1",
        issues=(UploadIssueCode.BATCH_TOO_LARGE, UploadIssueCode.PROCESSING_FAILED),
    )
    assert rej.issues == (
        UploadIssueCode.BATCH_TOO_LARGE, UploadIssueCode.PROCESSING_FAILED)
    assert rej.file_ref == "f1"
    # repr 仍不回显内容。
    assert "batch_too_large" not in repr(rej)


def test_command_rejects_duplicate_file_ref() -> None:
    with pytest.raises(InvalidArgumentError):
        make_command(natural_language="Hola",
                     uploads=(upload_input("f1"), upload_input("f1")))


# ---------------------------------------------------------------------------
# repr / 错误不回显正文、文件名或 bytes
# ---------------------------------------------------------------------------


def test_repr_does_not_leak_content_filename_or_bytes() -> None:
    upload = UploadFileInput(file_ref="f1", client_filename="secret.jpg",
                             declared_mime="image/jpeg", content=b"secret-image-bytes")
    cmd = make_command(natural_language="secreto de negocio",
                       uploads=(upload,))
    acc = accepted("f1", "m1")
    rej = rejected("f2", UploadIssueCode.DECODE_FAILED)
    prep = PreparedUpload(manifest_json=manifest_bytes(m1="a" * 64),
                          accepted=(acc,), rejected=(rej,))
    result = CreateIntakeResult(session_id="isn-9001",
                                accepted=(acc,), rejected=(rej,))
    dup = duplicate("f3", "m1")
    warn = warning("m1", "m2", 4)
    for value in (upload, cmd, acc, rej, dup, warn, prep, result):
        text = repr(value)
        assert "<redacted>" in text
        assert "secret-image-bytes" not in text
        assert "secreto de negocio" not in text
        assert "secret.jpg" not in text
        assert "hero.jpg" not in text


def test_error_messages_do_not_leak_body_or_file_name() -> None:
    sessions = _Sessions()
    prep = PreparedUpload(
        manifest_json=manifest_bytes(),
        accepted=(),
        rejected=(rejected("confidential_file.jpg", UploadIssueCode.DECODE_FAILED),),
    )
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    command = make_command(
        natural_language=None,
        uploads=(upload_input("confidential_file.jpg"),),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        svc.create(command)
    text = str(exc.value)
    assert "confidential_file.jpg" not in text
    assert "confidential" not in text


# ---------------------------------------------------------------------------
# 元数据形状（client_filename / declared_mime）
# ---------------------------------------------------------------------------


def test_upload_input_carries_client_metadata_and_trims() -> None:
    upload = upload_input(
        "f1",
        client_filename="  Mi-Foto.jpg  ",
        declared_mime=" image/jpeg ",
    )
    assert upload.client_filename == "Mi-Foto.jpg"
    assert upload.declared_mime == "image/jpeg"


def test_upload_input_rejects_empty_or_invalid_client_filename() -> None:
    for bad in ("", "   ", "a/b.jpg", "a\\b.jpg", "na\x00me.jpg", "\x1b.jpg"):
        with pytest.raises(InvalidArgumentError) as exc:
            upload_input("f1", client_filename=bad)
        assert exc.value.details["field"] == "client_filename"
        assert exc.value.details["reason"] in ("empty", "invalid_filename")


def test_upload_input_rejects_non_string_filename() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        UploadFileInput(file_ref="f1", client_filename=123,
                        declared_mime="image/jpeg", content=b"x")
    assert exc.value.details["field"] == "client_filename"


def test_upload_input_enforces_utf8_byte_length_boundary_ascii() -> None:
    # ASCII：180 bytes 恰好通过，181 bytes 拒绝；公开错误不回显超长值。
    ok = "a" * 180
    assert upload_input("f1", client_filename=ok).client_filename == ok
    too_long = "a" * 181
    with pytest.raises(InvalidArgumentError) as exc:
        upload_input("f1", client_filename=too_long)
    assert exc.value.details["field"] == "client_filename"
    assert exc.value.details["reason"] == "filename_too_long"
    assert too_long not in str(exc.value)


def test_upload_input_enforces_utf8_byte_length_boundary_multibyte() -> None:
    # “中” UTF-8 占 3 bytes：60 字 = 180 bytes 通过，61 字 = 183 bytes 拒绝。
    ok = "中" * 60
    assert len(ok.encode("utf-8")) == 180
    assert upload_input("f1", client_filename=ok).client_filename == ok
    too_long = "中" * 61
    assert len(too_long.encode("utf-8")) == 183
    with pytest.raises(InvalidArgumentError) as exc:
        upload_input("f1", client_filename=too_long)
    assert exc.value.details["reason"] == "filename_too_long"
    # repr / 错误不回显多字节超长名。
    assert too_long not in str(exc.value)


def test_upload_input_utf8_boundary_mixed_ascii_and_multibyte() -> None:
    # 混合 ASCII + 多字节：按 UTF-8 字节（非字符）计，恰 180 bytes 通过。
    ok = "x" * 30 + "中" * 50  # 30B + 150B = 180B（80 字符）
    assert len(ok.encode("utf-8")) == 180
    assert upload_input("f1", client_filename=ok).client_filename == ok
    over = ok + "x"  # 181B
    assert len(over.encode("utf-8")) == 181
    with pytest.raises(InvalidArgumentError):
        upload_input("f1", client_filename=over)


def test_upload_input_rejects_invalid_declared_mime_shape() -> None:
    for bad in ("", "  ", "image", "image/", "/jpeg", "image/je pg",
                "image\t/jpeg", 123, None):
        with pytest.raises(InvalidArgumentError) as exc:
            upload_input("f1", declared_mime=bad)
        assert exc.value.details["field"] == "declared_mime"


def test_upload_input_accepts_common_mime_shapes() -> None:
    for mime in ("image/jpeg", "image/png", "application/octet-stream",
                 "image/webp"):
        assert upload_input("f1", declared_mime=mime).declared_mime == mime


def test_invalid_metadata_error_does_not_leak_value() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        upload_input("f1", client_filename="  /etc/passwd  ")
    text = str(exc.value)
    assert "/etc/passwd" not in text
    assert exc.value.details["reason"] == "invalid_filename"


# ---------------------------------------------------------------------------
# warnings / duplicates 自洽与返回
# ---------------------------------------------------------------------------


def test_warning_requires_distinct_media_and_nonnegative_integer_distance() -> None:
    with pytest.raises(InvalidArgumentError):
        warning("m1", "m1", 1)  # left == right
    with pytest.raises(InvalidArgumentError):
        warning("m1", "m2", -1)
    with pytest.raises(InvalidArgumentError):
        warning("m1", "m2", float("nan"))
    with pytest.raises(InvalidArgumentError):
        warning("m1", "m2", float("inf"))
    with pytest.raises(InvalidArgumentError):
        warning("m1", "m2", 1.0)  # float 拒绝（hamming_distance 是整数）
    with pytest.raises(InvalidArgumentError):
        warning("m1", "m2", 0.35)
    with pytest.raises(InvalidArgumentError):
        warning("m1", "m2", True)  # bool 拒绝
    # 非负整数合法。
    assert warning("m1", "m2", 0).distance == 0
    assert warning("m1", "m2", 3).distance == 3


def test_warning_distance_field_is_typed_int() -> None:
    w = warning("m1", "m2", 2)
    assert type(w.distance) is int
    assert isinstance(w.distance, int) and not isinstance(w.distance, bool)


def test_warning_and_duplicate_must_reference_accepted_media() -> None:
    accepted_m1 = accepted("f1", "m1")
    with pytest.raises(ConfigurationError):
        PreparedUpload(manifest_json=manifest_bytes(m1="a" * 64),
                       accepted=(accepted_m1,),
                       warnings=(warning("m1", "ghost", 2),))
    with pytest.raises(ConfigurationError):
        PreparedUpload(manifest_json=manifest_bytes(m1="a" * 64),
                       accepted=(accepted_m1,),
                       duplicates=(duplicate("f2", "ghost"),))


def test_prepared_upload_exposes_self_consistent_warnings() -> None:
    prep = PreparedUpload(
        manifest_json=manifest_bytes(m1="a" * 64, m2="b" * 64),
        accepted=(accepted("f1", "m1"), accepted("f2", "m2")),
        warnings=(warning("m1", "m2", 4),),
    )
    assert len(prep.warnings) == 1
    w = prep.warnings[0]
    assert {w.left_media_id, w.right_media_id} == {"m1", "m2"}
    assert w.distance == 4


def test_exact_duplicate_input_keeps_file_ref_via_result() -> None:
    sessions = _Sessions()
    prep = PreparedUpload(
        manifest_json=manifest_bytes(m1="a" * 64),
        accepted=(accepted("f1", "m1"),),
        duplicates=(duplicate("f2", "m1"),),
    )
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    result = svc.create(make_command(
        natural_language=None,
        uploads=(upload_input("f1", b"same"), upload_input("f2", b"same")),
    ))
    # file_ref 不凭空丢失：f2 以完全重复结果返回并归入 m1。
    assert [d.file_ref for d in result.duplicates] == ["f2"]
    assert result.duplicates[0].media_id == "m1"
    assert [a.file_ref for a in result.accepted] == ["f1"]


def test_port_must_cover_every_submitted_file() -> None:
    sessions = _Sessions()
    # Port 遗漏了一个已提交文件（f2 无结果）→ 违约。
    prep = PreparedUpload(manifest_json=manifest_bytes(m1="a" * 64),
                          accepted=(accepted("f1", "m1"),))
    uploader = _Upload(result=prep)
    svc = IntakeSessionCreationService(sessions=sessions, upload=uploader)
    with pytest.raises(ConfigurationError) as exc:
        svc.create(make_command(
            natural_language="Hola",
            uploads=(upload_input("f1"), upload_input("f2")),
        ))
    assert exc.value.details["reason"] == "upload_result_invalid"
    assert sessions.create_count == 0
