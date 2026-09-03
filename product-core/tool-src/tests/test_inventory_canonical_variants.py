from __future__ import annotations

from copy import deepcopy
from types import MappingProxyType

import pytest

from core.inventory import CanonicalVariant, InventoryError, read_canonical_variants


def _size(
    size_key: str,
    variant_key: str | None = None,
    **overrides: object,
) -> dict[str, object]:
    size: dict[str, object] = {
        "size_key": size_key,
        "size_label": size_key.upper(),
        "variant_key": variant_key or f"variant-{size_key}",
        "axes": {"size": size_key},
    }
    size.update(overrides)
    return size


def _color(
    color_key: str,
    sizes: list[dict[str, object]] | None = None,
    **overrides: object,
) -> dict[str, object]:
    color: dict[str, object] = {
        "color_key": color_key,
        "color_label": color_key.title(),
        "sizes": [] if sizes is None else sizes,
    }
    color.update(overrides)
    return color


def _style(
    style_key: str,
    colors: list[dict[str, object]] | None = None,
    **overrides: object,
) -> dict[str, object]:
    style: dict[str, object] = {
        "style_key": style_key,
        "style_label": style_key.title(),
        "colors": [] if colors is None else colors,
    }
    style.update(overrides)
    return style


def _product(
    styles: list[dict[str, object]] | None = None,
    **overrides: object,
) -> dict[str, object]:
    product: dict[str, object] = {
        "product_key": "product-1",
        "catalog_model": {
            "schema_version": "2",
            "product_key": "product-1",
            "styles": [] if styles is None else styles,
        },
        "catalog_structure": {
            "schema_version": "1",
            "styles": [{"style_key": "wrong-source", "variants": []}],
        },
    }
    product.update(overrides)
    return product


def _assert_invalid(product: object, *, field: str | None = None) -> InventoryError:
    with pytest.raises(InventoryError) as caught:
        read_canonical_variants(product)  # type: ignore[arg-type]
    error = caught.value
    assert error.code == "invalid_request"
    assert error.message == "标准变体请求无效"
    assert isinstance(error.details["field"], str)
    assert isinstance(error.details["path"], str)
    assert not str(error.details["path"]).startswith("/")
    if field is not None:
        assert error.details["field"] == field
    return error


def test_reads_multiple_styles_colors_and_sizes_in_source_order() -> None:
    product = _product(
        [
            _style(
                "style-a",
                [
                    _color("red", [_size("s", "red-s"), _size("m", "red-m")]),
                    _color("blue", [_size("m", "blue-m")]),
                ],
            ),
            _style("style-b", [_color("red", [_size("l", "red-l")])]),
        ]
    )

    variants = read_canonical_variants(product)

    assert isinstance(variants, tuple)
    assert all(isinstance(variant, CanonicalVariant) for variant in variants)
    assert [
        (variant.product_key, variant.style_key, variant.color_key, variant.size_key, variant.variant_key)
        for variant in variants
    ] == [
        ("product-1", "style-a", "red", "s", "red-s"),
        ("product-1", "style-a", "red", "m", "red-m"),
        ("product-1", "style-a", "blue", "m", "blue-m"),
        ("product-1", "style-b", "red", "l", "red-l"),
    ]


def test_preserves_labels_axes_and_uses_list_index_sort_fallbacks() -> None:
    product = _product(
        [
            _style(
                "style-a",
                [
                    _color(
                        "red",
                        [
                            _size("s", "red-s"),
                            _size("m", "red-m", size_label="", sort_order=8),
                        ],
                        color_label="",
                    ),
                    _color("blue", [_size("l", "blue-l")], sort_order=4),
                ],
                sort_order=7,
            )
        ]
    )

    variants = read_canonical_variants(product)

    assert [
        (
            variant.style_sort_order,
            variant.color_sort_order,
            variant.variant_sort_order,
        )
        for variant in variants
    ] == [(7, 0, 0), (7, 0, 8), (7, 4, 0)]
    assert variants[0].style_label == "Style-A"
    assert variants[0].color_label == ""
    assert variants[1].size_label == ""
    assert dict(variants[0].axes) == {"size": "s"}


def test_missing_labels_default_to_corresponding_keys() -> None:
    product = _product(
        [
            {
                "style_key": "style-a",
                "colors": [
                    {
                        "color_key": "red",
                        "sizes": [
                            {
                                "size_key": "m",
                                "variant_key": "red-m",
                                "axes": {"color": "red"},
                            }
                        ],
                    }
                ],
            }
        ]
    )

    variant = read_canonical_variants(product)[0]

    assert (variant.style_label, variant.color_label, variant.size_label) == (
        "style-a",
        "red",
        "m",
    )


def test_catalog_structure_is_ignored_even_when_conflicting_or_invalid() -> None:
    product = _product([_style("model-style", [_color("model-color", [_size("m", "model-m")])])])
    product["catalog_structure"] = {
        "schema_version": "2",
        "styles": "not-a-list",
        "source_path": "/private/should-not-appear/product.json",
    }

    variants = read_canonical_variants(product)

    assert [(variant.style_key, variant.variant_key) for variant in variants] == [
        ("model-style", "model-m")
    ]


def test_catalog_model_product_key_must_match_when_non_empty() -> None:
    product = _product()
    catalog_model = product["catalog_model"]
    assert isinstance(catalog_model, dict)
    catalog_model["product_key"] = "other-product"

    error = _assert_invalid(product, field="catalog_model.product_key")

    assert error.details["path"] == "product.catalog_model.product_key"


def test_empty_sizes_are_valid_and_do_not_create_a_default_variant() -> None:
    product = _product([_style("style-a", [_color("red")])])

    assert read_canonical_variants(product) == ()


