import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import { ApiError } from "../../shared/api/client";

const api = vi.hoisted(() => ({
  getPlan: vi.fn(), createPlan: vi.fn(), updatePlan: vi.fn(), linkDraft: vi.fn(),
  preparePlanMedia: vi.fn(), retryFailedPlanMedia: vi.fn(), confirmPlan: vi.fn(), getRecoveryPreview: vi.fn(), getSubmitDraft: vi.fn(),
  loadSubmitAccountModel: vi.fn(), loadSubmitPackaging: vi.fn(),
}));
vi.mock("./submitApi", () => api);
import { PublishSubmitSection } from "./PublishSubmitSection";

const plan = {
  plan_id: "channel.plan-123", status: "draft", channel: "mercado_libre",
  channel_account_key: "account-1", product_key: "product-1", source_revision_id: "revision-1",
  listing_mode: "one_listing_per_sku", members: [], content: {}, hero_version_refs: [],
};
const snapshot = {
  version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-1",
  categoryId: "category-1", listingMode: "one_listing_per_sku", title: "Abrigo", description: "",
  selected: [{ internal_sku: "sku-1", variant_key: "variant-1", price: "12000", qty: "1", units: "1" }],
} as PublishDraftSnapshot;

function props(overrides: Record<string, unknown> = {}) {
  return {
    snapshot, draftId: "draft-1", draftVersion: 4, role: "Publisher", channel: "mercado_libre",
    onChange: vi.fn(), onPersist: vi.fn(async () => ({ version: 5 })), onLinked: vi.fn(),
    ...overrides,
  };
}

