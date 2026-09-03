from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from core.catalog_compiler import compile_catalog_structure
import core.media_control.hero_version_service as hero_version_service
from core.media_control.hero_version_service import (
    activate_hero_version_set,
    archive_hero_version_set,
    create_hero_version_set,
    list_hero_version_sets,
    rename_hero_version_set,
)
from core.media_control.hero_version_sets import HeroVersionSetError
from core.media_control.models import MediaControlError
from runtime.product_store import CatalogRepository


@pytest.fixture
def hero_version_context(tmp_path: Path) -> tuple[
    CatalogRepository,
    Path,
    dict,
    list[dict],
]:
    repository = CatalogRepository(tmp_path)
    product_root = repository.product_dir("p1")
    current_red = product_root / "media" / "style-1" / "red" / "hero.jpg"
    current_blue = product_root / "media" / "style-1" / "blue" / "hero.png"
    current_red.parent.mkdir(parents=True, exist_ok=True)
    current_blue.parent.mkdir(parents=True, exist_ok=True)
    current_red.write_bytes(b"current-red")
    current_blue.write_bytes(b"current-blue")

    product = {
        "product_key": "p1",
        "product_type": "boxer",
        "media_assets": [
            {
                "asset_key": "current-red",
                "source_path": str(current_red.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "red",
                "role": "hero",
                "sub_role": "hero",
                "sort_order": 0,
            },
            {
                "asset_key": "current-blue",
                "source_path": str(current_blue.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "blue",
                "role": "hero",
                "sub_role": "hero",
                "sort_order": 0,
            },
        ],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "boxer",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {
                "hero_asset_keys": [],
                "detail_asset_keys": [],
            },
            "styles": [{
                "style_key": "style-1",
                "colors": [
                    {
                        "color_key": "red",
                        "hero_asset_keys": ["current-red"],
                        "detail_asset_keys": [],
                        "sizes": [{
                            "size_key": "red",
                            "variant_key": "red",
                            "axes": {"color": "Red"},
                            "hero_asset_keys": ["current-red"],
                            "detail_asset_keys": [],
                            "size_chart_asset_keys": [],
                        }],
                    },
                    {
                        "color_key": "blue",
                        "hero_asset_keys": ["current-blue"],
                        "detail_asset_keys": [],
                        "sizes": [{
                            "size_key": "blue",
                            "variant_key": "blue",
                            "axes": {"color": "Blue"},
                            "hero_asset_keys": ["current-blue"],
                            "detail_asset_keys": [],
                            "size_chart_asset_keys": [],
                        }],
                    },
                ],
            }],
        },
    }
    product["catalog_structure"] = compile_catalog_structure(product)
    repository.write("p1", product)

    red_source = tmp_path / "red-new.jpg"
    blue_source = tmp_path / "blue-new.png"
    red_source.write_bytes(b"new-red")
    blue_source.write_bytes(b"new-blue")
    variant_files = [
        {
            "style_key": "style-1",
            "variant_key": "red",
            "file_path": red_source,
        },
        {
            "style_key": "style-1",
            "variant_key": "blue",
            "file_path": blue_source,
        },
    ]
    return repository, product_root, product, variant_files


def test_create_hero_version_set_persists_inactive_version(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    repository, product_root, initial_product, variant_files = hero_version_context

    result = create_hero_version_set(
        "p1",
        name="Launch",
        variant_files=variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-success",
    )

    saved = repository.read("p1")
    versions_by_id = {
        version["version_id"]: version
        for version in saved["hero_version_sets"]["versions"]
    }
    baseline_version_id = result["baseline_version_id"]
    baseline = versions_by_id[baseline_version_id]
    version = versions_by_id["hvs-success"]
    assert result["status"] == "inactive"
    assert baseline_version_id
    assert baseline["status"] == "active"
    assert version["version_id"] == "hvs-success"
    assert version["status"] == "inactive"
    assert saved["hero_version_sets"]["active_version_id"] == baseline_version_id
    saved_canonical_heroes = {
        size["variant_key"]: size["hero_asset_keys"]
        for color in saved["catalog_model"]["styles"][0]["colors"]
        for size in color["sizes"]
    }
    initial_canonical_heroes = {
        size["variant_key"]: size["hero_asset_keys"]
        for color in initial_product["catalog_model"]["styles"][0]["colors"]
        for size in color["sizes"]
    }
    assert saved_canonical_heroes == initial_canonical_heroes
    assert (product_root / "media" / "style-1" / "red" / "hero.jpg").read_bytes() == b"current-red"
    assert (product_root / "media" / "style-1" / "blue" / "hero.png").read_bytes() == b"current-blue"

    assets = {
        asset["asset_key"]: asset
        for asset in saved["media_assets"]
        if asset["asset_key"] in result["asset_keys"]
    }
    targets = [Path(assets[asset_key]["source_path"]) for asset_key in result["asset_keys"]]
    assert len(targets) == len(set(targets)) == 2
    assert targets[0].read_bytes() == b"new-red"
    assert targets[1].read_bytes() == b"new-blue"
    assets_by_variant = {asset["variant_key"]: asset for asset in assets.values()}
    assert {
        key: assets_by_variant["red"][key]
        for key in ("asset_scope", "style_key", "color_key", "size_key", "variant_key")
    } == {
        "asset_scope": "size",
        "style_key": "style-1",
        "color_key": "red",
        "size_key": "red",
        "variant_key": "red",
    }
    assert {
        key: assets_by_variant["blue"][key]
        for key in ("asset_scope", "style_key", "color_key", "size_key", "variant_key")
    } == {
        "asset_scope": "size",
        "style_key": "style-1",
        "color_key": "blue",
        "size_key": "blue",
        "variant_key": "blue",
    }


def test_create_hero_version_set_uses_color_scope_for_color_only_variants(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    repository, _product_root, _initial_product, variant_files = hero_version_context
    product = repository.read("p1")
    for color in product["catalog_model"]["styles"][0]["colors"]:
        color["sizes"] = []
    product["catalog_structure"] = compile_catalog_structure(product)
    repository.write("p1", product)
    color_variant_files = [
        {
            **variant_file,
            "variant_key": f"{variant_file['variant_key']}-default",
        }
        for variant_file in variant_files
    ]

    result = create_hero_version_set(
        "p1",
        name="Color scope",
        variant_files=color_variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-color-scope",
    )

    saved = repository.read("p1")
    assets = {
        asset["asset_key"]: asset
        for asset in saved["media_assets"]
        if asset["asset_key"] in result["asset_keys"]
    }
    for asset_key, color_key in zip(result["asset_keys"], ("red", "blue")):
        asset = assets[asset_key]
        assert asset["asset_scope"] == "color"
        assert asset["style_key"] == "style-1"
        assert asset["color_key"] == color_key
        assert "size_key" not in asset
        assert "variant_key" not in asset


def test_create_hero_version_set_rejects_unresolved_variant_before_side_effects(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()
    version_dir = product_root / "media" / "hero-versions" / "hvs-unresolved"
    variant_files[1]["variant_key"] = "missing-variant"

    def unexpected_copy(_source: Path, _target: Path) -> None:
        pytest.fail("copy2 must not run for an unresolved canonical variant")

    def unexpected_write(_product_key: str, _product: dict) -> None:
        pytest.fail("repository.write must not run for an unresolved canonical variant")

    monkeypatch.setattr(hero_version_service.shutil, "copy2", unexpected_copy)
    monkeypatch.setattr(repository, "write", unexpected_write)

    with pytest.raises(MediaControlError, match="Hero variant mapping not found"):
        create_hero_version_set(
            "p1",
            name="Unresolved",
            variant_files=variant_files,
            patched_by="tester",
            repository=repository,
            version_id="hvs-unresolved",
        )

    assert product_path.read_bytes() == original_bytes
    assert not version_dir.exists()


def test_create_hero_version_set_rejects_missing_variant_without_mutation(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()
    version_dir = product_root / "media" / "hero-versions" / "hvs-missing"

    with pytest.raises(HeroVersionSetError):
        create_hero_version_set(
            "p1",
            name="Incomplete",
            variant_files=variant_files[:1],
            patched_by="tester",
            repository=repository,
            version_id="hvs-missing",
        )

    assert product_path.read_bytes() == original_bytes
    assert not version_dir.exists()


def test_create_hero_version_set_rejects_incomplete_current_hero_before_side_effects(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    product = repository.read("p1")
    product["catalog_model"]["styles"][0]["colors"][0]["sizes"][0]["hero_asset_keys"] = []
    product["catalog_structure"] = compile_catalog_structure(product)
    repository.write("p1", product)
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()
    version_dir = product_root / "media" / "hero-versions" / "hvs-incomplete-current"

    def unexpected_copy(_source: Path, _target: Path) -> None:
        pytest.fail("copy2 must not run for an incomplete current hero baseline")

    def unexpected_write(_product_key: str, _product: dict) -> None:
        pytest.fail("repository.write must not run for an incomplete current hero baseline")

    monkeypatch.setattr(hero_version_service.shutil, "copy2", unexpected_copy)
    monkeypatch.setattr(repository, "write", unexpected_write)

    with pytest.raises(HeroVersionSetError) as caught:
        create_hero_version_set(
            "p1",
            name="Blocked",
            variant_files=variant_files,
            patched_by="tester",
            repository=repository,
            version_id="hvs-incomplete-current",
        )

    assert caught.value.code == "baseline_hero_incomplete"
    assert product_path.read_bytes() == original_bytes
    assert not version_dir.exists()


def test_create_hero_version_set_cleans_up_second_copy_failure(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()
    version_dir = product_root / "media" / "hero-versions" / "hvs-copy-failure"
    original_copy2 = hero_version_service.shutil.copy2
    copy_count = 0

    def fail_second_copy(source: Path, target: Path) -> None:
        nonlocal copy_count
        copy_count += 1
        if copy_count == 2:
            raise OSError("second copy failed")
        original_copy2(source, target)

    monkeypatch.setattr(hero_version_service.shutil, "copy2", fail_second_copy)

    with pytest.raises(MediaControlError) as caught:
        create_hero_version_set(
            "p1",
            name="Copy failure",
            variant_files=variant_files,
            patched_by="tester",
            repository=repository,
            version_id="hvs-copy-failure",
        )

    assert isinstance(caught.value.__cause__, OSError)
    assert product_path.read_bytes() == original_bytes
    assert not version_dir.exists()


def test_create_hero_version_set_cleans_up_write_failure(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()
    version_dir = product_root / "media" / "hero-versions" / "hvs-write-failure"

    def fail_write(_product_key: str, _product: dict) -> None:
        raise OSError("write failed")

    monkeypatch.setattr(repository, "write", fail_write)

    with pytest.raises(MediaControlError) as caught:
        create_hero_version_set(
            "p1",
            name="Write failure",
            variant_files=variant_files,
            patched_by="tester",
            repository=repository,
            version_id="hvs-write-failure",
        )

    assert isinstance(caught.value.__cause__, OSError)
    assert product_path.read_bytes() == original_bytes
    assert not version_dir.exists()


def test_create_hero_version_set_rejects_unsafe_version_id_without_mutation(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()

    with pytest.raises(MediaControlError):
        create_hero_version_set(
            "p1",
            name="Unsafe",
            variant_files=variant_files,
            patched_by="tester",
            repository=repository,
            version_id="../escape",
        )

    assert product_path.read_bytes() == original_bytes


def test_create_hero_version_set_rejects_unsupported_extension_without_mutation(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()
    version_dir = product_root / "media" / "hero-versions" / "hvs-unsupported"
    unsupported_source = product_root.parent / "red-new.txt"
    unsupported_source.write_bytes(b"not-an-image")
    variant_files[0]["file_path"] = unsupported_source

    with pytest.raises(MediaControlError, match="Unsupported"):
        create_hero_version_set(
            "p1",
            name="Unsupported",
            variant_files=variant_files,
            patched_by="tester",
            repository=repository,
            version_id="hvs-unsupported",
        )

    assert product_path.read_bytes() == original_bytes
    assert not version_dir.exists()


def test_create_hero_version_set_cleans_up_keyboard_interrupt(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()
    version_dir = product_root / "media" / "hero-versions" / "hvs-interrupted"

    def interrupt_copy(_source: Path, _target: Path) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(hero_version_service.shutil, "copy2", interrupt_copy)

    with pytest.raises(KeyboardInterrupt):
        create_hero_version_set(
            "p1",
            name="Interrupted",
            variant_files=variant_files,
            patched_by="tester",
            repository=repository,
            version_id="hvs-interrupted",
        )

    assert product_path.read_bytes() == original_bytes
    assert not version_dir.exists()


def test_hero_version_set_lifecycle(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    repository, _product_root, _initial_product, variant_files = hero_version_context
    first = create_hero_version_set(
        "p1",
        name="First",
        variant_files=variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-first",
    )
    second = create_hero_version_set(
        "p1",
        name="Second",
        variant_files=variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-second",
    )

    renamed = rename_hero_version_set(
        "p1",
        version_id=first["version_id"],
        name="First renamed",
        patched_by="tester",
        repository=repository,
    )
    listed = list_hero_version_sets("p1", repository=repository)
    listed_by_id = {version["version_id"]: version for version in listed["versions"]}
    assert renamed["version_id"] == first["version_id"]
    assert listed_by_id[first["version_id"]]["name"] == "First renamed"

    activated = activate_hero_version_set(
        "p1",
        version_id=second["version_id"],
        patched_by="tester",
        repository=repository,
    )
    saved = repository.read("p1")
    versions_by_id = {
        version["version_id"]: version
        for version in saved["hero_version_sets"]["versions"]
    }
    second_mapping = {
        mapping["variant_key"]: mapping["asset_key"]
        for mapping in versions_by_id[second["version_id"]]["variant_assets"]
    }
    colors = saved["catalog_model"]["styles"][0]["colors"]
    canonical_hero_asset_keys = {
        size["variant_key"]: size["hero_asset_keys"]
        for color in colors
        for size in color["sizes"]
    }
    assert activated["active_version_id"] == second["version_id"]
    assert activated["status"] == "active"
    assert saved["hero_version_sets"]["active_version_id"] == second["version_id"]
    assert versions_by_id[second["version_id"]]["status"] == "active"
    assert canonical_hero_asset_keys == {
        variant_key: [asset_key]
        for variant_key, asset_key in second_mapping.items()
    }
    assert saved["catalog_structure"] == compile_catalog_structure(saved)

    first_mapping = versions_by_id[first["version_id"]]["variant_assets"]
    archived = archive_hero_version_set(
        "p1",
        version_id=first["version_id"],
        patched_by="tester",
        repository=repository,
    )
    archived_saved = repository.read("p1")
    archived_versions = {
        version["version_id"]: version
        for version in archived_saved["hero_version_sets"]["versions"]
    }
    registered_asset_keys = {
        asset["asset_key"] for asset in archived_saved["media_assets"]
    }
    assert archived["status"] == "archived"
    assert archived_versions[first["version_id"]]["status"] == "archived"
    assert archived_versions[first["version_id"]]["variant_assets"] == first_mapping
    assert set(first["asset_keys"]).issubset(registered_asset_keys)


def test_activate_hero_version_set_write_failure_does_not_mutate_product(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    created = create_hero_version_set(
        "p1",
        name="Activation failure",
        variant_files=variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-activate-failure",
    )
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()

    def fail_write(_product_key: str, _product: dict) -> None:
        raise RuntimeError("write failed")

    monkeypatch.setattr(repository, "write", fail_write)

    with pytest.raises(MediaControlError) as caught:
        activate_hero_version_set(
            "p1",
            version_id=created["version_id"],
            patched_by="tester",
            repository=repository,
        )

    assert isinstance(caught.value.__cause__, RuntimeError)
    assert product_path.read_bytes() == original_bytes


def test_concurrent_creates_preserve_baseline_versions_assets_and_files(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    pytest.importorskip("fcntl")
    repository, _product_root, _initial_product, variant_files = hero_version_context
    barrier = Barrier(2)

    def create_version(version_id: str) -> dict:
        barrier.wait()
        return create_hero_version_set(
            "p1",
            name=version_id,
            variant_files=variant_files,
            patched_by="tester",
            repository=repository,
            version_id=version_id,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(create_version, "hvs-concurrent-one"),
            executor.submit(create_version, "hvs-concurrent-two"),
        ]
        results = [future.result() for future in futures]

    saved = repository.read("p1")
    versions = saved["hero_version_sets"]["versions"]
    versions_by_id = {version["version_id"]: version for version in versions}
    baseline_versions = [
        version
        for version in versions
        if version["version_id"].startswith("hvs-baseline-")
    ]
    assert len(versions) == 3
    assert len(baseline_versions) == 1
    assert baseline_versions[0]["status"] == "active"
    assert versions_by_id["hvs-concurrent-one"]["status"] == "inactive"
    assert versions_by_id["hvs-concurrent-two"]["status"] == "inactive"
    assert sum(result["baseline_version_id"] is not None for result in results) == 1

    assets = {asset["asset_key"]: asset for asset in saved["media_assets"]}
    created_asset_keys = [
        asset_key
        for result in results
        for asset_key in result["asset_keys"]
    ]
    assert len(created_asset_keys) == len(set(created_asset_keys)) == 4
    assert len(assets) == 6
    for result in results:
        targets = [Path(assets[key]["source_path"]) for key in result["asset_keys"]]
        assert [target.read_bytes() for target in targets] == [
            b"new-red",
            b"new-blue",
        ]


def test_concurrent_renames_preserve_both_updates(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    pytest.importorskip("fcntl")
    repository, _product_root, _initial_product, variant_files = hero_version_context
    first = create_hero_version_set(
        "p1",
        name="First",
        variant_files=variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-rename-one",
    )
    second = create_hero_version_set(
        "p1",
        name="Second",
        variant_files=variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-rename-two",
    )
    barrier = Barrier(2)

    def rename_version(version_id: str, name: str) -> dict:
        barrier.wait()
        return rename_hero_version_set(
            "p1",
            version_id=version_id,
            name=name,
            patched_by="tester",
            repository=repository,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(rename_version, first["version_id"], "First concurrent"),
            executor.submit(rename_version, second["version_id"], "Second concurrent"),
        ]
        for future in futures:
            future.result()

    versions = {
        version["version_id"]: version
        for version in repository.read("p1")["hero_version_sets"]["versions"]
    }
    assert versions[first["version_id"]]["name"] == "First concurrent"
    assert versions[second["version_id"]]["name"] == "Second concurrent"


def test_mutation_exception_releases_product_lock(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    pytest.importorskip("fcntl")
    repository, product_root, _initial_product, variant_files = hero_version_context
    created = create_hero_version_set(
        "p1",
        name="Existing",
        variant_files=variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-before-failure",
    )
    missing_files = [dict(variant_files[0]), dict(variant_files[1])]
    missing_files[0]["file_path"] = product_root / "missing.jpg"

    with pytest.raises(MediaControlError, match="file not found"):
        create_hero_version_set(
            "p1",
            name="Failure",
            variant_files=missing_files,
            patched_by="tester",
            repository=repository,
            version_id="hvs-lock-failure",
        )

    renamed = rename_hero_version_set(
        "p1",
        version_id=created["version_id"],
        name="Lock released",
        patched_by="tester",
        repository=repository,
    )
    assert renamed["name"] == "Lock released"
    assert (product_root / ".hero-version.lock").is_file()


def test_activate_stale_version_does_not_write_product(
    hero_version_context: tuple[CatalogRepository, Path, dict, list[dict]],
) -> None:
    repository, product_root, _initial_product, variant_files = hero_version_context
    created = create_hero_version_set(
        "p1",
        name="Will become stale",
        variant_files=variant_files,
        patched_by="tester",
        repository=repository,
        version_id="hvs-stale",
    )
    product = repository.read("p1")
    green_source = product_root / "media" / "style-1" / "green" / "hero.jpg"
    green_source.parent.mkdir(parents=True, exist_ok=True)
    green_source.write_bytes(b"current-green")
    product["media_assets"].append({
        "asset_key": "current-green",
        "source_path": str(green_source.resolve()),
        "asset_scope": "size",
        "style_key": "style-1",
        "color_key": "green",
        "size_key": "green",
        "variant_key": "green",
        "role": "hero",
        "sub_role": "hero",
        "sort_order": 0,
    })
    product["catalog_model"]["styles"][0]["colors"].append({
        "color_key": "green",
        "hero_asset_keys": ["current-green"],
        "detail_asset_keys": [],
        "sizes": [{
            "size_key": "green",
            "variant_key": "green",
            "axes": {"color": "Green"},
            "hero_asset_keys": ["current-green"],
            "detail_asset_keys": [],
            "size_chart_asset_keys": [],
        }],
    })
    active_version_id = product["hero_version_sets"]["active_version_id"]
    active_version = next(
        version
        for version in product["hero_version_sets"]["versions"]
        if version["version_id"] == active_version_id
    )
    active_version["variant_assets"].append({
        "style_key": "style-1",
        "variant_key": "green",
        "asset_key": "current-green",
    })
    product["catalog_structure"] = compile_catalog_structure(product)
    repository.write("p1", product)
    product_path = product_root / "product.json"
    original_bytes = product_path.read_bytes()

    with pytest.raises(HeroVersionSetError) as caught:
        activate_hero_version_set(
            "p1",
            version_id=created["version_id"],
            patched_by="tester",
            repository=repository,
        )

    assert caught.value.code == "missing_variant_mapping"
    assert product_path.read_bytes() == original_bytes
