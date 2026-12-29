"""商品采购成本与历史流水查询。库存调整通过独立的渠道服务执行。"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Annotated, Any, Final, Literal, Protocol, runtime_checkable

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
    SkuAllocationView,
)
from commerce_ops.application.inventory.contracts import (
    InventoryMovement,
    PurchaseCostRecord,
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
#: 采购成本写动作端点相对路径。
ACTIONS_PATH: Final[str] = "/{product_key}/inventory/actions"

# ---------------------------------------------------------------------------
# 确定性派生域 kind（固定、彼此域隔离；改动须 Codex 审核）
# ---------------------------------------------------------------------------

#: 成本录入的 cost_record_id 派生域。
_DERIVE_COST_RECORD: Final[str] = "inventory.cost-record"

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
    - ``kind`` 域隔离（各动作 / 成本记录 / 操作互不碰撞）；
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


class _InventoryActionBase(BaseModel):
    """公共配置：严格类型 + 拒绝额外字段（所有动作继承）。"""

    model_config = ConfigDict(extra="forbid", strict=True)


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


_ACTION_ADAPTER = TypeAdapter(_RecordCostBody)

def _parse_action_body(raw: dict[str, Any]) -> BaseModel:
    """用 record_cost 合同 严格解析动作请求；失败映射稳定 InvalidArgumentError。

    请求形状违约（未知动作 / 额外字段 / 缺失 / 类型 / 越界 / token / currency）
    都转换为 details 只含 ``field`` + ``reason`` 的静态错误，pydantic 原文（含
    动态输入）**永不**进入公开输出。
    """
    try:
        parsed = _ACTION_ADAPTER.validate_python(raw)
    except ValidationError as exc:
        raise _validation_error_to_invalid(exc) from None
    if not isinstance(parsed, _RecordCostBody):
        # 防御：TypeAdapter 返回未知类型（正常不可达）。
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
    """采购成本写服务最小消费面（真实对象 ``InventoryCommandService``）。

    每个方法**恰一次**调用对应 Repository 原子提交并返回确定性结果；能力、
    维护门禁、身份边界、SKU 归属与幂等由服务权威判定。
    """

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
    return {
        "record_cost": ctx.has_capability(Capability.PRICING_WRITE),
    }


def _json_data(data: Any) -> Response:
    """统一成功响应（恒 ``{data: ...}``；ensure_ascii=False 保留中文）。"""
    return Response(
        content=json.dumps({"data": data}, ensure_ascii=False),
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# 动作 → Application 请求 DTO（薄映射；构造即校验仍在服务调用前完成）
# ---------------------------------------------------------------------------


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
    product_workspace_query: object,
    clock: object | None = None,
) -> APIRouter:
    """采购成本与历史查询。"""
    if not isinstance(inventory_query, InventoryQueryProtocol):
        raise _invalid("inventory_query", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(inventory_commands, InventoryCommandProtocol):
        raise _invalid("inventory_commands", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(allocation_query, AllocationQueryProtocol):
        raise _invalid("allocation_query", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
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
    key = _require_product_key(product_key)
    body = _parse_action_body(payload)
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


__all__ = [
    # 常量
    "API_PREFIX",
    "WORKSPACE_PATH",
    "SKU_MOVEMENTS_PATH",
    "ACTIONS_PATH",
    "MOVEMENTS_DEFAULT_LIMIT",
    "MOVEMENTS_LIMIT_MAX",
    # 派生
    "derive_inventory_token",
    # 注入 Protocols
    "InventoryQueryProtocol",
    "InventoryCommandProtocol",
    "AllocationQueryProtocol",
    "ProductWorkspaceQueryProtocol",
    "InventoryClockProtocol",
    # 工厂
    "create_inventory_router",
]
