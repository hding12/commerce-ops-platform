"""``commerce_ops.application.product``：Product 纯 Application 合同子包（S2-02A + S2-04C2 + S3-03D1a）。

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

S3-03D1a 冻结共享 Hero 主图版本合同（``hero`` 子模块）：``HeroVersionBinding`` /
``InitialHeroVersionIntent`` / ``ReadyHeroVersion`` 与严格 canonical 编解码
（``encode/decode_initial_hero_version_intent`` / ``encode/decode_ready_hero_version``）；
``apply`` 在其上扩展：``ProductApplyRequest`` 可选携带同一
``initial_hero_version_intent``、``ProductApplyHeroIntentRepository`` 读取面与
``ProductApplyUnitOfWork.create_product_pending`` 可选 Hero 透传。

错误统一沿用 ``commerce_ops.application.contracts.errors`` 的既有错误类型与固定
``details.reason`` 约定，不新增全局 ErrorCode。新增导出须 Codex 审核。
"""

from __future__ import annotations

from .apply import (
    PRODUCT_APPLY_OPERATION,
    ProductApplyExecutor,
    ProductApplyHeroIntentRepository,
    ProductApplyIntentRepository,
    ProductApplyPreconditionChecker,
    ProductApplyRequest,
    ProductApplyResult,
    ProductApplyUnitOfWork,
    decode_sku_allocation_request,
    encode_sku_allocation_request,
)
from .catalog import (
    CatalogListing,
    CatalogProductDetail,
    CatalogProductSummary,
    CatalogStyleView,
    CatalogVariantView,
    ProductCatalogQueryService,
    ProductCatalogRepository,
    ProductRevisionReader,
)
from .hero import (
    HeroVersionBinding,
    InitialHeroVersionIntent,
    ReadyHeroVersion,
    decode_initial_hero_version_intent,
    decode_ready_hero_version,
    derive_hero_version_name_key,
    encode_initial_hero_version_intent,
    encode_ready_hero_version,
    require_hero_version_name,
)
from .gallery import GalleryAssetFact
from .sku import (
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    SkuRegistryPort,
    SkuVariantRequest,
    build_internal_sku,
)
from .structure import (
    STRUCTURE_OPERATION,
    ProductStructureService,
    StructureMutationUnitOfWorkAdapter,
    StructureCreateCommand,
    StructureCreateResult,
    normalize_display_name,
)

__all__ = [
    "SkuGenerationBasis",
    "SkuVariantRequest",
    "SkuAllocationRequest",
    "SkuAssignment",
    "SkuAllocationResult",
    "SkuRegistryPort",
    "build_internal_sku",
    "STRUCTURE_OPERATION",
    "ProductStructureService",
    "StructureCreateCommand",
    "StructureCreateResult",
    "StructureMutationUnitOfWorkAdapter",
    "normalize_display_name",
    # S2-04C2 Product Apply（冻结）
    "PRODUCT_APPLY_OPERATION",
    "GalleryAssetFact",
    "ProductApplyRequest",
    "ProductApplyResult",
    "ProductApplyIntentRepository",
    "ProductApplyUnitOfWork",
    "ProductApplyPreconditionChecker",
    "ProductApplyExecutor",
    "encode_sku_allocation_request",
    "decode_sku_allocation_request",
    # S3-03D1a 共享 Hero 主图版本合同（冻结）
    "HeroVersionBinding",
    "InitialHeroVersionIntent",
    "ReadyHeroVersion",
    "ProductApplyHeroIntentRepository",
    "require_hero_version_name",
    "derive_hero_version_name_key",
    "encode_initial_hero_version_intent",
    "decode_initial_hero_version_intent",
    "encode_ready_hero_version",
    "decode_ready_hero_version",
    # S7 商品库修复：商品目录只读查询（列表 / 落地页）
    "ProductCatalogQueryService",
    "ProductCatalogRepository",
    "ProductRevisionReader",
    "CatalogListing",
    "CatalogProductSummary",
    "CatalogProductDetail",
    "CatalogStyleView",
    "CatalogVariantView",
]
