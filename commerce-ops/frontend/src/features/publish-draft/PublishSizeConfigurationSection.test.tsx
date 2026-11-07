import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PublishDraftSnapshot } from "./draftSchema";
import { PublishSizeConfigurationSection } from "./PublishSizeConfigurationSection";

const initial: PublishDraftSnapshot = {
  version: 1,
  accountKey: "account-1",
  productKey: "product-1",
  revisionId: "revision-4",
  title: "Título manual",
  description: "Descripción manual",
  categoryAttributes: { COLOR: "blue" },
  selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "v-1", variant_key: "small", price: "15990", qty: "2", units: "1" }],
  parisPricing: { selectedStorePriceIds: ["store-1"], priceOverrides: { "store-1": { "SKU-A": "15990" } } },
  unknown_extension: { keep: true },
};

const mediaHash = "a".repeat(64);
function workspace(revision: string, includeLarge = false, includeOther = false, omitSource = false, includeNewSize = false) {
  const variants = [{ variant_id: "v-1", variant_key: "azul-m", name: "Azul M", status: "active", internal_sku: "SKU-A",
    dimensions: { color: "Azul", size: "M" }, detail_media: [{ sha256: mediaHash, filename: "azul.jpg" }] }];
  if (omitSource) variants.splice(0, 1);
  if (includeLarge) variants.push({ variant_id: "v-2", variant_key: "azul-l", name: "Azul L", status: "active", internal_sku: "SKU-B",
    dimensions: { color: "Azul", size: "L" }, detail_media: [{ sha256: mediaHash, filename: "azul.jpg" }] });
  if (includeOther) variants.push({ variant_id: "v-3", variant_key: "rojo-s", name: "Rojo S", status: "active", internal_sku: "SKU-C",
    dimensions: { color: "Rojo", size: "S" }, detail_media: [{ sha256: mediaHash, filename: "rojo.jpg" }] });
  if (includeNewSize) variants.push({ variant_id: "v-4", variant_key: "azul-s", name: "Azul S", status: "active", internal_sku: "SKU-D",
    dimensions: { color: "Azul", size: "S" }, detail_media: [{ sha256: mediaHash, filename: "azul.jpg" }] });
  return { data: { product_key: "product-1", revision_id: revision, styles: [
    { style_id: "style-1", style_key: "default", name: "Azul", status: "active", variants },
  ] } };
}

const sourceHeroVersions = { data: [{ product_key: "product-1", hero_version_id: "hero-1", version_name: "Portada azul", status: "ready",
  bindings: [{ variant_id: "v-1", sha256: mediaHash }] }] };

function installApi(deferPost = false, retireSource = false) {
  let revision = "revision-4";
  let hasLarge = false;
  const writes: Array<{ body: Record<string, unknown>; key: string | null }> = [];
  let releasePost: (() => void) | null = null;
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    if (url.endsWith("/media-workspace")) return new Response(JSON.stringify(workspace(revision, hasLarge, hasLarge, retireSource && hasLarge, retireSource && hasLarge)), { status: 200,
      headers: { "Content-Type": "application/json" } });
    if (url.endsWith("/hero-versions")) {
      const heroes = hasLarge
        ? { data: [{ product_key: "product-1", hero_version_id: "hero-size-2", version_name: "Portada con talles", status: "ready",
          bindings: (retireSource
            ? ["v-2", "v-3", "v-4"]
            : ["v-1", "v-2", "v-3"]).map((variant_id) => ({ variant_id, sha256: mediaHash })) }] }
        : sourceHeroVersions;
      return new Response(JSON.stringify(heroes), { status: 200,
      headers: { "Content-Type": "application/json" } });
    }
    if (url.endsWith("/structure/configure-sizes") && init?.method === "POST") {
      writes.push({ body: JSON.parse(String(init.body)) as Record<string, unknown>, key: new Headers(init.headers).get("Idempotency-Key") });
      revision = "revision-5"; hasLarge = true;
      const assignments = retireSource
        ? [{ source_variant_id: "v-1", variant_id: "v-4", internal_sku: "SKU-D", size: "S" }]
        : [{ source_variant_id: "v-1", variant_id: "v-1", internal_sku: "SKU-A", size: "M" },
          { source_variant_id: "v-1", variant_id: "v-2", internal_sku: "SKU-B", size: "L" }];
      const response = new Response(JSON.stringify({ data: { revision_id: revision, assignments,
        hero_version_id: "hero-size-2", created_count: 1, reused_count: retireSource ? 0 : 1, retired_count: retireSource ? 1 : 0,
        no_op: false, replayed: false } }), {
        status: 200, headers: { "Content-Type": "application/json" },
      });
      if (deferPost) return new Promise<Response>((resolve) => { releasePost = () => resolve(response); });
      return response;
    }
    throw new Error(`Unexpected request ${url}`);
  });
  return { writes, releasePost: () => releasePost?.() };
}

