import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProductSizeConfigurationSection } from "./ProductSizeConfigurationSection";
import { normalizeSizeHeroes, normalizeSizeWorkspace, parsePendingSizeConfiguration, parseProductSizes, sizeConfigurationPreview,
  type PendingSizeConfiguration } from "./sizeConfigurationDomain";

const KEY = "calzas-rojas";
const SHA1 = `01${"0".repeat(62)}`;
const SHA2 = `02${"0".repeat(62)}`;

// DTO shape is copied from commerce-ops/tests/test_media_frontend_contracts.py::_workspace_view/_hero
// and the public SizeConfigurationResult.to_public schema, with deterministic synthetic values.
function workspace(revision = "rev-0001", variantList?: unknown[], productKey = KEY) {
  return { data: { product_key: productKey, product_name: "Calzas rojas", product_status: "active", product_type_key: "calzas",
    revision_id: revision, revision_number: 3, style_count: 1, variant_count: variantList?.length ?? 1,
    active_variant_count: variantList?.length ?? 1, styles: [{ style_id: "s-1", style_key: "default", name: "Dinosaurio", status: "active",
      variants: variantList ?? [{ variant_id: "v-1", variant_key: "azul-m", status: "active", dimensions: { color: "azul", size: "M" },
        internal_sku: "SKU-1", detail_media: [{ sha256: SHA1, filename: "a.png" }] }] }] } };
}
function heroes(bindings: Array<{ variant_id: string; sha256: string }> = [{ variant_id: "v-1", sha256: SHA2 }], productKey = KEY, heroId = "hero-1", status = "ready") {
  return { data: [{ hero_version_id: heroId, product_key: productKey, version_name: "Portada azul", status,
    created_by: "synthetic-editor", created_at: "2026-09-01T08:00:00Z", updated_at: "2026-09-01T08:00:00Z", bindings }] };
}
function result(revision = "rev-0002", heroId = "hero-1") {
  return { data: { revision_id: revision, assignments: [
    { source_variant_id: "v-1", variant_id: "v-1", internal_sku: "SKU-1", size: "M" },
    { source_variant_id: "v-1", variant_id: "v-2", internal_sku: "SKU-2", size: "L" },
  ], hero_version_id: heroId, replayed: false, created_count: 1, reused_count: 1, retired_count: 0, no_op: false } };
}
function setupMeta(role = "editor", actor = "editor-1") {
  document.head.innerHTML = `<meta name="app-role" content="${role}"><meta name="app-actor" content="${actor}"><meta name="csrf-token" content="synthetic">`;
}
function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), { status, headers: { "Content-Type": "application/json" } });
}
function mockApi(handler: (url: string, init: RequestInit) => Promise<Response> | Response) {
  const mock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => handler(String(input), init));
  vi.stubGlobal("fetch", mock);
  return mock;
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.head.innerHTML = ""; window.sessionStorage.clear(); });

