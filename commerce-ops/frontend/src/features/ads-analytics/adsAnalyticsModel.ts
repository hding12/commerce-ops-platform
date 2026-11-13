export const metricOrder = [
  "spend", "revenue", "roas", "units", "ctr", "cvr", "impressions", "clicks", "share", "topShare", "cpc",
] as const;

export type MetricKey = typeof metricOrder[number];
export type MetricMap = Partial<Record<MetricKey, number | string | null>> & Record<string, unknown>;
export type DailyPoint = { date: string; metrics: MetricMap | null };
export type AnalyticsEntity = {
  key: string;
  level: string;
  id?: string | null;
  parent_key?: string | null;
  name?: string | null;
  status?: string | null;
  thumbnail?: string | null;
  metrics?: MetricMap;
  [key: string]: unknown;
};
export type ChangeRecord = {
  date: string;
  entity_key: string;
  metric: string;
  before?: unknown;
  after?: unknown;
};
export type SyncInfo = {
  run_id?: string | null;
  status?: string | null;
  error?: string | null;
  [key: string]: unknown;
};
export type AnalyticsReport = {
  account_key: string;
  version: number | null;
  latest_version: number | null;
  observed_at?: string | null;
  version_published_at?: string | null;
  time_zone?: string | null;
  currency_id?: string | null;
  status?: string | null;
  scope?: AnalyticsEntity | null;
  breadcrumbs?: AnalyticsEntity[];
  daily?: DailyPoint[];
  rows?: AnalyticsEntity[];
  coverage?: { expected_days?: number; available_days?: number; [key: string]: unknown } | null;
  sync?: SyncInfo | null;
  changes?: ChangeRecord[];
  [key: string]: unknown;
};
export type AdsAccount = { channel_account_key: string; display_name: string };

export const adsStatusText = (status: string | null | undefined) => ({ active: "投放中", enabled: "投放中", paused: "已暂停", inactive: "未启用", archived: "已归档", deleted: "已删除" } as Record<string, string>)[(status || "").toLowerCase()] || status || "未提供";

export const metricDefinitions: Record<MetricKey, { label: string; unit: string; color: string; description: string }> = {
  spend: { label: "花费", unit: "CLP", color: "#0f766e", description: "区间广告花费合计。" },
  revenue: { label: "广告销售额", unit: "CLP", color: "#a66b35", description: "广告归因销售额合计。" },
  roas: { label: "ROAS", unit: "倍", color: "#5666a8", description: "区间广告销售额 ÷ 区间花费。" },
  units: { label: "广告销量", unit: "件", color: "#3d8e68", description: "只使用接口明确提供的广告销量。" },
  ctr: { label: "点击率", unit: "%", color: "#2576a1", description: "点击合计 ÷ 曝光合计。" },
  cvr: { label: "销售转化率", unit: "%", color: "#9b5c8b", description: "只使用接口提供的可核实转化口径；不以销量替代。" },
  impressions: { label: "曝光", unit: "次", color: "#657177", description: "广告曝光合计。" },
  clicks: { label: "点击", unit: "次", color: "#bf7d38", description: "广告点击合计。" },
  cpc: { label: "每次点击花费", unit: "币种/点击", color: "#7a638c", description: "CPC由本系统用同范围花费合计 ÷ 点击合计计算，不是每日CPC的简单平均。点击为零或任一事实缺失时不计算。" },
  share: { label: "曝光份额", unit: "%", color: "#547f5e", description: "仅显示接口在当前对象层级明确提供的值。" },
  topShare: { label: "顶部曝光份额", unit: "%", color: "#bd6b4e", description: "仅显示接口在当前对象层级明确提供的值。" },
};

export const metricPresets = {
  efficiency: ["spend", "revenue", "roas"],
  traffic: ["impressions", "clicks", "units", "ctr", "cvr"],
  competition: ["impressions", "share", "topShare"],
} satisfies Record<string, MetricKey[]>;

export const columnPresets = {
  core: ["spend", "revenue", "roas", "units", "ctr", "cvr"],
  traffic: ["impressions", "clicks", "units", "ctr", "cvr", "cpc"],
  competition: ["impressions", "share", "topShare"],
} satisfies Record<string, MetricKey[]>;

