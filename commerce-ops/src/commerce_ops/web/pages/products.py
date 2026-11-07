"""S7 商品库修复：商品目录列表页与 ``/products/{product_key}`` 落地页。

本 router 只负责把**既有 Application 只读查询服务**（``ProductCatalogQueryService``）
的权威投影渲染为中文服务端页面；不复制业务规则、不直接操作 Repository / 文件 /
环境变量、不读数据根、不按 revision 目录名或哈希推断“最新”：

- ``GET /products``：全部商品列表（名称 / 缩略图 / 类型 / 款式与变体计数 +
  图片与库存管理入口）。
- ``GET /products/{product_key}``：商品落地页（固定身份栏 + 分区导航 + 款式/变体
  结构），供商品入库 Apply 返回的 ``product_url`` 真实打开。
- ``GET /api/v1/products/catalog``：全局活动商品只读 JSON 列表（与页面同组注册），
  供渠道运营新建上架计划从全局商品目录选品；与页面共用同一 Application 查询服务
  与 READ 身份，不新增任何写面。

数据来源与生命周期：页面路由调用注入的 ``CatalogQueryProtocol``（production =
``ProductCatalogQueryService``，其 Repository / 解码 Port 由组合根注入）。授权
（``Capability.READ``）与活动 Revision 判定都在 Application 层完成；本层只做
URL 组装、中文标签与模板渲染。

路由注册与既有页面纪律一致：只有组合根**显式注入**目录查询服务时才注册本组
（``create_app(..., product_catalog=...)``）；未注入时本组整体不注册，既有 Web
行为不变。

导航只渲染**真实可用路由**：图片 / 库存 / 商品入库入口按 ``create_app`` 实际
装配的页面组（``app.state.*_pages_enabled``）判定，未装配时不出现在页面，
**不产生死链接**。

安全边界：本 router 只读渲染，只接受已通过安全中间件（可信回环代理身份 + 角色
解析）的请求；不提供任何写按钮、表单或文件输入。模板输出自动转义，错误状态使用
稳定中文说明，不回显底层异常文本、路径或输入原文。
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Final, Protocol, runtime_checkable
from urllib.parse import quote

from fastapi import APIRouter, Request

from commerce_ops.application.contracts import (
    CommerceOpsError,
    ErrorCode,
    NotFoundError,
    PermissionDeniedError,
)

from ..deps import web_execution_context
from ..errors import http_status_for
from . import page_context, page_groups, product_nav_targets, templates

logger = logging.getLogger("commerce_ops.web")

__all__ = ["CatalogQueryProtocol", "create_products_router"]

#: Gallery 受控媒体读取路径（与 ``web.api.media_gallery.API_PREFIX`` 一致；
#: 本模块沿用同一冻结端点，不新增媒体路由）。
GALLERY_MEDIA_PATH = "/api/v1/products/{product_key}/gallery/{sha256}"

#: 全局商品目录只读 JSON 列表端点（S7 商品库修复）：与商品库页面同组注册
#: （仅当 ``create_app`` 注入 ``product_catalog`` 时存在），供渠道新建计划从全局
#: 商品目录选品；只经注入的 Application 只读服务与既有 READ 身份，不读文件 /
#: 环境变量 / Repository，不提供任何写面。响应 ``{data:{items:[CatalogProductSummary
#: 公开投影…]}}``：``product_key`` / ``name``（es-CL 正式名）/ ``revision_id`` /
#: ``status`` / 计数 / ``thumbnail_sha256``；空库返回 ``items: []``。
CATALOG_PATH: Final[str] = "/api/v1/products/catalog"
PRODUCT_DETAIL_JSON_PATH: Final[str] = "/api/v1/products/{product_key}/detail"

#: 商品状态 token → 中文标签（``active`` 统一为「启用中」；未知 token 明确标注未知
#: 状态并保留原文，不伪造翻译、不静默吞掉）。
PRODUCT_STATUS_ZH: dict[str, str] = {
    "active": "启用中",
    "stopping": "停售中",
    "stopped": "已停售",
    "archived": "已归档",
}

#: 款式 / 变体状态 token → 中文标签（``active`` 统一为「启用中」；未知 token 明确
#: 标注未知状态并保留原文）。
ITEM_STATUS_ZH: dict[str, str] = {
    "active": "启用中",
    "archived": "已归档",
}

#: 无法识别的状态 token 统一前缀（不静默吞掉未知状态）。
UNKNOWN_STATUS_TEXT: Final[str] = "未知状态"

# 商品目录只显示受控的人类可读类型名；未知 key 明确落到“未分类”，避免把
# AI/兼容占位 token 当成正式商品类型暴露给运营人员。Application 投影若已带
# label_es/label_zh/product_type_label，优先使用其正式标签。
PRODUCT_TYPE_LABELS: Final[dict[str, str]] = {
    "alfombras": "地垫 / ALFOMBRA LIMPIA PIE",
    "ai-unclassified": "未分类",
}

#: 商品详情页图片导航的**固定顺序**与中文标签（主图版本 → 详情图 → 素材库）。
#: 与 static/js/product_detail.js 的 ``IMAGE_NAV_ORDER`` / ``IMAGE_NAV_LABELS`` 一致。
IMAGE_NAV_ORDER: Final[tuple[str, ...]] = ("hero", "detail", "gallery")
IMAGE_NAV_LABELS: Final[dict[str, str]] = {
    "hero": "主图版本",
    "detail": "详情图",
    "gallery": "素材库",
}

# 稳定中文错误说明（不含任何输入原文 / 路径 / 异常文本）。
_LIST_ERROR_TEXT = "商品列表暂时无法读取：服务端商品数据不一致或存储不可用。"
_DETAIL_ERROR_TEXT = "商品资料暂时无法读取：服务端商品数据不一致或存储不可用。"
_NOT_FOUND_TEXT = "未找到该商品：可能尚未入库，或商品标识已变更。"
_FORBIDDEN_TEXT = "当前身份没有查看商品资料的权限。"
_UNEXPECTED_TEXT = "页面渲染发生未预期的内部错误。"


@runtime_checkable
class CatalogQueryProtocol(Protocol):
    """商品目录只读查询运行时协议（production = ``ProductCatalogQueryService``）。

    只暴露两个只读方法；组合根在 ``create_app`` 构造前校验注入对象满足本协议，
    非法 / 缺失形态 fail-closed（不半启用商品库页面）。
    """

    def list_products(self, context: object) -> object:
        """返回全部商品的活动 Revision 列表投影。"""
        ...

    def get_product(self, product_key: object, context: object) -> object:
        """返回单个商品的活动 Revision 落地页投影。"""
        ...


# ---------------------------------------------------------------------------
# 视图组装（Application DTO → 模板安全的 URL / 标签字典）
# ---------------------------------------------------------------------------


def _thumbnail_url(product_key: str, sha256: str | None, *, media_available: bool) -> str | None:
    """缩略图 URL：只在媒体组已装配且 sha256 存在时给出（否则中性占位）。"""
    if not media_available or not sha256:
        return None
    return GALLERY_MEDIA_PATH.format(
        product_key=quote(product_key, safe=""), sha256=sha256
    )


def _status_label(value: str, table: Mapping[str, str]) -> str:
    """状态 token → 中文标签；未知 / 空 token 明确标注未知状态（保留原文 token）。"""
    if not isinstance(value, str) or not value:
        return UNKNOWN_STATUS_TEXT
    label = table.get(value)
    if label is None:
        return f"{UNKNOWN_STATUS_TEXT}（{value}）"
    return label


def _summary_view(item: Mapping[str, Any], *, targets: Mapping[str, str | None]) -> dict[str, Any]:
    """把 ``CatalogProductSummary.to_public()`` 投影转为模板视图字典。

    ``targets`` 来自 ``product_nav_targets``：只含当前 app 已注册且 key 可导航的
    图片 / 库存 / 详情入口；缺失即为 None（模板据此省略或标注未启用）。
    """
    product_key = item["product_key"]
    media_url = targets["nav_media_gallery_url"]
    type_key = item.get("product_type_key")
    type_label = (
        item.get("product_type_label")
        or item.get("label_es")
        or item.get("product_type_label_es")
        or (PRODUCT_TYPE_LABELS.get(type_key) if isinstance(type_key, str) else None)
        or (f"未知类型（{type_key}）" if isinstance(type_key, str) and type_key else "未分类")
    )
    return {
        "product_key": product_key,
        "name": item["name"],
        "product_type_key": type_key,
        "product_type_label": type_label,
        "status": item["status"],
        "status_label": _status_label(item["status"], PRODUCT_STATUS_ZH),
        "revision_id": item["revision_id"],
        "revision_number": item["revision_number"],
        "intake_created_at": item.get("intake_created_at"),
        "style_count": item["style_count"],
        "variant_count": item["variant_count"],
        "active_variant_count": item["active_variant_count"],
        "detail_url": targets["nav_product_detail_url"],
        "styles_url": targets["nav_styles_url"],
        "thumbnail_url": _thumbnail_url(
            product_key,
            item["thumbnail_sha256"],
            media_available=media_url is not None,
        ),
        "thumbnail_state": "available" if item.get("thumbnail_sha256") else "missing",
        "thumbnail_hero_version_name": item.get("thumbnail_hero_version_name"),
        "media_url": media_url,
        "media_detail_url": targets["nav_media_detail_url"],
        "media_hero_url": targets["nav_media_hero_url"],
        "media_diagnostics_url": targets["nav_media_diagnostics_url"],
        "inventory_url": targets["nav_inventory_url"],
        "sales_packaging_url": targets.get("nav_sales_packaging_url"),
    }


def _order_catalog_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按首版入库时间倒序排序；缺失时间置后，时间相同时按 key 升序。"""
    def sort_key(item: Mapping[str, Any]) -> tuple[int, float, str]:
        value = item.get("intake_created_at")
        if isinstance(value, str):
            try:
                created_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if created_at.tzinfo is not None and created_at.utcoffset() is not None:
                    return (0, -created_at.astimezone(timezone.utc).timestamp(), str(item.get("product_key", "")))
            except (OverflowError, ValueError):
                pass
        return (1, 0.0, str(item.get("product_key", "")))

    return sorted(items, key=sort_key)


