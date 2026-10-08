"""受控渠道库存分配同步合同与 Application 服务。

本模块只定义纯 DTO、窄 Port 和应用规则。所有外部渠道写入由单一 Worker 执行；
确认只保存持久任务。服务不接触 Repository、HTTP 或文件。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts.dto import ensure_aware_datetime
from commerce_ops.application.channel.inventory_adapter import InventoryChannelRead
from commerce_ops.application.inventory.allocation import ChannelAllocation
from commerce_ops.application.inventory.contracts import InventoryBalance
from commerce_ops.application.inventory.service import InventoryWriteGate
from commerce_ops.application.product.sku import SkuRegistryPort

__all__ = [
    "DistributionStatus", "DistributionStepStatus",
    "DistributionLink", "DistributionStep", "DistributionItem", "InventoryDistribution",
    "DistributionTarget", "DistributionPreviewRow", "DistributionPreviewRequest",
    "InventoryDistributionStore", "InventoryDistributionSource", "InventoryDistributionService",
    "InventoryProductSource",
]


class DistributionStatus(StrEnum):
    PREVIEW = "PREVIEW"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    UNKNOWN = "UNKNOWN"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class DistributionStepStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    UNKNOWN = "UNKNOWN"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ch.isspace() for ch in value):
        raise InvalidArgumentError("invalid distribution request", details={"field": field, "reason": "invalid_token"})
    return value.strip()


def _quantity(value: object, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or value > 2_147_483_647:
        raise InvalidArgumentError("invalid distribution request", details={"field": field, "reason": "invalid_quantity"})
    return value


@dataclass(frozen=True, slots=True, repr=False)
class DistributionLink:
    internal_sku: str
    channel_account_key: str
    listing_key: str
    external_listing_id: str
    external_member_id: str | None
    variant_id: str
    observed_quantity: int
    queried_at: datetime

    def __post_init__(self) -> None:
        for field in ("internal_sku", "channel_account_key", "listing_key", "external_listing_id", "variant_id"):
            object.__setattr__(self, field, _token(getattr(self, field), field))
        if self.external_member_id is not None:
            object.__setattr__(self, "external_member_id", _token(self.external_member_id, "external_member_id"))
        _quantity(self.observed_quantity, "observed_quantity")
        object.__setattr__(self, "queried_at", ensure_aware_datetime(self.queried_at, field="queried_at"))


@dataclass(frozen=True, slots=True, repr=False)
class DistributionStep:
    step_index: int
    link: DistributionLink
    target_quantity: int
    quantity_delta: int
    status: DistributionStepStatus = DistributionStepStatus.QUEUED
    observed_after: int | None = None
    reason: str | None = None
    reconcile_only: bool = False

    def __post_init__(self) -> None:
        _quantity(self.step_index, "step_index")
        _quantity(self.target_quantity, "target_quantity")
        if isinstance(self.quantity_delta, bool) or not isinstance(self.quantity_delta, int) or self.quantity_delta == 0:
            raise InvalidArgumentError("invalid distribution step", details={"field": "quantity_delta", "reason": "invalid_delta"})
        if self.target_quantity != self.link.observed_quantity + self.quantity_delta:
            raise InvalidArgumentError("invalid distribution step", details={"field": "target_quantity", "reason": "inconsistent_target"})
        if self.observed_after is not None:
            _quantity(self.observed_after, "observed_after")
        if not isinstance(self.status, DistributionStepStatus):
            raise InvalidArgumentError("invalid distribution step", details={"field": "status", "reason": "invalid_status"})
        if not isinstance(self.reconcile_only, bool):
            raise InvalidArgumentError("invalid distribution step", details={"field": "reconcile_only", "reason": "invalid_type"})


@dataclass(frozen=True, slots=True, repr=False)
class DistributionItem:
    internal_sku: str
    status: DistributionStatus
    steps: tuple[DistributionStep, ...]
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "internal_sku", _token(self.internal_sku, "internal_sku"))
        if not isinstance(self.status, DistributionStatus) or not self.steps:
            raise InvalidArgumentError("invalid distribution item", details={"field": "item", "reason": "invalid_item"})
        if any(step.link.internal_sku != self.internal_sku for step in self.steps):
            raise InvalidArgumentError("invalid distribution item", details={"field": "steps", "reason": "sku_mismatch"})
        object.__setattr__(self, "steps", tuple(self.steps))


@dataclass(frozen=True, slots=True, repr=False)
class InventoryDistribution:
    distribution_id: str
    operation_id: str
    product_key: str
    actor_id: str
    idempotency_key: str
    reason: str
    created_at: datetime
    status: DistributionStatus
    balance_revisions: Mapping[str, int]
    allocation_fingerprints: Mapping[str, str]
    allocation_snapshots: Mapping[str, tuple[ChannelAllocation, ...]]
    items: tuple[DistributionItem, ...]

    def __post_init__(self) -> None:
        for field in ("distribution_id", "operation_id", "product_key", "actor_id", "idempotency_key"):
            object.__setattr__(self, field, _token(getattr(self, field), field))
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise InvalidArgumentError("invalid distribution request", details={"field": "reason", "reason": "required"})
        object.__setattr__(self, "reason", self.reason.strip())
        object.__setattr__(self, "created_at", ensure_aware_datetime(self.created_at, field="created_at"))
        if not isinstance(self.status, DistributionStatus) or not self.items:
            raise InvalidArgumentError("invalid distribution", details={"field": "distribution", "reason": "invalid_distribution"})
        if set(self.balance_revisions) != {item.internal_sku for item in self.items}:
            raise InvalidArgumentError("invalid distribution", details={"field": "balance_revisions", "reason": "sku_mismatch"})
        object.__setattr__(self, "balance_revisions", dict(self.balance_revisions))
        object.__setattr__(self, "allocation_fingerprints", dict(self.allocation_fingerprints))
        snapshots = {sku: tuple(rows) for sku, rows in self.allocation_snapshots.items()}
        if set(snapshots) != {item.internal_sku for item in self.items}:
            raise InvalidArgumentError("invalid distribution", details={"field": "allocation_snapshots", "reason": "sku_mismatch"})
        for sku, rows in snapshots.items():
            if any(not isinstance(row, ChannelAllocation) or row.internal_sku != sku for row in rows):
                raise InvalidArgumentError("invalid distribution", details={"field": "allocation_snapshots", "reason": "invalid_snapshot"})
            if len({row.channel_account_key for row in rows}) != len(rows):
                raise InvalidArgumentError("invalid distribution", details={"field": "allocation_snapshots", "reason": "duplicate_account"})
        object.__setattr__(self, "allocation_snapshots", snapshots)
        object.__setattr__(self, "items", tuple(self.items))


@dataclass(frozen=True, slots=True, repr=False)
class DistributionTarget:
    channel_account_key: str
    quantity: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "channel_account_key", _token(self.channel_account_key, "channel_account_key"))
        _quantity(self.quantity, "quantity")


@dataclass(frozen=True, slots=True, repr=False)
class DistributionPreviewRow:
    internal_sku: str
    targets: tuple[DistributionTarget, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "internal_sku", _token(self.internal_sku, "internal_sku"))
        targets = tuple(self.targets)
        if not targets or len({target.channel_account_key for target in targets}) != len(targets):
            raise InvalidArgumentError("invalid distribution request", details={"field": "targets", "reason": "invalid_targets"})
        object.__setattr__(self, "targets", targets)


@dataclass(frozen=True, slots=True, repr=False)
class DistributionPreviewRequest:
    reason: str
    rows: tuple[DistributionPreviewRow, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise InvalidArgumentError("invalid distribution request", details={"field": "reason", "reason": "required"})
        rows = tuple(self.rows)
        if not rows or len({row.internal_sku for row in rows}) != len(rows):
            raise InvalidArgumentError("invalid distribution request", details={"field": "rows", "reason": "invalid_rows"})
        object.__setattr__(self, "reason", self.reason.strip())
        object.__setattr__(self, "rows", rows)


@runtime_checkable
class InventoryDistributionStore(Protocol):
    def create(self, distribution: InventoryDistribution, event: object) -> None: ...
    def get(self, distribution_id: str) -> InventoryDistribution | None: ...
    def list_recent(self, product_key: str, limit: int = 20) -> Sequence[InventoryDistribution]: ...
    def list_pending(self, product_key: str) -> Sequence[InventoryDistribution]: ...
    def peek_next(self) -> InventoryDistribution | None: ...
    def confirm(self, distribution: InventoryDistribution, *, expected_status: DistributionStatus, actor_id: str, idempotency_key: str, event: object) -> None: ...
    def claim_next(self) -> tuple[InventoryDistribution, DistributionItem, DistributionStep] | None: ...
    def settle_step(self, distribution: InventoryDistribution, item: DistributionItem, step: DistributionStep, allocation: ChannelAllocation, *, expected_balance_revision: int, outcome: str, reason: str | None, event: object) -> None: ...
    def queue_reconcile(self, distribution: InventoryDistribution, *, actor_id: str, idempotency_key: str, event: object) -> None: ...
    def recover_running(self, *, event_factory: object) -> int: ...


@runtime_checkable
class InventoryDistributionSource(Protocol):
    def list_accounts(self) -> Sequence[object]: ...
    def list_links(self, product_key: str, internal_sku: str) -> Sequence[tuple[object, object, object]]: ...
    def read(self, account: object, listing: object, internal_sku: str) -> InventoryChannelRead: ...
    def write(self, account: object, listing: object, internal_sku: str, quantity: int, *, expected_quantity: int) -> object: ...


@runtime_checkable
class InventoryProductSource(Protocol):
    def get_latest_product(self, product_key: str) -> object | None: ...


class InventoryDistributionService:
    """受控预览、Publisher 确认和显式对账应用服务。"""

    __slots__ = ("_store", "_source", "_products", "_skus", "_ledger", "_allocation", "_gate", "_clock")

    def __init__(self, *, store: InventoryDistributionStore, source: InventoryDistributionSource,
                 products: InventoryProductSource, skus: SkuRegistryPort, ledger: object,
                 allocation: object, maintenance_gate: InventoryWriteGate, clock: object) -> None:
        for name, value, port in (("store", store, InventoryDistributionStore),
                                  ("source", source, InventoryDistributionSource),
                                  ("products", products, InventoryProductSource)):
            if not isinstance(value, port):
                raise TypeError(f"{name} does not satisfy its inventory distribution port")
        self._store, self._source, self._products, self._skus, self._ledger = store, source, products, skus, ledger
        self._allocation, self._gate, self._clock = allocation, maintenance_gate, clock

    def channels(self, context: object, product_key: str) -> dict[str, Any]:
        ctx = self._require_capability(context, Capability.READ)
        product = _token(product_key, "product_key")
        allocation = self._skus.get_product_allocation(product)
        if allocation is None:
            raise NotFoundError("the product was not found", details={"field": "product_key", "reason": "not_found"})
        skus = [item.internal_sku for item in allocation.assignments]
        latest_product = self._products.get_latest_product(product)
        assignment_by_sku = {item.internal_sku: item for item in allocation.assignments}
        balances = self._ledger.get_balances(skus) if skus else ()
        rows = []
        accounts = tuple(self._source.list_accounts())
        account_by_key = {account.channel_account_key: account for account in accounts}
        account_labels: dict[str, dict[str, str]] = {}
        batch_links = getattr(self._source, "list_links_for_product", None)
        links_by_sku = batch_links(product, skus) if callable(batch_links) else None
        pending_plans = tuple(self._store.list_pending(product))
        pending_by_sku: dict[str, str] = {}
        for distribution in pending_plans:
            for item in distribution.items:
                if item.status in (DistributionStatus.QUEUED, DistributionStatus.RUNNING, DistributionStatus.UNKNOWN):
                    pending_by_sku.setdefault(item.internal_sku, distribution.distribution_id)
        for sku, balance in zip(skus, balances):
            available = self._allocation.get_sku_availability(product, sku, ctx)
            pending_channel_job = bool(getattr(self._source, "has_pending_job_for_sku", lambda _sku: False)(sku))
            active_variant = self._is_active_variant(latest_product, assignment_by_sku[sku].variant_id)
            channels = []
            links = tuple(links_by_sku.get(sku, ())) if isinstance(links_by_sku, Mapping) else tuple(self._source.list_links(product, sku))
            grouped: dict[str, list[tuple[object, object, object]]] = {}
            for link in links:
                grouped.setdefault(link[0].channel_account_key, []).append(link)
                account = link[0]
                account_labels.setdefault(account.channel_account_key, {
                    "channel_account_key": account.channel_account_key,
                    "account_label": account.display_name, "channel": account.channel.value,
                })
            visible_keys = set(grouped) | {a.channel_account_key for a in available.accounts}
            for account_key in sorted(visible_keys):
                account = account_by_key.get(account_key)
                if account is None:
                    continue
                account_labels.setdefault(account.channel_account_key, {
                    "channel_account_key": account.channel_account_key,
                    "account_label": account.display_name, "channel": account.channel.value,
                })
                alloc = next((a for a in available.accounts if a.channel_account_key == account.channel_account_key), None)
                account_links = grouped.get(account.channel_account_key, [])
                if not account_links:
                    status = "unpublished" if active_variant else "blocked"
                    channels.append({
                        "channel_account_key": account.channel_account_key, "quantity": None,
                        "status": status, "queried_at": None,
                        "confirmed_quantity": alloc.confirmed_quantity if alloc else 0,
                        "unknown_exposure_quantity": alloc.unknown_exposure_quantity if alloc else 0,
                        "can_sync": False, "reason": "no_active_listing" if active_variant else "product_or_variant_archived",
                        "listing_key": None, "external_member_id": None,
                    })
                    continue
                if len(account_links) > 1:
                    # One row per account: duplicate links are an ambiguity state,
                    # never several UI rows that could overwrite one another.
                    channels.append({
                        "channel_account_key": account.channel_account_key, "quantity": None,
                        "status": "blocked", "queried_at": self._clock.now().isoformat(),
                        "confirmed_quantity": alloc.confirmed_quantity if alloc else 0,
                        "unknown_exposure_quantity": alloc.unknown_exposure_quantity if alloc else 0,
                        "can_sync": False, "reason": "ambiguous_listing_link" if active_variant else "product_or_variant_archived",
                        "listing_key": None, "external_member_id": None,
                    })
                    continue
                _linked_account, listing, member = account_links[0]
                observed = self._source.read(account, listing, sku)
                channels.append({
                    "channel_account_key": account.channel_account_key,
                    "quantity": observed.quantity,
                    "status": observed.status,
                    "queried_at": observed.observed_at.isoformat(),
                    "confirmed_quantity": alloc.confirmed_quantity if alloc else 0,
                    "unknown_exposure_quantity": alloc.unknown_exposure_quantity if alloc else 0,
                    "can_sync": active_variant and observed.status == "ok" and (alloc is None or alloc.unknown_exposure_quantity == 0) and observed.quantity == (alloc.confirmed_quantity if alloc else 0),
                    "reason": ("product_or_variant_archived" if not active_variant else observed.reason or ("unknown_exposure" if alloc and alloc.unknown_exposure_quantity else "quantity_mismatch" if observed.quantity != (alloc.confirmed_quantity if alloc else 0) else None)),
                    "listing_key": listing.listing_key,
                    "external_member_id": member.external_variant_id,
                })
            rows.append({"internal_sku": sku, "balance_revision": balance.revision if isinstance(balance, InventoryBalance) else 0,
                         "pending_distribution": sku in pending_by_sku or pending_channel_job,
                         "pending_distribution_id": pending_by_sku.get(sku),
                         "pending_channel_job": pending_channel_job,
                         "channels": channels})
        recent_distributions = tuple(self._store.list_recent(product, 20))
        distributions_by_id = {item.distribution_id: item for item in recent_distributions}
        distributions_by_id.update({item.distribution_id: item for item in pending_plans})
        return {"product_key": product, "accounts": [account_labels[key] for key in sorted(account_labels)], "skus": rows,
                "distributions": [{"distribution_id": item.distribution_id,
                                   "status": item.status.value,
                                   "created_at": item.created_at.isoformat(),
                                   "internal_skus": [row.internal_sku for row in item.items]}
                                  for item in sorted(distributions_by_id.values(),
                                                     key=lambda value: (value.created_at, value.distribution_id),
                                                     reverse=True)],
                "capabilities": {"preview": ctx.has_capability(Capability.PRODUCT_WRITE),
                                  "confirm": ctx.has_capability(Capability.CHANNEL_PUBLISH)}}

    def preview(self, context: object, product_key: str, request: DistributionPreviewRequest | Mapping[str, Any]) -> dict[str, Any]:
        ctx = self._require_capability(context, Capability.PRODUCT_WRITE)
        if isinstance(request, Mapping):
            request = self._parse_preview_request(request)
        if not isinstance(request, DistributionPreviewRequest):
            raise InvalidArgumentError("invalid distribution request", details={"field": "request", "reason": "invalid_type"})
        product = _token(product_key, "product_key")
        key = ctx.idempotency_key
        if not key:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        distribution_id = _derive("distribution", ctx.actor, key)
        existing = self._store.get(distribution_id)
        if existing is not None:
            if existing.product_key != product or not self._same_preview_request(existing, request):
                raise ConflictError("the idempotency key was already used for different distribution content", details={"reason": "idempotency_conflict"})
            return self._project(existing)
        self._gate.require_write_allowed(ctx, "inventory.write")
        registered = self._skus.get_product_allocation(product)
        sku_set = {item.internal_sku for item in registered.assignments} if registered else set()
        latest_product = self._products.get_latest_product(product)
        assignment_by_sku = {item.internal_sku: item for item in registered.assignments} if registered else {}
        items: list[DistributionItem] = []
        revisions: dict[str, int] = {}
        fingerprints: dict[str, str] = {}
        snapshots: dict[str, tuple[ChannelAllocation, ...]] = {}
        for row in request.rows:
            if row.internal_sku not in sku_set:
                raise NotFoundError("the sku was not found", details={"field": "internal_sku", "reason": "not_found"})
            balance = self._ledger.get_balance(row.internal_sku)
            revisions[row.internal_sku] = balance.revision if isinstance(balance, InventoryBalance) else 0
            detail = self._allocation.get_sku_availability(product, row.internal_sku, ctx)
            allocations = tuple(detail.accounts)
            allocations = tuple(sorted(allocations, key=lambda a: a.channel_account_key))
            snapshots[row.internal_sku] = allocations
            if detail.snapshot.unknown_exposure:
                raise ConflictError("the sku has unresolved channel exposure", details={"field": "internal_sku", "reason": "unknown_exposure"})
            fingerprints[row.internal_sku] = _allocation_fingerprint(allocations)
            allocation_by_account = {a.channel_account_key: a for a in allocations}
            steps: list[DistributionStep] = []
            source_links = tuple(self._source.list_links(product, row.internal_sku))
            links: dict[str, tuple[object, object, object]] = {}
            for account, listing, member in source_links:
                if account.channel_account_key in links:
                    raise ConflictError("the sku has more than one active listing in this channel account", details={"field": "targets", "reason": "ambiguous_listing_link"})
                links[account.channel_account_key] = (account, listing, member)
            # All linked accounts participate in the SKU safety decision, even
            # when the operator changes only a subset. Cache observations so a
            # target account is never queried twice during the same preview.
            observations: dict[str, InventoryChannelRead] = {}
            for account_key, (account, listing, _member) in links.items():
                observed = self._source.read(account, listing, row.internal_sku)
                if not isinstance(observed, InventoryChannelRead):
                    raise ConflictError("a linked channel quantity could not be verified",
                                        details={"field": "internal_sku", "internal_sku": row.internal_sku,
                                                 "channel_account_key": account_key,
                                                 "reason": "channel_read_invalid"})
                observations[account_key] = observed
                if observed.status in {"error", "blocked"}:
                    raise ConflictError("a linked channel is in an unsafe state",
                                        details={"field": "internal_sku", "internal_sku": row.internal_sku,
                                                 "channel_account_key": account_key,
                                                 "reason": observed.reason or observed.status})
                linked_allocation = allocation_by_account.get(
                    account_key, ChannelAllocation(row.internal_sku, account_key, 0, 0)
                )
                if (observed.quantity is not None
                        and observed.quantity != linked_allocation.confirmed_quantity):
                    raise ConflictError("a linked channel quantity differs from confirmed local occupancy",
                                        details={"field": "internal_sku", "internal_sku": row.internal_sku,
                                                 "channel_account_key": account_key,
                                                 "reason": "quantity_mismatch"})
            projected_total = detail.snapshot.confirmed_allocated + detail.snapshot.unknown_exposure
            for target in row.targets:
                if target.channel_account_key not in links:
                    raise InvalidArgumentError("the selected channel link is unavailable", details={"field": "targets", "internal_sku": row.internal_sku, "channel_account_key": target.channel_account_key, "reason": "unknown_channel"})
                account, listing, _member = links[target.channel_account_key]
                observed = observations[target.channel_account_key]
                if observed.status != "ok" or observed.quantity is None:
                    raise ConflictError("the selected channel quantity is not safely readable", details={"field": "targets", "internal_sku": row.internal_sku, "channel_account_key": target.channel_account_key, "reason": observed.reason or observed.status})
                current = allocation_by_account.get(
                    target.channel_account_key,
                    ChannelAllocation(row.internal_sku, target.channel_account_key, 0, 0),
                )
                if current.unknown_exposure_quantity:
                    raise ConflictError("the selected channel allocation needs reconciliation", details={"field": "targets", "internal_sku": row.internal_sku, "channel_account_key": target.channel_account_key, "reason": "unknown_exposure"})
                if observed.quantity != current.confirmed_quantity:
                    raise ConflictError("the local allocation differs from the channel quantity", details={"field": "targets", "internal_sku": row.internal_sku, "channel_account_key": target.channel_account_key, "reason": "quantity_mismatch"})
                delta = target.quantity - current.confirmed_quantity
                if delta > 0 and not self._is_active_variant(
                    latest_product, assignment_by_sku[row.internal_sku].variant_id
                ):
                    raise ConflictError("archived products and variants cannot receive inventory increases",
                                        details={"field": "internal_sku", "reason": "product_or_variant_archived"})
                projected_total += delta
                if not delta:
                    continue
                observed_at = observed.observed_at
                steps.append(DistributionStep(len(steps), DistributionLink(row.internal_sku, target.channel_account_key, listing.listing_key, listing.external_listing_id, _member.external_variant_id, assignment_by_sku[row.internal_sku].variant_id, observed.quantity, observed_at), target.quantity, delta))
            steps.sort(key=lambda step: (step.quantity_delta > 0, step.step_index))
            steps = [DistributionStep(index, step.link, step.target_quantity, step.quantity_delta) for index, step in enumerate(steps)]
            if not steps:
                raise InvalidArgumentError("the requested distribution has no changes", details={"field": "targets", "reason": "no_change"})
            if projected_total > detail.snapshot.on_hand:
                raise ConflictError("the distribution would exceed on-hand inventory", details={"field": "targets", "reason": "would_over_allocate"})
            items.append(DistributionItem(row.internal_sku, DistributionStatus.PREVIEW, tuple(steps)))
        now = self._clock.now()
        distribution = InventoryDistribution(distribution_id, _derive("operation", ctx.actor, key), product, ctx.actor, key, request.reason, now, DistributionStatus.PREVIEW, revisions, fingerprints, snapshots, tuple(items))
        self._store.create(distribution, self._event(ctx, "inventory.distribution.preview", distribution, now))
        return self._project(distribution)

    @staticmethod
    def _same_preview_request(plan: InventoryDistribution, request: DistributionPreviewRequest) -> bool:
        requested = {
            row.internal_sku: {target.channel_account_key: target.quantity for target in row.targets}
            for row in request.rows
        }
        persisted = {
            item.internal_sku: {step.link.channel_account_key: step.target_quantity for step in item.steps}
            for item in plan.items
        }
        return plan.reason == request.reason and requested == persisted

    @staticmethod
    def _parse_preview_request(payload: Mapping[str, Any]) -> DistributionPreviewRequest:
        """解析 API/CLI 共用的纯 dict 合同，未知字段一律拒绝。"""
        if set(payload) != {"reason", "rows"} or not isinstance(payload.get("rows"), list):
            raise InvalidArgumentError("invalid distribution request", details={"field": "request", "reason": "invalid_shape"})
        rows: list[DistributionPreviewRow] = []
        for row in payload["rows"]:
            if not isinstance(row, Mapping) or set(row) != {"internal_sku", "targets"} or not isinstance(row.get("targets"), list):
                raise InvalidArgumentError("invalid distribution request", details={"field": "rows", "reason": "invalid_shape"})
            targets: list[DistributionTarget] = []
            for target in row["targets"]:
                if not isinstance(target, Mapping) or set(target) != {"channel_account_key", "quantity"}:
                    raise InvalidArgumentError("invalid distribution request", details={"field": "targets", "reason": "invalid_shape"})
                targets.append(DistributionTarget(target["channel_account_key"], target["quantity"]))
            rows.append(DistributionPreviewRow(row["internal_sku"], tuple(targets)))
        return DistributionPreviewRequest(payload["reason"], tuple(rows))

    def confirm(self, context: object, product_key: str, distribution_id: str) -> dict[str, Any]:
        ctx = self._require_capability(context, Capability.CHANNEL_PUBLISH)
        self._gate.require_write_allowed(ctx, "channel.write")
        plan = self._require_plan(product_key, distribution_id)
        if ctx.idempotency_key is None:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        self._store.confirm(plan, expected_status=DistributionStatus.PREVIEW,
                            actor_id=ctx.actor, idempotency_key=ctx.idempotency_key,
                            event=self._event(ctx, "inventory.distribution.confirm", plan, self._clock.now()))
        return self._project(self._require_plan(product_key, distribution_id))

    def get(self, context: object, product_key: str, distribution_id: str) -> dict[str, Any]:
        self._require_capability(context, Capability.READ)
        return self._project(self._require_plan(product_key, distribution_id))

    def reconcile(self, context: object, product_key: str, distribution_id: str) -> dict[str, Any]:
        ctx = self._require_capability(context, Capability.CHANNEL_PUBLISH)
        self._gate.require_write_allowed(ctx, "channel.write")
        plan = self._require_plan(product_key, distribution_id)
        if ctx.idempotency_key is None:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        self._store.queue_reconcile(plan, actor_id=ctx.actor, idempotency_key=ctx.idempotency_key,
                                    event=self._event(ctx, "inventory.distribution.reconcile", plan, self._clock.now()))
        return self._project(self._require_plan(product_key, distribution_id))

    def _require_plan(self, product_key: str, distribution_id: str) -> InventoryDistribution:
        key, identity = _token(product_key, "product_key"), _token(distribution_id, "distribution_id")
        plan = self._store.get(identity)
        if plan is None or plan.product_key != key:
            raise NotFoundError("the inventory distribution was not found", details={"field": "distribution_id", "reason": "not_found"})
        return plan

    @staticmethod
    def _is_active_variant(product: object | None, variant_id: str) -> bool:
        """最新 Revision 中商品、Style、Variant 均活动时才允许增加占用。"""
        if product is None or getattr(product, "status", None) != "active":
            return False
        matches = []
        for style in getattr(product, "styles", ()):
            for variant in getattr(style, "variants", ()):
                if getattr(variant, "variant_id", None) == variant_id:
                    matches.append((style, variant))
        if len(matches) != 1:
            return False
        style, variant = matches[0]
        return getattr(style, "status", None) == "active" and getattr(variant, "status", None) == "active"

    @staticmethod
    def _require_capability(context: object, capability: Capability) -> ExecutionContext:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError("a valid execution context is required", details={"field": "context", "reason": "invalid_type"})
        if not context.has_capability(capability):
            raise PermissionDeniedError("the caller lacks the required capability", details={"reason": "capability_required"})
        return context

    @staticmethod
    def _event(context: ExecutionContext, action: str, plan: InventoryDistribution, at: datetime) -> object:
        from commerce_ops.application.audit import AuditEvent, AuditResult
        return AuditEvent.from_context(
            context,
            event_id=_derive(f"audit-{action.rsplit('.', 1)[-1]}", context.actor,
                             context.idempotency_key or plan.distribution_id),
            action=action,
            object_type="inventory.distribution",
            object_id=plan.distribution_id,
            result=AuditResult.SUCCESS,
            change_summary={"status": plan.status.value, "sku_count": len(plan.items)},
            reason=plan.reason,
            occurred_at=at,
        )

    @classmethod
    def _project(cls, plan: InventoryDistribution) -> dict[str, Any]:
        return {
            "distribution_id": plan.distribution_id, "product_key": plan.product_key,
            "status": plan.status.value, "reason": plan.reason, "created_at": plan.created_at.isoformat(),
            "items": [{"internal_sku": item.internal_sku, "status": item.status.value, "reason": item.reason,
                       "links": [{"channel_account_key": step.link.channel_account_key,
                                  "listing_key": step.link.listing_key,
                                  "external_listing_id": step.link.external_listing_id,
                                  "external_member_id": step.link.external_member_id,
                                  "observed_quantity": step.link.observed_quantity,
                                  "queried_at": step.link.queried_at.isoformat()} for step in item.steps],
                       "steps": [{"index": step.step_index, "channel_account_key": step.link.channel_account_key,
                                  "listing_key": step.link.listing_key, "external_member_id": step.link.external_member_id,
                                  "observed_quantity": step.link.observed_quantity, "target_quantity": step.target_quantity,
                                  "delta": step.quantity_delta, "status": step.status.value,
                                  "observed_after": step.observed_after, "reason": step.reason,
                                  "operation": "reconcile" if step.reconcile_only else "sync"} for step in item.steps]}
                      for item in plan.items],
        }


def _allocation_fingerprint(rows: Sequence[ChannelAllocation]) -> str:
    body = [{"account": row.channel_account_key, "confirmed": row.confirmed_quantity, "unknown": row.unknown_exposure_quantity} for row in rows]
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _derive(kind: str, actor: str, idempotency_key: str) -> str:
    return hashlib.sha256(f"inventory-distribution:{kind}\n{actor}\n{idempotency_key}".encode()).hexdigest()
