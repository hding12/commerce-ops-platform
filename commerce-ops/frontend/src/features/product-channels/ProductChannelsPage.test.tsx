import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ProductChannelsPage } from "./ProductChannelsPage";
import { MemoryRouter } from "react-router-dom";
import { displayStatus, packagingSummary, parseListingDetail, parseProductChannelIndex, safeChannelUrl, safePictureUrl } from "./productChannelsDomain";

const mlMember = { member_key: "member-1", product_key: "product-1", variant_key: "rojo-s", internal_sku: "SKU-RED-S", seller_sku: "SELLER-RED-S", external_variant_id: "var-red-s" };
const mlListing = { listing_key: "listing-ml", channel: "mercado_libre", channel_account_key: "account-ml", listing_mode: "one_listing_with_variations", members: [mlMember], product_key: "product-1", source_revision_id: "rev-7", created_from_plan_id: "plan-ml", created_by: "editor", created_at: "2026-10-20T10:00:00Z", lifecycle_status: "active", external_listing_id: "ML-123", origin: "native_publish", inventory_management_status: "managed", frozen_plan_members: [{ internal_sku: "SKU-RED-S", variant_key: "rojo-s", units_per_sale: 1, price_clp: 15990, publish_quantity: 3 }] };
const parisListing = { listing_key: "listing-paris", channel: "paris", channel_account_key: "account-paris", listing_mode: "one_listing_per_sku", members: [{ member_key: "bundle-1", product_key: "product-1", variant_key: null, internal_sku: null, seller_sku: "sale-v2", external_variant_id: null, sale_identity: "sale-v2", packaging_kind: "fixed_bundle", packaging_name: "Kit mixto", components: [{ internal_sku: "SKU-RED-S", quantity: 2 }, { internal_sku: "SKU-BLUE-M", quantity: 1 }] }], product_key: "product-1", source_revision_id: "rev-7", created_from_plan_id: "plan-paris", created_by: "publisher", created_at: "2026-10-20T11:00:00Z", lifecycle_status: "active", external_listing_id: "PAR-456", origin: "native_publish", inventory_management_status: "managed", frozen_plan_members: [{ sale_identity: "sale-v2", internal_sku: null, variant_key: null, packaging_kind: "fixed_bundle", packaging_name: "Kit mixto", components: [{ internal_sku: "SKU-RED-S", quantity: 2 }, { internal_sku: "SKU-BLUE-M", quantity: 1 }], price_clp: 29990, publish_quantity: 4, units_per_sale: 3 }] };
const accounts = [{ channel_account_key: "account-ml", channel: "mercado_libre", display_name: "演示美客多店", status: "enabled" }, { channel_account_key: "account-paris", channel: "paris", display_name: "演示 Paris 店", status: "enabled" }];
const indexResponse = (productKey = "product-1") => ({ data: { product_key: productKey, listings: productKey === "product-1" ? [mlListing, parisListing] : [], accounts, visible_accounts: accounts } });
const workspaceResponse = (productKey = "product-1") => ({ data: { product_key: productKey, revision_id: "rev-8", styles: [{ name: "Polera", style_key: "polera", status: "active", variants: [
  { internal_sku: "SKU-RED-S", variant_key: "rojo-s", status: "active", dimensions: { color: "Rojo", size: "S" } },
  { internal_sku: "SKU-BLUE-M", variant_key: "azul-m", status: "active", dimensions: { color: "Azul", size: "M" } },
  { internal_sku: "SKU-OLD-L", status: "archived", dimensions: { color: "Verde", size: "L" } },
] }] } });
const detailResponse = (listing: typeof mlListing | typeof parisListing, values: Record<string, unknown>, query: Record<string, unknown> = {}) => ({ data: { listing, plan: null, submissions: [], query: { query_status: "succeeded", queried_at: "2026-10-20T12:00:00Z", snapshot_is_stale: false, snapshot: { observed_at: "2026-10-20T12:00:00Z", values }, ...query } } });
const json = (payload: unknown) => Promise.resolve({ ok: true, url: window.location.href, json: async () => payload } as Response);

