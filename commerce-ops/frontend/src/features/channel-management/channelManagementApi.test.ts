import { afterEach, describe, expect, it, vi } from "vitest";
import { confirmListingDescriptionBackfill, previewListingDescriptionBackfill } from "./channelManagementApi";

describe("legacy listing description recovery API contract", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("uses the successful-submission GET preview and hash-only idempotent backfill POST", async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal("fetch", vi.fn(async (url: URL, init?: RequestInit) => {
      requests.push({ url: String(url), init });
      return new Response(JSON.stringify({ data: { plain_text: "Descripción aprobada", description_sha256: "a".repeat(64) } }), { status: 200 });
    }));
    await previewListingDescriptionBackfill("publish/1");
    await confirmListingDescriptionBackfill("publish/1", "a".repeat(64), "backfill-key");
    expect(requests[0]?.url).toBe(`${window.location.origin}/api/v1/channel/submissions/publish%2F1/description-preview`);
    expect(requests[0]?.init?.method).toBe("GET");
    expect(requests[1]?.url).toBe(`${window.location.origin}/api/v1/channel/submissions/publish%2F1/description-backfill`);
    expect(requests[1]?.init?.method).toBe("POST");
    expect(requests[1]?.init?.body).toBe(JSON.stringify({ expected_description_sha256: "a".repeat(64) }));
    expect(requests[1]?.init?.headers && new Headers(requests[1].init.headers).get("Idempotency-Key")).toBe("backfill-key");
  });
});
