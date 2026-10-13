"""core.v2 —— V2 渠道无关纯领域模型（S2-01A + S2-01B1 + S2-01C1 + S4-01A）。

本包是 S2-01A 冻结产物：Product/Style/Variant/SKU 只读引用、字段四态与继承
值对象、正式 es-CL 文本、supplementary_facts、确定性 canonical 序列化；并随
S2-01B1 扩展不可变结构化字段值对象（精确小数/受控枚举/多枚举/测量/范围/
时长/标识码）及固定 kind 的 canonical 序列化；S2-01C1 增加旧内核兼容边界
（LegacyCorePort/LegacyCoreAdapter：显式注入四项纯内存能力的隔离信封）；
S4-01A 增加 Variant 详情图纯领域操作（media.py：按 variant_id 有序设置、
按索引替换、from/to 重排、把同一有序列表显式应用到全部活动 Variant）。

边界（S2-01A/B1/C1 + S4-01A 合同）：

- 只用 Python 标准库与不可变 dataclass/Enum 纯领域结构；**不导入** runtime、
  CLI、FastAPI、commerce-ops、SQLite、文件系统或网络模块，也不直接导入旧
  normalize/title/detail/catalog 模块（经 legacy_adapter 的注入信封承接）。
- 不接触持久化（product.json/Revision/SQLite/媒体 Blob）；不分配或生成
  internal_sku（属 S2-02）；不实现 Product Type Definition/Registry/Validator
  （属 S2-01B2/B3）；不做单位换算。
- 十进制只接受 decimal.Decimal（DecimalValue 包装），正式 Revision 禁止
  binary float；正式对象不保存 raw_input、不提供物理删除 API。

示例：

    from core.v2 import DecimalValue, Product, Style, Variant, product_to_json
    from core.v2 import LegacyCoreAdapter, LegacyCorePort
"""

from . import (
    enums,
    errors,
    fields,
    legacy_adapter,
    media,
    models,
    serialization,
    size_measurements,
    values,
)
from .enums import (
    Confidence,
    DimensionKey,
    EffectiveState,
    FieldScope,
    FieldState,
    ItemStatus,
    Locale,
    ProductStatus,
)
from .errors import (
    ConflictError,
    DomainError,
    ErrorCode,
    FieldIssue,
    InvalidArgumentError,
    InvalidStateError,
    ValidationFailedError,
)
from .fields import (
    EffectiveFieldValue,
    FieldValue,
    FormalText,
    resolve_field_chain,
)
from .legacy_adapter import LegacyCoreAdapter, LegacyCorePort
from .media import (
    apply_detail_media_to_active_variants,
    move_variant_detail_media,
    replace_detail_media_at,
    set_variant_detail_media,
)
from .models import (
    DEFAULT_KEY,
    PRODUCT_STATUS_TRANSITIONS,
    MediaRef,
    Product,
    SkuBasis,
    SkuRef,
    Style,
    SupplementalFact,
    Variant,
    VariantDims,
    normalize_display_name,
    validate_display_names,
)
from .serialization import (
    product_from_dict,
    product_from_json,
    product_to_dict,
    product_to_json,
)
from .size_measurements import (
    SizeMeasurementRecord,
    SizeMeasurementValue,
    records_from_public,
    records_to_public,
)
from .values import (
    DecimalValue,
    DurationValue,
    EnumValue,
    IdentifierValue,
    MeasurementValue,
    MultiEnumValue,
    RangeValue,
    structured_value_from_dict,
    structured_value_to_dict,
)

__all__ = [
    # 子模块（便于显式访问与导入边界检查）
    "enums", "errors", "fields", "legacy_adapter", "media", "models",
    "serialization", "size_measurements", "values",
    # 枚举
    "Confidence", "DimensionKey", "EffectiveState", "FieldScope",
    "FieldState", "ItemStatus", "Locale", "ProductStatus",
    # 错误
    "ConflictError", "DomainError", "ErrorCode", "FieldIssue",
    "InvalidArgumentError", "InvalidStateError", "ValidationFailedError",
    # 字段/值对象
    "EffectiveFieldValue", "FieldValue", "FormalText", "resolve_field_chain",
    # 领域模型
    "DEFAULT_KEY", "PRODUCT_STATUS_TRANSITIONS", "MediaRef", "Product",
    "SkuBasis", "SkuRef", "Style", "SupplementalFact", "Variant",
    "VariantDims", "normalize_display_name", "validate_display_names",
    "SizeMeasurementRecord", "SizeMeasurementValue",
    "records_from_public", "records_to_public",
    # S2-01B1 结构化值对象与 canonical 助手
    "DecimalValue", "DurationValue", "EnumValue", "IdentifierValue",
    "MeasurementValue", "MultiEnumValue", "RangeValue",
    "structured_value_from_dict", "structured_value_to_dict",
    # S2-01C1 旧内核兼容边界（注入式 Adapter 与端口）
    "LegacyCoreAdapter", "LegacyCorePort",
    # S4-01A Variant 详情图纯领域操作
    "apply_detail_media_to_active_variants",
    "move_variant_detail_media",
    "replace_detail_media_at",
    "set_variant_detail_media",
    # 序列化
    "product_from_dict", "product_from_json", "product_to_dict",
    "product_to_json",
]
