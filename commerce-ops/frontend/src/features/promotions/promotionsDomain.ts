import { z } from "zod";

const inputRulesSchema = z.object({
  deal_price: z.boolean(), top_deal_price: z.boolean(), stock: z.boolean(), dates: z.boolean(),
  official_offer_only: z.boolean(), activity_rules_only: z.boolean(),
}).passthrough();

export const accountSchema = z.object({ account_key: z.string().min(1), label: z.string(), can_draft: z.boolean(), can_execute: z.boolean() }).passthrough();
export const accountsEnvelopeSchema = z.object({ data: z.array(accountSchema) }).passthrough();
export const activitySchema = z.object({
  id: z.union([z.string(), z.number()]).nullable().optional(), type: z.string(), name: z.string().optional(), type_label: z.string().optional(), status: z.string(),
  actions: z.array(z.enum(["join", "modify", "exit"])).default([]), write_supported: z.boolean(), input_rules: inputRulesSchema,
  support_reason: z.string().nullable().optional(), error: z.string().nullable().optional(), reason: z.string().nullable().optional(), eligible: z.boolean().optional(),
}).passthrough();
export const catalogItemSchema = z.object({
  item_id: z.string().min(1), title: z.string().optional(), thumbnail_url: z.string().nullable().optional(),
  original_price: z.number().nullable().optional(), current_price: z.number().nullable().optional(), available_quantity: z.number().nullable().optional(),
  activities: z.array(activitySchema).default([]), activities_complete: z.boolean().optional(), error: z.string().nullable().optional(),
}).passthrough();
export const catalogEnvelopeSchema = z.object({ data: z.object({
  items: z.array(catalogItemSchema), next_cursor: z.string().nullable().optional(), complete: z.boolean(), total: z.number().nullable().optional(),
  queried_at: z.string().nullable().optional(), errors: z.array(z.unknown()).default([]),
  date_defaults: z.object({ timezone: z.string(), min_start_date: z.string(), default_start_date: z.string(), default_finish_date: z.string(), max_duration_days: z.number() }).passthrough().optional(),
}).passthrough() }).passthrough();

const planRowSchema = z.object({
  row_id: z.string(), item_id: z.string(), title: z.string().optional(), thumbnail_url: z.string().nullable().optional(),
  original_price: z.number().nullable().optional(), current_price: z.number().nullable().optional(), proposed_price: z.number().nullable().optional(),
  proposed_top_price: z.number().nullable().optional(), parameters: z.record(z.string(), z.unknown()).default({}),
  state: z.string(), reason: z.string().nullable().optional(), warning: z.string().nullable().optional(),
}).passthrough();
export const planSchema = z.object({
  plan_id: z.string().min(1), account_key: z.string(), promotion_id: z.string(), promotion_type: z.string(), type_label: z.string().optional(),
  action: z.enum(["join", "modify", "exit"]), version: z.number().int().positive(), state: z.string(), created_at: z.string().optional(),
  expires_at: z.string().nullable().optional(), confirmed_at: z.string().nullable().optional(), can_execute: z.boolean(), rows: z.array(planRowSchema),
}).passthrough();
export const planEnvelopeSchema = z.object({ data: planSchema }).passthrough();
export const historyEnvelopeSchema = z.object({ data: z.array(z.object({
  plan_id: z.string(), account_key: z.string().optional(), promotion_id: z.string().optional(), promotion_type: z.string().optional(),
  action: z.string(), state: z.string(), row_count: z.number().optional(), created_at: z.string().optional(), can_execute: z.boolean().optional(),
}).passthrough()) }).passthrough();

