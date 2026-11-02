import { describe, expect, it } from "vitest";
import { buildPlanDraftBody, mediaReadiness, type PackagingContract } from "./submitModel";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";

function baseSnapshot(selected: Record<string, unknown>[]): PublishDraftSnapshot {
  return {
    version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-1",
    category: { category_id: "category-leaf", name: "Abrigo" }, modeValue: "one_listing_per_sku", title: "Abrigo",
    description: "Abrigo azul", selected,
  } as PublishDraftSnapshot;
}

describe("buildPlanDraftBody", () => {
  it("accepts legacy single-unit drafts without units and never defaults packaging quantities", () => {
    const legacy = baseSnapshot([{ internal_sku: "sku-red", variant_key: "variant-red", price: "12000", qty: "2" }]);
    expect(buildPlanDraftBody(legacy).members[0]?.units_per_sale).toBe(1);
    expect(() => buildPlanDraftBody({ ...legacy, packagingId: "pack-1", packagingVersion: 1 })).toThrow();
  });
  it("keeps explicit variant identity and omits non-uniform attrs for ordinary one-listing-per-SKU", () => {
    const body = buildPlanDraftBody({ ...baseSnapshot([
      { internal_sku: "sku-red", variant_key: "variant-red", price: "12000", qty: "2", units: "1" },
      { internal_sku: "sku-blue", variant_key: "variant-blue", price: "13000", qty: "1", units: "1" },
    ]), variationAttributes: { "sku-red": { SIZE: "S" }, "sku-blue": { SIZE: "M" } } });
    expect(body.members.map((member) => [member.internal_sku, member.variant_key])).toEqual([
      ["sku-red", "variant-red"], ["sku-blue", "variant-blue"],
    ]);
    expect(body.content.variation_attributes).toEqual({});
  });

  it("allows repeated individual values when the complete legacy variation combinations differ", () => {
    const body = buildPlanDraftBody({
      ...baseSnapshot([
        { internal_sku: "sku-red-s", variant_key: "variant-red-s", price: "12000", qty: "2", units: "1" },
        { internal_sku: "sku-red-m", variant_key: "variant-red-m", price: "12000", qty: "2", units: "1" },
      ]),
      modeValue: "one_listing_with_variations",
      variationAttributes: {
        "sku-red-s": { COLOR: "Rojo", SIZE: "S" },
        "sku-red-m": { COLOR: "Rojo", SIZE: "M" },
      },
    }, { channel: "mercado_libre", publishingModel: "legacy" });

    expect(body.content.variation_attributes).toEqual({
      "sku-red-s": { COLOR: "Rojo", SIZE: "S" },
      "sku-red-m": { COLOR: "Rojo", SIZE: "M" },
    });
  });

  it("rejects legacy members with the same complete variation combination", () => {
    const duplicate = {
      ...baseSnapshot([
        { internal_sku: "sku-red-s-a", variant_key: "variant-red-s-a", price: "12000", qty: "2", units: "1" },
        { internal_sku: "sku-red-s-b", variant_key: "variant-red-s-b", price: "12000", qty: "2", units: "1" },
      ]),
      modeValue: "one_listing_with_variations",
      variationAttributes: {
        "sku-red-s-a": { COLOR: "Rojo", SIZE: "S" },
        "sku-red-s-b": { COLOR: "rojo", SIZE: "S" },
      },
    } as PublishDraftSnapshot;

    expect(() => buildPlanDraftBody(duplicate, { channel: "mercado_libre", publishingModel: "legacy" }))
      .toThrow(/变体属性组合重复/);
  });

  it("preserves a fixed bundle as a null scalar SKU with its real component mapping", () => {
    const packaging: PackagingContract = {
      kind: "fixed_bundle", packaging_id: "pack-1", product_key: "product-1", version: 3,
      name: "Set de dos", units_per_sale: 3, internal_skus: ["sku-a", "sku-b"],
      components: [{ internal_sku: "sku-a", quantity: 2 }, { internal_sku: "sku-b", quantity: 1 }],
    };
    const body = buildPlanDraftBody({
      ...baseSnapshot([{
        internal_sku: null, variant_key: null, sale_identity: "pack-1-v3", price: "35000", qty: "1", units: "3",
      }]),
      packagingId: "pack-1", packagingVersion: 3,
    }, { channel: "paris", packaging, packagingRevisionId: "revision-1" });
    expect(body.members).toEqual([expect.objectContaining({
      internal_sku: null, variant_key: null, sale_identity: "pack-1-v3",
      components: [{ internal_sku: "sku-a", quantity: 2 }, { internal_sku: "sku-b", quantity: 1 }],
    })]);
  });

  it("rejects missing variant keys and inconsistent bundle quantities", () => {
    expect(() => buildPlanDraftBody(baseSnapshot([
      { internal_sku: "sku-a", price: "12000", qty: "1", units: "1" },
    ]))).toThrow(/variant_key/);
    const packaging: PackagingContract = { kind: "fixed_bundle", packaging_id: "pack-1", product_key: "product-1", version: 1,
      name: "Set", units_per_sale: 2, internal_skus: ["sku-a"], components: [{ internal_sku: "sku-a", quantity: 2 }] };
    expect(() => buildPlanDraftBody({
      ...baseSnapshot([{
        internal_sku: null, variant_key: null, sale_identity: "pack-1-v1", price: "12000", qty: "1", units: "1",
      }]), packagingId: "pack-1", packagingVersion: 1,
    }, { channel: "paris", packaging })).toThrow(/单位或当前包装组成/);
  });

  it("fails closed on invalid prices and non-ready media shapes", () => {
    expect(() => buildPlanDraftBody(baseSnapshot([
      { internal_sku: "sku-a", variant_key: "variant-a", price: "0", qty: "1", units: "1" },
    ]))).toThrow(/正整数/);
    expect(mediaReadiness({ plan_id: "plan-1", overall_ready: true })).toEqual({
      ready: true, missing: 0, pending: 0, failed: 0, unknown: 0, total: 0, retryableFailed: 0, retryToken: "",
    });
    expect(mediaReadiness({ overall_ready: true })).toBeNull();
  });

  it("rejects overlong descriptions instead of silently truncating them", () => {
    expect(() => buildPlanDraftBody({
      ...baseSnapshot([{ internal_sku: "sku-a", variant_key: "variant-a", price: "12000", qty: "1", units: "1" }]),
      description: `  ${"x".repeat(20001)}  `,
    })).toThrow(/描述不能超过 20,000 个字符/);
  });

  it("rejects a non-empty Paris description without a mapped official text field", () => {
    const parisSnapshot = {
      ...baseSnapshot([{ internal_sku: "sku-a", variant_key: "variant-a", price: "12000", qty: "1", units: "1" }]),
      category: { category_id: "family-1", name: "Family" },
      parisClassification: { category_id: "leaf-1", name: "Leaf" },
    } as PublishDraftSnapshot;
    expect(() => buildPlanDraftBody(parisSnapshot, { channel: "paris" }))
      .toThrow(/Paris 商品描述尚未映射到官方可写文本字段/);
  });

  it("uses the real modeValue and preserves Paris per-SKU attributes and pricing selection", () => {
    const body = buildPlanDraftBody({
      ...baseSnapshot([
        { internal_sku: "sku-a", variant_key: "variant-a", price: "1000", qty: "1", units: "1" },
        { internal_sku: "sku-b", variant_key: "variant-b", price: "1000", qty: "1", units: "1" },
      ]),
      category: { category_id: "family-1", name: "Family" },
      parisClassification: { category_id: "leaf-1", name: "Leaf" },
      parisDescriptionAttributeId: "DESCRIPTION_TEXT",
      modeValue: "one_listing_per_sku",
      variationAttributes: { "sku-a": { SIZE: "S" }, "sku-b": { SIZE: "M" } },
      parisPricing: {
        storePriceId: "store-paris", priceTypeId: "type-1", selectedStorePriceIds: ["store-paris", "store-easy"],
        samePrice: false, priceOverrides: { "store-easy": { "sku-a": "1100", "sku-b": "1200" } },
      },
    }, { channel: "paris" });
    expect(body.listing_mode).toBe("one_listing_per_sku");
    expect(body.content.variation_attributes).toEqual({ "sku-a": { SIZE: "S" }, "sku-b": { SIZE: "M" } });
    expect(body.content.paris_pricing).toEqual({
      store_price_id: "store-paris", price_type_id: "type-1", additional_store_price_ids: ["store-easy"],
      price_overrides: { "store-easy": { "sku-a": 1100, "sku-b": 1200 } },
    });
  });

  it("does not carry stale Paris overrides when samePrice is enabled", () => {
    const body = buildPlanDraftBody({
      ...baseSnapshot([{ internal_sku: "sku-a", variant_key: "variant-a", price: "1000", qty: "1", units: "1" }]),
      category: { category_id: "family-1" }, parisClassification: { category_id: "leaf-1" },
      parisDescriptionAttributeId: "DESCRIPTION_TEXT",
      parisPricing: { storePriceId: "store-paris", priceTypeId: "type-1", selectedStorePriceIds: ["store-paris", "store-easy"],
        samePrice: true, priceOverrides: { "store-easy": { "sku-a": "9999" } } },
    }, { channel: "paris" });
    expect(body.content.paris_pricing).toEqual({
      store_price_id: "store-paris", price_type_id: "type-1", additional_store_price_ids: ["store-easy"],
    });
  });
});
