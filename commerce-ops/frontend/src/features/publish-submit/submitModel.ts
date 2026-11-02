import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";

type Row = Record<string, unknown>;
const OPAQUE_TOKEN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/;

export type PlanDraftBody = {
  channel_account_key: string;
  product_key: string;
  source_revision_id: string;
  listing_mode: "one_listing_with_variations" | "one_listing_per_sku";
  members: Row[];
  content: Row;
  hero_version_refs: string[];
  packaging_id?: string;
  packaging_version?: number;
};

function row(value: unknown): Row {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Row : {};
}

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}
function isOpaqueToken(value: unknown): value is string {
  return typeof value === "string" && OPAQUE_TOKEN.test(value);
}

function hasControlCharacters(value: string, allowNewlines = false): boolean {
  for (const character of value) {
    const code = character.charCodeAt(0);
    if (code === 0x7f || code < 0x20 && !(allowNewlines && (code === 0x09 || code === 0x0a || code === 0x0d))) return true;
  }
  return false;
}

function positiveInteger(value: unknown, label: string): number {
  const source = typeof value === "number" && Number.isInteger(value) ? String(value) : value;
  if (typeof source !== "string" || !/^\d+$/.test(source) || !Number.isSafeInteger(Number(source)) || Number(source) < 1) {
    throw new Error(`${label}必须填写正整数。`);
  }
  return Number(source);
}

function mapTextValues(value: unknown, limit: number): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [key, raw] of Object.entries(row(value))) {
    if (typeof raw !== "string") throw new Error(`属性 ${key} 必须为文本。`);
    const clean = raw.trim();
    if (!clean) continue;
    if (hasControlCharacters(clean) || clean.length > limit) throw new Error(`属性 ${key} 格式无效或过长。`);
    out[key] = clean.slice(0, limit);
  }
  return out;
}

function attributeMap(snapshot: PublishDraftSnapshot): Record<string, string> {
  return mapTextValues(snapshot.categoryAttributes ?? snapshot.attributes, 2000);
}

function variationMap(snapshot: PublishDraftSnapshot, memberKeys: string[], fixedBundle: boolean,
  listingMode: string, publishingModel: string, paris: boolean): Record<string, Record<string, string>> {
  const preservePerSku = listingMode === "one_listing_with_variations" || fixedBundle || paris || publishingModel === "user_product";
  if (!preservePerSku) return {};
  const raw = row(snapshot.variationAttributes ?? snapshot.variation_attributes);
  const result: Record<string, Record<string, string>> = {};
  for (const [saleKey, values] of Object.entries(raw)) {
    if (!memberKeys.includes(saleKey)) throw new Error(`变体属性引用未选成员 ${saleKey}。`);
    const cleanValues = mapTextValues(values, 2000);
    if (publishingModel !== "user_product" && Object.keys(cleanValues).length !== Object.keys(row(values)).length) {
      throw new Error(`销售成员 ${saleKey} 的变体属性不能为空。`);
    }
    result[saleKey] = cleanValues;
  }
  const nonempty = Object.entries(result).filter(([, values]) => Object.keys(values).length > 0);
  if (nonempty.length === 0) return {};
  if (publishingModel === "user_product" && !fixedBundle) return Object.fromEntries(nonempty);
  const shouldRequireUniform = listingMode === "one_listing_with_variations" || fixedBundle || paris;
  if (!shouldRequireUniform) return {};
  const dims = Object.keys(nonempty[0]![1]);
  for (const key of memberKeys) {
    const values = result[key] ?? {};
    for (const dim of dims) if (!values[dim]) throw new Error(`变体属性 ${dim} 在销售成员 ${key} 尚未填写。`);
    for (const dim of Object.keys(values)) if (!dims.includes(dim)) throw new Error(`销售成员 ${key} 的变体维度不一致。`);
  }
  const combinationOwners = new Map<string, string>();
  const canonicalValue = (value: string) => value.normalize("NFKC").trim().replace(/\s+/g, " ").toLocaleLowerCase("es-CL");
  for (const key of memberKeys) {
    const values = result[key] ?? {};
    const signature = JSON.stringify([...dims].sort().map((dimension) => [dimension, canonicalValue(values[dimension] ?? "")]));
    const previous = combinationOwners.get(signature);
    if (previous) throw new Error(`变体属性组合重复：${previous} 与 ${key} 的完整变体组合相同。请修改至少一个维度值。`);
    combinationOwners.set(signature, key);
  }
  return Object.fromEntries(nonempty);
}

