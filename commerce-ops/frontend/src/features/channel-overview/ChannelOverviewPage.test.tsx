import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ChannelOverviewPage } from "./ChannelOverviewPage";

const request = vi.hoisted(() => vi.fn());
vi.mock("../../shared/api/client", () => ({ apiRequest: request }));
const accounts = [{ channel_account_key: "shop/a b", channel: "ML", display_name: "店铺甲", status: "active" }];
function mount() { return render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel"]}><Routes><Route path="/channel" element={<ChannelOverviewPage />} /><Route path="/channel/accounts/:accountKey" element={<p>账号详情</p>} /></Routes></MemoryRouter>); }

describe("ChannelOverviewPage", () => {
  beforeEach(() => request.mockReset());
  it("只读取本地目录并链接到编码后的账号路径", async () => {
    request.mockResolvedValue({ data: { accounts } }); mount();
    expect(await screen.findByRole("link", { name: "店铺甲" })).toHaveAttribute("href", "/preview/react/channel/accounts/shop%2Fa%20b");
    expect(request).toHaveBeenCalledWith("/api/v1/channel/accounts", expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(screen.getByText(/不会执行实时渠道检查/)).toBeInTheDocument();
    expect(request).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("link", { name: "店铺甲" }));
    expect(await screen.findByText("账号详情")).toBeInTheDocument();
  });
  it("显示加载、空目录和重试错误状态", async () => {
    let resolve!: (value: unknown) => void;
    request.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
    mount(); expect(screen.getByRole("status")).toBeInTheDocument(); resolve({ data: { accounts: [] } });
    expect(await screen.findByText("暂无已配置的渠道账号。")).toBeInTheDocument();
  });
  it("读取失败时允许只读重试", async () => {
    request.mockRejectedValueOnce(new Error("暂时不可用")); mount();
    expect(await screen.findByRole("alert")).toHaveTextContent("暂时不可用");
    request.mockResolvedValueOnce({ data: { accounts } }); fireEvent.click(screen.getByRole("button", { name: "重试" }));
    await waitFor(() => expect(screen.getByRole("link", { name: "店铺甲" })).toBeInTheDocument());
  });
});
