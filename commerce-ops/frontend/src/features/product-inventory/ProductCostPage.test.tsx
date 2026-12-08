import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ProductCostPage } from "./ProductCostPage";

const api = vi.hoisted(() => ({ fetchInventoryWorkspace: vi.fn(), fetchChannelSnapshot: vi.fn(), postInventoryAction: vi.fn() }));
vi.mock("./inventoryApi", async () => ({ ...await vi.importActual<typeof import("./inventoryApi")>("./inventoryApi"), ...api, newInventoryRequestKey: vi.fn(() => "cost-key") }));
const workspace = { product_name: "Product", capabilities: { record_cost: true }, skus: [
  { internal_sku: "SKU-1", status: "active", variant_label: "Black · M", balance: { on_hand: 3, revision: 1 }, cost_current: { amount: 100, currency: "CLP" }, cost_history: [] },
  { internal_sku: "SKU-2", status: "active", variant_label: "Blue · M", balance: { on_hand: 2, revision: 1 }, cost_current: null, cost_history: [] },
] };
const setIdentity = (role = "editor", actor = "operator") => vi.spyOn(document, "querySelector").mockImplementation((query) => query.includes("app-actor") ? ({ content: actor } as HTMLMetaElement) : query.includes("app-role") ? ({ content: role } as HTMLMetaElement) : null);
const setup = () => { api.fetchInventoryWorkspace.mockResolvedValue(workspace); api.postInventoryAction.mockResolvedValue({ internal_sku: "SKU-1" }); setIdentity(); };
const fillCost = async () => { await screen.findByText("Black · M"); fireEvent.change(screen.getByLabelText("SKU-1 采购成本"), { target: { value: "1250" } }); fireEvent.click(screen.getByLabelText("选择 SKU-1")); fireEvent.change(screen.getByLabelText("原因（必填）"), { target: { value: "采购" } }); fireEvent.click(screen.getByText("预览成本保存")); await screen.findByText(/预览已准备/); };

describe("ProductCostPage", () => {
  beforeEach(() => { vi.clearAllMocks(); sessionStorage.clear(); setup(); });
  it("saves one cost with preview and never requests channel data or exposes stock operations", async () => {
    render(<ProductCostPage productKey="prod-1" />); await fillCost();
    fireEvent.click(screen.getByText("确认保存批次"));
    await waitFor(() => expect(api.postInventoryAction).toHaveBeenCalledTimes(1));
    expect(api.postInventoryAction.mock.calls[0]![1]).toMatchObject({ key: "cost-key", body: { action: "record_cost", internal_sku: "SKU-1", amount: 1250, reason: "采购", currency: "CLP", set_as_current: true } });
    expect(api.fetchChannelSnapshot).not.toHaveBeenCalled();
    expect(screen.queryByText(/入库|出库|盘点|分配/)).not.toBeInTheDocument();
  });
  it("preserves the identical request body and key after UNKNOWN, reload, and recovery", async () => {
    api.postInventoryAction.mockRejectedValueOnce(Object.assign(new Error("unknown"), { unknown: true })).mockResolvedValueOnce({ internal_sku: "SKU-1" });
    const first = render(<ProductCostPage productKey="prod-1" />); await fillCost(); fireEvent.click(screen.getByText("确认保存批次"));
    await screen.findByText(/未知/); const saved = JSON.parse(sessionStorage.getItem("commerce-ops:inventory:operator:prod-1:batch")!);
    first.unmount(); render(<ProductCostPage productKey="prod-1" />); await screen.findByText(/未知/);
    fireEvent.click(screen.getByText("刷新成本核对")); await waitFor(() => expect(screen.getByText("用原请求恢复未完成项")).toBeEnabled());
    fireEvent.click(screen.getByText("用原请求恢复未完成项")); await waitFor(() => expect(api.postInventoryAction).toHaveBeenCalledTimes(2));
    const retry = api.postInventoryAction.mock.calls[1]![1];
    expect(retry.key).toBe(saved.items[0].key); expect(JSON.stringify(retry.body)).toBe(saved.items[0].bodyText);
  });
  it("supports sequential batch costs", async () => {
    render(<ProductCostPage productKey="prod-1" />); await screen.findByText("Black · M");
    for (const sku of ["SKU-1", "SKU-2"]) { fireEvent.change(screen.getByLabelText(`${sku} 采购成本`), { target: { value: "200" } }); fireEvent.click(screen.getByLabelText(`选择 ${sku}`)); }
    fireEvent.change(screen.getByLabelText("原因（必填）"), { target: { value: "采购单" } }); fireEvent.click(screen.getByText("预览成本保存")); await screen.findByText(/预览已准备/); fireEvent.click(screen.getByText("确认保存批次"));
    await waitFor(() => expect(api.postInventoryAction).toHaveBeenCalledTimes(2));
    expect(api.postInventoryAction.mock.calls.map((call) => (call[1] as { body: { action: string } }).body.action)).toEqual(["record_cost", "record_cost"]);
  });
  it("blocks viewer writes and fail-closes on legacy inventory drafts", async () => {
    setIdentity("viewer"); render(<ProductCostPage productKey="prod-1" />); await screen.findByText("Black · M");
    expect(screen.getByLabelText("SKU-1 采购成本")).toBeDisabled(); expect(api.postInventoryAction).not.toHaveBeenCalled();
    expect(api.fetchChannelSnapshot).not.toHaveBeenCalled();
  });
  it("does not mark recovery refreshed when the workspace refresh fails", async () => {
    api.postInventoryAction.mockRejectedValueOnce(Object.assign(new Error("unknown"), { unknown: true }));
    render(<ProductCostPage productKey="prod-1" />); await fillCost(); fireEvent.click(screen.getByText("确认保存批次")); await screen.findByText(/未知/);
    api.fetchInventoryWorkspace.mockRejectedValueOnce(new Error("refresh failed")); fireEvent.click(screen.getByText("刷新成本核对"));
    await screen.findAllByText(/refresh failed/); expect(screen.getByText("用原请求恢复未完成项")).toBeDisabled();
  });
});
