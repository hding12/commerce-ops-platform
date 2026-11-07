export type JsonRecord = Record<string, unknown>;
export type Account = { account_key: string; label: string };
export type CostRule = { kind: "percent" | "fixed_clp"; value: string; label: string };
export type CostSubject = { kind: "listing"; item_id: string; variation_id?: string };
export type EstimateIntent = { version: 1; actor: string; accountKey: string; action: "estimate"; key: string; body: JsonRecord; rowKey: string };
export type RulesIntent = { version: 1; actor: string; accountKey: string; action: "rules"; key: string; body: JsonRecord };
export type CostIntent = EstimateIntent | RulesIntent;

export function record(value: unknown): JsonRecord { return value && typeof value === "object" && !Array.isArray(value) ? value as JsonRecord : {}; }
export function list(value: unknown): JsonRecord[] { return Array.isArray(value) ? value.filter((row): row is JsonRecord => !!row && typeof row === "object" && !Array.isArray(row)) : []; }
export function clp(value: unknown): string { return Number.isInteger(value) && Number(value) >= 0 ? `CLP ${new Intl.NumberFormat("es-CL").format(Number(value))}` : "未知"; }
export function signedClp(value: unknown): string { return Number.isInteger(value) ? `CLP ${new Intl.NumberFormat("es-CL").format(Number(value))}` : "未知"; }
export function amountClp(value: unknown): string {
  const parsed = typeof value === "string" && /^-?\d+(?:\.\d+)?$/.test(value) ? Number(value) : value;
  return typeof parsed === "number" && Number.isFinite(parsed) ? `CLP ${new Intl.NumberFormat("es-CL", { maximumFractionDigits: 2 }).format(parsed)}` : "未知";
}
export function positiveClp(value: unknown): number | null {
  const parsed = typeof value === "string" && /^\d+$/.test(value) ? Number(value) : value;
  return Number.isSafeInteger(parsed) && Number(parsed) > 0 ? Number(parsed) : null;
}
export function rowKey(row: JsonRecord): string { return `${String(row.external_listing_id || "")}::${row.external_member_id == null ? "" : String(row.external_member_id)}`; }
export function subjectFor(row: JsonRecord): CostSubject | null {
  if (typeof row.external_listing_id !== "string" || !row.external_listing_id) return null;
  return { kind: "listing", item_id: row.external_listing_id, ...(typeof row.external_member_id === "string" && row.external_member_id ? { variation_id: row.external_member_id } : {}) };
}
export function safeCostImage(value: unknown, origin: string): string {
  if (typeof value !== "string" || !value) return "";
  try {
    const image = new URL(value, origin);
    const mlStatic = image.protocol === "https:" && (image.hostname === "mlstatic.com" || image.hostname.endsWith(".mlstatic.com")) && !image.username && !image.password;
    const sameOrigin = image.origin === origin && image.pathname.startsWith("/static/") && !image.username && !image.password;
    return mlStatic || sameOrigin ? image.href : "";
  } catch { return ""; }
}
export function estimateSummary(snapshot: JsonRecord): string {
  const totals = record(snapshot.totals); const cost = record(snapshot.cost);
  const known = Number.isInteger(totals.known_subtotal_clp) ? totals.known_subtotal_clp : cost.known_subtotal_clp;
  if (Number.isInteger(totals.total_clp)) return `完整成本 ${clp(totals.total_clp)} · 毛利 ${signedClp(totals.gross_profit_clp)}`;
  return Number.isInteger(known) ? `已知成本 ${clp(known)} · 总成本未完整` : "成本未知，缺少必要来源";
}
export function staleReasons(snapshot: JsonRecord): string[] {
  const staleness = record(snapshot.staleness); const reasons = Array.isArray(staleness.reasons) ? staleness.reasons : [];
  const labels: Record<string, string> = { rules_changed: "店铺规则已变化", source_changed: "商品或采购成本已变化", quote_expired: "官方报价超过 24 小时", quote_time_unknown: "报价时间未知" };
  return reasons.map((reason) => labels[String(reason)] || "来源需要重新核对");
}
export function costLines(snapshot: JsonRecord): string[] {
  const lines: string[] = [];
  for (const component of list(record(snapshot.cost).components)) {
    const purchase = component.purchase_cost;
    const amount = purchase && typeof purchase === "object" ? record(purchase).amount : purchase;
    const units = component.units;
    lines.push(`${String(component.internal_sku || "成本项")}：${units === undefined ? "" : `${String(units)} × `}${amount === null || amount === undefined ? "成本未知" : amountClp(amount)}`);
  }
  for (const key of ["listing", "shipping"]) {
    const fee = record(record(snapshot.fees)[key]); if (!Object.keys(fee).length) continue;
    const reason = String(record(fee.evidence).reason || "");
    const reasonText = reason === "quote_unavailable" ? "暂缺官方报价" : ["missing_dimensions", "missing_weight", "shipping_context_missing", "shipping_context_invalid"].includes(reason) ? "缺少包装尺寸或物流配置" : reason === "shipping_not_seller_paid" ? "当前报价未确认卖家承担" : "官方费用未返回";
    lines.push(`${key === "listing" ? "销售佣金（含固定费）" : "运费"}：${Number.isInteger(fee.amount) ? clp(fee.amount) : `未知（${reasonText}）`}`);
  }
  for (const fee of list(snapshot.custom_fees)) lines.push(`${String(fee.label || "自定义费")}：${clp(fee.amount_clp)}`);
  return lines;
}
