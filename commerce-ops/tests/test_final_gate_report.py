"""S7-03 final-gate 机器报告纯领域内核测试（schema v1 冻结）。

覆盖：冻结 schema 常量（13 维/五种 evidence 状态/统一 binding/canonical
自哈希）；canonical JSON 确定性与严格解析；代表性通过报告与每个阻断状态；
缺维度；synthetic 冒充最终（绝不声称 Stage 7 Barrier）；artifact 篡改；
绑定漂移（evidence 级显式 bound、当前绑定比较、复用）；同绑定 passed evidence
复用；自哈希/摘要篡改；canonical 确定性；未知字段/重复 evidence/坏 hash 等
fail-closed；enable-writes 前置授权纯判定（本模块只表达判定，不调用
enable-writes、不改变运行模式、不做任何文件/env 访问）。

只使用显式合成输入与固定时钟；不访问任何真实数据根/secrets/正式数据。
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import inspect
import json

import pytest

from commerce_ops.application.acceptance import (
    ARTIFACT_KIND_ORDER,
    DIMENSION_ORDER,
    EVIDENCE_STATUS_ORDER,
    GATE,
    RUNTIME_MODE_MAINTENANCE_READ_ONLY,
    SCHEMA_VERSION,
    TEST_TYPE_ORDER,
    Binding,
    CanonicalJsonError,
    Evidence,
    EvidenceStatus,
    FinalGateReport,
    ReportKind,
    assemble_report,
    canonical_dumps,
    canonical_loads,
    check_writable_authorization,
    conclusion_for,
    derive_summary,
    final_pass_candidate,
    validate_reuse,
    verify_report,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    InvalidArgumentError,
    ValidationFailedError,
)

FIXED_AT = "2026-09-08T10:00:00+00:00"
FIXED_AT_DT = dt.datetime(2026, 9, 8, 10, 0, 0, tzinfo=dt.timezone.utc)
COMMIT = "0" * 39 + "1"
COMMIT_2 = "2" * 40


def h(label: str) -> str:
    """确定性 64 位十六进制（合成哈希，只用于测试输入）。"""
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def binding(**overrides: object) -> dict[str, object]:
    result: dict[str, object] = {
        "source_commit": COMMIT,
        "package_version": "0.1.0",
        "python_version": "3.12.11",
        "deps_lock_sha": h("uv.lock"),
        "config_hash": h("config"),
        "fixture_hash": h("fixtures"),
        "data_root": {
            "realpath_hash": h("data-root"),
            "data_root_id": "root-0001",
            "db_schema_version": "8",
            "migration_head": "mig-0008",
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


def evidence(dimension: str, seq: str = "01", **overrides: object) -> dict[str, object]:
    result: dict[str, object] = {
        "evidence_id": f"s7.{dimension}.{seq}",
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


def manifest_for(*artifacts: tuple[str, str]) -> dict[str, str]:
    return {path: sha for path, sha in artifacts}


_MISSING = object()


def one_passed_evidence(
    dimension: str,
    *,
    seq: str = "01",
    artifact_path: str | None = None,
    artifact_label: str = "log",
    status: str = "passed",
    exit_code: object = _MISSING,
    **overrides: object,
) -> dict[str, object]:
    artifacts: list[dict[str, str]] = []
    if artifact_path is not None:
        artifacts.append({"path": artifact_path, "sha256": h(artifact_label), "kind": "log"})
    if exit_code is _MISSING:
        exit_code = 0 if status == "passed" else (1 if status == "failed" else None)
    result = evidence(dimension, seq=seq, artifacts=artifacts, status=status, exit_code=exit_code)
    result.update(overrides)
    return result


def full_dimension_evidence(status: str = "passed") -> list[dict[str, object]]:
    """每个维度一条 evidence（13 条）。"""
    return [one_passed_evidence(dim, status=status) for dim in DIMENSION_ORDER]


def assemble(
    kind: str,
    *,
    evidence_list: list[dict[str, object]] | None = None,
    binding_map: dict[str, object] | None = None,
    report_id: str = "run-0001",
    generated_at: object = FIXED_AT,
    artifact_manifest: dict[str, str] | None = None,
    reuse_origins: dict[str, object] | None = None,
    generated_by: object = _MISSING,
) -> FinalGateReport:
    by = {"actor": "codex", "source": "codex_manual"} if generated_by is _MISSING else generated_by
    return assemble_report(
        report_id=report_id,
        kind=kind,
        binding=binding_map if binding_map is not None else binding(),
        evidence=evidence_list if evidence_list is not None else [],
        generated_by=by,  # type: ignore[arg-type]
        generated_at=generated_at,
        artifact_manifest=artifact_manifest,
        reuse_origins=reuse_origins,
    )


# --------------------------------------------------------------------------- #
# 冻结 schema 常量
# --------------------------------------------------------------------------- #


def test_frozen_schema_constants() -> None:
    assert SCHEMA_VERSION == 1
    assert GATE == "s7-final"
    assert RUNTIME_MODE_MAINTENANCE_READ_ONLY == "maintenance_read_only"
    assert DIMENSION_ORDER == (
        "git",
        "data",
        "consistency",
        "product",
        "ai",
        "media",
        "inventory",
        "channel",
        "security",
        "deploy",
        "compat",
        "web",
        "rollback",
    )
    assert len(DIMENSION_ORDER) == 13
    assert len(set(DIMENSION_ORDER)) == 13


def test_evidence_status_has_exactly_five_states() -> None:
    assert EVIDENCE_STATUS_ORDER == ("passed", "failed", "unknown", "missing", "stale")
    assert len(EVIDENCE_STATUS_ORDER) == 5
    for name in ("passed", "failed", "unknown", "missing", "stale"):
        assert EvidenceStatus(name) in EvidenceStatus


def test_frozen_enum_orders() -> None:
    assert TEST_TYPE_ORDER == (
        "unit",
        "integration",
        "cli",
        "config_parse",
        "static_scan",
        "fault_injection",
        "browser",
        "report",
    )
    assert ARTIFACT_KIND_ORDER == ("log", "capture", "report", "fixture")


# --------------------------------------------------------------------------- #
# canonical JSON
# --------------------------------------------------------------------------- #


def test_canonical_dumps_is_sorted_deterministic_utf8() -> None:
    a = {"note": "中文说明", "a": 1, "nested": {"b": 2, "a": 1}}
    b = {"nested": {"a": 1, "b": 2}, "a": 1, "note": "中文说明"}
    dumped_a = canonical_dumps(a)
    assert dumped_a == canonical_dumps(b)
    assert b"\xe4\xb8\xad" in dumped_a  # UTF-8 原样，不做 \u 转义
    loaded = canonical_loads(dumped_a)
    assert loaded == a


def test_canonical_dumps_rejects_non_finite_floats() -> None:
    with pytest.raises(ValueError):
        canonical_dumps({"x": float("nan")})
    with pytest.raises(ValueError):
        canonical_dumps({"x": float("inf")})


def test_canonical_loads_rejects_duplicate_keys() -> None:
    with pytest.raises(CanonicalJsonError) as exc:
        canonical_loads(b'{"a":1,"a":2}')
    assert exc.value.reason == "duplicate_key"


def test_canonical_loads_rejects_non_finite_tokens() -> None:
    for payload in (b'{"x":NaN}', b'{"x":Infinity}', b'{"x":-Infinity}'):
        with pytest.raises(CanonicalJsonError) as exc:
            canonical_loads(payload)
        assert exc.value.reason == "nonfinite_number"


def test_canonical_loads_rejects_overflow_and_bad_utf8() -> None:
    with pytest.raises(CanonicalJsonError) as exc:
        canonical_loads(b'{"x":1e999}')
    assert exc.value.reason == "nonfinite_number"
    with pytest.raises(CanonicalJsonError) as exc:
        canonical_loads(b"\xff\xfe")
    assert exc.value.reason == "invalid_utf8"


# --------------------------------------------------------------------------- #
# 代表性通过报告
# --------------------------------------------------------------------------- #


def test_representative_synthetic_passing_report() -> None:
    evidence_list = [
        one_passed_evidence("git", artifact_path="evidence/git/scan.log", artifact_label="git-log"),
        one_passed_evidence("security", artifact_path="evidence/security/capture.json", artifact_label="sec"),
        one_passed_evidence("product", artifact_path="evidence/product/product.json", artifact_label="prod"),
        one_passed_evidence("deploy", seq="02", artifact_path="evidence/deploy/status.txt", artifact_label="deploy"),
    ]
    artifact_manifest = manifest_for(
        ("evidence/git/scan.log", h("git-log")),
        ("evidence/security/capture.json", h("sec")),
        ("evidence/product/product.json", h("prod")),
        ("evidence/deploy/status.txt", h("deploy")),
    )
    report = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=evidence_list,
        artifact_manifest=artifact_manifest,
    )
    assert report.blocked is False
    assert report.conclusion == "pre_gate_passed"
    assert report.is_final_pass_candidate is False
    assert report.summary.passed == 4
    assert report.summary.total == 4
    for name in ("failed", "unknown", "missing", "stale"):
        assert getattr(report.summary, name) == 0
    assert report.summary.blocking_reasons == ()
    assert report.target.kind is ReportKind.SYNTHETIC_GATE_ROOT
    assert report.target.runtime_mode == "maintenance_read_only"
    assert report.schema_version == 1
    assert report.gate == "s7-final"
    # 自哈希可复算（去掉 report_sha256 字段后的 canonical body）
    body = {key: value for key, value in report.to_report_mapping().items() if key != "report_sha256"}
    assert hashlib.sha256(canonical_dumps(body)).hexdigest() == report.report_sha256
    verification = verify_report(
        report.canonical_json,
        artifact_manifest=artifact_manifest,
        current_binding=binding(),
    )
    assert verification.valid is True
    assert verification.self_hash_ok is True
    assert verification.summary_matches_stored is True
    assert verification.blocked is False
    assert verification.conclusion == "pre_gate_passed"
    assert verification.binding_drift == ()
    # evidence 缺省继承报告绑定（无独立 data_root_fingerprint 字段）
    mapping = report.to_report_mapping()
    for item in mapping["evidence"]:
        assert "bound" not in item
        assert "data_root_fingerprint" not in item


def test_representative_migration_replica_final_candidate() -> None:
    evidence_list = full_dimension_evidence()
    assert len(evidence_list) == 13
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=evidence_list,
        report_id="final-0001",
    )
    assert report.blocked is False
    assert report.conclusion == "final_pass_candidate"
    assert report.is_final_pass_candidate is True
    assert report.summary.passed == 13
    assert report.summary.total == 13
    verification = verify_report(report.canonical_json)
    assert verification.valid is True
    assert verification.blocked is False
    assert verification.is_final_pass_candidate is True
    assert verification.conclusion == "final_pass_candidate"


def test_canonical_determinism_of_assembled_report() -> None:
    evs = [one_passed_evidence("git"), one_passed_evidence("data", seq="01")]
    report_a = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=evs)
    # 相同输入、不同插入顺序的绑定映射 → canonical 输出一致
    reordered = binding()
    reordered = {k: reordered[k] for k in reversed(list(reordered))}
    report_c = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=evs, binding_map=reordered)
    assert report_a.canonical_json == report_c.canonical_json
    assert report_a.report_sha256 == report_c.report_sha256
    # evidence 顺序是内容的一部分（不同顺序 → 不同字节，但同样 canonical）
    report_b = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=[copy.deepcopy(evs[1]), copy.deepcopy(evs[0])],
    )
    assert report_a.canonical_json != report_b.canonical_json
    assert report_a.canonical_json.startswith(b'{"evidence":')


def test_verify_round_trip_from_mapping_and_bytes() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("ai")])
    assert verify_report(report.canonical_json).valid is True
    assert verify_report(report.canonical_json.decode("utf-8")).valid is True
    assert verify_report(report.to_report_mapping()).valid is True


def test_conclusion_tokens_are_kind_scoped() -> None:
    assert conclusion_for(ReportKind.SYNTHETIC_GATE_ROOT, blocked=True) == "pre_gate_blocked"
    assert conclusion_for(ReportKind.SYNTHETIC_GATE_ROOT, blocked=False) == "pre_gate_passed"
    assert conclusion_for(ReportKind.MIGRATION_REPLICA, blocked=True) == "final_blocked"
    assert conclusion_for(ReportKind.MIGRATION_REPLICA, blocked=False) == "final_pass_candidate"


# --------------------------------------------------------------------------- #
# 阻断状态与缺维度
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("status", ["failed", "unknown", "missing"])
def test_each_blocking_status_blocks_report(status: str) -> None:
    evidence_list = full_dimension_evidence()
    evidence_list[0] = one_passed_evidence("git", status=status)
    report = assemble(ReportKind.MIGRATION_REPLICA, evidence_list=evidence_list, report_id="final-x")
    assert report.blocked is True
    assert report.conclusion == "final_blocked"
    assert report.is_final_pass_candidate is False
    assert f"blocked_evidence:evidence_id=s7.git.01;status={status}" in report.summary.blocking_reasons
    verification = verify_report(report.canonical_json)
    assert verification.valid is True  # 内容本身自洽，仅语义阻断
    assert verification.blocked is True
    assert verification.is_final_pass_candidate is False


def test_stale_via_explicit_bound_drift_blocks_report() -> None:
    drifted = evidence("git", bound=binding(source_commit=COMMIT_2))
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=[drifted, *full_dimension_evidence()[1:]],
        report_id="final-x",
    )
    assert report.summary.stale == 1
    assert report.blocked is True
    assert "blocked_evidence:evidence_id=s7.git.01;status=stale" in report.summary.blocking_reasons
    git_item = next(item for item in report.evidence if item.evidence_id == "s7.git.01")
    assert git_item.status is EvidenceStatus.STALE
    assert "binding_drift:source_commit" in git_item.note


def test_missing_dimension_blocks_migration_replica() -> None:
    evidence_list = [item for item in full_dimension_evidence() if item["dimension"] != "rollback"]
    assert len(evidence_list) == 12
    report = assemble(ReportKind.MIGRATION_REPLICA, evidence_list=evidence_list, report_id="final-x")
    assert report.blocked is True
    assert "missing_dimension:rollback" in report.summary.blocking_reasons
    assert report.is_final_pass_candidate is False
    verification = verify_report(report.canonical_json)
    assert verification.valid is True
    assert verification.blocked is True
    assert "missing_dimension:rollback" in verification.blocking_reasons
    assert verification.is_final_pass_candidate is False


def test_dimension_coverage_present_but_evidence_failed_still_blocks() -> None:
    """覆盖 ≠ 通过：该维度已有 evidence（不报缺维度）但任一条失败仍阻断。"""
    evidence_list = full_dimension_evidence()
    evidence_list.append(one_passed_evidence("rollback", seq="02", status="failed"))
    report = assemble(ReportKind.MIGRATION_REPLICA, evidence_list=evidence_list, report_id="final-x")
    assert report.blocked is True
    assert "missing_dimension:rollback" not in report.summary.blocking_reasons
    assert "blocked_evidence:evidence_id=s7.rollback.02;status=failed" in report.summary.blocking_reasons


def test_empty_evidence_report_is_blocked() -> None:
    for kind in (ReportKind.SYNTHETIC_GATE_ROOT, ReportKind.MIGRATION_REPLICA):
        report = assemble(kind, evidence_list=[], report_id="empty")
        assert report.blocked is True
        assert "no_evidence" in report.summary.blocking_reasons
        assert report.is_final_pass_candidate is False


def test_blocking_reasons_are_sorted_deterministically() -> None:
    evidence_list = full_dimension_evidence()
    for item in evidence_list[:2]:
        item["status"] = "failed"
        item["exit_code"] = 1
    report = assemble(ReportKind.MIGRATION_REPLICA, evidence_list=evidence_list, report_id="final-x")
    assert report.summary.blocking_reasons == tuple(sorted(report.summary.blocking_reasons))
    assert len(report.summary.blocking_reasons) == 2


def test_synthetic_with_all_13_dimensions_is_still_not_final() -> None:
    """synthetic 冒充最终：13 维齐全、零阻断也绝不产生最终通过候选/Barrier 结论。"""
    evidence_list = full_dimension_evidence()
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=evidence_list, report_id="fake-final")
    assert report.blocked is False
    assert report.conclusion == "pre_gate_passed"
    assert report.is_final_pass_candidate is False
    assert final_pass_candidate(report.target.kind, report.evidence) is False
    verification = verify_report(report.canonical_json)
    assert verification.is_final_pass_candidate is False
    assert verification.conclusion == "pre_gate_passed"
    assert verification.conclusion != "final_pass_candidate"
    assert "barrier" not in verification.conclusion
    # synthetic 报告同样拒绝被当作 enable-writes 前置（见授权测试）


# --------------------------------------------------------------------------- #
# artifact 篡改与 manifest
# --------------------------------------------------------------------------- #


def test_artifact_hash_mismatch_downgrades_passed_to_stale() -> None:
    evidence_list = [one_passed_evidence("git", artifact_path="evidence/git/scan.log", artifact_label="log")]
    report = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=evidence_list,
        artifact_manifest=manifest_for(("evidence/git/scan.log", h("log"))),
    )
    assert report.blocked is False
    verification = verify_report(
        report.canonical_json,
        artifact_manifest=manifest_for(("evidence/git/scan.log", h("tampered"))),
    )
    assert verification.valid is True
    assert verification.blocked is True
    assert verification.artifact_issues == ("artifact_hash_mismatch:s7.git.01",)
    assert verification.status_overrides[0].effective == "stale"
    assert verification.effective_summary is not None
    assert verification.effective_summary.stale == 1
    assert verification.is_final_pass_candidate is False


def test_artifact_missing_from_manifest_downgrades_to_stale() -> None:
    evidence_list = [one_passed_evidence("security", artifact_path="evidence/security/cap.json", artifact_label="cap")]
    report = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=evidence_list,
        artifact_manifest=manifest_for(("evidence/security/cap.json", h("cap"))),
    )
    verification = verify_report(report.canonical_json, artifact_manifest={})
    assert verification.blocked is True
    assert verification.artifact_issues == ("artifact_missing:s7.security.01",)
    assert verification.is_final_pass_candidate is False


def test_artifact_tamper_blocks_final_candidate_after_restart_style_recheck() -> None:
    evidence_list = full_dimension_evidence()
    for index, item in enumerate(evidence_list):
        item["artifacts"] = [
            {"path": f"evidence/{item['dimension']}/out.log", "sha256": h(f"out-{item['dimension']}"), "kind": "log"}
        ]
    manifest = {
        f"evidence/{item['dimension']}/out.log": h(f"out-{item['dimension']}") for item in evidence_list
    }
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=evidence_list,
        report_id="final-0001",
        artifact_manifest=manifest,
    )
    assert report.is_final_pass_candidate is True
    # 事后某 artifact 被修改 → 重启式复验降级为 stale → 阻断
    tampered = dict(manifest)
    tampered["evidence/git/out.log"] = h("evil")
    verification = verify_report(report.canonical_json, artifact_manifest=tampered)
    assert verification.blocked is True
    assert verification.is_final_pass_candidate is False
    assert verification.artifact_issues == ("artifact_hash_mismatch:s7.git.01",)


def test_passed_evidence_without_artifacts_passes_when_no_manifest_given() -> None:
    # 无 manifest = 调用方声明不做 artifact 核对；仍可组装通过
    report = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=[one_passed_evidence("git")],
        artifact_manifest=None,
    )
    assert report.blocked is False


# --------------------------------------------------------------------------- #
# 绑定漂移
# --------------------------------------------------------------------------- #


def test_explicit_bound_equal_to_target_binding_is_accepted() -> None:
    item = evidence("git", bound=binding())
    report = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=[item],
        artifact_manifest=None,
    )
    assert report.blocked is False
    git_item = next(e for e in report.evidence if e.evidence_id == "s7.git.01")
    assert git_item.status is EvidenceStatus.PASSED
    assert git_item.bound == report.target.binding


def test_bound_mismatch_in_any_binding_field_downgrades_to_stale() -> None:
    scenarios: dict[str, dict[str, object]] = {
        "source_commit": {"source_commit": COMMIT_2},
        "package_version": {"package_version": "9.9.9"},
        "python_version": {"python_version": "3.99.0"},
        "deps_lock_sha": {"deps_lock_sha": h("other-lock")},
        "config_hash": {"config_hash": h("other-config")},
        "fixture_hash": {"fixture_hash": h("other-fixtures")},
        "data_root.realpath_hash": {"data_root": {"realpath_hash": h("other-root")}},
        "data_root.data_root_id": {"data_root": {"data_root_id": "root-9999"}},
        "data_root.db_schema_version": {"data_root": {"db_schema_version": "7"}},
        "data_root.migration_head": {"data_root": {"migration_head": "mig-0007"}},
    }
    for field, drift in scenarios.items():
        item = evidence("git", bound=binding(**drift))
        report = assemble(
            ReportKind.SYNTHETIC_GATE_ROOT,
            evidence_list=[item],
            report_id="drift",
        )
        assert report.summary.stale == 1, field
        assert report.blocked is True, field
        assert "blocked_evidence:evidence_id=s7.git.01;status=stale" in report.summary.blocking_reasons, field
        git_item = next(e for e in report.evidence if e.evidence_id == "s7.git.01")
        assert git_item.status is EvidenceStatus.STALE, field
        assert field in git_item.note, field


def test_binding_diff_lists_drift_paths() -> None:
    current = binding()
    other = binding(source_commit=COMMIT_2, data_root={"migration_head": "mig-0009"})
    drift = Binding.from_mapping(current).diff(Binding.from_mapping(other))
    assert "source_commit" in drift
    assert "data_root.migration_head" in drift
    assert "data_root.realpath_hash" not in drift


def test_current_binding_drift_reported_by_verify() -> None:
    report = assemble(ReportKind.MIGRATION_REPLICA, evidence_list=full_dimension_evidence(), report_id="final-0001")
    verification = verify_report(report.canonical_json, current_binding=binding(deps_lock_sha=h("changed-lock")))
    assert verification.binding_checked is True
    assert verification.binding_drift == ("deps_lock_sha",)
    assert verification.valid is True  # 漂移是语义结论，不是存储损坏


def test_bound_hashes_normalized_case_insensitively() -> None:
    upper = binding()
    upper["deps_lock_sha"] = h("uv.lock").upper()
    upper["config_hash"] = h("config").upper()
    data_root = dict(upper["data_root"])  # type: ignore[arg-type]
    data_root["realpath_hash"] = h("data-root").upper()
    upper["data_root"] = data_root
    item = evidence("git", bound=upper)
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[item])
    assert report.blocked is False  # 归一后与报告绑定一致
    git_item = next(e for e in report.evidence if e.evidence_id == "s7.git.01")
    assert git_item.bound == report.target.binding


# --------------------------------------------------------------------------- #
# 同绑定 passed evidence 复用
# --------------------------------------------------------------------------- #


def _origin_report(report_id: str = "origin-0001") -> FinalGateReport:
    return assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=[one_passed_evidence("git", artifact_path="evidence/git/scan.log", artifact_label="log")],
        report_id=report_id,
        artifact_manifest=manifest_for(("evidence/git/scan.log", h("log"))),
    )


def test_reuse_same_binding_passed_evidence_in_final_report() -> None:
    origin = _origin_report()
    reused = one_passed_evidence(
        "git", seq="02", artifact_path="evidence/git/scan.log", artifact_label="log"
    )
    reused["reused_from"] = {"report_id": origin.report_id, "evidence_id": "s7.git.01"}
    evidence_list = [reused, *full_dimension_evidence()[1:]]  # git 由复用条目提供
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=evidence_list,
        report_id="final-0001",
        artifact_manifest=manifest_for(("evidence/git/scan.log", h("log"))),
        reuse_origins={origin.report_id: origin},
    )
    assert report.blocked is False
    assert report.is_final_pass_candidate is True
    git_item = next(e for e in report.evidence if e.evidence_id == "s7.git.02")
    assert git_item.status is EvidenceStatus.PASSED
    assert git_item.reused_from is not None
    assert report.overrides == ()


def test_reuse_without_origin_marks_stale() -> None:
    """复用引用缺 origin（fail-closed）：该项降级 stale，报告阻断，绝不静默放行。"""
    reused = one_passed_evidence("git", seq="02")
    reused["reused_from"] = {"report_id": "missing-origin", "evidence_id": "s7.git.01"}
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=[reused, *full_dimension_evidence()[1:]],
        report_id="final-0001",
        reuse_origins=None,
    )
    assert report.summary.stale == 1
    assert report.blocked is True
    assert report.is_final_pass_candidate is False
    git_item = next(e for e in report.evidence if e.evidence_id == "s7.git.02")
    assert "reuse_origin_not_found" in git_item.note
    # verify 侧（重启复验）同样：复用出处不可证明 → 该条仍阻断（fail-closed）
    verification = verify_report(report.canonical_json)
    assert verification.valid is True
    assert verification.blocked is True
    assert "blocked_evidence:evidence_id=s7.git.02;status=stale" in verification.blocking_reasons


def test_reuse_binding_drift_is_rejected_and_marks_stale() -> None:
    origin = _origin_report()
    reused = one_passed_evidence("git", seq="02")
    reused["reused_from"] = {"report_id": origin.report_id, "evidence_id": "s7.git.01"}
    # 当前绑定 source_commit 不同 → 复用漂移 → 该条 stale
    current = binding(source_commit=COMMIT_2)
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=[reused, *full_dimension_evidence()[1:]],
        binding_map=current,
        report_id="final-0001",
        reuse_origins={origin.report_id: origin},
    )
    assert report.summary.stale == 1
    assert report.blocked is True
    assert report.is_final_pass_candidate is False
    git_item = next(e for e in report.evidence if e.evidence_id == "s7.git.02")
    assert "reuse_binding_drift:source_commit" in git_item.note
    verdict = validate_reuse(
        origin,
        current_binding=binding(source_commit=COMMIT_2),
        evidence_id="s7.git.01",
    )
    assert verdict.reusable is False
    assert "reuse_binding_drift:source_commit" in verdict.reasons


def test_reuse_rejected_when_origin_evidence_not_passed() -> None:
    origin = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=[
            one_passed_evidence("git", status="failed", artifact_path="evidence/git/scan.log", artifact_label="log")
        ],
        report_id="origin-bad",
    )
    reused = one_passed_evidence("git", seq="02")
    reused["reused_from"] = {"report_id": origin.report_id, "evidence_id": "s7.git.01"}
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=[reused, *full_dimension_evidence()[1:]],
        report_id="final-0001",
        reuse_origins={origin.report_id: origin},
    )
    assert report.summary.stale == 1
    git_item = next(e for e in report.evidence if e.evidence_id == "s7.git.02")
    assert "reuse_origin_not_passed" in git_item.note
    verdict = validate_reuse(origin, current_binding=binding(), evidence_id="s7.git.01")
    assert verdict.reusable is False
    assert "reuse_origin_not_passed" in verdict.reasons


def test_reuse_rejected_when_origin_evidence_missing() -> None:
    origin = _origin_report()
    verdict = validate_reuse(origin, current_binding=binding(), evidence_id="s7.media.99")
    assert verdict.reusable is False
    assert "reuse_origin_evidence_not_found" in verdict.reasons


def test_reuse_rejected_on_cross_dimension_mismatch() -> None:
    """跨维度复用拒绝：media evidence 不得拿 git origin 顶替（维度必须一致）。"""
    origin = _origin_report()  # origin 里是 s7.git.01（dimension=git，passed）
    reused = one_passed_evidence("media", seq="02")
    reused["reused_from"] = {"report_id": origin.report_id, "evidence_id": "s7.git.01"}
    report = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=[reused],
        report_id="cross-dim",
        reuse_origins={origin.report_id: origin},
    )
    assert report.summary.stale == 1
    assert report.blocked is True
    media_item = next(e for e in report.evidence if e.evidence_id == "s7.media.02")
    assert "reuse_dimension_mismatch" in media_item.note
    # 同维度（git→git）复用不受影响
    same_dim = one_passed_evidence("git", seq="02")
    same_dim["reused_from"] = {"report_id": origin.report_id, "evidence_id": "s7.git.01"}
    ok_report = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=[same_dim],
        reuse_origins={origin.report_id: origin},
    )
    assert ok_report.blocked is False


def test_reuse_rejected_when_origin_artifact_tampered() -> None:
    origin = _origin_report()
    verdict = validate_reuse(
        origin,
        current_binding=binding(),
        evidence_id="s7.git.01",
        artifact_manifest=manifest_for(("evidence/git/scan.log", h("tampered"))),
    )
    assert verdict.reusable is False
    assert "reuse_artifact_hash_mismatch" in verdict.reasons
    verdict2 = validate_reuse(origin, current_binding=binding(), evidence_id="s7.git.01", artifact_manifest={})
    assert verdict2.reusable is False
    assert "reuse_artifact_missing" in verdict2.reasons


def test_reuse_rejected_when_origin_report_tampered() -> None:
    origin = _origin_report()
    tampered_mapping = origin.to_report_mapping()
    tampered_mapping["generated_at"] = "2026-09-09T00:00:00+00:00"  # 破坏自哈希
    verdict = validate_reuse(tampered_mapping, current_binding=binding(), evidence_id="s7.git.01")
    assert verdict.reusable is False
    assert "reuse_origin_invalid" in verdict.reasons


def test_reuse_origin_report_id_mismatch_rejected() -> None:
    origin = _origin_report()
    reused = one_passed_evidence("git", seq="02")
    reused["reused_from"] = {"report_id": origin.report_id, "evidence_id": "s7.git.01"}
    with pytest.raises(CommerceOpsError):
        assemble(
            ReportKind.MIGRATION_REPLICA,
            evidence_list=[reused, *full_dimension_evidence()[1:]],
            report_id="final-0001",
            reuse_origins={"wrong-id": origin},
        )


def test_reused_evidence_must_be_declared_passed() -> None:
    reused = one_passed_evidence("git", seq="02", status="failed")
    reused["reused_from"] = {"report_id": "origin-0001", "evidence_id": "s7.git.01"}
    with pytest.raises(ValidationFailedError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[reused])


def test_verify_rechecks_reuse_with_origins() -> None:
    origin = _origin_report()
    reused = one_passed_evidence("git", seq="02")
    reused["reused_from"] = {"report_id": origin.report_id, "evidence_id": "s7.git.01"}
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=[reused, *full_dimension_evidence()[1:]],
        report_id="final-0001",
        reuse_origins={origin.report_id: origin},
    )
    assert report.blocked is False
    verification = verify_report(
        report.canonical_json,
        reuse_origins={origin.report_id: origin},
    )
    assert verification.valid is True
    assert verification.blocked is False
    assert verification.is_final_pass_candidate is True
    # 复验时缺少 origins：复用出处不可证明 → 该条 stale → 阻断（fail-closed）
    verification_no_origins = verify_report(report.canonical_json)
    assert verification_no_origins.valid is True
    assert verification_no_origins.blocked is True
    assert verification_no_origins.status_overrides[0].reasons == ("reuse_origin_not_found",)


# --------------------------------------------------------------------------- #
# 自哈希 / summary 篡改与 canonical 存储
# --------------------------------------------------------------------------- #


def test_self_hash_tamper_detected() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    tampered = bytearray(report.canonical_json)
    index = tampered.find(b"run-0001")  # 修改 body 中 report_id 值（非结构性）
    assert index != -1
    tampered[index + 2] = ord("X") if tampered[index + 2] != ord("X") else ord("Y")
    verification = verify_report(bytes(tampered))
    assert verification.valid is False
    assert verification.self_hash_ok is False
    assert "self_hash_mismatch" in verification.reasons_invalid


def test_report_sha256_field_shape_tamper_detected() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    mapping = report.to_report_mapping()
    mapping["report_sha256"] = "zz" * 32
    verification = verify_report(mapping)
    assert verification.valid is False
    assert any("invalid_sha256" in reason for reason in verification.reasons_invalid)


def test_summary_tamper_detected_even_with_recomputed_hash() -> None:
    """攻击者重算自哈希后篡改 summary 仍被拒绝（summary 必须与 evidence 自洽）。"""
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    mapping = report.to_report_mapping()
    mapping["summary"]["passed"] = 2  # 与 evidence 不符
    body = {key: value for key, value in mapping.items() if key != "report_sha256"}
    mapping["report_sha256"] = hashlib.sha256(canonical_dumps(body)).hexdigest()
    verification = verify_report(mapping)
    assert verification.valid is False
    assert verification.self_hash_ok is True  # 哈希被重算过 → 一致
    assert verification.summary_matches_stored is False
    assert "summary_mismatch" in verification.reasons_invalid


def test_non_canonical_storage_detected() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    with_newline = report.canonical_json + b"\n"
    verification = verify_report(with_newline)
    assert verification.valid is False
    assert verification.canonical_bytes_ok is False
    assert "non_canonical_bytes" in verification.reasons_invalid


def test_verify_accepts_self_consistent_report_as_valid_even_when_blocked() -> None:
    # valid ≠ 通过：blocked 报告本身结构有效
    report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=full_dimension_evidence()[:-1],  # 缺 rollback
        report_id="final-x",
    )
    verification = verify_report(report.canonical_json)
    assert verification.valid is True
    assert verification.blocked is True
    assert verification.is_final_pass_candidate is False


# --------------------------------------------------------------------------- #
# 结构 fail-closed：未知字段/重复/坏 hash/形状
# --------------------------------------------------------------------------- #


def test_unknown_report_field_rejected() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    mapping = report.to_report_mapping()
    mapping["extra"] = True
    verification = verify_report(mapping)
    assert verification.valid is False
    assert "unknown_field:report.extra" in verification.reasons_invalid


def test_unknown_evidence_field_rejected() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    mapping = report.to_report_mapping()
    mapping["evidence"][0]["bogus"] = 1
    verification = verify_report(mapping)
    assert verification.valid is False
    assert "unknown_field:report.evidence[0].bogus" in verification.reasons_invalid


def test_unknown_nested_fields_rejected() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    base = report.to_report_mapping()

    def tampered(mutator):
        mapping = copy.deepcopy(base)
        mutator(mapping)
        return mapping

    assert not verify_report(tampered(lambda m: m["target"]["binding"].update(extra_field="x"))).valid
    assert not verify_report(tampered(lambda m: m["target"]["binding"]["data_root"].update(extra="x"))).valid
    assert not verify_report(tampered(lambda m: m["generated_by"].update(extra="x"))).valid
    assert not verify_report(tampered(lambda m: m["target"].update(extra="x"))).valid
    assert not verify_report(
        tampered(lambda m: m["evidence"][0]["artifacts"].append(
            {"path": "evidence/git/a.log", "sha256": h("a"), "kind": "log", "extra": 1}
        ))
    ).valid
    assert not verify_report(tampered(lambda m: m["summary"].update(extra=1))).valid


def test_duplicate_evidence_id_rejected() -> None:
    items = [one_passed_evidence("git"), one_passed_evidence("git")]
    with pytest.raises(ConflictError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=items)
    # 存储侧同样拒绝
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    mapping = report.to_report_mapping()
    mapping["evidence"].append(copy.deepcopy(mapping["evidence"][0]))
    verification = verify_report(mapping)
    assert verification.valid is False
    assert any("duplicate_evidence" in reason for reason in verification.reasons_invalid)


def test_duplicate_artifact_path_rejected() -> None:
    item = evidence(
        "git",
        artifacts=[
            {"path": "evidence/git/a.log", "sha256": h("a"), "kind": "log"},
            {"path": "evidence/git/a.log", "sha256": h("b"), "kind": "log"},
        ],
    )
    with pytest.raises(InvalidArgumentError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[item])


def test_bad_hash_shapes_rejected() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    base = report.to_report_mapping()
    for path, value in (
        ("deps_lock_sha", "not-a-hash"),
        ("config_hash", "abc"),
        ("fixture_hash", "Z" * 63),
        ("data_root.realpath_hash", ""),
    ):
        mapping = copy.deepcopy(base)
        target = mapping["target"]["binding"]
        if "." in path:
            nested, field = path.split(".")
            target[nested][field] = value
        else:
            target[path] = value
        verification = verify_report(mapping)
        assert not verification.valid, path
        assert any("invalid_sha256" in reason for reason in verification.reasons_invalid), path


def test_bad_commit_sha_rejected() -> None:
    with pytest.raises(InvalidArgumentError):
        assemble(
            ReportKind.SYNTHETIC_GATE_ROOT,
            evidence_list=[],
            binding_map=binding(source_commit="not-a-commit"),
        )
    with pytest.raises(InvalidArgumentError):
        assemble(
            ReportKind.SYNTHETIC_GATE_ROOT,
            evidence_list=[],
            binding_map=binding(source_commit="a" * 41),  # 既非 40 也非 64
        )


def test_schema_version_gate_kind_runtime_validation() -> None:
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    base = report.to_report_mapping()

    def tampered(mutator):
        mapping = copy.deepcopy(base)
        mutator(mapping)
        return mapping

    assert not verify_report(tampered(lambda m: m.update(schema_version=2))).valid
    assert not verify_report(tampered(lambda m: m.update(gate="other"))).valid
    assert not verify_report(tampered(lambda m: m["target"].update(kind="stage7_barrier"))).valid
    assert not verify_report(tampered(lambda m: m["target"].update(runtime_mode="writable"))).valid


def test_kind_validation_at_assemble() -> None:
    with pytest.raises(ValidationFailedError):
        assemble("stage7_barrier", evidence_list=[])


def test_generated_at_validation() -> None:
    assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[], generated_at=FIXED_AT_DT)
    assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[], generated_at=FIXED_AT)
    with pytest.raises(CommerceOpsError):
        assemble(
            ReportKind.SYNTHETIC_GATE_ROOT,
            evidence_list=[],
            generated_at="2026-09-08T10:00:00",  # naive
        )
    with pytest.raises(CommerceOpsError):
        assemble(
            ReportKind.SYNTHETIC_GATE_ROOT,
            evidence_list=[],
            generated_at="not-a-date",
        )


def test_report_id_and_actor_tokens() -> None:
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[], report_id="bad id")
    with pytest.raises(CommerceOpsError):
        assemble(
            ReportKind.SYNTHETIC_GATE_ROOT,
            evidence_list=[],
            generated_by={"actor": "bad\nactor", "source": "codex_manual"},
        )
    with pytest.raises(CommerceOpsError):
        assemble(
            ReportKind.SYNTHETIC_GATE_ROOT,
            evidence_list=[],
            generated_by={"actor": "codex", "source": "robot"},
        )


def test_evidence_id_rules() -> None:
    bad = one_passed_evidence("git")
    bad["evidence_id"] = "git-01"  # 不符合 s7.<维度>.<序号>
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[bad])
    mismatch = one_passed_evidence("git")
    mismatch["evidence_id"] = "s7.product.99"  # 维度部件与 dimension=git 不一致
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[mismatch])


def test_unknown_status_and_test_type_rejected() -> None:
    bad_status = evidence("git", status="pending", exit_code=0)
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[bad_status])
    bad_type = evidence("git", test_type="fuzz")
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[bad_type])


def test_passed_requires_zero_exit_code() -> None:
    bad = one_passed_evidence("git")
    bad["exit_code"] = 3
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[bad])


def test_failed_requires_exit_code_and_numeric_rules() -> None:
    no_exit = one_passed_evidence("git", status="failed", exit_code=None)
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[no_exit])
    float_duration = one_passed_evidence("git", duration_ms=1.5)
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[float_duration])
    bool_duration = one_passed_evidence("git", duration_ms=True)
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[bool_duration])
    negative = one_passed_evidence("git", duration_ms=-1)
    with pytest.raises(CommerceOpsError):
        assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[negative])


def test_artifact_path_rules() -> None:
    for bad_path in ("/abs/path.log", "../escape.log", "a\\b.log", "a:b.log", "a/../b.log", "", "dir/"):
        item = evidence(
            "git",
            artifacts=[{"path": bad_path, "sha256": h("x"), "kind": "log"}],
        )
        with pytest.raises(InvalidArgumentError):
            assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[item])


def test_manifest_input_validation() -> None:
    report = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=[one_passed_evidence("git", artifact_path="evidence/git/a.log", artifact_label="a")],
    )
    with pytest.raises(InvalidArgumentError):
        verify_report(report.canonical_json, artifact_manifest={"evidence/git/a.log": "not-hex"})
    with pytest.raises(InvalidArgumentError):
        verify_report(report.canonical_json, artifact_manifest={"../bad": h("x")})


def test_verify_report_input_type_guards() -> None:
    with pytest.raises(TypeError):
        verify_report(123)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        verify_report(None)  # type: ignore[arg-type]
    assert not verify_report(b"[]").valid  # 顶层非对象
    assert not verify_report(b"{oops").valid  # 坏 JSON


def test_duplicate_json_key_in_stored_bytes_rejected() -> None:
    verification = verify_report(b'{"a":1,"a":2}')
    assert verification.valid is False
    assert "duplicate_key" in verification.reasons_invalid


def test_nonfinite_value_in_stored_report_rejected() -> None:
    verification = verify_report(b'{"x":1e999}')
    assert verification.valid is False
    assert "nonfinite_number" in verification.reasons_invalid


def test_non_object_top_level_rejected() -> None:
    verification = verify_report(canonical_dumps([1, 2]))
    assert verification.valid is False
    assert "not_object" in verification.reasons_invalid


# --------------------------------------------------------------------------- #
# 授权生命周期（§4.5/§5 纯判定；本模块不调用 enable-writes）
# --------------------------------------------------------------------------- #


def _final_candidate_report() -> FinalGateReport:
    return assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=full_dimension_evidence(),
        report_id="final-0001",
    )


def test_authorization_holds_for_valid_final_candidate() -> None:
    report = _final_candidate_report()
    verdict = check_writable_authorization(report.canonical_json, current_binding=binding())
    assert verdict.holds is True
    assert verdict.reasons == ()


def test_authorization_fails_when_current_binding_drifts() -> None:
    report = _final_candidate_report()
    for drift, field in (
        ({"source_commit": COMMIT_2}, "source_commit"),
        ({"python_version": "3.12.10"}, "python_version"),
        ({"deps_lock_sha": h("other-lock")}, "deps_lock_sha"),
        ({"config_hash": h("other-config")}, "config_hash"),
        ({"fixture_hash": h("other-fixtures")}, "fixture_hash"),
        ({"package_version": "0.2.0"}, "package_version"),
        ({"data_root": {"data_root_id": "root-9999"}}, "data_root.data_root_id"),
        ({"data_root": {"db_schema_version": "7"}}, "data_root.db_schema_version"),
        ({"data_root": {"migration_head": "mig-0007"}}, "data_root.migration_head"),
        ({"data_root": {"realpath_hash": h("other-root")}}, "data_root.realpath_hash"),
    ):
        verdict = check_writable_authorization(report.canonical_json, current_binding=binding(**drift))
        assert verdict.holds is False, field
        assert any(field in reason for reason in verdict.reasons), field


def test_authorization_never_holds_for_synthetic_report() -> None:
    perfect_synthetic = assemble(
        ReportKind.SYNTHETIC_GATE_ROOT,
        evidence_list=full_dimension_evidence(),
        report_id="fake-final",
    )
    verdict = check_writable_authorization(perfect_synthetic.canonical_json, current_binding=binding())
    assert verdict.holds is False
    assert "requires_migration_replica_final_report" in verdict.reasons


def test_authorization_fails_when_report_blocked_or_tampered() -> None:
    report = _final_candidate_report()
    # 阻断
    blocked_report = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=[one_passed_evidence("git", status="failed"), *full_dimension_evidence()[1:]],
        report_id="final-x",
    )
    verdict = check_writable_authorization(blocked_report.canonical_json, current_binding=binding())
    assert verdict.holds is False
    assert "report_blocked" in verdict.reasons
    # 自哈希/结构篡改
    tampered = bytearray(report.canonical_json)
    index = tampered.find(b'"git"')
    assert index != -1
    tampered[index + 1] = ord("G")  # 维度值 git→Git（结构性安全，语义非法）
    verdict2 = check_writable_authorization(bytes(tampered), current_binding=binding())
    assert verdict2.holds is False
    assert any("report_invalid" in reason for reason in verdict2.reasons)
    # 缺当前绑定
    verdict3 = check_writable_authorization(report.canonical_json)
    assert verdict3.holds is False
    assert "current_binding_required" in verdict3.reasons
    # 重启后 artifact 失效 → 授权不成立（重启不绕过门禁）
    items = full_dimension_evidence()
    for item in items:
        item["artifacts"] = [
            {"path": f"evidence/{item['dimension']}/out.log", "sha256": h(item["dimension"]), "kind": "log"}
        ]
    manifest = {f"evidence/{item['dimension']}/out.log": h(item["dimension"]) for item in items}
    report_with_artifacts = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=items,
        report_id="final-0001",
        artifact_manifest=manifest,
    )
    assert check_writable_authorization(
        report_with_artifacts.canonical_json, current_binding=binding(), artifact_manifest=manifest
    ).holds is True
    tampered_manifest = dict(manifest)
    tampered_manifest["evidence/git/out.log"] = h("evil")
    verdict4 = check_writable_authorization(
        report_with_artifacts.canonical_json, current_binding=binding(), artifact_manifest=tampered_manifest
    )
    assert verdict4.holds is False
    assert "report_blocked" in verdict4.reasons


def _reused_final_report() -> tuple[FinalGateReport, FinalGateReport, dict[str, str]]:
    """migration_replica 最终候选（git 由同绑定 passed origin 显式复用）。

    返回 (final, origin, manifest)。manifest 覆盖 final 与 origin 声明的全部
    artifact 路径。
    """
    origin = _origin_report()
    reused = one_passed_evidence("git", seq="02", artifact_path="evidence/git/scan.log", artifact_label="log")
    reused["reused_from"] = {"report_id": origin.report_id, "evidence_id": "s7.git.01"}
    manifest = manifest_for(("evidence/git/scan.log", h("log")))
    final = assemble(
        ReportKind.MIGRATION_REPLICA,
        evidence_list=[reused, *full_dimension_evidence()[1:]],
        report_id="final-0001",
        artifact_manifest=manifest,
        reuse_origins={origin.report_id: origin},
    )
    return final, origin, manifest


def test_authorization_holds_for_reused_final_with_origins_and_manifest() -> None:
    """合法 reused 最终报告：同绑定 origin + origins + 完整匹配 manifest → holds。"""
    final, origin, manifest = _reused_final_report()
    verdict = check_writable_authorization(
        final.canonical_json,
        current_binding=binding(),
        artifact_manifest=manifest,
        reuse_origins={origin.report_id: origin},
    )
    assert verdict.holds is True
    assert verdict.reasons == ()


def test_authorization_rejects_reused_final_without_origins() -> None:
    """相同报告遗漏 origins → 复用出处不可证明 → fail-closed 拒绝。"""
    final, _origin, manifest = _reused_final_report()
    verdict = check_writable_authorization(
        final.canonical_json,
        current_binding=binding(),
        artifact_manifest=manifest,
        reuse_origins=None,
    )
    assert verdict.holds is False
    assert "report_blocked" in verdict.reasons
    assert "not_final_pass_candidate" in verdict.reasons


def test_authorization_rejects_reused_final_without_manifest() -> None:
    """含 artifacts / 复用出处的报告遗漏 artifact_manifest → 明确拒绝（不跳过完整性）。"""
    final, origin, _manifest = _reused_final_report()
    verdict = check_writable_authorization(
        final.canonical_json,
        current_binding=binding(),
        artifact_manifest=None,
        reuse_origins={origin.report_id: origin},
    )
    assert verdict.holds is False
    assert "artifact_manifest_required" in verdict.reasons


def test_authorization_rejects_artifact_bearing_report_without_manifest() -> None:
    """非复用但声明 artifacts 的最终报告：无 manifest 同样拒绝。"""
    items = full_dimension_evidence()
    items[0]["artifacts"] = [
        {"path": "evidence/git/scan.log", "sha256": h("log"), "kind": "log"}
    ]
    final = assemble(ReportKind.MIGRATION_REPLICA, evidence_list=items, report_id="final-0001")
    assert final.is_final_pass_candidate is True
    verdict = check_writable_authorization(final.canonical_json, current_binding=binding(), artifact_manifest=None)
    assert verdict.holds is False
    assert "artifact_manifest_required" in verdict.reasons
    # 提供不完整/不匹配 manifest → 明确阻断（不是跳过）
    verdict_bad = check_writable_authorization(
        final.canonical_json,
        current_binding=binding(),
        artifact_manifest=manifest_for(("evidence/git/scan.log", h("evil"))),
    )
    assert verdict_bad.holds is False
    assert "report_blocked" in verdict_bad.reasons
    # 提供完整匹配 manifest → 继续
    verdict_ok = check_writable_authorization(
        final.canonical_json,
        current_binding=binding(),
        artifact_manifest=manifest_for(("evidence/git/scan.log", h("log"))),
    )
    assert verdict_ok.holds is True


def test_authorization_rejects_tampered_reuse_origin() -> None:
    """篡改仍拒绝：origin 自哈希被破坏 → 复用不可证明 → fail-closed。"""
    final, origin, manifest = _reused_final_report()
    tampered_origin = origin.to_report_mapping()
    tampered_origin["generated_at"] = "2026-09-09T00:00:00+00:00"  # 破坏原报告自哈希
    verdict = check_writable_authorization(
        final.canonical_json,
        current_binding=binding(),
        artifact_manifest=manifest,
        reuse_origins={origin.report_id: tampered_origin},
    )
    assert verdict.holds is False
    assert "report_blocked" in verdict.reasons


def test_derive_summary_is_pure_and_consistent() -> None:
    evs = [Evidence.from_mapping(one_passed_evidence("git"))]
    summary = derive_summary(evs, ReportKind.SYNTHETIC_GATE_ROOT)
    assert summary.passed == 1 and summary.total == 1 and summary.blocked is False
    assert final_pass_candidate(ReportKind.SYNTHETIC_GATE_ROOT, evs) is False
    assert final_pass_candidate(ReportKind.MIGRATION_REPLICA, []) is False
    assert final_pass_candidate(ReportKind.MIGRATION_REPLICA, evs) is False  # 只有 1 维


def test_module_is_pure_domain_no_env_no_io_no_shell() -> None:
    """内核源码不含 env/子进程/文件 IO/运行态写入（AST 级静态检查）。"""
    import ast

    import commerce_ops.application.acceptance.contracts as contracts_module
    import commerce_ops.application.acceptance.report as report_module

    banned_imports = {"os", "subprocess", "pathlib", "socket", "shutil", "urllib"}
    banned_calls = {"open", "system", "popen", "getenv", "remove", "unlink", "rename"}
    banned_attrs = {"environ", "getenv", "putenv", "popen", "system"}

    def scan(module) -> None:
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned_imports, alias.name
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] not in banned_imports, node.module
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in banned_calls:
                    raise AssertionError(node.func.id)
                if isinstance(node.func, ast.Attribute) and node.func.attr in banned_calls:
                    raise AssertionError(node.func.attr)
            elif isinstance(node, ast.Attribute) and node.attr in banned_attrs:
                raise AssertionError(node.attr)

    for module in (contracts_module, report_module):
        scan(module)
    # 报告映射不含任何 env 名称；错误 reason 不带路径分隔符
    report = assemble(ReportKind.SYNTHETIC_GATE_ROOT, evidence_list=[one_passed_evidence("git")])
    mapping_text = json.dumps(report.to_report_mapping(), ensure_ascii=False)
    assert "COMMERCE_OPS_DATA_ROOT" not in mapping_text
    assert "COMMERCE_OPS_SECRETS_ROOT" not in mapping_text
    verification = verify_report(report.canonical_json, current_binding=binding())
    assert verification.valid is True
