import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryRouter, RouterProvider, Link, Route, Routes } from "react-router-dom";
import type { ReactNode } from "react";
import { SalesPackagingPage } from "./SalesPackagingPage";
import {
  fixedBundleMedia, normalizeChannelListings, normalizeFixedComponents, normalizeHeroes, normalizePackagingList,
  normalizeSkuOptions, parsePendingWrite,
} from "./salesPackagingDomain";
import type { PackagingItem } from "./salesPackagingDomain";

function MemoryRouter({ children, basename, initialEntries }: { children: ReactNode; basename?: string; initialEntries?: string[] }) {
  const router = createMemoryRouter([{ path: "*", element: children }], { basename, initialEntries });
  return <RouterProvider router={router} />;
}

const PRODUCT = "synthetic-product";
const REVISION = "revision-synthetic-1";
const HERO_SHA = "a".repeat(64);
const DETAIL_SHA = "b".repeat(64);
const variants = [
  { variant_id: "variant-blue-s", variant_key: "blue-s", status: "active", internal_sku: "SKU-BLUE-S", dimensions: { color: "Blue", size: "S" }, detail_media: [{ sha256: DETAIL_SHA, filename: "blue-s.png" }] },
  { variant_id: "variant-red-m", variant_key: "red-m", status: "active", internal_sku: "SKU-RED-M", dimensions: { color: "Red", size: "M" }, detail_media: [] },
];
const workspace = { data: { product_key: PRODUCT, revision_id: REVISION, styles: [{ style_id: "style-1", style_key: "shirt", name: "Cotton Shirt", status: "active", variants }] } };
const heroList = { data: [{ hero_version_id: "hero-v1", product_key: PRODUCT, version_name: "Main ready", status: "ready", bindings: [] }] };
const gallery = { data: [{ sha256: HERO_SHA, basename: "bundle-main.jpg" }, { sha256: DETAIL_SHA, basename: "detail.jpg" }] };
const channelListings = { data: { product_key: PRODUCT, visible_accounts: [{ channel_account_key: "account-1", display_name: "Synthetic shop" }], accounts: [], listings: [] } };
const uniformItem: PackagingItem = { packaging_id: "pack-2", kind: "uniform", units_per_sale: 2, internal_skus: ["SKU-BLUE-S"], hero_version_id: "hero-v1", version: 3, active: true, unit_basis_revision_id: REVISION, basis_evidence: { source: "product_revision", product_revision_id: REVISION } };
const bundleItem: PackagingItem = { packaging_id: "bundle-1", kind: "fixed_bundle", name: "Blue and red set", components: [{ internal_sku: "SKU-BLUE-S", quantity: 1 }, { internal_sku: "SKU-RED-M", quantity: 2 }], hero_sha256: HERO_SHA, detail_sha256s: [DETAIL_SHA], version: 2, active: true, unit_basis_revision_id: REVISION, basis_evidence: { source: "product_revision", product_revision_id: REVISION }, publish_readiness: { ready: true, issues: [] } };
function packages(items: PackagingItem[] = []) {
  return { data: { product_key: PRODUCT, current_product_revision_id: REVISION, items, unit_basis_blocked_reason: null,
    unit_basis_confirmation_required: false, base_unit_confirmation_required: false, unit_basis_action: null, can_write: true } };
}
function metadata(role = "editor", actor = "synthetic-editor") {
  document.head.innerHTML = `<meta name="app-role" content="${role}"><meta name="app-actor" content="${actor}"><meta name="csrf-token" content="synthetic">`;
}
function response(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }); }
function apiFixture(handler: (url: string, init: RequestInit) => Promise<Response> | Response) {
  const fetcher = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => handler(String(input), init));
  vi.stubGlobal("fetch", fetcher);
  return fetcher;
}
function payloadFor(items: PackagingItem[] = []) {
  return (url: string) => {
    if (url.endsWith("/sales-packagings")) return response(packages(items));
    if (url.endsWith("/media-workspace")) return response(workspace);
    if (url.endsWith("/hero-versions")) return response(heroList);
    if (url.endsWith("/gallery")) return response(gallery);
    if (url.endsWith("/listings")) return response(channelListings);
    throw new Error(`unexpected GET ${url}`);
  };
}
beforeEach(() => {
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value(this: HTMLDialogElement) { this.setAttribute("open", ""); } });
  Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, value(this: HTMLDialogElement) { this.removeAttribute("open"); } });
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.head.innerHTML = ""; window.sessionStorage.clear(); });

