import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PublishPricingSection, validatePricingSnapshot } from "./PublishPricingSection";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";

function snapshot(overrides: Record<string, unknown> = {}): PublishDraftSnapshot {
  return { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-1",
    category: { category_id: "category-1" }, parisClassification: { category_id: "leaf-1" },
    modeValue: "one_listing_with_variations", title: "manual", unknownFuture: { keep: true },
    selected: [{ internal_sku: "sku-1", sale_identity: "sku-1", price: "1000", qty: "2", units: "1", seller_sku: "sell-1", otherMemberField: "preserve" },
      { internal_sku: "sku-2", sale_identity: "sku-2", price: "1000", qty: "1", units: "2" }],
    parisPricing: { selectedStorePriceIds: [], siteSelectionInitialized: true, samePrice: true, priceOverrides: {} },
    ...overrides } as PublishDraftSnapshot;
}
function response(data: unknown, status = 200) {
  return new Response(JSON.stringify(status >= 400 ? data : { data }), { status, headers: { "Content-Type": "application/json" } });
}
function installFetch(handler: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const fetchMock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => handler(String(input), init));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
function mlCheck(model: "legacy" | "user_product" = "legacy") {
  return response({ account: { channel_account_key: "account-1", check: { ok: true, publishing_model: model } } });
}
function pricing(categoryId = "leaf-1", eligibleChannels = ["channel-paris", "channel-easy"]) {
  return response({ category_id: categoryId, stores: [
    { id: "store-paris", name: "Paris Ecommers", channel_id: "channel-paris" },
    { id: "store-easy", name: "Easy CL Ecommerce", channel_id: "channel-easy" },
    { id: "store-other", name: "Otro", channel_id: "channel-other" },
  ], eligible_channel_ids: eligibleChannels,
  price_types: [{ id: "price", name: "Precio" }], eligibility_source: "category_config", retrieved_at: "2026-10-21T00:00:00Z" });
}
afterEach(() => vi.unstubAllGlobals());

