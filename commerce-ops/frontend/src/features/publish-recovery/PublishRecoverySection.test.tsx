import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useParams } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { PublishRecoverySection } from "./PublishRecoverySection";
import * as api from "./recoveryApi";
import { recoveryActions } from "./recoveryModel";

vi.mock("./recoveryApi", () => ({
  getRecoveryPlan: vi.fn(), getRecoveryUnits: vi.fn(), postRecoveryDraft: vi.fn(), postSubmissionAction: vi.fn(),
}));

const plan = { plan: { plan_id: "plan-source", channel: "paris", channel_account_key: "acct", product_key: "product", status: "confirmed" },
  progress: { submissions: [
    { submission: { submission_id: "sub-unknown", plan_id: "plan-source", channel_account_key: "acct", operation: "publish", listing_key: "listing-1", sale_item: "SKU-1", status: "unknown", payload: { payload_schema_version: "v1" }, attempt_count: 1, latest_attempt: { kind: "send", outcome: "unknown", cause_codes: ["category_not_found"], validation_message: "类目不存在" }, recovery: { can_resubmit: true, can_reconcile: true } }, jobs: [] },
    { submission: { submission_id: "sub-failed", plan_id: "plan-source", channel_account_key: "acct", operation: "publish", listing_key: "listing-2", sale_item: "SKU-2", status: "failed", payload: { payload_schema_version: "v1" }, attempt_count: 1, latest_attempt: { kind: "send", outcome: "failed", cause_codes: ["seller_error"], validation_message: "渠道拒绝" }, recovery: { can_resubmit: true, can_reconcile: false } }, jobs: [] },
  ] } };
const units = { source_plan_id: "plan-source", active_recovery_plan_id: null, units: [
  { source_submission_id: "sub-failed", listing_key: "listing-2", internal_skus: ["SKU-2"], status: "failed", eligible: true, reason: null, unknown: false, associated_recovery_plan_id: null },
  { source_submission_id: "sub-unknown", listing_key: "listing-1", internal_skus: ["SKU-1"], status: "unknown", eligible: false, reason: "unknown_requires_review", unknown: true, associated_recovery_plan_id: null },
] };

function RouteDestination({ type }: { type: string }) {
  const location = useLocation();
  const params = useParams();
  return <output data-testid="route-destination">{type}:{params.planId || `${params.accountKey}/${params.listingKey}`}:{location.pathname}</output>;
}

function renderSection() {
  return render(<MemoryRouter basename="/ops" initialEntries={["/ops/channel/plans/plan-source"]}>
    <Routes>
      <Route path="/channel/plans/:planId" element={<PublishRecoverySection planId="plan-source" />} />
      <Route path="/channel/plans/:planId/recovery" element={<RouteDestination type="recovery" />} />
      <Route path="/channel/listings/:accountKey/:listingKey" element={<RouteDestination type="listing" />} />
    </Routes>
  </MemoryRouter>);
}

