import { useProductWorkspace, useProductIdentity } from "../../shared/components/productWorkspaceContext";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { z } from "zod";
import { ApiError, apiRequest } from "../../shared/api/client";
import { Link, useHref, useLocation } from "react-router-dom";
import { detailEnvelope, managementEnvelope, notesEnvelope, sourceEnvelope, apiPath, managementBlockerLabel, managementDescription, noteOriginalValue, statusLabel } from "./productProfileDomain";
import type { IntakeNote, Management, ProductDetail } from "./productProfileDomain";
import "./productProfile.css";
import { ProductOverview } from "./ProductOverview";

type Action = "edit" | "archive" | "restore" | "resume";
type Pending = { actor: string; productKey: string; endpoint: string; action: "management" | "source-description" | "intake-note"; key: string; body: Record<string, unknown> };
const pendingRoot = "commerce-ops.product-profile.pending.v1";
const actorFromMeta = () => {
  const value = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim();
  return value && !["anonymous", "unknown"].includes(value) ? value : null;
};
const canWriteFromMeta = () => {
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toUpperCase();
  return ["EDITOR", "PUBLISHER", "ADMIN"].includes(role ?? "");
};
const requestKey = () => crypto.randomUUID?.() ?? `profile-${Date.now()}-${Math.random().toString(16).slice(2)}`;
const storageKey = (actor: string, productKey: string) => `${pendingRoot}.${encodeURIComponent(actor)}.${encodeURIComponent(productKey)}`;
function readPending(actor: string | null, productKey: string): { value: Pending | null; invalid: boolean } {
  if (!actor) return { value: null, invalid: false };
  try {
    const raw = sessionStorage.getItem(storageKey(actor, productKey)); if (!raw) return { value: null, invalid: false };
    const parsed: unknown = JSON.parse(raw);
    return isValidPending(parsed, actor, productKey) ? { value: parsed, invalid: false } : { value: null, invalid: true };
  } catch { return { value: null, invalid: true }; }
}
function isValidPending(value: unknown, actor: string, productKey: string): value is Pending {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const item = value as Partial<Pending>;
  const endpointByAction: Record<string, string> = { management: apiPath(productKey, "management"), "source-description": apiPath(productKey, "source-description"), "intake-note": apiPath(productKey, "intake-notes") };
  if (item.actor !== actor || item.productKey !== productKey || typeof item.key !== "string" || !item.key
    || !item.action || endpointByAction[item.action] !== item.endpoint || !item.body || typeof item.body !== "object" || Array.isArray(item.body)) return false;
  const body = item.body as Record<string, unknown>;
  if (item.action === "management") {
    if (!["edit", "archive", "restore", "resume"].includes(String(body.action)) || typeof body.expected_revision_id !== "string" || !body.expected_revision_id || typeof body.change_reason !== "string" || !body.change_reason.trim()) return false;
    const keys = Object.keys(body);
    if (body.action === "edit") return keys.every((key) => ["action", "expected_revision_id", "change_reason", "name", "description"].includes(key)) && typeof body.name === "string" && (body.description === undefined || typeof body.description === "string");
    return keys.length === 3 && keys.every((key) => ["action", "expected_revision_id", "change_reason"].includes(key));
  }
  if (item.action === "source-description") return Object.keys(body).length === 3 && typeof body.expected_revision_id === "string" && Boolean(body.expected_revision_id) && (typeof body.source_description === "string" || body.source_description === null) && typeof body.change_reason === "string" && Boolean(body.change_reason.trim());
  return Object.keys(body).length === 3 && typeof body.note_id === "string" && Boolean(body.note_id) && Number.isInteger(body.expected_version) && Number(body.expected_version) >= 0 && typeof body.review_note === "string" && Boolean(body.review_note.trim());
}
function savePending(value: Pending): boolean {
  const actor = actorFromMeta();
  if (!actor || !isValidPending(value, actor, value.productKey)) return false;
  const previous = readPending(actor, value.productKey);
  if (previous.invalid || (previous.value && previous.value.key !== value.key)) return false;
  try { const key = storageKey(actor, value.productKey); sessionStorage.setItem(key, JSON.stringify(value)); return sessionStorage.getItem(key) === JSON.stringify(value); } catch { return false; }
}
function clearPending(actor: string | null, productKey: string) { if (actor) { try { sessionStorage.removeItem(storageKey(actor, productKey)); } catch { /* storage unavailable */ } } }
const titleOfAction: Record<Action, string> = { edit: "编辑商品资料", archive: "移除到历史区", restore: "恢复到停售", resume: "恢复销售" };
const isRevisionConflict = (error: unknown) => error instanceof ApiError && (error.code === "version_conflict" || ["revision_conflict", "revision_chain_mismatch"].includes(error.reason ?? ""));
const errorText = (error: unknown) => isRevisionConflict(error) ? "商品已被其他操作更新。你输入的内容仍保留，请获取最新版本后再核对并提交。" : error instanceof Error ? error.message : "请求未完成，请核对当前状态后再继续。";

