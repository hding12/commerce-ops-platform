"""历史 per-SKU 渠道占用补偿的 Application 窄面。

这是一次受控的历史数据修复入口：它只接受显式 ``plan_id``，只处理已经有
确定成功结果的 publish Submission，并把可证明属于错误 Submission 的确认占用
按原始 change 逐条扣回。Application 层不读取 SQLite，也不直接操作占用仓储。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.inventory.service import InventoryWriteGate

OCCUPANCY_REPAIR_OPERATION = "channel.occupancy.repair"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


@dataclass(frozen=True, slots=True)
class OccupancyRepairSku:
    """单 SKU 的安全补偿预览（不包含 payload 或渠道响应）。"""

    internal_sku: str
    original: int
    current: int
    correction: int
    after: int
    error_change_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.internal_sku, str) or not self.internal_sku.strip():
            raise _invalid("internal_sku", "invalid", "repair SKU must be a non-empty token")
        values = (self.original, self.current, self.correction, self.after)
        if any(isinstance(v, bool) or not isinstance(v, int) for v in values):
            raise _invalid("quantities", "invalid", "repair quantities must be integers")
        if any(v < 0 for v in (self.original, self.current, self.after)):
            raise _invalid("quantities", "negative", "repair quantities must not be negative")
        if self.after != self.current + self.correction:
            raise _invalid("after", "inconsistent", "repair preview quantities are inconsistent")
        ids = tuple(self.error_change_ids)
        if any(not isinstance(item, str) or not item.strip() for item in ids):
            raise _invalid("error_change_ids", "invalid", "repair references must be non-empty tokens")
        object.__setattr__(self, "internal_sku", self.internal_sku.strip())
        object.__setattr__(self, "error_change_ids", ids)


@dataclass(frozen=True, slots=True)
class OccupancyRepairPreview:
    plan_id: str
    operation_id: str
    skus: tuple[OccupancyRepairSku, ...]
    fingerprint: str

    def __post_init__(self) -> None:
        if not isinstance(self.plan_id, str) or not self.plan_id.strip():
            raise _invalid("plan_id", "invalid", "plan_id must be a non-empty token")
        if not isinstance(self.operation_id, str) or not self.operation_id.strip():
            raise _invalid("operation_id", "invalid", "operation_id must be a non-empty token")
        rows = tuple(self.skus)
        if any(not isinstance(row, OccupancyRepairSku) for row in rows):
            raise _invalid("skus", "invalid", "skus must contain repair rows")
        if len({row.internal_sku for row in rows}) != len(rows):
            raise _invalid("skus", "duplicate", "skus must not contain duplicates")
        if (
            not isinstance(self.fingerprint, str)
            or len(self.fingerprint) != 64
            or any(ch not in "0123456789abcdef" for ch in self.fingerprint)
        ):
            raise _invalid("fingerprint", "invalid", "repair fingerprint is invalid")
        object.__setattr__(self, "plan_id", self.plan_id.strip())
        object.__setattr__(self, "operation_id", self.operation_id.strip())
        object.__setattr__(self, "skus", rows)


@runtime_checkable
class OccupancyRepairRepository(Protocol):
    def preview(self, plan_id: str) -> OccupancyRepairPreview: ...

    def apply(
        self,
        plan_id: str,
        *,
        expected_fingerprint: str | None,
        actor: str,
        reason: str,
    ) -> OccupancyRepairPreview: ...


class OccupancyRepairService:
    """Admin-only preview/apply service for historical occupancy repair."""

    __slots__ = ("_repository", "_maintenance_gate", "_audit")

    def __init__(self, *, repository: OccupancyRepairRepository,
                 maintenance_gate: InventoryWriteGate,
                 audit_repository: AuditEventRepository | None = None) -> None:
        if not isinstance(repository, OccupancyRepairRepository):
            raise _invalid("repository", "invalid_type", "repair repository is invalid")
        if not isinstance(maintenance_gate, InventoryWriteGate):
            raise _invalid("maintenance_gate", "invalid_type", "maintenance gate is invalid")
        if audit_repository is not None and not isinstance(audit_repository, AuditEventRepository):
            raise _invalid("audit_repository", "invalid_type", "audit repository is invalid")
        self._repository = repository
        self._maintenance_gate = maintenance_gate
        self._audit = audit_repository

    @staticmethod
    def _require_admin(context: object) -> ExecutionContext:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", "invalid_type", "context must be an ExecutionContext")
        if not context.has_capability(Capability.ADMIN) or context.source is not Source.CLI:
            raise PermissionDeniedError(
                "historical occupancy repair requires an admin CLI context",
                details={"reason": "admin_cli_required"},
            )
        return context

    @staticmethod
    def _plan_id(plan_id: object) -> str:
        if not isinstance(plan_id, str) or not plan_id.strip() or any(ch.isspace() for ch in plan_id):
            raise _invalid("plan_id", "invalid", "plan_id must be a non-empty token")
        return plan_id.strip()

    def preview(self, context: object, plan_id: object) -> OccupancyRepairPreview:
        """只读预览；不调用写门禁，不写数据库，也不发起渠道请求。"""
        self._require_admin(context)
        return self._repository.preview(self._plan_id(plan_id))

    def apply(
        self,
        context: object,
        plan_id: object,
        *,
        reason: object,
        expected_fingerprint: object | None = None,
    ) -> OccupancyRepairPreview:
        """在写门禁通过后，按事务内最新事实应用历史补偿。"""
        ctx = self._require_admin(context)
        if not isinstance(reason, str) or not reason.strip() or any(ord(ch) < 0x20 for ch in reason):
            raise _invalid("reason", "invalid", "reason must be non-empty and contain no control characters")
        if expected_fingerprint is not None and (
            not isinstance(expected_fingerprint, str)
            or len(expected_fingerprint) != 64
            or any(ch not in "0123456789abcdef" for ch in expected_fingerprint)
        ):
            raise _invalid("expected_fingerprint", "invalid", "expected preview fingerprint is invalid")
        self._maintenance_gate.require_write_allowed(ctx, OCCUPANCY_REPAIR_OPERATION)
        result = self._repository.apply(
            self._plan_id(plan_id),
            expected_fingerprint=expected_fingerprint,
            actor=ctx.actor,
            reason=reason.strip(),
        )
        if self._audit is not None:
            event_id = hashlib.sha256(
                "occupancy-repair-audit\n"
                f"{result.plan_id}\n{result.fingerprint}\n{ctx.actor}\n{reason.strip()}".encode()
            ).hexdigest()
            event = AuditEvent.from_context(
                ctx,
                event_id=f"audit-{event_id}",
                action="channel.occupancy.repair",
                object_type="channel.occupancy.repair",
                object_id=result.plan_id,
                result=AuditResult.SUCCESS,
                reason=reason.strip(),
                change_summary={
                    "plan_id": result.plan_id,
                    "operation_id": result.operation_id,
                    "sku_count": len(result.skus),
                    "fingerprint": result.fingerprint,
                    "sku_refs": [
                        {
                            "internal_sku": row.internal_sku,
                            "error_change_ids": list(row.error_change_ids),
                            "correction": row.correction,
                        }
                        for row in result.skus
                    ],
                },
            )
            existing = self._audit.get(event.event_id)
            if existing is not None:
                self._require_same_audit(existing, event)
                return result
            try:
                self._audit.append(event)
            except ConflictError:
                # A concurrent/replayed append may win the unique event key.  It
                # is a replay only when the persisted event is byte-for-byte
                # equivalent in all stable fields; otherwise surface the drift.
                existing = self._audit.get(event.event_id)
                if existing is None:
                    raise
                self._require_same_audit(existing, event)
        return result

    @staticmethod
    def _require_same_audit(existing: AuditEvent, expected: AuditEvent) -> None:
        if not isinstance(existing, AuditEvent) or any(
            (
                existing.actor != expected.actor,
                existing.source is not expected.source,
                existing.request_id != expected.request_id,
                existing.triggered_by != expected.triggered_by,
                existing.action != expected.action,
                existing.object_type != expected.object_type,
                existing.object_id != expected.object_id,
                existing.result is not expected.result,
                existing.reason != expected.reason,
                existing.change_summary != expected.change_summary,
            )
        ):
            raise ConflictError(
                "the occupancy repair audit event differs from the requested replay",
                details={"reason": "audit_event_mismatch"},
            )

    def repair(
        self, context: object, plan_id: object, *, preview: bool,
        reason: object | None = None, expected_fingerprint: object | None = None,
    ) -> OccupancyRepairPreview:
        """显式 preview/apply 统一入口；``preview`` 必须由调用者明确传入。"""
        if not isinstance(preview, bool):
            raise _invalid("preview", "invalid_type", "preview must be a bool")
        if preview:
            return self.preview(context, plan_id)
        if reason is None:
            raise _invalid("reason", "required", "apply requires a reason")
        return self.apply(
            context,
            plan_id,
            reason=reason,
            expected_fingerprint=expected_fingerprint,
        )
