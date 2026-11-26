import { useProductWorkspace } from "../../shared/components/productWorkspaceContext";
import { Link } from "react-router-dom";
import { useCallback, useEffect, useRef, useState, type SetStateAction } from "react";
import {
  confirmDistribution, createReallocation, fetchChannelSnapshot, fetchDistribution, fetchInventoryWorkspace,
  fetchSkuMovements, newInventoryRequestKey, postInventoryAction, previewDistribution,
  reconcileDistribution, type JsonRecord,
} from "./inventoryApi";
import {
  buildBatchItems, inventoryStorageKey, issueWarning, numberText, parseBatchDraft,
  parseInventoryInteger, reallocationBody, reviewReallocation, runBatch, safeDistributable, stocktakePreview, timeText,
  validateReason, type BatchDraft, type InventoryAction,
} from "./inventoryModel";
import "./productInventory.css";

type Sku = JsonRecord & { internal_sku: string; balance?: JsonRecord | null; availability?: JsonRecord | null };
type ChannelEntry = JsonRecord & { channel_account_key: string; quantity?: number | null; listing_key?: string | null; member_key?: string | null };
type ChannelAccount = { channel_account_key: string; account_label?: string; channel?: string };
type Plan = JsonRecord & { distribution_id: string; status: string; items?: JsonRecord[]; components?: JsonRecord[]; bundle_target?: JsonRecord | null };
type DistributionIntent = { version: 1; productKey: string; actor: string; kind: "preview" | "confirm" | "reconcile"; key: string; body: unknown; distributionId?: string };

const actionLabels: Record<InventoryAction, string> = { receive: "商品入库", issue: "商品出库", stocktake: "库存盘点", record_cost: "采购成本" };
const statusLabels: Record<string, string> = {
  PREVIEW: "等待确认", QUEUED: "排队中", RUNNING: "执行中", UNKNOWN: "结果待核对",
  SUCCEEDED: "已完成", FAILED: "已失败", NEEDS_REVIEW: "需要复核", blocked: "库存不足",
};

function object(value: unknown): JsonRecord { return value && typeof value === "object" && !Array.isArray(value) ? value as JsonRecord : {}; }
function array(value: unknown): JsonRecord[] { return Array.isArray(value) ? value.filter((item): item is JsonRecord => !!item && typeof item === "object" && !Array.isArray(item)) : []; }
function text(value: unknown, fallback = "—"): string { return typeof value === "string" && value.trim() ? value : fallback; }
function roleMeta(): { actor: string; role: string } {
  if (typeof document === "undefined") return { actor: "", role: "" };
  return { actor: document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content || "", role: document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content || "" };
}
function channelsFor(snapshot: JsonRecord, sku: string): ChannelEntry[] {
  const row = array(snapshot.skus).find((item) => item.internal_sku === sku);
  return array(row?.channels) as ChannelEntry[];
}
function channelLabel(accounts: ChannelAccount[], key: string): string {
  const account = accounts.find((item) => item.channel_account_key === key);
  return text(account?.account_label, key);
}
function unknownIntent(raw: string | null, productKey: string, actor: string): DistributionIntent | { invalid: true } | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as DistributionIntent;
    if (value.version !== 1 || value.productKey !== productKey || value.actor !== actor || !value.key || !["preview", "confirm", "reconcile"].includes(value.kind)) return { invalid: true };
    if (value.kind !== "preview" && !value.distributionId) return { invalid: true };
    return value;
  } catch { return { invalid: true }; }
}
function clearResolvedDistributionIntents(productKey: string, actor: string, distributionId: string) {
  for (const suffix of ["distribution-confirm-intent", "distribution-reconcile-intent"]) {
    const key = inventoryStorageKey(actor, productKey, suffix);
    const raw = sessionStorage.getItem(key);
    if (!raw) continue;
    try {
      const intent = JSON.parse(raw) as DistributionIntent;
      if (intent.productKey === productKey && intent.actor === actor && intent.distributionId === distributionId) sessionStorage.removeItem(key);
    } catch { /* malformed intent remains for visible fail-closed review */ }
  }
}

function stocktakeFloorError(sku: JsonRecord, target: number): string | null {
  const availability = object(sku.availability);
  const confirmed = availability.confirmed_allocated;
  const uncertain = availability.unknown_exposure;
  if (!Number.isSafeInteger(confirmed) || Number(confirmed) < 0 || !Number.isSafeInteger(uncertain) || Number(uncertain) < 0) return "渠道占用未知，请刷新核对后再盘点。";
  const floor = Number(confirmed) + Number(uncertain);
  return target < floor ? `${text(sku.internal_sku)}：盘点后库存不能低于已确认与不确定占用合计 ${floor} 件，请先减少占用。` : null;
}

function SkuScopeFilter({ value, onChange }: { value: "active" | "all"; onChange: (value: "active" | "all") => void }) {
  const [open, setOpen] = useState(false);
  const [highlight, setHighlight] = useState(value === "active" ? 0 : 1);
  const trigger = useRef<HTMLButtonElement>(null);
  const options = [{ value: "active", label: "活动 SKU" }, { value: "all", label: "包括归档 SKU" }] as const;
  const close = () => { setOpen(false); trigger.current?.focus(); };
  return <div className="pi-sku-scope" onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false); }}>
    <span className="pi-sku-scope-label" id="sku-scope-label">SKU 范围</span>
    <button ref={trigger} className="pi-sku-scope-trigger" type="button" role="combobox" aria-labelledby="sku-scope-label" aria-expanded={open}
      aria-controls="sku-scope-options" aria-haspopup="listbox" aria-activedescendant={open ? `sku-scope-${highlight}` : undefined}
      onClick={() => { setHighlight(value === "active" ? 0 : 1); setOpen(!open); }}
      onKeyDown={(event) => {
        if (event.key === "Escape") { if (open) { event.preventDefault(); event.stopPropagation(); close(); } return; }
        if (["ArrowDown", "ArrowUp", "Home", "End", " ", "Enter"].includes(event.key)) {
          event.preventDefault();
          if (!open) { setHighlight(event.key === "End" ? 1 : event.key === "Home" ? 0 : value === "active" ? 0 : 1); setOpen(true); }
          else if (event.key === "Enter" || event.key === " ") { onChange(options[highlight]!.value); close(); }
          else setHighlight(event.key === "Home" ? 0 : event.key === "End" ? 1 : event.key === "ArrowDown" ? Math.min(1, highlight + 1) : Math.max(0, highlight - 1));
        }
      }}>{options.find((option) => option.value === value)!.label}</button>
    {open && <ul className="pi-sku-scope-listbox" id="sku-scope-options" role="listbox" aria-labelledby="sku-scope-label">
      {options.map((option, index) => <li className={`pi-sku-scope-option${highlight === index ? " is-highlighted" : ""}`} key={option.value} id={`sku-scope-${index}`} role="option" aria-selected={value === option.value}
        onMouseDown={(event) => event.preventDefault()} onMouseEnter={() => setHighlight(index)} onClick={() => { onChange(option.value); close(); }}>{option.label}</li>)}
    </ul>}
  </div>;
}

