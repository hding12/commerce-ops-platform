import { apiRequest } from "../../shared/api/client";

export type RecordValue = Record<string, unknown>;
function record(value: unknown): RecordValue {
  return value && typeof value === "object" && !Array.isArray(value) ? value as RecordValue : {};
}
function rows(value: unknown): RecordValue[] {
  return Array.isArray(value) ? value.filter((item): item is RecordValue => !!item && typeof item === "object" && !Array.isArray(item)) : [];
}
function dataOf(value: unknown): RecordValue { return record(record(value).data); }
function token(value: string) { return encodeURIComponent(value); }
export function newChannelManagementKey() { return crypto.randomUUID(); }

export async function fetchChannelOverview(signal?: AbortSignal): Promise<RecordValue> {
  return dataOf(await apiRequest("/api/v1/channel/overview", { signal }));
}
export async function fetchChannelAccount(accountKey: string, signal?: AbortSignal): Promise<RecordValue> {
  return dataOf(await apiRequest(`/api/v1/channel/accounts/${token(accountKey)}`, { signal }));
}
export async function fetchChannelListing(accountKey: string, listingKey: string, signal?: AbortSignal): Promise<RecordValue> {
  return dataOf(await apiRequest(`/api/v1/channel/listings/${token(accountKey)}/${token(listingKey)}`, { signal }));
}
export async function previewListingDescriptionBackfill(submissionId: string, signal?: AbortSignal): Promise<RecordValue> {
  return dataOf(await apiRequest(`/api/v1/channel/submissions/${token(submissionId)}/description-preview`, { signal }));
}
export async function confirmListingDescriptionBackfill(submissionId: string, expectedDescriptionSha256: string, key: string): Promise<RecordValue> {
  return dataOf(await apiRequest(`/api/v1/channel/submissions/${token(submissionId)}/description-backfill`, {
    method: "POST", body: { expected_description_sha256: expectedDescriptionSha256 }, idempotencyKey: key,
  }));
}
export async function runSubmissionAction(submissionId: string, body: RecordValue, key: string) {
  return dataOf(await apiRequest(`/api/v1/channel/submissions/${token(submissionId)}/actions`, {
    method: "POST", body, idempotencyKey: key,
  }));
}
export async function cancelPlan(planId: string, reason: string, key: string) {
  return dataOf(await apiRequest(`/api/v1/channel/plans/${token(planId)}/actions`, {
    method: "POST", body: { action: "cancel", reason }, idempotencyKey: key,
  }));
}
export async function saveChannelPrice(body: RecordValue, key: string) {
  return dataOf(await apiRequest("/api/v1/channel/prices", { method: "POST", body, idempotencyKey: key }));
}
export { rows as apiRows };
