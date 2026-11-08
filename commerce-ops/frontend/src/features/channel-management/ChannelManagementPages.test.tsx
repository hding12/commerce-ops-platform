import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { ReactNode } from "react";
import { ChannelAccountPage, ChannelListingPage, ChannelOverviewPage } from "./ChannelManagementPages";

const api = vi.hoisted(() => ({
  fetchChannelOverview: vi.fn(), fetchChannelAccount: vi.fn(), fetchChannelListing: vi.fn(),
  runSubmissionAction: vi.fn(), cancelPlan: vi.fn(), saveChannelPrice: vi.fn(), newChannelManagementKey: vi.fn(() => "intent-1"),
  previewListingDescriptionBackfill: vi.fn(), confirmListingDescriptionBackfill: vi.fn(),
}));
vi.mock("./channelManagementApi", async () => ({ ...(await vi.importActual<typeof import("./channelManagementApi")>("./channelManagementApi")), ...api }));
let currentRole = "publisher";

const listingResult = {
  listing: { channel: "mercado_libre", channel_account_key: "acct-a", listing_key: "listing-a", lifecycle_status: "active", listing_mode: "uniform", external_listing_id: "MLC123", created_from_plan_id: "plan-a", created_at: "2026-10-20T10:00:00Z", members: [{ member_key: "member-a", internal_sku: "SKU-A", variant_key: "variant-a", external_variant_id: "42" }, { member_key: "member-bundle", internal_sku: null, variant_key: null, sale_identity: "bundle-id", packaging_kind: "fixed_bundle", packaging_name: "Pack Mix", components: [{ internal_sku: "SKU-B", quantity: 2 }], seller_sku: "bundle-seller", external_variant_id: "43" }] },
  plan: { plan_id: "plan-a", status: "confirmed", listing_mode: "uniform", content: { description: "Descripción aprobada desde el plan" } },
  query: { query_status: "failed", queried_at: "2026-10-21T10:00:00Z", snapshot_is_stale: true, snapshot: { observed_at: "2026-10-20T10:00:00Z", values: { status: "active", "moderation.query_status": "succeeded", "moderation.count": 1, "moderation.0.reason": "Photo evidence needed" } }, failure: { message: "Live query unavailable" } },
  submissions: [
    { submission: { submission_id: "publish-a", operation: "publish", status: "succeeded", listing_key: "listing-a", channel_account_key: "acct-a", created_at: "2026-10-20T10:00:00Z", payload: { payload_schema_version: "mercado.publish.v1" } }, jobs: [] },
    { submission: { submission_id: "sub-unknown", status: "unknown", operation: "publish", listing_key: "listing-a", recovery: { can_reconcile: true, can_resubmit: true }, latest_attempt: { error_code: "read_timeout", uncertain_reason: "readback_pending" } }, jobs: [{ job_id: "job-a", status: "unknown" }] },
  ],
};
const renderWithRouter = (node: ReactNode) => render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel"]}>{node}</MemoryRouter>);

