import { z } from "zod";

const optionVariant = z.object({
  variant_id: z.string().min(1), variant_key: z.string().min(1), name: z.string(), status: z.string(),
  color: z.string().nullable(), size: z.string().nullable(),
}).passthrough();
const optionStyle = z.object({
  style_id: z.string().min(1), style_key: z.string().min(1), name: z.string(), status: z.string(), variants: z.array(optionVariant),
}).passthrough();
export const optionsEnvelopeSchema = z.object({ data: z.object({ revision_id: z.string().min(1), styles: z.array(optionStyle) }).passthrough() }).passthrough();
export type StructureOptions = z.infer<typeof optionsEnvelopeSchema>["data"];

const mediaSchema = z.object({ sha256: z.string().regex(/^[a-f0-9]{64}$/), filename: z.string().nullable() }).passthrough();
const workspaceVariantSchema = z.object({
  variant_id: z.string().min(1), variant_key: z.string().min(1), status: z.string(),
  dimensions: z.object({ color: z.string().optional(), size: z.string().optional() }).passthrough(),
  internal_sku: z.string().nullable(), detail_media: z.array(mediaSchema), name: z.string().optional(),
}).passthrough();
const workspaceStyleSchema = z.object({ style_id: z.string().min(1), style_key: z.string().min(1), name: z.string(), status: z.string(), variants: z.array(workspaceVariantSchema) }).passthrough();
export const workspaceEnvelopeSchema = z.object({ data: z.object({
  product_key: z.string().min(1), revision_id: z.string().min(1), styles: z.array(workspaceStyleSchema),
}).passthrough() }).passthrough();
export type Workspace = z.infer<typeof workspaceEnvelopeSchema>["data"];
export type WorkspaceStyle = Workspace["styles"][number];
export type WorkspaceVariant = WorkspaceStyle["variants"][number];

const heroBindingSchema = z.object({ variant_id: z.string().min(1), sha256: z.string().regex(/^[a-f0-9]{64}$/) }).passthrough();
const heroSchema = z.object({
  hero_version_id: z.string().min(1), product_key: z.string().min(1), version_name: z.string(), status: z.string(),
  created_at: z.string(), updated_at: z.string(), bindings: z.array(heroBindingSchema),
}).passthrough();
export const heroEnvelopeSchema = z.object({ data: z.array(heroSchema) }).passthrough();
export type HeroVersion = z.infer<typeof heroSchema>;

export type ArchiveBody = { expected_revision_id: string; variant_id: string; change_reason: string };
export type PendingArchive = { actor: string; productKey: string; endpoint: string; action: "archive-variant"; key: string; body: ArchiveBody };
export const archiveResultEnvelopeSchema = z.object({ data: z.object({
  revision_id: z.string().min(1), variant_id: z.string().min(1), status: z.literal("archived"), replayed: z.boolean(),
}).passthrough() }).passthrough();

export function apiPath(productKey: string, suffix: string): string {
  return `/api/v1/products/${encodeURIComponent(productKey)}/${suffix}`;
}
export function pendingStorageKey(actor: string, productKey: string): string {
  return `commerce-ops.product-structure-manage.archive.v1.${encodeURIComponent(actor)}.${encodeURIComponent(productKey)}`;
}
export function isValidArchiveBody(value: unknown): value is ArchiveBody {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const body = value as Record<string, unknown>;
  return Object.keys(body).length === 3 && Object.keys(body).every((key) => ["expected_revision_id", "variant_id", "change_reason"].includes(key))
    && typeof body.expected_revision_id === "string" && Boolean(body.expected_revision_id)
    && typeof body.variant_id === "string" && Boolean(body.variant_id)
    && typeof body.change_reason === "string" && Boolean(body.change_reason.trim());
}
export function isValidPendingArchive(value: unknown, actor: string, productKey: string): value is PendingArchive {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const pending = value as Partial<PendingArchive>;
  return pending.actor === actor && pending.productKey === productKey
    && pending.endpoint === apiPath(productKey, "structure/archive-variant") && pending.action === "archive-variant"
    && typeof pending.key === "string" && Boolean(pending.key) && isValidArchiveBody(pending.body);
}
export function chooseHero(versions: HeroVersion[], variantId: string): { sha256: string; versionName: string } | null {
  return versions.map((version, index) => ({ version, index }))
    .filter(({ version }) => version.status === "ready")
    .sort((left, right) => Date.parse(right.version.updated_at) - Date.parse(left.version.updated_at) || left.index - right.index)
    .flatMap(({ version }) => version.bindings.filter((binding) => binding.variant_id === variantId).map((binding) => ({ sha256: binding.sha256, versionName: version.version_name })))
    .at(0) ?? null;
}
