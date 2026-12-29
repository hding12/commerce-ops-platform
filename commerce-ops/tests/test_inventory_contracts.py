"""历史流水、余额及成本合同。"""

from __future__ import annotations

import datetime as dt
import importlib
import sys
from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from enum import StrEnum

import pytest

import commerce_ops.application.inventory as inventory
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError
from commerce_ops.application.inventory import (
    Currency,
    InventoryBalance,
    InventoryLedgerRepository,
    InventoryMovement,
    MovementType,
    PurchaseCostRecord,
    PurchaseCostRepository,
    validate_balance_transition,
)

_SKU_A = "CAL-0001-STD"
_SKU_B = "CAL-0001-DEP-ROJ-42"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _movement(**overrides: object) -> InventoryMovement:
    defaults: dict[str, object] = {
        "movement_id": "mv-0001",
        "operation_id": "op-0001",
        "internal_sku": _SKU_A,
        "movement_type": MovementType.RECEIPT,
        "quantity_delta": 10,
        "resulting_balance": 10,
        "reason": "入库收货 GRN-1",
        "actor_id": "alice",
        "idempotency_key": "idem-op-0001",
        "occurred_at": _at(0),
        "reference_type": None,
        "reference_id": None,
    }
    defaults.update(overrides)
    return InventoryMovement(**defaults)  # type: ignore[arg-type]


def _balance(sku: str = _SKU_A, on_hand: int = 10, revision: int = 1, updated_at: dt.datetime | None = None) -> InventoryBalance:
    return InventoryBalance(
        internal_sku=sku,
        on_hand=on_hand,
        revision=revision,
        updated_at=_at(0) if updated_at is None else updated_at,
    )


def test_movement_type_frozen_to_six_enabled_values() -> None:
    assert isinstance(MovementType, type) and issubclass(MovementType, StrEnum)
    assert [member.value for member in MovementType] == [
        "initial",
        "receipt",
        "manual_adjustment",
        "stocktake_adjustment",
        "sku_reclassify_out",
        "sku_reclassify_in",
    ]


def test_future_movement_types_are_not_enabled_and_parse_rejects_unknown() -> None:
    # 未来销售/退货/渠道占用类型本版不启用（扩展边界，须 Codex 审核后追加）。
    for token in ("sale_out", "sale_return", "return_in", "channel_reservation"):
        assert not hasattr(MovementType, token.upper())
        with pytest.raises(InvalidArgumentError):
            MovementType.parse(token)
    with pytest.raises(InvalidArgumentError) as excinfo:
        MovementType.parse("not-a-type value")
    assert excinfo.value.details == {"field": "movement_type", "reason": "invalid_movement_type"}
    with pytest.raises(InvalidArgumentError) as excinfo:
        MovementType.parse(123)  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] == "invalid_type"


def test_movement_type_parse_accepts_member_and_exact_value_string() -> None:
    assert MovementType.parse(MovementType.RECEIPT) is MovementType.RECEIPT
    assert MovementType.parse("receipt") is MovementType.RECEIPT


def test_machine_token_parse_rejects_surrounding_whitespace() -> None:
    # 稳定机器 token 必须**精确匹配**：parse 不 trim、不静默去首尾空白。
    for token in (" receipt ", "receipt ", " receipt"):
        with pytest.raises(InvalidArgumentError) as excinfo:
            MovementType.parse(token)
        assert excinfo.value.details == {
            "field": "movement_type",
            "reason": "invalid_movement_type",
        }
    for token in (" CLP ", "CLP ", " CLP"):
        with pytest.raises(InvalidArgumentError) as excinfo:
            Currency.parse(token)
        assert excinfo.value.details == {"field": "currency", "reason": "unsupported_currency"}


