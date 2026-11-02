export type PackagingSku = { sku: string; style: string; color: string | null; size: string | null; thumbnailSha: string | null };
export type GalleryAsset = { sha256: string; basename: string };
export type HeroVersion = { id: string; name: string; status: string };
export type BundleComponent = { internal_sku: string; quantity: number };
export type PackagingItem = {
  packaging_id: string; kind: "uniform" | "fixed_bundle"; version: number; active: boolean;
  units_per_sale?: number; internal_skus?: string[]; hero_version_id?: string | null;
  name?: string; components?: BundleComponent[]; hero_sha256?: string | null; detail_sha256s?: string[];
  unit_basis_revision_id?: string | null; basis_evidence?: Record<string, unknown> | null;
  publish_readiness?: { ready?: boolean; issues?: Array<{ field?: string; reason?: string; message?: string }> };
};
export type PackagingList = {
  product_key: string; current_product_revision_id: string; items: PackagingItem[];
  unit_basis_blocked_reason: string | null; unit_basis_confirmation_required: boolean; can_write: boolean;
};
export type PendingPackagingWrite = { version: 1; productKey: string; actor: string; key: string; body: Record<string, unknown>; fingerprint: string };
export type ChannelStatus = { accounts: Array<{ key: string; name: string }>; byPackaging: Map<string, Map<string, Array<{ externalId: string; listingKey: string; version: number; status: string; stale: boolean }>>>; unattributed: Set<string>; unknown: boolean };

const object = (value: unknown): value is Record<string, unknown> => Boolean(value && typeof value === "object" && !Array.isArray(value));
const text = (value: unknown) => typeof value === "string" ? value.trim() : "";
export const dataOf = (value: unknown): unknown => object(value) && "data" in value ? value.data : value;
export const SHA256_RE = /^[a-f0-9]{64}$/;

export function normalizePackagingList(payload: unknown, productKey: string): PackagingList | null {
  const data = dataOf(payload);
  if (!object(data) || data.product_key !== productKey || !text(data.current_product_revision_id) || !Array.isArray(data.items)
    || typeof data.can_write !== "boolean" || typeof data.unit_basis_confirmation_required !== "boolean") return null;
  const items: PackagingItem[] = [];
  for (const raw of data.items) {
    if (!object(raw) || !text(raw.packaging_id) || !["uniform", "fixed_bundle"].includes(String(raw.kind ?? "uniform"))
      || !Number.isSafeInteger(raw.version) || typeof raw.active !== "boolean") return null;
    const kind = (raw.kind ?? "uniform") as PackagingItem["kind"];
    if (kind === "uniform") {
      if (!Number.isSafeInteger(raw.units_per_sale) || Number(raw.units_per_sale) < 2 || !Array.isArray(raw.internal_skus)
        || raw.internal_skus.some((sku) => !text(sku)) || !(raw.hero_version_id === null || typeof raw.hero_version_id === "string")) return null;
      items.push({ ...raw, kind, packaging_id: text(raw.packaging_id), version: Number(raw.version), active: raw.active,
        units_per_sale: Number(raw.units_per_sale), internal_skus: raw.internal_skus as string[], hero_version_id: raw.hero_version_id as string | null } as PackagingItem);
    } else {
      if (!text(raw.name) || !Array.isArray(raw.components) || raw.components.some((part) => !object(part) || !text(part.internal_sku)
        || !Number.isSafeInteger(part.quantity) || Number(part.quantity) < 1)
        || !(raw.hero_sha256 === null || typeof raw.hero_sha256 === "string") || !Array.isArray(raw.detail_sha256s)
        || raw.detail_sha256s.some((sha) => typeof sha !== "string" || !SHA256_RE.test(sha))) return null;
      items.push({ ...raw, kind, packaging_id: text(raw.packaging_id), version: Number(raw.version), active: raw.active,
        name: text(raw.name), components: raw.components as BundleComponent[], hero_sha256: raw.hero_sha256 as string | null,
        detail_sha256s: raw.detail_sha256s as string[] } as PackagingItem);
    }
  }
  return { product_key: productKey, current_product_revision_id: text(data.current_product_revision_id), items,
    unit_basis_blocked_reason: text(data.unit_basis_blocked_reason) || null,
    unit_basis_confirmation_required: data.unit_basis_confirmation_required, can_write: data.can_write };
}

