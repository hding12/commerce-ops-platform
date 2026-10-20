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
  afterEach(() => vi.useRealTimers());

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
    expect(screen.getByRole("link", { name: "返回旧版同计划页面" })).toHaveAttribute("href", "/channel/plans/plan-1");
    const [, init] = vi.mocked(globalThis.fetch).mock.calls[0]!;
    expect(init?.method).toBe("GET");
    expect(vi.mocked(globalThis.fetch).mock.calls.every(([, request]) => request?.method === "GET")).toBe(true);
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