def test_currency_only_clp_in_first_release() -> None:
    assert {member.value for member in Currency} == {"CLP"}
    assert Currency.parse(Currency.CLP) is Currency.CLP
    assert Currency.parse("CLP") is Currency.CLP
    for token in ("USD", "EUR", "clp", " CLPx", " CLP ", "CLP ", "pesos"):
        with pytest.raises(InvalidArgumentError) as excinfo:
            Currency.parse(token)
        assert excinfo.value.details == {"field": "currency", "reason": "unsupported_currency"}
    with pytest.raises(InvalidArgumentError):
        Currency.parse(None)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 采购成本：CLP 正整数；0/负数/bool 拒绝；缺失成本 = None/无记录（非 0）
# --------------------------------------------------------------------------


def _cost(**overrides: object) -> PurchaseCostRecord:
    defaults: dict[str, object] = {
        "cost_record_id": "cost-0001",
        "internal_sku": _SKU_A,
        "amount": 4500,
        "currency": Currency.CLP,
        "effective_at": _at(0),
        "recorded_by": "alice",
        "reason": "采购收货成本 GRN-1",
        "created_at": _at(1),
        "receipt_reference": "GRN-1",
        "set_as_current": True,
    }
    defaults.update(overrides)
    return PurchaseCostRecord(**defaults)  # type: ignore[arg-type]


def test_cost_record_accepts_positive_clp_integer_amount() -> None:
    record = _cost(amount=1)
    assert record.amount == 1
    record = _cost(amount=4500, set_as_current=False)
    assert record.set_as_current is False
    assert record.receipt_reference == "GRN-1"
    record = _cost(receipt_reference=None)
    assert record.receipt_reference is None


@pytest.mark.parametrize("amount", [0, -1, -4500])
def test_cost_record_rejects_zero_and_negative_amount(amount: int) -> None:
    # amount 必须为正整数：0/负数一律拒绝——缺失成本不可能用 0 表达。
    with pytest.raises(InvalidArgumentError) as excinfo:
        _cost(amount=amount)
    assert excinfo.value.details["reason"] == "out_of_range"


@pytest.mark.parametrize("amount", [True, False, 4500.0, "4500", None])
def test_cost_record_rejects_bool_and_non_integer_amount(amount: object) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _cost(amount=amount)  # type: ignore[arg-type]
    assert excinfo.value.details == {"field": "amount", "reason": "invalid_type"}
    assert "4500" not in str(excinfo.value)


def test_cost_record_currency_rejects_non_clp_without_echoing_value() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _cost(currency="USD")  # type: ignore[arg-type]
    assert excinfo.value.details == {"field": "currency", "reason": "unsupported_currency"}
    assert "USD" not in str(excinfo.value)
    assert "USD" not in repr(excinfo.value)


def test_missing_cost_is_none_not_zero() -> None:
    # 构造层拒绝 0/负数 → “无成本”只能由 None/无记录表达，绝不会与 0 混淆。
    with pytest.raises(InvalidArgumentError):
        _cost(amount=0)
    # 记录字段 amount 无默认值（不存在 0 哨兵）。
    import dataclasses

    fields = {f.name: f for f in dataclasses.fields(PurchaseCostRecord)}
    assert fields["amount"].default is dataclasses.MISSING
    # Repository.current 无记录返回 None（见 test_purchase_cost_repository_protocol）。
    assert _EmptyCostRepository().current(_SKU_A) is None


@pytest.mark.parametrize("flag", [1, 0, "true", None])
def test_cost_record_set_as_current_requires_real_bool(flag: object) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _cost(set_as_current=flag)  # type: ignore[arg-type]
    assert excinfo.value.details == {"field": "set_as_current", "reason": "invalid_type"}


# --------------------------------------------------------------------------
# 库存身份：不透明 internal_sku；空白/控制字符/bool 冒充整数拒绝；不回显
# --------------------------------------------------------------------------


