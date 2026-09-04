"""S2-04C3A 离线迁移运行证据：不可变 run/item intent 与受控状态转换 Port。

本模块把 S2-04C1/C2 的产物（整树源清单指纹、源事实指纹、确定性转换计划指纹与
逐商品 Apply 的 mutation/revision 身份）接成**持久运行证据**的纯合同层，供 C3B
离线迁移服务在崩溃后按相同 run 与逐商品证据确定性续跑、对账并完成整树迁移：

- ``MigrationRunStatus``：冻结三值 ``pending`` / ``completed`` / ``needs_review``
  （run 与逐商品证据共用）。
- ``MigrationRunIntent``：一次迁移 run 的不可变 intent（``run_id`` 与三个整树
  指纹 ``source_inventory_sha256`` / ``source_facts_sha256`` /
  ``conversion_plan_sha256``、``product_count``、时间）；初建必须 pending，终态
  形状受控。
- ``MigrationProductEvidence``：逐商品证据（``run_id`` + ``product_key`` + 单商品
  源指纹 ``source_sha256`` / 转换指纹 ``conversion_sha256`` + ``mutation_id`` /
  ``revision_id`` + 状态与时间）；初建必须 pending 且无完成字段；completed 必须
  携带 ``product_number`` 与三类完成哈希（``product_sha256`` /
  ``media_manifest_sha256`` / ``sku_allocation_sha256``）与 ``completed_at``；
  needs_review 必须携带受控 ``needs_review_reason`` 且不得伪造完成字段。
- ``MigrationEvidenceRepository``：runtime_checkable Repository Port，提供
  ``create_run(run, items)`` 单事务建档、``get_run`` / ``list_items`` 只读与
  ``mark_item_completed`` / ``mark_item_needs_review`` / ``mark_run_completed`` /
  ``mark_run_needs_review`` 受控状态转换。

契约要点：

- **纯标准库 + 既有 Application 合同**：本模块不导入 SQLite / Files / CLI / Web /
  Worker / 渠道代码，不读取环境变量与路径，不做任何 IO。
- **状态不变量**：pending → completed / needs_review（``mark_*`` 只接受 pending 并
  返回新实例，原实例不变）；终态不可反向、不可改写。
- **确定性与公开面**：所有 DTO 均为 frozen + slots；``repr`` 恒为静态
  ``<redacted>`` 标记；校验失败抛既有 ``InvalidArgumentError`` /
  ``InvalidStateError``，details 只含固定 field/reason，不回显路径、商品内容、
  SKU basis、正文或哈希对应内容。sha256 一律 64 位小写十六进制（由调用方显式
  提供的内容哈希；本模块不计算、不接受覆盖语义之外的归一）。标识（run_id /
  product_key / mutation_id / revision_id）拒绝空白与控制字符。
- **跨字段规则**（create_run 建档侧由 Repository 校验）：items 严格覆盖
  ``product_count``、逐条 ``run_id`` 与 run 一致、``product_key`` 唯一且升序。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts.dto import ensure_aware_datetime, utc_now
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
)

#: sha256：64 位小写十六进制。
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _raise_invalid(*, field: str, reason: str) -> None:
    raise InvalidArgumentError(
        "invalid migration run evidence value",
        details={"field": field, "reason": reason},
    )


def _normalize_identity(value: object, *, field: str) -> str:
    """标识（run_id/product_key/mutation_id/revision_id）：非空、无空白/控制字符。

    拒绝任意 Unicode 空白与控制字符（``str.isspace`` 覆盖普通空格与非 ASCII
    空白），并拒绝首尾空白（trim 后取规范值）；错误不回显输入值。
    """
    if not isinstance(value, str):
        _raise_invalid(field=field, reason="invalid_type")
    stripped = value.strip()
    if not stripped:
        _raise_invalid(field=field, reason="empty")
    for ch in stripped:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            _raise_invalid(field=field, reason="whitespace_or_control")
    return stripped


def _normalize_sha256(value: object, *, field: str) -> str:
    """sha256：64 位小写十六进制（大写输入归一为小写后校验）。"""
    if not isinstance(value, str):
        _raise_invalid(field=field, reason="invalid_type")
    lowered = value.lower()
    if _SHA256_RE.fullmatch(lowered) is None:
        _raise_invalid(field=field, reason="invalid_sha256")
    return lowered


def _normalize_positive_int(value: object, *, field: str) -> int:
    """正整数（拒绝 bool/float/文本/0/负数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        _raise_invalid(field=field, reason="invalid_type")
    if value < 1:
        _raise_invalid(field=field, reason="out_of_range")
    return value


