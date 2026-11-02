import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { sameDraftSnapshot } from "./draftSchema";
import { usePublishDraft } from "./usePublishDraft";

const initialSnapshot = {
  version: 1 as const,
  accountKey: "account-1",
  productKey: "product-1",
  step: 2,
  categoryAttributes: { color: { value: "azul", source: { nested: ["manual", { score: 0.9 }] } } },
  extension: { future: true, values: [1, null, { untouched: "yes" }] },
};

function draft(overrides: Record<string, unknown> = {}) {
  return {
    draft_id: "pdr-1",
    account_key: "account-1",
    product_key: "product-1",
    version: 1,
    status: "draft",
    snapshot: initialSnapshot,
    plan_id: null,
    created_at: "2026-10-21T00:00:00Z",
    updated_at: "2026-10-21T00:00:00Z",
    editable: true,
    ...overrides,
  };
}

function response(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function draftResponse(overrides: Record<string, unknown> = {}) {
  return response({ data: { draft: draft(overrides) } });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((resolvePromise) => { resolve = resolvePromise; });
  return { promise, resolve };
}

afterEach(() => vi.restoreAllMocks());

describe("usePublishDraft", () => {
  it("compares nested snapshot objects without depending on key insertion order, while preserving array order", () => {
    const left = {
      ...initialSnapshot,
      extension: { nested: { first: 1, second: { alpha: true, beta: ["a", "b"] } } },
    };
    const right = {
      ...initialSnapshot,
      extension: { nested: { second: { beta: ["a", "b"], alpha: true }, first: 1 } },
    };
    expect(sameDraftSnapshot(left, right)).toBe(true);
    expect(sameDraftSnapshot(left, {
      ...right,
      extension: { nested: { second: { beta: ["b", "a"], alpha: true }, first: 1 } },
    })).toBe(false);
  });

  it("rejects a loaded draft whose product identity differs from URL preselection", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(draftResponse({ product_key: "product-other" }));
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1", expectedIdentity: { productKey: "product-1" } }));
    await waitFor(() => expect(result.current.error).toContain("不匹配"));
    expect(result.current.draft).toBeNull();
    expect(result.current.snapshot).toBeNull();
  });

  it("rejects a GET response for a different draft ID", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(draftResponse({ draft_id: "pdr-other" }));
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1" }));
    await waitFor(() => expect(result.current.error).toContain("其他草稿"));
    expect(result.current.draft).toBeNull();
  });

  it("keeps another owner's draft read-only", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(draftResponse({ editable: false }));
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1" }));
    await waitFor(() => expect(result.current.draft).not.toBeNull());
    expect(result.current.canEdit).toBe(false);
    act(() => result.current.setSnapshot({ ...initialSnapshot, step: 3 }));
    expect(result.current.snapshot?.step).toBe(2);
  });

  it("keeps unknown server draft states read-only", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(draftResponse({ status: "future_state" }));
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1" }));
    await waitFor(() => expect(result.current.draft?.status).toBe("future_state"));
    expect(result.current.canEdit).toBe(false);
    await act(async () => { await result.current.saveDraft(); });
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  it("preserves the user's snapshot when CAS returns a version conflict", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(draftResponse())
      .mockResolvedValueOnce(response({ error: { code: "conflict", details: { reason: "draft_version_mismatch" } } }, 409));
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1" }));
    await waitFor(() => expect(result.current.draft).not.toBeNull());
    act(() => result.current.setSnapshot({ ...initialSnapshot, step: 4 }));
    await act(async () => { await result.current.saveDraft(); });
    expect(result.current.snapshot?.step).toBe(4);
    expect(result.current.hasUnsavedChanges).toBe(true);
    expect(result.current.pendingOperation).toBeNull();
    expect(result.current.error).toContain("已被其他操作更新");
  });

  it("retains edits and does not retry a save rejected by expired CSRF", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(draftResponse())
      .mockResolvedValueOnce(response({ error: { code: "forbidden", details: { reason: "csrf_expired" } } }, 403));
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1" }));
    await waitFor(() => expect(result.current.draft).not.toBeNull());
    act(() => result.current.setSnapshot({ ...initialSnapshot, title: "G08 synthetic edit" }));
    await act(async () => { await result.current.saveDraft(); });
    expect(result.current.snapshot?.title).toBe("G08 synthetic edit");
    expect(result.current.hasUnsavedChanges).toBe(true);
    expect(result.current.pendingOperation).toBeNull();
    expect(result.current.error).toContain("页面安全校验已过期");
    expect(result.current.error).toContain("不会自动重试");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("rejects a save response for a different draft ID without replacing the loaded draft", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(draftResponse())
      .mockResolvedValueOnce(draftResponse({ draft_id: "pdr-other", version: 2, snapshot: { ...initialSnapshot, step: 4 } }));
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1" }));
    await waitFor(() => expect(result.current.draft).not.toBeNull());
    act(() => result.current.setSnapshot({ ...initialSnapshot, step: 4 }));
    await act(async () => { await result.current.saveDraft(); });
    expect(result.current.draft?.draft_id).toBe("pdr-1");
    expect(result.current.snapshot?.step).toBe(4);
    expect(result.current.pendingOperation).toMatchObject({ kind: "save", status: "ambiguous" });
  });

  it("does not overwrite edits made while a save is pending", async () => {
    const saveResponse = deferred<Response>();
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(draftResponse())
      .mockReturnValueOnce(saveResponse.promise);
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1" }));
    await waitFor(() => expect(result.current.draft).not.toBeNull());
    act(() => result.current.setSnapshot({ ...initialSnapshot, step: 3 }));
    let saving!: Promise<unknown>;
    act(() => { saving = result.current.saveDraft(); });
    await waitFor(() => expect(result.current.saving).toBe(true));
    act(() => result.current.setSnapshot({ ...initialSnapshot, step: 4 }));
    await act(async () => {
      saveResponse.resolve(draftResponse({ version: 2, snapshot: { ...initialSnapshot, step: 3 } }));
      await saving;
    });
    expect(result.current.draft?.version).toBe(2);
    expect(result.current.snapshot?.step).toBe(4);
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it("retries an ambiguous save only with the same idempotency key and exact body", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(draftResponse())
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockResolvedValueOnce(draftResponse({ version: 2, snapshot: { ...initialSnapshot, step: 4 } }));
    const { result } = renderHook(() => usePublishDraft({ draftId: "pdr-1" }));
    await waitFor(() => expect(result.current.draft).not.toBeNull());
    act(() => result.current.setSnapshot({ ...initialSnapshot, step: 4 }));
    await act(async () => { await result.current.saveDraft(); });
    expect(result.current.pendingOperation).toMatchObject({ kind: "save", status: "ambiguous" });
    act(() => result.current.setSnapshot({ ...initialSnapshot, step: 5 }));
    await act(async () => { await result.current.retryPendingSave(); });
    expect(result.current.pendingOperation).toBeNull();
    expect(result.current.snapshot?.step).toBe(5);
    expect(result.current.hasUnsavedChanges).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const firstWrite = fetchMock.mock.calls[1]?.[1];
    const retryWrite = fetchMock.mock.calls[2]?.[1];
    expect(new Headers(firstWrite?.headers).get("Idempotency-Key")).toBe(new Headers(retryWrite?.headers).get("Idempotency-Key"));
    expect(firstWrite?.body).toBe(retryWrite?.body);
  });

  it("ignores a late response after the explicit draft target changes", async () => {
    const oldResponse = deferred<Response>();
    vi.spyOn(globalThis, "fetch")
      .mockReturnValueOnce(oldResponse.promise)
      .mockResolvedValueOnce(draftResponse({ draft_id: "pdr-2", product_key: "product-2", snapshot: { ...initialSnapshot, productKey: "product-2" } }));
    const { result, rerender } = renderHook(({ id }) => usePublishDraft({ draftId: id }), { initialProps: { id: "pdr-1" } });
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalledTimes(1));
    rerender({ id: "pdr-2" });
    await waitFor(() => expect(result.current.draft?.draft_id).toBe("pdr-2"));
    await act(async () => { oldResponse.resolve(draftResponse()); await oldResponse.promise; });
    expect(result.current.draft?.draft_id).toBe("pdr-2");
    expect(result.current.snapshot?.productKey).toBe("product-2");
  });

  it("ignores a late create response after the selected identity changes", async () => {
    const createResponse = deferred<Response>();
    vi.spyOn(globalThis, "fetch").mockReturnValueOnce(createResponse.promise);
    const { result, rerender } = renderHook(({ productKey }) => usePublishDraft({ expectedIdentity: { productKey } }), {
      initialProps: { productKey: "product-1" },
    });
    let creating!: Promise<unknown>;
    act(() => { creating = result.current.createDraft(initialSnapshot, "draft_key_fixed_2"); });
    rerender({ productKey: "product-2" });
    await act(async () => { createResponse.resolve(draftResponse()); await creating; });
    expect(result.current.draft).toBeNull();
  });

  it("round-trips all known and unknown nested snapshot fields unchanged", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(draftResponse());
    const { result } = renderHook(() => usePublishDraft());
    await act(async () => { await result.current.createDraft(initialSnapshot, "draft_key_fixed_1"); });
    const write = fetchMock.mock.calls[0]?.[1];
    expect(JSON.parse(String(write?.body)).snapshot).toEqual(initialSnapshot);
    expect(result.current.snapshot).toEqual(initialSnapshot);
  });
});
