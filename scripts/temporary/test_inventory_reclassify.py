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

    def query(self, product_key, context):
        from commerce_ops.application.media.workspace_query_service import (
            MediaWorkspaceStyleView, MediaWorkspaceVariantView, MediaWorkspaceView,
        )
        variants = []
        for sku, size in (("sku-red-old", None), ("sku-red-m", "M"),
                          ("sku-red-l", "L"), ("sku-red-xl", "XL"),
                          ("sku-red-2xl", "2XL")):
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
