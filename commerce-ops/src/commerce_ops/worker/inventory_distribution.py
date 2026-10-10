"""唯一渠道 Worker 内执行库存分配同步与显式只读对账。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.channel.inventory_adapter import InventoryChannelRead, InventoryChannelWrite
from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.inventory.allocation import ChannelAllocation
from commerce_ops.application.inventory.distribution import (
    DistributionStep, InventoryDistribution, InventoryDistributionStore,
    InventoryDistributionSource,
)


class InventoryDistributionWorker:
    __slots__ = ("_store", "_source", "_channel_store", "_products", "_write_gate", "_clock")

    def __init__(self, *, store: InventoryDistributionStore, source: InventoryDistributionSource,
                 channel_store: object, products: object, write_gate: object, clock: object) -> None:
        if not isinstance(store, InventoryDistributionStore) or not isinstance(source, InventoryDistributionSource):
            raise TypeError("inventory distribution worker requires conforming ports")
        self._store, self._source, self._channel_store, self._products = store, source, channel_store, products
        self._write_gate, self._clock = write_gate, clock

    def recover(self) -> int:
        return self._store.recover_running(event_factory=self._recovery_event)

    def run_once(self) -> bool:
        # 读取当前最早计划只是为受控审计上下文；claim_next 在其事务内重新定位并 CAS。
        # Queue peek is read-only; claim_next relocates and CASes the job in a transaction.
        peek = getattr(self._store, "peek_next", None)
        plan = peek() if callable(peek) else None
        if not isinstance(plan, InventoryDistribution):
            return False
        ctx = self._system_context(plan)
        try:
            self._write_gate.require_write_allowed(ctx, "channel.write")
        except Exception:  # noqa: BLE001 - maintenance mode leaves the task queued
            return False
        claimed = self._store.claim_next(event_factory=self._claim_event)
        if claimed is None:
            return False
        running_plan, item, step = claimed
        self._execute(running_plan, item, step)
        return True

    def _execute(self, plan: InventoryDistribution, item: object, step: DistributionStep) -> None:
        if step.quantity_delta > 0 and not step.reconcile_only:
            product = self._products.get_latest_product(plan.product_key)
            if not self._is_active_variant(product, step.link.variant_id):
                self._settle(plan, item, step, "failed", "product_or_variant_archived")
                return
        exact = self._resolve_link(plan, step)
        if exact is None:
            self._settle(plan, item, step, "unknown" if step.reconcile_only else "failed", "listing_link_changed")
            return
        account, listing = exact
        read = self._source.read(account, listing, step.link.internal_sku)
        if not isinstance(read, InventoryChannelRead) or not self._read_matches(read, step):
            self._settle(plan, item, step, "unknown" if step.reconcile_only else "failed", "channel_read_unverified")
            return

        if step.reconcile_only:
            if read.quantity == step.target_quantity:
                self._settle(plan, item, step, "succeeded", None, observed_after=read.quantity)
            else:
                # A GET equal to the old quantity does not prove that an earlier
                # ambiguous write was never applied (it may have changed later).
                # Retain the UNKNOWN exposure until target evidence or human review.
                self._settle(plan, item, step, "unknown", "target_not_confirmed", observed_after=read.quantity)
            return

        if read.quantity != step.link.observed_quantity:
            self._settle(plan, item, step, "failed", "channel_quantity_changed", observed_after=read.quantity)
            return
        try:
            result = self._source.write(account, listing, step.link.internal_sku, step.target_quantity,
                                        expected_quantity=step.link.observed_quantity)
        except Exception:  # noqa: BLE001 - any unclassified post-write failure is uncertain
            self._settle(plan, item, step, "unknown", "channel_write_uncertain")
            return
        if not isinstance(result, InventoryChannelWrite):
            self._settle(plan, item, step, "unknown", "channel_write_result_invalid")
            return
        if result.outcome in ("rejected", "unsupported"):
            self._settle(plan, item, step, "failed", result.reason or "channel_rejected")
            return
        if result.outcome != "accepted" or result.external_listing_id != step.link.external_listing_id or result.external_member_id != step.link.external_member_id:
            self._settle(plan, item, step, "unknown", result.reason or "channel_write_uncertain")
            return
        after = self._source.read(account, listing, step.link.internal_sku)
        if (isinstance(after, InventoryChannelRead) and self._read_matches(after, step)
                and after.quantity == step.target_quantity):
            self._settle(plan, item, step, "succeeded", None, observed_after=after.quantity)
        else:
            self._settle(plan, item, step, "unknown", "readback_not_confirmed",
                         observed_after=after.quantity if isinstance(after, InventoryChannelRead) else None)

    def _resolve_link(self, plan: InventoryDistribution, step: DistributionStep):
        rows = self._source.list_links(plan.product_key, step.link.internal_sku)
        matches = [row for row in rows if row[0].channel_account_key == step.link.channel_account_key
                   and row[1].listing_key == step.link.listing_key]
        if len(matches) != 1:
            return None
        account, listing, member = matches[0]
        if (listing.external_listing_id != step.link.external_listing_id
                or member.external_variant_id != step.link.external_member_id
                or (step.link.member_key is not None and member.member_key != step.link.member_key)):
            return None
        resolver = getattr(self._source, "get_confirmed_member_packaging", None)
        if step.link.member_key is not None:
            metadata = resolver(step.link.channel_account_key, step.link.listing_key,
                                step.link.member_key) if callable(resolver) else None
            if not isinstance(metadata, Mapping) or any(metadata.get(key) != value for key, value in (
                    ("internal_sku", step.link.internal_sku), ("packaging_id", step.link.packaging_id),
                    ("plan_id", step.link.plan_id), ("snapshot_seq", step.link.snapshot_seq),
                    ("units_per_sale", step.link.units_per_sale))):
                return None
        return account, listing

    @staticmethod
    def _read_matches(read: InventoryChannelRead, step: DistributionStep) -> bool:
        return (read.status == "ok" and read.external_listing_id == step.link.external_listing_id
                and read.external_member_id == step.link.external_member_id and read.quantity is not None)

    @staticmethod
    def _is_active_variant(product: object | None, variant_id: str) -> bool:
        if product is None or getattr(product, "status", None) != "active":
            return False
        matches = [(style, variant) for style in getattr(product, "styles", ())
                   for variant in getattr(style, "variants", ())
                   if getattr(variant, "variant_id", None) == variant_id]
        return (len(matches) == 1 and getattr(matches[0][0], "status", None) == "active"
                and getattr(matches[0][1], "status", None) == "active")

    def _settle(self, plan: InventoryDistribution, item: object, step: DistributionStep,
                outcome: str, reason: str | None, *, observed_after: int | None = None) -> None:
        quantity = observed_after if observed_after is not None else step.link.observed_quantity
        projected = ChannelAllocation(step.link.internal_sku, step.link.channel_account_key, quantity, 0)
        now = self._clock.now()
        event = self._audit_event(plan, "inventory.distribution.step.settle", {
            "outcome": outcome, "delta": step.quantity_delta,
        }, now, result=AuditResult.SUCCESS if outcome == "succeeded" else AuditResult.FAILURE)
        self._store.settle_step(plan, item, step, projected,
                                expected_balance_revision=plan.balance_revisions[step.link.internal_sku],
                                outcome=outcome, reason=reason, event=event)

    def _claim_event(self, plan: InventoryDistribution, item: object, step: DistributionStep) -> AuditEvent:
        return self._audit_event(plan, "inventory.distribution.reconcile.read" if step.reconcile_only else "inventory.distribution.step.claim",
                                 {"delta": step.quantity_delta}, self._clock.now())

    def _recovery_event(self, plan: InventoryDistribution) -> AuditEvent:
        return self._audit_event(plan, "inventory.distribution.recovery.unknown", {"status": "UNKNOWN"},
                                 self._clock.now(), result=AuditResult.FAILURE)

    def _audit_event(self, plan: InventoryDistribution, action: str, summary: dict[str, Any],
                     at: object, *, result: AuditResult = AuditResult.SUCCESS) -> AuditEvent:
        context = self._system_context(plan)
        return AuditEvent.from_context(context, event_id=uuid.uuid4().hex, action=action,
                                       object_type="inventory.distribution", object_id=plan.distribution_id,
                                       result=result, change_summary=summary, reason=plan.reason,
                                       occurred_at=at)

    @staticmethod
    def _system_context(plan: InventoryDistribution) -> ExecutionContext:
        return ExecutionContext(actor="system:inventory.distribution", source=Source.WORKER,
                                capabilities=None, request_id=None, idempotency_key=None,
                                triggered_by=plan.actor_id)


__all__ = ["InventoryDistributionWorker"]
