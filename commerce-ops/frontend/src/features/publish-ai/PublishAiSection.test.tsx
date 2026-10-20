import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PublishAiSection } from "./PublishAiSection";
import { applyAttributeResult, makeTaskRequest, manualLocks, taskStorageKey, type AiContext } from "./publishAiModel";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";

const api = vi.hoisted(() => ({
  previewAttributeEvidence: vi.fn(),
  loadCategoryAttributes: vi.fn(),
  loadParisVariantAttributes: vi.fn(),
  startAttributeTask: vi.fn(),
  readAttributeTask: vi.fn(),
}));

vi.mock("./publishAiApi", () => api);

const base: PublishDraftSnapshot = {
  version: 1,
  accountKey: "account-a",
  productKey: "product-a",
  revisionId: "revision-a",
  categoryId: "category-a",
  heroVersionId: "hero-a",
  selected: [{ variant_key: "variant-red", internal_sku: "SKU-RED" }],
  categoryAttributes: { MATERIAL: "", COLOR: "azul" },
  attributeSources: { MATERIAL: "manual", COLOR: "manual" },
};

function response(status: "pending" | "running" | "succeeded" | "failed" | "interrupted" = "pending", overrides: Record<string, unknown> = {}) {
  return { task_id: "task-a", status, source_revision_id: "revision-a", hero_version_id: "hero-a", ...overrides };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

beforeEach(() => {
  api.previewAttributeEvidence.mockReset();
  api.loadCategoryAttributes.mockReset();
  api.loadParisVariantAttributes.mockReset();
  api.startAttributeTask.mockReset();
  api.readAttributeTask.mockReset();
  api.loadCategoryAttributes.mockResolvedValue({ categoryId: "category-a", attributes: [
    { attribute_id: "MATERIAL" }, { attribute_id: "COLOR" }, { attribute_id: "PATTERN_NAME" },
  ] });
  api.loadParisVariantAttributes.mockResolvedValue({ familyId: "category-a", attributes: [] });
  sessionStorage.clear();
  const actor = document.createElement("meta");
  actor.name = "app-actor";
  actor.content = "actor-test";
  document.head.append(actor);
});

afterEach(() => {
  document.querySelectorAll('meta[name="app-actor"]').forEach((meta) => meta.remove());
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("publish AI safe merge", () => {
  it("applies partial results by variant_key and keeps an explicit manual clear locked", () => {
    const merged = applyAttributeResult(base, {
      attributes: { MATERIAL: "lana", NEW_FIELD: "woven" },
      variant_attributes: { "variant-red": { PATTERN_NAME: "rayas" } },
      unfilled_attributes: { MISSING: "not supported" },
    });
    expect(merged.snapshot.categoryAttributes).toMatchObject({ MATERIAL: "", COLOR: "azul", NEW_FIELD: "woven" });
    expect(merged.snapshot.variationAttributes).toEqual({ "SKU-RED": { PATTERN_NAME: "rayas" } });
    expect(merged.pending).toEqual(expect.arrayContaining([
      expect.objectContaining({ attributeId: "NEW_FIELD", reason: expect.stringContaining("Schema") }),
    ]));
  });

  it("sends locked variant fields keyed by variant_key and ignores manual_value_locked as a missing result", () => {
    const snapshot = {
      ...base,
      variationAttributes: { "SKU-RED": { COLOR: "rojo" } },
      variationAttributeSources: { "SKU-RED": { COLOR: "manual" } },
    } as PublishDraftSnapshot;
    expect(manualLocks(snapshot).lockedVariantAttributes).toEqual({ "variant-red": ["COLOR"] });
    expect(makeTaskRequest({ snapshot, accountKey: "account-a", productKey: "product-a", revisionId: "revision-a",
      categoryId: "category-a", heroVersionId: "hero-a", previewId: "preview-a", approvedEvidenceIds: [] })
      .locked_variant_attributes).toEqual({ "variant-red": ["COLOR"] });
    const merged = applyAttributeResult(snapshot, {
      unfilled_attributes: { COLOR: "manual_value_locked", NEW_FIELD: "no_evidence" },
      unfilled_variant_attributes: { "variant-red": { COLOR: "manual_value_locked" } },
    });
    expect(merged.pending.map((item) => item.key)).toEqual(["unfilled:NEW_FIELD"]);
    expect(merged.snapshot.variationAttributes).toMatchObject({ "SKU-RED": { COLOR: "rojo" } });
  });

  it("uses a string heroRef in the full recovery context", async () => {
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.loadCategoryAttributes.mockResolvedValue({ categoryId: "category-a", attributes: [{ attribute_id: "MATERIAL" }] });
    render(<PublishAiSection snapshot={{ ...base, heroRef: "hero-bound" }} channel="mercado_libre" onChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(api.previewAttributeEvidence).toHaveBeenCalledWith(expect.objectContaining({ heroVersionId: "hero-bound" })));
  });

  it("loads Paris variant schema and validates AI results against the matching scope", async () => {
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.loadCategoryAttributes.mockResolvedValue({ categoryId: "category-a", attributes: [{ attribute_id: "MATERIAL" }] });
    api.loadParisVariantAttributes.mockResolvedValue({ familyId: "category-a", attributes: [{ attribute_id: "TALLA" }] });
    api.startAttributeTask.mockResolvedValue(response("succeeded", { result: {
      attributes: { TALLA: "should be reviewed" },
      variant_attributes: { "variant-red": { TALLA: "M" } },
    } }));
    const onChange = vi.fn();
    render(<PublishAiSection snapshot={base} channel="paris" onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(api.loadParisVariantAttributes).toHaveBeenCalledWith(expect.objectContaining({
      accountKey: "account-a", familyId: "category-a",
    })));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    const merged = onChange.mock.calls.at(-1)?.[0] as PublishDraftSnapshot;
    expect(merged.variationAttributes).toMatchObject({ "SKU-RED": { TALLA: "M" } });
    expect(merged.reviewRequiredAttributes).toContain("TALLA");
    expect(screen.getByText("TALLA: should be reviewed")).toBeInTheDocument();
  });

  it("does not guess an SKU when the result variant identity is absent", () => {
    const merged = applyAttributeResult(base, { variant_attributes: { "variant-other": { SIZE: "M" } } });
    expect(merged.snapshot.variationAttributes).toEqual({});
    expect(merged.pending[0]?.reason).toContain("没有对应 variant_key");
  });
});

describe("PublishAiSection", () => {
  it("ignores a late evidence preview after product context changes", async () => {
    const preview = deferred<{ source_revision_id: string; mode: "text"; claims: { evidence_id: string; attribute_id: string; value: string }[]; excluded_count: number }>();
    api.previewAttributeEvidence.mockReturnValue(preview.promise);
    const onChange = vi.fn();
    const view = render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    view.rerender(<PublishAiSection snapshot={{ ...base, productKey: "product-b" }} channel="mercado_libre" onChange={onChange} />);
    await act(async () => preview.resolve({
      source_revision_id: "revision-a", mode: "text", claims: [{ evidence_id: "e-a", attribute_id: "MATERIAL", value: "lana" }], excluded_count: 0,
    }));
    expect(screen.queryByText("lana")).not.toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("ignores a late async task result after the draft identity changes", async () => {
    const submitted = deferred<ReturnType<typeof response>>();
    api.previewAttributeEvidence.mockResolvedValue({
      source_revision_id: "revision-a", mode: "text", evidence_preview_id: "preview-a", claims: [], excluded_count: 0,
    });
    api.startAttributeTask.mockReturnValue(submitted.promise);
    const onChange = vi.fn();
    const view = render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await waitFor(() => expect(api.startAttributeTask).toHaveBeenCalledTimes(1));
    view.rerender(<PublishAiSection snapshot={{ ...base, productKey: "product-b" }} channel="mercado_libre" onChange={onChange} />);
    await act(async () => submitted.resolve(response("succeeded", { result: { attributes: { NEW_FIELD: "late" } } })));
    expect(onChange).not.toHaveBeenCalled();
  });

  it("does not apply a task response after the user changes an input protected by the manual signature", async () => {
    const submitted = deferred<ReturnType<typeof response>>();
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.startAttributeTask.mockReturnValue(submitted.promise);
    const onChange = vi.fn();
    const view = render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await waitFor(() => expect(api.startAttributeTask).toHaveBeenCalledTimes(1));
    view.rerender(<PublishAiSection snapshot={{ ...base,
      categoryAttributes: { ...(base.categoryAttributes as Record<string, unknown>), COLOR: "verde" } }} channel="mercado_libre" onChange={onChange} />);
    await act(async () => submitted.resolve(response("succeeded", { result: { attributes: { NEW_FIELD: "late" } } })));
    expect(onChange).not.toHaveBeenCalled();
  });

  it("ignores a response that arrives after Stop waiting aborts the client request", async () => {
    const submitted = deferred<ReturnType<typeof response>>();
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.startAttributeTask.mockReturnValue(submitted.promise);
    const onChange = vi.fn();
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "停止等待" })).toBeInTheDocument());
    const originalKey = api.startAttributeTask.mock.calls[0]?.[0].requestKey;
    fireEvent.click(screen.getByRole("button", { name: "停止等待" }));
    await act(async () => submitted.resolve(response("succeeded", { result: { attributes: { NEW_FIELD: "late" } } })));
    expect(onChange).not.toHaveBeenCalled();
    const storedRecords = Array.from({ length: sessionStorage.length }, (_, index) => {
      const key = sessionStorage.key(index);
      return key ? JSON.parse(sessionStorage.getItem(key) || "{}").tasks ?? [] : [];
    }).flat();
    expect(storedRecords).toEqual(expect.arrayContaining([expect.objectContaining({ requestKey: originalKey, status: "unknown" })]));
    expect(screen.getByText(/已停止当前等待/)).toBeInTheDocument();
    expect(originalKey).toEqual(expect.any(String));
  });

  it("marks an ambiguous submit as unknown and only retries with the original request key and selected evidence IDs", async () => {
    api.previewAttributeEvidence.mockResolvedValue({
      source_revision_id: "revision-a", mode: "text", evidence_preview_id: "preview-a", claims: [
        { evidence_id: "e-approved", attribute_id: "MATERIAL", value: "lana" },
        { evidence_id: "e-not-approved", attribute_id: "COLOR", value: "azul" },
      ], excluded_count: 0,
    });
    api.startAttributeTask.mockRejectedValueOnce(new Error("network unknown"))
      .mockResolvedValueOnce(response("running"));
    api.readAttributeTask.mockResolvedValue(response("running"));
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await screen.findByText("evidence preview", {}, { timeout: 100 }).catch(() => undefined);
    await waitFor(() => expect(screen.getByText("MATERIAL")).toBeInTheDocument());
    fireEvent.click(screen.getByLabelText(/MATERIAL/));
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await screen.findByText(/请求结果未知/);
    const firstArgs = api.startAttributeTask.mock.calls[0]?.[0];
    expect(firstArgs.request.description).toBeNull();
    expect(firstArgs.request.approved_evidence_ids).toEqual(["e-approved"]);
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.startAttributeTask).toHaveBeenCalledTimes(2));
    expect(api.startAttributeTask.mock.calls[1]?.[0].requestKey).toBe(firstArgs.requestKey);
    expect(api.startAttributeTask.mock.calls[1]?.[0].request).toEqual(firstArgs.request);
  });

  it("restores a persisted task after refresh and merges its result into the current snapshot", async () => {
    const context: AiContext = {
      actor: "actor-test", channel: "mercado_libre", accountKey: "account-a", productKey: "product-a",
      revisionId: "revision-a", categoryId: "category-a", parisCategoryId: "", heroVersionId: "hero-a",
      selectedSkuSignature: JSON.stringify([{ internal_sku: "SKU-RED", variant_key: "variant-red", sale_identity: "" }]),
      manualSignature: JSON.stringify({ lockedAttributes: ["COLOR", "MATERIAL"], lockedVariantAttributes: {},
        manualValues: { COLOR: "azul", MATERIAL: "", variants: {} } }),
    };
    const stored = {
      version: 1 as const, context, request: {
        channel_account_key: "account-a", product_key: "product-a", source_revision_id: "revision-a", category_id: "category-a",
        hero_version_id: "hero-a", description: null, evidence_preview_id: "preview-a", approved_evidence_ids: [],
        locked_attributes: ["MATERIAL", "COLOR"], locked_variant_attributes: {},
      }, requestKey: "request-original", taskId: "task-a", status: "running" as const, updatedAt: Date.now(),
    };
    sessionStorage.setItem(taskStorageKey(context), JSON.stringify(stored));
    api.readAttributeTask.mockResolvedValue(response("succeeded", { result: { attributes: { MATERIAL: "AI value", NEW_FIELD: "suggestion" } } }));
    const onChange = vi.fn();
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={onChange} />);
    await waitFor(() => expect(api.readAttributeTask).toHaveBeenCalledWith(expect.objectContaining({ taskId: "task-a" })));
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    expect(onChange.mock.calls[0]?.[0].categoryAttributes).toMatchObject({ MATERIAL: "", NEW_FIELD: "suggestion" });
    expect(JSON.parse(sessionStorage.getItem(taskStorageKey(context)) || "{}").tasks[0].applied).toBe(true);
  });

  it("does not poll or apply a restored task while the host marks the section read-only", async () => {
    const context: AiContext = {
      actor: "actor-test", channel: "mercado_libre", accountKey: "account-a", productKey: "product-a",
      revisionId: "revision-a", categoryId: "category-a", parisCategoryId: "", heroVersionId: "hero-a",
      selectedSkuSignature: JSON.stringify([{ internal_sku: "SKU-RED", variant_key: "variant-red", sale_identity: "" }]),
      manualSignature: JSON.stringify({ lockedAttributes: ["COLOR", "MATERIAL"], lockedVariantAttributes: {},
        manualValues: { COLOR: "azul", MATERIAL: "", variants: {} } }),
    };
    const stored = {
      version: 1 as const, context, request: {
        channel_account_key: "account-a", product_key: "product-a", source_revision_id: "revision-a", category_id: "category-a",
        hero_version_id: "hero-a", description: null, evidence_preview_id: "preview-a", approved_evidence_ids: [],
        locked_attributes: ["MATERIAL", "COLOR"], locked_variant_attributes: {},
      }, requestKey: "request-readonly", taskId: "task-readonly", status: "running" as const, updatedAt: Date.now(),
    };
    sessionStorage.setItem(taskStorageKey(context), JSON.stringify(stored));
    api.readAttributeTask.mockResolvedValue(response("succeeded", { result: { attributes: { NEW_FIELD: "must-not-apply" } } }));
    const onChange = vi.fn();
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={onChange} disabled />);
    await act(async () => Promise.resolve());
    expect(api.readAttributeTask).not.toHaveBeenCalled();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("keeps the succeeded task in history when starting an explicit re-analysis", async () => {
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.startAttributeTask.mockResolvedValue(response("succeeded", { result: { attributes: { NEW_FIELD: "first" } } }));
    api.readAttributeTask.mockResolvedValue(response("succeeded", { result: { attributes: { NEW_FIELD: "first" } } }));
    const view = render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "重新分析" })).toBeEnabled());
    const baseKey = taskStorageKey({
      actor: "actor-test", channel: "mercado_libre", accountKey: "account-a", productKey: "product-a",
      revisionId: "revision-a", categoryId: "category-a", parisCategoryId: "", heroVersionId: "hero-a",
      selectedSkuSignature: JSON.stringify([{ internal_sku: "SKU-RED", variant_key: "variant-red", sale_identity: "" }]),
      manualSignature: JSON.stringify({ lockedAttributes: ["COLOR", "MATERIAL"], lockedVariantAttributes: {},
        manualValues: { COLOR: "azul", MATERIAL: "", variants: {} } }),
    });
    const original = JSON.parse(sessionStorage.getItem(baseKey) || "{}").tasks[0];
    view.rerender(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "重新分析" }));
    await waitFor(() => expect(api.startAttributeTask).toHaveBeenCalledTimes(2));
    const records = JSON.parse(sessionStorage.getItem(baseKey) || "{}").tasks;
    expect(records).toHaveLength(2);
    expect(records).toEqual(expect.arrayContaining([expect.objectContaining({ requestKey: original.requestKey })]));
  });

  it("treats interrupted as terminal and only offers a deliberate new analysis", async () => {
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.startAttributeTask.mockResolvedValue(response("interrupted"));
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "重新分析" })).toBeEnabled());
    expect(screen.getByText("任务已中断；旧请求保留，可手动重新分析。")).toBeInTheDocument();
    expect(api.readAttributeTask).not.toHaveBeenCalled();
    expect(api.startAttributeTask).toHaveBeenCalledTimes(1);
  });

  it("keeps a task unknown after the service deadline and reconciliation never creates a new key", async () => {
    vi.useFakeTimers();
    const deadlineAt = new Date(Date.now() + 1000).toISOString();
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.startAttributeTask.mockResolvedValue(response("running", { deadline_at: deadlineAt }));
    api.readAttributeTask.mockResolvedValue(response("running", { deadline_at: deadlineAt }));
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={vi.fn()} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
      for (let index = 0; index < 8; index += 1) await Promise.resolve();
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
      for (let index = 0; index < 8; index += 1) await Promise.resolve();
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument();
    expect(screen.getByText(/服务截止时间/)).toBeInTheDocument();
    expect(api.readAttributeTask).toHaveBeenCalledTimes(2);
    const originalRequestKey = api.startAttributeTask.mock.calls[0]?.[0].requestKey;
    api.readAttributeTask.mockResolvedValue(response("running", { deadline_at: deadlineAt }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
      for (let index = 0; index < 8; index += 1) await Promise.resolve();
    });
    expect(api.startAttributeTask).toHaveBeenCalledTimes(1);
    expect(api.readAttributeTask.mock.calls.at(-1)?.[0].taskId).toBe("task-a");
    expect(originalRequestKey).toEqual(expect.any(String));
  });

  it("stops at 20 reads or the 180-second cap without making the task terminal", async () => {
    vi.useFakeTimers();
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.startAttributeTask.mockResolvedValue(response("running"));
    api.readAttributeTask.mockResolvedValue(response("running"));
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={vi.fn()} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
      for (let index = 0; index < 8; index += 1) await Promise.resolve();
    });
    expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
      for (let index = 0; index < 8; index += 1) await Promise.resolve();
      await vi.runAllTimersAsync();
    });
    expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument();
    expect(api.readAttributeTask.mock.calls.length).toBeLessThanOrEqual(20);
    expect(api.readAttributeTask.mock.calls.length).toBeGreaterThan(0);
    const taskText = screen.getByRole("status").textContent || "";
    expect(taskText).toContain("180 秒上限");
  });
});
