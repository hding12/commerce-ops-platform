"""入库 AI 初始品类目录（只读、渠道无关）。

目录来自现有 ``product-core/src/runtime/product_types`` 的历史品类配置，
这里只保留用于 AI 分类和人工确认的公开标签。运行时由
``generic_adapter`` 将尚未有正式 V2 Definition 的条目合并为通用兼容
Product Type；本目录本身仍不是 V2 Product Type Registry，不携带渠道类目 ID。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass

__all__ = [
    "IntakeCategoryHint",
    "INTAKE_CATEGORY_CATALOG",
    "category_catalog_public",
]


@dataclass(frozen=True, slots=True)
class IntakeCategoryHint:
    """一个供 AI 分类和页面展示的历史品类提示。"""

    key: str
    label_es: str
    label_zh: str


# 该列表与 product-core/tool-src/src/runtime/product_types/*.json 的 product_type
# 和 labels（es-CL / zh-CN）保持一致；排序固定，避免页面和 Prompt 漂移。
INTAKE_CATEGORY_CATALOG: tuple[IntakeCategoryHint, ...] = (
    IntakeCategoryHint("alfombras", "ALFOMBRA LIMPIA PIE", "地垫"),
    IntakeCategoryHint("balaclava-baby", "gorros pasamontaña", "儿童仿羊绒蒙面帽"),
    IntakeCategoryHint("boys_briefs", "boxer niño", "男童平角内裤"),
    IntakeCategoryHint("cleaning-wipes", "Toallitas Limpiadoras", "清洁湿巾"),
    IntakeCategoryHint("cojin", "Cojín", "坐垫"),
    IntakeCategoryHint("cortina_bano", "Cortina de Baño", "浴帘"),
    IntakeCategoryHint("cubre_wc", "Cubre WC", "马桶垫三件套"),
    IntakeCategoryHint("girls_briefs", "calzón niña", "女童三角内裤"),
    IntakeCategoryHint("gloves-kids", "guantes", "儿童手套"),
    IntakeCategoryHint("leggings", "calza", "打底裤"),
    IntakeCategoryHint("pantalla-touch", "Pantalla Táctil Interactiva", "触摸屏电视"),
    IntakeCategoryHint("panuelos-cueca", "Pañuelo Cueca", "智利Cueca舞手帕三件套"),
    IntakeCategoryHint("pijamas-mujer-polar", "Conjunto Pijama", "女款摇粒绒睡衣套装"),
    IntakeCategoryHint("poncho", "poncho nacional", "民族披风"),
    IntakeCategoryHint("shawl", "chal", "披肩"),
    IntakeCategoryHint("toalla-y-toallon", "JUEGO DE TOALLA BAÑO", "浴巾套巾俩件套"),
    IntakeCategoryHint("women_briefs", "calzón mujer", "女士三角内裤"),
)


def category_catalog_public(
    registered_keys: Iterable[str] = (),
) -> tuple[dict[str, object], ...]:
    """返回安全的公开目录，并标记当前是否已有正式 Adapter。"""

    registered = frozenset(
        value for value in registered_keys if isinstance(value, str) and value
    )
    return tuple(
        {
            **asdict(item),
            "adapter_available": item.key in registered,
        }
        for item in INTAKE_CATEGORY_CATALOG
    )