describe("product channel DTO/domain", () => {
  it("accepts real shaped index and listing DTOs, but rejects cross-product or identity drift", () => {
    const parsed = parseProductChannelIndex(indexResponse(), "product-1");
    expect(parsed?.listings.map((row) => row.listing_key)).toEqual(["listing-ml", "listing-paris"]);
    expect(parseProductChannelIndex(indexResponse(), "another-product")).toBeNull();
    expect(parseListingDetail(detailResponse(mlListing, {}), mlListing)?.listing.listing_key).toBe("listing-ml");
    expect(parseListingDetail(detailResponse({ ...mlListing, listing_key: "foreign" }, {}), mlListing)).toBeNull();
    const associated = { ...mlListing, origin: "external_association", created_from_plan_id: null, inventory_management_status: "unreconciled" };
    const associationDetail = { data: { listing: { listing_key: associated.listing_key, product_key: associated.product_key, channel: associated.channel, channel_account_key: associated.channel_account_key, external_listing_id: associated.external_listing_id, lifecycle_status: associated.lifecycle_status, association_id: "assoc-1", origin: "external_association" }, plan: null, submissions: [], query: { query_status: "succeeded", snapshot_is_stale: false, snapshot: { observed_at: "2026-10-20T12:00:00Z", values: {} }, mapping_needs_review: false, inventory_management_status: "unreconciled" } } };
    expect(parseListingDetail(associationDetail, associated)?.listing.members[0]?.internal_sku).toBe("SKU-RED-S");
  });

  it("keeps single, uniform and fixed bundle identities distinct", () => {
    expect(packagingSummary({ ...mlListing, listing_mode: "one_listing_per_sku" })).toBe("单件销售");
    expect(packagingSummary({ ...mlListing, frozen_plan_members: [{ units_per_sale: 3 }] })).toBe("同款多件装 · 每套 3 件");
    expect(packagingSummary(parisListing)).toContain("固定组合 · 每套 3 件 · Kit mixto");
  });

  it("rejects untrusted product and picture URLs and labels unknown tokens explicitly", () => {
    expect(safeChannelUrl("https://www.mercadolibre.cl/item/123", "mercado_libre")).toContain("mercadolibre.cl");
    expect(safeChannelUrl("https://mercadolibre.cl.evil.example/item", "mercado_libre")).toBeNull();
    expect(safePictureUrl("https://http2.mlstatic.com/D_NQ_fixture.jpg", "mercado_libre")).toContain("mlstatic.com");
    expect(safePictureUrl("https://mlstatic.com.evil.example/a.jpg", "mercado_libre")).toBeNull();
    expect(displayStatus("future_state")).toBe("未知（future_state）");
    expect(displayStatus(null)).toBe("渠道状态未知");
  });
});

