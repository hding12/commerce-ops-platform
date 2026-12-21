import { createHash } from "node:crypto";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createMemoryRouter, Link, Route, RouterProvider, Routes, useLocation, useParams } from "react-router-dom";
import { ProductMediaPage } from "./ProductMediaPage";

const a = "a".repeat(64); const b = "b".repeat(64); const c = "c".repeat(64);
const uploadHash1 = "039058c6f2c0cb492c533b0a4d14ef77cc0f78abccced5287d84a1a2011cfb81";
const uploadHash2 = "06df4f7e1394f1c57cc6583fba4d8060a5a66f4f4771c14aeff6b9af8a28c9b3";
const assetA = { sha256: a, basename: "synthetic-a.webp", image_format: "webp", width: 320, height: 320, byte_size: 1200, created_at: "2026-10-20T00:00:00Z" };
const assetB = { sha256: b, basename: "synthetic-b.webp", image_format: "webp", width: 320, height: 320, byte_size: 1300, created_at: "2026-10-20T00:00:00Z" };
const workspace = { product_key: "p-media", product_name: "Synthetic product", product_status: "active", product_type_key: "clothing", revision_id: "rev-7", revision_number: 7, style_count: 1, variant_count: 2, active_variant_count: 2, styles: [{ style_id: "s1", style_key: "ST-1", name: "Rayas", status: "active", variants: [
  { media_group_id: "mg-" + a, shared_detail_media: true, variant_id: "v1", variant_key: "V-1", status: "active", dimensions: { color: "azul", size: "M" }, internal_sku: "SKU-1", name: "Azul M", detail_media: [{ sha256: a, filename: "synthetic-a.webp" }, { sha256: b, filename: "synthetic-b.webp" }] },
  { media_group_id: "mg-" + b, shared_detail_media: true, variant_id: "v2", variant_key: "V-2", status: "active", dimensions: { color: "rojo", size: "S" }, internal_sku: "SKU-2", name: "Azul S", detail_media: [] },
] }], product_facts: { material: "algodón" } };
const heroReady = { hero_version_id: "hero-ready", product_key: "p-media", version_name: "Ready invierno", status: "ready", created_at: "2026-10-10T00:00:00Z", updated_at: "2026-10-19T00:00:00Z", bindings: [{ variant_id: "v1", sha256: a }] };
const heroDraft = { hero_version_id: "hero-draft", product_key: "p-media", version_name: "Draft primavera", status: "draft", created_at: "2026-10-18T00:00:00Z", updated_at: "2026-10-20T00:00:00Z", bindings: [{ variant_id: "v1", sha256: b }] };
const initialHeroes = [heroReady, heroDraft];
const testRouters: Array<ReturnType<typeof createMemoryRouter>> = [];
const response = (data: unknown, status = 200) => new Response(JSON.stringify(status >= 400 ? data : { data }), { status, headers: { "Content-Type": "application/json" } });
function identity(actor = "editor-media", role = "EDITOR") {
  const values: Array<[string, string]> = [["app-actor", actor], ["app-role", role], ["csrf-token", "synthetic-csrf"]];
  for (const [name, content] of values) { let meta = document.querySelector<HTMLMetaElement>('meta[name="' + name + '"]'); if (!meta) { meta = document.createElement("meta"); meta.name = name; document.head.append(meta); } meta.content = content; }
}
function readPath(url: string) { return new URL(url, window.location.origin).pathname; }
function RoutedMediaPage() {
  const { productKey = "p-media", mediaView = "gallery" } = useParams();
  const location = useLocation();
  const view = mediaView === "detail-media" ? "detail" : mediaView === "hero" ? "hero" : mediaView === "diagnostics" ? "diagnostics" : "gallery";
  return <><output data-testid="media-route">{location.pathname}</output><Link to="/outside">离开媒体页</Link><ProductMediaPage productKey={productKey} view={view} /></>;
}
function RoutedMediaDiagnosticsPage() {
  const { productKey = "p-media" } = useParams();
  const location = useLocation();
  return <><output data-testid="media-route">{location.pathname}</output><ProductMediaPage productKey={productKey} view="diagnostics" /></>;
}
function renderMediaPage(view: "gallery" | "hero" | "detail" | "diagnostics", productKey = "p-media", initialEntries?: string[]) {
  const routeView = view === "detail" ? "detail-media" : view;
  const initial = view === "diagnostics"
    ? `/preview/react/products/${encodeURIComponent(productKey)}/media/diagnostics`
    : `/preview/react/products/${encodeURIComponent(productKey)}/${routeView}`;
  const router = createMemoryRouter([{ path: "*", element: <Routes>
    <Route path="/products/:productKey/media/diagnostics" element={<RoutedMediaDiagnosticsPage />} />
    <Route path="/products/:productKey/:mediaView" element={<RoutedMediaPage />} />
    <Route path="/outside" element={<><p>其他工作区</p><Link to="/products/p-media/detail-media">返回媒体工作区</Link></>} />
  </Routes> }], { basename: "/preview/react", initialEntries: initialEntries ?? [initial] });
  testRouters.push(router);
  return { ...render(<RouterProvider router={router} />), router };
}
function fixtureFetch(overrides: { upload?: (init: RequestInit) => Response | Promise<Response>; detail?: (init: RequestInit) => Response | Promise<Response>; hero?: (init: RequestInit) => Response | Promise<Response>; gallery?: () => unknown; heroes?: () => unknown; draft?: () => unknown; currentWorkspace?: () => unknown } = {}) {
  return vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const path = readPath(String(input));
    if (path.endsWith("/media-workspace")) return response(overrides.currentWorkspace?.() ?? workspace);
    if (path.endsWith("/gallery") && init.method === "POST") return overrides.upload ? overrides.upload(init) : response({ mutation_id: "upload-1", product_key: "p-media", sha256: c, basename: "added.webp", image_format: "webp", width: 100, height: 100, byte_size: 3, created_at: "2026-10-20T00:00:00Z", replayed: false });
    if (path.endsWith("/gallery")) { const result = overrides.gallery?.(); return result instanceof Response ? result : response(result ?? [assetA, assetB]); }
    if (path.endsWith("/hero-versions/actions")) return overrides.hero ? overrides.hero(init) : response({ product_key: "p-media", action: "set_group_binding", status: "applied", hero_version_id: "hero-draft", mutation_id: "mutation-1", replayed: false });
    if (path.endsWith("/hero-versions/hero-draft")) return response(overrides.draft?.() ?? { ...heroDraft, bindings: [{ variant_id:"v1", sha256:uploadHash1 }] });
    if (path.endsWith("/hero-versions")) return response(overrides.heroes?.() ?? initialHeroes);
    if (path.endsWith("/detail-media/actions")) return overrides.detail ? overrides.detail(init) : response({ product_key: "p-media", action: "set_shared_ordered", status: "applied", source_revision_id: "rev-7", source_revision_number: 7, revision_id: "rev-8", mutation_id: "detail-mutation-1", replayed: false });
    throw new Error("Unexpected request " + (init.method ?? "GET") + " " + path);
  });
}
afterEach(() => { testRouters.splice(0).forEach((router) => router.dispose()); vi.unstubAllGlobals(); sessionStorage.clear(); document.querySelectorAll('meta[name="app-actor"],meta[name="app-role"],meta[name="csrf-token"]').forEach((node) => node.remove()); vi.restoreAllMocks(); });

