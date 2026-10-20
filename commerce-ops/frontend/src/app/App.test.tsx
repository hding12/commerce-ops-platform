import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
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
  it("labels itself as a preview and discloses that it has no business API", () => {
    renderApp();
    expect(screen.getByRole("heading", { name: "React 前端工程基础" })).toBeInTheDocument();
    expect(screen.getByText("开发预览", { selector: "span" })).toBeInTheDocument();
    expect(screen.getByText("尚未接入，本页面不会发出业务请求")).toBeInTheDocument();
    expect(screen.getAllByText("开发环境未提供")).toHaveLength(2);
  });

  it("does not turn an unknown route into a pretend business page", () => {
    renderApp("/products");
    expect(screen.getByRole("heading", { name: "开发预览路由不存在" })).toBeInTheDocument();
  });
});
