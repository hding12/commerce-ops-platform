import { z } from "zod";

const valueSchema = z.object({
  dimension: z.string(), label_es: z.string(), unit: z.string(), minimum: z.string(), maximum: z.string(),
}).passthrough();
const recordSchema = z.object({
  record_key: z.string(), sku_refs: z.array(z.string()), size_label: z.string(),
  measurement_type: z.enum(["body", "garment", "flat"]), values: z.array(valueSchema),
  source: z.record(z.string(), z.unknown()).optional(),
}).passthrough();
const skuSchema = z.object({ internal_sku: z.string(), style_name: z.string(), variant_key: z.string(), dimensions: z.string(), active: z.boolean() }).passthrough();
const responseSchema = z.object({ data: z.object({ revision_id: z.string().min(1), records: z.array(recordSchema).max(128), sku_options: z.array(skuSchema).max(5000) }).passthrough() }).passthrough();

export type MeasurementValue = z.infer<typeof valueSchema>;
export type MeasurementRecord = z.infer<typeof recordSchema>;
export type MeasurementSku = z.infer<typeof skuSchema>;
export type SizeMeasurementsData = z.infer<typeof responseSchema>["data"];
const pendingEnvelopeSchema = z.object({
  version: z.literal(1), product_key: z.string().min(1), actor: z.string().min(1),
  idempotency_key: z.string().min(1).max(256),
  body: z.object({ expected_revision_id: z.string().min(1), records: z.array(z.unknown()).max(128), change_reason: z.string().min(1).max(500) }).strict(),
}).strict();
const decimalPattern = /^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/;
function compareDecimals(left: string, right: string): number {
  const [leftWhole = "", leftFraction = ""] = left.split(".");
  const [rightWhole = "", rightFraction = ""] = right.split(".");
  if (leftWhole.length !== rightWhole.length) return leftWhole.length < rightWhole.length ? -1 : 1;
  if (leftWhole !== rightWhole) return leftWhole < rightWhole ? -1 : 1;
  const width = Math.max(leftFraction.length, rightFraction.length);
  const a = leftFraction.padEnd(width, "0"), b = rightFraction.padEnd(width, "0");
  return a === b ? 0 : a < b ? -1 : 1;
}

export function parseSizeMeasurements(payload: unknown): SizeMeasurementsData | null {
  const parsed = responseSchema.safeParse(payload);
  if (!parsed.success) return null;
  const data = parsed.data.data;
  const keys = new Set<string>();
  for (const record of data.records) {
    if (!record.record_key || record.record_key.length > 128 || keys.has(record.record_key) || record.sku_refs.length > 64
        || new Set(record.sku_refs).size !== record.sku_refs.length || !record.size_label.trim()
        || record.size_label.length > 120 || record.values.length > 32) return null;
    keys.add(record.record_key);
    const dimensions = new Set<string>();
    for (const value of record.values) {
      if (!/^[a-z][a-z0-9_]{0,63}$/.test(value.dimension) || !value.label_es.trim()
          || value.label_es.length > 120 || !["cm", "mm", "in"].includes(value.unit) || dimensions.has(value.dimension)
          || !decimalPattern.test(value.minimum) || !decimalPattern.test(value.maximum)
          || value.minimum.length > 24 || value.maximum.length > 24
          || value.minimum.replace(".", "").length > 18 || value.maximum.replace(".", "").length > 18
          || (value.minimum.split(".")[1]?.length ?? 0) > 6 || (value.maximum.split(".")[1]?.length ?? 0) > 6
          || compareDecimals(value.minimum, "0") <= 0 || compareDecimals(value.maximum, value.minimum) < 0) return null;
      dimensions.add(value.dimension);
    }
  }
  if (new Set(data.sku_options.map((item) => item.internal_sku)).size !== data.sku_options.length) return null;
  return structuredClone(data);
}

