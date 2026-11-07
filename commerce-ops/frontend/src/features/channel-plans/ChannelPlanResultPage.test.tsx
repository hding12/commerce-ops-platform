import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { ChannelPlanResultPage } from "./ChannelPlanResultPage";
import { planHasWorkInProgress } from "./planResultQuery";

function attempt(sequence: number, overrides: Record<string, unknown> = {}) {
  return {
    sequence,
    kind: "send",
    outcome: "failed",
    started_at: "2026-10-20T10:00:00Z",
    finished_at: "2026-10-20T10:00:03Z",
    ...overrides,
  };
}

function group(id: string, status: string, overrides: Record<string, unknown> = {}) {
  const { jobs = [], ...submissionOverrides } = overrides;
  const submission = {
    submission_id: id,
    plan_id: "plan-1",
    channel_account_key: "account-1",
    operation: "publish",
    listing_key: `listing-${id}`,
    status,
    sale_item: `SKU-${id}`,
    payload: { payload_schema_version: "mercado.publish.v1", payload_byte_length: 40, payload_sha256: "a".repeat(64), frozen_at: "2026-10-20T10:00:00Z" },
    attempt_count: status === "confirmed" || status === "queued" ? 0 : 1,
    latest_attempt: status === "confirmed" || status === "queued" ? null : attempt(1),
    created_at: "2026-10-20T09:55:00Z",
    updated_at: "2026-10-20T10:00:03Z",
    ...submissionOverrides,
  };
  return { submission, jobs: jobs as Array<Record<string, unknown>> };
}

function result(planId: string, groups: ReturnType<typeof group>[] = []) {
  return {
    data: {
      plan: {
        plan_id: planId,
        channel: "mercado",
        channel_account_key: "account-1",
        product_key: "product-real-key",
        status: "confirmed",
        content: { title: "Parka azul" },
        members: [{ internal_sku: "SKU-1", seller_sku: "seller-1", sale_identity: "sale-1", variant_key: "style/blue/M" }],
        created_at: "2026-10-20T09:50:00Z",
        updated_at: "2026-10-20T10:00:00Z",
      },
      media_preparation: null,
      progress: { submissions: groups.map((item) => ({
        ...item,
        submission: { ...item.submission, plan_id: planId },
      })) },
    },
  };
}

