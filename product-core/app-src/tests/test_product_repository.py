"""Tests for the product file repository."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from product_core_app.config import AppConfig
from product_core_app.repositories.product_repository import (
    ProductNotFoundError,
    ProductRepository,
    ProductRepositoryError,
)
from runtime.product_store import CatalogRepository, ProductStoreError


def test_list_product_keys_reads_workspace_products(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "shawl-acrylic-black-001").mkdir(parents=True)
    (products / "shawl-acrylic-black-001" / "product.json").write_text(
        json.dumps({"product_key": "shawl-acrylic-black-001"}),
        encoding="utf-8",
    )

    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    assert repo.list_product_keys() == ["shawl-acrylic-black-001"]


def test_read_product_returns_json_dict(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "p1").mkdir(parents=True)
    payload = {"product_key": "p1", "product_type": "shawl", "facts": {"color": "black"}}
    (products / "p1" / "product.json").write_text(json.dumps(payload), encoding="utf-8")

    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    assert repo.read_product("p1") == payload


def test_list_product_keys_ignores_dotfiles(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "p1").mkdir(parents=True)
    (products / "p1" / "product.json").write_text(
        json.dumps({"product_key": "p1"}), encoding="utf-8"
    )
    (products / ".DS_Store").write_text("garbage")

    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    assert repo.list_product_keys() == ["p1"]


def test_read_missing_product_raises(tmp_path: Path) -> None:
    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    with pytest.raises(ProductNotFoundError, match="nonexistent"):
        repo.read_product("nonexistent")


def test_exists_returns_true_for_existing(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "p1").mkdir(parents=True)
    (products / "p1" / "product.json").write_text("{}", encoding="utf-8")
    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    assert repo.exists("p1") is True
    assert repo.exists("nope") is False


def test_product_json_path_returns_product_json_path(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "p1").mkdir(parents=True)
    product_path = products / "p1" / "product.json"
    product_path.write_text("{}", encoding="utf-8")

    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))

    assert repo.product_json_path("p1") == product_path


def test_list_product_paths_returns_product_json_paths(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    for product_key in ("p2", "p1"):
        product_dir = products / product_key
        product_dir.mkdir(parents=True)
        (product_dir / "product.json").write_text("{}", encoding="utf-8")

    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))

    assert repo.list_product_paths() == [
        products / "p1" / "product.json",
        products / "p2" / "product.json",
    ]


def test_product_mtime_is_positive(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "p1").mkdir(parents=True)
    product_path = products / "p1" / "product.json"
    product_path.write_text("{}", encoding="utf-8")
    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    assert repo.product_mtime("p1") == product_path.stat().st_mtime


def test_list_product_keys_empty_when_no_products(tmp_path: Path) -> None:
    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    assert repo.list_product_keys() == []


@pytest.mark.parametrize(
    "method_name",
    ("read_product", "exists", "product_json_path", "product_mtime"),
)
@pytest.mark.parametrize("product_key", ("", "../outside", "nested/key", r"nested\key"))
def test_invalid_product_key_maps_to_repository_error(
    tmp_path: Path,
    method_name: str,
    product_key: str,
) -> None:
    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))

    with pytest.raises(ProductRepositoryError) as exc_info:
        getattr(repo, method_name)(product_key)

    assert not isinstance(exc_info.value, ProductNotFoundError)
    assert "product_key" in str(exc_info.value)


def test_corrupt_json_maps_to_repository_error(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "p1").mkdir(parents=True)
    (products / "p1" / "product.json").write_text("{not valid json", encoding="utf-8")
    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))

    with pytest.raises(ProductRepositoryError) as exc_info:
        repo.read_product("p1")

    assert not isinstance(exc_info.value, ProductNotFoundError)
    assert "Failed to read product file" in str(exc_info.value)


@pytest.mark.parametrize(
    ("public_method", "store_method", "arguments"),
    (
        ("list_product_keys", "list", ()),
        ("read_product", "read", ("p1",)),
        ("exists", "exists", ("p1",)),
        ("product_json_path", "product_json_path", ("p1",)),
        ("product_mtime", "mtime", ("p1",)),
    ),
)
def test_non_missing_store_errors_map_to_repository_error(
    tmp_path: Path,
    public_method: str,
    store_method: str,
    arguments: tuple[object, ...],
) -> None:
    store = Mock(spec=CatalogRepository)
    store.products_root = tmp_path / "state" / "products"
    getattr(store, store_method).side_effect = ProductStoreError("storage backend unavailable")
    repo = ProductRepository(store)

    with pytest.raises(ProductRepositoryError) as exc_info:
        getattr(repo, public_method)(*arguments)

    assert not isinstance(exc_info.value, ProductNotFoundError)
    assert str(exc_info.value) == "storage backend unavailable"


def test_list_product_paths_maps_path_store_error_to_repository_error(tmp_path: Path) -> None:
    store = Mock(spec=CatalogRepository)
    store.products_root = tmp_path / "state" / "products"
    store.list.return_value = ["p1"]
    store.product_json_path.side_effect = ProductStoreError("path backend unavailable")
    repo = ProductRepository(store)

    with pytest.raises(ProductRepositoryError) as exc_info:
        repo.list_product_paths()

    assert not isinstance(exc_info.value, ProductNotFoundError)
    assert str(exc_info.value) == "path backend unavailable"
