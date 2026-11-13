import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ApiError } from "../../shared/api/client";
import { AdsAnalyticsPage } from "./AdsAnalyticsPage";
import type { AnalyticsQuery } from "./adsAnalyticsApi";
import type { AnalyticsReport } from "./adsAnalyticsModel";

const api = vi.hoisted(() => ({
  fetchAdsAccounts: vi.fn(), fetchAnalytics: vi.fn(), enqueueAnalyticsRefresh: vi.fn(), exportAnalytics: vi.fn(),
  exportLegacyCsv: vi.fn(), streamLegacySnapshot: vi.fn(), downloadSnapshot: vi.fn(),
}));
vi.mock("./adsAnalyticsApi", () => api);

const daily = [
  { date: "2026-10-01", metrics: { spend: 10, revenue: 20, impressions: 100, clicks: 10, units: 1, conversions: 1, ctr: 10, cvr: 10, roas: 2 } },
  { date: "2026-10-02", metrics: { spend: 20, revenue: 80, impressions: 200, clicks: 20, units: 2, conversions: 4, ctr: 10, cvr: 20, roas: 4 } },
  { date: "2026-10-03", metrics: { spend: 30, revenue: 180, impressions: 300, clicks: 30, units: 3, conversions: 9, ctr: 10, cvr: 30, roas: 6 } },
];

function reportFor(query: AnalyticsQuery): AnalyticsReport {
  const common = { account_key: query.accountKey, version: query.version ?? 4, latest_version: 5, observed_at: "2026-10-03T00:00:00Z", time_zone: "America/Santiago", currency_id: "CLP", status: "ready", daily, coverage: { expected_days: 3, available_days: 3 }, sync: { run_id: null, status: null }, changes: [{ date: "2026-10-03", entity_key: "campaign:c1", metric: "spend", before: 20, after: 30 }] };
  if (query.scopeKey === "store") return { ...common, scope: { key: "store", level: "store", name: "Store" }, breadcrumbs: [{ key: "store", level: "store", name: "Store" }], rows: [{ key: "campaign:c1", level: "campaign", id: "c1", name: "Campaign One", status: "active", thumbnail: null, metrics: { spend: 60, revenue: 280, impressions: 600, clicks: 60, units: 6, roas: 4.66 } }] };
  if (query.scopeKey === "campaign:c1") return { ...common, scope: { key: "campaign:c1", level: "campaign", id: "c1", name: "Campaign One" }, breadcrumbs: [{ key: "store", level: "store", name: "Store" }, { key: "campaign:c1", level: "campaign", id: "c1", name: "Campaign One" }], rows: query.view === "groups" ? [{ key: "group:g1", level: "group", id: "g1", name: "Group A", status: "active", thumbnail: "https://img.example/group.jpg", metrics: { spend: 30, share: 10 } }] : [{ key: "item:i1", level: "item", id: "i1", name: "Item One", status: "active", thumbnail: "https://img.example/item.jpg", metrics: { spend: 30 } }] };
  if (query.scopeKey === "group:g1") return { ...common, scope: { key: "group:g1", level: "group", id: "g1", name: "Group A", thumbnail: "https://img.example/group.jpg" }, breadcrumbs: [{ key: "store", level: "store", name: "Store" }, { key: "campaign:c1", level: "campaign", id: "c1", name: "Campaign One" }, { key: "group:g1", level: "group", id: "g1", name: "Group A" }], rows: [{ key: "item:i1", level: "item", id: "i1", name: "Item One", status: "active", thumbnail: "https://img.example/item.jpg", metrics: { spend: 30 } }] };
  return { ...common, scope: { key: "item:i1", level: "item", id: "i1", name: "Item One", thumbnail: "https://img.example/item.jpg" }, breadcrumbs: [{ key: "store", level: "store", name: "Store" }, { key: "campaign:c1", level: "campaign", id: "c1", name: "Campaign One" }, { key: "group:g1", level: "group", id: "g1", name: "Group A" }, { key: "item:i1", level: "item", id: "i1", name: "Item One" }], rows: [] };
}

function setupUrl(extra = "") {
  window.history.replaceState(null, "", `/?account_key=ml-one&date_from=2026-10-01&date_to=2026-10-03&scope_key=store&version=4&view=groups&range=3&smooth=1&metrics=spend%2Croas${extra}`);
}

