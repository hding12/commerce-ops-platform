import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import { ApiError } from "../../shared/api/client";
import { intentStorageKey } from "./submitModel";

const api = vi.hoisted(() => ({
  getPlan: vi.fn(), createPlan: vi.fn(), updatePlan: vi.fn(), linkDraft: vi.fn(),
  preparePlanMedia: vi.fn(), retryFailedPlanMedia: vi.fn(), confirmPlan: vi.fn(), getRecoveryPreview: vi.fn(), getSubmitDraft: vi.fn(),
  loadSubmitAccountModel: vi.fn(), loadSubmitPackaging: vi.fn(),
}));
const costing = vi.hoisted(() => ({ fetchAccounts: vi.fn() }));
vi.mock("./submitApi", () => api);
vi.mock("../channel-costing/channelCostingApi", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../channel-costing/channelCostingApi")>();
  return { ...actual, fetchCostingAccounts: costing.fetchAccounts };
});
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
    costing.fetchAccounts.mockResolvedValue([{ account_key: "account-1", label: "Shop" }]);
  });

  it("shows authoritative Paris plan sites, packaging, prices and quantities without writes", async () => {
    api.getPlan.mockResolvedValue({ plan: { ...plan, channel: "paris", packaging_id: "pack-2", packaging_version: 3,
      content: { paris_pricing: { store_price_id: "paris-price", additional_store_price_ids: ["easy-price"],
        price_overrides: { "easy-price": { "bundle-2-v3": 14990 } } } },
      members: [{ sale_identity: "bundle-2-v3", internal_sku: null, variant_key: null,
        packaging_name: "Pack verano", price_clp: 12990, publish_quantity: 5, units_per_sale: 2 }],
    } });
    const handlers = props({ planId: plan.plan_id, channel: "paris", snapshot: { ...snapshot,
      packagingId: "stale-pack", parisPricing: { selectedStorePriceIds: ["stale-site"] } } });
    render(<PublishSubmitSection {...handlers} />);
    await screen.findByText("以下为已保存计划内容。");
    const summary = within(screen.getByRole("region", { name: "发布确认摘要" }));
    for (const value of ["account-1", "pack-2 · 版本 3", "bundle-2-v3", "Pack verano", "5", "2"]) expect(summary.getByText(value)).toBeInTheDocument();
    expect(summary.getByText(/paris-price（主站价目 ID）/)).toHaveTextContent("easy-price");
    expect(summary.getByText("12990")).toBeInTheDocument();
    expect(summary.getByText("easy-price：14990 CLP")).toBeInTheDocument();
    expect(summary.queryByText(/stale-/)).not.toBeInTheDocument();
    expect(handlers.onPersist).not.toHaveBeenCalled();
    for (const operation of [api.createPlan, api.updatePlan, api.linkDraft, api.preparePlanMedia, api.retryFailedPlanMedia, api.confirmPlan]) expect(operation).not.toHaveBeenCalled();
  });

  it("shows snapshot values before saving and explicitly marks unavailable facts", () => {
    render(<PublishSubmitSection {...props({ snapshot: { ...snapshot, selected: [
      { internal_sku: "sku-a", variant_key: "red", price: "9990", qty: "5", units: "1" },
      { internal_sku: "sku-b", variant_key: "blue" },
    ] } })} />);
    const summary = within(screen.getByRole("region", { name: "发布确认摘要" }));
    for (const value of ["sku-a", "red", "9990", "5", "sku-b", "blue", "未选择销售包装"]) expect(summary.getByText(value)).toBeInTheDocument();
    expect(summary.getByText("未知 / 未选择（当前内容未提供站点）")).toBeInTheDocument();
    const missing = within(summary.getByRole("row", { name: /sku-b/ }));
    expect(missing.getAllByText("未知")).toHaveLength(4);
    expect(api.createPlan).not.toHaveBeenCalled();
    expect(api.confirmPlan).not.toHaveBeenCalled();
  });

  it("does not fill missing plan members from the draft", async () => {
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    await screen.findByText("以下为已保存计划内容。");
    const summary = within(screen.getByRole("region", { name: "发布确认摘要" }));
    expect(summary.getByText("销售项：未知 / 未选择")).toBeInTheDocument();
    expect(summary.queryByText("12000")).not.toBeInTheDocument();
  });

  it("offers a local attribute return action for failed category schema validation", async () => {
    api.getPlan.mockResolvedValue({ plan: { ...plan, validation: [{ check: "category_schema", ok: false, message: "缺少官方必填属性：COLOR、SIZE（涉及 SKU：SKU-A）；另有其他官方类目校验失败" }] } });
    const onEditAttributes = vi.fn();
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, onEditAttributes })} />);
    fireEvent.click(await screen.findByRole("button", { name: "返回第 2 步检查商品属性" }));
    expect(onEditAttributes).toHaveBeenCalledWith(["COLOR", "SIZE"]);
    expect(api.updatePlan).not.toHaveBeenCalled();
    expect(api.linkDraft).not.toHaveBeenCalled();
    expect(api.preparePlanMedia).not.toHaveBeenCalled();
    expect(api.confirmPlan).not.toHaveBeenCalled();
  });

  it("blocks saving a Paris plan when non-empty description has no official field mapping", () => {
    render(<PublishSubmitSection {...props({
      channel: "paris",
      snapshot: { ...snapshot, description: "Descripción de prueba", parisClassification: { category_id: "leaf-1" } } as PublishDraftSnapshot,
    })} />);
    expect(screen.getByRole("alert")).toHaveTextContent(/Paris 商品描述尚未映射到当前官方可写文本字段/);
    expect(screen.getByRole("button", { name: "保存计划并关联草稿" })).toBeDisabled();
  });

  it("allows saving a Paris plan after an official description field is selected", () => {
    render(<PublishSubmitSection {...props({
      channel: "paris",
      snapshot: { ...snapshot, description: "Descripción de prueba", parisClassification: { category_id: "leaf-1" },
        parisDescriptionAttributeId: "DESCRIPTION_TEXT" } as PublishDraftSnapshot,
    })} />);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "保存计划并关联草稿" })).toBeEnabled();
  });

  it("shows the backend validation reason rather than only a generic error", async () => {
    api.getPlan.mockResolvedValue({ plan: { ...plan, validation: [{ check: "prices_set", ok: false, message: "SKU-A 售价与计划不一致" }] } });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);
    expect(await screen.findByText("SKU-A 售价与计划不一致")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "服务端发布校验" })).toHaveTextContent("未通过");
  });

  it("forwards a step-three member request to the matching saved plan member without auto-calculating", async () => {
    const onPlanState = vi.fn();
    const costingPlan = { ...plan, members: [
      { internal_sku: "sku-1", variant_key: "variant-1", price_clp: 12000 },
      { internal_sku: "sku-2", variant_key: "variant-2", price_clp: 23000 },
    ] };
    api.getPlan.mockResolvedValue({ plan: costingPlan, media_preparation: null });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, onPlanState,
      requestedCostingMember: { key: "sku:sku-2", requestId: 1 } })} />);
    await waitFor(() => expect(screen.getByLabelText("销售成员")).toHaveValue("sku:sku-2"));
    expect(screen.getByLabelText("本次核算售价（CLP）")).toHaveValue(23000);
    expect(onPlanState).toHaveBeenCalledWith(plan.plan_id, "ready", expect.objectContaining({ members: costingPlan.members }));
    expect(screen.getByRole("button", { name: "核算此售价" })).toBeEnabled();
  });

  it("marks linked plan identity mismatch as an unavailable costing context", async () => {
    const onPlanState = vi.fn();
    api.getPlan.mockResolvedValue({ plan: { ...plan, plan_id: "channel.plan-other" } });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, onPlanState })} />);
    await waitFor(() => expect(onPlanState).toHaveBeenLastCalledWith(plan.plan_id, "error", null));
    expect(screen.getByRole("region", { name: "计划售价核算" })).toHaveTextContent("请先保存计划并关联草稿");
    expect(screen.queryByRole("button", { name: "核算此售价" })).not.toBeInTheDocument();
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

  it("unlocks a definitive checks_failed response only after a matching draft read exposes failed checks", async () => {
    const failedPlan = { ...plan, validation: [{ check: "prices_set", ok: false, message: "SKU-1 售价与计划不一致" }] };
    api.getPlan.mockResolvedValueOnce({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: true } })
      .mockResolvedValueOnce({ plan: failedPlan, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    api.confirmPlan.mockRejectedValueOnce(new ApiError({
      code: "invalid_state", status: 409, reason: "checks_failed", field: "validation",
      message: "safe generic error",
    })).mockResolvedValueOnce({ plan: { ...failedPlan, status: "confirmed" } });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);

    const confirm = await screen.findByRole("button", { name: "确认并提交发布任务" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);

    expect(await screen.findByText("SKU-1 售价与计划不一致")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "恢复未确认的请求" })).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("确认未提交");
    expect(screen.getByRole("alert")).toHaveTextContent("计划仍为草稿");
    await waitFor(() => expect(confirm).toBeEnabled());
    const firstKey = api.confirmPlan.mock.calls[0]?.[2];
    fireEvent.click(confirm);
    await waitFor(() => expect(api.confirmPlan).toHaveBeenCalledTimes(2));
    expect(api.confirmPlan.mock.calls[1]?.[2]).not.toBe(firstKey);
  });

  it("keeps checks_failed as UNKNOWN when the post-error plan read fails", async () => {
    api.getPlan.mockResolvedValueOnce({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: true } })
      .mockRejectedValueOnce(new Error("GET unavailable"));
    api.confirmPlan.mockRejectedValueOnce(new ApiError({
      code: "invalid_state", status: 409, reason: "checks_failed", message: "safe generic error",
    }));
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);

    const confirm = await screen.findByRole("button", { name: "确认并提交发布任务" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);

    expect(await screen.findByRole("group", { name: "恢复未确认的请求" })).toBeInTheDocument();
    expect(confirm).toBeDisabled();
    expect(api.confirmPlan).toHaveBeenCalledOnce();
  });

  it("keeps checks_failed as UNKNOWN when the read-back is not the same draft state", async () => {
    api.getPlan.mockResolvedValueOnce({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: true } })
      .mockResolvedValueOnce({ plan: { ...plan, status: "confirmed" }, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    api.confirmPlan.mockRejectedValueOnce(new ApiError({
      code: "invalid_state", status: 409, reason: "checks_failed", message: "safe generic error",
    }));
    render(<PublishSubmitSection {...props({ planId: plan.plan_id })} />);

    fireEvent.click(await screen.findByRole("button", { name: "确认并提交发布任务" }));

    expect(await screen.findByRole("group", { name: "恢复未确认的请求" })).toBeInTheDocument();
    expect(screen.getByText("发布计划已确认，当前只读。")).toBeInTheDocument();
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
    const onWriteLockChange = vi.fn();
    render(<PublishSubmitSection {...props({ onWriteLockChange })} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument());
    expect(onWriteLockChange).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.linkDraft).toHaveBeenCalledTimes(2));
    expect(api.getPlan).toHaveBeenCalledWith(plan.plan_id, undefined);
    expect(api.linkDraft.mock.calls[1]?.[0]).toMatchObject({ planId: plan.plan_id, expectedVersion: 5 });
  });

  it("clears a restored confirm intent after the initial server read confirms the plan and keeps parent edits locked", async () => {
    const confirmedPlan = { ...plan, status: "confirmed" };
    const key = intentStorageKey("publisher-1", "draft-1", plan.plan_id, "confirm-plan");
    sessionStorage.setItem(key, JSON.stringify({
      action: "confirm-plan", key: "publish_confirm_original", body: { action: "confirm" },
      planId: plan.plan_id, status: "unknown",
    }));
    api.getPlan.mockResolvedValue({ plan: confirmedPlan, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    const onWriteLockChange = vi.fn();
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, disabled: true, onWriteLockChange })} />);

    await screen.findByText("发布计划已确认，当前只读。");
    await waitFor(() => expect(onWriteLockChange).toHaveBeenLastCalledWith(true));
    const reconcile = screen.getByRole("button", { name: "核对原请求" });
    expect(reconcile).toBeEnabled();
    fireEvent.click(reconcile);
    await screen.findByText(/当前计划已确认；已完成只读核对/);
    expect(api.getPlan).toHaveBeenCalledWith(plan.plan_id, undefined);
    expect(api.confirmPlan).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(key)).toBeNull();
    expect(screen.queryByRole("button", { name: "确认并提交发布任务" })).not.toBeInTheDocument();
  });

  it("locks the parent while a linked plan loads and does not carry an old draft intent into a new draft", async () => {
    const oldDraftId = "draft-old";
    const oldIntentKey = intentStorageKey("publisher-1", oldDraftId, plan.plan_id, "confirm-plan");
    sessionStorage.setItem(oldIntentKey, JSON.stringify({
      action: "confirm-plan", key: "publish_confirm_old", body: { action: "confirm" },
      planId: plan.plan_id, status: "unknown",
    }));
    let resolvePlan!: (value: Record<string, unknown>) => void;
    api.getPlan.mockReturnValue(new Promise((resolve) => { resolvePlan = resolve; }));
    const onWriteLockChange = vi.fn();
    const view = render(<PublishSubmitSection {...props({ draftId: oldDraftId, planId: plan.plan_id, onWriteLockChange })} />);
    await waitFor(() => expect(onWriteLockChange).toHaveBeenLastCalledWith(true));

    view.rerender(<PublishSubmitSection {...props({ draftId: "draft-new", planId: plan.plan_id, onWriteLockChange })} />);
    expect(screen.queryByRole("group", { name: "恢复未确认的请求" })).not.toBeInTheDocument();
    await waitFor(() => expect(onWriteLockChange).toHaveBeenLastCalledWith(true));
    resolvePlan({ plan, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    await waitFor(() => expect(onWriteLockChange).toHaveBeenLastCalledWith(false));
    expect(screen.queryByRole("group", { name: "恢复未确认的请求" })).not.toBeInTheDocument();
    expect(api.confirmPlan).not.toHaveBeenCalled();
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

  it("renders structured member diffs with falsy values intact and long text expandable", async () => {
    const longText = "Descripción completa ".repeat(18);
    api.getPlan.mockResolvedValue({ plan: { ...plan, channel: "paris" }, media_preparation: { plan_id: plan.plan_id, overall_ready: true, total: 1 } });
    api.getRecoveryPreview.mockResolvedValue({
      source_plan_id: "source-plan-1", source_fingerprint: "fingerprint-1", source_submission_ids: ["submission-1"],
      differences: [
        { field: "members", label: "销售成员", before: [{ internal_sku: "sku-blue-m", variant_key: "style/blue/M", price: 0, quantity: 0, currency: "CLP", hero_version_id: "hero-v1", units_per_sale: 2, active: false, note: "", nullable: null, extension_field: "kept", components: [{ internal_sku: "sku-red-s", quantity: 2 }, { internal_sku: "sku-green-m", quantity: 1 }] }], after: [{ internal_sku: "sku-blue-m", variant_key: "style/blue/M", price: 12000, quantity: 3, currency: "CLP", hero_version_id: "hero-v2", units_per_sale: 2, active: true, note: "updated", nullable: null, extension_field: "kept", components: [{ internal_sku: "sku-red-s", quantity: 2 }, { internal_sku: "sku-green-m", quantity: 1 }] }] },
        { field: "publish_quantity", before: 2, after: 3 },
        { field: "content.description", label: "描述", before: "short", after: longText },
      ],
    });
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, channel: "paris" })} />);

    expect(await screen.findByText("Paris 恢复发布核对")).toBeInTheDocument();
    expect(screen.queryByText("[object Object]")).not.toBeInTheDocument();
    expect(screen.getAllByText("第 1 项").length).toBeGreaterThan(0);
    expect(screen.getAllByText("第 2 项").length).toBeGreaterThan(0);
    expect(screen.getAllByText("内部 SKU").length).toBeGreaterThan(0);
    expect(screen.getAllByText("款式/规格键").length).toBeGreaterThan(0);
    expect(screen.getAllByText("售价").length).toBeGreaterThan(0);
    expect(screen.getAllByText("数量").length).toBeGreaterThan(0);
    expect(screen.getAllByText("币种").length).toBeGreaterThan(0);
    expect(screen.getAllByText("主图版本 ID").length).toBeGreaterThan(0);
    expect(screen.getAllByText("每套件数").length).toBeGreaterThan(0);
    expect(screen.getByText("发布数量")).toBeInTheDocument();
    expect(screen.getAllByText("组合组成").length).toBeGreaterThan(0);
    expect(screen.getAllByText("extension_field").length).toBeGreaterThan(0);
    expect(screen.getAllByText("0").length).toBeGreaterThan(0);
    expect(screen.getAllByText("否（false）").length).toBeGreaterThan(0);
    expect(screen.getAllByText("空值（null）").length).toBeGreaterThan(0);
    expect(screen.getAllByText("空字符串").length).toBeGreaterThan(0);
    expect(screen.getAllByText("sku-blue-m").length).toBeGreaterThan(0);
    fireEvent.click(screen.getByText(`展开长文本（${longText.length} 字符）`));
    const expandedLongText = document.querySelectorAll(".publish-submit__diff-item")[2]?.querySelector("details[open] pre");
    expect(expandedLongText?.textContent).toBe(longText);
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText("我已核对恢复来源、计划差异与渠道现状"));
    fireEvent.change(screen.getByLabelText("核对说明"), { target: { value: "逐项核对成员与文案差异" } });
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeEnabled();
  });

  it("shows only safe API diagnostics for an uncertain recovery conflict and keeps confirmation frozen", async () => {
    const requestId = "a".repeat(32);
    api.getPlan.mockResolvedValue({ plan: { ...plan, channel: "paris" }, media_preparation: { plan_id: plan.plan_id, overall_ready: true } });
    api.getRecoveryPreview.mockResolvedValue({
      source_plan_id: "source-plan-1", source_fingerprint: "fingerprint-1", source_submission_ids: ["submission-1"], differences: [],
    });
    api.confirmPlan.mockRejectedValueOnce(new ApiError({
      code: "invalid_state", status: 409, reason: "recovery_member_set_drift", field: "members",
      requestId, message: "RAW RESPONSE BODY MUST NOT BE SHOWN",
    }));
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, channel: "paris" })} />);

    expect(await screen.findByText("Paris 恢复发布核对")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("我已核对恢复来源、计划差异与渠道现状"));
    fireEvent.change(screen.getByLabelText("核对说明"), { target: { value: "已核对来源与计划差异" } });
    const confirm = screen.getByRole("button", { name: "确认并提交发布任务" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("恢复草稿的成员资料与来源不一致，暂不能确认");
    expect(alert).toHaveTextContent("请核对并保留原 SKU、售价、数量和包装");
    expect(alert).toHaveTextContent("HTTP 409");
    expect(alert).toHaveTextContent("错误码 invalid_state");
    expect(alert).toHaveTextContent("原因 recovery_member_set_drift");
    expect(alert).toHaveTextContent("字段 members");
    expect(alert).toHaveTextContent(`请求 ID ${requestId}`);
    expect(alert).toHaveTextContent("请先核对服务器状态，不要重复提交");
    expect(alert).not.toHaveTextContent("RAW RESPONSE BODY");
    expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument();
    expect(confirm).toBeDisabled();
    expect(api.confirmPlan).toHaveBeenCalledOnce();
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
    const onWriteLockChange = vi.fn();
    render(<PublishSubmitSection {...props({ planId: plan.plan_id, onWriteLockChange })} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "确认并提交发布任务" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "核对原请求" })).toBeInTheDocument());
    await waitFor(() => expect(onWriteLockChange).toHaveBeenLastCalledWith(true));
    expect(screen.getByRole("button", { name: "确认并提交发布任务" })).toBeDisabled();
    const originalKey = api.confirmPlan.mock.calls[0]?.[2];
    fireEvent.click(screen.getByRole("button", { name: "核对原请求" }));
    await waitFor(() => expect(api.confirmPlan).toHaveBeenCalledTimes(2));
    expect(api.confirmPlan.mock.calls[1]?.[2]).toBe(originalKey);
    expect(api.getPlan.mock.calls.length).toBeGreaterThanOrEqual(2);
    await waitFor(() => expect(onWriteLockChange).toHaveBeenLastCalledWith(false));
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
