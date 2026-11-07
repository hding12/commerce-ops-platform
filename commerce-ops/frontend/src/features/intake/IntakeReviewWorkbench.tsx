import { useEffect, useMemo, useRef, useState } from "react";
import type { ChangeEvent, ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, apiRequest } from "../../shared/api/client";
import { editFieldValueJson, fieldDisplayText, normalizeSession, opaqueToken, parseMutationIntent, parseValueJson, type IntakeSession, type MutationIntent } from "./intakeDomain";

const reviewPath = (id: string) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/review/actions`;
const validatePath = (id: string) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/validate`;
const applyPath = (id: string) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/apply`;
const recoverPath = (id: string) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/recover-review`;
const cancelPath = (id: string, runId: string) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/ai-runs/${encodeURIComponent(runId)}/cancel`;
const mediaPath = (id: string) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/media`;
const intentKey = (actor: string, sessionId: string) => `commerce-ops:intake:v1:mutation:${encodeURIComponent(actor)}:${encodeURIComponent(sessionId)}`;
const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
const object = (value: unknown): Record<string, unknown> | null => value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
const rows = (value: unknown): Record<string, unknown>[] => Array.isArray(value) ? value.map(object).filter((item): item is Record<string, unknown> => Boolean(item)) : [];
const text = (value: unknown, fallback = "") => typeof value === "string" ? value : fallback;
const token = (value: unknown) => opaqueToken(value);
const unwrap = (value: unknown) => object(value)?.data ?? value;
const diagnostics = (session: IntakeSession) => object(session.diagnostics) ?? {};
function fieldRepairView(session: IntakeSession): Record<string, unknown> | null {
  if (!Object.prototype.hasOwnProperty.call(session, "field_repair")) return null;
  const value = object(session.field_repair);
  const historyEntries = object(value?.history)?.entries;
  if (!value || !Array.isArray(value.issues) || value.issues.some((item) => !object(item))
    || !Array.isArray(value.targets) || value.targets.some((item) => !object(item))
    || !Array.isArray(historyEntries) || rows(historyEntries).length !== historyEntries.length) {
    return { invalid: true, issues: [], targets: [], history: { entries: [] } };
  }
  return { ...value, invalid: false };
}
const errorCodes = (session: IntakeSession) => { const value = diagnostics(session).errors; return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : []; };
const warningCodes = (session: IntakeSession) => { const value = diagnostics(session).warnings; return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : []; };
const diagnosticLabels: Record<string, string> = {
  variant_missing_hero_media: "存在变体未分配主图", variant_missing_detail_media: "存在变体未分配详情图", media_hero_missing: "存在变体未分配主图",
  media_hero_duplicate: "一个变体不能分配多张主图", media_insufficient_details: "详情图数量不足，请到商品结构补齐图片后再入库",
  media_missing_evidence: "媒体证据不完整，请重新检查媒体分配", media_unknown_variant: "媒体绑定到不存在的变体",
  media_duplicate_evidence: "同一变体的媒体证据重复", media_decode_failed: "有图片无法解码", media_missing_metadata: "图片缺少必要尺寸信息",
  media_invalid_format: "图片格式不受支持", media_too_small: "图片尺寸不足，未达到该品类最低要求", media_not_square: "图片不是方图",
  media_landscape: "图片为横图", product_type_not_registered: "该商品类型尚无已登记适配器，暂不能入库",
  generic_missing_facts: "通用兼容类目仍有商品事实字段缺失，可按未知信息处理", sku_preflight_duplicate: "SKU 特征无法区分，请核对颜色与尺码或合并重复变体",
};
const diagnosticLabel = (code: string) => diagnosticLabels[code] ?? `存在校验问题（${code}）`;
const mediaError = (status?: number) => new ApiError({ code: "request_failed", status, message: status && status >= 500 ? "服务暂时无法确认图片上传结果，请核对会话后再继续。" : "图片上传未完成，请检查内容并重试。" });

function readIntent(actor: string, sessionId: string) {
  try { return parseMutationIntent(sessionStorage.getItem(intentKey(actor, sessionId)), actor, sessionId); } catch { return null; }
}
function safeProductPath(value: unknown) {
  if (typeof value !== "string") return null;
  try { const parsed = new URL(value, window.location.origin); return parsed.origin === window.location.origin && parsed.pathname.startsWith("/products/") ? `${parsed.pathname}${parsed.search}${parsed.hash}` : null; } catch { return null; }
}
function readApplyResult(actor: string, sessionId: string) {
  try {
    const raw = sessionStorage.getItem(`commerce-ops:intake:v1:apply-result:${encodeURIComponent(actor)}:${encodeURIComponent(sessionId)}`);
    const value = raw ? JSON.parse(raw) as Record<string, unknown> : null;
    const productUrl = safeProductPath(value?.productUrl);
    return value && typeof value.productKey === "string" && productUrl && typeof value.cleanupWarning === "boolean"
      ? { productKey: value.productKey, productUrl, cleanupWarning: value.cleanupWarning } : null;
  } catch { return null; }
}
function storeApplyResult(actor: string, sessionId: string, result: { productKey: string; productUrl: string; cleanupWarning: boolean }) {
  try { sessionStorage.setItem(`commerce-ops:intake:v1:apply-result:${encodeURIComponent(actor)}:${encodeURIComponent(sessionId)}`, JSON.stringify(result)); } catch { /* Server state remains authoritative; this only restores the link after a known success. */ }
}
function storeIntent(intent: MutationIntent) {
  try {
    const raw = JSON.stringify(intent);
    sessionStorage.setItem(intentKey(intent.actor, intent.sessionId), raw);
    return sessionStorage.getItem(intentKey(intent.actor, intent.sessionId)) === raw;
  } catch { return false; }
}
function clearIntent(actor: string, sessionId: string) { try { sessionStorage.removeItem(intentKey(actor, sessionId)); } catch { /* Keep unresolved intent frozen. */ } }
function uncertain(error: unknown) { return !(error instanceof ApiError) || error.status === undefined || error.status >= 500 || error.status === 408 || error.status === 429; }
async function digestFile(file: File) { const hash = await crypto.subtle.digest("SHA-256", await file.arrayBuffer()); return Array.from(new Uint8Array(hash), (item) => item.toString(16).padStart(2, "0")).join(""); }

type Props = { session: IntakeSession; actor: string; canWrite: boolean; onAdopt: (session: IntakeSession) => void; onRefresh: () => Promise<void> };
type Style = Record<string, unknown> & { style_id: string; name_es?: string; fields?: unknown[]; variants?: unknown[] };
type Variant = Record<string, unknown> & { variant_id: string; review_name?: string; color?: unknown; size?: unknown; fields?: unknown[]; hero_media_ids?: unknown[]; detail_media_ids?: unknown[] };

