const assert = require("node:assert/strict");
const {
  salesBundleDebitText,
  salesBundleCostText,
  salesBundleComponentText,
  shipmentBundlePickingItems,
  hasCompleteShipmentBundlePickingProjection,
} = require("../src/commerce_ops/web/static/js/sales.js");

assert.equal(salesBundleDebitText("applied", 6), "已记账 · 应配 6 件");
assert.equal(salesBundleDebitText("pending", 6), "待核对 · 应配 6 件");
assert.equal(salesBundleDebitText("needs_review", 4), "待复核 · 应配 4 件");
assert.equal(salesBundleCostText({ cost_status: "known", line_cost_amount: 1234 }), "组合成本 1234");
assert.equal(salesBundleCostText({ cost_status: "unknown", line_cost_amount: null }), "成本未知");
assert.equal(salesBundleComponentText({ style_name: "Camiseta", color: "azul", size: "m" }), "Camiseta · azul · m");
assert.equal(salesBundleComponentText({}), "规格待核对");

const projectedComponents = [
  { internal_sku: "SKU-A", quantity_per_set: 1, issue_quantity: 2, color: "azul" },
  { internal_sku: "SKU-B", quantity_per_set: 2, issue_quantity: 4, color: "rojo" },
];
const projectedPicking = shipmentBundlePickingItems({ bundle_picking: [{
  item_id: "BUNDLE-1", bundle_product_key: "product-1", bundle_name: "Pack mixto",
  sold_quantity: 2, issue_quantity: 6, debit_status: "applied", components: projectedComponents,
}] });
assert.deepEqual(projectedPicking[0].bundle_components.map((component) => component.internal_sku), ["SKU-A", "SKU-B"]);
assert.equal(projectedPicking[0].bundle_product_key, "product-1");
assert.equal(projectedPicking[0].bundle_facts.components[1].quantity, 2);

const fallbackPicking = shipmentBundlePickingItems(null, [{
  item_id: "BUNDLE-2",
  bundle_facts: { name: "Pack mixto", sold_quantity: 1, components: [{ internal_sku: "SKU-C", quantity: 3 }] },
  bundle_components: [{ internal_sku: "SKU-C", quantity_per_set: 3, issue_quantity: 3 }],
}]);
assert.deepEqual(fallbackPicking[0].bundle_components.map((component) => component.internal_sku), ["SKU-C"]);

const itemRowsWithoutBundleProjection = {
  item_rows: [{ item_id: "BUNDLE-3", inventory_item: { item_id: "BUNDLE-3" } }],
};
assert.equal(hasCompleteShipmentBundlePickingProjection(itemRowsWithoutBundleProjection), false,
  "item-row inventory projections without bundle facts must continue to order-detail fallback");
assert.equal(shipmentBundlePickingItems(itemRowsWithoutBundleProjection), null);

const itemRowsWithBundleFacts = {
  item_rows: [{
    item_id: "BUNDLE-4",
    inventory_item: {
      bundle_facts: { name: "Pack mixto", sold_quantity: 1, components: [{ internal_sku: "SKU-D", quantity: 2 }] },
      bundle_components: [{ internal_sku: "SKU-D", quantity_per_set: 2, issue_quantity: 2 }],
    },
  }],
};
assert.equal(hasCompleteShipmentBundlePickingProjection(itemRowsWithBundleFacts), true);
assert.deepEqual(shipmentBundlePickingItems(itemRowsWithBundleFacts)[0].bundle_components.map((component) => component.internal_sku), ["SKU-D"]);

const { salesPackagingDisplay } = require("../src/commerce_ops/web/static/js/sales.js");
assert.equal(salesPackagingDisplay({ quantity: 2 }, { units_per_sale: 3, issue_quantity: 6, status: "pending", bundle_facts: {} }), "固定组合 · 购买 2 套 · 待核对 · 应配 6 件");
assert.equal(salesPackagingDisplay({ quantity: 2 }, { units_per_sale: 3, issue_quantity: 6, status: "applied", bundle_facts: {} }), "固定组合 · 购买 2 套 · 已记账 · 应配 6 件");

assert.equal(salesPackagingDisplay({ quantity: 2 }, { units_per_sale: 3, status: "applied", bundle_debit_status: "cost_recorded", bundle_facts: {} }), "固定组合 · 购买 2 套 · 已记成本 · 应配 6 件");
assert.equal(salesBundleDebitText("debited", 6), "历史已扣库 6 件");
