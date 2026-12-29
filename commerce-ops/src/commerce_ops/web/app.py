"""Web 应用工厂与安全中间件（S3-04A；S3-04D3 显式 Intake 组合装配；
S4-02G1/02H1 显式 Media 整组组合装配；S4-03C 媒体页面 router 与五个媒体
API Router 绑定同一整组开关；S5-03C 显式 Inventory 整组组合装配：库存与成本
页面 router 与四个库存 API Router 绑定同一整组开关）。

``create_app`` 接受显式依赖/配置注入：角色解析器、CSRF secret、可信回环代理
Host 集、允许 Host 集、CSRF 有效期与时钟。导入/构造**不读取生产数据、不写目录、
不启动网络**；生产默认只信任回环 peer，允许 Host 为空（fail-closed，须显式注入
真实 Host）。

安全以纯 ASGI 中间件（``SecurityMiddleware`` + ``SecurityGate``）施加于整棵路由
（含 Intake / Media 路由与静态资源），单一放行点、无路径遗漏风险；健康检查豁免。

显式组合装配（本模块是唯一装配点，不复制 Application 逻辑）：

Intake（S3-04D3）：
- ``intake_services``（``IntakeApiServices``）缺省为 None → Intake **整组关闭**：
  页面 router 与 ``create_intake_router`` 都不注册，既有 Web 行为不变。
- ``intake_services`` 注入时**同时**注册 Intake 页面 router 与 API router
  （避免只挂页面或只挂 API 的半启用状态）；组合校验（纯函数
  ``_validate_intake_composition``）在 **FastAPI 构造与任何 include_router /
  mount 之前**完成，非法组合抛 ``ConfigurationError`` fail-closed。
- ``intake_ai_scheduler`` 只能随 ``intake_services`` 使用；缺省用
  ``create_intake_router`` 的进程内线程调度器，其线程**只在实际 AI start 成功
  后**（``schedule``）创建，构造与 create_app 均无线程/网络副作用。

Media（S4-02G1/02H1 + S4-03C 页面整组）：
- ``media_services``（``MediaApiServices``）缺省为 None → 媒体**页面 router 与
  全部媒体 API Router**（detail / gallery / hero query / hero actions /
  workspace）**整组不注册**，既有 Web 行为不变（图片管理页也整体关闭）。
- ``media_services`` 合法注入 → **同时**注册媒体页面 router 与 detail、gallery、
  hero query、hero actions、workspace 五个 API Router（杜绝页面/API 半启用），
  所有端点统一经过既有全局安全中间件；六字段必须同时满足各 Router 模块的
  runtime Protocol。组合校验（纯函数 ``_validate_media_composition``）同样在
  **FastAPI 构造与任何 include_router / mount 之前**完成，非法 / 缺失 / 半组
  启用抛 ``ConfigurationError`` fail-closed。页面为只读中文壳（商品图片管理
  页），其动态内容由前端经整组注册的媒体 API 载入，安全边界同其它页面。

Inventory（S5-03C 页面整组）：
- ``inventory_services``（``InventoryApiServices``，定义于 ``web.api`` 根）
  缺省为 None → 库存与成本**页面 router 与全部库存 API Router**（inventory
  workspace / movements / actions / reallocations）**整组不注册**，既有 Web
  行为不变。
- ``inventory_services`` 合法注入 → **同时**注册库存页面 router
  （``pages.inventory``）与 ``create_inventory_router(...)`` 四个端点（杜绝
  页面/API 半启用），所有端点统一经过既有全局安全中间件；五个服务字段必须
  满足 ``web.api.inventory`` 各注入 Protocol，``clock`` 可选（None → 回退系统
  时钟）。组合校验（纯函数 ``_validate_inventory_composition``）同样在
  **FastAPI 构造与任何 include_router / mount 之前**完成，非法 / 缺失 / 半组
  启用抛 ``ConfigurationError`` fail-closed。

Channel（S6-05C 页面整组）：
- ``channel_services``（``ChannelApiServices``，定义于 ``web.api`` 根）缺省为
  None → 渠道运营**页面 router（``pages.channel``）与全部渠道 API Router**
  （``create_channel_router`` 的 15 个冻结端点，含 S7-01o 计划媒体准备动作）
  **整组不注册**，既有 Web 行为不变。
- ``channel_services`` 合法注入 → **同时**注册渠道页面 router 与
  ``create_channel_router(...)`` 全部端点（杜绝页面/API 半启用），所有端点统一
  经过既有全局安全中间件；九个服务字段（本地查询 / 写命令 / 账号轻量检查 /
  单 Listing 实时查询 / 官方类目 / 计划校验 / payload 编译器 / AI 建议 /
  S7-01o 渠道图片准备服务）必须满足 ``web.api.channel`` 各注入 Protocol，
  S7-01af 可选字段 ``optional_attributes`` 缺省 None 合法（仅新端点安全拒绝），
  ``clock`` 可选（None → 回退系统时钟）。
  组合校验（纯函数 ``_validate_channel_composition``）同样在 **FastAPI 构造与
  任何 include_router / mount 之前**完成，非法 / 缺失 / 半组启用抛
  ``ConfigurationError`` fail-closed。生产默认装配只做**显式依赖注入**：
  payload 编译器与 AI/实时/类目服务由组合方按各自 Port 显式提供，Web 层不推断
  生产渠道 payload、不从 variant_key 猜测颜色/尺码/图片映射。

Intake / Media / Inventory / Channel 四组相互独立：可分别关闭、只启用任一组或
同时启用，彼此不耦合。

商品目录（S7 商品库修复）：
- ``product_catalog``（``CatalogQueryProtocol``，production =
  ``application.product.catalog.ProductCatalogQueryService``）缺省为 None →
  商品列表页与 ``/products/{product_key}`` 落地页**整组不注册**，既有 Web 行为
  与既有合成 fixture 的落地页路由不受影响；合法注入时同时注册列表页与落地页，
  页面数据全部来自注入服务的活动 Revision 查询（Web 层不扫数据根、不读环境变量、
  不按哈希推断最新）。组合校验（纯函数
  ``_validate_product_catalog_composition``）同样在 **FastAPI 构造与任何
  include_router / mount 之前**完成。
"""

from __future__ import annotations

import json
import logging
from time import monotonic
from collections.abc import Callable, Iterable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from anyio import CapacityLimiter, to_thread

from commerce_ops.application.contracts import ErrorCode
from commerce_ops.application.contracts.errors import ConfigurationError

