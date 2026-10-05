"""``commerce_ops.web.api.inventory``：S5 库存与成本 JSON API 薄 FastAPI Router
（S5-03A）。

本模块把 S5-01C 库存/采购成本查询/命令服务（``inventory.service``）、S5-02C
可用量/占用查询与安全重分配服务（``inventory.allocation_service``）与既有媒体
工作区查询服务（``media.workspace_query_service``，S4-02H1，商品级身份/变体
媒体事实）映射为商品「库存与成本」页的冻结 JSON API（路径与 S5-03B 前端
``static/js/inventory.js`` 「冻结 API 面」对齐）。**不复制领域、校验、余额迁移、
占用推导、权限、维护门禁、事务或时钟逻辑**；只做薄映射 + 严格请求形状 + 安全
公开投影。

冻结端点（本模块实现；都位于 ``/api/v1/products`` 资源根下）：

- ``GET  /{product_key}/inventory-workspace`` → 工作区视图 ``{data:{...}}``
  （只读；Viewer 可调用）：先经注入的媒体工作区查询服务取回该 Product 最新
  Revision 的商品级事实（product_name / product_status / product_type_key /
  revision_id / revision_number / style/variant 计数）与 style→variant 媒体结构，
  再逐 SKU（Registry 分配顺序）合并「库存/成本」
  （``InventoryQueryService.get_product_inventory`` 的 ``SkuInventoryView``）
  与「占用/可用量」（``AllocationQueryService.get_product_availability`` 的
  ``SkuAllocationView``），投影 ``balance`` / ``cost_current`` /
  ``cost_history`` / ``availability`` / ``allocations``，并按 ``internal_sku``
  对齐 style/variant 投影 ``variant_label``（es-CL 款式名 + 维度值确定性组合）
  与 ``thumbnail_sha256``（该 variant 有序 detail_media 首个可读 sha256，无则
  null）；``cover_sha256`` = 首个活动 SKU 的缩略图（无则 null）；另派生按请求
  角色能力的 ``capabilities`` 与 SKU 级 ``blocked`` 快捷修复清单。缺余额（账本
  未开户）= 0 库存语义、缺成本 = ``None``（绝不回退 0）——语义与 Application
  完全一致。**媒体工作区 SKU 集必须与 Registry SKU 集严格相等**，任一漂移
  fail-closed（``service_result_invalid``），不投影跨 Revision 数据。
- ``GET  /{product_key}/inventory/skus/{internal_sku}/movements`` → 单 SKU
  库存流水历史 ``{data:[{...}]}``（只读；Viewer 可调用）：只调用
  ``InventoryQueryService.get_sku_movements(product_key, internal_sku,
  context, limit)`` 窄面（由并行 S5-03A1 追加），**不直接访问 Repository**；
  安全投影前端所需字段（movement_type / quantity_delta /
  resulting_balance / reason / actor_id / occurred_at），不回显内部
  idempotency_key / operation_id / movement_id / 路径。``limit`` 查询参数：
  **省略时本层确定性地传默认 ``MOVEMENTS_DEFAULT_LIMIT``（100）**（服务面只接受
  1..``MOVEMENTS_LIMIT_MAX``=500，省略时必须给有界值，绝不传 None）；显式
  ``limit`` 必须落在 1..500 闭区间，501/0/负数/非整数在**服务调用前**稳定拒绝。
  空历史 = ``{data: []}``。
- ``POST /{product_key}/inventory/actions`` → 库存/成本写动作
  （``InventoryCommandService``），动作白名单：``receive``（商品入库）/
  ``issue``（商品出库）/ ``stocktake``（库存盘点）/ ``record_cost``
  （采购成本录入）；成功恒返回 ``{data:{...}}``。
- ``POST /{product_key}/inventory/reallocations`` → 重分配**一次创建**
  （``AllocationCommandService.create_reallocation``），动作 ``create``；返回
  ``{data: 计划投影}``（status = 稳定计划 token）或结构化
  ``{data:{status:"blocked", ...}}``（容量不足的 BLOCKED 结果，非异常，不伪装
  成功）。

设计边界（薄映射；与既有 Hero / Gallery / Detail / Workspace Media API 约定
一致）：

- **薄映射**：router 由 ``create_inventory_router`` 工厂创建，显式注入六个最小
  runtime Protocol（库存查询 / 库存命令 / 占用查询 / 占用命令 / 商品工作区查询 /
  时钟），构造期 runtime_checkable fail-closed 校验。库存查询 Protocol 额外声明
  ``get_sku_movements``（真实面由并行 S5-03A1 在 ``InventoryQueryService`` 上
  追加，组合验收在两者合并后接线）；商品工作区查询 Protocol 的真实对象为既有
  ``MediaWorkspaceQueryService``。本模块**不访问** Repository、DataPaths、
  SQLite、Files、Product Revision 正文、环境变量或媒体 bytes；不导入
  Infrastructure / Repository / pages / ``web.app``。能力（READ /
  product.write / pricing.write）、维护只读门禁（库存写与成本写经
  ``InventoryCommandService`` 内注入门禁；占用写 operation token
  ``inventory.write`` 经 ``AllocationCommandService`` 内注入门禁）、Product/SKU
  归属、余额迁移、幂等重放与冲突全部由注入 Application 服务权威判定，本 Router
  不复制、不绕过、不预判。
- **身份 / CSRF / 只读维护**：身份（可信回环代理 ``X-Authenticated-User``）、
  Host / Origin / CSRF / Idempotency-Key 与只读维护门禁由既有全局安全链与
  Application 服务强制；本模块只经 ``web_execution_context`` 消费
  ``ExecutionContext``。写端点不自行判定维护状态。
- **确定性身份派生**：请求级 ``operation_id`` / 成本 ``cost_record_id`` /
  重分配 ``plan_id`` + ``operation_id`` 由固定、域隔离的 kind + ``actor`` +
  非空 Idempotency-Key 单向 SHA-256 确定性派生（``derive_inventory_token``，
  与既有 ``derive_hero_token`` 同一纪律）：同请求重试得到同一身份，原始
  Idempotency-Key / actor 不进任何错误或成功输出。``occurred_at`` /
  ``created_at`` / ``effective_at`` 由注入时钟提供（``clock.now()``，tz-aware；
  未注入时回退系统 UTC 时钟）；测试注入固定时钟保证确定性重放。
- **请求严格形状**：动作请求逐动作独立严格 Pydantic 模型（``extra="forbid"`` +
  ``strict``）：所有数量 / 实盘数 / 目标数量为**严格整数**（bool / float /
  字符串 / 0 或负数按各自合同拒绝；金额为 CLP 正整数，实盘数与重分配目标允许
  0），``currency`` 只接受 ``"CLP"``，token 字段按稳定形状约束；任何违约在
  **服务调用前**稳定拒绝（零调用），静态脱敏消息，不回显动态非法值 / 异常
  repr / payload 原文。
- **错误卫生**：服务抛出的稳定 ``CommerceOpsError``（校验、权限、维护只读、
  冲突、库存不足等）原样交由既有统一错误处理器安全输出；应用层 BLOCKED /
  UNKNOWN 等**结构化结果**以稳定 status token / 稳定数值投影，不伪装成成功，
  不回显 secret / SQL / 路径 / 原始 payload。
- **结果 fail-closed**：服务返回类型不合 / 结果身份与请求漂移（operation /
  internal_sku / product_key）一律抛稳定 ``InvalidStateError``（reason
  ``service_result_invalid``），不投影跨请求数据，值不回显。

范围注记（对 Codex 组合验收透明）：``GET .../inventory/skus/{sku}/movements``
只经库存查询 Protocol 的 ``get_sku_movements`` 窄面消费（S5-03A1 负责在
``InventoryQueryService`` 追加并定义 limit/错误/排序语义；本模块不直接操作
Repository）；工作区视图的商品级身份 / 变体媒体 / 缩略图 / 封面全部来自注入的
媒体工作区查询服务（无相应媒体时按 null/空态安全回退，不伪造事实）。本模块不
注册到 ``web.app`` / ``web.api`` 根——组合装配阶段由 Codex 显式
``app.include_router(create_inventory_router(...))`` 完成（须在 S5-03A1 合并
后接线，真实 ``InventoryQueryService`` 才能满足库存查询 Protocol）。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Annotated, Any, Final, Literal, Protocol, Union, runtime_checkable

from fastapi import APIRouter, Body, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.inventory.allocation_service import (
    CreateReallocationRequest,
    ReallocationBlockedResult,
    ReallocationPlan,
    ReallocationStep,
    SkuAllocationView,
)
from commerce_ops.application.inventory.contracts import (
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    InventoryMovement,
    MovementType,
    PurchaseCostRecord,
    StocktakeLine,
    StocktakeRequest,
)
from commerce_ops.application.inventory.service import SkuInventoryView
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceMediaView,
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)

from ..deps import web_execution_context

# ---------------------------------------------------------------------------
# 路由常量（S5-03A 合同；与 S5-03B 前端「冻结 API 面」精确一致）
# ---------------------------------------------------------------------------

#: API 前缀（与既有媒体 API 共享同一商品资源根）。
API_PREFIX: Final[str] = "/api/v1/products"
#: 工作区视图端点相对路径（product_key 来自 URL 路径）。
WORKSPACE_PATH: Final[str] = "/{product_key}/inventory-workspace"
#: 单 SKU 库存流水历史端点相对路径（product_key / internal_sku 来自 URL 路径）。
SKU_MOVEMENTS_PATH: Final[str] = "/{product_key}/inventory/skus/{internal_sku}/movements"
#: 省略 ``limit`` 时的确定性有界默认值（必须落在服务合同 1..
#: ``MOVEMENTS_LIMIT_MAX`` 内；与 S5-03A1 ``MOVEMENTS_LIMIT_MAX`` 对齐）。
MOVEMENTS_DEFAULT_LIMIT: Final[int] = 100
#: movements 显式 ``limit`` 的上限（服务合同：``InventoryQueryService
#: get_sku_movements`` 只接受 1..MOVEMENTS_LIMIT_MAX；本层在调用服务前把省略
#: 与越界的值归一/拒绝，绝不把 None 或超界值传给服务）。
MOVEMENTS_LIMIT_MAX: Final[int] = 500
#: 库存/成本写动作端点相对路径。
ACTIONS_PATH: Final[str] = "/{product_key}/inventory/actions"
#: 重分配（创建）端点相对路径。
REALLOCATIONS_PATH: Final[str] = "/{product_key}/inventory/reallocations"

# ---------------------------------------------------------------------------
# 确定性派生域 kind（固定、彼此域隔离；改动须 Codex 审核）
# ---------------------------------------------------------------------------

#: 入库动作的请求 operation_id 派生域。
_DERIVE_RECEIVE_OPERATION: Final[str] = "inventory.receive"
#: 出库动作的请求 operation_id 派生域。
_DERIVE_ISSUE_OPERATION: Final[str] = "inventory.issue"
#: 盘点动作的请求 operation_id 派生域。
_DERIVE_STOCKTAKE_OPERATION: Final[str] = "inventory.stocktake"
#: 成本录入的 cost_record_id 派生域。
_DERIVE_COST_RECORD: Final[str] = "inventory.cost-record"
#: 重分配计划 plan_id 派生域。
_DERIVE_REALLOC_PLAN: Final[str] = "inventory.realloc-plan"
#: 重分配计划 operation_id 派生域（与 plan_id 域隔离，互不碰撞）。
_DERIVE_REALLOC_OPERATION: Final[str] = "inventory.realloc-operation"

#: token 形状（与 Application 身份清洗兼容的不透明 token 超集：
#: 字母数字开头、仅 ``[A-Za-z0-9._-]``、最长 256）。
_OPAQUE_PATTERN: Final[str] = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$"
#: 派生 token 截断位长（48 hex = 192 bit，与既有确定性派生一致）。
_DERIVE_DIGEST_BITS: Final[int] = 48
#: product_key 路径 token 最大长度（URL 路径段内不可能合法的超长 → fail-closed）。
_TOKEN_MAX: Final[int] = 200

# ---------------------------------------------------------------------------
# 稳定 reason / message（改动须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
_REASON_UNKNOWN_ACTION: Final[str] = "unknown_action"
_REASON_MISSING_FIELD: Final[str] = "missing_field"
_REASON_EXTRA_FIELD: Final[str] = "extra_field"
_REASON_INVALID_TYPE: Final[str] = "invalid_type"
_REASON_INVALID_TOKEN: Final[str] = "invalid_token"
_REASON_OUT_OF_RANGE: Final[str] = "out_of_range"
_REASON_INVALID_CURRENCY: Final[str] = "invalid_currency"
_REASON_IDEMPOTENCY_KEY_MISSING: Final[str] = "idempotency_key_missing"
_REASON_PRODUCT_NOT_FOUND: Final[str] = "product_not_found"
_REASON_SKU_NOT_FOUND: Final[str] = "sku_not_found"
_REASON_UNKNOWN_CHANNEL: Final[str] = "unknown_channel"
_REASON_NO_CHANGE: Final[str] = "no_reallocation_change"
_REASON_SERVICE_RESULT_INVALID: Final[str] = "service_result_invalid"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"

_MSG_ACTION_UNKNOWN: Final[str] = "unknown inventory action"
_MSG_MISSING_FIELD: Final[str] = "a required field is missing for the inventory action"
_MSG_EXTRA_FIELD: Final[str] = "the payload carries a field that is not allowed for this action"
_MSG_INVALID_TYPE: Final[str] = "an inventory action field has an invalid type"
_MSG_OUT_OF_RANGE: Final[str] = "an inventory quantity or amount is out of range"
_MSG_INVALID_TOKEN: Final[str] = "an inventory identity field has an invalid format"
_MSG_INVALID_CURRENCY: Final[str] = "currency must be CLP in this version"
_MSG_KEY_REQUIRED: Final[str] = "an idempotency-key header is required for deterministic tokens"
_MSG_PRODUCT_NOT_FOUND: Final[str] = "no product found for the requested product_key"
_MSG_SKU_NOT_FOUND: Final[str] = "no inventory ledger history for the requested internal sku"
_MSG_LIMIT_RANGE: Final[str] = \
    "the limit query parameter must be an integer between 1 and 500"
_MSG_RESULT_INVALID: Final[str] = "an inventory service returned a result that does not match this request"
_MSG_DEPENDENCY_INVALID: Final[str] = "an inventory api requires conforming service dependencies"
_MSG_PAYLOAD_INVALID: Final[str] = "the inventory action request is invalid"
_MSG_UNKNOWN_CHANNEL: Final[str] = "a reallocation target channel has no current allocation row"
_MSG_NO_CHANGE: Final[str] = "the reallocation targets do not change any channel quantity"

#: 越界错误类型词表（Field ge/gt/le/lt 违约）。
_RANGE_ERROR_TYPES: Final[frozenset[str]] = frozenset(
    {"greater_than_equal", "greater_than", "less_than_equal", "less_than"}
)
#: 类型错误判定：pydantic ``<type>_type`` 与严格模式解析失败形态。
_TYPE_ERROR_SUFFIX: Final[str] = "_type"
_TYPE_ERROR_EXTRA: Final[frozenset[str]] = frozenset(
    {"int_parsing", "int_from_float", "int_from_str", "bool_parsing", "str_parsing"}
)


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _invalid_state() -> InvalidStateError:
    """稳定 InvalidStateError（服务返回类型/身份漂移；值不回显）。"""
    return InvalidStateError(
        _MSG_RESULT_INVALID, details={"reason": _REASON_SERVICE_RESULT_INVALID}
    )


def _product_not_found() -> NotFoundError:
    """非法/缺失 product_key 的稳定 404（未知 Product 语义；不回显原值）。"""
    return NotFoundError(
        _MSG_PRODUCT_NOT_FOUND,
        details={"field": "product_key", "reason": _REASON_PRODUCT_NOT_FOUND},
    )


def _require_product_key(value: object) -> str:
    """product_key 路径段安全形状；非法 → 404（与未知 Product 同语义）。

    只接受字母数字开头的 URL 标识（仅 ``[A-Za-z0-9._-]``，长度 ≤ 200），拒绝
    空 / 空白 / 控制字符 / 路径分隔符 / 超长等不可能合法的形状；错误不回显原值。
    """
    if not isinstance(value, str) or not value or len(value) > _TOKEN_MAX:
        raise _product_not_found()
    if re.fullmatch(_OPAQUE_PATTERN, value) is None:
        raise _product_not_found()
    return value


def _sku_not_found() -> NotFoundError:
    """非法/缺失 internal_sku 路径段的稳定 404（未知 SKU 语义；不回显原值）。"""
    return NotFoundError(
        _MSG_SKU_NOT_FOUND,
        details={"field": "internal_sku", "reason": _REASON_SKU_NOT_FOUND},
    )


def _require_internal_sku(value: object) -> str:
    """internal_sku 路径段安全形状；非法 → 稳定 404（与未知 SKU 同语义）。

    URL 路径段内不可能合法的形状（空 / 空白 / 控制字符 / 分隔符 / 超长等）一律
    404；internal_sku 当不透明键使用，不解析。错误不回显原值。
    """
    if not isinstance(value, str) or not value or len(value) > _TOKEN_MAX:
        raise _sku_not_found()
    if re.fullmatch(_OPAQUE_PATTERN, value) is None:
        raise _sku_not_found()
    return value


def _require_limit(value: object) -> int:
    """movements ``limit`` 查询参数归一：省略 → 确定性默认 ``MOVEMENTS_DEFAULT_LIMIT``
    （100）；显式必须落在 1..``MOVEMENTS_LIMIT_MAX``（500）闭区间。

    0 / 负数 / 超过 500 / bool / 非整数在**服务调用前**以稳定 ``out_of_range`` /
    ``invalid_type`` 拒绝（非整数串由 FastAPI 查询解析在请求期 400），**绝不**把
    None 或超界值传给 ``get_sku_movements``（服务只接受 1..500）。不回显原值。
    """
    if value is None:
        return MOVEMENTS_DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid("limit", _REASON_INVALID_TYPE, _MSG_LIMIT_RANGE)
    if value < 1 or value > MOVEMENTS_LIMIT_MAX:
        raise _invalid("limit", _REASON_OUT_OF_RANGE, _MSG_LIMIT_RANGE)
    return value


# ---------------------------------------------------------------------------
# 确定性身份派生（operation_id / cost_record_id / plan_id；域隔离 kind）
# ---------------------------------------------------------------------------


def derive_inventory_token(
    kind: str, *, actor: str, idempotency_key: str | None,
) -> str:
    """从 (kind, actor, Idempotency-Key) **单向确定性**派生内部 token。

    - 相同输入 → 相同输出（同请求重试映射到同一 operation / record / plan）；
    - 不可逆（SHA-256），原始 Idempotency-Key / actor 不回显；
    - ``kind`` 域隔离（各动作 / 成本记录 / 重分配计划与操作互不碰撞）；
    - 输出为 ``<kind>-<48 hex>``，满足不透明 token 形状。

    输入形状非法时抛稳定 ``InvalidArgumentError``（不回显 key / actor 内容）。
    """
    if not isinstance(kind, str) or not kind.strip():
        raise _invalid("kind", _REASON_INVALID_TOKEN, _MSG_INVALID_TOKEN)
    cleaned_kind = kind.strip()
    if len(cleaned_kind) > 48 or re.fullmatch(_OPAQUE_PATTERN, cleaned_kind) is None:
        raise _invalid("kind", _REASON_INVALID_TOKEN, _MSG_INVALID_TOKEN)
    if not isinstance(actor, str) or not actor.strip():
        raise _invalid("actor", _REASON_INVALID_TOKEN, _MSG_INVALID_TOKEN)
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING, _MSG_KEY_REQUIRED)
    raw_key = idempotency_key.strip()
    if re.fullmatch(_OPAQUE_PATTERN, raw_key) is None:
        raise _invalid("idempotency_key", _REASON_INVALID_TOKEN, _MSG_KEY_REQUIRED)
    digest = hashlib.sha256(
        f"{cleaned_kind}\x00{actor.strip()}\x00{raw_key}".encode("utf-8")
    ).hexdigest()
    return f"{cleaned_kind}-{digest[:_DERIVE_DIGEST_BITS]}"


def _utc_now() -> datetime:
    """系统 UTC 时钟（仅作未注入时钟时的回退；测试一律注入固定时钟）。"""
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# 严格 Pydantic discriminated 请求（extra forbid + strict；逐动作独立模型）
# ---------------------------------------------------------------------------

_Opaque = Annotated[str, StringConstraints(pattern=_OPAQUE_PATTERN)]


class _ReallocTargetBody(BaseModel):
    """重分配目标行：渠道账号 + 目标数量（>= 0 严格整数；0 = 释放全部发布）。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    channel_account_key: _Opaque
    quantity: int = Field(ge=0, le=2147483647)


