"""V2 Intake 通用兼容 Product Type Adapter（历史运行时类目 + 通用入口）。

定位与边界（本文件 = 纯 Application 层声明式适配器构造面）：

- **只补运行时兼容，不改正式目录**：``product-core`` 随包发布的正式内置目录
  （``core.product_types.definitions/``）合同与内容**不变**；本模块只为
  ``category_catalog.INTAKE_CATEGORY_CATALOG`` 中尚未有正式 V2 Definition 的
  历史运行时类目（如 ``alfombras`` / ``poncho`` / ``boys_briefs``）与保留的通用
  入口 ``ai-unclassified`` 构造**通用兼容 Definition**，使运行时
  ``ProductTypeRegistry`` 可以**精确**解析它们，从而允许生成、确定性校验与
  Apply（不再以 ``product_type_not_registered`` 阻断）。
- **可复用商品事实字段**：每个通用 Definition 只声明一组渠道无关、可复用的
  商品事实字段（类别 / 结构 / 颜色 / 成分材质 / 视觉纹理 / 尺寸 / 功能 / Logo·文字 /
  包装附件 / 用户明确参数 / 未知信息 / 不可改变事实 / 事实描述），并为常见
  写法提供**兼容别名**（如 ``descripcion``→``descripcion_factual``、
  ``dimensiones``→``medidas``），避免模型或历史草稿使用别名时命中
  ``unknown_field``。版本 ``0.1.0``/``0.2.0`` 保留历史 ``material``→
  ``material_visual`` 语义；当前 ``0.3.0`` 将成分 ``material`` 与
  ``material_visual`` 视觉纹理分别保存。成分只记录用户明确提供的值，禁止从图片
  推断或猜测拆分。全部为
  ``FieldType.TEXT``、``required=False`` 且显式允许 ``FieldState.UNSET``（缺失
  允许 UNSET）。旧 ``0.1.0`` Definition 保持 PRODUCT-only；``0.2.0`` 与当前
  ``0.3.0`` 对除 ``categoria`` 外的已知事实同时声明 PRODUCT/STYLE/VARIANT，
  让审核稿可以保存款式/变体事实。通用类目**没有**必填业务字段，因此缺失事实
  只由校验层给出 ``generic_missing_facts`` **warning**，不阻断 Apply。
- **确定性 SKU 品类代码**：每个通用 key 的 ``sku_category_code`` 由本模块冻结
  的显式表给出（未知 key 用确定性推导兜底），构造期经
  ``ProductTypeRegistry`` 再次校验唯一性；同一 key 跨版本保持稳定，不同 key
  绝不共码。
- **版本纪律**：当前通用 Definition 使用 ``GENERIC_ADAPTER_VERSION``（数值
  版本键），旧 ``GENERIC_LEGACY_ADAPTER_VERSION`` 保留用于精确读取和 replay。
  ``derive_intake_adapter_rows`` 取每个 key 的确定性版本序末项，因此新草稿使用
  ``0.3.0``；``0.1.0`` 和 ``0.2.0`` 的旧稿只有显式走审核升级动作才转换。
- **零 IO / 零副作用**：本模块只读内存中的只读目录，不读环境变量、路径、
  媒体、数据根或网络；公开错误 details 只含稳定 ``reason``，不回显输入正文。
"""

from __future__ import annotations

import hashlib
import re
from typing import Final

from core.product_types import (
    CopyRules,
    DimensionPolicy,
    DimensionUsage,
    FieldDefinition,
    FieldType,
    MediaRequirements,
    ProductTypeDefinition,
    ProductTypeRegistry,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)
from core.v2.enums import DimensionKey, FieldScope, FieldState
from core.v2.fields import FormalText

from commerce_ops.application.contracts.errors import ConfigurationError

from .category_catalog import INTAKE_CATEGORY_CATALOG
from .contracts import PENDING_PRODUCT_TYPE_KEY

