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

  it("labels itself as a preview and discloses that it has no business API", () => {
    document.head.innerHTML = '<meta name="app-actor" content="preview-user"><meta name="app-role" content="Admin"><meta name="app-build" content="build-123">';
    renderApp();
    expect(screen.getByRole("heading", { name: "React 前端工程基础" })).toBeInTheDocument();
    expect(screen.getByText("开发预览", { selector: "span" })).toBeInTheDocument();
    expect(screen.getByText("计划结果页仅调用现有 GET 查询接口")).toBeInTheDocument();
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
});
