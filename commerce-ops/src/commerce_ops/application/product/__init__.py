"""``commerce_ops.application.product``：Product 纯 Application 合同子包（S2-02A + S2-04C2）。

只从本子包导入合同符号；本层只用 Python 标准库与 core.v2 纯领域模型。S2-02A
冻结语义 SKU 的纯 Application 合同：确定性生成规则（不解析 SKU）、不可变
``SkuGenerationBasis``、批量首次分配请求/结果（``SkuVariantRequest``/
``SkuAllocationRequest``/``SkuAssignment``/``SkuAllocationResult``）与只读
``SkuRegistryPort``（allocate_batch + 三个读取；无 update/delete/reuse/parse）。

S2-04C2 冻结可复用的原子 Product 首次 Apply 内核（``apply`` 子模块）：不可变
``ProductApplyRequest``/``ProductApplyResult``、只读 ``ProductApplyIntentRepository``、
``ProductApplyUnitOfWork`` Port 与 ``ProductApplyExecutor``，以及 ``SkuAllocationRequest``
的严格 canonical JSON 编解码（``encode_sku_allocation_request``/
``decode_sku_allocation_request``）。

错误统一沿用 ``commerce_ops.application.contracts.errors`` 的既有错误类型与固定
``details.reason`` 约定，不新增全局 ErrorCode。新增导出须 Codex 审核。
"""

from __future__ import annotations

from .apply import (
    PRODUCT_APPLY_OPERATION,
    ProductApplyExecutor,
    ProductApplyIntentRepository,
    ProductApplyPreconditionChecker,
    ProductApplyRequest,
    ProductApplyResult,
    ProductApplyUnitOfWork,
    decode_sku_allocation_request,
    encode_sku_allocation_request,
)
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
    # S2-04C2 Product Apply（冻结）
    "PRODUCT_APPLY_OPERATION",
    "ProductApplyRequest",
    "ProductApplyResult",
    "ProductApplyIntentRepository",
    "ProductApplyUnitOfWork",
    "ProductApplyPreconditionChecker",
    "ProductApplyExecutor",
    "encode_sku_allocation_request",
    "decode_sku_allocation_request",
]
