import { z } from "zod";
import { apiRequest } from "../../shared/api/client";

const record = z.record(z.string(), z.unknown());
const resultSchema = z.object({ data: z.object({
  plan: record,
  media_preparation: z.unknown().nullable().optional(),
  progress: z.object({ submissions: z.array(z.object({
    submission: record, jobs: z.array(record).default([]),
  }).passthrough()).default([]) }).optional(),
}).passthrough() }).passthrough();
const recoverySchema = z.object({ data: z.object({
  source_plan_id: z.string(),
  units: z.array(z.object({
    source_submission_id: z.string(), listing_key: z.string(), internal_skus: z.array(z.string()).default([]),
    status: z.string(), eligible: z.boolean(), reason: z.string().nullable().optional(), unknown: z.boolean().optional(),
    associated_recovery_plan_id: z.string().nullable().optional(),
  }).passthrough()), active_recovery_plan_id: z.string().nullable().optional(),
}).passthrough() }).passthrough();
const createdSchema = z.object({ data: z.object({
  plan: record, recovery: record, replayed: z.boolean(),
}).passthrough() }).passthrough();

export type RecoveryPlanData = z.infer<typeof resultSchema>["data"];
export type RecoveryUnitsData = z.infer<typeof recoverySchema>["data"];

export async function getRecoveryPlan(planId: string, signal?: AbortSignal): Promise<RecoveryPlanData> {
  const response = await apiRequest(`/api/v1/channel/plans/${encodeURIComponent(planId)}`, { signal, schema: resultSchema });
  if (response.data.plan.plan_id !== planId) throw new Error("服务端返回了其他计划，已停止恢复操作。");
  return response.data;
}

export async function getRecoveryUnits(planId: string, signal?: AbortSignal): Promise<RecoveryUnitsData> {
  const response = await apiRequest(`/api/v1/channel/plans/${encodeURIComponent(planId)}/recovery`, { signal, schema: recoverySchema });
  if (response.data.source_plan_id !== planId) throw new Error("恢复资格返回了其他来源计划，已停止处理。");
  return response.data;
}

export async function postRecoveryDraft(planId: string, submissionIds: string[], key: string, signal?: AbortSignal) {
  const response = await apiRequest(`/api/v1/channel/plans/${encodeURIComponent(planId)}/recovery`, {
    method: "POST", body: { submission_ids: submissionIds }, idempotencyKey: key, signal, schema: createdSchema,
  });
  return response.data;
}

export async function postSubmissionAction(submissionId: string, action: "reconcile" | "resubmit" | "requeue", key: string, signal?: AbortSignal) {
  const response = await apiRequest(`/api/v1/channel/submissions/${encodeURIComponent(submissionId)}/actions`, {
    method: "POST", body: { action }, idempotencyKey: key, signal,
    schema: z.object({ data: z.object({ submission: record, jobs: z.array(record) }).passthrough() }).passthrough(),
  });
  if (response.data.submission.submission_id !== submissionId) throw new Error("操作结果身份不匹配，已停止处理。");
  return response.data;
}

const recommendationSchema = z.object({ data: z.object({
  candidates: z.array(z.object({ family_id: z.string(), family_name: z.string().optional(), category_id: z.string(), category_name: z.string().optional(), official_path: z.string() }).passthrough()).default([]),
  recommendation: z.object({ recommended_family_id: z.string().nullable().optional(), recommended_category_id: z.string().nullable().optional(), reason: z.string().optional() }).passthrough().optional(),
}).passthrough() }).passthrough();
const familyCategoriesSchema = z.object({ data: z.object({ family_id: z.string(), categories: z.array(z.object({ category_id: z.string(), name: z.string().optional(), path: z.string().optional(), is_selectable: z.boolean() }).passthrough()) }).passthrough() }).passthrough();
const categoryAttributesSchema = z.object({ data: z.object({ category_id: z.string(), attributes: z.array(record).default([]) }).passthrough() }).passthrough();
const parisPricingOptionsSchema = z.object({ data: z.object({
  category_id: z.string(), stores: z.array(record), price_types: z.array(record), eligible_channel_ids: z.array(z.string()),
  eligibility_source: z.string().optional(), retrieved_at: z.string().optional(),
}).passthrough() }).passthrough();

export type ParisRecoveryCandidate = z.infer<typeof recommendationSchema>["data"]["candidates"][number];

export async function searchParisRecoveryCandidates(input: {
  accountKey: string; productKey: string; revisionId: string; searchTerm: string; key: string; signal?: AbortSignal;
}): Promise<{ candidates: ParisRecoveryCandidate[]; recommendation: Record<string, unknown> }> {
  const response = await apiRequest("/api/v1/channel/ai/category-recommendation", {
    method: "POST", idempotencyKey: input.key, signal: input.signal,
    body: { channel_account_key: input.accountKey, product_key: input.productKey, source_revision_id: input.revisionId, search_term: input.searchTerm },
    schema: recommendationSchema,
  });
  return { candidates: response.data.candidates, recommendation: response.data.recommendation || {} };
}

export async function loadParisRecoveryFamily(accountKey: string, familyId: string, signal?: AbortSignal) {
  const response = await apiRequest(`/api/v1/channel/paris/families/${encodeURIComponent(familyId)}/categories?channel_account_key=${encodeURIComponent(accountKey)}`, { signal, schema: familyCategoriesSchema });
  if (response.data.family_id !== familyId) throw new Error("官方类目树与所选商品家族不匹配。");
  return response.data.categories;
}

export async function loadParisRecoveryVariantSchema(accountKey: string, familyId: string, signal?: AbortSignal): Promise<Record<string, unknown>[]> {
  const response = await apiRequest(`/api/v1/channel/paris/families/${encodeURIComponent(familyId)}/variant-attributes?channel_account_key=${encodeURIComponent(accountKey)}`, {
    signal, schema: z.object({ data: z.object({ category_id: z.string(), attributes: z.array(record).default([]) }).passthrough() }).passthrough(),
  });
  if (response.data.category_id !== familyId) throw new Error("变体属性架构与所选商品家族不匹配。");
  return response.data.attributes;
}

export async function loadParisRecoveryProductSchema(accountKey: string, categoryId: string, signal?: AbortSignal): Promise<Record<string, unknown>[]> {
  const response = await apiRequest(`/api/v1/channel/categories/${encodeURIComponent(categoryId)}/attributes?channel_account_key=${encodeURIComponent(accountKey)}`, { signal, schema: categoryAttributesSchema });
  if (response.data.category_id !== categoryId) throw new Error("商品属性架构与所选具体类目不匹配。");
  return response.data.attributes;
}

export type ParisPricingOptions = {
  category_id: string;
  stores: Record<string, unknown>[];
  price_types: Record<string, unknown>[];
  eligible_channel_ids: string[];
  eligibility_source?: string;
  retrieved_at?: string;
};

export async function loadParisRecoveryPricingOptions(accountKey: string, categoryId: string, signal?: AbortSignal): Promise<ParisPricingOptions> {
  const response = await apiRequest(`/api/v1/channel/paris/pricing-options?channel_account_key=${encodeURIComponent(accountKey)}&category_id=${encodeURIComponent(categoryId)}`, {
    signal, schema: parisPricingOptionsSchema,
  });
  if (response.data.category_id !== categoryId) throw new Error("Paris 站点资格与所选具体类目不匹配。");
  return response.data;
}
