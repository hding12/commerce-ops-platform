import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTabListKeyboard } from "../../shared/hooks/useTabListKeyboard";
import {
  downloadSnapshot, enqueueAnalyticsRefresh, exportAnalytics, exportLegacyCsv, fetchAdsAccounts,
  fetchAnalytics, streamLegacySnapshot,
} from "./adsAnalyticsApi";
import type { SnapshotEvent } from "./adsAnalyticsApi";
import {
  addDays, aggregateDaily, columnPresets, datesBetween, filteredSortedRows, formatMetric,
  maxCompleteRun, metricDefinitions, metricOrder, metricPresets, periodDays,
  supportedMetric, validDate, defaultObjectFilters, normalizeObjectFilters, metricValue, adsStatusText,
} from "./adsAnalyticsModel";
import type { AdsAccount, AnalyticsEntity, AnalyticsReport, DailyPoint, MetricKey, ObjectFilters } from "./adsAnalyticsModel";
import { Modal } from "../../shared/ui/Modal";
import { ApiError } from "../../shared/api/client";
import { AdsDateRange } from "./AdsDateRange";
import { MetricChart } from "./AdsMetricChart";
import { AdsObjectFilters } from "./AdsObjectFilters";
import { AdsObjectComparison } from "./AdsObjectComparison";
import { AdsCostReference } from "./AdsCostReference";
import { AdsCampaignReference } from "./AdsCampaignReference";
import "./adsAnalytics.css";

type SavedView = ObjectFilters & {
  search: string; sort: MetricKey; ascending: boolean; pageSize: number; page: number; compare: boolean; columnPreset: string;
};
const EMPTY_DAILY: DailyPoint[] = [];
const REFRESH_KEY_PREFIX = "ads-analytics-refresh:v1:";
const TERMINAL_REFRESH_STATES = new Set(["SUCCEEDED", "PARTIAL", "FAILED"]);

function refreshStorageKey(accountKey: string, dateFrom: string, dateTo: string): string {
  const actor = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() || "anonymous";
  return `${REFRESH_KEY_PREFIX}${actor}:${accountKey}:${dateFrom}:${dateTo}`;
}

function pendingRefreshKey(accountKey: string, dateFrom: string, dateTo: string): string {
  const storageKey = refreshStorageKey(accountKey, dateFrom, dateTo);
  const stored = localStorage.getItem(storageKey);
  if (stored && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(stored)) return stored;
  const uuid = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  const key = `ads-refresh-${uuid}`;
  localStorage.setItem(storageKey, key);
  return key;
}

function clearPendingRefreshKey(accountKey: string, dateFrom: string, dateTo: string): void {
  localStorage.removeItem(refreshStorageKey(accountKey, dateFrom, dateTo));
}
const validMetric = (value: string): value is MetricKey => (metricOrder as readonly string[]).includes(value);
const columnPresetFor = (name: string): MetricKey[] => columnPresets[name as keyof typeof columnPresets] || columnPresets.core;

