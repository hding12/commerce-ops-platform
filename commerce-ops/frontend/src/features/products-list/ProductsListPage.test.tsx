import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { ProductsListPage } from "./ProductsListPage";

const product = { product_key: "p1", name: "Alfombra", product_type_key: "alfombras", status: "active", revision_id: "r1", revision_number: 2, style_count: 1, variant_count: 3, active_variant_count: 2, thumbnail_sha256: null, thumbnail_hero_version_name: null, intake_created_at: "2026-10-20T00:00:00Z", future_field: "preserved" };
const tax = (categoryId: string | null = "leaf", version = 4) => ({ data: { taxonomy_version: 5, can_write: true, can_manage: true,
  categories: [{ category_id: "root", parent_id: null, label: "Casa", sort_order: 0 }, { category_id: "leaf", parent_id: "root", label: "Textil", sort_order: 1 }],
  items: [{ product_key: "p1", category_id: categoryId, category_path: categoryId ? ["root", categoryId] : [], classification_source: "manual", classification_version: version, needs_refinement: false }] } });
const json = (data: unknown, status = 200) => new Response(JSON.stringify(status >= 400 ? data : { data }), { status, headers: { "Content-Type": "application/json" } });
const publications = { products: { p1: { state: "published", pending_count: 0, channels: [] } } };
function setActor(actor: string) {
  let meta = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]');
  if (!meta) { meta = document.createElement("meta"); meta.name = "app-actor"; document.head.append(meta); }
  meta.content = actor;
}
function RouterStateProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return <div><output data-testid="router-location">{location.pathname}{location.search}</output>
    <button type="button" onClick={() => navigate(-1)}>测试后退</button><button type="button" onClick={() => navigate(1)}>测试前进</button></div>;
}
function renderPage(initialEntry = "/preview/products") {
  return render(<MemoryRouter basename="/preview" initialEntries={[initialEntry]}><ProductsListPage /><RouterStateProbe /></MemoryRouter>);
}
function routerSearch() { return new URL(`http://router.local${screen.getByTestId("router-location").textContent}`).searchParams; }
afterEach(() => { vi.unstubAllGlobals(); sessionStorage.clear(); document.querySelector('meta[name="app-actor"]')?.remove(); window.history.replaceState({}, "", "/products"); });

