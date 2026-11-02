import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiRequest } from "../../shared/api/client";
import { loadParisVariantAttributes, previewAttributeEvidence, startAttributeTask } from "./publishAiApi";

vi.mock("../../shared/api/client", () => ({ apiRequest: vi.fn() }));

const mockedApiRequest = vi.mocked(apiRequest);

describe("publish AI API contracts", () => {
  beforeEach(() => mockedApiRequest.mockReset());

  it("attaches an independent idempotency key to each evidence preview POST", async () => {
    mockedApiRequest.mockResolvedValue({ data: {
      source_revision_id: "revision-a", mode: "text", evidence_preview_id: "preview-a", claims: [], excluded_count: 0,
    } } as never);
    const input = { accountKey: "account-a", productKey: "product-a", revisionId: "revision-a", categoryId: "category-a" };
    await previewAttributeEvidence(input);
    await previewAttributeEvidence(input);
    const first = mockedApiRequest.mock.calls[0]?.[1];
    const second = mockedApiRequest.mock.calls[1]?.[1];
    expect(first).toMatchObject({ method: "POST" });
    expect(first?.idempotencyKey).toMatch(/^[0-9a-f-]{36}$/i);
    expect(second?.idempotencyKey).toMatch(/^[0-9a-f-]{36}$/i);
    expect(second?.idempotencyKey).not.toBe(first?.idempotencyKey);
  });

  it("reads Paris variant schema using family and account identity", async () => {
    mockedApiRequest.mockResolvedValue({ data: { category_id: "family-a", attributes: [{ attribute_id: "TALLA", allow_variations: true }] } } as never);
    await expect(loadParisVariantAttributes({ accountKey: "account-a", familyId: "family-a" })).resolves.toEqual({
      familyId: "family-a", attributes: [{ attribute_id: "TALLA", allow_variations: true }],
    });
    expect(mockedApiRequest).toHaveBeenCalledWith(
      "/api/v1/channel/paris/families/family-a/variant-attributes?channel_account_key=account-a",
      expect.objectContaining({ schema: expect.anything() }),
    );
  });

  it("keeps the task request key in the write header and payload", async () => {
    mockedApiRequest.mockResolvedValue({ data: {
      task_id: "task-a", status: "pending", source_revision_id: "revision-a", hero_version_id: "hero-a",
    } } as never);
    const request = {
      channel_account_key: "account-a", product_key: "product-a", source_revision_id: "revision-a",
      category_id: "category-a", hero_version_id: "hero-a", description: null, evidence_preview_id: "preview-a",
      approved_evidence_ids: [], locked_attributes: [], locked_variant_attributes: {},
    };
    await startAttributeTask({ request, requestKey: "task-request-key" });
    expect(mockedApiRequest).toHaveBeenCalledWith("/api/v1/channel/ai/optional-attributes/tasks", expect.objectContaining({
      method: "POST", idempotencyKey: "task-request-key", body: { ...request, request_key: "task-request-key" },
    }));
  });
});
