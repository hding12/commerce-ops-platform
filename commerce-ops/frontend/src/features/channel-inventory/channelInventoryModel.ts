export type JsonRecord = Record<string, unknown>;
export type ChannelAccount = { channel_account_key: string; display_name: string; channel: string; status?: string };
export type CatalogRow = JsonRecord & { row_key: string; external_listing_id?: string | null; external_member_id?: string | number | null; channel_inventory?: JsonRecord };
export type Plan = JsonRecord & { plan_id: string; account_key?: string; status: string; version: number; rows?: JsonRecord[] };
export type SortKey = "sales" | "quantity" | "title";
export const LOW_STOCK_LIMIT = 5;
const valueText = (value: unknown) => String(value ?? "");
const token = (value: unknown) => valueText(value).trim();

export function quantityOf(row: CatalogRow | JsonRecord): number | null {
  const live = obj(row.channel_inventory);
  const raw = live && Object.hasOwn(live, "quantity") ? live.quantity : (row.current_quantity ?? row.remote_quantity);
  if (raw === null || raw === undefined || raw === "") return null;
  const number = Number(raw);
  return Number.isFinite(number) && number >= 0 ? number : null;
}
export function salesOf(row: CatalogRow | JsonRecord): number | null {
  if (row.sales_complete === false || row.sold_quantity_30d === null || row.sold_quantity_30d === undefined) return null;
  const number = Number(row.sold_quantity_30d);
  return Number.isFinite(number) && number >= 0 ? number : null;
}
export function rowIdentity(row: CatalogRow | JsonRecord) { return token(row.row_key); }
export function targetKey(itemId: unknown, variationId: unknown) { return `${token(itemId)}\u0000${token(variationId)}`; }
export function salesItemLabel(row: CatalogRow | JsonRecord) {
  const channel = obj(row.channel_inventory);
  const title = token(channel.title || row.title || row.internal_sku) || "销售项目";
  const label = token(channel.label || row.label);
  return label && label !== title ? `${title} · ${label}` : title;
}
export function isDeleted(row: CatalogRow | JsonRecord) {
  return row.deleted === true || [row.lifecycle_status, obj(row.channel_inventory).listing_status, row.listing_status]
    .some((value) => ["deleted", "external_deleted", "removed", "archived"].includes(token(value).toLowerCase()));
}
export function isPending(row: CatalogRow | JsonRecord) {
  const channel = obj(row.channel_inventory);
  return channel.pending === true || row.pending === true || channel.read_failed === true
    || ["pending", "preview", "running", "unknown", "sending", "read_failed"].includes(token(channel.listing_status || row.listing_status).toLowerCase());
}
export function canWriteRow(row: CatalogRow | JsonRecord) {
  const channel = obj(row.channel_inventory);
  return channel.can_write === true && channel.pending !== true
    && Number.isInteger(quantityOf(row)) && Boolean(token(row.external_listing_id)) && !isDeleted(row);
}
function obj(value: unknown): JsonRecord { return value && typeof value === "object" && !Array.isArray(value) ? value as JsonRecord : {}; }
export function supportsChannelInventory(channel: unknown) { return /mercado|meli/i.test(token(channel)) || ["ml", "paris", "cencosud"].includes(token(channel).toLowerCase()); }
export function safeImageUrl(value: unknown, origin = globalThis.location?.origin || "http://localhost") {
  if (typeof value !== "string") return "";
  try {
    const url = new URL(value, origin);
    if (url.username || url.password) return "";
    if (url.origin === origin && url.pathname.startsWith("/api/v1/products/")) return `${url.pathname}${url.search}`;
    if (url.protocol !== "https:" || url.port || !(url.hostname === "mlstatic.com" || url.hostname.endsWith(".mlstatic.com"))) return "";
    return url.href;
  } catch { return ""; }
}
export function filterRows(rows: CatalogRow[], filters: { query: string; low: boolean; soldout: boolean; pending: boolean; modified: Set<string> | null }) {
  const query = filters.query.trim().toLocaleLowerCase();
  return rows.filter((row) => {
    const searchable = [row.title, row.label, row.internal_sku, row.external_listing_id, row.external_member_id, row.listing_key, row.packaging_name].map(valueText).join(" ").toLocaleLowerCase();
    const quantity = quantityOf(row);
    return (!query || searchable.includes(query)) && (!filters.low || (quantity !== null && quantity <= LOW_STOCK_LIMIT))
      && (!filters.soldout || quantity === 0) && (!filters.pending || isPending(row))
      && (!filters.modified || filters.modified.has(rowIdentity(row)));
  });
}
export type TreeNode = { type: "family" | "listing"; key: string; title: string; rows: CatalogRow[]; children: CatalogRow[] | TreeNode[]; sales: number | null; simple?: boolean };
function identityOf(row: CatalogRow) { return token(row.external_listing_id) ? targetKey(row.external_listing_id, row.external_member_id) : rowIdentity(row); }
function aggregate(rows: CatalogRow[]) {
  const unique = new Map(rows.map((row) => [identityOf(row), row]));
  const values = [...unique.values()].map(salesOf);
  return values.length && values.every((value) => value !== null) ? values.reduce((sum, value) => sum + value!, 0) : null;
}
export function buildTree(rows: CatalogRow[], sort: "sales" | "quantity" | "title" = "sales"): TreeNode[] {
  const families = new Map<string, CatalogRow[]>(); const loose = new Map<string, CatalogRow[]>();
  for (const row of rows) {
    const family = token(row.family_id); const key = family || token(row.listing_key) || `listing:${rowIdentity(row)}`;
    const map = family ? families : loose;
    map.set(key, [...(map.get(key) || []), row]);
  }
  const listing = (key: string, values: CatalogRow[]): TreeNode => {
    const unique = [...new Map(values.map((row) => [rowIdentity(row), row])).values()].sort((a, b) => compareRows(a, b, sort));
    return { type: "listing", key, title: token(unique[0]?.title || unique[0]?.label || key), rows: unique, children: unique, simple: unique.length === 1, sales: aggregate(unique) };
  };
  const familyNodes = [...families.entries()].map(([key, values]) => {
    const listings = new Map<string, CatalogRow[]>();
    for (const row of values) { const listingKey = token(row.listing_key) || `listing:${rowIdentity(row)}`; listings.set(listingKey, [...(listings.get(listingKey) || []), row]); }
    const children = [...listings.entries()].map(([listingKey, members]) => listing(listingKey, members)).sort((a, b) => compare(a, b, sort));
    return { type: "family" as const, key, title: token(values[0]?.family_name || values[0]?.title || key), rows: values, children, sales: aggregate(values) };
  });
  const nodes = [...familyNodes, ...[...loose.entries()].map(([key, values]) => listing(key, values))];
  return nodes.sort((a, b) => compare(a, b, sort));
}
function compareRows(a: CatalogRow, b: CatalogRow, sort: SortKey) {
  if (sort === "title") return token(a.title).localeCompare(token(b.title), "zh");
  if (sort === "quantity") { const qa = quantityOf(a), qb = quantityOf(b); if (qa === null || qb === null) return qa === qb ? token(a.title).localeCompare(token(b.title), "zh") : qa === null ? 1 : -1; return qa - qb || token(a.title).localeCompare(token(b.title), "zh"); }
  const sa = salesOf(a), sb = salesOf(b); if (sa === null || sb === null) return sa === sb ? token(a.title).localeCompare(token(b.title), "zh") : sa === null ? 1 : -1; return sb - sa || token(a.title).localeCompare(token(b.title), "zh");
}
function compare(a: TreeNode, b: TreeNode, sort: SortKey) {
  if (sort === "title") return a.title.localeCompare(b.title, "zh");
  if (sort === "quantity") {
    const minimum = (node: TreeNode) => { const values = [...new Map(node.rows.map((row) => [identityOf(row), row])).values()].map(quantityOf).filter((value): value is number => value !== null); return values.length ? Math.min(...values) : null; };
    const qa = minimum(a), qb = minimum(b);
    if (qa === null || qb === null) return qa === qb ? a.title.localeCompare(b.title, "zh") : qa === null ? 1 : -1;
    return qa - qb || a.title.localeCompare(b.title, "zh");
  }
  if (a.sales === null || b.sales === null) return a.sales === b.sales ? a.title.localeCompare(b.title, "zh") : a.sales === null ? 1 : -1;
  return b.sales - a.sales || a.title.localeCompare(b.title, "zh");
}
export function dedupeSalesIdentities(rows: CatalogRow[]) {
  const seen = new Set<string>();
  return rows.filter((row) => { const id = token(row.external_listing_id); if (!id) return true; const key = targetKey(id, row.external_member_id); if (seen.has(key)) return false; seen.add(key); return true; });
}
export function makeReadTargets(rows: CatalogRow[]) {
  const unique = new Map<string, { item_id: string; variation_id: string | null }>();
  for (const row of rows) {
    const itemId = token(row.external_listing_id); if (!itemId) continue;
    const variationId = token(row.external_member_id) || null;
    unique.set(targetKey(itemId, variationId), { item_id: itemId, variation_id: variationId });
  }
  return [...unique.values()];
}
export function selectionStats(rows: CatalogRow[], selected: Set<string>, visible: string[]) {
  const index = new Map(rows.map((row) => [rowIdentity(row), row]));
  const active = [...selected].filter((key) => index.has(key));
  return { count: active.length, hidden: active.filter((key) => !visible.includes(key)).length,
    low: active.filter((key) => { const value = quantityOf(index.get(key)!); return value !== null && value <= LOW_STOCK_LIMIT; }).length };
}
export function reasonForReadError(reason: unknown) {
  if (typeof reason !== "string" || !reason.trim()) return "";
  const messages: Record<string, string> = {
    full_stock_read_only: "此销售项目使用全量库存模式，只读。", warehouse_stock_read_only: "此销售项目使用仓库库存模式，只读。",
    shared_user_product_read_only: "此商品由多个销售身份共享库存，只读。", distributed_stock_read_only: "此销售项目使用分布式库存模式，只读。",
    stock_model_unavailable: "无法确认该销售项目的库存模式，只读。", stock_check_failed: "库存能力校验失败，可重新读取。",
    http_error: "渠道库存校验失败，可重新读取。", listing_not_writable: "该 Listing 当前不可修改。", channel_read_failed: "渠道库存读取失败。",
    read_failed: "渠道库存读取失败。", unsupported_account: "该渠道暂未支持店铺库存修改。", account_disabled: "渠道账号当前不可用。",
    item_identity_mismatch: "渠道商品身份不匹配，当前只读。", stock_views_differ: "渠道库存视图不一致，当前只读。",
    variation_user_product_read_only: "此变体使用用户商品库存模式，只读。",
  };
  return messages[token(reason)] || "当前库存可见，但此项目不能修改。";
}
