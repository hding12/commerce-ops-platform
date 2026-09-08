"""统一迁移编排 —— 只读源侧 Port 与适配器（S7-02 M1）。

角色与边界：

- 定义显式 ``SourceInventoryPort``（源清单/源事实复核的只读 Port），并给出基于
  **既有冻结 product_v1 原语**（``source_inventory`` / ``run_inventory`` /
  ``rescan_source_tree`` / ``report_source_facts_bytes`` 等）的默认适配器；
  本层**不复制**任何源盘点/解析/哈希判定逻辑。
- ``SourceFactsSnapshot`` 承载目标无关的「当前源树 canonical 事实字节」：
  同一源树的重复采集字节一致；源树任何条目/内容变化（含媒体 size/hash）都改变
  字节。它是 §6.2「apply A 前 / apply A 后 / apply B 后」三时刻复核与
  dry-run→apply 参考复核的载荷。
- 本模块零写源/目标，不读取环境变量、不调用渠道 API。错误沿用既有安全错误
  （message 不含路径/正文），漂移判定对外以 ``InvalidStateError`` +
  ``details.reason=source_hash_changed`` 表达（由编排层抛出，见 ``apply.py``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from commerce_ops.application.migration.product_v1 import (
    MigrationReport,
    MigrationRunMode,
    ProductMigrationStatus,
)
from commerce_ops.application.migration.product_v1.contracts import (
    MigrationRequest,
)
from commerce_ops.application.migration.product_v1.source_inventory import (
    SourceTreeFacts,
    report_source_facts_bytes,
    rescan_source_tree,
    run_inventory,
)
from .contracts import sha256_hex


@dataclass(frozen=True, slots=True)
class SourceFactsSnapshot:
    """某一时刻的源树 canonical 事实（目标无关；不可变）。

    - ``source_products_root``：``rescan_source_tree`` 记录的 canonical realpath。
    - ``canonical_bytes``：与 ``MigrationReport`` 源侧事实同构的 canonical JSON
      字节（覆盖逐商品 JSON 文档哈希与全部媒体 size/hash）。
    - ``sha256``：上述字节的 sha256（三时刻复核与报告使用）。
    """

    source_products_root: str
    canonical_bytes: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.source_products_root, str) or not self.source_products_root:
            raise TypeError("source_products_root must be a non-empty string")
        if not isinstance(self.canonical_bytes, bytes) or not self.canonical_bytes:
            raise TypeError("canonical_bytes must be non-empty bytes")

    @property
    def sha256(self) -> str:
        return sha256_hex(self.canonical_bytes)

    def equals(self, other: object) -> bool:
        """确定性字节比较（不比较 realpath 字符串本身）。"""
        return isinstance(other, SourceFactsSnapshot) and (
            self.canonical_bytes == other.canonical_bytes
        )

    def __repr__(self) -> str:
        return f"SourceFactsSnapshot(sha256={self.sha256})"


@runtime_checkable
class SourceInventoryPort(Protocol):
    """只读源侧 Port：清单盘点 + 当前事实复核（统一编排显式依赖面）。"""

    def run(self, *, source_products_root: str, target_data_root: str, mode: MigrationRunMode) -> MigrationReport:
        """对源根做只读盘点（从不写源/目标）。"""
        ...

    def rescan(self, source_products_root: str) -> SourceFactsSnapshot:
        """采集当前源树 canonical 事实（目标无关；源树不变则字节一致）。"""
        ...


class ProductV1SourceInventory:
    """基于冻结 product_v1 源侧原语的默认只读适配器（无自有盘点逻辑）。"""

    def run(
        self, *, source_products_root: str, target_data_root: str, mode: MigrationRunMode
    ) -> MigrationReport:
        if not isinstance(mode, MigrationRunMode):
            raise TypeError("mode must be a MigrationRunMode member")
        return run_inventory(
            MigrationRequest(
                source_products_root=source_products_root,
                target_data_root=target_data_root,
                mode=mode,
            )
        )

    def rescan(self, source_products_root: str) -> SourceFactsSnapshot:
        facts = rescan_source_tree(source_products_root)
        return _snapshot_of_facts(facts)


def _snapshot_of_facts(facts: SourceTreeFacts) -> SourceFactsSnapshot:
    return SourceFactsSnapshot(
        source_products_root=facts.source_products_root,
        canonical_bytes=facts.to_canonical_bytes(),
    )


def snapshot_from_report(report: MigrationReport) -> SourceFactsSnapshot:
    """从一次清单盘点结果抽取同一结构的源事实快照（复核/比较用）。"""
    return SourceFactsSnapshot(
        source_products_root=report.source_products_root,
        canonical_bytes=report_source_facts_bytes(report),
    )


def ready_product_keys(report: MigrationReport) -> tuple[str, ...]:
    """READY 商品的 product_key 升序清单（与 product_v1 apply 的集合语义一致）。"""
    keys: list[str] = []
    for record in report.products:
        if record.status is ProductMigrationStatus.READY:
            keys.append(record.product_key)
    keys.sort()
    return tuple(keys)


def require_facts_equal(
    expected: SourceFactsSnapshot,
    actual: SourceFactsSnapshot,
    *,
    moment: str,
) -> None:
    """三时刻/参考复核：字节不等 → 稳定 source_hash_changed（公开错误不回显正文）。"""
    from commerce_ops.application.contracts import InvalidStateError

    if not expected.equals(actual):
        raise InvalidStateError(
            "the source tree changed during the unified migration run",
            details={"reason": "source_hash_changed", "moment": moment},
        )


__all__ = [
    "SourceFactsSnapshot",
    "SourceInventoryPort",
    "ProductV1SourceInventory",
    "snapshot_from_report",
    "inventory_sha256_of",
    "facts_sha256_of",
    "ready_product_keys",
    "require_facts_equal",
]
