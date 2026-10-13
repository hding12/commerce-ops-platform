import test from "node:test";
import assert from "node:assert/strict";

globalThis.document = { querySelector: () => null };
const { costingIdempotencyKey, costingSnapshotLabel } = await import("../src/commerce_ops/web/static/js/costing.js");

test("cost display never treats missing total as zero", () => {
  assert.equal(costingSnapshotLabel({ cost: { known_subtotal_clp: 350 }, totals: { known_subtotal_clp: 350, total_clp: null, gross_profit_clp: null } }), "已知成本 CLP 350 · 总成本未完整");
  assert.equal(costingSnapshotLabel({ cost: {}, totals: { total_clp: null, gross_profit_clp: null } }), "成本未知，缺少必要来源");
  assert.equal(costingSnapshotLabel({ totals: { total_clp: 400, gross_profit_clp: -100 } }), "完整成本 CLP 400 · 毛利 CLP -100");
});

test("costing writes use secure unique idempotency keys", () => {
  assert.match(costingIdempotencyKey({ randomUUID: () => "uuid-synthetic" }), /^uuid-synthetic$/);
  assert.match(costingIdempotencyKey({ getRandomValues(bytes) { bytes.fill(0x2a); return bytes; } }), /^[0-9a-f]{32}$/);
  assert.throws(() => costingIdempotencyKey({}), /安全提交/);
});