export function ProductInventoryPage({ productKey }: { productKey: string }) {
  const embedded = useProductWorkspace();
  const identity = roleMeta();
  const [workspaceData, setWorkspaceData] = useState<JsonRecord | null>(null);
  const [workspaceProductKey, setWorkspaceProductKey] = useState("");
  const [channelData, setChannelData] = useState<JsonRecord | null>(null);
  const [channelProductKey, setChannelProductKey] = useState("");
  const [channelError, setChannelError] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const requestSeq = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const [search, setSearch] = useState("");
  const [accountFilter, setAccountFilter] = useState("all");
  const [skuFilter, setSkuFilter] = useState<"active" | "all">("active");
  const [pendingOnly, setPendingOnly] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [editorSku, setEditorSku] = useState<string | null>(null);
  const editorTrigger = useRef<HTMLButtonElement | null>(null);
  const editorCloseButton = useRef<HTMLButtonElement | null>(null);
  const [drawerMode, setDrawerMode] = useState<"edit" | "history">("edit");
  const [editorAction, setEditorAction] = useState<InventoryAction>("stocktake");
  const [value, setValue] = useState("");
  const [reason, setReason] = useState("");
  const [costCurrent, setCostCurrent] = useState(true);
  const [receipt, setReceipt] = useState("");
  const [movements, setMovements] = useState<JsonRecord[]>([]);
  const [historyBusy, setHistoryBusy] = useState(false);
  const [batchAction, setBatchAction] = useState<"receive" | "stocktake" | "record_cost">("stocktake");
  const [batchValues, setBatchValues] = useState<Record<string, string>>({});
  const [batchReason, setBatchReason] = useState("");
  const [batch, setBatch] = useState<BatchDraft | null>(null);
  const [batchError, setBatchError] = useState("");
  const [batchStatus, setBatchStatus] = useState("");
  const [distributionSkus, setDistributionSkus] = useState<string[]>([]);
  const [distributionValues, setDistributionValues] = useState<Record<string, string>>({});
  const [distributionReason, setDistributionReason] = useState("");
  const [plan, setPlan] = useState<Plan | null>(null);
  const [planProductKey, setPlanProductKey] = useState("");
  const [recoveryContext, setRecoveryContext] = useState("");
  const [distributionIntent, setDistributionIntent] = useState<DistributionIntent | { invalid: true } | null>(null);
  const [bundleEdit, setBundleEdit] = useState<ChannelEntry | null>(null);
  const [bundleQuantity, setBundleQuantity] = useState("");
  const [bundleReason, setBundleReason] = useState("");
  const [distributionError, setDistributionError] = useState("");
  const [operationError, setOperationError] = useState("");
  const [singlePreview, setSinglePreview] = useState<BatchDraft["items"][number] | null>(null);
  const [reallocationSku, setReallocationSku] = useState("");
  const [reallocationTargets, setReallocationTargets] = useState<Record<string, string>>({});
  const [reallocationReason, setReallocationReason] = useState("");
  const [reallocationReviewReady, setReallocationReviewReady] = useState(false);
  const [reallocationResult, setReallocationResult] = useState<JsonRecord | null>(null);
  const [reallocationError, setReallocationError] = useState("");
  const [reallocationIntent, setReallocationIntent] = useState<{ version: 1; productKey: string; actor: string; key: string; body: JsonRecord; invalid?: boolean } | null>(null);

  const batchStorageKey = inventoryStorageKey(identity.actor, productKey, "batch");
  const distributionStorageKey = inventoryStorageKey(identity.actor, productKey, "distribution-preview-intent");
  const confirmStorageKey = inventoryStorageKey(identity.actor, productKey, "distribution-confirm-intent");
  const reconcileStorageKey = inventoryStorageKey(identity.actor, productKey, "distribution-reconcile-intent");
  const reallocationStorageKey = inventoryStorageKey(identity.actor, productKey, "reallocation-intent");
  const currentProductKey = useRef(productKey);
  useEffect(() => { currentProductKey.current = productKey; }, [productKey]);
  const workspace = workspaceProductKey === productKey ? workspaceData : null;
  const channelSnapshot = channelProductKey === productKey ? channelData : null;
  const currentPlan = planProductKey === productKey ? plan : null;
  const setCurrentPlan = useCallback((next: SetStateAction<Plan | null>) => { setPlan(next); setPlanProductKey(productKey); }, [productKey, setPlan, setPlanProductKey]);
  const skus = array(workspace?.skus) as Sku[];
  const accounts = array(channelSnapshot?.accounts) as ChannelAccount[];
  const canWrite = object(workspace?.capabilities);
  const channelCapabilities = object(channelSnapshot?.capabilities);
  const activeEditorSku = skus.find((item) => item.internal_sku === editorSku) || null;
  const recoveryReady = recoveryContext === `${productKey}\u0000${identity.actor}`;
  const readonly = identity.role === "viewer" || !identity.actor || !recoveryReady;
  const freezeNewWrites = !!reallocationIntent || (distributionIntent !== null && ("invalid" in distributionIntent || distributionIntent.kind !== "preview"));

  const refresh = useCallback(async (showLoading = false) => {
    controller.current?.abort();
    const activeController = new AbortController();
    controller.current = activeController;
    const seq = ++requestSeq.current;
    if (showLoading) setLoading(true);
    setError("");
    // Clear stale channel facts before refreshing; local edits do not depend on remote reads.
    setChannelData(null); setChannelProductKey(productKey); setChannelError("");
    void fetchChannelSnapshot(productKey, { signal: activeController.signal }).then((data) => {
      if (activeController.signal.aborted || seq !== requestSeq.current) return;
      setChannelData(data); setChannelProductKey(productKey); setChannelError("");
    }).catch((cause) => {
      if (activeController.signal.aborted || seq !== requestSeq.current) return;
      setChannelData(null); setChannelProductKey(productKey);
      setChannelError(cause instanceof Error ? cause.message : "渠道库存查询失败。");
    });
    try {
      const data = await fetchInventoryWorkspace(productKey, { signal: activeController.signal });
      if (activeController.signal.aborted || seq !== requestSeq.current) return;
      setWorkspaceData(data); setWorkspaceProductKey(productKey);
      setSelected((current) => current.filter((sku) => array(data.skus).some((row) => row.internal_sku === sku && row.status !== "archived")));
      setNotice("工作区已从服务端重新读取。");
    } catch (cause) {
      if (activeController.signal.aborted || seq !== requestSeq.current) return;
      setError(cause instanceof Error ? cause.message : "库存工作区载入失败。");
      setWorkspaceData(null); setWorkspaceProductKey(productKey);
    } finally {
      if (!activeController.signal.aborted && seq === requestSeq.current) setLoading(false);
    }
  }, [productKey, setLoading, setError, setWorkspaceData, setWorkspaceProductKey, setChannelData, setChannelProductKey, setChannelError, setSelected, setNotice]);

  useEffect(() => {
    const storedBatch = (() => {
      try { return parseBatchDraft(sessionStorage.getItem(batchStorageKey), productKey, identity.actor); }
      catch { queueMicrotask(() => setBatchError("无法读取本地库存恢复记录；写操作已停止。")); return { version: 1 as const, productKey, actor: identity.actor, items: [], invalid: true }; }
    })();
    queueMicrotask(() => setBatch(storedBatch));
    const storedIntent = (() => {
      try {
        const pendingConfirm = sessionStorage.getItem(confirmStorageKey);
        const pendingReconcile = sessionStorage.getItem(reconcileStorageKey);
        return unknownIntent(pendingConfirm || pendingReconcile || sessionStorage.getItem(distributionStorageKey), productKey, identity.actor);
      }
      catch { queueMicrotask(() => setDistributionError("无法读取本地分配恢复记录；写操作已停止。")); return { invalid: true as const }; }
    })();
    queueMicrotask(() => setDistributionIntent(storedIntent));
    try {
      const rawReallocation = sessionStorage.getItem(reallocationStorageKey);
      if (!rawReallocation) queueMicrotask(() => setReallocationIntent(null));
      else {
        const parsed = JSON.parse(rawReallocation) as { version?: number; productKey?: string; actor?: string; key?: string; body?: JsonRecord };
        if (parsed.version !== 1 || parsed.productKey !== productKey || parsed.actor !== identity.actor || !parsed.key || !parsed.body || parsed.body.action !== "create") {
          queueMicrotask(() => setReallocationIntent({ version: 1, productKey, actor: identity.actor, key: "", body: {}, invalid: true }));
        } else queueMicrotask(() => setReallocationIntent(parsed as { version: 1; productKey: string; actor: string; key: string; body: JsonRecord }));
      }
    } catch { queueMicrotask(() => setReallocationIntent({ version: 1, productKey, actor: identity.actor, key: "", body: {}, invalid: true })); }
    queueMicrotask(() => setRecoveryContext(`${productKey}\u0000${identity.actor}`));
    queueMicrotask(() => { void refresh(true); });
    return () => { controller.current?.abort(); requestSeq.current += 1; };
  }, [batchStorageKey, confirmStorageKey, distributionStorageKey, reconcileStorageKey, reallocationStorageKey, identity.actor, productKey, refresh]);

  useEffect(() => {
    if (!distributionIntent || "invalid" in distributionIntent || distributionIntent.productKey !== productKey || distributionIntent.kind === "preview" || !distributionIntent.distributionId) return;
    let cancelled = false;
    void fetchDistribution(productKey, distributionIntent.distributionId).then((value) => {
      if (cancelled || value.distribution_id !== distributionIntent.distributionId) return;
      setCurrentPlan(value as Plan);
      setDistributionIntent(null);
      if (typeof value.distribution_id === "string") {
        try { clearResolvedDistributionIntents(productKey, identity.actor, value.distribution_id); } catch { setDistributionError("计划状态已回读，但本地恢复标记无法清除；请勿再次确认。 "); }
      }
    }).catch((cause) => { if (!cancelled) setDistributionError(cause instanceof Error ? cause.message : "计划状态暂不可用。请稍后只读核对。"); });
    return () => { cancelled = true; };
  }, [distributionIntent, identity.actor, productKey, setCurrentPlan]);

  useEffect(() => {
    if (planProductKey !== productKey || !plan || !["QUEUED", "RUNNING"].includes(plan.status)) return;
    let stopped = false;
    const timer = window.setTimeout(() => {
      void fetchDistribution(productKey, plan.distribution_id).then((next) => {
        if (!stopped && next.distribution_id === plan.distribution_id) setCurrentPlan(next as Plan);
      }).catch((cause) => {
        if (!stopped) setCurrentPlan((current) => current?.distribution_id === plan.distribution_id ? { ...current, status: "UNKNOWN", poll_error: cause instanceof Error ? cause.message : "无法读取状态" } : current);
      });
    }, 4000);
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [plan, planProductKey, productKey, setCurrentPlan]);

  const filteredSkus = (() => {
    const query = search.trim().toLocaleLowerCase();
    return skus.filter((sku) => {
      if (skuFilter === "active" && sku.status === "archived") return false;
      if (accountFilter !== "all" && !channelsFor(channelSnapshot || {}, sku.internal_sku).some((row) => row.channel_account_key === accountFilter)) return false;
      if (pendingOnly && array(channelSnapshot?.skus).find((row) => row.internal_sku === sku.internal_sku)?.pending_distribution !== true) return false;
      return !query || `${sku.internal_sku} ${text(sku.variant_label, "")}`.toLocaleLowerCase().includes(query);
    });
  })();

  const persistBatch = (draft: BatchDraft) => {
    try { sessionStorage.setItem(batchStorageKey, JSON.stringify(draft)); setBatchError(""); }
    catch { throw new Error("无法安全保存本批恢复记录，未发送请求。"); }
  };
  const enterBusy = () => {
    if (busyRef.current) return false;
    busyRef.current = true;
    setBusy(true);
    return true;
  };
  const leaveBusy = () => { busyRef.current = false; setBusy(false); };

  const submitBatch = async (draft: BatchDraft) => {
    if (currentProductKey.current !== productKey || draft.productKey !== productKey || draft.actor !== identity.actor) return;
    if (!enterBusy()) return;
    try {
      const result = await runBatch(draft, async (bodyText, key) => {
        const body = JSON.parse(bodyText) as JsonRecord;
        return postInventoryAction(productKey, { body, key });
      }, persistBatch, () => currentProductKey.current === productKey);
      if (currentProductKey.current !== productKey) return;
      setBatch({ ...result, refreshed: false });
      if (result.items.every((item) => item.status === "succeeded")) {
        try { sessionStorage.removeItem(batchStorageKey); setBatch(null); setSelected([]); setBatchStatus("操作已逐项保存，正在重新读取服务端库存和流水。"); }
        catch { setBatchStatus("所有操作已完成，但恢复记录无法清除；请刷新核对且不要重复提交。"); }
        await refresh(true);
      } else {
        setBatchStatus(result.items.find((item) => item.status !== "succeeded")?.status === "unknown"
          ? "本项结果未知，后续行已停止。刷新核对后只能使用同一请求体与幂等键继续。"
          : "本批次已停止。成功行不会重发，失败项及后续行未执行。刷新核对后再决定是否放弃。");
      }
    } catch (cause) { setBatchError(cause instanceof Error ? cause.message : "库存操作未完成。"); }
    finally { leaveBusy(); }
  };

  const prepareSingle = () => {
    if (!activeEditorSku || readonly || batch) return;
    const reasonError = validateReason(reason);
    if (reasonError) { setOperationError(reasonError); return; }
    const parsed = parseInventoryInteger(value, editorAction === "stocktake" ? 0 : 1);
    if (!parsed.ok) { setOperationError(parsed.message); return; }
    if (editorAction === "stocktake") { const warning = stocktakeFloorError(activeEditorSku, parsed.value); if (warning) { setOperationError(warning); return; } }
    const values = { [activeEditorSku.internal_sku]: String(parsed.value) };
    const built = buildBatchItems({ skus: [activeEditorSku], action: editorAction === "issue" ? "receive" : editorAction, values, reason, makeKey: newInventoryRequestKey });
    if (!built.ok) { setOperationError(built.message); return; }
    const item = built.items.at(0);
    if (!item) { setOperationError("无法准备该库存请求，请刷新后重试。"); return; }
    if (editorAction === "issue") {
      const warning = issueWarning(parsed.value, object(activeEditorSku.balance).on_hand, activeEditorSku.availability);
      if (warning) { setOperationError(warning); return; }
      item.body.action = "issue";
      item.bodyText = JSON.stringify(item.body);
    }
    if (editorAction === "record_cost") {
      item.body = { ...item.body, receipt_reference: receipt.trim() || undefined, set_as_current: costCurrent } as BatchDraft["items"][number]["body"];
      if (!receipt.trim()) delete item.body.receipt_reference;
      item.bodyText = JSON.stringify(item.body);
    }
    setOperationError("");
    setSinglePreview({ ...item, key: "preview" });
  };

  const confirmSingle = () => {
    if (!singlePreview || busy || batch || readonly) return;
    const draft: BatchDraft = { version: 1, productKey, actor: identity.actor, items: [{ ...singlePreview, key: newInventoryRequestKey() }] };
    try { persistBatch(draft); setBatch(draft); setSinglePreview(null); void submitBatch(draft); }
    catch (cause) { setOperationError(cause instanceof Error ? cause.message : "无法保存恢复记录，未发送请求。"); }
  };

  const resumeBatch = () => {
    if (!batch || batch.invalid || readonly || batch.items.some((item) => item.status === "failed")) return;
    if (!batch.refreshed) { setBatchError("请先刷新工作区并核对当前库存，再恢复同一批次。"); return; }
    void submitBatch(batch);
  };

  const discardBatch = () => {
    if (!batch || !batch.refreshed || busy) return;
    if (!window.confirm("放弃此批次未执行的操作？已成功行保留；未执行行不会发送。")) return;
    try { sessionStorage.removeItem(batchStorageKey); setBatch(null); setBatchError(""); setBatchStatus("已放弃未执行部分；服务端已成功行保持不变。"); }
    catch { setBatchError("无法清除本地批次标记，请勿继续写入。"); }
  };

  const openEditor = (sku: Sku, action: InventoryAction, trigger: HTMLButtonElement) => {
    if (batch || busy || readonly) return;
    editorTrigger.current = trigger;
    setEditorSku(sku.internal_sku); setDrawerMode("edit"); setSinglePreview(null); setEditorAction(action); setValue(""); setReason(""); setOperationError(""); setMovements([]);
  };

  const loadMovements = async (sku: string) => {
    if (currentProductKey.current !== productKey) return;
    setHistoryBusy(true);
    try {
      const result = await fetchSkuMovements(productKey, sku);
      if (currentProductKey.current === productKey) setMovements(array(result) as JsonRecord[]);
    }
    catch (cause) { if (currentProductKey.current === productKey) setOperationError(cause instanceof Error ? cause.message : "库存流水读取失败。"); }
    finally { setHistoryBusy(false); }
  };

  const refreshForBatch = async () => {
    await refresh(true);
    setBatch((current) => current ? { ...current, refreshed: true } : current);
    setBatchStatus("工作区已刷新。核对库存、余额版本和成功行后，可用同一批次请求恢复。");
  };

  const addToDistribution = (sku: string) => {
    if (!distributionSkus.includes(sku)) setDistributionSkus((current) => [...current, sku]);
  };
  const allTargetFields = distributionSkus.flatMap((sku) => channelsFor(channelSnapshot || {}, sku)
    .filter((row) => row.packaging_kind !== "fixed_bundle" && row.fixedBundle !== true)
    .map((row) => ({ sku, row, field: `${sku}\u0000${row.channel_account_key}\u0000${row.listing_key || ""}\u0000${row.member_key || ""}` })));

  const startDistributionPreview = () => {
    if (!channelSnapshot || !channelCapabilities.preview || readonly || busy) return;
    const reasonError = validateReason(distributionReason);
    if (reasonError) { setDistributionError(reasonError); return; }
    const rows = distributionSkus.map((sku) => ({
      internal_sku: sku,
      targets: channelsFor(channelSnapshot, sku).filter((row) => row.packaging_kind !== "fixed_bundle" && row.fixedBundle !== true)
        .filter((row) => row.can_sync === true && row.status === "ok" && typeof row.listing_key === "string" && typeof row.member_key === "string")
        .map((row) => ({ channel_account_key: row.channel_account_key, listing_key: row.listing_key, member_key: row.member_key, quantity: Number(distributionValues[`${sku}\u0000${row.channel_account_key}\u0000${row.listing_key || ""}\u0000${row.member_key || ""}`]) })),
    }));
    const bad = rows.find((row) => row.targets.length === 0 || row.targets.some((target) => !Number.isInteger(target.quantity) || target.quantity < 0));
    if (bad) { setDistributionError(`SKU ${bad.internal_sku} 有不可调整链接或数量未填写，请检查后再预览。`); return; }
    const body = { reason: distributionReason.trim(), rows };
    const intent: DistributionIntent = { version: 1, productKey, actor: identity.actor, kind: "preview", key: newInventoryRequestKey(), body };
    try { sessionStorage.setItem(distributionStorageKey, JSON.stringify(intent)); }
    catch { setDistributionError("无法保存原请求恢复记录，未发送预览请求。"); return; }
    setDistributionIntent(intent);
    void runPreview(intent);
  };

  const runPreview = async (intent: DistributionIntent) => {
    if (currentProductKey.current !== productKey || intent.productKey !== productKey || intent.actor !== identity.actor) return;
    if (!enterBusy()) return;
    try {
      const result = await previewDistribution(productKey, { body: intent.body, key: intent.key });
      if (currentProductKey.current !== productKey) return;
      if (typeof result.distribution_id !== "string" || typeof result.status !== "string") throw Object.assign(new Error("预览响应不完整；按原请求核对，不要另建预览。"), { unknown: true });
      setCurrentPlan(result as Plan); setDistributionIntent(null); setDistributionError("");
      try { sessionStorage.removeItem(distributionStorageKey); } catch { setDistributionError("预览已保存，但本地恢复标记无法清除；请刷新后核对计划。"); }
    } catch (cause) {
      if (currentProductKey.current !== productKey) return;
      const errorCause = cause as { unknown?: boolean; message?: string };
      if (!errorCause.unknown) {
        try { sessionStorage.removeItem(distributionStorageKey); setDistributionIntent(null); } catch { setDistributionError("请求明确失败，但本地原请求记录无法清除；禁止开始另一个预览。"); }
      }
      setDistributionError(errorCause.message || "预览结果未知；请使用已保存的同一 body/key 恢复。");
    } finally { leaveBusy(); }
  };

  const recoverPreview = () => {
    if (!distributionIntent || "invalid" in distributionIntent || distributionIntent.kind !== "preview" || busy) return;
    void runPreview(distributionIntent);
  };

  const beginDistributionMutation = async (kind: "confirm" | "reconcile", target: Plan) => {
    if (currentProductKey.current !== productKey) return;
    if (busy || !channelCapabilities.confirm || !target.distribution_id) return;
    if (kind === "confirm" && target.status !== "PREVIEW") return;
    if (kind === "reconcile" && target.status !== "UNKNOWN") return;
    const intent: DistributionIntent = { version: 1, productKey, actor: identity.actor, kind, key: newInventoryRequestKey(), body: {}, distributionId: target.distribution_id };
    const intentStorageKey = kind === "confirm" ? confirmStorageKey : reconcileStorageKey;
    try { sessionStorage.setItem(intentStorageKey, JSON.stringify(intent)); }
    catch { setDistributionError("无法保存原请求恢复记录，未发送确认或核对请求。"); return; }
    if (!enterBusy()) return;
    try {
      const result = kind === "confirm"
        ? await confirmDistribution(productKey, target.distribution_id, intent.key)
        : await reconcileDistribution(productKey, target.distribution_id, intent.key);
      if (currentProductKey.current !== productKey) return;
      if (result.distribution_id !== target.distribution_id || typeof result.status !== "string") throw Object.assign(new Error("响应不完整，结果待核对。"), { unknown: true });
      setCurrentPlan(result as Plan); setDistributionError("");
      try { sessionStorage.removeItem(intentStorageKey); } catch { setDistributionError("状态已返回，但恢复标记无法清除；请勿再次提交。"); }
      if (result.status === "SUCCEEDED") await refresh(true);
    } catch (cause) {
      if (currentProductKey.current !== productKey) return;
      const err = cause as { unknown?: boolean; message?: string };
      setCurrentPlan({ ...target, status: "UNKNOWN", poll_error: err.message || "请求结果未知" });
      setDistributionError(kind === "confirm" ? "确认结果未知；仅可读取计划状态或执行只读核对，不能再次确认。" : "核对请求结果未知；先只读获取计划状态。 ");
      if (!err.unknown) { try { sessionStorage.removeItem(intentStorageKey); } catch { /* the visible error remains */ } }
    } finally { leaveBusy(); }
  };

  const loadPlan = async (id: string) => {
    setDistributionError("");
    try {
      const result = await fetchDistribution(productKey, id);
      if (currentProductKey.current !== productKey) return;
      if (result.distribution_id !== id || typeof result.status !== "string") throw new Error("计划状态响应不完整。");
      setCurrentPlan(result as Plan);
      clearResolvedDistributionIntents(productKey, identity.actor, id);
      setDistributionIntent(null);
    } catch (cause) { if (currentProductKey.current === productKey) setDistributionError(cause instanceof Error ? cause.message : "计划状态暂不可用。"); }
  };

  const restoreRecentPlan = async (id: string) => { await loadPlan(id); };

  const beginBundleDistribution = async () => {
    const row = bundleEdit;
    if (!channelSnapshot || !channelCapabilities.preview || !row?.can_adjust_bundle || !row.listing_key || !row.member_key || busy || readonly) return;
    const parsed = parseInventoryInteger(bundleQuantity);
    if (!parsed.ok) { setDistributionError(parsed.message); return; }
    const reasonError = validateReason(bundleReason);
    if (reasonError) { setDistributionError(reasonError); return; }
    const body = { target_kind: "fixed_bundle", reason: bundleReason.trim(), bundle_target: { channel_account_key: row.channel_account_key, listing_key: row.listing_key, member_key: row.member_key, quantity: parsed.value } };
    const intent: DistributionIntent = { version: 1, productKey, actor: identity.actor, kind: "preview", key: newInventoryRequestKey(), body };
    try { sessionStorage.setItem(distributionStorageKey, JSON.stringify(intent)); }
    catch { setDistributionError("无法保存原请求恢复记录，未发送预览请求。"); return; }
    setDistributionIntent(intent);
    await runPreview(intent);
  };

  const prepareReallocation = () => {
    const sku = skus.find((item) => item.internal_sku === reallocationSku);
    if (!sku || !workspace || !canWrite.reallocate || readonly || batch || reallocationIntent) return;
    const allocations = array(sku.allocations).map((item) => ({
      channel_account_key: String(item.channel_account_key || ""), account_label: typeof item.account_label === "string" ? item.account_label : undefined,
      confirmed_quantity: item.confirmed_quantity, unknown_exposure_quantity: item.unknown_exposure_quantity,
    }));
    const review = reviewReallocation({ onHand: object(sku.balance).on_hand, accounts: allocations, targets: reallocationTargets });
    if (!review.ok) { setReallocationError(review.message); setReallocationReviewReady(false); return; }
    if (review.steps.length === 0) { setReallocationError("目标数量与当前一致，没有需要调整的账号。"); setReallocationReviewReady(false); return; }
    if (review.over) { setReallocationError(`目标确认占用 ${numberText(review.targetTotal)} 加不确定占用 ${numberText(review.unknownTotal)} 超过总库存 ${numberText(object(sku.balance).on_hand)}。`); setReallocationReviewReady(false); return; }
    try {
      const body = reallocationBody(sku.internal_sku, reallocationReason, review.steps.map((step) => ({ channel_account_key: step.channel_account_key, target: step.target })));
      setReallocationResult({ _review: review, _body: body });
      setReallocationReviewReady(true); setReallocationError("");
    } catch (cause) { setReallocationError(cause instanceof Error ? cause.message : "重分配请求无效。"); }
  };

  const selectReallocationSku = (skuKey: string) => {
    setReallocationSku(skuKey); setReallocationReviewReady(false); setReallocationResult(null); setReallocationError("");
    const sku = skus.find((item) => item.internal_sku === skuKey);
    const targets = Object.fromEntries(array(sku?.allocations).map((row) => [String(row.channel_account_key || ""), Number.isInteger(row.confirmed_quantity) ? String(row.confirmed_quantity) : ""]));
    setReallocationTargets(targets);
  };

  const confirmReallocation = async () => {
    if (currentProductKey.current !== productKey) return;
    const reviewBody = object(reallocationResult)._body as JsonRecord | undefined;
    if (!reviewBody || !reallocationReviewReady || busy || readonly || reallocationIntent) return;
    const intent = { version: 1 as const, productKey, actor: identity.actor, key: newInventoryRequestKey(), body: reviewBody };
    try { sessionStorage.setItem(reallocationStorageKey, JSON.stringify(intent)); }
    catch { setReallocationError("无法保存原重分配请求和幂等键，未提交。"); return; }
    setReallocationIntent(intent);
    if (!enterBusy()) return;
    try {
      const result = await createReallocation(productKey, { body: intent.body, key: intent.key });
      if (currentProductKey.current !== productKey) return;
      setReallocationResult(result); setReallocationReviewReady(false); setReallocationIntent(null); setReallocationError("");
      try { sessionStorage.removeItem(reallocationStorageKey); } catch { setReallocationError("计划已创建，但本地恢复标记无法清除；请刷新核对且不要重复提交。"); }
      await refresh(true);
    } catch (cause) {
      if (currentProductKey.current !== productKey) return;
      const err = cause as { unknown?: boolean; message?: string };
      setReallocationError(err.unknown
        ? "结果未知。此接口没有计划状态读取端点；刷新工作区后只能使用同一请求体与幂等键恢复，不要另建计划。"
        : err.message || "重分配计划创建失败。");
      if (!err.unknown) { setReallocationIntent(null); try { sessionStorage.removeItem(reallocationStorageKey); } catch { /* retain visible error */ } }
    } finally { leaveBusy(); }
  };

  const recoverReallocation = async () => {
    if (!reallocationIntent || reallocationIntent.invalid || reallocationIntent.productKey !== productKey || reallocationIntent.actor !== identity.actor || busy || !workspace) return;
    if (!window.confirm("接口没有单独的计划状态读取。继续会以同一请求体和幂等键恢复原操作；不会创建新的计划身份。是否继续？")) return;
    if (!enterBusy()) return;
    try {
      const result = await createReallocation(productKey, { body: reallocationIntent.body, key: reallocationIntent.key });
      if (currentProductKey.current !== productKey) return;
      setReallocationResult(result); setReallocationIntent(null); setReallocationError("");
      try { sessionStorage.removeItem(reallocationStorageKey); } catch { setReallocationError("恢复结果已返回，但本地恢复标记无法清除；请勿再次提交。"); }
      await refresh(true);
    } catch (cause) {
      if (currentProductKey.current !== productKey) return;
      const err = cause as { unknown?: boolean; message?: string };
      setReallocationError(err.unknown ? "恢复结果仍未知。请勿生成新请求；保留原记录并稍后用同一请求继续。" : err.message || "恢复原计划失败。原请求记录仍保留。 ");
      if (!err.unknown) { setReallocationIntent(null); try { sessionStorage.removeItem(reallocationStorageKey); } catch { /* fail closed */ } }
    } finally { leaveBusy(); }
  };

  const capabilityFor = (action: InventoryAction) => canWrite[action] === true;
  const closeEditor = useCallback(() => {
    if (busyRef.current) return;
    setEditorSku(null);
    setOperationError("");
    if (editorTrigger.current?.isConnected) editorTrigger.current.focus();
  }, []);

  useEffect(() => {
    if (!editorSku) return;
    editorCloseButton.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      closeEditor();
    };
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [editorSku, closeEditor]);

  const summary = (() => {
    const active = skus.filter((sku) => sku.status !== "archived");
    let onHand = 0; let onHandKnown = true; let free = 0; let freeKnown = !!channelSnapshot;
    for (const sku of active) {
      const balance = object(sku.balance);
      if (!Number.isInteger(balance.on_hand) || Number(balance.on_hand) < 0) onHandKnown = false;
      else onHand += Number(balance.on_hand);
      const available = safeDistributable(balance.on_hand, sku.availability);
      if (available === null) freeKnown = false; else free += available;
    }
    return { active: active.length, onHand: onHandKnown ? onHand : null, free: freeKnown ? free : null, pending: array(channelSnapshot?.skus).filter((row) => row.pending_distribution === true).length };
  })();

  const selectedActionMeta = editorAction === "stocktake" ? "实盘数是盘点后的目标库存" : editorAction === "receive" ? "数量会增加实物库存" : editorAction === "issue" ? "数量会减少实物库存" : "成本记录不改变库存数量";
  const editorError = operationError;

  return <main id="main" tabIndex={-1} className="product-inventory-page">
    {!embedded && <nav className="pi-crumb" aria-label="面包屑"><Link to="/products">返回商品列表</Link><span>/</span><Link to={`/products/${encodeURIComponent(productKey)}`}>商品资料</Link><span>/</span><span aria-current="page">库存与分配</span></nav>}
    <header className="pi-identity" aria-busy={loading}>
      {!embedded && <div className="pi-cover">{typeof workspace?.cover_sha256 === "string" ? <img src={`/api/v1/products/${encodeURIComponent(productKey)}/gallery/${encodeURIComponent(workspace.cover_sha256)}`} alt="商品缩略图" /> : <span>识别封面</span>}</div>}
      <div className="pi-identity-main"><h1>{embedded ? "库存" : text(workspace?.product_name, loading ? "正在载入商品名称…" : "商品库存")}</h1>{!embedded && <p className="pi-key">{productKey}</p>}
        <details className="pi-record"><summary>商品记录</summary><dl className="pi-meta"><div><dt>状态</dt><dd>{text(workspace?.product_status)}</dd></div><div><dt>类型</dt><dd>{text(workspace?.product_type_key)}</dd></div><div><dt>当前 Revision</dt><dd>{numberText(workspace?.revision_number)}</dd></div><div><dt>活动 SKU</dt><dd>{summary.active}</dd></div></dl></details>
        <p className="pi-live" role="status" aria-live="polite">{loading ? "正在载入商品库存与占用…" : error || notice}</p>
      </div>
      <button type="button" className="pi-button" disabled={loading || busy} onClick={() => void refresh(true)}>刷新状态</button>
    </header>
    {error && <div className="pi-alert" role="alert">{error}</div>}
    {readonly && <div className="pi-notice" role="note"><strong>只读查看</strong>：当前身份不能执行库存变动、分配预览或确认操作。</div>}
    {!identity.actor && <div className="pi-alert" role="alert">页面未提供可信操作人信息；所有写入已停止。</div>}
    <section className="pi-overview" aria-label="实物库存概览"><div><span>活动 SKU</span><strong>{summary.active}</strong></div><div><span>仓库实物库存</span><strong>{summary.onHand === null ? "—" : numberText(summary.onHand)}</strong></div><div><span>可再分配</span><strong>{summary.free === null ? "—" : numberText(summary.free)}</strong></div><div><span>待处理 SKU</span><strong>{summary.pending}</strong></div></section>


    {batch && <section className="pi-recovery" aria-label="库存批次恢复"><h2>待处理的本地库存批次</h2><p>{batch.invalid ? "恢复记录无法验证，不能继续任何写入。请刷新核对后明确放弃此本地批次。" : `按原顺序共 ${batch.items.length} 项；成功项不会重发，失败或未知结果会停止后续操作。`}</p>
      {!batch.invalid && <ol>{batch.items.map((item, index) => <li key={item.key}><span>{index + 1}. {actionLabels[item.body.action]} · SKU {item.body.internal_sku}</span><strong>{item.status === "succeeded" ? "已保存" : item.status === "unknown" ? "结果未知" : item.status === "failed" ? "明确失败" : "未发送"}</strong><small>{item.message}</small></li>)}</ol>}
      {batchStatus && <p role="status">{batchStatus}</p>}{batchError && <p role="alert">{batchError}</p>}
      <div className="pi-actions"><button className="pi-button" type="button" disabled={busy} onClick={() => void refreshForBatch()}>刷新工作区并核对</button><button className="pi-button pi-primary" type="button" disabled={busy || readonly || freezeNewWrites || batch.invalid || batch.items.some((item) => item.status === "failed") || !batch.refreshed} onClick={resumeBatch}>用原请求恢复未完成项</button><button className="pi-button" type="button" disabled={busy || !batch.refreshed} onClick={discardBatch}>放弃未执行部分</button></div>
    </section>}

    <section className="pi-panel pi-table-panel"><header className="pi-panel-heading"><div><h2>各规格库存</h2></div></header>
      <div className="pi-filters"><label>搜索 SKU 或规格<input type="search" value={search} onChange={(event) => setSearch(event.target.value)} /></label><label>渠道账号<select value={accountFilter} onChange={(event) => setAccountFilter(event.target.value)}><option value="all">所有账号</option>{accounts.map((account) => <option key={account.channel_account_key} value={account.channel_account_key}>{text(account.account_label, account.channel_account_key)}</option>)}</select></label><SkuScopeFilter value={skuFilter} onChange={setSkuFilter} /><label className="pi-checkbox"><input type="checkbox" checked={pendingOnly} onChange={(event) => setPendingOnly(event.target.checked)} />仅看待处理</label><span>{filteredSkus.length} 个 SKU</span></div>
      {channelError && <p className="pi-alert" role="status">渠道库存暂不可用：{channelError}。本地库存仍可查看，分配和安全占用计算保持未知。</p>}
      {loading ? <p className="pi-empty">正在读取库存事实…</p> : <div className="pi-table-scroll"><table><thead><tr><th>SKU / 规格</th><th>实物库存</th><th>已确认占用</th><th>不确定占用</th><th>可再分配</th><th>渠道可售</th><th>单件成本</th><th>操作</th></tr></thead><tbody>
        {filteredSkus.map((sku) => {
          const channels = channelsFor(channelSnapshot || {}, sku.internal_sku);
          const balance = object(sku.balance); const availability = object(sku.availability);
          const free = safeDistributable(balance.on_hand, sku.availability);
          const cost = object(sku.cost_current);
          return <tr key={sku.internal_sku} className={sku.status === "archived" ? "pi-archived" : ""}>
            <th><div className="pi-sku-cell">{typeof sku.thumbnail_sha256 === "string" ? <img src={`/api/v1/products/${encodeURIComponent(productKey)}/gallery/${encodeURIComponent(sku.thumbnail_sha256)}?rendition=thumbnail`} alt={`${text(sku.variant_label, sku.internal_sku)}缩略图`} loading="lazy" /> : <span className="pi-thumb-empty">图</span>}<span><strong>{text(sku.variant_label, "规格未标注")}</strong><small>{sku.internal_sku}{sku.status === "archived" ? " · 已归档" : ""}</small></span></div></th>
            <td>{numberText(balance.on_hand)}{Number.isInteger(balance.revision) && <small className="pi-subvalue">版本 {numberText(balance.revision)}</small>}</td><td>{numberText(availability.confirmed_allocated)}</td><td>{numberText(availability.unknown_exposure)}</td><td>{free === null ? "—" : numberText(free)}</td>
    <td><div className="pi-channel-facts">{channels.length ? channels.map((row, index) => <span key={`${row.channel_account_key}-${row.listing_key || ""}-${row.member_key || ""}-${index}`}><strong>{channelLabel(accounts, row.channel_account_key)}</strong> {row.packaging_kind === "fixed_bundle" || row.fixed_bundle === true ? <>{numberText(row.quantity)} 套 · 固定组合{row.can_adjust_bundle === true && <button className="pi-inline-button" type="button" disabled={readonly || freezeNewWrites || !channelCapabilities.preview || !!batch} onClick={() => { setBundleEdit(row); setBundleQuantity(Number.isInteger(row.quantity) ? String(row.quantity) : ""); setBundleReason(""); setDistributionError(""); }}>调整套数</button>}</> : row.status === "unpublished" ? "未上架" : row.status === "ok" ? `${numberText(row.quantity)} 套` : row.status === "unsupported" ? `${numberText(row.quantity)} · 仅查询` : row.status === "error" ? "查询失败" : row.status === "blocked" ? "已阻断" : "状态未知"}</span>) : channelSnapshot ? "未关联渠道" : "—"}</div></td>
            <td>{Number.isInteger(cost.amount) ? `${numberText(cost.amount)} ${text(cost.currency, "CLP")}` : "—"}</td>
            <td><div className="pi-row-actions"><button type="button" disabled={readonly || freezeNewWrites || batch !== null || sku.status === "archived" || !capabilityFor("stocktake")} onClick={(event) => openEditor(sku, "stocktake", event.currentTarget)}>盘点</button><details><summary>更多操作</summary><button type="button" disabled={readonly || freezeNewWrites || batch !== null || sku.status === "archived" || !capabilityFor("receive")} onClick={(event) => openEditor(sku, "receive", event.currentTarget)}>入库</button><button type="button" disabled={readonly || freezeNewWrites || batch !== null || sku.status === "archived" || !capabilityFor("issue")} onClick={(event) => openEditor(sku, "issue", event.currentTarget)}>出库</button><button type="button" disabled={readonly || freezeNewWrites || batch !== null || sku.status === "archived" || !capabilityFor("record_cost")} onClick={(event) => openEditor(sku, "record_cost", event.currentTarget)}>成本</button><button type="button" onClick={(event) => { editorTrigger.current = event.currentTarget; setEditorSku(sku.internal_sku); setDrawerMode("history"); setSinglePreview(null); setMovements([]); void loadMovements(sku.internal_sku); }}>流水</button><button type="button" disabled={readonly || freezeNewWrites || batch !== null || sku.status === "archived" || !channelCapabilities.preview} onClick={() => addToDistribution(sku.internal_sku)}>分配</button></details></div></td>
          </tr>;
        })}
      </tbody></table>{filteredSkus.length === 0 && <p className="pi-empty">没有符合条件的 SKU。</p>}</div>}
      <p className="pi-footnote">库存单位为件；套装可售数量按链接包装换算，不与实物件数相加。确认占用和不确定占用共同保护库存，未知字段显示为“—”，不当作 0。</p>
    </section>

    <details className="pi-panel pi-bulk-panel" open={(!!batch || !!batchError || !!batchStatus || selected.length > 0) || undefined}><summary>批量库存操作</summary><header className="pi-panel-heading"><div><p>选择活动 SKU 后逐项预览；一旦提交按顺序发送，首个失败或未知结果会停止后续行。</p></div></header>
      <div className="pi-filters"><button type="button" disabled={readonly || freezeNewWrites || !!batch} onClick={() => setSelected((current) => current.length === filteredSkus.filter((sku) => sku.status !== "archived").length ? [] : filteredSkus.filter((sku) => sku.status !== "archived").map((sku) => sku.internal_sku))}>{selected.length ? `已选 ${selected.length} 个 · 清除选择` : "选择当前活动 SKU"}</button><label>操作<select value={batchAction} onChange={(event) => setBatchAction(event.target.value as "receive" | "stocktake" | "record_cost")}><option value="stocktake">库存盘点（目标余额）</option><option value="receive">商品入库（增加件数）</option><option value="record_cost">记录采购成本（CLP）</option></select></label><label>统一数量 / 金额<input inputMode="numeric" value={batchValues.__all || ""} onChange={(event) => setBatchValues((current) => ({ ...current, __all: event.target.value }))} /></label><label>操作原因<input value={batchReason} maxLength={500} onChange={(event) => setBatchReason(event.target.value)} /></label></div>
      {filteredSkus.map((sku) => <label key={sku.internal_sku} className="pi-selection-row"><input type="checkbox" checked={selected.includes(sku.internal_sku)} disabled={readonly || freezeNewWrites || !!batch || sku.status === "archived"} onChange={(event) => setSelected((current) => event.target.checked ? [...current, sku.internal_sku] : current.filter((value) => value !== sku.internal_sku))} />{text(sku.variant_label, sku.internal_sku)} <small>{sku.internal_sku}</small></label>)}
      {selected.length > 0 && <div className="pi-bulk-values"><strong>逐行调整（留空时使用统一值）</strong>{selected.map((skuKey) => <label key={skuKey}>{text(skus.find((sku) => sku.internal_sku === skuKey)?.variant_label, skuKey)}<input inputMode="numeric" placeholder={batchValues.__all || "统一值"} value={batchValues[skuKey] || ""} onChange={(event) => setBatchValues((current) => ({ ...current, [skuKey]: event.target.value || "" }))} /></label>)}</div>}
      {batchError && <p role="alert" className="pi-alert">{batchError}</p>}{batchStatus && <p role="status">{batchStatus}</p>}
      {selected.length > 0 && <p className="pi-footnote">先检查每个 SKU 的变化和版本，再确认；取消不会写入。提交前会把全部原请求体、幂等键和顺序写入当前浏览器会话。</p>}
      {selected.length > 0 && !batch && <button type="button" className="pi-button pi-primary" onClick={() => {
        const values = Object.fromEntries(selected.map((sku) => [sku, batchValues[sku] || batchValues.__all || ""]));
        const rows = selected.map((sku) => skus.find((item) => item.internal_sku === sku)).filter((sku): sku is Sku => !!sku);
        setBatchError("");
        if (batchAction === "stocktake") {
          const warning = rows.map((sku) => { const parsed = parseInventoryInteger(values[sku.internal_sku] ?? "", 0); return parsed.ok ? stocktakeFloorError(sku, parsed.value) : null; }).find(Boolean);
          if (warning) { setBatchError(warning); return; }
        }
        const built = buildBatchItems({ skus: rows, action: batchAction, values, reason: batchReason, makeKey: () => "preview" });
        if (!built.ok) { setBatchError(built.message); return; }
        setBatch({ version: 1, productKey, actor: identity.actor, items: built.items }); setBatchError("");
      }}>查看逐项变化</button>}
      {batch && !batch.invalid && batch.items.every((item) => item.status === "pending" && item.key === "preview") && <div className="pi-preview"><h3>确认批量库存操作</h3><ol>{batch.items.map((item) => <li key={item.body.internal_sku}><strong>{text(skus.find((sku) => sku.internal_sku === item.body.internal_sku)?.variant_label, item.body.internal_sku)}</strong><span>{actionLabels[item.body.action]} · 当前 {numberText(object(skus.find((sku) => sku.internal_sku === item.body.internal_sku)?.balance).on_hand)} → {item.body.action === "receive" ? numberText(Number(object(skus.find((sku) => sku.internal_sku === item.body.internal_sku)?.balance).on_hand) + Number(item.body.quantity)) : item.body.action === "stocktake" ? numberText(item.body.actual_quantity) : numberText(item.body.amount)} {item.body.action === "record_cost" ? "CLP" : "件"}</span></li>)}</ol><button type="button" className="pi-button pi-primary" disabled={busy || readonly || freezeNewWrites} onClick={() => {
          const values = { ...batch, items: batch.items.map((item) => ({ ...item, key: newInventoryRequestKey() })) };
          try { persistBatch(values); setBatch(values); void submitBatch(values); } catch (cause) { setBatchError(cause instanceof Error ? cause.message : "批次标记无法保存。"); }
        }}>确认批量提交</button><button type="button" className="pi-button" disabled={busy} onClick={() => { setBatch(null); setBatchError(""); }}>取消</button></div>}
    </details>

    <details className="pi-panel pi-reallocation-panel" open={(!!reallocationIntent || !!reallocationError || !!reallocationResult || !!reallocationSku) || undefined}><summary>调整店铺占用分配</summary><header className="pi-panel-heading"><div><p>调整已有账号占用目标；服务端按先减后增创建一次计划，不确定占用仍计入保护下限。</p></div></header>
      {reallocationIntent?.invalid && <p role="alert" className="pi-alert">本地原重分配请求无法验证；没有计划读取端点，已禁止新建计划。保留记录供人工核对。</p>}
      {reallocationIntent && !reallocationIntent.invalid && <div className="pi-recovery"><p>存在未决重分配请求。当前 API 没有单独的计划读取或对账端点；只可用原请求体与幂等键恢复。</p><button type="button" className="pi-button pi-primary" disabled={busy || readonly} onClick={() => void recoverReallocation()}>恢复原重分配请求</button></div>}
      {!canWrite.reallocate && <p className="pi-notice">当前账号没有单 SKU 重分配能力。</p>}
      {canWrite.reallocate === true && <><div className="pi-filters"><label>选择 SKU<select value={reallocationSku} disabled={readonly || freezeNewWrites || !!reallocationIntent || !!batch} onChange={(event) => selectReallocationSku(event.target.value)}><option value="">选择已有渠道占用的 SKU</option>{skus.filter((sku) => array(sku.allocations).length > 0 && sku.status !== "archived").map((sku) => <option key={sku.internal_sku} value={sku.internal_sku}>{text(sku.variant_label, sku.internal_sku)} · {sku.internal_sku}</option>)}</select></label></div>
        {reallocationSku && (() => { const sku = skus.find((item) => item.internal_sku === reallocationSku); if (!sku) return null; const rows = array(sku.allocations); const review = reviewReallocation({ onHand: object(sku.balance).on_hand, accounts: rows.map((row) => ({ channel_account_key: String(row.channel_account_key || ""), account_label: typeof row.account_label === "string" ? row.account_label : undefined, confirmed_quantity: row.confirmed_quantity, unknown_exposure_quantity: row.unknown_exposure_quantity })), targets: reallocationTargets }); return <div className="pi-reallocation-builder"><p>实物库存 {numberText(object(sku.balance).on_hand)} 件；目标数量为 0 会释放该账号的已确认分配。未知占用不能释放。</p>{rows.map((row) => { const key = String(row.channel_account_key || ""); const label = text(row.account_label, key); return <label key={key}>{label} · 当前发布 {numberText(row.confirmed_quantity)} · 不确定 {numberText(row.unknown_exposure_quantity)}<input inputMode="numeric" value={reallocationTargets[key] ?? ""} disabled={readonly || freezeNewWrites || !!reallocationIntent || !!batch} onChange={(event) => { setReallocationTargets((current) => ({ ...current, [key]: event.target.value })); setReallocationReviewReady(false); setReallocationResult(null); }} /></label>; })}<label>重分配原因（必填）<textarea value={reallocationReason} maxLength={500} disabled={readonly || freezeNewWrites || !!reallocationIntent || !!batch} onChange={(event) => { setReallocationReason(event.target.value); setReallocationReviewReady(false); setReallocationResult(null); }} /></label><button type="button" className="pi-button" disabled={readonly || freezeNewWrites || !!reallocationIntent || !!batch || busy} onClick={prepareReallocation}>预览：先减后增</button>
          {reallocationError && <p role="alert" className="pi-alert">{reallocationError}</p>}
          {reallocationReviewReady && review.ok && <div className="pi-preview"><h3>审核重分配顺序</h3><ol>{review.steps.map((step) => <li key={step.channel_account_key}><strong>{step.kind === "decrease" ? "先减" : "后增"} · {step.label}</strong><span>{numberText(step.current)} → {numberText(step.target)}（变化 {numberText(step.delta)}）</span></li>)}</ol><p>目标合计 {numberText(review.targetTotal)} · 不确定占用 {numberText(review.unknownTotal)} · 总库存 {numberText(object(sku.balance).on_hand)}。服务端仍会重新校验安全边界。</p><button type="button" className="pi-button pi-primary" disabled={readonly || freezeNewWrites || !!reallocationIntent || !!batch || busy} onClick={() => void confirmReallocation()}>确认创建重分配计划</button><button type="button" className="pi-button" disabled={busy} onClick={() => { setReallocationReviewReady(false); setReallocationResult(null); }}>取消</button></div>}
          {reallocationResult && !reallocationReviewReady && <p className="pi-notice">重分配计划结果：{statusLabels[String(reallocationResult.status)] || text(reallocationResult.status)}。该 API 仅返回创建结果，没有单独状态读取端点。</p>}
          {!review.ok && <p className="pi-warning">{review.message}</p>}{review.ok && review.over && <p className="pi-alert">目标合计 {numberText(review.targetTotal)} 加未知占用 {numberText(review.unknownTotal)} 超过实物库存 {numberText(object(sku.balance).on_hand)}；不能确认。</p>}
        </div>; })()}</>}
    </details>

    <section className="pi-panel pi-distribution-panel"><header className="pi-panel-heading"><div><h2>渠道分配与结果</h2><p>这里按店铺链接调整可售数量。预览先核对实物余额、已确认与不确定占用；Publisher/Admin 确认后由 Worker 执行。</p></div><button type="button" disabled={!!channelError || busy} onClick={() => { const requestedProduct = productKey; void fetchChannelSnapshot(requestedProduct).then((data) => { if (currentProductKey.current === requestedProduct) { setChannelData(data); setChannelProductKey(requestedProduct); setChannelError(""); } }).catch((cause) => { if (currentProductKey.current === requestedProduct) setChannelError(cause instanceof Error ? cause.message : "查询失败"); }); }}>重新查询账号库存</button></header>
      {channelError && <p className="pi-alert" role="alert">{channelError}；在快照恢复前不能安全准备分配。</p>}
      {!channelSnapshot && !channelError && <p className="pi-empty">正在读取渠道账号和链接快照…</p>}
      {channelSnapshot && channelCapabilities.preview !== true && <p className="pi-notice">当前账号没有分配预览权限；可以查看已有占用与记录。</p>}
      {distributionIntent && "invalid" in distributionIntent && <div className="pi-alert" role="alert">本地渠道分配恢复记录无法验证；不会自动清除或重发。请先刷新并只读核对最近计划。</div>}
      {distributionIntent && !("invalid" in distributionIntent) && distributionIntent.kind === "preview" && <div className="pi-recovery"><p>存在未完成的原预览请求。恢复将使用同一个请求体和幂等键，不创建新请求。</p><button className="pi-button pi-primary" type="button" disabled={busy || readonly} onClick={recoverPreview}>按原请求恢复预览</button></div>}
      {distributionIntent && !("invalid" in distributionIntent) && distributionIntent.kind !== "preview" && <div className="pi-recovery"><p>{distributionIntent.kind === "confirm" ? "确认请求结果待核对。先读取原计划状态；读取失败时可安全重试此 GET。" : "核对请求结果待核对。先读取原计划状态；读取失败时可安全重试此 GET。"}在计划状态明确前，其他写操作已暂停。</p><button type="button" className="pi-button pi-primary" disabled={busy || !distributionIntent.distributionId} onClick={() => void loadPlan(distributionIntent.distributionId!)}>只读重新读取原计划</button></div>}
      {distributionError && <p className="pi-alert" role="alert">{distributionError}</p>}
      {distributionSkus.length > 0 && !currentPlan && <div className="pi-distribution-builder"><h3>拟定分配目标</h3><p>显示销售套数；每套占用基础件数按服务端已确认包装信息处理。异常、未知或固定组合 SKU 不放入普通单 SKU 调整。</p><div className="pi-defaults">{accounts.map((account) => <label key={account.channel_account_key}>{text(account.account_label, account.channel_account_key)}统一目标套数<input inputMode="numeric" value={distributionValues[`__account:${account.channel_account_key}`] || ""} onChange={(event) => setDistributionValues((current) => ({ ...current, [`__account:${account.channel_account_key}`]: event.target.value }))} /></label>)}<button type="button" onClick={() => setDistributionValues((current) => {
        const next = { ...current };
        for (const item of allTargetFields) next[item.field] = current[`__account:${item.row.channel_account_key}`] || next[item.field] || "";
        return next;
      })}>填入统一目标</button></div>
        {distributionSkus.map((skuKey) => { const sku = skus.find((item) => item.internal_sku === skuKey); const rows = channelsFor(channelSnapshot || {}, skuKey).filter((row) => row.packaging_kind !== "fixed_bundle" && row.fixed_bundle !== true); return <article className="pi-distribution-sku" key={skuKey}><div><strong>{text(sku?.variant_label, skuKey)}</strong><small>{skuKey}</small></div><button type="button" onClick={() => setDistributionSkus((current) => current.filter((key) => key !== skuKey))}>移出</button><p>实物 {numberText(object(sku?.balance).on_hand)} 件 · 已确认占用 {numberText(object(sku?.availability).confirmed_allocated)} 件 · 不确定占用 {numberText(object(sku?.availability).unknown_exposure)} 件 · 可再分配 {safeDistributable(object(sku?.balance).on_hand, sku?.availability) === null ? "—" : numberText(safeDistributable(object(sku?.balance).on_hand, sku?.availability))} 件</p>{rows.map((row, index) => { const field = `${skuKey}\u0000${row.channel_account_key}\u0000${row.listing_key || ""}\u0000${row.member_key || ""}`; const editable = row.can_sync === true && row.status === "ok" && typeof row.listing_key === "string" && typeof row.member_key === "string"; return <label key={`${field}-${index}`}>{channelLabel(accounts, row.channel_account_key)} · 当前 {numberText(row.quantity)} 套 {row.listing_key ? `· ${row.listing_key}/${row.member_key}` : ""}<input inputMode="numeric" value={distributionValues[field] || ""} disabled={!editable || !!batch} placeholder={editable ? "目标套数" : row.reason ? `不可编辑：${row.reason}` : "不可调整"} onChange={(event) => setDistributionValues((current) => ({ ...current, [field]: event.target.value }))} /></label>; })}{rows.length === 0 && <p className="pi-warning">没有可安全调整的普通链接；固定组合必须在独立套数入口调整。</p>}</article>; })}
        <label>分配原因（必填）<textarea value={distributionReason} maxLength={500} onChange={(event) => setDistributionReason(event.target.value)} /></label><button type="button" className="pi-button pi-primary" disabled={busy || readonly || !channelCapabilities.preview || !!distributionIntent || !!batch} onClick={startDistributionPreview}>保存预览</button></div>}
      {currentPlan && <DistributionReview plan={currentPlan} accounts={accounts} skus={skus} busy={busy || readonly || !!batch || !channelCapabilities.confirm} onConfirm={() => void beginDistributionMutation("confirm", currentPlan)} onReconcile={() => void beginDistributionMutation("reconcile", currentPlan)} onReload={() => void loadPlan(currentPlan.distribution_id)} onEdit={() => { if (currentPlan.status === "PREVIEW") { setCurrentPlan(null); setDistributionSkus([]); } }} />}
      {array(channelSnapshot?.distributions).length > 0 && <div className="pi-recent"><h3>最近分配记录</h3><ul>{array(channelSnapshot?.distributions).map((item) => <li key={String(item.distribution_id)}><button type="button" onClick={() => void restoreRecentPlan(String(item.distribution_id))}>{item.target_kind === "fixed_bundle" ? "固定组合 · " : ""}{statusLabels[String(item.status)] || text(item.status)} · {timeText(item.created_at)}</button><small>{text(item.distribution_id)}</small></li>)}</ul></div>}
    </section>

    {bundleEdit && <div className="pi-drawer-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setBundleEdit(null); }}><section className="pi-drawer pi-modal" role="dialog" aria-modal="true" aria-labelledby="pi-bundle-title"><button className="pi-close" type="button" onClick={() => setBundleEdit(null)}>关闭</button><h2 id="pi-bundle-title">调整固定组合销售套数</h2><p className="pi-notice">{channelLabel(accounts, bundleEdit.channel_account_key)} · {text(bundleEdit.listing_key)} / {text(bundleEdit.member_key)} · 当前 {numberText(bundleEdit.quantity)} 套。实物库存不在这里修改。</p><label>目标销售套数<input inputMode="numeric" value={bundleQuantity} onChange={(event) => setBundleQuantity(event.target.value)} /></label><label>调整原因（必填）<textarea maxLength={500} value={bundleReason} onChange={(event) => setBundleReason(event.target.value)} /></label>{distributionError && <p role="alert" className="pi-alert">{distributionError}</p>}<div className="pi-actions"><button type="button" className="pi-button pi-primary" disabled={readonly || freezeNewWrites || busy || !!batch} onClick={() => void beginBundleDistribution()}>预览固定组合调整</button><button type="button" className="pi-button" onClick={() => setBundleEdit(null)}>取消</button></div></section></div>}

    {(activeEditorSku || editorSku) && <div className="pi-drawer-backdrop" role="presentation" onClick={(event) => { if (event.target === event.currentTarget) closeEditor(); }}><section className="pi-drawer" role="dialog" aria-modal="true" aria-labelledby="pi-editor-title"><button ref={editorCloseButton} className="pi-close" type="button" onClick={closeEditor}>关闭</button><h2 id="pi-editor-title">{activeEditorSku ? text(activeEditorSku.variant_label, activeEditorSku.internal_sku) : editorSku}</h2><p className="pi-key">{activeEditorSku?.internal_sku || editorSku}</p>
      {activeEditorSku && drawerMode === "edit" && <><label>操作类型<select value={editorAction} disabled={readonly || freezeNewWrites || !!batch || busy} onChange={(event) => { setEditorAction(event.target.value as InventoryAction); setValue(""); setSinglePreview(null); }}><option value="stocktake" disabled={!capabilityFor("stocktake")}>库存盘点 · 设定目标余额</option><option value="receive" disabled={!capabilityFor("receive")}>商品入库 · 增加件数</option><option value="issue" disabled={!capabilityFor("issue")}>商品出库 · 减少件数</option><option value="record_cost" disabled={!capabilityFor("record_cost")}>采购成本</option></select></label><p className="pi-notice">{selectedActionMeta}。当前实物库存：{numberText(object(activeEditorSku.balance).on_hand)} 件；余额版本：{numberText(object(activeEditorSku.balance).revision)}。</p><label>{editorAction === "stocktake" ? "盘点后的实物件数" : editorAction === "record_cost" ? "采购成本（CLP）" : "数量（件）"}<input inputMode="numeric" value={value} onChange={(event) => { setValue(event.target.value); setSinglePreview(null); }} /></label>{editorAction === "record_cost" && <><label className="pi-checkbox"><input type="checkbox" checked={costCurrent} onChange={(event) => { setCostCurrent(event.target.checked); setSinglePreview(null); }} />设为当前采购成本</label><label>收据/凭证引用（可选）<input value={receipt} maxLength={200} onChange={(event) => { setReceipt(event.target.value); setSinglePreview(null); }} /></label></>}<label>操作原因（必填）<textarea value={reason} maxLength={500} onChange={(event) => { setReason(event.target.value); setSinglePreview(null); }} /></label>
        {editorAction === "stocktake" && parseInventoryInteger(value).ok && <p className="pi-preview-line">盘点变化：{numberText(stocktakePreview(object(activeEditorSku.balance).on_hand, Number(value)).before)} → {numberText(Number(value))} 件；差额 {stocktakePreview(object(activeEditorSku.balance).on_hand, Number(value)).delta === null ? "—" : numberText(Math.abs(stocktakePreview(object(activeEditorSku.balance).on_hand, Number(value)).delta!))} 件</p>}
        {editorAction === "issue" && parseInventoryInteger(value, 1).ok && <p className="pi-preview-line">{issueWarning(Number(value), object(activeEditorSku.balance).on_hand, activeEditorSku.availability) || `出库后约 ${numberText(Number(object(activeEditorSku.balance).on_hand) - Number(value))} 件。服务端仍会校验余额版本和占用下限。`}</p>}
        {singlePreview && <div className="pi-preview"><strong>{actionLabels[singlePreview.body.action]}预览</strong><p>SKU {singlePreview.body.internal_sku} · 当前 {numberText(object(activeEditorSku.balance).on_hand)} 件 · {singlePreview.body.action === "receive" ? `入库 ${numberText(singlePreview.body.quantity)} 件` : singlePreview.body.action === "issue" ? `出库 ${numberText(singlePreview.body.quantity)} 件` : singlePreview.body.action === "stocktake" ? `盘点后 ${numberText(singlePreview.body.actual_quantity)} 件` : `成本 ${numberText(singlePreview.body.amount)} ${text(singlePreview.body.currency)}`}。</p><p>原因：{text(singlePreview.body.reason)}</p><button type="button" className="pi-button pi-primary" disabled={readonly || freezeNewWrites || busy || !!batch} onClick={confirmSingle}>确认保存此项</button><button type="button" className="pi-button" onClick={() => setSinglePreview(null)}>返回修改</button></div>}
        {editorError && <p role="alert" className="pi-alert">{editorError}</p>}{!singlePreview && <button type="button" className="pi-button pi-primary" disabled={readonly || freezeNewWrites || busy || !!batch || !capabilityFor(editorAction)} onClick={prepareSingle}>准备预览</button>}<button type="button" className="pi-button" onClick={() => void loadMovements(activeEditorSku.internal_sku)}>{historyBusy ? "正在读取流水…" : "查看库存流水"}</button></>}
      {drawerMode === "history" && activeEditorSku && <section className="pi-history" aria-label="成本历史"><h3>成本历史</h3>
        {Array.isArray(activeEditorSku.cost_history) && activeEditorSku.cost_history.length ? <ol>{activeEditorSku.cost_history.map((raw, index) => {
          const entry = object(raw);
          const current = object(activeEditorSku.cost_current);
          const isCurrent = entry.set_as_current === true && entry.created_at === current.created_at && entry.amount === current.amount && entry.currency === current.currency && entry.receipt_reference === current.receipt_reference;
          return <li key={index}><strong>{numberText(entry.amount)} {text(entry.currency)}</strong>
            {isCurrent && <span>当前成本参考</span>}
            <small>记录时间：{timeText(entry.created_at)}</small>
            {Boolean(entry.reason) && <span>原因：{text(entry.reason)}</span>}
            {Boolean(entry.receipt_reference) && <span>凭证引用：{text(entry.receipt_reference)}</span>}
          </li>;
        })}</ol> : <p>该 SKU 暂无采购成本历史。</p>}
      </section>}
      {movements.length > 0 && <div className="pi-history"><h3>库存流水</h3><ol>{movements.map((entry, index) => <li key={`${String(entry.occurred_at)}-${index}`}><strong>{text(entry.movement_type)}</strong><span>{numberText(Math.abs(Number(entry.quantity_delta)))} 件 · 余额 {numberText(entry.resulting_balance)}</span><small>{timeText(entry.occurred_at)} · {text(entry.reason)}</small></li>)}</ol></div>}
    </section></div>}
  </main>;
}

function DistributionReview({ plan, accounts, skus, busy, onConfirm, onReconcile, onReload, onEdit }: {
  plan: Plan; accounts: ChannelAccount[]; skus: Sku[]; busy: boolean; onConfirm: () => void; onReconcile: () => void; onReload: () => void; onEdit: () => void;
}) {
  const status = plan.status;
  const bundleTarget = object(plan.bundle_target);
  return <article className="pi-plan-review"><header><div><span className={`pi-plan-status pi-status-${status.toLowerCase()}`}>{statusLabels[status] || status}</span><h3>分配计划</h3><small>{text(plan.distribution_id)}</small></div><button type="button" onClick={onReload} disabled={busy}>只读读取当前状态</button></header><p>原因：{text(plan.reason)}</p>
    {plan.target_kind === "fixed_bundle" && <div className="pi-plan-fixed"><strong>固定组合</strong><span>{text(bundleTarget.packaging_name, "固定组合")} · {channelLabel(accounts, String(bundleTarget.channel_account_key || ""))}</span><span>平台销售套数 {numberText(bundleTarget.current_quantity)} → {numberText(bundleTarget.target_quantity)}</span><span>组件数量与各 SKU 占用由服务端快照校验。</span></div>}
    {plan.target_kind === "fixed_bundle" && <div className="pi-table-scroll">
      <table aria-label="固定组合组件占用明细"><caption>固定组合组件占用明细（实物件数；— 表示未提供）</caption>
        <thead><tr><th scope="col">组件 SKU</th><th scope="col">每套数量</th><th scope="col">在手库存</th><th scope="col">当前链接占用</th><th scope="col">目标所需</th><th scope="col">可用余量</th><th scope="col">占用变化</th></tr></thead>
        <tbody>{array(plan.components).map((component, index) => {
          const matches = skus.filter((sku) => sku.internal_sku === component.internal_sku);
          const label = matches.length === 1 ? text(matches[0]?.variant_label, "") : "";
          return <tr key={`${String(component.internal_sku)}-${index}`}><th scope="row">{text(component.internal_sku)}{label && <small>{label}</small>}</th>
            {["quantity_per_set", "on_hand", "current_link_occupation", "target_required", "available", "reserve_delta"].map((field) => <td key={field}>{Number.isInteger(component[field]) ? new Intl.NumberFormat("es-CL").format(Number(component[field])) : "—"}</td>)}
          </tr>;
        })}</tbody>
      </table>
      {array(plan.components).length === 0 && <p>服务端未提供组件占用明细。</p>}
    </div>}
    <ol>{array(plan.items).map((item, index) => <li key={`${String(item.internal_sku)}-${index}`}><strong>SKU {text(item.internal_sku)}</strong><span>{text(item.status, statusLabels[status] || status)}</span>{array(item.links).map((link, child) => <span className="pi-plan-step" key={child}>{channelLabel(accounts, String(link.channel_account_key || ""))} · {text(link.listing_key)} / {text(link.member_key)}：{numberText(link.observed_quantity)} → {numberText(link.target_quantity)} 套（每套 {numberText(link.units_per_sale)} 件）</span>)}{array(item.steps).map((step, child) => <span className="pi-plan-step" key={`step-${child}`}>{channelLabel(accounts, String(step.channel_account_key || ""))} · {text(step.status)} · 变化 {numberText(Math.abs(Number(step.delta || 0)))} 件</span>)}</li>)}</ol>
    {status === "PREVIEW" && <><p className="pi-notice">该预览尚未写入渠道。确认后会把计划交给后台 Worker；请核对账号、链接身份、目标套数和组件占用。</p><div className="pi-actions"><button type="button" className="pi-button pi-primary" disabled={busy} onClick={onConfirm}>确认并同步渠道</button><button type="button" className="pi-button" disabled={busy} onClick={onEdit}>返回修改目标</button></div></>}
    {status === "UNKNOWN" && <><p className="pi-alert">结果未知，不代表成功。本页不会再次确认；先读取状态或提交只读核对。</p><button type="button" className="pi-button pi-primary" disabled={busy} onClick={onReconcile}>只读核对远端状态</button></>}
    {["QUEUED", "RUNNING"].includes(status) && <p role="status" className="pi-notice">Worker 正在处理；页面会定时读取同一计划。库存占用与每个链接结果以服务端为准。</p>}
    {["FAILED", "NEEDS_REVIEW", "SUCCEEDED"].includes(status) && <p className="pi-notice">{status === "SUCCEEDED" ? "计划已完成。渠道数量不会自动回写为本地实物库存。" : "未完成项目已保留在计划结果中；原计划不会重发，请核对逐项结果后准备新的预览。"}</p>}
  </article>;
}

export default ProductInventoryPage;
