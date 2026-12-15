import { z } from "zod";

// The web API deliberately forwards the Application projection. Keep unknown
// projection fields so this read-only view can display facts added by newer
// sales projections without rewriting or dropping them.
export const envelopeSchema = <T extends z.ZodType>(data: T) => z.object({ data }).passthrough();
export const accountEnvelopeSchema = envelopeSchema(z.array(z.object({
  channel_account_key: z.string().min(1), display_name: z.string().optional(), channel: z.string().optional(),
  coverage: z.record(z.string(), z.unknown()).optional(),
}).passthrough()));
export const pageEnvelopeSchema = envelopeSchema(z.object({
  items: z.array(z.record(z.string(), z.unknown())),
  total: z.number().int().nonnegative(), page: z.number().int().positive(),
  page_size: z.number().int().positive(), coverage: z.union([z.array(z.record(z.string(), z.unknown())), z.record(z.string(), z.unknown())]).optional(),
  summary: z.object({ deadline_scope: z.enum(["mercado_libre", "paris", "all", "none"]).optional(), pending_orders: z.number().int().nonnegative().nullable().optional(), platform_counts: z.record(z.string(), z.number().int().nonnegative().nullable()).optional(), overdue_orders: z.number().int().nonnegative().nullable().optional(), due_soon_orders: z.number().int().nonnegative().nullable().optional(), unknown_orders: z.number().int().nonnegative().nullable().optional() }).optional(),
}).passthrough());
export const detailEnvelopeSchema = envelopeSchema(z.object({
  order: z.record(z.string(), z.unknown()),
  shipment: z.record(z.string(), z.unknown()).nullable(),
  pictures: z.array(z.record(z.string(), z.unknown())),
}).passthrough());

export type SalesAccount = z.infer<typeof accountEnvelopeSchema>["data"][number];
export type SalesPageData = z.infer<typeof pageEnvelopeSchema>["data"];
export type SalesRow = SalesPageData["items"][number];
export type SalesFilters = {
  account_key: string; date_from: string; date_to: string; date_field: string;
  statuses: string; payment_status: string; logistic_type: string; bucket: string;
  search: string; page: number; page_size: number; needs_attention: boolean;
};

export function buildQuery(path: string, values: Record<string, string | number | boolean | null | undefined>): string {
  const url = new URL(path, window.location.origin);
  Object.entries(values).forEach(([key, value]) => {
    if (value !== null && value !== undefined && value !== "") url.searchParams.set(key, String(value));
  });
  return `${url.pathname}${url.search}`;
}

export function rowId(row: SalesRow, view: "pending" | "orders" | "aftersales"): string {
  const value = view === "pending" ? row.shipment_id : view === "orders" ? row.order_id : row.case_id || row.claim_id || row.resource_id;
  return value == null ? "" : String(value);
}
export function compositeRowKey(row: SalesRow, view: "pending" | "orders" | "aftersales"): string {
  return String(row.row_key ?? JSON.stringify([row.channel ?? "", row.account_key ?? "", rowId(row, view)]));
}

export function mergeSalesRows(previous: SalesRow[], incoming: SalesRow[], view: "pending" | "orders" | "aftersales"): SalesRow[] {
  const merged = new Map<string, SalesRow>();
  let unknown = 0;
  for (const row of [...previous, ...incoming]) {
    const id = rowId(row, view);
    const key = id ? compositeRowKey(row, view) : `unknown:${unknown++}`;
    const prior = merged.get(key);
    const priorUpdated = Date.parse(String(prior?.date_last_updated ?? prior?.last_updated ?? ""));
    const nextUpdated = Date.parse(String(row.date_last_updated ?? row.last_updated ?? ""));
    if (!prior || !Number.isFinite(priorUpdated) || !Number.isFinite(nextUpdated) || nextUpdated >= priorUpdated) merged.set(key, row);
  }
  return [...merged.values()];
}

export const salesText = (value: unknown, fallback = "—") => value == null || value === "" ? fallback : String(value);
export const statusNames: Record<string, string> = {
  paid: "已付款", confirmed: "已确认", payment_in_process: "付款处理中", partially_refunded: "部分退款",
  cancelled: "已取消", canceled: "已取消", ready_to_ship: "待发货", awaiting_shipment: "待发货", scheduled: "等待平台开放发货", buffered: "等待平台开放发货", handling: "处理中",
  shipped: "已发出", in_transit: "运输中", out_for_delivery: "派送中", delivered: "已送达", returned: "已退回",
  delayed: "运输延迟", closed: "已关闭", unknown: "未知状态", approved: "已批准", pending: "待处理",
  in_process: "处理中", rejected: "已拒绝", refunded: "已退款", fulfillment: "平台仓配", drop_off: "门店投递",
  cross_docking: "集运转运", self_service: "自助配送", custom: "自定义物流",
};
export function statusLabel(value: unknown): string {
  const raw = salesText(value, "状态未知");
  return statusNames[raw.toLowerCase()] ?? raw;
}
export function shortDate(value: unknown): string {
  if (typeof value !== "string" || !Number.isFinite(Date.parse(value))) return "时间待同步";
  return new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short", timeZone: "America/Santiago" }).format(new Date(value));
}

/** Display channel order facts only; never infer dimensions from SKU/title. */
export function itemVariantText(item: Record<string, unknown>): string {
  const scalar = (v: unknown): string => typeof v === "string" ? v.trim() : typeof v === "number" && Number.isFinite(v) ? String(v) : "";
  const labels: Record<string, string> = { size: "尺码", talla: "尺码", tamaño: "尺寸", color: "颜色" };
  const parts: string[] = [];
  let hasSize = false;
  const add = (name: unknown, value: unknown) => {
    const label = scalar(name), content = scalar(value), key = label.toLowerCase();
    if (!content) return;
    if (["size", "talla", "tamaño", "尺码", "尺寸"].includes(key)) hasSize = true;
    const part = label ? `${labels[key] || label}：${content}` : content;
    if (!parts.includes(part)) parts.push(part);
  };
  if (Array.isArray(item.variation_attributes)) for (const attr of item.variation_attributes) {
    if (attr && typeof attr === "object" && !Array.isArray(attr)) add(attr.name || attr.id, attr.value_name ?? attr.value);
  }
  if (!hasSize) {
    const sizes = [...new Set([scalar(item.size), scalar(item.item_size)].filter(Boolean))];
    if (sizes.length) add("size", sizes.join(" / "));
  }
  if (!hasSize) parts.push("尺码未提供");
  return parts.join(" · ");
}
