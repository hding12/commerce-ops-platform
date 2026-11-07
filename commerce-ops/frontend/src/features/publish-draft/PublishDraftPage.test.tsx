import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { PublishDraftPage } from "./PublishDraftPage";

const mocks = vi.hoisted(() => ({
  hook: {
    snapshot: null as Record<string, unknown> | null,
    setSnapshot: vi.fn(),
    draft: null as Record<string, unknown> | null,
    loading: false,
    saving: false,
    error: null as string | null,
    canEdit: false,
    hasUnsavedChanges: false,
    pendingOperation: null as { kind: string; status: string; message: string } | null,
    loadDraft: vi.fn(),
    createDraft: vi.fn(),
    saveDraft: vi.fn(),
    retryPendingSave: vi.fn(),
    reconcilePendingSave: vi.fn(),
  },
  usePublishDraft: vi.fn(),
  useRealHook: false,
  submitProps: null as unknown,
  attributeStatus: "auto" as "auto" | "ready" | "unknown" | "error",
}));

vi.mock("./usePublishDraft", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./usePublishDraft")>();
  return {
    ...actual,
    usePublishDraft: (options: unknown) => mocks.useRealHook
      ? actual.usePublishDraft(options as Parameters<typeof actual.usePublishDraft>[0])
      : mocks.usePublishDraft(options),
  };
});

vi.mock("../publish-submit/PublishSubmitSection", async () => {
  return {
    PublishSubmitSection: (props: Record<string, unknown>) => {
      mocks.submitProps = props;
      return <div data-testid="publish-submit-section" />;
    },
  };
});

vi.mock("../publish-attributes/PublishAttributesSection", async () => {
  const React = await import("react");
  return {
    PublishAttributesSection: (props: Record<string, unknown>) => {
      const snapshot = props.snapshot as Record<string, unknown>;
      const category = snapshot.category as Record<string, unknown> | undefined;
      const status = mocks.attributeStatus === "auto" ? (category?.category_id ? "ready" : "unknown") : mocks.attributeStatus;
      React.useEffect(() => {
        (props.onValidationChange as ((status: string, key: string) => void) | undefined)?.(
          status, String(props.validationKey || ""),
        );
      }, [status, props.validationKey, props.onValidationChange]);
      return <label>测试属性<input aria-label="测试渠道属性" disabled={Boolean(props.disabled)} /></label>;
    },
  };
});

vi.mock("../publish-category/PublishCategorySection", () => ({
  PublishCategorySection: (props: Record<string, unknown>) => <button type="button" disabled={Boolean(props.disabled)} onClick={() => {
    const snapshot = props.snapshot as Record<string, unknown>;
    (props.onChange as (next: Record<string, unknown>) => void)({ ...snapshot, category: { category_id: "category-1" } });
  }}>选择测试类目</button>,
}));

vi.mock("../publish-ai/PublishAiSection", () => ({
  PublishAiSection: (props: Record<string, unknown>) => <button type="button" disabled={Boolean(props.disabled)}
    onClick={() => (props.onBusyChange as ((busy: boolean) => void) | undefined)?.(true)}>开始 AI 工作</button>,
}));

vi.mock("../publish-copy/PublishCopySection", () => ({
  PublishCopySection: (props: Record<string, unknown>) => {
    const snapshot = props.snapshot as Record<string, unknown>;
    const onChange = props.onChange as (next: Record<string, unknown>) => void;
    return <label>标题（es-CL）<input aria-label="标题（es-CL）" value={String(snapshot.title || "")} disabled={Boolean(props.disabled)}
      onChange={(event) => onChange({ ...snapshot, title: event.currentTarget.value })} /></label>;
  },
}));

vi.mock("./PublishSizeConfigurationSection", () => ({
  PublishSizeConfigurationSection: () => <div data-testid="publish-size-configuration">配置商品尺码</div>,
}));

function renderPage(path: string) {
  return render(<MemoryRouter initialEntries={[path]}><Routes>
    <Route path="/channel/plans/new" element={<PublishDraftPage />} />
  </Routes></MemoryRouter>);
}

