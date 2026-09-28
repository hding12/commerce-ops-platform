"""IntakeValidationService / ValidationFindings / 校验 Port（S3-04）定向单元测试。

全部内存 fake（线性 CAS Session Repository + 固定合成验证器），不触碰正式
state / secrets / 媒体 / 网络 / 数据库。

覆盖（任务合同 + 验收点）：

- ``ValidationFindings``：errors/warnings 机器问题码构造即清洗 —— 非空、无
  空白 / 路径 / 控制字符、有序去重；repr 恒脱敏；非法码 fail-closed。
- 校验服务固定顺序与单次调用：``product.write`` 在 IO 前判定（Viewer 拒绝，零
  IO / 零验证器调用）；读取 / 版本 / Proposal 状态门禁；验证器 Port **恰好一
  次**；``review.refresh_validation`` **恰好一次** + ``Repository.save`` **恰好
  一次** CAS；返回 version+1 持久 Session。
- 结构诊断并入：主图 / 详情图缺失结构码按确定性顺序并入 errors 并去重（同一码
  多 Variant 命中只保留首现）。
- 低置信度（warnings）不被自动提升为 error。
- 反例：Session 缺失 / 版本漂移 / 无 Proposal / 状态不允许 / 验证器 Port 未知
  异常（稳定脱敏 ``ConfigurationError``）/ Port 返回非法类型 / 并发 CAS 冲突 ——
  全部零保存；未知异常转稳定错误，稳定 ``CommerceOpsError`` 原样透传。
- 错误不回显业务值：details 只含 field / reason。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from commerce_ops.application.contracts import (
    ConfigurationError,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.intake import (
    AiRunAudit,
    AiRunAuditStatus,
    DraftStyle,
    DraftVariant,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDraft,
)
from commerce_ops.application.intake.workflow_validation import (
    IntakeProposalValidationPort,
    IntakeValidationService,
    SkuPreflightDiagnostic,
    ValidationFindings,
)

UTC = timezone.utc

VALIDATOR_ERROR_CODE = "required_field_marca"
VALIDATOR_WARNING_CODE = "low_confidence_dimension"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _times() -> tuple[datetime, datetime]:
    base = _now() - timedelta(minutes=3)
    return base, base + timedelta(minutes=1)


def _canon(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


SUMMARY = json.dumps(
    {
        "profile_key": "intake_classify",
        "task_type": "classify",
        "provider_kind": "lm_studio",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "intake-model",
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": ["text", "vision"],
    },
    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
)


def _audit() -> AiRunAudit:
    t0, t1 = _times()
    return AiRunAudit(
        run_id="run_1", profile_summary=SUMMARY, status=AiRunAuditStatus.SUCCESS,
        started_at=t0, finished_at=t1,
    )


def _variant(variant_id: str, *, hero: tuple[str, ...] = (), detail: tuple[str, ...] = ()) -> DraftVariant:
    return DraftVariant(
        variant_id=variant_id,
        review_name=f"Review {variant_id}",
        hero_media_ids=hero,
        detail_media_ids=detail,
    )


def _proposal(variants: tuple[DraftVariant, ...]) -> ProposalDraft:
    """单 Style 多 Variant 最小审核稿（媒体覆盖由各 Variant 控制）。"""
    return ProposalDraft(
        ai_run_id="run_1",
        product_type_key="calzas_deportivas",
        adapter_version="1.0.0",
        product_key_candidate="calzas-rojas",
        name_es="Calzas rojas",
        product_fields=(),
        styles=(DraftStyle(style_id="st_1", name_es="Único", variants=variants),),
        unused_media_ids=(),
        generated_at=datetime(2026, 9, 5, 9, 0, 0, tzinfo=UTC),
    )


def _proposal_clean() -> ProposalDraft:
    """所有 Variant 均有主图与详情图（结构诊断零问题）。"""
    return _proposal(
        (
            _variant("va_1", hero=("h_1",), detail=("d_1",)),
            _variant("va_2", hero=("h_2",), detail=("d_2",)),
        )
    )


def _proposal_missing_media() -> ProposalDraft:
    """多 Variant 缺失媒体，产生结构问题码（主图 / 详情图；含重复命中用于去重）。

    诊断遍历顺序（style → variant）：va_1 缺详情、va_2 缺主图、va_3 缺主图+详情；
    扁平化 code 顺序 = [detail, hero, hero, detail] → 去重保留首现 =
    [variant_missing_detail_media, variant_missing_hero_media]。
    """
    return _proposal(
        (
            _variant("va_1", hero=("h_1",)),
            _variant("va_2", detail=("d_2",)),
            _variant("va_3"),
        )
    )


def _session(
    *,
    status: IntakeSessionStatus,
    proposal: ProposalDraft | None,
    version: int = 3,
    session_id: str = "isn-0001",
    carry_audit: bool = True,
) -> IntakeSession:
    """构建指定状态的 Session；携带 Proposal 时附加匹配的 SUCCESS 来源审计。"""
    t0, t1 = _times()
    return IntakeSession(
        session_id=session_id,
        created_by="user-42",
        input_manifest_json=_canon({"lang": "es-CL"}),
        status=status,
        version=version,
        proposal=proposal,
        proposal_ai_run_audit=_audit() if (proposal is not None and carry_audit) else None,
        created_at=t0,
        updated_at=t1,
    )


def _editor_context(actor: str = "alice") -> ExecutionContext:
    return ExecutionContext(
        actor=actor, source=Source.WEB,
        capabilities=["read", "product.write", "ai.invoke", "pricing.write", "channel.sync"],
        request_id="req-editor",
    )


def _viewer_context() -> ExecutionContext:
    return ExecutionContext(
        actor="bob", source=Source.WEB, capabilities=["read", "channel.sync"], request_id="req-viewer"
    )


class _FakeSessions:
    def __init__(self) -> None:
        self._store: dict[str, IntakeSession] = {}
        self.get_count = 0
        self.save_count = 0
        self.fail_next_save = False

    def seed(self, session: IntakeSession) -> None:
        self._store[session.session_id] = session

    def create(self, session: IntakeSession) -> None:
        if session.session_id in self._store:
            raise ConflictError("duplicate", details={"reason": "duplicate"})
        self._store[session.session_id] = session

    def get(self, session_id: str) -> IntakeSession | None:
        self.get_count += 1
        return self._store.get(session_id)

    def save(self, session: IntakeSession, expected_version: int) -> None:
        if self.fail_next_save:
            self.fail_next_save = False
            raise ConflictError("version mismatch", details={"reason": "version_mismatch"})
        stored = self._store.get(session.session_id)
        if stored is None:
            raise NotFoundError("missing", details={"reason": "missing"})
        if stored.version != expected_version or session.version != expected_version + 1:
            raise ConflictError("version mismatch", details={"reason": "version_mismatch"})
        self.save_count += 1
        self._store[session.session_id] = session

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        return None

    def current(self, session_id: str) -> IntakeSession | None:
        return self._store.get(session_id)


class _FakeValidator:
    """固定合成验证器；可配置返回 findings / 抛错 / 返回非法类型。"""

    def __init__(self, findings: ValidationFindings | None = None) -> None:
        self.findings = findings if findings is not None else ValidationFindings()
        self.error: BaseException | None = None
        self.bad_type = False
        self.calls = 0

    def validate(self, session: IntakeSession) -> ValidationFindings:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.bad_type:
            return "not-a-findings"  # type: ignore[return-value]
        return self.findings


def _service(
    repo: _FakeSessions, validator: _FakeValidator | None = None
) -> tuple[IntakeValidationService, _FakeValidator]:
    v = validator if validator is not None else _FakeValidator()
    svc = IntakeValidationService(sessions=repo, validator=v)
    return svc, v


# ---------------------------------------------------------------------------
# ValidationFindings 清洗与 repr
# ---------------------------------------------------------------------------


def test_findings_cleans_dedups_and_redacts_repr() -> None:
    f = ValidationFindings(
        errors=[" err_a ", "err_a", "err_b", "err_a"],
        warnings=("warn_x", "warn_x", " warn_x "),
    )
    # 首现顺序去重（含 strip 后归一相等），码为干净小写机器 token。
    assert f.errors == ("err_a", "err_b")
    assert f.warnings == ("warn_x",)
    # repr 恒脱敏，不泄漏内容。
    assert repr(f) == "ValidationFindings(<redacted>)"


def test_findings_default_empty() -> None:
    f = ValidationFindings()
    assert f.errors == ()
    assert f.warnings == ()


@pytest.mark.parametrize(
    "bad",
    [
        ["", "ok"],                       # 空
        ["has space", "ok"],              # 空白
        ["a/b", "ok"],                    # 路径分隔符
        ["a\\b", "ok"],                   # 反斜杠路径
        ["UPPER", "ok"],                  # 非小写机器 token
        ["ok", 3],                        # 非字符串
    ],
)
def test_findings_rejects_invalid_machine_codes(bad: Any) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        ValidationFindings(errors=bad)  # type: ignore[arg-type]
    assert excinfo.value.details["field"] == "errors"
    assert "reason" in excinfo.value.details


def test_findings_rejects_non_iterable() -> None:
    with pytest.raises(InvalidArgumentError):
        ValidationFindings(errors="not-an-iterable")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        ValidationFindings(warnings=42)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 正向：成功校验（验证器一次 + refresh 一次 + CAS 一次）
# ---------------------------------------------------------------------------


def test_successful_validation_single_port_single_cas() -> None:
    repo = _FakeSessions()
    session = _session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean(), version=3)
    repo.seed(session)
    validator = _FakeValidator(ValidationFindings(errors=("some_error",), warnings=("low_conf_a",)))
    svc, _ = _service(repo, validator)

    result = svc.execute("isn-0001", 3, _editor_context())

    # 验证器恰好一次；refresh + save 恰好一次（version +1）。
    assert validator.calls == 1
    assert repo.save_count == 1
    assert result.version == 4
    assert repo.current("isn-0001").version == 4
    # 问题码落库：errors 来自验证器；warnings 保留（低置信度不自动升级为 error）。
    assert result.proposal is not None
    assert result.proposal.errors == ("some_error",)
    assert result.proposal.warnings == ("low_conf_a",)


def test_read_only_diagnose_bridges_optional_validator_preflight() -> None:
    repo = _FakeSessions()
    reviewed = _session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean())
    validator = _FakeValidator()
    validator.preflight_proposal_sku = lambda proposal: SimpleNamespace(
        code="sku_preflight_duplicate",
        collisions=(SimpleNamespace(variant_ids=("va-1", "va-2")),),
    )
    svc, _ = _service(repo, validator)

    diagnostics = svc.diagnose(reviewed)

    assert diagnostics == (
        SkuPreflightDiagnostic(
            code="sku_preflight_duplicate",
            variant_ids=("va-1", "va-2"),
        ),
    )


def test_read_only_diagnose_keeps_legacy_fakes_compatible() -> None:
    svc, _ = _service(_FakeSessions())

    assert svc.diagnose(_session(
        status=IntakeSessionStatus.REVIEW,
        proposal=_proposal_clean(),
    )) == ()


def test_clean_structure_low_confidence_never_promoted_to_error() -> None:
    repo = _FakeSessions()
    session = _session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean(), version=1)
    repo.seed(session)
    # 验证器只报 warning（低置信度），无 error；结构也干净。
    validator = _FakeValidator(ValidationFindings(warnings=(VALIDATOR_WARNING_CODE,)))
    svc, _ = _service(repo, validator)

    result = svc.execute("isn-0001", 1, _editor_context())

    assert result.proposal is not None
    assert result.proposal.errors == ()
    assert result.proposal.warnings == (VALIDATOR_WARNING_CODE,)


# ---------------------------------------------------------------------------
# 结构问题并入：主图 / 详情图缺失 → errors 确定顺序 + 去重
# ---------------------------------------------------------------------------


def test_structure_codes_merged_in_deterministic_order_and_deduped() -> None:
    repo = _FakeSessions()
    session = _session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_missing_media(), version=2)
    repo.seed(session)
    validator = _FakeValidator(
        ValidationFindings(errors=(VALIDATOR_ERROR_CODE,), warnings=(VALIDATOR_WARNING_CODE,))
    )
    svc, _ = _service(repo, validator)

    result = svc.execute("isn-0001", 2, _editor_context())

    # 结构码在前（诊断遍历去重后 [detail, hero]），验证器 error 追加；warnings 独立保留。
    assert result.proposal is not None
    assert result.proposal.errors == (
        "variant_missing_detail_media",
        "variant_missing_hero_media",
        VALIDATOR_ERROR_CODE,
    )
    assert result.proposal.warnings == (VALIDATOR_WARNING_CODE,)
    assert validator.calls == 1
    assert repo.save_count == 1


def test_validation_in_needs_regeneration_is_allowed() -> None:
    repo = _FakeSessions()
    session = _session(status=IntakeSessionStatus.NEEDS_REGENERATION, proposal=_proposal_clean(), version=0)
    repo.seed(session)
    svc, v = _service(repo)

    result = svc.execute("isn-0001", 0, _editor_context())

    assert result.version == 1
    assert v.calls == 1
    assert repo.save_count == 1


# ---------------------------------------------------------------------------
# 反例：门禁 / 缺失 / 漂移 / 状态 —— 零保存
# ---------------------------------------------------------------------------


def test_viewer_rejected_before_any_io_or_validation() -> None:
    repo = _FakeSessions()
    repo.seed(_session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean()))
    svc, v = _service(repo)

    with pytest.raises(PermissionDeniedError) as excinfo:
        svc.execute("isn-0001", 3, _viewer_context())

    assert excinfo.value.details == {"reason": "product_write_required"}
    assert repo.get_count == 0
    assert v.calls == 0
    assert repo.save_count == 0


def test_missing_session_not_found_zero_save() -> None:
    repo = _FakeSessions()
    svc, v = _service(repo)

    with pytest.raises(NotFoundError) as excinfo:
        svc.execute("isn-0001", 3, _editor_context())

    assert excinfo.value.details == {"field": "session_id", "reason": "session_not_found"}
    assert v.calls == 0
    assert repo.save_count == 0


def test_version_drift_conflict_zero_save() -> None:
    repo = _FakeSessions()
    repo.seed(_session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean(), version=7))
    svc, v = _service(repo)

    with pytest.raises(ConflictError) as excinfo:
        svc.execute("isn-0001", 3, _editor_context())

    assert excinfo.value.details == {"reason": "version_mismatch"}
    assert v.calls == 0
    assert repo.save_count == 0


def test_no_proposal_rejected_zero_save() -> None:
    repo = _FakeSessions()
    repo.seed(_session(status=IntakeSessionStatus.DRAFT, proposal=None, version=0))
    svc, v = _service(repo)

    with pytest.raises(InvalidStateError) as excinfo:
        svc.execute("isn-0001", 0, _editor_context())

    assert excinfo.value.details["reason"] in ("no_proposal", "invalid_status")
    assert v.calls == 0
    assert repo.save_count == 0


def test_non_editable_status_with_proposal_rejected_zero_save() -> None:
    repo = _FakeSessions()
    # ABANDONED 保留 Proposal（含匹配 SUCCESS 来源审计）但不可编辑/不可校验。
    abandoned = _session(status=IntakeSessionStatus.ABANDONED, proposal=_proposal_clean(), version=2)
    repo.seed(abandoned)
    svc, v = _service(repo)

    with pytest.raises(InvalidStateError) as excinfo:
        svc.execute("isn-0001", 2, _editor_context())

    assert excinfo.value.details == {"reason": "invalid_status"}
    assert v.calls == 0
    assert repo.save_count == 0


# ---------------------------------------------------------------------------
# 验证器 Port 错误处理：未知异常脱敏 / CommerceOpsError 透传 / 非法类型
# ---------------------------------------------------------------------------


def test_validator_unknown_exception_maps_to_sanitized_config_error_zero_save() -> None:
    repo = _FakeSessions()
    repo.seed(_session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean()))
    validator = _FakeValidator()
    validator.error = RuntimeError("boom with secret-detail")
    svc, _ = _service(repo, validator)

    with pytest.raises(ConfigurationError) as excinfo:
        svc.execute("isn-0001", 3, _editor_context())

    assert excinfo.value.details == {"field": "validator", "reason": "validation_port_failed"}
    # 未知异常内容不得泄漏进公开 message。
    assert "secret-detail" not in str(excinfo.value)
    assert repo.save_count == 0


def test_validator_commerce_ops_error_passthrough_zero_save() -> None:
    repo = _FakeSessions()
    repo.seed(_session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean()))
    validator = _FakeValidator()
    validator.error = ConfigurationError("validator misconfigured", details={"reason": "custom"})
    svc, _ = _service(repo, validator)

    with pytest.raises(CommerceOpsError) as excinfo:
        svc.execute("isn-0001", 3, _editor_context())

    assert isinstance(excinfo.value, ConfigurationError)
    assert excinfo.value.details == {"reason": "custom"}
    assert repo.save_count == 0


def test_validator_invalid_return_type_config_error_zero_save() -> None:
    repo = _FakeSessions()
    repo.seed(_session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean()))
    validator = _FakeValidator()
    validator.bad_type = True
    svc, _ = _service(repo, validator)

    with pytest.raises(ConfigurationError) as excinfo:
        svc.execute("isn-0001", 3, _editor_context())

    assert excinfo.value.details == {"field": "validator", "reason": "validation_result_invalid"}
    assert repo.save_count == 0


# ---------------------------------------------------------------------------
# 并发 CAS 冲突原样抛回；依赖契约检查
# ---------------------------------------------------------------------------


def test_concurrent_cas_conflict_propagated() -> None:
    repo = _FakeSessions()
    repo.seed(_session(status=IntakeSessionStatus.REVIEW, proposal=_proposal_clean()))
    repo.fail_next_save = True
    svc, v = _service(repo)

    with pytest.raises(ConflictError):
        svc.execute("isn-0001", 3, _editor_context())

    assert v.calls == 1
    assert repo.save_count == 0  # 未计入持久化（冲突在计入前抛回）


def test_construction_rejects_invalid_dependencies() -> None:
    with pytest.raises(InvalidArgumentError):
        IntakeValidationService(sessions="nope", validator=_FakeValidator())
    with pytest.raises(InvalidArgumentError):
        IntakeValidationService(sessions=_FakeSessions(), validator="nope")


def test_execute_rejects_non_execution_context() -> None:
    repo = _FakeSessions()
    svc, v = _service(repo)
    with pytest.raises(InvalidArgumentError) as excinfo:
        svc.execute("isn-0001", 3, {"actor": "x"})  # type: ignore[arg-type]
    assert excinfo.value.details == {"field": "context", "reason": "request_invalid"}
    assert v.calls == 0
    assert repo.save_count == 0


def test_port_protocol_is_runtime_checkable() -> None:
    # runtime_checkable Protocol 可识别含 validate 的对象（依赖契约检查）。
    assert isinstance(_FakeValidator(), IntakeProposalValidationPort)
    assert not isinstance(object(), IntakeProposalValidationPort)
