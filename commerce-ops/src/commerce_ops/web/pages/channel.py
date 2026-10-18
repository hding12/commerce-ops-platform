"""S6-05B 渠道运营页面壳（渠道总览 / 账号详情 / Listing 详情 / Listing Plan 向导）。

本 router 只负责渲染**中文页面壳**：总览只做每账号轻量状态展示（不逐 Listing 实时
请求）；账号页展示本地 Listing Plans / Listings / Submissions / 渠道售价与待处理；
Listing 详情页在**进入时只实时查询一次**渠道状态并把「观测时间 / 本次查询失败 +
历史快照时间 + 空态」独立展示；Listing Plan 页承载「发布目标 → 发布内容 → 售价与
库存 → 检查并确认」四步向导与确认后的 Job 运行提示。

路由合同（页面层）：

- ``GET /channel``：渠道运营总览页壳（channel_overview.html）。
- ``GET /channel/accounts/{channel_account_key}``：账号详情页壳
  （channel_account.html）。``channel_account_key`` 为跨渠道唯一的内部业务身份。
- ``GET /channel/listings/{channel_account_key}/{listing_key}``：单 Listing 详情页壳
  （channel_listing.html）。页面加载时由前端经冻结渠道 API 执行**恰一次**实时查询。
- ``GET /channel/plans/new``：新建 Listing Plan 四步向导页壳（listing_plan.html）；
  可选查询参数 ``channel_account_key`` / ``product_key`` 只用于预选目标。
- ``GET /channel/plans/{plan_id}``：继续/查看既有 Listing Plan（草稿编辑或已确认
  计划的只读复查），同一向导页壳。

安全边界：

- 本 router 只读渲染；身份/角色/CSRF 由全局安全中间件处理。Viewer（查看者）页面
  级只读说明且不渲染发布控件；Editor 可编辑草稿与渠道售价但**不可发布/重提**；
  仅 Publisher/Admin 才显示「确认发布/重提」类控件（服务端 Capability 仍是权威
  边界，页面隐藏按钮不代表授权）。
- URL 中出现的账号/Listing/Plan 标识为普通身份 token，需通过页面层白名单校验；
  非法值一律安全 404（不回显输入）。模板只透出页面导航所需最小身份，业务数据一律
  由前端经冻结渠道 JSON API 载入（服务端页面壳不读取业务数据、不访问 Repository）。
"""

from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request

from commerce_ops.application.contracts import Role

from . import page_context, templates

router = APIRouter()

# 页面层身份 token 白名单：与 Application ``clean_identity_token`` 形状一致
# （ASCII 字母/数字开头，后续 . _ -；最长 256；不含路径分隔符/空白/控制字符）。
_IDENTITY_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")

# 新建计划向导允许的预选查询参数（其它查询参数一律忽略，不回显）。
_PLAN_PRESELECT_PARAMS = ("channel_account_key", "product_key")


def _require_safe_token(token: str) -> None:
    """非法身份 token 一律安全 404（不携带 detail，异常处理器不回显输入）。"""
    if not isinstance(token, str) or not _IDENTITY_TOKEN_RE.fullmatch(token):
        raise HTTPException(status_code=404)


def channel_page_context(request: Request, **extra: object) -> dict[str, object]:
    """渠道页面公共上下文：在基础 page_context 上追加发布/管理能力标记。

    Viewer 无任何写控件；Editor 可编辑草稿/售价（``can_write``）但不可发布
    （``can_publish`` 假）；Publisher/Admin 才具备 ``can_publish``。这些标记只
    用于隐藏前端控件，最终授权仍由 Application Capability 判定。
    """
    role = request.state.role
    return page_context(
        request,
        can_publish=role in (Role.PUBLISHER, Role.ADMIN),
        can_admin=role is Role.ADMIN,
        **extra,
    )


def _safe_preselect(params: dict[str, str]) -> dict[str, str]:
    """仅保留通过白名单校验的预选参数（非法值静默丢弃，不回显）。"""
    safe: dict[str, str] = {}
    for name in _PLAN_PRESELECT_PARAMS:
        value = params.get(name)
        if isinstance(value, str) and _IDENTITY_TOKEN_RE.fullmatch(value):
            safe[name] = value
    return safe


def _safe_size_grid_params(params: dict[str, str]) -> dict[str, str]:
    """Whitelist navigation context; return_to is constrained to a local plan page."""
    safe = {key: value for key, value in _safe_preselect(params).items()}
    for name in ("category_id", "draft_id"):
        value = params.get(name)
        if isinstance(value, str) and _IDENTITY_TOKEN_RE.fullmatch(value):
            safe[name] = value
    return_to = params.get("return_to", "")
    if isinstance(return_to, str) and re.fullmatch(
        r"/channel/plans/(?:new|[A-Za-z0-9][A-Za-z0-9._-]{0,255})(?:\?[A-Za-z0-9._=&%-]*)?",
        return_to,
    ):
        safe["return_to"] = return_to
    return safe