__all__ = [
    "GENERIC_ADAPTER_VERSION",
    "GENERIC_ADAPTER_VERSION_V1",
    "GENERIC_ADAPTER_VERSION_V2",
    "GENERIC_ADAPTER_VERSION_V3",
    "GENERIC_ADAPTER_VERSIONS",
    "GENERIC_LEGACY_ADAPTER_VERSION",
    "GENERIC_FACT_ALIASES",
    "GENERIC_FACT_FIELDS",
    "GENERIC_FACT_FIELD_KEYS",
    "GENERIC_FACT_GROUPS",
    "GENERIC_FACT_PRIMARY_FIELDS",
    "GENERIC_MISSING_FACTS_WARNING",
    "REASON_GENERIC_CATALOG_INVALID",
    "build_generic_definition",
    "build_generic_definition_v1",
    "build_generic_definition_v2",
    "build_generic_definition_v3",
    "build_intake_product_types",
    "generic_product_type_keys",
    "is_generic_product_type",
]

# ---------------------------------------------------------------------------
# 冻结常量（追加/修改须 Codex 审核）
# ---------------------------------------------------------------------------

#: 旧通用兼容 Definition 的受控 adapter 版本。
#:
#: 必须是合法**数值**版本键（product-core ``_VERSION_RE``）：``derive_intake_adapter_rows``
#: 取每个 key 的确定性版本序末项，数值版本保证未来正式 Definition（``1.0.0``）
#: 发布后自动接管。
GENERIC_LEGACY_ADAPTER_VERSION: Final[str] = "0.1.0"

#: 当前通用兼容 Definition 的受控 adapter 版本；新草稿默认使用此版本。
GENERIC_ADAPTER_VERSION: Final[str] = "0.3.0"
GENERIC_ADAPTER_VERSION_V1: Final[str] = GENERIC_LEGACY_ADAPTER_VERSION
GENERIC_ADAPTER_VERSION_V2: Final[str] = "0.2.0"
GENERIC_ADAPTER_VERSION_V3: Final[str] = GENERIC_ADAPTER_VERSION
GENERIC_ADAPTER_VERSIONS: Final[frozenset[str]] = frozenset({
    GENERIC_LEGACY_ADAPTER_VERSION,
    GENERIC_ADAPTER_VERSION_V2,
    GENERIC_ADAPTER_VERSION_V3,
})

#: 通用类目缺失事实的机器 warning code（不阻断 Apply）。
GENERIC_MISSING_FACTS_WARNING: Final[str] = "generic_missing_facts"

#: 通用目录构造违约（catalog 键缺 SKU 代码、SKU 代码冲突、Registry 拒绝等）。
REASON_GENERIC_CATALOG_INVALID: Final[str] = "intake_generic_catalog_invalid"

#: 通用商品事实字段的最大文本长度（与 FormalText 防滥用上限内）。
_GENERIC_FACT_MAX_LENGTH: Final[int] = 2000

# ---------------------------------------------------------------------------
# 可复用商品事实字段（canonical key + 兼容别名）
# ---------------------------------------------------------------------------
#
# 每个规范事实由一个 canonical key 与零个或多个**兼容别名**描述。别名与
# canonical key 声明**同一** FieldDefinition（同名可选 PRODUCT TEXT），使模型
# 或历史草稿使用 ``material`` / ``descripcion`` 等常见写法时不会命中
# ``unknown_field``；缺失事实的统计按 canonical 分组（任一同组 key 以 VALUE
# 出现即视为已提供）。

