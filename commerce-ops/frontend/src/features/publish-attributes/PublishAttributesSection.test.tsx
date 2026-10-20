import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { attributeSchemaResponse, isEditableDimension, type ChannelAttribute } from "./attributeSchema";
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

function accountResponse(model: "legacy" | "user_product" = "legacy") {
  return jsonResponse({ data: { account: { channel: "mercado_libre", channel_account_key: "account-1", check: { ok: true, publishing_model: model } } } });
}

function mockMercadoFetch(schema = response()) {
  return vi.spyOn(globalThis, "fetch").mockImplementation((input) =>
    Promise.resolve(String(input).includes("/accounts/") ? accountResponse() : schema.clone()));
}

afterEach(() => vi.restoreAllMocks());

describe("publish attribute schema", () => {
  it("validates the existing public response and rejects rows without official IDs", () => {
    expect(attributeSchemaResponse.safeParse({ data: { category_id: "c1", attributes: schemaRows } }).success).toBe(true);
    expect(attributeSchemaResponse.safeParse({ data: { category_id: "c1", attributes: [{ name: "missing id" }] } }).success).toBe(false);
  });

  it("uses official User Product hierarchy and never guesses the publishing model", () => {
    const allowed = { attribute_id: "SIZE", hierarchy: "CHILD_PK", allow_variations: false };
    const allowedFallback = { attribute_id: "COLOR", allow_variations: true };
    const excluded = { attribute_id: "BRAND", hierarchy: "PARENT", allow_variations: true };
    expect(isEditableDimension(allowed, "mercado_libre", "user_product")).toBe(true);
    expect(isEditableDimension(allowedFallback, "mercado_libre", "user_product")).toBe(true);
    expect(isEditableDimension(excluded, "mercado_libre", "user_product")).toBe(false);
    expect(isEditableDimension(allowed, "mercado_libre")).toBe(false);
    expect(isEditableDimension(excluded, "mercado_libre", "legacy")).toBe(true);
  });

  it("keeps an official ID that is absent from the current options visible as pending review", async () => {
    mockMercadoFetch();
    const current = snapshot({ categoryAttributes: { BRAND: "brand-retired" } });
    render(<PublishAttributesSection snapshot={current} onChange={vi.fn()} channel="mercado" />);
    expect(await screen.findByRole("option", { name: "原值待核对 · brand-retired" })).toBeInTheDocument();
  });

  it("allows custom Mercado values while preserving the user-entered string", async () => {
    mockMercadoFetch();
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

  it("keeps Paris enum values visible and disables editing when official options are absent", async () => {
    const parisSchema: ChannelAttribute[] = [
      { attribute_id: "STYLE", name: "Estilo", value_type: "list", domain: null, allow_custom_value: true },
    ];
    vi.spyOn(globalThis, "fetch").mockImplementation(() => Promise.resolve(response("category-1", parisSchema)));
    render(<PublishAttributesSection snapshot={snapshot({ categoryAttributes: { STYLE: "old-id" } })} onChange={vi.fn()} channel="paris" />);
    const field = await screen.findByRole("textbox", { name: "Estilo" });
    expect(field).toHaveValue("old-id");
    expect(field).toHaveAttribute("readonly");
    expect(screen.getByText("官方候选未提供，暂不可选择；原值保留待核对。")).toBeInTheDocument();
  });

  it("preserves SKU values when a dimension is unchecked and checked again", async () => {
    mockMercadoFetch();
    const onChange = vi.fn();
    const current = snapshot({ variationDims: ["COLOR"], variationAttributes: { "sku-1": { COLOR: "RED" } } });
    const view = render(<PublishAttributesSection snapshot={current} onChange={onChange} channel="mercado" />);
    await screen.findByRole("combobox", { name: "sku-1 · Color" });
    fireEvent.click(screen.getByRole("checkbox", { name: /Color/ }));
    expect(onChange.mock.lastCall?.[0].variationAttributes).toEqual({});
    expect(onChange.mock.lastCall?.[0].categoryAttributes).toEqual({ COLOR: "RED" });
    view.rerender(<PublishAttributesSection snapshot={onChange.mock.lastCall?.[0] as PublishDraftSnapshot} onChange={onChange} channel="mercado" />);
    fireEvent.click(screen.getByRole("checkbox", { name: /Color/ }));
    view.rerender(<PublishAttributesSection snapshot={onChange.mock.lastCall?.[0] as PublishDraftSnapshot} onChange={onChange} channel="mercado" />);
    expect((await screen.findByRole("combobox", { name: "sku-1 · Color" }) as HTMLSelectElement).value).toBe("RED");
  });

  it("records manual clear without losing the legacy manual marker", async () => {
    mockMercadoFetch();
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
      if (url.includes("/accounts/")) return Promise.resolve(accountResponse());
      if (url.includes("category-1")) return new Promise((resolve) => { release = resolve; });
      return Promise.resolve(response("category-2", [{ attribute_id: "NEW_FIELD", name: "Nuevo", required: false }]));
    });
    const onChange = vi.fn();
    const view = render(<PublishAttributesSection snapshot={snapshot()} onChange={onChange} channel="mercado" />);
    view.rerender(<PublishAttributesSection snapshot={snapshot({ category: { category_id: "category-2" } })} onChange={onChange} channel="mercado" />);
    expect(await screen.findByRole("textbox", { name: "Nuevo" })).toBeInTheDocument();
    release?.(response("category-1", [{ attribute_id: "OLD_FIELD", name: "Antiguo", required: false }]));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
    expect(screen.queryByLabelText("Antiguo")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Nuevo")).toBeInTheDocument();
  });

  it("does not write without a schema and offers a retry after a failed read", async () => {
    let schemaReads = 0;
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      if (String(input).includes("/accounts/")) return Promise.resolve(accountResponse());
      schemaReads += 1;
      return schemaReads === 1 ? Promise.reject(new Error("offline")) : Promise.resolve(response());
    });
    const onChange = vi.fn();
    render(<PublishAttributesSection snapshot={snapshot()} onChange={onChange} channel="mercado_libre" />);
    const retry = await screen.findByRole("button", { name: "重新读取属性" });
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(retry);
    expect(await screen.findByRole("textbox", { name: "Material" })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it("reads schema without initializing a disabled snapshot, then initializes when editing is restored", async () => {
    mockMercadoFetch();
    const onChange = vi.fn();
    const current = snapshot({ categoryAttributes: { COLOR: "RED" } });
    const view = render(<PublishAttributesSection snapshot={current} onChange={onChange} channel="mercado_libre" disabled />);
    await screen.findByRole("combobox", { name: "Color" });
    expect(onChange).not.toHaveBeenCalled();
    view.rerender(<PublishAttributesSection snapshot={current} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    expect((onChange.mock.lastCall?.[0] as PublishDraftSnapshot).variationDims).toContain("COLOR");
  });

  it("serializes initialized dimensions and keeps product/SKU values mutually exclusive across toggles", async () => {
    mockMercadoFetch();
    const onChange = vi.fn();
    const current = snapshot({ categoryAttributes: { COLOR: "RED" }, attributeSources: { COLOR: "manual" } });
    const view = render(<PublishAttributesSection snapshot={current} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    const initialized = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(initialized.variationDims).toContain("COLOR");
    view.rerender(<PublishAttributesSection snapshot={initialized} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(onChange.mock.lastCall?.[0].categoryAttributes).toEqual({}));
    const migrated = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(migrated.attributeSources).toEqual({});
    expect(migrated.variationAttributes).toEqual({ "sku-1": { COLOR: "RED" } });
    view.rerender(<PublishAttributesSection snapshot={migrated} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("checkbox", { name: /Color/ }));
    const unchecked = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(unchecked.variationDims).not.toContain("COLOR");
    expect(unchecked.categoryAttributes).toEqual({ COLOR: "RED" });
    expect(unchecked.attributeSources).toEqual({ COLOR: "manual" });
    view.rerender(<PublishAttributesSection snapshot={unchecked} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("checkbox", { name: /Color/ }));
    const rechecked = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(rechecked.variationDims).toContain("COLOR");
    expect(rechecked.categoryAttributes).toEqual({});
    expect(rechecked.attributeSources).toEqual({});
  });

  it("persists shared Length and Width values per SKU through a fresh renderer", async () => {
    const schema = [...schemaRows,
      { attribute_id: "LENGTH", name: "Length", required: false, allow_variations: true, value_type: "number_unit", domain: null },
      { attribute_id: "WIDTH", name: "Width", required: false, allow_variations: true, value_type: "number_unit", domain: null },
    ];
    mockMercadoFetch(response("category-1", schema));
    const onChange = vi.fn();
    const initial = snapshot({
      categoryAttributes: { LENGTH: "10 cm", WIDTH: "20 cm" },
      attributeSources: { LENGTH: "product_style", WIDTH: "product_style" },
    });
    const first = render(<PublishAttributesSection snapshot={initial} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    const initialized = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    first.rerender(<PublishAttributesSection snapshot={initialized} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(onChange.mock.lastCall?.[0].categoryAttributes).toEqual({}));
    const migrated = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(migrated.variationAttributes).toEqual({ "sku-1": { LENGTH: "10 cm", WIDTH: "20 cm" } });
    expect(migrated.variationAttributeSources).toEqual({ "sku-1": { LENGTH: "product_style", WIDTH: "product_style" } });

    first.unmount();
    const afterReload = vi.fn();
    render(<PublishAttributesSection snapshot={migrated} onChange={afterReload} channel="mercado_libre" />);
    expect(await screen.findByRole("textbox", { name: "sku-1 · Length" })).toHaveValue("10 cm");
    expect(screen.getByRole("textbox", { name: "sku-1 · Width" })).toHaveValue("20 cm");
    fireEvent.click(screen.getByRole("checkbox", { name: /Length/ }));
    const deselected = afterReload.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(deselected.categoryAttributes).toEqual({ LENGTH: "10 cm" });
    expect(deselected.attributeSources).toEqual({ LENGTH: "product_style" });
    expect(deselected.variationAttributes).toEqual({ "sku-1": { WIDTH: "20 cm" } });
  });

  it("leaves unselected SKU values untouched when collapsing a uniform selected dimension", async () => {
    mockMercadoFetch();
    const onChange = vi.fn();
    const current = snapshot({
      variationDims: ["COLOR"],
      variationAttributes: { "sku-1": { COLOR: "RED" }, "sku-other": { COLOR: "RED", SIZE: "M" } },
      variationAttributeSources: { "sku-1": { COLOR: "product" }, "sku-other": { COLOR: "manual", SIZE: "manual" } },
    });
    render(<PublishAttributesSection snapshot={current} onChange={onChange} channel="mercado_libre" />);
    await screen.findByRole("combobox", { name: "sku-1 · Color" });
    fireEvent.click(screen.getByRole("checkbox", { name: /Color/ }));
    const next = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(next.categoryAttributes).toEqual({ COLOR: "RED" });
    expect(next.variationAttributes).toEqual({ "sku-other": { COLOR: "RED", SIZE: "M" } });
    expect(next.variationAttributeSources).toEqual({ "sku-other": { COLOR: "manual", SIZE: "manual" } });
  });

  it("keeps Paris variant-only fields in the SKU snapshot when deselected and reselected after reload", async () => {
    const productSchema: ChannelAttribute[] = [{ attribute_id: "BRAND", name: "Marca", required: false }];
    const variantSchema: ChannelAttribute[] = [
      { attribute_id: "SIZE", name: "Talla", required: false, value_type: "list", domain: ["M", "L"] },
    ];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => Promise.resolve(
      String(input).includes("variant-attributes")
        ? response("category-1", variantSchema)
        : response("category-1", productSchema)));
    const active = snapshot({
      variationDims: ["SIZE"],
      variationAttributes: { "sku-1": { SIZE: "M" } },
      variationAttributeSources: { "sku-1": { SIZE: "manual" } },
    });
    const onChange = vi.fn();
    const first = render(<PublishAttributesSection snapshot={active} onChange={onChange} channel="paris" />);
    await screen.findByRole("combobox", { name: "sku-1 · Talla" });
    fireEvent.click(screen.getByRole("checkbox", { name: /Talla/ }));
    const inactive = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(inactive.variationDims).toEqual([]);
    expect(inactive.categoryAttributes).toBeUndefined();
    expect(inactive.variationAttributes).toEqual({ "sku-1": { SIZE: "M" } });
    expect(inactive.variationAttributeSources).toEqual({ "sku-1": { SIZE: "manual" } });

    first.unmount();
    const afterReload = vi.fn();
    const second = render(<PublishAttributesSection snapshot={inactive} onChange={afterReload} channel="paris" />);
    await screen.findByRole("checkbox", { name: /Talla/ });
    fireEvent.click(screen.getByRole("checkbox", { name: /Talla/ }));
    const reselected = afterReload.mock.lastCall?.[0] as PublishDraftSnapshot;
    second.rerender(<PublishAttributesSection snapshot={reselected} onChange={afterReload} channel="paris" />);
    expect(await screen.findByRole("combobox", { name: "sku-1 · Talla" })).toHaveValue("M");
  });

  it("keys SKU values by internal SKU while using sale identity as the row identity", async () => {
    mockMercadoFetch();
    const current = snapshot({
      variationDims: ["COLOR"],
      selected: [{ internal_sku: "sku-1", sale_identity: "offer-1", variant_key: "variant-1" }],
      variationAttributes: { "sku-1": { COLOR: "RED" } },
    });
    const onChange = vi.fn();
    render(<PublishAttributesSection snapshot={current} onChange={onChange} channel="mercado_libre" />);
    expect(await screen.findByRole("combobox", { name: "sku-1 · Color" })).toHaveValue("RED");
    fireEvent.change(screen.getByRole("combobox", { name: "sku-1 · Color" }), { target: { value: "BLUE" } });
    expect(onChange.mock.lastCall?.[0].variationAttributes).toEqual({ "sku-1": { COLOR: "BLUE" } });
  });
});
