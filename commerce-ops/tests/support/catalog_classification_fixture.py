"""分类 UI 的合成 API fixture。

只包含无业务意义的稳定样例，可在后端分类服务接入 TestClient 后作为响应播种；不
读取正式数据根、Product JSON、图片或凭证，也不复制任何生产 repository 实现。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

__all__ = ["SyntheticClassificationFixture", "build_classification_fixture"]


_CATEGORIES = [
    {"category_id": "home-textiles", "parent_id": None, "label": "家居家纺", "sort_order": 0},
    {"category_id": "floor-mats", "parent_id": "home-textiles", "label": "地垫", "sort_order": 1},
    {"category_id": "underwear-socks", "parent_id": None, "label": "内衣与袜子", "sort_order": 2},
    {"category_id": "kids-underwear", "parent_id": "underwear-socks", "label": "儿童内衣", "sort_order": 3},
    {"category_id": "boys-underpants", "parent_id": "kids-underwear", "label": "男童内裤", "sort_order": 4},
    {"category_id": "clothing", "parent_id": None, "label": "服装", "sort_order": 5},
    {"category_id": "women-clothing", "parent_id": "clothing", "label": "女士服装", "sort_order": 6},
    {"category_id": "women-camisoles", "parent_id": "women-clothing", "label": "吊带衫", "sort_order": 7},
]


def _item(product_key: str, category_id: str | None, path: list[str], source: str = "manual") -> dict[str, Any]:
    return {
        "product_key": product_key,
        "category_id": category_id,
        "category_path": path,
        "classification_source": source,
        "classification_version": 1 if source != "unclassified" else 0,
        "needs_refinement": source == "suggested",
    }


@dataclass
class SyntheticClassificationFixture:
    taxonomy_version: int = 1
    categories: list[dict[str, Any]] = field(default_factory=lambda: deepcopy(_CATEGORIES))
    items: list[dict[str, Any]] = field(default_factory=lambda: [
        _item("synthetic-mat", "floor-mats", ["home-textiles", "floor-mats"]),
        _item("synthetic-camisole", "women-camisoles", ["clothing", "women-clothing", "women-camisoles"], "suggested"),
        _item("synthetic-unknown", None, [], "unclassified"),
    ])

    def get_payload(self, *, can_write: bool = True, can_manage: bool = False) -> dict[str, Any]:
        return {"data": {"taxonomy_version": self.taxonomy_version, "categories": deepcopy(self.categories), "items": deepcopy(self.items), "can_write": can_write, "can_manage": can_manage}}

    def apply(self, updates: list[dict[str, Any]]) -> dict[str, Any]:
        by_key = {item["product_key"]: item for item in self.items}
        for update in updates:
            item = by_key[update["product_key"]]
            item["category_id"] = update.get("category_id")
            item["category_path"] = self._path(item["category_id"]) if item["category_id"] else []
            item["classification_source"] = "manual"
            item["classification_version"] += 1
        self.items = list(by_key.values())
        return {"data": {"items": deepcopy(self.items), "replayed": False}}

    def _path(self, category_id: str | None):
        by_id = {item["category_id"]: item for item in self.categories}
        path: list[str] = []
        current = category_id
        while current and current in by_id and current not in path:
            path.insert(0, current)
            current = by_id[current]["parent_id"]
        return path


def build_classification_fixture() -> SyntheticClassificationFixture:
    """返回一个独立 fixture；调用方可把 ``get_payload`` 接到真实 TestClient。"""
    return SyntheticClassificationFixture()