function response(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function mount(path = "/channel/plans/plan-1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Link to="/channel/plans/plan-2">Next plan</Link>
        <Routes><Route path="/channel/plans/:planId" element={<ChannelPlanResultPage />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ChannelPlanResultPage", () => {
  beforeEach(() => {
    document.head.innerHTML = '<meta name="app-actor" content="actor-1">';
  });
  afterEach(() => { vi.useRealTimers(); sessionStorage.clear(); });

  it.each([["paris", "category"], ["mercado", "submission"]] as const)("connects %s plans to the React recovery workflow when eligible", async (channel, recoveryKind) => {
    document.head.innerHTML += '<meta name="app-role" content="admin"><meta name="app-can-publish" content="1">';
    const payload = result("plan-1", [group("submission-1", "failed", {
      recovery: { can_resubmit: true, can_reconcile: true },
    })]);
    payload.data.plan.channel = channel;
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response(payload));
    if (channel === "paris") fetch.mockResolvedValueOnce(response({ data: { source_plan_id: "plan-1", units: [
        { source_submission_id: "submission-1", listing_key: "listing-submission-1", internal_skus: ["SKU-1"], status: "failed", eligible: true, unknown: false },
      ], active_recovery_plan_id: null } }));
    mount();
    await screen.findByRole("heading", { name: "发布恢复" });
    expect(fetch).toHaveBeenCalledTimes(channel === "paris" ? 2 : 1);
    if (recoveryKind === "category") expect(await screen.findByRole("button", { name: /创建所选恢复草稿/ })).toBeInTheDocument();
    else {
      expect(screen.getByRole("button", { name: "重新提交（生成新记录）" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "发起只读对账" })).toBeInTheDocument();
    }
    expect(screen.getByRole("link", { name: "返回该账号任务" })).toHaveAttribute("href", "/channel/accounts/account-1");
  });

  it.each(["publisher", "admin", "editor", "viewer", ""])("gates blocked clone for role %s", async (role) => {
    document.head.innerHTML += `<meta name="app-role" content="${role}">`;
    const payload = result("plan-1");
    payload.data.plan.status = "blocked_price_changed";
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response(payload));
    mount();
    await screen.findByRole("heading", { name: "Parka azul" });
    expect(Boolean(screen.queryByRole("button", { name: "克隆为新草稿并编辑" }))).toBe(["publisher", "admin"].includes(role));
  });

  it("honors an explicit capability denial and hides clone for other states", async () => {
    document.head.innerHTML += '<meta name="app-role" content="admin"><meta name="app-can-publish" content="0">';
    const payload = result("plan-1");
    payload.data.plan.status = "blocked_price_changed";
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response(payload)).mockResolvedValueOnce(response(result("plan-1")));
    mount();
    await screen.findByRole("heading", { name: "Parka azul" });
    expect(screen.queryByRole("button", { name: "克隆为新草稿并编辑" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "手动刷新状态" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("heading", { name: "克隆价格阻断计划" })).not.toBeInTheDocument());
  });

  it("clones once and exposes the editable new plan with its source", async () => {
    document.head.innerHTML += '<meta name="app-role" content="publisher"><meta name="csrf-token" content="synthetic">';
    const payload = result("plan-1");
    payload.data.plan.status = "blocked_price_changed";
    let resolveClone!: (value: Response) => void;
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response(payload))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveClone = resolve; }));
    mount();
    const button = await screen.findByRole("button", { name: "克隆为新草稿并编辑" });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(button).toBeDisabled();
    expect(fetch).toHaveBeenCalledTimes(2);
    const [url, request] = fetch.mock.calls[1]!;
    expect(String(url)).toContain("/api/v1/channel/plans");
    expect(request?.method).toBe("POST");
    expect(JSON.parse(String(request?.body))).toEqual({ clone_of_plan_id: "plan-1" });
    expect(new Headers(request?.headers).get("Idempotency-Key")).toBeTruthy();
    const cloned = result("plan-new");
    cloned.data.plan.status = "draft";
    await act(async () => resolveClone(response(cloned)));
    expect(await screen.findByRole("link", { name: "打开新草稿并编辑" })).toHaveAttribute("href", "/channel/plans/plan-new?clone_of_plan_id=plan-1");
    expect(screen.getByText(/已从 plan-1 创建新草稿/)).toBeInTheDocument();
    expect(screen.getByText(/新草稿会沿用原计划成员、售价和数量；请逐项核对当前值，必要时修改后再确认/)).toBeInTheDocument();
    expect(payload.data.plan.status).toBe("blocked_price_changed");
  });

  it("blocks cloning a stale result after refresh fails", async () => {
    document.head.innerHTML += '<meta name="app-role" content="admin">';
    const payload = result("plan-1");
    payload.data.plan.status = "blocked_price_changed";
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response(payload))
      .mockResolvedValueOnce(response({ error: { code: "internal_error" } }, 503));
    mount();
    await screen.findByRole("button", { name: "克隆为新草稿并编辑" });
    fireEvent.click(screen.getByRole("button", { name: "手动刷新状态" }));
    await screen.findByText(/状态暂未更新/);
    expect(screen.getByRole("button", { name: "克隆为新草稿并编辑" })).toBeDisabled();
  });

  it("reuses the pending idempotency key after remount when the clone result is uncertain", async () => {
    document.head.innerHTML += '<meta name="app-role" content="publisher"><meta name="csrf-token" content="synthetic">';
    const payload = result("plan-1");
    payload.data.plan.status = "blocked_price_changed";
    const cloned = result("plan-new");
    cloned.data.plan.status = "draft";
    const fetch = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(response(payload))
      .mockResolvedValueOnce(response({ error: { code: "internal_error" } }, 503))
      .mockResolvedValueOnce(response(payload))
      .mockResolvedValueOnce(response(cloned));

    const firstPage = mount();
    fireEvent.click(await screen.findByRole("button", { name: "克隆为新草稿并编辑" }));
    await screen.findByRole("alert");
    const firstPost = fetch.mock.calls[1]![1];
    const originalKey = new Headers(firstPost?.headers).get("Idempotency-Key");
    expect(originalKey).toBeTruthy();
    expect(sessionStorage.getItem("commerce-ops:channel-plan-clone:actor-1:plan-1")).toBe(originalKey);
    firstPage.unmount();

    mount();
    fireEvent.click(await screen.findByRole("button", { name: "用同一请求核对克隆结果" }));
    await screen.findByRole("link", { name: "打开新草稿并编辑" });
    const retryPost = fetch.mock.calls[3]![1];
    expect(new Headers(retryPost?.headers).get("Idempotency-Key")).toBe(originalKey);
    expect(sessionStorage.getItem("commerce-ops:channel-plan-clone:actor-1:plan-1")).toBeNull();
  });

  it("rejects a clone response for a different account", async () => {
    document.head.innerHTML += '<meta name="app-role" content="admin">';
    const payload = result("plan-1");
    payload.data.plan.status = "blocked_price_changed";
    const cloned = result("plan-new");
    cloned.data.plan.status = "draft";
    cloned.data.plan.channel_account_key = "other-account";
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response(payload)).mockResolvedValueOnce(response(cloned));
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "克隆为新草稿并编辑" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("克隆结果尚未确认");
    expect(screen.queryByRole("link", { name: "打开新草稿并编辑" })).not.toBeInTheDocument();
  });

  it.each([403, 503])("preserves the source and explains clone failure %s", async (status) => {
    document.head.innerHTML += '<meta name="app-role" content="admin">';
    const payload = result("plan-1");
    payload.data.plan.status = "blocked_price_changed";
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response(payload))
      .mockResolvedValueOnce(response({ error: { code: status === 403 ? "forbidden" : "internal_error" } }, status));
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "克隆为新草稿并编辑" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(status === 403 ? "当前账号没有执行此操作的权限" : "克隆结果尚未确认");
    expect(screen.getByRole("heading", { name: "Parka azul" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "打开新草稿并编辑" })).not.toBeInTheDocument();
    if (status === 503) expect(screen.getByRole("button", { name: "用同一请求核对克隆结果" })).toBeEnabled();
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("shows creation progress, groups shared failure causes, and separates description updates", async () => {
    const success = group("a", "succeeded", { sale_item: "SKU-1" });
    const failedA = group("b", "failed", { latest_attempt: attempt(2, { error_code: "http_400", http_status: 400, validation_errors: [{ type: "invalid_category", message: "Categoría no permitida", sku_seller: "SKU-b" }], validation_fields: ["category_id"] }) });
    const failedB = group("c", "failed", { latest_attempt: attempt(1, { error_code: "http_400", http_status: 400, validation_errors: [{ type: "invalid_category", message: "Categoría no permitida", sku_seller: "SKU-c" }] }) });
    const queued = group("d", "queued", { latest_attempt: null, attempt_count: 0, jobs: [{ job_id: "job-1", submission_id: "d", status: "pending" }] });
    const unknown = group("e", "future_state", { latest_attempt: null });
    const description = group("f", "failed", {
      operation: "update",
      payload: { payload_schema_version: "mercado.item-description.v1" },
      sale_item: "Parka-M",
      latest_attempt: attempt(1, { error_code: "description_update_failed", validation_message: "Descripción falló" }),
    });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response(result("plan-1", [success, failedA, failedB, queued, unknown, description])));

    mount();

    expect(await screen.findByRole("heading", { name: "Parka azul" })).toBeInTheDocument();
    expect(screen.getByText("product-real-key")).toBeInTheDocument();
    expect(screen.getByText("account-1")).toBeInTheDocument();
    expect(screen.getByText("任务已成功处理")).toBeInTheDocument();
    expect(screen.getByText("未知状态（future_state）")).toBeInTheDocument();
    expect(screen.getByText("2 项")).toBeInTheDocument();
    expect(screen.getByText("描述补写与商品创建分开记录；其失败不计入发布创建失败。")).toBeInTheDocument();
    const progress = screen.getAllByRole("region", { name: "逐项发布任务" })[0]!;
    expect(within(progress).getByText("远端创建成功；审核状态尚未查询")).toBeInTheDocument();
    expect(screen.getByText("款式/规格键：style/blue/M")).toBeInTheDocument();
    expect(screen.getByText("后台任务排队中")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /旧版/ })).not.toBeInTheDocument();
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0]!;
    expect(init?.method).toBe("GET");
    expect(vi.mocked(globalThis.fetch).mock.calls.every(([, request]) => request?.method === "GET")).toBe(true);
  });

  it("returns from a plan result to its own channel account task list", async () => {
    const payload = result("plan-1");
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response(payload));
    mount();
    await screen.findByRole("heading", { name: "Parka azul" });
    expect(screen.getByRole("link", { name: "返回该账号任务" })).toHaveAttribute("href", "/channel/accounts/account-1");
  });

  it("keeps the last successful result after a temporary server failure", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(response(result("plan-1", [group("ok", "succeeded")])) )
      .mockResolvedValueOnce(response({ error: { code: "internal_error" } }, 503));
    mount();
    expect(await screen.findByRole("heading", { name: "Parka azul" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "手动刷新状态" }));
    expect(await screen.findByText(/状态暂未更新/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Parka azul" })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("hides cached plan data immediately when access is revoked", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(response(result("plan-1", [group("ok", "succeeded")])) )
      .mockResolvedValueOnce(response({ error: { code: "forbidden" } }, 403));
    mount();
    expect(await screen.findByRole("heading", { name: "Parka azul" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "手动刷新状态" }));
    expect(await screen.findByRole("heading", { name: "计划结果暂时无法读取" })).toBeInTheDocument();
    expect(screen.getByText("当前账号没有执行此操作的权限。")).toBeInTheDocument();
    expect(screen.queryByText("product-real-key")).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Parka azul" })).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("does not merge distinct validation failures that share HTTP 400", async () => {
    const first = group("first", "failed", { latest_attempt: attempt(1, { error_code: "http_400", validation_errors: [{ type: "invalid_price", message: "价格无效" }] }) });
    const second = group("second", "failed", { latest_attempt: attempt(1, { error_code: "http_400", validation_errors: [{ type: "invalid_category", message: "类目无效" }] }) });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response(result("plan-1", [first, second])));
    mount();
    expect(await screen.findAllByText("invalid_price：价格无效")).toHaveLength(2);
    expect(screen.getAllByText("invalid_category：类目无效")).toHaveLength(2);
    expect(screen.getAllByText("1 项")).toHaveLength(2);
  });

  it("clears the previous plan while the next plan is loading", async () => {
    let resolveNext: ((value: Response) => void) | undefined;
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(response(result("plan-1")))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveNext = resolve; }));
    mount();
    expect(await screen.findByRole("heading", { name: "Parka azul" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Next plan" }));
    expect(await screen.findByText("正在读取计划结果…")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Parka azul" })).not.toBeInTheDocument();
    await waitFor(() => expect(fetchMock.mock.calls[1]?.[0]?.toString()).toContain("/api/v1/channel/plans/plan-2"));
    await act(async () => resolveNext?.(response(result("plan-2"))));
    expect(await screen.findByRole("heading", { name: "Parka azul" })).toBeInTheDocument();
  });

  it("renders untrusted strings as text and never interprets them as markup", async () => {
    const unsafe = group("x", "failed", {
      sale_item: "<img src=x onerror=alert(1)>",
      latest_attempt: attempt(1, { error_code: "bad_input", validation_message: "<script>alert(1)</script>" }),
    });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response(result("plan-1", [unsafe])));
    mount();
    expect(await screen.findAllByText("<img src=x onerror=alert(1)>")).toHaveLength(2);
    expect(screen.getAllByText("<script>alert(1)</script>")).toHaveLength(3);
    expect(document.querySelector("img, script")).toBeNull();
  });

  it("stops polling when all create tasks are terminal and polls while a task is queued", async () => {
    expect(planHasWorkInProgress({ progress: { submissions: [
      { submission: { status: "succeeded" }, jobs: [{ status: "succeeded" }] },
    ] } })).toBe(false);
    expect(planHasWorkInProgress({ progress: { submissions: [
      { submission: { status: "queued" }, jobs: [{ status: "pending" }] },
    ] } })).toBe(true);

    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(response(result("plan-1", [group("done", "succeeded")])));
    mount();
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(45_000); });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("refreshes a queued task every fifteen seconds", async () => {
    vi.useFakeTimers();
    const queued = group("queued", "queued", { latest_attempt: null, attempt_count: 0 });
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(response(result("plan-1", [queued])));
    mount();
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("rejects a response whose progress belongs to another account or plan", async () => {
    const foreign = group("foreign", "succeeded", { channel_account_key: "other-account" });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response(result("plan-1", [foreign])));
    mount();
    expect(await screen.findByRole("heading", { name: "计划结果暂时无法读取" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Parka azul" })).not.toBeInTheDocument();
  });
});
