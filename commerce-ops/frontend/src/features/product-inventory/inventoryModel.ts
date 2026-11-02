export type InventoryAction = "receive" | "issue" | "stocktake" | "record_cost";
export type InventoryActionBody = Record<string, string | number | boolean> & {
  action: InventoryAction;
  internal_sku: string;
};
export type BatchItem = { body: InventoryActionBody; bodyText: string; key: string; status: "pending" | "succeeded" | "failed" | "unknown"; message: string };
export type BatchDraft = { version: 1; productKey: string; actor: string; items: BatchItem[]; invalid?: boolean; refreshed?: boolean };

const MAX_INT = 2_147_483_647;
const SKU_TOKEN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

export function parseInventoryInteger(raw: string, minimum = 0): { ok: true; value: number } | { ok: false; message: string } {
  const text = raw.trim();
  if (!/^\d+$/.test(text)) return { ok: false, message: "请输入非负整数。" };
  const value = Number(text);
  if (!Number.isSafeInteger(value) || value > MAX_INT) return { ok: false, message: "数量超出可处理范围。" };
  if (value < minimum) return { ok: false, message: minimum ? `数量不能小于 ${minimum}。` : "数量不能为负数。" };
  return { ok: true, value };
}

export function validateReason(reason: string): string | null {
  const value = reason.trim();
  if (!value) return "请填写原因。";
  if (value.length > 500) return "原因不能超过 500 个字符。";
  return null;
}

export function safeDistributable(onHand: unknown, availability: unknown): number | null {
  if (!availability || typeof availability !== "object") return null;
  const value = availability as Record<string, unknown>;
  const remaining = value.remaining_publishable;
  const confirmed = value.confirmed_allocated;
  const unknown = value.unknown_exposure;
  if (Number.isInteger(remaining) && Number(remaining) >= 0
      && Number.isInteger(confirmed) && Number(confirmed) >= 0
      && Number.isInteger(unknown) && Number(unknown) >= 0) return Number(remaining);
  if (!Number.isInteger(onHand) || Number(onHand) < 0
      || !Number.isInteger(confirmed) || Number(confirmed) < 0
      || !Number.isInteger(unknown) || Number(unknown) < 0) return null;
  return Math.max(0, Number(onHand) - Number(confirmed) - Number(unknown));
}

export function stocktakePreview(onHand: unknown, actual: number): { before: number | null; after: number; delta: number | null } {
  const before = Number.isInteger(onHand) && Number(onHand) >= 0 ? Number(onHand) : null;
  return { before, after: actual, delta: before === null ? null : actual - before };
}

export function issueWarning(quantity: number, onHand: unknown, availability: unknown): string | null {
  if (!Number.isInteger(onHand) || Number(onHand) < 0) return "当前实物库存未知，请刷新后再出库。";
  if (quantity > Number(onHand)) return "出库数量超过当前实物库存。";
  if (availability && typeof availability === "object") {
    const value = availability as Record<string, unknown>;
    const confirmed = value.confirmed_allocated;
    const unknown = value.unknown_exposure;
    if (Number.isInteger(confirmed) && Number(confirmed) >= 0 && Number.isInteger(unknown) && Number(unknown) >= 0
      && Number(onHand) - quantity < Number(confirmed) + Number(unknown)) {
      return "出库后实物库存会低于渠道已确认与不确定占用，请先减少占用。";
    }
  }
  return null;
}

