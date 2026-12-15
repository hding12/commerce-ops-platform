"""统一库存与采购成本 Application Query/Command Service（S5-01C）。

在已冻结 S5-01A 合同（``inventory.contracts``：InventoryMovement/InventoryBalance/
三类批量请求/成对重分类/追加式 PurchaseCostRecord + ``InventoryLedgerRepository`` /
``PurchaseCostRepository`` Port）之上，为后续 Web/CLI 冻结**唯一可消费**的窄查询
服务与命令服务；Web/CLI/Worker 只经本服务使用 Repository，从不直接操作 Repository
（V2 2.2）。本模块**不复制、不重写**合同校验/余额迁移逻辑，也不做任何存储/IO：

- 依赖只包括 S5-01A Repository Port、既有 ``ExecutionContext``/``Capability``、
  ``SkuRegistryPort``（``application.product.sku``）与**维护只读门禁抽象**
  （本模块声明等价窄 Port ``InventoryWriteGate``，真实实现为
  ``application.system.MaintenanceWriteGate``；门禁由服务**显式调用**）。**不导入**
  SQLite / Files / FastAPI / Web / CLI / AI / 渠道 Adapter / 锁 / 时钟 / 路径 /
  环境变量；不读时钟、不生成 ID、不解析 ``internal_sku``（SKU 一律当不透明键，
  归属关系只经 ``SkuRegistryPort`` 解析，禁止从 SKU 字符串反推任何事实）。
- **数量、成本与执行决定完全来自请求与用户操作**：本服务不调用 AI、不推断数值；
  余额公式/开户/非负库存等**跨行状态不变量**由 Repository 在原子提交时经
  ``validate_balance_transition`` 校验，服务不重复实现。

``InventoryQueryService``（只读；要求 ``Capability.READ``，Viewer 可调用）：

- ``get_product_inventory(product_key, context)``：经 ``SkuRegistryPort``
  ``get_product_allocation(product_key)`` 取回该 Product 的 SKU 分配，随后按
  **Registry 分配顺序（同序）**逐 SKU 返回 ``SkuInventoryView``（余额缓存 +
  成本当前参考 + 追加式成本历史）。缺余额（账本未开户）与缺成本（无标记为
  current 的记录）语义明确区分：余额为 ``None`` = 账本未开户 = **0 库存**；成本为
  ``None`` = **缺成本**（结构上绝不回退为 0，见 ``PurchaseCostRecord``）。
  查询不解析 SKU、不调维护写门禁、无写方法。

``InventoryCommandService``（写；库存写要求 ``product.write``、成本写要求
``pricing.write``，全部写在 Repository IO 前过维护只读门禁）：

- ``receive``（商品入库）：请求行**只允许** ``RECEIPT``（正数），恰一次
  ``commit_adjustment``。
- ``issue``（商品出库）：请求行**只允许负 ``MANUAL_ADJUSTMENT``**（确定性减少），
  恰一次 ``commit_adjustment``。
- ``stocktake``（盘点）：盘点**只走** ``StocktakeRequest`` 专用路径，恰一次
  ``commit_stocktake``；普通调整请求拒绝盘点类型（合同层已拒绝）。
- ``reclassify``（SKU 重分类）：**只走成对 ``SkuReclassifyRequest``**（先出后入），
  恰一次 ``commit_reclassify``。
- ``record_cost``（成本录入）：追加式 ``PurchaseCostRecord``（CLP 正整数、
  ``set_as_current`` 显式布尔由合同构造层保证）；恰一次 ``append``。**应用到全部
  Variant 由调用方显式逐 SKU 展开为多条记录**，本服务不做隐式继承/扇出。
- 每个命令**恰一次**调用对应 Repository 原子提交并**原样返回**其结果（含 Repository
  的幂等重放结果），不自行拆分/合并批次，也不增加额外写入；Repository 抛出的稳定
  错误（冲突/幂等冲突/状态不变量等）原样透传。

固定执行顺序（每个命令方法不可调换；任一校验失败在任何 Repository IO 之前抛出，
零 commit 调用）：

1. 请求/上下文类型（fail-closed）；
2. Capability（入库/出库/盘点/重分类 = ``product.write``；成本录入 =
   ``pricing.write``）；
3. 注入维护只读门禁 ``require_write_allowed``（真实门禁在 MAINTENANCE_READ_ONLY
   下拒绝所有本服务操作 token——本服务不扩展维护只读 allowlist）；
4. **调用者身份边界**（防伪造）：请求 ``actor_id`` 必须与 ``context.actor`` 完全
   一致（不一致 = 拒绝）；幂等键**只取自 ``context.idempotency_key``**（必须显式
   存在）且必须与请求 ``idempotency_key`` 完全一致——服务绝不自行推断/生成幂等键，
   也不接受「请求自带键但上下文未提供」的键；
5. 意图方向（receive/issue 行类型与符号白名单；盘点/重分类走专用合同）；
6. **SKU 归属**：请求涉及的全部 ``internal_sku`` 必须存在于 ``SkuRegistryPort``
   且属于调用指定的同一 ``product_key``（未知、跨 Product 在写前拒绝；同 Product
   可只填一个或多个 SKU；同请求重复 SKU 由合同构造层结构性拒绝）；
7. 恰一次 Repository 原子提交并原样返回结果。

错误纪律：公开错误与 ``repr`` **永不回显输入值**——message 全部为静态文本，
``details`` 只含固定 ``field`` + 稳定 ``reason``（``actor_id``/``idempotency_key``/
``internal_sku``/``product_key`` 只作为字段名出现，绝不含值）；依赖返回类型/归属
漂移 fail-closed（``InvalidStateError``），Repository 契约违规不传播为调用方输入。

扩展边界（本版不覆盖，须 Codex 审核后追加）：账本开户（``INITIAL``）与通用双向
人工调整（任意符号 ``MANUAL_ADJUSTMENT``）不属于 S5-01C 公共命令面——首次开户由
未来受控内部流程（如 Product Apply 接线/迁移）经 S5-01A Repository 表达；本服务
命令**不**推断 SKU 是否已开户（未开户余额语义见查询服务），余额迁移状态错误由
Repository 原子校验原样透传。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts._tokens import clean_required_token
from commerce_ops.application.inventory.contracts import (
    InventoryAdjustmentRequest,
    InventoryAdjustmentResult,
    InventoryBalance,
    InventoryLedgerRepository,
    InventoryMovement,
    MovementType,
    PurchaseCostRecord,
    PurchaseCostRepository,
    SkuReclassifyRequest,
    SkuReclassifyResult,
    StocktakeRequest,
    StocktakeResult,
)
from commerce_ops.application.product.sku import (
    SkuAllocationResult,
    SkuAssignment,
    SkuRegistryPort,
)

__all__ = [
    "INVENTORY_RECEIVE_OPERATION",
    "INVENTORY_ISSUE_OPERATION",
    "INVENTORY_STOCKTAKE_OPERATION",
    "INVENTORY_RECLASSIFY_OPERATION",
    "INVENTORY_COST_RECORD_OPERATION",
    "InventoryWriteGate",
    "SkuInventoryView",
    "InventoryQueryService",
    "InventoryCommandService",
]


# ---------------------------------------------------------------------------
# 固定 operation token（维护只读门禁/后续 journal/audit 共用机器码；都不在
# MAINTENANCE_READ_ONLY_ALLOWLIST 内，维护只读下由门禁一律拒绝）
# ---------------------------------------------------------------------------

#: 商品入库（RECEIPT 批量提交）的固定 operation token。
INVENTORY_RECEIVE_OPERATION: Final[str] = "inventory.receive"
#: 商品出库（负 MANUAL_ADJUSTMENT 批量提交）的固定 operation token。
INVENTORY_ISSUE_OPERATION: Final[str] = "inventory.issue"
#: 盘点（StocktakeRequest 专用路径）的固定 operation token。
INVENTORY_STOCKTAKE_OPERATION: Final[str] = "inventory.stocktake"
#: SKU 重分类（成对 SkuReclassifyRequest）的固定 operation token。
INVENTORY_RECLASSIFY_OPERATION: Final[str] = "inventory.reclassify"
#: 采购成本录入（追加式 PurchaseCostRecord）的固定 operation token。
INVENTORY_COST_RECORD_OPERATION: Final[str] = "inventory.cost.record"


# ---------------------------------------------------------------------------
# 稳定 reason / 静态 message（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 请求/上下文类型违约。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 缺少 read 能力（查询唯一授权基础）。
_REASON_READ_REQUIRED: Final[str] = "read_required"
#: 缺少 product.write 能力（库存写唯一授权基础）。
_REASON_PRODUCT_WRITE_REQUIRED: Final[str] = "product_write_required"
#: 缺少 pricing.write 能力（成本写唯一授权基础）。
_REASON_PRICING_WRITE_REQUIRED: Final[str] = "pricing_write_required"
#: 请求 actor 与执行上下文 actor 不一致（伪造身份）。
_REASON_ACTOR_MISMATCH: Final[str] = "actor_mismatch"
#: 幂等键必须由执行上下文显式提供。
_REASON_IDEMPOTENCY_KEY_REQUIRED: Final[str] = "idempotency_key_required"
#: 请求幂等键与执行上下文幂等键不一致。
_REASON_IDEMPOTENCY_KEY_MISMATCH: Final[str] = "idempotency_key_mismatch"
#: 入库请求含非 RECEIPT 行（方向白名单违约）。
_REASON_RECEIPT_LINES_REQUIRED: Final[str] = "receipt_lines_required"
#: 出库请求含非 MANUAL_ADJUSTMENT 行（方向白名单违约）。
_REASON_ISSUE_ADJUSTMENT_LINES_REQUIRED: Final[str] = "issue_adjustment_lines_required"
#: 出库请求行差额非负（只能确定性减少）。
_REASON_ISSUE_DELTA_NEGATIVE_REQUIRED: Final[str] = "issue_delta_negative_required"
#: SKU 不在 SkuRegistryPort（未知 internal_sku；稳定 not_found，不回显 SKU）。
_REASON_SKU_NOT_FOUND: Final[str] = "sku_not_found"
#: SKU 属于其它 Product（跨 Product；拒绝但不回显 SKU/Product）。
_REASON_SKU_PRODUCT_MISMATCH: Final[str] = "sku_product_mismatch"
#: 查询的 Product 无 SKU 分配（Registry 返回 None）。
_REASON_PRODUCT_ALLOCATION_MISSING: Final[str] = "product_allocation_missing"
#: SkuRegistryPort 返回类型/归属违约（fail-closed）。
_REASON_REGISTRY_INVALID: Final[str] = "registry_invalid"
#: InventoryLedgerRepository 返回类型/同序/归属违约（fail-closed）。
_REASON_LEDGER_INVALID: Final[str] = "ledger_invalid"
#: 流水查询 limit 必须是**有界正整数**（None/0/负数/非 int 一律拒绝）。
_REASON_LIMIT_INVALID: Final[str] = "limit_invalid"
#: 流水查询窄面固定上限（有界正整数窗口；不在维护 allowlist/写门禁内）。
MOVEMENTS_LIMIT_MAX: Final[int] = 500
#: PurchaseCostRepository 返回类型/归属违约（fail-closed）。
_REASON_COST_REPOSITORY_INVALID: Final[str] = "cost_repository_invalid"
#: 视图 DTO 形状违约（防御性；值不回显）。
_REASON_VIEW_INVALID: Final[str] = "view_invalid"
#: 构造期依赖注入不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"


_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_REQUEST_ADJUSTMENT: Final[str] = "request must be an InventoryAdjustmentRequest"
_MSG_REQUEST_STOCKTAKE: Final[str] = "request must be a StocktakeRequest"
_MSG_REQUEST_RECLASSIFY: Final[str] = "request must be a SkuReclassifyRequest"
_MSG_REQUEST_COST: Final[str] = "record must be a PurchaseCostRecord"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_PRODUCT_WRITE_CAPABILITY: Final[str] = "actor lacks the product.write capability"
_MSG_PRICING_WRITE_CAPABILITY: Final[str] = "actor lacks the pricing.write capability"
_MSG_ACTOR_MISMATCH: Final[str] = (
    "the request actor must match the execution context actor"
)
_MSG_IDEMPOTENCY_REQUIRED: Final[str] = (
    "an idempotency key is required and must be provided by the execution context"
)
_MSG_IDEMPOTENCY_MISMATCH: Final[str] = (
    "the request idempotency key must match the execution context idempotency key"
)
_MSG_RECEIPT_LINES: Final[str] = (
    "a goods receipt request may only contain receipt lines"
)
_MSG_ISSUE_LINES: Final[str] = (
    "a stock issue request may only contain negative manual adjustment lines"
)
_MSG_SKU_NOT_FOUND: Final[str] = "the requested internal sku is not registered"
_MSG_SKU_PRODUCT_MISMATCH: Final[str] = (
    "the requested internal sku does not belong to the requested product"
)
_MSG_PRODUCT_ALLOCATION_MISSING: Final[str] = (
    "the requested product has no sku allocation"
)
_MSG_REGISTRY_TYPE: Final[str] = "the sku registry returned an invalid value"
_MSG_LEDGER_RESULT: Final[str] = (
    "the inventory ledger returned an invalid commit result"
)
_MSG_MOVEMENTS_RESULT: Final[str] = (
    "the inventory ledger returned invalid movement rows"
)
_MSG_LIMIT: Final[str] = (
    "limit must be a bounded positive integer within the fixed maximum"
)
_MSG_COST_RESULT: Final[str] = (
    "the purchase cost repository returned an invalid append result"
)
_MSG_COST_VALUE: Final[str] = (
    "the purchase cost repository returned an invalid cost value"
)
_MSG_VIEW_INVALID: Final[str] = "an inventory view value is invalid"
_MSG_DEPENDENCY_INVALID: Final[str] = (
    "an inventory service requires a conforming dependency"
)


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(reason: str, message: str, *, field: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属违约；只含固定 field+reason）。"""
    return InvalidStateError(
        message, details={"field": field, "reason": reason}
    )


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       f"the inventory service requires a {field} dependency")