def test_identity_tokens_reject_whitespace_control_and_empty_without_echo() -> None:
    for kwargs in (
        {"internal_sku": ""},
        {"internal_sku": "   "},
        {"internal_sku": "CAL 0001"},  # 内部空白
        {"internal_sku": "CAL\u0000-0001-STD"},  # 控制字符
    ):
        with pytest.raises(InvalidArgumentError) as excinfo:
            _movement(**kwargs)  # type: ignore[arg-type]
        details = excinfo.value.details
        assert details["field"] == "internal_sku"
        assert details["reason"] in {"empty", "whitespace", "control_characters"}
        for token in ("CAL 0001", "CAL\u0000-0001-STD"):
            assert token not in str(excinfo.value)
            assert token not in repr(excinfo.value)


def test_internal_sku_is_opaque_key_not_parsed() -> None:
    # SKU 只做不透明键清洗：任何非空无空白无控制字符的 token 都可用；
    # 本模块没有任何解析/结构推导逻辑可测——通过模块无 parse 导出确认边界。
    movement = _movement(internal_sku="ANY-VENDOR-CODE-123", quantity_delta=5, resulting_balance=5)
    assert movement.internal_sku == "ANY-VENDOR-CODE-123"
    assert not any(hasattr(inventory, name) for name in ("parse_sku", "derive_from_sku"))


