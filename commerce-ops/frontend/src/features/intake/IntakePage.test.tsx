import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { IntakePage } from "./IntakePage";
import {
  editFieldValueJson, fieldDisplayText, normalizeSession, parseAiIntent, parseCreateIntent, parseMutationIntent, validateImageFacts,
} from "./intakeDomain";

const ACTOR = "intake-editor";
const SESSION = "session-synthetic-1";
const sessionData = (overrides: Record<string, unknown> = {}) => ({
  session_id: SESSION, status: "draft", version: 1, created_at: "2026-10-20T00:00:00Z", updated_at: "2026-10-20T00:00:00Z",
  natural_language: "女士亚麻衬衫", proposal_source: null,
  ai: { status: "idle", run_id: null, resume_status: null, model: null, started_at: null, finished_at: null, errors: [], warnings: [] },
  proposal: null, media: { assets: [{ media_id: "media-1", filename: "front.webp", mime_type: "image/webp", width: 1000, height: 1000, thumbnail_url: "/api/v1/intake/sessions/session-synthetic-1/media/media-1" }] },
  diagnostics: { errors: [], warnings: [] }, product_types: [{ product_type_key: "ai-unclassified", label_es: "Sin clasificar" }],
  category_catalog: [], capabilities: ["read", "product.write", "ai.invoke"], ...overrides,
});
const reviewProposal = () => ({
  ai_run_id: "ai-run-synthetic", product_type_key: "ai-unclassified", adapter_version: "synthetic-v1", product_type_candidate: null,
  product_type_candidate_label_es: null, product_type_confidence: "medium", product_type_reason: "fixture", product_type_match_status: "matched",
  product_key_candidate: "camisa-lino", name_es: "Blusa de lino", initial_hero_version_name: "Inicial",
  product_fields: [{ field_key: "material", label_zh: "材质", explanation_zh: "主要面料", confidence: "high", value_json: '{"state":"value","value":{"locale":"es-CL","value":"Lino"}}', evidence: [{ evidence_type: "user_text", source_id: "input", summary_zh: "原始描述证据" }], warning_codes: [], manually_edited: false }],
  styles: [{ style_id: "style-a", name_es: "Principal", fields: [], variants: [{ variant_id: "variant-a", review_name: "Natural", color: { current: { code: "natural", label_es: "Natural" }, original_ai_value: { code: "natural", label_es: "Natural" }, confidence: "high", evidence: [], warning_codes: [], manually_edited: false }, size: null, fields: [], hero_media_ids: [], detail_media_ids: [] }] }],
  unused_media_ids: ["media-1"], warnings: [], errors: [], generated_at: "2026-10-20T00:00:00Z",
});
const reviewSessionData = (version = 3, overrides: Record<string, unknown> = {}) => sessionData({
  status: "review", version, proposal_source: "ai", ai: { status: "success", run_id: "ai-run-synthetic", model: "synthetic", started_at: null, finished_at: null, errors: [], warnings: [] },
  proposal: reviewProposal(), diagnostics: { errors: [], warnings: [], structure_issues: [] },
  field_repair: { invalid: false, issues: [], targets: [], history: { entries: [] }, auto_change_count: 0, upgrade_available: false }, ...overrides,
});
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
function meta(name: string, content: string) {
  let node = document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`);
  if (!node) { node = document.createElement("meta"); node.name = name; document.head.append(node); }
  node.content = content;
}
function renderRoute(path = "/intake") {
  return render(<MemoryRouter initialEntries={[path]}><Routes><Route path="/intake/*" element={<IntakePage />} /></Routes></MemoryRouter>);
}
function syntheticFile(name = "front.webp") {
  const file = new File(["synthetic image bytes"], name, { type: "image/webp", lastModified: 123 });
  Object.defineProperty(file, "arrayBuffer", { value: async () => new TextEncoder().encode("synthetic image bytes").buffer });
  return file;
}
class MockImage {
  naturalWidth = 1000; naturalHeight = 1000;
  onload: (() => void) | null = null; onerror: (() => void) | null = null;
  set src(_value: string) { queueMicrotask(() => this.onload?.()); }
}
function mockImageDecoder() {
  vi.stubGlobal("Image", MockImage);
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:synthetic");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
}
afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear();
  ["app-actor", "app-role", "csrf-token"].forEach((key) => document.querySelector(`meta[name="${key}"]`)?.remove());
  window.history.replaceState({}, "", "/intake");
});

describe("intake projection and idempotent recovery", () => {
  it("validates real session envelope and image facts without promoting proposal review", () => {
    expect(normalizeSession({ data: sessionData() }, SESSION)?.ai.status).toBe("idle");
    expect(normalizeSession({ data: sessionData({ version: "1" }) }, SESSION)).toBeNull();
    expect(normalizeSession({ data: sessionData() }, "another-session")).toBeNull();
    expect(validateImageFacts({ mimeType: "image/webp", decoded: true, width: 1000, height: 1000 })).toEqual([]);
    expect(validateImageFacts({ mimeType: "image/webp", decoded: true, width: 1200, height: 900 })).toContain("orientation_invalid");
    expect(validateImageFacts({ mimeType: "image/svg+xml", decoded: false, width: 0, height: 0 })).toEqual(["format_unsupported"]);
    expect(validateImageFacts({ mimeType: "image/png", decoded: true, width: 799, height: 1000 })).toContain("dimensions_too_small");
    const field = { value_json: '{"state":"value","value":{"locale":"es-CL","value":"Lino"}}' };
    expect(fieldDisplayText(field)).toBe("Lino");
    expect(JSON.parse(editFieldValueJson(field.value_json, "Algodón"))).toEqual({ state: "value", value: { locale: "es-CL", value: "Algodón" } });
    const mutation = { version: 1, actor: ACTOR, sessionId: SESSION, key: "d".repeat(32), method: "review", body: { expected_version: 3, action: "edit_product_name", params: { name_es: "Blusa" } } };
    expect(parseMutationIntent(JSON.stringify(mutation), ACTOR, SESSION)).toMatchObject({ method: "review", body: mutation.body });
    expect(parseMutationIntent(JSON.stringify(mutation), "other-actor", SESSION)).toBeNull();
  });

  it("binds stored create/AI retry intents to actor and session identity", () => {
    const create = { version: 1, actor: ACTOR, description: "描述", key: "a".repeat(32), files: [{ name: "a.png", size: 1, lastModified: 1, type: "image/png", sha256: "b".repeat(64) }] };
    expect(parseCreateIntent(JSON.stringify(create), ACTOR)).toMatchObject({ actor: ACTOR, key: create.key });
    expect(parseCreateIntent(JSON.stringify(create), "other-actor")).toBeNull();
    const ai = { version: 1, actor: ACTOR, sessionId: SESSION, key: "c".repeat(32), runId: "ai-run-synthetic", body: { expected_version: 1, product_type_key: "ai-unclassified" } };
    expect(parseAiIntent(JSON.stringify(ai), ACTOR, SESSION)?.body.expected_version).toBe(1);
    expect(parseAiIntent(JSON.stringify(ai), "other-actor", SESSION)).toBeNull();
    expect(parseAiIntent(JSON.stringify(ai), ACTOR, "other-session")).toBeNull();
  });

  it("creates a session with exact multipart names and then restores its server projection", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf"); mockImageDecoder();
    const requests: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input); requests.push({ url, init });
      if (url.endsWith("/api/v1/intake/sessions") && init?.method === "POST") {
        const form = init.body as FormData;
        expect(form.get("description")).toBe("女士亚麻衬衫");
        expect(form.getAll("files")).toHaveLength(1);
        expect(new Headers(init.headers).get("Idempotency-Key")).toMatch(/^[a-f0-9]{32}$/);
        expect(new Headers(init.headers).get("X-CSRF-Token")).toBe("synthetic-csrf");
        return Promise.resolve(json({ data: { session_id: SESSION, status: "draft", files: { accepted: [{ file_ref: "file-1", media_id: "media-1" }], duplicates: [], rejected: [], warnings: [] } } }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: sessionData() }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    renderRoute();
    fireEvent.change(screen.getByLabelText(/商品描述/), { target: { value: "女士亚麻衬衫" } });
    fireEvent.change(screen.getByLabelText(/选择图片/), { target: { files: [syntheticFile()] } });
    expect(await screen.findByText("规格通过")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "创建入库会话" }));
    expect(await screen.findByRole("heading", { name: "商品入库会话" })).toBeInTheDocument();
    expect(screen.getByText("女士亚麻衬衫")).toBeInTheDocument();
    expect(requests.map((request) => request.url)).toEqual([
      expect.stringContaining("/api/v1/intake/sessions"), expect.stringContaining(`/api/v1/intake/sessions/${SESSION}`),
    ]);
    expect(screen.getByRole("link", { name: /商品入库/ })).toHaveAttribute("href", "/intake");
  });

  it("explains an expired CSRF token, retains the current form, and does not retry", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "expired-synthetic-csrf"); mockImageDecoder();
    const fetchMock = vi.fn().mockResolvedValue(json({ error: { code: "forbidden", details: { reason: "csrf_expired" } } }, 403));
    vi.stubGlobal("fetch", fetchMock);
    renderRoute();
    const description = screen.getByLabelText(/商品描述/) as HTMLTextAreaElement;
    fireEvent.change(description, { target: { value: "合成商品描述，需保留" } });
    fireEvent.change(screen.getByLabelText(/选择图片/), { target: { files: [syntheticFile()] } });
    expect(await screen.findByText("规格通过")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "创建入库会话" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("页面安全校验已过期");
    expect(screen.getByRole("alert")).toHaveTextContent("本次请求已被拒绝，不会自动重试");
    expect(screen.getByRole("alert")).toHaveTextContent("刷新页面后重新填写");
    expect(screen.getByRole("alert")).toHaveTextContent("再手动重试");
    expect(description).toHaveValue("合成商品描述，需保留");
    expect(screen.getByText("front.webp")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("heading", { name: "上一次创建结果需要核对" })).not.toBeInTheDocument();
  });

  it("persists uncertain create request and retries the exact body with its key after remount", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf"); mockImageDecoder();
    const firstPost = vi.fn();
    const keys: string[] = [];
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/intake/sessions") && init?.method === "POST") {
        keys.push(new Headers(init.headers).get("Idempotency-Key") ?? "");
        if (firstPost.mock.calls.length === 0) { firstPost(); return Promise.reject(new Error("network disconnected")); }
        return Promise.resolve(json({ data: { session_id: SESSION, status: "draft", files: { accepted: [{ file_ref: "file-1", media_id: "m1" }], duplicates: [], rejected: [], warnings: [] } } }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: sessionData() }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    const first = renderRoute();
    fireEvent.change(screen.getByLabelText(/商品描述/), { target: { value: "同一描述" } });
    fireEvent.change(screen.getByLabelText(/选择图片/), { target: { files: [syntheticFile()] } });
    await screen.findByText("规格通过");
    fireEvent.click(screen.getByRole("button", { name: "创建入库会话" }));
    expect(await screen.findByRole("heading", { name: "上一次创建结果需要核对" })).toBeInTheDocument();
    const stored = sessionStorage.getItem(`commerce-ops:intake:v1:create-pending:${encodeURIComponent(ACTOR)}`);
    expect(parseCreateIntent(stored, ACTOR)?.description).toBe("同一描述");
    first.unmount();
    renderRoute();
    expect((screen.getByLabelText(/商品描述/) as HTMLTextAreaElement).value).toBe("同一描述");
    fireEvent.change(screen.getByLabelText(/重新选择原请求/), { target: { files: [syntheticFile()] } });
    await screen.findByText("规格通过");
    fireEvent.click(screen.getByRole("button", { name: "选择同一批图片后重试" }));
    expect(await screen.findByRole("heading", { name: "商品入库会话" })).toBeInTheDocument();
    expect(keys[0]).toBe(keys[1]);
    expect(sessionStorage.getItem(`commerce-ops:intake:v1:create-pending:${encodeURIComponent(ACTOR)}`)).toBeNull();
  });

  it("requires one-time explicit AI authorization and posts the exact versioned body", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf");
    const fetcher = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/ai-runs`) && init?.method === "POST") {
        expect(JSON.parse(String(init.body))).toEqual({ expected_version: 1, product_type_key: "ai-unclassified" });
        expect(new Headers(init.headers).get("Idempotency-Key")).toMatch(/^[a-f0-9]{32}$/);
        return Promise.resolve(json({ data: sessionData({ status: "ai_running", version: 2,
          ai: { status: "running", run_id: "ai-run-synthetic", errors: [], warnings: [] } }) }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: sessionData() }));
      throw new Error(`Unexpected API request: ${url}`);
    });
    vi.stubGlobal("fetch", fetcher);
    renderRoute(`/intake/${SESSION}`);
    expect(await screen.findByRole("heading", { name: "分析与会话状态" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "调用模型生成审核稿" })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /我授权本次/ }));
    fireEvent.click(screen.getByRole("button", { name: "调用模型生成审核稿" }));
    expect(await screen.findByText("正在读取异步任务状态；刷新页面后仍可从同一会话恢复，不会自动再次调用模型。" )).toBeInTheDocument();
    expect(fetcher.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true);
    expect(screen.queryByRole("checkbox", { name: /我授权本次/ })).not.toBeInTheDocument();
  });

  it("retains an unknown AI request and only retries the frozen same body and key", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf");
    const postKeys: string[] = []; let postCount = 0;
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/ai-runs`) && init?.method === "POST") {
        postKeys.push(new Headers(init.headers).get("Idempotency-Key") ?? ""); postCount += 1;
        return postCount === 1 ? Promise.reject(new Error("network disconnected"))
          : Promise.resolve(json({ data: sessionData({ status: "ai_running", version: 2, ai: { status: "running", run_id: "ai-run-synthetic", errors: [], warnings: [] } }) }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: sessionData() }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    renderRoute(`/intake/${SESSION}`);
    await screen.findByRole("heading", { name: "分析与会话状态" });
    fireEvent.click(screen.getByRole("checkbox", { name: /我授权本次/ }));
    fireEvent.click(screen.getByRole("button", { name: "调用模型生成审核稿" }));
    expect(await screen.findByText(/分析结果待核对；原请求已保留/)).toBeInTheDocument();
    const storedBeforeRetry = sessionStorage.getItem(`commerce-ops:intake:v1:ai-pending:${encodeURIComponent(ACTOR)}:${encodeURIComponent(SESSION)}`);
    const intent = parseAiIntent(storedBeforeRetry, ACTOR, SESSION);
    expect(intent?.body).toEqual({ expected_version: 1, product_type_key: "ai-unclassified" });
    expect(intent?.runId).toBeTruthy();
    fireEvent.click(screen.getByRole("checkbox", { name: /我授权本次/ }));
    fireEvent.click(screen.getByRole("button", { name: "按原请求重试分析" }));
    await waitFor(() => expect(postCount).toBe(2));
    expect(postKeys[0]).toBe(postKeys[1]);
    expect(sessionStorage.getItem(`commerce-ops:intake:v1:ai-pending:${encodeURIComponent(ACTOR)}:${encodeURIComponent(SESSION)}`)).toBeNull();
  });

  it("edits Proposal fields through the exact versioned ReviewAction without resending source text", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf");
    let posted: { body?: string; key?: string } = {};
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/review/actions`) && init?.method === "POST") {
        posted = { body: String(init.body), key: new Headers(init.headers).get("Idempotency-Key") ?? "" };
        return Promise.resolve(json({ data: reviewSessionData(4, { natural_language: "DO_NOT_RESEND_SOURCE" }) }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: reviewSessionData() }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    renderRoute(`/intake/${SESSION}`);
    await screen.findByRole("heading", { name: "分析与会话状态" });
    fireEvent.click(screen.getByRole("button", { name: "3. 商品内容" }));
    const material = await screen.findByLabelText(/材质/);
    fireEvent.change(material, { target: { value: "Algodón" } });
    fireEvent.click(screen.getByRole("button", { name: "保存属性" }));
    await waitFor(() => expect(posted.body).toBeTruthy());
    const body = JSON.parse(posted.body ?? "{}") as Record<string, unknown>;
    expect(body).toEqual({ expected_version: 3, action: "edit_field", params: { field_key: "material", scope: "product", value_json: '{"state":"value","value":{"locale":"es-CL","value":"Algodón"}}' } });
    expect(posted.key).toMatch(/^[a-f0-9]{32}$/);
    expect(posted.body).not.toContain("DO_NOT_RESEND_SOURCE");
    expect(screen.getByText(/原始入库描述保持隔离/)).toBeInTheDocument();
  });

  it("persists an unknown review action and retries only the original action body and key after remount", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf");
    let count = 0; const sent: Array<{ body: string; key: string }> = [];
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/review/actions`) && init?.method === "POST") {
        count += 1; sent.push({ body: String(init.body), key: new Headers(init.headers).get("Idempotency-Key") ?? "" });
        return count === 1 ? Promise.reject(new Error("disconnected")) : Promise.resolve(json({ data: reviewSessionData(4) }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: reviewSessionData() }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    const first = renderRoute(`/intake/${SESSION}`);
    await screen.findByRole("heading", { name: "分析与会话状态" });
    fireEvent.click(screen.getByRole("button", { name: "3. 商品内容" }));
    fireEvent.change(screen.getByLabelText(/商品名称/), { target: { value: "Blusa editada" } });
    fireEvent.click(screen.getAllByRole("button", { name: "保存" })[0]!);
    expect(await screen.findByText("有一项请求结果待核对")).toBeInTheDocument();
    const raw = sessionStorage.getItem(`commerce-ops:intake:v1:mutation:${encodeURIComponent(ACTOR)}:${encodeURIComponent(SESSION)}`);
    expect(parseMutationIntent(raw, ACTOR, SESSION)?.method).toBe("review");
    first.unmount();
    renderRoute(`/intake/${SESSION}`);
    await screen.findByText("有一项请求结果待核对");
    fireEvent.click(screen.getByRole("button", { name: "按原请求重试" }));
    await waitFor(() => expect(count).toBe(2));
    expect(sent[0]?.body).toBe(sent[1]?.body);
    expect(sent[0]?.key).toBe(sent[1]?.key);
    expect(sessionStorage.getItem(`commerce-ops:intake:v1:mutation:${encodeURIComponent(ACTOR)}:${encodeURIComponent(SESSION)}`)).toBeNull();
  });

  it("revalidates before Apply and shows the returned product link", async () => {
    meta("app-actor", ACTOR); meta("app-role", "publisher"); meta("csrf-token", "synthetic-csrf");
    const writes: Array<{ url: string; body: unknown; key: string }> = [];
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input); const body = init?.body ? JSON.parse(String(init.body)) : null;
      if (init?.method === "POST") {
        writes.push({ url, body, key: new Headers(init.headers).get("Idempotency-Key") ?? "" });
        if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/validate`)) return Promise.resolve(json({ data: reviewSessionData(4) }));
        if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/apply`)) return Promise.resolve(json({ data: { session_id: SESSION, status: "applied", product_key: "product-synthetic", product_url: "/products/product-synthetic", cleanup_warning: false } }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: reviewSessionData() }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    const first = renderRoute(`/intake/${SESSION}`);
    await screen.findByRole("heading", { name: "分析与会话状态" });
    fireEvent.click(screen.getByRole("button", { name: "4. 检查并入库" }));
    fireEvent.click(screen.getByRole("button", { name: "确认并入库" }));
    expect(await screen.findByRole("link", { name: "打开商品详情" })).toHaveAttribute("href", "/products/product-synthetic");
    expect(writes.map((item) => item.url)).toEqual([expect.stringContaining("/validate"), expect.stringContaining("/apply")]);
    expect(writes[0]?.body).toEqual({ expected_version: 3 });
    expect(writes[1]?.body).toEqual({ expected_version: 4, warnings_confirmed: false });
    expect(writes.every((item) => /^[a-f0-9]{32}$/.test(item.key))).toBe(true);
    expect(sessionStorage.getItem(`commerce-ops:intake:v1:apply-result:${encodeURIComponent(ACTOR)}:${encodeURIComponent(SESSION)}`)).toContain("product-synthetic");
    first.unmount();
    renderRoute(`/intake/${SESSION}`);
    expect(await screen.findByRole("link", { name: "打开商品详情" })).toHaveAttribute("href", "/products/product-synthetic");
  });

  it("appends media with the legacy multipart DTO and current selected Variant", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf");
    const uploads: Array<{ body: FormData; key: string }> = [];
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/media`) && init?.method === "POST") {
        uploads.push({ body: init.body as FormData, key: new Headers(init.headers).get("Idempotency-Key") ?? "" });
        return Promise.resolve(json({ data: reviewSessionData(4) }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: reviewSessionData() }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    renderRoute(`/intake/${SESSION}`);
    await screen.findByRole("heading", { name: "分析与会话状态" });
    fireEvent.click(screen.getByRole("button", { name: "2. 商品结构" }));
    fireEvent.change(await screen.findByLabelText("追加详情图"), { target: { files: [syntheticFile("back.webp")] } });
    await waitFor(() => expect(uploads).toHaveLength(1));
    expect(uploads[0]?.body.get("expected_version")).toBe("3");
    expect(uploads[0]?.body.get("variant_id")).toBe("variant-a");
    expect(uploads[0]?.body.get("role")).toBe("detail");
    expect((uploads[0]?.body.get("files") as File).name).toBe("back.webp");
    expect(uploads[0]?.key).toMatch(/^[a-f0-9]{32}$/);
  });

  it("sends the exact field-repair defer action and keeps it as a service decision", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf");
    const actions: Array<{ body: Record<string, unknown>; key: string }> = [];
    const session = reviewSessionData(3, { field_repair: {
      invalid: false, upgrade_available: false, auto_change_count: 0,
      issues: [{ source_scope: "product", source_style_id: null, source_variant_id: null, field_key: "composition", code: "optional_fact", message_zh: "可选成分信息待核对", value: "Algodón", original_field: { field_key: "composition", label_zh: "成分", value_json: '{"state":"value","value":"Algodón"}' }, allowed_actions: ["defer"] }],
      targets: [], history: { entries: [] },
    } });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/review/actions`) && init?.method === "POST") {
        actions.push({ body: JSON.parse(String(init.body)) as Record<string, unknown>, key: new Headers(init.headers).get("Idempotency-Key") ?? "" });
        return Promise.resolve(json({ data: reviewSessionData(4) }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: session }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    renderRoute(`/intake/${SESSION}`);
    await screen.findByRole("heading", { name: "分析与会话状态" });
    fireEvent.click(screen.getByRole("button", { name: "3. 商品内容" }));
    fireEvent.click(await screen.findByRole("button", { name: "稍后补充，继续入库" }));
    await waitFor(() => expect(actions).toHaveLength(1));
    expect(actions[0]?.body).toEqual({ expected_version: 3, action: "resolve_field", params: { source_scope: "product", source_field_key: "composition", action: "defer" } });
    expect(actions[0]?.key).toMatch(/^[a-f0-9]{32}$/);
  });

  it("cancels the identified AI run with only the legacy expected_version body", async () => {
    meta("app-actor", ACTOR); meta("app-role", "editor"); meta("csrf-token", "synthetic-csrf"); vi.spyOn(window, "confirm").mockReturnValue(true);
    const cancellations: Array<{ url: string; body: string; key: string }> = [];
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}/ai-runs/ai-run-synthetic/cancel`) && init?.method === "POST") {
        cancellations.push({ url, body: String(init.body), key: new Headers(init.headers).get("Idempotency-Key") ?? "" });
        return Promise.resolve(json({ data: sessionData({ status: "draft", version: 4, ai: { status: "cancelled", run_id: "ai-run-synthetic", errors: [], warnings: [] } }) }));
      }
      if (url.endsWith(`/api/v1/intake/sessions/${SESSION}`)) return Promise.resolve(json({ data: sessionData({ status: "ai_running", version: 3, ai: { status: "running", run_id: "ai-run-synthetic", errors: [], warnings: [] } }) }));
      throw new Error(`Unexpected API request: ${url}`);
    }));
    renderRoute(`/intake/${SESSION}`);
    await screen.findByRole("heading", { name: "分析与会话状态" });
    fireEvent.click(screen.getByRole("button", { name: "1. 输入资料" }));
    fireEvent.click(screen.getByRole("button", { name: "取消当前分析任务" }));
    await waitFor(() => expect(cancellations).toHaveLength(1));
    expect(JSON.parse(cancellations[0]?.body ?? "{}")).toEqual({ expected_version: 3 });
    expect(cancellations[0]?.key).toMatch(/^[a-f0-9]{32}$/);
  });

  it("shows a generated proposal as pending human review, not as approved", async () => {
    meta("app-actor", "viewer-1"); meta("app-role", "viewer");
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(json({ data: sessionData({ status: "review", ai: { status: "success", run_id: "ai-run-synthetic", errors: [], warnings: [] }, proposal: { name_es: "Camisa de lino" }, capabilities: ["read"] }) }))));
    renderRoute(`/intake/${SESSION}`);
    expect(await screen.findByText("审核稿已生成，待人工审核")).toBeInTheDocument();
    expect(screen.getByText("分析成功不代表审核完成，也不会自动写入商品主数据。")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "调用模型生成审核稿" })).not.toBeInTheDocument();
  });
});

it("does not present an applied session as awaiting review or offer model invocation", async () => {
  meta("app-actor", ACTOR); meta("app-role", "editor");
  vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(json({ data: reviewSessionData(10, { status: "applied" }) }))));
  renderRoute(`/intake/${SESSION}`);
  await screen.findByText(/会话 .*已入库/);
  expect(screen.queryByText("审核稿已生成，待人工审核")).not.toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "按需启动分析" })).not.toBeInTheDocument();
});
