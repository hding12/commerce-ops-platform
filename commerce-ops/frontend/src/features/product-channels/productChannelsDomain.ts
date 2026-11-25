import type { HeroUpdateRecord } from "../product-media/heroShopUpdates";
export type UnknownRecord = Record<string, unknown>;
export type ListingMember = UnknownRecord & {
  member_key: string;
  internal_sku: string | null;
  variant_key: string | null;
  external_variant_id: string | null;
  sale_identity?: string | null;
  packaging_kind?: string;
  packaging_name?: string | null;
  components?: Array<{ internal_sku: string; quantity: number }>;
};
export type ChannelListing = UnknownRecord & {
  listing_key: string;
  product_key: string;
  channel: string;
  channel_account_key: string;
  external_listing_id: string | null;
  lifecycle_status: string;
  members: ListingMember[];
  frozen_plan_members?: UnknownRecord[];
  frozen_hero_version_refs?: string[];
  media_replacements?: Array<{ hero_version_id: string; submission_id: string; status: string }>;
  effective_members?: UnknownRecord[];
};
export type ChannelAccount = UnknownRecord & { channel_account_key: string; channel: string; display_name: string; status: string };
export type ProductChannelIndex = { hero_updates?: HeroUpdateRecord[]; product_key: string; listings: ChannelListing[]; accounts: ChannelAccount[]; visible_accounts: ChannelAccount[] };
export type ListingDetail = { listing: ChannelListing; query: UnknownRecord | null; plan: UnknownRecord | null; submissions: unknown };

const record = (value: unknown): value is UnknownRecord => Boolean(value && typeof value === "object" && !Array.isArray(value));
const nonEmpty = (value: unknown): value is string => typeof value === "string" && value.length > 0;
const nullableString = (value: unknown) => value === null || typeof value === "string";

function parseAccount(value: unknown): ChannelAccount | null {
  if (!record(value) || !nonEmpty(value.channel_account_key) || !["mercado_libre", "paris"].includes(String(value.channel))
    || !nonEmpty(value.display_name) || !nonEmpty(value.status)) return null;
  return value as ChannelAccount;
}
function parseMember(value: unknown): ListingMember | null {
  if (!record(value) || !nonEmpty(value.member_key) || !nullableString(value.internal_sku)
    || !nullableString(value.variant_key) || !nullableString(value.external_variant_id)) return null;
  if (value.packaging_kind !== undefined && !nonEmpty(value.packaging_kind)) return null;
  if (value.packaging_kind === "fixed_bundle") {
    if (!nonEmpty(value.sale_identity) || !nonEmpty(value.packaging_name) || !Array.isArray(value.components)
      || !value.components.every((item) => record(item) && nonEmpty(item.internal_sku) && Number.isSafeInteger(item.quantity) && Number(item.quantity) > 0)) return null;
    if (value.internal_sku !== null || value.variant_key !== null) return null;
  }
  return value as ListingMember;
}

function parseListing(value: unknown): ChannelListing | null {
  if (!record(value) || !nonEmpty(value.listing_key) || !nonEmpty(value.product_key)
    || !["mercado_libre", "paris"].includes(String(value.channel)) || !nonEmpty(value.channel_account_key)
    || !nullableString(value.external_listing_id) || !nonEmpty(value.lifecycle_status) || !Array.isArray(value.members)) return null;
  const members = value.members.map(parseMember);
  if (members.some((item) => item === null)) return null;
  if (value.frozen_hero_version_refs !== undefined && (!Array.isArray(value.frozen_hero_version_refs) || !value.frozen_hero_version_refs.every(nonEmpty))) return null;
  if (value.media_replacements !== undefined && (!Array.isArray(value.media_replacements) || !value.media_replacements.every(row => record(row) && nonEmpty(row.hero_version_id) && nonEmpty(row.submission_id) && ["queued", "sending", "succeeded", "unknown", "failed", "reconciling", "needs_review", "canceled"].includes(String(row.status))))) return null;
  if (value.frozen_plan_members !== undefined && (!Array.isArray(value.frozen_plan_members) || !value.frozen_plan_members.every(record))) return null;
  if (value.effective_members !== undefined && (!Array.isArray(value.effective_members) || !value.effective_members.every(record))) return null;
  return { ...value, members: members as ListingMember[] } as ChannelListing;
}

export function parseProductChannelIndex(payload: unknown, productKey: string): ProductChannelIndex | null {
  if (!record(payload) || !record(payload.data)) return null;
  const data = payload.data;
  if (data.product_key !== productKey || !Array.isArray(data.listings) || !Array.isArray(data.accounts) || !Array.isArray(data.visible_accounts)) return null;
  const listings = data.listings.map(parseListing);
  const accounts = data.accounts.map(parseAccount);
  const visibleAccounts = data.visible_accounts.map(parseAccount);
  if (listings.some((row) => !row) || accounts.some((row) => !row) || visibleAccounts.some((row) => !row)) return null;
  const accountKeys = new Set((accounts as ChannelAccount[]).map((row) => row.channel_account_key));
  if ((listings as ChannelListing[]).some((row) => row.product_key !== productKey || !accountKeys.has(row.channel_account_key))) return null;
  return { product_key: productKey, listings: listings as ChannelListing[], accounts: accounts as ChannelAccount[], visible_accounts: visibleAccounts as ChannelAccount[] };
}

