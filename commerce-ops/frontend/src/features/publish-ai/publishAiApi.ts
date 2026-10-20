import { z } from "zod";
import { apiRequest } from "../../shared/api/client";

const record = z.record(z.string(), z.unknown());
const evidenceClaimSchema = z.object({
  evidence_id: z.string().min(1),
  attribute_id: z.string().min(1),
  value: z.string(),
  eligible_targets: z.array(z.object({
    attribute_id: z.string(),
    scope: z.enum(["product", "variant"]).or(z.string()),
    variant_key: z.string().optional(),
  }).passthrough()).optional(),
}).passthrough();

const evidenceSchema = z.object({
  data: z.object({
    source_revision_id: z.string(),
    mode: z.enum(["text", "vision", "bound_vision"]),
    evidence_preview_id: z.string().nullable().optional(),
    claims: z.array(evidenceClaimSchema).default([]),
    excluded_count: z.number().int().nonnegative().default(0),
    hero_version_id: z.string().nullable().optional(),
    image_count: z.number().int().nonnegative().optional(),
    visual_status: z.string().optional(),
    visual_reason: z.string().optional(),
  }).passthrough(),
}).passthrough();

const taskSchema = z.object({
  data: z.object({
    task_id: z.string().min(1),
    status: z.enum(["pending", "running", "succeeded", "failed", "interrupted"]),
    deadline_at: z.string().optional(),
    source_revision_id: z.string(),
    hero_version_id: z.string().nullable().optional(),
    result: record.optional(),
    error: z.object({ code: z.string().optional(), reason: z.string().optional() }).passthrough().optional(),
  }).passthrough(),
}).passthrough();

const categoryAttributesSchema = z.object({
  data: z.object({
    category_id: z.string().min(1),
    attributes: z.array(z.object({ attribute_id: z.string().min(1) }).passthrough()),
  }).passthrough(),
}).passthrough();
const parisVariantAttributesSchema = z.object({
  data: z.object({
    category_id: z.string().min(1),
    attributes: z.array(z.object({ attribute_id: z.string().min(1) }).passthrough()),
  }).passthrough(),
}).passthrough();

export type EvidenceClaim = z.infer<typeof evidenceClaimSchema>;
export type EvidencePreview = z.infer<typeof evidenceSchema>["data"];
export type AttributeResult = Record<string, unknown>;
export type OptionalAttributeTask = z.infer<typeof taskSchema>["data"];
export type CategoryAttribute = z.infer<typeof categoryAttributesSchema>["data"]["attributes"][number];
export type ParisVariantAttribute = z.infer<typeof parisVariantAttributesSchema>["data"]["attributes"][number];

export async function loadCategoryAttributes(input: {
  accountKey: string;
  categoryId: string;
  signal?: AbortSignal;
}): Promise<{ categoryId: string; attributes: CategoryAttribute[] }> {
  const response = await apiRequest(`/api/v1/channel/categories/${encodeURIComponent(input.categoryId)}/attributes?channel_account_key=${encodeURIComponent(input.accountKey)}`, {
    signal: input.signal,
    schema: categoryAttributesSchema,
  });
  return { categoryId: response.data.category_id, attributes: response.data.attributes };
}

export async function loadParisVariantAttributes(input: {
  accountKey: string;
  familyId: string;
  signal?: AbortSignal;
}): Promise<{ familyId: string; attributes: ParisVariantAttribute[] }> {
  const response = await apiRequest(`/api/v1/channel/paris/families/${encodeURIComponent(input.familyId)}/variant-attributes?channel_account_key=${encodeURIComponent(input.accountKey)}`, {
    signal: input.signal,
    schema: parisVariantAttributesSchema,
  });
  return { familyId: response.data.category_id, attributes: response.data.attributes };
}

export type AttributeTaskRequest = {
  channel_account_key: string;
  product_key: string;
  source_revision_id: string;
  category_id: string;
  paris_category_id?: string;
  hero_version_id: string | null;
  description: null;
  evidence_preview_id: string;
  approved_evidence_ids: string[];
  locked_attributes: string[];
  locked_variant_attributes: Record<string, string[]>;
};

export async function previewAttributeEvidence(input: {
  accountKey: string;
  productKey: string;
  revisionId: string;
  categoryId: string;
  heroVersionId?: string;
  signal?: AbortSignal;
}): Promise<EvidencePreview> {
  const response = await apiRequest("/api/v1/channel/ai/attribute-evidence-preview", {
    method: "POST",
    signal: input.signal,
    idempotencyKey: crypto.randomUUID(),
    body: {
      channel_account_key: input.accountKey,
      product_key: input.productKey,
      source_revision_id: input.revisionId,
      category_id: input.categoryId,
      hero_version_id: input.heroVersionId || null,
    },
    schema: evidenceSchema,
  });
  return response.data;
}

export async function startAttributeTask(input: {
  request: AttributeTaskRequest;
  requestKey: string;
  signal?: AbortSignal;
}): Promise<OptionalAttributeTask> {
  const response = await apiRequest("/api/v1/channel/ai/optional-attributes/tasks", {
    method: "POST",
    signal: input.signal,
    idempotencyKey: input.requestKey,
    body: { ...input.request, request_key: input.requestKey },
    schema: taskSchema,
  });
  return response.data;
}

export async function readAttributeTask(input: {
  taskId: string;
  accountKey: string;
  signal?: AbortSignal;
}): Promise<OptionalAttributeTask> {
  const response = await apiRequest(`/api/v1/channel/ai/optional-attributes/tasks/${encodeURIComponent(input.taskId)}?channel_account_key=${encodeURIComponent(input.accountKey)}`, {
    signal: input.signal,
    schema: taskSchema,
  });
  return response.data;
}

