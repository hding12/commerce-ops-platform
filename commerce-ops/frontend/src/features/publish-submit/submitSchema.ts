import { z } from "zod";

const record = z.record(z.string(), z.unknown());

export const planEnvelopeSchema = z.object({
  data: z.object({
    plan: z.object({
      plan_id: z.string().min(1),
      status: z.string().min(1),
      channel: z.string().min(1),
      channel_account_key: z.string().min(1),
      product_key: z.string().min(1),
      source_revision_id: z.string().min(1),
      listing_mode: z.string().min(1),
      members: z.array(record),
      content: record,
      hero_version_refs: z.array(z.string()).default([]),
      stale: z.boolean().optional(),
      validation: z.array(record).optional(),
    }).passthrough(),
    media_preparation: record.nullable().optional(),
    progress: record.optional(),
    submission: record.nullable().optional(),
    job: record.nullable().optional(),
    submissions: z.array(record).optional(),
    jobs: z.array(record).optional(),
  }).passthrough(),
}).passthrough();

export const linkEnvelopeSchema = z.object({
  data: z.object({
    draft: z.object({
      draft_id: z.string().min(1),
      status: z.string(),
      plan_id: z.string().nullable(),
      version: z.number().int().nonnegative(),
    }).passthrough(),
  }).passthrough(),
}).passthrough();

export const recoveryPreviewEnvelopeSchema = z.object({ data: record }).passthrough();

export type PublishPlan = z.infer<typeof planEnvelopeSchema>["data"]["plan"];
export type MediaPreparation = Record<string, unknown>;
export type RecoveryPreview = Record<string, unknown>;
