"""Focused tests for the filesystem catalog repository and explicit roots."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import runtime.product_store as product_store_module
from core.catalog_diagnostics import diagnose_product_catalog
from core.catalog_structure import validate_product_catalog_structure
from runtime.product_store import CatalogRepository, ProductStoreError


def _catalog_product(product_key: str, source_path: Path) -> dict:
    return {
        "product_key": product_key,
        "product_type": "shawl",
        "media_assets": [
            {
                "asset_key": "hero-1",
                "source_path": str(source_path),
                "variant_key": "red",
                "sub_role": "hero",
            }
        ],
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": product_key,
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-01-01T00:00:00+00:00",
            "styles": [
                {
                    "style_key": "style-1",
                    "style_label": "Style 1",
                    "variants": [
                        {
                            "variant_key": "red",
                            "variant_label": "Red",
                            "variant_dimensions": {"color": "red"},
                            "hero_asset_keys": ["hero-1"],
                            "detail_asset_keys": [],
                        }
                    ],
                }
            ],
            "listing_level_asset_keys": [],
        },
    }


def _seed_catalog_product(
    repository: CatalogRepository,
    product_key: str,
    *,
    orphan_file: bool = False,
) -> dict:
    product_dir = repository.ensure(product_key)
    media_dir = repository.media_dir(product_key) / "style-1" / "red"
    media_dir.mkdir(parents=True)
    source_path = media_dir / "hero.jpg"
    source_path.write_bytes(b"hero")
    if orphan_file:
        (repository.media_dir(product_key) / "orphan.jpg").write_bytes(b"orphan")
    product = _catalog_product(product_key, source_path)
    repository.write(product_key, product)
    assert product_dir.joinpath("product.json").is_file()
    return product


def test_repositories_with_two_roots_are_isolated(tmp_path: Path) -> None:
    left = CatalogRepository(tmp_path / "left")
    right = CatalogRepository(tmp_path / "right")

    left.ensure("shared")
    left.write("shared", {"root": "left"})
    right.ensure("shared")

    assert left.list() == ["shared"]
    assert right.list() == []
    assert left.read("shared") == {"root": "left"}
    assert right.exists("shared") is False

    right.write("shared", {"root": "right"})
    assert left.read("shared") == {"root": "left"}
    assert right.read("shared") == {"root": "right"}


def test_list_read_exists_and_mtime(tmp_path: Path) -> None:
    repository = CatalogRepository(tmp_path / "products")
    repository.ensure("ready")
    repository.ensure("empty")
    payload = {"product_key": "ready", "title": "Producto"}
    product_json = repository.write("ready", payload)

    assert repository.list() == ["ready"]
    assert repository.read("ready") == payload
    assert repository.exists("ready") is True
    assert repository.exists("empty") is False
    assert repository.mtime("ready") == pytest.approx(product_json.stat().st_mtime)
    with pytest.raises(ProductStoreError):
        repository.mtime("missing")


@pytest.mark.parametrize(
    "product_key",
    [
        "",
        ".",
        "..",
        "/tmp/absolute",
        r"\tmp\absolute",
        "part/child",
        r"part\child",
        "C:\\absolute\\key",
        "bad\x00key",
    ],
)
def test_rejects_invalid_product_keys(tmp_path: Path, product_key: str) -> None:
    repository = CatalogRepository(tmp_path / "products")

    with pytest.raises(ProductStoreError):
        repository.product_dir(product_key)


def test_rejects_symlink_escape_and_skips_it_from_listing(tmp_path: Path) -> None:
    repository = CatalogRepository(tmp_path / "products")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "product.json").write_text('{"root": "outside"}\n', encoding="utf-8")
    repository.products_root.mkdir(parents=True)

    try:
        (repository.products_root / "directory-link").symlink_to(
            outside,
            target_is_directory=True,
        )
        file_link_dir = repository.products_root / "file-link"
        file_link_dir.mkdir()
        (file_link_dir / "product.json").symlink_to(outside / "product.json")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")

    with pytest.raises(ProductStoreError):
        repository.product_dir("directory-link")
    with pytest.raises(ProductStoreError):
        repository.product_json_path("file-link")
    assert repository.list() == []


def test_atomic_write_success_leaves_no_temporary_file(tmp_path: Path) -> None:
    repository = CatalogRepository(tmp_path / "products")
    product_dir = repository.ensure("p1")

    written_path = repository.write("p1", {"version": 2, "ok": True})

    assert written_path == product_dir / "product.json"
    assert repository.read("p1") == {"version": 2, "ok": True}
    assert list(product_dir.glob(".product.json.*.tmp")) == []


def test_atomic_write_replace_failure_preserves_original_and_cleans_temp(
    tmp_path: Path,
) -> None:
    repository = CatalogRepository(tmp_path / "products")
    product_dir = repository.ensure("p1")
    original = {"version": 1, "value": "original"}
    repository.write("p1", original)
    original_bytes = (product_dir / "product.json").read_bytes()

    with patch.object(
        product_store_module.os,
        "replace",
        side_effect=OSError("simulated replace failure"),
    ), pytest.raises(ProductStoreError):
        repository.write("p1", {"version": 2, "value": "new"})

    assert (product_dir / "product.json").read_bytes() == original_bytes
    assert repository.read("p1") == original
    assert list(product_dir.glob(".product.json.*.tmp")) == []


def test_atomic_write_write_failure_preserves_original_and_cleans_temp(
    tmp_path: Path,
) -> None:
    repository = CatalogRepository(tmp_path / "products")
    product_dir = repository.ensure("p1")
    original = {"version": 1, "value": "original"}
    repository.write("p1", original)
    original_bytes = (product_dir / "product.json").read_bytes()
    real_named_temporary_file = product_store_module.tempfile.NamedTemporaryFile

    class FailingWriter:
        def __init__(self, wrapped) -> None:
            self.wrapped = wrapped

        @property
        def name(self):
            return self.wrapped.name

        def __enter__(self):
            self.wrapped.__enter__()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self.wrapped.__exit__(exc_type, exc_value, traceback)

        def write(self, data: str) -> int:
            self.wrapped.write(data)
            raise OSError("simulated write failure")

    def failing_named_temporary_file(*args, **kwargs):
        return FailingWriter(real_named_temporary_file(*args, **kwargs))

    with patch.object(
        product_store_module.tempfile,
        "NamedTemporaryFile",
        side_effect=failing_named_temporary_file,
    ), pytest.raises(ProductStoreError):
        repository.write("p1", {"version": 2, "value": "new"})

    assert (product_dir / "product.json").read_bytes() == original_bytes
    assert repository.read("p1") == original
    assert list(product_dir.glob(".product.json.*.tmp")) == []


def test_explicit_repositories_isolate_structure_and_diagnostics(tmp_path: Path) -> None:
    left = CatalogRepository(tmp_path / "left")
    right = CatalogRepository(tmp_path / "right")
    left_product = _seed_catalog_product(left, "shared")
    right_product = _seed_catalog_product(right, "shared", orphan_file=True)

    right_structure = validate_product_catalog_structure("shared", repository=right)
    left_structure = validate_product_catalog_structure("shared", repository=left)
    right_diagnostics = diagnose_product_catalog(right_product, repository=right)
    left_diagnostics = diagnose_product_catalog(left_product, repository=left)

    assert right_structure["ok"] is True
    assert left_structure["ok"] is True
    assert right_diagnostics["orphan_file_count"] == 1
    assert left_diagnostics["orphan_file_count"] == 0