export const costSnapshotSchema = z.object({
  subject: z.object({ item_id: z.string().min(1), variation_id: z.string().nullable().optional() }).passthrough(),
  scenario: z.enum(["regular", "promotion"]).optional(),
  price_clp: z.number().int().nullable().optional(),
  totals: z.object({ total_clp: z.number().int().nullable().optional(), known_subtotal_clp: z.number().int().nullable().optional(), gross_profit_clp: z.number().int().nullable().optional() }).passthrough().optional(),
  cost: z.object({ known_subtotal_clp: z.number().int().nullable().optional(), components: z.array(z.unknown()).optional() }).passthrough().optional(),
  fees: z.record(z.string(), z.unknown()).optional(),
  custom_fees: z.array(z.unknown()).optional(),
  staleness: z.object({ status: z.string().optional(), reasons: z.array(z.string()).optional() }).passthrough().optional(),
}).passthrough();
export const costEstimatesEnvelopeSchema = z.object({ data: z.array(costSnapshotSchema) }).passthrough();
export const costCalculationEnvelopeSchema = z.object({ data: costSnapshotSchema }).passthrough();

export type PromotionAccount = z.infer<typeof accountSchema>;
export type Activity = z.infer<typeof activitySchema>;
export type CatalogItem = z.infer<typeof catalogItemSchema>;
export type Plan = z.infer<typeof planSchema>;
export type PlanRow = z.infer<typeof planRowSchema>;
export type CostSnapshot = z.infer<typeof costSnapshotSchema>;

export type ActivityGroup = Activity & { key: string; products: CatalogItem[] };
export function activityKey(activity: Activity): string {
  return `${activity.id ?? ""}::${activity.type}::${activity.name ?? ""}::${activity.status.toLowerCase()}`;
}

const JOINED = new Set(["started", "pending", "in_progress", "active", "joined"]);
export function allowedActions(activity: Activity): Array<"join" | "modify" | "exit"> {
  if (!activity.write_supported) return [];
  const status = activity.status.toLowerCase();
  if (status === "candidate") return activity.actions.filter((action) => action === "join");
  if (JOINED.has(status)) {
    const actions = activity.actions.filter((action) => action === "modify" || action === "exit");
    return activity.type === "LIGHTNING" && status === "started" ? actions.filter((action) => action !== "exit") : actions;
  }
  return [];
}

export function groupActivities(items: CatalogItem[]): ActivityGroup[] {
  const groups = new Map<string, ActivityGroup>();
  for (const item of items) for (const activity of item.activities) {
    const key = activityKey(activity);
    const current = groups.get(key);
    if (current) current.products.push(item);
    else groups.set(key, { ...activity, key, products: [item] });
  }
  return [...groups.values()];
}

export function parameterInteger(value: string, label: string): string | null {
  if (!/^\d+$/.test(value) || !Number.isSafeInteger(Number(value)) || Number(value) < 1) return `${label}须为正整数。`;
  return null;
}

export function safeThumbnail(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const url = new URL(value, window.location.href);
    if (url.username || url.password) return null;
    if (url.origin === window.location.origin && url.pathname.startsWith("/static/")) return url.href;
    if (url.protocol === "https:" && (url.hostname === "mlstatic.com" || url.hostname.endsWith(".mlstatic.com"))) return url.href;
  } catch { /* An invalid or untrusted image URL is shown as a placeholder. */ }
  return null;
}

export function isRepairableBlockedPlan(plan: Plan): boolean {
  return plan.state === "BLOCKED" && !plan.confirmed_at && plan.rows.length > 0 && plan.rows.every((row) => row.state === "BLOCKED");
}

export function displayState(state: string): string {
  const labels: Record<string, string> = {
    READY: "可执行", BLOCKED: "阻断", SENDING: "处理中", UNKNOWN: "待核对", SUCCEEDED: "成功", FAILED: "失败",
    SKIPPED: "已跳过", STALE: "资格已变化", DRAFT: "草稿", CONFIRMED: "已确认", COMPLETED: "已完成", EXPIRED: "已过期", CANCELLED: "已取消",
    candidate: "可报名", started: "进行中", pending: "待开始", in_progress: "进行中", active: "进行中", joined: "已参加",
  };
  return labels[state] ?? state;
}