def _variant_view(variant: Mapping[str, Any]) -> dict[str, Any]:
    """变体视图：身份 / 维度 / 状态 / 详情图计数。

    ``variant_id`` 随页面壳透传（只作为媒体预览的匹配键，模板不展示）；媒体预览由
    前端按既有只读接口（media-workspace / hero-versions）组合，本层不推断主图、
    不新增 DTO 字段。
    """
    color = variant.get("color") or None
    size = variant.get("size") or None
    dimensions = [value for value in (color, size) if value]
    return {
        "variant_id": variant["variant_id"],
        "variant_key": variant["variant_key"],
        "name": variant.get("name"),
        "status": variant["status"],
        "status_label": _status_label(variant["status"], ITEM_STATUS_ZH),
        "dimensions_label": " · ".join(dimensions) if dimensions else "默认",
        "color": color,
        "color_label": color or "未填写颜色",
        "size": size,
        "size_label": size or "未填写尺码",
        "media_count": variant["media_count"],
    }


def _style_view(style: Mapping[str, Any]) -> dict[str, Any]:
    variants = [_variant_view(variant) for variant in style["variants"]]
    color_groups: list[dict[str, Any]] = []
    groups_by_color: dict[str, dict[str, Any]] = {}
    archived_variants: list[dict[str, Any]] = []
    archived_style = style["status"] == "archived"
    for variant in variants:
        if archived_style or variant["status"] == "archived":
            archived_variants.append(variant)
            continue
        color_key = unicodedata.normalize("NFKC", variant["color"] or "").casefold()
        group = groups_by_color.get(color_key)
        if group is None:
            group = {
                "color": variant["color"],
                "color_label": variant["color_label"],
                "variants": [],
            }
            groups_by_color[color_key] = group
            color_groups.append(group)
        group["variants"].append(variant)
    return {
        "style_key": style["style_key"],
        "name": style["name"],
        "status": style["status"],
        "status_label": _status_label(style["status"], ITEM_STATUS_ZH),
        "variant_count": style["variant_count"],
        "active_variant_count": style["active_variant_count"],
        # 保留原始投影字段，供兼容消费者和既有页面行为使用；新模板使用分组字段。
        "variants": variants,
        "color_groups": color_groups,
        "archived_variants": archived_variants,
        "archived_variant_count": len(archived_variants),
    }


