from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone

import pytest

from core.catalog_compiler import compile_catalog_structure
from core.media_control.hero_version_sets import (
    HeroVersionSetError,
    activate_hero_version,
    archive_hero_version,
    collect_hero_version_asset_keys,
    create_hero_version,
    list_hero_versions,
    rename_hero_version,
    snapshot_current_hero_version,
    validate_hero_version_sets,
)


NOW = datetime(2026, 7, 7, 12, 0, tzinfo=timezone.utc)


def _product() -> dict:
    product = {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [
            {"asset_key": "a-red", "source_path": "/tmp/a-red.jpg"},
            {"asset_key": "a-blue", "source_path": "/tmp/a-blue.jpg"},
            {"asset_key": "a-green", "source_path": "/tmp/a-green.jpg"},
            {"asset_key": "a-yellow", "source_path": "/tmp/a-yellow.jpg"},
        ],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [
                {
                    "style_key": "style-1",
                    "colors": [
                        {
                            "color_key": "red",
                            "hero_asset_keys": ["a-red"],
                            "detail_asset_keys": [],
                            "sizes": [],
                        },
                        {
                            "color_key": "blue",
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "sizes": [
                                {
                                    "size_key": "small",
                                    "variant_key": "blue-small",
                                    "axes": {"color": "Blue", "size": "S"},
                                    "hero_asset_keys": ["a-blue"],
                                    "detail_asset_keys": [],
                                    "size_chart_asset_keys": [],
                                },
                                {
                                    "size_key": "large",
                                    "variant_key": "blue-large",
                                    "axes": {"color": "Blue", "size": "L"},
                                    "hero_asset_keys": ["a-green"],
                                    "detail_asset_keys": [],
                                    "size_chart_asset_keys": [],
                                },
                            ],
                        },
                    ],
                }
            ],
        },
    }
    product["catalog_structure"] = compile_catalog_structure(product)
    return product


def _mapping(red: str = "a-red", small: str = "a-blue", large: str = "a-green") -> list[dict[str, str]]:
    return [
        {"style_key": "style-1", "variant_key": "red-default", "asset_key": red},
        {"style_key": "style-1", "variant_key": "blue-small", "asset_key": small},
        {"style_key": "style-1", "variant_key": "blue-large", "asset_key": large},
    ]


def _add_green_canonical_variant(
    product: dict,
    *,
    update_active_version: bool,
) -> dict:
    result = deepcopy(product)
    result["catalog_model"]["styles"][0]["colors"].append({
        "color_key": "green",
        "hero_asset_keys": ["a-yellow"],
        "detail_asset_keys": [],
        "sizes": [],
    })
    if update_active_version:
        active_version_id = result["hero_version_sets"]["active_version_id"]
        active_version = next(
            version
            for version in result["hero_version_sets"]["versions"]
            if version["version_id"] == active_version_id
        )
        active_version["variant_assets"].append({
            "style_key": "style-1",
            "variant_key": "green-default",
            "asset_key": "a-yellow",
        })
    result["catalog_structure"] = compile_catalog_structure(result)
    return result


def _error_code(callable_, *args, **kwargs) -> str:
    with pytest.raises(HeroVersionSetError) as caught:
        callable_(*args, **kwargs)
    return caught.value.code


def test_legacy_product_reads_empty_without_mutation() -> None:
    product = _product()
    before = deepcopy(product)
    assert list_hero_versions(product) == []
    assert collect_hero_version_asset_keys(product) == set()
    assert product == before


def test_snapshot_current_hero_version_activates_without_changing_current_heroes() -> None:
    product = _product()
    before = deepcopy(product)

    result = snapshot_current_hero_version(
        product,
        now=NOW,
        version_id="hvs-baseline",
    )

    version = result["hero_version_sets"]["versions"][0]
    assert product == before
    assert result["catalog_model"] == product["catalog_model"]
    assert result["hero_version_sets"]["active_version_id"] == "hvs-baseline"
    assert version["version_id"] == "hvs-baseline"
    assert version["status"] == "active"
    assert version["variant_assets"] == _mapping()