#: 规范事实规格：(canonical_key, aliases, label_es, label_zh, explanation_zh)。
_GENERIC_FACT_SPECS_V2: Final[
    tuple[tuple[str, tuple[str, ...], str, str, str], ...]
] = (
    (
        "categoria",
        (),
        "Categoría",
        "类别",
        "商品所属的一般类别（es-CL 自然语言即可）；无法确认时写入未知信息。",
    ),
    (
        "estructura",
        (),
        "Estructura",
        "结构",
        "可复用的结构与部件事实（部位、开合、层数、组合方式）；未提供时留空。",
    ),
    (
        "color",
        (),
        "Color",
        "颜色",
        "可见颜色（可含多种颜色或图案）；无法从上下文确认时写入未知信息。",
    ),
    (
        "material_visual",
        ("material",),
        "Material o textura visible",
        "视觉材质/纹理",
        "从图片或描述可判断的材质、纹理或触感（如 algodón、microfibra、suave）；不确定时写入未知信息。",
    ),
    (
        "medidas",
        ("dimensiones",),
        "Medidas",
        "尺寸",
        "可见尺寸、重量或容量（含受控单位，如 30 x 40 cm）；未提供时留空。",
    ),
    (
        "funcion",
        (),
        "Función",
        "功能",
        "商品的用途或功能（如 uso doméstico、decorativo）；未提供时留空。",
    ),
    (
        "logo_texto",
        ("logo",),
        "Logo o texto",
        "Logo/文字",
        "商品上可见的 logo、标语或印字原文（es-CL）；没有则留空。",
    ),
    (
        "embalaje_accesorios",
        ("embalaje", "accesorios"),
        "Embalaje y accesorios",
        "包装附件",
        "包装内容与随附配件（如 incluye 2 unidades）；不确定时写入未知信息。",
    ),
    (
        "parametros_usuario",
        ("parametros",),
        "Parámetros del usuario",
        "用户明确参数",
        "用户在输入中明确要求的参数或约束（如必须包含某部件）；没有则留空。",
    ),
    (
        "informacion_desconocida",
        ("informacion_faltante", "faltantes"),
        "Información desconocida",
        "未知信息",
        "无法从上下文确认的事实（写 faltante/未知，**不要猜测**）。",
    ),
    (
        "hechos_inmutables",
        ("hechos",),
        "Hechos inmutables",
        "不可改变事实",
        "不应被后续编辑改写的事实（品牌、型号、认证等）。",
    ),
    (
        "descripcion_factual",
        ("descripcion",),
        "Descripción factual",
        "事实描述",
        "用 es-CL 事实性改写商品描述（仅重述已知事实，不写营销文案）。",
    ),
)

# Version 0.3 separates explicit composition from visible texture. The old
# material -> material_visual alias remains part of the 0.1/0.2 replay schema.
_GENERIC_FACT_SPECS: Final[
    tuple[tuple[str, tuple[str, ...], str, str, str], ...]
] = tuple(item for item in _GENERIC_FACT_SPECS_V2 if item[0] != "material_visual") + (
    ("material", (), "Material de composición", "成分材质",
     "仅记录用户明确提供的成分/材质构成；不得从图片推断，也不从自由文本猜测拆分。"),
    ("material_visual", (), "Textura visible", "视觉纹理",
     "记录可见纹理或触感；不要据此推断商品成分。"),
)

#: canonical 事实字段 (key, label_es, label_zh, explanation_zh)，顺序固定。
GENERIC_FACT_PRIMARY_FIELDS: Final[tuple[tuple[str, str, str, str], ...]] = tuple(
    (key, label_es, label_zh, explanation_zh)
    for key, _aliases, label_es, label_zh, explanation_zh in _GENERIC_FACT_SPECS
)

#: 兼容别名 → canonical key（Prompt 与测试共用；确定性顺序）。
GENERIC_FACT_ALIASES: Final[tuple[tuple[str, str], ...]] = tuple(
    (alias, key)
    for key, aliases, _label_es, _label_zh, _explanation_zh in _GENERIC_FACT_SPECS
    for alias in aliases
)

#: 通用兼容 Definition 声明的**全部**商品事实字段（canonical + 别名）。
#:
#: 顺序固定（canonical 先、别名随其后）；全部可选、均为 PRODUCT TEXT，缺失
#: 允许 ``UNSET``。字段 key 为 canonical lowercase snake_case（product-core
#: 合同），不随语言变化。别名与 canonical key 声明同一事实，避免模型/历史
#: 草稿使用 ``material`` / ``descripcion`` 等写法时命中 ``unknown_field``。
GENERIC_FACT_FIELDS: Final[tuple[tuple[str, str, str, str], ...]] = (
    *GENERIC_FACT_PRIMARY_FIELDS,
    *tuple(
        (alias, label_es, label_zh, explanation_zh)
        for _key, aliases, label_es, label_zh, explanation_zh
        in _GENERIC_FACT_SPECS
        for alias in aliases
    ),
)

