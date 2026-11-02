import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import * as React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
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
  pageBusyProbe: false,
  attributeDisabled: null as boolean | null,
  pricingValidationProbe: false,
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
  const React = await import("react");
  return {
    PublishSubmitSection: (props: unknown) => {
      mocks.submitProps = props;
      return React.createElement("div", { "data-testid": "publish-submit-section" }, React.createElement("button", { type: "button", onClick: () => (props as { onEditAttributes?: (ids?: string[]) => void }).onEditAttributes?.(["COLOR"]) }, "跳转属性"));
    },
  };
});

vi.mock("../publish-target/PublishTargetSection", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../publish-target/PublishTargetSection")>();
  return { ...actual, PublishTargetSection: (props: React.ComponentProps<typeof actual.PublishTargetSection>) => {
    React.useEffect(() => { if (mocks.pricingValidationProbe && props.validationKey) props.onStalenessChange?.("current", props.validationKey); }, [props.validationKey]);
    return mocks.pricingValidationProbe ? React.createElement("div") : React.createElement(actual.PublishTargetSection, props);
  } };
});

vi.mock("../publish-attributes/PublishAttributesSection", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../publish-attributes/PublishAttributesSection")>();
  const React = await import("react");
  type Props = React.ComponentProps<typeof actual.PublishAttributesSection>;
  return { ...actual, PublishAttributesSection: (props: Props) => {
    React.useEffect(() => { if (mocks.pricingValidationProbe && props.validationKey) props.onValidationChange?.("ready", props.validationKey); }, [props.validationKey]);
    if (mocks.pricingValidationProbe) return React.createElement("div");
    if (!mocks.pageBusyProbe) return React.createElement(actual.PublishAttributesSection, props);
    mocks.attributeDisabled = Boolean(props.disabled);
    return React.createElement("input", { "aria-label": "Probed attribute", disabled: props.disabled });
  } };
});

vi.mock("../publish-ai/PublishAiSection", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../publish-ai/PublishAiSection")>();
  const React = await import("react");
  type Props = React.ComponentProps<typeof actual.PublishAiSection>;
  return { ...actual, PublishAiSection: (props: Props) => mocks.pageBusyProbe
    ? React.createElement("button", { type: "button", onClick: () => props.onBusyChange?.(true) }, "Start AI busy")
    : React.createElement(actual.PublishAiSection, props) };
});

function renderPage(path: string) {
  return render(<MemoryRouter initialEntries={[path]}><Routes>
    <Route path="/channel/plans/new" element={<PublishDraftPage />} />
  </Routes></MemoryRouter>);
}

