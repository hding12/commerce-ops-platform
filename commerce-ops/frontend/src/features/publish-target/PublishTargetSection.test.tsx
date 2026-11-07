import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import { PublishTargetSection, type SelectionCache } from "./PublishTargetSection";
import { publishTargetIssues } from "./targetDomain";
import { parseHeroes, parsePackagings, parseWorkspace } from "./targetSchema";

const workspacePayload = {
  data: {
    product_key: "product-1", product_name: "Vestido de prueba", revision_id: "revision-4",
    revision_number: 4, product_status: "active", product_type_key: "clothing",
    styles: [
      { style_id: "style-1", style_key: "style-azul", name: "Azul", status: "active", variants: [
        { variant_id: "variant-a", variant_key: "blue-s", status: "active", internal_sku: "SKU-A", dimensions: { color: "Azul", size: "S" } },
        { variant_id: "variant-b", variant_key: "blue-m", status: "active", internal_sku: "SKU-B", dimensions: { color: "Azul", size: "M" } },
        { variant_id: "variant-old", variant_key: "blue-l", status: "archived", internal_sku: "SKU-OLD", dimensions: { color: "Azul", size: "L" } },
      ] },
      { style_id: "style-archived", style_key: "old", name: "旧款", status: "archived", variants: [
        { variant_id: "variant-hidden", variant_key: "hidden", status: "active", internal_sku: "SKU-HIDDEN", dimensions: {} },
      ] },
    ],
  },
};
const heroPayload = { data: [
  { hero_version_id: "hero-all", product_key: "product-1", version_name: "ML 主图", status: "ready", created_at: "2026-10-20T00:00:00Z", bindings: [
    { variant_id: "variant-a", sha256: "a".repeat(64) }, { variant_id: "variant-b", sha256: "b".repeat(64) },
  ] },
  { hero_version_id: "hero-a", product_key: "product-1", version_name: "单 SKU 主图", status: "ready", created_at: "2026-10-21T00:00:00Z", bindings: [
    { variant_id: "variant-a", sha256: "c".repeat(64) },
  ] },
  { hero_version_id: "hero-draft", product_key: "product-1", version_name: "草稿图", status: "draft", bindings: [] },
] };
const packagingPayload = { data: {
  product_key: "product-1", current_product_revision_id: "revision-4",
  items: [
    { kind: "uniform", packaging_id: "pkg-3", product_key: "product-1", units_per_sale: 3,
      internal_skus: ["SKU-A", "SKU-B"], hero_version_id: "hero-all", active: true, version: 2,
      unit_basis_revision_id: "revision-3", basis_evidence: { source: "user_confirmation" } },
    { kind: "fixed_bundle", packaging_id: "bundle-1", product_key: "product-1", version: 7,
      name: "Kit mixto", components: [{ internal_sku: "SKU-A", quantity: 2 }, { internal_sku: "SKU-B", quantity: 1 }],
      units_per_sale: 3, internal_skus: ["SKU-A", "SKU-B"], hero_sha256: "d".repeat(64),
      detail_sha256s: ["e".repeat(64)], active: true, publish_readiness: { ready: true, issues: [] } },
  ],
} };

function response(payload: unknown): Response {
  return new Response(JSON.stringify(payload), { status: 200, headers: { "Content-Type": "application/json" } });
}

function mockReads() {
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = String(input);
    if (url.endsWith("/media-workspace")) return response(workspacePayload);
    if (url.endsWith("/sales-packagings")) return response(packagingPayload);
    if (url.endsWith("/hero-versions")) return response(heroPayload);
    throw new Error(`Unexpected request ${url}`);
  });
}

