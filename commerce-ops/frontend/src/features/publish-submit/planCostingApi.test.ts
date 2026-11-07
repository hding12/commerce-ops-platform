import { afterEach, describe, expect, it, vi } from "vitest";
import { calculatePlanCost, type PlanCostBody } from "./planCostingApi";

describe("planCostingApi", () => {
  afterEach(() => { vi.unstubAllGlobals(); document.head.innerHTML = ""; });

  it("uses the existing costing endpoint, CSRF header, and exact idempotency key for plan subjects", async () => {
    document.head.innerHTML = '<meta name="csrf-token" content="test-csrf">';
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: { calculation_id: "cost-1" } }), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const body: PlanCostBody = {
      subject: { kind: "plan", plan_id: "channel.plan-1", sale_key: "sale-1", packaging_id: "package-1", packaging_version: 4 },
      inputs: { price_clp: 25000, scenario: "regular" }, idempotency_key: "original-cost-key",
    };
    await calculatePlanCost("acct/one", body, "original-cost-key");
    expect(fetch).toHaveBeenCalledOnce();
    expect(fetch.mock.calls[0]?.[0]).toBe("/api/costing/accounts/acct%2Fone/calculations");
    const init = fetch.mock.calls[0]?.[1] as RequestInit;
    expect(new Headers(init.headers).get("Idempotency-Key")).toBe("original-cost-key");
    expect(new Headers(init.headers).get("X-CSRF-Token")).toBe("test-csrf");
    expect(JSON.parse(String(init.body))).toEqual(body);
  });

  it("rejects a key/body mismatch before sending", async () => {
    const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
    const body: PlanCostBody = {
      subject: { kind: "plan", plan_id: "channel.plan-1", internal_sku: "sku-1" },
      inputs: { price_clp: 1000, scenario: "regular" }, idempotency_key: "body-key-0001",
    };
    expect(() => calculatePlanCost("account-1", body, "other-key-0001")).toThrow(/标识无效/);
    expect(fetch).not.toHaveBeenCalled();
  });
});
