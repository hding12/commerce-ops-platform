import { z } from "zod";

/** Version 1 is a recovery snapshot; unknown keys are retained for forward compatibility. */
export const publishDraftSnapshotSchema = z.object({
  version: z.literal(1),
  accountKey: z.string().min(1),
  productKey: z.string().min(1),
}).passthrough();

const publishDraftSchema = z.object({
  draft_id: z.string().min(1),
  account_key: z.string().min(1),
  product_key: z.string().min(1),
  version: z.number().int().nonnegative(),
  status: z.string(),
  snapshot: publishDraftSnapshotSchema,
  plan_id: z.string().nullable(),
  created_at: z.string(),
  updated_at: z.string(),
  editable: z.boolean(),
}).passthrough();

export const publishDraftEnvelopeSchema = z.object({
  data: z.object({ draft: publishDraftSchema }).passthrough(),
}).passthrough();

export type PublishDraftSnapshot = z.infer<typeof publishDraftSnapshotSchema> & Record<string, unknown>;
export type PublishDraft = z.infer<typeof publishDraftSchema>;

export function cloneDraftSnapshot(snapshot: PublishDraftSnapshot): PublishDraftSnapshot {
  return structuredClone(snapshot);
}

export function sameDraftSnapshot(left: PublishDraftSnapshot, right: PublishDraftSnapshot): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}
