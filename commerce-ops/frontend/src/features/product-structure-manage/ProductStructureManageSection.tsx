import { TaskLink } from "../../shared/components/TaskLink";
import { useStructureDraft, StructureSourceContext } from "../product-structure-page/structureDraftContext";
import { useCallback, useContext, useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../../shared/api/client";
import {
  apiPath, archiveResultEnvelopeSchema, chooseHero, heroEnvelopeSchema, isValidArchiveBody,
  isValidPendingArchive, optionsEnvelopeSchema, pendingStorageKey, workspaceEnvelopeSchema,
} from "./productStructureManageDomain";
import type { ArchiveBody, HeroVersion, PendingArchive, StructureOptions, Workspace } from "./productStructureManageDomain";
import "./productStructureManage.css";

type Props = { productKey: string; disabled?: boolean; refreshRevision?: string | null; onRevisionChange?: (revisionId: string) => void };
type PendingState = { value: PendingArchive | null; invalid: boolean };
type ViewData = { options: StructureOptions; workspace: Workspace; heroes: HeroVersion[]; heroUnavailable: boolean };

const actorFromMeta = () => {
  const value = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim();
  return value && !["anonymous", "unknown"].includes(value.toLowerCase()) ? value : null;
};
const canWriteFromMeta = () => ["EDITOR", "PUBLISHER", "ADMIN"].includes(document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toUpperCase() ?? "");
const requestKey = () => {
  if (!globalThis.crypto?.randomUUID) throw new Error("浏览器缺少安全随机数支持，请更新后重试。");
  return globalThis.crypto.randomUUID();
};
const readPending = (actor: string | null, productKey: string): PendingState => {
  if (!actor) return { value: null, invalid: false };
  try {
    const raw = sessionStorage.getItem(pendingStorageKey(actor, productKey));
    if (!raw) return { value: null, invalid: false };
    const parsed: unknown = JSON.parse(raw);
    return isValidPendingArchive(parsed, actor, productKey) ? { value: parsed, invalid: false } : { value: null, invalid: true };
  } catch { return { value: null, invalid: true }; }
};
const revisionConflict = (error: unknown) => error instanceof ApiError && (error.code === "version_conflict" || ["revision_conflict", "revision_chain_mismatch"].includes(error.reason ?? ""));
const statusLabel = (status: string) => status === "active" ? "启用中" : status === "archived" ? "已归档" : `未知状态（${status || "缺失"}）`;
const errorCopy: Record<string, string> = {
  change_reason: "请填写归档理由。", required: "请填写归档理由。", last_active_variant: "至少保留一个活动规格，无法移除最后一个。",
  inventory_not_zero: "该规格仍有库存，请先处理库存后再移除。", channel_allocation_active: "该规格仍有渠道占用，请先解除占用后再移除。",
  channel_listing_active: "该规格仍有活动渠道刊登，请先停止刊登后再移除。", channel_plan_active: "该规格仍有关联渠道计划，请先完成或取消计划后再移除。",
  channel_submission_active: "该规格仍有进行中的渠道提交，请等待完成后再移除。", channel_job_active: "该规格仍有进行中的渠道任务，请等待完成后再移除。",
  variant_missing: "找不到这个规格，商品资料可能已经更新。", variant_inactive: "这个规格已经归档，请刷新后核对。",
  maintenance_read_only: "系统暂为只读，当前不能归档规格。", product_write_required: "当前身份未获准归档规格。",
};
function errorText(error: unknown): string {
  if (error instanceof ApiError) return errorCopy[error.reason ?? ""] ?? error.message;
  return error instanceof Error ? error.message : "请求未完成，请核对当前状态后再继续。";
}
function knownRejection(error: unknown) { return error instanceof ApiError && error.status !== undefined && error.status >= 400 && error.status < 500; }

export function ProductStructureManageSection({ productKey, disabled = false, refreshRevision = null, onRevisionChange }: Props) {
  const actor = actorFromMeta();
  return <ProductStructureManageContent key={`${actor ?? "missing"}:${productKey}`} actor={actor} productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={onRevisionChange} />;
}

function ProductStructureManageContent({ productKey, actor, disabled, refreshRevision, onRevisionChange }: Props & { actor: string | null }) {
  const [view, setView] = useState<ViewData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [mediaWarning, setMediaWarning] = useState("");
  const [notice, setNotice] = useState("");
  const [archiveVariantId, setArchiveVariantId] = useState("");
  const [reason, setReason] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<PendingState>(() => readPending(actor, productKey));
  useStructureDraft("product-structure-manage", Boolean(archiveVariantId && (reason || confirmed)) || busy);
  const requestSequence = useRef(0);
  const previousRefreshRevision = useRef(refreshRevision);
  const disabledRef = useRef(disabled);
  const busyRef = useRef(false);
  const writable = Boolean(actor && canWriteFromMeta() && !disabled && !busy && !pending.value && !pending.invalid);

  const load = useCallback(async (signal?: AbortSignal) => {
    const sequence = ++requestSequence.current;
    setLoading(true); setError(""); setMediaWarning("");
    let lastMismatch = false;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const [optionsResult, workspaceResult, heroResult] = await Promise.allSettled([
        apiRequest(apiPath(productKey, "structure/options"), { signal, schema: optionsEnvelopeSchema }),
        apiRequest(apiPath(productKey, "media-workspace"), { signal, schema: workspaceEnvelopeSchema }),
        apiRequest(apiPath(productKey, "hero-versions"), { signal, schema: heroEnvelopeSchema }),
      ]);
      if (signal?.aborted || sequence !== requestSequence.current) return;
      if (optionsResult.status !== "fulfilled" || workspaceResult.status !== "fulfilled") {
        const cause = optionsResult.status === "rejected" ? optionsResult.reason : workspaceResult.status === "rejected" ? workspaceResult.reason : null;
        setView(null); setError(cause instanceof Error ? cause.message : "结构资料暂时无法读取。"); setLoading(false); return;
      }
      const options = optionsResult.value.data;
      const workspace = workspaceResult.value.data;
      if (workspace.product_key !== productKey) {
        setView(null); setError("媒体工作区返回了其他商品的资料，已停止显示和归档操作。"); setLoading(false); return;
      }
      if (options.revision_id !== workspace.revision_id || !sameStructure(options, workspace)) {
        lastMismatch = true;
        continue;
      }
      const heroes = heroResult.status === "fulfilled" ? heroResult.value.data.filter((item) => item.product_key === productKey) : [];
      const heroUnavailable = heroResult.status !== "fulfilled" || heroes.length !== heroResult.value.data.length;
      setView({ options, workspace, heroes, heroUnavailable });
      if (heroUnavailable) setMediaWarning("款式和 SKU 已读取；READY 主图预览暂时不可用，详情图仍显示当前 Revision 的图片引用。");
      setLoading(false); return;
    }
    if (signal?.aborted || sequence !== requestSequence.current) return;
    setView(null);
    setError(lastMismatch ? "结构与媒体工作区的 Revision 不一致，已重试读取；为避免错误归档，当前暂不显示旧数据。请重新读取。" : "结构资料暂时无法读取。");
    setLoading(false);
  }, [productKey]);

  useEffect(() => {
    disabledRef.current = disabled;
  }, [disabled]);
  useEffect(() => {
    const controller = new AbortController();
    // Synchronize this card with the latest official structure/media read projections.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load(controller.signal);
    return () => { controller.abort(); requestSequence.current += 1; };
  }, [load, refreshRevision]);

  useEffect(() => {
    if (previousRefreshRevision.current === refreshRevision) return;
    previousRefreshRevision.current = refreshRevision;
    if (!refreshRevision || pending.value || pending.invalid) return;
    // The archive form is still user input; preserve it while requiring a fresh impact review.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setConfirmed(false);
    setNotice("商品版本已更新，归档理由与选择已保留；请重新核对当前 SKU 和归档影响。");
  }, [pending.invalid, pending.value, refreshRevision]);

  const beginArchive = (variantId: string) => {
    if (!writable) return;
    setArchiveVariantId(variantId); setReason(""); setConfirmed(false); setError(""); setNotice("");
  };
  const cancelArchive = () => { if (!busy) { setArchiveVariantId(""); setReason(""); setConfirmed(false); setError(""); } };

  const submitFrozen = async (intent: PendingArchive) => {
    if (!actor || disabledRef.current || !canWriteFromMeta() || busyRef.current || !isValidPendingArchive(intent, actor, productKey)) return;
    try {
      const existing = readPending(actor, productKey);
      if (existing.invalid || existing.value && existing.value.key !== intent.key) { setPending(existing); setError("已有未核对的归档请求；当前操作已停止，不能另建请求覆盖它。"); return; }
      const serialized = JSON.stringify(intent);
      try {
        sessionStorage.setItem(pendingStorageKey(actor, productKey), serialized);
        if (sessionStorage.getItem(pendingStorageKey(actor, productKey)) !== serialized) throw new Error("storage readback mismatch");
      } catch { setError("浏览器无法安全保存原归档请求，未提交。请检查会话存储后重试。"); return; }
    } catch { setError("无法验证归档请求，未提交。"); return; }
    busyRef.current = true; setBusy(true); setPending({ value: intent, invalid: false }); setError(""); setNotice("正在提交归档请求…");
    try {
      const result = await apiRequest(intent.endpoint, { method: "POST", body: intent.body, idempotencyKey: intent.key, schema: archiveResultEnvelopeSchema });
      if (result.data.variant_id !== intent.body.variant_id) throw new Error("归档结果身份不匹配，请核对原请求状态。");
      sessionStorage.removeItem(pendingStorageKey(actor, productKey)); setPending({ value: null, invalid: false });
      setArchiveVariantId(""); setReason(""); setConfirmed(false); setNotice("规格已归档；历史 SKU、库存和渠道记录仍保留。正在读取最新 Revision…");
      await load(); onRevisionChange?.(result.data.revision_id);
    } catch (cause) {
      if (knownRejection(cause)) {
        sessionStorage.removeItem(pendingStorageKey(actor, productKey)); setPending({ value: null, invalid: false });
        if (revisionConflict(cause)) {
          setConfirmed(false); setNotice("Revision 已变化，原请求未按新版本重发。正在读取当前资料；归档理由已保留，请重新核对并确认。");
          await load();
        } else setError(errorText(cause));
      } else {
        setPending({ value: intent, invalid: false });
        setError("请求结果未知。操作者、商品、Revision、规格、理由和原幂等键已冻结；请只重试原请求。");
      }
    } finally { busyRef.current = false; setBusy(false); }
  };

  const submitArchive = (event: FormEvent) => {
    event.preventDefault();
    if (!actor || !writable || !view) return;
    if (!archiveVariantId || !confirmed) { setError("请先确认归档影响。归档不会物理删除资料，但会移出活动结构。"); return; }
    if (!reason.trim()) { setError("请填写归档理由。"); return; }
    const body: ArchiveBody = { expected_revision_id: view.options.revision_id, variant_id: archiveVariantId, change_reason: reason.trim() };
    if (!isValidArchiveBody(body)) { setError("归档内容无法验证，未发送。"); return; }
    let key: string;
    try { key = requestKey(); } catch (cause) { setError(cause instanceof Error ? cause.message : "无法生成安全请求键，未发送。"); return; }
    void submitFrozen({ actor, productKey, endpoint: apiPath(productKey, "structure/archive-variant"), action: "archive-variant", key, body });
  };

  return <section className="card psm-card" aria-busy={loading || busy}>
    <header className="psm-heading"><div><h2>已有颜色与尺码</h2></div><details className="psm-revision"><summary>版本记录</summary>{view ? `Revision ${view.options.revision_id}` : "正在读取…"}</details></header>
    {error && <div className="psm-alert psm-alert-error" role="alert"><span>{error}</span>{!pending.value && <button type="button" disabled={loading || busy} onClick={() => void load()}>重新读取</button>}</div>}
    {mediaWarning && <p className="psm-warning" role="status">{mediaWarning}</p>}
    {!actor && <p className="psm-warning" role="status">无法验证当前操作者身份；仍可只读查看，归档操作不可用。</p>}
    {pending.invalid && <p className="psm-alert psm-alert-error" role="alert">发现无法验证的归档请求记录。为避免重复操作，归档入口已停用；请保留会话并联系管理员核对。</p>}
    {pending.value && <div className="psm-alert psm-alert-warning" role="status"><div><strong>归档请求结果待核对</strong><p>归档可能已经完成。重试会发送完全相同的 Revision、规格、理由与幂等键。</p></div><button type="button" disabled={disabled || busy || !canWriteFromMeta()} onClick={() => void submitFrozen(pending.value!)}>重试原归档请求</button></div>}
    {notice && <p className="psm-notice" role="status">{notice}</p>}
    {loading && !view && <p className="psm-muted">正在读取款式、SKU 和媒体…</p>}
    {!loading && view && view.options.styles.length === 0 && <p className="psm-empty">当前 Revision 尚无款式或规格。</p>}
    {view && <div className="psm-style-list">{view.options.styles.map((style) => {
      const workspaceStyle = view.workspace.styles.find((item) => item.style_id === style.style_id)!;
      const variants = style.variants.map((variant) => ({ ...variant, workspace: workspaceStyle.variants.find((item) => item.variant_id === variant.variant_id)! }));
      const isStyleActive = style.status === "active";
      const activeVariants = isStyleActive ? variants.filter((variant) => variant.status === "active") : [];
      const historicalVariants = variants.filter((variant) => !isStyleActive || variant.status !== "active");
      const colorGroups = new Map<string, typeof activeVariants>();
      for (const variant of activeVariants) {
        const color = variant.color ?? variant.workspace.dimensions.color ?? "";
        const key = color || "__unfilled__";
        colorGroups.set(key, [...(colorGroups.get(key) ?? []), variant]);
      }
      return <article className={`psm-style-card${!isStyleActive ? " is-history" : ""}`} key={style.style_id}>
        <header className="psm-style-head"><div><code>{style.style_key}</code><h3>{style.name || "未命名款式"}</h3></div><div className="psm-style-meta"><span className={`psm-status${isStyleActive ? " is-active" : ""}`}>{statusLabel(style.status)}</span><span>{activeVariants.length} 个启用规格</span></div></header>
        {Array.from(colorGroups.entries()).map(([color, group]) => <section className="psm-color-group" key={color}><h4>颜色：{color === "__unfilled__" ? "未填写颜色" : color} <small>{group.length} 个尺码 SKU</small></h4><ul>{group.map((variant) => <li key={variant.variant_id}><VariantRow productKey={productKey} variant={variant} heroes={view.heroes} canArchive={writable} onArchive={() => beginArchive(variant.variant_id)} /></li>)}</ul></section>)}
        {historicalVariants.length > 0 && <details className="psm-history" open={!isStyleActive}><summary>历史 SKU（{historicalVariants.length}）</summary><ul>{historicalVariants.map((variant) => <li key={variant.variant_id}><VariantRow productKey={productKey} variant={variant} heroes={view.heroes} canArchive={false} onArchive={() => undefined} /></li>)}</ul></details>}
        {variants.length === 0 && <p className="psm-empty">该款式暂无规格。</p>}
      </article>;
    })}</div>}
    {archiveVariantId && <form className="psm-archive-form" onSubmit={submitArchive}>
      <div><p className="psm-eyebrow">受控归档</p><h3>归档规格</h3><p>将从活动结构中移出该规格，保留历史 SKU、库存、媒体与渠道记录；不会物理删除，也不会操作渠道商品。</p></div>
      <label className="psm-field"><span>归档理由（必填）</span><textarea maxLength={2000} rows={3} value={reason} disabled={busy || disabled} onChange={(event) => setReason(event.target.value)} /></label>
      <label className="psm-confirm"><input type="checkbox" checked={confirmed} disabled={busy || disabled} onChange={(event) => setConfirmed(event.target.checked)} /><span>我已核对商品、规格和 Revision，并确认请求归档。</span></label>
      {error && <p className="psm-inline-error" role="alert">{error}</p>}
      <footer><button type="button" disabled={busy} onClick={cancelArchive}>取消</button><button className="psm-danger" type="submit" disabled={!writable || !confirmed || !reason.trim()}>{busy ? "正在归档…" : "确认归档规格"}</button></footer>
    </form>}
  </section>;
}