#: canonical 事实分组（第 0 项为 canonical key，其余为兼容别名）。
#:
#: 缺失事实统计按分组判定：任一同组 key 以 VALUE 出现即视为已提供。
GENERIC_FACT_GROUPS: Final[tuple[tuple[str, ...], ...]] = tuple(
    (key, *aliases)
    for key, aliases, _label_es, _label_zh, _explanation_zh in _GENERIC_FACT_SPECS
)

#: 全部声明事实 key（canonical + 别名；确定性集合）。
GENERIC_FACT_FIELD_KEYS: Final[tuple[str, ...]] = tuple(
    key for key, *_ in GENERIC_FACT_FIELDS
)

def _fact_fields_for_specs(
    specs: tuple[tuple[str, tuple[str, ...], str, str, str], ...],
) -> tuple[tuple[str, str, str, str], ...]:
    return tuple(
        (key, label_es, label_zh, explanation_zh)
        for key, aliases, label_es, label_zh, explanation_zh in specs
    ) + tuple(
        (alias, label_es, label_zh, explanation_zh)
        for _key, aliases, label_es, label_zh, explanation_zh in specs
        for alias in aliases
    )


GENERIC_FACT_FIELDS_V2: Final[tuple[tuple[str, str, str, str], ...]] = \
    _fact_fields_for_specs(_GENERIC_FACT_SPECS_V2)

# ---------------------------------------------------------------------------
# 明示的确定性 SKU 品类代码（2–5 位大写 ASCII 字母；全局唯一）
# ---------------------------------------------------------------------------

#: 历史运行时类目 + 通用入口的冻结 SKU 前缀。
#:
#: 与正式内置目录（``leggings``→``CLZ``、``shawl``→``CHL``）不冲突；同一 key
#: 未来发布正式 Definition 时必须复用同一代码（Registry 校验跨版本稳定）。
_GENERIC_SKU_CODES: Final[dict[str, str]] = {
    "alfombras": "ALF",
    "balaclava-baby": "BLB",
    "boys_briefs": "BBI",
    "cleaning-wipes": "CLW",
    "cojin": "COJ",
    "cortina_bano": "CTB",
    "cubre_wc": "CBW",
    "girls_briefs": "GBR",
    "gloves-kids": "GLK",
    "pantalla-touch": "PTT",
    "panuelos-cueca": "PNC",
    "pijamas-mujer-polar": "PMP",
    "poncho": "PON",
    "toalla-y-toallon": "TYT",
    "women_briefs": "WBR",
    PENDING_PRODUCT_TYPE_KEY: "GNR",
}

#: 通用保留入口（``ai-unclassified``）的展示名（es-CL / 中文）。
#:
#: 必须明确是**通用兼容适配器**（可生成、可校验、可 Apply），不得再出现
#: “待补适配器”之类会暗示被阻断的文案。
_GENERIC_ENTRY_NAME_ES: Final[str] = (
    "Clasificación automática (AI, adaptador genérico)"
)
_GENERIC_ENTRY_NAME_ZH: Final[str] = "AI 自动分类（通用兼容适配器，可入库）"

_SKU_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{2,5}$")
_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")


def generic_product_type_keys() -> frozenset[str]:
    """通用兼容适配器覆盖的 product_type_key 集合（历史目录 + 通用入口）。"""
    return frozenset(
        hint.key for hint in INTAKE_CATEGORY_CATALOG
    ) | {PENDING_PRODUCT_TYPE_KEY}


def is_generic_product_type(definition: object) -> bool:
    """是否为本模块构造的通用 Definition（精确匹配 key + 受控版本）。

    ``0.1.0``、``0.2.0`` 和 ``0.3.0`` 都是受控通用版本；这个判定不能把正式定义的
    其它版本误判为 generic。
    """
    return (
        isinstance(definition, ProductTypeDefinition)
        and definition.adapter_version in GENERIC_ADAPTER_VERSIONS
        and definition.product_type_key in generic_product_type_keys()
    )