@router.get("/channel", include_in_schema=False)
def channel_overview(request: Request):
    """渠道运营总览页壳：账号轻量状态 + 本地统计（不逐 Listing 实时请求）。"""
    return templates.TemplateResponse(
        request,
        "channel_overview.html",
        channel_page_context(request),
    )


@router.get("/channel/inventory", include_in_schema=False)
def channel_inventory(request: Request):
    """渠道库存工作区页面壳；商品与渠道状态全部经受控 JSON API 加载。"""
    return templates.TemplateResponse(
        request,
        "channel_inventory.html",
        channel_page_context(request),
    )


@router.get("/channel/content", include_in_schema=False)
def channel_content(request: Request):
    """已发布渠道内容维护页面；仅透出经过白名单校验的导航预选值。"""
    context = _safe_preselect(dict(request.query_params))
    account_key = request.query_params.get("channel_account_key", "")
    if isinstance(account_key, str) and _IDENTITY_TOKEN_RE.fullmatch(account_key):
        context["channel_account_key"] = account_key
    else:
        context["channel_account_key"] = ""
    return templates.TemplateResponse(
        request, "channel_content.html", channel_page_context(request, content_context=context)
    )


@router.get("/channel/size-grids", include_in_schema=False)
def size_grid_management(request: Request):
    """尺码表管理列表页面壳；数据一律经共用渠道 API 加载。"""
    return templates.TemplateResponse(
        request,
        "channel_size_grids.html",
        channel_page_context(request, size_grid_mode="manage",
                             size_grid_context=_safe_size_grid_params(dict(request.query_params))),
    )


@router.get("/channel/size-grids/new", include_in_schema=False)
def size_grid_create(request: Request):
    """五步尺码表创建页壳；仅透出白名单导航上下文。"""
    return templates.TemplateResponse(
        request,
        "channel_size_grids.html",
        channel_page_context(
            request,
            size_grid_mode="create",
            size_grid_context=_safe_size_grid_params(dict(request.query_params)),
        ),
    )


@router.get("/channel/accounts/{channel_account_key}", include_in_schema=False)
def channel_account(request: Request, channel_account_key: str):
    """账号详情页壳：本地 Plans / Listings / Submissions / 售价 / 待处理。"""
    _require_safe_token(channel_account_key)
    return templates.TemplateResponse(
        request,
        "channel_account.html",
        channel_page_context(
            request,
            channel_account_key=channel_account_key,
        ),
    )


@router.get("/channel/listings/{channel_account_key}/{listing_key}", include_in_schema=False)
def channel_listing(request: Request, channel_account_key: str, listing_key: str):
    """单 Listing 详情页壳：进入时执行恰一次实时渠道查询。"""
    _require_safe_token(channel_account_key)
    _require_safe_token(listing_key)
    return templates.TemplateResponse(
        request,
        "channel_listing.html",
        channel_page_context(
            request,
            channel_account_key=channel_account_key,
            listing_key=listing_key,
        ),
    )


@router.get("/channel/plans/new", include_in_schema=False)
def listing_plan_new(request: Request):
    """新建 Listing Plan 向导页壳（四步：发布目标 → 内容 → 售价库存 → 确认）。

    可选预选参数经白名单校验后只写入 data 属性用于初始选择；其余查询参数不处理、
    不回显。真实业务数据全部由前端经冻结渠道 API 载入。
    """
    preselect = _safe_preselect(dict(request.query_params))
    draft_id = request.query_params.get("draft_id", "")
    if not isinstance(draft_id, str) or not _IDENTITY_TOKEN_RE.fullmatch(draft_id):
        draft_id = ""
    draft_key = request.query_params.get("draft_key", "")
    if not isinstance(draft_key, str) or not _IDENTITY_TOKEN_RE.fullmatch(draft_key):
        draft_key = ""
    return templates.TemplateResponse(
        request,
        "listing_plan.html",
        channel_page_context(
            request,
            plan_mode="new",
            plan_id="",
            draft_id=draft_id,
            draft_key=draft_key,
            preselect=preselect,
        ),
    )


@router.get("/channel/plans/{plan_id}", include_in_schema=False)
def listing_plan_detail(request: Request, plan_id: str):
    """既有 Listing Plan 页壳（草稿继续编辑 / 已确认计划只读复查）。

    页面按 plan_id 恢复服务端计划；草稿可经向导继续编辑，非草稿只读复查。
    """
    _require_safe_token(plan_id)
    draft_id = request.query_params.get("draft_id", "")
    if not isinstance(draft_id, str) or not _IDENTITY_TOKEN_RE.fullmatch(draft_id):
        draft_id = ""
    return templates.TemplateResponse(
        request,
        "listing_plan.html",
        channel_page_context(
            request,
            plan_mode="resume",
            plan_id=plan_id,
            draft_id=draft_id,
            preselect={},
        ),
    )
