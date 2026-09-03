"""Mutation 应用合同（S1-04A，V2 设计 6.2 / 6.3）。

S1-04A 只冻结**纯 Application Mutation 合同**：无 IO、无锁、无执行器、无审计、
无入口。本模块提供：

- ``MutationRequest``：一次写 Use Case 的完整输入 —— ``ExecutionContext`` +
  内容快照（``RevisionSnapshot``）+ Revision 元数据输入；构造即校验。
- ``MutationIntent``：请求的**确定性意图快照**（去掉内容字节），由恢复侧与
  pending journal 一并持久化，供启动恢复重建 RevisionMetadata / Audit；
  ``MutationRequest.to_intent()`` 为纯转换。
- ``MutationResult``：执行后的**终态**结果 —— mutation/revision 身份、终态、
  幂等重放标记与锁等待时间。

边界（与 S1-01 错误模型 / S1-01b 内容边界一致）：

- 本模块只用 Python 标准库与既有 ``application.contracts``；**不导入**
  infrastructure / SQLite / Files 实现 / Web / CLI / Worker / 渠道代码。
- DTO 不存储文件路径、Repository 实例、任意异常对象或秘密值；错误只携带字段名
  与稳定 reason，不回显输入值。
- 内容快照（product.json/media-manifest 原始字节）只存在于 ``RevisionSnapshot``；
  ``MutationRequest`` 持有快照引用但不提供公开序列化，``MutationIntent`` 只携带
  由内容计算的小写 SHA-256，**不含内容字节 / 路径 / Repository**。
- 恢复时间锚：``MutationIntent`` **不重复保存** ``created_at`` —— pending
  ``MutationJournalRecord.created_at`` 是恢复可重建的 revision 创建时间；存在
  metadata 时 ``RevisionMetadata.created_at`` 必须等于 ``journal.created_at``。
  intent + journal 合起来才覆盖恢复重建 RevisionMetadata / Audit 所需的全部
  确定性信息（含时间）。
- ``MutationRequest`` / ``MutationIntent`` / ``MutationResult`` 的 ``repr``
  **不含任何动态调用方输入或内容**（标识、自由文本、时间、数值一律不进 repr），
  便于安全记日志。
- 锁等待时间要求**有限且非负**；超大整数（如 ``10**10000``）不得抛
  ``OverflowError``，统一转稳定 ``InvalidArgumentError``。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..contracts import (
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MutationStatus,
    RevisionSnapshot,
    as_public,
)
from ..contracts._tokens import clean_free_text, clean_optional_token, clean_required_token, validate_operation_token
from ..contracts.dto import ensure_aware_datetime


def _normalize_positive_int(value: object, *, field: str) -> int:
    """必填正整数（revision_number >= 1）。拒绝 bool/非 int/越界；不回显输入。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgumentError(
            f"{field} must be an integer",
            details={"field": field, "reason": "invalid_type"},
        )
    if value < 1:
        raise InvalidArgumentError(
            f"{field} must be >= 1",
            details={"field": field, "reason": "out_of_range"},
        )
    return value


def _normalize_sha256(value: object, *, field: str) -> str:
    """必填 sha256：token → 小写 → 64 位十六进制（规则与 contracts 内既有一致）。

    与 ``revisions.py`` / ``files.py`` 的 ``_normalize_sha256`` 同一规则（有意在
    本包复制：contracts 子模块私有符号不可跨包依赖，收敛须 Codex 在 contracts 内
    审核）。失败抛 ``InvalidArgumentError``，不回显输入值。
    """
    token = clean_required_token(value, field=field)
    lowered = token.lower()
    if len(lowered) != 64 or any(char not in "0123456789abcdef" for char in lowered):
        raise InvalidArgumentError(
            f"{field} must be a 64-character lowercase hex sha256",
            details={"field": field, "reason": "invalid_sha256"},
        )
    return lowered