describe("PublishSizeConfigurationSection", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    document.head.innerHTML = '<meta name="app-actor" content="operator-1"><meta name="app-role" content="publisher">';
  });

  it("keeps a real preview cancellation local, then saves the selected product sizes and preserves the latest snapshot", async () => {
    const { writes } = installApi();
    const onChange = vi.fn();
    const view = render(<PublishSizeConfigurationSection snapshot={initial} onChange={onChange} />);
    const disclosure = screen.getByText("配置商品尺码").closest("details")!;
    expect(disclosure).not.toHaveAttribute("open");
    fireEvent.click(screen.getByText("配置商品尺码"));
    expect(screen.getByText(/取消尚未提交的预览不会写入商品/)).toBeInTheDocument();
    await screen.findByPlaceholderText("S M L XL 2XL");
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    expect(screen.getByRole("group", { name: "确认尺码配置" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "退出尺码配置" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "退出尺码配置" }));
    expect(disclosure).not.toHaveAttribute("open");
    expect(onChange).not.toHaveBeenCalled();
    expect(writes).toHaveLength(0);

    const latest = { ...initial, title: "Título editado mientras se revisaba", selected: [
      { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "v-1", variant_key: "small", price: "17990", qty: "3", units: "1" },
      { internal_sku: "SKU-C", sale_identity: "SKU-C", variant_id: "v-3", variant_key: "red-small", price: "21990", qty: "1", units: "1" },
      { internal_sku: "SKU-RETIRED", sale_identity: "SKU-RETIRED", variant_id: "v-retired", variant_key: "retired", price: "9990", qty: "1", units: "1" },
    ] } as PublishDraftSnapshot;
    view.rerender(<PublishSizeConfigurationSection snapshot={latest} onChange={onChange} />);
    fireEvent.click(screen.getByText("配置商品尺码"));
    await screen.findByText("配置预览");
    // Reopening keeps the prior explicit confirmation mounted. Changing the request
    // invalidates it, so the second preview is a fresh user action.
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "M L XL" } });
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledOnce());
    expect(onChange).toHaveBeenCalledWith({ ...latest, revisionId: "revision-5", heroRef: "hero-size-2", selected: [
      { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "v-1", variant_key: "azul-m", price: "17990", qty: "3", units: "1" },
      { internal_sku: "SKU-C", sale_identity: "SKU-C", variant_id: "v-3", variant_key: "red-small", price: "21990", qty: "1", units: "1" },
      { internal_sku: "SKU-B", sale_identity: "SKU-B", variant_id: "v-2", variant_key: "azul-l", price: "17990", qty: "", units: "1" },
    ] });
    expect(writes).toHaveLength(1);
    expect(writes[0]?.body).toEqual({ expected_revision_id: "revision-4", source_variant_ids: ["v-1"], sizes: ["M", "L"],
      hero_version_id: "hero-1", source_colors: {}, retire_variant_ids: [] });
    expect(writes[0]?.key).toBeTruthy();
    expect(screen.getByText(/其余活动选择已保留/)).toHaveTextContent("已移除 1 个已归档或不再活动的 SKU");
    expect(screen.getByText(/其余活动选择已保留/)).toHaveTextContent("新 SKU 加入当前发布选择");
    expect(screen.getByText(/其余活动选择已保留/)).toHaveTextContent("数量留空");
  });

  it("keeps the existing product editor read-only when the publishing draft is disabled", async () => {
    installApi();
    render(<PublishSizeConfigurationSection snapshot={initial} onChange={vi.fn()} disabled />);
    fireEvent.click(screen.getByText("配置商品尺码"));
    await screen.findByPlaceholderText("S M L XL 2XL");
    expect(screen.queryByRole("button", { name: "预览并确认配置" })).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("S M L XL 2XL")).toBeDisabled();
  });

  it("does not offer size expansion for a fixed-bundle draft", () => {
    render(<PublishSizeConfigurationSection snapshot={{ ...initial, packagingId: "bundle-1", packagingVersion: 2,
      selected: [{ internal_sku: null, variant_key: null, sale_identity: "bundle-1-v2", units: "3" }] }} onChange={vi.fn()} />);
    expect(screen.queryByText("配置商品尺码")).not.toBeInTheDocument();
    expect(screen.getByText(/当前草稿使用固定组合/)).toBeInTheDocument();
  });

  it("does not mislabel an ordinary sales packaging as a fixed bundle", () => {
    render(<PublishSizeConfigurationSection snapshot={{ ...initial, packagingId: "uniform-1", packagingVersion: 2 }} onChange={vi.fn()} />);
    expect(screen.getByText(/当前草稿选择了销售包装/)).toBeInTheDocument();
    expect(screen.queryByText(/当前草稿使用固定组合/)).not.toBeInTheDocument();
  });

  it("does not apply a successful response to the draft after the operator exits configuration", async () => {
    const { writes, releasePost } = installApi(true);
    const onChange = vi.fn();
    render(<PublishSizeConfigurationSection snapshot={initial} onChange={onChange} />);
    fireEvent.click(screen.getByText("配置商品尺码"));
    await screen.findByPlaceholderText("S M L XL 2XL");
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await waitFor(() => expect(writes).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "退出尺码配置" }));
    releasePost();
    await waitFor(() => expect(screen.getByText(/已在退出期间完成/)).toBeInTheDocument());
    expect(onChange).not.toHaveBeenCalled();
  });

  it("inherits price from the explicitly selected source even when that source is retired by this request", async () => {
    const { writes } = installApi(false, true);
    const onChange = vi.fn();
    const latest = { ...initial, selected: [
      { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "v-1", variant_key: "azul-m", price: "17990", qty: "2", units: "1" },
      { internal_sku: "SKU-C", sale_identity: "SKU-C", variant_id: "v-3", variant_key: "rojo-s", price: "21990", qty: "1", units: "1" },
    ] } as PublishDraftSnapshot;
    render(<PublishSizeConfigurationSection snapshot={latest} onChange={onChange} />);
    fireEvent.click(screen.getByText("配置商品尺码"));
    await screen.findByPlaceholderText("S M L XL 2XL");
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "S" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    const retirementGroup = screen.getByRole("group", { name: /归档其他旧尺码/ });
    fireEvent.click(within(retirementGroup).getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledOnce());
    expect(writes[0]?.body).toMatchObject({ source_variant_ids: ["v-1"], sizes: ["S"], retire_variant_ids: ["v-1"] });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ selected: [
      { internal_sku: "SKU-C", sale_identity: "SKU-C", variant_id: "v-3", variant_key: "rojo-s", price: "21990", qty: "1", units: "1" },
      { internal_sku: "SKU-D", sale_identity: "SKU-D", variant_id: "v-4", variant_key: "azul-s", price: "17990", qty: "", units: "1" },
    ] }));
  });
});
