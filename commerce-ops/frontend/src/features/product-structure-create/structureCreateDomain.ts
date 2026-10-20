import { z } from "zod";

const optionSchema = z.object({ value: z.string(), label: z.string() }).passthrough();
const dimensionSchema = z.object({
  key: z.string(), usage: z.string(), required: z.boolean(), options: z.array(z.string()),
}).passthrough();
const fieldSchema = z.object({
  key: z.string(), scope: z.string(), label: z.string(), type: z.string(),
  units: z.array(z.string()), unit: z.string().nullable(), required: z.boolean(),
  options: z.array(optionSchema), hint: z.string(),
}).passthrough();
const variantSchema = z.object({
  name: z.string(), variant_key: z.string(), variant_id: z.string(), status: z.string(),
  color: z.string().nullable(), size: z.string().nullable(),
}).passthrough();
const styleSchema = z.object({
  style_id: z.string(), style_key: z.string(), name: z.string(), status: z.string(),
  variants: z.array(variantSchema),
}).passthrough();
export const optionsEnvelopeSchema = z.object({ data: z.object({
  revision_id: z.string().min(1), styles: z.array(styleSchema), dimensions: z.array(dimensionSchema), fields: z.array(fieldSchema),
}).passthrough() }).passthrough();
export type StructureOptions = z.infer<typeof optionsEnvelopeSchema>["data"];
export type StructureStyle = StructureOptions["styles"][number];
export type StructureDimension = StructureOptions["dimensions"][number];
export type StructureField = StructureOptions["fields"][number];

const mediaItemSchema = z.object({
  sha256: z.string().regex(/^[a-f0-9]{64}$/), basename: z.string(), image_format: z.string(),
  width: z.number().int().positive(), height: z.number().int().positive(), byte_size: z.number().int().positive(), created_at: z.string(),
}).passthrough();
export const galleryEnvelopeSchema = z.object({ data: z.array(mediaItemSchema) }).passthrough();
export type GalleryMedia = z.infer<typeof mediaItemSchema>;

export const suggestionEnvelopeSchema = z.object({ data: z.object({
  name_es: z.string(), variant_name_es: z.string().nullable().optional(),
  explanation_zh: z.string().optional(), conflict: z.unknown().optional(),
}).passthrough() }).passthrough();
export const createEnvelopeSchema = z.object({ data: z.object({
  revision_id: z.string().min(1), mutation_id: z.string().min(1), replayed: z.boolean(),
  style_id: z.string().min(1), style_key: z.string().min(1), variant_id: z.string().min(1),
  variant_key: z.string().min(1), internal_sku: z.string().min(1),
}).passthrough() }).passthrough();
export const uploadEnvelopeSchema = z.object({ data: mediaItemSchema.passthrough() }).passthrough();

export type FieldValue = string | boolean | string[] | { amount?: string; minimum?: string; maximum?: string; unit: string };
export type CreateBody = {
  expected_revision_id: string;
  kind: "style" | "variant";
  style_id?: string;
  name_es: string;
  variant_name_es?: string;
  dimensions: Record<string, string | null>;
  fields: Record<string, FieldValue>;
  media_sha256: string[];
};
export type PendingCreate = { actor: string; productKey: string; endpoint: string; key: string; body: CreateBody };
export type PendingUpload = { actor: string; productKey: string; endpoint: string; key: string; filename: string; size: number; lastModified: number; sha256: string };

export function apiPath(productKey: string, suffix: string): string {
  return `/api/v1/products/${encodeURIComponent(productKey)}/${suffix}`;
}
export function normalizedName(value: string): string {
  return value.normalize("NFKC").trim().replace(/\s+/gu, " ").toLocaleLowerCase("es").replace(/ß/g, "ss").replace(/ς/g, "σ");
}
export function duplicateName(value: string, names: string[]): boolean {
  const normalized = normalizedName(value);
  return Boolean(normalized) && names.some((name) => normalizedName(name) === normalized);
}
export function isValidCreateBody(value: unknown): value is CreateBody {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const body = value as Record<string, unknown>;
  const allowed = new Set(["expected_revision_id", "kind", "style_id", "name_es", "variant_name_es", "dimensions", "fields", "media_sha256"]);
  if (Object.keys(body).some((key) => !allowed.has(key)) || typeof body.expected_revision_id !== "string" || !body.expected_revision_id
      || !["style", "variant"].includes(String(body.kind)) || typeof body.name_es !== "string" || !body.name_es.trim()
      || !body.dimensions || typeof body.dimensions !== "object" || Array.isArray(body.dimensions)
      || !body.fields || typeof body.fields !== "object" || Array.isArray(body.fields)
      || !Array.isArray(body.media_sha256) || body.media_sha256.length === 0
      || body.media_sha256.some((item) => typeof item !== "string" || !/^[a-f0-9]{64}$/.test(item))) return false;
  if (body.kind === "variant" && (typeof body.style_id !== "string" || !body.style_id)) return false;
  if (body.kind === "style" && (typeof body.variant_name_es !== "string" || !body.variant_name_es.trim())) return false;
  if (body.kind === "variant" && body.variant_name_es !== undefined) return false;
  if (body.kind === "style" && body.style_id !== undefined) return false;
  return Object.values(body.dimensions).every((item) => item === null || typeof item === "string")
    && Object.values(body.fields).every((item) => item === null || ["string", "boolean", "number", "object"].includes(typeof item) || Array.isArray(item));
}
export function isValidPendingCreate(value: unknown, actor: string, productKey: string): value is PendingCreate {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const pending = value as Partial<PendingCreate>;
  return pending.actor === actor && pending.productKey === productKey && pending.endpoint === apiPath(productKey, "structure")
    && typeof pending.key === "string" && pending.key.length > 0 && isValidCreateBody(pending.body);
}
export function isValidPendingUpload(value: unknown, actor: string, productKey: string): value is PendingUpload {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const pending = value as Partial<PendingUpload>;
  return pending.actor === actor && pending.productKey === productKey && pending.endpoint === apiPath(productKey, "gallery")
    && typeof pending.key === "string" && pending.key.length > 0 && typeof pending.filename === "string"
    && Number.isInteger(pending.size) && Number(pending.size) > 0 && Number.isInteger(pending.lastModified)
    && typeof pending.sha256 === "string" && /^[a-f0-9]{64}$/.test(pending.sha256);
}
export function pendingStorageKey(actor: string, productKey: string, action: "create" | "upload"): string {
  return `commerce-ops.product-structure-create.${action}.v1.${encodeURIComponent(actor)}.${encodeURIComponent(productKey)}`;
}