class _InventoryActionBase(BaseModel):
    """公共配置：严格类型 + 拒绝额外字段（所有动作继承）。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class _ReceiveBody(_InventoryActionBase):
    """``receive`` 商品入库：数量严格正整数。"""

    action: Literal["receive"]
    internal_sku: _Opaque
    quantity: int = Field(ge=1, le=2147483647)
    expected_balance_revision: int = Field(ge=0, le=2147483647)
    reason: str = Field(min_length=1, max_length=2000)


class _IssueBody(_InventoryActionBase):
    """``issue`` 商品出库：数量严格正整数（服务端转为负向调整差额）。"""

    action: Literal["issue"]
    internal_sku: _Opaque
    quantity: int = Field(ge=1, le=2147483647)
    expected_balance_revision: int = Field(ge=0, le=2147483647)
    reason: str = Field(min_length=1, max_length=2000)


class _StocktakeBody(_InventoryActionBase):
    """``stocktake`` 库存盘点：实盘数为非负整数（0 = 清点为零）。"""

    action: Literal["stocktake"]
    internal_sku: _Opaque
    actual_quantity: int = Field(ge=0, le=2147483647)
    expected_balance_revision: int = Field(ge=0, le=2147483647)
    reason: str = Field(min_length=1, max_length=2000)


class _RecordCostBody(_InventoryActionBase):
    """``record_cost`` 成本录入：CLP 正整数金额 + 显式 set_as_current 布尔。

    ``receipt_reference`` 为可选单据参考：``None`` / 空白串按无参考处理，其余
    字符串的形状（内部空白/控制字符）由 Application ``PurchaseCostRecord``
    构造层以稳定错误拒绝（本层不做重复的形状猜测）。
    """

    action: Literal["record_cost"]
    internal_sku: _Opaque
    amount: int = Field(ge=1, le=2147483647)
    currency: Literal["CLP"]
    reason: str = Field(min_length=1, max_length=2000)
    set_as_current: bool
    receipt_reference: str | None = Field(default=None, max_length=256)


class _ReallocCreateBody(BaseModel):
    """``reallocations`` ``create``：目标数量非负整数；一次性提交先减后增计划。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["create"]
    internal_sku: _Opaque
    reason: str = Field(min_length=1, max_length=2000)
    targets: list[_ReallocTargetBody] = Field(min_length=1)


