import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ChannelAccountTasksPage } from "./ChannelAccountTasksPage";
const fetchMock = vi.fn(); vi.stubGlobal("fetch", fetchMock);
const sub = (id: string, status: string) => ({ submission_id: id, plan_id: `plan-${id}`, channel_account_key: "ml-one", operation: "publish", listing_key: id, status, payload: { payload_schema_version: "v1" }, attempt_count: 2, latest_attempt: { sequence: 2, kind: "publish", outcome: "succeeded", started_at: "2026-10-01", finished_at: "2026-10-02" } });
const payload = (ids: Array<[string, string]>) => ({ data: { account: { channel_account_key: "ml-one", display_name: "Tienda Uno" }, plans: ids.map(([id]) => ({ plan_id: `plan-${id}`, channel_account_key: "ml-one", content: { title: `Plan ${id}` } })), submissions: ids.map(([id, status]) => sub(id, status)), jobs: ids.map(([id]) => ({ job_id: `job-${id}`, submission_id: id, status: "succeeded" })) } });
const response = (ids: Array<[string, string]>) => new Response(JSON.stringify(payload(ids)), { status: 200, headers: { "Content-Type": "application/json" } });
const mount = () => render(<MemoryRouter><ChannelAccountTasksPage channelAccountKey="ml-one" /></MemoryRouter>);
beforeEach(() => { fetchMock.mockReset(); fetchMock.mockResolvedValue(response([["done", "succeeded"], ["todo", "queued"], ["bad", "failed"], ["mystery", "unknown"], ["confirmed", "confirmed"]])); });
describe("ChannelAccountTasksPage", () => {
 it("links only account-owned real listings and keeps React and legacy route roots distinct", async () => {
   const body = { ...payload([["done", "succeeded"], ["unpublished", "failed"]]).data, listings: [
     { channel_account_key: "ml-one", listing_key: "done", external_listing_id: "MLC123", product_key: "product-1", status: "active" },
     { channel_account_key: "ml-one", listing_key: "unpublished", external_listing_id: null },
     { channel_account_key: "another-account", listing_key: "foreign", external_listing_id: "MLC999" },
   ] };
   fetchMock.mockResolvedValue(new Response(JSON.stringify({ data: body }), { status: 200, headers: { "Content-Type": "application/json" } }));
   render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel/accounts/ml-one"]}><ChannelAccountTasksPage channelAccountKey="ml-one" /></MemoryRouter>);
   const section = await screen.findByRole("region", { name: "账号 Listing" });
   expect(within(section).getByRole("link", { name: "打开 Listing 详情 MLC123" })).toHaveAttribute("href", "/channel/listings/ml-one/done");
   expect(screen.getByRole("link", { name: "返回渠道总览" })).toHaveAttribute("href", "/preview/react/channel");
   expect(within(screen.getByRole("article", { name: "提交 done" })).getByRole("link", { name: /打开计划/ })).toHaveAttribute("href", "/preview/react/channel/plans/plan-done");
   expect(within(screen.getByRole("article", { name: "提交 done" })).getByRole("link", { name: /Listing/ })).toHaveAttribute("href", "/channel/listings/ml-one/done");
   expect(within(screen.getByRole("article", { name: "提交 unpublished" })).queryByRole("link", { name: /Listing/ })).not.toBeInTheDocument();
   expect(screen.queryByText(/MLC999/)).not.toBeInTheDocument();
   expect(fetchMock).toHaveBeenCalledTimes(1);
   expect(new URL(String(fetchMock.mock.calls[0]?.[0])).pathname).toBe("/api/v1/channel/accounts/ml-one");
   expect(fetchMock.mock.calls[0]?.[1]?.method ?? "GET").toBe("GET");
 });
 it("reads the flat account response, displays identity, and filters locally", async () => { mount(); expect(await screen.findByText(/店铺：Tienda Uno/)).toBeTruthy(); expect(screen.getByText("ml-one", { selector: "code" })).toBeTruthy(); expect(screen.getByRole("heading", { name: "done" })).toBeTruthy(); expect(screen.getByRole("heading", { name: "confirmed" })).toBeTruthy(); fireEvent.click(screen.getByRole("button", { name: "待处理" })); expect(screen.queryByRole("heading", { name: "done" })).toBeNull(); expect(screen.queryByRole("heading", { name: "confirmed" })).toBeNull(); expect(screen.getByRole("heading", { name: "bad" })).toBeTruthy(); expect(screen.getByRole("heading", { name: "mystery" })).toBeTruthy(); fireEvent.click(screen.getByRole("button", { name: "全部" })); expect(screen.getByRole("heading", { name: "done" })).toBeTruthy(); expect(fetchMock).toHaveBeenCalledTimes(1); });
 it("refreshes successfully and keeps prior rows with safe error text on failure", async () => { mount(); await screen.findByRole("heading", { name: "done" }); fetchMock.mockResolvedValueOnce(response([["new", "queued"]])); fireEvent.click(screen.getByRole("button", { name: "刷新账号任务" })); expect(await screen.findByRole("heading", { name: "new" })).toBeTruthy(); fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ error: { code: "internal_error" } }), { status: 500, headers: { "Content-Type": "application/json" } })); fireEvent.click(screen.getByRole("button", { name: "刷新账号任务" })); expect(await screen.findByRole("alert")).toHaveTextContent("服务暂时无法完成请求，请稍后核对状态。"); expect(screen.getByRole("heading", { name: "new" })).toBeTruthy(); });
 it("shows latest attempt and associated job and links to exact plan under router basename", async () => { mount(); await screen.findByRole("heading", { name: "done" }); const article = screen.getByRole("article", { name: "提交 done" }); expect(within(article).getByRole("link", { name: /plan-done/ })).toHaveAttribute("href", "/channel/plans/plan-done"); fireEvent.click(within(article).getByText("查看最近尝试与关联 Job")); expect(within(article).getByText(/总尝试次数：2/)).toBeTruthy(); expect(within(article).getByText(/job-done/)).toBeTruthy(); expect(within(article).getByText(/接口未提供完整 attempts 历史/)).toBeTruthy(); });
});