describe("ProductChannelsPage", () => {
  it("reads channel index and selected channel listings; refresh repeats the legacy GET flow", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const path = String(input); calls.push(path);
      if (path.endsWith("/products/product-1/media-workspace")) return json(workspaceResponse());
      if (path.endsWith("/products/product-1/listings")) return json(indexResponse());
      if (path.endsWith("/account-ml/listing-ml")) return json(detailResponse(mlListing, {
        channel_status: "active", price: 9990, currency_id: "CLP", "variation.var-red-s.price": 15990, "variation.var-red-s.currency_id": "CLP", "variation.var-red-s.available_quantity": 4,
        "variation.var-red-s.sold_quantity": 2, "variation.var-red-s.seller_sku": "SELLER-RED-S", "variation.var-red-s.picture_ids": "pic-1", "variation.var-red-s.pictures_count": 1,
        "picture.pic-1.url": "https://http2.mlstatic.com/D_NQ_NP_fixture.jpg", permalink: "https://www.mercadolibre.cl/item/123",
      }));
      if (path.endsWith("/account-paris/listing-paris")) return json(detailResponse(parisListing, {
        "paris.product.name": "Demo Paris kit", "paris.product.approval": "rejected", "paris.product.status": "DISABLED", "paris.product.rejection_count": 1,
        "paris.product.rejection.0.code": "PHOTO", "paris.product.rejection.0.message": "Synthetic rejection",
        "paris.variant.count": 1, "paris.variant.0.name": "Talla única", "paris.variant.0.color": "Negro", "paris.variant.0.size": "M",
        "paris.variant.0.official_sku": "CEN-001", "paris.variant.0.seller_sku": "SKU-BUNDLE", "paris.variant.0.stock": 0,
        "paris.variant.0.approval": "rejected", "paris.variant.0.status": "DISABLED", "paris.variant.0.rejection_count": 1,
        "paris.variant.0.rejection.0.code": "SIZE", "paris.variant.0.rejection.0.message": "Synthetic size rejection",
        stock_query_status: "succeeded",
      }));
      throw new Error(`unexpected path ${path}`);
    }));

    render(<MemoryRouter><ProductChannelsPage productKey="product-1" /></MemoryRouter>);
    expect(await screen.findByText("演示美客多店")).toBeInTheDocument();
    expect(await screen.findByText(/本地商品规格：SKU-RED-S · Polera · 颜色 Rojo · 尺码 S/)).toBeInTheDocument();
    expect((await screen.findAllByText(/15990 CLP/)).length).toBeGreaterThan(0);
    expect(screen.getByText(/4/)).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "打开渠道链接" })).toHaveAttribute("href", "https://www.mercadolibre.cl/item/123");
    fireEvent.click(screen.getByRole("tab", { name: /Paris/ }));
    expect(await screen.findByText(/Synthetic rejection/)).toBeInTheDocument();
    expect(screen.getAllByText(/sale-v2/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/2 × SKU-RED-S/).length).toBeGreaterThan(0);
    expect(screen.getByText(/2 × SKU-RED-S · Polera · 颜色 Rojo · 尺码 S；1 × SKU-BLUE-M · Polera · 颜色 Azul · 尺码 M/)).toBeInTheDocument();
    const beforeRefresh = calls.filter((path) => path.endsWith("/products/product-1/listings")).length;
    const parisDetailReadsBeforeRefresh = calls.filter((path) => path.includes("/account-paris/listing-paris")).length;
    fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
    await waitFor(() => {
      expect(calls.filter((path) => path.endsWith("/products/product-1/listings")).length).toBe(beforeRefresh + 1);
      expect(calls.filter((path) => path.includes("/account-paris/listing-paris")).length).toBe(parisDetailReadsBeforeRefresh + 1);
    });
  });

  it("does not show late product response after context changes", async () => {
    let resolveFirst: ((value: Response) => void) | undefined;
    let resolveWorkspace: ((value: Response) => void) | undefined;
    const fetcher = vi.fn((input: RequestInfo | URL) => {
      const path = String(input);
      if (path.endsWith("/products/product-1/media-workspace")) return new Promise<Response>((resolve) => { resolveWorkspace = resolve; });
      if (path.endsWith("/products/product-2/media-workspace")) return json(workspaceResponse("product-2"));
      if (path.endsWith("/products/product-1/listings")) return new Promise<Response>((resolve) => { resolveFirst = resolve; });
      if (path.endsWith("/products/product-2/listings")) return json({ data: { product_key: "product-2", listings: [], accounts: [], visible_accounts: accounts } });
      throw new Error(`unexpected path ${path}`);
    });
    vi.stubGlobal("fetch", fetcher);
    const view = render(<MemoryRouter><ProductChannelsPage productKey="product-1" /></MemoryRouter>);
    view.rerender(<MemoryRouter><ProductChannelsPage productKey="product-2" /></MemoryRouter>);
    expect(await screen.findByText("该商品暂无关联渠道或 Listing。" )).toBeInTheDocument();
    await act(async () => { resolveFirst?.({ ok: true, url: window.location.href, json: async () => indexResponse() } as Response); });
    await act(async () => { resolveWorkspace?.({ ok: true, url: window.location.href, json: async () => workspaceResponse() } as Response); });
    expect(screen.queryByText("演示美客多店")).not.toBeInTheDocument();
  });

  it("keeps channel listings visible when product structure cannot be read", async () => {
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const path = String(input);
      if (path.endsWith("/products/product-1/media-workspace")) return Promise.resolve({ ok: false, status: 403, url: window.location.href, json: async () => ({ error: { code: "forbidden" } }) } as Response);
      if (path.endsWith("/products/product-1/listings")) return json({ data: { product_key: "product-1", listings: [mlListing], accounts: [accounts[0]], visible_accounts: accounts } });
      if (path.endsWith("/account-ml/listing-ml")) return json(detailResponse(mlListing, { channel_status: "active", permalink: "https://www.mercadolibre.cl/item/123" }));
      throw new Error(`unexpected path ${path}`);
    }));
    render(<MemoryRouter><ProductChannelsPage productKey="product-1" /></MemoryRouter>);
    expect(await screen.findByText("演示美客多店")).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "打开渠道链接" })).toHaveAttribute("href", "https://www.mercadolibre.cl/item/123");
    expect(screen.getByText(/SKU-RED-S · 本地规格未知/)).toBeInTheDocument();
  });

  it("keeps failed live reads explicitly historical and never converts an old deleted status into current deletion", async () => {
    let detailReads = 0;
    const fetcher = vi.fn((input: RequestInfo | URL) => {
      const path = String(input);
      if (path.endsWith("/products/product-1/media-workspace")) return json(workspaceResponse());
      if (path.endsWith("/products/product-1/listings")) return json({ data: { product_key: "product-1", listings: [mlListing], accounts: [accounts[0]], visible_accounts: accounts } });
      if (path.endsWith("/account-ml/listing-ml")) {
        detailReads++;
        if (detailReads > 1) return Promise.resolve({ ok: false, status: 403, url: window.location.href, json: async () => ({ error: { code: "forbidden" } }) } as Response);
        return json(detailResponse(mlListing, { channel_status: "deleted" }, { snapshot_is_stale: true }));
      }
      throw new Error(`unexpected path ${path}`);
    });
    vi.stubGlobal("fetch", fetcher);
    render(<MemoryRouter><ProductChannelsPage productKey="product-1" /></MemoryRouter>);
    expect(await screen.findByText(/历史已删除/)).toBeInTheDocument();
    expect(screen.queryByText(/已删除或历史链接/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
    expect(await screen.findByText(/实时查询失败；以下为历史快照/)).toBeInTheDocument();
    expect(screen.queryByText(/已删除或历史链接/)).not.toBeInTheDocument();
  });
});