describe("channel management pages", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.sessionStorage.clear();
    currentRole = "publisher";
    vi.spyOn(document, "querySelector").mockImplementation((selector) => {
      if (selector.includes("app-actor")) return { content: "operator-a" } as HTMLMetaElement;
      if (selector.includes("app-role")) return { content: currentRole } as HTMLMetaElement;
      return null;
    });
    api.fetchChannelOverview.mockResolvedValue({ fetched_at: "2026-10-21T10:00:00Z", accounts: [{ channel_account_key: "acct-a", display_name: "Tienda A", channel: "paris", status: "enabled", check: { ok: true, authorized: true }, local: { plan_drafts: 2, listings_active: 3, pending: 1 } }, { channel_account_key: "acct-disabled", display_name: "Tienda pausada", channel: "paris", status: "disabled", check: null, local: {} }] });
    api.fetchChannelAccount.mockResolvedValue({ account: { channel_account_key: "acct-a", display_name: "Tienda A", channel: "paris", status: "enabled", check: null }, plans: [], listings: [], submissions: [{ submission_id: "sub-unknown", status: "unknown", listing_key: "listing-a", recovery: { can_reconcile: true, can_resubmit: true } }], jobs: [], prices: [], products: [] });
    api.fetchChannelListing.mockResolvedValue(listingResult); api.runSubmissionAction.mockResolvedValue({}); api.cancelPlan.mockResolvedValue({}); api.saveChannelPrice.mockResolvedValue({});
    api.previewListingDescriptionBackfill.mockResolvedValue({ publish_submission_id: "publish-a", plan_id: "plan-a", channel_account_key: "acct-a", listing_key: "listing-a", external_listing_id: "MLC123", plain_text: "Descripción aprobada desde el plan", description_sha256: "a".repeat(64), sequence: 1 });
    api.confirmListingDescriptionBackfill.mockResolvedValue({ submission: { submission_id: "publish-a.description" }, job: { job_id: "job-description-a" } });
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it("loads one lightweight overview per visit and only repeats on the explicit refresh", async () => {
    renderWithRouter(<ChannelOverviewPage />);
    expect(await screen.findByText("Tienda A")).toBeTruthy();
    expect(api.fetchChannelOverview).toHaveBeenCalledTimes(1);
    expect(screen.getByText("凭证授权正常")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "重新检查" }));
    await waitFor(() => expect(api.fetchChannelOverview).toHaveBeenCalledTimes(2));
  });

  it("keeps account and listing navigation inside the React basename and labels account status separately", async () => {
    render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel"]}><Routes>
      <Route path="/channel" element={<ChannelOverviewPage />} />
      <Route path="/channel/accounts/:channelAccountKey" element={<ChannelAccountPage channelAccountKey="acct-a" />} />
    </Routes></MemoryRouter>);
    await screen.findByText("Tienda A");
    expect(screen.getAllByRole("link", { name: /查看账号详情/ }).find((link) => link.getAttribute("href")?.endsWith("/acct-a"))?.getAttribute("href")).toBe("/preview/react/channel/accounts/acct-a");
    expect(screen.getByText("启用")).toBeTruthy();
    expect(screen.getByText("停用")).toBeTruthy();
  });

  it("keeps UNKNOWN read-only reconciliation on the local account page", async () => {
    renderWithRouter(<ChannelAccountPage channelAccountKey="acct-a" />);
    await screen.findByRole("heading", { name: "Tienda A" });
    expect(screen.getByRole("link", { name: "店铺成本规则" }).getAttribute("href")).toBe("/preview/react/channel/costing?channel_account_key=acct-a");
    fireEvent.click(screen.getByRole("tab", { name: "提交与任务" }));
    expect(screen.getByRole("button", { name: "发起只读对账" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /重新提交/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "发起只读对账" }));
    await waitFor(() => expect(api.runSubmissionAction).toHaveBeenCalledWith("sub-unknown", { action: "reconcile" }, "intent-1"));
  });

  it("supports tablist arrow and boundary keyboard navigation with an associated panel", async () => {
    renderWithRouter(<ChannelAccountPage channelAccountKey="acct-a" />);
    const firstTab = await screen.findByRole("tab", { name: "待处理" });
    expect(firstTab).toHaveAttribute("tabindex", "0");
    expect(firstTab).toHaveAttribute("aria-controls", "account-panel-0");
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", "account-tab-0");

    firstTab.focus();
    fireEvent.keyDown(firstTab, { key: "ArrowRight" });
    const plansTab = screen.getByRole("tab", { name: "计划" });
    expect(plansTab).toHaveFocus();
    expect(plansTab).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(plansTab, { key: "End" });
    const pricesTab = screen.getByRole("tab", { name: "渠道售价" });
    expect(pricesTab).toHaveFocus();
    fireEvent.keyDown(pricesTab, { key: "Home" });
    expect(firstTab).toHaveFocus();
  });

  it("derives edit and publish controls from the real app-role meta for all four roles", async () => {
    for (const entry of [
      { role: "Admin", canWrite: true, canPublish: true },
      { role: "Publisher", canWrite: true, canPublish: true },
      { role: "Editor", canWrite: true, canPublish: false },
      { role: "Viewer", canWrite: false, canPublish: false },
    ]) {
      cleanup(); currentRole = entry.role;
      api.fetchChannelAccount.mockResolvedValue({ account: { channel_account_key: "acct-a", display_name: "Tienda A", channel: "paris", status: "enabled" }, plans: [], listings: [], submissions: [], jobs: [], prices: [{ internal_sku: "SKU-A", amount: 1000, note: "", occurred_at: "2026-10-20T10:00:00Z" }], products: [] });
      renderWithRouter(<ChannelAccountPage channelAccountKey="acct-a" />);
      await screen.findByRole("heading", { name: "Tienda A" });
      fireEvent.click(screen.getByRole("tab", { name: "渠道售价" }));
      expect(Boolean(screen.queryByRole("button", { name: "修改售价" }))).toBe(entry.canWrite);
      cleanup();
      render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel/listings/acct-a/listing-a"]}><Routes><Route path="/channel/listings/:channelAccountKey/:listingKey" element={<ChannelListingPage channelAccountKey="acct-a" listingKey="listing-a" />} /></Routes></MemoryRouter>);
      await screen.findByRole("heading", { name: "已发布描述补写" });
      expect(Boolean(screen.queryByRole("button", { name: "预览并补齐描述" }))).toBe(entry.canPublish);
    }
  });

  it("fails closed when app-role is absent", async () => {
    currentRole = "";
    api.fetchChannelAccount.mockResolvedValue({ account: { channel_account_key: "acct-a", display_name: "Tienda A", channel: "paris", status: "enabled" }, plans: [], listings: [], submissions: [], jobs: [], prices: [{ internal_sku: "SKU-A", amount: 1000, note: "", occurred_at: "2026-10-20T10:00:00Z" }], products: [] });
    renderWithRouter(<ChannelAccountPage channelAccountKey="acct-a" />);
    await screen.findByRole("heading", { name: "Tienda A" });
    fireEvent.click(screen.getByRole("tab", { name: "渠道售价" }));
    expect(screen.queryByRole("button", { name: "修改售价" })).toBeNull();
  });

  it("queries a listing once on entry, retains stale data separately, and only re-queries after a click", async () => {
    renderWithRouter(<ChannelListingPage channelAccountKey="acct-a" listingKey="listing-a" />);
    expect(await screen.findByText("Photo evidence needed")).toBeTruthy();
    expect(screen.getByRole("link", { name: "渠道总览" }).getAttribute("href")).toBe("/preview/react/channel");
    expect(screen.getByRole("link", { name: "账号" }).getAttribute("href")).toBe("/preview/react/channel/accounts/acct-a");
    expect(screen.getAllByRole("link").find((link) => link.getAttribute("href") === "/preview/react/channel/plans/plan-a")).toBeTruthy();
    expect(screen.getByText("历史观测记录（不代表当前渠道状态）")).toBeTruthy();
    expect(screen.getAllByText("MLC123").length).toBeGreaterThan(1);
    expect(screen.getByText(/SKU-B × 2/)).toBeTruthy();
    expect(screen.getByText("42")).toBeTruthy();
    expect(screen.getByText("错误代码 read_timeout")).toBeTruthy();
    expect(screen.getByText("待确认原因 readback_pending")).toBeTruthy();
    expect(api.fetchChannelListing).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "发起只读对账" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /重新提交/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "重新查询渠道状态" }));
    await waitFor(() => expect(api.fetchChannelListing).toHaveBeenCalledTimes(2));
  });

  it("uses the legacy submission description-preview/backfill contract and binds it to the successful Listing source", async () => {
    render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel/listings/acct-a/listing-a"]}><Routes><Route path="/channel/listings/:channelAccountKey/:listingKey" element={<ChannelListingPage channelAccountKey="acct-a" listingKey="listing-a" />} /></Routes></MemoryRouter>);
    await screen.findByText("Photo evidence needed");
    expect(await screen.findByRole("heading", { name: "已发布描述补写" })).toBeTruthy();
    expect(screen.getByText(/当前描述步骤：尚无/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "预览并补齐描述" }));
    await screen.findByText("Descripción aprobada desde el plan");
    expect(api.previewListingDescriptionBackfill).toHaveBeenCalledWith("publish-a");
    fireEvent.click(screen.getByRole("button", { name: "确认补齐描述" }));
    await waitFor(() => expect(api.confirmListingDescriptionBackfill).toHaveBeenCalledWith("publish-a", "a".repeat(64), expect.any(String)));
  });

  it("keeps UNKNOWN description submissions read-only", async () => {
    api.fetchChannelListing.mockResolvedValueOnce({ ...listingResult, submissions: [
      ...listingResult.submissions,
      { submission: { submission_id: "publish-a.description", operation: "update", status: "unknown", listing_key: "listing-a", channel_account_key: "acct-a", created_at: "2026-10-21T10:00:00Z", payload: { payload_schema_version: "mercado.item-description.v1" } }, jobs: [{ job_id: "job-desc-unknown", status: "unknown" }] },
    ] });
    render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel/listings/acct-a/listing-a"]}><Routes><Route path="/channel/listings/:channelAccountKey/:listingKey" element={<ChannelListingPage channelAccountKey="acct-a" listingKey="listing-a" />} /></Routes></MemoryRouter>);
    await screen.findByText("job-desc-unknown");
    expect(screen.getByText(/未知或待复核/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "预览并补齐描述" })).toBeNull();
    expect(api.previewListingDescriptionBackfill).not.toHaveBeenCalled();
  });

  it("requires Listing and preview GET checks before resuming the same uncertain description backfill key", async () => {
    api.confirmListingDescriptionBackfill.mockRejectedValue(new Error("network failed"));
    render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel/listings/acct-a/listing-a"]}><Routes><Route path="/channel/listings/:channelAccountKey/:listingKey" element={<ChannelListingPage channelAccountKey="acct-a" listingKey="listing-a" />} /></Routes></MemoryRouter>);
    await screen.findByText("Photo evidence needed");
    fireEvent.click(screen.getByRole("button", { name: "预览并补齐描述" }));
    await screen.findByText("Descripción aprobada desde el plan");
    fireEvent.click(screen.getByRole("button", { name: "确认补齐描述" }));
    await waitFor(() => expect(api.confirmListingDescriptionBackfill).toHaveBeenCalledTimes(1));
    expect(await screen.findByRole("button", { name: "核对 Listing 与原预览" })).toBeTruthy();
    cleanup();
    render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel/listings/acct-a/listing-a"]}><Routes><Route path="/channel/listings/:channelAccountKey/:listingKey" element={<ChannelListingPage channelAccountKey="acct-a" listingKey="listing-a" />} /></Routes></MemoryRouter>);
    fireEvent.click(await screen.findByRole("button", { name: "核对 Listing 与原预览" }));
    await screen.findByRole("button", { name: "按原请求标识恢复补写" });
    expect(api.previewListingDescriptionBackfill).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole("button", { name: "按原请求标识恢复补写" }));
    await waitFor(() => expect(api.confirmListingDescriptionBackfill).toHaveBeenCalledTimes(2));
    expect(api.confirmListingDescriptionBackfill.mock.calls[0]).toEqual(api.confirmListingDescriptionBackfill.mock.calls[1]);
    expect(api.newChannelManagementKey).toHaveBeenCalledTimes(1);
  });

  it("persists the original UNKNOWN reconciliation intent and only resumes it after a fresh local read", async () => {
    api.runSubmissionAction.mockResolvedValue({ submission: { submission_id: "sub-unknown", status: "unknown" } });
    renderWithRouter(<ChannelAccountPage channelAccountKey="acct-a" />);
    await screen.findByRole("heading", { name: "Tienda A" });
    fireEvent.click(screen.getByRole("tab", { name: "提交与任务" }));
    fireEvent.click(screen.getByRole("button", { name: "发起只读对账" }));
    await waitFor(() => expect(api.runSubmissionAction).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "发起只读对账" }));
    expect(api.runSubmissionAction).toHaveBeenCalledTimes(1);
    fireEvent.click(await screen.findByRole("button", { name: "读取当前记录" }));
    fireEvent.click(await screen.findByRole("button", { name: "核对后继续原请求" }));
    await waitFor(() => expect(api.runSubmissionAction).toHaveBeenCalledTimes(2));
    expect(api.newChannelManagementKey).toHaveBeenCalledTimes(1);
    expect(api.runSubmissionAction.mock.calls[0]).toEqual(["sub-unknown", { action: "reconcile" }, "intent-1"]);
    expect(api.runSubmissionAction.mock.calls[1]).toEqual(["sub-unknown", { action: "reconcile" }, "intent-1"]);
  });

  it("keeps the exact price body and idempotency key through a read-before-resume after timeout", async () => {
    api.fetchChannelAccount.mockResolvedValue({ account: { channel_account_key: "acct-a", display_name: "Tienda A", channel: "paris", status: "enabled" }, plans: [], listings: [], submissions: [], jobs: [], prices: [{ internal_sku: "SKU-A", amount: 1000, note: "old", occurred_at: "2020-01-01T00:00:00Z" }], products: [] });
    api.saveChannelPrice.mockRejectedValueOnce(new Error("network timeout")).mockResolvedValueOnce({ record: {} });
    renderWithRouter(<ChannelAccountPage channelAccountKey="acct-a" />);
    await screen.findByRole("heading", { name: "Tienda A" });
    fireEvent.click(screen.getByRole("tab", { name: "渠道售价" }));
    fireEvent.click(await screen.findByRole("button", { name: "修改售价" }));
    fireEvent.click(screen.getByRole("button", { name: "保存售价" }));
    await waitFor(() => expect(api.saveChannelPrice).toHaveBeenCalledTimes(1));
    expect(window.sessionStorage.length).toBe(1);
    await waitFor(() => expect(screen.getByRole("heading", { name: "待核对的原请求" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "读取当前记录" }));
    fireEvent.click(await screen.findByRole("button", { name: "核对后继续原请求" }));
    await waitFor(() => expect(api.saveChannelPrice).toHaveBeenCalledTimes(2));
    expect(api.newChannelManagementKey).toHaveBeenCalledTimes(1);
    expect(api.saveChannelPrice.mock.calls[0]).toEqual(api.saveChannelPrice.mock.calls[1]);
  });

  it("prevents a second plan-cancel request until the original intent has been read", async () => {
    api.fetchChannelAccount.mockResolvedValue({ account: { channel_account_key: "acct-a", display_name: "Tienda A", channel: "paris", status: "enabled" }, plans: [{ plan_id: "plan-a", status: "confirmed" }], listings: [], submissions: [], jobs: [], prices: [], products: [] });
    api.cancelPlan.mockRejectedValueOnce(new Error("network timeout")).mockResolvedValueOnce({ plan: { plan_id: "plan-a", status: "canceled" } });
    vi.spyOn(window, "prompt").mockReturnValue("operator requested");
    renderWithRouter(<ChannelAccountPage channelAccountKey="acct-a" />);
    await screen.findByRole("heading", { name: "Tienda A" });
    fireEvent.click(screen.getByRole("tab", { name: "计划" }));
    fireEvent.click(screen.getByRole("button", { name: "取消计划" }));
    await waitFor(() => expect(api.cancelPlan).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "取消计划" }));
    expect(api.cancelPlan).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "读取当前记录" }));
    fireEvent.click(await screen.findByRole("button", { name: "核对后继续原请求" }));
    await waitFor(() => expect(api.cancelPlan).toHaveBeenCalledTimes(2));
    expect(api.newChannelManagementKey).toHaveBeenCalledTimes(1);
    expect(api.cancelPlan.mock.calls[0]).toEqual(["plan-a", "operator requested", "intent-1"]);
    expect(api.cancelPlan.mock.calls[1]).toEqual(["plan-a", "operator requested", "intent-1"]);
  });
});
