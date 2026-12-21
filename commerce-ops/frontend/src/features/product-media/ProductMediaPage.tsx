import { secureMutationKey as randomKey } from "../../shared/api/secureMutationKey";
import { HeroTransfer, LocalThumb, type HeroJob, type Transfer } from "./HeroTransfer";
import { prepareHero, uploadBody, verifyOriginal } from "./heroUpload";
import { HeroShopUpdateControl } from "./HeroShopUpdateControl";
import { versionEvidence } from "./heroShopUpdates";
import { HeroImageGroups, AssetUsage } from "./ProductImageGroups";
import { heroAlbum } from "./heroAlbumModel";
import { HeroAlbum, DraftStyles } from "./HeroAlbum";
import { HeroShopUsage } from "./HeroShopUsage";
import { useHeroShopUsage } from "./useHeroShopUsage";
import { useProductWorkspace } from "../../shared/components/productWorkspaceContext";
import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent, type PointerEvent as ReactPointerEvent } from "react";
import { Link, useSearchParams, useBlocker } from "react-router-dom";
import { ProductBackLink } from "../../shared/components/ProductBackLink";
import { ApiError, apiRequest } from "../../shared/api/client";
import {
  activeVariants, colorMediaGroups, apiPath, canWriteRole, chooseHero, detailResultEnvelope, galleryEnvelope,
  heroEnvelope, heroResultEnvelope, singleHeroEnvelope, mediaDiagnostics, pendingUploadSchema, pendingWriteSchema,
  storageKey, uploadEnvelope, usedHashes, workspaceEnvelope,
} from "./productMediaDomain";
import type { GalleryAsset, HeroVersion, PendingUpload, PendingWrite, Workspace } from "./productMediaDomain";
import "./productMedia.css";

declare global { interface Window { CommerceOpsMediaPreview?: { open: (input: { src: string; alt?: string; title?: string; filename?: string }) => boolean } } }

export type ProductMediaView = "gallery" | "hero" | "detail" | "diagnostics";
type Props = { productKey: string; view: ProductMediaView };
type Data = { workspace: Workspace; gallery: GalleryAsset[]; heroes: HeroVersion[] };
type Pending = { upload: PendingUpload | null; write: PendingWrite | null; invalid: boolean };
type Preview = { sha: string; title: string; alt: string } | null;
type Confirmation = { title: string; description: string; confirmLabel: string; tone: "primary" | "danger"; onConfirm: () => void };
const actorMeta = () => document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() || null;
const roleMeta = () => document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim() || null;
const safeErrorReasons: Record<string, string> = {
  missing_file: "未收到图片文件。", too_many_files: "每次只能上传一个文件。", unknown_field: "上传格式不受支持。",
  missing_basename: "文件名无效。", invalid_basename: "文件名不能含路径分隔符或控制字符。",
  empty: "文件内容为空。", too_large: "图片超过 20 MiB 限制。", unsupported_media_format: "仅支持 JPEG、PNG、WebP 图片。",
  invalid_media: "图片无法识别或内容损坏。", revision_conflict: "商品 Revision 已变化，请刷新后核对。",
  source_revision_mismatch: "商品 Revision 已变化，请刷新后核对。", variant_missing: "目标变体已不存在，请刷新后核对。",
  hero_version_not_found: "主图版本已不存在，请刷新后核对。", hero_version_not_draft: "只有草稿版本可编辑。",
  hero_incomplete: "仍有启用规格未绑定图片，暂不能定稿。", last_ready_hero: "该版本仍有关联用途，当前不能归档。",
  product_write_required: "当前身份没有图片编辑权限。", maintenance_read_only: "系统处于只读状态，不能修改图片。",
  csrf_missing: "页面安全校验令牌缺失。请刷新页面重新校验，并核对当前详情图顺序后再尝试；本次请求未自动重发。",
  csrf_malformed: "页面安全校验令牌格式无效。请刷新页面重新校验，并核对当前详情图顺序后再尝试；本次请求未自动重发。",
  csrf_expired: "页面安全校验已过期。请刷新页面重新校验，并核对当前详情图顺序后再尝试；本次请求未自动重发。",
  csrf_invalid: "页面安全校验已失效。请刷新页面重新校验，并核对当前详情图顺序后再尝试；本次请求未自动重发。",
  csrf_unavailable: "服务端安全校验暂不可用，请联系运维处理；本次请求未自动重发。",
};
function errorMessage(error: unknown) {
  if (error instanceof ApiError) return safeErrorReasons[error.reason ?? ""] ?? error.message;
  return error instanceof Error ? error.message : "操作未完成，请核对状态后重试。";
}
function knownFailure(error: unknown) { return error instanceof ApiError && error.status !== undefined && error.status >= 400 && error.status < 500; }
function safeParse<T>(raw: string | null, schema: { safeParse(value: unknown): { success: boolean; data?: T } }): T | null {
  if (!raw) return null;
  try { const result = schema.safeParse(JSON.parse(raw)); return result.success ? result.data ?? null : null; } catch { return null; }
}
async function fileSha256(file: File): Promise<string> {
  const bytes = await file.arrayBuffer();
  // Web Crypto is unavailable on ordinary HTTP. Keep the same SHA-256 identity
  // locally; never skip response-hash validation or send bytes to a hash service.
  const digest = typeof globalThis.crypto?.subtle?.digest === "function"
    ? await globalThis.crypto.subtle.digest("SHA-256", bytes)
    : (await import("@noble/hashes/sha2.js")).sha256(new Uint8Array(bytes));
  return Array.from(new Uint8Array(digest), (value) => value.toString(16).padStart(2, "0")).join("");
}
function readPending(actor: string | null, productKey: string): Pending {
  if (!actor) return { upload: null, write: null, invalid: false };
  try {
    const uploadRaw = sessionStorage.getItem(storageKey(actor, productKey, "upload"));
    const writeRaw = sessionStorage.getItem(storageKey(actor, productKey, "write"));
    const upload = safeParse<PendingUpload>(uploadRaw, pendingUploadSchema);
    const write = safeParse<PendingWrite>(writeRaw, pendingWriteSchema);
    const validUpload = upload && upload.actor === actor && upload.productKey === productKey && upload.byteSize <= 20 * 1024 * 1024 && upload.fileName.length <= 255 && !/[\\/]/.test(upload.fileName) && !Array.from(upload.fileName).some((char) => char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127);
    const allowedHero = ["create_draft", "clone_draft", "rename_draft", "set_binding", "remove_binding", "set_group_binding", "remove_group_binding", "promote", "archive", "delete_draft"];
    const allowedDetail = ["set_shared_ordered", "set_ordered", "replace_at", "move", "apply_source_to_all"];
    const expectedEndpoint = write?.endpoint === apiPath(productKey, "hero-versions/actions") && allowedHero.includes(write.action)
      || write?.endpoint === apiPath(productKey, "detail-media/actions") && allowedDetail.includes(write.action);
    const validWrite = write && write.actor === actor && write.productKey === productKey && expectedEndpoint && write.body.action === write.action;
    const invalid = Boolean((uploadRaw && !validUpload) || (writeRaw && !validWrite));
    return { upload: invalid ? null : upload, write: invalid ? null : write, invalid };
  } catch { return { upload: null, write: null, invalid: true }; }
}

const selectionKey = (actor: string, productKey: string, kind = "variant") =>
  `commerce-ops.product-media.${kind === "hero" ? "hero-selection" : "selection"}.v1:${encodeURIComponent(actor)}:${encodeURIComponent(productKey)}`;
function rememberedVariant(actor: string | null, productKey: string, kind = "variant"): string | null {
  if (!actor) return null;
  try {
    const value = sessionStorage.getItem(selectionKey(actor, productKey, kind));
    return value && value.length <= 512 ? value : null;
  } catch { return null; } // A browsing preference must not disable the page.
}

export function ProductMediaPage({ productKey, view }: Props) {
  const actor = actorMeta();
  return <ProductMediaContent key={`${actor ?? "missing"}:${productKey}:${view}`} productKey={productKey} initialView={view} actor={actor} />;
}

