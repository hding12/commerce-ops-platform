"""Web 基础页面与探针路由（S3-04A；S3-04D 由模块整理为包）。

本目录自 S3-04D 起为 ``web.pages`` 包：把原 ``pages.py`` 模块**无语义变化**地整理
为包根（``pages/__init__.py``），保持既有导出与 ``app.py`` / ``web/__init__.py``
导入兼容：

- ``GET /healthz``：独立于安全门禁的存活探针（中间件豁免）。
- ``GET /``：中文工具型浅色工作台页面壳（健康检查/身份/角色均已通过门禁）。

新增的 Intake 页面路由位于 ``pages/intake.py``（独立 ``intake.router``）。本包根
**不自动注册** intake router；为保持 ``create_app`` 既有无语义变化、且不修改
``app.py``，intake router 由后续组合装配任务显式 ``app.include_router`` 注册。

模板与静态资源位于包内 ``templates/`` 与 ``static/``，随包发布
（见 pyproject ``[tool.setuptools.package-data]``）。
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from commerce_ops.application.contracts import Role

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

#: 页面层 product_key 可导航白名单（与媒体 / 库存页面路由的 404 守卫同一规则）。
#: 不匹配的 legacy key 仍可在商品落地页展示，但其图片 / 库存链接不渲染。
NAVIGABLE_PRODUCT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: 页面组 ``app.state`` 标记键（由 ``create_app`` 在注册前写入；手工挂载的测试同步声明）。
_PRODUCT_LIST_PATH = "/products"
_INTAKE_PATH = "/intake"

# 角色 → 中文界面标签（界面语言为中文；机器值仍为 Role 稳定 token）。
ROLE_LABELS: dict[Role, str] = {
    Role.VIEWER: "查看者",
    Role.EDITOR: "编辑者",
    Role.PUBLISHER: "发布者",
    Role.ADMIN: "管理员",
}

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()


def page_groups(request: Request) -> dict[str, bool]:
    """当前 app **实际装配的页面组**（由 ``create_app`` 在注册前写入 ``app.state``）。

    页面导航只渲染真实可用入口，从结构上避免指向未装配页面组的死链；不读取运行态、
    不做业务判断。手工挂载页面 router 的测试需同步声明对应组为 True（与生产
    ``create_app`` 同一语义）。
    """
    state = request.app.state
    return {
        "catalog": bool(getattr(state, "catalog_pages_enabled", False)),
        "media": bool(getattr(state, "media_pages_enabled", False)),
        "inventory": bool(getattr(state, "inventory_pages_enabled", False)),
        "intake": bool(getattr(state, "intake_pages_enabled", False)),
    }


def product_nav_targets(request: Request, product_key: str) -> dict[str, str | None]:
    """商品详情各页面共享的真实导航目标（**只含已装配页面组**；无则为 None）。

    返回 ``nav_*`` 键供模板直接渲染：商品列表 / 商品资料 / 款式与变体锚点 /
    图片四区 / 库存与成本 / 商品入库。图片与库存链接额外要求 product_key 属可导航
    白名单（与页面路由守卫一致），避免 legacy key 生成 404 链接。
    """
    groups = page_groups(request)
    quoted = quote(product_key, safe="")
    detail = f"/products/{quoted}"
    navigable = NAVIGABLE_PRODUCT_KEY_RE.fullmatch(product_key) is not None
    has_catalog = groups["catalog"]
    has_media = groups["media"] and navigable

    def media_url(section: str) -> str | None:
        return f"{detail}/media/{section}" if has_media else None

    return {
        "nav_product_list_url": _PRODUCT_LIST_PATH if has_catalog else None,
        "nav_product_detail_url": detail if has_catalog else None,
        "nav_styles_url": f"{detail}/styles" if has_catalog else None,
        "nav_sales_packaging_url": (
            f"{detail}/sales-packaging"
            if has_catalog and getattr(request.app.state, "sales_packaging", None) is not None and navigable
            else None
        ),
        "nav_channels_url": (
            f"{detail}/channels"
            if has_catalog and bool(getattr(request.app.state, "channel_pages_enabled", False))
            else None
        ),
        "nav_media_gallery_url": media_url("gallery"),
        "nav_media_detail_url": media_url("detail"),
        "nav_media_hero_url": media_url("hero"),
        "nav_media_diagnostics_url": media_url("diagnostics"),
        "nav_inventory_url": (
            f"{detail}/inventory"
            if (groups["inventory"] and navigable)
            else None
        ),
        "nav_intake_url": _INTAKE_PATH if groups["intake"] else None,
    }


def page_context(
    request: Request,
    *,
    can_write: bool | None = None,
    **extra: object,
) -> dict[str, object]:
    """构造页面渲染上下文（中文界面公共字段 + 可选视图附加字段）。

    写入可用性按角色推导：只有 Editor/PUBLISHER/Admin 具备产品写入与 AI 调用
    能力；Viewer 只读。服务端据 ``can_write`` 隐藏写控件并给出中文只读说明，
    隐藏按钮不代替后端 Capability（API 仍是权威边界）。
    """
    state = request.state
    role = state.role
    csrf = request.app.state.csrf
    token = csrf.issue(actor=state.actor, host=state.host)
    ctx: dict[str, object] = {
        "actor": state.actor,
        "role_value": role.value,
        "role_label": ROLE_LABELS.get(role, role.value),
        "request_id": state.request_id,
        "csrf_token": token if token is not None else "",
        "can_write": role is not Role.VIEWER if can_write is None else can_write,
    }
    ctx.update(extra)
    return ctx


@router.get("/healthz")
def healthz():
    return {"data": {"status": "ok", "service": "commerce-ops"}}


@router.get("/", include_in_schema=False)
def home(request: Request):
    """运营入口：已装配商品目录时**直接进入商品列表**（重定向 ``/products``）。

    正式部署（``Runtime.web_dependencies`` 恒注入商品目录查询服务）下，运营人员打开
    首页第一屏即是商品列表；未装配目录服务的部分构建 / 测试回退到最小中文说明页
    （无概念解释、无占位死链接）。
    """
    if getattr(request.app.state, "product_catalog", None) is not None:
        return RedirectResponse(url="/products", status_code=307)
    state = request.state
    role = state.role
    csrf = request.app.state.csrf
    token = csrf.issue(actor=state.actor, host=state.host)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "actor": state.actor,
            "role_value": role.value,
            "role_label": ROLE_LABELS.get(role, role.value),
            "request_id": state.request_id,
            "csrf_token": token if token is not None else "",
        },
    )


# 商品目录（``/products`` 列表与 ``/products/{product_key}`` 落地页）自 S7 商品库
# 修复起由独立 ``pages/products.py`` 提供：只有组合根显式注入商品目录只读查询
# 服务（``create_app(..., product_catalog=...)``）时才注册，动态内容全部来自
# Application 层活动 Revision 查询（不再扫描数据根目录、不读环境变量）。
