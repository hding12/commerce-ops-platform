const assert = require("node:assert/strict");
const {
  makeIdempotencyKey, scheduleObjectUrlRelease, salesContentsStatus, salesDistinctSpecCount, salesUnitCount, salesVariantText, salesMergeRows,
  salesAftersalesKey, salesAttentionCount, exactSalesPackagingProjection, salesPackagingDisplay, hasShipmentPackagingProjection,
  salesLogisticsStageLabel, salesShipmentPrimaryLabel,
  salesTimelinePrimaryStatus, salesTimelineRawStatus,
} = require("../src/commerce_ops/web/static/js/sales.js");
const { shouldPreserveUnitConfirmation } = require("../src/commerce_ops/web/static/js/sales_packaging.js");

const twoVariations = [
  { item_id: "ITEM-A", variation_id: "RED-S", seller_sku: "SKU-1", quantity: 1, variation_attributes: [{ name: "Color", value_name: "Red" }] },
  { item_id: "ITEM-A", variation_id: "BLUE-M", seller_sku: "SKU-1", quantity: 2, variation_attributes: [{ name: "Color", value_name: "Blue" }] },
];
assert.equal(salesDistinctSpecCount(twoVariations), 2, "same SKU rows with different variations stay distinct");
assert.equal(salesUnitCount(twoVariations), 3, "sales units sum row quantities without set inference");
assert.equal(salesDistinctSpecCount([{ title: "unknown", quantity: 1 }]), null, "unidentified rows do not collapse into a guessed spec");
assert.equal(salesContentsStatus(undefined), "unverified", "missing content check never appears complete");
const checkedAt = "2026-10-09T12:00:00Z";
const checkTime = Date.parse(checkedAt);
assert.equal(salesContentsStatus({ status: "complete", checked_at: checkedAt }, checkTime), "complete");
assert.equal(salesContentsStatus({ status: "complete", checked_at: checkedAt }, checkTime + 16 * 60 * 1000), "stale", "printing an old open page must not claim fresh verification");
assert.equal(salesContentsStatus({ status: "complete" }, checkTime), "stale");
assert.equal(salesContentsStatus({ status: "unexpected" }), "unverified", "unknown status fails closed");
assert.equal(salesVariantText({ attributes: { Color: "Blue", Size: "M" } }), "Color：Blue · Size：M");
const packageProjection = { item_id: "ITEM-A", variation_id: " 17 ", units_per_sale: 3, issue_quantity: 6, cost_status: "unknown" };
assert.equal(exactSalesPackagingProjection({ item_id: "ITEM-A", variation_id: 17, seller_sku: "SKU-1" }, [packageProjection]), packageProjection,
  "package projections match the exact item and normalized variation identity");
assert.equal(exactSalesPackagingProjection({ item_id: "ITEM-A", variation_id: 18, seller_sku: "SKU-1" }, [packageProjection]), null,
  "seller SKU similarity cannot cross-match another variation");
assert.equal(exactSalesPackagingProjection({ item_id: "ITEM-A", seller_sku: "SKU-1" }, [packageProjection]), null,
  "missing variation identity cannot wildcard-match a known variation");
assert.equal(exactSalesPackagingProjection({ item_id: "ITEM-A", variation_id: 17, inventory_item: packageProjection }, []), packageProjection,
  "shipment's exact per-line inventory projection is preferred");
assert.equal(salesPackagingDisplay({ quantity: 2 }, packageProjection), "购买 2 套 × 每套 3 件 · 应配 6 件 · 库存扣账 6 件");
assert.equal(salesPackagingDisplay({ quantity: 2 }, { ...packageProjection, issue_quantity: null }), "购买 2 套 × 每套 3 件 · 应配 6 件",
  "print and screen derive required physical quantity from confirmed N without claiming warehouse completion");
assert.equal(salesPackagingDisplay({ quantity: 2 }, { units_per_sale: 3, issue_quantity: null }), "购买 2 套 × 每套 3 件 · 应配 6 件",
  "unknown cost does not affect package quantity and does not become zero");
assert.equal(shouldPreserveUnitConfirmation(true, true, "rev-2:pkg-3", "rev-2:pkg-3"), true,
  "a checked restore confirmation stays checked for the same packaging and revision");
assert.equal(shouldPreserveUnitConfirmation(true, true, "rev-2:pkg-3", "rev-2:pkg-5"), false,
  "a different packaging selection clears the prior confirmation");
assert.equal(shouldPreserveUnitConfirmation(true, true, "rev-2:pkg-3", "rev-3:pkg-3"), false,
  "a changed product revision clears the prior confirmation");
assert.equal(shouldPreserveUnitConfirmation(true, true, "rev-2:pkg-3", "rev-2:pkg-3"), true,
  "stale evidence for the same packaging asks for confirmation without clearing a checked retry");
const stalePackaging = { packaging_id: "pkg-3", unit_basis_revision_id: "rev-1" };
const currentConfirmationKey = `rev-2:${stalePackaging.packaging_id}`;
assert.equal(shouldPreserveUnitConfirmation(true, true, currentConfirmationKey, currentConfirmationKey), true,
  "a stale package basis still preserves the retry confirmation for its current revision and package id");
assert.equal(hasShipmentPackagingProjection([{ inventory_item: null }, { inventory_item: { units_per_sale: 3 } }]), true,
  "explicit null is a complete projection and must not trigger fallback reads");
