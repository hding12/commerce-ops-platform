import { fireEvent, render, screen, within, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

function renderApp(path = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}><App /></MemoryRouter>
    </QueryClientProvider>,
  );
}

function DraftSwitcher() {
  const navigate = useNavigate();
  return <button type="button" onClick={() => navigate("/channel/plans/new?draft_id=draft-two")}>打开第二个草稿</button>;
}

const d16Product = {
  product_key: "p-d16", name: "Synthetic D16 Product", product_type_key: "apparel", status: "active",
  revision_id: "rev-d16", revision_number: 1, style_count: 1, variant_count: 1, active_variant_count: 1,
  thumbnail_sha256: null, thumbnail_hero_version_name: null, merged_target: null,
};
const d16Envelope = (data: unknown) => new Response(JSON.stringify({ data }), { status: 200, headers: { "Content-Type": "application/json" } });

function installD16Fetch() {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), window.location.origin).pathname;
    if (path.endsWith("/detail")) return d16Envelope(d16Product);
    if (path.endsWith("/management")) return d16Envelope({ product_key: "p-d16", revision_id: "rev-d16", status: "active", name: d16Product.name, description: null, editable_fields: [], actions: [], blockers: [] });
    if (path.endsWith("/source-description")) return d16Envelope({ revision_id: "rev-d16", source_description: null });
    if (path.endsWith("/intake-notes")) return d16Envelope({ product_key: "p-d16", items: [] });
    if (path.endsWith("/size-measurements")) return d16Envelope({ revision_id: "rev-d16", records: [], sku_options: [] });
    return new Response(JSON.stringify({ error: { code: "synthetic_not_found" } }), { status: 404 });
  }));
}

function RouteProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return <><output data-testid="current-route">{location.pathname}{location.search}{location.hash}</output><button type="button" onClick={() => navigate(-1)}>浏览器返回</button></>;
}

function renderLegacyRoute(entries: string[], initialIndex: number) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={entries} initialIndex={initialIndex}><App /><RouteProbe /></MemoryRouter></QueryClientProvider>);
}

describe("development preview shell", () => {
  beforeEach(() => {
    document.head.innerHTML = '<meta name="app-actor" content=""><meta name="app-role" content=""><meta name="app-build" content="vite-dev">';
  });

  it("labels itself as a preview and accurately describes the supported draft writes", () => {
    document.head.innerHTML = '<meta name="app-actor" content="preview-user"><meta name="app-role" content="Admin"><meta name="app-build" content="build-123">';
    renderApp();
    expect(screen.getByRole("heading", { name: "React 前端工程基础" })).toBeInTheDocument();
    expect(screen.getByText("开发预览", { selector: "span" })).toBeInTheDocument();
    expect(screen.getByText("已迁移页面调用现有业务接口；生产环境尚未切换")).toBeInTheDocument();
    expect(screen.getByText("迁移中的功能预览；业务操作沿用服务端权限、确认和审计。请仅在隔离测试环境验收。")).toBeInTheDocument();
    expect(screen.getByText("preview-user")).toBeInTheDocument();
    expect(screen.getByText("Admin")).toBeInTheDocument();
    expect(screen.getByText("build-123")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "预览信息页" })).toBeInTheDocument();
  });

  it("provides a global navigation for the React modules that have routes", () => {
    renderApp("/info");
    const navigation = screen.getByRole("navigation", { name: "主导航" });
    expect(within(navigation).getByRole("link", { name: "商品库" })).toHaveAttribute("href", "/products");
    expect(within(navigation).getByRole("link", { name: "广告" })).toHaveAttribute("href", "/ads");
  });

  it("does not turn an unknown route into a pretend business page", () => {
    renderApp("/not-a-real-module");
    expect(screen.getByRole("heading", { name: "开发预览路由不存在" })).toBeInTheDocument();
  });

  it("supports navigation back from the engineering preview information route", () => {
    renderApp("/info");
    expect(screen.getByRole("heading", { name: "工程预览信息" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "返回首页" }));
    expect(screen.getByRole("heading", { name: "React 前端工程基础" })).toBeInTheDocument();
  });

  it("matches the new plan route before the dynamic plan result route", async () => {
    renderApp("/channel/plans/new");
    expect(await screen.findByRole("heading", { name: "发布计划草稿" })).toBeInTheDocument();
    expect(screen.getByText("新建草稿需要指定商品")).toBeInTheDocument();
  });

  it("resets editor-local state when the draft_id changes on the same route", async () => {
    vi.resetModules();
    vi.doMock("../features/publish-draft/PublishDraftPage", async () => {
      const React = await import("react");
      const { useLocation } = await import("react-router-dom");
      return {
        PublishDraftPage: function MockPublishDraftPage() {
          const location = useLocation();
          const [count, setCount] = React.useState(0);
          return <section><p>{location.search}:{count}</p><button type="button" onClick={() => setCount((value) => value + 1)}>编辑本地状态</button></section>;
        },
      };
    });
    try {
      const { App: AppWithMockDraft } = await import("./App");
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/channel/plans/new?draft_id=draft-one"]}>
            <AppWithMockDraft /><DraftSwitcher />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(await screen.findByText("?draft_id=draft-one:0")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "编辑本地状态" }));
      expect(screen.getByText("?draft_id=draft-one:1")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "打开第二个草稿" }));
      expect(await screen.findByText("?draft_id=draft-two:0")).toBeInTheDocument();
    } finally {
      vi.doUnmock("../features/publish-draft/PublishDraftPage");
      vi.resetModules();
    }
  });

  it("offers a reload recovery action when a route chunk fails", async () => {
    vi.resetModules();
    vi.doMock("../features/channel-plans/ChannelPlanResultPage", () => Promise.reject(new Error("chunk unavailable")));
    try {
      const { App: AppWithBrokenChunk } = await import("./App");
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/channel/plans/plan-1"]}><AppWithBrokenChunk /></MemoryRouter>
        </QueryClientProvider>,
      );
      expect(await screen.findByRole("heading", { name: "页面资源暂时无法加载" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "重新加载页面" })).toBeInTheDocument();
    } finally {
      vi.doUnmock("../features/channel-plans/ChannelPlanResultPage");
      vi.resetModules();
    }
  });
});

describe("legacy product navigation", () => {
  beforeEach(() => {
    document.head.innerHTML = '<meta name="app-actor" content=""><meta name="app-role" content=""><meta name="app-build" content="vite-dev">';
    installD16Fetch();
  });

  it("routes the old styles anchor and browser back skips the replaced legacy URL", async () => {
    renderLegacyRoute(["/info", "/products/p-d16?source=legacy#detail-styles"], 1);

    expect(await screen.findByRole("heading", { level: 1, name: "款式与变体" })).toBeInTheDocument();
    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/products\/p-d16\/styles\?source=legacy$/);
    fireEvent.click(screen.getByRole("button", { name: "浏览器返回" }));
    await waitFor(() => expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/info$/));
    expect(screen.getByRole("heading", { level: 1, name: "工程预览信息" })).toBeInTheDocument();
  });

  it("clears an unavailable old channels anchor and keeps the same product profile", async () => {
    renderLegacyRoute(["/info", "/products/p-d16?source=legacy#detail-channels"], 1);

    expect(await screen.findByRole("heading", { level: 1, name: "Synthetic D16 Product" })).toBeInTheDocument();
    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/products\/p-d16\?source=legacy$/);
    expect(screen.getByText("p-d16", { selector: ".profile-key" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "浏览器返回" }));
    await waitFor(() => expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/info$/));
  });
});