# ---------------------------------------------------------------------------
# 通用 Definition 构造
# ---------------------------------------------------------------------------


def _generic_field(
    key: str, label_es: str, label_zh: str, explanation_zh: str,
    *,
    scopes: tuple[FieldScope, ...],
) -> FieldDefinition:
    """一个可选 TEXT 事实字段（缺失允许 UNSET）。"""
    return FieldDefinition(
        field_key=key,
        field_type=FieldType.TEXT,
        constraints=TextConstraint(max_length=_GENERIC_FACT_MAX_LENGTH),
        label_es=FormalText(label_es),
        label_zh=label_zh,
        explanation_zh=explanation_zh,
        scope_policies=tuple(
            ScopeFieldPolicy(
                scope=scope,
                required=False,
                allowed_states=frozenset({FieldState.UNSET}),
            )
            for scope in scopes
        ),
    )


def build_generic_definition(
    *,
    product_type_key: str,
    name_es: str,
    name_zh: str,
    sku_category_code: str,
    adapter_version: str = GENERIC_ADAPTER_VERSION,
) -> ProductTypeDefinition:
    """构造受控版本的通用 ``ProductTypeDefinition``（纯内存、确定性）。

    该函数保留为后续调用方的统一入口；显式 ``adapter_version`` 可读取旧
    ``0.1.0`` / ``0.2.0``，省略时构造当前 ``0.3.0``。
    """
    if adapter_version == GENERIC_LEGACY_ADAPTER_VERSION:
        return build_generic_definition_v1(
            product_type_key=product_type_key,
            name_es=name_es,
            name_zh=name_zh,
            sku_category_code=sku_category_code,
        )
    if adapter_version == GENERIC_ADAPTER_VERSION_V2:
        return build_generic_definition_v2(
            product_type_key=product_type_key,
            name_es=name_es,
            name_zh=name_zh,
            sku_category_code=sku_category_code,
        )
    if adapter_version == GENERIC_ADAPTER_VERSION:
        return build_generic_definition_v3(
            product_type_key=product_type_key,
            name_es=name_es,
            name_zh=name_zh,
            sku_category_code=sku_category_code,
        )
    raise ConfigurationError(
        "the intake generic adapter version is invalid",
        details={"reason": REASON_GENERIC_CATALOG_INVALID},
    )


def _build_generic_definition_for_scopes(
    *,
    product_type_key: str,
    name_es: str,
    name_zh: str,
    sku_category_code: str,
    adapter_version: str,
    scopes_for_field: tuple[tuple[str, tuple[FieldScope, ...]], ...],
    fact_fields: tuple[tuple[str, str, str, str], ...],
) -> ProductTypeDefinition:
    """按冻结版本和作用域表构造 Definition。"""
    scopes_by_key = dict(scopes_for_field)
    fields = tuple(
        _generic_field(
            key,
            label_es,
            label_zh,
            explanation_zh,
            scopes=scopes_by_key[key],
        )
        for key, label_es, label_zh, explanation_zh in fact_fields
    )
    return ProductTypeDefinition(
        product_type_key=product_type_key,
        sku_category_code=sku_category_code,
        name_es=FormalText(name_es),
        name_zh=name_zh,
        adapter_version=adapter_version,
        fields=fields,
        dimension_policy=DimensionPolicy(
            color=DimensionUsage.OPTIONAL, size=DimensionUsage.OPTIONAL),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True,
        ),
        copy_rules=CopyRules(description_fields=("descripcion_factual",)),
        media_requirements=MediaRequirements(),
    )


def build_generic_definition_v1(
    *,
    product_type_key: str,
    name_es: str,
    name_zh: str,
    sku_category_code: str,
) -> ProductTypeDefinition:
    """构造历史 ``0.1.0`` Definition；全部事实严格保持 PRODUCT-only。"""
    return _build_generic_definition_for_scopes(
        product_type_key=product_type_key,
        name_es=name_es,
        name_zh=name_zh,
        sku_category_code=sku_category_code,
        adapter_version=GENERIC_LEGACY_ADAPTER_VERSION,
        fact_fields=GENERIC_FACT_FIELDS_V2,
        scopes_for_field=tuple(
            (key, (FieldScope.PRODUCT,))
            for key, *_ in GENERIC_FACT_FIELDS_V2
        ),
    )


