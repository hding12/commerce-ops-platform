import type { AttributeTaskRequest, EvidenceClaim } from "./publishAiApi";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";

export type AiContext = {
  actor: string;
  channel: string;
  accountKey: string;
  productKey: string;
  revisionId: string;
  categoryId: string;
  parisCategoryId: string;
  heroVersionId: string;
  selectedSkuSignature: string;
  manualSignature: string;
};

export type PendingSuggestion = { key: string; attributeId: string; value: string; reason: string };

export function actorId(): string {
  return document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() || "";
}

export function contextKey(context: AiContext): string {
  return JSON.stringify(context);
}

export function taskStorageKey(context: AiContext): string {
  return `commerce-ops:publish-ai:v1:${encodeURIComponent(context.actor)}:${encodeURIComponent(contextKey(context))}`;
}

export function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

function stringMap(value: unknown): Record<string, string> {
  return Object.fromEntries(Object.entries(asRecord(value))
    .filter((entry): entry is [string, string] => typeof entry[1] === "string"));
}

function stringLists(value: unknown): Record<string, string[]> {
  return Object.fromEntries(Object.entries(asRecord(value)).filter(([, item]) => Array.isArray(item))
    .map(([key, item]) => [key, (item as unknown[]).filter((id): id is string => typeof id === "string")]));
}

export function manualLocks(snapshot: PublishDraftSnapshot): {
  lockedAttributes: string[];
  lockedVariantAttributes: Record<string, string[]>;
  manualValues: Record<string, unknown>;
} {
  const values = stringMap(snapshot.categoryAttributes);
  const sources = stringMap(snapshot.attributeSources);
  const lockedAttributes = Object.keys({ ...values, ...sources }).filter((id) =>
    sources[id] === "manual" || (Boolean(values[id]?.trim()) && sources[id] !== "ai"),
  ).sort();
  const variantValues = asRecord(snapshot.variationAttributes);
  const variantSources = asRecord(snapshot.variationAttributeSources);
  const lockedBySku: Record<string, string[]> = {};
  const manualValues: Record<string, unknown> = {};
  for (const sku of new Set([...Object.keys(variantValues), ...Object.keys(variantSources)])) {
    const rowValues = stringMap(variantValues[sku]);
    const rowSources = stringMap(variantSources[sku]);
    const ids = Object.keys({ ...rowValues, ...rowSources }).filter((id) =>
      rowSources[id] === "manual" || (Boolean(rowValues[id]?.trim()) && rowSources[id] !== "ai"),
    ).sort();
    if (ids.length) lockedBySku[sku] = ids;
    const row: Record<string, unknown> = {};
    for (const id of ids) row[id] = rowValues[id] ?? "";
    if (ids.length) manualValues[sku] = row;
  }
  const variantKeysBySku = new Map<string, string[]>();
  for (const member of (Array.isArray(snapshot.selected) ? snapshot.selected : []).map(asRecord)) {
    const sku = typeof member.internal_sku === "string" ? member.internal_sku : "";
    const variantKey = typeof member.variant_key === "string" ? member.variant_key : "";
    if (sku && variantKey) variantKeysBySku.set(sku, [...(variantKeysBySku.get(sku) ?? []), variantKey]);
  }
  const lockedVariantAttributes: Record<string, string[]> = {};
  for (const [sku, ids] of Object.entries(lockedBySku)) {
    for (const variantKey of variantKeysBySku.get(sku) ?? []) {
      lockedVariantAttributes[variantKey] = [...new Set([...(lockedVariantAttributes[variantKey] ?? []), ...ids])].sort();
    }
  }
  const manualProductValues = Object.fromEntries(lockedAttributes.map((id) => [id, values[id] ?? ""]));
  return { lockedAttributes, lockedVariantAttributes, manualValues: { ...manualProductValues, variants: manualValues } };
}

export function eligibleEvidenceIds(claims: EvidenceClaim[], selected: Record<string, boolean>): string[] {
  const allowed = new Set(claims.map((claim) => claim.evidence_id));
  return [...new Set(Object.entries(selected).filter(([id, checked]) => checked && allowed.has(id)).map(([id]) => id))].sort();
}

function schemaIdsFrom(value: unknown): Set<string> | null {
  if (!Array.isArray(value)) return null;
  return new Set(value.flatMap((item) => {
    const row = asRecord(item);
    return typeof row.attribute_id === "string" ? [row.attribute_id] : [];
  }));
}

