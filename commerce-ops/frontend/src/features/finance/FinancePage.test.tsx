import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { FinancePage } from "./FinancePage";

const overview = { period: "2026-12", mode: "month", currency: "CLP", status: "ready", last_synced_at: null, basis_label: "平台账单金额", totals: { income: "1000", expenses: "400", surplus: "600", margin_pct: 60, known_income: "1000", known_expenses: "400" }, income: [{ key: "gross", label: "销售收入", amount: "1000", known_amount: "1000", share_pct: 100 }], expenses: [{ key: "shipping", label: "运费", amount: "400", known_amount: "400", share_pct: 100 }], months: [], quality: { order_count: 1, issues: [] }, cancel_loss: "0" };
const entry = { entry_id: "e1", account_key: "a1", order_id: "o1", product_title: "商品 A", status: "paid", occurred_at: "2026-12-01", amount: "400", contribution: "600", category: "shipping", description: "订单费用" };
const detail = { order_id: "o1", account_key: "a1", occurred_at: "2026-12-01", status: "paid", items: [{ product_key: "p1", internal_sku: "sku1", title: "商品 A", quantity: 1, units_per_sale: 1, cost_amount: "200" }], income: [{ key: "gross", label: "商品销售额", amount: "1000", known_amount: "1000", share_pct: null }], expenses: [{ key: "shipping", label: "运费", amount: "400", known_amount: "400", share_pct: null }], contribution: "600", evidence: [{ label: "平台账单", reference: "bill-1", amount: "400" }], issues: [] };

function mockApi(failEntries = false, unknownExpenses = false) {
  const requests: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), window.location.origin); requests.push(url.pathname + url.search);
    let data: unknown = null;
    if (url.pathname.endsWith("/accounts")) data = [{ account_key: "a1", display_name: "店铺一", channel: "mercado_libre", can_sync: true }];
    else if (url.pathname.endsWith("/overview")) data = unknownExpenses ? { ...overview, totals: { ...overview.totals, expenses: null }, expenses: [{ ...overview.expenses[0]!, amount: null, known_amount: "400" }] } : overview;
    else if (url.pathname.endsWith("/sync/latest")) data = null;
    else if (url.pathname.endsWith("/entries")) data = { items: [entry], total: 30, page: Number(url.searchParams.get("page")), page_size: 25 };
    else if (url.pathname.endsWith("/orders/o1")) data = detail;
    if (failEntries && url.pathname.endsWith("/entries")) return new Response(JSON.stringify({ error: { code: "internal_error" } }), { status: 500, headers: { "content-type": "application/json" } });
    return new Response(JSON.stringify({ data }), { status: 200, headers: { "content-type": "application/json" } });
  }));
  return requests;
}

afterEach(() => { vi.unstubAllGlobals(); document.head.innerHTML = ""; });

describe("FinancePage", () => {
  it("does not query entries for overview metrics; loads category ledger and full order detail", async () => {
    document.head.innerHTML = '<meta name="app-role" content="admin">';
    const requests = mockApi();
    render(<MemoryRouter><FinancePage /></MemoryRouter>);
    await screen.findByText("经营盈余");
    expect(requests.some((request) => request.includes("/entries"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: /总支出/ }));
    await screen.findByText("支出分类");
    expect(requests.some((request) => request.includes("/entries"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: /运费/ }));
    await screen.findByText(/30 笔/);
    expect(requests.some((request) => request.includes("category=shipping"))).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: /o1/ }));
    expect(await screen.findByRole("article", { name: "订单完整账目" })).toBeInTheDocument();
    fireEvent.click(screen.getByText("来源证据"));
    expect(await screen.findByText(/bill-1/)).toBeInTheDocument();
  });

  it("keeps unknown values visible and blocks viewer data access", async () => {
    document.head.innerHTML = '<meta name="app-role" content="viewer">';
    const requests = mockApi();
    render(<MemoryRouter><FinancePage /></MemoryRouter>);
    expect(await screen.findByText("当前账号不能访问财务页面。" )).toBeInTheDocument();
    await waitFor(() => expect(requests).toHaveLength(0));
  });

  it("lets surplus drill into its income/expense equation and reports entry failures", async () => {
    document.head.innerHTML = '<meta name="app-role" content="admin">';
    mockApi(true);
    render(<MemoryRouter><FinancePage /></MemoryRouter>);
    await screen.findByText("经营盈余");
    fireEvent.click(screen.getByRole("button", { name: /经营盈余/ }));
    expect(screen.getByRole("region", { name: "盈余核对" })).toHaveTextContent("总收入");
    fireEvent.click(screen.getByRole("region", { name: "财务汇总" }).querySelectorAll("button")[1]!);
    fireEvent.click(screen.getByRole("button", { name: /运费/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("服务暂时无法完成请求");
  });

  it("shows confirmed expense subtotal without treating the total as zero", async () => {
    document.head.innerHTML = '<meta name="app-role" content="admin">';
    mockApi(false, true);
    render(<MemoryRouter><FinancePage /></MemoryRouter>);
    expect(await screen.findByText("已确认 $400（总额未知）")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /总支出/ })).toHaveTextContent("已确认 $400");
  });
});
