import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render as rtlRender, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { CostingApiError } from "./channelCostingApi";
import { ChannelCostingPage } from "./ChannelCostingPage";

const api = vi.hoisted(() => ({
  fetchCostingAccounts: vi.fn(), fetchCostingCatalog: vi.fn(), fetchListingEstimates: vi.fn(), fetchRules: vi.fn(),
  calculate: vi.fn(), saveRules: vi.fn(), newCostingKey: vi.fn(() => "cost-key-001"),
}));
vi.mock("./channelCostingApi", async () => ({ ...(await vi.importActual<typeof import("./channelCostingApi")>("./channelCostingApi")), ...api }));
let currentRole = "Editor";

const accounts = [{ account_key: "acct-1", label: "Tienda Uno" }];
const catalog = [{ external_listing_id: "MLC100", external_member_id: "42", internal_sku: "SKU-42", title: "Polera azul", thumbnail: "https://http2.mlstatic.com/item.jpg", current_price: 19990, packaging_kind: "same_sku", packaging_name: "2件套", units_per_sale: 2 }];
const oldSnapshot = { calculation_id: "cost-old", subject: { kind: "listing", item_id: "MLC100", variation_id: "42" }, scenario: "regular", price_clp: 19990, rule_revision: 2, calculated_at: "2026-10-20T12:00:00Z", cost: { components: [{ internal_sku: "SKU-42", units: 2, purchase_cost: { amount: 4000 } }] }, fees: { listing: { amount: 1200, evidence: { reason: "quoted" } }, shipping: { amount: null, evidence: { reason: "quote_unavailable" } } }, custom_fees: [{ label: "Handling", amount_clp: 100 }], totals: { known_subtotal_clp: 9300, total_clp: null }, staleness: { status: "stale", reasons: ["quote_expired"] } };

function renderInRouter(page: ReactNode) {
  return rtlRender(<MemoryRouter basename="/ops" initialEntries={["/ops/channel/costing"]}>{page}</MemoryRouter>);
}

