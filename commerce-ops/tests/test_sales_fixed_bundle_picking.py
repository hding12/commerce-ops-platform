"""Frozen-revision composition enrichment for fixed-bundle fulfilment."""

from __future__ import annotations

import csv
import io
import json
from types import SimpleNamespace

from core.v2 import MediaRef, Product, Style, Variant, VariantDims

from commerce_ops.adapters.product_core.fixed_bundle_picking import project_component_specs
from commerce_ops.application.sales.fixed_bundle_picking import FixedBundlePickingProjection
from commerce_ops.application.sales.service import SalesService


class ProductReader:
    def __init__(self, product):
        self.product = product
        self.calls = []

    def get(self, product_key, revision_id):
        self.calls.append((product_key, revision_id))
        return self.product if (product_key, revision_id) == ("pkey-1", "source-rev-1") else None


class AllocationReader:
    def get_product_allocation(self, product_key):
        assert product_key == "pkey-1"
        return SimpleNamespace(product_key=product_key, assignments=(
            SimpleNamespace(internal_sku="SKU-A", variant_id="variant-a"),
            SimpleNamespace(internal_sku="SKU-B", variant_id="variant-b"),
        ))


def _product():
    return Product(
        product_id="p1", product_key="pkey-1", product_type_key="ropa", adapter_version="1",
        name="Camiseta", styles=(Style(
            style_id="style-1", style_key="DEFAULT", name="Camiseta base", variants=(
                Variant("variant-a", "azul-m", dimensions=VariantDims(color="azul", size="m"),
                        detail_media_refs=(MediaRef("a" * 64, "azul-m.jpg"),)),
                Variant("variant-b", "rojo-l", dimensions=VariantDims(color="rojo", size="l")),
            ),
        ),),
    )


def test_projection_reads_only_frozen_revision_and_keeps_every_component_with_reference_image():
    products = ProductReader(_product())
    projection = FixedBundlePickingProjection(
        products=products, sku_allocations=AllocationReader(), component_projector=project_component_specs,
    )
    rows = projection.project_items([{
        "item_id": "EXT-BUNDLE",
        "bundle_product_key": "pkey-1",
        "bundle_source_revision_id": "source-rev-1",
        "bundle_facts": {
            "sold_quantity": 2,
            "components": [
                {"internal_sku": "SKU-A", "quantity": 1},
                {"internal_sku": "SKU-B", "quantity": 2},
            ],
        },
    }])
    item = rows[0]
    assert item["bundle_spec_status"] == "available"
    assert [(row["style_name"], row["color"], row["size"], row["issue_quantity"])
            for row in item["bundle_components"]] == [
                ("Camiseta base", "azul", "m", 2),
                ("Camiseta base", "rojo", "l", 4),
            ]
    assert item["bundle_components"][0]["reference_media_sha256s"] == ["a" * 64]
    assert item["bundle_components"][1]["reference_media_sha256s"] == []
    assert products.calls == [("pkey-1", "source-rev-1")]


def test_missing_frozen_revision_keeps_sku_and_quantity_visible_without_image():
    projection = FixedBundlePickingProjection(
        products=ProductReader(_product()), sku_allocations=AllocationReader(),
        component_projector=project_component_specs,
    )
    item = projection.project_items([{
        "bundle_product_key": "pkey-1",
        "bundle_source_revision_id": "missing-rev",
        "bundle_facts": {"sold_quantity": 3, "components": [{"internal_sku": "SKU-A", "quantity": 2}]},
    }])[0]
    assert item["bundle_spec_status"] == "source_revision_unavailable"
    assert item["bundle_components"] == [{
        "internal_sku": "SKU-A", "quantity_per_set": 2, "issue_quantity": 6,
        "style_name": None, "variant_name": None, "color": None, "size": None,
        "reference_media_sha256s": [], "spec_status": "awaiting_verification",
    }]


def test_sales_csv_exports_include_all_bundle_components_and_debit_state():
    components = [
        {"internal_sku": "SKU-A", "quantity_per_set": 1, "issue_quantity": 2,
         "style_name": "Camiseta", "color": "azul", "size": "m"},
        {"internal_sku": "SKU-B", "quantity_per_set": 2, "issue_quantity": 4,
         "style_name": "Camiseta", "color": "rojo", "size": "l"},
    ]
    item_csv = SalesService._items_csv([{
        "order_id": "order-1", "status": "paid", "shipment_id": "ship-1",
        "item_rows": [{"item_id": "EXT-BUNDLE", "variation_id": None, "quantity": 2}],
        "inventory_status": {"items": [{"item_id": "EXT-BUNDLE", "status": "pending",
            "bundle_facts": {"components": [{"internal_sku": "SKU-A"}, {"internal_sku": "SKU-B"}]},
            "bundle_debit_status": "not_debited", "bundle_components": components}]},
    }])
    item_row = next(csv.DictReader(io.StringIO(item_csv)))
    assert item_row["bundle_debit_status"] == "not_debited"
    assert [component["internal_sku"] for component in json.loads(item_row["bundle_components_json"])] == ["SKU-A", "SKU-B"]

    shipment_csv = SalesService._shipments_csv([{
        "shipment_id": "ship-1", "status": "in_transit", "order_ids": ["order-1"],
        "bundle_picking": [{"order_id": "order-1", "components": components}],
    }])
    shipment_row = next(csv.DictReader(io.StringIO(shipment_csv)))
    assert [component["internal_sku"] for component in
            json.loads(shipment_row["bundle_components_json"])[0]["components"]] == ["SKU-A", "SKU-B"]


def test_shipment_bundle_projection_carries_picking_specs_and_component_media_identity():
    class Store:
        def get_order(self, account_key, order_id):
            assert (account_key, order_id) == ("acct-1", "order-1")
            return {"inventory_status": {"items": [{
                "item_id": "EXT-BUNDLE", "bundle_product_key": "pkey-1",
                "bundle_facts": {
                    "name": "Pack mixto", "sold_quantity": 2,
                    "components": [{"internal_sku": "SKU-A", "quantity": 1}],
                    "component_costs": [{"amount_clp": 1250}],
                },
                "issue_quantity": 2, "bundle_debit_status": "applied",
                "cost_status": "known", "line_cost_amount": 2500,
                "bundle_components": [{
                    "internal_sku": "SKU-A", "quantity_per_set": 1, "issue_quantity": 2,
                    "reference_media_sha256s": ["a" * 64],
                }],
            }]}}

    service = object.__new__(SalesService)
    service._store = Store()

    class Projection:
        def project_items(self, items):
            return items

    service._bundle_picking_projection = Projection()
    shipment = service._project_shipment_collection({"items": [{
        "shipment_id": "ship-1", "order_ids": ["order-1"],
    }]}, "acct-1")["items"][0]

    line = shipment["bundle_picking"][0]
    assert (line["bundle_product_key"], line["issue_quantity"], line["debit_status"]) == (
        "pkey-1", 2, "applied",
    )
    assert line["component_costs"] == [{"amount_clp": 1250}]
    assert line["components"][0]["reference_media_sha256s"] == ["a" * 64]
