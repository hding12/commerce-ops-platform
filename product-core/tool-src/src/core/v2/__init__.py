"""core.v2 —— V2 渠道无关纯领域模型（S2-01A）。

本包是 S2-01A 冻结产物：Product/Style/Variant/SKU 只读引用、字段四态与继承
值对象、正式 es-CL 文本、supplementary_facts、确定性 canonical 序列化。

边界（S2-01A 合同）：

- 只用 Python 标准库与不可变 dataclass/Enum 纯领域结构；**不导入** runtime、
  CLI、FastAPI、commerce-ops、SQLite、文件系统或网络模块。
- 不接触持久化（product.json/Revision/SQLite/媒体 Blob）；不分配或生成
  internal_sku（属 S2-02）；不嵌入 Product Type 规则（属 S2-01B）。
- 不提供正式对象物理删除 API；归档不是删除。

示例：

    from core.v2 import Product, Style, Variant, product_to_json
"""

from . import enums, errors, fields, models, serialization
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
)
from .serialization import (
    product_from_dict,
    product_from_json,
    product_to_dict,
    product_to_json,
)

__all__ = [
    # 子模块（便于显式访问与导入边界检查）
    "enums", "errors", "fields", "models", "serialization",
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
    "VariantDims",
    # 序列化
    "product_from_dict", "product_from_json", "product_to_dict",
    "product_to_json",
]
