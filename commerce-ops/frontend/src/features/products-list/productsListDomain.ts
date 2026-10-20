import { z } from "zod";

const token = z.string().min(1);
export const productSchema = z.object({
  product_key: token, name: z.string(), product_type_key: z.string().nullable().optional(), status: token,
  revision_id: token, revision_number: z.number().int().nonnegative(), style_count: z.number().int().nonnegative(),
  variant_count: z.number().int().nonnegative(), active_variant_count: z.number().int().nonnegative(),
  thumbnail_sha256: z.string().nullable().optional(), thumbnail_hero_version_name: z.string().nullable().optional(),
  intake_created_at: z.string().nullable().optional(),
}).passthrough();
export const catalogEnvelopeSchema = z.object({ data: z.object({ items: z.array(productSchema) }).passthrough() }).passthrough();
export const categorySchema = z.object({ category_id: token, parent_id: token.nullable(), label: z.string().min(1), sort_order: z.number().int().nonnegative() }).passthrough();
export const classificationItemSchema = z.object({
  product_key: token, category_id: token.nullable(), category_path: z.array(token),
  classification_source: z.enum(["manual", "suggested", "unclassified"]), classification_version: z.number().int().nonnegative(),
  needs_refinement: z.boolean(),
}).passthrough();
export const taxonomyEnvelopeSchema = z.object({ data: z.object({ taxonomy_version: z.number().int().positive(), categories: z.array(categorySchema), items: z.array(classificationItemSchema), can_write: z.boolean(), can_manage: z.boolean() }).passthrough() }).passthrough();
export const publicationsEnvelopeSchema = z.object({ data: z.object({ products: z.record(z.string(), z.object({
  state: z.enum(["published", "unpublished", "uncertain"]), pending_count: z.number().int().nonnegative(),
  channels: z.array(z.object({ channel: token, accounts: z.array(z.object({ channel_account_key: token, display_name: z.string() }).passthrough()) }).passthrough()),
}).passthrough()) }).passthrough() }).passthrough();
const accountSchema = z.object({ channel: token, channel_account_key: token, display_name: z.string(), status: token }).passthrough();
export const productListingsEnvelopeSchema = z.object({ data: z.object({ product_key: token, listings: z.array(z.object({
  listing_key: token, channel: token, channel_account_key: token, product_key: token,
  external_listing_id: token.nullable(), lifecycle_status: token,
}).passthrough()), accounts: z.array(accountSchema), visible_accounts: z.array(accountSchema).optional() }).passthrough() }).passthrough();
const observedSnapshotSchema = z.object({ listing_key: token, channel: token, channel_account_key: token, external_listing_id: token.nullable(), observed_at: z.string(), values: z.record(z.string(), z.union([z.string(), z.number()])) }).passthrough();
export const listingDetailEnvelopeSchema = z.object({ data: z.object({
  listing: z.object({ listing_key: token, channel: token, channel_account_key: token, product_key: token, external_listing_id: token.nullable() }).passthrough(),
  query: z.object({ query_status: z.enum(["succeeded", "failed"]), queried_at: z.string(), snapshot_is_stale: z.boolean().optional(), snapshot: observedSnapshotSchema.nullable().optional() }).passthrough().nullable().optional(),
}).passthrough() }).passthrough();

export type Product = z.infer<typeof productSchema>;
export type Category = z.infer<typeof categorySchema>;
export type ClassificationItem = z.infer<typeof classificationItemSchema>;
export type Taxonomy = z.infer<typeof taxonomyEnvelopeSchema>["data"];
export type PublicationSummary = z.infer<typeof publicationsEnvelopeSchema>["data"]["products"][string];
export type ProductListings = z.infer<typeof productListingsEnvelopeSchema>["data"];
export type ListingRecord = ProductListings["listings"][number];
export type ListingDetail = z.infer<typeof listingDetailEnvelopeSchema>["data"];

