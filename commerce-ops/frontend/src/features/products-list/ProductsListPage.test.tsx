import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Link, Route, Routes, useLocation, useNavigate } from "react-router-dom";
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
  it("shows taxonomy-filtered catalog while publication data remains pending", async () => {
    setActor("taxonomy-fast");
    let releasePublication!: (response: Response) => void;
    const publication = new Promise<Response>((resolve) => { releasePublication = resolve; });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      return publication;
    }));
    renderPage("/preview/products?category=leaf");
    expect(await screen.findByRole("heading", { name: "Alfombra" })).toBeInTheDocument();
    expect(screen.getByText("正在读取发布信息…")).toBeInTheDocument();
    releasePublication(json(publications));
  });

  it("shows catalog cards while taxonomy and publication requests are still pending", async () => {
    setActor("catalog-fast");
    let releaseAuxiliary!: (response: Response) => void;
    const auxiliary = new Promise<Response>((resolve) => { releaseAuxiliary = resolve; });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [{ ...product, thumbnail_sha256: "synthetic-image" }] }));
      return auxiliary;
    }));
    renderPage();
    await screen.findByRole("heading", { name: "Alfombra" });
    const image = screen.getByRole("img", { name: "Alfombra" });
    expect(image).toHaveAttribute("src", "/api/v1/products/p1/gallery/synthetic-image?rendition=thumbnail");
    expect(image).toHaveAttribute("loading", "eager");
    expect(image).toHaveAttribute("fetchpriority", "high");
    expect(image).toHaveAttribute("decoding", "async");
    expect(screen.getByText("正在读取发布信息…")).toBeInTheDocument();
    releaseAuxiliary(json({ products: {} }));
  });

  it("preserves the thumbnail rendition when retrying a failed catalog image", async () => {
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [{ ...product, thumbnail_sha256: "synthetic-image" }] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      return Promise.resolve(json(publications));
    }));
    renderPage();
    const image = await screen.findByRole("img", { name: "Alfombra" });
    fireEvent.error(image);
    fireEvent.click(await screen.findByRole("button", { name: "手动重试" }));
    const retriedImage = await screen.findByRole("img", { name: "Alfombra" });
    expect(retriedImage.getAttribute("src")).toMatch(/\?rendition=thumbnail&retry=\d+$/);
  });

  it("keeps category-filtered results pending until taxonomy arrives", async () => {
    let releaseAuxiliary!: (response: Response) => void;
    const auxiliary = new Promise<Response>((resolve) => { releaseAuxiliary = resolve; });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => String(input).endsWith("/products/catalog")
      ? Promise.resolve(json({ items: [{ ...product, product_type_key: "ai-unclassified" }] })) : auxiliary));
    renderPage("/preview/products?category=leaf");
    await screen.findByText("正在读取分类，稍后显示筛选结果…");
    expect(screen.queryByRole("heading", { name: "没有匹配商品" })).not.toBeInTheDocument();
    expect(screen.queryByText("未分类", { exact: true })).not.toBeInTheDocument();
    expect(screen.getByText("正在读取分类筛选结果…")).toBeInTheDocument();
    expect(screen.getByText("正在读取分类…")).toBeInTheDocument();
    releaseAuxiliary(json(tax().data));
  });

  it("handles auxiliary failures while the catalog request is slow", async () => {
    let releaseCatalog!: (response: Response) => void;
    const catalog = new Promise<Response>((resolve) => { releaseCatalog = resolve; });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return catalog;
      return Promise.resolve(json({ detail: "synthetic auxiliary failure" }, 503));
    }));
    renderPage();
    await screen.findByText(/正在读取商品/);
    releaseCatalog(json({ items: [product] }));
    await screen.findByRole("heading", { name: "Alfombra" });
    await screen.findByText(/分类服务暂不可用/);
    expect(screen.queryByRole("alert", { name: /synthetic auxiliary failure/ })).not.toBeInTheDocument();
  });

  it("does not treat a category filter as empty when taxonomy loading failed", async () => {
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json({ detail: "synthetic taxonomy failure" }, 503));
      return Promise.resolve(json(publications));
    }));
    renderPage("/preview/products?category=leaf");
    await screen.findByText(/分类服务暂不可用/);
    expect(screen.queryByRole("heading", { name: "没有匹配商品" })).not.toBeInTheDocument();
  });

  it("does not let late auxiliary responses from an older refresh overwrite current data", async () => {
    setActor("refresh-race");
    let releaseOldAuxiliary!: (response: Response) => void;
    const oldAuxiliary = new Promise<Response>((resolve) => { releaseOldAuxiliary = resolve; });
    let catalogCalls = 0;
    let publicationCalls = 0;
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) {
        catalogCalls += 1;
        return Promise.resolve(json({ items: [{ ...product, name: catalogCalls === 1 ? "Primero" : "Nuevo" }] }));
      }
      if (url.endsWith("/catalog-publications")) {
        publicationCalls += 1;
        if (publicationCalls === 1) return oldAuxiliary;
        return Promise.resolve(json({ products: {} }));
      }
      return Promise.resolve(json(tax(null).data));
    }));
    renderPage();
    await screen.findByRole("heading", { name: "Primero" });
    fireEvent.click(screen.getByRole("button", { name: "刷新商品列表" }));
    await screen.findByRole("heading", { name: "Nuevo" });
    await screen.findByText("尚未发布");
    releaseOldAuxiliary(json({ products: { p1: { state: "published", pending_count: 0, channels: [] } } }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByText("尚未发布")).toBeInTheDocument();
    expect(screen.queryByText(/分类服务暂不可用/)).not.toBeInTheDocument();
  });

  it("restores detail-return scroll only for the original list history entry", async () => {
    setActor("scroll-editor");
    const scroll = vi.spyOn(window, "scrollTo").mockImplementation(() => {});
    vi.stubGlobal("scrollY", 640);
    let hold = false;
    let finish!: (value: Response) => void;
    const delayed = new Promise<Response>(resolve => { finish = resolve; });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (hold && url.endsWith("/products/catalog")) return delayed;
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      return Promise.resolve(json(publications));
    }));
    render(<MemoryRouter initialEntries={["/products?q=p1&category=leaf&page=1"]}>
      <RouterStateProbe /><Routes><Route path="/products" element={<ProductsListPage />} />
      <Route path="/products/:id" element={<Link to="/products">Fresh list</Link>} /></Routes>
    </MemoryRouter>);
    await screen.findByRole("heading", { name: "Alfombra" });
    fireEvent.click(screen.getByRole("link", { name: "p1" }));
    hold = true;
    fireEvent.click(screen.getByRole("button", { name: "测试后退" }));
    await screen.findByRole("heading", { name: "Alfombra" });
    expect(scroll).toHaveBeenCalledWith({ left: 0, top: 640, behavior: "instant" });
    hold = false;
    finish(json({items:[{...product,name:"Nueva"}]}));
    await screen.findByRole("heading", {name:"Nueva"});
    expect(routerSearch().get("q")).toBe("p1");
    expect(routerSearch().get("category")).toBe("leaf");
    expect(routerSearch().get("page")).toBe("1");
    scroll.mockClear();
    fireEvent.click(screen.getByRole("link", { name: "p1" }));
    fireEvent.click(screen.getByRole("link", { name: "Fresh list" }));
    await screen.findByRole("heading", { name: "Alfombra" });
    expect(scroll).not.toHaveBeenCalled();
    scroll.mockRestore();
  });

  it.each([["mercado_libre", false], ["paris", false], ["mercado_libre", true], ["paris", true]] as const)("renders %s observations, missing=%s", async (channel, missing) => {
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value() { this.setAttribute("open", ""); } });
    const listing = { listing_key: "l1", channel, channel_account_key: "a1", product_key: "p1", external_listing_id: "E1", lifecycle_status: "active", members: [{ external_variant_id: "v1" }, { external_variant_id: "v-missing" }] };
    const values = channel === "paris" ? {
      stock_units: 7, stock_visible: "true", stock_visible_skus: 1, stock_skus: 2,
      "paris.product.image_count": 1, "paris.product.image.0.url": "https://cl-cenco-pim-static.ecomm.cencosud.com/synthetic.jpg",
      "paris.variant.count": 2, "paris.variant.0.external_id": "v1", "paris.variant.0.image_count": 1,
      "paris.variant.0.image.0.url": "https://evil.example/image.jpg", "paris.variant.1.image_count": 1,
      "paris.variant.1.image.0.url": "https://cl-cenco-pim-static.ecomm.cencosud.com/unmatched.jpg",
    } : { "variation.v1.price": 1234, "variation.v1.available_quantity": 0, currency_id: "CLP",
      "variation.v1.picture_ids": "good,bad", "picture.good.url": "https://http2.mlstatic.com/synthetic.jpg", "picture.bad.url": "https://mlstatic.com.evil.example/bad.jpg",
      price: 99999, available_quantity: 99999, "variation.other.price": 88888, "variation.other.picture_ids": "other", "picture.other.url": "https://http2.mlstatic.com/unmatched.jpg" };
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json({ products: { p1: { state: "published", pending_count: 0, channels: [{ channel, accounts: [{ channel_account_key: "a1", display_name: "Synthetic" }] }] } } }));
      if (url.endsWith("/products/p1/listings")) return Promise.resolve(json({ product_key: "p1", listings: [listing], accounts: [], visible_accounts: [] }));
      if (url.endsWith("/listings/a1/l1")) return Promise.resolve(json({ listing, query: { query_status: "succeeded", queried_at: "2026-10-20T00:00:00Z", snapshot: { ...listing, observed_at: "2026-10-20T00:00:00Z", values: missing ? {} : values } } }));
      throw new Error(`Unexpected API ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock); renderPage();
    fireEvent.click(await screen.findByRole("button", { name: channel === "paris" ? "查看Paris发布信息" : "查看美客多发布信息" }));
    if (missing) {
      await screen.findAllByText(/图片未知：渠道未返回图片地址/);
      expect(document.querySelectorAll(".pl-observation-images img")).toHaveLength(0);
      expect(screen.queryByText(/库存汇总：/)).not.toBeInTheDocument();
      if (channel === "paris") expect(screen.getByText(/库存未知：渠道未返回/)).toBeInTheDocument();
      else expect(screen.getAllByText("可售数量：未知（匹配字段未返回）")).toHaveLength(2);
      return;
    }
    await screen.findByText(/部分或全部图片不可用/);
    const images = Array.from(document.querySelectorAll(".pl-observation-images img")); expect(images).toHaveLength(1);
    expect(images[0]).toHaveAttribute("loading", "lazy"); expect(images[0]).toHaveAttribute("referrerpolicy", "no-referrer");
    expect(images[0]?.getAttribute("src")).toContain("synthetic.jpg");
    if (channel === "paris") {
      expect(screen.getByText(/当前渠道观测接口未返回价格/)).toBeInTheDocument();
      expect(screen.getByText(/库存汇总：7/)).toBeInTheDocument();
      expect(screen.getByText(/库存覆盖：1 \/ 2/)).toBeInTheDocument();
      expect(screen.getByText(/缺少外部变体身份/)).toBeInTheDocument();
    } else {
      expect(screen.getByText(/价格：1234/)).toBeInTheDocument(); expect(screen.getByText("可售数量：0")).toBeInTheDocument();
      expect(screen.getByText("可售数量：未知（匹配字段未返回）")).toBeInTheDocument();
      expect(screen.queryByText(/99999|88888/)).not.toBeInTheDocument();
    }
    expect(fetchMock.mock.calls.every(([input]) => new URL(String(input), window.location.origin).origin === window.location.origin)).toBe(true);
  });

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
    expect(screen.getByTitle(/^Casa \/ Textil ·/)).toBeInTheDocument();
    expect(screen.getByRole("link", {name:"p1"})).toHaveTextContent("p1");
    expect(screen.getByRole("button", {name:"复制 p1"})).toBeEnabled();
    fireEvent.change(screen.getByLabelText("搜索商品"), { target: { value: "p1" } });
    expect(routerSearch().get("q")).toBe("p1");
    fireEvent.click(screen.getByRole("button", { name: "Casa1" }));
    expect(routerSearch().get("category")).toBe("root");
    expect(screen.getByRole("link", { name: "p1" })).toHaveAttribute("href", "/preview/products/p1");
  });

  it("explains taxonomy limits and excludes third-level parents and cycle choices", async () => {
    setActor("admin-1");
    const deepTax = { data: {
      ...tax(null).data,
      categories: [
        { category_id: "root", parent_id: null, label: "Casa", sort_order: 0 },
        { category_id: "leaf", parent_id: "root", label: "Textil", sort_order: 1 },
        { category_id: "third", parent_id: "leaf", label: "Calcetines", sort_order: 2 },
      ],
    } };
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(deepTax.data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json(publications));
      throw new Error(`Unexpected API ${url}`);
    }));
    renderPage();
    expect(await screen.findByRole("heading", { name: "Alfombra" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "管理类目" }));
    expect(screen.getByText("类目仅用于商品库导航，树深度最多三级；上级只能选择前两级，编辑时不能选择自身或其后代。")).toBeInTheDocument();
    const parent = screen.getByLabelText("上级类目") as HTMLSelectElement;
    expect(Array.from(parent.options).map((option) => option.textContent)).toEqual(["顶级类目", "Casa", "Casa / Textil"]);
    fireEvent.click(screen.getByRole("button", { name: "取消" }));

    fireEvent.click(screen.getByRole("button", { name: "管理类目" }));
    fireEvent.change(screen.getByLabelText("操作"), { target: { value: "root" } });
    fireEvent.change(screen.getByLabelText("操作"), { target: { value: "root" } });
    const editParent = screen.getByLabelText("上级类目") as HTMLSelectElement;
    expect(Array.from(editParent.options).map((option) => option.textContent)).toEqual(["顶级类目"]);
  });

  it("keeps category selection separate from expansion and expands deep-linked paths", async () => {
    const deepTax = { data: { ...tax().data, categories: [
      { category_id: "root", parent_id: null, label: "Casa", sort_order: 0 },
      { category_id: "middle", parent_id: "root", label: "Textil", sort_order: 1 },
      { category_id: "leaf", parent_id: "middle", label: "Alfombras", sort_order: 2 },
    ], items: [{ ...tax().data.items[0], category_id: "leaf", category_path: ["root", "middle", "leaf"] }] } };
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(deepTax.data));
      return Promise.resolve(json(publications));
    }));
    renderPage("/preview/products?category=leaf");
    await screen.findByRole("heading", { name: "Alfombra" });
    expect(await screen.findByRole("button", { name: "收起Casa子类" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: "收起Textil子类" })).toHaveAttribute("aria-expanded", "true");
    const leaf = screen.getByRole("button", { name: "Alfombras1" });
    expect(leaf).toHaveAttribute("aria-current", "page");
    fireEvent.click(screen.getByRole("button", { name: "收起Casa子类" }));
    expect(screen.getByRole("button", { name: "展开Casa子类" })).toHaveAttribute("aria-expanded", "false");
  });

  it("counts categories against the selected active or archived product view, including missing projections", async () => {
    const products = [product, { ...product, product_key: "p2", name: "Unprojected" }, { ...product, product_key: "p3", name: "Archived", status: "archived" }];
    const taxonomy = { ...tax().data, items: [tax().data.items[0], { ...tax().data.items[0], product_key: "p3" }] };
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: products }));
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(taxonomy));
      return Promise.resolve(json({ products: {} }));
    }));
    renderPage();
    await screen.findByRole("heading", { name: "Alfombra" });
    expect(screen.getByRole("button", { name: "Casa1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "待分类1" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "历史商品" }));
    expect(await screen.findByRole("heading", { name: "Archived" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Casa1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "待分类0" })).toBeInTheDocument();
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

  it("collapses an unknown classification notice without unlocking writes and keeps the original retry", async () => {
    setActor("editor-1");
    const fetchMock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) return Promise.resolve(json({ items: [product] }));
      if (url.endsWith("/catalog/classifications") && init.method === "POST") {
        if (fetchMock.mock.calls.filter(([, call]) => call?.method === "POST").length === 1) {
          return Promise.resolve(new Response("{\"data\":", { status: 200, headers: { "Content-Type": "application/json" } }));
        }
        return Promise.resolve(json({ replayed: true, items: [{ product_key: "p1", category_id: "leaf", category_path: ["root", "leaf"], classification_source: "manual", classification_version: 5, needs_refinement: false }] }));
      }
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax(null).data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json(publications));
      throw new Error(`Unexpected API ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage();
    fireEvent.click(await screen.findByRole("checkbox", { name: "选择商品" }));
    fireEvent.change(screen.getByLabelText("批量归类"), { target: { value: "leaf" } });
    fireEvent.click(screen.getByRole("button", { name: "应用" }));
    expect(await screen.findByText(/上次写入结果未知/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "收起提示" }));
    expect(screen.queryByText(/上次写入结果未知/)).not.toBeInTheDocument();
    expect(screen.getByText("分类请求尚未核对，新的分类写入已锁定。")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "选择商品" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "应用" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "管理类目" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "用原请求重试" })).toBeEnabled();
    const postCalls = () => fetchMock.mock.calls.filter(([input, call]) => String(input).endsWith("/catalog/classifications") && call?.method === "POST");
    expect(postCalls()).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "展开提示" }));
    expect(screen.getByText(/上次写入结果未知/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "收起提示" }));
    expect(screen.getByText("分类请求尚未核对，新的分类写入已锁定。")).toBeInTheDocument();
    expect(postCalls()).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "用原请求重试" }));
    expect(await screen.findByText("分类请求已安全重放。")).toBeInTheDocument();
    expect(postCalls()).toHaveLength(2);
    expect(new Headers(postCalls()[1]?.[1]?.headers).get("Idempotency-Key")).toBe(new Headers(postCalls()[0]?.[1]?.headers).get("Idempotency-Key"));
    expect(JSON.parse(String(postCalls()[1]?.[1]?.body))).toEqual(JSON.parse(String(postCalls()[0]?.[1]?.body)));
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

  it("prioritises the first row and reuses prefetched images without exposing hidden cards", async () => {
    setActor("editor-1");
    const rows = Array.from({ length: 36 }, (_, index) => ({ ...product, thumbnail_sha256: "image", product_key: `p${String(index).padStart(2, "0")}`, name: `Product ${index}` }));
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
    const first = screen.getAllByRole("img");
    expect(first).toHaveLength(24);
    expect(first.slice(0, 5).every(img => img.getAttribute("fetchpriority") === "high")).toBe(true);
    expect(first[5]).toHaveAttribute("loading", "eager");
    expect(first[23]).toHaveAttribute("loading", "lazy");
    expect(first[23]).toHaveAttribute("fetchpriority", "low");
    first.forEach(img => fireEvent.load(img));
    const next = await waitFor(() => {
      const image = document.querySelector('img[alt="Product 24"]');
      expect(image).toBeInTheDocument();
      return image;
    });
    expect(next).not.toBeVisible();
    expect(document.querySelector('img[alt="Product 29"]')).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(screen.getByRole("img", { name: "Product 24" })).toBe(next);
    expect(screen.getAllByRole("img")).toHaveLength(12);
    expect(first[0]).not.toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    expect(screen.getByRole("img", { name: "Product 0" })).toBe(first[0]);
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(screen.getByRole("heading", { name: "Product 25" })).toBeInTheDocument();
    expect(routerSearch().get("page")).toBe("2");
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
    expect(screen.getByRole("link", { name: "打开商品渠道详情" })).toHaveAttribute("href", "/preview/products/p1/channels");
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

  it("preserves the last successful catalog and its observation time after refresh fails", async () => {
    setActor("editor-1");
    let catalogReads = 0;
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/products/catalog")) {
        catalogReads += 1;
        return Promise.resolve(catalogReads === 1 ? json({ items: [product] }) : json({ error: { code: "internal_error" } }, 503));
      }
      if (url.endsWith("/catalog/classifications")) return Promise.resolve(json(tax().data));
      if (url.endsWith("/catalog-publications")) return Promise.resolve(json(publications));
      throw new Error(`Unexpected API ${url}`);
    }));
    renderPage();
    expect(await screen.findByRole("heading", { name: "Alfombra" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "刷新商品列表" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/上次成功读取：.+当前仍显示该次结果/);
    expect(screen.getByRole("heading", { name: "Alfombra" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "商品库" })).toBeInTheDocument();
  });
});

