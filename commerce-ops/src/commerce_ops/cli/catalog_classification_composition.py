"""Production composition helpers for catalogue navigation classification."""

from __future__ import annotations

from commerce_ops.application.product.catalog_classification import CatalogClassificationService
from commerce_ops.infrastructure.sqlite.catalog_classification import SQLiteCatalogClassificationStore


def build_catalog_classification_service(runtime: object) -> CatalogClassificationService:
    """Return the service bound to Runtime's shared DB, lock, gate and product query."""
    return CatalogClassificationService(
        store=SQLiteCatalogClassificationStore(runtime.database, runtime.audit_repository),
        gate=runtime.maintenance_gate,
        write_lock=runtime.lock,
        product_catalog=runtime.product_catalog_query,
    )


__all__ = ["build_catalog_classification_service"]
