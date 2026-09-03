"""Product Browser application factory.

Usage:
    uvicorn product_core_app.main:create_app --factory
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from core.inventory.service import InventoryService
from product_core_app.config import AppConfig
from product_core_app.repositories.product_repository import ProductRepository
from runtime.inventory_repository import InventoryRepository
from runtime.product_store import CatalogRepository


def create_app(config: AppConfig | None = None) -> FastAPI:
    if config is None:
        config = AppConfig()

    app = FastAPI(title="Product Browser", version="0.1.0")
    app.state.config = config
    catalog_repository = CatalogRepository(config.products_dir)
    app.state.product_store = catalog_repository
    app.state.catalog_repository = catalog_repository
    app.state.product_repository = ProductRepository(catalog_repository)

    # Shared, isolated inventory repositories/service bound to this workspace.
    # Constructing these must never create the inventory directory, DB, WAL,
    # SHM or lock; storage is only created by an explicit write transaction.
    inventory_repository = InventoryRepository(db_path=config.inventory_db_path)
    inventory_service = InventoryService(
        catalog_repository=catalog_repository,
        inventory_repository=inventory_repository,
    )
    app.state.inventory_repository = inventory_repository
    app.state.inventory_service = inventory_service

    # Ensure runtime directories exist
    config.browser_cache_dir.mkdir(parents=True, exist_ok=True)
    config.browser_logs_dir.mkdir(parents=True, exist_ok=True)

    # Mount static files
    static_dir = Path(__file__).resolve().parent / "web" / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Health check
    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    # API routes
    from product_core_app.api.routes_catalog import router as catalog_router
    from product_core_app.api.routes_inventory import router as inventory_router
    from product_core_app.api.routes_products import router as products_router
    from product_core_app.api.routes_media import router as media_router
    from product_core_app.web.routes_pages import router as pages_router

    app.include_router(catalog_router, prefix="/api")
    app.include_router(products_router, prefix="/api")
    app.include_router(media_router, prefix="/api")
    app.include_router(inventory_router, prefix="/api")
    app.include_router(pages_router)

    return app