_InventoryActionBody = Annotated[
    Union[_ReceiveBody, _IssueBody, _StocktakeBody, _RecordCostBody],
    Field(discriminator="action"),
]

#: 动作请求 TypeAdapter（模块级构造；discriminated union 一次编译）。
_ACTION_ADAPTER: TypeAdapter[Any] = TypeAdapter(_InventoryActionBody)
#: 重分配创建请求 TypeAdapter。
_REALLOC_ADAPTER: TypeAdapter[Any] = TypeAdapter(_ReallocCreateBody)


def _parse_action_body(raw: dict[str, Any]) -> BaseModel:
    """用 discriminated union 严格解析动作请求；失败映射稳定 InvalidArgumentError。

    请求形状违约（未知动作 / 额外字段 / 缺失 / 类型 / 越界 / token / currency）
    都转换为 details 只含 ``field`` + ``reason`` 的静态错误，pydantic 原文（含
    动态输入）**永不**进入公开输出。
    """
    try:
        parsed = _ACTION_ADAPTER.validate_python(raw)
    except ValidationError as exc:
        raise _validation_error_to_invalid(exc) from None
    if not isinstance(parsed, (_ReceiveBody, _IssueBody, _StocktakeBody, _RecordCostBody)):
        # 防御：TypeAdapter 返回未知类型（正常不可达）。
        raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)
    return parsed


