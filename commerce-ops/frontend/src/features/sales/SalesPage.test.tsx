import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { SalesPage } from "./SalesPage";

function legacyRouteUrl(input: RequestInfo | URL) {
  const url = new URL(String(input), window.location.origin);
  if (url.pathname === "/api/v1/sales/workbench") {
    const view = url.searchParams.get("view");
    url.pathname = `/api/v1/sales/${view === "shipments" ? "shipments" : view === "aftersales" ? "aftersales" : "orders"}`;
  }
  return url;
}
function json(data: unknown, status = 200) { return new Response(JSON.stringify({ data }), { status, headers: { "Content-Type": "application/json" } }); }
const account = { channel_account_key: "synthetic-shop", display_name: "合成销售账号", channel: "mercado_libre", coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" }, facets: {} };
const shipment = { account_key: "synthetic-shop", shipment_id: "ship-1", order_ids: ["order-1"], orders: [{ order_id: "order-1", date_created: "2026-10-20T09:00:00Z" }], status: "ready_to_ship", substatus: "ready_to_print", mode: "me2", logistics_stage: "awaiting_shipment", logistic_type: "drop_off", expected_dispatch_date: "2026-10-21T10:00:00Z", item_rows: [{ item_id: "item-1", title: "合成商品", seller_sku: "SKU-SYN", quantity: 1, picture_url: "https://images.example.invalid/synthetic.jpg" }] };
const order = { account_key: "synthetic-shop", order_id: "order-1", pack_id: "pack-1", status: "paid", date_created: "2026-10-20T09:00:00Z", total_amount: 1200, currency_id: "CLP", item_rows: [{ item_id: "item-1", title: "合成商品", quantity: 1 }] };
const aftersales = { account_key: "synthetic-shop", claim_id: "case-1", type: "claim", stage: "open", status: "pending", title: "合成退款核对", date_created: "2026-10-20T09:00:00Z", needs_attention: true, orders: [{ order_id: "order-1", item_rows: [{ item_id: "item-1", title: "合成商品", quantity: 2 }] }], returns: [{ return_id: "return-1", status: "opened", status_money: "retained", orders: [{ order_id: "order-1", item_id: "item-1", return_quantity: 1, total_quantity: 2, context_type: "partial" }], shipments: [{ id: "return-ship-1", status: "in_transit" }] }] };

describe("SalesPage", () => {
  it("uses the static Paris product image instead of the browser-incompatible resizer", async () => {
    const original = shipment.item_rows[0]!.picture_url;
    shipment.item_rows[0]!.picture_url = "https://cl-cenco-pim-resizer.ecomm.cencosud.com/unsafe/adaptive-fit-in/792x1068/prd-cl/product-medias/synthetic/photo.png";
    try {
      render(<SalesPage />);
      const button = await screen.findByRole("button", { name: "查看合成商品图片" });
      expect(button.querySelector("img")).toHaveAttribute("src", "https://cl-cenco-pim-static.ecomm.cencosud.com/prd-cl/product-medias/synthetic/photo.png");
      fireEvent.click(button);
      expect(screen.getByRole("dialog").querySelector("img")).toHaveAttribute("src", "https://cl-cenco-pim-static.ecomm.cencosud.com/prd-cl/product-medias/synthetic/photo.png");
    } finally { shipment.item_rows[0]!.picture_url = original; }
  });
  it("shows Paris dispatch calendar date without inventing a deadline or timezone shift", async () => {
    const row = shipment as typeof shipment & { channel?: string; dispatch_date?: string };
    row.channel = "paris"; row.dispatch_date = "2026-12-01";
    try {
      render(<SalesPage />);
      expect(await screen.findByText("预计交寄：2026-12-01")).toBeVisible();
      expect(screen.queryByText(/交寄截止：/)).not.toBeInTheDocument();
    } finally { delete row.channel; delete row.dispatch_date; }
  });
  it("downloads a shipment from all stores using its owning account", async () => {
    window.history.replaceState({}, "", "/sales");
    render(<SalesPage/>);
    fireEvent.click(await screen.findByRole("button", { name: "下载此包裹面单" }));
    fireEvent.click(screen.getByRole("button", { name: "明确确认并下载面单" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "确认下载运单" })).toBeNull());
    const request = fetchMock.mock.calls.find(([input]) => String(input).includes("/api/v1/sales/labels"));
    expect(JSON.parse(String(request?.[1]?.body))).toEqual({ account_key: "synthetic-shop", shipment_ids: ["ship-1"] });
  });
  it("locks Paris retry when the real error envelope reports an unknown POST result", async () => {
    const previousChannel = (shipment as typeof shipment & { channel?: string }).channel; const previousStatus = shipment.status;
    const row = shipment as typeof shipment & { channel?: string; suborder_number?: string };
    row.channel = "paris"; row.status = "needs_action"; row.suborder_number = "sub-1";
    const parisAccount = account as { channel: string };
    const oldAccountChannel = parisAccount.channel; parisAccount.channel = "paris";
    const original = fetchMock.getMockImplementation() as (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
    let calls = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("/api/v1/sales/workbench/labels/paris")) {
        calls++;
        return new Response(JSON.stringify({ error: { details: { reason: "label_download_unknown" } } }), { status: 409, headers: { "Content-Type": "application/json" } });
      }
      return original(input, init);
    });
    try {
      render(<SalesPage/>);
      fireEvent.click(await screen.findByRole("button", { name: "下载此包裹面单" }));
      fireEvent.click(screen.getByRole("button", { name: "明确确认并下载面单" }));
      await screen.findAllByText(/请求结果未知/);
      expect(screen.getByRole("button", { name: "明确确认并下载面单" })).toBeDisabled();
      expect(calls).toBe(1);
      fireEvent.click(screen.getByRole("button", { name: "取消" }));
      fireEvent.click(screen.getByRole("button", { name: "下载此包裹面单" }));
      expect(screen.getByRole("button", { name: "明确确认并下载面单" })).toBeDisabled();
      expect(calls).toBe(1);
    } finally {
      if (previousChannel === undefined) delete (shipment as typeof shipment & { channel?: string }).channel; else row.channel = previousChannel;
      row.status = previousStatus; delete row.suborder_number; parisAccount.channel = oldAccountChannel;
    }
  });

  it("keeps same shipment ids scoped to their stores and retries only the failed store", async () => {
    window.history.replaceState({}, "", "/sales");
    const original = fetchMock.getMockImplementation() as (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
    const requests: Array<{ account_key: string; shipment_ids: string[] }> = [];
    let fail = true;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/shipments") return json({ items: [shipment, { ...shipment, account_key: "shop-two" }], total: 2, page: 1, page_size: 50, coverage: {} });
      if (url.pathname === "/api/v1/sales/labels") {
        const body = JSON.parse(String(init?.body)); requests.push(body);
        if (body.account_key === "shop-two" && fail) return json({}, 503);
        return new Response("%PDF-synthetic");
      }
      return original(input, init);
    });
    render(<SalesPage/>);
    await screen.findAllByRole("checkbox", { name: "选择运单" });
    for (const checkbox of screen.getAllByRole("checkbox", { name: "选择运单" })) fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole("button", { name: /下载已选择运单/ }));
    fireEvent.click(screen.getByRole("button", { name: "明确确认并下载面单" }));
    await screen.findByRole("alert");
    expect(requests.map((r) => r.account_key)).toEqual(["synthetic-shop", "shop-two"]);
    expect(requests.every((r) => r.shipment_ids.join() === "ship-1")).toBe(true);
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "明确确认并下载面单" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "确认下载运单" })).toBeNull());
    expect(requests.map((r) => r.account_key)).toEqual(["synthetic-shop", "shop-two", "shop-two"]);
  });
  it("keeps scheduled ML shipments visible but does not enable their labels", async () => {
    const original = fetchMock.getMockImplementation() as (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (legacyRouteUrl(input).pathname === "/api/v1/sales/shipments") return json({ items: [{ ...shipment, status: "pending", substatus: "buffered", logistics_stage: "scheduled", channel: "mercado_libre" }], total: 1, page: 1, page_size: 50, coverage: {} });
      return original(input, init);
    });
    render(<SalesPage/>);
    expect(await screen.findByText("等待平台开放发货", { exact: true })).toBeVisible();
    expect(screen.getByRole("button", { name: "下载此包裹面单" })).toBeDisabled();
    expect(screen.getByText(/等待平台开放发货后可下载面单/)).toBeVisible();
  });
  let fetchMock: ReturnType<typeof vi.fn>;
  let roleMeta: HTMLMetaElement;
  beforeEach(() => {
    window.history.replaceState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop");
    roleMeta = document.createElement("meta"); roleMeta.name = "app-role"; roleMeta.content = "editor"; document.head.append(roleMeta);
    fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") { const items = [shipment]; return json({ items, total: 1, page: Number(url.searchParams.get("page") || 1), page_size: Number(url.searchParams.get("page_size") || 50), coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" }, summary: { pending_orders: 1, platform_counts: { mercado_libre: 1, paris: 0 }, overdue_orders: 0, due_soon_orders: 0, unknown_orders: 0 } }); }
      if (url.pathname === "/api/v1/sales/orders") return json({ items: [order], total: 1, page: 1, page_size: 50, coverage: { status: "complete" } });
      if (url.pathname === "/api/v1/sales/aftersales") return json({ items: [aftersales], total: 1, page: 1, page_size: 50, coverage: { status: "complete" } });
      if (url.pathname === "/api/v1/sales/workbench/orders/order-1") return json({ order: { ...order, timeline: [{ status: "paid", date_created: "2026-10-20T09:00:00Z" }] }, shipment: { ...shipment, history: [{ status: "ready_to_ship", substatus: "ready_to_print" }, { status: "mystery_status", substatus: "mystery_status" }, { status: "paid", substatus: "paid" }] }, pictures: [] });
      if (url.pathname === "/api/v1/sales/export") return new Response("order_id\r\norder-1\r\n", { headers: { "Content-Type": "text/csv" } });
      if (url.pathname === "/api/v1/sales/labels" && init?.method === "POST") return new Response("%PDF-synthetic", { headers: { "Content-Type": "application/pdf" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:synthetic");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  });
  afterEach(() => { roleMeta.remove(); vi.restoreAllMocks(); });

  it("starts with all authorized shops and the pending bucket without needs_attention", async () => {
    window.history.replaceState({}, "", "/preview/react/sales");
    render(<SalesPage/>);
    await screen.findByText("合成商品");
    const request = fetchMock.mock.calls.map(([input]) => new URL(String(input), window.location.origin)).find((url) => url.pathname === "/api/v1/sales/workbench");
    expect(request?.searchParams.get("view")).toBe("shipments");
    expect(request?.searchParams.get("bucket")).toBe("pending");
    expect(request?.searchParams.has("account_key")).toBe(false);
    expect(request?.searchParams.has("needs_attention")).toBe(false);
  });

  it("keeps pending, unknown, awaiting-shipment and total-order counts distinct", async () => {
    window.history.replaceState({}, "", "/preview/react/sales?view=pending");
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([{ ...account, channel: "mercado_libre" }]);
      if (url.pathname === "/api/v1/sales/workbench") {
        const isShipments = url.searchParams.get("view") === "shipments";
        return json({ items: [], total: isShipments ? 3 : 10, page: 1, page_size: 50, coverage: [{ channel_account_key: "synthetic-shop", channel: "mercado_libre", coverage: { status: "complete" } }], summary: { pending_orders: 2, platform_counts: { mercado_libre: 2, paris: 0 }, overdue_orders: 0, due_soon_orders: 0, unknown_orders: 1 } });
      }
      throw new Error(`unexpected request ${url.pathname}`);
    });
    render(<SalesPage/>);
    await screen.findByText("待处理 2 单");
    expect(screen.getByText("状态待核对 1")).toBeTruthy();
    const buckets = screen.getByRole("group", { name: "发货进度" });
    expect(within(buckets).getByRole("button", { name: "待处理2" })).toBeTruthy();
    expect(within(buckets).getByRole("button", { name: "待发货" }).textContent).not.toContain("2");
    fireEvent.click(screen.getByRole("tab", { name: "全部订单" }));
    await waitFor(() => expect(screen.getByLabelText("当前订单查询结果数量").textContent).toBe("10"));
  });

  it("restores the Paris channel from the URL and removes it when switching back to all platforms", async () => {
    window.history.replaceState({}, "", "/preview/react/sales");
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([{ ...account, channel: "mercado_libre" }, { channel_account_key: "paris-shop", display_name: "Paris 合成店铺", channel: "paris" }]);
      if (url.pathname === "/api/v1/sales/workbench") return json({ items: [], total: 0, page: 1, page_size: 50, coverage: [{ channel_account_key: "synthetic-shop", channel: "mercado_libre", coverage: { status: "complete" } }, { channel_account_key: "paris-shop", channel: "paris", coverage: { status: "complete" } }], summary: { pending_orders: 0, platform_counts: { mercado_libre: 0, paris: 0 }, overdue_orders: 0, due_soon_orders: 0, unknown_orders: 0 } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    const first = render(<SalesPage/>);
    await screen.findByText("没有符合条件的结果");
    fireEvent.change(screen.getByRole("combobox", { name: "平台" }), { target: { value: "paris" } });
    await waitFor(() => expect(window.location.search).toContain("channel=paris"));
    first.unmount();
    render(<SalesPage/>);
    await screen.findByText("没有符合条件的结果");
    expect(screen.getByRole("combobox", { name: "平台" })).toHaveValue("paris");
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("channel=paris"))).toBe(true);
    fireEvent.change(screen.getByRole("combobox", { name: "平台" }), { target: { value: "" } });
    await waitFor(() => expect(new URL(window.location.href).searchParams.has("channel")).toBe(false));
  });

  it("renders mixed channel rows and per-account coverage from the workbench response", async () => {
    window.history.replaceState({}, "", "/preview/react/sales");
    const parisShipment = { ...shipment, account_key: "paris-shop", channel: "paris", row_key: "paris:paris-shop:ship-1", shipment_id: "ship-1", item_rows: [{ item_id: "paris-item", title: "Paris 合成商品", quantity: 1 }] };
    const mlShipment = { ...shipment, channel: "mercado_libre", row_key: "ml:synthetic-shop:ship-1", item_rows: [{ item_id: "ml-item", title: "ML 合成商品", quantity: 1 }] };
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([{ ...account, channel: "mercado_libre" }, { channel_account_key: "paris-shop", display_name: "Paris 合成店铺", channel: "paris" }]);
      if (url.pathname === "/api/v1/sales/workbench") return json({ items: [mlShipment, parisShipment], total: 2, page: 1, page_size: 50, coverage: [{ channel_account_key: "synthetic-shop", channel: "mercado_libre", display_name: "合成销售账号", coverage: { status: "complete", last_success_at: "2026-11-30T10:00:00Z" } }, { channel_account_key: "paris-shop", channel: "paris", display_name: "Paris 合成店铺", coverage: { status: "partial", last_success_at: "2026-11-30T09:00:00Z" } }], summary: { pending_orders: 2, platform_counts: { mercado_libre: 1, paris: 1 }, overdue_orders: 0, due_soon_orders: 0, unknown_orders: 1 } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    render(<SalesPage/>);
    expect(await screen.findByText("ML 合成商品")).toBeTruthy();
    expect(screen.getByText("Paris 合成商品")).toBeTruthy();
    expect(screen.getByText(/1 家店铺待核实/)).toBeTruthy();
    const labelButtons = screen.getAllByRole("button", { name: "下载此包裹面单" });
    expect(labelButtons[0]).toBeEnabled();
    expect(labelButtons[1]).toBeDisabled();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/v1/sales/labels"))).toBe(false);
  });

  it.each([
    { status: 200, label: "没有可访问的销售账号" },
    { status: 503, label: "销售账号读取失败" },
  ])("finishes account loading with an explicit state for HTTP $status", async ({ status, label }) => {
    window.history.replaceState({}, "", "/sales");
    fetchMock.mockImplementation(async () => json([], status));
    render(<SalesPage/>);
    expect(await screen.findByRole("option", { name: label })).toBeTruthy();
    if (status === 200) {
      expect(screen.getByRole("status", { name: "" }).textContent).toContain("没有可访问的销售账号");
      expect(screen.queryByText("等待首次同步")).toBeNull();
      expect(screen.queryByText("本地同步未完整，空列表不能确认没有记录")).toBeNull();
    } else {
      expect(screen.getByText(/销售账号读取失败/)).toBeTruthy();
    }
    expect(screen.getByRole("combobox", { name: /销售账号/ })).toBeDisabled();
    expect(screen.queryByText("正在载入可访问账号…")).toBeNull();
    expect(fetchMock.mock.calls).toHaveLength(1);
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain("/api/v1/sales/workbench/accounts");
  });

  it("loads the exact data envelope, account-scoped fulfillment and permits explicit label download only after confirmation", async () => {
    render(<SalesPage/>);
    expect(await screen.findByText("合成商品")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "查看合成商品图片" }));
    expect(screen.getByRole("dialog", { name: "合成商品" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "关闭图片" }));
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("account_key=synthetic-shop"))).toBe(true);
    const select = screen.getByRole("checkbox", { name: "选择运单" });
    fireEvent.click(select);
    fireEvent.click(screen.getByRole("button", { name: /下载已选择运单/ }));
    expect(screen.getByRole("dialog", { name: "确认下载运单" })).toBeTruthy();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/v1/sales/labels"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/v1/sales/labels"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: /下载已选择运单/ }));
    fireEvent.click(screen.getByRole("button", { name: "明确确认并下载面单" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([input, init]) => String(input).includes("/api/v1/sales/labels") && init?.method === "POST")).toBe(true));
    const labelRequest = fetchMock.mock.calls.find(([input]) => String(input).includes("/api/v1/sales/labels"));
    expect(new Headers(labelRequest?.[1]?.headers).get("Idempotency-Key")).toMatch(/^sales-label-/);
    expect(JSON.parse(String(labelRequest?.[1]?.body))).toEqual({ account_key: "synthetic-shop", shipment_ids: ["ship-1"] });
  });

  it("shows each linked order creation time in picking cards and table, and marks missing times", async () => {
    const multi = { ...shipment, order_ids: ["order-1", "order-2"], orders: [{ order_id: "order-1", date_created: "2026-10-20T09:00:00Z" }, { order_id: "order-2", date_created: "2026-10-21T12:30:00Z" }] };
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") return json({ items: [multi], total: 1, page: 1, page_size: 50, coverage: { status: "complete" } });
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 50, coverage: { status: "complete" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    render(<SalesPage/>);
    const cardTimes = await screen.findByText(/下单时间：订单 order-1/);
    expect(cardTimes.textContent).toContain("10月20日");
    expect(cardTimes.textContent).toContain("10月21日");
    fireEvent.click(screen.getByRole("button", { name: "表格视图" }));
    const tableOrderOne = await screen.findByText(/订单 order-1 ·/);
    const tableOrderTwo = screen.getByText(/订单 order-2 ·/);
    expect(tableOrderOne.textContent).toContain("10月20日");
    expect(tableOrderTwo.textContent).toContain("10月21日");

  });

  it("marks a linked order without date_created as pending without using the shipment date", async () => {
    const missing = { ...shipment, date_created: "2026-10-22T10:00:00Z", order_ids: ["order-1", "order-2"], orders: [{ order_id: "order-1", date_created: "2026-10-20T09:00:00Z" }, { order_id: "order-2" }] };
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") return json({ items: [missing], total: 1, page: 1, page_size: 50, coverage: { status: "complete" } });
      return json({ items: [], total: 0, page: 1, page_size: 50, coverage: { status: "complete" } });
    });
    render(<SalesPage/>);
    expect(await screen.findByText(/order-2 时间待同步/)).toBeTruthy();
    expect(screen.queryByText(/2026年10月22日/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "表格视图" }));
    expect(screen.getByText(/订单 order-2 · 时间待同步/)).toBeTruthy();
  });

  it("moves focus into the label confirmation and restores it after Escape", async () => {
    render(<SalesPage/>);
    const trigger = await screen.findByRole("button", { name: "下载此包裹面单" });
    trigger.focus();
    fireEvent.click(trigger);
    const dialog = screen.getByRole("dialog", { name: "确认下载运单" });
    await waitFor(() => expect(dialog).toHaveFocus());
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "确认下载运单" })).toBeNull());
    expect(trigger).toHaveFocus();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/v1/sales/labels"))).toBe(false);
  });

  it("uses concise labels for known shipment and return facts while preserving unknown raw states", async () => {
    window.history.replaceState({}, "", "/preview/react/sales?view=aftersales&account_key=synthetic-shop");
    render(<SalesPage/>);
    fireEvent.click(await screen.findByRole("button", { name: "展开" }));
    expect(await screen.findByText(/资金状态：资金保留/)).toBeTruthy();
    expect(screen.getByText(/退货数量 1 \/ 2/).textContent).toContain("部分");
  });

  it("deep-links to orders and loads detail from the account-bound read endpoint", async () => {
    window.history.replaceState({}, "", "/preview/react/sales?view=all&account_key=synthetic-shop");
    render(<SalesPage/>);
    expect(await screen.findByText("交易组 pack-1")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "展开" }));
    expect(await screen.findByText("订单详情 order-1")).toBeTruthy();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/v1/sales/workbench/orders/order-1?account_key=synthetic-shop"))).toBe(true);
    const timeline = screen.getByText("物流状态时间线").parentElement!;
    expect(timeline.textContent).toContain("待发货 · 待打印");
    expect(timeline.textContent).toContain("mystery_status");
    expect(timeline.textContent?.match(/已付款/g)).toHaveLength(1);
  });

  it("shows aftersales facts, including partial return details, without write controls", async () => {
    window.history.replaceState({}, "", "/preview/react/sales?view=aftersales&account_key=synthetic-shop");
    render(<SalesPage/>);
    expect(await screen.findByText("合成退款核对")).toBeTruthy();
    expect(screen.getByText("阶段 处理中")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "展开" }));
    expect(await screen.findByText(/退货 return-1/)).toBeTruthy();
    expect(screen.getByText(/退货数量 1 \/ 2/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /退款|取消订单|回复/ })).toBeNull();
  });

  it("keeps account-bound filters in API requests when changing the view", async () => {
    render(<SalesPage/>);
    await screen.findByText("合成商品");
    fireEvent.click(screen.getByRole("tab", { name: /全部订单/ }));
    await screen.findByText("交易组 pack-1");
    const orderList = fetchMock.mock.calls.find(([input]) => String(input).includes("/api/v1/sales/workbench?") && !String(input).includes("order-1"));
    expect(String(orderList?.[0])).toContain("account_key=synthetic-shop");
  });

  it("moves keyboard focus across the nested Sales tab controls", async () => {
    render(<SalesPage/>);
    const fulfillmentTab = await screen.findByRole("tab", { name: "配货与物流" });
    fulfillmentTab.focus();
    fireEvent.keyDown(fulfillmentTab, { key: "ArrowRight" });
    const ordersTab = screen.getByRole("tab", { name: "全部订单" });
    await waitFor(() => expect(ordersTab).toHaveFocus());
    expect(ordersTab).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("交易组 pack-1")).toBeTruthy();
  });

  it("keeps submodule path, basename, account, and search across navigation, reload, and popstate", async () => {
    window.history.replaceState({}, "", "/preview/react/sales/aftersales?account_key=synthetic-shop");
    const first = render(<SalesPage view="aftersales"/>);
    expect(await screen.findByText("合成退款核对")).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "全部订单" }));
    expect(window.location.pathname).toBe("/preview/react/sales/orders");
    expect(window.location.search).toContain("account_key=synthetic-shop");
    expect(await screen.findByText("交易组 pack-1")).toBeTruthy();
    fireEvent.change(screen.getByRole("searchbox", { name: "搜索订单 / 商品" }), { target: { value: "SYN-ORDER-001" } });
    fireEvent.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => {
      expect(window.location.pathname).toBe("/preview/react/sales/orders");
      expect(window.location.search).toContain("search=SYN-ORDER-001");
      expect(window.location.search).toContain("account_key=synthetic-shop");
    });

    first.unmount();
    render(<SalesPage view="aftersales"/>);
    expect(await screen.findByText("交易组 pack-1")).toBeTruthy();
    expect((screen.getByRole("searchbox", { name: "搜索订单 / 商品" }) as HTMLInputElement).value).toBe("SYN-ORDER-001");
    expect(window.location.pathname).toBe("/preview/react/sales/orders");

    fireEvent.click(screen.getByRole("tab", { name: "售后" }));
    expect(await screen.findByText("售后记录")).toBeTruthy();
    expect(window.location.pathname).toBe("/preview/react/sales/aftersales");
    expect(window.location.search).toContain("account_key=synthetic-shop");
    expect(window.location.search).toContain("search=SYN-ORDER-001");
    expect(window.location.search).not.toContain("payment_status");
    expect(window.location.search).not.toContain("logistic_type");

    window.history.pushState({}, "", "/preview/react/sales/orders?account_key=synthetic-shop&search=SYN-ORDER-001&view=all");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(await screen.findByText("全部订单")).toBeTruthy();
    expect(window.location.pathname).toBe("/preview/react/sales/orders");
    expect(window.location.pathname).toContain("/preview/react/");
  });

  it("sends applied search filters and downloads the corresponding CSV", async () => {
    render(<SalesPage/>);
    await screen.findByText("合成商品");
    fireEvent.change(screen.getByRole("searchbox", { name: "搜索订单 / 商品" }), { target: { value: "SKU-SYN" } });
    fireEvent.click(screen.getByRole("button", { name: "应用筛选" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes("search=SKU-SYN"))).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "订单 CSV" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/v1/sales/export") && String(input).includes("kind=orders"))).toBe(true));
  });

  it("does not issue sales requests for a known Viewer role", async () => {
    roleMeta.content = "viewer";
    render(<SalesPage/>);
    expect(await screen.findByText("当前角色无法查看销售数据")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fails closed and makes no sales request when app-role is missing or empty", async () => {
    roleMeta.remove();
    render(<SalesPage/>);
    expect(await screen.findByText("当前角色无法查看销售数据")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fails closed for an unrecognized app-role", async () => {
    roleMeta.content = "unknown-role";
    render(<SalesPage/>);
    expect(await screen.findByText("当前角色无法查看销售数据")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not show an exception-only count when the summary has no such metric", async () => {
    window.history.replaceState({}, "", "/preview/react/sales?view=all&account_key=synthetic-shop&date_from=2026-10-01&date_to=2026-10-10&statuses=paid&payment_status=approved&search=stale&logistic_type=drop_off");
    render(<SalesPage/>);
    await screen.findByText("交易组 pack-1");
    expect(screen.queryByRole("button", { name: "筛选需处理的订单" })).toBeNull();
  });

  it("shows account authorization failure separately and offers a retry", async () => {
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") return new Response(JSON.stringify({ error: { code: "forbidden", details: { reason: "account_grant_required" } } }), { status: 403, headers: { "Content-Type": "application/json" } });
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 1, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    render(<SalesPage/>);
    expect(await screen.findByText("当前账号尚未授权给你查看。")).toBeTruthy();
    expect(screen.getByRole("button", { name: "重试读取" })).toBeTruthy();
  });

  it("loads subsequent pages and removes a duplicate shipment at the page boundary", async () => {
    const firstPage = Array.from({ length: 50 }, (_, index) => ({ ...shipment, shipment_id: `ship-${index + 1}`, order_ids: [`order-${index + 1}`] }));
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") {
        if (url.searchParams.get("page") === "2") return json({ items: [firstPage[49], { ...shipment, shipment_id: "ship-51", order_ids: ["order-51"] }], total: 101, page: 2, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
        if (url.searchParams.get("page") === "3") return json({ items: Array.from({ length: 50 }, (_, index) => ({ ...shipment, shipment_id: `ship-${index + 52}`, order_ids: [`order-${index + 52}`] })), total: 101, page: 3, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
        return json({ items: firstPage, total: 101, page: 1, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
      }
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 1, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    render(<SalesPage/>);
    expect(await screen.findByText("共 101 条 · 当前已显示 50 条")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "加载更多" }));
    expect(await screen.findByText("共 101 条 · 当前已显示 51 条")).toBeTruthy();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("page=2"))).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "加载更多" }));
    expect(await screen.findByText("共 101 条 · 当前已显示 101 条")).toBeTruthy();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("page=3"))).toBe(true);
    expect(screen.getAllByText("包裹 ship-50").length).toBe(1);
  });

  it("clears picking selection when applied filters change the visible packages", async () => {
    const secondShipment = { ...shipment, shipment_id: "ship-2", order_ids: ["order-2"] };
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") {
        const items = url.searchParams.get("search") === "ship-2" ? [secondShipment] : [shipment, secondShipment];
        return json({ items, total: items.length, page: 1, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
      }
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 1, coverage: { status: "complete" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    render(<SalesPage/>);
    expect(await screen.findByText("包裹 ship-2")).toBeTruthy();
    fireEvent.click(screen.getAllByRole("checkbox", { name: /选择配货打印/ })[0]!);
    fireEvent.change(screen.getByRole("searchbox", { name: "搜索订单 / 商品" }), { target: { value: "ship-2" } });
    fireEvent.click(screen.getByRole("button", { name: "应用筛选" }));
    expect(await screen.findByText("包裹 ship-2")).toBeTruthy();
    expect(screen.getByRole("button", { name: /打印配货单/ })).toBeDisabled();
    expect(screen.getAllByRole("checkbox", { name: /选择配货打印/ })[0]).not.toBeChecked();
  });

  it("restores cumulative pages from the URL, clamps restoration to server total, and rejects invalid page numbers", async () => {
    const firstPage = Array.from({ length: 50 }, (_, index) => ({ ...shipment, shipment_id: `restore-${index + 1}` }));
    const secondPage = Array.from({ length: 25 }, (_, index) => ({ ...shipment, shipment_id: `restore-${index + 51}` }));
    const otherAccount = { ...account, channel_account_key: "synthetic-shop-2", display_name: "另一合成账号" };
    const otherShipment = { ...shipment, account_key: otherAccount.channel_account_key, shipment_id: "other-account-1" };
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account, otherAccount]);
      if (url.pathname === "/api/v1/sales/shipments") {
        const accountKey = url.searchParams.get("account_key");
        if (url.searchParams.get("page_size") === "1") return json({ items: [], total: accountKey === otherAccount.channel_account_key ? 1 : 75, page: 1, page_size: 1, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
        if (accountKey === otherAccount.channel_account_key) return json({ items: [otherShipment], total: 1, page: 1, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
        const page = Number(url.searchParams.get("page") || 1);
        return json({ items: page === 1 ? firstPage : page === 2 ? secondPage : [], total: 75, page, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
      }
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 1, coverage: { status: "complete" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    window.history.replaceState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop&page=2");
    const first = render(<SalesPage/>);
    expect(await screen.findByText("共 75 条 · 当前已显示 75 条")).toBeTruthy();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("page=2&page_size=50"))).toBe(true);
    first.unmount();

    const second = render(<SalesPage/>);
    expect(await screen.findByText("共 75 条 · 当前已显示 75 条")).toBeTruthy();
    window.history.pushState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop&page=1");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(await screen.findByText("共 75 条 · 当前已显示 50 条")).toBeTruthy();
    window.history.pushState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop&page=2");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(await screen.findByText("共 75 条 · 当前已显示 75 条")).toBeTruthy();

    fireEvent.change(screen.getByRole("combobox", { name: /销售账号/ }), { target: { value: otherAccount.channel_account_key } });
    expect(await screen.findByText("包裹 other-account-1")).toBeTruthy();
    expect(screen.queryByText("包裹 restore-1")).toBeNull();
    expect(window.location.search).toContain(`account_key=${otherAccount.channel_account_key}`);

    window.history.replaceState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop&page=999999");
    second.unmount();
    fetchMock.mockClear();
    render(<SalesPage/>);
    expect(await screen.findByText("共 75 条 · 当前已显示 75 条")).toBeTruthy();
    const requestedPages = fetchMock.mock.calls.flatMap(([input]) => {
      const url = legacyRouteUrl(input);
      return url.pathname === "/api/v1/sales/shipments" && url.searchParams.get("page_size") === "50" ? [Number(url.searchParams.get("page"))] : [];
    });
    expect(requestedPages).toEqual([1, 2]);
    expect(window.location.search).toContain("page=2");

    fetchMock.mockClear();
    window.history.pushState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop&page=0");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(await screen.findByText("共 75 条 · 当前已显示 50 条")).toBeTruthy();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("page=0"))).toBe(false);
  });

  it("clears stale attention counts and shows unknown after account access is revoked", async () => {
    let denied = false;
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (["/api/v1/sales/shipments", "/api/v1/sales/orders", "/api/v1/sales/aftersales"].includes(url.pathname)) {
        if (denied) return new Response(JSON.stringify({ error: { code: "forbidden", details: { reason: "account_grant_required" } } }), { status: 403, headers: { "Content-Type": "application/json" } });
        return json({ items: [shipment], total: 7, page: 1, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
      }
      throw new Error(`unexpected request ${url.pathname}`);
    });
    render(<SalesPage/>);
    await screen.findByText("包裹 ship-1");
    expect(screen.queryByLabelText("当前待处理订单数量")).toBeNull();
    denied = true;
    fireEvent.click(screen.getByRole("button", { name: "刷新当前列表" }));
    expect(screen.queryByLabelText("当前待处理订单数量")).toBeNull();
    expect(await screen.findByText("当前账号尚未授权给你查看。")).toBeTruthy();
  });

  it("ignores an old account page response after switching accounts during restoration", async () => {
    const firstPage = Array.from({ length: 50 }, (_, index) => ({ ...shipment, shipment_id: `race-${index + 1}` }));
    const secondPage = Array.from({ length: 25 }, (_, index) => ({ ...shipment, shipment_id: `race-${index + 51}` }));
    const otherAccount = { ...account, channel_account_key: "synthetic-shop-2", display_name: "另一合成账号" };
    const otherShipment = { ...shipment, account_key: otherAccount.channel_account_key, shipment_id: "other-account-1" };
    let releaseSecondPage!: (response: Response) => void;
    const pendingSecondPage = new Promise<Response>((resolve) => { releaseSecondPage = resolve; });
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account, otherAccount]);
      if (url.pathname === "/api/v1/sales/shipments") {
        const accountKey = url.searchParams.get("account_key");
        if (url.searchParams.get("page_size") === "1") return json({ items: [], total: accountKey === otherAccount.channel_account_key ? 1 : 75, page: 1, page_size: 1, coverage: { status: "complete" } });
        if (accountKey === otherAccount.channel_account_key) return json({ items: [otherShipment], total: 1, page: 1, page_size: 50, coverage: { status: "complete" } });
        if (url.searchParams.get("page") === "2") return pendingSecondPage;
        return json({ items: firstPage, total: 75, page: 1, page_size: 50, coverage: { status: "complete" } });
      }
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 1, coverage: { status: "complete" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    window.history.replaceState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop&page=2");
    render(<SalesPage/>);
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes("page=2&page_size=50"))).toBe(true));
    fireEvent.change(screen.getByRole("combobox", { name: /销售账号/ }), { target: { value: otherAccount.channel_account_key } });
    expect(await screen.findByText("包裹 other-account-1")).toBeTruthy();
    releaseSecondPage(json({ items: secondPage, total: 75, page: 2, page_size: 50, coverage: { status: "complete" } }));
    await waitFor(() => expect(screen.queryByText("包裹 race-1")).toBeNull());
    expect(screen.getByText("包裹 other-account-1")).toBeTruthy();
    expect(window.location.search).toContain(`account_key=${otherAccount.channel_account_key}`);
  });

  it("loads the next page with applied filters while an edited search remains an unsubmitted draft", async () => {
    const firstPage = Array.from({ length: 50 }, (_, index) => ({ ...shipment, shipment_id: `applied-${index + 1}` }));
    const nextPage = Array.from({ length: 25 }, (_, index) => ({ ...shipment, shipment_id: `applied-${index + 51}` }));
    const draftPage = Array.from({ length: 25 }, (_, index) => ({ ...shipment, shipment_id: `draft-${index + 51}` }));
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") {
        const page = Number(url.searchParams.get("page") || 1);
        const pageRows = page === 1 ? firstPage : url.searchParams.get("search") === "draft-only" ? draftPage : nextPage;
        return json({ items: pageRows, total: 75, page, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
      }
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 1, coverage: { status: "complete" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    window.history.replaceState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop");
    render(<SalesPage/>);
    expect(await screen.findByText("包裹 applied-1")).toBeTruthy();
    expect(screen.getByText("共 75 条 · 当前已显示 50 条")).toBeTruthy();
    fireEvent.change(screen.getByRole("searchbox", { name: "搜索订单 / 商品" }), { target: { value: "draft-only" } });
    const requestStart = fetchMock.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "加载更多" }));
    expect(await screen.findByText("包裹 applied-51")).toBeTruthy();
    expect(screen.queryByText("包裹 draft-51")).toBeNull();
    expect(screen.getByText("共 75 条 · 当前已显示 75 条")).toBeTruthy();
    const nextPageRequest = fetchMock.mock.calls.slice(requestStart).map(([input]) => legacyRouteUrl(input)).find((url) => url.pathname === "/api/v1/sales/shipments" && url.searchParams.get("page_size") === "50");
    expect(nextPageRequest?.searchParams.get("page")).toBe("2");
    expect(nextPageRequest?.searchParams.has("search")).toBe(false);
    expect((screen.getByRole("searchbox", { name: "搜索订单 / 商品" }) as HTMLInputElement).value).toBe("draft-only");
  });

  it("manual refresh restores the applied page range, preserves the visible page, and prunes stale selections without applying draft filters", async () => {
    const firstPage = Array.from({ length: 50 }, (_, index) => ({ ...shipment, shipment_id: `manual-${index + 1}` }));
    const oldSecondPage = Array.from({ length: 25 }, (_, index) => ({ ...shipment, shipment_id: `manual-${index + 51}` }));
    const refreshedSecondPage = Array.from({ length: 25 }, (_, index) => ({ ...shipment, shipment_id: `manual-new-${index + 51}` }));
    let refreshed = false;
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") {
        const page = Number(url.searchParams.get("page") || 1);
        return json({ items: page === 1 ? firstPage : refreshed ? refreshedSecondPage : oldSecondPage, total: 75, page, page_size: 50, coverage: { status: "complete", last_success_at: "2026-10-20T10:00:00Z" } });
      }
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 1, coverage: { status: "complete" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    window.history.replaceState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop&page=2");
    render(<SalesPage/>);
    expect(await screen.findByText("包裹 manual-51")).toBeTruthy();
    expect(screen.getByText("共 75 条 · 当前已显示 75 条")).toBeTruthy();
    fireEvent.click(screen.getAllByRole("checkbox", { name: /选择配货打印/ })[50]!);
    fireEvent.click(screen.getAllByRole("checkbox", { name: "选择运单" })[50]!);
    expect(screen.getByRole("button", { name: "打印配货单 1" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "下载已选择运单 1" })).toBeEnabled();
    fireEvent.change(screen.getByRole("searchbox", { name: "搜索订单 / 商品" }), { target: { value: "draft-only" } });
    refreshed = true;
    const requestStart = fetchMock.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "刷新当前列表" }));
    expect(await screen.findByText("包裹 manual-new-51")).toBeTruthy();
    expect(screen.queryByText("包裹 manual-51")).toBeNull();
    expect(screen.getByText("共 75 条 · 当前已显示 75 条")).toBeTruthy();
    expect(screen.getByRole("button", { name: "打印配货单 0" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "下载已选择运单 0" })).toBeDisabled();
    const refreshRequests = fetchMock.mock.calls.slice(requestStart).flatMap(([input]) => {
      const url = legacyRouteUrl(input);
      return url.pathname === "/api/v1/sales/shipments" && url.searchParams.get("page_size") === "50" ? [url] : [];
    });
    expect(refreshRequests.map((url) => url.searchParams.get("page"))).toEqual(["1", "2"]);
    expect(refreshRequests.every((url) => url.searchParams.get("search") !== "draft-only")).toBe(true);
    expect((screen.getByRole("searchbox", { name: "搜索订单 / 商品" }) as HTMLInputElement).value).toBe("draft-only");
    expect(window.location.search).toContain("page=2");
  });

  it("periodic refresh restores the applied pages and keeps draft search unapplied", async () => {
    const firstPage = Array.from({ length: 50 }, (_, index) => ({ ...shipment, shipment_id: `timer-${index + 1}` }));
    const secondPage = Array.from({ length: 25 }, (_, index) => ({ ...shipment, shipment_id: `timer-${index + 51}` }));
    let tick: (() => void) | undefined;
    let refreshed = false;
    const visibilityDescriptor = Object.getOwnPropertyDescriptor(document, "visibilityState");
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    vi.spyOn(window, "setInterval").mockImplementation(((handler: TimerHandler) => {
      if (typeof handler === "function") tick = handler as () => void;
      return 1;
    }) as typeof window.setInterval);
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = legacyRouteUrl(input);
      if (url.pathname === "/api/v1/sales/workbench/accounts") return json([account]);
      if (url.pathname === "/api/v1/sales/shipments") {
        const page = Number(url.searchParams.get("page") || 1);
        return json({ items: page === 1 ? firstPage : secondPage, total: 75, page, page_size: 50, coverage: { status: "complete", last_success_at: refreshed ? "2026-10-21T10:00:00Z" : "2026-10-20T10:00:00Z" } });
      }
      if (url.pathname === "/api/v1/sales/orders" || url.pathname === "/api/v1/sales/aftersales") return json({ items: [], total: 0, page: 1, page_size: 1, coverage: { status: "complete" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    try {
      window.history.replaceState({}, "", "/preview/react/sales?view=pending&account_key=synthetic-shop&page=2");
      render(<SalesPage/>);
      expect(await screen.findByText("包裹 timer-51")).toBeTruthy();
      fireEvent.change(screen.getByRole("searchbox", { name: "搜索订单 / 商品" }), { target: { value: "timer-draft" } });
      refreshed = true;
      const requestStart = fetchMock.mock.calls.length;
      await act(async () => { tick?.(); });
      await waitFor(() => expect(fetchMock.mock.calls.slice(requestStart).filter(([input]) => String(input).includes("/api/v1/sales/workbench?") && !String(input).includes("page_size=1")).length).toBe(2));
      expect(screen.getByText("共 75 条 · 当前已显示 75 条")).toBeTruthy();
      expect(screen.getByText("包裹 timer-51")).toBeTruthy();
      const refreshRequests = fetchMock.mock.calls.slice(requestStart).flatMap(([input]) => {
        const url = legacyRouteUrl(input);
        return url.pathname === "/api/v1/sales/shipments" && url.searchParams.get("page_size") === "50" ? [url] : [];
      });
      expect(refreshRequests.map((url) => url.searchParams.get("page"))).toEqual(["1", "2"]);
      expect(refreshRequests.every((url) => url.searchParams.get("search") !== "timer-draft")).toBe(true);
      expect((screen.getByRole("searchbox", { name: "搜索订单 / 商品" }) as HTMLInputElement).value).toBe("timer-draft");
      expect(window.location.search).toContain("page=2");
    } finally {
      if (visibilityDescriptor) Object.defineProperty(document, "visibilityState", visibilityDescriptor);
      else delete (document as { visibilityState?: DocumentVisibilityState }).visibilityState;
    }
  });
  it("keeps the last pending count and rows when manual refresh fails", async () => {
    render(<SalesPage/>);
    await screen.findByText("合成商品");
    expect(document.querySelector(".sales-workbench-counts")?.textContent).toContain("待处理 1 单");
    fetchMock.mockImplementation(async () => json({}, 503));
    fireEvent.click(screen.getByRole("button", { name: "刷新当前列表" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "刷新当前列表" })).not.toBeDisabled());
    expect(screen.getByText("合成商品")).toBeTruthy();
    expect(document.querySelector(".sales-workbench-counts")?.textContent).toContain("待处理 1 单");
  });

  it("keeps snapshot counts during sync and hides platforms outside the selection", async () => {
    window.history.replaceState({}, "", "/sales");
    const shops = [{ ...account, channel: "mercado_libre" }, { channel_account_key: "paris-test", channel: "paris", display_name: "Paris test" }];
    fetchMock.mockImplementation(async (input) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname.endsWith("/accounts")) return json(shops);
      const channel = url.searchParams.get("channel");
      const selected = shops.filter((shop) => !channel || shop.channel === channel);
      return json({ items: [], total: 0, page: 1, page_size: 50,
        coverage: selected.map((shop) => ({ ...shop, coverage: { status: "running", last_success_at: "2026-11-30T10:00:00Z" } })),
        summary: { pending_orders: channel === "paris" ? 1 : channel === "mercado_libre" ? 2 : 3,
          platform_counts: { mercado_libre: channel === "paris" ? null : 2, paris: channel === "mercado_libre" ? null : 1 },
          overdue_orders: channel === "paris" ? null : 1, due_soon_orders: channel === "paris" ? null : 0,
          unknown_orders: 1, deadline_scope: channel === "paris" ? "none" : "mercado_libre" } });
    });
    render(<SalesPage/>);
    await screen.findByText("待处理 3 单");
    expect(screen.getByText("已逾期（ML） 1")).toBeTruthy();
    expect(screen.queryByText("等待首次同步")).toBeNull();
    fireEvent.change(screen.getByLabelText("平台"), { target: { value: "mercado_libre" } });
    await screen.findByText("待处理 2 单");
    expect(document.querySelector(".sales-workbench-counts")?.textContent).not.toContain("Paris");
    fireEvent.change(screen.getByLabelText("平台"), { target: { value: "paris" } });
    await screen.findByText("待处理 1 单");
    expect(screen.getByText("已逾期 未提供")).toBeTruthy();
    expect(document.querySelector(".sales-workbench-counts")?.textContent).not.toContain("Mercado Libre");
  });

});