describe("sales packaging domain", () => {
  it.each(["0", "-1", "1.5", ""])("locates invalid quantity %s and preserves input", async (value) => {
    metadata();
    apiFixture(async (url) => payloadFor([])(url));
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByText("还没有销售包装。新建后可选择适用 SKU。");
    fireEvent.click(screen.getByRole("button", { name: "新建固定组合" }));
    fireEvent.change(screen.getByLabelText("组合名称"), { target: { value: "Synthetic" } });
    fireEvent.click(screen.getByRole("checkbox", { name: /SKU-BLUE-S/ }));
    const input = screen.getByLabelText("SKU-BLUE-S 每套数量");
    fireEvent.change(input, { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAccessibleDescription("SKU-BLUE-S 每套数量须为 1 至 2147483647 的整数。");
    expect(input).toHaveValue(value === "" ? null : Number(value));
    fireEvent.change(input, { target: { value: "1" } });
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    expect(screen.getAllByText("每套至少需要 2 件实物；请增加数量或再选择一个 SKU。").length).toBeGreaterThan(0);
    expect(input).toHaveAttribute("aria-invalid", "false");
  });

  it("accepts the real wrapped read projections and preserves every concrete fixed-bundle component", () => {
    expect(normalizePackagingList(packages([bundleItem]), PRODUCT)?.items[0]).toMatchObject({ kind: "fixed_bundle", name: "Blue and red set", components: bundleItem.components });
    expect(normalizeSkuOptions(workspace, PRODUCT)?.skus.map((item) => item.sku)).toEqual(["SKU-BLUE-S", "SKU-RED-M"]);
    expect(normalizeHeroes(heroList, PRODUCT)?.[0]).toMatchObject({ id: "hero-v1", name: "Main ready" });
    expect(normalizeFixedComponents(bundleItem.components!, normalizeSkuOptions(workspace, PRODUCT)!.skus)).toMatchObject({ ok: true, total: 3 });
    expect(fixedBundleMedia(HERO_SHA, [DETAIL_SHA, DETAIL_SHA])).toMatchObject({ ready: true, hero_sha256: HERO_SHA, detail_sha256s: [DETAIL_SHA] });
  });

  it("fails closed on identity/DTO drift and only calls positively identified sale packaging attributable", () => {
    expect(normalizePackagingList(packages(), "other-product")).toBeNull();
    expect(normalizeSkuOptions({ data: { ...workspace.data, revision_id: "" } }, PRODUCT)).toBeNull();
    expect(normalizeHeroes({ data: [{ ...heroList.data[0], product_key: "other-product" }] }, PRODUCT)).toBeNull();
    const listing = { listing_key: "listing-1", channel_account_key: "account-1", external_listing_id: "ML-SYNTH", members: [{ member_key: "m1" }],
      frozen_packaging: { packaging_id: "bundle-1", packaging_version: 2, kind: "fixed_bundle" } };
    const indexed = normalizeChannelListings({ data: { visible_accounts: channelListings.data.visible_accounts, listings: [listing] }, }, [bundleItem]);
    expect(indexed.byPackaging.get("bundle-1")?.get("account-1")?.[0]).toMatchObject({ externalId: "ML-SYNTH", version: 2, stale: true });
    const single = { ...listing, frozen_packaging: null, frozen_plan_members: [{ packaging_kind: "single", units_per_sale: 1 }] };
    expect(normalizeChannelListings({ data: { visible_accounts: channelListings.data.visible_accounts, listings: [single] } }, [bundleItem]).unattributed.size).toBe(0);
  });
});

describe("sales packaging navigation", () => {
  it("keeps the listing detail link inside the React basename", async () => {
    metadata();
    const linkedBundle = { ...bundleItem, components: bundleItem.components, frozen_plan_members: [] };
    const fixture = apiFixture((url) => {
      if (url.endsWith("/sales-packagings")) return response(packages([bundleItem]));
      if (url.endsWith("/media-workspace")) return response(workspace);
      if (url.endsWith("/hero-versions")) return response(heroList);
      if (url.endsWith("/gallery")) return response(gallery);
      if (url.endsWith("/listings")) return response({ data: { product_key: PRODUCT,
        visible_accounts: [{ channel_account_key: "account-1", display_name: "Synthetic shop" }], accounts: [],
        listings: [{ listing_key: "listing-1", channel_account_key: "account-1", product_key: PRODUCT,
          external_listing_id: "ML-SYNTH", lifecycle_status: "active", members: [{ member_key: "member-1" }],
          frozen_packaging: { packaging_id: linkedBundle.packaging_id, packaging_version: linkedBundle.version, kind: "fixed_bundle" } }] } });
      if (url.endsWith("/listings/account-1/listing-1")) return response({ data: { query: { query_status: "succeeded",
        snapshot_is_stale: false, snapshot: { values: { channel_status: "active" } } } } });
      throw new Error(`unexpected GET ${url}`);
    });
    render(<MemoryRouter basename="/preview" initialEntries={[`/preview/products/${PRODUCT}/sales-packaging`]}>
      <Routes>
        <Route path="/products/:productKey/sales-packaging" element={<SalesPackagingPage productKey={PRODUCT} />} />
        <Route path="/channel/listings/:account/:listing" element={<p>React 渠道记录路由</p>} />
      </Routes>
    </MemoryRouter>);
    const link = await screen.findByRole("link", { name: "查看渠道记录" });
    expect(link).toHaveAttribute("href", "/preview/channel/listings/account-1/listing-1");
    fireEvent.click(link);
    expect(await screen.findByText("React 渠道记录路由")).toBeInTheDocument();
    expect(fixture).toHaveBeenCalled();
  });
});

describe("SalesPackagingPage", () => {
  it("identifies the product in the page header", async () => {
    metadata();
    apiFixture(async (url) => payloadFor([])(url));
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByText("还没有销售包装。新建后可选择适用 SKU。");
    expect(screen.getByText(`商品标识：${PRODUCT}`)).toBeInTheDocument();
  });

  it("edits same-SKU packaging with explicit review, CAS body, and one durable idempotency key", async () => {
    metadata();
    const list = packages([uniformItem]);
    const fetcher = apiFixture(async (url, init) => {
      if (init.method === "PUT") return response({ data: { packaging: { ...uniformItem, version: 4 }, replayed: false } });
      if (url.endsWith("/sales-packagings")) return response(list);
      return payloadFor([uniformItem])(url);
    });
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByRole("heading", { name: "2 件装" });
    fireEvent.click(screen.getByRole("button", { name: "编辑适用 SKU 与图片" }));
    fireEvent.click(screen.getByRole("checkbox", { name: /SKU-RED-M/ }));
    fireEvent.click(screen.getByRole("button", { name: "核对后保存" }));
    expect(await screen.findByText("请核对上方字段；确认内容不变后再次点击保存。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    await waitFor(() => expect(fetcher.mock.calls.some(([input, init]) => String(input).includes("/sales-packagings") && init?.method === "PUT")).toBe(true));
    const call = fetcher.mock.calls.find(([, init]) => init?.method === "PUT")!;
    const body = JSON.parse(String(call[1]?.body));
    expect(body).toEqual({ packaging_id: "pack-2", units_per_sale: 2, internal_skus: ["SKU-BLUE-S", "SKU-RED-M"],
      hero_version_id: "hero-v1", expected_version: 3, expected_product_revision_id: REVISION, base_unit_confirmed: false });
    expect(new Headers(call[1]?.headers).get("Idempotency-Key")).toBeTruthy();
  });

  it("saves a cross-SKU fixed bundle under an independent identity with complete components and media", async () => {
    metadata();
    const fetcher = apiFixture(async (url, init) => {
      if (init.method === "PUT") return response({ data: { packaging: { ...bundleItem, version: 1 }, replayed: false } });
      return payloadFor([])(url);
    });
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByText("还没有销售包装。新建后可选择适用 SKU。");
    fireEvent.click(screen.getByRole("button", { name: "新建固定组合" }));
    fireEvent.change(screen.getByLabelText("组合名称"), { target: { value: "Synthetic mixed set" } });
    fireEvent.click(screen.getByRole("checkbox", { name: /SKU-BLUE-S/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /SKU-RED-M/ }));
    fireEvent.change(screen.getByLabelText("SKU-RED-M 每套数量"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    fireEvent.click(screen.getByRole("radio", { name: /bundle-main.jpg/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: "detail.jpg" }));
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    expect(screen.getByText("每套合计 3 件")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "核对后保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    await waitFor(() => expect(fetcher.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(true));
    const call = fetcher.mock.calls.find(([, init]) => init?.method === "PUT")!;
    const body = JSON.parse(String(call[1]?.body));
    expect(body).toMatchObject({ kind: "fixed_bundle", name: "Synthetic mixed set", expected_version: 0,
      expected_product_revision_id: REVISION, hero_sha256: HERO_SHA, detail_sha256s: [DETAIL_SHA],
      components: [{ internal_sku: "SKU-BLUE-S", quantity: 1 }, { internal_sku: "SKU-RED-M", quantity: 2 }] });
    expect(body).not.toHaveProperty("internal_sku");
    expect(body).not.toHaveProperty("hero_version_id");
  });

  it("edits a saved fixed bundle without replacing its sale identity or component set", async () => {
    metadata();
    const fetcher = apiFixture((url, init) => {
      if (init.method === "PUT") return response({ data: { packaging: { ...bundleItem, version: 3 }, replayed: false } });
      return payloadFor([bundleItem])(url);
    });
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByRole("heading", { name: "Blue and red set" });
    fireEvent.click(screen.getByRole("button", { name: "编辑组合" }));
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    expect(screen.getByText(/SKU-BLUE-S.*× 1/)).toBeInTheDocument();
    expect(screen.getByText(/SKU-RED-M.*× 2/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "核对后保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    await waitFor(() => expect(fetcher.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(true));
    const call = fetcher.mock.calls.find(([, init]) => init?.method === "PUT")!;
    expect(JSON.parse(String(call[1]?.body))).toMatchObject({ packaging_id: "bundle-1", kind: "fixed_bundle", expected_version: 2,
      components: bundleItem.components, hero_sha256: HERO_SHA, detail_sha256s: [DETAIL_SHA] });
  });

  it("uploads a selected image to the existing Product Gallery endpoint with a persisted idempotency key", async () => {
    metadata();
    const uploadSha = "c".repeat(64);
    const fetcher = apiFixture((url, init) => {
      if (url.endsWith("/gallery") && init.method === "POST") return response({ data: { sha256: uploadSha, basename: "uploaded.webp" } });
      return payloadFor([])(url);
    });
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByText("还没有销售包装。新建后可选择适用 SKU。");
    fireEvent.click(screen.getByRole("button", { name: "新建固定组合" }));
    fireEvent.change(screen.getByLabelText("组合名称"), { target: { value: "Upload fixture bundle" } });
    fireEvent.click(screen.getAllByRole("checkbox")[0]!);
    fireEvent.change(screen.getByLabelText("SKU-BLUE-S 每套数量"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
    const file = new File(["synthetic image bytes"], "uploaded.webp", { type: "image/webp", lastModified: 123 });
    fireEvent.change(input, { target: { files: [file] } });
    await screen.findByText("uploaded.webp 已加入商品素材库；请在固定组合中明确选择主图或详情图。");
    const [url, init] = fetcher.mock.calls.find(([inputUrl, request]) => String(inputUrl).endsWith("/gallery") && request?.method === "POST")!;
    expect(String(url)).toContain(`/api/v1/products/${PRODUCT}/gallery`);
    expect(init?.body).toBeInstanceOf(FormData);
    expect(new Headers(init?.headers).get("Idempotency-Key")).toBeTruthy();
    expect(window.sessionStorage.getItem(`commerce-ops:sales-packaging:v1:${encodeURIComponent(PRODUCT)}:${encodeURIComponent("synthetic-editor")}:upload`)).toBeNull();
  });

  it("identifies the rejected filename and explains an undecodable image", async () => {
    metadata();
    const fetcher = apiFixture((url, init) => {
      if (url.endsWith("/gallery") && init.method === "POST") {
        return response({ error: { code: "validation_failed", details: { reason: "undecodable" } } }, 422);
      }
      return payloadFor([])(url);
    });
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByText("还没有销售包装。新建后可选择适用 SKU。");
    fireEvent.click(screen.getByRole("button", { name: "新建固定组合" }));
    fireEvent.change(screen.getByLabelText("组合名称"), { target: { value: "Invalid upload bundle" } });
    fireEvent.click(screen.getAllByRole("checkbox")[0]!);
    fireEvent.change(screen.getByLabelText("SKU-BLUE-S 每套数量"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
    const file = new File(["synthetic invalid image"], "synthetic-corrupt.png", { type: "image/png", lastModified: 124 });
    fireEvent.change(input, { target: { files: [file] } });
    const alerts = await screen.findAllByRole("alert");
    expect(alerts.some((alert) => alert.textContent?.includes("synthetic-corrupt.png：上传未完成。无法读取图片"))).toBe(true);
    expect(window.sessionStorage.getItem(`commerce-ops:sales-packaging:v1:${encodeURIComponent(PRODUCT)}:${encodeURIComponent("synthetic-editor")}:upload`)).toBeNull();
    expect(fetcher.mock.calls.some(([url, init]) => String(url).endsWith("/sales-packagings") && init?.method === "PUT")).toBe(false);
  });

  it("persists an unknown exact request and retries with its original key/body", async () => {
    metadata();
    let putCalls = 0;
    let requestBody = "";
    let idempotency = "";
    const fetcher = apiFixture(async (url, init) => {
      if (init.method === "PUT") {
        putCalls += 1; requestBody = String(init.body); idempotency = new Headers(init.headers).get("Idempotency-Key") ?? "";
        if (putCalls === 1) throw new TypeError("offline");
        return response({ data: { packaging: { ...uniformItem, packaging_id: "new-id", version: 1 }, replayed: true } });
      }
      return payloadFor([])(url);
    });
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByText("还没有销售包装。新建后可选择适用 SKU。");
    fireEvent.click(screen.getByRole("button", { name: "新建同规格包装" }));
    fireEvent.click(screen.getByRole("button", { name: "核对后保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    await screen.findByText("保存结果待确认");
    const stored = parsePendingWrite(window.sessionStorage.getItem(`commerce-ops:sales-packaging:v1:${encodeURIComponent(PRODUCT)}:${encodeURIComponent("synthetic-editor")}`), PRODUCT, "synthetic-editor");
    expect(stored?.body).toEqual(JSON.parse(requestBody));
    fireEvent.click(screen.getByRole("button", { name: "用同一请求重试" }));
    await waitFor(() => expect(putCalls).toBe(2));
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === "PUT").map(([, init]) => init?.body)).toEqual([requestBody, requestBody]);
    expect(new Headers(fetcher.mock.calls.filter(([, init]) => init?.method === "PUT")[1]?.[1]?.headers).get("Idempotency-Key")).toBe(idempotency);
  });

  it("shows attributable links and live paused state without turning readiness into publication", async () => {
    metadata("viewer");
    const listing = { listing_key: "listing-1", channel_account_key: "account-1", external_listing_id: "ML-SYNTH-1",
      lifecycle_status: "active", members: [{ member_key: "member-1" }],
      frozen_packaging: { packaging_id: "pack-2", packaging_version: 3, kind: "uniform" } };
    apiFixture((url) => {
      if (url.endsWith("/sales-packagings")) return response(packages([uniformItem]));
      if (url.endsWith("/listings")) return response({ data: { ...channelListings.data, listings: [listing] } });
      if (url.endsWith("/account-1/listing-1")) return response({ data: { query: { query_status: "succeeded", snapshot_is_stale: false,
        snapshot: { values: { channel_status: "paused" } } } } });
      return payloadFor([uniformItem])(url);
    });
    render(<MemoryRouter basename="/preview" initialEntries={[`/preview/products/${PRODUCT}/sales-packaging`]}><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByText(/实时状态：暂停/);
    expect(screen.getByText(/已发布 ML-SYNTH-1/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看渠道记录" })).toHaveAttribute("href", "/preview/channel/listings/account-1/listing-1");
  });

  it("sends active changes through the CAS PATCH endpoint with an idempotency key", async () => {
    metadata();
    const inactive: PackagingItem = { ...uniformItem, active: false };
    const fetcher = apiFixture((url, init) => {
      if (url.endsWith("/sales-packagings/pack-2/active") && init.method === "PATCH") {
        return response({ data: { packaging: { ...inactive, active: true, version: 4 }, replayed: false } });
      }
      return payloadFor([inactive])(url);
    });
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByRole("heading", { name: "2 件装" });
    fireEvent.click(screen.getByRole("button", { name: "恢复" }));
    await waitFor(() => expect(fetcher.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(true));
    const [input, init] = fetcher.mock.calls.find(([, request]) => request?.method === "PATCH")!;
    expect(String(input)).toContain("/sales-packagings/pack-2/active");
    expect(JSON.parse(String(init?.body))).toEqual({ active: true, expected_version: 3,
      expected_product_revision_id: REVISION, base_unit_confirmed: false });
    expect(new Headers(init?.headers).get("Idempotency-Key")).toBeTruthy();
  });

  it("does not expose edits to a Viewer even when a synthetic service advertises can_write", async () => {
    metadata("viewer");
    apiFixture((url) => payloadFor([uniformItem])(url));
    render(<MemoryRouter><SalesPackagingPage productKey={PRODUCT} /></MemoryRouter>);
    await screen.findByRole("heading", { name: "2 件装" });
    expect(screen.getByRole("button", { name: "新建同规格包装" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "编辑适用 SKU 与图片" })).toBeDisabled();
  });
});


describe("packaging unsaved input protection", () => {
  function mount() {
    metadata();
    const fetcher = apiFixture(async (url) => payloadFor([uniformItem, bundleItem])(url));
    const router = createMemoryRouter([
      { path: "/packaging", element: <><Link to="/profile">商品资料</Link><SalesPackagingPage productKey={PRODUCT} /></> },
      { path: "/profile", element: <h1>商品资料目的页</h1> },
    ], { initialEntries: ["/profile", "/packaging"] });
    render(<RouterProvider router={router} />);
    return { router, fetcher };
  }
  it("guards route navigation and browser back, keeping inputs on stay and Escape", async () => {
    const { router, fetcher } = mount();
    fireEvent.click(await screen.findByRole("button", { name: "新建固定组合" }));
    fireEvent.change(screen.getByLabelText("组合名称"), { target: { value: "Draft bundle" } });
    fireEvent.click(screen.getByRole("link", { name: "商品资料" }));
    const dialog = await screen.findByRole("dialog", { name: "放弃未保存的包装修改？" });
    fireEvent.click(screen.getByRole("button", { name: "继续编辑" }));
    expect(screen.getByLabelText("组合名称")).toHaveValue("Draft bundle");
    await router.navigate(-1);
    await waitFor(() => expect(dialog).toHaveAttribute("open"));
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    expect(screen.getByLabelText("组合名称")).toHaveValue("Draft bundle");
    fireEvent.click(screen.getByRole("link", { name: "商品资料" }));
    fireEvent.click(screen.getByRole("button", { name: "放弃修改" }));
    expect(await screen.findByRole("heading", { name: "商品资料目的页" })).toBeVisible();
    expect(fetcher.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
  });
  it("guards editor replacement, reread and cancel; clean defaults and reverted values do not block", async () => {
    const { router } = mount();
    fireEvent.click(await screen.findByRole("button", { name: "新建同规格包装" }));
    const count = screen.getByLabelText("每套包含几件");
    fireEvent.change(count, { target: { value: "3" } });
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event); expect(event.defaultPrevented).toBe(true);
    for (const name of ["新建固定组合", "重新读取", "取消"]) {
      fireEvent.click(screen.getByRole("button", { name }));
      expect(await screen.findByRole("dialog", { name: "放弃未保存的包装修改？" })).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "继续编辑" }));
      expect(count).toHaveValue(3);
    }
    fireEvent.change(count, { target: { value: "2" } });
    const clean = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(clean); expect(clean.defaultPrevented).toBe(false);
    await router.navigate("/profile");
    expect(await screen.findByRole("heading", { name: "商品资料目的页" })).toBeVisible();
  });
  it("does not warn for an unchanged existing bundle and guards component edits", async () => {
    const { router } = mount();
    fireEvent.click(await screen.findByRole("button", { name: "编辑组合" }));
    const clean = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(clean); expect(clean.defaultPrevented).toBe(false);
    fireEvent.change(screen.getByLabelText("SKU-BLUE-S 每套数量"), { target: { value: "4" } });
    fireEvent.click(screen.getByRole("button", { name: "新建同规格包装" }));
    fireEvent.click(await screen.findByRole("button", { name: "放弃修改" }));
    expect(screen.getByLabelText("每套包含几件")).toHaveValue(2);
    await router.navigate("/profile");
    expect(await screen.findByRole("heading", { name: "商品资料目的页" })).toBeVisible();
  });

});
