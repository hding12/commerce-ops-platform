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
    try:
        assets = frontend_entry()
        status_code = 200
    except FrontendAssetsUnavailable:
        assets = {"entry": None, "styles": [], "preloads": [], "build_id": "unavailable"}
        status_code = 503
    response = templates.TemplateResponse(
        request,
        "react_preview.html",
        {**page_context(request), "assets": assets},
        status_code=status_code,
    )
    response.headers["Cache-Control"] = "no-store"
    return response