function ProductMediaContent({ productKey, initialView, actor }: Omit<Props, "view"> & { initialView: ProductMediaView; actor: string | null }) {
  const embedded = useProductWorkspace();
  const activeView = initialView;
  const heroUsage = useHeroShopUsage(productKey, activeView === "hero");
  const [searchParams, setSearchParams] = useSearchParams();
  const requestedVariantId = searchParams.get("variant_id");
  const [lastVariantId, setLastVariantId] = useState(() => rememberedVariant(actor, productKey));
  const [data, setData] = useState<Data | null>(null);
  const [lastObservedAt, setLastObservedAt] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setBusy] = useState(false);
  const [optimize, setOptimize] = useState(true);
  const [transfers, setTransfers] = useState<Record<string, Transfer>>({});
  const queue = useRef<HeroJob[]>([]);
  const [uploading, setUploading] = useState(false);
  const busy = saving || uploading;
  const outstanding = Object.values(transfers).filter(item => !item.error && !item.sha).length;
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [filter, setFilter] = useState<"all" | "used" | "unused">("all");
  const [preview, setPreview] = useState<Preview>(null);
  const [heroChoice, setSelectedHeroId] = useState<string | null>(() => searchParams.get("hero_version_id") ?? rememberedVariant(actor, productKey, "hero"));
  const [pending, setPending] = useState<Pending>(() => readPending(actor, productKey));
  const [uploadResults, setUploadResults] = useState<Array<{ name: string; ok: boolean; message: string }>>([]);
  const [heroName, setHeroName] = useState("");
  const [heroNameCreateError, setHeroNameCreateError] = useState("");
  const [creating, setCreating] = useState(false);
  const [copyFrom, setCopyFrom] = useState("");
  const [renaming, setRenaming] = useState(false);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const shouldBlockLeave = busy || Boolean(pending.write || pending.upload);
  const blocker = useBlocker(({ currentLocation, nextLocation }) => shouldBlockLeave && (currentLocation.pathname !== nextLocation.pathname || (uploading && currentLocation.search !== nextLocation.search)));
  const leaveDialogRef = useRef<HTMLElement>(null);
  const leaveStayRef = useRef<HTMLButtonElement>(null);
  const leaveFocusRef = useRef<HTMLElement | null>(null);
  const requestSeq = useRef(0);
  const latestDataRef = useRef<Data | null>(null);
  const mountedRef = useRef(false);
  const disabledRef = useRef(false);
  const busyRef = useRef(false);
  const restoringUpload = useRef(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const previewCloseRef = useRef<HTMLButtonElement>(null);
  const confirmationRef = useRef<HTMLElement>(null);
  const confirmationCancelRef = useRef<HTMLButtonElement>(null);
  const heroNameCreateRef = useRef<HTMLInputElement>(null);
  const confirmationFocusRef = useRef<HTMLElement | null>(null);
  const api = useMemo(() => ({
    workspace: apiPath(productKey, "media-workspace"), gallery: apiPath(productKey, "gallery"),
    heroes: apiPath(productKey, "hero-versions"), detail: apiPath(productKey, "detail-media/actions"),
    hero: apiPath(productKey, "hero-versions/actions"),
  }), [productKey]);
  const canWrite = Boolean(actor && canWriteRole(roleMeta()) && !busy && !pending.invalid && !pending.upload && !pending.write);

  const load = useCallback(async () => {
    const sequence = ++requestSeq.current;
    setLoading(true); setError("");
    try {
      const [workspaceResult, galleryResult, heroResult] = await Promise.all([
        apiRequest(api.workspace, { schema: workspaceEnvelope }),
        apiRequest(api.gallery, { schema: galleryEnvelope }),
        apiRequest(api.heroes, { schema: heroEnvelope }),
      ]);
      if (sequence !== requestSeq.current) return;
      if (workspaceResult.data.product_key !== productKey) throw new Error("工作区响应商品身份不匹配，已停止显示。");
      const heroes = heroResult.data.filter((item) => item.product_key === productKey);
      if (heroes.length !== heroResult.data.length) throw new Error("主图版本响应包含其他商品数据，已停止显示。");
      const next = { workspace: workspaceResult.data, gallery: galleryResult.data, heroes };
      setTransfers({});
      latestDataRef.current = next;
      setData(next);
      setLastObservedAt(new Date().toLocaleString("zh-CN"));


    } catch (cause) {
      if (sequence === requestSeq.current) { setError(errorMessage(cause)); }
    } finally { if (sequence === requestSeq.current) setLoading(false); }
  }, [api, productKey]);
  useEffect(() => { mountedRef.current = true;
    // Synchronize this mounted product's three authoritative API projections.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
    return () => { mountedRef.current = false; requestSeq.current += 1; };
  }, [load]);
  useEffect(() => {
    // Register before any request starts; the ref changes synchronously at send time.
    const warnBeforeLeaving = (event: BeforeUnloadEvent) => {
      if (!busyRef.current && !queue.current.length) return;
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warnBeforeLeaving);
    return () => window.removeEventListener("beforeunload", warnBeforeLeaving);
  }, []);
  useEffect(() => {
    if (blocker.state !== "blocked" || shouldBlockLeave) return;
    // A confirmed navigation may be waiting while the request settles. Once
    // the intent is resolved and no UNKNOWN recovery remains, let it proceed.
    blocker.proceed();
  }, [blocker.state, blocker, shouldBlockLeave]);
  useEffect(() => {
    if (blocker.state !== "blocked") return;
    leaveFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    leaveStayRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") { event.preventDefault(); blocker.reset(); return; }
      if (event.key !== "Tab") return;
      const focusable = Array.from(leaveDialogRef.current?.querySelectorAll<HTMLElement>('button:not(:disabled), [href], input:not(:disabled), textarea:not(:disabled), select:not(:disabled), [tabindex]:not([tabindex="-1"])') ?? []);
      if (!focusable.length) return;
      const first = focusable[0]!; const last = focusable[focusable.length - 1]!;
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      if (leaveFocusRef.current?.isConnected) leaveFocusRef.current.focus();
      leaveFocusRef.current = null;
    };
  }, [blocker.state, blocker]);
  useEffect(() => {
    if (!preview) return;
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    previewCloseRef.current?.focus();
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") setPreview(null); };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      if (previousFocus?.isConnected) previousFocus.focus();
    };
  }, [preview]);
  useEffect(() => {
    if (!confirmation) return;
    confirmationCancelRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") { event.preventDefault(); setConfirmation(null); return; }
      if (event.key !== "Tab") return;
      const focusable = Array.from(confirmationRef.current?.querySelectorAll<HTMLElement>('button:not(:disabled), [href], input:not(:disabled), textarea:not(:disabled), select:not(:disabled), [tabindex]:not([tabindex="-1"])') ?? []);
      if (!focusable.length) return;
      const first = focusable[0]!; const last = focusable[focusable.length - 1]!;
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      if (confirmationFocusRef.current?.isConnected) confirmationFocusRef.current.focus();
      confirmationFocusRef.current = null;
    };
  }, [confirmation]);

  const runWrite = async (endpoint: string, action: string, body: Record<string, unknown>, kind: "detail" | "hero", focusId?: string) => {
    if (!actor || disabledRef.current || busyRef.current || pending.invalid || pending.upload || pending.write) return false;
    let key: string;
    try { key = randomKey(); } catch (cause) { setError(errorMessage(cause)); return false; }
    const intent: PendingWrite = { actor, productKey, endpoint, key, action, body };
    try {
      const key = storageKey(actor, productKey, "write"); const serialized = JSON.stringify(intent);
      sessionStorage.setItem(key, serialized);
      if (sessionStorage.getItem(key) !== serialized) throw new Error("storage verification failed");
    } catch { setError("无法安全保存原请求，未提交。请检查浏览器会话存储后重试。"); return false; }
    return await executeWrite(intent, kind, focusId);
  };
  const executeWrite = async (intent: PendingWrite, kind: "detail" | "hero", focusId?: string) => {
    if (!actor || disabledRef.current || busyRef.current || intent.actor !== actor || intent.productKey !== productKey) return false;
    const bindingUpload = intent.action === "set_group_binding" && queue.current.length > 0;
    busyRef.current = true; setBusy(true); setPending((current) => ({ ...current, write: intent })); setError(""); setNotice(bindingUpload ? "" : `${intent.action} 正在保存…`);
    try {
      const result = kind === "detail"
        ? await apiRequest(intent.endpoint, { method: "POST", body: intent.body, idempotencyKey: intent.key, schema: detailResultEnvelope })
        : await apiRequest(intent.endpoint, { method: "POST", body: intent.body, idempotencyKey: intent.key, schema: heroResultEnvelope });
      if (result.data.product_key !== productKey || result.data.action !== intent.action) throw new Error("服务器返回的商品或动作身份不匹配，请核对原请求。");
      if (intent.action === "set_group_binding" && (!("hero_version_id" in result.data)
          || result.data.hero_version_id !== intent.body.hero_version_id
          || !["applied","no_change"].includes(result.data.status))) {
        throw new Error("未确认目标草稿的主图绑定。");
      }
      sessionStorage.removeItem(storageKey(actor, productKey, "write")); setPending((current) => ({ ...current, write: null }));
      if (!mountedRef.current) return false;
      if (bindingUpload) return true;
      if (kind === "detail" && result.data.revision_id) setNotice(`详情图已保存至 Revision ${result.data.revision_id}，正在刷新媒体状态…`);
      else setNotice("媒体更改已保存，正在刷新…");
      await load();
      if (kind === "hero" && ["archive","delete_draft"].includes(intent.action)) selectHero(null,null);
      if (kind === "hero" && ["create_draft", "clone_draft"].includes(intent.action) && typeof result.data.hero_version_id === "string") {
        selectHero(result.data.hero_version_id, focusId);
        setHeroName("");
        setCopyFrom("");
        document.querySelector(".pm-versions")?.scrollIntoView?.({block:"start"});
      }
      if (kind === "detail" && result.data.revision_id) window.dispatchEvent(new CustomEvent("commerce-ops:media-revision", { detail: { productKey, revisionId: result.data.revision_id } }));
      setNotice("已保存并重新读取当前媒体状态。");
      return true;
    } catch (cause) {
      if (!mountedRef.current) return false;
      if (knownFailure(cause)) {
        sessionStorage.removeItem(storageKey(actor, productKey, "write")); setPending((current) => ({ ...current, write: null })); setNotice("");
        if (cause instanceof ApiError && (cause.reason === "revision_conflict" || cause.reason === "source_revision_mismatch" || cause.code === "version_conflict")) await load();
        if (!mountedRef.current) return false;
        setError(errorMessage(cause));
      } else { setPending((current) => ({ ...current, write: intent })); setError("写入结果未知。商品、动作、请求正文和幂等键已冻结；只能重试原请求。"); }
      return false;
    } finally { busyRef.current = false; setBusy(false); }
  };
  const retryWrite = () => { const intent = pending.write; if (!intent) return; void executeWrite(intent, intent.endpoint === api.detail ? "detail" : "hero"); };

  const uploadFile = async (source: File, update?: (step: Partial<Transfer>) => void, optimizeHero = false): Promise<string> => {
    let file = source;
    if (!actor || disabledRef.current || busyRef.current || pending.invalid || pending.write) throw new Error("当前媒体操作不可用。");
    if (!/^(image\/(jpeg|png|webp))$/.test(file.type)) throw new Error("只支持 JPEG、PNG、WebP 文件。");
    if (!file.size || file.size > 20 * 1024 * 1024) throw new Error(file.size ? "文件超过 20 MiB 限制。" : "文件内容为空。");
    let intent = pending.upload;
    let original = intent?.original;
    if (original) verifyOriginal(source, await fileSha256(source), original);
    if (original || (!intent && optimizeHero)) {
      const prepared = await prepareHero(source, original?.quality);
      file = prepared.file;
      if (prepared.quality && !original) original = {
        fileName: source.name, byteSize: source.size, sha256: await fileSha256(source), quality: prepared.quality,
      };
    }
    const hash = await fileSha256(file);
    if (!mountedRef.current) throw new Error("已离开页面，未发送。");
    // Hashing/encoding can yield while another file is being selected.
    const recorded = readPending(actor, productKey);
    if (busyRef.current || recorded.invalid || recorded.write || recorded.upload?.key !== intent?.key) {
      throw new Error("上传状态已变化，请先核对当前请求。");
    }
    if (intent) {
      if (intent.sha256 !== hash || intent.byteSize !== file.size || intent.fileName !== file.name) throw new Error("存在未知上传；请重新选择文件名、大小和内容完全相同的原文件以恢复。");
    } else {
      intent = { actor, productKey, fileName: file.name, byteSize: file.size, sha256: hash, key: randomKey(), original };
      try {
        const key = storageKey(actor, productKey, "upload");
        const serialized = JSON.stringify(intent);
        sessionStorage.setItem(key, serialized);
        if (sessionStorage.getItem(key) !== serialized) throw new Error("storage verification failed");
      }
      catch { throw new Error("无法安全保存上传请求，文件未发送。"); }
    }
    busyRef.current = true; setBusy(true); setPending((current) => ({ ...current, upload: intent })); setError(""); setNotice(update ? "" : `正在上传 ${file.name}…`);
    try {
      const form = new FormData(); form.append("file", file, file.name);
      update?.({stage: "上传中", preview: file});
      const options = await uploadBody(api.gallery, form, update && (percent => update({percent})));
      const headers = new Headers(options.headers);
      headers.set("Accept", "application/json");
      headers.set("X-CSRF-Token", document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content ?? "");
      headers.set("Idempotency-Key", intent.key);
      const response = await fetch(api.gallery, { ...options, method: "POST", credentials: "same-origin", redirect: "error", headers });
      const payload: unknown = await response.json();
      if (response.url && new URL(response.url).origin !== window.location.origin) throw new Error("上传响应跳转到了其他站点，已停止处理。");
      if (!response.ok) {
        const reason = payload && typeof payload === "object" && "error" in payload ? (payload as { error?: { details?: { reason?: string }; code?: string } }).error?.details?.reason : undefined;
        const uploadError = new ApiError({ code: payload && typeof payload === "object" && "error" in payload ? (payload as { error?: { code?: string } }).error?.code ?? "request_failed" : "request_failed", status: response.status, reason, message: reason && safeErrorReasons[reason] ? safeErrorReasons[reason] : "图片上传未完成，请核对后重试。" });
        throw uploadError;
      }
      const parsed = uploadEnvelope.safeParse(payload);
      if (!parsed.success || parsed.data.data.product_key !== productKey || parsed.data.data.sha256 !== intent.sha256 || parsed.data.data.byte_size !== intent.byteSize) throw new Error("上传响应身份或图片哈希无法核验，请核对原请求状态。");
      sessionStorage.removeItem(storageKey(actor, productKey, "upload")); setPending((current) => ({ ...current, upload: null })); setNotice(update ? "" : `已上传 ${file.name}，素材库正在刷新…`);
      if (!mountedRef.current) return parsed.data.data.sha256;
      if (update && latestDataRef.current) {
        const asset = parsed.data.data;
        const current = latestDataRef.current;
        if (!current.gallery.some(item => item.sha256 === asset.sha256)) {
          const next = {...current, gallery: [...current.gallery, asset]};
          latestDataRef.current = next;
          setData(next);
        }
      } else await load();
      return parsed.data.data.sha256;
    } catch (cause) {
      if (!mountedRef.current) throw cause;
      setNotice("");
      if (knownFailure(cause)) { sessionStorage.removeItem(storageKey(actor, productKey, "upload")); setPending((current) => ({ ...current, upload: null })); }
      else setPending((current) => ({ ...current, upload: intent }));
      throw cause;
    } finally { busyRef.current = false; setBusy(false); }
  };
  const retryUpload = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]; event.target.value = ""; if (!file) return;
    if (restoringUpload.current) return;
    restoringUpload.current = true;
    try {
      await uploadFile(file);
      setNotice(`已恢复上传 ${file.name}。` + (activeView === "hero" ? "请在对应款色从素材库选择这张图片完成绑定。" : ""));
    } catch (cause) { setError(errorMessage(cause)); }
    finally { restoringUpload.current = false; }
  };
  const uploadMany = async (files: FileList | File[] | null, afterUpload?: (sha: string, file: File) => Promise<void>) => {
    if (!files) return;
    const pendingFiles = Array.from(files); setUploadResults([]); const results: typeof uploadResults = [];
    for (const file of pendingFiles) {
      try { const sha = await uploadFile(file); if (afterUpload) await afterUpload(sha, file); results.push({ name: file.name, ok: true, message: afterUpload ? "已上传并绑定。" : "已加入素材库。" }); }
      catch (cause) { results.push({ name: file.name, ok: false, message: errorMessage(cause) }); if (actor && (sessionStorage.getItem(storageKey(actor, productKey, "upload")) || sessionStorage.getItem(storageKey(actor, productKey, "write")))) break; }
      setUploadResults([...results]);
    }
    setUploadResults(results);
  };
  // A single in-flight operation preserves the existing per-product recovery slots.
  // Each job captures its draft and colour before the operator selects another file.
  const enqueueHero = async (job: HeroJob) => {
    const jobs = queue.current;
    if ((!canWrite && !jobs.length) || loading || jobs.some(j => j.group === job.group || j.heroId !== job.heroId)) return;
    jobs.push(job);
    setTransfers(current => ({...current, [job.group]: {heroId: job.heroId, stage: "排队中", preview: job.file, size: job.file.size}}));
    if (jobs.length > 1) return;
    setUploading(true);
    setNotice(""); setError("");
    while (jobs.length && mountedRef.current) {
      const current = jobs[0]!;
      const update = (step: Partial<Transfer>) => setTransfers(all => ({
        ...all, [current.group]: {...all[current.group]!, ...step},
      }));
      try {
        update({stage:"准备中"});
        const sha = await uploadFile(current.file, update, current.optimize);
        if (!mountedRef.current) break;
        update({stage:"正在绑定"});
        const ok = await runWrite(api.hero, "set_group_binding", {
          action:"set_group_binding", hero_version_id:current.heroId, media_group_id:current.group, sha256:sha,
        }, "hero");
        if (!ok) throw new Error("图片已入库，绑定未确认，请先核对当前草稿。");
        update({stage:"核对中"});
        const {data: version} = await apiRequest(api.heroes + "/" + encodeURIComponent(current.heroId), {
          schema:singleHeroEnvelope,
        }).catch(() => { throw new Error("绑定已提交，未能读取结果。请刷新核对，无需重传。"); });
        const latest = latestDataRef.current;
        if (!latest || version.product_key !== productKey || version.hero_version_id !== current.heroId
            || version.status !== "draft" || !current.variants.every(id =>
              version.bindings.some(b => b.variant_id === id && b.sha256 === sha))) {
          throw new Error("主图与当前草稿不一致，请刷新核对。");
        }
        const next = {...latest, heroes: latest.heroes.map(h => h.hero_version_id === current.heroId ? version : h)};
        latestDataRef.current = next;
        setData(next);
        update({stage:"已上传并绑定。", sha});
        jobs.shift();
      } catch (cause) {
        update({stage:"失败", preview:undefined, error:errorMessage(cause)});
        const rest = jobs.splice(1);
        if (rest.length) {
          setTransfers(all => {
            const next = {...all};
            for (const item of rest) next[item.group] = {heroId: item.heroId, stage:"失败", size:0, error:"队列已停止，请重新选图。"};
            return next;
          });
          setNotice(`已停止排队，后续 ${rest.length} 张未发送。`);
        }
        jobs.shift();
      }
    }
    setUploading(false);
  };
  const imageUrl = (sha: string) => `${api.gallery}/${encodeURIComponent(sha)}`;
  const openPreview = (sha: string, title: string, alt = title) => {
    const opened = window.CommerceOpsMediaPreview?.open({ src: imageUrl(sha), alt, title, filename: title });
    if (!opened) setPreview({ sha, title, alt });
  };
  const assetsBySha = useMemo(() => new Map((data?.gallery ?? []).map((item) => [item.sha256, item])), [data?.gallery]);
  const used = useMemo(() => data ? usedHashes(data.workspace, data.heroes) : new Set<string>(), [data]);
  const issues = useMemo(() => data ? mediaDiagnostics(data.workspace, data.heroes, data.gallery) : [], [data]);
  const actives = useMemo(() => data ? activeVariants(data.workspace) : [], [data]);
  const colorGroups = useMemo(() => colorMediaGroups(actives), [actives]);
  const album = useMemo(() => data && activeView === "hero"
    ? heroAlbum(colorGroups, data.heroes)
    : heroAlbum([], []), [colorGroups, data, activeView]);
  const requestedHeroId = searchParams.get("hero_version_id") || null;
  const versions = data?.heroes ?? [];
  const working = versions.filter(v=>v.status!=="archived");
  const archive = versions.filter(v=>v.status==="archived").sort((a,b)=>Date.parse(b.updated_at)-Date.parse(a.updated_at));
  const selectedHeroId = requestedHeroId ?? (working.some(v=>v.hero_version_id===heroChoice) ? heroChoice : chooseHero(working));
  const selectedVersion = versions.find(v=>v.hero_version_id===selectedHeroId) ?? null;
  const viewingArchive = selectedVersion?.status==="archived";
  const hasAlbum = album.summaries.size > 1;
  const showAlbum = hasAlbum && !requestedHeroId && !requestedVariantId;
  const visibleVersions = viewingArchive ? archive : [...working].sort((a,b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
  const evidence = useMemo(() => {
    const index = heroUsage.index;
    return new Map(index ? (data?.heroes ?? []).filter(v=>v.status==="ready")
      .map(v => [v.hero_version_id, versionEvidence(index, v.hero_version_id)]) : []);
  },[data,heroUsage.index]);
  const shopCount = (id:string) => new Set(evidence.get(id)?.verified.map(r=>r.channel_account_key)).size;
  const selectedEvidence = selectedHeroId ? evidence.get(selectedHeroId) : undefined;
  const targetVariantId = requestedVariantId ?? lastVariantId;
  const selectedVariantRecord = targetVariantId === null ? actives[0] ?? null
    : actives.find((entry) => entry.variant.variant_id === targetVariantId) ?? null;
  const selectedVariantId = selectedVariantRecord?.variant.variant_id ?? null;
  const selectedStyleId = selectedVariantRecord?.style.style_id ?? null;
  const missingSelection = Boolean(targetVariantId && data && !selectedVariantRecord);
  useEffect(() => {
    if (activeView !== "detail" || !selectedVariantId) return;
    // Remember valid deep links as well as clicks for return from sibling pages.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setLastVariantId(selectedVariantId);
    if (actor) {
      try { sessionStorage.setItem(selectionKey(actor, productKey), selectedVariantId); }
      catch { /* URL still preserves selection when browser storage is unavailable. */ }
    }
  }, [activeView, actor, productKey, selectedVariantId]);
  const selectVariant = (id: string) => {
    const next = new URLSearchParams(searchParams);
    next.set("variant_id", id);
    setSearchParams(next, { replace: true, preventScrollReset: true });
  };
  useEffect(() => {
    if (activeView !== "hero" || showAlbum || !selectedVersion || !actor) return;
    if (selectedVersion.status !== "archived") try { sessionStorage.setItem(selectionKey(actor, productKey, "hero"), selectedVersion.hero_version_id); } catch { /* Optional preference. */ }
    const button = document.querySelector<HTMLElement>('.pm-hero-select[aria-pressed="true"]');
    const list = button?.closest<HTMLElement>(".pm-hero-list");
    const card = button?.closest<HTMLElement>(".pm-hero-card");
    if (list && card && list.scrollWidth > list.clientWidth) list.scrollLeft = Math.max(0, card.offsetLeft - list.offsetLeft - (list.clientWidth - card.offsetWidth) / 2);
  }, [activeView, selectedVersion, actor, productKey, showAlbum]);
  const selectHero = (id: string | null, focusId: string | null = requestedVariantId) => {
    if (uploading) return;
    setTransfers({});
    setSelectedHeroId(id);
    setCreating(false);
    const next = new URLSearchParams(searchParams);
    if(id) next.set("hero_version_id", id); else next.delete("hero_version_id");
    if(focusId) next.set("variant_id",focusId); else next.delete("variant_id");
    setSearchParams(next, { replace: true, preventScrollReset: true });
  };
  const detailList = selectedVariantRecord?.variant.detail_media ?? [];
  const selectedMembers = colorGroups.find(group => group.id === selectedVariantRecord?.variant.media_group_id)?.members ?? [];
  const detailConflict = new Set(selectedMembers.map(row => JSON.stringify(row.variant.detail_media.map(ref => ref.sha256)))).size > 1;
  const detailEditable = canWrite && !detailConflict && Boolean(selectedVariantRecord?.variant.media_group_id);
  const viewerRole = roleMeta()?.toUpperCase() === "VIEWER" || !canWriteRole(roleMeta());

  const detailBody = (action: string, fields: Record<string, unknown>) => {
    if (!data) return;
    void runWrite(api.detail, action, { action, source_revision_id: data.workspace.revision_id, source_revision_number: data.workspace.revision_number, ...fields }, "detail");
  };
  const askConfirmation = (details: Omit<Confirmation, "onConfirm">, onConfirm: () => void) => {
    confirmationFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setConfirmation({ ...details, onConfirm });
  };
  const acceptConfirmation = () => {
    if (!confirmation) return;
    const action = confirmation.onConfirm;
    setConfirmation(null);
    action();
  };
  const openEdition = (id: string) => {
    selectHero(id,null);
    document.querySelector(".pm-versions")?.scrollIntoView?.({block:"start"});
  };
  const cloneEdition = (source: HeroVersion, focusId?: string) => {
    void runWrite(api.hero, "clone_draft", {
      action:"clone_draft", source_version_id:source.hero_version_id,
      version_name:cloneHeroName(source.version_name, versions),
    }, "hero", focusId);
  };
  const albumProps = { album, imageUrl, usage:heroUsage, onVersion:openEdition, onClone:canWrite ? cloneEdition : undefined };
  const heroAction = (action: string, fields: Record<string, unknown>) => { void runWrite(api.hero, action, { action, ...fields }, "hero"); };

  const startUploadPicker = () => fileInputRef.current?.click();
  const onHeroCreate = () => {
    const invalid = validateHeroName(heroName);
    if (invalid) {
      setHeroNameCreateError(invalid);
      setError("新草稿名称无效，请按字段提示修正。");
      heroNameCreateRef.current?.focus();
      return;
    }
    setHeroNameCreateError("");
    if (copyFrom && !album.summaries.has(copyFrom)) {
      setHeroNameCreateError("所选定稿已变化，请重新选择来源。");
      return;
    }
    if (copyFrom) heroAction("clone_draft", { source_version_id:copyFrom, version_name:heroName });
    else heroAction("create_draft", { version_name: heroName });
  };
  const saveDetailOrder = (ordered: string[]) => {
    if (!selectedVariantRecord?.variant.media_group_id) { setError("请刷新页面取得款色图片信息。"); return; }
    detailBody("set_shared_ordered", { media_group_id: selectedVariantRecord.variant.media_group_id, sha256s: ordered });
  };
  const addExistingDetail = (sha: string) => { if (detailList.some((item) => item.sha256 === sha)) { setError("该图片已在当前变体详情图列表中。"); return; } saveDetailOrder([...detailList.map((item) => item.sha256), sha]); };
  const addDetailFiles = (event: ChangeEvent<HTMLInputElement>) => {
    const files = event.target.files; event.target.value = "";
    void uploadMany(files, async (sha) => {
      if (!selectedVariantRecord) throw new Error("当前变体已切换，图片只加入素材库，未绑定到其他变体。");
      const latest = latestDataRef.current?.workspace.styles.flatMap((styleItem) => styleItem.variants).find((item) => item.variant_id === selectedVariantRecord.variant.variant_id);
      if (!latest) throw new Error("目标变体已变化，图片只加入素材库，未绑定。");
      if (latest.detail_media.some((item) => item.sha256 === sha)) return;
      const latestData = latestDataRef.current;
      if (!latestData) throw new Error("媒体工作区已失效；图片只加入素材库，未绑定。");
      if (!await runWrite(api.detail, "set_shared_ordered", { action: "set_shared_ordered", source_revision_id: latestData.workspace.revision_id, source_revision_number: latestData.workspace.revision_number, media_group_id: selectedVariantRecord.variant.media_group_id, sha256s: [...latest.detail_media.map((item) => item.sha256), sha] }, "detail")) throw new Error("图片已上传，但详情图保存未确认，请核对页面状态。");
    });
  };
  const replaceDetail = async (index: number, event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]; event.target.value = ""; if (!file || !selectedVariantRecord || !data) return;
    const targetId = selectedVariantRecord.variant.media_group_id; const revisionId = data.workspace.revision_id; const revisionNumber = data.workspace.revision_number;
    try { const sha = await uploadFile(file); await runWrite(api.detail, "set_shared_ordered", { action: "set_shared_ordered", source_revision_id: revisionId, source_revision_number: revisionNumber, media_group_id: targetId, sha256s: detailList.map((ref, at) => at === index ? sha : ref.sha256) }, "detail"); }
    catch (cause) { setError(`已先尝试上传；替换第 ${index + 1} 张详情图失败：${errorMessage(cause)}`); }
  };
  const removeDetail = (index: number) => {
    if (!selectedVariantRecord || !data) return;
    const target = detailList[index]; if (!target) return;
    askConfirmation({ title: "移除这张详情图绑定？", description: `只移除第 ${index + 1}/${detailList.length} 个位置（${target.filename || target.sha256.slice(0, 12)}）。素材库文件和同 SHA 的其他位置都保留。`, confirmLabel: "移除绑定", tone: "danger" }, () => {
      saveDetailOrder(detailList.filter((_, at) => at !== index).map((item) => item.sha256));
    });
  };
  const moveDetail = (from: number, to: number) => {
    if (!selectedVariantRecord || !data || from < 0 || from >= detailList.length || to < 0 || to >= detailList.length || from === to) return;
    const ordered = detailList.map(item => item.sha256);
    ordered.splice(to, 0, ordered.splice(from, 1)[0]!);
    saveDetailOrder(ordered);
  };

  return <main id="main" tabIndex={-1} className={embedded && activeView==="hero" ? "pm-page ha-page" : "pm-page"} aria-busy={loading || busy}>
    <ProductBackLink productKey={productKey} />
    {embedded && activeView==="hero" ? <h1 className="pm-visually-hidden">主图版本</h1> : <header className="pm-page-head"><div><h1>{embedded ? ({ gallery: "素材库", hero: "主图版本", detail: "详情图", diagnostics: "媒体诊断" }[activeView]) : data?.workspace.product_name || "图片与主图版本"}</h1><details className="pm-record"><summary>读取记录</summary><p>版本 {data?.workspace.revision_number ?? "—"} · {data?.gallery.length ?? 0} 张素材</p><p>最近成功读取时间：{lastObservedAt}</p></details></div><button type="button" className="pm-button" disabled={loading || busy} onClick={() => { void load(); if (activeView === "hero") heroUsage.retry(); }}>刷新状态</button></header>}
    {!embedded && <nav className="pm-tabs" aria-label="图片页面">
      <Link to={`/products/${encodeURIComponent(productKey)}/gallery`} aria-current={activeView === "gallery" ? "page" : undefined}>素材库</Link>
      <Link to={`/products/${encodeURIComponent(productKey)}/hero`} aria-current={activeView === "hero" ? "page" : undefined}>主图版本</Link>
      <Link to={`/products/${encodeURIComponent(productKey)}/detail-media`} aria-current={activeView === "detail" ? "page" : undefined}>详情图</Link>
      <Link to={`/products/${encodeURIComponent(productKey)}/media/diagnostics`} aria-current={activeView === "diagnostics" ? "page" : undefined}>媒体诊断</Link>
    </nav>}
    {viewerRole && <p className="pm-readonly">只读查看：可预览素材和版本，不能上传或修改图片。</p>}
    {!actor && <p className="pm-alert pm-alert-warning" role="status">操作者身份无法验证；可只读查看，写操作不可用。</p>}
    {error && <div className="pm-alert pm-alert-error" role="alert"><span>{error}</span><button type="button" onClick={() => setError("")}>关闭</button></div>}
    {notice && <p className="pm-notice" role="status">{notice}</p>}
    {pending.invalid && <p className="pm-alert pm-alert-error" role="alert">恢复记录无法核验。为避免重复写入，上传和编辑入口已停用；请保留浏览器会话并联系管理员核对。</p>}
    {pending.upload && !busy && <section className="pm-pending"><div><strong>上传结果待核对</strong><p>请重新选择原文件。只有文件名、大小和 SHA-256 都匹配时，才会使用同一上传幂等键恢复。</p></div><button type="button" disabled={!canWriteRole(roleMeta())} onClick={startUploadPicker}>选择原文件恢复上传</button><input ref={fileInputRef} className="pm-visually-hidden" type="file" accept="image/jpeg,image/png,image/webp" aria-label="选择原文件以恢复上传" onChange={(event) => void retryUpload(event)} /></section>}
    {pending.write && !busy && <section className="pm-pending"><div><strong>写入结果未知</strong><p>请求正文和幂等键已冻结；重试只会发送原请求。重试后请刷新核对服务端结果。</p></div><button type="button" disabled={!canWriteRole(roleMeta())} onClick={retryWrite}>重试原请求</button></section>}
    {uploadResults.length > 0 && <section className="pm-upload-results" aria-label="逐文件上传结果"><h2>上传结果</h2><ul>{uploadResults.map((item, index) => <li key={`${item.name}-${index}`} className={item.ok ? "is-ok" : "is-error"}><strong>{item.name}</strong><span>{item.message}</span></li>)}</ul></section>}
    {loading && !data && <p className="pm-empty">正在读取素材库、工作区和主图版本…</p>}
    {!loading && !data && <button type="button" className="pm-button pm-primary" onClick={() => void load()}>重新读取媒体资料</button>}
    {data && activeView === "gallery" && <section className="pm-panel"><div className="pm-panel-head"><div>{!embedded && <h2>素材库</h2>}<p>{data.gallery.length} 张 · 已使用 {data.gallery.filter((item) => used.has(item.sha256)).length} · 未使用 {data.gallery.filter((item) => !used.has(item.sha256)).length}</p></div>{canWrite && <><input className="pm-visually-hidden" id="pm-gallery-upload" type="file" multiple accept="image/jpeg,image/png,image/webp" onChange={(event) => { void uploadMany(event.target.files); event.target.value = ""; }} /><label className="pm-button pm-primary" htmlFor="pm-gallery-upload">上传图片</label></>}</div><label className="pm-filter">用途筛选<select value={filter} onChange={(event) => setFilter(event.target.value as typeof filter)}><option value="all">全部图片</option><option value="used">仅已使用</option><option value="unused">仅未使用</option></select></label>
      {(data.gallery.length === 0 || data.gallery.filter((asset) => filter === "all" || (filter === "used") === used.has(asset.sha256)).length === 0) ? <p className="pm-empty">{data.gallery.length === 0 ? "素材库为空。选择图片后按单文件上传，可查看每个文件的处理结果。" : "没有符合筛选的图片。"}</p> : <div className="pm-gallery-grid">{data.gallery.filter((asset) => filter === "all" || (filter === "used") === used.has(asset.sha256)).map((asset) => <figure key={asset.sha256} className="pm-asset"><button type="button" className="pm-thumb" aria-label={`预览大图：${asset.basename}`} onClick={() => openPreview(asset.sha256, asset.basename)}><img loading="lazy" src={`${imageUrl(asset.sha256)}?rendition=thumbnail`} alt={asset.basename} /></button><figcaption><strong>{asset.basename}</strong><AssetUsage asset={asset} workspace={data.workspace} versions={data.heroes} productKey={productKey} /></figcaption></figure>)}</div>}</section>}
    {data && activeView === "hero" && <section className="pm-panel pm-versions">
      <div className="pm-panel-head"><h2 className={embedded?"pm-visually-hidden":undefined}>{embedded?"版本列表":"主图版本"}</h2>
        <div className="pm-switch" role="group" aria-label="版本范围">
          {hasAlbum && <button type="button" aria-pressed={showAlbum} disabled={busy} onClick={()=>selectHero(null,null)}>款式总览 <b>{album.rows.length}</b></button>}
          <button type="button" aria-pressed={!viewingArchive&&!showAlbum} disabled={busy}
            onClick={()=>{if(viewingArchive || showAlbum) selectHero(viewingArchive ? chooseHero(working) : selectedHeroId, null);}}>
            {hasAlbum?"版本管理":"工作区"} <b>{working.length}</b>
            {hasAlbum && working.some(v=>v.status==="draft") && <small className="ha-draft-note">有草稿</small>}
          </button>
          {!!archive.length && <button type="button" aria-pressed={viewingArchive} disabled={busy} onClick={()=>{if(!viewingArchive)selectHero(archive[0]!.hero_version_id,null);}}>已归档 <b>{archive.length}</b></button>}
        </div>
        {embedded && <div className="ha-actions">
          <details className="pm-record"><summary>读取记录</summary><p>版本 {data?.workspace.revision_number ?? "—"} · {data?.gallery.length ?? 0} 张素材</p><p>最近成功读取时间：{lastObservedAt}</p></details>
          <button type="button" className="pm-button" disabled={loading || busy} onClick={() => { void load(); if (activeView === "hero") heroUsage.retry(); }}>刷新状态</button>
          {canWrite && !viewingArchive && <button type="button" className="pm-primary" aria-expanded={creating} onClick={()=>{
            if (!creating) {
              setCopyFrom(album.latest?.hero_version_id ?? "");
              setHeroNameCreateError("");
            }
            setCreating(!creating);
          }}>{creating?"取消新建":"＋ 新建主图版本"}</button>}
        </div>}
      </div>
      {viewingArchive && <p className="pm-archive-note"><strong>归档区 · 只读</strong>归档不会撤下店铺图片。需要修改时，可复制为新草稿。</p>}
      {canWrite && !viewingArchive && (!embedded || creating) && <div className="pm-create-disclosure"><form className="pm-create-hero" noValidate onSubmit={(event) => { event.preventDefault(); onHeroCreate(); }}>
        {album.latest && <label>沿用主图
          <select value={copyFrom} onChange={e=>setCopyFrom(e.target.value)}>
            <option value="">从空白开始</option>
            {visibleVersions.filter(v=>v.status==="ready").map(v=><option key={v.hero_version_id} value={v.hero_version_id}>
              {v.version_name} · {album.summaries.get(v.hero_version_id)?.total} 款
            </option>)}
          </select>
        </label>}
        <label>新草稿名称<input ref={heroNameCreateRef} required value={heroName} maxLength={120} onChange={(event) => { setHeroName(event.target.value); setHeroNameCreateError(""); setError(""); }} placeholder="夏季新增款" aria-invalid={Boolean(heroNameCreateError)} aria-describedby={`pm-hero-name-hint${heroNameCreateError ? " pm-hero-name-error" : ""}`} /></label><button className="pm-button pm-primary" type="submit" disabled={busy}>{copyFrom?"沿用并创建草稿":"创建空白草稿"}</button>
        <small id="pm-hero-name-hint">名称限 1–60 个字母、汉字、数字、短横线或下划线，不含空格。</small>{heroNameCreateError && <small id="pm-hero-name-error" className="pm-field-error">{heroNameCreateError}</small>}</form></div>}
      {showAlbum ? <HeroAlbum {...albumProps}/> : <div className="pm-hero-layout" data-archive={viewingArchive}>
        <div className="pm-hero-list" aria-label="主图版本列表">
          {visibleVersions.map(hero=>{
            const bindings=new Map(hero.bindings.map(b=>[b.variant_id,b.sha256]));
            const bound=actives.filter(row=>bindings.has(row.variant.variant_id)).length;
            const summary=album.summaries.get(hero.hero_version_id);
            const draftFocus=hero.status==="draft" && selectedHeroId===hero.hero_version_id && requestedVariantId
              ? bindings.get(requestedVariantId) : undefined;
            const thumbnail=draftFocus ?? summary?.cover ?? hero.bindings[0]?.sha256;
            const count=hero.status==="ready"?shopCount(hero.hero_version_id):undefined;
            return <article key={hero.hero_version_id} className="pm-hero-card">
              <button type="button" className="pm-hero-select" disabled={busy} aria-pressed={selectedHeroId===hero.hero_version_id} onClick={()=>selectHero(hero.hero_version_id,null)}>
                {thumbnail?<img className="pm-version-thumbnail" src={imageUrl(thumbnail)+"?rendition=thumbnail"} alt="" loading="lazy"/>:<span className="pm-no-preview">待配图</span>}
                <span className="pm-version-info" title={`已配图 ${bound}/${actives.length} 个规格 · 更新 ${new Date(hero.updated_at).toLocaleString("zh-CN")}`}><strong>{hero.version_name||"未命名版本"}</strong>
                  <span className={"pm-phase pm-phase-"+hero.status}>{viewingArchive?"已归档":hero.status==="ready"?"已定稿":hero.status==="draft"?"草稿":"状态待核对"}</span>
                  {hasAlbum && summary && <span>{summary.counts.map(([label,n])=>label+" "+n).join(" · ") || "无在用款式"}</span>}
                  <span>{viewingArchive?<time dateTime={hero.updated_at}>更新 {new Date(hero.updated_at).toLocaleDateString("zh-CN")}</time>
                    :count ? count+" 家已核验" : hasAlbum && summary ? "共 "+summary.total+" 款" : "已配图 "+bound+"/"+actives.length+" 个规格"}</span>
                </span>
              </button>
            </article>;
          })}
        </div>
        <div className="pm-hero-editor" key={selectedHeroId}>{!selectedVersion ? <p className="pm-empty">{!working.length&&!requestedHeroId?(archive.length?"工作区没有版本，可从已归档中复制主图。":"尚无主图版本。"):"请选择主图版本；此前选择的版本可能已不存在。"}</p> : <><div className="pm-editor-title"><strong>{selectedVersion.version_name}</strong><span className={`pm-status pm-status-${selectedVersion.status}`}>{selectedVersion.status === "ready" ? "已定稿" : selectedVersion.status === "draft" ? "编辑中" : selectedVersion.status === "archived" ? "已归档（只读）" : selectedVersion.status}</span></div><div className="pm-hero-tools">{uploading && <span className="pm-queue-status" role="status">正在处理 {outstanding} 张主图，可继续为其他款色选图</span>}{canWrite && (<div className="pm-actions">{selectedVersion.status === "draft" && <><button type="button" onClick={() => { setSelectedHeroId(selectedVersion.hero_version_id); setRenaming(true); setHeroName(selectedVersion.version_name); }}>重命名</button><button type="button" className="pm-primary" disabled={busy || selectedVersion.bindings.filter(binding => actives.some(row => row.variant.variant_id === binding.variant_id)).length < actives.length} title={selectedVersion.bindings.filter(binding => actives.some(row => row.variant.variant_id === binding.variant_id)).length < actives.length ? "为所有启用规格配置图片后可定稿" : ""} onClick={() => askConfirmation({ title: "定稿当前主图？", description: "定稿后保留此版本；后续修改会创建副本。本操作不会更新店铺图片。", confirmLabel: "定稿主图", tone: "primary" }, () => heroAction("promote", { hero_version_id: selectedVersion.hero_version_id }))}>定稿主图</button><details className="pm-more"><summary>更多操作</summary><button type="button" onClick={() => askConfirmation({ title: `删除草稿「${selectedVersion.version_name}」？`, description: "此草稿将被删除且不能恢复；素材文件、其他主图版本和变体绑定不会一并删除。", confirmLabel: "删除草稿", tone: "danger" }, () => heroAction("delete_draft", { hero_version_id: selectedVersion.hero_version_id }))}>删除草稿</button></details></>}{selectedVersion.status === "ready" && <><button type="button" className="pm-primary" onClick={() => cloneEdition(selectedVersion)}>修改主图</button><details className="pm-more"><summary>更多操作</summary><button type="button" onClick={() => askConfirmation({ title: `归档版本「${selectedVersion.version_name}」？`, description: "归档会保留历史记录和素材，不会撤下或更换店铺图片。"+(shopCount(selectedVersion.hero_version_id)?"最近核验仍有 "+shopCount(selectedVersion.hero_version_id)+" 家店铺使用此版本。":""), confirmLabel: "归档版本", tone: "danger" }, () => heroAction("archive", { hero_version_id: selectedVersion.hero_version_id }))}>归档版本</button></details></>}{selectedVersion.status === "archived" && <button type="button" className="pm-primary" onClick={() => cloneEdition(selectedVersion)}>创建修改副本</button>}</div>)}{selectedVersion.status === "ready" && ["publisher", "admin"].includes((roleMeta() ?? "").toLowerCase()) && <HeroShopUpdateControl key={selectedVersion.hero_version_id} productKey={productKey} heroId={selectedVersion.hero_version_id} versionName={selectedVersion.version_name} records={heroUsage.index?.hero_updates} onUpdated={heroUsage.retry} />}</div>{requestedVariantId && (selectedVersion.status!=="draft" || !selectedVariantRecord) && <p className="pm-target-context">{selectedVariantRecord ? `当前规格：${selectedVariantRecord.style.name} · ${selectedVariantRecord.variant.name || selectedVariantRecord.variant.variant_key}` : "原规格已停用或不存在，请核对当前商品。"}</p>}
          {selectedVersion.status!=="draft" && (hasAlbum && !viewingArchive
            ? <details className="ha-disclosure">
              <summary>店铺使用记录
                {heroUsage.error ? " · "+heroUsage.error : !!selectedEvidence?.uncertain.length && " · "+selectedEvidence.uncertain.length+" 条待核对"}
              </summary>
              <HeroShopUsage heroId={selectedVersion.hero_version_id} usage={heroUsage} />
            </details>
            : <HeroShopUsage archived={viewingArchive} heroId={selectedVersion.hero_version_id} usage={heroUsage} />)}
          {hasAlbum && selectedVersion.status==="ready" ? <HeroAlbum {...albumProps} version={selectedVersion}/>
            : selectedVersion.status !== "draft" ? <HeroImageGroups version={selectedVersion} actives={actives} imageUrl={imageUrl} onPreview={openPreview} />
            : <>{actor && !viewerRole && <label className="pm-optimize" title="适用的大图会压缩为 JPEG，取消勾选可上传原图"><input type="checkbox" checked={optimize} onChange={event => setOptimize(event.target.checked)} />压缩大图上传（保留尺寸）</label>}
            <DraftStyles album={album} version={selectedVersion} target={requestedVariantId} clearTarget={()=>selectHero(selectedHeroId,null)}>
            {({ number, title, variant, members }) => {
              const group = variant.media_group_id;
              const tracked = group ? transfers[group] : undefined;
              const bound = selectedVersion.bindings.find(item => item.variant_id === variant.variant_id);
              const asset = bound ? assetsBySha.get(bound.sha256) : undefined;
              const previousImages = [...new Set(members.map(row => selectedVersion.bindings.find(item => item.variant_id === row.variant.variant_id)?.sha256 ?? ""))];
              const transfer = tracked?.heroId === selectedVersion.hero_version_id
                && (!tracked.sha || (tracked.sha === asset?.sha256 && previousImages.length === 1)) ? tracked : undefined;
              const inFlight = transfer && !transfer.error && !transfer.sha;
              const sizes = members.map(row => row.variant.dimensions.size).filter(size=>size && size!=="one_size");
              return <article className={`pm-binding-row${requestedVariantId === variant.variant_id ? " is-target" : ""}`} key={variant.variant_id}>
                <div>
                  <strong>{number} · {title}</strong>
                  <span>{sizes.join(" / ") || variant.internal_sku || variant.variant_key}</span>
                  {previousImages.length > 1 && <div role="status"><strong>旧尺码主图不同，请选择共用主图</strong><div className="pm-choice-grid">{previousImages.filter(Boolean).map(sha => <button key={sha} type="button" disabled={!canWrite} onClick={() => askConfirmation({ title: "使用这张共用主图？", description: "该颜色所有尺码将使用这张主图。旧版本仍保留。", confirmLabel: "使用这张图片", tone: "primary" }, () => heroAction("set_group_binding", { hero_version_id: selectedVersion.hero_version_id, media_group_id: variant.media_group_id, sha256: sha }))}><img src={`${imageUrl(sha)}?rendition=thumbnail`} alt="旧尺码主图" /></button>)}</div></div>}
                  {inFlight && transfer.preview
                    ? <div className="pm-thumb pm-binding-thumb pm-local"><LocalThumb file={transfer.preview} alt="所选主图预览" /></div>
                    : asset && previousImages.length === 1
                      ? <button className="pm-thumb pm-binding-thumb" type="button" onClick={() => openPreview(asset.sha256, `${selectedVersion.version_name} · ${variant.variant_key}`)}>
                        {transfer?.sha && transfer.preview
                          ? <LocalThumb file={transfer.preview} alt={`${variant.variant_key} 主图绑定`} />
                          : <img src={`${imageUrl(asset.sha256)}?rendition=thumbnail`} alt={`${variant.variant_key} 主图绑定`} />}
                      </button>
                      : <span className="pm-unbound">尚未配图 · 配置后可定稿</span>}
                </div>
                <div className="pm-bind-tools">
                  {transfer && <HeroTransfer transfer={transfer} cancel={() => {
                    const index = queue.current.findIndex(j => j.group === group);
                    if (!group || index < 1) return;
                    queue.current.splice(index,1);
                    setTransfers(all => { const next = {...all}; delete next[group]; return next; });
                  }}/>}
                  {canWrite && <DraftPicker>{()=>data.gallery.map((item) => <button key={item.sha256} className={`pm-choice${bound?.sha256 === item.sha256 ? " is-selected" : ""}`} type="button" aria-label={`绑定：${item.basename}`} onClick={() => heroAction("set_group_binding", { hero_version_id: selectedVersion.hero_version_id, media_group_id: variant.media_group_id, sha256: item.sha256 })}><img src={`${imageUrl(item.sha256)}?rendition=thumbnail`} alt="" /><span>{item.basename}</span></button>)}</DraftPicker>}
                  {group && !inFlight && (canWrite || uploading) && <label className="pm-button pm-upload">上传并绑定<input className="pm-visually-hidden" type="file" accept="image/jpeg,image/png,image/webp" disabled={loading} onChange={(event) => {
                    const file = event.target.files?.[0];
                    event.target.value = "";
                    if (file) void enqueueHero({file, heroId:selectedVersion.hero_version_id, group,
                      variants:members.map(m => m.variant.variant_id), optimize});
                  }}/></label>}
                  {bound && canWrite && <button type="button" onClick={() => heroAction("remove_group_binding", { hero_version_id: selectedVersion.hero_version_id, media_group_id: variant.media_group_id })}>移除绑定</button>}
                </div>
              </article>;
            }}</DraftStyles></>}
        </>}</div>
      </div>}
    </section>}
    {renaming && <div className="pm-modal-backdrop" role="presentation"><form className="pm-modal" aria-labelledby="pm-rename-title" onSubmit={(event) => { event.preventDefault(); const invalid = validateHeroName(heroName); if (invalid) { setError(invalid); return; } if (selectedVersion) heroAction("rename_draft", { hero_version_id: selectedVersion.hero_version_id, version_name: heroName }); setRenaming(false); }}><h2 id="pm-rename-title">重命名主图草稿</h2><label>版本名称<input autoFocus value={heroName} maxLength={120} onChange={(event) => setHeroName(event.target.value)} /></label><footer><button type="button" onClick={() => setRenaming(false)}>取消</button><button className="pm-primary" type="submit">保存名称</button></footer></form></div>}
    {data && activeView === "detail" && <section className="pm-panel">{!embedded && <div className="pm-panel-head"><h2>详情图</h2></div>}
      {missingSelection && <p className="pm-alert pm-alert-warning" role="status">之前选择的规格已不存在或已停用，请重新选择。</p>}
      <div className="pm-detail-pickers"><label>款式<select value={selectedStyleId ?? ""} onChange={(event) => { const nextStyle = event.target.value; const first = actives.find((entry) => entry.style.style_id === nextStyle); selectVariant(first?.variant.variant_id ?? ""); }}><option value="">选择款式</option>{data.workspace.styles.filter((styleItem) => styleItem.status === "active" && styleItem.variants.some((item) => item.status === "active")).map((styleItem) => <option key={styleItem.style_id} value={styleItem.style_id}>{styleItem.name}（{styleItem.variants.filter((item) => item.status === "active").length} 个规格）</option>)}</select></label><div role="group" aria-label="颜色选择"><span>颜色</span>{colorGroups.filter((entry) => entry.style.style_id === selectedStyleId).map(({ variant, members }) => <button key={variant.variant_id} type="button" className={selectedVariantRecord?.variant.media_group_id === variant.media_group_id ? "is-selected" : ""} aria-pressed={selectedVariantRecord?.variant.media_group_id === variant.media_group_id} onClick={() => selectVariant(variant.variant_id)}>{variant.dimensions.color ?? variant.name ?? variant.variant_key}<small>{members.map(row => row.variant.dimensions.size).filter(Boolean).join(" / ")}</small></button>)}</div></div>
      {detailConflict && <section role="status" className="pm-record"><strong>旧尺码图片不同，请选择要共用的一套</strong>{selectedMembers.map(({ variant }) => <article key={variant.variant_id}><span>{variant.dimensions.size ?? variant.name ?? variant.variant_key}</span><div className="pm-choice-grid">{variant.detail_media.map((ref, index) => <img key={`${ref.sha256}:${index}`} src={`${imageUrl(ref.sha256)}?rendition=thumbnail`} alt={`详情图 ${index + 1}`} />)}</div><button type="button" disabled={!canWrite} onClick={() => askConfirmation({ title: "将这套详情图设为该颜色共用图片？", description: "该颜色所有尺码将引用这一套图片，旧版本仍保留。", confirmLabel: "使用这套图片", tone: "primary" }, () => saveDetailOrder(variant.detail_media.map(ref => ref.sha256)))}>使用这套图片</button></article>)}</section>}<div className="pm-detail-actions"><label className="pm-button pm-primary">添加图片<input className="pm-visually-hidden" type="file" multiple accept="image/jpeg,image/png,image/webp" disabled={!detailEditable} onChange={addDetailFiles} /></label></div>
      {!selectedVariantRecord ? <p className="pm-empty">当前没有可编辑的活动变体。</p> : detailList.length === 0 ? <p className="pm-empty">该变体暂无详情图，可上传或从素材库添加。</p> : <div className="pm-detail-list" aria-label={`${selectedVariantRecord.variant.variant_key} 当前详情图`} onDragOver={(event) => event.preventDefault()}>{detailList.map((ref, index) => { const asset = assetsBySha.get(ref.sha256); return <DetailCard key={`${index}:${ref.sha256}`} index={index} total={detailList.length} sha={ref.sha256} label={asset?.basename ?? ref.filename ?? `媒体 ${ref.sha256.slice(0, 10)}…`} src={imageUrl(ref.sha256)} canWrite={detailEditable} onPreview={() => openPreview(ref.sha256, asset?.basename ?? `详情图 ${index + 1}`)} onMove={(to) => moveDetail(index, to)} onRemove={() => removeDetail(index)} onReplace={(event) => replaceDetail(index, event)} />; })}</div>}
      {detailEditable && selectedVariantRecord && <details className="pm-gallery-picker"><summary>从素材库添加已有图片</summary><div className="pm-choice-grid">{data.gallery.map((asset) => <button key={asset.sha256} type="button" disabled={detailList.some((item) => item.sha256 === asset.sha256)} onClick={() => addExistingDetail(asset.sha256)}><img src={`${imageUrl(asset.sha256)}?rendition=thumbnail`} alt="" /><span>{asset.basename}</span><small>{detailList.some((item) => item.sha256 === asset.sha256) ? "已在当前列表" : "添加到末尾"}</small></button>)}</div></details>}
    </section>}
    {data && (!embedded || activeView === "diagnostics") && <section id="diagnostics" className="pm-diagnostics" aria-labelledby="pm-diagnostics-title"><header><div><p className="pm-eyebrow">只读检查</p><h2 id="pm-diagnostics-title">媒体诊断</h2></div><button type="button" onClick={() => void load()} disabled={loading || busy}>重新检查</button></header><p>{issues.length ? `发现 ${issues.length} 项媒体就绪问题 · 检查时间 ${new Date().toLocaleString("zh-CN")}` : `图片齐全：${actives.length} 个启用规格均有已定稿主图和详情图。`}</p>{issues.map((issue) => <article key={issue.key} className={`pm-issue severity-${issue.severity}`}><span>{issue.severity}优先</span><strong>{issue.impact}</strong><p>{issue.fact}</p><p>建议：{issue.suggestion}</p><Link to={`/products/${encodeURIComponent(productKey)}/${issue.view === "detail" ? "detail-media" : issue.view}?variant_id=${encodeURIComponent(issue.variantId)}`}>前往{issue.view === "hero" ? "主图版本" : issue.view === "detail" ? "详情图" : "素材库"}</Link></article>)}</section>}
    {blocker.state === "blocked" && <div className="pm-confirm-backdrop" role="presentation"><section ref={leaveDialogRef} className="pm-confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="pm-leave-title" aria-describedby="pm-leave-description"><p className="pm-eyebrow">操作仍在进行</p><h2 id="pm-leave-title">确定离开媒体工作区？</h2><p id="pm-leave-description">{uploading && "离开会取消还未发送的图片。"}当前上传或写入尚未确认完成。继续留在此页可等待结果；离开后，原请求会保留，可返回此商品核对或恢复，不会自动重发。</p><footer><button ref={leaveStayRef} type="button" onClick={() => blocker.reset()}>继续留在页面</button><button type="button" className="pm-primary" onClick={() => blocker.proceed()}>离开媒体工作区</button></footer></section></div>}
    {confirmation && <div className="pm-confirm-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setConfirmation(null); }}><section ref={confirmationRef} className="pm-confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="pm-confirm-title" aria-describedby="pm-confirm-description"><p className="pm-eyebrow">请核对操作影响</p><h2 id="pm-confirm-title">{confirmation.title}</h2><p id="pm-confirm-description">{confirmation.description}</p><footer><button ref={confirmationCancelRef} type="button" onClick={() => setConfirmation(null)}>取消</button><button type="button" className={confirmation.tone === "danger" ? "pm-danger" : "pm-primary"} onClick={acceptConfirmation}>{confirmation.confirmLabel}</button></footer></section></div>}
    {preview && <div className="pm-preview-backdrop" role="presentation" onClick={(event) => { if (event.target === event.currentTarget) setPreview(null); }}><section className="pm-preview" role="dialog" aria-modal="true" aria-label="素材大图预览"><header><strong>{preview.title}</strong><button ref={previewCloseRef} type="button" onClick={() => setPreview(null)} aria-label="关闭大图预览">关闭</button></header><img src={imageUrl(preview.sha)} alt={preview.alt} /><p>{preview.sha}</p></section></div>}
  </main>;
}

function validateHeroName(name: string) {
  const length = Array.from(name).length;
  return length >= 1 && length <= 60 && /^[\p{L}\p{Nd}_-]+$/u.test(name)
    ? null
    : "名称须为 1–60 个字母、数字、短横线或下划线，不能包含空格。";
}

function DraftPicker({children}: {children:()=>React.ReactNode}) {
  const [open,setOpen] = useState(false);
  return <details open={open}>
    <summary onClick={event=>{event.preventDefault();setOpen(!open);}}>从素材库选择</summary>
    {open && <div className="pm-choice-grid">{children()}</div>}
  </details>;
}

function cloneHeroName(name: string, versions: HeroVersion[]) {
  const taken = new Set(versions.map(v=>v.version_name));
  const base = Array.from(name.replace(/-副本[0-9]*$/, "").replace(/[^\p{L}\p{Nd}_-]+/gu,"-"));
  for (let i=1; ; i++) {
    const tail = i===1 ? "-副本" : "-副本"+i;
    const candidate = base.slice(0,60-tail.length).join("")+tail;
    if (!taken.has(candidate)) return candidate;
  }
}

function DetailCard({ index, total, sha, label, src, canWrite, onPreview, onMove, onRemove, onReplace }: {
  index: number; total: number; sha: string; label: string; src: string; canWrite: boolean; onPreview: () => void;
  onMove: (to: number) => void; onRemove: () => void; onReplace: (event: ChangeEvent<HTMLInputElement>) => void;
}) {
  const pointer = useRef<{ id: number; x: number; y: number; moved: boolean } | null>(null);
  const onPointerDown = (event: ReactPointerEvent<HTMLElement>) => { if (event.button !== 0 || !canWrite || !(event.target as HTMLElement).closest(".pm-drag-handle, .pm-detail-thumb")) return; pointer.current = { id: event.pointerId, x: event.clientX, y: event.clientY, moved: false }; event.currentTarget.setPointerCapture(event.pointerId); };
  const onPointerUp = (event: ReactPointerEvent<HTMLElement>) => {
    const start = pointer.current; pointer.current = null; if (!start || start.id !== event.pointerId) return;
    const moved = Math.hypot(event.clientX - start.x, event.clientY - start.y) >= 4;
    if (!moved) return;
    const target = document.elementFromPoint(event.clientX, event.clientY)?.closest<HTMLElement>("[data-detail-index]");
    const to = Number(target?.dataset.detailIndex); if (Number.isInteger(to) && to !== index) onMove(to);
  };
  return <article className="pm-detail-card" data-detail-index={index} onPointerDown={onPointerDown} onPointerUp={onPointerUp} onPointerCancel={() => { pointer.current = null; }}><button type="button" className="pm-drag-handle" disabled={!canWrite || total < 2} aria-label={`拖动详情图 ${index + 1} 排序`} title="拖动排序">⋮⋮</button><button type="button" className="pm-thumb pm-detail-thumb" aria-label={`预览详情图 ${index + 1}`} onClick={onPreview}><img src={src} alt={label} draggable={false} /></button><div className="pm-detail-meta"><strong>{index + 1}. {label}</strong><code>{sha.slice(0, 12)}…</code><div className="pm-actions"><button type="button" disabled={!canWrite || index === 0} onClick={() => onMove(index - 1)}>上移</button><button type="button" disabled={!canWrite || index === total - 1} onClick={() => onMove(index + 1)}>下移</button><label className="pm-button">替换<input className="pm-visually-hidden" type="file" accept="image/jpeg,image/png,image/webp" disabled={!canWrite} onChange={onReplace} /></label><button type="button" className="pm-danger" disabled={!canWrite} onClick={onRemove}>移除</button></div></div></article>;
}