export type PackagingContract = {
  kind: "uniform" | "fixed_bundle";
  packaging_id: string;
  product_key: string;
  version: number;
  units_per_sale: number;
  internal_skus: string[];
  name?: string;
  components?: Array<{ internal_sku: string; quantity: number }>;
};

export type PlanBuildContext = { channel: string; publishingModel?: "legacy" | "user_product"; packaging?: PackagingContract | null; packagingRevisionId?: string };

function selectedWithPackaging(snapshot: PublishDraftSnapshot, packaging: PackagingContract | null | undefined, packagingRevisionId?: string): PublishDraftSnapshot {
  const id = text(snapshot.packagingId ?? snapshot.packaging_id);
  const versionRaw = snapshot.packagingVersion ?? snapshot.packaging_version;
  if (!id) {
    if (packaging) throw new Error("包装读取与当前草稿不匹配。");
    return snapshot;
  }
  if (!isOpaqueToken(id)) throw new Error("已选包装 ID 无效。");
  if (!packaging || packaging.packaging_id !== id || packaging.version !== versionRaw
      || packaging.product_key !== text(snapshot.productKey)) throw new Error("已选包装未能按当前商品、版本重新读取。");
  if (packagingRevisionId && packagingRevisionId !== text(snapshot.revisionId ?? snapshot.sourceRevisionId ?? snapshot.source_revision_id)) {
    throw new Error("销售包装与当前商品 Revision 不一致；请重新读取包装。");
  }
  if (!Array.isArray(snapshot.selected) || snapshot.selected.length !== 1 && packaging.kind === "fixed_bundle") {
    throw new Error("固定组合必须只有一个销售成员。");
  }
  const selected = snapshot.selected.map(row);
  if (packaging.kind === "fixed_bundle") {
    const member = selected[0]!;
    if (member.internal_sku !== null || member.variant_key !== null
        || text(member.sale_identity) !== `${id}-v${packaging.version}`
        || !packaging.name || !packaging.components?.length
        || text(member.units) !== String(packaging.units_per_sale)) {
      throw new Error("固定组合销售身份、单位或当前包装组成未能核对。");
    }
    return { ...snapshot, selected: [{ ...member, packaging_kind: "fixed_bundle", packaging_name: packaging.name,
      components: packaging.components, units: String(packaging.units_per_sale) }] };
  }
  const allowed = new Set(packaging.internal_skus);
  if (selected.some((member) => !text(member.internal_sku) || !allowed.has(text(member.internal_sku))
      || text(member.units) !== String(packaging.units_per_sale))) {
    throw new Error("已选 SKU 或每套件数与当前均匀包装版本不匹配。");
  }
  return snapshot;
}

