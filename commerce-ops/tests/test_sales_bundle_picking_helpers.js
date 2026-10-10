const assert = require("node:assert/strict");
const {
  salesBundleDebitText,
  salesBundleCostText,
  salesBundleComponentText,
} = require("../src/commerce_ops/web/static/js/sales.js");

assert.equal(salesBundleDebitText("applied", 6), "已扣库 6 件");
assert.equal(salesBundleDebitText("pending", 6), "未扣库 · 应配 6 件");
assert.equal(salesBundleDebitText("needs_review", 4), "待复核，未扣库 · 应配 4 件");
assert.equal(salesBundleCostText({ cost_status: "known", line_cost_amount: 1234 }), "组合成本 1234");
assert.equal(salesBundleCostText({ cost_status: "unknown", line_cost_amount: null }), "成本未知");
assert.equal(salesBundleComponentText({ style_name: "Camiseta", color: "azul", size: "m" }), "Camiseta · azul · m");
assert.equal(salesBundleComponentText({}), "规格待核对");