def build_generic_definition_v2(
    *,
    product_type_key: str,
    name_es: str,
    name_zh: str,
    sku_category_code: str,
) -> ProductTypeDefinition:
    """构造历史 ``0.2.0`` Definition；事实允许落在产品/款式/变体容器。"""
    return _build_generic_definition_for_scopes(
        product_type_key=product_type_key,
        name_es=name_es,
        name_zh=name_zh,
        sku_category_code=sku_category_code,
        adapter_version=GENERIC_ADAPTER_VERSION_V2,
        fact_fields=GENERIC_FACT_FIELDS_V2,
        scopes_for_field=tuple(
            (
                key,
                (FieldScope.PRODUCT,)
                if key == "categoria"
                else (FieldScope.PRODUCT, FieldScope.STYLE, FieldScope.VARIANT),
            )
            for key, *_ in GENERIC_FACT_FIELDS_V2
        ),
    )


def build_generic_definition_v3(
    *, product_type_key: str, name_es: str, name_zh: str, sku_category_code: str,
) -> ProductTypeDefinition:
    """构造当前 ``0.3.0`` Definition；成分与视觉纹理分开保存。"""
    return _build_generic_definition_for_scopes(
        product_type_key=product_type_key,
        name_es=name_es,
        name_zh=name_zh,
        sku_category_code=sku_category_code,
        adapter_version=GENERIC_ADAPTER_VERSION,
        fact_fields=GENERIC_FACT_FIELDS,
        scopes_for_field=tuple(
            (key, (FieldScope.PRODUCT,) if key == "categoria" else
             (FieldScope.PRODUCT, FieldScope.STYLE, FieldScope.VARIANT))
            for key, *_ in GENERIC_FACT_FIELDS
        ),
    )


# ---------------------------------------------------------------------------
# 运行时目录：正式内置定义 + 通用兼容定义（精确 Registry）
# ---------------------------------------------------------------------------


def build_intake_product_types(builtin: object) -> ProductTypeRegistry:
    """把正式内置目录与通用兼容定义合并为**同一**精确 ``ProductTypeRegistry``。

    - ``builtin`` 必须为 exact ``ProductTypeRegistry``（否则稳定
      ``ConfigurationError``，reason ``intake_generic_catalog_invalid``）；其全部
      ``(key, version)`` 定义**原样保留**（不静默丢弃、不覆盖）。
    - 只为 ``INTAKE_CATEGORY_CATALOG`` 中**尚未**有正式定义的历史类目与
      ``PENDING_PRODUCT_TYPE_KEY`` 追加 ``0.1.0`` / ``0.2.0`` / ``0.3.0`` 通用 Definition；
      已有正式定义的 key（如 ``leggings`` / ``shawl``）绝不追加通用版本。
    - SKU 品类代码来自冻结显式表（未知 key 确定性推导兜底），并在构造前检查
      与正式目录及彼此的唯一性；任何冲突 / 非法 → 稳定 ``ConfigurationError``。
    """
    if type(builtin) is not ProductTypeRegistry:
        raise ConfigurationError(
            "the intake product type catalog is invalid",
            details={"reason": REASON_GENERIC_CATALOG_INVALID},
        )
    definitions: list[ProductTypeDefinition] = []
    taken_codes: set[str] = set()
    try:
        for key in builtin.type_keys():
            for version in builtin.versions(key):
                definition = builtin.require(key, version)
                definitions.append(definition)
                taken_codes.add(definition.sku_category_code)
    except ConfigurationError:
        raise
    except Exception:  # noqa: BLE001 - 权威目录任何失败统一 fail-closed
        raise ConfigurationError(
            "the intake product type catalog is invalid",
            details={"reason": REASON_GENERIC_CATALOG_INVALID},
        ) from None

    existing_keys = set(builtin.type_keys())
    catalog_hints = tuple(INTAKE_CATEGORY_CATALOG)
    for hint in catalog_hints:
        if hint.key in existing_keys:
            continue
        code = _sku_code_for(hint.key, taken_codes)
        taken_codes.add(code)
        for version in (GENERIC_LEGACY_ADAPTER_VERSION, GENERIC_ADAPTER_VERSION_V2,
                        GENERIC_ADAPTER_VERSION):
            definitions.append(build_generic_definition(
                product_type_key=hint.key,
                name_es=hint.label_es,
                name_zh=hint.label_zh,
                sku_category_code=code,
                adapter_version=version,
            ))
    if PENDING_PRODUCT_TYPE_KEY not in existing_keys:
        code = _sku_code_for(PENDING_PRODUCT_TYPE_KEY, taken_codes)
        taken_codes.add(code)
        for version in (GENERIC_LEGACY_ADAPTER_VERSION, GENERIC_ADAPTER_VERSION_V2,
                        GENERIC_ADAPTER_VERSION):
            definitions.append(build_generic_definition(
                product_type_key=PENDING_PRODUCT_TYPE_KEY,
                name_es=_GENERIC_ENTRY_NAME_ES,
                name_zh=_GENERIC_ENTRY_NAME_ZH,
                sku_category_code=code,
                adapter_version=version,
            ))

    try:
        return ProductTypeRegistry(tuple(definitions))
    except ConfigurationError:
        raise
    except Exception:  # noqa: BLE001 - 合并目录任何失败统一 fail-closed
        raise ConfigurationError(
            "the intake product type catalog is invalid",
            details={"reason": REASON_GENERIC_CATALOG_INVALID},
        ) from None


