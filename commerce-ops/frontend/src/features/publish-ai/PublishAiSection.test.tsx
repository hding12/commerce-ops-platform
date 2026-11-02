import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PublishAiSection } from "./PublishAiSection";
import { PublishAttributesSection } from "../publish-attributes/PublishAttributesSection";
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
  it("renders an actionable missing-evidence explanation", async () => {
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text", evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.startAttributeTask.mockResolvedValue(response("succeeded", { result: { unfilled_attributes: { MODEL: "no_evidence" } } }));
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    expect(await screen.findByText("资料不足：没有可用于该属性的证据，请补充商品资料或人工填写。")).toBeInTheDocument();
    expect(screen.queryByText("no_evidence")).not.toBeInTheDocument();
  });

  it("marks applied product and all four variant defaults without changing manual sources", () => {
    const selected = [1, 2, 3, 4].map((n) => ({ variant_key: `v${n}`, internal_sku: `SKU-${n}` }));
    const result = { attributes: { BRAND: "Generic", MATERIAL: "default" }, defaulted_attributes: ["BRAND", "MATERIAL"],
      variant_attributes: Object.fromEntries(selected.map((m) => [m.variant_key, { COLOR: "Other", SIZE: "M" }])),
      defaulted_variant_attributes: Object.fromEntries(selected.map((m) => [m.variant_key, ["COLOR", "SIZE"]])) };
    const merged = applyAttributeResult({ ...base, selected, variationAttributes: { "SKU-1": { SIZE: "" } },
      variationAttributeSources: { "SKU-1": { SIZE: "manual" } } }, result);
    expect(merged.snapshot.attributeSources).toMatchObject({ BRAND: "paris_policy_default", MATERIAL: "manual" });
    expect(merged.snapshot.categoryAttributes).toMatchObject({ MATERIAL: "" });
    for (const member of selected) expect((merged.snapshot.variationAttributeSources as Record<string, Record<string,string>>)[member.internal_sku]?.COLOR).toBe("paris_policy_default");
    expect((merged.snapshot.variationAttributeSources as Record<string, Record<string,string>>)["SKU-1"]?.SIZE).toBe("manual");
    expect((merged.snapshot.variationAttributes as Record<string, Record<string,string>>)["SKU-1"]?.SIZE).toBe("");
  });

  it("explains missing evidence in Chinese without inventing an attribute", () => {
    const merged = applyAttributeResult(base, { unfilled_attributes: { MODEL: "no_evidence" },
      unfilled_variant_attributes: { "variant-red": { SIZE: "no_evidence" } } });
    expect(merged.pending).toHaveLength(2);
    for (const item of merged.pending) {
      expect(item.reason).toContain("资料不足");
      expect(item.reason).not.toContain("no_evidence");
      expect(item.value).toBe("");
    }
    expect(merged.applied).toBe(0);
    expect(merged.snapshot.categoryAttributes).not.toHaveProperty("MODEL");
    expect(merged.snapshot.variationAttributes).toEqual({});
  });

  it("focuses product and stable variant fields without changing values or resubmitting", async () => {
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text", evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    const result = { unfilled_attributes: { MODEL: "no evidence" }, unfilled_variant_attributes: { "variant-red": { SIZE: "no evidence" } } };
    api.startAttributeTask.mockResolvedValue(response("succeeded", { result }));
    const change = vi.fn();
    const scroll = vi.fn();
    const original = HTMLElement.prototype.scrollIntoView;
    HTMLElement.prototype.scrollIntoView = scroll;
    render(<main><PublishAiSection snapshot={base} channel="mercado_libre" onChange={change} />
      <div data-publish-attribute="SIZE" data-publish-variant="variant-other"><input aria-label="Other size" defaultValue="M" /></div>
      <div data-publish-attribute="MODEL" data-publish-variant=""><input aria-label="Model" defaultValue="Manual model" /></div>
      <div data-publish-attribute="SIZE" data-publish-variant="variant-red"><input aria-label="Red size" defaultValue="S" /></div>
    </main>);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    const productButton = await screen.findByRole("button", { name: "MODEL: （无可用值）" });
    change.mockClear();
    productButton.focus();
    fireEvent.click(productButton);
    expect(screen.getByLabelText("Model")).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "variant-red · SIZE: （无可用值）" }));
    expect(screen.getByLabelText("Red size")).toHaveFocus();
    expect(screen.getByLabelText("Red size")).toHaveValue("S");
    expect(screen.getByLabelText("Model")).toHaveValue("Manual model");
    expect(change).not.toHaveBeenCalled();
    expect(api.startAttributeTask).toHaveBeenCalledTimes(1);
    expect(scroll).toHaveBeenCalledTimes(2);
    const input = screen.getByLabelText("Red size") as HTMLInputElement;
    const missingButton = screen.getAllByRole("button").find((button) => button.textContent?.includes("SIZE: （无可用值）"))!;
    input.disabled = true;
    missingButton.focus();
    fireEvent.click(missingButton);
    expect(missingButton).toHaveFocus();
    input.disabled = false;
    const duplicate = input.parentElement!.cloneNode(true) as HTMLElement;
    input.parentElement!.parentElement!.append(duplicate);
    fireEvent.click(missingButton);
    expect(missingButton).toHaveFocus();
    expect(scroll).toHaveBeenCalledTimes(2);
    duplicate.remove();
    HTMLElement.prototype.scrollIntoView = original;
  });

  it.each(["standard", "CAL-0001-STD"])("resolves synthetic SKU identity %s through selected members", async (pendingIdentity) => {
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text", evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    const result = { unfilled_attributes: { MODEL: "no evidence" }, unfilled_variant_attributes: { [pendingIdentity]: { SIZE: "no evidence" } } };
    api.startAttributeTask.mockResolvedValue(response("succeeded", { result }));
    const change = vi.fn();
    const scroll = vi.fn();
    const original = HTMLElement.prototype.scrollIntoView;
    HTMLElement.prototype.scrollIntoView = scroll;
    render(<main><PublishAiSection snapshot={{ ...base, selected: [{ variant_key: "standard", internal_sku: "CAL-0001-STD", sale_identity: "CAL-0001-STD", units: "1" }] }} channel="mercado_libre" onChange={change} />
      <div data-publish-attribute="SIZE" data-publish-variant="variant-other"><input aria-label="Other size" defaultValue="M" /></div>
      <div data-publish-attribute="MODEL" data-publish-variant=""><input aria-label="Model" defaultValue="Manual model" /></div>
      <div data-publish-attribute="SIZE" data-publish-variant="standard" data-publish-member="CAL-0001-STD"><input aria-label="Red size" defaultValue="S" /></div>
    </main>);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    const productButton = await screen.findByRole("button", { name: "MODEL: （无可用值）" });
    change.mockClear();
    productButton.focus();
    fireEvent.click(productButton);
    expect(screen.getByLabelText("Model")).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: `${pendingIdentity} · SIZE: （无可用值）` }));
    expect(screen.getByLabelText("Red size")).toHaveFocus();
    expect(screen.getByLabelText("Red size")).toHaveValue("S");
    expect(screen.getByLabelText("Model")).toHaveValue("Manual model");
    expect(change).not.toHaveBeenCalled();
    expect(api.startAttributeTask).toHaveBeenCalledTimes(1);
    expect(scroll).toHaveBeenCalledTimes(2);
    const input = screen.getByLabelText("Red size") as HTMLInputElement;
    const missingButton = screen.getAllByRole("button").find((button) => button.textContent?.includes("SIZE: （无可用值）"))!;
    input.disabled = true;
    missingButton.focus();
    fireEvent.click(missingButton);
    expect(missingButton).toHaveFocus();
    input.disabled = false;
    const duplicate = input.parentElement!.cloneNode(true) as HTMLElement;
    input.parentElement!.parentElement!.append(duplicate);
    fireEvent.click(missingButton);
    expect(missingButton).toHaveFocus();
    expect(scroll).toHaveBeenCalledTimes(2);
    duplicate.remove();
    HTMLElement.prototype.scrollIntoView = original;
  });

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

  it("keeps a rejected domain suggestion visible for review without applying it", () => {
    const merged = applyAttributeResult(base, {
      rejected_variant_suggestions: { "variant-red": { SIZE: { value: "XXXL", reason: "model_output_invalid" } } },
    });
    expect(merged.snapshot.variationAttributes).toEqual({});
    expect(merged.pending).toContainEqual(expect.objectContaining({
      attributeId: "SIZE", value: "XXXL", reason: expect.stringContaining("model_output_invalid"),
    }));
  });

  it("keeps the original missing reason when a rejected candidate is unsafe", () => {
    const merged = applyAttributeResult(base, {
      unfilled_variant_attributes: { "variant-red": { SIZE: "model_output_invalid" } },
      rejected_variant_suggestions: { "variant-red": { SIZE: {
        value: "x".repeat(2001), reason: "model_output_invalid",
      } } },
    });
    expect(merged.pending).toContainEqual(expect.objectContaining({
      key: "unfilled:variant:variant-red:SIZE", value: "", reason: expect.stringContaining("model_output_invalid"),
    }));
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

  it("keeps a running task through manual edits and clears while protecting only changed fields", async () => {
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
      categoryAttributes: { MATERIAL: "", COLOR: "verde" },
      attributeSources: { MATERIAL: "manual", COLOR: "manual" } }} channel="mercado_libre" onChange={onChange} />);
    await act(async () => submitted.resolve(response("succeeded", { result: { attributes: { MATERIAL: "cotton", COLOR: "rojo", NEW_FIELD: "late" } } })));
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange.mock.calls[0]?.[0].categoryAttributes).toMatchObject({ MATERIAL: "", COLOR: "verde", NEW_FIELD: "late" });
    expect(onChange.mock.calls[0]?.[0].attributeSources).toMatchObject({ MATERIAL: "manual", COLOR: "manual", NEW_FIELD: "ai" });
  });

  it("allows explicit recovery of the same unknown task after an in-page manual edit", async () => {
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    api.startAttributeTask.mockResolvedValue(response("running"));
    api.readAttributeTask.mockResolvedValue(response("running"));
    const view = render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "停止等待" })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "停止等待" }));
    view.rerender(<PublishAiSection snapshot={{ ...base,
      categoryAttributes: { MATERIAL: "", COLOR: "verde" },
      attributeSources: { MATERIAL: "manual", COLOR: "manual" } }} channel="mercado_libre" onChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.readAttributeTask).toHaveBeenCalledTimes(1));
    expect(api.readAttributeTask.mock.calls[0]?.[0]).toMatchObject({ taskId: "task-a" });
  });

  it("lets the actual attribute control edit and clear values while the AI task is pending", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/accounts/")) return new Response(JSON.stringify({ data: { account: { channel: "mercado_libre",
        channel_account_key: "account-a", check: { ok: true, publishing_model: "legacy" } } } }), { status: 200 });
      return new Response(JSON.stringify({ data: { category_id: "category-a", attributes: [
        { attribute_id: "MATERIAL", name: "Material", required: false, domain: null, allow_custom_value: true },
        { attribute_id: "COLOR", name: "Color", required: false, domain: null, allow_custom_value: true },
        { attribute_id: "BRAND", name: "Brand", required: false, domain: null, allow_custom_value: true },
      ], retrieved_at: "2026-10-20T00:00:00Z" } }), { status: 200 });
    });
    api.previewAttributeEvidence.mockResolvedValue({ source_revision_id: "revision-a", mode: "text",
      evidence_preview_id: "preview-a", claims: [], excluded_count: 0 });
    const submitted = deferred<ReturnType<typeof response>>();
    api.startAttributeTask.mockReturnValue(submitted.promise);
    function Harness() {
      const [snapshot, setSnapshot] = useState<PublishDraftSnapshot>({ ...base, category: { category_id: "category-a" },
        categoryAttributes: { MATERIAL: "Wool" }, attributeSources: { MATERIAL: "ai" } });
      const [busy, setBusy] = useState(false);
      return <>
        <PublishAttributesSection snapshot={snapshot} channel="mercado_libre" disabled={false} onChange={setSnapshot} />
        <PublishAiSection snapshot={snapshot} channel="mercado_libre" onChange={setSnapshot} onBusyChange={setBusy} />
        <output>{busy ? "AI running" : "AI idle"}</output>
        <output data-testid="attribute-source">{(snapshot.attributeSources as Record<string, string> | undefined)?.MATERIAL ?? "unset"}</output>
        <output data-testid="color-source">{(snapshot.attributeSources as Record<string, string> | undefined)?.COLOR ?? "unset"}</output>
        <output data-testid="brand-source">{(snapshot.attributeSources as Record<string, string> | undefined)?.BRAND ?? "unset"}</output>
      </>;
    }
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "查看可用证据" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "提交属性建议" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "提交属性建议" }));
    await screen.findByText("AI running");
    const material = await screen.findByRole("textbox", { name: "Material" });
    const color = await screen.findByRole("textbox", { name: "Color" });
    expect(material).toBeEnabled();
    fireEvent.change(color, { target: { value: "verde" } });
    fireEvent.change(material, { target: { value: "" } });
    expect(screen.getByRole("textbox", { name: "Material" })).toHaveValue("");
    await act(async () => submitted.resolve(response("succeeded", { result: { attributes: { MATERIAL: "Cotton", COLOR: "rojo", BRAND: "Acme" } } })));
    expect(await screen.findByText("AI idle")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Material" })).toHaveValue("");
    expect(screen.getByRole("textbox", { name: "Color" })).toHaveValue("verde");
    expect(screen.getByTestId("attribute-source")).toHaveTextContent("manual");
    expect(screen.getByTestId("color-source")).toHaveTextContent("manual");
    expect(screen.getByTestId("brand-source")).toHaveTextContent("ai");
    expect(screen.getByRole("textbox", { name: "Brand" })).toHaveValue("Acme");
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
    api.readAttributeTask.mockResolvedValue(response("succeeded", { result: {
      attributes: { MATERIAL: "AI value", NEW_FIELD: "suggestion" },
      rejected_variant_suggestions: { "variant-red": { SIZE: { value: "XXXL", reason: "model_output_invalid" } } },
    } }));
    const onChange = vi.fn();
    render(<PublishAiSection snapshot={base} channel="mercado_libre" onChange={onChange} />);
    await waitFor(() => expect(api.readAttributeTask).toHaveBeenCalledWith(expect.objectContaining({ taskId: "task-a" })));
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    expect(onChange.mock.calls[0]?.[0].categoryAttributes).toMatchObject({ MATERIAL: "", NEW_FIELD: "suggestion" });
    expect(JSON.parse(sessionStorage.getItem(taskStorageKey(context)) || "{}").tasks[0].applied).toBe(true);
    expect(screen.getByLabelText("待复核建议")).toHaveTextContent("SIZE: XXXL");
    expect(screen.getByLabelText("待复核建议")).toHaveTextContent("model_output_invalid");
    expect(onChange.mock.calls[0]?.[0].variationAttributes).toEqual({});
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
