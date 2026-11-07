import { describe, expect, it } from "vitest";
import { mergeSalesRows, pageEnvelopeSchema } from "./salesDomain";

describe("sales domain projections", () => {
  it("accepts the real data envelope while preserving future projection fields", () => {
    const result = pageEnvelopeSchema.parse({ data: { items: [{ account_key: "synthetic", order_id: "o1", future_projection: { source: "fixture" } }], total: 1, page: 1, page_size: 50, coverage: { status: "complete" }, future_page_field: true } });
    expect(result.data.items[0]?.future_projection).toEqual({ source: "fixture" });
    expect(result.data.future_page_field).toBe(true);
  });

  it("deduplicates overlapping pages per account and keeps the newest observed row", () => {
    const first = { account_key: "synthetic", order_id: "o1", date_last_updated: "2026-10-20T10:00:00Z", status: "pending" };
    const newer = { ...first, date_last_updated: "2026-10-20T11:00:00Z", status: "paid" };
    const otherAccount = { ...newer, account_key: "other" };
    expect(mergeSalesRows([first], [newer, otherAccount], "orders")).toEqual([newer, otherAccount]);
  });
});
