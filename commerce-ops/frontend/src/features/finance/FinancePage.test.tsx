import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { FinancePage } from "./FinancePage";

const overview = { period: "2026-12", mode: "month", currency: "CLP", status: "ready", last_synced_at: null, basis_label: "平台账单金额", totals: { income: "1000", expenses: "400", surplus: "600", margin_pct: 60, known_income: "1000", known_expenses: "400" }, income: [{ key: "gross", label: "销售收入", amount: "1000", known_amount: "1000", share_pct: 100 }], expenses: [{ key: "shipping", label: "运费", amount: "400", known_amount: "400", share_pct: 100 }], months: [], quality: { order_count: 1, issues: [] }, cancel_loss: "0", billing_periods: [{ account_key: "a1", month: "2026-12", document_type: "BILL", date_from: "2026-11-30", date_to: "2026-12-29", key: "2026-12-01" }, { account_key: "a1", month: "2026-12", document_type: "CREDIT_NOTE", date_from: null, date_to: null, key: "2026-12-01" }] };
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
    await screen.findByText("账期参考差额");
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

  it("shows BILL and credit note periods and clarifies the refund basis", async () => {
    document.head.innerHTML = '<meta name="app-role" content="admin">';
    mockApi();
    render(<MemoryRouter><FinancePage /></MemoryRouter>);
    await screen.findByText("账期参考差额");
    const basis = screen.getByText("计算口径").closest("details")!;
    fireEvent.click(screen.getByText("计算口径"));
    expect(basis).toHaveTextContent("2026-11-30 – 2026-12-29");
    expect(basis).toHaveTextContent("贷项通知单（CREDIT_NOTE）");
    expect(basis).toHaveTextContent("未知");
    expect(basis).toHaveTextContent("截至同步时订单累计退款");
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
    await screen.findByText("账期参考差额");
    fireEvent.click(screen.getByRole("button", { name: /账期参考差额/ }));
    expect(screen.getByRole("region", { name: "账期参考核对" })).toHaveTextContent("总收入");
    fireEvent.click(screen.getByRole("region", { name: "财务汇总" }).querySelectorAll("button")[1]!);
    fireEvent.click(screen.getByRole("button", { name: /运费/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("服务暂时无法完成请求");
  });

  it("shows confirmed expense subtotal without treating the total as zero", async () => {
    document.head.innerHTML = '<meta name="app-role" content="admin">';
    mockApi(false, true);
    render(<MemoryRouter><FinancePage /></MemoryRouter>);
    expect(await screen.findByText(/已确认 CLP\s*400（总额未知）/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /总支出/ })).toHaveTextContent(/已确认 CLP\s*400/);
  });
});

it("discards an order response after the user changes the selected metric", async () => {
  document.head.innerHTML = '<meta name="app-role" content="admin">';
  mockApi();
  const normalFetch = globalThis.fetch;
  let finishDetail: ((value: Response) => void) | undefined;
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).includes("/orders/o1")) return new Promise<Response>((resolve) => { finishDetail = resolve; });
    return normalFetch(input, init);
  }));
  render(<MemoryRouter><FinancePage /></MemoryRouter>);
  await screen.findByText("账期参考差额");
  fireEvent.click(screen.getByRole("button", { name: /运费/ }));
  await screen.findByText(/30 笔/);
  fireEvent.click(screen.getByRole("button", { name: /o1/ }));
  await screen.findByText("正在读取订单账目…");
  fireEvent.click(screen.getByRole("button", { name: /总收入/ }));
  await act(async () => {
    finishDetail!(new Response(JSON.stringify({ data: detail }), { headers: { "content-type": "application/json" } }));
  });
  expect(screen.queryByRole("article", { name: "订单完整账目" })).not.toBeInTheDocument();
  expect(screen.queryByText("正在读取订单账目…")).not.toBeInTheDocument();
});