function membersOf(snapshot: PublishDraftSnapshot, listingMode: string, packagingId: string, packagingVersion: number | null) {
  if (!Array.isArray(snapshot.selected) || snapshot.selected.length === 0) throw new Error("至少选择一个发布成员。");
  const selected = snapshot.selected.map(row);
  const isBundle = selected.some((member) => member.packaging_kind === "fixed_bundle");
  if (isBundle && (selected.length !== 1 || listingMode !== "one_listing_per_sku")) {
    throw new Error("固定组合必须作为一个独立销售项发布。");
  }
  const members = selected.map((member) => {
    const price = positiveInteger(member.price_clp ?? member.price, "售价");
    const quantity = positiveInteger(member.publish_quantity ?? member.qty, "发布数量");
    const units = positiveInteger(member.units_per_sale ?? member.units ?? (!packagingId && !isBundle ? 1 : undefined), "每套件数");
    const base: Row = { price_clp: price, publish_quantity: quantity, units_per_sale: units };
    const sellerSku = text(member.seller_sku);
    if (sellerSku) base.seller_sku = sellerSku;
    if (member.packaging_kind === "fixed_bundle") {
      if (!packagingId || !Number.isInteger(packagingVersion) || packagingVersion! < 1) {
        throw new Error("固定组合缺少有效包装版本。");
      }
      const saleIdentity = text(member.sale_identity);
      const componentsRaw = Array.isArray(member.components) ? member.components : [];
      if (!saleIdentity || saleIdentity !== `${packagingId}-v${packagingVersion}` || !text(member.packaging_name) || componentsRaw.length === 0) {
        throw new Error("固定组合身份、名称或组成不完整，请刷新包装信息。 ");
      }
      const components = componentsRaw.map((item) => {
        const component = row(item);
        const internalSku = text(component.internal_sku);
        if (!isOpaqueToken(internalSku)) throw new Error("固定组合组成缺少有效实物 SKU。");
        return { internal_sku: internalSku, quantity: positiveInteger(component.quantity, "组合件数") };
      });
      if (units !== components.reduce((sum, item) => sum + item.quantity, 0)) throw new Error("固定组合每套件数与组成不一致。");
      return { ...base, internal_sku: null, variant_key: null, packaging_kind: "fixed_bundle",
        sale_identity: saleIdentity, components, packaging_name: text(member.packaging_name) };
    }
    const internalSku = text(member.internal_sku);
    const variantKey = text(member.variant_key);
    if (!isOpaqueToken(internalSku) || !isOpaqueToken(variantKey)) throw new Error("发布成员缺少明确的内部 SKU 或 variant_key。");
    return { ...base, internal_sku: internalSku, variant_key: variantKey };
  });
  return { members, isBundle };
}

