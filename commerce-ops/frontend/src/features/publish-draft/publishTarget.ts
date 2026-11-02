import { z } from "zod";
import { apiRequest } from "../../shared/api/client";

const accountSchema = z.object({
  channel: z.string(),
  channel_account_key: z.string(),
  display_name: z.string(),
  status: z.string(),
}).passthrough();

const accountsResponseSchema = z.object({
  data: z.object({ accounts: z.array(accountSchema) }).passthrough(),
}).passthrough();

const skuOptionSchema = z.object({
  variant_id: z.string().nullable().optional(),
  variant_key: z.string().nullable().optional(),
  style_name: z.string().nullable().optional(),
  style_key: z.string().nullable().optional(),
  dimensions: z.record(z.string(), z.unknown()).default({}),
  thumbnail_sha256: z.string().nullable().optional(),
  internal_sku: z.string(),
});

const workspaceSchema = z.object({
  data: z.object({
    product_key: z.string().min(1),
    product_name: z.string().optional(),
    revision_id: z.string().min(1),
    styles: z.array(z.object({
      name: z.string().nullable().optional(),
      style_key: z.string().nullable().optional(),
      status: z.string().nullable().optional(),
      variants: z.array(z.object({
        variant_id: z.string().nullable().optional(),
        variant_key: z.string().nullable().optional(),
        status: z.string().nullable().optional(),
        internal_sku: z.string().nullable().optional(),
        dimensions: z.record(z.string(), z.unknown()).optional(),
        thumbnail_sha256: z.string().nullable().optional(),
      }).passthrough()).default([]),
    }).passthrough()).default([]),
  }).passthrough(),
}).passthrough();

export type PublishAccount = z.infer<typeof accountSchema>;
export type SkuOption = z.infer<typeof skuOptionSchema>;
export type ProductWorkspace = z.infer<typeof workspaceSchema>["data"];

export async function loadPublishAccounts(): Promise<PublishAccount[]> {
  const response = await apiRequest("/api/v1/channel/accounts", { schema: accountsResponseSchema });
  return response.data.accounts;
}

export async function loadProductWorkspace(productKey: string): Promise<ProductWorkspace> {
  const response = await apiRequest(`/api/v1/products/${encodeURIComponent(productKey)}/media-workspace`, {
    schema: workspaceSchema,
  });
  if (response.data.product_key !== productKey) {
    throw new Error("商品工作区返回的商品身份与当前目标不一致，已停止创建草稿。");
  }
  return response.data;
}

/** Mirrors the legacy publisher's active Style/Variant SKU projection. */
export function skuOptionsOf(workspace: ProductWorkspace): SkuOption[] {
  const options: SkuOption[] = [];
  for (const style of workspace.styles) {
    if (style.status && style.status !== "active") continue;
    for (const variant of style.variants) {
      if (typeof variant.internal_sku !== "string" || !variant.internal_sku
          || (variant.status && variant.status !== "active")) continue;
      options.push(skuOptionSchema.parse({
        internal_sku: variant.internal_sku,
        variant_id: variant.variant_id,
        variant_key: variant.variant_key,
        style_name: style.name || style.style_key,
        style_key: style.style_key,
        dimensions: variant.dimensions ?? {},
        thumbnail_sha256: variant.thumbnail_sha256,
      }));
    }
  }
  return options;
}

export function skuLabelText(option: SkuOption): string {
  const dimensions = Object.keys(option.dimensions)
    .filter((key) => option.dimensions[key] !== null && option.dimensions[key] !== "")
    .sort()
    .map((key) => String(option.dimensions[key]));
  const parts = [option.style_name || option.style_key || "", ...dimensions].filter(Boolean);
  return parts.length ? parts.join(" · ") : option.variant_key || option.internal_sku;
}
