import { describe, expect, it } from "vitest";
import { compositeRowKey, mergeSalesRows, pageEnvelopeSchema } from "./salesDomain";

describe("sales domain projections", () => {
  it.each(["paris", "all"])("accepts %s deadline summaries", (deadline_scope) => {
    const result = pageEnvelopeSchema.parse({ data: { items: [], total: 0, page: 1, page_size: 50, summary: { deadline_scope, due_soon_orders: 3, overdue_orders: 1 } } });
    expect(result.data.summary?.deadline_scope).toBe(deadline_scope);
  });
  it("accepts the real data envelope while preserving future projection fields", () => {
    const result = pageEnvelopeSchema.parse({ data: { items: [{ account_key: "synthetic", order_id: "o1", future_projection: { source: "fixture" } }], total: 1, page: 1, page_size: 50, coverage: { status: "complete" }, future_page_field: true } });
    expect(result.data.items[0]?.future_projection).toEqual({ source: "fixture" });
    expect(result.data.future_page_field).toBe(true);
  });

  it("accepts per-account coverage arrays from the unified workbench contract", () => {
    const result = pageEnvelopeSchema.parse({ data: { items: [], total: 0, page: 1, page_size: 50, coverage: [{ account_key: "shop-a", channel: "paris", status: "complete", last_success_at: "2026-11-30T10:00:00Z" }] } });
    expect(Array.isArray(result.data.coverage)).toBe(true);
  });

  it("deduplicates overlapping pages per account and keeps the newest observed row", () => {
    const first = { account_key: "synthetic", order_id: "o1", date_last_updated: "2026-10-20T10:00:00Z", status: "pending" };
    const newer = { ...first, date_last_updated: "2026-10-20T11:00:00Z", status: "paid" };
    const otherAccount = { ...newer, account_key: "other" };
    expect(mergeSalesRows([first], [newer, otherAccount], "orders")).toEqual([newer, otherAccount]);
  });

  it("keeps identical external ids distinct across channels and accounts", () => {
    const ml = { channel: "mercado_libre", account_key: "ml-one", order_id: "same" };
    const paris = { channel: "paris", account_key: "paris-one", order_id: "same" };
    expect(compositeRowKey(ml, "orders")).not.toBe(compositeRowKey(paris, "orders"));
  });
});
