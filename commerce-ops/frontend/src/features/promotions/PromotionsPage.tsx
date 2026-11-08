import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { ApiError, apiRequest } from "../../shared/api/client";
import { useModalFocus } from "../../shared/hooks/useModalFocus";
import { useTabListKeyboard } from "../../shared/hooks/useTabListKeyboard";
import {
  accountsEnvelopeSchema, activityKey, allowedActions, catalogEnvelopeSchema, costCalculationEnvelopeSchema, costEstimatesEnvelopeSchema, displayState, groupActivities, historyEnvelopeSchema,
  isRepairableBlockedPlan, parameterInteger, planEnvelopeSchema, safeThumbnail,
  type ActivityGroup, type CatalogItem, type CostSnapshot, type Plan, type PlanRow, type PromotionAccount,
} from "./promotionsDomain";
import "./promotions.css";

type View = "available" | "joined" | "pending" | "history";
type Action = "join" | "modify" | "exit";
type Parameters = Record<string, string>;
type ActivitySelection = { key: string; action: Action };
const actionLabel: Record<Action, string> = { join: "报名", modify: "修改", exit: "退出" };
const reconcilePlanEnvelopeSchema = planEnvelopeSchema.extend({
  data: planEnvelopeSchema.shape.data.extend({ can_execute: z.boolean().optional() }),
});
const dateFallback = { min_start_date: "", default_start_date: "", default_finish_date: "", max_duration_days: 14 };
const isJoined = (activity: ActivityGroup) => ["started", "pending", "in_progress", "active", "joined"].includes(activity.status.toLowerCase());
const idempotencyKey = (purpose: string) => `${purpose}-${crypto.randomUUID()}`;
const errorText = (error: unknown) => error instanceof ApiError ? error.message : error instanceof Error ? error.message : "请求失败，请刷新核对后再试。";
const clp = (value: unknown) => Number.isFinite(Number(value)) && value !== null && value !== "" ? new Intl.NumberFormat("es-CL", { style: "currency", currency: "CLP", maximumFractionDigits: 0 }).format(Number(value)) : "—";
const displayText = (value: unknown, fallback = "") => typeof value === "string" || typeof value === "number" ? String(value) : fallback;
const dateToken = (value: string) => /^\d{4}-\d{2}-\d{2}$/.test(value) && Number.isFinite(Date.parse(`${value}T00:00:00Z`)) && new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value;
const addDays = (value: string, days: number) => { if (!dateToken(value)) return ""; const date = new Date(`${value}T00:00:00Z`); date.setUTCDate(date.getUTCDate() + days); return date.toISOString().slice(0, 10); };
function dateRangeIssue(start: string, finish: string, minimum: string, maxDays: number): string | null {
  if (!dateToken(start)) return "请选择有效的开始日期。";
  if (!dateToken(finish)) return "请选择有效的结束日期。";
  if (dateToken(minimum) && start < minimum) return `开始日期不能早于智利日期 ${minimum}。`;
  if (finish < start) return "结束日期不能早于开始日期。";
  const lastAllowed = addDays(start, maxDays - 1);
  return finish > lastAllowed ? `活动须按智利日期含首尾不超过 ${maxDays} 天（最晚 ${lastAllowed}）。` : null;
}
const paramDisplay = (row: PlanRow, action: Action) => {
  if (action === "exit") return "退出活动，不提交价格或数量";
  const p = row.parameters;
  const values = [p.deal_price != null ? `活动价 ${clp(p.deal_price)}` : "", p.top_deal_price != null ? `Meli+ ${clp(p.top_deal_price)}` : "", p.stock != null ? `数量 ${String(p.stock)}` : "", p.start_date && p.finish_date ? `智利时间 ${String(p.start_date)} 至 ${String(p.finish_date)}（含首尾）` : ""].filter(Boolean);
  return values.join(" · ") || "接受官方报价 / 活动规则";
};

function costLabel(value: number): string { return `CLP ${new Intl.NumberFormat("es-CL", { maximumFractionDigits: 0 }).format(value)}`; }
function costSummary(snapshots: CostSnapshot[], scenario: "regular" | "promotion"): string {
  const matching = snapshots.filter((snapshot) => snapshot.scenario === scenario);
  if (!matching.length) return "暂无对应场景核算";
  const complete = matching.map((snapshot) => snapshot.totals?.total_clp).filter((value): value is number => Number.isInteger(value) && value! >= 0);
  const known = matching.map((snapshot) => snapshot.totals?.known_subtotal_clp ?? snapshot.cost?.known_subtotal_clp).filter((value): value is number => Number.isInteger(value) && value! >= 0);
  const missing = matching.length - complete.length;
  const costRange = (values: number[]) => values.length === 1 ? costLabel(values[0]!) : `${costLabel(Math.min(...values))}–${costLabel(Math.max(...values))}`;
  const totalText = complete.length ? costRange(complete) : known.length ? `已知成本小计 ${costRange(known)}；总成本未知` : "完整成本未知";
  const prices = [...new Set(matching.map((snapshot) => snapshot.price_clp).filter((value): value is number => Number.isInteger(value)))];
  const priceText = prices.length ? ` · 对应售价 ${costRange(prices)}` : "";
  const stale = matching.some((snapshot) => snapshot.staleness?.status === "stale");
  return `${totalText}${matching.length > 1 ? `（${matching.length} 个 variation）` : ""}${priceText}${missing ? `；${missing} 项成本不完整` : ""}${stale ? "；核算已过期，请重算" : ""}`;
}

