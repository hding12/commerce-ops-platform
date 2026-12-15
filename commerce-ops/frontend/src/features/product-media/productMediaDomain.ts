import { z } from "zod";

export const SHA256 = /^[a-f0-9]{64}$/;
const opaque = z.string().min(1).max(256);
const mediaRef = z.object({ sha256: z.string().regex(SHA256), filename: z.string().nullable() }).passthrough();
const variant = z.object({ media_group_id: z.string().regex(/^mg-[a-f0-9]{64}$/).optional(), shared_detail_media: z.boolean().optional(), variant_id: opaque, variant_key: z.string(), status: z.string(), dimensions: z.record(z.string(), z.string()), internal_sku: z.string().nullable(), detail_media: z.array(mediaRef), name: z.string().optional() }).passthrough();
const style = z.object({ style_id: opaque, style_key: z.string(), name: z.string(), status: z.string(), variants: z.array(variant) }).passthrough();
export const workspaceEnvelope = z.object({ data: z.object({ product_key: z.string().min(1), product_name: z.string(), product_status: z.string(), product_type_key: z.string(), revision_id: opaque, revision_number: z.number().int().positive(), style_count: z.number().int().nonnegative(), variant_count: z.number().int().nonnegative(), active_variant_count: z.number().int().nonnegative(), styles: z.array(style), product_facts: z.record(z.string(), z.string()) }).passthrough() }).passthrough();
export type Workspace = z.infer<typeof workspaceEnvelope>["data"];
export type MediaStyle = Workspace["styles"][number];
export type MediaVariant = MediaStyle["variants"][number];

const asset = z.object({ sha256: z.string().regex(SHA256), basename: z.string(), image_format: z.string(), width: z.number().int().positive(), height: z.number().int().positive(), byte_size: z.number().int().positive(), created_at: z.string() }).passthrough();
export const galleryEnvelope = z.object({ data: z.array(asset) }).passthrough();
export type GalleryAsset = z.infer<typeof asset>;
const binding = z.object({ variant_id: opaque, sha256: z.string().regex(SHA256) }).passthrough();
const heroVersion = z.object({ hero_version_id: opaque, product_key: z.string(), version_name: z.string(), status: z.string(), created_at: z.string(), updated_at: z.string(), bindings: z.array(binding) }).passthrough();
export const singleHeroEnvelope = z.object({ data: heroVersion });
export const heroEnvelope = z.object({ data: z.array(heroVersion) }).passthrough();
export type HeroVersion = z.infer<typeof heroVersion>;
export const uploadEnvelope = z.object({ data: z.object({ mutation_id: opaque, product_key: z.string(), sha256: z.string().regex(SHA256), basename: z.string(), image_format: z.string(), width: z.number().int().positive(), height: z.number().int().positive(), byte_size: z.number().int().positive(), created_at: z.string(), replayed: z.boolean() }).passthrough() }).passthrough();
export const detailResultEnvelope = z.object({ data: z.object({ product_key: z.string(), action: z.string(), status: z.string(), source_revision_id: z.string(), source_revision_number: z.number().int().positive(), revision_id: z.string().nullable(), mutation_id: z.string().nullable(), replayed: z.boolean() }).passthrough() }).passthrough();
export const heroResultEnvelope = z.object({ data: z.object({ product_key: z.string(), action: z.string(), status: z.string(), hero_version_id: z.string().nullable(), mutation_id: z.string().nullable(), replayed: z.boolean() }).passthrough() }).passthrough();

