"""S7-03 final-gate 机器报告纯领域包（schema v1 冻结）。

职责（S7-03 合同 §4/§5）：报告生成器与校验器内核 —— 只组装和验证调用方显式
提供的证据，产出 canonical JSON 报告（含 ``report_sha256`` 自哈希）与确定性的
阻断/复用/授权判定。

- ``contracts``：schema v1 冻结常量（13 维、五种 evidence 状态、字段集）与不可变
  DTO（Binding / Evidence / Summary 等，构造即校验）。
- ``canonical``：canonical JSON 编解码与 SHA-256 原语（键排序、无重复键、
  拒绝非有限数值、UTF-8）。
- ``report``：``assemble_report``（组装 + 派生 summary + 自哈希）、
  ``verify_report``（存储报告校验，fail-closed）、``validate_reuse``（同绑定
  passed evidence 复用校验）、``check_writable_authorization``（enable-writes/
  重启授权复验纯判定）。

类别语义（硬编码冻结，调用方不可覆盖）：

- ``synthetic_gate_root`` 只能生成 S7-03 pre-gate 结论（``pre_gate_passed`` /
  ``pre_gate_blocked``），**绝不**声称 Stage 7 Barrier/最终通过。
- ``migration_replica`` 只有 13 维齐全且 failed/unknown/missing/stale 全零才可
  形成 ``final_pass_candidate``。

依赖与副作用纪律：只用 Python 标准库与已冻结 ``application.contracts``；
**不**导入 infrastructure/system/web/cli；**不**运行 shell、执行测试、读取 env/
正式数据、访问文件或数据根；**不**改变 system runtime mode；**不**调用
enable-writes。
"""

from __future__ import annotations

from .canonical import CanonicalJsonError, canonical_dumps, canonical_loads, sha256_hex
from .contracts import (
    ARTIFACT_KIND_ORDER,
    BINDING_FIELDS,
    CONCLUSION_FINAL_BLOCKED,
    CONCLUSION_FINAL_PASS_CANDIDATE,
    CONCLUSION_PRE_GATE_BLOCKED,
    CONCLUSION_PRE_GATE_PASSED,
    DATA_ROOT_FIELDS,
    DIMENSION_ORDER,
    EVIDENCE_FIELDS,
    EVIDENCE_STATUS_ORDER,
    GATE,
    GENERATED_BY_FIELDS,
    GENERATED_BY_SOURCE_ORDER,
    REPORT_FIELDS,
    REPORT_KIND_ORDER,
    RUNTIME_MODE_MAINTENANCE_READ_ONLY,
    SCHEMA_VERSION,
    SUMMARY_FIELDS,
    TARGET_FIELDS,
    TEST_TYPE_ORDER,
    ArtifactKind,
    ArtifactRef,
    Binding,
    DataRootBinding,
    Dimension,
    Evidence,
    EvidenceStatus,
    GeneratedBy,
    GeneratedBySource,
    ReportKind,
    ReportTarget,
    ReuseRef,
    Summary,
    TestType,
    normalize_sha256,
)
from .report import (
    AuthorizationVerdict,
    FinalGateReport,
    ReuseVerdict,
    StatusOverride,
    Verification,
    assemble_report,
    check_writable_authorization,
    conclusion_for,
    derive_summary,
    final_pass_candidate,
    validate_reuse,
    verify_report,
)

__all__ = [
    # 常量
    "SCHEMA_VERSION",
    "GATE",
    "RUNTIME_MODE_MAINTENANCE_READ_ONLY",
    "DIMENSION_ORDER",
    "REPORT_KIND_ORDER",
    "EVIDENCE_STATUS_ORDER",
    "TEST_TYPE_ORDER",
    "ARTIFACT_KIND_ORDER",
    "GENERATED_BY_SOURCE_ORDER",
    "CONCLUSION_PRE_GATE_PASSED",
    "CONCLUSION_PRE_GATE_BLOCKED",
    "CONCLUSION_FINAL_PASS_CANDIDATE",
    "CONCLUSION_FINAL_BLOCKED",
    # 字段集（冻结；供调用方/脚本引用）
    "REPORT_FIELDS",
    "GENERATED_BY_FIELDS",
    "TARGET_FIELDS",
    "BINDING_FIELDS",
    "DATA_ROOT_FIELDS",
    "EVIDENCE_FIELDS",
    "SUMMARY_FIELDS",
    # 枚举
    "ReportKind",
    "Dimension",
    "EvidenceStatus",
    "TestType",
    "ArtifactKind",
    "GeneratedBySource",
    # DTO
    "DataRootBinding",
    "Binding",
    "GeneratedBy",
    "ReportTarget",
    "ArtifactRef",
    "ReuseRef",
    "Evidence",
    "Summary",
    # 结果载体
    "FinalGateReport",
    "Verification",
    "StatusOverride",
    "ReuseVerdict",
    "AuthorizationVerdict",
    # canonical JSON
    "canonical_dumps",
    "canonical_loads",
    "sha256_hex",
    "CanonicalJsonError",
    # 纯函数内核
    "assemble_report",
    "verify_report",
    "validate_reuse",
    "check_writable_authorization",
    "derive_summary",
    "conclusion_for",
    "final_pass_candidate",
    "normalize_sha256",
]
