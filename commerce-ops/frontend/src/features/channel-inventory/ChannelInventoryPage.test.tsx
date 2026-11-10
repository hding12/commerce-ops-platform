import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render as rtlRender, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { ChannelInventoryError } from "./channelInventoryApi";
import { ChannelInventoryPage } from "./ChannelInventoryPage";

const api = vi.hoisted(() => ({
  fetchChannelAccounts: vi.fn(), fetchChannelCatalog: vi.fn(), readChannelInventory: vi.fn(), fetchChannelPlans: vi.fn(),
  fetchChannelPlan: vi.fn(), previewChannelInventory: vi.fn(), confirmChannelPlan: vi.fn(), reconcileChannelPlan: vi.fn(),
  newChannelInventoryKey: vi.fn(() => "synthetic-key"),
}));
vi.mock("./channelInventoryApi", async () => {
  const actual = await vi.importActual<typeof import("./channelInventoryApi")>("./channelInventoryApi");
  return { ...actual, ...api };
});
let currentRole = "Publisher";

const accounts = [{ channel_account_key: "account-1", display_name: "Tienda Uno", channel: "mercado_libre", status: "enabled" }];
const catalog = {
  account: accounts[0], sales_complete: true,
  rows: [{ row_key: "listing-1:member-1", family_id: "family-1", family_name: "Polera", listing_key: "listing-1", member_key: "member-1", external_listing_id: "MLC123", external_member_id: "11", title: "Polera", label: "Rojo · M", internal_sku: "SKU-1", packaging_name: "2 件套", units_per_sale: 2, target_kind: "sku", listing_status: "active", sales_complete: true, sold_quantity_30d: 4 }],
};
const preview = { plan_id: "plan-1", account_key: "account-1", status: "PREVIEW", version: 1, expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(), reason: "stock count", rows: [{ row_id: "row-1", item_id: "MLC123", variation_id: "11", before_quantity: 5, target_quantity: 0, status: "READY" }] };
const confirmed = { ...preview, status: "QUEUED", version: 2, rows: [{ ...preview.rows[0], status: "SENDING" }] };
const terminal = { ...preview, status: "SUCCEEDED", version: 3, rows: [{ ...preview.rows[0], status: "SUCCEEDED", observed: { quantity: 0, observed_at: "2026-10-21T00:00:00Z" } }] };

function renderInRouter(page: ReactNode) {
  return rtlRender(<MemoryRouter basename="/ops" initialEntries={["/ops/channel/inventory"]}>{page}</MemoryRouter>);
}