from . import pages
from .frontend_static import FrontendStaticFiles
from .api import (
    ChannelApiServices,
    IntakeAiScheduler,
    IntakeApiServices,
    InventoryApiServices,
    MediaApiServices,
    create_intake_router,
)
from .pages.media import router as media_pages_router
# S5-03C：库存与成本页面 router（与全部库存 API Router 绑定同一整组开关）。
from .pages.inventory import router as inventory_pages_router
# S6-05C：渠道运营页面 router（与全部渠道 API Router 绑定同一整组开关）。
from .pages.channel import router as channel_pages_router
from .ui_release import UI_RELEASE_TYPE
# Inventory 组合内部：四个 Router 工厂与五个注入 Protocol 直接从
# ``web.api.inventory`` 具体模块导入（供组合装配与构造期校验使用），不经
# ``web.api`` 根公开（与 Media 组合同一纪律）。
from .api.inventory import (
    AllocationCommandProtocol,
    AllocationQueryProtocol,
    InventoryClockProtocol,
    InventoryCommandProtocol,
    InventoryQueryProtocol,
    ProductWorkspaceQueryProtocol,
    create_inventory_router,
)
# Channel 组合内部：``create_channel_router`` 与九个注入 runtime Protocol 直接从
# ``web.api.channel`` 具体模块导入（供组合装配与构造期校验使用），不经 ``web.api``
# 根公开（与 Media / Inventory 组合同一纪律）。
from .api.channel import (
    ChannelAccountCheckService,
    ChannelAiSuggestionService,
    ChannelCatalogService,
    ChannelClock,
    ChannelCommandProtocol,
    ChannelListingLiveQueryService,
    ChannelMediaPreparationService,
    ChannelOptionalAttributeService,
    ChannelOptionalAttributeTaskService,
    ChannelPlanChecksService,
    ChannelQueryProtocol,
    PlanPayloadComposer,
    create_channel_router,
)
from .api.size_grids import SizeGridService, create_size_grids_router
# Media 组合内部：五个 Router 工厂与六字段 runtime Protocol 直接从各 ``media_*``
# 具体模块导入（供组合装配与构造期校验使用），不经 ``web.api`` 根公开。
from .api.media_detail import (
    DetailMediaActionService,
    create_detail_media_router,
)
from .api.media_gallery import (
    GalleryQueryService,
    GalleryUploadService,
    create_gallery_router,
)
from .api.media_hero import HeroQueryProtocol, create_hero_query_router
from .api.media_hero_actions import (
    HeroMutationActionService,
    create_hero_actions_router,
)
from .api.media_workspace import (
    WorkspaceQueryProtocol,
    create_workspace_router,
)
from .api.product_structure import (
    ProductStructureApiService,
    create_product_structure_router,
)
from .api.source_description import (
    SourceDescriptionApiService,
    create_source_description_router,
)
from .api.product_text_fields import (
    ProductTextFieldsApiService,
    create_product_text_fields_router,
)
from .api.product_facts_write import ProductFactsWriteApiService, create_product_facts_write_router
from .api.product_variant_dimensions import ProductVariantDimensionsApiService, create_product_variant_dimensions_router
from .api.size_measurements import (
    SizeMeasurementsApiService,
    create_size_measurements_router,
)
from .api.size_grid_guidance import create_size_grid_guidance_router
from .api.catalog_classification import create_catalog_classification_router
from .api.sales_packaging import create_sales_packaging_router
from .errors import register_error_handlers
from .pages import STATIC_DIR
from .pages.intake import router as intake_pages_router
# S7 商品库修复：商品目录页面组（列表 + 落地页）。与其它页面组同一纪律：只有
# 组合根显式注入目录只读查询服务时才注册（未注入则整组不注册，既有 Web 行为
# 不变）；工厂与运行时 Protocol 从具体页面模块导入。
from .pages.products import CatalogQueryProtocol, create_products_router
from .security import CsrfProtection, UserAccessResolver
from .security.csrf import DEFAULT_CSRF_MAX_AGE_SECONDS
from .security.gate import (
    DEFAULT_TRUSTED_PROXY_HOSTS,
    ErrorResult,
    GateState,
    SecurityGate,
)

_APP_NAME = "Commerce Ops Platform"
_APP_VERSION = "0.1.0"


def _as_host_set(values: Iterable[str], label: str) -> frozenset[str]:
    result = frozenset(v.strip().lower() for v in values if isinstance(v, str) and v.strip())
    return result


def _validate_collection(values: Any, label: str) -> None:
    if values is None:
        raise ConfigurationError(
            f"{label} must not be None",
            details={"field": label, "reason": "invalid"},
        )
    for raw in values:
        if not isinstance(raw, str) or not raw.strip():
            raise ConfigurationError(
                f"{label} entries must be non-empty strings",
                details={"field": label, "reason": "invalid"},
            )


#: Channel 组合包九字段 → ``web.api.channel`` 各注入 Protocol 的校验映射。
#: ``clock`` 可选（None → ``create_channel_router`` 回退系统时钟），单独校验。
#: S7-01o：``media_preparation`` 为必需服务字段——组合启用而缺失/不满足 Protocol
#: 一律在此 fail-closed（Web 层绝不半启用渠道图片门禁）。
_CHANNEL_FIELD_PROTOCOLS: tuple[tuple[str, type], ...] = (
    ("query", ChannelQueryProtocol),
    ("commands", ChannelCommandProtocol),
    ("account_checks", ChannelAccountCheckService),
    ("live_queries", ChannelListingLiveQueryService),
    ("catalog", ChannelCatalogService),
    ("plan_checks", ChannelPlanChecksService),
    ("payload_composer", PlanPayloadComposer),
    ("ai", ChannelAiSuggestionService),
    ("media_preparation", ChannelMediaPreparationService),
)


def _validate_channel_composition(
    channel_services: ChannelApiServices | None,
) -> None:
    """S6-05C：Channel 整组组合校验（纯函数，零副作用）。

    必须在 FastAPI 构造与任何 ``include_router`` / ``mount`` **之前**调用：任何
    非法组合（非 ``ChannelApiServices``、任一服务字段为 None / 缺失 / 不满足
    相应 runtime Protocol、``clock`` 非 None 但不满足 ``ChannelClock``）在此抛
    稳定 ``ConfigurationError`` fail-closed，保证非法 build 不会进入 app 构造
    与路由注册路径（不产生半启用 / 部分注册 app，也不触发构造副作用）。
    S7-01o：``media_preparation`` 是组合启用时的必需字段（缺失/不满足协议一律
    拒绝，杜绝「页面/API 已挂、媒体门禁缺失」的半启用状态）。
    缺省 None（整组关闭）合法。
    """
    if channel_services is None:
        return
    if not isinstance(channel_services, ChannelApiServices):
        raise ConfigurationError(
            "channel_services must be a ChannelApiServices bundle",
            details={"field": "channel_services", "reason": "dependency_invalid"},
        )
    for field, protocol in _CHANNEL_FIELD_PROTOCOLS:
        if not isinstance(getattr(channel_services, field, None), protocol):
            raise ConfigurationError(
                f"channel_services.{field} must satisfy {protocol.__name__}",
                details={"field": f"channel_services.{field}", "reason": "dependency_invalid"},
            )
    clock = channel_services.clock
    if clock is not None and not isinstance(clock, ChannelClock):
        raise ConfigurationError(
            "channel_services.clock must satisfy ChannelClock",
            details={"field": "channel_services.clock", "reason": "dependency_invalid"},
        )
    # S7-01af：可选属性建议服务为**可选**字段——缺省 None 合法（仅新端点安全拒绝）；
    # 非 None 时必须结构 conform（不留「已注入坏服务」的半配置状态）。
    optional_attributes = channel_services.optional_attributes
    if optional_attributes is not None and not isinstance(
        optional_attributes, ChannelOptionalAttributeService
    ):
        raise ConfigurationError(
            "channel_services.optional_attributes must satisfy"
            " ChannelOptionalAttributeService",
            details={
                "field": "channel_services.optional_attributes",
                "reason": "dependency_invalid",
            },
        )
    optional_attribute_tasks = channel_services.optional_attribute_tasks
    if optional_attribute_tasks is not None and not isinstance(
        optional_attribute_tasks, ChannelOptionalAttributeTaskService
    ):
        raise ConfigurationError(
            "channel_services.optional_attribute_tasks must satisfy ChannelOptionalAttributeTaskService",
            details={"field": "channel_services.optional_attribute_tasks", "reason": "dependency_invalid"},
        )
    category_recommendation = channel_services.category_recommendation
    if category_recommendation is not None:
        from .api.channel import ChannelCategoryRecommendationService
        if not isinstance(category_recommendation, ChannelCategoryRecommendationService):
            raise ConfigurationError(
                "channel_services.category_recommendation must satisfy ChannelCategoryRecommendationService",
                details={"field": "channel_services.category_recommendation", "reason": "dependency_invalid"},
            )
    size_grid_management = channel_services.size_grid_management
    if size_grid_management is not None and not isinstance(size_grid_management, SizeGridService):
        raise ConfigurationError(
            "channel_services.size_grid_management must satisfy SizeGridService",
            details={"field": "channel_services.size_grid_management", "reason": "dependency_invalid"},
        )


