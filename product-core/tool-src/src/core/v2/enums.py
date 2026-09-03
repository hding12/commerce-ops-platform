"""core.v2 稳定枚举与固定注册表（S2-01A）。

只含渠道无关纯领域状态与固定注册表；本模块只使用 Python 标准库。
任何枚举/注册表的扩张属于架构合同变更，须 Codex 审核。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class FieldState(StrEnum):
    """字段值四态空值语义（V2 设计 8.2）。

    - ``UNSET``：未填写
    - ``INHERIT``：本层显式继承上层（仅非 PRODUCT 作用域可用）
    - ``VALUE``：本层填写
    - ``NOT_APPLICABLE``：不适用（是否允许由 Product Type 定义决定，S2-01B）
    """

    UNSET = "unset"
    INHERIT = "inherit"
    VALUE = "value"
    NOT_APPLICABLE = "not_applicable"


class EffectiveState(StrEnum):
    """确定性继承解析后的有效值状态：声明态与有效值分离，结果不再含 INHERIT。"""

    VALUE = "value"
    UNSET = "unset"
    NOT_APPLICABLE = "not_applicable"


class FieldScope(StrEnum):
    """字段声明作用域：PRODUCT → STYLE → VARIANT 三级。"""

    PRODUCT = "product"
    STYLE = "style"
    VARIANT = "variant"


class ProductStatus(StrEnum):
    """正式商品生命周期（V2 设计 7.7）：ACTIVE/STOPPING/STOPPED/ARCHIVED。"""

    ACTIVE = "active"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ARCHIVED = "archived"


class ItemStatus(StrEnum):
    """Style/Variant 活动与归档语义（正式对象不物理删除）。"""

    ACTIVE = "active"
    ARCHIVED = "archived"


class DimensionKey(StrEnum):
    """变体身份维度固定注册表（V2 设计 7.1）：首版只注册可选的 color/size。"""

    COLOR = "color"
    SIZE = "size"


#: 维度规范顺序：颜色在前、尺码在后（SKU 特征组合为 款式→颜色→尺码）。
DIMENSION_ORDER: Final[tuple[DimensionKey, ...]] = (DimensionKey.COLOR, DimensionKey.SIZE)


class Locale(StrEnum):
    """语言/区域标记。

    - ``ES_CL``：正式值语言（es-CL）。
    - ``ZH``：只用于 explanation_zh 等中文说明元数据，不进入正式值。
    """

    ES_CL = "es-CL"
    ZH = "zh-CN"


class Confidence(StrEnum):
    """supplementary_facts 的置信度（界面只用 高/中/低，不显示百分比）。"""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
