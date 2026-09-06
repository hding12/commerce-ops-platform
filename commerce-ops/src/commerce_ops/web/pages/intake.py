"""S3-04D Intake 页面路由（新建 + 四步工作台壳）。

只负责**渲染中文页面壳**：不做业务判断、不直接操作 Repository/文件/模型，不读取
运行态。工作台的实时内容（Session 状态、AI 运行、结构树、字段值、检查结果）一律
由前端 ES Module 经冻结 API 获取与写回；页面状态以服务端数据为准，刷新后恢复。

- ``GET /intake``：新建商品入库会话页（自然语言 + 图片选择/拖入 + 确定性图片门禁
  展示 + 提交 multipart 到 ``POST /api/v1/intake/sessions``）。
- ``GET /intake/{session_id}``：四步工作台壳（输入资料/商品结构/商品内容/检查并
  入库），AI 状态区与各步内容由 JS 据 API 渲染。

安全边界：本 router 只读渲染，只接受已通过安全中间件（可信回环代理身份 + 角色
解析）的请求；写操作由前端携带 CSRF / Idempotency-Key 调用受 Capability 保护的
冻结 API，隐藏按钮不代表授权。Viewer 角色在服务端关闭写控件并给出中文只读说明。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from . import page_context, templates

router = APIRouter()


@router.get("/intake", include_in_schema=False)
def intake_new(request: Request):
    """新建入库会话页。"""
    return templates.TemplateResponse(
        request,
        "intake_new.html",
        page_context(request),
    )


@router.get("/intake/{session_id}", include_in_schema=False)
def intake_session(request: Request, session_id: str):
    """四步工作台壳。

    id 以 data 属性透出，交由 GET API 判定归属、存在性与权限；本页只渲染骨架，
    不把 session_id 当路径使用（模板输出经转义）。
    """
    return templates.TemplateResponse(
        request,
        "intake_session.html",
        page_context(request, session_id=session_id),
    )
