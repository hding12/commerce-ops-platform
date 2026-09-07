"""S7-03 final-gate 机器报告生成/校验内核（纯领域，只用 Python 标准库）。

本模块只**组装和验证调用方显式提供的证据**：

- 不运行 shell、不执行测试、不读取 env 或正式数据、不访问任何文件/数据根；
- 不改变 system runtime mode、不调用 enable-writes（enable-writes 的前置判定由
  纯函数 ``check_writable_authorization`` 表达，不产生任何副作用）；
- artifact 的当前哈希由调用方经 ``artifact_manifest``（路径 → sha256）显式提供，
  本模块只做逐项核对，自身不做文件 IO。

报告分两类，类别语义被硬编码冻结（不可由调用方覆盖）：

- ``synthetic_gate_root``：S7-03 合成环境 pre-gate。无论 evidence 是否齐全、
  是否全 passed，本模块**绝不**给它产生 Stage 7 Barrier / 最终通过结论：
  ``conclusion`` 只能是 ``pre_gate_passed`` / ``pre_gate_blocked``；
  ``is_final_pass_candidate`` 恒为 False。
- ``migration_replica``：S7-04 最终报告。只有 13 维证据齐全且
  failed/unknown/missing/stale 全零（即 ``blocked == False``）才可形成
  ``final_pass_candidate``；Stage 7 Barrier 由 Codex 在正式树基于该候选宣布，
  本模块不自行宣称。

冻结决策（fail-closed）：

- 未知字段、坏哈希形状、重复 evidence、重复 artifact path、非 canonical 存储、
  自哈希不符、summary 与 evidence 不符 → ``verify_report`` 判 ``valid == False``
  并给出稳定 reason；``assemble_report`` 对非法输入直接抛异常。
- evidence 显式 ``bound`` 与 ``target.binding`` 任何字段不一致 → 该项降级
  ``stale``（passed 声明被漂移覆盖）。
- 已声明 passed 的 evidence，其 artifact 在当前 manifest 中缺失或哈希不符 →
  降级 ``stale``（artifact 被修改/删除无法证明）。
- 同绑定 passed evidence 的显式复用（``reused_from``）：校验原报告结构/自哈希/
  绑定逐字段一致/原 evidence 为 passed/原 artifact 与当前 manifest 一致；
  任一不满足 → 复用项降级 ``stale``（须重跑）。
- 报告/evidence 绑定与“当前绑定”比较（如服务重启/复验场景）：
  commit/package/python/lock/config/input(data_root 位置/标识/schema/migration)
  任何一项漂移 → ``binding_drift`` 非空、授权判定失败。
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from commerce_ops.application.contracts.dto import to_iso8601, utc_now
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    FieldIssue,
    InvalidArgumentError,
    ValidationFailedError,
)

from .canonical import CanonicalJsonError, canonical_dumps, canonical_loads, canonical_object_hash
from .contracts import (
    CONCLUSION_FINAL_BLOCKED,
    CONCLUSION_FINAL_PASS_CANDIDATE,
    CONCLUSION_PRE_GATE_BLOCKED,
    CONCLUSION_PRE_GATE_PASSED,
    DIMENSION_ORDER,
    GATE,
    REPORT_FIELDS,
    REPORT_KIND_ORDER,
    RUNTIME_MODE_MAINTENANCE_READ_ONLY,
    SCHEMA_VERSION,
    Binding,
    Dimension,
    Evidence,
    EvidenceStatus,
    GeneratedBy,
    ReportKind,
    ReportTarget,
    ReuseRef,
    Summary,
    normalize_artifact_path,
    normalize_evidence_id,
    normalize_loose_token,
    normalize_sha256,
)

# --------------------------------------------------------------------------- #
# 结果载体
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class StatusOverride:
    """校验/组装时对某条 evidence 状态的有效降级（declared → effective）。"""

    evidence_id: str
    declared: str
    effective: str
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FinalGateReport:
    """组装完成的最终报告（冻结；canonical JSON 与自哈希在构造时计算）。"""

    schema_version: int
    gate: str
    report_id: str
    generated_at: str
    generated_by: GeneratedBy
    target: ReportTarget
    evidence: tuple[Evidence, ...]
    summary: Summary
    report_sha256: str
    canonical_json: bytes
    overrides: tuple[StatusOverride, ...] = ()

    @property
    def blocked(self) -> bool:
        return self.summary.blocked

    @property
    def conclusion(self) -> str:
        return conclusion_for(self.target.kind, self.summary.blocked)

    @property
    def is_final_pass_candidate(self) -> bool:
        return final_pass_candidate(self.target.kind, self.evidence)

    def to_report_mapping(self) -> dict[str, Any]:
        return _report_mapping(
            schema_version=self.schema_version,
            gate=self.gate,
            report_id=self.report_id,
            generated_at=self.generated_at,
            generated_by=self.generated_by,
            target=self.target,
            evidence=self.evidence,
            summary=self.summary,
            report_sha256=self.report_sha256,
        )


@dataclass(frozen=True, slots=True)
class Verification:
    """``verify_report`` 的结果（对任何字节/文本/映射输入都返回，不抛内容异常）。

    ``valid`` 表示存储内容结构/自哈希/summary 一致性全部成立；
    ``blocked``/``conclusion``/``is_final_pass_candidate`` 等语义判定基于
    “有效视图”（含 artifact/binding/reuse 降级后的 effective 状态）。
    ``evidence`` 为存储声明的 evidence（declared 视图），供授权层判断
    完整性前置（artifacts / reuse 声明需要 manifest 证明）。
    """

    valid: bool
    reasons_invalid: tuple[str, ...]
    canonical_bytes_ok: bool
    self_hash_ok: bool
    summary_matches_stored: bool
    kind: ReportKind | None
    blocked: bool | None
    blocking_reasons: tuple[str, ...]
    conclusion: str | None
    is_final_pass_candidate: bool
    status_overrides: tuple[StatusOverride, ...]
    binding_checked: bool
    binding_drift: tuple[str, ...]
    artifact_checked: bool
    artifact_issues: tuple[str, ...]
    effective_summary: Summary | None
    evidence: tuple[Evidence, ...] = ()


@dataclass(frozen=True, slots=True)
class ReuseVerdict:
    """同绑定 passed evidence 复用的校验结论。"""

    reusable: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AuthorizationVerdict:
    """enable-writes 前置/重启授权复验的纯判定（无副作用，不改变运行模式）。"""

    holds: bool
    reasons: tuple[str, ...]


# --------------------------------------------------------------------------- #
# 内部：解析（结构 + 语义常量校验，fail-closed 抛异常）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _ParsedReport:
    obj: dict[str, Any]
    report_id: str
    generated_at: str
    generated_by: GeneratedBy
    target: ReportTarget
    evidence: tuple[Evidence, ...]
    summary: Summary
    report_sha256: str


def _invalid_argument(field: str, reason: str, message: str) -> None:
    raise InvalidArgumentError(message, details={"field": field, "reason": reason})


def _validation(field: str, reason: str, message: str) -> None:
    raise ValidationFailedError(
        message, issues=[FieldIssue(field=field, code=reason, message=message)]
    )


def _check_only(mapping: Mapping[str, Any], allowed: frozenset[str], field: str) -> None:
    for key in mapping:
        if key not in allowed:
            _invalid_argument(f"{field}.{key}", "unknown_field", f"{field} has unknown field")


def _parse_generated_by(mapping: Mapping[str, Any]) -> GeneratedBy:
    return GeneratedBy.from_mapping(mapping)


def _parse_target(mapping: Mapping[str, Any]) -> ReportTarget:
    return ReportTarget.from_mapping(mapping)


def _parse_time(value: Any, *, field: str) -> str:
    """生成时间：接受 tz-aware datetime 或 ISO-8601 文本，统一 UTC 规范形态。"""
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            _invalid_argument(field, "invalid_datetime", f"{field} must be timezone-aware")
        return to_iso8601(value)
    if not isinstance(value, str):
        _invalid_argument(field, "invalid_type", f"{field} must be an ISO-8601 string or datetime")
    try:
        parsed = _dt.datetime.fromisoformat(value)
    except ValueError as exc:
        _invalid_argument(field, "invalid_datetime", f"{field} must be a valid ISO-8601 datetime")
        raise AssertionError("unreachable") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        _invalid_argument(field, "invalid_datetime", f"{field} must be timezone-aware")
    return to_iso8601(parsed)


def _parse_report_mapping(obj: dict[str, Any]) -> _ParsedReport:
    """结构解析：未知字段/形状/值集非法一律抛 CommerceOpsError。"""
    _check_only(obj, REPORT_FIELDS, "report")
    schema_version = obj["schema_version"]
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != SCHEMA_VERSION:
        _invalid_argument("report.schema_version", "bad_schema_version", "schema_version must equal 1")
    if obj["gate"] != GATE:
        _invalid_argument("report.gate", "bad_gate", "gate must equal s7-final")
    report_id = normalize_loose_token(obj["report_id"], field="report.report_id")
    generated_at = _parse_time(obj["generated_at"], field="report.generated_at")
    generated_by = _parse_generated_by(obj["generated_by"])
    target = _parse_target(obj["target"])
    raw_evidence = obj["evidence"]
    if not isinstance(raw_evidence, list):
        _invalid_argument("report.evidence", "invalid_type", "report.evidence must be a list")
    evidence_list: list[Evidence] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_evidence):
        evidence = Evidence.from_mapping(raw, field=f"report.evidence[{index}]")
        if evidence.evidence_id in seen_ids:
            raise ConflictError(
                "duplicate evidence_id in report",
                details={"field": f"report.evidence[{index}].evidence_id", "reason": "duplicate_evidence"},
            )
        seen_ids.add(evidence.evidence_id)
        evidence_list.append(evidence)
    stored_summary = Summary.from_mapping(obj["summary"])
    report_sha256 = normalize_sha256(obj["report_sha256"], field="report.report_sha256")
    return _ParsedReport(
        obj=obj,
        report_id=report_id,
        generated_at=generated_at,
        generated_by=generated_by,
        target=target,
        evidence=tuple(evidence_list),
        summary=stored_summary,
        report_sha256=report_sha256,
    )


def _normalize_manifest(artifact_manifest: Mapping[str, str] | None) -> dict[str, str] | None:
    """校验并归一 artifact manifest（路径 → sha256）。None 表示不核对 artifact。"""
    if artifact_manifest is None:
        return None
    result: dict[str, str] = {}
    for raw_path, raw_sha in artifact_manifest.items():
        path = normalize_artifact_path(raw_path, field="artifact_manifest.path")
        if path in result:
            _invalid_argument(
                "artifact_manifest.path", "duplicate_artifact_path", "duplicate path in artifact_manifest"
            )
        result[path] = normalize_sha256(raw_sha, field="artifact_manifest.sha256")
    return result


def _normalize_origin(raw: Any) -> _ParsedReport:
    """把 origin 报告（Mapping / FinalGateReport / 字节）解析为内部结构。"""
    if isinstance(raw, FinalGateReport):
        obj = raw.to_report_mapping()
    elif isinstance(raw, Mapping):
        obj = dict(raw)
    elif isinstance(raw, (bytes, str)):
        obj = canonical_loads(raw)
    else:
        _invalid_argument("reuse_origins", "invalid_type", "reuse origin must be a report")
    if not isinstance(obj, dict):
        _invalid_argument("reuse_origins", "invalid_type", "reuse origin must be an object")
    return _parse_report_mapping(obj)


def _normalize_origins(
    reuse_origins: Mapping[str, Any] | None,
) -> dict[str, _ParsedReport] | None:
    if reuse_origins is None:
        return None
    origins: dict[str, _ParsedReport] = {}
    for report_id, raw in reuse_origins.items():
        parsed = _normalize_origin(raw)
        if parsed.report_id != report_id:
            _invalid_argument(
                "reuse_origins", "reuse_origin_report_id_mismatch", "reuse origin report_id does not match its key"
            )
        origins[report_id] = parsed
    return origins


def _self_hash_ok(parsed: _ParsedReport) -> bool:
    body = {key: value for key, value in parsed.obj.items() if key != "report_sha256"}
    return canonical_object_hash(body) == parsed.report_sha256


def _summary_matches_stored(parsed: _ParsedReport) -> bool:
    derived = derive_summary(parsed.evidence, parsed.target.kind)
    return derived == parsed.summary


def _downgrade(evidence: Evidence, *, reason: str) -> Evidence:
    """把 evidence 降级为 stale（保留原 note，追加降级原因）。"""
    suffix = f" [final-gate downgrade:stale:{reason}]"
    note = evidence.note
    if suffix not in note:
        note = f"{note}{suffix}" if note else suffix.strip()
    return dataclasses.replace(evidence, status=EvidenceStatus.STALE, note=note)


def _artifact_issue(evidence: Evidence, manifest: dict[str, str] | None) -> str | None:
    """对 passed evidence 的 artifact 与当前 manifest 逐项核对；无 manifest 不核对。"""
    if manifest is None:
        return None
    if not evidence.artifacts:
        return None
    for artifact in evidence.artifacts:
        if artifact.path not in manifest:
            return "artifact_missing"
        if manifest[artifact.path] != artifact.sha256:
            return "artifact_hash_mismatch"
    return None


def _reuse_issues(
    origin: _ParsedReport | None,
    *,
    current_binding: Binding,
    reused_ref: ReuseRef,
    manifest: dict[str, str] | None,
    expected_dimension: Dimension | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """同绑定 passed evidence 复用校验。origin 为 None 表示引用的报告不存在。"""
    if origin is None:
        return False, ("reuse_origin_not_found",)
    if not _self_hash_ok(origin) or not _summary_matches_stored(origin):
        return False, ("reuse_origin_invalid",)
    drift = origin.target.binding.diff(current_binding)
    if drift:
        return False, (f"reuse_binding_drift:{','.join(drift)}",)
    origin_evidence = next(
        (item for item in origin.evidence if item.evidence_id == reused_ref.evidence_id), None
    )
    if origin_evidence is None:
        return False, ("reuse_origin_evidence_not_found",)
    if origin_evidence.status is not EvidenceStatus.PASSED:
        return False, ("reuse_origin_not_passed",)
    if expected_dimension is not None and origin_evidence.dimension != expected_dimension:
        return False, ("reuse_dimension_mismatch",)
    if manifest is not None:
        for artifact in origin_evidence.artifacts:
            if artifact.path not in manifest:
                return False, ("reuse_artifact_missing",)
            if manifest[artifact.path] != artifact.sha256:
                return False, ("reuse_artifact_hash_mismatch",)
    return True, ()


def _binding_argument(value: Any) -> Binding:
    if isinstance(value, Binding):
        return value
    if isinstance(value, Mapping):
        return Binding.from_mapping(value)
    _invalid_argument("binding", "invalid_type", "binding must be a Binding or mapping")
    raise AssertionError("unreachable")


def _exception_issue(exc: CommerceOpsError) -> str:
    """把校验异常折叠为稳定 ``reason:field`` token（不携带输入值）。"""
    details = exc.details
    if isinstance(details, Mapping):
        reason = details.get("reason", "invalid")
        field = details.get("field", "report")
        if isinstance(reason, str) and isinstance(field, str):
            return f"{reason}:{field}"
    return "invalid"


# --------------------------------------------------------------------------- #
# 派生统计与结论（纯函数）
# --------------------------------------------------------------------------- #

_NON_PASSED = frozenset(
    {EvidenceStatus.FAILED, EvidenceStatus.UNKNOWN, EvidenceStatus.MISSING, EvidenceStatus.STALE}
)


def derive_summary(evidence: Sequence[Evidence], kind: ReportKind) -> Summary:
    """由 evidence 有效状态与报告类别确定性派生 summary（阻断原因排序稳定）。"""
    counts = {"passed": 0, "failed": 0, "unknown": 0, "missing": 0, "stale": 0}
    covered: set[str] = set()
    reasons: list[str] = []
    for item in evidence:
        counts[item.status.value] += 1
        covered.add(item.dimension.value)
        if item.status in _NON_PASSED:
            reasons.append(f"blocked_evidence:evidence_id={item.evidence_id};status={item.status.value}")
    if not evidence:
        reasons.append("no_evidence")
    if kind is ReportKind.MIGRATION_REPLICA:
        for dimension in DIMENSION_ORDER:
            if dimension not in covered:
                reasons.append(f"missing_dimension:{dimension}")
    reasons.sort()
    return Summary(
        passed=counts["passed"],
        failed=counts["failed"],
        unknown=counts["unknown"],
        missing=counts["missing"],
        stale=counts["stale"],
        total=len(evidence),
        blocked=bool(reasons),
        blocking_reasons=tuple(reasons),
    )


def conclusion_for(kind: ReportKind, blocked: bool) -> str:
    """类别相关的结论 token。synthetic 报告**永远**不会产生最终/Barrier 结论。"""
    if kind is ReportKind.SYNTHETIC_GATE_ROOT:
        return CONCLUSION_PRE_GATE_BLOCKED if blocked else CONCLUSION_PRE_GATE_PASSED
    return CONCLUSION_FINAL_BLOCKED if blocked else CONCLUSION_FINAL_PASS_CANDIDATE


def final_pass_candidate(kind: ReportKind, evidence: Sequence[Evidence]) -> bool:
    """migration_replica 最终通过候选：13 维齐全且 failed/unknown/missing/stale 全零。

    synthetic_gate_root 恒为 False（绝不声称 Stage 7 Barrier / 最终通过）。
    """
    if kind is not ReportKind.MIGRATION_REPLICA:
        return False
    covered: set[str] = set()
    for item in evidence:
        if item.status in _NON_PASSED:
            return False
        covered.add(item.dimension.value)
    return len(evidence) > 0 and all(dimension in covered for dimension in DIMENSION_ORDER)


def _report_mapping(
    *,
    schema_version: int,
    gate: str,
    report_id: str,
    generated_at: str,
    generated_by: GeneratedBy,
    target: ReportTarget,
    evidence: Sequence[Evidence],
    summary: Summary,
    report_sha256: str,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "gate": gate,
        "report_id": report_id,
        "generated_at": generated_at,
        "generated_by": generated_by.to_mapping(),
        "target": target.to_mapping(),
        "evidence": [item.to_mapping() for item in evidence],
        "summary": summary.to_mapping(),
        "report_sha256": report_sha256,
    }


# --------------------------------------------------------------------------- #
# 组装
# --------------------------------------------------------------------------- #


def assemble_report(
    *,
    report_id: str,
    kind: ReportKind | str,
    binding: Binding | Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any] | Evidence],
    generated_by: GeneratedBy | Mapping[str, Any],
    generated_at: _dt.datetime | str | None = None,
    reuse_origins: Mapping[str, Any] | None = None,
    artifact_manifest: Mapping[str, str] | None = None,
    now: _dt.datetime | None = None,
) -> FinalGateReport:
    """从调用方提供的组件组装一份 final-gate 报告。

    - 逐项严格校验（未知字段/重复 evidence/坏 hash 等直接抛
      ``ValidationFailedError``/``ConflictError``）；绑定漂移、artifact 不符、
      复用失败按冻结规则把对应 evidence 降级为 ``stale``。
    - ``reuse_origins``：{原报告 report_id: 原报告 mapping/bytes/FinalGateReport}。
      evidence 带 ``reused_from`` 且声明 passed 时必须能解析到同绑定 origin 并通过
      校验；origin 缺失/无效/漂移/原证据非 passed → 该项降级 ``stale``（fail-closed）。
    - ``artifact_manifest``：{报告内相对路径: sha256}，给定时对 passed evidence
      的 artifact 做当前哈希核对。
    - ``generated_at`` 缺省用 ``now`` 或当前 UTC 时钟；确定性调用方应显式传入。
    - 本函数不做任何文件/env/运行态访问。
    """
    kind_value = kind.value if isinstance(kind, ReportKind) else kind
    if kind_value not in REPORT_KIND_ORDER:
        _validation("kind", "invalid_value", "kind is not a frozen report kind")
    resolved_kind = ReportKind(kind_value)
    resolved_binding = _binding_argument(binding)
    if isinstance(generated_by, GeneratedBy):
        resolved_by = generated_by
    elif isinstance(generated_by, Mapping):
        resolved_by = GeneratedBy.from_mapping(generated_by)
    else:
        _validation("generated_by", "invalid_type", "generated_by must be GeneratedBy or a mapping")
    manifest = _normalize_manifest(artifact_manifest)
    origins = _normalize_origins(reuse_origins)
    timestamp = _parse_time(
        generated_at if generated_at is not None else (now if now is not None else utc_now()),
        field="generated_at",
    )

    effective: list[Evidence] = []
    overrides: list[StatusOverride] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(evidence):
        item = raw if isinstance(raw, Evidence) else Evidence.from_mapping(raw, field=f"evidence[{index}]")
        if item.evidence_id in seen_ids:
            raise ConflictError(
                "duplicate evidence_id in evidence input",
                details={"field": f"evidence[{index}].evidence_id", "reason": "duplicate_evidence"},
            )
        seen_ids.add(item.evidence_id)
        if item.reused_from is not None and item.status is not EvidenceStatus.PASSED:
            _validation(
                f"evidence[{index}].reused_from",
                "reused_evidence_must_be_passed",
                "evidence carrying reused_from must be declared passed",
            )
        # 规则 A：显式 bound 与报告绑定逐字段一致；不一致 → stale。
        if item.status is EvidenceStatus.PASSED and item.bound is not None and item.bound != resolved_binding:
            drift = item.bound.diff(resolved_binding)
            overrides.append(
                StatusOverride(evidence_id=item.evidence_id, declared="passed", effective="stale", reasons=("binding_drift",))
            )
            item = _downgrade(item, reason=f"binding_drift:{','.join(drift)}")
        # 复用：同绑定 passed origin 才可复用；origin 缺失/无效/漂移 → stale。
        if item.status is EvidenceStatus.PASSED and item.reused_from is not None:
            origin = origins.get(item.reused_from.report_id) if origins is not None else None
            reusable, reasons = _reuse_issues(
                origin,
                current_binding=resolved_binding,
                reused_ref=item.reused_from,
                manifest=manifest,
                expected_dimension=item.dimension,
            )
            if not reusable:
                overrides.append(
                    StatusOverride(evidence_id=item.evidence_id, declared="passed", effective="stale", reasons=reasons)
                )
                item = _downgrade(item, reason=";".join(reasons))
        # artifact 当前哈希核对（passed 才核对）。
        if item.status is EvidenceStatus.PASSED:
            issue = _artifact_issue(item, manifest)
            if issue is not None:
                overrides.append(
                    StatusOverride(evidence_id=item.evidence_id, declared="passed", effective="stale", reasons=(issue,))
                )
                item = _downgrade(item, reason=issue)
        effective.append(item)

    summary = derive_summary(effective, resolved_kind)
    target = ReportTarget(kind=resolved_kind, binding=resolved_binding, runtime_mode=RUNTIME_MODE_MAINTENANCE_READ_ONLY)
    normalized_id = normalize_loose_token(report_id, field="report_id")
    body = {
        "schema_version": SCHEMA_VERSION,
        "gate": GATE,
        "report_id": normalized_id,
        "generated_at": timestamp,
        "generated_by": resolved_by.to_mapping(),
        "target": target.to_mapping(),
        "evidence": [item.to_mapping() for item in effective],
        "summary": summary.to_mapping(),
    }
    report_sha = canonical_object_hash(body)
    obj = dict(body)
    obj["report_sha256"] = report_sha
    canonical = canonical_dumps(obj)
    return FinalGateReport(
        schema_version=SCHEMA_VERSION,
        gate=GATE,
        report_id=normalized_id,
        generated_at=timestamp,
        generated_by=resolved_by,
        target=target,
        evidence=tuple(effective),
        summary=summary,
        report_sha256=report_sha,
        canonical_json=canonical,
        overrides=tuple(overrides),
    )


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #


def _invalid(reason: str) -> Verification:
    return Verification(
        valid=False,
        reasons_invalid=(reason,),
        canonical_bytes_ok=False,
        self_hash_ok=False,
        summary_matches_stored=False,
        kind=None,
        blocked=None,
        blocking_reasons=(),
        conclusion=None,
        is_final_pass_candidate=False,
        status_overrides=(),
        binding_checked=False,
        binding_drift=(),
        artifact_checked=False,
        artifact_issues=(),
        effective_summary=None,
    )


def verify_report(
    data: bytes | str | Mapping[str, Any],
    *,
    current_binding: Binding | Mapping[str, Any] | None = None,
    artifact_manifest: Mapping[str, str] | None = None,
    reuse_origins: Mapping[str, Any] | None = None,
) -> Verification:
    """校验一份存储的报告（canonical JSON 字节/文本或映射）。

    - 内容性问题（坏 JSON、重复键、未知字段、坏哈希形状、自哈希不符、
      summary 与 evidence 不符、非 canonical 存储等）不抛异常，返回
      ``valid == False`` 与稳定 ``reasons_invalid``（fail-closed）；
      仅参数类型错误抛 ``TypeError``。
    - ``current_binding`` 给定时输出 ``binding_drift``（当前环境 vs 报告绑定）。
    - ``artifact_manifest`` 给定时把 artifact 失效的 passed evidence 降级 stale。
    - ``reuse_origins`` 给定时复核 reused_from 项的原报告绑定/通过/artifact。
    - 语义判定（blocked/conclusion/is_final_pass_candidate）基于含降级的
      有效视图；不修改输入、不读写任何文件。
    """
    manifest = _normalize_manifest(artifact_manifest)
    if isinstance(data, Mapping):
        obj = dict(data)
        canonical_bytes_ok = True
    elif isinstance(data, (bytes, str)):
        try:
            parsed_raw = canonical_loads(data)
        except CanonicalJsonError as exc:
            return _invalid(exc.reason)
        expected_bytes = data if isinstance(data, bytes) else data.encode("utf-8")
        canonical_bytes_ok = canonical_dumps(parsed_raw) == expected_bytes
        if not isinstance(parsed_raw, dict):
            return _invalid("not_object")
        obj = parsed_raw
    else:
        raise TypeError("verify_report expects bytes, str or Mapping")

    try:
        parsed = _parse_report_mapping(obj)
    except CommerceOpsError as exc:
        return _invalid(_exception_issue(exc))

    self_hash_ok = _self_hash_ok(parsed)
    summary_matches_stored = _summary_matches_stored(parsed)

    # ---- 有效视图：规则 A + 复用复核 + artifact 核对降级 ----
    overrides: list[StatusOverride] = []
    effective: list[Evidence] = []
    artifact_issues: list[str] = []
    normalized_origins: dict[str, _ParsedReport] | None = None
    if reuse_origins is not None:
        try:
            normalized_origins = _normalize_origins(reuse_origins)
        except CommerceOpsError as exc:
            return _invalid(_exception_issue(exc))
    for item in parsed.evidence:
        current = item
        if current.status is EvidenceStatus.PASSED and current.bound is not None and current.bound != parsed.target.binding:
            drift = current.bound.diff(parsed.target.binding)
            overrides.append(
                StatusOverride(evidence_id=current.evidence_id, declared="passed", effective="stale", reasons=("binding_drift",))
            )
            current = _downgrade(current, reason=f"binding_drift:{','.join(drift)}")
        if current.status is EvidenceStatus.PASSED and current.reused_from is not None:
            origin = None
            if normalized_origins is not None:
                origin = normalized_origins.get(current.reused_from.report_id)
            if origin is None:
                overrides.append(
                    StatusOverride(evidence_id=current.evidence_id, declared="passed", effective="stale", reasons=("reuse_origin_not_found",))
                )
                current = _downgrade(current, reason="reuse_origin_not_found")
            else:
                reusable, reasons = _reuse_issues(
                    origin,
                    current_binding=parsed.target.binding,
                    reused_ref=current.reused_from,
                    manifest=manifest,
                    expected_dimension=current.dimension,
                )
                if not reusable:
                    overrides.append(
                        StatusOverride(evidence_id=current.evidence_id, declared="passed", effective="stale", reasons=reasons)
                    )
                    current = _downgrade(current, reason=";".join(reasons))
        if current.status is EvidenceStatus.PASSED:
            issue = _artifact_issue(current, manifest)
            if issue is not None:
                overrides.append(
                    StatusOverride(evidence_id=current.evidence_id, declared="passed", effective="stale", reasons=(issue,))
                )
                current = _downgrade(current, reason=issue)
                artifact_issues.append(f"{issue}:{current.evidence_id}")
        effective.append(current)

    binding_checked = current_binding is not None
    binding_drift: tuple[str, ...] = ()
    if binding_checked:
        try:
            current = _binding_argument(current_binding)
        except CommerceOpsError:
            return _invalid("invalid_binding")
        binding_drift = parsed.target.binding.diff(current)

    effective_summary = derive_summary(effective, parsed.target.kind)
    blocked = effective_summary.blocked
    conclusion = conclusion_for(parsed.target.kind, blocked)
    candidate = final_pass_candidate(parsed.target.kind, effective)

    reasons_invalid: list[str] = []
    if not canonical_bytes_ok:
        reasons_invalid.append("non_canonical_bytes")
    if not self_hash_ok:
        reasons_invalid.append("self_hash_mismatch")
    if not summary_matches_stored:
        reasons_invalid.append("summary_mismatch")
    valid = not reasons_invalid
    return Verification(
        valid=valid,
        reasons_invalid=tuple(reasons_invalid),
        canonical_bytes_ok=canonical_bytes_ok,
        self_hash_ok=self_hash_ok,
        summary_matches_stored=summary_matches_stored,
        kind=parsed.target.kind,
        blocked=blocked,
        blocking_reasons=effective_summary.blocking_reasons,
        conclusion=conclusion,
        is_final_pass_candidate=candidate,
        status_overrides=tuple(overrides),
        binding_checked=binding_checked,
        binding_drift=binding_drift,
        artifact_checked=manifest is not None,
        artifact_issues=tuple(sorted(artifact_issues)),
        effective_summary=effective_summary,
        evidence=parsed.evidence,
    )


# --------------------------------------------------------------------------- #
# 复用与授权判定（纯函数）
# --------------------------------------------------------------------------- #


def validate_reuse(
    origin: Mapping[str, Any] | bytes | str | FinalGateReport,
    *,
    current_binding: Binding | Mapping[str, Any],
    evidence_id: str,
    artifact_manifest: Mapping[str, str] | None = None,
) -> ReuseVerdict:
    """独立校验“把 origin 报告中某条 passed evidence 复用到当前绑定”。

    必要条件：origin 报告结构/自哈希/summary 有效；origin 绑定与当前绑定逐字段
    一致（commit/package/python/lock/config/input/data-root/schema/migration 任何
    一项漂移即不可复用）；原 evidence 存在且 passed；原 artifact 与当前 manifest
    逐项一致。本函数无副作用。
    """
    evidence_id = normalize_evidence_id(evidence_id, field="evidence_id")
    binding = _binding_argument(current_binding)
    manifest = _normalize_manifest(artifact_manifest)
    try:
        parsed_origin = _normalize_origin(origin)
    except CommerceOpsError as exc:
        return ReuseVerdict(False, (f"reuse_origin_invalid:{_exception_issue(exc)}",))
    if not _self_hash_ok(parsed_origin) or not _summary_matches_stored(parsed_origin):
        return ReuseVerdict(False, ("reuse_origin_invalid",))
    drift = parsed_origin.target.binding.diff(binding)
    if drift:
        return ReuseVerdict(False, (f"reuse_binding_drift:{','.join(drift)}",))
    reusable, reasons = _reuse_issues(
        parsed_origin,
        current_binding=binding,
        reused_ref=ReuseRef(report_id=parsed_origin.report_id, evidence_id=evidence_id),
        manifest=manifest,
    )
    return ReuseVerdict(reusable, reasons)


def check_writable_authorization(
    data: bytes | str | Mapping[str, Any],
    *,
    current_binding: Binding | Mapping[str, Any] | None = None,
    artifact_manifest: Mapping[str, str] | None = None,
    reuse_origins: Mapping[str, Any] | None = None,
) -> AuthorizationVerdict:
    """enable-writes/重启授权复验的纯判定（§4.5/§5；无任何副作用）。

    仅在以下条件全部成立时 ``holds == True``：报告本身有效且自哈希一致、
    summary 与 evidence 一致；类别为 ``migration_replica`` 最终报告
    （synthetic pre-gate 不满足）；绑定与当前绑定逐字段一致（无漂移）；
    有效视图 13 维齐全且 failed/unknown/missing/stale 全零
    （``is_final_pass_candidate``）。任一不满足给出稳定 reason。

    完整性前置（fail-closed，不跳过）：

    - 任一 evidence 声明 ``artifacts`` 或 ``reused_from`` 时，必须提供
      ``artifact_manifest``（当前文件的权威哈希），缺失 → ``holds == False``
      且给出 ``artifact_manifest_required``；manifest 不完整/不匹配的条目由
      ``verify_report`` 降级为 ``stale`` → 阻断。
    - ``reused_from`` evidence 必须提供 ``reuse_origins``（原报告数据）并
      通过同绑定/原报告有效/原 artifact 有效校验；origin 缺失、非法、漂移
      或原 evidence 非 passed → fail-closed（复用项降级 stale 或校验失败）。

    本函数不改变运行模式、不调用 enable-writes。
    """
    verification = verify_report(
        data,
        current_binding=current_binding,
        artifact_manifest=artifact_manifest,
        reuse_origins=reuse_origins,
    )
    reasons: list[str] = []
    if not verification.valid:
        reasons.extend(f"report_invalid:{reason}" for reason in verification.reasons_invalid)
    if verification.kind is not ReportKind.MIGRATION_REPLICA:
        reasons.append("requires_migration_replica_final_report")
    if not verification.binding_checked:
        reasons.append("current_binding_required")
    if verification.binding_drift:
        reasons.append(f"binding_drift:{','.join(verification.binding_drift)}")
    # 完整性前置：任何声明 artifacts / 复用出处的 evidence 都需要当前 manifest
    # 证明其 artifact 未被修改/删除；缺失时明确拒绝，不允许跳过完整性检查。
    requires_manifest = any(
        bool(item.artifacts) or item.reused_from is not None for item in verification.evidence
    )
    if requires_manifest and artifact_manifest is None:
        reasons.append("artifact_manifest_required")
    if verification.blocked:
        reasons.append("report_blocked")
    if not verification.is_final_pass_candidate:
        reasons.append("not_final_pass_candidate")
    holds = not reasons
    return AuthorizationVerdict(holds=holds, reasons=tuple(sorted(set(reasons))))
