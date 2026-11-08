import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ProductStructurePage } from "./ProductStructurePage";

const key = "p-structure-sync";
const sha1 = "a".repeat(64);
const sha2 = "b".repeat(64);
const optionStyle = { style_id: "s1", style_key: "ST-1", name: "Rayas", status: "active", variants: [
  { variant_id: "v1", variant_key: "V-1", name: "Azul M", status: "active", color: "azul", size: "M" },
] };
const options = (revision: string) => ({ data: { revision_id: revision, styles: [optionStyle], dimensions: [
  { key: "color", usage: "required", required: true, options: ["azul"] },
  { key: "size", usage: "optional", required: false, options: ["M"] },
], fields: [] } });
const workspace = (revision: string) => {
  const variants = [{ variant_id: "v1", variant_key: "V-1", name: "Azul M", status: "active", dimensions: { color: "azul", size: "M" },
    internal_sku: "SKU-1", detail_media: [{ sha256: sha1, filename: "detail.png" }] }];
  if (revision === "rev-2") variants.push({ variant_id: "v2", variant_key: "V-2", name: "Azul L", status: "active", dimensions: { color: "azul", size: "L" },
    internal_sku: "SKU-2", detail_media: [{ sha256: sha1, filename: "detail.png" }] });
  return { data: { product_key: key, product_name: "Synthetic product", product_status: "active", product_type_key: "clothing",
    revision_id: revision, revision_number: 1, style_count: 1, variant_count: variants.length, active_variant_count: variants.length,
    styles: [{ ...optionStyle, variants }] } };
};
const heroes = { data: [{ hero_version_id: "hero-1", product_key: key, version_name: "READY portada", status: "ready",
  created_at: "2026-10-01T00:00:00Z", updated_at: "2026-10-01T00:00:00Z", bindings: [{ variant_id: "v1", sha256: sha2 }] }] };
const configureResult = { data: { revision_id: "rev-2", assignments: [
  { source_variant_id: "v1", variant_id: "v1", internal_sku: "SKU-1", size: "M" },
  { source_variant_id: "v1", variant_id: "v2", internal_sku: "SKU-2", size: "L" },
], hero_version_id: "hero-size-2", replayed: false, created_count: 1, reused_count: 1, retired_count: 0, no_op: false } };

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); document.head.innerHTML = ""; sessionStorage.clear(); });

describe("ProductStructurePage Revision coordination", () => {
  it("reloads all mounted sibling sections after a size write without changing the frozen CAS contract", async () => {
    document.head.innerHTML = '<meta name="app-role" content="editor"><meta name="app-actor" content="editor-1"><meta name="csrf-token" content="synthetic">';
    let revision = "rev-1";
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (url.endsWith("/structure/options")) return new Response(JSON.stringify(options(revision)), { status: 200 });
      if (url.endsWith("/media-workspace")) return new Response(JSON.stringify(workspace(revision)), { status: 200 });
      if (url.endsWith("/hero-versions")) return new Response(JSON.stringify(revision === "rev-2" ? { data: [{ ...heroes.data[0], hero_version_id: "hero-size-2", bindings: [{ variant_id: "v1", sha256: sha2 }, { variant_id: "v2", sha256: sha2 }] }] } : heroes), { status: 200 });
      if (url.endsWith("/gallery")) return new Response(JSON.stringify({ data: [] }), { status: 200 });
      if (url.endsWith("/structure/configure-sizes") && init.method === "POST") {
        expect(JSON.parse(String(init.body))).toEqual({ expected_revision_id: "rev-1", source_variant_ids: ["v1"], sizes: ["M", "L"],
          hero_version_id: "hero-1", source_colors: {}, retire_variant_ids: [] });
        revision = "rev-2";
        return new Response(JSON.stringify(configureResult), { status: 200 });
      }
      throw new Error(`Unexpected request ${url} ${init.method ?? "GET"}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MemoryRouter><ProductStructurePage productKey={key} /></MemoryRouter>);
    expect(screen.getByRole("link", { name: "返回商品资料" })).toHaveAttribute("href", `/products/${encodeURIComponent(key)}`);
    expect(screen.getByRole("main")).toHaveAttribute("id", "main");
    await screen.findAllByText("Revision rev-1");
    await screen.findByText(/商品版本 rev-1/);
    const textarea = await screen.findByPlaceholderText("S M L XL 2XL");
    fireEvent.change(textarea, { target: { value: "M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));

    await screen.findByText("最近保存版本：rev-2");
    await screen.findAllByText("Revision rev-2");
    await screen.findByText(/商品版本 rev-2/);
    await waitFor(() => {
      expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/structure/options")).length).toBeGreaterThanOrEqual(4);
      expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/media-workspace")).length).toBeGreaterThanOrEqual(5);
    });
    expect((screen.getByPlaceholderText("S M L XL 2XL") as HTMLTextAreaElement).value).toBe("M L");
    expect(screen.queryByRole("group", { name: "确认尺码配置" })).not.toBeInTheDocument();
  });
});
