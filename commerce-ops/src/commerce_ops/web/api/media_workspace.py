"""``commerce_ops.web.api.media_workspace``：媒体工作区**只读**薄 FastAPI Router
（S4-02H1）。

本模块把媒体工作区只读查询服务（服务合同
``application.media.workspace_query_service.MediaWorkspaceQueryService``）映射为
一个固定只读端点（位于 ``/api/v1/products`` 资源根下、**无写端点**）：

- ``GET  /api/v1/products/{product_key}/media-workspace``：该 Product **最新
  Revision** 的媒体工作区安全公开投影对象（``{data: view.to_public()}``）。

设计边界（薄映射；与既有 Hero / Gallery / Detail Media API 约定一致）：

- **薄映射**：router 由 ``create_workspace_router`` 工厂创建，显式注入一个最小
  query Protocol（``WorkspaceQueryProtocol``，与真实 ``MediaWorkspaceQueryService``
  的 ``query`` 签名一致）并在构造期 runtime_checkable fail-closed 校验。本模块
  **不访问** Repository、DataPaths、SQLite、Files、Product Revision 正文、环境
  变量或媒体 bytes，不导入 Infrastructure / Repository / pages；能力与 Product
  存在性由 Application 服务权威判定，本层**不复制、不预判**授权规则。
- **固定只读端点**：本模块**无任何写端点**；**不生成任何 ID / 时间**（无时钟、
  无 revision/mutation 构造）。
- **清洗与错误不回显**：Router 在调用服务前清洗 ``product_key`` 路径 token
  （缺/空白/控制字符/路径分隔符/超长 fail-closed）；非法 ``product_key`` → 稳定
  ``NotFoundError``/``product_missing``（未知 Product 语义，与 Application 同面）；
  **任何错误不回显非法原值**。
- **错误卫生**：服务抛出的 ``NotFoundError`` / ``PermissionDeniedError`` 等
  ``CommerceOpsError`` **原样**交由既有统一错误处理器安全输出（本层不捕获、不
  ``repr``、不输出路径 / 底层异常 / 输入原值）；成功 JSON 恒为 ``{data: {...}}``。
- **结果 fail-closed**：只接受 ``MediaWorkspaceView`` 且经 ``to_public()`` 投影；
  坏返回类型 / ``to_public`` 非 object，一律抛稳定 ``InvalidStateError``（reason
  ``service_result_invalid``）。**身份复核**：``to_public`` 前严格复核视图
  ``product_key`` 与已清洗请求一致（漂移 → 同一 ``InvalidStateError``），不投影
  跨 Product 数据，值不回显。

本模块**不注册到 ``web.app`` / ``web.api``**；组合装配阶段由 Codex 显式
``app.include_router(create_workspace_router(query=...))``，与既有四个媒体 Router
一同整组注册（``MediaApiServices.workspace_query`` 第六字段）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Response

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceView,
)

from ..deps import web_execution_context

# ---------------------------------------------------------------------------
# 冻结常量（改动须 Codex 审核；与既有媒体 API 路径合同一致）
# ---------------------------------------------------------------------------

#: API 前缀（与 Hero / Gallery / Detail Media 共享同一商品资源根；只读端点）。
API_PREFIX: Final[str] = "/api/v1/products"
#: 工作区查询端点相对路径（product_key 来自 URL 路径）。
WORKSPACE_PATH: Final[str] = "/{product_key}/media-workspace"

#: 路径 token 最大长度（URL 路径段内不可能合法的超长 → fail-closed）。
_TOKEN_MAX: Final[int] = 200

#: 稳定 reason token（只进 details，不回显输入值）。
_REASON_SERVICE_RESULT_INVALID: Final[str] = "service_result_invalid"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_PRODUCT_MISSING: Final[str] = "product_missing"

#: 固定公开 message（不含任何用户输入/内容；与 Application 同面便于消费方匹配）。
_MSG_DEPENDENCY: Final[str] = \
    "a media workspace query service is required to build the router"
_MSG_RESULT_INVALID: Final[str] = \
    "the media workspace query service returned an invalid value"
_MSG_PRODUCT_MISSING: Final[str] = "the requested product does not exist"


def _invalid_state(*, field: str) -> InvalidStateError:
    """稳定 InvalidStateError（details 只含 field + reason，不回显底层对象/值）。"""
    return InvalidStateError(
        _MSG_RESULT_INVALID,
        details={"field": field, "reason": _REASON_SERVICE_RESULT_INVALID},
    )


def _not_found_product() -> NotFoundError:
    """非法/缺失 product_key 的稳定 404（与 Application 的 product_missing 同面）。"""
    return NotFoundError(
        _MSG_PRODUCT_MISSING,
        details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
    )


def _require_product_key(value: object) -> str:
    """product_key 路径段安全形状；非法 → 404（与未知 Product 同语义）。

    只拒绝空 / **任何空白** / 控制字符 / 路径分隔符 / 超长等 URL 标识不可能合法
    的形状（URL 路径段内的空白/分隔符按不合法处理）；不引入 Application 不存在的
    额外**非空白**字符集约束（旧商品 key 原样保留）。错误不回显原值。
    """
    if not isinstance(value, str):
        raise _not_found_product()
    if not value or len(value) > _TOKEN_MAX:
        raise _not_found_product()
    for ch in value:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f \
                or ch in ("/", "\\"):
            raise _not_found_product()
    return value


def _project_view(value: object, *, product_key: str) -> dict[str, Any]:
    """``MediaWorkspaceView`` → ``to_public`` object；类型违约/漂移 fail-closed。

    - 返回类型非 ``MediaWorkspaceView`` → ``InvalidStateError``（field
      ``workspace_query``）；
    - **身份复核**：视图 ``product_key`` 与已清洗请求不一致（跨 Product 漂移）
      → ``InvalidStateError``（field ``product_key``），不投影错误商品下的工作区；
    - ``to_public`` 非 object → ``InvalidStateError``（field ``workspace_query``）。
    """
    if not isinstance(value, MediaWorkspaceView):
        raise _invalid_state(field="workspace_query")
    if value.product_key != product_key:
        raise _invalid_state(field="product_key")
    public = value.to_public()
    if not isinstance(public, Mapping):
        raise _invalid_state(field="workspace_query")
    return dict(public)


def _json_data(data: Any) -> Response:
    return Response(
        content=json.dumps({"data": data}, ensure_ascii=False),
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# Application-facing Protocol（最小消费面；组合根注入真实 QueryService）
# ---------------------------------------------------------------------------


@runtime_checkable
class WorkspaceQueryProtocol(Protocol):
    """媒体工作区只读查询服务的**最小消费面**（真实签名见
    ``workspace_query_service``）。

    只声明 ``query`` 一个只读方法；capability 判定（READ）与 Product 存在性由
    注入 Application 服务权威判定，本 Router 不复制 / 不预判。
    """

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        """返回该 Product 最新 Revision 的媒体工作区安全公开投影。"""
        ...


# ---------------------------------------------------------------------------
# Router 工厂
# ---------------------------------------------------------------------------


def create_workspace_router(query: object) -> APIRouter:
    """构造媒体工作区只读查询 API router（显式注入；构造期 fail-closed 校验）。

    ``query`` 必须结构 conform ``WorkspaceQueryProtocol``（真实对象为
    ``application.media.workspace_query_service.MediaWorkspaceQueryService``）；
    类型不合抛稳定 ``InvalidArgumentError``（dependency_invalid）。工厂不读取
    环境 / 数据根 / 文件，不生成 ID / 时间，不注册到任何 app。只提供一个固定
    只读端点。
    """
    if not isinstance(query, WorkspaceQueryProtocol):
        raise InvalidArgumentError(
            _MSG_DEPENDENCY,
            details={"field": "query",
                     "reason": _REASON_DEPENDENCY_INVALID},
        )

    query_service: WorkspaceQueryProtocol = query

    router = APIRouter(prefix=API_PREFIX)

    @router.get(WORKSPACE_PATH, name="media-workspace:query")
    def media_workspace_query(
        product_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        key = _require_product_key(product_key)
        view = query_service.query(key, ctx)
        return _json_data(_project_view(view, product_key=key))

    return router


__all__ = [
    # 常量
    "API_PREFIX",
    "WORKSPACE_PATH",
    # 工厂与注入
    "create_workspace_router",
    "WorkspaceQueryProtocol",
]