it.each(["admin", "viewer"])("starts authorized metrics without waiting for catalog (%s)", (role) => {
  const sales = document.createElement("meta");
  sales.name = "app-sales-enabled";
  sales.content = "1";
  const identity = document.createElement("meta");
  identity.name = "app-role";
  identity.content = role;
  document.head.append(sales, identity);
  const fetcher = vi.fn<(url: string) => Promise<Response>>(() => new Promise<Response>(() => {}));
  vi.stubGlobal("fetch", fetcher);
  try {
    renderPage();
    const urls = fetcher.mock.calls.map(([url]) => String(url));
    expect(urls.some(url => url.endsWith("/products/catalog"))).toBe(true);
    expect(urls.filter(url => url.includes("catalog-metrics"))).toHaveLength(role === "viewer" ? 0 : 1);
  } finally {
    sales.remove();
    identity.remove();
  }
});

it("defaults to descending 30-day sales and allows switching back to newest", async () => {
  const sales = document.createElement("meta");
  sales.name = "app-sales-enabled";
  sales.content = "1";
  document.head.append(sales);
  const stats = {daily:[], ml:0, after:0, returned:0, stars:null, count:0, partial:false};
  let release!: () => void;
  const delay = new Promise<void>(resolve => { release = resolve; });
  const older = {...product, product_key:"p2", intake_created_at:"2026-09-01T00:00:00Z"};
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/products/catalog")) return json({items:[product, older]});
    if (url.endsWith("/catalog/classifications")) return json(tax().data);
    if (url.endsWith("/catalog-publications")) return json(publications);
    if (url.endsWith("catalog-metrics?days=30")) { await delay; return json({partial:false, start:"2026-11-01", end:"2026-11-30", stores:[],
      products:{p1:{...stats,units:0,partial:true,count:3},p2:{...stats,stars:4.25,count:12,units:472,ml:321,by_store:[{name:"Demo",platform:"ML",units:321}],after:8,after_base:302,after_ml_only:true,returned:1,after_missing:["test"],return_missing:["test"]}}}); }
    throw new Error(url);
  }));
  try {
    renderPage();
    await screen.findByRole("button",{name:/销量/});
    expect(document.querySelector(".pl-key")).toBeNull();
    release();
    await screen.findByText("统计口径");
    expect(screen.getByRole("img",{name:/ML 321 件 · 68.0%.*Paris 151 件 · 32.0%.*Demo/})).toBeVisible();
    expect(screen.getByRole("img",{name:"所选期间无销量"}).querySelector(".pl-share-track")?.childElementCount).toBe(0);
    expect(screen.getByText("8 单*")).toBeVisible();
    expect(screen.getByText("★ 4.25 (12)")).toBeVisible();
    expect(screen.getByText("待核对")).toBeVisible();
    expect(screen.queryByText(/条明细/)).toBeNull();
    expect(screen.getByText("2.65%*")).toBeVisible();
    expect(screen.queryByText("退回")).toBeNull();
    expect(screen.getByText("ML 售后率").closest("a")?.getAttribute("href")).toContain("?view=returns&days=");
    expect(screen.getByRole("button",{name:/销量/})).toHaveAttribute("aria-pressed","true");
    expect(document.querySelector(".pl-key")).toHaveTextContent("p2");
    fireEvent.click(screen.getByRole("button",{name:/最新入库/}));
    expect(document.querySelector(".pl-key")).toHaveTextContent("p1");
  } finally { sales.remove(); }
});