export function ProductProfilePage(props: { productKey: string; disabled?: boolean; measurementsSlot?: (disabled: boolean) => ReactNode; externalRevision?: string; externalDirty?: boolean }) {
  const actor = actorFromMeta();
  return <ProductProfileContent key={`${actor ?? "missing"}:${props.productKey}`} {...props} />;
}

function ProductProfileContent({ productKey, disabled = false, measurementsSlot, externalRevision, externalDirty = false }: { productKey: string; disabled?: boolean; measurementsSlot?: (disabled: boolean) => ReactNode; externalRevision?: string; externalDirty?: boolean }) {
  const actor = actorFromMeta();
  const [detail, setDetail] = useState<ProductDetail | null>(null);
  const [management, setManagement] = useState<Management | null>(null);
  const [managementState, setManagementState] = useState<"pending" | "ready" | "error">("pending");
  const [sourceValue, setSourceValue] = useState("");
  const [sourceSavedValue, setSourceSavedValue] = useState("");
  const [sourceRevisionId, setSourceRevisionId] = useState("");
  const [sourceLoaded, setSourceLoaded] = useState(false);
  const [sourceState, setSourceState] = useState<"pending" | "ready" | "error">("pending");
  const [notes, setNotes] = useState<IntakeNote[]>([]);
  const [notesState, setNotesState] = useState<"pending" | "ready" | "error">("pending");
  const [noteDrafts, setNoteDrafts] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const [action, setAction] = useState<Action | null>(null);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [reason, setReason] = useState("");
  const [sourceReason, setSourceReason] = useState("");
  const [archiveConfirmed, setArchiveConfirmed] = useState(false);
  const [sourceEditor, setSourceEditor] = useState(false);
  const [pendingState, setPendingState] = useState(() => readPending(actor, productKey));
  const [busy, setBusy] = useState(false);
  const [navigationTarget, setNavigationTarget] = useState<HTMLAnchorElement | null>(null);
  const navigationDialog = useRef<HTMLDialogElement>(null);
  const continueEditingButton = useRef<HTMLButtonElement>(null);
  const navigationAllowed = useRef(false);
  const [editBaseline, setEditBaseline] = useState({ name: "", description: "" });
  const [imageFailed, setImageFailed] = useState(false);
  const [imageAttempt, setImageAttempt] = useState(0);
  const requestSequence = useRef(0);
  const writable = !error && !needsRefresh && managementState === "ready" && Boolean(management) && !disabled && !detail?.merged_target && Boolean(actor) && canWriteFromMeta() && !pendingState.value && !pendingState.invalid && !busy;
  const embedded = useProductWorkspace();
  const workspaceIdentity = useProductIdentity();
  const updateIdentity = workspaceIdentity?.setDetail;
  useEffect(() => {
    if (!workspaceIdentity) return;
    setDetail(workspaceIdentity.detail);
    if (workspaceIdentity.status === "error") setError("商品资料暂不可用，请重新读取。");
    else if (workspaceIdentity.status === "ready") setError("");
  }, [workspaceIdentity?.detail, workspaceIdentity?.status]);
  const href = useMemo(() => apiPath(productKey, "detail"), [productKey]);
  const currentHref = useHref(useLocation());
  const sourceDirty = sourceEditor && (sourceValue !== sourceSavedValue || Boolean(sourceReason.trim()));

  const managementDirty = Boolean(action && (reason.trim() || archiveConfirmed || (action === "edit" && (name !== editBaseline.name || description !== editBaseline.description))));
  const notesDirty = notes.some((note) => (noteDrafts[note.note_id] ?? note.review_note ?? "") !== (note.review_note ?? ""));
  const hasDrafts = sourceDirty || managementDirty || notesDirty || externalDirty;
  const unsavedTitle = sourceDirty && !managementDirty && !notesDirty && !externalDirty ? "原始描述尚未保存" : "有未保存的更改";

  useEffect(() => {
    if (!hasDrafts) return;
    // Capture before React Router handles either page links or shell navigation.
    const guardLink = (event: MouseEvent) => {
      if (navigationAllowed.current || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
      if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return;
      const target = new URL(link.href, window.location.href);
      const current = new URL(currentHref, window.location.href);
      if (target.origin !== current.origin || (target.pathname === current.pathname && target.search === current.search)) return;
      event.preventDefault(); event.stopPropagation();
      setNavigationTarget(link);
    };
    const guardUnload = (event: BeforeUnloadEvent) => {
      if (navigationAllowed.current) return;
      event.preventDefault(); event.returnValue = "";
    };
    document.addEventListener("click", guardLink, true);
    window.addEventListener("beforeunload", guardUnload);
    return () => {
      document.removeEventListener("click", guardLink, true);
      window.removeEventListener("beforeunload", guardUnload);
    };
  }, [hasDrafts, currentHref]);

  useEffect(() => {
    const dialog = navigationDialog.current;
    if (navigationTarget && dialog && !dialog.open) {
      dialog.showModal(); continueEditingButton.current?.focus();
    }
  }, [navigationTarget]);

  const continueEditing = () => {
    navigationDialog.current?.close();
    navigationTarget?.focus();
    setNavigationTarget(null);
  };
  const discardAndNavigate = () => {
    const target = navigationTarget;
    if (!target) return;
    navigationDialog.current?.close();
    setNavigationTarget(null); setSourceValue(sourceSavedValue); setSourceReason(""); setSourceEditor(false);
    setAction(null); setReason(""); setNoteDrafts(Object.fromEntries(notes.map((note) => [note.note_id, note.review_note ?? ""])));
    // Replay the chosen link once so Router basename and native link semantics remain intact.
    navigationAllowed.current = true;
    try { target.click(); } finally { navigationAllowed.current = false; }
  };

  const load = useCallback(async (signal?: AbortSignal, preserveSourceInput = false, quiet = false, refreshDetail = true) => {
    const seq = ++requestSequence.current; if (!quiet) setLoading(true); setError("");
    const current = () => !signal?.aborted && seq === requestSequence.current;
    const detailPromise = refreshDetail
      ? Promise.allSettled([apiRequest(href, { signal, schema: detailEnvelope })])
      : Promise.resolve(null);
    setManagement(null); setManagementState("pending"); setSourceState("pending"); setSourceLoaded(false); setNotesState("pending");
    const auxiliary = [
      apiRequest(apiPath(productKey, "management"), { signal, schema: managementEnvelope }).then((result) => { if (current()) { setManagement(result.data); setManagementState("ready"); } return true; }, () => { if (current()) { setManagement(null); setManagementState("error"); } return false; }),
      apiRequest(apiPath(productKey, "source-description"), { signal, schema: sourceEnvelope }).then((result) => {
        if (!current()) return false;
        const saved = result.data.source_description ?? "";
        setSourceRevisionId(result.data.revision_id);
        setSourceSavedValue(saved);
        if (!preserveSourceInput) setSourceValue(saved);
        setSourceLoaded(true);
        setSourceState("ready");
        return true;
      }, () => { if (current()) { setSourceLoaded(false); setSourceState("error"); } return false; }),
      apiRequest(apiPath(productKey, "intake-notes"), { signal, schema: notesEnvelope }).then((result) => {
        if (!current()) return false;
        const items = result.data.items;
        setNotes(items);
        setNotesState("ready");
        setNoteDrafts((drafts) => Object.fromEntries(items.map((item) => [item.note_id, drafts[item.note_id] ?? item.review_note ?? ""])));
        return true;
      }, () => { if (current()) { if (!quiet) setNotes([]); setNotesState("error"); } return false; }),
    ];
    const detailResult = await detailPromise;
    if (!current()) { await Promise.allSettled(auxiliary); return false; }
    const detailOutcome = detailResult?.[0];
    const detailOk = detailOutcome ? detailOutcome.status === "fulfilled" : true;
    if (detailOutcome?.status === "fulfilled") { setDetail(detailOutcome.value.data); updateIdentity?.(detailOutcome.value.data); }
    else if (detailOutcome?.status === "rejected") { if (!quiet) setDetail(null); setError(errorText(detailOutcome.reason)); }
    setLoading(false);
    const auxiliaryResults = await Promise.allSettled(auxiliary);
    if (!current()) return false;
    return detailOk && auxiliaryResults.every((result) => result.status === "fulfilled" && result.value);
  }, [href, productKey, updateIdentity]);
  // Initial read synchronizes this view with the mounted route's existing APIs.
  // eslint-disable-next-line react-hooks/set-state-in-effect
  useEffect(() => { const controller = new AbortController(); void load(controller.signal, false, false, !embedded); return () => { controller.abort(); requestSequence.current += 1; }; }, [load, embedded]);

  useEffect(() => {
    if (!externalRevision) return;
    const controller = new AbortController();
    // A sibling section saved a new revision. Refresh authority without unmounting
    // that section or discarding any form values currently being edited.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load(controller.signal, true, true);
    return () => controller.abort();
  }, [externalRevision, load]);

  const startAction = (next: Action) => {
    if (!writable || action || !management?.actions.includes(next)) return;
    setEditBaseline({ name: management.name, description: management.description ?? "" });
    setAction(next); setName(management.name); setDescription(management.description ?? ""); setReason(""); setArchiveConfirmed(false); setStatus("");
  };
  const freezePending = async (pending: Pending) => {
    const retrying = pendingState.value?.key === pending.key;
    if (disabled || !canWriteFromMeta() || busy || pendingState.invalid || (pendingState.value && !retrying) || pending.actor !== actorFromMeta() || pending.productKey !== productKey || !savePending(pending)) { setStatus("当前身份不可用或浏览器无法保存原请求，未提交。请刷新身份后重试。"); return; }
    setBusy(true); setPendingState({ value: pending, invalid: false }); setStatus("正在提交原请求…");
    try {
      await apiRequest(pending.endpoint, { method: "POST", body: pending.body, idempotencyKey: pending.key, schema: z.object({ data: z.unknown() }).passthrough() });
      if (pending.action === "intake-note" && typeof pending.body.note_id === "string" && typeof pending.body.review_note === "string") setNoteDrafts((current) => ({ ...current, [pending.body.note_id as string]: pending.body.review_note as string }));
      clearPending(pending.actor, productKey); setPendingState({ value: null, invalid: false });
      if (pending.action === "management") { setAction(null); setReason(""); }
      if (pending.action === "source-description") { setSourceEditor(false); setSourceReason(""); }
      setStatus("已保存。正在读取最新资料…");
      setNeedsRefresh(false);
      const refreshed = await load(undefined, pending.action !== "source-description", true);
      setStatus(refreshed ? "已保存。" : "已保存，但部分最新资料读取失败，请重新读取；不要重复提交。");
    } catch (cause) {
      const known = cause instanceof ApiError && cause.status !== undefined && cause.status >= 400 && cause.status < 500;
      if (known) { clearPending(pending.actor, productKey); setPendingState({ value: null, invalid: false }); }
      setNeedsRefresh(isRevisionConflict(cause));
      setStatus(known ? `${errorText(cause)} 未知字段和手工输入均已保留。` : "请求结果未知。原请求与幂等键已保留；请点击原请求重试，不要另建请求。");
    } finally { setBusy(false); }
  };
  const submitManagement = (event: FormEvent) => {
    event.preventDefault(); if (!action || !management || !writable) return;
    if (!reason.trim()) { setStatus("请填写本次变更理由。"); return; }
    if (action === "archive" && !archiveConfirmed) { setStatus("请先确认移入历史区；商品不会物理删除，也不会自动下架渠道商品。"); return; }
    const body: Record<string, unknown> = { action, expected_revision_id: management.revision_id, change_reason: reason.trim() };
    if (action === "edit") {
      body.name = name.trim();
      if (management.editable_fields.includes("description") && (description || management.description)) body.description = description.trim();
    }
    void freezePending({ actor: actor!, productKey, endpoint: apiPath(productKey, "management"), action: "management", key: requestKey(), body });
  };
  const submitSource = (event: FormEvent) => {
    event.preventDefault(); if (!management || !writable || !sourceReason.trim()) return;
    if (!sourceRevisionId) { setStatus("原始描述版本未能验证，请重新读取后保存。"); return; }
    void freezePending({ actor: actor!, productKey, endpoint: apiPath(productKey, "source-description"), action: "source-description", key: requestKey(), body: { expected_revision_id: sourceRevisionId, source_description: sourceValue, change_reason: sourceReason.trim() } });
  };
  const retryPending = () => { if (pendingState.value && pendingState.value.actor === actorFromMeta()) void freezePending(pendingState.value); };
  const refreshAfterConflict = () => { void load(undefined, true, true).then((refreshed) => { if (refreshed) { setNeedsRefresh(false); setStatus("已读取最新 Revision；所有输入仍保留，请核对版本后再提交。"); } else setStatus("部分资料未能读取；保留所有输入，请重新读取后再提交。"); }); };
  const saveNote = (note: IntakeNote, value: string) => {
    if (!actor || !writable) return;
    void freezePending({ actor, productKey, endpoint: apiPath(productKey, "intake-notes"), action: "intake-note", key: requestKey(), body: { note_id: note.note_id, expected_version: note.version, review_note: value.trim() } });
  };

  if (loading) return <main id="main" tabIndex={-1} className="shell main product-profile"><p role="status">正在读取商品资料…</p></main>;
  if (!detail) return <main id="main" tabIndex={-1} className="shell main product-profile"><section className="card"><h1>商品资料</h1><p role="alert">{error || "商品资料暂不可用。"}</p><div className="profile-actions"><button type="button" onClick={() => void load(undefined, true, true)}>重新读取</button><Link to="/products">返回商品列表</Link></div></section></main>;
  return <main id="main" tabIndex={-1} className="shell main product-profile">
    <dialog ref={navigationDialog} role="alertdialog" aria-labelledby="source-unsaved-title" aria-describedby="source-unsaved-description" onCancel={(event) => { event.preventDefault(); continueEditing(); }}>
      <h2 id="source-unsaved-title">{unsavedTitle}</h2>
      <p id="source-unsaved-description">离开此页会丢失尚未保存的输入。</p>
      <div className="profile-actions"><button type="button" ref={continueEditingButton} onClick={continueEditing}>继续编辑</button><button type="button" onClick={discardAndNavigate}>放弃更改</button></div>
    </dialog>
    {detail.merged_target && <section className="profile-alert" aria-label="商品已合并"><div><strong>此商品已合并</strong><p>历史记录保留在本页；后续维护请使用合并后的商品。</p></div><Link to={`/products/${encodeURIComponent(detail.merged_target)}`}>打开合并后的商品</Link></section>}
    {!embedded && <><Link className="profile-back" to="/products">商品列表</Link>
    <header className="page-head profile-heading">
      <div className="profile-thumbnail" aria-label="商品主图">
        {detail.thumbnail_sha256 ? imageFailed ? <div role="status">图片加载失败<button type="button" onClick={() => { setImageFailed(false); setImageAttempt((value) => value + 1); }}>重新加载图片</button></div> : <img src={`/api/v1/products/${encodeURIComponent(productKey)}/gallery/${encodeURIComponent(detail.thumbnail_sha256)}?rendition=thumbnail${imageAttempt ? `&retry=${imageAttempt}` : ""}`} alt={detail.name} onError={() => setImageFailed(true)} /> : <span>暂无主图</span>}
      </div>
      <div className="profile-heading-copy"><h1>{detail.name}</h1><p>{detail.product_type_key} <span className="profile-dot">·</span> {statusLabel(detail.status)}</p><p className="profile-key">{detail.product_key}</p>
        <div className="profile-counts" aria-label="款式与 SKU 数量"><span>{detail.style_count} 款式</span><span>{detail.active_variant_count} 活动 SKU</span>{detail.variant_count > detail.active_variant_count && <span>{detail.variant_count - detail.active_variant_count} 历史 SKU</span>}</div>
      </div>
      <details className="profile-revision"><summary>Revision #{detail.revision_number}</summary><small>{detail.revision_id}</small></details>
    </header>
    </>}
    {embedded && <header className="profile-local-heading"><h1>{currentHref.includes("view=profile")?"商品资料":"商品概况"}</h1><a href="#profile-measurements">尺码测量</a><details className="profile-revision"><summary>版本记录</summary><small>{detail.revision_id}</small></details></header>}
    {!embedded && !detail.merged_target && <nav className="profile-navigation" aria-label="商品功能导航">
      <div><a href="#profile-description" aria-current="page">商品资料</a><a href="#profile-measurements">尺码与测量</a><Link to={`/products/${encodeURIComponent(productKey)}/styles`}>款式与变体</Link><Link to={`/products/${encodeURIComponent(productKey)}/sales-packaging`}>销售包装</Link><Link to={`/products/${encodeURIComponent(productKey)}/inventory`}>库存与分配</Link></div>
      <div><Link to={`/products/${encodeURIComponent(productKey)}/hero`}>主图版本</Link><Link to={`/products/${encodeURIComponent(productKey)}/detail-media`}>详情图</Link><Link to={`/products/${encodeURIComponent(productKey)}/gallery`}>素材库</Link><Link to={`/products/${encodeURIComponent(productKey)}/media/diagnostics#diagnostics`}>媒体诊断</Link></div>
      <div><Link to={`/products/${encodeURIComponent(productKey)}/channels`}>渠道链接与状态</Link>{detail.status === "active" && canWriteFromMeta() && <Link to={`/channel/plans/new?product_key=${encodeURIComponent(productKey)}`}>去渠道发布</Link>}</div>
    </nav>}
    {status && <div className="profile-feedback" role="status" aria-live="polite"><span>{status}</span>{needsRefresh && <button type="button" disabled={busy} onClick={refreshAfterConflict}>获取最新版本</button>}</div>}
    {error && <section className="profile-alert" role="alert"><span>商品资料未能刷新：{error}</span><button type="button" disabled={busy} onClick={() => void load(undefined, true, true)}>重新读取商品资料</button></section>}
    {document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toUpperCase() === "VIEWER" && <p role="note">当前为 Viewer（只读）角色：可查看商品资料，但不可编辑或归档。</p>}
    {pendingState.invalid && <section className="profile-alert" role="alert">发现无法验证的未决请求，已禁止继续写入。刷新页面并核对服务端状态；不会自动重放。</section>}
    {pendingState.value && <section className="profile-alert" role="status"><div><strong>上次请求结果未知</strong><p>请求已按当前身份与商品保存，可使用原幂等键安全重试。</p></div><button type="button" disabled={busy || disabled} onClick={retryPending}>用原请求重试</button></section>}
    {embedded && !detail.merged_target && <ProductOverview key={productKey} productKey={productKey} revision={detail.revision_id} />}
    <section className="card" id="profile-description">{!embedded && <div className="profile-section-head"><h2>商品资料</h2></div>}
      {management ? <><div className="profile-description"><h3>商品描述</h3><p>{management.description || "尚未填写商品描述"}</p></div>{(detail.merged_target || management.blockers.length > 0) && <p className="profile-status-copy">{detail.merged_target ? "此商品已合并，仅保留历史查看；请在合并后的商品上继续维护。" : `当前限制：${management.blockers.map(managementBlockerLabel).join("；")}`}</p>}{!detail.merged_target && <><div className="profile-actions">{management.actions.filter(item => item !== "archive").map((item) => <button type="button" key={item} disabled={!writable || action !== null} onClick={() => startAction(item)}>{titleOfAction[item]}</button>)}{management.actions.includes("archive") && <details className="object-actions"><summary>更多操作</summary><button type="button" disabled={!writable || action !== null} onClick={() => startAction("archive")}>{titleOfAction.archive}</button></details>}</div>
        {action && (
          <form className="profile-form" onSubmit={submitManagement}>
            <h3>{titleOfAction[action]}</h3><p>{managementDescription(action)}</p>
            {action === "edit" && <>
              <label>商品名称（es-CL）<input value={name} onChange={(e) => setName(e.target.value)} maxLength={200} required /></label>
              {management.editable_fields.includes("description") && <label>商品描述<textarea value={description} onChange={(e) => setDescription(e.target.value)} rows={5} maxLength={12000} /></label>}
            </>}
            {action === "archive" && <label className="profile-confirm"><input type="checkbox" checked={archiveConfirmed} onChange={(e) => setArchiveConfirmed(e.target.checked)} />我确认将商品移入历史区（保留商品与渠道历史）</label>}
            <label>变更理由<input value={reason} onChange={(e) => setReason(e.target.value)} maxLength={2000} required /></label>
            <div className="profile-actions"><button type="submit" disabled={!writable || (action === "archive" && !archiveConfirmed)}>确认{titleOfAction[action]}</button><button type="button" disabled={busy} onClick={() => setAction(null)}>取消</button></div>
          </form>
        )}</>}
      </> : managementState === "pending" ? <p role="status">正在读取商品管理状态…</p> : <p role="alert">商品管理状态读取失败。<button type="button" onClick={() => void load(undefined, true, true)}>重新读取</button></p>}
    </section>
    <section className="card profile-measurements-card" id="profile-measurements">
    {measurementsSlot ? measurementsSlot(disabled || Boolean(detail.merged_target) || busy || Boolean(pendingState.value) || pendingState.invalid) : <section className="profile-slot" aria-label="尺码与测量组件插槽"><h2>尺码与测量</h2><p>尺码与测量模块尚未接入此页面。</p></section>}
    </section>
    <details className="card profile-internal"><summary>内部来源备注</summary><div className="profile-section-head"><h2>原始描述</h2><p>仅供内部参考；不会自动用于 AI 文案或渠道发布。</p></div>{!sourceLoaded ? sourceState === "pending" ? <p role="status">正在读取原始描述…</p> : <p role="alert">原始描述读取失败。<button type="button" onClick={() => void load(undefined, true, true)}>重新读取</button></p> : <>{!sourceEditor && <pre className="profile-source">{sourceSavedValue || "尚未保存原始描述"}</pre>}{!sourceEditor ? <button type="button" disabled={!writable} onClick={() => { setSourceValue(sourceSavedValue); setSourceEditor(true); setSourceReason(""); }}>编辑原始描述</button> : <form className="profile-form" onSubmit={submitSource}><label>原始描述<textarea value={sourceValue} onChange={(e) => setSourceValue(e.target.value)} rows={8} maxLength={200000} /></label><label>修改理由<input value={sourceReason} onChange={(e) => setSourceReason(e.target.value)} maxLength={2000} required /></label><p className="muted">保留换行；该内容只保存为内部来源备注，不会进入正式西语描述。</p><div className="profile-actions"><button type="submit" disabled={!writable}>保存内部备注</button><button type="button" disabled={busy} onClick={() => { setSourceValue(sourceSavedValue); setSourceReason(""); setSourceEditor(false); }}>取消</button></div></form>}</>}</details>
    {(notesState !== "ready" || notes.length > 0) && <section className="card"><div className="profile-section-head"><div><h2>待补充与核对记录</h2></div><p>原始事实只读保留；核对说明独立保存，不会改写提案或正式商品字段。</p></div>{notesState === "pending" ? <p role="status">正在读取核对记录…</p> : notesState === "error" ? <p role="alert">核对记录读取失败。<button type="button" onClick={() => void load(undefined, true, true)}>重新读取</button></p> : <div className="profile-notes">{notes.map((note) => <NoteCard key={note.note_id} note={note} value={noteDrafts[note.note_id] ?? note.review_note ?? ""} onChange={(value) => setNoteDrafts((current) => ({ ...current, [note.note_id]: value }))} disabled={!writable} saving={busy} onSave={(value) => saveNote(note, value)} />)}</div>}</section>}

  </main>;
}

function NoteCard({ note, value, onChange, disabled, saving, onSave }: { note: IntakeNote; value: string; onChange: (value: string) => void; disabled: boolean; saving: boolean; onSave: (value: string) => void }) {
  const scope = note.scope === "product" ? "整款商品" : note.scope === "style" ? `款式 ${note.style_id ?? ""}` : `变体 ${note.variant_id ?? ""}`;
  return <article className="profile-note"><header><h3>{note.label || "附加信息"}</h3><span className={note.reviewed ? "profile-pill is-reviewed" : "profile-pill"}>{note.reviewed ? "已核对" : "待补充"}</span></header><p className="muted">来源范围：{scope}</p><pre>{noteOriginalValue(note)}</pre><label>内部核对说明<textarea value={value} onChange={(e) => onChange(e.target.value)} rows={3} maxLength={4000} disabled={disabled} /></label><button type="button" disabled={disabled || saving || !value.trim()} onClick={() => onSave(value)}>保存核对说明</button></article>;
}