@pytest.mark.parametrize("value", [True, False])
def test_movement_delta_and_resulting_reject_bool_impersonating_int(value: bool) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(quantity_delta=value)  # type: ignore[arg-type]
    assert excinfo.value.details == {"field": "quantity_delta", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(resulting_balance=value)  # type: ignore[arg-type]
    assert excinfo.value.details == {"field": "resulting_balance", "reason": "invalid_type"}


# --------------------------------------------------------------------------
# InventoryMovement 静态规则（类型方向 / 非负余额 / 清洗）
# --------------------------------------------------------------------------


def test_initial_movement_must_open_at_zero() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(movement_type=MovementType.INITIAL, quantity_delta=5, resulting_balance=5)
    assert excinfo.value.details["reason"] == "initial_requires_zero_delta"
    with pytest.raises(InvalidArgumentError):
        _movement(movement_type=MovementType.INITIAL, quantity_delta=0, resulting_balance=7)
    opening = _movement(
        movement_type=MovementType.INITIAL, quantity_delta=0, resulting_balance=0, movement_id="mv-init"
    )
    assert opening.resulting_balance == 0


def test_receipt_requires_positive_delta() -> None:
    for delta in (0, -3):
        with pytest.raises(InvalidArgumentError) as excinfo:
            _movement(movement_type=MovementType.RECEIPT, quantity_delta=delta, resulting_balance=10)
        assert excinfo.value.details["reason"] == "receipt_requires_positive_delta"
    assert _movement(movement_type=MovementType.RECEIPT, quantity_delta=3, resulting_balance=13).quantity_delta == 3


def test_manual_adjustment_requires_nonzero_delta() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(movement_type=MovementType.MANUAL_ADJUSTMENT, quantity_delta=0, resulting_balance=10)
    assert excinfo.value.details["reason"] == "manual_adjustment_requires_nonzero_delta"


def test_reclassify_movements_have_strict_direction() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(movement_type=MovementType.SKU_RECLASSIFY_OUT, quantity_delta=3, resulting_balance=10)
    assert excinfo.value.details["reason"] == "reclassify_out_requires_negative_delta"
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(movement_type=MovementType.SKU_RECLASSIFY_IN, quantity_delta=-3, resulting_balance=2)
    assert excinfo.value.details["reason"] == "reclassify_in_requires_positive_delta"


def test_negative_resulting_balance_cannot_be_recorded() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(movement_type=MovementType.MANUAL_ADJUSTMENT, quantity_delta=-20, resulting_balance=-10)
    assert excinfo.value.details == {"field": "resulting_balance", "reason": "out_of_range"}


def test_stocktake_delta_may_be_zero_when_count_confirms_balance() -> None:
    movement = _movement(
        movement_type=MovementType.STOCKTAKE_ADJUSTMENT, quantity_delta=0, resulting_balance=10
    )
    assert movement.quantity_delta == 0


def test_reason_is_required_and_cleaned() -> None:
    for reason in (None, "", "   ", "入库\n凭证"):
        with pytest.raises(InvalidArgumentError):
            _movement(reason=reason)  # type: ignore[arg-type]


def test_reference_pair_requires_both_or_neither() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(reference_type=None, reference_id="GRN-1")
    assert excinfo.value.details["reason"] == "reference_pair_required"
    with pytest.raises(InvalidArgumentError) as excinfo:
        _movement(reference_type="Bad Type", reference_id="GRN-1")
    assert excinfo.value.details["reason"] in {"whitespace", "invalid_reference_type"}
    movement = _movement(reference_type="goods.receipt", reference_id="GRN-1")
    assert movement.reference_type == "goods.receipt"
    assert movement.reference_id == "GRN-1"


# --------------------------------------------------------------------------
# 余额迁移：前后余额公式 / INITIAL 开户 / 前余额 / 非负（validate_balance_transition）
# --------------------------------------------------------------------------


def test_transition_valid_initial_from_no_balance_to_zero() -> None:
    validate_balance_transition(MovementType.INITIAL, None, 0, 0)
    # 显式返回 None，不产生任何值。
    assert validate_balance_transition(MovementType.INITIAL, None, 0, 0) is None


def test_transition_initial_requires_no_prior_balance() -> None:
    with pytest.raises(InvalidStateError) as excinfo:
        validate_balance_transition(MovementType.INITIAL, 0, 0, 0)
    assert excinfo.value.details == {
        "field": "movement_type",
        "reason": "initial_requires_no_prior",
    }


def test_transition_initial_must_open_at_zero() -> None:
    with pytest.raises(InvalidStateError) as excinfo:
        validate_balance_transition(MovementType.INITIAL, None, 5, 5)
    assert excinfo.value.details["reason"] == "initial_must_open_at_zero"


def test_transition_ordinary_change_requires_prior_balance() -> None:
    # 未开户 SKU 必须先 INITIAL；普通变化（含重分类入）不得从无余额开始。
    for movement_type in (
        MovementType.RECEIPT,
        MovementType.MANUAL_ADJUSTMENT,
        MovementType.STOCKTAKE_ADJUSTMENT,
        MovementType.SKU_RECLASSIFY_OUT,
        MovementType.SKU_RECLASSIFY_IN,
    ):
        with pytest.raises(InvalidStateError) as excinfo:
            validate_balance_transition(movement_type, None, 0, 0)
        assert excinfo.value.details == {
            "field": "prior_on_hand",
            "reason": "prior_balance_required",
        }


def test_transition_balance_formula() -> None:
    validate_balance_transition(MovementType.RECEIPT, 0, 10, 10)
    validate_balance_transition(MovementType.RECEIPT, 5, 3, 8)
    validate_balance_transition(MovementType.MANUAL_ADJUSTMENT, 10, -4, 6)
    with pytest.raises(InvalidStateError) as excinfo:
        validate_balance_transition(MovementType.RECEIPT, 5, 3, 7)  # 5+3 != 7
    assert excinfo.value.details == {
        "field": "resulting_balance",
        "reason": "balance_formula_mismatch",
    }


def test_transition_ordinary_change_must_not_drive_balance_negative() -> None:
    # 普通变化不得产生负库存：前 3 减 5 → 结果 -2 → 拒绝。
    with pytest.raises(InvalidStateError) as excinfo:
        validate_balance_transition(MovementType.MANUAL_ADJUSTMENT, 3, -5, -2)
    assert excinfo.value.details == {
        "field": "resulting_balance",
        "reason": "negative_balance",
    }


def test_transition_rejects_bool_impersonating_numbers() -> None:
    with pytest.raises(InvalidArgumentError):
        validate_balance_transition(MovementType.RECEIPT, True, 1, 2)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        validate_balance_transition(MovementType.RECEIPT, 1, True, 2)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        validate_balance_transition(MovementType.RECEIPT, 1, 1, True)  # type: ignore[arg-type]


def test_transition_manual_adjustment_zero_delta_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        validate_balance_transition(MovementType.MANUAL_ADJUSTMENT, 10, 0, 10)
    assert excinfo.value.details["reason"] == "manual_adjustment_requires_nonzero_delta"


# --------------------------------------------------------------------------
# InventoryBalance：非负缓存、revision 正整数、与流水的关系表达
# --------------------------------------------------------------------------


def test_balance_rejects_negative_on_hand_and_bool() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _balance(on_hand=-1)
    assert excinfo.value.details["reason"] == "out_of_range"
    with pytest.raises(InvalidArgumentError):
        _balance(on_hand=True)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _balance(revision=True)  # type: ignore[arg-type]


def test_balance_revision_must_be_positive() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _balance(revision=0)
    assert excinfo.value.details["reason"] == "out_of_range"
    assert _balance(revision=1).revision == 1


def test_balance_cache_documents_ledger_authority_relationship() -> None:
    # 合同注释明确：流水是权威事实、余额是可重算缓存（防契约漂移的回归锚点）。
    from commerce_ops.application.inventory import contracts as contracts_module

    movement_doc = contracts_module.InventoryMovement.__doc__ or ""
    balance_doc = contracts_module.InventoryBalance.__doc__ or ""
    assert "流水" in movement_doc and "权威事实" in movement_doc
    assert "缓存" in balance_doc and "重算" in balance_doc and "权威事实" in balance_doc


# --------------------------------------------------------------------------
def test_idempotency_key_identity_cleaning_and_replay_identity() -> None:
    # 幂等键清洗：空白/控制字符/空一律拒绝；键值不回显。
    for key in ("", "  ", "idem key", "idem\u0001key", None):
        with pytest.raises(InvalidArgumentError) as excinfo:
            _movement(idempotency_key=key)  # type: ignore[arg-type]
        assert excinfo.value.details["field"] == "idempotency_key"
        assert "idem key" not in str(excinfo.value)

# --------------------------------------------------------------------------
# 时间必须带时区
# --------------------------------------------------------------------------


@pytest.mark.parametrize("attr", ["occurred_at", "updated_at", "effective_at", "created_at"])
def test_datetimes_must_be_timezone_aware(attr: str) -> None:
    naive = dt.datetime(2026, 1, 1, 0, 0, 0)
    if attr == "occurred_at":
        factory = lambda: _movement(occurred_at=naive)  # noqa: E731
    elif attr == "updated_at":
        factory = lambda: _balance(updated_at=naive)  # noqa: E731
    elif attr == "effective_at":
        factory = lambda: _cost(effective_at=naive)  # noqa: E731
    else:
        factory = lambda: _cost(created_at=naive)  # noqa: E731
    with pytest.raises(ValueError):
        factory()
    # 非 datetime / None 输入 → InvalidArgumentError（not_a_datetime）
    with pytest.raises(InvalidArgumentError):
        _movement(occurred_at="2026-01-01T00:00:00Z")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _movement(occurred_at=None)  # type: ignore[arg-type]


def test_aware_datetimes_accepted_and_preserved() -> None:
    # +03:00 的 03:00 与 UTC 的 00:00 是同一时刻（绝对时刻相等）。
    aware = dt.datetime(2026, 1, 1, 3, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=3)))
    movement = _movement(occurred_at=aware)
    assert movement.occurred_at == aware
    assert _movement(occurred_at=_at(0)).occurred_at == aware.astimezone(dt.timezone.utc)


