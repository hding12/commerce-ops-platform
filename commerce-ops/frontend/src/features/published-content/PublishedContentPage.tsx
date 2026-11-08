import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiRequest } from "../../shared/api/client";
import { useModalFocus } from "../../shared/hooks/useModalFocus";
import {
  accountApiUrl, accountEnvelope, buildPreviewTargets, canConfirmPlan, catalogEnvelope, catalogPageUrl,
  groupFamilies, MAX_SELECTION, modeLabel, normalizeStatus, planApiUrl, planEnvelope, plansEnvelope,
  readEnvelope, safeImageUrl, storageKey, toggleSelection,
  type CatalogRow, type ContentEdit, type ContentRow, type Plan, type PlanRow,
} from "./publishedContentDomain";
import "./published-content.css";

type View = "catalog" | "plans";
type Tone = "info" | "success" | "warning" | "error";
type Status = { message: string; tone: Tone };
const randomKey = () => crypto.randomUUID().replaceAll("-", "");
const actorId = () => document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? "";
const actorRole = () => document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toUpperCase() ?? "";
const canDraftRole = (role: string) => ["EDITOR", "PUBLISHER", "ADMIN"].includes(role);
const canExecuteRole = (role: string) => ["PUBLISHER", "ADMIN"].includes(role);
const errorMessage = (error: unknown) => error instanceof ApiError ? `${error.message}${error.requestId ? `（请求 ID：${error.requestId}）` : ""}` : error instanceof Error ? error.message : "请求未完成，请刷新并核对状态。";
const statusClass = (status: string) => `pc-state pc-state-${status.toLowerCase().replace(/[^a-z0-9_-]/g, "-")}`;

export interface PublishedContentPageProps { initialAccountKey?: string; productKey?: string }