function workspaceResponse(includeSecondSku = false) {
  return {
    data: {
      product_key: "product-1",
      product_name: "Vestido de prueba",
      revision_id: "revision-4",
      styles: [
        { style_key: "active-style", name: "Azul", status: "active", variants: [
          { variant_id: "v-1", variant_key: "small", status: "active", internal_sku: "SKU-A", dimensions: { size: "S" } },
          ...(includeSecondSku ? [{ variant_id: "v-2", variant_key: "medium", status: "active", internal_sku: "SKU-B", dimensions: { size: "M" } }] : []),
          { variant_id: "v-old", variant_key: "archived", status: "archived", internal_sku: "SKU-OLD", dimensions: { size: "M" } },
        ] },
        { style_key: "inactive-style", name: "Inactive", status: "archived", variants: [
          { variant_id: "v-3", variant_key: "large", status: "active", internal_sku: "SKU-HIDDEN", dimensions: { size: "L" } },
        ] },
      ],
    },
  };
}

function mockTargetReads() {
  const requests: Array<{ body: Record<string, unknown>; key: string | null }> = [];
  let createdDraft: Record<string, unknown> | null = null;
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    if (url.includes("/api/v1/channel/accounts")) return new Response(JSON.stringify({ data: { accounts: [
      { channel: "mercado_libre", channel_account_key: "account-1", display_name: "Tienda", status: "enabled" },
    ] } }), { status: 200, headers: { "Content-Type": "application/json" } });
    if (url.includes("/check")) return new Response(JSON.stringify({ data: { account: {
      channel_account_key: "account-1", check: { ok: true, publishing_model: "legacy" },
    } } }), { status: 200, headers: { "Content-Type": "application/json" } });
    if (url.includes("/media-workspace")) return new Response(JSON.stringify(workspaceResponse()), {
      status: 200, headers: { "Content-Type": "application/json" },
    });
    if (url.includes("/sales-packagings")) return new Response(JSON.stringify({ data: {
      product_key: "product-1", current_product_revision_id: "revision-4", items: [],
    } }), { status: 200, headers: { "Content-Type": "application/json" } });
    if (url.includes("/hero-versions")) return new Response(JSON.stringify({ data: [] }), {
      status: 200, headers: { "Content-Type": "application/json" },
    });
    if (url.endsWith("/api/v1/channel/plan-drafts") && init?.method === "POST") {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      requests.push({ body, key: new Headers(init.headers).get("Idempotency-Key") });
      createdDraft = {
        draft_id: "draft-created", account_key: String(body.account_key), product_key: String(body.product_key),
        version: 1, status: "draft", snapshot: body.snapshot, plan_id: null,
        created_at: "2026-10-21T00:00:00Z", updated_at: "2026-10-21T00:00:00Z", editable: true,
      };
      return new Response(JSON.stringify({ data: { draft: createdDraft } }), { status: 201, headers: { "Content-Type": "application/json" } });
    }
    if (url.endsWith("/api/v1/channel/plan-drafts/draft-created") && init?.method === "GET") {
      return new Response(JSON.stringify({ data: { draft: createdDraft } }), { status: 200, headers: { "Content-Type": "application/json" } });
    }
    throw new Error(`Unexpected request ${url}`);
  });
  return requests;
}