function historyScroll(): number | null {
  const value: unknown = window.history.state?.adsScrollY;
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

function readComparisonKeys(): string[] {
  return [...new Set(new URLSearchParams(window.location.search).getAll("compare_key").filter((key) => key.length > 0 && key.length <= 200))].slice(0, 3);
}

function readSavedView(): SavedView {
  let saved: Partial<SavedView> = {};
  try {
    const value: unknown = JSON.parse(localStorage.getItem("ads-analytics-view") || "{}");
    if (value && typeof value === "object") saved = value as Partial<SavedView>;
  } catch { /* URL and defaults work without local storage. */ }
  const params = new URLSearchParams(window.location.search);
  if (params.get("table_state") === "1") saved = {
    search: params.get("q") || "", sort: params.get("sort") as MetricKey,
    ascending: params.get("order") === "asc", pageSize: Number(params.get("page_size")),
    page: Number(params.get("page")), compare: params.get("compare") === "1", columnPreset: params.get("columns") || "core",
    statusFilter: params.get("status_filter") as ObjectFilters["statusFilter"],
    performanceFilter: params.get("performance_filter") as ObjectFilters["performanceFilter"], roasBelow: Number(params.get("roas_below")),
  };
  return {
    ...normalizeObjectFilters(saved),
    search: typeof saved.search === "string" ? saved.search : "",
    sort: saved.sort && validMetric(saved.sort) ? saved.sort : "spend",
    ascending: Boolean(saved.ascending),
    pageSize: [20, 50, 100].includes(Number(saved.pageSize)) ? Number(saved.pageSize) : 20,
    page: Number.isSafeInteger(saved.page) && Number(saved.page) > 0 ? Number(saved.page) : 1,
    compare: Boolean(saved.compare),
    columnPreset: saved.columnPreset && Object.hasOwn(columnPresets, saved.columnPreset) ? saved.columnPreset : "core",
  };
}

function parseLocation(): {
  accountKey: string; dateFrom: string; dateTo: string; scopeKey: string; version: number | null;
  view: "groups" | "items"; range: number; smooth: number; metrics: MetricKey[];
} {
  const params = new URLSearchParams(window.location.search);
  const rawVersion = Number(params.get("version"));
  const requestedRange = Number(params.get("range"));
  const range = Number.isSafeInteger(requestedRange) && requestedRange >= 1 && requestedRange <= 90 ? requestedRange : 14;
  const requestedTo = params.get("date_to") || "";
  const to = validDate(requestedTo) && requestedTo <= addDays(siteToday(), -1) ? requestedTo : addDays(siteToday(), -1);
  const requestedFrom = params.get("date_from") || "";
  const from = validDate(requestedFrom) && requestedFrom <= to && requestedFrom >= addDays(to, -89) ? requestedFrom : addDays(to, 1 - range);
  return {
    accountKey: params.get("account_key") || "", dateFrom: from, dateTo: to, scopeKey: params.get("scope_key") || "store",
    version: Number.isSafeInteger(rawVersion) && rawVersion >= 1 ? rawVersion : null,
    view: params.get("view") === "items" ? "items" : "groups",
    range: datesBetween(from, to).length,
    smooth: [1, 3, 7].includes(Number(params.get("smooth"))) ? Number(params.get("smooth")) : 1,
    metrics: (params.get("metrics") || "").split(",").filter(validMetric),
  };
}

function siteToday(): string {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "America/Santiago", year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date());
  const fields = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${fields.year}-${fields.month}-${fields.day}`;
}

function safeImage(value: unknown): value is string {
  if (typeof value !== "string" || value.length > 2048) return false;
  try {
    const url = new URL(value, window.location.origin);
    return url.protocol === "https:" || (url.protocol === "http:" && url.origin === window.location.origin);
  } catch { return false; }
}

function objectName(entity: AnalyticsEntity | null | undefined): string {
  if (!entity || entity.level === "store") return entity?.name && entity.name !== "Store" ? entity.name : "店铺广告表现";
  return entity.name || entity.id || "未知广告对象";
}

function labelDate(isoDate: string): string {
  const [year, month, day] = isoDate.split("-").map(Number);
  return year && month && day ? new Intl.DateTimeFormat("zh-CN", { timeZone: "UTC", month: "numeric", day: "numeric" }).format(new Date(Date.UTC(year, month - 1, day))) : "—";
}

function when(value: string | null | undefined): string {
  if (!value) return "未知";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "未知" : new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short" }).format(date) + "（北京时间）";
}

function levelLabel(level: string | undefined): string {
  return ({ store: "店铺", campaign: "广告活动", group: "官方商品组", item: "商品" } as Record<string, string>)[level || ""] || "广告分析";
}

function errorMessage(cause: unknown, fallback: string): string {
  const message = cause instanceof Error ? cause.message : fallback;
  const id = cause instanceof ApiError ? cause.requestId : undefined;
  return id && /^[a-zA-Z0-9_.:-]{1,128}$/.test(id) ? `${message}（请求编号：${id}）` : message;
}
function syncLabel(status: string | null | undefined): string {
  return ({ QUEUED: "排队中", RUNNING: "读取中", SUCCEEDED: "读取完成", SUCCESS: "读取完成", COMPLETED: "读取完成", PARTIAL: "部分完成", FAILED: "读取失败", ERROR: "读取失败" } as Record<string, string>)[String(status || "").toUpperCase()] || (status ? "未知状态" : "暂无任务");
}

export function AdsAnalyticsPage() {
  const initial = useMemo(() => parseLocation(), []);
  const [accounts, setAccounts] = useState<AdsAccount[]>([]);
  const [accountKey, setAccountKey] = useState(initial.accountKey);
  const [dateFrom, setDateFrom] = useState(initial.dateFrom);
  const [dateTo, setDateTo] = useState(initial.dateTo);
  const [range, setRange] = useState(initial.range);
  const [scopeKey, setScopeKey] = useState(initial.scopeKey);
  const [version, setVersion] = useState<number | null>(initial.version);
  const [view, setView] = useState<"groups" | "items">(initial.view);
  const [smooth, setSmoothState] = useState(initial.smooth);
  const [metrics, setMetrics] = useState<MetricKey[]>(new URLSearchParams(window.location.search).has("metrics") ? initial.metrics : [...metricPresets.efficiency]);
  const [savedView, setSavedView] = useState(readSavedView);
  const [selectedKeys, setSelectedKeys] = useState(readComparisonKeys);
  const [report, setReport] = useState<AnalyticsReport | null>(null);
  const [loadingAccounts, setLoadingAccounts] = useState(true);
  const [accountsLoaded, setAccountsLoaded] = useState(false);
  const [readAttempt, setReadAttempt] = useState(0);
  const [historyRead, setHistoryRead] = useState(0);
  const scopeViews = useRef(new Map<string, { table: SavedView; view: "groups" | "items"; scrollY: number; selectedKeys: string[] }>());
  const pendingScroll = useRef<number | null>(historyScroll());
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [dialog, setDialog] = useState<"sync" | "image" | "help" | "attribution" | "export" | "dates" | "filters" | "comparison" | "cost" | "campaign" | null>(() => new URLSearchParams(window.location.search).get("compare_view") === "1" ? "comparison" : null);
  const [helpMetric, setHelpMetric] = useState<MetricKey>("spend");
  const [workspace, setWorkspace] = useState(new URLSearchParams(window.location.search).get("workspace") === "trends" ? "trends" : "objects");
  const [imagePreview, setImagePreview] = useState("");
  const [inspect, setInspect] = useState<{ context: string; date: string; values: Partial<Record<MetricKey, number | null>> } | null>(null);
  const [showDaily, setShowDaily] = useState(false);
  const [customMetricsOpen, setCustomMetricsOpen] = useState(false);
  const searchInput = useRef<HTMLInputElement>(null);
  const [snapshotBusy, setSnapshotBusy] = useState(false);
  const [snapshotProgress, setSnapshotProgress] = useState("");
  const snapshotController = useRef<AbortController | null>(null);
  useEffect(() => () => snapshotController.current?.abort(), []);
  const initialEnqueued = useRef("");
  const activeController = useRef<AbortController | null>(null);
  const previousVersionDuringSwitch = useRef<{ version: number | null } | null>(null);
  const latestSmooth = useRef(initial.smooth);
  const setSmooth = useCallback((value: number | ((previous: number) => number)) => {
    const next = typeof value === "function" ? value(latestSmooth.current) : value;
    latestSmooth.current = next;
    setSmoothState(next);
  }, []);
  const fallBackToRawIfNeeded = useCallback((data: AnalyticsReport): string => {
    const longest = maxCompleteRun(data.daily ?? []);
    if (latestSmooth.current === 1 || latestSmooth.current <= longest) return "";
    const previous = latestSmooth.current;
    setSmooth(1);
    return `所选 ${previous} 天平滑窗口所需的连续历史不足（当前最长 ${longest} 天），已改为原始日值。`;
  }, [setSmooth]);
  const urlVersion = report && loading && report.version !== version ? report.version : version;

  const writeUrl = useCallback((push = false) => {
    try { localStorage.setItem("ads-analytics-view", JSON.stringify(savedView)); } catch { /* Browser storage is an optional preference cache. */ }
    const params = new URLSearchParams(window.location.search);
    for (const key of ["account_key", "date_from", "date_to", "scope_key", "version", "view", "range", "smooth", "metrics"]) params.delete(key);
    if (accountKey) params.set("account_key", accountKey);
    if (dateFrom) params.set("date_from", dateFrom);
    if (dateTo) params.set("date_to", dateTo);
    params.set("scope_key", scopeKey || "store");
    if (urlVersion !== null) params.set("version", String(urlVersion));
    params.set("table_state", "1");
    params.set("q", savedView.search); params.set("sort", savedView.sort); params.set("order", savedView.ascending ? "asc" : "desc");
    params.set("page_size", String(savedView.pageSize)); params.set("page", String(savedView.page));
    params.set("compare", savedView.compare ? "1" : "0"); params.set("columns", savedView.columnPreset);
    params.set("status_filter", savedView.statusFilter); params.set("performance_filter", savedView.performanceFilter); params.set("roas_below", String(savedView.roasBelow));
    params.delete("compare_key"); selectedKeys.forEach((key) => params.append("compare_key", key));
    params.delete("compare_view"); if (dialog === "comparison") params.set("compare_view", "1");
    params.set("workspace", workspace);
    params.set("view", view); params.set("range", String(range)); params.set("smooth", String(smooth)); params.set("metrics", metrics.join(","));
    const next = `${window.location.pathname}?${params.toString()}${window.location.hash}`;
    window.history[push ? "pushState" : "replaceState"]({ ...window.history.state, adsView: savedView }, "", next);
  }, [accountKey, dateFrom, dateTo, scopeKey, urlVersion, view, range, smooth, metrics, savedView, workspace, selectedKeys, dialog]);

  useEffect(() => { writeUrl(); }, [writeUrl]);
  useEffect(() => {
    const previous = window.history.scrollRestoration;
    // The asynchronous report temporarily removes the table. Let it render before restoring.
    window.history.scrollRestoration = "manual";
    return () => { window.history.scrollRestoration = previous; };
  }, []);
  useEffect(() => {
    if (loading || !report) return;
    let frame: number;
    const rememberScroll = () => {
      if (pendingScroll.current !== null) return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (pendingScroll.current === null) window.history.replaceState({ ...window.history.state, adsScrollY: window.scrollY }, "", window.location.href);
      });
    };
    window.addEventListener("scroll", rememberScroll, { passive: true });
    return () => { cancelAnimationFrame(frame); window.removeEventListener("scroll", rememberScroll); };
  }, [loading, report]);
  useEffect(() => {
    if (loading || !report || pendingScroll.current === null) return;
    const top = pendingScroll.current;
    const frame = requestAnimationFrame(() => {
      window.scrollTo({ top, behavior: "instant" });
      pendingScroll.current = null;
      window.history.replaceState({ ...window.history.state, adsScrollY: window.scrollY }, "", window.location.href);
    });
    return () => cancelAnimationFrame(frame);
  }, [loading, report]);
  useEffect(() => {
    try { localStorage.setItem("ads-analytics-view", JSON.stringify(savedView)); } catch { /* Optional persisted table preferences. */ }
  }, [savedView]);

  useEffect(() => {
    const controller = new AbortController();
    void fetchAdsAccounts(controller.signal).then((items) => {
      setLoading(true);
      setAccounts(items);
      setAccountsLoaded(true);
      const urlAccountAllowed = items.some((item) => item.channel_account_key === accountKey);
      const chosen = urlAccountAllowed ? accountKey : items[0]?.channel_account_key || "";
      if (chosen !== accountKey) {
        setSelectedKeys([]); setDialog(null);
        setAccountKey(chosen); setScopeKey("store"); setVersion(null); setReport(null);
      }
      if (!items.length) { setReport(null); setLoading(false); setError(""); }
    }).catch((cause: unknown) => {
      if (!controller.signal.aborted) { setError(errorMessage(cause, "广告账号暂时无法载入。")); setLoading(false); }
    }).finally(() => { if (!controller.signal.aborted) setLoadingAccounts(false); });
    return () => controller.abort();
    // Account list is the authority for whether a query-string account is allowed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [readAttempt]);

  useEffect(() => {
    if (!accountKey || loadingAccounts || !accounts.some((account) => account.channel_account_key === accountKey)) return;
    activeController.current?.abort();
    const controller = new AbortController();
    activeController.current = controller;
    void fetchAnalytics({ accountKey, dateFrom, dateTo, scopeKey, view, version }, controller.signal).then((data) => {
      if (controller.signal.aborted || activeController.current !== controller) return;
      const smoothingNotice = fallBackToRawIfNeeded(data);
      setReport(data);
      previousVersionDuringSwitch.current = null;
      if (version === null && data.version !== null) setVersion(data.version);
      setError("");
      const runStatus = String(data.sync?.status || "").toUpperCase();
      if (String(data.status || "").toLowerCase() === "empty" && !data.sync?.run_id && !data.sync?.status && data.version === null) {
        const scopeIdentity = `${accountKey}|${dateFrom}|${dateTo}`;
        if (initialEnqueued.current !== scopeIdentity) {
          initialEnqueued.current = scopeIdentity;
          setNotice("首次数据读取正在排队。已有可用数据后会自动显示。");
          const idempotencyKey = pendingRefreshKey(accountKey, dateFrom, dateTo);
          void enqueueAnalyticsRefresh({ accountKey, dateFrom, dateTo }, idempotencyKey).then((queued) => {
            if (TERMINAL_REFRESH_STATES.has(String(queued.status || "").toUpperCase())) clearPendingRefreshKey(accountKey, dateFrom, dateTo);
            if (!controller.signal.aborted && activeController.current === controller) setReport((current) => current ? { ...current, sync: queued } : current);
          }).catch((cause: unknown) => {
            if (!controller.signal.aborted) setError(errorMessage(cause, "首次广告数据读取无法启动。"));
          });
        }
      } else if (["QUEUED", "RUNNING"].includes(runStatus)) setNotice("广告数据读取进行中；当前分析数据继续保留。 ");
      else setNotice("");
      if (smoothingNotice) setNotice(smoothingNotice);
    }).catch((cause: unknown) => {
      if (controller.signal.aborted || activeController.current !== controller) return;
      setError(errorMessage(cause, "广告分析暂时无法载入，请稍后重试。"));
      if (previousVersionDuringSwitch.current) {
        setVersion(previousVersionDuringSwitch.current.version);
        previousVersionDuringSwitch.current = null;
      }
    }).finally(() => {
      if (!controller.signal.aborted && activeController.current === controller) setLoading(false);
    });
    return () => controller.abort();
    // report omitted to keep polling and refresh updates from retriggering the read.
  }, [accountKey, dateFrom, dateTo, scopeKey, view, version, accounts, loadingAccounts, historyRead, fallBackToRawIfNeeded]);

  const refreshGeneration = useRef(0);
  useEffect(() => {
    refreshGeneration.current += 1;
    return () => { refreshGeneration.current += 1; };
  }, [accountKey, dateFrom, dateTo, scopeKey, view]);

  const runStatus = String(report?.sync?.status || "").toUpperCase();
  useEffect(() => {
    if (accountKey && TERMINAL_REFRESH_STATES.has(runStatus)) clearPendingRefreshKey(accountKey, dateFrom, dateTo);
  }, [accountKey, dateFrom, dateTo, runStatus]);
  useEffect(() => {
    if (!["QUEUED", "RUNNING"].includes(runStatus) || !accountKey) return;
    let stopped = false;
    let timer: number;
    let pollingError: string | null = null;
    const controller = new AbortController();
    const poll = async () => {
      try {
        const data = await fetchAnalytics({ accountKey, dateFrom, dateTo, scopeKey, view, version }, controller.signal);
        if (stopped) return;
        if (pollingError !== null) {
          const recoveredError = pollingError;
          setError((current) => current === recoveredError ? "" : current);
          pollingError = null;
        }
        setReport(data);
        const smoothingNotice = fallBackToRawIfNeeded(data);
        if (smoothingNotice) setNotice(smoothingNotice);
        if (version === null && data.version !== null) setVersion(data.version);
        if (["QUEUED", "RUNNING"].includes(String(data.sync?.status || "").toUpperCase())) {
          timer = window.setTimeout(() => void poll(), 5000);
        } else if (!smoothingNotice) setNotice("");
      } catch (cause) {
        if (!stopped) {
          pollingError = errorMessage(cause, "广告同步状态读取失败。");
          setError(pollingError);
          timer = window.setTimeout(() => void poll(), 5000);
        }
      }
    };
    timer = window.setTimeout(() => void poll(), 5000);
    return () => { stopped = true; controller.abort(); window.clearTimeout(timer); };
  }, [runStatus, accountKey, dateFrom, dateTo, scopeKey, view, version, fallBackToRawIfNeeded]);

  useEffect(() => {
    const listener = () => {
      setRefreshing(false);
      pendingScroll.current = historyScroll() ?? 0;
      setHistoryRead((current) => current + 1);
      const parsed = parseLocation();
      setSelectedKeys(readComparisonKeys());
      setDialog(new URLSearchParams(window.location.search).get("compare_view") === "1" ? "comparison" : null);
      setSavedView(readSavedView());
      previousVersionDuringSwitch.current = null;
      setLoading(true); setReport(null); setError("");
      setAccountKey(parsed.accountKey || accountKey);
      setDateFrom(parsed.dateFrom || dateFrom); setDateTo(parsed.dateTo || dateTo);
      setWorkspace(new URLSearchParams(window.location.search).get("workspace") === "trends" ? "trends" : "objects");
      setScopeKey(parsed.scopeKey); setVersion(parsed.version); setView(parsed.view); setRange(parsed.range); setSmooth(parsed.smooth);
      setMetrics(new URLSearchParams(window.location.search).has("metrics") ? parsed.metrics : [...metricPresets.efficiency]);
    };
    window.addEventListener("popstate", listener);
    return () => window.removeEventListener("popstate", listener);
  }, [accountKey, dateFrom, dateTo, setSmooth]);

  const level = report?.scope?.level || "store";
  const breadcrumbs = report?.breadcrumbs || [];
  const daily = report?.daily ?? EMPTY_DAILY;
  const currentDaily = useMemo(() => periodDays(daily, dateFrom, dateTo), [daily, dateFrom, dateTo]);
  const currentTotal = useMemo(() => aggregateDaily(currentDaily), [currentDaily]);
  const previousDaily = useMemo(() => periodDays(daily, addDays(dateFrom, -datesBetween(dateFrom, dateTo).length), addDays(dateTo, -datesBetween(dateFrom, dateTo).length)), [daily, dateFrom, dateTo]);
  const previousTotal = useMemo(() => aggregateDaily(previousDaily), [previousDaily]);
  const longestRun = useMemo(() => maxCompleteRun(daily), [daily]);
  const supportedMetrics = metricOrder.filter((key) => supportedMetric(key, level));
  const visibleColumns = columnPresetFor(savedView.columnPreset);
  const visibleRows = useMemo(() => filteredSortedRows(report?.rows || [], savedView.search, savedView.sort, savedView.ascending, savedView), [report?.rows, savedView]);
  const filterCount = Number(savedView.statusFilter !== "all") + Number(savedView.performanceFilter !== "all");
  const comparisonRows = selectedKeys.map((key) => report?.rows?.find((row) => row.key === key)).filter((row): row is AnalyticsEntity => Boolean(row));
  const comparisonValid = comparisonRows.length === selectedKeys.length && selectedKeys.length >= 2 && comparisonRows.every((row) => row.level === comparisonRows[0]?.level);
  const toggleComparison = (row: AnalyticsEntity) => setSelectedKeys((current) => current.includes(row.key)
    ? current.filter((key) => key !== row.key)
    : current.length < 3 && (!comparisonRows.length || row.level === comparisonRows[0]?.level) ? [...current, row.key] : current);
  const pages = level === "item" ? 1 : Math.max(1, Math.ceil(visibleRows.length / savedView.pageSize));
  const page = Math.min(savedView.page, pages);
  const pageRows = visibleRows.slice((page - 1) * savedView.pageSize, page * savedView.pageSize);
  const newVersion = report?.latest_version !== null && report?.latest_version !== undefined && report.latest_version !== report.version;
  const accountName = accounts.find((account) => account.channel_account_key === accountKey)?.display_name || accountKey;

  const openDialog = (next: NonNullable<typeof dialog>, trigger: HTMLElement) => {
    // Safari pointer clicks do not focus buttons; establish the modal return target.
    trigger.focus({ preventScroll: true });
    setDialog(next);
  };
  const updateView = (changes: Partial<SavedView>) => setSavedView((current) => ({ ...current, ...changes }));
  const changeAccount = (next: string) => {
    setSelectedKeys([]);
    pendingScroll.current = null;
    setRefreshing(false);
    activeController.current?.abort();
    previousVersionDuringSwitch.current = null;
    setLoading(true); setAccountKey(next); setScopeKey("store"); setVersion(null); setReport(null); setError(""); setNotice(""); setView("groups"); setSavedView((current) => ({ ...current, ...defaultObjectFilters, search: "", page: 1 }));
  };
  const navigateScope = (key: string) => {
    setRefreshing(false);
    previousVersionDuringSwitch.current = null;
    const scopeStateKey = (scope: string) => JSON.stringify([accountKey, dateFrom, dateTo, version, scope]);
    scopeViews.current.set(scopeStateKey(scopeKey), { table: savedView, view, scrollY: window.scrollY, selectedKeys });
    setLoading(true); setReport(null); setScopeKey(key || "store");
    const restored = scopeViews.current.get(scopeStateKey(key || "store"));
    setSelectedKeys(restored?.selectedKeys || []);
    pendingScroll.current = restored?.scrollY ?? 0;
    setSavedView(restored?.table || { ...savedView, ...defaultObjectFilters, search: "", page: 1 });
    if (restored) setView(restored.view);
    window.history.replaceState({ ...window.history.state, adsView: savedView, adsScrollY: window.scrollY }, "", window.location.href);
    window.history.pushState(null, "", window.location.href);
    window.scrollTo({ top: 0, behavior: "instant" });
  };
  const applyDateRange = (first: string, last: string) => {
    setDialog(null);
    if (first === dateFrom && last === dateTo) return;
    setSelectedKeys([]);
    pendingScroll.current = null;
    previousVersionDuringSwitch.current = null;
    setRefreshing(false); setLoading(true); setDateFrom(first); setDateTo(last);
    setRange(datesBetween(first, last).length); setVersion(null); setReport(null); setError("");
    setSavedView((current) => ({ ...current, page: 1 }));
  };
  const refresh = async () => {
    if (refreshing || ["QUEUED", "RUNNING"].includes(runStatus) || !accountKey) return;
    const generation = refreshGeneration.current;
    let idempotencyKey: string;
    try { idempotencyKey = pendingRefreshKey(accountKey, dateFrom, dateTo); }
    catch {
      setError("浏览器无法保存读取请求凭据，因此没有提交广告刷新。请启用本地存储后重试。");
      return;
    }
    setRefreshing(true); setError(""); setNotice("正在提交读取任务；当前视图保持在已选数据版本。");
    try {
      const queued = await enqueueAnalyticsRefresh({ accountKey, dateFrom, dateTo }, idempotencyKey);
      if (TERMINAL_REFRESH_STATES.has(String(queued.status || "").toUpperCase())) clearPendingRefreshKey(accountKey, dateFrom, dateTo);
      if (generation !== refreshGeneration.current) return;
      setReport((current) => current ? { ...current, sync: queued } : current);
    } catch (cause) { if (generation === refreshGeneration.current) setError(errorMessage(cause, "无法开始广告数据读取。")); }
    finally { if (generation === refreshGeneration.current) setRefreshing(false); }
  };
  const selectLatestVersion = () => {
    const latest = report?.latest_version;
    if (latest === null || latest === undefined) return;
    setSelectedKeys([]);
    pendingScroll.current = null;
    previousVersionDuringSwitch.current = { version: report?.version ?? null };
    setLoading(true); setVersion(latest); setNotice("");
  };
  const changeObjectView = (next: "groups" | "items") => {
    if (next === view) return;
    setSelectedKeys([]);
    pendingScroll.current = null;
    setRefreshing(false);
    previousVersionDuringSwitch.current = null;
    setLoading(true); setReport(null); setView(next); setSavedView((current) => ({ ...current, ...defaultObjectFilters, search: "", page: 1 }));
  };
  const copyObjectId = async (id: string) => {
    try { await navigator.clipboard.writeText(id); setNotice(`已复制对象 ID：${id}`); }
    catch { setNotice(`浏览器未允许复制；对象 ID：${id}`); }
  };
  const exportCurrent = async (format: "csv" | "json") => {
    const exportVersion = report?.version;
    if (exportVersion === null || exportVersion === undefined) { setError("当前还没有可导出的数据版本。请先读取数据。"); return; }
    try {
      await exportAnalytics({ accountKey, dateFrom, dateTo, scopeKey, version: exportVersion, view, kind: level === "item" ? "daily" : "table", format, search: savedView.search, sort: savedView.sort, ascending: savedView.ascending, ...(level === "item" ? defaultObjectFilters : normalizeObjectFilters(savedView)) });
      setNotice(`当前分析 ${format.toUpperCase()} 已下载；使用版本 ${exportVersion}，每日导出使用原始值。`);
    } catch (cause) { setError(errorMessage(cause, "当前分析导出失败。")); }
  };
  const campaignId = [...breadcrumbs, ...(report?.scope ? [report.scope] : [])].find((item) => item.level === "campaign" && item.id)?.id || undefined;
  const exportRawCsv = async (kind: "campaigns" | "groups" | "items" | "daily") => {
    if (kind !== "campaigns" && !campaignId) return;
    try { await exportLegacyCsv({ accountKey, dateFrom, dateTo, campaignId, kind }); setNotice(`原始 ${kind} CSV 已下载。`); }
    catch (cause) { setError(errorMessage(cause, "原始报表 CSV 导出失败。")); }
  };
  const exportRawJson = async () => {
    if (snapshotBusy) return;
    const controller = new AbortController();
    snapshotController.current = controller;
    setSnapshotBusy(true); setSnapshotProgress("正在生成原始完整 JSON；可取消导出。"); setError("");
    let snapshot: unknown;
    try {
      await streamLegacySnapshot({ accountKey, dateFrom, dateTo }, (event: SnapshotEvent) => {
        if (event.type === "progress") setSnapshotProgress(`${event.message || "正在生成完整 JSON"}${event.requests === undefined ? "" : ` · 已发起 ${event.requests} 个请求`}`);
        if (event.type === "complete") snapshot = event.snapshot;
      }, controller.signal);
      if (snapshot === undefined) throw new Error("完整 JSON 未生成，请重新尝试。");
      downloadSnapshot(snapshot, dateFrom, dateTo); setSnapshotProgress("完整原始 JSON 已生成并下载。"); setNotice("完整原始 JSON 已下载；请查看文件内的数据状态和警告。");
    } catch (cause) {
      if ((cause as Error).name === "AbortError") setSnapshotProgress("完整 JSON 导出已取消。");
      else { setSnapshotProgress("完整 JSON 导出失败，可重新尝试。"); setError(errorMessage(cause, "完整 JSON 导出失败。")); }
    } finally { setSnapshotBusy(false); snapshotController.current = null; }
  };
  const copyLink = async () => {
    try { await navigator.clipboard.writeText(window.location.href); setNotice("当前广告分析链接已复制，包含范围、版本、搜索、筛选、排序和图表设置。"); }
    catch { setNotice("浏览器未允许复制链接；可从地址栏复制当前网址。"); }
  };

  const kpis: MetricKey[] = ["spend", "revenue", "roas", "units", "ctr", "cvr"];
  const renderValue = (total: Record<MetricKey, number | null> | null, key: MetricKey) => formatMetric(total?.[key], key, report?.currency_id || "币种未知");
  const dailyTable = periodDays(daily, dateFrom, dateTo);
  const dailyMetrics = supportedMetrics.filter((key) => metrics.includes(key));
  const inspectContext = JSON.stringify([accountKey, scopeKey, dateFrom, dateTo, smooth, metrics, report?.version, daily]);
  const activeInspect = inspect?.context === inspectContext ? inspect : null;
  const collectedDays = currentDaily.filter((day) => day.metrics !== null).length;
  const image = report?.scope?.thumbnail;
  const reportStatus = String(report?.status || "empty").toLowerCase();
  const coverage = report?.coverage;
  const mixedLevels = new Set((report?.rows || []).map((row) => row.level)).size > 1;
  const clearSearch = () => { updateView({ search: "", page: 1 }); searchInput.current?.focus(); };
  const statusText = adsStatusText;

  const objectTabValues = ["groups", "items"] as const;
  const objectTabs = useTabListKeyboard(objectTabValues, view, changeObjectView, loading);

  return <main id="main" tabIndex={-1} className="ads-analytics-page">
    <header className="ads-page-heading">
      <div><h1>广告表现</h1></div>
      <div className="ads-heading-actions">
        <button type="button" className="ads-button" onClick={(event) => openDialog("attribution", event.currentTarget)}>归因与数据说明</button><button type="button" className="ads-button" onClick={(event) => openDialog("sync", event.currentTarget)}>数据与同步</button>
        <button type="button" className="ads-button" disabled={refreshing || ["QUEUED", "RUNNING"].includes(runStatus) || loadingAccounts || !accountKey} onClick={() => void refresh()}>{refreshing ? "正在请求…" : "↻ 刷新数据"}</button>
      </div>
    </header>

    <section className="ads-toolbar" aria-label="广告分析筛选">
      <label>店铺<select value={accountKey} disabled={loadingAccounts || accounts.length === 0} onChange={(event) => changeAccount(event.target.value)}>
        {accounts.map((account) => <option value={account.channel_account_key} key={account.channel_account_key}>{account.display_name}</option>)}
        {accounts.length === 0 && <option value="">{loadingAccounts ? "正在载入账号…" : "没有已授权账号"}</option>}
      </select></label>
      <div className="ads-date-control"><span>统计区间</span><button type="button" className="ads-button ads-date-trigger" aria-label="统计日期范围" onClick={(event) => openDialog("dates", event.currentTarget)}><time>{dateFrom}</time><span aria-hidden="true">—</span><time>{dateTo}</time></button></div>
      <label className="ads-compare-toggle"><input type="checkbox" checked={savedView.compare} onChange={(event) => updateView({ compare: event.target.checked })} />对比上一周期</label>
      <button type="button" className="ads-button ads-copy-link" onClick={() => void copyLink()}>复制链接</button>
    </section>

    {(error || notice) && dialog !== "export" && <div className={`ads-message ${error ? "ads-message-error" : ""}`} role={error ? "alert" : "status"}>{error || notice}{error && <button className="ads-button" type="button" onClick={() => { setError(""); setLoading(true); setLoadingAccounts(true); setReadAttempt((value) => value + 1); }}>重新读取页面数据</button>}</div>}
    {newVersion && <section className="ads-revision-banner" aria-live="polite"><strong>新数据可用 · 版本 {report?.version} → {report?.latest_version}</strong><div><button className="ads-button" type="button" onClick={(event) => openDialog("sync", event.currentTarget)}>查看差异</button><button className="ads-button" type="button" onClick={selectLatestVersion}>更新当前视图</button></div></section>}

    {loadingAccounts && <section className="ads-skeleton" aria-label="正在载入广告账号"><span /><span /><span /><span /></section>}
    {!loadingAccounts && loading && !report && <section className="ads-skeleton" aria-label="正在读取广告分析"><span /><span /><span /><span /></section>}
    {!loadingAccounts && accountsLoaded && !accounts.length && !error && <section className="ads-empty" role="status">当前用户没有已授权的 Mercado Libre 广告账号。</section>}
    {report && <>
      <section className="ads-status-line" aria-live="polite">
        <span className={`ads-status-dot ads-status-${reportStatus}`} />
        <strong>{reportStatus === "ready" ? "数据已就绪" : reportStatus === "partial" ? "数据部分可用" : reportStatus === "empty" ? "暂无已保存数据" : reportStatus === "error" ? "最近读取失败" : "数据状态未知"}</strong>
        <span>覆盖 {coverage?.available_days ?? 0}/{coverage?.expected_days ?? 0} 日</span>
        <span>最近观察 {when(report.observed_at)}</span>
        {loading && <span className="ads-subtle">正在读取…</span>}{["FAILED", "ERROR"].includes(runStatus) && <span className="ads-sync-failure" role="alert">最近读取失败，当前仍为已保存数据。<button className="ads-text-button" onClick={(event) => openDialog("sync", event.currentTarget)}>查看并重试</button></span>}
      </section>

      <section className="ads-scope-heading">
        {["group", "item"].includes(level) && <div className="ads-scope-image">{safeImage(image) ? <button type="button" className="ads-image-button" aria-label={`放大${levelLabel(level)}图片`} onClick={(event) => { setImagePreview(image); openDialog("image", event.currentTarget); }}><img src={image} alt={`${levelLabel(level)}缩略图`} /></button> : <span>图</span>}</div>}
        <div className="ads-scope-copy"><div className="ads-breadcrumbs" aria-label="分析层级导航">{breadcrumbs.filter((crumb) => crumb.key !== scopeKey).map((crumb, index) => <span key={`${crumb.key}-${index}`}>{index > 0 && <i aria-hidden="true">/</i>}<button type="button" aria-current={crumb.key === scopeKey ? "page" : undefined} onClick={() => navigateScope(crumb.key)}>{objectName(crumb)}</button></span>)}</div>
          <h2>{objectName(report.scope)}</h2>{report.scope?.id && <button type="button" className="ads-copy-id" aria-label={`复制当前对象 ID ${report.scope.id}`} onClick={() => void copyObjectId(String(report.scope?.id))}>{report.scope.id} · 复制 ID</button>}<p>{report.time_zone || "America/Santiago"} · {report.currency_id || "币种未知"}</p></div>
        <div className="ads-scope-actions">{level === "campaign" && report.scope?.id && <button type="button" className="ads-button" onClick={(event) => openDialog("campaign", event.currentTarget)}>预算与目标</button>}{level === "item" && report.scope?.id && <button type="button" className="ads-button" onClick={(event) => openDialog("cost", event.currentTarget)}>成本参考</button>}<span className="ads-version-chip">数据版本 {report.version ?? "未生成"}</span></div>
      </section>

      <section className="ads-kpi-grid" aria-label="广告区间指标">
        {kpis.map((key) => {
          const value = currentTotal?.[key] ?? null;
          const prev = previousTotal?.[key] ?? null;
          const change = value === null || prev === null || prev === 0 ? null : (value - prev) / Math.abs(prev) * 100;
          const complete = currentDaily.length > 0 && previousDaily.length === currentDaily.length && currentDaily.every((day) => day.metrics !== null) && previousDaily.every((day) => day.metrics !== null);
          return <article key={key} className={`ads-kpi-card ${["spend", "revenue", "roas"].includes(key) ? "ads-kpi-primary" : "ads-kpi-secondary"}`}><div><span>{metricDefinitions[key].label}</span><button type="button" aria-label={`${metricDefinitions[key].label}指标说明`} onClick={(event) => { setHelpMetric(key); openDialog("help", event.currentTarget); }}>?</button></div><strong>{renderValue(currentTotal, key)}</strong>{savedView.compare && <small>{complete && change !== null ? `${change > 0 ? "+" : ""}${change.toFixed(1)}% 上一周期` : "当前或上一周期数据不完整 / 前值不可计算"}</small>}{collectedDays < currentDaily.length && <p>仅已采集 {collectedDays}/{currentDaily.length} 日</p>}</article>;
        })}
      </section>
      {savedView.compare && <p className="ads-compare-note">对比值只在当前与上一周期数据完整时计算；“—”表示无法计算。</p>}

      <div className="ads-workspace-bar"><div className="ads-object-tabs" role="group" aria-label="分析工作区"><button type="button" aria-pressed={workspace === "objects"} className={workspace === "objects" ? "active" : ""} onClick={() => setWorkspace("objects")}>对象分析</button><button type="button" aria-pressed={workspace === "trends"} className={workspace === "trends" ? "active" : ""} onClick={() => setWorkspace("trends")}>趋势分析</button></div><div className="ads-export-actions"><button className="ads-button" type="button" onClick={() => void exportCurrent("csv")}>当前分析 CSV</button><button className="ads-button" type="button" onClick={(event) => openDialog("export", event.currentTarget)}>更多导出</button></div></div>

      <section className="ads-panel ads-trend-panel" hidden={workspace !== "trends"}>
        <header className="ads-panel-heading"><div><h2>每日趋势</h2></div><label>平滑<select value={smooth} onChange={(event) => setSmooth(Number(event.target.value))}><option value={1}>1 天 · 原始</option><option value={3} disabled={longestRun < 3}>3 天均值{longestRun < 3 ? " · 不足历史" : ""}</option><option value={7} disabled={longestRun < 7}>7 天均值{longestRun < 7 ? " · 不足历史" : ""}</option></select></label></header>
        <div className="ads-preset-row" role="group" aria-label="指标预设">{([ ["efficiency", "投入产出"], ["traffic", "流量转化"], ["competition", "曝光竞争"] ] as const).map(([key, label]) => <button type="button" className={JSON.stringify(metrics) === JSON.stringify(metricPresets[key]) ? "active" : ""} key={key} onClick={() => setMetrics([...metricPresets[key]])}>{label}</button>)}</div>
        <button type="button" className="ads-text-button" aria-expanded={customMetricsOpen} aria-controls="ads-custom-metrics" onClick={() => setCustomMetricsOpen((open) => !open)}>{customMetricsOpen ? "收起自定义指标" : "自定义指标"}</button>
        <div id="ads-custom-metrics" hidden={!customMetricsOpen}>        <div className="ads-metric-picker" aria-label="选择图表指标">{metricOrder.map((key) => <label key={key} className={!supportedMetric(key, level) ? "disabled" : ""}><input type="checkbox" checked={metrics.includes(key)} disabled={!supportedMetric(key, level)} onChange={(event) => setMetrics(event.target.checked ? [...new Set([...metrics, key])] : metrics.filter((item) => item !== key))} /><i style={{ background: metricDefinitions[key].color }} />{metricDefinitions[key].label}</label>)}</div><p className="ads-capability-note">{level !== "campaign" ? "曝光份额仅在广告活动层由数据源明确提供；不会从子对象推算。" : "份额仅按当前广告对象可用事实显示，不代表整店竞争份额。"}</p></div>
        {!customMetricsOpen && metrics.some((key) => !supportedMetric(key, level)) && <p className="ads-capability-note">当前层级不提供曝光份额；可进入广告活动查看。</p>}
        <MetricChart daily={daily} metrics={supportedMetrics.filter((key) => metrics.includes(key))} smooth={smooth} dateFrom={dateFrom} dateTo={dateTo} currency={report.currency_id || "币种未知"} selectedDate={activeInspect?.date} onInspect={(date, values) => setInspect({ context: inspectContext, date, values })} />
        {activeInspect && <div className="ads-chart-inspector" role="status"><strong>{labelDate(activeInspect.date)}</strong><span>{smooth === 1 ? "原始每日值" : `${smooth} 日均值 · 窗口不完整时留白`}</span>{supportedMetrics.filter((key) => metrics.includes(key)).map((key) => <span key={key}><i style={{ background: metricDefinitions[key].color }} />{metricDefinitions[key].label} <b>{formatMetric(activeInspect.values[key], key, report.currency_id || "币种未知")}</b></span>)}</div>}
        <p className="ads-chart-note">缺失日留空；每日明细与导出保留原始值。</p>
        <button type="button" className="ads-text-button" aria-expanded={showDaily} onClick={() => setShowDaily((current) => !current)}>{showDaily ? "收起每日明细" : "查看每日明细"}</button>
        {showDaily && <div className="ads-table-scroll ads-daily-detail"><table><thead><tr><th>站点日期</th>{dailyMetrics.map((key) => <th key={key}>{metricDefinitions[key].label}</th>)}</tr></thead><tbody>{dailyTable.map((day) => <tr key={day.date}><th>{labelDate(day.date)}</th>{dailyMetrics.map((key) => <td key={key} className={metricValue(day.metrics, key) === null ? "missing" : ""}>{day.metrics ? formatMetric(metricValue(day.metrics, key), key, report.currency_id || "币种未知") : "数据缺失 · —"}</td>)}</tr>)}</tbody></table></div>}
      </section>

      <section className="ads-panel ads-object-panel" hidden={workspace !== "objects"}>
        <header className="ads-panel-heading"><div><h2>{level === "item" ? "每日数据" : level === "group" ? "组内商品表现" : "广告对象"}</h2><p>{level === "item" ? "按站点日期列出原始事实；缺失日期保留为空。" : level === "group" ? "点击商品名称查看该商品表现。" : level === "campaign" ? "官方商品组是美客多广告资源中的分组。" : "选择广告活动查看商品组和商品表现。"}</p></div><div className="ads-table-controls">{level !== "item" && <label>搜索<input ref={searchInput} type="search" value={savedView.search} placeholder="名称或 ID" onChange={(event) => updateView({ search: event.target.value, page: 1 })} /></label>}{level !== "item" && savedView.search && <button type="button" className="ads-button" onClick={clearSearch}>清除搜索</button>}{level !== "item" && <label>列预设<select value={savedView.columnPreset} onChange={(event) => updateView({ columnPreset: event.target.value })}><option value="core">核心表现</option><option value="traffic">流量转化</option><option value="competition">曝光竞争</option></select></label>}{level !== "item" && <button type="button" className="ads-button" aria-label="筛选广告对象" onClick={(event) => openDialog("filters", event.currentTarget)}>筛选{filterCount > 0 ? ` · ${filterCount}` : ""}</button>}</div></header>
      {level !== "item" && filterCount > 0 && <div className="ads-object-filter-bar">{filterCount > 0 && <><span>{savedView.statusFilter === "active" ? "投放中" : savedView.statusFilter === "paused" ? "已暂停" : ""}{savedView.statusFilter !== "all" && savedView.performanceFilter !== "all" ? " · " : ""}{savedView.performanceFilter === "spend_no_revenue" ? "有花费，广告销售额为零" : savedView.performanceFilter === "roas_below" ? `ROAS < ${savedView.roasBelow}` : ""}</span><button type="button" className="ads-text-button" onClick={() => updateView({ ...defaultObjectFilters, page: 1 })}>清除筛选</button><small>仅筛选对象与当前分析导出；按已采集数据判断。</small></>}</div>}
      {level !== "item" && selectedKeys.length > 0 && <div className="ads-object-filter-bar" role="group" aria-label="比较选择"><button type="button" className="ads-button" aria-label="比较所选对象" disabled={!comparisonValid} onClick={(event) => openDialog("comparison", event.currentTarget)}>比较 {selectedKeys.length} 个对象</button><button type="button" className="ads-text-button" onClick={() => setSelectedKeys([])}>清除选择</button><span>{selectedKeys.length === 1 ? "再选1个同层级对象，最多3个。" : !comparisonValid ? "部分所选对象不可用，请清除后重选。" : ""}</span></div>}
      {level === "campaign" && <div className="ads-object-tabs" role="tablist" id={objectTabs.tabListId} aria-label="广告活动对象视图" onKeyDown={objectTabs.onKeyDown}>{objectTabValues.map((tab) => <button type="button" role="tab" id={`ads-object-tab-${tab}`} data-tab-value={tab} aria-selected={view === tab} aria-controls="ads-object-results" tabIndex={objectTabs.tabIndex(tab)} className={view === tab ? "active" : ""} key={tab} onClick={() => changeObjectView(tab)}>{tab === "groups" ? "官方商品组" : "全部商品"}</button>)}</div>}
        <div className="ads-table-scroll" id="ads-object-results" role={level === "campaign" ? "tabpanel" : undefined} aria-labelledby={level === "campaign" ? `ads-object-tab-${view}` : undefined}><table className="ads-object-table"><thead><tr><th className="ads-identity-col">{level === "item" ? "站点日期" : "广告对象"}</th>{level !== "item" && <th>状态</th>}{(level === "item" ? metricOrder.filter((key) => !["share", "topShare"].includes(key)) : visibleColumns).map((key) => <th key={key} className="ads-number-col" aria-sort={level === "item" || savedView.sort !== key ? undefined : savedView.ascending ? "ascending" : "descending"}>{level === "item" ? metricDefinitions[key].label : <button type="button" onClick={() => updateView({ sort: key, ascending: savedView.sort === key ? !savedView.ascending : false, page: 1 })}>{metricDefinitions[key].label}{savedView.sort === key ? savedView.ascending ? " ↑" : " ↓" : ""}</button>}</th>)}</tr></thead>
          <tbody>{level === "item" ? dailyTable.map((day) => <tr key={day.date}><th>{labelDate(day.date)}</th>{metricOrder.filter((key) => !["share", "topShare"].includes(key)).map((key) => <td key={key} className={metricValue(day.metrics, key) === null ? "missing" : ""}>{day.metrics ? formatMetric(metricValue(day.metrics, key), key, report.currency_id || "币种未知") : "数据缺失 · —"}</td>)}</tr>) : pageRows.map((row) => <tr key={`${row.key}-${row.id}`}>
            <th className="ads-identity-col"><div className="ads-object-identity"><input type="checkbox" className="ads-compare-row" aria-label={`比较 ${objectName(row)}`} title="选择2至3个同层级对象比较" checked={selectedKeys.includes(row.key)} disabled={!selectedKeys.includes(row.key) && (selectedKeys.length >= 3 || Boolean(comparisonRows.length && comparisonRows[0]?.level !== row.level))} onChange={() => toggleComparison(row)} />{safeImage(row.thumbnail) ? <button type="button" className="ads-thumb-button" aria-label={`放大${objectName(row)}图片`} onClick={(event) => { setImagePreview(row.thumbnail || ""); openDialog("image", event.currentTarget); }}><img src={row.thumbnail} alt="" loading="lazy" /></button> : <span className="ads-thumb-placeholder">图</span>}<span><button type="button" className="ads-object-link" onClick={() => navigateScope(row.key)}>{objectName(row)}</button><small>{mixedLevels && <span>{levelLabel(row.level)} · </span>}{row.id || "ID 未提供"} {row.id && <button type="button" className="ads-copy-id" aria-label={`复制 ${row.id}`} onClick={() => void copyObjectId(String(row.id))}>复制 ID</button>}</small></span></div></th>
            <td><span className="ads-object-status" title={row.status || undefined}>{statusText(row.status)}</span></td>{visibleColumns.map((key) => <td key={key} className={metricValue(row.metrics, key) === null ? "missing" : ""}>{!supportedMetric(key, row.level) ? <span title="当前层级未提供此指标">不支持</span> : metricValue(row.metrics, key) === null ? <span title="数据源未返回可用值；空值不是 0">—</span> : formatMetric(metricValue(row.metrics, key), key, report.currency_id || "币种未知")}</td>)}
          </tr>)}</tbody></table>{!loading && (level === "item" ? dailyTable.length === 0 : pageRows.length === 0) && <div className="ads-empty">{reportStatus === "empty" ? "尚无已保存的广告分析数据。" : filterCount > 0 ? "没有匹配的对象，请调整或清除筛选。" : savedView.search ? "没有匹配的对象，请清除搜索或更换关键词。" : "当前范围没有广告对象。"}</div>}</div>
        {level !== "item" && <footer className="ads-pagination"><span>{visibleRows.length} 个对象 · 第 {page}/{pages} 页<span className="ads-sort-summary">按{metricDefinitions[savedView.sort].label}{savedView.ascending ? "升序" : "降序"}</span></span><label>每页<select value={savedView.pageSize} onChange={(event) => updateView({ pageSize: Number(event.target.value), page: 1 })}><option value={20}>20</option><option value={50}>50</option><option value={100}>100</option></select></label><button type="button" className="ads-button" disabled={page <= 1} onClick={() => updateView({ page: page - 1 })}>上一页</button><button type="button" className="ads-button" disabled={page >= pages} onClick={() => updateView({ page: page + 1 })}>下一页</button></footer>}
      </section>

      {snapshotProgress && dialog !== "export" && <div className="ads-message" role="status">{snapshotProgress}{snapshotBusy && <button className="ads-button" onClick={() => snapshotController.current?.abort()}>取消完整导出</button>}</div>}

    </>}

    {dialog === "sync" && <Modal className="ads-dialog" label="数据与同步" onClose={() => setDialog(null)}><header><h2 id="ads-sync-title">数据与同步</h2><button type="button" className="ads-icon-button" aria-label="关闭数据与同步" onClick={() => setDialog(null)}>×</button></header>
      <dl className="ads-definition-list"><div><dt>分析账号</dt><dd>{accountName || "未知"}</dd></div><div><dt>当前数据版本</dt><dd>{report?.version ?? "未知"}</dd></div><div><dt>最新数据版本</dt><dd>{report?.latest_version ?? "未知"}</dd></div><div><dt>站点时区</dt><dd>{report?.time_zone || "America/Santiago"}</dd></div><div><dt>数据覆盖</dt><dd>{coverage?.available_days ?? 0}/{coverage?.expected_days ?? 0} 日</dd></div><div><dt>最近观察</dt><dd>{when(report?.observed_at)}</dd></div><div><dt>读取任务</dt><dd>{report?.sync?.run_id || "暂无任务"}</dd></div><div><dt>任务状态</dt><dd>{syncLabel(report?.sync?.status)}</dd></div></dl>
      <section className="ads-change-list"><h3>数据修正</h3>{report?.changes?.length ? report.changes.map((change, index) => <article key={`${change.date}-${change.entity_key}-${change.metric}-${index}`}><strong>{change.date} · {validMetric(change.metric) ? metricDefinitions[change.metric].label : change.metric}</strong><span>{formatMetric(change.before, validMetric(change.metric) ? change.metric : "spend", report.currency_id || "币种未知")} → {formatMetric(change.after, validMetric(change.metric) ? change.metric : "spend", report.currency_id || "币种未知")}</span><small>对象 {change.entity_key}</small></article>) : <p>当前响应没有修正明细。失败读取会保留已有快照。</p>}<p className="ads-subtle">仅显示接口返回的前后值，不推测变化原因。同步完成后需显式更新视图才会切换数据版本。</p><h3>定时复核</h3><p>系统每 12 小时复核最近 7 个完整站点日；首次历史补采独立执行，不进行每周额外全量复核。</p><p>同步状态：{syncLabel(report?.sync?.status)}{report?.sync?.error ? ` · ${report.sync.error}` : ""}</p></section>
      <footer><button type="button" className="ads-button" disabled={refreshing || ["QUEUED", "RUNNING"].includes(runStatus)} onClick={() => { setDialog(null); void refresh(); }}>读取当前范围</button><button type="button" className="ads-button" onClick={() => setDialog(null)}>关闭</button></footer></Modal>}
    {dialog === "image" && <Modal className="ads-image-dialog" label="广告对象图片预览" onClose={() => setDialog(null)}><button type="button" className="ads-icon-button" aria-label="关闭图片预览" onClick={() => setDialog(null)}>×</button><img src={imagePreview} alt="广告对象大图" /></Modal>}
    {(dialog === "help" || dialog === "attribution") && <Modal className="ads-dialog" label={dialog === "help" ? metricDefinitions[helpMetric].label : "归因与数据说明"} onClose={() => setDialog(null)}><header><h2>{dialog === "help" ? metricDefinitions[helpMetric].label : "归因与数据说明"}</h2><button className="ads-icon-button" aria-label="关闭说明" onClick={() => setDialog(null)}>×</button></header>{dialog === "help" ? <p>{metricDefinitions[helpMetric].description} 缺失数据与零值不同；分母为零或缺失时不计算比率。</p> : <><p>ROAS = 区间广告归因销售额 ÷ 广告花费。点击率按点击与曝光合计重算；销售转化率仅使用可核实的转化口径，不以广告销量替代。</p><p>日期按站点时区统计。缺失日不会补零；不支持的份额不会由子级百分比推算。每日明细与导出保留原始值，平滑仅影响图表。</p><a href="https://knowledgehub.academy.mercadoads.com/product-ads" target="_blank" rel="noreferrer">Mercado Ads Product Ads</a></>}</Modal>}
    {dialog === "cost" && report?.scope?.level === "item" && report.scope.id && <AdsCostReference accountKey={accountKey} itemId={report.scope.id} itemName={objectName(report.scope)} onClose={() => setDialog(null)} />}
    {dialog === "campaign" && report?.scope?.level === "campaign" && report.scope.id && <AdsCampaignReference accountKey={accountKey} campaignId={report.scope.id} campaignName={objectName(report.scope)} dateFrom={dateFrom} dateTo={dateTo} actualRoas={currentTotal?.roas ?? null} version={report.version} onClose={() => setDialog(null)} />}
    {dialog === "dates" && <AdsDateRange from={dateFrom} to={dateTo} latest={addDays(siteToday(), -1)} onApply={applyDateRange} onClose={() => setDialog(null)} />}
    {dialog === "filters" && <AdsObjectFilters value={savedView} onClose={() => setDialog(null)} onApply={(filters) => { updateView({ ...filters, page: 1 }); setDialog(null); }} />}
    {dialog === "comparison" && report && <AdsObjectComparison rows={comparisonRows} valid={comparisonValid} currency={report.currency_id || "币种未知"} context={`${accountName} · ${dateFrom} 至 ${dateTo} · 版本 ${report.version ?? "未知"}`} onClose={() => setDialog(null)} onCopyLink={async () => { try { await navigator.clipboard.writeText(window.location.href); } catch { throw new Error("浏览器未允许复制，请从地址栏复制比较链接。"); } }} onExport={(format) => exportAnalytics({ accountKey, dateFrom, dateTo, scopeKey, view, version: report.version, kind: "table", format, entityKeys: selectedKeys })} />}
    {dialog === "export" && <Modal className="ads-dialog ads-export-panel" label="导出报表" onClose={() => setDialog(null)}>
      <header><h2>导出报表</h2><button className="ads-icon-button" aria-label="关闭导出" onClick={() => setDialog(null)}>×</button></header>
      {(error || notice) && <p className={error ? "ads-message ads-message-error" : "ads-message"} role={error ? "alert" : "status"}>{error || notice}</p>}
      <section className="ads-export-section"><h3>当前分析</h3><p>固定版本 {report?.version ?? "未生成"} · 当前搜索、筛选与排序 · 全部结果，非当前页</p><div className="ads-export-actions"><button className="ads-button" type="button" onClick={() => void exportCurrent("csv")}>当前分析 CSV</button><button className="ads-button" type="button" onClick={() => void exportCurrent("json")}>当前分析 JSON</button></div></section>
      <section className="ads-export-section"><h3>原始报表与成本</h3><p>重新读取原始报表，可能与固定分析版本不同。</p><p>商品 CSV 和原始完整 JSON 包含已有成本预估；预估采用最近保存值，不代表历史实际利润。</p>
        <div className="ads-export-actions"><button className="ads-button" type="button" onClick={() => void exportRawCsv("campaigns")}>广告活动 CSV</button><button className="ads-button" type="button" disabled={!campaignId} onClick={() => void exportRawCsv("groups")}>广告组 CSV</button><button className="ads-button" type="button" disabled={!campaignId} onClick={() => void exportRawCsv("items")}>商品 CSV</button><button className="ads-button" type="button" disabled={!campaignId} onClick={() => void exportRawCsv("daily")}>每日数据 CSV</button></div>
        <p>{campaignId ? `组、商品和每日报表范围：所属广告活动 ${campaignId}` : "组、商品和每日报表：请先进入具体广告活动。"}</p>
        <div className="ads-export-actions"><button className="ads-button" type="button" disabled={snapshotBusy} onClick={() => void exportRawJson()}>{snapshotBusy ? "正在生成原始 JSON…" : "原始完整 JSON"}</button>{snapshotBusy && <button className="ads-button" type="button" onClick={() => snapshotController.current?.abort()}>取消完整导出</button>}</div>
        {snapshotProgress && <p role="status">{snapshotProgress}</p>}
      </section>
    </Modal>}


  </main>;
}

export default AdsAnalyticsPage;