def _detail_view(detail: Mapping[str, Any], *, targets: Mapping[str, str | None]) -> dict[str, Any]:
    item = _summary_view(detail, targets=targets)
    item["source_description"] = detail.get("source_description")
    item["styles"] = [_style_view(style) for style in detail["styles"]]
    return item


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


def _render_products_list(request: Request, *, query: CatalogQueryProtocol):
    """渲染商品列表；数据 / 权限失败渲染清晰错误态（不把异常抛给 JSON 处理器）。"""
    context = web_execution_context(request)
    try:
        listing = query.list_products(context)
        public = listing.to_public()  # type: ignore[attr-defined]
        items = [
            _summary_view(item, targets=product_nav_targets(request, item["product_key"]))
            for item in public["items"]
            if (item["status"] == "archived") == (request.query_params.get("view") == "archived")
        ]
        items = _order_catalog_items(items)
    except CommerceOpsError as exc:
        logger.warning("product catalog listing failed: %s", exc.code.value)
        return _list_response(request, items=[], error=_LIST_ERROR_TEXT, status=http_status_for(exc.code))
    except Exception:  # noqa: BLE001 —— 页面壳不向浏览器抛 JSON/traceback
        logger.exception("unexpected product catalog listing error")
        return _list_response(request, items=[], error=_UNEXPECTED_TEXT, status=500)
    return _list_response(request, items=items, error=None)


