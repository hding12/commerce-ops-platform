import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { useModalFocus } from "../../shared/hooks/useModalFocus";
import { useTabListKeyboard } from "../../shared/hooks/useTabListKeyboard";
import { ApiError, apiRequest } from "../../shared/api/client";
import {
  accountEnvelopeSchema, buildQuery, compositeRowKey, detailEnvelopeSchema, mergeSalesRows, pageEnvelopeSchema,
  rowId, salesText, shortDate, statusLabel, itemVariantText,
  type SalesAccount, type SalesFilters, type SalesRow,
} from "./salesDomain";
import "./sales.css";

type View = "fulfillment" | "orders" | "aftersales";
type ListView = "pending" | "orders" | "aftersales";
const SALES_TABS: readonly View[] = ["fulfillment", "orders", "aftersales"];
const viewToList: Record<View, ListView> = { fulfillment: "pending", orders: "orders", aftersales: "aftersales" };
const BUCKETS = ["pending", "awaiting_shipment", "in_transit", "due_soon", "overdue", "attention", "completed", "unknown"] as const;
const bucketLabels: Record<string, string> = { pending: "待处理", awaiting_shipment: "待发货", in_transit: "运输中", due_soon: "即将超时", overdue: "已逾期", attention: "需处理", completed: "已完成", unknown: "未知状态", all: "全部" };
const aftersalesTypes: Record<string, string> = { claim: "售后申请", return: "退货申请", returns: "退货申请", mediations: "投诉 / 争议", ml_case: "平台案件", refund: "退款记录" };
const aftersalesStatuses: Record<string, string> = { opened: "已开启", open: "处理中", pending: "待处理", in_progress: "处理中", closed: "已关闭", resolved: "已解决", refunded: "已退款", partially_refunded: "部分退款", refund_in_process: "退款处理中", cancelled: "已取消", canceled: "已取消" };
const DEFAULT_FILTERS = (): SalesFilters => ({ account_key: "", date_from: "", date_to: "", date_field: "date_created", statuses: "", payment_status: "", logistic_type: "", bucket: "pending", search: "", page: 1, page_size: 50, needs_attention: false });
const validChannel = (value: string | null): string => value === "paris" || value === "mercado_libre" ? value : "";
const positivePage = (value: string | null): number => {
  if (!value || !/^\d+$/.test(value)) return 1;
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : 1;
};
const text = (value: unknown, fallback = "—") => salesText(value, fallback);
const salesStatusLabel = (value: unknown) => {
  const raw = text(value, "状态未知");
  const known: Record<string, string> = { ready_to_print: "待打印", retained: "资金保留", partial: "部分", opened: "已开启", open: "处理中" };
  return known[raw.toLowerCase()] ?? statusLabel(value);
};
const salesEventStatusLabel = (event: Record<string, unknown>) => {
  const status = event.status == null || event.status === "" ? "" : salesStatusLabel(event.status);
  const substatus = event.substatus == null || event.substatus === "" ? "" : salesStatusLabel(event.substatus);
  if (status && substatus) return status === substatus ? status : `${status} · ${substatus}`;
  return status || substatus || "未知状态";
};
const obj = (value: unknown): Record<string, unknown> => value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
const arr = (value: unknown): Record<string, unknown>[] => Array.isArray(value) ? value.map(obj) : [];
function coverageSummary(value: unknown): { text: string; complete: boolean } {
  const entries = Array.isArray(value) ? value.map(obj) : value && typeof value === "object" ? [obj(value)] : [];
  if (!entries.length) return { text: "本地同步覆盖未知，空列表不能确认没有记录", complete: false };
  const details = entries.map((entry) => ({ ...entry, ...obj(entry.coverage) }));
  const timestamps = details.map((entry) => entry.last_success_at).filter((item): item is string => typeof item === "string" && Number.isFinite(Date.parse(item)));
  const latest = timestamps.sort((a, b) => Date.parse(b) - Date.parse(a))[0];
  const hasSnapshot = (entry: Record<string, unknown>) => (typeof entry.last_success_at === "string" && Number.isFinite(Date.parse(entry.last_success_at))) || [entry.status, entry.sync_status, entry.coverage_status].some((status) => ["complete", "succeeded", "success"].includes(String(status)));
  const missing = details.filter((entry) => !hasSnapshot(entry)).length;
  const complete = missing === 0;
  const running = details.filter((entry) => entry.status === "running").length;
  const failed = details.filter((entry) => entry.status === "failed").length;
  const stale = details.filter((entry) => entry.status === "stale").length;
  const partial = details.filter((entry) => entry.status === "partial").length;
  const prefix = missing ? `${missing} 家店铺等待首次同步` : running ? `正在同步 ${running} 家店铺，显示本地快照` : failed ? `${failed} 家店铺同步失败，保留本地快照` : stale ? `${stale} 家店铺快照待更新` : partial ? `${partial} 家店铺待核实，显示本地快照` : `已覆盖 ${entries.length} 家店铺`;
  return { complete, text: `${prefix}${latest ? ` · 最近成功同步：${shortDate(latest)}` : ""}` };
}
const itemRows = (row: SalesRow) => arr(row.item_rows);
const shipmentSelectionKey = (row: SalesRow) => compositeRowKey(row, "pending");
const linkedOrderTimes = (row: SalesRow) => {
  const orders = arr(row.orders);
  const orderIds = Array.isArray(row.order_ids) ? row.order_ids.map(String) : [];
  return orderIds.map((id) => ({ id, date: shortDate(orders.find((order) => String(order.order_id ?? "") === id)?.date_created) }));
};

function viewFromUrl(fallback: View): View {
  const url = new URL(window.location.href);
  const route = url.pathname.match(/^(.*\/sales)(?:\/(orders|aftersales))?\/?$/);
  if (route) {
    if (route[2] === "orders") return "orders";
    if (route[2] === "aftersales") return "aftersales";
    // A bare /sales path is the fulfillment route unless an older link uses
    // the query-only `view` contract.
    const raw = url.searchParams.get("view");
    if (raw === "pending") return "fulfillment";
    if (raw === "all") return "orders";
    if (raw === "aftersales") return "aftersales";
    return "fulfillment";
  }
  const raw = url.searchParams.get("view");
  return raw === "pending" ? "fulfillment" : raw === "all" ? "orders" : raw === "aftersales" ? "aftersales" : fallback;
}
function salesPathFor(pathname: string, nextView: View): string {
  const route = pathname.match(/^(.*\/sales)(?:\/(orders|aftersales))?\/?$/);
  if (!route) return pathname;
  const base = route[1] ?? pathname;
  return nextView === "orders" ? `${base}/orders` : nextView === "aftersales" ? `${base}/aftersales` : base;
}
function syncSalesLocation(nextView: View, method: "push" | "replace") {
  const url = new URL(window.location.href);
  url.pathname = salesPathFor(url.pathname, nextView);
  const remove = nextView === "aftersales"
    ? ["date_field", "payment_status", "logistic_type", "bucket"]
    : nextView === "orders" ? ["bucket"] : ["payment_status", "logistic_type"];
  remove.forEach((key) => url.searchParams.delete(key));
  url.searchParams.delete("page");
  url.searchParams.delete("needs_attention");
  url.searchParams.set("view", nextView === "fulfillment" ? "pending" : nextView === "orders" ? "all" : "aftersales");
  window.history[method === "push" ? "pushState" : "replaceState"]({}, "", `${url.pathname}${url.search}${url.hash}`);
}
function idempotencyKey() {
  if (typeof crypto.randomUUID === "function") return `sales-label-${crypto.randomUUID()}`;
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return `sales-label-${[...bytes].map((x) => x.toString(16).padStart(2, "0")).join("")}`;
}

export interface SalesPageProps { view?: View }

function labelDownloadReason(row: SalesRow): string {
  if (String(row.channel ?? "").toLowerCase().includes("paris")) {
    if (String(row.status ?? "") !== "needs_action") return "仅待处理子订单可下载面单，请先核对状态";
    if (!text(row.suborder_number ?? row.shipment_id, "")) return "子订单编号缺失，请刷新列表后重试";
    if (row.label_downloadable === false) return text(row.label_error, "当前不能下载面单");
    return "";
  }
  const status = String(row.status ?? "").toLowerCase();
  const substatus = String(row.substatus ?? "").toLowerCase();
  const logistics = String(row.logistic_type ?? "").toLowerCase();
  if (status === "pending" && substatus === "buffered") return "等待平台开放发货后可下载面单";
  if (substatus === "dropped_off") return "已投递至网点，无法下载面单";
  if (row.label_downloadable === false) return text(row.label_error, "当前不能下载面单");
  if (status !== "ready_to_ship") return `${salesStatusLabel(status)}，当前不能下载面单`;
  if (!(substatus === "ready_to_print" || substatus === "printed")) return "面单尚未准备好";
  if (String(row.mode ?? "").toLowerCase() !== "me2" || !["drop_off", "xd_drop_off", "cross_docking", "self_service"].includes(logistics)) return "物流方式不支持下载面单";
  return "";
}

