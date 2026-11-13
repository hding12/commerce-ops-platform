import { afterEach, describe, expect, it, vi } from "vitest";
import { enqueueAnalyticsRefresh, exportAnalytics, fetchAdsAccounts, fetchAnalytics, exportLegacyCsv, streamLegacySnapshot } from "./adsAnalyticsApi";

const jsonResponse = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

describe("Ads analytics API contracts", () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it("loads only the returned authorized accounts and tolerates added fields", async () => {
    const fetch = vi.fn().mockResolvedValue(jsonResponse({ data: [{ channel_account_key: "ml-1", display_name: "Cuenta", future_field: true }] }));
    vi.stubGlobal("fetch", fetch);
    await expect(fetchAdsAccounts()).resolves.toEqual([{ channel_account_key: "ml-1", display_name: "Cuenta", future_field: true }]);
    expect(String(fetch.mock.calls[0]?.[0])).toContain("/api/ads/accounts");
  });

  it("pins scope and version in analytics reads, omitting version only for a fresh latest read", async () => {
    const payload = { data: { account_key: "ml-1", version: 9, latest_version: 10, rows: [], daily: [], scope: { key: "group:g", level: "group", name: "Group", unknown_field: "kept" }, changes: [], future_field: 1 } };
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(jsonResponse(payload)));
    vi.stubGlobal("fetch", fetch);
    const report = await fetchAnalytics({ accountKey: "ml-1", dateFrom: "2026-10-01", dateTo: "2026-10-07", scopeKey: "group:g", view: "items", version: 9 });
    expect(report.scope?.unknown_field).toBe("kept");
    expect(String(fetch.mock.calls[0]?.[0])).toContain("scope_key=group%3Ag");
    expect(String(fetch.mock.calls[0]?.[0])).toContain("version=9");
    await fetchAnalytics({ accountKey: "ml-1", dateFrom: "2026-10-01", dateTo: "2026-10-07", scopeKey: "store", view: "groups", version: null });
    expect(String(fetch.mock.calls[1]?.[0])).not.toContain("version=");
  });

  it("queues a local refresh with CSRF and preserves the exact request date range", async () => {
    const fetch = vi.fn().mockResolvedValue(jsonResponse({ data: { run_id: "run-1", status: "QUEUED", future_status: "new" } }));
    vi.stubGlobal("fetch", fetch);
    vi.spyOn(document, "querySelector").mockReturnValue({ content: "csrf-test" } as HTMLMetaElement);
    await expect(enqueueAnalyticsRefresh({ accountKey: "ml-1", dateFrom: "2026-10-01", dateTo: "2026-10-14" }, "ads-refresh-stable-key-1")).resolves.toMatchObject({ run_id: "run-1", status: "QUEUED" });
    expect(fetch.mock.calls[0]?.[1]).toMatchObject({ method: "POST", body: JSON.stringify({ account_key: "ml-1", date_from: "2026-10-01", date_to: "2026-10-14" }) });
    expect(new Headers((fetch.mock.calls[0]?.[1] as RequestInit).headers).get("X-CSRF-Token")).toBe("csrf-test");
    expect(new Headers((fetch.mock.calls[0]?.[1] as RequestInit).headers).get("Idempotency-Key")).toBe("ads-refresh-stable-key-1");
  });

  it("exports current analytics only with a fixed version and keeps legacy raw export routes distinct", async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(new Response("ok", { status: 200, headers: { "Content-Type": "text/csv" } })));
    vi.stubGlobal("fetch", fetch);
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:test");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    await exportAnalytics({ accountKey: "ml-1", dateFrom: "2026-10-01", dateTo: "2026-10-07", scopeKey: "campaign:c1", version: 9, view: "groups", kind: "table", format: "csv", search: "bag", sort: "spend", ascending: false, statusFilter: "active", performanceFilter: "roas_below", roasBelow: 2 });
    expect(String(fetch.mock.calls[0]?.[0])).toContain("/api/ads/analytics/export?");
    expect(String(fetch.mock.calls[0]?.[0])).toContain("version=9");
    expect(String(fetch.mock.calls[0]?.[0])).toContain("kind=table");
    expect(String(fetch.mock.calls[0]?.[0])).toContain("status_filter=active");
    expect(String(fetch.mock.calls[0]?.[0])).toContain("performance_filter=roas_below");
    expect(String(fetch.mock.calls[0]?.[0])).toContain("roas_below=2");
    await exportLegacyCsv({ accountKey: "ml-1", dateFrom: "2026-10-01", dateTo: "2026-10-07", campaignId: "c1", kind: "items" });
    expect(String(fetch.mock.calls[1]?.[0])).toContain("/api/ads/export?");
    expect(String(fetch.mock.calls[1]?.[0])).toContain("campaign_id=c1");
    await exportAnalytics({ accountKey: "ml-1", dateFrom: "2026-10-01", dateTo: "2026-10-07", scopeKey: "store", version: 9, view: "groups", kind: "table", format: "json", entityKeys: ["campaign:c2", "campaign:c1"] });
    expect(new URL(String(fetch.mock.calls[2]?.[0]), "https://example.invalid").searchParams.getAll("entity_key")).toEqual(["campaign:c2", "campaign:c1"]);
  });

  it("consumes the original snapshot stream and does not claim completion without its complete frame", async () => {
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('{"type":"progress","requests":1}\n{"type":"complete","snapshot":{"date":"2026-10-01"}}\n'));
        controller.close();
      },
    });
    const fetch = vi.fn().mockResolvedValue(new Response(stream, { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const events: unknown[] = [];
    await streamLegacySnapshot({ accountKey: "ml-1", dateFrom: "2026-10-01", dateTo: "2026-10-07" }, (event) => events.push(event), new AbortController().signal);
    expect(String(fetch.mock.calls[0]?.[0])).toContain("/api/ads/export-snapshot?");
    expect(events).toEqual([{ type: "progress", requests: 1 }, { type: "complete", snapshot: { date: "2026-10-01" } }]);
  });
});