export function PublishedContentPage({ initialAccountKey, productKey }: PublishedContentPageProps = {}) {
  const initialUrl = new URL(window.location.href);
  const initialProductKey = productKey ?? initialUrl.searchParams.get("product_key") ?? "";
  const requestedAccount = initialAccountKey ?? initialUrl.searchParams.get("channel_account_key") ?? "";
  const requestedPlan = initialUrl.searchParams.get("plan_id") ?? "";
  const requestedView = initialUrl.searchParams.get("view");
  const [view, setView] = useState<View>(requestedView === "plans" || requestedPlan ? "plans" : "catalog");
  const [accounts, setAccounts] = useState<Array<{ channel_account_key: string; display_name?: string | null }>>([]);
  const [accountKey, setAccountKey] = useState("");
  const [catalogRows, setCatalogRows] = useState<CatalogRow[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [readRows, setReadRows] = useState<Map<string, ContentRow>>(new Map());
  const [edits, setEdits] = useState<Map<string, ContentEdit>>(new Map());
  const [plan, setPlan] = useState<Plan | null>(null);
  const [plans, setPlans] = useState<Plan[]>([]);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [catalogLoading, setCatalogLoading] = useState(false);
  const [status, setStatus] = useState<Status>({ message: "正在载入渠道账号…", tone: "info" });
  const [imagePreview, setImagePreview] = useState<{ url: string; label: string } | null>(null);
  const [titleBulkValue, setTitleBulkValue] = useState("");
  const [descriptionBulkValue, setDescriptionBulkValue] = useState("");
  const [reasonValue, setReasonValue] = useState("运营调整标题与描述");
  const [actor] = useState(() => actorId());
  const [role] = useState(() => actorRole());
  const canDraft = canDraftRole(role);
  const canExecute = canExecuteRole(role);
  const generation = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const accountRef = useRef("");
  const planRef = useRef<Plan | null>(null);
  const dialogRef = useRef<HTMLElement | null>(null);
  const imageDialogRef = useRef<HTMLElement | null>(null);
  const confirmBlockedRef = useRef(false);
  const [confirmBlocked, setConfirmBlocked] = useState(false);
  const updateConfirmBlocked = (blocked: boolean) => { confirmBlockedRef.current = blocked; setConfirmBlocked(blocked); };
  const confirmKeys = useRef(new Map<string, string>());
  const reconcileKeys = useRef(new Map<string, string>());
  const requestedPlanRef = useRef(requestedPlan);
  const loadedAccountRef = useRef("");
  const loadingCatalogAccountRef = useRef("");
  const catalogRowsRef = useRef<CatalogRow[]>([]);
  const cursorRef = useRef<string | null>(null);
  const catalogCountRef = useRef(0);

  useEffect(() => { accountRef.current = accountKey; }, [accountKey]);
  useEffect(() => { planRef.current = plan; }, [plan]);
  useModalFocus(confirmOpen, dialogRef, () => setConfirmOpen(false), busy);
  useModalFocus(Boolean(imagePreview), imageDialogRef, () => setImagePreview(null));

  const updateUrl = useCallback((next: { account?: string; view?: View; planId?: string | null }) => {
    const url = new URL(window.location.href);
    if (next.account !== undefined) {
      if (next.account) url.searchParams.set("channel_account_key", next.account);
      else url.searchParams.delete("channel_account_key");
    }
    if (next.view !== undefined) url.searchParams.set("view", next.view);
    if (next.planId !== undefined) {
      if (next.planId) url.searchParams.set("plan_id", next.planId);
      else url.searchParams.delete("plan_id");
    }
    if (initialProductKey) url.searchParams.set("product_key", initialProductKey);
    else url.searchParams.delete("product_key");
    window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
  }, [initialProductKey]);

  const setCurrentPlan = useCallback((next: Plan | null) => { planRef.current = next; setPlan(next); }, []);

  const readStoredKey = (operation: "confirm" | "reconcile", planId: string): string | null => {
    const map = operation === "confirm" ? confirmKeys.current : reconcileKeys.current;
    const cached = map.get(planId);
    if (cached) return cached;
    if (!actor || !accountKey) return null;
    const key = storageKey(actor, accountKey, planId, operation);
    const stored = sessionStorage.getItem(key);
    if (stored !== null) {
      if (!/^[a-f0-9]{32}$/.test(stored)) throw new Error("发现无法验证的上次请求记录；已停止生成新请求键，请先读取计划状态核对。");
      map.set(planId, stored); return stored;
    }
    const generated = randomKey(); sessionStorage.setItem(key, generated); map.set(planId, generated); return generated;
  };

  const loadCatalog = useCallback(async (reset: boolean): Promise<boolean> => {
    const account = accountRef.current;
    if (!account) return false;
    if (reset) {
      generation.current += 1; controller.current?.abort();
      catalogRowsRef.current = []; setCatalogRows([]); catalogCountRef.current = 0; setCursor(null); cursorRef.current = null; setSelected(new Set()); setReadRows(new Map()); setEdits(new Map()); setCurrentPlan(null);
      updateConfirmBlocked(false); setConfirmOpen(false); updateUrl({ view: "catalog", planId: null });
    }
    const currentGeneration = generation.current;
    const nextController = new AbortController(); controller.current?.abort(); controller.current = nextController;
    setCatalogLoading(true); setBusy(true); setStatus({ message: reset ? "正在读取渠道目录…" : "正在载入更多商品…", tone: "info" });
    const nextCursor = reset ? null : cursorRef.current;
    try {
      const result = await apiRequest(catalogPageUrl(account, nextCursor, initialProductKey), { signal: nextController.signal, schema: catalogEnvelope });
      if (currentGeneration !== generation.current || account !== accountRef.current) return false;
      const incoming = result.data.rows;
      const merged = new Map((reset ? [] : catalogRowsRef.current).map((row) => [row.item_id, row]));
      incoming.forEach((row) => merged.set(row.item_id, row));
      const nextRows = [...merged.values()];
      catalogRowsRef.current = nextRows;
      catalogCountRef.current = nextRows.length;
      setCatalogRows(nextRows);
      cursorRef.current = result.data.next_cursor ?? null;
      setCursor(cursorRef.current);
      setStatus({ message: `${reset ? "已载入" : "累计载入"} ${reset ? incoming.length : nextRows.length} 个商品${result.data.next_cursor ? "；可继续载入" : "。"}`, tone: "success" });
      return true;
    } catch (error) {
      if (currentGeneration === generation.current && !nextController.signal.aborted) setStatus({ message: `目录读取失败：${errorMessage(error)}`, tone: "error" });
      return false;
    } finally {
      if (currentGeneration === generation.current && account === accountRef.current) { setCatalogLoading(false); setBusy(false); }
    }
  }, [initialProductKey, setCurrentPlan, updateUrl]);

  const loadPlan = useCallback(async (planId: string, accountOverride?: string) => {
    const account = accountOverride ?? accountRef.current;
    if (!account || !planId) return;
    const currentGeneration = generation.current;
    setBusy(true); setStatus({ message: "正在读取计划状态…", tone: "info" });
    try {
      const result = await apiRequest(planApiUrl(account, planId), { schema: planEnvelope });
      if (currentGeneration !== generation.current || account !== accountRef.current) return;
      updateConfirmBlocked(["UNKNOWN", "SENDING", "RUNNING", "PARTIAL", "SUCCEEDED"].includes(result.data.status.toUpperCase()));
      setCurrentPlan(result.data); setView("plans"); setPlans((old) => [result.data, ...old.filter((entry) => entry.plan_id !== result.data.plan_id)]);
      updateUrl({ account, view: "plans", planId: result.data.plan_id });
      setStatus({ message: `已读取计划状态：${normalizeStatus(result.data.status)}。读取不会重新提交渠道内容。`, tone: "info" });
    } catch (error) {
      if (currentGeneration === generation.current) setStatus({ message: `计划读取失败：${errorMessage(error)}`, tone: "error" });
    } finally { if (currentGeneration === generation.current) setBusy(false); }
  }, [setCurrentPlan, updateUrl]);

  const loadPlans = useCallback(async (accountOverride?: string) => {
    const account = accountOverride ?? accountRef.current;
    if (!account) return;
    const currentGeneration = generation.current;
    setBusy(true); setStatus({ message: "正在读取计划与逐项结果…", tone: "info" });
    try {
      const result = await apiRequest(accountApiUrl(account, "/plans"), { schema: plansEnvelope });
      if (currentGeneration !== generation.current || account !== accountRef.current) return;
      setPlans(result.data.plans); setView("plans"); updateUrl({ account, view: "plans", planId: null });
      setCurrentPlan(null); updateConfirmBlocked(true);
      setStatus({ message: `${result.data.plans.length} 条计划已载入；逐项状态可继续读取。`, tone: "success" });
    } catch (error) {
      if (currentGeneration === generation.current) setStatus({ message: `计划列表读取失败：${errorMessage(error)}`, tone: "error" });
    } finally { if (currentGeneration === generation.current) setBusy(false); }
  }, [setCurrentPlan, updateUrl]);

  useEffect(() => {
    const controller = new AbortController();
    void apiRequest("/api/v1/channel/content/accounts", { signal: controller.signal, schema: accountEnvelope }).then((result) => {
      if (controller.signal.aborted) return;
      setAccounts(result.data.accounts);
      const chosen = result.data.accounts.find((entry) => entry.channel_account_key === requestedAccount) ?? result.data.accounts[0];
      if (!chosen) { setStatus({ message: "当前没有可访问的 Mercado Libre 渠道账号。", tone: "warning" }); return; }
      setAccountKey(chosen.channel_account_key); accountRef.current = chosen.channel_account_key;
      updateUrl({ account: chosen.channel_account_key });
    }).catch((error: unknown) => { if (!controller.signal.aborted) setStatus({ message: `渠道账号读取失败：${errorMessage(error)}`, tone: "error" }); });
    return () => controller.abort();
  }, [requestedAccount, updateUrl]);

  useEffect(() => {
    if (!accountKey || loadedAccountRef.current === accountKey) return;
    const currentGeneration = ++generation.current;
    let cancelled = false;
    const isCatalog = !requestedPlanRef.current && requestedView !== "plans";
    if (isCatalog) loadingCatalogAccountRef.current = accountKey;
    queueMicrotask(() => {
      if (cancelled) return;
      if (requestedPlanRef.current) { const planId = requestedPlanRef.current; requestedPlanRef.current = ""; loadedAccountRef.current = accountKey; void loadPlan(planId, accountKey); }
      else if (requestedView === "plans") { loadedAccountRef.current = accountKey; void loadPlans(accountKey); }
      else void loadCatalog(true).then((loaded) => {
        if (loaded && !cancelled && accountRef.current === accountKey) loadedAccountRef.current = accountKey;
        if (loadingCatalogAccountRef.current === accountKey) loadingCatalogAccountRef.current = "";
      });
    });
    return () => {
      cancelled = true;
      generation.current = Math.max(generation.current, currentGeneration + 1);
      controller.current?.abort();
      if (loadingCatalogAccountRef.current === accountKey) loadingCatalogAccountRef.current = "";
    };
  }, [accountKey, loadCatalog, loadPlan, loadPlans, requestedView]);

  const families = useMemo(() => {
    const needle = search.trim().toLocaleLowerCase();
    return groupFamilies(catalogRows).filter((family) => !needle || family.rows.some((row) => `${row.title ?? ""} ${row.family_name ?? ""} ${row.item_id}`.toLocaleLowerCase().includes(needle)));
  }, [catalogRows, search]);

  const changeSelection = (ids: string[], checked: boolean) => {
    const result = toggleSelection(selected, ids, checked);
    if (!result.accepted) { setStatus({ message: `一次最多选择 ${MAX_SELECTION} 个商品项目。`, tone: "warning" }); return; }
    setSelected(result.selection); setCurrentPlan(null); updateConfirmBlocked(false);
    setReadRows((old) => new Map([...old].filter(([id]) => result.selection.has(id))));
    setEdits((old) => new Map([...old].filter(([id]) => result.selection.has(id))));
    setStatus({ message: `已选 ${result.selection.size} 项。读取最新渠道内容后才能拟定修改。`, tone: "info" });
  };

  const readSelection = async () => {
    if (!canDraft || !selected.size || busy) return;
    const account = accountKey; const currentGeneration = generation.current; const ids = [...selected];
    setBusy(true); setStatus({ message: "正在读取所选链接的最新标题与描述…", tone: "info" });
    try {
      const key = randomKey();
      const result = await apiRequest(accountApiUrl(account, "/read"), { method: "POST", idempotencyKey: key, body: { item_ids: ids }, schema: readEnvelope });
      if (currentGeneration !== generation.current || account !== accountRef.current) return;
      const fresh = new Map(result.data.rows.map((row) => [row.item_id, row]));
      setReadRows(fresh);
      setEdits((old) => {
        const next = new Map<string, ContentEdit>();
        for (const id of ids) {
          const row = fresh.get(id); if (!row) continue;
          next.set(id, old.get(id) ?? { title: row.mode === "user_product" ? row.family_name ?? "" : row.title ?? "", description: row.description ?? "", titleEnabled: false, descriptionEnabled: false });
        }
        return next;
      });
      setCurrentPlan(null); updateConfirmBlocked(false);
      setStatus({ message: `已读取 ${fresh.size}/${ids.length} 个项目。保留已有输入；请勾选需要修改的字段。`, tone: fresh.size === ids.length ? "success" : "warning" });
    } catch (error) { if (currentGeneration === generation.current) setStatus({ message: `内容读取失败：${errorMessage(error)}`, tone: "error" }); }
    finally { if (currentGeneration === generation.current) setBusy(false); }
  };

  const updateEdit = (itemId: string, patch: Partial<ContentEdit>) => {
    setEdits((old) => { const next = new Map(old); const current = next.get(itemId); if (current) next.set(itemId, { ...current, ...patch }); return next; });
    setCurrentPlan(null); updateConfirmBlocked(false);
  };

  const applyBulk = (field: "title" | "description", enabled: boolean, value: string) => {
    setEdits((old) => {
      const next = new Map(old);
      for (const id of selected) {
        const edit = next.get(id); const row = readRows.get(id); if (!edit || !row) continue;
        const editable = field === "title" ? row.title_editable !== false && row.read_state !== "BLOCKED" : row.description_editable !== false && row.read_state !== "BLOCKED";
        if (!editable) continue;
        next.set(id, { ...edit, [`${field}Enabled`]: enabled, ...(enabled ? { [field]: value } : {}) });
      }
      return next;
    });
    if (field === "title") { if (enabled) setTitleBulkValue(value); }
    else { if (enabled) setDescriptionBulkValue(value); }
    setCurrentPlan(null); updateConfirmBlocked(false);
  };

  const preview = async () => {
    if (!canDraft || !selected.size || busy) return;
    const targets = buildPreviewTargets(selected, readRows, edits);
    if (!targets.length) { setStatus({ message: "请至少勾选一项可修改的标题或描述。", tone: "warning" }); return; }
    if (targets.length > MAX_SELECTION || targets.some((target) => [target.title, target.description].some((value) => value !== undefined && !value.trim()))) {
      setStatus({ message: "本次修改项目超过上限或包含空白内容，请修正后重试。", tone: "error" }); return;
    }
    const reason = reasonValue.trim();
    if (!reason || reason.length > 500) { setStatus({ message: "请填写不超过 500 字的修改原因。", tone: "warning" }); return; }
    const account = accountKey; const currentGeneration = generation.current; const key = randomKey();
    setBusy(true); setStatus({ message: "正在生成字段级预览…", tone: "info" });
    try {
      const result = await apiRequest(accountApiUrl(account, "/preview"), { method: "POST", idempotencyKey: key, body: { targets, reason }, schema: planEnvelope });
      if (currentGeneration !== generation.current || account !== accountRef.current) return;
      updateConfirmBlocked(false); confirmKeys.current.delete(result.data.plan_id); reconcileKeys.current.delete(result.data.plan_id);
      setCurrentPlan(result.data); setPlans((old) => [result.data, ...old.filter((entry) => entry.plan_id !== result.data.plan_id)]); setView("plans");
      updateUrl({ account, view: "plans", planId: result.data.plan_id });
      setStatus({ message: "预览已生成。逐字段核对旧值、新值、共享影响和阻断原因。", tone: "success" });
    } catch (error) { if (currentGeneration === generation.current) setStatus({ message: `预览失败：${errorMessage(error)}`, tone: "error" }); }
    finally { if (currentGeneration === generation.current) setBusy(false); }
  };

  const operationKey = (operation: "confirm" | "reconcile", planId: string) => {
    try {
      const cachedMap = operation === "confirm" ? confirmKeys.current : reconcileKeys.current;
      const cached = cachedMap.get(planId); if (cached) return cached;
      if (!actor) return "";
      return readStoredKey(operation, planId);
    } catch (error) { setStatus({ message: errorMessage(error), tone: "error" }); return ""; }
  };

  const confirmPlan = async () => {
    const current = planRef.current;
    if (!current || !canConfirmPlan(current, canExecute, confirmBlockedRef.current) || busy) return;
    const key = operationKey("confirm", current.plan_id);
    if (!key) { setStatus({ message: "缺少可验证的执行身份或幂等记录；已停止提交。", tone: "error" }); return; }
    const currentGeneration = generation.current; const account = accountKey;
    setBusy(true); setConfirmOpen(false); setStatus({ message: "正在确认并执行已预览的逐字段更新…", tone: "info" });
    try {
      const result = await apiRequest(planApiUrl(account, current.plan_id, "/confirm"), { method: "POST", idempotencyKey: key, body: { expected_version: current.version }, schema: planEnvelope });
      if (currentGeneration !== generation.current || account !== accountRef.current || planRef.current?.plan_id !== current.plan_id) return;
      updateConfirmBlocked(true); setCurrentPlan(result.data); setPlans((old) => [result.data, ...old.filter((entry) => entry.plan_id !== result.data.plan_id)]);
      setStatus({ message: result.data.status.toUpperCase() === "UNKNOWN" ? "执行结果未知。不要重新提交；请使用只读核对。" : `确认已返回：${normalizeStatus(result.data.status)}。请检查逐项状态。`, tone: result.data.status.toUpperCase() === "UNKNOWN" ? "warning" : "success" });
    } catch (error) {
      if (currentGeneration !== generation.current || account !== accountRef.current) return;
      updateConfirmBlocked(true);
      setStatus({ message: `确认请求未能确认结果；不会自动重发。正在读取计划状态：${errorMessage(error)}`, tone: "warning" });
      try {
        const recovered = await apiRequest(planApiUrl(account, current.plan_id), { schema: planEnvelope });
        if (currentGeneration !== generation.current || account !== accountRef.current) return;
        setCurrentPlan(recovered.data); setPlans((old) => [recovered.data, ...old.filter((entry) => entry.plan_id !== recovered.data.plan_id)]);
        setStatus({ message: `确认响应未完成；当前计划状态为 ${normalizeStatus(recovered.data.status)}。请检查逐项结果，只对 UNKNOWN 使用只读核对。`, tone: "warning" });
      } catch (recoveryError) {
        setStatus({ message: `确认结果待核对，计划读取也失败：${errorMessage(recoveryError)}。请手动读取此计划，不要重复提交。`, tone: "error" });
      }
    } finally { if (currentGeneration === generation.current) setBusy(false); }
  };

  const reconcile = async () => {
    const current = planRef.current;
    if (!current || !canExecute || busy || !current.rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.status.toUpperCase()))) return;
    const key = operationKey("reconcile", current.plan_id);
    if (!key) { setStatus({ message: "无法恢复原核对请求键；已停止重复核对。", tone: "error" }); return; }
    const currentGeneration = generation.current; const account = accountKey;
    setBusy(true); setStatus({ message: "正在只读核对远端内容…", tone: "info" });
    try {
      const result = await apiRequest(planApiUrl(account, current.plan_id, "/reconcile"), { method: "POST", idempotencyKey: key, body: {}, schema: planEnvelope });
      if (currentGeneration !== generation.current || account !== accountRef.current || planRef.current?.plan_id !== current.plan_id) return;
      setCurrentPlan(result.data); setPlans((old) => [result.data, ...old.filter((entry) => entry.plan_id !== result.data.plan_id)]);
      const unresolved = result.data.rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.status.toUpperCase()));
      setStatus({ message: unresolved ? "对账后仍有结果未知或正在提交的字段；保留原计划，不重新提交。" : `只读核对完成：${normalizeStatus(result.data.status)}。`, tone: unresolved ? "warning" : "success" });
      if (!result.data.rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.status.toUpperCase()))) {
        if (actor) sessionStorage.removeItem(storageKey(actor, account, current.plan_id, "reconcile")); reconcileKeys.current.delete(current.plan_id);
      }
    } catch (error) { if (currentGeneration === generation.current) setStatus({ message: `只读核对未完成：${errorMessage(error)}。保持当前状态，刷新读取后再核对。`, tone: "error" }); }
    finally { if (currentGeneration === generation.current) setBusy(false); }
  };

  const changeAccount = (next: string) => {
    generation.current += 1; controller.current?.abort(); accountRef.current = next; loadedAccountRef.current = "";
    loadingCatalogAccountRef.current = "";
    setAccountKey(next); catalogRowsRef.current = []; setCatalogRows([]); catalogCountRef.current = 0; setCursor(null); cursorRef.current = null; setSelected(new Set()); setReadRows(new Map()); setEdits(new Map()); setCurrentPlan(null); setPlans([]); setBusy(false); setCatalogLoading(false); updateConfirmBlocked(false);
    updateUrl({ account: next, view: "catalog", planId: null });
  };
  const setViewAndUrl = (next: View) => {
    setView(next); updateUrl({ account: accountKey, view: next, planId: null });
    if (next === "plans") void loadPlans();
  };
  const toggleExpanded = (key: string) => setExpanded((old) => { const next = new Set(old); if (next.has(key)) next.delete(key); else next.add(key); return next; });
  const checkedState = (ids: string[]) => ({ checked: ids.length > 0 && ids.every((id) => selected.has(id)), indeterminate: ids.some((id) => selected.has(id)) && !ids.every((id) => selected.has(id)) });
  const titleReady = [...selected].filter((id) => readRows.get(id)?.title_editable !== false && readRows.get(id)?.read_state !== "BLOCKED");
  const descriptionReady = [...selected].filter((id) => readRows.get(id)?.description_editable !== false && readRows.get(id)?.read_state !== "BLOCKED");
  const titleBulkChecked = titleReady.length > 0 && titleReady.every((id) => edits.get(id)?.titleEnabled === true);
  const titleBulkMixed = titleReady.some((id) => edits.get(id)?.titleEnabled === true) && !titleBulkChecked;
  const descriptionBulkChecked = descriptionReady.length > 0 && descriptionReady.every((id) => edits.get(id)?.descriptionEnabled === true);
  const descriptionBulkMixed = descriptionReady.some((id) => edits.get(id)?.descriptionEnabled === true) && !descriptionBulkChecked;
  const updateBulkState = (field: "title" | "description", enabled: boolean, value: string) => applyBulk(field, enabled, value);

  return <main className="shell main published-content-page" id="main" tabIndex={-1}>
    <header className="pc-heading"><div><h1>编辑商品标题与描述</h1></div>
      <label className="pc-account">渠道账号<select aria-label="渠道账号" value={accountKey} disabled={busy || !accounts.length} onChange={(event) => changeAccount(event.target.value)}><option value="">选择渠道账号</option>{accounts.map((account) => <option key={account.channel_account_key} value={account.channel_account_key}>{account.display_name || account.channel_account_key}</option>)}</select></label>
    </header>
    {!canDraft && <p className="pc-callout">当前角色没有标题与描述拟定权限；可查看目录和历史计划。</p>}
    <p className={`pc-status pc-tone-${status.tone}`} role="status" aria-live="polite">{status.message}</p>
    <nav className="pc-tabs" aria-label="已发布内容视图"><button type="button" aria-pressed={view === "catalog"} disabled={busy} onClick={() => setViewAndUrl("catalog")}>商品目录</button><button type="button" aria-pressed={view === "plans"} disabled={busy} onClick={() => setViewAndUrl("plans")}>计划与结果</button></nav>

    {view === "catalog" && <section className="pc-panel" aria-label="目录选择">
      {initialProductKey && <p className="pc-context">仅显示本商品已关联的渠道链接。</p>}
      <div className="pc-toolbar"><label>筛选已载入商品<input type="search" value={search} disabled={catalogLoading} onChange={(event) => setSearch(event.target.value)} placeholder="标题、商品名称或 Item ID" /></label><span aria-live="polite">已选 {selected.size} 项（最多 {MAX_SELECTION}）</span><button type="button" disabled={!accountKey || busy} onClick={() => void loadCatalog(true)}>刷新目录</button><button type="button" disabled={!canDraft || busy || !selected.size} onClick={() => void readSelection()}>编辑所选</button><button type="button" disabled={!accountKey || busy} onClick={() => setViewAndUrl("plans")}>查看计划与结果</button></div>
      {cursor && <p className="pc-muted" role="status">目录仍有下一页；当前 Family 与商品组只汇总已载入链接。Family 名称的实际影响范围以预览列出的链接为准。</p>}
      <div className="pc-table-scroll" tabIndex={0} aria-label="已发布商品目录，可横向滚动"><table className="pc-table"><thead><tr><th>选择</th><th>商品 / 家族</th><th>已发布标题</th><th>渠道状态</th></tr></thead><tbody>
        {families.map((family) => {
          const ids = family.rows.map((row) => row.item_id); const checked = checkedState(ids);
          const hasFamily = family.rows.some((row) => row.mode === "user_product");
          const familyOpen = expanded.has(`family:${family.key}`);
          if (!hasFamily) return family.rows.map((row) => {
            const itemOpen = expanded.has(`item:${row.item_id}`);
            return <ContentItemRows key={row.item_id} row={row} depth={0} selected={selected.has(row.item_id)} disabled={!canDraft || busy} expanded={itemOpen} onToggle={(value) => changeSelection([row.item_id], value)} onExpand={() => toggleExpanded(`item:${row.item_id}`)} onImage={setImagePreview} />;
          });
          return <ContentFamilyRows key={family.key} family={family} selected={checked.checked} indeterminate={checked.indeterminate} disabled={!canDraft || busy} expanded={familyOpen} expandedItems={expanded} selectedIds={selected} onToggle={(ids, value) => changeSelection(ids, value)} onExpand={() => toggleExpanded(`family:${family.key}`)} onExpandItem={toggleExpanded} onImage={setImagePreview} />;
        })}
        {!families.length && <tr><td colSpan={4} className="pc-empty">{catalogLoading ? "正在读取商品…" : catalogRows.length ? "没有符合筛选条件的商品。" : "请选择渠道账号以载入目录。"}</td></tr>}
      </tbody></table></div>
      {cursor && <button type="button" className="pc-load-more" disabled={busy} onClick={() => void loadCatalog(false)}>载入更多</button>}
    </section>}

    {view === "catalog" && canDraft && selected.size > 0 && <section className="pc-panel pc-editor"><h2>拟定内容</h2><p className="pc-muted">只有勾选字段会覆盖渠道值；未勾选的字段不提交，空白不会被当作删除。</p>
      {readRows.size === 0 ? <p>先选择「编辑所选」读取当前渠道内容。</p> : <>
        {selected.size > 1 && <div className="pc-bulk"><h3>统一编辑（可逐项覆盖）</h3>
          <label><input type="checkbox" checked={titleBulkChecked} ref={(node) => { if (node) node.indeterminate = titleBulkMixed; }} disabled={busy || titleReady.length === 0} onChange={(event) => updateBulkState("title", event.target.checked, titleBulkValue)} />修改所有可编辑标题{titleBulkMixed && <span className="pc-warning">（部分项目已启用）</span>}</label>
          <input aria-label="统一标题" maxLength={Math.min(1000, ...titleReady.map((id) => readRows.get(id)?.max_title_length ?? 300))} value={titleBulkValue} disabled={busy || !titleBulkChecked} onChange={(event) => { setTitleBulkValue(event.target.value); if (titleBulkChecked) applyBulk("title", true, event.target.value); }} />
          <label><input type="checkbox" checked={descriptionBulkChecked} ref={(node) => { if (node) node.indeterminate = descriptionBulkMixed; }} disabled={busy || descriptionReady.length === 0} onChange={(event) => updateBulkState("description", event.target.checked, descriptionBulkValue)} />修改所有可编辑描述{descriptionBulkMixed && <span className="pc-warning">（部分项目已启用）</span>}</label>
          <textarea aria-label="统一描述" rows={4} maxLength={5000} value={descriptionBulkValue} disabled={busy || !descriptionBulkChecked} onChange={(event) => { setDescriptionBulkValue(event.target.value); if (descriptionBulkChecked) applyBulk("description", true, event.target.value); }} />
        </div>}
        {status.tone === "error" && <p className="pc-editor-error" role="alert">{status.message}</p>}
        <div className="pc-targets">{[...selected].map((id) => {
          const row = readRows.get(id); const edit = edits.get(id);
          if (!row || !edit) return <details className="pc-target" key={id} open><summary>{id} · 读取结果缺失</summary><p className="pc-warning">读取结果缺失，不能拟定修改。</p></details>;
          const blocked = row.read_state === "BLOCKED";
          const label = row.title || id;
          const changedCount = Number(edit.titleEnabled) + Number(edit.descriptionEnabled);
          return <details className="pc-target" key={id} open><summary>{label} <small>{id} · {modeLabel(row.mode)} · 已启用 {changedCount} 个字段</small></summary>
            {blocked && <p className="pc-warning">当前链接不可修改：{row.reason_code || "渠道读取或状态核验失败"}</p>}
            <label className="pc-field-check"><input type="checkbox" checked={edit.titleEnabled} disabled={busy || blocked || row.title_editable === false} onChange={(event) => updateEdit(id, { titleEnabled: event.target.checked })} />{row.mode === "user_product" ? "修改 Family 共用名称（平台生成各链接标题）" : "修改标题"}</label>
            <input aria-label={`${row.mode === "user_product" ? "Family 共用名称" : "标题"}：${label}`} maxLength={row.max_title_length ?? 300} value={edit.title} disabled={busy || blocked || !edit.titleEnabled || row.title_editable === false} onChange={(event) => updateEdit(id, { title: event.target.value })} />
            {row.title_editable === false && <p className="pc-muted">{row.title_reason || "当前名称不可修改；描述仍可独立处理。"}</p>}
            <label className="pc-field-check"><input type="checkbox" checked={edit.descriptionEnabled} disabled={busy || blocked || row.description_editable === false} onChange={(event) => updateEdit(id, { descriptionEnabled: event.target.checked })} />修改描述（此字段按链接独立处理）</label>
            <textarea aria-label={`描述：${label}`} rows={5} maxLength={5000} value={edit.description} disabled={busy || blocked || !edit.descriptionEnabled || row.description_editable === false} onChange={(event) => updateEdit(id, { description: event.target.value })} />
            {row.description_editable === false && <p className="pc-muted">当前描述不可修改。</p>}
          </details>;
        })}</div>
        <div className="pc-editor-actions"><label className="pc-reason">修改原因<input id="pc-reason" maxLength={500} value={reasonValue} onChange={(event) => setReasonValue(event.target.value)} /></label>
        <button type="button" className="pc-primary" disabled={busy || !canDraft} onClick={() => void preview()}>预览改动</button></div>
      </>}
    </section>}

    {view === "plans" && <section className="pc-panel pc-history"><div className="pc-section-head"><div><h2>计划与结果</h2><p className="pc-muted">历史计划只读恢复。未知结果只做核对，不重新提交字段。</p></div><button type="button" disabled={busy || !accountKey} onClick={() => void loadPlans()}>刷新计划</button></div>
      {plan ? <PlanDetails plan={plan} canExecute={canExecute} confirmBlocked={confirmBlocked} busy={busy} onConfirm={() => setConfirmOpen(true)} onReconcile={() => void reconcile()} onBack={() => { setCurrentPlan(null); updateConfirmBlocked(true); updateUrl({ view: "plans", planId: null }); }} /> : <div className="pc-plan-list">{plans.map((entry) => <article key={entry.plan_id}><button type="button" disabled={busy} onClick={() => void loadPlan(entry.plan_id)}>{entry.plan_id} · {normalizeStatus(entry.status)} · {entry.rows.length} 个字段结果</button><span>{entry.created_at || "时间未知"}</span></article>)}{!plans.length && <p className="pc-empty">暂无计划记录；可从目录拟定新预览。</p>}</div>}
    </section>}

    {confirmOpen && plan && <div className="pc-dialog-backdrop" role="presentation"><section ref={dialogRef} className="pc-dialog" tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="pc-confirm-title"><h2 id="pc-confirm-title">明确确认并执行</h2><p>将按预览中的字段逐项核对并更新。Family 名称可能影响整个共享 Family；描述逐链接修改。未知结果不会自动重发。</p><PlanRows plan={plan} /><footer><button type="button" disabled={busy} onClick={() => setConfirmOpen(false)}>返回检查</button><button type="button" className="pc-primary" disabled={busy || !canConfirmPlan(plan, canExecute, confirmBlocked)} onClick={() => void confirmPlan()}>明确确认并执行</button></footer></section></div>}
    {imagePreview && <div className="pc-dialog-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setImagePreview(null); }}><section ref={imageDialogRef} tabIndex={-1} className="pc-image-dialog" role="dialog" aria-modal="true" aria-labelledby="pc-image-title"><button type="button" aria-label="关闭图片预览" onClick={() => setImagePreview(null)}>关闭</button><h2 id="pc-image-title">{imagePreview.label}</h2><img src={imagePreview.url} alt={`${imagePreview.label}缩略图预览`} /></section></div>}
  </main>;
}
function ContentFamilyRows({ family, selected, indeterminate, disabled, expanded, expandedItems, selectedIds, onToggle, onExpand, onExpandItem, onImage }: {
  family: { key: string; name: string; rows: CatalogRow[] }; selected: boolean; indeterminate: boolean; disabled: boolean; expanded: boolean; expandedItems: Set<string>; selectedIds: Set<string>;
  onToggle: (ids: string[], checked: boolean) => void; onExpand: () => void; onExpandItem: (key: string) => void; onImage: (image: { url: string; label: string } | null) => void;
}) {
  const itemIds = family.rows.map((row) => row.item_id);
  const userProducts = new Map<string, CatalogRow[]>();
  for (const row of family.rows) { const key = row.user_product_id || `item:${row.item_id}`; userProducts.set(key, [...(userProducts.get(key) ?? []), row]); }
  return <>
    <tr className="pc-family-row"><td><input type="checkbox" aria-label={`选择当前已载入的 Family 项目 ${family.name}`} checked={selected} ref={(node) => { if (node) node.indeterminate = indeterminate; }} disabled={disabled} onChange={(event) => onToggle(itemIds, event.target.checked)} /></td><td><button type="button" className="pc-disclosure" aria-expanded={expanded} onClick={onExpand}>{expanded ? "收起" : "展开"} Family</button><ImageButton url={family.rows[0]?.thumbnail ?? null} label={family.name} disabled={disabled} onImage={onImage} /><strong>{family.name}</strong>{family.rows[0]?.family_id && <small>Family {family.rows[0].family_id}</small>}</td><td>{family.rows.length} 个已载入链接项目</td><td>Family</td></tr>
    {expanded && [...userProducts.entries()].map(([key, rows]) => {
      const name = rows[0]?.user_product_id || rows[0]?.family_name || "平台商品"; const ids = rows.map((row) => row.item_id); const state = { checked: ids.every((id) => selectedIds.has(id)), indeterminate: ids.some((id) => selectedIds.has(id)) && !ids.every((id) => selectedIds.has(id)) }; const open = expandedItems.has(`up:${key}`);
      return <Fragment key={key}><tr className="pc-up-row"><td><input type="checkbox" aria-label={`选择商品组 ${name}`} checked={state.checked} ref={(node) => { if (node) node.indeterminate = state.indeterminate; }} disabled={disabled} onChange={(event) => onToggle(ids, event.target.checked)} /></td><td><button type="button" className="pc-disclosure" aria-expanded={open} onClick={() => onExpandItem(`up:${key}`)}>{open ? "收起" : "展开"} 商品组</button><ImageButton url={rows[0]?.thumbnail ?? null} label={name} disabled={disabled} onImage={onImage} /><strong>{name}</strong></td><td>商品名称（平台生成最终标题）</td><td>UP</td></tr>
        {open && rows.map((row) => <ContentItemRows key={row.item_id} row={row} depth={2} selected={selectedIds.has(row.item_id)} disabled={disabled} expanded={expandedItems.has(`item:${row.item_id}`)} onToggle={(value) => onToggle([row.item_id], value)} onExpand={() => onExpandItem(`item:${row.item_id}`)} onImage={onImage} />)}
      </Fragment>;
    })}
  </>;
}