export function parsePendingSizeMeasurementIntent(raw: string | null, productKey: string, actor: string) {
  if (!raw || !productKey || !actor) return null;
  let decoded: unknown;
  try { decoded = JSON.parse(raw); } catch { return null; }
  const parsed = pendingEnvelopeSchema.safeParse(decoded);
  if (!parsed.success || parsed.data.product_key !== productKey || parsed.data.actor !== actor
      || !parsed.data.body.change_reason.trim()) return null;
  const records = parseSizeMeasurements({ data: {
    revision_id: parsed.data.body.expected_revision_id, records: parsed.data.body.records, sku_options: [],
  } });
  if (!records) return null;
  return {
    productKey: parsed.data.product_key,
    actor: parsed.data.actor,
    key: parsed.data.idempotency_key,
    body: { ...parsed.data.body, records: records.records },
  };
}

export function serializePendingSizeMeasurementIntent(intent: {
  productKey: string; actor: string; key: string;
  body: { expected_revision_id: string; records: MeasurementRecord[]; change_reason: string };
}): string {
  return JSON.stringify({ version: 1, product_key: intent.productKey, actor: intent.actor,
    idempotency_key: intent.key, body: intent.body });
}

export function isArchivedMeasurementRecord(record: MeasurementRecord, skuOptions: MeasurementSku[]): boolean {
  const active = new Set(skuOptions.filter((option) => option.active).map((option) => option.internal_sku));
  return record.sku_refs.some((sku) => !active.has(sku));
}

export function rebaseMeasurementRecords(base: MeasurementRecord[], local: MeasurementRecord[], latest: MeasurementRecord[]) {
  const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
  const original = new Map(base.map((item) => [item.record_key, item]));
  const edits = new Map(local.map((item) => [item.record_key, item]));
  const current = new Map(latest.map((item) => [item.record_key, item]));
  const merged = latest.map((item) => structuredClone(item));
  let conflicts = 0;
  for (const [key, old] of original) {
    const edit = edits.get(key), fresh = current.get(key);
    if (!edit) { if (fresh && !same(fresh, old)) conflicts++; const i = merged.findIndex((r) => r.record_key === key); if (i >= 0) merged.splice(i, 1); }
    else if (!fresh) { if (!same(edit, old)) { merged.push(structuredClone(edit)); conflicts++; } }
    else if (!same(edit, old)) { if (!same(fresh, old)) conflicts++; const i = merged.findIndex((r) => r.record_key === key); if (i >= 0) merged[i] = structuredClone(edit); }
  }
  for (const item of local) if (!original.has(item.record_key)) merged.push(structuredClone(item));
  return { records: merged, conflicts };
}

export function validateMeasurementRecords(records: MeasurementRecord[], reason: string): string | null {
  if (!reason.trim()) return "请填写修改理由。";
  for (const [index, record] of records.entries()) {
    if (!record.record_key || record.record_key.length > 128) return `第 ${index + 1} 条记录标识无效。`;
    if (!record.sku_refs.length) return `第 ${index + 1} 条记录缺少 SKU。`;
    if (record.sku_refs.length > 64 || new Set(record.sku_refs).size !== record.sku_refs.length) return `第 ${index + 1} 条记录的 SKU 选择无效。`;
    if (!record.size_label.trim() || record.size_label.length > 120) return `第 ${index + 1} 条记录缺少有效尺码名称。`;
    if (!record.values.length || record.values.length > 32) return `第 ${index + 1} 条记录需要 1 至 32 项测量。`;
    const dimensions = new Set<string>();
    for (const value of record.values) {
      if (!/^[a-z][a-z0-9_]{0,63}$/.test(value.dimension) || !value.label_es.trim() || value.label_es.length > 120 || dimensions.has(value.dimension)) return "测量项需要唯一且有效的西语名称。";
      dimensions.add(value.dimension);
      if (!["cm", "mm", "in"].includes(value.unit) || !decimalPattern.test(value.minimum) || !decimalPattern.test(value.maximum)
          || value.minimum.length > 24 || value.maximum.length > 24 || value.minimum.replace(".", "").length > 18 || value.maximum.replace(".", "").length > 18
          || (value.minimum.split(".")[1]?.length ?? 0) > 6 || (value.maximum.split(".")[1]?.length ?? 0) > 6
          || compareDecimals(value.minimum, "0") <= 0 || compareDecimals(value.maximum, value.minimum) < 0) return "测量项需使用有效单位、正数范围，且最大值不能小于最小值。";
    }
  }
  return null;
}
