import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ChannelInventoryPage } from "./ChannelInventoryPage";

const fetchMock = vi.fn();
const response = (data: unknown) => ({ ok: true, status: 200, url: location.href, headers: new Headers(), json: async () => ({ data }) });
beforeEach(() => { fetchMock.mockReset(); vi.stubGlobal("fetch", fetchMock); });

describe("ChannelInventoryPage", () => {
  it("filters, sorts and collapses groups and previews only visible selected writable rows", async () => {
    const titles = ["Bravo", "Alpha", "只读项目", "读取失败项目", "已删除项目", "停用项目", "待核对项目"];
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/accounts")) return response({ accounts: [{ channel_account_key: "a", channel: "ML", display_name: "合成店铺", status: "active" }] });
      if (url.endsWith("/catalog")) return response({ account: { channel_account_key: "a", channel: "ML" }, rows: titles.map((title, index) => ({
        row_key: String(index), title, internal_sku: `SKU-${index}`, external_listing_id: `MLC${index}`, lifecycle_status: index === 4 ? "deleted" : index === 5 ? "inactive" : "active",
      })) });
      if (url.endsWith("/read")) return response({ rows: titles.map((_, index) => ({ item_id: `MLC${index}`, variation_id: null, quantity: index === 3 ? null : index + 1,
        can_write: index !== 2, pending: index === 6, read_reason: index === 3 ? "stock_check_failed" : undefined,
        reason: index === 2 ? "账号无写入权限" : undefined, fingerprint: `fp-${index}`, stock_identity: `stock-${index}`,
      })) });
      if (url.endsWith("/preview")) { const body = JSON.parse(String(init?.body)); return response({ plan_id: "preview-visible", status: "PREVIEW", version: 1,
        rows: body.targets.map((target: { item_id: string; quantity: number; expected_quantity: number }) => ({ item_id: target.item_id, variation_id: null, before_quantity: target.expected_quantity, target_quantity: target.quantity, status: "READY" })) }); }
      throw new Error(`unexpected request ${url}`);
    });
    render(<ChannelInventoryPage />);
    await waitFor(() => expect(screen.getByLabelText(/Alpha/)).toBeEnabled());
    for (const title of titles.slice(2)) expect(screen.getByLabelText(new RegExp(title))).toBeDisabled();
    expect(screen.getByText(/账号无写入权限/)).toBeInTheDocument();
    expect(screen.getAllByText(/商品已删除或停用，不可选择/)).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "只选择当前可见可写项" }));
    expect(screen.getAllByRole("checkbox").filter((row) => (row as HTMLInputElement).checked)).toHaveLength(2);
    fireEvent.change(screen.getByLabelText("状态筛选"), { target: { value: "writable" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    expect(screen.getAllByRole("checkbox")[0]).toHaveAccessibleName(/Alpha/);
    fireEvent.change(screen.getByLabelText("排序"), { target: { value: "quantity" } });
    expect(screen.getAllByRole("checkbox")[0]).toHaveAccessibleName(/Bravo/);
    fireEvent.change(screen.getByLabelText("排序"), { target: { value: "quantity-desc" } });
    expect(screen.getAllByRole("checkbox")[0]).toHaveAccessibleName(/Alpha/);
    fireEvent.click(screen.getByRole("button", { name: "折叠 MLC1 · 1 项" }));
    expect(within(screen.getByRole("region", { name: "渠道商品 MLC1" })).queryByRole("checkbox")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("目标渠道可售数量"), { target: { value: "8" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "合成筛选预览" } });
    fireEvent.click(screen.getByRole("button", { name: "预览所选 1 项" }));
    await screen.findByText(/计划 preview-visible/);
    let calls = fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/preview"));
    expect(JSON.parse(String(calls[0]?.[1]?.body)).targets).toEqual([{ item_id: "MLC0", variation_id: null, quantity: 8, expected_quantity: 1 }]);
    fireEvent.click(screen.getByRole("button", { name: "展开 MLC1 · 1 项" }));
    fireEvent.change(screen.getByLabelText("搜索销售项目"), { target: { value: "SKU-1" } });
    expect(screen.queryByText("服务器预览")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "预览所选 1 项" }));
    await screen.findByText(/MLC1: 2 → 8/);
    calls = fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/preview"));
    expect(JSON.parse(String(calls[1]?.[1]?.body)).targets).toEqual([{ item_id: "MLC1", variation_id: null, quantity: 8, expected_quantity: 2 }]);
    fireEvent.change(screen.getByLabelText("搜索销售项目"), { target: { value: "" } });
    for (const [filter, count] of [["readonly", 1], ["failed", 1], ["inactive", 2], ["pending", 1]] as const) {
      fireEvent.change(screen.getByLabelText("状态筛选"), { target: { value: filter } });
      expect(screen.getAllByRole("checkbox")).toHaveLength(count);
      expect(screen.getByRole("button", { name: "预览所选 0 项" })).toBeDisabled();
    }
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST").every(([url]) => /\/(read|preview)$/.test(String(url)))).toBe(true);
    expect(screen.queryByRole("button", { name: /确认.*执行|同步渠道/ })).not.toBeInTheDocument();
  });

  it("refreshes remote stock read-only and previews exactly the selected listing IDs", async () => {
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/accounts")) return response({ accounts: [{ channel_account_key: "acct-a", channel: "ML", display_name: "测试店铺", status: "active" }] });
      if (url.endsWith("/catalog")) return response({ account: { channel_account_key: "acct-a", channel: "ML" }, rows: [
        { row_key: "a", title: "甲", external_listing_id: "MLC111", external_member_id: "12" },
        { row_key: "b", title: "乙", external_listing_id: "MLC222", external_member_id: null },
        { row_key: "c", title: "只读", external_listing_id: "MLC333", external_member_id: null },
      ] });
      if (url.endsWith("/read")) { expect(init?.method).toBe("POST"); const targets = JSON.parse(String(init?.body)).targets; return response({ rows: targets.map((target: { item_id: string; variation_id: string | null }) => ({ ...target, quantity: target.item_id === "MLC111" ? 3 : target.item_id === "MLC222" ? 4 : 2, can_write: target.item_id !== "MLC333", listing_status: "active", fingerprint: `fp-${target.item_id}`, stock_identity: `identity-${target.item_id}`, observed_at: "2026-10-12T12:00:00+00:00" })) }); }
      if (url.endsWith("/preview")) return response({ plan_id: "p1", status: "PREVIEW", version: 1, rows: [{ item_id: "MLC222", variation_id: null, before_quantity: 4, target_quantity: 8, status: "READY" }] });
      throw new Error(`unexpected request ${url}`);
    });
    render(<ChannelInventoryPage />);
    await screen.findByText("甲");
    expect(screen.getByRole("button", { name: "预览所选 0 项" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "刷新账号目录" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/catalog")).length).toBeGreaterThanOrEqual(2));
    fireEvent.click(screen.getByLabelText(/乙/));
    fireEvent.change(screen.getByLabelText("目标渠道可售数量"), { target: { value: "8" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "合成测试" } });
    fireEvent.click(screen.getByRole("button", { name: "预览所选 1 项" }));
    await screen.findByText(/MLC222: 4 → 8 · READY/);
    const previewCall = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/preview"));
    expect(JSON.parse(String(previewCall?.[1]?.body))).toEqual({ targets: [{ item_id: "MLC222", variation_id: null, quantity: 8, expected_quantity: 4 }], reason: "合成测试" });
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/inventory/distributions"))).toBe(false);
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/publish"))).toBe(false);
  });

  it("clears old selection on account change and keeps unauthorized rows disabled", async () => {
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/accounts")) return response({ accounts: [{ channel_account_key: "a", channel: "ML", display_name: "a", status: "active" }, { channel_account_key: "b", channel: "ML", display_name: "b", status: "active" }] });
      if (url.endsWith("/catalog")) return response({ account: { channel_account_key: url.includes("/a/") ? "a" : "b", channel: "ML" }, rows: [{ row_key: url.includes("/a/") ? "a-row" : "b-row", title: "项目", external_listing_id: "MLC111", external_member_id: null }] });
      if (url.endsWith("/read")) return response({ rows: [{ item_id: "MLC111", variation_id: null, quantity: 2, can_write: url.includes("/a/"), listing_status: "active", fingerprint: "fp", stock_identity: "id", observed_at: "2026-10-12T12:00:00+00:00" }] });
      throw new Error("unexpected");
    });
    render(<ChannelInventoryPage />);
    await screen.findByText("项目");
    const checkbox = screen.getByRole("checkbox");
    expect(checkbox).toBeEnabled(); fireEvent.click(checkbox);
    fireEvent.change(screen.getByLabelText("店铺账号"), { target: { value: "b" } });
    await waitFor(() => expect(screen.getByRole("checkbox")).toBeDisabled());
    expect(screen.getByRole("checkbox")).not.toBeChecked();
  });

  it("keeps preview locked after an unknown result, even after rereading the catalog", async () => {
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/accounts")) return response({ accounts: [{ channel_account_key: "a", channel: "ML", display_name: "a", status: "active" }] });
      if (url.endsWith("/catalog")) return response({ account: { channel_account_key: "a", channel: "ML" }, rows: [{ row_key: "r", title: "项目", external_listing_id: "MLC111" }] });
      if (url.endsWith("/read")) return response({ rows: [{ item_id: "MLC111", variation_id: null, quantity: 2, can_write: true, listing_status: "active", fingerprint: "fp", stock_identity: "id", observed_at: "2026-10-12T12:00:00+00:00" }] });
      if (url.endsWith("/preview")) throw new Error("network interrupted");
      throw new Error(`unexpected request ${url}`);
    });
    render(<ChannelInventoryPage />);
    await screen.findByText("项目");
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.change(screen.getByLabelText("目标渠道可售数量"), { target: { value: "4" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "synthetic" } });
    fireEvent.click(screen.getByRole("button", { name: "预览所选 1 项" }));
    await screen.findByRole("alert");
    fireEvent.click(screen.getByRole("button", { name: "重新读取目录与远端库存" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/read")).length).toBeGreaterThan(1));
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.change(screen.getByLabelText("目标渠道可售数量"), { target: { value: "4" } });
    fireEvent.change(screen.getByLabelText("修改原因"), { target: { value: "synthetic" } });
    expect(screen.getByRole("button", { name: "预览所选 1 项" })).toBeDisabled();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/preview"))).toHaveLength(1);
  });

  it("blocks oversized read batches", async () => {
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/accounts")) return response({ accounts: [{ channel_account_key: "a", channel: "ML", display_name: "a", status: "active" }] });
      if (url.endsWith("/catalog")) return response({ account: { channel_account_key: "a", channel: "ML" }, rows: Array.from({ length: 101 }, (_, index) => ({ row_key: String(index), external_listing_id: `MLC${index + 1}` })) });
      throw new Error(`unexpected request ${url}`);
    });
    render(<ChannelInventoryPage />);
    await screen.findByRole("alert");
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/read"))).toBe(false);
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/preview"))).toBe(false);
  });

  it("rejects a catalog whose account identity does not match the selection", async () => {
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/accounts")) return response({ accounts: [{ channel_account_key: "a", channel: "ML", display_name: "a", status: "active" }] });
      if (url.endsWith("/catalog")) return response({ account: { channel_account_key: "wrong-account", channel: "ML" }, rows: [{ row_key: "r", external_listing_id: "MLC111" }] });
      throw new Error(`unexpected request ${url}`);
    });
    render(<ChannelInventoryPage />);
    await screen.findByRole("alert");
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/read"))).toBe(false);
  });
});
