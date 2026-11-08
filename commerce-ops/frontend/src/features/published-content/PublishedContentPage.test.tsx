import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { PublishedContentPage } from "./PublishedContentPage";

const account = { channel_account_key: "synthetic-account", channel: "mercado_libre", display_name: "合成账号", status: "active" };
const catalogRow = { item_id: "MLC123", title: "标题旧值", family_name: null, mode: "traditional", status: "active", thumbnail: null, permalink: "https://example.invalid/MLC123", variations: [] };
const readRow = { ...catalogRow, description: "描述旧值", fingerprint: "a".repeat(64), title_fingerprint: "b".repeat(64), description_fingerprint: "c".repeat(64), read_state: "READY", title_editable: true, description_editable: true, max_title_length: 120 };
const plan = (overrides: Record<string, unknown> = {}) => ({ plan_id: "plan-synthetic", account_key: account.channel_account_key, status: "PREVIEW", version: 1, created_at: "2026-10-21T00:00:00Z", reason: "运营调整标题与描述", rows: [{ row_id: "row-1", item_id: "MLC123", field: "title", api_field: "title", before: "标题旧值", after: "标题新值", status: "READY", affected_item_ids: ["MLC123"] }], ...overrides });
const ok = (data: unknown) => new Response(JSON.stringify({ data }), { status: 200, headers: { "Content-Type": "application/json" } });
const failure = () => new Response(JSON.stringify({ error: { code: "internal_error" } }), { status: 503, headers: { "Content-Type": "application/json" } });

