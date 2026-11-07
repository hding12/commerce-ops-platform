import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const costing = vi.hoisted(() => ({ fetchAccounts: vi.fn() }));
const planApi = vi.hoisted(() => ({ calculate: vi.fn(), newKey: vi.fn() }));
vi.mock("../channel-costing/channelCostingApi", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../channel-costing/channelCostingApi")>();
  return { ...actual, fetchCostingAccounts: costing.fetchAccounts };
});
vi.mock("./planCostingApi", () => ({
  calculatePlanCost: planApi.calculate,
  newPlanCostingKey: planApi.newKey,
}));

import { PlanCostingSection } from "./PlanCostingSection";

const plan = {
  plan_id: "channel.plan-1", status: "draft", channel: "mercado_libre", channel_account_key: "account-1",
  product_key: "product-1", source_revision_id: "revision-1", listing_mode: "one_listing_per_sku",
  packaging_id: "package-1", packaging_version: 4,
  members: [{ internal_sku: "sku-1", variant_key: "variant-1", price_clp: 12000 }], content: {}, hero_version_refs: [],
};

function renderSection(overrides: Record<string, unknown> = {}) {
  return render(<PlanCostingSection plan={plan} channel="mercado_libre" draftId="draft-1" {...overrides} />);
}

describe("PlanCostingSection", () => {
  beforeEach(() => {
    vi.clearAllMocks(); sessionStorage.clear();
    document.head.innerHTML = '<meta name="app-actor" content="operator-1">';
    costing.fetchAccounts.mockResolvedValue([{ account_key: "account-1", label: "Shop" }]);
    planApi.newKey.mockReturnValue("plan-cost-key-0001");
    planApi.calculate.mockResolvedValue({
      price_clp: 12000, calculated_at: "2026-10-21T10:00:00Z",
      totals: { known_subtotal_clp: 8000, total_clp: null, gross_profit_clp: null },
      cost: { known_subtotal_clp: 5000, total_clp: null, components: [{ internal_sku: "sku-1", units: 1, purchase_cost: null }] },
      fees: { listing: {}, shipping: {} }, custom_fees: [], staleness: { reasons: [] },
    });
  });

  it("requires a saved plan before allowing calculation", () => {
    renderSection({ plan: null });
    expect(screen.getByText(/请先保存计划并关联草稿/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "核算此售价" })).not.toBeInTheDocument();
    expect(costing.fetchAccounts).not.toHaveBeenCalled();
  });

  it("submits the persisted SKU identity, plan price, and account-scoped request key", async () => {
    renderSection();
    const button = await screen.findByRole("button", { name: "核算此售价" });
    fireEvent.click(button);
    await screen.findByRole("heading", { name: "当前价格估算" });
    expect(planApi.calculate).toHaveBeenCalledWith("account-1", {
      subject: { kind: "plan", plan_id: "channel.plan-1", internal_sku: "sku-1", packaging_id: "package-1", packaging_version: 4 },
      inputs: { price_clp: 12000, scenario: "regular" }, idempotency_key: "plan-cost-key-0001",
    }, "plan-cost-key-0001");
    expect(sessionStorage.length).toBe(0);
    expect(screen.getByText(/不会修改发布计划/)).toBeInTheDocument();
    expect(screen.getByText(/成本未知/)).toBeInTheDocument();
  });

  it("selects the exact requested second saved member without calculating until the user confirms", async () => {
    const twoMemberPlan = { ...plan, members: [
      { internal_sku: "sku-1", variant_key: "variant-1", price_clp: 12000 },
      { internal_sku: "sku-2", variant_key: "variant-2", price_clp: 23000 },
    ] };
    const view = renderSection({ plan: twoMemberPlan });
    await screen.findByRole("button", { name: "核算此售价" });
    view.rerender(<PlanCostingSection plan={twoMemberPlan} channel="mercado_libre" draftId="draft-1"
      requestedMember={{ key: "sku:sku-2", requestId: 1 }} />);
    await waitFor(() => expect(screen.getByLabelText("销售成员")).toHaveValue("sku:sku-2"));
    expect(screen.getByLabelText("本次核算售价（CLP）")).toHaveValue(23000);
    expect(planApi.calculate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "核算此售价" }));
    await screen.findByRole("heading", { name: "当前价格估算" });
    expect(planApi.calculate).toHaveBeenCalledWith("account-1", expect.objectContaining({
      subject: expect.objectContaining({ plan_id: "channel.plan-1", internal_sku: "sku-2" }),
      inputs: { price_clp: 23000, scenario: "regular" },
    }), "plan-cost-key-0001");
  });

  it("does not calculate when the requested step-three member is absent from the saved plan", async () => {
    const twoMemberPlan = { ...plan, members: [
      { internal_sku: "sku-1", variant_key: "variant-1", price_clp: 12000 },
      { internal_sku: "sku-2", variant_key: "variant-2", price_clp: 23000 },
    ] };
    const view = renderSection({ plan: twoMemberPlan });
    await screen.findByRole("button", { name: "核算此售价" });
    view.rerender(<PlanCostingSection plan={twoMemberPlan} channel="mercado_libre" draftId="draft-1"
      requestedMember={{ key: "sku:sku-missing", requestId: 2 }} />);
    expect(await screen.findByText(/无法与当前已保存计划的唯一销售成员匹配/)).toBeInTheDocument();
    expect(planApi.calculate).not.toHaveBeenCalled();
  });

  it("uses fixed-bundle sale identity and saved packaging version, never the component SKU", async () => {
    const fixedPlan = {
      ...plan, packaging_kind: "fixed_bundle", packaging_name: "Conjunto", packaging_id: "fixed-1", packaging_version: 7,
      members: [{ internal_sku: null, variant_key: null, sale_identity: "sale-bundle-1", price_clp: 35000,
        components: [{ internal_sku: "component-sku", quantity: 2 }] }],
    };
    renderSection({ plan: fixedPlan });
    fireEvent.click(await screen.findByRole("button", { name: "核算此售价" }));
    await screen.findByRole("heading", { name: "当前价格估算" });
    expect(planApi.calculate.mock.calls[0]?.[1].subject).toEqual({
      kind: "plan", plan_id: "channel.plan-1", sale_key: "sale-bundle-1", packaging_id: "fixed-1", packaging_version: 7,
    });
    expect(JSON.stringify(planApi.calculate.mock.calls[0]?.[1])).not.toContain("component-sku");
  });

  it("fails closed for a fixed bundle without a saved package version", async () => {
    const fixedPlan = {
      ...plan, packaging_kind: "fixed_bundle", packaging_id: "fixed-1", packaging_version: null,
      members: [{ internal_sku: null, variant_key: null, sale_identity: "sale-bundle-1", price_clp: 35000,
        components: [{ internal_sku: "component-sku", quantity: 2 }] }],
    };
    renderSection({ plan: fixedPlan });
    expect(await screen.findByText(/包装 ID\/版本不完整/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "核算此售价" })).toBeDisabled();
    expect(planApi.calculate).not.toHaveBeenCalled();
  });

  it("marks a prior estimate stale immediately when the price changes", async () => {
    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: "核算此售价" }));
    await screen.findByRole("heading", { name: "当前价格估算" });
    fireEvent.change(screen.getByLabelText("本次核算售价（CLP）"), { target: { value: "13000" } });
    expect(screen.getByRole("heading", { name: "之前的估算已失效" })).toBeInTheDocument();
    expect(screen.getAllByRole("status").some((item) => item.textContent?.includes("旧估算已失效"))).toBe(true);
    expect(planApi.calculate).toHaveBeenCalledOnce();
  });

  it("rejects zero and fractional prices without sending an estimate", async () => {
    renderSection();
    await screen.findByRole("button", { name: "核算此售价" });
    const input = screen.getByLabelText("本次核算售价（CLP）");
    for (const value of ["0", "12.5"]) {
      fireEvent.change(input, { target: { value } });
      expect(screen.getByRole("button", { name: "核算此售价" })).toBeDisabled();
    }
    expect(planApi.calculate).not.toHaveBeenCalled();
  });

  it("sends at most one request for rapid repeated clicks", async () => {
    let resolveCalculation!: (value: Record<string, unknown>) => void;
    planApi.calculate.mockReturnValueOnce(new Promise((resolve) => { resolveCalculation = resolve; }));
    renderSection();
    const button = await screen.findByRole("button", { name: "核算此售价" });
    fireEvent.click(button); fireEvent.click(button);
    expect(planApi.calculate).toHaveBeenCalledOnce();
    resolveCalculation({ price_clp: 12000, totals: {}, cost: {}, fees: {}, staleness: { reasons: [] } });
    await screen.findByRole("heading", { name: "当前价格估算" });
  });

  it("retains unknown intent across refresh and restores only with the original key and body", async () => {
    planApi.calculate.mockRejectedValueOnce(new TypeError("connection lost"));
    const first = renderSection();
    fireEvent.click(await screen.findByRole("button", { name: "核算此售价" }));
    await screen.findByRole("button", { name: "恢复原核算请求" });
    const originalCall = planApi.calculate.mock.calls[0];
    expect(sessionStorage.length).toBe(1);
    first.unmount();

    planApi.calculate.mockResolvedValueOnce({ price_clp: 12000, totals: {}, cost: {}, fees: {}, staleness: { reasons: [] } });
    renderSection();
    const restored = await screen.findByRole("button", { name: "恢复原核算请求" });
    fireEvent.click(restored);
    await screen.findByRole("heading", { name: "当前价格估算" });
    expect(planApi.calculate.mock.calls[1]).toEqual(originalCall);
    expect(sessionStorage.length).toBe(0);
  });

  it("fails closed when the backend does not expose the selected account for costing", async () => {
    costing.fetchAccounts.mockResolvedValue([]);
    renderSection();
    expect(await screen.findByText(/当前渠道或账号未开放成本核算/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "核算此售价" })).toBeDisabled();
    expect(planApi.calculate).not.toHaveBeenCalled();
  });

  it("does not offer cost calculation for unsupported channels", async () => {
    renderSection({ plan: { ...plan, channel: "paris" }, channel: "paris" });
    expect(await screen.findByText(/当前渠道或账号未开放成本核算/)).toBeInTheDocument();
    expect(costing.fetchAccounts).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "核算此售价" })).toBeDisabled();
  });

  it("does not restore another draft's pending request into the current draft", async () => {
    const otherKey = "commerce-ops:publish-plan-costing:operator-1:draft-other:channel.plan-1:account-1";
    sessionStorage.setItem(otherKey, JSON.stringify({
      version: 1, actor: "operator-1", draftId: "draft-other", planId: "channel.plan-1", accountKey: "account-1",
      memberKey: "sku:sku-1", memberLabel: "sku-1", key: "other-draft-key",
      body: { subject: { kind: "plan", plan_id: "channel.plan-1", internal_sku: "sku-1", packaging_id: "package-1", packaging_version: 4 },
        inputs: { price_clp: 12000, scenario: "regular" }, idempotency_key: "other-draft-key" }, status: "unknown",
    }));
    renderSection();
    expect(await screen.findByRole("button", { name: "核算此售价" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "恢复原核算请求" })).not.toBeInTheDocument();
    expect(planApi.calculate).not.toHaveBeenCalled();
  });

  it("does not show a late result after switching to another plan context", async () => {
    let resolveCalculation!: (value: Record<string, unknown>) => void;
    planApi.calculate.mockReturnValueOnce(new Promise((resolve) => { resolveCalculation = resolve; }));
    const view = renderSection();
    fireEvent.click(await screen.findByRole("button", { name: "核算此售价" }));
    const nextPlan = { ...plan, plan_id: "channel.plan-2", channel_account_key: "account-2" };
    costing.fetchAccounts.mockResolvedValue([{ account_key: "account-2", label: "Other shop" }]);
    view.rerender(<PlanCostingSection plan={nextPlan} channel="mercado_libre" draftId="draft-1" />);
    resolveCalculation({ price_clp: 12000, totals: {}, cost: {}, fees: {}, staleness: { reasons: [] } });
    await waitFor(() => expect(screen.queryByRole("heading", { name: "当前价格估算" })).not.toBeInTheDocument());
    expect(planApi.calculate).toHaveBeenCalledOnce();
  });

  it.each(["success", "unknown"] as const)("keeps context B %s state when context A resolves late", async (bOutcome) => {
    let resolveA!: (value: Record<string, unknown>) => void;
    const planB = { ...plan, plan_id: "channel.plan-2", channel_account_key: "account-2",
      members: [{ internal_sku: "sku-2", variant_key: "variant-2", price_clp: 23000 }] };
    costing.fetchAccounts.mockResolvedValue([
      { account_key: "account-1", label: "Shop A" }, { account_key: "account-2", label: "Shop B" },
    ]);
    planApi.calculate.mockReturnValueOnce(new Promise((resolve) => { resolveA = resolve; }));
    const view = renderSection();
    fireEvent.click(await screen.findByRole("button", { name: "核算此售价" }));

    if (bOutcome === "success") {
      planApi.calculate.mockResolvedValueOnce({ price_clp: 23000, totals: {}, cost: {}, fees: {}, staleness: { reasons: [] } });
    } else {
      planApi.calculate.mockRejectedValueOnce(new TypeError("B connection lost"));
    }
    view.rerender(<PlanCostingSection plan={planB} channel="mercado_libre" draftId="draft-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "核算此售价" }));

    if (bOutcome === "success") {
      await screen.findByRole("heading", { name: "当前价格估算" });
    } else {
      await screen.findByRole("button", { name: "恢复原核算请求" });
      expect(sessionStorage.getItem("commerce-ops:publish-plan-costing:operator-1:draft-1:channel.plan-2:account-2")).not.toBeNull();
    }

    resolveA({ price_clp: 12000, totals: {}, cost: {}, fees: {}, staleness: { reasons: [] } });
    if (bOutcome === "success") {
      await waitFor(() => expect(screen.getByRole("heading", { name: "当前价格估算" })).toBeInTheDocument());
      expect(screen.getAllByText(/CLP 23\.000/)).toHaveLength(2);
      expect(screen.queryByRole("button", { name: "恢复原核算请求" })).not.toBeInTheDocument();
    } else {
      await waitFor(() => expect(screen.getByRole("button", { name: "恢复原核算请求" })).toBeInTheDocument());
      expect(screen.queryByRole("heading", { name: "当前价格估算" })).not.toBeInTheDocument();
      expect(sessionStorage.getItem("commerce-ops:publish-plan-costing:operator-1:draft-1:channel.plan-2:account-2")).not.toBeNull();
    }
  });
});
