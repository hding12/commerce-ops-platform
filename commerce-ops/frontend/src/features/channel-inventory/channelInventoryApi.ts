import type { ChannelAccount, JsonRecord, Plan } from "./channelInventoryModel";

export class ChannelInventoryError extends Error {
  status?: number;
  code?: string;
  reason?: string;
  unknown: boolean;
  constructor(message: string, options: { status?: number; code?: string; reason?: string; unknown?: boolean } = {}) {
    super(message); this.name = "ChannelInventoryError"; this.status = options.status; this.code = options.code; this.reason = options.reason; this.unknown = options.unknown === true;
  }
}
const base = "/api/v1/channel/inventory/accounts";
const accountPath = (account: string) => `${base}/${encodeURIComponent(account)}`;
const csrfToken = () => typeof document === "undefined" ? "" : document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content || "";
export function newChannelInventoryKey() {
  if (!globalThis.crypto?.getRandomValues) throw new Error("当前浏览器无法安全提交请求，请更新浏览器后重试。");
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
  return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}
// Coalesce renewal across the three account readers; no inventory mutation is retried.
let csrfRefresh: Promise<boolean> | undefined;
async function renewCsrf(previous: string): Promise<boolean> {
  if (csrfToken() && csrfToken() !== previous) return true;
  if (!csrfRefresh) csrfRefresh = (async () => {
    try {
      const response = await fetch(window.location.href, { credentials: "same-origin", cache: "no-store", redirect: "error", headers: { Accept: "text/html" } });
      if (!response.ok || new URL(response.url || window.location.href).origin !== window.location.origin) return false;
      const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
      const token = parsed.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content;
      const current = document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]');
      if (!current || !token || token === previous) return false;
      current.content = token;
      return true;
    } catch { return false; }
  })().finally(() => { csrfRefresh = undefined; });
  return csrfRefresh;
}
export async function channelInventoryRequest<T extends JsonRecord>(url: string, options: { method?: "GET" | "POST"; body?: unknown; key?: string; signal?: AbortSignal; background?: boolean; csrfRetried?: boolean } = {}): Promise<T> {
  const method = options.method || "GET";
  const headers = new Headers();
  if (method === "POST") {
    if (options.background) headers.set("Prefer", "respond-async");
    headers.set("Content-Type", "application/json");
    headers.set("X-CSRF-Token", csrfToken());
    headers.set("Idempotency-Key", options.key || newChannelInventoryKey());
  }
  let response: Response;
  try {
    response = await fetch(url, { method, credentials: "same-origin", headers, ...(method === "POST" ? { body: JSON.stringify(options.body ?? {}) } : {}), signal: options.signal });
  } catch (cause) {
    if (options.signal?.aborted) throw cause;
    const mayChangeState = /\/(preview|confirm|reconcile)$/.test(url);
    throw new ChannelInventoryError(mayChangeState ? "网络中断，无法确认本次请求结果。请先读取计划状态，不要重复确认。" : "网络中断，读取暂不可用；可以安全重试读取。", { unknown: mayChangeState });
  }
  let payload: unknown = null;
  try { payload = await response.json(); } catch { /* response remains a safe, visible read failure */ }
  const envelope = payload && typeof payload === "object" ? payload as JsonRecord : {};
  const data = envelope.data;
  if (!response.ok || !data || typeof data !== "object" || Array.isArray(data)) {
    const error = envelope.error && typeof envelope.error === "object" ? envelope.error as JsonRecord : {};
    const code = typeof error.code === "string" ? error.code : undefined;
    const details = error.details && typeof error.details === "object" ? error.details as JsonRecord : {};
    const reason = typeof details.reason === "string" ? details.reason : undefined;
    if (response.status === 403 && reason === "csrf_expired" && method === "POST"
        && /^\/api\/v1\/channel\/inventory\/accounts\/[^/]+\/read$/.test(url)
        && !options.csrfRetried && !options.signal?.aborted
        && await renewCsrf(headers.get("X-CSRF-Token") || "")) {
      return channelInventoryRequest<T>(url, { ...options, key: headers.get("Idempotency-Key") || undefined, csrfRetried: true });
    }
    const reasons: Record<string, string> = {
      csrf_expired: "页面安全凭证已过期，请刷新页面后读取；未修改渠道库存。",
      csrf_invalid: "页面安全凭证校验失败，请刷新页面；未修改渠道库存。",
      csrf_missing: "页面缺少安全凭证，请刷新页面；未修改渠道库存。",
      origin_mismatch: "访问地址与服务配置不一致，请使用正式站点地址。",
      insufficient_capability: "当前账号缺少此操作权限。",
    };
    const messages: Record<string, string> = {
      forbidden: "当前账号无权查看或修改此渠道库存。", unauthorized: "登录已失效，请重新登录。",
      FORBIDDEN: "当前账号无权查看或修改此渠道库存。", NOT_FOUND: "渠道账号或计划不存在。",
      MAINTENANCE_READ_ONLY: "系统处于只读维护模式。", VALIDATION_ERROR: "请求数据未通过校验。",
      conflict: "渠道计划或当前库存已变化；请重新读取后核对。",
    };
    const message = response.status === 429 && url.endsWith("/read") ? "读取请求过多，请稍后重试" : reasons[reason || ""] || messages[code || ""] || (response.status >= 500 ? (/\/(preview|confirm|reconcile)$/.test(url) ? "服务未能确认本次结果，请只读查询计划状态。" : "服务暂时无法读取库存，请重试读取。") : "请求失败，请读取当前渠道计划后再继续。");
    throw new ChannelInventoryError(message, { status: response.status, code, reason, unknown: /\/(preview|confirm|reconcile)$/.test(url) && (response.status >= 500 || response.ok) });
  }
  return data as T;
}
// One shared recovery budget per read. Never replay mutations, 429 or maintenance.
async function readWithRecovery<T>(read:()=>Promise<T>, signal?:AbortSignal, unavailable?:(result:T)=>boolean):Promise<T> {
  try {
    const result = await read();
    if (!unavailable?.(result)) return result;
  } catch (error) {
    if (!(error instanceof ChannelInventoryError)) throw error;
    const storage = error.status === 500 && ["storage_failure","storage_unavailable"].includes(error.reason || "");
    const gateway = [502,503,504].includes(error.status ?? 0) && !error.code && !error.reason;
    if (!storage && !gateway) throw error;
  }
  signal?.throwIfAborted();
  await new Promise(resolve=>setTimeout(resolve,900+Math.random()*900));
  signal?.throwIfAborted();
  return read();
}
export async function fetchChannelAccounts(signal?: AbortSignal): Promise<ChannelAccount[]> {
  const data = await readWithRecovery(()=>channelInventoryRequest<JsonRecord>(base, { signal }),signal);
  return Array.isArray(data.accounts) ? data.accounts.filter((value): value is ChannelAccount => !!value && typeof value === "object" && typeof (value as JsonRecord).channel_account_key === "string") : [];
}
export function fetchChannelCatalog(account: string, signal?: AbortSignal, productKey?: string) {
  const query = productKey ? `?product_key=${encodeURIComponent(productKey)}` : "";
  return readWithRecovery(()=>channelInventoryRequest<JsonRecord>(`${accountPath(account)}/catalog${query}`, { signal }),signal);
}
export function readChannelInventory(account: string, targets: Array<{ item_id: string; variation_id: string | null }>, key = newChannelInventoryKey(), signal?: AbortSignal) {
  return readWithRecovery(()=>channelInventoryRequest<JsonRecord>(`${accountPath(account)}/read`, { method: "POST", body: { targets }, key, signal }),signal,
    result => Array.isArray(result.rows) && result.rows.length > 0 && result.rows.length === targets.length &&
      result.rows.every(row => row?.quantity === null && row.read_reason === "read_failed" &&
        (row.http_status === null || [502,503,504].includes(row.http_status))));
}
export type PausedAction = "resume" | "keep_paused";
export function previewChannelInventory(account: string, body: { paused_action?: PausedAction; targets: Array<{ item_id: string; variation_id: string | null; quantity: number; expected_quantity: number }>; reason: string }, key: string) {
  return channelInventoryRequest<JsonRecord>(`${accountPath(account)}/preview`, { method: "POST", body, key });
}
export async function fetchChannelPlans(account: string, signal?: AbortSignal): Promise<Plan[]> {
  const data = await channelInventoryRequest<JsonRecord>(`${accountPath(account)}/plans`, { signal });
  const plans = Array.isArray(data.plans) ? data.plans : [];
  return plans.filter((value): value is Plan => !!value && typeof value === "object" && typeof (value as JsonRecord).plan_id === "string" && typeof (value as JsonRecord).status === "string");
}
export function fetchChannelPlan(account: string, planId: string, signal?: AbortSignal) {
  return channelInventoryRequest<Plan>(`${accountPath(account)}/plans/${encodeURIComponent(planId)}`, { signal });
}
export function confirmChannelPlan(account: string, planId: string, expectedVersion: number, key: string, background = false, action?: PausedAction) {
  return channelInventoryRequest<Plan>(`${accountPath(account)}/plans/${encodeURIComponent(planId)}/confirm`, { method: "POST", body: { expected_version: expectedVersion, ...(action ? {paused_action:action} : {}) }, key, background });
}
export function reconcileChannelPlan(account: string, planId: string, key: string) {
  return channelInventoryRequest<Plan>(`${accountPath(account)}/plans/${encodeURIComponent(planId)}/reconcile`, { method: "POST", body: {}, key });
}