function snapshot(overrides: Record<string, unknown> = {}): PublishDraftSnapshot {
  return { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", ...overrides } as PublishDraftSnapshot;
}

function Harness({ initial, channel = "mercado_libre", disabled = false, onChange, onStalenessChange }: {
  initial: PublishDraftSnapshot; channel?: string; disabled?: boolean; onChange: (next: PublishDraftSnapshot) => void;
  onStalenessChange?: (state: "checking" | "current" | "stale" | "error", key: string) => void;
}) {
  const [current, setCurrent] = useState(initial);
  return <PublishTargetSection snapshot={current} channel={channel} disabled={disabled} onStalenessChange={onStalenessChange} onChange={(next) => {
    onChange(next);
    setCurrent(next);
  }} />;
}

describe("publish target schemas and identities", () => {
  beforeEach(() => vi.restoreAllMocks());

  it("parses existing {data} DTOs and excludes archived/inactive SKUs", () => {
    const workspace = parseWorkspace(workspacePayload);
    expect(workspace.revision_id).toBe("revision-4");
    expect(workspace.styles[0]?.variants[0]?.internal_sku).toBe("SKU-A");
    expect(parsePackagings(packagingPayload, "product-1").items).toHaveLength(2);
    expect(parseHeroes(heroPayload, "product-1").map((hero) => hero.status)).toEqual(["ready", "ready", "draft"]);
  });

  it("defaults a new target to active SKUs and a covering READY hero only", async () => {
    mockReads();
    const onChange = vi.fn();
    render(<Harness initial={snapshot()} onChange={onChange} />);
    await screen.findByRole("checkbox", { name: /SKU-A/ });
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    const next = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect((next.selected as Array<Record<string, unknown>>).map((member) => member.internal_sku)).toEqual(["SKU-A", "SKU-B"]);
    expect(next.heroRef).toBe("hero-all");
    expect(next.revisionId).toBe("revision-4");
    expect(screen.queryByRole("checkbox", { name: /SKU-OLD/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /SKU-HIDDEN/ })).not.toBeInTheDocument();
  });

  it("retains price and quantity when a draft SKU is unchecked and rechecked", async () => {
    mockReads();
    const onChange = vi.fn();
    const saved = snapshot({ selected: [
      { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "variant-a", variant_key: "blue-s", price: "12990", qty: "2", units: "1" },
      { internal_sku: "SKU-B", sale_identity: "SKU-B", variant_id: "variant-b", variant_key: "blue-m", price: "14990", qty: "3", units: "1" },
    ], heroRef: "hero-all" });
    render(<Harness initial={saved} onChange={onChange} />);
    const skuA = await screen.findByRole("checkbox", { name: /SKU-A/ });
    fireEvent.click(skuA);
    const removed = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect((removed.selected as Array<Record<string, unknown>>).map((member) => member.internal_sku)).toEqual(["SKU-B"]);
    fireEvent.click(skuA);
    const restored = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect((restored.selected as Array<Record<string, unknown>>).find((member) => member.internal_sku === "SKU-A"))
      .toMatchObject({ price: "12990", qty: "2" });
  });

  it.each([
    {
      context: "draft ID",
      firstDraftId: "draft-1",
      nextDraftId: "draft-2",
      firstSnapshot: snapshot({ selected: [
        { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "variant-a", variant_key: "blue-s", price: "10050", qty: "3", units: "1" },
      ] }),
      nextSnapshot: snapshot({ selected: [] }),
    },
    {
      context: "account key",
      firstDraftId: "draft-1",
      nextDraftId: "draft-1",
      firstSnapshot: snapshot({ selected: [
        { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "variant-a", variant_key: "blue-s", price: "10050", qty: "3", units: "1" },
      ] }),
      nextSnapshot: snapshot({ accountKey: "account-2", selected: [] }),
    },
    {
      context: "packaging version",
      firstDraftId: "draft-1",
      nextDraftId: "draft-1",
      firstSnapshot: snapshot({ packagingId: "pkg-3", packagingVersion: 2, selected: [
        { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "variant-a", variant_key: "blue-s", price: "10050", qty: "3", units: "3" },
      ] }),
      nextSnapshot: snapshot({ packagingId: "pkg-3", packagingVersion: 3, selected: [] }),
    },
  ])("does not restore an unchecked SKU after remount in a different $context", async ({ firstDraftId, nextDraftId, firstSnapshot, nextSnapshot }) => {
    mockReads();
    const cache: SelectionCache = new Map();
    const onRemove = vi.fn();
    const first = render(<PublishTargetSection snapshot={firstSnapshot} channel="mercado_libre" draftId={firstDraftId}
      selectionCache={cache} onChange={onRemove} />);
    const firstSku = await screen.findByRole("checkbox", { name: /SKU-A/ });
    fireEvent.click(firstSku);
    expect(onRemove.mock.lastCall?.[0].selected).toEqual([]);
    first.unmount();

    const onReselect = vi.fn();
    render(<PublishTargetSection snapshot={nextSnapshot} channel="mercado_libre" draftId={nextDraftId}
      selectionCache={cache} onChange={onReselect} />);
    const nextSku = await screen.findByRole("checkbox", { name: /SKU-A/ });
    fireEvent.click(nextSku);
    const selected = (onReselect.mock.lastCall?.[0].selected as Array<Record<string, unknown>>);
    expect(selected).toHaveLength(1);
    expect(selected[0]).toMatchObject({ internal_sku: "SKU-A", price: "", qty: "1" });
  });

  it("restores an unchecked SKU after remount in the same draft context", async () => {
    mockReads();
    const cache: SelectionCache = new Map();
    const initial = snapshot({ selected: [
      { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "variant-a", variant_key: "blue-s", price: "10050", qty: "3", units: "1" },
    ] });
    const onRemove = vi.fn();
    const first = render(<PublishTargetSection snapshot={initial} channel="mercado_libre" draftId="draft-1"
      selectionCache={cache} onChange={onRemove} />);
    const firstSku = await screen.findByRole("checkbox", { name: /SKU-A/ });
    fireEvent.click(firstSku);
    const deselected = onRemove.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(deselected.selected).toEqual([]);
    first.unmount();

    const onReselect = vi.fn();
    render(<PublishTargetSection snapshot={deselected} channel="mercado_libre" draftId="draft-1"
      selectionCache={cache} onChange={onReselect} />);
    const nextSku = await screen.findByRole("checkbox", { name: /SKU-A/ });
    fireEvent.click(nextSku);
    const selected = (onReselect.mock.lastCall?.[0].selected as Array<Record<string, unknown>>);
    expect(selected[0]).toMatchObject({ internal_sku: "SKU-A", price: "10050", qty: "3" });
  });

  it("keeps revision drift visible and blocks edits without rewriting the saved revision", async () => {
    mockReads();
    const onChange = vi.fn();
    render(<Harness initial={snapshot({ revisionId: "revision-3", selected: [
      { internal_sku: "SKU-GONE", sale_identity: "SKU-GONE", price: "123", qty: "2" },
    ] })} onChange={onChange} />);
    expect(await screen.findByText(/草稿基于 Revision revision-3/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "移除此成员" })).not.toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("requires explicit target review after revision drift and clears stale price, quantity, and hero", async () => {
    mockReads();
    const onChange = vi.fn();
    const onStalenessChange = vi.fn();
    render(<Harness channel="mercado_libre" onChange={onChange} onStalenessChange={onStalenessChange}
      initial={snapshot({ revisionId: "revision-3", packagingId: "pkg-3", packagingVersion: 1, title: "人工标题", description: "人工描述",
        attributes: { "attribute-1": "人工属性" }, heroRef: "hero-old", selected: [
        { internal_sku: "SKU-A", sale_identity: "SKU-A", price: "1000", qty: "2" },
        { internal_sku: "SKU-GONE", sale_identity: "SKU-GONE", price: "2000", qty: "3" },
      ] })} />);
    expect(await screen.findByRole("button", { name: "按当前资料重新复核" })).toBeEnabled();
    await waitFor(() => expect(onStalenessChange).toHaveBeenCalledWith("stale", expect.any(String)));
    fireEvent.click(screen.getByRole("button", { name: "按当前资料重新复核" }));
    const dialog = screen.getByRole("alertdialog", { name: "确认按当前商品资料重建草稿目标" });
    expect(dialog).toHaveTextContent("Product Revision：revision-3 → revision-4");
    expect(dialog).toHaveTextContent("销售包装：pkg-3 · v1 → pkg-3 · v2");
    expect(dialog).toHaveTextContent("保留 SKU：SKU-A");
    expect(dialog).toHaveTextContent("移除 SKU：SKU-GONE");
    expect(dialog).toHaveTextContent("售价、数量及主图");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "按当前资料重新复核" }));
    fireEvent.click(screen.getByRole("button", { name: "确认并重建目标" }));
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    const next = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(next).toMatchObject({ revisionId: "revision-4", heroRef: "", title: "人工标题",
      description: "人工描述", attributes: { "attribute-1": "人工属性" } });
    expect(next.selected).toEqual([{ internal_sku: "SKU-A", sale_identity: "SKU-A", price: "", qty: "", units: "3" }]);
    await waitFor(() => expect(onStalenessChange).toHaveBeenCalledWith("current", expect.any(String)));
  });

  it("keeps target review blocked when the packaging catalog is from another Product Revision", async () => {
    const onChange = vi.fn();
    const stalePackagingPayload = { ...packagingPayload, data: {
      ...packagingPayload.data, current_product_revision_id: "revision-3",
    } };
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/media-workspace")) return response(workspacePayload);
      if (url.endsWith("/sales-packagings")) return response(stalePackagingPayload);
      if (url.endsWith("/hero-versions")) return response(heroPayload);
      throw new Error(`Unexpected request ${url}`);
    });
    render(<Harness initial={snapshot({ revisionId: "revision-3", packagingId: "pkg-3", packagingVersion: 1,
      selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", price: "1200", qty: "2" }] })} onChange={onChange} />);
    expect(await screen.findByText(/销售包装目录与商品工作区读取时的 Revision 不一致/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "按当前资料重新复核" })).toBeDisabled();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("keeps a saved packaging ID without an exact version visible for review", async () => {
    mockReads();
    const saved = snapshot({ packagingId: "pkg-3", selected: [], heroRef: "hero-all" });
    render(<Harness initial={saved} onChange={vi.fn()} />);
    const selector = await screen.findByRole("combobox", { name: "每个计划选择一种销售方式" });
    expect(selector).toHaveValue("saved-unavailable");
    expect(screen.getByText(/原包装待核对/)).toBeInTheDocument();
    expect(screen.getByText(/包装 ID \/ 版本暂不在当前目录中/)).toBeInTheDocument();
  });

  it("does not initialize while disabled and applies safe initialization when editing resumes", async () => {
    mockReads();
    const onChange = vi.fn();
    const initial = snapshot();
    const view = render(<PublishTargetSection snapshot={initial} onChange={onChange} channel="mercado_libre" disabled />);
    await screen.findByRole("checkbox", { name: /SKU-A/ });
    expect(onChange).not.toHaveBeenCalled();
    view.rerender(<PublishTargetSection snapshot={initial} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(1));
    expect((onChange.mock.lastCall?.[0] as PublishDraftSnapshot).revisionId).toBe("revision-4");
  });

  it("ignores a late old-product response after the target context changes", async () => {
    const oldWorkspacePayload = workspacePayload;
    const product2Workspace = { data: { ...workspacePayload.data, product_key: "product-2", revision_id: "revision-9",
      styles: [{ style_id: "style-2", style_key: "only", name: "Nuevo", status: "active", variants: [
        { variant_id: "variant-c", variant_key: "c", status: "active", internal_sku: "SKU-C", dimensions: { size: "C" } },
      ] }] } };
    let resolveOldWorkspace: ((value: Response) => void) | undefined;
    let oldWorkspaceStarted = false;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("product-1/media-workspace")) {
        oldWorkspaceStarted = true;
        return new Promise((resolve) => { resolveOldWorkspace = resolve; });
      }
      if (url.includes("product-2/media-workspace")) return Promise.resolve(response(product2Workspace));
      if (url.includes("product-1/sales-packagings")) return Promise.resolve(response(packagingPayload));
      if (url.includes("product-1/hero-versions")) return Promise.resolve(response(heroPayload));
      if (url.includes("product-2/sales-packagings")) return Promise.resolve(response({ data: { product_key: "product-2", current_product_revision_id: "revision-9", items: [] } }));
      if (url.includes("product-2/hero-versions")) return Promise.resolve(response({ data: [] }));
      throw new Error(`Unexpected request ${url}`);
    });
    const onChange = vi.fn();
    const initial = snapshot();
    const view = render(<PublishTargetSection snapshot={initial} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(oldWorkspaceStarted).toBe(true));
    const nextTarget = snapshot({ productKey: "product-2", revisionId: "revision-9" });
    view.rerender(<PublishTargetSection snapshot={nextTarget} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(1));
    expect(onChange.mock.lastCall?.[0]).toMatchObject({ productKey: "product-2", revisionId: "revision-9" });
    resolveOldWorkspace?.(response(oldWorkspacePayload));
    await new Promise((resolve) => window.setTimeout(resolve, 0));
    expect(onChange).toHaveBeenCalledTimes(1);
  });

  it("does not restore a cached SKU price into a different product context with the same SKU token", async () => {
    const product2Workspace = { data: { ...workspacePayload.data, product_key: "product-2", revision_id: "revision-9",
      styles: [{ style_id: "style-2", style_key: "new", name: "Nuevo", status: "active", variants: [
        { variant_id: "variant-new", variant_key: "new", status: "active", internal_sku: "SKU-A", dimensions: {} },
      ] }] } };
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("product-1/media-workspace")) return Promise.resolve(response(workspacePayload));
      if (url.includes("product-1/sales-packagings")) return Promise.resolve(response(packagingPayload));
      if (url.includes("product-1/hero-versions")) return Promise.resolve(response(heroPayload));
      if (url.includes("product-2/media-workspace")) return Promise.resolve(response(product2Workspace));
      if (url.includes("product-2/sales-packagings")) return Promise.resolve(response({ data: { product_key: "product-2", current_product_revision_id: "revision-9", items: [] } }));
      if (url.includes("product-2/hero-versions")) return Promise.resolve(response({ data: [] }));
      throw new Error(`Unexpected request ${url}`);
    });
    const onChange = vi.fn();
    const initial = snapshot({ selected: [
      { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "variant-a", variant_key: "blue-s", price: "19000", qty: "4", units: "1" },
    ] });
    const view = render(<PublishTargetSection snapshot={initial} onChange={onChange} channel="mercado_libre" />);
    const oldSku = await screen.findByRole("checkbox", { name: /SKU-A/ });
    fireEvent.click(oldSku);
    view.rerender(<PublishTargetSection snapshot={snapshot({ productKey: "product-2", revisionId: "revision-9", selected: [] })}
      onChange={onChange} channel="mercado_libre" />);
    const newSku = await screen.findByRole("checkbox", { name: /SKU-A/ });
    fireEvent.click(newSku);
    const selected = (onChange.mock.lastCall?.[0] as PublishDraftSnapshot).selected as Array<Record<string, unknown>>;
    expect(selected[0]).toMatchObject({ internal_sku: "SKU-A", variant_id: "variant-new", price: "", qty: "1" });
  });

  it("validates selected hero coverage and locks a homogeneous package hero", async () => {
    mockReads();
    const onChange = vi.fn();
    const saved = snapshot({ selected: [
      { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "variant-a", variant_key: "blue-s", price: "", qty: "1", units: "3" },
      { internal_sku: "SKU-B", sale_identity: "SKU-B", variant_id: "variant-b", variant_key: "blue-m", price: "", qty: "1", units: "3" },
    ], packagingId: "pkg-3", packagingVersion: 2, heroRef: "hero-a" });
    render(<Harness initial={saved} onChange={onChange} channel="paris" />);
    expect(await screen.findByText(/没有覆盖全部已选 SKU/)).toBeInTheDocument();
    expect(screen.getByLabelText("由销售包装绑定")).toBeDisabled();
    expect(screen.getByRole("combobox", { name: /由销售包装绑定/ })).toHaveValue("hero-all");
  });

  it("restores fixed bundle sale identity and package-owned media without assigning a component SKU", async () => {
    mockReads();
    const saved = snapshot({ packagingId: "bundle-1", packagingVersion: 7,
      selected: [{ internal_sku: null, sale_identity: "bundle-1-v7", price: "", qty: "1", units: "3" }], heroRef: "" });
    const onChange = vi.fn();
    render(<Harness initial={saved} onChange={onChange} channel="paris" />);
    expect(await screen.findByRole("heading", { name: "Kit mixto" })).toBeInTheDocument();
    expect(screen.getByText("bundle-1-v7")).toBeInTheDocument();
    expect(screen.getByText("组合图片已就绪")).toBeInTheDocument();
    expect(publishTargetIssues(saved, {
      key: "fixture", workspace: parseWorkspace(workspacePayload), packagings: parsePackagings(packagingPayload, "product-1").items,
      packagingRevisionId: "revision-4", heroes: parseHeroes(heroPayload, "product-1"),
    })).toEqual([]);
  });

  it("requires explicit confirmation before changing package and serializes only legacy snapshot fields", async () => {
    mockReads();
    const onChange = vi.fn();
    const saved = snapshot({ selected: [
      { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "variant-a", variant_key: "blue-s", price: "19000", qty: "4", units: "1" },
      { internal_sku: "SKU-B", sale_identity: "SKU-B", variant_id: "variant-b", variant_key: "blue-m", price: "20000", qty: "5", units: "1" },
    ], heroRef: "hero-all", variationDims: ["SIZE"], variationAttributes: { "SKU-A": { SIZE: "S" } },
      variationAttributeSources: { "SKU-A": { SIZE: "manual" } } });
    render(<Harness initial={saved} onChange={onChange} channel="paris" />);
    const selector = await screen.findByRole("combobox", { name: "每个计划选择一种销售方式" });
    fireEvent.change(selector, { target: { value: "bundle-1\u001f7" } });
    expect(screen.getByRole("alertdialog", { name: "确认更换销售方式" })).toBeInTheDocument();
    expect(selector).toHaveValue("");
    fireEvent.click(screen.getByRole("button", { name: "保留当前方式" }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    fireEvent.change(selector, { target: { value: "bundle-1\u001f7" } });
    fireEvent.click(screen.getByRole("button", { name: "确认更换" }));
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    const next = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(next).toMatchObject({ accountKey: "account-1", productKey: "product-1", packagingId: "bundle-1", packagingVersion: 7,
      heroRef: "", modeValue: "one_listing_per_sku", variationDims: [], variationAttributes: {}, variationAttributeSources: {} });
    expect(next).not.toHaveProperty("packagingKind");
    expect(next.selected).toEqual([{ internal_sku: null, sale_identity: "bundle-1-v7", variant_key: null,
      price: "", qty: "1", units: "3" }]);
  });
});