export const numberValue = (value: unknown): number | null => {
  if (value === null || value === undefined || typeof value === "boolean" || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
};

export function metricValue(metrics: MetricMap | null | undefined, key: MetricKey): number | null {
  if (key !== "cpc") return numberValue(metrics?.[key]);
  const spend = numberValue(metrics?.spend);
  const clicks = numberValue(metrics?.clicks);
  if (spend === null || clicks === null || spend < 0 || clicks <= 0) return null;
  const cpc = spend / clicks;
  return Number.isFinite(cpc) ? cpc : null;
}

export function addDays(isoDate: string, delta: number): string {
  const [year, month, day] = isoDate.split("-").map(Number);
  if (!year || !month || !day) return isoDate;
  const date = new Date(Date.UTC(year, month - 1, day + delta));
  return `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, "0")}-${String(date.getUTCDate()).padStart(2, "0")}`;
}

export function validDate(value: string): boolean {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0, 10) === value;
}

export function datesBetween(from: string, to: string): string[] {
  if (!validDate(from) || !validDate(to) || from > to) return [];
  const dates: string[] = [];
  for (let date = from; date <= to; date = addDays(date, 1)) dates.push(date);
  return dates;
}

export function periodDays(daily: DailyPoint[], from: string, to: string): DailyPoint[] {
  const byDate = new Map(daily.map((point) => [point.date, point.metrics]));
  return datesBetween(from, to).map((date) => ({ date, metrics: byDate.get(date) ?? null }));
}

export function aggregateDaily(days: DailyPoint[]): Record<MetricKey, number | null> | null {
  const available = days.filter((day) => day.metrics !== null);
  if (available.length === 0) return null;
  const sum = (key: MetricKey): number | null => {
    const values = available.map((day) => numberValue(day.metrics?.[key]));
    return values.every((value) => value !== null) ? values.reduce<number>((total, value) => total + (value ?? 0), 0) : null;
  };
  const spend = sum("spend");
  const revenue = sum("revenue");
  const impressions = sum("impressions");
  const clicks = sum("clicks");
  const conversions = sum("conversions" as MetricKey);
  const units = sum("units");
  const ratio = (numerator: number | null, denominator: number | null, percent = false) =>
    numerator === null || denominator === null || denominator === 0 ? null : numerator / denominator * (percent ? 100 : 1);
  const cvr = available.length === 1
    ? numberValue(available[0]?.metrics?.cvr) ?? ratio(conversions, clicks, true)
    : ratio(conversions, clicks, true);
  return {
    spend, revenue, units, impressions, clicks,
    roas: ratio(revenue, spend), ctr: ratio(clicks, impressions, true), cvr, cpc: metricValue({ spend, clicks }, "cpc"),
    share: null, topShare: null,
  };
}

function metricAt(point: DailyPoint | undefined, key: MetricKey): number | null {
  return metricValue(point?.metrics, key);
}

export function smoothAt(days: DailyPoint[], index: number, key: MetricKey, size: number): number | null {
  if (![1, 3, 7].includes(size) || index < 0 || index >= days.length) return null;
  const segment = days.slice(index - size + 1, index + 1);
  if (segment.length !== size || segment.some((point) => point.metrics === null)) return null;
  if (key === "ctr" || key === "cvr" || key === "roas" || key === "cpc") {
    if (key === "cvr" && size === 1) return metricAt(segment[0], key) ?? aggregateDaily(segment)?.cvr ?? null;
    const total = aggregateDaily(segment);
    return total?.[key] ?? null;
  }
  const values = segment.map((point) => metricAt(point, key));
  if (values.some((value) => value === null)) return null;
  if (key === "share" || key === "topShare") return values.reduce<number>((sum, value) => sum + (value ?? 0), 0) / values.length;
  return values.reduce<number>((sum, value) => sum + (value ?? 0), 0) / values.length;
}

export function maxCompleteRun(days: DailyPoint[]): number {
  let longest = 0;
  let current = 0;
  let previous = "";
  // A represented day is usable only if it has at least one observed numeric fact.
  // Zero is a real observation; empty objects and all-null records are missing history.
  const hasObservedMetric = (metrics: DailyPoint["metrics"]): boolean =>
    metrics != null && Object.values(metrics).some((value) => numberValue(value) !== null);
  for (const day of [...days].filter((value) => hasObservedMetric(value.metrics)).sort((a, b) => a.date.localeCompare(b.date))) {
    current = previous && addDays(previous, 1) === day.date ? current + 1 : 1;
    longest = Math.max(longest, current);
    previous = day.date;
  }
  return longest;
}

