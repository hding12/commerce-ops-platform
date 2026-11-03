import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { MercadoCategoryBrowser } from "./MercadoCategoryBrowser";
import { PublishCategorySection } from "./PublishCategorySection";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";

function snapshot(overrides: Record<string, unknown> = {}): PublishDraftSnapshot {
  return {
    version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-1",
    title: "Vestido", description: "Texto", customFutureKey: { keep: true },
    category: null, parisClassification: null,
    categoryAttributes: { COLOR: "azul", OLD_ONLY: "manual" },
    attributeSources: { COLOR: "manual", OLD_ONLY: "manual" },
    variationDims: ["SIZE", "OLD_DIM"],
    variationAttributes: { sku1: { SIZE: "M", OLD_DIM: "X" } },
    variationAttributeSources: { sku1: { SIZE: "manual", OLD_DIM: "manual" } },
    selected: [{ internal_sku: "sku1", price: "10", qty: "1" }],
    ...overrides,
  } as PublishDraftSnapshot;
}
function response(data: unknown, status = 200) {
  return new Response(JSON.stringify(status >= 400 ? data : { data }), { status, headers: { "Content-Type": "application/json" } });
}
function installFetch(handler: (url: string, init: RequestInit) => Promise<Response> | Response) {
  const fetchMock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => handler(String(input), init));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const pricing = (categoryId: string) => ({
  category_id: categoryId, eligible_channel_ids: ["ch-paris", "ch-easy"], eligibility_source: "category_config",
  stores: [{ id: "store-paris", name: "Paris Ecommers", channel_id: "ch-paris" }, { id: "store-easy", name: "Easy CL Ecommerce", channel_id: "ch-easy" }],
  price_types: [{ id: "price", name: "Precio" }, { id: "other", name: "Mayorista" }], retrieved_at: "2026-10-21T00:00:00Z",
});