export function normalizeSkuOptions(payload: unknown, productKey: string): { revisionId: string; skus: PackagingSku[] } | null {
  const data = dataOf(payload);
  if (!object(data) || data.product_key !== productKey || !text(data.revision_id) || !Array.isArray(data.styles)) return null;
  const skus: PackagingSku[] = [];
  for (const style of data.styles) {
    if (!object(style) || !["active", "archived"].includes(String(style.status)) || !Array.isArray(style.variants)) return null;
    if (style.status === "archived") continue;
    for (const variant of style.variants) {
      if (!object(variant) || !["active", "archived"].includes(String(variant.status))) return null;
      if (variant.status === "archived") continue;
      if (!(variant.internal_sku === null || typeof variant.internal_sku === "string") || !object(variant.dimensions)) return null;
      if (variant.status !== "active" || !text(variant.internal_sku)) continue;
      const color = variant.dimensions.color == null ? null : text(variant.dimensions.color);
      const size = variant.dimensions.size == null ? null : text(variant.dimensions.size);
      const media = Array.isArray(variant.detail_media) ? variant.detail_media : [];
      const image = media.find((candidate) => object(candidate) && typeof candidate.sha256 === "string" && SHA256_RE.test(candidate.sha256));
      skus.push({ sku: text(variant.internal_sku), style: text(style.name) || text(style.style_key), color, size,
        thumbnailSha: object(image) ? text(image.sha256) : null });
    }
  }
  return { revisionId: text(data.revision_id), skus };
}

export function normalizeHeroes(payload: unknown, productKey: string): HeroVersion[] | null {
  const data = dataOf(payload);
  if (!Array.isArray(data)) return null;
  const result: HeroVersion[] = [];
  for (const item of data) {
    if (!object(item) || item.product_key !== productKey || !text(item.hero_version_id) || typeof item.version_name !== "string"
      || !["draft", "ready", "archived"].includes(String(item.status))) return null;
    result.push({ id: text(item.hero_version_id), name: text(item.version_name) || text(item.hero_version_id), status: String(item.status) });
  }
  return result;
}

export function normalizeGallery(payload: unknown): GalleryAsset[] | null {
  const data = dataOf(payload);
  const assets = Array.isArray(data) ? data : object(data) && Array.isArray(data.items) ? data.items : null;
  if (!assets) return null;
  const out: GalleryAsset[] = [];
  for (const item of assets) {
    if (!object(item) || !text(item.sha256) || !SHA256_RE.test(text(item.sha256))) return null;
    out.push({ sha256: text(item.sha256), basename: text(item.basename) });
  }
  return out;
}

export function normalizeFixedComponents(selected: BundleComponent[], skus: PackagingSku[]) {
  const active = new Set(skus.map((item) => item.sku));
  const seen = new Set<string>(); let total = 0;
  for (const row of selected) {
    if (!text(row.internal_sku) || !active.has(row.internal_sku)) return { ok: false, reason: "sku_unavailable", components: [], total };
    if (seen.has(row.internal_sku)) return { ok: false, reason: "duplicate_sku", components: [], total };
    if (!Number.isSafeInteger(row.quantity) || row.quantity < 1 || row.quantity > 2147483647) return { ok: false, reason: "invalid_quantity", components: [], total };
    seen.add(row.internal_sku); total += row.quantity;
    if (total > 2147483647) return { ok: false, reason: "quantity_overflow", components: [], total };
  }
  const components = [...selected].sort((a, b) => a.internal_sku.localeCompare(b.internal_sku));
  if (!components.length || total < 2) return { ok: false, reason: "bundle_too_small", components, total };
  return { ok: true, reason: "", components, total };
}

export function fixedBundleMedia(heroSha: string | null, detailShas: string[]) {
  const hero = heroSha && SHA256_RE.test(heroSha) ? heroSha : null;
  const details = [...new Set(detailShas.filter((sha) => SHA256_RE.test(sha) && sha !== hero))];
  return { ready: Boolean(hero && details.length), hero_sha256: hero, detail_sha256s: details,
    issues: [...(!hero ? ["missing_hero"] : []), ...(!details.length ? ["missing_detail"] : [])] };
}