describe("PublishPricingSection", () => {
  it.each(["", "-1", "1.5", "abc"])("validates editable units %s and preserves fixed packaging semantics", (units) => {
    const draft = snapshot({ selected: [{ internal_sku: "sku-1", price: "9990", qty: "5", units }] });
    expect(validatePricingSnapshot(draft)).not.toHaveLength(0);
    expect(validatePricingSnapshot({ ...draft, packagingId: "pack-1" })).toEqual([]);
  });

  it("preserves snapshot and selected member fields while changing values and applying batch only to selected members", async () => {
    const onChange = vi.fn();
    installFetch((url) => url.includes("/check") ? mlCheck() : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={snapshot()} onChange={onChange} channel="mercado_libre" />);
    await screen.findByRole("radio", { name: /一个 Listing 含/ });
    fireEvent.change(screen.getByLabelText("批量售价（CLP）"), { target: { value: "2500" } });
    fireEvent.click(screen.getByRole("button", { name: "应用到已选项" }));
    const afterBulk = onChange.mock.lastCall?.[0] as PublishDraftSnapshot;
    expect(afterBulk).toMatchObject({ unknownFuture: { keep: true }, modeValue: "one_listing_with_variations" });
    expect(afterBulk.selected).toEqual(expect.arrayContaining([
      expect.objectContaining({ internal_sku: "sku-1", sale_identity: "sku-1", price: "2500", qty: "2", seller_sku: "sell-1", otherMemberField: "preserve" }),
      expect.objectContaining({ internal_sku: "sku-2", price: "2500", qty: "1" }),
    ]));
    expect((afterBulk.selected as Array<Record<string, unknown>>)).toHaveLength(2);
    expect(screen.getByText("发布摘要：1 个 Listing，包含 2 个所选 SKU。")).toBeInTheDocument();
  });

  it("persists the default variation mode only after a successful ML account check", async () => {
    const onChange = vi.fn();
    const draft = snapshot();
    delete draft.modeValue;
    installFetch((url) => url.includes("/check") ? mlCheck("legacy") : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={draft} onChange={onChange} channel="mercado_libre" />);
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ modeValue: "one_listing_with_variations" })));
  });

  it("does not persist a default listing mode when the ML account check fails", async () => {
    const onChange = vi.fn();
    const draft = snapshot();
    delete draft.modeValue;
    installFetch((url) => url.includes("/check")
      ? response({ account: { channel_account_key: "account-1", check: { ok: false, publishing_model: null } } })
      : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={draft} onChange={onChange} channel="mercado_libre" />);
    expect(await screen.findByText("发布摘要：账号发布模式待确认。")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: /一个 Listing 含/ })).toBeDisabled();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("reports plain validation errors for empty and non-integer input", async () => {
    const onChange = vi.fn();
    installFetch((url) => url.includes("/check") ? mlCheck() : (() => { throw new Error(`Unexpected API ${url}`); })());
    const view = render(<PublishPricingSection snapshot={snapshot()} onChange={onChange} channel="mercado_libre" />);
    await screen.findByRole("radio", { name: /一个 Listing 含/ });
    fireEvent.change(screen.getByLabelText("sku-1 售价"), { target: { value: "1.5" } });
    view.rerender(<PublishPricingSection snapshot={onChange.mock.lastCall?.[0] as PublishDraftSnapshot} onChange={onChange} channel="mercado_libre" />);
    expect(await screen.findByText("只接受正整数（不含小数）。")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("批量发布数量"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "应用到已选项" }));
    expect(screen.getByText("先填写要批量应用的售价或数量。")).toBeInTheDocument();
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ selected: expect.arrayContaining([expect.objectContaining({ price: "1.5" })]) }));
  });

  it("locks fixed bundles to per-SKU and shows physical units per package and Q times N", async () => {
    const onChange = vi.fn();
    installFetch((url) => url.includes("/check") ? mlCheck() : (() => { throw new Error(`Unexpected API ${url}`); })());
    const fixed = snapshot({ packagingId: "pack-1", packagingVersion: 3, selected: [{ internal_sku: null, variant_key: null,
      sale_identity: "bundle-1",
      packaging_name: "Pack rojo", components: [{ internal_sku: "sku-1", quantity: 2 }, { internal_sku: "sku-2", quantity: 1 }],
      price: "4500", qty: "3", units: "3", seller_sku: "seller-bundle" }] });
    render(<PublishPricingSection snapshot={fixed} onChange={onChange} channel="mercado_libre" />);
    expect(await screen.findByRole("radio", { name: "每个 SKU 独立 Listing" })).toBeChecked();
    expect(screen.getByText("3（固定）")).toBeInTheDocument();
    expect(screen.getByText("9")).toBeInTheDocument();
    expect(screen.getByText("sku-1 × 2；sku-2 × 1")).toBeInTheDocument();
    expect(screen.getByText("发布摘要：1 个固定组合销售成员；组合组件不会拆成多个 Listing。")).toBeInTheDocument();
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ modeValue: "one_listing_per_sku" })));
    expect((onChange.mock.lastCall?.[0] as PublishDraftSnapshot).selected).toEqual(fixed.selected);
  });

  it("requires confirmed ML account-check mode and locks User Product to per-SKU", async () => {
    const onChange = vi.fn();
    const fetchMock = installFetch((url) => url.includes("/check") ? mlCheck("user_product") : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={snapshot()} onChange={onChange} channel="mercado_libre" />);
    expect(await screen.findByRole("radio", { name: "同一商品系列 · 变体平铺" })).toBeChecked();
    expect(screen.getByRole("radio", { name: /一个 Listing 含/ })).toBeDisabled();
    expect(screen.getByText("发布摘要：同一商品系列 · 变体平铺；2 个所选 SKU 作为系列变体。")).toBeInTheDocument();
    expect(screen.getByText(/账号已确认使用 User Product/)).toHaveTextContent("按平铺变体提交");
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ modeValue: "one_listing_per_sku" })));
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("keeps eligible Paris site overrides isolated, then clears them when eligibility excludes the site", async () => {
    let saved = snapshot({ channel: "paris", parisPricing: { storePriceId: "store-paris", priceTypeId: "price",
      selectedStorePriceIds: ["store-paris", "store-easy"], siteSelectionInitialized: true,
      samePrice: false, eligibilityCategoryId: "leaf-1", eligibleStoreIds: ["store-paris", "store-easy"], eligibleChannelIds: ["channel-paris", "channel-easy"],
      priceOverrides: { "store-easy": { "sku-1": "1200", orphan: "777" }, futureStore: { keep: "9" } }, futurePricingField: true } });
    const onChange = vi.fn((next: PublishDraftSnapshot) => { saved = next; });
    let eligibleChannels = ["channel-paris", "channel-easy"];
    const fetchMock = installFetch((url) => url.includes("pricing-options")
      ? response({ category_id: url.includes("leaf-2") ? "leaf-2" : "leaf-1", stores: [
        { id: "store-paris", name: "Paris Ecommers", channel_id: "channel-paris" },
        { id: "store-easy", name: "Easy CL Ecommerce", channel_id: "channel-easy" },
        { id: "store-other", name: "Otro", channel_id: "channel-other" },
      ], eligible_channel_ids: eligibleChannels, price_types: [{ id: "price", name: "Precio" }],
      eligibility_source: "category_config", retrieved_at: "2026-10-21T00:00:00Z" })
      : (() => { throw new Error(`Unexpected API ${url}`); })());
    const view = render(<PublishPricingSection snapshot={saved} onChange={onChange} channel="paris" />);
    await screen.findByLabelText("Easy CL Ecommerce · sku-1 售价（CLP）");
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(screen.getByLabelText("sku-1 售价")).toHaveValue("1000");
    expect(screen.getByLabelText("Easy CL Ecommerce · sku-1 售价（CLP）")).toHaveValue("1200");
    expect(screen.getByLabelText("Otro · 当前类目不可发布")).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Easy CL Ecommerce · sku-1 售价（CLP）"), { target: { value: "1300" } });
    expect(saved).toMatchObject({ parisPricing: { samePrice: false, futurePricingField: true, eligibilityCategoryId: "leaf-1",
      eligibleStoreIds: ["store-paris", "store-easy"], eligibleChannelIds: ["channel-paris", "channel-easy"],
      priceOverrides: { "store-easy": { "sku-1": "1300" } } } });
    expect(screen.getByText("附加站点售价")).toBeInTheDocument();
    eligibleChannels = ["channel-paris"];
    view.rerender(<PublishPricingSection snapshot={{ ...saved, parisClassification: { category_id: "leaf-2" } }} onChange={onChange} channel="paris" />);
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(expect.objectContaining({
      parisPricing: expect.objectContaining({ selectedStorePriceIds: ["store-paris"], storePriceId: "store-paris" }),
    })));
    view.rerender(<PublishPricingSection snapshot={saved} onChange={onChange} channel="paris" />);
    expect(screen.getByLabelText("Easy CL Ecommerce · 当前类目不可发布")).toBeDisabled();
    expect(screen.queryByText("附加站点售价")).not.toBeInTheDocument();
    expect(saved).toMatchObject({ parisPricing: { selectedStorePriceIds: ["store-paris"], samePrice: true, priceOverrides: {} } });
  });

  it("clears excluded Paris site prices and resets same-price mode when eligibility changes to one site", async () => {
    let saved = snapshot({ channel: "paris", parisPricing: { storePriceId: "store-paris", priceTypeId: "price",
      selectedStorePriceIds: ["store-paris", "store-easy"], siteSelectionInitialized: true, samePrice: false,
      priceOverrides: { "store-easy": { "sku-1": "12900" }, "store-other": { "sku-2": "8000" } } } });
    const onChange = vi.fn((next: PublishDraftSnapshot) => { saved = next; });
    const fetchMock = installFetch((url) => {
      const categoryId = new URL(url, "http://localhost").searchParams.get("category_id") || "";
      return categoryId === "leaf-1" ? pricing() : pricing(categoryId, ["channel-paris"]);
    });
    const view = render(<PublishPricingSection snapshot={saved} onChange={onChange} channel="paris" />);
    await screen.findByLabelText("Easy CL Ecommerce · sku-1 售价（CLP）");
    view.rerender(<PublishPricingSection snapshot={snapshot({ ...saved, parisClassification: { category_id: "leaf-2" } })}
      onChange={onChange} channel="paris" />);
    expect(await screen.findByLabelText("Easy CL Ecommerce · 当前类目不可发布")).toBeDisabled();
    await waitFor(() => expect(saved).toMatchObject({ parisPricing: { storePriceId: "store-paris",
      selectedStorePriceIds: ["store-paris"], samePrice: true, priceOverrides: {} } }));
    view.rerender(<PublishPricingSection snapshot={saved} onChange={onChange} channel="paris" />);
    expect(screen.getByLabelText("各站点使用相同售价")).toBeDisabled();
    expect(screen.getByLabelText("各站点使用相同售价")).toBeChecked();
    expect(screen.queryByLabelText("Easy CL Ecommerce · sku-1 售价（CLP）")).toBeNull();
    expect((saved.parisPricing as Record<string, unknown>).priceOverrides).toEqual({});
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("keeps disabled snapshots unchanged while reading Paris eligibility", async () => {
    const onChange = vi.fn();
    const fetchMock = installFetch((url) => url.includes("pricing-options") ? pricing() : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={snapshot({ channel: "paris" })} onChange={onChange} channel="paris" disabled />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    expect(await screen.findByText("Paris 可发布站点与价格")).toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("shows Paris same-listing price mismatch and preserves quantities, units and seller SKU", () => {
    const onChange = vi.fn();
    installFetch((url) => url.includes("pricing-options") ? pricing() : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={snapshot({ modeValue: "one_listing_with_variations", selected: [
      { internal_sku: "sku-1", sale_identity: "sku-1", price: "1000", qty: "2", units: "3", seller_sku: "seller-1" },
      { internal_sku: "sku-2", sale_identity: "sku-2", price: "1100", qty: "4", units: "2" },
    ] })} onChange={onChange} channel="paris" />);
    expect(screen.getByRole("alert")).toHaveTextContent("Paris 同一 Listing 中的全部变体必须使用相同售价");
    expect(screen.getByLabelText("sku-1 每件组数")).toHaveValue("3");
    expect(screen.getByText("6")).toBeInTheDocument();
    expect(screen.getByText("Seller SKU：seller-1")).toBeInTheDocument();
  });

  it("offers a read-only costing entry for each SKU even when price editing is disabled", async () => {
    const onCostingRequest = vi.fn();
    installFetch((url) => url.includes("/check") ? mlCheck() : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={snapshot()} onChange={vi.fn()} channel="mercado_libre"
      costingState="ready" onCostingRequest={onCostingRequest} serverPlan={{ plan_id: "plan-1", members: [
        { internal_sku: "sku-1", price_clp: 1800 }, { internal_sku: "sku-2", price_clp: 2400 },
      ] }} disabled />);
    expect(await screen.findByRole("radio", { name: /一个 Listing 含/ })).toBeDisabled();
    expect(screen.getByLabelText("sku-2 售价")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "核算此售价 sku-2" }));
    expect(onCostingRequest).toHaveBeenCalledWith("sku:sku-2");
  });

  it("uses the fixed bundle sale identity for its costing entry and fails closed while plan status is unknown", () => {
    const onCostingRequest = vi.fn();
    installFetch((url) => url.includes("/check") ? mlCheck() : (() => { throw new Error(`Unexpected API ${url}`); })());
    const fixed = snapshot({ selected: [{ internal_sku: null, variant_key: null, sale_identity: "sale-pack-9",
      components: [{ internal_sku: "component-sku", quantity: 2 }], price: "4500", qty: "1", units: "2" }] });
    render(<PublishPricingSection snapshot={fixed} onChange={vi.fn()} channel="mercado_libre"
      costingState="loading" onCostingRequest={onCostingRequest} disabled />);
    const action = screen.getByRole("button", { name: "核算此售价 sale-pack-9" });
    expect(action).toBeDisabled();
    expect(screen.getByText("正在读取已保存计划…")).toBeInTheDocument();
    expect(onCostingRequest).not.toHaveBeenCalled();
  });

  it("shows only saved plan prices for linked SKU and fixed bundle rows", async () => {
    const onCostingRequest = vi.fn();
    installFetch((url) => url.includes("/check") ? mlCheck() : (() => { throw new Error(`Unexpected API ${url}`); })());
    const fixedSnapshot = snapshot({ packagingKind: "fixed_bundle", packagingId: "pack-1", packagingVersion: 4,
      selected: [{ internal_sku: null, variant_key: null, sale_identity: "sale-pack-9", price: "4500", qty: "1", units: "2",
        components: [{ internal_sku: "component-sku", quantity: 2 }] }] });
    const view = render(<PublishPricingSection snapshot={fixedSnapshot} onChange={vi.fn()} channel="mercado_libre"
      costingState="ready" onCostingRequest={onCostingRequest} serverPlan={{ plan_id: "plan-1", members: [
        { internal_sku: null, sale_identity: "sale-pack-9", price_clp: 6900,
          components: [{ internal_sku: "component-sku", quantity: 2 }] },
      ] }} disabled />);
    expect(await screen.findByRole("columnheader", { name: "已保存计划售价（CLP）" })).toBeInTheDocument();
    expect(screen.getByLabelText("sale-pack-9 售价")).toHaveValue("6900");
    fireEvent.click(screen.getByRole("button", { name: "核算此售价 sale-pack-9" }));
    expect(onCostingRequest).toHaveBeenCalledWith("sale:sale-pack-9");

    const skuSnapshot = snapshot({ selected: [{ internal_sku: "sku-1", sale_identity: "sku-1", price: "1000", qty: "1", units: "1" }] });
    view.rerender(<PublishPricingSection snapshot={skuSnapshot} onChange={vi.fn()} channel="mercado_libre"
      costingState="ready" onCostingRequest={onCostingRequest} serverPlan={{ plan_id: "plan-1", members: [
        { internal_sku: "sku-1", price_clp: 2750 },
      ] }} disabled />);
    expect(screen.getByLabelText("sku-1 售价")).toHaveValue("2750");
    expect(screen.getByLabelText("sku-1 售价")).not.toHaveValue("1000");
  });

  it("does not show a clickable costing action for channels without the existing costing capability", async () => {
    const onCostingRequest = vi.fn();
    installFetch((url) => url.includes("pricing-options") ? pricing() : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={snapshot({ channel: "paris" })} onChange={vi.fn()} channel="paris"
      costingState="ready" onCostingRequest={onCostingRequest} serverPlan={{ plan_id: "plan-1", members: [
        { internal_sku: "sku-1", price_clp: 1000 }, { internal_sku: "sku-2", price_clp: 1000 },
      ] }} disabled />);
    expect(await screen.findByText("Paris 可发布站点与价格")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /核算此售价/ })).not.toBeInTheDocument();
    expect(screen.getAllByText("当前渠道暂不支持此成本核算入口。")).toHaveLength(2);
    expect(onCostingRequest).not.toHaveBeenCalled();
  });

  it("accepts the legacy regular-SKU identity sale_identity: null and keys costing by internal_sku", async () => {
    const onCostingRequest = vi.fn();
    installFetch((url) => url.includes("/check") ? mlCheck() : (() => { throw new Error(`Unexpected API ${url}`); })());
    const legacyNullIdentity = snapshot({ selected: [{ internal_sku: "sku-legacy", sale_identity: null,
      price: "18500", qty: "1", units: "1" }] });
    render(<PublishPricingSection snapshot={legacyNullIdentity} onChange={vi.fn()} channel="mercado_libre"
      costingState="unsaved" onCostingRequest={onCostingRequest} />);
    expect(await screen.findByRole("button", { name: "核算此售价 sku-legacy" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "核算此售价 sku-legacy" }));
    expect(onCostingRequest).toHaveBeenCalledWith("sku:sku-legacy");
  });

  it("blocks and explains malformed selected members without dropping or rewriting the snapshot", async () => {
    const onChange = vi.fn();
    const malformed = snapshot({ selected: [{ internal_sku: 42, sale_identity: null, price: "18500", qty: "1", units: "1" }] });
    installFetch((url) => url.includes("/check") ? mlCheck() : (() => { throw new Error(`Unexpected API ${url}`); })());
    render(<PublishPricingSection snapshot={malformed} onChange={onChange} channel="mercado_libre"
      costingState="unsaved" onCostingRequest={vi.fn()} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("第 1 个销售成员的资料无法识别");
    expect(screen.getByText("销售成员资料有误，未丢弃原快照；当前操作已阻止。")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "一个 Listing 含全部所选变体" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /核算此售价/ })).not.toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
    expect(malformed.selected).toEqual([{ internal_sku: 42, sale_identity: null, price: "18500", qty: "1", units: "1" }]);
  });
});
