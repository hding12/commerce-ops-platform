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
    if (path.endsWith("/api/v1/channel/products/p-d16/listings")) return d16Envelope({ product_key: "p-d16", listings: [], accounts: [], visible_accounts: [] });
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

describe("React application shell", () => {
  beforeEach(() => {
    document.head.innerHTML = '<meta name="app-actor" content=""><meta name="app-role" content=""><meta name="app-build" content="vite-dev">';
  });

  it("shows operational entry points only for mounted modules", () => {
    document.head.innerHTML = '<meta name="app-actor" content="preview-user"><meta name="app-role" content="admin"><meta name="app-catalog-enabled" content="1">';
    renderApp();
    expect(screen.getByRole("heading", { name: "商品运营工作台" })).toBeInTheDocument();
    expect(within(screen.getByRole("navigation", { name: "工作入口" })).getByRole("link", { name: "商品库" })).toHaveAttribute("href", "/products");
    expect(screen.queryByRole("link", { name: "广告" })).not.toBeInTheDocument();
  });

  it("provides a global navigation for the React modules that have routes", () => {
    document.head.innerHTML = '<meta name="app-actor" content="admin-user"><meta name="app-role" content="ADMIN"><meta name="app-build" content="release-fixture"><meta name="app-catalog-enabled" content="1"><meta name="app-channel-enabled" content="1"><meta name="app-ads-enabled" content="1">';
    renderApp("/info");
    const navigation = screen.getByRole("navigation", { name: "主导航" });
    expect(within(navigation).getByRole("link", { name: "商品库" })).toHaveAttribute("href", "/products");
    expect(within(navigation).getByRole("link", { name: "广告" })).toHaveAttribute("href", "/ads");
    expect(within(navigation).getByRole("link", { name: "渠道" })).toHaveAttribute("href", "/channel");
    expect(within(navigation).queryByRole("link", { name: "销售" })).not.toBeInTheDocument();
  });

  it("shows the injected build identifier in the shared production footer", () => {
    document.head.innerHTML = '<meta name="app-actor" content="admin-user"><meta name="app-role" content="admin"><meta name="app-build" content="release-fixture">';
    renderApp("/info");
    expect(screen.getByText("Commerce Ops Platform · release-fixture")).toBeInTheDocument();
    expect(screen.queryByText(/开发预览/)).not.toBeInTheDocument();
  });

  it("does not turn an unknown route into a pretend business page", () => {
    renderApp("/not-a-real-module");
    expect(screen.getByRole("heading", { name: "页面不存在" })).toBeInTheDocument();
  });

  it("supports navigation back from the engineering preview information route", () => {
    renderApp("/info");
    expect(screen.getByRole("heading", { name: "应用信息" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "返回首页" }));
    expect(screen.getByRole("heading", { name: "商品运营工作台" })).toBeInTheDocument();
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

  it("keeps product profile visible while the measurements chunk is pending", async () => {
    let releaseChunk!: (module: { ProductSizeMeasurementsSection: () => React.ReactNode }) => void;
    const chunk = new Promise<{ ProductSizeMeasurementsSection: () => React.ReactNode }>((resolve) => { releaseChunk = resolve; });
    vi.resetModules();
    vi.doMock("../features/product-size-measurements/ProductSizeMeasurementsSection", () => chunk);
    installD16Fetch();
    try {
      const { App: AppWithDelayedMeasurements } = await import("./App");
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/products/p-d16"]}><AppWithDelayedMeasurements /></MemoryRouter></QueryClientProvider>);
      expect(await screen.findByText("Synthetic D16 Product")).toBeInTheDocument();
      expect(await screen.findByRole("heading", { level: 1, name: "商品资料" })).toBeInTheDocument();
      expect(screen.getByRole("navigation", { name: "商品功能导航" })).toBeInTheDocument();
      expect(screen.getByText("正在加载尺码与测量…")).toBeInTheDocument();
      releaseChunk({ ProductSizeMeasurementsSection: () => <section>测量模块已载入</section> });
      expect(await screen.findByText("测量模块已载入")).toBeInTheDocument();
    } finally {
      vi.doUnmock("../features/product-size-measurements/ProductSizeMeasurementsSection");
      vi.resetModules();
    }
  });
});

describe("legacy product navigation", () => {
  beforeEach(() => {
    document.head.innerHTML = '<meta name="app-actor" content="admin-user"><meta name="app-role" content="admin"><meta name="app-build" content="vite-dev"><meta name="app-catalog-enabled" content="1"><meta name="app-channel-enabled" content="1">';
    installD16Fetch();
  });

  it("routes the old styles anchor and browser back skips the replaced legacy URL", async () => {
    renderLegacyRoute(["/info", "/products/p-d16?source=legacy#detail-styles"], 1);

    expect(await screen.findByRole("heading", { level: 1, name: "款式、SKU 与尺码" })).toBeInTheDocument();
    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/products\/p-d16\/styles\?source=legacy$/);
    fireEvent.click(screen.getByRole("button", { name: "浏览器返回" }));
    await waitFor(() => expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/info$/));
    expect(screen.getByRole("heading", { level: 1, name: "应用信息" })).toBeInTheDocument();
  });

  it("routes the old channels anchor to the React channel-link page", async () => {
    renderLegacyRoute(["/info", "/products/p-d16?source=legacy#detail-channels"], 1);

    expect(await screen.findByRole("heading", { level: 1, name: "渠道链接与状态" })).toBeInTheDocument();
    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/products\/p-d16\/channels\?source=legacy$/);
    fireEvent.click(screen.getByRole("button", { name: "浏览器返回" }));
    await waitFor(() => expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/info$/));
  });
});