export function validateTaxonomy(value: unknown): Taxonomy {
  const data = taxonomyEnvelopeSchema.parse(value).data;
  const ids = new Set(data.categories.map((category) => category.category_id));
  if (ids.size !== data.categories.length) throw new Error("分类树包含重复节点。");
  for (const category of data.categories) {
    let parent = category.parent_id;
    let depth = 1;
    const seen = new Set([category.category_id]);
    while (parent !== null) {
      if (!ids.has(parent) || seen.has(parent) || depth >= 3) throw new Error("分类树层级或父节点无效。");
      seen.add(parent);
      parent = data.categories.find((node) => node.category_id === parent)!.parent_id;
      depth += 1;
    }
  }
  const productKeys = new Set<string>();
  for (const item of data.items) {
    if (productKeys.has(item.product_key)) throw new Error("商品分类快照包含重复商品。");
    productKeys.add(item.product_key);
    if ((item.category_id === null && item.category_path.length) || (item.category_id !== null && (!ids.has(item.category_id) || !same(item.category_path, categoryPathIds(item.category_id, data.categories))))) {
      throw new Error("商品分类路径与分类树不一致。");
    }
  }
  return data;
}
const same = (a: string[], b: string[]) => a.length === b.length && a.every((value, index) => value === b[index]);
export function categoryPathIds(id: string, categories: Category[]): string[] {
  const result: string[] = [];
  let current: string | null = id;
  while (current) { const node = categories.find((entry) => entry.category_id === current); if (!node) return []; result.unshift(current); current = node.parent_id; }
  return result;
}
export function categoryLabel(id: string | null, categories: Category[]): string {
  if (!id) return "待分类";
  const byId = new Map(categories.map((category) => [category.category_id, category.label]));
  return categoryPathIds(id, categories).map((key) => byId.get(key) ?? key).join(" / ");
}
export function categoryBelongs(item: ClassificationItem | undefined, selected: string): boolean {
  if (!selected) return true;
  if (selected === "__unclassified__") return item?.category_id === null || !item;
  return Boolean(item?.category_path.includes(selected));
}
export function sortProducts(products: Product[]): Product[] {
  return [...products].sort((a, b) => {
    const aTime = a.intake_created_at && Number.isFinite(Date.parse(a.intake_created_at)) ? Date.parse(a.intake_created_at) : null;
    const bTime = b.intake_created_at && Number.isFinite(Date.parse(b.intake_created_at)) ? Date.parse(b.intake_created_at) : null;
    if (aTime === null && bTime !== null) return 1;
    if (aTime !== null && bTime === null) return -1;
    if (aTime !== null && bTime !== null && aTime !== bTime) return bTime - aTime;
    return a.product_key.localeCompare(b.product_key);
  });
}
export function classificationBody(items: ClassificationItem[], selected: string, keys: string[]) {
  return { updates: keys.map((product_key) => ({ product_key, category_id: selected === "__unclassified__" ? null : selected, expected_version: items.find((item) => item.product_key === product_key)?.classification_version ?? 0 })), change_reason: "web_catalog_classification" };
}
export function validateClassificationResult(value: unknown, updates: ReturnType<typeof classificationBody>["updates"]) {
  const parsed = z.object({ data: z.object({ replayed: z.boolean(), items: z.array(classificationItemSchema) }).passthrough() }).passthrough().parse(value).data;
  if (parsed.items.length !== updates.length) throw new Error("分类成功响应未覆盖全部目标。");
  const byKey = new Map(parsed.items.map((item) => [item.product_key, item]));
  for (const update of updates) {
    const item = byKey.get(update.product_key);
    if (!item || item.classification_version !== update.expected_version + 1 || item.category_id !== update.category_id) throw new Error("分类成功响应与目标版本不一致。");
  }
  return parsed;
}
export function validateCategoryResult(value: unknown, categoryId: string, expectedVersion: number) {
  const parsed = z.object({ data: z.object({ replayed: z.boolean(), taxonomy_version: z.number().int(), categories: z.array(categorySchema) }).passthrough() }).passthrough().parse(value).data;
  if (parsed.taxonomy_version !== expectedVersion + 1 || !parsed.categories.some((item) => item.category_id === categoryId)) throw new Error("类目成功响应与目标版本不一致。");
  return parsed;
}
