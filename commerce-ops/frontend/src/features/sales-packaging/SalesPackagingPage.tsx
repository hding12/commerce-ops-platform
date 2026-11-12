import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ApiError, apiRequest } from "../../shared/api/client";
import { ErrorState, LoadingState } from "../../shared/components/States";
import { useUnsavedChanges } from "../../shared/hooks/useUnsavedChanges";
import { ProductBackLink } from "../../shared/components/ProductBackLink";
import {
  dataOf, exactJsonFingerprint, fixedBundleMedia, normalizeChannelListings, normalizeFixedComponents,
  normalizeGallery, normalizeHeroes, normalizePackagingList, normalizeSkuOptions, parsePendingWrite,
  type ChannelStatus, type GalleryAsset, type HeroVersion, type PackagingItem, type PackagingList, type PackagingSku,
  type PendingPackagingWrite,
} from "./salesPackagingDomain";
import "./salesPackaging.css";

export type SalesPackagingPageProps = { productKey: string };
const writableRoles = new Set(["admin", "publisher", "editor"]);
const actorNow = () => document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? "";
const canWriteRole = () => writableRoles.has(document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase() ?? "") && Boolean(actorNow());
const pendingStorageKey = (productKey: string, actor: string) => `commerce-ops:sales-packaging:v1:${encodeURIComponent(productKey)}:${encodeURIComponent(actor)}`;
const requestKey = () => globalThis.crypto?.randomUUID?.() ?? `sales-packaging-${Date.now()}-${Math.random().toString(36).slice(2)}`;
const productPath = (productKey: string, suffix: string) => `/api/v1/products/${encodeURIComponent(productKey)}/${suffix}`;

function savePending(value: PendingPackagingWrite) {
  try { sessionStorage.setItem(pendingStorageKey(value.productKey, value.actor), JSON.stringify(value)); return true; }
  catch { return false; }
}
function clearPending(value: PendingPackagingWrite) {
  try { sessionStorage.removeItem(pendingStorageKey(value.productKey, value.actor)); } catch { /* Keep an unknown request frozen. */ }
}
function readPending(productKey: string, actor: string) {
  try { return parsePendingWrite(sessionStorage.getItem(pendingStorageKey(productKey, actor)), productKey, actor); }
  catch { return null; }
}
function readUploadPending(productKey: string, actor: string) {
  try {
    const raw = sessionStorage.getItem(`${pendingStorageKey(productKey, actor)}:upload`);
    if (!raw || !actor) return null;
    const row: unknown = JSON.parse(raw);
    if (!row || typeof row !== "object" || Array.isArray(row)) return null;
    const value = row as Record<string, unknown>;
    if (Object.keys(value).sort().join(",") !== "actor,fingerprint,key,productKey" || value.productKey !== productKey
      || value.actor !== actor || typeof value.key !== "string" || !value.key || typeof value.fingerprint !== "string" || !value.fingerprint) return null;
    return { key: value.key, fingerprint: value.fingerprint };
  } catch { return null; }
}
function isUnknown(error: unknown) {
  return !(error instanceof ApiError) || !error.status || error.status >= 500 || error.status === 408 || error.status === 429;
}
function galleryUploadMessage(payload: unknown) {
  const data = payload && typeof payload === "object" ? payload as Record<string, unknown> : {};
  const error = data.error && typeof data.error === "object" ? data.error as Record<string, unknown> : {};
  const details = error.details && typeof error.details === "object" ? error.details as Record<string, unknown> : {};
  const reason = typeof details.reason === "string" ? details.reason : "";
  const messages: Record<string, string> = {
    below_min_side: "图片短边至少需要 800 像素，请选择或导出更高分辨率的图片。",
    not_square_or_portrait: "素材库只接受正方形或竖图，请先裁剪图片。",
    unsupported_media_format: "图片格式不受支持，请使用 JPEG、PNG 或 WebP。",
    unsupported_format: "图片格式不受支持，请使用 JPEG、PNG 或 WebP。",
    invalid_format: "图片格式不受支持，请使用 JPEG、PNG 或 WebP。",
    undecodable: "无法读取图片，请重新导出为 JPEG、PNG 或 WebP。",
    animated: "暂不支持动图，请选择静态图片。",
    too_large: "图片超出 20 MiB 上传限制。",
    empty: "文件内容为空，请选择有效图片。",
    missing_file: "没有收到图片文件，请重新选择。",
    product_write_required: "当前账号没有素材库上传权限。",
    permission_denied: "当前账号没有素材库上传权限。",
  };
  return messages[reason] ?? "图片上传失败，请检查图片格式、尺寸或权限后重试。";
}
function apiMessage(error: unknown) {
  if (!(error instanceof ApiError)) return error instanceof Error ? error.message : "请求未完成，请核对当前状态。";
  const labels: Record<string, string> = {
    product_revision_conflict: "商品 Revision 已变化，请重新读取并核对后再保存。",
    version_conflict: "包装已被其他操作更新，请重新读取后再核对。",
    packaging_units_conflict: "这个件数已有包装配置，请编辑现有包装。",
    units_per_sale_immutable: "已保存包装件数不可修改；如需另一件数，请新建包装。",
    sku_not_active_for_product: "选择的 SKU 已不是当前活动 SKU，请重新读取后核对。",
    hero_version_product_mismatch: "主图版本不属于当前商品，请重新选择。",
    unit_basis_confirmation_required: "请先核对并确认商品的基础库存单位为单件。",
    existing_multi_unit_product: "商品记录了多件基础单位，不能按单件包装规则保存。",
    conflicting_unit_basis: "商品包装单位存在冲突，不能保存。",
    packaging_version_conflict: "固定组合已被其他操作更新，请重新读取后核对。",
    sale_identity_conflict: "渠道销售身份已变化，请重新读取后核对。",
    permission_denied: "当前账号没有维护商品销售包装的权限。",
  };
  return labels[error.reason ?? ""] ?? error.message;
}
function statusLabel(raw: unknown) {
  if (typeof raw !== "string" || !raw) return "未知";
  return ({ active: "在线", paused: "暂停", closed: "已关闭", under_review: "审核中", inactive: "未激活",
    not_yet_active: "尚未激活", stopped: "已停止", deleted: "已删除", pending: "待处理", rejected: "已拒绝", unknown: "未知" } as Record<string, string>)[raw] ?? raw;
}
function componentLabel(sku: string, skus: PackagingSku[]) {
  const found = skus.find((item) => item.sku === sku);
  return found ? `${[found.style, found.color, found.size].filter(Boolean).join(" · ") || "默认规格"} · ${sku}` : `SKU ${sku}（当前活动列表中未找到）`;
}
function makePending(productKey: string, actor: string, body: Record<string, unknown>, existing?: PendingPackagingWrite | null): PendingPackagingWrite {
  const fingerprint = exactJsonFingerprint(body);
  return existing?.fingerprint === fingerprint ? existing : { version: 1, productKey, actor, key: requestKey(), body, fingerprint };
}