def _list_response(
    request: Request, *, items: list[dict[str, Any]], error: str | None, status: int = 200
):
    intake_url = "/intake" if page_groups(request)["intake"] else None
    return templates.TemplateResponse(
        request,
        "products.html",
        page_context(
            request,
            items=items,
            total=len(items),
            archived_view=request.query_params.get("view") == "archived",
            catalog_error=error,
            intake_url=intake_url,
        ),
        status_code=status,
    )


def _render_product_detail(request: Request, product_key: str, *, query: CatalogQueryProtocol, view: str = "profile"):
    """渲染商品落地页；未知 / 无权限 / 数据不一致给出稳定中文错误页与状态码。"""
    context = web_execution_context(request)
    try:
        detail = query.get_product(product_key, context)
        public = detail.to_public()  # type: ignore[attr-defined]
        detail_view = _detail_view(public, targets=product_nav_targets(request, product_key))
        management = getattr(request.app.state, "product_management", None)
        target_reader = getattr(management, "merged_target", None)
        detail_view["merged_target"] = target_reader(product_key, context) if callable(target_reader) else None
    except CommerceOpsError as exc:
        if isinstance(exc, NotFoundError):
            message, status = _NOT_FOUND_TEXT, 404
        elif isinstance(exc, PermissionDeniedError):
            message, status = _FORBIDDEN_TEXT, http_status_for(exc.code)
        elif exc.code is ErrorCode.INVALID_ARGUMENT:
            # 非法 product_key 等同于“查不到”，不区分、不回显输入原文。
            message, status = _NOT_FOUND_TEXT, 404
        else:
            message, status = _DETAIL_ERROR_TEXT, http_status_for(exc.code)
        if status >= 500:
            logger.warning("product detail failed: %s", exc.code.value)
        return _detail_response(request, product_key, detail=None, error=message, status=status, view=view)
    except Exception:  # noqa: BLE001 —— 页面壳不向浏览器抛 JSON/traceback
        logger.exception("unexpected product detail error")
        return _detail_response(request, product_key, detail=None, error=_UNEXPECTED_TEXT, status=500, view=view)
    return _detail_response(request, product_key, detail=detail_view, error=None, view=view)


def _detail_response(
    request: Request,
    product_key: str,
    *,
    detail: dict[str, Any] | None,
    error: str | None,
    status: int = 200,
    view: str = "profile",
):
    targets = product_nav_targets(request, product_key)
    image_nav = {
        "order": IMAGE_NAV_ORDER,
        "labels": IMAGE_NAV_LABELS,
        "hrefs": {
            "hero": targets["nav_media_hero_url"],
            "detail": targets["nav_media_detail_url"],
            "gallery": targets["nav_media_gallery_url"],
        },
    }
    return templates.TemplateResponse(
        request,
        "product_detail.html",
        page_context(
            request,
            view=view,
            management_enabled=getattr(request.app.state, "product_management", None) is not None,
            intake_notes_enabled=getattr(request.app.state, "intake_notes", None) is not None,
            product_key=product_key,
            detail=detail,
            error=error,
            image_nav=image_nav,
            nav_product_list_url=targets["nav_product_list_url"],
            nav_product_detail_url=targets["nav_product_detail_url"],
            nav_media_gallery_url=targets["nav_media_gallery_url"],
            nav_media_detail_url=targets["nav_media_detail_url"],
            nav_media_hero_url=targets["nav_media_hero_url"],
            nav_media_diagnostics_url=targets["nav_media_diagnostics_url"],
            nav_inventory_url=targets["nav_inventory_url"],
            nav_styles_url=targets["nav_styles_url"],
            nav_sales_packaging_url=targets.get("nav_sales_packaging_url"),
            nav_channels_url=targets["nav_channels_url"],
        ),
        status_code=status,
    )


