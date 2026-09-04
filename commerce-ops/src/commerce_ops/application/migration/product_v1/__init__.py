"""``commerce_ops.application.migration.product_v1``：旧 product_v1 商品非破坏迁移。

本子包冻结面 = 子包公共符号；只从本子包导入。文件分工：

- ``contracts.py``（S2-04A）：不可变 DTO / 公开枚举 / 冻结 issue code 词表 /
  legacy key 安全规则 / 严格 product.json 解析 / canonical JSON（纯标准库，零 IO）。
- ``source_inventory.py``（S2-04A）：只读源清单执行器 ``run_inventory``（read-only
  文件系统盘点：从不写源、从不写目标、不跟随任何符号链接）。
- ``conversion.py``（S2-04B）：旧 product_v1 快照 → V2 Product / 媒体证据与绑定计划 /
  后续批量 SkuAllocationRequest 的确定性 basis 计划的纯转换（消费 S2-04A 快照 +
  调用方显式提供的全部旧数据解释；零 IO、不分配 internal_sku、不写 Revision）。
- ``run_evidence.py``（S2-04C3A）：不可变 run/item intent（``MigrationRunIntent`` /
  ``MigrationProductEvidence``）与受控状态转换 Repository Port
  （``MigrationEvidenceRepository``）的纯合同（零 IO；只保存指纹/身份/受控状态，
  不回显正文与 SKU basis）。

边界：S2-04A 层不导入旧 ``runtime.product_store`` / infrastructure / adapters；
S2-04B 转换层只依赖 ``core.v2`` / ``core.product_types`` / S2-02A SKU 纯合同，
不导入 infrastructure / adapters / 运行时；整个子包不读取环境变量、不调用网络 /
shell / 渠道 API、不生成 SKU/Revision、不写 SQLite / Files Repository。错误统一沿用
``commerce_ops.application.contracts.errors`` 既有类型与固定 ``details.reason`` 约定，
不新增全局 ErrorCode。新增导出须 Codex 审核。
"""

from __future__ import annotations

from .contracts import (
    MigrationIssue,
    MigrationIssueCode,
    MigrationPhase,
    MigrationReport,
    MigrationRequest,
    MigrationRunMode,
    ProductMigrationReport,
    ProductMigrationStatus,
    SourceMediaEntry,
    SourceProductSnapshot,
    is_safe_legacy_key,
    parse_product_json_document,
)
from .conversion import (
    CONVERSION_CODE_SPEC,
    ConversionIssue,
    ConversionIssuePhase,
    ConversionRequest,
    ConversionStatus,
    LegacyAssetMedia,
    LegacyDimensionMapping,
    LegacyFieldRule,
    LegacyProductTypeMapping,
    LegacyStatusMapping,
    LegacyStyleCodeMapping,
    LegacySupplementaryRule,
    MediaConversionPlan,
    MediaMetadataFact,
    ProductConversionReport,
    VariantMediaBinding,
    convert_product,
    derive_product_id,
    derive_style_id,
    derive_variant_id,
)
from .run_evidence import (
    MigrationEvidenceRepository,
    MigrationProductEvidence,
    MigrationRunIntent,
    MigrationRunStatus,
)
from .source_inventory import run_inventory

__all__ = [
    # 枚举 / 合同 DTO（S2-04A，冻结）
    "MigrationRunMode",
    "ProductMigrationStatus",
    "MigrationPhase",
    "MigrationIssueCode",
    "MigrationIssue",
    "SourceMediaEntry",
    "SourceProductSnapshot",
    "ProductMigrationReport",
    "MigrationReport",
    "MigrationRequest",
    # 纯函数（S2-04A）
    "is_safe_legacy_key",
    "parse_product_json_document",
    "run_inventory",
    # S2-04B 转换计划（冻结：公开输入/输出均不可变）
    "ConversionStatus",
    "ConversionIssuePhase",
    "CONVERSION_CODE_SPEC",
    "ConversionIssue",
    "ConversionRequest",
    "LegacyProductTypeMapping",
    "LegacyStatusMapping",
    "LegacyDimensionMapping",
    "LegacyStyleCodeMapping",
    "LegacyFieldRule",
    "LegacySupplementaryRule",
    "MediaMetadataFact",
    "LegacyAssetMedia",
    "VariantMediaBinding",
    "MediaConversionPlan",
    "ProductConversionReport",
    "convert_product",
    "derive_product_id",
    "derive_style_id",
    "derive_variant_id",
    # S2-04C3A 运行证据（冻结：不可变 run/item intent + 受控转换 Port）
    "MigrationRunStatus",
    "MigrationRunIntent",
    "MigrationProductEvidence",
    "MigrationEvidenceRepository",
]