def _require_positive_limit(value: object, *, field: str) -> int:
    """流水查询 limit 归一化：**有界正整数**（拒绝 None/0/负数/非 int/bool）。

    只接受 ``1 <= limit <= MOVEMENTS_LIMIT_MAX``（有界、固定上限；拒绝 None/0/负数/
    非 int/bool/超过上限），返回原样 int 以透传给 Repository
    （``list_movements`` 的 ``limit`` 语义，按提交升序返回最近 ``limit`` 条）。失败
    抛稳定 InvalidArgumentError（不回显输入值）。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, _REASON_LIMIT_INVALID, _MSG_LIMIT)
    if value < 1 or value > MOVEMENTS_LIMIT_MAX:
        raise _invalid(field, _REASON_LIMIT_INVALID, _MSG_LIMIT)
    return value


def _normalize_view_records(value: object, *, sku: str) -> tuple[PurchaseCostRecord, ...]:
    """成本历史归一化：防御复制为 tuple；元素类型/SKU 归属违约抛 InvalidArgumentError。"""
    if isinstance(value, (str, bytes, bytearray)):
        raise _invalid("cost_history", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
    if not isinstance(value, Sequence):
        raise _invalid("cost_history", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
    items = tuple(value)
    for item in items:
        if not isinstance(item, PurchaseCostRecord):
            raise _invalid("cost_history", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        if item.internal_sku != sku:
            raise _invalid("cost_history", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
    return items


# ---------------------------------------------------------------------------
# 维护只读门禁等价窄 Port
# ---------------------------------------------------------------------------


@runtime_checkable
class InventoryWriteGate(Protocol):
    """维护只读门禁的等价 Port（真实实现 ``MaintenanceWriteGate``）。

    所有命令服务在**任何 Repository IO 之前**实时调用
    ``require_write_allowed(context, operation)``；``maintenance_read_only`` 模式下
    非 allowlist 操作抛稳定 ``PermissionDeniedError``（本服务的 operation token
    均不在维护只读 allowlist 内，维护期间一律被门禁拒绝）。门禁只解除维护状态，
    Capability 授权由本服务负责。
    """

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        """判定当前持久运行模式是否允许该写操作；不允许抛稳定错误。"""


# ---------------------------------------------------------------------------
# 查询视图 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class SkuInventoryView:
    """单个 SKU 的库存/成本**查询视图**（不可变；构造即校验，值不回显）。

    字段语义（缺值语义**明确区分**，不产生歧义哨兵）：

    - ``internal_sku``：不透明 SKU 键（当键使用，本视图不解析 SKU）。
    - ``balance``：该 SKU 的余额缓存记录（``InventoryBalance``）；**账本未开户时
      为 ``None``，语义 = 0 库存**（从未有流水，无余额事实）。
    - ``cost_current``：该 SKU 的当前成本参考（Repository ``current`` 的确定性
      结果）；**无任何标记为 current 的记录时为 ``None``，语义 = 缺成本**（绝不
      用 0 表示缺失；``PurchaseCostRecord.amount`` 构造层拒绝 0）。
    - ``cost_history``：该 SKU 的追加式成本历史（Repository ``list`` 顺序透传：
      ``created_at`` 降序、同刻 ``cost_record_id`` 降序；无记录为空 tuple）。

    ``repr`` 恒为 ``<redacted>``；本视图不做入口序列化（Web 投影属后续阶段）。
    """

    internal_sku: str
    balance: InventoryBalance | None
    cost_current: PurchaseCostRecord | None
    cost_history: tuple[PurchaseCostRecord, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        sku = clean_required_token(self.internal_sku, field="internal_sku")
        object.__setattr__(self, "internal_sku", sku)
        if self.balance is not None:
            if not isinstance(self.balance, InventoryBalance):
                raise _invalid("balance", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
            if self.balance.internal_sku != sku:
                raise _invalid("balance", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        if self.cost_current is not None:
            if not isinstance(self.cost_current, PurchaseCostRecord):
                raise _invalid("cost_current", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
            if self.cost_current.internal_sku != sku:
                raise _invalid("cost_current", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        history = _normalize_view_records(self.cost_history, sku=sku)
        object.__setattr__(self, "cost_history", history)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# InventoryQueryService（只读）
# ---------------------------------------------------------------------------


class InventoryQueryService:
    """库存/成本**只读**查询服务（渠道无关；窄面：只经 Registry + 两个 Repository）。

    依赖全部为最小注入 Port（构造期 runtime_checkable 校验）：

    - ``skus``：``SkuRegistryPort``（SKU 归属/顺序的**唯一**来源；本服务不解析
      ``internal_sku``，也不从 SKU 反推 Product）。
    - ``ledger``：``InventoryLedgerRepository``（只调用其只读余额读取）。
    - ``costs``：``PurchaseCostRepository``（只调用其只读 current/list）。

    ``get_product_inventory`` **先**要求 ``Capability.READ``（Viewer 只读可调用，
    不调维护写门禁、无写方法），再经 Registry 取回该 Product 的 SKU 分配并**按
    Registry 分配顺序（同序）**返回逐 SKU 视图。存储返回逐项核验（坏类型/SKU 归属
    漂移 → 固定 ``InvalidStateError``，fail-closed）：Product 无 SKU 分配 → 稳定
    ``NotFoundError``（不回显 product_key）。
    """

    __slots__ = ("_skus", "_ledger", "_costs")

    def __init__(
        self,
        *,
        skus: SkuRegistryPort,
        ledger: InventoryLedgerRepository,
        costs: PurchaseCostRepository,
    ) -> None:
        _require_dependency(skus, SkuRegistryPort, "sku_registry")
        _require_dependency(ledger, InventoryLedgerRepository, "ledger")
        _require_dependency(costs, PurchaseCostRepository, "costs")
        self._skus = skus
        self._ledger = ledger
        self._costs = costs

    # ------------------------------------------------------------ get_product_inventory

    def get_product_inventory(
        self, product_key: object, context: object,
    ) -> tuple[SkuInventoryView, ...]:
        """返回指定 Product 的逐 SKU 库存/成本查询视图（**同序** = Registry 分配顺序）。

        先清洗 ``product_key``、要求 ``Capability.READ``，再经
        ``SkuRegistryPort.get_product_allocation`` 取回该 Product 的整批 SKU 分配；
        该 Product 无任何 SKU 分配 → 稳定 ``NotFoundError``。随后对每个 SKU（保持
        分配顺序）取余额缓存（缺 = ``None``，账本未开户 = 0 库存语义）、成本当前
        参考与成本历史（缺 = ``None``/空，绝不回退 0）。余额批量读取要求与输入
        **同序等长**，任一返回类型/SKU 归属漂移 fail-closed（``InvalidStateError``）。
        """
        key = clean_required_token(product_key, field="product_key")
        self._require_read(context)
        allocation = self._load_allocation(key)
        internal_skus = tuple(
            assignment.internal_sku for assignment in allocation.assignments
        )
        balances = self._load_balances(internal_skus)
        views: list[SkuInventoryView] = []
        for index, sku in enumerate(internal_skus):
            cost_current = self._load_cost_current(sku)
            cost_history = self._load_cost_history(sku)
            views.append(
                SkuInventoryView(
                    internal_sku=sku,
                    balance=balances[index],
                    cost_current=cost_current,
                    cost_history=cost_history,
                )
            )
        return tuple(views)

    def get_sku_movements(
        self,
        product_key: object,
        internal_sku: object,
        context: object,
        limit: object,
    ) -> tuple[InventoryMovement, ...]:
        """返回指定 Product 下某 SKU 的库存流水历史（只读窄面；**不可变**序列）。

        固定执行顺序（不可调换；任一校验失败在任何 Repository IO 之前抛出）：

        1. 要求 ``Capability.READ``（Viewer 只读可调用，不调维护写门禁、无写方法）；
        2. token 形状校验（``product_key``/``internal_sku`` 清洗）；
        3. ``limit`` 归一化为**有界正整数**（None/0/负数/非 int/bool/**超过固定上限
           ``MOVEMENTS_LIMIT_MAX``** 一律拒绝）——任何非法输入都在**任何存储/Registry
           IO 之前**失败（非法 limit 零 SKU 查询）；
        4. **SKU 归属**：``internal_sku`` 必须已注册且属于 ``product_key``（未知 →
           稳定 ``NotFoundError``；跨 Product → 稳定 ``InvalidArgumentError``；错误
           不回显 SKU/Product 值）；
        5. **恰一次** ``InventoryLedgerRepository.list_movements``，并保留其**按提交
           升序**语义（最近 ``limit`` 条仍按升序返回，服务不重排序）。

        返回逐项核验（坏类型/SKU 归属漂移 → 固定 ``InvalidStateError``，fail-closed）；
        空历史返回空 tuple。本方法纯只读：不产生流水、不修改余额/成本、不调用维护
        写门禁。
        """
        self._require_read(context)
        key = clean_required_token(product_key, field="product_key")
        sku = clean_required_token(internal_sku, field="internal_sku")
        bound = _require_positive_limit(limit, field="limit")
        self._require_owned_sku(key, sku)
        return self._load_movements(sku, bound)

    def _require_owned_sku(self, product_key: str, internal_sku: str) -> None:
        """SKU 归属：SKU 必须已注册且属于 ``product_key``（校验失败零 IO）。"""
        assignment = self._skus.get_by_internal_sku(internal_sku)
        if assignment is None:
            raise NotFoundError(
                _MSG_SKU_NOT_FOUND,
                details={"field": "internal_sku",
                         "reason": _REASON_SKU_NOT_FOUND},
            )
        if not isinstance(assignment, SkuAssignment):
            raise _state(_REASON_REGISTRY_INVALID, _MSG_REGISTRY_TYPE,
                         field="sku_registry")
        if assignment.product_key != product_key:
            raise _invalid("internal_sku", _REASON_SKU_PRODUCT_MISMATCH,
                           _MSG_SKU_PRODUCT_MISMATCH)

    def _load_movements(self, internal_sku: str, limit: int) -> tuple[InventoryMovement, ...]:
        """恰一次读取该 SKU 流水；类型/SKU 归属漂移 fail-closed。"""
        movements = self._ledger.list_movements(internal_sku, limit=limit)
        if isinstance(movements, (str, bytes, bytearray)) or not isinstance(
            movements, Sequence
        ):
            raise _state(_REASON_LEDGER_INVALID, _MSG_MOVEMENTS_RESULT,
                         field="ledger")
        items = tuple(movements)
        for item in items:
            if not isinstance(item, InventoryMovement):
                raise _state(_REASON_LEDGER_INVALID, _MSG_MOVEMENTS_RESULT,
                             field="ledger")
            if item.internal_sku != internal_sku:
                raise _state(_REASON_LEDGER_INVALID, _MSG_MOVEMENTS_RESULT,
                             field="ledger")
        return items

    # ------------------------------------------------------------ 校验

    @staticmethod
    def _require_read(context: object) -> ExecutionContext:
        """固定要求 Capability.READ（查询的唯一授权基础）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                _MSG_READ_CAPABILITY,
                details={"reason": _REASON_READ_REQUIRED},
            )
        return context

    def _load_allocation(self, product_key: str) -> SkuAllocationResult:
        """经 SkuRegistryPort 取回 Product 整批分配；None/坏类型 fail-closed。"""
        allocation = self._skus.get_product_allocation(product_key)
        if allocation is None:
            raise NotFoundError(
                _MSG_PRODUCT_ALLOCATION_MISSING,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_ALLOCATION_MISSING},
            )
        if not isinstance(allocation, SkuAllocationResult):
            raise _state(_REASON_REGISTRY_INVALID, _MSG_REGISTRY_TYPE,
                         field="sku_registry")
        for assignment in allocation.assignments:
            if not isinstance(assignment, SkuAssignment):
                raise _state(_REASON_REGISTRY_INVALID, _MSG_REGISTRY_TYPE,
                             field="sku_registry")
        return allocation

    def _load_balances(
        self, internal_skus: tuple[str, ...],
    ) -> tuple[InventoryBalance | None, ...]:
        """余额批量读取：要求与输入同序等长；类型/SKU 漂移 fail-closed。"""
        balances = self._ledger.get_balances(internal_skus)
        if isinstance(balances, (str, bytes)) or not isinstance(balances, Sequence):
            raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
        items = tuple(balances)
        if len(items) != len(internal_skus):
            raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
        for sku, item in zip(internal_skus, items):
            if item is None:
                continue
            if not isinstance(item, InventoryBalance):
                raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
            if item.internal_sku != sku:
                raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
        return items

    def _load_cost_current(self, internal_sku: str) -> PurchaseCostRecord | None:
        """读取该 SKU 的当前成本参考；None/坏类型/SKU 漂移 fail-closed。"""
        current = self._costs.current(internal_sku)
        if current is None:
            return None
        if not isinstance(current, PurchaseCostRecord):
            raise _state(_REASON_COST_REPOSITORY_INVALID, _MSG_COST_VALUE,
                         field="costs")
        if current.internal_sku != internal_sku:
            raise _state(_REASON_COST_REPOSITORY_INVALID, _MSG_COST_VALUE,
                         field="costs")
        return current

    def _load_cost_history(self, internal_sku: str) -> tuple[PurchaseCostRecord, ...]:
        """读取该 SKU 的成本历史（Repository 顺序透传）；类型/SKU 漂移 fail-closed。"""
        history = self._costs.list(internal_sku)
        if isinstance(history, (str, bytes)) or not isinstance(history, Sequence):
            raise _state(_REASON_COST_REPOSITORY_INVALID, _MSG_COST_VALUE,
                         field="costs")
        items = tuple(history)
        for item in items:
            if not isinstance(item, PurchaseCostRecord):
                raise _state(_REASON_COST_REPOSITORY_INVALID, _MSG_COST_VALUE,
                             field="costs")
            if item.internal_sku != internal_sku:
                raise _state(_REASON_COST_REPOSITORY_INVALID, _MSG_COST_VALUE,
                             field="costs")
        return items


# ---------------------------------------------------------------------------
# InventoryCommandService（写）
# ---------------------------------------------------------------------------


class InventoryCommandService:
    """库存/采购成本**写**服务（渠道无关；命令面窄且确定）。

    依赖全部为最小注入 Port（构造期 runtime_checkable 校验）：

    - ``ledger``：``InventoryLedgerRepository``（恰一次原子提交）。
    - ``costs``：``PurchaseCostRepository``（恰一次追加）。
    - ``skus``：``SkuRegistryPort``（SKU 归属/存在性的唯一来源）。
    - ``maintenance_gate``：``InventoryWriteGate``（真实对象
      ``MaintenanceWriteGate``；写前实时门禁）。

    方法与授权/门禁/身份/SKU 边界见模块 docstring；每个命令**恰一次**调用对应
    Repository 原子提交并**原样返回**其结果（Repository 幂等重放结果同样原样返回，
    不增加额外写入），Repository 抛出的稳定错误原样透传。本服务不自行拆分/合并
    批次，不生成 ID/时间，不读时钟，不解析 ``internal_sku``。
    """

    __slots__ = ("_ledger", "_costs", "_skus", "_maintenance_gate", "_local_stock_enabled")

    def __init__(
        self,
        *,
        ledger: InventoryLedgerRepository,
        costs: PurchaseCostRepository,
        skus: SkuRegistryPort,
        maintenance_gate: InventoryWriteGate,
        local_stock_enabled: bool = True,
    ) -> None:
        _require_dependency(ledger, InventoryLedgerRepository, "ledger")
        _require_dependency(costs, PurchaseCostRepository, "costs")
        _require_dependency(skus, SkuRegistryPort, "sku_registry")
        _require_dependency(maintenance_gate, InventoryWriteGate, "maintenance_gate")
        if not isinstance(local_stock_enabled, bool):
            raise TypeError("local_stock_enabled must be boolean")
        self._local_stock_enabled = local_stock_enabled
        self._ledger = ledger
        self._costs = costs
        self._skus = skus
        self._maintenance_gate = maintenance_gate

    def _require_local_stock(self) -> None:
        if not self._local_stock_enabled:
            raise InvalidStateError("Local stock management is retired; use channel stock",
                                    details={"reason": "local_inventory_retired"})

    # ------------------------------------------------------------ receive

    def receive(
        self,
        context: object,
        product_key: object,
        request: object,
    ) -> InventoryAdjustmentResult:
        """商品入库：整批提交**正 ``RECEIPT``**（采购收货/入库）。

        固定顺序见模块 docstring；方向白名单：请求每一行**必须**为 ``RECEIPT``
        （``INITIAL``/``MANUAL_ADJUSTMENT``/其它行一律在写前拒绝），数量差额的
        正值由合同构造层保证；随后全部 SKU 归属校验后**恰一次**
        ``commit_adjustment``，结果原样返回。
        """
        if not isinstance(request, InventoryAdjustmentRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID,
                           _MSG_REQUEST_ADJUSTMENT)
        context = self._require_command_context(context)
        self._require_capability(context, Capability.PRODUCT_WRITE,
                                 _REASON_PRODUCT_WRITE_REQUIRED,
                                 _MSG_PRODUCT_WRITE_CAPABILITY)
        self._maintenance_gate.require_write_allowed(context,
                                                     INVENTORY_RECEIVE_OPERATION)
        self._require_local_stock()
        self._require_operation_identity(context, request.actor_id,
                                         request.idempotency_key)
        for line in request.lines:
            if line.movement_type is not MovementType.RECEIPT:
                raise _invalid("lines", _REASON_RECEIPT_LINES_REQUIRED,
                               _MSG_RECEIPT_LINES)
        key = clean_required_token(product_key, field="product_key")
        self._require_product_skus(
            key, tuple(line.internal_sku for line in request.lines))
        result = self._ledger.commit_adjustment(request)
        if not isinstance(result, InventoryAdjustmentResult):
            raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
        return result

    # ------------------------------------------------------------ issue

    def issue(
        self,
        context: object,
        product_key: object,
        request: object,
    ) -> InventoryAdjustmentResult:
        """商品出库：整批提交**确定性负 ``MANUAL_ADJUSTMENT``**（人工出库/扣减）。

        方向白名单：请求每一行**必须**为 ``MANUAL_ADJUSTMENT`` 且差额**为负**
        （非负差额或其它行类型一律在写前拒绝）；随后全部 SKU 归属校验后**恰一次**
        ``commit_adjustment``，结果原样返回。
        """
        if not isinstance(request, InventoryAdjustmentRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID,
                           _MSG_REQUEST_ADJUSTMENT)
        context = self._require_command_context(context)
        self._require_capability(context, Capability.PRODUCT_WRITE,
                                 _REASON_PRODUCT_WRITE_REQUIRED,
                                 _MSG_PRODUCT_WRITE_CAPABILITY)
        self._maintenance_gate.require_write_allowed(context,
                                                     INVENTORY_ISSUE_OPERATION)
        self._require_local_stock()
        self._require_operation_identity(context, request.actor_id,
                                         request.idempotency_key)
        for line in request.lines:
            if line.movement_type is not MovementType.MANUAL_ADJUSTMENT:
                raise _invalid("lines", _REASON_ISSUE_ADJUSTMENT_LINES_REQUIRED,
                               _MSG_ISSUE_LINES)
            if line.quantity_delta >= 0:
                raise _invalid("lines", _REASON_ISSUE_DELTA_NEGATIVE_REQUIRED,
                               _MSG_ISSUE_LINES)
        key = clean_required_token(product_key, field="product_key")
        self._require_product_skus(
            key, tuple(line.internal_sku for line in request.lines))
        result = self._ledger.commit_adjustment(request)
        if not isinstance(result, InventoryAdjustmentResult):
            raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
        return result

    # ------------------------------------------------------------ stocktake

    def stocktake(
        self,
        context: object,
        product_key: object,
        request: object,
    ) -> StocktakeResult:
        """盘点：**只走 ``StocktakeRequest`` 专用路径**（确定性差额修正）。

        盘点行/类型不能经普通调整请求单条提交（合同层已拒绝）；本方法要求
        请求为 ``StocktakeRequest``，全部实盘 SKU 归属校验后**恰一次**
        ``commit_stocktake``，结果原样返回（盘点数的确定性差额由 Repository 以
        提交时余额推导，服务不推断数值）。
        """
        if not isinstance(request, StocktakeRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID,
                           _MSG_REQUEST_STOCKTAKE)
        context = self._require_command_context(context)
        self._require_capability(context, Capability.PRODUCT_WRITE,
                                 _REASON_PRODUCT_WRITE_REQUIRED,
                                 _MSG_PRODUCT_WRITE_CAPABILITY)
        self._maintenance_gate.require_write_allowed(context,
                                                     INVENTORY_STOCKTAKE_OPERATION)
        self._require_local_stock()
        self._require_operation_identity(context, request.actor_id,
                                         request.idempotency_key)
        key = clean_required_token(product_key, field="product_key")
        self._require_product_skus(
            key, tuple(line.internal_sku for line in request.lines))
        result = self._ledger.commit_stocktake(request)
        if not isinstance(result, StocktakeResult):
            raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
        return result

    # ------------------------------------------------------------ reclassify

    def reclassify(
        self,
        context: object,
        product_key: object,
        request: object,
    ) -> SkuReclassifyResult:
        """SKU 重分类：**只走成对 ``SkuReclassifyRequest``**（先出后入）。

        源/目标 SKU 都必须存在且属于同一 ``product_key``（跨 Product 写前拒绝）；
        成对不变量（不同 SKU、数量 >0、先出后入）由请求/Repository 保证；校验后
        **恰一次** ``commit_reclassify``，结果原样返回。
        """
        if not isinstance(request, SkuReclassifyRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID,
                           _MSG_REQUEST_RECLASSIFY)
        context = self._require_command_context(context)
        self._require_capability(context, Capability.PRODUCT_WRITE,
                                 _REASON_PRODUCT_WRITE_REQUIRED,
                                 _MSG_PRODUCT_WRITE_CAPABILITY)
        self._maintenance_gate.require_write_allowed(context,
                                                     INVENTORY_RECLASSIFY_OPERATION)
        self._require_local_stock()
        self._require_operation_identity(context, request.actor_id,
                                         request.idempotency_key)
        key = clean_required_token(product_key, field="product_key")
        self._require_product_skus(
            key, (request.source_internal_sku, request.destination_internal_sku))
        result = self._ledger.commit_reclassify(request)
        if not isinstance(result, SkuReclassifyResult):
            raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
        return result

    def reclassify_batch(
        self,
        context: object,
        product_key: object,
        requests: Sequence[SkuReclassifyRequest],
    ) -> tuple[SkuReclassifyResult, ...]:
        """以一个 Repository 事务原子完成同一来源 SKU 的多腿重分类。"""
        if isinstance(requests, (str, bytes, bytearray)) or not isinstance(
            requests, Sequence
        ):
            raise _invalid("requests", _REASON_REQUEST_INVALID,
                           "requests must be a non-empty sequence of reclassification requests")
        items = tuple(requests)
        if not items or len(items) > 100:
            raise _invalid("requests", _REASON_REQUEST_INVALID,
                           "requests must contain between 1 and 100 reclassification requests")
        if any(not isinstance(item, SkuReclassifyRequest) for item in items):
            raise _invalid("requests", _REASON_REQUEST_INVALID,
                           "every request must be a SkuReclassifyRequest")
        if any(
            item.expected_source_balance_revision is None
            or item.expected_destination_balance_revision is None
            for item in items
        ):
            raise _invalid("requests", _REASON_REQUEST_INVALID,
                           "every batch request must include both expected balance revisions")
        source = items[0].source_internal_sku
        if any(item.source_internal_sku != source for item in items):
            raise _invalid("requests", _REASON_REQUEST_INVALID,
                           "all batch requests must share one source sku")
        destinations = tuple(item.destination_internal_sku for item in items)
        if len(set(destinations)) != len(destinations):
            raise _invalid("requests", _REASON_REQUEST_INVALID,
                           "batch destination skus must be unique")
        if len({item.operation_id for item in items}) != len(items) or len(
            {item.idempotency_key for item in items}
        ) != len(items):
            raise _invalid("requests", _REASON_REQUEST_INVALID,
                           "batch operation ids and idempotency keys must be unique")

        context = self._require_command_context(context)
        self._require_capability(context, Capability.PRODUCT_WRITE,
                                 _REASON_PRODUCT_WRITE_REQUIRED,
                                 _MSG_PRODUCT_WRITE_CAPABILITY)
        self._maintenance_gate.require_write_allowed(
            context, INVENTORY_RECLASSIFY_OPERATION
        )
        self._require_local_stock()
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_REQUIRED,
                           _MSG_IDEMPOTENCY_REQUIRED)
        for index, item in enumerate(items):
            self._require_operation_identity(
                context, item.actor_id, context.idempotency_key
            )
            expected_key = hashlib.sha256(
                f"{context.idempotency_key}:leg:{index}".encode("utf-8")
            ).hexdigest()
            if item.idempotency_key != expected_key:
                raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISMATCH,
                               _MSG_IDEMPOTENCY_MISMATCH)
        key = clean_required_token(product_key, field="product_key")
        self._require_product_skus(
            key,
            tuple(
                sku
                for item in items
                for sku in (item.source_internal_sku, item.destination_internal_sku)
            ),
        )
        result = self._ledger.commit_reclassify_batch(items)
        if (
            isinstance(result, (str, bytes, bytearray))
            or not isinstance(result, Sequence)
            or len(result) != len(items)
            or any(not isinstance(item, SkuReclassifyResult) for item in result)
        ):
            raise _state(_REASON_LEDGER_INVALID, _MSG_LEDGER_RESULT, field="ledger")
        return tuple(result)

    # ------------------------------------------------------------ record_cost

    def record_cost(
        self,
        context: object,
        product_key: object,
        record: object,
    ) -> PurchaseCostRecord:
        """采购成本录入：追加式 ``PurchaseCostRecord``（CLP 正整数、显式
        ``set_as_current`` 由合同构造层保证）。

        成本写要求 ``pricing.write``（与库存写的 ``product.write`` 分离）并在写前
        过维护只读门禁；``recorded_by`` 必须与 ``context.actor`` 一致（防伪造，与
        批量请求同一身份边界；成本记录无请求级幂等键——S5-01A 合同未定义——重放
        由 ``cost_record_id`` 决定，见 ``PurchaseCostRepository.append``）。
        ``internal_sku`` 必须已注册且属于指定 ``product_key``。**恰一次** ``append``
        并原样返回存储结果。应用到全部 Variant 由调用方显式逐 SKU 展开为多条记录，
        本服务不做隐式继承。缺成本**不阻断**库存操作（库存写路径不读成本仓库）。
        """
        if not isinstance(record, PurchaseCostRecord):
            raise _invalid("record", _REASON_REQUEST_INVALID, _MSG_REQUEST_COST)
        context = self._require_command_context(context)
        self._require_capability(context, Capability.PRICING_WRITE,
                                 _REASON_PRICING_WRITE_REQUIRED,
                                 _MSG_PRICING_WRITE_CAPABILITY)
        self._maintenance_gate.require_write_allowed(context,
                                                     INVENTORY_COST_RECORD_OPERATION)
        if context.actor != record.recorded_by:
            raise PermissionDeniedError(
                _MSG_ACTOR_MISMATCH,
                details={"field": "recorded_by", "reason": _REASON_ACTOR_MISMATCH},
            )
        key = clean_required_token(product_key, field="product_key")
        self._require_product_skus(key, (record.internal_sku,))
        result = self._costs.append(record)
        if not isinstance(result, PurchaseCostRecord):
            raise _state(_REASON_COST_REPOSITORY_INVALID, _MSG_COST_RESULT,
                         field="costs")
        return result

    # ------------------------------------------------------------ 校验

    @staticmethod
    def _require_command_context(context: object) -> ExecutionContext:
        """命令/上下文类型 fail-closed（先于一切授权与 IO）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        return context

    @staticmethod
    def _require_capability(
        context: ExecutionContext,
        capability: Capability,
        reason: str,
        message: str,
    ) -> None:
        """固定 Capability 判定（V2 5.2 后端授权唯一判定基础）。"""
        if not context.has_capability(capability):
            raise PermissionDeniedError(
                message, details={"reason": reason}
            )

    @staticmethod
    def _require_operation_identity(
        context: ExecutionContext, actor_id: str, idempotency_key: str,
    ) -> None:
        """调用者身份边界（防伪造）：actor 与幂等键**只**由执行上下文决定。

        - 请求 ``actor_id`` 必须与 ``context.actor`` 完全一致；
        - 幂等键必须由 ``context.idempotency_key`` **显式提供**且与请求
          ``idempotency_key`` 完全一致；上下文未提供键 / 请求键不一致 → 写前拒绝。
        错误不回显任何身份值。
        """
        if context.actor != actor_id:
            raise PermissionDeniedError(
                _MSG_ACTOR_MISMATCH,
                details={"field": "actor_id", "reason": _REASON_ACTOR_MISMATCH},
            )
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_REQUIRED,
                           _MSG_IDEMPOTENCY_REQUIRED)
        if context.idempotency_key != idempotency_key:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISMATCH,
                           _MSG_IDEMPOTENCY_MISMATCH)

    def _require_product_skus(
        self, product_key: str, internal_skus: Sequence[str],
    ) -> None:
        """SKU 归属：全部 SKU 必须已注册且属于同一 ``product_key``（写前拒绝）。"""
        for internal_sku in internal_skus:
            assignment = self._skus.get_by_internal_sku(internal_sku)
            if assignment is None:
                raise NotFoundError(
                    _MSG_SKU_NOT_FOUND,
                    details={"field": "internal_sku",
                             "reason": _REASON_SKU_NOT_FOUND},
                )
            if not isinstance(assignment, SkuAssignment):
                raise _state(_REASON_REGISTRY_INVALID, _MSG_REGISTRY_TYPE,
                             field="sku_registry")
            if assignment.product_key != product_key:
                raise _invalid("internal_sku", _REASON_SKU_PRODUCT_MISMATCH,
                               _MSG_SKU_PRODUCT_MISMATCH)
