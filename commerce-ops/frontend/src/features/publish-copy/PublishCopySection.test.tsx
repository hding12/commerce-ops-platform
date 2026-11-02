import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PublishCopySection } from "./PublishCopySection";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";

function snapshot(overrides: Record<string, unknown> = {}): PublishDraftSnapshot {
  return {
    version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-1",
    category: { category_id: "category-1", name: "Vestidos" }, title: "Título original", description: "Texto manual",
    selected: [{ internal_sku: "sku-1", variant_key: "variant-1", sale_identity: "sku-1" }],
    customFutureField: { keep: true }, ...overrides,
  } as PublishDraftSnapshot;
}
function ControlledCopy({ value, onChange, channel }: { value: PublishDraftSnapshot; onChange: (next: PublishDraftSnapshot) => void; channel: string }) {
  const [stored, setStored] = useState(value);
  const current = stored.accountKey === value.accountKey && stored.productKey === value.productKey
    && stored.revisionId === value.revisionId ? stored : value;
  return <PublishCopySection snapshot={current} onChange={(next) => { setStored(next); onChange(next); }} channel={channel} />;
}
function dataResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify(status >= 400 ? data : { data }), { status, headers: { "Content-Type": "application/json" } });
}
function workspaceResponse(styles: unknown[] = [{ style_id: "style-1", style_key: "style-1", name: "Modelo", status: "active", variants: [
  { variant_id: "variant-1", variant_key: "variant-1", status: "active", internal_sku: "sku-1", dimensions: { size: "M" } },
] }]) {
  return dataResponse({ product_key: "product-1", revision_id: "revision-1", styles });
}
function installFetch(handler: (url: string, init: RequestInit) => Promise<Response> | Response) {
  const fetchMock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => handler(String(input), init));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
afterEach(() => vi.unstubAllGlobals());