describe("ProductSizeConfigurationSection", () => {
  it("parses exact wrapped workspace and hero API DTOs and fails closed on bad identity/schema", () => {
    expect(normalizeSizeWorkspace(workspace(), KEY)?.options[0]).toMatchObject({ variant_id: "v-1", internal_sku: "SKU-1", dimensions: { color: "azul", size: "M" } });
    expect(normalizeSizeWorkspace(workspace(), "other-product")).toBeNull();
    expect(normalizeSizeWorkspace({ data: { ...workspace().data, revision_id: "" } }, KEY)).toBeNull();
    expect(normalizeSizeHeroes(heroes(), KEY)?.[0]).toMatchObject({ hero_version_id: "hero-1", status: "ready" });
    expect(normalizeSizeHeroes({ data: [{ ...heroes().data[0], product_key: "other-product" }] }, KEY)).toBeNull();
  });

  it("keeps one_size atomic and rejects normalized duplicates", () => {
    expect(parseProductSizes("S M\none_size, 2XL")).toEqual(["S", "M", "one_size", "2XL"]);
    expect(() => parseProductSizes("unica, one size")).toThrow(/不能重复/);
  });

  it("previews create/reuse/retire using official variant identity and rejects duplicate source identities", () => {
    const normalized = normalizeSizeWorkspace(workspace(), KEY)!.options;
    const preview = sizeConfigurationPreview(normalized, normalized, ["M", "L"], []);
    expect(preview).toMatchObject({ target: 2, reused: 1, created: 1, retired: 0, final: 2 });
    const duplicateRows = [{ ...normalized[0]! }, { ...normalized[0]!, variant_id: "v-duplicate", variant_key: "azul-m-duplicate" }];
    expect(() => sizeConfigurationPreview(duplicateRows, duplicateRows, ["M"], [])).toThrow(/等价尺码 SKU/);
  });

  it("sends the exact configure-sizes DTO only after explicit preview and confirmation", async () => {
    setupMeta();
    let postBody: Record<string, unknown> | undefined;
    let postKey: string | null = null;
    const mock = mockApi((url, init) => {
      if (url.endsWith("/media-workspace")) return response(workspace(init.method === "GET" && postBody ? "rev-0002" : "rev-0001", postBody ? [
        { variant_id: "v-1", variant_key: "azul-m", status: "active", dimensions: { color: "azul", size: "M" }, internal_sku: "SKU-1", detail_media: [{ sha256: SHA1, filename: "a.png" }] },
        { variant_id: "v-2", variant_key: "azul-l", status: "active", dimensions: { color: "azul", size: "L" }, internal_sku: "SKU-2", detail_media: [{ sha256: SHA1, filename: "a.png" }] },
      ] : undefined));
      if (url.endsWith("/hero-versions")) return response(postBody
        ? heroes([{ variant_id: "v-1", sha256: SHA2 }, { variant_id: "v-2", sha256: SHA2 }], KEY, "hero-size-2")
        : heroes());
      if (url.endsWith("/structure/configure-sizes")) {
        postBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        postKey = new Headers(init.headers).get("Idempotency-Key");
        return response(result("rev-0002", "hero-size-2"));
      }
      throw new Error(url);
    });
    const onRevisionChange = vi.fn();
    const onConfigured = vi.fn();
    render(<ProductSizeConfigurationSection productKey={KEY} onRevisionChange={onRevisionChange} onConfigured={onConfigured} />);
    await screen.findByText(/商品版本 rev-0001/);
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    expect(screen.getByRole("group", { name: "确认尺码配置" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await waitFor(() => expect(postBody).toBeDefined());
    expect(postBody).toEqual({ expected_revision_id: "rev-0001", source_variant_ids: ["v-1"], sizes: ["M", "L"],
      hero_version_id: "hero-1", source_colors: {}, retire_variant_ids: [] });
    expect(postKey).toBeTruthy();
    expect(mock.mock.calls.some(([url, init]) => String(url).endsWith("/structure/size-variants") || init?.method === "PUT")).toBe(false);
    await waitFor(() => expect(onRevisionChange).toHaveBeenCalledWith("rev-0002"));
    expect(onConfigured).toHaveBeenCalledOnce();
    expect(onConfigured.mock.calls[0]?.[0]).toMatchObject({
      result: { revision_id: "rev-0002", hero_version_id: "hero-size-2", assignments: [{ variant_id: "v-1", internal_sku: "SKU-1" }, { variant_id: "v-2", internal_sku: "SKU-2" }] },
      request: { body: { expected_revision_id: "rev-0001", source_variant_ids: ["v-1"], sizes: ["M", "L"] } },
      workspace: { revision_id: "rev-0002", options: [{ variant_id: "v-1", internal_sku: "SKU-1" }, { variant_id: "v-2", internal_sku: "SKU-2" }] },
    });
    expect(window.sessionStorage.length).toBe(0);
  });

  it("accepts a service-created READY hero only after it covers every active SKU", async () => {
    setupMeta();
    let postBody: Record<string, unknown> | undefined;
    const mock = mockApi((url, init) => {
      if (url.endsWith("/media-workspace")) return response(workspace(postBody ? "rev-0002" : "rev-0001", postBody ? [
        { variant_id: "v-1", variant_key: "azul-m", status: "active", dimensions: { color: "azul", size: "M" }, internal_sku: "SKU-1", detail_media: [{ sha256: SHA1, filename: "a.png" }] },
        { variant_id: "v-2", variant_key: "azul-l", status: "active", dimensions: { color: "azul", size: "L" }, internal_sku: "SKU-2", detail_media: [{ sha256: SHA1, filename: "a.png" }] },
      ] : undefined));
      if (url.endsWith("/hero-versions")) return response(postBody
        ? heroes([{ variant_id: "v-1", sha256: SHA2 }, { variant_id: "v-2", sha256: SHA2 }], KEY, "hero-size-2")
        : heroes());
      if (url.endsWith("/structure/configure-sizes")) {
        postBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return response(result("rev-0002", "hero-size-2"));
      }
      throw new Error(url);
    });
    const onRevisionChange = vi.fn();
    render(<ProductSizeConfigurationSection productKey={KEY} onRevisionChange={onRevisionChange} />);
    await screen.findByText(/商品版本 rev-0001/);
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await screen.findByText(/配置完成：新增 1 个，复用 1 个/);
    expect(onRevisionChange).toHaveBeenCalledWith("rev-0002");
    expect(window.sessionStorage.length).toBe(0);
    expect(mock.mock.calls.filter(([url]) => String(url).endsWith("/hero-versions"))).toHaveLength(2);
  });

  it.each([
    { label: "omits an active SKU", status: "ready", bindings: [{ variant_id: "v-1", sha256: SHA2 }] },
    { label: "is not READY", status: "draft", bindings: [{ variant_id: "v-1", sha256: SHA2 }, { variant_id: "v-2", sha256: SHA2 }] },
  ])("keeps the exact request pending if the returned hero $label", async ({ status, bindings }) => {
    setupMeta();
    let postBody: Record<string, unknown> | undefined;
    const mock = mockApi((url, init) => {
      if (url.endsWith("/media-workspace")) return response(workspace(postBody ? "rev-0002" : "rev-0001", postBody ? [
        { variant_id: "v-1", variant_key: "azul-m", status: "active", dimensions: { color: "azul", size: "M" }, internal_sku: "SKU-1", detail_media: [{ sha256: SHA1, filename: "a.png" }] },
        { variant_id: "v-2", variant_key: "azul-l", status: "active", dimensions: { color: "azul", size: "L" }, internal_sku: "SKU-2", detail_media: [{ sha256: SHA1, filename: "a.png" }] },
      ] : undefined));
      if (url.endsWith("/hero-versions")) return response(postBody
        ? heroes(bindings, KEY, "hero-size-2", status)
        : heroes());
      if (url.endsWith("/structure/configure-sizes")) {
        postBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return response(result("rev-0002", "hero-size-2"));
      }
      throw new Error(url);
    });
    render(<ProductSizeConfigurationSection productKey={KEY} />);
    await screen.findByText(/商品版本 rev-0001/);
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await screen.findByText(/新主图版本尚未就绪或未覆盖当前全部活动 SKU/);
    expect(window.sessionStorage.length).toBe(1);
    expect(screen.getByRole("button", { name: "重试原请求" })).toBeInTheDocument();
    expect(mock.mock.calls.filter(([url]) => String(url).endsWith("/structure/configure-sizes"))).toHaveLength(1);
  });

  it("refreshes on a sibling Revision change while preserving choices and invalidating the old preview", async () => {
    setupMeta();
    let revision = "rev-0001";
    const mock = mockApi((url) => url.endsWith("/media-workspace") ? response(workspace(revision)) : response(heroes()));
    const view = render(<ProductSizeConfigurationSection productKey={KEY} />);
    await screen.findByText(/商品版本 rev-0001/);
    const sizeInput = screen.getByPlaceholderText("S M L XL 2XL") as HTMLTextAreaElement;
    fireEvent.change(sizeInput, { target: { value: "M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    expect(screen.getByRole("group", { name: "确认尺码配置" })).toBeInTheDocument();

    revision = "rev-0002";
    view.rerender(<ProductSizeConfigurationSection productKey={KEY} refreshRevision="2:rev-0002" />);
    await screen.findByText(/商品版本 rev-0002/);
    expect((screen.getByPlaceholderText("S M L XL 2XL") as HTMLTextAreaElement).value).toBe("M L");
    expect(screen.queryByRole("group", { name: "确认尺码配置" })).not.toBeInTheDocument();
    expect(screen.getByText(/当前输入与选择已保留；请重新核对预览/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "预览并确认配置" })).toBeEnabled();
    expect(mock.mock.calls.filter(([url]) => String(url).endsWith("/media-workspace"))).toHaveLength(2);
  });

  it("links image management to the React hero route", async () => {
    setupMeta(); mockApi((url) => url.endsWith("/media-workspace") ? response(workspace()) : response(heroes()));
    render(<ProductSizeConfigurationSection productKey={KEY} />);
    await screen.findByText(/商品版本 rev-0001/);
    expect(screen.getByRole("link", { name: "管理图片与主图版本" })).toHaveAttribute("href", `/products/${KEY}/hero`);
  });

  it("blocks a selected source when its detail media or READY hero binding is absent", async () => {
    setupMeta();
    const mock = mockApi((url) => url.endsWith("/media-workspace") ? response(workspace()) : response(heroes([])));
    render(<ProductSizeConfigurationSection productKey={KEY} />);
    await screen.findByText(/商品版本 rev-0001/);
    expect(screen.getByRole("alert")).toHaveTextContent(/缺少详情图或未被该 READY 主图版本覆盖/);
    expect(screen.getByRole("button", { name: "预览并确认配置" })).toBeDisabled();
    expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("keeps UNKNOWN body/key in session storage and restores exact retry after remount", async () => {
    setupMeta();
    const writes: Array<{ body: string; key: string | null }> = [];
    const mock = mockApi((url, init) => {
      if (url.endsWith("/media-workspace")) return response(workspace());
      if (url.endsWith("/hero-versions")) return response(heroes());
      if (url.endsWith("/structure/configure-sizes")) {
        writes.push({ body: String(init.body), key: new Headers(init.headers).get("Idempotency-Key") });
        return writes.length === 1 ? Promise.reject(new TypeError("network")) : response({ data: { revision_id: "rev-0001",
          assignments: [{ source_variant_id: "v-1", variant_id: "v-1", internal_sku: "SKU-1", size: "M" }], hero_version_id: "hero-1",
          replayed: true, created_count: 0, reused_count: 1, retired_count: 0, no_op: true } });
      }
      throw new Error(url);
    });
    const view = render(<ProductSizeConfigurationSection productKey={KEY} />);
    await screen.findByText(/商品版本 rev-0001/);
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await screen.findByText(/保存结果未知/);
    expect(window.sessionStorage.length).toBe(1);
    const storageBody = JSON.parse(window.sessionStorage.getItem(window.sessionStorage.key(0)!)!) as { body: unknown };
    expect(storageBody.body).toEqual(JSON.parse(writes[0]!.body));
    view.unmount();
    render(<ProductSizeConfigurationSection productKey={KEY} />);
    fireEvent.click(await screen.findByRole("button", { name: "重试原请求" }));
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1]).toEqual(writes[0]);
    expect(mock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(2);
    await waitFor(() => expect(window.sessionStorage.length).toBe(0));
  });

  it("does not issue configure-sizes unless the exact request can be persisted first", async () => {
    setupMeta();
    const storageWrite = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("storage unavailable"); });
    const mock = mockApi((url) => url.endsWith("/media-workspace") ? response(workspace()) : response(heroes()));
    render(<ProductSizeConfigurationSection productKey={KEY} />);
    await screen.findByText(/商品版本 rev-0001/);
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await screen.findByText(/无法安全保存待处理请求，本次未发送/);
    expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    expect(storageWrite).toHaveBeenCalled();
  });

  it("preserves entered sizes and source selection after a CAS rejection and refresh", async () => {
    setupMeta();
    let reads = 0;
    const mock = mockApi((url) => {
      if (url.endsWith("/media-workspace")) { reads += 1; return response(workspace(reads === 1 ? "rev-0001" : "rev-0003")); }
      if (url.endsWith("/hero-versions")) return response(heroes());
      if (url.endsWith("/structure/configure-sizes")) return response({ error: { code: "invalid_state", message: "conflict", details: { reason: "revision_conflict" } } }, 409);
      throw new Error(url);
    });
    render(<ProductSizeConfigurationSection productKey={KEY} />);
    await screen.findByText(/商品版本 rev-0001/);
    fireEvent.change(screen.getByPlaceholderText("S M L XL 2XL"), { target: { value: "S M L" } });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await screen.findByText(/输入已保留/);
    expect(window.sessionStorage.length).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "重新读取商品版本" }));
    await screen.findByText(/商品版本 rev-0003/);
    expect(screen.getByPlaceholderText("S M L XL 2XL")).toHaveValue("S M L");
    expect(screen.getByRole("checkbox", { name: /Dinosaurio/ })).toBeChecked();
    expect(mock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("does not mutate a different product when a previous read resolves late", async () => {
    setupMeta("editor");
    const old = deferred<Response>();
    const mock = mockApi((url) => url.endsWith("/media-workspace") ? old.promise : response(heroes()));
    const view = render(<ProductSizeConfigurationSection productKey={KEY} />);
    view.rerender(<ProductSizeConfigurationSection productKey="other-product" />);
    old.resolve(response({ data: { ...workspace().data, product_key: KEY } }));
    await screen.findByText(/无法识别|读取失败/);
    expect(screen.queryByRole("button", { name: /配置/ })).not.toBeInTheDocument();
    expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it.each([["viewer", "viewer-1"], ["editor", ""]])("does not offer writes for role %s or missing actor on a valid product", async (role, actor) => {
    setupMeta(role, actor);
    const mock = mockApi((url) => url.endsWith("/media-workspace") ? response(workspace()) : response(heroes()));
    render(<ProductSizeConfigurationSection productKey={KEY} />);
    await screen.findByText(/商品版本 rev-0001/);
    expect(screen.queryByRole("button", { name: /配置/ })).not.toBeInTheDocument();
    expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("honors the explicit disabled prop while still allowing schema reads", async () => {
    setupMeta();
    const mock = mockApi((url) => url.endsWith("/media-workspace") ? response(workspace()) : response(heroes()));
    render(<ProductSizeConfigurationSection productKey={KEY} disabled />);
    await screen.findByText(/商品版本 rev-0001/);
    expect(mock.mock.calls.filter(([, init]) => init?.method === "GET")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: /配置/ })).not.toBeInTheDocument();
    expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("ignores a late configure-sizes response after switching product context", async () => {
    setupMeta();
    const oldWrite = deferred<Response>();
    const mock = mockApi((url) => {
      if (url.endsWith("/media-workspace")) return response(workspace(url.includes("other-product") ? "rev-other" : "rev-0001", undefined, url.includes("other-product") ? "other-product" : KEY));
      if (url.endsWith("/hero-versions")) return response(heroes([{ variant_id: "v-1", sha256: SHA2 }], url.includes("other-product") ? "other-product" : KEY));
      if (url.endsWith("/structure/configure-sizes")) return oldWrite.promise;
      throw new Error(url);
    });
    const onRevisionChange = vi.fn();
    const view = render(<ProductSizeConfigurationSection productKey={KEY} onRevisionChange={onRevisionChange} />);
    await screen.findByText(/商品版本 rev-0001/);
    fireEvent.click(screen.getByRole("button", { name: "预览并确认配置" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存尺码配置" }));
    await waitFor(() => expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    view.rerender(<ProductSizeConfigurationSection productKey="other-product" onRevisionChange={onRevisionChange} />);
    await screen.findByText(/商品版本 rev-other/);
    oldWrite.resolve(response({ data: { revision_id: "rev-0001", assignments: [
      { source_variant_id: "v-1", variant_id: "v-1", internal_sku: "SKU-1", size: "M" },
    ], hero_version_id: "hero-1", replayed: true, created_count: 0, reused_count: 1, retired_count: 0, no_op: true } }));
    await waitFor(() => expect(screen.getByText(/商品版本 rev-other/)).toBeInTheDocument());
    expect(mock.mock.calls.filter(([url]) => String(url).endsWith("/media-workspace") && String(url).includes(KEY))).toHaveLength(1);
    expect(onRevisionChange).not.toHaveBeenCalled();
    expect(screen.queryByText(/配置完成/)).not.toBeInTheDocument();
  });

  it("strictly binds saved request to product and actor", () => {
    const stored: PendingSizeConfiguration = { version: 1, productKey: KEY, actor: "editor-1", key: "request-1",
      sources: normalizeSizeWorkspace(workspace(), KEY)!.options, options: normalizeSizeWorkspace(workspace(), KEY)!.options,
      body: { expected_revision_id: "rev-1", source_variant_ids: ["v-1"], sizes: ["M"], hero_version_id: "hero-1", source_colors: {}, retire_variant_ids: [] } };
    const serialized = JSON.stringify(stored);
    expect(parsePendingSizeConfiguration(serialized, KEY, "editor-1")?.key).toBe("request-1");
    expect(parsePendingSizeConfiguration(serialized, "other-product", "editor-1")).toBeNull();
    expect(parsePendingSizeConfiguration(serialized, KEY, "editor-2")).toBeNull();
  });
});
