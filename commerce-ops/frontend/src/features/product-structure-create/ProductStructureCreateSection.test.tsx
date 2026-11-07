import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProductStructureCreateSection } from "./ProductStructureCreateSection";

const hash1 = "a".repeat(64);
const hash2 = "b".repeat(64);
const hash3 = "c".repeat(64);
const options = {
  revision_id: "revision-7",
  styles: [{ style_id: "style-1", style_key: "ST-1", name: "Rayas", status: "active", variants: [{ variant_id: "variant-1", variant_key: "V-1", name: "Azul", status: "active", color: "azul", size: "M", future_variant_fact: "kept" }], future_style_fact: "kept" }],
  dimensions: [{ key: "color", usage: "required", required: true, options: ["azul"], future_dimension_fact: true }, { key: "size", usage: "optional", required: false, options: ["M"] }],
  fields: [{ key: "variant:material", scope: "variant", label: "Material", type: "enum", units: [], unit: null, required: true, options: [{ value: "cotton", label: "Algodón", localized_code: "es-CL" }], hint: "请选择材质", future_schema_fact: { version: 9 } }],
  future_options_fact: { active: true },
};
const gallery = [
  { sha256: hash1, basename: "synthetic-a.webp", image_format: "webp", width: 320, height: 320, byte_size: 99, created_at: "2026-10-20T00:00:00Z" },
  { sha256: hash2, basename: "synthetic-b.webp", image_format: "webp", width: 320, height: 320, byte_size: 99, created_at: "2026-10-20T00:00:00Z" },
];
const json = (data: unknown, status = 200) => new Response(JSON.stringify(status >= 400 ? data : { data }), { status, headers: { "Content-Type": "application/json" } });
function setIdentity(actor = "editor-1", role = "EDITOR") {
  const identities: Array<[string, string]> = [["app-actor", actor], ["app-role", role]];
  for (const [name, content] of identities) {
    let meta = document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`);
    if (!meta) { meta = document.createElement("meta"); meta.name = name; document.head.append(meta); }
    meta.content = content;
  }
}
function setup(extra: { optionData?: unknown; galleryData?: unknown; onRevisionChange?: (id: string) => void } = {}) {
  const fetchMock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input);
    if (url.endsWith("/structure/options")) return Promise.resolve(json(extra.optionData ?? options));
    if (url.endsWith("/gallery")) return Promise.resolve(json(extra.galleryData ?? gallery));
    if (url.endsWith("/name-suggestions")) return Promise.resolve(json({ name_es: "Lino sugerido", variant_name_es: "Natural", explanation_zh: "依据图片生成的建议。", conflict: null }));
    if (url.endsWith("/structure") && init.method === "POST") return Promise.resolve(json({ revision_id: "revision-8", mutation_id: "mutation-1", replayed: false, style_id: "style-new", style_key: "ST-NEW", variant_id: "variant-new", variant_key: "V-NEW", internal_sku: "SKU-NEW" }));
    throw new Error(`Unexpected request ${url} ${init.method ?? "GET"}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  const onRevisionChange = extra.onRevisionChange ?? vi.fn();
  render(<ProductStructureCreateSection productKey="p1" onRevisionChange={onRevisionChange} />);
  return { fetchMock, onRevisionChange };
}
afterEach(() => { vi.unstubAllGlobals(); sessionStorage.clear(); document.querySelector('meta[name="app-actor"]')?.remove(); document.querySelector('meta[name="app-role"]')?.remove(); vi.restoreAllMocks(); });

describe("ProductStructureCreateSection", () => {
  it("keeps API schema options, previews the explicit suggestion, and creates with complete selected media under CAS", async () => {
    setIdentity(); const { fetchMock, onRevisionChange } = setup();
    expect(await screen.findByText("Revision revision-7")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "当前款式概览" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "新增款式与首个变体" }));
    fireEvent.change(screen.getByLabelText("款式名称（西语） *"), { target: { value: "Lino nuevo" } });
    fireEvent.change(screen.getByLabelText("首个变体名称（西语） *"), { target: { value: "Lino crudo" } });
    fireEvent.click(screen.getByRole("button", { name: /synthetic-a.webp/ }));
    fireEvent.click(screen.getByRole("button", { name: /synthetic-b.webp/ }));
    fireEvent.change(screen.getByLabelText("color *"), { target: { value: "natural" } });
    fireEvent.change(screen.getByLabelText("Material"), { target: { value: "cotton" } });
    fireEvent.click(screen.getByRole("button", { name: "根据图片推荐名称" }));
    expect(await screen.findByText("名称建议预览")).toBeInTheDocument();
    const suggestCall = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/name-suggestions"));
    expect(new Headers(suggestCall?.[1]?.headers).get("Idempotency-Key")).toBeTruthy();
    expect(JSON.parse(String(suggestCall?.[1]?.body))).toEqual({ kind: "style", media_sha256: [hash1, hash2], expected_revision_id: "revision-7" });
    expect((screen.getByLabelText("款式名称（西语） *") as HTMLInputElement).value).toBe("Lino nuevo");
    fireEvent.click(screen.getByRole("button", { name: "采纳款式名称" }));
    fireEvent.change(screen.getByLabelText("款式名称（西语） *"), { target: { value: "Lino editado" } });
    fireEvent.click(screen.getByRole("button", { name: "预览本次新增内容" }));
    expect(screen.getByText("Lino editado")).toBeInTheDocument();
    expect(screen.getByText(/synthetic-a.webp、synthetic-b.webp/)).toBeInTheDocument();
    const nativeConfirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "确认新增并分配 SKU" }));
    expect(nativeConfirm).not.toHaveBeenCalled();
    await screen.findByText("结构已新增，正在读取最新 Revision…");
    const createCall = fetchMock.mock.calls.find(([url, init]) => String(url).endsWith("/structure") && init?.method === "POST");
    expect(new Headers(createCall?.[1]?.headers).get("Idempotency-Key")).toBeTruthy();
    expect(JSON.parse(String(createCall?.[1]?.body))).toEqual({ expected_revision_id: "revision-7", kind: "style", name_es: "Lino editado", variant_name_es: "Lino crudo", dimensions: { color: "natural", size: null }, fields: { "variant:material": "cotton" }, media_sha256: [hash1, hash2] });
    expect(onRevisionChange).toHaveBeenCalledWith("revision-8");
  });

  it("requires correct style, required dynamic fields and media before showing review", async () => {
    setIdentity(); setup();
    await screen.findByText("Revision revision-7");
    fireEvent.click(screen.getByRole("button", { name: "在已有款式下新增变体" }));
    fireEvent.change(screen.getByLabelText(/变体名称（西语）/), { target: { value: "Verde" } });
    fireEvent.click(screen.getByRole("button", { name: "预览本次新增内容" }));
    expect(screen.getByRole("alert")).toHaveTextContent("请至少选择一张图片");
    fireEvent.click(screen.getByRole("button", { name: /synthetic-a.webp/ }));
    fireEvent.change(screen.getByLabelText("color *"), { target: { value: "verde" } });
    fireEvent.click(screen.getByRole("button", { name: "预览本次新增内容" }));
    expect(screen.getByRole("alert")).toHaveTextContent("请填写必填字段：Material");
  });

  it("reloads a sibling's new Revision without remounting or discarding the in-progress form", async () => {
    setIdentity();
    let currentOptions = options;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/structure/options")) return Promise.resolve(json(currentOptions));
      if (url.endsWith("/gallery")) return Promise.resolve(json(gallery));
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const view = render(<ProductStructureCreateSection productKey="p1" />);
    await screen.findByText("Revision revision-7");
    fireEvent.click(screen.getByRole("button", { name: "新增款式与首个变体" }));
    fireEvent.change(screen.getByLabelText("款式名称（西语） *"), { target: { value: "Borrador conservado" } });
    fireEvent.click(screen.getByRole("button", { name: /synthetic-a.webp/ }));
    fireEvent.change(screen.getByLabelText("首个变体名称（西语） *"), { target: { value: "Variante conservada" } });
    fireEvent.change(screen.getByLabelText("color *"), { target: { value: "natural" } });
    fireEvent.change(screen.getByLabelText("Material"), { target: { value: "cotton" } });
    fireEvent.click(screen.getByRole("button", { name: "预览本次新增内容" }));
    expect(screen.getByText("Borrador conservado")).toBeInTheDocument();

    currentOptions = { ...options, revision_id: "revision-8" };
    view.rerender(<ProductStructureCreateSection productKey="p1" refreshRevision="2:revision-8" />);
    await screen.findByText("Revision revision-8");
    expect((screen.getByLabelText("款式名称（西语） *") as HTMLInputElement).value).toBe("Borrador conservado");
    expect((screen.getByLabelText("首个变体名称（西语） *") as HTMLInputElement).value).toBe("Variante conservada");
    expect(screen.queryByText("Borrador conservado")).not.toBeInTheDocument();
    expect(screen.getByText(/当前输入已保留；请重新预览/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/structure/options"))).toHaveLength(2);
  });

  it("does not let a late suggestion replace manual typing made while the request is pending", async () => {
    setIdentity();
    let resolveSuggestion: ((response: Response) => void) | undefined;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/structure/options")) return Promise.resolve(json(options));
      if (url.endsWith("/gallery")) return Promise.resolve(json(gallery));
      if (url.endsWith("/name-suggestions")) return new Promise<Response>((resolve) => { resolveSuggestion = resolve; });
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ProductStructureCreateSection productKey="p1" />);
    await screen.findByText("Revision revision-7");
    fireEvent.click(screen.getByRole("button", { name: "新增款式与首个变体" }));
    fireEvent.click(screen.getByRole("button", { name: /synthetic-a.webp/ }));
    fireEvent.change(screen.getByLabelText("款式名称（西语） *"), { target: { value: "初始编辑" } });
    fireEvent.change(screen.getByLabelText("首个变体名称（西语） *"), { target: { value: "初始变体" } });
    fireEvent.click(screen.getByRole("button", { name: "根据图片推荐名称" }));
    await waitFor(() => expect(resolveSuggestion).toBeDefined());
    fireEvent.change(screen.getByLabelText("款式名称（西语） *"), { target: { value: "手工更新款式" } });
    fireEvent.change(screen.getByLabelText("首个变体名称（西语） *"), { target: { value: "手工更新变体" } });
    resolveSuggestion?.(json({ name_es: "建议款式", variant_name_es: "建议变体", explanation_zh: "仅供预览", conflict: null }));
    expect(await screen.findByText("名称建议预览")).toBeInTheDocument();
    expect((screen.getByLabelText("款式名称（西语） *") as HTMLInputElement).value).toBe("手工更新款式");
    expect((screen.getByLabelText("首个变体名称（西语） *") as HTMLInputElement).value).toBe("手工更新变体");
  });

  it("freezes unknown create request and retries the exact body and idempotency key after remount", async () => {
    setIdentity();
    let postCalls = 0;
    const fetchMock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (url.endsWith("/structure/options")) return Promise.resolve(json(options));
      if (url.endsWith("/gallery")) return Promise.resolve(json(gallery));
      if (url.endsWith("/structure") && init.method === "POST") {
        postCalls += 1;
        if (postCalls === 1) return Promise.reject(new TypeError("network disconnected"));
        return Promise.resolve(json({ revision_id: "revision-8", mutation_id: "mutation-1", replayed: true, style_id: "style-new", style_key: "ST-NEW", variant_id: "variant-new", variant_key: "V-NEW", internal_sku: "SKU-NEW" }));
      }
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const view = render(<ProductStructureCreateSection productKey="p1" />);
    await screen.findByText("Revision revision-7");
    fireEvent.click(screen.getByRole("button", { name: "新增款式与首个变体" }));
    fireEvent.change(screen.getByLabelText("款式名称（西语） *"), { target: { value: "Lino" } });
    fireEvent.change(screen.getByLabelText("首个变体名称（西语） *"), { target: { value: "Crudo" } });
    fireEvent.click(screen.getByRole("button", { name: /synthetic-a.webp/ }));
    fireEvent.change(screen.getByLabelText("color *"), { target: { value: "natural" } });
    fireEvent.change(screen.getByLabelText("Material"), { target: { value: "cotton" } });
    fireEvent.click(screen.getByRole("button", { name: "预览本次新增内容" }));
    vi.spyOn(window, "confirm").mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "确认新增并分配 SKU" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("请求结果未知");
    const first = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    const firstBody = String(first?.[1]?.body); const firstKey = new Headers(first?.[1]?.headers).get("Idempotency-Key");
    expect(sessionStorage.getItem("commerce-ops.product-structure-create.create.v1.editor-1.p1")).toContain("revision-7");
    view.unmount();
    render(<ProductStructureCreateSection productKey="p1" />);
    expect(await screen.findByRole("button", { name: "重试原新增请求" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重试原新增请求" }));
    await screen.findByText("结构已新增，正在读取最新 Revision…");
    const posts = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts).toHaveLength(2);
    expect(String(posts[1]?.[1]?.body)).toBe(firstBody);
    expect(new Headers(posts[1]?.[1]?.headers).get("Idempotency-Key")).toBe(firstKey);
    expect(sessionStorage.getItem("commerce-ops.product-structure-create.create.v1.editor-1.p1")).toBeNull();
  });

  it("uploads one synthetic image per request with unique idempotency keys and adds media without implying create success", async () => {
    setIdentity();
    const uploadKeys: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (url.endsWith("/structure/options")) return json(options);
      if (url.endsWith("/gallery") && init.method !== "POST") return json(gallery);
      if (url.endsWith("/gallery") && init.method === "POST") {
        uploadKeys.push(new Headers(init.headers).get("Idempotency-Key") ?? "");
        expect(init.body).toBeInstanceOf(FormData);
        expect((init.body as FormData).getAll("file")).toHaveLength(1);
        return json({ ...gallery[0], sha256: hash3, basename: "uploaded-synthetic.webp", mutation_id: "upload-1", replayed: false });
      }
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ProductStructureCreateSection productKey="p1" />);
    await screen.findByText("Revision revision-7");
    fireEvent.click(screen.getByRole("button", { name: "新增款式与首个变体" }));
    const file = new File([new Uint8Array([1, 2, 3])], "synthetic-upload.webp", { type: "image/webp", lastModified: 10 });
    fireEvent.change(screen.getByLabelText("上传图片"), { target: { files: [file] } });
    expect(await screen.findByText(/已加入图库并选中/)).toBeInTheDocument();
    expect(uploadKeys).toHaveLength(1); expect(uploadKeys[0]).not.toBe("");
    expect(screen.queryByText(/结构已新增/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /uploaded-synthetic.webp/ })).toHaveAttribute("aria-pressed", "true");
  });

  it("recovers an unknown upload only when the same original bytes are reselected and reuses its key", async () => {
    setIdentity();
    let uploadCount = 0;
    const keys: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (url.endsWith("/structure/options")) return json(options);
      if (url.endsWith("/gallery") && init.method !== "POST") return json(gallery);
      if (url.endsWith("/gallery") && init.method === "POST") {
        uploadCount += 1; keys.push(new Headers(init.headers).get("Idempotency-Key") ?? "");
        if (uploadCount === 1) throw new TypeError("network disconnected");
        return json({ ...gallery[0], sha256: hash3, basename: "recovered.webp", mutation_id: "upload-1", replayed: true });
      }
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const file = new File([new Uint8Array([9, 8, 7])], "recoverable.webp", { type: "image/webp", lastModified: 42 });
    const firstView = render(<ProductStructureCreateSection productKey="p1" />);
    await screen.findByText("Revision revision-7");
    fireEvent.click(screen.getByRole("button", { name: "新增款式与首个变体" }));
    fireEvent.change(screen.getByLabelText("上传图片"), { target: { files: [file] } });
    expect(await screen.findByRole("alert")).toHaveTextContent("上传结果未知");
    firstView.unmount();
    render(<ProductStructureCreateSection productKey="p1" />);
    await screen.findByText("Revision revision-7");
    fireEvent.click(screen.getByRole("button", { name: "新增款式与首个变体" }));
    const retryPicker = screen.getByLabelText("选择原图片以恢复上传");
    fireEvent.change(retryPicker, { target: { files: [file] } });
    expect(await screen.findByText(/已加入图库并选中/)).toBeInTheDocument();
    expect(keys).toHaveLength(2); expect(keys[0]).toBeTruthy(); expect(keys[1]).toBe(keys[0]);
    expect(sessionStorage.getItem("commerce-ops.product-structure-create.upload.v1.editor-1.p1")).toBeNull();
  });

  it("keeps a response for the previous product from replacing the current product options", async () => {
    setIdentity();
    let resolveOld: ((value: Response) => void) | undefined;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/products/old/structure/options")) return new Promise<Response>((resolve) => { resolveOld = resolve; });
      if (url.includes("/products/old/gallery")) return new Promise<Response>(() => undefined);
      if (url.includes("/products/new/structure/options")) return Promise.resolve(json({ ...options, revision_id: "revision-new" }));
      if (url.includes("/products/new/gallery")) return Promise.resolve(json(gallery));
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const view = render(<ProductStructureCreateSection productKey="old" />);
    view.rerender(<ProductStructureCreateSection productKey="new" />);
    expect(await screen.findByText("Revision revision-new")).toBeInTheDocument();
    resolveOld?.(json({ ...options, revision_id: "revision-old" }));
    await waitFor(() => expect(screen.getByText("Revision revision-new")).toBeInTheDocument());
    expect(screen.queryByText("Revision revision-old")).not.toBeInTheDocument();
  });

  it("does not write as a viewer or when disabled", async () => {
    setIdentity("viewer-1", "VIEWER"); setup();
    expect(await screen.findByText("Revision revision-7")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "新增款式与首个变体" })).toBeDisabled();
  });
});
