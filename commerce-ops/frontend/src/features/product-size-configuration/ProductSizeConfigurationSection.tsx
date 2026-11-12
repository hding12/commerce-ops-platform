import { useStructureDraft } from "../product-structure-page/structureDraftContext";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link, useInRouterContext } from "react-router-dom";
import { ApiError, apiRequest } from "../../shared/api/client";
import { ErrorState, LoadingState } from "../../shared/components/States";
import {
  canonicalSizeKey, groupSizeSources, normalizeSizeHeroes, normalizeSizeWorkspace, parsePendingSizeConfiguration, parseProductSizes,
  sizeConfigurationPreview, validateSizeConfigurationResult,
  type PendingSizeConfiguration, type SizeConfigurationBody, type SizeHero, type SizeVariantOption, type SizeWorkspace,
} from "./sizeConfigurationDomain";
import "./productSizeConfiguration.css";

export type ProductSizeConfigurationSectionProps = {
  productKey: string;
  sourceSelection?: { variantId: string; version: number };
  disabled?: boolean;
  refreshRevision?: string | null;
  onRevisionChange?: (revision: string) => void;
  onConfigured?: (completion: SizeConfigurationCompletion) => void;
};

export type SizeConfigurationCompletion = {
  result: NonNullable<ReturnType<typeof validateSizeConfigurationResult>>;
  request: PendingSizeConfiguration;
  workspace: SizeWorkspace;
};

const actorKey = () => document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? "";
const writableRoles = new Set(["admin", "publisher", "editor"]);
const roleCanWrite = () => writableRoles.has(document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase() ?? "") && Boolean(actorKey());
const pendingKey = (productKey: string, actor: string) => `commerce-ops:size-configuration:v1:${encodeURIComponent(productKey)}:${encodeURIComponent(actor)}`;
const newRequestKey = () => globalThis.crypto?.randomUUID?.() ?? `size-config-${Date.now()}-${Math.random().toString(36).slice(2)}`;

function readPending(productKey: string, actor: string) {
  try { return parsePendingSizeConfiguration(window.sessionStorage.getItem(pendingKey(productKey, actor)), productKey, actor); }
  catch { return null; }
}

function writePending(value: PendingSizeConfiguration) {
  try {
    window.sessionStorage.setItem(pendingKey(value.productKey, value.actor), JSON.stringify(value));
    return true;
  } catch { return false; }
}

function removePending(value: PendingSizeConfiguration) {
  try { window.sessionStorage.removeItem(pendingKey(value.productKey, value.actor)); } catch { /* Keep unknown intents available for reconciliation. */ }
}

function defaultSizes(options: SizeVariantOption[]) {
  const seen = new Set<string>();
  return options.flatMap((option) => {
    const size = option.dimensions.size;
    if (!size) return [];
    const key = canonicalSizeKey(size);
    if (seen.has(key)) return [];
    seen.add(key);
    return [size];
  });
}

function displaySource(source: SizeVariantOption) {
  const parts = [source.style_name || source.style_key, source.dimensions.color || "未设置颜色"];
  if (source.dimensions.size) parts.push(`来源尺码 ${source.dimensions.size}`);
  if (source.internal_sku) parts.push(source.internal_sku);
  return parts.join(" · ");
}

function safeRejection(error: unknown) {
  if (!(error instanceof ApiError) || !error.status || error.status < 400 || error.status >= 500) return false;
  return new Set(["inventory_not_zero", "channel_allocation_active", "channel_listing_active", "channel_plan_active",
    "channel_submission_active", "archived_identity", "duplicate_identity", "ambiguous_identity", "duplicate_variant_name",
    "hero_coverage_missing", "detail_media_missing", "revision_chain_mismatch", "revision_conflict",
    "variant_missing", "variant_inactive", "maintenance_read_only", "too_many", "invalid_value"])
    .has(error.reason ?? "");
}

