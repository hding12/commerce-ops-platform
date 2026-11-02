import { z } from "zod";

const managementBlocker = z.object({
  field: z.string().optional(), code: z.string().optional(),
  message_zh: z.string().optional(), message: z.string().optional(), reason: z.string().optional(),
}).passthrough();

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
  blockers: z.array(z.union([z.string(), managementBlocker])),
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

const validationBlockerReasons: Record<string, string> = {
  adapter_version_mismatch: "商品类型规则版本不匹配",
  dimension_not_allowed: "商品包含不允许的维度",
  dimension_required: "缺少必需的商品维度",
  media_decode_failed: "图片无法读取",
  media_duplicate_evidence: "图片证据重复",
  media_hero_duplicate: "主图必须且只能有一张",
  media_hero_missing: "缺少主图",
  media_insufficient_details: "详情图数量不足",
  media_invalid_format: "图片格式不受支持",
  media_landscape: "图片方向不符合要求",
  media_missing_evidence: "缺少图片证据",
  media_missing_metadata: "缺少图片信息",
  media_not_square: "图片需为正方形或竖图",
  media_too_small: "图片尺寸不足",
  media_unknown_variant: "图片关联到未知变体",
  multiple_styles_not_allowed: "商品类型只允许一个款式",
  product_type_key_mismatch: "商品类型与启用规则不匹配",
  required_value_missing: "必填信息未填写",
  text_too_long: "文本超过允许长度",
  unknown_field: "商品包含未登记字段",
};

function blockerLocation(field: string): string {
  const match = /^styles\[(\d+)\](?:\.variants\[(\d+)\])?(?:\.media(?:\.(hero|detail))?)?$/.exec(field);
  if (match) {
    const parts = [`款式 ${Number(match[1]) + 1}`];
    if (match[2] !== undefined) parts.push(`变体 ${Number(match[2]) + 1}`);
    if (match[3] !== undefined || field.endsWith(".media")) parts.push("图片");
    return parts.join(" · ");
  }
  if (field.startsWith("fields.")) return `商品字段「${field.slice("fields.".length)}」`;
  if (field.startsWith("dimensions.")) return `商品维度「${field.slice("dimensions.".length)}」`;
  return `字段 ${field}`;
}

export function managementBlockerLabel(item: Management["blockers"][number]): string {
  if (typeof item === "string") return item;
  if (item.field && item.code) {
    const location = blockerLocation(item.field);
    const reason = validationBlockerReasons[item.code] ?? `启用校验未通过（${item.code}）`;
    return `${location}：${reason}`;
  }
  return item.message_zh ?? item.message ?? item.reason ?? "需核对";
}
