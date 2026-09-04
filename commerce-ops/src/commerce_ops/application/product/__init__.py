"""``commerce_ops.application.product``：Product 纯 Application 合同子包（S2-02A）。

只从本子包导入合同符号；本层只用 Python 标准库。S2-02A 冻结语义 SKU 的纯
Application 合同：确定性生成规则（不解析 SKU）、不可变 ``SkuGenerationBasis``、
批量首次分配请求/结果（``SkuVariantRequest``/``SkuAllocationRequest``/
``SkuAssignment``/``SkuAllocationResult``）与只读 ``SkuRegistryPort``
（allocate_batch + 三个读取；无 update/delete/reuse/parse）。

错误统一沿用 ``commerce_ops.application.contracts.errors`` 的既有错误类型与固定
``details.reason`` 约定，不新增全局 ErrorCode。新增导出须 Codex 审核。
"""

from __future__ import annotations

from .sku import (
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    SkuRegistryPort,
    SkuVariantRequest,
    build_internal_sku,
)

__all__ = [
    "SkuGenerationBasis",
    "SkuVariantRequest",
    "SkuAllocationRequest",
    "SkuAssignment",
    "SkuAllocationResult",
    "SkuRegistryPort",
    "build_internal_sku",
]
