from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from scripts.temporary.inventory_reclassify import (
    InventoryReclassificationOperator,
    ReclassificationError,
    _derive_leg_tokens,
    _validate_manifest,
    write_private_json,
)


NOW = datetime(2026, 10, 11, tzinfo=timezone.utc)


class FakeRuntime:
    lock = nullcontext()


class FakeWorkspaceQuery:
    def __init__(self):
        self.revision_id = "rev-1"
        self.product_status = "active"
        self.style_status = "active"
        self.cross_style_destination = False
        self.sku_map = {
            None: "sku-red-old", "M": "sku-red-m", "L": "sku-red-l",
            "XL": "sku-red-xl", "2XL": "sku-red-2xl",
        }

    def query(self, product_key, context):
        from commerce_ops.application.media.workspace_query_service import (
            MediaWorkspaceStyleView, MediaWorkspaceVariantView, MediaWorkspaceView,
        )
        variants = []
        for size, sku in self.sku_map.items():
            style_id = "style-red"
            if self.cross_style_destination and sku == "sku-red-m":
                style_id = "style-red-another"
            variants.append((style_id, MediaWorkspaceVariantView(
                variant_id=f"variant-{sku}", variant_key=f"key-{sku}",
                status="active", internal_sku=sku,
                dimensions={"color": "red", "size": size})))
        grouped = {}
        for style_id, variant in variants:
            grouped.setdefault(style_id, []).append(variant)
        styles = tuple(MediaWorkspaceStyleView(
            style_id=style_id, style_key=style_id, name=style_id,
            status=self.style_status, variants=tuple(items))
            for style_id, items in grouped.items())
        return MediaWorkspaceView(product_key=product_key, product_name="Synthetic product",
            product_status=self.product_status, product_type_key="synthetic-type",
            revision_id=self.revision_id, revision_number=1, style_count=len(styles),
            variant_count=sum(len(style.variants) for style in styles),
            active_variant_count=sum(len(style.variants) for style in styles
                                     if style.status == "active"),
            styles=styles)


class FakeInventoryQuery:
    def __init__(self):
        self.balance_delta = 0
        self.costs_equal = True

    def get_product_inventory(self, product_key, context):
        costs = {"amount": 1200, "currency": "CLP"}
        rows = []
        for index, sku in enumerate(("sku-red-old", "sku-red-m", "sku-red-l", "sku-red-xl", "sku-red-2xl")):
            on_hand = 400 if index == 0 else self.balance_delta
            balance = SimpleNamespace(on_hand=on_hand,
                revision=(8 + self.balance_delta if index == 0 else 2))
            current_cost = SimpleNamespace(amount=1200 if self.costs_equal or index == 0 else 1300,
                currency="CLP")
            rows.append(SimpleNamespace(internal_sku=sku, balance=balance, cost_current=current_cost))
        return tuple(rows)


class FakeCommandService:
    def __init__(self):
        self.calls = []
        self.results = (SimpleNamespace(replayed=True),) * 4

    def reclassify_batch(self, context, product_key, requests):
        self.calls.append((context, product_key, requests))
        return self.results


class FakeClock:
    def now(self):
        return NOW


