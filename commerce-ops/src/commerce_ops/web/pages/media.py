"""S4-03A 商品图片管理页壳（商品详情「图片 / 记录-诊断」任务区）。

本 router 只负责渲染**中文页面壳**：固定商品身份栏 + V2 分组侧栏 + 四个独立任务区
（素材库 / 详情图 / 主图版本 / 诊断）。不做业务判断、不读取运行态、不直接操作
Repository / 文件 / API：模板只透出 ``data-product-key`` / ``data-section``，
动态内容（缩略图、名称、状态、统计、列表）一律由后续图片功能经冻结 API 载入，
页面状态以服务端为准，刷新后恢复。

路由合同（页面层）：

- ``GET /products/{product_key}/media``：重定向到 ``.../media/gallery``。
- ``GET /products/{product_key}/media/{section}``：只接受 ``gallery`` /
  ``detail`` / ``hero`` / ``diagnostics`` 四段；其余或非法 ``product_key``
  一律安全 404（不回显路径/输入），商品真实归属与存在性由后续查询 API 判定。

安全边界：本 router 只读渲染，只接受已通过安全中间件（可信回环代理身份 + 角色
解析）的请求；写操作由前端携带 CSRF / Idempotency-Key 调用受 Capability 保护的
冻结 API。Viewer 角色在服务端给出中文只读说明，本页壳不提供任何写按钮或文件
输入（隐藏按钮不代表授权，后端 Capability 才是权威边界）。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import NAVIGABLE_PRODUCT_KEY_RE, page_context, product_nav_targets, templates

router = APIRouter()

# 图片管理页的四个任务区；其它任何 section 值一律安全 404。
MEDIA_SECTIONS: tuple[str, ...] = ("gallery", "detail", "hero", "diagnostics")


def _require_safe_product_key(product_key: str) -> None:
    """非法 product_key 安全 404（不携带 detail，异常处理器不回显输入）。"""
    if NAVIGABLE_PRODUCT_KEY_RE.fullmatch(product_key) is None:
        raise HTTPException(status_code=404)


@router.get("/products/{product_key}/media", include_in_schema=False)
def media_root(product_key: str):
    """商品图片入口：默认进入素材库（gallery）任务区。"""
    _require_safe_product_key(product_key)
    return RedirectResponse(
        url=f"/products/{product_key}/media/gallery", status_code=307
    )


@router.get("/products/{product_key}/media/{section}", include_in_schema=False)
def media_section(request: Request, product_key: str, section: str):
    """单个图片任务区页壳（gallery / detail / hero / diagnostics）。

    section 不在白名单（含大小写不匹配）同样安全 404，不回显输入。
    """
    _require_safe_product_key(product_key)
    if section not in MEDIA_SECTIONS:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request,
        "product_media.html",
        page_context(
            request,
            product_key=product_key,
            section=section,
            # 商品列表 / 商品资料 / 款式与变体锚点 / 库存与成本：只含本 app 已注册路由。
            **product_nav_targets(request, product_key),
        ),
    )