# --------------------------------------------------------------------------
# 不可变性（frozen + slots）
# --------------------------------------------------------------------------


def test_movement_is_frozen_with_slots() -> None:
    movement = _movement()
    assert not hasattr(movement, "__dict__")
    with pytest.raises(FrozenInstanceError):
        movement.resulting_balance = 99  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        movement.internal_sku = "other"  # type: ignore[misc]
    assert movement.resulting_balance == 10


def test_balance_and_cost_record_are_frozen() -> None:
    balance = _balance()
    with pytest.raises(FrozenInstanceError):
        balance.on_hand = 0  # type: ignore[misc]
    record = _cost()
    with pytest.raises(FrozenInstanceError):
        record.amount = 1  # type: ignore[misc]


# --------------------------------------------------------------------------
# Repository Port：runtime_checkable 窄面结构
# --------------------------------------------------------------------------


class _FullLedgerRepository:
    """实现 InventoryLedgerRepository 全部方法的桩（仅结构演示）。"""

    def get_balance(self, internal_sku: str) -> InventoryBalance | None:
        return None

    def get_balances(self, internal_skus: Sequence[str]) -> Sequence[InventoryBalance | None]:
        return []

    def list_movements(self, internal_sku: str, *, limit: int | None = None) -> Sequence[InventoryMovement]:
        return []

    def list_movements_by_operation(self, operation_id: str) -> Sequence[InventoryMovement]:
        return []

    def list_movements_by_idempotency_key(self, idempotency_key: str) -> Sequence[InventoryMovement]:
        return []