function ContentItemRows({ row, depth, selected, disabled, expanded, onToggle, onExpand, onImage }: {
  row: CatalogRow; depth: number; selected: boolean; disabled: boolean; expanded: boolean; onToggle: (value: boolean) => void; onExpand: () => void; onImage: (image: { url: string; label: string } | null) => void;
}) {
  const permalink = safeImageUrl(row.permalink);
  return <>
    <tr data-depth={depth}><td><input type="checkbox" aria-label={`选择商品 ${row.title || row.item_id}`} checked={selected} disabled={disabled} onChange={(event) => onToggle(event.target.checked)} /></td><td>{row.variations.length > 0 && <button type="button" className="pc-disclosure" aria-expanded={expanded} onClick={onExpand}>{expanded ? "收起" : "展开"} 商品</button>}<ImageButton url={row.thumbnail ?? null} label={row.title || row.item_id} disabled={disabled} onImage={onImage} /><strong>{row.title || row.item_id}</strong><small>{row.item_id}</small><small>{modeLabel(row.mode)}</small>{permalink && <a href={permalink} target="_blank" rel="noreferrer">查看渠道商品</a>}</td><td>{row.mode === "user_product" ? "商品名称由 Family 控制" : row.title || "—"}</td><td>{row.status || "未知"}{row.reason && <small className="pc-warning">{row.reason}</small>}</td></tr>
    {expanded && row.variations.map((variation) => <tr key={`${row.item_id}:${variation.id}`} className="pc-variation-row"><td>—</td><td><ImageButton url={variation.thumbnail ?? null} label={variation.label || "变体"} disabled={disabled} onImage={onImage} /><span>{variation.label || "变体"}</span><small>变体 {variation.id}</small></td><td>标题与描述随商品项目共享</td><td>变体说明；不单独提交</td></tr>)}
  </>;
}