export function SalesPage({ view = "fulfillment" }: SalesPageProps) {
  const [activeView, setActiveView] = useState<View>(() => viewFromUrl(view));
  const [accounts, setAccounts] = useState<SalesAccount[]>([]);
  const [channelFilter, setChannelFilter] = useState(() => validChannel(new URL(window.location.href).searchParams.get("channel")));
  const [accountState, setAccountState] = useState<"loading" | "ready" | "error">("loading");
  const [filters, setFilters] = useState<SalesFilters>(() => {
    const params = new URL(window.location.href).searchParams;
    return { ...DEFAULT_FILTERS(), account_key: params.get("account_key") ?? "", search: params.get("search") ?? "", date_from: params.get("date_from") ?? "", date_to: params.get("date_to") ?? "", date_field: params.get("date_field") === "date_closed" ? "date_closed" : "date_created", statuses: params.get("statuses") ?? "", payment_status: params.get("payment_status") ?? "", logistic_type: params.get("logistic_type") ?? "", bucket: BUCKETS.includes(params.get("bucket") as typeof BUCKETS[number]) ? params.get("bucket") as string : "pending", needs_attention: params.get("needs_attention") === "true", page: positivePage(params.get("page")) };
  });
  const [rows, setRows] = useState<SalesRow[]>([]);
  const rowsRef = useRef<SalesRow[]>([]);
  const knownPendingIdsRef = useRef<Set<string> | null>(null);
  const appliedFiltersRef = useRef<SalesFilters>(filters);
  const [total, setTotal] = useState<number | null>(null);
  const [maxPage, setMaxPage] = useState(1);
  const [counts, setCounts] = useState<Record<View, number | null>>({ fulfillment: null, orders: null, aftersales: null });
  const [platformCounts, setPlatformCounts] = useState<Record<string, number | null>>({ mercado_libre: null, paris: null });
  const [countPulse, setCountPulse] = useState(false);
  const [newOrdersAnnouncement, setNewOrdersAnnouncement] = useState("");
  const [deadlineScope, setDeadlineScope] = useState("none");
  const [bucketCounts, setBucketCounts] = useState<Record<string, number | null>>({});
  const [coverage, setCoverage] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [detailByOrder, setDetailByOrder] = useState<Record<string, Record<string, unknown>>>({});
  const [detailBusy, setDetailBusy] = useState("");
  const [selectedShipments, setSelectedShipments] = useState<Set<string>>(new Set());
  const [selectedPicking, setSelectedPicking] = useState<Set<string>>(new Set());
  const [layout, setLayout] = useState<"picking" | "table">(() => new URL(window.location.href).searchParams.get("layout") === "table" ? "table" : "picking");
  const [printPreview, setPrintPreview] = useState(false);
  const [confirmLabels, setConfirmLabels] = useState<SalesRow[] | null>(null);
  const [labelBusy, setLabelBusy] = useState(false);
  const [labelError, setLabelError] = useState("");
  const [labelUnknown, setLabelUnknown] = useState<Set<string>>(new Set());
  const [preparedLabels, setPreparedLabels] = useState<Array<{ name: string; href: string }>>([]);
  const preparedLabelUrls = useRef<string[]>([]);
  const [downloadError, setDownloadError] = useState("");
  const [imagePreview, setImagePreview] = useState<{ url: string; title: string } | null>(null);
  const labelDialogRef = useRef<HTMLElement>(null);
  const printDialogRef = useRef<HTMLElement>(null);
  const imageDialogRef = useRef<HTMLElement>(null);
  useModalFocus(Boolean(confirmLabels), labelDialogRef, () => { if (!labelBusy) setConfirmLabels(null); }, labelBusy);
  useModalFocus(printPreview, printDialogRef, () => setPrintPreview(false));
  useModalFocus(Boolean(imagePreview), imageDialogRef, () => setImagePreview(null));
  useEffect(() => () => preparedLabelUrls.current.forEach((href) => URL.revokeObjectURL(href)), []);
  const listController = useRef<AbortController | null>(null);
  const nextPageRef = useRef(2);
  const maxPageRef = useRef(1);
  const accountController = useRef<AbortController | null>(null);
  const detailControllers = useRef(new Map<string, AbortController>());
  const requestSequence = useRef(0);
  const latestAccountRef = useRef(filters.account_key);
  useLayoutEffect(() => { latestAccountRef.current = filters.account_key; }, [filters.account_key]);
  const roleMeta = document.querySelector<HTMLMetaElement>('meta[name="app-role"]');
  const role = roleMeta?.content.trim().toLowerCase();
  const isAuthorizedRole = Boolean(role && ["editor", "publisher", "admin"].includes(role));
  const pageView = viewToList[activeView];
  const selectedAccount = accounts.find((account) => account.channel_account_key === filters.account_key);

  // A parent may change the selected route without remounting this section.
  // eslint-disable-next-line react-hooks/set-state-in-effect
  useEffect(() => { setActiveView(viewFromUrl(view)); }, [view]);
  useEffect(() => {
    if (!isAuthorizedRole) return;
    const controller = new AbortController(); accountController.current?.abort(); accountController.current = controller;
    void apiRequest("/api/v1/sales/workbench/accounts", { signal: controller.signal, schema: accountEnvelopeSchema }).then((response) => {
      if (controller.signal.aborted) return;
      setAccounts(response.data);
      setAccountState("ready");
      setFilters((current) => {
        const urlKey = new URL(window.location.href).searchParams.get("account_key");
        const account_key = response.data.some((account) => account.channel_account_key === current.account_key) ? current.account_key : response.data.find((account) => account.channel_account_key === urlKey)?.channel_account_key ?? "";
        return { ...current, account_key };
      });
    }).catch((cause: unknown) => { if (!controller.signal.aborted) { setAccountState("error"); setError(message(cause)); } });
    return () => controller.abort();
  }, [isAuthorizedRole]);

  const buildFilters = useCallback((targetPage: number, sourceFilters = filters, targetView = activeView): Record<string, string | number | boolean> => {
    const currentView = viewToList[targetView];
    const account = accounts.find((entry) => entry.channel_account_key === sourceFilters.account_key);
    const common = { account_key: sourceFilters.account_key, channel: account?.channel ?? channelFilter, search: sourceFilters.search.trim(), statuses: sourceFilters.statuses, page: targetPage, page_size: 50, ...(sourceFilters.needs_attention ? { needs_attention: true } : {}) };
    if (currentView === "aftersales") return { ...common, date_from: sourceFilters.date_from, date_to: sourceFilters.date_to };
    return { ...common, date_from: sourceFilters.date_from, date_to: sourceFilters.date_to, date_field: sourceFilters.date_field, logistic_type: sourceFilters.logistic_type, payment_status: currentView === "orders" ? sourceFilters.payment_status : "", ...(currentView === "pending" && !sourceFilters.needs_attention ? { bucket: sourceFilters.bucket } : {}) };
  }, [activeView, filters, accounts, channelFilter]);


  const pulseCount = useCallback(() => { setCountPulse(true); window.setTimeout(() => setCountPulse(false), 650); }, []);
  const loadRows = useCallback(async (targetPage = 1, append = false, override?: { filters?: Partial<SalesFilters>; view?: View; restoreThrough?: boolean; refresh?: boolean }) => {
    if (!isAuthorizedRole) return;
    const sourceFilters = { ...filters, ...override?.filters };
    const requestView = override?.view ?? activeView;
    listController.current?.abort(); const controller = new AbortController(); listController.current = controller;
    const sequence = ++requestSequence.current; const kind = viewToList[requestView];
    const restoreThrough = override?.restoreThrough === true;
    const requestedPage = Number.isSafeInteger(targetPage) && targetPage > 0 ? targetPage : 1;
    setLoading(true); setError(""); if (!override?.refresh) setCounts((current) => ({ ...current, orders: null })); if (!append) { setExpanded(new Set()); setMaxPage(1); if (restoreThrough) { nextPageRef.current = 2; maxPageRef.current = 1; } }
    const endpointView = kind === "pending" ? "shipments" : kind;
    try {
      let pageToLoad = restoreThrough ? 1 : requestedPage;
      let lastPage = pageToLoad;
      let lastTotal = 0;
      let lastPageSize = 50;
      let lastCoverage: unknown = null;
      let restoredRows: SalesRow[] = [];
      let shouldLoadPage = true;
      while (shouldLoadPage) {
        const result = await apiRequest(buildQuery(`/api/v1/sales/workbench`, { ...buildFilters(pageToLoad, sourceFilters, requestView), view: endpointView }), { signal: controller.signal, schema: pageEnvelopeSchema });
        if (controller.signal.aborted || requestSequence.current !== sequence) return;
        if (sourceFilters.account_key && result.data.items.some((row) => row.account_key != null && String(row.account_key) !== sourceFilters.account_key)) throw new Error("响应中的销售账号与当前账号不一致，已停止显示这些记录。");
        restoredRows = mergeSalesRows(restoredRows, result.data.items, kind);
        lastPage = pageToLoad; lastTotal = result.data.total; lastPageSize = result.data.page_size;
        lastCoverage = result.data.coverage ?? null;
        const summary = obj(result.data.summary);
        setDeadlineScope(String(summary.deadline_scope ?? "none"));
        const platformCounts = obj(summary.platform_counts);
        setPlatformCounts({ mercado_libre: typeof platformCounts.mercado_libre === "number" ? platformCounts.mercado_libre : null, paris: typeof platformCounts.paris === "number" ? platformCounts.paris : null });

        setCounts((current) => ({ ...current, fulfillment: typeof summary.pending_orders === "number" ? summary.pending_orders : null, aftersales: null }));
        setBucketCounts({ overdue: typeof summary.overdue_orders === "number" ? summary.overdue_orders : null, pending: typeof summary.pending_orders === "number" ? summary.pending_orders : null, due_soon: typeof summary.due_soon_orders === "number" ? summary.due_soon_orders : null, unknown: typeof summary.unknown_orders === "number" ? summary.unknown_orders : null, awaiting_shipment: null });
        maxPageRef.current = Math.max(1, Math.ceil(lastTotal / lastPageSize));
        setMaxPage(maxPageRef.current);
        shouldLoadPage = restoreThrough && pageToLoad < Math.min(requestedPage, maxPageRef.current);
        if (shouldLoadPage) pageToLoad += 1;
      }
      const mergedRows = append && !override?.refresh ? mergeSalesRows(rowsRef.current, restoredRows, kind) : restoredRows;
      if (kind === "pending") {
        const incoming = new Set(mergedRows.map(shipmentSelectionKey));
        const previous = knownPendingIdsRef.current;
          if (previous === null) { knownPendingIdsRef.current = incoming; if (incoming.size > 0) pulseCount(); }
        else if (override?.refresh) { const added = [...incoming].filter((id) => !previous.has(id)).length; knownPendingIdsRef.current = incoming; if (added > 0) { setNewOrdersAnnouncement("待处理订单有更新"); pulseCount(); } }
        else knownPendingIdsRef.current = new Set([...previous, ...incoming]);
      }
      rowsRef.current = mergedRows;
      setRows(mergedRows);
      appliedFiltersRef.current = { ...sourceFilters, page: lastPage };
      if (kind === "pending") {
        const visibleIds = new Set(mergedRows.map(shipmentSelectionKey));
        const downloadableIds = new Set(mergedRows.filter((row) => !labelDownloadReason(row)).map(shipmentSelectionKey));
        setSelectedPicking((current) => new Set([...current].filter((id) => visibleIds.has(id))));
        setSelectedShipments((current) => new Set([...current].filter((id) => downloadableIds.has(id))));
        setConfirmLabels((current) => current && current.every((row) => downloadableIds.has(shipmentSelectionKey(row))) ? current : null);
      }
      if (kind === "orders") setCounts((current) => ({ ...current, orders: lastTotal }));
      setTotal(lastTotal); setCoverage(lastCoverage);
      nextPageRef.current = lastPage + 1;
      setFilters((current) => ({ ...current, page: lastPage }));
      const url = new URL(window.location.href);
      for (const key of ["account_key", "channel", "search", "date_from", "date_to", "date_field", "statuses", "payment_status", "logistic_type", "bucket", "needs_attention", "page", "view"]) url.searchParams.delete(key);
      const params = buildFilters(lastPage, sourceFilters, requestView);
      Object.entries(params).forEach(([key, value]) => { if (value !== "" && value !== false && !(key === "page" && value === 1) && !(key === "page_size")) url.searchParams.set(key, String(value)); });
      url.pathname = salesPathFor(url.pathname, requestView);
      url.searchParams.set("view", requestView === "fulfillment" ? "pending" : requestView === "orders" ? "all" : "aftersales"); window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
    } catch (cause) { if (!controller.signal.aborted && requestSequence.current === sequence) setError(message(cause)); }
    finally { if (!controller.signal.aborted && requestSequence.current === sequence) setLoading(false); }
  }, [activeView, buildFilters, filters, isAuthorizedRole, pulseCount]);

  useEffect(() => {
    const onPop = () => {
      const params = new URL(window.location.href).searchParams;
      const nextView = viewFromUrl(view);
      setActiveView(nextView);
      setChannelFilter(validChannel(params.get("channel")));
      setLayout(params.get("layout") === "table" ? "table" : "picking");
      const nextFilters: SalesFilters = { ...DEFAULT_FILTERS(), account_key: params.get("account_key") ?? filters.account_key, search: params.get("search") ?? "", date_from: params.get("date_from") ?? "", date_to: params.get("date_to") ?? "", date_field: params.get("date_field") === "date_closed" ? "date_closed" : "date_created", statuses: params.get("statuses") ?? "", payment_status: params.get("payment_status") ?? "", logistic_type: params.get("logistic_type") ?? "", bucket: params.get("bucket") ?? "pending", needs_attention: params.get("needs_attention") === "true", page: positivePage(params.get("page")) };
      setFilters(nextFilters);
      setSelectedShipments(new Set()); setSelectedPicking(new Set());
      void loadRows(nextFilters.page, false, { filters: nextFilters, view: nextView, restoreThrough: true });
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, [view, filters.account_key, loadRows]);

  // Requery only on account/view transitions. Filter edits remain drafts until
  // the user submits the form, so loadRows intentionally uses that render's filters.
  // eslint-disable-next-line react-hooks/set-state-in-effect, react-hooks/exhaustive-deps
  useEffect(() => { if (accountState === "ready" && accounts.length > 0) void loadRows(filters.page, false, { restoreThrough: true }); return () => listController.current?.abort(); }, [accountState, accounts.length, filters.account_key, activeView, channelFilter]);
  const refreshCurrent = useCallback(() => {
    const appliedFilters = { ...appliedFiltersRef.current, account_key: filters.account_key };
    void loadRows(appliedFilters.page, true, { filters: appliedFilters, view: activeView, restoreThrough: true, refresh: true });
  }, [activeView, filters.account_key, loadRows]);
  // Refresh only while the sales page is visible; background tabs do not poll.
  useEffect(() => {
    const timer = window.setInterval(() => { if (document.visibilityState === "visible") refreshCurrent(); }, 60_000);
    return () => window.clearInterval(timer);
  }, [filters.account_key, activeView, refreshCurrent]);

  const pickView = (next: View) => { syncSalesLocation(next, "push"); setActiveView(next); setFilters((current) => ({ ...current, page: 1, needs_attention: false, bucket: "pending" })); setSelectedShipments(new Set()); setSelectedPicking(new Set()); };
  const salesTabs = useTabListKeyboard(SALES_TABS, activeView, pickView);
  const applyQuickFilters = (changes: Partial<SalesFilters>, targetView = activeView) => {
    const next = { ...filters, ...changes, page: 1 };
    setActiveView(targetView); setFilters(next);
    setSelectedShipments(new Set()); setSelectedPicking(new Set());
    void loadRows(1, false, { filters: next, view: targetView });
  };

  const submitFilters = (event: FormEvent) => { event.preventDefault(); setFilters((current) => ({ ...current, page: 1 })); setSelectedShipments(new Set()); setSelectedPicking(new Set()); void loadRows(1); };
  const refresh = refreshCurrent;
  const toggleExpanded = async (row: SalesRow) => {
    const id = rowId(row, pageView); const key = `${pageView}:${compositeRowKey(row, pageView)}`;
    if (expanded.has(key)) { setExpanded((current) => { const next = new Set(current); next.delete(key); return next; }); detailControllers.current.get(key)?.abort(); return; }
    setExpanded((current) => new Set(current).add(key));
    if (pageView !== "orders" || !id) return;
    const controller = new AbortController(); detailControllers.current.set(key, controller); setDetailBusy(key);
    const requestedAccount = String(row.account_key ?? filters.account_key);
    if (detailByOrder[compositeRowKey(row, "orders")]) return;
    try { const detail = await apiRequest(buildQuery(`/api/v1/sales/workbench/orders/${encodeURIComponent(id)}`, { account_key: requestedAccount }), { signal: controller.signal, schema: detailEnvelopeSchema }); if (detail.data.order.account_key != null && String(detail.data.order.account_key) !== requestedAccount) throw new Error("订单详情账号与当前账号不一致，已停止显示。"); if (!controller.signal.aborted && (latestAccountRef.current === requestedAccount || latestAccountRef.current === "") && requestedAccount === String(row.account_key ?? requestedAccount)) setDetailByOrder((current) => ({ ...current, [compositeRowKey(row, "orders")]: detail.data as unknown as Record<string, unknown> })); }
    catch (cause) { if (!controller.signal.aborted) setError(message(cause)); }
    finally { if (!controller.signal.aborted) setDetailBusy(""); }
  };

  const exportCsv = async (kind: "orders" | "items" | "shipments" | "aftersales") => {
    if (!filters.account_key) { setDownloadError("CSV 导出暂需先选择单个店铺，以确保导出范围准确。"); return; }
    if (accounts.some((account) => account.channel_account_key === filters.account_key && String(account.channel ?? "").toLowerCase().includes("paris"))) { setDownloadError("Paris 暂不支持此处的销售 CSV 导出。"); return; } setDownloadError("");
    try { const exportFilters = buildFilters(1); delete exportFilters.page; delete exportFilters.page_size; const response = await fetch(buildQuery("/api/v1/sales/export", { ...exportFilters, kind }), { credentials: "same-origin", cache: "no-store" }); if (!response.ok) throw new Error(await downloadFailure(response, "csv")); const blob = await response.blob(); const href = URL.createObjectURL(blob); const anchor = document.createElement("a"); anchor.href = href; anchor.download = `sales-${kind}.csv`; document.body.append(anchor); anchor.click(); anchor.remove(); window.setTimeout(() => URL.revokeObjectURL(href), 1000); }
    catch (cause) { setDownloadError(message(cause)); }
  };
  const downloadLabels = async () => {
    const targets = confirmLabels; if (!targets?.length || targets.length > 50 || labelBusy) return;
    const groups = new Map<string, SalesRow[]>();
    for (const row of targets) {
      const key = text(row.account_key, "");
      const paris = String(row.channel ?? "").toLowerCase().includes("paris");
      if (!key || !(paris ? text(row.suborder_number ?? row.shipment_id, "") : text(row.shipment_id, "")) || labelDownloadReason(row)) { setLabelError("包裹信息或状态不完整，请刷新列表后重新选择。"); return; }
      const groupKey = `${String(row.channel ?? "mercado_libre").toLowerCase()}::${key}`;
      groups.set(groupKey, [...(groups.get(groupKey) ?? []), row]);
    }
    setLabelBusy(true); setLabelError("");
    let remaining = [...targets];
    const errors: string[] = [];
    for (const [groupKey, group] of groups) {
      const accountKey = text(group[0]?.account_key, "");
      const paris = String(group[0]?.channel ?? "").toLowerCase().includes("paris");
      const ids = [...new Set(group.map((row) => text(paris ? row.suborder_number ?? row.shipment_id : row.shipment_id, "")))];
      try {
        const response = await fetch(paris ? "/api/v1/sales/workbench/labels/paris" : "/api/v1/sales/labels", { method: "POST", credentials: "same-origin", cache: "no-store", headers: { "Content-Type": "application/json", "X-CSRF-Token": document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content ?? "", "Idempotency-Key": idempotencyKey() }, body: JSON.stringify(paris ? { account_key: accountKey, suborder_numbers: ids } : { account_key: accountKey, shipment_ids: ids }) });
        if (!response.ok) {
          let reason = "";
          try {
            const payload = await response.clone().json() as Record<string, unknown>;
            const details = obj(obj(payload.error).details);
            const detail = obj(payload.detail);
            reason = String(details.reason ?? obj(detail).reason ?? "");
          } catch { /* status and fetch error still inform retry protection */ }
          if (paris && (response.status >= 409 || ["label_download_unknown", "invalid_label_response"].includes(reason)))
            setLabelUnknown((current) => new Set(current).add(groupKey));
          throw new Error(`${text(group[0]?.account_display_name, accountKey)}：${await downloadFailure(response, "labels")}`);
        }
        const blob = await response.blob(); const href = URL.createObjectURL(blob); const name = `sales-shipping-labels-${accountKey}.${paris ? "zip" : "pdf"}`;
        preparedLabelUrls.current.push(href);
        setPreparedLabels((current) => {
          const next = [...current, { name, href }];
          for (const old of next.slice(0, Math.max(0, next.length - 10))) {
            preparedLabelUrls.current = preparedLabelUrls.current.filter((value) => value !== old.href);
            URL.revokeObjectURL(old.href);
          }
          return next.slice(-10);
        });
        const anchor = document.createElement("a"); anchor.href = href; anchor.download = name; document.body.append(anchor); anchor.click(); anchor.remove();
        remaining = remaining.filter((row) => `${String(row.channel ?? "mercado_libre").toLowerCase()}::${row.account_key}` !== groupKey);
        setConfirmLabels(remaining.length ? remaining : null);
        const completed = new Set(group.map(shipmentSelectionKey));
        setSelectedShipments((current) => new Set([...current].filter((key) => !completed.has(key))));
      } catch (cause) { errors.push(message(cause)); if (paris && cause instanceof TypeError) setLabelUnknown((current) => new Set(current).add(groupKey)); }
    }
    if (errors.length) setLabelError(errors.join("；"));
    setLabelBusy(false);

  };

  const visiblePlatforms = new Set(arr(coverage).map((entry) => String(entry.channel)));
  const coverageState = coverageSummary(coverage);
  const coverageText = coverageState.text;
  const shipmentIds = useMemo(() => rows.filter((row) => !labelDownloadReason(row)).map(shipmentSelectionKey), [rows]);
  const selectedCount = selectedShipments.size;
  const isAfter = activeView === "aftersales";
  const csvUnavailable = !filters.account_key ? "CSV 导出暂需先选择单个 Mercado Libre 店铺" : String(selectedAccount?.channel ?? "").toLowerCase().includes("paris") ? "Paris CSV 导出暂不可用" : "";
  const statusOptions = isAfter ? [...new Set([...rows.map((item) => String(item.status ?? "")), filters.statuses].filter(Boolean))] : ["paid", "confirmed", "payment_in_process", "partially_refunded", "cancelled", "delivered", "unknown"];

  if (!isAuthorizedRole) return <main className="sales-react" id="main" tabIndex={-1}><section className="sales-empty"><strong>当前角色无法查看销售数据</strong><p>销售查询仅对 Editor 及以上角色开放；没有发出销售 API 请求。</p></section></main>;

  return <main className="sales-react" id="main" tabIndex={-1}>
    <header className="sr-head"><div><h1>销售</h1></div><button className="sales-button secondary" type="button" onClick={refresh} disabled={loading}>刷新当前列表</button></header>
    {activeView === "fulfillment" && <section className={`sales-workbench-counts${countPulse ? " is-pulsing" : ""}`} aria-live="polite"><strong>{counts.fulfillment === null ? "待处理：待同步" : `待处理 ${counts.fulfillment} 单`}</strong>{visiblePlatforms.has("mercado_libre") && <span>Mercado Libre {platformCounts.mercado_libre ?? "待同步"}</span>}{visiblePlatforms.has("paris") && <span>Paris {platformCounts.paris ?? "待同步"}</span>}<span>已逾期{deadlineScope === "mercado_libre" ? "（ML）" : ""} {bucketCounts.overdue ?? (deadlineScope === "none" ? "未提供" : "待同步")}</span><span>即将截止{deadlineScope === "mercado_libre" ? "（ML）" : ""} {bucketCounts.due_soon ?? (deadlineScope === "none" ? "未提供" : "待同步")}</span><span>状态待核对 {bucketCounts.unknown ?? "待同步"}</span></section>}<span className="sr-only" aria-live="polite">{newOrdersAnnouncement}</span>
    {(accountState !== "ready" || accounts.length > 0) && <section className={`sales-sync ${error ? "is-error" : ""} ${!error && !loading ? "is-compact" : ""}`} aria-live="polite" aria-busy={loading}><span className="sync-dot"/><div><strong>{error ? "销售数据暂时无法读取" : loading ? "正在读取销售数据…" : "销售快照状态"}</strong><p>{error || coverageText}</p></div>{error && <button className="sales-button secondary" type="button" onClick={refresh}>重试读取</button>}</section>}
    {accountState === "ready" && accounts.length === 0 && <section className="sales-empty" role="status"><strong>没有可访问的销售账号</strong><p>请由管理员授予账号访问权限后再查看销售记录。</p></section>}
    <form className="sales-filters" onSubmit={submitFilters}>
      <label>平台<select aria-label="平台" value={channelFilter} onChange={(event) => { setChannelFilter(event.target.value); setFilters((current) => ({ ...current, account_key: "", page: 1 })); setSelectedShipments(new Set()); setSelectedPicking(new Set()); }}><option value="">全部平台</option><option value="mercado_libre">Mercado Libre</option><option value="paris">Paris</option></select></label>
      <label className="account">销售账号<select aria-label="销售账号" value={filters.account_key} disabled={!accounts.length} onChange={(event) => { setFilters((current) => ({ ...current, account_key: event.target.value, page: 1 })); setSelectedShipments(new Set()); setSelectedPicking(new Set()); setCounts({ fulfillment: null, orders: null, aftersales: null }); setBucketCounts({}); setDetailByOrder({}); detailControllers.current.forEach((controller) => controller.abort()); }}><option value="">{accounts.length ? "全部店铺" : accountState === "loading" ? "正在载入可访问账号…" : accountState === "error" ? "销售账号读取失败" : "没有可访问的销售账号"}</option>{accounts.filter((account) => !channelFilter || String(account.channel ?? "").toLowerCase().includes(channelFilter === "paris" ? "paris" : "mercado")).map((account) => <option key={account.channel_account_key} value={account.channel_account_key}>{account.display_name || account.channel_account_key}</option>)}</select></label>
      <label className="search">搜索订单 / 商品<input aria-label="搜索订单 / 商品" type="search" maxLength={128} autoComplete="off" placeholder="订单号、SKU 或商品名称" value={filters.search} onChange={(event) => setFilters((current) => ({ ...current, search: event.target.value }))}/></label>
      <details className="sales-more-filters"><summary>更多筛选</summary><div className="sales-more-filters-grid">
        <label>日期范围<span className="sales-date-range"><input type="date" aria-label="开始日期" value={filters.date_from} onChange={(event) => setFilters((current) => ({ ...current, date_from: event.target.value }))}/><span>至</span><input type="date" aria-label="结束日期" value={filters.date_to} onChange={(event) => setFilters((current) => ({ ...current, date_to: event.target.value }))}/></span></label>
        {!isAfter && <label>日期依据<select value={filters.date_field} onChange={(event) => setFilters((current) => ({ ...current, date_field: event.target.value }))}><option value="date_created">下单时间</option><option value="date_closed">关闭时间</option></select></label>}
        <label>{isAfter ? "售后状态" : "订单状态"}<select value={filters.statuses} onChange={(event) => setFilters((current) => ({ ...current, statuses: event.target.value }))}><option value="">全部状态</option>{statusOptions.map((value) => <option key={value} value={value}>{isAfter ? aftersalesStatuses[value] || salesStatusLabel(value) : salesStatusLabel(value)}</option>)}</select></label>
        {activeView === "orders" && <label>付款状态<select value={filters.payment_status} onChange={(event) => setFilters((current) => ({ ...current, payment_status: event.target.value }))}><option value="">全部付款状态</option>{["approved", "pending", "in_process", "rejected", "refunded"].map((value) => <option key={value} value={value}>{salesStatusLabel(value)}</option>)}</select></label>}
        {!isAfter && <label>物流方式<select value={filters.logistic_type} onChange={(event) => setFilters((current) => ({ ...current, logistic_type: event.target.value }))}><option value="">全部物流方式</option>{["fulfillment", "drop_off", "cross_docking", "self_service", "custom"].map((value) => <option key={value} value={value}>{salesStatusLabel(value)}</option>)}</select></label>}
      </div></details>
      <button className="sales-button primary" type="submit" disabled={loading}>应用筛选</button>
    </form>
    <nav className="sales-tabs" aria-label="销售子模块" role="tablist" id={salesTabs.tabListId} onKeyDown={salesTabs.onKeyDown}>{SALES_TABS.map((key) => <div className="sales-tab-group" key={key}><button type="button" role="tab" id={`sales-tab-${key}`} data-tab-value={key} tabIndex={salesTabs.tabIndex(key)} aria-controls={`sales-panel-${key}`} aria-selected={activeView === key} className={activeView === key ? "active" : ""} onClick={() => pickView(key)}>{key === "fulfillment" ? "配货与物流" : key === "orders" ? "全部订单" : "售后"}</button>{counts[key] != null && <span className="sales-count-button" aria-label={key === "orders" ? "当前订单查询结果数量" : "当前待处理订单数量"} title={key === "orders" ? "当前订单查询结果数量" : "当前待处理订单数量"}>{counts[key]}</span>}</div>)}<span className="tab-spacer"/>{(isAfter ? ["aftersales"] : ["orders", "items", "shipments"] as const).map((kind) => <button className="sales-button secondary" type="button" key={kind} title={csvUnavailable} onClick={() => void exportCsv(kind as "orders" | "items" | "shipments" | "aftersales")} disabled={Boolean(csvUnavailable)}>{kind === "aftersales" ? "售后 CSV" : kind === "items" ? "商品行 CSV" : kind === "shipments" ? "发货 CSV" : "订单 CSV"}</button>)}</nav>
    {downloadError && <p className="sales-error" role="alert">{downloadError}</p>}
    {preparedLabels.length > 0 && <section className="sales-note" aria-label="已准备的面单文件"><strong>文件已准备好，可保存到设备</strong>{preparedLabels.map((file) => <p key={file.href}><a href={file.href} download={file.name}>{file.name}</a></p>)}</section>}
    {activeView === "fulfillment" && <section className="sales-panel" id="sales-panel-fulfillment" role="tabpanel" aria-labelledby="sales-tab-fulfillment" tabIndex={0}><div className="panel-head"><div><h2>配货与物流</h2><p>按包裹展示商品与履约信息。配货选择仅用于本页查看和打印，不会更新库存或履约状态。</p></div><div className="sales-actions"><button className="sales-button secondary" type="button" disabled={!selectedPicking.size} onClick={() => setPrintPreview(true)}>打印配货单 <span>{selectedPicking.size}</span></button><button className="sales-button secondary" type="button" disabled={!selectedCount || selectedCount > 50} onClick={() => { setLabelError(""); setConfirmLabels(rows.filter((row) => selectedShipments.has(shipmentSelectionKey(row)))); }}>下载已选择运单 <span>{selectedCount}</span></button></div></div>
      <div className="sales-buckets" role="group" aria-label="发货进度">{BUCKETS.map((bucket) => <button type="button" className={filters.bucket === bucket ? "active" : ""} key={bucket} onClick={() => { applyQuickFilters({ bucket, needs_attention: false }); setSelectedShipments(new Set()); }}><span>{bucketLabels[bucket]}</span>{bucketCounts[bucket] != null && <strong>{bucketCounts[bucket]}</strong>}</button>)}</div>
      <div className="sales-layout-switch" role="group" aria-label="待处理显示方式"><span>显示方式</span><button type="button" aria-pressed={layout === "picking"} className={layout === "picking" ? "active" : ""} onClick={() => { setLayout("picking"); const url = new URL(window.location.href); url.searchParams.set("layout", "picking"); window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`); }}>配货视图</button><button type="button" aria-pressed={layout === "table"} className={layout === "table" ? "active" : ""} onClick={() => { setLayout("table"); const url = new URL(window.location.href); url.searchParams.set("layout", "table"); window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`); }}>表格视图</button></div>
      {filters.needs_attention && <p className="sales-note">当前仅显示需处理包裹。<button type="button" onClick={() => applyQuickFilters({ needs_attention: false })}>清除筛选</button></p>}
      {layout === "table" ? <SalesTable view="pending" rows={rows} expanded={expanded} onToggle={toggleExpanded} details={detailByOrder} detailBusy={detailBusy} onImage={setImagePreview} onLabel={(row) => { setLabelError(""); setConfirmLabels([row]); }} selectedShipments={selectedShipments} onSelectShipment={(id, checked) => setSelectedShipments((current) => { const next = new Set(current); if (checked) next.add(id); else next.delete(id); return next; })} onSelectAll={(checked) => setSelectedShipments(checked ? new Set(shipmentIds) : new Set())} onSelectPicking={(id, checked) => setSelectedPicking((current) => { const next = new Set(current); if (checked) next.add(id); else next.delete(id); return next; })} selectedPicking={selectedPicking}/> : <div className="sales-picking-list">{rows.map((row, index) => { const id = rowId(row, "pending"); const labelReason = labelDownloadReason(row); return <article key={shipmentSelectionKey(row) || String(index)} className="sales-picking-card"><div className="picking-card-head"><div><strong>{id ? `包裹 ${id}` : "包裹编号待同步"}</strong><small className="sales-origin">{row.channel === "paris" ? "Paris" : row.channel === "mercado_libre" ? "Mercado Libre" : salesText(row.channel, "平台未知")} · {salesText(row.account_display_name || row.account_key, "店铺未知")}</small><small>订单 {(Array.isArray(row.order_ids) ? row.order_ids : []).join("、") || "待同步"} · {itemRows(row).length} 个商品行 · {itemRows(row).reduce((sum, item) => sum + (Number.isFinite(Number(item.quantity)) ? Number(item.quantity) : 0), 0)} 件商品</small></div><span className="sales-status">{salesStatusLabel(row.logistics_stage || row.substatus || row.status)}</span></div><p>下单时间：{linkedOrderTimes(row).map(({ id: orderId, date }) => `订单 ${orderId} ${date}`).join(" · ") || "时间待同步"}</p><p>{dispatchSummary(row)}</p><div className="sales-picking-items"><ItemDetails items={itemRows(row)} onImage={setImagePreview}/></div><div className="sales-picking-actions"><label><input type="checkbox" checked={selectedPicking.has(shipmentSelectionKey(row))} disabled={!id} onChange={(event) => setSelectedPicking((current) => { const next = new Set(current); if (event.target.checked) next.add(shipmentSelectionKey(row)); else next.delete(shipmentSelectionKey(row)); return next; })}/> 选择配货打印</label><label title={labelReason}><input type="checkbox" checked={selectedShipments.has(shipmentSelectionKey(row))} disabled={!id || Boolean(labelReason)} onChange={(event) => setSelectedShipments((current) => { const next = new Set(current); if (event.target.checked) next.add(shipmentSelectionKey(row)); else next.delete(shipmentSelectionKey(row)); return next; })}/> 选择运单{labelReason ? ` · ${labelReason}` : ""}</label><button className="sales-button secondary" type="button" disabled={!id || Boolean(labelReason)} title={labelReason} onClick={() => { setLabelError(""); setConfirmLabels([row]); }}>下载此包裹面单</button></div>{(row.contents_status === "mismatch" || row.contents_status === "unavailable" || row.contents_status === "unverified") && <p className="sales-note">商品清单核对：{row.contents_status === "mismatch" ? "平台清单与本地信息不一致" : "清单尚未完整核对；配货打印不代表已核对或已配齐"}</p>}</article>; })}</div>}
    </section>}
    {activeView === "orders" && <section className="sales-panel" id="sales-panel-orders" role="tabpanel" aria-labelledby="sales-tab-orders" tabIndex={0}><div className="panel-head"><div><h2>全部订单</h2><p>每行一笔订单；展开后读取订单详情、商品、物流与时间线。</p></div></div>{filters.needs_attention && <p className="sales-note">当前仅显示需处理订单。<button type="button" onClick={() => applyQuickFilters({ needs_attention: false })}>清除筛选</button></p>}<SalesTable view="orders" rows={rows} expanded={expanded} onToggle={toggleExpanded} details={detailByOrder} detailBusy={detailBusy} onImage={setImagePreview} onLabel={(row) => { setLabelError(""); setConfirmLabels([row]); }}/></section>}
    {activeView === "aftersales" && <section className="sales-panel" id="sales-panel-aftersales" role="tabpanel" aria-labelledby="sales-tab-aftersales" tabIndex={0}><div className="panel-head"><div><h2>售后记录</h2><p>查看平台返回的投诉、退货与退款事实，不提供退款、取消、回复或回库操作。</p></div></div>{filters.needs_attention && <p className="sales-note">当前仅显示需处理记录。<button type="button" onClick={() => applyQuickFilters({ needs_attention: false })}>清除筛选</button></p>}<SalesTable view="aftersales" rows={rows} expanded={expanded} onToggle={toggleExpanded} details={detailByOrder} detailBusy={detailBusy} onImage={setImagePreview} onLabel={(row) => { setLabelError(""); setConfirmLabels([row]); }}/></section>}
    <div className="sales-pagination"><span>{total === null ? "数量暂不可确认" : `共 ${total} 条 · 当前已显示 ${rows.length} 条`}</span>{total !== null && rows.length < total && filters.page < maxPage && <button className="sales-button secondary" type="button" disabled={loading} onClick={() => void loadRows(nextPageRef.current, true, { filters: appliedFiltersRef.current })}>加载更多</button>}</div>
    {!error && !loading && !rows.length && accounts.length > 0 && <section className="sales-empty"><strong>{coverageState.complete ? "没有符合条件的结果" : "等待首次同步"}</strong><p>{coverageState.complete ? "调整筛选条件后重试；当前列表不代表未同步数据。" : "本地销售快照尚未完整，空列表不代表没有订单或售后。"}</p></section>}
    {confirmLabels && <div className="sales-dialog-backdrop"><section role="dialog" aria-modal="true" aria-labelledby="sales-label-title" className="sales-dialog" tabIndex={-1} ref={labelDialogRef}><h2 id="sales-label-title">确认下载运单</h2><p>已选 {confirmLabels.length} 个包裹，按店铺下载 Mercado Libre PDF 或 Paris ZIP。服务会再次核对本地关联与状态。</p>{[...new Set(confirmLabels.map((row) => text(row.account_key)))].map((key) => <p key={key}>{accounts.find((account) => account.channel_account_key === key)?.display_name || key}：{confirmLabels.filter((row) => row.account_key === key).map((row) => text(row.suborder_number ?? row.shipment_id)).join("、")}</p>)}{labelError && <p role="alert" className="sales-error">{labelError}</p>}{[...labelUnknown].map((group) => <p role="alert" className="sales-error" key={group}>{group.split("::").at(-1)} 的 Paris 请求结果未知，请先核对平台状态；本页已阻止再次请求该店铺。</p>)}<div className="sales-actions"><button className="sales-button secondary" type="button" disabled={labelBusy} onClick={() => setConfirmLabels(null)}>取消</button><button className="sales-button primary" type="button" disabled={labelBusy || confirmLabels.some((row) => labelUnknown.has(`${String(row.channel ?? "mercado_libre").toLowerCase()}::${row.account_key}`))} onClick={() => void downloadLabels()}>{labelBusy ? "正在请求面单…" : "明确确认并下载面单"}</button></div></section></div>}
    {printPreview && <div className="sales-dialog-backdrop print-preview-backdrop"><section role="dialog" aria-modal="true" aria-labelledby="sales-print-title" className="sales-dialog sales-print-preview" tabIndex={-1} ref={printDialogRef}><h2 id="sales-print-title">配货单预览</h2><p>本地打印预览不修改订单、库存或履约状态。已选包裹 {selectedPicking.size} 个。</p><div className="print-cards">{rows.filter((row) => selectedPicking.has(shipmentSelectionKey(row))).map((row) => <article key={shipmentSelectionKey(row)}><h3>包裹 {rowId(row, "pending")}</h3><p>{originLabel(row)}</p><p>订单 {(Array.isArray(row.order_ids) ? row.order_ids : []).join("、")}</p><ItemDetails items={itemRows(row)} onImage={setImagePreview}/>{row.contents_status !== "complete" && <p className="sales-note">清单尚未完整核验，打印内容不代表已核对或配齐。</p>}</article>)}</div><div className="sales-actions"><button className="sales-button secondary" type="button" onClick={() => setPrintPreview(false)}>返回销售</button><button className="sales-button primary" type="button" onClick={() => window.print()}>打印 / 另存为 PDF</button></div></section></div>}
    {imagePreview && <div className="sales-dialog-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) setImagePreview(null); }}><section role="dialog" aria-modal="true" aria-labelledby="sales-image-title" className="sales-dialog sales-image-preview" tabIndex={-1} ref={imageDialogRef}><button type="button" className="sales-image-close" aria-label="关闭图片" onClick={() => setImagePreview(null)}>×</button><h2 id="sales-image-title">{imagePreview.title}</h2><img src={imagePreview.url} alt={`${imagePreview.title}商品图片`} referrerPolicy="no-referrer"/></section></div>}
  </main>;
}

function message(cause: unknown): string {
  if (cause instanceof ApiError) return cause.reason === "account_grant_required" ? "当前账号尚未授权给你查看。" : cause.reason === "sales_sync_incomplete" ? "本地快照仍在同步，稍后可以重试。" : cause.message;
  return cause instanceof Error ? cause.message : "读取失败，请稍后重试。";
}
async function downloadFailure(response: Response, kind: "csv" | "labels"): Promise<string> {
  const payload = await response.json().catch(() => null) as { error?: { details?: { reason?: unknown } } } | null;
  const reason = payload?.error?.details?.reason;
  const shared: Record<string, string> = {
    account_grant_required: "当前账号尚未授权给你查看。",
    sales_sync_incomplete: "本地快照仍在同步，稍后可重试。",
    export_limit: "结果较多，请缩小日期范围或添加筛选后导出。",
    shipment_not_found: "有已选包裹已不在当前快照中，请刷新列表后重试。",
    label_not_ready: "包裹状态已变化，当前不能下载面单；刷新后查看最新状态。",
    write_disabled: "系统当前处于只读维护模式，暂不能下载运单。",
    web_only: "运单仅可从浏览器操作。",
    csrf_expired: "页面已停留较久，请刷新页面后重新选择包裹下载。",
    csrf_invalid: "页面校验已失效，请刷新页面后重试。",
  };
  if (typeof reason === "string" && shared[reason]) return shared[reason];
  return kind === "csv" ? (response.status === 403 ? "当前账号没有权限导出这些记录。" : "CSV 导出失败，请保留筛选后重试。") : (response.status === 403 ? "当前账号无权下载，或页面处于只读状态。" : "面单下载未完成；如请求结果未知，请先核对平台状态再重试。");
}

interface TableProps { view: ListView; rows: SalesRow[]; expanded: Set<string>; onToggle: (row: SalesRow) => void; details: Record<string, Record<string, unknown>>; detailBusy: string; onImage: (image: { url: string; title: string }) => void; onLabel: (row: SalesRow) => void; selectedShipments?: Set<string>; selectedPicking?: Set<string>; onSelectShipment?: (id: string, checked: boolean) => void; onSelectPicking?: (id: string, checked: boolean) => void; onSelectAll?: (checked: boolean) => void }
function SalesTable({ view, rows, expanded, onToggle, details, detailBusy, onImage, onLabel, selectedShipments = new Set(), selectedPicking = new Set(), onSelectShipment, onSelectPicking, onSelectAll }: TableProps) {
  const cols = view === "pending" ? 8 : view === "orders" ? 8 : 7;
  return <div className="sales-table-scroll" tabIndex={0} aria-label="可横向滚动的销售列表"><table className="sales-table"><thead><tr>{view === "pending" && <><th><input type="checkbox" aria-label="选择本页可下载面单的全部包裹" checked={rows.filter((r) => !labelDownloadReason(r)).length > 0 && rows.filter((r) => !labelDownloadReason(r)).every((r) => selectedShipments.has(shipmentSelectionKey(r)))} onChange={(event) => onSelectAll?.(event.target.checked)}/></th><th>配货打印</th></>}<th>详情</th>{(view === "pending" ? ["商品", "订单 / 包裹", "发货状态", "物流", "下单时间 / 预计交寄"] : view === "orders" ? ["商品", "交易组 / 订单", "付款", "订单状态", "物流", "下单时间", "金额"] : ["售后编号 / 订单", "类型 / 阶段", "状态", "原因", "发生时间", "处理期限"]).map((title) => <th key={title}>{title}</th>)}</tr></thead><tbody>{rows.map((row, index) => { const id = rowId(row, view); const key = `${view}:${compositeRowKey(row, view) || index}`; const isOpen = expanded.has(key); return <SalesRowView key={key} row={row} view={view} id={id} open={isOpen} onToggle={() => onToggle(row)} details={details[compositeRowKey(row, view)] ?? details[`${String(row.account_key ?? "")}:${id}`] ?? details[id] ?? null} busy={detailBusy === `${view}:${compositeRowKey(row, view)}`} onImage={onImage} onLabel={onLabel} selected={selectedShipments.has(shipmentSelectionKey(row))} onSelect={(checked) => onSelectShipment?.(shipmentSelectionKey(row), checked)} picked={selectedPicking.has(shipmentSelectionKey(row))} onPick={(checked) => onSelectPicking?.(shipmentSelectionKey(row), checked)}/>; })}{!rows.length && <tr><td colSpan={cols} className="sales-muted">{view === "pending" ? "正在读取配货包裹…" : view === "orders" ? "正在读取订单快照…" : "正在读取售后记录…"}</td></tr>}</tbody></table></div>;
}

function originLabel(row: SalesRow): string { return `${row.channel === "paris" ? "Paris" : row.channel === "mercado_libre" ? "Mercado Libre" : salesText(row.channel, "平台未知")} · ${salesText(row.account_display_name || row.account_key, "店铺未知")}`; }

function SalesRowView({ row, view, id, open, onToggle, details, busy, onImage, onLabel, selected, onSelect, picked, onPick }: { row: SalesRow; view: ListView; id: string; open: boolean; onToggle: () => void; details: Record<string, unknown> | null; busy: boolean; onImage: (image: { url: string; title: string }) => void; onLabel: (row: SalesRow) => void; selected: boolean; onSelect: (checked: boolean) => void; picked: boolean; onPick: (checked: boolean) => void }) {
  const items = itemRows(row); const orders = arr(row.orders); const returns = arr(row.returns); const status = String(row.status ?? "");
  const labelUnavailable = !id || Boolean(labelDownloadReason(row));
  const displayItems = items.slice(0, 3).map((item, i) => <span key={`${item.item_id ?? i}-${item.variation_id ?? ""}`} className="sales-item"><ItemPreview item={item} onImage={onImage}/><strong>{text(item.title || item.item_id, "商品信息待同步")}</strong><span>{itemVariantText(item)}</span><small>{[item.seller_sku && `SKU ${item.seller_sku}`, item.variation_id && `变体 ${item.variation_id}`, item.quantity != null && `数量 ${item.quantity}`].filter(Boolean).join(" · ")}</small></span>);
  return <>
    <tr>
      {view === "pending" && <td><input type="checkbox" aria-label={labelUnavailable ? `包裹 ${id || "未知"} 不能选择下载面单` : `选择包裹 ${id} 的运单`} disabled={labelUnavailable} checked={selected} onChange={(event) => onSelect(event.target.checked)}/></td>}
      {view === "pending" && <td><input type="checkbox" aria-label={`选择包裹 ${id || "未知"} 配货打印`} disabled={!id} checked={picked} onChange={(event) => onPick(event.target.checked)}/></td>}
      <td><button className="sales-expand" type="button" aria-expanded={open} onClick={onToggle}>{open ? "收起" : "展开"}</button><small className="sales-origin">{originLabel(row)}</small></td>
      {view === "pending" && <><td>{displayItems.length ? displayItems : <span className="sales-muted">商品行待同步</span>}</td><td><strong>{row.pack_id ? `交易组 ${text(row.pack_id)}` : `订单 ${(Array.isArray(row.order_ids) ? row.order_ids : []).join("、") || "待同步"}`}</strong><small>包裹号 {id || "—"} · {items.length} 个商品行</small>{view === "pending" && <small>关联订单 {(Array.isArray(row.order_ids) ? row.order_ids : []).join("、") || "待同步"}</small>}<button className="sales-inline-download" type="button" disabled={!id || Boolean(labelDownloadReason(row))} title={labelDownloadReason(row)} onClick={() => onLabel(row)}>下载面单</button></td><td><span className="sales-status">{salesStatusLabel(row.logistics_stage || row.substatus || row.status)}</span><small>{row.needs_attention ? "需处理" : ""}</small></td><td>{salesStatusLabel(row.logistic_type)}</td><td>{linkedOrderTimes(row).map(({ id: orderId, date }) => <small key={orderId}>订单 {orderId} · {date}</small>)}{linkedOrderTimes(row).length === 0 && <small>时间待同步</small>}<small>{dispatchSummary(row)}</small></td></>}
      {view === "orders" && <><td>{displayItems.length ? displayItems : <span className="sales-muted">商品行待同步</span>}</td><td><strong>交易组 {text(row.pack_id || row.order_id)}</strong><small>订单号 {id}</small><small>包裹 {text(row.shipment_id, "尚无关联包裹")}</small></td><td>{salesStatusLabel(arr(row.payments)[0]?.status)}</td><td><span className="sales-status">{salesStatusLabel(row.status)}</span>{row.archive_status === "pending" && <small>详情正在补齐</small>}{row.archive_status === "conflict" && <small>平台数据有差异，正在核对</small>}</td><td>{salesStatusLabel(row.logistic_type)}</td><td>{shortDate(row.date_created)}</td><td>{row.total_amount == null ? "金额未知" : `${text(row.currency_id, "")} ${row.total_amount}`}</td></>}
      {view === "aftersales" && <><td><strong>{row.claim_id ? `售后 ${text(row.claim_id)}` : row.type === "refund" ? "平台退款记录" : `售后 ${text(row.resource_id)}`}</strong><small>关联订单 {(Array.isArray(row.order_ids) ? row.order_ids : []).join("、") || "信息未取得"}</small></td><td>{aftersalesTypes[String(row.type)] ?? text(row.type, "类型未取得")}<small>阶段 {salesStatusLabel(row.stage == null || row.stage === "" ? "未取得" : row.stage)}</small></td><td><span className={`sales-status ${row.urgent ? "urgent" : row.needs_attention ? "attention" : ""}`}>{aftersalesStatuses[status] ?? text(row.status, "状态未取得")}</span><small>{row.urgent ? "紧急，需处理" : row.needs_attention ? "需处理" : row.fetch_status && row.fetch_status !== "complete" ? "资料未完整取得" : ""}</small></td><td><strong>{text(row.title || row.reason_id, "原因未取得")}</strong><small>{text(row.description || row.problem, "")}</small></td><td>{shortDate(row.date_created || row.last_updated)}</td><td>{shortDate(row.due_date)}</td></>}
    </tr>
    {open && <tr className="sales-detail"><td colSpan={view === "pending" ? 8 : view === "orders" ? 8 : 7}><div className="sales-detail-inner">
      {view === "pending" && <><h3>包裹 {id} · 配货核对</h3><p>关联订单：{(Array.isArray(row.order_ids) ? row.order_ids : []).join("、") || "待同步"} · 包裹清单：{String(row.contents_status ?? "未验证")}</p><ItemDetails items={items} onImage={onImage}/>{Array.isArray(row.bundle_picking) && arr(row.bundle_picking).map((line, i) => <p key={i}>固定组合 {text(line.bundle_name)} · {text(line.sold_quantity, "数量待核对")} 套 · {text(line.debit_status, "扣库状态待核对")}</p>)}{row.contents_error && <p role="note">包裹清单核对：{text(row.contents_error)}</p>}</>}
      {view === "orders" && <>
        {busy ? <p>正在读取订单详情…</p> : details ? <>
          <h3>订单详情 {id}</h3>
          <p>{salesStatusLabel(obj(details.order).status || row.status)} · {shortDate(obj(details.order).date_created || row.date_created)}</p>
          <ItemDetails items={arr(obj(details.order).item_rows || row.item_rows)} onImage={onImage}/>
          {details.shipment && <><p>关联包裹 {text(obj(details.shipment).shipment_id, text(row.shipment_id))} · {salesStatusLabel(obj(details.shipment).substatus || obj(details.shipment).status)}</p>{(() => { const shipment = obj(details.shipment); const shipmentId = text(shipment.shipment_id, ""); const reason = labelDownloadReason(shipment); return <button className="sales-inline-download" type="button" disabled={!shipmentId || Boolean(reason)} title={reason} onClick={() => onLabel({ ...shipment, account_key: row.account_key, channel: row.channel })}>下载运单</button>; })()}</>}
          {arr(obj(details.shipment).history).length > 0 && <div><h4>物流状态时间线</h4>{arr(obj(details.shipment).history).map((event, i) => <p key={i}>{shortDate(event.date)} · {salesEventStatusLabel(event)}</p>)}</div>}
          {obj(details.order).inventory_status && <div><h4>销售库存扣账快照</h4><p>状态：{text(obj(obj(details.order).inventory_status).status)} · 已扣 {text(obj(obj(details.order).inventory_status).applied_items, "未知")} 项 · 待处理 {text(obj(obj(details.order).inventory_status).pending_items, "未知")} 项 · 需复核 {text(obj(obj(details.order).inventory_status).review_items, "未知")} 项</p></div>}
        </> : <><h3>订单摘要 {id}</h3><ItemDetails items={items} onImage={onImage}/><p>详情读取失败或尚未取得。重新展开可再次读取。</p></>}
      </>}
      {view === "aftersales" && <><h3>售后详情</h3>{row.description || row.problem ? <p>{text(row.description || row.problem)}</p> : null}<p>处理方：{text(row.action_responsible, "未取得")}{row.fetch_status && row.fetch_status !== "complete" ? " · 资料未完整取得，处理前请到平台核对" : ""}</p>{orders.length ? orders.map((order, index) => <section key={String(order.order_id ?? index)}><h4>关联订单 {text(order.order_id)}</h4><ItemDetails items={arr(order.item_rows)} onImage={onImage}/></section>) : <p>关联订单详情未取得</p>}{returns.map((entry, index) => <section key={String(entry.return_id ?? index)}><h4>退货 {text(entry.return_id)} · {salesStatusLabel(entry.status)}</h4><p>资金状态：{salesStatusLabel(entry.status_money)}</p>{arr(entry.orders).map((line, n) => <p key={n}>订单 {text(line.order_id)} · 商品 {text(line.item_id)} · 变体 {text(line.variation_id)} · 退货数量 {text(line.return_quantity, "未取得")} / {text(line.total_quantity, "未取得")} · {salesStatusLabel(line.context_type === "" || line.context_type == null ? "类型未取得" : line.context_type)}</p>)}{arr(entry.shipments).map((shipment, n) => <p key={n}>退货物流 {text(shipment.shipment_id || shipment.id)} · {salesStatusLabel(shipment.status)}</p>)}</section>)}</>}
    </div></td></tr>}
  </>;
}

function dispatchSummary(row: SalesRow): string {
  if (row.channel !== "paris") return `交寄截止：${shortDate(row.expected_dispatch_date)} · ${salesStatusLabel(row.sla_status)}`;
  // A Paris calendar date is not a UTC timestamp or an exact SLA deadline.
  const date = typeof row.dispatch_date === "string" ? row.dispatch_date : "";
  const display = /^\d{4}-\d{2}-\d{2}$/.test(date) ? date : shortDate(date);
  const reminder = row.sla_status === "due_soon" ? " · 今日应交寄" : row.sla_status === "overdue" ? " · 已过预计交寄日" : "";
  return `预计交寄：${date ? display : "平台未提供"}${reminder}`;
}

function safePicture(value: unknown): string | null {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password) return null;
    // Paris resizer returns HTML 400 to browsers; the same media is available
    // at its static origin. Only normalize this known product-media route.
    const media = url.pathname.match(/^\/unsafe\/adaptive-fit-in\/\d+x\d+(\/prd-cl\/product-medias\/.+)$/);
    if (url.hostname === "cl-cenco-pim-resizer.ecomm.cencosud.com" && !url.port && media?.[1]) {
      url.hostname = "cl-cenco-pim-static.ecomm.cencosud.com";
      url.pathname = media[1];
    }
    return url.href;
  } catch { return null; }
}
function ItemPreview({ item, onImage }: { item: Record<string, unknown>; onImage: (image: { url: string; title: string }) => void }) { const url = safePicture(item.picture_url); const title = text(item.title || item.item_id, "商品图片"); return url ? <button type="button" className="sales-thumb-button" aria-label={`查看${title}图片`} onClick={() => onImage({ url, title })}><img src={url} alt="" loading="lazy" referrerPolicy="no-referrer" onError={(event) => { event.currentTarget.hidden = true; }}/></button> : <span className="sales-thumb-placeholder" aria-label="无可用图片">无图</span>; }
function ItemDetails({ items, onImage }: { items: Record<string, unknown>[]; onImage: (image: { url: string; title: string }) => void }) { return <ul className="sales-item-details">{items.map((item, index) => <li key={`${String(item.item_id ?? index)}-${String(item.variation_id ?? "")}`}><ItemPreview item={item} onImage={onImage}/><strong>{text(item.title || item.item_id, "商品信息待同步")}</strong><span>{itemVariantText(item)}</span><span>{[item.seller_sku && `SKU ${item.seller_sku}`, item.variation_id && `变体 ${item.variation_id}`, item.quantity != null && `数量 ${item.quantity}`, item.unit_price != null && `单价 ${item.unit_price}`].filter(Boolean).join(" · ")}</span></li>)}</ul>; }
