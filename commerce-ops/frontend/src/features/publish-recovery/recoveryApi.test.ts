import { afterEach, describe, expect, it, vi } from "vitest";
import { getRecoveryUnits, loadParisRecoveryPricingOptions, postRecoveryDraft, postSubmissionAction } from "./recoveryApi";

const savedFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = savedFetch; vi.restoreAllMocks(); });

describe("recovery API contract", () => {
  it("reads the real recovery eligibility projection and validates its source identity", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: {
      source_plan_id: "plan-a", active_recovery_plan_id: null,
      units: [{ source_submission_id: "sub-a", listing_key: "listing-a", internal_skus: ["sku-a"], status: "failed", eligible: true, reason: null, unknown: false, associated_recovery_plan_id: null }],
    } }), { status: 200, headers: { "content-type": "application/json" } }));
    const data = await getRecoveryUnits("plan-a");
    expect(data.units[0]).toMatchObject({ source_submission_id: "sub-a", eligible: true, internal_skus: ["sku-a"] });
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(String(vi.mocked(globalThis.fetch).mock.calls[0]?.[0])).toContain("/api/v1/channel/plans/plan-a/recovery");
    expect(vi.mocked(globalThis.fetch).mock.calls[0]?.[1]?.method).toBe("GET");
  });

  it("sends category recovery and submission actions with the exact DTO and idempotency header", async () => {
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      void input; void init; return new Response("{}");
    });
    mockFetch
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { plan: { plan_id: "plan-new" }, recovery: {}, replayed: false } }), { status: 200, headers: { "content-type": "application/json" } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { submission: { submission_id: "sub-a" }, jobs: [] } }), { status: 200, headers: { "content-type": "application/json" } }));
    globalThis.fetch = mockFetch as typeof fetch;
    await postRecoveryDraft("plan-a", ["sub-a"], "key-recovery");
    await postSubmissionAction("sub-a", "reconcile", "key-reconcile");
    const [draftUrl, draftInit] = mockFetch.mock.calls[0]!;
    expect(String(draftUrl)).toContain("/api/v1/channel/plans/plan-a/recovery");
    expect(draftInit?.body).toBe(JSON.stringify({ submission_ids: ["sub-a"] }));
    expect(new Headers(draftInit?.headers).get("Idempotency-Key")).toBe("key-recovery");
    const [actionUrl, actionInit] = mockFetch.mock.calls[1]!;
    expect(String(actionUrl)).toContain("/api/v1/channel/submissions/sub-a/actions");
    expect(actionInit?.body).toBe(JSON.stringify({ action: "reconcile" }));
    expect(new Headers(actionInit?.headers).get("Idempotency-Key")).toBe("key-reconcile");
  });

  it("reads Paris pricing eligibility scoped to the selected account and leaf category", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: {
      category_id: "leaf / new", stores: [{ id: "paris", name: "Paris eCommers", channel_id: "channel-paris" }],
      price_types: [{ id: "price-type", name: "Precio" }], eligible_channel_ids: ["channel-paris"],
    } }), { status: 200, headers: { "content-type": "application/json" } }));
    const data = await loadParisRecoveryPricingOptions("account / a", "leaf / new");
    expect(data).toMatchObject({ category_id: "leaf / new", eligible_channel_ids: ["channel-paris"] });
    expect(String(vi.mocked(globalThis.fetch).mock.calls[0]?.[0])).toContain("channel_account_key=account%20%2F%20a&category_id=leaf%20%2F%20new");
    expect(vi.mocked(globalThis.fetch).mock.calls[0]?.[1]?.method).toBe("GET");
  });
});
