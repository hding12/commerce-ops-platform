"""历史账本查询、流水一致性校验与采购成本合同。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import InvalidArgumentError, InvalidStateError
from commerce_ops.application.contracts.dto import ensure_aware_datetime

# --------------------------------------------------------------------------
# 稳定 token / 清洗规则（与 contracts._tokens、audit.contracts 语义一致，
# 本模块有意复制，避免跨包私有耦合；错误不回显输入值）
# --------------------------------------------------------------------------

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
# 参考类型：小写字母开头，点分/下划线/连字符机器 token（如 ``goods.receipt``）。
_REFERENCE_TYPE_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")

# reason 自由文本最大长度（与 contracts._tokens 一致）。
_MAX_REASON_LENGTH = 2000

# 已知但**首版未启用**的未来 MovementType 值（销售/退货/渠道占用等扩展边界）。
# 仅作文档/审查锚点，不得作为成员使用；解析层对任何非成员一律拒绝。
_FUTURE_MOVEMENT_TYPE_TOKENS = frozenset(
    {"sale_out", "sale_return", "return_in", "channel_reservation"}
)


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _clean_identity_token(value: object, *, field: str) -> str:
    """身份/键 token（movement_id/operation_id/internal_sku/actor_id/幂等键…）。

    要求非空、无首尾空白、无内部空白、无控制字符；失败抛 ``InvalidArgumentError``
    （reason 稳定，不回显输入值）。``internal_sku`` 经本规则清洗后当不透明键使用。
    """
    if not isinstance(value, str):
        raise _invalid(field, "not_a_string", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _CONTROL_RE.search(cleaned) is not None:
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    if _WHITESPACE_RE.search(cleaned) is not None:
        raise _invalid(field, "whitespace", f"{field} must not contain whitespace")
    return cleaned


def _clean_optional_identity_token(value: object, *, field: str) -> str | None:
    """可选身份/键 token：None 或空白 -> None；非 None 时按必填规则清洗。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(field, "not_a_string", f"{field} must be a string or None")
    cleaned = value.strip()
    if not cleaned:
        return None
    return _clean_identity_token(cleaned, field=field)


