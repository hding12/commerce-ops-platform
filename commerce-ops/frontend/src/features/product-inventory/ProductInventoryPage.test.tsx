import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { InventoryApiError } from "./inventoryApi";
import { ProductInventoryPage } from "./ProductInventoryPage";

const api = vi.hoisted(() => ({
  fetchInventoryWorkspace: vi.fn(), fetchChannelSnapshot: vi.fn(), fetchSkuMovements: vi.fn(),
  postInventoryAction: vi.fn(), fetchDistribution: vi.fn(), previewDistribution: vi.fn(),
  confirmDistribution: vi.fn(), reconcileDistribution: vi.fn(),
}));
vi.mock("./inventoryApi", async () => {
  const actual = await vi.importActual<typeof import("./inventoryApi")>("./inventoryApi");
  return { ...actual, ...api, newInventoryRequestKey: vi.fn(() => "inventory-test-key") };
});

const workspace = {
  product_key: "prod-1", product_name: "Chaqueta sintética", product_status: "active", product_type_key: "apparel",
  revision_number: 4, style_count: 1, active_variant_count: 1,
  capabilities: { receive: true, issue: true, stocktake: true, record_cost: true, reallocate: true },
  skus: [{ internal_sku: "SKU-1", status: "active", variant_label: "Negro · M", balance: { on_hand: 10, revision: 7 },
    availability: { confirmed_allocated: 2, unknown_exposure: 1, remaining_publishable: 7 }, allocations: [], cost_current: null, cost_history: [] }],
  blocked: [],
};
const channels = {
  product_key: "prod-1", capabilities: { preview: true, confirm: true },
  accounts: [{ channel_account_key: "acct-1", account_label: "Tienda Uno", channel: "mercado_libre" }],
  skus: [{ internal_sku: "SKU-1", pending_distribution: false, channels: [{ channel_account_key: "acct-1", quantity: 4, status: "ok", can_sync: true, listing_key: "listing-1", member_key: "member-1", confirmed_base_units: 4, unknown_base_units: 0, units_per_sale: 1 }] }],
  distributions: [],
};
const distribution = { distribution_id: "dist-1", status: "PREVIEW", reason: "recount", target_kind: "sku", items: [{ internal_sku: "SKU-1", status: "PREVIEW", links: [{ channel_account_key: "acct-1", listing_key: "listing-1", member_key: "member-1", observed_quantity: 4, target_quantity: 5, units_per_sale: 1 }] }] };

