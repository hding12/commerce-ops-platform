import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTabListKeyboard } from "../../shared/hooks/useTabListKeyboard";
import { useModalFocus } from "../../shared/hooks/useModalFocus";
import {
  downloadSnapshot, enqueueAnalyticsRefresh, exportAnalytics, exportLegacyCsv, fetchAdsAccounts,
  fetchAnalytics, streamLegacySnapshot,
} from "./adsAnalyticsApi";
import type { SnapshotEvent } from "./adsAnalyticsApi";
import {
  addDays, aggregateDaily, columnPresets, datesBetween, filteredSortedRows, formatMetric,
  maxCompleteRun, metricDefinitions, metricOrder, metricPresets, periodDays,
  smoothAt, supportedMetric,
} from "./adsAnalyticsModel";
import type { AdsAccount, AnalyticsEntity, AnalyticsReport, DailyPoint, MetricKey } from "./adsAnalyticsModel";
import "./adsAnalytics.css";

type SavedView = {
  search: string; sort: MetricKey; ascending: boolean; pageSize: number; page: number; compare: boolean; columnPreset: string;
};
const DEFAULT_VIEW: SavedView = { search: "", sort: "spend", ascending: false, pageSize: 20, page: 1, compare: false, columnPreset: "core" };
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

function readSavedView(): SavedView {
  try {
    const value: unknown = JSON.parse(localStorage.getItem("ads-analytics-view") || "{}");
    if (!value || typeof value !== "object") return DEFAULT_VIEW;
    const saved = value as Partial<SavedView>;
    return {
      search: typeof saved.search === "string" ? saved.search : "",
      sort: saved.sort && validMetric(saved.sort) ? saved.sort : "spend",
      ascending: Boolean(saved.ascending),
      pageSize: [20, 50, 100].includes(Number(saved.pageSize)) ? Number(saved.pageSize) : 20,
      page: Math.max(1, Number(saved.page) || 1),
      compare: Boolean(saved.compare),
      columnPreset: saved.columnPreset && saved.columnPreset in columnPresets ? saved.columnPreset : "core",
    };
  } catch { return DEFAULT_VIEW; }
}