it("keeps the latest month when an older overview arrives late", async () => {
  document.head.innerHTML = '<meta name="app-role" content="admin">';
  let finishOld: ((value: Response) => void) | undefined;
  const response = (data: unknown) => new Response(JSON.stringify({ data }), { headers: { "content-type": "application/json" } });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith("/accounts")) return response([{ account_key: "a1", display_name: "店铺一", channel: "mercado_libre", can_sync: true }]);
    if (url.pathname.endsWith("/overview")) {
      const period = url.searchParams.get("period");
      if (period === "2026-11") return new Promise<Response>((resolve) => { finishOld = resolve; });
      return response({ ...overview, period, totals: { ...overview.totals, income: period === "2026-10" ? "7777" : "1000" } });
    }
    return response(null);
  }));
  render(<MemoryRouter><FinancePage /></MemoryRouter>);
  await screen.findByText("账期参考差额");
  fireEvent.change(screen.getByLabelText("选择月份"), { target: { value: "2026-11" } });
  await waitFor(() => expect(finishOld).toBeDefined());
  fireEvent.change(screen.getByLabelText("选择月份"), { target: { value: "2026-10" } });
  await screen.findByText(/CLP\s*7\.777/);
  await act(async () => { finishOld!(response({ ...overview, period: "2026-11", totals: { ...overview.totals, income: "8888" } })); });
  expect(screen.getByRole("button", { name: /总收入/ })).toHaveTextContent(/7\.777/);
  expect(screen.queryByText(/8\.888/)).not.toBeInTheDocument();
});

it("keeps a failed sync submission single and offers a read-only status check", async () => {
  document.head.innerHTML = '<meta name="app-role" content="admin"><meta name="csrf-token" content="synthetic-csrf">';
  mockApi();
  const normalFetch = globalThis.fetch;
  const posts: RequestInit[] = [];
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") { posts.push(init); return Promise.reject(new TypeError("synthetic disconnect")); }
    return normalFetch(input, init);
  }));
  render(<MemoryRouter><FinancePage /></MemoryRouter>);
  await screen.findByText("账期参考差额");
  fireEvent.click(screen.getByRole("button", { name: "手动同步" }));
  await screen.findByRole("button", { name: "核对同步状态" });
  expect(screen.getByRole("button", { name: "手动同步" })).toBeDisabled();
  expect(posts).toHaveLength(1);
  const body = JSON.parse(String(posts[0]!.body)) as { idempotency_key: string };
  expect(new Headers(posts[0]!.headers).get("Idempotency-Key")).toBe(body.idempotency_key);
  fireEvent.click(screen.getByRole("button", { name: "核对同步状态" }));
  await screen.findByText(/没有找到此筛选条件的同步任务/);
  expect(posts).toHaveLength(1);
});

it("release progress filters local orders and opens their ledger", async () => {
  document.head.innerHTML = '<meta name="app-role" content="admin">';
  const requests = mockApi();
  const original = globalThis.fetch;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), window.location.origin);
    if (url.pathname.endsWith("/overview")) return new Response(JSON.stringify({ data: { ...overview, release_progress: { total: 3, released: 1, pending: 1, partial: 1, not_applicable: 0, unknown: 1, percent: 100/3, checked_at: "2026-12-07T00:00:00Z" } } }), { headers: {"content-type":"application/json"} });
    if (url.pathname.endsWith("/orders")) {
      requests.push(url.search);
      return new Response(JSON.stringify({ data: {items: [{order_id:"o1",account_key:"a1",occurred_at:null,product_title:"部分到账商品",status:"paid",release_status:"partial",release_checked_at:null,gross_amount:"1000",refund_amount:"0",cost_amount:"200",contribution:null}],total:1,page:1,page_size:25}}), { headers: {"content-type":"application/json"} });
    }
    return original(input, init);
  }));
  render(<MemoryRouter><FinancePage /></MemoryRouter>);
  expect(await screen.findByRole("progressbar")).toHaveAttribute("value", "1");
  fireEvent.click(screen.getByRole("button", {name:"待释放 1"}));
  fireEvent.click(await screen.findByRole("button", {name:/部分到账商品/}));
  expect(await screen.findByRole("article", {name:"订单完整账目"})).toBeInTheDocument();
  expect(requests.some(url => url.includes("release_status=pending"))).toBe(true);
  expect(requests.some(url => url.includes("/sync") && !url.includes("latest"))).toBe(false);
});

