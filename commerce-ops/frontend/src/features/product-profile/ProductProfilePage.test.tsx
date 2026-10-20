import { MemoryRouter } from "react-router-dom";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ProductProfilePage } from "./ProductProfilePage";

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
  it("reads actual data envelopes and keeps source notes separate from formal description", async () => {
    document.head.innerHTML = '<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
    installProfileFetch();
    render(<MemoryRouter><ProductProfilePage productKey="p-1" /></MemoryRouter>);
    expect(await screen.findByRole("heading", { level: 1, name: "Zapato" })).toBeInTheDocument();
    expect(screen.getByText("Origen interno")).toBeInTheDocument();
    expect(screen.getByText("Algodón")).toBeInTheDocument();
    expect(screen.getByText(/仅供内部参考/)).toBeInTheDocument();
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