describe("ProductMediaPage", () => {
  it("creates a hero draft when HTTP exposes getRandomValues without randomUUID", async () => {
    identity(); const random = globalThis.crypto.getRandomValues.bind(globalThis.crypto);
    vi.stubGlobal("crypto", { getRandomValues: random });
    let created = false;
    const fetchMock = fixtureFetch({ heroes: () => created ? [...initialHeroes, { ...heroDraft, hero_version_id: "http-draft", version_name: "HTTP草稿" }] : initialHeroes,
      hero: () => { created = true; return response({ product_key: "p-media", action: "create_draft", status: "created", hero_version_id: "http-draft", mutation_id: "http-create", replayed: false }); } });
    vi.stubGlobal("fetch", fetchMock); renderMediaPage("hero");
    await screen.findByRole("heading", { name: "主图版本" });
    fireEvent.change(screen.getByLabelText("新草稿名称"), { target: { value: "HTTP草稿" } });
    fireEvent.click(screen.getByRole("button", { name: "创建空白草稿" }));
    await waitFor(() => expect(created).toBe(true));
    const call = fetchMock.mock.calls.find(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST");
    expect(new Headers(call?.[1]?.headers).get("Idempotency-Key")).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(screen.queryByText("浏览器缺少安全随机数支持。")).not.toBeInTheDocument();
  });
  it("does not submit a hero mutation when secure randomness is unavailable", async () => {
    identity(); vi.stubGlobal("crypto", {}); const fetchMock = fixtureFetch(); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("hero"); await screen.findByRole("heading", { name: "主图版本" });
    fireEvent.change(screen.getByLabelText("新草稿名称"), { target: { value: "安全草稿" } });
    fireEvent.click(screen.getByRole("button", { name: "创建空白草稿" }));
    expect(await screen.findByText("浏览器缺少安全随机数支持。")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("opens the diagnostics route directly on the existing media diagnostics panel", async () => {
    identity(); vi.stubGlobal("fetch", fixtureFetch());
    renderMediaPage("diagnostics");
    expect(await screen.findByRole("heading", { name: "媒体诊断" })).toBeInTheDocument();
    expect(screen.getByTestId("media-route")).toHaveTextContent("/products/p-media/media/diagnostics");
    expect(screen.getByRole("link", { name: "媒体诊断" })).toHaveAttribute("aria-current", "page");
    expect(document.querySelector('input[type="file"]')).toBeNull();
    expect(screen.queryByRole("heading", { name: "素材库" })).not.toBeInTheDocument();
  });

  it("keeps internal navigation, deep links, and refresh aligned with the basename route", async () => {
    identity(); const fetchMock = fixtureFetch(); vi.stubGlobal("fetch", fetchMock);
    const mounted = renderMediaPage("gallery");
    expect(await screen.findByRole("heading", { name: "素材库" })).toBeInTheDocument();
    expect(screen.getByTestId("media-route")).toHaveTextContent("/products/p-media/gallery");
    const heroLink = screen.getByRole("link", { name: "主图版本" });
    expect(heroLink).toHaveAttribute("href", "/preview/react/products/p-media/hero");
    fireEvent.click(heroLink);
    expect(await screen.findByRole("heading", { name: "主图版本" })).toBeInTheDocument();
    expect(screen.getByTestId("media-route")).toHaveTextContent("/products/p-media/hero");
    expect(screen.getByRole("link", { name: "主图版本" })).toHaveAttribute("aria-current", "page");
    mounted.unmount();
    renderMediaPage("detail");
    expect(await screen.findByRole("heading", { name: "详情图" })).toBeInTheDocument();
    expect(screen.getByTestId("media-route")).toHaveTextContent("/products/p-media/detail-media");
  });

  it("keeps the affected variant selected when opening a missing-media diagnostic", async () => {
    identity();
    const missingSha = "d".repeat(64);
    const workspaceWithMissingBlueImage = {
      ...workspace,
      styles: workspace.styles.map((style) => ({
        ...style,
        variants: style.variants.map((variant) => variant.variant_id === "v2"
          ? { ...variant, detail_media: [{ sha256: missingSha, filename: "missing-blue.webp" }] }
          : variant),
      })),
    };
    const fetchMock = fixtureFetch({ currentWorkspace: () => workspaceWithMissingBlueImage }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("hero");

    const missingIssue = await screen.findByText(new RegExp(`详情图引用 ${missingSha.slice(0, 12)}`));
    const issueCard = missingIssue.closest("article");
    expect(issueCard).not.toBeNull();
    fireEvent.click(within(issueCard!).getByRole("link", { name: "前往详情图" }));

    expect(await screen.findByRole("heading", { name: "详情图" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /rojoS/ })).toHaveAttribute("aria-pressed", "true");
    expect(await screen.findByText(/missing-blue\.webp/)).toBeInTheDocument();
  });

  it("shows the gallery usage filters and a closable local/shared large preview", async () => {
    identity(); const fetchMock = fixtureFetch(); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("gallery");
    expect(await screen.findByRole("heading", { name: "素材库" })).toBeInTheDocument();
    expect(screen.getByText(/2 张 · 已使用 2 · 未使用 0/)).toBeInTheDocument();
    const origin = screen.getByRole("button", { name: "预览大图：synthetic-a.webp" }); origin.focus();
    fireEvent.click(origin);
    expect(screen.getByRole("dialog", { name: "素材大图预览" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "关闭大图预览" })).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "关闭大图预览" }));
    expect(screen.queryByRole("dialog", { name: "素材大图预览" })).not.toBeInTheDocument();
    expect(origin).toHaveFocus();
    fireEvent.change(screen.getByLabelText("用途筛选"), { target: { value: "unused" } });
    expect(screen.getByText(/没有符合筛选的图片/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "GET")).toHaveLength(3);
  });

  it.each([55, 56, 64, 65, 20 * 1024 * 1024])("matches native SHA-256 for an HTTP upload of %i bytes", async (length) => {
    identity(); const getRandomValues = globalThis.crypto.getRandomValues.bind(globalThis.crypto);
    vi.stubGlobal("crypto", { getRandomValues });
    const bytes = Uint8Array.from({ length }, (_, i) => i % 251);
    const hash = createHash("sha256").update(bytes).digest("hex");
    const fetchMock = fixtureFetch({ upload: () => response({ mutation_id: "hash-boundary", product_key: "p-media", sha256: hash, basename: "boundary.png", image_format: "png", width: 100, height: 100, byte_size: length, created_at: "2026-10-20T00:00:00Z", replayed: false }) });
    vi.stubGlobal("fetch", fetchMock); renderMediaPage("gallery");
    await screen.findByRole("heading", { name: "素材库" });
    fireEvent.change(screen.getByLabelText("上传图片"), { target: { files: [new File([bytes], "boundary.png", { type: "image/png" })] } });
    await screen.findByText("已加入素材库。");
    expect(sessionStorage.getItem("commerce-ops.product-media.upload.v1.editor-media.p-media")).toBeNull();
  });

  it.each([false, true])("uploads and binds a hero on HTTP; mismatched hash=%s", async (mismatch) => {
    identity(); const getRandomValues = globalThis.crypto.getRandomValues.bind(globalThis.crypto);
    vi.stubGlobal("crypto", { getRandomValues });
    const fetchMock = fixtureFetch({ upload: () => response({ mutation_id: "http-upload", product_key: "p-media", sha256: mismatch ? uploadHash2 : uploadHash1, basename: "azul_marino.png", image_format: "png", width: 100, height: 100, byte_size: 3, created_at: "2026-10-20T00:00:00Z", replayed: false }) });
    vi.stubGlobal("fetch", fetchMock); renderMediaPage("hero");
    fireEvent.click(await screen.findByRole("button", { name: /Draft primavera/ }));
    const file = new File([new Uint8Array([1, 2, 3])], "azul_marino.png", { type: "image/png" });
    fireEvent.change(screen.getAllByLabelText("上传并绑定")[0]!, { target: { files: [file] } });
    if (mismatch) {
      await screen.findByText(/上传响应身份或图片哈希无法核验/);
      expect(JSON.parse(sessionStorage.getItem("commerce-ops.product-media.upload.v1.editor-media.p-media")!).sha256).toBe(uploadHash1);
    } else {
      await screen.findByText("已上传并绑定。");
      expect(sessionStorage.getItem("commerce-ops.product-media.upload.v1.editor-media.p-media")).toBeNull();
    }
    const writes = fetchMock.mock.calls.filter(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST");
    expect(writes).toHaveLength(mismatch ? 0 : 1);
    if (!mismatch) expect(JSON.parse(String(writes[0]?.[1]?.body))).toMatchObject({ action: "set_group_binding", hero_version_id: "hero-draft", sha256: uploadHash1 });
  });

  it.each(["complete", "cancel", "uncertain"])("queues distinct colours and rechecks only the draft after each binding (%s)", async (outcome) => {
    identity();
    let release!: () => void;
    const held = new Promise<void>(resolve => { release = resolve; });
    let count = 0;
    const bindings: typeof heroDraft.bindings = [];
    const fetchMock = fixtureFetch({
      upload: async () => {
        if (++count === 1) await held;
        return response({ ...assetA, byte_size: 3, product_key: "p-media", sha256: uploadHash1, mutation_id: "u", replayed: false });
      },
      hero: init => {
        if (outcome === "uncertain") return response({ product_key: "p-media", action: "set_group_binding", status: "needs_review", hero_version_id: "hero-draft", mutation_id: "m", replayed: false });
        const { media_group_id, sha256 } = JSON.parse(String(init.body));
        bindings.push({ variant_id: media_group_id === "mg-" + a ? "v1" : "v2", sha256 });
        return response({ product_key: "p-media", action: "set_group_binding", status: "applied", hero_version_id: "hero-draft", mutation_id: "m", replayed: false });
      },
      draft: () => ({ ...heroDraft, bindings }),
    });
    vi.stubGlobal("fetch", fetchMock); renderMediaPage("hero");
    fireEvent.click(await screen.findByRole("button", { name: /Draft primavera/ }));
    const submit = (index: number, name: string) => fireEvent.change(screen.getAllByLabelText("上传并绑定")[index]!, {
      target: { files: [new File([new Uint8Array([1, 2, 3])], name, { type: "image/png" })] },
    });
    submit(0, "a.png");
    await waitFor(() => expect(count).toBe(1));
    submit(0, "b.png"); // The first row is now showing its preview.
    expect(await screen.findByText("排队中")).toBeInTheDocument();
    expect(count).toBe(1);
    if (outcome === "cancel") fireEvent.click(screen.getByRole("button", {name: "取消排队"}));
    release();
    const calls = () => fetchMock.mock.calls.filter(([url]) => /gallery|media-workspace|hero-versions/.test(String(url))).slice(3);
    if (outcome === "uncertain") {
      await screen.findByText("已停止排队，后续 1 张未发送。");
      expect(screen.getByRole("button", {name:"重试原请求"})).toBeInTheDocument();
      expect(screen.queryByText("已上传并绑定。")).not.toBeInTheDocument();
      expect(calls()).toHaveLength(2);
      expect(count).toBe(1);
      return;
    }
    const total = outcome === "cancel" ? 1 : 2;
    await waitFor(() => expect(screen.getAllByText("已上传并绑定。")).toHaveLength(total));
    expect(bindings.map(b => b.variant_id)).toEqual(["v1", "v2"].slice(0, total));
    expect(calls().map(([url, init]) => [init?.method, readPath(String(url)).split("/").pop()])).toEqual(
      Array(total).fill([["POST", "gallery"], ["POST", "actions"], ["GET", "hero-draft"]]).flat());
    expect(new Set(calls().filter(([, init]) => init?.method === "POST").map(([, init]) => new Headers(init?.headers).get("Idempotency-Key"))).size).toBe(2 * total);
  });

  it("does not report success if the confirmed draft is missing a size in the shared colour", async () => {
    identity();
    const style = workspace.styles[0]!;
    const fetchMock = fixtureFetch({
      currentWorkspace: () => ({...workspace, styles: [{...style, variants: style.variants.map(v => ({
        ...v, media_group_id: "mg-" + a, dimensions: {...v.dimensions, color:"azul"},
      }))}]}),
      upload: () => response({ ...assetA, byte_size: 3, product_key: "p-media", sha256: uploadHash1, mutation_id: "u", replayed: false }),
      draft: () => ({ ...heroDraft, bindings: [{variant_id:"v1", sha256:uploadHash1}] }),
    });
    vi.stubGlobal("fetch", fetchMock); renderMediaPage("hero");
    fireEvent.click(await screen.findByRole("button", { name: /Draft primavera/ }));
    const file = new File([new Uint8Array([1, 2, 3])], "blue.png", {type: "image/png"});
    fireEvent.change(screen.getByLabelText("上传并绑定"), {target:{files:[file]}});
    await screen.findByText(/主图与当前草稿不一致/);
    expect(screen.queryByText("已上传并绑定。")).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([,init]) => init?.method === "POST")).toHaveLength(2);
  });

  it("clears the uploading notice after a definite rejection", async () => {
    identity(); vi.stubGlobal("fetch", fixtureFetch({ upload: () => new Response(JSON.stringify({ error: { code: "invalid_input" } }), { status: 422, headers: { "content-type": "application/json" } }) }));
    renderMediaPage("gallery");
    await screen.findByRole("heading", { name: "素材库" });
    const file = new File([new Uint8Array([1, 2, 3])], "small.webp", { type: "image/webp" });
    fireEvent.change(document.querySelector<HTMLInputElement>("#pm-gallery-upload")!, { target: { files: [file] } });
    await waitFor(() => expect(screen.getAllByText(/图片上传未完成/).length).toBeGreaterThan(0));
    expect(screen.queryByText(/正在上传 small.webp/)).not.toBeInTheDocument();
    expect(sessionStorage.getItem("commerce-ops.product-media.upload.v1.editor-media.p-media")).toBeNull();
  });

  it("uploads one multipart file with actor CSRF and an idempotency key, then refreshes the gallery", async () => {
    identity(); let uploaded = false; const fetchMock = fixtureFetch({ gallery: () => uploaded ? [assetA, assetB, { ...assetA, sha256: uploadHash1, basename: "added.webp" }] : [assetA, assetB], upload: async () => { uploaded = true; return response({ mutation_id: "upload-1", product_key: "p-media", sha256: uploadHash1, basename: "added.webp", image_format: "webp", width: 100, height: 100, byte_size: 3, created_at: "2026-10-20T00:00:00Z", replayed: false }); } }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("gallery");
    await screen.findByRole("heading", { name: "素材库" });
    const file = new File([new Uint8Array([1, 2, 3])], "local-synthetic.webp", { type: "image/webp" });
    fireEvent.change(document.querySelector<HTMLInputElement>("#pm-gallery-upload")!, { target: { files: [file] } });
    expect(await screen.findByText("added.webp")).toBeInTheDocument();
    const call = fetchMock.mock.calls.find(([input, init]) => readPath(String(input)).endsWith("/gallery") && init?.method === "POST");
    expect(call?.[1]?.body).toBeInstanceOf(FormData);
    expect((call?.[1]?.body as FormData).getAll("file")).toHaveLength(1);
    expect(new Headers(call?.[1]?.headers).get("Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/i);
    expect(new Headers(call?.[1]?.headers).get("X-CSRF-Token")).toBe("synthetic-csrf");
    expect(sessionStorage.getItem("commerce-ops.product-media.upload.v1.editor-media.p-media")).toBeNull();
  });

  it.each(["详情图", "前往详情图"])("blocks %s navigation during clone_draft and permits it after the saved result is read", async (linkName) => {
    identity(); let finishClone!: (value: Response) => void;
    let heroes = initialHeroes;
    const fetchMock = fixtureFetch({ heroes: () => heroes, hero: () => new Promise((resolve) => { finishClone = resolve; }) });
    vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("hero");
    fireEvent.click(await screen.findByRole("button", { name: "修改主图" }));
    await waitFor(() => expect(finishClone).toBeTypeOf("function"));
    fireEvent.click(screen.getAllByRole("link", { name: linkName })[0]!);
    expect(screen.getByTestId("media-route")).toHaveTextContent("/products/p-media/hero");
    expect(await screen.findByRole("dialog", { name: "确定离开媒体工作区？" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "继续留在页面" }));
    heroes = [...initialHeroes, { ...heroDraft, hero_version_id: "hero-cloned", version_name: "Cloned-synthetic" }];
    finishClone(response({ product_key: "p-media", action: "clone_draft", status: "applied", hero_version_id: "hero-cloned", mutation_id: "clone-1", replayed: false }));
    await screen.findByText("已保存并重新读取当前媒体状态。");
    expect(screen.getAllByText("Cloned-synthetic")[0]).toBeInTheDocument();
    expect(screen.queryByText(/媒体写入正在处理中/)).not.toBeInTheDocument();
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(writes).toHaveLength(1);
    expect(JSON.parse(String(writes[0]?.[1]?.body)).action).toBe("clone_draft");
    expect(sessionStorage.getItem("commerce-ops.product-media.write.v1.editor-media.p-media")).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "详情图" }));
    expect(await screen.findByRole("heading", { name: "详情图" })).toBeInTheDocument();
    expect(screen.getByTestId("media-route")).toHaveTextContent("/products/p-media/detail-media");
    expect(screen.queryByText(/未发生/)).not.toBeInTheDocument();
  });

  it("warns before leaving while an upload is unresolved, then removes the warning after completion", async () => {
    identity(); let finishUpload!: (value: Response) => void;
    let preventedAtSend: boolean | undefined;
    const fetchMock = fixtureFetch({ upload: () => {
      const immediateUnload = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(immediateUnload);
      preventedAtSend = immediateUnload.defaultPrevented;
      return new Promise((resolve) => { finishUpload = resolve; });
    } }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("gallery");
    await screen.findByRole("heading", { name: "素材库" });
    const file = new File([new Uint8Array([1, 2, 3])], "leave-warning.webp", { type: "image/webp" });
    fireEvent.change(document.querySelector<HTMLInputElement>("#pm-gallery-upload")!, { target: { files: [file] } });
    await waitFor(() => expect(fetchMock.mock.calls.some(([input, init]) => readPath(String(input)).endsWith("/gallery") && init?.method === "POST")).toBe(true));
    expect(preventedAtSend).toBe(true);
    const pendingUnload = new Event("beforeunload", { cancelable: true }); window.dispatchEvent(pendingUnload);
    expect(pendingUnload.defaultPrevented).toBe(true);
    finishUpload(response({ mutation_id: "upload-1", product_key: "p-media", sha256: uploadHash1, basename: "leave-warning.webp", image_format: "webp", width: 100, height: 100, byte_size: 3, created_at: "2026-10-20T00:00:00Z", replayed: false }));
    await screen.findByText("leave-warning.webp");
    const settledUnload = new Event("beforeunload", { cancelable: true }); window.dispatchEvent(settledUnload);
    expect(settledUnload.defaultPrevented).toBe(false);
  });

  it("blocks an internal link and a real POP while a write is unresolved, then resumes without replay on return", async () => {
    identity(); let writes = 0;
    const fetchMock = fixtureFetch({ detail: () => { writes += 1; return new Promise(() => {}); } }); vi.stubGlobal("fetch", fetchMock);
    const mounted = renderMediaPage("detail", "p-media", ["/preview/react/outside", "/preview/react/products/p-media/detail-media"]);
    await screen.findByRole("heading", { name: "详情图" });
    fireEvent.click(screen.getAllByRole("button", { name: "下移" })[0]!);
    await waitFor(() => expect(writes).toBe(1));

    fireEvent.click(screen.getByRole("link", { name: "主图版本" }));
    expect(await screen.findByRole("dialog", { name: "确定离开媒体工作区？" })).toBeInTheDocument();
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "确定离开媒体工作区？" })).not.toBeInTheDocument());
    expect(screen.getByTestId("media-route")).toHaveTextContent("/products/p-media/detail-media");

    await act(async () => { await mounted.router.navigate(-1); });
    expect(await screen.findByRole("dialog", { name: "确定离开媒体工作区？" })).toBeInTheDocument();
    const frozen = sessionStorage.getItem("commerce-ops.product-media.write.v1.editor-media.p-media");
    fireEvent.click(screen.getByRole("button", { name: "离开媒体工作区" }));
    await waitFor(() => expect(mounted.router.state.location.pathname).toBe("/preview/react/outside"));
    expect(sessionStorage.getItem("commerce-ops.product-media.write.v1.editor-media.p-media")).toBe(frozen);

    fireEvent.click(screen.getByRole("link", { name: "返回媒体工作区" }));
    expect(await screen.findByRole("button", { name: "重试原请求" })).toBeInTheDocument();
    expect(writes).toBe(1);
    expect(sessionStorage.getItem("commerce-ops.product-media.write.v1.editor-media.p-media")).toBe(frozen);
  });

  it("automatically continues a confirmed route transition after the pending write settles", async () => {
    identity(); let finishWrite!: (value: Response) => void;
    const fetchMock = fixtureFetch({ detail: () => new Promise((resolve) => { finishWrite = resolve; }) }); vi.stubGlobal("fetch", fetchMock);
    const mounted = renderMediaPage("detail");
    await screen.findByRole("heading", { name: "详情图" });
    fireEvent.click(screen.getAllByRole("button", { name: "下移" })[0]!);
    await waitFor(() => expect(finishWrite).toBeTypeOf("function"));
    expect(screen.getAllByRole("link", { name: "返回商品资料" })).toHaveLength(1);
    fireEvent.click(screen.getByRole("link", { name: "返回商品资料" }));
    expect(await screen.findByRole("dialog", { name: "确定离开媒体工作区？" })).toBeInTheDocument();
    finishWrite(response({ product_key: "p-media", action: "set_shared_ordered", status: "applied", source_revision_id: "rev-7", source_revision_number: 7, revision_id: "rev-8", mutation_id: "detail-mutation-1", replayed: false }));
    await waitFor(() => expect(mounted.router.state.location.pathname).toBe("/preview/react/products/p-media"));
    expect(screen.queryByRole("dialog", { name: "确定离开媒体工作区？" })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([input, init]) => readPath(String(input)).endsWith("/detail-media/actions") && init?.method === "POST")).toHaveLength(1);
  });

  it("reports an unsupported file by name and continues the rest of a multi-file upload", async () => {
    identity(); let uploadCount = 0;
    const fetchMock = fixtureFetch({ upload: () => { uploadCount += 1; return response({ mutation_id: "upload-1", product_key: "p-media", sha256: uploadHash1, basename: "accepted.webp", image_format: "webp", width: 100, height: 100, byte_size: 3, created_at: "2026-10-20T00:00:00Z", replayed: false }); } }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("gallery");
    await screen.findByRole("heading", { name: "素材库" });
    const bad = new File(["bad"], "unsupported.gif", { type: "image/gif" });
    const good = new File([new Uint8Array([1, 2, 3])], "accepted.webp", { type: "image/webp" });
    fireEvent.change(document.querySelector<HTMLInputElement>("#pm-gallery-upload")!, { target: { files: [bad, good] } });
    expect(await screen.findByText("unsupported.gif")).toBeInTheDocument();
    expect(screen.getByText("只支持 JPEG、PNG、WebP 文件。")).toBeInTheDocument();
    expect(await screen.findByText("accepted.webp")).toBeInTheDocument();
    expect(uploadCount).toBe(1);
  });

  it("keeps an UNKNOWN upload frozen and restores it only after reselecting the exact file", async () => {
    identity(); let uploadCount = 0; const keys: string[] = [];
    const fetchMock = fixtureFetch({ upload: (init) => { uploadCount += 1; keys.push(new Headers(init.headers).get("Idempotency-Key") ?? ""); if (uploadCount === 1) throw new TypeError("network disconnected"); return response({ mutation_id: "upload-1", product_key: "p-media", sha256: uploadHash2, basename: "recover.webp", image_format: "webp", width: 100, height: 100, byte_size: 3, created_at: "2026-10-20T00:00:00Z", replayed: true }); } }); vi.stubGlobal("fetch", fetchMock);
    const file = new File([new Uint8Array([9, 8, 7])], "recover.webp", { type: "image/webp" });
    const first = renderMediaPage("gallery");
    await screen.findByRole("heading", { name: "素材库" }); fireEvent.change(document.querySelector<HTMLInputElement>("#pm-gallery-upload")!, { target: { files: [file] } });
    expect(await screen.findByText(/network disconnected/)).toBeInTheDocument();
    expect(sessionStorage.getItem("commerce-ops.product-media.upload.v1.editor-media.p-media")).toContain("recover.webp");
    first.unmount(); renderMediaPage("gallery");
    await screen.findByRole("button", { name: "选择原文件恢复上传" });
    const retry = screen.getByLabelText("选择原文件以恢复上传");
    fireEvent.change(retry, { target: { files: [file] } });
    fireEvent.change(retry, { target: { files: [file] } });
    expect(await screen.findByText("已恢复上传 recover.webp。")).toBeInTheDocument();
    expect(uploadCount).toBe(2); expect(keys[1]).toBe(keys[0]);
  });

  it("edits only a selected DRAFT binding and blocks READY promotion while an active variant is missing", async () => {
    identity(); const fetchMock = fixtureFetch(); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("hero");
    expect(await screen.findByRole("heading", { name: "主图版本" })).toBeInTheDocument();
    expect(screen.getAllByText("已定稿")[0]).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Draft primavera/ }));
    screen.getAllByText("从素材库选择").forEach(node => fireEvent.click(node));
    expect(screen.getAllByRole("button", { name: /绑定：synthetic-a.webp/ }).length).toBeGreaterThan(0);
    fireEvent.click(screen.getAllByRole("button", { name: /绑定：synthetic-a.webp/ })[0]!);
    await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    const call = fetchMock.mock.calls.find(([input, init]) => readPath(String(input)).endsWith("/hero-versions/actions") && init?.method === "POST");
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ action: "set_group_binding", hero_version_id: "hero-draft", media_group_id: "mg-" + a, sha256: a });
    expect(new Headers(call?.[1]?.headers).get("Idempotency-Key")).toBeTruthy();
    expect(screen.getByRole("button", { name: "定稿主图" })).toBeDisabled();
  });

  it("matches the backend name rule for Unicode code points and rejects whitespace without sending", async () => {
    identity();
    const fetchMock = fixtureFetch({ hero: (init) => {
      const body = JSON.parse(String(init.body)) as { action: string };
      return response({ product_key: "p-media", action: body.action, status: "created", hero_version_id: "hero-created", mutation_id: "m-created", replayed: false });
    } }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("hero");
    await screen.findByRole("heading", { name: "主图版本" });
    const input = screen.getByLabelText("新草稿名称");
    fireEvent.change(input, { target: { value: "Name with spaces" } });
    fireEvent.click(screen.getByRole("button", { name: "创建空白草稿" }));
    expect(await screen.findByText(/不能包含空格/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    const validName = "𐐀".repeat(60);
    fireEvent.change(input, { target: { value: validName } });
    fireEvent.click(screen.getByRole("button", { name: "创建空白草稿" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST")).toBe(true));
    const call = fetchMock.mock.calls.find(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST");
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ action: "create_draft", version_name: validName });
  });

  it("associates an empty hero draft name error with the field and focuses it without sending", async () => {
    identity(); const fetchMock = fixtureFetch(); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("hero");
    await screen.findByRole("heading", { name: "主图版本" });
    const input = screen.getByLabelText("新草稿名称");
    fireEvent.click(screen.getByRole("button", { name: "创建空白草稿" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/新草稿名称无效/);
    expect(input).toHaveAttribute("required");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAttribute("aria-describedby", "pm-hero-name-hint pm-hero-name-error");
    expect(document.getElementById("pm-hero-name-error")).toHaveTextContent(/不能包含空格/);
    expect(input).toHaveFocus();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("retains the last successful observation time and gallery after refresh failure", async () => {
    identity(); let galleryReads = 0;
    const fetchMock = fixtureFetch({ gallery: () => {
      galleryReads += 1;
      return galleryReads === 1 ? [assetA, assetB] : response({ error: { code: "request_failed", message: "synthetic service unavailable" } }, 503);
    } }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("gallery");
    expect(await screen.findByText("synthetic-a.webp")).toBeInTheDocument();
    expect(screen.getByText("synthetic-b.webp")).toBeInTheDocument();
    const lastObserved = screen.getByText(/最近成功读取时间：/).textContent;

    fireEvent.click(screen.getByRole("button", { name: "刷新状态" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/请求未完成/);
    expect(screen.getByText(/版本\s*7/)).toBeInTheDocument();
    expect(screen.getByText("synthetic-a.webp")).toBeInTheDocument();
    expect(screen.getByText("synthetic-b.webp")).toBeInTheDocument();
    expect(screen.getByText(/最近成功读取时间：/).textContent).toBe(lastObserved);
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("explains CSRF recovery, keeps the original order, and does not retry after a 403", async () => {
    identity();
    const fetchMock = fixtureFetch({ detail: () => response({ error: { code: "forbidden", message: "forbidden", details: { reason: "csrf_missing" } } }, 403) }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("detail");
    await screen.findByRole("heading", { name: "详情图" });
    fireEvent.click(screen.getAllByRole("button", { name: "上移" })[1]!);

    expect(await screen.findByRole("alert")).toHaveTextContent(/页面安全校验令牌缺失/);
    expect(screen.getByRole("alert")).toHaveTextContent(/刷新页面重新校验/);
    expect(screen.getByText("1. synthetic-a.webp")).toBeInTheDocument();
    expect(screen.getByText("2. synthetic-b.webp")).toBeInTheDocument();
    expect(screen.queryByText(/move 正在保存/)).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("keeps READY and delete confirmations in-page and sends only after explicit confirmation", async () => {
    identity(); const completeDraft = { ...heroDraft, bindings: [{ variant_id: "v1", sha256: b }, { variant_id: "v2", sha256: a }] };
    const fetchMock = fixtureFetch({ heroes: () => [heroReady, completeDraft], hero: (init) => {
      const body = JSON.parse(String(init.body)) as { action: string; hero_version_id?: string };
      return response({ product_key: "p-media", action: body.action, status: "applied", hero_version_id: body.hero_version_id ?? "hero-draft", mutation_id: `m-${body.action}`, replayed: false });
    } }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("hero");
    await screen.findByRole("heading", { name: "主图版本" });
    fireEvent.click(screen.getByRole("button", { name: /Draft primavera/ }));
    const promote = screen.getByRole("button", { name: "定稿主图" }); promote.focus(); fireEvent.click(promote);
    expect(screen.getByRole("dialog", { name: "定稿当前主图？" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(promote).toHaveFocus();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    fireEvent.click(promote);
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "定稿主图" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST")).toBe(true));
    const promoteCall = fetchMock.mock.calls.find(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST");
    expect(JSON.parse(String(promoteCall?.[1]?.body))).toEqual({ action: "promote", hero_version_id: "hero-draft" });
    fireEvent.click(screen.getByText("更多操作"));
    const removeDraft = screen.getByRole("button", { name: "删除草稿" }); fireEvent.click(removeDraft);
    expect(screen.getByRole("dialog", { name: "删除草稿「Draft primavera」？" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
    fireEvent.click(removeDraft);
    fireEvent.click(within(screen.getByRole("dialog", { name: "删除草稿「Draft primavera」？" })).getByRole("button", { name: "删除草稿" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST")).toHaveLength(2));
    const deleteCall = fetchMock.mock.calls.filter(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST")[1];
    expect(JSON.parse(String(deleteCall?.[1]?.body))).toEqual({ action: "delete_draft", hero_version_id: "hero-draft" });
  });

  it("moves detail images through the CAS action, preserving the exact source Revision and indices", async () => {
    identity(); const fetchMock = fixtureFetch(); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("detail");
    expect(await screen.findByRole("heading", { name: "详情图" })).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("button", { name: "下移" })[0]!);
    await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    const call = fetchMock.mock.calls.find(([input, init]) => readPath(String(input)).endsWith("/detail-media/actions") && init?.method === "POST");
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ action: "set_shared_ordered", source_revision_id: "rev-7", source_revision_number: 7, media_group_id: "mg-" + a, sha256s: [b, a] });
    expect(new Headers(call?.[1]?.headers).get("Idempotency-Key")).toBeTruthy();
    expect(await screen.findByText("已保存并重新读取当前媒体状态。")).toBeInTheDocument();
  });

  it("keeps a revision conflict visible after refreshing media state", async () => {
    identity();
    const fetchMock = fixtureFetch({ detail: () => response({ error: { code: "revision_conflict", details: { reason: "revision_conflict" } } }, 409) });
    vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("detail");
    await screen.findByRole("heading", { name: "详情图" });

    fireEvent.click(screen.getAllByRole("button", { name: "下移" })[0]!);

    expect(await screen.findByRole("alert")).toHaveTextContent("商品 Revision 已变化，请刷新后核对。");
    expect(screen.queryByText(/正在保存/)).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("removes only the selected occurrence when detail media contains duplicate hashes", async () => {
    identity(); const duplicatedWorkspace = { ...workspace, styles: [{ ...workspace.styles[0]!, variants: [{ ...workspace.styles[0]!.variants[0]!, detail_media: [{ sha256: a, filename: "first.webp" }, { sha256: b, filename: "middle.webp" }, { sha256: a, filename: "last-duplicate.webp" }] }, workspace.styles[0]!.variants[1]!] }] };
    const fetchMock = fixtureFetch({ currentWorkspace: () => duplicatedWorkspace }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("detail");
    expect(await screen.findByRole("heading", { name: "详情图" })).toBeInTheDocument();
    const remove = screen.getAllByRole("button", { name: "移除" })[2]!; remove.focus(); fireEvent.click(remove);
    const dialog = screen.getByRole("dialog", { name: "移除这张详情图绑定？" });
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveTextContent("第 3/3 个位置（last-duplicate.webp）");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(remove).toHaveFocus();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    fireEvent.click(remove);
    fireEvent.click(screen.getByRole("button", { name: "移除绑定" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([input, init]) => readPath(String(input)).endsWith("/detail-media/actions") && init?.method === "POST")).toBe(true));
    const call = fetchMock.mock.calls.find(([input, init]) => readPath(String(input)).endsWith("/detail-media/actions") && init?.method === "POST");
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ action: "set_shared_ordered", source_revision_id: "rev-7", source_revision_number: 7, media_group_id: "mg-" + a, sha256s: [a, b] });
  });

  it("reconciles different legacy size images with one shared write after confirmation", async () => {
    identity();
    const shared = { ...workspace, styles: [{ ...workspace.styles[0]!, variants: workspace.styles[0]!.variants.map(v => ({ ...v, media_group_id: "mg-" + a, shared_detail_media: false, dimensions: { ...v.dimensions, color: "azul" } })) }] };
    const fetchMock = fixtureFetch({ currentWorkspace: () => shared }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("detail");
    await screen.findByText("旧尺码图片不同，请选择要共用的一套");
    expect(screen.getByLabelText("添加图片")).toBeDisabled();
    expect(screen.queryByText("应用到当前款式全部规格")).not.toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("button", { name: "使用这套图片" })[0]!);
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "使用这套图片" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1));
    const call = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ action: "set_shared_ordered", source_revision_id: "rev-7", source_revision_number: 7, media_group_id: "mg-" + a, sha256s: [a, b] });
  });

  it("confirms READY-version archival separately from draft deletion", async () => {
    identity(); const fetchMock = fixtureFetch({ hero: (init) => {
      const body = JSON.parse(String(init.body)) as { action: string; hero_version_id?: string };
      return response({ product_key: "p-media", action: body.action, status: "applied", hero_version_id: body.hero_version_id ?? "hero-ready", mutation_id: "m-archive", replayed: false });
    } }); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("hero");
    await screen.findByRole("heading", { name: "主图版本" });
    fireEvent.click(screen.getByText("更多操作"));
    fireEvent.click(screen.getByRole("button", { name: "归档版本" }));
    expect(screen.getByRole("dialog", { name: "归档版本「Ready invierno」？" })).toHaveTextContent("历史记录和素材");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "归档版本" }));
    const dialog = screen.getByRole("dialog", { name: "归档版本「Ready invierno」？" });
    fireEvent.click(within(dialog).getByRole("button", { name: "归档版本" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST")).toBe(true));
    const call = fetchMock.mock.calls.find(([url, init]) => readPath(String(url)).endsWith("/hero-versions/actions") && init?.method === "POST");
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ action: "archive", hero_version_id: "hero-ready" });
  });

  it("keeps viewer mode read-only but still exposes usage counts and diagnostics", async () => {
    identity("viewer-media", "VIEWER"); const fetchMock = fixtureFetch(); vi.stubGlobal("fetch", fetchMock);
    renderMediaPage("gallery");
    expect(await screen.findByText(/只读查看/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "媒体诊断" })).toBeInTheDocument();
    expect(screen.queryByLabelText("上传图片")).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });
});


describe("media selection continuity", () => {
  it("does not collide when actor and product identifiers contain separators", async () => {
    identity("editor.part");
    vi.stubGlobal("fetch", fixtureFetch());
    const first = renderMediaPage("detail");
    fireEvent.click(await screen.findByRole("button", { name: /rojoS/ }));
    first.unmount();
    identity("editor");
    vi.stubGlobal("fetch", fixtureFetch({ currentWorkspace: () => ({ ...workspace, product_key: "part.p-media" }), heroes: () => [] }));
    renderMediaPage("detail", "part.p-media");
    expect(await screen.findByRole("button", { name: /azulM/ })).toHaveAttribute("aria-pressed", "true");
  });
  it("remembers a detail SKU across sibling pages and remounts, without refetching when selecting", async () => {
    identity(); const fetcher = fixtureFetch(); vi.stubGlobal("fetch", fetcher);
    const mounted = renderMediaPage("detail");
    await screen.findByRole("button", { name: /rojoS/ });
    const reads = fetcher.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: /rojoS/ }));
    expect(mounted.router.state.location.search).toBe("?variant_id=v2");
    expect(fetcher.mock.calls.length).toBe(reads);
    fireEvent.click(screen.getByRole("link", { name: "素材库" }));
    await screen.findByRole("heading", { name: "素材库" });
    fireEvent.click(screen.getByRole("link", { name: "详情图" }));
    expect(await screen.findByRole("button", { name: /rojoS/ })).toHaveAttribute("aria-pressed", "true");
    mounted.unmount(); renderMediaPage("detail");
    expect(await screen.findByRole("button", { name: /rojoS/ })).toHaveAttribute("aria-pressed", "true");
  });
  it("honors explicit diagnostic links, keeps choices on refresh, and does not silently select an archived target", async () => {
    identity(); let current = structuredClone(workspace);
    vi.stubGlobal("fetch", fixtureFetch({ currentWorkspace: () => current }));
    const mounted = renderMediaPage("detail", "p-media", ["/preview/react/products/p-media/detail-media?variant_id=v2"]);
    expect(await screen.findByRole("button", { name: /rojoS/ })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: /azulM/ }));
    fireEvent.click(screen.getByRole("button", { name: "刷新状态" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "刷新状态" })).not.toBeDisabled());
    expect(screen.getByRole("button", { name: /azulM/ })).toHaveAttribute("aria-pressed", "true");
    await act(async () => { await mounted.router.navigate("/products/p-media/detail-media?variant_id=v2"); });
    current = { ...current, styles: current.styles.map(style => ({ ...style, variants: style.variants.map(v => v.variant_id === "v2" ? { ...v, status: "archived" } : v) })) };
    fireEvent.click(screen.getByRole("button", { name: "刷新状态" }));
    expect(await screen.findByText("之前选择的规格已不存在或已停用，请重新选择。" )).toBeVisible();
    expect(screen.getByLabelText("添加图片")).toBeDisabled();
    expect(document.querySelector(".pm-detail-pickers [aria-pressed=true]")).toBeNull();
  });
  it("keeps remembered targets separate for actors and treats unavailable storage as an optional preference", async () => {
    identity(); vi.stubGlobal("fetch", fixtureFetch());
    const mounted = renderMediaPage("detail");
    fireEvent.click(await screen.findByRole("button", { name: /rojoS/ }));
    mounted.unmount(); identity("other-editor");
    const other = renderMediaPage("detail");
    expect(await screen.findByRole("button", { name: /azulM/ })).toHaveAttribute("aria-pressed", "true");
    other.unmount();
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("blocked storage"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked storage"); });
    const unavailable = renderMediaPage("detail");
    fireEvent.click(await screen.findByRole("button", { name: /rojoS/ }));
    expect(unavailable.router.state.location.search).toBe("?variant_id=v2");
    expect(screen.getByRole("button", { name: /rojoS/ })).toHaveAttribute("aria-pressed", "true");
  });
  it("restores the owning style and never carries a selection into another product", async () => {
    identity();
    const otherStyle = { ...workspace.styles[0]!, style_id: "s2", style_key: "ST-2", name: "Liso", variants: [{ ...workspace.styles[0]!.variants[0]!, variant_id: "v3", name: "Rojo L", media_group_id: "mg-" + c, dimensions: { color: "verde", size: "L" } }] };
    vi.stubGlobal("fetch", fixtureFetch({ currentWorkspace: () => ({ ...workspace, styles: [...workspace.styles, otherStyle] }) }));
    const mounted = renderMediaPage("detail");
    await screen.findByRole("button", { name: /rojoS/ });
    fireEvent.change(document.querySelector(".pm-detail-pickers select")!, { target: { value: "s2" } });
    expect(screen.getByRole("button", { name: /verdeL/ })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("link", { name: "素材库" }));
    await screen.findByRole("heading", { name: "素材库" });
    fireEvent.click(screen.getByRole("link", { name: "详情图" }));
    expect(await screen.findByRole("button", { name: /verdeL/ })).toHaveAttribute("aria-pressed", "true");
    expect(document.querySelector(".pm-detail-pickers select")).toHaveValue("s2");
    mounted.unmount();
    vi.stubGlobal("fetch", fixtureFetch({ currentWorkspace: () => ({ ...workspace, product_key: "other-product" }), heroes: () => [] }));
    renderMediaPage("detail", "other-product");
    expect(await screen.findByRole("button", { name: /azulM/ })).toHaveAttribute("aria-pressed", "true");
  });

});

describe("hero browsing continuity", () => {
  it("selects a newly created draft by its returned identity", async () => {
    identity(); let created = false;
    vi.stubGlobal("fetch", fixtureFetch({ heroes: () => created ? [...initialHeroes, { ...heroDraft, hero_version_id: "hero-new", version_name: "Nueva" }] : initialHeroes, hero: (init) => {
      created = true;
      return response({ product_key: "p-media", action: JSON.parse(String(init.body)).action, status: "created", hero_version_id: "hero-new", mutation_id: "new", replayed: false });
    } }));
    const { router } = renderMediaPage("hero");
    await screen.findByRole("heading", { name: "主图版本" });
    fireEvent.change(screen.getByLabelText("新草稿名称"), { target: { value: "Nueva" } });
    fireEvent.click(screen.getByRole("button", { name: "创建空白草稿" }));
    await waitFor(() => expect(router.state.location.search).toBe("?hero_version_id=hero-new"));
    expect(screen.getByRole("button", { name: /Nueva/ })).toHaveAttribute("aria-pressed", "true");
  });
  it("remembers an explicitly selected version without choosing a different one on return", async () => {
    identity(); vi.stubGlobal("fetch", fixtureFetch());
    const first = renderMediaPage("hero");
    fireEvent.click(await screen.findByRole("button", { name: /Draft primavera/ }));
    expect(first.router.state.location.search).toBe("?hero_version_id=hero-draft");
    first.unmount(); renderMediaPage("hero");
    expect(await screen.findByRole("button", { name: /Draft primavera/ })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "定稿主图" })).toBeDisabled();
  });
  it("shows a missing explicit selection without silently substituting another version", async () => {
    identity(); vi.stubGlobal("fetch", fixtureFetch());
    renderMediaPage("hero", "p-media", ["/preview/react/products/p-media/hero?hero_version_id=gone"]);
    expect(await screen.findByText("请选择主图版本；此前选择的版本可能已不存在。")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "修改主图" })).not.toBeInTheDocument();
  });
  it("groups identical ready images but retains every exact specification", async () => {
    identity(); vi.stubGlobal("fetch", fixtureFetch({ heroes: () => [{ ...heroReady, bindings: [{ variant_id: "v1", sha256: a }, { variant_id: "v2", sha256: a }] }] }));
    renderMediaPage("hero");
    expect(await screen.findByRole("button", { name: "预览Ready invierno，适用 2 个规格" })).toBeInTheDocument();
    expect(document.querySelectorAll(".pm-image-group")).toHaveLength(1);
    expect(screen.getByText("azul · M")).toBeInTheDocument();
    expect(screen.getByText("rojo · S")).toBeInTheDocument();
  });
});

it("keeps archived versions out of daily work even after viewing history", async () => {
  identity();
  const archived = {...heroReady, hero_version_id:"old", status:"archived", version_name:"去年主图"};
  vi.stubGlobal("fetch", fixtureFetch({heroes:()=>[archived,heroDraft]}));
  const first=renderMediaPage("hero");
  expect(await screen.findByRole("button",{name:/Draft primavera/})).toHaveAttribute("aria-pressed","true");
  expect(screen.queryByText("去年主图")).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:/已归档.*1/}));
  expect(screen.getByText("已归档（只读）")).toBeVisible();
  expect(screen.queryByText("定稿主图")).toBeNull();
  first.unmount();
  renderMediaPage("hero");
  expect(await screen.findByRole("button",{name:/Draft primavera/})).toHaveAttribute("aria-pressed","true");
  expect(screen.queryByText("去年主图")).toBeNull();
});
it("shows each colour once across cumulative editions, separates new and reused photos and opens the correct draft", async () => {
  identity();
  const next = { ...heroReady, hero_version_id: "expanded", version_name: "Ampliada", updated_at: "2026-11-20T00:00:00Z",
    bindings: [...heroReady.bindings, {variant_id:"v2",sha256:b}] };
  let cloned = false;
  const fetchMock = fixtureFetch({
    heroes: () => [next, {...heroReady,status:"archived",hero_version_id:"past",version_name:"Oculta"}, heroReady,
      ...(cloned ? [{...next,status:"draft",hero_version_id:"copy",version_name:"Copia"}] : [])],
    hero: (init) => {
      const body = JSON.parse(String(init.body));
      expect(body).toMatchObject({action:"clone_draft",source_version_id:"expanded"});
      cloned = true;
      return response({product_key:"p-media",action:"clone_draft",status:"applied",hero_version_id:"copy",mutation_id:"done",replayed:false});
    },
  });
  vi.stubGlobal("fetch", fetchMock);
  const {router} = renderMediaPage("hero");
  const sheet = await screen.findByRole("region",{name:"款式主图"});
  expect(within(sheet).getAllByRole("button",{name:/查看主图/})).toHaveLength(2);
  expect(screen.queryByText("Oculta")).toBeNull();
  fireEvent.click(within(sheet).getByRole("button",{name:/第 2 批/}));
  expect(within(sheet).getAllByRole("button",{name:/查看主图/})).toHaveLength(1);
  fireEvent.click(screen.getByRole("button",{name:/版本管理/}));
  expect(screen.getByText("新增 1 · 沿用 1")).toBeVisible();
  fireEvent.click(screen.getByRole("button",{name:/款式总览/}));
  fireEvent.change(screen.getByRole("searchbox"),{target:{value:"sku-2"}});
  fireEvent.click(screen.getByRole("button",{name:/查看主图.*rojo/}));
  const detail = screen.getByRole("dialog");
  expect(detail).toHaveTextContent("SKU-2");
  expect(fetchMock.mock.calls.every(([,init])=>init?.method!=="POST")).toBe(true);
  fireEvent.click(within(detail).getByRole("button",{name:"复制为草稿并改图"}));
  await waitFor(()=>expect(router.state.location.search).toContain("hero_version_id=copy"));
  expect(router.state.location.search).toContain("variant_id=v2");
  await screen.findByText("显示全部款式");
  expect(document.querySelectorAll(".pm-binding-row")).toHaveLength(1);
  expect(screen.getByText("显示全部款式")).toBeVisible();
  fireEvent.click(screen.getByText("显示全部款式"));
  expect(document.querySelectorAll(".pm-binding-row")).toHaveLength(2);
  expect(fetchMock.mock.calls.filter(([,init])=>init?.method==="POST")).toHaveLength(1);
});
