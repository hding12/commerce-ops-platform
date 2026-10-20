import { z } from "zod";

export const detailEnvelope = z.object({ data: z.object({
  product_key: z.string(), name: z.string(), product_type_key: z.string(), status: z.string(),
  revision_id: z.string(), revision_number: z.number().int(), style_count: z.number().int(),
  variant_count: z.number().int(), active_variant_count: z.number().int(),
  thumbnail_sha256: z.string().nullable(), thumbnail_hero_version_name: z.string().nullable().optional(),
  merged_target: z.string().nullable(),
}).strict() }).strict();
export const managementEnvelope = z.object({ data: z.object({
  product_key: z.string(), revision_id: z.string(), status: z.string(), name: z.string(),
  description: z.string().nullable(), editable_fields: z.array(z.string()),
  actions: z.array(z.enum(["edit", "archive", "restore", "resume"])),
  blockers: z.array(z.union([z.string(), z.object({ message_zh: z.string().optional(), message: z.string().optional(), reason: z.string().optional() }).passthrough()])),
}).passthrough() }).passthrough();
export const sourceEnvelope = z.object({ data: z.object({ revision_id: z.string(), source_description: z.string().nullable() }).passthrough() }).passthrough();
export const notesEnvelope = z.object({ data: z.object({ product_key: z.string(), items: z.array(z.object({
  note_id: z.string(), label: z.string(), original_field: z.object({ value_json: z.string(), label_zh: z.string().optional() }).passthrough(),
  scope: z.enum(["product", "style", "variant"]), style_id: z.string().nullable().optional(), variant_id: z.string().nullable().optional(),
  review_note: z.string().nullable(), version: z.number().int().nonnegative(), reviewed: z.boolean(),
}).passthrough()) }).passthrough() }).passthrough();
export type ProductDetail = z.infer<typeof detailEnvelope>["data"];
export type Management = z.infer<typeof managementEnvelope>["data"];
export type IntakeNote = z.infer<typeof notesEnvelope>["data"]["items"][number];
export const apiPath = (key: string, section: string) => `/api/v1/products/${encodeURIComponent(key)}/${section}`;
export const statusLabel = (status: string) => ({ active: "启用中", stopping: "停售中", stopped: "已停售", archived: "已归档" }[status] ?? `未知状态（${status}）`);
export function noteOriginalValue(item: IntakeNote): string {
  try { const doc: unknown = JSON.parse(item.original_field.value_json); if (typeof doc === "string") return doc; if (doc && typeof doc === "object" && "value" in doc && typeof doc.value === "string") return doc.value; return JSON.stringify(doc); }
  catch { return "请查看原始字段信息"; }
}
export function managementDescription(action: string): string {
  return ({ archive: "商品将移入历史区。原 SKU、库存、成本和图片保留；不会删除文件，也不会自动下架渠道商品。", restore: "恢复后处于停售状态，不会自动上架。", resume: "恢复销售后可创建新的发布计划，不会重新提交旧计划或自动上架。", edit: "只编辑正式名称和商品描述；原始描述保存在独立内部备注中。" } as Record<string, string>)[action] ?? "";
}