export function IntakeReviewWorkbench({ session, actor, canWrite, onAdopt, onRefresh }: Props) {
  const [step, setStep] = useState(1);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<MutationIntent | null>(() => actor ? readIntent(actor, session.session_id) : null);
  const [invalidPending, setInvalidPending] = useState(() => Boolean(actor && (() => { try { return sessionStorage.getItem(intentKey(actor, session.session_id)) && !readIntent(actor, session.session_id); } catch { return false; } })()));
  const [uploadFiles, setUploadFiles] = useState<File[]>([]);
  const [selectedVariant, setSelectedVariant] = useState("");
  const [warningsConfirmed, setWarningsConfirmed] = useState(false);
  const [applyResult, setApplyResult] = useState<{ productKey: string; productUrl: string; cleanupWarning: boolean } | null>(() => actor ? readApplyResult(actor, session.session_id) : null);
  const navigate = useNavigate();
  const live = useRef(true);
  const requestGeneration = useRef(0);
  const mutationBusy = useRef(false);
  const proposal = object(session.proposal);
  const styles = useMemo(() => rows(proposal?.styles).filter((row): row is Style => token(row.style_id)) as Style[], [proposal]);
  const assets = session.media.assets;
  const allVariants = useMemo(() => styles.flatMap((style) => rows(style.variants).filter((row): row is Variant => token(row.variant_id)) as Variant[]), [styles]);
  const allVariantIds = useMemo(() => new Set(allVariants.map((variant) => variant.variant_id)), [allVariants]);
  const activeVariantId = allVariantIds.has(selectedVariant) ? selectedVariant : allVariants[0]?.variant_id ?? "";
  const editable = canWrite && !busy && !applyResult && ["review", "needs_regeneration"].includes(session.status) && session.ai.status !== "running" && !pending && !invalidPending;
  const manualAllowed = canWrite && !busy && !pending && (session.status === "draft" || session.status === "failed" || session.status === "cancelled") && session.ai.status !== "running";
  const validationErrors = errorCodes(session);
  const warnings = warningCodes(session);
  const repair = fieldRepairView(session);
  const repairIssues = rows(repair?.issues);
  const repairInvalid = repair?.invalid === true;
  const repairBlocked = repairInvalid || repairIssues.length > 0 || repair?.upgrade_available === true || Number(repair?.auto_change_count ?? 0) > 0;

  useEffect(() => { live.current = true; return () => { live.current = false; requestGeneration.current += 1; }; }, []);

  const applyProjection = (payload: unknown) => {
    const next = normalizeSession(payload, session.session_id);
    if (!next) throw new Error("服务端响应格式无法识别；原请求已保留，请重新读取核对。");
    onAdopt(next);
    return next;
  };

  const executeIntent = async (intent: MutationIntent, files: File[] = []) => {
    if (!actor || !canWrite || mutationBusy.current || actorValue() !== actor || intent.actor !== actor || intent.sessionId !== session.session_id) return;
    mutationBusy.current = true; setBusy(true); setError("");
    const generation = ++requestGeneration.current;
    try {
      let result: unknown;
      if (intent.method === "media") {
        const form = new FormData();
        form.set("expected_version", String(intent.body.expected_version)); form.set("role", "detail");
        if (intent.variantId) form.set("variant_id", intent.variantId);
        files.forEach((file) => form.append("files", file, file.name));
        const response = await fetch(new URL(mediaPath(session.session_id), window.location.origin), { method: "POST", credentials: "same-origin", redirect: "error", headers: { Accept: "application/json", "X-CSRF-Token": document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content ?? "", "Idempotency-Key": intent.key }, body: form });
        let payload: unknown; try { payload = await response.json(); } catch { payload = undefined; }
        if (!response.ok) throw mediaError(response.status);
        result = payload;
      } else {
        const path = intent.method === "review" ? reviewPath(session.session_id) : intent.method === "validate" ? validatePath(session.session_id) : intent.method === "recovery" ? recoverPath(session.session_id) : intent.method === "cancel" && intent.runId ? cancelPath(session.session_id, intent.runId) : applyPath(session.session_id);
        const body = intent.method === "cancel" ? { expected_version: intent.body.expected_version } : intent.body;
        result = await apiRequest(path, { method: "POST", body, idempotencyKey: intent.key });
      }
      if (!live.current || generation !== requestGeneration.current || actorValue() !== actor) return;
      if (intent.method === "recovery") {
        const recovered = object(unwrap(result)); const childId = recovered?.session_id;
        if (!token(childId)) throw new Error("返审会话标识无法确认；请重新读取原会话核对，原请求已保留。");
        clearIntent(actor, session.session_id); setPending(null); setInvalidPending(false); navigate(`/intake/${encodeURIComponent(childId)}`); return;
      }
      if (intent.method === "apply") {
        const data = object(unwrap(result));
        const productUrl = safeProductPath(data?.product_url);
        if (!data || typeof data.product_key !== "string" || !productUrl || typeof data.status !== "string") throw new Error("入库响应无法确认站内商品链接；请重新读取会话核对，原请求已保留。");
        clearIntent(actor, session.session_id); setPending(null); setInvalidPending(false);
        const appliedResult = { productKey: data.product_key, productUrl, cleanupWarning: data.cleanup_warning === true };
        storeApplyResult(actor, session.session_id, appliedResult); setApplyResult(appliedResult);
      } else {
        applyProjection(result);
        clearIntent(actor, session.session_id); setPending(null); setInvalidPending(false); setUploadFiles([]); setWarningsConfirmed(false);
      }
    } catch (cause) {
      if (!live.current || generation !== requestGeneration.current || actorValue() !== actor) return;
      if (!uncertain(cause)) { clearIntent(actor, session.session_id); setPending(null); }
      setError(`${cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : "请求未完成。"}${uncertain(cause) ? " 原请求与幂等键已保留；先重新读取状态，确认后只能按原请求重试。" : ""}`);
    } finally {
      if (live.current && generation === requestGeneration.current && actorValue() === actor) { setBusy(false); mutationBusy.current = false; }
    }
  };

  const submitReview = (action: string, params: Record<string, unknown>) => {
    const manualAction = action === "create_manual_proposal" || action === "recover_proposal";
    if ((!editable && !(manualAction && manualAllowed && !invalidPending)) || !actorValue() || actorValue() !== actor) return;
    const intent: MutationIntent = { version: 1, actor, sessionId: session.session_id, key: newKey(), method: "review", body: { expected_version: session.version, action, params } };
    if (!storeIntent(intent)) { setError("无法安全保存本次修改请求；本次没有发送。请检查本页签存储后重试。"); return; }
    setPending(intent); void executeIntent(intent);
  };

  const retryPending = async () => {
    if (!pending || !actor || !canWrite || actorValue() !== actor) return;
    let files: File[] = [];
    if (pending.method === "media") {
      if (!uploadFiles.length || uploadFiles.length !== (pending.files?.length ?? 0)) { setError("请重新选择原请求中的同一批图片后，再按原请求重试。"); return; }
      const digests = await Promise.all(uploadFiles.map(digestFile));
      const matches = uploadFiles.every((file, index) => {
        const expected = pending.files?.[index];
        return expected && file.name === expected.name && file.size === expected.size && file.lastModified === expected.lastModified && file.type === expected.type && digests[index] === expected.sha256;
      });
      if (!matches) { setError("重新选择的图片与原请求不完全一致；为避免重复写入，不能重试。"); return; }
      files = uploadFiles;
    }
    void executeIntent(pending, files);
  };

  const runReview = (action: string, params: Record<string, unknown>, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return;
    submitReview(action, params);
  };

  const cancelAnalysis = () => {
    const runId = session.ai.run_id;
    if (!canWrite || !actor || actorValue() !== actor || !token(runId) || session.ai.status !== "running" || pending || invalidPending) return;
    if (!window.confirm("取消当前分析任务？会保留原始描述和已上传图片，不会自动重新启动。")) return;
    const intent: MutationIntent = { version: 1, actor, sessionId: session.session_id, key: newKey(), method: "cancel", body: { expected_version: session.version }, runId };
    if (!storeIntent(intent)) { setError("无法安全保存取消请求；本次没有发送。"); return; }
    setPending(intent); void executeIntent(intent);
  };

  const appendMedia = async (event: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(event.currentTarget.files ?? []); event.currentTarget.value = "";
    if (!editable || !files.length) return;
    if (files.length > 40 || files.some((file) => !file.size || file.size > 20 * 1024 * 1024) || files.reduce((sum, file) => sum + file.size, 0) > 300 * 1024 * 1024) {
      setError("图片数量、单文件大小或总大小超出入库限制（40 张 / 20 MiB / 300 MiB）。"); return;
    }
    const key = newKey();
    const fileIntent = await Promise.all(files.map(async (file) => ({ name: file.name, size: file.size, lastModified: file.lastModified, type: file.type, sha256: await digestFile(file) })));
    const intent: MutationIntent = { version: 1, actor, sessionId: session.session_id, key, method: "media", body: { expected_version: session.version, role: "detail" }, variantId: activeVariantId || null, files: fileIntent };
    if (!storeIntent(intent)) { setError("无法安全保存上传请求；本次没有发送。"); return; }
    setPending(intent); void executeIntent(intent, files);
  };

  const validateAndApply = async () => {
    if (!editable || session.status !== "review" || validationErrors.length || repairBlocked) return;
    if (warnings.length && !warningsConfirmed) return;
    const priorWarnings = warnings;
    const validateIntent: MutationIntent = { version: 1, actor, sessionId: session.session_id, key: newKey(), method: "validate", body: { expected_version: session.version } };
    if (!storeIntent(validateIntent)) { setError("无法安全保存校验请求；本次没有发送。"); return; }
    setPending(validateIntent); setBusy(true); mutationBusy.current = true;
    const generation = ++requestGeneration.current;
    try {
      const validatedPayload = await apiRequest(validatePath(session.session_id), { method: "POST", body: validateIntent.body, idempotencyKey: validateIntent.key });
      if (!live.current || generation !== requestGeneration.current || actorValue() !== actor) return;
      const validated = normalizeSession(validatedPayload, session.session_id);
      if (!validated) throw new Error("校验响应无法识别；原请求已保留，请重新读取核对。");
      onAdopt(validated); clearIntent(actor, session.session_id); setPending(null); setWarningsConfirmed(false);
      const nextErrors = errorCodes(validated); const nextWarnings = warningCodes(validated); const nextRepair = fieldRepairView(validated);
      const nextRepairBlocked = nextRepair?.invalid === true || rows(nextRepair?.issues).length > 0 || nextRepair?.upgrade_available === true || Number(nextRepair?.auto_change_count ?? 0) > 0;
      if (nextErrors.length || validated.status !== "review" || nextRepairBlocked) { setError("重新校验发现错误或当前状态不允许入库，请先按诊断修正。"); return; }
      if (nextWarnings.some((code) => !priorWarnings.includes(code))) { setError("重新校验发现新的警告。请查看更新后的诊断并再次明确确认。"); return; }
      if (nextWarnings.length && !warningsConfirmed) return;
      const applyIntent: MutationIntent = { version: 1, actor, sessionId: session.session_id, key: newKey(), method: "apply", body: { expected_version: validated.version, warnings_confirmed: nextWarnings.length > 0 } };
      if (!storeIntent(applyIntent)) { setError("无法安全保存入库请求；尚未执行入库。"); return; }
      setPending(applyIntent);
      const applied = await apiRequest(applyPath(session.session_id), { method: "POST", body: applyIntent.body, idempotencyKey: applyIntent.key });
      if (!live.current || generation !== requestGeneration.current || actorValue() !== actor) return;
      const data = object(unwrap(applied)); const productUrl = safeProductPath(data?.product_url);
      if (!data || typeof data.product_key !== "string" || !productUrl || typeof data.status !== "string") throw new Error("入库响应无法确认站内商品链接；请重新读取会话核对，原请求已保留。");
      clearIntent(actor, session.session_id); setPending(null); const result = { productKey: data.product_key, productUrl, cleanupWarning: data.cleanup_warning === true }; storeApplyResult(actor, session.session_id, result); setApplyResult(result);
    } catch (cause) {
      if (!live.current || generation !== requestGeneration.current || actorValue() !== actor) return;
      if (!uncertain(cause)) { clearIntent(actor, session.session_id); setPending(null); }
      setError(`${cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : "请求未完成。"}${uncertain(cause) ? " 原请求与幂等键已保留；先重新读取状态，确认后只能按原请求重试。" : ""}`);
    } finally { if (live.current && generation === requestGeneration.current && actorValue() === actor) { setBusy(false); mutationBusy.current = false; } }
  };

  const uploadInput = <label className="intake-field"><span>{pending?.method === "media" ? "重新选择原请求中的同一批图片" : "追加详情图"}</span><input type="file" accept="image/jpeg,image/png,image/webp" multiple disabled={busy || !canWrite || Boolean(pending && pending.method !== "media") || invalidPending} onChange={(event) => pending?.method === "media" ? setUploadFiles(Array.from(event.currentTarget.files ?? [])) : void appendMedia(event)} /></label>;
  const pages: Array<[number, string]> = [[1, "输入资料"], [2, "商品结构"], [3, "商品内容"], [4, "检查并入库"]];

  return <section className="intake-review-workbench" aria-label="商品入库审核工作台">
    <nav className="intake-review-steps" aria-label="入库四步">{pages.map(([number, label]) => <button key={number} type="button" aria-current={step === number ? "step" : undefined} onClick={() => setStep(number)}>{number}. {label}</button>)}</nav>
    {error && <p className="intake-alert" role="alert">{error}</p>}
    {invalidPending && <div className="intake-alert" role="alert">发现无法验证的待处理请求，已禁用所有写操作。请先重新读取服务端状态核对。<button type="button" onClick={() => void onRefresh()} disabled={busy}>重新读取状态</button></div>}
    {pending && <div className="intake-pending" role="status"><strong>有一项请求结果待核对</strong><p>请求正文、身份和幂等键已冻结。先重新读取服务端状态；必要时只能按同一请求重试。</p>
      {pending.method === "media" && uploadInput}
      <div className="intake-actions"><button type="button" className="intake-secondary" onClick={() => void onRefresh()} disabled={busy}>重新读取状态</button><button type="button" className="intake-primary" onClick={() => void retryPending()} disabled={busy || !canWrite || (pending.method === "media" && !uploadFiles.length)}>按原请求重试</button></div></div>}
    {applyResult && <div className="intake-proposal" role="status"><strong>商品已入库</strong><p>商品标识：{applyResult.productKey}</p><Link to={applyResult.productUrl}>打开商品详情</Link>{applyResult.cleanupWarning && <p className="intake-note">入库已完成，但临时素材清理仍需核对。</p>}</div>}
    {step === 1 && <Panel title="原始资料与分析建议"><p>原始描述只读保留。它不会自动进入正式字段或再次发送给模型。</p><pre className="intake-source-text">{session.natural_language || "（未填写描述）"}</pre><h3>VLM 分类候选（只读参考）</h3><p>{text(proposal?.product_type_candidate_label_es, text(proposal?.product_type_candidate, "暂无分类候选"))}</p><p>Proposal 来源：{session.proposal_source === "manual" ? "人工填写" : session.proposal_source || "未记录"} · AI 状态：{session.ai.status}</p>{session.ai.status === "running" && canWrite && <button type="button" disabled={busy || Boolean(pending)} onClick={cancelAnalysis}>取消当前分析任务</button>}<div className="intake-asset-grid">{assets.map((asset) => <figure key={asset.media_id}><img src={asset.thumbnail_url} alt="" /><figcaption>{asset.filename}<small>{asset.mime_type} · {asset.width} × {asset.height}px</small></figcaption></figure>)}</div></Panel>}
    {step === 2 && <StructurePanel session={session} styles={styles} assets={assets} selectedVariant={activeVariantId} setSelectedVariant={setSelectedVariant} editable={editable} manualAllowed={manualAllowed} onAction={runReview} uploadInput={uploadInput} />}
    {step === 3 && <ContentPanel session={session} styles={styles} editable={editable} onAction={runReview} />}
    {step === 4 && <CheckPanel session={session} canWrite={canWrite && !pending && !invalidPending} busy={busy} warningsConfirmed={warningsConfirmed} setWarningsConfirmed={setWarningsConfirmed} onRecover={() => {
      if (!canWrite || pending || invalidPending || !actorValue() || actorValue() !== actor) return;
      const intent: MutationIntent = { version: 1, actor, sessionId: session.session_id, key: newKey(), method: "recovery", body: { expected_version: session.version } };
      if (!storeIntent(intent)) { setError("无法安全保存返审请求；本次没有发送。"); return; }
      setPending(intent); void executeIntent(intent);
    }} onValidate={() => {
      if (!canWrite || pending || invalidPending) return;
      const intent: MutationIntent = { version: 1, actor, sessionId: session.session_id, key: newKey(), method: "validate", body: { expected_version: session.version } };
      if (!storeIntent(intent)) { setError("无法安全保存校验请求；本次没有发送。"); return; }
      setPending(intent); void executeIntent(intent);
    }} onApply={() => void validateAndApply()} onAction={runReview} onRefresh={onRefresh} />}
    <footer className="intake-footnote">商品正式写入仅在「确认并入库」后发生。AI 输出、人工修正和待补充记录均保留服务端审核状态；本页面不会自动批准或绕过校验。</footer>
  </section>;
}

