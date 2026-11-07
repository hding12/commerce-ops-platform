import { z } from "zod";

const fingerprint = z.string().regex(/^[0-9a-f]{64}$/);
export const accountEnvelope = z.object({ data: z.object({ accounts: z.array(z.object({ channel_account_key: z.string().min(1), channel: z.string().optional(), display_name: z.string().nullable().optional(), status: z.string().optional() }).passthrough()) }).passthrough() }).passthrough();
export const catalogEnvelope = z.object({ data: z.object({ rows: z.array(z.object({
  item_id: z.string().regex(/^MLC[0-9]{1,20}$/), title: z.string().nullable().optional(), family_name: z.string().nullable().optional(),
  mode: z.enum(["user_product", "traditional"]).optional(), status: z.string().nullable().optional(), user_product_id: z.string().nullable().optional(),
  family_id: z.string().nullable().optional(), thumbnail: z.string().nullable().optional(), permalink: z.string().nullable().optional(),
  variations: z.array(z.object({ id: z.string(), label: z.string().optional(), thumbnail: z.string().nullable().optional() }).passthrough()).default([]), reason: z.string().optional(),
}).passthrough()), next_cursor: z.string().nullable().optional(), observed_at: z.string().nullable().optional() }).passthrough() }).passthrough();
export const contentRowSchema = z.object({
  item_id: z.string().regex(/^MLC[0-9]{1,20}$/), mode: z.enum(["user_product", "traditional"]).optional(), title: z.string().nullable().optional(),
  family_name: z.string().nullable().optional(), description: z.string().nullable().optional(), description_exists: z.boolean().optional(),
  status: z.string().nullable().optional(), thumbnail: z.string().nullable().optional(), permalink: z.string().nullable().optional(),
  family_id: z.string().nullable().optional(), user_product_id: z.string().nullable().optional(), title_scope_id: z.string().nullable().optional(),
  affected_item_ids: z.array(z.string()).optional(), title_fingerprint: fingerprint.nullable().optional(), description_fingerprint: fingerprint.nullable().optional(),
  fingerprint: fingerprint.nullable().optional(), observed_at: z.string().nullable().optional(), title_editable: z.boolean().optional(), description_editable: z.boolean().optional(),
  max_title_length: z.number().int().positive().nullable().optional(), title_reason: z.string().nullable().optional(), read_state: z.enum(["READY", "BLOCKED"]).optional(), reason_code: z.string().nullable().optional(),
}).passthrough();
export const readEnvelope = z.object({ data: z.object({ rows: z.array(contentRowSchema) }).passthrough() }).passthrough();
export const planRowSchema = z.object({
  row_id: z.string().min(1), item_id: z.string().min(1), field: z.enum(["title", "description"]).optional(), api_field: z.string().optional(),
  content_identity: z.string().optional(), title_scope_id: z.string().nullable().optional(), before: z.string().nullable().optional(), after: z.string().nullable().optional(),
  status: z.string().min(1), reason: z.string().nullable().optional(), fingerprint: fingerprint.nullable().optional(), affected_item_ids: z.array(z.string()).default([]),
  observed_at: z.string().nullable().optional(), observed: z.unknown().optional(),
}).passthrough();
export const planSchema = z.object({
  plan_id: z.string().min(1), account_key: z.string().min(1), status: z.string().min(1), version: z.number().int().positive(), created_at: z.string().optional(),
  expires_at: z.string().nullable().optional(), reason: z.string().optional(), rows: z.array(planRowSchema),
}).passthrough();
export const planEnvelope = z.object({ data: planSchema }).passthrough();
export const plansEnvelope = z.object({ data: z.object({ plans: z.array(planSchema) }).passthrough() }).passthrough();
export type CatalogRow = z.infer<typeof catalogEnvelope>["data"]["rows"][number];
export type ContentRow = z.infer<typeof contentRowSchema>;
export type Plan = z.infer<typeof planSchema>;
export type PlanRow = z.infer<typeof planRowSchema>;
export type ContentEdit = { title: string; description: string; titleEnabled: boolean; descriptionEnabled: boolean };