function parseLocation(): {
  accountKey: string; dateFrom: string; dateTo: string; scopeKey: string; version: number | null;
  view: "groups" | "items"; range: number; smooth: number; metrics: MetricKey[];
} {
  const params = new URLSearchParams(window.location.search);
  const rawVersion = Number(params.get("version"));
  const requestedRange = Number(params.get("range"));
  const range = Number.isSafeInteger(requestedRange) && requestedRange >= 1 && requestedRange <= 90 ? requestedRange : 14;
  const to = params.get("date_to") || addDays(siteToday(), -1);
  const from = params.get("date_from") || addDays(to, 1 - range);
  return {
    accountKey: params.get("account_key") || "", dateFrom: from, dateTo: to, scopeKey: params.get("scope_key") || "store",
    version: Number.isSafeInteger(rawVersion) && rawVersion >= 1 ? rawVersion : null,
    view: params.get("view") === "items" ? "items" : "groups",
    range,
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
  if (!entity || entity.level === "store") return entity?.name === "Tienda Norte" ? entity.name : "店铺广告表现";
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

function MetricChart({
  daily, metrics, smooth, dateFrom, dateTo, onInspect,
}: { daily: DailyPoint[]; metrics: MetricKey[]; smooth: number; dateFrom: string; dateTo: string; onInspect: (date: string, values: Partial<Record<MetricKey, number | null>>) => void }) {
  const chartDays = useMemo(() => {
    if (!daily.length) return [];
    const map = new Map(daily.map((point) => [point.date, point.metrics]));
    const first = addDays(dateFrom, -(smooth - 1));
    return datesBetween(first, dateTo).map((date) => ({ date, metrics: map.get(date) ?? null }));
  }, [daily, smooth, dateFrom, dateTo]);
  const groups = useMemo(() => {
    const result: { key: string; title: string; unit: string; metrics: MetricKey[] }[] = [];
    for (const key of metrics) {
      const definition = metricDefinitions[key];
      const groupKey = definition.unit === "CLP" ? "money" : key;
      const found = result.find((group) => group.key === groupKey);
      if (found) found.metrics.push(key);
      else result.push({ key: groupKey, title: definition.unit === "CLP" ? "金额" : definition.label, unit: definition.unit, metrics: [key] });
    }
    return result;
  }, [metrics]);

  if (!metrics.length) return <div className="ads-empty">请选择至少一个指标以显示趋势。</div>;
  if (!chartDays.length) return <div className="ads-empty">当前范围还没有可绘制的每日数据。</div>;

  return <div className="ads-chart-grid">
    {groups.map((group) => {
      const width = 680;
      const height = 180;
      const left = 52;
      const right = 12;
      const top = 16;
      const bottom = 28;
      const plotWidth = width - left - right;
      const plotHeight = height - top - bottom;
      const visibleStart = smooth - 1;
      const visible = chartDays.slice(visibleStart);
      const series = group.metrics.map((key) => ({
        key,
        values: visible.map((_day, index) => smoothAt(chartDays, visibleStart + index, key, smooth)),
      }));
      const all = series.flatMap((item) => item.values).filter((value): value is number => value !== null && Number.isFinite(value));
      const max = Math.max(1, ...all) * 1.12;
      const xAt = (index: number) => left + (visible.length <= 1 ? 0 : index * plotWidth / (visible.length - 1));
      const yAt = (value: number) => top + plotHeight - value / max * plotHeight;
      const ticks = Array.from({ length: Math.min(6, visible.length) }, (_, index) => Math.round(index * (visible.length - 1) / Math.max(1, Math.min(6, visible.length) - 1)));
      return <section className={`ads-chart-card ${group.unit === "CLP" ? "ads-chart-money" : ""}`} key={group.key} aria-label={`${group.title}趋势图`}>
        <header><strong>{group.metrics.map((key) => metricDefinitions[key].label).join(" + ")}</strong><span>{group.unit}{group.key === "share" ? " · 日均份额" : ""}</span></header>
        <svg viewBox={`0 0 ${width} ${height}`} role="group" aria-label={`${group.metrics.map((key) => metricDefinitions[key].label).join("、")}趋势图`}>
          {[0, 1, 2, 3].map((tick) => <g key={tick}><line x1={left} x2={width - right} y1={top + tick * plotHeight / 3} y2={top + tick * plotHeight / 3} className="ads-gridline" /><text x={left - 7} y={top + tick * plotHeight / 3 + 4} textAnchor="end" className="ads-axis-label">{Math.round(max * (1 - tick / 3)).toLocaleString("es-CL")}</text></g>)}
          {ticks.map((index) => <text key={`${visible[index]?.date}-${index}`} x={xAt(index)} y={height - 5} textAnchor={index === 0 ? "start" : index === visible.length - 1 ? "end" : "middle"} className="ads-axis-label">{labelDate(visible[index]?.date || "")}</text>)}
          {series.map(({ key, values }) => {
            const paths: { index: number; value: number }[][] = [];
            let segment: { index: number; value: number }[] = [];
            values.forEach((value, index) => {
              if (value === null || !Number.isFinite(value)) { if (segment.length) paths.push(segment); segment = []; }
              else segment.push({ index, value });
            });
            if (segment.length) paths.push(segment);
            return <g key={key}>
              {paths.map((points, pathIndex) => <polyline key={pathIndex} fill="none" stroke={metricDefinitions[key].color} strokeWidth="2.2" strokeLinejoin="round" strokeLinecap="round" points={points.map(({ index, value }) => `${xAt(index)},${yAt(value)}`).join(" ")} />)}
              {values.map((value, index) => {
                const point = visible[index];
                if (value === null || !Number.isFinite(value) || !point) return null;
                return <circle
                key={`${key}-${index}`} cx={xAt(index)} cy={yAt(value)} r="4" fill={metricDefinitions[key].color} tabIndex={0} role="button"
                aria-label={`${labelDate(point.date)} ${metricDefinitions[key].label} ${formatMetric(value, key)}`}
                onMouseEnter={() => onInspect(point.date, Object.fromEntries(metrics.map((metric) => [metric, smoothAt(chartDays, visibleStart + index, metric, smooth)])))}
                onFocus={() => onInspect(point.date, Object.fromEntries(metrics.map((metric) => [metric, smoothAt(chartDays, visibleStart + index, metric, smooth)])))}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    onInspect(point.date, Object.fromEntries(metrics.map((metric) => [metric, smoothAt(chartDays, visibleStart + index, metric, smooth)])));
                  }
                }}
              />;
              })}
            </g>;
          })}
        </svg>
        <footer>{group.metrics.map((key) => <span key={key}><i style={{ background: metricDefinitions[key].color }} />{metricDefinitions[key].label}</span>)}</footer>
      </section>;
    })}
  </div>;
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
  const [metrics, setMetrics] = useState<MetricKey[]>(initial.metrics.length ? initial.metrics : [...(metricPresets.efficiency || [])]);
  const [savedView, setSavedView] = useState(readSavedView);
  const [report, setReport] = useState<AnalyticsReport | null>(null);
  const [loadingAccounts, setLoadingAccounts] = useState(true);
  const [accountsLoaded, setAccountsLoaded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [dialog, setDialog] = useState<"sync" | "image" | null>(null);
  const [imagePreview, setImagePreview] = useState("");
  const dialogRef = useRef<HTMLElement>(null);
  useModalFocus(Boolean(dialog), dialogRef, () => { setDialog(null); setImagePreview(""); });
  const [inspect, setInspect] = useState<{ date: string; values: Partial<Record<MetricKey, number | null>> } | null>(null);
  const [showDaily, setShowDaily] = useState(false);
  const [snapshotBusy, setSnapshotBusy] = useState(false);
  const [snapshotProgress, setSnapshotProgress] = useState("");
  const snapshotController = useRef<AbortController | null>(null);
  const initialEnqueued = useRef("");
  const activeController = useRef<AbortController | null>(null);
  const previousVersionDuringSwitch = useRef<{ version: number | null } | null>(null);
  const latestSmooth = useRef(initial.smooth);
  const setSmooth = useCallback((value: number) => {
    latestSmooth.current = value;
    setSmoothState(value);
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
    params.set("view", view); params.set("range", String(range)); params.set("smooth", String(smooth)); params.set("metrics", metrics.join(","));
    const next = `${window.location.pathname}?${params.toString()}${window.location.hash}`;
    window.history[push ? "pushState" : "replaceState"](null, "", next);
  }, [accountKey, dateFrom, dateTo, scopeKey, urlVersion, view, range, smooth, metrics, savedView]);

  useEffect(() => { writeUrl(); }, [writeUrl]);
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
        setAccountKey(chosen); setScopeKey("store"); setVersion(null); setReport(null);
      }
      if (!items.length) { setReport(null); setLoading(false); setError(""); }
    }).catch((cause: unknown) => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "广告账号暂时无法载入。");
    }).finally(() => { if (!controller.signal.aborted) setLoadingAccounts(false); });
    return () => controller.abort();
    // Account list is the authority for whether a query-string account is allowed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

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
            if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "首次广告数据读取无法启动。");
          });
        }
      } else if (["QUEUED", "RUNNING"].includes(runStatus)) setNotice("广告数据读取进行中；当前分析数据继续保留。 ");
      else setNotice("");
      if (smoothingNotice) setNotice(smoothingNotice);
    }).catch((cause: unknown) => {
      if (controller.signal.aborted || activeController.current !== controller) return;
      setError(cause instanceof Error ? cause.message : "广告分析暂时无法载入，请稍后重试。");
      if (previousVersionDuringSwitch.current) {
        setVersion(previousVersionDuringSwitch.current.version);
        previousVersionDuringSwitch.current = null;
      }
    }).finally(() => {
      if (!controller.signal.aborted && activeController.current === controller) setLoading(false);
    });
    return () => controller.abort();
    // report omitted to keep polling and refresh updates from retriggering the read.
  }, [accountKey, dateFrom, dateTo, scopeKey, view, version, accounts, loadingAccounts, fallBackToRawIfNeeded]);

  const runStatus = String(report?.sync?.status || "").toUpperCase();
  useEffect(() => {
    if (accountKey && TERMINAL_REFRESH_STATES.has(runStatus)) clearPendingRefreshKey(accountKey, dateFrom, dateTo);
  }, [accountKey, dateFrom, dateTo, runStatus]);
  useEffect(() => {
    if (!["QUEUED", "RUNNING"].includes(runStatus) || !accountKey) return;
    let disposed = false;
    let timer: number;
    let pending: AbortController | null = null;
    const poll = () => {
      activeController.current?.abort();
      const controller = new AbortController();
      activeController.current = controller;
      pending = controller;
      void fetchAnalytics({ accountKey, dateFrom, dateTo, scopeKey, view, version }, controller.signal).then((data) => {
        if (!disposed && !controller.signal.aborted && activeController.current === controller) {
          const smoothingNotice = fallBackToRawIfNeeded(data);
          setReport(data);
          if (version === null && data.version !== null) setVersion(data.version);
          if (smoothingNotice) setNotice(smoothingNotice);
        }
      }).catch((cause: unknown) => {
        if (!disposed && !controller.signal.aborted && activeController.current === controller) setError(cause instanceof Error ? cause.message : "广告同步状态读取失败。");
      }).finally(() => {
        if (!disposed && !controller.signal.aborted) timer = window.setTimeout(poll, 5000);
      });
    };
    timer = window.setTimeout(poll, 5000);
    return () => { disposed = true; window.clearTimeout(timer); pending?.abort(); };
  }, [runStatus, accountKey, dateFrom, dateTo, scopeKey, view, version, fallBackToRawIfNeeded]);

  useEffect(() => {
    const listener = () => {
      const parsed = parseLocation();
      previousVersionDuringSwitch.current = null;
      setLoading(true); setReport(null); setError("");
      setAccountKey(parsed.accountKey || accountKey);
      setDateFrom(parsed.dateFrom || dateFrom); setDateTo(parsed.dateTo || dateTo);
      setScopeKey(parsed.scopeKey); setVersion(parsed.version); setView(parsed.view); setRange(parsed.range); setSmooth(parsed.smooth);
      if (parsed.metrics.length) setMetrics(parsed.metrics);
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
  const visibleRows = useMemo(() => filteredSortedRows(report?.rows || [], savedView.search, savedView.sort, savedView.ascending), [report?.rows, savedView.search, savedView.sort, savedView.ascending]);
  const pages = level === "item" ? 1 : Math.max(1, Math.ceil(visibleRows.length / savedView.pageSize));
  const page = Math.min(savedView.page, pages);
  const pageRows = visibleRows.slice((page - 1) * savedView.pageSize, page * savedView.pageSize);
  const newVersion = report?.latest_version !== null && report?.latest_version !== undefined && report.latest_version !== report.version;
  const accountName = accounts.find((account) => account.channel_account_key === accountKey)?.display_name || accountKey;

  const updateView = (changes: Partial<SavedView>) => setSavedView((current) => ({ ...current, ...changes }));
  const changeAccount = (next: string) => {
    activeController.current?.abort();
    previousVersionDuringSwitch.current = null;
    setLoading(true); setAccountKey(next); setScopeKey("store"); setVersion(null); setReport(null); setError(""); setNotice(""); setView("groups");
  };
  const changeRange = (days: number) => {
    const end = addDays(siteToday(), -1);
    previousVersionDuringSwitch.current = null;
    setLoading(true); setRange(days); setDateTo(end); setDateFrom(addDays(end, 1 - days)); setScopeKey("store"); setVersion(null); setReport(null); setError(""); setSavedView((current) => ({ ...current, page: 1 }));
  };
  const navigateScope = (key: string) => {
    previousVersionDuringSwitch.current = null;
    setLoading(true); setReport(null); setScopeKey(key || "store"); setSavedView((current) => ({ ...current, search: "", page: 1 }));
    window.history.pushState(null, "", window.location.href);
    window.scrollTo({ top: 0, behavior: "instant" });
  };
  const changeExactDate = (key: "from" | "to", value: string) => {
    if (!value) return;
    if (key === "from" && dateTo && value > dateTo) return;
    if (key === "to" && dateFrom && value < dateFrom) return;
    const first = key === "from" ? value : dateFrom;
    const last = key === "to" ? value : dateTo;
    if (datesBetween(first, last).length > 90) { setError("日期范围最多 90 天。请缩短范围后再读取。"); return; }
    previousVersionDuringSwitch.current = null;
    setLoading(true); setDateFrom(first); setDateTo(last); setRange(datesBetween(first, last).length); setVersion(null); setReport(null); setError("");
  };
  const refresh = async () => {
    if (refreshing || !accountKey) return;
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
      setReport((current) => current ? { ...current, sync: queued } : current);
    } catch (cause) { setError(cause instanceof Error ? cause.message : "无法开始广告数据读取。"); }
    finally { setRefreshing(false); }
  };
  const selectLatestVersion = () => {
    const latest = report?.latest_version;
    if (latest === null || latest === undefined) return;
    previousVersionDuringSwitch.current = { version: report?.version ?? null };
    setLoading(true); setVersion(latest); setNotice("");
  };
  const changeObjectView = (next: "groups" | "items") => {
    if (next === view) return;
    previousVersionDuringSwitch.current = null;
    setLoading(true); setReport(null); setView(next); setSavedView((current) => ({ ...current, page: 1 }));
  };
  const copyObjectId = async (id: string) => {
    try { await navigator.clipboard.writeText(id); setNotice(`已复制对象 ID：${id}`); }
    catch { setNotice(`浏览器未允许复制；对象 ID：${id}`); }
  };
  const exportCurrent = async (format: "csv" | "json") => {
    const exportVersion = report?.version;
    if (exportVersion === null || exportVersion === undefined) { setError("当前还没有可导出的数据版本。请先读取数据。"); return; }
    try {
      await exportAnalytics({ accountKey, dateFrom, dateTo, scopeKey, version: exportVersion, view, kind: level === "item" ? "daily" : "table", format, search: savedView.search, sort: savedView.sort, ascending: savedView.ascending });
      setNotice(`当前分析 ${format.toUpperCase()} 已下载；使用版本 ${exportVersion}，每日导出使用原始值。`);
    } catch (cause) { setError(cause instanceof Error ? cause.message : "当前分析导出失败。"); }
  };
  const campaignId = [...breadcrumbs, ...(report?.scope ? [report.scope] : [])].find((item) => item.level === "campaign" && item.id)?.id || undefined;
  const exportRawCsv = async (kind: "campaigns" | "groups" | "items" | "daily") => {
    if (kind !== "campaigns" && !campaignId) return;
    try { await exportLegacyCsv({ accountKey, dateFrom, dateTo, campaignId, kind }); setNotice(`原始 ${kind} CSV 已下载。`); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "原始报表 CSV 导出失败。"); }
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
      downloadSnapshot(snapshot, dateFrom, dateTo); setNotice("完整原始 JSON 已下载；请查看文件内的数据状态和警告。");
    } catch (cause) {
      if ((cause as Error).name === "AbortError") setSnapshotProgress("完整 JSON 导出已取消。");
      else setError(cause instanceof Error ? cause.message : "完整 JSON 导出失败。");
    } finally { setSnapshotBusy(false); snapshotController.current = null; }
  };
  const copyLink = async () => {
    try { await navigator.clipboard.writeText(window.location.href); setNotice("当前广告分析链接已复制，可恢复所选账号、日期、层级、版本和图表设置。"); }
    catch { setNotice("浏览器未允许复制链接；可从地址栏复制当前网址。"); }
  };

  const kpis: MetricKey[] = ["spend", "revenue", "roas", "units", "ctr", "cvr"];
  const renderValue = (total: Record<MetricKey, number | null> | null, key: MetricKey) => formatMetric(total?.[key], key, report?.currency_id || "CLP");
  const dailyTable = periodDays(daily, dateFrom, dateTo);
  const dailyMetrics = supportedMetrics.filter((key) => metrics.includes(key));
  const image = report?.scope?.thumbnail;
  const reportStatus = String(report?.status || "empty").toLowerCase();
  const coverage = report?.coverage;

  const objectTabValues = ["groups", "items"] as const;
  const objectTabs = useTabListKeyboard(objectTabValues, view, changeObjectView, loading);

  return <main id="main" tabIndex={-1} className="ads-analytics-page">
    <header className="ads-page-heading">
      <div><h1>广告表现</h1></div>
      <div className="ads-heading-actions">
        <button type="button" className="ads-button" onClick={() => setDialog("sync")}>数据与同步</button>
        <button type="button" className="ads-button ads-button-primary" disabled={refreshing || loadingAccounts || !accountKey} onClick={() => void refresh()}>{refreshing ? "正在请求…" : "↻ 刷新数据"}</button>
      </div>
    </header>

    <section className="ads-toolbar" aria-label="广告分析筛选">
      <label>店铺<select value={accountKey} disabled={loadingAccounts || accounts.length === 0} onChange={(event) => changeAccount(event.target.value)}>
        {accounts.map((account) => <option value={account.channel_account_key} key={account.channel_account_key}>{account.display_name}</option>)}
        {accounts.length === 0 && <option value="">{loadingAccounts ? "正在载入账号…" : "没有已授权账号"}</option>}
      </select></label>
      <label>统计区间<select value={[7, 14, 30].includes(range) ? range : "custom"} onChange={(event) => event.target.value !== "custom" && changeRange(Number(event.target.value))}><option value={7}>近 7 天</option><option value={14}>近 14 天</option><option value={30}>近 30 天</option>{![7, 14, 30].includes(range) && <option value="custom">自定义 · {range} 天</option>}</select></label>
      <label>开始日期<input type="date" max={dateTo || undefined} value={dateFrom} onChange={(event) => changeExactDate("from", event.target.value)} /></label>
      <label>结束日期<input type="date" min={dateFrom || undefined} value={dateTo} onChange={(event) => changeExactDate("to", event.target.value)} /></label>
      <label className="ads-compare-toggle"><input type="checkbox" checked={savedView.compare} onChange={(event) => updateView({ compare: event.target.checked })} />对比上一周期</label>
      <button type="button" className="ads-button ads-copy-link" onClick={() => void copyLink()}>复制链接</button>
    </section>

    {(error || notice) && <div className={`ads-message ${error ? "ads-message-error" : ""}`} role={error ? "alert" : "status"}>{error || notice}</div>}
    {newVersion && <section className="ads-revision-banner" aria-live="polite"><div><strong>已有新数据版本 {report?.latest_version} 可查看</strong><span>{report?.changes?.length ? `检测到 ${report.changes.length} 项修正。` : ""} 当前分析固定在版本 {report?.version}。</span></div><div><button className="ads-button" type="button" onClick={() => setDialog("sync")}>查看差异</button><button className="ads-button ads-button-primary" type="button" onClick={selectLatestVersion}>更新当前视图</button></div></section>}

    {loadingAccounts && <section className="ads-skeleton" aria-label="正在载入广告账号"><span /><span /><span /><span /></section>}
    {!loadingAccounts && loading && !report && <section className="ads-skeleton" aria-label="正在读取广告分析"><span /><span /><span /><span /></section>}
    {accountsLoaded && !accounts.length && !error && <section className="ads-empty" role="status">当前用户没有已授权的 Mercado Libre 广告账号。</section>}
    {report && <>
      <section className="ads-status-line" aria-live="polite">
        <span className={`ads-status-dot ads-status-${reportStatus}`} />
        <strong>{reportStatus === "ready" ? "数据已就绪" : reportStatus === "partial" ? "数据部分可用" : reportStatus === "empty" ? "暂无已保存数据" : reportStatus === "error" ? "最近读取失败" : "数据状态未知"}</strong>
        <span>覆盖 {coverage?.available_days ?? 0}/{coverage?.expected_days ?? 0} 日</span>
        <span>最近观察 {when(report.observed_at)}</span>
        {loading && <span className="ads-subtle">正在读取…</span>}
      </section>

      <section className="ads-scope-heading">
        {safeImage(image) && ["group", "item"].includes(level) && <div className="ads-scope-image"><button type="button" className="ads-image-button" aria-label={`放大${levelLabel(level)}图片`} onClick={() => { setImagePreview(image); setDialog("image"); }}><img src={image} alt={`${levelLabel(level)}缩略图`} /></button></div>}
        <div className="ads-scope-copy"><div className="ads-breadcrumbs" aria-label="分析层级导航">{breadcrumbs.length > 1 && breadcrumbs.slice(0, -1).map((crumb, index) => <span key={`${crumb.key}-${index}`}>{index > 0 && <i aria-hidden="true">/</i>}<button type="button" onClick={() => navigateScope(crumb.key)}>{objectName(crumb)}</button></span>)}</div>
          <h2>{objectName(report.scope)}</h2><p>{dateFrom} 至 {dateTo} · {report.time_zone || "America/Santiago"} · {report.currency_id || "币种以账号为准"} · {accountName}</p></div>
        <span className="ads-version-chip">数据版本 {report.version ?? "未生成"}</span>
      </section>

      <section className="ads-kpi-grid" aria-label="广告区间指标">
        {kpis.map((key) => {
          const value = currentTotal?.[key] ?? null;
          const prev = previousTotal?.[key] ?? null;
          const change = value === null || prev === null || prev === 0 ? null : (value - prev) / Math.abs(prev) * 100;
          const complete = currentDaily.length > 0 && previousDaily.length === currentDaily.length && currentDaily.every((day) => day.metrics !== null) && previousDaily.every((day) => day.metrics !== null);
          return <article key={key} className="ads-kpi-card"><div><span>{metricDefinitions[key].label}</span></div><strong>{renderValue(currentTotal, key)}</strong>{savedView.compare && <small>{complete && change !== null ? `${change > 0 ? "+" : ""}${change.toFixed(1)}% 上一周期` : "—"}</small>}<p>{metricDefinitions[key].description}</p></article>;
        })}
      </section>
      {savedView.compare && <p className="ads-compare-note">对比值只在当前与上一周期数据完整时计算；“—”表示无法计算。</p>}

      {level === "campaign" && <div className="ads-object-tabs" role="tablist" id={objectTabs.tabListId} aria-label="广告活动对象视图" onKeyDown={objectTabs.onKeyDown}>{objectTabValues.map((key) => <button key={key} type="button" role="tab" id={`ads-object-tab-${key}`} data-tab-value={key} tabIndex={objectTabs.tabIndex(key)} aria-controls="ads-object-panel" aria-selected={view === key} className={view === key ? "active" : ""} onClick={() => changeObjectView(key)}>{key === "groups" ? "官方商品组" : "全部商品"}</button>)}</div>}

      <section className="ads-panel ads-trend-panel">
        <header className="ads-panel-heading"><div><h2>每日趋势</h2><p>按站点日期统计</p></div><label>平滑<select value={smooth} onChange={(event) => setSmooth(Number(event.target.value))}><option value={1}>1 天 · 原始</option><option value={3} disabled={longestRun < 3}>3 天均值{longestRun < 3 ? " · 不足历史" : ""}</option><option value={7} disabled={longestRun < 7}>7 天均值{longestRun < 7 ? " · 不足历史" : ""}</option></select></label></header>
        <div className="ads-preset-row" role="group" aria-label="指标预设">{([ ["efficiency", "投入产出"], ["traffic", "流量转化"], ["competition", "曝光竞争"] ] as const).map(([key, label]) => <button type="button" className={JSON.stringify(metrics) === JSON.stringify(metricPresets[key]) ? "active" : ""} key={key} onClick={() => setMetrics([...metricPresets[key]])}>{label}</button>)}</div>
        <div className="ads-metric-picker" aria-label="选择图表指标">{metricOrder.map((key) => <label key={key} className={!supportedMetric(key, level) ? "disabled" : ""}><input type="checkbox" checked={metrics.includes(key)} disabled={!supportedMetric(key, level)} onChange={(event) => setMetrics(event.target.checked ? [...new Set([...metrics, key])] : metrics.filter((item) => item !== key))} /><i style={{ background: metricDefinitions[key].color }} />{metricDefinitions[key].label}</label>)}</div>
        <p className="ads-capability-note">{level !== "campaign" ? "曝光份额仅在广告活动层由数据源明确提供；不会从子对象推算。" : "份额仅按当前广告对象可用事实显示，不代表整店竞争份额。"}</p>
        <MetricChart daily={daily} metrics={supportedMetrics.filter((key) => metrics.includes(key))} smooth={smooth} dateFrom={dateFrom} dateTo={dateTo} onInspect={(date, values) => setInspect({ date, values })} />
        {inspect && <div className="ads-chart-inspector" role="status"><strong>{labelDate(inspect.date)}</strong><span>{smooth === 1 ? "原始每日值" : `${smooth} 日均值 · 窗口不完整时留白`}</span>{supportedMetrics.filter((key) => metrics.includes(key)).map((key) => <span key={key}><i style={{ background: metricDefinitions[key].color }} />{metricDefinitions[key].label} <b>{formatMetric(inspect.values[key], key, report.currency_id || "CLP")}</b></span>)}</div>}
        <p className="ads-chart-note">覆盖 {coverage?.available_days ?? 0}/{coverage?.expected_days ?? 0} 日。缺失日期会断开曲线且不按 0 计；每日明细与导出保留原始事实。</p>
        <button type="button" className="ads-text-button" aria-expanded={showDaily} onClick={() => setShowDaily((current) => !current)}>{showDaily ? "收起每日明细" : "查看每日明细"}</button>
        {showDaily && <div className="ads-table-scroll ads-daily-detail"><table><thead><tr><th>站点日期</th>{dailyMetrics.map((key) => <th key={key}>{metricDefinitions[key].label}</th>)}</tr></thead><tbody>{dailyTable.map((day) => <tr key={day.date}><th>{labelDate(day.date)}</th>{dailyMetrics.map((key) => <td key={key} className={day.metrics?.[key] === null || day.metrics?.[key] === undefined ? "missing" : ""}>{day.metrics ? formatMetric(day.metrics[key], key, report.currency_id || "CLP") : "数据缺失 · —"}</td>)}</tr>)}</tbody></table></div>}
      </section>

      <section id="ads-object-panel" role={level === "campaign" ? "tabpanel" : "region"} aria-labelledby={level === "campaign" ? `ads-object-tab-${view}` : undefined} aria-label={level === "campaign" ? undefined : "广告对象表现"} tabIndex={0} className="ads-panel ads-object-panel">
        <header className="ads-panel-heading"><div><h2>{level === "item" ? "每日数据" : level === "group" ? "组内商品表现" : "广告对象"}</h2><p>{level === "item" ? "按站点日期列出原始事实；缺失日期保留为空。" : level === "group" ? "点击商品名称查看该商品表现。" : level === "campaign" ? "官方商品组是美客多广告资源中的分组。" : "选择广告活动查看商品组和商品表现。"}</p></div><div className="ads-table-controls"><label>搜索<input type="search" value={savedView.search} placeholder="名称或 ID" onChange={(event) => updateView({ search: event.target.value, page: 1 })} /></label>{level !== "item" && <label>列预设<select value={savedView.columnPreset} onChange={(event) => updateView({ columnPreset: event.target.value })}><option value="core">核心表现</option><option value="traffic">流量转化</option><option value="competition">曝光竞争</option></select></label>}</div></header>
        <div className="ads-table-scroll"><table className="ads-object-table"><thead><tr><th className="ads-identity-col">{level === "item" ? "站点日期" : "广告对象"}</th>{level !== "item" && <th>状态</th>}{(level === "item" ? metricOrder.filter((key) => !["share", "topShare"].includes(key)) : visibleColumns).map((key) => <th key={key} className="ads-number-col"><button type="button" onClick={() => updateView({ sort: key, ascending: savedView.sort === key ? !savedView.ascending : false, page: 1 })}>{metricDefinitions[key].label}{savedView.sort === key ? savedView.ascending ? " ↑" : " ↓" : ""}</button></th>)}</tr></thead>
          <tbody>{level === "item" ? dailyTable.map((day) => <tr key={day.date}><th>{labelDate(day.date)}</th>{metricOrder.filter((key) => !["share", "topShare"].includes(key)).map((key) => <td key={key} className={day.metrics?.[key] === null || day.metrics?.[key] === undefined ? "missing" : ""}>{day.metrics ? formatMetric(day.metrics[key], key, report.currency_id || "CLP") : "数据缺失 · —"}</td>)}</tr>) : pageRows.map((row) => <tr key={`${row.key}-${row.id}`}>
            <th className="ads-identity-col"><div className="ads-object-identity">{safeImage(row.thumbnail) ? <button type="button" className="ads-thumb-button" aria-label={`放大${objectName(row)}图片`} onClick={() => { setImagePreview(row.thumbnail || ""); setDialog("image"); }}><img src={row.thumbnail} alt="" loading="lazy" /></button> : <span className="ads-thumb-placeholder">图</span>}<span><button type="button" className="ads-object-link" onClick={() => navigateScope(row.key)}>{objectName(row)}</button><small>{row.id || "ID 未提供"} {row.id && <button type="button" className="ads-copy-id" aria-label={`复制 ${row.id}`} onClick={() => void copyObjectId(String(row.id))}>复制 ID</button>}</small></span></div></th>
            <td>{row.status || "—"}</td>{visibleColumns.map((key) => <td key={key} className={row.metrics?.[key] === null || row.metrics?.[key] === undefined ? "missing" : ""}>{!supportedMetric(key, row.level) ? <span title="当前层级未提供此指标">不支持</span> : row.metrics?.[key] === null || row.metrics?.[key] === undefined ? <span title="数据源未返回可用值；空值不是 0">—</span> : formatMetric(row.metrics[key], key, report.currency_id || "CLP")}</td>)}
          </tr>)}</tbody></table>{!loading && (level === "item" ? dailyTable.length === 0 : pageRows.length === 0) && <div className="ads-empty">{reportStatus === "empty" ? "尚无已保存的广告分析数据。" : "当前筛选下没有广告对象。"}</div>}</div>
        {level !== "item" && <footer className="ads-pagination"><span>{visibleRows.length} 个对象 · 第 {page}/{pages} 页</span><label>每页<select value={savedView.pageSize} onChange={(event) => updateView({ pageSize: Number(event.target.value), page: 1 })}><option value={20}>20</option><option value={50}>50</option><option value={100}>100</option></select></label><button type="button" className="ads-button" disabled={page <= 1} onClick={() => updateView({ page: page - 1 })}>上一页</button><button type="button" className="ads-button" disabled={page >= pages} onClick={() => updateView({ page: page + 1 })}>下一页</button></footer>}
      </section>

      <section className="ads-panel ads-export-panel"><details><summary>导出与同步</summary><p>当前分析导出使用固定数据版本；平滑设置不会改写导出事实。原始完整导出直接读取原始广告报表，可能与固定分析版本不同。</p><div className="ads-export-actions"><button className="ads-button" type="button" onClick={() => void exportCurrent("csv")}>当前分析 CSV</button><button className="ads-button" type="button" onClick={() => void exportCurrent("json")}>当前分析 JSON</button><button className="ads-button" type="button" disabled={snapshotBusy} onClick={() => void exportRawJson()}>{snapshotBusy ? "正在生成原始 JSON…" : "原始完整 JSON"}</button><button className="ads-button" type="button" hidden={!snapshotBusy} onClick={() => snapshotController.current?.abort()}>取消完整导出</button><button className="ads-button" type="button" onClick={() => void exportRawCsv("campaigns")}>广告活动 CSV</button><button className="ads-button" type="button" disabled={!campaignId} title={!campaignId ? "请先进入具体广告活动" : ""} onClick={() => void exportRawCsv("groups")}>广告组 CSV</button><button className="ads-button" type="button" disabled={!campaignId} title={!campaignId ? "请先进入具体广告活动" : ""} onClick={() => void exportRawCsv("items")}>商品 CSV</button><button className="ads-button" type="button" disabled={!campaignId} title={!campaignId ? "请先进入具体广告活动" : ""} onClick={() => void exportRawCsv("daily")}>每日数据 CSV</button></div>{snapshotProgress && <p role="status">{snapshotProgress}</p>}</details></section>
    </>}

    {dialog === "sync" && <div className="ads-dialog-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setDialog(null); }}><section ref={dialogRef} tabIndex={-1} className="ads-dialog" role="dialog" aria-modal="true" aria-labelledby="ads-sync-title"><header><h2 id="ads-sync-title">数据与同步</h2><button type="button" className="ads-icon-button" aria-label="关闭数据与同步" onClick={() => setDialog(null)}>×</button></header>
      <dl className="ads-definition-list"><div><dt>分析账号</dt><dd>{accountName || "未知"}</dd></div><div><dt>当前数据版本</dt><dd>{report?.version ?? "未知"}</dd></div><div><dt>最新数据版本</dt><dd>{report?.latest_version ?? "未知"}</dd></div><div><dt>站点时区</dt><dd>{report?.time_zone || "America/Santiago"}</dd></div><div><dt>数据覆盖</dt><dd>{coverage?.available_days ?? 0}/{coverage?.expected_days ?? 0} 日</dd></div><div><dt>最近观察</dt><dd>{when(report?.observed_at)}</dd></div><div><dt>读取任务</dt><dd>{report?.sync?.run_id || "暂无任务"}</dd></div><div><dt>任务状态</dt><dd>{report?.sync?.status || "暂无任务"}</dd></div></dl>
      <section className="ads-change-list"><h3>数据修正</h3>{report?.changes?.length ? report.changes.map((change, index) => <article key={`${change.date}-${change.entity_key}-${change.metric}-${index}`}><strong>{change.date} · {change.metric}</strong><span>{formatMetric(change.before, validMetric(change.metric) ? change.metric : "spend", report.currency_id || "CLP")} → {formatMetric(change.after, validMetric(change.metric) ? change.metric : "spend", report.currency_id || "CLP")}</span><small>对象 {change.entity_key}</small></article>) : <p>当前响应没有修正明细。失败读取会保留已有快照。</p>}<p className="ads-subtle">仅显示接口返回的前后值，不推测变化原因。同步完成后需显式更新视图才会切换数据版本。</p><h3>定时复核</h3><p>系统每 12 小时复核最近 7 个完整站点日；首次历史补采独立执行，不进行每周额外全量复核。</p><p>同步状态：{report?.sync?.status || "暂无活动任务"}{report?.sync?.error ? ` · ${report.sync.error}` : ""}</p></section>
      <footer><button type="button" className="ads-button" onClick={() => { setDialog(null); void refresh(); }}>读取当前范围</button><button type="button" className="ads-button" onClick={() => setDialog(null)}>关闭</button></footer></section></div>}
    {dialog === "image" && <div className="ads-dialog-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) { setDialog(null); setImagePreview(""); } }}><section ref={dialogRef} tabIndex={-1} className="ads-image-dialog" role="dialog" aria-modal="true" aria-label="广告对象图片预览"><button type="button" className="ads-icon-button" aria-label="关闭图片预览" onClick={() => { setDialog(null); setImagePreview(""); }}>×</button><img src={imagePreview} alt="广告对象大图" /></section></div>}
  </main>;
}

export default AdsAnalyticsPage;