function Panel({ title, children }: { title: string; children: ReactNode }) { return <section className="intake-session-card"><h2>{title}</h2>{children}</section>; }

function StructurePanel({ session, styles, assets, selectedVariant, setSelectedVariant, editable, manualAllowed, onAction, uploadInput }: { session: IntakeSession; styles: Style[]; assets: IntakeSession["media"]["assets"]; selectedVariant: string; setSelectedVariant: (value: string) => void; editable: boolean; manualAllowed: boolean; onAction: (action: string, params: Record<string, unknown>, confirmText?: string) => void; uploadInput: ReactNode }) {
  const [styleName, setStyleName] = useState(""); const [variantName, setVariantName] = useState(""); const [manual, setManual] = useState({ name_es: "", product_key_candidate: "", style_name: "", variant_name: "", product_type_key: "" });
  const variants = styles.flatMap((style) => rows(style.variants).filter((row): row is Variant => token(row.variant_id)).map((variant) => ({ style, variant })));
  const selected = variants.find((row) => row.variant.variant_id === selectedVariant);
  const proposal = object(session.proposal);
  if (!proposal) return <Panel title="商品结构">{manualAllowed && <><p>可恢复已有 Proposal 或创建人工草稿；人工填写不会调用模型。</p><button type="button" className="intake-primary" onClick={() => onAction("recover_proposal", {})} disabled={session.status === "draft" && session.ai.status === "idle"}>继续人工填写已有结果</button><h3>手动建立草稿</h3><div className="intake-grid">{(["name_es", "product_key_candidate", "style_name", "variant_name"] as const).map((key) => <label className="intake-field" key={key}><span>{({ name_es: "商品名称（西语）", product_key_candidate: "商品标识", style_name: "首个款式名称（西语）", variant_name: "首个变体名称（西语）" })[key]}</span><input value={manual[key]} maxLength={key === "product_key_candidate" || key === "style_name" ? 200 : key === "variant_name" ? 500 : 2000} pattern={key === "product_key_candidate" ? "[a-z0-9]+(-[a-z0-9]+)*" : undefined} onChange={(event) => setManual({ ...manual, [key]: event.target.value })} /></label>)}<label className="intake-field"><span>商品类型</span><select value={manual.product_type_key} onChange={(event) => setManual({ ...manual, product_type_key: event.target.value })}><option value="">请选择</option>{session.product_types.map((type) => <option key={type.product_type_key} value={type.product_type_key}>{type.label_es || type.product_type_key}</option>)}{rows(session.category_catalog).filter((item) => token(item.key) && !session.product_types.some((type) => type.product_type_key === item.key)).map((item) => <option key={String(item.key)} value={String(item.key)}>{text(item.label_es, text(item.label_zh, String(item.key)))}{item.adapter_available === false ? "（待补适配器）" : ""}</option>)}</select></label></div><button type="button" className="intake-primary" onClick={() => onAction("create_manual_proposal", manual)} disabled={!Object.values(manual).every((value) => value.trim()) || !/^[a-z0-9]+(-[a-z0-9]+)*$/.test(manual.product_key_candidate.trim())}>保存人工草稿并继续</button></>}</Panel>;
  return <Panel title="款式、变体与图片">
    <p>每个变体分别核对颜色、尺码、主图和详情图。对结构的更改由服务端按当前会话版本校验。</p>
    {editable && <div className="intake-actions"><input aria-label="新款式名称" placeholder="Style 名称（西语）" value={styleName} onChange={(event) => setStyleName(event.target.value)} /><button type="button" onClick={() => { onAction("create_style", { name_es: styleName }); setStyleName(""); }} disabled={!styleName.trim()}>新增款式</button><input aria-label="新变体名称" placeholder="Variant 名称" value={variantName} onChange={(event) => setVariantName(event.target.value)} /><button type="button" onClick={() => selected && onAction("create_variant", { style_id: selected.style.style_id, review_name: variantName })} disabled={!selected || !variantName.trim()}>在当前款式新增变体</button></div>}
    {!styles.length && <p className="muted">Proposal 尚无款式。请创建款式或恢复已有结果。</p>}
    <div className="intake-structure-grid"><div>{styles.map((style) => <article className="intake-structure-style" key={style.style_id}><header><strong>{text(style.name_es, style.style_id)}</strong>{editable && <div><button type="button" onClick={() => { const name = window.prompt("输入新的 Style 名称", text(style.name_es)); if (name?.trim()) onAction("rename_style", { style_id: style.style_id, name_es: name.trim() }); }}>重命名</button><button type="button" onClick={() => { const name = window.prompt("输入新 Variant 名称"); if (name?.trim()) onAction("create_variant", { style_id: style.style_id, review_name: name.trim() }); }}>新增变体</button><button type="button" onClick={() => onAction("delete_style", { style_id: style.style_id }, "删除此款式及其变体？此操作由服务端检查依赖。")}>删除</button></div>}</header>
      {rows(style.variants).map((raw) => { const variant = raw as Variant; return token(variant.variant_id) ? <div className="intake-variant-row" key={variant.variant_id}><button type="button" aria-pressed={selectedVariant === variant.variant_id} onClick={() => setSelectedVariant(variant.variant_id)}>{text(variant.review_name, variant.variant_id)}</button>{editable && <div><button type="button" onClick={() => { const name = window.prompt("输入新的 Variant 名称", text(variant.review_name)); if (name?.trim()) onAction("rename_variant", { variant_id: variant.variant_id, review_name: name.trim() }); }}>重命名</button><button type="button" onClick={() => { const to = window.prompt(`移至目标 Style ID：${styles.filter((item) => item.style_id !== style.style_id).map((item) => `${item.name_es} (${item.style_id})`).join("；")}`); if (token(to)) onAction("move_variant", { variant_id: variant.variant_id, to_style_id: to }); }}>移动</button><button type="button" onClick={() => onAction("delete_variant", { variant_id: variant.variant_id }, "删除此变体及其分配的媒体？服务端会校验是否允许。")}>删除</button><button type="button" onClick={() => { const name = window.prompt("新拆分变体名称"); if (name?.trim()) onAction("split_variant", { variant_id: variant.variant_id, new_review_name: name.trim() }); }}>拆分</button><button type="button" onClick={() => { const target = window.prompt(`合并到目标 Variant ID：${variants.filter((item) => item.variant.variant_id !== variant.variant_id).map((item) => `${item.variant.review_name} (${item.variant.variant_id})`).join("；")}`); if (token(target)) onAction("merge_variants", { source_variant_id: variant.variant_id, target_variant_id: target }, "合并会改变变体结构，请核对目标后继续。"); }}>合并到</button></div>}</div> : null; })}</article>)}</div>
      <div className="intake-media-editor">{selected ? <><h3>媒体 — {text(selected.variant.review_name, selected.variant.variant_id)}</h3>{uploadInput}
        {assets.map((asset) => { const heroIds = Array.isArray(selected.variant.hero_media_ids) ? selected.variant.hero_media_ids : []; const detailIds = Array.isArray(selected.variant.detail_media_ids) ? selected.variant.detail_media_ids : []; const isHero = heroIds.includes(asset.media_id); const isDetail = detailIds.includes(asset.media_id); return <figure className="intake-media-choice" key={asset.media_id}><img src={asset.thumbnail_url} alt="" /><figcaption><strong>{asset.filename}</strong><small>{isHero ? "主图" : isDetail ? "详情图" : "未采用"}</small><div>{editable && <><button type="button" onClick={() => onAction("assign_media", { variant_id: selected.variant.variant_id, media_id: asset.media_id, role: "hero" })} disabled={isHero}>设为主图</button><button type="button" onClick={() => onAction("assign_media", { variant_id: selected.variant.variant_id, media_id: asset.media_id, role: "detail" })} disabled={isDetail}>添加详情图</button>{isHero && <button type="button" onClick={() => onAction("unassign_media", { variant_id: selected.variant.variant_id, media_id: asset.media_id, role: "hero" })}>解绑主图</button>}{isDetail && <button type="button" onClick={() => onAction("unassign_media", { variant_id: selected.variant.variant_id, media_id: asset.media_id, role: "detail" })}>解绑详情图</button>}</>}</div></figcaption></figure>; })}
        <h4>当前分配顺序</h4>{(["hero", "detail"] as const).flatMap((role) => (Array.isArray(selected.variant[role === "hero" ? "hero_media_ids" : "detail_media_ids"]) ? selected.variant[role === "hero" ? "hero_media_ids" : "detail_media_ids"] as unknown[] : []).map((id, index, list) => typeof id === "string" ? <div key={`${role}-${id}`}><span>{role === "hero" ? "主图" : "详情图"} · {assets.find((asset) => asset.media_id === id)?.filename ?? id}</span>{editable && <><button type="button" disabled={index === 0} onClick={() => onAction("reorder_media", { variant_id: selected.variant.variant_id, media_id: id, role, position: index - 1 })}>上移</button><button type="button" disabled={index === list.length - 1} onClick={() => onAction("reorder_media", { variant_id: selected.variant.variant_id, media_id: id, role, position: index + 1 })}>下移</button></>}</div> : null))}<MediaBatchTools assets={assets} variants={variants} proposal={proposal} editable={editable} onAction={onAction} /></> : <>{uploadInput}<p className="muted">先追加图片到素材库；没有选中变体时，图片会保持未采用状态。</p></>}</div></div>
  </Panel>;
}

