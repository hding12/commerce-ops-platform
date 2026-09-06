"""Web 基础页面与探针路由（S3-04A）。

只提供基础设施入口，**不实现任何 Intake 业务路由**：

- ``GET /healthz``：独立于安全门禁的存活探针（中间件豁免）。
- ``GET /``：中文工具型浅色工作台页面壳（健康检查/身份/角色均已通过门禁）。

模板与静态资源位于包内 ``templates/`` 与 ``static/``，随包发布
（见 pyproject ``[tool.setuptools.package-data]``）。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates

from commerce_ops.application.contracts import Role

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

# 角色 → 中文界面标签（界面语言为中文；机器值仍为 Role 稳定 token）。
ROLE_LABELS: dict[Role, str] = {
    Role.VIEWER: "查看者",
    Role.EDITOR: "编辑者",
    Role.PUBLISHER: "发布者",
    Role.ADMIN: "管理员",
}

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()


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