function workspaceResponse() {
  return {
    data: {
      product_key: "product-1",
      product_name: "Vestido de prueba",
      revision_id: "revision-4",
      styles: [
        { style_key: "active-style", name: "Azul", status: "active", variants: [
          { variant_id: "v-1", variant_key: "small", status: "active", internal_sku: "SKU-A", dimensions: { size: "S" } },
          { variant_id: "v-2", variant_key: "archived", status: "archived", internal_sku: "SKU-OLD", dimensions: { size: "M" } },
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
    if (url.includes("/api/v1/channel/accounts") && !url.endsWith("/check")) return new Response(JSON.stringify({ data: { accounts: [
      { channel: "mercado_libre", channel_account_key: "account-1", display_name: "Tienda", status: "enabled" },
    ] } }), { status: 200, headers: { "Content-Type": "application/json" } });
    if (url.includes("/media-workspace")) return new Response(JSON.stringify(workspaceResponse()), {
      status: 200, headers: { "Content-Type": "application/json" },
    });
    if (url.endsWith("/sales-packagings")) return new Response(JSON.stringify({ data: {
      product_key: "product-1", current_product_revision_id: "revision-4", items: [],
    } }), { status: 200, headers: { "Content-Type": "application/json" } });
    if (url.endsWith("/hero-versions")) return new Response(JSON.stringify({ data: [] }), {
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
    mockTargetReads();
    Object.assign(mocks.hook, {
      snapshot: null, draft: null, loading: false, saving: false, error: null,
      canEdit: false, hasUnsavedChanges: false, pendingOperation: null,
    });
    mocks.hook.setSnapshot = vi.fn();
    mocks.hook.loadDraft = vi.fn();
    mocks.hook.createDraft = vi.fn();
    mocks.hook.saveDraft = vi.fn();
    mocks.hook.retryPendingSave = vi.fn();
    mocks.hook.reconcilePendingSave = vi.fn();
    mocks.submitProps = null;
    mocks.pageBusyProbe = false;
    mocks.attributeDisabled = null;
    mocks.pricingValidationProbe = false;
    mocks.usePublishDraft.mockImplementation(() => mocks.hook);
  });

  it.each(["price", "qty"].flatMap((field) => ["", "-1", "1.5", "abc"].map((value) => [field, value] as const)))
  ("blocks invalid %s value %s when advancing or using the stepper, then preserves its error on return", async (field, value) => {
    mocks.pricingValidationProbe = true;
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 3,
      category: { category_id: "category-1" }, selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", price: field === "price" ? value : "9990", qty: field === "qty" ? value : "5", units: "1" }] };
    mocks.hook.draft = { draft_id: "draft-pricing", account_key: "account-1", product_key: "product-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    mocks.hook.saveDraft.mockResolvedValue({ version: 2 });
    renderPage("/channel/plans/new?draft_id=draft-pricing");
    await screen.findByRole("heading", { name: "售价、数量与刊登方式" });
    const input = screen.getByLabelText(`SKU-A ${field === "price" ? "售价" : "数量"}`);
    expect(input).toHaveAttribute("aria-invalid", "true");
    await waitFor(() => expect(screen.getByRole("button", { name: "保存并继续" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));
    expect(await screen.findByText("请先修正售价与库存中的正整数错误。")).toBeInTheDocument();
    expect(mocks.hook.saveDraft).not.toHaveBeenCalled();
    expect(screen.queryByRole("heading", { name: "草稿摘要与后续处理" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "上一步" }));
    await screen.findByRole("heading", { name: "类目、属性与文案" });
    mocks.hook.saveDraft.mockClear();
    fireEvent.click(screen.getByRole("button", { name: /4\s*检查并继续/ }));
    await screen.findByRole("heading", { name: "售价、数量与刊登方式" });
    expect(mocks.hook.saveDraft).not.toHaveBeenCalled();
    expect(screen.getByLabelText(`SKU-A ${field === "price" ? "售价" : "数量"}`)).toHaveAttribute("aria-invalid", "true");
  });

  it("allows valid 9990 price and 5 quantity to continue", async () => {
    mocks.pricingValidationProbe = true;
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 3,
      category: { category_id: "category-1" }, selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", price: "9990", qty: "5", units: "1" }] };
    mocks.hook.draft = { draft_id: "draft-pricing", account_key: "account-1", product_key: "product-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    mocks.hook.saveDraft.mockResolvedValue({ version: 2 });
    renderPage("/channel/plans/new?draft_id=draft-pricing");
    await screen.findByRole("heading", { name: "售价、数量与刊登方式" });
    await waitFor(() => expect(screen.getByRole("button", { name: "保存并继续" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));
    await screen.findByRole("heading", { name: "草稿摘要与后续处理" });
    expect(mocks.hook.saveDraft).toHaveBeenCalled();
  });

  it("keeps attributes enabled during AI work while page save and navigation remain disabled", async () => {
    mocks.pageBusyProbe = true;
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 2 };
    mocks.hook.draft = { draft_id: "draft-busy", account_key: "account-1", product_key: "product-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-busy");
    fireEvent.click(await screen.findByRole("button", { name: "Start AI busy" }));
    expect(mocks.attributeDisabled).toBe(false);
    expect(screen.getByRole("textbox", { name: "Probed attribute" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "上一步" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "保存并继续" })).toBeDisabled();
  });

  it("loads the channel identity when reopening a draft without account query parameters", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 2 };
    mocks.hook.draft = { draft_id: "draft-restored", account_key: "account-1", product_key: "product-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-restored");
    expect(await within(screen.getByRole("region", { name: "草稿身份" })).findByText(/mercado_libre/)).toBeInTheDocument();
    expect(mocks.hook.createDraft).not.toHaveBeenCalled();
  });

  it.each(["accounts", "workspace"])("reports independent loading when %s returns first", async (first) => {
    let accounts!: (response: Response) => void;
    let workspace!: (response: Response) => void;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => new Promise<Response>((resolve) => {
      if (String(input).includes("/channel/accounts")) accounts = resolve;
      else if (String(input).includes("/media-workspace")) workspace = resolve;
    }));
    renderPage("/channel/plans/new?product_key=product-1&channel_account_key=account-1&draft_key=test-key");
    expect(screen.getByText("正在读取渠道账号…")).toHaveAttribute("role", "status");
    expect(screen.getByText("正在读取商品工作区…")).toHaveAttribute("role", "status");
    const resolveAccounts = () => accounts(new Response(JSON.stringify({ data: { accounts: [{
      channel: "mercado_libre", channel_account_key: "account-1", display_name: "Tienda", status: "enabled",
    }] } }), { status: 200 }));
    const resolveWorkspace = () => workspace(new Response(JSON.stringify(workspaceResponse()), { status: 200 }));
    await act(async () => { (first === "accounts" ? resolveAccounts : resolveWorkspace)(); });
    expect(screen.queryByText(first === "accounts" ? "正在读取渠道账号…" : "正在读取商品工作区…")).not.toBeInTheDocument();
    expect(screen.getByText(first === "accounts" ? "正在读取商品工作区…" : "正在读取渠道账号…")).toBeInTheDocument();
    await act(async () => { (first === "accounts" ? resolveWorkspace : resolveAccounts)(); });
    expect(screen.queryByText("正在读取渠道账号…")).not.toBeInTheDocument();
    expect(screen.queryByText("正在读取商品工作区…")).not.toBeInTheDocument();
    expect(screen.getByLabelText("渠道账号")).toHaveValue("account-1");
    expect(screen.getAllByText(/SKU-A/).length).toBeGreaterThan(0);
    expect(mocks.hook.createDraft).not.toHaveBeenCalled();
    expect(mocks.hook.setSnapshot).not.toHaveBeenCalled();
    expect(mocks.usePublishDraft).toHaveBeenLastCalledWith(expect.objectContaining({
      expectedIdentity: { accountKey: "account-1", productKey: "product-1" },
    }));
  });

  it.each(["product-1", "", undefined])("offers size configuration in a new tab only when a product key is available (%s)", async (productKey) => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey, step: 2 };
    mocks.hook.draft = { draft_id: "draft-restored", account_key: "account-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    const original = structuredClone(mocks.hook.snapshot);
    renderPage("/channel/plans/new?draft_id=draft-restored");
    await screen.findByRole("heading", { name: "类目、属性与文案" });
    if (productKey) {
      const link = screen.getByRole("link", { name: "配置商品尺码" });
      expect(link).toHaveAttribute("href", "/products/product-1/styles#size-configuration-title");
      expect(link).toHaveAttribute("target", "_blank");
      expect(link).toHaveAttribute("rel", "noopener noreferrer");
    } else {
      expect(screen.queryByRole("link", { name: "配置商品尺码" })).not.toBeInTheDocument();
    }
    expect(mocks.hook.snapshot).toEqual(original);
    expect(mocks.hook.draft?.draft_id).toBe("draft-restored");
    expect(mocks.hook.setSnapshot).not.toHaveBeenCalled();
    expect(mocks.hook.saveDraft).not.toHaveBeenCalled();
    expect(mocks.hook.createDraft).not.toHaveBeenCalled();
  });

  it("blocks step navigation, submit, and legacy continuation while saved Product facts are stale", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-3",
      step: 4, title: "手工标题", description: "手工描述", selected: [{ internal_sku: "SKU-GONE", price: "1000", qty: "2" }] };
    mocks.hook.draft = { draft_id: "draft-stale", account_key: "account-1", product_key: "product-1", version: 1,
      status: "draft", plan_id: null, editable: true };
    mocks.hook.canEdit = true;
    renderPage("/channel/plans/new?draft_id=draft-stale");
    expect(await screen.findByRole("alert")).toHaveTextContent(/核验|资料已变化/);
    expect(mocks.submitProps).toMatchObject({ disabled: true });
    expect(screen.getByRole("button", { name: "保存并在旧版计划页继续处理" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "保存草稿" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "前往目标复核" }));
    expect(await screen.findByRole("button", { name: "按当前资料重新复核" })).toBeEnabled();
  });


  it("lets an old draft without a category reach the category step, then blocks moving past it", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", step: 1 };
    mocks.hook.draft = { draft_id: "draft-no-category", account_key: "account-1", product_key: "product-1", status: "draft", editable: true };
    mocks.hook.canEdit = true;
    mocks.hook.saveDraft.mockResolvedValue({ version: 2 });
    renderPage("/channel/plans/new?draft_id=draft-no-category");
    const next = await screen.findByRole("button", { name: "保存并继续" });
    await waitFor(() => expect(next).toBeEnabled());
    fireEvent.click(next);
    expect(await screen.findByText("类目、属性与文案")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存并继续" })).toBeDisabled();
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

  it.each([false, true])("jumps to a real read-only attribute container without writes (variant=%s)", async (variant) => {
    const priorFetch = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation((input, init) => {
      if (String(input).includes("/attributes")) return Promise.resolve(new Response(JSON.stringify({ data: {
        category_id: "category-1", attributes: [{ attribute_id: "COLOR", name: "Color", required: true,
          allow_variations: variant, allow_custom_value: true }],
      } }), { status: 200, headers: { "Content-Type": "application/json" } }));
      if (String(input).endsWith("/check")) return Promise.resolve(new Response(JSON.stringify({ data: { account: {
        check: { ok: true, publishing_model: "legacy" },
      } } }), { status: 200, headers: { "Content-Type": "application/json" } }));
      return priorFetch(input, init);
    });
    const original = { version: 4, accountKey: "account-1", productKey: "product-1", step: 4, title: "linked",
      category: { category_id: "category-1" }, selected: [{ internal_sku: "SKU-A", variant_key: "v-a" }, { internal_sku: "SKU-B", variant_key: "v-b" }],
      categoryAttributes: variant ? {} : { COLOR: "Rojo" }, variationDims: variant ? ["COLOR"] : [],
      variationAttributes: variant ? { "SKU-A": { COLOR: "Rojo" }, "SKU-B": { COLOR: "Azul" } } : {} };
    mocks.hook.snapshot = structuredClone(original);
    mocks.hook.draft = { draft_id: "draft-linked", account_key: "account-1", product_key: "product-1", version: 4,
      status: "linked", plan_id: "channel.plan-9", editable: true };
    renderPage("/channel/plans/new?draft_id=draft-linked");
    const label = variant ? "SKU-A · Color 属性" : "Color 属性";
    await waitFor(() => expect(document.querySelector(`[aria-label="${label}"]`)).not.toBeNull());
    fireEvent.click(await screen.findByRole("button", { name: "跳转属性" }));
    expect(await screen.findByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();
    const target = screen.getByLabelText(label);
    expect(target).toHaveFocus();
    expect(within(target).getByRole("textbox")).toHaveValue("Rojo");
    expect(within(target).getByRole("textbox")).toBeDisabled();
    expect(mocks.hook.snapshot).toEqual(original);
    expect(mocks.hook.saveDraft).not.toHaveBeenCalled();
    expect(mocks.hook.setSnapshot).not.toHaveBeenCalled();
    expect(vi.mocked(fetch).mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "返回发布校验" }));
    expect(await screen.findByRole("heading", { name: "草稿摘要与后续处理" })).toBeInTheDocument();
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

  it("disables submit writes for a foreign-owned draft while retaining the explicit legacy route", async () => {
    mocks.hook.snapshot = { version: 1, accountKey: "account-1", productKey: "product-1", step: 4, selected: [] };
    mocks.hook.draft = { draft_id: "draft-foreign", account_key: "account-1", product_key: "product-1", version: 1,
      status: "draft", plan_id: null, editable: false };
    mocks.hook.canEdit = false;
    renderPage("/channel/plans/new?draft_id=draft-foreign");
    await screen.findByTestId("publish-submit-section");
    expect(mocks.submitProps).toMatchObject({ disabled: true });
    expect(screen.getByRole("button", { name: "在旧版计划页查看" })).toBeInTheDocument();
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
      title: "Título", description: "Descripción", selected: [{ internal_sku: "SKU-A", sale_identity: "SKU-A", price: "1000", qty: "2" }],
    };
    let version = 3;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/v1/channel/accounts") && !url.endsWith("/check")) return new Response(JSON.stringify({ data: { accounts: [
        { channel: "mercado_libre", channel_account_key: "account-1", display_name: "Tienda", status: "enabled" },
      ] } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/media-workspace")) return new Response(JSON.stringify(workspaceResponse()), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/sales-packagings")) return new Response(JSON.stringify({ data: { product_key: "product-1", current_product_revision_id: "revision-4", items: [] } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/hero-versions")) return new Response(JSON.stringify({ data: [] }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/draft-live") && init?.method === "GET") return new Response(JSON.stringify({ data: { draft: {
        draft_id: "draft-live", account_key: "account-1", product_key: "product-1", version, status: "draft",
        snapshot: currentSnapshot, plan_id: null, created_at: "2026-10-21T00:00:00Z", updated_at: "2026-10-21T00:00:00Z", editable: true,
      } } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/draft-live") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { snapshot: Record<string, unknown>; expected_version: number };
        expect(body.expected_version).toBe(version);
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
    await waitFor(() => expect(screen.getByRole("button", { name: "保存并继续" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "保存并继续" }));
    expect(await screen.findByRole("heading", { name: "类目、属性与文案" })).toBeInTheDocument();
    expect(currentSnapshot.step).toBe(2);
  });

  it("keeps edited content visible after a failed real-hook save", async () => {
    mocks.useRealHook = true;
    const initialSnapshot = {
      version: 1, accountKey: "account-1", productKey: "product-1", revisionId: "revision-4", category: { category_id: "category-1", name: "Ropa" }, step: 2,
      title: "Título inicial", description: "Descripción", selected: [],
    };
    let currentSnapshot: Record<string, unknown> = initialSnapshot;
    let version = 1;
    let patchAttempts = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/v1/channel/accounts") && !url.endsWith("/check")) return new Response(JSON.stringify({ data: { accounts: [
        { channel: "mercado_libre", channel_account_key: "account-1", display_name: "Tienda", status: "enabled" },
      ] } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/media-workspace")) return new Response(JSON.stringify(workspaceResponse()), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/sales-packagings")) return new Response(JSON.stringify({ data: { product_key: "product-1", current_product_revision_id: "revision-4", items: [] } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/hero-versions")) return new Response(JSON.stringify({ data: [] }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.includes("/categories/category-1/attributes")) return new Response(JSON.stringify({ data: { category_id: "category-1", attributes: [] } }), { status: 200, headers: { "Content-Type": "application/json" } });
      if (url.endsWith("/accounts/account-1/check")) return new Response(JSON.stringify({ data: { account: { check: { ok: true, publishing_model: "legacy" } } } }), { status: 200, headers: { "Content-Type": "application/json" } });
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
    fireEvent.change(title, { target: { value: "用户还没保存的标题" } });
    await waitFor(() => expect(screen.getByRole("button", { name: "保存并继续" })).toBeEnabled());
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
});
