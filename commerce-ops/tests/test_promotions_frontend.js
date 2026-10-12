import test from "node:test";
import assert from "node:assert/strict";

globalThis.document = { querySelector: () => null };
const { createSubmissionKey, catalogIsComplete, lightningPriceIssue, lightningStockIssue, isRepairableBlockedPlan, addCalendarDays, promotionDateDefaults, priceDiscountDateIssues, recoverPriceDiscountDraft, chileDateToken } = await import("../src/commerce_ops/web/static/js/promotions.js");

test("catalog completion follows the final page and rejects any page error", () => {
  assert.equal(catalogIsComplete(true, false), true);
  assert.equal(catalogIsComplete(false, false), false);
  assert.equal(catalogIsComplete(true, true), false);
});

test("PRICE_DISCOUNT defaults and validation use Chile calendar dates inclusively", () => {
  assert.deepEqual(promotionDateDefaults({ timezone: "America/Santiago", min_start_date: "2026-12-25", default_start_date: "2026-12-25", default_finish_date: "2027-01-07", max_duration_days: 14 }), {
    timezone: "America/Santiago", min_start_date: "2026-12-25", default_start_date: "2026-12-25", default_finish_date: "2027-01-07", max_duration_days: 14,
  });
  assert.equal(addCalendarDays("2026-12-25", 13), "2027-01-07");
  assert.equal(addCalendarDays("2026-09-05", 13), "2026-09-18"); // calendar-day arithmetic spans Chile's DST change
  assert.deepEqual(priceDiscountDateIssues("2026-12-25", "2027-01-07", "2026-12-25", 14), null);
  assert.equal(priceDiscountDateIssues("2026-12-25", "2027-01-08", "2026-12-25", 14)?.field, "finish_date");
  assert.equal(priceDiscountDateIssues("2026-12-25", "2026-12-24", "2026-12-25", 14)?.field, "finish_date");
  assert.equal(priceDiscountDateIssues("2026-12-24", "2026-12-25", "2026-12-25", 14)?.field, "start_date");
});

test("catalog fallback derives Chile date from queried_at and preserves offset-free official dates", () => {
  const fallback = promotionDateDefaults(null, "2026-10-13T02:00:00Z");
  assert.equal(fallback.default_start_date, "2026-10-12");
  assert.equal(fallback.default_finish_date, "2026-10-25");
  assert.equal(promotionDateDefaults(null, "2026-12-31T23:00:00-03:00").default_start_date, "2026-12-31");
  assert.equal(chileDateToken("2026-10-13T00:00:00"), "2026-10-13");
  assert.equal(chileDateToken("2026-10-13T02:00:00Z"), "2026-10-12");
});

test("blocked PRICE_DISCOUNT repair preserves prices and resets only invalid dates", () => {
  const defaults = { start: "2026-10-13", finish: "2026-10-26" };
  const repaired = recoverPriceDiscountDraft({ deal_price: 8500, top_deal_price: 8200, start_date: "2026-10-13", finish_date: "2026-11-13" }, defaults, "2026-10-13", 14);
  assert.equal(repaired.deal_price, 8500);
  assert.equal(repaired.top_deal_price, 8200);
  assert.equal(repaired.start_date, defaults.start);
  assert.equal(repaired.finish_date, defaults.finish);
  assert.equal(repaired.finish_date_touched, false);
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
