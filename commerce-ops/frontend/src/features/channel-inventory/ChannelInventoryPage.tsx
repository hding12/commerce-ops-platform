import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useModalFocus } from "../../shared/hooks/useModalFocus";
import {
  confirmChannelPlan, fetchChannelAccounts, fetchChannelCatalog, fetchChannelPlan,
  fetchChannelPlans, newChannelInventoryKey, previewChannelInventory, readChannelInventory, reconcileChannelPlan,
} from "./channelInventoryApi";
import { buildTree, canWriteRow, dedupeSalesIdentities, filterRows, isDeleted, isPending, makeReadTargets, quantityOf, reasonForReadError, rowIdentity, safeImageUrl, salesItemLabel, salesOf, selectionStats, supportsChannelInventory, targetKey } from "./channelInventoryModel";
import type { CatalogRow, ChannelAccount, JsonRecord, Plan, TreeNode } from "./channelInventoryModel";
import "./channelInventory.css";

type SortKey = "sales" | "quantity" | "title";
type WriteIntent = { version: 1; actor: string; accountKey: string; kind: "preview" | "confirm" | "reconcile"; key: string; body: JsonRecord; planId?: string; expectedVersion?: number };
type RenderNode = { node: TreeNode; depth: number; expanded: boolean; rows: CatalogRow[] };
const PLAN_STATUS: Record<string, string> = { PREVIEW: "待发布者确认", QUEUED: "后台执行中", RUNNING: "后台执行中", SUCCEEDED: "已全部生效", PARTIAL: "部分成功", UNKNOWN: "待核对", FAILED: "执行失败" };
const ROW_STATUS: Record<string, string> = { READY: "待确认", SENDING: "正在执行", SUCCEEDED: "已生效", FAILED: "失败", UNKNOWN: "待核对", STALE: "渠道状态已变化", BLOCKED: "不可操作", UNCHANGED: "无需修改" };
function meta(name: string) { return typeof document === "undefined" ? "" : document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content || ""; }
function obj(value: unknown): JsonRecord { return value && typeof value === "object" && !Array.isArray(value) ? value as JsonRecord : {}; }
function arr(value: unknown): JsonRecord[] { return Array.isArray(value) ? value.filter((item): item is JsonRecord => !!item && typeof item === "object" && !Array.isArray(item)) : []; }
function string(value: unknown, fallback = "—") { return typeof value === "string" && value.trim() ? value : fallback; }
function variantDescription(row: CatalogRow) {
  const channel = obj(row.channel_inventory);
  const direct = [channel.display_label, channel.label, row.display_label, row.label].find((value) => typeof value === "string" && value.trim());
  if (typeof direct === "string") return direct;
  const attrs = row.attributes ?? row.variation_attributes ?? channel.attributes;
  const valueText = (value: unknown): string => {
    if (typeof value === "string" || typeof value === "number") return String(value);
    const entry = obj(value); return string(entry.value_name ?? entry.value ?? entry.name, "");
  };
  const parts = Array.isArray(attrs)
    ? attrs.map((item) => { const entry = obj(item); const name = string(entry.name ?? entry.label ?? entry.id, ""); const value = valueText(entry.value_name ?? entry.value ?? entry.value_id); return name && value ? `${name}: ${value}` : value || name; })
    : Object.entries(obj(attrs)).map(([name, value]) => `${name}: ${valueText(value)}`);
  return parts.filter(Boolean).join(" · ");
}
function when(value: unknown) { const date = new Date(String(value || "")); return Number.isNaN(date.getTime()) ? "时间未知" : date.toLocaleString("zh-CN"); }
function number(value: unknown) { return Number.isInteger(value) && Number(value) >= 0 ? new Intl.NumberFormat("es-CL").format(Number(value)) : "未知"; }
function intentKey(actor: string, account: string, kind: WriteIntent["kind"]) { return `commerce-ops:channel-inventory:${encodeURIComponent(actor)}:${encodeURIComponent(account)}:${kind}`; }
function readIntent(actor: string, account: string, kind: WriteIntent["kind"]): WriteIntent | { invalid: true } | null {
  try {
    const raw = sessionStorage.getItem(intentKey(actor, account, kind)); if (!raw) return null;
    const value = JSON.parse(raw) as WriteIntent;
    if (value.version !== 1 || value.actor !== actor || value.accountKey !== account || value.kind !== kind || typeof value.key !== "string" || !value.key) return { invalid: true };
    if (kind === "preview" && (!value.body || typeof value.body !== "object" || !(value.body as JsonRecord).targets)) return { invalid: true };
    if (kind !== "preview" && (typeof value.planId !== "string" || !value.planId)) return { invalid: true };
    return value;
  } catch { return { invalid: true }; }
}
function persistIntent(intent: WriteIntent) { sessionStorage.setItem(intentKey(intent.actor, intent.accountKey, intent.kind), JSON.stringify(intent)); }
function clearIntent(actor: string, account: string, kind: WriteIntent["kind"]) { sessionStorage.removeItem(intentKey(actor, account, kind)); }
function unwrapPlan(value: JsonRecord): Plan { return (value.plan && typeof value.plan === "object" ? value.plan : value) as Plan; }
function applyRead(row: CatalogRow, result: JsonRecord): CatalogRow {
  const reason = result.read_reason || result.reason;
  const readFailed = ["http_error", "stock_check_failed", "channel_read_failed", "read_failed"].includes(String(reason || ""));
  const channel: JsonRecord = {
    ...obj(row.channel_inventory), quantity: Number.isInteger(result.quantity) && Number(result.quantity) >= 0 ? Number(result.quantity) : null,
    can_write: result.can_write === true, read_failed: readFailed, reason: readFailed ? reasonForReadError(reason) : result.can_write === true ? "" : reasonForReadError(reason),
    observed_at: typeof result.observed_at === "string" ? result.observed_at : null,
    fingerprint: typeof result.fingerprint === "string" ? result.fingerprint : null,
    stock_identity: typeof result.stock_identity === "string" ? result.stock_identity : null,
    pending: result.pending === true, listing_status: result.listing_status, title: result.title, label: result.label,
    thumbnail: safeImageUrl(result.thumbnail) || row.thumbnail, family_id: result.family_id || row.family_id, family_name: result.family_name || row.family_name,
    price: result.price, currency_id: result.currency_id, user_product_id: result.user_product_id,
  };
  return { ...row, title: channel.title || row.title, label: channel.label || row.label, family_id: channel.family_id || row.family_id,
    family_name: channel.family_name || row.family_name, thumbnail: channel.thumbnail || row.thumbnail, channel_inventory: channel };
}
function statusFor(row: CatalogRow) {
  const raw = String(row.channel_inventory?.listing_status || row.listing_status || row.lifecycle_status || "").toLowerCase();
  if (isDeleted(row)) return { text: "已删除 · 只读", className: "is-deleted" };
  if (row.channel_inventory?.unsupported === true) return { text: "该渠道暂未支持店铺库存修改", className: "is-paused" };
  if (row.channel_inventory?.read_failed === true) return { text: quantityOf(row) === null ? "读取失败 · 库存未知" : "部分读取失败 · 当前只读", className: "is-paused" };
  if (row.channel_inventory?.can_write === false && quantityOf(row) !== null) return { text: "库存可见 · 当前不能修改", className: "is-paused" };
  if (row.channel_inventory?.can_write === false && quantityOf(row) === null) return { text: "库存未知 · 当前只读", className: "is-paused" };
  if (["paused", "inactive", "disabled"].includes(raw)) return { text: "已暂停", className: "is-paused" };
  if (isPending(row)) return { text: "待处理", className: "is-paused" };
  if (["active", "enabled", "published"].includes(raw)) return { text: "销售中", className: "is-active" };
  return { text: raw ? "状态待核对" : "状态未知", className: "" };
}
function quantityView(row: CatalogRow) {
  const value = quantityOf(row);
  return value === null ? { label: "未知", className: "is-unknown" } : value === 0 ? { label: "0 · 售罄", className: "is-zero" } : value <= 5 ? { label: `${value} · 低库存`, className: "is-low" } : { label: String(value), className: "" };
}
function imageFor(row: CatalogRow) { return safeImageUrl(row.channel_inventory?.thumbnail) || safeImageUrl(row.thumbnail); }
function rowImageCaption(row: CatalogRow) { return salesItemLabel(row); }
function makeTreeRows(tree: TreeNode[], collapsed: Set<string>): RenderNode[] {
  const result: RenderNode[] = [];
  for (const node of tree) {
    if (node.type === "family") {
      result.push({ node, depth: 0, expanded: !collapsed.has(node.key), rows: node.rows });
      if (collapsed.has(node.key)) continue;
      for (const item of node.children as TreeNode[]) {
        if (item.simple && item.children.length === 1 && !isDeleted(item.children[0] as CatalogRow)) result.push({ node: item, depth: 2, expanded: true, rows: item.rows });
        else {
          result.push({ node: item, depth: 1, expanded: !collapsed.has(item.key), rows: item.rows });
          if (!collapsed.has(item.key)) result.push({ node: item, depth: 2, expanded: true, rows: item.children as CatalogRow[] });
        }
      }
    } else if (node.simple && node.children.length === 1 && !isDeleted(node.children[0] as CatalogRow)) result.push({ node, depth: 2, expanded: true, rows: node.rows });
    else {
      result.push({ node, depth: 0, expanded: !collapsed.has(node.key), rows: node.rows });
      if (!collapsed.has(node.key)) result.push({ node, depth: 2, expanded: true, rows: node.children as CatalogRow[] });
    }
  }
  return result;
}
function safeRows(rows: CatalogRow[], account: ChannelAccount) { return supportsChannelInventory(account.channel) ? rows : rows.map((row) => ({ ...row, channel_inventory: { quantity: null, can_write: false, unsupported: true, reason: reasonForReadError("unsupported_account") } })); }
function readChunks(rows: CatalogRow[]) {
  const targets = makeReadTargets(rows); const chunks: typeof targets[] = [];
  for (let i = 0; i < targets.length; i += 20) chunks.push(targets.slice(i, i + 20));
  return chunks;
}
function channelMap(rows: CatalogRow[]) { return new Map(rows.map((row) => [targetKey(row.external_listing_id, row.external_member_id), row])); }