class _EmptyCostRepository:
    """无任何实现语义的成本仓库桩：current 无记录返回 None（缺失成本）。"""

    def append(self, record: PurchaseCostRecord) -> PurchaseCostRecord:
        return record

    def current(self, internal_sku: str) -> PurchaseCostRecord | None:
        return None

    def list(self, internal_sku: str, *, limit: int | None = None) -> Sequence[PurchaseCostRecord]:
        return []


def test_ledger_repository_runtime_checkable() -> None:
    assert isinstance(_FullLedgerRepository(), InventoryLedgerRepository)
    # 缺少任一必需方法 → runtime check 失败。
    assert not isinstance(object(), InventoryLedgerRepository)


def test_ledger_repository_port_does_not_expose_mutation_methods() -> None:
    # Port 只暴露窄最小面：读取 + 三类原子提交；无 update/delete/overwrite。
    public_methods = {
        name for name in dir(InventoryLedgerRepository) if not name.startswith("_")
    }
    assert {"get_balance","get_balances","list_movements","list_movements_by_operation","list_movements_by_idempotency_key"} == public_methods
    assert not public_methods & {"update", "delete", "overwrite", "parse"}


def test_purchase_cost_repository_runtime_checkable_and_none_for_missing() -> None:
    assert isinstance(_EmptyCostRepository(), PurchaseCostRepository)
    assert not isinstance(object(), PurchaseCostRepository)
    # 缺失成本由 None/无记录表示而非 0。
    assert _EmptyCostRepository().current(_SKU_A) is None
    public_methods = {name for name in dir(PurchaseCostRepository) if not name.startswith("_")}
    assert {"append", "current", "list"} <= public_methods
    assert not public_methods & {"update", "delete", "overwrite"}


class _ReferenceCostRepository:
    """按 PurchaseCostRepository 冻结语义的最小内存参考实现（**仅测试双**，非产品实现）。

    行不可变：``append`` 只追加、从不改写/删除；``current`` 对全部显式标记
    ``set_as_current=True`` 的行取 ``(created_at DESC, cost_record_id DESC)`` 最新的
    一条（确定性推导，不修改任何既有行，也不维护“同时最多一条 current”的行级约束）。
    """

    def __init__(self) -> None:
        self._rows: dict[str, PurchaseCostRecord] = {}

    def append(self, record: PurchaseCostRecord) -> PurchaseCostRecord:
        existing = self._rows.get(record.cost_record_id)
        if existing is not None:
            if existing != record:
                raise ConflictError("a different record with this cost_record_id already exists")
            return existing
        self._rows[record.cost_record_id] = record
        return record

    def current(self, internal_sku: str) -> PurchaseCostRecord | None:
        flagged = [
            row
            for row in self._rows.values()
            if row.internal_sku == internal_sku and row.set_as_current
        ]
        if not flagged:
            return None
        return max(flagged, key=lambda row: (row.created_at, row.cost_record_id))

    def list(self, internal_sku: str, *, limit: int | None = None) -> Sequence[PurchaseCostRecord]:
        rows = [row for row in self._rows.values() if row.internal_sku == internal_sku]
        rows.sort(key=lambda row: (row.created_at, row.cost_record_id), reverse=True)
        return rows if limit is None else rows[:limit]


