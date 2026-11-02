import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChannelRecoverySection } from "./ChannelRecoverySection";

function response(data: unknown, status = 200) { return new Response(JSON.stringify({ data }), { status, headers: { "content-type": "application/json" } }); }
function errorResponse(code: string, status: number) { return new Response(JSON.stringify({ error: { code } }), { status, headers: { "content-type": "application/json" } }); }
const units = [
  { source_submission_id: "s-ok", listing_key: "listing-ok", internal_skus: ["SKU-A"], status: "failed", eligible: true, reason: null, unknown: false, associated_recovery_plan_id: null },
  { source_submission_id: "s-queued", listing_key: "listing-queued", internal_skus: ["SKU-B"], status: "queued", eligible: true, reason: null, unknown: false, associated_recovery_plan_id: null },
  { source_submission_id: "s-succeeded", listing_key: "listing-success", status: "succeeded", eligible: true, reason: "status_not_recoverable", unknown: false, associated_recovery_plan_id: null },
  { source_submission_id: "s-sending", listing_key: "listing-sending", status: "sending", eligible: false, reason: "sending", unknown: false, associated_recovery_plan_id: null },
  { source_submission_id: "s-associated", listing_key: "listing-associated", status: "failed", eligible: true, reason: "already_associated", unknown: false, associated_recovery_plan_id: "recovery-active" },
];
function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><MemoryRouter><ChannelRecoverySection planId="source-1" accountKey="account-1" productKey="product-1" disabled={false} /></MemoryRouter></QueryClientProvider>);
}

