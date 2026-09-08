"""core.product_types —— 声明式 Product Type Definition / 严格映射 / Registry
（S2-01B2，B1 之上）。

本包依赖 ``core.v2``（单向 product_types -> core.v2，保持既有一层方向），
只用 Python 标准库；不导入 runtime/Application/FastAPI/SQLite/网络/文件
模块。职责边界（任务合同）：

- ``definition.py``：不可变定义对象族 + 定义自身一致性校验（不校验或修改
  Product 实例；不实现 Product Validator/有效值解析/单位换算/SKU/持久化）。
- ``serialization.py``：canonical dict/JSON 输出与严格 mapping/JSON loader
  （精确字段集合、重复键检测、坏 enum/版本/引用、非 canonical B1 十进制
  一律 fail-closed；错误为既有 DomainError 家族且不回显任意输入）。
- ``registry.py``：不可变 ProductTypeRegistry，按
  ``(product_type_key, adapter_version)`` 精确 get/require；fail-closed，
  不选择 current/latest、不读取目录或环境、不做 semver 解释。
- ``catalog.py``（S7-01n）：正式内置目录——固定 ``definitions/`` 包数据
  目录的严格加载器（importlib.resources、文件名升序、逐份
  definition_from_json、最终构造 ProductTypeRegistry；空/损坏/重复
  fail-closed、不回显文件路径或正文）与确定性 catalog 指纹。

示例：

    from core.product_types import definition_from_json, load_builtin_catalog

    registry = load_builtin_catalog()
    calzas = registry.require("leggings", "1.0.0")
"""

from . import catalog, definition, registry, serialization, validator
from .catalog import catalog_fingerprint, load_builtin_catalog
from .definition import (
    BASE_HERO_IMAGES_PER_VARIANT,
    BASE_IMAGE_FORMATS,
    BASE_IMAGE_ORIENTATION,
    BASE_MIN_DETAIL_IMAGES,
    BASE_MIN_IMAGE_SIDE_PX,
    CONSTRAINTS_BY_FIELD_TYPE,
    DEFINITION_SCHEMA_VERSION,
    BooleanConstraint,
    CopyRules,
    DecimalConstraint,
    DimensionPolicy,
    DimensionUsage,
    DurationConstraint,
    EnumConstraint,
    EnumOptionDefinition,
    FieldConstraint,
    FieldDefinition,
    FieldType,
    IdentifierConstraint,
    ImageOrientationPolicy,
    IntegerConstraint,
    MeasurementConstraint,
    MediaRequirements,
    MultiEnumConstraint,
    ProductTypeDefinition,
    RangeConstraint,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)
from .registry import ProductTypeRegistry
from .serialization import (
    definition_from_dict,
    definition_from_json,
    definition_to_dict,
    definition_to_json,
)
from .validator import (
    HeroImageEvidence,
    ImageEvidence,
    ProductMediaEvidence,
    ProductValidationResult,
    ProductValidator,
)

__all__ = [
    # 子模块（便于显式访问与导入边界检查）
    "catalog", "definition", "registry", "serialization", "validator",
    # 常量
    "BASE_HERO_IMAGES_PER_VARIANT", "BASE_IMAGE_FORMATS",
    "BASE_IMAGE_ORIENTATION", "BASE_MIN_DETAIL_IMAGES",
    "BASE_MIN_IMAGE_SIDE_PX", "CONSTRAINTS_BY_FIELD_TYPE",
    "DEFINITION_SCHEMA_VERSION",
    # 定义对象族
    "BooleanConstraint", "CopyRules", "DecimalConstraint",
    "DimensionPolicy", "DimensionUsage", "DurationConstraint",
    "EnumConstraint", "EnumOptionDefinition", "FieldConstraint",
    "FieldDefinition", "FieldType", "IdentifierConstraint",
    "ImageOrientationPolicy", "IntegerConstraint", "MeasurementConstraint",
    "MediaRequirements", "MultiEnumConstraint", "ProductTypeDefinition",
    "RangeConstraint", "ScopeFieldPolicy", "TextConstraint",
    "UniquenessPolicy",
    # Registry
    "ProductTypeRegistry",
    # S7-01n 正式内置目录：严格加载器与确定性指纹
    "load_builtin_catalog", "catalog_fingerprint",
    # S2-01B3 纯确定性 Validator 与只读证据合同
    "HeroImageEvidence", "ImageEvidence", "ProductMediaEvidence",
    "ProductValidationResult", "ProductValidator",
    # 序列化/loader
    "definition_from_dict", "definition_from_json", "definition_to_dict",
    "definition_to_json",
]