/** Construct the exact strict API DTO from the persisted publish draft snapshot. */
export function buildPlanDraftBody(snapshot: PublishDraftSnapshot, context: PlanBuildContext = { channel: "" }): PlanDraftBody {
  const accountKey = text(snapshot.accountKey);
  const productKey = text(snapshot.productKey);
  const revisionId = text(snapshot.revisionId ?? snapshot.sourceRevisionId ?? snapshot.source_revision_id);
  const category = row(snapshot.category);
  const categoryId = text(snapshot.categoryId ?? snapshot.category_id ?? category.category_id);
  const packageBackedSnapshot = selectedWithPackaging(snapshot, context.packaging, context.packagingRevisionId);
  const rawListingMode = text(snapshot.modeValue ?? snapshot.listingMode ?? snapshot.listing_mode);
  if (rawListingMode && rawListingMode !== "one_listing_with_variations" && rawListingMode !== "one_listing_per_sku") {
    throw new Error("缺少有效的发布组合方式，请先选择发布模式。");
  }
  let listingMode: PlanDraftBody["listing_mode"] = rawListingMode === "one_listing_per_sku" ? rawListingMode : "one_listing_with_variations";
  if (![accountKey, productKey, revisionId, categoryId].every(isOpaqueToken)) throw new Error("缺少有效账号、商品、Revision 或已确认的渠道类目。");
  const packagingId = text(snapshot.packagingId ?? snapshot.packaging_id);
  const rawVersion = snapshot.packagingVersion ?? snapshot.packaging_version;
  const packagingVersion = Number.isInteger(rawVersion) ? Number(rawVersion) : null;
  const requestedPublishingModel = context.publishingModel ?? text(snapshot.publishingModel ?? snapshot.publishing_model);
  if (context.channel === "mercado_libre" && !requestedPublishingModel) throw new Error("Mercado Libre 账号发布模式未核对。");
  if (context.packaging?.kind === "fixed_bundle" || (context.channel === "mercado_libre" && requestedPublishingModel === "user_product")) {
    listingMode = "one_listing_per_sku";
  }
  const { members, isBundle } = membersOf(packageBackedSnapshot, listingMode, packagingId, packagingVersion);
  const memberKeys = members.map((member) => isBundle ? String((member as Row).sale_identity) : String((member as Row).internal_sku));
  const paris = row(snapshot.parisClassification ?? snapshot.paris_classification);
  const isParis = Boolean(Object.keys(paris).length);
  const parisFamilyId = text(paris.family_id ?? paris.familyId) || categoryId;
  if (isParis && (parisFamilyId !== categoryId || !isOpaqueToken(text(paris.category_id ?? paris.categoryId)))) {
    throw new Error("Paris 家族与具体类目不匹配。");
  }
  const pricing = row(snapshot.parisPricing ?? snapshot.paris_pricing);
  const publishingModel = context.publishingModel ?? text(snapshot.publishingModel ?? snapshot.publishing_model);
  const content: Row = {
    category_id: categoryId,
    title: text(snapshot.title),
    description: typeof snapshot.description === "string" ? snapshot.description.trim() : "",
    attributes: attributeMap(snapshot),
    variation_attributes: variationMap(packageBackedSnapshot, memberKeys, isBundle, listingMode, publishingModel, isParis),
  };
  if (!text(content.title) || String(content.title).length > 500 || hasControlCharacters(String(content.title))) {
    throw new Error("发布标题不能为空，且不能超过 500 个字符或包含控制字符。");
  }
  if (String(content.description).length > 20000 || hasControlCharacters(String(content.description), true)) {
    throw new Error("发布描述不能超过 20,000 个字符或包含控制字符。");
  }
  const catalogSnapshotHash = text(snapshot.catalogSnapshotHash ?? snapshot.catalog_snapshot_hash);
  if (catalogSnapshotHash) content.catalog_snapshot_hash = catalogSnapshotHash;
  if (isParis) content.paris_classification = { family_id: categoryId, category_id: text(paris.category_id ?? paris.categoryId) };
  if (Object.keys(pricing).length) {
    const storePriceId = text(pricing.store_price_id ?? pricing.storePriceId);
    const priceTypeId = text(pricing.price_type_id ?? pricing.priceTypeId);
    if (!isOpaqueToken(storePriceId) || !isOpaqueToken(priceTypeId)) throw new Error("Paris 店铺价目和价格类型需同时确认。");
    const selectedRaw = pricing.selectedStorePriceIds ?? pricing.selected_store_price_ids;
    const selectedIds = Array.isArray(selectedRaw) ? [...new Set(selectedRaw.filter((id): id is string => typeof id === "string" && Boolean(text(id))))]
      : [storePriceId];
    if (!selectedIds.every(isOpaqueToken) || !selectedIds.includes(storePriceId)) throw new Error("Paris 站点选择无效或主站点未包含在已选站点中。");
    const additionalStorePriceIds = selectedIds.filter((id) => id !== storePriceId);
    const pricingBody: Row = { store_price_id: storePriceId, price_type_id: priceTypeId, additional_store_price_ids: additionalStorePriceIds };
    if (pricing.samePrice === false) {
      const rawOverrides = row(pricing.priceOverrides ?? pricing.price_overrides);
      const memberSaleKeys = new Set(members.map((member) => text((member as Row).sale_identity) || text((member as Row).internal_sku)));
      const normalized: Record<string, Record<string, number>> = {};
      for (const [storeId, pricesRaw] of Object.entries(rawOverrides)) {
        if (!additionalStorePriceIds.includes(storeId)) throw new Error("Paris 站点售价必须对应已选附加站点。");
        const prices: Record<string, number> = {};
        for (const [saleKey, raw] of Object.entries(row(pricesRaw))) {
          if (!memberSaleKeys.has(saleKey)) throw new Error("Paris 站点售价引用未选销售成员。");
          prices[saleKey] = positiveInteger(raw, "Paris 附加站点售价");
        }
        if (Object.keys(prices).length) normalized[storeId] = prices;
      }
      if (Object.keys(normalized).length) pricingBody.price_overrides = normalized;
    }
    content.paris_pricing = pricingBody;
  }
  const descriptionAttributeId = text(snapshot.parisDescriptionAttributeId ?? snapshot.paris_description_attribute_id);
  if (isParis && typeof content.description === "string" && content.description.trim() && !descriptionAttributeId) {
    throw new Error("Paris 商品描述尚未映射到官方可写文本字段；请返回发布内容选择有效字段，或调整类目/描述后再保存计划。");
  }
  if (descriptionAttributeId) {
    if (!isOpaqueToken(descriptionAttributeId)) throw new Error("Paris 描述字段 ID 无效。");
    content.paris_description_attribute_id = descriptionAttributeId;
  }
  const refsValue = snapshot.heroVersionRefs ?? snapshot.hero_version_refs;
  const refs = Array.isArray(refsValue) ? refsValue.filter((value): value is string => typeof value === "string" && Boolean(text(value))).map(text)
    : [text(snapshot.heroVersionId ?? snapshot.hero_version_id ?? snapshot.heroRef)].filter(Boolean);
  const body: PlanDraftBody = {
    channel_account_key: accountKey,
    product_key: productKey,
    source_revision_id: revisionId,
    listing_mode: isBundle ? "one_listing_per_sku" : listingMode,
    members,
    content,
    hero_version_refs: [...new Set(refs)],
  };
  if (packagingId || isBundle) {
    if (!packagingId || packagingVersion === null || packagingVersion < 1) throw new Error("销售包装缺少有效版本。");
    body.packaging_id = packagingId;
    body.packaging_version = packagingVersion;
  }
  return body;
}