def make_operator():
    from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
    workspace = FakeWorkspaceQuery()
    inventory = FakeInventoryQuery()
    commands = FakeCommandService()
    services = SimpleNamespace(product_workspace_query=workspace,
        inventory_query=inventory, inventory_commands=commands, clock=FakeClock())
    context = ExecutionContext(actor="admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id="test")
    operator = InventoryReclassificationOperator(services=services, runtime=FakeRuntime(),
        context=context, request_factory=lambda **kwargs: SimpleNamespace(**kwargs))
    return operator, workspace, inventory, commands


def preview(operator):
    return operator.preview(product_key="product-1", expected_revision_id="rev-1",
        source_sku="sku-red-old", target_rows=[
            {"destination_sku": "sku-red-m", "quantity": 100},
            {"destination_sku": "sku-red-l", "quantity": 100},
            {"destination_sku": "sku-red-xl", "quantity": 100},
            {"destination_sku": "sku-red-2xl", "quantity": 100},
        ], reason="confirmed recount reclassification", idempotency_key="confirmed-count-20261011")


def test_preview_freezes_active_mapping_costs_and_revisions():
    operator, _, _, _ = make_operator()
    manifest = preview(operator)
    _validate_manifest(manifest)
    assert manifest["source"]["on_hand"] == 400
    assert manifest["source"]["size"] is None
    assert [row["size"] for row in manifest["targets"]] == ["M", "L", "XL", "2XL"]
    assert [row["balance_revision"] for row in manifest["targets"]] == [2, 2, 2, 2]


def test_preview_rejects_cost_mismatch_and_non_active_destination():
    operator, workspace, inventory, _ = make_operator()
    inventory.costs_equal = False
    with pytest.raises(ReclassificationError, match="destination_cost_mismatch"):
        preview(operator)
    inventory.costs_equal = True
    workspace.product_status = "archived"
    with pytest.raises(ReclassificationError, match="active_product_required"):
        preview(operator)


def test_preview_rejects_cross_style_targets_and_archived_source_style():
    operator, workspace, _, _ = make_operator()
    workspace.cross_style_destination = True
    with pytest.raises(ReclassificationError, match="destination_style_mismatch"):
        preview(operator)
    workspace.cross_style_destination = False
    workspace.style_status = "archived"
    with pytest.raises(ReclassificationError, match="source_sku_not_active"):
        preview(operator)


def test_apply_uses_one_atomic_batch_and_frozen_expected_revisions():
    operator, _, inventory, commands = make_operator()
    manifest = preview(operator)
    # Existing balances have changed after the first commit. Application must be
    # allowed to recognize the stable idempotent replay from the frozen requests.
    inventory.balance_delta = 100
    result = operator.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert "replayed" not in result
    assert len(commands.calls) == 1
    context, product_key, requests = commands.calls[0]
    assert product_key == "product-1"
    assert context.idempotency_key == manifest["idempotency_key"]
    assert len(requests) == 4
    assert [row.expected_source_balance_revision for row in requests] == [8, 9, 10, 11]
    assert [row.expected_destination_balance_revision for row in requests] == [2, 2, 2, 2]
    assert len({row.operation_id for row in requests}) == 4
    assert len({row.idempotency_key for row in requests}) == 4


def test_apply_rejects_revision_mapping_or_fingerprint_drift_before_write():
    operator, workspace, _, commands = make_operator()
    manifest = preview(operator)
    tampered = dict(manifest)
    tampered["reason"] = "tampered"
    with pytest.raises(ReclassificationError, match="manifest_fingerprint_mismatch"):
        operator.apply(tampered, confirmed_fingerprint=manifest["fingerprint"])
    workspace.revision_id = "rev-2"
    with pytest.raises(ReclassificationError, match="product_revision_conflict"):
        operator.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert commands.calls == []


def test_preview_manifest_file_is_private_and_operation_tokens_are_stable(tmp_path):
    operator, _, _, _ = make_operator()
    manifest = preview(operator)
    target = tmp_path / "manifest.json"
    write_private_json(target, manifest)
    assert target.stat().st_mode & 0o777 == 0o600
    assert _derive_leg_tokens("op", "key", 0) == _derive_leg_tokens("op", "key", 0)
    assert _derive_leg_tokens("op", "key", 0) != _derive_leg_tokens("op", "key", 1)


def test_operator_real_application_service_and_sqlite_batch_replay(tmp_path):
    """Exercise the operator with the integration worktree's real service/repository.

    The caller prepends that tree's commerce-ops/src to PYTHONPATH. Everything here
    is synthetic and stored in this test's temporary SQLite database.
    """
    from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
    from commerce_ops.application.inventory import (
        Currency, InventoryAdjustmentLine, InventoryAdjustmentRequest, MovementType,
        PurchaseCostRecord,
    )
    from commerce_ops.application.inventory.service import InventoryCommandService, InventoryQueryService
    from commerce_ops.application.product.sku import (
        SkuAllocationRequest, SkuGenerationBasis, SkuVariantRequest,
    )
    from commerce_ops.infrastructure.sqlite import (
        SQLiteDatabase, SQLiteInventoryLedgerRepository, SQLitePurchaseCostRepository,
    )
    from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository

    product_key = "product-e2e"
    database = SQLiteDatabase(tmp_path / "synthetic-inventory.db")
    database.migrate()
    registry = SQLiteSkuRegistryRepository(database, clock=lambda: NOW, write_guard=lambda: None)
    variants = []
    for size, code in ((None, None), ("M", "M"), ("L", "L"), ("XL", "XL"), ("2XL", "2X")):
        name = "source" if size is None else size.lower()
        variants.append(SkuVariantRequest(
            variant_id=f"variant-{name}", variant_key=f"key-{name}",
            basis=SkuGenerationBasis(style_key="default", color="red", color_code="RED",
                size=size, size_code=code)))
    allocation = registry.allocate_batch(SkuAllocationRequest(
        product_id="product-e2e-id", product_key=product_key,
        product_type_key="synthetic-type", category_code="TEST", variants=tuple(variants)))
    sku_map = {assignment.basis.size: assignment.internal_sku for assignment in allocation.assignments}
    source_sku = sku_map[None]

    ledger = SQLiteInventoryLedgerRepository(database)
    costs = SQLitePurchaseCostRepository(database)
    gate = SimpleNamespace(require_write_allowed=lambda context, operation: None)
    commands = InventoryCommandService(ledger=ledger, costs=costs, skus=registry,
        maintenance_gate=gate)
    context = ExecutionContext(actor="admin-e2e", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id="seed-receipt",
        idempotency_key="seed-receipt-key")
    commands.receive(context, product_key, InventoryAdjustmentRequest(
        operation_id="seed-receipt-op", actor_id=context.actor,
        reason="synthetic test stock", idempotency_key=context.idempotency_key,
        occurred_at=NOW,
        lines=(InventoryAdjustmentLine(internal_sku=source_sku,
            movement_type=MovementType.RECEIPT, quantity_delta=400,
            expected_balance_revision=1),)))
    for index, assignment in enumerate(allocation.assignments):
        costs.append(PurchaseCostRecord(cost_record_id=f"synthetic-cost-{index}",
            internal_sku=assignment.internal_sku, amount=1200, currency=Currency.CLP,
            effective_at=NOW, recorded_by=context.actor, reason="synthetic test cost",
            created_at=NOW, set_as_current=True))

    workspace = FakeWorkspaceQuery()
    workspace.sku_map = sku_map
    inventory_query = InventoryQueryService(skus=registry, ledger=ledger, costs=costs)
    services = SimpleNamespace(product_workspace_query=workspace,
        inventory_query=inventory_query, inventory_commands=commands, clock=FakeClock())
    operator_context = ExecutionContext(actor="admin-e2e", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id="operator-e2e")
    operator = InventoryReclassificationOperator(services=services,
        runtime=FakeRuntime(), context=operator_context)

    manifest = operator.preview(product_key=product_key, expected_revision_id="rev-1",
        source_sku=source_sku,
        target_rows=[{"destination_sku": sku_map[size], "quantity": 100}
                     for size in ("M", "L", "XL", "2XL")],
        reason="synthetic confirmed recount", idempotency_key="synthetic-batch-key")
    assert manifest["source"]["size"] is None
    assert manifest["source"]["on_hand"] == 400

    first = operator.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert first["status"] == "completed"
    balances_after_first = ledger.get_balances((source_sku,) + tuple(sku_map[size]
        for size in ("M", "L", "XL", "2XL")))
    movements_after_first = sum(len(ledger.list_movements(sku))
        for sku in (source_sku,) + tuple(sku_map[size] for size in ("M", "L", "XL", "2XL")))
    assert [balance.on_hand for balance in balances_after_first] == [0, 100, 100, 100, 100]
    assert [balance.revision for balance in balances_after_first] == [6, 2, 2, 2, 2]
    for index, target in enumerate(manifest["targets"]):
        from scripts.temporary.inventory_reclassify import _derive_leg_tokens
        operation_id, idempotency_key = _derive_leg_tokens(
            manifest["operation_id"], manifest["idempotency_key"], index)
        movements = ledger.list_movements_by_operation(operation_id)
        assert len(movements) == 2
        assert {movement.idempotency_key for movement in movements} == {idempotency_key}
        assert {movement.internal_sku for movement in movements} == {source_sku, target["internal_sku"]}

    second = operator.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    balances_after_replay = ledger.get_balances((source_sku,) + tuple(sku_map[size]
        for size in ("M", "L", "XL", "2XL")))
    movements_after_replay = sum(len(ledger.list_movements(sku))
        for sku in (source_sku,) + tuple(sku_map[size] for size in ("M", "L", "XL", "2XL")))
    assert second == first
    assert balances_after_replay == balances_after_first
    assert movements_after_replay == movements_after_first
