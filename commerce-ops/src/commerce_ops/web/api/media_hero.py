"""``commerce_ops.web.api.media_hero``：Hero 版本**只读**薄 FastAPI Router（S4-02E3）。

本模块把 V2 主图版本（V2 10.3）的只读查询服务（服务合同
``application.media.hero_query_service.HeroQueryService``）映射为两个固定只读端点
（全部位于 ``/api/v1/products`` 资源根下、无写端点）：

- ``GET  /api/v1/products/{product_key}/hero-versions``：列出该 Product 的全部
  Hero 版本（DRAFT/READY/ARCHIVED）的安全公开投影数组（``{data: [...]}``，顺序
  透传 Application）。
- ``GET  /api/v1/products/{product_key}/hero-versions/{hero_version_id}``：按
  ``(product_key, hero_version_id)`` 受控读取该 Product 的一个 Hero 版本的安全
  公开投影对象（``{data: {...}}``）。

设计边界（薄映射；与既有 Gallery / Detail Media API 约定一致）：

- **薄映射**：router 由 ``create_hero_query_router`` 工厂创建，显式注入一个最小
  query Protocol（``HeroQueryProtocol``，与真实 ``HeroQueryService`` 的
  ``list``/``get`` 签名一致）并在构造期 runtime_checkable fail-closed 校验。本
  模块**不访问** Repository、DataPaths、SQLite、Files、Product Revision 正文、
  环境变量或媒体 bytes，不导入 Infrastructure / Repository / pages；能力与
  Product 存在性由 Application 服务权威判定，本层**不复制、不预判**授权规则。
- **固定只读端点**：本模块**无任何写端点**，不接收 mutation_id / source Revision
  身份 / change_reason；无 current/default/platform/激活/切换语义（V2 10.3：
  领域无 current/default 状态）；**不生成任何 ID / 时间**。
- **清洗与错误不回显**：Router 在调用服务前清洗 ``product_key`` /
  ``hero_version_id`` 路径 token（缺/空白/控制字符/路径分隔符/超长 fail-closed）；
  非法 **product_key** → 稳定 ``NotFoundError``/``product_missing``（未知 Product
  语义，与 Application 同面），非法 **hero_version_id** → 稳定
  ``NotFoundError``/``hero_version_not_found``；**任何错误不回显非法原值**。
- **错误卫生**：服务抛出的 ``NotFoundError`` / ``PermissionDeniedError`` 等
  ``CommerceOpsError`` **原样**交由既有统一错误处理器安全输出（本层不捕获、不
  ``repr``、不输出路径 / 底层异常 / 输入原值）；成功 JSON 恒为 ``{data: ...}``。
- **结果 fail-closed**：只接受 ``HeroVersionView`` 且经 ``to_public()`` 投影；坏
  返回类型 / 坏元素 / ``to_public`` 非 object，一律抛稳定 ``InvalidStateError``
  （reason ``service_result_invalid``）。**身份复核**：列表逐项确认
  ``product_key`` 与请求一致，详情确认 ``hero_version_id`` 与 ``product_key``
  均与已清洗请求一致（任一漂移 → 同一 ``InvalidStateError``），不投影跨 Product
  或错误 URL 下的版本，值不回显。

本模块**不注册到 ``web.app`` / ``web.api``**；组合装配阶段由 Codex 显式
``app.include_router(create_hero_query_router(query=...))``。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Response

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.hero_query_service import HeroVersionView

from ..deps import web_execution_context

# ---------------------------------------------------------------------------
# 冻结常量（改动须 Codex 审核；与 S4-02B3 Hero 查询合同一致）
# ---------------------------------------------------------------------------

#: API 前缀（与 Gallery / Detail Media 共享同一商品资源根；本模块只提供只读端点）。
API_PREFIX: Final[str] = "/api/v1/products"
#: 列表端点相对路径（product_key 来自 URL 路径）。
HERO_VERSIONS_PATH: Final[str] = "/{product_key}/hero-versions"
#: 单个版本详情端点相对路径（product_key + hero_version_id 来自 URL 路径）。
HERO_VERSION_DETAIL_PATH: Final[str] = \
    "/{product_key}/hero-versions/{hero_version_id}"

#: 路径 token 最大长度（URL 路径段内不可能合法的超长 → fail-closed）。
_TOKEN_MAX: Final[int] = 200

#: 稳定 reason token（只进 details，不回显输入值）。
_REASON_SERVICE_RESULT_INVALID: Final[str] = "service_result_invalid"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_PRODUCT_MISSING: Final[str] = "product_missing"
_REASON_HERO_VERSION_NOT_FOUND: Final[str] = "hero_version_not_found"

#: 固定公开 message（不含任何用户输入/内容；与 Application 同面便于消费方匹配）。
_MSG_DEPENDENCY: Final[str] = \
    "a hero version query service is required to build the router"
_MSG_RESULT_INVALID: Final[str] = \
    "the hero version query service returned an invalid value"
_MSG_PRODUCT_MISSING: Final[str] = "the requested product does not exist"
_MSG_VERSION_MISSING: Final[str] = \
    "the requested product has no hero version with that identifier"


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


def _not_found_version() -> NotFoundError:
    """非法 hero_version_id 的稳定 404（未知资源语义，与 Application 同面）。"""
    return NotFoundError(
        _MSG_VERSION_MISSING,
        details={"field": "hero_version_id",
                 "reason": _REASON_HERO_VERSION_NOT_FOUND},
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


def _require_hero_version_id(value: object) -> str:
    """hero_version_id 路径段安全形状；非法 → 404（未知资源语义）。

    与 ``_require_product_key`` 同一条安全规则（缺 / 空白 / 控制字符 / 路径分隔符
    / 超长 fail-closed）；不额外限定非空白字符集。错误不回显原值。
    """
    if not isinstance(value, str):
        raise _not_found_version()
    if not value or len(value) > _TOKEN_MAX:
        raise _not_found_version()
    for ch in value:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f \
                or ch in ("/", "\\"):
            raise _not_found_version()
    return value


# ---------------------------------------------------------------------------
# 服务结果 → 公开 JSON（结果类型违约稳定 fail-closed，不回显底层对象/值）
# ---------------------------------------------------------------------------


def _require_public_object(value: object) -> dict[str, Any]:
    """``to_public()`` 结果必须为 JSON object（Mapping）；否则稳定 fail-closed。"""
    if not isinstance(value, Mapping):
        raise _invalid_state(field="hero_query")
    return dict(value)


def _project_listing(value: object, *, product_key: str) -> list[dict[str, Any]]:
    """``Sequence[HeroVersionView]`` → ``to_public`` 数组；违约稳定 fail-closed。

    - 坏返回类型（非 Sequence）或任一坏元素（非 ``HeroVersionView``）→
      ``InvalidStateError``（field ``hero_query``）；
    - **身份复核**：任一元素 ``product_key`` 与已清洗请求不一致（跨 Product
      漂移）→ ``InvalidStateError``（field ``product_key``），防止跨商品列表
      泄露；
    - 任一元素 ``to_public`` 非 object → ``InvalidStateError``。

    通过则按原顺序逐项投影。
    """
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid_state(field="hero_query")
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, HeroVersionView):
            raise _invalid_state(field="hero_query")
        if item.product_key != product_key:
            raise _invalid_state(field="product_key")
        items.append(_require_public_object(item.to_public()))
    return items


def _project_detail(
    value: object, *, product_key: str, hero_version_id: str,
) -> dict[str, Any]:
    """``HeroVersionView`` → ``to_public`` object；类型违约/身份漂移 fail-closed。

    - 返回类型非 ``HeroVersionView`` → ``InvalidStateError``（field
      ``hero_query``）；
    - **身份复核**：返回视图的 ``hero_version_id`` 与已清洗请求不一致（field
      ``hero_version_id``）**或** ``product_key`` 与请求不一致（field
      ``product_key``，同 version_id 但跨 Product）→ ``InvalidStateError``，
      防止在错误 URL / 错误 Product 下投影另一版本；
    - ``to_public`` 非 object → ``InvalidStateError``（field ``hero_query``）。
    """
    if not isinstance(value, HeroVersionView):
        raise _invalid_state(field="hero_query")
    if value.hero_version_id != hero_version_id:
        raise _invalid_state(field="hero_version_id")
    if value.product_key != product_key:
        raise _invalid_state(field="product_key")
    return _require_public_object(value.to_public())


def _json_data(data: Any) -> Response:
    return Response(
        content=json.dumps({"data": data}, ensure_ascii=False),
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# Application-facing Protocol（最小消费面；组合根注入真实 HeroQueryService）
# ---------------------------------------------------------------------------


@runtime_checkable
class HeroQueryProtocol(Protocol):
    """Hero 版本只读查询服务的**最小消费面**（真实签名见 hero_query_service）。

    只声明 ``list``/``get`` 两个只读方法；capability 判定（READ）与 Product
    存在性由注入 Application 服务权威判定，本 Router 不复制 / 不预判。
    """

    def list(
        self, product_key: object, context: object,
    ) -> Sequence[HeroVersionView]:
        """列出指定 Product 的全部 Hero 版本（安全公开投影；顺序透传）。"""
        ...

    def get(
        self, product_key: object, hero_version_id: object, context: object,
    ) -> HeroVersionView:
        """按 ``(product_key, hero_version_id)`` 受控读取该 Product 的一个版本。"""
        ...


# ---------------------------------------------------------------------------
# Router 工厂
# ---------------------------------------------------------------------------


def create_hero_query_router(query: object) -> APIRouter:
    """构造 Hero 版本只读查询 API router（显式注入；构造期 fail-closed 校验）。

    ``query`` 必须结构 conform ``HeroQueryProtocol``（真实对象为
    ``application.media.hero_query_service.HeroQueryService``）；类型不合抛稳定
    ``InvalidArgumentError``（dependency_invalid）。工厂不读取环境 / 数据根 /
    文件，不生成 ID / 时间，不注册到任何 app。只提供两个固定只读端点。
    """
    if not isinstance(query, HeroQueryProtocol):
        raise InvalidArgumentError(
            _MSG_DEPENDENCY,
            details={"field": "query",
                     "reason": _REASON_DEPENDENCY_INVALID},
        )

    query_service: HeroQueryProtocol = query

    router = APIRouter(prefix=API_PREFIX)

    # -- GET 版本列表（只读；READ / Product 存在性由 Application 判定） --------

    @router.get(HERO_VERSIONS_PATH, name="hero:list")
    def list_hero_versions(
        product_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        key = _require_product_key(product_key)
        listing = query_service.list(key, ctx)
        return _json_data(_project_listing(listing, product_key=key))

    # -- GET 单个版本详情（只读；READ / Product 存在性由 Application 判定） ----

    @router.get(HERO_VERSION_DETAIL_PATH, name="hero:get")
    def get_hero_version(
        product_key: str,
        hero_version_id: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        key = _require_product_key(product_key)
        version_id = _require_hero_version_id(hero_version_id)
        view = query_service.get(key, version_id, ctx)
        return _json_data(_project_detail(
            view, product_key=key, hero_version_id=version_id))

    return router


__all__ = [
    # 常量
    "API_PREFIX",
    "HERO_VERSIONS_PATH",
    "HERO_VERSION_DETAIL_PATH",
    # 工厂与注入
    "create_hero_query_router",
    "HeroQueryProtocol",
]
