from commerce_ops.web.pages.products import _style_view


def _variant(variant_id: str, key: str, *, color: str | None, size: str | None, status: str = "active") -> dict:
    return {
        "variant_id": variant_id,
        "variant_key": key,
        "name": None,
        "color": color,
        "size": size,
        "status": status,
        "media_count": 0,
    }


def test_style_projection_groups_active_skus_by_color_and_keeps_history_separate() -> None:
    view = _style_view(
        {
            "style_key": "style-1",
            "name": "Base",
            "status": "active",
            "variant_count": 4,
            "active_variant_count": 3,
            "variants": [
                _variant("v1", "ROJO-M", color="rojo", size="M"),
                _variant("v2", "ROJO-L", color="rojo", size="L"),
                _variant("v3", "AZUL-S", color="azul", size="S"),
                _variant("v4", "OLD-M", color="rojo", size="M", status="archived"),
            ],
        }
    )

    assert [group["color_label"] for group in view["color_groups"]] == ["rojo", "azul"]
    assert [[variant["variant_key"] for variant in group["variants"]] for group in view["color_groups"]] == [
        ["ROJO-M", "ROJO-L"],
        ["AZUL-S"],
    ]
    assert [variant["variant_key"] for variant in view["archived_variants"]] == ["OLD-M"]
    assert view["archived_variant_count"] == 1


def test_style_projection_uses_explicit_unfilled_color_label() -> None:
    view = _style_view(
        {
            "style_key": "style-1",
            "name": "Base",
            "status": "active",
            "variant_count": 1,
            "active_variant_count": 1,
            "variants": [_variant("v1", "ONE", color=None, size=None)],
        }
    )

    assert view["color_groups"][0]["color_label"] == "未填写颜色"
    assert view["color_groups"][0]["variants"][0]["size_label"] == "未填写尺码"


def test_archived_style_keeps_even_active_variants_in_history() -> None:
    view = _style_view(
        {
            "style_key": "old-style",
            "name": "Old",
            "status": "archived",
            "variant_count": 1,
            "active_variant_count": 0,
            "variants": [_variant("v1", "OLD-M", color="Rojo", size="M")],
        }
    )

    assert view["color_groups"] == []
    assert [variant["variant_key"] for variant in view["archived_variants"]] == ["OLD-M"]


def test_color_group_key_normalizes_width_and_case_but_keeps_first_label() -> None:
    view = _style_view(
        {
            "style_key": "style-1",
            "name": "Base",
            "status": "active",
            "variant_count": 2,
            "active_variant_count": 2,
            "variants": [
                _variant("v1", "ROJO-M", color="Rojo", size="M"),
                _variant("v2", "ROJO-L", color="ＲＯＪＯ", size="L"),
            ],
        }
    )

    assert len(view["color_groups"]) == 1
    assert view["color_groups"][0]["color_label"] == "Rojo"