export function rowMetric(row: AnalyticsEntity, key: MetricKey): number | null {
  return metricValue(row.metrics, key);
}

export function compareRows(a: AnalyticsEntity, b: AnalyticsEntity, key: MetricKey, ascending: boolean): number {
  const left = rowMetric(a, key);
  const right = rowMetric(b, key);
  if ((left === null) !== (right === null)) return left === null ? 1 : -1;
  if (left !== null && right !== null && left !== right) return (left - right) * (ascending ? 1 : -1);
  return String(a.name ?? a.id ?? "").localeCompare(String(b.name ?? b.id ?? ""), "zh-CN");
}

export type ObjectFilters = {
  statusFilter: "all" | "active" | "paused";
  performanceFilter: "all" | "spend_no_revenue" | "roas_below";
  roasBelow: number;
};
export const defaultObjectFilters: ObjectFilters = { statusFilter: "all", performanceFilter: "all", roasBelow: 1 };
export function normalizeObjectFilters(value: Partial<ObjectFilters>): ObjectFilters {
  return {
    statusFilter: value.statusFilter === "active" || value.statusFilter === "paused" ? value.statusFilter : "all",
    performanceFilter: value.performanceFilter === "spend_no_revenue" || value.performanceFilter === "roas_below" ? value.performanceFilter : "all",
    roasBelow: typeof value.roasBelow === "number" && Number.isFinite(value.roasBelow) && value.roasBelow > 0 && value.roasBelow <= 1_000_000 ? value.roasBelow : 1,
  };
}
export function filteredSortedRows(rows: AnalyticsEntity[], search: string, key: MetricKey, ascending: boolean, filters: ObjectFilters = defaultObjectFilters): AnalyticsEntity[] {
  const query = search.trim().toLocaleLowerCase();
  return rows.filter((row) => {
    if (query && !`${row.name ?? ""} ${row.id ?? ""}`.toLocaleLowerCase().includes(query)) return false;
    const status = String(row.status || "").toLowerCase();
    if (filters.statusFilter === "active" && !["active", "enabled"].includes(status)) return false;
    if (filters.statusFilter === "paused" && status !== "paused") return false;
    if (filters.performanceFilter === "all") return true;
    const spend = numberValue(row.metrics?.spend);
    if (spend === null || spend <= 0) return false;
    if (filters.performanceFilter === "spend_no_revenue") return numberValue(row.metrics?.revenue) === 0;
    const roas = numberValue(row.metrics?.roas);
    return roas !== null && roas >= 0 && roas < filters.roasBelow;
  })
    .sort((a, b) => compareRows(a, b, key, ascending));
}

export function supportedMetric(key: MetricKey, level: string | undefined): boolean {
  return !["share", "topShare"].includes(key) || level === "campaign";
}

export function formatMetric(value: unknown, key: MetricKey, currency = "CLP"): string {
  const number = numberValue(value);
  if (number === null) return "—";
  const percentage = ["ctr", "cvr", "share", "topShare"].includes(key);
  const magnitude = Math.abs(number);
  if (percentage && magnitude > 0 && magnitude < 0.000001) return number > 0 ? "<0,000001%" : ">-0,000001%";
  const percentageDigits = magnitude > 0 && magnitude < 0.1 ? Math.min(6, 1 - Math.floor(Math.log10(magnitude))) : 1;
  if (key === "cpc") {
    const unit = `${currency}/点击`;
    if (magnitude > 0 && magnitude < 0.000001) return `<0,000001 ${unit}`;
    return `${number.toLocaleString("es-CL", { maximumFractionDigits: Math.max(2, percentageDigits) })} ${unit}`;
  }
  const digits = key === "roas" ? 2 : percentage ? percentageDigits : 0;
  const formatted = new Intl.NumberFormat("es-CL", { maximumFractionDigits: digits, minimumFractionDigits: key === "roas" ? 2 : 0 }).format(number);
  if (key === "spend" || key === "revenue") return `${formatted} ${currency || "CLP"}`;
  if (percentage) return `${formatted}%`;
  if (key === "roas") return `${formatted}×`;
  return formatted;
}
