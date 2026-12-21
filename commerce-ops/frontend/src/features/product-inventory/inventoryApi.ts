export type JsonRecord = Record<string, unknown>;
export type InventoryQuery = { signal?: AbortSignal };
export type InventoryWrite = { body: unknown; key: string };

export class InventoryApiError extends Error {
  unknown: boolean;
  code: string | null;
  reason: string | null;
  constructor(message: string, options: { unknown?: boolean; code?: string | null; reason?: string | null } = {}) {
    super(message);
    this.name = "InventoryApiError";
    this.unknown = options.unknown === true;
    this.code = options.code ?? null;
    this.reason = options.reason ?? null;
  }
}

function dataEnvelope(payload: unknown, label: string): unknown {
  if (!payload || typeof payload !== "object" || !Object.hasOwn(payload, "data")) throw new InventoryApiError(`${label}响应不完整。`);
  return (payload as JsonRecord).data;
}

export async function inventoryRequest<T = unknown>(path: string, options: {
  method?: "GET" | "POST";
  body?: unknown;
  idempotencyKey?: string;
  signal?: AbortSignal;
} = {}): Promise<T> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = {};
  let body: string | undefined;
  if (method === "POST") {
    if (!options.idempotencyKey) throw new InventoryApiError("安全请求标识缺失，操作未发送。");
    const csrf = typeof document === "undefined" ? "" : document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content || "";
    if (!csrf) throw new InventoryApiError("页面安全令牌缺失，操作未发送。请刷新页面后重试。");
    headers["X-CSRF-Token"] = csrf;
    headers["Idempotency-Key"] = options.idempotencyKey;
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body ?? {});
  }
  let response: Response;
  try {
    response = await fetch(path, { method, headers, body, signal: options.signal });
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new InventoryApiError("连接中断，无法确认服务是否收到本次请求；请使用保存的原请求核对。", { unknown: method === "POST" });
  }
  let payload: unknown;
  try { payload = await response.json(); } catch { payload = null; }
  if (method === "POST" && response.status >= 500) throw new InventoryApiError("服务未能确认本次请求结果；请先核对，不要新建请求。", { unknown: true });
  if (!response.ok || (payload && typeof payload === "object" && (payload as JsonRecord).error)) {
    const issue = payload && typeof payload === "object" ? (payload as JsonRecord).error as JsonRecord | undefined : undefined;
    const code = typeof issue?.code === "string" ? issue.code : null;
    const reason = typeof issue?.reason === "string" ? issue.reason : typeof (issue?.details as JsonRecord | undefined)?.reason === "string" ? String((issue?.details as JsonRecord).reason) : null;
    const messages: Record<string, string> = {
      csrf_expired: "页面安全校验已过期，请刷新后核对成本。本次请求未执行。",
      csrf_invalid: "页面安全校验无效，请刷新页面并核对登录账号。",
      csrf_missing: "缺少页面安全校验，请刷新页面。",
      csrf_malformed: "页面安全校验异常，请刷新页面。",
      csrf_unavailable: "服务暂时无法完成安全校验，请稍后重试。",
      origin_mismatch: "页面来源与服务地址不一致，请从站点首页重新进入。",
      invalid_origin: "无法验证页面来源，请从站点首页重新进入。",
      pricing_write_required: "当前账号没有采购成本编辑权限。",
      unauthorized: "请先登录后再试。", forbidden: "服务拒绝了本次操作，请刷新页面并核对账号权限。", not_found: "未找到商品或 SKU，请刷新后核对。",
      conflict: "数据已变化或与当前状态冲突，请刷新并重新核对。", invalid_state: "当前状态不允许该操作，请刷新后核对。",
      invalid_argument: "提交内容未通过校验，请检查后重试。", validation_failed: "提交内容未通过校验，请检查后重试。",
      idempotency_conflict: "该请求标识已用于不同内容，已停止操作。", maintenance_read_only: "系统处于只读维护状态，暂不能写入。",
    };
    throw new InventoryApiError(messages[reason || ""] || messages[code || ""] || "库存服务暂时不可用。", { code, reason });
  }
  if (method === "POST" && payload === null) throw new InventoryApiError("响应格式不完整，写入结果未知；请刷新核对。", { unknown: true });
  try { return dataEnvelope(payload, "库存服务") as T; }
  catch (error) {
    if (method === "POST") throw new InventoryApiError("响应格式不完整，写入结果未知；请使用保存的原请求核对。", { unknown: true });
    throw error;
  }
}

