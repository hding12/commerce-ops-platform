import { describe, expect, it, vi } from "vitest";
import { buildBatchItems, issueWarning, parseBatchDraft, runBatch, safeDistributable, stocktakePreview } from "./inventoryModel";

const sku = (key: string, onHand: number, revision = 3) => ({ internal_sku: key, status: "active", balance: { on_hand: onHand, revision } });

describe("inventory model", () => {
  it("keeps missing occupancy unknown and protects confirmed plus unresolved units", () => {
    expect(safeDistributable(10, null)).toBeNull();
    expect(safeDistributable(10, { confirmed_allocated: 4, unknown_exposure: 2 })).toBe(4);
    expect(issueWarning(5, 10, { confirmed_allocated: 4, unknown_exposure: 2 })).toMatch(/不确定占用/);
    expect(issueWarning(4, 10, { confirmed_allocated: 4, unknown_exposure: 2 })).toBeNull();
  });

  it("treats stocktake as absolute target and preserves a zero count", () => {
    expect(stocktakePreview(11, 0)).toEqual({ before: 11, after: 0, delta: -11 });
    expect(stocktakePreview(null, 4)).toEqual({ before: null, after: 4, delta: null });
  });

  it("freezes each batch operation with an independent balance revision and key", () => {
    const makeKey = vi.fn().mockReturnValueOnce("k1").mockReturnValueOnce("k2");
    const result = buildBatchItems({ skus: [sku("SKU-1", 2), sku("SKU-2", 6, 7)], action: "stocktake", values: { "SKU-1": "0", "SKU-2": "5" }, reason: "counted", makeKey });
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.items.map((item) => [item.body.expected_balance_revision, item.body.actual_quantity, item.key])).toEqual([[3, 0, "k1"], [7, 5, "k2"]]);
      expect(JSON.parse(result.items[0]!.bodyText)).toEqual(result.items[0]!.body);
    }
  });

  it("fails closed if any stock revision is missing instead of rebasing an old request", () => {
    expect(buildBatchItems({ skus: [{ internal_sku: "SKU-1", balance: null }], action: "receive", values: { "SKU-1": "1" }, reason: "count", makeKey: () => "k" })).toMatchObject({ ok: false, message: expect.stringMatching(/版本未知/) });
    expect(parseBatchDraft(JSON.stringify({ version: 1, productKey: "p", actor: "a", items: [{ key: "old", bodyText: JSON.stringify({ action: "stocktake", internal_sku: "SKU-1", actual_quantity: 0, reason: "x" }), status: "unknown" }] }), "p", "a")).toMatchObject({ invalid: true });
  });

  it("stops a batch at UNKNOWN and retries only the exact frozen body/key", async () => {
    const result = buildBatchItems({ skus: [sku("SKU-1", 2), sku("SKU-2", 6)], action: "receive", values: { "SKU-1": "1", "SKU-2": "2" }, reason: "arrival", makeKey: vi.fn().mockReturnValueOnce("same-1").mockReturnValueOnce("same-2") });
    if (!result.ok) throw new Error(result.message);
    const draft = { version: 1 as const, productKey: "p", actor: "a", items: result.items };
    const calls: Array<[string, string]> = [];
    const send = vi.fn(async (body: string, key: string) => {
      calls.push([body, key]);
      if (calls.length === 1) throw Object.assign(new Error("unknown"), { unknown: true });
      return { operation_id: "operation-1", skus: [{ internal_sku: JSON.parse(body).internal_sku, resulting_balance: 3, revision: 4 }] };
    });
    await runBatch(draft, send, () => undefined);
    expect(calls).toEqual([[result.items[0]!.bodyText, "same-1"]]);
    const recovered = await runBatch(draft, send, () => undefined);
    expect(calls[1]).toEqual([result.items[0]!.bodyText, "same-1"]);
    expect(calls[2]).toEqual([result.items[1]!.bodyText, "same-2"]);
    expect(calls).toHaveLength(3);
    expect(recovered.items[0]?.status).toBe("succeeded");
    expect(recovered.items[1]?.status).toBe("succeeded");
  });
});
