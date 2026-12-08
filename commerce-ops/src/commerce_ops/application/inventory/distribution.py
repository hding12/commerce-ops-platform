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
from commerce_ops.application.channel.fixed_bundle import PACKAGING_KIND_FIXED_BUNDLE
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
    member_key: str | None = None
    packaging_id: str | None = None
    plan_id: str | None = None
    snapshot_seq: int | None = None
    units_per_sale: int = 1
    legacy_backfill_base_units: int = 0
    binding_version_id: str | None = None
    binding_effective_at: datetime | None = None

    def __post_init__(self) -> None:
        for field in ("internal_sku", "channel_account_key", "listing_key", "external_listing_id", "variant_id"):
            object.__setattr__(self, field, _token(getattr(self, field), field))
        if self.external_member_id is not None:
            object.__setattr__(self, "external_member_id", _token(self.external_member_id, "external_member_id"))
        _quantity(self.observed_quantity, "observed_quantity")
        object.__setattr__(self, "queried_at", ensure_aware_datetime(self.queried_at, field="queried_at"))
        for field in ("member_key", "packaging_id", "plan_id", "binding_version_id"):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, _token(value, field))
        _quantity(self.units_per_sale, "units_per_sale", minimum=1)
        if self.snapshot_seq is not None:
            _quantity(self.snapshot_seq, "snapshot_seq", minimum=1)
        _quantity(self.legacy_backfill_base_units, "legacy_backfill_base_units")
        if (self.binding_version_id is None) != (self.binding_effective_at is None):
            raise InvalidArgumentError("listing binding identity is incomplete",
                                       details={"field": "binding_version_id", "reason": "binding_snapshot_invalid"})
        if self.binding_effective_at is not None:
            object.__setattr__(self, "binding_effective_at",
                               ensure_aware_datetime(self.binding_effective_at, field="binding_effective_at"))

    @property
    def confirmed_base_quantity(self) -> int:
        return self.observed_quantity * self.units_per_sale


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
        if (self.quantity_delta % self.link.units_per_sale != 0
                or self.target_quantity != self.link.observed_quantity + self.quantity_delta // self.link.units_per_sale):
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
    bundle_target: "BundleDistributionTarget | None" = None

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
        object.__setattr__(self, "allocation_snapshots", snapshots)
        object.__setattr__(self, "items", tuple(self.items))
        if self.bundle_target is not None:
            if not isinstance(self.bundle_target, BundleDistributionTarget):
                raise InvalidArgumentError("invalid distribution", details={"field": "bundle_target", "reason": "invalid_type"})
            if {row.internal_sku for row in self.bundle_target.components} != set(snapshots):
                raise InvalidArgumentError("invalid distribution", details={"field": "bundle_target", "reason": "component_mismatch"})


@dataclass(frozen=True, slots=True, repr=False)
class DistributionTarget:
    channel_account_key: str
    quantity: int
    listing_key: str | None = None
    member_key: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "channel_account_key", _token(self.channel_account_key, "channel_account_key"))
        _quantity(self.quantity, "quantity")
        for field in ("listing_key", "member_key"):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, _token(value, field))
        if (self.listing_key is None) != (self.member_key is None):
            raise InvalidArgumentError("invalid distribution target", details={"field": "target", "reason": "incomplete_link_identity"})


@dataclass(frozen=True, slots=True, repr=False)
class DistributionPreviewRow:
    internal_sku: str
    targets: tuple[DistributionTarget, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "internal_sku", _token(self.internal_sku, "internal_sku"))
        targets = tuple(self.targets)
        if not targets or len({(target.channel_account_key, target.listing_key, target.member_key) for target in targets}) != len(targets):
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


@dataclass(frozen=True, slots=True, repr=False)
class BundleDistributionPreviewRequest:
    reason: str
    channel_account_key: str
    listing_key: str
    member_key: str
    quantity: int

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise InvalidArgumentError("invalid distribution request", details={"field": "reason", "reason": "required"})
        object.__setattr__(self, "reason", self.reason.strip())
        for field in ("channel_account_key", "listing_key", "member_key"):
            object.__setattr__(self, field, _token(getattr(self, field), field))
        _quantity(self.quantity, "quantity")


@dataclass(frozen=True, slots=True, repr=False)
class BundleDistributionComponent:
    internal_sku: str
    variant_id: str
    quantity_per_set: int
    on_hand: int
    balance_revision: int
    current_link_occupation: int
    target_required: int
    available: int
    reserve_delta: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "internal_sku", _token(self.internal_sku, "internal_sku"))
        object.__setattr__(self, "variant_id", _token(self.variant_id, "variant_id"))
        for field in ("quantity_per_set", "on_hand", "balance_revision", "current_link_occupation", "target_required", "available"):
            _quantity(getattr(self, field), field, minimum=1 if field == "quantity_per_set" else 0)
        if isinstance(self.reserve_delta, bool) or not isinstance(self.reserve_delta, int):
            raise InvalidArgumentError("invalid bundle distribution component", details={"field": "reserve_delta", "reason": "invalid_quantity"})