describe("PublishCategorySection", () => {
  it("parses the real data envelope through apiRequest and preserves compatible snapshot fields", async () => {
    const onChange = vi.fn();
    const fetchMock = installFetch((url) => {
      if (url.includes("/categories/search")) return response({ search_term: "Vestido", searched_at: "2026-10-21T00:00:00Z", candidates: [{ category_id: "cat-new", name: "Vestidos", path_status: "verified", path_from_root: [{ id: "root", name: "Ropa" }, { id: "cat-new", name: "Vestidos" }] }] });
      if (url.includes("/categories/cat-new/attributes")) return response({ category_id: "cat-new", attributes: [
        { attribute_id: "COLOR", allow_variations: false }, { attribute_id: "SIZE", allow_variations: true },
      ] });
      if (url.includes("/accounts/account-1/check")) return response({ account: { channel_account_key: "account-1", check: { publishing_model: "legacy" } } });
      throw new Error(`Unexpected API: ${url}`);
    });
    render(<PublishCategorySection snapshot={snapshot()} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "搜索官方候选" }));
    await screen.findByText("Vestidos");
    fireEvent.click(screen.getByRole("button", { name: /Vestidos/ }));
    fireEvent.click(await screen.findByRole("button", { name: "应用并移除不兼容属性" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledOnce());
    const next = onChange.mock.calls[0]?.[0] as PublishDraftSnapshot;
    expect(next.category).toEqual({ category_id: "cat-new", name: "Vestidos" });
    expect(next.categoryAttributes).toEqual({ COLOR: "azul" });
    expect(next.attributeSources).toEqual({ COLOR: "manual" });
    expect(next.variationDims).toEqual(["SIZE", "OLD_DIM"]);
    expect(next.variationAttributes).toEqual({ sku1: { SIZE: "M", OLD_DIM: "X" } });
    expect(next.variationAttributeSources).toEqual({ sku1: { SIZE: "manual", OLD_DIM: "manual" } });
    expect(next.selected).toEqual([{ internal_sku: "sku1", price: "10", qty: "1" }]);
    expect(next.customFutureKey).toEqual({ keep: true });
    expect(fetchMock).toHaveBeenCalled(); // uses the actual shared apiRequest client; only fetch is synthetic
  });

  it("batches every recommendation term and keeps same-family Paris leaf candidates independently selectable", async () => {
    const onChange = vi.fn();
    const fetchMock = installFetch((url, init) => {
      if (!url.includes("category-recommendation")) throw new Error(`Unexpected API: ${url}`);
      const body = JSON.parse(String(init?.body)) as { search_terms: string[] };
      const firstBatch = body.search_terms[0] === "Vestido";
      return response({ source_revision_id: "revision-1", candidates: firstBatch ? [
        { family_id: "family-1", family_name: "Mujer", category_id: "leaf-1", category_name: "Vestidos", official_path: "Mujer / Vestidos", source_search_terms: body.search_terms },
        { family_id: "family-1", family_name: "Mujer", category_id: "leaf-2", category_name: "Faldas", official_path: "Mujer / Faldas", source_search_terms: body.search_terms },
      ] : [{ family_id: "family-1", family_name: "Mujer", category_id: "leaf-1", category_name: "Vestidos", official_path: "Mujer / Vestidos", source_search_terms: body.search_terms }],
      recommendation: { recommended_family_id: "family-1", recommended_category_id: "leaf-1", reason: "名称匹配。" } });
    });
    render(<PublishCategorySection snapshot={snapshot()} onChange={onChange} channel="paris" />);
    fireEvent.change(screen.getByLabelText("补充搜索词（每行一个）"), { target: { value: Array.from({ length: 25 }, (_, i) => `term-${i + 1}`).join("\n") } });
    fireEvent.click(screen.getByRole("button", { name: "分析推荐类目" }));
    await screen.findByText(/已按 3 批关键词取得一致推荐/);
    const recommendationCalls = fetchMock.mock.calls.filter(([url]) => String(url).includes("category-recommendation"));
    expect(recommendationCalls).toHaveLength(3);
    expect(recommendationCalls.map(([, init]) => (JSON.parse(String(init?.body)) as { search_terms: string[] }).search_terms.length)).toEqual([12, 12, 2]);
    const idempotencyKeys = recommendationCalls.map(([, init]) => new Headers(init?.headers).get("Idempotency-Key"));
    expect(idempotencyKeys.every((key) => Boolean(key))).toBe(true);
    expect(new Set(idempotencyKeys).size).toBe(3);
    expect(screen.getAllByRole("button", { name: /Mujer ·/ })).toHaveLength(2);
    expect(screen.getByRole("button", { name: /Mujer · Faldas/ })).toBeInTheDocument();
  });

  it("keeps successful recommendations visible with an explicit partial-batch state", async () => {
    let calls = 0;
    installFetch((url) => {
      if (!url.includes("category-recommendation")) throw new Error(`Unexpected API: ${url}`);
      calls += 1;
      return calls === 1 ? response({ source_revision_id: "revision-1", candidates: [{ category_id: "cat-1", name: "Vestidos" }], recommendation: { recommended_category_id: "cat-1", reason: "名称匹配。" } })
        : response({ error: { code: "internal_error" } }, 500);
    });
    render(<PublishCategorySection snapshot={snapshot()} onChange={vi.fn()} channel="mercado_libre" />);
    fireEvent.change(screen.getByLabelText("补充搜索词（每行一个）"), { target: { value: Array.from({ length: 12 }, (_, i) => `term-${i + 1}`).join("\n") } });
    fireEvent.click(screen.getByRole("button", { name: "分析推荐类目" }));
    await screen.findByText("已成功 1 / 2 批；部分结果不可用，请手动核对官方候选。");
    expect(screen.getByRole("button", { name: /Vestidos/ })).toBeInTheDocument();
    expect(screen.getByText("没有一致且可核对的官方候选，请手动搜索并选择。")).toBeInTheDocument();
  });

  it("clears stale candidates after an all-failed retry and preserves the confirmed category", async () => {
    let calls = 0;
    installFetch((url) => {
      if (!url.includes("category-recommendation")) throw new Error(`Unexpected API: ${url}`);
      calls += 1;
      if (calls === 1) return response({ source_revision_id: "revision-1", candidates: [{ category_id: "stale-cat", name: "Stale recommendation" }], recommendation: { recommended_category_id: "stale-cat", reason: "旧推荐结果。" } });
      if (calls < 5) return response({ error: { code: "internal_error" } }, 500);
      return response({ source_revision_id: "revision-1", candidates: [{ category_id: "fresh-cat", name: "Fresh retry recommendation" }], recommendation: { recommended_category_id: "fresh-cat", reason: "新的推荐结果。" } });
    });
    render(<PublishCategorySection snapshot={snapshot({ category: { category_id: "confirmed-cat", name: "Confirmed path" } })} onChange={vi.fn()} channel="mercado_libre" />);
    fireEvent.change(screen.getByLabelText("补充搜索词（每行一个）"), { target: { value: Array.from({ length: 12 }, (_, i) => `retry-${i + 1}`).join("\n") } });
    fireEvent.click(screen.getByRole("button", { name: "分析推荐类目" }));
    await screen.findByText("已成功 1 / 2 批；部分结果不可用，请手动核对官方候选。");
    expect(screen.getByRole("button", { name: /Stale recommendation/ })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "分析推荐类目" }));
    await screen.findByRole("alert");
    expect(screen.queryByRole("button", { name: /Stale recommendation/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/正在按当前商品版本分析/)).not.toBeInTheDocument();
    await screen.findByText("本次推荐未取得可用候选；当前已确认类目保持不变，可重试或手动搜索。");
    expect(screen.getByText("Confirmed path · confirmed-cat")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "分析推荐类目" }));
    await screen.findByText(/已按 2 批关键词取得一致推荐/);
    expect(screen.getByRole("button", { name: /Fresh retry recommendation/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Stale recommendation/ })).not.toBeInTheDocument();
    expect(screen.getByText("Confirmed path · confirmed-cat")).toBeInTheDocument();
  });

  it("restores Paris pricing eligibility, preserves selected eligible sites and legacy price type", async () => {
    const onChange = vi.fn();
    const saved = snapshot({ category: { category_id: "family-1", name: "Mujer" },
      parisClassification: { category_id: "leaf-1", name: "Vestidos", path: "Mujer / Vestidos" },
      parisPricing: { selectedStorePriceIds: ["store-easy"], storePriceId: "store-easy", priceTypeId: "stale", siteSelectionInitialized: true, samePrice: false } });
    const fetchMock = installFetch((url) => url.includes("paris/pricing-options") ? response(pricing("leaf-1")) : (() => { throw new Error(`Unexpected API: ${url}`); })());
    const view = render(<PublishCategorySection snapshot={saved} onChange={onChange} channel="paris" />);
    await screen.findByLabelText("Easy CL Ecommerce");
    expect(screen.getByLabelText("Easy CL Ecommerce")).toBeChecked();
    expect(screen.getByLabelText("Paris Ecommers")).not.toBeChecked();
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain("category_id=leaf-1");
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ parisPricing: expect.objectContaining({ selectedStorePriceIds: ["store-easy"], priceTypeId: "price" }) })));
    view.rerender(<PublishCategorySection snapshot={onChange.mock.calls[0]?.[0] as PublishDraftSnapshot} onChange={onChange} channel="paris" />);
    expect(screen.getByLabelText("价格类型")).toHaveValue("price");
  });

  it("does not initialize pricing draft values while the section is read-only", async () => {
    const onChange = vi.fn();
    let calls = 0;
    installFetch((url) => {
      if (!url.includes("pricing-options")) throw new Error(`Unexpected API: ${url}`);
      calls += 1;
      return response(pricing("leaf-1"));
    });
    const saved = snapshot({ category: { category_id: "family-1", name: "Mujer" },
      parisClassification: { category_id: "leaf-1", name: "Vestidos", path: "Mujer / Vestidos" },
      parisPricing: { selectedStorePriceIds: [], siteSelectionInitialized: false } });
    const view = render(<PublishCategorySection snapshot={saved} onChange={onChange} channel="paris" disabled />);
    await screen.findByLabelText("Paris Ecommers");
    expect(onChange).not.toHaveBeenCalled();
    view.rerender(<PublishCategorySection snapshot={saved} onChange={onChange} channel="paris" />);
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ parisPricing: expect.objectContaining({ selectedStorePriceIds: ["store-paris", "store-easy"] }) })));
    expect(calls).toBe(2);
  });

  it("allows retry after pricing eligibility fails", async () => {
    let calls = 0;
    installFetch((url) => {
      if (!url.includes("pricing-options")) throw new Error(`Unexpected API: ${url}`);
      calls += 1;
      return calls === 1 ? response({ error: { code: "internal_error" } }, 500) : response(pricing("leaf-1"));
    });
    render(<PublishCategorySection snapshot={snapshot({ category: { category_id: "family-1", name: "Mujer" }, parisClassification: { category_id: "leaf-1", name: "Vestidos", path: "Mujer / Vestidos" } })} onChange={vi.fn()} channel="paris" />);
    await screen.findByRole("button", { name: "重试站点资格" });
    fireEvent.click(screen.getByRole("button", { name: "重试站点资格" }));
    await screen.findByLabelText("Paris Ecommers");
    expect(calls).toBe(2);
  });

  it("keeps a concurrently edited title when a selection confirmation is pending", async () => {
    const onChange = vi.fn();
    let resolveSchema: ((value: Response) => void) | undefined;
    installFetch((url) => {
      if (url.includes("/categories/search")) return response({ search_term: "Vestido", searched_at: "2026-10-21T00:00:00Z", candidates: [{ category_id: "cat-new", name: "Vestidos" }] });
      if (url.includes("/categories/cat-new/attributes")) return new Promise<Response>((resolve) => { resolveSchema = resolve; });
      if (url.includes("/accounts/account-1/check")) return response({ account: { channel_account_key: "account-1", check: { publishing_model: "legacy" } } });
      throw new Error(`Unexpected API: ${url}`);
    });
    const view = render(<PublishCategorySection snapshot={snapshot()} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "搜索官方候选" }));
    fireEvent.click(await screen.findByRole("button", { name: /Vestidos/ }));
    await waitFor(() => expect(resolveSchema).toBeDefined());
    view.rerender(<PublishCategorySection snapshot={snapshot({ title: "Title edited during request" })} onChange={onChange} channel="mercado_libre" />);
    resolveSchema?.(response({ category_id: "cat-new", attributes: [{ attribute_id: "COLOR" }] }));
    fireEvent.click(await screen.findByRole("button", { name: "应用并移除不兼容属性" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledOnce());
    expect(onChange.mock.calls[0]?.[0]).toMatchObject({ title: "Title edited during request", category: { category_id: "cat-new" } });
  });

  it("recomputes category and Paris pricing patches from edits made while eligibility is loading", async () => {
    const onChange = vi.fn();
    let resolvePricing: ((value: Response) => void) | undefined;
    installFetch((url) => {
      if (url.includes("categories/search")) return response({ search_term: "Vestido", searched_at: "now", candidates: [{ category_id: "leaf-1", family_id: "family-1", family_name: "Mujer", category_name: "Vestidos", name: "Vestidos", path: "Mujer / Vestidos" }] });
      if (url.includes("family-1/categories")) return response({ family_id: "family-1", categories: [{ category_id: "leaf-1", name: "Vestidos", path: "Mujer / Vestidos", is_selectable: true }], retrieved_at: "now" });
      if (url.includes("categories/family-1/attributes")) return response({ category_id: "family-1", attributes: [{ attribute_id: "COLOR", allow_variations: false }] });
      if (url.includes("variant-attributes")) return response({ category_id: "family-1", attributes: [{ attribute_id: "SIZE", allow_variations: true }] });
      if (url.includes("paris/pricing-options")) return new Promise<Response>((resolve) => { resolvePricing = resolve; });
      throw new Error(`Unexpected API: ${url}`);
    });
    const view = render(<PublishCategorySection snapshot={snapshot()} onChange={onChange} channel="paris" />);
    fireEvent.click(screen.getByRole("button", { name: "搜索官方候选" }));
    fireEvent.click(await screen.findByRole("button", { name: /Mujer · Vestidos/ }));
    await waitFor(() => expect(resolvePricing).toBeDefined());
    view.rerender(<PublishCategorySection snapshot={snapshot({ categoryAttributes: { COLOR: "rojo", OLD_ONLY: "edited" }, attributeSources: { COLOR: "manual", OLD_ONLY: "manual" }, parisPricing: { selectedStorePriceIds: ["store-easy"], storePriceId: "store-easy", siteSelectionInitialized: true, samePrice: false } })} onChange={onChange} channel="paris" />);
    resolvePricing?.(response(pricing("leaf-1")));
    fireEvent.click(await screen.findByRole("button", { name: "应用并移除不兼容属性" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledOnce());
    expect(onChange.mock.calls[0]?.[0]).toMatchObject({ categoryAttributes: { COLOR: "rojo" }, parisPricing: { selectedStorePriceIds: ["store-easy"], storePriceId: "store-easy", samePrice: false } });
  });

  it("uses the live Mercado Libre account check to retain User Product hierarchy variations", async () => {
    const onChange = vi.fn();
    installFetch((url) => {
      if (url.includes("categories/search")) return response({ search_term: "Vestido", searched_at: "now", candidates: [{ category_id: "cat-up", name: "Vestidos" }] });
      if (url.includes("categories/cat-up/attributes")) return response({ category_id: "cat-up", attributes: [{ attribute_id: "COLOR", hierarchy: "ITEM", allow_variations: false }] });
      if (url.includes("accounts/account-1/check")) return response({ account: { channel_account_key: "account-1", check: { publishing_model: "user_product" } } });
      throw new Error(`Unexpected API: ${url}`);
    });
    render(<PublishCategorySection snapshot={snapshot({ categoryAttributes: { COLOR: "rojo" }, attributeSources: { COLOR: "manual" }, variationDims: ["COLOR"], variationAttributes: { sku1: { COLOR: "rojo" } }, variationAttributeSources: { sku1: { COLOR: "manual" } } })} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "搜索官方候选" }));
    fireEvent.click(await screen.findByRole("button", { name: /Vestidos/ }));
    fireEvent.click(await screen.findByRole("button", { name: "应用并移除不兼容属性" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledOnce());
    expect(onChange.mock.calls[0]?.[0]).toMatchObject({ categoryAttributes: {}, variationDims: ["COLOR"], variationAttributes: { sku1: { COLOR: "rojo" } } });
  });

  it("supports the full Paris family/leaf pair and exact pricing fields", async () => {
    const onChange = vi.fn();
    const fetchMock = installFetch((url) => {
      if (url.includes("category-recommendation")) return response({ source_revision_id: "revision-1", candidates: [
        { family_id: "family-1", family_name: "Mujer", category_id: "leaf-1", category_name: "Vestidos", official_path: "Mujer / Vestidos", source_search_terms: ["Vestido"] },
      ], recommendation: { recommended_family_id: "family-1", recommended_category_id: "leaf-1", reason: "商品名称相符。", uncertainties: ["请核对使用场景"] } });
      if (url.includes("/paris/families/family-1/categories")) return response({ family_id: "family-1", categories: [{ category_id: "leaf-1", name: "Vestidos", path: "Mujer / Vestidos", is_selectable: true }], retrieved_at: "2026-10-21T00:00:00Z" });
      if (url.includes("/categories/family-1/attributes")) return response({ category_id: "family-1", attributes: [{ attribute_id: "COLOR", allow_variations: false }] });
      if (url.includes("/variant-attributes")) return response({ category_id: "family-1", attributes: [{ attribute_id: "SIZE", allow_variations: true }] });
      if (url.includes("/paris/pricing-options")) return response(pricing("leaf-1"));
      throw new Error(`Unexpected API: ${url}`);
    });
    render(<PublishCategorySection snapshot={snapshot()} onChange={onChange} channel="paris" />);
    fireEvent.click(screen.getByRole("button", { name: "分析推荐类目" }));
    fireEvent.click(await screen.findByRole("button", { name: "复核并采用家族与具体类目" }));
    await screen.findByRole("button", { name: "应用并移除不兼容属性" });
    fireEvent.click(screen.getByRole("button", { name: "应用并移除不兼容属性" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledOnce());
    const applied = onChange.mock.calls[0]?.[0] as PublishDraftSnapshot;
    expect(applied).toMatchObject({
      category: { category_id: "family-1", name: "Mujer" },
      parisClassification: { category_id: "leaf-1", name: "Vestidos", path: "Mujer / Vestidos" },
      parisPricing: { selectedStorePriceIds: ["store-paris", "store-easy"], storePriceId: "store-paris", priceTypeId: "price", siteSelectionInitialized: true, samePrice: true },
      categoryAttributes: { COLOR: "azul" }, variationDims: ["SIZE", "OLD_DIM"],
    });
    expect(fetchMock.mock.calls.map(([url]) => String(url))).toEqual(expect.arrayContaining([
      expect.stringContaining("family-1/categories"), expect.stringContaining("categories/family-1/attributes"), expect.stringContaining("variant-attributes"), expect.stringContaining("paris/pricing-options?channel_account_key=account-1&category_id=leaf-1"),
    ]));
  });

  it("ignores a slower response for the previous query", async () => {
    let resolveOld: ((value: Response) => void) | undefined;
    installFetch((url) => {
      if (!url.includes("categories/search")) throw new Error("Unexpected API");
      if (url.includes("q=old")) return new Promise<Response>((resolve) => { resolveOld = resolve; });
      return response({ search_term: "new", searched_at: "2026-10-21T00:00:00Z", candidates: [{ category_id: "new", name: "New result" }] });
    });
    render(<PublishCategorySection snapshot={snapshot({ title: "old" })} onChange={vi.fn()} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "搜索官方候选" }));
    fireEvent.change(screen.getByLabelText("商品关键词"), { target: { value: "new" } });
    fireEvent.click(screen.getByRole("button", { name: "搜索官方候选" }));
    await screen.findByText("New result");
    resolveOld?.(response({ search_term: "old", searched_at: "2026-10-21T00:00:00Z", candidates: [{ category_id: "old", name: "Old result" }] }));
    await waitFor(() => expect(screen.queryByText("Old result")).not.toBeInTheDocument());
  });

  it("shows API failures without changing the snapshot", async () => {
    const onChange = vi.fn();
    installFetch(() => response({ error: { code: "internal_error" } }, 500));
    render(<PublishCategorySection snapshot={snapshot()} onChange={onChange} channel="mercado_libre" />);
    fireEvent.click(screen.getByRole("button", { name: "搜索官方候选" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("服务暂时无法完成请求");
    expect(onChange).not.toHaveBeenCalled();
  });
});


const rootNode = { category_id: "MLC100", name: "Ropa" };
const leafNode = { category_id: "MLC101", name: "Vestidos" };
function treeResult(category: string | null, selectable = true) {
  return { site_id: "MLC", retrieved_at: "2026-11-03T00:00:00Z",
    current_category: category ? { ...(category === "MLC100" ? rootNode : leafNode),
      path_from_root: [{ id: "MLC100", name: "Ropa" }, ...(category === "MLC101" ? [{ id: "MLC101", name: "Vestidos" }] : [])],
      is_selectable: category === "MLC101" && selectable } : null,
    children: category === null ? [rootNode] : category === "MLC100" ? [leafNode] : [] };
}

describe("ML category path browsing", () => {
  it("browses without changing the draft and applies a leaf through the existing attribute confirmation", async () => {
    const onChange = vi.fn();
    installFetch((url) => {
      if (url.includes("/mercado/categories/tree")) return response(treeResult(new URL(url, "http://fixture").searchParams.get("category_id")));
      if (url.includes("/attributes")) return response({ category_id: "MLC101", attributes: [{ attribute_id: "COLOR", allow_variations: false }] });
      if (url.includes("/check")) return response({ account: { channel_account_key: "account-1", check: { publishing_model: "legacy" } } });
      throw new Error(url);
    });
    render(<PublishCategorySection snapshot={snapshot()} onChange={onChange} channel="mercado" />);
    fireEvent.click(screen.getByRole("button", { name: "按类目路径选择" }));
    fireEvent.click(await screen.findByRole("button", { name: "浏览 Ropa" }));
    fireEvent.click(await screen.findByRole("button", { name: "浏览 Vestidos" }));
    const use = await screen.findByRole("button", { name: "使用此类目" });
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(use);
    fireEvent.click(await screen.findByRole("button", { name: "应用并移除不兼容属性" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledOnce());
    expect(onChange.mock.calls[0]?.[0].category).toEqual({ category_id: "MLC101", name: "Vestidos" });
    expect(onChange.mock.calls[0]?.[0].categoryAttributes).toEqual({ COLOR: "azul" });
  });

  it("supports breadcrumb return, failed query retry, unavailable leaves and disabled controls", async () => {
    let fail = true;
    installFetch((url) => {
      const category = new URL(url, "http://fixture").searchParams.get("category_id");
      if (category === "MLC101" && fail) { fail = false; return response({ error: { code: "unavailable", message: "读取失败" } }, 503); }
      return response(treeResult(category, false));
    });
    const view = render(<MercadoCategoryBrowser account="account-1" onChoose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "按类目路径选择" }));
    fireEvent.click(await screen.findByRole("button", { name: "浏览 Ropa" }));
    fireEvent.click(await screen.findByRole("button", { name: "浏览 Vestidos" }));
    fireEvent.click(await screen.findByRole("button", { name: "重试类目查询" }));
    await screen.findByText("此类目暂不可用于发布，请返回上级选择其他类目。");
    expect(screen.queryByRole("button", { name: "使用此类目" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "返回 Ropa" }));
    await screen.findByRole("button", { name: "浏览 Vestidos" });
    view.rerender(<MercadoCategoryBrowser account="account-1" onChoose={vi.fn()} disabled />);
    expect(screen.getByRole("button", { name: "浏览 Vestidos" })).toBeDisabled();
  });

  it("discards a late result when the account changes", async () => {
    let release: ((r: Response) => void) | undefined;
    installFetch((url) => url.includes("account-1") ? new Promise<Response>((resolve) => { release = resolve; }) : response(treeResult(null)));
    const onChoose = vi.fn();
    const view = render(<MercadoCategoryBrowser account="account-1" onChoose={onChoose} />);
    fireEvent.click(screen.getByRole("button", { name: "按类目路径选择" }));
    view.rerender(<MercadoCategoryBrowser account="account-2" onChoose={onChoose} />);
    release?.(response(treeResult("MLC101")));
    await waitFor(() => expect(screen.queryByRole("button", { name: "使用此类目" })).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "按类目路径选择" }));
    await screen.findByRole("button", { name: "浏览 Ropa" });
    expect(onChoose).not.toHaveBeenCalled();
  });
});