function knownSchemaIds(snapshot: PublishDraftSnapshot, schema: unknown, scope: "product" | "variant"): Set<string> | null {
  const scoped = asRecord(schema);
  if (Array.isArray(schema)) return schemaIdsFrom(schema);
  if (scope === "product" && Array.isArray(scoped.productAttributes)) return schemaIdsFrom(scoped.productAttributes);
  if (scope === "variant" && Array.isArray(scoped.variantAttributes)) return schemaIdsFrom(scoped.variantAttributes);
  const raw = schema ?? snapshot.categorySchema ?? snapshot.attributeSchema ?? snapshot.categoryAttributesSchema;
  return schemaIdsFrom(raw);
}

function isProtected(value: unknown, source: unknown): boolean {
  return source === "manual" || (typeof value === "string" && Boolean(value.trim()) && source !== "ai");
}

function listUnion(current: unknown, additions: string[]): string[] {
  return [...new Set([...(Array.isArray(current) ? current.filter((item): item is string => typeof item === "string") : []), ...additions])].sort();
}

/** Merge by stable attribute and variant identities, preserving manual values and explicit clears. */
export function applyAttributeResult(
  snapshot: PublishDraftSnapshot,
  result: Record<string, unknown>,
  schema?: unknown,
): { snapshot: PublishDraftSnapshot; pending: PendingSuggestion[]; applied: number } {
  const categoryAttributes = stringMap(snapshot.categoryAttributes);
  const attributeSources = stringMap(snapshot.attributeSources);
  const variationAttributes = Object.fromEntries(Object.entries(asRecord(snapshot.variationAttributes))
    .map(([sku, values]) => [sku, stringMap(values)]));
  const variationAttributeSources = Object.fromEntries(Object.entries(asRecord(snapshot.variationAttributeSources))
    .map(([sku, sources]) => [sku, stringMap(sources)]));
  const productSchemaIds = knownSchemaIds(snapshot, schema, "product");
  const variantSchemaIds = knownSchemaIds(snapshot, schema, "variant");
  const reviewRequiredAttributes = Array.isArray(snapshot.reviewRequiredAttributes)
    ? [...snapshot.reviewRequiredAttributes.filter((id): id is string => typeof id === "string")] : [];
  const reviewRequiredVariantAttributes = stringLists(snapshot.reviewRequiredVariantAttributes);
  const pending: PendingSuggestion[] = [];
  let applied = 0;

  const attributes = asRecord(result.attributes ?? result.optional_attributes);
  for (const [id, raw] of Object.entries(attributes)) {
    if (typeof raw !== "string" || !raw.trim()) {
      pending.push({ key: id, attributeId: id, value: String(raw ?? ""), reason: "返回值格式待核对" });
      reviewRequiredAttributes.push(id);
      continue;
    }
    if (isProtected(categoryAttributes[id], attributeSources[id])) continue;
    categoryAttributes[id] = raw;
    attributeSources[id] = "ai";
    applied += 1;
    if (!productSchemaIds?.has(id)) {
      reviewRequiredAttributes.push(id);
      pending.push({ key: `product:${id}`, attributeId: id, value: raw, reason: "当前页面没有可核对的官方属性 Schema，建议已保留，需复核" });
    }
  }

  const unfilledAttributes = asRecord(result.unfilled_attributes);
  for (const [id, reason] of Object.entries(unfilledAttributes)) {
    if (reason === "manual_value_locked" || Boolean(categoryAttributes[id]?.trim())
      || isProtected(categoryAttributes[id], attributeSources[id])) continue;
    pending.push({ key: `unfilled:${id}`, attributeId: id, value: "", reason: typeof reason === "string" ? reason : "AI 未能提供该属性值" });
    reviewRequiredAttributes.push(id);
  }

  const selected = Array.isArray(snapshot.selected) ? snapshot.selected.map(asRecord) : [];
  const byVariantKey = new Map<string, string[]>();
  for (const member of selected) {
    if (typeof member.variant_key !== "string" || typeof member.internal_sku !== "string") continue;
    byVariantKey.set(member.variant_key, [...(byVariantKey.get(member.variant_key) ?? []), member.internal_sku]);
  }
  const variantSuggestions = asRecord(result.variant_attributes);
  for (const [variantKey, rawAttributes] of Object.entries(variantSuggestions)) {
    const skuCandidates = byVariantKey.get(variantKey) ?? [];
    const suggestionMap = asRecord(rawAttributes);
    if (skuCandidates.length !== 1) {
      for (const [id, value] of Object.entries(suggestionMap)) {
        const text = typeof value === "string" ? value : String(value ?? "");
        pending.push({ key: `variant:${variantKey}:${id}`, attributeId: id, value: text,
          reason: skuCandidates.length ? "变体身份不唯一，未映射到 SKU" : "当前选择中没有对应 variant_key，未猜测 SKU" });
      }
      reviewRequiredVariantAttributes[variantKey] = listUnion(reviewRequiredVariantAttributes[variantKey], Object.keys(suggestionMap));
      continue;
    }
    const sku = skuCandidates[0]!;
    const values = variationAttributes[sku] ?? (variationAttributes[sku] = {});
    const sources = variationAttributeSources[sku] ?? (variationAttributeSources[sku] = {});
    for (const [id, raw] of Object.entries(suggestionMap)) {
      if (typeof raw !== "string" || !raw.trim()) {
        pending.push({ key: `variant:${variantKey}:${id}`, attributeId: id, value: String(raw ?? ""), reason: "返回值格式待核对" });
        reviewRequiredVariantAttributes[variantKey] = listUnion(reviewRequiredVariantAttributes[variantKey], [id]);
        continue;
      }
      if (isProtected(values[id], sources[id])) continue;
      values[id] = raw;
      sources[id] = "ai";
      applied += 1;
      if (!variantSchemaIds?.has(id)) {
        reviewRequiredVariantAttributes[variantKey] = listUnion(reviewRequiredVariantAttributes[variantKey], [id]);
        pending.push({ key: `variant:${variantKey}:${id}`, attributeId: id, value: raw,
          reason: "当前页面没有可核对的官方属性 Schema，建议已保留，需复核" });
      }
    }
  }
  const unfilledVariants = asRecord(result.unfilled_variant_attributes);
  for (const [variantKey, rawAttributes] of Object.entries(unfilledVariants)) {
    const skuCandidates = byVariantKey.get(variantKey) ?? [];
    const reasons = asRecord(rawAttributes);
    for (const [id, reason] of Object.entries(reasons)) {
      if (skuCandidates.length === 1) {
        const values = variationAttributes[skuCandidates[0]!] ?? {};
        const sources = variationAttributeSources[skuCandidates[0]!] ?? {};
        if (reason === "manual_value_locked" || Boolean(values[id]?.trim()) || isProtected(values[id], sources[id])) continue;
      }
      pending.push({ key: `unfilled:variant:${variantKey}:${id}`, attributeId: id, value: "",
        reason: typeof reason === "string" ? reason : "AI 未能提供该变体属性值" });
    }
    reviewRequiredVariantAttributes[variantKey] = listUnion(reviewRequiredVariantAttributes[variantKey], Object.keys(reasons));
  }
  for (const [variantKey, ids] of Object.entries(stringLists(result.review_required_variant_attributes))) {
    reviewRequiredVariantAttributes[variantKey] = listUnion(reviewRequiredVariantAttributes[variantKey], ids);
  }
  const serverReview = Array.isArray(result.review_required_attributes)
    ? result.review_required_attributes.filter((id): id is string => typeof id === "string") : [];
  const defaulted = Array.isArray(result.defaulted_attributes)
    ? result.defaulted_attributes.filter((id): id is string => typeof id === "string") : [];
  return {
    snapshot: {
      ...snapshot,
      categoryAttributes,
      attributeSources,
      variationAttributes,
      variationAttributeSources,
      reviewRequiredAttributes: listUnion(reviewRequiredAttributes, [...serverReview, ...defaulted]),
      reviewRequiredVariantAttributes,
    },
    pending,
    applied,
  };
}

export function makeTaskRequest(input: {
  snapshot: PublishDraftSnapshot;
  accountKey: string;
  productKey: string;
  revisionId: string;
  categoryId: string;
  parisCategoryId?: string;
  heroVersionId?: string;
  previewId: string;
  approvedEvidenceIds: string[];
}): AttributeTaskRequest {
  const locks = manualLocks(input.snapshot);
  return {
    channel_account_key: input.accountKey,
    product_key: input.productKey,
    source_revision_id: input.revisionId,
    category_id: input.categoryId,
    ...(input.parisCategoryId ? { paris_category_id: input.parisCategoryId } : {}),
    hero_version_id: input.heroVersionId || null,
    description: null,
    evidence_preview_id: input.previewId,
    approved_evidence_ids: input.approvedEvidenceIds,
    locked_attributes: locks.lockedAttributes,
    locked_variant_attributes: locks.lockedVariantAttributes,
  };
}

