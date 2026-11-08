import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { ApiError, apiRequest } from "../../shared/api/client";
import { ErrorState, LoadingState } from "../../shared/components/States";
import {
  dataOf, fieldLabel, formatValue, gridId, gridQueryPath, isObject, isSafeToken, measureTypeLabel, textValue,
  parseGridSchema, parseRowsTsv, safeReturnPath, unitIds,
  type GridField, type GridRow, type GridSchema, type JsonObject,
} from "./sizeGridsDomain";
import { SIZE_GRIDS_ROUTES } from "./sizeGridsRoutes";
import "./sizeGrids.css";

type Mode = "manage" | "create";
type Account = { channel_account_key: string; display_name?: string; channel?: string };
type Category = { category_id: string; name?: string };
type Operation = JsonObject & { id: string; kind: string; status: string; version?: number };
type Draft = JsonObject & { id: string; version: number; name: string; rows: GridRow[]; template_attributes: Record<string, unknown>; measure_type?: string | null };
type PendingPublish = { version: 1; actor: string; draftId: string; key: string; expectedVersion: number; previewId: string };
type PendingRename = { version: 1; actor: string; gridId: string; account: string; category: string; key: string; body: JsonObject };

const API = "/api/v1/channel/size-grids";
const actorNow = () => document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? "";
const roleNow = () => document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase() ?? "";
const canDraftNow = () => Boolean(actorNow()) && ["editor", "publisher", "admin"].includes(roleNow());
const canPublishNow = () => Boolean(actorNow()) && ["publisher", "admin"].includes(roleNow());
const requestKey = () => globalThis.crypto?.randomUUID?.() ?? `size-grid-${Date.now()}-${Math.random().toString(36).slice(2)}`;
const publishKey = (actor: string, draftId: string) => `commerce-size-grid-operation:${encodeURIComponent(actor)}:${encodeURIComponent(draftId)}`;
const renameKey = (actor: string, grid: string) => `commerce-size-grid-operation:rename:${encodeURIComponent(actor)}:${encodeURIComponent(grid)}`;
const pendingRenameKey = (actor: string, grid: string) => `commerce-size-grid-rename-intent:${encodeURIComponent(actor)}:${encodeURIComponent(grid)}`;
const tokenFrom = (params: URLSearchParams, name: string) => { const value = params.get(name); return isSafeToken(value) ? value : ""; };
const objectParam = (params: URLSearchParams, name: string): JsonObject => {
  const raw = params.get(name);
  if (!raw || raw.length > 16_384) return {};
  try { const parsed: unknown = JSON.parse(raw); return isObject(parsed) ? parsed : {}; } catch { return {}; }
};
const unwrap = (payload: unknown): JsonObject => { const data = dataOf(payload); return isObject(data) ? data : {}; };
const shortError = (error: unknown) => {
  if (error instanceof ApiError) {
    if (error.code === "version_conflict" || error.reason === "version_conflict") return "草稿或本地状态已被其他操作更新。当前输入已保留，请重新读取并核对后再编辑。";
    if (error.code === "forbidden") return "当前角色没有执行此操作的权限。";
    if (error.code === "unauthorized") return "登录状态无法验证，请刷新页面后重试。";
    if (error.code === "invalid_argument" || error.code === "validation_failed") return "提交内容未通过校验，请按字段提示修正。";
    return error.message;
  }
  return error instanceof Error ? error.message : "操作未完成，请检查当前状态后再继续。";
};
const isCertainRejection = (error: unknown) => error instanceof ApiError && error.status !== undefined && error.status >= 400 && error.status < 500;
const readJson = (key: string): unknown => { try { const raw = sessionStorage.getItem(key); return raw ? JSON.parse(raw) as unknown : null; } catch { return null; } };
const removeStored = (key: string) => { try { sessionStorage.removeItem(key); } catch { /* A retained record is safer than silently losing an unresolved write. */ } };
const saveStored = (key: string, value: unknown) => { try { sessionStorage.setItem(key, JSON.stringify(value)); return true; } catch { return false; } };
const accountRows = (payload: unknown): Account[] => {
  const data = unwrap(payload); const rows = Array.isArray(data.accounts) ? data.accounts : [];
  return rows.flatMap((raw) => isObject(raw) && isSafeToken(raw.channel_account_key) && (raw.channel === "mercado_libre" || raw.channel === "mercadolibre")
    ? [{ channel_account_key: raw.channel_account_key, display_name: typeof raw.display_name === "string" ? raw.display_name : "", channel: raw.channel }] : []);
};
const productRows = (payload: unknown): Array<{ product_key: string; label: string }> => {
  const data = unwrap(payload); const rows = Array.isArray(data.items) ? data.items : [];
  return rows.flatMap((raw) => isObject(raw) && isSafeToken(raw.product_key)
    ? [{ product_key: raw.product_key, label: `${typeof raw.name === "string" && raw.name ? raw.name : raw.product_key} · ${raw.product_key}` }] : []);
};
const safeOperation = (raw: unknown): Operation | null => {
  const value = isObject(raw) ? raw : null;
  if (!value) return null;
  const id = typeof value.id === "string" ? value.id : typeof value.operation_id === "string" ? value.operation_id : "";
  if (!isSafeToken(id) || typeof value.kind !== "string" || !["pending", "unknown", "succeeded", "failed"].includes(String(value.status))) return null;
  return { ...value, id, kind: value.kind, status: String(value.status) };
};
const rowsOf = (raw: unknown): GridRow[] => Array.isArray(raw) ? raw.filter(isObject) : [];
const templateFromGrid = (grid: JsonObject): Record<string, unknown> => {
  const result: Record<string, unknown> = {};
  const attributes = isObject(grid.template_attributes) ? grid.template_attributes : grid.filters;
  if (!isObject(attributes)) return result;
  Object.entries(attributes).forEach(([key, raw]) => {
    const values = (Array.isArray(raw) ? raw : [raw]).flatMap((item) => isObject(item) ? [item.id ?? item.name].filter(Boolean) : [item])
      .filter((item) => typeof item === "string" && item.length > 0);
    if (values.length) result[key] = values.length === 1 ? values[0] : values;
  });
  return result;
};
const withQuery = (account: string, category: string, product: string, extras: Record<string, string> = {}) => {
  const query = new URLSearchParams();
  if (account) query.set("channel_account_key", account);
  if (category) query.set("category_id", category);
  if (product) query.set("product_key", product);
  Object.entries(extras).forEach(([key, value]) => { if (value) query.set(key, value); });
  return query.toString();
};