const uniformDraft = (units: string, skus: string[], hero: string, confirmed = false) =>
  exactJsonFingerprint({ units, skus: [...skus].sort(), hero, confirmed });
const bundleDraft = (name: string, quantities: Record<string, string>, hero: string | null, details: string[], confirmed = false) =>
  exactJsonFingerprint({ name, quantities, hero, details, confirmed });

export function SalesPackagingPage({ productKey }: SalesPackagingPageProps) {
  const actor = actorNow();
  const context = `${productKey}\u001f${actor}`;
  const [packaging, setPackaging] = useState<PackagingList | null>(null);
  const [skus, setSkus] = useState<PackagingSku[]>([]);
  const [heroes, setHeroes] = useState<HeroVersion[]>([]);
  const [gallery, setGallery] = useState<GalleryAsset[]>([]);
  const [channel, setChannel] = useState<ChannelStatus | null>(null);
  const [loadError, setLoadError] = useState("");
  const [loadErrorContext, setLoadErrorContext] = useState("");
  const [mediaReadNote, setMediaReadNote] = useState("");
  const [loadedContext, setLoadedContext] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [refreshSeq, setRefreshSeq] = useState(0);
  const [editor, setEditor] = useState<"uniform" | "fixed_bundle" | null>(null);
  const [draftBaseline, setDraftBaseline] = useState("");
  const [editing, setEditing] = useState<PackagingItem | null>(null);
  const [units, setUnits] = useState("2");
  const [selectedSkus, setSelectedSkus] = useState<string[]>([]);
  const [heroId, setHeroId] = useState("");
  const [bundleName, setBundleName] = useState("");
  const [quantityChecked, setQuantityChecked] = useState(false);
  const [bundleQuantities, setBundleQuantities] = useState<Record<string, string>>({});
  const [bundleHero, setBundleHero] = useState<string | null>(null);
  const [bundleDetails, setBundleDetails] = useState<string[]>([]);
  const [unitConfirmed, setUnitConfirmed] = useState(false);
  const [unitConfirmationFor, setUnitConfirmationFor] = useState("");
  const [confirmationBody, setConfirmationBody] = useState<Record<string, unknown> | null>(null);
  const [pending, setPending] = useState<PendingPackagingWrite | null>(null);
  const [invalidPending, setInvalidPending] = useState(false);
  const [writeError, setWriteError] = useState("");
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [uploadPending, setUploadPending] = useState<{ key: string; fingerprint: string } | null>(null);
  const [fixedStep, setFixedStep] = useState(1);
  const contextRef = useRef(context);
  const actorRef = useRef(actor);
  const generationRef = useRef(0);
  const packagingRef = useRef(packaging);
  const pendingRef = useRef(pending);
  const busyRef = useRef(false);
  const statusQueriedGenerationRef = useRef(0);

  const draft = editor === "uniform" ? uniformDraft(units, selectedSkus, heroId, unitConfirmed)
    : bundleDraft(bundleName, bundleQuantities, bundleHero, bundleDetails, unitConfirmed);
  const { confirmDiscard, dialog: leaveDialog } = useUnsavedChanges({
    dirty: Boolean(editor && loadedContext === context && draft !== draftBaseline), busy,
    uncertain: Boolean(pending || uploadPending), title: "放弃未保存的包装修改？",
  });

  useLayoutEffect(() => {
    if (contextRef.current !== context) busyRef.current = false;
    contextRef.current = context; actorRef.current = actorNow();
  }, [context, actor]);
  useEffect(() => { packagingRef.current = packaging; pendingRef.current = pending; }, [packaging, pending]);
  const refresh = useCallback(() => { setRefreshing(true); setRefreshSeq((value) => value + 1); }, []);

  useEffect(() => {
    const controller = new AbortController();
    const key = context;
    const generation = ++generationRef.current;
    contextRef.current = key; actorRef.current = actorNow();
    const stored = actor ? readPending(productKey, actor) : null;
    const storedRaw = (() => { try { return actor ? sessionStorage.getItem(pendingStorageKey(productKey, actor)) : null; } catch { return null; } })();
    Promise.allSettled([
      apiRequest(productPath(productKey, "sales-packagings"), { signal: controller.signal }),
      apiRequest(productPath(productKey, "media-workspace"), { signal: controller.signal }),
      apiRequest(productPath(productKey, "hero-versions"), { signal: controller.signal }),
      apiRequest(productPath(productKey, "gallery"), { signal: controller.signal }),
      apiRequest(`/api/v1/channel/products/${encodeURIComponent(productKey)}/listings`, { signal: controller.signal }),
    ]).then((results) => {
      if (controller.signal.aborted || generationRef.current !== generation || contextRef.current !== key || actorRef.current !== actorNow()) return;
      const [packagingResult, workspaceResult, heroesResult, galleryResult, listingsResult] = results;
      if (packagingResult.status !== "fulfilled" || workspaceResult.status !== "fulfilled") {
        throw packagingResult.status !== "fulfilled" ? packagingResult.reason : workspaceResult.status === "rejected" ? workspaceResult.reason : new Error("商品工作区读取失败。");
      }
      const nextPackaging = normalizePackagingList(packagingResult.value, productKey);
      const nextSkus = normalizeSkuOptions(workspaceResult.value, productKey);
      const nextHeroes = heroesResult.status === "fulfilled" ? normalizeHeroes(heroesResult.value, productKey) : null;
      const nextGallery = galleryResult.status === "fulfilled" ? normalizeGallery(galleryResult.value) : null;
      if (!nextPackaging || !nextSkus || nextPackaging.current_product_revision_id !== nextSkus.revisionId) {
        throw new Error("销售包装或商品工作区返回格式/Revision 无法对应，请重新读取后再操作。");
      }
      const nextChannel = listingsResult.status === "fulfilled"
        ? normalizeChannelListings(listingsResult.value, nextPackaging.items)
        : normalizeChannelListings(null, nextPackaging.items);
      setPackaging(nextPackaging); packagingRef.current = nextPackaging;
      setSkus(nextSkus.skus); setHeroes(nextHeroes ?? []); setGallery(nextGallery ?? []);
      setMediaReadNote(!nextHeroes || !nextGallery ? "主图版本或素材列表暂时无法读取；原有图片标识会保留为待核对状态，发布状态不受影响。" : "");
      setChannel(nextChannel); statusQueriedGenerationRef.current = 0;
      setEditor(null); setEditing(null); setWriteError(""); setConfirmationBody(null); setUnitConfirmed(false); setUnitConfirmationFor("");
      setPending(stored); pendingRef.current = stored;
      setUploadPending(actor ? readUploadPending(productKey, actor) : null); setSelectedFile(null);
      setInvalidPending(Boolean(storedRaw) && !stored);
      setLoadError(""); setLoadErrorContext(""); setLoadedContext(key); setRefreshing(false);
    }).catch((error: unknown) => {
      if (controller.signal.aborted || generationRef.current !== generation || contextRef.current !== key) return;
      setLoadError(error instanceof Error ? error.message : "销售包装读取失败，请重试。");
      setLoadErrorContext(key); setLoadedContext(key); setRefreshing(false);
    }).finally(() => {
    });
    return () => { controller.abort(); };
  }, [actor, context, productKey, refreshSeq]);

  useEffect(() => {
    if (!channel || !packaging || channel.unknown) return;
    const generation = generationRef.current;
    if (statusQueriedGenerationRef.current === generation) return;
    statusQueriedGenerationRef.current = generation;
    const jobs: Array<{ packagingId: string; accountKey: string; listingKey: string }> = [];
    for (const [packagingId, byAccount] of channel.byPackaging) for (const [accountKey, rows] of byAccount) for (const row of rows) jobs.push({ packagingId, accountKey, listingKey: row.listingKey });
    let cancelled = false;
    void Promise.all(jobs.map(async (job) => {
      try {
        const raw = await apiRequest(`/api/v1/channel/listings/${encodeURIComponent(job.accountKey)}/${encodeURIComponent(job.listingKey)}`);
        const data = dataOf(raw) as Record<string, unknown> | null;
        const query = data && typeof data === "object" ? data.query as Record<string, unknown> | undefined : undefined;
        const snapshot = query?.snapshot as Record<string, unknown> | undefined;
        const values = snapshot?.values as Record<string, unknown> | undefined;
        const rawStatus = values?.channel_status;
        const stale = query?.query_status !== "succeeded" || query?.snapshot_is_stale === true || typeof rawStatus !== "string";
        const text = typeof rawStatus === "string" ? statusLabel(rawStatus) : "未知";
        return { ...job, text: stale ? `${text}（过期/未知）` : text, stale };
      } catch { return { ...job, text: "未知（过期/未知）", stale: true }; }
    })).then((results) => {
      if (cancelled || generation !== generationRef.current || contextRef.current !== context) return;
      setChannel((prior) => {
        if (!prior) return prior;
        const byPackaging = new Map(prior.byPackaging);
        for (const result of results) {
          const accounts = new Map(byPackaging.get(result.packagingId));
          const rows = accounts.get(result.accountKey)?.map((row) => row.listingKey === result.listingKey
            ? { ...row, status: result.text, stale: result.stale } : row) ?? [];
          accounts.set(result.accountKey, rows); byPackaging.set(result.packagingId, accounts);
        }
        return { ...prior, byPackaging };
      });
    });
    return () => { cancelled = true; };
  }, [channel, context, packaging, refreshSeq]);

  const revision = packaging?.current_product_revision_id ?? "";
  const blockedReason = packaging?.unit_basis_blocked_reason;
  const basisBlocked = blockedReason === "existing_multi_unit_product" || blockedReason === "conflicting_unit_basis";
  const hasConfirmation = (item?: PackagingItem | null) => Boolean(item?.unit_basis_revision_id === revision
    && item.basis_evidence?.source === "user_confirmation" && item.basis_evidence?.product_revision_id === revision);
  const needsConfirmationFor = (item?: PackagingItem | null) => {
    const required = Boolean(packaging?.unit_basis_confirmation_required || (item && item.unit_basis_revision_id !== revision));
    const target = item?.packaging_id ?? (editing?.packaging_id ?? "new");
    return required && !hasConfirmation(item) && !(unitConfirmed && unitConfirmationFor === target);
  };
  const needsUnitConfirmation = needsConfirmationFor(editing);
  const roleWrite = canWriteRole() && actor === actorNow() && Boolean(actor);
  const mayWrite = Boolean(packaging?.can_write && roleWrite && !busy && !pending && !invalidPending && !basisBlocked);
  const loading = loadedContext !== context && !refreshing;
  const activeOptions = useMemo(() => new Set(skus.map((item) => item.sku)), [skus]);

  const openNewUniform = () => {
    if (!mayWrite) return;
    setDraftBaseline(uniformDraft("2", skus.map(item => item.sku), ""));
    setEditor("uniform"); setEditing(null); setUnits("2"); setSelectedSkus(skus.map((item) => item.sku)); setHeroId("");
    setUnitConfirmed(false); setUnitConfirmationFor("new"); setWriteError(""); setConfirmationBody(null);
  };
  const openUniform = (item: PackagingItem) => {
    if (!mayWrite || item.kind !== "uniform") return;
    setDraftBaseline(uniformDraft(String(item.units_per_sale), item.internal_skus ?? [], item.hero_version_id ?? ""));
    setEditor("uniform"); setEditing(item); setUnits(String(item.units_per_sale)); setSelectedSkus(item.internal_skus ?? []);
    setHeroId(item.hero_version_id ?? ""); setUnitConfirmed(false); setUnitConfirmationFor(item.packaging_id); setWriteError(""); setConfirmationBody(null);
  };
  const openNewBundle = () => {
    if (!mayWrite) return;
    setDraftBaseline(bundleDraft("", {}, null, []));
    setEditor("fixed_bundle"); setFixedStep(1); setEditing(null); setBundleName(""); setBundleQuantities({}); setBundleHero(null); setBundleDetails([]);
    setUnitConfirmed(false); setUnitConfirmationFor("new"); setWriteError(""); setConfirmationBody(null);
  };
  const openBundle = (item: PackagingItem) => {
    if (!mayWrite || item.kind !== "fixed_bundle") return;
    setDraftBaseline(bundleDraft(item.name ?? "", Object.fromEntries((item.components ?? []).map(part => [part.internal_sku, String(part.quantity)])), item.hero_sha256 ?? null, item.detail_sha256s ?? []));
    setEditor("fixed_bundle"); setFixedStep(1); setEditing(item); setBundleName(item.name ?? "");
    setBundleQuantities(Object.fromEntries((item.components ?? []).map((part) => [part.internal_sku, String(part.quantity)])));
    setBundleHero(item.hero_sha256 ?? null); setBundleDetails(item.detail_sha256s ?? []);
    setUnitConfirmed(false); setUnitConfirmationFor(item.packaging_id); setWriteError(""); setConfirmationBody(null);
  };
  const cancelEditor = () => { setEditor(null); setEditing(null); setConfirmationBody(null); setUnitConfirmed(false); setUnitConfirmationFor(""); setWriteError(""); };

  const currentBody = (): Record<string, unknown> | null => {
    if (!packaging || !revision || !editor) return null;
    if (needsUnitConfirmation && !unitConfirmed) { setWriteError("请先核对该商品库存中的 1 件代表 1 件单品，再勾选确认。"); return null; }
    if (basisBlocked) { setWriteError(blockedReason === "existing_multi_unit_product" ? "商品记录了多件基础单位，不能按单件包装规则保存。" : "商品包装单位存在冲突，不能保存。"); return null; }
    if (editor === "uniform") {
      const count = Number(units);
      if (!Number.isSafeInteger(count) || count < 2 || count > 2147483647) { setWriteError("每套件数必须是 2 至 2,147,483,647 的整数。"); return null; }
      if (!selectedSkus.length || selectedSkus.some((sku) => !activeOptions.has(sku))) { setWriteError("至少选择一个当前活动 SKU；已失效的旧 SKU 需重新核对。"); return null; }
      return { ...(editing ? { packaging_id: editing.packaging_id } : {}), units_per_sale: count, internal_skus: selectedSkus,
        hero_version_id: heroId || null, expected_version: editing?.version ?? 0,
        expected_product_revision_id: revision, base_unit_confirmed: unitConfirmed };
    }
    const components = Object.entries(bundleQuantities)
      .map(([internal_sku, quantity]) => ({ internal_sku, quantity: Number(quantity) }));
    const normalized = normalizeFixedComponents(components, skus);
    if (!bundleName.trim()) { setWriteError("请填写组合名称，方便仓库和商品人员识别。"); return null; }
    if (!normalized.ok) { setWriteError(normalized.reason === "bundle_too_small" ? "固定组合每套至少包含 2 件实物。" : "请检查所选活动 SKU 与每项正整数数量。"); return null; }
    const media = fixedBundleMedia(bundleHero, bundleDetails);
    return { ...(editing ? { packaging_id: editing.packaging_id } : {}), kind: "fixed_bundle", name: bundleName.trim(),
      components: normalized.components, hero_sha256: media.hero_sha256, detail_sha256s: media.detail_sha256s,
      expected_version: editing?.version ?? 0, expected_product_revision_id: revision, base_unit_confirmed: unitConfirmed };
  };

  const submitBody = async (body: Record<string, unknown>, retry?: PendingPackagingWrite | null) => {
    if (!packaging || !canWriteRole() || actorNow() !== actor || actorRef.current !== actor || busyRef.current || !actor) return;
    const currentPackaging = packagingRef.current;
    if (!currentPackaging || currentPackaging.current_product_revision_id !== revision) { setWriteError("商品 Revision 已变化，请重新读取后再保存。"); return; }
    const request = makePending(productKey, actor, body, retry ?? pendingRef.current);
    if (!savePending(request)) { setWriteError("无法安全保存待处理请求，本次未发送。请检查本页签存储后重试。"); return; }
    pendingRef.current = request; setPending(request); setBusy(true); busyRef.current = true; setWriteError("");
    try {
      const url = request.body.kind === "active"
        ? productPath(productKey, `sales-packagings/${encodeURIComponent(String(request.body.packaging_id))}/active`)
        : productPath(productKey, "sales-packagings");
      const method = request.body.kind === "active" ? "PATCH" : "PUT";
      const apiBody = { ...request.body };
      if (request.body.kind === "active") { delete apiBody.kind; delete apiBody.packaging_id; }
      const response = await apiRequest(url, { method, body: apiBody, idempotencyKey: request.key });
      const result = dataOf(response);
      const saved = result && typeof result === "object" ? (result as Record<string, unknown>).packaging : null;
      const savedRecord = saved && typeof saved === "object" ? saved as Record<string, unknown> : null;
      if (!savedRecord || typeof savedRecord.packaging_id !== "string" || !savedRecord.packaging_id
        || (request.body.packaging_id !== undefined && savedRecord.packaging_id !== request.body.packaging_id)
        || !Number.isSafeInteger(savedRecord.version)) throw new Error("保存结果无法确认；原请求已保留。");
      if (contextRef.current !== `${productKey}\u001f${actor}` || actorRef.current !== actor || actorNow() !== actor) return;
      clearPending(request); pendingRef.current = null; setPending(null); setInvalidPending(false); setBusy(false);
      setStatus("保存完成，正在重新读取包装状态。"); setEditor(null); setEditing(null); setConfirmationBody(null);
      setRefreshing(true); setRefreshSeq((value) => value + 1);
    } catch (error) {
      if (contextRef.current !== `${productKey}\u001f${actor}` || actorNow() !== actor) return;
      if (!isUnknown(error)) { clearPending(request); pendingRef.current = null; setPending(null); setInvalidPending(false); }
      else { pendingRef.current = request; setPending(request); }
      setWriteError(`${isUnknown(error) ? "保存结果未知；输入与原请求已冻结。请只重试同一请求。" : "保存未完成。"}${apiMessage(error)}`);
      setStatus(isUnknown(error) ? "保存结果待确认" : "保存未完成");
    } finally {
      if (contextRef.current === `${productKey}\u001f${actor}` && actorNow() === actor) { setBusy(false); busyRef.current = false; }
    }
  };

  const saveEditor = () => {
    if (!mayWrite) return;
    if (editor === "fixed_bundle" && fixedStep < 3) {
      if (fixedStep === 1) {
        setQuantityChecked(true);
        const parts = Object.entries(bundleQuantities)
          .map(([internal_sku, quantity]) => ({ internal_sku, quantity: Number(quantity) }));
        const selection = normalizeFixedComponents(parts, skus);
        if (!bundleName.trim() || !selection.ok) { setWriteError(!bundleName.trim() ? "请填写组合名称。" : selection.reason === "invalid_quantity" ? "请修正下方标出的 SKU 数量。" : selection.reason === "bundle_too_small" ? "每套至少需要 2 件实物；请增加数量或再选择一个 SKU。" : "请检查所选活动 SKU 与组合总数量。"); return; }
      }
      setWriteError(""); setConfirmationBody(null); setFixedStep((step) => step + 1); return;
    }
    const body = currentBody(); if (!body) return;
    if (!confirmationBody) {
      setConfirmationBody(body);
      setStatus(editor === "fixed_bundle" ? "请核对组合名称、每个实物 SKU 数量及整套图片，再次点击保存。" : "请核对件数、适用 SKU 与主图，再次点击保存。");
      return;
    }
    if (JSON.stringify(body) !== JSON.stringify(confirmationBody)) { setConfirmationBody(body); setStatus("输入已变化，请重新核对后再次保存。"); return; }
    void submitBody(confirmationBody);
  };
  const changeActive = (item: PackagingItem) => {
    if (!mayWrite || !packaging) return;
    if (!item.active && needsConfirmationFor(item)) { setUnitConfirmationFor(item.packaging_id); setUnitConfirmed(false); setWriteError("请核对当前商品 Revision 的基础库存单位，并在上方勾选确认后再次恢复。"); return; }
    void submitBody({ kind: "active", packaging_id: item.packaging_id, active: !item.active, expected_version: item.version,
      expected_product_revision_id: revision, base_unit_confirmed: unitConfirmed });
  };
  const retryPending = () => { if (pending && canWriteRole() && actorNow() === actor) void submitBody(pending.body, pending); };

  const chooseBundleRole = (sha: string, role: "hero" | "detail", checked: boolean) => {
    if (role === "hero") {
      setBundleHero(checked ? sha : null);
      if (checked) setBundleDetails((prior) => prior.filter((entry) => entry !== sha));
    } else {
      setBundleDetails((prior) => checked ? [...new Set([...prior, sha])] : prior.filter((entry) => entry !== sha));
      if (checked && bundleHero === sha) setBundleHero(null);
    }
    setConfirmationBody(null);
  };
  const chooseUpload = async (file: File | null) => {
    if (!file || !canWriteRole() || actorNow() !== actor || !packaging) return;
    if (!file.size) { setWriteError("文件内容为空，请选择有效图片。"); return; }
    if (file.size > 20 * 1024 * 1024) { setWriteError("图片超出 20 MiB 上传限制。"); return; }
    const fingerprint = `${file.name}:${file.size}:${file.lastModified}`;
    const persisted = readUploadPending(productKey, actor);
    const prior = uploadPending?.fingerprint === fingerprint ? uploadPending : persisted?.fingerprint === fingerprint ? persisted : { fingerprint, key: requestKey() };
    if (busyRef.current) return;
    try { sessionStorage.setItem(`${pendingStorageKey(productKey, actor)}:upload`, JSON.stringify({ productKey, actor, fingerprint, key: prior.key })); }
    catch { setWriteError("无法安全保存图片上传请求，本次未发送。"); return; }
    setUploadPending(prior); setSelectedFile(file); setBusy(true); busyRef.current = true; setWriteError("");
    const formData = new FormData(); formData.append("file", file);
    try {
      const response = await fetch(productPath(productKey, "gallery"), { method: "POST", credentials: "same-origin", redirect: "error",
        headers: { Accept: "application/json", "X-CSRF-Token": document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content ?? "", "Idempotency-Key": prior.key }, body: formData });
      let payload: unknown;
      try { payload = await response.json(); } catch { payload = null; }
      if (!response.ok) {
        const failure = new ApiError({ code: "gallery_upload_failed", message: galleryUploadMessage(payload), status: response.status });
        if (isUnknown(failure)) throw failure;
        sessionStorage.removeItem(`${pendingStorageKey(productKey, actor)}:upload`); setUploadPending(null); setSelectedFile(null); throw failure;
      }
      const result = dataOf(payload);
      if (!result || typeof result !== "object" || typeof (result as Record<string, unknown>).sha256 !== "string") throw new Error("上传结果无法确认；请保持页面并用同一文件重试。");
      if (contextRef.current !== `${productKey}\u001f${actor}` || actorNow() !== actor) return;
      sessionStorage.removeItem(`${pendingStorageKey(productKey, actor)}:upload`); setUploadPending(null); setSelectedFile(null);
      setGallery((priorAssets) => [{ sha256: String((result as Record<string, unknown>).sha256), basename: file.name }, ...priorAssets.filter((asset) => asset.sha256 !== (result as Record<string, unknown>).sha256)]);
      setStatus(`${file.name} 已加入商品素材库；请在固定组合中明确选择主图或详情图。`);
    } catch (error) {
      if (contextRef.current === `${productKey}\u001f${actor}` && actorNow() === actor) setWriteError(`${file.name}：${isUnknown(error) ? "上传结果未知；请重新选择同一文件后用原请求重试。" : "上传未完成。"}${apiMessage(error)}`);
    } finally { if (contextRef.current === `${productKey}\u001f${actor}` && actorNow() === actor) { setBusy(false); busyRef.current = false; } }
  };

  if (loading) return <section className="sales-packaging-page"><LoadingState>正在读取销售包装、活动 SKU 与商品图片</LoadingState></section>;
  if (loadError && loadErrorContext === context) return <section className="sales-packaging-page">{leaveDialog}<header><p className="sales-packaging-kicker">实物 SKU 不变 · 库存按基础件数核算</p><h1>销售方式</h1><p className="sales-packaging-product-key">商品标识：{productKey}</p></header><ErrorState>{loadError}</ErrorState><button type="button" onClick={() => confirmDiscard(refresh)}>刷新状态</button></section>;
  if (!packaging || loadedContext !== context) return null;
  const showBasisWarning = basisBlocked || Boolean(editor && needsUnitConfirmation) || Boolean(unitConfirmationFor);
  const itemCards = packaging.items;

  return <main id="main" tabIndex={-1} className="sales-packaging-page">
    {leaveDialog}
    <ProductBackLink productKey={productKey} />
    <header className="sales-packaging-header">
      <div><p className="sales-packaging-kicker">实物 SKU 不变 · 库存按基础件数核算</p><h1>销售方式</h1><p className="sales-packaging-product-key">商品标识：{productKey}</p>
        </div>
      <button type="button" className="sales-packaging-secondary" onClick={() => confirmDiscard(refresh)} disabled={loading || refreshing || busy}>刷新状态</button>
    </header>
    {showBasisWarning && <section className={basisBlocked ? "sales-packaging-alert is-error" : "sales-packaging-alert"} role="status">
      <strong>{basisBlocked ? "不能按单件库存单位保存" : "需要核对基础库存单位"}</strong>
      <p>{blockedReason === "existing_multi_unit_product" ? "商品资料记录了多件基础单位。请先核对商品单位合同。" : blockedReason === "conflicting_unit_basis"
        ? "商品资料中的包装单位存在冲突。请先核对商品单位合同。" : "请确认商品库存中的 1 件代表 1 件单品。商品 Revision 变化后需要重新确认。"}</p>
      {!basisBlocked && <label><input type="checkbox" checked={unitConfirmed} disabled={!roleWrite || busy || Boolean(pending)} onChange={(event) => { setUnitConfirmed(event.target.checked); setConfirmationBody(null); }} /> 我已人工核对当前商品 Revision 的库存基础单位为单件</label>}
    </section>}
    {status && <p className="sales-packaging-status" role="status">{status}</p>}
    {mediaReadNote && <p className="sales-packaging-note" role="status">{mediaReadNote}</p>}
    {invalidPending && <p className="sales-packaging-alert is-error" role="alert">发现无法识别的待处理请求记录，已停止写入。请先核对当前包装状态，再清理此页签损坏的请求记录。</p>}
    {pending && <section className="sales-packaging-alert" role="status"><strong>有一项保存结果待确认</strong><p>原请求正文与幂等键已保留。请先重新读取列表；确认状态后，只能用同一请求重试。</p>
      <button type="button" onClick={() => confirmDiscard(refresh)} disabled={loading}>重新读取当前状态</button><button type="button" onClick={retryPending} disabled={!roleWrite || busy}>用同一请求重试</button></section>}
    {writeError && <p className="sales-packaging-error" role="alert">{writeError}</p>}
    <section className="sales-packaging-single"><h2>单件销售</h2><p>{basisBlocked ? "当前基础单位存在冲突，请先核对上方提示。" : packaging.unit_basis_confirmation_required ? "库存基础单位尚待确认；请按上方提示核对。" : "按现有实物规格销售；发布时选择对应规格。"}</p><Link to={`/products/${encodeURIComponent(productKey)}/styles`}>查看颜色与尺码</Link></section>
    <section className="sales-packaging-layout">
      <div className="sales-packaging-list-panel">
        <div className="sales-packaging-list-head"><div><h2>多件装与组合 <span>{itemCards.length}</span></h2></div>
          <div className="sales-packaging-actions"><button className="sales-packaging-secondary" type="button" onClick={() => confirmDiscard(openNewUniform)} disabled={!mayWrite}>新建同款多件装</button>
            <button className="sales-packaging-primary" type="button" onClick={() => confirmDiscard(openNewBundle)} disabled={!mayWrite}>新建组合装</button></div></div>
        {!itemCards.length ? <p className="sales-packaging-empty">需要多件一起出售时，在这里添加销售方式。</p> : <div className="sales-packaging-cards">
          {itemCards.map((item) => <article className={`sales-packaging-card${item.active ? "" : " is-inactive"}`} key={item.packaging_id}>
            {item.kind === "fixed_bundle" && item.hero_sha256 && <img className="sales-packaging-cover" src={`${productPath(productKey, `gallery/${encodeURIComponent(item.hero_sha256)}`)}?rendition=thumbnail`} alt={item.name || "组合主图"} loading="lazy" />}<div className="sales-packaging-card-head"><div><span className="sales-packaging-kind">{item.kind === "fixed_bundle" ? "固定组合" : `${item.units_per_sale} 件装`}</span>
              <h3>{item.kind === "fixed_bundle" ? item.name : `${item.units_per_sale} 件装`}</h3></div><span className={`sales-packaging-state ${item.active ? "is-active" : ""}`}>{item.active ? "启用中" : "已停用"}</span></div>
            {item.kind === "uniform" ? <>
              <p className="sales-packaging-card-copy">适用规格：{item.internal_skus?.map(sku => componentLabel(sku, skus)).join("、") || "无"}</p>
              <p className="sales-packaging-card-copy">主图版本：{item.hero_version_id ? heroes.find((hero) => hero.id === item.hero_version_id)?.name ?? `${item.hero_version_id}（原值待核对）` : "未配置"}</p>
            </> : <>
              <ul className="sales-packaging-components">{(item.components ?? []).map((part) => <li key={part.internal_sku}><span>{componentLabel(part.internal_sku, skus)}</span><strong>× {part.quantity}</strong></li>)}</ul>
              <p className="sales-packaging-card-copy">每套合计 {item.components?.reduce((sum, part) => sum + part.quantity, 0) ?? 0} 件</p>
              <p className={`sales-packaging-readiness ${item.publish_readiness?.ready ? "is-ready" : "is-pending"}`}>
                {item.publish_readiness?.ready ? "发布资料检查通过（不代表已发布）" : `发布资料待核对：${item.publish_readiness?.issues?.map((issue) => issue.message).filter(Boolean).join("；") || "缺少整套主图或详情图"}`}</p>
              <p className="sales-packaging-card-copy">整套主图：{item.hero_sha256 ? gallery.find((asset) => asset.sha256 === item.hero_sha256)?.basename ?? `${item.hero_sha256.slice(0, 12)}…（原值待核对）` : "未配置"}</p>
              <p className="sales-packaging-card-copy">整套详情图：{item.detail_sha256s?.map((sha) => gallery.find((asset) => asset.sha256 === sha)?.basename ?? `${sha.slice(0, 12)}…（原值待核对）`).join("、") || "未配置"}</p>
            </>}
            <div className="sales-packaging-publish"><strong>店铺发布记录</strong>
              {!channel || channel.unknown ? <p className="is-unknown">账号目录或链接记录暂时未知，不能据此确认未发布。</p> : <ul>{channel.accounts.map((account) => {
                const links = channel.byPackaging.get(item.packaging_id)?.get(account.key) ?? [];
                const unattributed = channel.unattributed.has(account.key);
                return <li key={account.key}><span>{account.name}</span>{links.length ? <ul>{links.map((link) => <li key={`${link.listingKey}:${link.version}`}>
                  已发布 {link.externalId} · 配置 v{link.version}{link.version === item.version ? "" : "（历史版本）"} · 实时状态：{link.status}
                  <Link to={`/channel/listings/${encodeURIComponent(account.key)}/${encodeURIComponent(link.listingKey)}`}>查看渠道记录</Link></li>)}</ul>
                  : <span className={unattributed ? "is-unknown" : "is-unpublished"}>{unattributed ? "已有链接但包装归属未知" : "未发布"}</span>}</li>;
              })}</ul>}
            </div>
            {channel?.unattributed.size ? <p className="sales-packaging-stale">另有发布记录缺少包装证据，账号归属未知。</p> : null}
            {channel?.byPackaging.get(item.packaging_id)?.size ? <p className="sales-packaging-stale">链接实时状态过期或未知时请以渠道记录页核对；本页不会据此自动重发。</p> : null}
            <footer><button className="sales-packaging-secondary" type="button" onClick={() => confirmDiscard(() => item.kind === "fixed_bundle" ? openBundle(item) : openUniform(item))} disabled={!mayWrite}>
              {item.kind === "fixed_bundle" ? "编辑组合" : "编辑适用 SKU 与图片"}</button>
              <button className="sales-packaging-secondary" type="button" onClick={() => changeActive(item)} disabled={!mayWrite || Boolean(editor && draft !== draftBaseline)} title={editor && draft !== draftBaseline ? "请先保存或取消当前编辑" : undefined}>{item.active ? "停用" : "恢复"}</button></footer>
          </article>)}
        </div>}
      </div>
      {editor && <section className="sales-packaging-editor" aria-labelledby="sales-packaging-editor-title">
        <header><p className="sales-packaging-eyebrow">{editing ? `版本 v${editing.version}` : "新配置"}</p>
          <h2 id="sales-packaging-editor-title">{editor === "fixed_bundle" ? editing ? "编辑组合装" : "新建组合装" : editing ? `编辑 ${editing.units_per_sale} 件装` : "新建同款多件装"}</h2>
          <p>{editor === "fixed_bundle" ? "逐个选择具体实物 SKU 和每套数量，再选择专属的整套主图与详情图。" : "每个包装固定一个件数，可选择部分活动 SKU 并绑定已有主图版本。"}</p></header>
        {editor === "uniform" ? <>
          <label className="sales-packaging-field"><span>每套包含几件</span><input type="number" min="2" max="2147483647" step="1" value={units} disabled={Boolean(editing) || !mayWrite} onChange={(event) => { setUnits(event.target.value); setConfirmationBody(null); }} /></label>
          {editing && <p className="sales-packaging-note">已保存包装的件数不可修改；需要另一个件数时请新建包装。</p>}
          <fieldset className="sales-packaging-skus"><legend>适用活动 SKU</legend><p>新建时默认选中当前活动 SKU；新 SKU 不会自动加入已有包装。</p>
            {skus.map((sku) => <label key={sku.sku}><input type="checkbox" checked={selectedSkus.includes(sku.sku)} disabled={!mayWrite} onChange={(event) => {
              setSelectedSkus((prior) => event.target.checked ? [...new Set([...prior, sku.sku])] : prior.filter((value) => value !== sku.sku)); setConfirmationBody(null);
            }} /><span><strong>{sku.sku}</strong><small>{[sku.style, sku.color, sku.size].filter(Boolean).join(" · ") || "默认规格"}</small></span></label>)}
            {(editing?.internal_skus ?? []).filter((sku) => !activeOptions.has(sku)).map((sku) => <label className="sales-packaging-retained" key={sku}><input type="checkbox" checked={selectedSkus.includes(sku)} disabled={!mayWrite} onChange={(event) => { setSelectedSkus((prior) => event.target.checked ? [...prior, sku] : prior.filter((value) => value !== sku)); setConfirmationBody(null); }} /><span>已保存 SKU {sku} 当前不在活动列表中；保留原值，需人工选择是否继续包含。</span></label>)}
          </fieldset>
          <label className="sales-packaging-field"><span>主图版本</span><select value={heroId} disabled={!mayWrite} onChange={(event) => { setHeroId(event.target.value); setConfirmationBody(null); }}>
            <option value="">不绑定图片</option>{editing?.hero_version_id && !heroes.some((hero) => hero.id === editing.hero_version_id) && <option value={editing.hero_version_id}>{editing.hero_version_id}（原值待核对）</option>}
            {heroes.map((hero) => <option key={hero.id} value={hero.id}>{hero.name}{hero.status !== "ready" ? `（${hero.status}）` : ""}</option>)}</select></label>
          <p className="sales-packaging-note">可暂不配置图片；发布前需选择主图版本并核对各适用 SKU 的图片绑定。</p>
        </> : <>
          <label className="sales-packaging-field"><span>组合名称</span><input maxLength={120} value={bundleName} disabled={!mayWrite} onChange={(event) => { setBundleName(event.target.value); setConfirmationBody(null); }} /></label>
          <ol className="sales-packaging-stepper" aria-label="固定组合配置步骤"><li aria-current={fixedStep === 1 ? "step" : undefined}>选择实物 SKU</li><li aria-current={fixedStep === 2 ? "step" : undefined}>选择组合图片</li><li aria-current={fixedStep === 3 ? "step" : undefined}>核对并保存</li></ol>
          <fieldset className="sales-packaging-components" hidden={fixedStep !== 1}><legend>组合内的具体实物 SKU</legend><p>可以跨款式、颜色和尺码；固定组合以全部组成 SKU 保存，不会创建组合 SKU。</p>
            {!skus.length && <p className="sales-packaging-note">当前商品没有已分配 internal SKU 的活动变体。</p>}
            {skus.map((sku) => <label key={sku.sku}><input type="checkbox" checked={bundleQuantities[sku.sku] !== undefined} disabled={!mayWrite} onChange={(event) => {
              setBundleQuantities((prior) => { const next = { ...prior }; if (event.target.checked) next[sku.sku] = "1"; else delete next[sku.sku]; return next; }); setConfirmationBody(null);
            }} /><span>{componentLabel(sku.sku, skus)}</span><input aria-label={`${sku.sku} 每套数量`} aria-invalid={quantityChecked && bundleQuantities[sku.sku] !== undefined && (!Number.isSafeInteger(Number(bundleQuantities[sku.sku])) || Number(bundleQuantities[sku.sku]) < 1 || Number(bundleQuantities[sku.sku]) > 2147483647)} aria-describedby={`quantity-error-${sku.sku}`} type="number" min="1" max="2147483647" step="1"
              value={bundleQuantities[sku.sku] ?? ""} disabled={!mayWrite || bundleQuantities[sku.sku] === undefined} onChange={(event) => { setBundleQuantities((prior) => ({ ...prior, [sku.sku]: event.target.value })); setConfirmationBody(null); }} />{quantityChecked && bundleQuantities[sku.sku] !== undefined && (!Number.isSafeInteger(Number(bundleQuantities[sku.sku])) || Number(bundleQuantities[sku.sku]) < 1 || Number(bundleQuantities[sku.sku]) > 2147483647) && <span id={`quantity-error-${sku.sku}`} role="alert">{sku.sku} 每套数量须为 1 至 2147483647 的整数。</span>}</label>)}
            {(editing?.components ?? []).filter((part) => !activeOptions.has(part.internal_sku)).map((part) => <label className="sales-packaging-retained" key={part.internal_sku}><input type="checkbox" checked={bundleQuantities[part.internal_sku] !== undefined} disabled={!mayWrite} onChange={(event) => { setBundleQuantities((prior) => { const next = { ...prior }; if (event.target.checked) next[part.internal_sku] = String(part.quantity); else delete next[part.internal_sku]; return next; }); setConfirmationBody(null); }} /><span>旧组成 {part.internal_sku} × {part.quantity} 当前不在活动 SKU 列表中；保留原值，需人工选择是否继续包含。</span></label>)}
          </fieldset>
          <section className="sales-packaging-media" hidden={fixedStep !== 2}><div><p className="sales-packaging-eyebrow">整套独立图片</p><h3>素材库选择</h3><p>主图与详情图互斥；至少一张详情图且主图齐全后，发布资料检查才可能通过。</p></div>
            <label className="sales-packaging-upload">上传图片到素材库<input type="file" accept="image/jpeg,image/png,image/webp" multiple disabled={!roleWrite || busy || Boolean(pending)} onChange={(event) => {
              const files = Array.from(event.currentTarget.files ?? []); event.currentTarget.value = ""; void files.reduce(async (previous, file) => { await previous; await chooseUpload(file); }, Promise.resolve());
            }} /></label>
            {uploadPending && <p className="sales-packaging-note">图片上传结果待确认。请重新选择同一文件（名称、大小、修改时间一致）以用原幂等请求重试。</p>}
            <div className="sales-packaging-gallery"><fieldset><legend>主图</legend>{gallery.map((asset) => <label key={asset.sha256}>
              <input type="radio" name={`bundle-hero-${productKey}`} checked={bundleHero === asset.sha256} disabled={!mayWrite} onChange={() => chooseBundleRole(asset.sha256, "hero", true)} />
              <span>{asset.basename || asset.sha256.slice(0, 12)}</span></label>)}
              {editing?.hero_sha256 && !gallery.some((asset) => asset.sha256 === editing.hero_sha256) && <p className="sales-packaging-note">当前保存主图 {editing.hero_sha256.slice(0, 12)}… 不在素材列表，保留原值待核对。</p>}
            </fieldset><fieldset><legend>详情图</legend>{gallery.map((asset) => <label key={asset.sha256}>
              <input type="checkbox" checked={bundleDetails.includes(asset.sha256)} disabled={!mayWrite} onChange={(event) => chooseBundleRole(asset.sha256, "detail", event.target.checked)} />
              <span>{asset.basename || asset.sha256.slice(0, 12)}</span></label>)}
              {editing?.detail_sha256s?.filter((sha) => !gallery.some((asset) => asset.sha256 === sha)).map((sha) => <p className="sales-packaging-note" key={sha}>已保存详情图 {sha.slice(0, 12)}… 不在素材列表，原值保留待核对。</p>)}
            </fieldset></div>
            {!gallery.length && <p className="sales-packaging-note">素材列表为空或暂不可用。组合仍可先保存为待补图状态。</p>}
            {selectedFile && <p role="status">{selectedFile.name} 上传中或结果待确认。</p>}
            <p className={bundleHero && bundleDetails.length ? "sales-packaging-readiness is-ready" : "sales-packaging-readiness is-pending"}>
              {bundleHero && bundleDetails.length ? "已选择整套主图和详情图；保存后仍以服务端检查为准。" : "此组合可暂存；发布前需补齐整套主图和至少一张详情图。"}</p>
          </section>
          <section className="sales-packaging-preview" hidden={fixedStep !== 3}><h3>保存前核对</h3><p><strong>{bundleName.trim() || "待填写组合名称"}</strong></p>
            <ul>{Object.entries(bundleQuantities).map(([sku, quantity]) => <li key={sku}>{componentLabel(sku, skus)} × {quantity}</li>)}</ul>
            <p>每套合计 {Object.values(bundleQuantities).reduce((sum, value) => sum + (Number(value) || 0), 0)} 件</p>
            <p>固定组合以组合名称、整套图片与完整组件保存，不代表实物 SKU 或已发布渠道商品。</p></section>
        </>}
        {writeError && <p className="sales-packaging-error" role="alert">{writeError}</p>}
        {confirmationBody && <p className="sales-packaging-confirm">请核对上方字段；确认内容不变后再次点击保存。</p>}
        <footer>{editor === "fixed_bundle" && fixedStep > 1 && <button className="sales-packaging-secondary" type="button" onClick={() => { setFixedStep((step) => Math.max(1, step - 1)); setConfirmationBody(null); }} disabled={busy}>上一步</button>}
          <button className="sales-packaging-primary" type="button" onClick={saveEditor} disabled={!mayWrite || (needsUnitConfirmation && !unitConfirmed)}>{editor === "fixed_bundle" && fixedStep < 3 ? "继续" : confirmationBody ? "确认并保存" : "核对后保存"}</button>
          <button className="sales-packaging-secondary" type="button" onClick={() => confirmDiscard(cancelEditor)} disabled={busy}>取消</button></footer>
      </section>}
    </section>
    <p className="sales-packaging-footnote">当前 Product Revision：<code>{revision}</code></p>
  </main>;
}
