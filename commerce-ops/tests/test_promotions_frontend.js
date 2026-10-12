import test from "node:test";
import assert from "node:assert/strict";

globalThis.document = { querySelector: () => null };
const { createSubmissionKey, catalogIsComplete, lightningPriceIssue, lightningStockIssue, isRepairableBlockedPlan } = await import("../src/commerce_ops/web/static/js/promotions.js");

test("catalog completion follows the final page and rejects any page error", () => {
  assert.equal(catalogIsComplete(true, false), true);
  assert.equal(catalogIsComplete(false, false), false);
  assert.equal(catalogIsComplete(true, true), false);
});

test("only unconfirmed plans with every row BLOCKED are repairable", () => {
  const plan = { state: "BLOCKED", rows: [{ state: "BLOCKED" }, { state: "BLOCKED" }] };
  assert.equal(isRepairableBlockedPlan(plan), true);
  assert.equal(isRepairableBlockedPlan({ ...plan, confirmed_at: "synthetic" }), false);
  assert.equal(isRepairableBlockedPlan({ ...plan, rows: [{ state: "BLOCKED" }, { state: "UNKNOWN" }] }), false);
  assert.equal(isRepairableBlockedPlan({ ...plan, rows: [{ state: "BLOCKED" }, { state: "SENDING" }] }), false);
  assert.equal(isRepairableBlockedPlan({ ...plan, rows: [] }), false);
});

test("LIGHTNING price requires an integer within official bounds and below original price", () => {
  const context = { minimum: 80, maximum: 95, original: 100 };
  assert.equal(lightningPriceIssue(85, context), "");
  assert.match(lightningPriceIssue(undefined, context), /正整数/);
  assert.match(lightningPriceIssue(79, context), /80–95/);
  assert.match(lightningPriceIssue(96, context), /80–95/);
  assert.match(lightningPriceIssue(100, context), /低于原价/);
  assert.match(lightningPriceIssue(90, { minimum: 80, maximum: undefined, original: 100 }), /无法验证/);
  assert.match(lightningPriceIssue(101, { minimum: 80, maximum: 110, original: 100 }), /80–99/);
});

test("LIGHTNING stock requires official bounds and available inventory", () => {
  const context = { minimum: 5, maximum: 9, available: 7 };
  assert.equal(lightningStockIssue(5, context), "");
  assert.equal(lightningStockIssue(7, context), "");
  assert.match(lightningStockIssue("", context), /请填写/);
  assert.match(lightningStockIssue(4, context), /5–7/);
  assert.match(lightningStockIssue(8, context), /5–7/);
  assert.match(lightningStockIssue(5, { minimum: 5, maximum: 9, available: 3 }), /仅 3/);
  assert.match(lightningStockIssue(5, { minimum: 5, maximum: undefined, available: 9 }), /无法验证/);
});

test("submission keys use UUID v4 secure random fallback without randomUUID", () => {
  const original = globalThis.crypto;
  Object.defineProperty(globalThis, "crypto", { configurable: true, value: {
    getRandomValues(bytes) { bytes.fill(0); return bytes; },
  } });
  try {
    assert.match(createSubmissionKey(), /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-8[0-9a-f]{3}-[0-9a-f]{12}$/);
  } finally {
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: original });
  }
});

test("submission key creation fails when secure random values are unavailable", () => {
  const original = globalThis.crypto;
  Object.defineProperty(globalThis, "crypto", { configurable: true, value: {} });
  try {
    assert.throws(createSubmissionKey, /安全随机数/);
  } finally {
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: original });
  }
});
