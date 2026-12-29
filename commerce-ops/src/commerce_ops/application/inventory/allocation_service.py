"""查询历史占用与渠道核对记录。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.inventory.allocation import (
    AvailabilitySnapshot,
    ChannelAllocation,
    ReconcileEvidence,
    ReconciliationRepository,
    derive_availability_snapshot,
)
from commerce_ops.application.inventory.contracts import (
    InventoryBalance,
    InventoryLedgerRepository,
    _clean_identity_token,
    _invalid,
)
from commerce_ops.application.product.sku import (
    SkuAllocationResult,
    SkuAssignment,
    SkuRegistryPort,
)

__all__ = [
    "SkuAllocationView",
    "SkuAllocationDetailView",
    "OccupancyReader",
    "AllocationQueryService",
]


ALLOCATION_WRITE_OPERATION: Final[str] = "inventory.write"


# ---------------------------------------------------------------------------
# 稳定 reason / 静态 message（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 请求/上下文类型违约。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 缺少 read 能力（查询唯一授权基础）。
_REASON_READ_REQUIRED: Final[str] = "read_required"
#: 查询的 Product 无 SKU 分配（Registry 返回 None）。
_REASON_PRODUCT_ALLOCATION_MISSING: Final[str] = "product_allocation_missing"
#: SkuRegistryPort 返回类型/归属违约（fail-closed）。
_REASON_REGISTRY_INVALID: Final[str] = "registry_invalid"
#: 存储（OccupancyReader / ReconciliationRepository / Ledger）返回违约（fail-closed）。
_REASON_STORE_INVALID: Final[str] = "store_invalid"
#: 只读视图/结果 DTO 形状违约（防御性；值不回显）。
_REASON_VIEW_INVALID: Final[str] = "view_invalid"
#: 构造期依赖注入不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"


_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_PRODUCT_ALLOCATION_MISSING: Final[str] = (
    "the requested product has no sku allocation"
)
_MSG_DEPENDENCY_INVALID: Final[str] = (
    "an allocation service requires a conforming dependency"
)


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属/状态违约；只含固定 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _require_dependency(value: object, protocol: type[Protocol], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       _MSG_DEPENDENCY_INVALID)


@dataclass(frozen=True, slots=True, repr=False)
class SkuAllocationView:
    """单个 SKU 的**可用量/占用查询视图**（不可变；构造即校验；值不回显正文）。

    ``snapshot`` = 冻结 ``AvailabilitySnapshot``（on_hand / confirmed_allocated /
    unknown_exposure / remaining_publishable / shortage / blocked 六值，确定性推导）；
    ``accounts`` = 该 SKU 的全部占用行（``ChannelAllocation``，存储返回升序，
    覆盖 confirmed 与 unknown 暴露——**涉及账号**）。Viewer 只读可调用。
    """

    internal_sku: str
    snapshot: AvailabilitySnapshot
    accounts: tuple[ChannelAllocation, ...]

    def __post_init__(self) -> None:
        sku = _clean_identity_token(self.internal_sku, field="internal_sku")
        object.__setattr__(self, "internal_sku", sku)
        if not isinstance(self.snapshot, AvailabilitySnapshot):
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "a view requires an AvailabilitySnapshot")
        if self.snapshot.internal_sku != sku:
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "the snapshot must belong to the view SKU")
        accounts = tuple(self.accounts)
        for row in accounts:
            if not isinstance(row, ChannelAllocation):
                raise _invalid("accounts", _REASON_VIEW_INVALID, "accounts must only contain ChannelAllocation rows")
            if row.internal_sku != sku:
                raise _invalid("accounts", _REASON_VIEW_INVALID, "every row must belong to the view SKU")
        object.__setattr__(self, "accounts", accounts)


@dataclass(frozen=True, slots=True, repr=False)
class SkuAllocationDetailView:
    """单个 SKU 的**详情查询视图**（不可变；构造即校验）：占用 + 对账历史时间。

    在 ``SkuAllocationView`` 之上追加 ``history``：该 SKU 全部渠道账号的**对账
    证据历史**（``ReconcileEvidence``，逐账号按 ``occurred_at`` 升序、同刻
    ``reconcile_id`` 升序；账号按 ``channel_account_key`` 升序展平）——每条证据
    携带 ``occurred_at``/``actor_id``/``reason``/``outcome``，构成“历史时间”。
    """

    internal_sku: str
    snapshot: AvailabilitySnapshot
    accounts: tuple[ChannelAllocation, ...]
    history: tuple[ReconcileEvidence, ...] = ()

    def __post_init__(self) -> None:
        sku = _clean_identity_token(self.internal_sku, field="internal_sku")
        object.__setattr__(self, "internal_sku", sku)
        if not isinstance(self.snapshot, AvailabilitySnapshot):
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "a view requires an AvailabilitySnapshot")
        if self.snapshot.internal_sku != sku:
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "the snapshot must belong to the view SKU")
        accounts = tuple(self.accounts)
        for row in accounts:
            if not isinstance(row, ChannelAllocation):
                raise _invalid("accounts", _REASON_VIEW_INVALID, "accounts must only contain ChannelAllocation rows")
            if row.internal_sku != sku:
                raise _invalid("accounts", _REASON_VIEW_INVALID, "every row must belong to the view SKU")
        history = tuple(self.history)
        for evidence in history:
            if not isinstance(evidence, ReconcileEvidence):
                raise _invalid("history", _REASON_VIEW_INVALID, "history must only contain ReconcileEvidence")
            if evidence.internal_sku != sku:
                raise _invalid("history", _REASON_VIEW_INVALID, "every evidence must belong to the view SKU")
        object.__setattr__(self, "accounts", accounts)
        object.__setattr__(self, "history", history)


# ---------------------------------------------------------------------------
# 存储 Port（S5-02B 统一 SQLite Repository 实现；本模块只依赖 Protocol）
# ---------------------------------------------------------------------------


@runtime_checkable
class OccupancyReader(Protocol):
    def get_allocations(self, internal_sku: str) -> Sequence[ChannelAllocation]:
        """返回该 SKU 的全部占用行（按 channel_account_key 升序，确定性）。"""
        ...
class AllocationQueryService:
    """库存可用量/渠道占用**只读**查询服务（Viewer 可调用；无写方法）。

    依赖全部为最小注入 Port（构造期 runtime_checkable 校验）：``skus``
    （SkuRegistryPort：SKU 归属/顺序唯一来源，本服务不解析 internal_sku）、
    ``ledger``（InventoryLedgerRepository：总库存只读余额缓存；未开户 = 0 库存）、
    ``store``（OccupancyReader：占用行只读）、``reconciliations``
    （ReconciliationRepository：对账证据只读历史）。

    所有读取都在调用时刻重新读取（无缓存状态）：当前总库存 + 当前占用行 →
    冻结 ``derive_availability_snapshot`` 确定性推导六值。存储返回逐项核验（坏
    类型/SKU 归属漂移 → 固定 ``InvalidStateError``，fail-closed）：Product 无 SKU
    分配 → 稳定 ``NotFoundError``；SKU 未注册/跨 Product → ``NotFoundError`` /
    ``InvalidArgumentError``（不回显键值）。
    """

    __slots__ = ("_skus", "_ledger", "_store", "_reconciliations")

    def __init__(
        self,
        *,
        skus: SkuRegistryPort,
        ledger: InventoryLedgerRepository,
        store: OccupancyReader,
        reconciliations: ReconciliationRepository,
    ) -> None:
        _require_dependency(skus, SkuRegistryPort, "sku_registry")
        _require_dependency(ledger, InventoryLedgerRepository, "ledger")
        _require_dependency(store, OccupancyReader, "store")
        _require_dependency(reconciliations, ReconciliationRepository, "reconciliations")
        self._skus = skus
        self._ledger = ledger
        self._store = store
        self._reconciliations = reconciliations

    # ------------------------------------------------------------ 查询

    def get_product_availability(
        self, product_key: object, context: object,
    ) -> tuple[SkuAllocationView, ...]:
        """返回指定 Product 的逐 SKU 可用量/占用视图（Registry 分配顺序）。

        先清洗 ``product_key``、要求 ``Capability.READ``，经
        ``SkuRegistryPort.get_product_allocation`` 取回整批分配（无分配 →
        稳定 ``NotFoundError``）；对每个 SKU（保持分配顺序）重新读取占用行与总
        库存并确定性推导快照。返回视图顺序 = Registry 分配顺序（确定性）。
        """
        key = clean_product_key(product_key)
        self._require_read(context)
        internal_skus = self._load_ordered_skus(key)
        on_hand_by_sku = self._load_on_hand_map(internal_skus)
        views: list[SkuAllocationView] = []
        for internal_sku in internal_skus:
            rows = self._load_rows(internal_sku)
            snapshot = derive_availability_snapshot(
                internal_sku, on_hand_by_sku[internal_sku], rows
            )
            views.append(
                SkuAllocationView(internal_sku=internal_sku, snapshot=snapshot, accounts=rows)
            )
        return tuple(views)

    def get_sku_availability(
        self, product_key: object, internal_sku: object, context: object,
    ) -> SkuAllocationDetailView:
        """返回指定 Product 下单个 SKU 的详情视图（快照 + 涉及账号 + 对账历史）。

        要求 ``Capability.READ``；``internal_sku`` 必须已注册且属于指定
        ``product_key``（未知 → ``NotFoundError``；跨 Product →
        ``InvalidArgumentError``）。``history`` 逐账号读取对账证据并确定性展平
        （账号按 ``channel_account_key`` 升序；每账号内按 ``occurred_at``、
        同刻 ``reconcile_id`` 升序），构成带时间的占用相关历史。
        """
        key = clean_product_key(product_key)
        sku = clean_sku_key(internal_sku)
        self._require_read(context)
        require_registered_sku(self._skus, key, sku)
        rows = self._load_rows(sku)
        on_hand = self._load_single_on_hand(sku)
        snapshot = derive_availability_snapshot(sku, on_hand, rows)
        history: list[ReconcileEvidence] = []
        for row in rows:
            history.extend(self._load_evidence(sku, row.channel_account_key))
        return SkuAllocationDetailView(
            internal_sku=sku, snapshot=snapshot, accounts=rows, history=tuple(history)
        )

    # ------------------------------------------------------------ 校验/读取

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

    def _load_ordered_skus(self, product_key: str) -> tuple[str, ...]:
        """经 SkuRegistryPort 取回 Product 整批 SKU（Registry 分配顺序）。"""
        allocation = self._skus.get_product_allocation(product_key)
        if allocation is None:
            raise NotFoundError(
                _MSG_PRODUCT_ALLOCATION_MISSING,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_ALLOCATION_MISSING},
            )
        if not isinstance(allocation, SkuAllocationResult):
            raise _state("sku_registry", _REASON_REGISTRY_INVALID,
                         "the sku registry returned an invalid allocation")
        for assignment in allocation.assignments:
            if not isinstance(assignment, SkuAssignment):
                raise _state("sku_registry", _REASON_REGISTRY_INVALID,
                             "the sku registry returned an invalid assignment")
        return tuple(assignment.internal_sku for assignment in allocation.assignments)

    def _load_on_hand_map(self, internal_skus: tuple[str, ...]) -> dict[str, int]:
        """批量读取余额缓存：要求与输入同序等长；类型/SKU 漂移 fail-closed。"""
        balances = self._ledger.get_balances(internal_skus)
        if isinstance(balances, (str, bytes, bytearray)) or not isinstance(balances, Sequence):
            raise _state("ledger", _REASON_STORE_INVALID,
                         "the inventory ledger returned an invalid balances result")
        items = tuple(balances)
        if len(items) != len(internal_skus):
            raise _state("ledger", _REASON_STORE_INVALID,
                         "the inventory ledger returned a mismatched balances result")
        result: dict[str, int] = {}
        for sku, item in zip(internal_skus, items):
            result[sku] = _on_hand_from_balance(sku, item, field="ledger")
        return result

    def _load_single_on_hand(self, internal_sku: str) -> int:
        """读取单 SKU 总库存（余额缓存；未开户 = 0 库存语义）。"""
        return self._load_on_hand_map((internal_sku,))[internal_sku]

    def _load_rows(self, internal_sku: str) -> tuple[ChannelAllocation, ...]:
        """读取并核验某 SKU 全部占用行（类型/SKU 归属/渠道唯一，fail-closed）。"""
        rows = self._store.get_allocations(internal_sku)
        return _validate_rows(internal_sku, rows)

    def _load_evidence(self, internal_sku: str, channel_account_key: str) -> tuple[ReconcileEvidence, ...]:
        """读取并核验某 SKU+渠道的对账证据历史（occurred_at 升序，确定性）。"""
        history = self._reconciliations.list(internal_sku, channel_account_key)
        if isinstance(history, (str, bytes, bytearray)) or not isinstance(history, Sequence):
            raise _state("reconciliations", _REASON_STORE_INVALID,
                         "the reconciliation repository returned an invalid history")
        items = tuple(history)
        for evidence in items:
            if not isinstance(evidence, ReconcileEvidence):
                raise _state("reconciliations", _REASON_STORE_INVALID,
                             "the reconciliation repository returned an invalid evidence row")
            if evidence.internal_sku != internal_sku or evidence.channel_account_key != channel_account_key:
                raise _state("reconciliations", _REASON_STORE_INVALID,
                             "the reconciliation repository returned a drifted evidence row")
        return items

_REASON_SKU_NOT_FOUND = "sku_not_found"
_REASON_SKU_PRODUCT_MISMATCH = "sku_product_mismatch"
_MSG_SKU_NOT_FOUND = "the requested internal sku is not registered"
_MSG_SKU_PRODUCT_MISMATCH = "the requested internal sku does not belong to the requested product"


def require_registered_sku(
    skus: SkuRegistryPort, product_key: str, internal_sku: str,
) -> None:
    """SKU 归属：SKU 必须已注册且属于指定 product_key（写前拒绝；不解析 SKU）。"""
    assignment = skus.get_by_internal_sku(internal_sku)
    if assignment is None:
        raise NotFoundError(
            _MSG_SKU_NOT_FOUND,
            details={"field": "internal_sku", "reason": _REASON_SKU_NOT_FOUND},
        )
    if not isinstance(assignment, SkuAssignment):
        raise _state("sku_registry", _REASON_REGISTRY_INVALID,
                     "the sku registry returned an invalid assignment")
    if assignment.product_key != product_key:
        raise _invalid("internal_sku", _REASON_SKU_PRODUCT_MISMATCH,
                       _MSG_SKU_PRODUCT_MISMATCH)


def clean_product_key(value: object) -> str:
    """清洗必填 product_key（不解析；失败只给 field+稳定 reason）。"""
    return _clean_identity_token(value, field="product_key")


def clean_sku_key(value: object) -> str:
    """清洗必填 internal_sku（当不透明键使用，不解析）。"""
    return _clean_identity_token(value, field="internal_sku")


def _on_hand_from_balance(internal_sku: str, item: object, *, field: str) -> int:
    """余额缓存归一：None（未开户）= 0 库存；坏类型/SKU 漂移 fail-closed。"""
    if item is None:
        return 0
    if not isinstance(item, InventoryBalance):
        raise _state(field, _REASON_STORE_INVALID,
                     "the inventory ledger returned an invalid balance row")
    if item.internal_sku != internal_sku:
        raise _state(field, _REASON_STORE_INVALID,
                     "the inventory ledger returned a drifted balance row")
    return item.on_hand


def _validate_rows(
    internal_sku: str, rows: object,
) -> tuple[ChannelAllocation, ...]:
    """占用行批量核验：Sequence/类型/SKU 归属/渠道唯一（fail-closed，不回显值）。"""
    if isinstance(rows, (str, bytes, bytearray)) or not isinstance(rows, Sequence):
        raise _state("allocations", _REASON_STORE_INVALID, "the store returned invalid allocation rows")
    items = tuple(rows)
    seen: set[str] = set()
    for row in items:
        if not isinstance(row, ChannelAllocation):
            raise _state("allocations", _REASON_STORE_INVALID, "the store returned invalid allocation rows")
        if row.internal_sku != internal_sku:
            raise _state("allocations", _REASON_STORE_INVALID,
                         "the store returned an allocation row for another internal sku")
        if row.channel_account_key in seen:
            raise _state("allocations", _REASON_STORE_INVALID,
                         "the store returned duplicate allocation rows for one channel")
        seen.add(row.channel_account_key)
    return items
