"""Product detail API routes."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from product_core_app.repositories.product_repository import (
    ProductNotFoundError,
    ProductRepository,
)
from product_core_app.services.catalog_structure_reader import (
    CatalogStructureReadError,
)
from product_core_app.services.product_read_model_service import (
    build_product_read_model,
)

router = APIRouter()


@router.get("/products/{product_key}")
async def get_product_detail(product_key: str, request: Request):
    repo = request.app.state.product_repository
    try:
        product = repo.read_product(product_key)
    except ProductNotFoundError:
        raise HTTPException(status_code=404, detail=f"Product '{product_key}' not found")

    product_path = str(repo.product_json_path(product_key))
    try:
        return build_product_read_model(product, product_path)
    except CatalogStructureReadError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/products/{product_key}/raw")
async def get_product_raw(product_key: str, request: Request):
    config = request.app.state.config
    if not config.debug:
        raise HTTPException(status_code=404, detail="Raw endpoint is only available in debug mode")

    repo = request.app.state.product_repository
    try:
        return repo.read_product(product_key)
    except ProductNotFoundError:
        raise HTTPException(status_code=404, detail=f"Product '{product_key}' not found")