@pytest.mark.parametrize("hero_asset_keys", [[], ["a-red", "a-yellow"]])
def test_snapshot_current_hero_version_rejects_incomplete_canonical_hero(
    hero_asset_keys: list[str],
) -> None:
    product = _product()
    product["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] = hero_asset_keys
    before = deepcopy(product)

    assert _error_code(
        snapshot_current_hero_version,
        product,
        now=NOW,
        version_id="hvs-baseline",
    ) == "baseline_hero_incomplete"
    assert product == before


def test_create_complete_version_is_immutable_and_inactive() -> None:
    product = _product()
    before = deepcopy(product)
    result = create_hero_version(product, name="  Summer hero  ", variant_assets=_mapping(), now=NOW, version_id="hvs-fixed")

    assert product == before
    assert result["hero_version_sets"]["active_version_id"] is None
    assert result["hero_version_sets"]["versions"] == [{
        "version_id": "hvs-fixed",
        "name": "Summer hero",
        "status": "inactive",
        "created_at": "2026-07-07T12:00:00+00:00",
        "updated_at": "2026-07-07T12:00:00+00:00",
        "variant_assets": _mapping(),
    }]


def test_stored_versions_require_an_active_version() -> None:
    product = create_hero_version(
        _product(),
        name="Transient",
        variant_assets=_mapping(),
        now=NOW,
        version_id="hvs-transient",
    )

    report = validate_hero_version_sets(product)
    assert report["ok"] is False
    assert report["code"] == "active_version_required"
    assert _error_code(list_hero_versions, product) == "active_version_required"
    assert _error_code(
        collect_hero_version_asset_keys,
        product,
    ) == "active_version_required"


@pytest.mark.parametrize(
    ("variant_assets", "code"),
    [
        (_mapping()[:-1], "missing_variant_mapping"),
        (_mapping() + [{"style_key": "style-1", "variant_key": "other", "asset_key": "a-red"}], "extra_variant_mapping"),
        (_mapping() + [_mapping()[0]], "duplicate_variant_mapping"),
        (_mapping(red="missing"), "unknown_asset"),
    ],
)
def test_create_rejects_invalid_mapping_without_mutating(variant_assets: list[dict[str, str]], code: str) -> None:
    product = _product()
    before = deepcopy(product)
    assert _error_code(create_hero_version, product, name="x", variant_assets=variant_assets, now=NOW) == code
    assert product == before


def test_rename_preserves_id_and_updates_detached_product() -> None:
    product = create_hero_version(_product(), name="old", variant_assets=_mapping(), now=NOW, version_id="hvs-fixed")
    product = activate_hero_version(product, version_id="hvs-fixed", now=NOW)
    before = deepcopy(product)
    renamed = rename_hero_version(product, version_id="hvs-fixed", name=" New name ", now=NOW)

    assert product == before
    version = renamed["hero_version_sets"]["versions"][0]
    assert version["version_id"] == "hvs-fixed"
    assert version["name"] == "New name"


def test_activate_updates_every_canonical_bucket_and_projection() -> None:
    product = create_hero_version(_product(), name="new", variant_assets=_mapping("a-yellow", "a-red", "a-blue"), now=NOW, version_id="hvs-new")
    product["catalog_model"]["styles"][0]["colors"][1]["hero_asset_keys"] = ["a-green"]
    activated = activate_hero_version(product, version_id="hvs-new", now=NOW)
    model = activated["catalog_model"]
    colors = model["styles"][0]["colors"]

    assert colors[0]["hero_asset_keys"] == ["a-yellow"]
    assert colors[1]["hero_asset_keys"] == []
    assert [size["hero_asset_keys"] for size in colors[1]["sizes"]] == [["a-red"], ["a-blue"]]
    assert activated["catalog_structure"] == compile_catalog_structure(activated)
    projected = activated["catalog_structure"]["styles"][0]["variants"]
    assert [variant["hero_asset_keys"] for variant in projected] == [["a-yellow"], ["a-red"], ["a-blue"]]
    assert all(len(variant["hero_asset_keys"]) == 1 for variant in projected)
    assert "a-green" not in activated["catalog_structure"]["listing_level_asset_keys"]
    assert activated["catalog_structure"]["mapping_status"] == "ready"
    assert activated["hero_version_sets"]["active_version_id"] == "hvs-new"
    assert activated["hero_version_sets"]["versions"][0]["status"] == "active"


def test_activate_switches_active_version_and_archiving_constraints() -> None:
    product = _product()
    first = create_hero_version(product, name="first", variant_assets=_mapping(), now=NOW, version_id="hvs-first")
    first = activate_hero_version(first, version_id="hvs-first", now=NOW)
    second = create_hero_version(first, name="second", variant_assets=_mapping("a-yellow", "a-red", "a-blue"), now=NOW, version_id="hvs-second")
    switched = activate_hero_version(second, version_id="hvs-second", now=NOW)
    versions = {v["version_id"]: v for v in switched["hero_version_sets"]["versions"]}

    assert versions["hvs-first"]["status"] == "inactive"
    assert versions["hvs-second"]["status"] == "active"
    assert _error_code(archive_hero_version, switched, version_id="hvs-second", now=NOW) == "active_version_cannot_archive"
    archived = archive_hero_version(switched, version_id="hvs-first", now=NOW)
    assert {v["status"] for v in archived["hero_version_sets"]["versions"]} == {"active", "archived"}
    assert _error_code(activate_hero_version, archived, version_id="hvs-first", now=NOW) == "archived_version_cannot_activate"


def test_failed_activation_leaves_input_deeply_equal() -> None:
    product = create_hero_version(_product(), name="new", variant_assets=_mapping(), now=NOW, version_id="hvs-new")
    product["hero_version_sets"]["versions"][0]["variant_assets"][0]["asset_key"] = "unknown"
    before = deepcopy(product)

    assert _error_code(activate_hero_version, product, version_id="hvs-new", now=NOW) == "unknown_asset"
    assert product == before


def test_validate_active_version_binding_consistency() -> None:
    product = create_hero_version(_product(), name="new", variant_assets=_mapping(), now=NOW, version_id="hvs-new")
    product = activate_hero_version(product, version_id="hvs-new", now=NOW)

    assert validate_hero_version_sets(product)["ok"] is True

    product["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] = ["a-yellow"]
    report = validate_hero_version_sets(product)
    assert report["ok"] is False
    assert report["code"] == "active_version_binding_mismatch"


@pytest.mark.parametrize("status", ["inactive", "archived"])
def test_validate_all_historical_versions(status: str) -> None:
    product = snapshot_current_hero_version(
        _product(),
        now=NOW,
        version_id="hvs-baseline",
    )
    product = create_hero_version(
        product,
        name="history",
        variant_assets=_mapping(),
        now=NOW,
        version_id="hvs-history",
    )
    history = product["hero_version_sets"]["versions"][1]
    history["status"] = status
    history["variant_assets"][0]["asset_key"] = "unknown"

    report = validate_hero_version_sets(product)
    assert report["ok"] is False
    assert report["code"] == "unknown_asset"


@pytest.mark.parametrize("status", ["inactive", "archived"])
def test_stale_historical_version_remains_valid_and_is_incompatible(
    status: str,
) -> None:
    product = snapshot_current_hero_version(
        _product(),
        now=NOW,
        version_id="hvs-active",
    )
    product = create_hero_version(
        product,
        name="Historical",
        variant_assets=_mapping(),
        now=NOW,
        version_id="hvs-history",
    )
    product["hero_version_sets"]["versions"][1]["status"] = status
    product = _add_green_canonical_variant(
        product,
        update_active_version=True,
    )
    before = deepcopy(product)

    report = validate_hero_version_sets(product)
    versions = {
        version["version_id"]: version
        for version in list_hero_versions(product)
    }

    assert report["ok"] is True
    assert versions["hvs-active"]["compatible_with_current"] is True
    assert versions["hvs-history"]["compatible_with_current"] is False
    assert {"a-red", "a-blue", "a-green"}.issubset(
        collect_hero_version_asset_keys(product)
    )
    assert product == before


def test_active_version_must_cover_new_canonical_variant() -> None:
    product = snapshot_current_hero_version(
        _product(),
        now=NOW,
        version_id="hvs-active",
    )
    product = _add_green_canonical_variant(
        product,
        update_active_version=False,
    )

    report = validate_hero_version_sets(product)

    assert report["ok"] is False
    assert report["code"] == "missing_variant_mapping"


def test_activate_stale_version_rejects_without_mutating_input() -> None:
    product = snapshot_current_hero_version(
        _product(),
        now=NOW,
        version_id="hvs-active",
    )
    product = create_hero_version(
        product,
        name="Stale",
        variant_assets=_mapping(),
        now=NOW,
        version_id="hvs-stale",
    )
    product = _add_green_canonical_variant(
        product,
        update_active_version=True,
    )
    before = deepcopy(product)

    assert _error_code(
        activate_hero_version,
        product,
        version_id="hvs-stale",
        now=NOW,
    ) == "missing_variant_mapping"
    assert product == before
