import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
    vi.clearAllMocks();
    vi.spyOn(window, "scrollTo").mockImplementation(() => undefined);
    localStorage.clear();
    setupUrl();
    api.fetchAdsAccounts.mockResolvedValue([{ channel_account_key: "ml-one", display_name: "Tienda Uno" }, { channel_account_key: "ml-two", display_name: "Tienda Dos" }]);
    api.fetchAnalytics.mockImplementation(async (query: AnalyticsQuery) => reportFor(query));
    api.enqueueAnalyticsRefresh.mockResolvedValue({ run_id: "refresh-1", status: "QUEUED" });
    api.exportAnalytics.mockResolvedValue(undefined);
    api.exportLegacyCsv.mockResolvedValue(undefined);
  });
  afterEach(() => cleanup());

  it("keeps the requested dataset version fixed until the user explicitly applies the new version", async () => {
    render(<AdsAnalyticsPage />);
    expect(await screen.findByRole("heading", { name: "店铺广告表现" })).toBeTruthy();
    expect(document.querySelector(".ads-scope-image")).toBeNull();
    expect(api.fetchAnalytics).toHaveBeenCalledWith(expect.objectContaining({ accountKey: "ml-one", scopeKey: "store", version: 4 }), expect.any(AbortSignal));
    expect(screen.getByText(/当前分析固定在版本 4/)).toBeTruthy();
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
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-10-02" } });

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
    fireEvent.click(screen.getByText("导出与同步"));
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
    fireEvent.click(screen.getByText("导出与同步"));
    fireEvent.click(screen.getByRole("button", { name: "当前分析 CSV" }));
    await waitFor(() => expect(api.exportAnalytics).toHaveBeenCalledWith(expect.objectContaining({ version: 4, kind: "table", format: "csv", scopeKey: "store" })));
    expect(screen.getByRole("button", { name: "原始完整 JSON" })).toBeTruthy();
  });

  it("exports changed date bounds from the fixed displayed version, independent of smoothing", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    fireEvent.change(screen.getByLabelText("结束日期"), { target: { value: "2026-10-02" } });
    await waitFor(() => expect(api.fetchAnalytics).toHaveBeenLastCalledWith(
      expect.objectContaining({ dateFrom: "2026-10-01", dateTo: "2026-10-02", version: 4 }), expect.any(AbortSignal),
    ));
    fireEvent.change(screen.getByLabelText("平滑"), { target: { value: "3" } });
    fireEvent.click(screen.getByText("导出与同步"));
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
    expect(document.querySelector(".ads-scope-copy")?.textContent).toContain("Tienda Dos");
  });

  it("shows sync facts and closes the revision panel without changing the selected version", async () => {
    render(<AdsAnalyticsPage />);
    await screen.findByRole("heading", { name: "店铺广告表现" });
    const trigger = screen.getByRole("button", { name: "数据与同步" });
    trigger.focus();
    fireEvent.click(trigger);
    const dialog = screen.getByRole("dialog", { name: "数据与同步" });
    expect(dialog).toBeTruthy();
    await waitFor(() => expect(dialog).toHaveFocus());
    expect(screen.getByText(/每 12 小时复核最近 7 个完整站点日/)).toBeTruthy();
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "数据与同步" })).toBeNull());
    expect(trigger).toHaveFocus();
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
      expect(screen.getByText("已有新数据版本 6 可查看")).toBeTruthy();
      expect(new URLSearchParams(window.location.search).get("version")).toBe("4");
      await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
      expect(reads).toBe(3);
    } finally { vi.useRealTimers(); }
  });

});