export function normalizeChannelListings(payload: unknown, items: PackagingItem[]): ChannelStatus {
  const data = dataOf(payload);
  if (!object(data) || !Array.isArray(data.visible_accounts) || !Array.isArray(data.listings)) {
    return { accounts: [], byPackaging: new Map(), unattributed: new Set(), unknown: true };
  }
  const accounts = data.visible_accounts.flatMap((row) => object(row) && text(row.channel_account_key)
    ? [{ key: text(row.channel_account_key), name: text(row.display_name) || text(row.channel_account_key) }] : []);
  const allowedAccounts = new Set(accounts.map((account) => account.key));
  const byId = new Map(items.map((item) => [item.packaging_id, item]));
  const byPackaging = new Map<string, Map<string, Array<{ externalId: string; listingKey: string; version: number; status: string; stale: boolean }>>>();
  const unattributed = new Set<string>();
  for (const listing of data.listings) {
    if (!object(listing) || !allowedAccounts.has(String(listing.channel_account_key)) || !text(listing.listing_key) || !text(listing.external_listing_id)) continue;
    let evidence = listing.frozen_packaging;
    const effective = listing.effective_members;
    if (!evidence && Array.isArray(listing.frozen_plan_members) && listing.frozen_plan_members.length
      && Array.isArray(listing.members) && listing.frozen_plan_members.length === listing.members.length
      && listing.frozen_plan_members.every((member) => object(member) && member.packaging_kind === "single" && member.units_per_sale === 1)) continue;
    if (Array.isArray(effective) && effective.length && Array.isArray(listing.members) && effective.length === listing.members.length
      && effective.every((row) => object(row) && (row.target_kind || "uniform") === "single" && row.units_per_sale === 1 && row.packaging_id == null)) continue;
    if (Array.isArray(effective) && effective.length) {
      const first = effective[0];
      const complete = Array.isArray(listing.members) && effective.length === listing.members.length
        && listing.members.every((member) => object(member) && effective.some((row) => object(row) && row.member_key === member.member_key));
      if (complete && object(first) && ["uniform", "fixed_bundle"].includes(String(first.target_kind || "uniform"))
        && effective.every((row) => object(row) && row.target_kind === (first.target_kind || "uniform")
          && row.packaging_id === first.packaging_id && row.packaging_version === first.packaging_version)) {
        evidence = { packaging_id: first.packaging_id, packaging_version: first.packaging_version };
      } else evidence = null;
    }
    if (!object(evidence) || !text(evidence.packaging_id) || !Number.isSafeInteger(evidence.packaging_version)) {
      unattributed.add(String(listing.channel_account_key)); continue;
    }
    const packaging = byId.get(String(evidence.packaging_id));
    const effectiveKind = Array.isArray(effective) && object(effective[0]) ? effective[0].target_kind : undefined;
    const frozenKind = object(listing.frozen_packaging) ? listing.frozen_packaging.kind : undefined;
    const expectsBundle = frozenKind === "fixed_bundle" || effectiveKind === "fixed_bundle";
    if (!packaging || (packaging.kind === "fixed_bundle") !== expectsBundle) continue;
    if (listing.lifecycle_status === "external_deleted") continue;
    const accountsForPackaging = byPackaging.get(packaging.packaging_id) ?? new Map();
    const rows = accountsForPackaging.get(String(listing.channel_account_key)) ?? [];
    rows.push({ externalId: text(listing.external_listing_id) || text(listing.listing_key), listingKey: text(listing.listing_key),
      version: Number(evidence.packaging_version), status: "正在查询", stale: true });
    accountsForPackaging.set(String(listing.channel_account_key), rows); byPackaging.set(packaging.packaging_id, accountsForPackaging);
  }
  return { accounts, byPackaging, unattributed, unknown: false };
}

export function parsePendingWrite(raw: string | null, productKey: string, actor: string): PendingPackagingWrite | null {
  if (!raw || !actor) return null;
  try {
    const row: unknown = JSON.parse(raw);
    if (!object(row) || Object.keys(row).sort().join(",") !== "actor,body,fingerprint,key,productKey,version"
      || row.version !== 1 || row.productKey !== productKey || row.actor !== actor || !text(row.key) || !object(row.body)
      || row.fingerprint !== JSON.stringify(row.body)) return null;
    return row as PendingPackagingWrite;
  } catch { return null; }
}

export function exactJsonFingerprint(body: Record<string, unknown>) { return JSON.stringify(body); }
