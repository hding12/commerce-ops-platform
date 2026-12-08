import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ProductProfilePage } from "./ProductProfilePage";
import { ProductIdentityContext, ProductWorkspaceContext } from "../../shared/components/productWorkspaceContext";

const detail = { product_key: "p-1", name: "Zapato", product_type_key: "calzado", status: "active", revision_id: "rev-1", revision_number: 1, style_count: 1, variant_count: 2, active_variant_count: 2, thumbnail_sha256: null, thumbnail_hero_version_name: null, merged_target: null };
const management = { product_key: "p-1", revision_id: "rev-1", status: "active", name: "Zapato", description: "Formal", editable_fields: ["description"], actions: ["edit", "archive", "restore", "resume"], blockers: [] };
const source = { revision_id: "source-rev-1", source_description: "Origen interno" };
const note = { note_id: "note-1", label: "Composición", original_field: { value_json: "{\"value\":\"Algodón\"}" }, scope: "product", review_note: null, version: 0, reviewed: false };
const envelope = (data: unknown) => new Response(JSON.stringify({ data }), { status: 200, headers: { "Content-Type": "application/json" } });
function installProfileFetch(post: (url: string, init: RequestInit) => Response | Promise<Response> = () => envelope({ ok: true })) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input);
    if (init.method === "POST") return post(url, init);
    if (url.endsWith("/detail")) return envelope(detail);
    if (url.endsWith("/management")) return envelope(management);
    if (url.endsWith("/source-description")) return envelope(source);
    if (url.endsWith("/intake-notes")) return envelope({ product_key: "p-1", items: [note] });
    throw new Error(`Unexpected URL ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("ProductProfilePage", () => {
  it("uses the workspace detail on first render without requesting it again", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear();
    const fetchMock = installProfileFetch();
    render(<MemoryRouter><ProductWorkspaceContext value={true}><ProductIdentityContext value={{ detail, status: "ready", setDetail: vi.fn(), refresh: vi.fn() }}><ProductProfilePage productKey="p-1" /></ProductIdentityContext></ProductWorkspaceContext></MemoryRouter>);
    expect(await screen.findByText("Formal")).toBeVisible();
    expect(fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/detail"))).toHaveLength(0);
    expect(fetchMock.mock.calls.filter(([input]) => /\/(management|source-description|intake-notes)$/.test(String(input)))).toHaveLength(3);
  });
  it("shows the saved description and the existing channel entry without entering edit", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear(); installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    expect(await screen.findByText("Formal")).toBeVisible();
    expect(screen.getByRole("link", { name: "渠道链接与状态" })).toHaveAttribute("href", "/products/p-1/channels");
  });

  it("protects management and note drafts when leaving through a page link", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear(); installProfileFetch(); renderNavigationFixture();
    await screen.findByRole("button", { name: "编辑商品资料" });
    fireEvent.click(screen.getByRole("button", { name: "编辑商品资料" }));
    fireEvent.change(screen.getByLabelText("商品名称（es-CL）"), { target: { value: "Nuevo nombre" } });
    fireEvent.change(screen.getByLabelText("内部核对说明"), { target: { value: "待保存核对" } });
    fireEvent.click(screen.getByRole("link", { name: "商品列表" }));
    expect(screen.getByRole("alertdialog", { name: "有未保存的更改" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "继续编辑" }));
    expect(screen.getByLabelText("商品名称（es-CL）")).toHaveValue("Nuevo nombre");
    expect(screen.getByLabelText("内部核对说明")).toHaveValue("待保存核对");
    expect(screen.getByRole("button", { name: "移除到历史区" })).toBeDisabled();
  });

  it("preserves another section's draft after saving an intake note", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear(); installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("button", { name: "编辑商品资料" });
    fireEvent.click(screen.getByRole("button", { name: "编辑商品资料" }));
    fireEvent.change(screen.getByLabelText("商品名称（es-CL）"), { target: { value: "Conservar nombre" } });
    fireEvent.click(screen.getByRole("button", { name: "编辑原始描述" }));
    fireEvent.change(screen.getByLabelText("原始描述"), { target: { value: "保留来源输入" } });
    fireEvent.change(screen.getByLabelText("内部核对说明"), { target: { value: "已核对" } });
    fireEvent.click(screen.getByRole("button", { name: "保存核对说明" }));
    await screen.findByText("已保存。", { selector: "span" });
    expect(screen.getByLabelText("商品名称（es-CL）")).toHaveValue("Conservar nombre");
    expect(screen.getByLabelText("原始描述")).toHaveValue("保留来源输入");
  });

  it("loads an authorized thumbnail and offers a retry after image failure", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear();
    const original = installProfileFetch();
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => String(input).endsWith("/detail") ? Promise.resolve(envelope({ ...detail, thumbnail_sha256: "a".repeat(64) })) : original(input, init)));
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    const image = await screen.findByRole("img", { name: "Zapato" });
    expect(image).toHaveAttribute("src", `/api/v1/products/p-1/gallery/${"a".repeat(64)}?rendition=thumbnail`);
    fireEvent.error(image);
    fireEvent.click(screen.getByRole("button", { name: "重新加载图片" }));
    expect(screen.getByRole("img", { name: "Zapato" })).toHaveAttribute("src", expect.stringContaining("retry=1"));
  });

  it("distinguishes a successful save from a failed auxiliary refresh", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear(); let saved = false;
    const original = installProfileFetch(() => { saved = true; return envelope({ ok: true }); });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => saved && String(input).endsWith("/source-description") ? Promise.resolve(new Response("{}", { status: 503 })) : original(input, init)));
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("button", { name: "编辑商品资料" });
    fireEvent.click(screen.getByRole("button", { name: "编辑商品资料" }));
    fireEvent.change(screen.getByLabelText("变更理由"), { target: { value: "校正" } });
    fireEvent.click(screen.getByRole("button", { name: "确认编辑商品资料" }));
    expect(await screen.findByText(/已保存，但部分最新资料读取失败/)).toBeVisible();
    expect(original.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("keeps drafts visible and guarded when a background detail refresh fails", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear(); let detailReads = 0;
    const original = installProfileFetch();
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/detail") && ++detailReads > 1) return Promise.resolve(new Response("{}", { status: 503 }));
      if (url.endsWith("/source-description")) return Promise.resolve(new Response("{}", { status: 503 }));
      return original(input, init);
    }));
    renderNavigationFixture();
    await screen.findByRole("button", { name: "编辑商品资料" });
    fireEvent.click(screen.getByRole("button", { name: "编辑商品资料" }));
    fireEvent.change(screen.getByLabelText("商品名称（es-CL）"), { target: { value: "Conservar borrador" } });
    fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
    await screen.findByRole("button", { name: "重新读取商品资料" });
    expect(screen.getByLabelText("商品名称（es-CL）")).toHaveValue("Conservar borrador");
    expect(screen.getByRole("button", { name: "确认编辑商品资料" })).toBeDisabled();
    fireEvent.click(screen.getByRole("link", { name: "商品列表" }));
    expect(screen.getByRole("alertdialog", { name: "有未保存的更改" })).toBeInTheDocument();
  });

  it("retains the note-only dirty guard when notes fail to refresh", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear(); let noteReads = 0;
    const original = installProfileFetch();
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/intake-notes") && ++noteReads > 1) return Promise.resolve(new Response("{}", { status: 503 }));
      if (url.endsWith("/source-description")) return Promise.resolve(new Response("{}", { status: 503 }));
      return original(input, init);
    }));
    renderNavigationFixture();
    await screen.findByLabelText("内部核对说明");
    fireEvent.change(screen.getByLabelText("内部核对说明"), { target: { value: "保留核对草稿" } });
    fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
    await screen.findByText("核对记录读取失败。");
    fireEvent.click(screen.getByRole("link", { name: "商品列表" }));
    expect(screen.getByRole("alertdialog", { name: "有未保存的更改" })).toBeInTheDocument();
  });

  it("renders detail while management, source and notes remain pending", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    let release!: (response: Response) => void;
    const managementPending = new Promise<Response>((resolve) => { release = resolve; });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/management")) return managementPending;
      if (url.endsWith("/detail")) return Promise.resolve(envelope(detail));
      if (url.endsWith("/source-description")) return Promise.resolve(envelope(source));
      if (url.endsWith("/intake-notes")) return Promise.reject(new Error("synthetic notes failure"));
      return Promise.reject(new Error(`Unexpected URL ${url}`));
    }));
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    expect(await screen.findByRole("heading", { name: "Zapato" })).toBeInTheDocument();
    expect(screen.getByText("p-1")).toBeInTheDocument();
    expect(screen.getByText("正在读取商品管理状态…")).toBeInTheDocument();
    expect(await screen.findByText("Origen interno")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "编辑原始描述" })).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("核对记录读取失败");
    expect(screen.queryByRole("button", { name: "编辑商品资料" })).not.toBeInTheDocument();
    release(envelope(management));
    await waitFor(() => expect(screen.getByRole("button", { name: "编辑商品资料" })).toBeEnabled());
    expect(screen.getByRole("alert")).toHaveTextContent("核对记录读取失败");
  });

  function renderNavigationFixture() {
    Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value() { this.setAttribute("open", ""); } });
    Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, value() { this.removeAttribute("open"); } });
    return render(<MemoryRouter initialEntries={["/products/p-1"]}>
      <Link to="/products">全局商品导航</Link>
      <Routes><Route path="/products/p-1" element={<ProductProfilePage productKey="p-1" />} />
        <Route path="/products" element={<h1>商品列表目的页</h1>} /></Routes>
    </MemoryRouter>);
  }

  it.each(["EDITOR", "PUBLISHER", "ADMIN"])("links active products directly to publish for %s", async (role) => {
    document.head.innerHTML = `<meta name="app-actor" content="alice"><meta name="app-role" content="${role}">`;
    sessionStorage.clear();
    const fetchMock = installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    expect(screen.getByRole("link", { name: "去渠道发布" })).toHaveAttribute("href", "/channel/plans/new?product_key=p-1");
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  });

  it("does not offer direct publish to viewers", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="VIEWER">';
    sessionStorage.clear();
    installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    expect(screen.queryByRole("link", { name: "去渠道发布" })).not.toBeInTheDocument();
  });

  it.each(["商品列表", "全局商品导航"])("keeps a dirty source draft when continuing editing after %s navigation", async (linkName) => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear();
    const fetchMock = installProfileFetch();
    renderNavigationFixture();
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "编辑原始描述" }));
    fireEvent.change(screen.getByLabelText("原始描述"), { target: { value: "待保留的草稿" } });
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "仍在核对" } });
    fireEvent.click(screen.getByRole("link", { name: linkName }));
    expect(screen.getByRole("alertdialog", { name: "原始描述尚未保存" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "商品列表目的页" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "继续编辑" }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(screen.getByLabelText("原始描述")).toHaveValue("待保留的草稿");
    expect(screen.getByLabelText("修改理由")).toHaveValue("仍在核对");
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  });

  it("only navigates away from a dirty source draft after explicit discard", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear();
    const fetchMock = installProfileFetch();
    renderNavigationFixture();
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "编辑原始描述" }));
    fireEvent.change(screen.getByLabelText("原始描述"), { target: { value: "明确放弃的草稿" } });
    fireEvent.click(screen.getByRole("link", { name: "商品列表" }));
    fireEvent.click(screen.getByRole("button", { name: "放弃更改" }));
    expect(await screen.findByRole("heading", { name: "商品列表目的页" })).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  });

  it("does not block navigation for an unchanged source editor", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear(); installProfileFetch(); renderNavigationFixture();
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "编辑原始描述" }));
    fireEvent.click(screen.getByRole("link", { name: "商品列表" }));
    expect(await screen.findByRole("heading", { name: "商品列表目的页" })).toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it.each(["VIEWER", "EDITOR", "PUBLISHER", "ADMIN"])("explains Viewer restrictions without changing %s capabilities", async (role) => {
    document.head.innerHTML = `<meta name="app-actor" content="alice"><meta name="app-role" content="${role}">`;
    sessionStorage.clear(); const fetchMock = installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    for (const name of ["编辑商品资料", "移除到历史区", "编辑原始描述"]) {
      if (role === "VIEWER") expect(screen.getByRole("button", { name })).toBeDisabled();
      else expect(screen.getByRole("button", { name })).toBeEnabled();
    }
    if (role === "VIEWER") expect(screen.getByText(/可查看商品资料，但不可编辑或归档/)).toBeInTheDocument();
    else expect(screen.queryByText(/可查看商品资料，但不可编辑或归档/)).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  });

  it("keeps a merged source read-only while preserving its history and target link", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear();
    const mergedDetail = { ...detail, status: "archived", merged_target: "p-target" };
    const mergedManagement = { ...management, status: "archived", actions: ["restore"] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (init.method === "POST") return envelope({ ok: true });
      if (url.endsWith("/detail")) return envelope(mergedDetail);
      if (url.endsWith("/management")) return envelope(mergedManagement);
      if (url.endsWith("/source-description")) return envelope(source);
      if (url.endsWith("/intake-notes")) return envelope({ product_key: "p-1", items: [note] });
      throw new Error(`Unexpected URL ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MemoryRouter><ProductProfilePage productKey="p-1" measurementsSlot={(disabled) => <button type="button" disabled={disabled}>添加尺码记录</button>} /></MemoryRouter>);

    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    expect(screen.getByRole("region", { name: "商品已合并" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "打开合并后的商品" })).toHaveAttribute("href", "/products/p-target");
    expect(screen.getByText(/此商品已合并，仅保留历史查看/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "库存与分配" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "恢复到停售" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "添加尺码记录" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "编辑原始描述" })).toBeDisabled();
    expect(screen.getByLabelText("内部核对说明")).toBeDisabled();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  });

  it.each([
    ["forbidden", 403, "当前账号没有执行此操作的权限。"],
    ["not_found", 404, "请求的内容已不存在，请刷新后核对。"],
  ] as const)("shows a safe %s error and a route back to the product list", async (code, statusCode, message) => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (init.method === "POST") throw new Error("Unexpected write request");
      if (url.endsWith("/detail")) return new Response(JSON.stringify({ error: { code } }), { status: statusCode });
      if (url.endsWith("/management")) return envelope(management);
      if (url.endsWith("/source-description")) return envelope(source);
      if (url.endsWith("/intake-notes")) return envelope({ product_key: "p-1", items: [note] });
      throw new Error(`Unexpected URL ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);

    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByRole("link", { name: "返回商品列表" })).toHaveAttribute("href", "/products");
    expect(screen.queryByRole("heading", { name: "Zapato" })).not.toBeInTheDocument();
    expect(screen.queryByText("Origen interno")).not.toBeInTheDocument();
    expect(screen.queryByText("Algodón")).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  });

  it("reads actual data envelopes and keeps source notes separate from formal description", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    expect(await screen.findByRole("heading", { level: 1, name: "Zapato" })).toBeInTheDocument();
    expect(screen.getByText("Origen interno")).toBeInTheDocument();
    expect(screen.getByText("Algodón")).toBeInTheDocument();
    expect(screen.getByText(/仅供内部参考/)).toBeInTheDocument();
  });

  it("locates a resume blocker and explains the failed media requirement", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    const stoppedDetail = { ...detail, status: "stopped" };
    const stoppedManagement = {
      ...management,
      status: "stopped",
      actions: ["edit", "archive"],
      blockers: [{ field: "styles[0].variants[0].media", code: "media_hero_missing" }],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/detail")) return envelope(stoppedDetail);
      if (url.endsWith("/management")) return envelope(stoppedManagement);
      if (url.endsWith("/source-description")) return envelope(source);
      if (url.endsWith("/intake-notes")) return envelope({ product_key: "p-1", items: [note] });
      throw new Error(`Unexpected URL ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);

    expect(await screen.findByText("当前限制：款式 1 · 变体 1 · 图片：缺少主图")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "恢复销售" })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls).toHaveLength(4);
  });

  it("preserves an edited source draft when retrying a failed notes section", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    let notesReads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/detail")) return envelope(detail);
      if (url.endsWith("/management")) return envelope(management);
      if (url.endsWith("/source-description")) return envelope(source);
      if (url.endsWith("/intake-notes")) { notesReads++; return notesReads === 1 ? Promise.reject(new Error("synthetic notes failure")) : envelope({ product_key: "p-1", items: [note] }); }
      throw new Error(`Unexpected URL ${url}`);
    }));
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { name: "Zapato" });
    expect(await screen.findByRole("alert")).toHaveTextContent("核对记录读取失败");
    fireEvent.click(screen.getByRole("button", { name: "编辑原始描述" }));
    fireEvent.change(screen.getByLabelText("原始描述"), { target: { value: "保留来源草稿" } });
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "校对来源" } });
    fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
    expect(await screen.findByLabelText("原始描述")).toHaveValue("保留来源草稿");
    expect(screen.getByLabelText("修改理由")).toHaveValue("校对来源");
    expect(notesReads).toBe(2);
  });

  it("shows the completed save state after the updated Revision reloads", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    let saved = false;
    let releaseNotes!: (response: Response) => void;
    const notesPending = new Promise<Response>((resolve) => { releaseNotes = resolve; });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (init.method === "POST") { saved = true; return envelope({ product_key: "p-1", revision_id: "rev-2", revision_number: 2 }); }
      if (url.endsWith("/detail")) return envelope(saved ? { ...detail, revision_id: "rev-2", revision_number: 2 } : detail);
      if (url.endsWith("/management")) return envelope(saved ? { ...management, revision_id: "rev-2", description: "Nueva descripción" } : management);
      if (url.endsWith("/source-description")) return envelope(source);
      if (url.endsWith("/intake-notes")) return saved ? notesPending : envelope({ product_key: "p-1", items: [note] });
      throw new Error(`Unexpected URL ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "编辑商品资料" }));
    fireEvent.change(screen.getByLabelText("商品描述"), { target: { value: "Nueva descripción" } });
    fireEvent.change(screen.getByLabelText("变更理由"), { target: { value: "Corregir descripción" } });
    fireEvent.click(screen.getByRole("button", { name: "确认编辑商品资料" }));
    expect(await screen.findByText("已保存。正在读取最新资料…", { selector: "span" })).toBeInTheDocument();
    releaseNotes(envelope({ product_key: "p-1", items: [note] }));
    expect(await screen.findByText("已保存。", { selector: "span" })).toBeInTheDocument();
    expect(screen.queryByText(/正在读取最新资料/)).not.toBeInTheDocument();
    expect(screen.getByText("rev-2")).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("refreshes sibling revisions without discarding an open management form", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    const fetchMock = installProfileFetch();
    const view = render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "编辑商品资料" }));
    fireEvent.change(screen.getByLabelText("商品描述"), { target: { value: "Texto en edición" } });
    view.rerender(<MemoryRouter><ProductProfilePage productKey="p-1" externalRevision="rev-sibling" /></MemoryRouter>);
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/detail"))).toHaveLength(2));
    expect(screen.getByLabelText("商品描述")).toHaveValue("Texto en edición");
  });

  it("preserves typed management inputs on a revision conflict", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    let conflicted = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (init.method === "POST") { conflicted = true; return new Response(JSON.stringify({ error: { code: "invalid_state", details: { reason: "revision_conflict" } } }), { status: 409 }); }
      if (url.endsWith("/detail")) return envelope(conflicted ? { ...detail, revision_id: "rev-2", revision_number: 2 } : detail);
      if (url.endsWith("/management")) return envelope(conflicted ? { ...management, revision_id: "rev-2" } : management);
      if (url.endsWith("/source-description")) return envelope(source);
      if (url.endsWith("/intake-notes")) return envelope({ product_key: "p-1", items: [note] });
      throw new Error(`Unexpected URL ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "编辑商品资料" }));
    fireEvent.change(screen.getByLabelText("商品描述"), { target: { value: "人工修订内容" } });
    fireEvent.change(screen.getByLabelText("变更理由"), { target: { value: "校正文案" } });
    fireEvent.click(screen.getByRole("button", { name: "确认编辑商品资料" }));
    expect(await screen.findByText(/已被其他操作更新/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "确认编辑商品资料" })).toBeDisabled();
    expect(screen.getByLabelText("商品描述")).toHaveValue("人工修订内容");
    expect(screen.getByLabelText("变更理由")).toHaveValue("校正文案");
    fireEvent.click(screen.getByRole("button", { name: "获取最新版本" }));
    await waitFor(() => expect(screen.getByText("rev-2")).toBeInTheDocument());
    expect(screen.getByLabelText("商品描述")).toHaveValue("人工修订内容");
    fireEvent.click(screen.getByRole("button", { name: "确认编辑商品资料" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(2));
    const latestBody = JSON.parse(String(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")[1]?.[1]?.body)) as { expected_revision_id: string };
    expect(latestBody.expected_revision_id).toBe("rev-2");
  });

  it("keeps conflict refresh required when an auxiliary read fails", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    let postFailed = false; let managementReads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (init.method === "POST") { postFailed = true; return new Response(JSON.stringify({ error: { code: "invalid_state", details: { reason: "revision_conflict" } } }), { status: 409 }); }
      if (url.endsWith("/detail")) return envelope(detail);
      if (url.endsWith("/management")) { managementReads++; return managementReads === 2 ? new Response("{}", { status: 503 }) : envelope(management); }
      if (url.endsWith("/source-description")) return envelope(source);
      if (url.endsWith("/intake-notes")) return envelope({ product_key: "p-1", items: [note] });
      throw new Error(`Unexpected URL ${url}`);
    }));
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "编辑商品资料" }));
    fireEvent.change(screen.getByLabelText("商品描述"), { target: { value: "草稿保留" } });
    fireEvent.change(screen.getByLabelText("变更理由"), { target: { value: "revision conflict" } });
    fireEvent.click(screen.getByRole("button", { name: "确认编辑商品资料" }));
    expect(await screen.findByText(/已被其他操作更新/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "确认编辑商品资料" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "获取最新版本" }));
    expect(await screen.findByText(/部分资料未能读取/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "获取最新版本" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "获取最新版本" }));
    expect(await screen.findByLabelText("商品描述")).toHaveValue("草稿保留");
    expect(postFailed).toBe(true);
  });

  it("uses the source-description endpoint's own revision and cancel restores its saved value", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    const fetchMock = installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "编辑原始描述" }));
    fireEvent.change(screen.getByLabelText("原始描述"), { target: { value: "尚未保存的修改" } });
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(screen.getByText("Origen interno")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "编辑原始描述" }));
    fireEvent.change(screen.getByLabelText("原始描述"), { target: { value: "待保存备注" } });
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "来源校对" } });
    fireEvent.click(screen.getByRole("button", { name: "保存内部备注" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => {
      if (init?.method !== "POST") return false;
      const body = JSON.parse(String(init.body)) as { expected_revision_id: string; source_description: string };
      return body.expected_revision_id === "source-rev-1" && body.source_description === "待保存备注";
    })).toBe(true));
  });

  it("requires explicit archive confirmation and freezes/retries the original unknown request", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.clear();
    let postCount = 0; let firstKey = "";
    installProfileFetch((_url, init) => {
      postCount += 1; const key = new Headers(init.headers).get("Idempotency-Key") ?? "";
      if (!firstKey) firstKey = key;
      expect(key).toBe(firstKey);
      return postCount === 1 ? Promise.reject(new Error("offline")) : envelope({ ok: true });
    });
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    fireEvent.click(screen.getByRole("button", { name: "移除到历史区" }));
    expect(screen.getByRole("button", { name: "确认移除到历史区" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText("我确认将商品移入历史区（保留商品与渠道历史）"));
    fireEvent.change(screen.getByLabelText("变更理由"), { target: { value: "停用旧款" } });
    fireEvent.click(screen.getByRole("button", { name: "确认移除到历史区" }));
    expect(await screen.findByText(/请求结果未知/)).toBeInTheDocument();
    const saved = JSON.parse(sessionStorage.getItem("commerce-ops.product-profile.pending.v1.alice.p-1") ?? "null") as { body: { action: string }; key: string };
    expect(saved.body.action).toBe("archive");
    fireEvent.click(screen.getByRole("button", { name: "用原请求重试" }));
    await waitFor(() => expect(postCount).toBe(2));
    expect(sessionStorage.getItem("commerce-ops.product-profile.pending.v1.alice.p-1")).toBeNull();
  });

  it("does not write when actor identity is missing or read-only", async () => {
    document.head.innerHTML = "";
    const fetchMock = installProfileFetch();
    const { rerender } = render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    expect(screen.getByRole("button", { name: "编辑商品资料" })).toBeDisabled();
    document.head.innerHTML = '<meta name="app-actor" content="alice">';
    rerender(<MemoryRouter><ProductProfilePage productKey="p-1" disabled /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    expect(screen.getByRole("button", { name: "编辑商品资料" })).toBeDisabled();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  });

  it("blocks malformed or cross-action pending records instead of overwriting them", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    sessionStorage.setItem("commerce-ops.product-profile.pending.v1.alice.p-1", JSON.stringify({ actor: "alice", productKey: "p-1", endpoint: "/api/v1/products/p-1/management", action: "management", key: "old", body: { action: "resume", expected_revision_id: "rev-1", change_reason: "bad", unexpected: true } }));
    const fetchMock = installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    await screen.findByRole("heading", { level: 1, name: "Zapato" });
    expect(screen.getByRole("alert")).toHaveTextContent("发现无法验证的未决请求");
    expect(screen.getByRole("button", { name: "编辑商品资料" })).toBeDisabled();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  });
});
