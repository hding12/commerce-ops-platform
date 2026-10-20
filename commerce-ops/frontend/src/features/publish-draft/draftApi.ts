import { apiRequest } from "../../shared/api/client";
import {
  publishDraftEnvelopeSchema,
  type PublishDraft,
  type PublishDraftSnapshot,
} from "./draftSchema";

const DRAFTS_PATH = "/api/v1/channel/plan-drafts";

export async function getPublishDraft(draftId: string, signal?: AbortSignal): Promise<PublishDraft> {
  const result = await apiRequest(`${DRAFTS_PATH}/${encodeURIComponent(draftId)}`, {
    signal,
    schema: publishDraftEnvelopeSchema,
  });
  return result.data.draft;
}

export async function createPublishDraft(input: {
  accountKey: string;
  productKey: string;
  snapshot: PublishDraftSnapshot;
  idempotencyKey: string;
}): Promise<PublishDraft> {
  const result = await apiRequest(DRAFTS_PATH, {
    method: "POST",
    body: {
      account_key: input.accountKey,
      product_key: input.productKey,
      snapshot: input.snapshot,
    },
    idempotencyKey: input.idempotencyKey,
    schema: publishDraftEnvelopeSchema,
  });
  return result.data.draft;
}

export async function savePublishDraft(input: {
  draftId: string;
  expectedVersion: number;
  snapshot: PublishDraftSnapshot;
  idempotencyKey: string;
}): Promise<PublishDraft> {
  const result = await apiRequest(`${DRAFTS_PATH}/${encodeURIComponent(input.draftId)}`, {
    method: "PATCH",
    body: {
      expected_version: input.expectedVersion,
      snapshot: input.snapshot,
    },
    idempotencyKey: input.idempotencyKey,
    schema: publishDraftEnvelopeSchema,
  });
  return result.data.draft;
}