export function reviewReallocation(input: {
  onHand: unknown;
  accounts: Array<{ channel_account_key: string; account_label?: string; confirmed_quantity: unknown; unknown_exposure_quantity: unknown }>;
  targets: Record<string, string>;
}): { ok: true; steps: Array<{ channel_account_key: string; label: string; current: number; target: number; kind: "decrease" | "increase"; delta: number }>; unknownTotal: number; targetTotal: number; over: boolean } | { ok: false; message: string } {
  if (!Number.isInteger(input.onHand) || Number(input.onHand) < 0) return { ok: false, message: "实物库存未知，不能安全预览重分配。" };
  if (input.accounts.length === 0) return { ok: false, message: "没有可调整的渠道账号。" };
  let unknownTotal = 0;
  let targetTotal = 0;
  const decreases: Array<{ channel_account_key: string; label: string; current: number; target: number; kind: "decrease"; delta: number }> = [];
  const increases: Array<{ channel_account_key: string; label: string; current: number; target: number; kind: "increase"; delta: number }> = [];
  for (const account of input.accounts) {
    if (!Number.isInteger(account.confirmed_quantity) || Number(account.confirmed_quantity) < 0
      || !Number.isInteger(account.unknown_exposure_quantity) || Number(account.unknown_exposure_quantity) < 0) {
      return { ok: false, message: "已确认或不确定占用缺失，刷新后再预览。" };
    }
    const parsed = parseInventoryInteger(input.targets[account.channel_account_key] ?? "");
    if (!parsed.ok) return { ok: false, message: `${account.account_label || account.channel_account_key}：${parsed.message}` };
    const current = Number(account.confirmed_quantity);
    const target = parsed.value;
    unknownTotal += Number(account.unknown_exposure_quantity);
    targetTotal += target;
    if (target < current) decreases.push({ channel_account_key: account.channel_account_key, label: account.account_label || account.channel_account_key, current, target, kind: "decrease", delta: current - target });
    if (target > current) increases.push({ channel_account_key: account.channel_account_key, label: account.account_label || account.channel_account_key, current, target, kind: "increase", delta: target - current });
  }
  const over = targetTotal + unknownTotal > Number(input.onHand);
  return { ok: true, steps: [...decreases, ...increases], unknownTotal, targetTotal, over };
}

export function reallocationBody(internalSku: string, reason: string, steps: Array<{ channel_account_key: string; target: number }>): JsonRecordLike {
  const problem = validateReason(reason);
  if (problem) throw new Error(problem);
  if (!SKU_TOKEN.test(internalSku) || !steps.length) throw new Error("重分配目标不完整。");
  return { action: "create", internal_sku: internalSku, reason: reason.trim(), targets: steps.map((step) => {
    if (!step.channel_account_key || !Number.isInteger(step.target) || step.target < 0 || step.target > MAX_INT) throw new Error("重分配目标数量无效。");
    return { channel_account_key: step.channel_account_key, quantity: step.target };
  }) };
}

type JsonRecordLike = Record<string, unknown>;

export function entryBody(action: InventoryAction, fields: Record<string, unknown>): InventoryActionBody {
  const allowed: Record<InventoryAction, string[]> = {
    receive: ["internal_sku", "quantity", "expected_balance_revision", "reason"],
    issue: ["internal_sku", "quantity", "expected_balance_revision", "reason"],
    stocktake: ["internal_sku", "actual_quantity", "expected_balance_revision", "reason"],
    record_cost: ["internal_sku", "amount", "currency", "reason", "set_as_current", "receipt_reference"],
  };
  if (!Object.hasOwn(allowed, action) || Object.keys(fields).some((key) => !allowed[action].includes(key))) throw new Error("库存请求包含不允许的字段。");
  const body: Record<string, unknown> = { action };
  for (const key of allowed[action]) {
    const value = fields[key];
    if (value === undefined || value === null || (key === "receipt_reference" && value === "")) {
      if (key === "receipt_reference") continue;
      throw new Error("库存请求缺少必需字段。");
    }
    body[key] = value;
  }
  if (typeof body.internal_sku !== "string" || !SKU_TOKEN.test(body.internal_sku)) throw new Error("SKU 标识无效。");
  return body as InventoryActionBody;
}

export function buildBatchItems(input: {
  skus: Array<Record<string, unknown>>;
  action: "receive" | "stocktake" | "record_cost";
  values: Record<string, string>;
  reason: string;
  makeKey: () => string;
}): { ok: true; items: BatchItem[] } | { ok: false; message: string } {
  const reasonError = validateReason(input.reason);
  if (reasonError) return { ok: false, message: reasonError };
  if (!input.skus.length) return { ok: false, message: "请至少选择一个活动 SKU。" };
  const items: BatchItem[] = [];
  for (const sku of input.skus) {
    const key = sku.internal_sku;
    if (typeof key !== "string" || !SKU_TOKEN.test(key) || sku.status === "archived") return { ok: false, message: "所选项目包含非活动或无效 SKU，请重新选择。" };
    const parsed = parseInventoryInteger(input.values[key] ?? "", input.action === "stocktake" ? 0 : 1);
    if (!parsed.ok) return { ok: false, message: `SKU ${key}：${parsed.message}` };
    const revision = (sku.balance as Record<string, unknown> | null)?.revision;
    if (input.action !== "record_cost" && (!Number.isInteger(revision) || Number(revision) < 0)) {
      return { ok: false, message: `SKU ${key} 的库存版本未知，请刷新后重新准备。` };
    }
    const body = input.action === "record_cost"
      ? entryBody("record_cost", { internal_sku: key, amount: parsed.value, currency: "CLP", reason: input.reason.trim(), set_as_current: true })
      : entryBody(input.action, {
          internal_sku: key,
          [input.action === "receive" ? "quantity" : "actual_quantity"]: parsed.value,
          expected_balance_revision: revision,
          reason: input.reason.trim(),
        });
    items.push({ body, bodyText: JSON.stringify(body), key: input.makeKey(), status: "pending", message: "" });
  }
  return { ok: true, items };
}