def _catalog_json(request: Request, *, query: CatalogQueryProtocol) -> dict[str, Any]:
    """全局商品目录安全公开投影（``{data:{items:[…]}}``）。

    只调用注入的 Application 只读服务（授权先于 IO），沿用请求既有 READ 身份；
    不读文件 / 环境变量 / Repository、不做排序或缓存。失败异常交由全局异常处理器
    输出稳定 JSON 错误（与既有渠道 / 媒体 JSON API 一致）。
    """
    context = web_execution_context(request)
    listing = query.list_products(context)
    public = listing.to_public()  # type: ignore[attr-defined]
    return {"data": public}


def _product_detail_json(request: Request, product_key: str, *, query: CatalogQueryProtocol) -> dict[str, Any]:
    """商品资料页的最小安全身份投影；来源备注、测量与结构有独立读取合同。"""
    context = web_execution_context(request)
    detail = query.get_product(product_key, context)
    public = detail.to_public()  # type: ignore[attr-defined]
    management = getattr(request.app.state, "product_management", None)
    target_reader = getattr(management, "merged_target", None)
    merged_target = target_reader(product_key, context) if callable(target_reader) else None
    # Keep this allowlist explicit. The Application DTO also exposes source_description,
    # measurements and styles, which belong to separately scoped profile sections.
    return {"data": {**{key: public[key] for key in (
        "product_key", "name", "product_type_key", "status", "revision_id",
        "revision_number", "style_count", "variant_count", "active_variant_count",
        "thumbnail_sha256", "thumbnail_hero_version_name",
    )}, "merged_target": merged_target}}


def create_products_router(query: CatalogQueryProtocol, *, include_pages: bool = True) -> APIRouter:
    """构造商品库页面 router（列表 + 落地页 + 全局目录 JSON）。

    只有 ``create_app`` 显式注入合法目录查询服务时才会调用本工厂；图片 / 库存 /
    新建入库入口由实际注册的路由模板决定，只渲染真实可用链接。JSON 列表端点与
    页面同组注册：未装配目录服务时整体不存在（渠道前端据此给清晰错误 / 回退）。
    """
    router = APIRouter()

    @router.get(CATALOG_PATH, include_in_schema=False)
    def catalog_list(request: Request):
        """全部活动商品的只读 JSON 列表（渠道新建计划选品来源）。"""
        return _catalog_json(request, query=query)

    @router.get(PRODUCT_DETAIL_JSON_PATH, include_in_schema=False)
    def product_detail_json(request: Request, product_key: str):
        """React 商品资料页只读身份投影；继续使用同一 Application READ 查询。"""
        return _product_detail_json(request, product_key, query=query)

    @router.get("/products", include_in_schema=False)
    def products_list(request: Request):
        """全部商品的活动 Revision 列表（名称 / 缩略图 / 类型 / 款式与变体计数）。"""
        return _render_products_list(request, query=query)

    @router.get("/products/{product_key}", include_in_schema=False)
    def product_detail(request: Request, product_key: str):
        """单个商品资料页（固定身份栏 + 商品资料）。"""
        return _render_product_detail(request, product_key, query=query)

    @router.get("/products/{product_key}/styles", include_in_schema=False)
    def product_styles(request: Request, product_key: str):
        """款式与变体独立页面。"""
        return _render_product_detail(request, product_key, query=query, view="styles")

    @router.get("/products/{product_key}/sales-packaging", include_in_schema=False)
    def product_sales_packaging(request: Request, product_key: str):
        """商品独立销售包装维护页；服务未装配时不暴露入口。"""
        from fastapi import HTTPException

        if getattr(request.app.state, "sales_packaging", None) is None:
            raise HTTPException(status_code=404)
        return _render_product_detail(request, product_key, query=query, view="sales-packaging")

    @router.get("/products/{product_key}/channels", include_in_schema=False)
    def product_channels(request: Request, product_key: str):
        """渠道状态独立页面；没有渠道页面组时安全 404。"""
        from fastapi import HTTPException

        if not bool(getattr(request.app.state, "channel_pages_enabled", False)):
            raise HTTPException(status_code=404)
        return _render_product_detail(request, product_key, query=query, view="channels")

    if not include_pages:
        router.routes[:] = [route for route in router.routes if route.path in {CATALOG_PATH, PRODUCT_DETAIL_JSON_PATH}]
    return router