def _normalize_lock_wait_seconds(value: object) -> float:
    """锁等待秒数：int/float 数值、有限且非负，统一归一为 float。

    超大整数（超出 float 表示范围，如 ``10**10000``）**不得**抛 ``OverflowError``：
    int 与 float 分路处理，超范围统一转稳定 ``InvalidArgumentError``（reason
    ``out_of_range``），不回显输入值。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgumentError(
            "lock_wait_seconds must be a number",
            details={"field": "lock_wait_seconds", "reason": "invalid_type"},
        )
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgumentError(
                "lock_wait_seconds must be finite",
                details={"field": "lock_wait_seconds", "reason": "non_finite"},
            )
        if value < 0:
            raise InvalidArgumentError(
                "lock_wait_seconds must be non-negative",
                details={"field": "lock_wait_seconds", "reason": "negative"},
            )
        return value
    # int：符号判断不依赖 float 转换；超范围在转换处稳定拒绝。
    if value < 0:
        raise InvalidArgumentError(
            "lock_wait_seconds must be non-negative",
            details={"field": "lock_wait_seconds", "reason": "negative"},
        )
    try:
        return float(value)
    except OverflowError:
        raise InvalidArgumentError(
            "lock_wait_seconds is out of representable range",
            details={"field": "lock_wait_seconds", "reason": "out_of_range"},
        ) from None


def _validate_revision_chain(
    *,
    revision_number: int,
    revision_id: str,
    parent_revision_id: str | None,
    restored_from_revision_id: str | None,
) -> None:
    """``MutationRequest`` / ``MutationIntent`` 共同的 Revision 链跨字段不变量。

    - 首版（revision_number == 1）不得声明父修订与回滚源（V2 6.3）；
    - 非首版必须声明父修订（线性 Revision 历史）；
    - 父修订 / 回滚源不得等于新修订自身（禁止自引用）。
    """
    if revision_number == 1:
        if parent_revision_id is not None:
            raise InvalidArgumentError(
                "a first revision must not declare a parent_revision_id",
                details={"field": "parent_revision_id", "reason": "first_revision_has_no_parent"},
            )
        if restored_from_revision_id is not None:
            raise InvalidArgumentError(
                "a first revision must not declare a restored_from_revision_id",
                details={"field": "restored_from_revision_id", "reason": "first_revision_cannot_restore"},
            )
    elif parent_revision_id is None:
        raise InvalidArgumentError(
            "a revision after the first must declare parent_revision_id",
            details={"field": "parent_revision_id", "reason": "missing"},
        )
    if parent_revision_id is not None and parent_revision_id == revision_id:
        raise InvalidArgumentError(
            "parent_revision_id must not equal the new revision_id",
            details={"field": "parent_revision_id", "reason": "self_reference"},
        )
    if restored_from_revision_id is not None and restored_from_revision_id == revision_id:
        raise InvalidArgumentError(
            "restored_from_revision_id must not equal the new revision_id",
            details={"field": "restored_from_revision_id", "reason": "self_reference"},
        )


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态调用方输入或内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


@dataclass(frozen=True, slots=True)
class MutationRequest:
    """一次写 Use Case 的完整输入（不可变；构造即校验跨字段不变量）。

    ``context`` 提供执行身份/来源/能力；``snapshot`` 提供目标商品/修订身份与内容
    （product.json + media-manifest.json 原始字节，哈希由内容计算）；其余字段为
    Revision 元数据输入。

    跨字段不变量（与 ``MutationIntent`` 共用 ``_validate_revision_chain``）：

    - ``revision_number`` 为 >= 1 整数；
    - 首版（revision_number == 1）不得声明 ``parent_revision_id`` 与
      ``restored_from_revision_id``；
    - 非首版必须声明 ``parent_revision_id``；
    - ``parent_revision_id`` / ``restored_from_revision_id`` 不得等于新修订自身。

    ``repr`` 不含任何动态输入或内容（见模块 docstring）。
    """

    mutation_id: str
    operation: str
    context: ExecutionContext
    snapshot: RevisionSnapshot
    revision_number: int
    parent_revision_id: str | None
    change_reason: str | None
    restored_from_revision_id: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mutation_id", clean_required_token(self.mutation_id, field="mutation_id"))
        object.__setattr__(self, "operation", validate_operation_token(self.operation))
        if not isinstance(self.context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        if not isinstance(self.snapshot, RevisionSnapshot):
            raise InvalidArgumentError(
                "snapshot must be a RevisionSnapshot",
                details={"field": "snapshot", "reason": "invalid_type"},
            )
        object.__setattr__(
            self,
            "revision_number",
            _normalize_positive_int(self.revision_number, field="revision_number"),
        )
        object.__setattr__(
            self,
            "parent_revision_id",
            clean_optional_token(self.parent_revision_id, field="parent_revision_id"),
        )
        object.__setattr__(self, "change_reason", clean_free_text(self.change_reason, field="change_reason"))
        object.__setattr__(
            self,
            "restored_from_revision_id",
            clean_optional_token(self.restored_from_revision_id, field="restored_from_revision_id"),
        )
        _validate_revision_chain(
            revision_number=self.revision_number,
            revision_id=self.snapshot.revision_id,
            parent_revision_id=self.parent_revision_id,
            restored_from_revision_id=self.restored_from_revision_id,
        )

    def to_intent(self) -> "MutationIntent":
        """纯转换：去掉内容字节，得到可随 pending journal 持久化的确定性意图快照。

        无 IO、无副作用；意图的全部标量（含由快照内容计算的 SHA-256）都由本请求
        的已校验字段派生，供 S1-04D 恢复服务重建 RevisionMetadata / Audit。
        """
        return MutationIntent(
            mutation_id=self.mutation_id,
            operation=self.operation,
            context=self.context,
            product_key=self.snapshot.product_key,
            revision_id=self.snapshot.revision_id,
            revision_number=self.revision_number,
            parent_revision_id=self.parent_revision_id,
            product_sha256=self.snapshot.product_sha256,
            media_manifest_sha256=self.snapshot.media_manifest_sha256,
            change_reason=self.change_reason,
            restored_from_revision_id=self.restored_from_revision_id,
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True)
class MutationIntent:
    """Mutation 的确定性意图快照（不可变；构造即校验，规则与 MutationRequest 一致）。

    覆盖启动恢复重建 RevisionMetadata / Audit 所需的全部确定性元数据：mutation /
    operation / 执行上下文（actor、source、request_id、idempotency_key）/
    product-revision 身份与序号 / Revision 链 / 内容哈希 / 变更原因。

    时间不在此重复：pending journal 已持久保存 ``created_at``，恢复时以
    journal.created_at 作为 revision 创建时间（存在 metadata 时要求
    ``RevisionMetadata.created_at == journal.created_at``，见 recovery.decide_recovery
    冻结规则）。intent + journal 合起来才覆盖恢复所需的确定性时间。

    **不含**：内容字节（product_json / media_manifest_json）、文件路径、
    Repository 实例、任意异常对象、秘密值或 ``created_at``。``repr`` 不含任何动态
    输入或内容。
    """

    mutation_id: str
    operation: str
    context: ExecutionContext
    product_key: str
    revision_id: str
    revision_number: int
    parent_revision_id: str | None
    product_sha256: str
    media_manifest_sha256: str
    change_reason: str | None
    restored_from_revision_id: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mutation_id", clean_required_token(self.mutation_id, field="mutation_id"))
        object.__setattr__(self, "operation", validate_operation_token(self.operation))
        if not isinstance(self.context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        object.__setattr__(
            self,
            "revision_number",
            _normalize_positive_int(self.revision_number, field="revision_number"),
        )
        object.__setattr__(
            self,
            "parent_revision_id",
            clean_optional_token(self.parent_revision_id, field="parent_revision_id"),
        )
        object.__setattr__(self, "product_sha256", _normalize_sha256(self.product_sha256, field="product_sha256"))
        object.__setattr__(
            self,
            "media_manifest_sha256",
            _normalize_sha256(self.media_manifest_sha256, field="media_manifest_sha256"),
        )
        object.__setattr__(self, "change_reason", clean_free_text(self.change_reason, field="change_reason"))
        object.__setattr__(
            self,
            "restored_from_revision_id",
            clean_optional_token(self.restored_from_revision_id, field="restored_from_revision_id"),
        )
        _validate_revision_chain(
            revision_number=self.revision_number,
            revision_id=self.revision_id,
            parent_revision_id=self.parent_revision_id,
            restored_from_revision_id=self.restored_from_revision_id,
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True)
class MutationResult:
    """一次 Mutation 的**终态**结果（不可变；构造即校验）。

    - ``mutation_id`` / ``operation`` / ``product_key`` / ``revision_id``：结果身份。
    - ``status``：只允许终态（``completed`` / ``needs_review``）；``completed``
      必须携带 ``completed_at``，``needs_review`` 不允许携带。
    - ``replayed``：是否幂等重放（相同请求此前已产生终态，本次未重复写入）。
    - ``lock_wait_seconds``：锁等待时间，有限且非负（V2 6.2 竞争记录）。

    ``repr`` 不含任何动态输入、标识、时间或数值（见模块 docstring）；
    公开序列化走 ``to_public()``。
    """

    mutation_id: str
    operation: str
    product_key: str
    revision_id: str
    status: MutationStatus
    replayed: bool
    lock_wait_seconds: float
    completed_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mutation_id", clean_required_token(self.mutation_id, field="mutation_id"))
        object.__setattr__(self, "operation", validate_operation_token(self.operation))
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        if not isinstance(self.status, MutationStatus):
            raise InvalidArgumentError(
                "status must be a MutationStatus member",
                details={"field": "status", "reason": "invalid_status"},
            )
        if self.status is MutationStatus.PENDING:
            raise InvalidStateError(
                "a mutation result must be terminal",
                details={"field": "status", "reason": "not_terminal"},
            )
        if not isinstance(self.replayed, bool):
            raise InvalidArgumentError(
                "replayed must be a bool",
                details={"field": "replayed", "reason": "invalid_type"},
            )
        object.__setattr__(
            self,
            "lock_wait_seconds",
            _normalize_lock_wait_seconds(self.lock_wait_seconds),
        )
        completed_at = (
            ensure_aware_datetime(self.completed_at, field="completed_at")
            if self.completed_at is not None
            else None
        )
        if self.status is MutationStatus.COMPLETED:
            if completed_at is None:
                raise InvalidStateError(
                    "a completed mutation result requires completed_at",
                    details={"field": "completed_at", "reason": "missing"},
                )
        elif completed_at is not None:
            raise InvalidStateError(
                "completed_at is only allowed for completed results",
                details={"field": "completed_at", "reason": "invalid_status"},
            )
        object.__setattr__(self, "completed_at", completed_at)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全序列化的公开结构（全部字段均为 JSON 安全标量）。"""
        return as_public(self)
