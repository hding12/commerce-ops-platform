import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { PublishRecoveryWorkbench } from "./PublishRecoveryWorkbench";
import * as recoveryApi from "./recoveryApi";
import * as submitApi from "../publish-submit/submitApi";

vi.mock("./recoveryApi", () => ({
  getRecoveryPlan: vi.fn(), getRecoveryUnits: vi.fn(), postRecoveryDraft: vi.fn(), postSubmissionAction: vi.fn(),
  loadParisRecoveryFamily: vi.fn(), loadParisRecoveryProductSchema: vi.fn(), loadParisRecoveryVariantSchema: vi.fn(), loadParisRecoveryPricingOptions: vi.fn(), searchParisRecoveryCandidates: vi.fn(),
}));
vi.mock("../publish-submit/submitApi", () => ({ updatePlan: vi.fn(), getRecoveryPreview: vi.fn() }));
vi.mock("../publish-submit/PublishSubmitSection", () => ({ PublishSubmitSection: ({ disabled, onWriteLockChange }: { disabled?: boolean; onWriteLockChange?: (locked: boolean) => void }) => <div data-testid="recovery-submit" data-disabled={String(Boolean(disabled))}><button type="button" onClick={() => onWriteLockChange?.(true)}>模拟子组件原请求待核对</button><button type="button" disabled={disabled} data-testid="child-reconcile">核对原请求</button><button type="button" onClick={() => onWriteLockChange?.(false)}>模拟子组件核对完成</button></div> }));

const candidate = { family_id: "family-new", family_name: "Family New", category_id: "leaf-new", category_name: "Leaf New", official_path: "Family New > Leaf New" };
const initialPlan = {
  plan_id: "plan-recovery", channel: "paris", channel_account_key: "account-a", product_key: "product-a", source_revision_id: "revision-a",
  listing_mode: "one_listing_with_variations", status: "draft", updated_at: "2026-10-20T10:00:00Z", packaging_id: null, packaging_version: null,
  members: [{ internal_sku: "sku-a", variant_key: "variant-a", price_clp: 12990, publish_quantity: 3, units_per_sale: 1, seller_sku: "seller-a" }],
  hero_version_refs: ["hero-a"],
  content: { category_id: "family-old", title: "Chaqueta", description: "Descripción conservada", attributes: { ATTR_KEEP: "value", ATTR_DROP: "other" },
    variation_attributes: { "sku-a": { VAR_KEEP: "rojo", VAR_DROP: "grande" } }, paris_classification: { family_id: "family-old", category_id: "leaf-old" },
    paris_pricing: { store_price_id: "paris", price_type_id: "price-type-a", additional_store_price_ids: ["easy"], price_overrides: {} }, paris_description_attribute_id: null },
};
function PlanResultRoute() {
  const { planId } = useParams();
  return <p data-testid="plan-result-route">result:{planId}</p>;
}
function renderRecoveryRoutes() {
  return render(<MemoryRouter basename="/ops" initialEntries={["/ops/channel/plans/plan-recovery/recovery"]}>
    <Routes>
      <Route path="/channel/plans/:planId/recovery" element={<PublishRecoveryWorkbench planId="plan-recovery" />} />
      <Route path="/channel/plans/:planId" element={<PlanResultRoute />} />
    </Routes>
  </MemoryRouter>);
}
function renderWorkbench(planId = "plan-recovery") {
  return render(<MemoryRouter><PublishRecoveryWorkbench planId={planId} /></MemoryRouter>);
}