export type PendingUpload = z.infer<typeof pendingUploadSchema>;
export type PendingWrite = { actor: string; productKey: string; endpoint: string; key: string; action: string; body: Record<string, unknown> };
const fileIdentity = z.object({
  fileName: z.string().min(1).max(255), byteSize: z.number().int().positive().max(20 * 1024 * 1024),
  sha256: z.string().regex(SHA256),
});
export const pendingUploadSchema = fileIdentity.extend({
  actor: z.string().min(1), productKey: z.string().min(1), key: z.string().min(1),
  original: fileIdentity.extend({ quality: z.number().min(0.8).max(1) }).strict().optional(),
}).strict();
export const pendingWriteSchema = z.object({ actor: z.string().min(1), productKey: z.string().min(1), endpoint: z.string().min(1), key: z.string().min(1), action: z.string().min(1), body: z.record(z.string(), z.unknown()) }).strict();
export const storageKey = (actor: string, productKey: string, kind: "upload" | "write") => `commerce-ops.product-media.${kind}.v1.${encodeURIComponent(actor)}.${encodeURIComponent(productKey)}`;
export const apiPath = (productKey: string, suffix: string) => `/api/v1/products/${encodeURIComponent(productKey)}/${suffix}`;
export const canWriteRole = (role: string | null) => ["EDITOR", "PUBLISHER", "ADMIN"].includes(role?.trim().toUpperCase() ?? "");
export function activeVariants(workspace: Workspace): Array<{ style: MediaStyle; variant: MediaVariant }> {
  return workspace.styles.flatMap((styleItem) => styleItem.status === "active" ? styleItem.variants.filter((item) => item.status === "active").map((item) => ({ style: styleItem, variant: item })) : []);
}
export function usedHashes(workspace: Workspace, versions: HeroVersion[]): Set<string> {
  const used = new Set<string>();
  for (const styleItem of workspace.styles) for (const item of styleItem.variants) for (const ref of item.detail_media) used.add(ref.sha256);
  for (const version of versions) for (const item of version.bindings) used.add(item.sha256);
  return used;
}
export function chooseHero(versions: HeroVersion[]): string | null {
  const compare = (a: HeroVersion, b: HeroVersion) => Date.parse(b.updated_at || b.created_at) - Date.parse(a.updated_at || a.created_at);
  return versions.filter((item) => item.status === "ready").sort(compare)[0]?.hero_version_id
    ?? versions.filter(item=>item.status !== "archived").sort(compare)[0]?.hero_version_id ?? null;
}
export function validateHeroName(value: string): string | null {
  return /^[\p{L}\p{Nd}_-]{1,60}$/u.test(value) ? null : "名称须为 1–60 个字母、数字、短横线或下划线，不能包含空格。";
}
export function mediaDiagnostics(workspace: Workspace, versions: HeroVersion[], assets: GalleryAsset[]) {
  const existing = new Set(assets.map((item) => item.sha256));
  const rows = activeVariants(workspace);
  const issues: Array<{ key: string; variantId: string; severity: "高" | "中"; impact: string; fact: string; suggestion: string; view: "hero" | "detail" | "gallery" }> = [];
  for (const { style: styleItem, variant: item } of rows) {
    const label = `${styleItem.name} · ${item.name || item.variant_key} (${item.internal_sku ?? "未分配 SKU"})`;
    const boundVersions = versions.filter((hero) => hero.bindings.some((bindingItem) => bindingItem.variant_id === item.variant_id));
    const hasReady = boundVersions.some((hero) => hero.status === "ready");
    const hasDraft = boundVersions.some((hero) => hero.status === "draft");
    if (!hasReady && !hasDraft) issues.push({ key: `hero:${item.variant_id}`, variantId: item.variant_id, severity: "高", impact: label, fact: "没有 DRAFT / READY 主图版本绑定到该活动变体。", suggestion: "新建主图草稿并为该变体绑定图片，再保存为可用版本。", view: "hero" });
    else if (!hasReady && hasDraft) issues.push({ key: `hero-draft:${item.variant_id}`, variantId: item.variant_id, severity: "中", impact: label, fact: "主图只绑定在草稿中，暂没有 READY 可用版本。", suggestion: "补齐绑定并将主图草稿保存为可用版本。", view: "hero" });
    if (item.detail_media.length === 0) issues.push({ key: `detail:${item.variant_id}`, variantId: item.variant_id, severity: "中", impact: label, fact: "当前详情图列表为空。", suggestion: "为该变体添加至少一张详情图。", view: "detail" });
    for (const ref of item.detail_media) if (!existing.has(ref.sha256)) issues.push({ key: `missing:${item.variant_id}:${ref.sha256}`, variantId: item.variant_id, severity: "高", impact: label, fact: `详情图引用 ${ref.sha256.slice(0, 12)}… 不在素材库中。`, suggestion: "核对素材引用并替换详情图。", view: "detail" });
  }
  for (const hero of versions) for (const ref of hero.bindings) if (!existing.has(ref.sha256)) issues.push({ key: `hero-media:${hero.hero_version_id}:${ref.variant_id}:${ref.sha256}`, variantId: ref.variant_id, severity: "高", impact: `主图版本「${hero.version_name || hero.hero_version_id}」`, fact: `图片引用 ${ref.sha256.slice(0, 12)}… 不在素材库中。`, suggestion: "在素材库重新上传对应图片并重新绑定。", view: "gallery" });
  return issues;
}

export function colorMediaGroups(rows: ReturnType<typeof activeVariants>) {
  const groups = new Map<string, typeof rows>();
  for (const row of rows) {
    const key = row.variant.media_group_id ?? row.variant.variant_id;
    groups.set(key, [...(groups.get(key) ?? []), row]);
  }
  return [...groups].map(([id, members]) => ({ id, members, ...members[0]! }));
}
