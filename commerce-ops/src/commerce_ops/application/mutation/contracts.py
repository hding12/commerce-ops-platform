"""Mutation 应用合同（S1-04A，V2 设计 6.2 / 6.3）。

S1-04A 只冻结**纯 Application Mutation 合同**：无 IO、无锁、无执行器、无审计、
无入口。本模块提供：

- ``MutationRequest``：一次写 Use Case 的完整输入 —— ``ExecutionContext`` +
  内容快照（``RevisionSnapshot``）+ Revision 元数据输入；构造即校验。
- ``MutationResult``：执行后的**终态**结果 —— mutation/revision 身份、终态、
  幂等重放标记与锁等待时间。

边界（与 S1-01 错误模型 / S1-01b 内容边界一致）：

- 本模块只用 Python 标准库与既有 ``application.contracts``；**不导入**
  infrastructure / SQLite / Files 实现 / Web / CLI / Worker / 渠道代码。
- DTO 不存储文件路径、Repository 实例、任意异常对象或秘密值；错误只携带字段名
  与稳定 reason，不回显输入值。
- ``MutationRequest`` 携带内容快照（内部 Application↔Infrastructure 合同值），
  **不提供公开序列化**；``repr`` 有意不含任何内容字节与调用方自由文本。
- 锁等待时间要求**有限且非负**；结果状态只允许终态（completed / needs_review）。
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


def _normalize_lock_wait_seconds(value: object) -> float:
    """锁等待秒数：int/float 数值、有限且非负，统一归一为 float。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgumentError(
            "lock_wait_seconds must be a number",
            details={"field": "lock_wait_seconds", "reason": "invalid_type"},
        )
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
    return float(value)


@dataclass(frozen=True, slots=True)
class MutationRequest:
    """一次写 Use Case 的完整输入（不可变；构造即校验跨字段不变量）。

    ``context`` 提供执行身份/来源/能力；``snapshot`` 提供目标商品/修订身份与内容
    （product.json + media-manifest.json 原始字节，哈希由内容计算）；其余字段为
    Revision 元数据输入。

    跨字段不变量：

    - ``revision_number`` 为 >= 1 整数；
    - 首版（revision_number == 1）不得声明 ``parent_revision_id`` 与
      ``restored_from_revision_id``（V2 6.3：父修订/回滚链只对后续修订有意义）；
    - 非首版必须声明 ``parent_revision_id``（线性 Revision 历史）；
    - ``parent_revision_id`` / ``restored_from_revision_id`` 不得等于新修订自身
      （禁止自引用）。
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
        revision_id = self.snapshot.revision_id
        if self.revision_number == 1:
            if self.parent_revision_id is not None:
                raise InvalidArgumentError(
                    "a first revision must not declare a parent_revision_id",
                    details={"field": "parent_revision_id", "reason": "first_revision_has_no_parent"},
                )
            if self.restored_from_revision_id is not None:
                raise InvalidArgumentError(
                    "a first revision must not declare a restored_from_revision_id",
                    details={"field": "restored_from_revision_id", "reason": "first_revision_cannot_restore"},
                )
        elif self.parent_revision_id is None:
            raise InvalidArgumentError(
                "a revision after the first must declare parent_revision_id",
                details={"field": "parent_revision_id", "reason": "missing"},
            )
        if self.parent_revision_id is not None and self.parent_revision_id == revision_id:
            raise InvalidArgumentError(
                "parent_revision_id must not equal the new revision_id",
                details={"field": "parent_revision_id", "reason": "self_reference"},
            )
        if self.restored_from_revision_id is not None and self.restored_from_revision_id == revision_id:
            raise InvalidArgumentError(
                "restored_from_revision_id must not equal the new revision_id",
                details={"field": "restored_from_revision_id", "reason": "self_reference"},
            )

    def __repr__(self) -> str:
        # 有意不展示 context/change_reason/内容字节，避免泄漏调用方自由文本与输入。
        return (
            f"MutationRequest(mutation_id={self.mutation_id!r}, operation={self.operation!r}, "
            f"product_key={self.snapshot.product_key!r}, revision_id={self.snapshot.revision_id!r}, "
            f"revision_number={self.revision_number!r})"
        )


@dataclass(frozen=True, slots=True)
class MutationResult:
    """一次 Mutation 的**终态**结果（不可变；构造即校验）。

    - ``mutation_id`` / ``operation`` / ``product_key`` / ``revision_id``：结果身份。
    - ``status``：只允许终态（``completed`` / ``needs_review``）；``completed``
      必须携带 ``completed_at``，``needs_review`` 不允许携带。
    - ``replayed``：是否幂等重放（相同请求此前已产生终态，本次未重复写入）。
    - ``lock_wait_seconds``：锁等待时间，有限且非负（V2 6.2 竞争记录）。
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

    def to_public(self) -> dict[str, Any]:
        """入口可安全序列化的公开结构（全部字段均为 JSON 安全标量）。"""
        return as_public(self)