describe("PublishRecoverySection", () => {
  beforeEach(() => {
    vi.clearAllMocks(); sessionStorage.clear();
    document.head.innerHTML = '<meta name="app-actor" content="operator-a"><meta name="app-role" content="publisher">';
    vi.mocked(api.getRecoveryPlan).mockResolvedValue(plan as never);
    vi.mocked(api.getRecoveryUnits).mockResolvedValue(units as never);
    vi.mocked(api.postSubmissionAction).mockResolvedValue({ submission: {}, jobs: [] } as never);
    vi.mocked(api.postRecoveryDraft).mockResolvedValue({ plan: { plan_id: "plan-recovery" }, recovery: {}, replayed: false } as never);
  });

  it("preserves Viewer channel.sync reconciliation without exposing publish actions", () => {
    expect(recoveryActions("unknown", { can_reconcile: true, can_resubmit: true }, "viewer")).toEqual(["reconcile"]);
    expect(recoveryActions("failed", { can_reconcile: true, can_resubmit: true }, "viewer")).toEqual(["reconcile"]);
  });

  it("marks category rejection history, permits only read-only reconcile for UNKNOWN, and gates resubmit by server eligibility", async () => {
    renderSection();
    expect((await screen.findAllByText(/历史类目拒绝/)).length).toBeGreaterThan(0);
    expect(screen.getByText(/结果未知，禁止重新提交/)).toBeInTheDocument();
    const unknownRow = screen.getByText("SKU-1").closest(".publish-recovery__submission")!;
    expect(unknownRow.querySelectorAll("button")).toHaveLength(1);
    expect(unknownRow.querySelector("button")).toHaveTextContent("发起只读对账");
    const failedRow = screen.getByText("SKU-2").closest(".publish-recovery__submission")!;
    expect(failedRow.querySelector("button")).toHaveTextContent("重新提交");
  });

  it("creates a category-recovery draft only with eligible selected submissions", async () => {
    renderSection();
    const create = await screen.findByRole("button", { name: /创建所选恢复草稿/ });
    fireEvent.click(create);
    await waitFor(() => expect(api.postRecoveryDraft).toHaveBeenCalledOnce());
    expect(api.postRecoveryDraft).toHaveBeenCalledWith("plan-source", ["sub-failed"], expect.stringMatching(/^[0-9a-f-]{36}$/));
    expect(sessionStorage.getItem("commerce-ops:publish-recovery-action:v1:operator-a:plan-source:create-recovery:")).toBeNull();
  });

  it("keeps UNKNOWN frozen and replays the original action with its saved idempotency key", async () => {
    vi.mocked(api.postSubmissionAction).mockRejectedValueOnce(new Error("network disconnected"));
    const { rerender } = renderSection();
    const unknownRow = await screen.findByText("SKU-1").then((node) => node.closest(".publish-recovery__submission")!);
    fireEvent.click(unknownRow.querySelector("button")!);
    await screen.findByRole("status");
    const saved = JSON.parse(sessionStorage.getItem("commerce-ops:publish-recovery-action:v1:operator-a:plan-source:reconcile:") || "null");
    expect(saved?.key).toMatch(/^[0-9a-f-]{36}$/);
    rerender(<MemoryRouter basename="/ops" initialEntries={["/ops/channel/plans/plan-source"]}>
      <Routes><Route path="/channel/plans/:planId" element={<PublishRecoverySection planId="plan-source" />} /></Routes>
    </MemoryRouter>);
    const recover = await screen.findByRole("button", { name: "核对原请求" });
    fireEvent.click(recover);
    await waitFor(() => expect(api.postSubmissionAction).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.postSubmissionAction).mock.calls[1]).toEqual(["sub-unknown", "reconcile", saved.key]);
  });

  it("keeps created recovery navigation inside the router basename", async () => {
    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: /创建所选恢复草稿/ }));
    await waitFor(() => expect(api.postRecoveryDraft).toHaveBeenCalledOnce());
    expect(await screen.findByTestId("route-destination")).toHaveTextContent("recovery:plan-recovery:/channel/plans/plan-recovery/recovery");
    expect(window.location.pathname).toBe("/");
  });

  it("routes existing recovery and Listing links through the basename-aware router", async () => {
    vi.mocked(api.getRecoveryUnits).mockResolvedValue({ ...units, active_recovery_plan_id: "plan-existing" } as never);
    renderSection();
    const recoveryLink = await screen.findByRole("link", { name: "继续已有恢复草稿" });
    expect(recoveryLink).toHaveAttribute("href", "/ops/channel/plans/plan-existing/recovery");
    const listingLink = (await screen.findAllByRole("link", { name: "查看来源 Listing" })).find((link) => link.getAttribute("href") === "/ops/channel/listings/acct/listing-1");
    expect(listingLink).toBeDefined();
    expect(listingLink).toHaveAttribute("href", "/ops/channel/listings/acct/listing-1");
    fireEvent.click(recoveryLink);
    expect(await screen.findByTestId("route-destination")).toHaveTextContent("recovery:plan-existing:/channel/plans/plan-existing/recovery");
  });
});
