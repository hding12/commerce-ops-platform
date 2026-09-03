from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from runtime.config_loader import load_dictionary


@dataclass
class NormalizedValue:
    raw_value: Any
    normalized_code: str | None
    normalization_status: str


@lru_cache(maxsize=1)
def _dictionary_index() -> dict[str, dict[str, str]]:
    names = [
        "sale_formats",
        "product_forms",
        "colors",
        "patterns",
        "shapes",
        "materials",
        "genders",
        "season_usages",
        "size_schemes",
        "thermal_hints",
    ]
    index: dict[str, dict[str, str]] = {}
    for name in names:
        mapping: dict[str, str] = {}
        for entry in load_dictionary(name):
            code = entry["code"]
            for alias in entry.get("aliases", []):
                mapping[str(alias).strip().lower()] = code
            labels = entry.get("labels", {})
            for label_values in labels.values():
                for value in label_values:
                    mapping[str(value).strip().lower()] = code
        index[name] = mapping
    return index


def normalize_value(dictionary_name: str, raw_value: Any) -> NormalizedValue:
    if raw_value is None:
        return NormalizedValue(
            raw_value=raw_value,
            normalized_code=None,
            normalization_status="missing",
        )
    if isinstance(raw_value, bool):
        return NormalizedValue(
            raw_value=raw_value,
            normalized_code=str(raw_value).lower(),
            normalization_status="passthrough",
        )
    # 2026-05-09: 新增列表支持。原代码只处理标量值，当 hard_facts 中的
    #   color_or_colors 为列表（如 ["darkred","gray","pink"]）时，
    #   str(list) 变成整体字符串 "['darkred', 'gray', 'pink']"，
    #   字典查找必定失败。逐个元素查字典，全匹配则拼接为
    #   "dark_red,gray,pink" 返回 mapped 状态。
    if isinstance(raw_value, list):
        codes = []
        for item in raw_value:
            item_text = str(item).strip().lower()
            item_code = _dictionary_index().get(dictionary_name, {}).get(item_text)
            if item_code:
                codes.append(item_code)
            else:
                codes.append(None)
        if codes and all(c is not None for c in codes):
            return NormalizedValue(
                raw_value=raw_value,
                normalized_code=",".join(codes),
                normalization_status="mapped",
            )
        return NormalizedValue(
            raw_value=raw_value,
            normalized_code=None,
            normalization_status="unmapped",
        )
    text = str(raw_value).strip()
    if not text:
        return NormalizedValue(
            raw_value=raw_value,
            normalized_code=None,
            normalization_status="missing",
        )
    code = _dictionary_index().get(dictionary_name, {}).get(text.lower())
    if code:
        if dictionary_name == "thermal_hints":
            bool_code = code == "true"
            return NormalizedValue(
                raw_value=raw_value,
                normalized_code=bool_code,
                normalization_status="mapped",
            )
        return NormalizedValue(
            raw_value=raw_value,
            normalized_code=code,
            normalization_status="mapped",
        )
    return NormalizedValue(
        raw_value=raw_value,
        normalized_code=None,
        normalization_status="unmapped",
    )
