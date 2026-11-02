import { afterEach, describe, expect, it, vi } from "vitest";
import { loadSubmitAccountModel, loadSubmitPackaging } from "./submitApi";

afterEach(() => vi.unstubAllGlobals());

describe("publish submit read contracts", () => {
  it("loads a fixed bundle only from the current product packaging response", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ data: {
      product_key: "product-1", current_product_revision_id: "revision-1", items: [{
        kind: "fixed_bundle", packaging_id: "pack-1", product_key: "product-1", version: 3,
        name: "Pack de dos", units_per_sale: 3, internal_skus: ["sku-a", "sku-b"],
        components: [{ internal_sku: "sku-a", quantity: 2 }, { internal_sku: "sku-b", quantity: 1 }],
        active: true, hero_sha256: "a".repeat(64), detail_sha256s: ["b".repeat(64)],
      }],
    } }), { status: 200, headers: { "Content-Type": "application/json" } }));
    vi.stubGlobal("fetch", fetchMock);
    const read = await loadSubmitPackaging("product-1", "pack-1", 3);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(read.revisionId).toBe("revision-1");
    expect(read.item).toMatchObject({ kind: "fixed_bundle", packaging_id: "pack-1", version: 3,
      name: "Pack de dos", components: [{ internal_sku: "sku-a", quantity: 2 }, { internal_sku: "sku-b", quantity: 1 }] });
  });

  it("rejects stale package revisions and requires a confirmed ML publishing model", async () => {
    const packagingFetch = vi.fn(async () => new Response(JSON.stringify({ data: {
      product_key: "product-1", current_product_revision_id: "revision-2", items: [{
        kind: "uniform", packaging_id: "pack-1", product_key: "product-1", version: 1,
        units_per_sale: 2, internal_skus: ["sku-a"], active: true,
      }],
    } }), { status: 200, headers: { "Content-Type": "application/json" } }));
    vi.stubGlobal("fetch", packagingFetch);
    const read = await loadSubmitPackaging("product-1", "pack-1", 1);
    expect(read.revisionId).toBe("revision-2");
    expect(read.item.kind).toBe("uniform");

    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ data: { account: {
      channel_account_key: "account-1", check: { ok: false, publishing_model: "legacy" },
    } } }), { status: 200, headers: { "Content-Type": "application/json" } })));
    await expect(loadSubmitAccountModel("account-1")).rejects.toThrow(/尚未确认/);
  });
});