export const MAX_SELECTION = 50;
export function accountApiUrl(accountKey: string, suffix = ""): string { return `/api/v1/channel/content/accounts/${encodeURIComponent(accountKey)}${suffix}`; }
export function catalogPageUrl(accountKey: string, cursor: string | null, productKey = ""): string {
  const query = new URLSearchParams(); if (cursor) query.set("cursor", cursor); if (productKey) query.set("product_key", productKey);
  return `${accountApiUrl(accountKey, "/catalog")}${query.size ? `?${query}` : ""}`;
}
export function planApiUrl(accountKey: string, planId: string, suffix = ""): string { return accountApiUrl(accountKey, `/plans/${encodeURIComponent(planId)}${suffix}`); }
export function toggleSelection(selection: Set<string>, itemIds: string[], checked: boolean): { selection: Set<string>; accepted: boolean } {
  const next = new Set(selection);
  if (checked && next.size + itemIds.filter((id) => !next.has(id)).length > MAX_SELECTION) return { selection, accepted: false };
  itemIds.forEach((id) => checked ? next.add(id) : next.delete(id));
  return { selection: next, accepted: true };
}
export function groupFamilies(rows: CatalogRow[]) {
  const groups = new Map<string, { key: string; name: string; rows: CatalogRow[] }>();
  for (const row of rows) {
    const key = row.mode === "user_product" ? `family:${row.family_id || `unknown:${row.user_product_id || row.item_id}`}` : `traditional:${row.item_id}`;
    const current = groups.get(key);
    if (current) current.rows.push(row);
    else groups.set(key, { key, name: row.family_name || row.title || "未分组商品", rows: [row] });
  }
  return [...groups.values()];
}
export function buildPreviewTargets(selected: Set<string>, readRows: Map<string, ContentRow>, edits: Map<string, ContentEdit>) {
  return [...selected].flatMap((itemId) => {
    const row = readRows.get(itemId); const edit = edits.get(itemId);
    if (!row || !edit || !row.fingerprint) return [];
    const target: { item_id: string; expected_fingerprint: string; title?: string; description?: string } = { item_id: itemId, expected_fingerprint: row.fingerprint };
    if (edit.titleEnabled && row.title_editable !== false) target.title = edit.title.trim();
    if (edit.descriptionEnabled) target.description = edit.description.trim();
    return target.title || target.description ? [target] : [];
  });
}
export function canConfirmPlan(plan: Plan | null, allowed: boolean, blocked: boolean): boolean {
  return allowed && !blocked && plan?.status.toUpperCase() === "PREVIEW" && plan.rows.some((row) => row.status.toUpperCase() === "READY");
}
export function modeLabel(mode: string | undefined): string {
  return mode === "user_product" ? "商品名称（平台自动生成标题）" : mode === "traditional" ? "传统商品" : "商品变体说明";
}
export function normalizeStatus(value: unknown): string {
  const labels: Record<string, string> = { READY: "可执行", BLOCKED: "已阻止", FAILED: "失败", UNKNOWN: "结果未知", SUCCEEDED: "已完成", PENDING: "待处理", RUNNING: "执行中", SENDING: "正在提交", STALE: "内容已变化，需重新预览", UNCHANGED: "无需修改", PARTIAL: "部分完成", PREVIEW: "待确认" };
  const normalized = String(value ?? "").toUpperCase(); return labels[normalized] ?? (String(value ?? "").trim() || "状态未知");
}
export function safeImageUrl(value: unknown, origin = globalThis.location?.origin || "http://localhost"): string {
  try { const url = new URL(String(value || ""), origin); return ["http:", "https:"].includes(url.protocol) ? url.href : ""; } catch { return ""; }
}
export function storageKey(actor: string, account: string, planId: string, operation: "confirm" | "reconcile"): string {
  return `commerce-ops.published-content.${operation}.v1.${encodeURIComponent(actor)}.${encodeURIComponent(account)}.${encodeURIComponent(planId)}`;
}