def test_same_variant_key_across_different_styles_is_not_a_duplicate() -> None:
    product = _product(
        [
            _style("style-a", [_color("red", [_size("m", "shared")])]),
            _style("style-b", [_color("blue", [_size("m", "shared")])]),
        ]
    )

    assert [variant.variant_key for variant in read_canonical_variants(product)] == [
        "shared",
        "shared",
    ]


@pytest.mark.parametrize(
    ("product", "field"),
    [
        ([], "product"),
        ({"catalog_model": {}}, "product_key"),
        ({"product_key": "", "catalog_model": {}}, "product_key"),
        ({"product_key": "p", "catalog_model": []}, "catalog_model"),
        ({"product_key": "p", "catalog_model": {"schema_version": 2}}, "schema_version"),
        ({"product_key": "p", "catalog_model": {"schema_version": "1"}}, "schema_version"),
        (
            {"product_key": "p", "catalog_model": {"schema_version": "2"}},
            "styles",
        ),
        (
            {
                "product_key": "p",
                "catalog_model": {"schema_version": "2", "styles": {}},
            },
            "styles",
        ),
    ],
)
def test_rejects_invalid_top_level_and_catalog_model_shapes(
    product: object,
    field: str,
) -> None:
    _assert_invalid(product, field=field)


@pytest.mark.parametrize(
    ("mutator", "field"),
    [
        (lambda style: style.pop("style_key"), "style_key"),
        (lambda style: style.update(style_key=""), "style_key"),
        (lambda style: style.update(style_key=3), "style_key"),
        (lambda style: style.pop("colors"), "colors"),
        (lambda style: style.update(colors={}), "colors"),
    ],
)
def test_rejects_invalid_style_nodes(mutator, field: str) -> None:
    style = _style("style-a", [_color("red", [_size("m", "red-m")])])
    mutator(style)

    _assert_invalid(_product([style]), field=field)


@pytest.mark.parametrize(
    ("mutator", "field"),
    [
        (lambda color: color.pop("color_key"), "color_key"),
        (lambda color: color.update(color_key=False), "color_key"),
        (lambda color: color.pop("sizes"), "sizes"),
        (lambda color: color.update(sizes={}), "sizes"),
    ],
)
def test_rejects_invalid_color_nodes(mutator, field: str) -> None:
    color = _color("red", [_size("m", "red-m")])
    mutator(color)

    _assert_invalid(_product([_style("style-a", [color])]), field=field)


@pytest.mark.parametrize(
    ("mutator", "field"),
    [
        (lambda size: size.pop("size_key"), "size_key"),
        (lambda size: size.update(variant_key=""), "variant_key"),
        (lambda size: size.update(variant_key=4), "variant_key"),
        (lambda size: size.pop("axes"), "axes"),
        (lambda size: size.update(axes=[]), "axes"),
        (lambda size: size.update(axes={"size": 4}), "axes"),
        (lambda size: size.update(axes={4: "m"}), "axes"),
        (lambda size: size.update(size_label=None), "size_label"),
    ],
)
def test_rejects_invalid_size_nodes(mutator, field: str) -> None:
    size = _size("m", "red-m")
    mutator(size)

    _assert_invalid(
        _product([_style("style-a", [_color("red", [size])])]),
        field=field,
    )


@pytest.mark.parametrize("sort_value", [True, False, -1, 1.5, "1", None])
def test_rejects_bool_and_other_invalid_sort_orders(sort_value: object) -> None:
    style = _style("style-a", [_color("red", [_size("m", "red-m")])], sort_order=sort_value)

    _assert_invalid(_product([style]), field="sort_order")


def test_rejects_invalid_color_and_size_sort_orders() -> None:
    color = _color("red", [_size("m", "red-m")], sort_order=True)
    _assert_invalid(_product([_style("style-a", [color])]), field="sort_order")

    size = _size("m", "red-m", sort_order=False)
    _assert_invalid(
        _product([_style("style-a", [_color("red", [size])])]),
        field="sort_order",
    )


@pytest.mark.parametrize(
    "product",
    [
        _product([_style("style-a", [_color("red", [_size("m", "dup")])])]),
        _product(
            [
                _style("style-a", [_color("red", [])]),
                _style("style-a", [_color("blue", [])]),
            ]
        ),
        _product(
            [
                _style(
                    "style-a",
                    [_color("red", []), _color("red", [])],
                )
            ]
        ),
    ],
)
def test_rejects_duplicate_style_color_or_variant_identity(product: dict[str, object]) -> None:
    if len(product["catalog_model"]["styles"]) == 1:  # type: ignore[index]
        style = product["catalog_model"]["styles"][0]  # type: ignore[index]
        if len(style["colors"]) == 1:  # type: ignore[index]
            style["colors"][0]["sizes"].append(_size("l", "dup"))  # type: ignore[index]

    error = _assert_invalid(product)

    assert error.details["field"] in {"style_key", "color_key", "variant_key"}


def test_reader_does_not_mutate_product_and_axes_are_copied_and_read_only() -> None:
    source_axes = {"color": "red", "size": "M"}
    product = _product(
        [
            _style(
                "style-a",
                [_color("red", [_size("m", "red-m", axes=source_axes)])],
            )
        ]
    )
    before = deepcopy(product)

    variant = read_canonical_variants(product)[0]
    assert product == before

    source_axes["color"] = "blue"
    assert dict(variant.axes) == {"color": "red", "size": "M"}
    assert isinstance(variant.axes, MappingProxyType)
    with pytest.raises(TypeError):
        variant.axes["color"] = "blue"  # type: ignore[index]