def _clean_reason(value: object, *, field: str) -> str:
    """受控 needs_review reason：非空字符串、允许换行、无其余控制字符（trim 规范值）。

    与既有 free-text 约定一致；本模块不构造「完成结果」侧的自由文本。
    """
    if not isinstance(value, str):
        _raise_invalid(field=field, reason="invalid_type")
    stripped = value.strip()
    if not stripped:
        _raise_invalid(field=field, reason="missing")
    allowed_control = frozenset("\t\n\r")
    for ch in stripped:
        if (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in allowed_control:
            _raise_invalid(field=field, reason="control_characters")
    return stripped


def _ensure_aware(value: object, *, field: str) -> datetime:
    try:
        return ensure_aware_datetime(value, field=field)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError(
            "migration run evidence time must be timezone-aware",
            details={"field": field, "reason": "invalid_datetime"},
        ) from exc


def _clean_optional_sha256(value: object, *, field: str) -> str | None:
    """可选 sha256：None 原样返回；否则按必填规则清洗。"""
    if value is None:
        return None
    return _normalize_sha256(value, field=field)


def _clean_optional_reason(value: object, *, field: str) -> str | None:
    if value is None:
        return None
    return _clean_reason(value, field=field)


def _normalize_status(value: object) -> "MigrationRunStatus":
    if isinstance(value, MigrationRunStatus):
        return value
    if isinstance(value, str):
        try:
            return MigrationRunStatus(value)
        except ValueError:
            _raise_invalid(field="status", reason="invalid_status")
    _raise_invalid(field="status", reason="invalid_type")
    raise AssertionError("unreachable")  # pragma: no cover


class MigrationRunStatus(StrEnum):
    """迁移 run / 逐商品证据状态（冻结三值）。

    ``pending`` → ``completed`` / ``needs_review`` 是唯一合法状态转换；终态不可
    反向、不可改写。
    """

    PENDING = "pending"
    COMPLETED = "completed"
    NEEDS_REVIEW = "needs_review"


def _normalize_timeline(
    *,
    created_at: datetime,
    updated_at: datetime,
    completed_at: datetime | None,
    field: str,
) -> tuple[datetime, datetime, datetime | None]:
    """时间线校验：updated_at >= created_at；completed_at >= created_at。"""
    if updated_at < created_at:
        raise InvalidStateError(
            "updated_at must not be earlier than created_at",
            details={"field": "updated_at", "reason": "invalid_timeline"},
        )
    if completed_at is not None and completed_at < created_at:
        raise InvalidStateError(
            "completed_at must not be earlier than created_at",
            details={"field": field, "reason": "invalid_timeline"},
        )
    return created_at, updated_at, completed_at


@dataclass(frozen=True, slots=True, repr=False)
class MigrationRunIntent:
    """一次离线商品迁移 run 的不可变 intent（构造即校验）。

    - ``run_id``：受控运行身份（无空白/控制字符）。
    - ``source_inventory_sha256`` / ``source_facts_sha256`` /
      ``conversion_plan_sha256``：整树源清单指纹、源事实指纹与确定性转换计划指纹
      （64 位小写十六进制；由 C3B 编排对 S2-04A/B 的 canonical 输出计算，本模块
      只校验形状）。
    - ``product_count``：本 run 的逐商品证据条数（正整数）。
    - ``status``：初建必须 pending；completed 必须带 ``completed_at``；needs_review
      必须带受控 ``needs_review_reason``。``updated_at`` 初建默认等于
      ``created_at``。

    ``mark_completed`` / ``mark_needs_review`` 只接受 pending 并返回**新实例**（原
    实例不变），供 Repository 在持久行状态分派前复用同一套受控迁移校验。
    """

    run_id: str
    source_inventory_sha256: str
    source_facts_sha256: str
    conversion_plan_sha256: str
    product_count: int
    status: MigrationRunStatus = MigrationRunStatus.PENDING
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None
    needs_review_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _normalize_identity(self.run_id, field="run_id"))
        object.__setattr__(
            self, "source_inventory_sha256", _normalize_sha256(self.source_inventory_sha256, field="source_inventory_sha256")
        )
        object.__setattr__(self, "source_facts_sha256", _normalize_sha256(self.source_facts_sha256, field="source_facts_sha256"))
        object.__setattr__(self, "conversion_plan_sha256", _normalize_sha256(self.conversion_plan_sha256, field="conversion_plan_sha256"))
        object.__setattr__(self, "product_count", _normalize_positive_int(self.product_count, field="product_count"))
        status = _normalize_status(self.status)
        object.__setattr__(self, "status", status)
        created_at = _ensure_aware(self.created_at, field="created_at") if self.created_at is not None else utc_now()
        updated_at = _ensure_aware(self.updated_at, field="updated_at") if self.updated_at is not None else created_at
        completed_at = (
            _ensure_aware(self.completed_at, field="completed_at")
            if self.completed_at is not None
            else None
        )
        reason = _clean_optional_reason(self.needs_review_reason, field="needs_review_reason")
        if status is MigrationRunStatus.COMPLETED:
            if completed_at is None:
                raise InvalidStateError(
                    "a completed migration run requires completed_at",
                    details={"field": "completed_at", "reason": "missing"},
                )
        elif completed_at is not None:
            raise InvalidStateError(
                "completed_at is only allowed for completed migration runs",
                details={"field": "completed_at", "reason": "invalid_status"},
            )
        if status is MigrationRunStatus.NEEDS_REVIEW:
            if reason is None:
                raise InvalidArgumentError(
                    "a migration run in needs_review requires a controlled reason",
                    details={"field": "needs_review_reason", "reason": "missing"},
                )
        elif reason is not None:
            raise InvalidStateError(
                "needs_review_reason is only allowed for needs_review migration runs",
                details={"field": "needs_review_reason", "reason": "invalid_status"},
            )
        created_at, updated_at, completed_at = _normalize_timeline(
            created_at=created_at,
            updated_at=updated_at,
            completed_at=completed_at,
            field="completed_at",
        )
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)
        object.__setattr__(self, "completed_at", completed_at)
        object.__setattr__(self, "needs_review_reason", reason)

    def mark_completed(self, *, completed_at: datetime | None = None) -> "MigrationRunIntent":
        """pending → completed（返回新实例；非 pending 抛 InvalidStateError）。"""
        if self.status is not MigrationRunStatus.PENDING:
            raise InvalidStateError(
                "only pending migration runs can be completed",
                details={"field": "status", "reason": "invalid_transition"},
            )
        at = _ensure_aware(completed_at, field="completed_at") if completed_at is not None else utc_now()
        if at < self.created_at:
            raise InvalidStateError(
                "completed_at must not be earlier than created_at",
                details={"field": "completed_at", "reason": "invalid_timeline"},
            )
        return replace(
            self,
            status=MigrationRunStatus.COMPLETED,
            updated_at=at,
            completed_at=at,
            needs_review_reason=None,
        )

    def mark_needs_review(
        self, *, reason: str, at: datetime | None = None
    ) -> "MigrationRunIntent":
        """pending → needs_review（返回新实例；需 reason；非 pending 抛 InvalidStateError）。"""
        if self.status is not MigrationRunStatus.PENDING:
            raise InvalidStateError(
                "only pending migration runs can be moved to needs_review",
                details={"field": "status", "reason": "invalid_transition"},
            )
        cleaned = _clean_reason(reason, field="needs_review_reason")
        at = _ensure_aware(at, field="at") if at is not None else utc_now()
        if at < self.created_at:
            raise InvalidStateError(
                "review timestamp must not be earlier than created_at",
                details={"field": "at", "reason": "invalid_timeline"},
            )
        return replace(
            self,
            status=MigrationRunStatus.NEEDS_REVIEW,
            updated_at=at,
            completed_at=None,
            needs_review_reason=cleaned,
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, repr=False)
class MigrationProductEvidence:
    """逐商品迁移证据（不可变；构造即校验）。

    - 身份/intent（初建即固定）：``run_id`` / ``product_key`` / 单商品源指纹
      ``source_sha256`` / 单商品转换指纹 ``conversion_sha256`` / ``mutation_id`` /
      ``revision_id``（后两者供 C3B 与 Product Apply intent/journal 对账）。
    - 状态与结果：初建必须 ``pending`` 且**无完成字段**；completed 必须携带
      ``product_number``（正整数）与 ``product_sha256`` / ``media_manifest_sha256``
      / ``sku_allocation_sha256`` 三类完成哈希与 ``completed_at``；needs_review
      必须携带受控 ``needs_review_reason`` 且不得伪造完成字段。
    - 时间：``created_at`` / ``updated_at`` / ``completed_at`` 一律 timezone-aware
      UTC；``updated_at >= created_at``，``completed_at >= created_at``。

    ``mark_completed`` / ``mark_needs_review`` 只接受 pending 并返回**新实例**。
    """

    run_id: str
    product_key: str
    source_sha256: str
    conversion_sha256: str
    mutation_id: str
    revision_id: str
    status: MigrationRunStatus = MigrationRunStatus.PENDING
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None
    needs_review_reason: str | None = None
    product_number: int | None = None
    product_sha256: str | None = None
    media_manifest_sha256: str | None = None
    sku_allocation_sha256: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _normalize_identity(self.run_id, field="run_id"))
        object.__setattr__(self, "product_key", _normalize_identity(self.product_key, field="product_key"))
        object.__setattr__(self, "source_sha256", _normalize_sha256(self.source_sha256, field="source_sha256"))
        object.__setattr__(self, "conversion_sha256", _normalize_sha256(self.conversion_sha256, field="conversion_sha256"))
        object.__setattr__(self, "mutation_id", _normalize_identity(self.mutation_id, field="mutation_id"))
        object.__setattr__(self, "revision_id", _normalize_identity(self.revision_id, field="revision_id"))
        status = _normalize_status(self.status)
        object.__setattr__(self, "status", status)
        created_at = _ensure_aware(self.created_at, field="created_at") if self.created_at is not None else utc_now()
        updated_at = _ensure_aware(self.updated_at, field="updated_at") if self.updated_at is not None else created_at
        completed_at = (
            _ensure_aware(self.completed_at, field="completed_at")
            if self.completed_at is not None
            else None
        )
        reason = _clean_optional_reason(self.needs_review_reason, field="needs_review_reason")
        product_number = self.product_number
        if product_number is not None:
            if isinstance(product_number, bool) or not isinstance(product_number, int):
                raise InvalidArgumentError(
                    "product_number must be a positive integer",
                    details={"field": "product_number", "reason": "invalid_type"},
                )
            if product_number < 1:
                raise InvalidArgumentError(
                    "product_number must be a positive integer",
                    details={"field": "product_number", "reason": "out_of_range"},
                )
        product_sha256 = _clean_optional_sha256(self.product_sha256, field="product_sha256")
        media_manifest_sha256 = _clean_optional_sha256(
            self.media_manifest_sha256, field="media_manifest_sha256"
        )
        sku_allocation_sha256 = _clean_optional_sha256(
            self.sku_allocation_sha256, field="sku_allocation_sha256"
        )
        if status is MigrationRunStatus.COMPLETED:
            if (
                completed_at is None
                or product_number is None
                or product_sha256 is None
                or media_manifest_sha256 is None
                or sku_allocation_sha256 is None
            ):
                raise InvalidStateError(
                    "a completed product evidence requires product_number, the three"
                    " completion hashes and completed_at",
                    details={"field": "status", "reason": "incomplete_completion"},
                )
        elif (
            completed_at is not None
            or product_number is not None
            or product_sha256 is not None
            or media_manifest_sha256 is not None
            or sku_allocation_sha256 is not None
        ):
            raise InvalidStateError(
                "completion fields are only allowed on completed product evidence",
                details={"field": "status", "reason": "completion_on_non_completed"},
            )
        if status is MigrationRunStatus.NEEDS_REVIEW:
            if reason is None:
                raise InvalidArgumentError(
                    "a needs_review product evidence requires a controlled reason",
                    details={"field": "needs_review_reason", "reason": "missing"},
                )
        elif reason is not None:
            raise InvalidStateError(
                "needs_review_reason is only allowed for needs_review product evidence",
                details={"field": "needs_review_reason", "reason": "invalid_status"},
            )
        created_at, updated_at, completed_at = _normalize_timeline(
            created_at=created_at,
            updated_at=updated_at,
            completed_at=completed_at,
            field="completed_at",
        )
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)
        object.__setattr__(self, "completed_at", completed_at)
        object.__setattr__(self, "needs_review_reason", reason)
        object.__setattr__(self, "product_number", product_number)
        object.__setattr__(self, "product_sha256", product_sha256)
        object.__setattr__(self, "media_manifest_sha256", media_manifest_sha256)
        object.__setattr__(self, "sku_allocation_sha256", sku_allocation_sha256)

    def mark_completed(
        self,
        *,
        product_number: object,
        product_sha256: object,
        media_manifest_sha256: object,
        sku_allocation_sha256: object,
        completed_at: datetime | None = None,
    ) -> "MigrationProductEvidence":
        """pending → completed（返回新实例；非 pending 抛 InvalidStateError）。"""
        if self.status is not MigrationRunStatus.PENDING:
            raise InvalidStateError(
                "only pending product evidence can be completed",
                details={"field": "status", "reason": "invalid_transition"},
            )
        at = _ensure_aware(completed_at, field="completed_at") if completed_at is not None else utc_now()
        if at < self.created_at:
            raise InvalidStateError(
                "completed_at must not be earlier than created_at",
                details={"field": "completed_at", "reason": "invalid_timeline"},
            )
        number = _normalize_positive_int(product_number, field="product_number")
        return replace(
            self,
            status=MigrationRunStatus.COMPLETED,
            updated_at=at,
            completed_at=at,
            needs_review_reason=None,
            product_number=number,
            product_sha256=_normalize_sha256(product_sha256, field="product_sha256"),
            media_manifest_sha256=_normalize_sha256(
                media_manifest_sha256, field="media_manifest_sha256"
            ),
            sku_allocation_sha256=_normalize_sha256(
                sku_allocation_sha256, field="sku_allocation_sha256"
            ),
        )

    def mark_needs_review(
        self, *, reason: str, at: datetime | None = None
    ) -> "MigrationProductEvidence":
        """pending → needs_review（返回新实例；需 reason；非 pending 抛 InvalidStateError）。"""
        if self.status is not MigrationRunStatus.PENDING:
            raise InvalidStateError(
                "only pending product evidence can be moved to needs_review",
                details={"field": "status", "reason": "invalid_transition"},
            )
        cleaned = _clean_reason(reason, field="needs_review_reason")
        at = _ensure_aware(at, field="at") if at is not None else utc_now()
        if at < self.created_at:
            raise InvalidStateError(
                "review timestamp must not be earlier than created_at",
                details={"field": "at", "reason": "invalid_timeline"},
            )
        return replace(
            self,
            status=MigrationRunStatus.NEEDS_REVIEW,
            updated_at=at,
            completed_at=None,
            needs_review_reason=cleaned,
            product_number=None,
            product_sha256=None,
            media_manifest_sha256=None,
            sku_allocation_sha256=None,
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)


