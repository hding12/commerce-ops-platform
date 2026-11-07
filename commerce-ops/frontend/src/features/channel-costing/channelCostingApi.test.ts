import { afterEach, describe, expect, it, vi } from "vitest";
import { calculate, CostingApiError, fetchCostingAccounts, fetchCostingCatalog, fetchListingEstimates, fetchRules, newCostingKey, saveRules } from "./channelCostingApi";

const json = (data: unknown, status = 200) => new Response(JSON.stringify(status >= 400 ? { error: { code: "CONFLICT", message: "revision conflict" } } : { data }), { status, headers: { "Content-Type": "application/json" } });
const csrf = () => vi.spyOn(document, "querySelector").mockImplementation((selector) => selector.includes("csrf-token") ? { content: "csrf-test" } as HTMLMetaElement : null);

describe("costing web Application API", () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });
  it("reads the real account, paginated linked catalog, rules and estimate projections", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(json([{ account_key: "acct-1", label: "Tienda" }]))
      .mockResolvedValueOnce(json({ rows: [{ external_listing_id: "MLC1", external_member_id: "9", packaging_name: "2 件套", units_per_sale: 2 }], next_cursor: "next" }))
      .mockResolvedValueOnce(json({ rows: [{ external_listing_id: "MLC2", external_member_id: null }], next_cursor: null }))
      .mockResolvedValueOnce(json([{ calculation_id: "cost-1", subject: { item_id: "MLC1", variation_id: "9" }, scenario: "regular" }]))
      .mockResolvedValueOnce(json({ revision: 3, rules: [{ kind: "percent", value: "4.5", label: "Handling" }] }));
    vi.stubGlobal("fetch", fetch);
    csrf();
    await expect(fetchCostingAccounts()).resolves.toEqual([{ account_key: "acct-1", label: "Tienda" }]);
    await expect(fetchCostingCatalog("acct-1")).resolves.toMatchObject([{ external_listing_id: "MLC1", packaging_name: "2 件套" }, { external_listing_id: "MLC2" }]);
    await expect(fetchListingEstimates("acct-1", ["MLC1"])).resolves.toMatchObject([{ calculation_id: "cost-1" }]);
    await expect(fetchRules("acct-1")).resolves.toMatchObject({ revision: 3 });
    expect(String(fetch.mock.calls[1]?.[0])).toBe("/api/v1/channel/inventory/accounts/acct-1/catalog?limit=100");
    expect(String(fetch.mock.calls[2]?.[0])).toBe("/api/v1/channel/inventory/accounts/acct-1/catalog?limit=100&cursor=next");
    expect(String(fetch.mock.calls[3]?.[0])).toBe("/api/costing/accounts/acct-1/listing-estimates");
    expect(fetch.mock.calls[3]?.[1]).toMatchObject({ method: "POST", body: JSON.stringify({ item_ids: ["MLC1"] }) });
  });
  it("sends estimate and Admin rules DTOs with CSRF and matching idempotency headers", async () => {
    csrf();
    const fetch = vi.fn().mockResolvedValueOnce(json({ calculation_id: "cost-1" })).mockResolvedValueOnce(json({ revision: 4 }));
    vi.stubGlobal("fetch", fetch);
    const estimateBody = { subject: { kind: "listing" as const, item_id: "MLC1", variation_id: "9" }, inputs: { scenario: "promotion" as const, price_clp: 19990 }, idempotency_key: "cost-key" };
    await calculate("acct-1", estimateBody, "cost-key");
    const rulesBody = { rules: [{ kind: "fixed_clp" as const, value: "250", label: "Empaque" }], expected_revision: 3, idempotency_key: "rules-key" };
    await saveRules("acct-1", rulesBody, "rules-key");
    expect((fetch.mock.calls[0]?.[1] as RequestInit).body).toBe(JSON.stringify(estimateBody));
    expect((fetch.mock.calls[1]?.[1] as RequestInit).body).toBe(JSON.stringify(rulesBody));
    for (const [index, key] of ["cost-key", "rules-key"].entries()) {
      const headers = new Headers((fetch.mock.calls[index]?.[1] as RequestInit).headers);
      expect(headers.get("X-CSRF-Token")).toBe("csrf-test"); expect(headers.get("Idempotency-Key")).toBe(key);
    }
  });
  it("keeps malformed write outcomes unknown, but reports an explicit CAS conflict as known", async () => {
    csrf(); vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response("bad json", { status: 200 })).mockResolvedValueOnce(json(null, 409)));
    await expect(calculate("a", { subject: { kind: "listing", item_id: "MLC1" }, inputs: { scenario: "regular" }, idempotency_key: "same-key" }, "same-key"))
      .rejects.toMatchObject<Partial<CostingApiError>>({ unknown: true });
    await expect(saveRules("a", { rules: [], expected_revision: 1, idempotency_key: "rules-key" }, "rules-key"))
      .rejects.toMatchObject({ unknown: false, status: 409 });
    expect(newCostingKey()).toMatch(/^[a-f\d-]{32,36}$/i);
  });
  it("treats a definitive maintenance gate response as rejected rather than unknown", async () => {
    csrf();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ error: { code: "MAINTENANCE_READ_ONLY", message: "maintenance" } }), { status: 503 })));
    await expect(saveRules("a", { rules: [], expected_revision: 0, idempotency_key: "maint-key" }, "maint-key"))
      .rejects.toMatchObject({ unknown: false, code: "MAINTENANCE_READ_ONLY" });
  });
});