describe("ProductsListPage", () => {
  it("uses real fetch envelopes and preserves search, filter and page in the URL", async () => {
    setActor("editor-1");
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json(publications));
      throw new Error(`Unexpected API ${url}`);
    }));
    renderPage();
    expect(await screen.findByRole("heading", { name: "Alfombra" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "历史商品" })).toHaveAttribute("href", "/preview/products?view=archived");
    expect(screen.getByText("Casa / Textil")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("搜索商品"), { target: { value: "p1" } });
    expect(routerSearch().get("q")).toBe("p1");
    fireEvent.click(screen.getByRole("button", { name: "Casa1" }));
    expect(routerSearch().get("category")).toBe("root");
    expect(screen.getByRole("link", { name: "查看商品" })).toHaveAttribute("href", "/preview/products/p1");
  });

  it("posts only selected keys with an idempotency key, validates the response and preserves manual classification semantics", async () => {
    setActor("editor-1");
    const fetchMock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications") && init.method === "POST") {
        expect(new Headers(init.headers).get("Idempotency-Key")).toBeTruthy();
        const body = JSON.parse(String(init.body));
        expect(body.updates).toEqual([{ product_key: "p1", category_id: null, expected_version: 4 }]);
        return Promise.resolve(json({ replayed: false, items: [{ product_key: "p1", category_id: null, category_path: [], classification_source: "manual", classification_version: 5, needs_refinement: false }] }));
      }
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json(publications));
      throw new Error(`Unexpected API ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage();
    const checkbox = await screen.findByRole("checkbox", { name: "选择商品" });
    fireEvent.click(checkbox);
    fireEvent.change(screen.getByLabelText("批量归类"), { target: { value: "__unclassified__" } });
    fireEvent.click(screen.getByRole("button", { name: "应用" }));
    expect(await screen.findByText("商品分类已保存。")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true);
  });

  it("shows recoverable load failures and does not fake category data", async () => {
    setActor("editor-1");
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json({ error: { code: "internal_error" } }, 500));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json(publications));
      throw new Error(`Unexpected API ${url}`);
    }));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("分类服务暂不可用");
    expect(screen.queryByRole("checkbox", { name: "选择商品" })).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Alfombra" })).toBeInTheDocument();
  });

  it("keeps pagination in the URL and changes the visible slice", async () => {
    setActor("editor-1");
    const rows = Array.from({ length: 26 }, (_, index) => ({ ...product, product_key: `p${String(index).padStart(2, "0")}`, name: `Product ${index}` }));
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: rows }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json({ ...tax().data, items: rows.map((row) => ({ ...tax().data.items[0], product_key: row.product_key })) }));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json({ products: {} }));
      throw new Error(`Unexpected API ${url}`);
    }));
    renderPage();
    expect(await screen.findByRole("heading", { name: "Product 0" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Product 25" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(screen.getByRole("heading", { name: "Product 25" })).toBeInTheDocument();
    expect(routerSearch().get("page")).toBe("2");
  });

  it("updates the visible archived view on a real Router Link and back/forward restores filters and page", async () => {
    setActor("editor-1");
    const rows = Array.from({ length: 26 }, (_, index) => ({ ...product, product_key: `p${String(index).padStart(2, "0")}`, name: `Product ${index}` }));
    const archived = { ...product, product_key: "archived-1", name: "Archived Item", status: "archived" };
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [...rows, archived] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json({ ...tax().data,
        items: [...rows, archived].map((row) => ({ ...tax().data.items[0], product_key: row.product_key })) }));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json({ products: {} }));
      throw new Error(`Unexpected API ${url}`);
    }));
    renderPage("/preview/products?q=Product&category=root&page=2");
    expect(await screen.findByRole("heading", { name: "Product 24" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "历史商品" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "历史商品" }));
    expect(await screen.findByRole("heading", { name: "Archived Item" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "历史商品" })).toBeInTheDocument();
    expect(routerSearch().get("view")).toBe("archived");
    fireEvent.click(screen.getByRole("button", { name: "测试后退" }));
    expect(await screen.findByRole("heading", { name: "Product 24" })).toBeInTheDocument();
    expect(routerSearch().get("q")).toBe("Product");
    expect(routerSearch().get("category")).toBe("root");
    expect(routerSearch().get("page")).toBe("2");
    fireEvent.click(screen.getByRole("button", { name: "测试前进" }));
    expect(await screen.findByRole("heading", { name: "Archived Item" })).toBeInTheDocument();
  });

  it("loads listing details only after an explicit click, validates identity, marks failed snapshots historical and restores focus", async () => {
    setActor("editor-1");
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value() { this.setAttribute("open", ""); } });
    Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, value() { this.removeAttribute("open"); this.dispatchEvent(new Event("close")); } });
    const calls: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input); calls.push({ url, init });
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json({ products: { p1: { state: "published", pending_count: 0, channels: [{ channel: "mercado_libre", accounts: [{ channel_account_key: "ml-1", display_name: "Tienda Chile" }] }, { channel: "paris", accounts: [{ channel_account_key: "paris-1", display_name: "Paris" }] }] } } }));
      if (url.endsWith("/products/p1/listings")) return Promise.resolve(json({ product_key: "p1", listings: [
        { listing_key: "listing-1", channel: "mercado_libre", channel_account_key: "ml-1", product_key: "p1", external_listing_id: "EXT-1", lifecycle_status: "active" },
        { listing_key: "listing-2", channel: "paris", channel_account_key: "paris-1", product_key: "p1", external_listing_id: "EXT-2", lifecycle_status: "paused" },
      ], accounts: [{ channel: "mercado_libre", channel_account_key: "ml-1", display_name: "Tienda Chile", status: "enabled" }, { channel: "paris", channel_account_key: "paris-1", display_name: "Paris", status: "enabled" }], visible_accounts: [] }));
      if (url.endsWith("/listings/ml-1/listing-1")) return Promise.resolve(json({ listing: { listing_key: "listing-1", channel: "mercado_libre", channel_account_key: "ml-1", product_key: "p1", external_listing_id: "EXT-1" }, query: { query_status: "failed", queried_at: "2026-10-20T00:00:00Z", is_current: false, snapshot_is_stale: true, snapshot: { listing_key: "listing-1", channel: "mercado_libre", channel_account_key: "ml-1", external_listing_id: "EXT-1", observed_at: "2026-10-19T00:00:00Z", values: { channel_status: "active", permalink: "https://www.mercadolibre.cl/item/EXT-1" } } } }));
      if (url.endsWith("/listings/paris-1/listing-2")) return Promise.resolve(json({ listing: { listing_key: "listing-2", channel: "paris", channel_account_key: "paris-1", product_key: "p1", external_listing_id: "EXT-2" }, query: { query_status: "succeeded", queried_at: "2026-10-20T00:00:00Z", is_current: true, snapshot_is_stale: false, snapshot: { listing_key: "listing-2", channel: "paris", channel_account_key: "paris-1", external_listing_id: "EXT-2", observed_at: "2026-10-20T00:00:00Z", values: { channel_status: "under_review", permalink: "https://paris.cl/product/EXT-2" } } } }));
      throw new Error(`Unexpected API ${url}`);
    }));
    renderPage();
    expect(await screen.findByRole("button", { name: /查看美客多发布信息/ })).toBeInTheDocument();
    expect(calls.some((call) => call.url.endsWith("/products/p1/listings"))).toBe(false);
    const trigger = screen.getByRole("button", { name: /查看美客多发布信息/ });
    fireEvent.click(trigger);
    const dialog = await screen.findByRole("dialog", { name: "美客多" });
    expect(dialog).toHaveAttribute("open");
    expect(calls.some((call) => call.url.endsWith("/products/p1/listings"))).toBe(true);
    expect(await screen.findByText(/实时读取失败；以下为历史快照/)).toBeInTheDocument();
    expect(screen.getByText("历史渠道状态：在线")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "打开渠道商品" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Paris" }));
    expect(await screen.findByText(/实时读取成功/)).toBeInTheDocument();
    expect(screen.getByText("渠道状态：审核中")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "打开渠道商品" })).toHaveAttribute("href", "https://paris.cl/product/EXT-2");
    const parisLiveCall = calls.find((call) => call.url.endsWith("/listings/paris-1/listing-2"));
    expect(screen.getByRole("link", { name: "打开商品渠道详情" })).toHaveAttribute("href", "/products/p1/channels");
    fireEvent.click(screen.getByRole("button", { name: "关闭发布信息" }));
    expect(dialog).not.toHaveAttribute("open");
    expect(document.activeElement).toBe(trigger);
    expect(parisLiveCall?.init?.signal?.aborted).toBe(true);
  });

  it("fails closed without actor metadata and rejects stored entries with unapproved endpoint/action", async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json(publications));
      throw new Error(`Unexpected API ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const noActor = renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("缺少可信身份标识");
    expect(screen.getByRole("checkbox", { name: "选择商品" })).toBeDisabled();
    noActor.unmount();
    setActor("editor-1");
    sessionStorage.setItem("commerce-ops.catalog-classification.pending.v1.editor-1.%2Fproducts", JSON.stringify({ actor: "editor-1", endpoint: "/api/v1/other-write", action: "classify", bodyText: "{}", key: "old" }));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("恢复记录格式无效");
    expect(screen.getByRole("checkbox", { name: "选择商品" })).toBeDisabled();
    expect(fetchMock).toHaveBeenCalledTimes(6);
  });

  it("does not load another actor's unresolved request into the current actor", async () => {
    setActor("editor-b");
    sessionStorage.setItem("commerce-ops.catalog-classification.pending.v1.editor-a.%2Fproducts", JSON.stringify({ actor: "editor-a", endpoint: "/api/v1/catalog/classifications", action: "classify", bodyText: JSON.stringify({ updates: [{ product_key: "p1", category_id: null, expected_version: 4 }], change_reason: "web_catalog_classification" }), key: "old-request" }));
    const fetchMock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications") && init.method === "POST") return Promise.resolve(json({ replayed: false, items: [{ product_key: "p1", category_id: null, category_path: [], classification_source: "manual", classification_version: 5, needs_refinement: false }] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json(publications));
      throw new Error(`Unexpected API ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage();
    expect(await screen.findByRole("heading", { name: "Alfombra" })).toBeInTheDocument();
    expect(screen.queryByText(/上次写入结果未知/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "选择商品" }));
    fireEvent.change(screen.getByLabelText("批量归类"), { target: { value: "__unclassified__" } });
    fireEvent.click(screen.getByRole("button", { name: "应用" }));
    expect(await screen.findByText("商品分类已保存。")).toBeInTheDocument();
    expect(new Headers(fetchMock.mock.calls.find(([, init]) => init?.method === "POST")?.[1]?.headers).get("Idempotency-Key")).not.toBe("old-request");
  });
});
