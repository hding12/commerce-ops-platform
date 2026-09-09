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

import json
import os
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates

from commerce_ops.application.contracts import Role

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# 角色 → 中文界面标签（界面语言为中文；机器值仍为 Role 稳定 token）。
ROLE_LABELS: dict[Role, str] = {
    Role.VIEWER: "查看者",
    Role.EDITOR: "编辑者",
    Role.PUBLISHER: "发布者",
    Role.ADMIN: "管理员",
}

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()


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


@router.get("/products", include_in_schema=False)
def products(request: Request):
    """列出正式数据根中的商品，并进入现有图片/库存工作区。"""
    revisions_root = Path(os.environ["COMMERCE_OPS_DATA_ROOT"]).resolve() / "revisions"
    items: list[dict[str, str]] = []
    if revisions_root.is_dir():
        for product_dir in sorted(revisions_root.iterdir(), key=lambda path: path.name):
            if not product_dir.is_dir() or product_dir.is_symlink():
                continue
            revision_dirs = sorted(
                (path for path in product_dir.iterdir() if path.is_dir() and not path.is_symlink()),
                key=lambda path: path.name,
            )
            if not revision_dirs:
                continue
            document = revision_dirs[-1] / "product.json"
            try:
                payload = json.loads(document.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            name = payload.get("name")
            product_type = payload.get("product_type_key")
            items.append(
                {
                    "product_key": product_dir.name,
                    "name": name if isinstance(name, str) and name.strip() else product_dir.name,
                    "product_type": product_type if isinstance(product_type, str) else "",
                }
            )
    return templates.TemplateResponse(
        request,
        "products.html",
        page_context(request, products=items),
    )