describe("PublishCopySection", () => {
  it("sends the exact current ML draft context with an idempotency key and waits for explicit acceptance", async () => {
    const onChange = vi.fn();
    let requestBody: Record<string, unknown> | null = null;
    let key = "";
    const fetchMock = installFetch((url, init) => {
      if (url.includes("listing-copy")) {
        requestBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        key = new Headers(init.headers).get("Idempotency-Key") || "";
        return dataResponse({ title: "Título sugerido", description: "Descripción fiel", source_revision_id: "revision-1",
          packaging_id: "pack-1", packaging_version: 2, warnings: ["核对材质"], new_server_field: true });
      }
      throw new Error(`Unexpected API: ${url}`);
    });
    render(<PublishCopySection snapshot={snapshot({ packagingId: "pack-1", packagingVersion: 2,
      selected: [{ internal_sku: "sku-1", variant_key: "variant-1" }, { internal_sku: "sku-2", variant_key: "variant-2" }] })}
      onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "生成文案建议" }));
    await screen.findByText("Descripción fiel");
    expect(requestBody).toEqual({ channel_account_key: "account-1", product_key: "product-1", source_revision_id: "revision-1",
      category_id: "category-1", packaging_id: "pack-1", packaging_version: 2, variant_keys: ["variant-1", "variant-2"] });
    expect(key).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ title: "Título original", description: "Texto manual" }));
    expect(screen.getByText("核对材质")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "采纳 AI 草稿" }));
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Título sugerido", description: "Descripción fiel",
      customFutureField: { keep: true }, listingCopySuggestion: null }));
  });

  it("sends no variant keys for a fixed bundle whose physical SKU is null", async () => {
    let requestBody: Record<string, unknown> | null = null;
    installFetch((url, init) => {
      if (url.includes("listing-copy")) {
        requestBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return dataResponse({ title: "Pack", description: "Texto", source_revision_id: "revision-1",
          packaging_id: "bundle-1", packaging_version: 4 });
      }
      throw new Error(`Unexpected API: ${url}`);
    });
    render(<PublishCopySection snapshot={snapshot({ packagingId: "bundle-1", packagingVersion: 4,
      selected: [{ internal_sku: null, sale_identity: "bundle-1-v4", variant_key: "component-variant-must-not-send" }] })}
      onChange={vi.fn()} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "生成文案建议" }));
    await screen.findByText("Texto");
    expect(requestBody).toMatchObject({ packaging_id: "bundle-1", packaging_version: 4, variant_keys: [] });
  });

  it("drops a late ML response after a manual edit without replacing the edited title", async () => {
    const onChange = vi.fn();
    const pending = deferred<Response>();
    installFetch((url) => url.includes("listing-copy") ? pending.promise : (() => { throw new Error(`Unexpected API: ${url}`); })());
    render(<PublishCopySection snapshot={snapshot()} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "生成文案建议" }));
    fireEvent.change(screen.getByLabelText("标题（es-CL）"), { target: { value: "Cambio manual" } });
    pending.resolve(dataResponse({ title: "Sugerencia tardía", description: "No aplicar", source_revision_id: "revision-1",
      packaging_id: null, packaging_version: null }));
    await screen.findByText(/文案已人工修改；旧建议将不会覆盖当前输入/);
    expect(screen.queryByText("No aplicar")).not.toBeInTheDocument();
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Cambio manual", description: "Texto manual" }));
  });

  it("invalidates a saved preview when packaging context changes before acceptance", async () => {
    const onChange = vi.fn();
    installFetch((url) => url.includes("listing-copy") ? dataResponse({ title: "Nuevo", description: "Texto nuevo",
      source_revision_id: "revision-1", packaging_id: null, packaging_version: null }) : (() => { throw new Error(`Unexpected API: ${url}`); })());
    const original = snapshot();
    const view = render(<PublishCopySection snapshot={original} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "生成文案建议" }));
    await screen.findByText("Texto nuevo");
    view.rerender(<PublishCopySection snapshot={{ ...original, packagingId: "new-pack", packagingVersion: 1 }} onChange={onChange} channel="mercado_libre" />);
    await screen.findByText(/商品、包装、类目或 SKU 已变化/);
    expect(screen.queryByText("Texto nuevo")).not.toBeInTheDocument();
  });

  it("drops a late AI response after the category changes", async () => {
    const onChange = vi.fn();
    const pending = deferred<Response>();
    installFetch((url) => url.includes("listing-copy") ? pending.promise : (() => { throw new Error(`Unexpected API: ${url}`); })());
    const original = snapshot();
    const view = render(<PublishCopySection snapshot={original} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "生成文案建议" }));
    view.rerender(<PublishCopySection snapshot={{ ...original, category: { category_id: "category-2", name: "Zapatos" } }}
      onChange={onChange} channel="mercado_libre" />);
    pending.resolve(dataResponse({ title: "Tardío", description: "No aplicar", source_revision_id: "revision-1",
      packaging_id: null, packaging_version: null }));
    await screen.findByText(/迟到建议已丢弃/);
    expect(screen.queryByText("No aplicar")).not.toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalledWith(expect.objectContaining({ listingCopySuggestion: expect.objectContaining({ title: "Tardío" }) }));
  });

  it("maps Paris description text and appends only matching revision/SKU measurement facts once", async () => {
    const onChange = vi.fn();
    let saved = snapshot({ category: { category_id: "family-1", name: "Mujer" },
      parisClassification: { category_id: "leaf-1", name: "Vestidos", path: "Mujer / Vestidos" },
      description: "Descripción base\n\n---\nGuía de tallas\nTalla M — Medidas en plano: Pecho: 50–52 cm" });
    const fetchMock = installFetch((url) => {
      if (url.includes("size-measurements")) return dataResponse({ revision_id: "revision-1", sku_options: [
        { internal_sku: "sku-1", style_name: "Modelo", variant_key: "variant-1", dimensions: "M", active: true },
      ], records: [
        { record_key: "measure-1", sku_refs: ["sku-1"], size_label: "M", measurement_type: "flat",
          values: [{ dimension: "chest", label_es: "Pecho", minimum: "50", maximum: "52", unit: "cm" }] },
        { record_key: "measure-2", sku_refs: ["sku-other"], size_label: "L", measurement_type: "flat",
          values: [{ dimension: "chest", label_es: "Pecho", minimum: "55", maximum: "55", unit: "cm" }] },
      ], ignored_new_field: true });
      if (url.includes("categories/family-1/attributes")) return dataResponse({ category_id: "family-1", attributes: [
        { attribute_id: "DESC_LONG", name: "Descripción larga", value_type: "text", required: false, hierarchy: null },
        { attribute_id: "BRAND", name: "Brand", value_type: "string", domain: ["brand-1"] },
        { attribute_id: "DESC_RO", name: "Descripción alternativa", value_type: "text", read_only: true },
      ] });
      if (url.includes("media-workspace")) return workspaceResponse();
      throw new Error(`Unexpected API: ${url}`);
    });
    const view = render(<PublishCopySection snapshot={saved} onChange={(next) => { saved = next; onChange(next); }} channel="paris" />);
    await screen.findByText(/Guía de tallas/);
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ parisDescriptionAttributeId: "DESC_LONG" })));
    view.rerender(<PublishCopySection snapshot={saved} onChange={(next) => { saved = next; onChange(next); }} channel="paris" />);
    expect(screen.getByLabelText("官方文本属性")).toHaveValue("DESC_LONG");
    expect(screen.getByLabelText("标题（es-CL）")).toHaveValue("Título original");
    expect(screen.getByLabelText("描述（es-CL）")).toHaveValue("Descripción base\n\n---\nGuía de tallas\nTalla M — Medidas en plano: Pecho: 50–52 cm");
    expect(screen.queryByText(/Talla L/)).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.map(([url]) => String(url))).toEqual(expect.arrayContaining([
      expect.stringContaining("size-measurements"), expect.stringContaining("categories/family-1/attributes"), expect.stringContaining("media-workspace"),
    ]));
    view.rerender(<PublishCopySection snapshot={saved} onChange={(next) => { saved = next; onChange(next); }} channel="paris" />);
    await waitFor(() => expect(screen.getByLabelText("描述（es-CL）")).toHaveValue("Descripción base\n\n---\nGuía de tallas\nTalla M — Medidas en plano: Pecho: 50–52 cm"));
  });

  it("keeps manual text and reports/retries a failed measurements read", async () => {
    let measurementCalls = 0;
    const onChange = vi.fn();
    installFetch((url) => {
      if (url.includes("size-measurements")) {
        measurementCalls += 1;
        return measurementCalls === 1 ? dataResponse({ error: { code: "internal_error" } }, 500)
          : dataResponse({ revision_id: "revision-1", records: [] });
      }
      if (url.includes("categories/family-1/attributes")) return dataResponse({ category_id: "family-1", attributes: [] });
      if (url.includes("media-workspace")) return workspaceResponse();
      throw new Error(`Unexpected API: ${url}`);
    });
    render(<PublishCopySection snapshot={snapshot({ category: { category_id: "family-1", name: "Mujer" } })}
      onChange={onChange} channel="paris" />);
    await screen.findByText(/服务暂时无法完成请求/);
    expect(screen.getByLabelText("描述（es-CL）")).toHaveValue("Texto manual");
    fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
    await screen.findByText(/没有与已选 SKU 匹配/);
    expect(measurementCalls).toBe(2);
    expect(onChange).not.toHaveBeenCalledWith(expect.objectContaining({ description: expect.stringContaining("Guía de tallas") }));
  });

  it("keeps an unknown saved official description field visible instead of replacing it", async () => {
    const onChange = vi.fn();
    installFetch((url) => {
      if (url.includes("size-measurements")) return dataResponse({ revision_id: "revision-1", records: [], sku_options: [] });
      if (url.includes("media-workspace")) return workspaceResponse();
      if (url.includes("categories/family-1/attributes")) return dataResponse({ category_id: "family-1", attributes: [
        { attribute_id: "DESC_NEW", name: "Descripción larga", value_type: "text", domain: null },
      ] });
      throw new Error(`Unexpected API: ${url}`);
    });
    const saved = snapshot({ category: { category_id: "family-1" }, parisDescriptionAttributeId: "DESC_OLD" });
    render(<PublishCopySection snapshot={saved} onChange={onChange} channel="paris" />);
    const select = await screen.findByLabelText("官方文本属性");
    expect(select).toHaveValue("DESC_OLD");
    expect(screen.getByRole("option", { name: /已保存的字段当前不可用/ })).toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalledWith(expect.objectContaining({ parisDescriptionAttributeId: "DESC_NEW" }));
    expect(onChange).not.toHaveBeenCalledWith(expect.objectContaining({ parisDescriptionAttributeId: "" }));
  });

  it("uses active workspace SKUs, normalizes one-size labels, and disambiguates same-size facts by style", async () => {
    const onChange = vi.fn();
    const styles = [
      { style_id: "a", name: "Modelo A", status: "active", variants: [
        { variant_id: "a-m", variant_key: "a-m", status: "active", internal_sku: "sku-a", dimensions: { size: "M", color: "Negro" } },
      ] },
      { style_id: "b", name: "Modelo B", status: "active", variants: [
        { variant_id: "b-m", variant_key: "b-m", status: "active", internal_sku: "sku-b", dimensions: { size: "M", color: "Negro" } },
      ] },
      { style_id: "one", name: "Modelo Único", status: "active", variants: [
        { variant_id: "one", variant_key: "one", status: "active", internal_sku: "sku-one", dimensions: { talla: "unica", color: "Rojo" } },
      ] },
      { style_id: "old", name: "Modelo antiguo", status: "archived", variants: [
        { variant_id: "old", variant_key: "old", status: "archived", internal_sku: "sku-old", dimensions: { size: "M", color: "Verde" } },
      ] },
    ];
    installFetch((url) => {
      if (url.includes("size-measurements")) return dataResponse({ revision_id: "revision-1", sku_options: [
        ...["sku-a", "sku-b", "sku-one"].map((internal_sku) => ({ internal_sku, style_name: "", variant_key: internal_sku, dimensions: "", active: true })),
        { internal_sku: "sku-old", style_name: "", variant_key: "old", dimensions: "", active: false },
      ], records: [
        { record_key: "m-a", sku_refs: ["sku-a"], size_label: "M", measurement_type: "flat",
          values: [{ label_es: "Pecho", minimum: "50", maximum: "50", unit: "cm" }] },
        { record_key: "m-b", sku_refs: ["sku-b"], size_label: "M", measurement_type: "flat",
          values: [{ label_es: "Pecho", minimum: "52", maximum: "52", unit: "cm" }] },
        { record_key: "m-one", sku_refs: ["sku-one"], size_label: "one_size", measurement_type: "body",
          values: [{ label_es: "Altura", minimum: "160", maximum: "170", unit: "cm" }] },
        { record_key: "m-old", sku_refs: ["sku-old"], size_label: "M", measurement_type: "flat",
          values: [{ label_es: "Pecho", minimum: "99", maximum: "99", unit: "cm" }] },
      ] });
      if (url.includes("media-workspace")) return workspaceResponse(styles);
      if (url.includes("categories/family-1/attributes")) return dataResponse({ category_id: "family-1", attributes: [] });
      throw new Error(`Unexpected API: ${url}`);
    });
    render(<ControlledCopy value={snapshot({ category: { category_id: "family-1" }, selected: [
      { internal_sku: "sku-a", variant_key: "a-m" }, { internal_sku: "sku-b", variant_key: "b-m" },
      { internal_sku: "sku-one", variant_key: "one" }, { internal_sku: "sku-old", variant_key: "old" },
    ] })} onChange={onChange} channel="paris" />);
    const guide = await screen.findByText(/Guía de tallas/);
    await waitFor(() => expect((screen.getByLabelText("描述（es-CL）") as HTMLTextAreaElement).value).toContain("Talla M"));
    const description = (screen.getByLabelText("描述（es-CL）") as HTMLTextAreaElement).value;
    expect(description).toContain("Talla M (Modelo A / Negro) — Medidas en plano: Pecho: 50 cm");
    expect(description).toContain("Talla M (Modelo B / Negro) — Medidas en plano: Pecho: 52 cm");
    expect(description).toContain("Talla única — Medidas corporales: Altura: 160–170 cm");
    expect(description).not.toContain("99 cm");
    expect(guide).toBeInTheDocument();
  });

  it("isolates a pending measurement read when the Paris account changes", async () => {
    const oldMeasurement = deferred<Response>();
    let measurementCalls = 0;
    const fetchMock = installFetch((url) => {
      if (url.includes("size-measurements")) {
        measurementCalls += 1;
        if (measurementCalls > 1) return dataResponse({ revision_id: "revision-1", sku_options: [
          { internal_sku: "sku-1", style_name: "Modelo", variant_key: "variant-1", dimensions: "M", active: true },
        ], records: [{ record_key: "current", sku_refs: ["sku-1"], size_label: "M", measurement_type: "flat",
          values: [{ label_es: "Pecho", minimum: "52", maximum: "52", unit: "cm" }] }] });
        return oldMeasurement.promise;
      }
      if (url.includes("media-workspace")) return workspaceResponse();
      if (url.includes("categories/family-1/attributes")) return dataResponse({ category_id: "family-1", attributes: [] });
      throw new Error(`Unexpected API: ${url}`);
    });
    const initial = snapshot({ category: { category_id: "family-1" } });
    const onChange = vi.fn();
    const view = render(<ControlledCopy value={initial} onChange={onChange} channel="paris" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const accountFetch = fetchMock.mock.calls.find(([url]) => String(url).includes("size-measurements"));
    expect(accountFetch).toBeDefined();
    view.rerender(<ControlledCopy value={{ ...initial, accountKey: "account-2" }} onChange={onChange} channel="paris" />);
    await waitFor(() => expect((screen.getByLabelText("描述（es-CL）") as HTMLTextAreaElement).value).toContain("Pecho: 52 cm"));
    expect(measurementCalls).toBe(2);
    oldMeasurement.resolve(dataResponse({ revision_id: "revision-1", sku_options: [
      { internal_sku: "sku-1", style_name: "Modelo", variant_key: "variant-1", dimensions: "M", active: true },
    ], records: [{ record_key: "stale", sku_refs: ["sku-1"], size_label: "M", measurement_type: "flat",
      values: [{ label_es: "Pecho", minimum: "99", maximum: "99", unit: "cm" }] }] }));
    await new Promise((resolve) => window.setTimeout(resolve, 0));
    expect((screen.getByLabelText("描述（es-CL）") as HTMLTextAreaElement).value).toContain("Pecho: 52 cm");
    expect((screen.getByLabelText("描述（es-CL）") as HTMLTextAreaElement).value).not.toContain("99 cm");
  });

  it("does not call onChange for Paris metadata while read-only", async () => {
    const onChange = vi.fn();
    installFetch((url) => url.includes("size-measurements")
      ? dataResponse({ revision_id: "revision-1", records: [], sku_options: [] })
      : url.includes("media-workspace") ? workspaceResponse()
        : dataResponse({ category_id: "family-1", attributes: [{ attribute_id: "DESC", name: "Descripción", value_type: "text" }] }));
    render(<PublishCopySection snapshot={snapshot({ category: { category_id: "family-1", name: "Mujer" } })}
      onChange={onChange} channel="paris" disabled />);
    await screen.findByLabelText("官方文本属性");
    expect(onChange).not.toHaveBeenCalled();
  });
});
