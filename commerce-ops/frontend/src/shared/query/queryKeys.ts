export interface RequestContext {
  actor: string;
  accountKey?: string;
  channel?: string;
  productKey?: string;
  revision?: number;
  categoryId?: string;
  familyId?: string;
  packagingVersion?: number;
  skuIds?: readonly string[];
  heroVersion?: number;
}

export function queryKey(context: RequestContext, ...parts: readonly unknown[]) {
  return [
    "commerce-ops",
    context.actor,
    context.accountKey ?? null,
    context.channel ?? null,
    context.productKey ?? null,
    context.revision ?? null,
    context.categoryId ?? null,
    context.familyId ?? null,
    context.packagingVersion ?? null,
    context.skuIds ? [...context.skuIds].sort() : null,
    context.heroVersion ?? null,
    ...parts,
  ] as const;
}