function ContentPanel({ session, styles, editable, onAction }: { session: IntakeSession; styles: Style[]; editable: boolean; onAction: (action: string, params: Record<string, unknown>, confirmText?: string) => void }) {
  const proposal = object(session.proposal);
  if (!proposal) return <Panel title="商品内容"><p>尚无审核稿。请先生成审核稿或转入人工填写。</p></Panel>;
  const productType = text(proposal.product_type_key);
  return <Panel title="商品内容与属性">
    <p>正式商品字段以西班牙语为主；原始入库描述保持隔离，不会自动复制到这些字段或重新发送给模型。</p>
    <TopEditor key={`name-${session.version}`} label="商品名称（name_es）" value={text(proposal.name_es)} action="edit_product_name" param="name_es" editable={editable} onAction={onAction} />
    <TopEditor key={`key-${session.version}`} label="商品标识候选（product_key_candidate）" value={text(proposal.product_key_candidate)} action="edit_product_key_candidate" param="product_key_candidate" editable={editable} onAction={onAction} />
    <TopEditor key={`hero-${session.version}`} label="初始主图版本名" value={text(proposal.initial_hero_version_name)} action="edit_initial_hero_version_name" param="initial_hero_version_name" editable={editable} onAction={onAction} />
    <div className="intake-field"><span>商品类型（Product Type）</span><p>{productType || "未提供"}</p>{editable && <ProductTypeSwitcher key={`ptype-${session.version}`} current={productType} session={session} onAction={onAction} />}</div>
    {text(proposal.product_type_candidate) && <p className="intake-note">VLM 类目候选参考：{text(proposal.product_type_candidate_label_es, text(proposal.product_type_candidate))} · 置信度 {text(proposal.product_type_confidence, "未提供")} · {text(proposal.product_type_match_status, "匹配状态未知")} {text(proposal.product_type_reason) && `· ${text(proposal.product_type_reason)}`}</p>}
    <section className="intake-content-section"><h3>商品（product）字段</h3>{rows(proposal.product_fields).length ? rows(proposal.product_fields).map((field, index) => <FieldEditor key={`product-${session.version}-${text(field.field_key, String(index))}`} field={field} scope="product" editable={editable} proposalSource={session.proposal_source} onAction={onAction} />) : <p className="muted">暂无字段。</p>}</section>
    {styles.map((style) => <section className="intake-content-section" key={style.style_id}><h3>Style：{text(style.name_es, style.style_id)}</h3>{rows(style.fields).map((field, index) => <FieldEditor key={`style-${session.version}-${text(field.field_key, String(index))}`} field={field} scope="style" styleId={style.style_id} editable={editable} proposalSource={session.proposal_source} onAction={onAction} />)}{rows(style.variants).map((raw) => { const variant = raw as Variant; return token(variant.variant_id) ? <article className="intake-content-section" key={variant.variant_id}><h4>变体：{text(variant.review_name, variant.variant_id)}</h4><div className="intake-grid"><DimensionEditor key={`color-${session.version}`} variant={variant} kind="color" label="颜色" editable={editable} onAction={onAction} /><DimensionEditor key={`size-${session.version}`} variant={variant} kind="size" label="尺码" editable={editable} onAction={onAction} /></div>{rows(variant.fields).map((field, index) => <FieldEditor key={`variant-${session.version}-${text(field.field_key, String(index))}`} field={field} scope="variant" variantId={variant.variant_id} editable={editable} proposalSource={session.proposal_source} onAction={onAction} />)}</article> : null; })}</section>)}
    <FieldRepairPanel repair={fieldRepairView(session)} styles={styles} editable={editable} onAction={onAction} />
  </Panel>;
}

function MediaBatchTools({ assets, variants, proposal, editable, onAction }: { assets: IntakeSession["media"]["assets"]; variants: Array<{ style: Style; variant: Variant }>; proposal: Record<string, unknown>; editable: boolean; onAction: (action: string, params: Record<string, unknown>, confirmText?: string) => void }) {
  const [mediaId, setMediaId] = useState(""); const [variantIds, setVariantIds] = useState<string[]>([]);
  const unused = Array.isArray(proposal.unused_media_ids) ? proposal.unused_media_ids.filter((id): id is string => typeof id === "string" && assets.some((asset) => asset.media_id === id)) : [];
  return <section className="intake-content-section"><h4>批量详情图与未采用图片</h4><p>同一张详情图可以添加到多个变体；批量操作不会设置主图。</p><div className="intake-actions"><select aria-label="批量详情图素材" value={mediaId} disabled={!editable} onChange={(event) => { setMediaId(event.target.value); setVariantIds([]); }}><option value="">选择素材</option>{assets.map((asset) => <option key={asset.media_id} value={asset.media_id}>{asset.filename}</option>)}</select><button type="button" disabled={!editable || !mediaId || !variantIds.length} onClick={() => { if (window.confirm(`将“${assets.find((asset) => asset.media_id === mediaId)?.filename ?? mediaId}”添加到 ${variantIds.length} 个所选变体的详情图？`)) onAction("assign_detail_media_batch", { media_id: mediaId, variant_ids: [...new Set(variantIds)] }); }}>添加到所选变体</button></div>{variants.map(({ style, variant }) => <label className="intake-bulk-option" key={variant.variant_id}><input type="checkbox" checked={variantIds.includes(variant.variant_id)} disabled={!editable || !mediaId} onChange={(event) => setVariantIds((prior) => event.target.checked ? [...new Set([...prior, variant.variant_id])] : prior.filter((id) => id !== variant.variant_id))} /><span>{text(style.name_es, style.style_id)} · {text(variant.review_name, variant.variant_id)}</span></label>)}{unused.length > 0 && <><h5>未采用图片排序</h5>{unused.map((id, index) => <div className="intake-actions" key={id}><span>{assets.find((asset) => asset.media_id === id)?.filename ?? id}</span><button type="button" disabled={!editable || index === 0} onClick={() => onAction("reorder_unused_media", { media_id: id, position: index - 1 })}>上移</button><button type="button" disabled={!editable || index === unused.length - 1} onClick={() => onAction("reorder_unused_media", { media_id: id, position: index + 1 })}>下移</button></div>)}</>}</section>;
}

function TopEditor({ label, value, action, param, editable, onAction }: { label: string; value: string; action: string; param: string; editable: boolean; onAction: (action: string, params: Record<string, unknown>) => void }) {
  const [draft, setDraft] = useState(value);
  return <label className="intake-field"><span>{label}</span><input value={draft} disabled={!editable} onChange={(event) => setDraft(event.target.value)} /><button type="button" disabled={!editable || draft === value} onClick={() => onAction(action, { [param]: draft })}>保存</button></label>;
}

function ProductTypeSwitcher({ current, session, onAction }: { current: string; session: IntakeSession; onAction: (action: string, params: Record<string, unknown>, confirmText?: string) => void }) {
  const [value, setValue] = useState(current);
  return <div className="intake-actions"><select aria-label="新商品类型" value={value} onChange={(event) => setValue(event.target.value)}><option value="">选择商品类型</option>{session.product_types.map((item) => <option value={item.product_type_key} key={item.product_type_key}>{item.label_es || item.product_type_key}</option>)}{Array.isArray(session.category_catalog) && rows(session.category_catalog).map((item) => token(item.key) && !session.product_types.some((row) => row.product_type_key === item.key) ? <option value={String(item.key)} key={String(item.key)}>{text(item.label_es, text(item.label_zh, String(item.key)))}{item.adapter_available === false ? "（兼容待补适配器）" : ""}</option> : null)}</select><button type="button" disabled={!value || value === current} onClick={() => onAction("switch_product_type", { product_type_key: value }, "切换商品类型会作废当前类型字段，并要求重新生成审核稿。确认继续？")}>应用类型</button></div>;
}