export function ChannelInventoryPage() {
  const actor = meta("app-actor");
  const currentRole = meta("app-role").trim().toLowerCase();
  const canEdit = ["editor", "publisher", "admin"].includes(currentRole);
  const canPublish = ["publisher", "admin"].includes(currentRole);
  const [accounts, setAccounts] = useState<ChannelAccount[]>([]);
  const [accountKey, setAccountKey] = useState("");
  const [catalog, setCatalog] = useState<CatalogRow[]>([]);
  const [loadingAccounts, setLoadingAccounts] = useState(true);
  const [loadingCatalog, setLoadingCatalog] = useState(false);
  const [error, setError] = useState("");
  const [statusMessage, setStatusMessage] = useState("正在读取可用渠道账号…");
  const [historyError, setHistoryError] = useState("");
  const [planHistory, setPlanHistory] = useState<Plan[]>([]);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [planSource, setPlanSource] = useState<"preview" | "history" | "recovery" | "">("");
  const [planAck, setPlanAck] = useState(false);
  const [planMessage, setPlanMessage] = useState("");
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<SortKey>("sales");
  const [lowOnly, setLowOnly] = useState(false);
  const [soldOutOnly, setSoldOutOnly] = useState(false);
  const [pendingOnly, setPendingOnly] = useState(false);
  const [modifiedOnly, setModifiedOnly] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [modified, setModified] = useState<Set<string>>(new Set());
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [bulkQuantity, setBulkQuantity] = useState("");
  const [reason, setReason] = useState("");
  const [operation, setOperation] = useState<"preview" | "confirm" | "reconcile" | "read" | null>(null);
  const [readFailures, setReadFailures] = useState<Record<string, string>>({});
  const [previewIntent, setPreviewIntent] = useState<WriteIntent | { invalid: true } | null>(null);
  const [confirmIntent, setConfirmIntent] = useState<WriteIntent | { invalid: true } | null>(null);
  const [reconcileIntent, setReconcileIntent] = useState<WriteIntent | { invalid: true } | null>(null);
  const [imagePreview, setImagePreview] = useState<{ url: string; caption: string } | null>(null);
  const imageDialogRef = useRef<HTMLElement | null>(null);
  const [copied, setCopied] = useState("");
  const [clockNow, setClockNow] = useState(() => Date.now());
  const generation = useRef(0);
  const planRequest = useRef(0);
  const accountsRef = useRef<ChannelAccount[]>([]);
  useModalFocus(Boolean(imagePreview), imageDialogRef, () => setImagePreview(null));

  const visibleCatalog = useMemo(() => filterRows(catalog, { query: search, low: lowOnly, soldout: soldOutOnly, pending: pendingOnly, modified: modifiedOnly ? modified : null }), [catalog, search, lowOnly, soldOutOnly, pendingOnly, modifiedOnly, modified]);
  const tree = useMemo(() => makeTreeRows(buildTree(visibleCatalog, sort), collapsed), [visibleCatalog, sort, collapsed]);
  const visibleKeys = useMemo(() => tree.flatMap((item) => item.depth === 2 ? item.rows.map(rowIdentity) : []), [tree]);
  const selectableVisibleRows = useMemo(() => catalog.filter((row) => visibleKeys.includes(rowIdentity(row)) && canWriteRow(row)), [catalog, visibleKeys]);
  const counts = useMemo(() => selectionStats(catalog, selected, visibleKeys), [catalog, selected, visibleKeys]);
  const account = accounts.find((item) => item.channel_account_key === accountKey) || null;
  const invalidIntent = [previewIntent, confirmIntent, reconcileIntent].some((value) => !!value && "invalid" in value);
  const unresolvedWrite = invalidIntent || !!confirmIntent || !!reconcileIntent;
  const currentPreviewIntent = previewIntent && !("invalid" in previewIntent) ? previewIntent : null;
  const previewExpiresAt = plan?.status === "PREVIEW" && typeof plan.expires_at === "string" ? Date.parse(plan.expires_at) : Number.NaN;
  const previewExpiryKnown = Number.isFinite(previewExpiresAt);
  const previewExpired = plan?.status === "PREVIEW" && previewExpiryKnown && clockNow >= previewExpiresAt;
  const previewExpiryUnknown = plan?.status === "PREVIEW" && !previewExpiryKnown;
  const canChangeCatalog = Boolean(actor && accountKey && canEdit && account && supportsChannelInventory(account.channel) && !operation && !unresolvedWrite && !currentPreviewIntent);
  const hasActiveItems = plan?.rows?.some((row) => ["UNKNOWN", "SENDING"].includes(String(row.status)));
  const canConfirmPlan = !!plan && plan.status === "PREVIEW" && previewExpiryKnown && !previewExpired && canPublish && ["preview", "history"].includes(planSource) && !confirmIntent && !operation;

  useEffect(() => {
    if (plan?.status !== "PREVIEW" || !Number.isFinite(previewExpiresAt)) return;
    setClockNow(Date.now());
    const timer = window.setInterval(() => setClockNow(Date.now()), 1000);
    const refreshClock = () => setClockNow(Date.now());
    window.addEventListener("focus", refreshClock);
    document.addEventListener("visibilitychange", refreshClock);
    return () => { window.clearInterval(timer); window.removeEventListener("focus", refreshClock); document.removeEventListener("visibilitychange", refreshClock); };
  }, [plan?.plan_id, plan?.status, previewExpiresAt]);

  const updateStatusAfterPlans = useCallback((rows: CatalogRow[], plans: Plan[]) => {
    const pending = new Set<string>();
    for (const candidate of plans) {
      if (!["RUNNING", "UNKNOWN", "PARTIAL"].includes(candidate.status)) continue;
      for (const planned of candidate.rows || []) if (["SENDING", "UNKNOWN"].includes(String(planned.status))) pending.add(targetKey(planned.item_id, planned.variation_id));
    }
    return rows.map((row) => ({ ...row, channel_inventory: { ...obj(row.channel_inventory), pending: pending.has(targetKey(row.external_listing_id, row.external_member_id)) } }));
  }, []);

  const readAccount = useCallback(async (requestedAccount: string, opts: { discardEdits?: boolean } = {}) => {
    if (!requestedAccount) return;
    const id = ++generation.current;
    ++planRequest.current;
    setAccountKey(requestedAccount); setLoadingCatalog(true); setError(""); setHistoryError(""); setStatusMessage("正在读取所选账号目录与库存…"); setCatalog([]); setPlanHistory([]); setPlan(null); setPlanSource(""); setPlanAck(false); setPlanMessage(""); setReadFailures({}); setSelected(new Set()); setCollapsed(new Set());
    if (opts.discardEdits !== false) { setDrafts({}); setModified(new Set()); }
    setOperation("read");
    try {
      const data = await fetchChannelCatalog(requestedAccount);
      if (id !== generation.current) return;
      if (obj(data.account).channel_account_key !== requestedAccount) throw new Error("渠道目录账号与当前所选账号不一致；已停止库存读取。");
      if (!Array.isArray(data.rows)) throw new Error("渠道目录格式暂不可用。");
      let rows = dedupeSalesIdentities(data.rows.filter((row): row is CatalogRow => !!row && typeof row === "object" && typeof (row as JsonRecord).row_key === "string") as CatalogRow[]);
      const selectedAccount = accountsRef.current.find((item) => item.channel_account_key === requestedAccount);
      rows = selectedAccount ? safeRows(rows, selectedAccount) : rows;
      if (selectedAccount && supportsChannelInventory(selectedAccount.channel)) {
        const chunks = readChunks(rows);
        const byIdentity = channelMap(rows);
        const failures: Record<string, string> = {};
        let cursor = 0;
        const worker = async () => {
          while (cursor < chunks.length) {
            const index = cursor++;
            const targets = chunks[index];
            if (!targets) break;
            try {
              const result = await readChannelInventory(requestedAccount, targets, newChannelInventoryKey());
              if (id !== generation.current) return;
              const received = new Set<string>();
              for (const live of arr(result.rows)) {
                received.add(targetKey(live.item_id, live.variation_id));
                const row = byIdentity.get(targetKey(live.item_id, live.variation_id));
                if (row) Object.assign(row, applyRead(row, live));
              }
              for (const target of targets) {
                const row = byIdentity.get(targetKey(target.item_id, target.variation_id));
                if (row && !received.has(targetKey(target.item_id, target.variation_id))) {
                  Object.assign(row, { ...row, channel_inventory: { ...obj(row.channel_inventory), quantity: null, can_write: false, read_failed: true, reason: "本次查询没有返回该销售项库存。" } });
                  failures[rowIdentity(row)] = "本次查询没有返回该销售项库存。";
                }
              }
            } catch (cause) {
              if (id !== generation.current) return;
              const message = cause instanceof Error ? cause.message : "渠道库存读取失败。";
              for (const target of targets) {
                const row = byIdentity.get(targetKey(target.item_id, target.variation_id));
                if (row) Object.assign(row, { ...row, channel_inventory: { ...obj(row.channel_inventory), quantity: null, can_write: false, read_failed: true, reason: message } });
                if (row) failures[rowIdentity(row)] = message;
              }
            }
          }
        };
        await Promise.all(Array.from({ length: Math.min(3, chunks.length) }, worker));
        setReadFailures(failures);
      }
      if (id !== generation.current) return;
      const initialTree = buildTree(rows);
      const initialCollapsed = new Set<string>();
      for (const node of initialTree) {
        if (node.type === "family") {
          initialCollapsed.add(node.key);
          for (const child of node.children as TreeNode[]) if (child.children.length && child.children.every((row) => isDeleted(row as CatalogRow))) initialCollapsed.add(child.key);
        } else if (node.children.length && node.children.every((row) => isDeleted(row as CatalogRow))) initialCollapsed.add(node.key);
      }
      setCollapsed(initialCollapsed);
      let plans: Plan[] = [];
      try { plans = await fetchChannelPlans(requestedAccount); }
      catch (cause) { setHistoryError(cause instanceof Error ? cause.message : "近期计划读取失败；目录仍可查看。 "); }
      if (id !== generation.current) return;
      rows = updateStatusAfterPlans(rows, plans);
      setPlanHistory(plans); setCatalog(rows);
      const enabledAccount = selectedAccount && supportsChannelInventory(selectedAccount.channel);
      setStatusMessage(enabledAccount ? `${data.rows.length} 个销售项目 · 近 30 日销量按账号授权显示；此处只修改店铺可售数量。` : `${data.rows.length} 个销售项目 · 该渠道暂未支持店铺库存修改。`);
      const intent = readIntent(actor, requestedAccount, "preview");
      const pendingConfirm = readIntent(actor, requestedAccount, "confirm");
      const pendingReconcile = readIntent(actor, requestedAccount, "reconcile");
      setPreviewIntent(intent); setConfirmIntent(pendingConfirm); setReconcileIntent(pendingReconcile);
      if (pendingConfirm && !("invalid" in pendingConfirm)) {
        setPlanMessage("正在只读核对上次确认结果…");
        try {
          const fetched = unwrapPlan(await fetchChannelPlan(requestedAccount, pendingConfirm.planId!));
          if (id !== generation.current) return;
          if (fetched.status === "PREVIEW") { setPlan({ ...fetched, status: "UNKNOWN" }); setPlanMessage("确认结果未知；原计划仍显示待确认，当前仅允许只读核对，不会再次确认。"); }
          else { setPlan(fetched); setPlanMessage(PLAN_STATUS[fetched.status] || "已读取原计划状态。"); clearIntent(actor, requestedAccount, "confirm"); setConfirmIntent(null); }
          setPlanSource("recovery");
        } catch (cause) { setPlanMessage(cause instanceof Error ? cause.message : "无法读取原确认计划；请安全重试此 GET。"); }
      } else if (pendingReconcile && !("invalid" in pendingReconcile)) {
        setPlanMessage("正在只读核对上次对账结果…");
        try {
          const fetched = unwrapPlan(await fetchChannelPlan(requestedAccount, pendingReconcile.planId!));
          if (id !== generation.current) return;
          setPlan(fetched); setPlanSource("recovery"); setPlanMessage(PLAN_STATUS[fetched.status] || "已读取原计划状态。");
          if (!hasUnknown(fetched)) { clearIntent(actor, requestedAccount, "reconcile"); setReconcileIntent(null); }
        } catch (cause) { setPlanMessage(cause instanceof Error ? cause.message : "无法读取原核对计划；请安全重试此 GET。"); }
      }
    } catch (cause) {
      if (id === generation.current) { setError(cause instanceof Error ? cause.message : "读取渠道目录失败。"); setStatusMessage("当前账号目录暂不可用；请重新查询。"); }
    } finally { if (id === generation.current) { setLoadingCatalog(false); setOperation(null); } }
  }, [actor, updateStatusAfterPlans]);

  useEffect(() => {
    const controller = new AbortController(); let current = true;
    setLoadingAccounts(true);
    fetchChannelAccounts(controller.signal).then((rows) => {
      if (!current) return;
      accountsRef.current = rows;
      setAccounts(rows);
      setStatusMessage(rows.length ? "选择一个账号以读取店铺销售项目。" : "当前没有可查看的渠道账号。");
      setLoadingAccounts(false);
      const firstAccount = rows.find(a=>a.channel_account_key===new URLSearchParams(window.location.search).get("account")) || rows[0];
      if (firstAccount) queueMicrotask(() => { if (current) void readAccount(firstAccount.channel_account_key); });
    }).catch((cause) => {
      if (!current) return;
      setError(cause instanceof Error ? cause.message : "读取渠道账号失败。"); setStatusMessage("渠道账号暂不可用。"); setLoadingAccounts(false);
    });
    return () => { current = false; controller.abort(); generation.current += 1; };
  }, [readAccount]);

  const markDraft = (row: CatalogRow, value: string) => {
    const key = rowIdentity(row); const original = quantityOf(row);
    setDrafts((current) => ({ ...current, [key]: value }));
    setModified((current) => { const next = new Set(current); if (original !== null && String(original) === value) next.delete(key); else next.add(key); return next; });
    setPlan(null); setPlanSource(""); setPlanAck(false);
  };
  const applyReadBatch = (rows: CatalogRow[], planRows: JsonRecord[]) => {
    const updates = new Map(planRows.filter((item) => ["SUCCEEDED", "UNCHANGED"].includes(String(item.status)) && Number.isInteger(obj(item.observed).quantity)).map((item) => [targetKey(item.item_id, item.variation_id), obj(item.observed)]));
    if (!updates.size) return rows;
    return rows.map((row) => {
      const observed = updates.get(targetKey(row.external_listing_id, row.external_member_id)); if (!observed) return row;
      const channel = { ...obj(row.channel_inventory), quantity: observed.quantity, observed_at: observed.observed_at || row.channel_inventory?.observed_at };
      return { ...row, channel_inventory: channel };
    });
  };
  const clearObservedDrafts = (planRows: JsonRecord[]) => {
    const keys = new Set(planRows.filter((item) => ["SUCCEEDED", "UNCHANGED"].includes(String(item.status)) && Number.isInteger(obj(item.observed).quantity)).map((item) => {
      const row = catalog.find((candidate) => targetKey(candidate.external_listing_id, candidate.external_member_id) === targetKey(item.item_id, item.variation_id));
      return row ? rowIdentity(row) : "";
    }).filter(Boolean));
    if (!keys.size) return;
    setDrafts((current) => { const next = { ...current }; keys.forEach((key) => delete next[key]); return next; });
    setModified((current) => { const next = new Set(current); keys.forEach((key) => next.delete(key)); return next; });
  };
  const loadHistory = async (requestedAccount = accountKey) => {
    if (!requestedAccount) return;
    try { const plans = await fetchChannelPlans(requestedAccount); if (requestedAccount !== accountKey) return; setPlanHistory(plans); setCatalog((current) => updateStatusAfterPlans(current, plans)); setHistoryError(""); }
    catch (cause) { if (requestedAccount === accountKey) setHistoryError(cause instanceof Error ? cause.message : "近期操作记录读取失败。"); }
  };
  const loadPlan = async (planId: string) => {
    if (!accountKey || !planId || operation) return;
    const seq = ++planRequest.current; setPlanMessage("正在只读查询计划状态…"); setOperation("read");
    try {
      const fetched = unwrapPlan(await fetchChannelPlan(accountKey, planId));
      if (seq !== planRequest.current) return;
      if (confirmIntent && !("invalid" in confirmIntent) && confirmIntent.planId === planId && fetched.status === "PREVIEW") {
        setPlan({ ...fetched, status: "UNKNOWN" }); setPlanMessage("确认结果仍未知；已读取到原计划。只能对该计划进行只读核对，不可重新确认。");
      } else { setPlan(fetched); setPlanMessage(PLAN_STATUS[fetched.status] || "计划状态已更新。"); }
      setPlanSource("history");
      if (fetched.status !== "PREVIEW" && confirmIntent && !("invalid" in confirmIntent) && confirmIntent.planId === planId) { clearIntent(actor, accountKey, "confirm"); setConfirmIntent(null); }
      if (!hasUnknown(fetched) && reconcileIntent && !("invalid" in reconcileIntent) && reconcileIntent.planId === planId) { clearIntent(actor, accountKey, "reconcile"); setReconcileIntent(null); }
      await loadHistory(accountKey);
    } catch (cause) { if (seq === planRequest.current) setPlanMessage(cause instanceof Error ? cause.message : "计划暂不可用；可重试只读查询。"); }
    finally { if (seq === planRequest.current) setOperation(null); }
  };

  const makePreviewBody = (keys: Set<string>) => {
    const targets = [...keys].flatMap((key) => {
      const row = catalog.find((candidate) => rowIdentity(candidate) === key); const raw = drafts[key]; const before = row && quantityOf(row);
      if (!row || !canWriteRow(row) || isDeleted(row) || before === null || before === undefined || !/^\d+$/.test(raw || "")) return [];
      const quantity = Number(raw); if (!Number.isSafeInteger(quantity) || quantity < 0 || quantity > 2_147_483_647) return [];
      return [{ item_id: String(row.external_listing_id), variation_id: row.external_member_id === null || row.external_member_id === undefined ? null : String(row.external_member_id), quantity, expected_quantity: before }];
    });
    if (!targets.length) throw new Error("请修改至少一个可安全编辑的销售项目，并输入非负整数目标数量。");
    if (targets.length > 100) throw new Error("一次最多预览 100 个销售项目，请分批操作。");
    if (new Set(targets.map((item) => targetKey(item.item_id, item.variation_id))).size !== targets.length) throw new Error("选择中包含重复的渠道库存身份，请刷新目录后重试。");
    const cleanReason = reason.trim(); if (!cleanReason || cleanReason.length > 500) throw new Error("请填写不超过 500 个字符的修改原因。");
    return { targets, reason: cleanReason };
  };
  const beginPreview = async (keys: Set<string>) => {
    if (!canChangeCatalog || !actor || !account) return;
    let body: ReturnType<typeof makePreviewBody>;
    try { body = makePreviewBody(keys); } catch (cause) { setError(cause instanceof Error ? cause.message : "目标数量无效。"); return; }
    let intent: WriteIntent;
    try {
      intent = { version: 1, actor, accountKey, kind: "preview", key: newChannelInventoryKey(), body };
      persistIntent(intent);
    } catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存原请求恢复记录；未发送预览。"); return; }
    setPreviewIntent(intent); setOperation("preview"); setError(""); setPlan(null); setPlanSource(""); setPlanAck(false); setPlanMessage("正在生成服务器预览…");
    try {
      const result = unwrapPlan(await previewChannelInventory(accountKey, body, intent.key));
      if (generation.current <= 0 || intent.accountKey !== accountKey) return;
      clearIntent(actor, accountKey, "preview"); setPreviewIntent(null); setPlan(result); setPlanSource("preview"); setPlanMessage("预览由服务端重新读取当前数量、库存模式与身份指纹；确认前请逐项核对。");
      await loadHistory(accountKey);
    } catch (cause) {
      const unknown = !!obj(cause).unknown;
      if (!unknown) { try { clearIntent(actor, accountKey, "preview"); setPreviewIntent(null); } catch { setError("请求明确失败，但原请求记录无法清除；请先刷新并核对。 "); } }
      setPlanMessage(cause instanceof Error ? cause.message : "预览结果未知。请检查计划记录；原请求 body/key 已保留。 ");
      if (unknown) setPreviewIntent(intent);
    } finally { setOperation(null); }
  };
  const recoverPreview = async () => {
    if (!currentPreviewIntent || operation || currentPreviewIntent.actor !== actor || currentPreviewIntent.accountKey !== accountKey) return;
    const intent = currentPreviewIntent; setOperation("preview"); setPlanMessage("正在以相同请求与幂等键恢复原预览…");
    try {
      const result = unwrapPlan(await previewChannelInventory(accountKey, intent.body as { targets: Array<{ item_id: string; variation_id: string | null; quantity: number; expected_quantity: number }>; reason: string }, intent.key));
      clearIntent(actor, accountKey, "preview"); setPreviewIntent(null); setPlan(result); setPlanSource("preview"); setPlanMessage("已恢复原预览；本操作尚未向渠道提交库存修改。"); await loadHistory(accountKey);
    } catch (cause) { setPlanMessage(cause instanceof Error ? cause.message : "原预览结果仍未知；请先查询计划记录。"); }
    finally { setOperation(null); }
  };
  const confirmPlan = async () => {
    if (!plan || plan.status !== "PREVIEW" || !actor || !accountKey || !Number.isInteger(plan.version)) return;
    const expiresAt = typeof plan.expires_at === "string" ? Date.parse(plan.expires_at) : Number.NaN;
    if (!Number.isFinite(expiresAt)) {
      setPlanAck(false);
      setPlanMessage("无法确认此预览的有效期，当前不能确认。请重新预览并核对最新库存。");
      return;
    }
    if (Date.now() >= expiresAt) {
      setPlanAck(false);
      setClockNow(Date.now());
      setPlanMessage("此预览已过期，不能确认。请重新预览并核对最新库存。");
      return;
    }
    if (!canConfirmPlan) return;
    if (!planAck) return;
    let intent: WriteIntent;
    try { intent = { version: 1, actor, accountKey, kind: "confirm", key: newChannelInventoryKey(), body: { expected_version: plan.version }, planId: plan.plan_id, expectedVersion: plan.version }; persistIntent(intent); }
    catch (cause) { setPlanMessage(cause instanceof Error ? cause.message : "无法保存原确认记录；请求未发送。"); return; }
    setConfirmIntent(intent); setOperation("confirm"); setPlanMessage("确认已提交；正在读取执行结果…");
    try {
      const result = unwrapPlan(await confirmChannelPlan(accountKey, plan.plan_id, plan.version, intent.key));
      if (accountKey !== intent.accountKey || result.plan_id !== intent.planId) return;
      setPlan(result); setPlanSource("history"); setPlanMessage(PLAN_STATUS[result.status] || "已返回执行状态。");
      if (result.status !== "PREVIEW") { clearIntent(actor, accountKey, "confirm"); setConfirmIntent(null); }
      clearObservedDrafts(result.rows || []); setCatalog((rows) => applyReadBatch(rows, result.rows || [])); await loadHistory(accountKey);
    } catch (cause) {
      setPlan({ ...plan, status: "UNKNOWN" }); setPlanSource("recovery"); setPlanMessage(`${cause instanceof Error ? cause.message : "请求未能确认。"} 确认结果仍未知；不会再次确认，请只读读取或核对原计划。`);
      try { const fetched = unwrapPlan(await fetchChannelPlan(accountKey, plan.plan_id)); if (accountKey === intent.accountKey) { setPlan(fetched.status === "PREVIEW" ? { ...fetched, status: "UNKNOWN" } : fetched); if (fetched.status !== "PREVIEW") { clearIntent(actor, accountKey, "confirm"); setConfirmIntent(null); } } }
      catch { /* retry GET remains available below */ }
    } finally { setOperation(null); }
  };
  const reconcilePlan = async () => {
    if (!plan || !accountKey || !actor || operation || !(plan.status === "UNKNOWN" || plan.status === "RUNNING" || hasActiveItems)) return;
    let intent = reconcileIntent && !("invalid" in reconcileIntent) && reconcileIntent.planId === plan.plan_id ? reconcileIntent : null;
    try {
      if (!intent) { intent = { version: 1, actor, accountKey, kind: "reconcile", key: newChannelInventoryKey(), body: {}, planId: plan.plan_id }; persistIntent(intent); setReconcileIntent(intent); }
    } catch (cause) { setPlanMessage(cause instanceof Error ? cause.message : "无法保存原核对记录；未发送请求。"); return; }
    setOperation("reconcile"); setPlanMessage("正在只读核对渠道库存；不会重新提交库存修改。");
    try {
      const result = unwrapPlan(await reconcileChannelPlan(accountKey, plan.plan_id, intent.key));
      setPlan(result); setPlanSource("history"); setPlanMessage(PLAN_STATUS[result.status] || "核对结果已更新。"); clearObservedDrafts(result.rows || []); setCatalog((rows) => applyReadBatch(rows, result.rows || []));
      if (!hasUnknown(result)) { clearIntent(actor, accountKey, "reconcile"); setReconcileIntent(null); clearIntent(actor, accountKey, "confirm"); setConfirmIntent(null); }
      await loadHistory(accountKey);
    } catch (cause) {
      setPlanMessage(cause instanceof Error ? cause.message : "核对请求结果未知。先只读读取原计划；不会重复确认。");
    } finally { setOperation(null); }
  };
  const retryReadRow = async (key: string) => {
    const row = catalog.find((item) => rowIdentity(item) === key); if (!row || !accountKey || operation || !row.external_listing_id) return;
    setOperation("read");
    try {
      const target = { item_id: String(row.external_listing_id), variation_id: row.external_member_id == null ? null : String(row.external_member_id) };
      const result = await readChannelInventory(accountKey, [target], newChannelInventoryKey());
      const live = arr(result.rows).find((item) => targetKey(item.item_id, item.variation_id) === targetKey(target.item_id, target.variation_id));
      if (!live) throw new Error("本次没有返回此销售项的库存结果。");
      setCatalog((rows) => rows.map((item) => rowIdentity(item) === key ? applyRead(item, live) : item));
      setReadFailures((current) => { const next = { ...current }; delete next[key]; return next; });
    } catch (cause) { setReadFailures((current) => ({ ...current, [key]: cause instanceof Error ? cause.message : "重读失败。" })); }
    finally { setOperation(null); }
  };

  const changeAccount = (next: string) => {
    if (!next || next === accountKey || operation) return;
    if (modified.size && !window.confirm("切换账号会丢弃尚未提交的目标数量。是否继续？")) return;
    if ((previewIntent || confirmIntent || reconcileIntent) && !window.confirm("切换账号会暂时隐藏当前账号的待核对计划；原恢复记录会保留。是否继续？")) return;
    void readAccount(next);
  };
  const refreshCatalog = () => {
    if (!accountKey || operation) return;
    if (modified.size && !window.confirm("刷新会丢弃尚未提交的目标数量。是否继续？")) return;
    void readAccount(accountKey);
  };
  const applyBulk = () => {
    if (!canChangeCatalog || !selected.size) return;
    if (!/^\d+$/.test(bulkQuantity) || !Number.isSafeInteger(Number(bulkQuantity)) || Number(bulkQuantity) > 2_147_483_647) { setError("统一数量必须为有效的非负整数。"); return; }
    setDrafts((current) => { const next = { ...current }; for (const row of catalog) if (selected.has(rowIdentity(row)) && canWriteRow(row)) next[rowIdentity(row)] = bulkQuantity; return next; });
    setModified((current) => { const next = new Set(current); for (const row of catalog) if (selected.has(rowIdentity(row)) && canWriteRow(row)) { const key = rowIdentity(row); if (quantityOf(row) === Number(bulkQuantity)) next.delete(key); else next.add(key); } return next; });
    setPlan(null); setPlanSource(""); setError("");
  };
  const toggleNodeSelection = (rows: CatalogRow[], checked: boolean) => setSelected((current) => { const next = new Set(current); for (const row of rows) if (canWriteRow(row)) { if (checked) next.add(rowIdentity(row)); else next.delete(rowIdentity(row)); } return next; });
  const selectVisible = (checked: boolean) => {
    toggleNodeSelection(selectableVisibleRows, checked);
  };
  const toggleCollapsed = (key: string) => setCollapsed((current) => { const next = new Set(current); if (next.has(key)) next.delete(key); else next.add(key); return next; });
  const copy = async (value: string) => {
    try { await navigator.clipboard.writeText(value); setCopied(value); window.setTimeout(() => setCopied(""), 1500); }
    catch { setError("复制失败；请手动选择并复制编号。"); }
  };
  const fetchPendingPlan = () => {
    const intent = confirmIntent && !("invalid" in confirmIntent) ? confirmIntent : reconcileIntent && !("invalid" in reconcileIntent) ? reconcileIntent : null;
    if (intent?.planId) void loadPlan(intent.planId);
  };

  const renderThumb = (row: CatalogRow, scope = "销售项目") => {
    const image = imageFor(row); const caption = rowImageCaption(row);
    return image ? <button className="ci-thumb-button" type="button" aria-label={`放大${scope}代表图：${caption}`} onClick={() => setImagePreview({ url: image, caption: `${scope}代表图 · ${caption}` })}><img src={image} alt="" loading="lazy" onError={(event) => { event.currentTarget.hidden = true; }} /></button> : <span className="ci-thumb-placeholder">未提供图</span>;
  };
  const renderIdentity = (row: CatalogRow, showIds = true) => {
    const variant = variantDescription(row);
    const title = string(row.channel_inventory?.title || row.family_name || row.title || row.label, "未命名销售项目");
    const sku = typeof row.internal_sku === "string" ? row.internal_sku : "";
    const memberId = typeof row.external_member_id === "string" || typeof row.external_member_id === "number" ? String(row.external_member_id) : "";
    const listingId = typeof row.external_listing_id === "string" ? row.external_listing_id : "";
    return <div className="ci-product">{renderThumb(row)}<div className="ci-product-copy"><strong>{title}</strong>{variant && variant !== title && <span>{variant}</span>}{sku && <small>SKU {sku}</small>}{memberId && <details className="ci-variant-id"><summary>规格 ID</summary><small>{memberId}</small><button className="ci-copy-id" type="button" onClick={() => void copy(memberId)}>{copied === memberId ? "规格 ID 已复制" : "复制规格 ID"}</button></details>}{showIds && listingId && <div className="ci-id-line"><small>{account?.channel === "paris" ? "Paris" : "ML"} {listingId}</small><button className="ci-copy-id" type="button" onClick={() => void copy(listingId)}>{copied === listingId ? "已复制" : "复制刊登编号"}</button></div>}</div></div>;
  };
  const renderParentCell = (node: TreeNode, expanded: boolean) => {
    const row = node.rows[0]; const image = row && imageFor(row); const title = node.title;
    const selectableRows = node.rows.filter((item) => visibleKeys.includes(rowIdentity(item)) && canWriteRow(item));
    const keys = selectableRows.map(rowIdentity); const selectedKeys = keys.filter((key) => selected.has(key));
    const quantityKnown = node.rows.map(quantityOf).filter((value): value is number => value !== null);
    const lowCount = quantityKnown.filter((value) => value <= 5).length; const unknown = node.rows.length - quantityKnown.length;
    const activeCount = node.rows.filter((item) => ["active", "enabled", "published"].includes(String(item.channel_inventory?.listing_status || item.listing_status || "").toLowerCase())).length;
    const pausedCount = node.rows.filter((item) => String(item.channel_inventory?.listing_status || item.listing_status).toLowerCase() === "paused").length;
    const summary = node.type === "family"
      ? `${new Set(node.rows.map((item) => item.listing_key)).size} 条链接 · ${node.rows.length} 个销售项 · ${unknown} 项库存未知`
      : `${node.rows.length} 个销售项 · ${activeCount} 个销售中${pausedCount ? ` · ${pausedCount} 个已暂停` : ""}${unknown ? ` · ${unknown} 个库存未知` : ""}`;
    return <><td className="ci-check-cell">{node.rows.some(canWriteRow) && <input type="checkbox" aria-label={`选择当前可见且可操作的项目：${title}`} disabled={keys.length === 0} title={keys.length === 0 ? "展开后可选择可见项目" : "仅选择当前可见项目"} checked={keys.length > 0 && selectedKeys.length === keys.length} ref={(element) => { if (element) element.indeterminate = selectedKeys.length > 0 && selectedKeys.length < keys.length; }} onChange={(event) => toggleNodeSelection(selectableRows, event.target.checked)} />}</td><td className={`ci-identity ci-identity-col ci-tree-identity ${node.type === "listing" ? "is-nested" : ""}`}><div className="ci-product">{image ? <button className="ci-thumb-button" type="button" aria-label={`放大${node.type === "family" ? "商品族" : "Listing"}代表图：${title}`} onClick={() => setImagePreview({ url: image, caption: `${node.type === "family" ? "商品族" : "Listing"}代表图 · ${title}` })}><img src={image} alt="" loading="lazy" /></button> : <span className="ci-thumb-placeholder">未提供图</span>}<div className="ci-product-copy"><button className="ci-tree-toggle" type="button" aria-expanded={expanded} onClick={() => toggleCollapsed(node.key)}>{title}</button>{node.type === "family" && <button className="ci-copy-id" type="button" onClick={() => void copy(node.key)}>{copied === node.key ? "Family ID 已复制" : `复制 Family ID ${node.key}`}</button>}{node.type === "listing" && row?.external_listing_id && <button className="ci-copy-id" type="button" onClick={() => void copy(String(row.external_listing_id))}>{copied === row.external_listing_id ? "MLCID 已复制" : `复制 MLCID ${row.external_listing_id}`}</button>}<small className="ci-tree-meta">{summary}</small></div></div></td><td><div className="ci-parent-availability">{lowCount ? <strong className="ci-quantity is-low">{lowCount} 项 ≤5</strong> : <span>无低库存项</span>}<small>已知 {quantityKnown.length}/{node.rows.length}</small>{unknown > 0 && <small className="ci-quantity is-unknown">{unknown} 项未知/异常</small>}</div></td><td>{node.sales === null ? "未知" : number(node.sales)}</td><td>{node.type === "family" ? "商品族" : "渠道 Listing"}</td><td /><td>{node.rows.some(isDeleted) && <span className="ci-status is-deleted">含已删除销售项</span>}</td></>;
  };

  return <main id="main" tabIndex={-1} className="channel-inventory-page" aria-busy={loadingAccounts || loadingCatalog}>
    <nav className="ci-crumb" aria-label="面包屑"><Link to="/">工作台</Link><span aria-hidden="true">/</span><Link to="/channel">渠道运营</Link><span aria-hidden="true">/</span><span aria-current="page">渠道库存</span></nav>
      <header className="ci-heading"><div><h1>渠道库存</h1></div><label className="ci-account-label">渠道账号<select value={accountKey} disabled={loadingAccounts || !!operation || !accounts.length} onChange={(event) => changeAccount(event.target.value)}><option value="">{loadingAccounts ? "正在载入账号…" : "选择渠道账号…"}</option>{accounts.map((item) => <option value={item.channel_account_key} key={item.channel_account_key}>{item.display_name} · {item.channel}</option>)}</select></label></header>
    <aside className="ci-scope-note" role="note"><span className="ci-scope-icon" aria-hidden="true">店</span><p><strong>仅修改店铺库存，本地库存不变。</strong>数量按每个销售项目的目标数量填写；包装按件、按套显示。</p></aside>
    <section className="ci-summary"><p role="status" aria-live="polite">{statusMessage}</p><button type="button" disabled={!accountKey || !!operation} onClick={refreshCatalog}>刷新渠道数据</button></section>
    {error && <p className="ci-alert" role="alert">{error}</p>}
    {(invalidIntent || previewIntent || confirmIntent || reconcileIntent) && <section className="ci-warning" role="alert"><strong>存在待恢复请求</strong><p>{invalidIntent ? "本地恢复记录无法验证；不会清除或重复请求。请读取计划历史并联系管理员核对。" : previewIntent ? "预览结果待核对。恢复仅重放相同预览 body/key，不会同步渠道；也可查看计划历史。" : "上次确认或核对结果未知。仅只读读取计划，不能再次确认或盲目重发。"}</p>{currentPreviewIntent && <button type="button" disabled={!!operation} onClick={() => void recoverPreview()}>使用相同请求恢复原预览</button>}{(confirmIntent || reconcileIntent) && <button type="button" disabled={!!operation} onClick={fetchPendingPlan}>只读读取待核对计划</button>}</section>}
    {loadingCatalog && <div className="ci-notice" role="status"><span className="ci-spinner" aria-hidden="true" />正在载入渠道目录和当前库存；载入完成前不能编辑。</div>}
    {account && !supportsChannelInventory(account.channel) && <p className="ci-warning">{account.channel} 暂未支持店铺库存修改；目录数据保持只读。</p>}
    {!loadingCatalog && accountKey && <section className="ci-controls" aria-label="目录筛选与排序"><label className="ci-search">搜索销售项目<input type="search" value={search} onChange={(event) => setSearch(event.target.value)} placeholder="商品、SKU 或渠道编号" autoComplete="off" /></label><label>排序<select value={sort} onChange={(event) => setSort(event.target.value as SortKey)}><option value="sales">近 30 日销量：高到低</option><option value="quantity">店铺可售：低到高</option><option value="title">名称：A 到 Z</option></select></label><div className="ci-filter-set" role="group" aria-label="状态筛选"><label><input type="checkbox" checked={lowOnly} onChange={(event) => setLowOnly(event.target.checked)} />低库存</label><label><input type="checkbox" checked={soldOutOnly} onChange={(event) => setSoldOutOnly(event.target.checked)} />售罄</label><label><input type="checkbox" checked={pendingOnly} onChange={(event) => setPendingOnly(event.target.checked)} />待处理</label><label><input type="checkbox" checked={modifiedOnly} onChange={(event) => setModifiedOnly(event.target.checked)} />已修改</label></div></section>}
    {!loadingCatalog && accountKey && <><div className="ci-selection-bar"><label className="ci-select-visible"><input type="checkbox" checked={selectableVisibleRows.length > 0 && selectableVisibleRows.every((row) => selected.has(rowIdentity(row)))} onChange={(event) => selectVisible(event.target.checked)} />选择当前可操作项目</label><span aria-live="polite">已选 {counts.count} 项（低库存 {counts.low}）</span>{counts.hidden > 0 && <span className="ci-muted">{counts.hidden} 项已选但被筛选或折叠</span>}{modified.size > 0 && <span className="ci-muted">已修改 {modified.size} 项</span>}</div><div className="ci-table-scroll" tabIndex={0} aria-label="渠道销售项目表格，可横向滚动"><table className="ci-table"><thead><tr><th className="ci-check-col"><span className="sr-only">选择</span></th><th className="ci-identity-col">商品 / 渠道链接</th><th>店铺可售</th><th>近 30 日销量</th><th>销售身份</th><th>库存目标</th><th>状态</th></tr></thead><tbody>
      {tree.length === 0 ? <tr><td colSpan={7} className="ci-empty">{catalog.length ? "没有符合条件的项目。" : "此账号当前没有渠道销售项目。"}</td></tr> : tree.map((item) => {
        if (item.depth < 2) return <tr key={`${item.node.type}:${item.node.key}:${item.depth}`} className={`ci-tree-row ${item.node.type === "family" ? "ci-tree-family" : "ci-tree-listing"} ${item.depth ? "is-nested" : ""}`}>{renderParentCell(item.node, item.expanded)}</tr>;
        return item.rows.map((row) => {
          const key = rowIdentity(row); const quantity = quantityView(row); const rowStatus = statusFor(row); const oldQuantity = quantityOf(row); const draftValue = Object.hasOwn(drafts, key) ? drafts[key] : oldQuantity === null ? "" : String(oldQuantity); const packUnits = Number(row.units_per_sale); const targetUnit = row.target_kind === "fixed_bundle" ? "套" : packUnits > 1 ? "套" : packUnits === 1 ? "件" : "单位"; const failed = row.channel_inventory?.read_failed === true;
          return <tr key={key} data-row-key={key} className={`${isDeleted(row) ? "ci-row-deleted" : ""} ${failed ? "ci-row-failed" : ""}`}><td className="ci-check-cell"><input type="checkbox" aria-label={`选择 ${salesItemLabel(row)}`} checked={selected.has(key)} disabled={!canWriteRow(row) || !!operation || unresolvedWrite || !!currentPreviewIntent} onChange={(event) => setSelected((current) => { const next = new Set(current); if (event.target.checked) next.add(key); else next.delete(key); return next; })} /></td><td className="ci-identity">{renderIdentity(row, item.node.simple !== false)}</td><td><span className={`ci-quantity ${quantity.className}`}>{quantity.label}</span>{typeof row.channel_inventory?.observed_at === "string" && <small className="ci-observed-time" title={when(row.channel_inventory.observed_at)}>查询 {new Date(row.channel_inventory.observed_at).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}</small>}</td><td>{salesOf(row) === null ? "未知" : number(salesOf(row))}</td><td className="ci-packaging"><strong>{string(row.packaging_name, row.target_kind === "fixed_bundle" ? "固定组合" : packUnits === 1 ? "按件" : packUnits > 1 ? `${packUnits} 件 / 套` : "渠道销售单位")}</strong>{(packUnits > 1 || row.target_kind === "fixed_bundle") && <small>{row.target_kind === "fixed_bundle" ? "按整套计数" : `${packUnits} 件计为 1 套`}</small>}</td><td><label className="ci-target"><input type="number" min="0" max="2147483647" step="1" inputMode="numeric" aria-label={`店铺库存目标：${salesItemLabel(row)}`} value={draftValue} disabled={!canChangeCatalog || !canWriteRow(row)} onChange={(event) => markDraft(row, event.target.value)} /><span>{targetUnit}</span></label></td><td><span className={`ci-status ${rowStatus.className}`}>{rowStatus.text}</span>{typeof row.channel_inventory?.reason === "string" && <small className="ci-blocked-reason">{row.channel_inventory.reason}</small>}{failed && <button type="button" className="ci-row-retry" disabled={!!operation} onClick={() => void retryReadRow(key)}>重新读取此项</button>}{modified.has(key) && <button type="button" className="ci-row-save" disabled={!canChangeCatalog || !canWriteRow(row)} onClick={() => void beginPreview(new Set([key]))}>保存此项预览</button>}</td></tr>;
        });
      })}
    </tbody></table></div>
    {canEdit && <section className="ci-dock" aria-label="批量设定店铺库存"><div className="ci-dock-copy"><strong>设定目标</strong><span className="ci-muted">每个销售项目目标数量（件/套），不是在原数量上累加。</span></div><label>统一数量<input type="number" min="0" step="1" value={bulkQuantity} disabled={!canChangeCatalog || !selected.size} onChange={(event) => setBulkQuantity(event.target.value)} /></label><label>修改原因<input type="text" maxLength={500} placeholder="简述本次调整原因" value={reason} onChange={(event) => setReason(event.target.value)} /></label><button type="button" disabled={!canChangeCatalog || !selected.size} onClick={applyBulk}>应用到已选</button><button type="button" disabled={!canChangeCatalog || !modified.size} onClick={() => void beginPreview(modified)}>预览改动</button></section>}
    </>}
    {historyError && <p className="ci-warning" role="status">近期计划读取失败：{historyError}</p>}
    {plan && <section className="ci-plan-panel" aria-label="预览与确认"><header className="ci-plan-head"><div><p className="ci-kicker">显式确认</p><h2>库存目标预览 · {PLAN_STATUS[plan.status] || "状态待核对"}</h2></div><button type="button" disabled={!!operation} onClick={() => setPlan(null)}>关闭</button></header><p className="ci-muted">{(plan.rows || []).length} 个项目 · 仅修改店铺库存，本地库存不变。固定组合按销售套数填写。{account?.channel !== "paris" && "因售罄暂停的链接补库存后可能由美客多恢复销售。"}</p><p>{previewExpired ? "此预览已过期，不能确认。请重新预览并核对最新库存。" : previewExpiryUnknown ? "无法确认此预览的有效期，当前不能确认。请重新预览并核对最新库存。" : planMessage || string(plan.reason, "")}</p><div className="ci-plan-rows">{(plan.rows || []).map((item, index) => { const catalogRow = catalog.find((candidate) => String(candidate.external_listing_id) === String(item.item_id) && String(candidate.external_member_id ?? "") === String(item.variation_id ?? "")); const label = catalogRow ? salesItemLabel(catalogRow) : [item.label || item.title || item.item_id || "销售项目", item.variation_id].filter(Boolean).map((value) => String(value)).join(" · "); const rowReason = reasonForReadError(item.reason); return <article className="ci-plan-row" key={String(item.row_id || `${item.item_id}-${item.variation_id}-${index}`)}><span>{label}{Array.isArray(item.affected_item_ids) && item.affected_item_ids.length > 1 && <small>共 {item.affected_item_ids.length} 条关联刊登共享库存</small>}</span><strong>{number(item.before_quantity)} → {number(item.target_quantity)}</strong><span>{ROW_STATUS[String(item.status)] || "状态待核对"}</span>{rowReason && <small>{rowReason}</small>}</article>; })}</div>{plan.status === "PREVIEW" && <><p className="ci-notice">服务器已重读库存模式、当前数量与渠道身份。确认后会按计划逐项提交，并回读结果。</p>{canPublish ? <label><input type="checkbox" checked={planAck} disabled={!!operation || previewExpired || previewExpiryUnknown} onChange={(event) => setPlanAck(event.target.checked)} />我已核对以上目标数量，确认修改店铺库存</label> : <p>编辑者可拟定；只有发布者或管理员可以确认。</p>}<button type="button" disabled={!canConfirmPlan || !planAck} onClick={() => void confirmPlan()}>确认同步到店铺</button></>}{["UNKNOWN", "RUNNING"].includes(plan.status) || hasActiveItems ? <><p className="ci-warning">结果待核对，不会再次确认。请先读取计划状态或进行只读核对。</p><button type="button" disabled={!!operation} onClick={() => void loadPlan(plan.plan_id)}>查询执行状态</button><button type="button" disabled={!!operation || !canPublish || !(plan.status === "UNKNOWN" || plan.status === "RUNNING" || hasActiveItems)} onClick={() => void reconcilePlan()}>核对未决结果</button>{!canPublish && <small>只有发布者或管理员可以提交渠道核对；你仍可只读查询计划状态。</small>}</> : null}{["SUCCEEDED", "PARTIAL", "FAILED"].includes(plan.status) && <p className="ci-notice">处理结果已保留。部分成功不会重发已成功行。</p>}</section>}
    {planHistory.length > 0 && <section className="ci-plan-history"><h2>近期操作记录</h2>{planHistory.slice(0, 10).map((entry) => <div className="ci-history-item" key={entry.plan_id}><span><strong>{PLAN_STATUS[entry.status] || "状态待核对"}</strong> · {when(entry.created_at)} · {entry.plan_id}</span><button type="button" disabled={!!operation} onClick={() => { setPlanSource("history"); setPlanAck(false); void loadPlan(entry.plan_id); }}>查看状态</button></div>)}</section>}
    {Object.keys(readFailures).length > 0 && <section className="ci-results"><h2>读取异常</h2><p>读取失败的销售项保持未知和只读；重新读取只请求单个销售项，不会覆盖其他目标草稿。</p><div className="ci-results-list">{Object.entries(readFailures).map(([key, message]) => <div className="ci-result-row" key={key}><span>{salesItemLabel(catalog.find((row) => rowIdentity(row) === key) || { row_key: key })}</span><span>{message}</span><button type="button" disabled={!!operation} onClick={() => void retryReadRow(key)}>重新读取</button></div>)}</div></section>}
    {imagePreview && <div className="ci-image-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setImagePreview(null); }}><section ref={imageDialogRef} tabIndex={-1} className="ci-image-modal" role="dialog" aria-modal="true" aria-label="商品图片预览"><header><button type="button" aria-label="关闭商品图片预览" onClick={() => setImagePreview(null)}>关闭</button></header><img src={imagePreview.url} alt={imagePreview.caption} /><p>{imagePreview.caption}</p></section></div>}
  </main>;
}

function hasUnknown(plan: Plan) { return plan.status === "UNKNOWN" || plan.status === "RUNNING" || (plan.rows || []).some((row) => ["UNKNOWN", "SENDING"].includes(String(row.status))); }

export default ChannelInventoryPage;
