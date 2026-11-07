import { describe, expect, it } from "vitest";
import { clp, costLines, estimateSummary, rowKey, safeCostImage, staleReasons, subjectFor } from "./channelCostingModel";

describe("costing snapshot projection", () => {
  it("keeps incomplete component, official fee, and packaging source amounts explicit", () => {
    const snapshot = {
      cost: { components: [{ internal_sku: "SKU-A", units: 2, purchase_cost: { amount: 1200 } }, { internal_sku: "SKU-B", units: 1, purchase_cost: null }] },
      fees: { listing: { amount: null, evidence: { reason: "quote_unavailable" } }, shipping: { amount: 450, evidence: { reason: "quoted" } } },
      custom_fees: [{ label: "Local handling", amount_clp: 200 }], totals: { known_subtotal_clp: 3050, total_clp: null },
      staleness: { status: "stale", reasons: ["rules_changed", "quote_expired"] },
    };
    expect(estimateSummary(snapshot)).toBe("已知成本 CLP 3.050 · 总成本未完整");
    expect(costLines(snapshot)).toEqual(["SKU-A：2 × CLP 1.200", "SKU-B：1 × 成本未知", "销售佣金（含固定费）：未知（暂缺官方报价）", "运费：CLP 450", "Local handling：CLP 200"]);
    expect(staleReasons(snapshot)).toEqual(["店铺规则已变化", "官方报价超过 24 小时"]);
    expect(clp(null)).toBe("未知");
  });
  it("uses exact linked listing identity and only allows trusted image sources", () => {
    const row = { external_listing_id: "MLC123", external_member_id: "23" };
    expect(rowKey(row)).toBe("MLC123::23");
    expect(subjectFor(row)).toEqual({ kind: "listing", item_id: "MLC123", variation_id: "23" });
    expect(subjectFor({ external_listing_id: "MLC123", external_member_id: null })).toEqual({ kind: "listing", item_id: "MLC123" });
    expect(safeCostImage("https://http2.mlstatic.com/item.jpg", "https://ops.example")).toBe("https://http2.mlstatic.com/item.jpg");
    expect(safeCostImage("https://evil.example/item.jpg", "https://ops.example")).toBe("");
  });
});
