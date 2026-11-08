import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { PromotionsPage } from "./PromotionsPage";

function json(data: unknown, status = 200) { return new Response(JSON.stringify({ data }), { status, headers: { "Content-Type": "application/json" } }); }
const account = { account_key: "synthetic-shop", label: "合成活动账号", can_draft: true, can_execute: true };
const input_rules = { deal_price: true, top_deal_price: true, stock: false, dates: false, official_offer_only: false, activity_rules_only: false };
const activity = { id: "deal-1", type: "DEAL", name: "合成优惠", status: "candidate", actions: ["join"], write_supported: true, input_rules, suggested_discounted_price: 7800, top_deal_price: 8500 };
const item = { item_id: "MLC-SYN-1", title: "合成围巾", thumbnail_url: "https://http2.mlstatic.com/synthetic.jpg", original_price: 10000, current_price: 10000, available_quantity: 4, activities: [activity], activities_complete: true };
const plan = (overrides: Record<string, unknown> = {}) => ({ plan_id: "plan-synthetic", account_key: account.account_key, promotion_id: "deal-1", promotion_type: "DEAL", type_label: "优惠活动", action: "join", version: 1, state: "READY", expires_at: "2099-01-01T00:00:00Z", confirmed_at: null, can_execute: true, rows: [{ row_id: "row-1", item_id: item.item_id, title: item.title, original_price: 10000, current_price: 10000, proposed_price: 7800, proposed_top_price: null, parameters: { deal_price: 7800 }, state: "READY", reason: null }], ...overrides });