function CostEstimateCell({ itemId, title, accountKey, snapshots, price, secondaryPrice, readFailed, loading, onSnapshotsChange }: {
  itemId: string; title: string; accountKey: string; snapshots: CostSnapshot[]; price: number | null; secondaryPrice?: number | null; readFailed: boolean; loading: boolean; onSnapshotsChange: (next: CostSnapshot[]) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const promotionRows = snapshots.filter((snapshot) => snapshot.scenario === "promotion");
  const priceChanged = price !== null && promotionRows.some((snapshot) => snapshot.price_clp !== price);
  const recalculate = async (candidatePrice: number | null) => {
    if (busy || candidatePrice === null || !accountKey) return;
    const itemSnapshots = [...snapshots];
    const variations = [...new Set(itemSnapshots.map((snapshot) => snapshot.subject.variation_id).filter((value): value is string => Boolean(value)))];
    if (!variations.length) variations.push("");
    setBusy(true); setMessage(`正在为${title}按当前活动价核算…`);
    let next = itemSnapshots; let succeeded = 0; let failed = 0;
    for (const variationId of variations) {
      const key = idempotencyKey("promotion-cost");
      try {
        const response = await apiRequest(`/api/costing/accounts/${encodeURIComponent(accountKey)}/calculations`, {
          method: "POST", idempotencyKey: key,
          body: { subject: { kind: "listing", item_id: itemId, ...(variationId ? { variation_id: variationId } : {}) }, inputs: { scenario: "promotion", price_clp: candidatePrice }, idempotency_key: key },
          schema: costCalculationEnvelopeSchema,
        });
        next = next.filter((old) => old.scenario !== "promotion" || String(old.subject.variation_id ?? "") !== String(response.data.subject.variation_id ?? ""));
        next.push(response.data); succeeded += 1;
      } catch { failed += 1; }
    }
    onSnapshotsChange(next);
    setMessage(failed ? `活动价成本部分更新：${succeeded} 项成功，${failed} 项失败。未知费用和失败项仍需核对。` : `活动价成本已更新（${succeeded} 项）。`);
    setBusy(false);
  };
  const detailLines = snapshots.filter((snapshot) => snapshot.scenario === "promotion" || snapshot.scenario === "regular").flatMap((snapshot) => {
    const scenario = snapshot.scenario === "promotion" ? "活动价" : "常规价";
    const items = [
      ...(Array.isArray(snapshot.cost?.components) ? snapshot.cost.components.map((component) => {
        if (!component || typeof component !== "object") return `${scenario}：成本项来源未知`;
        const row = component as Record<string, unknown>;
        const purchase = row.purchase_cost && typeof row.purchase_cost === "object" ? (row.purchase_cost as Record<string, unknown>).amount : row.purchase_cost;
        const units = row.units;
        return `${scenario} · ${String(row.internal_sku ?? "成本项")}：${purchase == null ? "成本未知" : `${String(units ?? "数量未知")} × ${costLabel(Number(purchase))}`}`;
      }) : []),
      ...(["listing", "shipping"] as const).map((name) => {
        const fee = snapshot.fees?.[name];
        if (!fee || typeof fee !== "object") return null;
        const row = fee as Record<string, unknown>; const evidence = row.evidence && typeof row.evidence === "object" ? row.evidence as Record<string, unknown> : {};
        const label = name === "listing" ? "销售佣金（含固定费）" : "运费";
        if (Number.isInteger(row.amount)) return `${scenario} · ${label}：${costLabel(Number(row.amount))}`;
        const reason = evidence.reason === "quote_unavailable" ? "暂缺官方费用报价" : ["missing_dimensions", "missing_weight", "shipping_context_missing", "shipping_context_invalid"].includes(String(evidence.reason)) ? "缺少包装尺寸或物流配置，暂不能报价" : evidence.reason === "shipping_not_seller_paid" ? "当前接口未确认卖家承担费用" : "官方费用未返回";
        return `${scenario} · ${label}：未知（${reason}）`;
      }).filter((line): line is string => line !== null),
      ...(Array.isArray(snapshot.custom_fees) ? snapshot.custom_fees.map((fee) => {
        if (!fee || typeof fee !== "object") return `${scenario} · 自定义费用未知`;
        const row = fee as Record<string, unknown>;
        return `${scenario} · ${String(row.label ?? "自定义费")}：${Number.isInteger(row.amount_clp) ? costLabel(Number(row.amount_clp)) : "未知"}`;
      }) : []),
    ];
    return items;
  });
  return <div className="promotion-cost-estimate">
    <small>常规价成本：{costSummary(snapshots, "regular")}</small>
    <small>活动价成本：{costSummary(snapshots, "promotion")}{priceChanged ? " · 当前售价变化，需重算" : ""}</small>
    {loading && <small role="status">正在读取已保存的成本快照…</small>}
    {readFailed && <small className="promotion-cost-warning">成本快照读取失败；刷新活动可重试。</small>}
    {snapshots.some((snapshot) => snapshot.staleness?.status && !["current", "fresh", "not_stale"].includes(snapshot.staleness.status.toLowerCase())) && <small className="promotion-cost-warning">成本快照已过期或来源变化，请核对后重算。</small>}
    {detailLines.length > 0 && <details><summary>查看成本费用明细</summary><ul>{detailLines.map((line, index) => <li key={`${line}-${index}`}>{line}</li>)}</ul></details>}
    <button type="button" className="promotions-button promotion-cost-recalculate" disabled={busy || price === null} onClick={() => void recalculate(price)}>{busy ? "正在核算…" : "按当前活动价重算成本"}</button>
    {secondaryPrice != null && secondaryPrice !== price && <button type="button" className="promotions-button promotion-cost-recalculate" disabled={busy} onClick={() => void recalculate(secondaryPrice)}>{busy ? "正在核算…" : "按当前 Meli+ 价重算成本"}</button>}
    {message && <small role="status">{message}</small>}
  </div>;
}

export interface PromotionsPageProps { initialView?: View }

export function PromotionsPage({ initialView = "available" }: PromotionsPageProps) {
  const [view, setView] = useState<View>(() => {
    const requested = new URL(window.location.href).searchParams.get("view");
    return requested === "available" || requested === "joined" || requested === "pending" || requested === "history" ? requested : initialView;
  });
  const [accounts, setAccounts] = useState<PromotionAccount[]>([]);
  const [accountLoadState, setAccountLoadState] = useState<"loading" | "ready" | "error">("loading");
  const [accountKey, setAccountKey] = useState("");
  const [items, setItems] = useState<CatalogItem[]>([]);
  const [costEstimates, setCostEstimates] = useState<Record<string, CostSnapshot[]>>({});
  const [costLoadFailures, setCostLoadFailures] = useState<Set<string>>(new Set());
  const [costLoading, setCostLoading] = useState(false);
  const [scanComplete, setScanComplete] = useState(false);
  const [queryBusy, setQueryBusy] = useState(false);
  const [queryProgress, setQueryProgress] = useState("");
  const [dateDefaults, setDateDefaults] = useState(dateFallback);
  const [filter, setFilter] = useState<"all" | "eligible" | "joined">("all");
  const [selection, setSelection] = useState<ActivitySelection | null>(null);
  const [selectedItems, setSelectedItems] = useState<Set<string>>(new Set());
  const [drafts, setDrafts] = useState<Record<string, Parameters>>({});
  const [bulkMode, setBulkMode] = useState("keep");
  const [bulkValue, setBulkValue] = useState("");
  const [bulkStock, setBulkStock] = useState("");
  const [plan, setPlan] = useState<Plan | null>(null);
  const [repairSourcePlan, setRepairSourcePlan] = useState<Plan | null>(null);
  const [repairMissing, setRepairMissing] = useState<string[]>([]);
  const [repairAcknowledged, setRepairAcknowledged] = useState(false);
  const [historyRows, setHistoryRows] = useState<Array<Record<string, unknown>>>([]);
  const [status, setStatus] = useState<{ message: string; tone: "info" | "success" | "warning" | "error" }>({ message: "正在载入可访问的账号…", tone: "info" });
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [busyPlanAction, setBusyPlanAction] = useState(false);
  const [runBusy, setRunBusy] = useState(false);
  const [validation, setValidation] = useState<string[]>([]);
  const catalogController = useRef<AbortController | null>(null);
  const confirmationDialogRef = useRef<HTMLElement | null>(null);
  const accountGeneration = useRef(0);
  const planGeneration = useRef(0);
  const historyGeneration = useRef(0);
  const lastAccountAutoLoad = useRef("");
  const accountRef = useRef(accountKey);
  const planRef = useRef(plan);
  useLayoutEffect(() => { accountRef.current = accountKey; }, [accountKey]);
  useLayoutEffect(() => { planRef.current = plan; }, [plan]);
  useModalFocus(confirmOpen, confirmationDialogRef, () => { if (!busyPlanAction) setConfirmOpen(false); }, busyPlanAction);

  const activeAccount = accounts.find((account) => account.account_key === accountKey) ?? null;
  const activities = useMemo(() => groupActivities(items), [items]);
  const selectedActivity = selection ? activities.find((activity) => activity.key === selection.key) ?? null : null;
  const visibleActivities = activities.filter((activity) => {
    if (view === "available" && isJoined(activity)) return false;
    if (view === "joined" && !isJoined(activity)) return false;
    if (filter === "eligible") return !isJoined(activity) && allowedActions(activity).includes("join");
    if (filter === "joined") return isJoined(activity);
    return true;
  });

  const loadPlan = useCallback(async (planId: string, expectedAccountGeneration = accountGeneration.current) => {
    const generation = ++planGeneration.current;
    try {
      const response = await apiRequest(`/api/promotions/plans/${encodeURIComponent(planId)}`, { schema: planEnvelopeSchema });
      if (generation !== planGeneration.current || expectedAccountGeneration !== accountGeneration.current) return;
      setPlan(response.data);
      setRepairSourcePlan(null); setRepairMissing([]); setRepairAcknowledged(false);
      setAccountKey(response.data.account_key);
      setView("pending");
      const url = new URL(window.location.href); url.searchParams.set("plan", response.data.plan_id); url.searchParams.set("view", "pending"); window.history.replaceState({}, "", url);
      setStatus({ message: "已恢复历史计划。查看不会执行操作；请根据各商品状态选择下一步。", tone: "info" });
    } catch (error) {
      if (generation === planGeneration.current && expectedAccountGeneration === accountGeneration.current) setStatus({ message: `无法恢复计划：${errorText(error)}`, tone: "error" });
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void apiRequest("/api/promotions/accounts", { signal: controller.signal, schema: accountsEnvelopeSchema }).then((response) => {
      if (controller.signal.aborted) return;
      setAccounts(response.data);
      setAccountLoadState("ready");
      const requested = new URL(window.location.href).searchParams.get("account_key");
      const restored = response.data.find((entry) => entry.account_key === requested);
      const savedPlan = new URL(window.location.href).searchParams.get("plan");
      if (savedPlan) { void loadPlan(savedPlan); return; }
      const account = restored ?? (response.data.length === 1 ? response.data[0] : undefined);
      if (account) setAccountKey(account.account_key);
      setStatus({ message: response.data.length ? account ? "刷新活动以载入目录。" : "请选择渠道账号。" : "", tone: response.data.length ? "info" : "warning" });
    }).catch((error: unknown) => { if (!controller.signal.aborted) { setAccountLoadState("error"); setStatus({ message: `账号加载失败：${errorText(error)}`, tone: "error" }); } });
    return () => controller.abort();
  }, [loadPlan]);

  useEffect(() => {
    if (!accountKey) return;
    const url = new URL(window.location.href); url.searchParams.set("account_key", accountKey); window.history.replaceState({}, "", url);
  }, [accountKey]);

  const loadCostEstimates = useCallback(async (targetAccount: string, generation: number, catalogItems: CatalogItem[]) => {
    const itemIds = [...new Set(catalogItems.map((item) => item.item_id).filter(Boolean))];
    setCostEstimates({}); setCostLoadFailures(new Set());
    if (!itemIds.length) { setCostLoading(false); return; }
    setCostLoading(true);
    const snapshotsByItem: Record<string, CostSnapshot[]> = {};
    const failed = new Set<string>();
    try {
      for (let offset = 0; offset < itemIds.length; offset += 200) {
        if (generation !== accountGeneration.current || targetAccount !== accountRef.current) return;
        const batch = itemIds.slice(offset, offset + 200);
        const key = idempotencyKey("promotion-cost-read");
        try {
          const response = await apiRequest(`/api/costing/accounts/${encodeURIComponent(targetAccount)}/listing-estimates`, {
            method: "POST", idempotencyKey: key, body: { item_ids: batch }, schema: costEstimatesEnvelopeSchema,
          });
          for (const snapshot of response.data) {
            const itemId = snapshot.subject.item_id;
            snapshotsByItem[itemId] = [...(snapshotsByItem[itemId] ?? []), snapshot];
          }
        } catch { batch.forEach((itemId) => failed.add(itemId)); }
      }
      if (generation === accountGeneration.current && targetAccount === accountRef.current) {
        setCostEstimates(snapshotsByItem); setCostLoadFailures(failed);
      }
    } finally {
      if (generation === accountGeneration.current && targetAccount === accountRef.current) setCostLoading(false);
    }
  }, []);

  const loadCatalog = useCallback(async (): Promise<{ items: CatalogItem[]; complete: boolean }> => {
    const targetAccount = accountRef.current;
    if (!targetAccount) return { items: [], complete: false };
    catalogController.current?.abort();
    const controller = new AbortController(); catalogController.current = controller;
    const generation = ++accountGeneration.current;
    setQueryBusy(true); setQueryProgress("正在准备商品目录…"); setScanComplete(false); setItems([]); setCostEstimates({}); setCostLoadFailures(new Set()); setSelection(null); setSelectedItems(new Set()); setDrafts({}); setValidation([]);
    setStatus({ message: "正在分页扫描活动商品；未完成扫描时不能全选。", tone: "info" });
    const loaded: CatalogItem[] = [];
    const seen = new Set<string>();
    let cursor: string | null = null; let total: number | null = null; let page = 0; let allPagesComplete: boolean; let hadError = false; let queriedAt = "";
    try {
      do {
        const params = new URLSearchParams({ account_key: targetAccount, limit: "50" }); if (cursor) params.set("cursor", cursor);
        const response = await apiRequest(`/api/promotions/catalog?${params}`, { signal: controller.signal, schema: catalogEnvelopeSchema });
        if (controller.signal.aborted || generation !== accountGeneration.current || targetAccount !== accountRef.current) return { items: loaded, complete: false };
        const data = response.data;
        for (const item of data.items) {
          if (seen.has(item.item_id)) continue;
          seen.add(item.item_id); loaded.push(item);
          if (item.error || item.activities_complete === false || item.activities.some((activity) => Boolean(activity.error))) hadError = true;
        }
        if (data.errors.length) hadError = true;
        page += 1; total = data.total ?? total; queriedAt = data.queried_at ?? queriedAt; allPagesComplete = data.complete;
        if (data.date_defaults) setDateDefaults(data.date_defaults);
        setItems([...loaded]); setQueryProgress(`${loaded.length}${total === null ? "" : ` / ${total}`} 个商品 · 第 ${page} 页${data.next_cursor ? " · 继续载入" : allPagesComplete && !hadError ? " · 扫描完成" : " · 部分结果"}${queriedAt ? ` · ${queriedAt}` : ""}`);
        if (!data.next_cursor) break;
        if (loaded.length === 0 || page >= 2000) throw new Error("分页没有前进或已达到安全上限，保留已载入结果。请稍后刷新。");
        cursor = data.next_cursor;
      } while (!controller.signal.aborted && generation === accountGeneration.current);
      if (generation !== accountGeneration.current || targetAccount !== accountRef.current) return { items: loaded, complete: false };
      const complete = allPagesComplete && !hadError && !controller.signal.aborted;
      setScanComplete(complete);
      setStatus({ message: "", tone: complete ? "success" : "warning" });
      await loadCostEstimates(targetAccount, generation, loaded);
      return { items: loaded, complete };
    } catch (error) {
      if (generation !== accountGeneration.current || controller.signal.aborted) return { items: loaded, complete: false };
      setScanComplete(false);
      setStatus({ message: `活动加载中断，已保留 ${loaded.length} 个商品：${errorText(error)}`, tone: "error" });
      return { items: loaded, complete: false };
    } finally {
      if (generation === accountGeneration.current) { setQueryBusy(false); catalogController.current = null; }
    }
  }, [loadCostEstimates]);

  useEffect(() => {
    if (!accountKey || (view === "pending" && new URL(window.location.href).searchParams.has("plan")) || lastAccountAutoLoad.current === accountKey) return;
    lastAccountAutoLoad.current = accountKey;
    void loadCatalog();
  }, [accountKey, loadCatalog, view]);

  useEffect(() => {
    if (!accountKey || view !== "history" && view !== "pending") return;
    const generation = ++historyGeneration.current;
    const accountAtStart = accountKey;
    const controller = new AbortController();
    void apiRequest(`/api/promotions/history?account_key=${encodeURIComponent(accountAtStart)}`, { signal: controller.signal, schema: historyEnvelopeSchema }).then((response) => {
      if (controller.signal.aborted || generation !== historyGeneration.current || accountAtStart !== accountRef.current) return;
      setHistoryRows(response.data);
    }).catch((error: unknown) => {
      if (!controller.signal.aborted && generation === historyGeneration.current && accountAtStart === accountRef.current) setStatus({ message: `无法载入操作记录：${errorText(error)}`, tone: "error" });
    });
    return () => controller.abort();
  }, [accountKey, view]);

  const actionsForGroup = (activity: ActivityGroup): Action[] => {
    const selected = activity.products.filter((item) => selectedItems.has(item.item_id));
    const actions = selected.map((item) => {
      const match = item.activities.find((candidate) => activityKey(candidate) === activity.key);
      return match ? allowedActions(match) : [];
    });
    return actions.length ? actions.reduce<Action[]>((common, options) => common.filter((action) => options.includes(action)), ["join", "modify", "exit"]) : allowedActions(activity);
  };

  const chooseActivity = (activity: ActivityGroup, itemIds: string[]) => {
    const nextSelected = new Set(itemIds);
    setSelectedItems(nextSelected);
    const perProduct = activity.products.filter((item) => nextSelected.has(item.item_id)).map((item) => {
      const candidate = item.activities.find((entry) => activityKey(entry) === activity.key);
      return candidate ? allowedActions(candidate) : [];
    });
    const offered = perProduct.length ? perProduct.reduce<Action[]>((common, options) => common.filter((action) => options.includes(action)), ["join", "modify", "exit"]) : allowedActions(activity);
    const preferred = view === "joined" && offered.includes("modify") ? "modify" : offered.includes("join") ? "join" : offered[0];
    setSelection(preferred ? { key: activity.key, action: preferred } : null);
    setValidation([]);
    setPlan((current) => current && ["DRAFT", "READY", "BLOCKED"].includes(current.state) && !isRepairableBlockedPlan(current) ? null : current);
  };

  const draftKey = (itemId: string) => `${selection?.key ?? ""}::${itemId}`;
  const updateParameter = (itemId: string, name: string, value: string) => {
    setDrafts((current) => {
      const draft = { ...(current[draftKey(itemId)] ?? {}), [name]: value };
      if (name === "finish_date") draft.finish_date_touched = "true";
      if (name === "start_date" && draft.finish_date_touched !== "true" && (draft.finish_date === undefined || draft.finish_date === dateDefaults.default_finish_date) && dateToken(value)) draft.finish_date = addDays(value, dateDefaults.max_duration_days - 1);
      return { ...current, [draftKey(itemId)]: draft };
    });
    setPlan((current) => current && ["DRAFT", "READY", "BLOCKED"].includes(current.state) && !isRepairableBlockedPlan(current) ? null : current);
    setValidation([]);
  };

  const matchingActivity = (item: CatalogItem) => item.activities.find((activity) => activityKey(activity) === selection?.key);
  const rowParameters = (item: CatalogItem): Parameters => {
    if (!selection || selection.action === "exit") return {};
    const activity = matchingActivity(item);
    const draft = drafts[draftKey(item.item_id)] ?? {};
    const allowed = activity?.input_rules;
    const params: Parameters = {};
    const topPriceAllowed = Boolean(allowed?.top_deal_price || (activity?.type === "PRICE_DISCOUNT" && activity.top_deal_price != null));
    for (const [name, enabled] of [["deal_price", allowed?.deal_price], ["top_deal_price", topPriceAllowed], ["stock", allowed?.stock], ["start_date", allowed?.dates], ["finish_date", allowed?.dates]] as const) {
      if (!enabled) continue;
      const current = draft[name] ?? (name === "deal_price" ? activity?.price ?? item.current_price : name === "top_deal_price" ? activity?.top_deal_price : name === "stock" ? activity?.stock : name === "start_date" ? activity?.start_date ?? dateDefaults.default_start_date : name === "finish_date" ? activity?.finish_date ?? dateDefaults.default_finish_date : undefined);
      if (current !== null && current !== undefined && current !== "" && typeof current !== "object" && !(name === "deal_price" && Number(current) === 0)) params[name] = String(current);
    }
    if (allowed?.dates && activity?.type === "PRICE_DISCOUNT") {
      const candidateStart = typeof activity.start_date === "string" && dateToken(activity.start_date) && activity.start_date > dateDefaults.default_start_date ? activity.start_date : dateDefaults.default_start_date;
      if (!draft.start_date) params.start_date = candidateStart;
      if (!draft.finish_date) params.finish_date = candidateStart === dateDefaults.default_start_date ? dateDefaults.default_finish_date : addDays(candidateStart, dateDefaults.max_duration_days - 1);
    }
    if (activity?.type === "LIGHTNING" && !draft.deal_price) {
      const suggestion = activity.suggested_discounted_price;
      if (typeof suggestion === "number" && Number.isSafeInteger(suggestion) && suggestion > 0) params.deal_price = String(suggestion);
      else delete params.deal_price;
    }
    const explicitTopPrice = draft.top_deal_price !== undefined && draft.top_deal_price !== "";
    if (explicitTopPrice && params.top_deal_price !== undefined && draft.top_mode === "discount") {
      const originalPrice = Number(activity?.original_price ?? item.original_price);
      const discount = Number(params.top_deal_price);
      if (Number.isSafeInteger(originalPrice) && originalPrice > 0 && Number.isSafeInteger(discount) && discount > 0 && discount < 100) {
        params.top_deal_price = String(Math.round(originalPrice * (100 - discount) / 100));
      }
    }
    return params;
  };

  const applyBulk = () => {
    if (!selectedActivity || !selection || selection.action === "exit") return;
    const updated: Record<string, Parameters> = { ...drafts };
    for (const itemId of selectedItems) {
      const item = selectedActivity.products.find((candidate) => candidate.item_id === itemId);
      const current = item && matchingActivity(item);
      if (!item || !current) continue;
      const key = draftKey(itemId); const next = { ...rowParameters(item) };
      if (current.input_rules.deal_price && ["percent", "amount", "suggested"].includes(bulkMode)) {
        if (bulkMode === "suggested") {
          const suggested = current.suggested_discounted_price ?? selectedActivity.suggested_discounted_price;
          if (suggested !== null && suggested !== undefined) next.deal_price = String(suggested);
        } else {
          const value = Number(bulkValue); const original = Number(current.original_price ?? item.original_price);
          if (Number.isSafeInteger(value) && value > 0 && Number.isSafeInteger(original) && original > 0) next.deal_price = String(bulkMode === "percent" ? Math.round(original * (100 - value) / 100) : original - value);
        }
      }
      if (current.input_rules.stock && bulkStock !== "") next.stock = bulkStock;
      updated[key] = next;
    }
    setDrafts(updated); setValidation([]);
  };

  const makePreview = async () => {
    if (!selectedActivity || !selection || !activeAccount?.can_draft || !scanComplete) return;
    if (repairMissing.length && !repairAcknowledged) { setValidation([`尚有 ${repairMissing.length} 项未能按最新资格恢复。请先阅读未恢复清单，并明确确认只预览已恢复商品。`]); return; }
    const eligible = selectedActivity.products.filter((item) => selectedItems.has(item.item_id));
    if (!eligible.length) { setValidation(["至少选择一项有当前活动资格的商品。"]); return; }
    const validationErrors: string[] = [];
    const rows = eligible.map((item) => {
      const activity = matchingActivity(item);
      if (!activity || item.error || activity.error || item.activities_complete === false || !allowedActions(activity).includes(selection.action)) {
        validationErrors.push(`${item.title || item.item_id}：当前资格不支持${actionLabel[selection.action]}。`);
      }
      const raw = rowParameters(item);
      const params: Record<string, unknown> = {};
      for (const name of ["deal_price", "top_deal_price", "stock"] as const) {
        if (raw[name] === undefined) continue;
        const issue = parameterInteger(raw[name] ?? "", name === "stock" ? "活动数量" : name === "top_deal_price" ? "Meli+价格" : "活动价");
        if (issue) validationErrors.push(`${item.title || item.item_id}：${issue}`);
        else params[name] = Number(raw[name]);
      }
      for (const name of ["start_date", "finish_date"] as const) if (raw[name]) params[name] = raw[name];
      const own = matchingActivity(item);
      if (selection.action !== "exit" && own?.input_rules.dates) {
        const issue = dateRangeIssue(raw.start_date ?? "", raw.finish_date ?? "", dateDefaults.min_start_date, dateDefaults.max_duration_days);
        if (issue) validationErrors.push(`${item.title || item.item_id}：${issue}`);
      }
      if (selection.action !== "exit" && own?.type === "LIGHTNING") {
        const minimum = Number(own.min_discounted_price); const maximum = Number(own.max_discounted_price); const original = Number(own.original_price ?? item.original_price);
        const dealPrice = Number(raw.deal_price);
        if (!raw.deal_price || !Number.isSafeInteger(dealPrice) || dealPrice < 1) validationErrors.push(`${item.title || item.item_id}：请输入正整数闪购价。`);
        else if (![minimum, maximum, original].every(Number.isSafeInteger) || minimum < 1 || maximum < minimum || original < 1) validationErrors.push(`${item.title || item.item_id}：缺少有效官方价格范围或原价，无法验证闪购价。`);
        else if (dealPrice < minimum || dealPrice > Math.min(maximum, original - 1)) validationErrors.push(`${item.title || item.item_id}：闪购价须在 ${minimum}–${Math.min(maximum, original - 1)} 之间且低于原价。`);
        const stockRange = own.stock && typeof own.stock === "object" ? own.stock as Record<string, unknown> : {};
        const stock = Number(raw.stock); const minStock = Number(stockRange.min); const maxStock = Math.min(Number(stockRange.max), Number(item.available_quantity));
        if (!raw.stock || !Number.isSafeInteger(stock) || stock < 1) validationErrors.push(`${item.title || item.item_id}：请填写本商品的活动预留数量（正整数）。`);
        else if (![minStock, maxStock].every(Number.isSafeInteger) || minStock < 1 || maxStock < minStock) validationErrors.push(`${item.title || item.item_id}：缺少官方数量范围或可用库存，无法验证预留数量。`);
        else if (stock < minStock || stock > maxStock) validationErrors.push(`${item.title || item.item_id}：预留数量须在 ${minStock}–${maxStock} 之间（不超过可用库存）。`);
      }
      if (selection.action !== "exit" && own?.input_rules.top_deal_price && drafts[draftKey(item.item_id)]?.top_mode === "discount" && drafts[draftKey(item.item_id)]?.top_deal_price) {
        const discount = Number(drafts[draftKey(item.item_id)]?.top_deal_price);
        if (!Number.isSafeInteger(discount) || discount < 1 || discount >= 100) validationErrors.push(`${item.title || item.item_id}：Meli+ 折扣比例须为 1 至 99 的正整数。`);
      }
      if (selection.action === "exit") return { item_id: item.item_id, parameters: {} };
      return { item_id: item.item_id, parameters: params };
    });
    if (validationErrors.length) { setValidation(validationErrors); setStatus({ message: "预览前检查发现问题，请修正每项参数。", tone: "warning" }); return; }
    const generation = accountGeneration.current; setBusyPlanAction(true); setValidation([]);
    const key = idempotencyKey("promotion-preview");
    try {
      const response = await apiRequest("/api/promotions/previews", { method: "POST", idempotencyKey: key, body: {
        account_key: activeAccount.account_key, promotion_id: String(selectedActivity.id ?? ""), promotion_type: selectedActivity.type,
        action: selection.action, rows, idempotency_key: key,
      }, schema: planEnvelopeSchema });
      if (generation !== accountGeneration.current || accountRef.current !== activeAccount.account_key) return;
      setPlan(response.data); setView("pending");
      setRepairSourcePlan(null); setRepairMissing([]); setRepairAcknowledged(false);
      const url = new URL(window.location.href); url.searchParams.set("plan", response.data.plan_id); url.searchParams.set("view", "pending"); window.history.replaceState({}, "", url);
      setStatus({ message: "预览已保存。逐项检查资格与参数；只有 Admin 可以继续明确确认。", tone: "success" });
    } catch (error) { if (generation === accountGeneration.current) setStatus({ message: `预览失败：${errorText(error)}`, tone: "error" }); }
    finally { if (generation === accountGeneration.current) setBusyPlanAction(false); }
  };

  const runNext = useCallback(async (initialPlan?: Plan) => {
    const targetPlanId = initialPlan?.plan_id ?? planRef.current?.plan_id;
    if (!targetPlanId || runBusy) return;
    const generation = accountGeneration.current; setRunBusy(true);
    try {
      let currentPlan = initialPlan ?? planRef.current;
      for (let requestCount = 0; requestCount < 200; requestCount += 1) {
        const current = currentPlan;
        if (!current || current.plan_id !== targetPlanId || generation !== accountGeneration.current) return;
        if (!current.rows.some((row) => row.state === "READY") || current.rows.some((row) => row.state === "SENDING")) break;
        const before = current.rows.map((row) => `${row.row_id}:${row.state}`).join("|");
        const result = await apiRequest(`/api/promotions/plans/${encodeURIComponent(targetPlanId)}/execute`, { method: "POST", body: {}, idempotencyKey: idempotencyKey("promotion-execute"), schema: planEnvelopeSchema });
        if (generation !== accountGeneration.current || planRef.current?.plan_id !== targetPlanId) return;
        currentPlan = result.data;
        planRef.current = currentPlan;
        setPlan(currentPlan);
        const after = result.data.rows.map((row) => `${row.row_id}:${row.state}`).join("|");
        if (before === after) break;
      }
      const current = currentPlan;
      if (!current || current.plan_id !== targetPlanId || generation !== accountGeneration.current) return;
      const unknown = current.rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.state));
      setStatus({ message: unknown ? "逐项执行已暂停；未知项不会自动重发，请使用只读对账。" : current.state === "COMPLETED" ? "本计划已完成，请查看逐商品结果。" : "本轮处理已结束，请检查每项结果。", tone: unknown ? "warning" : "info" });
    } catch (error) { if (generation === accountGeneration.current) setStatus({ message: `逐项执行已暂停：${errorText(error)}`, tone: "error" }); }
    finally { setRunBusy(false); }
  }, [runBusy]);

  const confirmPlan = async () => {
    const current = planRef.current;
    if (!current || !activeAccount?.can_execute || !current.can_execute || current.rows.filter((row) => row.state === "READY").length === 0) return;
    if (current.expires_at && Date.parse(current.expires_at) < Date.now()) { setConfirmOpen(false); setStatus({ message: "此预览已过期，请重新读取资格并创建新预览。", tone: "warning" }); return; }
    const generation = accountGeneration.current; setBusyPlanAction(true); const key = idempotencyKey("promotion-confirm");
    try {
      const result = await apiRequest(`/api/promotions/plans/${encodeURIComponent(current.plan_id)}/confirm`, { method: "POST", idempotencyKey: key, body: { expected_version: current.version, idempotency_key: key, confirm: true }, schema: planEnvelopeSchema });
      if (generation !== accountGeneration.current || planRef.current?.plan_id !== current.plan_id) return;
      setPlan(result.data); setConfirmOpen(false); setStatus({ message: "确认已记录，开始按商品逐项执行。", tone: "info" });
      await runNext(result.data);
    } catch (error) { if (generation === accountGeneration.current) setStatus({ message: `确认未完成：${errorText(error)}`, tone: "error" }); }
    finally { setBusyPlanAction(false); }
  };

  const reconcile = async () => {
    const current = planRef.current;
    if (!current || !activeAccount?.can_execute || !current.rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.state))) return;
    const generation = accountGeneration.current; setBusyPlanAction(true);
    try {
      const result = await apiRequest(`/api/promotions/plans/${encodeURIComponent(current.plan_id)}/reconcile`, { method: "POST", body: {}, idempotencyKey: idempotencyKey("promotion-reconcile"), schema: reconcilePlanEnvelopeSchema });
      if (generation !== accountGeneration.current || planRef.current?.plan_id !== current.plan_id) return;
      setPlan({ ...result.data, can_execute: result.data.can_execute ?? current.can_execute }); setStatus({ message: "只读对账已完成；UNKNOWN 项没有重发。仍待核对的项目保留原状态。", tone: "info" });
    } catch (error) { if (generation === accountGeneration.current) setStatus({ message: `只读对账未完成：${errorText(error)}`, tone: "error" }); }
    finally { setBusyPlanAction(false); }
  };

  const switchAccount = (next: string) => {
    accountGeneration.current += 1; planGeneration.current += 1; historyGeneration.current += 1; catalogController.current?.abort(); accountRef.current = next;
    setAccountKey(next); setItems([]); setCostEstimates({}); setCostLoadFailures(new Set()); setCostLoading(false); setSelection(null); setSelectedItems(new Set()); setPlan(null); planRef.current = null; setRepairSourcePlan(null); setRepairMissing([]); setRepairAcknowledged(false); setScanComplete(false); setQueryBusy(false); setQueryProgress(""); setHistoryRows([]); setDrafts({}); setConfirmOpen(false); setValidation([]);
    const url = new URL(window.location.href); url.searchParams.delete("plan"); if (next) url.searchParams.set("account_key", next); else url.searchParams.delete("account_key"); window.history.replaceState({}, "", url);
  };

  const switchView = (next: View) => {
    setView(next); setFilter("all"); setSelection(null); setSelectedItems(new Set());
    const url = new URL(window.location.href); url.searchParams.set("view", next); if (next !== "pending") url.searchParams.delete("plan"); window.history.replaceState({}, "", url);
  };

  const promotionTabValues = ["available", "joined", "pending", "history"] as const;
  const promotionTabs = useTabListKeyboard(promotionTabValues, view, switchView);

  const repairBlockedPreview = async () => {
    const oldPlan = planRef.current;
    if (!oldPlan || !isRepairableBlockedPlan(oldPlan)) return;
    setRepairSourcePlan(oldPlan); setRepairMissing([]); setRepairAcknowledged(false); setPlan(null); planRef.current = null;
    lastAccountAutoLoad.current = accountRef.current;
    switchView("available");
    const result = await loadCatalog();
    if (!result.complete) { setStatus({ message: "最新目录未完整载入，未恢复商品选择。请刷新后重试。", tone: "error" }); return; }
    const matchingGroup = groupActivities(result.items).find((candidate) => String(candidate.id ?? "") === oldPlan.promotion_id && candidate.type === oldPlan.promotion_type && candidate.products.some((product) => {
      const own = product.activities.find((entry) => activityKey(entry) === candidate.key);
      return Boolean(own && allowedActions(own).includes(oldPlan.action) && !own.error && !product.error && product.activities_complete !== false);
    }));
    if (!matchingGroup) { setRepairMissing(oldPlan.rows.map((row) => row.item_id)); setStatus({ message: "最新目录中未找到匹配活动。原计划保留在操作记录中；没有恢复或提交任何商品。", tone: "error" }); return; }
    const matched: string[] = []; const missing: string[] = []; const nextDrafts: Record<string, Parameters> = {};
    for (const oldRow of oldPlan.rows) {
      const product = matchingGroup.products.find((candidate) => candidate.item_id === oldRow.item_id);
      const own = product?.activities.find((entry) => activityKey(entry) === matchingGroup.key);
      if (!product || !own || product.error || own.error || product.activities_complete === false || !allowedActions(own).includes(oldPlan.action)) { missing.push(oldRow.item_id); continue; }
      matched.push(oldRow.item_id);
      const recovered: Parameters = {};
      for (const name of ["deal_price", "top_deal_price", "stock", "start_date", "finish_date"] as const) {
        const value = oldRow.parameters[name];
        if (typeof value === "string" || typeof value === "number") recovered[name] = String(value);
      }
      nextDrafts[`${matchingGroup.key}::${oldRow.item_id}`] = recovered;
    }
    setSelection({ key: matchingGroup.key, action: oldPlan.action }); setSelectedItems(new Set(matched)); setDrafts(nextDrafts); setRepairMissing(missing);
    setStatus({ message: missing.length ? `已按最新资格恢复 ${matched.length}/${oldPlan.rows.length} 项；请确认本次只预览已恢复商品。` : `已按最新资格恢复全部 ${matched.length} 项。逐项核对后手动预览。`, tone: missing.length ? "warning" : "info" });
  };

  const costCellFor = (item: CatalogItem, candidatePrice: unknown, secondaryCandidatePrice?: unknown) => {
    const value = Number(candidatePrice);
    const price = Number.isSafeInteger(value) && value > 0 ? value : null;
    const secondaryValue = Number(secondaryCandidatePrice);
    const secondaryPrice = Number.isSafeInteger(secondaryValue) && secondaryValue > 0 ? secondaryValue : null;
    const targetAccount = accountKey;
    const generation = accountGeneration.current;
    return <CostEstimateCell key={`${item.item_id}-${selection?.key ?? "activity"}`} itemId={item.item_id} title={item.title || item.item_id}
      accountKey={targetAccount} snapshots={costEstimates[item.item_id] ?? []} price={price} secondaryPrice={secondaryPrice} readFailed={costLoadFailures.has(item.item_id)} loading={costLoading}
      onSnapshotsChange={(next) => {
        if (!targetAccount || accountRef.current !== targetAccount || accountGeneration.current !== generation) return;
        setCostEstimates((current) => ({ ...current, [item.item_id]: next }));
      }} />;
  };

  return <main id="main" tabIndex={-1} className="promotions-page">
    <header className="promotions-header"><h1>活动中心</h1></header>

    <section className="promotions-panel promotions-toolbar" aria-label="活动查询条件">
      <label>渠道账号<select value={accountKey} disabled={!accounts.length} onChange={(event) => switchAccount(event.target.value)}><option value="">选择渠道账号</option>{accounts.map((entry) => <option key={entry.account_key} value={entry.account_key}>{entry.label}</option>)}</select></label>
      <button type="button" className="promotions-button" disabled={!accountKey || queryBusy} onClick={() => void loadCatalog()}>{queryBusy ? "正在刷新…" : "刷新活动"}</button>
      {queryBusy && <button type="button" className="promotions-button" onClick={() => { catalogController.current?.abort(); setStatus({ message: `已取消加载；保留当前已载入商品，结果仍不完整（${items.length} 项）。`, tone: "warning" }); }}>取消加载</button>}
      {status.message && <p role={status.tone === "error" ? "alert" : "status"} aria-live="polite" className={`promotions-status tone-${status.tone}`}>{status.message}</p>}
      {queryProgress && <div className="promotions-progress">{queryProgress}</div>}
    </section>

    <nav className="promotions-tabs" aria-label="活动视图" role="tablist" id={promotionTabs.tabListId} onKeyDown={promotionTabs.onKeyDown}>{promotionTabValues.map((key) => <button type="button" role="tab" id={`promotion-tab-${key}`} data-tab-value={key} tabIndex={promotionTabs.tabIndex(key)} aria-controls={`promotion-panel-${key}`} key={key} aria-selected={view === key} className="promotions-tab" onClick={() => switchView(key)}>{({ available: "可报名", joined: "已参加", pending: "待处理", history: "操作记录" })[key]}</button>)}</nav>

    {(view === "available" || view === "joined") && <section className="promotions-panel" id={`promotion-panel-${view}`} role="tabpanel" aria-labelledby={`promotion-tab-${view}`} tabIndex={0}>
      <div className="promotions-section-heading"><div><h2>{view === "joined" ? "已参加活动" : "可报名活动"}</h2></div>
        <label className="promotions-filter">筛选<select value={filter} disabled={!scanComplete} onChange={(event) => setFilter(event.target.value as typeof filter)}><option value="all">全部</option><option value="eligible">可报名</option><option value="joined">已参加</option></select></label>
        {selectedActivity && view === "available" && <button type="button" className="promotions-button" disabled={!scanComplete} onClick={() => chooseActivity(selectedActivity, selectedActivity.products.filter((item) => { const own = item.activities.find((activity) => activityKey(activity) === selectedActivity.key); return !item.error && !own?.error && item.activities_complete !== false && Boolean(own && allowedActions(own).includes("join")); }).map((item) => item.item_id))}>选择本活动可报名商品</button>}
      </div>
      {accountKey && queryProgress && !scanComplete && <p className="promotions-callout">目录尚未完整载入；部分结果可查看，但不能全选或使用完整筛选。</p>}
      <div className="promotions-activity-list">{visibleActivities.map((activity) => {
        const groupEligible = activity.products.filter((item) => { const own = item.activities.find((entry) => activityKey(entry) === activity.key); return !item.error && !own?.error && item.activities_complete !== false && Boolean(own && allowedActions(own).length); }).length;
        const expanded = selectedActivity?.key === activity.key;
        return <article className={`promotions-activity ${expanded ? "is-selected" : ""}`} key={activity.key}>
          <button className="promotions-activity-head" type="button" aria-expanded={expanded} onClick={() => { if (expanded) { setSelection(null); setSelectedItems(new Set()); } else { const eligible = activity.products.filter((item) => { const own = item.activities.find((entry) => activityKey(entry) === activity.key); return !item.error && !own?.error && item.activities_complete !== false && Boolean(own && allowedActions(own).length); }).map((item) => item.item_id); chooseActivity(activity, eligible.length === 1 && view === "joined" ? eligible : []); setSelection((old) => old?.key === activity.key ? old : { key: activity.key, action: view === "joined" && allowedActions(activity).includes("modify") ? "modify" : allowedActions(activity)[0] ?? "join" }); } }}>
            <span><strong>{activity.name || activity.type}</strong><small>{activity.type_label || activity.type} · {displayState(activity.status)} · {activity.products.length} 个商品 · {groupEligible} 项可操作</small></span><span className="promotions-chevron">{expanded ? "收起" : "展开"}</span>
          </button>
          {expanded && <div className="promotions-activity-detail">
            {displayText(activity.support_reason) && <p className="promotions-callout">{displayText(activity.support_reason)}</p>}
            {view === "joined" && <button type="button" className="promotions-button" disabled={!groupEligible} onClick={() => chooseActivity(activity, activity.products.filter((item) => { const own = item.activities.find((entry) => activityKey(entry) === activity.key); return !item.error && !own?.error && item.activities_complete !== false && Boolean(own && allowedActions(own).includes("modify")); }).map((item) => item.item_id))}>批量编辑此活动</button>}
            <div className="promotions-table-scroll"><table className="promotions-table"><thead><tr><th>选择</th><th>商品</th><th>原价</th><th>当前 / 活动价</th><th>平台 / 卖家补贴</th><th>成本估算</th><th>资格</th><th>动作</th></tr></thead><tbody>{activity.products.map((item) => {
              const own = item.activities.find((entry) => activityKey(entry) === activity.key) ?? activity;
              const eligible = !item.error && !own.error && item.activities_complete !== false && allowedActions(own).length > 0;
              return <tr key={item.item_id}><td><input type="checkbox" aria-label={`选择 ${item.title || item.item_id}`} checked={selectedActivity?.key === activity.key && selectedItems.has(item.item_id)} disabled={!eligible || !scanComplete} onChange={(event) => { const next = new Set(selectedActivity?.key === activity.key ? selectedItems : []); if (event.target.checked) next.add(item.item_id); else next.delete(item.item_id); chooseActivity(activity, [...next]); }} /></td><td><ProductCell item={item} /></td><td>{clp(own.original_price ?? item.original_price)}</td><td>{clp(own.price ?? item.current_price)}{own.top_deal_price != null && <small className="promotions-subline">Meli+ {clp(own.top_deal_price)}</small>}</td><td>{own.meli_percentage != null ? `平台 ${String(own.meli_percentage)}% · 卖家 ${String(own.seller_percentage ?? "—")}%` : "—"}</td><td>{costCellFor(item, own.price ?? item.current_price, own.top_deal_price)}</td><td>{displayText(item.error) || displayText(own.error) || (own.eligible === false ? displayText(own.reason) : item.activities_complete === false ? "活动资格读取不完整" : activity.status.toLowerCase() === "candidate" ? "可报名" : "已参加")}</td><td>{eligible ? <span>{allowedActions(own).map((action) => actionLabel[action]).join(" / ")}</span> : displayText(own.reason, "只读")}</td></tr>;
            })}</tbody></table></div>
          </div>}
        </article>;
      })}{visibleActivities.length === 0 && items.length > 0 && <p className="promotions-empty">没有符合筛选条件的活动。</p>}{visibleActivities.length === 0 && !items.length && accountLoadState === "ready" && <p className="promotions-empty">{!accounts.length ? "当前身份没有可访问的活动账号。" : !accountKey ? "请选择渠道账号。" : queryProgress ? "当前目录没有可显示的活动商品；请查看上方扫描状态。" : "刷新活动以载入目录。"}</p>}</div>
    </section>}

    {view === "available" && repairSourcePlan && repairMissing.length > 0 && <div className="promotions-callout"><strong>未能按最新资格恢复这些商品：</strong><ul>{repairMissing.map((id) => <li key={id}>{id}</li>)}</ul><label><input type="checkbox" checked={repairAcknowledged} onChange={(event) => setRepairAcknowledged(event.target.checked)} />我已核对清单，本次预览只包含已恢复商品</label></div>}

    {selectedActivity && selection && (view === "available" || view === "joined") && <section className="promotions-panel promotions-editor">
      <div className="promotions-section-heading"><div><h2>{selectedActivity.name || selectedActivity.type} · 商品参数</h2><p className="promotions-muted">{selectedActivity.type_label || selectedActivity.type} · {displayState(selectedActivity.status)} · {selectedItems.size} 项已选</p></div>
        <label>操作<select value={selection.action} onChange={(event) => setSelection({ ...selection, action: event.target.value as Action })}>{actionsForGroup(selectedActivity).map((action) => <option value={action} key={action}>{actionLabel[action]}</option>)}</select></label>
        <button type="button" className="promotions-button" onClick={() => { setSelection(null); setSelectedItems(new Set()); }}>清除选择</button>
      </div>
      {selection.action !== "exit" && <div className="promotions-bulk">
        {selectedActivity.input_rules.deal_price && <><label>批量价格规则<select value={bulkMode} onChange={(event) => setBulkMode(event.target.value)}><option value="keep">保留当前 / 官方建议</option><option value="percent">原价折扣比例</option><option value="amount">原价固定减免</option><option value="suggested">采用官方建议</option></select></label>{["percent", "amount"].includes(bulkMode) && <label>{bulkMode === "percent" ? "折扣百分比" : "减免金额"}<input value={bulkValue} inputMode="numeric" onChange={(event) => setBulkValue(event.target.value)} /></label>}</>}
        {selectedActivity.input_rules.stock && <label>每项预留数量<input value={bulkStock} inputMode="numeric" onChange={(event) => setBulkStock(event.target.value)} /></label>}
        {(selectedActivity.input_rules.deal_price || selectedActivity.input_rules.stock) && <button type="button" className="promotions-button" onClick={applyBulk}>应用到已选商品</button>}
      </div>}
      <div className="promotions-table-scroll"><table className="promotions-table"><thead><tr><th>选择</th><th>商品</th><th>原价</th><th>活动参数</th><th>活动价成本估算</th><th>当前资格 / 规则</th></tr></thead><tbody>{selectedActivity.products.map((item) => {
        const own = matchingActivity(item) ?? selectedActivity;
        const possible = allowedActions(own).includes(selection.action) && !item.error && !own.error && item.activities_complete !== false;
        const params = rowParameters(item);
        return <tr key={item.item_id}><td><input type="checkbox" aria-label={`选择 ${item.title || item.item_id}`} checked={selectedItems.has(item.item_id)} disabled={!possible} onChange={(event) => { const next = new Set(selectedItems); if (event.target.checked) next.add(item.item_id); else next.delete(item.item_id); chooseActivity(selectedActivity, [...next]); }} /></td><td><ProductCell item={item} /></td><td>{clp(own.original_price ?? item.original_price)}</td><td>{selection.action === "exit" ? "退出活动，不提交价格或数量" : <div className="promotions-fields">
          {own.input_rules.deal_price && <Field label={selectedActivity.type === "LIGHTNING" ? "闪购价（CLP）" : "活动价（CLP）"} value={params.deal_price ?? ""} onChange={(value) => updateParameter(item.item_id, "deal_price", value)} />}
          {(own.input_rules.top_deal_price || (own.type === "PRICE_DISCOUNT" && own.top_deal_price != null)) && <><Field label="Meli+价格或总折扣（CLP）" value={params.top_deal_price ?? ""} onChange={(value) => updateParameter(item.item_id, "top_deal_price", value)} /><label className="promotions-field">Meli+输入方式<select value={drafts[draftKey(item.item_id)]?.top_mode ?? "price"} onChange={(event) => updateParameter(item.item_id, "top_mode", event.target.value)}><option value="price">最终价格</option><option value="discount">相对原价折扣 %</option></select></label></>}
          {own.input_rules.stock && <Field label="活动预留数量" value={params.stock ?? ""} onChange={(value) => updateParameter(item.item_id, "stock", value)} />}
          {own.input_rules.dates && <><Field label="开始日期（智利时间）" type="date" value={params.start_date ?? ""} onChange={(value) => updateParameter(item.item_id, "start_date", value)} /><Field label="结束日期（智利时间，含首尾）" type="date" value={params.finish_date ?? ""} onChange={(value) => updateParameter(item.item_id, "finish_date", value)} /><small>活动日期须按智利时间含首尾不超过 {dateFallback.max_duration_days} 天；提交前仍由服务端校验。</small></>}
          {!own.input_rules.deal_price && !own.input_rules.top_deal_price && !own.input_rules.stock && !own.input_rules.dates && <span>{own.input_rules.official_offer_only ? "接受官方报价" : "接受活动规则"}</span>}
        </div>}</td><td>{costCellFor(item, params.deal_price, params.top_deal_price)}</td><td>{displayText(item.error) || displayText(own.error) || displayText(own.reason) || (own.min_discounted_price != null && own.max_discounted_price != null ? `价格范围 ${clp(own.min_discounted_price)}–${clp(own.max_discounted_price)}` : "须以预览资格为准")}</td></tr>;
      })}</tbody></table></div>
      {validation.length > 0 && <ul className="promotions-errors" role="alert">{validation.map((message, index) => <li key={`${index}-${message}`}>{message}</li>)}</ul>}
      <p className="promotions-muted">已载入 {selectedActivity.products.length} 项；仅勾选商品会进入预览。退出动作不提交参数。PRICE_DISCOUNT 日期默认值来自服务端目录。</p>
      <button type="button" className="promotions-button promotions-primary" disabled={!selectedItems.size || !scanComplete || !activeAccount?.can_draft || busyPlanAction} onClick={() => void makePreview()}>{busyPlanAction ? "正在预览…" : `预览所选 ${selectedItems.size} 项`}</button>
    </section>}

    {view === "history" && <section className="promotions-panel" id="promotion-panel-history" role="tabpanel" aria-labelledby="promotion-tab-history" tabIndex={0}><h2>活动操作记录</h2><p className="promotions-muted">历史计划仅在恢复查看时载入，不会自动执行。</p><div className="promotions-table-scroll"><table className="promotions-table"><thead><tr><th>计划</th><th>活动</th><th>动作</th><th>状态</th><th>商品数</th><th>创建时间</th><th>恢复</th></tr></thead><tbody>{historyRows.map((row) => <tr key={String(row.plan_id)}><td>{String(row.plan_id)}</td><td>{String(row.promotion_type ?? "活动")} · {String(row.promotion_id ?? "")}</td><td>{actionLabel[row.action as Action] ?? String(row.action)}</td><td>{displayState(String(row.state))}</td><td>{String(row.row_count ?? "—")}</td><td>{String(row.created_at ?? "—")}</td><td><button type="button" className="promotions-button" onClick={() => void loadPlan(String(row.plan_id))}>恢复查看</button></td></tr>)}</tbody></table></div>{!historyRows.length && <p className="promotions-empty">暂无活动操作记录。</p>}</section>}

    {view === "pending" && <section className="promotions-panel" id="promotion-panel-pending" role="tabpanel" aria-labelledby="promotion-tab-pending" tabIndex={0}><div className="promotions-section-heading"><div><h2>待处理计划</h2><p className="promotions-muted">{plan ? `${plan.type_label ?? plan.promotion_type} · ${actionLabel[plan.action]} · ${plan.rows.length} 项 · ${displayState(plan.state)} · 版本 ${plan.version}` : "从操作记录恢复计划，或从活动预览生成新计划。"}</p></div>
      {activeAccount?.can_execute && plan?.rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.state)) && <button type="button" className="promotions-button" disabled={busyPlanAction} onClick={() => void reconcile()}>只读对账</button>}
      {plan?.can_execute && !plan.confirmed_at && plan.rows.some((row) => row.state === "READY") && <button type="button" className="promotions-button promotions-primary" disabled={busyPlanAction} onClick={() => setConfirmOpen(true)}>Admin 确认执行</button>}
      {plan?.can_execute && plan.confirmed_at && plan.rows.some((row) => row.state === "READY") && <button type="button" className="promotions-button" disabled={runBusy || plan.rows.some((row) => row.state === "SENDING")} onClick={() => void runNext()}>执行下一项</button>}
      {plan && isRepairableBlockedPlan(plan) && <button type="button" className="promotions-button" disabled={queryBusy} onClick={() => void repairBlockedPreview()}>修正后重新预览</button>}
    </div>
      {plan && <div className="promotions-table-scroll"><table className="promotions-table"><thead><tr><th>商品</th><th>原价</th><th>当前价</th><th>拟定价格 / 条件</th><th>状态 / 原因</th></tr></thead><tbody>{plan.rows.map((row) => <tr key={row.row_id}><td><ProductCell item={{ item_id: row.item_id, title: row.title, thumbnail_url: row.thumbnail_url }} /></td><td>{clp(row.original_price)}</td><td>{clp(row.current_price)}</td><td>{row.proposed_price != null ? clp(row.proposed_price) : ""}{row.proposed_top_price != null ? ` · Meli+ ${clp(row.proposed_top_price)}` : ""}{row.parameters.stock != null ? ` · 数量 ${String(row.parameters.stock)}` : ""}{row.parameters.start_date && row.parameters.finish_date ? ` · 智利时间 ${String(row.parameters.start_date)} 至 ${String(row.parameters.finish_date)}（含首尾）` : ""}{!row.proposed_price && !row.proposed_top_price && row.parameters.stock == null ? paramDisplay(row, plan.action) : ""}</td><td><strong className={`promotions-state state-${row.state.toLowerCase()}`}>{displayState(row.state)}</strong>{displayText(row.reason) && <p>{displayText(row.reason)}</p>}{displayText(row.warning) && <p className="promotions-warning">{displayText(row.warning)}</p>}</td></tr>)}</tbody></table></div>}
      {plan?.rows.some((row) => row.state === "UNKNOWN") && <p className="promotions-callout" role="status">存在结果未知的商品。不要重新预览或重发这些项目；使用“只读对账”核实实际状态。</p>}
    </section>}

    {confirmOpen && plan && <div className="promotions-dialog-backdrop" role="presentation"><section className="promotions-dialog" ref={confirmationDialogRef} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="promotion-confirm-title"><h2 id="promotion-confirm-title">确认逐项执行</h2><p>即将确认 {plan.rows.filter((row) => row.state === "READY").length} 项可执行商品；阻断项不会提交。每次仅处理一项，未知项不会自动重发。</p><div className="promotions-table-scroll"><table className="promotions-table"><thead><tr><th>商品</th><th>拟定参数</th><th>状态</th></tr></thead><tbody>{plan.rows.filter((row) => ["READY", "BLOCKED"].includes(row.state)).map((row) => <tr key={row.row_id}><td>{row.title || row.item_id}</td><td>{paramDisplay(row, plan.action)}</td><td>{displayState(row.state)}{row.reason ? ` · ${row.reason}` : ""}</td></tr>)}</tbody></table></div><footer><button type="button" className="promotions-button" disabled={busyPlanAction} onClick={() => setConfirmOpen(false)}>返回检查</button><button type="button" className="promotions-button promotions-primary" disabled={busyPlanAction} onClick={() => void confirmPlan()}>{busyPlanAction ? "确认中…" : "明确确认并执行"}</button></footer></section></div>}
  </main>;
}

function ProductCell({ item }: { item: Pick<CatalogItem, "item_id" | "title" | "thumbnail_url"> }) {
  const [imageFailed, setImageFailed] = useState(false);
  const src = safeThumbnail(item.thumbnail_url);
  return <div className="promotions-product">{src && !imageFailed ? <img src={src} alt="" loading="lazy" onError={() => setImageFailed(true)} /> : <span className="promotions-thumb-placeholder">无图</span>}<span><strong>{item.title || item.item_id}</strong><small>{item.item_id}</small></span></div>;
}

function Field({ label, type = "number", value, onChange }: { label: string; type?: string; value: string; onChange: (value: string) => void }) {
  return <label className="promotions-field">{label}<input type={type} min={type === "number" ? 1 : undefined} step={type === "number" ? 1 : undefined} value={value} onChange={(event) => onChange(event.target.value)} /></label>;
}
