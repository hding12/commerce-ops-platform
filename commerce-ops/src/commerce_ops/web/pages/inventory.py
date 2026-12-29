"""旧版商品库存地址转至渠道库存。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from . import NAVIGABLE_PRODUCT_KEY_RE

router = APIRouter()


def _require_safe_product_key(product_key: str) -> None:
    """非法 product_key 安全 404（不携带 detail，异常处理器不回显输入）。"""
    if NAVIGABLE_PRODUCT_KEY_RE.fullmatch(product_key) is None:
        raise HTTPException(status_code=404)


@router.get("/products/{product_key}/inventory", include_in_schema=False)
def inventory_section(request: Request, product_key: str):
    from fastapi.responses import RedirectResponse
    _require_safe_product_key(product_key)
    return RedirectResponse("/channel/inventory", status_code=307)
