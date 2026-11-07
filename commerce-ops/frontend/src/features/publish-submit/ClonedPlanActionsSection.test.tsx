import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { intentStorageKey } from "./submitModel";
import { ApiError } from "../../shared/api/client";

const api = vi.hoisted(() => ({ getPlan: vi.fn(), getRecoveryPreview: vi.fn(), preparePlanMedia: vi.fn(), retryFailedPlanMedia: vi.fn(), confirmPlan: vi.fn() }));
vi.mock("./submitApi", () => api);
import { ClonedPlanActionsSection } from "./ClonedPlanActionsSection";

const currentPlan = (status = "draft", channel = "mercado_libre") => ({
  plan_id: "clone-1", status, channel, channel_account_key: "account-1", product_key: "product-1", source_revision_id: "revision-1",
  listing_mode: "one_listing_per_sku", members: [{ internal_sku: "SKU-1", price_clp: 18000, publish_quantity: 2 }],
  content: { title: "Test", category_id: "category-1", attributes: {} }, hero_version_refs: ["hero-1"],
});
const media = (ready: boolean) => ({ plan_id: "clone-1", overall_ready: ready, total: 2, missing: ready ? 0 : 1, pending: 0, failed: 0, unknown: 0, retryable_failed: 0, retry_token: "" });
const props = (overrides: Record<string, unknown> = {}) => ({
  planId: "clone-1", channel: "mercado_libre", accountKey: "account-1", productKey: "product-1", revisionId: "revision-1",
  actor: "publisher-1", role: "Publisher", canStart: true, ...overrides,
});