function messageFor(error: unknown) {
  if (!(error instanceof ApiError)) return error instanceof Error ? error.message : "尺码配置未完成，请核对当前状态。";
  const known: Record<string, string> = {
    inventory_not_zero: "旧 SKU 仍有库存，请先在库存页面核对和处理，再配置尺码。",
    channel_allocation_active: "旧 SKU 仍有渠道分配或未知占用，请先完成对账再配置尺码。",
    channel_listing_active: "旧 SKU 仍关联在线商品或下架任务，请先处理渠道关联。",
    channel_plan_active: "旧 SKU 仍有关联的已确认发布计划，请先处理该计划。",
    channel_submission_active: "旧 SKU 仍有未完成的渠道提交，请先完成对账。",
    archived_identity: "目标尺码组合已有历史 SKU，请先核对历史记录，不能重复创建。",
    duplicate_identity: "这些款式、颜色和尺码已有 SKU，请重新选择目标尺码。",
    ambiguous_identity: "目标尺码组合已有多个同义 SKU，请先在 SKU 列表核对。",
    hero_coverage_missing: "所选主图版本没有覆盖来源变体，请选择其它 READY 主图或先补齐主图。",
    detail_media_missing: "来源变体缺少详情图，请先补充详情图后再添加尺码。",
    revision_chain_mismatch: "商品已更新，输入已保留。请重新读取并核对后再确认。",
    revision_conflict: "商品已更新，输入已保留。请重新读取并核对后再确认。",
  };
  return known[error.reason ?? ""] ?? error.message;
}

