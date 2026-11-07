import { z } from "zod";

const attemptSchema = z.object({
  sequence: z.number().int().nonnegative(),
  kind: z.string(),
  outcome: z.string(),
  started_at: z.string(),
  finished_at: z.string(),
  error_code: z.string().optional(),
  http_status: z.number().int().optional(),
  cause_codes: z.array(z.string()).optional(),
  validation_message: z.string().optional(),
  validation_fields: z.array(z.string()).optional(),
  validation_errors: z.array(z.object({
    type: z.string().optional(),
    message: z.string().optional(),
    sku_seller: z.string().optional(),
  }).passthrough()).optional(),
}).passthrough();

const jobSchema = z.object({
  job_id: z.string(),
  submission_id: z.string(),
  status: z.string(),
  created_at: z.string().optional(),
  updated_at: z.string().optional(),
  started_at: z.string().nullable().optional(),
  finished_at: z.string().nullable().optional(),
}).passthrough();

const submissionSchema = z.object({
  submission_id: z.string(),
  plan_id: z.string(),
  channel_account_key: z.string(),
  operation: z.string(),
  listing_key: z.string(),
  status: z.string(),
  sale_item: z.string().optional(),
  payload: z.object({ payload_schema_version: z.string() }).passthrough(),
  attempt_count: z.number().int().nonnegative(),
  latest_attempt: attemptSchema.nullable(),
  created_at: z.string().optional(),
  updated_at: z.string().optional(),
  scheduler_reason: z.string().optional(),
  recovery: z.object({ can_reconcile: z.boolean().optional() }).passthrough().optional(),
}).passthrough();

const groupSchema = z.object({
  submission: submissionSchema,
  jobs: z.array(jobSchema),
}).passthrough();

const memberSchema = z.object({
  internal_sku: z.string().nullable().optional(),
  seller_sku: z.string().optional(),
  sale_identity: z.string().optional(),
  variant_key: z.string().nullable().optional(),
  price_clp: z.number().int().positive().optional(),
  publish_quantity: z.number().int().positive().optional(),
  units_per_sale: z.number().int().positive().optional(),
  packaging_kind: z.string().optional(),
  packaging_name: z.string().nullable().optional(),
  components: z.array(z.unknown()).optional(),
}).passthrough();

const planSchema = z.object({
  plan_id: z.string(),
  channel: z.string(),
  channel_account_key: z.string(),
  product_key: z.string(),
  source_revision_id: z.string().optional(),
  listing_mode: z.string().optional(),
  status: z.string(),
  content: z.object({ title: z.string() }).passthrough(),
  members: z.array(memberSchema),
  hero_version_refs: z.array(z.string()).optional(),
  packaging_id: z.string().nullable().optional(),
  packaging_version: z.number().int().nullable().optional(),
  created_at: z.string(),
  updated_at: z.string(),
}).passthrough();

export const planResultSchema = z.object({
  data: z.object({
    plan: planSchema,
    media_preparation: z.unknown().nullable(),
    progress: z.object({ submissions: z.array(groupSchema) }).optional(),
  }).passthrough(),
}).passthrough().superRefine(({ data }, context) => {
  for (const [index, group] of (data.progress?.submissions ?? []).entries()) {
    const submission = group.submission;
    if (submission.plan_id !== data.plan.plan_id) {
      context.addIssue({ code: "custom", path: ["data", "progress", "submissions", index, "submission", "plan_id"], message: "plan mismatch" });
    }
    if (submission.channel_account_key !== data.plan.channel_account_key) {
      context.addIssue({ code: "custom", path: ["data", "progress", "submissions", index, "submission", "channel_account_key"], message: "account mismatch" });
    }
    for (const [jobIndex, job] of group.jobs.entries()) {
      if (job.submission_id !== submission.submission_id) {
        context.addIssue({ code: "custom", path: ["data", "progress", "submissions", index, "jobs", jobIndex, "submission_id"], message: "submission mismatch" });
      }
    }
  }
});

export type PlanResult = z.infer<typeof planResultSchema>["data"];
export type PlanSubmissionGroup = z.infer<typeof groupSchema>;
