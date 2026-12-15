import { afterEach, describe, expect, it, vi } from "vitest";
import { ChannelInventoryError, confirmChannelPlan, fetchChannelAccounts, fetchChannelCatalog, fetchChannelPlan, previewChannelInventory, readChannelInventory, reconcileChannelPlan } from "./channelInventoryApi";

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
const mockCsrf = () => vi.spyOn(document, "querySelector").mockImplementation((selector) => selector.includes("csrf-token") ? { content: "synthetic-csrf" } as HTMLMetaElement : null);

describe("channel inventory API contract", () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });
  it("reads account and plan routes through the local Application API", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(json({ data: { accounts: [{ channel_account_key: "acct 1", display_name: "Store", channel: "mercado_libre" }] } })).mockResolvedValueOnce(json({ data: { plan_id: "p/1", status: "UNKNOWN" } }));
    vi.stubGlobal("fetch", fetch);
    await expect(fetchChannelAccounts()).resolves.toMatchObject([{ channel_account_key: "acct 1" }]);
    await expect(fetchChannelPlan("acct 1", "p/1")).resolves.toMatchObject({ plan_id: "p/1" });
    expect(String(fetch.mock.calls[0]?.[0])).toBe("/api/v1/channel/inventory/accounts");
    expect(String(fetch.mock.calls[1]?.[0])).toBe("/api/v1/channel/inventory/accounts/acct%201/plans/p%2F1");
  });
  it("can request a product-scoped catalog while preserving the unfiltered route", async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(json({ data: { rows: [] } })));
    vi.stubGlobal("fetch", fetch);
    await fetchChannelCatalog("acct 1");
    await fetchChannelCatalog("acct 1", undefined, "alfombra ovalada");
    expect(String(fetch.mock.calls[0]?.[0])).toBe("/api/v1/channel/inventory/accounts/acct%201/catalog");
    expect(String(fetch.mock.calls[1]?.[0])).toBe("/api/v1/channel/inventory/accounts/acct%201/catalog?product_key=alfombra%20ovalada");
  });
  it("sends read, preview, confirm, and reconcile DTOs with CSRF and stable idempotency headers", async () => {
    mockCsrf();
    const fetch = vi.fn()
      .mockResolvedValueOnce(json({ data: { rows: [] } }))
      .mockResolvedValueOnce(json({ data: { rows: [], plan_id: "plan-1", status: "PREVIEW", version: 1 } }))
      .mockResolvedValueOnce(json({ data: { plan_id: "plan-1", status: "QUEUED", version: 2 } }))
      .mockResolvedValueOnce(json({ data: { plan_id: "plan-1", status: "RUNNING", version: 3 } }));
    vi.stubGlobal("fetch", fetch);
    await readChannelInventory("acct-1", [{ item_id: "MLC123", variation_id: null }], "read-key");
    const body = { reason: "physical check", targets: [{ item_id: "MLC123", variation_id: null, quantity: 0, expected_quantity: 9 }] };
    await previewChannelInventory("acct-1", body, "preview-key");
    await confirmChannelPlan("acct-1", "plan-1", 1, "confirm-key");
    await reconcileChannelPlan("acct-1", "plan-1", "reconcile-key");
    const requests = fetch.mock.calls.map((call) => call[1] as RequestInit);
    expect(requests.map((request) => request.body)).toEqual([JSON.stringify({ targets: [{ item_id: "MLC123", variation_id: null }] }), JSON.stringify(body), JSON.stringify({ expected_version: 1 }), JSON.stringify({})]);
    for (const [index, key] of ["read-key", "preview-key", "confirm-key", "reconcile-key"].entries()) {
      const headers = new Headers(requests[index]?.headers);
      expect(headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
      expect(headers.get("Idempotency-Key")).toBe(key);
    }
    expect(String(fetch.mock.calls[2]?.[0])).toContain("/plans/plan-1/confirm");
    expect(String(fetch.mock.calls[3]?.[0])).toContain("/plans/plan-1/reconcile");
  });
  it("marks uncertain mutation outcomes separately from safe GET failures", async () => {
    mockCsrf();
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
    await expect(confirmChannelPlan("a", "p", 1, "confirm-key")).rejects.toMatchObject({ unknown: true });
    await expect(fetchChannelPlan("a", "p")).rejects.toMatchObject({ unknown: false });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ error: { code: "conflict" } }, 409)));
    await expect(previewChannelInventory("a", { reason: "count", targets: [{ item_id: "MLC1", variation_id: null, quantity: 1, expected_quantity: 2 }] }, "k"))
      .rejects.toMatchObject({ unknown: false, status: 409 });
  });
  it("treats malformed successful confirmation responses as unknown", async () => {
    mockCsrf();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ unexpected: true })));
    await expect(confirmChannelPlan("a", "p", 1, "same-key")).rejects.toMatchObject({ unknown: true });
  });

  it("does not hide permission and maintenance failures behind an unknown response", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ error: { code: "MAINTENANCE_READ_ONLY" } }, 503)));
    await expect(fetchChannelAccounts()).rejects.toMatchObject<Partial<ChannelInventoryError>>({ message: "系统处于只读维护模式。", unknown: false });
  });
});


describe("inventory read security recovery", () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); document.head.innerHTML = ""; });
  it("renews expired CSRF once for read only and keeps the original request key", async () => {
    document.head.innerHTML = '<meta name="csrf-token" content="old">';
    const fetch = vi.fn()
      .mockResolvedValueOnce(json({ error: { code: "forbidden", details: { reason: "csrf_expired" } } }, 403))
      .mockResolvedValueOnce(new Response('<meta name="csrf-token" content="fresh">'))
      .mockResolvedValueOnce(json({ data: { rows: [] } }));
    vi.stubGlobal("fetch", fetch);
    await readChannelInventory("a", [{ item_id: "MLC123", variation_id: null }], "stable");
    expect(fetch).toHaveBeenCalledTimes(3);
    const headers = new Headers(fetch.mock.calls[2]![1].headers);
    expect(headers.get("X-CSRF-Token")).toBe("fresh");
    expect(headers.get("Idempotency-Key")).toBe("stable");
  });
  it("never retries confirmation or origin failures", async () => {
    const fetch = vi.fn().mockResolvedValue(json({ error: { code: "forbidden", details: { reason: "csrf_expired" } } }, 403));
    vi.stubGlobal("fetch", fetch);
    await expect(confirmChannelPlan("a", "p", 1, "stable")).rejects.toMatchObject({ reason: "csrf_expired", unknown: false });
    expect(fetch).toHaveBeenCalledTimes(1);
    fetch.mockResolvedValue(json({ error: { code: "forbidden", details: { reason: "origin_mismatch" } } }, 403));
    await expect(readChannelInventory("a", [], "read")).rejects.toMatchObject({ reason: "origin_mismatch" });
    expect(fetch).toHaveBeenCalledTimes(2);
  });
});

describe("temporary inventory storage failures",()=>{
  afterEach(()=>{vi.unstubAllGlobals();vi.restoreAllMocks();vi.useRealTimers();});
  it("retries one read with the same key, never a confirmation",async()=>{
    vi.useFakeTimers();
    const busy=()=>json({error:{code:"configuration_error",details:{reason:"storage_failure"}}},500);
    const fetch=vi.fn().mockResolvedValueOnce(busy()).mockResolvedValueOnce(json({data:{rows:[]}})).mockResolvedValueOnce(busy());
    vi.stubGlobal("fetch",fetch);
    const response=readChannelInventory("a",[{item_id:"MLC123",variation_id:null}],"original");
    await vi.advanceTimersByTimeAsync(2500);
    expect(await response).toEqual({rows:[]});
    expect(fetch.mock.calls[1]![1].headers.get("Idempotency-Key")).toBe("original");
    await expect(confirmChannelPlan("a","id",1,"confirm")).rejects.toMatchObject({status:500});
    expect(fetch).toHaveBeenCalledTimes(3);
  });
  it.each([502,503,504,200])("recovers one unavailable read (%i) with the original key",async status=>{
    vi.useFakeTimers();
    const failed={item_id:"A",quantity:null,read_reason:"read_failed",http_status:null};
    const fetch=vi.fn().mockResolvedValueOnce(json({data:{rows:[failed]}},status))
      .mockResolvedValue(json({data:{rows:[{item_id:"A",quantity:0}]}}));
    vi.stubGlobal("fetch",fetch);
    const result=expect(readChannelInventory("a",[{item_id:"A",variation_id:null}],"stable"))
      .resolves.toMatchObject({rows:[{quantity:0}]});
    await vi.advanceTimersByTimeAsync(2500);
    await result;
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch.mock.calls[1]![1].headers.get("Idempotency-Key")).toBe("stable");
  });
  it.each([401,403,429])("leaves channel HTTP %i alone",async http_status=>{
    const fetch=vi.fn().mockResolvedValue(json({data:{rows:[{item_id:"A",quantity:null,read_reason:"read_failed",http_status}]}}));
    vi.stubGlobal("fetch",fetch);
    await readChannelInventory("a",[{item_id:"A",variation_id:null}]);
    expect(fetch).toHaveBeenCalledTimes(1);
  });
  it("does not replay 429",async()=>{
    const fetch=vi.fn().mockResolvedValueOnce(json({error:{}},429));
    vi.stubGlobal("fetch",fetch);
    await expect(readChannelInventory("a",[],"read")).rejects.toMatchObject({status:429});
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});