describe("ChannelCostingPage", () => {
  beforeEach(() => {
    sessionStorage.clear(); vi.clearAllMocks();
    currentRole = "Editor";
    vi.spyOn(document, "querySelector").mockImplementation((selector) => {
      if (selector.includes("app-actor")) return { content: "operator-1" } as HTMLMetaElement;
      if (selector.includes("app-role")) return { content: currentRole } as HTMLMetaElement;
      return null;
    });
    api.fetchCostingAccounts.mockResolvedValue(accounts); api.fetchCostingCatalog.mockResolvedValue(catalog);
    api.fetchListingEstimates.mockResolvedValue([oldSnapshot]); api.fetchRules.mockResolvedValue({ revision: 2, rules: [] });
    api.calculate.mockResolvedValue({ ...oldSnapshot, calculation_id: "cost-new", scenario: "promotion", inputs: { price_clp: 20990 } });
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it("shows prior immutable package cost, allows an explicit estimate, and preserves exact DTO", async () => {
    renderInRouter(<ChannelCostingPage />);
    expect(screen.getByRole("link", { name: "工作台" })).toHaveAttribute("href", "/ops");
    expect(screen.getByRole("link", { name: "渠道运营" })).toHaveAttribute("href", "/ops/channel");
    expect(await screen.findByText("Polera azul")).toBeTruthy();
    expect(screen.getByLabelText("已关联商品成本表，可横向滚动")).toHaveAttribute("tabindex", "0");
    expect(screen.getByText(/2件套 · 2 件\/套/)).toBeTruthy();
    expect(screen.getByText(/官方报价超过 24 小时/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("默认售价场景"), { target: { value: "promotion" } });
    fireEvent.change(screen.getByLabelText("覆盖核算售价：MLC100"), { target: { value: "20990" } });
    fireEvent.click(screen.getByRole("button", { name: "重新核算" }));
    await waitFor(() => expect(api.calculate).toHaveBeenCalledTimes(1));
    expect(api.calculate.mock.calls[0]?.[0]).toBe("acct-1");
    expect(api.calculate.mock.calls[0]?.[1]).toEqual({ subject: { kind: "listing", item_id: "MLC100", variation_id: "42" }, inputs: { scenario: "promotion", price_clp: 20990 }, idempotency_key: "cost-key-001" });
    expect(sessionStorage.length).toBe(0);
    expect(await screen.findByText("活动价", { selector: "strong" })).toBeTruthy();
  });

  it("clears selected sales identities when changing accounts even if item and variation IDs match", async () => {
    api.fetchCostingAccounts.mockResolvedValue([
      { account_key: "acct-1", label: "Tienda Uno" },
      { account_key: "acct-2", label: "Tienda Dos" },
    ]);
    api.fetchCostingCatalog.mockImplementation(async (accountKey: string) => [
      { ...catalog[0], title: accountKey === "acct-1" ? "Tienda Uno item" : "Tienda Dos item" },
    ]);
    renderInRouter(<ChannelCostingPage />);
    await screen.findByText("Tienda Dos · Mercado Libre");
    fireEvent.change(screen.getByLabelText("渠道账号"), { target: { value: "acct-1" } });
    await screen.findByText("Tienda Uno item");
    fireEvent.click(screen.getByRole("checkbox", { name: "选择全部已载入商品" }));
    expect(screen.getByRole("button", { name: "为所选商品重新核算" })).toHaveProperty("disabled", false);

    fireEvent.change(screen.getByLabelText("渠道账号"), { target: { value: "acct-2" } });
    await screen.findByText("Tienda Dos item");
    expect(screen.getByRole("button", { name: "为所选商品重新核算" })).toHaveProperty("disabled", true);
    expect(screen.getByText("已选 0 项")).toBeTruthy();
    expect(api.calculate).not.toHaveBeenCalled();
  });

  it("locks new calculations on UNKNOWN and recovers with the saved identical key and body", async () => {
    api.calculate.mockRejectedValueOnce(new CostingApiError("offline", { unknown: true }));
    renderInRouter(<ChannelCostingPage />); await screen.findByText("Polera azul");
    fireEvent.click(screen.getByRole("button", { name: "重新核算" }));
    await screen.findByRole("button", { name: "恢复原请求" });
    expect(screen.getByRole("button", { name: "重新核算" })).toHaveProperty("disabled", true);
    const originalBody = api.calculate.mock.calls[0]?.[1];
    fireEvent.click(screen.getByRole("button", { name: "恢复原请求" }));
    await waitFor(() => expect(api.calculate).toHaveBeenCalledTimes(2));
    expect(api.calculate.mock.calls[1]?.[1]).toEqual(originalBody);
    expect(api.calculate.mock.calls[1]?.[2]).toBe("cost-key-001");
    await waitFor(() => expect(sessionStorage.length).toBe(0));
  });

  it("keeps Admin rule writes locked on UNKNOWN and replays the exact CAS body and key", async () => {
    currentRole = "Admin";
    api.saveRules.mockRejectedValueOnce(new CostingApiError("connection interrupted", { unknown: true })).mockResolvedValueOnce({ revision: 3 });
    renderInRouter(<ChannelCostingPage initialAccountKey="acct-1" />);
    await screen.findByText("revision 2");
    fireEvent.click(screen.getByRole("button", { name: "添加规则" }));
    fireEvent.change(screen.getByLabelText("规则名称"), { target: { value: "Handling" } });
    fireEvent.change(screen.getByLabelText("规则值"), { target: { value: "3.5" } });
    fireEvent.click(screen.getByRole("button", { name: "保存规则" }));
    await screen.findByRole("button", { name: "恢复原请求" });
    expect(screen.getByRole("button", { name: "保存规则" })).toHaveProperty("disabled", true);
    const originalBody = api.saveRules.mock.calls[0]?.[1];
    fireEvent.click(screen.getByRole("button", { name: "恢复原请求" }));
    await waitFor(() => expect(api.saveRules).toHaveBeenCalledTimes(2));
    expect(api.saveRules.mock.calls[1]?.[1]).toEqual(originalBody);
    expect(api.saveRules.mock.calls[1]?.[2]).toBe("cost-key-001");
    await waitFor(() => expect(sessionStorage.length).toBe(0));
  });

  it("restores a stored unknown request after refresh and keeps rules hidden for non-admins", async () => {
    sessionStorage.setItem("commerce-ops:costing:operator-1:acct-1", JSON.stringify({ version: 1, actor: "operator-1", accountKey: "acct-1", action: "estimate", key: "stored-key", rowKey: "MLC100::42", body: { subject: { kind: "listing", item_id: "MLC100", variation_id: "42" }, inputs: { scenario: "regular", price_clp: 19990 }, idempotency_key: "stored-key" } }));
    renderInRouter(<ChannelCostingPage initialAccountKey="acct-1" />);
    await screen.findByRole("button", { name: "恢复原请求" });
    expect(screen.queryByRole("region", { name: "店铺自定义核算规则" })).toBeNull();
    expect(screen.getByRole("button", { name: "重新核算" })).toHaveProperty("disabled", true);
  });

  it.each(["Publisher", "Editor", "Viewer"])("keeps Admin-only rules hidden for %s using only app-role", async (role) => {
    currentRole = role;
    renderInRouter(<ChannelCostingPage initialAccountKey="acct-1" />);
    await screen.findByText("Polera azul");
    expect(screen.queryByRole("region", { name: "店铺自定义核算规则" })).toBeNull();
    expect(api.fetchRules).not.toHaveBeenCalled();
  });

  it("fails closed when app-role is missing", async () => {
    vi.spyOn(document, "querySelector").mockImplementation((selector) => selector.includes("app-actor") ? { content: "operator-1" } as HTMLMetaElement : null);
    renderInRouter(<ChannelCostingPage initialAccountKey="acct-1" />);
    await screen.findByText("Polera azul");
    expect(screen.queryByRole("region", { name: "店铺自定义核算规则" })).toBeNull();
    expect(api.fetchRules).not.toHaveBeenCalled();
  });

  it("fails closed when the saved operation intent cannot be parsed", async () => {
    sessionStorage.setItem("commerce-ops:costing:operator-1:acct-1", "not-json");
    renderInRouter(<ChannelCostingPage initialAccountKey="acct-1" />);
    await screen.findByText("Polera azul");
    expect(screen.getByText("原请求恢复记录无法验证")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "恢复原请求" })).toBeNull();
    expect(screen.getByRole("button", { name: "重新核算" })).toHaveProperty("disabled", true);
    expect(api.calculate).not.toHaveBeenCalled();
  });

  it("lets the server resolve current channel price when the directory has no price", async () => {
    api.fetchCostingCatalog.mockResolvedValue([{ ...catalog[0], current_price: undefined }]);
    api.fetchListingEstimates.mockResolvedValue([]);
    renderInRouter(<ChannelCostingPage initialAccountKey="acct-1" />); await screen.findByText("Polera azul");
    fireEvent.click(screen.getByRole("button", { name: "重新核算" }));
    await waitFor(() => expect(api.calculate).toHaveBeenCalledTimes(1));
    expect(api.calculate.mock.calls[0]?.[1]).toEqual({ subject: { kind: "listing", item_id: "MLC100", variation_id: "42" }, inputs: { scenario: "regular" }, idempotency_key: "cost-key-001" });
  });

  it("shows fixed bundle component SKU quantities from the catalog and resolved estimate", async () => {
    api.fetchCostingCatalog.mockResolvedValue([{ ...catalog[0], internal_sku: null, packaging_kind: "fixed_bundle", bundle_components: [{ internal_sku: "SKU-A", quantity_per_set: 2 }, { internal_sku: "SKU-B", quantity_per_set: 1 }] }]);
    api.fetchListingEstimates.mockResolvedValue([{ ...oldSnapshot, cost: { components: [{ internal_sku: "SKU-A", units: 2, purchase_cost: { amount: 4000 } }, { internal_sku: "SKU-B", units: 1, purchase_cost: { amount: 9500 } }] } }]);
    renderInRouter(<ChannelCostingPage initialAccountKey="acct-1" />);
    expect(await screen.findByText("固定组合成分（2）")).toBeTruthy();
    expect(screen.getByText("SKU-A × 2")).toBeTruthy(); expect(screen.getByText("SKU-B × 1")).toBeTruthy();
    fireEvent.click(screen.getByText("成本组成与来源"));
    expect(screen.getByText("SKU-A：2 × CLP 4.000")).toBeTruthy(); expect(screen.getByText("SKU-B：1 × CLP 9.500")).toBeTruthy();
  });

  it("saves rules only for Admin with expected revision and the exact same idempotency key", async () => {
    currentRole = "Admin";
    api.saveRules.mockResolvedValue({ revision: 3 });
    renderInRouter(<ChannelCostingPage initialAccountKey="acct-1" />);
    await screen.findByText("revision 2");
    fireEvent.click(screen.getByRole("button", { name: "添加规则" }));
    fireEvent.change(screen.getByLabelText("规则名称"), { target: { value: "Local handling" } });
    fireEvent.change(screen.getByLabelText("规则值"), { target: { value: "3.5" } });
    fireEvent.click(screen.getByRole("button", { name: "保存规则" }));
    await waitFor(() => expect(api.saveRules).toHaveBeenCalledTimes(1));
    expect(api.saveRules.mock.calls[0]?.[1]).toEqual({ rules: [{ kind: "percent", value: "3.5", label: "Local handling" }], expected_revision: 2, idempotency_key: "cost-key-001" });
    expect(api.saveRules.mock.calls[0]?.[2]).toBe("cost-key-001");
    expect(await screen.findByText(/店铺规则已变化/)).toBeTruthy();
  });
});
