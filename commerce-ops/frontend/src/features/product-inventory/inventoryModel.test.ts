import { describe, expect, it, vi } from "vitest";
import { buildBatchItems, parseBatchDraft, runBatch } from "./inventoryModel";

const sku = (key: string, onHand: number, revision = 3) => ({ internal_sku: key, status: "active", balance: { on_hand: onHand, revision } });

describe("inventory model", () => {
  it("freezes the confirmed amount for each SKU without a stock revision", () => {
    const result = buildBatchItems({ skus: [{internal_sku:"S"}], action:"record_cost", values:{S:"90"}, reason:"test", makeKey:()=>"k" });
    expect(result.ok && result.items[0]?.body).toEqual({action:"record_cost",internal_sku:"S",amount:90,currency:"CLP",reason:"test",set_as_current:true});
    expect(parseBatchDraft(JSON.stringify({version:1,productKey:"p",actor:"a",items:[{key:"k",bodyText:'{"action":"stocktake","internal_sku":"S"}'}]}),"p","a")?.invalid).toBe(true);
  });

  it("stops a batch at UNKNOWN and retries only the exact frozen body/key", async () => {
    const result = buildBatchItems({ skus: [sku("SKU-1", 2), sku("SKU-2", 6)], action: "record_cost", values: { "SKU-1": "1", "SKU-2": "2" }, reason: "arrival", makeKey: vi.fn().mockReturnValueOnce("same-1").mockReturnValueOnce("same-2") });
    if (!result.ok) throw new Error(result.message);
    const draft = { version: 1 as const, productKey: "p", actor: "a", items: result.items };
    const calls: Array<[string, string]> = [];
    const send = vi.fn(async (body: string, key: string) => {
      calls.push([body, key]);
      if (calls.length === 1) throw Object.assign(new Error("unknown"), { unknown: true });
      return { internal_sku: JSON.parse(body).internal_sku, amount: 1 };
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