def test_cost_repository_current_is_latest_flagged_row_without_mutating_history() -> None:
    repo = _ReferenceCostRepository()
    assert isinstance(repo, PurchaseCostRepository)
    assert repo.current(_SKU_A) is None  # 没有任何标记记录 → 缺失成本 = None
    older = _cost(cost_record_id="cost-1", amount=1000, created_at=_at(1), set_as_current=True)
    repo.append(older)
    assert repo.current(_SKU_A) == older
    # 未标记为 current 的行不影响 current。
    unmarked = _cost(cost_record_id="cost-2", amount=2000, created_at=_at(2), set_as_current=False)
    repo.append(unmarked)
    assert repo.current(_SKU_A) == older
    # 更新的标记行成为 current；旧标记行**保持原样**（含 True 标记，历史不可变）。
    newer = _cost(cost_record_id="cost-3", amount=3000, created_at=_at(3), set_as_current=True)
    repo.append(newer)
    assert repo.current(_SKU_A) == newer
    history = repo.list(_SKU_A)
    assert [row.cost_record_id for row in history] == ["cost-3", "cost-2", "cost-1"]
    flags = {row.cost_record_id: row.set_as_current for row in history}
    assert flags == {"cost-1": True, "cost-2": False, "cost-3": True}  # 无任何行被改写


def test_cost_repository_current_tie_break_is_created_at_then_cost_record_id_desc() -> None:
    repo = _ReferenceCostRepository()
    # 同 created_at：cost_record_id 降序打破平局（与 list 排序一致）。
    repo.append(_cost(cost_record_id="cost-a", amount=1000, created_at=_at(5), set_as_current=True))
    repo.append(_cost(cost_record_id="cost-b", amount=2000, created_at=_at(5), set_as_current=True))
    assert repo.current(_SKU_A).cost_record_id == "cost-b"
    # created_at 更晚者优先于 cost_record_id 更大的旧行。
    repo.append(_cost(cost_record_id="cost-c", amount=1500, created_at=_at(6), set_as_current=True))
    assert repo.current(_SKU_A).cost_record_id == "cost-c"


def test_cost_repository_append_is_append_only_and_idempotent() -> None:
    repo = _ReferenceCostRepository()
    record = _cost(cost_record_id="cost-1", amount=4500)
    assert repo.append(record) is record
    assert repo.append(record) is record  # 同 cost_record_id 同内容：幂等重放
    assert len(repo.list(_SKU_A)) == 1
    with pytest.raises(ConflictError):
        repo.append(_cost(cost_record_id="cost-1", amount=9999))  # 同 id 不同内容
    assert repo.current(_SKU_A).amount == 4500  # 原行未被改写
    assert len(repo.list(_SKU_A)) == 1


# --------------------------------------------------------------------------
# 公共面与依赖边界
# --------------------------------------------------------------------------


def test_inventory_public_surface_is_explicit_and_narrow() -> None:
    expected = {
        "MovementType",
        "Currency",
        "InventoryMovement",
        "InventoryBalance",
        "validate_balance_transition",
        "PurchaseCostRecord",
        "InventoryLedgerRepository",
        "PurchaseCostRepository",
    }
    assert set(inventory.__all__) == expected
    for symbol in expected:
        assert hasattr(inventory, symbol)
    assert not any(name.startswith("_") for name in inventory.__all__)


def test_inventory_contracts_import_without_third_party_dependencies() -> None:
    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.inventory")
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []
