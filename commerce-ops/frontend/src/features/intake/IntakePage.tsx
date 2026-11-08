import { useCallback, useEffect, useRef, useState } from "react";
import type { ChangeEvent, FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { ApiError, apiRequest } from "../../shared/api/client";
import { ErrorState, LoadingState } from "../../shared/components/States";
import { IntakeReviewWorkbench } from "./IntakeReviewWorkbench";
import {
  createResponseSessionId, createRunId, createSessionId, normalizeSession, opaqueToken, parseAiIntent,
  parseCreateIntent, validateImageFacts, type AiIntent, type CreateIntent, type IntakeSession, type ProductType,
} from "./intakeDomain";
import "./intake.css";

const SESSION_API = "/api/v1/intake/sessions";
const MAX_FILES = 40;
const MAX_FILE_BYTES = 20 * 1024 * 1024;
const MAX_TOTAL_BYTES = 300 * 1024 * 1024;
const KEY_ROOT = "commerce-ops:intake:v1";
const roleCanWrite = () => ["admin", "editor", "publisher"].includes(document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase() ?? "");
const actorValue = () => document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? "";
const storageKey = (actor: string, type: string) => `${KEY_ROOT}:${type}:${encodeURIComponent(actor)}`;
const recentKey = (actor: string) => storageKey(actor, "recent-sessions");
const createPendingKey = (actor: string) => storageKey(actor, "create-pending");
const aiPendingKey = (actor: string, sessionId: string) => `${storageKey(actor, "ai-pending")}:${encodeURIComponent(sessionId)}`;
const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (item) => item.toString(16).padStart(2, "0")).join("");
const safeJson = (raw: string | null): unknown => { try { return raw ? JSON.parse(raw) : null; } catch { return null; } };

type FileRow = { key: string; file: File; issues: string[]; width: number | null; height: number | null };
type RecentSession = { sessionId: string; createdAt: string };
const statusLabels: Record<string, string> = {
  draft: "草稿", ai_running: "正在分析", review: "待人工审核", needs_regeneration: "需要重新生成",
  applying: "正在入库", applied: "已入库", abandoned: "已放弃",
};
const aiLabels: Record<string, string> = { idle: "未开始", running: "正在分析", success: "分析完成", failed: "分析失败", cancelled: "已取消", manual: "人工审核稿" };
const issueLabels: Record<string, string> = {
  format_unsupported: "格式不受支持（仅 JPEG、PNG、WebP）", decode_failed: "图片无法解码",
  dimensions_too_small: "最短边不足 800px", orientation_invalid: "横图不符合要求",
};
const friendlyError = (error: unknown) => error instanceof ApiError ? error.message : "请求未完成，请核对状态后重试。";
const isUncertain = (error: unknown) => !(error instanceof ApiError) || error.status === undefined
  || error.status >= 500 || error.status === 408 || error.status === 429;

function fileMeta(file: File) { return { name: file.name, size: file.size, lastModified: file.lastModified, type: file.type }; }
async function sha256(file: File) {
  const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}
async function readImage(file: File): Promise<{ width: number; height: number } | null> {
  if (!("Image" in window) || typeof URL.createObjectURL !== "function") return null;
  const url = URL.createObjectURL(file);
  try {
    return await new Promise((resolve) => {
      const image = new Image();
      image.onload = () => resolve({ width: image.naturalWidth, height: image.naturalHeight });
      image.onerror = () => resolve(null);
      image.src = url;
    });
  } finally { URL.revokeObjectURL(url); }
}
async function validateFile(file: File, key: string): Promise<FileRow> {
  const dimensions = ["image/jpeg", "image/png", "image/webp"].includes(file.type) ? await readImage(file) : null;
  return { key, file, width: dimensions?.width ?? null, height: dimensions?.height ?? null,
    issues: validateImageFacts({ mimeType: file.type, decoded: Boolean(dimensions), width: dimensions?.width ?? 0, height: dimensions?.height ?? 0 }) };
}
function pendingCreate(actor: string): CreateIntent | null {
  try { return parseCreateIntent(sessionStorage.getItem(createPendingKey(actor)), actor); } catch { return null; }
}
function storeCreate(intent: CreateIntent): boolean {
  try {
    const value = JSON.stringify(intent);
    const key = createPendingKey(intent.actor);
    sessionStorage.setItem(key, value);
    return sessionStorage.getItem(key) === value;
  } catch { return false; }
}
function clearCreate(actor: string) { try { sessionStorage.removeItem(createPendingKey(actor)); } catch { /* Preserve pending state when storage is blocked. */ } }
function recentSessions(actor: string): RecentSession[] {
  const value = safeJson((() => { try { return sessionStorage.getItem(recentKey(actor)); } catch { return null; } })());
  if (!Array.isArray(value)) return [];
  return value.flatMap((row) => row && typeof row === "object" && opaqueToken(row.sessionId) && typeof row.createdAt === "string"
    ? [{ sessionId: row.sessionId as string, createdAt: row.createdAt }] : []).slice(0, 12);
}
function rememberSession(actor: string, sessionId: string) {
  const next = [{ sessionId, createdAt: new Date().toISOString() }, ...recentSessions(actor).filter((item) => item.sessionId !== sessionId)].slice(0, 12);
  try { sessionStorage.setItem(recentKey(actor), JSON.stringify(next)); } catch { /* Recent links are convenience only. */ }
}
function storeAiIntent(intent: AiIntent): boolean {
  try {
    const key = aiPendingKey(intent.actor, intent.sessionId);
    const value = JSON.stringify(intent);
    sessionStorage.setItem(key, value);
    return sessionStorage.getItem(key) === value;
  } catch { return false; }
}
function readAiIntent(actor: string, sessionId: string): AiIntent | null {
  try { return parseAiIntent(sessionStorage.getItem(aiPendingKey(actor, sessionId)), actor, sessionId); } catch { return null; }
}
function clearAiIntent(actor: string, sessionId: string) { try { sessionStorage.removeItem(aiPendingKey(actor, sessionId)); } catch { /* Keep unresolved AI request frozen. */ } }

async function postCreate(form: FormData, key: string): Promise<unknown> {
  const path = `${SESSION_API}`;
  const url = new URL(path, window.location.origin);
  if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/")) throw new ApiError({ code: "invalid_api_path", message: "请求地址不属于当前站点 API。" });
  const headers = new Headers({ Accept: "application/json", "X-CSRF-Token": document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content ?? "", "Idempotency-Key": key });
  let response: Response;
  try { response = await fetch(url, { method: "POST", credentials: "same-origin", redirect: "error", headers, body: form }); }
  catch { throw new ApiError({ code: "network_error", message: "无法连接服务；请求结果需要核对。" }); }
  let payload: unknown;
  try { payload = await response.json(); } catch { throw new Error("服务响应无法读取；请求结果需要核对。"); }
  if (!response.ok || (payload && typeof payload === "object" && "error" in payload)) {
    const error = payload && typeof payload === "object" && "error" in payload && payload.error && typeof payload.error === "object"
      ? payload.error as Record<string, unknown> : null;
    const code = typeof error?.code === "string" ? error.code : "request_failed";
    const reason = error?.details && typeof error.details === "object" && "reason" in error.details && typeof error.details.reason === "string"
      ? error.details.reason : "";
    throw new ApiError({ code, status: response.status, message: response.status >= 500 || response.status === 408 || response.status === 429
      ? "服务暂时无法确认请求结果，请核对会话后再继续。"
      : code === "forbidden" && reason === "csrf_expired"
        ? "页面安全校验已过期；本次请求已被拒绝，不会自动重试。当前描述和图片仍保留在本页。请先复制描述并保留原图，刷新页面后重新填写、选择图片，再手动重试。"
        : "请求未完成，请检查内容并重试。" });
  }
  return payload;
}

function loadImageState(rows: FileRow[]) {
  return rows.length > 0 && rows.every((row) => row.issues.length === 0);
}

function NewIntake({ actor }: { actor: string }) {
  const navigate = useNavigate();
  const [pending, setPending] = useState<CreateIntent | null>(() => actor ? pendingCreate(actor) : null);
  const [description, setDescription] = useState(() => pending?.description ?? "");
  const [files, setFiles] = useState<FileRow[]>([]);
  const [processingFiles, setProcessingFiles] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [recent, setRecent] = useState<RecentSession[]>(() => actor ? recentSessions(actor) : []);
  const canWrite = roleCanWrite() && Boolean(actor);
  const fileInput = useRef<HTMLInputElement>(null);
  const addSequence = useRef(0);

  const addFiles = async (incoming: FileList | File[]) => {
    const selection = Array.from(incoming);
    if (!selection.length) return;
    const all = [...files, ...selection];
    if (all.length > MAX_FILES) { setError(`单批最多选择 ${MAX_FILES} 张图片。`); return; }
    if (selection.some((file) => !file.size || file.size > MAX_FILE_BYTES)
      || files.reduce((sum, row) => sum + row.file.size, 0) + selection.reduce((sum, file) => sum + file.size, 0) > MAX_TOTAL_BYTES) {
      setError("请检查图片是否为空、超过单张 20 MiB 或本批超过 300 MiB。"); return;
    }
    const sequence = ++addSequence.current;
    setProcessingFiles(true); setError("");
    const rows = await Promise.all(selection.map((file) => validateFile(file, `${sequence}-${newKey()}`)));
    if (sequence !== addSequence.current) return;
    setFiles((prior) => [...prior, ...rows]); setProcessingFiles(false);
  };

  const ready = canWrite && !busy && !processingFiles && description.trim().length > 0 && loadImageState(files);
  const retryMatches = useCallback(async (intent: CreateIntent) => {
    if (description !== intent.description || files.length !== intent.files.length || files.some((row, index) => {
      const expected = intent.files[index]; const actual = fileMeta(row.file);
      return !expected || JSON.stringify(actual) !== JSON.stringify({ name: expected.name, size: expected.size, lastModified: expected.lastModified, type: expected.type }) || row.issues.length > 0;
    })) return false;
    const hashes = await Promise.all(files.map((row) => sha256(row.file)));
    return hashes.every((hash, index) => hash === intent.files[index]?.sha256);
  }, [description, files]);

  const checkCreate = async () => {
    if (!pending || !actor || actorValue() !== actor || busy) return;
    setBusy(true); setError(""); setStatus("正在读取服务端状态；本操作只读，不会重新提交图片。");
    try {
      const id = await createSessionId(actor, pending.key);
      const data = normalizeSession(await apiRequest(`${SESSION_API}/${encodeURIComponent(id)}`), id);
      if (!data) throw new Error("读取结果无法确认请求对应的会话。");
      rememberSession(actor, id); clearCreate(actor); setPending(null); setRecent(recentSessions(actor)); navigate(`/intake/${encodeURIComponent(id)}`);
    } catch (cause) { setError(`${friendlyError(cause)} 如请求未找到，请重新选择同一批图片后使用原请求重试。`); }
    finally { setBusy(false); }
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!ready || !actor || actorValue() !== actor) return;
    if (!loadImageState(files)) { setError("所有图片均须通过格式、尺寸和方向检查。"); return; }
    setBusy(true); setError(""); setStatus("正在检查待提交文件…");
    let submittedIntent: CreateIntent | null = pending;
    try {
      const digests = await Promise.all(files.map((row) => sha256(row.file)));
      let intent: CreateIntent;
      if (pending) {
        intent = pending;
        const matches = await retryMatches(intent);
        if (!matches) throw new Error("未找到与待确认请求完全相同的描述与图片；为避免重复创建，暂不能提交新的请求。");
      } else {
        intent = { version: 1, actor, description, files: files.map((row, index) => ({ ...fileMeta(row.file), sha256: digests[index]! })), key: newKey() };
        if (!storeCreate(intent)) throw new Error("无法安全保存待处理请求，本次未发送。请检查本页签存储后重试。");
        submittedIntent = intent; setPending(intent);
      }
      submittedIntent = intent;
      const body = new FormData(); body.set("description", intent.description);
      files.forEach((row) => body.append("files", row.file, row.file.name));
      setStatus(pending ? "按原幂等键重试同一请求…" : "正在创建入库会话…");
      const result = await postCreate(body, intent.key);
      if (actorValue() !== actor) return;
      const sessionId = createResponseSessionId(result);
      if (!sessionId) throw new Error("服务响应未提供有效会话标识；原请求已保留，请核对后再继续。");
      const data = result && typeof result === "object" && "data" in result ? (result as { data?: Record<string, unknown> }).data : null;
      const filesOut = data?.files && typeof data.files === "object" ? data.files as Record<string, unknown> : {};
      const accepted = Array.isArray(filesOut.accepted) ? filesOut.accepted : [];
      const duplicates = Array.isArray(filesOut.duplicates) ? filesOut.duplicates : [];
      const rejected = Array.isArray(filesOut.rejected) ? filesOut.rejected : [];
      rememberSession(actor, sessionId); setRecent(recentSessions(actor)); clearCreate(actor); setPending(null);
      if (!accepted.length && !duplicates.length && rejected.length) {
        setError("所有图片都未通过服务端入库门禁，未进入可用媒体会话。请按原因调整后重新提交。"); setStatus("未创建可用的媒体素材"); return;
      }
      setStatus("会话已创建，正在读取服务端分析状态…"); navigate(`/intake/${encodeURIComponent(sessionId)}`);
    } catch (cause) {
      if (actorValue() !== actor) return;
      if (submittedIntent && isUncertain(cause)) setPending(submittedIntent);
      else if (cause instanceof ApiError && !isUncertain(cause)) { clearCreate(actor); setPending(null); }
      setError(`${friendlyError(cause)}${isUncertain(cause) ? " 原请求与幂等键已保留；请先核对会话，或选择同一批图片按原请求重试。" : ""}`);
      setStatus(isUncertain(cause) ? "创建结果待核对" : "创建未完成");
    } finally { if (actorValue() === actor) setBusy(false); }
  };

  const handleFiles = (event: ChangeEvent<HTMLInputElement>) => {
    if (event.target.files) void addFiles(event.target.files);
    event.target.value = "";
  };
  const removeFile = (key: string) => { if (!pending) setFiles((prior) => prior.filter((row) => row.key !== key)); };

  return (
    <main className="shell main intake-page" id="main" tabIndex={-1}>
      <header className="intake-heading"><h1>新建商品入库</h1></header>
      {error && <p className="intake-alert" role="alert">{error}</p>}
      {status && <p className="intake-status" role="status" aria-live="polite">{status}</p>}
      {!canWrite && <p className="intake-readonly" role="note">当前身份没有商品写入权限，页面仅供查看。</p>}
      <form className="intake-form" onSubmit={(event) => void submit(event)}>
        <section className="intake-panel" aria-labelledby="intake-description-title">
          <span className="intake-step">01</span><div><h2 id="intake-description-title">描述商品</h2><p>中文或西班牙语均可；正式字段会在审核工作台核对。</p></div>
          <label className="intake-field"><span>商品描述 <b>必填</b></span><textarea value={description} onChange={(event) => setDescription(event.target.value)} maxLength={4000} rows={5} required disabled={!canWrite || busy || Boolean(pending)} placeholder="例如：女士亚麻衬衫，V 领，宽松版型……" /></label>
        </section>
        <section className="intake-panel" aria-labelledby="intake-images-title">
          <span className="intake-step">02</span><div><h2 id="intake-images-title">选择商品所有变体的主图</h2><p>JPEG / PNG / WebP；最短边至少 800px，只允许方图或竖图。最多 40 张。</p></div>
          <label className={`intake-drop ${pending ? "is-locked" : ""}`}>
            <input ref={fileInput} type="file" multiple accept="image/jpeg,image/png,image/webp" onChange={handleFiles} disabled={!canWrite || busy} />
            <span>{pending ? "重新选择原请求中的同一批图片" : "点击选择图片"}</span><small>文件只提交至本地入库 API；启动分析时会单独确认模型调用。</small>
          </label>
          {files.length > 0 && <ul className="intake-file-list" aria-label="已选图片及逐文件检查结果">{files.map((row) => <li key={row.key}>
            <span><strong>{row.file.name}</strong><small>{Math.ceil(row.file.size / 1024)} KB{row.width ? ` · ${row.width} × ${row.height}px` : ""}</small></span>
            <span className={row.issues.length ? "intake-bad" : "intake-good"}>{row.issues.length ? row.issues.map((issue) => issueLabels[issue] ?? "无法验证").join("；") : "规格通过"}</span>
            {!pending && <button type="button" className="intake-link-button" onClick={() => removeFile(row.key)} disabled={busy}>移除</button>}
          </li>)}</ul>}
          {processingFiles && <p className="intake-status">正在读取图片规格…</p>}
        </section>
        {pending && <section className="intake-pending" aria-labelledby="intake-pending-title">
          <h2 id="intake-pending-title">上一次创建结果需要核对</h2><p>已保存该请求的描述、文件指纹和幂等键；原图片未写入浏览器存储。请先核对服务端状态，或重新选择完全相同的图片后按原请求重试。</p>
          <div className="intake-actions"><button type="button" onClick={() => void checkCreate()} disabled={busy}>只读核对会话</button>
            <button type="submit" disabled={busy || processingFiles || !description.trim() || !loadImageState(files)}>选择同一批图片后重试</button></div>
        </section>}
        {!pending && <div className="intake-actions"><button className="intake-primary" type="submit" disabled={!ready}>{busy ? "正在提交…" : "创建入库会话"}</button><button type="button" className="intake-secondary" onClick={() => { setDescription(""); setFiles([]); setError(""); setStatus(""); }} disabled={busy || processingFiles}>清空选择</button></div>}
      </form>
      <section className="intake-recent" aria-labelledby="intake-recent-title"><div><h2 id="intake-recent-title">最近会话</h2><p>仅此浏览器记录，不是完整服务端任务列表。可通过链接恢复同一会话。</p></div>
        {recent.length ? <ul>{recent.map((item) => <li key={item.sessionId}><Link to={`/intake/${encodeURIComponent(item.sessionId)}`}>继续会话 {item.sessionId}</Link><time>{new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(new Date(item.createdAt))}</time></li>)}</ul> : <p className="muted">此浏览器还没有最近创建的入库会话。</p>}
      </section>
    </main>
  );
}

function SessionIntake({ sessionId, actor }: { sessionId: string; actor: string }) {
  const [session, setSession] = useState<IntakeSession | null>(null);
  const [loadError, setLoadError] = useState("");
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [productTypeKey, setProductTypeKey] = useState<string | null>(null);
  const [aiConsent, setAiConsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [writeError, setWriteError] = useState("");
  const [pendingAi, setPendingAi] = useState<AiIntent | null>(() => actor ? readAiIntent(actor, sessionId) : null);
  const [invalidAi, setInvalidAi] = useState(() => Boolean(actor && (() => { try { return sessionStorage.getItem(aiPendingKey(actor, sessionId)) && !readAiIntent(actor, sessionId); } catch { return false; } })()));
  const generation = useRef(0);
  const busyRef = useRef(false);
  const actorRef = useRef(actor);
  const controllerRef = useRef<AbortController | null>(null);

  const load = useCallback(async (manual = false) => {
    controllerRef.current?.abort();
    const controller = new AbortController(); controllerRef.current = controller;
    const currentGeneration = ++generation.current;
    const currentActor = actor;
    if (manual) setRefreshing(true);
    try {
      const data = normalizeSession(await apiRequest(`${SESSION_API}/${encodeURIComponent(sessionId)}`, { signal: controller.signal }), sessionId);
      if (currentGeneration !== generation.current || actorValue() !== currentActor || actorRef.current !== currentActor) return;
      if (!data) throw new Error("会话返回格式无法识别，请刷新后重试。");
      setSession(data); setLoadError(""); setProductTypeKey((prior) => prior && data.product_types.some((row) => row.product_type_key === prior)
        ? prior : data.product_types.find((row) => row.product_type_key === "ai-unclassified")?.product_type_key ?? data.product_types[0]?.product_type_key ?? null);
      setLoading(false); setRefreshing(false);
      const intent = actor ? readAiIntent(actor, sessionId) : null;
      setPendingAi(intent); setInvalidAi(Boolean(actor && (() => { try { return sessionStorage.getItem(aiPendingKey(actor, sessionId)); } catch { return null; } })()) && !intent);
      if (intent && data.ai.run_id === intent.runId) { clearAiIntent(actor, sessionId); setPendingAi(null); setInvalidAi(false); }
      rememberSession(actor, sessionId);
    } catch (error) {
      if (controller.signal.aborted || currentGeneration !== generation.current || actorValue() !== currentActor) return;
      setLoadError(friendlyError(error)); setLoading(false); setRefreshing(false);
    }
  }, [actor, sessionId]);

  useEffect(() => {
    let active = true;
    actorRef.current = actor;
    void Promise.resolve().then(() => { if (active) void load(); });
    return () => { active = false; generation.current += 1; controllerRef.current?.abort(); };
  }, [actor, load, sessionId]);

  const running = session?.status === "ai_running" || session?.ai.status === "running";
  useEffect(() => {
    if (!running) return undefined;
    const timer = window.setInterval(() => { void load(false); }, 3000);
    return () => window.clearInterval(timer);
  }, [load, running]);

  const canWrite = roleCanWrite() && Boolean(actor) && actorValue() === actor && session?.capabilities.includes("product.write") === true;
  const canInvokeAi = canWrite && session?.capabilities.includes("ai.invoke") === true;
  const startable = Boolean(session && ["draft", "review", "needs_regeneration"].includes(session.status) && !running && canInvokeAi);
  const productTypes: ProductType[] = session?.product_types ?? [];

  const startAnalysis = async () => {
    if (!session || !startable || !aiConsent || busyRef.current || actorValue() !== actor || !actor) return;
    setBusy(true); busyRef.current = true; setWriteError("");
    const retry = pendingAi;
    const body = retry?.body ?? { expected_version: session.version, product_type_key: productTypeKey };
    if (retry && (retry.body.expected_version !== session.version || retry.body.product_type_key !== productTypeKey)) {
      setWriteError("待确认请求版本或分类与当前会话不同。先刷新核对；不会自动替换原请求。"); setBusy(false); busyRef.current = false; return;
    }
    const key = retry?.key ?? newKey();
    const runId = retry?.runId ?? await createRunId(actor, key);
    const intent: AiIntent = { version: 1, actor, sessionId, key, body, runId };
    if (!storeAiIntent(intent)) { setWriteError("无法安全保存本次分析授权与请求；本次没有调用模型。"); setBusy(false); busyRef.current = false; return; }
    setPendingAi(intent); setAiConsent(false);
    try {
      const result = await apiRequest(`${SESSION_API}/${encodeURIComponent(sessionId)}/ai-runs`, { method: "POST", body, idempotencyKey: key });
      if (actorValue() !== actor || actorRef.current !== actor) return;
      const next = normalizeSession(result, sessionId);
      if (!next) throw new Error("分析请求已发送，但服务端状态无法确认；请刷新核对，会保留同一请求。 ");
      setSession(next); clearAiIntent(actor, sessionId); setPendingAi(null); setInvalidAi(false); setWriteError("");
    } catch (error) {
      if (actorValue() !== actor || actorRef.current !== actor) return;
      if (!isUncertain(error)) { clearAiIntent(actor, sessionId); setPendingAi(null); }
      setWriteError(`${isUncertain(error) ? "分析结果待核对；原请求已保留。" : "分析未启动。"} ${friendlyError(error)}`);
    } finally { if (actorValue() === actor && actorRef.current === actor) { setBusy(false); busyRef.current = false; } }
  };

  if (!opaqueToken(sessionId)) return <main id="main" tabIndex={-1} className="shell main intake-page"><ErrorState>会话标识无效，请从商品入库页面重新进入。</ErrorState><Link to="/intake">返回商品入库</Link></main>;
  if (loading) return <main id="main" tabIndex={-1} className="shell main intake-page"><LoadingState>正在恢复入库会话…</LoadingState></main>;
  if (loadError || !session) return <main id="main" tabIndex={-1} className="shell main intake-page"><header className="intake-heading"><h1>恢复入库会话</h1><p className="intake-alert" role="alert">{loadError || "会话暂不可用。"}</p></header><button type="button" onClick={() => void load(true)} disabled={refreshing}>{refreshing ? "正在读取…" : "重新读取会话"}</button><p><Link to="/intake">返回新建入库</Link></p></main>;

  const aiLabel = aiLabels[session.ai.status] ?? `未知状态（${session.ai.status}）`;
  const sessionLabel = statusLabels[session.status] ?? `未知状态（${session.status}）`;
  const proposalName = session.proposal && typeof session.proposal.name_es === "string" ? session.proposal.name_es : "";
  return <main className="shell main intake-page" id="main" tabIndex={-1}>
    <header className="intake-heading"><Link to="/intake" className="intake-back">← 商品入库</Link>
      <h1>{proposalName || "商品入库会话"}</h1><p className="muted">会话 {session.session_id} · {sessionLabel}</p>
    </header>
    <section className="intake-session-card" aria-labelledby="intake-ai-status-title">
      <div className="intake-session-top"><div><span className={`intake-status-pill ${running ? "is-running" : session.ai.status === "success" || session.ai.status === "manual" ? "is-ready" : ""}`}>{aiLabel}</span>
        <h2 id="intake-ai-status-title">分析与会话状态</h2></div><button type="button" className="intake-secondary" onClick={() => void load(true)} disabled={refreshing || busy}>{refreshing ? "正在读取…" : "重新读取状态"}</button></div>
      <dl className="intake-facts"><div><dt>会话版本</dt><dd>{session.version}</dd></div><div><dt>运行标识</dt><dd>{session.ai.run_id || "尚无分析任务"}</dd></div>
        <div><dt>模型</dt><dd>{session.ai.model || "未记录"}</dd></div><div><dt>输入图片</dt><dd>{session.media.assets.length} 张</dd></div></dl>
      {session.ai.started_at && <p className="muted">开始时间：{session.ai.started_at}</p>}
      {session.ai.errors.length > 0 && <div className="intake-alert" role="alert">{session.ai.errors.map((item, index) => <p key={`${item}-${index}`}>{item}</p>)}</div>}
      {session.ai.warnings.length > 0 && <div className="intake-note">{session.ai.warnings.map((item, index) => <p key={`${item}-${index}`}>{item}</p>)}</div>}
      {running && <p className="intake-status" role="status" aria-live="polite">正在读取异步任务状态；刷新页面后仍可从同一会话恢复，不会自动再次调用模型。</p>}
      {pendingAi && !running && <div className="intake-pending"><strong>上次分析请求结果待核对</strong><p>请求正文和幂等键已按当前身份保留。重新读取会话后，只能按原请求重试。</p></div>}
      {invalidAi && <p className="intake-alert" role="alert">找到无法验证的待处理分析请求，已禁用重试。请先核对会话状态。</p>}
      {session.status === "review" && session.ai.status === "success" && session.proposal && <div className="intake-proposal"><strong>审核稿已生成，待人工审核</strong><p>分析成功不代表审核完成，也不会自动写入商品主数据。</p><Link to={`/intake/${encodeURIComponent(session.session_id)}`} aria-label="继续打开此审核稿会话">继续打开此会话审核</Link></div>}
      {!session.proposal && session.ai.status === "success" && <p className="intake-note">已记录分析完成，但当前投影未提供审核稿；请重新读取核对。不会标记为审核完成。</p>}
    </section>
    {session.status !== "applied" && <section className="intake-session-card" aria-labelledby="intake-analysis-title"><h2 id="intake-analysis-title">按需启动分析</h2>
      {!canInvokeAi && <p className="intake-readonly">当前身份或会话能力不允许调用 AI。现有状态仍可只读查看。</p>}
      {canInvokeAi && !running && <><label className="intake-field"><span>Product Type</span><select value={productTypeKey ?? ""} onChange={(event) => setProductTypeKey(event.target.value || null)} disabled={!startable || busy || Boolean(pendingAi)}>
        <option value="">自动分类</option>{productTypes.map((item) => <option key={item.product_type_key} value={item.product_type_key}>{item.product_type_key === "ai-unclassified" ? "自动分类" : item.label_es || item.product_type_key}</option>)}
      </select></label>
        {productTypes.length === 0 && <p className="intake-alert" role="alert">Product Type 目录未返回，不能启动分析。</p>}
        <label className="intake-consent"><input type="checkbox" checked={aiConsent} onChange={(event) => setAiConsent(event.target.checked)} disabled={!startable || busy || invalidAi} />
          <span>我授权本次将此会话中的商品描述与图片发送给已配置模型进行分析；结果仅生成待人工审核的 Proposal。</span></label>
        <div className="intake-actions"><button type="button" className="intake-primary" onClick={() => void startAnalysis()} disabled={!startable || !aiConsent || busy || invalidAi}>{pendingAi ? "按原请求重试分析" : "调用模型生成审核稿"}</button>
          {!startable && !running && <span className="muted">会话状态不支持启动新任务，或缺少 AI 调用权限。</span>}</div>
        {writeError && <p className="intake-alert" role="alert">{writeError}</p>}
      </>}
    </section>}
    <IntakeReviewWorkbench session={session} actor={actor} canWrite={canWrite} onAdopt={(next) => { if (actorValue() === actor && actorRef.current === actor) setSession(next); }} onRefresh={() => load(true)} />
  </main>;
}

export function IntakeSessionPage({ sessionId }: { sessionId: string }) {
  const actor = actorValue();
  return <SessionIntake key={`${actor}:${sessionId}`} actor={actor} sessionId={sessionId} />;
}

export function IntakePage() {
  const location = useLocation();
  const actor = actorValue();
  const pathMatch = location.pathname.match(/^\/intake\/([^/]+)\/?$/);
  let sessionId = "";
  try { sessionId = pathMatch?.[1] ? decodeURIComponent(pathMatch[1]) : ""; } catch { /* Invalid path remains on the create route. */ }
  return sessionId ? <IntakeSessionPage key={`${actor}:${sessionId}`} sessionId={sessionId} /> : <NewIntake key={actor} actor={actor} />;
}