it("distinguishes released contribution from pending cash and reuses local orders",async()=>{
  vi.useFakeTimers({toFake:["Date"]});
  vi.setSystemTime(new Date("2026-12-20T12:00:00Z"));
  let requests=0;
  const business={verified:1,sales:"900",cash:"700",cost:"100",contribution:"600",days:[]};
  const rows=[true,false].map((verified,i)=>({...entry,order_id:"ord"+i,verified,cash_net:"700",gross_amount:"900",cost_amount:"100",refund_amount:"0",release_status:verified?"released":"pending",release_checked_at:null,lines:[{product_key:"example",internal_sku:"sku",quantity:1,units_per_sale:1,cost_state:"known",original_cost_amount:"100"}]}));
  vi.stubGlobal("fetch",vi.fn(async(input:RequestInfo|URL)=>{
    const path=new URL(String(input),window.location.origin).pathname;
    if(path.endsWith("/orders"))requests++;
    const data=path.endsWith("/accounts")?[]:path.endsWith("/overview")?{...overview,business,quality:{order_count:2,issues:[]}}:path.endsWith("/orders")?{items:rows,total:2,page:1,page_size:200}:null;
    return Response.json({data});
  }));
  render(<MemoryRouter><FinancePage/></MemoryRouter>);
  fireEvent.click(await screen.findByRole("button",{name:"商品利润"}));
  expect(await screen.findByText("600")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button",{name:"待核对 1"}));
  fireEvent.click(await screen.findByRole("button",{name:"sku"}));
  expect(screen.getByText(/ord1/)).toBeInTheDocument();
  expect(screen.queryByText(/ord0/)).toBeNull();
  expect(requests).toBe(1);
  vi.useRealTimers();
});

it("商品利润显示广告含税估算，并按刊登查到每日消耗", async () => {
  vi.useFakeTimers({toFake:["Date"]});
  vi.setSystemTime(new Date("2026-12-20T12:00:00Z"));
  try {
    const amounts={gross:"900",refunds:"0",commission:"125",shipping:"75",tax:"0",financing:"0",adjustment:"0",cash:"700",cost:"100"};
    const business={verified:1,sales:"900",cash:"700",cost:"100",contribution:"600",days:[]};
    const one={...amounts,account:"a1",id:"o1",month:"2026-12",fee_source:"pack",verified:true,exposure:"0"};
    const product={...amounts,product:"example",verified:1,pending:0,ads:"100",operating:"481",modeled_ads:"119",contribution:"600",orders:[one],spend:[{day:"2026-12-01",account:"a1",item:"MLC000",amount:"100",reviewed:true}]};
    const month={account:"a1",month:"2026-12",orders:1,verified:1,uncarded:[{item:"MLC111",amount:"50"}],natural:{days:31,aligned:31,observed:31,items:"150",campaigns:"150",gaps:[]},bill:null,start:null,end:null,delta:null,modeled:null,model_delta:null,unmatched:"0",excluded:"0",billed:null,invoice_iva:null,low:"481",high:"481",tax_missing:0,fee_missing:0,cash:"700",cost:"100",exposure:"0"};
    vi.stubGlobal("fetch",vi.fn(async(input:RequestInfo|URL)=>{
      const path=new URL(String(input),window.location.origin).pathname;
      const data=path.endsWith("/accounts")?[]:path.endsWith("/overview")?{...overview,business,quality:{order_count:1,issues:[]}}:path.endsWith("/product-profit")?{months:[month],products:[product],ads_allowed:true,missing:[],complete:true}:null;
      return Response.json({data});
    }));
    render(<MemoryRouter><FinancePage/></MemoryRouter>);
    fireEvent.click(await screen.findByRole("button",{name:"商品利润"}));
    fireEvent.click(await screen.findByRole("button",{name:"example"}));
    expect(screen.getByText(/含 IVA 估算 119/)).toBeInTheDocument();
    fireEvent.click(screen.getByText(/按刊登查看每日广告费/));
    expect(screen.getByText("合单核对")).toBeVisible();
    expect(screen.getByText("MLC000 · 人工确认")).toBeVisible();
    fireEvent.click(screen.getByText(/查看月度账单差异/));
    fireEvent.click(screen.getByText(/商品库尚未建卡/));
    expect(screen.getByText("MLC111 · 50 CLP")).toBeVisible();
  } finally {vi.useRealTimers()}
});