# ---------------------------------------------------------------------------
# SKU 品类代码（确定性）
# ---------------------------------------------------------------------------


def _sku_code_for(key: str, taken: set[str]) -> str:
    """key → 唯一 2–5 位大写 ASCII SKU 品类代码。

    优先冻结显式表；未知 key 用确定性推导（词首缩写 → 前缀字母 → 固定域
    SHA-256 兜底）。任何代码与 ``taken`` 冲突 → 稳定 ``ConfigurationError``
    （绝不静默改码/截断）。
    """
    explicit = _GENERIC_SKU_CODES.get(key)
    code = explicit if explicit is not None else _derive_sku_code(key, taken)
    if _SKU_CODE_RE.fullmatch(code) is None or code in taken:
        raise ConfigurationError(
            "the intake product type catalog is invalid",
            details={"reason": REASON_GENERIC_CATALOG_INVALID},
        )
    return code


def _derive_sku_code(key: str, taken: set[str]) -> str:
    """从 product_type_key 确定性推导 SKU 品类代码（未知 key 兜底）。"""
    letters = "".join(ch.upper() for ch in key if "a" <= ch <= "z")
    initials = "".join(
        segment[0].upper()
        for segment in _SEGMENT_RE.split(key.lower())
        if segment
    )
    candidates: list[str] = []
    if len(initials) >= 2:
        candidates.append(initials[:5])
    for length in (3, 4, 5):
        if len(letters) >= length:
            candidates.append(letters[:length])
    if len(letters) >= 2:
        candidates.append(letters[:2])
    for candidate in candidates:
        if _SKU_CODE_RE.fullmatch(candidate) is not None \
                and candidate not in taken:
            return candidate
    # 固定域 SHA-256 的确定性字母兜底（未知 key 防御；正常目录不可达）。
    digest = hashlib.sha256(
        f"commerce-ops/intake/generic-sku-code/v1/{key}".encode("utf-8")
    ).digest()
    for offset in range(len(digest) - 2):
        candidate = "".join(
            chr(ord("A") + (byte % 26)) for byte in digest[offset:offset + 3]
        )
        if candidate not in taken:
            return candidate
    raise ConfigurationError(
        "the intake product type catalog is invalid",
        details={"reason": REASON_GENERIC_CATALOG_INVALID},
    )
