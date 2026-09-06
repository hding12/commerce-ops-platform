"""IntakeSubmissionService（S3-04B5 提交门面）定向单元测试（commerce-ops/tests）。

覆盖（任务合同 S3-04B5 验收点 + §6 Web 边界补充合同；纯 Application，无 IO）：

- 公开面：``IntakeSubmissionCommand`` 只含 session_id / expected_version /
  warnings_confirmed / ExecutionContext / 可选 change_reason（**不接收**正式
  mutation/product/revision/hero ID、SKU 代码、媒体哈希或模型参数）；
  ``PreparedSubmission``（mutation_id + IntakeIdentityPlan + 唯一 MediaFact 列表）
  与 ``IntakeSubmissionPreparationPort.prepare(session, idempotency_key)``
  构造即校验类型、唯一性与脱敏；repr 恒 ``<redacted>``，不泄漏内容。
- ``IntakeSubmissionService.execute`` 固定顺序：命令形状与 PRODUCT_WRITE / 幂等
  键门禁在**任何 IO 前**（Viewer / 缺幂等键 / 非法命令 → 零 repo.get、零
  prepare、零 apply）；读取 Session 并核对 expected_version（Session 不存在 /
  版本漂移先于准备 Port 失败）；准备 Port 恰调用一次并校验结果；构造
  IntakeApplyCommand（正式身份/媒体事实只来自准备结果，调度字段原样透传）；
  ``IntakeApplyService.execute`` 恰调用一次，结果原样返回。
- 非法准备结果（非 ``PreparedSubmission``）与准备 Port 未知异常 → 稳定脱敏
  ``ConfigurationError``（不透传异常正文）；准备 Port 抛 ``CommerceOpsError``
  原样透传。
- 重复媒体在 ``PreparedSubmission`` 构造即拒绝；Apply 抛出的稳定错误原样透传；
  Session 存储零写入（门面只读一次 get）。

只使用内存 fake；不触碰正式 state / secrets / 媒体 / 网络 / 数据库。

冻结取舍（Codex 验收时可复核）：本门面对 Session **状态**刻意保持无感知 ——
REVIEW / APPLYING / APPLIED 的状态分派、媒体预检、维护只读门禁与 CAS 全部由
既有 ``IntakeApplyService`` 承担（S3-03D），门面不在读取后重复分派；故本测试用
DRAFT（version 0）Session 即可覆盖门面的读取/版本/Por t/薄转发语义。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Source,
)
from commerce_ops.application.contracts.errors import (
    ConflictError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.apply import (
    IntakeApplyCommand,
    IntakeApplyResult,
    IntakeApplyResultStatus,
)
from commerce_ops.application.intake.compile import (
    IntakeIdentityPlan,
    MediaFact,
    StyleIdentity,
    VariantIdentity,
)
from commerce_ops.application.intake.contracts import (
    IntakeSession,
    IntakeSessionRepository,
)
from commerce_ops.application.intake.workflow_submission import (
    IntakeSubmissionCommand,
    IntakeSubmissionPreparationPort,
    IntakeSubmissionService,
    PreparedSubmission,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)

SID = "isn-0001"
IK = "ik-0001"
MUTATION = "mut-9001"
#: repr / 错误不得回显的敏感标记（测试自建内容；不读取任何真实敏感路径）
_SECRET = "texto-original-secreto"


# ---------------------------------------------------------------------------
# 值类型助手
# ---------------------------------------------------------------------------


def _manifest() -> bytes:
    return json.dumps({"lang": "es-CL"}).encode("utf-8")


def _editor(*, actor: str = "editor-42",
            idempotency_key: str | None = IK) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id="req_1",
        idempotency_key=idempotency_key,
    )


def _viewer() -> ExecutionContext:
    return ExecutionContext(
        actor="viewer-1",
        source=Source.WEB,
        capabilities=[Capability.READ],
        request_id="req_v",
        idempotency_key=IK,
    )


def _command(**kw: object) -> IntakeSubmissionCommand:
    defaults: dict[str, object] = {
        "session_id": SID,
        "expected_version": 0,
        "warnings_confirmed": False,
        "context": _editor(),
        "change_reason": None,
    }
    defaults.update(kw)
    return IntakeSubmissionCommand(**defaults)  # type: ignore[arg-type]


def _identity(**kw: object) -> IntakeIdentityPlan:
    defaults: dict[str, object] = {
        "product_id": "p-9001",
        "revision_id": "rev-9001",
        "hero_version_id": "hero-9001",
        "styles": (StyleIdentity("st_1", "s-9001", "DEFAULT"),),
        "variants": (
            VariantIdentity("va_1", "v-9001", "rojo-m",
                            color_code="ROJ", size_code="M"),
        ),
    }
    defaults.update(kw)
    return IntakeIdentityPlan(**defaults)  # type: ignore[arg-type]


def _fact(media_id: str = "h_0001", *,
          content: bytes = b"hero-bytes") -> MediaFact:
    return MediaFact(
        media_id=media_id,
        sha256=hashlib.sha256(content).hexdigest(),
        filename=f"{media_id}.jpg",
        image_format="jpeg",
        width=1200,
        height=1600,
    )


def _facts() -> tuple[MediaFact, ...]:
    return (
        _fact("h_0001"),
        _fact("d_0001", content=b"detail-bytes"),
    )


def _prepared(**kw: object) -> PreparedSubmission:
    defaults: dict[str, object] = {
        "mutation_id": MUTATION,
        "identity_plan": _identity(),
        "media_facts": _facts(),
    }
    defaults.update(kw)
    return PreparedSubmission(**defaults)  # type: ignore[arg-type]


def _result(**kw: object) -> IntakeApplyResult:
    defaults: dict[str, object] = {
        "session_id": SID,
        "status": IntakeApplyResultStatus.APPLIED,
        "product_key": "calzas-rojas",
        "revision_id": "rev-9001",
        "hero_version_id": "hero-9001",
        "mutation_id": MUTATION,
    }
    defaults.update(kw)
    return IntakeApplyResult(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class _Repo:
    """内存 IntakeSessionRepository（提交门面只读：save 触发守卫即测试失败）。"""

    def __init__(self) -> None:
        self._store: dict[str, IntakeSession] = {}
        self.gets = 0

    def create(self, session: IntakeSession) -> None:
        self._store[session.session_id] = session

    def get(self, session_id: str) -> IntakeSession | None:
        self.gets += 1
        return self._store.get(session_id)

    def save(self, session: IntakeSession, expected_version: int) -> None:
        raise AssertionError("the submission facade must never save sessions")

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        return None


class _FakePreparation:
    """记录 (session, idempotency_key) 调用；返回给定值或抛出给定异常。"""

    def __init__(self, value: object | None = None, *,
                 exc: object | None = None) -> None:
        self.value = value if value is not None else _prepared()
        self.exc = exc
        self.calls: list[tuple[IntakeSession, str]] = []

    def prepare(self, *, session: IntakeSession,
                idempotency_key: str) -> PreparedSubmission:
        self.calls.append((session, idempotency_key))
        if self.exc is not None:
            raise self.exc
        return self.value  # type: ignore[return-value]

class _FakeApply:
    """记录 IntakeApplyCommand 调用；返回给定结果或抛出给定异常。"""

    def __init__(self, result: object | None = None, *,
                 exc: object | None = None) -> None:
        self.result = result if result is not None else _result()
        self.exc = exc
        self.calls: list[IntakeApplyCommand] = []

    def execute(self, command: IntakeApplyCommand) -> IntakeApplyResult:
        self.calls.append(command)
        if self.exc is not None:
            raise self.exc
        return self.result  # type: ignore[return-value]


class _Harness:
    """组装 IntakeSubmissionService（共享 repo / preparation / apply fake）。"""

    def __init__(
        self,
        repo: _Repo,
        preparation: _FakePreparation | None = None,
        apply: _FakeApply | None = None,
    ) -> None:
        self.repo = repo
        self.preparation = preparation if preparation is not None \
            else _FakePreparation()
        self.apply = apply if apply is not None else _FakeApply()
        self.service = IntakeSubmissionService(
            sessions=repo,
            preparation=self.preparation,
            apply=self.apply,
        )


def _draft(repo: _Repo, *, session_id: str = SID) -> IntakeSession:
    """在 repo 中创建 DRAFT（version 0）Session；返回存储对象。"""
    draft = review_mod.create_intake_session(
        session_id=session_id,
        created_by="editor-42",
        input_manifest_json=_manifest(),
        input_text=f"input {_SECRET}",
        at=T0,
    )
    repo.create(draft)
    return draft


# ---------------------------------------------------------------------------
# 值类型构造校验 + 字段最小面 + repr 脱敏
# ---------------------------------------------------------------------------


def test_submission_command_carries_only_web_visible_fields() -> None:
    cmd = _command(warnings_confirmed=True, change_reason="确认入库")
    names = [field.name for field in dataclasses.fields(IntakeSubmissionCommand)]
    assert names == [
        "session_id", "expected_version", "warnings_confirmed", "context",
        "change_reason",
    ]
    # 命令不接收内部正式身份 / SKU 代码 / 媒体哈希 / 模型参数
    for internal in ("mutation_id", "identity_plan", "media_facts", "product_key",
                     "revision_id", "hero_version_id", "prompt", "profile"):
        assert not hasattr(cmd, internal)
    assert cmd.session_id == SID
    assert cmd.expected_version == 0
    assert cmd.warnings_confirmed is True
    assert cmd.context.idempotency_key == IK
    assert cmd.change_reason == "确认入库"


def test_submission_command_validates_shape_and_redacts() -> None:
    with pytest.raises(InvalidArgumentError):
        _command(context="nope")  # context 必须为 ExecutionContext
    with pytest.raises(InvalidArgumentError):
        _command(session_id="bad session id")  # 不透明 token 违约
    with pytest.raises(InvalidArgumentError):
        _command(expected_version=-1)  # 非负整数
    with pytest.raises(InvalidArgumentError):
        _command(expected_version=True)  # bool 不是版本整数
    with pytest.raises(InvalidArgumentError):
        _command(warnings_confirmed=1)  # bool 必须严格布尔
    with pytest.raises(InvalidArgumentError):
        _command(change_reason="bad\x00reason")  # 控制字符
    # 空 change_reason 归一为 None
    assert _command(change_reason="   ").change_reason is None
    # repr 恒 <redacted>，不泄漏 session / input 内容
    text = repr(_command(change_reason=_SECRET))
    assert "<redacted>" in text
    assert SID not in text
    assert _SECRET not in text


def test_prepared_submission_validates_types_uniqueness_and_redacts() -> None:
    prep = _prepared()
    assert prep.mutation_id == MUTATION
    assert isinstance(prep.identity_plan, IntakeIdentityPlan)
    assert [fact.media_id for fact in prep.media_facts] == ["h_0001", "d_0001"]
    with pytest.raises(InvalidArgumentError):
        _prepared(mutation_id="not a token")
    with pytest.raises(InvalidArgumentError):
        _prepared(identity_plan=None)  # 必须为 IntakeIdentityPlan
    with pytest.raises(InvalidArgumentError):
        _prepared(media_facts="not-facts")  # 容器形状
    with pytest.raises(InvalidArgumentError):
        _prepared(media_facts=[_fact(), "not-a-fact"])  # 成员类型
    with pytest.raises(InvalidArgumentError):
        # 重复 media id 构造即拒绝
        _prepared(media_facts=[_fact("h_0001"), _fact("h_0001",
                                                      content=b"other")])
    # repr 不泄漏 mutation_id / 正式身份 / 媒体哈希
    text = repr(prep)
    assert "<redacted>" in text
    assert MUTATION not in text
    assert "rev-9001" not in text
    assert prep.media_facts[0].sha256 not in text


def test_preparation_port_is_runtime_checkable() -> None:
    """准备 Port 契约可被 isinstance 结构校验（组合/测试注入 fake 均可用）。"""
    fake = _FakePreparation()
    assert isinstance(fake, IntakeSubmissionPreparationPort)


def test_fakes_conform_to_service_dependencies() -> None:
    """Service 构造期 isinstance 契约：repo / preparation / apply fake 全部合规。"""
    repo = _Repo()
    assert isinstance(repo, IntakeSessionRepository)
    harness = _Harness(repo)
    assert harness.service is not None
    assert isinstance(harness.preparation, IntakeSubmissionPreparationPort)


# ---------------------------------------------------------------------------
# execute：前置门禁零 IO
# ---------------------------------------------------------------------------


def test_execute_viewer_rejected_before_any_io() -> None:
    repo = _Repo()
    _draft(repo)
    harness = _Harness(repo)
    with pytest.raises(PermissionDeniedError) as ei:
        harness.service.execute(_command(context=_viewer()))
    assert ei.value.details["reason"] == "product_write_required"
    # 零 IO：repo / 准备 Port / Apply 全部未被触碰
    assert repo.gets == 0
    assert harness.preparation.calls == []
    assert harness.apply.calls == []


def test_execute_missing_idempotency_key_rejected_before_any_io() -> None:
    repo = _Repo()
    _draft(repo)
    harness = _Harness(repo)
    with pytest.raises(InvalidArgumentError) as ei:
        harness.service.execute(_command(context=_editor(idempotency_key=None)))
    assert ei.value.details == {
        "field": "idempotency_key", "reason": "idempotency_key_missing"}
    assert repo.gets == 0
    assert harness.preparation.calls == []
    assert harness.apply.calls == []


def test_execute_invalid_command_shape_rejected_before_any_io() -> None:
    repo = _Repo()
    _draft(repo)
    harness = _Harness(repo)
    with pytest.raises(InvalidArgumentError) as ei:
        harness.service.execute("not-a-command")  # type: ignore[arg-type]
    assert ei.value.details["reason"] == "request_invalid"
    assert repo.gets == 0
    assert harness.preparation.calls == []
    assert harness.apply.calls == []


# ---------------------------------------------------------------------------
# execute：Session / 版本门禁（先于准备 Port）
# ---------------------------------------------------------------------------


def test_execute_session_not_found_fails_before_preparation() -> None:
    repo = _Repo()  # 无 Session
    harness = _Harness(repo)
    with pytest.raises(NotFoundError) as ei:
        harness.service.execute(_command())
    assert ei.value.details == {
        "field": "session_id", "reason": "session_not_found"}
    assert harness.preparation.calls == []
    assert harness.apply.calls == []


def test_execute_version_mismatch_conflicts_before_preparation() -> None:
    repo = _Repo()
    stored = _draft(repo)  # version 0
    harness = _Harness(repo)
    with pytest.raises(ConflictError) as ei:
        harness.service.execute(_command(expected_version=5))
    assert ei.value.details["reason"] == "version_mismatch"
    # 存储版本未被改动；准备 Port / Apply 未调用
    assert harness.preparation.calls == []
    assert harness.apply.calls == []
    assert repo.get(SID).version == stored.version


# ---------------------------------------------------------------------------
# execute：受控准备 Port 恰一次 + 结果校验
# ---------------------------------------------------------------------------


def test_execute_prepare_once_and_apply_once_with_exact_params() -> None:
    repo = _Repo()
    stored = _draft(repo)
    harness = _Harness(repo)
    ctx = _editor()
    result = harness.service.execute(
        _command(context=ctx, warnings_confirmed=True,
                 change_reason="二次确认入库"))

    # Session 读取恰一次；准备 Port 恰一次并收到存储 Session 与幂等键
    assert repo.gets == 1
    assert len(harness.preparation.calls) == 1
    assert harness.preparation.calls[0] == (stored, IK)
    # Apply 恰一次，收到 IntakeApplyCommand
    assert len(harness.apply.calls) == 1
    cmd = harness.apply.calls[0]
    assert isinstance(cmd, IntakeApplyCommand)
    # 参数原样：调度字段来自命令，正式身份/媒体事实来自准备结果
    prepared = harness.preparation.value
    assert isinstance(prepared, PreparedSubmission)
    assert cmd.session_id == SID
    assert cmd.expected_version == 0
    assert cmd.context is ctx
    assert cmd.mutation_id == prepared.mutation_id == MUTATION
    assert cmd.identity_plan is prepared.identity_plan
    assert cmd.media_facts == prepared.media_facts
    assert cmd.warnings_confirmed is True
    assert cmd.change_reason == "二次确认入库"
    # 结果原样返回
    assert result is harness.apply.result


def test_execute_invalid_preparation_result_rejected() -> None:
    repo = _Repo()
    _draft(repo)
    bad = _FakePreparation(value="not-prepared")
    harness = _Harness(repo, preparation=bad)
    with pytest.raises(ConfigurationError) as ei:
        harness.service.execute(_command())
    assert ei.value.details == {
        "field": "preparation", "reason": "preparation_result_invalid"}
    # 准备 Port 只被调用一次；Apply 未被调用
    assert len(bad.calls) == 1
    assert harness.apply.calls == []


def test_execute_preparation_commerce_error_passes_through() -> None:
    repo = _Repo()
    _draft(repo)
    inner = InvalidStateError(
        "the session is not ready", details={"reason": "apply_not_allowed"})
    failing = _FakePreparation(exc=inner)
    harness = _Harness(repo, preparation=failing)
    with pytest.raises(InvalidStateError) as ei:
        harness.service.execute(_command())
    assert ei.value is inner
    assert len(failing.calls) == 1
    assert harness.apply.calls == []


def test_execute_preparation_unknown_error_wrapped_redacted() -> None:
    repo = _Repo()
    _draft(repo)
    failing = _FakePreparation(exc=RuntimeError(f"boom {_SECRET}"))
    harness = _Harness(repo, preparation=failing)
    with pytest.raises(ConfigurationError) as ei:
        harness.service.execute(_command())
    assert ei.value.details == {
        "field": "preparation", "reason": "preparation_port_failed"}
    # 稳定脱敏：未知异常正文/repr 不得进入公开错误
    assert _SECRET not in str(ei.value)
    assert _SECRET not in repr(ei.value)
    assert "boom" not in str(ei.value)
    assert len(failing.calls) == 1
    assert harness.apply.calls == []


# ---------------------------------------------------------------------------
# execute：Apply 恰一次 + 错误透传 + 结果原样
# ---------------------------------------------------------------------------


def test_execute_returns_apply_result_unchanged() -> None:
    repo = _Repo()
    _draft(repo)
    canned = _result(status=IntakeApplyResultStatus.NEEDS_REVIEW,
                     cleanup_warning=False)
    fake_apply = _FakeApply(result=canned)
    harness = _Harness(repo, apply=fake_apply)
    result = harness.service.execute(_command())
    assert result is canned
    assert len(fake_apply.calls) == 1


def test_execute_apply_error_passes_through_unchanged() -> None:
    repo = _Repo()
    _draft(repo)
    inner = ConflictError(
        "the intake session version drifted from the expected version",
        details={"reason": "version_mismatch"})
    fake_apply = _FakeApply(exc=inner)
    harness = _Harness(repo, apply=fake_apply)
    with pytest.raises(ConflictError) as ei:
        harness.service.execute(_command())
    assert ei.value is inner
    # 顺序保证：准备 Port 恰一次后 Apply 恰一次（即使 Apply 抛错）
    assert len(harness.preparation.calls) == 1
    assert len(fake_apply.calls) == 1
    assert repo.gets == 1


def test_execute_no_repository_writes_on_happy_path() -> None:
    """门面只读一次 Session；save 守卫在 happy path 不被触碰。"""
    repo = _Repo()
    _draft(repo)
    harness = _Harness(repo)
    harness.service.execute(_command())
    assert repo.gets == 1