export function ProductSizeConfigurationSection({ productKey, sourceSelection, disabled = false, refreshRevision = null, onRevisionChange, onConfigured }: ProductSizeConfigurationSectionProps) {
  const actor = actorKey();
  const context = `${productKey}\u001f${actor}`;
  const [workspace, setWorkspace] = useState<SizeWorkspace | null>(null);
  const [heroes, setHeroes] = useState<SizeHero[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [sizeText, setSizeText] = useState("");
  const [draftBaseline, setDraftBaseline] = useState(JSON.stringify([[], "", "", []]));
  const [heroId, setHeroId] = useState("");
  const [retireIds, setRetireIds] = useState<string[]>([]);
  const [pending, setPending] = useState<PendingSizeConfiguration | null>(null);
  const [invalidPending, setInvalidPending] = useState(false);
  const [confirmation, setConfirmation] = useState<SizeConfigurationBody | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const contextRef = useRef(context);
  const actorRef = useRef(actor);
  const disabledRef = useRef(disabled);
  const callbackRef = useRef(onRevisionChange);
  const configuredCallbackRef = useRef(onConfigured);
  const pendingRef = useRef(pending);
  useStructureDraft("product-size-configuration", (!loading && JSON.stringify([selectedIds, sizeText, heroId, retireIds]) !== draftBaseline) || busy || Boolean(pending || invalidPending));
  const busyRef = useRef(false);
  const invalidPendingRef = useRef(invalidPending);
  const previousContextRef = useRef<string | null>(null);
  const previousRefreshRevision = useRef(refreshRevision);

  useLayoutEffect(() => {
    contextRef.current = context;
    actorRef.current = actorKey();
    disabledRef.current = disabled;
    callbackRef.current = onRevisionChange;
    configuredCallbackRef.current = onConfigured;
    pendingRef.current = pending;
    busyRef.current = busy;
    invalidPendingRef.current = invalidPending;
  }, [actor, busy, context, disabled, invalidPending, onConfigured, onRevisionChange, pending]);

  useEffect(() => {
    const controller = new AbortController();
    const key = context;
    const contextChanged = previousContextRef.current !== context;
    previousContextRef.current = context;
    contextRef.current = context;
    actorRef.current = actorKey();
    let stored: PendingSizeConfiguration | null = pendingRef.current;
    let malformed = invalidPendingRef.current;
    if (contextChanged) {
      setWorkspace(null); setHeroes([]); setSelectedIds([]); setSizeText(""); setHeroId(""); setRetireIds([]);
      stored = readPending(productKey, actor);
      const storedText = (() => { try { return window.sessionStorage.getItem(pendingKey(productKey, actor)); } catch { return null; } })();
      malformed = Boolean(storedText) && !stored;
      setPending(stored); pendingRef.current = stored; setInvalidPending(malformed); setConfirmation(null); setNeedsRefresh(false);
      setError(""); setStatus("");
    }
    setLoading(true); setLoadError("");
    const timer = window.setTimeout(() => {
      void Promise.all([
        apiRequest(`/api/v1/products/${encodeURIComponent(productKey)}/media-workspace`, { signal: controller.signal }),
        apiRequest(`/api/v1/products/${encodeURIComponent(productKey)}/hero-versions`, { signal: controller.signal }),
      ]).then(([rawWorkspace, rawHeroes]) => {
        if (controller.signal.aborted || contextRef.current !== key || actorRef.current !== actorKey()) return;
        const nextWorkspace = normalizeSizeWorkspace(rawWorkspace, productKey);
        const nextHeroes = normalizeSizeHeroes(rawHeroes, productKey);
        if (!nextWorkspace || !nextHeroes) throw new Error("商品工作区或主图版本返回格式无法识别，请重新读取。");
        setWorkspace(nextWorkspace); setHeroes(nextHeroes);
        if (stored) {
          setDraftBaseline(JSON.stringify([stored.body.source_variant_ids, stored.body.sizes.join(", "), stored.body.hero_version_id, stored.body.retire_variant_ids]));
          setSelectedIds(stored.body.source_variant_ids);
          setSizeText(stored.body.sizes.join(", "));
          setHeroId(stored.body.hero_version_id);
          setRetireIds(stored.body.retire_variant_ids);
          setStatus("原请求已恢复。输入已冻结，请确认后重试同一请求。");
        } else if (!malformed && contextChanged) {
          const covered = new Set(nextHeroes.flatMap((hero) => hero.bindings.map((binding) => binding.variant_id)));
          const sources = [...nextWorkspace.options].sort((a, b) =>
            Number(Boolean(b.detail_media.length && covered.has(b.variant_id)))
            - Number(Boolean(a.detail_media.length && covered.has(a.variant_id))));
          setDraftBaseline(JSON.stringify([groupSizeSources(sources).map((source) => source.variant_id), defaultSizes(nextWorkspace.options).join(", "), nextHeroes.length === 1 ? nextHeroes[0]!.hero_version_id : "", []]));
          setSelectedIds(groupSizeSources(sources).map((source) => source.variant_id));
          setSizeText(defaultSizes(nextWorkspace.options).join(", "));
          setHeroId(nextHeroes.length === 1 ? nextHeroes[0]!.hero_version_id : "");
          setStatus("");
        }
      }).catch((reason: unknown) => {
        if (controller.signal.aborted || contextRef.current !== key) return;
        setLoadError(reason instanceof Error ? reason.message : "尺码配置读取失败，请重试。");
      }).finally(() => { if (!controller.signal.aborted && contextRef.current === key) setLoading(false); });
    }, 0);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [actor, context, productKey, refresh, refreshRevision]);

  useEffect(() => {
    if (previousRefreshRevision.current === refreshRevision) return;
    previousRefreshRevision.current = refreshRevision;
    if (!refreshRevision || pendingRef.current || invalidPendingRef.current) return;
    // Keep source/size/hero inputs, but discard a preview calculated from an older product Revision.
    setConfirmation(null);
    setNeedsRefresh(false);
    setStatus("商品版本已更新，当前输入与选择已保留；请重新核对预览并确认保存。");
  }, [refreshRevision]);

  const sources = useMemo(() => workspace?.options.filter((option) => selectedIds.includes(option.variant_id)) ?? [], [selectedIds, workspace]);
  let sizes: string[] = [];
  let preview: ReturnType<typeof sizeConfigurationPreview> | null = null;
  let previewError = "";
  try {
    if (workspace) {
      sizes = parseProductSizes(sizeText);
      preview = sizeConfigurationPreview(workspace.options, sources, sizes, retireIds);
    }
  } catch (reason) { previewError = reason instanceof Error ? reason.message : "尺码配置无效。"; }
  const selectedHero = heroes.find((hero) => hero.hero_version_id === heroId);
  const coverage = new Set(selectedHero?.bindings.map((binding) => binding.variant_id) ?? []);
  const missingDetails = sources.filter(source => !source.detail_media.length);
  const missingHero = sources.filter(source => !coverage.has(source.variant_id));
  const heroError = !pending && missingDetails.length ? `所选 ${missingDetails.length} 个来源规格缺少详情图，请先添加详情图。`
    : !pending && heroId && missingHero.length ? `当前主图未覆盖 ${missingHero.length} 个来源规格，请更换主图版本或补齐图片。` : "";
  const canWrite = !disabled && roleCanWrite() && actor === actorKey();
  const editable = canWrite && !loading && !loadError && !busy && !pending && !invalidPending && !needsRefresh && Boolean(workspace);
  const blockedBySchema = Boolean(workspace && !heroes.length && !pending);

  const appliedSource = useRef("");
  useEffect(() => {
    if (!sourceSelection || !workspace) return;
    const key = `${context}:${sourceSelection.version}`;
    if (appliedSource.current === key) return;
    appliedSource.current = key;
    if (pending || invalidPending || busy || !workspace.options.some(option => option.variant_id === sourceSelection.variantId)) return;
    // A user's explicit source choice in the sibling spec list opens this editor.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setSelectedIds([sourceSelection.variantId]); setConfirmation(null); setError("");
  }, [sourceSelection, workspace, context, pending, invalidPending, busy]);

  const submit = async (request: PendingSizeConfiguration) => {
    const requestContext = `${request.productKey}\u001f${request.actor}`;
    const current = () => contextRef.current === requestContext && actorRef.current === request.actor && actorKey() === request.actor;
    if (!current() || request.productKey !== productKey || !request.actor) return;
    if (disabledRef.current || !roleCanWrite()) { if (current()) setError("当前账号没有编辑商品的权限。"); return; }
    if (!writePending(request)) { setError("无法安全保存待处理请求，本次未发送。请检查本页签存储后重试。"); return; }
    setPending(request); pendingRef.current = request; setBusy(true); busyRef.current = true; setError(""); setConfirmation(null);
    try {
      const payload = await apiRequest(`/api/v1/products/${encodeURIComponent(request.productKey)}/structure/configure-sizes`, {
        method: "POST", body: request.body, idempotencyKey: request.key,
      });
      const result = validateSizeConfigurationResult(payload, request.body);
      if (!result) throw new Error("尺码配置结果不完整；原请求已保留，请重试同一请求核对。");
      if (!current()) return;
      const [latestRaw, latestHeroesRaw] = await Promise.all([
        apiRequest(`/api/v1/products/${encodeURIComponent(request.productKey)}/media-workspace`),
        apiRequest(`/api/v1/products/${encodeURIComponent(request.productKey)}/hero-versions`),
      ]);
      const latest = normalizeSizeWorkspace(latestRaw, request.productKey);
      const latestHeroes = normalizeSizeHeroes(latestHeroesRaw, request.productKey);
      if (!latest || result.assignments.some((assignment) =>
        !latest.options.some((option) => option.variant_id === assignment.variant_id && option.internal_sku === assignment.internal_sku))) {
        throw new Error("保存结果尚未完整载入；原请求已保留，请重试同一请求核对。");
      }
      const committedHero = latestHeroes?.find((hero) => hero.hero_version_id === result.hero_version_id && hero.status === "ready");
      const committedCoverage = new Set(committedHero?.bindings.map((binding) => binding.variant_id) ?? []);
      if (!committedHero || latest.options.some((option) => !committedCoverage.has(option.variant_id))) {
        throw new Error("新主图版本尚未就绪或未覆盖当前全部活动 SKU；原请求已保留，请重试同一请求核对。");
      }
      removePending(request);
      if (!current()) return;
      setWorkspace(latest); setPending(null); pendingRef.current = null; setInvalidPending(false); setNeedsRefresh(false);
      setSelectedIds([]); setConfirmation(null); setRetireIds([]);
      setDraftBaseline(JSON.stringify([[], sizeText, heroId, []]));
      setStatus(`配置完成：新增 ${result.created_count} 个，复用 ${result.reused_count} 个，归档 ${result.retired_count} 个。`);
      callbackRef.current?.(result.revision_id);
      configuredCallbackRef.current?.({ result, request, workspace: latest });
    } catch (reason) {
      if (!current()) return;
      const known = safeRejection(reason);
      if (known) {
        removePending(request); setPending(null); pendingRef.current = null;
        if (reason instanceof ApiError && ["revision_conflict", "revision_chain_mismatch"].includes(reason.reason ?? "")) {
          setNeedsRefresh(true); setError(`${messageFor(reason)} 尺码与来源选择仍保留。`);
        } else setError(messageFor(reason));
      } else {
        setPending(request); pendingRef.current = request;
        setError(`保存结果未知；已冻结原请求。${messageFor(reason)}请只重试同一请求。`);
      }
    } finally {
      if (current()) { setBusy(false); busyRef.current = false; }
    }
  };

  const confirm = () => {
    if (!canWrite || disabledRef.current || busyRef.current || invalidPending) return;
    if (pending) { void submit(pending); return; }
    if (!workspace || loading || loadError || needsRefresh || blockedBySchema || previewError || heroError || !heroId) return;
    const body: SizeConfigurationBody = {
      expected_revision_id: workspace.revision_id,
      source_variant_ids: sources.map((source) => source.variant_id),
      sizes,
      hero_version_id: heroId,
      source_colors: {},
      retire_variant_ids: preview?.retire_variant_ids ?? [],
    };
    if (!confirmation) {
      setConfirmation(body);
      setStatus(`请核对预览：${preview?.created} 个新增、${preview?.reused} 个复用、${preview?.retired} 个归档。`);
      return;
    }
    const request: PendingSizeConfiguration = { version: 1, productKey, actor: actorKey(), key: newRequestKey(), sources, options: workspace.options, body: confirmation };
    void submit(request);
  };

  const refreshWorkspace = () => { setNeedsRefresh(false); setConfirmation(null); setRefresh((value) => value + 1); };
  if (loading && !workspace) return <section className="size-configuration"><LoadingState>正在读取款式、颜色和主图版本</LoadingState></section>;
  if (loadError && !workspace) return <section className="size-configuration"><ErrorState>{loadError}</ErrorState><button type="button" onClick={refreshWorkspace}>重新读取</button></section>;
  if (!workspace) return null;

  return (
    <section className="size-configuration" aria-labelledby="size-configuration-title">
      <header className="size-configuration-heading"><div><h3 id="size-configuration-title">批量配置尺码</h3>
        <p>按款式与颜色扩展销售尺码，复用已有 SKU；选择可用主图，沿用来源规格图片。</p></div><span className="size-configuration-revision">商品版本 {workspace.revision_id}</span></header>
      {!canWrite && <p className="size-configuration-notice">当前身份只读。需要编辑者及以上角色并提供有效账号身份。</p>}
      {invalidPending && <p className="size-configuration-warning" role="alert">发现无法识别的待处理请求。为避免重复创建 SKU，当前禁止编辑或提交；请保留本页签状态并联系管理员核对。</p>}
      {pending && <p className="size-configuration-warning" role="status">原请求已恢复，字段保持冻结。请使用“重试原请求”完成核对，不要重新配置。</p>}
      {needsRefresh && <p className="size-configuration-warning" role="alert">商品版本已变化，当前输入仍保留。重新读取后请核对来源、尺码和归档预览，再确认保存。</p>}
      {status && <p className="size-configuration-status" role="status">{status}</p>}
      {loadError && <p className="size-configuration-alert" role="alert">{loadError} 当前输入仍保留。</p>}
      {error && <p className="size-configuration-alert" role="alert">{error}</p>}
      {blockedBySchema && <p className="size-configuration-warning" role="alert">尚无可用主图版本，请先在管理图片中完成主图，再添加尺码。</p>}
      <fieldset className="size-configuration-sources" disabled={!editable}>
        <legend>应用到款式与颜色 <span>默认全选</span></legend>
        <p className="size-configuration-sources-hint">仅显示当前活动款式与变体；每组选择一个来源 SKU。</p>
        {workspace.options.length ? workspace.options.map((option) => <label key={option.variant_id}>
          <input type="checkbox" checked={selectedIds.includes(option.variant_id)} onChange={(event) => {
            setConfirmation(null); setError("");
            setSelectedIds((current) => event.target.checked ? [...current, option.variant_id] : current.filter((id) => id !== option.variant_id));
          }} />
          <span>{displaySource(option)}{option.detail_media.length ? <small>活动变体 · 有详情图</small> : <small className="size-configuration-missing">活动变体 · 缺少详情图</small>}</span>
        </label>) : <p>没有可用于配置的活动变体。</p>}
      </fieldset>
      <div className="size-configuration-fields">
        <label>尺码（逗号、空格或换行分隔）<textarea rows={3} maxLength={1600} value={sizeText} disabled={!editable}
          placeholder="S M L XL 2XL" onChange={(event) => { setSizeText(event.target.value); setConfirmation(null); setError(""); }} /></label>
        <label>沿用主图版本<select value={heroId} disabled={!editable} onChange={(event) => { setHeroId(event.target.value); setConfirmation(null); setError(""); }}>
          <option value="">请选择可用主图版本</option>{heroes.map((hero) => <option key={hero.hero_version_id} value={hero.hero_version_id}>{hero.version_name}</option>)}
          {pending && !heroes.some((hero) => hero.hero_version_id === pending.body.hero_version_id) && <option value={pending.body.hero_version_id}>原请求的主图版本</option>}
        </select></label>
      </div>
      {!heroId && !blockedBySchema && <p className="size-configuration-notice">选择要沿用的主图版本后可预览配置。</p>}<HeroManagementLink productKey={productKey} />
      {((sizeText.trim() && previewError) || heroError) && !pending && <p className="size-configuration-alert" role="alert">{heroError || previewError}</p>}
      {preview && <div className="size-configuration-preview" aria-live="polite"><h4>配置预览</h4>
        <strong>{sources.length} 组款式与颜色 × {sizes.length} 个尺码 = {preview.target} 个目标 SKU</strong>
        <p>将复用 {preview.reused} 个已有组合，新增 {preview.created} 个，归档 {preview.retired} 个；预计最终活动 SKU {preview.final} 个。</p>
        {preview.candidates.length > 0 && <fieldset disabled={!editable}><legend>归档其他旧尺码 <span>默认保留</span></legend>
          {preview.candidates.map((option) => <label key={option.variant_id}><input type="checkbox" checked={retireIds.includes(option.variant_id)} onChange={(event) => {
            setConfirmation(null); setRetireIds((current) => event.target.checked ? [...current, option.variant_id] : current.filter((id) => id !== option.variant_id));
          }} />{option.style_name || option.style_key} · {option.dimensions.color || "未设置颜色"} · {option.dimensions.size} · {option.internal_sku || option.variant_id}</label>)}
        </fieldset>}
      </div>}
      <p className="size-configuration-note">已有组合会复用。库存、成本和渠道分配不变；新 SKU 库存为 0 并沿用来源变体图片。无尺码来源记录会自动归档；存在库存或渠道占用时，服务端会阻止归档。</p>
      {confirmation && !pending && <div className="size-configuration-confirm" role="group" aria-label="确认尺码配置"><strong>请再次确认此次变更</strong>
        <p>商品版本 {confirmation.expected_revision_id} · {confirmation.source_variant_ids.length} 个来源 · {confirmation.sizes.length} 个尺码 · 主图 {selectedHero?.version_name ?? confirmation.hero_version_id}</p>
        <p>将新增 {preview?.created ?? 0} 个、复用 {preview?.reused ?? 0} 个、归档 {preview?.retired ?? 0} 个活动变体。</p>
      </div>}
      {(needsRefresh || loadError) && <button type="button" disabled={!canWrite || busy || loading} onClick={refreshWorkspace}>重新读取商品版本</button>}
      {canWrite && <div className="size-configuration-actions"><button type="button" className="button-primary" disabled={busy || loading || Boolean(loadError) || invalidPending || (!pending && (needsRefresh || blockedBySchema || Boolean(previewError || heroError) || !heroId || !sources.length))} onClick={confirm}>
        {busy ? "正在保存…" : pending ? "重试原请求" : confirmation ? "确认保存尺码配置" : "预览并确认配置"}
      </button><span>写入商品结构前会再次检查商品版本、库存与渠道占用。</span></div>}
    </section>
  );
}

function HeroManagementLink({ productKey }: { productKey: string }) {
  const to = `/products/${encodeURIComponent(productKey)}/hero`;
  const inRouter = useInRouterContext();
  return inRouter ? <Link to={to}>管理图片与主图版本</Link> : <a href={to}>管理图片与主图版本</a>;
}