function ImageButton({ url, label, disabled, onImage }: { url: string | null; label: string; disabled: boolean; onImage: (image: { url: string; label: string } | null) => void }) {
  const safe = safeImageUrl(url);
  return safe ? <button type="button" className="pc-image-button" aria-label={`放大预览：${label}`} disabled={disabled} onClick={() => onImage({ url: safe, label })}><img src={safe} alt="" loading="lazy" /></button> : <span className="pc-image-empty">无图</span>;
}

function PlanDetails({ plan, canExecute, confirmBlocked, busy, onConfirm, onReconcile, onBack }: { plan: Plan; canExecute: boolean; confirmBlocked: boolean; busy: boolean; onConfirm: () => void; onReconcile: () => void; onBack: () => void }) {
  const hasUnknown = plan.rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.status.toUpperCase()));
  return <div className="pc-plan-detail"><div className="pc-section-head"><div><h3>计划 {plan.plan_id}</h3><p>{normalizeStatus(plan.status)} · 版本 {plan.version} · {plan.created_at || "创建时间未知"}{plan.reason ? ` · 原因：${plan.reason}` : ""}</p></div><button type="button" onClick={onBack}>返回计划列表</button></div>
    <PlanRows plan={plan} />
    {hasUnknown && <p className="pc-callout" role="status">结果未知或正在提交。不要重新预览或再次确认；使用只读核对读取实际远端内容。</p>}
    <div className="pc-plan-actions">{canExecute && hasUnknown && <button type="button" disabled={busy} onClick={onReconcile}>核对未确定结果</button>}{canConfirmPlan(plan, canExecute, confirmBlocked) && <button type="button" className="pc-primary" disabled={busy} onClick={onConfirm}>确认并执行</button>}</div>
  </div>;
}

