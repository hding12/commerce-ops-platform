import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useNavigate } from "react-router-dom";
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