function productPath(productKey: string): string {
  return `/api/v1/products/${encodeURIComponent(productKey)}`;
}

export async function fetchInventoryWorkspace(productKey: string, options: InventoryQuery = {}): Promise<JsonRecord> {
  return inventoryRequest<JsonRecord>(`${productPath(productKey)}/inventory-workspace`, options);
}

export async function fetchChannelSnapshot(productKey: string, options: InventoryQuery = {}): Promise<JsonRecord> {
  return inventoryRequest<JsonRecord>(`${productPath(productKey)}/inventory/channels`, options);
}

export async function fetchSkuMovements(productKey: string, internalSku: string, options: InventoryQuery = {}): Promise<unknown[]> {
  return inventoryRequest<unknown[]>(`${productPath(productKey)}/inventory/skus/${encodeURIComponent(internalSku)}/movements`, options);
}

// Renew before the first write on a long-lived page. Never replay a POST.
let refreshedAt = 0;
export async function prepareCostSession() {
  if (performance.now() - refreshedAt < 25 * 60_000) return;
  const meta = (doc:Document, name:string) => doc.querySelector<HTMLMetaElement>(`meta[name="${name}"]`);
  const message = "页面安全校验更新失败，本项未发送。请刷新后核对。";
  try {
    const response = await fetch(window.location.href, {
      credentials:"same-origin",cache:"no-store",redirect:"error",headers:{Accept:"text/html"},
    });
    if (!response.ok || new URL(response.url || location.href).origin !== location.origin) throw Error();
    const fresh = new DOMParser().parseFromString(await response.text(),"text/html");
    for (const name of ["app-actor","app-role"]) {
      const value=meta(document,name)?.content;
      if (!value || value!==meta(fresh,name)?.content) throw Error();
    }
    const token=meta(fresh,"csrf-token")?.content;
    const current=meta(document,"csrf-token");
    if (!current || !token || current.content===token) throw Error();
    current.content=token;
    refreshedAt=performance.now();
  } catch {
    throw new InventoryApiError(message);
  }
}

export async function postInventoryAction(productKey: string, write: InventoryWrite): Promise<JsonRecord> {
  if ((write.body as JsonRecord)?.action==="record_cost") await prepareCostSession();
  return inventoryRequest<JsonRecord>(`${productPath(productKey)}/inventory/actions`, { method: "POST", body: write.body, idempotencyKey: write.key });
}

export async function createReallocation(productKey: string, write: InventoryWrite): Promise<JsonRecord> {
  return inventoryRequest<JsonRecord>(`${productPath(productKey)}/inventory/reallocations`, { method: "POST", body: write.body, idempotencyKey: write.key });
}

export async function previewDistribution(productKey: string, write: InventoryWrite): Promise<JsonRecord> {
  return inventoryRequest<JsonRecord>(`${productPath(productKey)}/inventory/distributions/preview`, { method: "POST", body: write.body, idempotencyKey: write.key });
}

export async function fetchDistribution(productKey: string, distributionId: string, options: InventoryQuery = {}): Promise<JsonRecord> {
  return inventoryRequest<JsonRecord>(`${productPath(productKey)}/inventory/distributions/${encodeURIComponent(distributionId)}`, options);
}

export async function confirmDistribution(productKey: string, distributionId: string, key: string): Promise<JsonRecord> {
  return inventoryRequest<JsonRecord>(`${productPath(productKey)}/inventory/distributions/${encodeURIComponent(distributionId)}/confirm`, { method: "POST", body: {}, idempotencyKey: key });
}

export async function reconcileDistribution(productKey: string, distributionId: string, key: string): Promise<JsonRecord> {
  return inventoryRequest<JsonRecord>(`${productPath(productKey)}/inventory/distributions/${encodeURIComponent(distributionId)}/reconcile`, { method: "POST", body: {}, idempotencyKey: key });
}

export function responseData(payload: unknown): JsonRecord {
  const data = dataEnvelope(payload, "库存服务");
  if (!data || typeof data !== "object" || Array.isArray(data)) throw new InventoryApiError("库存服务响应对象不完整。");
  return data as JsonRecord;
}

export function newInventoryRequestKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
}
