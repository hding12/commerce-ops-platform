"""入库 AI 初始品类目录（只读、渠道无关）。

目录来自现有 ``product-core/src/runtime/product_types`` 的历史品类配置，
这里只保留用于 AI 分类和人工确认的公开标签。运行时由
``generic_adapter`` 将尚未有正式 V2 Definition 的条目合并为通用兼容
Product Type；本目录本身仍不是 V2 Product Type Registry，不携带渠道类目 ID。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
import unicodedata

__all__ = [
    "IntakeCategoryHint",
    "ProductTypeCandidateMatch",
    "INTAKE_CATEGORY_CATALOG",
    "resolve_product_type_candidate",
    "category_aliases_public",
    "category_catalog_public",
]


@dataclass(frozen=True, slots=True)
class IntakeCategoryHint:
    """一个供 AI 分类和页面展示的历史品类提示。"""

    key: str
    label_es: str
    label_zh: str


@dataclass(frozen=True, slots=True)
class ProductTypeCandidateMatch:
    """VLM 候选解析结果；不携带渠道 category id。"""

    candidate: str
    key: str | None
    label_es: str | None
    status: str
    reason: str


# 只允许这里声明的别名参与自动解析。候选仍原样持久化，key 才是规范身份。
_CONTROLLED_ALIASES: dict[str, tuple[str, ...]] = {
    "alfombra": ("alfombras",),
    "tapete": ("alfombras",),
    "felpudo": ("alfombras",),
    "balaclava": ("balaclava-baby",),
    "pasamontana": ("balaclava-baby",),
    "pasamontana-bebe": ("balaclava-baby",),
    "cojines": ("cojin",),
    "cortinas-bano": ("cortina_bano",),
    "toallas": ("toalla-y-toallon",),
    "toallon": ("toalla-y-toallon",),
    "pijama": ("pijamas-mujer-polar",),
}


def _candidate_token(value: object) -> str:
    if not isinstance(value, str):
        return ""
    # 候选已由 ProposalDraft 做 machine token 校验；这里只统一西语重音，
    # 方便 alias lookup，不改变持久化的原始 candidate。
    folded = unicodedata.normalize("NFKD", value.strip().lower())
    return "".join(ch for ch in folded if not unicodedata.combining(ch))


def resolve_product_type_candidate(candidate: object) -> ProductTypeCandidateMatch:
    """将 VLM 候选解析为受控 catalog key，未知/歧义保持未分类。"""
    original = candidate if isinstance(candidate, str) else ""
    token = _candidate_token(candidate)
    by_key = {item.key: item for item in INTAKE_CATEGORY_CATALOG}
    if token in by_key:
        item = by_key[token]
        return ProductTypeCandidateMatch(
            original, item.key, item.label_es, "matched", "exact_registry_key")
    targets = _CONTROLLED_ALIASES.get(token, ())
    if len(targets) == 1 and targets[0] in by_key:
        item = by_key[targets[0]]
        return ProductTypeCandidateMatch(
            original, item.key, item.label_es, "matched", "controlled_alias")
    if len(targets) > 1:
        return ProductTypeCandidateMatch(
            original, None, None, "ambiguous", "ambiguous_controlled_alias")
    return ProductTypeCandidateMatch(
        original, None, None, "unknown", "unknown_candidate")


def category_aliases_public() -> tuple[tuple[str, str], ...]:
    """返回 Prompt 可用的受控 alias 行，不暴露任何渠道标识。"""
    return tuple(
        (alias, targets[0])
        for alias, targets in sorted(_CONTROLLED_ALIASES.items())
        if len(targets) == 1
    )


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
