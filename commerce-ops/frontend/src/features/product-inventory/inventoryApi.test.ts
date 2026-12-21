import { afterEach, describe, expect, it, vi } from "vitest";
import { confirmDistribution, fetchChannelSnapshot, inventoryRequest, postInventoryAction } from "./inventoryApi";

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });

describe("inventory API contracts", () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it("uses the frozen workspace channel route and unwraps the data envelope without dropping unknown fields", async () => {
    const fetch = vi.fn().mockResolvedValue(json({ data: { accounts: [], capabilities: { preview: true, confirm: false }, future: "kept" } }));
    vi.stubGlobal("fetch", fetch);
    await expect(fetchChannelSnapshot("product/1")).resolves.toMatchObject({ future: "kept" });
    expect(String(fetch.mock.calls[0]?.[0])).toBe("/api/v1/products/product%2F1/inventory/channels");
    expect(fetch.mock.calls[0]?.[1]).toMatchObject({ method: "GET" });
  });

  it("sends write requests with CSRF, stable body, and caller's original idempotency key", async () => {
    const fetch = vi.fn().mockResolvedValue(json({ data: { internal_sku: "SKU-1", balance: { on_hand: 4, revision: 8 } } }));
    vi.stubGlobal("fetch", fetch);
    vi.spyOn(document, "querySelector").mockReturnValue({ content: "csrf-fixture" } as HTMLMetaElement);
    const body = { action: "stocktake", internal_sku: "SKU-1", actual_quantity: 4, expected_balance_revision: 8, reason: "count" };
    await expect(postInventoryAction("p", { body, key: "same-request-key" })).resolves.toMatchObject({ internal_sku: "SKU-1" });
    expect(String(fetch.mock.calls[0]?.[0])).toBe("/api/v1/products/p/inventory/actions");
    const init = fetch.mock.calls[0]?.[1] as RequestInit;
    expect(init.body).toBe(JSON.stringify(body));
    const headers = new Headers(init.headers);
    expect(headers.get("X-CSRF-Token")).toBe("csrf-fixture");
    expect(headers.get("Idempotency-Key")).toBe("same-request-key");
  });

  it("keeps unknown write outcomes distinct from deterministic validation errors", async () => {
    vi.spyOn(document, "querySelector").mockReturnValue({ content: "csrf-fixture" } as HTMLMetaElement);
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
    await expect(inventoryRequest("/write", { method: "POST", body: {}, idempotencyKey: "k" })).rejects.toMatchObject({ unknown: true });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ error: { code: "conflict", details: { reason: "balance_revision_conflict" } } }, 409)));
    await expect(inventoryRequest("/write", { method: "POST", body: {}, idempotencyKey: "k" })).rejects.toMatchObject({ unknown: false, code: "conflict", reason: "balance_revision_conflict" });
  });

  it("shows the maintenance read-only reason from a forbidden response", async () => {
    vi.spyOn(document, "querySelector").mockReturnValue({ content: "csrf-fixture" } as HTMLMetaElement);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
      error: { code: "forbidden", details: { reason: "maintenance_read_only" } },
    }, 403)));
    await expect(inventoryRequest("/write", { method: "POST", body: {}, idempotencyKey: "k" }))
      .rejects.toMatchObject({
        message: "系统处于只读维护状态，暂不能写入。",
        code: "forbidden",
        reason: "maintenance_read_only",
        unknown: false,
      });
  });

  it("preserves unknown status for a successful HTTP write with a malformed envelope", async () => {
    vi.spyOn(document, "querySelector").mockReturnValue({ content: "csrf-fixture" } as HTMLMetaElement);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ unexpected: true })));
    await expect(inventoryRequest("/write", { method: "POST", body: {}, idempotencyKey: "k" })).rejects.toMatchObject({ unknown: true });
  });

  it("keeps distribution confirmation empty-body and per-plan", async () => {
    const fetch = vi.fn().mockResolvedValue(json({ data: { distribution_id: "dist-1", status: "QUEUED" } }));
    vi.stubGlobal("fetch", fetch);
    vi.spyOn(document, "querySelector").mockReturnValue({ content: "csrf-fixture" } as HTMLMetaElement);
    await expect(confirmDistribution("p", "dist/1", "confirm-key")).resolves.toMatchObject({ status: "QUEUED" });
    expect(String(fetch.mock.calls[0]?.[0])).toBe("/api/v1/products/p/inventory/distributions/dist%2F1/confirm");
    expect(fetch.mock.calls[0]?.[1]).toMatchObject({ method: "POST", body: "{}" });
    expect(new Headers((fetch.mock.calls[0]?.[1] as RequestInit).headers).get("Idempotency-Key")).toBe("confirm-key");
  });
});

describe("cost session safety",()=>{
 afterEach(()=>{vi.unstubAllGlobals();vi.restoreAllMocks();document.head.innerHTML=""});
 const page=(actor:string,token:string)=>'<meta name="app-role" content="admin"><meta name="app-actor" content="'+actor+'"><meta name="csrf-token" content="'+token+'">';
 it("distinguishes expired session from permission rejection without replay",async()=>{
   document.head.innerHTML=page("demo","old");
   const fetch=vi.fn().mockResolvedValue(json({error:{code:"forbidden",details:{reason:"csrf_expired"}}},403));
   vi.stubGlobal("fetch",fetch);
   await expect(postInventoryAction("demo",{body:{action:"record_cost"},key:"stable"})).rejects.toThrow(/已过期/);
   expect(fetch).toHaveBeenCalledTimes(1);
 });
 it("stops before mutation when the operator changed",async()=>{
   document.head.innerHTML=page("demo","old");
   vi.spyOn(performance,"now").mockReturnValue(1800001);
   const fetch=vi.fn().mockResolvedValue(new Response(page("other","fresh")));
   vi.stubGlobal("fetch",fetch);
   await expect(postInventoryAction("demo",{body:{action:"record_cost"},key:"stable"})).rejects.toThrow(/未发送/);
   expect(fetch).toHaveBeenCalledTimes(1);
 });
 it("renews once for long-lived cost batches",async()=>{
   document.head.innerHTML=page("demo","old");
   vi.spyOn(performance,"now").mockReturnValue(1800001);
   const fetch=vi.fn().mockResolvedValueOnce(new Response(page("demo","fresh"))).mockResolvedValueOnce(json({data:{}})).mockResolvedValueOnce(json({data:{}}));
   vi.stubGlobal("fetch",fetch);
   for(const key of ["a","b"])await postInventoryAction("demo",{body:{action:"record_cost"},key});
   expect(fetch).toHaveBeenCalledTimes(3);
   expect(fetch.mock.calls[1]?.[1].headers["X-CSRF-Token"]).toBe("fresh");
 });
});