export function parseListingDetail(payload: unknown, expected: ChannelListing): ListingDetail | null {
  if (!record(payload) || !record(payload.data)) return null;
  const data = payload.data;
  let listing = parseListing(data.listing);
  if (!listing && expected.origin === "external_association" && record(data.listing)) {
    const candidate = data.listing;
    if (candidate.listing_key === expected.listing_key && candidate.product_key === expected.product_key
      && candidate.channel === expected.channel && candidate.channel_account_key === expected.channel_account_key
      && candidate.external_listing_id === expected.external_listing_id && candidate.lifecycle_status === expected.lifecycle_status) listing = expected;
  }
  if (!listing || listing.listing_key !== expected.listing_key || listing.product_key !== expected.product_key
    || listing.channel !== expected.channel || listing.channel_account_key !== expected.channel_account_key
    || listing.external_listing_id !== expected.external_listing_id || (data.query !== null && !record(data.query))) return null;
  if (record(data.query) && data.query.query_status === "succeeded" && data.query.snapshot === null) return null;
  return { listing, query: record(data.query) ? data.query : null, plan: record(data.plan) ? data.plan : null, submissions: data.submissions ?? [] };
}

export function snapshotValues(query: UnknownRecord | null | undefined): UnknownRecord {
  const snapshot = query?.snapshot;
  return record(snapshot) && record(snapshot.values) ? snapshot.values : {};
}

export function isCurrentSnapshot(listing: ChannelListing, detail: ListingDetail | null | undefined, error = false): boolean {
  return Boolean(listing.external_listing_id && !error && detail?.query?.query_status === "succeeded"
    && record(detail.query.snapshot) && detail.query.snapshot_is_stale !== true && detail.query.snapshot_is_stale !== 1);
}

export function remoteStatus(values: UnknownRecord): unknown {
  return values.status ?? values.channel_status ?? values.item_status ?? null;
}

export function safeChannelUrl(raw: unknown, channel: string): string | null {
  if (typeof raw !== "string") return null;
  try {
    const url = new URL(raw);
    const hosts = channel === "paris" ? ["paris.cl"] : ["mercadolibre.cl", "mercadolibre.com"];
    return ["https:", "http:"].includes(url.protocol) && !url.username && !url.password
      && hosts.some((host) => url.hostname === host || url.hostname.endsWith(`.${host}`)) ? url.href : null;
  } catch { return null; }
}

export function safePictureUrl(raw: unknown, channel: string): string | null {
  if (typeof raw !== "string") return null;
  try {
    const url = new URL(raw);
    const validHost = channel === "paris" ? url.hostname === "cl-cenco-pim-static.ecomm.cencosud.com"
      : url.hostname === "mlstatic.com" || url.hostname.endsWith(".mlstatic.com");
    return url.protocol === "https:" && !url.username && !url.password && !url.port && validHost ? url.href : null;
  } catch { return null; }
}

export function packagingSummary(listing: ChannelListing): string {
  const effective = Array.isArray(listing.effective_members) ? listing.effective_members : [];
  if (effective.length && effective.length === listing.members.length) {
    const units = effective.map((row) => row.units_per_sale);
    if (Number.isSafeInteger(units[0]) && Number(units[0]) > 1 && units.every((value) => value === units[0])) return `同款多件装 · 每套 ${units[0]} 件`;
  }
  const fixed = [...listing.members, ...(listing.frozen_plan_members ?? [])].find((member) => member.packaging_kind === "fixed_bundle");
  if (fixed) {
    const parts = Array.isArray(fixed.components) ? fixed.components : [];
    const units = parts.reduce((total, row) => total + (Number.isSafeInteger(row.quantity) && Number(row.quantity) > 0 ? Number(row.quantity) : 0), 0);
    return `固定组合 · 每套 ${units || "未知"} 件 · ${typeof fixed.packaging_name === "string" ? fixed.packaging_name : "组合身份待核对"}`;
  }
  const knownMember = (listing.frozen_plan_members ?? []).find((member) => Number.isSafeInteger(member.units_per_sale))
    ?? (listing.members.length === 1 && Number.isSafeInteger(listing.members[0]?.units_per_sale) ? listing.members[0] : null);
  if (!knownMember) return "销售方式待核对";
  const units = Number(knownMember.units_per_sale);
  return units > 1 ? `同款多件装 · 每套 ${units} 件` : "单件销售";
}

export function displayStatus(value: unknown, historical = false): string {
  if (typeof value !== "string" || !value) return `${historical ? "历史" : "渠道"}状态未知`;
  const labels: Record<string, string> = { active: "在线", paused: "暂停", closed: "已关闭", under_review: "审核中", inactive: "未激活", not_yet_active: "尚未激活", stopped: "已停止", deleted: "已删除", pending: "待审核／处理中", approved: "审核通过", rejected: "审核未通过", enabled: "已启用", disabled: "未启用", locked: "已锁定", suspended: "已暂停" };
  return `${historical ? "历史" : ""}${labels[value] ?? "未知"}（${value}）`;
}