describe("ChannelRecoverySection", () => {
  beforeEach(() => { sessionStorage.clear(); document.head.innerHTML = '<meta name="app-actor" content="actor-1"><meta name="app-role" content="publisher"><meta name="csrf-token" content="fake">'; });
  afterEach(() => { vi.restoreAllMocks(); sessionStorage.clear(); });

  it("selects only eligible units and submits the explicit subset with an idempotency key", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response({ source_plan_id: "source-1", units }))
      .mockResolvedValueOnce(response({ plan: { plan_id: "recovery-1", status: "draft", channel_account_key: "account-1", product_key: "product-1" } }))
      .mockResolvedValueOnce(response({ source_plan_id: "source-1", source_changed_since_draft: false, differences: [
        { field: "category", label: "类目", before: "old", after: "new" },
        { field: "members", label: "SKU/价格/数量/媒体", before: [{ internal_sku: "SKU-A" }], after: [{ internal_sku: "SKU-B" }] },
      ] }));
    mount();
    const first = await screen.findByRole("checkbox", { name: /listing-ok/ });
    const queued = screen.getByRole("checkbox", { name: /listing-queued/ });
    expect(first).toBeChecked(); expect(queued).toBeChecked();
    expect(screen.getByRole("checkbox", { name: /listing-success/ })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: /listing-sending/ })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: /listing-associated/ })).toBeDisabled();
    fireEvent.click(queued);
    fireEvent.click(screen.getByRole("button", { name: "创建恢复草稿" }));
    await screen.findByText(/恢复草稿差异/);
    const post = fetch.mock.calls[1]![1]!;
    expect(JSON.parse(String(post.body))).toEqual({ submission_ids: ["s-ok"] });
    expect(new Headers(post.headers).get("Idempotency-Key")).toMatch(/.+/);
    expect(await screen.findByText("old")).toBeInTheDocument(); expect(screen.getByText("new")).toBeInTheDocument();
    expect(screen.getByText(/"internal_sku": "SKU-A"/)).toBeInTheDocument();
    expect(screen.getByText(/"internal_sku": "SKU-B"/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看 React 结果页" })).toHaveAttribute("href", "/channel/plans/recovery-1");
    expect(screen.getByRole("link", { name: "继续编辑并前往最终确认" })).toHaveAttribute("href", "/channel/plans/recovery-1");
    expect(String(fetch.mock.calls[1]![0])).toContain("/source-1/recovery");
    expect(String(fetch.mock.calls[2]![0])).toContain("/recovery-1/recovery-preview");
    expect(fetch.mock.calls.some(([url, init]) => init?.method === "POST" && String(url).includes("confirm"))).toBe(false);
  });

  it("blocks continuation if the preview says the source changed", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response({ source_plan_id: "source-1", units: [units[0]] }))
      .mockResolvedValueOnce(response({ plan: { plan_id: "recovery-1", status: "draft", channel_account_key: "account-1", product_key: "product-1" } }))
      .mockResolvedValueOnce(response({ source_changed_since_draft: true, differences: [] }));
    mount(); fireEvent.click(await screen.findByRole("button", { name: "创建恢复草稿" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/来源计划.*已变化/);
    expect(screen.getByText("继续编辑并前往最终确认")).toHaveAttribute("aria-disabled", "true");
  });

  it("offers the active recovery draft instead of allowing another create", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response({ source_plan_id: "source-1", active_recovery_plan_id: "recovery-active", units }))
      .mockResolvedValueOnce(response({ source_changed_since_draft: false, differences: [{ field: "title", label: "标题", before: "旧标题", after: "新标题" }] }));
    mount();
    expect(await screen.findByRole("link", { name: "查看 React 结果" })).toHaveAttribute("href", "/channel/plans/recovery-active");
    expect(screen.getByRole("button", { name: "创建恢复草稿" })).toBeDisabled();
    expect(await screen.findByText("旧标题")).toBeInTheDocument();
    expect(screen.getByText("新标题")).toBeInTheDocument();
  });

  it("does not expose create controls to editors", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="actor-1"><meta name="app-role" content="editor">';
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response({ source_plan_id: "source-1", units: [units[0]] }));
    mount();
    await screen.findByText("当前角色不能准备恢复草稿。");
    expect(screen.queryByRole("button", { name: "创建恢复草稿" })).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /listing-ok/ })).toBeInTheDocument();
  });

  it("honors explicit app-can-publish denial for publisher", async () => {
    document.head.innerHTML += '<meta name="app-can-publish" content="0">';
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response({ source_plan_id: "source-1", units: [units[0]] }));
    mount();
    await screen.findByText("当前角色不能准备恢复草稿。");
    expect(screen.queryByRole("button", { name: "创建恢复草稿" })).not.toBeInTheDocument();
  });

  it("offers a GET-only retry when recovery eligibility cannot be read", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(errorResponse("internal_error", 503))
      .mockResolvedValueOnce(response({ source_plan_id: "source-1", units: [units[0]] }));
    mount();
    await screen.findByRole("alert");
    fireEvent.click(screen.getByRole("button", { name: "重新读取恢复资格" }));
    expect(await screen.findByRole("checkbox", { name: /listing-ok/ })).toBeInTheDocument();
    expect(fetch.mock.calls).toHaveLength(2);
    expect(fetch.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
  });

  it("keeps the exact key and selected ids after an ambiguous response", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response({ source_plan_id: "source-1", units: [units[0]] }))
      .mockResolvedValueOnce(errorResponse("internal_error", 503))
      .mockResolvedValueOnce(response({ source_plan_id: "source-1", units: [units[0]] }))
      .mockResolvedValueOnce(errorResponse("internal_error", 503));
    const { unmount } = mount();
    fireEvent.click(await screen.findByRole("button", { name: "创建恢复草稿" }));
    await screen.findByRole("alert");
    const intent = JSON.parse(sessionStorage.getItem("commerce-ops:paris-recovery:actor-1:source-1")!);
    expect(intent.ids).toEqual(["s-ok"]);
    unmount(); mount();
    fireEvent.click(await screen.findByRole("button", { name: "用同一请求键核对创建结果" }));
    await screen.findByRole("alert");
    expect(fetch.mock.calls[1]![1]?.body).toBe(fetch.mock.calls[3]![1]?.body);
    expect(new Headers(fetch.mock.calls[1]![1]?.headers).get("Idempotency-Key")).toBe(new Headers(fetch.mock.calls[3]![1]?.headers).get("Idempotency-Key"));
  });

  it("clears the intent after a definite 4xx and rereads eligibility for a fresh request", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response({ source_plan_id: "source-1", units: [units[0]] }))
      .mockResolvedValueOnce(errorResponse("invalid_state", 409))
      .mockResolvedValueOnce(response({ source_plan_id: "source-1", units: [units[0]] }))
      .mockResolvedValueOnce(response({ plan: { plan_id: "recovery-new", status: "draft", channel_account_key: "account-1", product_key: "product-1" } }))
      .mockResolvedValueOnce(response({ source_changed_since_draft: false, differences: [] }));
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "创建恢复草稿" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(3));
    expect(sessionStorage.getItem("commerce-ops:paris-recovery:actor-1:source-1")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "创建恢复草稿" }));
    await screen.findByText(/恢复草稿差异/);
    const firstKey = new Headers(fetch.mock.calls[1]![1]?.headers).get("Idempotency-Key");
    const nextKey = new Headers(fetch.mock.calls[3]![1]?.headers).get("Idempotency-Key");
    expect(nextKey).toBeTruthy(); expect(nextKey).not.toBe(firstKey);
  });
});