export function SizeGridsPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const mode: Mode = location.pathname.endsWith("/new") ? "create" : "manage";
  const actor = actorNow();
  const contextKey = actor;
  const initialParams = useMemo(() => new URLSearchParams(location.search), [location.search]);
  const initialDetailId = initialParams.get("view") === "detail" ? tokenFrom(initialParams, "grid_id") : "";
  const requestedDetailId = searchParams.get("view") === "detail" ? tokenFrom(searchParams, "grid_id") : "";
  const requestedDetailTemplate = useMemo(() => objectParam(new URLSearchParams(location.search), "template_attributes"), [location.search]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [products, setProducts] = useState<Array<{ product_key: string; label: string }>>([]);
  const [lookupsBusy, setLookupsBusy] = useState(true);
  const [lookupError, setLookupError] = useState("");
  const [account, setAccount] = useState(() => tokenFrom(initialParams, "channel_account_key"));
  const [product, setProduct] = useState(() => tokenFrom(initialParams, "product_key"));
  const [category, setCategory] = useState(() => tokenFrom(initialParams, "category_id"));
  const [categoryQuery, setCategoryQuery] = useState("");
  const [categories, setCategories] = useState<Category[]>([]);
  const [gridFilter, setGridFilter] = useState("");
  const [grids, setGrids] = useState<JsonObject[]>([]);
  const [managed, setManaged] = useState<JsonObject[]>([]);
  const [selectedGrid, setSelectedGrid] = useState<JsonObject | null>(null);
  const [detail, setDetail] = useState<JsonObject | null>(null);
  const [createdGrid, setCreatedGrid] = useState<JsonObject | null>(null);
  const [step, setStep] = useState(1);
  const [schema, setSchema] = useState<GridSchema | null>(null);
  const [template, setTemplate] = useState<Record<string, unknown>>({});
  const [measureType, setMeasureType] = useState("");
  const [draftName, setDraftName] = useState("");
  const [rows, setRows] = useState<GridRow[]>([]);
  const [tsv, setTsv] = useState("");
  const [draft, setDraft] = useState<Draft | null>(null);
  const [preview, setPreview] = useState<JsonObject | null>(null);
  const [operation, setOperation] = useState<Operation | null>(null);
  const [pendingPublish, setPendingPublish] = useState<PendingPublish | null>(null);
  const [pendingRename, setPendingRename] = useState<PendingRename | null>(null);
  const [view, setView] = useState<"list" | "detail" | "wizard" | "created">(initialDetailId ? "detail" : mode === "create" ? "wizard" : "list");
  const renderedView = requestedDetailId ? "detail" : view === "detail" ? (mode === "create" ? "wizard" : "list") : view;
  const [copiedDraftUnsaved, setCopiedDraftUnsaved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [queryStatus, setQueryStatus] = useState("");
  const [renameName, setRenameName] = useState("");
  const [hasInitialized, setHasInitialized] = useState(() => !tokenFrom(initialParams, "draft_id") && !tokenFrom(initialParams, "operation_id") && !initialDetailId);
  const generation = useRef(0);
  const schemaGeneration = useRef(0);
  const previousContext = useRef(contextKey);

  const canDraft = canDraftNow();
  const canPublish = canPublishNow();
  const returnTo = safeReturnPath(searchParams.get("return_to"));
  const filteredGrids = useMemo(() => grids.filter((grid) => !gridFilter || gridId(grid).toLowerCase().includes(gridFilter.toLowerCase())), [gridFilter, grids]);
  const selectedMeta = useMemo(() => managed.find((item) => gridId(item) === gridId(detail ?? {})) ?? null, [detail, managed]);

  const updateUrl = useCallback((updates: Record<string, string | null>, replace = true) => {
    const next = new URLSearchParams(searchParams);
    Object.entries(updates).forEach(([key, value]) => value ? next.set(key, value) : next.delete(key));
    setSearchParams(next, { replace });
  }, [searchParams, setSearchParams]);

  const loadLookups = useCallback(async (signal?: AbortSignal) => {
    setLookupsBusy(true); setLookupError("");
    const [accountResult, productResult] = await Promise.allSettled([
      apiRequest("/api/v1/channel/overview", { signal }),
      apiRequest("/api/v1/products/catalog", { signal }),
    ]);
    if (signal?.aborted) return;
    if (accountResult.status === "fulfilled") {
      const nextAccounts = accountRows(accountResult.value); setAccounts(nextAccounts);
      if (!account && nextAccounts.length === 1) setAccount(nextAccounts[0]!.channel_account_key);
    } else { setAccounts([]); setLookupError(shortError(accountResult.reason)); }
    if (productResult.status === "fulfilled") setProducts(productRows(productResult.value));
    else setProducts([]);
    setLookupsBusy(false);
  }, [account]);

  useEffect(() => {
    const controller = new AbortController();
    void Promise.resolve().then(() => loadLookups(controller.signal));
    return () => controller.abort();
  }, [loadLookups]);

  useEffect(() => {
    if (previousContext.current === contextKey) return;
    previousContext.current = contextKey;
    generation.current += 1;
    schemaGeneration.current += 1;
    setSchema(null); setTemplate({}); setRows([]); setDraft(null); setPreview(null); setOperation(null);
    setPendingPublish(null); setPendingRename(null); setSelectedGrid(null); setDetail(null); setCreatedGrid(null);
    setCopiedDraftUnsaved(false);
    setGrids([]); setManaged([]); setError(""); setStatus(""); setStep(1);
    // A route or actor change cannot reuse an unresolved intent from the prior context.
  }, [contextKey]);

  const changeTarget = (nextAccount: string, nextCategory: string) => {
    if (nextAccount !== account || nextCategory !== category) {
      generation.current += 1;
      schemaGeneration.current += 1;
      setAccount(nextAccount); setCategory(nextCategory); setSchema(null); setTemplate({}); setRows([]);
      setDraft(null); setPreview(null); setOperation(null); setPendingPublish(null); setPendingRename(null);
      setCopiedDraftUnsaved(false);
      setGrids([]); setManaged([]); setSelectedGrid(null); setDetail(null); setCreatedGrid(null); setView(mode === "create" ? "wizard" : "list");
      setStep(mode === "create" ? 1 : 1); setError(""); setStatus("");
      updateUrl({ channel_account_key: nextAccount || null, category_id: nextCategory || null, draft_id: null, operation_id: null,
        view: null, grid_id: null, template_attributes: null });
    }
  };

  const searchCategories = async (searchText = categoryQuery) => {
    if (!account || !searchText.trim()) { setError("请选择 Mercado Libre 账号并输入官方类目搜索词。"); return; }
    const accountKey = account;
    setBusy(true); setError(""); setStatus("正在查询官方类目…");
    try {
      const payload = await apiRequest(`/api/v1/channel/categories/search?${new URLSearchParams({ channel_account_key: accountKey, q: searchText.trim() })}`);
      if (account !== accountKey || actorNow() !== actor) return;
      const data = unwrap(payload);
      const items = Array.isArray(data.candidates) ? data.candidates : [];
      setCategories(items.flatMap((item) => isObject(item) && isSafeToken(item.category_id)
        ? [{ category_id: item.category_id, name: typeof item.name === "string" ? item.name : item.category_id }] : []));
      setStatus(items.length ? "官方类目候选已载入。" : "查询完成：没有找到匹配类目。");
    } catch (cause) { setError(shortError(cause)); setStatus(""); }
    finally { setBusy(false); }
  };

  const loadManaged = useCallback(async (accountKey = account, categoryId = category) => {
    if (!accountKey || !categoryId) return [] as JsonObject[];
    const result = unwrap(await apiRequest(gridQueryPath("managed", { channel_account_key: accountKey, category_id: categoryId })));
    return Array.isArray(result.items) ? result.items.filter(isObject) : [];
  }, [account, category]);

  const discover = useCallback(async (accountKey = account, categoryId = category, gridIdFilter = gridFilter, templateValues = template) => {
    if (!accountKey || !categoryId) { setError("请选择 Mercado Libre 账号和官方类目后查询。"); return false; }
    const generationId = ++generation.current;
    setBusy(true); setError(""); setStatus(""); setQueryStatus("正在查询当前账号和类目的尺码表…");
    try {
      const payload = await apiRequest(gridQueryPath("search", { channel_account_key: accountKey, category_id: categoryId,
        grid_id: gridIdFilter || undefined, template_attributes: JSON.stringify(templateValues) }));
      const data = unwrap(payload);
      const nextGrids = Array.isArray(data.grids) ? data.grids.filter(isObject) : [];
      const nextManaged = await loadManaged(accountKey, categoryId);
      if (generation.current !== generationId) return false;
      setGrids(nextGrids); setManaged(nextManaged); setQueryStatus(nextGrids.length ? `查询完成：${nextGrids.length} 张表。` : "查询完成：当前条件没有匹配表。");
      return true;
    } catch (cause) {
      if (generation.current === generationId) { setGrids([]); setManaged([]); setQueryStatus(""); setError(shortError(cause)); }
      return false;
    } finally { if (generation.current === generationId) setBusy(false); }
  }, [account, category, gridFilter, loadManaged, template]);

  const getSchema = async (templateValues = template, accountKey = account, categoryId = category) => {
    if (!accountKey || !categoryId) { setError("请先选择账号和官方类目。"); return null; }
    const schemaRequest = ++schemaGeneration.current;
    setBusy(true); setError(""); setStatus("正在读取官方模板字段…");
    try {
      const payload = await apiRequest(gridQueryPath("schema", { channel_account_key: accountKey, category_id: categoryId,
        template_attributes: JSON.stringify(templateValues) }));
      const parsed = parseGridSchema(payload);
      if (!parsed) throw new Error("官方字段定义返回格式无法识别，请重新读取。");
      if (schemaRequest !== schemaGeneration.current) return null;
      setSchema(parsed); setStatus(parsed.enabled === false || parsed.supported === false ? "此官方类目当前不支持创建尺码表。" : "官方字段定义已载入。");
      return parsed;
    } catch (cause) { if (schemaRequest === schemaGeneration.current) { setSchema(null); setError(shortError(cause)); setStatus(""); } return null; }
    finally { if (schemaRequest === schemaGeneration.current) setBusy(false); }
  };

  const fetchGrid = useCallback(async (grid: string, accountKey = account, categoryId = category, templateValues = template) => {
    if (!isSafeToken(grid) || !accountKey || !categoryId) throw new Error("请先选择有效账号和官方类目。");
    const payload = await apiRequest(gridQueryPath(`grids/${encodeURIComponent(grid)}`, { channel_account_key: accountKey,
      category_id: categoryId, template_attributes: JSON.stringify(templateValues) }));
    const data = unwrap(payload);
    return isObject(data.grid) ? data.grid : data;
  }, [account, category, template]);

  const openDetail = (grid: JsonObject) => {
    const id = gridId(grid);
    if (!isSafeToken(id) || !account || !category) { setError("请先选择有效账号和官方类目，再查看尺码表详情。"); return; }
    const next = new URLSearchParams(location.search);
    next.set("view", "detail"); next.set("grid_id", id);
    const templateValues = templateFromGrid(grid);
    if (Object.keys(templateValues).length) next.set("template_attributes", JSON.stringify(templateValues));
    else next.delete("template_attributes");
    navigate({ pathname: location.pathname, search: `?${next.toString()}` });
  };

  const returnFromDetail = () => {
    setDetail(null); setSelectedGrid(null); setPendingRename(null); setOperation(null);
    setView(mode === "create" ? "wizard" : "list");
    updateUrl({ view: null, grid_id: null, template_attributes: null });
  };

  useEffect(() => {
    if (!requestedDetailId) return;
    if (!account || !category) return;
    let active = true;
    const accountKey = account; const categoryId = category; const actorKey = actor; const id = requestedDetailId;
    void Promise.resolve().then(() => {
      if (!active) return null;
      setBusy(true); setError(""); setOperation(null);
      return fetchGrid(id, accountKey, categoryId, requestedDetailTemplate);
    }).then(async (result) => {
      if (!result) return;
      const gridTemplate = templateFromGrid(result);
      await getSchema(Object.keys(gridTemplate).length ? gridTemplate : requestedDetailTemplate, accountKey, categoryId);
      if (!active || account !== accountKey || category !== categoryId || actorNow() !== actorKey) return;
      setDetail(result); setSelectedGrid(result); setRenameName(textValue(result.name));
      const intent = readJson(pendingRenameKey(actor, id));
      if (isObject(intent) && intent.version === 1 && intent.actor === actor && intent.gridId === id
        && intent.account === accountKey && intent.category === categoryId && isSafeToken(intent.key) && isObject(intent.body)) {
        setPendingRename(intent as PendingRename);
        setStatus("检测到尚未核对的改名请求。原请求已冻结；请刷新详情核对远端名称，不要再次提交。");
      } else setPendingRename(null);
      const storedRename = safeOperation(readJson(renameKey(actor, id)));
      if (storedRename?.kind === "rename") setOperation(storedRename);
    }).catch((cause) => { if (active) setError(shortError(cause)); })
      .finally(() => { if (active) { setBusy(false); setHasInitialized(true); } });
    return () => { active = false; };
  }, [requestedDetailId, requestedDetailTemplate, account, category, actor, mode, fetchGrid]);

  useEffect(() => {
    if (!createdGrid || schema || !account || !category) return;
    const restoredTemplate = templateFromGrid(createdGrid);
    const values = Object.keys(restoredTemplate).length ? restoredTemplate : template;
    void getSchema(values, account, category);
  // A restored operation result may not carry schema metadata; reuse the existing read-only schema endpoint.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [createdGrid, schema, account, category]);

  const createDraft = async (initialRows: GridRow[] = rows) => {
    if (!canDraft || !schema) throw new Error("请先载入官方字段定义并具备尺码表草稿权限。");
    const payload = await apiRequest(`${API}/drafts`, { method: "POST", idempotencyKey: requestKey(), body: {
      channel_account_key: account, category_id: category, name: draftName.trim() || "新尺码表",
      template_attributes: template, rows: initialRows.length ? initialRows : [{ SIZE: "" }], measure_type: measureType || null,
    } });
    const data = unwrap(payload); const next = isObject(data.draft) ? data.draft : data;
    if (!isSafeToken(next.id) || !Number.isInteger(next.version)) throw new Error("草稿已提交，但响应缺少草稿编号或版本；请刷新草稿状态核对。");
    const normalized = next as Draft;
    setDraft(normalized); setDraftName(normalized.name); setRows(rowsOf(normalized.rows)); setPreview(null);
    setCopiedDraftUnsaved(false);
    updateUrl({ draft_id: normalized.id });
    return normalized;
  };

  const patchDraft = async (snapshot?: { name?: string; template?: Record<string, unknown>; rows?: GridRow[]; measureType?: string }) => {
    const current = draft;
    if (!current) return createDraft(snapshot?.rows ?? rows);
    if (!canDraft) throw new Error("当前角色不能修改尺码表草稿。");
    const changes = {
      expected_version: current.version,
      name: snapshot?.name ?? draftName.trim() ?? current.name,
      template_attributes: snapshot?.template ?? template,
      rows: snapshot?.rows ?? rows,
      measure_type: snapshot?.measureType === undefined ? (measureType || null) : (snapshot.measureType || null),
    };
    const payload = await apiRequest(`${API}/drafts/${encodeURIComponent(current.id)}`, { method: "PATCH", idempotencyKey: requestKey(), body: changes });
    const data = unwrap(payload); const next = isObject(data.draft) ? data.draft : data;
    if (!isSafeToken(next.id) || next.id !== current.id || !Number.isInteger(next.version)) throw new Error("草稿已保存，但返回版本无法识别；请重新读取核对。");
    setDraft(next as Draft); setDraftName(textValue(next.name)); setRows(rowsOf(next.rows)); setPreview(null);
    setCopiedDraftUnsaved(false);
    return next as Draft;
  };

  const loadDraft = async (draftId: string) => {
    const payload = await apiRequest(`${API}/drafts/${encodeURIComponent(draftId)}`);
    const data = unwrap(payload); const next = isObject(data.draft) ? data.draft : data;
    if (!isSafeToken(next.id) || next.id !== draftId || !Number.isInteger(next.version) || !isSafeToken(next.channel_account_key) || !isSafeToken(next.category_id)) {
      throw new Error("草稿返回的商品或版本身份无法验证。");
    }
    setDraft(next as Draft); setDraftName(textValue(next.name)); setRows(rowsOf(next.rows));
    setAccount(textValue(next.channel_account_key)); setCategory(textValue(next.category_id));
    setTemplate(isObject(next.template_attributes) ? next.template_attributes : {}); setMeasureType(textValue(next.measure_type));
    setPreview(isObject(next.preview) ? next.preview : null); setStep(5); setView("wizard");
    setSearchParams((current) => { const copy = new URLSearchParams(current); copy.set("channel_account_key", textValue(next.channel_account_key)); copy.set("category_id", textValue(next.category_id)); copy.set("draft_id", draftId); return copy; }, { replace: true });
    const pending = readJson(publishKey(actor, draftId));
    if (isObject(pending) && pending.version === 1 && pending.actor === actor && pending.draftId === draftId && typeof pending.key === "string") {
      setPendingPublish(pending as PendingPublish);
    }
    const latest = safeOperation(next.latest_creation_operation);
    const stored = safeOperation(readJson(publishKey(actor, draftId)));
    if (latest) setOperation(latest); else if (stored) setOperation(stored);
    const latestSchema = await getSchema(isObject(next.template_attributes) ? next.template_attributes : {}, textValue(next.channel_account_key), textValue(next.category_id));
    if (!latestSchema) setStatus("草稿已恢复，但当前官方 schema 读取失败；请重新读取后再编辑或确认。");
  };

  const runPreview = async () => {
    if (!canDraft || !schema) { setError("需要编辑权限并成功读取当前官方 schema。"); return; }
    setBusy(true); setError(""); setStatus("正在保存并校验当前尺码行…");
    try {
      const updated = draft ? await patchDraft() : await createDraft();
      const payload = await apiRequest(`${API}/drafts/${encodeURIComponent(updated.id)}/preview`, {
        method: "POST", idempotencyKey: requestKey(), body: { expected_version: updated.version },
      });
      const data = unwrap(payload);
      const nextDraft = isObject(data.draft) ? data.draft : updated;
      const nextPreview = isObject(data.preview) ? data.preview : data;
      setDraft(nextDraft as Draft); setPreview(nextPreview); setStep(5); setView("wizard");
      setStatus(nextPreview.valid === true ? "官方字段预览通过。" : "预览未通过，请按行列提示修正。");
    } catch (cause) { setError(shortError(cause)); }
    finally { setBusy(false); }
  };

  const rememberOperation = (raw: unknown) => {
    const next = safeOperation(raw);
    if (!next) throw new Error("操作返回无法识别的状态；请只读刷新核对，不要重新提交。");
    setOperation(next);
    if (next.kind === "create" && draft?.id) saveStored(publishKey(actor, draft.id), next);
    if (next.kind === "rename" && (next.grid_id || detail && gridId(detail))) saveStored(renameKey(actor, textValue(next.grid_id) || gridId(detail ?? {})), next);
    if (next.id) updateUrl({ operation_id: next.id });
    return next;
  };

  const publishDraft = async () => {
    if (!canPublish || !draft || preview?.valid !== true || !isSafeToken(preview.preview_id) || busy || operation && ["pending", "unknown", "succeeded"].includes(operation.status)) return;
    const intent: PendingPublish = { version: 1, actor, draftId: draft.id, key: requestKey(), expectedVersion: draft.version, previewId: preview.preview_id };
    if (!saveStored(publishKey(actor, draft.id), { ...intent, kind: "create", status: "unknown", id: "" })) {
      setError("无法安全保存原创建请求，未发送。请检查本页签存储后重试。"); return;
    }
    setPendingPublish(intent); setBusy(true); setError(""); setStatus("正在创建尺码表并读取官方结果…");
    try {
      const payload = await apiRequest(`${API}/drafts/${encodeURIComponent(draft.id)}/publish`, { method: "POST", idempotencyKey: intent.key,
        body: { expected_version: intent.expectedVersion, preview_id: intent.previewId } });
      const next = rememberOperation(unwrap(payload).operation ?? unwrap(payload));
      setPendingPublish(null);
      if (next.status === "succeeded" && isObject(next.grid)) { setCreatedGrid(next.grid); setView("created"); setStatus("尺码表已创建并回读。"); }
      else setStatus(next.status === "unknown" || next.status === "pending" ? "结果待核对；不会自动再次创建。" : "创建未完成，请检查操作状态。");
    } catch (cause) {
      if (isCertainRejection(cause)) { removeStored(publishKey(actor, draft.id)); setPendingPublish(null); setError(shortError(cause)); }
      else { setOperation({ id: "", kind: "create", status: "unknown", version: intent.expectedVersion }); setStatus("创建结果未知。原草稿与幂等请求已冻结；请先刷新草稿或搜索尺码表核对，不要再次创建。"); }
    } finally { setBusy(false); }
  };

  const refreshOperation = async () => {
    if (!operation) return;
    setBusy(true); setError("");
    try {
      if (!operation.id && draft?.id) {
        const payload = unwrap(await apiRequest(`${API}/drafts/${encodeURIComponent(draft.id)}`));
        const nextDraft = isObject(payload.draft) ? payload.draft : payload;
        const latest = safeOperation(nextDraft.latest_creation_operation);
        if (!latest) { setStatus("尚无可验证的操作编号；请搜索账号和类目确认远端状态。原提交保护保持启用。"); return; }
        rememberOperation(latest); setDraft(nextDraft as Draft); return;
      }
      const payload = unwrap(await apiRequest(`${API}/operations/${encodeURIComponent(operation.id)}`));
      const next = rememberOperation(payload.operation ?? payload);
      if (next.status === "succeeded" && isObject(next.grid)) { setCreatedGrid(next.grid); setView("created"); }
      setStatus(next.status === "unknown" ? "操作仍未知；仅可执行核对，不会自动重发。" : `操作状态：${next.status}`);
    } catch (cause) { setError(shortError(cause)); }
    finally { setBusy(false); }
  };

  const reconcileOperation = async () => {
    if (!canPublish || !operation?.id || !Number.isInteger(operation.version)) return;
    setBusy(true); setError("");
    try {
      const payload = unwrap(await apiRequest(`${API}/operations/${encodeURIComponent(operation.id)}/reconcile`, { method: "POST",
        idempotencyKey: requestKey(), body: { expected_version: operation.version } }));
      const next = rememberOperation(payload.operation ?? payload);
      if (next.status === "succeeded" && isObject(next.grid)) { setCreatedGrid(next.grid); setView("created"); }
      setStatus(next.status === "succeeded" ? "核对完成，操作结果已确认。" : "核对后结果仍未确认；不会重发原操作。");
    } catch (cause) { setError(shortError(cause)); }
    finally { setBusy(false); }
  };

  const importManaged = async (grid: JsonObject) => {
    if (!canDraft) return;
    setBusy(true); setError("");
    try {
      await apiRequest(`${API}/managed`, { method: "POST", idempotencyKey: requestKey(), body: { channel_account_key: account, category_id: category, grid_id: gridId(grid) } });
      setStatus("已纳入本地管理；远端表和已有关联保持不变。"); setManaged(await loadManaged());
    } catch (cause) { setError(shortError(cause)); }
    finally { setBusy(false); }
  };

  const toggleManaged = async (grid: JsonObject, item: JsonObject) => {
    if (!canDraft || !Number.isInteger(item.version)) return;
    setBusy(true); setError("");
    const nextEnabled = item.enabled === false;
    try {
      await apiRequest(`${API}/managed/${encodeURIComponent(gridId(grid))}`, { method: "PATCH", idempotencyKey: requestKey(), body: {
        channel_account_key: account, expected_version: item.version, enabled: nextEnabled,
      } });
      setManaged(await loadManaged()); setStatus(nextEnabled ? "本地管理已启用。" : "尺码表已在本地停用；既有商品关联不会改变。");
    } catch (cause) { setError(shortError(cause)); }
    finally { setBusy(false); }
  };

  const renameGrid = async () => {
    if (!canPublish || !detail || !selectedMeta || detail.type !== "SPECIFIC" || !renameName.trim() || pendingRename) return;
    const id = gridId(detail); const body = { channel_account_key: account, expected_remote_fingerprint: detail.remote_fingerprint, new_name: renameName.trim() };
    if (typeof body.expected_remote_fingerprint !== "string" || !/^[0-9a-f]{64}$/.test(body.expected_remote_fingerprint)) {
      setError("缺少可验证的远端版本指纹，已停止改名。请重新读取尺码表详情。"); return;
    }
    const intent: PendingRename = { version: 1, actor, gridId: id, account, category, key: requestKey(), body };
    if (!saveStored(pendingRenameKey(actor, id), intent)) { setError("无法保存原改名请求，未发送。请检查本页签存储后重试。"); return; }
    setPendingRename(intent); setBusy(true); setError("");
    try {
      const payload = unwrap(await apiRequest(`${API}/grids/${encodeURIComponent(id)}/rename`, { method: "POST", idempotencyKey: intent.key, body }));
      const next = rememberOperation(payload.operation ?? payload); removeStored(pendingRenameKey(actor, id)); setPendingRename(null);
      if (next.status === "succeeded") { const updated = await fetchGrid(id); setDetail(updated); setRenameName(textValue(updated.name)); setGrids((current) => current.map((grid) => gridId(grid) === id ? { ...grid, ...updated } : grid)); }
      setStatus(next.status === "succeeded" ? "尺码表改名已回读确认。" : "改名结果待核对；不会自动重复提交。");
    } catch (cause) {
      if (isCertainRejection(cause)) { removeStored(pendingRenameKey(actor, id)); setPendingRename(null); setError(shortError(cause)); }
      else setStatus("改名结果未知。原请求已冻结；请刷新或核对操作状态，不要改用新请求重试。");
    } finally { setBusy(false); }
  };

  const copyGridToDraft = async (grid: JsonObject) => {
    const nextTemplate = templateFromGrid(grid);
    setTemplate(nextTemplate); setMeasureType(typeof grid.measure_type === "string" ? grid.measure_type : "");
    setDraftName(`${textValue(grid.name) || "尺码表"} Copia`); setDraft(null); setPreview(null); setOperation(null);
    const converted: GridRow[] = rowsOf(grid.rows).map((row) => {
      const next: GridRow = { SIZE: row.SIZE ?? row.size ?? "" };
      const filterSize = row.FILTRABLE_SIZE ?? row.filtrable_size;
      if (Array.isArray(filterSize) && filterSize.length) next.FILTRABLE_SIZE = filterSize.map((item) => isObject(item) ? item.id ?? item.name : item).filter(Boolean);
      if (isObject(row.measurements)) Object.entries(row.measurements).forEach(([key, raw]) => {
        const values = Array.isArray(raw) ? raw : [raw]; const first = values[0];
        if (isObject(first) && isObject(first.struct) && first.struct.number !== undefined) next[key] = { value: first.struct.number, unit: first.struct.unit };
        else if (isObject(first) && first.number !== undefined) next[key] = { value: first.number, unit: first.unit };
        else next[key] = first;
      });
      return next;
    });
    setRows(converted.length ? converted : [{ SIZE: "" }]);
    setCopiedDraftUnsaved(true);
    const nextSchema = await getSchema(nextTemplate);
    if (!nextSchema) return;
    const query = withQuery(account, category, product, { return_to: returnTo || "" });
    navigate({ pathname: "/channel/size-grids/new", search: query ? `?${query}` : "" });
    setStep(3); setView("wizard"); setStatus("已生成可编辑副本；原表未更改。");
  };

  const chooseGrid = async (grid: JsonObject) => {
    if (grid.enabled === false) { setError("该表已在本地停用，只能查看，不能作为新的发布目标。"); return; }
    if (!returnTo) { await openDetail(grid); return; }
    try {
      const accountKey = account; const categoryId = category; const actorKey = actor;
      const actual = await fetchGrid(gridId(grid), accountKey, categoryId, templateFromGrid(grid));
      if (account !== accountKey || category !== categoryId || actorNow() !== actorKey) return;
      const rows = rowsOf(actual.rows);
      const actualId = gridId(actual);
      const normalizedRows = rows.map((row) => ({ ...row, row_id: row.row_id ?? row.id, size: row.SIZE ?? row.size ?? "" }));
      if (!actualId || !normalizedRows.length || normalizedRows.some((row) => !/^\d+:\d+$/.test(String(row.row_id ?? "")) || !String(row.row_id).startsWith(`${actualId}:`))) {
        setError("已查询到尺码表，但回读缺少完整真实行 ID；请在发布页重新查询并核对。"); return;
      }
      const handoff = { account, category, product, grid: { ...actual, grid_id: actualId, rows: normalizedRows }, return_to: returnTo };
      if (!saveStored("commerce-size-grid-handoff", handoff)) throw new Error("浏览器无法保存发布页回填状态；尺码表未改变，请在管理页继续核对。");
      navigate(returnTo);
    } catch (cause) { setError(shortError(cause)); }
  };

  useEffect(() => {
    const id = tokenFrom(initialParams, "draft_id");
    const operationId = tokenFrom(initialParams, "operation_id");
    const detailId = initialParams.get("view") === "detail" ? tokenFrom(initialParams, "grid_id") : "";
    if (!id && !operationId && !detailId) return;
    let active = true;
    (async () => {
      setBusy(true); setError("");
      try {
        if (id) await loadDraft(id);
        if (operationId) {
          const payload = unwrap(await apiRequest(`${API}/operations/${encodeURIComponent(operationId)}`));
          const next = safeOperation(payload.operation ?? payload);
          if (!next) throw new Error("操作状态返回无法识别，请重新读取。");
          setOperation(next);
          if (next.status === "succeeded" && isObject(next.grid)) { setCreatedGrid(next.grid); setView("created"); }
        }
      } catch (cause) { if (active) setError(shortError(cause)); }
      finally { if (active) { setBusy(false); setHasInitialized(true); } }
    })();
    return () => { active = false; };
  // Initial deep link is the only trigger; normal query changes do not replace a live draft.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!hasInitialized || mode !== "manage" || !account || !category || renderedView !== "list") return;
    const timer = window.setTimeout(() => void discover(account, category, gridFilter, template), 0);
    return () => window.clearTimeout(timer);
  // Route return from detail should refresh the same account/category. Explicit search owns filter changes.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasInitialized, mode, location.search, requestedDetailId]);

  const openWizard = async () => {
    setView("wizard"); setStep(1); setSchema(null); setDraft(null); setPreview(null); setOperation(null);
    setCopiedDraftUnsaved(false); setTemplate({}); setRows([{ SIZE: "" }]); setDraftName(""); setError(""); setStatus("");
    const query = withQuery(account, category, product, { return_to: returnTo || "" });
    navigate({ pathname: "/channel/size-grids/new", search: query ? `?${query}` : "" });
    if (account && category) { setStep(2); await discover(account, category); }
  };

  const nextTemplate = async () => {
    if (!schema?.supported || schema.enabled === false || schema.missing_template_attribute_ids?.length) {
      setError("请先完成官方模板条件并重新读取 schema；当前类目或字段暂不支持创建。"); return;
    }
    if (!schema.row_fields.some((field) => field.id === "SIZE")) { setError("官方字段定义缺少主尺码 SIZE，不能安全创建。"); return; }
    if (!draftName.trim()) { setError("请填写尺码表名称。"); return; }
    setRows((current) => current.length ? current : [{ SIZE: "" }]);
    try {
      const created = draft ? await patchDraft({ name: draftName.trim(), template, rows: rows.length ? rows : [{ SIZE: "" }], measureType })
        : await createDraft(rows.length ? rows : [{ SIZE: "" }]);
      setDraft(created); setStep(4); setView("wizard");
    } catch (cause) { setError(shortError(cause)); }
  };

  const saveAndGoPreview = () => { void runPreview(); };
  const rowFields = schema?.row_fields.filter((field) => !field.supported_measure_types?.length || !measureType || field.supported_measure_types.includes(measureType)) ?? [];
  const missingTemplate = schema?.missing_template_attribute_ids ?? [];
  const isReadOnly = !actor || !["viewer", "editor", "publisher", "admin"].includes(roleNow());

  return <main id="main" tabIndex={-1} className="size-grids-page">
    <header className="size-grids-header">
      <div><h1>尺码表管理</h1></div>
      <nav aria-label="尺码表页面"><Link aria-current={mode === "manage" ? "page" : undefined} to={{ pathname: SIZE_GRIDS_ROUTES.manage, search: withQuery(account, category, product) }}>表格管理</Link>
        <Link aria-current={mode === "create" ? "page" : undefined} to={{ pathname: SIZE_GRIDS_ROUTES.create, search: withQuery(account, category, product, { return_to: returnTo }) }}>创建向导</Link></nav>
    </header>
    {isReadOnly && <p className="sg-notice" role="status">当前身份只读。可以查询已有表和查看详情；草稿、管理状态和发布操作不可用。</p>}
    {lookupError && <div className="sg-error" role="alert"><span>{lookupError}</span><button type="button" disabled={lookupsBusy} onClick={() => void loadLookups()}>重新读取账号</button></div>}
    {error && <div className="sg-error" role="alert">{error}</div>}
    {requestedDetailId && (!account || !category) && <div className="sg-error" role="alert">详情链接缺少账号或官方类目；请从查询列表重新打开。</div>}
    {copiedDraftUnsaved && <p className="sg-warning" role="status">副本尚未保存；刷新或离开会丢失，请先保存草稿。</p>}
    {status && <p className="sg-status" role="status">{status}</p>}
    {busy && <LoadingState>正在读取或保存尺码表资料…</LoadingState>}
    {mode === "manage" && operation && <OperationPanel operation={operation} pending={null} canPublish={canPublish} busy={busy}
      onRefresh={() => void refreshOperation()} onReconcile={() => void reconcileOperation()} />}
    {mode === "manage" && renderedView !== "detail" && <>
      <section className="sg-card" aria-labelledby="sg-filter-title">
        <h2 id="sg-filter-title">查询范围</h2>
        <div className="sg-filter-grid">
          <label>Mercado Libre 账号<select value={account} onChange={(event) => { setAccount(event.target.value); changeTarget(event.target.value, ""); }} disabled={lookupsBusy}>
            <option value="">请选择账号</option>{accounts.map((item) => <option key={item.channel_account_key} value={item.channel_account_key}>{item.display_name || item.channel_account_key}</option>)}
          </select></label>
          <label>关联商品（可选）<select value={product} onChange={(event) => { setProduct(event.target.value); updateUrl({ product_key: event.target.value || null }); }} disabled={lookupsBusy}>
            <option value="">不限定商品</option>{products.map((item) => <option key={item.product_key} value={item.product_key}>{item.label}</option>)}
          </select></label>
          <label>官方类目<select value={category} onChange={(event) => { changeTarget(account, event.target.value); }}>
            <option value="">请选择官方类目</option>{categories.map((item) => <option key={item.category_id} value={item.category_id}>{item.name || item.category_id}</option>)}
            {category && !categories.some((item) => item.category_id === category) && <option value={category}>{category} · 已选择</option>}
          </select></label>
          <label>按 ID 精确筛选<input value={gridFilter} onChange={(event) => setGridFilter(event.target.value.trim())} placeholder="可选尺码表 ID" /></label>
        </div>
        <div className="sg-actions">
          <label className="sg-search-label">搜索官方类目<input value={categoryQuery} onChange={(event) => setCategoryQuery(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter") void searchCategories(); }} placeholder="输入类目名称" /></label>
          <button type="button" disabled={busy || !account || !categoryQuery.trim()} onClick={() => void searchCategories()}>搜索类目</button>
          <button type="button" className="sg-primary" disabled={busy || !account || !category} onClick={() => void discover()}>查询尺码表</button>
          <button type="button" disabled={busy || !canDraft} onClick={() => void openWizard()}>新建尺码表</button>
        </div>
        {categories.length > 0 && <fieldset className="sg-category-candidates"><legend>官方类目候选</legend>{categories.map((item) => <label key={item.category_id}>
          <input type="radio" name="sg-category-candidate" checked={category === item.category_id} onChange={() => changeTarget(account, item.category_id)} />
          <span>{item.name || item.category_id}</span><code>{item.category_id}</code>
        </label>)}</fieldset>}
        {queryStatus && <p className="sg-muted" role="status">{queryStatus}</p>}
      </section>
      <section className="sg-card" aria-labelledby="sg-result-title"><header className="sg-section-heading"><div><h2 id="sg-result-title">远端查询结果</h2><p>远端查询不会自动纳入本地管理。</p></div><span>{filteredGrids.length} 张表</span></header>
          {!filteredGrids.length ? <p className="sg-empty">请选择账号与官方类目后查询，或调整筛选条件。</p> : <div className="sg-grid-list">{filteredGrids.map((grid) => {
            const id = gridId(grid); const meta = managed.find((item) => gridId(item) === id) ?? null;
            const locallyDisabled = meta?.enabled === false || grid.enabled === false;
            return <article className="sg-grid-row" key={id}><div><h3>{textValue(grid.name) || id}</h3><p><code>{id}</code><span>{rowsOf(grid.rows).length} 行</span>
              <span>{meta ? (locallyDisabled ? "本地停用" : "本地已管理") : "远端未纳入管理"}</span></p></div>
              <div className="sg-row-actions"><button type="button" disabled={busy} onClick={() => void openDetail(grid)}>查看详情</button>
                {returnTo && <button type="button" disabled={busy || locallyDisabled} onClick={() => void chooseGrid(grid)}>选择并返回发布</button>}
                {!meta && canDraft && <button type="button" disabled={busy} onClick={() => void importManaged(grid)}>纳入本地管理</button>}
                {meta && canDraft && <button type="button" disabled={busy || !Number.isInteger(meta.version)} onClick={() => void toggleManaged(grid, meta)}>{locallyDisabled ? "本地启用" : "本地停用"}</button>}
              </div></article>;
          })}</div>}
      </section>
    </>}
    {renderedView === "detail" && detail && <DetailView grid={detail} schemaFields={schema?.row_fields ?? []} managed={selectedMeta} canDraft={canDraft} canPublish={canPublish} busy={busy}
      renameName={renameName} setRenameName={setRenameName} renamePending={pendingRename !== null} onRename={() => void renameGrid()}
      onCopy={() => void copyGridToDraft(detail)} onBack={returnFromDetail} />}
    {mode === "create" && renderedView !== "detail" && renderedView !== "created" && <WizardView step={step} setStep={setStep} busy={busy} canDraft={canDraft} canPublish={canPublish} returnTo={returnTo}
      account={account} category={category} product={product} accounts={accounts} products={products} categories={categories} categoryQuery={categoryQuery}
      setCategoryQuery={setCategoryQuery} onAccount={(value) => changeTarget(value, "")} onProduct={(value) => { setProduct(value); updateUrl({ product_key: value || null }); }}
      onCategory={(value) => changeTarget(account, value)} onSearchCategories={() => void searchCategories()} onSearch={() => { void discover().then((ok) => { if (ok) setStep(2); }); }} grids={grids} managed={managed}
      selectedGrid={selectedGrid} setSelectedGrid={setSelectedGrid} schema={schema} getSchema={(value) => getSchema(value ?? template)} template={template} setTemplate={(value) => { setTemplate(value); setPreview(null); }}
      measureType={measureType} setMeasureType={(value) => { setMeasureType(value); setPreview(null); }} missingTemplate={missingTemplate}
      draftName={draftName} setDraftName={(value) => { setDraftName(value); setPreview(null); }} rows={rows} setRows={(value) => { setRows(value); setPreview(null); }}
      rowFields={rowFields} tsv={tsv} setTsv={setTsv} draft={draft} preview={preview} operation={operation} pendingPublish={pendingPublish}
      onNextTemplate={() => void nextTemplate()} onSave={() => { void (draft ? patchDraft() : createDraft()).then(() => setStatus("草稿已保存；刷新后可从当前地址继续。"), (cause) => setError(shortError(cause))); }}
      onPreview={saveAndGoPreview} onPublish={() => void publishDraft()} onRefreshOperation={() => void refreshOperation()} onReconcile={() => void reconcileOperation()}
      onChooseGrid={(grid) => void chooseGrid(grid)} onOpenDetail={(grid) => void openDetail(grid)} onBack={() => navigate({ pathname: "/channel/size-grids", search: withQuery(account, category, product) })} />}
    {mode === "create" && renderedView === "created" && createdGrid && <CreatedGridView grid={createdGrid} account={account} category={category} schemaFields={schema?.row_fields ?? []} onBack={() => { setView("list"); navigate({ pathname: "/channel/size-grids", search: withQuery(account, category, product) }); }} />}
  </main>;
}
type WizardProps = {
  step: number; setStep: (value: number) => void; busy: boolean; canDraft: boolean; canPublish: boolean; returnTo: string;
  account: string; category: string; product: string; accounts: Account[]; products: Array<{ product_key: string; label: string }>; categories: Category[]; categoryQuery: string; setCategoryQuery: (value: string) => void;
  onAccount: (value: string) => void; onProduct: (value: string) => void; onCategory: (value: string) => void; onSearchCategories: () => void; onSearch: () => void;
  grids: JsonObject[]; managed: JsonObject[]; selectedGrid: JsonObject | null; setSelectedGrid: (grid: JsonObject | null) => void; schema: GridSchema | null; getSchema: (template?: Record<string, unknown>) => Promise<GridSchema | null>;
  template: Record<string, unknown>; setTemplate: (value: Record<string, unknown>) => void; measureType: string; setMeasureType: (value: string) => void; missingTemplate: string[];
  draftName: string; setDraftName: (value: string) => void; rows: GridRow[]; setRows: (value: GridRow[]) => void; rowFields: GridField[]; tsv: string; setTsv: (value: string) => void;
  draft: Draft | null; preview: JsonObject | null; operation: Operation | null; pendingPublish: PendingPublish | null;
  onNextTemplate: () => void; onSave: () => void; onPreview: () => void; onPublish: () => void; onRefreshOperation: () => void; onReconcile: () => void;
  onChooseGrid: (grid: JsonObject) => void; onOpenDetail: (grid: JsonObject) => void; onBack: () => void;
};

function WizardView(props: WizardProps) {
  const titles = ["目标", "已有表", "模板条件", "行数据", "预览确认"];
  const templateFields = [...new Map([...(props.schema?.template_attributes ?? []), ...(props.schema?.filter_fields ?? [])].map((field) => [field.id, field])).values()];
  const [tsvError, setTsvError] = useState("");
  const updateRow = (index: number, key: string, value: unknown) => props.setRows(props.rows.map((row, rowIndex) => rowIndex === index ? { ...row, [key]: value } : row));
  const importTsv = () => {
    try { props.setRows(parseRowsTsv(props.tsv, props.rowFields)); props.setTsv(""); setTsvError(""); }
    catch (cause) { setTsvError(cause instanceof Error ? cause.message : "TSV 格式错误。"); }
  };
  return <section className="sg-card sg-wizard" aria-busy={props.busy}>
    <header className="sg-section-heading"><div><h2>{props.draft?.name ? `尺码表向导 · ${props.draft.name}` : "创建尺码表"}</h2></div>{props.draft && <span>草稿 v{props.draft.version}</span>}</header>
    <ol className="sg-stepper" aria-label="尺码表创建步骤">{titles.map((title, index) => <li key={title} aria-current={props.step === index + 1 ? "step" : undefined} className={props.step === index + 1 ? "is-current" : props.step > index + 1 ? "is-complete" : ""}><span>{index + 1}</span>{title}</li>)}</ol>
    <p className="sg-notice">新建或选择尺码表不会新增 SKU，也不会修改库存。请录入真实测量数据；系统不会代填或换算。</p>
    {!props.canDraft && <p className="sg-notice" role="status">只读查看：当前角色不能保存草稿或修改本地管理状态。</p>}
    {props.step === 1 && <>
      <h3>选择渠道账号、商品和官方类目</h3>
      <div className="sg-filter-grid"><label>Mercado Libre 账号<select value={props.account} onChange={(event) => props.onAccount(event.target.value)}><option value="">请选择账号</option>{props.accounts.map((row) => <option key={row.channel_account_key} value={row.channel_account_key}>{row.display_name || row.channel_account_key}</option>)}</select></label>
        <label>商品（可选）<select value={props.product} onChange={(event) => props.onProduct(event.target.value)}><option value="">不限定商品</option>{props.products.map((row) => <option key={row.product_key} value={row.product_key}>{row.label}</option>)}</select></label>
        <label>已选择类目<select value={props.category} onChange={(event) => props.onCategory(event.target.value)}><option value="">请选择类目</option>{props.categories.map((row) => <option key={row.category_id} value={row.category_id}>{row.name || row.category_id}</option>)}{props.category && !props.categories.some((row) => row.category_id === props.category) && <option value={props.category}>{props.category} · 当前选择</option>}</select></label>
        <label>搜索官方类目<input value={props.categoryQuery} onChange={(event) => props.setCategoryQuery(event.target.value)} placeholder="搜索官方类目名称" /></label></div>
      <div className="sg-actions"><button type="button" disabled={!props.account || !props.categoryQuery.trim() || props.busy} onClick={props.onSearchCategories}>搜索官方类目</button><button type="button" disabled={!props.account || !props.category || props.busy} onClick={props.onSearch}>查询已有表并继续</button></div>
      <p className="sg-muted">搜索词只用于查询；必须从返回的官方候选中选择类目。</p>
    </>}
    {props.step === 2 && <>
      <h3>优先复用已有尺码表</h3><p className="sg-muted">查询限定当前账号与官方类目。查看远端表不会自动将其纳入本地管理。</p>
      {props.grids.length ? <div className="sg-grid-list">{props.grids.map((grid) => { const id = gridId(grid); const meta = props.managed.find((item) => gridId(item) === id); return <article className="sg-grid-row" key={id}>
        <div><h4>{textValue(grid.name) || id}</h4><p><code>{id}</code><span>{rowsOf(grid.rows).length} 行</span>{meta?.enabled === false && <span>本地停用</span>}</p></div>
        <div className="sg-row-actions"><button type="button" disabled={props.busy} onClick={() => props.onOpenDetail(grid)}>查看详情</button><button type="button" disabled={props.busy || meta?.enabled === false} onClick={() => props.setSelectedGrid(grid)}>选择此表</button></div>
      </article>; })}</div> : <p className="sg-empty">当前没有匹配表；可以重试查询或继续创建新表。</p>}
      {props.selectedGrid && <p className="sg-status">已选择：{textValue(props.selectedGrid.name) || gridId(props.selectedGrid)}</p>}
      <div className="sg-actions"><button type="button" disabled={!props.selectedGrid || props.busy} onClick={() => props.selectedGrid && props.onChooseGrid(props.selectedGrid)}>{props.returnTo ? "选择并返回发布" : "查看所选表详情"}</button>
        <button type="button" disabled={!props.canDraft || props.busy} onClick={() => { props.setStep(3); void props.getSchema(); }}>创建新表</button><button type="button" onClick={() => props.setStep(1)}>上一步</button><button type="button" onClick={props.onBack}>返回管理</button></div>
    </>}
    {props.step === 3 && <>
      <h3>模板条件与测量方式</h3>
      {!props.schema ? <div className="sg-empty"><p>尚未读取官方字段定义。</p><button type="button" disabled={props.busy || !props.account || !props.category} onClick={() => void props.getSchema()}>载入官方字段</button></div> : <>
        {(props.schema.enabled === false || props.schema.supported === false) && <p className="sg-error" role="alert">{props.schema.unsupported_reason || "此类目不支持尺码表；SIZE 必填不代表一定需要尺码表。"}</p>}
        {templateFields.filter((field) => !field.read_only).map((field) => <DynamicField key={field.id} field={field} value={props.template[field.id]} disabled={!props.canDraft || props.busy}
          onChange={(value) => { props.setTemplate({ ...props.template, [field.id]: value }); }} />)}
        {templateFields.some((field) => !field.read_only) && <button type="button" disabled={props.busy} onClick={() => void props.getSchema()}>按当前官方条件重新读取字段</button>}
        {props.missingTemplate.length > 0 && <p className="sg-warning" role="alert">仍需选择官方模板条件：{props.missingTemplate.join("、")}。选择后请重新读取 schema。</p>}
        <label className="sg-field">尺码表名称<input maxLength={60} value={props.draftName} disabled={!props.canDraft || props.busy} onChange={(event) => props.setDraftName(event.target.value)} /></label>
        {props.schema.supported_measure_types.length > 0 && <label className="sg-field">测量方式<select value={props.measureType} disabled={!props.canDraft || props.busy} onChange={(event) => props.setMeasureType(event.target.value)}><option value="">请选择测量方式</option>{props.schema.supported_measure_types.map((type) => <option key={type} value={type}>{measureTypeLabel(type)}</option>)}</select></label>}
        {props.schema.unsupported?.length ? <p className="sg-warning">未支持复杂字段：{props.schema.unsupported.map((field) => `${field.name || field.id}（${field.id}）`).join("、")}。如字段必填，官方预览会阻止创建。</p> : null}
        {props.schema.validation_errors?.length ? <ul className="sg-issues">{props.schema.validation_errors.map((issue, index) => <li key={`${issue.field}-${index}`}>{issue.field || "schema"}：{issue.message || issue.reason || "未通过"}</li>)}</ul> : null}
        <p className="sg-muted">人体尺寸和衣服平铺尺寸分别填写；数值与单位按官方定义录入，不自动换算。</p>
      </>}
      <div className="sg-actions"><button type="button" className="sg-primary" disabled={!props.canDraft || props.busy || !props.schema?.supported || props.schema.enabled === false || props.missingTemplate.length > 0} onClick={props.onNextTemplate}>下一步：填写行</button><button type="button" onClick={() => props.setStep(2)}>上一步</button></div>
    </>}
    {props.step === 4 && <>
      <h3>添加尺码行</h3>
      {props.rowFields.some((field) => !["text", "string", "number", "integer", "enum", "array", "list", "number_unit"].includes(field.value_type)) && <p className="sg-warning">未支持字段：{props.rowFields.filter((field) => !["text", "string", "number", "integer", "enum", "array", "list", "number_unit"].includes(field.value_type)).map((field) => `${field.name || field.id}（${field.id}）`).join("、")}。该字段值仍保留于现有草稿。</p>}
      <div className="sg-table-wrap" tabIndex={0} aria-label="尺码行编辑表，可横向滚动"><table className="sg-table"><thead><tr><th>行</th>{props.rowFields.map((field) => <th key={field.id}>{fieldLabel(field)} · <code>{field.id}</code>{field.required ? " *" : ""}</th>)}<th>操作</th></tr></thead><tbody>
        {props.rows.map((row, index) => <tr key={index}><th>{index + 1}</th>{props.rowFields.map((field) => <td key={field.id}><RowField field={field} value={row[field.id]} disabled={!props.canDraft || props.busy} onChange={(value) => updateRow(index, field.id, value)} /></td>)}
          <td><button type="button" disabled={!props.canDraft || props.busy} onClick={() => props.setRows(props.rows.filter((_, rowIndex) => rowIndex !== index))}>删除行</button></td></tr>)}
      </tbody></table></div>
      <label className="sg-field">粘贴 TSV（第一行必须是官方字段 ID）<textarea rows={4} value={props.tsv} disabled={!props.canDraft || props.busy} placeholder={`${props.rowFields.map((field) => field.id).join("\t")}\nS\t…`} onChange={(event) => props.setTsv(event.target.value)} /></label>
      {tsvError && <p className="sg-error" role="alert">{tsvError}</p>}
      <div className="sg-actions"><button type="button" disabled={!props.canDraft || props.busy} onClick={importTsv}>导入 TSV</button>
        <button type="button" disabled={!props.canDraft || props.busy || props.rows.length >= 200} onClick={() => props.setRows([...props.rows, { SIZE: "" }])}>添加一行</button>
        <button type="button" disabled={!props.canDraft || props.busy} onClick={props.onSave}>保存草稿</button>
        <button type="button" className="sg-primary" disabled={!props.canDraft || props.busy || !props.rows.length} onClick={props.onPreview}>预览并确认</button><button type="button" onClick={() => props.setStep(3)}>上一步</button></div>
    </>}
    {props.step === 5 && <>
      <h3>预览并确认</h3>
      {!props.draft ? <p className="sg-warning">草稿尚未保存；先回到行数据并保存。</p> : <dl className="sg-review">
        <dt>账号</dt><dd>{textValue(props.draft.channel_account_key) || props.account}</dd><dt>官方类目</dt><dd>{textValue(props.draft.category_id) || props.category}</dd>
        <dt>表名</dt><dd>{textValue(props.draft.name) || props.draftName}</dd><dt>测量方式</dt><dd>{measureTypeLabel(props.draft.measure_type || props.measureType)}</dd>
        <dt>行数</dt><dd>{props.rows.length}</dd></dl>}
      {props.rows.length > 0 && <GridRowsPreview rows={props.rows} fields={props.rowFields} />}
      {props.preview && <div className={props.preview.valid === true ? "sg-success" : "sg-warning"} role={props.preview.valid === true ? "status" : "alert"}>
        <strong>{props.preview.valid === true ? "预览通过。确认后会创建官方表并读取真实行 ID。" : "预览未通过，请修正以下字段后重新预览。"}</strong>
        {Array.isArray(props.preview.errors) && <ul className="sg-issues">{props.preview.errors.map((issue, index) => isObject(issue) && <li key={index}>{textValue(issue.field) || "预览"}：{textValue(issue.message) || textValue(issue.code) || "未通过"}</li>)}</ul>}
        {Array.isArray(props.preview.warnings) && <ul className="sg-issues">{props.preview.warnings.map((issue, index) => <li key={index}>{typeof issue === "string" ? issue : formatValue(issue)}</li>)}</ul>}
      </div>}
      {props.operation && <OperationPanel operation={props.operation} pending={props.pendingPublish} canPublish={props.canPublish} busy={props.busy} onRefresh={props.onRefreshOperation} onReconcile={props.onReconcile} />}
      <div className="sg-actions"><button type="button" disabled={!props.canDraft || props.busy} onClick={props.onPreview}>重新预览</button>
        <button type="button" className="sg-primary" disabled={!props.canPublish || props.busy || props.preview?.valid !== true || Boolean(props.pendingPublish) || Boolean(props.operation && ["pending", "unknown", "succeeded"].includes(props.operation.status))} onClick={props.onPublish}>确认创建尺码表</button>
        <button type="button" disabled={props.busy || !props.canDraft} onClick={() => props.setStep(4)}>返回尺码行</button></div>
    </>}
  </section>;
}

function DynamicField({ field, value, disabled, onChange }: { field: GridField; value: unknown; disabled: boolean; onChange: (value: unknown) => void }) {
  const selected = Array.isArray(value) ? value.map(String) : value == null ? [] : [String(value)];
  if (["enum", "list"].includes(field.value_type) && !field.values?.length) return <label className="sg-field">{fieldLabel(field)}{field.required ? " · 必填" : ""}<small>{field.id}</small><input value={formatValue(value)} disabled readOnly aria-label={fieldLabel(field)} /><em>官方候选值尚未提供；保留当前值，不能自由填写。</em></label>;
  return <label className="sg-field">{fieldLabel(field)}{field.required ? " · 必填" : ""}<small>{field.id}</small>
    {field.values?.length ? field.multivalued || field.value_type === "array" ? <select multiple value={selected} disabled={disabled} onChange={(event) => onChange([...event.currentTarget.selectedOptions].map((option) => option.value))}>{field.values.map((item) => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}</select>
      : <select value={selected[0] ?? ""} disabled={disabled} onChange={(event) => onChange(event.target.value)}><option value="">请选择官方值</option>{field.values.map((item) => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}</select>
      : <input value={formatValue(value)} disabled={disabled || field.read_only} onChange={(event) => onChange(event.target.value)} />}
  </label>;
}

function RowField({ field, value, disabled, onChange }: { field: GridField; value: unknown; disabled: boolean; onChange: (value: unknown) => void }) {
  if (!["text", "string", "number", "integer", "enum", "array", "list", "number_unit"].includes(field.value_type)) return <span className="sg-unsupported-cell">{formatValue(value) || "未填写"} · 暂不支持编辑</span>;
  if (["enum", "list"].includes(field.value_type) && !field.values?.length) return <span className="sg-unsupported-cell">{formatValue(value) || "未填写"} · 官方候选值尚未提供，不能自由填写</span>;
  if (field.value_type === "number_unit") {
    const raw = isObject(value) ? value : {};
    const units = unitIds(field);
    return <div className="sg-number-unit"><input type="number" step="any" value={typeof raw.value === "number" || typeof raw.value === "string" ? raw.value : ""} disabled={disabled} onChange={(event) => onChange({ ...raw, value: event.target.value === "" ? "" : Number(event.target.value) })} aria-label={`${fieldLabel(field)} 数值`} />
      <select value={textValue(raw.unit)} disabled={disabled} onChange={(event) => onChange({ ...raw, unit: event.target.value })} aria-label={`${fieldLabel(field)} 单位`}><option value="">单位</option>{units.map((unit) => <option key={unit} value={unit}>{unit}</option>)}</select></div>;
  }
  if (field.values?.length) {
    if (field.multivalued || field.value_type === "array") {
      const selected = Array.isArray(value) ? value.map(String) : [];
      return <select multiple value={selected} disabled={disabled} aria-label={fieldLabel(field)} onChange={(event) => onChange([...event.currentTarget.selectedOptions].map((option) => option.value))}>{field.values.map((item) => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}</select>;
    }
    return <select value={typeof value === "string" ? value : ""} disabled={disabled} aria-label={fieldLabel(field)} onChange={(event) => onChange(event.target.value)}><option value="">请选择</option>{field.values.map((item) => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}</select>;
  }
  return <input type={field.value_type === "number" || field.value_type === "integer" ? "number" : "text"} step={field.value_type === "integer" ? "1" : "any"} value={typeof value === "string" || typeof value === "number" ? value : ""} disabled={disabled} aria-label={fieldLabel(field)} onChange={(event) => onChange(event.target.value === "" ? "" : ["number", "integer"].includes(field.value_type) ? Number(event.target.value) : event.target.value)} />;
}

function GridRowsPreview({ rows, fields }: { rows: GridRow[]; fields: GridField[] }) {
  const columns = [...new Set(rows.flatMap((row) => Object.keys(row)))];
  return <div className="sg-table-wrap" tabIndex={0} aria-label="尺码表预览，可横向滚动"><table className="sg-table"><thead><tr>{columns.map((key) => <th key={key}>{fields.find((field) => field.id === key)?.name || key}</th>)}</tr></thead><tbody>{rows.map((row, index) => <tr key={index}>{columns.map((key) => <td key={key}>{formatValue(row[key])}</td>)}</tr>)}</tbody></table></div>;
}

function OperationPanel({ operation, pending, canPublish, busy, onRefresh, onReconcile }: { operation: Operation; pending: PendingPublish | null; canPublish: boolean; busy: boolean; onRefresh: () => void; onReconcile: () => void }) {
  const descriptions: Record<string, string> = { pending: "请求处理中，不会自动再次创建。", unknown: "结果未知；仅允许查询或核对，不会重新发送创建请求。", succeeded: "操作成功并已确认。", failed: "操作失败；请检查服务端原因后再决定后续步骤。" };
  const actionLabel = operation.kind === "rename" ? "改名" : "创建";
  return <section className="sg-operation" aria-label="尺码表操作状态"><strong>{actionLabel}状态：{operation.status}</strong><p>{descriptions[operation.status] || "状态待确认。"}</p>
    {pending && <p>草稿 {pending.draftId} · 请求版本 {pending.expectedVersion} · 原幂等请求已冻结。</p>}
    <div className="sg-actions"><button type="button" disabled={busy} onClick={onRefresh}>只读刷新状态</button>{["pending", "unknown"].includes(operation.status) && <button type="button" disabled={!canPublish || busy || !operation.id} onClick={onReconcile}>核对创建结果</button>}</div>
  </section>;
}

function DetailView({ grid, schemaFields, managed, canDraft, canPublish, busy, renameName, setRenameName, renamePending, onRename, onCopy, onBack }: {
  grid: JsonObject; schemaFields: GridField[]; managed: JsonObject | null; canDraft: boolean; canPublish: boolean; busy: boolean; renameName: string; setRenameName: (value: string) => void; renamePending: boolean; onRename: () => void; onCopy: () => void; onBack: () => void;
}) {
  const rows = rowsOf(grid.rows); const related = isObject(grid.related_products) ? grid.related_products : {};
  const visible = grid.related_products_visible === true; const items = Array.isArray(related.items) ? related.items.filter(isObject) : [];
  const columns = [...new Set(rows.flatMap((row) => ["row_id", "size", "filtrable_size", ...Object.keys(isObject(row.measurements) ? row.measurements : {})]))];
  const columnLabel = (column: string) => {
    if (column === "row_id") return "真实行 ID";
    if (column === "size") return "尺码";
    if (column === "filtrable_size") return "可筛选尺码";
    const field = schemaFields.find((item) => item.id === column);
    return field ? fieldLabel(field as GridField) : column;
  };
  const retrievedAt = textValue(grid.retrieved_at);
  const retrievedDate = retrievedAt ? new Date(retrievedAt) : null;
  const retrievedLabel = retrievedDate && !Number.isNaN(retrievedDate.getTime())
    ? new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(retrievedDate)
    : retrievedAt || "未知";
  return <section className="sg-card"><header className="sg-section-heading"><div><h2>{textValue(grid.name) || gridId(grid)}</h2><p><code>{gridId(grid)}</code> · {textValue(grid.type) || "类型未知"} · {rows.length} 行</p></div><button type="button" onClick={onBack}>返回查询列表</button></header>
    <dl className="sg-review"><dt>测量方式</dt><dd>{measureTypeLabel(grid.measure_type)}</dd><dt>官方域</dt><dd>{textValue(grid.domain_id) || "未知"}</dd><dt>站点</dt><dd>{textValue(grid.site_id) || "未知"}</dd><dt>读取时间</dt><dd>{retrievedLabel}</dd><dt>本地状态</dt><dd>{managed ? managed.enabled === false ? "本地停用" : "本地已管理" : "未纳入本地管理"}</dd></dl>
    {rows.length ? <div className="sg-table-wrap" tabIndex={0} aria-label="尺码表数据，可横向滚动"><table className="sg-table"><thead><tr>{columns.map((column) => <th key={column}><span>{columnLabel(column)}</span><details><summary>字段 ID</summary><code>{column}</code></details></th>)}</tr></thead><tbody>{rows.map((row, index) => <tr key={index}>{columns.map((column) => <td key={column}>{formatValue(column === "row_id" ? row.row_id ?? row.id : column === "size" ? row.SIZE ?? row.size : column === "filtrable_size" ? row.FILTRABLE_SIZE ?? row.filtrable_size : isObject(row.measurements) ? row.measurements[column] : undefined)}</td>)}</tr>)}</tbody></table></div> : <p className="sg-empty">没有可显示的尺码行。</p>}
    <section className="sg-related"><h3>本平台已知关联</h3>{!visible ? <p>当前未提供本平台关联信息；这不代表远端没有其它引用。</p> : <><p>仅显示本平台已知的计划引用（{Number.isInteger(related.count) ? String(related.count) : String(items.length)} 项{related.truncated ? "，列表已截断" : ""}）；不代表远端完整清单。</p>
      {!items.length ? <p>当前没有已知的计划关联。</p> : <ul>{items.map((item, index) => <li key={`${textValue(item.plan_id)}-${index}`}>
        <span>{[item.title, item.product_key, item.status].filter((value) => typeof value === "string" && value).map(String).join(" · ")}</span>
        {isSafeToken(item.plan_id) && <Link to={`/channel/plans/${encodeURIComponent(item.plan_id)}`}>计划 {item.plan_id}</Link>}{isSafeToken(item.product_key) && <Link to={`/products/${encodeURIComponent(item.product_key)}`}>商品 {item.product_key}</Link>}
      </li>)}</ul>}</>}</section>
    {canPublish && managed && grid.type === "SPECIFIC" && <div className="sg-rename"><label>新尺码表名称<input value={renameName} maxLength={60} disabled={busy || renamePending} onChange={(event) => setRenameName(event.target.value)} /></label>{renamePending && <p className="sg-warning" role="status">有未核对的原请求，已冻结改名入口。请重新读取远端名称或查询操作状态。</p>}<button type="button" disabled={busy || renamePending || !renameName.trim()} onClick={onRename}>改名（只更新名称）</button></div>}
    <div className="sg-actions">{canDraft && <button type="button" disabled={busy} onClick={onCopy}>复制为新表</button>}</div>
  </section>;
}

function CreatedGridView({ grid, account, category, schemaFields, onBack }: { grid: JsonObject; account: string; category: string; schemaFields: GridField[]; onBack: () => void }) {
  const rows = rowsOf(grid.rows); const columns = ["row_id", "size", "filtrable_size", ...new Set(rows.flatMap((row) => Object.keys(isObject(row.measurements) ? row.measurements : {})))];
  const columnLabel = (column: string) => {
    if (column === "row_id") return "真实行 ID";
    if (column === "size") return "尺码";
    if (column === "filtrable_size") return "可筛选尺码";
    const field = schemaFields.find((item) => item.id === column);
    return field ? fieldLabel(field) : column;
  };
  return <section className="sg-card"><h2>尺码表创建结果</h2><p>账号 {account} · 类目 {category} · 官方表 ID <code>{gridId(grid) || "未知"}</code></p>
    <p className="sg-notice">行 ID 来自服务端回读，可用于核对 SKU 与官方行的对应关系。</p>
    {rows.length > 0 ? <div className="sg-table-wrap" tabIndex={0} aria-label="已创建尺码行，可横向滚动"><table className="sg-table"><thead><tr>{columns.map((column) => <th key={column}><span>{columnLabel(column)}</span><details><summary>字段 ID</summary><code>{column}</code></details></th>)}</tr></thead><tbody>{rows.map((row, index) => <tr key={index}>{columns.map((column) => <td key={column}>{formatValue(column === "row_id" ? row.row_id ?? row.id : column === "size" ? row.SIZE ?? row.size : column === "filtrable_size" ? row.FILTRABLE_SIZE ?? row.filtrable_size : isObject(row.measurements) ? row.measurements[column] : null) || (column === "row_id" ? "缺少回读行 ID" : "")}</td>)}</tr>)}</tbody></table></div> : <ErrorState>尺码表已创建，但没有回读尺码行；请在管理页核对。</ErrorState>}
    <div className="sg-actions"><button type="button" onClick={onBack}>返回尺码表管理</button></div>
  </section>;
}

