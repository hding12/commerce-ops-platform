from commerce_ops.application.intake.category_catalog import (
    INTAKE_CATEGORY_CATALOG,
    category_catalog_public,
)


def test_catalog_covers_all_legacy_initial_categories_in_stable_order() -> None:
    keys = tuple(item.key for item in INTAKE_CATEGORY_CATALOG)

    assert len(keys) == 17
    assert keys == tuple(sorted(keys))
    assert len(set(keys)) == len(keys)
    assert all(item.label_es and item.label_zh for item in INTAKE_CATEGORY_CATALOG)


def test_public_catalog_only_exposes_labels_and_adapter_flag() -> None:
    rows = category_catalog_public({"leggings", "not-in-catalog"})

    assert rows[0] == {
        "key": "alfombras",
        "label_es": "ALFOMBRA LIMPIA PIE",
        "label_zh": "地垫",
        "adapter_available": False,
    }
    leggings = next(row for row in rows if row["key"] == "leggings")
    assert leggings["adapter_available"] is True
    assert set(leggings) == {"key", "label_es", "label_zh", "adapter_available"}