describe("PublishedContentPage", () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  let currentPlan: ReturnType<typeof plan>;
  let failCatalog: boolean;
  let failPreview: boolean;

  beforeEach(() => {
    window.history.replaceState({}, "", "/preview/react/channel/content");
    document.head.innerHTML = '<meta name="app-actor" content="synthetic-operator"><meta name="app-role" content="PUBLISHER"><meta name="csrf-token" content="synthetic-csrf">';
    currentPlan = plan(); failCatalog = false; failPreview = false;
    fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/channel/content/accounts") return ok({ accounts: [account] });
      if (url.pathname === "/api/v1/channel/content/accounts/synthetic-account/catalog") return failCatalog ? failure() : ok({ rows: [catalogRow], next_cursor: null, observed_at: "2026-10-21T00:00:00Z" });
      if (url.pathname === "/api/v1/channel/content/accounts/synthetic-account/read" && init?.method === "POST") {
        expect(JSON.parse(String(init.body))).toEqual({ item_ids: [catalogRow.item_id] });
        expect(new Headers(init.headers).get("Idempotency-Key")).toBeTruthy();
        return ok({ rows: [readRow] });
      }
      if (url.pathname === "/api/v1/channel/content/accounts/synthetic-account/preview" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        expect(body).toMatchObject({ reason: "运营调整标题与描述", targets: [{ item_id: "MLC123", expected_fingerprint: readRow.fingerprint, title: "标题新值" }] });
        expect(new Headers(init.headers).get("Idempotency-Key")).toBeTruthy();
        return failPreview ? failure() : ok(currentPlan);
      }
      if (url.pathname === "/api/v1/channel/content/accounts/synthetic-account/plans/plan-synthetic" && init?.method === "GET") return ok(currentPlan);
      if (url.pathname === "/api/v1/channel/content/accounts/synthetic-account/plans/plan-synthetic/confirm" && init?.method === "POST") {
        expect(JSON.parse(String(init.body))).toEqual({ expected_version: 1 });
        expect(new Headers(init.headers).get("Idempotency-Key")).toMatch(/^[a-f0-9]{32}$/);
        currentPlan = plan({ status: "SUCCEEDED", rows: [{ ...plan().rows[0], status: "SUCCEEDED" }] });
        return ok(currentPlan);
      }
      if (url.pathname === "/api/v1/channel/content/accounts/synthetic-account/plans/plan-unknown") return ok(currentPlan);
      if (url.pathname === "/api/v1/channel/content/accounts/synthetic-account/plans/plan-unknown/reconcile" && init?.method === "POST") {
        expect(new Headers(init.headers).get("Idempotency-Key")).toMatch(/^[a-f0-9]{32}$/);
        return ok(currentPlan);
      }
      if (url.pathname === "/api/v1/channel/content/accounts/synthetic-account/plans") return ok({ plans: [currentPlan] });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    vi.spyOn(crypto, "randomUUID").mockReturnValue("00000000-0000-4000-8000-000000000001");
  });
  afterEach(() => { vi.unstubAllGlobals(); sessionStorage.clear(); document.head.innerHTML = ""; vi.restoreAllMocks(); });

  it("reads envelope DTOs, previews a selected title, then requires explicit confirmation", async () => {
    render(<PublishedContentPage />);
    expect(await screen.findByRole("link", { name: "查看渠道商品" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "选择商品 标题旧值" }));
    fireEvent.click(screen.getByRole("button", { name: "编辑所选" }));
    const title = await screen.findByRole("textbox", { name: "标题：标题旧值" });
    expect(screen.queryByLabelText("统一标题")).not.toBeInTheDocument();
    expect(document.querySelector(".pc-target summary")?.textContent).toContain("已启用 0 个字段");
    fireEvent.click(screen.getByRole("checkbox", { name: "修改标题" }));
    fireEvent.change(title, { target: { value: "标题新值" } });
    fireEvent.click(screen.getByRole("button", { name: "预览改动" }));
    expect(await screen.findByText("标题新值")).toBeInTheDocument();
    expect(window.location.search).toContain("plan_id=plan-synthetic");
    expect(screen.getByRole("button", { name: "确认并执行" })).toBeInTheDocument();
    const confirmTrigger = screen.getByRole("button", { name: "确认并执行" });
    confirmTrigger.focus();
    fireEvent.click(confirmTrigger);
    const dialog = screen.getByRole("dialog", { name: "明确确认并执行" });
    expect(document.activeElement).toBe(dialog);
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "明确确认并执行" })).not.toBeInTheDocument());
    expect(document.activeElement).toBe(confirmTrigger);
    fireEvent.click(confirmTrigger);
    expect(screen.getByRole("dialog", { name: "明确确认并执行" })).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST" && String(init.body).includes("expected_version"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "明确确认并执行" }));
    expect(await screen.findByText(/确认已返回：已完成/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([input]) => String(input).includes("/confirm")).length).toBe(1);
  });

  it("restores UNKNOWN via URL and only offers idempotent reconciliation", async () => {
    currentPlan = plan({ plan_id: "plan-unknown", status: "UNKNOWN", rows: [{ ...plan().rows[0], status: "UNKNOWN", observed: { remote_status: "active", title: "标题旧值" }, observed_at: "2026-10-21T00:02:00Z" }] });
    window.history.replaceState({}, "", "/preview/react/channel/content?channel_account_key=synthetic-account&view=plans&plan_id=plan-unknown");
    render(<PublishedContentPage />);
    expect(await screen.findByText(/结果未知或正在提交/)).toBeInTheDocument();
    expect(screen.getByText(/remote_status/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "核对未确定结果" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "核对未确定结果" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/reconcile"))).toBe(true));
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/confirm"))).toBe(false);
  });

  it("marks Family scope as loaded-only across catalog pages and trusts preview for the shared impact set", async () => {
    const familyFirst = { ...catalogRow, item_id: "MLC100", title: "Family 色一", family_name: "合成 Family", mode: "user_product", user_product_id: "MLCU100", family_id: "987" };
    const familySecond = { ...familyFirst, item_id: "MLC101", title: "Family 色二", user_product_id: "MLCU101" };
    const familyReads = [familyFirst, familySecond].map((row, index) => ({
      ...row, description: `旧描述${index + 1}`, fingerprint: String(index + 1).repeat(64),
      title_fingerprint: "a".repeat(64), description_fingerprint: String(index + 3).repeat(64),
      title_scope_id: "family:987", affected_item_ids: ["MLC100", "MLC101"], read_state: "READY",
      title_editable: true, description_editable: true, max_title_length: 120,
    }));
    const sharedPlan = plan({ plan_id: "plan-family", rows: [{ ...plan().rows[0], row_id: "family-title", item_id: "MLC100", api_field: "family_name", before: "合成 Family", after: "新 Family 名称", affected_item_ids: ["MLC100", "MLC101"] }] });
    let previewBody: Record<string, unknown> | null = null;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/channel/content/accounts") return ok({ accounts: [account] });
      if (url.pathname.endsWith("/catalog")) {
        return url.searchParams.get("cursor") === "family-page-2"
          ? ok({ rows: [familySecond], next_cursor: null })
          : ok({ rows: [familyFirst], next_cursor: "family-page-2" });
      }
      if (url.pathname.endsWith("/read") && init?.method === "POST") {
        const ids = JSON.parse(String(init.body)).item_ids as string[];
        return ok({ rows: familyReads.filter((row) => ids.includes(row.item_id)) });
      }
      if (url.pathname.endsWith("/preview") && init?.method === "POST") {
        previewBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return ok(sharedPlan);
      }
      throw new Error(`unexpected request ${url.pathname}`);
    });

    render(<PublishedContentPage />);
    const familyCheckbox = await screen.findByRole("checkbox", { name: "选择当前已载入的 Family 项目 合成 Family" });
    expect(screen.getByText("1 个已载入链接项目")).toBeInTheDocument();
    expect(await screen.findByText(/目录仍有下一页；当前 Family/)).toBeInTheDocument();
    fireEvent.click(familyCheckbox);
    fireEvent.click(screen.getByRole("button", { name: "载入更多" }));
    expect(await screen.findByText("2 个已载入链接项目")).toBeInTheDocument();
    expect(familyCheckbox).toHaveProperty("indeterminate", true);
    expect(screen.getByText("已选 1 项（最多 50）")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "编辑所选" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: "修改 Family 共用名称（平台生成各链接标题）" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Family 共用名称：Family 色一" }), { target: { value: "新 Family 名称" } });
    fireEvent.click(screen.getByRole("button", { name: "预览改动" }));

    expect(await screen.findByText("影响链接：MLC100、MLC101")).toBeInTheDocument();
    expect(previewBody).toMatchObject({ targets: [{ item_id: "MLC100", title: "新 Family 名称" }] });
  });

  it("keeps bulk enabled state mixed with per-item overrides and omits every disabled field", async () => {
    const secondListing = { ...catalogRow, item_id: "MLC124", title: "第二件旧标题" };
    const secondRead = { ...readRow, ...secondListing, fingerprint: "d".repeat(64), title_fingerprint: "e".repeat(64), description_fingerprint: "f".repeat(64), description: "第二件旧描述" };
    const reads = [readRow, secondRead];
    const previewBodies: Array<{ targets: Array<Record<string, unknown>> }> = [];
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/channel/content/accounts") return ok({ accounts: [account] });
      if (url.pathname.endsWith("/catalog")) return ok({ rows: [catalogRow, secondListing], next_cursor: null });
      if (url.pathname.endsWith("/read") && init?.method === "POST") return ok({ rows: reads });
      if (url.pathname.endsWith("/preview") && init?.method === "POST") {
        previewBodies.push(JSON.parse(String(init.body)) as { targets: Array<Record<string, unknown>> });
        return ok(plan({ rows: [
          { ...plan().rows[0], item_id: "MLC123", field: "description", after: "第一件新描述" },
          { ...plan().rows[0], item_id: "MLC124", field: "title", after: "统一标题" },
        ] }));
      }
      throw new Error(`unexpected request ${url.pathname}`);
    });

    render(<PublishedContentPage />);
    fireEvent.click(await screen.findByRole("checkbox", { name: "选择商品 标题旧值" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "选择商品 第二件旧标题" }));
    fireEvent.click(screen.getByRole("button", { name: "编辑所选" }));
    const bulkTitle = await screen.findByRole("checkbox", { name: "修改所有可编辑标题" });
    fireEvent.click(bulkTitle);
    fireEvent.change(screen.getByRole("textbox", { name: "统一标题" }), { target: { value: "统一标题" } });

    fireEvent.click(screen.getAllByRole("checkbox", { name: "修改标题" })[0]!);
    const mixedTitle = screen.getByRole("checkbox", { name: "修改所有可编辑标题（部分项目已启用）" });
    expect(mixedTitle).toHaveProperty("indeterminate", true);
    expect(mixedTitle).not.toBeChecked();
    expect(screen.getByRole("textbox", { name: "统一标题" })).toBeDisabled();

    fireEvent.click(screen.getAllByRole("checkbox", { name: "修改描述（此字段按链接独立处理）" })[0]!);
    fireEvent.change(screen.getByRole("textbox", { name: "描述：标题旧值" }), { target: { value: "第一件新描述" } });
    fireEvent.click(screen.getByRole("button", { name: "预览改动" }));

    await screen.findByText("第一件新描述");
    expect(previewBodies[0]?.targets).toEqual([
      { item_id: "MLC123", expected_fingerprint: readRow.fingerprint, description: "第一件新描述" },
      { item_id: "MLC124", expected_fingerprint: secondRead.fingerprint, title: "统一标题" },
    ]);
  });

  it("keeps a SENDING item unresolved after read-only reconciliation", async () => {
    currentPlan = plan({ plan_id: "plan-sending", status: "RUNNING", rows: [{ ...plan().rows[0], status: "SENDING" }] });
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/channel/content/accounts") return ok({ accounts: [account] });
      if (url.pathname.endsWith("/plans/plan-sending/reconcile") && init?.method === "POST") return ok(currentPlan);
      if (url.pathname.endsWith("/plans/plan-sending")) return ok(currentPlan);
      if (url.pathname.endsWith("/plans")) return ok({ plans: [currentPlan] });
      throw new Error(`unexpected request ${url.pathname}`);
    });
    window.history.replaceState({}, "", "/preview/react/channel/content?channel_account_key=synthetic-account&view=plans&plan_id=plan-sending");

    render(<PublishedContentPage />);
    expect(await screen.findByText(/结果未知或正在提交/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "核对未确定结果" }));
    expect(await screen.findByText(/对账后仍有结果未知或正在提交的字段/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "核对未确定结果" })).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/confirm"))).toBe(false);
  });

  it("restores a PREVIEW by deep link but keeps confirmation Publisher/Admin-only", async () => {
    document.querySelector<HTMLMetaElement>('meta[name="app-role"]')!.content = "EDITOR";
    window.history.replaceState({}, "", "/preview/react/channel/content?channel_account_key=synthetic-account&view=plans&plan_id=plan-synthetic");
    render(<PublishedContentPage />);
    expect(await screen.findByText("标题新值")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认并执行" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "明确确认并执行" })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("shows API failures without turning them into a draft or execution", async () => {
    failCatalog = true;
    render(<PublishedContentPage />);
    expect(await screen.findByText(/目录读取失败/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "预览改动" })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("restores a deep-linked plan and keeps it readable after a failed preview", async () => {
    failPreview = true;
    render(<PublishedContentPage />);
    expect(await screen.findByRole("link", { name: "查看渠道商品" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "选择商品 标题旧值" }));
    fireEvent.click(screen.getByRole("button", { name: "编辑所选" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: "修改标题" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "标题：标题旧值" }), { target: { value: "标题新值" } });
    fireEvent.click(screen.getByRole("button", { name: "预览改动" }));
    expect((await screen.findAllByText(/预览失败/)).length).toBeGreaterThan(0);
    expect(screen.getAllByRole("alert").some((alert) => alert.textContent?.includes("预览失败"))).toBe(true);
    expect(screen.getByRole("textbox", { name: "标题：标题旧值" })).toHaveValue("标题新值");
  });

  it("retries initial catalog loading when account-effect cleanup aborts its first request", async () => {
    let catalogCalls = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/channel/content/accounts") return ok({ accounts: [account] });
      if (url.pathname.endsWith("/catalog")) {
        catalogCalls += 1;
        if (catalogCalls === 1) {
          return await new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
          });
        }
        return ok({ rows: [catalogRow], next_cursor: null, observed_at: "2026-10-21T00:00:00Z" });
      }
      throw new Error(`unexpected request ${url.pathname}`);
    });

    const { rerender } = render(<PublishedContentPage />);
    await waitFor(() => expect(catalogCalls).toBe(1));
    // Changing the product scope recreates loadCatalog and cleans up the in-flight effect.
    rerender(<PublishedContentPage productKey="MLC123" />);

    expect(await screen.findByRole("checkbox", { name: "选择商品 标题旧值" })).toBeInTheDocument();
    expect(catalogCalls).toBe(2);
    expect(screen.getByText(/已载入 1 个商品/)).toBeInTheDocument();
  });

  it("reports the merged row count after loading another page", async () => {
    const secondListing = { ...catalogRow, item_id: "MLC124", title: "第二件旧标题" };
    const thirdListing = { ...catalogRow, item_id: "MLC125", title: "第三件旧标题" };
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/channel/content/accounts") return ok({ accounts: [account] });
      if (url.pathname.endsWith("/catalog")) {
        return url.searchParams.get("cursor") === "page-2"
          ? ok({ rows: [thirdListing], next_cursor: null })
          : ok({ rows: [catalogRow, secondListing], next_cursor: "page-2" });
      }
      throw new Error(`unexpected request ${url.pathname}`);
    });

    render(<PublishedContentPage />);
    expect(await screen.findByText(/已载入 2 个商品/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "载入更多" }));

    expect(await screen.findByText("累计载入 3 个商品。" )).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "选择商品 第三件旧标题" })).toBeInTheDocument();
  });
});
