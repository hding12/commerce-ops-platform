"""Channel 发送前库存可用性只读适配器（S7-01h，``InventoryAvailabilityPort`` 生产绑定）。

把**真实库存账本余额**与**该 SKU 的全部渠道占用**按既有冻结规则
（``derive_availability_snapshot``，``application.inventory.allocation``）组合为
冻结 ``InventoryAvailability`` 只读查询结果，供 Channel Plan Checks 与 Worker
发送前门禁复用（``InventoryAvailabilityPort.check_available_units``，S6-01）。

数据纪律与边界（本模块 docstring 即契约）：

1. **只读窄面**：本适配器只消费既有 ``InventoryLedgerRepository.get_balance`` 与
   ``ChannelAllocationRepository.get_allocations`` 两个只读方法；**不调用、不引用
   任何写方法**（不开户 / 不入库 / 不盘点 / 不占用 / 不释放 / 不对账），不解析
   ``internal_sku`` 字符串，不做任何存储 / 文件 / 网络 IO。构造接受真实 SQLite
   Repository 实例（``SQLiteInventoryLedgerRepository`` /
   ``SQLiteChannelAllocationRepository``）或结构兼容对象，并做既有
   runtime_checkable Repository Protocol 形状校验（缺方法 → 构造期稳定拒绝，
   fail-closed，避免把不完整/只读假象依赖接入生产发送前检查）。
2. **可用量 = 冻结规则推导**：``available_base_units`` **精确等于**把「当前余额
   ``on_hand`` + 该 SKU 全部渠道占用行」交给既有 ``derive_availability_snapshot``
   推导出的 ``remaining_publishable`` —— confirmed 占用与 UNKNOWN 暴露都从可发布
   余量中扣除（``max(on_hand - confirmed_allocated - unknown_exposure, 0)``），
   **绝不只做 on_hand - confirmed**。UNKNOWN 暴露是不可发布的安全占用（本地只能
   从 confirmed 释放），发送前检查同样不可把它当可分配库存。超额存量事实
   （confirmed + unknown > on_hand，如盘点后库存下降）是既有快照的 BLOCKED 状态：
   可用量确定性归零，**不抛异常**（事实明确、非未知）。
3. **未知不得伪装为 0（fail-closed）**：账本无该 SKU 余额行（``get_balance``
   返回 None = SKU **未开户**，尚无可用库存事实）→ 抛既有安全 ``NotFoundError``，
   **绝不返回可用量 0**（0 只表达「已开户且无库存/已超分配」的确定事实）；SKU 键
   形态非法 → ``InvalidArgumentError``（先于任何 Repository 调用，确定性、与依赖
   无关）。仓库抛出的既有稳定 ``CommerceOpsError`` 原样透传（其公开面由
   ``contracts.errors`` 保证不含路径/值）；**其它任何异常**（可能携带路径、SQL
   或底层正文）一律包装为固定稳定 ``InvalidStateError`` 并经 ``__cause__`` 保留给
   受控日志。任何 repr / str / details / to_public 不回显 ``internal_sku``、路径、
   底层异常正文、数值或业务值。
4. **存储返回核验**：余额行类型/归属漂移（返回其它 SKU 的余额）、占用行集合
   非序列 / 行类型违约 / SKU 归属漂移 / 渠道重复 → 稳定 ``InvalidStateError``
   （reason ``store_invalid``），绝不把漂移数据当作该 SKU 的可用性继续推导。
5. **确定性**：同一实例无状态；相同库存/占用输入重复调用结果完全一致；每次查询
   ``checked_at`` 来自**一次**注入时钟读取（默认 ``utc_now``）。

错误纪律：message 全部为静态文本，details 只含固定 field + reason（见模块内
``_REASON_*`` 常量），沿用 ``application.inventory`` 既有稳定 token 语义；模块
导入与构造零文件 IO / 零环境读取 / 零网络，可安全导入。本模块不执行任何 I/O；
运行时数据根、权限与写门禁由上层编排（V2 2.2）。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from commerce_ops.application.channel.inventory_port import InventoryAvailability
from commerce_ops.application.contracts import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    utc_now,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    ChannelAllocationRepository,
    derive_availability_snapshot,
)
from commerce_ops.application.inventory.contracts import (
    InventoryBalance,
    InventoryLedgerRepository,
)

# ---------------------------------------------------------------------------
# 稳定 reason token（固定；追加须 Codex 审核；错误不回显任何输入正文/值）
# ---------------------------------------------------------------------------

#: 构造期注入依赖不满足既有 Repository Protocol 形状。
_REASON_DEPENDENCY_INVALID: str = "dependency_invalid"
#: internal_sku 非字符串。
_REASON_KEY_INVALID_TYPE: str = "invalid_type"
#: internal_sku 为空白/空。
_REASON_KEY_EMPTY: str = "empty"
#: internal_sku 含控制字符。
_REASON_KEY_CONTROL: str = "control_characters"
#: internal_sku 含内部空白。
_REASON_KEY_WHITESPACE: str = "whitespace"
#: SKU 未开户（账本无余额行）—— 来源无可用库存事实，fail-closed。
_REASON_LEDGER_NOT_OPEN: str = "ledger_not_open"
#: 仓库返回形状违约（坏类型/归属漂移/重复行）。
_REASON_STORE_INVALID: str = "store_invalid"
#: 仓库调用抛出非稳定异常（原异常经 __cause__ 保留给受控日志）。
_REASON_DEPENDENCY_FAILURE: str = "dependency_failure"

#: 固定公开 message（静态文本；不回显 sku/路径/数值/底层异常正文）。
_MSG_DEPENDENCY_INVALID: str = (
    "the channel availability adapter requires a conforming inventory dependency"
)
_MSG_SKU_INVALID_TYPE: str = "internal_sku must be a string"
_MSG_SKU_EMPTY: str = "internal_sku must not be empty"
_MSG_SKU_CONTROL: str = "internal_sku must not contain control characters"
_MSG_SKU_WHITESPACE: str = "internal_sku must not contain whitespace"
_MSG_LEDGER_NOT_OPEN: str = (
    "the sku inventory ledger is not open; its availability is unknown"
)
_MSG_STORE_INVALID: str = "the inventory dependency returned an invalid result"
_MSG_DEPENDENCY_FAILURE: str = "the inventory dependency failed"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含固定 field + reason，不回显值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（漂移/存储违约；details 只含固定 field + reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _clean_key(value: object, *, field: str = "internal_sku") -> str:
    """清洗必填 internal_sku（不解析；失败只给 field + 稳定 reason）。

    规则与 ``application.inventory`` 合同及 SQLite Repository 键清洗语义一致：
    必须是非空字符串、去首尾空白后非空、不含控制字符、不含内部空白。失败抛
    ``InvalidArgumentError``（reason 稳定，不回显输入值）。
    """
    if not isinstance(value, str):
        raise _invalid(field, _REASON_KEY_INVALID_TYPE, _MSG_SKU_INVALID_TYPE)
    cleaned = value.strip()
    if not cleaned:
        raise _invalid(field, _REASON_KEY_EMPTY, _MSG_SKU_EMPTY)
    for ch in cleaned:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise _invalid(field, _REASON_KEY_CONTROL, _MSG_SKU_CONTROL)
        if ch.isspace():
            raise _invalid(field, _REASON_KEY_WHITESPACE, _MSG_SKU_WHITESPACE)
    return cleaned


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入形状校验（runtime_checkable Repository Protocol；稳定错误）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)


class InventoryAvailabilityAdapter:
    """``InventoryAvailabilityPort`` 的生产只读适配器（账本余额 + 全部渠道占用）。

    构造依赖两个既有 Repository（keyword-only，构造期做 runtime_checkable Protocol
    形状校验）：

    - ``ledger``：``InventoryLedgerRepository`` —— 本适配器只读其 ``get_balance``
      （SKU 余额缓存；**未开户 = None，绝不伪装成 0**）。
    - ``allocations``：``ChannelAllocationRepository`` —— 本适配器只读其
      ``get_allocations``（该 SKU 全部渠道占用行：confirmed + UNKNOWN 暴露）。
    - ``now``：可选时钟（返回 tz-aware datetime 的零参可调用）；默认 ``utc_now``。
      每次 ``check_available_units`` 恰读取一次，作为结果 ``checked_at``。

    ``check_available_units(internal_sku)`` 是只读查询：清洗键 → 读余额（None →
    ``NotFoundError``）→ 读全部占用行并核验 → 交给既有 ``derive_availability_snapshot``
    推导 → 返回冻结 ``InventoryAvailability``（``available_base_units`` 精确等于
    推导结果的 ``remaining_publishable``）。同一实例无状态、确定性；只读不修改
    库存或分配状态。
    """

    __slots__ = ("_ledger", "_allocations", "_clock")

    def __init__(
        self,
        *,
        ledger: InventoryLedgerRepository,
        allocations: ChannelAllocationRepository,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        _require_dependency(ledger, InventoryLedgerRepository, "ledger")
        _require_dependency(allocations, ChannelAllocationRepository, "allocations")
        if now is not None and not callable(now):
            raise _invalid(
                "now", _REASON_DEPENDENCY_INVALID,
                "the availability clock must be callable",
            )
        self._ledger = ledger
        self._allocations = allocations
        self._clock = now if now is not None else utc_now

    # ------------------------------------------------------------ 入口

    def check_available_units(self, internal_sku: str) -> InventoryAvailability:
        """返回指定 ``internal_sku`` 当前可分配基础件数（只读查询）。

        - SKU 键形态非法 → ``InvalidArgumentError``（先于任何 Repository 调用）。
        - SKU **未开户**（账本无余额行）→ ``NotFoundError``（reason
          ``ledger_not_open``）：可用性未知，fail-closed，**绝不伪装成 0**。
        - 其余任何依赖违约/漂移/失败 → 稳定 ``CommerceOpsError``（不回显值/路径）。
        - 成功：``available_base_units`` = ``derive_availability_snapshot`` 的
          ``remaining_publishable``（confirmed + UNKNOWN 全部扣除；超额归零）。
        """
        sku = _clean_key(internal_sku, field="internal_sku")
        checked_at = self._clock()
        balance = self._read_balance(sku)
        rows = self._read_rows(sku)
        snapshot = derive_availability_snapshot(sku, balance.on_hand, rows)
        return InventoryAvailability(
            internal_sku=sku,
            available_base_units=snapshot.remaining_publishable,
            checked_at=checked_at,
        )

    # ------------------------------------------------------------ 读取链路

    def _read_balance(self, sku: str) -> InventoryBalance:
        """读取并核验该 SKU 的余额缓存（只读；未开户 fail-closed）。

        ``get_balance`` 返回 None（SKU 未开户，无可用库存事实）→ ``NotFoundError``
        （reason ``ledger_not_open``，不回显 SKU）；返回类型违约或余额归属与请求
        SKU 漂移 → 稳定 ``InvalidStateError``（reason ``store_invalid``），绝不把
        其它 SKU 的余额当作本 SKU 可用性继续推导。
        """
        value = self._call(self._ledger.get_balance, sku, field="ledger")
        if value is None:
            raise NotFoundError(
                _MSG_LEDGER_NOT_OPEN,
                details={"field": "internal_sku", "reason": _REASON_LEDGER_NOT_OPEN},
            )
        if not isinstance(value, InventoryBalance):
            raise _state("ledger", _REASON_STORE_INVALID, _MSG_STORE_INVALID)
        if value.internal_sku != sku:
            raise _state("ledger", _REASON_STORE_INVALID, _MSG_STORE_INVALID)
        return value

    def _read_rows(self, sku: str) -> tuple[ChannelAllocation, ...]:
        """读取并核验该 SKU 的全部渠道占用行（只读；允许空序列）。

        行集合必须是非空文本以外的 Sequence；每一行必须是 ``ChannelAllocation``、
        归属本 SKU、且同一渠道至多一行（身份唯一）。任何违约 → 稳定
        ``InvalidStateError``（reason ``store_invalid``），不回显值。
        """
        value = self._call(self._allocations.get_allocations, sku, field="allocations")
        if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
            raise _state("allocations", _REASON_STORE_INVALID, _MSG_STORE_INVALID)
        rows = tuple(value)
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, ChannelAllocation):
                raise _state("allocations", _REASON_STORE_INVALID, _MSG_STORE_INVALID)
            if row.internal_sku != sku:
                raise _state("allocations", _REASON_STORE_INVALID, _MSG_STORE_INVALID)
            if row.channel_account_key in seen:
                raise _state("allocations", _REASON_STORE_INVALID, _MSG_STORE_INVALID)
            seen.add(row.channel_account_key)
        return rows

    @staticmethod
    def _call(fn: Any, *args: object, field: str) -> Any:
        """依赖调用包装：既有稳定 ``CommerceOpsError`` 原样透传（公开面已脱敏）。

        其余任何异常（含 sqlite/IO 等可能携带路径或底层正文的原始错误）一律转为
        固定稳定 ``InvalidStateError``（details 只含 field + reason），原异常保留为
        ``__cause__`` 供受控日志；绝不把非稳定异常或其正文泄漏给调用方。
        """
        try:
            return fn(*args)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise _state(field, _REASON_DEPENDENCY_FAILURE, _MSG_DEPENDENCY_FAILURE) from exc


__all__ = ["InventoryAvailabilityAdapter"]
