"""Read canonical inventory variants from catalog_model v2."""

from __future__ import annotations

from collections.abc import Mapping as MappingABC
from typing import Mapping, NoReturn

from .models import CanonicalVariant, InventoryError


_INVALID_REQUEST_MESSAGE = "标准变体请求无效"


def read_canonical_variants(
    product: Mapping[str, object],
) -> tuple[CanonicalVariant, ...]:
    """Read canonical variants from ``product.catalog_model`` in list order."""
    _require_mapping(product, "product", "product")

    product_key = _read_non_empty_string(product, "product_key", "product.product_key")
    catalog_model = _read_mapping(
        product,
        "catalog_model",
        "product.catalog_model",
    )

    schema_version = _read_required(
        catalog_model,
        "schema_version",
        "product.catalog_model.schema_version",
    )
    if type(schema_version) is not str or schema_version != "2":
        _invalid_request(
            "schema_version",
            "product.catalog_model.schema_version",
            "schema_version 必须为字符串 2",
        )

    if "product_key" in catalog_model:
        catalog_product_key = catalog_model["product_key"]
        if not isinstance(catalog_product_key, str):
            _invalid_request(
                "catalog_model.product_key",
                "product.catalog_model.product_key",
                "product_key 必须为字符串",
            )
        if catalog_product_key.strip() and catalog_product_key != product_key:
            _invalid_request(
                "catalog_model.product_key",
                "product.catalog_model.product_key",
                "product_key 必须与顶层 product_key 一致",
            )

    styles = _read_list(
        catalog_model,
        "styles",
        "product.catalog_model.styles",
    )
    seen_style_keys: set[str] = set()
    seen_identities: set[tuple[str, str, str]] = set()
    variants: list[CanonicalVariant] = []

    for style_index, raw_style in enumerate(styles):
        style_path = f"product.catalog_model.styles[{style_index}]"
        style = _require_node_mapping(raw_style, "style", style_path)
        style_key = _read_non_empty_string(style, "style_key", f"{style_path}.style_key")
        if style_key in seen_style_keys:
            _invalid_request(
                "style_key",
                f"{style_path}.style_key",
                "style_key 不能重复",
            )
        seen_style_keys.add(style_key)

        style_label = _read_label(
            style,
            "style_label",
            style_key,
            f"{style_path}.style_label",
        )
        style_sort_order = _read_sort_order(
            style,
            style_index,
            f"{style_path}.sort_order",
        )
        colors = _read_list(style, "colors", f"{style_path}.colors")
        seen_color_keys: set[str] = set()

        for color_index, raw_color in enumerate(colors):
            color_path = f"{style_path}.colors[{color_index}]"
            color = _require_node_mapping(raw_color, "color", color_path)
            color_key = _read_non_empty_string(
                color,
                "color_key",
                f"{color_path}.color_key",
            )
            if color_key in seen_color_keys:
                _invalid_request(
                    "color_key",
                    f"{color_path}.color_key",
                    "同一 style 下 color_key 不能重复",
                )
            seen_color_keys.add(color_key)

            color_label = _read_label(
                color,
                "color_label",
                color_key,
                f"{color_path}.color_label",
            )
            color_sort_order = _read_sort_order(
                color,
                color_index,
                f"{color_path}.sort_order",
            )
            sizes = _read_list(color, "sizes", f"{color_path}.sizes")

            for size_index, raw_size in enumerate(sizes):
                size_path = f"{color_path}.sizes[{size_index}]"
                size = _require_node_mapping(raw_size, "size", size_path)
                size_key = _read_non_empty_string(
                    size,
                    "size_key",
                    f"{size_path}.size_key",
                )
                variant_key = _read_non_empty_string(
                    size,
                    "variant_key",
                    f"{size_path}.variant_key",
                )

                identity = (product_key, style_key, variant_key)
                if identity in seen_identities:
                    _invalid_request(
                        "variant_key",
                        f"{size_path}.variant_key",
                        "canonical variant identity 不能重复",
                    )
                seen_identities.add(identity)

                size_label = _read_label(
                    size,
                    "size_label",
                    size_key,
                    f"{size_path}.size_label",
                )
                variant_sort_order = _read_sort_order(
                    size,
                    size_index,
                    f"{size_path}.sort_order",
                )
                axes = _read_axes(size, f"{size_path}.axes")

                variants.append(
                    CanonicalVariant(
                        product_key=product_key,
                        style_key=style_key,
                        variant_key=variant_key,
                        style_label=style_label,
                        color_key=color_key,
                        color_label=color_label,
                        size_key=size_key,
                        size_label=size_label,
                        axes=axes,
                        style_sort_order=style_sort_order,
                        color_sort_order=color_sort_order,
                        variant_sort_order=variant_sort_order,
                    )
                )

    return tuple(variants)


def _require_mapping(value: object, field: str, path: str) -> MappingABC[str, object]:
    if not isinstance(value, MappingABC):
        _invalid_request(field, path, f"{field} 必须为 mapping")
    return value


def _require_node_mapping(
    value: object,
    field: str,
    path: str,
) -> MappingABC[str, object]:
    return _require_mapping(value, field, path)


def _read_mapping(
    node: MappingABC[str, object],
    field: str,
    path: str,
) -> MappingABC[str, object]:
    return _require_mapping(_read_required(node, field, path), field, path)


def _read_list(
    node: MappingABC[str, object],
    field: str,
    path: str,
) -> list[object]:
    value = _read_required(node, field, path)
    if not isinstance(value, list):
        _invalid_request(field, path, f"{field} 必须为 list")
    return value


def _read_required(
    node: MappingABC[str, object],
    field: str,
    path: str,
) -> object:
    if field not in node:
        _invalid_request(field, path, f"缺少 {field}")
    return node[field]


def _read_non_empty_string(
    node: MappingABC[str, object],
    field: str,
    path: str,
) -> str:
    value = _read_required(node, field, path)
    if not isinstance(value, str) or not value.strip():
        _invalid_request(field, path, f"{field} 必须为非空字符串")
    return value


def _read_label(
    node: MappingABC[str, object],
    field: str,
    fallback: str,
    path: str,
) -> str:
    if field not in node:
        return fallback
    value = node[field]
    if not isinstance(value, str):
        _invalid_request(field, path, f"{field} 必须为字符串")
    return value


def _read_sort_order(
    node: MappingABC[str, object],
    index: int,
    path: str,
) -> int:
    if "sort_order" not in node:
        return index
    value = node["sort_order"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        _invalid_request(
            "sort_order",
            path,
            "sort_order 必须为非负整数且不能为 bool",
        )
    return value


def _read_axes(node: MappingABC[str, object], path: str) -> dict[str, str]:
    value = _read_required(node, "axes", path)
    if not isinstance(value, MappingABC):
        _invalid_request("axes", path, "axes 必须为 mapping[str, str]")

    axes: dict[str, str] = {}
    for entry_index, (axis_key, axis_value) in enumerate(value.items()):
        entry_path = f"{path}.entries[{entry_index}]"
        if not isinstance(axis_key, str) or not axis_key.strip():
            _invalid_request("axes", entry_path, "axes key 必须为非空字符串")
        if not isinstance(axis_value, str):
            _invalid_request("axes", entry_path, "axes value 必须为字符串")
        axes[axis_key] = axis_value
    return axes


def _invalid_request(field: str, path: str, reason: str) -> NoReturn:
    raise InventoryError(
        code="invalid_request",
        message=_INVALID_REQUEST_MESSAGE,
        details={"field": field, "path": path, "reason": reason},
    )


__all__ = ["read_canonical_variants"]
