import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import { publishDraftEnvelopeSchema, type PublishDraft } from "../publish-draft/draftSchema";
import { linkEnvelopeSchema, planEnvelopeSchema, recoveryPreviewEnvelopeSchema } from "./submitSchema";
import type { PackagingContract } from "./submitModel";

const draftsPath = "/api/v1/channel/plan-drafts";
const plansPath = "/api/v1/channel/plans";

const fixedBundleSchema = z.object({
  kind: z.literal("fixed_bundle"), packaging_id: z.string().min(1), product_key: z.string().min(1),
  version: z.number().int().positive(), name: z.string().min(1),
  components: z.array(z.object({ internal_sku: z.string().min(1), quantity: z.number().int().positive() }).passthrough()).min(1),
  units_per_sale: z.number().int().positive(), internal_skus: z.array(z.string().min(1)), active: z.boolean(),
}).passthrough();
const uniformPackagingSchema = z.object({
  kind: z.literal("uniform"), packaging_id: z.string().min(1), product_key: z.string().min(1),
  version: z.number().int().positive(), units_per_sale: z.number().int().positive(),
  internal_skus: z.array(z.string().min(1)), active: z.boolean(),
}).passthrough();
const packagingEnvelopeSchema = z.object({ data: z.object({
  product_key: z.string().optional(), current_product_revision_id: z.string().optional(), items: z.array(z.unknown()).default([]),
}).passthrough() }).passthrough();
const accountCheckSchema = z.object({ data: z.object({ account: z.object({
  channel_account_key: z.string().min(1), check: z.object({ ok: z.boolean(), publishing_model: z.enum(["legacy", "user_product"]).nullable() }).nullable(),
}).passthrough() }).passthrough() }).passthrough();

export async function loadSubmitPackaging(productKey: string, packagingId: string, version: number, signal?: AbortSignal): Promise<{ revisionId: string; item: PackagingContract }> {
  const response = await apiRequest(`/api/v1/products/${encodeURIComponent(productKey)}/sales-packagings`, { signal, schema: packagingEnvelopeSchema });
  const data = response.data;
  if (data.product_key && data.product_key !== productKey) throw new Error("包装读取返回了其他商品，已停止保存。");
  if (!data.current_product_revision_id) throw new Error("包装读取没有返回当前商品 Revision，已停止保存。");
  const matches = data.items.filter((item) => {
    const value = item && typeof item === "object" && !Array.isArray(item) ? item as Record<string, unknown> : {};
    return value.packaging_id === packagingId && value.version === version;
  });
  if (matches.length !== 1) throw new Error("已选包装版本不存在或身份重复；请重新读取包装。");
  const parsed = fixedBundleSchema.safeParse(matches[0]);
  const item = parsed.success ? parsed.data : uniformPackagingSchema.parse(matches[0]);
  if (!item.active || item.product_key !== productKey) throw new Error("已选包装未启用或不属于当前商品。");
  return { revisionId: data.current_product_revision_id, item };
}

export async function loadSubmitAccountModel(accountKey: string, signal?: AbortSignal): Promise<"legacy" | "user_product"> {
  const response = await apiRequest(`/api/v1/channel/accounts/${encodeURIComponent(accountKey)}/check`, { signal, schema: accountCheckSchema });
  if (response.data.account.channel_account_key !== accountKey || response.data.account.check?.ok !== true
      || !response.data.account.check.publishing_model) throw new Error("账号发布模式尚未确认，未保存发布计划。");
  return response.data.account.check.publishing_model;
}

export async function getSubmitDraft(draftId: string, signal?: AbortSignal): Promise<PublishDraft> {
  const result = await apiRequest(`${draftsPath}/${encodeURIComponent(draftId)}`, {
    signal, schema: publishDraftEnvelopeSchema,
  });
  return result.data.draft;
}

export async function getPlan(planId: string, signal?: AbortSignal) {
  const result = await apiRequest(`${plansPath}/${encodeURIComponent(planId)}`, { signal, schema: planEnvelopeSchema });
  return result.data;
}

export async function createPlan(body: Record<string, unknown>, idempotencyKey: string, signal?: AbortSignal) {
  const result = await apiRequest(plansPath, {
    method: "POST", body, signal, idempotencyKey, schema: planEnvelopeSchema,
  });
  return result.data;
}

export async function updatePlan(planId: string, body: Record<string, unknown>, idempotencyKey: string, signal?: AbortSignal) {
  const result = await apiRequest(`${plansPath}/${encodeURIComponent(planId)}`, {
    method: "PATCH", body, signal, idempotencyKey, schema: planEnvelopeSchema,
  });
  return result.data;
}

export async function linkDraft(input: {
  draftId: string; expectedVersion: number; planId: string; idempotencyKey: string; signal?: AbortSignal;
}) {
  const result = await apiRequest(`${draftsPath}/${encodeURIComponent(input.draftId)}/link`, {
    method: "POST", body: { expected_version: input.expectedVersion, plan_id: input.planId },
    signal: input.signal, idempotencyKey: input.idempotencyKey, schema: linkEnvelopeSchema,
  });
  return result.data.draft;
}

export async function preparePlanMedia(planId: string, idempotencyKey: string, signal?: AbortSignal) {
  const result = await apiRequest(`${plansPath}/${encodeURIComponent(planId)}/media/actions`, {
    method: "POST", body: { action: "prepare" }, signal, idempotencyKey,
    schema: z.object({ data: z.object({ media_preparation: z.record(z.string(), z.unknown()) }).passthrough() }).passthrough(),
  });
  return result.data.media_preparation;
}

export async function retryFailedPlanMedia(planId: string, expectedRetryToken: string, idempotencyKey: string, signal?: AbortSignal) {
  const result = await apiRequest(`${plansPath}/${encodeURIComponent(planId)}/media/actions`, {
    method: "POST", body: { action: "retry_failed", expected_retry_token: expectedRetryToken }, signal, idempotencyKey,
    schema: z.object({ data: z.object({ media_preparation: z.record(z.string(), z.unknown()) }).passthrough() }).passthrough(),
  });
  return result.data.media_preparation;
}

export async function confirmPlan(planId: string, body: Record<string, unknown>, idempotencyKey: string, signal?: AbortSignal) {
  const result = await apiRequest(`${plansPath}/${encodeURIComponent(planId)}/actions`, {
    method: "POST", body, signal, idempotencyKey, schema: planEnvelopeSchema,
  });
  return result.data;
}

export async function getRecoveryPreview(planId: string, signal?: AbortSignal) {
  const result = await apiRequest(`${plansPath}/${encodeURIComponent(planId)}/recovery-preview`, {
    signal, schema: recoveryPreviewEnvelopeSchema,
  });
  return result.data;
}
