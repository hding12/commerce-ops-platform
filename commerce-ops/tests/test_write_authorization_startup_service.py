"""S7-05B 启动授权复验服务定向测试（``StartupWriteAuthorizationService`` +
``infrastructure.system.startup_evidence``）。

覆盖（全部用 tmp_path 临时数据根与合成 final report/证据；绝不读取正式运行态/
真实凭证，绝不执行真实 enable-writes）：

- 只读持久状态 → 零证据 IO/零写/零审计直接返回（连活动授权/证据源/健康都不触碰）。
- WRITE_ENABLED 且有效同绑定授权（bundle 重读一致 + 当前绑定一致 + 健康/报告
  通过）→ 保持 WRITE_ENABLED，零写/零新审计（普通同绑定重启不要求重新授权）。
- 活动授权缺失/损坏、bundle 或 artifact 漂移、当前绑定漂移、final 报告失效、
  共享健康 blocker（schema/integrity/fk/pending/needs_review/lock）→ 生成稳定
  token，并经 ``SystemStateAuditRepository.replace_with_audit`` 原子降级
  MAINTENANCE_READ_ONLY；降级持久化失败抛错阻止启动、不伪称已降级。
- 报告/健康 blocker 复用 S7-05A 同一套判定（模块 ``_assess_blockers``），
  StartupWriteAuthorizationService 与 WriteAuthorizationService 走同一条规则。
- 健康采集本身抛稳定错误/返回非健康对象 → ``health_unavailable[:detail]`` /
  ``health_unavailable:invalid_result``，仍走原子降级（不绕过）；非
  CommerceOpsError 程序错误不吞、向上传播；降级事务失败仍向上传播。
- 真实 SQLite + 真实证据源/健康源：有效重启保持可写（零新审计）、绑定漂移/
  bundle 损坏启动即降级并持久（审计可追溯）、降级事务失败（重复 event_id）
  整体回滚且错误阻止启动。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os

import pytest

from commerce_ops.application.acceptance import (
    DIMENSION_ORDER,
    Binding,
    ReportKind,
    assemble_report,
    canonical_dumps,
)
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.application.system import (
    SystemRuntimeMode,
    SystemRuntimeState,
)
from commerce_ops.application.system.write_authorization import (
    ACTION_REVALIDATE,
    TOKEN_ACTIVE_AUTHORIZATION_MISSING,
    TOKEN_ACTIVE_AUTHORIZATION_UNREADABLE,
    TOKEN_BUNDLE_MANIFEST_DRIFT,
    TOKEN_EVIDENCE_UNAVAILABLE,
    TOKEN_REPORT_HASH_DRIFT,
    OBJECT_ID,
    OBJECT_TYPE,
    ActiveAuthorization,
    EvidenceBundleData,
    RuntimeHealth,
    StartupEvidence,
    StartupWriteAuthorizationService,
    manifest_sha256,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.system import (
    EvidenceBundleReader,
    RuntimeBindingProbe,
    RuntimeHealthSource as SqliteRuntimeHealthSource,
    RuntimeStartupEvidenceSource,
    SQLiteSystemStateAuditRepository,
    SQLiteSystemStateRepository,
    SQLiteWriteAuthorizationStore,
    sha256_hex,
)

COMMIT = "0" * 39 + "1"
T0 = _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)


def _at(seconds: int = 0) -> _dt.datetime:
    return T0 + _dt.timedelta(seconds=seconds)


def _h(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _binding(**overrides: object) -> dict[str, object]:
    result: dict[str, object] = {
        "source_commit": COMMIT,
        "package_version": "0.1.0",
        "python_version": "3.12.11",
        "deps_lock_sha": _h("uv.lock"),
        "config_hash": _h("config"),
        "fixture_hash": manifest_sha256({}),
        "data_root": {
            "realpath_hash": _h("data-root"),
            "data_root_id": "root-000000000000000000000000",
            "db_schema_version": "17",
            "migration_head": "17:create-write-authorization",
        },
    }
    for key, value in overrides.items():
        if key == "data_root" and isinstance(value, dict):
            merged = dict(result["data_root"])  # type: ignore[arg-type]
            merged.update(value)
            result[key] = merged
        else:
            result[key] = value
    return result


def _evidence(dimension: str, **overrides: object) -> dict[str, object]:
    result: dict[str, object] = {
        "evidence_id": f"s7.{dimension}.01",
        "dimension": dimension,
        "contract_ref": "2.1",
        "test_type": "unit",
        "command": ["pytest", "-q"],
        "exit_code": 0,
        "status": "passed",
        "artifacts": [],
        "note": "",
        "duration_ms": 5,
    }
    result.update(overrides)
    return result


def _full_evidence(status: str = "passed") -> list[dict[str, object]]:
    return [_evidence(dimension, status=status) for dimension in DIMENSION_ORDER]


def _final_report(
    *,
    binding: Binding | dict[str, object] | None = None,
    report_id: str = "final-0001",
    evidence_list: list[dict[str, object]] | None = None,
) -> object:
    return assemble_report(
        report_id=report_id,
        kind=ReportKind.MIGRATION_REPLICA,
        binding=binding if binding is not None else Binding.from_mapping(_binding()),
        evidence=evidence_list if evidence_list is not None else _full_evidence(),
        generated_by={"actor": "codex", "source": "codex_manual"},
        generated_at="2026-09-08T10:00:00+00:00",
    )


def _operator(actor: str = "operator-1") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
        request_id="req-startup-1",
    )


def _health(**overrides: object) -> RuntimeHealth:
    values: dict[str, object] = {
        "schema_current": True,
        "database_version": 17,
        "registry_version": 17,
        "layout_safe": True,
        "integrity_ok": True,
        "foreign_keys_ok": True,
        "pending_journal_count": 0,
        "needs_review_journal_count": 0,
        "write_lock_free": True,
    }
    values.update(overrides)
    return RuntimeHealth(**values)  # type: ignore[arg-type]


def _bundle_data(
    *,
    report: object,
    manifest: dict[str, str] | None = None,
    bundle_dir: str = "/evidence/bundle",
    report_bytes: bytes | None = None,
    report_mapping: dict[str, object] | None = None,
) -> EvidenceBundleData:
    """从合成报告构造 EvidenceBundleData（服务层语义测试；绕过文件读取）。"""
    clean_manifest = dict(manifest) if manifest is not None else {}
    raw_bytes = report_bytes if report_bytes is not None else report.canonical_json  # type: ignore[attr-defined]
    mapping = report_mapping if report_mapping is not None else report.to_report_mapping()  # type: ignore[attr-defined]
    return EvidenceBundleData(
        bundle_dir=bundle_dir,
        report_bytes=raw_bytes,
        report=mapping,
        manifest=clean_manifest,
        manifest_sha256=manifest_sha256(clean_manifest),
        origins={},
    )


def _authorization(
    *,
    report: object,
    bundle: EvidenceBundleData,
    binding: Binding,
    authorized_at: _dt.datetime | None = None,
    bundle_dir: str | None = None,
    bundle_manifest_sha256: str | None = None,
) -> ActiveAuthorization:
    return ActiveAuthorization(
        report_sha256=report.report_sha256,  # type: ignore[attr-defined]
        binding=binding,
        bundle_dir=bundle_dir if bundle_dir is not None else bundle.bundle_dir,
        bundle_manifest_sha256=(
            bundle_manifest_sha256 if bundle_manifest_sha256 is not None else bundle.manifest_sha256
        ),
        authorized_by="admin-1",
        authorized_at=authorized_at if authorized_at is not None else _at(1),
        reason="stage 7 gates passed",
    )


def _write_enabled(actor: str = "admin-1", at: _dt.datetime | None = None) -> SystemRuntimeState:
    return SystemRuntimeState(
        mode=SystemRuntimeMode.WRITE_ENABLED,
        updated_at=at if at is not None else _at(1),
        updated_by=actor,
        reason="stage 7 gates passed",
    )


# ---------------------------------------------------------------- fakes


class _FakeSystemState:
    def __init__(self, state: SystemRuntimeState | None = None) -> None:
        self._state = state if state is not None else SystemRuntimeState.default()
        self.gets = 0

    @property
    def state(self) -> SystemRuntimeState:
        return self._state

    def get(self) -> SystemRuntimeState:
        self.gets += 1
        return self._state

    def replace(self, state: SystemRuntimeState) -> None:  # pragma: no cover - Protocol 面
        self._state = state


class _FakeAuthRepository:
    def __init__(self, *, active: ActiveAuthorization | None = None, error: Exception | None = None) -> None:
        self._active = active
        self._error = error
        self.calls = 0
        self.last_get: list[object] = []

    def get_active(self) -> ActiveAuthorization | None:
        self.calls += 1
        self.last_get.append(None)
        if self._error is not None:
            raise self._error
        return self._active


class _FakeEvidenceSource:
    def __init__(
        self,
        *,
        evidence: StartupEvidence | object | None = None,
        error: Exception | None = None,
    ) -> None:
        self._evidence = evidence
        self._error = error
        self.calls = 0
        self.collected: list[ActiveAuthorization] = []

    def collect(self, authorization: ActiveAuthorization) -> StartupEvidence:
        self.calls += 1
        self.collected.append(authorization)
        if self._error is not None:
            raise self._error
        if not isinstance(self._evidence, StartupEvidence):
            raise AssertionError("fake evidence source requires a StartupEvidence result")
        return self._evidence


class _FakeHealthSource:
    def __init__(
        self,
        health: object | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._health = _health() if health is None else health
        self._error = error
        self.calls = 0

    def snapshot(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._health


class _FakeStateAudit:
    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error
        self.writes: list[tuple[SystemRuntimeState, AuditEvent]] = []

    def replace_with_audit(self, state: SystemRuntimeState, event: AuditEvent) -> None:
        if self._error is not None:
            raise self._error
        self.writes.append((state, event))


def _service(
    *,
    states: _FakeSystemState | None = None,
    auth: _FakeAuthRepository | None = None,
    evidence: _FakeEvidenceSource | None = None,
    health: object | None = None,
    health_source: _FakeHealthSource | None = None,
    state_audit: _FakeStateAudit | None = None,
) -> tuple[
    StartupWriteAuthorizationService,
    _FakeSystemState,
    _FakeAuthRepository,
    _FakeEvidenceSource,
    _FakeHealthSource,
    _FakeStateAudit,
]:
    state_repo = states if states is not None else _FakeSystemState()
    auth_repo = auth if auth is not None else _FakeAuthRepository()
    evidence_source = evidence if evidence is not None else _FakeEvidenceSource()
    if health_source is None:
        health_source = _FakeHealthSource(_health() if health is None else health)
    audit_repo = state_audit if state_audit is not None else _FakeStateAudit()
    service = StartupWriteAuthorizationService(
        system_state_repository=state_repo,  # type: ignore[arg-type]
        active_authorization_repository=auth_repo,  # type: ignore[arg-type]
        evidence_source=evidence_source,  # type: ignore[arg-type]
        health_source=health_source,  # type: ignore[arg-type]
        state_audit_repository=audit_repo,  # type: ignore[arg-type]
    )
    return service, state_repo, auth_repo, evidence_source, health_source, audit_repo



# ---------------------------------------------------------------------------
# 1. DTO / 常量冻结
# ---------------------------------------------------------------------------


def test_startup_evidence_redacts_and_validates_shapes() -> None:
    binding = Binding.from_mapping(_binding())
    bundle = _bundle_data(report=_final_report(binding=binding))
    evidence = StartupEvidence(bundle=bundle, current_binding=binding)
    assert evidence.bundle is bundle
    assert evidence.current_binding is binding
    assert repr(evidence) == "StartupEvidence(<redacted>)"
    with pytest.raises(InvalidArgumentError):
        StartupEvidence(
            bundle=bundle, current_binding=object()  # type: ignore[arg-type]
        )
    with pytest.raises(InvalidArgumentError):
        StartupEvidence(bundle=object(), current_binding=binding)  # type: ignore[arg-type]


def test_startup_revalidation_constants_frozen() -> None:
    from commerce_ops.application.system import write_authorization as module

    assert module.ACTION_REVALIDATE == "system.startup_revalidation"
    assert module.TOKEN_ACTIVE_AUTHORIZATION_MISSING == "active_authorization_missing"
    assert module.TOKEN_ACTIVE_AUTHORIZATION_UNREADABLE == "active_authorization_unreadable"
    assert module.TOKEN_EVIDENCE_UNAVAILABLE == "evidence_unavailable"
    assert module.TOKEN_BUNDLE_MANIFEST_DRIFT == "bundle_manifest_drift"
    assert module.TOKEN_REPORT_HASH_DRIFT == "report_hash_drift"
    assert module.TOKEN_HEALTH_UNAVAILABLE == "health_unavailable"


def test_service_rejects_invalid_arguments_without_io() -> None:
    service, state_repo, auth_repo, evidence_source, _, _ = _service()
    with pytest.raises(InvalidArgumentError):
        service.revalidate(object(), event_id="evt", occurred_at=_at(1))  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        service.revalidate(_operator(), event_id="", occurred_at=_at(1))
    with pytest.raises(InvalidArgumentError):
        service.revalidate(_operator(), event_id="evt with space", occurred_at=_at(1))
    # naive occurred_at → ValueError（与既有 DTO 时间约定一致）。
    with pytest.raises(ValueError):
        service.revalidate(_operator(), event_id="evt-1", occurred_at=_dt.datetime(2026, 1, 1))
    # 结构校验失败发生在任何状态读取/证据 IO 之前。
    assert state_repo.gets == 0
    assert auth_repo.calls == 0
    assert evidence_source.calls == 0


# ---------------------------------------------------------------------------
# 2. 只读状态：零证据 IO / 零写 / 零审计
# ---------------------------------------------------------------------------


def test_read_only_state_is_zero_evidence_io_and_zero_write() -> None:
    read_only = SystemRuntimeState(
        mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
        updated_at=_at(3),
        updated_by="admin-1",
        reason="previously downgraded",
    )
    state_repo = _FakeSystemState(state=read_only)
    report = _final_report()
    active = _authorization(report=report, bundle=_bundle_data(report=report), binding=Binding.from_mapping(_binding()))
    auth_repo = _FakeAuthRepository(active=active)
    service, state_repo, auth_repo, evidence_source, health_source, audit_repo = _service(
        states=state_repo, auth=auth_repo
    )
    result = service.revalidate(_operator(), event_id="evt-ro", occurred_at=_at(9))
    # 直接返回当前状态；除状态读取外零 IO（连活动授权/证据/健康都不触碰）。
    assert result == read_only
    assert state_repo.gets == 1
    assert auth_repo.calls == 0
    assert evidence_source.calls == 0
    assert health_source.calls == 0
    assert audit_repo.writes == []


def test_default_missing_state_is_read_only_noop() -> None:
    state_repo = _FakeSystemState()
    auth_repo = _FakeAuthRepository()
    service, state_repo, auth_repo, evidence_source, _, audit_repo = _service(
        states=state_repo, auth=auth_repo
    )
    result = service.revalidate(_operator(), event_id="evt-first", occurred_at=_at(1))
    assert result == SystemRuntimeState.default()
    assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert auth_repo.calls == 0
    assert evidence_source.calls == 0
    assert audit_repo.writes == []


# ---------------------------------------------------------------------------
# 3. WRITE_ENABLED：有效同绑定授权保持可写（零写/零新审计）
# ---------------------------------------------------------------------------


def test_valid_same_binding_authorization_keeps_write_enabled_no_writes(tmp_path) -> None:
    binding = Binding.from_mapping(_binding())
    report = _final_report(binding=binding)
    bundle = _bundle_data(report=report)
    authorization = _authorization(report=report, bundle=bundle, binding=binding)
    states = _FakeSystemState(state=_write_enabled())
    auth_repo = _FakeAuthRepository(active=authorization)
    evidence = StartupEvidence(bundle=bundle, current_binding=binding)
    service, states, auth_repo, evidence_source, health_source, audit_repo = _service(
        states=states,
        auth=auth_repo,
        evidence=_FakeEvidenceSource(evidence=evidence),
    )
    result = service.revalidate(_operator(), event_id="evt-valid", occurred_at=_at(9))
    # 保持 WRITE_ENABLED、返回当前持久状态、零写/零新审计。
    assert result == _write_enabled()
    assert result.mode is SystemRuntimeMode.WRITE_ENABLED
    assert auth_repo.calls == 1
    assert evidence_source.calls == 1
    assert evidence_source.collected == [authorization]
    assert health_source.calls == 1
    assert audit_repo.writes == []


# ---------------------------------------------------------------------------
# 4. 授权缺失/损坏与证据采集失败 → 原子降级只读
# ---------------------------------------------------------------------------


def _assert_downgraded(result: SystemRuntimeState, *, audit_repo: _FakeStateAudit) -> None:
    assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert len(audit_repo.writes) == 1
    written_state, event = audit_repo.writes[0]
    assert written_state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert event.result is AuditResult.FAILURE
    assert event.action == ACTION_REVALIDATE
    assert event.object_type == OBJECT_TYPE
    assert event.object_id == OBJECT_ID


def test_write_enabled_without_active_authorization_downgrades() -> None:
    states = _FakeSystemState(state=_write_enabled())
    auth_repo = _FakeAuthRepository(active=None)
    service, states, _, _, _, audit_repo = _service(states=states, auth=auth_repo)
    result = service.revalidate(_operator(), event_id="evt-missing", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    _, event = audit_repo.writes[0]
    assert event.change_summary["checks"] == [TOKEN_ACTIVE_AUTHORIZATION_MISSING]
    assert TOKEN_ACTIVE_AUTHORIZATION_MISSING in event.reason
    assert event.event_id == "evt-missing"
    assert event.actor == "operator-1"
    assert event.change_summary["previous_mode"] == "write_enabled"
    assert event.change_summary["new_mode"] == "maintenance_read_only"


def test_write_enabled_with_corrupt_authorization_downgrades() -> None:
    states = _FakeSystemState(state=_write_enabled())
    corrupt = ConfigurationError(
        "stored write authorization is corrupt",
        details={"reason": "corrupt_authorization"},
    )
    service, _, _, _, _, audit_repo = _service(
        states=states, auth=_FakeAuthRepository(error=corrupt)
    )
    result = service.revalidate(_operator(), event_id="evt-corrupt", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    _, event = audit_repo.writes[0]
    checks = event.change_summary["checks"]
    assert f"{TOKEN_ACTIVE_AUTHORIZATION_UNREADABLE}:corrupt_authorization" in checks
    # 公开错误不回显路径/正文/输入值。
    assert "/" not in f"{corrupt} | {corrupt!r} | {json.dumps(corrupt.to_public())}"


def test_write_enabled_with_unavailable_evidence_downgrades() -> None:
    states = _FakeSystemState(state=_write_enabled())
    binding = Binding.from_mapping(_binding())
    report = _final_report(binding=binding)
    bundle = _bundle_data(report=report)
    authorization = _authorization(report=report, bundle=bundle, binding=binding)
    auth_repo = _FakeAuthRepository(active=authorization)
    missing = ConfigurationError("the evidence bundle is not acceptable", details={"reason": "bundle_missing"})
    service, _, _, _, _, audit_repo = _service(
        states=states,
        auth=auth_repo,
        evidence=_FakeEvidenceSource(error=missing),
    )
    result = service.revalidate(_operator(), event_id="evt-bundle", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    _, event = audit_repo.writes[0]
    assert f"{TOKEN_EVIDENCE_UNAVAILABLE}:bundle_missing" in event.change_summary["checks"]
    assert "startup write revalidation failed:" in event.reason
    # 错误公开面不回显路径/正文。
    assert str(missing).count("/") == 0


def test_evidence_source_invalid_result_is_fail_closed() -> None:
    class _JunkEvidenceSource:
        """符合 Port 形状但返回非 StartupEvidence 的（错误接线）证据源。"""

        def __init__(self) -> None:
            self.calls = 0

        def collect(self, authorization: object) -> object:
            self.calls += 1
            return object()  # 不是 StartupEvidence

    binding = Binding.from_mapping(_binding())
    report = _final_report(binding=binding)
    bundle = _bundle_data(report=report)
    authorization = _authorization(report=report, bundle=bundle, binding=binding)
    states = _FakeSystemState(state=_write_enabled())
    junk = _JunkEvidenceSource()
    service = StartupWriteAuthorizationService(
        system_state_repository=states,  # type: ignore[arg-type]
        active_authorization_repository=_FakeAuthRepository(active=authorization),  # type: ignore[arg-type]
        evidence_source=junk,  # type: ignore[arg-type]
        health_source=_FakeHealthSource(_health()),  # type: ignore[arg-type]
        state_audit_repository=_FakeStateAudit(),  # type: ignore[arg-type]
    )
    # 服务层构造即窄校验：非符合形状的证据源直接拒绝。
    with pytest.raises(InvalidArgumentError):
        StartupWriteAuthorizationService(
            system_state_repository=states,  # type: ignore[arg-type]
            active_authorization_repository=_FakeAuthRepository(active=authorization),  # type: ignore[arg-type]
            evidence_source=object(),  # type: ignore[arg-type]
            health_source=_FakeHealthSource(_health()),  # type: ignore[arg-type]
            state_audit_repository=_FakeStateAudit(),  # type: ignore[arg-type]
        )
    audit = _FakeStateAudit()
    service = StartupWriteAuthorizationService(
        system_state_repository=states,  # type: ignore[arg-type]
        active_authorization_repository=_FakeAuthRepository(active=authorization),  # type: ignore[arg-type]
        evidence_source=junk,  # type: ignore[arg-type]
        health_source=_FakeHealthSource(_health()),  # type: ignore[arg-type]
        state_audit_repository=audit,  # type: ignore[arg-type]
    )
    result = service.revalidate(_operator(), event_id="evt-junk", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit)
    checks = audit.writes[0][1].change_summary["checks"]
    assert f"{TOKEN_EVIDENCE_UNAVAILABLE}:invalid_result" in checks


# ---------------------------------------------------------------------------
# 5. bundle/报告/绑定漂移 → 稳定 token + 降级
# ---------------------------------------------------------------------------


def _valid_evidence_setup() -> tuple[Binding, object, EvidenceBundleData, ActiveAuthorization]:
    binding = Binding.from_mapping(_binding())
    report = _final_report(binding=binding)
    bundle = _bundle_data(report=report)
    authorization = _authorization(report=report, bundle=bundle, binding=binding)
    return binding, report, bundle, authorization


def test_bundle_manifest_drift_downgrades() -> None:
    binding, report, bundle, authorization = _valid_evidence_setup()
    # 记录 manifest 为 {}，但重读 bundle 的 manifest 被改写 → bundle_manifest_drift。
    drifted_bundle = _bundle_data(report=report, manifest={"evidence/git/out.log": _h("log")})
    states = _FakeSystemState(state=_write_enabled())
    service, _, _, _, _, audit_repo = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=drifted_bundle, current_binding=binding)
        ),
    )
    result = service.revalidate(_operator(), event_id="evt-bm", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    checks = audit_repo.writes[0][1].change_summary["checks"]
    assert TOKEN_BUNDLE_MANIFEST_DRIFT in checks


def test_report_hash_drift_downgrades() -> None:
    binding, _report, bundle, authorization = _valid_evidence_setup()
    # 同绑定但内容不同的另一份有效最终报告（如 evidence 时间戳/内容重做）→ 报告哈希漂移。
    replaced = _final_report(binding=binding, report_id="final-0002")
    drifted_bundle = _bundle_data(report=replaced)
    assert drifted_bundle.report_sha256 != bundle.report_sha256
    states = _FakeSystemState(state=_write_enabled())
    service, _, _, _, _, audit_repo = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=drifted_bundle, current_binding=binding)
        ),
    )
    result = service.revalidate(_operator(), event_id="evt-rh", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    checks = audit_repo.writes[0][1].change_summary["checks"]
    assert TOKEN_REPORT_HASH_DRIFT in checks


@pytest.mark.parametrize(
    ("drift", "check"),
    [
        ({"source_commit": "2" * 40}, "binding_drift:source_commit"),
        ({"python_version": "3.12.10"}, "binding_drift:python_version"),
        ({"deps_lock_sha": _h("other-lock")}, "binding_drift:deps_lock_sha"),
        ({"data_root": {"realpath_hash": _h("other-root")}}, "binding_drift:data_root.realpath_hash"),
        ({"data_root": {"data_root_id": "root-9999"}}, "binding_drift:data_root.data_root_id"),
        ({"data_root": {"db_schema_version": "16"}}, "binding_db_schema_mismatch"),
        ({"fixture_hash": _h("other-fixture")}, "binding_drift:fixture_hash"),
    ],
)
def test_current_binding_drift_downgrades(tmp_path, drift: dict[str, object], check: str) -> None:
    binding, report, bundle, authorization = _valid_evidence_setup()
    drifted_binding = Binding.from_mapping(_binding(**drift))
    states = _FakeSystemState(state=_write_enabled())
    service, _, _, _, _, audit_repo = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=bundle, current_binding=drifted_binding)
        ),
    )
    result = service.revalidate(_operator(), event_id="evt-drift", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    checks = audit_repo.writes[0][1].change_summary["checks"]
    joined = ";".join(str(item) for item in checks)
    assert check in joined


@pytest.mark.parametrize(
    ("health", "check"),
    [
        (_health(schema_current=False), "system_schema_not_current"),
        (_health(database_version=16), "database_version_mismatch"),
        (_health(layout_safe=False), "data_root_layout_unsafe"),
        (_health(integrity_ok=False), "sqlite_integrity_failed"),
        (_health(integrity_ok=None), "sqlite_integrity_failed"),
        (_health(foreign_keys_ok=False), "foreign_keys_failed"),
        (_health(pending_journal_count=1), "pending_journal_present"),
        (_health(needs_review_journal_count=1), "needs_review_journal_present"),
        (_health(write_lock_free=False), "write_lock_not_free"),
        (_health(write_lock_free=None), "write_lock_not_free"),
    ],
)
def test_health_blockers_downgrade_reusing_s7_05a_rules(
    health: RuntimeHealth, check: str
) -> None:
    """启动复验走 S7-05A 同一套健康/report blocker 规则（不复制第二套）。"""
    binding, report, bundle, authorization = _valid_evidence_setup()
    states = _FakeSystemState(state=_write_enabled())
    service, _, _, _, _, audit_repo = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=bundle, current_binding=binding)
        ),
        health=health,
    )
    result = service.revalidate(_operator(), event_id="evt-health", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    checks = audit_repo.writes[0][1].change_summary["checks"]
    assert check in checks


def test_health_source_error_downgrades_not_swallowed() -> None:
    """健康采集抛稳定错误 → health_unavailable[:detail]，走原子降级（不绕过）。"""
    binding, report, bundle, authorization = _valid_evidence_setup()
    states = _FakeSystemState(state=_write_enabled())
    health_error = ConfigurationError(
        "health source is not available", details={"reason": "health_source_unavailable"}
    )
    service, states, _, _, _, audit_repo = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=bundle, current_binding=binding)
        ),
        health_source=_FakeHealthSource(error=health_error),
    )
    result = service.revalidate(_operator(), event_id="evt-health-error", occurred_at=_at(2))
    # 持久状态降级、FAILURE 审计生成，health 错误未绕过 _downgrade。
    _assert_downgraded(result, audit_repo=audit_repo)
    _, event = audit_repo.writes[0]
    checks = event.change_summary["checks"]
    assert f"health_unavailable:health_source_unavailable" in checks
    assert event.reason.startswith("startup write revalidation failed:")
    # 错误不回显路径/正文。
    assert "/" not in f"{health_error} | {json.dumps(health_error.to_public())}"


def test_health_source_invalid_result_downgrades() -> None:
    """健康采集返回非 RuntimeHealth → health_unavailable:invalid_result 走降级。"""
    binding, report, bundle, authorization = _valid_evidence_setup()
    states = _FakeSystemState(state=_write_enabled())
    service, states, _, _, _, audit_repo = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=bundle, current_binding=binding)
        ),
        health_source=_FakeHealthSource(health={"schema_current": True}),  # type: ignore[arg-type]
    )
    result = service.revalidate(_operator(), event_id="evt-health-junk", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    checks = audit_repo.writes[0][1].change_summary["checks"]
    assert "health_unavailable:invalid_result" in checks


def test_health_source_programmer_error_propagates() -> None:
    """非 CommerceOpsError 的程序错误不吞：直接向上传播（启动失败，fail-closed）。"""
    binding, report, bundle, authorization = _valid_evidence_setup()
    states = _FakeSystemState(state=_write_enabled())
    service, states, _, _, _, audit_repo = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=bundle, current_binding=binding)
        ),
        health_source=_FakeHealthSource(error=RuntimeError("programmer bug")),
    )
    with pytest.raises(RuntimeError):
        service.revalidate(_operator(), event_id="evt-health-bug", occurred_at=_at(2))
    # 未降级、无半写（异常即阻断启动，调用方不会继续以 WRITE_ENABLED 运行）。
    assert states.state.mode is SystemRuntimeMode.WRITE_ENABLED
    assert audit_repo.writes == []


def test_health_unavailable_downgrade_persistence_failure_still_propagates() -> None:
    """健康不可用触发的降级：持久化失败仍向上传播（不伪称已降级）。"""
    binding, report, bundle, authorization = _valid_evidence_setup()
    states = _FakeSystemState(state=_write_enabled())
    storage_error = ConfigurationError("storage", details={"reason": "storage_unavailable"})
    service, states, _, _, _, _ = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=bundle, current_binding=binding)
        ),
        health_source=_FakeHealthSource(
            error=ConfigurationError("health down", details={"reason": "health_source_unavailable"})
        ),
        state_audit=_FakeStateAudit(error=storage_error),
    )
    with pytest.raises(CommerceOpsError) as exc_info:
        service.revalidate(_operator(), event_id="evt-health-persist", occurred_at=_at(2))
    assert exc_info.value is storage_error
    assert states.state.mode is SystemRuntimeMode.WRITE_ENABLED


def test_invalid_final_report_downgrades_via_shared_rules() -> None:
    """重读 bundle 的报告字节被篡改（自哈希失效）→ 共享判定 report_invalid。"""
    binding, report, bundle, authorization = _valid_evidence_setup()
    tampered = bytearray(report.canonical_json)  # type: ignore[attr-defined]
    tampered[tampered.find(b'"git"') + 1] = ord("G")
    invalid_bundle = _bundle_data(
        report=report, report_bytes=bytes(tampered)
    )
    states = _FakeSystemState(state=_write_enabled())
    service, _, _, _, _, audit_repo = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=invalid_bundle, current_binding=binding)
        ),
    )
    result = service.revalidate(_operator(), event_id="evt-tamper", occurred_at=_at(2))
    _assert_downgraded(result, audit_repo=audit_repo)
    checks = audit_repo.writes[0][1].change_summary["checks"]
    assert any("report_invalid" in str(item) for item in checks)


def test_downgrade_persistence_failure_raises_and_never_pretends() -> None:
    """降级持久化失败 → 异常向上传播（阻止服务启动），不伪称已降级。"""
    binding, report, bundle, authorization = _valid_evidence_setup()
    drifted_binding = Binding.from_mapping(_binding(source_commit="2" * 40))
    states = _FakeSystemState(state=_write_enabled())
    storage_error = ConfigurationError("storage", details={"reason": "storage_unavailable"})
    service, states, _, _, _, _ = _service(
        states=states,
        auth=_FakeAuthRepository(active=authorization),
        evidence=_FakeEvidenceSource(
            evidence=StartupEvidence(bundle=bundle, current_binding=drifted_binding)
        ),
        state_audit=_FakeStateAudit(error=storage_error),
    )
    with pytest.raises(CommerceOpsError) as exc_info:
        service.revalidate(_operator(), event_id="evt-fail-persist", occurred_at=_at(2))
    assert exc_info.value is storage_error
    # 原状态未被抹除（没有半写/伪降级）。
    assert states.state.mode is SystemRuntimeMode.WRITE_ENABLED


# ---------------------------------------------------------------------------
# 6. 真实 SQLite + 真实证据源/健康源（端到端）
# ---------------------------------------------------------------------------


def _seed_runtime(tmp_path) -> tuple[RuntimeConfig, DataPaths, SQLiteDatabase]:
    config = RuntimeConfig(
        data_root=str(tmp_path / "root-data"),
        secrets_root=str(tmp_path / "root-secrets"),
    )
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(paths.db_path)
    database.migrate()
    return config, paths, database


def _fake_git_repo(repo_root: str) -> None:
    os.makedirs(os.path.join(repo_root, ".git", "refs", "heads"), exist_ok=True)
    with open(os.path.join(repo_root, ".git", "HEAD"), "wb") as handle:
        handle.write(b"ref: refs/heads/main\n")
    with open(os.path.join(repo_root, ".git", "refs", "heads", "main"), "wb") as handle:
        handle.write(f"{COMMIT}\n".encode("utf-8"))


def _write_file(path: str, content: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)


def _write_bundle(bundle_dir: str, report: object, *, manifest: dict[str, str] | None = None) -> None:
    raw = report.canonical_json  # type: ignore[attr-defined]
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), raw)
    _write_file(
        os.path.join(bundle_dir, "evidence-manifest.json"),
        canonical_dumps(dict(manifest) if manifest is not None else {}),
    )


def _real_environment(tmp_path) -> tuple[dict[str, object], dict[str, object]]:
    """真实 tmp 环境：数据根 + repo(.git/uv.lock) + bundle；返回 (构建物, 真实组件)。"""
    config, paths, database = _seed_runtime(tmp_path)
    repo_root = str(tmp_path / "repo")
    os.makedirs(repo_root, exist_ok=True)
    _fake_git_repo(repo_root)
    _write_file(os.path.join(repo_root, "uv.lock"), b"lock-bytes-v1\n")
    bundle_dir = os.path.join(paths.real_data_root, "evidence-bundle")
    # 先探测真实绑定（manifest 指纹 = {}），再用它组装有效最终报告。
    probe0 = RuntimeBindingProbe(
        repo_root=repo_root, config=config, manifest_sha256=manifest_sha256({})
    )
    real_binding = probe0.current_binding()
    report = _final_report(binding=real_binding)
    _write_bundle(bundle_dir, report)
    reader = EvidenceBundleReader()
    bundle = reader.read(bundle_dir)

    states = SQLiteSystemStateRepository(database)
    store = SQLiteWriteAuthorizationStore(database)
    audits = SQLiteAuditEventRepository(database)
    state_audit = SQLiteSystemStateAuditRepository(database)
    evidence_source = RuntimeStartupEvidenceSource(repo_root=repo_root, config=config)
    health_source = SqliteRuntimeHealthSource(
        database=database,
        lock_path=paths.db_path + ".lock",
        managed_dirs=paths.managed_dirs,
    )
    built = {
        "config": config,
        "paths": paths,
        "database": database,
        "repo_root": repo_root,
        "bundle_dir": bundle_dir,
        "binding": real_binding,
        "report": report,
        "bundle": bundle,
    }
    components = {
        "states": states,
        "store": store,
        "audits": audits,
        "state_audit": state_audit,
        "evidence_source": evidence_source,
        "health_source": health_source,
    }
    return built, components


def _persist_authorization(
    built: dict[str, object], components: dict[str, object], *, event_id: str = "evt-enable-1"
) -> ActiveAuthorization:
    report = built["report"]
    bundle = built["bundle"]
    authorization = ActiveAuthorization(
        report_sha256=report.report_sha256,  # type: ignore[attr-defined]
        binding=built["binding"],  # type: ignore[arg-type]
        bundle_dir=built["bundle_dir"],  # type: ignore[arg-type]
        bundle_manifest_sha256=bundle.manifest_sha256,
        authorized_by="admin-1",
        authorized_at=_at(1),
        reason="stage 7 gates passed",
    )
    components["store"].commit_authorization(  # type: ignore[union-attr]
        _write_enabled(),
        authorization,
        AuditEvent(
            event_id=event_id,
            actor="admin-1",
            source=Source.CLI,
            action="system.enable_writes",
            object_type="system.authorization",
            object_id="active",
            result=AuditResult.SUCCESS,
            reason="stage 7 gates passed",
            occurred_at=_at(1),
        ),
    )
    return authorization


def _real_service(built: dict[str, object], components: dict[str, object]) -> StartupWriteAuthorizationService:
    return StartupWriteAuthorizationService(
        system_state_repository=components["states"],  # type: ignore[arg-type]
        active_authorization_repository=components["store"],  # type: ignore[arg-type]
        evidence_source=components["evidence_source"],  # type: ignore[arg-type]
        health_source=components["health_source"],  # type: ignore[arg-type]
        state_audit_repository=components["state_audit"],  # type: ignore[arg-type]
    )


def test_real_environment_valid_restart_keeps_write_enabled_zero_new_audit(tmp_path) -> None:
    built, components = _real_environment(tmp_path)
    _persist_authorization(built, components)
    service = _real_service(built, components)
    result = service.revalidate(_operator(), event_id="evt-startup-1", occurred_at=_at(9))
    assert result.mode is SystemRuntimeMode.WRITE_ENABLED
    # 有效同绑定重启：零新审计（只有 enable 一条），授权记录不变。
    events = components["audits"].list(limit=10)  # type: ignore[union-attr]
    assert len(events) == 1
    assert events[0].event_id == "evt-enable-1"
    active = components["store"].get_active()  # type: ignore[union-attr]
    assert active is not None and active.authorized_at == _at(1)


def test_real_environment_binding_drift_downgrades_and_persists(tmp_path) -> None:
    built, components = _real_environment(tmp_path)
    _persist_authorization(built, components)
    service = _real_service(built, components)
    # 代码/依赖漂移：uv.lock 内容变化 → 当前绑定 deps_lock_sha 与授权绑定不一致。
    _write_file(os.path.join(built["repo_root"], "uv.lock"), b"lock-bytes-v2\n")  # type: ignore[arg-type]
    result = service.revalidate(_operator(), event_id="evt-startup-drift", occurred_at=_at(10))
    assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    # 持久降级：新连接读到同一只读状态；审计含 FAILURE 事件（可追溯）。
    db_path = built["database"].path  # type: ignore[union-attr]
    reopened = SQLiteSystemStateRepository(SQLiteDatabase(db_path)).get()
    assert reopened == result
    assert reopened.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    failure = components["audits"].get("evt-startup-drift")  # type: ignore[union-attr]
    assert failure is not None
    assert failure.result is AuditResult.FAILURE
    assert failure.action == "system.startup_revalidation"
    checks = failure.change_summary["checks"]
    assert any("binding_drift" in str(item) for item in checks)
    # 再次启动（漂移仍在）：已只读 → 零证据 IO 之外无新事件。
    again = service.revalidate(_operator(), event_id="evt-startup-drift-2", occurred_at=_at(11))
    assert again == reopened
    assert components["audits"].get("evt-startup-drift-2") is None  # type: ignore[union-attr]


def test_real_environment_bundle_tamper_downgrades(tmp_path) -> None:
    built, components = _real_environment(tmp_path)
    _persist_authorization(built, components)
    service = _real_service(built, components)
    # bundle 报告文件被改写（非 canonical JSON）→ 证据源 fail-closed。
    _write_file(
        os.path.join(built["bundle_dir"], "final-gate-report.json"), b'{"broken": '  # type: ignore[arg-type]
    )
    result = service.revalidate(_operator(), event_id="evt-startup-tamper", occurred_at=_at(12))
    assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    failure = components["audits"].get("evt-startup-tamper")  # type: ignore[union-attr]
    assert failure is not None and failure.result is AuditResult.FAILURE
    checks = failure.change_summary["checks"]
    assert any(str(item).startswith(f"{TOKEN_EVIDENCE_UNAVAILABLE}:") for item in checks)


def test_real_environment_downgrade_transaction_conflict_blocks_startup(tmp_path) -> None:
    """降级写入因重复 event_id 冲突整体回滚：状态不被降级、异常阻止启动。"""
    built, components = _real_environment(tmp_path)
    _persist_authorization(built, components)
    service = _real_service(built, components)
    # 先让证据漂移（uv.lock 变化 → 需要降级），但 event_id 已被占用（enable 审计事件不同
    # action 的 id 无关，这里直接预占一个 audit event）。
    components["audits"].append(  # type: ignore[union-attr]
        AuditEvent(
            event_id="evt-startup-dup",
            actor="admin-1",
            source=Source.CLI,
            action="system.enable_writes",
            object_type="system.authorization",
            object_id="active",
            result=AuditResult.DENIED,
            reason="probe",
            occurred_at=_at(2),
        )
    )
    _write_file(os.path.join(built["repo_root"], "uv.lock"), b"lock-bytes-v3\n")  # type: ignore[arg-type]
    with pytest.raises(ConflictError):
        service.revalidate(_operator(), event_id="evt-startup-dup", occurred_at=_at(10))
    # 事务整体回滚：状态仍 WRITE_ENABLED（绝不半写/伪降级），审计保持 2 条。
    persisted = components["states"].get()  # type: ignore[union-attr]
    assert persisted.mode is SystemRuntimeMode.WRITE_ENABLED
    assert len(components["audits"].list(limit=10)) == 2  # type: ignore[union-attr]


def test_real_environment_health_unavailable_downgrades_and_persists(tmp_path) -> None:
    """真实 SQLite：健康采集抛稳定错误 → 持久只读 + FAILURE 审计（health_unavailable）。"""
    built, components = _real_environment(tmp_path)
    _persist_authorization(built, components)
    health_error = ConfigurationError("health down", details={"reason": "health_probe_failed"})
    service = StartupWriteAuthorizationService(
        system_state_repository=components["states"],  # type: ignore[arg-type]
        active_authorization_repository=components["store"],  # type: ignore[arg-type]
        evidence_source=components["evidence_source"],  # type: ignore[arg-type]
        health_source=_FakeHealthSource(error=health_error),  # type: ignore[arg-type]
        state_audit_repository=components["state_audit"],  # type: ignore[arg-type]
    )
    result = service.revalidate(_operator(), event_id="evt-health-real", occurred_at=_at(10))
    assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    db_path = built["database"].path  # type: ignore[union-attr]
    reopened = SQLiteSystemStateRepository(SQLiteDatabase(db_path)).get()
    assert reopened == result
    failure = components["audits"].get("evt-health-real")  # type: ignore[union-attr]
    assert failure is not None
    assert failure.result is AuditResult.FAILURE
    assert failure.action == "system.startup_revalidation"
    assert "health_unavailable:health_probe_failed" in failure.change_summary["checks"]
    # 已只读后再次启动：只读快照路径零证据 IO/零新审计。
    again = service.revalidate(_operator(), event_id="evt-health-real-2", occurred_at=_at(11))
    assert again == reopened
    assert components["audits"].get("evt-health-real-2") is None  # type: ignore[union-attr]


def test_real_environment_health_invalid_result_downgrades_and_persists(tmp_path) -> None:
    """真实 SQLite：健康采集返回非健康对象 → 持久只读 + FAILURE 审计。"""
    built, components = _real_environment(tmp_path)
    _persist_authorization(built, components)
    service = StartupWriteAuthorizationService(
        system_state_repository=components["states"],  # type: ignore[arg-type]
        active_authorization_repository=components["store"],  # type: ignore[arg-type]
        evidence_source=components["evidence_source"],  # type: ignore[arg-type]
        health_source=_FakeHealthSource(health={"schema_current": True}),  # type: ignore[arg-type]
        state_audit_repository=components["state_audit"],  # type: ignore[arg-type]
    )
    result = service.revalidate(_operator(), event_id="evt-health-junk-real", occurred_at=_at(10))
    assert result.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    reopened = SQLiteSystemStateRepository(SQLiteDatabase(built["database"].path)).get()  # type: ignore[union-attr]
    assert reopened == result
    failure = components["audits"].get("evt-health-junk-real")  # type: ignore[union-attr]
    assert failure is not None and failure.result is AuditResult.FAILURE
    assert "health_unavailable:invalid_result" in failure.change_summary["checks"]


def test_real_health_source_counts_and_lock(tmp_path) -> None:
    built, _components = _real_environment(tmp_path)
    health_source = SqliteRuntimeHealthSource(
        database=built["database"],  # type: ignore[arg-type]
        lock_path=built["paths"].db_path + ".lock",  # type: ignore[union-attr]
        managed_dirs=built["paths"].managed_dirs,  # type: ignore[union-attr]
    )
    health = health_source.snapshot()
    assert health.schema_current is True
    assert health.integrity_ok is True
    assert health.foreign_keys_ok is True
    assert health.pending_journal_count == 0
    assert health.needs_review_journal_count == 0
    assert health.write_lock_free is True
    # 占用全局写锁（真实 flock）→ write_lock_free False（fail-closed 降级依据）。
    lock_path = built["paths"].db_path + ".lock"  # type: ignore[union-attr]
    with open(lock_path, "wb") as handle:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = health_source.snapshot()
        assert busy.write_lock_free is False
