"""S5-03B 商品「库存与成本」页壳（商品详情「运营 / 库存与成本」任务区）。

本 router 只负责**渲染中文页面壳**：固定商品身份栏 + V2 分组侧栏 + 库存与成本
任务区。不做业务判断、不读取运行态、不直接操作 Repository / 文件 / API：模板只
透出 ``data-product-key`` / ``data-section``，动态内容（身份、缩略图、SKU 库存 /
占用 / 剩余、入库出库盘点、成本与库存历史、重分配、BLOCKED 修复提示）一律由随包
前端 ES Module（``static/js/inventory.js``）经冻结 API 载入与写回，页面状态以
服务端为准，刷新后恢复。

路由合同（页面层）：

- ``GET /products/{product_key}/inventory``：库存与成本任务区页壳。
- 非法 ``product_key`` 一律安全 404（不回显路径/输入），商品真实归属与存在性由
  后续查询 API 判定。

安全边界：本 router 只读渲染，只接受已通过安全中间件（可信回环代理身份 + 角色
解析）的请求；写操作由前端携带 CSRF / Idempotency-Key 调用受 Capability 保护的
冻结 API（后端 Capability 才是权威边界，本页不提供任何隐藏写控件或表单回退）。
Viewer 角色在服务端给出中文只读说明，本页壳不渲染任何写按钮或输入框。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from . import NAVIGABLE_PRODUCT_KEY_RE, page_context, product_nav_targets, templates

router = APIRouter()


def _require_safe_product_key(product_key: str) -> None:
    """非法 product_key 安全 404（不携带 detail，异常处理器不回显输入）。"""
    if NAVIGABLE_PRODUCT_KEY_RE.fullmatch(product_key) is None:
        raise HTTPException(status_code=404)


@router.get("/products/{product_key}/inventory", include_in_schema=False)
def inventory_section(request: Request, product_key: str):
    """「库存与成本」任务区页壳。

    product_key 透出到模板 data 属性（经转义），交由查询 API 判定归属、存在性与
    权限；本页只渲染骨架，不把 product_key 当路径使用。
    """
    _require_safe_product_key(product_key)
    return templates.TemplateResponse(
        request,
        "product_inventory.html",
        page_context(
            request,
            product_key=product_key,
            section="inventory",
            # 商品列表 / 商品资料 / 款式与变体锚点 / 图片四区：只含本 app 已注册路由。
            **product_nav_targets(request, product_key),
        ),
    )