describe("PromotionsPage", () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  let catalogPage: Record<string, unknown>;
  let currentPlan: ReturnType<typeof plan>;
  let catalogFailure = false;
  let costEstimatesFailure = false;
  let costEstimatesEmpty = false;
  let canExecute = true;
  let accountLoadMode: "ready" | "empty" | "reject" = "ready";
  beforeEach(() => {
    window.history.replaceState({}, "", "/preview/react/promotions");
    catalogPage = { items: [item], next_cursor: null, complete: true, total: 1, queried_at: "2026-10-20T12:00:00Z", errors: [], date_defaults: { timezone: "America/Santiago", min_start_date: "2026-10-20", default_start_date: "2026-10-20", default_finish_date: "2026-11-02", max_duration_days: 14 } };
    currentPlan = plan();
    catalogFailure = false; costEstimatesFailure = false; costEstimatesEmpty = false; canExecute = true; accountLoadMode = "ready";
    fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/promotions/accounts") { if (accountLoadMode === "reject") return new Response(JSON.stringify({ error: { message: "合成账号服务失败" } }), { status: 503, headers: { "Content-Type": "application/json" } }); return json(accountLoadMode === "empty" ? [] : [{ ...account, can_execute: canExecute }]); }
      if (url.pathname === "/api/promotions/catalog") return catalogFailure ? new Response(JSON.stringify({ error: { message: "合成资格服务不可用" } }), { status: 503, headers: { "Content-Type": "application/json" } }) : json(catalogPage);
      if (url.pathname === "/api/costing/accounts/synthetic-shop/listing-estimates" && init?.method === "POST") {
        expect(JSON.parse(String(init.body))).toEqual({ item_ids: [item.item_id] });
        expect(new Headers(init.headers).get("Idempotency-Key")).toBeTruthy();
        if (costEstimatesFailure) return new Response(JSON.stringify({ error: { code: "internal_error" } }), { status: 503, headers: { "Content-Type": "application/json" } });
        if (costEstimatesEmpty) return json([]);
        return json([
          { subject: { kind: "listing", item_id: item.item_id, variation_id: "variation-syn-1" }, scenario: "regular", price_clp: 10000, totals: { total_clp: 5200, known_subtotal_clp: 3100, gross_profit_clp: 4800 }, fees: { listing: { amount: 1500 } }, staleness: { status: "current" } },
          { subject: { kind: "listing", item_id: item.item_id, variation_id: "variation-syn-1" }, scenario: "promotion", price_clp: 8900, totals: { total_clp: null, known_subtotal_clp: 3100 }, fees: { listing: { amount: null, evidence: { reason: "quote_unavailable" } } }, staleness: { status: "stale", reasons: ["source_changed"] } },
        ]);
      }
      if (url.pathname === "/api/costing/accounts/synthetic-shop/calculations" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        expect(body).toMatchObject({ subject: { kind: "listing", item_id: item.item_id }, inputs: { scenario: "promotion", price_clp: expect.any(Number) } });
        if (body.inputs.price_clp === 6500) expect(body.subject).toEqual({ kind: "listing", item_id: item.item_id });
        else expect(body.subject.variation_id).toBe("variation-syn-1");
        expect([7200, 6600, 6500]).toContain(body.inputs.price_clp);
        expect(new Headers(init.headers).get("Idempotency-Key")).toBe(body.idempotency_key);
        return json({ subject: body.subject, scenario: "promotion", price_clp: body.inputs.price_clp, totals: { total_clp: 4300, known_subtotal_clp: 3000 }, fees: { listing: { amount: 1300 } }, staleness: { status: "current" } });
      }
      if (url.pathname === "/api/promotions/previews" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        expect(new Headers(init.headers).get("Idempotency-Key")).toBe(body.idempotency_key);
        expect(body).toMatchObject({ account_key: account.account_key, promotion_id: activity.id, promotion_type: activity.type, action: "join", rows: [{ item_id: item.item_id, parameters: { deal_price: 7800 } }] });
        return json(currentPlan);
      }
      if (url.pathname === "/api/promotions/plans/plan-synthetic/confirm" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        expect(body).toMatchObject({ expected_version: 1, confirm: true });
        expect(new Headers(init.headers).get("Idempotency-Key")).toBe(body.idempotency_key);
        currentPlan = plan({ state: "CONFIRMED", confirmed_at: "2026-10-20T12:00:00Z" });
        return json(currentPlan);
      }
      if (url.pathname === "/api/promotions/plans/plan-synthetic/execute" && init?.method === "POST") {
        expect(new Headers(init.headers).get("Idempotency-Key")).toBeTruthy();
        currentPlan = plan({ state: "COMPLETED", confirmed_at: "2026-10-20T12:00:00Z", rows: [{ ...plan().rows[0]!, state: "SUCCEEDED", reason: null }] });
        return json(currentPlan);
      }
      if (url.pathname === "/api/promotions/plans/plan-unknown/reconcile" && init?.method === "POST") {
        expect(new Headers(init.headers).get("Idempotency-Key")).toBeTruthy();
        return json(plan({ plan_id: "plan-unknown", state: "UNKNOWN", confirmed_at: "2026-10-20T12:00:00Z", rows: [{ ...plan().rows[0]!, state: "UNKNOWN", reason: "只读对账尚未确认活动结果。" }] }));
      }
      if (url.pathname === "/api/promotions/plans/plan-unknown") return json(plan({ plan_id: "plan-unknown", state: "UNKNOWN", confirmed_at: "2026-10-20T12:00:00Z", rows: [{ ...plan().rows[0]!, state: "UNKNOWN", reason: "只读对账尚未确认活动结果。" }] }));
      if (url.pathname === "/api/promotions/plans/plan-blocked") return json(currentPlan);
      if (url.pathname === "/api/promotions/history") return json([]);
      throw new Error(`unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    vi.spyOn(crypto, "randomUUID").mockReturnValue("00000000-0000-4000-8000-000000000001");
  });
  afterEach(() => vi.restoreAllMocks());

  it("identifies an exit in both preview and confirmation without implying acceptance of an offer", async () => {
    currentPlan = plan({ action: "exit", rows: [{ ...plan().rows[0]!, proposed_price: null, parameters: {} }] });
    window.history.replaceState({}, "", "/preview/react/promotions?account_key=synthetic-shop&view=pending&plan=plan-blocked");
    render(<PromotionsPage/>);
    expect(await screen.findByText("退出活动，不提交价格或数量")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Admin 确认执行" }));
    expect(screen.getAllByText("退出活动，不提交价格或数量")).toHaveLength(2);
    expect(screen.queryByText("接受官方报价 / 活动规则")).toBeNull();
  });

  it("loads the {data} contracts, scopes a preview to selected eligible items, confirms explicitly, and executes one item per request", async () => {
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("button", { name: /刷新活动/ }));
    const group = await screen.findByRole("button", { name: /合成优惠/ });
    fireEvent.click(group);
    fireEvent.click((await screen.findAllByRole("checkbox", { name: `选择 ${item.title}` }))[1]!);
    fireEvent.change(screen.getByRole("combobox", { name: "批量价格规则" }), { target: { value: "suggested" } });
    fireEvent.click(screen.getByRole("button", { name: "应用到已选商品" }));
    expect(screen.getByRole("button", { name: /预览所选 1 项/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /预览所选 1 项/ }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/promotions/previews"))).toBe(true));
    fireEvent.click(screen.getByRole("tab", { name: "待处理" }));
    expect(await screen.findByText(/优惠活动 · 报名 · 1 项 · 可执行 · 版本 1/)).toBeTruthy();
    const confirmTrigger = screen.getByRole("button", { name: "Admin 确认执行" });
    confirmTrigger.focus();
    fireEvent.click(confirmTrigger);
    const dialog = screen.getByRole("dialog", { name: "确认逐项执行" });
    expect(dialog).toBeTruthy();
    await waitFor(() => expect(dialog).toHaveFocus());
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST" && String(init.body).includes('"confirm":true'))).toBe(false);
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "确认逐项执行" })).toBeNull());
    expect(confirmTrigger).toHaveFocus();
    fireEvent.click(confirmTrigger);
    fireEvent.click(screen.getByRole("button", { name: "明确确认并执行" }));
    await waitFor(() => expect(screen.getByText("成功")).toBeTruthy());
    expect(fetchMock.mock.calls.filter(([input]) => String(input).includes("/execute")).length).toBe(1);
  });

  it("restores UNKNOWN plans and only offers a read-only reconciliation path", async () => {
    window.history.replaceState({}, "", "/preview/react/promotions?plan=plan-unknown");
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("tab", { name: "待处理" }));
    expect(await screen.findByText("待核对", { selector: ".promotions-state" })).toBeTruthy();
    expect(screen.getByText(/结果未知/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "只读对账" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "只读对账" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/reconcile"))).toBe(true));
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/execute"))).toBe(false);
  });

  it("keeps read-only reconciliation available when the POST plan omits account capability", async () => {
    window.history.replaceState({}, "", "/preview/react/promotions?plan=plan-unknown");
    let reconcileCalls = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/promotions/accounts") return json([{ ...account, can_execute: true }]);
      if (url.pathname === "/api/promotions/plans/plan-unknown/reconcile" && init?.method === "POST") {
        reconcileCalls += 1;
        const reconciled = plan({ plan_id: "plan-unknown", state: "UNKNOWN", confirmed_at: "2026-10-20T12:00:00Z", rows: [{ ...plan().rows[0]!, state: "UNKNOWN", reason: "仍待核对" }] });
        const responsePlan = Object.fromEntries(Object.entries(reconciled).filter(([key]) => key !== "can_execute"));
        return json(responsePlan);
      }
      if (url.pathname === "/api/promotions/plans/plan-unknown") return json(plan({ plan_id: "plan-unknown", state: "UNKNOWN", confirmed_at: "2026-10-20T12:00:00Z", rows: [{ ...plan().rows[0]!, state: "UNKNOWN", reason: "仍待核对" }] }));
      if (url.pathname === "/api/promotions/history") return json([]);
      throw new Error(`unexpected request ${url.pathname}`);
    });

    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("tab", { name: "待处理" }));
    fireEvent.click(await screen.findByRole("button", { name: "只读对账" }));
    await waitFor(() => expect(reconcileCalls).toBe(1));
    expect(await screen.findByText(/只读对账已完成/)).toBeTruthy();
    const reconcileButton = await screen.findByRole("button", { name: "只读对账" });
    expect(reconcileButton).toBeTruthy();
    fireEvent.click(reconcileButton);
    await waitFor(() => expect(reconcileCalls).toBe(2));
  });

  it("does not offer read-only reconciliation when the selected account lacks execute capability", async () => {
    canExecute = false;
    window.history.replaceState({}, "", "/preview/react/promotions?plan=plan-unknown");
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("tab", { name: "待处理" }));
    expect(await screen.findByText("待核对", { selector: ".promotions-state" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "只读对账" })).toBeNull();
  });

  it("distinguishes account loading, failed, and successful empty states", async () => {
    accountLoadMode = "empty";
    render(<PromotionsPage/>);
    expect(await screen.findByText("当前身份没有可访问的活动账号。", { selector: ".promotions-empty" })).toBeTruthy();
    expect(screen.queryByText("账号加载失败：合成账号服务失败")).toBeNull();
    cleanup();
    window.history.replaceState({}, "", "/preview/react/promotions");
    accountLoadMode = "reject";
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/promotions/accounts") return new Response(JSON.stringify({ error: { message: "合成账号服务失败" } }), { status: 503, headers: { "Content-Type": "application/json" } });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    render(<PromotionsPage/>);
    expect(await screen.findByText(/账号加载失败：/)).toBeTruthy();
    expect(screen.queryByText("当前身份没有可访问的活动账号。", { selector: ".promotions-empty" })).toBeNull();
  });

  it("keeps partial catalog results visible but disables complete-selection controls", async () => {
    catalogPage = { ...catalogPage, complete: false, next_cursor: null, errors: [{ item_id: item.item_id, reason: "synthetic partial" }] };
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("button", { name: /刷新活动/ }));
    expect(await screen.findByText(/目录尚未完整载入/)).toBeTruthy();
    expect(screen.getByRole("combobox", { name: "筛选" })).toBeDisabled();
    fireEvent.click(await screen.findByRole("button", { name: /合成优惠/ }));
    expect(screen.getByRole("button", { name: "选择本活动可报名商品" })).toBeDisabled();
  });

  it("shows incomplete coverage even when a partial scan returned zero items", async () => {
    catalogPage = { ...catalogPage, items: [], complete: false, next_cursor: null, errors: [{ item_id: "synthetic-missing", reason: "synthetic partial" }] };
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("button", { name: /刷新活动/ }));
    expect(await screen.findByText(/目录尚未完整载入/)).toBeTruthy();
    expect(screen.getByText(/请查看上方扫描状态/)).toBeTruthy();
  });

  it("shows a catalog failure without enabling preview actions", async () => {
    catalogFailure = true;
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("button", { name: /刷新活动/ }));
    expect(await screen.findByText(/活动加载中断.*请求未完成/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /预览所选/ })).toBeNull();
  });

  it("shows saved activity cost snapshots with stale and unknown fee context, then recalculates by selected activity price and known variation identity", async () => {
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("button", { name: /刷新活动/ }));
    fireEvent.click(await screen.findByRole("button", { name: /合成优惠/ }));
    expect((await screen.findAllByText(/常规价成本：CLP 5\.200/)).length).toBe(2);
    expect(screen.getAllByText(/活动价成本：已知成本小计 CLP 3\.100；总成本未知/).length).toBeGreaterThan(0);
    fireEvent.click(screen.getAllByText("查看成本费用明细")[0]!);
    expect(screen.getAllByText(/暂缺官方费用报价/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/核算已过期/).length).toBeGreaterThan(0);
    const editorPrice = await screen.findByRole("spinbutton", { name: "活动价（CLP）" });
    fireEvent.change(editorPrice, { target: { value: "7200" } });
    fireEvent.click(screen.getAllByRole("button", { name: "按当前活动价重算成本" })[1]!);
    await waitFor(() => expect(screen.getAllByText(/活动价成本：CLP 4\.300/).length).toBeGreaterThan(0));
    fireEvent.change(screen.getByRole("spinbutton", { name: "Meli+价格或总折扣（CLP）" }), { target: { value: "6600" } });
    fireEvent.click(screen.getAllByRole("button", { name: "按当前 Meli+ 价重算成本" })[1]!);
    await waitFor(() => expect(fetchMock.mock.calls.filter(([input]) => String(input).includes("/api/costing/accounts/synthetic-shop/calculations")).length).toBe(2));
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/costing/accounts/synthetic-shop/calculations"))).toBe(true);
  });

  it("keeps the activity page available and offers a retry when the existing cost snapshot read fails", async () => {
    costEstimatesFailure = true;
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("button", { name: /刷新活动/ }));
    fireEvent.click(await screen.findByRole("button", { name: /合成优惠/ }));
    expect(await screen.findAllByText(/成本快照读取失败；刷新活动可重试/)).toHaveLength(2);
    expect(screen.getByRole("button", { name: /合成优惠/ })).toBeTruthy();
  });

  it("handles an empty cost history and recalculates at item level when no variation snapshot exists", async () => {
    costEstimatesEmpty = true;
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("button", { name: /刷新活动/ }));
    fireEvent.click(await screen.findByRole("button", { name: /合成优惠/ }));
    expect(screen.getAllByText(/暂无对应场景核算/).length).toBeGreaterThan(0);
    fireEvent.change(await screen.findByRole("spinbutton", { name: "活动价（CLP）" }), { target: { value: "6500" } });
    fireEvent.click(screen.getAllByRole("button", { name: "按当前活动价重算成本" })[1]!);
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/costing/accounts/synthetic-shop/calculations"))).toBe(true));
  });

  it("keeps confirmation Admin-only when the current account cannot execute", async () => {
    canExecute = false;
    currentPlan = plan({ can_execute: false });
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("button", { name: /刷新活动/ }));
    fireEvent.click(await screen.findByRole("button", { name: /合成优惠/ }));
    fireEvent.click((await screen.findAllByRole("checkbox", { name: `选择 ${item.title}` }))[1]!);
    fireEvent.change(screen.getByRole("spinbutton", { name: "活动价（CLP）" }), { target: { value: "7800" } });
    fireEvent.click(screen.getByRole("button", { name: /预览所选 1 项/ }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/promotions/previews"))).toBe(true));
    fireEvent.click(screen.getByRole("tab", { name: "待处理" }));
    await screen.findByText(/优惠活动 · 报名 · 1 项/);
    expect(screen.queryByRole("button", { name: "Admin 确认执行" })).toBeNull();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST" && String(init.body).includes('"confirm":true'))).toBe(false);
  });

  it("recovers blocked draft parameters only after loading current eligibility", async () => {
    currentPlan = plan({ plan_id: "plan-blocked", state: "BLOCKED", can_execute: false, rows: [{ ...plan().rows[0]!, state: "BLOCKED", reason: "合成预览校验失败", parameters: { deal_price: 8900 } }] });
    window.history.replaceState({}, "", "/preview/react/promotions?plan=plan-blocked");
    render(<PromotionsPage/>);
    fireEvent.click(await screen.findByRole("tab", { name: "待处理" }));
    fireEvent.click(await screen.findByRole("button", { name: "修正后重新预览" }));
    expect(await screen.findByRole("spinbutton", { name: "活动价（CLP）" })).toHaveValue(8900);
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/promotions/catalog"))).toBe(true);
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/promotions/previews"))).toBe(false);
  });
});
