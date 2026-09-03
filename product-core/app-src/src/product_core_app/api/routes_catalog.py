"""Catalog API routes."""
from __future__ import annotations

from fastapi import APIRouter, Request

from product_core_app.services.catalog_service import build_catalog_facets, build_catalog_items

router = APIRouter()


@router.get("/catalog")
async def get_catalog(request: Request):
    repo = request.app.state.product_repository
    items = build_catalog_items(repo)
    # Strip internal-only fields from API response
    clean = []
    for item in items:
        item.pop("_searchable_text", None)
        clean.append(item)
    return {"items": clean}


@router.get("/catalog/facets")
async def get_catalog_facets(request: Request):
    repo = request.app.state.product_repository
    return build_catalog_facets(repo)
