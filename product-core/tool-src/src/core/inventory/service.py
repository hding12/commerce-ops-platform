"""Atomic inventory adjustment service."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

from core.inventory.canonical_variants import read_canonical_variants
from core.inventory.models import (
    CanonicalVariant,
    Direction,
    InventoryAdjustmentResult,
    InventoryBalance,
    InventoryError,
    InventoryMovement,
    InventoryReconcileAction,
    InventoryReconcileReport,
    Reason,
)
from runtime.inventory_repository import InventoryRepository
from runtime.product_store import CatalogRepository, ProductStoreError


Clock = Callable[[], str | datetime]
MovementIdFactory = Callable[[], str]


@dataclass(frozen=True, slots=True)
class _AdjustmentRequest:
    product_key: str
    style_key: str
    variant_key: str
    delta: int
    direction: Direction
    reason: Reason
    note: str | None
    actor: str
    idempotency_key: str
    expected_revision: int


class InventoryService:
    """Validate and apply one inventory adjustment atomically."""

    def __init__(
        self,
        catalog_repository: CatalogRepository | None = None,
        inventory_repository: InventoryRepository | None = None,
        *,
        product_repository: CatalogRepository | None = None,
        clock: Clock | None = None,
        movement_id_factory: MovementIdFactory | None = None,
    ) -> None:
        if catalog_repository is not None and product_repository is not None:
            raise ValueError(
                "catalog_repository and product_repository are mutually exclusive"
            )
        resolved_product_repository = catalog_repository or product_repository
        if resolved_product_repository is None:
            raise TypeError("catalog_repository is required")
        if inventory_repository is None:
            raise TypeError("inventory_repository is required")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        if movement_id_factory is not None and not callable(movement_id_factory):
            raise TypeError("movement_id_factory must be callable")

        self.catalog_repository = resolved_product_repository
        self.product_repository = resolved_product_repository
        self.inventory_repository = inventory_repository
        self.clock = _utc_now if clock is None else clock
        self.movement_id_factory = (
            _new_movement_id
            if movement_id_factory is None
            else movement_id_factory
        )

    def adjust(
        self,
        product_key: object,
        style_key: object,
        variant_key: object,
        delta: object,
        direction: object,
        reason: object,
        note: object = None,
        actor: object = None,
        idempotency_key: object = None,
        expected_revision: object = None,
    ) -> InventoryAdjustmentResult:
        request = _normalize_request(
            product_key=product_key,
            style_key=style_key,
            variant_key=variant_key,
            delta=delta,
            direction=direction,
            reason=reason,
            note=note,
            actor=actor,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
        )
        self._validate_product_variant(request)

        try:
            with self.inventory_repository.write_transaction() as connection:
                existing = self.inventory_repository.get_movement_by_idempotency_in_transaction(
                    connection,
                    request.product_key,
                    request.style_key,
                    request.variant_key,
                    request.idempotency_key,
                )
                if existing is not None:
                    return _replay_or_conflict(existing, request)

                balance = self.inventory_repository.get_balance_in_transaction(
                    connection,
                    request.product_key,
                    request.style_key,
                    request.variant_key,
                )
                if balance is None or balance.status != "active":
                    raise _inventory_not_initialized(request)
                if balance.revision != request.expected_revision:
                    raise _concurrency_conflict(
                        request,
                        current_revision=balance.revision,
                    )

                quantity_after = _apply_delta(balance.on_hand, request)
                occurred_at = _normalize_generated_timestamp(self.clock())
                movement_id = _normalize_generated_text(
                    self.movement_id_factory(), "movement_id"
                )
                post_balance = InventoryBalance(
                    product_key=balance.product_key,
                    style_key=balance.style_key,
                    variant_key=balance.variant_key,
                    on_hand=quantity_after,
                    status="active",
                    archived_at=None,
                    revision=request.expected_revision + 1,
                    updated_at=occurred_at,
                )
                movement = InventoryMovement(
                    movement_id=movement_id,
                    product_key=request.product_key,
                    style_key=request.style_key,
                    variant_key=request.variant_key,
                    delta=request.delta,
                    direction=request.direction,
                    reason=request.reason,
                    quantity_before=balance.on_hand,
                    quantity_after=quantity_after,
                    note=request.note,
                    actor=request.actor,
                    idempotency_key=request.idempotency_key,
                    occurred_at=occurred_at,
                    revision_after=post_balance.revision,
                )
                self.inventory_repository.insert_movement(connection, movement)
                if not self.inventory_repository.update_balance_cas(
                    connection,
                    post_balance,
                    request.expected_revision,
                ):
                    raise _concurrency_conflict(
                        request,
                        current_revision=request.expected_revision,
                    )
                return InventoryAdjustmentResult(
                    movement=movement,
                    balance=post_balance,
                    replayed=False,
                )
        except sqlite3.IntegrityError as exc:
            winning_movement = self.inventory_repository.get_movement_by_idempotency(
                request.product_key,
                request.style_key,
                request.variant_key,
                request.idempotency_key,
            )
            if winning_movement is not None:
                return _replay_or_conflict(winning_movement, request)
            raise InventoryError(
                "inventory_integrity_error",
                "库存调整写入违反数据库完整性约束",
            ) from exc

    def _validate_product_variant(self, request: _AdjustmentRequest) -> None:
        variants = self._read_canonical_variants(request.product_key)
        identity = (
            request.product_key,
            request.style_key,
            request.variant_key,
        )
        if not any(
            (variant.product_key, variant.style_key, variant.variant_key) == identity
            for variant in variants
        ):
            raise InventoryError(
                "unknown_variant",
                "canonical 变体不存在",
                {
                    "product_key": request.product_key,
                    "style_key": request.style_key,
                    "variant_key": request.variant_key,
                },
            )

    def _read_canonical_variants(self, product_key: str):
        try:
            product = self.catalog_repository.read(product_key)
        except ProductStoreError:
            raise InventoryError(
                "unknown_product",
                "商品不存在",
                {"product_key": product_key},
            ) from None
        return read_canonical_variants(product)

    def reconcile(
        self,
        product_key: object,
        apply: object = False,
    ) -> InventoryReconcileReport:
        """Plan or atomically apply canonical inventory lifecycle changes."""
        normalized_product_key = _normalize_text(product_key, "product_key")
        if type(apply) is not bool:
            raise InventoryError("invalid_request", "apply 必须为布尔值")

        variants = self._read_canonical_variants(normalized_product_key)
        if not apply:
            balances = self.inventory_repository.list_balances(
                normalized_product_key,
                include_archived=True,
            )
            return _build_reconcile_report(variants, balances)

        try:
            with self.inventory_repository.write_transaction(initialize=True) as connection:
                balances = self.inventory_repository.list_balances_in_transaction(
                    connection,
                    normalized_product_key,
                    include_archived=True,
                )
                report = _build_reconcile_report(variants, balances)
                if report.blocking:
                    return report
                _apply_reconcile_report(
                    connection,
                    report,
                    balances,
                    self.inventory_repository,
                    self.clock,
                )
                return report
        except InventoryError:
            raise
        except sqlite3.IntegrityError as exc:
            raise InventoryError(
                "inventory_integrity_error",
                "库存 reconcile 写入违反数据库完整性约束",
            ) from exc

    def get_canonical_total(self, product_key: object) -> int:
        """Return on-hand stock for current canonical active variants only."""
        normalized_product_key = _normalize_text(product_key, "product_key")
        variants = self._read_canonical_variants(normalized_product_key)
        identities = {
            (variant.product_key, variant.style_key, variant.variant_key)
            for variant in variants
        }
        return sum(
            balance.on_hand
            for balance in self.inventory_repository.list_balances(
                normalized_product_key,
                include_archived=True,
            )
            if balance.status == "active"
            and (
                balance.product_key,
                balance.style_key,
                balance.variant_key,
            )
            in identities
        )


def reconcile_inventory(
    product_key: object,
    apply: object = False,
    *,
    catalog_repository: CatalogRepository | None = None,
    product_repository: CatalogRepository | None = None,
    inventory_repository: InventoryRepository,
    clock: Clock | None = None,
) -> InventoryReconcileReport:
    """Functional entry point backed by ``InventoryService``."""
    return InventoryService(
        catalog_repository=catalog_repository,
        product_repository=product_repository,
        inventory_repository=inventory_repository,
        clock=clock,
    ).reconcile(product_key, apply=apply)


def adjust_inventory(
    product_key: object,
    style_key: object,
    variant_key: object,
    delta: object,
    direction: object,
    reason: object,
    note: object = None,
    actor: object = None,
    idempotency_key: object = None,
    expected_revision: object = None,
    *,
    catalog_repository: CatalogRepository | None = None,
    product_repository: CatalogRepository | None = None,
    inventory_repository: InventoryRepository,
    clock: Clock | None = None,
    movement_id_factory: MovementIdFactory | None = None,
) -> InventoryAdjustmentResult:
    """Functional entry point backed by ``InventoryService``."""
    return InventoryService(
        catalog_repository=catalog_repository,
        product_repository=product_repository,
        inventory_repository=inventory_repository,
        clock=clock,
        movement_id_factory=movement_id_factory,
    ).adjust(
        product_key,
        style_key,
        variant_key,
        delta,
        direction,
        reason,
        note,
        actor,
        idempotency_key,
        expected_revision,
    )


def _build_reconcile_report(
    variants: tuple[CanonicalVariant, ...],
    balances: list[InventoryBalance],
) -> InventoryReconcileReport:
    canonical_identities = {
        (variant.product_key, variant.style_key, variant.variant_key)
        for variant in variants
    }
    balance_by_identity = {
        (balance.product_key, balance.style_key, balance.variant_key): balance
        for balance in balances
    }
    actions: list[InventoryReconcileAction] = []

    for variant in variants:
        identity = (variant.product_key, variant.style_key, variant.variant_key)
        balance = balance_by_identity.get(identity)
        if balance is None:
            actions.append(
                InventoryReconcileAction(
                    "create",
                    variant.product_key,
                    variant.style_key,
                    variant.variant_key,
                    0,
                )
            )
        elif balance.status == "archived":
            actions.append(
                InventoryReconcileAction(
                    "restore",
                    balance.product_key,
                    balance.style_key,
                    balance.variant_key,
                    balance.on_hand,
                )
            )

    orphan_balances = [
        balance
        for identity, balance in balance_by_identity.items()
        if identity not in canonical_identities and balance.status == "active"
    ]
    for balance in sorted(
        orphan_balances,
        key=lambda item: (
            0 if item.on_hand == 0 else 1,
            item.style_key,
            item.variant_key,
        ),
    ):
        actions.append(
            InventoryReconcileAction(
                "archive" if balance.on_hand == 0 else "block_nonzero",
                balance.product_key,
                balance.style_key,
                balance.variant_key,
                balance.on_hand,
            )
        )

    return InventoryReconcileReport(tuple(actions))


def _apply_reconcile_report(
    connection: sqlite3.Connection,
    report: InventoryReconcileReport,
    balances: list[InventoryBalance],
    repository: InventoryRepository,
    clock: Clock,
) -> None:
    balance_by_identity = {
        (balance.product_key, balance.style_key, balance.variant_key): balance
        for balance in balances
    }
    for action in report.actions:
        identity = (action.product_key, action.style_key, action.variant_key)
        current = balance_by_identity.get(identity)
        timestamp = _normalize_generated_timestamp(clock())
        if action.kind == "create":
            repository.insert_balance(
                connection,
                InventoryBalance(
                    product_key=action.product_key,
                    style_key=action.style_key,
                    variant_key=action.variant_key,
                    on_hand=0,
                    status="active",
                    archived_at=None,
                    revision=1,
                    updated_at=timestamp,
                ),
            )
            continue

        if current is None:
            raise InventoryError(
                "inventory_integrity_error",
                "reconcile 计划与库存余额不一致",
            )
        if action.kind == "archive":
            if current.status != "active" or current.on_hand != 0:
                raise InventoryError(
                    "concurrency_conflict",
                    "库存余额在 reconcile 期间发生变化",
                )
            next_balance = InventoryBalance(
                product_key=current.product_key,
                style_key=current.style_key,
                variant_key=current.variant_key,
                on_hand=current.on_hand,
                status="archived",
                archived_at=timestamp,
                revision=current.revision + 1,
                updated_at=timestamp,
            )
        elif action.kind == "restore":
            if current.status != "archived":
                raise InventoryError(
                    "concurrency_conflict",
                    "库存余额在 reconcile 期间发生变化",
                )
            next_balance = InventoryBalance(
                product_key=current.product_key,
                style_key=current.style_key,
                variant_key=current.variant_key,
                on_hand=current.on_hand,
                status="active",
                archived_at=None,
                revision=current.revision + 1,
                updated_at=timestamp,
            )
        else:
            raise InventoryError(
                "inventory_integrity_error",
                "reconcile 包含不可写入的库存动作",
            )

        if not repository.update_balance_cas(connection, next_balance, current.revision):
            raise InventoryError(
                "concurrency_conflict",
                "库存余额在 reconcile 期间发生变化",
            )


def _normalize_request(
    *,
    product_key: object,
    style_key: object,
    variant_key: object,
    delta: object,
    direction: object,
    reason: object,
    note: object,
    actor: object,
    idempotency_key: object,
    expected_revision: object,
) -> _AdjustmentRequest:
    return _AdjustmentRequest(
        product_key=_normalize_text(product_key, "product_key"),
        style_key=_normalize_text(style_key, "style_key"),
        variant_key=_normalize_text(variant_key, "variant_key"),
        delta=_normalize_delta(delta),
        direction=_normalize_direction(direction),
        reason=_normalize_reason(reason),
        note=_normalize_note(note),
        actor=_normalize_text(actor, "actor"),
        idempotency_key=_normalize_text(idempotency_key, "idempotency_key"),
        expected_revision=_normalize_expected_revision(expected_revision),
    )


def _normalize_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InventoryError(
            "invalid_request",
            f"{field_name} 必须为非空字符串",
            {"field": field_name},
        )
    return value.strip()


def _normalize_generated_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InventoryError(
            "internal_error",
            f"{field_name} factory 返回了无效值",
        )
    return value.strip()


def _normalize_delta(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InventoryError("invalid_delta", "delta 必须为正整数")
    return value


def _normalize_expected_revision(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InventoryError("invalid_request", "expected_revision 必须为正整数")
    return value


def _normalize_direction(value: object) -> Direction:
    if isinstance(value, Direction):
        return value
    if isinstance(value, str):
        try:
            return Direction(value.strip())
        except ValueError:
            pass
    raise InventoryError("invalid_request", "direction 无效")


def _normalize_reason(value: object) -> Reason:
    if isinstance(value, Reason):
        return value
    if isinstance(value, str):
        try:
            return Reason(value.strip())
        except ValueError:
            pass
    raise InventoryError("invalid_reason", "reason 无效")


def _normalize_note(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InventoryError("invalid_request", "note 必须为字符串或空值")
    normalized = value.strip()
    return normalized or None


def _apply_delta(on_hand: int, request: _AdjustmentRequest) -> int:
    if request.direction is Direction.INCREASE:
        return on_hand + request.delta
    if request.delta > on_hand:
        raise InventoryError(
            "negative_inventory",
            "库存不能为负数",
            {"on_hand": on_hand, "delta": request.delta},
        )
    return on_hand - request.delta


def _movement_matches(
    movement: InventoryMovement,
    request: _AdjustmentRequest,
) -> bool:
    return (
        movement.product_key == request.product_key
        and movement.style_key == request.style_key
        and movement.variant_key == request.variant_key
        and movement.delta == request.delta
        and movement.direction is request.direction
        and movement.reason is request.reason
        and movement.note == request.note
        and movement.actor == request.actor
        and movement.idempotency_key == request.idempotency_key
        and movement.revision_after - 1 == request.expected_revision
    )


def _replay_or_conflict(
    movement: InventoryMovement,
    request: _AdjustmentRequest,
) -> InventoryAdjustmentResult:
    if not _movement_matches(movement, request):
        raise InventoryError(
            "idempotency_conflict",
            "幂等键已用于不同的库存请求",
            {
                "product_key": request.product_key,
                "style_key": request.style_key,
                "variant_key": request.variant_key,
                "idempotency_key": request.idempotency_key,
            },
        )
    original_balance = InventoryBalance(
        product_key=movement.product_key,
        style_key=movement.style_key,
        variant_key=movement.variant_key,
        on_hand=movement.quantity_after,
        status="active",
        archived_at=None,
        revision=movement.revision_after,
        updated_at=movement.occurred_at,
    )
    return InventoryAdjustmentResult(
        movement=movement,
        balance=original_balance,
        replayed=True,
    )


def _inventory_not_initialized(request: _AdjustmentRequest) -> InventoryError:
    return InventoryError(
        "inventory_not_initialized",
        "库存变体尚未初始化或已归档",
        {
            "product_key": request.product_key,
            "style_key": request.style_key,
            "variant_key": request.variant_key,
        },
    )


def _concurrency_conflict(
    request: _AdjustmentRequest,
    *,
    current_revision: int,
) -> InventoryError:
    return InventoryError(
        "concurrency_conflict",
        "库存 revision 已发生变化",
        {
            "expected_revision": request.expected_revision,
            "current_revision": current_revision,
        },
    )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00",
        "Z",
    )


def _new_movement_id() -> str:
    return uuid4().hex


def _normalize_generated_timestamp(value: str | datetime) -> str:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(
                text[:-1] + "+00:00" if text.endswith("Z") else text
            )
        except ValueError as exc:
            raise InventoryError("internal_error", "clock 返回了无效 ISO-8601 时间") from exc
    else:
        raise InventoryError("internal_error", "clock 返回了无效 ISO-8601 时间")

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InventoryError("internal_error", "clock 不得返回无时区时间")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00",
        "Z",
    )


__all__ = ["InventoryService", "adjust_inventory", "reconcile_inventory"]