assert.equal(hasShipmentPackagingProjection([{ inventory_item: null }, {}]), false,
  "only legacy rows missing the projection field need fallback reads");
assert.equal(hasShipmentPackagingProjection([]), true);
assert.equal(hasShipmentPackagingProjection(undefined), true, "no item rows do not trigger unnecessary order reads");
assert.equal(salesLogisticsStageLabel({logistics_stage: "in_transit", status: "ready_to_ship", substatus: "in_packing_list"}, "in_packing_list"), "运输中");
assert.equal(salesLogisticsStageLabel({logistics_stage: "completed", status: "cancelled", substatus: "in_packing_list"}, "in_packing_list"), "已取消");
assert.equal(salesLogisticsStageLabel({shipment_logistics_stage: "completed", status: "paid", shipment_status: "returned"}, "paid"), "已退回");
assert.equal(salesLogisticsStageLabel({status: "ready_to_ship", substatus: "ready_to_print"}, "ready_to_print"), "ready_to_print");
assert.equal(salesShipmentPrimaryLabel({pack_id: "PACK-1", shipment_id: "S-1"}, ["O-1", "O-2"]), "交易组 PACK-1");
assert.equal(salesShipmentPrimaryLabel({shipment_id: "S-1"}, ["O-1"]), "订单 O-1");
assert.equal(salesShipmentPrimaryLabel({shipment_id: "S-1", pack_id_conflict: true}, ["O-1", "O-2"]), "包裹 S-1");
assert.equal(salesTimelinePrimaryStatus({status: "ready_to_ship", substatus: "picked_up"}), "picked_up");
assert.equal(salesTimelineRawStatus({status: "ready_to_ship", substatus: "picked_up"}), "原始状态：ready_to_ship · 原始子状态：picked_up");

const originalCrypto = globalThis.crypto;
try {
  Object.defineProperty(globalThis, "crypto", {
    configurable: true,
    value: {
      getRandomValues(bytes) {
        bytes.forEach((_, index) => { bytes[index] = index + 1; });
        return bytes;
      },
    },
  });
  assert.equal(makeIdempotencyKey(), "sales-label-01020304-0506-4708-890a-0b0c0d0e0f10");

  Object.defineProperty(globalThis, "crypto", {
    configurable: true,
    value: { randomUUID: () => "native-random-uuid" },
  });
  assert.equal(makeIdempotencyKey(), "sales-label-native-random-uuid");
} finally {
  Object.defineProperty(globalThis, "crypto", { configurable: true, value: originalCrypto });
}

const originalSetTimeout = globalThis.setTimeout;
const originalUrl = globalThis.URL;
let scheduled;
let revoked = null;
try {
  globalThis.setTimeout = (callback, delay) => { scheduled = { callback, delay }; };
  globalThis.URL = { revokeObjectURL: (value) => { revoked = value; } };
  scheduleObjectUrlRelease("blob:test-pdf");
  assert.equal(revoked, null);
  assert.equal(scheduled.delay, 1000);
  scheduled.callback();
  assert.equal(revoked, "blob:test-pdf");
} finally {
  globalThis.setTimeout = originalSetTimeout;
  globalThis.URL = originalUrl;
}

const oldOrder = {account_key: "A", order_id: "1", date_last_updated: "2026-10-09T12:00:00Z", total_amount: "50"};
const merged = salesMergeRows([oldOrder], [{...oldOrder, total_amount: "10", date_last_updated: "2026-10-09T11:00:00Z"}, {order_id: "2"}], "order_id");
assert.equal(merged.length, 2, "overlapping pagination must not duplicate orders");
assert.equal(merged[0].total_amount, "50", "older page must not replace a newer order");
assert.equal(salesMergeRows([oldOrder], [{...oldOrder, account_key:"B"}], "order_id").length, 2, "same order id across accounts stays distinct");
assert.equal(salesMergeRows([{shipment_id:"S"}], [{shipment_id:"S"}], "shipment_id").length, 1, "a pack is shown only once");

assert.equal(salesAftersalesKey({case_id: "claim:42", claim_id: "42"}), "claim:42", "the backend case id is the stable key");
assert.equal(salesAftersalesKey({claim_id: "42"}), "claim:42", "older claim-only rows have a stable fallback key");
const claimPage = [{case_id: "claim:42", last_updated: "2026-10-09T12:00:00Z", status: "open"}];
const refundPage = [{case_id: "order:100:refund", type: "refund", claim_id: null}];
const aftersalesMerged = salesMergeRows(claimPage, [...claimPage, ...refundPage], "case_id");
assert.equal(aftersalesMerged.length, 2, "overlapping aftersales pages deduplicate by case id and preserve refund-only cases");
assert.equal(salesAttentionCount({total: 3, coverage: {last_success_at: "2026-10-09T12:00:00Z"}}), 3);
assert.equal(salesAttentionCount({total: 3, coverage: {status: "running"}}, true), null, "first incomplete aftersales sync leaves its count unknown");
assert.equal(salesAttentionCount({total: 3, coverage: {status: "running", last_success_at: "2026-10-09T12:00:00Z"}}, true), 3, "a running refresh keeps the last successful snapshot count visible");
assert.equal(salesAttentionCount({total: -1, coverage: {status: "complete"}}, true), null, "invalid totals are never shown as counts");
