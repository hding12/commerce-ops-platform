import { z } from "zod";

const workspaceResponse = z.object({
  data: z.object({
    product_key: z.string().min(1),
    product_name: z.string().optional(),
    revision_id: z.string().min(1),
    revision_number: z.number().int().optional(),
    styles: z.array(z.object({
      style_id: z.string().optional(),
      style_key: z.string().optional(),
      name: z.string().optional(),
      status: z.string().optional(),
      variants: z.array(z.object({
        variant_id: z.string().optional(),
        variant_key: z.string().optional(),
        status: z.string().optional(),
        internal_sku: z.string().nullable().optional(),
        dimensions: z.record(z.string(), z.unknown()).optional(),
        thumbnail_sha256: z.string().nullable().optional(),
      }).passthrough()).default([]),
    }).passthrough()).default([]),
  }).passthrough(),
}).passthrough();

const uniformPackaging = z.object({
  kind: z.literal("uniform"),
  packaging_id: z.string().min(1),
  product_key: z.string().min(1),
  units_per_sale: z.number().int().min(2),
  internal_skus: z.array(z.string().min(1)),
  hero_version_id: z.string().nullable().optional(),
  active: z.boolean(),
  version: z.number().int().positive(),
}).passthrough();

const fixedBundlePackaging = z.object({
  kind: z.literal("fixed_bundle"),
  packaging_id: z.string().min(1),
  product_key: z.string().min(1),
  version: z.number().int().positive(),
  name: z.string().min(1),
  components: z.array(z.object({ internal_sku: z.string().min(1), quantity: z.number().int().positive() })).min(1),
  units_per_sale: z.number().int().min(2),
  internal_skus: z.array(z.string().min(1)),
  hero_sha256: z.string().nullable().optional(),
  detail_sha256s: z.array(z.string()).default([]),
  publish_readiness: z.object({ ready: z.boolean(), issues: z.array(z.unknown()).optional() }).passthrough().optional(),
  active: z.boolean(),
}).passthrough();

export const packagingItemSchema = z.union([uniformPackaging, fixedBundlePackaging]);
export type PackagingItem = z.infer<typeof packagingItemSchema>;

const packagingsResponse = z.object({
  data: z.object({
    product_key: z.string().optional(),
    current_product_revision_id: z.string().optional(),
    items: z.array(z.unknown()).default([]),
    unit_basis_blocked_reason: z.string().nullable().optional(),
    unit_basis_confirmation_required: z.boolean().optional(),
    base_unit_confirmation_required: z.boolean().optional(),
    can_write: z.boolean().optional(),
  }).passthrough(),
}).passthrough();

const heroResponse = z.object({
  data: z.array(z.object({
    hero_version_id: z.string().min(1),
    product_key: z.string().min(1),
    version_name: z.string().nullable().optional(),
    status: z.string(),
    created_at: z.string().optional(),
    bindings: z.array(z.object({ variant_id: z.string().min(1), sha256: z.string().min(1) })).default([]),
  }).passthrough()),
}).passthrough();

export type Workspace = z.infer<typeof workspaceResponse>["data"];
export type HeroVersion = z.infer<typeof heroResponse>["data"][number];
export type PackagingRead = { currentRevisionId: string; items: PackagingItem[] };
export type TargetData = {
  key: string;
  workspace: Workspace;
  packagings: PackagingItem[];
  packagingRevisionId: string;
  heroes: HeroVersion[];
};

export function parseWorkspace(value: unknown): Workspace {
  return workspaceResponse.parse(value).data;
}

export function parsePackagings(value: unknown, productKey: string): PackagingRead {
  const response = packagingsResponse.parse(value).data;
  if (response.product_key && response.product_key !== productKey) throw new Error("销售包装返回的商品身份与当前目标不一致。");
  const items = response.items.map((item) => packagingItemSchema.parse(item)).filter((item) =>
    item.product_key === productKey && item.active === true && item.units_per_sale >= 2
      && (item.kind === "fixed_bundle" ? item.components.length > 0 : item.internal_skus.length > 0));
  return { currentRevisionId: response.current_product_revision_id || "", items };
}

export function parseHeroes(value: unknown, productKey: string): HeroVersion[] {
  return heroResponse.parse(value).data.filter((hero) => hero.product_key === productKey);
}