function FieldEditor({ field, scope, styleId, variantId, editable, proposalSource, onAction }: { field: Record<string, unknown>; scope: "product" | "style" | "variant"; styleId?: string; variantId?: string; editable: boolean; proposalSource: string | null; onAction: (action: string, params: Record<string, unknown>) => void }) {
  const key = text(field.field_key); const value = fieldDisplayText(field); const [draft, setDraft] = useState(value);
  const valueShapeValid = proposalSource === "manual" || parseValueJson(field.value_json) !== null;
  const tags = [typeof field.confidence === "string" && proposalSource !== "manual" ? `置信度 ${({ high: "高", medium: "中", low: "低" } as Record<string, string>)[field.confidence] ?? "中"}` : "", field.manually_edited === true ? "已人工修改" : "", ...(Array.isArray(field.warning_codes) ? field.warning_codes.map((code) => code === "manual_field_pending" ? "待填写" : "警告") : [])].filter(Boolean);
  return <div className="intake-field-row"><label className="intake-field"><span>{text(field.label_zh, key || "字段")} {tags.map((tag) => <small key={tag}>{tag} · </small>)}</span>{text(field.explanation_zh) && <small>{text(field.explanation_zh)}</small>}{Array.isArray(field.evidence) && field.evidence.length > 0 && <small>依据：{rows(field.evidence).map((item) => text(item.summary_zh)).filter(Boolean).join("；")}</small>}{!valueShapeValid && <small>字段原值格式无法识别；为防止覆盖，当前仅只读展示。</small>}<input value={draft} disabled={!editable || !valueShapeValid} onChange={(event) => setDraft(event.target.value)} /></label><button type="button" disabled={!editable || !valueShapeValid || draft === value || !key} onClick={() => {
    const value_json = editFieldValueJson(field.value_json, draft, proposalSource === "manual");
    onAction("edit_field", { field_key: key, value_json, scope, ...(scope === "style" ? { style_id: styleId } : {}), ...(scope === "variant" ? { variant_id: variantId } : {}) });
  }}>保存属性</button></div>;
}

function DimensionEditor({ variant, kind, label, editable, onAction }: { variant: Variant; kind: "color" | "size"; label: string; editable: boolean; onAction: (action: string, params: Record<string, unknown>) => void }) {
  const dimension = object(variant[kind]); const current = object(dimension?.current); const [code, setCode] = useState(text(current?.code)); const [labelEs, setLabelEs] = useState(text(current?.label_es)); const [notApplicable, setNotApplicable] = useState(!dimension || dimension.current === null);
  return <div className="intake-content-dimension"><strong>{label}（{kind}）</strong><p>当前：{current ? `${text(current.label_es, text(current.code))} (${text(current.code)})` : "不适用"}</p>{Boolean(dimension?.original_ai_value) && <small>原建议：{text(object(dimension?.original_ai_value)?.label_es, text(object(dimension?.original_ai_value)?.code))}</small>}{dimension?.manually_edited === true && <small>已人工修改</small>}{Array.isArray(dimension?.warning_codes) && dimension.warning_codes.length > 0 && <small>存在警告</small>}{editable && <div><label>code<input value={code} onChange={(event) => setCode(event.target.value)} /></label><label>label_es<input value={labelEs} onChange={(event) => setLabelEs(event.target.value)} /></label><label><input type="checkbox" checked={notApplicable} onChange={(event) => setNotApplicable(event.target.checked)} />不适用</label><button type="button" disabled={!notApplicable && (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(code.trim()) || !labelEs.trim())} onClick={() => onAction(`edit_variant_${kind}`, { variant_id: variant.variant_id, current: notApplicable ? null : { code: code.trim(), label_es: labelEs.trim() } })}>保存修正</button></div>}</div>;
}

function FieldRepairPanel({ repair, styles, editable, onAction }: { repair: Record<string, unknown> | null; styles: Style[]; editable: boolean; onAction: (action: string, params: Record<string, unknown>) => void }) {
  if (!repair) return null;
  const issues = rows(repair.issues); const targets = rows(repair.targets);
  const history = object(repair.history); const entries = rows(history?.entries);
  return <section className="intake-content-section"><h3>需要整理的字段</h3><p>可选补充项可延期处理；关键 SKU 与必填项仍须完成。原值会由服务端按所选动作保留来源记录。</p>{repair.invalid === true && <p role="alert">字段整理诊断不可用，请重新读取页面。</p>}{Number(repair.auto_change_count ?? 0) > 0 && <button type="button" disabled={!editable} onClick={() => onAction("auto_repair_fields", {})}>自动整理无歧义字段（{Number(repair.auto_change_count)} 项）</button>}{repair.upgrade_available === true && <button type="button" disabled={!editable} onClick={() => onAction("auto_repair_fields", {})}>更新通用规则并自动整理</button>}{issues.map((issue, index) => <FieldRepairIssue key={`${text(issue.field_key)}-${index}`} issue={issue} targets={targets} styles={styles} editable={editable} onAction={onAction} />)}{entries.length > 0 && <details><summary>已执行整理记录（{entries.length}）</summary><ul>{entries.map((entry, index) => <li key={index}>{text(entry.action)} · {text(entry.source_field_key, text(entry.field_key))} · {text(entry.reason, "已记录")}</li>)}</ul></details>}{!issues.length && !entries.length && Number(repair.auto_change_count ?? 0) <= 0 && <p>当前没有需要整理的字段。</p>}</section>;
}