#: Inventory 组合包五字段 → ``web.api.inventory`` 各注入 Protocol 的校验映射。
#: ``clock`` 可选（None → ``create_inventory_router`` 回退系统时钟），单独校验。
_INVENTORY_FIELD_PROTOCOLS: tuple[tuple[str, type], ...] = (
    ("inventory_query", InventoryQueryProtocol),
    ("inventory_commands", InventoryCommandProtocol),
    ("allocation_query", AllocationQueryProtocol),
    ("allocation_commands", AllocationCommandProtocol),
    ("product_workspace_query", ProductWorkspaceQueryProtocol),
)


def _validate_inventory_composition(
    inventory_services: InventoryApiServices | None,
) -> None:
    """S5-03C：Inventory 整组组合校验（纯函数，零副作用）。

    必须在 FastAPI 构造与任何 ``include_router`` / ``mount`` **之前**调用：任何
    非法组合（非 ``InventoryApiServices``、任一服务字段为 None / 缺失 / 不满足
    相应 runtime Protocol、``clock`` 非 None 但不满足 ``InventoryClockProtocol``）
    在此抛稳定 ``ConfigurationError`` fail-closed，保证非法 build 不会进入 app
    构造与路由注册路径（不产生半启用 / 部分注册 app，也不触发构造副作用）。
    缺省 None（整组关闭）合法。
    """
    if inventory_services is None:
        return
    if not isinstance(inventory_services, InventoryApiServices):
        raise ConfigurationError(
            "inventory_services must be an InventoryApiServices bundle",
            details={"field": "inventory_services", "reason": "dependency_invalid"},
        )
    for field, protocol in _INVENTORY_FIELD_PROTOCOLS:
        if not isinstance(getattr(inventory_services, field, None), protocol):
            raise ConfigurationError(
                f"inventory_services.{field} must satisfy {protocol.__name__}",
                details={"field": f"inventory_services.{field}", "reason": "dependency_invalid"},
            )
    if inventory_services.distributions is not None:
        from .api.inventory_distributions import InventoryDistributionProtocol
        if not isinstance(inventory_services.distributions, InventoryDistributionProtocol):
            raise ConfigurationError("inventory distributions are not configured",
                                     details={"reason": "dependency_invalid"})
    if inventory_services.channel_stock is not None or inventory_services.channel_stock_catalog is not None:
        from .api.channel_inventory import ChannelStockProtocol, ChannelStockCatalogProtocol
        if (not isinstance(inventory_services.channel_stock, ChannelStockProtocol)
                or not isinstance(inventory_services.channel_stock_catalog, ChannelStockCatalogProtocol)):
            raise ConfigurationError("channel stock services are not configured",
                                     details={"reason": "dependency_invalid"})
    clock = inventory_services.clock
    if clock is not None and not isinstance(clock, InventoryClockProtocol):
        raise ConfigurationError(
            "inventory_services.clock must satisfy InventoryClockProtocol",
            details={"field": "inventory_services.clock", "reason": "dependency_invalid"},
        )


#: Media 组合包六字段 → 各 Router 模块 runtime Protocol 的校验映射。
_MEDIA_FIELD_PROTOCOLS: tuple[tuple[str, type], ...] = (
    ("detail_action", DetailMediaActionService),
    ("gallery_upload", GalleryUploadService),
    ("gallery_query", GalleryQueryService),
    ("hero_query", HeroQueryProtocol),
    ("hero_mutation", HeroMutationActionService),
    ("workspace_query", WorkspaceQueryProtocol),
)


def _validate_media_composition(
    media_services: MediaApiServices | None,
) -> None:
    """S4-02G1/02H1：Media 整组组合校验（纯函数，零副作用）。

    必须在 FastAPI 构造与任何 ``include_router`` / ``mount`` **之前**调用：任何
    非法组合（非 ``MediaApiServices``、任一字段为 None / 缺失 / 不满足相应
    runtime Protocol）在此抛稳定 ``ConfigurationError`` fail-closed，保证非法
    build 不会进入 app 构造与路由注册路径（不产生半启用 / 部分注册 app，也不
    触发构造副作用）。缺省 None（整组关闭）合法。
    """
    if media_services is None:
        return
    if not isinstance(media_services, MediaApiServices):
        raise ConfigurationError(
            "media_services must be a MediaApiServices bundle",
            details={"field": "media_services", "reason": "dependency_invalid"},
        )
    for field, protocol in _MEDIA_FIELD_PROTOCOLS:
        if not isinstance(getattr(media_services, field, None), protocol):
            raise ConfigurationError(
                f"media_services.{field} must satisfy {protocol.__name__}",
                details={"field": f"media_services.{field}", "reason": "dependency_invalid"},
            )


def _validate_product_catalog_composition(
    product_catalog: CatalogQueryProtocol | None,
) -> None:
    """S7 商品库修复：商品目录页面组组合校验（纯函数，零副作用）。

    必须在 FastAPI 构造与任何 ``include_router`` / ``mount`` **之前**调用：注入
    对象不满足 ``CatalogQueryProtocol``（缺少 ``list_products`` /
    ``get_product`` 只读面）时抛稳定 ``ConfigurationError`` fail-closed，保证非法
    build 不会进入路由注册路径（不产生半启用 / 部分注册 app）。缺省 None（整组
    关闭）合法。
    """
    if product_catalog is None:
        return
    if not isinstance(product_catalog, CatalogQueryProtocol):
        raise ConfigurationError(
            "product_catalog must satisfy CatalogQueryProtocol",
            details={"field": "product_catalog", "reason": "dependency_invalid"},
        )


def _validate_product_structure_composition(service: ProductStructureApiService | None) -> None:
    if service is None:
        return
    if not isinstance(service, ProductStructureApiService):
        raise ConfigurationError(
            "product_structure must satisfy ProductStructureApiService",
            details={"field": "product_structure", "reason": "dependency_invalid"},
        )


def _validate_source_description_composition(service: SourceDescriptionApiService | None) -> None:
    if service is None:
        return
    if not isinstance(service, SourceDescriptionApiService):
        raise ConfigurationError(
            "source_description must satisfy SourceDescriptionApiService",
            details={"field": "source_description", "reason": "dependency_invalid"},
        )


def _validate_product_text_fields_composition(service: ProductTextFieldsApiService | None) -> None:
    if service is None:
        return
    if not isinstance(service, ProductTextFieldsApiService):
        raise ConfigurationError("product_text_fields must satisfy ProductTextFieldsApiService",
                                 details={"field": "product_text_fields", "reason": "dependency_invalid"})


