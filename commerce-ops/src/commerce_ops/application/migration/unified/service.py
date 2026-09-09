"""统一迁移编排 —— 门面与全链路流程（S7-02 M1）。

角色与边界：

- ``UnifiedMigrationService`` 是 dry-run / 独立目标 apply / verify / compare /
  report 与 **§6.2 双目标独立跑**（两次确定性比对）的纯 Application 门面。
  所有目标写入都经显式注入的 ``ApplyTargetExecutor``（既有 product_v1 apply +
  真实 SQLite/Files/guard/锁 等由调用方组装）；本层不创建任何 Repository、不
  复制 product 转换 / Mutation / 全局锁 / 恢复规则，不读取环境变量、不触碰正式
  workspace / secrets。
- ``migrate_pair`` 完成 §6.2 的 S7-04 预演全链路：apply A（时刻 1/2）→ apply B
  （时刻 3）→ 对端 blob 归因的双目标 verify → 逐项 compare → 确定性统一报告。
- 失败语义：源漂移 → ``source_hash_changed``；转换计划跨 run 不一致 →
  ``plan_hash_mismatch``；compare 有差异 → 报告 ``is_clean=False``（clean 才可
  作为 S7-04 切换证据，``ensure_clean`` 供 CLI 以 ``compare_not_clean`` 阻断）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from commerce_ops.application.contracts import ExecutionContext, InvalidStateError
from commerce_ops.application.migration.product_v1 import (
    MigrationRunMode,
    ProductMigrationStatus,
)

from .apply import ApplyTargetExecutor, TargetApplyOutcome, apply_to_target
from .contracts import (
    MappingDocument,
    REASON_PLAN_HASH_MISMATCH,
    REASON_SOURCE_HASH_CHANGED,
    require_attribute_rules_in_tree,
    require_media_metadata_in_tree,
)
from .report import (
    DryRunReport,
    PairCompare,
    UnifiedMigrationReport,
    assemble_dry_run_report,
    assemble_pair_report,
)
from .snapshot import SnapshotDifference, compare_snapshots
from .source import (
    ProductV1SourceInventory,
    SourceFactsSnapshot,
    SourceInventoryPort,
    snapshot_from_report,
)
from .verify import TargetVerifyReport, verify_target


# ---------------------------------------------------------------------------
# compare（§6.2 逐项比较；零差异才 identical）
# ---------------------------------------------------------------------------


def _run_identity_differences(
    verify_a: TargetVerifyReport, verify_b: TargetVerifyReport
) -> list[SnapshotDifference]:
    run_a, run_b = verify_a.run, verify_b.run
    if run_a.source_inventory_sha256 != run_b.source_inventory_sha256:
        return [
            SnapshotDifference(
                code=REASON_SOURCE_HASH_CHANGED, table="run", key=(run_a.run_id,)
            )
        ]
    if run_a.conversion_plan_sha256 != run_b.conversion_plan_sha256:
        return [
            SnapshotDifference(
                code=REASON_PLAN_HASH_MISMATCH, table="run", key=(run_a.run_id,)
            )
        ]
    if (
        run_a.run_id != run_b.run_id
        or run_a.product_count != run_b.product_count
        or run_a.source_facts_sha256 != run_b.source_facts_sha256
    ):
        return [
            SnapshotDifference(
                code="run_identity_drift", table="run", key=(run_a.run_id, run_b.run_id)
            )
        ]
    return []


def _tree_differences(
    verify_a: TargetVerifyReport, verify_b: TargetVerifyReport
) -> list[SnapshotDifference]:
    differences: list[SnapshotDifference] = []
    digest_a = verify_a.authoritative_digest
    digest_b = verify_b.authoritative_digest
    for relpath in sorted(set(digest_a) | set(digest_b)):
        if relpath not in digest_a:
            differences.append(
                SnapshotDifference(code="file_extra", table="tree", key=(relpath,))
            )
        elif relpath not in digest_b:
            differences.append(
                SnapshotDifference(code="file_missing", table="tree", key=(relpath,))
            )
        elif digest_a[relpath] != digest_b[relpath]:
            differences.append(
                SnapshotDifference(code="file_drift", table="tree", key=(relpath,))
            )
    return differences


def compare_targets(
    verify_a: TargetVerifyReport, verify_b: TargetVerifyReport
) -> PairCompare:
    """双目标逐项比较：run 身份、规范化业务快照、权威文件树。零差异才 identical。"""
    differences: list[SnapshotDifference] = list(
        _run_identity_differences(verify_a, verify_b)
    )
    snapshot_compare = compare_snapshots(
        verify_a.business_snapshot, verify_b.business_snapshot
    )
    differences.extend(snapshot_compare.differences)
    differences.extend(_tree_differences(verify_a, verify_b))
    return PairCompare(identical=not differences, differences=tuple(differences))


# ---------------------------------------------------------------------------
# dry-run 编排（只读；§6.1）
# ---------------------------------------------------------------------------


def _product_status_rows(
    report: Any, mapping: MappingDocument
) -> tuple[list[dict[str, object]], int]:
    """逐商品 READY/BLOCKED 状态行（只读转换；blocked 只带 issue code 词表）。"""
    from commerce_ops.application.migration.product_v1.conversion import (
        ConversionRequest,
        ConversionStatus,
        convert_product,
    )

    rows: list[dict[str, object]] = []
    ready_count = 0
    for record in report.products:
        if record.status is ProductMigrationStatus.READY:
            assert record.snapshot is not None
            conversion = convert_product(
                ConversionRequest(
                    snapshot=record.snapshot,
                    **mapping.conversion_config_for_snapshot(record.snapshot),
                )
            )
            if conversion.status is ConversionStatus.READY:
                rows.append({"product_key": record.product_key, "status": "ready", "issues": []})
                ready_count += 1
            else:
                codes = tuple(issue.code for issue in conversion.issues)
                rows.append(
                    {"product_key": record.product_key, "status": "blocked", "issues": list(codes)}
                )
        else:
            codes = tuple(issue.code for issue in record.issues)
            rows.append(
                {"product_key": record.product_key, "status": "blocked", "issues": list(codes)}
            )
    rows.sort(
        key=lambda row: (
            0 if row["status"] == "ready" else 1,
            str(row["product_key"]),
        )
    )
    return rows, ready_count


def _conversion_plan_sha256_ready(
    report: Any, mapping: MappingDocument
) -> str | None:
    """全部 READY 时计算整树转换计划指纹（复用 product_v1 冻结指纹函数）。"""
    from commerce_ops.application.migration.product_v1.apply_service import (
        conversion_plan_sha256,
        product_conversion_sha256,
    )
    from commerce_ops.application.migration.product_v1.conversion import (
        ConversionRequest,
        ConversionStatus,
        convert_product,
    )
    from commerce_ops.application.contracts import RevisionSnapshot
    from runtime.v2_product_store import encode_product_revision

    rows: list[tuple[str, str]] = []
    for record in report.products:
        if record.status is not ProductMigrationStatus.READY:
            continue
        conversion = convert_product(
            ConversionRequest(
                snapshot=record.snapshot,
                **mapping.conversion_config_for_snapshot(record.snapshot),
            )
        )
        if conversion.status is not ConversionStatus.READY:
            return None
        assert conversion.product is not None
        assert conversion.media_plan is not None
        assert conversion.sku_request is not None
        content = encode_product_revision(conversion.product)
        revision = RevisionSnapshot(
            product_key=record.product_key,
            revision_id="placeholder",
            product_json=content.product_json,
            media_manifest_json=content.media_manifest_json,
        )
        rows.append(
            (
                record.product_key,
                product_conversion_sha256(
                    product_key=record.product_key,
                    revision=revision,
                    media_plan=conversion.media_plan,
                    sku_request=conversion.sku_request,
                ),
            )
        )
    if not rows:
        return None
    return conversion_plan_sha256(rows)


def run_dry_run(
    *,
    source_products_root: str,
    target_data_root: str,
    mapping: MappingDocument,
    source_inventory: SourceInventoryPort | None = None,
) -> DryRunReport:
    """只读 dry-run：盘点 + 全量转换 + 源复核 + 确定性报告（零写目标）。"""
    from commerce_ops.application.migration.product_v1.apply_service import (
        source_facts_sha256,
        source_inventory_sha256,
    )

    inventory_port = source_inventory if source_inventory is not None else ProductV1SourceInventory()
    report = inventory_port.run(
        source_products_root=source_products_root,
        target_data_root=target_data_root,
        mode=MigrationRunMode.DRY_RUN,
    )
    facts = snapshot_from_report(report)
    # 映射媒体元数据作用域（S7-04 修复）：整树 MappingDocument 的每个 media
    # metadata 声明都必须存在于整棵源树（READY 快照的 media_entries 并集）内；
    # 真正未知项在编排入口整体 fail-closed，绝不静默吞掉（逐商品子集只负责
    # 把每个 ConversionRequest 收敛到它自己 snapshot 的 SHA）。
    require_media_metadata_in_tree(
        mapping, (record.snapshot for record in report.products if record.snapshot is not None)
    )
    # 属性规则作用域（S7-04 修复）：整树 field_rules / supplementary_rules 的每个
    # legacy_key 都必须存在于整棵源树（READY 快照的 product.json attributes 键
    # 并集）内；映射声明源树不存在的规则在编排入口整体 fail-closed，绝不静默吞
    # 掉（逐商品子集只负责把每个 ConversionRequest 收敛到它自己 attributes 内
    # 实际存在的规则，避免另一商品规则造成 attribute_value_missing）。
    require_attribute_rules_in_tree(
        mapping, (record.snapshot for record in report.products if record.snapshot is not None)
    )
    # 转换阶段（内存、零写）→ 状态行。
    rows, ready_count = _product_status_rows(report, mapping)
    product_count = len(rows)
    blocked_count = product_count - ready_count
    root_codes = tuple(issue.code for issue in report.root_issues)
    # 全部转换后、出报告前对源根做只读重扫复核（dry-run 不把 stale 快照当 ready）。
    current = inventory_port.rescan(source_products_root)
    from .source import require_facts_equal

    require_facts_equal(facts, current, moment="dry_run")
    status = "blocked" if (root_codes or blocked_count) else "ready"
    plan_sha: str | None = None
    if status == "ready":
        plan_sha = _conversion_plan_sha256_ready(report, mapping)
    payload = assemble_dry_run_report(
        status=status,
        product_count=product_count,
        ready_count=ready_count,
        blocked_count=blocked_count,
        root_issues=root_codes,
        products=tuple(rows),
        inventory_sha256=source_inventory_sha256(report),
        facts_sha256=source_facts_sha256(report),
        conversion_plan_sha256=plan_sha,
    )
    return DryRunReport(payload=payload, facts=current)


# ---------------------------------------------------------------------------
# 门面
# ---------------------------------------------------------------------------


def apply_one_target(
    *,
    executor: ApplyTargetExecutor,
    source_products_root: str,
    mapping: MappingDocument,
    context: ExecutionContext,
    reference_facts: SourceFactsSnapshot | None = None,
    source_inventory: SourceInventoryPort | None = None,
) -> TargetApplyOutcome:
    """对单一独立目标执行一次 apply（三时刻复核；见 apply.py）。

    ``source_inventory`` 透传给 ``apply_to_target``（未注入时内部回退到
    product_v1 默认只读适配器）；门面方法统一把构造时注入的 Port 传到这里，
    保证「门面只用一个显式注入 Port」的契约一致。
    """
    return apply_to_target(
        executor=executor,
        source_products_root=source_products_root,
        mapping=mapping,
        context=context,
        reference_facts=reference_facts,
        source_inventory=source_inventory,
    )


def verify_one_target(
    target_data_root: str,
    *,
    extra_attributed: frozenset[str] | None = None,
) -> TargetVerifyReport:
    """对单一已 apply 目标执行只读 verify（零写、幂等、确定性）。"""
    return verify_target(target_data_root, extra_attributed=extra_attributed)


def target_blob_set(target_data_root: str) -> frozenset[str]:
    """读取目标 media-blobs 磁盘 blob 集合（只读；对端归因用）。"""
    from .verify import disk_blob_set

    return disk_blob_set(target_data_root)


@dataclass(frozen=True, slots=True)
class PairRunResult:
    """§6.2 双目标独立跑的完整结果（apply/verify/compare/report）。"""

    apply_a: TargetApplyOutcome
    apply_b: TargetApplyOutcome
    verify_a: TargetVerifyReport
    verify_b: TargetVerifyReport
    compare: PairCompare
    report: UnifiedMigrationReport

    def __repr__(self) -> str:
        return (
            f"PairRunResult(apply_a={self.apply_a.status}, apply_b={self.apply_b.status}, "
            f"compare_identical={self.compare.identical}, "
            f"report_clean={self.report.is_clean}, report_sha256={self.report.sha256})"
        )


def migrate_pair(
    *,
    source_products_root: str,
    mapping: MappingDocument,
    context: ExecutionContext,
    executor_a: ApplyTargetExecutor,
    executor_b: ApplyTargetExecutor,
    source_inventory: SourceInventoryPort | None = None,
) -> PairRunResult:
    """§6.2 双目标独立跑（S7-04 预演）：apply A → apply B → 双目标 verify →
    逐项 compare → 确定性统一报告。

    三时刻源事实（A 前 / A 后 / B 后）在 apply 与装配阶段逐字节复核；两个目标
    的 apply 结果都必须是 completed 语义；verify 以**对端 blob 归因**执行（同一
    源 + 同一映射的两个独立复现互为计划媒体的确定性证明）。
    """
    apply_a = apply_to_target(
        executor=executor_a,
        source_products_root=source_products_root,
        mapping=mapping,
        context=context,
        source_inventory=source_inventory,
    )
    apply_b = apply_to_target(
        executor=executor_b,
        source_products_root=source_products_root,
        mapping=mapping,
        context=context,
        source_inventory=source_inventory,
    )
    for label, outcome in (("A", apply_a), ("B", apply_b)):
        if outcome.status not in ("completed", "already_migrated"):
            raise InvalidStateError(
                "the pair migration requires completed target applies",
                details={"reason": "unexplained_difference", "target": label},
            )
    blobs_a = target_blob_set(executor_a.data_root)
    blobs_b = target_blob_set(executor_b.data_root)
    verify_a = verify_target(executor_a.data_root, extra_attributed=blobs_b)
    verify_b = verify_target(executor_b.data_root, extra_attributed=blobs_a)
    compare = compare_targets(verify_a, verify_b)
    report = assemble_pair_report(
        source_products_root=source_products_root,
        mapping=mapping,
        apply_a=apply_a,
        apply_b=apply_b,
        verify_a=verify_a,
        verify_b=verify_b,
        compare=compare,
    )
    return PairRunResult(
        apply_a=apply_a,
        apply_b=apply_b,
        verify_a=verify_a,
        verify_b=verify_b,
        compare=compare,
        report=report,
    )


class UnifiedMigrationService:
    """统一迁移编排门面（S7-02 M1）。

    所有目标写入/恢复收敛都经调用方显式注入的 ``ApplyTargetExecutor`` 与既有
    product_v1 / backup 原语完成；本服务不改变目标运行模式、不调用
    enable_writes、不读取环境变量。典型使用（合成/脱敏临时根）：

    - ``dry_run(...)``：只读盘点/转换报告（重复调用字节一致）；
    - ``apply_one_target(...)`` / ``verify_one_target(...)`` / ``compare_targets(...)``；
    - ``migrate_pair(...)``：双目标独立跑 + 确定性 report。
    """

    __slots__ = ("_source_inventory",)

    def __init__(self, source_inventory: SourceInventoryPort | None = None) -> None:
        self._source_inventory = source_inventory if source_inventory is not None else ProductV1SourceInventory()

    # ---- 单命令（§6.1） ----

    def dry_run(
        self,
        *,
        source_products_root: str,
        target_data_root: str,
        mapping: MappingDocument,
    ) -> DryRunReport:
        return run_dry_run(
            source_products_root=source_products_root,
            target_data_root=target_data_root,
            mapping=mapping,
            source_inventory=self._source_inventory,
        )

    def apply(
        self,
        *,
        executor: ApplyTargetExecutor,
        source_products_root: str,
        mapping: MappingDocument,
        context: ExecutionContext,
        reference_facts: SourceFactsSnapshot | None = None,
    ) -> TargetApplyOutcome:
        return apply_one_target(
            executor=executor,
            source_products_root=source_products_root,
            mapping=mapping,
            context=context,
            reference_facts=reference_facts,
            source_inventory=self._source_inventory,
        )

    def verify(
        self,
        target_data_root: str,
        *,
        extra_attributed: frozenset[str] | None = None,
    ) -> TargetVerifyReport:
        return verify_one_target(target_data_root, extra_attributed=extra_attributed)

    def compare(
        self, verify_a: TargetVerifyReport, verify_b: TargetVerifyReport
    ) -> PairCompare:
        return compare_targets(verify_a, verify_b)

    def report(
        self,
        *,
        source_products_root: str,
        mapping: MappingDocument,
        apply_a: TargetApplyOutcome,
        apply_b: TargetApplyOutcome,
        verify_a: TargetVerifyReport,
        verify_b: TargetVerifyReport,
    ) -> UnifiedMigrationReport:
        compare = compare_targets(verify_a, verify_b)
        return assemble_pair_report(
            source_products_root=source_products_root,
            mapping=mapping,
            apply_a=apply_a,
            apply_b=apply_b,
            verify_a=verify_a,
            verify_b=verify_b,
            compare=compare,
        )

    # ---- §6.2 双目标独立跑 ----

    def migrate_pair(
        self,
        *,
        source_products_root: str,
        mapping: MappingDocument,
        context: ExecutionContext,
        executor_a: ApplyTargetExecutor,
        executor_b: ApplyTargetExecutor,
    ) -> PairRunResult:
        return migrate_pair(
            source_products_root=source_products_root,
            mapping=mapping,
            context=context,
            executor_a=executor_a,
            executor_b=executor_b,
            source_inventory=self._source_inventory,
        )


__all__ = [
    "PairRunResult",
    "compare_targets",
    "run_dry_run",
    "apply_one_target",
    "verify_one_target",
    "target_blob_set",
    "migrate_pair",
    "UnifiedMigrationService",
]
