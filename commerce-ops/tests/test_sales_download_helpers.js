const assert = require("node:assert/strict");
const {
  makeIdempotencyKey, scheduleObjectUrlRelease, salesContentsStatus, salesDistinctSpecCount, salesUnitCount, salesVariantText,
} = require("../src/commerce_ops/web/static/js/sales.js");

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
