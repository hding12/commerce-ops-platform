"""Product data repository — reads workspace/state/products/<product_key>/product.json."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, TypeVar

from product_core_app.config import AppConfig
from runtime.product_store import CatalogRepository, ProductStoreError


_T = TypeVar("_T")


class ProductRepositoryError(Exception):
    """Raised when the product repository cannot complete an operation."""


class ProductNotFoundError(ProductRepositoryError):
    """Raised when a product is not found on disk."""


class ProductRepository:
    """Compatibility adapter over the shared catalog repository."""

    def __init__(self, repository: CatalogRepository | AppConfig) -> None:
        if isinstance(repository, AppConfig):
            repository = CatalogRepository(repository.products_dir)
        self._catalog_repository = repository

    @property
    def catalog_repository(self) -> CatalogRepository:
        """Return the underlying catalog repository."""
        return self._catalog_repository

    def list_product_keys(self) -> list[str]:
        """Return sorted list of product keys (directory names)."""
        return self._call_store(self._catalog_repository.list)

    def list_product_paths(self) -> list[Path]:
        """Return list of product.json paths."""
        return [
            self._call_store(
                lambda key=product_key: self._catalog_repository.product_json_path(key),
                product_key=product_key,
            )
            for product_key in self.list_product_keys()
        ]

    def exists(self, product_key: str) -> bool:
        return self._call_store(
            lambda: self._catalog_repository.exists(product_key),
            product_key=product_key,
        )

    def read_product(self, product_key: str) -> dict[str, Any]:
        """Read and return the product.json for *product_key*."""
        return self._call_store(
            lambda: self._catalog_repository.read(product_key),
            product_key=product_key,
        )

    def product_mtime(self, product_key: str) -> float:
        """Return the file modification time as a float."""
        return self._call_store(
            lambda: self._catalog_repository.mtime(product_key),
            product_key=product_key,
        )

    def product_json_path(self, product_key: str) -> Path:
        """Return the validated product.json path for *product_key*."""
        return self._call_store(
            lambda: self._catalog_repository.product_json_path(product_key),
            product_key=product_key,
        )

    def _call_store(
        self,
        operation: Callable[[], _T],
        *,
        product_key: str | None = None,
    ) -> _T:
        try:
            return operation()
        except ProductStoreError as exc:
            if str(exc).startswith("Product file not found:"):
                if product_key is None:
                    raise ProductNotFoundError(str(exc)) from exc
                try:
                    path = self._catalog_repository.product_json_path(product_key)
                except ProductStoreError:
                    path = (
                        self._catalog_repository.products_root
                        / str(product_key)
                        / "product.json"
                    )
                raise ProductNotFoundError(
                    f"Product '{product_key}' not found at {path}"
                ) from exc
            raise ProductRepositoryError(str(exc)) from exc
