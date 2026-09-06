"""S3-04B1 上传 + 创建 Intake Session 用例测试（纯 Application，无 IO）。

覆盖（任务合同验收标准）：
- Viewer 拒绝写入（capability PRODUCT_WRITE 在任何 IO / Port 调用前判定）；
- 空输入（无自然语言且无上传）阻断；全部拒绝且无文本阻断；逐项拒绝仍随结果
  返回；
- 混合通过/拒绝、合格媒体或自然语言任一存在即可创建；成功必须为 canonical
  JSON object manifest，MediaFact 唯一且与 accepted 结果一致；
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

import pytest

from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    PermissionDeniedError,
)

from commerce_ops.application.intake.compile import MediaFact
from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.workflow_upload import (
    AcceptedUpload,
    CreateIntakeCommand,
    CreateIntakeResult,
    IntakeSessionCreationService,
    PreparedUpload,
    RejectedUpload,
    UploadFileInput,
    UploadIssueCode,
)


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_bytes(**accepted: object) -> bytes:
    payload = {"schema": "intake.upload.manifest.v1", "accepted": dict(accepted)}
    return canon(payload).encode("utf-8")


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


def upload_input(file_ref: str, content: bytes = b"image-bytes") -> UploadFileInput:
    return UploadFileInput(file_ref=file_ref, content=content)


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


def test_prepared_upload_rejects_non_canonical_manifest() -> None:
    with pytest.raises(ConfigurationError) as exc:
        PreparedUpload(
            manifest_json=b'{"b":1,"a":2}', accepted=(), rejected=())
    assert exc.value.details["reason"] == "manifest_invalid"


def test_prepared_upload_rejects_non_object_or_float_manifest() -> None:
    with pytest.raises(ConfigurationError):
        PreparedUpload(manifest_json=b"[]", accepted=(), rejected=())
    with pytest.raises(ConfigurationError):
        PreparedUpload(manifest_json=b'{"x":1.5}', accepted=(), rejected=())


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


def test_command_rejects_duplicate_file_ref() -> None:
    with pytest.raises(InvalidArgumentError):
        make_command(natural_language="Hola",
                     uploads=(upload_input("f1"), upload_input("f1")))


# ---------------------------------------------------------------------------
# repr / 错误不回显正文、文件名或 bytes
# ---------------------------------------------------------------------------


def test_repr_does_not_leak_content_filename_or_bytes() -> None:
    upload = UploadFileInput(file_ref="f1", content=b"secret-image-bytes")
    cmd = make_command(natural_language="secreto de negocio",
                       uploads=(upload,))
    acc = accepted("f1", "m1")
    rej = rejected("f2", UploadIssueCode.DECODE_FAILED)
    prep = PreparedUpload(manifest_json=manifest_bytes(m1="a" * 64),
                          accepted=(acc,), rejected=(rej,))
    result = CreateIntakeResult(session_id="isn-9001",
                                accepted=(acc,), rejected=(rej,))
    for value in (upload, cmd, acc, rej, prep, result):
        text = repr(value)
        assert "<redacted>" in text
        assert "secret-image-bytes" not in text
        assert "secreto de negocio" not in text
        assert "hero.jpg" not in text


def test_error_messages_do_not_leak_body_or_file_name() -> None:
    sessions = _Sessions()
    prep = PreparedUpload(manifest_json=manifest_bytes(), accepted=(), rejected=())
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