def _validate_size_measurements_composition(service: SizeMeasurementsApiService | None) -> None:
    if service is None:
        return
    if not isinstance(service, SizeMeasurementsApiService):
        raise ConfigurationError(
            "size_measurements must satisfy SizeMeasurementsApiService",
            details={"field": "size_measurements", "reason": "dependency_invalid"},
        )


def _validate_intake_composition(
    intake_services: IntakeApiServices | None,
    intake_ai_scheduler: IntakeAiScheduler | None,
) -> None:
    """S3-04D3：Intake 组合校验（纯函数，零副作用）。

    必须在 FastAPI 构造与任何 ``include_router`` / ``mount`` **之前**调用：任何
    非法组合在此抛稳定 ``ConfigurationError``，保证非法 build 不会进入 app 构造
    与路由注册路径（fail-closed，不产生半启用 app，也不触发构造副作用）。
    """
    if intake_services is None and intake_ai_scheduler is not None:
        raise ConfigurationError(
            "intake_ai_scheduler requires intake_services; refusing a scheduler-only build",
            details={"field": "intake_ai_scheduler", "reason": "intake_services_required"},
        )
    if intake_services is not None:
        if not isinstance(intake_services, IntakeApiServices):
            raise ConfigurationError(
                "intake_services must be an IntakeApiServices bundle",
                details={"field": "intake_services", "reason": "dependency_invalid"},
            )
        if intake_ai_scheduler is not None and not callable(
            getattr(intake_ai_scheduler, "schedule", None)
        ):
            raise ConfigurationError(
                "intake_ai_scheduler must expose a schedule(*, job, context) method",
                details={"field": "intake_ai_scheduler", "reason": "dependency_invalid"},
            )


