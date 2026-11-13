import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import type { AdsAccount, AnalyticsReport, ObjectFilters } from "./adsAnalyticsModel";

const accountSchema = z.object({ channel_account_key: z.string(), display_name: z.string() }).passthrough();
const accountsEnvelope = z.object({ data: z.array(accountSchema) }).passthrough();
const metricMapSchema = z.record(z.string(), z.unknown());
const entitySchema = z.object({
  key: z.string(), level: z.string(), id: z.string().nullable().optional(), parent_key: z.string().nullable().optional(),
  name: z.string().nullable().optional(), status: z.string().nullable().optional(), thumbnail: z.string().nullable().optional(),
  metrics: metricMapSchema.optional(),
}).passthrough();
const dailySchema = z.object({ date: z.string(), metrics: metricMapSchema.nullable() }).passthrough();
const changeSchema = z.object({ date: z.string(), entity_key: z.string(), metric: z.string() }).passthrough();
const analyticsSchema = z.object({
  account_key: z.string(), version: z.number().nullable(), latest_version: z.number().nullable(),
  observed_at: z.string().nullable().optional(), version_published_at: z.string().nullable().optional(),
  time_zone: z.string().nullable().optional(), currency_id: z.string().nullable().optional(), status: z.string().optional(),
  scope: entitySchema.nullable().optional(), breadcrumbs: z.array(entitySchema).optional(), daily: z.array(dailySchema).optional(),
  rows: z.array(entitySchema).optional(), coverage: z.object({ expected_days: z.number().optional(), available_days: z.number().optional() }).passthrough().nullable().optional(),
  sync: z.object({ run_id: z.string().nullable().optional(), status: z.string().nullable().optional(), error: z.string().nullable().optional() }).passthrough().nullable().optional(),
  changes: z.array(changeSchema).optional(),
}).passthrough();
const analyticsEnvelope = z.object({ data: analyticsSchema }).passthrough();
const refreshSchema = z.object({ data: z.object({ run_id: z.string().optional(), status: z.string().optional() }).passthrough() }).passthrough();

export type AnalyticsQuery = {
  accountKey: string;
  dateFrom: string;
  dateTo: string;
  scopeKey: string;
  view: "groups" | "items";
  version: number | null;
};

function queryString(params: Record<string, string | number | undefined>): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value !== undefined && value !== "") query.set(key, String(value));
  return query.toString();
}

export async function fetchAdsAccounts(signal?: AbortSignal): Promise<AdsAccount[]> {
  const response = await apiRequest<z.infer<typeof accountsEnvelope>>("/api/ads/accounts", { schema: accountsEnvelope, signal });
  return response.data;
}

export async function fetchAnalytics(query: AnalyticsQuery, signal?: AbortSignal): Promise<AnalyticsReport> {
  const search = queryString({
    account_key: query.accountKey, date_from: query.dateFrom, date_to: query.dateTo,
    scope_key: query.scopeKey, view: query.view, version: query.version ?? undefined,
  });
  const response = await apiRequest<z.infer<typeof analyticsEnvelope>>(`/api/ads/analytics?${search}`, { schema: analyticsEnvelope, signal });
  return response.data as AnalyticsReport;
}

export async function enqueueAnalyticsRefresh(input: Pick<AnalyticsQuery, "accountKey" | "dateFrom" | "dateTo">, idempotencyKey: string): Promise<{ run_id?: string; status?: string }> {
  const response = await apiRequest<z.infer<typeof refreshSchema>>("/api/ads/analytics/refresh", {
    method: "POST", body: { account_key: input.accountKey, date_from: input.dateFrom, date_to: input.dateTo }, idempotencyKey, schema: refreshSchema,
  });
  return response.data;
}

export type AnalyticsExport = Pick<AnalyticsQuery, "accountKey" | "dateFrom" | "dateTo" | "scopeKey" | "view" | "version"> & Partial<ObjectFilters> & {
  kind: "table" | "daily";
  format: "csv" | "json";
  search?: string;
  sort?: string;
  ascending?: boolean;
  entityKeys?: string[];
};

async function downloadResponse(path: string, filename: string, accept: string): Promise<void> {
  const response = await fetch(path, { headers: { Accept: accept }, credentials: "same-origin", redirect: "error" });
  if (!response.ok) {
    let message = "导出未完成，请核对筛选和账号权限后重试。";
    try {
      const body: unknown = await response.json();
      if (body && typeof body === "object" && "error" in body) {
        const error = (body as { error?: { message?: unknown } }).error;
        if (typeof error?.message === "string") message = error.message;
      }
    } catch { /* Keep the stable fallback message. */ }
    throw new Error(message);
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function exportAnalytics(input: AnalyticsExport): Promise<void> {
  const search = queryString({
    account_key: input.accountKey, date_from: input.dateFrom, date_to: input.dateTo, scope_key: input.scopeKey,
    view: input.view, version: input.version ?? undefined, kind: input.kind, format: input.format,
    search: input.search, sort: input.sort, ascending: input.ascending === undefined ? undefined : String(input.ascending),
    status_filter: input.statusFilter, performance_filter: input.performanceFilter, roas_below: input.roasBelow,
  });
  const query = new URLSearchParams(search);
  input.entityKeys?.forEach((key) => query.append("entity_key", key));
  return downloadResponse(`/api/ads/analytics/export?${query}`, `ads-${input.entityKeys?.length ? "comparison" : input.kind}-${input.dateFrom}-${input.dateTo}-v${input.version}.${input.format}`, input.format === "csv" ? "text/csv" : "application/json");
}

export function exportLegacyCsv(input: {
  accountKey: string; dateFrom: string; dateTo: string; campaignId?: string; kind: "campaigns" | "groups" | "items" | "daily";
}): Promise<void> {
  const search = queryString({ account_key: input.accountKey, date_from: input.dateFrom, date_to: input.dateTo, campaign_id: input.campaignId, kind: input.kind });
  return downloadResponse(`/api/ads/export?${search}`, `ads-${input.kind}.csv`, "text/csv");
}

export type SnapshotEvent = { type: "progress"; requests?: number; message?: string } |
  { type: "complete"; snapshot: unknown } | { type: "error"; message?: string };

export async function streamLegacySnapshot(
  input: { accountKey: string; dateFrom: string; dateTo: string },
  onEvent: (event: SnapshotEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  const search = queryString({ account_key: input.accountKey, date_from: input.dateFrom, date_to: input.dateTo });
  const response = await fetch(`/api/ads/export-snapshot?${search}`, {
    headers: { Accept: "application/x-ndjson" }, credentials: "same-origin", redirect: "error", signal,
  });
  if (!response.ok || !response.body) throw new Error("完整广告 JSON 导出暂时无法开始。");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let completed = false;
  const receive = (line: string) => {
    if (!line.trim()) return;
    const event = JSON.parse(line) as SnapshotEvent;
    onEvent(event);
    if (event.type === "complete") completed = true;
    if (event.type === "error") throw new Error(event.message || "完整广告 JSON 导出失败。");
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (signal.aborted) throw new DOMException("Aborted", "AbortError");
      buffer += decoder.decode(value ?? new Uint8Array(), { stream: !done });
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      lines.forEach(receive);
      if (done) break;
    }
    if (buffer.trim()) receive(buffer);
  } finally {
    reader.releaseLock();
  }
  if (!completed) throw new Error("完整广告 JSON 导出未完整结束。");
}

export function downloadSnapshot(snapshot: unknown, dateFrom: string, dateTo: string): void {
  const blob = new Blob([JSON.stringify(snapshot, null, 2)], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `ads-snapshot-${dateFrom}-${dateTo}.json`;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