describe("PublishRecoveryWorkbench", () => {
  beforeEach(() => {
    vi.clearAllMocks(); sessionStorage.clear();
    document.head.innerHTML = '<meta name="app-actor" content="operator-a"><meta name="app-role" content="publisher">';
    vi.mocked(recoveryApi.getRecoveryPlan).mockResolvedValue({ plan: initialPlan } as never);
    vi.mocked(submitApi.getRecoveryPreview).mockResolvedValue({ source_plan_id: "source-plan", source_fingerprint: "f".repeat(64), source_changed_since_draft: false, category_rejection_history: [
      { channel_account_key: "account-a", product_key: "product-a", family_id: "family-new", category_id: "leaf-new", reason: "category_invalid", occurred_at: "2026-10-19T10:00:00Z" },
    ] } as never);
    vi.mocked(recoveryApi.searchParisRecoveryCandidates).mockResolvedValue({ candidates: [candidate], recommendation: { reason: "官方候选" } } as never);
    vi.mocked(recoveryApi.loadParisRecoveryFamily).mockResolvedValue([{ category_id: "leaf-new", name: "Leaf New", path: candidate.official_path, is_selectable: true }] as never);
    vi.mocked(recoveryApi.loadParisRecoveryProductSchema).mockImplementation(async (_account, categoryId) => categoryId === "leaf-old"
      ? [{ attribute_id: "ATTR_KEEP", value_type: "text" }, { attribute_id: "ATTR_DROP", value_type: "text" }]
      : [{ attribute_id: "ATTR_KEEP", value_type: "text" }, { attribute_id: "ATTR_DROP", value_type: "number" }]);
    vi.mocked(recoveryApi.loadParisRecoveryVariantSchema).mockImplementation(async (_account, familyId) => familyId === "family-old"
      ? [{ attribute_id: "VAR_KEEP", value_type: "text" }, { attribute_id: "VAR_DROP", value_type: "text" }]
      : [{ attribute_id: "VAR_KEEP", value_type: "text" }, { attribute_id: "VAR_DROP", value_type: "number" }]);
    vi.mocked(recoveryApi.loadParisRecoveryPricingOptions).mockResolvedValue({ category_id: "leaf-new", stores: [
      { id: "paris", name: "Paris eCommers", channel_id: "channel-paris" },
      { id: "easy", name: "Easy CL Ecommerce", channel_id: "channel-easy" },
      { id: "stale", name: "Other store", channel_id: "channel-stale" },
    ], eligible_channel_ids: ["channel-paris", "channel-easy"], price_types: [
      { id: "price-type-a", name: "Precio" }, { id: "price-type-b", name: "Precio especial" },
    ] } as never);
    vi.mocked(submitApi.updatePlan).mockImplementation(async (_planId, body) => ({ plan: { ...initialPlan, content: body.content, updated_at: "2026-10-20T10:01:00Z" } }) as never);
  });

  it("routes source plan and current publish progress links through the application basename", async () => {
    const first = renderRecoveryRoutes();
    const sourceLink = await screen.findByRole("link", { name: "查看来源计划" });
    const progressLink = screen.getByRole("link", { name: "查看发布进度" });
    expect(sourceLink).toHaveAttribute("href", "/ops/channel/plans/source-plan");
    expect(progressLink).toHaveAttribute("href", "/ops/channel/plans/plan-recovery");

    fireEvent.click(progressLink);
    expect(await screen.findByTestId("plan-result-route")).toHaveTextContent("result:plan-recovery");
    first.unmount();

    renderRecoveryRoutes();
    fireEvent.click(await screen.findByRole("link", { name: "查看来源计划" }));
    expect(await screen.findByTestId("plan-result-route")).toHaveTextContent("result:source-plan");
  });

  it("selects a complete family and leaf, marks past rejection, preserves compatible content, saves, then enables recovery submit", async () => {
    renderWorkbench();
    fireEvent.change(await screen.findByLabelText("官方候选搜索词"), { target: { value: "chaqueta" } });
    fireEvent.click(screen.getByRole("button", { name: "查询官方完整候选" }));
    expect(await screen.findByText(/曾因该类目被拒/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "选择家族与具体类目" }));
    expect(await screen.findByText(/候选与新类目站点资格已复核/)).toBeInTheDocument();
    expect(screen.getByText(/1 个商品属性 · 1 个变体属性/)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Paris 类目站点资格" })).toBeInTheDocument();
    expect(screen.queryByText("Other store")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "将 Easy CL Ecommerce 设为主站" }));
    fireEvent.change(screen.getByLabelText("价格类型"), { target: { value: "price-type-b" } });
    fireEvent.click(screen.getByRole("button", { name: "保存类目与兼容资料" }));
    await waitFor(() => expect(submitApi.updatePlan).toHaveBeenCalledOnce());
    const body = vi.mocked(submitApi.updatePlan).mock.calls[0]?.[1] as Record<string, unknown>;
    expect(body.content).toMatchObject({ category_id: "family-new", paris_classification: { family_id: "family-new", category_id: "leaf-new" },
      title: "Chaqueta", description: "Descripción conservada", attributes: { ATTR_KEEP: "value" }, variation_attributes: { "sku-a": { VAR_KEEP: "rojo" } },
      paris_pricing: { store_price_id: "easy", price_type_id: "price-type-b", additional_store_price_ids: ["paris"] } });
    expect(body.members).toEqual(initialPlan.members);
    expect(body.hero_version_refs).toEqual(["hero-a"]);
    expect(await screen.findByTestId("recovery-submit")).toBeInTheDocument();
  });

  it("normalizes default seller SKU values but preserves an explicit override", async () => {
    const members = [
      { internal_sku: "sku-default", variant_key: "variant-default", price_clp: 12990, publish_quantity: 1, units_per_sale: 1, seller_sku: "sku-default" },
      { internal_sku: "sku-custom", variant_key: "variant-custom", price_clp: 13990, publish_quantity: 1, units_per_sale: 1, seller_sku: "custom-seller-sku" },
    ];
    vi.mocked(recoveryApi.getRecoveryPlan).mockResolvedValue({ plan: { ...initialPlan, members } } as never);
    renderWorkbench();
    fireEvent.change(await screen.findByLabelText("官方候选搜索词"), { target: { value: "chaqueta" } });
    fireEvent.click(screen.getByRole("button", { name: "查询官方完整候选" }));
    fireEvent.click(await screen.findByRole("button", { name: "选择家族与具体类目" }));
    expect(await screen.findByText(/候选与新类目站点资格已复核/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "保存类目与兼容资料" }));
    await waitFor(() => expect(submitApi.updatePlan).toHaveBeenCalledOnce());

    const body = vi.mocked(submitApi.updatePlan).mock.calls[0]?.[1] as Record<string, unknown>;
    expect(body.members).toEqual([
      { internal_sku: "sku-default", variant_key: "variant-default", price_clp: 12990, publish_quantity: 1, units_per_sale: 1 },
      { internal_sku: "sku-custom", variant_key: "variant-custom", price_clp: 13990, publish_quantity: 1, units_per_sale: 1, seller_sku: "custom-seller-sku" },
    ]);
  });

  it("fails closed when the new category's site eligibility cannot be confirmed", async () => {
    vi.mocked(recoveryApi.loadParisRecoveryPricingOptions).mockRejectedValue(new Error("资格服务暂不可用"));
    renderWorkbench();
    fireEvent.change(await screen.findByLabelText("官方候选搜索词"), { target: { value: "chaqueta" } });
    fireEvent.click(screen.getByRole("button", { name: "查询官方完整候选" }));
    fireEvent.click(await screen.findByRole("button", { name: "选择家族与具体类目" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("资格服务暂不可用");
    expect(screen.queryByTestId("recovery-submit")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "保存类目与兼容资料" })).not.toBeInTheDocument();
  });

  it("removes Easy when the new category excludes it and persists only the newly eligible primary site", async () => {
    vi.mocked(recoveryApi.loadParisRecoveryPricingOptions).mockResolvedValue({ category_id: "leaf-new", stores: [
      { id: "paris", name: "Paris eCommers", channel_id: "channel-paris" },
      { id: "easy", name: "Easy CL Ecommerce", channel_id: "channel-easy" },
    ], eligible_channel_ids: ["channel-paris"], price_types: [{ id: "price-type-a", name: "Precio" }] } as never);
    renderWorkbench();
    fireEvent.change(await screen.findByLabelText("官方候选搜索词"), { target: { value: "chaqueta" } });
    fireEvent.click(screen.getByRole("button", { name: "查询官方完整候选" }));
    fireEvent.click(await screen.findByRole("button", { name: "选择家族与具体类目" }));
    expect(await screen.findByText(/已移除 1 个不符合资格的旧站点/)).toBeInTheDocument();
    expect(screen.queryByText("Easy CL Ecommerce")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "保存类目与兼容资料" }));
    await waitFor(() => expect(submitApi.updatePlan).toHaveBeenCalledOnce());
    const body = vi.mocked(submitApi.updatePlan).mock.calls[0]?.[1] as Record<string, unknown>;
    expect(body.content).toMatchObject({ paris_pricing: { store_price_id: "paris", price_type_id: "price-type-a", additional_store_price_ids: [] } });
  });

  it("rechecks site eligibility after refresh and requires saving changed pricing before submit", async () => {
    const recovered = { ...initialPlan, content: { ...initialPlan.content, category_id: "family-new",
      paris_classification: { family_id: "family-new", category_id: "leaf-new", name: "Leaf New", path: candidate.official_path } } };
    vi.mocked(recoveryApi.getRecoveryPlan).mockResolvedValue({ plan: recovered } as never);
    vi.mocked(submitApi.getRecoveryPreview).mockResolvedValue({ source_plan_id: "source-plan", source_fingerprint: "f".repeat(64),
      source_changed_since_draft: false, differences: [{ field: "paris_classification.category_id", before: "leaf-old", after: "leaf-new" }],
      category_rejection_history: [] } as never);
    vi.mocked(recoveryApi.loadParisRecoveryPricingOptions).mockResolvedValue({ category_id: "leaf-new", stores: [
      { id: "paris", name: "Paris eCommers", channel_id: "channel-paris" },
      { id: "easy", name: "Easy CL Ecommerce", channel_id: "channel-easy" },
    ], eligible_channel_ids: ["channel-paris"], price_types: [{ id: "price-type-a", name: "Precio" }] } as never);
    renderWorkbench();
    expect(await screen.findByRole("region", { name: "Paris 类目站点资格" })).toBeInTheDocument();
    expect(recoveryApi.loadParisRecoveryPricingOptions).toHaveBeenCalledWith("account-a", "leaf-new", expect.anything());
    expect(screen.queryByText("Easy CL Ecommerce")).not.toBeInTheDocument();
    expect(screen.getByTestId("recovery-submit")).toHaveAttribute("data-disabled", "true");
    fireEvent.click(screen.getByRole("button", { name: "保存类目与兼容资料" }));
    await waitFor(() => expect(submitApi.updatePlan).toHaveBeenCalledOnce());
    expect(await screen.findByTestId("recovery-submit")).toHaveAttribute("data-disabled", "false");
  });

  it("locks parent category and pricing edits for a child pending write without disabling child reconciliation", async () => {
    renderWorkbench();
    fireEvent.change(await screen.findByLabelText("官方候选搜索词"), { target: { value: "chaqueta" } });
    fireEvent.click(screen.getByRole("button", { name: "查询官方完整候选" }));
    fireEvent.click(await screen.findByRole("button", { name: "选择家族与具体类目" }));
    expect(await screen.findByText(/候选与新类目站点资格已复核/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "保存类目与兼容资料" }));
    await waitFor(() => expect(submitApi.updatePlan).toHaveBeenCalledOnce());
    expect(await screen.findByTestId("recovery-submit")).toHaveAttribute("data-disabled", "false");

    fireEvent.click(screen.getByRole("button", { name: "模拟子组件原请求待核对" }));
    expect(screen.getByLabelText("官方候选搜索词")).toBeDisabled();
    expect(screen.getByRole("button", { name: "保存类目与兼容资料" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: /Paris eCommers/ })).toBeDisabled();
    expect(screen.getByLabelText("价格类型")).toBeDisabled();
    expect(screen.getByTestId("child-reconcile")).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "模拟子组件核对完成" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "保存类目与兼容资料" })).toBeEnabled());
  });
});