export function mediaReadiness(value: unknown): { ready: boolean; missing: number; pending: number; failed: number; unknown: number; total: number; retryableFailed: number; retryToken: string } | null {
  const media = row(value);
  if (typeof media.plan_id !== "string" || typeof media.overall_ready !== "boolean") return null;
  const count = (key: string) => Number.isInteger(media[key]) && Number(media[key]) >= 0 ? Number(media[key]) : 0;
  return { ready: media.overall_ready, total: count("total"), missing: count("missing"), pending: count("pending"), failed: count("failed"), unknown: count("unknown"),
    retryableFailed: count("retryable_failed"), retryToken: text(media.retry_token) };
}

export function roleCanEdit(role: string): boolean { return ["admin", "publisher", "editor"].includes(role.trim().toLowerCase()); }
export function roleCanPublish(role: string): boolean { return ["admin", "publisher"].includes(role.trim().toLowerCase()); }

export function newSubmitKey(action: string): string {
  const uuid = typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
    ? crypto.randomUUID().replaceAll("-", "") : `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`;
  return `publish_${action}_${uuid}`;
}

export type StoredIntent = { action: string; key: string; body: Record<string, unknown>; planId: string; status: "pending" | "unknown" };
export function intentStorageKey(actor: string, draftId: string, planId: string, action: string): string {
  return `commerce-ops:publish-submit:v1:${encodeURIComponent(actor)}:${encodeURIComponent(draftId)}:${encodeURIComponent(planId || "new")}:${encodeURIComponent(action)}`;
}

export function saveIntent(key: string, intent: StoredIntent): boolean {
  try { sessionStorage.setItem(key, JSON.stringify(intent)); return true; } catch { return false; }
}
export function loadIntent(key: string): StoredIntent | null {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return null;
    const value = JSON.parse(raw) as Partial<StoredIntent>;
    return typeof value.action === "string" && typeof value.key === "string" && value.body && typeof value.planId === "string"
      && (value.status === "pending" || value.status === "unknown") ? value as StoredIntent : null;
  } catch { return null; }
}
export function clearIntent(key: string): void { try { sessionStorage.removeItem(key); } catch { /* Keep read-only recovery available. */ } }
