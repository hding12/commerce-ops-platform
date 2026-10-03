"""Pure taxonomy rules for the catalogue navigation.

The navigation taxonomy is deliberately independent of Product revisions.  This module
contains only immutable values and deterministic validation/suggestion helpers; SQLite
and HTTP concerns belong to the commerce-ops composition root.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Iterable

_TOKEN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_MAX_DEPTH: Final[int] = 3


@dataclass(frozen=True, slots=True)
class TaxonomyNode:
    category_id: str
    parent_id: str | None
    label: str
    sort_order: int

    def __post_init__(self) -> None:
        if not isinstance(self.category_id, str) or _TOKEN.fullmatch(self.category_id) is None:
            raise ValueError("category_id must be a stable lowercase token")
        if self.parent_id is not None and (not isinstance(self.parent_id, str) or _TOKEN.fullmatch(self.parent_id) is None):
            raise ValueError("parent_id must be a stable lowercase token or None")
        if self.parent_id == self.category_id:
            raise ValueError("a category cannot parent itself")
        if not isinstance(self.label, str) or not self.label.strip() or len(self.label.strip()) > 120:
            raise ValueError("label must be a non-empty short string")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in self.label):
            raise ValueError("label contains a control character")
        if isinstance(self.sort_order, bool) or not isinstance(self.sort_order, int) or self.sort_order < 0:
            raise ValueError("sort_order must be a non-negative integer")
        object.__setattr__(self, "label", self.label.strip())


class TaxonomyTree:
    """Validated immutable taxonomy tree with stable paths and conservative suggestions."""

    __slots__ = ("_nodes", "_paths", "_children")

    def __init__(self, nodes: Iterable[TaxonomyNode]) -> None:
        values = tuple(nodes)
        by_id: dict[str, TaxonomyNode] = {}
        for node in values:
            if not isinstance(node, TaxonomyNode) or node.category_id in by_id:
                raise ValueError("category IDs must be unique")
            by_id[node.category_id] = node
        children: dict[str | None, list[TaxonomyNode]] = {}
        for node in values:
            if node.parent_id not in by_id and node.parent_id is not None:
                raise ValueError("category parent does not exist")
            children.setdefault(node.parent_id, []).append(node)
        for siblings in children.values():
            labels = [item.label.casefold() for item in siblings]
            if len(labels) != len(set(labels)):
                raise ValueError("sibling category labels must be unique")
            siblings.sort(key=lambda item: (item.sort_order, item.category_id))
        paths: dict[str, tuple[str, ...]] = {}
        for node in values:
            path: list[str] = []
            current: TaxonomyNode | None = node
            while current is not None:
                if current.category_id in path:
                    raise ValueError("taxonomy contains a cycle")
                path.append(current.category_id)
                current = by_id.get(current.parent_id) if current.parent_id is not None else None
            path.reverse()
            if len(path) > _MAX_DEPTH:
                raise ValueError("taxonomy depth must not exceed three levels")
            paths[node.category_id] = tuple(path)
        self._nodes = MappingProxyType(dict(by_id))
        self._paths = MappingProxyType(paths)
        self._children = MappingProxyType({key: tuple(value) for key, value in children.items()})

    @property
    def nodes(self) -> tuple[TaxonomyNode, ...]:
        return tuple(sorted(self._nodes.values(), key=lambda item: (item.sort_order, item.category_id)))

    def get(self, category_id: str) -> TaxonomyNode | None:
        return self._nodes.get(category_id)

    def path(self, category_id: str) -> tuple[str, ...]:
        if category_id not in self._paths:
            raise KeyError(category_id)
        return self._paths[category_id]

    def validate_candidate(self, node: TaxonomyNode) -> None:
        """Validate an insert/update against this tree without mutating it."""
        candidates = [item for item in self.nodes if item.category_id != node.category_id]
        candidates.append(node)
        TaxonomyTree(candidates)


# Frozen initial navigation tree.  Keep this list in sync with the approved migration
# seed; it is duplicated here so the domain package has no runtime plans-file dependency.
SEED_NODES: Final[tuple[TaxonomyNode, ...]] = tuple(
    TaxonomyNode(*row)
    for row in (
        ("home-textiles", None, "家居家纺", 0), ("floor-mats", "home-textiles", "地垫", 1),
        ("underwear-socks", None, "内衣与袜子", 2), ("kids-underwear", "underwear-socks", "儿童内衣", 3),
        ("boys-underpants", "kids-underwear", "男童内裤", 4), ("adult-underwear", "underwear-socks", "成人内衣", 5),
        ("men-underpants", "adult-underwear", "男士内裤", 6), ("baby-socks", "underwear-socks", "婴儿袜", 7),
        ("women-underpants", "adult-underwear", "女士内裤", 8), ("clothing", None, "服装", 9),
        ("women-clothing", "clothing", "女士服装", 10), ("women-camisoles", "women-clothing", "吊带衫", 11),
        ("cleaning", None, "清洁用品", 12), ("cleaning-wipes", "cleaning", "清洁湿巾", 13),
        ("cushions-covers", "home-textiles", "坐垫与抱枕", 14), ("seat-cushions", "cushions-covers", "坐垫", 15),
        ("bathroom-textiles", "home-textiles", "卫浴用品", 16), ("shower-curtains", "bathroom-textiles", "浴帘", 17),
        ("bathroom-sets", "bathroom-textiles", "卫浴三件套", 18), ("cushion-covers", "cushions-covers", "抱枕套", 19),
        ("girls-underpants", "kids-underwear", "女童内裤", 20), ("hats-accessories", None, "帽子与配饰", 21),
        ("hats", "hats-accessories", "帽子", 22), ("adult-sun-hats", "hats", "成人遮阳帽", 23),
        ("towels", "home-textiles", "毛巾与浴巾", 24), ("towel-sets", "towels", "毛巾套装", 25),
        ("women-trousers", "women-clothing", "长裤与打底裤", 26), ("luggage-travel", None, "箱包出行", 27),
        ("rolling-luggage", "luggage-travel", "拉杆行李箱", 28), ("electronics", None, "数码设备", 29),
        ("touchscreen-displays", "electronics", "触控显示设备", 30), ("dance-handkerchiefs", "hats-accessories", "舞蹈手帕", 31),
        ("women-pajamas", "women-clothing", "睡衣套装", 32), ("men-clothing", "clothing", "男士服装", 33),
        ("men-ponchos", "men-clothing", "斗篷", 34), ("shawls", "hats-accessories", "披肩", 35),
        ("women-shorts", "women-clothing", "短裤", 36), ("girls-sun-hats", "hats", "女童遮阳帽", 37),
        ("cowboy-hats", "hats", "牛仔帽", 38), ("sports-bras", "adult-underwear", "运动内衣", 39),
        ("beach-towels", "towels", "沙滩巾", 40), ("kids-clothing", "clothing", "童装", 41),
        ("girls-cropped-tops", "kids-clothing", "女童短背心", 42),
    )
)
DEFAULT_TAXONOMY: Final[TaxonomyTree] = TaxonomyTree(SEED_NODES)


@dataclass(frozen=True, slots=True)
class ClassificationSuggestion:
    category_id: str | None
    category_path: tuple[str, ...]
    needs_refinement: bool


def suggest_category(name: str, product_type_key: str | None = None, *, tree: TaxonomyTree = DEFAULT_TAXONOMY) -> ClassificationSuggestion:
    """Suggest only from explicit product-name/type signals; unknowns stay unclassified."""
    if not isinstance(name, str):
        raise ValueError("name must be a string")
    def fold(value: str) -> str:
        normalized = unicodedata.normalize("NFKD", value.casefold())
        return " ".join("".join(ch for ch in normalized if unicodedata.category(ch) != "Mn").split())
    text = fold(name.strip())
    type_text = fold(product_type_key.strip()) if isinstance(product_type_key, str) else ""
    signal = f"{text} {type_text}"
    def has(*terms: str) -> bool:
        return any(_match(signal, term) for term in terms)
    def has_name(*terms: str) -> bool:
        return any(_match(text, term) for term in terms)

    def _match(haystack: str, term: str) -> bool:
        normalized = fold(term)
        if any("\u4e00" <= ch <= "\u9fff" for ch in normalized):
            return normalized in haystack
        return re.search(r"(?<![a-z0-9])" + re.escape(normalized) + r"(?![a-z0-9])", haystack) is not None

    # First establish the physical product kind, then use an explicit audience signal.
    # A product type token alone is intentionally never enough to infer children/gender.
    item_underwear = has("内裤", "underpant", "underwear", "brief", "briefs", "panties", "calzón", "calzon", "braga", "bóxer", "boxer", "boxers")
    child_girl = has_name("女童", "girls", "girl", "niña", "nina")
    child_boy = has_name("男童", "boys", "boy", "niño", "nino")
    adult_woman = has_name("女士", "women", "woman", "mujer")
    adult_man = has_name("男士", "men", "man", "hombre")
    if item_underwear and child_girl and not child_boy:
        return ClassificationSuggestion("girls-underpants", tree.path("girls-underpants"), False)
    if item_underwear and child_boy and not child_girl:
        return ClassificationSuggestion("boys-underpants", tree.path("boys-underpants"), False)
    if item_underwear and adult_woman and not adult_man:
        return ClassificationSuggestion("women-underpants", tree.path("women-underpants"), False)
    if item_underwear and adult_man and not adult_woman:
        return ClassificationSuggestion("men-underpants", tree.path("men-underpants"), False)
    if has("吊带", "camisole", "camisola") and adult_woman:
        return ClassificationSuggestion("women-camisoles", tree.path("women-camisoles"), False)
    if has("抱枕套", "cushion cover", "funda de cojín", "funda de cojin"):
        return ClassificationSuggestion("cushion-covers", tree.path("cushion-covers"), False)
    if has("湿巾", "cleaning wipe", "toallita", "toallitas") and has("清洁", "clean", "limpiadora", "limpiadoras"):
        return ClassificationSuggestion("cleaning-wipes", tree.path("cleaning-wipes"), False)
    if has("清洁湿巾", "cleaning wipe", "toallita limpiadora"):
        return ClassificationSuggestion("cleaning-wipes", tree.path("cleaning-wipes"), False)
    if has("地垫", "floor mat", "felpudo"):
        return ClassificationSuggestion("floor-mats", tree.path("floor-mats"), False)
    if has("浴帘", "shower curtain", "cortina baño", "cortina bano"):
        return ClassificationSuggestion("shower-curtains", tree.path("shower-curtains"), False)
    if has("毛巾套装", "towel set", "juego toallas"):
        return ClassificationSuggestion("towel-sets", tree.path("towel-sets"), False)
    if has("沙滩巾", "beach towel", "toalla playa"):
        return ClassificationSuggestion("beach-towels", tree.path("beach-towels"), False)
    if (has("睡衣") and adult_woman) or has("women pajama", "pijama mujer"):
        return ClassificationSuggestion("women-pajamas", tree.path("women-pajamas"), True)
    if has("斗篷", "poncho") and adult_man:
        return ClassificationSuggestion("men-ponchos", tree.path("men-ponchos"), False)
    if has("披肩", "shawl", "chal"):
        return ClassificationSuggestion("shawls", tree.path("shawls"), False)
    if has("运动内衣", "sports bra", "sujetador deportivo"):
        return ClassificationSuggestion("sports-bras", tree.path("sports-bras"), False)
    if has("触控", "touchscreen", "pantalla táctil", "pantalla tactil"):
        return ClassificationSuggestion("touchscreen-displays", tree.path("touchscreen-displays"), False)
    if has("舞蹈手帕", "dance handkerchief", "pañuelo baile", "panuelo baile"):
        return ClassificationSuggestion("dance-handkerchiefs", tree.path("dance-handkerchiefs"), False)
    if has("拉杆行李", "rolling luggage", "maleta"):
        return ClassificationSuggestion("rolling-luggage", tree.path("rolling-luggage"), False)
    # Contradictory explicit product kinds remain unresolved.
    explicit_kinds = sum(bool(has(*terms)) for terms in (("zapato", "zapatos", "shoe", "shoes", "鞋"), ("帽", "hat", "hats", "sombrero", "gorro"), ("抱枕", "cushion", "cojín", "cojin")))
    if explicit_kinds > 1:
        return ClassificationSuggestion(None, (), True)
    for category_id, needles in (("hats", ("帽", "hat", "sombrero", "gorro")), ("towels", ("毛巾", "towel", "toalla")), ("clothing", ("服装", "clothing", "ropa")), ("home-textiles", ("家居", "textile", "hogar"))):
        if any(needle in signal for needle in needles):
            return ClassificationSuggestion(category_id, tree.path(category_id), True)
    return ClassificationSuggestion(None, (), True)


__all__ = ["ClassificationSuggestion", "DEFAULT_TAXONOMY", "SEED_NODES", "TaxonomyNode", "TaxonomyTree", "suggest_category"]