describe("PublishDraftPage", () => {
  beforeEach(() => {
    document.head.innerHTML = '<meta name="app-role" content="Publisher">';
    vi.restoreAllMocks();
    mocks.useRealHook = false;
    mocks.attributeStatus = "auto";
    mockTargetReads();
    Object.assign(mocks.hook, {
      snapshot: null, draft: null, loading: false, saving: false, error: null,
      canEdit: false, hasUnsavedChanges: false, pendingOperation: null,
    });
    mocks.hook.setSnapshot = vi.fn();
    mocks.hook.loadDraft = vi.fn();
    mocks.hook.createDraft = vi.fn();
    mocks.hook.saveDraft = vi.fn();
    mocks.hook.saveDraft.mockResolvedValue({ version: 2 });
    mocks.hook.retryPendingSave = vi.fn();
    mocks.hook.reconcilePendingSave = vi.fn();
    mocks.submitProps = null;
    mocks.usePublishDraft.mockImplementation(() => {
      const [snapshot, setSnapshot] = useState(mocks.hook.snapshot);
      return { ...mocks.hook, snapshot, setSnapshot: (next: Record<string, unknown>) => {
        mocks.hook.setSnapshot(next);
        mocks.hook.snapshot = next;
        setSnapshot(next);
      } };
    });
  });

  it("loads the channel identity when reopening a draft without account query parameters", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 2 };
    mocks.hook.draft = { draft_id: "draft-restored", account_key: "account-1", product_key: "product-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-restored");
    expect(await within(screen.getByRole("region", { name: "草稿身份" })).findByText(/mercado_libre/)).toBeInTheDocument();
    expect(mocks.hook.createDraft).not.toHaveBeenCalled();
  });

  it("offers no read-only GET reconciliation for an ambiguous create", () => {
    mocks.hook.pendingOperation = { kind: "create", status: "ambiguous", message: "创建结果未知" };
    renderPage("/channel/plans/new?draft_key=create-key");
    expect(screen.getByRole("button", { name: "使用原请求恢复" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "只读核对结果" })).not.toBeInTheDocument();
  });

  it("shows applied and unresolved reconciliation results", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 2, selected: [] };
    mocks.hook.draft = { draft_id: "draft-pending", account_key: "account-1", product_key: "product-1", version: 1, status: "draft", plan_id: null, editable: true };
    mocks.hook.canEdit = true;
    mocks.hook.pendingOperation = { kind: "save", status: "ambiguous", message: "保存结果未知" };
    mocks.hook.reconcilePendingSave.mockResolvedValueOnce("applied").mockResolvedValueOnce("unresolved");
    renderPage("/channel/plans/new?draft_id=draft-pending");

    fireEvent.click(screen.getByRole("button", { name: "只读核对结果" }));
    expect(await screen.findByText("已核对：服务器草稿快照包含这次保存内容。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "只读核对结果" }));
    expect(await screen.findByText("仍无法确定这次保存的结果；请继续核对，或使用原请求恢复。")).toBeInTheDocument();
  });

  it("loads the exact product, lets the user choose an account, then explicitly creates with active SKUs only", async () => {
    mocks.useRealHook = true;
    const requests = mockTargetReads();
    renderPage("/channel/plans/new?product_key=product-1&draft_key=create-key-1");

    expect(await screen.findByText("revision-4")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("渠道账号"), { target: { value: "account-1" } });
    expect(screen.getByText(/SKU-A/)).toBeInTheDocument();
    expect(screen.getByText(/创建草稿后可选择销售包装/)).toBeInTheDocument();
    expect(screen.queryByText("SKU-OLD")).not.toBeInTheDocument();
    expect(screen.queryByText("SKU-HIDDEN")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "创建草稿并开始编辑" }));

    await waitFor(() => expect(requests).toHaveLength(1));
    const request = requests[0]!;
    const body = request.body;
    const snapshot = body.snapshot as Record<string, unknown>;
    expect(snapshot).toMatchObject({ accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 1, title: "Vestido de prueba" });
    expect(snapshot.selected).toEqual([expect.objectContaining({ internal_sku: "SKU-A", sale_identity: "SKU-A" })]);
    expect(body).toMatchObject({ account_key: "account-1", product_key: "product-1" });
    expect(request.key).toBe("create-key-1");
    expect(await screen.findByText("draft-created")).toBeInTheDocument();
  });

  it("restores the saved step and retains unedited snapshot fields while changing content", async () => {
    mocks.hook.snapshot = {
      version: 1, accountKey: "account-1", productKey: "product-1", step: 2,
      title: "Título anterior", description: "Descripción anterior", selected: [],
      category: { id: "category-9" }, aiTaskIds: { optional_attributes: "task-7" },
    };
    mocks.hook.draft = { draft_id: "draft-9", account_key: "account-1", product_key: "product-1", version: 2, status: "draft", plan_id: null, editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-9");

    expect(screen.getByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();
    expect(await screen.findByLabelText("标题（es-CL）")).toHaveValue("Título anterior");
    expect(screen.queryByLabelText("全选可发布 SKU")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("标题（es-CL）"), { target: { value: "Título actualizado" } });
    expect(mocks.hook.setSnapshot).toHaveBeenCalledWith(expect.objectContaining({
      title: "Título actualizado", category: { id: "category-9" }, aiTaskIds: { optional_attributes: "task-7" },
    }));
  });

  it("renders linked drafts at step four and leaves submit actions enabled while keeping the snapshot read-only", async () => {
    mocks.hook.snapshot = { version: 4, accountKey: "account-1", productKey: "product-1", step: 2, title: "linked", selected: [] };
    mocks.hook.draft = { draft_id: "draft-linked", account_key: "account-1", product_key: "product-1", version: 4,
      status: "linked", plan_id: "channel.plan-9", editable: true };
    mocks.hook.canEdit = false;
    renderPage("/channel/plans/new?draft_id=draft-linked");
    expect(await screen.findByRole("heading", { name: "草稿摘要与后续处理" })).toBeInTheDocument();
    expect(screen.getByTestId("publish-submit-section")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "打开只读发布进度与结果" })).toHaveAttribute("href", "/channel/plans/channel.plan-9");
    expect(screen.queryByRole("button", { name: "保存草稿" })).not.toBeInTheDocument();
    expect(mocks.submitProps).toMatchObject({ draftId: "draft-linked", planId: "channel.plan-9", disabled: false });
  });

  it("passes submit-intent persistence explicitly through saveDraft and reloads the linked draft", async () => {
    const currentSnapshot = { version: 2, accountKey: "account-1", productKey: "product-1", step: 4, title: "Listing", selected: [] };
    mocks.hook.snapshot = currentSnapshot;
    mocks.hook.draft = { draft_id: "draft-publish", account_key: "account-1", product_key: "product-1", version: 7,
      status: "draft", plan_id: null, editable: true };
    mocks.hook.canEdit = true;
    mocks.hook.saveDraft.mockResolvedValue({ version: 8 });
    mocks.hook.loadDraft.mockResolvedValue({ draft_id: "draft-publish", status: "linked", plan_id: "channel.plan-10" });
    renderPage("/channel/plans/new?draft_id=draft-publish");
    await screen.findByTestId("publish-submit-section");
    const childProps = mocks.submitProps as {
      onPersist: (next: typeof currentSnapshot) => Promise<{ version: number }>;
      onLinked: (planId: string) => void;
    };
    const next = { ...currentSnapshot, publishSubmitIntent: { action: "save-plan", key: "key-1" } };
    await expect(childProps.onPersist(next)).resolves.toEqual({ version: 8 });
    expect(mocks.hook.saveDraft).toHaveBeenCalledWith(next);
    mocks.hook.saveDraft.mockResolvedValueOnce(null);
    await expect(childProps.onPersist(next)).rejects.toThrow(/已停止发布计划写入/);
    childProps.onLinked("channel.plan-10");
    expect(mocks.hook.loadDraft).toHaveBeenCalledWith("draft-publish");
  });

  it("disables submit writes for a foreign-owned draft without exposing the legacy editor", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 4, selected: [] };
    mocks.hook.draft = { draft_id: "draft-foreign", account_key: "account-1", product_key: "product-1", version: 1,
      status: "draft", plan_id: null, editable: false };
    mocks.hook.canEdit = false;
    renderPage("/channel/plans/new?draft_id=draft-foreign");
    await screen.findByTestId("publish-submit-section");
    expect(mocks.submitProps).toMatchObject({ disabled: true });
    expect(screen.queryByRole("button", { name: /旧版|旧版计划页/ })).not.toBeInTheDocument();
  });

  it("does not enable submit actions for a linked draft owned by another user", async () => {
    document.head.innerHTML = '<meta name="app-role" content="Admin">';
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 3, selected: [] };
    mocks.hook.draft = { draft_id: "draft-foreign-linked", account_key: "account-1", product_key: "product-1", version: 1,
      status: "linked", plan_id: "channel.plan-foreign", editable: false };
    renderPage("/channel/plans/new?draft_id=draft-foreign-linked");
    await screen.findByTestId("publish-submit-section");
    expect(screen.getByRole("heading", { name: "草稿摘要与后续处理" })).toBeInTheDocument();
    expect(mocks.submitProps).toMatchObject({ planId: "channel.plan-foreign", disabled: true });
  });

  it("lets a linked draft inspect step three read-only and opens the exact second saved member for costing", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 3,
      title: "Listing", selected: [
        { internal_sku: "SKU-A", sale_identity: "SKU-A", price: "12000", qty: "2", units: "1" },
        { internal_sku: "SKU-B", sale_identity: "SKU-B", price: "23000", qty: "1", units: "1" },
      ] };
    mocks.hook.draft = { draft_id: "draft-linked-cost", account_key: "account-1", product_key: "product-1", version: 4,
      status: "linked", plan_id: "channel.plan-cost", editable: true };
    renderPage("/channel/plans/new?draft_id=draft-linked-cost");
    await screen.findByTestId("publish-submit-section");

    act(() => (mocks.submitProps as { onPlanState: (id: string, state: string, plan: unknown) => void }).onPlanState(
      "channel.plan-cost", "ready", { plan_id: "channel.plan-cost", members: [
        { internal_sku: "SKU-A", sale_identity: "SKU-A", price_clp: 12000 },
        { internal_sku: "SKU-B", sale_identity: "SKU-B", price_clp: 23000 },
      ] },
    ));
    fireEvent.click(screen.getByRole("button", { name: /售价与库存/ }));
    expect(await screen.findByRole("heading", { name: "售价、数量与刊登方式" })).toBeInTheDocument();
    expect(screen.getByLabelText("SKU-A 售价")).toBeDisabled();
    expect(screen.getByLabelText("SKU-B 售价")).toBeDisabled();
    expect(screen.getByRole("button", { name: "核算此售价 SKU-B" })).toBeEnabled();
    expect(screen.getByTestId("publish-submit-section").parentElement).toHaveAttribute("hidden");

    fireEvent.click(screen.getByRole("button", { name: "核算此售价 SKU-B" }));
    await waitFor(() => expect(mocks.submitProps).toMatchObject({
      requestedCostingMember: { key: "sku:SKU-B", requestId: expect.any(Number) },
      planId: "channel.plan-cost",
    }));
    expect(screen.getByTestId("publish-submit-section")).toBeInTheDocument();
    expect(screen.getByTestId("publish-submit-section").parentElement).not.toHaveAttribute("hidden");
    expect(mocks.hook.saveDraft).not.toHaveBeenCalled();
  });

  it("guides an unsaved price row to step four without sending a costing request", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 3,
      title: "Listing", selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", price: "12000", qty: "1", units: "1" }] };
    mocks.hook.draft = { draft_id: "draft-unsaved-cost", account_key: "account-1", product_key: "product-1", version: 2,
      status: "draft", plan_id: null, editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-unsaved-cost");
    await screen.findByRole("heading", { name: "售价、数量与刊登方式" });
    fireEvent.click(screen.getByRole("button", { name: "核算此售价 SKU-A" }));
    expect(await screen.findByRole("heading", { name: "草稿摘要与后续处理" })).toBeInTheDocument();
    expect(screen.getByText(/当前不会发送成本请求/)).toBeInTheDocument();
    const requestUrls = vi.mocked(globalThis.fetch).mock.calls.map(([input]) => String(input));
    expect(requestUrls.some((url) => /cost|estimate/i.test(url))).toBe(false);
    expect(mocks.hook.saveDraft).not.toHaveBeenCalled();
  });

  it("keeps the submit section disabled while a draft write is ambiguous", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 4, selected: [] };
    mocks.hook.draft = { draft_id: "draft-ambiguous", account_key: "account-1", product_key: "product-1", version: 1,
      status: "draft", plan_id: null, editable: true };
    mocks.hook.canEdit = true;
    mocks.hook.pendingOperation = { kind: "save", status: "ambiguous", message: "保存结果未知" };
    renderPage("/channel/plans/new?draft_id=draft-ambiguous");
    await screen.findByTestId("publish-submit-section");
    expect(mocks.submitProps).toMatchObject({ disabled: true });
    expect(screen.getByRole("button", { name: "使用原请求恢复" })).toBeInTheDocument();
  });

  it("fails closed on identity mismatch and does not create a replacement draft", () => {
    mocks.hook.error = "草稿与当前链接中的商品或店铺不匹配，已停止加载。";
    renderPage("/channel/plans/new?draft_id=draft-2&product_key=other-product");
    expect(screen.getByRole("alert")).toHaveTextContent("不匹配");
    expect(mocks.hook.createDraft).not.toHaveBeenCalled();
    expect(screen.queryByRole("textbox", { name: "标题" })).not.toBeInTheDocument();
  });

  it("uses the real hook to save a step transition before showing the next step", async () => {
    mocks.useRealHook = true;
    let currentSnapshot: Record<string, unknown> = {
      version: 1, accountKey: "account-1", productKey: "product-1", step: 1,
      title: "Título", description: "Descripción", category: { category_id: "category-1" },
      selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", price: "1000", qty: "2" }],
    };
    let version = 3;
    const patchBodies: Array<{ snapshot: Record<string, unknown>; expected_version: number }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/v1/channel/accounts")) return new Response(JSON.stringify({ data: { accounts: [
        { channel: "mercado_libre", channel_account_key: "account-1", display_name: "Tienda", status: "enabled" },
      ] } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/media-workspace")) return new Response(JSON.stringify(workspaceResponse()), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/sales-packagings")) return new Response(JSON.stringify({ data: {
        product_key: "product-1", current_product_revision_id: "revision-4", items: [],
      } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/hero-versions")) return new Response(JSON.stringify({ data: [
        { hero_version_id: "hero-live", product_key: "product-1", version_name: "测试主图", status: "ready",
          created_at: "2026-10-21T00:00:00Z", bindings: [{ variant_id: "v-1", sha256: "a".repeat(64) },
            { variant_id: "v-2", sha256: "b".repeat(64) }] },
      ] }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/draft-live") && init?.method === "GET") return new Response(JSON.stringify({ data: { draft: {
        draft_id: "draft-live", account_key: "account-1", product_key: "product-1", version, status: "draft",
        snapshot: currentSnapshot, plan_id: null, created_at: "2026-10-21T00:00:00Z", updated_at: "2026-10-21T00:00:00Z", editable: true,
      } } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/draft-live") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { snapshot: Record<string, unknown>; expected_version: number };
        expect(body.expected_version).toBe(version);
        patchBodies.push(body);
        currentSnapshot = body.snapshot;
        version += 1;
        return new Response(JSON.stringify({ data: { draft: {
          draft_id: "draft-live", account_key: "account-1", product_key: "product-1", version, status: "draft",
          snapshot: currentSnapshot, plan_id: null, created_at: "2026-10-21T00:00:00Z", updated_at: "2026-10-21T00:01:00Z", editable: true,
        } } }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      throw new Error(`Unexpected request ${url}`);
    });

    renderPage("/channel/plans/new?draft_id=draft-live");
    await screen.findByRole("heading", { name: "商品、销售方式与主图" });
    await screen.findByText("发布目标、成员身份与主图条件已通过本地核对。");
    const continueButton = screen.getByRole("button", { name: "保存并继续" });
    await waitFor(() => expect(continueButton).toBeEnabled());
    fireEvent.click(continueButton);
    await waitFor(() => expect(patchBodies).toHaveLength(1));
    expect(patchBodies[0]).toMatchObject({ expected_version: 3, snapshot: { step: 2 } });
    expect(await screen.findByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();
    expect(currentSnapshot.step).toBe(2);
  });

  it("restores an unchecked SKU price and quantity after editing another SKU on the pricing step", async () => {
    mocks.useRealHook = true;
    let currentSnapshot: Record<string, unknown> = {
      version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 1,
      title: "Listing", category: { category_id: "category-1" }, selected: [
        { internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "v-1", variant_key: "small", price: "10050", qty: "3", units: "1" },
        { internal_sku: "SKU-B", sale_identity: "SKU-B", variant_id: "v-2", variant_key: "medium", price: "10050", qty: "3", units: "1" },
      ],
    };
    let version = 1;
    const savedSnapshots: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/v1/channel/accounts")) return new Response(JSON.stringify({ data: { accounts: [
        { channel: "mercado_libre", channel_account_key: "account-1", display_name: "Tienda", status: "enabled" },
      ] } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/check")) return new Response(JSON.stringify({ data: { account: {
        channel_account_key: "account-1", check: { ok: true, publishing_model: "legacy" },
      } } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/media-workspace")) return new Response(JSON.stringify(workspaceResponse(true)), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/sales-packagings")) return new Response(JSON.stringify({ data: {
        product_key: "product-1", current_product_revision_id: "revision-4", items: [],
      } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/hero-versions")) return new Response(JSON.stringify({ data: [] }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/draft-cross-step") && init?.method === "GET") return new Response(JSON.stringify({ data: { draft: {
        draft_id: "draft-cross-step", account_key: "account-1", product_key: "product-1", version, status: "draft",
        snapshot: currentSnapshot, plan_id: null, created_at: "2026-10-21T00:00:00Z", updated_at: "2026-10-21T00:00:00Z", editable: true,
      } } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/draft-cross-step") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { snapshot: Record<string, unknown>; expected_version: number };
        expect(body.expected_version).toBe(version);
        currentSnapshot = body.snapshot;
        savedSnapshots.push(currentSnapshot);
        version += 1;
        return new Response(JSON.stringify({ data: { draft: {
          draft_id: "draft-cross-step", account_key: "account-1", product_key: "product-1", version, status: "draft",
          snapshot: currentSnapshot, plan_id: null, created_at: "2026-10-21T00:00:00Z", updated_at: "2026-10-21T00:01:00Z", editable: true,
        } } }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      throw new Error(`Unexpected request ${url}`);
    });

    renderPage("/channel/plans/new?draft_id=draft-cross-step");
    const skuB = await screen.findByRole("checkbox", { name: /SKU-B/ });
    fireEvent.click(skuB);
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));
    expect(await screen.findByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "选择测试类目" }));
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));
    expect(await screen.findByRole("heading", { name: "售价、数量与刊登方式" })).toBeInTheDocument();
    expect(savedSnapshots.at(-1)?.selected).toEqual([expect.objectContaining({ internal_sku: "SKU-A", price: "10050", qty: "3" })]);

    fireEvent.change(screen.getByLabelText("SKU-A 售价"), { target: { value: "10100" } });
    fireEvent.change(screen.getByLabelText("SKU-A 数量"), { target: { value: "4" } });
    fireEvent.click(screen.getByRole("button", { name: "上一步" }));
    expect(await screen.findByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "上一步" }));
    expect(await screen.findByRole("heading", { name: "商品、销售方式与主图" })).toBeInTheDocument();
    await screen.findByRole("checkbox", { name: /SKU-A/ });
    fireEvent.click(screen.getByRole("checkbox", { name: /SKU-B/ }));
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));
    expect(await screen.findByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();

    const finalSelected = savedSnapshots.at(-1)?.selected as Array<Record<string, unknown>>;
    expect(finalSelected).toEqual([
      expect.objectContaining({ internal_sku: "SKU-A", price: "10100", qty: "4" }),
      expect.objectContaining({ internal_sku: "SKU-B", price: "10050", qty: "3" }),
    ]);
  });

  it("keeps edited content visible after a failed real-hook save", async () => {
    mocks.useRealHook = true;
    const initialSnapshot = {
      version: 1, accountKey: "account-1", productKey: "product-1", step: 2,
      title: "Título inicial", description: "Descripción", category: { category_id: "category-1" },
      selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "v-1", price: "1000", qty: "2", units: "1" }],
    };
    let currentSnapshot: Record<string, unknown> = initialSnapshot;
    let version = 1;
    let patchAttempts = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/v1/channel/accounts")) return new Response(JSON.stringify({ data: { accounts: [
        { channel: "mercado_libre", channel_account_key: "account-1", display_name: "Tienda", status: "enabled" },
      ] } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/media-workspace")) return new Response(JSON.stringify(workspaceResponse()), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/sales-packagings")) return new Response(JSON.stringify({ data: {
        product_key: "product-1", current_product_revision_id: "revision-4", items: [],
      } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/hero-versions")) return new Response(JSON.stringify({ data: [
        { hero_version_id: "hero-live", product_key: "product-1", version_name: "测试主图", status: "ready",
          created_at: "2026-10-21T00:00:00Z", bindings: [{ variant_id: "v-1", sha256: "a".repeat(64) }] },
      ] }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/draft-fail") && init?.method === "GET") return new Response(JSON.stringify({ data: { draft: {
        draft_id: "draft-fail", account_key: "account-1", product_key: "product-1", version, status: "draft",
        snapshot: currentSnapshot, plan_id: null, created_at: "2026-10-21T00:00:00Z", updated_at: "2026-10-21T00:00:00Z", editable: true,
      } } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/draft-fail") && init?.method === "PATCH") {
        patchAttempts += 1;
        if (patchAttempts === 1) return new Response(JSON.stringify({ error: { code: "internal_error" } }), {
          status: 503, headers: { "Content-Type": "application/json" },
        });
        currentSnapshot = JSON.parse(String(init.body)).snapshot as Record<string, unknown>;
        version += 1;
        return new Response(JSON.stringify({ data: { draft: {
          draft_id: "draft-fail", account_key: "account-1", product_key: "product-1", version, status: "draft",
          snapshot: currentSnapshot, plan_id: null, created_at: "2026-10-21T00:00:00Z", updated_at: "2026-10-21T00:01:00Z", editable: true,
        } } }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      throw new Error(`Unexpected request ${url}`);
    });

    renderPage("/channel/plans/new?draft_id=draft-fail");
    const title = await screen.findByLabelText("标题（es-CL）");
    await screen.findByText("发布目标、成员身份与主图条件已通过本地核对。");
    fireEvent.change(title, { target: { value: "用户还没保存的标题" } });
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));

    await waitFor(() => expect(screen.getAllByRole("alert").some((alert) => alert.textContent?.includes("结果未知"))).toBe(true));
    expect(screen.getByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();
    expect(screen.getByLabelText("标题（es-CL）")).toHaveValue("用户还没保存的标题");
    expect(screen.getByRole("button", { name: "只读核对结果" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "只读核对结果" }));
    expect(await screen.findByText("当前读取未看到这次保存，原请求仍待核对，可使用原请求恢复。")).toBeInTheDocument();
    expect(screen.getByLabelText("标题（es-CL）")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "使用原请求恢复" }));
    expect(await screen.findByRole("heading", { name: "售价、数量与刊登方式" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "上一步" }));
    expect(await screen.findByLabelText("标题（es-CL）")).toHaveValue("用户还没保存的标题");
  });

  it("allows valid 9990 price and 5 quantity to continue", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 3,
      category: { category_id: "category-1" }, selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", price: "9990", qty: "5", units: "1" }] };
    mocks.hook.draft = { draft_id: "draft-pricing", account_key: "account-1", product_key: "product-1", version: 1, status: "draft", editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-pricing");
    expect(await screen.findByRole("heading", { name: "售价、数量与刊登方式" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "保存并继续" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));
    expect(await screen.findByRole("heading", { name: "草稿摘要与后续处理" })).toBeInTheDocument();
    expect(mocks.hook.saveDraft).toHaveBeenCalledWith(expect.objectContaining({ step: 4 }));
  });

  it("blocks step navigation, submit, and old continuation while saved Product facts are stale", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-3",
      step: 4, title: "手工标题", description: "手工描述", category: { category_id: "category-1" },
      selected: [{ internal_sku: "SKU-GONE", price: "1000", qty: "2" }] };
    mocks.hook.draft = { draft_id: "draft-stale", account_key: "account-1", product_key: "product-1", version: 1,
      status: "draft", plan_id: null, editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-stale");
    expect(await screen.findByRole("alert")).toHaveTextContent(/核验|资料已变化/);
    expect(mocks.submitProps).toMatchObject({ disabled: true });
    expect(screen.getByRole("button", { name: "保存草稿" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /旧版.*继续|在旧版计划页/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "前往目标复核" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "前往目标复核" }));
    expect(await screen.findByRole("heading", { name: "商品、销售方式与主图" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "按当前资料重新复核" })).toBeInTheDocument();
    expect(mocks.hook.saveDraft).not.toHaveBeenCalled();
  });

  it("keeps attributes enabled during AI work while page save and navigation remain disabled", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 2,
      category: { category_id: "category-1" }, selected: [] };
    mocks.hook.draft = { draft_id: "draft-ai", account_key: "account-1", product_key: "product-1", version: 1,
      status: "draft", editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-ai");
    const attribute = await screen.findByLabelText("测试渠道属性");
    expect(attribute).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "开始 AI 工作" }));
    expect(attribute).toBeEnabled();
    expect(screen.getByRole("button", { name: "保存并继续" })).toBeDisabled();
    expect(screen.getByRole("button", { name: /发布目标/ })).toBeDisabled();
  });

  it("lets an old draft without a category reach the category step, then blocks moving past it", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 1 };
    mocks.hook.draft = { draft_id: "draft-no-category", account_key: "account-1", product_key: "product-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-no-category");
    expect(await screen.findByRole("heading", { name: "商品、销售方式与主图" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "保存并继续" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));
    expect(await screen.findByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存并继续" })).toBeDisabled();
    expect(mocks.hook.saveDraft).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "选择测试类目" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "保存并继续" })).toBeEnabled());
  });

  it("offers the product-size configuration entry from the saved publishing target step", async () => {
    mocks.hook.snapshot = {
      version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 1,
      title: "Título manual", description: "Descripción manual",
      selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", variant_id: "v-1", variant_key: "small", price: "15990", qty: "2", units: "1" }],
    };
    mocks.hook.draft = { draft_id: "draft-size", account_key: "account-1", product_key: "product-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-size");

    await screen.findByRole("heading", { name: "商品、销售方式与主图" });
    expect(await screen.findByText("配置商品尺码")).toBeInTheDocument();
  });
});
