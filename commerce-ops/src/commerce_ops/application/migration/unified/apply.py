"""统一迁移编排 —— 独立目标 apply 编排与 ApplyTarget Port（S7-02 M1）。

角色与边界：

- 定义显式 ``ApplyTargetExecutor`` Port：一次**绑定单一目标数据根**的 apply
  执行器（由调用方组装：product_v1 ``ProductV1MigrationApplyService`` + 真实
  SQLite/Files/guard/锁 等既有服务）。本层**不复制** product 转换、Mutation、
  Repository、全局锁或恢复规则——它只构造 ``OfflineMigrationRequest`` 并委托
  注入的执行器执行。
- ``apply_to_target`` 是 §6.2 的**三时刻源复核编排**：目标写前（时刻 1）与
  apply 返回后（时刻 2）各采集一次源树 canonical facts；字节不一致即
  ``source_hash_changed`` 阻断（目标写完成后才暴露的漂移仍阻断本次结果，不
  静默返回 completed）。可选 ``reference_facts`` 提供 dry-run→apply 之间的
  参考复核（漂移同样以 ``source_hash_changed`` 阻断）。
- 每个产品处理边界的源复核由既有 apply_service 内部完成（fd 锚定、路径/size/
  hash 逐项核对），本层不重复实现；其 needs_review / pending_recovery /
  already_migrated 语义原样透传在 ``TargetApplyOutcome`` 中（不伪造状态）。
- 目标数据根全程保持 ``MAINTENANCE_READ_ONLY``（不调用 enable_writes、不改
  system_state；该语义由既有 apply 纪律保证）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
)
from commerce_ops.application.migration.product_v1 import MigrationRunMode
from commerce_ops.application.migration.product_v1.apply_service import (
    MigrationApplyResult,
    OfflineMigrationRequest,
)

from .contracts import MappingDocument, require_attribute_rules_in_tree, require_media_metadata_in_tree
from .source import (
    ProductV1SourceInventory,
    SourceFactsSnapshot,
    SourceInventoryPort,
    ready_product_keys,
    require_facts_equal,
    snapshot_from_report,
)


@runtime_checkable
class ApplyTargetExecutor(Protocol):
    """绑定单一目标数据根的 apply 执行器（runtime_checkable Port）。

    ``data_root`` 为目标的 canonical realpath（即既有 ``DataPaths.real_data_root``
    ——guard 的路径不变量在请求/执行内部仍会精确复核，本 Port 只是把统一编排与
    真实目标绑定）。``execute`` 语义与 ``ProductV1MigrationApplyService.execute``
    一致（completed / already_migrated / blocked / needs_review /
    pending_recovery_required；崩溃续跑/恢复由执行器经既有证据链收敛）。
    """

    @property
    def data_root(self) -> str: ...

    def execute(self, request: OfflineMigrationRequest) -> MigrationApplyResult: ...


@dataclass(frozen=True, slots=True, repr=False)
class TargetApplyOutcome:
    """对单一目标执行一次 apply 的确定性结果（不可变；repr 不含路径/正文）。

    - ``status`` 与 ``run_id`` / ``product_count`` / ``completed_products`` 原样
      透传既有 ``MigrationApplyResult``（already_migrated / needs_review 等语义
      不在此层改写）。
    - ``facts_before`` / ``facts_after``：本次 apply 前后的源树 canonical 事实
      快照（编排层已在返回前强制字节一致；不一致时以异常阻断）。
    - ``inventory_sha256`` / ``conversion_plan_sha256``：来自清单盘点/计划阶段
      的确定性指纹（report 装配使用；已完成 run 的权威指纹同时存在于目标证据
      行，见 verify）。
    """

    status: str
    run_id: str | None
    product_count: int
    completed_products: int
    facts_before: SourceFactsSnapshot
    facts_after: SourceFactsSnapshot
    inventory_sha256: str | None = None
    conversion_plan_sha256: str | None = None

    def __repr__(self) -> str:
        return (
            "TargetApplyOutcome("
            f"status={self.status!r}, run_id={self.run_id!r}, "
            f"product_count={self.product_count}, "
            f"completed_products={self.completed_products}, "
            f"facts_before={self.facts_before}, facts_after={self.facts_after})"
        )


def _require_executor(executor: object) -> ApplyTargetExecutor:
    if not isinstance(executor, ApplyTargetExecutor):
        raise InvalidArgumentError(
            "unified apply requires an ApplyTargetExecutor dependency",
            details={"field": "executor", "reason": "invalid_type"},
        )
    return executor


def apply_to_target(
    *,
    executor: ApplyTargetExecutor,
    source_products_root: str,
    mapping: MappingDocument,
    context: ExecutionContext,
    reference_facts: SourceFactsSnapshot | None = None,
    source_inventory: SourceInventoryPort | None = None,
) -> TargetApplyOutcome:
    """对单一目标执行一次完整 apply（三时刻源复核；见模块 docstring）。

    流程：只读清单（APPLY；目标可为尚不存在的全新根）→ 构造显式
    ``OfflineMigrationRequest``（含 READY product_keys 与映射解释表）→
    时刻 1 源 facts → 委托 executor → 时刻 2 源 facts → 字节一致才返回。
    任何一步的源漂移以 ``source_hash_changed`` 阻断。
    """
    executor = _require_executor(executor)
    inventory_port = source_inventory if source_inventory is not None else ProductV1SourceInventory()

    target_data_root = os.fspath(executor.data_root)
    # 目标 realpath 必须就是 executor 声明绑定根（请求构造后再由既有 target
    # guard 的路径不变量复核，本检查只做编排层快速一致性保护）。
    if os.path.realpath(target_data_root) != os.path.realpath(executor.data_root):
        raise InvalidArgumentError(
            "the apply executor is not bound to the requested target root",
            details={"field": "executor", "reason": "target_mismatch"},
        )

    report = inventory_port.run(
        source_products_root=source_products_root,
        target_data_root=target_data_root,
        mode=MigrationRunMode.APPLY,
    )
    if report.root_issues:
        raise InvalidArgumentError(
            "the source tree carries root issues; unified apply is not possible",
            details={"reason": "root_issues"},
        )
    keys = ready_product_keys(report)
    if not keys:
        raise InvalidArgumentError(
            "unified apply requires at least one ready source product",
            details={"reason": "empty_inventory"},
        )

    # 映射媒体元数据作用域（S7-04 修复）：media_metadata 每个声明都必须存在于
    # 整棵源树（本次 apply 的 READY snapshot media_entries 并集）内；真正未知项
    # 在编排入口整体 fail-closed，任何逐商品收敛都不会静默吞掉它。
    require_media_metadata_in_tree(
        mapping, (record.snapshot for record in report.products if record.snapshot is not None)
    )
    # 属性规则作用域（S7-04 修复）：field_rules / supplementary_rules 每个声明
    # legacy_key 都必须存在于整棵源树（本次 apply 的 READY snapshot product.json
    # attributes 键并集）内；映射声明源树不存在的规则在编排入口整体 fail-closed，
    # 绝不静默吞掉（真正未知规则不能从每个逐商品请求里无声消失）。
    require_attribute_rules_in_tree(
        mapping, (record.snapshot for record in report.products if record.snapshot is not None)
    )

    facts_before = snapshot_from_report(report)
    if reference_facts is not None:
        require_facts_equal(reference_facts, facts_before, moment="pre_apply_vs_reference")

    request = OfflineMigrationRequest(
        context=context,
        source_products_root=source_products_root,
        target_data_root=target_data_root,
        product_keys=keys,
        mode=MigrationRunMode.APPLY,
        **mapping.conversion_config(),
    )
    result = executor.execute(request)

    # 时刻 2：apply 返回后立即复核源树；漂移 → 阻断（即使 apply_service 内部
    # 已把漂移收敛为 needs_review，此处仍显式拒绝把漂移结果当成可交付 completed）。
    facts_after = _current_facts(inventory_port, source_products_root)
    require_facts_equal(facts_before, facts_after, moment="after_apply")

    return TargetApplyOutcome(
        status=result.status,
        run_id=result.run_id,
        product_count=result.product_count,
        completed_products=result.completed_products,
        facts_before=facts_before,
        facts_after=facts_after,
    )


def _current_facts(port: SourceInventoryPort, source_products_root: str) -> SourceFactsSnapshot:
    return port.rescan(source_products_root)


__all__ = [
    "ApplyTargetExecutor",
    "TargetApplyOutcome",
    "apply_to_target",
]
