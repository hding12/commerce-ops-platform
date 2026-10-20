import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { attributeSchemaResponse, type ChannelAttribute } from "./attributeSchema";
import { PublishAttributesSection } from "./PublishAttributesSection";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";

const snapshot = (overrides: Record<string, unknown> = {}): PublishDraftSnapshot => ({
  version: 1,
  accountKey: "account-1",
  productKey: "product-1",
  category: { category_id: "category-1", name: "Shirts" },
  selected: [{ internal_sku: "sku-1", sale_identity: "sku-1", variant_key: "variant-1" }],
  ...overrides,
});

function jsonResponse(body: unknown) {
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
}

const schemaRows: ChannelAttribute[] = [
  { attribute_id: "BRAND", name: "Marca", required: true, domain: ["brand-1", "brand-2"], value_labels: [{ value_id: "brand-1", label: "Marca Uno" }], allow_custom_value: false },
  { attribute_id: "MATERIAL", name: "Material", required: false, domain: null, allow_custom_value: true },
  { attribute_id: "COLOR", name: "Color", required: false, allow_variations: true, domain: ["RED", "BLUE"], allow_custom_value: false },
];

function response(categoryId = "category-1", attributes: ChannelAttribute[] = schemaRows) {
  return jsonResponse({ data: { category_id: categoryId, attributes, retrieved_at: "2026-10-20T00:00:00Z" } });
}

afterEach(() => vi.restoreAllMocks());

describe("publish attribute schema", () => {
  it("validates the existing public response and rejects rows without official IDs", () => {
    expect(attributeSchemaResponse.safeParse({ data: { category_id: "c1", attributes: schemaRows } }).success).toBe(true);
    expect(attributeSchemaResponse.safeParse({ data: { category_id: "c1", attributes: [{ name: "missing id" }] } }).success).toBe(false);
  });

  it("keeps an official ID that is absent from the current options visible as pending review", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response());
    const current = snapshot({ categoryAttributes: { BRAND: "brand-retired" } });
    render(<PublishAttributesSection snapshot={current} onChange={vi.fn()} channel="mercado" />);
    expect(await screen.findByRole("option", { name: "原值待核对 · brand-retired" })).toBeInTheDocument();
  });

  it("allows custom Mercado values while preserving the user-entered string", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response());
    const onChange = vi.fn();
    render(<PublishAttributesSection snapshot={snapshot()} onChange={onChange} channel="mercado" />);
    const input = await screen.findByRole("textbox", { name: "Material" });
    fireEvent.change(input, { target: { value: "Lana reciclada" } });
    expect(onChange.mock.lastCall?.[0].categoryAttributes).toEqual({ MATERIAL: "Lana reciclada" });
    expect(onChange.mock.lastCall?.[0].attributeSources).toEqual({ MATERIAL: "manual" });
  });

  it("keeps Paris enum controls restricted to official IDs", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      return url.includes("variant-attributes")
        ? response("category-1", schemaRows.slice(2))
        : response("category-1", schemaRows.slice(0, 2));
    });
    render(<PublishAttributesSection snapshot={snapshot()} onChange={vi.fn()} channel="paris" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("combobox", { name: "Marca" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Marca Uno" })).toHaveValue("brand-1");
  });

  it("preserves SKU values when a dimension is unchecked and checked again", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response());
    const onChange = vi.fn();
    const current = snapshot({ variationDims: ["COLOR"], variationAttributes: { "sku-1": { COLOR: "RED" } } });
    const view = render(<PublishAttributesSection snapshot={current} onChange={onChange} channel="mercado" />);
    await screen.findByRole("combobox", { name: "sku-1 · Color" });
    fireEvent.click(screen.getByRole("checkbox", { name: /Color/ }));
    expect(onChange.mock.lastCall?.[0].variationAttributes).toEqual({ "sku-1": { COLOR: "RED" } });
    view.rerender(<PublishAttributesSection snapshot={onChange.mock.lastCall?.[0] as PublishDraftSnapshot} onChange={onChange} channel="mercado" />);
    fireEvent.click(screen.getByRole("checkbox", { name: /Color/ }));
    view.rerender(<PublishAttributesSection snapshot={onChange.mock.lastCall?.[0] as PublishDraftSnapshot} onChange={onChange} channel="mercado" />);
    expect((await screen.findByRole("combobox", { name: "sku-1 · Color" }) as HTMLSelectElement).value).toBe("RED");
  });

  it("records manual clear without losing the legacy manual marker", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response());
    const onChange = vi.fn();
    const current = snapshot({ categoryAttributes: { MATERIAL: "Cotton" }, attributeSources: { MATERIAL: "manual" } });
    render(<PublishAttributesSection snapshot={current} onChange={onChange} channel="mercado" />);
    fireEvent.change(await screen.findByRole("textbox", { name: "Material" }), { target: { value: "" } });
    expect(onChange.mock.lastCall?.[0].categoryAttributes).toEqual({});
    expect(onChange.mock.lastCall?.[0].attributeSources).toEqual({ MATERIAL: "manual" });
  });

  it("ignores a late schema response after the category context changes", async () => {
    let release: ((value: Response) => void) | undefined;
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("category-1")) return new Promise((resolve) => { release = resolve; });
      return Promise.resolve(response("category-2", [{ attribute_id: "NEW_FIELD", name: "Nuevo", required: false }]));
    });
    const onChange = vi.fn();
    const view = render(<PublishAttributesSection snapshot={snapshot()} onChange={onChange} channel="mercado" />);
    view.rerender(<PublishAttributesSection snapshot={snapshot({ category: { category_id: "category-2" } })} onChange={onChange} channel="mercado" />);
    expect(await screen.findByRole("textbox", { name: "Nuevo" })).toBeInTheDocument();
    release?.(response("category-1", [{ attribute_id: "OLD_FIELD", name: "Antiguo", required: false }]));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(screen.queryByLabelText("Antiguo")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Nuevo")).toBeInTheDocument();
  });
});
