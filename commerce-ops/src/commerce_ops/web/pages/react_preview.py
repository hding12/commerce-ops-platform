"""Thin React preview shell; the existing Jinja pages remain authoritative."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from ..frontend_assets import FrontendAssetsUnavailable, frontend_entry
from . import page_context, templates


router = APIRouter()


@router.get("/preview/react", include_in_schema=False, name="react_preview")
@router.get("/preview/react/{path:path}", include_in_schema=False)
def react_preview(request: Request, path: str = "") -> HTMLResponse:
    from ..api.grant_admin import browser_admin
    if path.strip("/") in ("settings/authorizations", "settings/api-usage"):
        browser_admin(request)
    try:
        assets = frontend_entry()
        status_code = 200
    except FrontendAssetsUnavailable:
        assets = {"entry": None, "styles": [], "preloads": [], "build_id": "unavailable"}
        status_code = 503
    response = templates.TemplateResponse(
        request,
        "react_preview.html",
        {**page_context(request), "assets": assets,
         "catalog_list": path.strip("/") == "products",
         "archived_list": "archived" in request.query_params.getlist("view"),
         "app_base": "/" if getattr(request.app.state, "ui_release_type", "legacy") == "react" else "/preview/react",
         "page_title": "Commerce Ops" if getattr(request.app.state, "ui_release_type", "legacy") == "react" else "React 预览",
         "page_capabilities": {
             "catalog": bool(getattr(request.app.state, "catalog_pages_enabled", False)),
             "intake": bool(getattr(request.app.state, "intake_pages_enabled", False)),
             "channel": bool(getattr(request.app.state, "channel_pages_enabled", False)),
             "sales": bool(getattr(request.app.state, "sales_pages_enabled", False)),
             "grants": bool(getattr(request.app.state, "grants_enabled", False) and request.state.role.value == "admin"),
             "finance": bool(getattr(request.app.state, "finance_pages_enabled", False)),
             "promotions": bool(getattr(request.app.state, "promotions_pages_enabled", False)),
             "market": bool(getattr(request.app.state, "market_enabled", False)),
             "ads": bool(getattr(request.app.state, "ads_pages_enabled", False)),
         }},
        status_code=status_code,
    )
    response.headers["Cache-Control"] = "no-store"
    return response