@dataclass(frozen=True, slots=True, repr=False)
class BundleDistributionTarget:
    channel_account_key: str
    listing_key: str
    member_key: str
    external_listing_id: str
    sale_identity: str
    plan_id: str
    snapshot_seq: int
    packaging_id: str | None
    packaging_name: str | None
    observed_quantity: int
    target_quantity: int
    max_available_sets: int
    components: tuple[BundleDistributionComponent, ...]

    def __post_init__(self) -> None:
        for field in ("channel_account_key", "listing_key", "member_key", "external_listing_id", "sale_identity", "plan_id"):
            object.__setattr__(self, field, _token(getattr(self, field), field))
        for field in ("packaging_id", "packaging_name"):
            value = getattr(self, field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise InvalidArgumentError("invalid bundle distribution target", details={"field": field, "reason": "invalid_value"})
        _quantity(self.snapshot_seq, "snapshot_seq", minimum=1)
        _quantity(self.observed_quantity, "observed_quantity")
        _quantity(self.target_quantity, "target_quantity")
        _quantity(self.max_available_sets, "max_available_sets")
        components = tuple(self.components)
        if not components or len({row.internal_sku for row in components}) != len(components):
            raise InvalidArgumentError("invalid bundle distribution target", details={"field": "components", "reason": "invalid_components"})
        object.__setattr__(self, "components", components)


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

    __slots__ = ("_store", "_source", "_products", "_skus", "_ledger", "_allocation", "_gate", "_clock", "_allow_new_distributions")

    def __init__(self, *, store: InventoryDistributionStore, source: InventoryDistributionSource,
                 products: InventoryProductSource, skus: SkuRegistryPort, ledger: object,
                 allocation: object, maintenance_gate: InventoryWriteGate, clock: object, allow_new_distributions: bool = True) -> None:
        for name, value, port in (("store", store, InventoryDistributionStore),
                                  ("source", source, InventoryDistributionSource),
                                  ("products", products, InventoryProductSource)):
            if not isinstance(value, port):
                raise TypeError(f"{name} does not satisfy its inventory distribution port")
        self._store, self._source, self._products, self._skus, self._ledger = store, source, products, skus, ledger
        if not isinstance(allow_new_distributions, bool):
            raise TypeError("allow_new_distributions must be boolean")
        self._allow_new_distributions = allow_new_distributions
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
                    for _linked_account, listing, member in account_links:
                        if member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
                            channels.append(self._fixed_bundle_channel_row(
                                account, listing, member, sku, alloc, active_variant,
                            ))
                            continue
                        metadata_resolver = getattr(self._source, "get_confirmed_member_packaging", None)
                        metadata = metadata_resolver(account.channel_account_key, listing.listing_key,
                                                     member.member_key) if callable(metadata_resolver) else None
                        occupancy_reader = getattr(self._source, "get_link_occupancy", None)
                        occupancy = occupancy_reader(account.channel_account_key, listing.listing_key,
                                                     member.member_key) if callable(occupancy_reader) else None
                        observed = self._source.read(account, listing, sku)
                        aggregate = alloc or ChannelAllocation(sku, account.channel_account_key, 0, 0)
                        link_reason = _link_sync_reason(
                            internal_sku=sku, metadata=metadata, occupancy=occupancy,
                            observed=observed, aggregate=aggregate, link_count=len(account_links),
                        )
                        reason = ("product_or_variant_archived" if not active_variant else
                                  link_reason or ("unknown_exposure" if aggregate.unknown_exposure_quantity else None))
                        channels.append({
                            "channel_account_key": account.channel_account_key,
                            "listing_key": listing.listing_key, "member_key": member.member_key,
                            "external_member_id": member.external_variant_id,
                            "packaging_id": metadata.get("packaging_id") if isinstance(metadata, Mapping) else None,
                            "snapshot_seq": metadata.get("snapshot_seq") if isinstance(metadata, Mapping) else None,
                            "units_per_sale": metadata.get("units_per_sale") if isinstance(metadata, Mapping) else None,
                            "quantity": observed.quantity, "status": observed.status,
                            "queried_at": observed.observed_at.isoformat(),
                            "confirmed_base_units": (occupancy.get("confirmed_base_units") if isinstance(occupancy, Mapping) else None),
                            "unknown_base_units": (occupancy.get("unknown_base_units") if isinstance(occupancy, Mapping) else None),
                            "confirmed_quantity": alloc.confirmed_quantity if alloc else 0,
                            "unknown_exposure_quantity": alloc.unknown_exposure_quantity if alloc else 0,
                            "can_sync": active_variant and link_reason is None and not aggregate.unknown_exposure_quantity,
                            "reason": reason,
                        })
                    continue
                _linked_account, listing, member = account_links[0]
                if member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
                    channels.append(self._fixed_bundle_channel_row(
                        account, listing, member, sku, alloc, active_variant,
                    ))
                    continue
                observed = self._source.read(account, listing, sku)
                packaging_resolver = getattr(self._source, "get_confirmed_member_packaging", None)
                packaging = packaging_resolver(account.channel_account_key, listing.listing_key,
                                               member.member_key) if callable(packaging_resolver) else None
                occupancy_reader = getattr(self._source, "get_link_occupancy", None)
                link_occupancy = occupancy_reader(account.channel_account_key, listing.listing_key,
                                                  member.member_key) if callable(occupancy_reader) else None
                package_units = packaging.get("units_per_sale") if isinstance(packaging, Mapping) else None
                link_confirmed = link_occupancy.get("confirmed_base_units") if isinstance(link_occupancy, Mapping) else None
                link_unknown = link_occupancy.get("unknown_base_units") if isinstance(link_occupancy, Mapping) else None
                aggregate = alloc or ChannelAllocation(sku, account.channel_account_key, 0, 0)
                link_reason = _link_sync_reason(
                    internal_sku=sku, metadata=packaging, occupancy=link_occupancy,
                    observed=observed, aggregate=aggregate, link_count=1,
                )
                safe_reason = "product_or_variant_archived" if not active_variant else link_reason
                channels.append({
                    "channel_account_key": account.channel_account_key,
                    "quantity": observed.quantity,
                    "status": observed.status,
                    "queried_at": observed.observed_at.isoformat(),
                    "confirmed_quantity": alloc.confirmed_quantity if alloc else 0,
                    "unknown_exposure_quantity": alloc.unknown_exposure_quantity if alloc else 0,
                    "can_sync": active_variant and link_reason is None and not aggregate.unknown_exposure_quantity,
                    "reason": safe_reason or ("unknown_exposure" if aggregate.unknown_exposure_quantity else None),
                    "listing_key": listing.listing_key,
                    "member_key": member.member_key,
                    "external_member_id": member.external_variant_id,
                    "packaging_id": packaging.get("packaging_id") if isinstance(packaging, Mapping) else None,
                    "snapshot_seq": packaging.get("snapshot_seq") if isinstance(packaging, Mapping) else None,
                    "units_per_sale": package_units,
                    "confirmed_base_units": link_confirmed,
                    "unknown_base_units": link_unknown,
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
                                   "internal_skus": [row.internal_sku for row in item.items],
                                   "target_kind": "fixed_bundle" if item.bundle_target else "sku",
                                   "bundle_target": ({
                                       "channel_account_key": item.bundle_target.channel_account_key,
                                       "listing_key": item.bundle_target.listing_key,
                                       "member_key": item.bundle_target.member_key,
                                       "packaging_name": item.bundle_target.packaging_name,
                                   } if item.bundle_target else None)}
                                  for item in sorted(distributions_by_id.values(),
                                                     key=lambda value: (value.created_at, value.distribution_id),
                                                     reverse=True)],
                "capabilities": {"preview": self._allow_new_distributions and ctx.has_capability(Capability.PRODUCT_WRITE),
                                  "confirm": self._allow_new_distributions and ctx.has_capability(Capability.CHANNEL_PUBLISH)}}

    def _fixed_bundle_channel_row(self, account: object, listing: object, member: object,
                                  internal_sku: str, allocation: ChannelAllocation | None,
                                  active_variant: bool) -> dict[str, Any]:
        mapping_reader = getattr(self._source, "get_confirmed_bundle_mapping", None)
        mapping = mapping_reader(account.channel_account_key, listing, member) if callable(mapping_reader) else None
        components = mapping.get("components") if isinstance(mapping, Mapping) else None
        matches = [component for component in components if isinstance(component, Mapping)
                   and component.get("internal_sku") == internal_sku] if isinstance(components, Sequence) else []
        if (not isinstance(mapping, Mapping) or len(matches) != 1
                or mapping.get("channel_account_key") != account.channel_account_key
                or mapping.get("listing_key") != listing.listing_key
                or mapping.get("member_key") != member.member_key
                or mapping.get("external_listing_id") != listing.external_listing_id
                or mapping.get("external_variant_id") != member.external_variant_id
                or mapping.get("sale_identity") != member.sale_identity):
            observed = InventoryChannelRead("blocked", None, listing.external_listing_id,
                                            member.external_variant_id, self._clock.now(),
                                            "fixed_bundle_mapping_unavailable")
            component_quantity = None
            mapping = {}
        else:
            component_quantity = matches[0].get("quantity")
            if isinstance(component_quantity, bool) or not isinstance(component_quantity, int) or component_quantity < 1:
                observed = InventoryChannelRead("blocked", None, listing.external_listing_id,
                                                member.external_variant_id, self._clock.now(),
                                                "fixed_bundle_mapping_unavailable")
                component_quantity = None
                mapping = {}
            else:
                bundle_reader = getattr(self._source, "read_bundle", None)
                observed = (bundle_reader(account, listing, member, mapping)
                            if callable(bundle_reader) else self._source.read(account, listing, internal_sku))

        occupancy_reader = getattr(self._source, "get_fixed_bundle_link_occupancy", None)
        occupancy = (occupancy_reader(account.channel_account_key, listing.listing_key,
                                      member.member_key, internal_sku)
                     if callable(occupancy_reader) and component_quantity is not None else None)
        occupancy_identity = {
            "channel_account_key": account.channel_account_key,
            "listing_key": listing.listing_key,
            "member_key": member.member_key,
            "internal_sku": internal_sku,
        }
        occupancy_facts = {
            "sale_identity": mapping.get("sale_identity"),
            "plan_id": mapping.get("plan_id"),
            "snapshot_seq": mapping.get("snapshot_seq"),
            "component_quantity": component_quantity,
        }
        occupancy_valid = (isinstance(occupancy, Mapping)
                           and isinstance(occupancy.get("identity"), Mapping)
                           and all(occupancy["identity"].get(key) == value
                                   for key, value in occupancy_identity.items())
                           and all(occupancy.get(key) == value for key, value in occupancy_facts.items())
                           and all(
            type(occupancy.get(key)) is int and occupancy.get(key) >= 0
            for key in ("confirmed_base_units", "unknown_base_units")
        ))
        confirmed_base_units = occupancy.get("confirmed_base_units") if occupancy_valid else None
        unknown_base_units = occupancy.get("unknown_base_units") if occupancy_valid else None

        reason = observed.reason
        status = observed.status
        if status == "ok" and occupancy_valid and not unknown_base_units:
            reason = None
        elif reason is None and component_quantity is not None:
            reason = "fixed_bundle_inventory_unsupported"
        if not active_variant:
            reason = "product_or_variant_archived"
        return {
            "channel_account_key": account.channel_account_key,
            "listing_key": listing.listing_key,
            "member_key": member.member_key,
            "external_member_id": member.external_variant_id,
            "packaging_id": mapping.get("packaging_id"),
            "snapshot_seq": mapping.get("snapshot_seq"),
            "plan_id": mapping.get("plan_id"),
            "packaging_kind": PACKAGING_KIND_FIXED_BUNDLE,
            "packaging_name": mapping.get("packaging_name") or member.packaging_name,
            "bundle_components": ([{"internal_sku": component.get("internal_sku"),
                                    "quantity": component.get("quantity")}
                                   for component in components
                                   if isinstance(component, Mapping)]
                                  if isinstance(components, Sequence) else []),
            "component_quantity_per_set": component_quantity,
            "units_per_sale": component_quantity or 1,
            "quantity": observed.quantity,
            "status": status,
            "queried_at": observed.observed_at.isoformat(),
            "confirmed_base_units": confirmed_base_units,
            "unknown_base_units": unknown_base_units,
            "confirmed_quantity": allocation.confirmed_quantity if allocation else 0,
            "unknown_exposure_quantity": allocation.unknown_exposure_quantity if allocation else 0,
            "can_sync": False,
            "can_adjust_bundle": bool(active_variant and status == "ok" and occupancy_valid and not unknown_base_units
                                       and not (allocation and allocation.unknown_exposure_quantity)),
            "reason": reason,
        }

    def preview(self, context: object, product_key: str, request: DistributionPreviewRequest | BundleDistributionPreviewRequest | Mapping[str, Any]) -> dict[str, Any]:
        ctx = self._require_capability(context, Capability.PRODUCT_WRITE)
        if isinstance(request, Mapping):
            request = self._parse_preview_request(request)
        if not isinstance(request, (DistributionPreviewRequest, BundleDistributionPreviewRequest)):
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
            return self._project(existing, self._distribution_version(existing))
        self._gate.require_write_allowed(ctx, "inventory.write")
        if not self._allow_new_distributions:
            raise InvalidStateError("Local stock allocation is retired; use channel stock",
                                    details={"reason": "local_inventory_retired"})
        if isinstance(request, BundleDistributionPreviewRequest):
            return self._preview_bundle(ctx, product, request, distribution_id)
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
            links: dict[tuple[str, str, str], tuple[object, object, object, Mapping[str, Any], InventoryChannelRead, object]] = {}
            for account, listing, member in source_links:
                account_key = account.channel_account_key
                if member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
                    mapping_resolver = getattr(self._source, "get_confirmed_bundle_mapping", None)
                    mapping = mapping_resolver(account_key, listing, member) if callable(mapping_resolver) else None
                    components = mapping.get("components") if isinstance(mapping, Mapping) else None
                    component_matches = [component for component in components if isinstance(component, Mapping)
                                         and component.get("internal_sku") == row.internal_sku] \
                        if isinstance(components, Sequence) else []
                    if (not isinstance(mapping, Mapping) or len(component_matches) != 1
                            or mapping.get("channel_account_key") != account_key
                            or mapping.get("external_listing_id") != listing.external_listing_id
                            or mapping.get("external_variant_id") != member.external_variant_id
                            or mapping.get("listing_key") != listing.listing_key
                            or mapping.get("member_key") != member.member_key
                            or mapping.get("sale_identity") != member.sale_identity):
                        raise ConflictError("the confirmed fixed bundle mapping is unavailable",
                                            details={"field": "targets", "internal_sku": row.internal_sku,
                                                     "channel_account_key": account_key,
                                                     "reason": "fixed_bundle_mapping_unavailable"})
                    component_quantity = component_matches[0].get("quantity")
                    if type(component_quantity) is not int or component_quantity < 1:
                        raise ConflictError("the confirmed fixed bundle mapping is invalid",
                                            details={"field": "targets", "reason": "fixed_bundle_mapping_unavailable"})
                    metadata = {
                        **mapping,
                        "internal_sku": row.internal_sku,
                        "units_per_sale": component_quantity,
                        "component_quantity_per_set": component_quantity,
                        "packaging_kind": PACKAGING_KIND_FIXED_BUNDLE,
                    }
                else:
                    meta_resolver = getattr(self._source, "get_confirmed_member_packaging", None)
                    metadata = meta_resolver(account_key, listing.listing_key, member.member_key) if callable(meta_resolver) else None
                if not isinstance(metadata, Mapping) or metadata.get("internal_sku") != row.internal_sku:
                    raise ConflictError("the confirmed packaging snapshot is unavailable", details={"field": "targets", "channel_account_key": account_key, "listing_key": listing.listing_key, "reason": "packaging_snapshot_unavailable"})
                observed = self._source.read(account, listing, row.internal_sku)
                if not isinstance(observed, InventoryChannelRead):
                    raise ConflictError("a linked channel quantity could not be verified",
                                        details={"field": "internal_sku", "internal_sku": row.internal_sku,
                                                 "channel_account_key": account_key,
                                                 "reason": "channel_read_invalid"})
                if observed.status in {"error", "blocked"}:
                    raise ConflictError("a linked channel is in an unsafe state",
                                        details={"field": "internal_sku", "internal_sku": row.internal_sku,
                                                 "channel_account_key": account_key,
                                                 "reason": observed.reason or observed.status})
                links[(account_key, listing.listing_key, member.member_key)] = (account, listing, member, metadata, observed, None)
            for target in row.targets:
                requested = [values for identity, values in links.items()
                             if identity[0] == target.channel_account_key
                             and (target.listing_key is None or identity[1] == target.listing_key)
                             and (target.member_key is None or identity[2] == target.member_key)]
                if len(requested) == 1 and requested[0][2].packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
                    raise ConflictError("fixed bundles must be adjusted as a whole, not from a single SKU row",
                                        details={"field": "targets", "internal_sku": row.internal_sku,
                                                 "channel_account_key": target.channel_account_key,
                                                 "reason": "fixed_bundle_inventory_read_only"})
            # Preserve account+SKU safety across every linked listing, including
            # links untouched by this request. Legacy attribution is accepted
            # only when one exact link explains its account aggregate.
            for account_key in sorted({identity[0] for identity in links}):
                account_links = [(identity, values) for identity, values in links.items() if identity[0] == account_key]
                aggregate = allocation_by_account.get(account_key, ChannelAllocation(row.internal_sku, account_key, 0, 0))
                for identity, (_account, _listing, _member, metadata, observed, _unused) in account_links:
                    if observed.quantity is None:
                        if metadata.get("packaging_kind") == PACKAGING_KIND_FIXED_BUNDLE:
                            raise ConflictError("a fixed bundle platform quantity could not be verified",
                                                details={"field": "internal_sku", "internal_sku": row.internal_sku,
                                                         "channel_account_key": account_key,
                                                         "reason": observed.reason or "inventory_quantity_unavailable"})
                        continue
                    units = metadata.get("units_per_sale")
                    if isinstance(units, bool) or not isinstance(units, int) or units < 1:
                        raise ConflictError("the confirmed packaging snapshot is invalid", details={"field": "internal_sku", "internal_sku": row.internal_sku, "channel_account_key": account_key, "reason": "packaging_snapshot_invalid"})
                    occupancy_reader = getattr(self._source, "get_link_occupancy", None)
                    if metadata.get("packaging_kind") == PACKAGING_KIND_FIXED_BUNDLE:
                        occupancy_reader = getattr(self._source, "get_fixed_bundle_link_occupancy", None)
                        occupied = (occupancy_reader(*identity, row.internal_sku)
                                    if callable(occupancy_reader) else None)
                        expected_identity = {
                            "channel_account_key": account_key,
                            "listing_key": identity[1],
                            "member_key": identity[2],
                            "internal_sku": row.internal_sku,
                        }
                        expected_facts = {
                            "sale_identity": metadata.get("sale_identity"),
                            "plan_id": metadata.get("plan_id"),
                            "snapshot_seq": metadata.get("snapshot_seq"),
                            "component_quantity": units,
                        }
                        if (not isinstance(occupied, Mapping)
                                or not isinstance(occupied.get("identity"), Mapping)
                                or any(occupied["identity"].get(key) != value
                                       for key, value in expected_identity.items())
                                or any(occupied.get(key) != value
                                       for key, value in expected_facts.items())):
                            raise ConflictError("a fixed bundle's component occupancy is unknown",
                                                details={"field": "internal_sku", "internal_sku": row.internal_sku,
                                                         "channel_account_key": account_key,
                                                         "reason": "link_occupancy_unknown"})
                        confirmed_units = occupied.get("confirmed_base_units")
                        unknown_units = occupied.get("unknown_base_units")
                        if (type(confirmed_units) is not int or confirmed_units < 0
                                or type(unknown_units) is not int or unknown_units < 0
                                or unknown_units or observed.quantity * units != confirmed_units):
                            raise ConflictError("a fixed bundle quantity differs from component occupancy",
                                                details={"field": "internal_sku", "internal_sku": row.internal_sku,
                                                         "channel_account_key": account_key,
                                                         "reason": "quantity_mismatch"})
                        continue
                    occupied = occupancy_reader(*identity) if callable(occupancy_reader) else None
                    if occupied is None:
                        if metadata.get("binding_version_id"):
                            raise ConflictError("the effective binding occupancy is unavailable", details={"field": "targets", "reason": "link_occupancy_unknown"})
                        if observed.quantity and (len(account_links) != 1 or aggregate.unknown_exposure_quantity
                                or observed.quantity * units != aggregate.confirmed_quantity):
                            raise ConflictError("a linked channel quantity cannot be attributed to local occupancy", details={"field": "internal_sku", "internal_sku": row.internal_sku, "channel_account_key": account_key, "reason": "quantity_mismatch"})
                    elif isinstance(occupied, Mapping):
                        if (occupied.get("internal_sku") != row.internal_sku
                                or occupied.get("packaging_id") != metadata.get("packaging_id")
                                or occupied.get("plan_id") != metadata.get("plan_id")
                                or occupied.get("snapshot_seq") != metadata.get("snapshot_seq")
                                or occupied.get("units_per_sale") != units
                                or (metadata.get("binding_version_id") is not None
                                    and occupied.get("binding_version_id") != metadata.get("binding_version_id"))
                                or (metadata.get("binding_effective_at") is not None
                                    and occupied.get("binding_effective_at") != metadata.get("binding_effective_at"))
                                or occupied.get("unknown_base_units") != 0
                                or observed.quantity * units != occupied.get("confirmed_base_units")):
                            raise ConflictError("a linked channel quantity differs from exact link occupancy", details={"field": "internal_sku", "internal_sku": row.internal_sku, "channel_account_key": account_key, "reason": "quantity_mismatch"})
            projected_total = detail.snapshot.confirmed_allocated + detail.snapshot.unknown_exposure
            for target in row.targets:
                candidates = [identity for identity in links if identity[0] == target.channel_account_key
                              and (target.listing_key is None or identity[1] == target.listing_key)
                              and (target.member_key is None or identity[2] == target.member_key)]
                if not candidates:
                    raise InvalidArgumentError("the selected channel link is unavailable", details={"field": "targets", "internal_sku": row.internal_sku, "channel_account_key": target.channel_account_key, "reason": "unknown_channel"})
                if len(candidates) != 1:
                    raise ConflictError("the account has multiple packaging links; select a listing and member", details={"field": "targets", "channel_account_key": target.channel_account_key, "reason": "ambiguous_listing_link"})
                identity = candidates[0]
                account, listing, _member, metadata, observed, _ = links[identity]
                if _member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
                    raise ConflictError("fixed bundles must be adjusted as a whole, not from a single SKU row",
                                        details={"field": "targets", "internal_sku": row.internal_sku,
                                                 "channel_account_key": target.channel_account_key,
                                                 "reason": "fixed_bundle_inventory_read_only"})
                if observed.status != "ok" or observed.quantity is None:
                    raise ConflictError("the selected channel quantity is not safely readable", details={"field": "targets", "internal_sku": row.internal_sku, "channel_account_key": target.channel_account_key, "reason": observed.reason or observed.status})
                current = allocation_by_account.get(
                    target.channel_account_key,
                    ChannelAllocation(row.internal_sku, target.channel_account_key, 0, 0),
                )
                if current.unknown_exposure_quantity:
                    raise ConflictError("the selected channel allocation needs reconciliation", details={"field": "targets", "internal_sku": row.internal_sku, "channel_account_key": target.channel_account_key, "reason": "unknown_exposure"})
                units = metadata.get("units_per_sale")
                if isinstance(units, bool) or not isinstance(units, int) or units < 1:
                    raise ConflictError("the confirmed packaging snapshot is invalid", details={"field": "targets", "reason": "packaging_snapshot_invalid"})
                snapshot_seq = metadata.get("snapshot_seq")
                plan_id, packaging_id = metadata.get("plan_id"), metadata.get("packaging_id")
                if (isinstance(snapshot_seq, bool) or not isinstance(snapshot_seq, int) or snapshot_seq < 1
                        or not isinstance(plan_id, str) or not plan_id.strip()
                        or (packaging_id is not None and (not isinstance(packaging_id, str) or not packaging_id.strip()))):
                    raise ConflictError("the confirmed packaging identity is incomplete", details={"field": "targets", "reason": "packaging_snapshot_invalid"})
                occupancy_reader = getattr(self._source, "get_link_occupancy", None)
                occupied = occupancy_reader(*identity) if callable(occupancy_reader) else None
                legacy_backfill_base_units = 0
                if occupied is None:
                    if metadata.get("binding_version_id"):
                        raise ConflictError("the effective binding occupancy is unavailable", details={"field": "targets", "reason": "link_occupancy_unknown"})
                    if (sum(1 for key_tuple in links if key_tuple[0] == target.channel_account_key) == 1
                            and current.unknown_exposure_quantity == 0
                            and observed.quantity * units == current.confirmed_quantity):
                        # Only a unique legacy listing whose exact observed
                        # quantity equals the aggregate may be attributed.
                        link_confirmed = observed.quantity
                        legacy_backfill_base_units = current.confirmed_quantity
                    else:
                        raise ConflictError("the existing link occupancy cannot be attributed safely", details={"field": "targets", "reason": "link_occupancy_unknown"})
                else:
                    if isinstance(occupied, Mapping):
                        expected_identity = {
                            "internal_sku": row.internal_sku, "packaging_id": metadata.get("packaging_id"),
                    "plan_id": plan_id, "snapshot_seq": snapshot_seq,
                            "units_per_sale": units,
                        }
                        if metadata.get("binding_version_id") is not None:
                            expected_identity["binding_version_id"] = metadata.get("binding_version_id")
                        if metadata.get("binding_effective_at") is not None:
                            expected_identity["binding_effective_at"] = metadata.get("binding_effective_at")
                        if any(occupied.get(key) != value for key, value in expected_identity.items()):
                            raise ConflictError("the link occupancy snapshot differs from the confirmed listing", details={"field": "targets", "reason": "link_snapshot_changed"})
                        confirmed_units = occupied.get("confirmed_base_units")
                        unknown_units = occupied.get("unknown_base_units")
                    else:
                        confirmed_units, unknown_units = occupied
                    if (isinstance(confirmed_units, bool) or not isinstance(confirmed_units, int)
                            or isinstance(unknown_units, bool) or not isinstance(unknown_units, int)):
                        raise ConflictError("the link occupancy is invalid", details={"field": "targets", "reason": "link_occupancy_invalid"})
                    if unknown_units:
                        raise ConflictError("the selected link has unresolved occupancy", details={"field": "targets", "reason": "unknown_exposure"})
                    if confirmed_units % units or observed.quantity != confirmed_units // units:
                        raise ConflictError("the local link occupancy differs from the channel quantity", details={"field": "targets", "reason": "quantity_mismatch"})
                    link_confirmed = confirmed_units // units
                delta = (target.quantity - link_confirmed) * units
                if delta > 0 and not self._is_active_variant(
                    latest_product, assignment_by_sku[row.internal_sku].variant_id
                ):
                    raise ConflictError("archived products and variants cannot receive inventory increases",
                                        details={"field": "internal_sku", "reason": "product_or_variant_archived"})
                projected_total += delta
                if not delta:
                    continue
                observed_at = observed.observed_at
                link = DistributionLink(row.internal_sku, target.channel_account_key, listing.listing_key,
                    listing.external_listing_id, _member.external_variant_id,
                    assignment_by_sku[row.internal_sku].variant_id, observed.quantity, observed_at,
                    member_key=_member.member_key, packaging_id=packaging_id,
                    plan_id=plan_id, snapshot_seq=snapshot_seq,
                    units_per_sale=units,
                    legacy_backfill_base_units=(0 if metadata.get("binding_version_id") else legacy_backfill_base_units),
                    binding_version_id=metadata.get("binding_version_id"),
                    binding_effective_at=_binding_effective_at(metadata.get("binding_effective_at")))
                steps.append(DistributionStep(len(steps), link, target.quantity, delta))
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
        return self._project(distribution, 1)

    def _preview_bundle(self, ctx: ExecutionContext, product: str,
                        request: BundleDistributionPreviewRequest, distribution_id: str) -> dict[str, Any]:
        registered = self._skus.get_product_allocation(product)
        if registered is None:
            raise NotFoundError("the product was not found", details={"field": "product_key", "reason": "not_found"})
        assignments = {row.internal_sku: row for row in registered.assignments}
        matches = []
        for sku in assignments:
            for account, listing, member in self._source.list_links(product, sku):
                if (account.channel_account_key == request.channel_account_key
                        and listing.listing_key == request.listing_key
                        and member.member_key == request.member_key
                        and member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE):
                    matches.append((account, listing, member))
        unique = {(row[0].channel_account_key, row[1].listing_key, row[2].member_key): row for row in matches}
        if len(unique) != 1:
            raise NotFoundError("the fixed bundle link was not found", details={"field": "bundle_target", "reason": "not_found"})
        account, listing, member = next(iter(unique.values()))
        resolver = getattr(self._source, "get_confirmed_bundle_mapping", None)
        mapping = resolver(account.channel_account_key, listing, member) if callable(resolver) else None
        if (not isinstance(mapping, Mapping)
                or any(mapping.get(key) != value for key, value in (
                    ("channel_account_key", account.channel_account_key),
                    ("listing_key", listing.listing_key), ("member_key", member.member_key),
                    ("external_listing_id", listing.external_listing_id),
                    ("external_variant_id", member.external_variant_id),
                    ("sale_identity", member.sale_identity)))):
            raise ConflictError("the confirmed fixed bundle mapping is unavailable",
                                details={"field": "bundle_target", "reason": "fixed_bundle_mapping_unavailable"})
        raw_components = mapping.get("components")
        if not isinstance(raw_components, Sequence) or isinstance(raw_components, (str, bytes)) or not raw_components:
            raise ConflictError("the confirmed fixed bundle components are unavailable",
                                details={"field": "bundle_target", "reason": "fixed_bundle_mapping_unavailable"})
        components: list[BundleDistributionComponent] = []
        revisions: dict[str, int] = {}
        fingerprints: dict[str, str] = {}
        snapshots: dict[str, tuple[ChannelAllocation, ...]] = {}
        items: list[DistributionItem] = []
        by_sku: set[str] = set()
        reader = getattr(self._source, "read_bundle", None)
        if not callable(reader):
            raise ConflictError("the channel does not support fixed bundle inventory reads",
                                details={"field": "bundle_target", "reason": "fixed_bundle_inventory_unsupported"})
        observed = reader(account, listing, member, mapping)
        if not isinstance(observed, InventoryChannelRead) or observed.status != "ok" or observed.quantity is None:
            raise ConflictError("the fixed bundle quantity is not safely readable",
                                details={"field": "bundle_target", "reason": getattr(observed, "reason", None) or "channel_read_unverified"})
        if (observed.external_listing_id != listing.external_listing_id
                or observed.external_member_id != member.external_variant_id):
            raise ConflictError("the fixed bundle link changed",
                                details={"field": "bundle_target", "reason": "listing_link_changed"})
        occupancy_reader = getattr(self._source, "get_fixed_bundle_link_occupancy", None)
        if not callable(occupancy_reader):
            raise ConflictError("the fixed bundle occupancy is unavailable",
                                details={"field": "bundle_target", "reason": "link_occupancy_unknown"})
        latest_product = self._products.get_latest_product(product)
        for raw in raw_components:
            if not isinstance(raw, Mapping):
                raise ConflictError("the confirmed fixed bundle component is invalid",
                                    details={"field": "bundle_target", "reason": "fixed_bundle_mapping_unavailable"})
            sku, per_set = raw.get("internal_sku"), raw.get("quantity")
            if (not isinstance(sku, str) or sku not in assignments or sku in by_sku
                    or type(per_set) is not int or per_set < 1):
                raise ConflictError("the confirmed fixed bundle component is invalid",
                                    details={"field": "bundle_target", "reason": "fixed_bundle_mapping_unavailable"})
            by_sku.add(sku)
            assignment = assignments[sku]
            if not self._is_active_variant(latest_product, assignment.variant_id):
                raise ConflictError("archived products and variants cannot receive inventory increases",
                                    details={"field": "internal_sku", "reason": "product_or_variant_archived"})
            balance = self._ledger.get_balance(sku)
            on_hand = balance.on_hand if isinstance(balance, InventoryBalance) else 0
            revisions[sku] = balance.revision if isinstance(balance, InventoryBalance) else 0
            detail = self._allocation.get_sku_availability(product, sku, ctx)
            if detail.snapshot.unknown_exposure:
                raise ConflictError("the component has unresolved channel exposure",
                                    details={"field": "internal_sku", "reason": "unknown_exposure"})
            allocation_rows = tuple(sorted(detail.accounts, key=lambda row: row.channel_account_key))
            snapshots[sku] = allocation_rows
            fingerprints[sku] = _allocation_fingerprint(allocation_rows)
            occupied = occupancy_reader(account.channel_account_key, listing.listing_key, member.member_key, sku)
            if occupied is None:
                # A confirmed fixed-bundle link must already have an occupancy row,
                # including after it is adjusted to zero. Never infer/rebuild history.
                link_units = None
            elif (not isinstance(occupied, Mapping)
                  or any(occupied.get(key) != value for key, value in (
                      ("channel_account_key", account.channel_account_key),
                      ("listing_key", listing.listing_key), ("member_key", member.member_key),
                      ("internal_sku", sku), ("sale_identity", member.sale_identity),
                      ("plan_id", mapping.get("plan_id")), ("snapshot_seq", mapping.get("snapshot_seq")),
                      ("component_quantity", per_set)))):
                link_units = None
            else:
                confirmed_units = occupied.get("confirmed_base_units")
                unknown_units = occupied.get("unknown_base_units")
                link_units = confirmed_units if type(confirmed_units) is int and type(unknown_units) is int and unknown_units == 0 else None
            if link_units is None or link_units != observed.quantity * per_set:
                raise ConflictError("the fixed bundle quantity differs from component occupancy",
                                    details={"field": "internal_sku", "reason": "quantity_mismatch"})
            # `remaining_publishable` includes every account's occupancy. Add back
            # this exact link's confirmed units to compute its total safe ceiling.
            free_for_link = detail.snapshot.remaining_publishable + link_units
            max_sets = max(0, free_for_link // per_set)
            if request.quantity > max_sets:
                raise ConflictError("the requested bundle quantity exceeds component availability",
                                    details={"field": "bundle_target", "internal_sku": sku,
                                             "reason": "would_over_allocate"})
            delta = (request.quantity - observed.quantity) * per_set
            components.append(BundleDistributionComponent(sku, assignment.variant_id, per_set, on_hand,
                revisions[sku], link_units, request.quantity * per_set, max(0, free_for_link), delta))
            if delta:
                link = DistributionLink(sku, account.channel_account_key, listing.listing_key,
                    listing.external_listing_id, member.external_variant_id, assignment.variant_id,
                    observed.quantity, observed.observed_at, member_key=member.member_key,
                    packaging_id=mapping.get("packaging_id"), plan_id=mapping.get("plan_id"),
                    snapshot_seq=mapping.get("snapshot_seq"), units_per_sale=per_set)
                items.append(DistributionItem(sku, DistributionStatus.PREVIEW,
                                              (DistributionStep(0, link, request.quantity, delta),)))
        if request.quantity == observed.quantity:
            raise InvalidArgumentError("the requested distribution has no changes",
                                       details={"field": "bundle_target", "reason": "no_change"})
        target = BundleDistributionTarget(account.channel_account_key, listing.listing_key, member.member_key,
            listing.external_listing_id, member.sale_identity, str(mapping.get("plan_id")),
            mapping.get("snapshot_seq"), mapping.get("packaging_id"), mapping.get("packaging_name"),
            observed.quantity, request.quantity,
            min(component.available // component.quantity_per_set for component in components),
            tuple(components))
        now = self._clock.now()
        distribution = InventoryDistribution(distribution_id, _derive("operation", ctx.actor, ctx.idempotency_key or ""),
            product, ctx.actor, ctx.idempotency_key or "", request.reason, now, DistributionStatus.PREVIEW,
            revisions, fingerprints, snapshots, tuple(items), target)
        self._store.create(distribution, self._event(ctx, "inventory.distribution.preview", distribution, now))
        return self._project(distribution, 1)

    @staticmethod
    def _same_preview_request(plan: InventoryDistribution, request: DistributionPreviewRequest | BundleDistributionPreviewRequest) -> bool:
        if isinstance(request, BundleDistributionPreviewRequest):
            target = plan.bundle_target
            return (target is not None and plan.reason == request.reason
                    and target.channel_account_key == request.channel_account_key
                    and target.listing_key == request.listing_key
                    and target.member_key == request.member_key
                    and target.target_quantity == request.quantity)
        if plan.bundle_target is not None:
            return False
        if plan.reason != request.reason or len(request.rows) != len(plan.items):
            return False
        persisted_by_sku = {item.internal_sku: item for item in plan.items}
        for row in request.rows:
            item = persisted_by_sku.get(row.internal_sku)
            if item is None or len(row.targets) != len(item.steps):
                return False
            unmatched = list(item.steps)
            for target in row.targets:
                matches = [step for step in unmatched
                           if step.link.channel_account_key == target.channel_account_key
                           and step.target_quantity == target.quantity
                           and (target.listing_key is None or step.link.listing_key == target.listing_key)
                           and (target.member_key is None or step.link.member_key == target.member_key)]
                if len(matches) != 1:
                    return False
                unmatched.remove(matches[0])
        return True

    @staticmethod
    def _parse_preview_request(payload: Mapping[str, Any]) -> DistributionPreviewRequest | BundleDistributionPreviewRequest:
        """解析 API/CLI 共用的纯 dict 合同，未知字段一律拒绝。"""
        if payload.get("target_kind") == "fixed_bundle":
            if set(payload) != {"target_kind", "reason", "bundle_target"} or not isinstance(payload.get("bundle_target"), Mapping):
                raise InvalidArgumentError("invalid distribution request", details={"field": "request", "reason": "invalid_shape"})
            target = payload["bundle_target"]
            if set(target) != {"channel_account_key", "listing_key", "member_key", "quantity"}:
                raise InvalidArgumentError("invalid distribution request", details={"field": "bundle_target", "reason": "invalid_shape"})
            return BundleDistributionPreviewRequest(payload["reason"], target["channel_account_key"],
                                                    target["listing_key"], target["member_key"],
                                                    target["quantity"])
        if set(payload) != {"reason", "rows"} or not isinstance(payload.get("rows"), list):
            raise InvalidArgumentError("invalid distribution request", details={"field": "request", "reason": "invalid_shape"})
        rows: list[DistributionPreviewRow] = []
        for row in payload["rows"]:
            if not isinstance(row, Mapping) or set(row) != {"internal_sku", "targets"} or not isinstance(row.get("targets"), list):
                raise InvalidArgumentError("invalid distribution request", details={"field": "rows", "reason": "invalid_shape"})
            targets: list[DistributionTarget] = []
            for target in row["targets"]:
                if not isinstance(target, Mapping) or not {"channel_account_key", "quantity"} <= set(target) or set(target) - {"channel_account_key", "quantity", "listing_key", "member_key"}:
                    raise InvalidArgumentError("invalid distribution request", details={"field": "targets", "reason": "invalid_shape"})
                targets.append(DistributionTarget(target["channel_account_key"], target["quantity"],
                                                  target.get("listing_key"), target.get("member_key")))
            rows.append(DistributionPreviewRow(row["internal_sku"], tuple(targets)))
        return DistributionPreviewRequest(payload["reason"], tuple(rows))

    def confirm(self, context: object, product_key: str, distribution_id: str) -> dict[str, Any]:
        ctx = self._require_capability(context, Capability.CHANNEL_PUBLISH)
        self._gate.require_write_allowed(ctx, "channel.write")
        plan = self._require_plan(product_key, distribution_id)
        if not self._allow_new_distributions and plan.status == DistributionStatus.PREVIEW:
            raise InvalidStateError("Local stock allocation is retired; use channel stock",
                                    details={"reason": "local_inventory_retired"})
        if ctx.idempotency_key is None:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        self._store.confirm(plan, expected_status=DistributionStatus.PREVIEW,
                            actor_id=ctx.actor, idempotency_key=ctx.idempotency_key,
                            event=self._event(ctx, "inventory.distribution.confirm", plan, self._clock.now()))
        plan = self._require_plan(product_key, distribution_id)
        return self._project(plan, self._distribution_version(plan))

    def get(self, context: object, product_key: str, distribution_id: str) -> dict[str, Any]:
        self._require_capability(context, Capability.READ)
        plan = self._require_plan(product_key, distribution_id)
        return self._project(plan, self._distribution_version(plan))

    def reconcile(self, context: object, product_key: str, distribution_id: str) -> dict[str, Any]:
        ctx = self._require_capability(context, Capability.CHANNEL_PUBLISH)
        self._gate.require_write_allowed(ctx, "channel.write")
        plan = self._require_plan(product_key, distribution_id)
        if ctx.idempotency_key is None:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        self._store.queue_reconcile(plan, actor_id=ctx.actor, idempotency_key=ctx.idempotency_key,
                                    event=self._event(ctx, "inventory.distribution.reconcile", plan, self._clock.now()))
        plan = self._require_plan(product_key, distribution_id)
        return self._project(plan, self._distribution_version(plan))

    def _require_plan(self, product_key: str, distribution_id: str) -> InventoryDistribution:
        key, identity = _token(product_key, "product_key"), _token(distribution_id, "distribution_id")
        plan = self._store.get(identity)
        if plan is None or plan.product_key != key:
            raise NotFoundError("the inventory distribution was not found", details={"field": "distribution_id", "reason": "not_found"})
        return plan

    def _distribution_version(self, plan: InventoryDistribution) -> int:
        reader = getattr(self._store, "get_version", None)
        return reader(plan.distribution_id) if callable(reader) else 1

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
    def _project(cls, plan: InventoryDistribution, version: int = 1) -> dict[str, Any]:
        bundle = plan.bundle_target
        return {
            "distribution_id": plan.distribution_id, "product_key": plan.product_key,
            "status": plan.status.value, "version": version,
            "reason": plan.reason, "created_at": plan.created_at.isoformat(),
            "target_kind": "fixed_bundle" if bundle else "sku",
            "bundle_target": ({
                "channel_account_key": bundle.channel_account_key,
                "listing_key": bundle.listing_key, "member_key": bundle.member_key,
                "external_listing_id": bundle.external_listing_id, "sale_identity": bundle.sale_identity,
                "packaging_id": bundle.packaging_id, "plan_id": bundle.plan_id,
                "snapshot_seq": bundle.snapshot_seq, "packaging_name": bundle.packaging_name,
                "current_quantity": bundle.observed_quantity,
                "target_quantity": bundle.target_quantity,
                "max_available_sets": bundle.max_available_sets,
            } if bundle else None),
            "components": ([{
                "internal_sku": row.internal_sku, "variant_id": row.variant_id,
                "quantity_per_set": row.quantity_per_set, "on_hand": row.on_hand,
                "balance_revision": row.balance_revision,
                "current_link_occupation": row.current_link_occupation,
                "target_required": row.target_required, "available": row.available,
                "reserve_delta": row.reserve_delta,
            } for row in bundle.components] if bundle else []),
            "items": [{"internal_sku": item.internal_sku, "status": item.status.value, "reason": item.reason,
                       "links": [{"channel_account_key": step.link.channel_account_key,
                                  "listing_key": step.link.listing_key,
                                  "member_key": step.link.member_key,
                                  "external_listing_id": step.link.external_listing_id,
                                  "external_member_id": step.link.external_member_id,
                                  "packaging_id": step.link.packaging_id,
                                  "snapshot_seq": step.link.snapshot_seq,
                                  "units_per_sale": step.link.units_per_sale,
                                  "observed_quantity": step.link.observed_quantity,
                                  "queried_at": step.link.queried_at.isoformat()} for step in item.steps],
                       "steps": [{"index": step.step_index, "channel_account_key": step.link.channel_account_key,
                                  "listing_key": step.link.listing_key, "external_member_id": step.link.external_member_id,
                                  "member_key": step.link.member_key, "packaging_id": step.link.packaging_id,
                                  "snapshot_seq": step.link.snapshot_seq, "units_per_sale": step.link.units_per_sale,
                                  "observed_quantity": step.link.observed_quantity, "target_quantity": step.target_quantity,
                                  "delta": step.quantity_delta, "status": step.status.value,
                                  "delta_base_units": step.quantity_delta,
                                  "delta_sale_units": step.quantity_delta // step.link.units_per_sale,
                                  "observed_after": step.observed_after, "reason": step.reason,
                                  "operation": "reconcile" if step.reconcile_only else "sync"} for step in item.steps]}
                      for item in plan.items],
        }


def _link_sync_reason(*, internal_sku: str, metadata: object, occupancy: object,
                      observed: object, aggregate: ChannelAllocation,
                      link_count: int) -> str | None:
    """Match the read projection's sync eligibility to preview's frozen safety checks."""
    if not isinstance(metadata, Mapping) or metadata.get("internal_sku") != internal_sku:
        return "packaging_snapshot_unavailable"
    units = metadata.get("units_per_sale")
    snapshot_seq = metadata.get("snapshot_seq")
    plan_id = metadata.get("plan_id")
    packaging_id = metadata.get("packaging_id")
    if (isinstance(units, bool) or not isinstance(units, int) or units < 1
            or isinstance(snapshot_seq, bool) or not isinstance(snapshot_seq, int) or snapshot_seq < 1
            or not isinstance(plan_id, str) or not plan_id.strip()
            or (packaging_id is not None and (not isinstance(packaging_id, str) or not packaging_id.strip()))):
        return "packaging_snapshot_invalid"
    if not isinstance(observed, InventoryChannelRead):
        return "channel_read_invalid"
    if observed.status != "ok" or observed.quantity is None:
        return observed.reason or observed.status
    if aggregate.unknown_exposure_quantity:
        return "unknown_exposure"
    if occupancy is None:
        if metadata.get("binding_version_id") is not None:
            return "link_occupancy_unknown"
        if link_count == 1 and observed.quantity * units == aggregate.confirmed_quantity:
            return None
        return "link_occupancy_unknown"
    if not isinstance(occupancy, Mapping):
        return "link_occupancy_invalid"
    if metadata.get("binding_version_id") is not None:
        if (occupancy.get("binding_version_id") != metadata.get("binding_version_id")
                or occupancy.get("binding_effective_at") != metadata.get("binding_effective_at")):
            return "link_snapshot_changed"
    identity = {
        "internal_sku": internal_sku,
        "packaging_id": packaging_id,
        "plan_id": plan_id,
        "snapshot_seq": snapshot_seq,
        "units_per_sale": units,
    }
    if any(occupancy.get(key) != value for key, value in identity.items()):
        return "link_snapshot_changed"
    confirmed = occupancy.get("confirmed_base_units")
    unknown = occupancy.get("unknown_base_units")
    if (isinstance(confirmed, bool) or not isinstance(confirmed, int) or confirmed < 0
            or isinstance(unknown, bool) or not isinstance(unknown, int) or unknown < 0):
        return "link_occupancy_invalid"
    if unknown:
        return "unknown_exposure"
    if observed.quantity * units != confirmed:
        return "quantity_mismatch"
    return None


def _binding_effective_at(value: object) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    return None


def _allocation_fingerprint(rows: Sequence[ChannelAllocation]) -> str:
    body = [{"account": row.channel_account_key, "confirmed": row.confirmed_quantity, "unknown": row.unknown_exposure_quantity} for row in rows]
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _derive(kind: str, actor: str, idempotency_key: str) -> str:
    return hashlib.sha256(f"inventory-distribution:{kind}\n{actor}\n{idempotency_key}".encode()).hexdigest()