export function parseBatchDraft(raw: string | null, productKey: string, actor: string): BatchDraft | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<BatchDraft>;
    if (value.version !== 1 || value.productKey !== productKey || value.actor !== actor || !Array.isArray(value.items) || value.items.length === 0) return { version: 1, productKey, actor, items: [], invalid: true };
    const items = value.items.map((item): BatchItem => {
      if (!item || typeof item.key !== "string" || !item.key || typeof item.bodyText !== "string") throw new Error("invalid");
      const body = JSON.parse(item.bodyText) as InventoryActionBody;
      if (!body || !["receive", "issue", "stocktake", "record_cost"].includes(body.action) || typeof body.internal_sku !== "string" || !SKU_TOKEN.test(body.internal_sku)) throw new Error("invalid");
      if (["receive", "issue", "stocktake"].includes(body.action) && (!Number.isInteger(body.expected_balance_revision) || Number(body.expected_balance_revision) < 0)) throw new Error("invalid revision");
      const status = item.status === "succeeded" || item.status === "failed" || item.status === "unknown" ? item.status : "pending";
      return { body, bodyText: item.bodyText, key: item.key, status, message: typeof item.message === "string" ? item.message : "" };
    });
    return { version: 1, productKey, actor, items, refreshed: false };
  } catch {
    return { version: 1, productKey, actor, items: [], invalid: true };
  }
}

export async function runBatch(
  draft: BatchDraft,
  send: (bodyText: string, key: string) => Promise<unknown>,
  persist: (draft: BatchDraft) => void,
  isCurrent: () => boolean = () => true,
): Promise<BatchDraft> {
  for (const item of draft.items) {
    if (!isCurrent()) break;
    if (item.status === "succeeded") continue;
    if (item.status === "failed") break;
    item.status = "pending";
    item.message = "";
    try {
      persist(draft);
    } catch {
      item.status = "pending";
      item.message = "无法保存安全恢复记录，本项未发送。";
      break;
    }
    item.status = "unknown";
    try {
      const result = await send(item.bodyText, item.key);
      if (!result || typeof result !== "object") throw Object.assign(new Error("响应格式不完整，结果未知。"), { unknown: true });
      const response = result as Record<string, unknown>;
      const resultSkus = item.body.action === "record_cost" ? [response] : response.skus;
      if (!Array.isArray(resultSkus) || resultSkus.length !== 1 || resultSkus[0]?.internal_sku !== item.body.internal_sku) throw Object.assign(new Error("服务响应与原 SKU 不一致，结果未知。"), { unknown: true });
      item.status = "succeeded";
      item.message = "已保存";
    } catch (error) {
      item.status = (error as { unknown?: boolean })?.unknown ? "unknown" : "failed";
      item.message = error instanceof Error ? error.message : "操作未完成";
    }
    try { persist(draft); } catch { item.message = `${item.message}；本地恢复标记写入失败，请勿重试并立即刷新核对。`; }
    if (item.status !== "succeeded") break;
  }
  return draft;
}

export function inventoryStorageKey(actor: string, productKey: string, suffix: string): string {
  return `commerce-ops:inventory:${encodeURIComponent(actor)}:${encodeURIComponent(productKey)}:${suffix}`;
}

export function numberText(value: unknown): string {
  return Number.isInteger(value) && Number(value) >= 0 ? new Intl.NumberFormat("es-CL").format(Number(value)) : "—";
}

export function timeText(value: unknown): string {
  if (typeof value !== "string" || !Number.isFinite(Date.parse(value))) return "—";
  return new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Shanghai" }).format(new Date(value));
}
