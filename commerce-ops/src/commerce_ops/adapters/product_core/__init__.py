"""commerce-ops ↔ product-core 适配层（S2-03B）。

把 V2 Product codec（``runtime.v2_product_store``，纯内存）与既有
``RevisionSnapshotRepository`` 两阶段文件持久化组合为稳定 Python 适配层：

- ``make_snapshot``：core.v2 Product → 已校验 commerce-ops RevisionSnapshot。
- ``plan/stage/promote/discard_staged/get``：只委托注入的
  ``RevisionSnapshotRepository``，不绕过其原子/幂等/路径防护。

公共符号：``ProductCoreRevisionAdapter``。
"""

from __future__ import annotations

from .revision_adapter import ProductCoreRevisionAdapter

__all__ = ["ProductCoreRevisionAdapter"]
