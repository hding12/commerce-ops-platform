"""Web page routes — server-rendered HTML."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import jinja2
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader

from product_core_app.repositories.product_repository import (
    ProductNotFoundError,
    ProductRepository,
)
from product_core_app.services.catalog_service import (
    build_catalog_facets,
    search_catalog_items,
)
from product_core_app.services.catalog_structure_reader import (
    CatalogStructureReadError,
)
from product_core_app.services.inventory_read_model_service import (
    InventoryReadModelService,
)
from product_core_app.services.product_read_model_service import (
    build_product_read_model,
)

_templates_dir = Path(__file__).resolve().parent / "templates"
_jinja_env = Environment(
    loader=FileSystemLoader(str(_templates_dir)),
    auto_reload=False,
)


def _render(name: str, context: dict) -> HTMLResponse:
    template = _jinja_env.get_template(name)
    html = template.render(context)
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


def _media_url(request: Request, source_path: str) -> str:
    if not source_path:
        return ""
    try:
        version = Path(source_path).stat().st_mtime_ns
    except OSError:
        version = 0
    return (
        f"{request.app.url_path_for('media_file')}?path={quote(source_path, safe='')}"
        f"&v={version}"
    )


router = APIRouter()

# Static files
_static_dir = Path(__file__).resolve().parent / "static"
if _static_dir.is_dir():
    from fastapi.staticfiles import StaticFiles
    # Mounted in main.py


@router.get("/", response_class=HTMLResponse)
async def catalog_page(request: Request, q: str | None = None, product_type: str | None = None):
    repo = request.app.state.product_repository
    items = search_catalog_items(repo, query=q, product_type=product_type)
    facets = build_catalog_facets(repo)
    return _render(
        "catalog.html",
        {"request": request, "items": items, "facets": facets,
         "query": q or "", "selected_type": product_type or "",
         "media_url": lambda path: _media_url(request, path)},
    )


@router.get("/products/{product_key}", response_class=HTMLResponse)
async def product_detail_page(product_key: str, request: Request):
    repo = request.app.state.product_repository
    try:
        product = repo.read_product(product_key)
    except ProductNotFoundError:
        raise HTTPException(status_code=404, detail=f"Product '{product_key}' not found")

    product_path = str(repo.product_json_path(product_key))
    # The page only assembles the read model plus safe media URLs.  The shared
    # inventory repository/service injected from app.state are used strictly
    # read-only; no initialize/reconcile/adjust/cache write/SQL happens here.
    inventory_service = InventoryReadModelService(
        request.app.state.inventory_repository,
        request.app.state.inventory_service,
    )
    try:
        model = build_product_read_model(
            product, product_path,
            product_key=product_key, source_mtime=repo.product_mtime(product_key),
            inventory_service=inventory_service,
            media_url_builder=lambda path: _media_url(request, path),
        )
    except CatalogStructureReadError:
        from fastapi.responses import HTMLResponse
        html = _render(
            "product_structure_error.html",
            {"request": request, "product_key": product_key},
        )
        return HTMLResponse(content=html.body.decode() if hasattr(html, 'body') else html, status_code=409)

    return _render(
        "product_detail.html",
        {
            "request": request,
            "model": model,
            "product_key": product_key,
            "product_media_base_path": (
                f"/api/products/{quote(product_key, safe='')}"
            ),
            "media_url": lambda path: _media_url(request, path),
        },
    )