describe("ChannelInventoryPage", () => {
  beforeEach(() => {
    vi.resetAllMocks(); sessionStorage.clear();
    currentRole = "Publisher";
    vi.spyOn(document, "querySelector").mockImplementation((selector) => {
      if (selector.includes("app-actor")) return { content: "operator-1" } as HTMLMetaElement;
      if (selector.includes("app-role")) return { content: currentRole } as HTMLMetaElement;
      return null;
    });
    api.fetchChannelAccounts.mockResolvedValue(accounts);
    api.fetchChannelCatalog.mockResolvedValue(catalog);
    api.readChannelInventory.mockImplementation((_account: string, targets: Array<{ item_id: string; variation_id: string | null }>) => ({ rows: targets.map((target) => ({ ...target, quantity: 5, can_write: true, listing_status: "active", fingerprint: "fingerprint-1", stock_identity: "stock-1", observed_at: "2026-10-21T00:00:00Z" })) }));
    api.fetchChannelPlans.mockResolvedValue([]);
    api.fetchChannelPlan.mockResolvedValue(preview);
    api.previewChannelInventory.mockResolvedValue(preview);
    api.confirmChannelPlan.mockResolvedValue(confirmed);
    api.reconcileChannelPlan.mockResolvedValue(terminal);
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it("renders a failed standalone item and restores it through row retry", async () => {
    api.fetchChannelCatalog.mockResolvedValue({ ...catalog, rows: [{ ...catalog.rows[0], family_id: null, family_name: null, external_member_id: null, member_key: null }] });
    api.readChannelInventory.mockResolvedValueOnce({ rows: [{ item_id: "MLC123", variation_id: null, quantity: null, can_write: false, read_failed: true, reason: "channel_read_failed" }] });
    renderInRouter(<ChannelInventoryPage />);
    const retry = await screen.findByRole("button", { name: "重新读取此项" });
    const input = screen.getByRole("spinbutton", { name: /店铺库存目标/ });
    expect(input).toHaveProperty("value", "");
    expect(input).toHaveProperty("disabled", true);
    fireEvent.click(retry);
    await waitFor(() => expect(input).toHaveProperty("disabled", false));
    expect(input).toHaveProperty("value", "5");
    expect(api.readChannelInventory.mock.calls[1]?.[1]).toEqual([{ item_id: "MLC123", variation_id: null }]);
  });

  it("shows readable variant attributes and keeps SKU and copyable channel IDs", async () => {
    api.fetchChannelCatalog.mockResolvedValue({ ...catalog, rows: [{
      ...catalog.rows[0], label: null, display_label: null,
      attributes: [{ id: "COLOR", name: "Color", value_name: "Azul" }, { id: "SIZE", name: "Talla", value_name: "M" }],
    }] });
    renderInRouter(<ChannelInventoryPage />);
    const expanders = await screen.findAllByRole("button", { name: "Polera" });
    fireEvent.click(expanders[0]!);
    expect(await screen.findByText("Color: Azul · Talla: M")).toBeInTheDocument();
    expect(screen.getByText(/SKU-1/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "复制 MLCID" })).toBeInTheDocument();
    const tableScroll = screen.getByLabelText("渠道销售项目表格，可横向滚动");
    expect(tableScroll).toHaveAttribute("tabindex", "0");
  });

  it("fails closed when the catalog belongs to a different account", async () => {
    api.fetchChannelCatalog.mockResolvedValue({ ...catalog, account: { ...accounts[0], channel_account_key: "account-other" } });
    renderInRouter(<ChannelInventoryPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("渠道目录账号与当前所选账号不一致");
    expect(api.readChannelInventory).not.toHaveBeenCalled();
    expect(screen.queryByRole("spinbutton", { name: /店铺库存目标/ })).toBeNull();
  });

  it("clears selected rows on account switch and disables rows not writable for the new account", async () => {
    const twoAccounts = [...accounts, { ...accounts[0], channel_account_key: "account-2", display_name: "Tienda Dos" }];
    api.fetchChannelAccounts.mockResolvedValue(twoAccounts);
    api.fetchChannelCatalog.mockImplementation(async (key: string) => ({ ...catalog, account: twoAccounts.find((item) => item.channel_account_key === key) }));
    api.readChannelInventory.mockImplementation((_key: string, targets: Array<{ item_id: string; variation_id: string | null }>) => ({ rows: targets.map((target) => ({ ...target, quantity: 5, can_write: _key === "account-1", fingerprint: "f", stock_identity: "s" })) }));
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    const selected = await screen.findByRole("checkbox", { name: "选择 Polera · Rojo · M" });
    fireEvent.click(selected);
    expect(screen.getByText(/已选\s*1\s*项/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("渠道账号"), { target: { value: "account-2" } });
    await screen.findByText("Tienda Dos · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    expect(screen.getByText(/已选\s*0\s*项/)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "选择 Polera · Rojo · M" })).toHaveProperty("disabled", true);
  });

  it("keeps an unknown preview locked after rereading the same account catalog", async () => {
    api.previewChannelInventory.mockRejectedValueOnce(new ChannelInventoryError("结果未知", { unknown: true }));
    vi.spyOn(window, "confirm").mockReturnValue(true);
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    const target = screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" });
    fireEvent.change(target, { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "stock count" } });
    fireEvent.click(screen.getByRole("button", { name: "保存此项预览" }));
    await waitFor(() => expect(api.previewChannelInventory).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(sessionStorage.getItem("commerce-ops:channel-inventory:operator-1:account-1:preview")).not.toBeNull());
    expect(target).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("button", { name: "刷新渠道数据" }));
    await waitFor(() => expect(api.fetchChannelCatalog).toHaveBeenCalledTimes(2));
    await screen.findByText(/预览结果待核对/);
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    expect(screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" })).toHaveProperty("disabled", true);
    expect(api.previewChannelInventory).toHaveBeenCalledTimes(1);
  });

  it("reads large catalogs in exact 20-target batches and rejects previews above 100", async () => {
    const rows = Array.from({ length: 101 }, (_, index) => ({
      ...catalog.rows[0], row_key: `listing-${index}`, family_id: null, family_name: null,
      listing_key: `listing-${index}`, member_key: null, external_listing_id: `MLC${index}`,
      external_member_id: null, title: `Polera ${index}`, label: `Venta ${index}`,
    }));
    api.fetchChannelCatalog.mockResolvedValue({ ...catalog, rows });
    api.readChannelInventory.mockImplementation((_key: string, targets: Array<{ item_id: string; variation_id: string | null }>) => ({ rows: targets.map((target) => ({ ...target, quantity: 5, can_write: true, fingerprint: "f", stock_identity: "s" })) }));
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    await waitFor(() => expect(api.readChannelInventory).toHaveBeenCalledTimes(6));
    const calls = api.readChannelInventory.mock.calls.map((call) => call[1] as Array<{ item_id: string; variation_id: string | null }>);
    expect(calls.map((targets) => targets.length)).toEqual([20, 20, 20, 20, 20, 1]);
    const identities = calls.flatMap((targets) => targets.map((target) => `${target.item_id}:${target.variation_id ?? ""}`));
    expect(new Set(identities).size).toBe(101);
    expect(identities).toHaveLength(101);
    const targetInputs = screen.getAllByRole("spinbutton", { name: /店铺库存目标/ });
    expect(targetInputs).toHaveLength(101);
    expect(targetInputs[0]).toHaveProperty("value", "5");
    fireEvent.click(screen.getByLabelText("选择当前可操作项目"));
    fireEvent.change(screen.getByLabelText("统一数量"), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "bulk count" } });
    fireEvent.click(screen.getByRole("button", { name: "应用到已选" }));
    fireEvent.click(screen.getByRole("button", { name: "预览改动" }));
    expect(await screen.findByText("一次最多预览 100 个销售项目，请分批操作。")).toBeInTheDocument();
    expect(api.previewChannelInventory).not.toHaveBeenCalled();
  });

  it("keeps preview targets exact when selecting from a filtered catalog", async () => {
    const rows = [
      { ...catalog.rows[0], row_key: "low", family_id: null, family_name: null, listing_key: "low", member_key: null, external_listing_id: "MLC-LOW", external_member_id: null, title: "Low stock", label: "Low" },
      { ...catalog.rows[0], row_key: "healthy", family_id: null, family_name: null, listing_key: "healthy", member_key: null, external_listing_id: "MLC-HEALTHY", external_member_id: null, title: "Healthy stock", label: "Healthy" },
    ];
    api.fetchChannelCatalog.mockResolvedValue({ ...catalog, rows });
    api.readChannelInventory.mockImplementation((_key: string, targets: Array<{ item_id: string; variation_id: string | null }>) => ({ rows: targets.map((target) => ({ ...target, quantity: target.item_id === "MLC-LOW" ? 3 : 20, can_write: true, fingerprint: "f", stock_identity: "s" })) }));
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByLabelText("低库存"));
    fireEvent.click(screen.getByLabelText("选择当前可操作项目"));
    expect(screen.getByText(/已选\s*1\s*项/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("统一数量"), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "low stock correction" } });
    fireEvent.click(screen.getByRole("button", { name: "应用到已选" }));
    fireEvent.click(screen.getByRole("button", { name: "预览改动" }));
    await screen.findByText(/库存目标预览/);
    expect(api.previewChannelInventory.mock.calls[0]?.[1].targets).toEqual([
      { item_id: "MLC-LOW", variation_id: null, quantity: 0, expected_quantity: 3 },
    ]);
  });

  it("does not select hidden children from a collapsed group", async () => {
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    const group = await screen.findByRole("checkbox", { name: "选择当前可见且可操作的项目：Polera" });
    expect(group).toHaveProperty("disabled", true);
    expect(group).toHaveProperty("checked", false);
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    await waitFor(() => expect(group).toHaveProperty("disabled", false));
    fireEvent.click(group);
    expect(screen.getByRole("checkbox", { name: "选择 Polera · Rojo · M" })).toHaveProperty("checked", true);
    fireEvent.click(group);
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    expect(group).toHaveProperty("disabled", true);
    expect(group).toHaveProperty("checked", false);
  });

  it("checks select-all against writable visible rows only", async () => {
    api.fetchChannelCatalog.mockResolvedValue({ ...catalog, rows: [catalog.rows[0], { ...catalog.rows[0], row_key: "paused", member_key: "member-2", external_member_id: "22", label: "Azul", listing_status: "paused" }] });
    api.readChannelInventory.mockImplementation((_account: string, targets: Array<{ item_id: string; variation_id: string | null }>) => ({ rows: targets.map((target) => ({ ...target, quantity: 5, can_write: target.variation_id !== "22", listing_status: target.variation_id === "22" ? "paused" : "active", fingerprint: "f", stock_identity: "s" })) }));
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    const all = screen.getByLabelText("选择当前可操作项目");
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "选择 Polera · Rojo · M" })).toHaveProperty("disabled", false));
    fireEvent.click(all);
    expect(all).toHaveProperty("checked", true);
    expect(screen.getByRole("checkbox", { name: "选择 Polera · Azul" })).toHaveProperty("checked", false);
    fireEvent.click(all);
    expect(all).toHaveProperty("checked", false);
  });

  it.each(["Publisher", "Admin"])("submits exact direct-stock targets only after preview and acknowledgment for %s", async (role) => {
    currentRole = role;
    renderInRouter(<ChannelInventoryPage />);
    expect(screen.getByRole("link", { name: "工作台" })).toHaveAttribute("href", "/ops");
    expect(screen.getByRole("link", { name: "渠道运营" })).toHaveAttribute("href", "/ops/channel");
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    const target = screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" });
    expect(target).toHaveProperty("disabled", false);
    fireEvent.change(target, { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "stock count" } });
    fireEvent.click(screen.getByRole("button", { name: "保存此项预览" }));
    await screen.findByText(/库存目标预览 · 待发布者确认/);
    expect(api.previewChannelInventory).toHaveBeenCalledTimes(1);
    expect(api.previewChannelInventory.mock.calls[0]?.[1]).toEqual({
      reason: "stock count", targets: [{ item_id: "MLC123", variation_id: "11", quantity: 0, expected_quantity: 5 }],
    });
    expect(api.confirmChannelPlan).not.toHaveBeenCalled();
    fireEvent.click(screen.getByLabelText("我已核对以上目标数量，确认修改店铺库存"));
    fireEvent.click(screen.getByRole("button", { name: "确认同步到店铺" }));
    await screen.findByRole("heading", { name: /后台执行中/ });
    expect(api.confirmChannelPlan).toHaveBeenCalledWith("account-1", "plan-1", 1, "synthetic-key");
    expect(sessionStorage.getItem("commerce-ops:channel-inventory:operator-1:account-1:confirm")).toBeNull();
  });

  it("keeps an unknown confirm read-only and reconciles without confirming again", async () => {
    api.confirmChannelPlan.mockRejectedValueOnce(new ChannelInventoryError("offline", { unknown: true }));
    api.fetchChannelPlan.mockResolvedValue(preview);
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" }), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "stock count" } });
    fireEvent.click(screen.getByRole("button", { name: "保存此项预览" }));
    await screen.findByText(/库存目标预览 · 待发布者确认/);
    fireEvent.click(screen.getByLabelText("我已核对以上目标数量，确认修改店铺库存"));
    fireEvent.click(screen.getByRole("button", { name: "确认同步到店铺" }));
    await screen.findByText(/确认结果仍未知/);
    expect(screen.queryByRole("button", { name: "确认同步到店铺" })).toBeNull();
    expect(screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" })).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("button", { name: "核对未决结果" }));
    await screen.findByRole("heading", { name: /已全部生效/ });
    expect(api.confirmChannelPlan).toHaveBeenCalledTimes(1);
    expect(api.reconcileChannelPlan).toHaveBeenCalledTimes(1);
  });

  it("shows catalog read-only to viewers and does not expose a submit control", async () => {
    currentRole = "Viewer";
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    expect(screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" })).toHaveProperty("disabled", true);
    expect(screen.queryByRole("button", { name: "预览改动" })).toBeNull();
  });

  it("lets Editors preview inventory changes but keeps Publisher confirmation disabled", async () => {
    currentRole = "Editor";
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" }), { target: { value: "4" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "editor preview" } });
    fireEvent.click(screen.getByRole("button", { name: "保存此项预览" }));
    await screen.findByText(/库存目标预览 · 待发布者确认/);
    expect(screen.queryByLabelText("我已核对以上目标数量，确认修改店铺库存")).toBeNull();
    expect(screen.getByRole("button", { name: "确认同步到店铺" })).toHaveProperty("disabled", true);
    expect(api.previewChannelInventory).toHaveBeenCalledTimes(1);
    expect(api.confirmChannelPlan).not.toHaveBeenCalled();
  });

  it("disables confirmation and asks for a fresh preview when an open preview expires", async () => {
    const startedAt = Date.now();
    const clock = vi.spyOn(Date, "now").mockReturnValue(startedAt);
    const expiresAt = new Date(startedAt + 250).toISOString();
    api.previewChannelInventory.mockResolvedValueOnce({ ...preview, expires_at: expiresAt });
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" }), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "stock count" } });
    fireEvent.click(screen.getByRole("button", { name: "保存此项预览" }));
    await screen.findByText(/库存目标预览 · 待发布者确认/);
    fireEvent.click(screen.getByLabelText("我已核对以上目标数量，确认修改店铺库存"));
    const confirm = screen.getByRole("button", { name: "确认同步到店铺" });
    expect(confirm).toHaveProperty("disabled", false);
    clock.mockReturnValue(startedAt + 1000);

    await waitFor(() => expect(screen.getByRole("button", { name: "确认同步到店铺" })).toHaveProperty("disabled", true), { timeout: 2500, interval: 50 });
    expect(screen.getByText("此预览已过期，不能确认。请重新预览并核对最新库存。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认同步到店铺" }));
    expect(api.confirmChannelPlan).not.toHaveBeenCalled();
  });

  it("checks expiry at confirmation time even before the expiry timer rerenders the button", async () => {
    const expiresAt = new Date(Date.now() + 60_000).toISOString();
    api.previewChannelInventory.mockResolvedValueOnce({ ...preview, expires_at: expiresAt });
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" }), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "stock count" } });
    fireEvent.click(screen.getByRole("button", { name: "保存此项预览" }));
    await screen.findByText(/库存目标预览 · 待发布者确认/);
    fireEvent.click(screen.getByLabelText("我已核对以上目标数量，确认修改店铺库存"));
    const confirm = screen.getByRole("button", { name: "确认同步到店铺" });
    expect(confirm).toHaveProperty("disabled", false);

    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date(expiresAt).getTime() + 1);
      fireEvent.click(confirm);
      expect(api.confirmChannelPlan).not.toHaveBeenCalled();
      expect(screen.getByText("此预览已过期，不能确认。请重新预览并核对最新库存。")).toBeInTheDocument();
    } finally { vi.useRealTimers(); }
  });

  it("fails closed when app-role is absent", async () => {
    currentRole = "";
    renderInRouter(<ChannelInventoryPage />);
    await screen.findByText("Tienda Uno · mercado_libre");
    fireEvent.click(screen.getByRole("button", { name: "Polera" }));
    expect(screen.getByRole("spinbutton", { name: "店铺库存目标：Polera · Rojo · M" })).toHaveProperty("disabled", true);
    expect(screen.queryByRole("button", { name: "预览改动" })).toBeNull();
    expect(api.previewChannelInventory).not.toHaveBeenCalled();
  });
});
