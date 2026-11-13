import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { AdsCampaignReference } from "./AdsCampaignReference";
import { fetchAdsCampaignReference } from "./adsCampaignReferenceApi";

const query = { accountKey: "demo", campaignId: "c1", dateFrom: "2026-10-01", dateTo: "2026-10-14" };
const campaign = { id: "c1", budget: "12000", roas_target: "4.5", currency_id: "CLP", health: { impression_share: 0, top_impression_share: null } };
const report = (overrides = {}) => ({ channel_account_key: "demo", campaign_id: "c1", date_from: query.dateFrom, date_to: query.dateTo, observed_at: "2026-11-13T00:00:00Z", status: "fresh", currency_id: "CLP", campaigns: [campaign], ...overrides });
const reply = (data: unknown) => new Response(JSON.stringify({ data }), { headers: { "Content-Type": "application/json" } });
const props = { ...query, campaignName: "合成活动", actualRoas: 3.6, version: 4, onClose: vi.fn() };
beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function () { this.setAttribute("open", ""); };
  HTMLDialogElement.prototype.close = function () { this.removeAttribute("open"); };
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe("Ads campaign reference", () => {
  it("reuses the existing GET report and selects the exact campaign, not the first row", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(reply(report({ campaigns: [{ ...campaign, id: "c2", budget: 99 }, campaign] })));
    const result = await fetchAdsCampaignReference(query);
    expect(result.campaign?.budget).toBe(12000);
    const url = new URL(String(fetch.mock.calls[0]![0]));
    expect(url.pathname).toBe("/api/ads/report");
    expect(Object.fromEntries(url.searchParams)).toEqual({ account_key: "demo", campaign_id: "c1", date_from: query.dateFrom, date_to: query.dateTo });
    expect(fetch.mock.calls[0]![1]).toMatchObject({ method: "GET" });
  });
  it.each([{ channel_account_key: "other" }, { campaign_id: "c2" }, { date_from: "2026-10-02" }, { date_to: "2026-10-13" }, { campaigns: [campaign, campaign] }])("rejects mismatched or ambiguous report identity %j", async (override) => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(reply(report(override)));
    await expect(fetchAdsCampaignReference(query)).rejects.toThrow();
  });
  it("separates current configuration from versioned performance and preserves raw health values", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(reply(report()));
    render(<AdsCampaignReference {...props} />);
    expect(await screen.findByText("12.000 CLP")).toBeInTheDocument();
    expect(screen.getByText("4,50×")).toBeInTheDocument();
    expect(screen.getByText("3,60×")).toBeInTheDocument();
    expect(screen.getByText(/配置读取于/)).toHaveTextContent("2026/11/13");
    expect(screen.getByText(/2026-10-01 至 2026-10-14 · 数据版本 4/)).toBeInTheDocument();
    expect(screen.getByText(/不代表所选区间的历史目标/)).toBeInTheDocument();
    expect(screen.getByText("0")).toBeInTheDocument();
  });
  it("keeps zero, absent and malformed numbers distinct without inventing currency or fresh state", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(reply(report({ status: "stale", currency_id: null, campaigns: [{ ...campaign, budget: 0, roas_target: " ", currency_id: null }] })));
    render(<AdsCampaignReference {...props} />);
    expect(await screen.findByText("0 币种未知")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("读取失败，显示上次完整快照");
    expect(screen.queryByText("4,50×")).not.toBeInTheDocument();
  });
  it("handles error status in HTTP 200 and retries to an empty result", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(reply(report({ status: "error", campaigns: [] }))).mockResolvedValue(reply(report({ campaigns: [] })));
    render(<AdsCampaignReference {...props} />);
    fireEvent.click(await screen.findByRole("button", { name: "重试读取配置" }));
    expect(await screen.findByText("未返回此活动的预算与目标。")).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledTimes(2);
  });
  it("aborts reads and discards delayed results after account, campaign or date changes", async () => {
    let resolveOld!: (value: Response) => void;
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveOld = resolve; })).mockResolvedValue(reply(report({ date_from: "2026-10-02", campaigns: [] })));
    const view = render(<AdsCampaignReference {...props} />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    const signal = fetch.mock.calls[0]![1]!.signal!;
    view.rerender(<AdsCampaignReference {...props} dateFrom="2026-10-02" />);
    expect(await screen.findByText("未返回此活动的预算与目标。")).toBeInTheDocument();
    expect(signal.aborted).toBe(true);
    resolveOld(reply(report()));
    await waitFor(() => expect(screen.queryByText("12.000 CLP")).not.toBeInTheDocument());
    const nextSignal = fetch.mock.calls[1]![1]!.signal!;
    view.unmount();
    expect(nextSignal.aborted).toBe(true);
  });
});
