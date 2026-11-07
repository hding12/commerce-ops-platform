import type { Account, CostRule, CostSubject, JsonRecord } from "./channelCostingModel";
import { list, record } from "./channelCostingModel";

export class CostingApiError extends Error {
  unknown: boolean; status?: number; code?: string;
  constructor(message: string, options: { unknown?: boolean; status?: number; code?: string } = {}) { super(message); this.name = "CostingApiError"; this.unknown = options.unknown === true; this.status = options.status; this.code = options.code; }
}
const api = "/api/costing/accounts";
const accountPath = (account: string) => `${api}/${encodeURIComponent(account)}`;
export function newCostingKey(): string {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  if (!globalThis.crypto?.getRandomValues) throw new CostingApiError("浏览器无法安全生成请求标识，请更新浏览器后重试。");
  return [...globalThis.crypto.getRandomValues(new Uint8Array(16))].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}
export async function costingRequest<T = unknown>(path: string, options: { method?: "GET" | "POST" | "PUT"; body?: unknown; key?: string; signal?: AbortSignal } = {}): Promise<T> {
  const method = options.method ?? "GET"; const headers = new Headers();
  if (method !== "GET") {
    const csrf = typeof document === "undefined" ? "" : document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content || "";
    if (!csrf || !options.key) throw new CostingApiError("页面安全令牌或请求标识缺失，请刷新页面；请求尚未发送。");
    headers.set("Content-Type", "application/json"); headers.set("X-CSRF-Token", csrf); headers.set("Idempotency-Key", options.key);
  }
  let response: Response;
  try { response = await fetch(path, { method, credentials: "same-origin", headers, ...(method === "GET" ? {} : { body: JSON.stringify(options.body ?? {}) }), signal: options.signal }); }
  catch (cause) { if (options.signal?.aborted) throw cause; throw new CostingApiError("连接中断，无法确认成本请求结果；请先使用保存的原请求核对。", { unknown: method !== "GET" }); }
  let payload: unknown = null; try { payload = await response.json(); } catch { /* parsed below as a visible incomplete response */ }
  const envelope = record(payload); const issue = record(envelope.error); const data = envelope.data;
  const code = typeof issue.code === "string" ? issue.code : undefined;
  const definitiveMaintenanceBlock = code === "maintenance_read_only" || code === "MAINTENANCE_READ_ONLY";
  if (method !== "GET" && response.status >= 500 && !definitiveMaintenanceBlock) throw new CostingApiError("服务暂不能确认本次请求结果；请使用原请求恢复，不要新建请求。", { unknown: true, status: response.status, code });
  if (!response.ok || data === undefined || (method !== "GET" && (data === null || typeof data !== "object"))) {
    const messages: Record<string, string> = { forbidden: "当前账号无权访问此店铺或修改规则。", FORBIDDEN: "当前账号无权访问此店铺或修改规则。", not_found: "账号或核算来源不存在。", NOT_FOUND: "账号或核算来源不存在。", conflict: "规则版本或成本来源已变化，请刷新后重新核对。", CONFLICT: "规则版本或成本来源已变化，请刷新后重新核对。", maintenance_read_only: "系统处于只读维护模式，暂不能保存。", MAINTENANCE_READ_ONLY: "系统处于只读维护模式，暂不能保存。", idempotency_conflict: "请求标识与已保存内容冲突，已停止操作。" };
    const message = typeof issue.message === "string" ? issue.message : messages[code || ""] || `请求失败（${response.status}）。`;
    throw new CostingApiError(message, { status: response.status, code, unknown: method !== "GET" && response.ok });
  }
  return data as T;
}
export async function fetchCostingAccounts(signal?: AbortSignal): Promise<Account[]> {
  const data = await costingRequest<unknown>(api, { signal });
  const rows = Array.isArray(data) ? data : list(record(data).accounts);
  return rows.flatMap((row) => {
    const accountKey = row.account_key ?? row.channel_account_key ?? row.key;
    if (typeof accountKey !== "string" || !accountKey) return [];
    return [{ account_key: accountKey, label: String(row.label || row.display_name || accountKey) }];
  });
}
export async function fetchCostingCatalog(account: string, signal?: AbortSignal): Promise<JsonRecord[]> {
  const rows: JsonRecord[] = []; let cursor: string | null = null; let pages = 0;
  do {
    const query = new URLSearchParams({ limit: "100" }); if (cursor) query.set("cursor", cursor);
    const data = record(await costingRequest(`${`/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/catalog`}?${query}`, { signal }));
    if (!Array.isArray(data.rows)) throw new CostingApiError("渠道目录响应格式暂不可用。");
    rows.push(...list(data.rows)); cursor = typeof data.next_cursor === "string" && data.next_cursor ? data.next_cursor : null;
    if (++pages > 2000 && cursor) throw new CostingApiError("目录达到安全分页上限，请缩小范围后重试。");
  } while (cursor);
  return rows.filter((row) => typeof row.external_listing_id === "string" && row.external_member_id !== undefined);
}
export async function fetchListingEstimates(account: string, itemIds: string[], signal?: AbortSignal): Promise<JsonRecord[]> {
  const result: JsonRecord[] = [];
  for (let offset = 0; offset < itemIds.length; offset += 200) {
    const data = await costingRequest<unknown>(`${accountPath(account)}/listing-estimates`, { method: "POST", body: { item_ids: itemIds.slice(offset, offset + 200) }, key: newCostingKey(), signal });
    result.push(...(Array.isArray(data) ? list(data) : list(record(data).snapshots)));
  }
  return result;
}
export function fetchRules(account: string, signal?: AbortSignal): Promise<JsonRecord> { return costingRequest(`${accountPath(account)}/rules`, { signal }); }
export function saveRules(account: string, body: { rules: CostRule[]; expected_revision: number; idempotency_key: string }, key: string): Promise<JsonRecord> {
  return costingRequest(`${accountPath(account)}/rules`, { method: "PUT", body, key });
}
export function calculate(account: string, body: { subject: CostSubject; inputs: { scenario: "regular" | "promotion"; price_clp?: number }; idempotency_key: string }, key: string): Promise<JsonRecord> {
  return costingRequest(`${accountPath(account)}/calculations`, { method: "POST", body, key });
}
export function fetchHistory(account: string, subject: CostSubject, signal?: AbortSignal): Promise<JsonRecord[]> {
  return costingRequest(`${accountPath(account)}/history`, { method: "POST", body: { subject }, key: newCostingKey(), signal }).then((value) => list(value));
}
