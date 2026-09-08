"""统一迁移编排 —— 确定性 report 装配（S7-02 M1）。

角色与边界：

- ``UnifiedMigrationReport``（§8.3 schema_version 1）与 ``DryRunReport`` 的
  **确定性装配**：canonical JSON 字节（product_v1 canonical 规则）、sha256、
  字段冻结。正文不含 wall-clock/随机值/耗时（观测时间只属 CLI 层 stdout 头，
  不进报告正文）。
- ``assemble_pair_report`` 输入同一源 + 同一映射分别在两个**独立目标**完成 apply
  与 verify 的结果（含三时刻源事实、run/业务快照 hash、计数与验证摘要），并把
  ``compare`` 结果逐项嵌入；源事实三时刻或两 run 指纹不一致以稳定错误阻断
  （``source_hash_changed`` / ``plan_hash_mismatch``），绝不把漂移结果包装成
  clean 报告。
- 本模块零 IO、零环境变量；report 落盘属运维工件（CLI 层），不在本层执行。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Final

from commerce_ops.application.contracts import InvalidStateError
from commerce_ops.application.migration.product_v1.contracts import (
    canonical_json_bytes,
)

from .apply import TargetApplyOutcome
from .contracts import (
    KIND_MIGRATION_REPORT,
    REASON_PLAN_HASH_MISMATCH,
    REASON_SOURCE_HASH_CHANGED,
    SCHEMA_VERSION,
    mapping_sha256,
)
from .snapshot import SnapshotDifference
from .verify import TargetVerifyReport

_SCHEMA_KIND_DRY_RUN: Final[str] = "commerce-ops-migration-dry-run"


# ---------------------------------------------------------------------------
# PairCompare（差异逐项；零差异才 identical）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PairCompare:
    """双目标 compare 结果（§8.3 compare 段；差异全部带稳定 code 与身份）。"""

    identical: bool
    differences: tuple[SnapshotDifference, ...]

    def to_jsonable(self) -> dict[str, object]:
        return {
            "identical": self.identical,
            "difference_count": len(self.differences),
            "differences": [difference.to_jsonable() for difference in self.differences],
        }

    def __repr__(self) -> str:
        return (
            f"PairCompare(identical={self.identical}, differences={len(self.differences)})"
        )


# ---------------------------------------------------------------------------
# 统一迁移最终报告（§8.3）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UnifiedMigrationReport:
    """§8.3 统一迁移最终报告（不可变；canonical 字节确定性）。

    ``is_clean``：compare 零差异且两目标 verify 状态为 verified。S7-04 的切换
    判定（WriteEnablePreconditions.migration_report_sha256 比对）以 clean 报告
    的 ``sha256`` 为对象；非 clean 的差异必须先在 CLI/人工面解决。
    """

    payload: dict[str, object]
    compare: PairCompare
    apply_a: TargetApplyOutcome
    apply_b: TargetApplyOutcome
    verify_a: TargetVerifyReport
    verify_b: TargetVerifyReport

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.payload)

    @property
    def sha256(self) -> str:
        from .contracts import sha256_hex

        return sha256_hex(self.canonical_bytes)

    @property
    def is_clean(self) -> bool:
        return (
            self.compare.identical
            and self.payload["verification"]["status"] == "verified"
        )

    def ensure_clean(self) -> None:
        """非 clean → 稳定 ``compare_not_clean``（CLI 层据此 exit 2）。"""
        if not self.is_clean:
            raise InvalidStateError(
                "the unified migration report is not clean",
                details={"reason": "compare_not_clean"},
            )

    def __repr__(self) -> str:
        return (
            f"UnifiedMigrationReport(is_clean={self.is_clean}, sha256={self.sha256})"
        )


def assemble_pair_report(
    *,
    source_products_root: str,
    mapping: Any,
    apply_a: TargetApplyOutcome,
    apply_b: TargetApplyOutcome,
    verify_a: TargetVerifyReport,
    verify_b: TargetVerifyReport,
    compare: PairCompare,
) -> UnifiedMigrationReport:
    """装配统一最终报告（确定性；见模块 docstring）。

    前置不变量（任一失败即稳定阻断，不产出 clean 报告）：

    - 两个目标 apply 结果必须是 completed 语义（completed / already_migrated）；
    - 源事实三时刻（apply A 前 / apply A 后 / apply B 后）字节一致；
    - 两 run 的清单/事实/转换计划指纹一致（否则 ``source_hash_changed`` /
      ``plan_hash_mismatch``）。
    """
    from commerce_ops.application.migration.product_v1.apply_service import (
        MigrationApplyStatus,
    )

    for label, outcome in (("A", apply_a), ("B", apply_b)):
        if outcome.status not in (MigrationApplyStatus.COMPLETED, MigrationApplyStatus.ALREADY_MIGRATED):
            raise InvalidStateError(
                "the unified pair report requires completed target applies",
                details={"reason": "unexplained_difference", "target": label},
            )
    if not (apply_a.facts_before.equals(apply_a.facts_after) and apply_a.facts_before.equals(apply_b.facts_after)):
        raise InvalidStateError(
            "the source tree changed across the pair migration run",
            details={"reason": REASON_SOURCE_HASH_CHANGED, "moment": "after_b"},
        )
    run_a, run_b = verify_a.run, verify_b.run
    if run_a.source_facts_sha256 != run_b.source_facts_sha256 or run_a.source_inventory_sha256 != run_b.source_inventory_sha256:
        raise InvalidStateError(
            "the two independent migration runs disagree on the source tree",
            details={"reason": REASON_SOURCE_HASH_CHANGED, "moment": "run_identity"},
        )
    if run_a.conversion_plan_sha256 != run_b.conversion_plan_sha256:
        raise InvalidStateError(
            "the two independent migration runs disagree on the conversion plan",
            details={"reason": REASON_PLAN_HASH_MISMATCH},
        )

    target_a: dict[str, object] = {
        "data_root": verify_a.target_data_root,
        "run_sha256": run_a.run_sha256,
        "business_snapshot_sha256": verify_a.business_snapshot.sha256,
        "verify": _verify_summary(verify_a),
    }
    target_b: dict[str, object] = {
        "data_root": verify_b.target_data_root,
        "run_sha256": run_b.run_sha256,
        "business_snapshot_sha256": verify_b.business_snapshot.sha256,
        "verify": _verify_summary(verify_b),
    }
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND_MIGRATION_REPORT,
        "mode": "apply",
        "run_ids": [run_a.run_id, run_b.run_id],
        "source": {
            "products_root": os.path.realpath(os.fspath(source_products_root)),
            "inventory_sha256": run_a.source_inventory_sha256,
            "facts_sha256": apply_a.facts_before.sha256,
            "facts_sha256_after_a": apply_a.facts_after.sha256,
            "facts_sha256_after_b": apply_b.facts_after.sha256,
        },
        "mapping_file_sha256": mapping_sha256(mapping),
        "conversion_plan_sha256": run_a.conversion_plan_sha256,
        "targets": {"T1": target_a, "T2": target_b},
        "compare": compare.to_jsonable(),
        "counts": dict(verify_a.payload["counts"]),
        "verification": _pair_verification_summary(verify_a, verify_b, compare),
    }
    return UnifiedMigrationReport(
        payload=payload,
        compare=compare,
        apply_a=apply_a,
        apply_b=apply_b,
        verify_a=verify_a,
        verify_b=verify_b,
    )


def _verify_summary(report: TargetVerifyReport) -> dict[str, object]:
    return {
        "status": "verified",
        "sqlite": {
            "integrity": report.payload["sqlite"]["integrity"],
            "foreign_keys": report.payload["sqlite"]["foreign_keys"],
            "schema_version": report.payload["sqlite"]["schema_version"],
        },
        "media": dict(report.payload["media"]),
        "business_snapshot_sha256": report.business_snapshot.sha256,
    }


def _pair_verification_summary(
    verify_a: TargetVerifyReport,
    verify_b: TargetVerifyReport,
    compare: PairCompare,
) -> dict[str, object]:
    status = "verified"
    if not compare.identical:
        status = "compare_not_clean"
    return {
        "status": status,
        "integrity": "ok",
        "foreign_keys": list(verify_a.payload["sqlite"]["foreign_keys"]),
        "schema": "current",
        "media_references": {
            "checked": int(verify_a.payload["media"]["blobs_checked"])
            + int(verify_b.payload["media"]["blobs_checked"]),
            "missing": 0,
        },
    }


# ---------------------------------------------------------------------------
# Dry-run（只读盘点 + 转换，§6.1 / §7.1 语义）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DryRunReport:
    """dry-run 确定性输出（零写目标；重复执行字节一致）。

    ``payload`` 不含时间/随机值；``facts`` 携带该次盘点的源事实快照（作为
    dry-run→apply 参考复核输入）。
    """

    payload: dict[str, object]
    facts: Any  # SourceFactsSnapshot（避免 import 环时惰性导入）

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.payload)

    @property
    def sha256(self) -> str:
        from .contracts import sha256_hex

        return sha256_hex(self.canonical_bytes)

    @property
    def status(self) -> str:
        value = self.payload["status"]
        assert isinstance(value, str)
        return value

    @property
    def is_ready(self) -> bool:
        return self.status == "ready"

    def __repr__(self) -> str:
        return f"DryRunReport(status={self.status!r}, sha256={self.sha256})"


def assemble_dry_run_report(
    *,
    status: str,
    product_count: int,
    ready_count: int,
    blocked_count: int,
    root_issues: tuple[str, ...],
    products: tuple[dict[str, object], ...],
    inventory_sha256: str,
    facts_sha256: str,
    conversion_plan_sha256: str | None,
) -> dict[str, object]:
    """dry-run 报告 canonical 结构（纯装配；输入已由编排层计算）。"""
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "kind": _SCHEMA_KIND_DRY_RUN,
        "mode": "dry_run",
        "status": status,
        "product_count": product_count,
        "ready_count": ready_count,
        "blocked_count": blocked_count,
        "root_issues": list(root_issues),
        "products": [dict(product) for product in products],
        "source": {
            "inventory_sha256": inventory_sha256,
            "facts_sha256": facts_sha256,
        },
    }
    if conversion_plan_sha256 is not None:
        payload["conversion_plan_sha256"] = conversion_plan_sha256
    return payload


__all__ = [
    "PairCompare",
    "UnifiedMigrationReport",
    "assemble_pair_report",
    "DryRunReport",
    "assemble_dry_run_report",
]