describe("ProductInventoryPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    vi.spyOn(document, "querySelector").mockImplementation((selector) => {
      if (selector.includes("app-actor")) return { content: "operator-1" } as HTMLMetaElement;
      if (selector.includes("app-role")) return { content: "editor" } as HTMLMetaElement;
      return null;
    });
    api.fetchInventoryWorkspace.mockResolvedValue(workspace);
    api.fetchChannelSnapshot.mockResolvedValue(channels);
    api.fetchSkuMovements.mockResolvedValue([]);
    api.postInventoryAction.mockResolvedValue({ operation_id: "op-1", skus: [{ internal_sku: "SKU-1", resulting_balance: 0, revision: 8 }] });
    api.previewDistribution.mockResolvedValue(distribution);
    api.confirmDistribution.mockResolvedValue({ ...distribution, status: "QUEUED" });
    api.fetchDistribution.mockResolvedValue({ ...distribution, status: "QUEUED" });
    api.reconcileDistribution.mockResolvedValue({ ...distribution, status: "RUNNING" });
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it("previews a stocktake as an absolute balance and sends CAS body only after explicit confirmation", async () => {
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    expect(await screen.findByText("Chaqueta sintética")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "盘点" }));
    fireEvent.change(screen.getByLabelText("盘点后的实物件数"), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("操作原因（必填）"), { target: { value: "physical count" } });
    fireEvent.click(screen.getByRole("button", { name: "准备预览" }));
    expect(screen.getByText(/当前 10 件 · 盘点后 0 件/)).toBeTruthy();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "确认保存此项" }));
    await waitFor(() => expect(api.postInventoryAction).toHaveBeenCalledTimes(1));
    const write = api.postInventoryAction.mock.calls[0]?.[1];
    expect(write).toMatchObject({ key: "inventory-test-key", body: { action: "stocktake", internal_sku: "SKU-1", actual_quantity: 0, expected_balance_revision: 7, reason: "physical count" } });
    await waitFor(() => expect(api.fetchInventoryWorkspace).toHaveBeenCalledTimes(2));
  });

  it("does not advance after UNKNOWN and resumes with the same saved request after refresh", async () => {
    api.postInventoryAction.mockRejectedValueOnce(new InventoryApiError("unknown", { unknown: true })).mockResolvedValue({ operation_id: "op-1", skus: [{ internal_sku: "SKU-1", resulting_balance: 0, revision: 8 }] });
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    fireEvent.click(screen.getByRole("button", { name: "选择当前活动 SKU" }));
    fireEvent.change(screen.getByLabelText("统一数量 / 金额"), { target: { value: "0" } });
    fireEvent.change(screen.getByLabelText("操作原因"), { target: { value: "stocktake" } });
    fireEvent.click(screen.getByRole("button", { name: "查看逐项变化" }));
    fireEvent.click(screen.getByRole("button", { name: "确认批量提交" }));
    expect(await screen.findAllByText(/本项结果未知/)).toHaveLength(2);
    expect(api.postInventoryAction).toHaveBeenCalledTimes(1);
    const firstKey = api.postInventoryAction.mock.calls[0]?.[1].key;
    fireEvent.click(screen.getByRole("button", { name: "刷新工作区并核对" }));
    const resume = await screen.findByRole("button", { name: "用原请求恢复未完成项" });
    fireEvent.click(resume);
    await waitFor(() => expect(api.postInventoryAction).toHaveBeenCalledTimes(2));
    expect(api.postInventoryAction.mock.calls[1]?.[1].key).toBe(firstKey);
    expect(api.postInventoryAction.mock.calls[1]?.[1].body).toEqual(api.postInventoryAction.mock.calls[0]?.[1].body);
  });

  it("uses the distribution preview DTO and blocks blind confirmation after an unknown result", async () => {
    api.confirmDistribution.mockRejectedValueOnce(new InventoryApiError("unknown", { unknown: true }));
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    fireEvent.click(screen.getByRole("button", { name: "分配" }));
    fireEvent.change(screen.getByLabelText(/当前 4 套/), { target: { value: "5" } });
    fireEvent.change(screen.getByLabelText("分配原因（必填）"), { target: { value: "recount" } });
    fireEvent.click(screen.getByRole("button", { name: "保存预览" }));
    await screen.findByText("等待确认");
    expect(api.previewDistribution.mock.calls[0]?.[1]).toMatchObject({ key: "inventory-test-key", body: { reason: "recount", rows: [{ internal_sku: "SKU-1", targets: [{ channel_account_key: "acct-1", listing_key: "listing-1", member_key: "member-1", quantity: 5 }] }] } });
    fireEvent.click(screen.getByRole("button", { name: "确认并同步渠道" }));
    await screen.findByText(/结果未知，不代表成功/);
    expect(api.confirmDistribution).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "确认并同步渠道" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "只读核对远端状态" }));
    await waitFor(() => expect(api.reconcileDistribution).toHaveBeenCalledTimes(1));
    expect(api.confirmDistribution).toHaveBeenCalledTimes(1);
  });

  it("freezes new inventory writes until a refreshed pending confirmation is read", async () => {
    sessionStorage.setItem("commerce-ops:inventory:operator-1:prod-1:distribution-confirm-intent", JSON.stringify({
      version: 1, productKey: "prod-1", actor: "operator-1", kind: "confirm", key: "original-confirm-key", body: {}, distributionId: "dist-1",
    }));
    api.fetchDistribution.mockRejectedValueOnce(new Error("read unavailable"));
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    const stocktake = screen.getByRole("button", { name: "盘点" });
    await screen.findByRole("button", { name: "只读重新读取原计划" });
    expect(stocktake).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("button", { name: "只读重新读取原计划" }));
    await screen.findByText("排队中");
    expect(sessionStorage.getItem("commerce-ops:inventory:operator-1:prod-1:distribution-confirm-intent")).toBeNull();
    expect(api.confirmDistribution).not.toHaveBeenCalled();
  });
});