function VariantRow({ productKey, variant, heroes, canArchive, onArchive }: {
  productKey: string;
  variant: StructureOptions["styles"][number]["variants"][number] & { workspace: Workspace["styles"][number]["variants"][number] };
  heroes: HeroVersion[];
  canArchive: boolean;
  onArchive: () => void;
}) {
  const selectSource = useContext(StructureSourceContext);
  const color = variant.color ?? variant.workspace.dimensions.color ?? "未填写";
  const size = variant.size ?? variant.workspace.dimensions.size ?? "未填写";
  const hero = chooseHero(heroes, variant.variant_id);
  const details = variant.workspace.detail_media;
  return <article className="psm-variant-row">
    <div className="psm-variant-facts"><strong>{variant.name || variant.variant_key}</strong><details><summary>SKU 信息</summary><code>{variant.variant_key}</code><span>SKU：{variant.workspace.internal_sku ?? "暂未分配 SKU"}</span></details><span>颜色：{color} · 尺码：{size}</span><span className={`psm-status${variant.status === "active" ? " is-active" : ""}`}>{statusLabel(variant.status)}</span>{canArchive && <details className="object-actions"><summary>更多操作</summary><button type="button" className="psm-archive-trigger" onClick={onArchive}>归档规格</button></details>}</div>
    <div className="psm-media-slots">
      <div><span>主图</span>{hero ? <figure><img loading="lazy" src={`${apiPath(productKey, "gallery")}/${encodeURIComponent(hero.sha256)}?rendition=thumbnail`} alt={`${variant.variant_key} 主图预览`} /><figcaption>已定稿 · {hero.versionName || "未命名版本"}</figcaption></figure> : <p>尚未配置主图</p>}</div>
      <div><span>详情图（共 {details.length} 张）</span>{details.length > 0 ? <div className="psm-detail-media">{details.slice(0, 3).map((item, index) => <figure key={`${item.sha256}-${index}`}><img loading="lazy" src={`${apiPath(productKey, "gallery")}/${encodeURIComponent(item.sha256)}?rendition=thumbnail`} alt={`${variant.variant_key} 详情图 ${index + 1}`} /><figcaption>{item.filename || `第 ${index + 1} 张`}</figcaption></figure>)}</div> : <p>无详情图</p>}{details.length > 3 && <small>仅展示前 3 张</small>}</div>
    </div>
    {variant.status === "active" && <div className="psm-object-links"><TaskLink href={`/products/${encodeURIComponent(productKey)}/hero?variant_id=${encodeURIComponent(variant.variant_id)}`}>{hero ? "更换主图" : "配置主图"}</TaskLink><TaskLink href={`/products/${encodeURIComponent(productKey)}/detail-media?variant_id=${encodeURIComponent(variant.variant_id)}`}>{details.length ? "管理详情图" : "添加详情图"}</TaskLink><TaskLink href="#structure-sizes" onClick={() => { selectSource?.(variant.variant_id); const panel = document.getElementById("structure-sizes"); if (panel instanceof HTMLDetailsElement) panel.open = true; }}>扩展尺码</TaskLink></div>}
  </article>;
}

function sameStructure(options: StructureOptions, workspace: Workspace): boolean {
  if (options.styles.length !== workspace.styles.length) return false;
  return options.styles.every((style, index) => {
    const other = workspace.styles[index];
    return Boolean(other && style.style_id === other.style_id && style.style_key === other.style_key && style.status === other.status
      && style.variants.length === other.variants.length && style.variants.every((variant, variantIndex) => {
        const mediaVariant = other.variants[variantIndex];
        return Boolean(mediaVariant && variant.variant_id === mediaVariant.variant_id && variant.variant_key === mediaVariant.variant_key && variant.status === mediaVariant.status);
      }));
  });
}
