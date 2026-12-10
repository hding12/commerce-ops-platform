import type { ChannelAccount, JsonRecord, Plan } from "./channelInventoryModel";

export class ChannelInventoryError extends Error {
  status?: number;
  code?: string;
  unknown: boolean;
  constructor(message: string, options: { status?: number; code?: string; unknown?: boolean } = {}) {
    super(message); this.name = "ChannelInventoryError"; this.status = options.status; this.code = options.code; this.unknown = options.unknown === true;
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
export async function channelInventoryRequest<T extends JsonRecord>(url: string, options: { method?: "GET" | "POST"; body?: unknown; key?: string; signal?: AbortSignal } = {}): Promise<T> {
  const method = options.method || "GET";
  const headers = new Headers();
  if (method === "POST") {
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
    const messages: Record<string, string> = {
      FORBIDDEN: "当前账号无权查看或修改此渠道库存。", NOT_FOUND: "渠道账号或计划不存在。",
      MAINTENANCE_READ_ONLY: "系统处于只读维护模式。", VALIDATION_ERROR: "请求数据未通过校验。",
      conflict: "渠道计划或当前库存已变化；请重新读取后核对。",
    };
    const message = messages[code || ""] || (response.status >= 500 ? "服务未能确认本次结果，请只读查询计划状态。" : "请求失败，请读取当前渠道计划后再继续。");
    throw new ChannelInventoryError(message, { status: response.status, code, unknown: /\/(preview|confirm|reconcile)$/.test(url) && (response.status >= 500 || response.ok) });
  }
  return data as T;
}
export async function fetchChannelAccounts(signal?: AbortSignal): Promise<ChannelAccount[]> {
  const data = await channelInventoryRequest<JsonRecord>(base, { signal });
  return Array.isArray(data.accounts) ? data.accounts.filter((value): value is ChannelAccount => !!value && typeof value === "object" && typeof (value as JsonRecord).channel_account_key === "string") : [];
}
export function fetchChannelCatalog(account: string, signal?: AbortSignal, productKey?: string) {
  const query = productKey ? `?product_key=${encodeURIComponent(productKey)}` : "";
  return channelInventoryRequest<JsonRecord>(`${accountPath(account)}/catalog${query}`, { signal });
}
export function readChannelInventory(account: string, targets: Array<{ item_id: string; variation_id: string | null }>, key = newChannelInventoryKey(), signal?: AbortSignal) {
  return channelInventoryRequest<JsonRecord>(`${accountPath(account)}/read`, { method: "POST", body: { targets }, key, signal });
}
export function previewChannelInventory(account: string, body: { targets: Array<{ item_id: string; variation_id: string | null; quantity: number; expected_quantity: number }>; reason: string }, key: string) {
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
export function confirmChannelPlan(account: string, planId: string, expectedVersion: number, key: string) {
  return channelInventoryRequest<Plan>(`${accountPath(account)}/plans/${encodeURIComponent(planId)}/confirm`, { method: "POST", body: { expected_version: expectedVersion }, key });
}
export function reconcileChannelPlan(account: string, planId: string, key: string) {
  return channelInventoryRequest<Plan>(`${accountPath(account)}/plans/${encodeURIComponent(planId)}/reconcile`, { method: "POST", body: {}, key });
}