@runtime_checkable
class MigrationEvidenceRepository(Protocol):
    """迁移运行证据持久化 Port（S2-04C3A；runtime_checkable）。

    写边界均为**同一 SQLite 事务**的原子操作（实现见
    ``infrastructure.sqlite.SQLiteMigrationEvidenceRepository``）：

    - ``create_run(run, items)``：一次事务建档 run + **全量** items（items 严格覆盖
      ``run.product_count``、逐条 ``run_id`` 与 run 一致、``product_key`` 唯一且
      升序、全部 pending）。相同完整 intent（run_id/指纹/商品集合/时间逐字段一致）
      重放返回已存证据且**零重复写**；相同 run_id 对应不同指纹/商品集合稳定冲突。
    - ``get_run`` / ``list_items``：只读；``list_items`` 按 ``product_key`` 升序。
    - ``mark_item_completed`` / ``mark_item_needs_review``：pending → 终态；
      终态同内容重放幂等（不改 updated/completed 时间）；终态不同内容或反向转换
      稳定冲突；run 非 pending 时拒绝（证据不可事后改写）。
    - ``mark_run_completed``：只有全部 items completed 才可 completed；任一 item
      pending/needs_review 时拒绝且不得伪造 completed；同内容重放幂等。
    - ``mark_run_needs_review``：pending → needs_review；终态重放/反向稳定冲突。

    存储行损坏或非 canonical 一律 fail-closed（``ConfigurationError``，reason
    ``corrupt_stored_record``），不猜测、不修复；``completed_at`` / ``at`` 等转换
    时间由调用方显式提供 timezone-aware datetime。本 Port 不自行决定授权或运行
    模式（离线迁移授权与新空目标约束由 C3B 编排负责）。
    """

    def create_run(
        self,
        run: MigrationRunIntent,
        items: Any,
    ) -> tuple[MigrationRunIntent, tuple[MigrationProductEvidence, ...]]:
        """原子建档 run + 全量 items 并返回持久化证据（重放返回已存证据）。"""
        ...

    def get_run(self, run_id: str) -> MigrationRunIntent | None:
        """按 run_id 读取 run 证据；不存在返回 None。"""
        ...

    def list_items(self, run_id: str) -> tuple[MigrationProductEvidence, ...]:
        """按 run_id 读取全部逐商品证据（按 product_key 升序）。"""
        ...

    def mark_item_completed(
        self,
        run_id: str,
        product_key: str,
        *,
        product_number: int,
        product_sha256: str,
        media_manifest_sha256: str,
        sku_allocation_sha256: str,
        completed_at: datetime,
    ) -> MigrationProductEvidence:
        """把某逐商品证据原子转换到 completed（含 product_number 与三类完成哈希）。"""
        ...

    def mark_item_needs_review(
        self,
        run_id: str,
        product_key: str,
        *,
        reason: str,
        at: datetime,
    ) -> MigrationProductEvidence:
        """把某逐商品证据原子转换到 needs_review（受控 reason）。"""
        ...

    def mark_run_completed(
        self, run_id: str, *, completed_at: datetime
    ) -> MigrationRunIntent:
        """在全部 items completed 的前提下把 run 原子转换到 completed。"""
        ...

    def mark_run_needs_review(
        self, run_id: str, *, reason: str, at: datetime
    ) -> MigrationRunIntent:
        """把 run 原子转换到 needs_review（受控 reason）。"""
        ...