class SecurityMiddleware:
    """把 SecurityGate 的检查结果用于放行/拒绝，并把 GateState 写入 scope state。"""

    __slots__ = ("app", "_gate", "_machine_gate", "_identity_slots")

    def __init__(self, app: Any, gate: SecurityGate, machine_gate: Any = None) -> None:
        self.app = app
        self._gate = gate
        self._machine_gate = machine_gate
        self._identity_slots = CapacityLimiter(4)

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if not self._gate.should_apply(scope):
            await self.app(scope, receive, send)
            return
        from .security.machine import MCP_METADATA_PATH as METADATA_PATH
        if scope.get("path") == METADATA_PATH:
            gate = self._machine_gate
            if gate is None or gate.native_oauth is None:
                return await JSONResponse(status_code=404, content={"error": "not_found"})(scope, receive, send)
            error = gate.transport_error(scope)
            if error is not None:
                return await JSONResponse(status_code=error.status, content=error.to_envelope())(scope, receive, send)
            return await gate.native_oauth.metadata(scope, receive, send)
        if scope.get("path", "").startswith("/public/channel-media"):
            err = self._gate.inspect_public_media(scope)
            if err is not None:
                response = JSONResponse(status_code=err.status, content=err.to_envelope())
                await response(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return
        state: GateState | None
        err: ErrorResult | None
        if scope.get("path", "").startswith("/machine"):
            from .security.machine import MachineSecurityGate
            machine_gate = self._machine_gate or MachineSecurityGate(None, self._gate.trusted_proxy_hosts)
            machine_body: object = None
            if machine_gate.requires_body(scope):
                body = bytearray()
                more_body = True
                while more_body:
                    message = await receive()
                    if message.get("type") == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > 10 * 1024 * 1024:
                        response = JSONResponse(status_code=400, content=ErrorResult(
                            400, ErrorCode.INVALID_ARGUMENT, "machine_action_not_allowed",
                        ).to_envelope())
                        await response(scope, receive, send)
                        return
                    body.extend(chunk)
                    more_body = bool(message.get("more_body", False))
                try:
                    parsed = json.loads(body) if body else None
                    machine_body = parsed if isinstance(parsed, dict) else None
                except (UnicodeDecodeError, json.JSONDecodeError):
                    machine_body = None
                buffered = bytes(body)
                replayed = False
                original_receive = receive

                async def replay_body() -> dict[str, Any]:
                    nonlocal replayed
                    if not replayed:
                        replayed = True
                        return {"type": "http.request", "body": buffered, "more_body": False}
                    return await original_receive()

                receive = replay_body
            inspect = machine_gate.inspect
            options = {"body": machine_body, "oauth_grant": await machine_gate.oauth_grant_for(scope)}
        else:
            inspect = self._gate.inspect
            options = {}
        # Both identity resolvers can block on SQLite. Never run them on the event loop.
        started = monotonic()
        def resolve_identity():
            running = monotonic()
            return running, inspect(scope, **options)

        try:
            running, (state, err) = await to_thread.run_sync(resolve_identity, limiter=self._identity_slots)
        except Exception:
            logging.getLogger("commerce_ops.performance").warning(
                "identity_check_failed elapsed_ms=%d", (monotonic() - started) * 1000)
            raise
        checked = monotonic()
        if err is not None:
            # Fixed route label and server-generated reason only: never log headers,
            # actor, account, query strings, bodies, or credentials.
            if scope.get("path", "").startswith("/api/v1/channel/inventory/"):
                logging.getLogger("commerce_ops.inventory_read").warning(
                    "inventory_security_rejected status=%s reason=%s", err.status, err.reason)
            headers = {}
            if (err.status == 401 and scope.get("path") == "/machine/v1/mcp"
                    and self._machine_gate and self._machine_gate.native_oauth):
                headers["WWW-Authenticate"] = self._machine_gate.native_oauth.challenge
                headers["Cache-Control"] = "no-store"
            response = JSONResponse(status_code=err.status, content=err.to_envelope(), headers=headers)
            await response(scope, receive, send)
            return
        assert state is not None
        from commerce_ops.application.system.machine_grants import Session
        if isinstance(state, Session):
            response = JSONResponse(content={"access_token": state.access_token,
                "refresh_token": state.refresh_token, "expires_at": state.expires_at},
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
            await response(scope, receive, send)
            return
        # 展开到 scope state：FastAPI ``request.state`` 据此提供 actor/role/host 等。
        flattened = {
            "gate": state,
            "actor": state.actor,
            "role": state.role,
            "host": state.host,
            "request_id": state.request_id,
            "idempotency_key": state.idempotency_key,
        }
        scope.setdefault("state", {}).update(flattened)
        # Time response headers, excluding background work and streamed downloads.
        async def timed_send(message):
            if message["type"] == "http.response.start":
                elapsed = monotonic() - started
                path = scope.get("path", "")
                if (scope.get("method") == "GET" and message["status"] == 200 and (
                    path in {"/products", "/preview/react/products", "/api/v1/products/catalog",
                             "/api/v1/channel/catalog-publications", "/api/v1/catalog/classifications",
                             "/api/v1/sales/workbench/catalog-metrics"}
                    or path.startswith("/static/frontend/assets/")
                    or "thumbnail_timing" in scope
                )):
                    # Numeric durations only. App includes thumbnail queue and work.
                    timings = {"identity_queue": running - started, "identity_work": checked - running,
                               "app": elapsed - (checked - started), **scope.get("thumbnail_timing", {})}
                    value = ", ".join(f"{k};dur={v*1000:.2f}" for k, v in timings.items())
                    message["headers"] = [*message.get("headers", []), (b"server-timing", value.encode("ascii"))]
                if elapsed >= 1 or message["status"] >= 500:
                    # Only framework route names, never path parameters or request data.
                    logging.getLogger("commerce_ops.performance").warning(
                        "response_start route=%s status=%d identity_ms=%d elapsed_ms=%d request_id=%s identity_queue_ms=%d identity_work_ms=%d",
                        getattr(scope.get("route"), "name", "unknown"), message["status"],
                        (checked - started) * 1000, elapsed * 1000, state.request_id,
                        (running - started) * 1000, (checked - running) * 1000)
            await send(message)

        from .security.machine import MCP_PATH
        if scope["path"] == MCP_PATH and self._machine_gate and self._machine_gate.mcp:
            return await self._machine_gate.mcp(scope, receive, timed_send)
        from commerce_ops.application.api_usage import web_actor
        with web_actor(state.actor, "machine_scopes" in scope["state"]):
            await self.app(scope, receive, timed_send)


def create_app(
    *,
    resolve_user_role: UserAccessResolver | None = None,
    csrf_secret: str | bytes | None = None,
    trusted_proxy_hosts: Iterable[str] = DEFAULT_TRUSTED_PROXY_HOSTS,
    allowed_hosts: Iterable[str] = (),
    csrf_max_age_seconds: int = DEFAULT_CSRF_MAX_AGE_SECONDS,
    clock: Callable[[], float] | None = None,
    intake_services: IntakeApiServices | None = None,
    intake_ai_scheduler: IntakeAiScheduler | None = None,
    media_services: MediaApiServices | None = None,
    inventory_services: InventoryApiServices | None = None,
    channel_services: ChannelApiServices | None = None,
    ads_services: Any | None = None,
    promotions_service: Any | None = None,
    costing_service: Any | None = None,
    api_usage_service: Any | None = None,
    sales_services: Any | None = None,
    sales_workbench: Any | None = None,
    finance_service: Any | None = None,
    product_catalog: CatalogQueryProtocol | None = None,
    product_structure: ProductStructureApiService | None = None,
    source_description: SourceDescriptionApiService | None = None,
    product_text_fields: ProductTextFieldsApiService | None = None,
    product_facts_write: ProductFactsWriteApiService | None = None,
    product_variant_dimensions: ProductVariantDimensionsApiService | None = None,
    size_measurements: SizeMeasurementsApiService | None = None,
    product_management: Any | None = None,
    intake_notes: Any | None = None,
    catalog_classification: Any | None = None,
    sales_packaging: Any | None = None,
    machine_identity: Any | None = None,
    native_oauth: Any | None = None,
    hero_shop_service: Any | None = None,
    closed_listing_release_service: Any | None = None,
    family_append_service: Any | None = None,
    published_content_service: Any | None = None,
    published_content_catalog: Any | None = None,
    paris_content_service: Any | None = None,
    public_derived_media_service: Any | None = None,
    public_publish_media_service: Any | None = None,
) -> FastAPI:
    """构造 Web FastAPI 应用。

    所有参数显式注入；不读取环境变量、不触碰数据根/运行态。可信 peer 默认只含
    回环（``127.0.0.1``/``::1``）；允许 Host 默认空集（fail-closed）。测试须显式
    信任 TestClient peer 与 Host。

    ``intake_services`` / ``intake_ai_scheduler``（S3-04D3 可选注入）：

    - 两者都缺省 → Intake 页面与 API 整组不注册（既有 Web 行为不变）。
    - 只注入 ``intake_services`` → Intake 页面与 API 同时注册，AI 后台用默认
      进程内线程调度器（线程只在 AI start 成功后创建）。
    - 只注入 ``intake_ai_scheduler``（services 缺省）→ ``ConfigurationError``
      fail-closed；``intake_ai_scheduler`` 无 ``schedule`` 方法或
      ``intake_services`` 非 ``IntakeApiServices`` 同理拒绝。

    ``media_services``（S4-02G1/02H1 + S4-03C 可选注入）：

    - 缺省 → 媒体页面与全部媒体 Router 整组不注册（既有 Web 行为不变）。
    - 合法注入 → **同时**注册媒体页面 router 与 detail / gallery / hero query /
      hero actions / workspace 五个 Router；任一字段非 ``MediaApiServices`` /
      缺失 / 不满足相应 runtime Protocol → ``ConfigurationError`` fail-closed。
      （页面与 API 共用同一整组开关：不会出现只挂页面或只挂 API 的半启用 app。）

    ``inventory_services``（S5-03C 可选注入，``InventoryApiServices`` 定义于
    ``web.api`` 根）：

    - 缺省 → 库存与成本页面与全部库存 Router（workspace / movements /
      actions / reallocations）整组不注册（既有 Web 行为不变）。
    - 合法注入 → **同时**注册库存与成本页面 router 与
      ``create_inventory_router`` 四个端点；五个服务字段非
      ``InventoryApiServices`` / 任一缺失或不满足 ``web.api.inventory`` 相应
      注入 Protocol → ``ConfigurationError`` fail-closed；``clock`` 可选（None
      → 回退系统 UTC 时钟）。页面与 API 共用同一整组开关，不半启用。

    ``channel_services``（S6-05C 可选注入，``ChannelApiServices`` 定义于
    ``web.api`` 根）：

    - 缺省 → 渠道运营页面与全部渠道 API Router（``create_channel_router`` 的
      15 个冻结端点（S7-01af 追加 ``/ai/optional-attributes``），含 S7-01o
      ``.../media/actions``）整组不注册（既有 Web 行为
      不变）。
    - 合法注入 → **同时**注册渠道页面 router（``pages.channel``）与
      ``create_channel_router`` 全部端点；九个服务字段非 ``ChannelApiServices``
      / 任一缺失或不满足 ``web.api.channel`` 相应注入 Protocol（S7-01o 起含
      ``media_preparation`` 必需字段；S7-01af 的 ``optional_attributes`` 为可选
      字段，缺省 None 时仅新端点安全拒绝）→ ``ConfigurationError`` fail-closed；
      ``clock`` 可选（None → 回退系统 UTC 时钟）。页面与 API 共用同一整组开关，
      不半启用。

    Intake / Media / Inventory / Channel 四组彼此独立：可分别关闭、只启用任一组
    或同时启用。全部组合校验由 ``_validate_intake_composition`` /
    ``_validate_media_composition`` / ``_validate_inventory_composition`` /
    ``_validate_channel_composition`` 在 **FastAPI 构造与任何 include_router/mount
    之前**完成（非法 build 不进入路由注册路径）。

    ``product_catalog``（S7 商品库修复可选注入，运行时协议 ``CatalogQueryProtocol``，
    production = ``application.product.catalog.ProductCatalogQueryService``）：

    - 缺省 → 商品列表页与 ``/products/{product_key}`` 落地页整组不注册（既有 Web
      行为不变，既有合成 fixture 的落地页路由不受影响）。
    - 合法注入 → 同时注册 ``GET /products``（列表）与 ``GET /products/{product_key}``
      （落地页），二者共享同一 Application 只读查询服务；注入对象不满足协议 →
      ``ConfigurationError`` fail-closed。页面数据完全来自注入服务的活动 Revision
      查询，Web 层不扫数据根、不读环境变量、不按哈希推断最新。图片 / 库存入口只在
      ``media_services`` / ``inventory_services`` 已装配时渲染真实链接。

    ``channel_services`` 注入的 ``payload_composer`` 是**唯一**的正式发布 payload
    编译器来源（Web 层不推断生产渠道 payload，也不从 variant_key 猜测颜色 / 尺码
    / 图片映射）；``account_checks`` / ``live_queries`` / ``catalog`` /
    ``plan_checks`` / ``ai`` / ``media_preparation`` 分别为账号轻量检查 / 单
    Listing 实时查询 / 官方类目 / 确认前计划校验 / 类目搜索词 AI 建议 / 渠道图片
    准备编排（只读 ``inspect`` 门禁 + 显式 ``prepare``）的**真实 concrete
    service**（如 ``adapters.channel.ChannelReadServices`` /
    ``application.channel.ChannelPlanChecksService`` /
    ``application.channel.ChannelAiSuggestionService`` /
    ``application.channel.ChannelMediaPreparationService``），由组合方显式提供。
    Web 层绝不隐式上传：渠道图片只经 ``.../media/actions`` 的显式 ``prepare``。
    """
    if public_derived_media_service is not None and not callable(getattr(public_derived_media_service, "read", None)):
        raise ConfigurationError("public derived media service is invalid")
    _validate_intake_composition(intake_services, intake_ai_scheduler)
    _validate_media_composition(media_services)
    _validate_inventory_composition(inventory_services)
    _validate_channel_composition(channel_services)
    if sales_services is not None and not all(
        callable(getattr(sales_services, method, None))
        for method in ("accounts", "orders", "shipments", "detail", "export_csv", "labels")
    ):
        raise ConfigurationError("sales service is not configured",
                                 details={"field": "sales_services", "reason": "dependency_invalid"})
    if sales_workbench is not None and not all(
        callable(getattr(sales_workbench, method, None))
        for method in ("accounts", "query", "order_detail")
    ):
        raise ConfigurationError("sales workbench is not configured",
                                 details={"field": "sales_workbench", "reason": "dependency_invalid"})
    if ads_services is not None and not all(
        callable(getattr(ads_services, method, None))
        for method in ("accounts", "report", "export_csv")
    ):
        raise ConfigurationError("ads service is not configured",
                                 details={"field": "ads_services", "reason": "dependency_invalid"})
    if promotions_service is not None and not all(
        callable(getattr(promotions_service, method, None))
        for method in ("accounts", "catalog", "preview", "get_plan", "history", "confirm", "execute_next", "reconcile")
    ):
        raise ConfigurationError("promotions service is not configured",
                                 details={"field": "promotions_service", "reason": "dependency_invalid"})
    if costing_service is not None and not all(callable(getattr(costing_service, name, None)) for name in ("accounts", "rules", "save_rules", "calculate", "latest", "history", "listing_estimates")):
        raise ConfigurationError("costing service is not configured", details={"field": "costing_service", "reason": "dependency_invalid"})
    if (published_content_service is None) != (published_content_catalog is None):
        raise ConfigurationError(
            "published content service and catalog must be configured together",
            details={"field": "published_content_service", "reason": "dependency_invalid"},
        )
    if published_content_service is not None and (
        not all(callable(getattr(published_content_service, method, None))
                for method in ("accounts", "read", "preview", "confirm", "get", "list", "reconcile"))
        or not callable(getattr(published_content_catalog, "catalog", None))
    ):
        raise ConfigurationError(
            "published content services are not configured",
            details={"field": "published_content_service", "reason": "dependency_invalid"},
        )
    if paris_content_service is not None and not all(
        callable(getattr(paris_content_service, method, None))
        for method in ("read", "preview", "get", "confirm", "reconcile")
    ):
        raise ConfigurationError("Paris content service is not configured",
                                 details={"field": "paris_content_service", "reason": "dependency_invalid"})
    _validate_product_catalog_composition(product_catalog)
    _validate_product_structure_composition(product_structure)
    _validate_source_description_composition(source_description)
    _validate_product_text_fields_composition(product_text_fields)
    for field, service, protocol in (
        ("product_facts_write", product_facts_write, ProductFactsWriteApiService),
        ("product_variant_dimensions", product_variant_dimensions, ProductVariantDimensionsApiService),
    ):
        if service is not None and not isinstance(service, protocol):
            raise ConfigurationError("invalid product mutation service",
                details={"field": field, "reason": "dependency_invalid"})

    _validate_size_measurements_composition(size_measurements)
    for service_name, service in (("product_management", product_management), ("intake_notes", intake_notes)):
        if service is not None and not all(callable(getattr(service, method, None)) for method in ("get", "update")):
            raise ConfigurationError("product service is not configured", details={"field": service_name, "reason": "dependency_invalid"})
    _validate_collection(trusted_proxy_hosts, "trusted_proxy_hosts")
    _validate_collection(allowed_hosts, "allowed_hosts")

    csrf = CsrfProtection(
        secret=csrf_secret,
        max_age_seconds=csrf_max_age_seconds,
        clock=clock,
    )
    gate = SecurityGate(
        trusted_proxy_hosts=_as_host_set(trusted_proxy_hosts, "trusted_proxy_hosts"),
        allowed_hosts=_as_host_set(allowed_hosts, "allowed_hosts"),
        csrf=csrf,
        resolver=resolve_user_role,
    )

    app = FastAPI(
        title=_APP_NAME,
        version=_APP_VERSION,
        docs_url=None,
        redoc_url=None,
    )
    app.state.gate = gate
    app.state.csrf = csrf
    app.state.resolve_user_role = resolve_user_role
    app.state.trusted_proxy_hosts = gate.trusted_proxy_hosts
    app.state.allowed_hosts = gate.allowed_hosts
    app.state.ui_release_type = UI_RELEASE_TYPE

    register_error_handlers(app)
    from .security.machine import MachineSecurityGate
    grants = getattr(machine_identity, "grants", None)
    app.state.grants_enabled = grants is not None
    if api_usage_service is not None:
        from .api.api_usage import router_for as usage_router
        app.include_router(usage_router(api_usage_service))
    if grants is not None:
        from .api.grant_admin import router_for
        app.include_router(router_for(grants, getattr(channel_services, "query", None)))
    machine_gate = MachineSecurityGate(machine_identity, gate.trusted_proxy_hosts)
    if native_oauth is not None and grants is None:
        raise ConfigurationError("OAuth 必须使用现有应用授权服务")
    machine_gate.native_oauth = native_oauth
    app.add_middleware(SecurityMiddleware, gate=gate, machine_gate=machine_gate)
    if public_derived_media_service is not None:
        from .api.public_derived import create_public_derived_router
        app.include_router(create_public_derived_router(public_derived_media_service))
    if public_publish_media_service is not None:
        from .api.public_derived import create_public_publish_router
        app.include_router(create_public_publish_router(public_publish_media_service))
    if UI_RELEASE_TYPE == "legacy":
        app.include_router(pages.router)
    else:
        from fastapi.routing import APIRoute
        app.router.routes.append(APIRoute("/healthz", pages.healthz, methods=["GET"]))
    from .pages.react_preview import router as react_preview_router
    if UI_RELEASE_TYPE == "legacy":
        app.include_router(react_preview_router)
    # 页面组可用性标记：导航与跨页链接只渲染真实可用入口（未装配组不出链接）。
    app.state.catalog_pages_enabled = product_catalog is not None
    app.state.media_pages_enabled = media_services is not None
    app.state.inventory_pages_enabled = inventory_services is not None
    app.state.intake_pages_enabled = intake_services is not None
    app.state.channel_pages_enabled = channel_services is not None
    app.state.ads_pages_enabled = ads_services is not None
    app.state.promotions_pages_enabled = promotions_service is not None
    app.state.sales_pages_enabled = sales_services is not None
    app.state.finance_pages_enabled = finance_service is not None
    app.state.product_catalog = product_catalog
    app.state.product_structure = product_structure
    app.state.source_description = source_description
    app.state.product_text_fields = product_text_fields
    app.state.product_facts_write = product_facts_write
    app.state.product_variant_dimensions = product_variant_dimensions
    app.state.size_measurements = size_measurements
    app.state.product_management = product_management
    app.state.intake_notes = intake_notes
    app.state.catalog_classification = catalog_classification
    app.state.sales_packaging = sales_packaging
    # -- S7 商品库修复：商品目录页面组显式组合装配（校验已在 FastAPI 构造前完成）
    # 进入本段即代表组合合法：列表页与落地页同时注册（不半启用）。页面导航与
    # 跨页（图片 / 库存 / 新建入库）链接按**实际注册路由**渲染，只出真实可用入口。
    if product_catalog is not None:
        app.include_router(create_products_router(product_catalog, include_pages=UI_RELEASE_TYPE == "legacy"))
    if product_structure is not None:
        app.include_router(create_product_structure_router(product_structure))
    if source_description is not None:
        app.include_router(create_source_description_router(source_description))
    if product_facts_write is not None:
        app.include_router(create_product_facts_write_router(product_facts_write))
    if product_variant_dimensions is not None:
        app.include_router(create_product_variant_dimensions_router(product_variant_dimensions))
    if product_text_fields is not None:
        app.include_router(create_product_text_fields_router(product_text_fields))
    if size_measurements is not None:
        app.include_router(create_size_measurements_router(size_measurements))
    if product_management is not None:
        from .api.product_management import create_product_management_router
        app.include_router(create_product_management_router(product_management))
    if intake_notes is not None:
        from .api.intake_notes import create_intake_notes_router
        app.include_router(create_intake_notes_router(intake_notes))
    if catalog_classification is not None:
        app.include_router(create_catalog_classification_router(catalog_classification))
    if sales_packaging is not None:
        app.include_router(create_sales_packaging_router(sales_packaging))
    if machine_identity is not None:
        from .api.machine_catalog import create_machine_capabilities_router
        catalog_machine_enabled = catalog_classification is not None and product_catalog is not None
        app.include_router(create_machine_capabilities_router(catalog_enabled=catalog_machine_enabled))
    if machine_identity is not None and catalog_classification is not None and product_catalog is not None:
        from .api.machine_catalog import create_machine_catalog_router
        app.include_router(create_catalog_classification_router(catalog_classification, prefix="/machine/v1/catalog"))
        app.include_router(create_machine_catalog_router(product_catalog, catalog_classification))
        if (media_services is not None and sales_packaging is not None
                and callable(getattr(product_structure, "find_sku", None))
                and callable(getattr(product_structure, "facts", None))):
            from .api.product_query import create_product_query_router
            from commerce_ops.application.product.query import ProductQuery
            query = ProductQuery(product_catalog, catalog_classification, product_structure,
                                 sales_packaging, media_services.workspace_query,
                                 media_services.gallery_query, media_services.hero_query)
            from commerce_ops.application.product.operating_data import OperatingData
            business = OperatingData(source_description, inventory_services, channel_services,
                                     media_services.workspace_query, sales_workbench,
                                     getattr(ads_services, "analytics", None), finance_service)
            app.include_router(create_product_query_router(query, business))
            app.state.product_query_enabled = True
            from commerce_ops.mcp.server import install
            install(app, machine_gate, query, business, media=media_services, intake=intake_services, channels=channel_services,
                    inventory=inventory_services, hero=hero_shop_service, content=published_content_service,
                    family=family_append_service, release=closed_listing_release_service, costing=costing_service,
                    trends=costing_service.market_trends() if callable(getattr(costing_service, "market_trends", None)) else None)
    app.mount("/static", FrontendStaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")

    # -- S3-04D3：Intake 显式组合装配（校验已在 FastAPI 构造前完成） --------
    # 进入本段即代表组合合法：Intake 页面与 API 同时挂载（不半启用）。
    if intake_services is not None:
        if UI_RELEASE_TYPE == "legacy":
            app.include_router(intake_pages_router)
        app.include_router(create_intake_router(intake_services, ai_scheduler=intake_ai_scheduler))

    # -- S4-02G1/02H1 + S4-03C：Media 显式整组组合装配（校验已在 FastAPI 构造
    # 前完成）--------------------------------------------------------------
    # 进入本段即代表组合合法：媒体页面 router 与全部媒体 Router 同时注册
    # （页面 → detail → gallery → hero query → hero actions → workspace；不半
    # 启用），端点统一经过既有 SecurityMiddleware。
    if media_services is not None:
        if UI_RELEASE_TYPE == "legacy":
            app.include_router(media_pages_router)
        app.include_router(create_detail_media_router(media_services.detail_action))
        app.include_router(
            create_gallery_router(
                upload=media_services.gallery_upload,
                query=media_services.gallery_query,
            )
        )
        app.include_router(create_hero_query_router(media_services.hero_query))
        app.include_router(create_hero_actions_router(media_services.hero_mutation))
        app.include_router(create_workspace_router(media_services.workspace_query))

    # -- S5-03C：Inventory 显式整组组合装配（校验已在 FastAPI 构造前完成）---
    # 进入本段即代表组合合法：库存与成本页面 router 与全部库存 API Router 同时
    # 注册（页面 → workspace → movements → actions → reallocations；不半启用），
    # 端点统一经过既有 SecurityMiddleware。
    if inventory_services is not None:
        if UI_RELEASE_TYPE == "legacy":
            app.include_router(inventory_pages_router)
        app.include_router(
            create_inventory_router(
                inventory_query=inventory_services.inventory_query,
                inventory_commands=inventory_services.inventory_commands,
                allocation_query=inventory_services.allocation_query,
                allocation_commands=inventory_services.allocation_commands,
                product_workspace_query=inventory_services.product_workspace_query,
                clock=inventory_services.clock,
            )
        )

    if inventory_services is not None and inventory_services.distributions is not None:
        from .api.inventory_distributions import create_inventory_distribution_router
        app.include_router(create_inventory_distribution_router(inventory_services.distributions))

    if inventory_services is not None and inventory_services.channel_stock is not None:
        from .api.channel_inventory import create_channel_inventory_router
        app.include_router(create_channel_inventory_router(
            inventory_services.channel_stock_catalog, inventory_services.channel_stock))

    # -- S6-05C：Channel 显式整组组合装配（校验已在 FastAPI 构造前完成）-----
    # 进入本段即代表组合合法：渠道页面 router 与全部渠道 API Router 同时注册
    # （页面 → 总览 → 账号 → Listing → 售价 → 类目 → AI → 计划 → Submission →
    # Job；不半启用），端点统一经过既有 SecurityMiddleware。payload_composer /
    # account_checks / live_queries / catalog / plan_checks / ai 均为组合方显式
    # 注入的依赖（真实 concrete service 或测试专用确定性实现）；本段不复制任何
    # Application 逻辑、不启动线程/网络/Worker。
    if channel_services is not None:
        if UI_RELEASE_TYPE == "legacy":
            app.include_router(channel_pages_router)
        app.include_router(
            create_channel_router(
                query=channel_services.query,
                commands=channel_services.commands,
                account_checks=channel_services.account_checks,
                live_queries=channel_services.live_queries,
                catalog=channel_services.catalog,
                plan_checks=channel_services.plan_checks,
                payload_composer=channel_services.payload_composer,
                ai=channel_services.ai,
                media_preparation=channel_services.media_preparation,
                optional_attributes=channel_services.optional_attributes,
                optional_attribute_tasks=channel_services.optional_attribute_tasks,
                category_recommendation=channel_services.category_recommendation,
                size_grid_management=channel_services.size_grid_management,
                external_listing_associations=channel_services.external_listing_associations,
                publish_recovery=channel_services.publish_recovery,
                clock=channel_services.clock,
            )
        )
        if channel_services.plan_drafts is not None:
            from .api.channel_plan_drafts import create_channel_plan_draft_router
            app.include_router(create_channel_plan_draft_router(channel_services.plan_drafts))
        if channel_services.external_listing_associations is not None:
            from .api.external_listing_association import attach_external_listing_associations
            attach_external_listing_associations(app, channel_services.external_listing_associations)
        if channel_services.size_grid_management is not None:
            app.include_router(create_size_grids_router(channel_services.size_grid_management))
        size_grid_guidance = getattr(channel_services, "size_grid_guidance", None)
        if size_grid_guidance is not None:
            app.include_router(create_size_grid_guidance_router(size_grid_guidance))
    if sales_services is not None:
        from .api.sales import create_sales_router
        from .pages.sales import create_sales_pages
        app.include_router(create_sales_router(sales_services))
        if UI_RELEASE_TYPE == "legacy":
            app.include_router(create_sales_pages())
    if sales_workbench is not None:
        from .api.sales_workbench import create_sales_workbench_router
        app.include_router(create_sales_workbench_router(sales_workbench))
        if channel_services is not None and media_services is not None:
            from .api.product_performance import performance_router
            app.include_router(performance_router(sales_workbench, channel_services, media_services, ads_services, hero_shop_service, finance_service))
    if finance_service is not None:
        from .api.finance import create_finance_router
        app.include_router(create_finance_router(finance_service))
    if promotions_service is not None:
        from .api.promotions import create_promotions_router
        from .pages.promotions import create_promotions_pages
        app.include_router(create_promotions_router(promotions_service))
        if UI_RELEASE_TYPE == "legacy":
            app.include_router(create_promotions_pages())
    if costing_service is not None:
        from .api.costing import create_costing_router
        from .costing_pages import create_costing_pages
        app.include_router(create_costing_router(costing_service))
        if callable(getattr(costing_service, "market_trends", None)):
            from .api.market_trends import create_trend_router
            app.include_router(create_trend_router(costing_service))
            app.state.market_enabled = True
        if UI_RELEASE_TYPE == "legacy":
            app.include_router(create_costing_pages())
    if hero_shop_service is not None:
        from .api.hero_shop_update import create_hero_shop_router
        app.include_router(create_hero_shop_router(hero_shop_service))
    if closed_listing_release_service is not None:
        from .api.closed_listing_release import create_closed_listing_release_router
        app.include_router(create_closed_listing_release_router(closed_listing_release_service))
    if family_append_service is not None:
        if not all(callable(getattr(family_append_service, method, None)) for method in ('preview','confirm','get','reconcile')):
            raise ConfigurationError('Family append service unavailable',details={'reason':'dependency_invalid'})
        from commerce_ops.web.api.family_append import create_family_append_router
        app.include_router(create_family_append_router(family_append_service))
    if published_content_service is not None:
        from .api.channel_content import create_channel_content_router
        app.include_router(create_channel_content_router(published_content_service, published_content_catalog))
    if paris_content_service is not None:
        from .api.paris_content import create_paris_content_router
        app.include_router(create_paris_content_router(paris_content_service))
    if ads_services is not None:
        from .api.ads import create_ads_router
        from .pages.ads import create_ads_pages
        app.include_router(create_ads_router(ads_services))
        if UI_RELEASE_TYPE == "legacy":
            app.include_router(create_ads_pages())
    if machine_identity is not None:
        from .api.machine_operations import create_machine_operations_router
        mounted_operations = create_machine_operations_router(app)
        machine_gate.register_operations(mounted_operations)
        app.state.machine_operations = mounted_operations
    if UI_RELEASE_TYPE == "react":
        _install_react_release_routes(app)
    return app


_REACT_RELEASE_PATHS = (
    "/", "/info", "/products", "/products/{productKey}/styles",
    "/products/{productKey}/sales-packaging", "/products/{productKey}/gallery",
    "/products/{productKey}/hero", "/products/{productKey}/detail-media",
    "/products/{productKey}/media/diagnostics",
    "/products/{productKey}/inventory", "/products/{productKey}/cost", "/products/{productKey}/performance", "/products/{productKey}/reviews", "/products/{productKey}/channels",
    "/products/{productKey}", "/channel", "/channel/accounts/{channelAccountKey}",
    "/channel/listings/{channelAccountKey}/{listingKey}", "/channel/size-grids",
    "/channel/size-grids/new", "/channel/content", "/channel/costing",
    "/channel/inventory", "/channel/plans/new", "/channel/plans/{planId}",
    "/channel/plans/{planId}/recovery", "/intake", "/intake/{sessionId}",
    "/sales", "/sales/orders", "/sales/aftersales", "/promotions", "/ads", "/market", "/finance", "/settings/authorizations", "/settings/api-usage",
)


def _install_react_release_routes(app: FastAPI) -> None:
    """Replace business HTML endpoints with only the compiled React route contract.

    API, machine, static and health endpoints remain registered from their existing
    routers. This is a build-time choice; there is no request or environment switch.
    """
    from fastapi.routing import APIRoute
    from fastapi.responses import RedirectResponse
    from urllib.parse import quote
    from .pages import NAVIGABLE_PRODUCT_KEY_RE
    from .pages.react_preview import react_preview

    def make_renderer(path: str):
        def render(request: Request):
            return react_preview(request, path=path.lstrip("/"))
        return render

    for path in _REACT_RELEASE_PATHS:
        app.router.routes.append(APIRoute(path, make_renderer(path), methods=["GET"], include_in_schema=False))

    def add_alias(old_path: str, destination: str):
        def redirect(request: Request):
            if destination in ("/settings/authorizations", "/settings/api-usage"):
                from .api.grant_admin import browser_admin
                browser_admin(request)
            params = request.path_params
            product_key = params.get("productKey")
            if product_key is not None and not NAVIGABLE_PRODUCT_KEY_RE.fullmatch(product_key):
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            target = destination.format(**{key: quote(str(value), safe="") for key, value in params.items()})
            query = request.url.query
            return RedirectResponse(target + (f"?{query}" if query else ""), status_code=307)
        app.router.routes.append(APIRoute(old_path, redirect, methods=["GET"], include_in_schema=False))

    add_alias("/preview/react", "/")
    for path in _REACT_RELEASE_PATHS:
        if path != "/":
            add_alias("/preview/react" + path, path)
    add_alias("/products/{productKey}/media", "/products/{productKey}/gallery")
    add_alias("/products/{productKey}/media/gallery", "/products/{productKey}/gallery")
    add_alias("/products/{productKey}/media/detail", "/products/{productKey}/detail-media")
    add_alias("/products/{productKey}/media/hero", "/products/{productKey}/hero")