function PlanRows({ plan }: { plan: Plan }) {
  return <div className="pc-table-scroll"><table className="pc-table pc-plan-table"><thead><tr><th>项目 / 字段</th><th>结果</th><th>修改前</th><th>修改后</th><th>对账观察</th><th>共享影响 / 原因</th></tr></thead><tbody>{plan.rows.map((row: PlanRow) => <tr key={row.row_id}><td>{row.item_id}<small>{row.field === "title" ? row.api_field === "family_name" ? "Family 共用名称" : "标题" : row.field === "description" ? "描述" : "内容"}</small></td><td><strong className={statusClass(row.status)}>{normalizeStatus(row.status)}</strong></td><td className="pc-pre-wrap">{row.before ?? "（空）"}</td><td className="pc-pre-wrap">{row.after ?? "（空）"}</td><td>{row.observed == null ? "尚无观察结果" : <details><summary>查看核对结果</summary><pre className="pc-pre-wrap">{formatObserved(row.observed)}</pre>{row.observed_at && <small>核对时间：{row.observed_at}</small>}</details>}</td><td>{row.affected_item_ids.length > 1 ? `影响链接：${row.affected_item_ids.join("、")}` : "仅当前商品"}{row.reason && <small className="pc-warning">{row.reason}</small>}</td></tr>)}</tbody></table></div>;
}

function formatObserved(value: unknown): string {
  if (typeof value === "string") return value;
  try { return JSON.stringify(value, null, 2) ?? String(value); }
  catch { return String(value); }
}

