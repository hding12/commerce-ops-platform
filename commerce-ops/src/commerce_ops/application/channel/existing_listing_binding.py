"""Versioned bindings for already-published listings during a product merge.

This module is the small shared contract for order and inventory consumers. A
binding is effective only from its server-assigned cutover timestamp; before
that instant callers must continue using the frozen listing plan.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from collections.abc import Callable
from typing import Mapping, Protocol

from commerce_ops.application.contracts import Capability, ExecutionContext
from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError

_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise InvalidArgumentError("existing listing binding input is invalid", details={"field": field, "reason": "invalid_value"})
    return value


@dataclass(frozen=True, slots=True)
class SkuMapping:
    source_internal_sku: str
    target_internal_sku: str


@dataclass(frozen=True, slots=True)
class TargetPackagingVersion:
    packaging_id: str
    version: int
    units_per_sale: int


@dataclass(frozen=True, slots=True)
class BatchSourceProduct:
    product_key: str
    revision_id: str


@dataclass(frozen=True, slots=True)
class BatchSkuTarget:
    """Explicit destination for one legacy scalar SKU in a narrow batch."""
    source_internal_sku: str
    target_kind: str
    target_internal_sku: str | None = None
    packaging_id: str | None = None
    packaging_version: int | None = None


@dataclass(frozen=True, slots=True)
class FixedBundleBindingBatchRequest:
    target_product_key: str
    expected_target_revision_id: str
    source_products: tuple[BatchSourceProduct, ...]
    sku_targets: tuple[BatchSkuTarget, ...]
    channel_stock_primary: bool = False

    def binding_sets(self, member, remote_sets: int) -> int:
        retained = member.proven_confirmed_base_units // member.frozen_units_per_sale
        # 单件归并只转移有证明的历史占用，远端可售量不生成新本地占用。
        return retained if self.channel_stock_primary else max(retained, remote_sets)

    @classmethod
    def create(cls, *, target_product_key: object, expected_target_revision_id: object,
               source_products: object, sku_targets: object, channel_stock_primary: bool = False) -> "FixedBundleBindingBatchRequest":
        target = _token(target_product_key, "target_product_key")
        revision = _token(expected_target_revision_id, "expected_target_revision_id")
        if not isinstance(source_products, tuple) or not source_products or any(
            not isinstance(row, BatchSourceProduct) for row in source_products
        ):
            raise InvalidArgumentError("source product revisions are required", details={"field": "source_products", "reason": "invalid_shape"})
        sources = tuple(BatchSourceProduct(_token(row.product_key, "source_product_key"),
                                           _token(row.revision_id, "source_revision_id"))
                        for row in source_products)
        keys = [row.product_key for row in sources]
        if target in keys or len(set(keys)) != len(keys):
            raise InvalidArgumentError("source products must be distinct from the target", details={"field": "source_products", "reason": "duplicate_mapping"})
        if not isinstance(sku_targets, tuple) or not sku_targets or any(not isinstance(row, BatchSkuTarget) for row in sku_targets):
            raise InvalidArgumentError("explicit per-SKU targets are required", details={"field": "sku_targets", "reason": "invalid_shape"})
        normalized: list[BatchSkuTarget] = []
        for row in sku_targets:
            source_sku = _token(row.source_internal_sku, "source_internal_sku")
            if row.target_kind == "single":
                if row.packaging_id is not None or row.packaging_version is not None:
                    raise InvalidArgumentError("single SKU target cannot include a bundle version", details={"field": "sku_targets", "reason": "invalid_target"})
                target_sku = _token(row.target_internal_sku, "target_internal_sku")
                normalized.append(BatchSkuTarget(source_sku, "single", target_sku))
            elif row.target_kind == "fixed_bundle":
                if row.target_internal_sku is not None:
                    raise InvalidArgumentError("fixed bundle target cannot name a representative SKU", details={"field": "sku_targets", "reason": "bundle_sku_forbidden"})
                package = _token(row.packaging_id, "packaging_id")
                version = row.packaging_version
                if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                    raise InvalidArgumentError("fixed bundle version is invalid", details={"field": "packaging_version", "reason": "invalid_value"})
                normalized.append(BatchSkuTarget(source_sku, "fixed_bundle", None, package, version))
            else:
                raise InvalidArgumentError("target kind must be explicit", details={"field": "target_kind", "reason": "invalid_value"})
        if len({row.source_internal_sku for row in normalized}) != len(normalized):
            raise InvalidArgumentError("source SKU targets must be unique", details={"field": "sku_targets", "reason": "duplicate_mapping"})
        if type(channel_stock_primary) is not bool or (channel_stock_primary and (
                any(row.target_kind != "single" for row in normalized)
                or len({row.target_internal_sku for row in normalized}) != len(normalized))):
            raise InvalidArgumentError("channel stock requires one-to-one single SKUs", details={"reason":"invalid_channel_stock_mapping"})
        return cls(target, revision, sources, tuple(normalized), channel_stock_primary)

    def fingerprint(self) -> str:
        body = {
            "target_product_key": self.target_product_key,
            "expected_target_revision_id": self.expected_target_revision_id,
            "source_products": [[row.product_key, row.revision_id] for row in self.source_products],
            "sku_targets": [[row.source_internal_sku, row.target_kind, row.target_internal_sku,
                             row.packaging_id, row.packaging_version] for row in self.sku_targets],
        }
        if self.channel_stock_primary:
            body["channel_stock_primary"] = True
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class BatchRemoteLinkFact:
    channel_account_key: str
    listing_key: str
    member_key: str
    remote_fingerprint: str
    remote_sets: int


@dataclass(frozen=True, slots=True)
class BatchBindingPreview:
    request_fingerprint: str
    evidence_fingerprint: str
    expected_fingerprint: str
    binding_count: int
    capacity_by_target_sku: tuple[tuple[str, int, int], ...]
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BatchBindingLocalFacts:
    revisions: tuple[tuple[str, str], ...]
    members: tuple[BindingMemberFact, ...]
    inventory: tuple[SkuBalanceFact, ...]
    allocations: tuple[AllocationFact, ...]
    unresolved_jobs: int
    unresolved_orders: int
    order_fingerprint: str
    target_sku_variants: tuple[tuple[str, str], ...]
    fixed_bundle_versions: tuple[tuple[str, int, int, tuple[tuple[str, int], ...]], ...]


def build_batch_binding_preview(request: FixedBundleBindingBatchRequest,
                                remote_facts: tuple[BatchRemoteLinkFact, ...],
                                local_facts: BatchBindingLocalFacts) -> BatchBindingPreview:
    """Validate full trusted coverage and derive batch occupancy/CAS evidence."""
    expected_revisions = {row.product_key: row.revision_id for row in request.source_products}
    expected_revisions[request.target_product_key] = request.expected_target_revision_id
    if dict(local_facts.revisions) != expected_revisions:
        raise InvalidArgumentError("a product revision changed after preview", details={"reason": "revision_conflict"})
    if local_facts.unresolved_jobs != 0 or local_facts.unresolved_orders != 0:
        raise InvalidArgumentError("unresolved jobs or orders block batch binding", details={"reason": "unresolved_operations"})
    members = local_facts.members
    member_keys = {(row.channel_account_key, row.listing_key, row.member_key) for row in members}
    remote_keys = {(row.channel_account_key, row.listing_key, row.member_key) for row in remote_facts}
    if not member_keys or len(member_keys) != len(members) or len(remote_keys) != len(remote_facts) or member_keys != remote_keys:
        raise InvalidArgumentError("remote evidence must cover every member exactly once", details={"reason": "incomplete_listing_coverage"})
    if isinstance(local_facts.unresolved_jobs, bool) or not isinstance(local_facts.unresolved_jobs, int) or local_facts.unresolved_jobs < 0:
        raise InvalidArgumentError("unresolved job count is invalid", details={"reason": "invalid_unresolved_count"})
    if isinstance(local_facts.unresolved_orders, bool) or not isinstance(local_facts.unresolved_orders, int) or local_facts.unresolved_orders < 0:
        raise InvalidArgumentError("unresolved order count is invalid", details={"reason": "invalid_unresolved_count"})
    targets = {row.source_internal_sku: row for row in request.sku_targets}
    actual_skus = {row.source_internal_sku for row in members}
    if actual_skus != set(targets):
        raise InvalidArgumentError("every affected listing SKU needs one explicit target", details={"reason": "mapping_incomplete"})
    source_keys = set(expected_revisions) - {request.target_product_key}
    if {row.source_product_key for row in members} != set(expected_revisions):
        raise InvalidArgumentError("all source and target products must have listings in the batch", details={"reason": "product_coverage_mismatch"})
    sku_variants = dict(local_facts.target_sku_variants)
    bundles = {(identity, version): (units, components)
               for identity, version, units, components in local_facts.fixed_bundle_versions}
    remote_by_key = {(row.channel_account_key, row.listing_key, row.member_key): row for row in remote_facts}
    inventory = {row.internal_sku: row for row in local_facts.inventory}
    if len(inventory) != len(local_facts.inventory) or any(row.on_hand < 0 or row.revision < 1 for row in local_facts.inventory):
        raise InvalidArgumentError("inventory evidence is invalid", details={"reason": "invalid_inventory_fact"})
    allocations = {(row.channel_account_key, row.internal_sku): row for row in local_facts.allocations}
    if len(allocations) != len(local_facts.allocations):
        raise InvalidArgumentError("allocation evidence contains duplicate account/SKU rows", details={"reason": "duplicate_allocation_fact"})
    old_by_account_sku: dict[tuple[str, str], int] = {}
    new_by_account_sku: dict[tuple[str, str], int] = {}
    new_target_totals: dict[str, int] = {}
    normalized_targets: list[dict[str, object]] = []
    for member in members:
        for value, field in ((member.channel_account_key, "channel_account_key"), (member.listing_key, "listing_key"),
                             (member.member_key, "member_key"), (member.source_product_key, "source_product_key"),
                             (member.source_internal_sku, "source_internal_sku"), (member.source_variant_key, "source_variant_key"),
                             (member.source_plan_id, "source_plan_id")):
            _token(value, field)
        if member.source_product_key not in expected_revisions or member.source_snapshot_seq < 1 or member.frozen_units_per_sale < 1:
            raise InvalidArgumentError("source listing snapshot is invalid", details={"reason": "frozen_plan_invalid"})
        remote = remote_by_key[(member.channel_account_key, member.listing_key, member.member_key)]
        if (isinstance(remote.remote_sets, bool) or not isinstance(remote.remote_sets, int) or remote.remote_sets < 0
                or not isinstance(remote.remote_fingerprint, str) or not _FINGERPRINT.fullmatch(remote.remote_fingerprint)):
            raise InvalidArgumentError("trusted remote link evidence is invalid", details={"reason": "invalid_remote_fact"})
        target = targets[member.source_internal_sku]
        if target.target_kind == "single":
            target_sku = target.target_internal_sku
            variant = sku_variants.get(target_sku or "")
            if target_sku is None or variant is None:
                raise InvalidArgumentError("single SKU target is not an active target-product SKU", details={"reason": "target_sku_mismatch"})
            components = ((target_sku, 1),)
            package_units = 1
        else:
            package_key = (target.packaging_id or "", target.packaging_version or 0)
            package = bundles.get(package_key)
            if package is None:
                raise InvalidArgumentError("fixed bundle version is not the current active target version", details={"reason": "target_bundle_mismatch"})
            package_units, components = package
            if package_units < 2 or not components or len({sku for sku, _ in components}) != len(components):
                raise InvalidArgumentError("fixed bundle components are invalid", details={"reason": "target_bundle_invalid"})
            if any(sku not in sku_variants or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1 for sku, quantity in components):
                raise InvalidArgumentError("fixed bundle component is not an active target SKU", details={"reason": "target_bundle_component_invalid"})
            if sum(quantity for _, quantity in components) != package_units:
                raise InvalidArgumentError("fixed bundle quantity does not match its components", details={"reason": "target_bundle_quantity_mismatch"})
            target_sku, variant = None, None
        proven = member.proven_confirmed_base_units
        if (isinstance(proven, bool) or not isinstance(proven, int) or proven < 0
                or proven % member.frozen_units_per_sale != 0
                or member.occupancy_proof_source not in {"link_ledger", "successful_publish"}
                or not isinstance(member.occupancy_proof_fingerprint, str)
                or not _FINGERPRINT.fullmatch(member.occupancy_proof_fingerprint)):
            raise InvalidArgumentError("source occupancy lacks exact local proof", details={"reason": "legacy_occupancy_unproven"})
        if request.channel_stock_primary and (member.frozen_units_per_sale != 1 or package_units != 1
                or (member.source_product_key == request.target_product_key and target_sku != member.source_internal_sku)):
            raise InvalidArgumentError("channel stock cannot change units or remap target members", details={"reason":"invalid_channel_stock_mapping"})
        sets = request.binding_sets(member, remote.remote_sets)
        old_key = (member.channel_account_key, member.source_internal_sku)
        old_by_account_sku[old_key] = old_by_account_sku.get(old_key, 0) + proven
        for sku, quantity in components:
            amount = sets * quantity
            new_key = (member.channel_account_key, sku)
            new_by_account_sku[new_key] = new_by_account_sku.get(new_key, 0) + amount
            new_target_totals[sku] = new_target_totals.get(sku, 0) + amount
        normalized_targets.append({"member": asdict(member), "target": asdict(target),
                                   "target_sku": target_sku, "target_variant": variant,
                                   "target_units": package_units, "components": components,
                                   "remote": asdict(remote), "sets": sets})
    affected_sku_names = {sku for _, sku in old_by_account_sku} | set(new_target_totals)
    unknown_by_sku: dict[str, int] = {}
    old_covered: dict[str, int] = {}
    for key, row in allocations.items():
        if isinstance(row.confirmed, bool) or isinstance(row.unknown, bool) or row.confirmed < 0 or row.unknown < 0:
            raise InvalidArgumentError("allocation evidence is invalid", details={"reason": "invalid_allocation_fact"})
        unknown_by_sku[row.internal_sku] = unknown_by_sku.get(row.internal_sku, 0) + row.unknown
        old_covered[row.internal_sku] = old_covered.get(row.internal_sku, 0) + old_by_account_sku.get(key, 0)
        if row.internal_sku in affected_sku_names and row.unknown != 0:
            raise InvalidArgumentError("unknown channel exposure blocks batch binding", details={"reason": "unknown_exposure"})
        if key in old_by_account_sku and row.confirmed != old_by_account_sku[key]:
            raise InvalidArgumentError("link proof does not equal account allocation aggregate", details={"reason": "aggregate_only_exposure"})
    for key, old in old_by_account_sku.items():
        if key not in allocations and old != 0:
            raise InvalidArgumentError("source link lacks an allocation aggregate", details={"reason": "aggregate_only_exposure"})
    capacity: list[tuple[str, int, int]] = []
    for sku, added in sorted(new_target_totals.items()):
        other = sum(row.confirmed for row in local_facts.allocations if row.internal_sku == sku) - old_covered.get(sku, 0)
        if other < 0 or unknown_by_sku.get(sku, 0):
            raise InvalidArgumentError("target allocation cannot be explained", details={"reason": "aggregate_only_exposure"})
        balance = inventory.get(sku)
        if balance is None:
            raise InvalidArgumentError("target SKU inventory balance is missing", details={"reason": "missing_target_balance"})
        used = other + added
        if request.channel_stock_primary:
            if other:
                raise InvalidArgumentError("unrelated target allocation", details={"reason":"aggregate_only_exposure"})
            continue
        if used > balance.on_hand:
            raise InvalidArgumentError("target SKU inventory capacity is insufficient", details={"reason": "target_capacity_exceeded"})
        capacity.append((sku, used, balance.on_hand))
    request_fingerprint = request.fingerprint()
    evidence = {"members": normalized_targets, "revisions": local_facts.revisions,
                "inventory": [asdict(row) for row in local_facts.inventory],
                "allocations": [asdict(row) for row in local_facts.allocations],
                "unresolved_jobs": local_facts.unresolved_jobs,
                "unresolved_orders": local_facts.unresolved_orders,
                "order_fingerprint": local_facts.order_fingerprint}
    evidence_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    evidence_fingerprint = hashlib.sha256(evidence_json.encode("utf-8")).hexdigest()
    expected = hashlib.sha256(f"{request_fingerprint}\0{evidence_fingerprint}".encode()).hexdigest()
    return BatchBindingPreview(request_fingerprint, evidence_fingerprint, expected, len(members), tuple(capacity))


@dataclass(frozen=True, slots=True)
class BatchListingBindingVersion:
    binding_version_id: str
    migration_id: str
    channel_account_key: str
    listing_key: str
    member_key: str
    source_product_key: str
    source_internal_sku: str
    source_variant_key: str
    source_plan_id: str
    source_snapshot_seq: int
    source_units_per_sale: int
    target_product_key: str
    target_kind: str
    target_internal_sku: str | None
    target_variant_key: str | None
    target_packaging_id: str | None
    target_packaging_version: int | None
    target_units_per_sale: int
    components: tuple[tuple[str, int], ...]
    remote_fingerprint: str
    effective_at: datetime


class FixedBundleBindingBatchStore(Protocol):
    def preview_batch(self, *, request: FixedBundleBindingBatchRequest) -> BatchBindingPreview: ...
    def confirm_batch(self, *, context: ExecutionContext, request: FixedBundleBindingBatchRequest,
                      expected_fingerprint: str, write_gate: object, migration_id: str,
                      idempotency_key: str, clock: object) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class LegacyLinkExposure:
    """Trusted remote set quantity paired to a frozen local listing member."""
    member_key: str
    internal_sku: str
    remote_sets: int
    frozen_units_per_sale: int
    target_internal_sku: str
    target_units_per_sale: int


@dataclass(frozen=True, slots=True)
class BindingRemoteLinkFact:
    channel_account_key: str
    listing_key: str
    member_key: str
    remote_fingerprint: str
    remote_sets: int
    remote_units_per_sale: int


@dataclass(frozen=True, slots=True)
class BindingMemberFact:
    channel_account_key: str
    listing_key: str
    member_key: str
    source_product_key: str
    source_internal_sku: str
    source_variant_key: str
    source_plan_id: str
    source_snapshot_seq: int
    frozen_units_per_sale: int
    proven_confirmed_base_units: int | None = None
    occupancy_proof_source: str | None = None
    occupancy_proof_fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class SkuBalanceFact:
    internal_sku: str
    on_hand: int
    revision: int


@dataclass(frozen=True, slots=True)
class AllocationFact:
    channel_account_key: str
    internal_sku: str
    confirmed: int
    unknown: int


@dataclass(frozen=True, slots=True)
class BindingLocalFacts:
    source_revision_id: str
    target_revision_id: str
    members: tuple[BindingMemberFact, ...]
    inventory: tuple[SkuBalanceFact, ...]
    allocations: tuple[AllocationFact, ...]
    unresolved_jobs: int
    unresolved_orders: int
    order_fingerprint: str


class ExistingListingRemoteFactsReader(Protocol):
    """Trusted DI seam for owner-verified channel facts, never request-body data."""
    def __call__(self, request: "BindingMigrationRequest", members: tuple[BindingMemberFact, ...]) -> tuple[BindingRemoteLinkFact, ...]: ...


def build_binding_preview(request: "BindingMigrationRequest", remote_facts: tuple[BindingRemoteLinkFact, ...],
                         local_facts: BindingLocalFacts) -> BindingMigrationPreview:
    """Validate complete link coverage and derive the trusted evidence fingerprint."""
    if local_facts.source_revision_id != request.expected_source_revision_id or local_facts.target_revision_id != request.expected_target_revision_id:
        raise InvalidArgumentError("product revision changed after preview", details={"reason": "revision_conflict"})
    if local_facts.unresolved_jobs != 0 or local_facts.unresolved_orders != 0:
        raise InvalidArgumentError("unresolved channel jobs or orders block binding migration", details={"reason": "unresolved_operations"})
    member_keys = {(row.channel_account_key, row.listing_key, row.member_key) for row in local_facts.members}
    remote_keys = {(row.channel_account_key, row.listing_key, row.member_key) for row in remote_facts}
    if (not member_keys or len(member_keys) != len(local_facts.members)
            or len(remote_keys) != len(remote_facts) or member_keys != remote_keys):
        raise InvalidArgumentError("remote facts must cover every affected listing member exactly once", details={"reason": "incomplete_listing_coverage"})
    if (isinstance(local_facts.unresolved_jobs, bool) or not isinstance(local_facts.unresolved_jobs, int)
            or isinstance(local_facts.unresolved_orders, bool) or not isinstance(local_facts.unresolved_orders, int)
            or local_facts.unresolved_jobs < 0 or local_facts.unresolved_orders < 0):
        raise InvalidArgumentError("unresolved operation count is invalid", details={"reason": "invalid_unresolved_count"})
    mapping = {row.source_internal_sku: row.target_internal_sku for row in request.sku_mappings}
    actual_source_skus = {row.source_internal_sku for row in local_facts.members if row.source_product_key == request.source_product_key}
    if actual_source_skus != set(mapping):
        raise InvalidArgumentError("source SKU mapping must cover every source SKU exactly", details={"reason": "mapping_incomplete"})
    package_by_units = {row.units_per_sale: row for row in request.target_packaging_versions}
    balance = {row.internal_sku: row for row in local_facts.inventory}
    if len(balance) != len(local_facts.inventory) or any(row.on_hand < 0 or row.revision < 1 for row in local_facts.inventory):
        raise InvalidArgumentError("inventory facts are invalid", details={"reason": "invalid_inventory_fact"})
    allocations: dict[tuple[str, str], AllocationFact] = {}
    for row in local_facts.allocations:
        key = (row.channel_account_key, row.internal_sku)
        if key in allocations:
            raise InvalidArgumentError("allocation facts contain duplicate account/SKU rows", details={"reason": "duplicate_allocation_fact"})
        allocations[key] = row
    old_by_account_sku: dict[tuple[str, str], int] = {}
    new_by_account_sku: dict[tuple[str, str], int] = {}
    new_target_sku_totals: dict[str, int] = {}
    remote_by_key = {(row.channel_account_key, row.listing_key, row.member_key): row for row in remote_facts}
    for member in local_facts.members:
        for value, field in ((member.channel_account_key, "channel_account_key"), (member.listing_key, "listing_key"),
                             (member.member_key, "member_key"), (member.source_product_key, "source_product_key"),
                             (member.source_internal_sku, "source_internal_sku"), (member.source_variant_key, "source_variant_key"),
                             (member.source_plan_id, "source_plan_id")):
            _token(value, field)
        if member.source_snapshot_seq < 1:
            raise InvalidArgumentError("frozen listing snapshot reference is invalid", details={"reason": "invalid_snapshot"})
        remote = remote_by_key[(member.channel_account_key, member.listing_key, member.member_key)]
        if (isinstance(remote.remote_sets, bool) or not isinstance(remote.remote_sets, int) or remote.remote_sets < 0
                or isinstance(remote.remote_units_per_sale, bool) or not isinstance(remote.remote_units_per_sale, int)
                or remote.remote_units_per_sale < 2
                or not _FINGERPRINT.fullmatch(remote.remote_fingerprint)):
            raise InvalidArgumentError("trusted remote listing facts are invalid", details={"reason": "invalid_remote_fact"})
        if member.source_product_key == request.source_product_key:
            target_sku = mapping.get(member.source_internal_sku)
            if target_sku is None:
                raise InvalidArgumentError("source SKU mapping is incomplete", details={"reason": "mapping_incomplete"})
        elif member.source_product_key == request.target_product_key:
            target_sku = member.source_internal_sku
        else:
            raise InvalidArgumentError("listing member belongs to an unrelated product", details={"reason": "unexpected_listing_product"})
        if member.frozen_units_per_sale != 1:
            raise InvalidArgumentError("frozen listing units do not match the cutover contract", details={"reason": "legacy_units_mismatch"})
        if isinstance(remote.remote_sets, bool) or not isinstance(remote.remote_sets, int) or remote.remote_sets < 0:
            raise InvalidArgumentError("remote set quantity is invalid", details={"reason": "invalid_remote_quantity"})
        if not isinstance(remote.remote_fingerprint, str) or len(remote.remote_fingerprint) != 64 or any(ch not in "0123456789abcdef" for ch in remote.remote_fingerprint):
            raise InvalidArgumentError("remote identity fingerprint is invalid", details={"reason": "invalid_remote_fingerprint"})
        package = package_by_units.get(remote.remote_units_per_sale)
        if package is None or not 2 <= remote.remote_units_per_sale:
            raise InvalidArgumentError("remote package units lack a matching target package version", details={"reason": "package_version_mismatch"})
        proven_units = member.proven_confirmed_base_units
        if (isinstance(proven_units, bool) or not isinstance(proven_units, int) or proven_units < 0
                or proven_units % member.frozen_units_per_sale != 0
                or member.occupancy_proof_source not in {"link_ledger", "successful_publish"}
                or not isinstance(member.occupancy_proof_fingerprint, str)
                or not _FINGERPRINT.fullmatch(member.occupancy_proof_fingerprint)):
            raise InvalidArgumentError("legacy link occupancy lacks exact local proof", details={"reason": "legacy_occupancy_unproven"})
        old_quantity = proven_units
        retained_sets = proven_units // member.frozen_units_per_sale
        new_quantity = max(retained_sets, remote.remote_sets) * package.units_per_sale
        key = (member.channel_account_key, member.source_internal_sku)
        old_by_account_sku[key] = old_by_account_sku.get(key, 0) + old_quantity
        target_key = (member.channel_account_key, target_sku)
        new_by_account_sku[target_key] = new_by_account_sku.get(target_key, 0) + new_quantity
        new_target_sku_totals[target_sku] = new_target_sku_totals.get(target_sku, 0) + new_quantity
    for key, allocation in allocations.items():
        if (isinstance(allocation.confirmed, bool) or isinstance(allocation.unknown, bool)
                or allocation.confirmed < 0 or allocation.unknown < 0):
            raise InvalidArgumentError("allocation facts are invalid", details={"reason": "invalid_allocation_fact"})
        if allocation.unknown != 0:
            raise InvalidArgumentError("unknown inventory exposure blocks binding migration", details={"reason": "unknown_exposure"})
        if allocation.confirmed != old_by_account_sku.get(key, 0):
            raise InvalidArgumentError("listing members do not prove account allocation aggregate", details={"reason": "aggregate_only_exposure"})
    for key, quantity in old_by_account_sku.items():
        if key not in allocations and quantity != 0:
            raise InvalidArgumentError("listing members lack an allocation aggregate row", details={"reason": "aggregate_only_exposure"})
    other_confirmed: dict[str, int] = {}
    target_unknown: dict[str, int] = {}
    old_target_covered: dict[str, int] = {}
    for allocation in local_facts.allocations:
        old_target_covered[allocation.internal_sku] = old_target_covered.get(allocation.internal_sku, 0) + old_by_account_sku.get((allocation.channel_account_key, allocation.internal_sku), 0)
        target_unknown[allocation.internal_sku] = target_unknown.get(allocation.internal_sku, 0) + allocation.unknown
    for sku in new_target_sku_totals:
        total_current = sum(row.confirmed for row in local_facts.allocations if row.internal_sku == sku)
        other_confirmed[sku] = total_current - old_target_covered.get(sku, 0)
        if other_confirmed[sku] < 0:
            raise InvalidArgumentError("allocation aggregate is below covered listing exposure", details={"reason": "aggregate_only_exposure"})
    capacity = validate_target_capacity(new_confirmed=new_target_sku_totals, other_confirmed=other_confirmed,
                                        unknown_exposure=target_unknown, on_hand={sku: fact.on_hand for sku, fact in balance.items()})
    request_fingerprint = request.fingerprint()
    evidence = {"remote": [asdict(row) for row in sorted(remote_facts, key=lambda item: (item.channel_account_key, item.listing_key, item.member_key))],
                "local": asdict(local_facts), "request_fingerprint": request_fingerprint}
    canonical = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    evidence_fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    expected = hashlib.sha256(f"{request_fingerprint}\0{evidence_fingerprint}".encode()).hexdigest()
    return BindingMigrationPreview(request_fingerprint, evidence_fingerprint, expected, len(local_facts.members), capacity, ())


def prove_legacy_occupancy(links: tuple[LegacyLinkExposure, ...], *,
                           aggregate_confirmed: Mapping[str, int],
                           aggregate_unknown: Mapping[str, int],
                           unresolved_jobs: int) -> dict[str, int]:
    """Return per-SKU confirmed legacy units only when exact aggregate proof holds.

    A missing per-member occupancy row is reconstructible only when the caller
    supplies complete trusted listing coverage and each remote quantity; any
    unknown aggregate or active/unresolved job makes that proof unsafe.
    """
    if unresolved_jobs != 0:
        raise InvalidArgumentError("unresolved channel jobs block binding migration", details={"reason": "unresolved_jobs"})
    if not links or len({row.member_key for row in links}) != len(links):
        raise InvalidArgumentError("complete unique listing-member evidence is required", details={"reason": "incomplete_listing_coverage"})
    old_by_sku: dict[str, int] = {}
    new_by_sku: dict[str, int] = {}
    for row in links:
        _token(row.member_key, "member_key")
        sku = _token(row.internal_sku, "internal_sku")
        target_sku = _token(row.target_internal_sku, "target_internal_sku")
        if isinstance(row.remote_sets, bool) or not isinstance(row.remote_sets, int) or row.remote_sets < 0:
            raise InvalidArgumentError("remote set quantity is invalid", details={"reason": "invalid_remote_quantity"})
        if row.frozen_units_per_sale != 1:
            raise InvalidArgumentError("legacy link units do not match frozen listing facts", details={"reason": "legacy_units_mismatch"})
        if isinstance(row.target_units_per_sale, bool) or not isinstance(row.target_units_per_sale, int) or row.target_units_per_sale < 2:
            raise InvalidArgumentError("target packaging units are invalid", details={"reason": "invalid_target_units"})
        old_by_sku[sku] = old_by_sku.get(sku, 0) + row.remote_sets * row.frozen_units_per_sale
        new_by_sku[target_sku] = new_by_sku.get(target_sku, 0) + row.remote_sets * row.target_units_per_sale
    if any(value != 0 for value in aggregate_unknown.values()):
        raise InvalidArgumentError("unknown inventory exposure blocks binding migration", details={"reason": "unknown_exposure"})
    if dict(aggregate_confirmed) != old_by_sku:
        raise InvalidArgumentError("listing-member evidence cannot prove aggregate allocation", details={"reason": "aggregate_only_exposure"})
    return new_by_sku


def validate_target_capacity(*, new_confirmed: Mapping[str, int], other_confirmed: Mapping[str, int],
                             unknown_exposure: Mapping[str, int], on_hand: Mapping[str, int]) -> tuple[tuple[str, int, int], ...]:
    """Raise on unknown or over-capacity exposure; return stable (SKU, used, cap) rows."""
    rows: list[tuple[str, int, int]] = []
    for sku, added in sorted(new_confirmed.items()):
        if unknown_exposure.get(sku, 0) != 0:
            raise InvalidArgumentError("unknown inventory exposure blocks binding migration", details={"reason": "unknown_exposure"})
        if sku not in on_hand:
            raise InvalidArgumentError("target inventory balance is missing", details={"reason": "missing_target_balance"})
        used = other_confirmed.get(sku, 0) + added
        if used > on_hand[sku]:
            raise InvalidArgumentError("target inventory capacity is insufficient", details={"reason": "target_capacity_exceeded"})
        rows.append((sku, used, on_hand[sku]))
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class BindingMigrationRequest:
    source_product_key: str
    target_product_key: str
    expected_source_revision_id: str
    expected_target_revision_id: str
    sku_mappings: tuple[SkuMapping, ...]
    target_packaging_versions: tuple[TargetPackagingVersion, ...]

    @classmethod
    def create(cls, *, source_product_key: object, target_product_key: object,
               expected_source_revision_id: object, expected_target_revision_id: object,
               sku_mappings: object, target_packaging_versions: object) -> "BindingMigrationRequest":
        source = _token(source_product_key, "source_product_key")
        target = _token(target_product_key, "target_product_key")
        if source == target:
            raise InvalidArgumentError("source and target products must differ", details={"field": "target_product_key", "reason": "same_product"})
        source_rev = _token(expected_source_revision_id, "expected_source_revision_id")
        target_rev = _token(expected_target_revision_id, "expected_target_revision_id")
        if not isinstance(sku_mappings, tuple) or not sku_mappings or any(not isinstance(row, SkuMapping) for row in sku_mappings):
            raise InvalidArgumentError("SKU mappings must be a non-empty tuple", details={"field": "sku_mappings", "reason": "invalid_shape"})
        normalized: list[SkuMapping] = []
        for row in sku_mappings:
            normalized.append(SkuMapping(_token(row.source_internal_sku, "source_internal_sku"),
                                         _token(row.target_internal_sku, "target_internal_sku")))
        if len({row.source_internal_sku for row in normalized}) != len(normalized) or len({row.target_internal_sku for row in normalized}) != len(normalized):
            raise InvalidArgumentError("SKU mappings must be one-to-one", details={"field": "sku_mappings", "reason": "duplicate_mapping"})
        if not isinstance(target_packaging_versions, tuple) or not target_packaging_versions or any(not isinstance(row, TargetPackagingVersion) for row in target_packaging_versions):
            raise InvalidArgumentError("target packaging versions are required", details={"field": "target_packaging_versions", "reason": "invalid_shape"})
        packages: list[TargetPackagingVersion] = []
        for row in target_packaging_versions:
            package_id = _token(row.packaging_id, "packaging_id")
            if isinstance(row.version, bool) or not isinstance(row.version, int) or row.version < 1:
                raise InvalidArgumentError("packaging version is invalid", details={"field": "version", "reason": "invalid_value"})
            if isinstance(row.units_per_sale, bool) or not isinstance(row.units_per_sale, int) or row.units_per_sale < 2:
                raise InvalidArgumentError("packaging units are invalid", details={"field": "units_per_sale", "reason": "invalid_value"})
            packages.append(TargetPackagingVersion(package_id, row.version, row.units_per_sale))
        if (len({(row.packaging_id, row.version) for row in packages}) != len(packages)
                or len({row.units_per_sale for row in packages}) != len(packages)):
            raise InvalidArgumentError("target packaging versions contain duplicates", details={"field": "target_packaging_versions", "reason": "duplicate_mapping"})
        return cls(source, target, source_rev, target_rev, tuple(normalized), tuple(packages))

    def fingerprint(self) -> str:
        body = {
            "source_product_key": self.source_product_key,
            "target_product_key": self.target_product_key,
            "expected_source_revision_id": self.expected_source_revision_id,
            "expected_target_revision_id": self.expected_target_revision_id,
            "sku_mappings": [[row.source_internal_sku, row.target_internal_sku] for row in self.sku_mappings],
            "target_packaging_versions": [[row.packaging_id, row.version, row.units_per_sale] for row in self.target_packaging_versions],
        }
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class BindingMigrationPreview:
    request_fingerprint: str
    evidence_fingerprint: str
    expected_fingerprint: str
    binding_count: int
    capacity_by_target_sku: tuple[tuple[str, int, int], ...]
    blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ListingBindingVersion:
    binding_version_id: str
    migration_id: str
    channel_account_key: str
    listing_key: str
    member_key: str
    source_product_key: str
    source_internal_sku: str
    source_variant_key: str
    source_plan_id: str
    source_snapshot_seq: int
    source_units_per_sale: int
    target_product_key: str
    target_internal_sku: str
    target_variant_key: str
    target_packaging_id: str
    target_packaging_version: int
    target_units_per_sale: int
    remote_units_per_sale: int
    remote_fingerprint: str
    effective_at: datetime


class ExistingListingBindingResolver(Protocol):
    def resolve_member(self, channel_account_key: str, listing_key: str, member_key: str, *, as_of: datetime) -> ListingBindingVersion | None: ...
    def list_for_product(self, product_key: str, *, as_of: datetime) -> tuple[ListingBindingVersion, ...]: ...
    def canonical_product_key(self, product_key: str) -> str: ...


class ExistingListingBindingStore(Protocol):
    def preview(self, *, request: BindingMigrationRequest) -> BindingMigrationPreview: ...
    def confirm(self, *, context: ExecutionContext, request: BindingMigrationRequest,
                expected_fingerprint: str, write_gate: object, migration_id: str,
                idempotency_key: str, clock: object) -> dict[str, object]: ...


class ExistingListingBindingService:
    """Admin-gated preview/confirm facade; the store owns trusted evidence/CAS."""

    def __init__(self, store: ExistingListingBindingStore, write_gate: object, *, now: object, id_factory: object) -> None:
        self._store, self._write_gate, self._now, self._id_factory = store, write_gate, now, id_factory

    @staticmethod
    def _admin(context: object) -> ExecutionContext:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("Admin capability is required for existing listing binding migration", details={"reason": "admin_required"})
        return context

    @staticmethod
    def _request(request: object) -> BindingMigrationRequest:
        if not isinstance(request, BindingMigrationRequest):
            raise InvalidArgumentError("a validated binding migration request is required", details={"field": "request", "reason": "invalid_type"})
        return BindingMigrationRequest.create(
            source_product_key=request.source_product_key,
            target_product_key=request.target_product_key,
            expected_source_revision_id=request.expected_source_revision_id,
            expected_target_revision_id=request.expected_target_revision_id,
            sku_mappings=request.sku_mappings,
            target_packaging_versions=request.target_packaging_versions,
        )

    def preview(self, context: object, *, request: object) -> BindingMigrationPreview:
        self._admin(context)
        return self._store.preview(request=self._request(request))

    def confirm(self, context: object, *, request: object, expected_fingerprint: object) -> dict[str, object]:
        ctx = self._admin(context)
        migration_request = self._request(request)
        fingerprint = _token(expected_fingerprint, "expected_fingerprint")
        if not _FINGERPRINT.fullmatch(fingerprint):
            raise InvalidArgumentError("preview fingerprint is invalid", details={"field": "expected_fingerprint", "reason": "invalid_value"})
        key = ctx.idempotency_key
        if not key:
            raise InvalidArgumentError("idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        self._write_gate.require_write_allowed(ctx, "channel.listing.binding_migrate")
        return self._store.confirm(context=ctx, request=migration_request, expected_fingerprint=fingerprint,
                                   write_gate=self._write_gate, migration_id=self._id_factory(),
                                   idempotency_key=key, clock=self._now)


class FixedBundleBindingBatchService:
    """Admin-only batch binding facade for explicitly selected scalar/bundle targets."""

    def __init__(self, store: FixedBundleBindingBatchStore, write_gate: object, *, now: object, id_factory: object) -> None:
        self._store, self._write_gate, self._now, self._id_factory = store, write_gate, now, id_factory

    @staticmethod
    def _admin(context: object) -> ExecutionContext:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("Admin capability is required for batch listing binding", details={"reason": "admin_required"})
        return context

    @staticmethod
    def _request(request: object) -> FixedBundleBindingBatchRequest:
        if not isinstance(request, FixedBundleBindingBatchRequest):
            raise InvalidArgumentError("a validated batch binding request is required", details={"field": "request", "reason": "invalid_type"})
        return FixedBundleBindingBatchRequest.create(
            target_product_key=request.target_product_key,
            expected_target_revision_id=request.expected_target_revision_id,
            source_products=request.source_products,
            sku_targets=request.sku_targets, channel_stock_primary=request.channel_stock_primary,
        )

    def preview(self, context: object, *, request: object) -> BatchBindingPreview:
        self._admin(context)
        return self._store.preview_batch(request=self._request(request))

    def confirm(self, context: object, *, request: object, expected_fingerprint: object) -> dict[str, object]:
        ctx = self._admin(context)
        batch_request = self._request(request)
        fingerprint = _token(expected_fingerprint, "expected_fingerprint")
        if not _FINGERPRINT.fullmatch(fingerprint):
            raise InvalidArgumentError("preview fingerprint is invalid", details={"field": "expected_fingerprint", "reason": "invalid_value"})
        key = ctx.idempotency_key
        if not key:
            raise InvalidArgumentError("idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        self._write_gate.require_write_allowed(ctx, "channel.listing.binding_migrate")
        return self._store.confirm_batch(context=ctx, request=batch_request, expected_fingerprint=fingerprint,
                                         write_gate=self._write_gate, migration_id=self._id_factory(),
                                         idempotency_key=key, clock=self._now)


__all__ = ["BatchBindingLocalFacts", "BatchBindingPreview", "BatchListingBindingVersion", "BatchRemoteLinkFact",
           "BatchSkuTarget", "BatchSourceProduct", "BindingMigrationPreview", "BindingMigrationRequest",
           "ExistingListingBindingResolver", "FixedBundleBindingBatchRequest", "FixedBundleBindingBatchService", "build_batch_binding_preview",
           "ExistingListingBindingService", "LegacyLinkExposure", "ListingBindingVersion", "SkuMapping",
           "TargetPackagingVersion", "prove_legacy_occupancy", "validate_target_capacity"]
