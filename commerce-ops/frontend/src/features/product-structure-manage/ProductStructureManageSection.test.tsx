import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProductStructureManageSection } from "./ProductStructureManageSection";

const h1 = "a".repeat(64); const h2 = "b".repeat(64); const h3 = "c".repeat(64);
const options = { revision_id: "rev-4", styles: [{ style_id: "s1", style_key: "ST-1", name: "Rayas", status: "active", variants: [
  { variant_id: "v1", variant_key: "V-1", name: "Azul M", status: "active", color: "Azul", size: "M" },
  { variant_id: "v2", variant_key: "V-2", name: "Azul S", status: "archived", color: "Azul", size: "S" },
] }] };
const workspace = { product_key: "p1", revision_id: "rev-4", styles: [{ style_id: "s1", style_key: "ST-1", name: "Rayas", status: "active", variants: [
  { variant_id: "v1", variant_key: "V-1", status: "active", dimensions: { color: "Azul", size: "M" }, internal_sku: "SKU-1", detail_media: [{ sha256: h1, filename: "one.webp" }, { sha256: h2, filename: "two.webp" }, { sha256: h3, filename: "three.webp" }, { sha256: "d".repeat(64), filename: "four.webp" }] },
  { variant_id: "v2", variant_key: "V-2", status: "archived", dimensions: { color: "Azul", size: "S" }, internal_sku: null, detail_media: [] },
] }] };
const heroes = [
  { hero_version_id: "draft", product_key: "p1", version_name: "Draft", status: "draft", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-10-20T00:00:00Z", bindings: [{ variant_id: "v1", sha256: h2 }] },
  { hero_version_id: "ready-old", product_key: "p1", version_name: "Listo antiguo", status: "ready", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-10-18T00:00:00Z", bindings: [{ variant_id: "v1", sha256: h1 }] },
  { hero_version_id: "ready-new", product_key: "p1", version_name: "Listo actual", status: "ready", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-10-19T00:00:00Z", bindings: [{ variant_id: "v1", sha256: h3 }] },
];
const ok = (data: unknown) => new Response(JSON.stringify({ data }), { status: 200, headers: { "Content-Type": "application/json" } });
function identity(actor = "editor-1", role = "EDITOR") {
  const identities: Array<[string, string]> = [["app-actor", actor], ["app-role", role]];
  for (const [name, content] of identities) {
    let meta = document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`);
    if (!meta) { meta = document.createElement("meta"); meta.name = name; document.head.append(meta); }
    meta.content = content;
  }
}
function apiFetch(post: (init: RequestInit) => Response | Promise<Response> = () => ok({ revision_id: "rev-5", variant_id: "v1", status: "archived", replayed: false })) {
  return vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input);
    if (url.endsWith("/structure/options")) return ok(options);
    if (url.endsWith("/media-workspace")) return ok(workspace);
    if (url.endsWith("/hero-versions")) return ok(heroes);
    if (url.endsWith("/structure/archive-variant") && init.method === "POST") return post(init);
    throw new Error(`Unexpected API call: ${init.method ?? "GET"} ${url}`);
  });
}
afterEach(() => { vi.unstubAllGlobals(); sessionStorage.clear(); document.querySelector('meta[name="app-actor"]')?.remove(); document.querySelector('meta[name="app-role"]')?.remove(); vi.restoreAllMocks(); });

describe("ProductStructureManageSection", () => {
  it("reads real data envelopes and presents complete active/history facts with only READY main preview", async () => {
    identity(); const fetchMock = apiFetch(); vi.stubGlobal("fetch", fetchMock);
    render(<ProductStructureManageSection productKey="p1" />);
    expect(await screen.findByText("Revision rev-4")).toBeInTheDocument();
    expect(screen.getByText("SKU：SKU-1")).toBeInTheDocument();
    expect(screen.getByText("SKU：暂未分配 SKU")).toBeInTheDocument();
    expect(screen.getByText(/详情图（共 4 张）/)).toBeInTheDocument();
    expect(screen.getByText("仅展示前 3 张")).toBeInTheDocument();
    expect(screen.getAllByText("主图").length).toBe(2);
    expect(screen.getByText(/已定稿 · Listo actual/)).toBeInTheDocument();
    expect(screen.getByText("历史 SKU（1）")).toBeInTheDocument();
    expect(fetchMock.mock.calls.map(([input]) => new URL(String(input)).pathname)).toEqual(expect.arrayContaining([
      "/api/v1/products/p1/structure/options", "/api/v1/products/p1/media-workspace", "/api/v1/products/p1/hero-versions",
    ]));
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });

  it("requires reason and explicit confirmation then posts the exact CAS body with idempotency key", async () => {
    identity(); const onRevisionChange = vi.fn(); const fetchMock = apiFetch(); vi.stubGlobal("fetch", fetchMock);
    render(<ProductStructureManageSection productKey="p1" onRevisionChange={onRevisionChange} />);
    await screen.findByText("Revision rev-4"); fireEvent.click(screen.getByText("更多操作")); fireEvent.click(screen.getByRole("button", { name: "归档规格" }));
    expect(screen.getByRole("button", { name: "确认归档规格" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("归档理由（必填）"), { target: { value: "SKU no longer sold" } });
    fireEvent.click(screen.getByLabelText("我已核对商品、规格和 Revision，并确认请求归档。"));
    fireEvent.click(screen.getByRole("button", { name: "确认归档规格" }));
    await screen.findByText("规格已归档；历史 SKU、库存和渠道记录仍保留。正在读取最新 Revision…");
    const post = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ expected_revision_id: "rev-4", variant_id: "v1", change_reason: "SKU no longer sold" });
    expect(new Headers(post?.[1]?.headers).get("Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/i);
    expect(onRevisionChange).toHaveBeenCalledWith("rev-5");
    expect(sessionStorage.getItem("commerce-ops.product-structure-manage.archive.v1.editor-1.p1")).toBeNull();
  });

  it("refreshes structure after a sibling write, keeping the reason but clearing the old impact confirmation", async () => {
    identity();
    let revision = "rev-4";
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = String(input);
      if (url.endsWith("/structure/options")) return ok({ ...options, revision_id: revision });
      if (url.endsWith("/media-workspace")) return ok({ ...workspace, revision_id: revision });
      if (url.endsWith("/hero-versions")) return ok(heroes);
      if (init.method === "POST") throw new Error("Refresh-only test must not write");
      throw new Error(url);
    });
    vi.stubGlobal("fetch", fetchMock);
    const view = render(<ProductStructureManageSection productKey="p1" />);
    await screen.findByText("Revision rev-4");
    fireEvent.click(screen.getByText("更多操作")); fireEvent.click(screen.getByRole("button", { name: "归档规格" }));
    fireEvent.change(screen.getByLabelText("归档理由（必填）"), { target: { value: "保留的审核理由" } });
    const checkbox = screen.getByLabelText("我已核对商品、规格和 Revision，并确认请求归档。") as HTMLInputElement;
    fireEvent.click(checkbox);
    expect(checkbox.checked).toBe(true);

    revision = "rev-5";
    view.rerender(<ProductStructureManageSection productKey="p1" refreshRevision="2:rev-5" />);
    await screen.findByText("Revision rev-5");
    expect((screen.getByLabelText("归档理由（必填）") as HTMLInputElement).value).toBe("保留的审核理由");
    expect((screen.getByLabelText("我已核对商品、规格和 Revision，并确认请求归档。") as HTMLInputElement).checked).toBe(false);
    expect(screen.getByText(/当前 SKU 和归档影响/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/structure/options"))).toHaveLength(2);
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });

  it("reports server-side inventory guard rejection without retaining an uncertain request", async () => {
    identity(); const fetchMock = apiFetch(() => new Response(JSON.stringify({ error: { code: "invalid_state", details: { reason: "inventory_not_zero" } } }), { status: 409 })); vi.stubGlobal("fetch", fetchMock);
    render(<ProductStructureManageSection productKey="p1" />);
    await screen.findByText("Revision rev-4"); fireEvent.click(screen.getByText("更多操作")); fireEvent.click(screen.getByRole("button", { name: "归档规格" }));
    fireEvent.change(screen.getByLabelText("归档理由（必填）"), { target: { value: "retire" } });
    fireEvent.click(screen.getByLabelText("我已核对商品、规格和 Revision，并确认请求归档。"));
    fireEvent.click(screen.getByRole("button", { name: "确认归档规格" }));
    expect((await screen.findAllByText("该规格仍有库存，请先处理库存后再移除。")).length).toBeGreaterThan(0);
    expect(sessionStorage.getItem("commerce-ops.product-structure-manage.archive.v1.editor-1.p1")).toBeNull();
    expect(screen.getByText("SKU：SKU-1")).toBeInTheDocument();
  });

  it("freezes UNKNOWN archive and retries the same body and key after remount", async () => {
    identity(); let posts = 0;
    const fetchMock = apiFetch(() => { posts += 1; if (posts === 1) throw new TypeError("network down"); return ok({ revision_id: "rev-5", variant_id: "v1", status: "archived", replayed: true }); });
    vi.stubGlobal("fetch", fetchMock);
    const first = render(<ProductStructureManageSection productKey="p1" />);
    await screen.findByText("Revision rev-4"); fireEvent.click(screen.getByText("更多操作")); fireEvent.click(screen.getByRole("button", { name: "归档规格" }));
    fireEvent.change(screen.getByLabelText("归档理由（必填）"), { target: { value: "retire" } });
    fireEvent.click(screen.getByLabelText("我已核对商品、规格和 Revision，并确认请求归档。"));
    fireEvent.click(screen.getByRole("button", { name: "确认归档规格" }));
    expect((await screen.findAllByText(/请求结果未知/)).length).toBeGreaterThan(0);
    const firstPost = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    const body = String(firstPost?.[1]?.body); const key = new Headers(firstPost?.[1]?.headers).get("Idempotency-Key");
    expect(sessionStorage.getItem("commerce-ops.product-structure-manage.archive.v1.editor-1.p1")).toContain("rev-4");
    first.unmount(); render(<ProductStructureManageSection productKey="p1" />);
    fireEvent.click(await screen.findByRole("button", { name: "重试原归档请求" }));
    await screen.findByText("规格已归档；历史 SKU、库存和渠道记录仍保留。正在读取最新 Revision…");
    const posts2 = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts2).toHaveLength(2); expect(String(posts2[1]?.[1]?.body)).toBe(body);
    expect(new Headers(posts2[1]?.[1]?.headers).get("Idempotency-Key")).toBe(key);
  });

  it("keeps archive unavailable for viewers, disabled cards, and missing actor while preserving read access", async () => {
    identity("viewer-1", "VIEWER"); const fetchMock = apiFetch(); vi.stubGlobal("fetch", fetchMock);
    const { rerender } = render(<ProductStructureManageSection productKey="p1" disabled />);
    expect(await screen.findByText("SKU：SKU-1")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "归档规格" })).not.toBeInTheDocument();
    rerender(<ProductStructureManageSection productKey="p1" />);
    expect(await screen.findByText("SKU：SKU-1")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "归档规格" })).not.toBeInTheDocument();
    document.querySelector('meta[name="app-actor"]')?.remove();
    rerender(<ProductStructureManageSection productKey="p1" />);
    expect(await screen.findByText(/无法验证当前操作者身份/)).toBeInTheDocument();
    expect(screen.getByText("SKU：SKU-1")).toBeInTheDocument();
    expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  });

  it("fails closed when projections disagree on the current revision", async () => {
    identity(); const fetchMock = apiFetch();
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/structure/options")) return ok(options);
      if (url.endsWith("/media-workspace")) return ok({ ...workspace, revision_id: "rev-stale" });
      if (url.endsWith("/hero-versions")) return ok(heroes);
      throw new Error(`Unexpected ${url}`);
    }); vi.stubGlobal("fetch", fetchMock);
    render(<ProductStructureManageSection productKey="p1" />);
    expect(await screen.findByText(/Revision 不一致/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "归档规格" })).not.toBeInTheDocument();
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/structure/options"))).toHaveLength(2));
  });

  it("does not let a late response for the previous product replace the current product", async () => {
    identity();
    let releaseOld: (() => void) | undefined;
    const oldGate = new Promise<void>((resolve) => { releaseOld = resolve; });
    const oldOptions = { ...options, revision_id: "rev-p1", styles: [{ ...options.styles[0]!, style_id: "old-style", style_key: "OLD", name: "Old product", variants: [{ ...options.styles[0]!.variants[0]!, variant_id: "old-variant", variant_key: "OLD-V", name: "Old variant" }] }] };
    const oldWorkspace = { ...workspace, product_key: "p1", revision_id: "rev-p1", styles: [{ ...workspace.styles[0]!, style_id: "old-style", style_key: "OLD", name: "Old product", variants: [{ ...workspace.styles[0]!.variants[0]!, variant_id: "old-variant", variant_key: "OLD-V" }] }] };
    const newOptions = { ...options, revision_id: "rev-p2", styles: [{ ...options.styles[0]!, name: "Current product" }] };
    const newWorkspace = { ...workspace, product_key: "p2", revision_id: "rev-p2" };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input); const oldProduct = url.includes("/products/p1/");
      if (oldProduct) await oldGate;
      if (url.endsWith("/structure/options")) return ok(oldProduct ? oldOptions : newOptions);
      if (url.endsWith("/media-workspace")) return ok(oldProduct ? oldWorkspace : newWorkspace);
      if (url.endsWith("/hero-versions")) return ok(heroes.map((hero) => ({ ...hero, product_key: oldProduct ? "p1" : "p2" })));
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const { rerender } = render(<ProductStructureManageSection productKey="p1" />);
    rerender(<ProductStructureManageSection productKey="p2" />);
    expect(await screen.findByText("Revision rev-p2")).toBeInTheDocument();
    releaseOld?.();
    await waitFor(() => expect(screen.getByText("Current product")).toBeInTheDocument());
    expect(screen.queryByText("Old product")).not.toBeInTheDocument();
  });
});