describe("AdsAnalyticsPage", () => {
  beforeEach(() => {
    HTMLDialogElement.prototype.showModal = function () { this.setAttribute("open", ""); };
    HTMLDialogElement.prototype.close = function () { this.removeAttribute("open"); };
    vi.clearAllMocks();
    vi.spyOn(window, "scrollTo").mockImplementation(() => undefined);
    vi.spyOn(window, "scrollY", "get").mockReturnValue(0);
    localStorage.clear();
    setupUrl();
    api.fetchAdsAccounts.mockResolvedValue([{ channel_account_key: "ml-one", display_name: "Tienda Uno" }, { channel_account_key: "ml-two", display_name: "Tienda Dos" }]);
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => reportFor(query));
    api.enqueueAnalyticsRefresh.mockResolvedValue({ run_id: "refresh-1", status: "QUEUED" });
    api.exportAnalytics.mockResolvedValue(undefined);
    api.exportLegacyCsv.mockResolvedValue(undefined);
  });
  afterEach(() => cleanup());

  it("loads campaign configuration only on explicit demand and keeps the analytics version fixed", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ data: { channel_account_key: "ml-one", campaign_id: "c1", date_from: "2026-10-01", date_to: "2026-10-03", status: "fresh", observed_at: "2026-11-13T00:00:00Z", currency_id: "CLP", campaigns: [{ id: "c1", budget: 10000, roas_target: 5 }] } }), { headers: { "Content-Type": "application/json" } }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    expect(screen.queryByRole("button", { name: "预算与目标" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Campaign One" }));
    const button = await screen.findByRole("button", { name: "预算与目标" });
    expect(fetch).not.toHaveBeenCalled();
    fireEvent.click(button);
    expect(await screen.findByText("10.000 CLP")).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(new URLSearchParams(window.location.search).get("version")).toBe("4");
    fireEvent.click(screen.getByRole("button", { name: "关闭预算与目标" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    fetch.mockRestore();
  });

  it("keeps the requested dataset version fixed until the user explicitly applies the new version", async () => {
    render(<AdsAnalyticsPage />);
    expect(await screen.findByRole("heading", { name: "店铺广告表现" })).toBeTruthy();
    expect(document.querySelector(".ads-scope-image")).toBeNull();
    expect(screen.getByRole("main")).toHaveAttribute("id", "main");
    expect(screen.getByRole("main")).toHaveAttribute("tabindex", "-1");
    expect(api.fetchAnalytics).toHaveBeenCalledWith(expect.objectContaining({ accountKey: "ml-one", scopeKey: "store", version: 4 }), expect.any(AbortSignal));
    expect(screen.getByText("新数据可用 · 版本 4 → 5")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "更新当前视图" }));
    await waitFor(() => expect(api.fetchAnalytics).toHaveBeenLastCalledWith(expect.objectContaining({ version: 5 }), expect.any(AbortSignal)));
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("version")).toBe("5"));
  });

  it("shows one neutral empty state when no ad account is authorized", async () => {
    api.fetchAdsAccounts.mockResolvedValueOnce([]);
    render(<AdsAnalyticsPage/>);
    expect(await screen.findByText("当前用户没有已授权的 Mercado Libre 广告账号。")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps an account loading failure visible instead of treating it as an empty account list", async () => {
    api.fetchAdsAccounts.mockRejectedValueOnce(new Error("合成账号服务失败"));
    render(<AdsAnalyticsPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("合成账号服务失败");
    expect(screen.queryByText("当前用户没有已授权的 Mercado Libre 广告账号。")).toBeNull();
  });

  it("clears the pinned version when exact dates change and loads the selected range's current version", async () => {
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => ({
      ...reportFor(query), version: query.dateFrom === "2026-10-02" ? 5 : 4,
    }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.click(screen.getByRole("button", { name: "统计日期范围" }));
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-10-02" } });
    fireEvent.click(screen.getByRole("button", { name: "应用日期" }));

    await waitFor(() => expect(api.fetchAnalytics).toHaveBeenCalledWith(
      expect.objectContaining({ accountKey: "ml-one", dateFrom: "2026-10-02", dateTo: "2026-10-03", version: null }),
      expect.any(AbortSignal),
    ));
    await waitFor(() => expect(api.fetchAnalytics).toHaveBeenLastCalledWith(
      expect.objectContaining({ dateFrom: "2026-10-02", version: 5 }), expect.any(AbortSignal),
    ));
    await waitFor(() => {
      const params = new URLSearchParams(window.location.search);
      expect(params.get("date_from")).toBe("2026-10-02");
      expect(params.get("date_to")).toBe("2026-10-03");
      expect(params.get("version")).toBe("5");
    });
  });

  it("falls back to raw daily values only after matching short-history data loads", async () => {
    setupUrl();
    const initialUrl = new URL(window.location.href);
    initialUrl.searchParams.set("smooth", "7");
    window.history.replaceState(null, "", initialUrl);
    let resolveFirst!: (report: AnalyticsReport) => void;
    api.fetchAnalytics.mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve; }))
      .mockImplementation(async (query: AnalyticsQuery) => reportFor(query));
    render(<AdsAnalyticsPage />);

    await screen.findByLabelText("正在读取广告分析");
    expect(new URLSearchParams(window.location.search).get("smooth")).toBe("7");
    expect(screen.queryByText(/已改为原始日值/)).toBeNull();
    await act(async () => {
      resolveFirst({ ...reportFor({ accountKey: "ml-one", dateFrom: "2026-10-01", dateTo: "2026-10-03", scopeKey: "store", view: "groups", version: 4 }), daily: daily.slice(1), coverage: { expected_days: 3, available_days: 2 } });
    });

    await waitFor(() => expect((screen.getByLabelText("平滑") as HTMLSelectElement).value).toBe("1"));
    expect(screen.getByText(/所选 7 天平滑窗口.*已改为原始日值/)).toBeTruthy();
    expect((screen.getByLabelText("平滑").querySelector('option[value="7"]') as HTMLOptionElement).disabled).toBe(true);
    const params = new URLSearchParams(window.location.search);
    expect(params.get("smooth")).toBe("1");
    expect(params.get("date_from")).toBe("2026-10-01");
    expect(params.get("date_to")).toBe("2026-10-03");
    expect(params.get("version")).toBe("4");

    const queryCount = api.fetchAnalytics.mock.calls.length;
    fireEvent.click(screen.getByLabelText("对比上一周期"));
    await waitFor(() => expect(JSON.parse(localStorage.getItem("ads-analytics-view") || "{}").compare).toBe(true));
    expect(api.fetchAnalytics).toHaveBeenCalledTimes(queryCount);
    const afterCompare = new URLSearchParams(window.location.search);
    expect(afterCompare.get("date_from")).toBe("2026-10-01");
    expect(afterCompare.get("date_to")).toBe("2026-10-03");
    expect(afterCompare.get("version")).toBe("4");
    fireEvent.click(screen.getByRole("button", { name: "当前分析 CSV" }));
    await waitFor(() => expect(api.exportAnalytics).toHaveBeenCalledWith(expect.objectContaining({
      dateFrom: "2026-10-01", dateTo: "2026-10-03", version: 4,
    })));
  });

  it("clears parent object search when drilling into another analysis scope", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.change(screen.getByRole("searchbox", { name: "搜索" }), { target: { value: "c1" } });
    fireEvent.click(screen.getByRole("button", { name: "Campaign One" }));
    await screen.findByRole("button", { name: "Group A" });
    expect(screen.getByRole("searchbox", { name: "搜索" })).toHaveValue("");
    expect(api.fetchAnalytics).toHaveBeenLastCalledWith(expect.objectContaining({ scopeKey: "campaign:c1", version: 4 }), expect.any(AbortSignal));
  });

  it("supports store, campaign, group, and item navigation while retaining the same selected version", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.click(screen.getByRole("button", { name: "Campaign One" }));
    await screen.findByRole("button", { name: "Group A" });
    expect(api.fetchAnalytics).toHaveBeenLastCalledWith(expect.objectContaining({ scopeKey: "campaign:c1", version: 4 }), expect.any(AbortSignal));
    fireEvent.click(screen.getByRole("button", { name: "Group A" }));
    await screen.findByRole("button", { name: "Item One" });
    fireEvent.click(screen.getByRole("button", { name: "Item One" }));
    await screen.findByText("每日数据");
    expect(api.fetchAnalytics).toHaveBeenLastCalledWith(expect.objectContaining({ scopeKey: "item:i1", version: 4 }), expect.any(AbortSignal));
    expect(document.querySelector(".ads-scope-image")).toBeTruthy();
    expect(screen.getByRole("button", { name: "放大商品图片" })).toBeTruthy();
  });

  it("restores a deep-linked campaign view, date range, metrics, and smoothing selection", async () => {
    const url = new URL(window.location.href);
    url.searchParams.set("scope_key", "campaign:c1");
    url.searchParams.set("view", "items");
    url.searchParams.set("smooth", "3");
    url.searchParams.set("metrics", "spend,roas");
    window.history.replaceState(null, "", url);
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "Campaign One" });
    expect(api.fetchAnalytics).toHaveBeenCalledWith(expect.objectContaining({ scopeKey: "campaign:c1", view: "items", version: 4, dateFrom: "2026-10-01", dateTo: "2026-10-03" }), expect.any(AbortSignal));
    fireEvent.click(screen.getByRole("button", { name: "趋势分析" }));
    expect((screen.getByLabelText("平滑") as HTMLSelectElement).value).toBe("3");
  });

  it("returns focus to the selected campaign tab after its asynchronous report reload", async () => {
    const url = new URL(window.location.href);
    url.searchParams.set("scope_key", "campaign:c1");
    window.history.replaceState(null, "", url);
    let resolveItems: (() => void) | undefined;
    api.fetchAnalytics.mockImplementation((query: AnalyticsQuery) => {
      if (query.scopeKey === "campaign:c1" && query.view === "items") {
        return new Promise<AnalyticsReport>((resolve) => { resolveItems = () => resolve(reportFor(query)); });
      }
      return Promise.resolve(reportFor(query));
    });
    render(<AdsAnalyticsPage/>);
    const groupsTab = await screen.findByRole("tab", { name: "官方商品组" });
    groupsTab.focus();
    fireEvent.keyDown(groupsTab, { key: "ArrowRight" });
    await waitFor(() => expect(resolveItems).toBeDefined());
    expect(screen.queryByRole("tablist", { name: "广告活动对象视图" })).toBeNull();
    await act(async () => { resolveItems?.(); });
    const itemsTab = await screen.findByRole("tab", { name: "全部商品" });
    await waitFor(() => expect(itemsTab).toHaveFocus());
    expect(itemsTab).toHaveAttribute("aria-selected", "true");
  });

  it("searches and paginates the currently loaded rows without changing the remote query", async () => {
    const many = reportFor({ accountKey: "ml-one", dateFrom: "2026-10-01", dateTo: "2026-10-03", scopeKey: "store", view: "groups", version: 4 });
    many.rows = Array.from({ length: 22 }, (_, index) => ({ key: `campaign:c${index + 1}`, level: "campaign", id: `c${index + 1}`, name: `Campaign ${String(index + 1).padStart(2, "0")}`, status: "active", metrics: { spend: index + 1 } }));
    api.fetchAnalytics.mockResolvedValue(many);
    render(<AdsAnalyticsPage />);
    expect(await screen.findByRole("button", { name: "Campaign 22" })).toBeTruthy();
    expect(screen.getByText(/22 个对象 · 第 1\/2 页/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(screen.getByText(/22 个对象 · 第 2\/2 页/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Campaign 02" })).toBeTruthy();
    fireEvent.change(screen.getByRole("searchbox", { name: "搜索" }), { target: { value: "Campaign 22" } });
    expect(screen.getByText(/1 个对象 · 第 1\/1 页/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Campaign 22" })).toBeTruthy();
    expect(api.fetchAnalytics).toHaveBeenCalledTimes(1);
  });

  it("keeps refresh a local queue action and does not replace the displayed version", async () => {
    const page = render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.click(screen.getByRole("button", { name: /刷新数据/ }));
    await waitFor(() => expect(api.enqueueAnalyticsRefresh).toHaveBeenCalledTimes(1));
    const firstKey = api.enqueueAnalyticsRefresh.mock.calls[0]?.[1];
    expect(firstKey).toMatch(/^ads-refresh-[A-Za-z0-9-]+$/);
    expect(localStorage.getItem("ads-analytics-refresh:v1:anonymous:ml-one:2026-10-01:2026-10-03")).toBe(firstKey);
    page.unmount();
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.click(screen.getByRole("button", { name: /刷新数据/ }));
    await waitFor(() => expect(api.enqueueAnalyticsRefresh).toHaveBeenCalledTimes(2));
    expect(api.enqueueAnalyticsRefresh.mock.calls[1]?.[1]).toBe(firstKey);
    expect(new URLSearchParams(window.location.search).get("version")).toBe("4");
    expect(document.querySelector(".ads-version-chip")?.textContent).toContain("4");
  });

  it("exports the pinned current-analysis view and offers a separate original snapshot export", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.click(screen.getByRole("button", { name: "更多导出" }));
    fireEvent.click(within(screen.getByRole("dialog", { name: "导出报表" })).getByRole("button", { name: "当前分析 CSV" }));
    await waitFor(() => expect(api.exportAnalytics).toHaveBeenCalledWith(expect.objectContaining({ version: 4, kind: "table", format: "csv", scopeKey: "store" })));
    expect(screen.getByRole("button", { name: "原始完整 JSON" })).toBeTruthy();
  });

  it("exports changed date bounds from the fixed displayed version, independent of smoothing", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.click(screen.getByRole("button", { name: "统计日期范围" }));
    fireEvent.change(screen.getByLabelText("结束日期"), { target: { value: "2026-10-02" } });
    fireEvent.click(screen.getByRole("button", { name: "应用日期" }));
    await waitFor(() => expect(api.fetchAnalytics).toHaveBeenLastCalledWith(
      expect.objectContaining({ dateFrom: "2026-10-01", dateTo: "2026-10-02", version: 4 }), expect.any(AbortSignal),
    ));
    fireEvent.change(screen.getByLabelText("平滑"), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "当前分析 CSV" }));
    await waitFor(() => expect(api.exportAnalytics).toHaveBeenCalledWith(expect.objectContaining({
      accountKey: "ml-one", dateFrom: "2026-10-01", dateTo: "2026-10-02", version: 4,
      kind: "table", format: "csv", scopeKey: "store",
    })));
  });

  it("clears the old account report before loading another authorized account", async () => {
    render(<AdsAnalyticsPage />);
    expect(await screen.findByRole("heading", { name: "店铺广告表现" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("店铺"), { target: { value: "ml-two" } });
    await waitFor(() => expect(api.fetchAnalytics).toHaveBeenLastCalledWith(expect.objectContaining({ accountKey: "ml-two", scopeKey: "store", version: null }), expect.any(AbortSignal)));
    expect(await screen.findByRole("heading", { name: "店铺广告表现" })).toBeInTheDocument();
    expect(screen.getByLabelText("店铺")).toHaveDisplayValue("Tienda Dos");
  });

  it("shows sync facts and closes the revision panel without changing the selected version", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    const trigger = screen.getByRole("button", { name: "数据与同步" });
    trigger.focus();
    fireEvent.click(trigger);
    const dialog = screen.getByRole("dialog", { name: "数据与同步" });
    expect(dialog).toBeTruthy();
    expect(dialog).toHaveAttribute("open");
    expect(screen.getByText(/每 12 小时复核最近 7 个完整站点日/)).toBeTruthy();
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "数据与同步" })).toBeNull());
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(new URLSearchParams(window.location.search).get("version")).toBe("4");
  });
  it("keeps polling unchanged queued state until completion without switching the selected version", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    let reads = 0;
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => ({
      ...reportFor(query), latest_version: reads >= 2 ? 6 : 4,
      sync: { run_id: "refresh-1", status: ++reads >= 3 ? "SUCCEEDED" : "QUEUED" },
    }));
    vi.useFakeTimers();
    try {
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: /刷新数据/ })); });
      for (let n = 0; n < 3; n++) await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(reads).toBe(3);
      expect(screen.getByText("新数据可用 · 版本 4 → 6")).toBeTruthy();
      expect(new URLSearchParams(window.location.search).get("version")).toBe("4");
      await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
      expect(reads).toBe(3);
    } finally { vi.useRealTimers(); }
  });

  it("keeps the campaign when changing the quick date range", async () => {
    render(<AdsAnalyticsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Campaign One" }));
    await screen.findByRole("button", { name: "Group A" });
    fireEvent.click(screen.getByRole("button", { name: "统计日期范围" }));
    fireEvent.click(screen.getByRole("button", { name: "近 7 天" }));
    await waitFor(() => expect(api.fetchAnalytics).toHaveBeenLastCalledWith(expect.objectContaining({ scopeKey: "campaign:c1" }), expect.any(AbortSignal)));
  });

  it("does not apply the parent search to children", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "Campaign" } });
    fireEvent.click(screen.getByRole("button", { name: "Campaign One" }));
    expect(await screen.findByRole("button", { name: "Group A" })).toBeTruthy();
    expect(screen.getByRole("searchbox")).toHaveValue("");
  });

  it("does not offer inactive search and sort controls on daily rows", async () => {
    setupUrl();
    window.history.replaceState(null, "", window.location.href.replace("scope_key=store", "scope_key=item:i1"));
    render(<AdsAnalyticsPage />);
    await screen.findByText("每日数据");
    expect(screen.queryByRole("searchbox")).toBeNull();
    const table = document.querySelector(".ads-object-table") as HTMLElement;
    expect(within(table).queryByRole("button")).toBeNull();
  });

  it("continues polling when the remote status does not change", async () => {
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => ({ ...reportFor(query), sync: { status: "RUNNING" } }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    vi.useFakeTimers();
    // Install a new polling lifecycle after fake timers become active.
    fireEvent.click(screen.getByRole("button", { name: "统计日期范围" }));
    fireEvent.click(screen.getByRole("button", { name: "近 7 天" }));
    await act(async () => {});
    const initialCalls = api.fetchAnalytics.mock.calls.length;
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(api.fetchAnalytics.mock.calls.length).toBeGreaterThanOrEqual(initialCalls + 2);
    } finally { vi.useRealTimers(); }
  });

  it.each([false, true])("clears a recovered polling error without hiding a newer export error (%s)", async (exportFails) => {
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => ({ ...reportFor(query), sync: { status: "RUNNING" } }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    vi.useFakeTimers();
    try {
      fireEvent.click(screen.getByRole("button", { name: "统计日期范围" }));
    fireEvent.click(screen.getByRole("button", { name: "近 7 天" }));
      await act(async () => {});
      api.fetchAnalytics.mockRejectedValueOnce(new Error("临时轮询失败"));
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(screen.getByRole("alert")).toHaveTextContent("临时轮询失败");
      if (exportFails) {
        api.exportAnalytics.mockRejectedValueOnce(new Error("本次文件导出失败"));
        fireEvent.click(screen.getByRole("button", { name: "更多导出" }));
        fireEvent.click(within(screen.getByRole("dialog", { name: "导出报表" })).getByRole("button", { name: "当前分析 CSV" }));
        await act(async () => {});
      }
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      if (exportFails) expect(screen.getByRole("alert")).toHaveTextContent("本次文件导出失败");
      else expect(screen.queryByRole("alert")).toBeNull();
    } finally { vi.useRealTimers(); }
  });

  it.each(["更多导出", "统计日期范围", "ROAS指标说明"])("returns focus to %s even when a pointer click did not focus it", async (name) => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    const trigger = screen.getByRole("button", { name });
    // fireEvent deliberately does not focus buttons, matching Safari pointer clicks.
    fireEvent.click(trigger);
    const dialog = screen.getByRole("dialog");
    fireEvent(dialog, new Event("cancel", { bubbles: false, cancelable: true }));
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it("does not attach an old refresh response to another account", async () => {
    let finish!: (value: unknown) => void;
    api.enqueueAnalyticsRefresh.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.click(screen.getByRole("button", { name: /刷新数据/ }));
    fireEvent.change(screen.getByLabelText("店铺"), { target: { value: "ml-two" } });
    await screen.findByRole("heading", { name: "店铺广告表现" });
    expect(screen.getByLabelText("店铺")).toHaveDisplayValue("Tienda Dos");
    await act(async () => { finish({ run_id: "old-account-task", status: "QUEUED" }); });
    fireEvent.click(screen.getByRole("button", { name: "数据与同步" }));
    expect(screen.queryByText("old-account-task")).toBeNull();
  });

  it("labels partial totals and never invents a currency", async () => {
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => ({ ...reportFor(query), currency_id: null, daily: [daily[0], { date: "2026-10-02", metrics: null }, daily[2]], coverage: { available_days: 2, expected_days: 3 }, status: "partial" }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    const kpis = screen.getByRole("region", { name: "广告区间指标" });
    expect(within(kpis).getAllByText("仅已采集 2/3 日")).toHaveLength(6);
    expect(kpis.textContent).toContain("币种未知");
    expect(kpis.textContent).not.toContain("CLP");
  });

  it("invalidates inspected values when smoothing changes", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.click(screen.getByRole("button", { name: "趋势分析" }));
    fireEvent.focus(screen.getByRole("group", { name: "花费趋势图，左右方向键逐日查看" }));
    expect(document.querySelector(".ads-chart-inspector")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("平滑"), { target: { value: "3" } });
    expect(document.querySelector(".ads-chart-inspector")).toBeNull();
  });

  it("keeps all core columns and restores traffic units", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    const table = document.querySelector(".ads-object-table") as HTMLElement;
    expect(within(table).getByRole("columnheader", { name: "点击率" })).toBeTruthy();
    expect(within(table).getByRole("columnheader", { name: "销售转化率" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("列预设"), { target: { value: "traffic" } });
    expect(within(table).getByRole("columnheader", { name: "广告销量" })).toBeTruthy();
  });

  it("opens actual metric help and attribution dialogs", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.click(screen.getByRole("button", { name: "ROAS指标说明" }));
    expect(screen.getByRole("dialog", { name: "ROAS" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "关闭说明" }));
    fireEvent.click(screen.getByRole("button", { name: "归因与数据说明" }));
    expect(within(screen.getByRole("dialog")).getByRole("link", { name: "Mercado Ads Product Ads" })).toHaveAttribute("href", "https://knowledgehub.academy.mercadoads.com/product-ads");
  });

  it("switches workspaces without losing object filters or issuing another query", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "Campaign" } });
    const count = api.fetchAnalytics.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "趋势分析" }));
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.getByLabelText("平滑")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "对象分析" }));
    expect(screen.getByRole("searchbox")).toHaveValue("Campaign");
    expect(api.fetchAnalytics).toHaveBeenCalledTimes(count);
  });

  it("moves a shared chart cursor by keyboard and click with one Tab stop per chart", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.click(screen.getByRole("button", { name: "趋势分析" }));
    const chart = screen.getByRole("group", { name: "花费趋势图，左右方向键逐日查看" });
    fireEvent.focus(chart);
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    expect(document.querySelectorAll('.ads-chart-cursor[aria-label="选中日期 2026-10-02"]')).toHaveLength(2);
    expect(document.querySelector(".ads-chart-inspector")).toHaveTextContent("10/2");
    expect(document.querySelectorAll('.ads-chart-card svg[tabindex="0"]')).toHaveLength(2);
    expect(document.querySelectorAll('.ads-chart-card circle[tabindex="0"]')).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "10/3 花费 30 CLP" }));
    expect(document.querySelectorAll('.ads-chart-cursor[aria-label="选中日期 2026-10-03"]')).toHaveLength(2);
  });

  it("falls back to original values when a linked smoothing window has insufficient history", async () => {
    window.history.replaceState(null, "", window.location.href + "&smooth=7&workspace=trends");
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    expect(screen.getByLabelText("平滑")).toHaveValue("1");
    expect(new URLSearchParams(window.location.search).get("smooth")).toBe("1");
  });

  it("keeps all seven export paths and the current object ID", async () => {
    window.history.replaceState(null, "", window.location.href.replace("scope_key=store", "scope_key=campaign:c1"));
    api.streamLegacySnapshot.mockImplementation(async (_query, receive) => receive({ type: "complete", snapshot: { synthetic: true } }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "Campaign One" });
    expect(screen.getByRole("button", { name: "复制当前对象 ID c1" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "当前分析 CSV" }));
    fireEvent.click(screen.getByRole("button", { name: "更多导出" }));
    fireEvent.click(screen.getByRole("button", { name: "当前分析 JSON" }));
    expect(api.exportAnalytics.mock.calls.map(([query]) => query.format)).toEqual(["csv", "json"]);
    for (const name of ["广告活动 CSV", "广告组 CSV", "商品 CSV", "每日数据 CSV"]) fireEvent.click(screen.getByRole("button", { name }));
    expect(api.exportLegacyCsv.mock.calls.map(([query]) => query.kind)).toEqual(["campaigns", "groups", "items", "daily"]);
    expect(api.exportLegacyCsv).toHaveBeenLastCalledWith(expect.objectContaining({ campaignId: "c1" }));
    expect(screen.getByText(/包含已有成本预估/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "原始完整 JSON" }));
    await waitFor(() => expect(api.downloadSnapshot).toHaveBeenCalledWith({ synthetic: true }, "2026-10-01", "2026-10-03"));
  });

  it("makes failed sync visible even when the saved dataset is ready", async () => {
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => ({ ...reportFor(query), sync: { status: "FAILED", error: "合成读取失败" } }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    expect(screen.getByRole("alert")).toHaveTextContent("最近读取失败");
    fireEvent.click(screen.getByRole("button", { name: "查看并重试" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("读取失败");
    expect(screen.getByRole("dialog")).toHaveTextContent("花费");
  });

  it("shows the safe request identifier when a read fails", async () => {
    api.fetchAnalytics.mockRejectedValue(new ApiError({ code: "internal_error", message: "暂时无法读取", requestId: "synthetic-request-1" }));
    render(<AdsAnalyticsPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("请求编号：synthetic-request-1");
  });

  it("cancels a streaming export without downloading an incomplete result", async () => {
    api.streamLegacySnapshot.mockImplementation((_query, receive, signal: AbortSignal) => new Promise((_resolve, reject) => {
      receive({ type: "progress", message: "合成导出进行中", requests: 2 });
      signal.addEventListener("abort", () => reject(new DOMException("Cancelled", "AbortError")), { once: true });
    }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.click(screen.getByRole("button", { name: "更多导出" }));
    fireEvent.click(screen.getByRole("button", { name: "原始完整 JSON" }));
    fireEvent.click(screen.getByRole("button", { name: "关闭导出" }));
    expect(screen.getByText(/已发起 2 个请求/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "取消完整导出" }));
    await screen.findByText("完整 JSON 导出已取消。");
    expect(api.downloadSnapshot).not.toHaveBeenCalled();
  });

  it("applies a complete custom date range only after confirmation and keeps scope", async () => {
    setupUrl("&workspace=objects");
    render(<AdsAnalyticsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Campaign One" }));
    await screen.findByRole("button", { name: "Group A" });
    const calls = api.fetchAnalytics.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "统计日期范围" }));
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-09-20" } });
    fireEvent.change(screen.getByLabelText("结束日期"), { target: { value: "2026-09-30" } });
    expect(api.fetchAnalytics).toHaveBeenCalledTimes(calls);
    fireEvent.click(screen.getByRole("button", { name: "应用日期" }));
    await waitFor(() => expect(api.fetchAnalytics).toHaveBeenLastCalledWith(expect.objectContaining({ dateFrom: "2026-09-20", dateTo: "2026-09-30", scopeKey: "campaign:c1" }), expect.any(AbortSignal)));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("restores shared table state ahead of a different local preference and exports that same state", async () => {
    setupUrl("&table_state=1&q=Campaign&sort=revenue&order=asc&page_size=50&page=1&compare=1&columns=traffic");
    localStorage.setItem("ads-analytics-view", JSON.stringify({ search: "wrong", sort: "spend", columnPreset: "core", compare: false }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    expect(screen.getByRole("searchbox")).toHaveValue("Campaign");
    expect(screen.getByLabelText("列预设")).toHaveValue("traffic");
    expect(screen.getByLabelText("每页")).toHaveValue("50");
    expect(screen.getByLabelText("对比上一周期")).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "当前分析 CSV" }));
    expect(api.exportAnalytics).toHaveBeenCalledWith(expect.objectContaining({ search: "Campaign", sort: "revenue", ascending: true }));
  });

  it("exposes a clear recovery action for an empty search", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "no-match" } });
    fireEvent.click(screen.getByRole("button", { name: "清除搜索" }));
    expect(screen.getByRole("searchbox")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Campaign One" })).toBeTruthy();
  });

  it("returns to the parent's search through breadcrumbs", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "Campaign" } });
    fireEvent.click(screen.getByRole("button", { name: "Campaign One" }));
    await screen.findByRole("button", { name: "Group A" });
    fireEvent.click(screen.getByRole("tab", { name: "全部商品" }));
    await screen.findByRole("button", { name: "Item One" });
    fireEvent.click(screen.getByRole("button", { name: "店铺广告表现" }));
    await screen.findByRole("button", { name: "Campaign One" });
    expect(screen.getByRole("searchbox")).toHaveValue("Campaign");
  });

  it("recovers a failed initial read without starting a new synchronization", async () => {
    api.fetchAnalytics.mockRejectedValueOnce(new Error("合成读取失败"));
    render(<AdsAnalyticsPage />);
    await screen.findByText("合成读取失败");
    fireEvent.click(screen.getByRole("button", { name: "重新读取页面数据" }));
    expect(await screen.findByRole("button", { name: "Campaign One" })).toBeTruthy();
    expect(api.enqueueAnalyticsRefresh).not.toHaveBeenCalled();
  });

  it("applies explicit object filters to the URL and export, clears child filters and restores the parent", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.click(screen.getByRole("button", { name: "筛选广告对象" }));
    const filters = screen.getByRole("dialog", { name: "筛选广告对象" });
    fireEvent.change(within(filters).getByLabelText("投放状态"), { target: { value: "active" } });
    fireEvent.change(within(filters).getByLabelText("表现"), { target: { value: "roas_below" } });
    fireEvent.change(within(filters).getByLabelText("ROAS低于"), { target: { value: "" } });
    fireEvent.click(within(filters).getByRole("button", { name: "应用筛选" }));
    expect(within(filters).getByRole("alert")).toHaveTextContent("ROAS阈值须大于0");
    expect(new URLSearchParams(location.search).get("performance_filter")).toBe("all");
    fireEvent.change(within(filters).getByLabelText("ROAS低于"), { target: { value: "5" } });
    fireEvent.click(within(filters).getByRole("button", { name: "应用筛选" }));
    expect(screen.getByText("投放中 · ROAS < 5")).toBeTruthy();
    expect(new URLSearchParams(location.search).get("roas_below")).toBe("5");
    fireEvent.click(screen.getByRole("button", { name: "当前分析 CSV" }));
    await waitFor(() => expect(api.exportAnalytics).toHaveBeenCalledWith(expect.objectContaining({ statusFilter: "active", performanceFilter: "roas_below", roasBelow: 5 })));
    fireEvent.click(screen.getByRole("button", { name: "Campaign One" }));
    await screen.findByRole("button", { name: "Group A" });
    expect(screen.queryByRole("button", { name: "清除筛选" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "店铺广告表现" }));
    await screen.findByRole("button", { name: "Campaign One" });
    expect(screen.getByText("投放中 · ROAS < 5")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "清除筛选" }));
    expect(new URLSearchParams(location.search).get("performance_filter")).toBe("all");
  });

  it("restores shared object filters and can recover an empty result", async () => {
    setupUrl("&table_state=1&status_filter=paused&performance_filter=spend_no_revenue&roas_below=2");
    render(<AdsAnalyticsPage />);
    await screen.findByText("已暂停 · 有花费，广告销售额为零");
    expect(screen.queryByRole("button", { name: "Campaign One" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "清除筛选" }));
    expect(screen.getByRole("button", { name: "Campaign One" })).toBeTruthy();
  });

  it("shows computed CPC in traffic columns and keeps it on a separate trend axis", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    fireEvent.change(screen.getByLabelText("列预设"), { target: { value: "traffic" } });
    expect(screen.getByRole("button", { name: "每次点击花费" })).toBeTruthy();
    expect(screen.getByText("1 CLP/点击")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "每次点击花费" }));
    expect(new URLSearchParams(location.search).get("sort")).toBe("cpc");
    fireEvent.click(screen.getByRole("button", { name: "趋势分析" }));
    fireEvent.click(screen.getByRole("button", { name: /自定义指标/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: "每次点击花费" }));
    expect(screen.getByRole("region", { name: "每次点击花费趋势图" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "金额趋势图" })).toBeTruthy();
  });

  it("compares up to three same-level objects and exports their explicit selection", async () => {
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => ({ ...reportFor(query), rows: [
      ...[1, 2, 3, 4].map((i) => ({ key: `campaign:${i}`, id: String(i), level: "campaign", name: `Campaign ${i}`, metrics: { spend: i * 10, clicks: i } })),
      { key: "group:g", id: "g", level: "group", name: "Other level", metrics: {} },
    ] }));
    render(<AdsAnalyticsPage />);
    await screen.findByRole("checkbox", { name: "比较 Campaign 1" });
    fireEvent.click(screen.getByRole("checkbox", { name: "比较 Campaign 2" }));
    expect(screen.getByRole("checkbox", { name: "比较 Other level" })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "比较 Campaign 1" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "比较 Campaign 3" }));
    expect(screen.getByRole("checkbox", { name: "比较 Campaign 4" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "比较所选对象" }));
    const dialog = screen.getByRole("dialog", { name: "对象比较" });
    expect(within(dialog).getAllByRole("columnheader").map((node) => node.textContent)).toEqual(["指标", "Campaign 22", "Campaign 11", "Campaign 33"]);
    expect(new URLSearchParams(location.search).getAll("compare_key")).toEqual(["campaign:2", "campaign:1", "campaign:3"]);
    expect(new URLSearchParams(location.search).get("compare_view")).toBe("1");
    fireEvent.click(within(dialog).getByRole("button", { name: "比较 CSV" }));
    await waitFor(() => expect(api.exportAnalytics).toHaveBeenCalledWith(expect.objectContaining({ entityKeys: ["campaign:2", "campaign:1", "campaign:3"], kind: "table", format: "csv", version: 4 })));
    fireEvent.click(within(dialog).getByRole("button", { name: "关闭比较" }));
    expect(new URLSearchParams(location.search).has("compare_view")).toBe(false);
    fireEvent.change(screen.getByLabelText("店铺"), { target: { value: "ml-two" } });
    await screen.findByRole("checkbox", { name: "比较 Campaign 1" });
    expect(new URLSearchParams(location.search).getAll("compare_key")).toEqual([]);
  });

  it.each([true, false])("restores a shared comparison and rejects unavailable objects (%s)", async (available) => {
    setupUrl(`&compare_view=1&compare_key=campaign%3Ac1&compare_key=${available ? "campaign%3Ac2" : "foreign%3Ax"}`);
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => {
      const report = reportFor(query);
      return { ...report, rows: [...report.rows!, { key: "campaign:c2", id: "c2", level: "campaign", name: "Campaign Two", metrics: { clicks: 10, spend: 20 } }] };
    });
    render(<AdsAnalyticsPage />);
    const dialog = await screen.findByRole("dialog", { name: "对象比较" });
    if (available) {
      expect(within(dialog).getByRole("table")).toBeTruthy();
      expect(within(dialog).getByRole("button", { name: "比较 CSV" })).toBeEnabled();
    } else {
      expect(within(dialog).getByRole("alert")).toHaveTextContent("所选对象已不可用");
      expect(within(dialog).getByRole("button", { name: "比较 CSV" })).toBeDisabled();
    }
    fireEvent.click(within(dialog).getByRole("button", { name: "关闭比较" }));
    expect(screen.getByRole("button", { name: "Campaign One" })).toBeTruthy();
  });

  it("restores parent scroll only after its rows return, and does not reuse it for another date range", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    vi.mocked(window.scrollTo).mockClear();
    vi.spyOn(window, "scrollY", "get").mockReturnValue(860);
    fireEvent.click(screen.getByRole("button", { name: "Campaign One" }));
    await screen.findByRole("button", { name: "Group A" });
    let finish!: () => void;
    const original = api.fetchAnalytics.getMockImplementation()!;
    api.fetchAnalytics.mockImplementationOnce((query: AnalyticsQuery) => new Promise<AnalyticsReport>((resolve) => { finish = () => resolve(reportFor(query)); }));
    vi.mocked(window.scrollTo).mockClear();
    fireEvent.click(screen.getByRole("button", { name: "店铺广告表现" }));
    expect(window.scrollTo).not.toHaveBeenCalledWith({ top: 860, behavior: "instant" });
    await act(async () => finish());
    await screen.findByRole("button", { name: "Campaign One" });
    await waitFor(() => expect(window.scrollTo).toHaveBeenLastCalledWith({ top: 860, behavior: "instant" }));
    api.fetchAnalytics.mockImplementation(original);
    fireEvent.click(screen.getByRole("button", { name: "Campaign One" }));
    await screen.findByRole("button", { name: "Group A" });
    fireEvent.click(screen.getByRole("button", { name: "统计日期范围" }));
    fireEvent.click(screen.getByRole("button", { name: "近 7 天" }));
    await screen.findByRole("button", { name: "Group A" });
    vi.mocked(window.scrollTo).mockClear();
    fireEvent.click(screen.getByRole("button", { name: "店铺广告表现" }));
    await screen.findByRole("button", { name: "Campaign One" });
    await waitFor(() => expect(window.scrollTo).toHaveBeenLastCalledWith({ top: 0, behavior: "instant" }));
  });

  it("restores a history entry even when its query scope has not changed", async () => {
    const originalRestoration = window.history.scrollRestoration;
    const page = render(<AdsAnalyticsPage />);
    await screen.findByRole("button", { name: "Campaign One" });
    expect(window.history.scrollRestoration).toBe("manual");
    vi.spyOn(window, "scrollY", "get").mockReturnValue(620);
    fireEvent.scroll(window);
    await waitFor(() => expect(window.history.state.adsScrollY).toBe(620));
    window.history.replaceState({ adsScrollY: 450 }, "", window.location.href);
    fireEvent.popState(window);
    await screen.findByRole("button", { name: "Campaign One" });
    await waitFor(() => expect(window.scrollTo).toHaveBeenLastCalledWith({ top: 450, behavior: "instant" }));
    page.unmount();
    expect(window.history.scrollRestoration).toBe(originalRestoration);
  });

});
