import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

  it("shows local inventory and cost actions while channel reads remain pending", async () => {
    api.fetchChannelSnapshot.mockImplementation(() => new Promise(() => {}));
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    expect((await screen.findAllByText("Negro · M")).length).toBeGreaterThan(0);
    expect(screen.queryByText("正在读取库存事实…")).not.toBeInTheDocument();
    expect(screen.getByText("正在读取渠道账号和链接快照…")).toBeInTheDocument();
  });

  it("shows fixed bundle current/target sets and component facts without inventing missing values", async () => {
    api.fetchChannelSnapshot.mockResolvedValue({ ...channels, distributions: [{ distribution_id: "bundle-dist", status: "SUCCEEDED", target_kind: "fixed_bundle" }] });
    api.fetchDistribution.mockResolvedValue({ distribution_id: "bundle-dist", status: "SUCCEEDED", target_kind: "fixed_bundle",
      bundle_target: { current_quantity: 4, observed_quantity: 99, target_quantity: 5 },
      components: [
        { internal_sku: "SKU-1", quantity_per_set: 2, on_hand: 20, current_link_occupation: 8, target_required: 10, available: 12, reserve_delta: 2 },
        { internal_sku: "SKU-UNMAPPED", quantity_per_set: 1, on_hand: 15, current_link_occupation: 6, target_required: 5, available: 9, reserve_delta: -1 },
        { internal_sku: "SKU-MISSING", on_hand: 0, available: null },
      ] });
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    fireEvent.click(await screen.findByRole("button", { name: /固定组合 · 已完成/ }));
    expect(await screen.findByText("平台销售套数 4 → 5")).toBeInTheDocument();
    const table = within(screen.getByRole("table", { name: "固定组合组件占用明细" }));
    const first = within(table.getByRole("row", { name: /SKU-1/ }));
    expect(first.getByText("Negro · M")).toBeInTheDocument();
    expect(first.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["2", "20", "8", "10", "12", "2"]);
    const second = within(table.getByRole("row", { name: /SKU-UNMAPPED/ }));
    expect(second.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["1", "15", "6", "5", "9", "-1"]);
    const missing = within(table.getByRole("row", { name: /SKU-MISSING/ }));
    expect(missing.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["—", "0", "—", "—", "—", "—"]);
    expect(api.previewDistribution).not.toHaveBeenCalled();
    expect(api.confirmDistribution).not.toHaveBeenCalled();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
    expect(api.reconcileDistribution).not.toHaveBeenCalled();
  });

  it.each([2, 3])("enforces the stocktake reservation floor for target %s", async (target) => {
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    fireEvent.click(screen.getByRole("button", { name: "盘点" }));
    fireEvent.change(screen.getByLabelText("盘点后的实物件数"), { target: { value: String(target) } });
    fireEvent.change(screen.getByLabelText("操作原因（必填）"), { target: { value: "synthetic recount" } });
    fireEvent.click(screen.getByRole("button", { name: "准备预览" }));
    if (target < 3) {
      expect(screen.getByRole("alert")).toHaveTextContent("盘点后库存不能低于已确认与不确定占用合计 3 件");
      expect(screen.queryByRole("button", { name: "确认保存此项" })).not.toBeInTheDocument();
    } else expect(screen.getByRole("button", { name: "确认保存此项" })).toBeInTheDocument();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
  });

  it("blocks batch stocktake below the reservation floor before preview", async () => {
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    fireEvent.click(screen.getByRole("button", { name: "选择当前活动 SKU" }));
    fireEvent.change(screen.getByLabelText("统一数量 / 金额"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("操作原因"), { target: { value: "synthetic batch recount" } });
    fireEvent.click(screen.getByRole("button", { name: "查看逐项变化" }));
    expect(screen.getByRole("alert")).toHaveTextContent("盘点后库存不能低于已确认与不确定占用合计 3 件");
    expect(api.postInventoryAction).not.toHaveBeenCalled();
  });

  it.each([true, false])("shows separate cost history and empty state: %s", async (hasHistory) => {
    const records = [110, 220, 330].map((amount, index) => ({ amount, currency: "CLP", created_at: `2026-10-0${index + 1}T12:00:00Z`, set_as_current: true, reason: `purchase-${index}`, receipt_reference: `receipt-${index}` }));
    api.fetchInventoryWorkspace.mockResolvedValue({ ...workspace, skus: [{ ...workspace.skus[0], cost_history: hasHistory ? records : [], cost_current: hasHistory ? records[2] : null }] });
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    fireEvent.click(screen.getByText("更多操作"));
    fireEvent.click(screen.getByRole("button", { name: "流水" }));
    const region = screen.getByRole("region", { name: "成本历史" });
    if (hasHistory) {
      expect(within(region).getAllByRole("listitem")).toHaveLength(3);
      expect(within(region).getByText("330 CLP")).toBeInTheDocument();
      expect(within(region).getAllByText("当前成本参考")).toHaveLength(1);
      expect(within(region).getByText("凭证引用：receipt-0")).toBeInTheDocument();
      expect(within(region).getByText("原因：purchase-1")).toBeInTheDocument();
      expect(within(region).getAllByText(/记录时间/)).toHaveLength(3);
    } else expect(within(region).getByText("该 SKU 暂无采购成本历史。")).toBeInTheDocument();
    expect(api.fetchSkuMovements).toHaveBeenCalled();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
  });

  it("selects SKU scope by keyboard and cancels with Escape without writes", async () => {
    api.fetchInventoryWorkspace.mockResolvedValue({ ...workspace, skus: [...workspace.skus, { ...workspace.skus[0], internal_sku: "SKU-ARCHIVED", status: "archived" }] });
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    const trigger = screen.getByRole("combobox", { name: "SKU 范围" });
    trigger.focus();
    expect(trigger).toHaveFocus();
    expect(screen.queryByText("SKU-ARCHIVED")).not.toBeInTheDocument();
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    expect(screen.getByRole("listbox")).toBeInTheDocument();
    fireEvent.keyDown(trigger, { key: "End" });
    fireEvent.keyDown(trigger, { key: "Enter" });
    expect(trigger).toHaveTextContent("包括归档 SKU");
    expect(screen.getByText("SKU-ARCHIVED")).toBeInTheDocument();
    expect(trigger).toHaveFocus();
    fireEvent.keyDown(trigger, { key: " " });
    fireEvent.keyDown(trigger, { key: "Home" });
    fireEvent.keyDown(trigger, { key: "Escape" });
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
    expect(trigger).toHaveTextContent("包括归档 SKU");
    fireEvent.keyDown(trigger, { key: "Enter" });
    fireEvent.keyDown(trigger, { key: "ArrowUp" });
    fireEvent.keyDown(trigger, { key: " " });
    expect(screen.queryByText("SKU-ARCHIVED")).not.toBeInTheDocument();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
    expect(api.confirmDistribution).not.toHaveBeenCalled();
  });

  it.each(["escape", "button", "backdrop"] as const)("closes via %s and returns focus without submitting the draft", async (method) => {
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    const opener = screen.getByRole("button", { name: "盘点" });
    opener.focus();
    fireEvent.click(opener);
    const dialog = screen.getByRole("dialog");
    const quantity = within(dialog).getByLabelText("盘点后的实物件数");
    fireEvent.change(quantity, { target: { value: "8" } });
    fireEvent.change(within(dialog).getByLabelText("操作原因（必填）"), { target: { value: "unsaved count" } });
    quantity.focus();
    const backgroundKey = vi.fn();
    document.addEventListener("keydown", backgroundKey);
    try {
      if (method === "escape") fireEvent.keyDown(quantity, { key: "Escape" });
      else if (method === "button") fireEvent.click(within(dialog).getByRole("button", { name: "关闭" }));
      else fireEvent.click(dialog.parentElement!);
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(document.activeElement).toBe(opener);
      expect(backgroundKey).not.toHaveBeenCalled();
      expect(api.postInventoryAction).not.toHaveBeenCalled();
      expect(api.previewDistribution).not.toHaveBeenCalled();
      expect(api.confirmDistribution).not.toHaveBeenCalled();
      expect(api.reconcileDistribution).not.toHaveBeenCalled();
      expect(api.fetchSkuMovements).not.toHaveBeenCalled();
      expect(api.fetchInventoryWorkspace).toHaveBeenCalledTimes(1);
      expect(sessionStorage.length).toBe(0);
    } finally {
      document.removeEventListener("keydown", backgroundKey);
    }
  });

  it("previews a stocktake as an absolute balance and sends CAS body only after explicit confirmation", async () => {
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    expect(await screen.findByText("Chaqueta sintética")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "盘点" }));
    fireEvent.change(screen.getByLabelText("盘点后的实物件数"), { target: { value: "3" } });
    fireEvent.change(screen.getByLabelText("操作原因（必填）"), { target: { value: "physical count" } });
    fireEvent.click(screen.getByRole("button", { name: "准备预览" }));
    expect(screen.getByText(/当前 10 件 · 盘点后 3 件/)).toBeTruthy();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "确认保存此项" }));
    await waitFor(() => expect(api.postInventoryAction).toHaveBeenCalledTimes(1));
    const write = api.postInventoryAction.mock.calls[0]?.[1];
    expect(write).toMatchObject({ key: "inventory-test-key", body: { action: "stocktake", internal_sku: "SKU-1", actual_quantity: 3, expected_balance_revision: 7, reason: "physical count" } });
    await waitFor(() => expect(api.fetchInventoryWorkspace).toHaveBeenCalledTimes(2));
  });

  it("does not advance after UNKNOWN and resumes with the same saved request after refresh", async () => {
    api.postInventoryAction.mockRejectedValueOnce(new InventoryApiError("unknown", { unknown: true })).mockResolvedValue({ operation_id: "op-1", skus: [{ internal_sku: "SKU-1", resulting_balance: 3, revision: 8 }] });
    render(<MemoryRouter><ProductInventoryPage productKey="prod-1" /></MemoryRouter>);
    await screen.findByText("Chaqueta sintética");
    fireEvent.click(screen.getByRole("button", { name: "选择当前活动 SKU" }));
    fireEvent.change(screen.getByLabelText("统一数量 / 金额"), { target: { value: "3" } });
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
    fireEvent.click(screen.getByText("更多操作"));
    fireEvent.click(screen.getByRole("button", { name: "分配" }));
    fireEvent.change(screen.getByLabelText(/当前 4 套/), { target: { value: "5" } });
    fireEvent.change(screen.getByLabelText("分配原因（必填）"), { target: { value: "recount" } });
    fireEvent.click(screen.getByRole("button", { name: "保存预览" }));
    await screen.findByText("等待确认");
    expect(screen.getByText(/4 → 5 套（每套 1 件）/)).toBeInTheDocument();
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