def _parse_reallocation_body(raw: dict[str, Any]) -> _ReallocCreateBody:
    """严格解析重分配创建请求（reallocationBody 合同；不回显输入值）。"""
    try:
        parsed = _REALLOC_ADAPTER.validate_python(raw)
    except ValidationError as exc:
        raise _validation_error_to_invalid(exc) from None
    if not isinstance(parsed, _ReallocCreateBody):
        raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)
    return parsed


def _validation_error_to_invalid(exc: ValidationError) -> InvalidArgumentError:
    """把 pydantic ``ValidationError`` 映射为稳定错误（不回显任何输入值）。

    映射按稳定词表（见模块常量）；未知 pydantic 内部类型落到
    ``request_invalid``（防御分支）。只取首条错误（确定性输出）。
    """
    errors = exc.errors(include_url=False)
    if not errors:
        return _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    first = errors[0]
    etype = str(first.get("type") or "")
    loc = [part for part in (first.get("loc") or ()) if isinstance(part, str)]
    field = loc[-1] if loc else "payload"
    # 动作判别失败：``union_tag_invalid``（顶层未知动作/判别歧义）恒判为
    # unknown_action；``literal_error`` 只在 ``action`` / ``currency`` 字段上
    # 分别判为 unknown_action / invalid_currency（不回显非法字面量）。
    if etype == "union_tag_invalid":
        return _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)
    if etype == "literal_error":
        if field == "action":
            return _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)
        if field == "currency":
            return _invalid(field, _REASON_INVALID_CURRENCY, _MSG_INVALID_CURRENCY)
        return _invalid(field, _REASON_INVALID_TYPE, _MSG_INVALID_TYPE)
    if etype == "missing":
        return _invalid(field, _REASON_MISSING_FIELD, _MSG_MISSING_FIELD)
    if etype == "extra_forbidden":
        return _invalid(field, _REASON_EXTRA_FIELD, _MSG_EXTRA_FIELD)
    if etype == "string_pattern_mismatch":
        return _invalid(field, _REASON_INVALID_TOKEN, _MSG_INVALID_TOKEN)
    if field == "currency":
        # 只接受 ``CLP``（含非字符串等其它类型违约）。
        return _invalid(field, _REASON_INVALID_CURRENCY, _MSG_INVALID_CURRENCY)
    if etype in _RANGE_ERROR_TYPES:
        return _invalid(field, _REASON_OUT_OF_RANGE, _MSG_OUT_OF_RANGE)
    if etype.endswith(_TYPE_ERROR_SUFFIX) or etype in _TYPE_ERROR_EXTRA:
        return _invalid(field, _REASON_INVALID_TYPE, _MSG_INVALID_TYPE)
    return _invalid(field or "payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)


# ---------------------------------------------------------------------------
# 服务消费面（最小 runtime Protocol；真实对象 = 冻结 Application 服务）
# ---------------------------------------------------------------------------


@runtime_checkable
class InventoryQueryProtocol(Protocol):
    """库存/成本只读查询服务最小消费面（真实对象 ``InventoryQueryService``）。"""

    def get_product_inventory(
        self, product_key: object, context: object,
    ) -> tuple[SkuInventoryView, ...]:
        """返回该 Product 逐 SKU 库存/成本视图（Registry 分配顺序）。"""
        ...

    def get_sku_movements(
        self,
        product_key: object,
        internal_sku: object,
        context: object,
        limit: int,
    ) -> tuple[InventoryMovement, ...]:
        """返回单 SKU 库存流水历史（窄面；由并行 S5-03A1 在
        ``InventoryQueryService`` 追加实现）。

        - 归属/存在性由服务权威判定（未知 SKU → NotFound；跨 Product →
          InvalidArgument，不回显键值）；
        - 服务合同：``limit`` **必填**且只接受 1..MOVEMENTS_LIMIT_MAX（500）
          ——本 Router 在调用前把省略的请求归一为确定性默认 100、显式越界值
          稳定拒绝，**绝不传 None / 0 / 超界值**；
        - 顺序 = Repository 提交次序**升序**（最早在前）；``limit`` 为正整数时
          只返回最近 ``limit`` 条（仍按升序）；无流水 = 空 tuple；
        - 每条恒为 ``InventoryMovement``（含发生时间 / 原因 / actor，不含任何
          路径 / 正文）；本 Router 只做类型核验与安全投影。
        """
        ...


@runtime_checkable
class InventoryCommandProtocol(Protocol):
    """库存/成本写服务最小消费面（真实对象 ``InventoryCommandService``）。

    每个方法**恰一次**调用对应 Repository 原子提交并返回确定性结果；能力、
    维护门禁、身份边界、SKU 归属与幂等由服务权威判定。
    """

    def receive(
        self, context: object, product_key: object, request: object,
    ) -> object:
        """商品入库（整批正 RECEIPT）。"""
        ...

    def issue(
        self, context: object, product_key: object, request: object,
    ) -> object:
        """商品出库（整批负 MANUAL_ADJUSTMENT）。"""
        ...

    def stocktake(
        self, context: object, product_key: object, request: object,
    ) -> object:
        """库存盘点（StocktakeRequest 专用路径）。"""
        ...

    def record_cost(
        self, context: object, product_key: object, record: object,
    ) -> object:
        """采购成本录入（追加式 PurchaseCostRecord）。"""
        ...


@runtime_checkable
class AllocationQueryProtocol(Protocol):
    """可用量/占用只读查询服务最小消费面（真实对象 ``AllocationQueryService``）。"""

    def get_product_availability(
        self, product_key: object, context: object,
    ) -> tuple[SkuAllocationView, ...]:
        """返回该 Product 逐 SKU 可用量/占用视图（Registry 分配顺序）。"""
        ...

    def get_sku_availability(
        self, product_key: object, internal_sku: object, context: object,
    ) -> object:
        """返回单 SKU 详情视图（快照 + 占用行 + 对账历史）。"""
        ...


@runtime_checkable
class AllocationCommandProtocol(Protocol):
    """重分配写服务最小消费面（真实对象 ``AllocationCommandService``）。

    创建重分配计划要求 ``product.write`` 能力并通过维护只读门禁（operation
    token ``inventory.write``）；容量不足返回结构化 ``ReallocationBlockedResult``
    （非异常）。
    """

    def create_reallocation(
        self, context: object, product_key: object, request: object,
    ) -> ReallocationPlan | ReallocationBlockedResult:
        """创建一次 SKU 重分配计划（DRAFT）或返回容量不足 BLOCKED 结果。"""
        ...


@runtime_checkable
class InventoryClockProtocol(Protocol):
    """写动作时钟提供者（返回 tz-aware datetime；真实组合注入系统时钟）。"""

    def now(self) -> datetime:
        """返回当前 UTC 时间（tz-aware）。"""
        ...


@runtime_checkable
class ProductWorkspaceQueryProtocol(Protocol):
    """商品工作区只读查询服务最小消费面（真实对象
    ``MediaWorkspaceQueryService``；S4-02H1 冻结）。

    只声明 ``query(product_key, context)`` 一个只读方法；要求 READ 能力并按
    ``product_key`` 返回该 Product 最新 Revision 的媒体工作区视图（商品级身份
    + style→variant 结构，variant 携带可空 ``internal_sku`` 与有序 detail_media）。
    """

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        """返回该 Product 最新 Revision 的商品媒体工作区安全公开视图。"""
        ...


class _SystemClock:
    """未显式注入时钟时的回退实现（只读系统 UTC 时钟；无其它副作用）。"""

    def now(self) -> datetime:
        return _utc_now()


# ---------------------------------------------------------------------------
# 服务结果类型核验 / 安全公开投影
# ---------------------------------------------------------------------------


def _project_datetime(value: datetime) -> str:
    """ISO-8601 字符串（tz-aware；服务侧已归一化，此处只做防御性类型确认）。"""
    if not isinstance(value, datetime):
        raise _invalid_state()
    return value.isoformat()


def _project_cost_history(records: Any) -> list[dict[str, Any]]:
    """成本历史公开投影（顺序透传；含 set_as_current / reason / created_by /
    receipt_reference；不携带内部 cost_record_id / internal_sku）。"""
    items = []
    for record in records:
        if not isinstance(record, PurchaseCostRecord):
            raise _invalid_state()
        items.append(
            {
                "amount": record.amount,
                "currency": record.currency.value,
                "set_as_current": record.set_as_current,
                "receipt_reference": record.receipt_reference,
                "reason": record.reason,
                "created_by": record.recorded_by,
                "created_at": _project_datetime(record.created_at),
            }
        )
    return items


def _project_cost_current(record: Any) -> dict[str, Any] | None:
    """当前成本参考公开投影（None = 缺成本，绝不回退 0）。"""
    if record is None:
        return None
    if not isinstance(record, PurchaseCostRecord):
        raise _invalid_state()
    return {
        "amount": record.amount,
        "currency": record.currency.value,
        "receipt_reference": record.receipt_reference,
        "created_at": _project_datetime(record.created_at),
    }


def _project_balance_row(balance: Any) -> dict[str, Any] | None:
    """余额缓存公开投影；None = 账本未开户（0 库存语义）。"""
    if balance is None:
        return None
    if not hasattr(balance, "on_hand") or not hasattr(balance, "revision") \
            or not hasattr(balance, "updated_at"):
        raise _invalid_state()
    return {
        "on_hand": int(balance.on_hand),
        "revision": int(balance.revision),
        "updated_at": _project_datetime(balance.updated_at),
    }


def _project_availability(snapshot: Any) -> dict[str, Any]:
    """可用量快照公开投影（六值稳定透传；快照缺失属服务违约 → fail-closed）。"""
    for field in (
        "on_hand", "confirmed_allocated", "unknown_exposure",
        "remaining_publishable", "shortage", "blocked",
    ):
        if not hasattr(snapshot, field):
            raise _invalid_state()
    return {
        "on_hand": int(snapshot.on_hand),
        "confirmed_allocated": int(snapshot.confirmed_allocated),
        "unknown_exposure": int(snapshot.unknown_exposure),
        "remaining_publishable": int(snapshot.remaining_publishable),
        "shortage": int(snapshot.shortage),
        "blocked": bool(snapshot.blocked),
    }


def _project_accounts(accounts: Any) -> list[dict[str, Any]]:
    """占用行公开投影（每账号 confirmed / unknown 非负整数）。"""
    rows = []
    for row in accounts:
        if (
            not hasattr(row, "channel_account_key")
            or not hasattr(row, "confirmed_quantity")
            or not hasattr(row, "unknown_exposure_quantity")
        ):
            raise _invalid_state()
        rows.append(
            {
                "channel_account_key": row.channel_account_key,
                "confirmed_quantity": int(row.confirmed_quantity),
                "unknown_exposure_quantity": int(row.unknown_exposure_quantity),
            }
        )
    return rows


def _workspace_capabilities(ctx: ExecutionContext) -> dict[str, bool]:
    """按可信请求上下文能力的写控件面（权威授权仍在服务；只读角色全 false）。"""
    product_write = ctx.has_capability(Capability.PRODUCT_WRITE)
    return {
        "receive": product_write,
        "issue": product_write,
        "stocktake": product_write,
        "record_cost": ctx.has_capability(Capability.PRICING_WRITE),
        "reallocate": product_write,
    }


def _project_plan(plan: ReallocationPlan) -> dict[str, Any]:
    """重分配计划公开投影（status = 稳定计划 token；不含 operation_id）。"""
    return {
        "plan_id": plan.plan_id,
        "internal_sku": plan.internal_sku,
        "status": plan.status.value,
        "step_index": int(plan.step_index),
        "steps": [
            {
                "channel_account_key": step.channel_account_key,
                "quantity_delta": int(step.quantity_delta),
            }
            for step in plan.steps
        ],
    }


def _project_blocked(blocked: ReallocationBlockedResult) -> dict[str, Any]:
    """容量不足 BLOCKED 结构化结果投影（status = ``blocked`` 兼容 token，非异常）。

    携带当前快照六值、本次请求净增量、放行后总占用与需要的额外容量，以及三种
    确定性修复语义 token；数值为确定性推导（当前占用 + 请求），不是输入回显。
    """
    return {
        "status": "blocked",
        "plan_id": blocked.plan_id,
        "internal_sku": blocked.internal_sku,
        "on_hand": int(blocked.snapshot.on_hand),
        "confirmed_allocated": int(blocked.snapshot.confirmed_allocated),
        "unknown_exposure": int(blocked.snapshot.unknown_exposure),
        "remaining_publishable": int(blocked.snapshot.remaining_publishable),
        "shortage": int(blocked.snapshot.shortage),
        "requested_net_delta": int(blocked.requested_net_delta),
        "projected_total": int(blocked.projected_total),
        "required_additional": int(blocked.required_additional),
        "repair_options": [option.value for option in blocked.repair_options],
    }


def _project_adjustment_result(result: Any) -> dict[str, Any]:
    """批量库存调整/盘点结果公开投影：每行 SKU 的流水类型 / 差额 / 结果余额 /
    余额 revision 与时间。结果类型/结构漂移 → 稳定 invalid_state，值不回显。"""
    movements = getattr(result, "movements", None)
    balances = getattr(result, "balances", None)
    operation_id = getattr(result, "operation_id", None)
    if operation_id is None or movements is None or balances is None:
        raise _invalid_state()
    rows = []
    for movement, balance in zip(tuple(movements), tuple(balances)):
        if not hasattr(movement, "internal_sku") or not hasattr(movement, "movement_type") \
                or not hasattr(movement, "quantity_delta") \
                or not hasattr(movement, "resulting_balance"):
            raise _invalid_state()
        if not hasattr(balance, "internal_sku") or not hasattr(balance, "on_hand") \
                or not hasattr(balance, "revision") or not hasattr(balance, "updated_at"):
            raise _invalid_state()
        if movement.internal_sku != balance.internal_sku:
            raise _invalid_state()
        rows.append(
            {
                "internal_sku": movement.internal_sku,
                "movement_type": movement.movement_type.value,
                "quantity_delta": int(movement.quantity_delta),
                "resulting_balance": int(movement.resulting_balance),
                "revision": int(balance.revision),
                "updated_at": _project_datetime(balance.updated_at),
            }
        )
    return {"operation_id": operation_id, "skus": rows}


def _json_data(data: Any) -> Response:
    """统一成功响应（恒 ``{data: ...}``；ensure_ascii=False 保留中文）。"""
    return Response(
        content=json.dumps({"data": data}, ensure_ascii=False),
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# 动作 → Application 请求 DTO（薄映射；构造即校验仍在服务调用前完成）
# ---------------------------------------------------------------------------


def _adjustment_request(
    *,
    ctx: ExecutionContext,
    operation_id: str,
    reason: str,
    internal_sku: str,
    movement_type: MovementType,
    quantity_delta: int,
    expected_balance_revision: int,
    clock: InventoryClockProtocol,
) -> InventoryAdjustmentRequest:
    """构造单行批量库存调整请求（receive/issue 共用）。

    actor / 幂等键只取自可信 ``ExecutionContext``；occurred_at 取自注入时钟；
    本版不带参考单据（前端无单据参考字段）。
    """
    return InventoryAdjustmentRequest(
        operation_id=operation_id,
        actor_id=ctx.actor,
        reason=reason,
        idempotency_key=ctx.idempotency_key,
        occurred_at=clock.now(),
        lines=(
            InventoryAdjustmentLine(
                internal_sku=internal_sku,
                movement_type=movement_type,
                quantity_delta=quantity_delta,
                expected_balance_revision=expected_balance_revision,
            ),
        ),
    )


def _stocktake_request(
    *,
    ctx: ExecutionContext,
    operation_id: str,
    reason: str,
    internal_sku: str,
    actual_quantity: int,
    expected_balance_revision: int,
    clock: InventoryClockProtocol,
) -> StocktakeRequest:
    """构造盘点请求（实盘数为准，确定性差额由 Repository 推导）。"""
    return StocktakeRequest(
        operation_id=operation_id,
        actor_id=ctx.actor,
        reason=reason,
        idempotency_key=ctx.idempotency_key,
        occurred_at=clock.now(),
        lines=(StocktakeLine(
            internal_sku=internal_sku,
            counted_on_hand=actual_quantity,
            expected_balance_revision=expected_balance_revision,
        ),),
    )


def _cost_record(
    *,
    ctx: ExecutionContext,
    cost_record_id: str,
    reason: str,
    internal_sku: str,
    amount: int,
    set_as_current: bool,
    receipt_reference: str | None,
    clock: InventoryClockProtocol,
) -> PurchaseCostRecord:
    """构造追加式采购成本记录（CLP 正整数；created_at/effective_at = 时钟）。"""
    now = clock.now()
    return PurchaseCostRecord(
        cost_record_id=cost_record_id,
        internal_sku=internal_sku,
        amount=amount,
        currency="CLP",
        effective_at=now,
        recorded_by=ctx.actor,
        reason=reason,
        created_at=now,
        receipt_reference=receipt_reference,
        set_as_current=set_as_current,
    )


# ---------------------------------------------------------------------------
# Router 工厂
# ---------------------------------------------------------------------------


def create_inventory_router(
    *,
    inventory_query: object,
    inventory_commands: object,
    allocation_query: object,
    allocation_commands: object,
    product_workspace_query: object,
    clock: object | None = None,
) -> APIRouter:
    """构造 S5 库存与成本 JSON API router（显式注入；构造期 fail-closed 校验）。

    参数（全部 runtime_checkable fail-closed，类型不合抛稳定
    ``InvalidArgumentError``）：

    - ``inventory_query``：库存/成本只读查询（真实 ``InventoryQueryService``，
      须含 S5-03A1 追加的 ``get_sku_movements`` 窄面）。
    - ``inventory_commands``：库存/成本写（真实 ``InventoryCommandService``）。
    - ``allocation_query``：可用量/占用只读查询（真实 ``AllocationQueryService``）。
    - ``allocation_commands``：重分配写（真实 ``AllocationCommandService``）。
    - ``product_workspace_query``：商品工作区只读查询（真实
      ``MediaWorkspaceQueryService``；S4-02H1）。
    - ``clock``：可选 tz-aware 时钟提供者（缺省回退系统 UTC 时钟；测试注入固定
      时钟保证确定性）。

    工厂不读取环境变量 / 数据根 / 文件；不注册到 ``create_app``（组合装配由
    调用方显式 ``include_router``，须在 S5-03A1 合并后接线）；身份 / CSRF /
    Host / Idempotency-Key / 只读维护门禁由既有全局安全链与服务权威执行。注册
    四个端点：工作区只读查询、单 SKU 流水历史只读查询、库存/成本动作、重分配
    创建。
    """
    if not isinstance(inventory_query, InventoryQueryProtocol):
        raise _invalid("inventory_query", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(inventory_commands, InventoryCommandProtocol):
        raise _invalid("inventory_commands", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(allocation_query, AllocationQueryProtocol):
        raise _invalid("allocation_query", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(allocation_commands, AllocationCommandProtocol):
        raise _invalid("allocation_commands", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(product_workspace_query, ProductWorkspaceQueryProtocol):
        raise _invalid("product_workspace_query", _REASON_DEPENDENCY_INVALID,
                       _MSG_DEPENDENCY_INVALID)
    if clock is None:
        clock_provider: InventoryClockProtocol = _SystemClock()
    else:
        if not isinstance(clock, InventoryClockProtocol):
            raise _invalid("clock", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
        clock_provider = clock

    query_service: InventoryQueryProtocol = inventory_query
    command_service: InventoryCommandProtocol = inventory_commands
    availability_query: AllocationQueryProtocol = allocation_query
    allocation_command_service: AllocationCommandProtocol = allocation_commands
    workspace_query: ProductWorkspaceQueryProtocol = product_workspace_query

    router = APIRouter(prefix=API_PREFIX)

    # ------------------------------------------------------- 工作区（只读）

    @router.get(WORKSPACE_PATH, name="inventory:workspace")
    def inventory_workspace(
        product_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_workspace(
            query_service, availability_query, workspace_query,
            product_key=product_key, ctx=ctx,
        )

    # ------------------------------------------------------- 单 SKU 流水（只读）

    @router.get(SKU_MOVEMENTS_PATH, name="inventory:sku_movements")
    def inventory_sku_movements(
        product_key: str,
        internal_sku: str,
        limit: int | None = Query(default=None),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_sku_movements(
            query_service,
            product_key=product_key, internal_sku=internal_sku,
            limit=limit, ctx=ctx,
        )

    # ------------------------------------------------------- 库存/成本动作

    @router.post(ACTIONS_PATH, name="inventory:actions")
    def inventory_actions(
        product_key: str,
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_action(
            command_service,
            product_key=product_key, payload=payload, ctx=ctx,
            clock=clock_provider,
        )

    # ------------------------------------------------------- 重分配创建

    @router.post(REALLOCATIONS_PATH, name="inventory:reallocations")
    def inventory_reallocations(
        product_key: str,
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_reallocation_create(
            availability_query, allocation_command_service,
            product_key=product_key, payload=payload, ctx=ctx,
            clock=clock_provider,
        )

    return router


def _execute_workspace(
    query_service: InventoryQueryProtocol,
    availability_query: AllocationQueryProtocol,
    workspace_query: ProductWorkspaceQueryProtocol,
    *,
    product_key: str,
    ctx: ExecutionContext,
) -> Response:
    """工作区只读视图：媒体商品事实 + 库存/成本 + 可用量/占用（严格 SKU 对齐）。

    固定顺序：

    1. product_key 路径 token 形状校验（非法 → 稳定 404）。
    2. ``MediaWorkspaceQueryService.query``（要求 READ；Viewer 可读）：该 Product
       最新 Revision 的商品级事实与 style→variant 媒体结构。
    3. ``InventoryQueryService.get_product_inventory`` 与
       ``AllocationQueryService.get_product_availability``（均要求 READ）。
    4. 三个来源必须**同序/同集对齐**：库存与占用两个视图序列**同序等长**（都按
       Registry 分配顺序）；媒体工作区的 variant SKU 集与 Registry SKU 集必须
       **严格相等**（媒体视图 product_key 也必须与请求一致）；任一漂移
       fail-closed（稳定 ``invalid_state``，reason ``service_result_invalid``），
       不投影跨 Product / 跨 Revision / 错位数据。
    5. 逐 SKU（Registry 顺序）投影 balance / cost_current / cost_history /
       availability / allocations，并按 ``internal_sku`` 对齐 style/variant 投影
       ``variant_label``（es-CL 款式名 + 维度值确定性组合；无内容 → null）与
       ``thumbnail_sha256``（variant 有序 detail_media 首个可读 sha256；无媒体 →
       null）；``cover_sha256`` = 首个**活动** SKU 的缩略图（无 → null）。
    6. SKU 级 ``blocked`` 快捷修复清单由可用量快照的 ``blocked`` 事实确定性推导
       （逐计划归因属组合阶段数据，本版不伪造）；``capabilities`` 由可信请求
       上下文能力派生（只读角色全 false）。

    服务抛出的稳定错误（NotFound / PermissionDenied 等）原样交由统一错误处理器。
    """
    key = _require_product_key(product_key)
    media_view = workspace_query.query(key, ctx)
    if not isinstance(media_view, MediaWorkspaceView):
        raise _invalid_state()
    if media_view.product_key != key:
        raise _invalid_state()
    media_map, media_skus = _media_map_by_sku(media_view)

    inventory_views = query_service.get_product_inventory(key, ctx)
    allocation_views = availability_query.get_product_availability(key, ctx)
    inventory_rows = tuple(inventory_views)
    allocation_rows = tuple(allocation_views)
    if len(inventory_rows) != len(allocation_rows):
        raise _invalid_state()
    registry_skus = {view.internal_sku for view in inventory_rows}
    if registry_skus != media_skus:
        # 媒体工作区（最新 Revision）与 SKU Registry 漂移：不投影跨 Revision 数据。
        raise _invalid_state()

    skus: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    cover_sha256: str | None = None
    for inventory_view, allocation_view in zip(inventory_rows, allocation_rows):
        if not isinstance(inventory_view, SkuInventoryView) \
                or not isinstance(allocation_view, SkuAllocationView):
            raise _invalid_state()
        if inventory_view.internal_sku != allocation_view.internal_sku:
            raise _invalid_state()
        sku = inventory_view.internal_sku
        snapshot = allocation_view.snapshot
        style_variant = media_map.get(sku)
        variant_label: str | None = None
        thumbnail_sha256: str | None = None
        if style_variant is not None:
            style, variant = style_variant
            variant_label = _variant_label(style, variant)
            thumbnail_sha256 = _first_thumbnail(variant)
        skus.append(
            {
                "internal_sku": sku,
                "status": style_variant[1].status,
                "variant_label": variant_label,
                "thumbnail_sha256": thumbnail_sha256,
                "balance": _project_balance_row(inventory_view.balance),
                "cost_current": _project_cost_current(inventory_view.cost_current),
                "cost_history": _project_cost_history(inventory_view.cost_history),
                "availability": _project_availability(snapshot),
                "allocations": _project_accounts(tuple(allocation_view.accounts)),
            }
        )
        if cover_sha256 is None and style_variant is not None:
            _style, variant = style_variant
            if variant.status == "active":
                cover_sha256 = _first_thumbnail(variant)
        if bool(snapshot.blocked):
            blocked.append(
                {
                    "internal_sku": sku,
                    "account_label": None,
                    "plan_id": None,
                    "on_hand": int(snapshot.on_hand),
                    "confirmed_allocated": int(snapshot.confirmed_allocated),
                    "unknown_exposure": int(snapshot.unknown_exposure),
                    "remaining_publishable": int(snapshot.remaining_publishable),
                    "required": int(snapshot.shortage),
                    "shortage": int(snapshot.shortage),
                }
            )
    return _json_data(
        {
            "product_key": media_view.product_key,
            "product_name": media_view.product_name,
            "product_status": media_view.product_status,
            "product_type_key": media_view.product_type_key,
            "revision_id": media_view.revision_id,
            "revision_number": int(media_view.revision_number),
            "style_count": int(media_view.style_count),
            "variant_count": int(media_view.variant_count),
            "active_variant_count": int(media_view.active_variant_count),
            "cover_sha256": cover_sha256,
            "capabilities": _workspace_capabilities(ctx),
            "skus": skus,
            "blocked": blocked,
        }
    )


def _execute_sku_movements(
    query_service: InventoryQueryProtocol,
    *,
    product_key: str,
    internal_sku: str,
    limit: int | None,
    ctx: ExecutionContext,
) -> Response:
    """单 SKU 库存流水历史（只读；只经 ``get_sku_movements`` 窄面）。

    顺序：

    1. product_key / internal_sku 路径 token 形状校验（非法 → 稳定 404）。
    2. ``limit`` 查询参数归一：省略 → 确定性默认 100；显式必须在 1..500 闭区间
       （0 / 负数 / >500 / 非整数在服务调用前稳定拒绝，零调用）。
    3. ``InventoryQueryService.get_sku_movements(product_key, internal_sku,
       context, limit)`` 恰一次调用（要求 READ；未知 SKU → NotFound、跨 Product
       → InvalidArgument 由服务权威判定并原样透传）；传给服务的 ``limit`` 恒为
       有界正整数（绝不 None / 超界）。
    4. 返回逐项核验（恒为 ``InventoryMovement`` 且属于请求 SKU，fail-closed），
       顺序透传（Repository 升序；limit 时只含最近 N 条仍升序）。
    5. 安全投影：movement_type / quantity_delta / resulting_balance / reason /
       actor_id / occurred_at（+ internal_sku）；**不回显** idempotency_key /
       operation_id / movement_id / reference 内部字段或路径；空历史 = ``[]``。
    """
    key = _require_product_key(product_key)
    sku = _require_internal_sku(internal_sku)
    cleaned_limit = _require_limit(limit)
    rows = query_service.get_sku_movements(key, sku, ctx, cleaned_limit)
    items = tuple(rows)
    projected = []
    for movement in items:
        if not isinstance(movement, InventoryMovement):
            raise _invalid_state()
        if movement.internal_sku != sku:
            raise _invalid_state()
        projected.append(
            {
                "internal_sku": movement.internal_sku,
                "movement_type": movement.movement_type.value,
                "quantity_delta": int(movement.quantity_delta),
                "resulting_balance": int(movement.resulting_balance),
                "reason": movement.reason,
                "actor_id": movement.actor_id,
                "occurred_at": _project_datetime(movement.occurred_at),
            }
        )
    return _json_data(projected)


def _media_map_by_sku(
    view: MediaWorkspaceView,
) -> tuple[dict[str, tuple[MediaWorkspaceStyleView, MediaWorkspaceVariantView]], set[str]]:
    """把媒体工作区 style→variant 结构按 ``internal_sku`` 对齐为映射 + SKU 集。

    只收录携带 ``internal_sku`` 的 variant（未分配 SKU 的 variant 不参与对齐）；
    同一 SKU 在媒体视图出现多次 → fail-closed（registry 每 Product 的 SKU 唯一）。
    """
    mapping: dict[str, tuple[MediaWorkspaceStyleView, MediaWorkspaceVariantView]] = {}
    media_skus: set[str] = set()
    for style in view.styles:
        if not isinstance(style, MediaWorkspaceStyleView):
            raise _invalid_state()
        for variant in style.variants:
            if not isinstance(variant, MediaWorkspaceVariantView):
                raise _invalid_state()
            if variant.internal_sku is None:
                continue
            if variant.internal_sku in mapping:
                raise _invalid_state()
            mapping[variant.internal_sku] = (style, variant)
            media_skus.add(variant.internal_sku)
    return mapping, media_skus


def _variant_label(
    style: MediaWorkspaceStyleView, variant: MediaWorkspaceVariantView,
) -> str | None:
    """es-CL variant 展示标签（确定性组合，不伪造）。

    组合规则：样式可编辑名称（非空时）+ 各维度值（dimensions 已是冻结的
    color→size 顺序）；逐段去连续重复并去首尾空白；无任何内容 → None
    （前端回退展示 internal_sku）。
    """
    parts: list[str] = []
    name = style.name.strip() if isinstance(style.name, str) else ""
    if name:
        parts.append(name)
    for _key, value in variant.dimensions:
        text = str(value).strip() if value is not None else ""
        if text and (not parts or parts[-1] != text):
            parts.append(text)
    if not parts:
        return None
    return " · ".join(parts)


def _first_thumbnail(variant: MediaWorkspaceVariantView) -> str | None:
    """variant 有序 detail_media 的首个可读 sha256（64 位小写十六进制）；无 → None。

    不检查 Blob 存在性（本层无 Repository）；内容寻址 sha256 由
    ``MediaWorkspaceMediaView`` 构造层校验为 64 位小写十六进制，此处只做防御。
    """
    for media in variant.detail_media:
        if not isinstance(media, MediaWorkspaceMediaView):
            raise _invalid_state()
        sha = media.sha256
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha) is not None:
            return sha
    return None


def _execute_action(
    command_service: InventoryCommandProtocol,
    *,
    product_key: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
    clock: InventoryClockProtocol,
) -> Response:
    """执行一次库存/成本动作：严格解析 → 确定性派生 → 请求 DTO → 恰一次服务调用。

    顺序（任何一步失败都在服务调用前停止）：

    1. product_key 路径 token 形状校验（非法 → NotFoundError）。
    2. 动作请求 discriminated union 严格解析（未知动作 / 额外字段 / 缺失 /
       类型 / 越界 / token / currency → 稳定 InvalidArgumentError，零调用）。
    3. 请求级身份：``operation_id``（receive/issue/stocktake）或
       ``cost_record_id``（record_cost）由固定 kind + (actor, Idempotency-Key)
       确定性派生；actor / 幂等键只取自可信 ExecutionContext；时间取自注入时钟。
    4. 构造 Application 请求 DTO（构造即校验；内容级清洗违约同样零调用）。
    5. **恰一次**调用对应命令方法；返回类型非预期（receive/issue →
       ``InventoryAdjustmentResult``；stocktake → ``StocktakeResult``；
       record_cost → ``PurchaseCostRecord``）时 fail-closed 抛稳定
       ``invalid_state``（reason ``service_result_invalid``），不投影错误数据。
    6. 通过核验后只输出安全公开投影 ``{data: ...}``。服务抛出的稳定错误原样
       透传（不包装、不捕获 repr）。
    """
    key = _require_product_key(product_key)
    body = _parse_action_body(payload)
    if isinstance(body, _ReceiveBody):
        operation_id = derive_inventory_token(
            _DERIVE_RECEIVE_OPERATION, actor=ctx.actor,
            idempotency_key=ctx.idempotency_key)
        request = _adjustment_request(
            ctx=ctx, operation_id=operation_id,
            reason=body.reason, internal_sku=body.internal_sku,
            movement_type=MovementType.RECEIPT, quantity_delta=body.quantity,
            expected_balance_revision=body.expected_balance_revision,
            clock=clock,
        )
        result = command_service.receive(ctx, key, request)
        return _json_data(_project_adjustment_result(result))
    if isinstance(body, _IssueBody):
        operation_id = derive_inventory_token(
            _DERIVE_ISSUE_OPERATION, actor=ctx.actor,
            idempotency_key=ctx.idempotency_key)
        request = _adjustment_request(
            ctx=ctx, operation_id=operation_id,
            reason=body.reason, internal_sku=body.internal_sku,
            movement_type=MovementType.MANUAL_ADJUSTMENT,
            quantity_delta=-body.quantity,
            expected_balance_revision=body.expected_balance_revision,
            clock=clock,
        )
        result = command_service.issue(ctx, key, request)
        return _json_data(_project_adjustment_result(result))
    if isinstance(body, _StocktakeBody):
        operation_id = derive_inventory_token(
            _DERIVE_STOCKTAKE_OPERATION, actor=ctx.actor,
            idempotency_key=ctx.idempotency_key)
        request = _stocktake_request(
            ctx=ctx, operation_id=operation_id,
            reason=body.reason, internal_sku=body.internal_sku,
            actual_quantity=body.actual_quantity,
            expected_balance_revision=body.expected_balance_revision,
            clock=clock,
        )
        result = command_service.stocktake(ctx, key, request)
        return _json_data(_project_adjustment_result(result))
    if isinstance(body, _RecordCostBody):
        cost_record_id = derive_inventory_token(
            _DERIVE_COST_RECORD, actor=ctx.actor,
            idempotency_key=ctx.idempotency_key)
        record = _cost_record(
            ctx=ctx, cost_record_id=cost_record_id,
            reason=body.reason, internal_sku=body.internal_sku,
            amount=body.amount, set_as_current=body.set_as_current,
            receipt_reference=body.receipt_reference, clock=clock,
        )
        result = command_service.record_cost(ctx, key, record)
        if not isinstance(result, PurchaseCostRecord):
            raise _invalid_state()
        return _json_data(
            {
                "internal_sku": result.internal_sku,
                "amount": result.amount,
                "currency": result.currency.value,
                "set_as_current": result.set_as_current,
                "receipt_reference": result.receipt_reference,
                "created_at": _project_datetime(result.created_at),
            }
        )
    # 防御：模型穷尽后不可达。
    raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)


def _execute_reallocation_create(
    availability_query: AllocationQueryProtocol,
    allocation_command_service: AllocationCommandProtocol,
    *,
    product_key: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
    clock: InventoryClockProtocol,
) -> Response:
    """创建一次重分配计划（动作 ``create``；目标 = 绝对发布数量，服务端转增量）。

    顺序（任何一步失败都在服务调用前停止；创建前服务会以当前占用与总库存重新
    校验安全占用边界）：

    1. product_key 路径 token 形状校验（非法 → NotFoundError）。
    2. 请求严格解析（action=create；internal_sku / reason / targets 逐行严格
       非负整数；多余字段拒绝）。
    3. 读当前占用（``AllocationQueryService.get_sku_availability``，要求 READ）
       并把每行**目标数量**转成**目标占用增量**（delta = target − 当前
       confirmed；目标账号必须是该 SKU 现有占用行，否则稳定 ``unknown_channel``
       拒绝；无任何变化 → 稳定 ``no_reallocation_change`` 拒绝）。
    4. 确定性派生 plan_id + operation_id（同一 (kind, actor, key) 重试 → 同一
       计划）；构造 ``CreateReallocationRequest``（构造即校验；步骤按合同归一为
       先减后增，不重复在此实现）。
    5. **恰一次** ``create_reallocation``：返回 ``ReallocationPlan``（DRAFT）→
       计划公开投影（status = 稳定计划 token）；返回
       ``ReallocationBlockedResult``（容量不足）→ ``{status:"blocked", ...}``
       结构化投影（非异常，不伪装成功）；其它返回类型 fail-closed。
    """
    key = _require_product_key(product_key)
    body = _parse_reallocation_body(payload)
    detail = availability_query.get_sku_availability(key, body.internal_sku, ctx)
    confirmed_by_channel: dict[str, int] = {}
    for row in tuple(getattr(detail, "accounts", ())):
        if not hasattr(row, "channel_account_key") or not hasattr(row, "confirmed_quantity"):
            raise _invalid_state()
        confirmed_by_channel[row.channel_account_key] = int(row.confirmed_quantity)
    steps: list[ReallocationStep] = []
    for target in body.targets:
        if target.channel_account_key not in confirmed_by_channel:
            raise _invalid(
                "targets",
                _REASON_UNKNOWN_CHANNEL,
                _MSG_UNKNOWN_CHANNEL,
            )
        delta = target.quantity - confirmed_by_channel[target.channel_account_key]
        if delta != 0:
            steps.append(
                ReallocationStep(
                    channel_account_key=target.channel_account_key,
                    quantity_delta=delta,
                )
            )
    if not steps:
        raise _invalid("targets", _REASON_NO_CHANGE, _MSG_NO_CHANGE)
    plan_id = derive_inventory_token(
        _DERIVE_REALLOC_PLAN, actor=ctx.actor, idempotency_key=ctx.idempotency_key)
    operation_id = derive_inventory_token(
        _DERIVE_REALLOC_OPERATION, actor=ctx.actor,
        idempotency_key=ctx.idempotency_key)
    request = CreateReallocationRequest(
        operation_id=operation_id,
        plan_id=plan_id,
        actor_id=ctx.actor,
        reason=body.reason,
        idempotency_key=ctx.idempotency_key,
        occurred_at=clock.now(),
        internal_sku=body.internal_sku,
        steps=tuple(steps),
    )
    result = allocation_command_service.create_reallocation(ctx, key, request)
    if isinstance(result, ReallocationPlan):
        return _json_data(_project_plan(result))
    if isinstance(result, ReallocationBlockedResult):
        return _json_data(_project_blocked(result))
    raise _invalid_state()


__all__ = [
    # 常量
    "API_PREFIX",
    "WORKSPACE_PATH",
    "SKU_MOVEMENTS_PATH",
    "ACTIONS_PATH",
    "REALLOCATIONS_PATH",
    "MOVEMENTS_DEFAULT_LIMIT",
    "MOVEMENTS_LIMIT_MAX",
    # 派生
    "derive_inventory_token",
    # 注入 Protocols
    "InventoryQueryProtocol",
    "InventoryCommandProtocol",
    "AllocationQueryProtocol",
    "AllocationCommandProtocol",
    "ProductWorkspaceQueryProtocol",
    "InventoryClockProtocol",
    # 工厂
    "create_inventory_router",
]
