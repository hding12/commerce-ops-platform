from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path, PureWindowsPath
from typing import Any


class ProductStoreError(Exception):
    """Raised when product storage fails."""


class CatalogRepository:
    """Filesystem repository for products below one explicit ``products_root``.

    The repository deliberately provides atomicity only for one ``product.json``
    file. Media files, audit records, and other product files are not part of
    the JSON replacement transaction.
    """

    def __init__(self, products_root: str | os.PathLike[str]) -> None:
        try:
            raw_root = os.fspath(products_root)
            if isinstance(raw_root, bytes):
                raise TypeError("products_root must be a text path")
            self.products_root = Path(raw_root).expanduser().resolve(strict=False)
        except (OSError, TypeError, ValueError) as exc:
            raise ProductStoreError(
                f"Invalid products root: {products_root!r}"
            ) from exc

    def product_dir(self, product_key: str) -> Path:
        """Return a validated product directory path."""
        self._validate_product_key(product_key)
        return self._safe_path(self.products_root / product_key, product_key)

    def product_json_path(self, product_key: str) -> Path:
        """Return a validated ``product.json`` path."""
        product_path = self.product_dir(product_key)
        return self._safe_path(product_path / "product.json", product_key)

    def media_dir(self, product_key: str) -> Path:
        """Return a validated product-local media directory path."""
        product_path = self.product_dir(product_key)
        return self._safe_path(product_path / "media", product_key)

    def list(self) -> list[str]:
        """List product keys whose direct product directory has ``product.json``."""
        if not self.products_root.is_dir():
            return []

        try:
            entries = self.products_root.iterdir()
            product_keys: list[str] = []
            for entry in entries:
                if not entry.is_dir():
                    continue
                try:
                    product_json = self.product_json_path(entry.name)
                    if product_json.is_file():
                        product_keys.append(entry.name)
                except ProductStoreError:
                    # An out-of-root symlink is not a product and must never be
                    # followed during enumeration.
                    continue
        except OSError as exc:
            raise ProductStoreError(
                f"Failed to list products under {self.products_root}: {exc}"
            ) from exc
        return sorted(product_keys)

    def read(self, product_key: str) -> dict[str, Any]:
        """Read and decode one product JSON document."""
        path = self.product_json_path(product_key)
        return _read_json_path(path)

    def write(self, product_key: str, payload: dict[str, Any]) -> Path:
        """Atomically replace one product JSON document."""
        path = self.product_json_path(product_key)
        return _atomic_write_json(path, payload)

    def exists(self, product_key: str) -> bool:
        """Return whether a safe product directory contains ``product.json``."""
        return self.product_json_path(product_key).is_file()

    def mtime(self, product_key: str) -> float:
        """Return the ``product.json`` modification time in seconds."""
        path = self.product_json_path(product_key)
        try:
            return path.stat().st_mtime
        except OSError as exc:
            raise ProductStoreError(f"Cannot stat product file {path}: {exc}") from exc

    def ensure(self, product_key: str) -> Path:
        """Create one new product directory and return it.

        ``exist_ok=False`` preserves the old approval behavior: attempting to
        create an already existing product is an error.
        """
        product_path = self.product_dir(product_key)
        try:
            self.products_root.mkdir(parents=True, exist_ok=True)
            product_path.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise ProductStoreError(
                f"Cannot create product directory {product_path}: {exc}"
            ) from exc
        return product_path

    @staticmethod
    def _validate_product_key(product_key: str) -> None:
        if not isinstance(product_key, str):
            raise ProductStoreError("product_key must be a string")
        if not product_key:
            raise ProductStoreError("product_key must not be empty")
        if product_key in {".", ".."}:
            raise ProductStoreError(f"Invalid product_key: {product_key!r}")
        if "\x00" in product_key:
            raise ProductStoreError("product_key must not contain NUL")
        if "/" in product_key or "\\" in product_key:
            raise ProductStoreError(
                f"product_key must be one path segment: {product_key!r}"
            )

        path = Path(product_key)
        windows_path = PureWindowsPath(product_key)
        if path.is_absolute() or windows_path.is_absolute() or windows_path.drive:
            raise ProductStoreError(f"product_key must be relative: {product_key!r}")

    def _safe_path(self, path: Path, product_key: str) -> Path:
        try:
            resolved = path.resolve(strict=False)
            resolved.relative_to(self.products_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ProductStoreError(
                f"Product path escapes products root for key {product_key!r}: {path}"
            ) from exc
        return path


def _read_json_path(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ProductStoreError(f"Product file not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ProductStoreError(f"Failed to read product file {path}: {exc}") from exc


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    temporary_path: Path | None = None
    try:
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        return path
    except Exception as exc:
        if isinstance(exc, ProductStoreError):
            raise
        raise ProductStoreError(f"Failed to write product file {path}: {exc}") from exc
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def _default_repository() -> CatalogRepository:
    from runtime.paths import products_root

    return CatalogRepository(products_root())


# Compatibility layer for existing callers. Keeping these as functions (and
# keeping their path lookup patchable) is intentional: older modules and tests
# import these names directly instead of receiving a repository explicitly.
def product_dir(product_key: str) -> Path:
    return _default_repository().product_dir(product_key)


def product_json_path(product_key: str) -> Path:
    return product_dir(product_key) / "product.json"


def read_product(product_key: str) -> dict[str, Any]:
    return _read_json_path(product_json_path(product_key))


def list_products() -> list[str]:
    """List all product keys from the default workspace state directory."""
    return _default_repository().list()


def ensure_product_dir(product_key: str) -> Path:
    path = product_dir(product_key)
    try:
        path.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise ProductStoreError(
            f"Cannot create product directory {path}: {exc}"
        ) from exc
    return path


def write_product(product_key: str, payload: dict[str, Any]) -> Path:
    return _atomic_write_json(product_json_path(product_key), payload)
