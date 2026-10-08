"""S7-05A 写入授权核心定向测试（``application.system.write_authorization`` +
``infrastructure.system`` 的 evidence/probe/health/store）。

覆盖（全部用 tmp_path 临时数据根与合成 final report/artifact；绝不读取正式
运行态/真实凭证，绝不执行真实 enable-writes）：

- 冻结常量/DTO：bundle 文件名、活动授权与 bundle DTO 的严格校验与 redacted
  repr；``manifest_sha256`` 确定性。
- EvidenceBundleReader 安全矩阵：成功 bundle、缺文件、报告/工件/中间目录符号
  链接、路径逃逸/绝对路径条目、manifest 哈希与内容不符、目录占位、重复 JSON
  键/NaN/顶层非对象、origins 名称/id 不符；全部稳定拒绝且不回显路径/正文。
- WriteAuthorizationService（fake 存储/健康/探针 + 合成证据）：
  成功授权（三方原子提交内容）、非 CLI/非 Admin 拒绝、探针缺源、报告类别/
  缺维度/阻断/自哈希篡改/绑定漂移/复用出处缺失/manifest 缺失、健康不通过
  （schema/台账/布局/integrity/fk/pending/needs_review/lock）、拒绝保持原
  状态与零提交、同一有效授权幂等 no-op、审计失败不开放写入。
- 真实 SQLite 原子性：成功 = authorization + system_state + audit 单事务可见；
  重复 event_id 冲突整体回滚（三方都不变）；损坏行 fail-closed；被拒后模式
  保持 maintenance_read_only 且无授权行。
- RuntimeHealthSource / RuntimeBindingProbe（真实探针：合成 .git/uv.lock/
  数据根）缺源 fail-closed、字段确定性派生。

本文件只用 tmp_path + 标准库 + 合成 fixture。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import sqlite3
import stat

import pytest

from commerce_ops.application.acceptance import (
    DIMENSION_ORDER,
    Binding,
    FinalGateReport,
    ReportKind,
    assemble_report,
    canonical_dumps,
    canonical_loads,
)
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.system import (
    SystemRuntimeMode,
    SystemRuntimeState,
    SystemStateRepository,
)
from commerce_ops.application.system.write_authorization import (
    ActiveAuthorization,
    ActiveAuthorizationRepository,
    AuthorizationCommitRepository,
    BindingProbe,
    EvidenceBundleData,
    RuntimeHealth,
    RuntimeHealthSource,
    WriteAuthorizationService,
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
    SQLiteSystemStateRepository,
    SQLiteWriteAuthorizationStore,
    config_hash_of,
    data_root_id_of,
    data_root_realpath_hash,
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
            "db_schema_version": "22",
            "migration_head": "22:create-channel-command-idempotency",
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


def _assemble(
    *,
    kind: ReportKind | str = ReportKind.MIGRATION_REPLICA,
    binding_map: dict[str, object] | None = None,
    evidence_list: list[dict[str, object]] | None = None,
    report_id: str = "final-0001",
    origins: dict[str, FinalGateReport] | None = None,
    manifest: dict[str, str] | None = None,
) -> FinalGateReport:
    return assemble_report(
        report_id=report_id,
        kind=kind,
        binding=binding_map if binding_map is not None else _binding(),
        evidence=evidence_list if evidence_list is not None else _full_evidence(),
        generated_by={"actor": "codex", "source": "codex_manual"},
        generated_at="2026-09-08T10:00:00+00:00",
        artifact_manifest=manifest,
        reuse_origins=(
            {report_id: report for report_id, report in origins.items()} if origins else None
        ),
    )


def _final_report(binding_map: dict[str, object] | None = None) -> FinalGateReport:
    return _assemble(binding_map=binding_map)


def _cli_admin(actor: str = "admin-1", **overrides: object) -> ExecutionContext:
    values: dict[str, object] = {
        "actor": actor,
        "source": Source.CLI,
        "capabilities": capabilities_for_role(Role.ADMIN),
        "request_id": "req-enable-1",
    }
    values.update(overrides)
    return ExecutionContext(**values)  # type: ignore[arg-type]


def _health(**overrides: object) -> RuntimeHealth:
    values: dict[str, object] = {
        "schema_current": True,
        "database_version": 22,
        "registry_version": 22,
        "layout_safe": True,
        "integrity_ok": True,
        "foreign_keys_ok": True,
        "pending_journal_count": 0,
        "needs_review_journal_count": 0,
        "write_lock_free": True,
    }
    values.update(overrides)
    return RuntimeHealth(**values)  # type: ignore[arg-type]


def _bundle_from_report(
    tmp_path,
    report: FinalGateReport,
    *,
    manifest: dict[str, str] | None = None,
    origins: dict[str, FinalGateReport] | None = None,
    bundle_dir: str | None = None,
) -> EvidenceBundleData:
    """从合成报告直接构造 EvidenceBundleData（绕过文件读取，服务层语义测试用）。"""
    resolved = bundle_dir if bundle_dir is not None else str(tmp_path / "bundle")
    clean_manifest = dict(manifest) if manifest is not None else {}
    clean_origins: dict[str, dict[str, object]] = {}
    if origins:
        for report_id, origin in origins.items():
            clean_origins[report_id] = origin.to_report_mapping()
    mapping = report.to_report_mapping()
    return EvidenceBundleData(
        bundle_dir=resolved,
        report_bytes=report.canonical_json,
        report=mapping,
        manifest=clean_manifest,
        manifest_sha256=manifest_sha256(clean_manifest),
        origins=clean_origins,
    )


def _write_file(path: str, content: bytes) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)


def _canonical(content: object) -> bytes:
    return canonical_dumps(content)


# ---------------------------------------------------------------- fakes


class _FakeSystemState:
    def __init__(self, state: SystemRuntimeState | None = None) -> None:
        self._state = state if state is not None else SystemRuntimeState.default()

    @property
    def state(self) -> SystemRuntimeState:
        return self._state

    def get(self) -> SystemRuntimeState:
        return self._state

    def set(self, state: SystemRuntimeState) -> None:
        self._state = state

    def replace(self, state: SystemRuntimeState) -> None:  # pragma: no cover - Protocol 面
        self.set(state)


class _FakeAudit:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.events: list[AuditEvent] = []
        self._error = error

    def append(self, event: AuditEvent) -> None:
        if self._error is not None:
            raise self._error
        if any(existing.event_id == event.event_id for existing in self.events):
            raise ConflictError(
                "audit event already exists",
                details={"reason": "duplicate_event_id"},
            )
        self.events.append(event)

    def get(self, event_id: str) -> AuditEvent | None:  # pragma: no cover
        for event in self.events:
            if event.event_id == event_id:
                return event
        return None

    def list(self, *, limit: int) -> list[AuditEvent]:  # pragma: no cover
        return self.events[:limit]


class _FakeHealthSource:
    def __init__(self, health: RuntimeHealth) -> None:
        self._health = health
        self.calls = 0

    def snapshot(self) -> RuntimeHealth:
        self.calls += 1
        return self._health


class _FakeProbe:
    def __init__(self, binding: object = None, *, error: Exception | None = None) -> None:
        self._binding = binding
        self._error = error
        self.calls = 0

    def current_binding(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._binding


class _FakeStore:
    """记录三方提交、保存活动授权的 Fake（ActiveAuthorizationRepository +
    AuthorizationCommitRepository）。"""

    def __init__(
        self,
        *,
        active: ActiveAuthorization | None = None,
        get_error: Exception | None = None,
        commit_error: Exception | None = None,
        state_repo: _FakeSystemState | None = None,
    ) -> None:
        self._active = active
        self._get_error = get_error
        self._commit_error = commit_error
        self._state_repo = state_repo
        self.commits: list[tuple[SystemRuntimeState, ActiveAuthorization, AuditEvent]] = []

    def get_active(self) -> ActiveAuthorization | None:
        if self._get_error is not None:
            raise self._get_error
        return self._active

    def commit_authorization(
        self,
        state: SystemRuntimeState,
        authorization: ActiveAuthorization,
        event: AuditEvent,
    ) -> None:
        if self._commit_error is not None:
            raise self._commit_error
        self.commits.append((state, authorization, event))
        self._active = authorization
        if self._state_repo is not None:
            self._state_repo.set(state)


def _service(
    *,
    state: _FakeSystemState | None = None,
    store: _FakeStore | None = None,
    audit: _FakeAudit | None = None,
    health: RuntimeHealth | None = None,
) -> tuple[WriteAuthorizationService, _FakeSystemState, _FakeStore, _FakeAudit]:
    states = state if state is not None else _FakeSystemState()
    stores = store if store is not None else _FakeStore(state_repo=states)
    audits = audit if audit is not None else _FakeAudit()
    if health is None:
        health = _health()
    service = WriteAuthorizationService(
        system_state_repository=states,  # type: ignore[arg-type]
        audit_repository=audits,  # type: ignore[arg-type]
        active_authorization_repository=stores,  # type: ignore[arg-type]
        commit_repository=stores,  # type: ignore[arg-type]
        health_source=_FakeHealthSource(health),  # type: ignore[arg-type]
    )
    return service, states, stores, audits


def _assert_public_safe(error: CommerceOpsError) -> None:
    blob = f"{error} | {error!r} | {json.dumps(error.to_public(), sort_keys=True)}"
    for forbidden in ("/tmp", str(_dt.datetime), "report.json", "workspace", "secrets"):
        assert forbidden not in blob


# ---------------------------------------------------------------------------
# 1. 常量 / DTO / manifest 指纹
# ---------------------------------------------------------------------------


def test_bundle_file_constants_frozen() -> None:
    from commerce_ops.application.system.write_authorization import (
        MANIFEST_FILE,
        ORIGINS_DIR,
        REPORT_FILE,
    )

    assert REPORT_FILE == "final-gate-report.json"
    assert MANIFEST_FILE == "evidence-manifest.json"
    assert ORIGINS_DIR == "origins"


def test_manifest_sha256_is_deterministic_canonical() -> None:
    a = {"evidence/git/scan.log": _h("log"), "evidence/a/1.txt": _h("1")}
    b = {"evidence/a/1.txt": _h("1"), "evidence/git/scan.log": _h("log")}
    assert manifest_sha256(a) == manifest_sha256(b)
    assert len(manifest_sha256(a)) == 64
    assert manifest_sha256({}) != manifest_sha256(a)


def test_evidence_bundle_data_validates_shapes_and_redacts_repr(tmp_path) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    assert bundle.report_sha256 == report.report_sha256
    assert bundle.bundle_dir == str(tmp_path / "bundle")
    assert repr(bundle) == "EvidenceBundleData(<redacted>)"
    # manifest 非法条目在构造时拒绝（形状层面）
    bad = report.to_report_mapping()
    with pytest.raises(InvalidArgumentError):
        EvidenceBundleData(
            bundle_dir=str(tmp_path),
            report_bytes=report.canonical_json,
            report=bad,
            manifest={"../escape": _h("x")},  # type: ignore[arg-type]
            manifest_sha256=_h("x"),
            origins={},
        )
    with pytest.raises(InvalidArgumentError):
        EvidenceBundleData(
            bundle_dir=str(tmp_path),
            report_bytes=report.canonical_json,
            report=bad,
            manifest={"a.txt": "not-a-hash"},  # type: ignore[arg-type]
            manifest_sha256=_h("x"),
            origins={},
        )


def test_active_authorization_validates_and_redacts(tmp_path) -> None:
    binding = Binding.from_mapping(_binding())
    authorization = ActiveAuthorization(
        report_sha256=_final_report().report_sha256,
        binding=binding,
        bundle_dir=str(tmp_path),
        bundle_manifest_sha256=manifest_sha256({}),
        authorized_by="admin-1",
        authorized_at=_at(1),
        reason="stage 7 gates passed",
    )
    assert authorization.authorized_by == "admin-1"
    assert repr(authorization) == "ActiveAuthorization(<redacted>)"
    assert authorization.matches(
        report_sha256=authorization.report_sha256,
        binding=authorization.binding,
        bundle_dir=str(tmp_path),
        bundle_manifest_sha256=authorization.bundle_manifest_sha256,
    )
    assert not authorization.matches(
        report_sha256="b" * 64,
        binding=authorization.binding,
        bundle_dir=str(tmp_path),
        bundle_manifest_sha256=authorization.bundle_manifest_sha256,
    )


def test_runtime_health_frozen_fields() -> None:
    health = _health()
    assert health.schema_current is True
    with pytest.raises(Exception):
        health.schema_current = False  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 2. EvidenceBundleReader 安全矩阵（真实 tmp bundle 文件）
# ---------------------------------------------------------------------------


def _bundle_with_artifact(report: FinalGateReport, *, dirname: str, sha: str) -> dict[str, str]:
    """把单条 passed evidence 带 artifact 的报告与对应 manifest 值组合。"""
    return {dirname: sha}


def test_reader_reads_valid_bundle(tmp_path) -> None:
    log_sha = sha256_hex(b"log-bytes")
    report = _assemble(
        evidence_list=[
            _evidence("git", artifacts=[{"path": "evidence/git/out.log", "sha256": log_sha, "kind": "log"}])
        ]
        + _full_evidence()[1:],
        manifest={"evidence/git/out.log": log_sha},
    )
    bundle_dir = str(tmp_path / "bundle-ok")
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json)
    _write_file(
        os.path.join(bundle_dir, "evidence-manifest.json"),
        _canonical({"evidence/git/out.log": log_sha}),
    )
    _write_file(os.path.join(bundle_dir, "evidence", "git", "out.log"), b"log-bytes")
    bundle = EvidenceBundleReader().read(bundle_dir)
    assert bundle.report_sha256 == report.report_sha256
    assert bundle.manifest == {"evidence/git/out.log": log_sha}
    assert bundle.manifest_sha256 == manifest_sha256({"evidence/git/out.log": log_sha})
    assert bundle.bundle_dir == os.path.realpath(bundle_dir)


def test_reader_rejects_symlink_bundle_root(tmp_path) -> None:
    real = tmp_path / "real-bundle"
    _write_file(str(real / "final-gate-report.json"), _final_report().canonical_json)
    _write_file(str(real / "evidence-manifest.json"), _canonical({}))
    link = tmp_path / "link-bundle"
    os.symlink(real, link)
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(str(link))
    assert exc_info.value.details == {"reason": "bundle_path_symlink"}


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("final-gate-report.json", "report_missing"),
        ("evidence-manifest.json", "manifest_missing"),
    ],
)
def test_reader_rejects_missing_documents(tmp_path, missing: str, reason: str) -> None:
    bundle_dir = str(tmp_path / "bundle-missing")
    os.makedirs(bundle_dir)
    report = _final_report()
    for name, content in (
        ("final-gate-report.json", report.canonical_json),
        ("evidence-manifest.json", _canonical({})),
    ):
        if name != missing:
            _write_file(os.path.join(bundle_dir, name), content)
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": reason}


def _report_with_artifact(log_bytes: bytes) -> tuple[FinalGateReport, str]:
    """报告（git 维带 artifact）+ 该 artifact 的真实 sha。"""
    sha = sha256_hex(log_bytes)
    report = _assemble(
        evidence_list=[
            _evidence("git", artifacts=[{"path": "evidence/git/out.log", "sha256": sha, "kind": "log"}])
        ]
        + _full_evidence()[1:],
        manifest={"evidence/git/out.log": sha},
    )
    return report, sha


def test_reader_rejects_symlink_documents_and_artifacts(tmp_path) -> None:
    report, sha = _report_with_artifact(b"payload")
    bundle_dir = str(tmp_path / "bundle-symlinks")
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json)
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({"evidence/git/out.log": sha}))
    os.makedirs(os.path.join(bundle_dir, "evidence", "git"))
    target = tmp_path / "payload-elsewhere"
    _write_file(str(target), b"payload")
    os.symlink(target, os.path.join(bundle_dir, "evidence", "git", "out.log"))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "artifact_symlink"}
    # 中间目录符号链接同样拒绝
    os.unlink(os.path.join(bundle_dir, "evidence", "git", "out.log"))
    os.rmdir(os.path.join(bundle_dir, "evidence", "git"))
    os.rmdir(os.path.join(bundle_dir, "evidence"))
    outside = tmp_path / "outside"
    os.makedirs(str(outside / "git"))
    _write_file(str(outside / "git" / "out.log"), b"payload")
    os.symlink(outside, os.path.join(bundle_dir, "evidence"))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "artifact_symlink"}


def test_reader_rejects_manifest_hash_mismatch_and_non_regular(tmp_path) -> None:
    report, sha = _report_with_artifact(b"payload")
    bundle_dir = str(tmp_path / "bundle-mismatch")
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json)
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({"evidence/git/out.log": sha}))
    _write_file(os.path.join(bundle_dir, "evidence", "git", "out.log"), b"tampered-bytes")
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "manifest_hash_mismatch"}
    # 目录占位 artifact
    os.remove(os.path.join(bundle_dir, "evidence", "git", "out.log"))
    os.makedirs(os.path.join(bundle_dir, "evidence", "git", "out.log"))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "artifact_not_regular"}


def test_reader_rejects_path_escape_manifest_entries(tmp_path) -> None:
    report = _final_report()
    bundle_dir = str(tmp_path / "bundle-escape")
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json)
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({"../escape.log": _h("x")}))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "invalid_manifest_path"}
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({"/abs/escape.log": _h("x")}))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "invalid_manifest_path"}
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({"a\\b.log": _h("x")}))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "invalid_manifest_path"}


@pytest.mark.parametrize(
    ("doc", "reason"),
    [
        ("duplicate keys", b'{"a":1,"a":2}'),
        ("nan", b'{"a":NaN}'),
        ("infinity", b'{"a":Infinity}'),
    ],
)
def test_reader_rejects_non_canonical_report_json(tmp_path, doc: str, reason: bytes) -> None:
    bundle_dir = str(tmp_path / f"bundle-badjson-{doc.replace(' ', '-')}")
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), reason)
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({}))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "report_invalid_json"}
    # 顶层非对象
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), _canonical([1, 2]))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "report_not_object"}


def test_reader_rejects_non_canonical_manifest_and_origins_mismatch(tmp_path) -> None:
    report = _final_report()
    bundle_dir = str(tmp_path / "bundle-badmanifest")
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json)
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), b'{"a":1,"a":2}')
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "manifest_invalid_json"}
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({"a.txt": "ZZ" * 32}))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "invalid_manifest_sha256"}
    # origins 文件名与 report_id 不一致
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({}))
    origin = _assemble(report_id="origin-0001")
    _write_file(
        os.path.join(bundle_dir, "origins", "other-id.json"),
        origin.canonical_json,
    )
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "origin_id_mismatch"}


def test_reader_accepts_origins_dir_and_limits_documents(tmp_path, monkeypatch) -> None:
    report = _final_report()
    bundle_dir = str(tmp_path / "bundle-origins")
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json)
    _write_file(os.path.join(bundle_dir, "evidence-manifest.json"), _canonical({}))
    origin = _assemble(report_id="origin-0001", kind=ReportKind.SYNTHETIC_GATE_ROOT)
    _write_file(os.path.join(bundle_dir, "origins", "origin-0001.json"), origin.canonical_json)
    bundle = EvidenceBundleReader().read(bundle_dir)
    assert set(bundle.origins) == {"origin-0001"}
    assert bundle.origins["origin-0001"]["report_id"] == "origin-0001"
    # 超长报告 → 稳定 too_large（monkeypatch 上限便于快速构造）
    from commerce_ops.infrastructure.system import evidence_bundle as module

    monkeypatch.setattr(module, "_MAX_DOCUMENT_BYTES", 16)
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json)
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    assert exc_info.value.details == {"reason": "report_too_large"}


def test_reader_errors_never_echo_paths_or_content(tmp_path) -> None:
    marker = "SECRET-MARKER-0001"
    report = _final_report()
    bundle_dir = str(tmp_path / "bundle-leak")
    _write_file(os.path.join(bundle_dir, "final-gate-report.json"), report.canonical_json)
    _write_file(
        os.path.join(bundle_dir, "evidence-manifest.json"),
        _canonical({"evidence/x.log": _h("x")}),
    )
    _write_file(os.path.join(bundle_dir, "evidence", "x.log"), marker.encode("utf-8"))
    with pytest.raises(ConfigurationError) as exc_info:
        EvidenceBundleReader().read(bundle_dir)
    blob = f"{exc_info.value} | {exc_info.value!r} | {json.dumps(exc_info.value.to_public())}"
    assert str(tmp_path) not in blob and marker not in blob


# ---------------------------------------------------------------------------
# 3. WriteAuthorizationService：授权/拒绝矩阵（fake 依赖 + 合成证据）
# ---------------------------------------------------------------------------


def test_enable_writes_success_commits_authorization_state_audit(tmp_path) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service, states, store, _audits = _service()
    probe = _FakeProbe(binding=report.target.binding)
    result = service.enable_writes(
        _cli_admin(), reason="stage 7 gates passed", event_id="evt-1", occurred_at=_at(1), bundle=bundle, probe=probe  # type: ignore[arg-type]
    )
    expected = SystemRuntimeState(
        mode=SystemRuntimeMode.WRITE_ENABLED,
        updated_at=_at(1),
        updated_by="admin-1",
        reason="stage 7 gates passed",
    )
    assert result == expected
    assert len(store.commits) == 1
    written_state, authorization, event = store.commits[0]
    assert written_state == expected
    assert authorization.report_sha256 == report.report_sha256
    assert authorization.binding == report.target.binding
    assert authorization.bundle_dir == bundle.bundle_dir
    assert authorization.bundle_manifest_sha256 == bundle.manifest_sha256
    assert authorization.authorized_by == "admin-1"
    assert authorization.authorized_at == _at(1)
    assert authorization.reason == "stage 7 gates passed"
    assert event.event_id == "evt-1"
    assert event.action == "system.enable_writes"
    assert event.result is AuditResult.SUCCESS
    assert event.change_summary["new_mode"] == "write_enabled"
    assert event.change_summary["report_sha256"] == report.report_sha256
    assert _audits.events == []


def test_enable_writes_rejects_non_cli_source_denied_audit(tmp_path) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service, states, store, audits = _service()
    web = _cli_admin(actor="web-admin", source=Source.WEB)
    with pytest.raises(PermissionDeniedError) as exc_info:
        service.enable_writes(web, reason="go", event_id="evt-1", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe())  # type: ignore[arg-type]
    assert exc_info.value.details == {"reason": "cli_source_required"}
    assert states.state == SystemRuntimeState.default()
    assert store.commits == []
    assert len(audits.events) == 1
    assert audits.events[0].result is AuditResult.DENIED
    assert audits.events[0].reason == "write authorization requires the cli source"
    _assert_public_safe(exc_info.value)


def test_enable_writes_rejects_non_admin_capability(tmp_path) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service, states, store, audits = _service()
    viewer = _cli_admin(capabilities=frozenset({Capability.READ}))
    with pytest.raises(PermissionDeniedError) as exc_info:
        service.enable_writes(viewer, reason="go", event_id="evt-2", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe())  # type: ignore[arg-type]
    assert exc_info.value.details == {"reason": "admin_capability_required"}
    assert audits.events[0].result is AuditResult.DENIED
    assert audits.events[0].reason == "actor lacks the admin capability"
    assert store.commits == []


def test_enable_writes_refuses_on_probe_source_missing(tmp_path) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service, states, store, audits = _service()
    probe = _FakeProbe(error=ConfigurationError("missing", details={"reason": "release_source_missing"}))
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-3", occurred_at=_at(1), bundle=bundle, probe=probe)  # type: ignore[arg-type]
    assert exc_info.value.details["reason"] == "binding_probe_failed"
    assert exc_info.value.details["probe_reason"] == "release_source_missing"
    assert states.state == SystemRuntimeState.default()
    assert store.commits == []
    assert audits.events[0].result is AuditResult.FAILURE
    _assert_public_safe(exc_info.value)


@pytest.mark.parametrize(
    ("drift", "check"),
    [
        ({"source_commit": "2" * 40}, "binding_drift:source_commit"),
        ({"python_version": "3.12.10"}, "binding_drift:python_version"),
        ({"data_root": {"data_root_id": "root-9999"}}, "binding_drift:data_root.data_root_id"),
        ({"data_root": {"db_schema_version": "16"}}, "binding_db_schema_mismatch"),
        ({"fixture_hash": _h("other")}, "binding_fixture_mismatch"),
    ],
)
def test_enable_writes_refuses_on_binding_drift(tmp_path, drift: dict[str, object], check: str) -> None:
    """报告与当前环境一致，但生产探针（当前事实）漂移 → 逐字段 fail-closed。"""
    report = _final_report(binding_map=_binding())
    bundle = _bundle_from_report(tmp_path, report)
    drifted_binding = Binding.from_mapping(_binding(**drift))
    service, states, store, audits = _service()
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(
            _cli_admin(), reason="go", event_id="evt-4", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=drifted_binding)  # type: ignore[arg-type]
        )
    checks = exc_info.value.details["checks"]
    joined = ";".join(str(item) for item in checks)
    assert check in joined
    assert states.state == SystemRuntimeState.default()
    assert store.commits == []
    assert audits.events[0].result is AuditResult.FAILURE


def test_enable_writes_refuses_on_synthetic_report(tmp_path) -> None:
    synthetic = _assemble(kind=ReportKind.SYNTHETIC_GATE_ROOT)
    bundle = _bundle_from_report(tmp_path, synthetic)
    service, states, store, audits = _service()
    probe = _FakeProbe(binding=synthetic.target.binding)
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-5", occurred_at=_at(1), bundle=bundle, probe=probe)  # type: ignore[arg-type]
    checks = exc_info.value.details["checks"]
    assert "requires_migration_replica_final_report" in checks
    assert states.state == SystemRuntimeState.default()
    assert store.commits == []
    assert audits.events[0].result is AuditResult.FAILURE


def test_enable_writes_refuses_on_missing_dimension_and_blocked(tmp_path) -> None:
    # 12 维（缺 git）→ 非最终候选
    report12 = _assemble(evidence_list=_full_evidence()[1:])
    bundle = _bundle_from_report(tmp_path, report12)
    service, states, store, _ = _service()
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-6", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report12.target.binding))  # type: ignore[arg-type]
    checks = exc_info.value.details["checks"]
    assert "not_final_pass_candidate" in checks
    # 一条 failed → blocked
    blocked = _assemble(evidence_list=[_evidence("git", status="failed", exit_code=1), *_full_evidence()[1:]])
    bundle = _bundle_from_report(tmp_path, blocked)
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-7", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=blocked.target.binding))  # type: ignore[arg-type]
    checks = exc_info.value.details["checks"]
    assert "report_blocked" in checks and "not_final_pass_candidate" in checks
    assert states.state == SystemRuntimeState.default()


def test_enable_writes_refuses_on_self_hash_tamper(tmp_path) -> None:
    report = _final_report()
    tampered = bytearray(report.canonical_json)
    index = tampered.find(b'"git"')
    tampered[index + 1] = ord("G")
    bundle = EvidenceBundleData(
        bundle_dir=str(tmp_path),
        report_bytes=bytes(tampered),
        report=canonical_loads(bytes(tampered)),
        manifest={},
        manifest_sha256=manifest_sha256({}),
        origins={},
    )
    service, states, store, _ = _service()
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-8", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding))  # type: ignore[arg-type]
    checks = exc_info.value.details["checks"]
    assert any("report_invalid" in str(item) for item in checks)
    assert states.state == SystemRuntimeState.default()
    assert store.commits == []


def test_enable_writes_refuses_unknown_report_field(tmp_path) -> None:
    """报告含未知字段 → verify fail-closed（稳定拒绝，零模式变化）。"""
    report = _final_report()
    mapping = report.to_report_mapping()
    mapping["intruder_field"] = "x"
    forged = canonical_dumps(mapping)
    bundle = EvidenceBundleData(
        bundle_dir=str(tmp_path),
        report_bytes=forged,
        report=canonical_loads(forged),
        manifest={},
        manifest_sha256=manifest_sha256({}),
        origins={},
    )
    service, states, store, _ = _service()
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(
            _cli_admin(), reason="go", event_id="evt-unk", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding)  # type: ignore[arg-type]
        )
    checks = exc_info.value.details["checks"]
    assert any("report_invalid" in str(item) and "unknown_field" in str(item) for item in checks)
    assert states.state == SystemRuntimeState.default()
    assert store.commits == []


def test_enable_writes_refuses_artifact_without_manifest_coverage(tmp_path) -> None:
    items = _full_evidence()
    log_sha = _h("log")
    items[0] = _evidence(
        "git", artifacts=[{"path": "evidence/git/out.log", "sha256": log_sha, "kind": "log"}]
    )
    report = _assemble(evidence_list=items)  # assemble 时无 manifest → 无降级，但服务端需 manifest
    bundle = _bundle_from_report(tmp_path, report)  # manifest {} → verify 把 passed 降级 stale → 阻断
    service, states, store, _ = _service()
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-9", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding))  # type: ignore[arg-type]
    checks = exc_info.value.details["checks"]
    assert "report_blocked" in checks and "not_final_pass_candidate" in checks
    assert states.state == SystemRuntimeState.default()
    # 提供完整 manifest 后可成功（binding.fixture_hash = 该 manifest 的 canonical 指纹）
    manifest_map = {"evidence/git/out.log": log_sha}
    good = _assemble(
        evidence_list=items,
        manifest=manifest_map,
        binding_map=_binding(fixture_hash=manifest_sha256(manifest_map)),
    )
    assert good.is_final_pass_candidate is True
    bundle_ok = _bundle_from_report(tmp_path, good, manifest=manifest_map)
    service2, states2, store2, _ = _service()
    result = service2.enable_writes(
        _cli_admin(), reason="go", event_id="evt-10", occurred_at=_at(1), bundle=bundle_ok, probe=_FakeProbe(binding=good.target.binding)  # type: ignore[arg-type]
    )
    assert result.mode is SystemRuntimeMode.WRITE_ENABLED
    assert len(store2.commits) == 1


def test_enable_writes_refuses_reused_report_without_origins(tmp_path) -> None:
    origin = _assemble(report_id="origin-0001", kind=ReportKind.SYNTHETIC_GATE_ROOT)
    reused = _evidence(
        "git",
        evidence_id="s7.git.02",
        reused_from={"report_id": origin.report_id, "evidence_id": "s7.git.01"},
    )
    final = _assemble(evidence_list=[reused, *_full_evidence()[1:]], origins={"origin-0001": origin})
    assert final.is_final_pass_candidate is True
    # 服务端 bundle 未带 origins → 复用出处不可证明 → 阻断
    bundle = _bundle_from_report(tmp_path, final, origins={})
    service, _, _, _ = _service()
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-11", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=final.target.binding))  # type: ignore[arg-type]
    checks = exc_info.value.details["checks"]
    assert "report_blocked" in checks
    # 带正确 origins → 成功
    bundle_ok = _bundle_from_report(tmp_path, final, origins={"origin-0001": origin})
    service2, states2, store2, _ = _service()
    result = service2.enable_writes(
        _cli_admin(), reason="go", event_id="evt-12", occurred_at=_at(1), bundle=bundle_ok, probe=_FakeProbe(binding=final.target.binding)  # type: ignore[arg-type]
    )
    assert result.mode is SystemRuntimeMode.WRITE_ENABLED
    assert len(store2.commits) == 1


@pytest.mark.parametrize(
    ("health", "check"),
    [
        (_health(schema_current=False), "system_schema_not_current"),
        (_health(database_version=16), "database_version_mismatch"),
        (_health(layout_safe=False), "data_root_layout_unsafe"),
        (_health(integrity_ok=False), "sqlite_integrity_failed"),
        (_health(foreign_keys_ok=False), "foreign_keys_failed"),
        (_health(pending_journal_count=1), "pending_journal_present"),
        (_health(needs_review_journal_count=1), "needs_review_journal_present"),
        (_health(write_lock_free=False), "write_lock_not_free"),
        (_health(write_lock_free=None), "write_lock_not_free"),
        (_health(integrity_ok=None), "sqlite_integrity_failed"),
    ],
)
def test_enable_writes_refuses_on_health_blockers(
    tmp_path, health: RuntimeHealth, check: str
) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service, states, store, audits = _service(health=health)
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-h1", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding))  # type: ignore[arg-type]
    checks = exc_info.value.details["checks"]
    assert check in checks
    assert states.state == SystemRuntimeState.default()
    assert store.commits == []
    assert audits.events[0].result is AuditResult.FAILURE
    assert audits.events[0].reason.startswith("write enablement refused:")


def test_enable_writes_idempotent_noop_for_same_valid_authorization(tmp_path) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service, states, store, audits = _service()
    context = _cli_admin()
    first = service.enable_writes(context, reason="go", event_id="evt-a", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding))  # type: ignore[arg-type]
    assert first.mode is SystemRuntimeMode.WRITE_ENABLED
    # 再次同一有效授权（同 bundle 同绑定）：幂等 no-op，不追加状态/授权/审计
    second = service.enable_writes(context, reason="go", event_id="evt-b", occurred_at=_at(2), bundle=bundle, probe=_FakeProbe(binding=report.target.binding))  # type: ignore[arg-type]
    assert second == first
    assert len(store.commits) == 1
    assert audits.events == []


def test_enable_writes_noop_requires_full_verification_health_drift_refused(tmp_path) -> None:
    """已启用且活动授权一致时，健康漂移也必须被拒绝（幂等 no-op 绝不跳过复验）。"""
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    states = _FakeSystemState()
    store = _FakeStore(state_repo=states)
    audits = _FakeAudit()
    healthy = _FakeHealthSource(_health())
    service1 = WriteAuthorizationService(
        system_state_repository=states,  # type: ignore[arg-type]
        audit_repository=audits,  # type: ignore[arg-type]
        active_authorization_repository=store,  # type: ignore[arg-type]
        commit_repository=store,  # type: ignore[arg-type]
        health_source=healthy,  # type: ignore[arg-type]
    )
    context = _cli_admin()
    result = service1.enable_writes(
        context, reason="go", event_id="evt-a1", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding)  # type: ignore[arg-type]
    )
    assert result.mode is SystemRuntimeMode.WRITE_ENABLED
    assert len(store.commits) == 1
    # 同一 bundle + 探针 + 活动授权一致，但健康出现漂移（pending journal 出现）
    drifted_health = _FakeHealthSource(_health(pending_journal_count=1))
    service2 = WriteAuthorizationService(
        system_state_repository=states,  # type: ignore[arg-type]
        audit_repository=audits,  # type: ignore[arg-type]
        active_authorization_repository=store,  # type: ignore[arg-type]
        commit_repository=store,  # type: ignore[arg-type]
        health_source=drifted_health,  # type: ignore[arg-type]
    )
    with pytest.raises(InvalidStateError) as exc_info:
        service2.enable_writes(
            context, reason="repeat", event_id="evt-a2", occurred_at=_at(2), bundle=bundle, probe=_FakeProbe(binding=report.target.binding)  # type: ignore[arg-type]
        )
    checks = exc_info.value.details["checks"]
    assert "pending_journal_present" in checks
    # 拒绝：不写新成功状态/授权（无第二次 commit）；仅追加一条 failure 审计。
    assert len(store.commits) == 1
    assert store.commits[0][1].authorized_at == _at(1)
    assert states.state.mode is SystemRuntimeMode.WRITE_ENABLED  # 原状态保持（不被抹除）
    assert store.get_active() is not None
    assert [event.result for event in audits.events] == [AuditResult.FAILURE]
    assert audits.events[0].reason.startswith("write enablement refused:")


def test_enable_writes_after_drift_requires_new_authorization(tmp_path) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service, states, store, _ = _service()
    probe = _FakeProbe(binding=report.target.binding)
    service.enable_writes(_cli_admin(), reason="go", event_id="evt-a", occurred_at=_at(1), bundle=bundle, probe=probe)  # type: ignore[arg-type]
    # 漂移：探针现在返回不同绑定（如代码更新）→ 再次 enable 被拒（不静默放行）
    drifted = report.target.binding.to_mapping()
    drifted["source_commit"] = "2" * 40
    from commerce_ops.application.acceptance import Binding

    drifted_binding = Binding.from_mapping(drifted)
    with pytest.raises(InvalidStateError) as exc_info:
        service.enable_writes(
            _cli_admin(actor="admin-2"),
            reason="retry after drift",
            event_id="evt-b",
            occurred_at=_at(2),
            bundle=bundle,
            probe=_FakeProbe(binding=drifted_binding),  # type: ignore[arg-type]
        )
    checks = exc_info.value.details["checks"]
    assert any("binding_drift" in str(item) for item in checks)
    assert states.state.mode is SystemRuntimeMode.WRITE_ENABLED  # 原状态不变（命令不降级）


def test_enable_writes_audit_failure_never_opens_writes(tmp_path) -> None:
    """审计存储失败时仍不得开放写入：denied 事件无法追加 → 异常向上传播，状态不变。"""
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    audit_error = ConfigurationError("audit storage is not available", details={"reason": "storage_unavailable"})
    states = _FakeSystemState()
    store = _FakeStore(state_repo=states)
    audits = _FakeAudit(error=audit_error)
    service, _, _, _ = _service(state=states, store=store, audit=audits)
    with pytest.raises(CommerceOpsError) as exc_info:
        service.enable_writes(
            _cli_admin(actor="web-admin", source=Source.WEB), reason="go", event_id="evt-x", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding)  # type: ignore[arg-type]
        )
    assert exc_info.value is audit_error
    assert states.state == SystemRuntimeState.default()
    assert store.commits == []


def test_enable_writes_commit_failure_keeps_state_closed(tmp_path) -> None:
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    storage_error = ConfigurationError("storage", details={"reason": "storage_unavailable"})
    states = _FakeSystemState()
    store = _FakeStore(state_repo=states, commit_error=storage_error)
    service, _, _, _ = _service(state=states, store=store)
    with pytest.raises(CommerceOpsError) as exc_info:
        service.enable_writes(_cli_admin(), reason="go", event_id="evt-y", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding))  # type: ignore[arg-type]
    assert exc_info.value is storage_error
    assert states.state == SystemRuntimeState.default()


# ---------------------------------------------------------------------------
# 4. 真实 SQLite：三方原子提交 / 回滚 / 幂等 / 损坏 fail-closed / 拒绝零模式变化
# ---------------------------------------------------------------------------


@pytest.fixture
def sqlite_env(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "auth.db"))
    database.migrate()
    states = SQLiteSystemStateRepository(database)
    store = SQLiteWriteAuthorizationStore(database)
    audits = SQLiteAuditEventRepository(database)
    return database, states, store, audits


def test_real_sqlite_atomic_commit_and_persistence(tmp_path, sqlite_env) -> None:
    database, states, store, audits = sqlite_env
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service = WriteAuthorizationService(
        system_state_repository=states,
        audit_repository=audits,
        active_authorization_repository=store,
        commit_repository=store,
        health_source=_FakeHealthSource(_health()),  # type: ignore[arg-type]
    )
    result = service.enable_writes(
        _cli_admin(), reason="all gates passed", event_id="evt-sqlite-1", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding)  # type: ignore[arg-type]
    )
    assert result.mode is SystemRuntimeMode.WRITE_ENABLED
    # 三方同事务可见：新连接读到同一持久状态
    reopened = SQLiteSystemStateRepository(SQLiteDatabase(database.path)).get()
    assert reopened == result
    active = store.get_active()
    assert active is not None
    assert active.report_sha256 == report.report_sha256
    assert active.binding == report.target.binding
    assert active.authorized_by == "admin-1"
    stored_event = audits.get("evt-sqlite-1")
    assert stored_event is not None and stored_event.result is AuditResult.SUCCESS
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        assert conn.execute("SELECT count(*) FROM write_authorization").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM system_state").fetchone()[0] == 1
    finally:
        conn.close()
    # 幂等：再次 enable 同一有效授权 → no-op，无重复审计
    service2 = WriteAuthorizationService(
        system_state_repository=states,
        audit_repository=audits,
        active_authorization_repository=store,
        commit_repository=store,
        health_source=_FakeHealthSource(_health()),  # type: ignore[arg-type]
    )
    again = service2.enable_writes(
        _cli_admin(), reason="repeat", event_id="evt-sqlite-2", occurred_at=_at(2), bundle=bundle, probe=_FakeProbe(binding=report.target.binding)  # type: ignore[arg-type]
    )
    assert again == result
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        assert conn.execute("SELECT count(*) FROM audit_events WHERE action='system.enable_writes'").fetchone()[0] == 1
    finally:
        conn.close()


def test_real_sqlite_duplicate_event_rolls_back_all_three(tmp_path, sqlite_env) -> None:
    database, states, store, audits = sqlite_env
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service = WriteAuthorizationService(
        system_state_repository=states,
        audit_repository=audits,
        active_authorization_repository=store,
        commit_repository=store,
        health_source=_FakeHealthSource(_health()),  # type: ignore[arg-type]
    )
    # 先占用 event_id（denied 审计）
    with pytest.raises(PermissionDeniedError):
        service.enable_writes(
            _cli_admin(source=Source.WEB), reason="x", event_id="evt-dup", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe()  # type: ignore[arg-type]
        )
    assert states.get() == SystemRuntimeState.default()
    # 合法授权但 event_id 已被占用 → 三方整体回滚：不留下任何状态/授权/半写
    with pytest.raises(ConflictError) as exc_info:
        service.enable_writes(
            _cli_admin(), reason="go", event_id="evt-dup", occurred_at=_at(2), bundle=bundle, probe=_FakeProbe(binding=report.target.binding)  # type: ignore[arg-type]
        )
    assert exc_info.value.details == {"reason": "duplicate_event_id"}
    assert states.get() == SystemRuntimeState.default()  # system_state 未变
    assert store.get_active() is None  # 无授权行
    events = audits.list(limit=10)
    assert len(events) == 1  # 只有先前 denied；无成功审计
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        assert conn.execute("SELECT count(*) FROM write_authorization").fetchone()[0] == 0
    finally:
        conn.close()


def test_real_sqlite_refusals_leave_zero_mode_change_and_failure_audit(tmp_path, sqlite_env) -> None:
    database, states, store, audits = sqlite_env
    synthetic = _assemble(kind=ReportKind.SYNTHETIC_GATE_ROOT)
    bundle = _bundle_from_report(tmp_path, synthetic)
    service = WriteAuthorizationService(
        system_state_repository=states,
        audit_repository=audits,
        active_authorization_repository=store,
        commit_repository=store,
        health_source=_FakeHealthSource(_health()),  # type: ignore[arg-type]
    )
    with pytest.raises(InvalidStateError):
        service.enable_writes(
            _cli_admin(), reason="go", event_id="evt-reject-1", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=synthetic.target.binding)  # type: ignore[arg-type]
        )
    assert states.get() == SystemRuntimeState.default()
    assert store.get_active() is None
    stored = audits.get("evt-reject-1")
    assert stored is not None and stored.result is AuditResult.FAILURE


def test_corrupt_authorization_row_fails_closed(tmp_path, sqlite_env) -> None:
    database, states, store, audits = sqlite_env
    report = _final_report()
    bundle = _bundle_from_report(tmp_path, report)
    service = WriteAuthorizationService(
        system_state_repository=states,
        audit_repository=audits,
        active_authorization_repository=store,
        commit_repository=store,
        health_source=_FakeHealthSource(_health()),  # type: ignore[arg-type]
    )
    service.enable_writes(
        _cli_admin(), reason="go", event_id="evt-corrupt-1", occurred_at=_at(1), bundle=bundle, probe=_FakeProbe(binding=report.target.binding)  # type: ignore[arg-type]
    )
    conn = sqlite3.connect(database.path)
    try:
        conn.execute("UPDATE write_authorization SET binding_json = 'not json' WHERE id = 1")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        store.get_active()
    assert exc_info.value.details == {"reason": "corrupt_authorization"}


# ---------------------------------------------------------------------------
# 5. RuntimeHealthSource / RuntimeBindingProbe（真实实现 + 合成文件）
# ---------------------------------------------------------------------------


def _seed_root(tmp_path) -> tuple[RuntimeConfig, DataPaths]:
    config = RuntimeConfig(
        data_root=str(tmp_path / "root-data"),
        secrets_root=str(tmp_path / "root-secrets"),
    )
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(paths.db_path)
    database.migrate()
    return config, paths


def test_runtime_health_source_healthy_and_lock_detection(tmp_path) -> None:
    config, paths = _seed_root(tmp_path)
    database = SQLiteDatabase(paths.db_path)
    health_source = SqliteRuntimeHealthSource(
        database=database,
        lock_path=paths.db_path + ".lock",
        managed_dirs=paths.managed_dirs,
    )
    health = health_source.snapshot()
    assert health.schema_current is True
    from commerce_ops.infrastructure.sqlite.migrations import current_schema_version
    assert health.database_version == current_schema_version() and health.registry_version == current_schema_version()
    assert health.layout_safe is True
    assert health.integrity_ok is True and health.foreign_keys_ok is True
    assert health.pending_journal_count == 0 and health.needs_review_journal_count == 0
    assert health.write_lock_free is True
    # 模拟持有全局锁（真实 flock 占用）
    lock_path = paths.db_path + ".lock"
    with open(lock_path, "wb") as handle:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = health_source.snapshot()
        assert busy.write_lock_free is False


def test_runtime_health_source_uninitialized_is_not_schema_current(tmp_path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "empty-data"),
        secrets_root=str(tmp_path / "empty-secrets"),
    )
    paths = DataPaths(config)
    database = SQLiteDatabase(paths.db_path)
    health_source = SqliteRuntimeHealthSource(
        database=database,
        lock_path=paths.db_path + ".lock",
        managed_dirs=paths.managed_dirs,
    )
    health = health_source.snapshot()
    assert health.schema_current is False
    assert health.layout_safe is False  # 受管目录缺失
    assert health.database_version == 0


def test_runtime_health_source_counts_pending_journal(tmp_path) -> None:
    config, paths = _seed_root(tmp_path)
    database = SQLiteDatabase(paths.db_path)
    health_source = SqliteRuntimeHealthSource(
        database=database,
        lock_path=paths.db_path + ".lock",
        managed_dirs=paths.managed_dirs,
    )
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO mutation_journal (mutation_id, operation, status, created_at, updated_at)"
                " VALUES ('mut-1', 'product.apply', 'pending',"
                " '2026-01-01T00:00:00.000000+00:00', '2026-01-01T00:00:00.000000+00:00')"
            )
            conn.execute(
                "INSERT INTO mutation_journal (mutation_id, operation, status, needs_review_reason,"
                " created_at, updated_at) VALUES ('mut-2', 'product.apply', 'needs_review', 'broken',"
                " '2026-01-01T00:00:00.000000+00:00', '2026-01-01T00:00:00.000000+00:00')"
            )
    finally:
        conn.close()
    health = health_source.snapshot()
    assert health.pending_journal_count == 1
    assert health.needs_review_journal_count == 1


def _fake_git_repo(repo_root: str, *, commit: str = COMMIT, detached: bool = False) -> None:
    os.makedirs(os.path.join(repo_root, ".git", "refs", "heads"), exist_ok=True)
    if detached:
        _write_file(os.path.join(repo_root, ".git", "HEAD"), f"{commit}\n".encode("utf-8"))
    else:
        _write_file(
            os.path.join(repo_root, ".git", "HEAD"),
            b"ref: refs/heads/main\n",
        )
        _write_file(os.path.join(repo_root, ".git", "refs", "heads", "main"), f"{commit}\n".encode("utf-8"))


def test_runtime_binding_probe_derives_deterministic_binding(tmp_path) -> None:
    config, paths = _seed_root(tmp_path)
    repo_root = str(tmp_path / "repo")
    os.makedirs(repo_root, exist_ok=True)
    _fake_git_repo(repo_root)
    lock_content = b"lock-bytes-v1\n"
    _write_file(os.path.join(repo_root, "uv.lock"), lock_content)
    probe = RuntimeBindingProbe(
        repo_root=repo_root,
        config=config,
        manifest_sha256=manifest_sha256({}),
    )
    binding = probe.current_binding()
    from commerce_ops.application.acceptance import Binding
    from commerce_ops.infrastructure.sqlite.migrations import get_migrations
    head = get_migrations()[-1]

    expected = Binding.from_mapping(
        {
            "source_commit": COMMIT,
            "package_version": "0.1.0",
            "python_version": binding.python_version,  # 与运行时一致（不确定值不硬编码）
            "deps_lock_sha": sha256_hex(lock_content),
            "config_hash": config_hash_of(config),
            "fixture_hash": manifest_sha256({}),
            "data_root": {
                "realpath_hash": data_root_realpath_hash(config.data_root),
                "data_root_id": data_root_id_of(data_root_realpath_hash(config.data_root)),
                "db_schema_version": str(head.version),
                "migration_head": f"{head.version}:{head.name}",
            },
        }
    )
    assert binding == expected
    # 确定性：两次调用一致
    assert probe.current_binding() == binding


def test_runtime_binding_probe_fails_closed_on_missing_sources(tmp_path) -> None:
    config, _paths = _seed_root(tmp_path)
    repo_root = str(tmp_path / "repo-missing")
    os.makedirs(repo_root, exist_ok=True)
    probe = RuntimeBindingProbe(repo_root=repo_root, config=config, manifest_sha256=manifest_sha256({}))
    with pytest.raises(ConfigurationError) as exc_info:
        probe.current_binding()
    assert exc_info.value.details["reason"] in ("release_source_missing",)
    # git 存在但 uv.lock 缺失
    _fake_git_repo(repo_root)
    probe2 = RuntimeBindingProbe(repo_root=repo_root, config=config, manifest_sha256=manifest_sha256({}))
    with pytest.raises(ConfigurationError) as exc_info:
        probe2.current_binding()
    assert exc_info.value.details["reason"] == "lock_file_missing"


def test_runtime_binding_probe_detects_commit_and_lock_drift(tmp_path) -> None:
    config, _paths = _seed_root(tmp_path)
    repo_root = str(tmp_path / "repo-drift")
    os.makedirs(repo_root, exist_ok=True)
    _fake_git_repo(repo_root)
    _write_file(os.path.join(repo_root, "uv.lock"), b"lock-v1\n")
    probe = RuntimeBindingProbe(repo_root=repo_root, config=config, manifest_sha256=manifest_sha256({}))
    first = probe.current_binding()
    # uv.lock 内容变化 → deps_lock_sha 漂移
    _write_file(os.path.join(repo_root, "uv.lock"), b"lock-v2\n")
    second = probe.current_binding()
    assert first.source_commit == second.source_commit
    assert first.deps_lock_sha != second.deps_lock_sha
    # git commit 变化 → source_commit 漂移
    _fake_git_repo(repo_root, commit="2" * 40)
    third = probe.current_binding()
    assert third.source_commit == "2" * 40