function FieldRepairIssue({ issue, targets, styles, editable, onAction }: { issue: Record<string, unknown>; targets: Record<string, unknown>[]; styles: Style[]; editable: boolean; onAction: (action: string, params: Record<string, unknown>) => void }) {
  const allowed = Array.isArray(issue.allowed_actions) ? issue.allowed_actions.filter((action): action is string => typeof action === "string" && ["map", "note", "ignore", "defer"].includes(action)) : [];
  const [targetIndex, setTargetIndex] = useState("");
  const matched = targets.filter((target) => target.source_scope === issue.source_scope
    && (target.source_style_id || null) === (issue.source_style_id || null)
    && (target.source_variant_id || null) === (issue.source_variant_id || null)
    && target.source_field_key === issue.field_key);
  const owner = issue.source_scope === "style" ? styles.find((style) => style.style_id === issue.source_style_id)?.name_es : issue.source_scope === "variant" ? String(issue.source_variant_id ?? "变体") : "商品";
  const source: Record<string, unknown> = { source_scope: issue.source_scope, source_field_key: issue.field_key, action: "" };
  if (issue.source_style_id != null) source.source_style_id = issue.source_style_id;
  if (issue.source_variant_id != null) source.source_variant_id = issue.source_variant_id;
  const run = (action: string, target?: Record<string, unknown>) => onAction("resolve_field", { ...source, action, ...(target ? { target_scope: target.target_scope, target_field_key: target.target_field_key, ...(target.target_style_id ? { target_style_id: target.target_style_id } : {}), ...(target.target_variant_id ? { target_variant_id: target.target_variant_id } : {}) } : {}) });
  const originalField = object(issue.original_field);
  let originalValue = fieldDisplayText(originalField ?? {});
  if (!originalValue && Object.prototype.hasOwnProperty.call(issue, "value")) { try { originalValue = typeof issue.value === "string" ? issue.value : JSON.stringify(issue.value) ?? ""; } catch { originalValue = "（原始值不可展示）"; } }
  const targetLabel = (target: Record<string, unknown>) => `${text(target.target_label_zh, text(target.label_zh, "字段（名称未提供）"))} · ${text(target.target_scope) === "product" ? "商品级" : text(target.target_scope) === "style" ? `款式 ${text(target.target_style_id)}` : `变体 ${text(target.target_variant_id)}`}`;
  return <article className="intake-field-repair"><h4>{String(owner || issue.source_scope)} · {text(originalField?.label_zh, text(issue.field_key, "字段"))}</h4><p>{text(issue.message_zh, `字段整理问题（${text(issue.code, "unknown")}）`)}</p><p>原值：{originalValue || "（原始值为空或不可展示）"}</p>{allowed.includes("map") && <div className="intake-actions"><select value={targetIndex} onChange={(event) => setTargetIndex(event.target.value)} disabled={!editable}><option value="">选择合法目标</option>{matched.map((target) => <option key={targets.indexOf(target)} value={String(targets.indexOf(target))}>{targetLabel(target)}</option>)}</select><button type="button" disabled={!editable || targetIndex === ""} onClick={() => { const target = targets[Number(targetIndex)]; if (target) run("map", target); }}>确认映射</button></div>}{allowed.filter((action) => action !== "map").map((action) => <button type="button" key={action} disabled={!editable} onClick={() => run(action)}>{{ note: "保留为审核备注", ignore: "忽略并保留原值", defer: "稍后补充，继续入库" }[action]}</button>)}</article>;
}

function CheckPanel({ session, canWrite, busy, warningsConfirmed, setWarningsConfirmed, onRecover, onValidate, onApply, onAction, onRefresh }: { session: IntakeSession; canWrite: boolean; busy: boolean; warningsConfirmed: boolean; setWarningsConfirmed: (value: boolean) => void; onRecover: () => void; onValidate: () => void; onApply: () => void; onAction: (action: string, params: Record<string, unknown>) => void; onRefresh: () => Promise<void> }) {
  const errors = errorCodes(session); const warnings = warningCodes(session); const repair = fieldRepairView(session); const issues = rows(repair?.issues);
  const blocked = repair?.invalid === true || issues.length > 0 || repair?.upgrade_available === true || Number(repair?.auto_change_count ?? 0) > 0;
  const structure = Array.isArray(diagnostics(session).structure_issues) ? rows(diagnostics(session).structure_issues) : [];
  const missing = structure.filter((issue) => ["variant_missing_hero_media", "variant_missing_detail_media", "media_hero_missing", "media_insufficient_details"].includes(text(issue.code)) && token(issue.variant_id));
  const sourceSessionId = text(session.recovery?.source_session_id);
  return <Panel title="检查并入库"><div className="intake-summary-strip"><span>Style {rows(object(session.proposal)?.styles).length}</span><span>变体 {rows(object(session.proposal)?.styles).reduce((sum, style) => sum + rows(style.variants).length, 0)}</span><span>素材 {session.media.assets.length}</span><span>会话版本 {session.version}</span></div>
    {errors.length ? <div className="intake-alert" role="alert"><strong>错误（{errors.length}）</strong><ul>{errors.map((code) => <li key={code}>{diagnosticLabel(code)}</li>)}</ul></div> : <p>当前没有诊断错误。</p>}
    {warnings.length ? <div className="intake-note"><strong>警告（{warnings.length}）</strong><ul>{warnings.map((code) => <li key={code}>{diagnosticLabel(code)}</li>)}</ul></div> : <p>当前没有警告。</p>}
    {missing.length > 0 && <div className="intake-alert"><strong>待补图片</strong><ul>{missing.map((issue, index) => <li key={index}>{diagnosticLabel(text(issue.code))} · 变体 {text(issue.variant_id)}</li>)}</ul><p>前往「商品结构」为每个变体分配缺失的主图或详情图。</p></div>}
    {blocked && <div className="intake-alert"><strong>字段整理尚未完成</strong><p>{repair?.invalid ? "字段诊断不可用，请重新读取。" : `仍有 ${issues.length} 项待整理，或需要运行无歧义字段整理。`}</p><button type="button" onClick={() => onAction("auto_repair_fields", {})} disabled={!canWrite || busy || issues.length > 0}>自动整理无歧义字段</button></div>}
    {sourceSessionId && token(sourceSessionId) && <p>此审核稿来自失败入库返审：<Link to={`/intake/${encodeURIComponent(sourceSessionId)}`}>查看原会话</Link></p>}
    {session.status === "applying" && canWrite && <button type="button" disabled={busy} onClick={onRecover}>修正失败入库</button>}
    <div className="intake-actions"><button type="button" disabled={!canWrite || busy || session.status !== "review"} onClick={onValidate}>重新校验</button><button type="button" disabled={!canWrite || busy} onClick={() => void onRefresh()}>重新读取</button></div>
    {warnings.length > 0 && <label className="intake-consent"><input type="checkbox" checked={warningsConfirmed} onChange={(event) => setWarningsConfirmed(event.target.checked)} disabled={!canWrite || busy} /><span>我已查看上述警告，并确认继续。</span></label>}
    {!canWrite && <p className="intake-readonly">当前角色或会话状态不允许修改或入库。</p>}
    <button type="button" className="intake-primary" disabled={!canWrite || busy || session.status !== "review" || errors.length > 0 || blocked || (warnings.length > 0 && !warningsConfirmed)} onClick={onApply}>确认并入库</button>
  </Panel>;
}

function actorValue() { return document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? ""; }