describe("ClonedPlanActionsSection", () => {
  beforeEach(() => {
    sessionStorage.clear();
    document.head.innerHTML = '<meta name="csrf-token" content="synthetic-csrf">';
    api.getPlan.mockReset().mockResolvedValue({ plan: currentPlan(), media_preparation: media(false) });
    api.getRecoveryPreview.mockReset();
    api.preparePlanMedia.mockReset().mockResolvedValue(media(true));
    api.retryFailedPlanMedia.mockReset();
    api.confirmPlan.mockReset().mockResolvedValue({ plan: currentPlan("confirmed") });
  });

  it("requires explicit media preparation and READY before confirm, using exact existing endpoints", async () => {
    render(<ClonedPlanActionsSection {...props()} />);
    await screen.findByText("clone-1");
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "明确准备渠道图片" }));
    await waitFor(() => expect(api.preparePlanMedia).toHaveBeenCalledOnce());
    expect(api.preparePlanMedia).toHaveBeenCalledWith("clone-1", expect.any(String));
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "确认并提交发布任务" }));
    await waitFor(() => expect(api.confirmPlan).toHaveBeenCalledOnce());
    expect(api.confirmPlan).toHaveBeenCalledWith("clone-1", { action: "confirm" }, expect.any(String));
    expect(api.getPlan).toHaveBeenCalledWith("clone-1", expect.any(AbortSignal));
  });

  it("blocks new writes until the cloned prices are explicitly reviewed and saved", async () => {
    render(<ClonedPlanActionsSection {...props({ canStart: false })} />);
    await screen.findByText("clone-1");
    expect(screen.getByRole("button", { name: "明确准备渠道图片" })).toBeDisabled();
    expect(api.preparePlanMedia).not.toHaveBeenCalled();
    expect(api.confirmPlan).not.toHaveBeenCalled();
  });

  it("after UNKNOWN reads server status and only replays the original confirm key/body", async () => {
    const key = intentStorageKey("publisher-1", "clone:clone-1", "clone-1", "confirm-plan");
    const intent = { action: "confirm-plan", key: "original-confirm-key", body: { action: "confirm" }, planId: "clone-1", status: "unknown" as const };
    sessionStorage.setItem(key, JSON.stringify(intent));
    api.getPlan.mockResolvedValueOnce({ plan: currentPlan(), media_preparation: media(true) })
      .mockResolvedValueOnce({ plan: currentPlan(), media_preparation: media(true) })
      .mockResolvedValueOnce({ plan: currentPlan("queued"), media_preparation: media(true) });
    api.confirmPlan.mockRejectedValueOnce(new TypeError("connection dropped"));

    render(<ClonedPlanActionsSection {...props()} />);
    await screen.findByRole("button", { name: "核对原请求" });
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.confirmPlan).toHaveBeenCalledOnce());
    expect(api.confirmPlan).toHaveBeenCalledWith("clone-1", intent.body, intent.key);
    await waitFor(() => expect(screen.getByText(/服务器核对：计划排队中/)).toBeInTheDocument());
    expect(sessionStorage.getItem(key)).toBeNull();
    expect(api.getPlan).toHaveBeenCalledTimes(3); // initial load, pre-replay read, post-confirm read
  });

  it("does not replay an UNKNOWN confirm when GET shows the plan already left draft", async () => {
    const key = intentStorageKey("publisher-1", "clone:clone-1", "clone-1", "confirm-plan");
    sessionStorage.setItem(key, JSON.stringify({ action: "confirm-plan", key: "original-key", body: { action: "confirm" }, planId: "clone-1", status: "unknown" }));
    api.getPlan.mockResolvedValue({ plan: currentPlan("queued"), media_preparation: media(true) });
    render(<ClonedPlanActionsSection {...props()} />);
    fireEvent.click(await screen.findByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.getPlan).toHaveBeenCalledTimes(2));
    expect(api.confirmPlan).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("unlocks a definitive checks_failed response only after reading failed validation for the same draft", async () => {
    const failedPlan = { ...currentPlan(), validation: [{ check: "prices_set", ok: false, message: "CAL-0001-STD 售价与计划不一致" }] };
    api.getPlan.mockResolvedValueOnce({ plan: currentPlan(), media_preparation: media(true) })
      .mockResolvedValueOnce({ plan: failedPlan, media_preparation: media(true) });
    api.confirmPlan.mockRejectedValueOnce(new ApiError({
      code: "invalid_state", status: 409, reason: "checks_failed", field: "validation",
      message: "safe generic error",
    })).mockResolvedValueOnce({ plan: currentPlan("confirmed") });
    render(<ClonedPlanActionsSection {...props()} />);

    const confirm = await screen.findByRole("button", { name: "确认并提交发布任务" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);

    expect(await screen.findByText("CAL-0001-STD 售价与计划不一致")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "恢复未确认的克隆计划请求" })).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("确认未提交");
    expect(confirm).toBeEnabled();
    const firstKey = api.confirmPlan.mock.calls[0]?.[2];
    fireEvent.click(confirm);
    await waitFor(() => expect(api.confirmPlan).toHaveBeenCalledTimes(2));
    expect(api.confirmPlan.mock.calls[1]?.[2]).not.toBe(firstKey);
  });

  it("keeps cloned confirm UNKNOWN when the checks_failed plan read is unavailable", async () => {
    api.getPlan.mockResolvedValueOnce({ plan: currentPlan(), media_preparation: media(true) })
      .mockRejectedValueOnce(new Error("GET unavailable"));
    api.confirmPlan.mockRejectedValueOnce(new ApiError({
      code: "invalid_state", status: 409, reason: "checks_failed", message: "safe generic error",
    }));
    render(<ClonedPlanActionsSection {...props()} />);

    const confirm = await screen.findByRole("button", { name: "确认并提交发布任务" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);

    expect(await screen.findByRole("group", { name: "恢复未确认的克隆计划请求" })).toBeInTheDocument();
    expect(confirm).toBeDisabled();
    expect(api.confirmPlan).toHaveBeenCalledOnce();
  });

  it("keeps cloned checks_failed UNKNOWN when read-back reports a non-draft plan", async () => {
    api.getPlan.mockResolvedValueOnce({ plan: currentPlan(), media_preparation: media(true) })
      .mockResolvedValueOnce({ plan: currentPlan("confirmed"), media_preparation: media(true) });
    api.confirmPlan.mockRejectedValueOnce(new ApiError({
      code: "invalid_state", status: 409, reason: "checks_failed", message: "safe generic error",
    }));
    render(<ClonedPlanActionsSection {...props()} />);

    const confirm = await screen.findByRole("button", { name: "确认并提交发布任务" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);

    expect(await screen.findByRole("group", { name: "恢复未确认的克隆计划请求" })).toBeInTheDocument();
    expect(screen.getByText("该计划当前只读，可在计划结果页查看执行进度。")).toBeInTheDocument();
    expect(api.confirmPlan).toHaveBeenCalledOnce();
  });

  it("recovers UNKNOWN media preparation only after GET and with the original key", async () => {
    api.preparePlanMedia.mockRejectedValueOnce(new TypeError("connection dropped"));
    api.getPlan.mockResolvedValueOnce({ plan: currentPlan(), media_preparation: media(false) })
      .mockResolvedValueOnce({ plan: currentPlan(), media_preparation: null })
      .mockResolvedValueOnce({ plan: currentPlan(), media_preparation: media(false) });
    render(<ClonedPlanActionsSection {...props()} />);
    await screen.findByText("共 2 项 · 缺失 1 · 准备中 0 · 失败 0 · 未知 0");
    fireEvent.click(screen.getByRole("button", { name: "明确准备渠道图片" }));
    await screen.findByRole("button", { name: "核对原请求" });
    const key = intentStorageKey("publisher-1", "clone:clone-1", "clone-1", "prepare-media");
    const intent = JSON.parse(sessionStorage.getItem(key) || "null") as { key: string; body: unknown };
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.preparePlanMedia).toHaveBeenCalledTimes(2));
    expect(api.getPlan).toHaveBeenCalledTimes(3); // initial load, post-UNKNOWN read, recovery read
    expect(api.preparePlanMedia.mock.calls[0]).toEqual(api.preparePlanMedia.mock.calls[1]);
    expect(api.preparePlanMedia).toHaveBeenLastCalledWith("clone-1", intent.key);
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("ignores a late plan read from the previous actor and account context", async () => {
    let resolveOld!: (value: { plan: ReturnType<typeof currentPlan>; media_preparation: ReturnType<typeof media> }) => void;
    api.getPlan.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }))
      .mockResolvedValueOnce({ plan: { ...currentPlan(), channel_account_key: "account-2" }, media_preparation: media(false) });
    const Guarded = (input: ReturnType<typeof props>) => <ClonedPlanActionsSection
      key={JSON.stringify([input.actor, input.planId, input.channel, input.accountKey, input.productKey, input.revisionId])} {...input} />;
    const view = render(<Guarded {...props()} />);
    view.rerender(<Guarded {...props({ actor: "publisher-2", accountKey: "account-2" })} />);
    await screen.findByText("account-2");
    await act(async () => { resolveOld({ plan: currentPlan("queued"), media_preparation: media(true) }); });
    expect(screen.getByText("account-2")).toBeInTheDocument();
    expect(screen.queryByText("排队中")).not.toBeInTheDocument();
    expect(api.preparePlanMedia).not.toHaveBeenCalled();
  });
});