def _clean_required_reason(value: object, *, field: str = "reason") -> str:
    """必填原因自由文本：非空、允许内部空格、拒绝控制字符、限制长度。"""
    if not isinstance(value, str):
        raise _invalid(field, "not_a_string", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _CONTROL_RE.search(cleaned) is not None:
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    if len(cleaned) > _MAX_REASON_LENGTH:
        raise _invalid(field, "too_long", f"{field} must not exceed {_MAX_REASON_LENGTH} characters")
    return cleaned


def _clean_reference_type(value: object) -> str | None:
    """可选参考类型：机器 token（小写开头，点分/下划线/连字符）。"""
    cleaned = _clean_optional_identity_token(value, field="reference_type")
    if cleaned is None:
        return None
    if _REFERENCE_TYPE_RE.fullmatch(cleaned) is None:
        raise _invalid(
            "reference_type",
            "invalid_reference_type",
            "reference_type must be a lowercase machine token",
        )
    return cleaned


def _clean_reference_pair(reference_type: object, reference_id: object) -> tuple[str | None, str | None]:
    """参考来源二元组：全无或全有（``reference_type``/``reference_id`` 成对出现）。"""
    ref_type = _clean_reference_type(reference_type)
    ref_id = _clean_optional_identity_token(reference_id, field="reference_id")
    if (ref_type is None) != (ref_id is None):
        raise _invalid(
            "reference_id",
            "reference_pair_required",
            "reference_type and reference_id must be provided together or both absent",
        )
    return ref_type, ref_id


def _normalize_datetime(value: object, *, field: str) -> datetime:
    """必填 timezone-aware datetime（构造器不调用 ``utc_now()`` 补默认值）。

    非 datetime 抛 ``InvalidArgumentError``；naive datetime 抛 ``ValueError``
    （与 ``contracts.dto.ensure_aware_datetime`` 语义一致，属编程错误）。
    """
    if not isinstance(value, datetime):
        raise _invalid(field, "not_a_datetime", f"{field} must be a datetime")
    ensure_aware_datetime(value, field=field)
    return value


def _require_int(value: object, *, field: str, minimum: int | None = None) -> int:
    """整数归一化：拒绝 bool（bool 冒充整数）、拒绝非 int；可设下限。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, "invalid_type", f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise _invalid(field, "out_of_range", f"{field} must be >= {minimum}")
    return value


def _normalize_bool(value: object, *, field: str) -> bool:
    """bool 标记：只接受真正的 bool，拒绝 1/0/字符串/None 等。"""
    if not isinstance(value, bool):
        raise _invalid(field, "invalid_type", f"{field} must be a bool")
    return value


# --------------------------------------------------------------------------
# 固定枚举 token（只增不改；首版只启用下列成员）
# --------------------------------------------------------------------------


class MovementType(StrEnum):
    """库存流水类型（稳定机器 token，只增不改；新增须 Codex 审核）。

    首版启用的成员：

    - ``initial``：账本开户。仅允许从「无余额」把 SKU 开启为 0 余额
      （``quantity_delta == 0`` 且 ``resulting_balance == 0``）；已开户 SKU 不得
      再次 INITIAL。
    - ``receipt``：采购/入库收货，``quantity_delta`` 必须为正。
    - ``manual_adjustment``：人工调整，``quantity_delta`` 不得为 0。
    - ``stocktake_adjustment``：盘点修正，``quantity_delta`` 为确定性差额
      （= 盘点数 − 提交时余额），``resulting_balance`` = 盘点数（含差额为 0 的
      确认性盘点行）。
    - ``sku_reclassify_out``：重分类出库（先出）。``quantity_delta`` 必须为负，
      只能经 ``SkuReclassifyRequest`` 成对提交，禁止单条绕过。
    - ``sku_reclassify_in``：重分类入库（后入）。``quantity_delta`` 必须为正，
      只能经 ``SkuReclassifyRequest`` 成对提交。

    扩展边界：销售/退货/渠道占用等未来类型（如 ``sale_out``/``sale_return``/
    ``return_in``/``channel_reservation``）本版**不启用**——非成员 token 一律拒绝
    （``parse`` 抛 ``InvalidArgumentError``），启用须 Codex 审核后追加成员。
    """

    INITIAL = "initial"
    RECEIPT = "receipt"
    MANUAL_ADJUSTMENT = "manual_adjustment"
    STOCKTAKE_ADJUSTMENT = "stocktake_adjustment"
    SKU_RECLASSIFY_OUT = "sku_reclassify_out"
    SKU_RECLASSIFY_IN = "sku_reclassify_in"

    @classmethod
    def parse(cls, token: object) -> "MovementType":
        """解析流水类型 token（**精确匹配**，稳定机器 token）。

        只接受 ``MovementType`` 成员或其**精确** value 字符串：不 trim、不去
        首尾空白（``" receipt "``/``"receipt "`` 一律拒绝，reason
        ``invalid_movement_type``）；非成员/非法类型抛 ``InvalidArgumentError``
        （不回显 token）。
        """
        if isinstance(token, MovementType):
            return token
        if not isinstance(token, str):
            raise _invalid("movement_type", "invalid_type", "movement_type must be a MovementType member or value string")
        try:
            return cls(token)
        except ValueError as exc:
            raise _invalid(
                "movement_type",
                "invalid_movement_type",
                "unknown or not-yet-enabled movement type",
            ) from exc


class Currency(StrEnum):
    """采购成本币种（稳定机器 token，只增不改）。

    首版只允许 ``CLP``（智利比索，整数比索、无小数单位，``amount`` 为整数）；
    未来多币种属于扩展边界，须 Codex 审核后追加成员。
    """

    CLP = "CLP"

    @classmethod
    def parse(cls, token: object) -> "Currency":
        """解析币种 token（**精确匹配**，稳定机器 token）。

        只接受 ``Currency`` 成员或其**精确** value 字符串：不 trim、不去首尾
        空白（``" CLP "``/``"CLP "`` 一律拒绝，reason
        ``unsupported_currency``）；非成员/非法类型抛 ``InvalidArgumentError``
        （不回显 token）。
        """
        if isinstance(token, Currency):
            return token
        if not isinstance(token, str):
            raise _invalid("currency", "invalid_type", "currency must be a Currency member or value string")
        try:
            return cls(token)
        except ValueError as exc:
            raise _invalid(
                "currency",
                "unsupported_currency",
                "currency is not supported in this version",
            ) from exc


# --------------------------------------------------------------------------
# 流水 / 余额 DTO
# --------------------------------------------------------------------------


def _check_delta_for_type(movement_type: MovementType, delta: int) -> None:
    """流水类型对 quantity_delta 的静态方向/取值约束（失败抛 InvalidArgumentError）。"""
    if movement_type is MovementType.INITIAL:
        if delta != 0:
            raise _invalid(
                "quantity_delta",
                "initial_requires_zero_delta",
                "an initial movement must open the ledger with a zero delta",
            )
    elif movement_type is MovementType.RECEIPT:
        if delta <= 0:
            raise _invalid(
                "quantity_delta",
                "receipt_requires_positive_delta",
                "a receipt movement must increase the balance",
            )
    elif movement_type is MovementType.MANUAL_ADJUSTMENT:
        if delta == 0:
            raise _invalid(
                "quantity_delta",
                "manual_adjustment_requires_nonzero_delta",
                "a manual adjustment must change the balance",
            )
    elif movement_type is MovementType.STOCKTAKE_ADJUSTMENT:
        # 盘点差额可为任意（含 0：盘点确认当前数量一致也是事实行）。
        return
    elif movement_type is MovementType.SKU_RECLASSIFY_OUT:
        if delta >= 0:
            raise _invalid(
                "quantity_delta",
                "reclassify_out_requires_negative_delta",
                "a reclassify-out movement must decrease the source balance",
            )
    elif movement_type is MovementType.SKU_RECLASSIFY_IN:
        if delta <= 0:
            raise _invalid(
                "quantity_delta",
                "reclassify_in_requires_positive_delta",
                "a reclassify-in movement must increase the destination balance",
            )
    else:  # pragma: no cover - MovementType 只增不改，防御未知成员
        raise _invalid("movement_type", "invalid_movement_type", "unknown movement type")


@dataclass(frozen=True, slots=True)
class InventoryMovement:
    """一条库存流水（**权威事实**，frozen+slots 不可变 DTO；构造即校验）。

    字段语义：

    - ``movement_id``：流水唯一键（实现生成的不透明 token）。
    - ``operation_id``：所属原子操作；重分类成对的出/入两条流水共享同一
      ``operation_id``。
    - ``internal_sku``：不透明 SKU 键（当键使用，禁止解析/反推事实）。
    - ``movement_type``：``MovementType`` 成员（或精确 value 字符串）。
    - ``quantity_delta``：本次迁移的数量差（带符号；INITIAL=0、RECEIPT>0、
      MANUAL_ADJUSTMENT≠0、OUT<0、IN>0）。
    - ``resulting_balance``：本流水后该 SKU 的余额（>= 0；普通变化不得产生负库存，
      负余额在结构上无法记录）。
    - ``reference_type``/``reference_id``：来源单据（全有或全无，如收货单
      ``("goods.receipt", "GRN-...")``）。
    - ``reason``：必填原因文本。
    - ``actor_id``：操作人（如 ``alice`` 或 ``system:stocktake``）。
    - ``idempotency_key``：幂等键（同一原子操作内全部流水共享）。
    - ``occurred_at``：timezone-aware 发生时间。

    本 DTO 只校验**不需要前余额即可判定**的静态不变量（类型方向、非负余额、字段
    清洗）；「前后余额公式」（``resulting_balance == prior + quantity_delta``）、
    INITIAL 必须从无余额开启、普通变化不得负库存等**跨行不变量**由
    ``validate_balance_transition`` 在原子提交时以当前余额为前项统一校验（Repository
    与批量服务共用同一函数，见其 docstring）。
    """

    movement_id: str
    operation_id: str
    internal_sku: str
    movement_type: MovementType
    quantity_delta: int
    resulting_balance: int
    reason: str
    actor_id: str
    idempotency_key: str
    occurred_at: datetime
    reference_type: str | None = None
    reference_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "movement_id", _clean_identity_token(self.movement_id, field="movement_id"))
        object.__setattr__(self, "operation_id", _clean_identity_token(self.operation_id, field="operation_id"))
        object.__setattr__(self, "internal_sku", _clean_identity_token(self.internal_sku, field="internal_sku"))
        movement_type = MovementType.parse(self.movement_type)
        object.__setattr__(self, "movement_type", movement_type)
        delta = _require_int(self.quantity_delta, field="quantity_delta")
        resulting = _require_int(self.resulting_balance, field="resulting_balance", minimum=0)
        object.__setattr__(self, "quantity_delta", delta)
        object.__setattr__(self, "resulting_balance", resulting)
        _check_delta_for_type(movement_type, delta)
        if movement_type is MovementType.INITIAL and resulting != 0:
            raise _invalid(
                "resulting_balance",
                "initial_requires_zero_resulting",
                "an initial movement must open the ledger at zero balance",
            )
        object.__setattr__(self, "reason", _clean_required_reason(self.reason))
        object.__setattr__(self, "actor_id", _clean_identity_token(self.actor_id, field="actor_id"))
        object.__setattr__(
            self, "idempotency_key", _clean_identity_token(self.idempotency_key, field="idempotency_key")
        )
        object.__setattr__(self, "occurred_at", _normalize_datetime(self.occurred_at, field="occurred_at"))
        ref_type, ref_id = _clean_reference_pair(self.reference_type, self.reference_id)
        object.__setattr__(self, "reference_type", ref_type)
        object.__setattr__(self, "reference_id", ref_id)


@dataclass(frozen=True, slots=True)
class InventoryBalance:
    """SKU 当前库存**缓存**（frozen+slots 不可变 DTO；构造即校验）。

    流水（``InventoryMovement``）是**权威事实**，余额是可**重算缓存**：对某
    SKU，本缓存的 ``on_hand`` 恒等于其最新一条流水的 ``resulting_balance``，
    ``revision`` 为该 SKU 每经历一次原子提交 +1 的单调正整数（从 1 起），
    ``updated_at`` 等于触发该次提交的 ``occurred_at``。Repository 在同一事务内
    追加流水并更新缓存；任何实现都不得独立于流水修改缓存，也不得暴露
    update/delete/overwrite。读取侧若需审计/对账，以流水为准重算。
    """

    internal_sku: str
    on_hand: int
    revision: int
    updated_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "internal_sku", _clean_identity_token(self.internal_sku, field="internal_sku"))
        object.__setattr__(self, "on_hand", _require_int(self.on_hand, field="on_hand", minimum=0))
        object.__setattr__(self, "revision", _require_int(self.revision, field="revision", minimum=1))
        object.__setattr__(self, "updated_at", _normalize_datetime(self.updated_at, field="updated_at"))


def validate_balance_transition(
    movement_type: object,
    prior_on_hand: object,
    quantity_delta: object,
    resulting_balance: object,
) -> None:
    """校验一次余额迁移的**跨行不变量**（前余额公式 / 开户规则 / 不得负库存）。

    原子提交（Repository commit 方法与后续批量服务）在把一条流水写入前，以该 SKU
    的**当前余额**（``InventoryBalance.on_hand``；无余额 = ``None``）为前项调用本
    函数；跨行状态不变量失败抛 ``InvalidStateError``（details 只含 field+稳定
    reason，不回显数值）。规则（按序）：

    1. ``INITIAL``：``prior_on_hand`` 必须为 ``None``（从无余额开户）且
       ``quantity_delta == 0``、``resulting_balance == 0``（只允许开启为 0）——
       reason ``initial_requires_no_prior`` / ``initial_must_open_at_zero``。
    2. 其余类型：``prior_on_hand`` 必须是既有余额（未开户 SKU 先经 INITIAL 开户）——
       reason ``prior_balance_required``。
    3. 类型方向规则（与 DTO 静态规则一致：RECEIPT>0、MANUAL_ADJUSTMENT≠0、
       OUT<0、IN>0）——违反抛 ``InvalidArgumentError``。
    4. 余额公式：``resulting_balance == prior_on_hand + quantity_delta``——
       reason ``balance_formula_mismatch``。
    5. 普通变化不得产生负库存：``resulting_balance >= 0``——reason
       ``negative_balance``。

    参数先做类型归一化（非法类型/数值抛 ``InvalidArgumentError``，含 bool 冒充
    整数），INITIAL 分支先于其他类型判定。本函数是纯函数：不读状态、无副作用，
    测试与实现共用；原子提交在写入流水前以当前余额为前项调用它。
    """
    movement = MovementType.parse(movement_type)
    if prior_on_hand is None:
        prior: int | None = None
    else:
        prior = _require_int(prior_on_hand, field="prior_on_hand", minimum=0)
    delta = _require_int(quantity_delta, field="quantity_delta")
    resulting = _require_int(resulting_balance, field="resulting_balance")

    if movement is MovementType.INITIAL:
        if prior is not None:
            raise InvalidStateError(
                "an initial movement is only allowed for a SKU that has no balance yet",
                details={"field": "movement_type", "reason": "initial_requires_no_prior"},
            )
        if delta != 0 or resulting != 0:
            raise InvalidStateError(
                "an initial movement must open the ledger at zero balance",
                details={"field": "resulting_balance", "reason": "initial_must_open_at_zero"},
            )
        return
    if prior is None:
        raise InvalidStateError(
            "a balance transition requires an existing balance; open the SKU ledger with an initial movement first",
            details={"field": "prior_on_hand", "reason": "prior_balance_required"},
        )
    _check_delta_for_type(movement, delta)
    if resulting != prior + delta:
        raise InvalidStateError(
            "resulting_balance must equal prior_on_hand plus quantity_delta",
            details={"field": "resulting_balance", "reason": "balance_formula_mismatch"},
        )
    if resulting < 0:
        raise InvalidStateError(
            "a balance transition must not drive the balance negative",
            details={"field": "resulting_balance", "reason": "negative_balance"},
        )


# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class PurchaseCostRecord:
    """一条追加式采购成本记录（frozen+slots 不可变 DTO；构造即校验）。

    字段语义：``cost_record_id`` 唯一键；``internal_sku`` 不透明 SKU 键；
    ``amount`` 为 CLP **正整数**（首版货币只允许 ``CLP``；CLP 为整数比索、无小数
    单位）；``effective_at`` 成本生效时间；``recorded_by`` 录入人；``reason`` 必填
    录入原因；``created_at`` 记录创建时间；``receipt_reference`` 可选的收货/来源
    单据 token（与流水 ``reference_id`` 可互相关联）；``set_as_current`` 为真时该
    记录被**显式标记**为该 SKU 的一个当前成本参考点（行本身不可变；读取侧
    ``PurchaseCostRepository.current`` 对全部标记行取确定性最新者，见其 docstring）。

    缺失成本由「无记录 / ``None``」表示而非 0：``amount`` 构造层拒绝 0/负数/bool，
    从结构上杜绝“0 表示无成本”的哨兵歧义。成本金额是受控业务事实：AI 不得生成或
    修改（V2 18.2），本模块也不承载售价/渠道发布决定。
    """

    cost_record_id: str
    internal_sku: str
    amount: int
    currency: Currency
    effective_at: datetime
    recorded_by: str
    reason: str
    created_at: datetime
    receipt_reference: str | None = None
    set_as_current: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "cost_record_id", _clean_identity_token(self.cost_record_id, field="cost_record_id")
        )
        object.__setattr__(self, "internal_sku", _clean_identity_token(self.internal_sku, field="internal_sku"))
        object.__setattr__(self, "amount", _require_int(self.amount, field="amount", minimum=1))
        object.__setattr__(self, "currency", Currency.parse(self.currency))
        object.__setattr__(self, "effective_at", _normalize_datetime(self.effective_at, field="effective_at"))
        object.__setattr__(self, "recorded_by", _clean_identity_token(self.recorded_by, field="recorded_by"))
        object.__setattr__(self, "reason", _clean_required_reason(self.reason))
        object.__setattr__(self, "created_at", _normalize_datetime(self.created_at, field="created_at"))
        object.__setattr__(
            self, "receipt_reference", _clean_optional_identity_token(self.receipt_reference, field="receipt_reference")
        )
        object.__setattr__(self, "set_as_current", _normalize_bool(self.set_as_current, field="set_as_current"))


# --------------------------------------------------------------------------
# Repository Port（只冻结契约；无任何实现/IO）
# --------------------------------------------------------------------------


@runtime_checkable
class InventoryLedgerRepository(Protocol):
    def get_balance(self, internal_sku: str) -> InventoryBalance | None:
        """按 internal_sku 精确返回余额缓存；SKU 无余额（未开户）返回 None。

        读取侧把 internal_sku 当**不透明键**使用，不解析 SKU 字符串；非法键形态
        抛 ``InvalidArgumentError``。
        """
        ...

    def get_balances(self, internal_skus: Sequence[str]) -> Sequence[InventoryBalance | None]:
        """多 SKU 批量余额读取（同一 Product 的多 SKU 常经此一次性取回）。

        返回与输入 ``internal_skus`` **同序等长**的列表，SKU 无余额时对应位置为
        ``None``。输入必须非空、SKU 不得重复（空/重复抛 ``InvalidArgumentError``）；
        实现不得解析 SKU。
        """
        ...

    def list_movements(
        self, internal_sku: str, *, limit: int | None = None
    ) -> Sequence[InventoryMovement]:
        """列出某 SKU 的流水（**流水是权威事实**，供对账/审计重算余额）。

        按提交次序**升序**（最早在前）；``limit`` 为正整数时只返回最近 ``limit``
        条（仍按升序）。非法 SKU 形态/非法 limit 抛 ``InvalidArgumentError``。
        """
        ...

    def list_movements_by_operation(self, operation_id: str) -> Sequence[InventoryMovement]:
        """列出某原子操作的全部流水（重分类操作返回先出后入两条，次序保真）。

        操作不存在时返回空序列；非法 operation_id 形态抛 ``InvalidArgumentError``。
        """
        ...

    def list_movements_by_idempotency_key(self, idempotency_key: str) -> Sequence[InventoryMovement]:
        """幂等查询：列出某幂等键已提交的全部流水（重放判定用）。

        键不存在时返回空序列；非法键形态抛 ``InvalidArgumentError``。
        """
        ...

@runtime_checkable
class PurchaseCostRepository(Protocol):
    """采购成本存储 Port（**纯追加式**；无 update/delete/overwrite）。

    行不可变性：每条 ``PurchaseCostRecord``（含其 ``set_as_current`` 标记）一经
    ``append`` 即**不可变**——存储层绝不原地改写、删除或覆盖任何历史行，也不维护
    「同一 SKU 同时最多一条 current」的行级约束（多个历史行可以同时带有
    ``set_as_current=True``，当前参考的取值是**读取侧的确定性推导**，不依赖也不
    允许改写旧行）。

    ``current`` 语义：``current(internal_sku)`` 返回该 SKU 全部**显式标记
    ``set_as_current=True``** 的记录中按确定性排序最新的那条；排序键与 ``list``
    一致：``created_at`` 降序，同刻按 ``cost_record_id`` 降序打破平局（即
    ``(created_at, cost_record_id)`` 字典序最大者）。新追加一条带
    ``set_as_current=True`` 的记录后，只要它的 ``(created_at, cost_record_id)``
    更大，``current`` 自然落到它身上——**无需**也不允许改写更早标记行。
    该 SKU 没有任何标记为 current 的记录时返回 ``None``——**缺失成本由
    None/无记录表示，绝不返回 0**（``PurchaseCostRecord.amount`` 构造层已拒绝 0）。

    错误约定：``append`` 同 ``cost_record_id`` 且内容一致的重放 → 返回既有记录
    （幂等，不重复插入）；同 ``cost_record_id`` 内容不同 → ``ConflictError``。
    ``list`` 按 ``created_at`` 降序（最新在前），同刻按 ``cost_record_id`` 降序
    确定性打破平局；``limit`` 必须为正整数（缺省不限）。
    """

    def append(self, record: PurchaseCostRecord) -> PurchaseCostRecord:
        """追加一条成本记录并返回存储结果。

        行（含 ``set_as_current`` 标记）追加后不可变；带 ``set_as_current=True``
        的追加只是落一条新的 current 参考点，是否成为 ``current`` 由读取侧按上述
        确定性排序推导。重复/冲突按类 docstring 处理。
        """
        ...

    def current(self, internal_sku: str) -> PurchaseCostRecord | None:
        """返回该 SKU 的当前成本参考。

        = 全部 ``set_as_current=True`` 记录中 ``(created_at DESC, cost_record_id
        DESC)`` 最新的一条；没有任何标记记录时返回 None。读取不修改任何行。
        """
        ...

    def list(
        self, internal_sku: str, *, limit: int | None = None
    ) -> Sequence[PurchaseCostRecord]:
        """返回该 SKU 的成本历史（created_at 降序、同刻 cost_record_id 降序）。

        返回的每一行保持其被追加时的原始内容与 ``set_as_current`` 标记（含已被
        更新的 current 参考覆盖的旧标记行）。
        """
        ...