describe("PublishSubmitSection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    document.head.innerHTML = '<meta name="app-actor" content="publisher-1">';
    api.createPlan.mockResolvedValue({ plan });
    api.updatePlan.mockResolvedValue({ plan });
    api.linkDraft.mockResolvedValue({ draft_id: "draft-1", plan_id: plan.plan_id });
    api.getPlan.mockResolvedValue({ plan, media_preparation: null });
    api.getSubmitDraft.mockResolvedValue({ draft_id: "draft-1", version: 5, plan_id: null });
    api.loadSubmitAccountModel.mockResolvedValue("legacy");
    api.getRecoveryPreview.mockRejectedValue(new Error("not recovery"));
    api.preparePlanMedia.mockResolvedValue({ plan_id: plan.plan_id, overall_ready: true, total: 2, missing: 0, pending: 0, failed: 0, unknown: 0 });
    api.retryFailedPlanMedia.mockResolvedValue({ plan_id: plan.plan_id, overall_ready: true, total: 2, missing: 0, pending: 0, failed: 0, unknown: 0 });
    api.confirmPlan.mockResolvedValue({ plan: { ...plan, status: "confirmed" } });
  });

  it("shows the backend validation reason rather than only a generic error", async () => {
    api.getPlan.mockResolvedValue({ plan: { ...plan, validation: [{ check: "prices_set", ok: false, message: "SKU-A 售价与计划不一致" }] } });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    expect(await screen.findByText("SKU-A 售价与计划不一致")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "服务端发布校验" })).toHaveTextContent("未通过");
  });

  it("clears unknown recovery when the server confirms the plan after a lost response", async () => {
    api.getPlan.mockResolvedValue({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    const confirm = await screen.findByRole("button", { name: "确认并提交发布任务" });
    await waitFor(() => expect(confirm).toBeEnabled());
    api.confirmPlan.mockRejectedValueOnce(new Error("response lost"));
    api.getPlan.mockResolvedValue({ plan: { ...plan, status: "confirmed" } });
    fireEvent.click(confirm);
    await screen.findByText(/已从服务器读取/);
    expect(screen.queryByRole("group", { name: "恢复未确认的请求" })).not.toBeInTheDocument();
    expect(api.confirmPlan).toHaveBeenCalledOnce();
  });

  it("persists the exact draft intent before create and links with the returned CAS version", async () => {
    const p = props();
    render(<PublishSubmitSection {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "保存计划并关联草稿" }));
    await waitFor(() => expect(api.linkDraft).toHaveBeenCalledOnce());
    expect(p.onPersist).toHaveBeenCalledOnce();
    expect(p.onPersist).toHaveBeenCalledWith(expect.not.objectContaining({ publishSubmitIntent: expect.anything() }));
    expect(api.createPlan).toHaveBeenCalledOnce();
    expect(api.createPlan.mock.calls[0]?.[0]).toMatchObject({
      members: [{ internal_sku: "sku-1", variant_key: "variant-1", price_clp: 12000 }],
    });
    expect(api.linkDraft.mock.calls[0]?.[0]).toMatchObject({ draftId: "draft-1", expectedVersion: 5, planId: plan.plan_id });
    expect(p.onLinked).toHaveBeenCalledWith(plan.plan_id);
    expect(api.preparePlanMedia).not.toHaveBeenCalled();
    expect(api.confirmPlan).not.toHaveBeenCalled();
  });

  it("requires a separate media preparation before confirm and keeps confirmed plans read-only", async () => {
    api.getPlan.mockResolvedValue({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: false, total: 1, missing: 1 } });
    const p = props({ planId: plan.plan_id });
    render(<PublishSubmitSection {...p} />);
    await waitFor(() => expect(api.getPlan).toHaveBeenCalledWith(plan.plan_id, expect.anything()));
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "明确准备渠道图片" }));
    await waitFor(() => expect(api.preparePlanMedia).toHaveBeenCalledOnce());
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeEnabled();
    api.getPlan.mockResolvedValue({ plan: { ...plan, status: "confirmed" }, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    fireEvent.click(screen.getByRole("button", { name: "确认并提交发布任务" }));
    await waitFor(() => expect(api.confirmPlan).toHaveBeenCalledOnce());
    expect(api.confirmPlan.mock.calls[0]?.[1]).toEqual({ action: "confirm" });
    expect(p.onPersist).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole("button", { name: "确认并提交发布任务" })).not.toBeInTheDocument());
  });

  it("does not send a plan write when draft CAS persistence did not succeed", async () => {
    const p = props({ onPersist: vi.fn(async () => null) });
    render(<PublishSubmitSection {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "保存计划并关联草稿" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("已停止发送计划请求"));
    expect(api.createPlan).not.toHaveBeenCalled();
    expect(api.linkDraft).not.toHaveBeenCalled();
  });

  it("freezes plan creation after an unknown response until the original request is checked", async () => {
    api.createPlan.mockRejectedValueOnce(new Error("network uncertain"));
    render(<PublishSubmitSection {...props()} />);
    fireEvent.click(screen.getByRole("button", { name: "保存计划并关联草稿" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument());
    const save = screen.getByRole("button", { name: "保存计划并关联草稿" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(api.createPlan).toHaveBeenCalledOnce();
  });

  it("checks the draft version before replaying an uncertain link CAS", async () => {
    api.linkDraft.mockRejectedValueOnce(new Error("network uncertain"));
    api.getSubmitDraft.mockResolvedValue({ draft_id: "draft-1", version: 8, plan_id: null });
    const p = props();
    render(<PublishSubmitSection {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "保存计划并关联草稿" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("CAS 条件失效"));
    expect(api.getSubmitDraft).toHaveBeenCalledOnce();
    expect(api.linkDraft).toHaveBeenCalledOnce();
    expect(p.onLinked).not.toHaveBeenCalled();
  });

  it("reloads the linked plan by the saved intent identity before recovering a draft link", async () => {
    api.linkDraft.mockRejectedValueOnce(new Error("network uncertain"));
    const p = props();
    const first = render(<PublishSubmitSection {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "保存计划并关联草稿" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument());
    first.unmount();

    api.linkDraft.mockResolvedValue({ draft_id: "draft-1", plan_id: plan.plan_id });
    api.getSubmitDraft.mockResolvedValue({ draft_id: "draft-1", version: 5, plan_id: null });
    render(<PublishSubmitSection {...props()} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.linkDraft).toHaveBeenCalledTimes(2));
    expect(api.getPlan).toHaveBeenCalledWith(plan.plan_id, undefined);
    expect(api.linkDraft.mock.calls[1]?.[0]).toMatchObject({ planId: plan.plan_id, expectedVersion: 5 });
  });

  it("blocks Paris confirmation until recovery eligibility is checked and allows read-only retry after failure", async () => {
    api.getPlan.mockResolvedValue({ plan: { ...plan, channel: "paris" }, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    api.getRecoveryPreview.mockRejectedValueOnce(new Error("preview unavailable"))
      .mockRejectedValueOnce(new ApiError({ code: "not_found", reason: "not_recovery_plan", message: "not a recovery plan" }));
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, channel: "paris" })} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "只读重试资格核对" })).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "只读重试资格核对" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeEnabled());
  });

  it("keeps Paris confirmation disabled while the initial recovery preview is pending", async () => {
    let resolvePreview!: (value: Record<string, unknown>) => void;
    api.getPlan.mockResolvedValue({ plan: { ...plan, channel: "paris" }, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    api.getRecoveryPreview.mockReturnValue(new Promise((resolve) => { resolvePreview = resolve; }));
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, channel: "paris" })} />);
    await waitFor(() => expect(api.getRecoveryPreview).toHaveBeenCalledOnce());
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled();
    resolvePreview({});
    await waitFor(() => expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled());
  });

  it("freezes new writes while an earlier media request is unknown", async () => {
    api.getPlan.mockResolvedValue({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: false, total: 1, missing: 1 } });
    api.preparePlanMedia.mockRejectedValue(new Error("network uncertain"));
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "明确准备渠道图片" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "明确准备渠道图片" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument());
    const prepare = screen.getByRole("button", { name: "明确准备渠道图片" });
    expect(prepare).toBeDisabled();
    fireEvent.click(prepare);
    expect(api.preparePlanMedia).toHaveBeenCalledOnce();
  });

  it("fails closed for writes when the actor identity is missing", async () => {
    document.head.innerHTML = "";
    api.getPlan.mockResolvedValue({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: true, total: 1 } });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    await waitFor(() => expect(screen.getByText("无法核对当前操作身份；发布写入已禁用，请刷新登录状态后重试。")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "确认并提交发布任务" }));
    expect(api.confirmPlan).not.toHaveBeenCalled();
  });

  it("GET-checks an unknown confirm before replaying the same request key", async () => {
    api.getPlan.mockResolvedValue({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: true, total: 1 } });
    api.confirmPlan.mockRejectedValueOnce(new Error("network uncertain")).mockResolvedValue({ plan });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "确认并提交发布任务" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled();
    const originalKey = api.confirmPlan.mock.calls[0]?.[2];
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.confirmPlan).toHaveBeenCalledTimes(2));
    expect(api.confirmPlan.mock.calls[1]?.[2]).toBe(originalKey);
    expect(api.getPlan.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("uses retry_failed only for eligible FAILED media and blocks UNKNOWN media", async () => {
    const retryToken = "a".repeat(64);
    api.getPlan.mockResolvedValue({ plan, media_preparation: {
      plan_id: plan.plan_id, overall_ready: false, total: 2, missing: 0, pending: 0, failed: 1, unknown: 0,
      retryable_failed: 1, retry_token: retryToken,
    } });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "明确重试失败图片" })).toBeEnabled());
    expect(screen.queryByRole("button", { name: "明确准备渠道图片" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "明确重试失败图片" }));
    await waitFor(() => expect(api.retryFailedPlanMedia).toHaveBeenCalledOnce());
    expect(api.retryFailedPlanMedia.mock.calls[0]?.slice(0, 2)).toEqual([plan.plan_id, retryToken]);

    api.getPlan.mockResolvedValue({ plan, media_preparation: {
      plan_id: plan.plan_id, overall_ready: false, total: 1, missing: 0, pending: 0, failed: 0, unknown: 1,
    } });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    await waitFor(() => expect(screen.getByText("媒体存在待核对或不可自动重试状态")).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: "明确准备渠道图片" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "明确重试失败图片" })).not.toBeInTheDocument();
  });
});
