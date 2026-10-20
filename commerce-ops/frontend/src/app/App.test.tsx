import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "./App";

function renderApp(path = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}><App /></MemoryRouter>
    </QueryClientProvider>,
  );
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
    expect(screen.getByText("计划结果页只读；草稿编辑器使用草稿读取、创建和保存接口")).toBeInTheDocument();
    expect(screen.getByText("计划结果页只读；草稿编辑器可保存草稿资料，但不会确认或发送渠道请求。")).toBeInTheDocument();
    expect(screen.getByText("preview-user")).toBeInTheDocument();
    expect(screen.getByText("Admin")).toBeInTheDocument();
    expect(screen.getByText("build-123")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "预览信息页" })).toBeInTheDocument();
  });

  it("does not turn an unknown route into a pretend business page", () => {
    renderApp("/products");
    expect(screen.getByRole("heading", { name: "开发预览路由不存在" })).toBeInTheDocument();
  });

  it("supports navigation back from the engineering preview information route", () => {
    renderApp("/info");
    expect(screen.getByRole("heading", { name: "工程预览信息" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "返回首页" }));
    expect(screen.getByRole("heading", { name: "React 前端工程基础" })).toBeInTheDocument();
  });

  it("matches the new plan route before the dynamic plan result route", () => {
    renderApp("/channel/plans/new");
    expect(screen.getByRole("heading", { name: "发布计划草稿" })).toBeInTheDocument();
    expect(screen.getByText("新建草稿需要指定商品")).toBeInTheDocument();
  });
});
