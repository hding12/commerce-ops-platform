import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it } from "vitest";
import { App } from "../../app/App";
import ApiUsagePage from "./ApiUsagePage";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { vi } from "vitest";
const data = {
  shops: ["test"],
  sources: ["网页"],
  rangeLabel: "今天",
  lost: 0,
  sent: 1,
  count: 1,
  cached: 0,
  issueCount: 0,
  retries: 0,
  limited: 0,
  ranked: [["市场趋势", 1]],
  periods: [{ label: "01:00", n: 1, hits: 0 }],
  matched: 0,
  rows: [],
};
afterEach(() => {
  vi.unstubAllGlobals();
});
function page() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ data }))),
  );
  return new QueryClient();
}

afterEach(() =>
  document.head
    .querySelectorAll("meta[data-usage-test]")
    .forEach((m) => m.remove()),
);

it.each(["viewer", "publisher", "editor", ""])(
  "隐藏非管理员的入口并拒绝直接访问 %s",
  (role) => {
    document.head.insertAdjacentHTML(
      "beforeend",
      '<meta data-usage-test name="app-actor" content="fixture"><meta data-usage-test name="app-role" content="' +
        role +
        '">',
    );
    render(
      <MemoryRouter initialEntries={["/settings/api-usage"]}>
        <App />
      </MemoryRouter>,
    );
    expect(screen.getByText("页面不存在")).toBeVisible();
    expect(screen.queryByText("系统管理")).toBeNull();
    expect(screen.queryByText("API 用量")).toBeNull();
  },
);

it("管理员可直接进入系统管理下的用量页", async () => {
  document.head.insertAdjacentHTML(
    "beforeend",
    '<meta data-usage-test name="app-actor" content="fixture"><meta data-usage-test name="app-role" content="admin">',
  );
  render(
    <QueryClientProvider client={page()}>
      <MemoryRouter initialEntries={["/settings/api-usage"]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.getByRole("link", { name: "系统管理" })).toHaveAttribute(
    "href",
    "/settings/api-usage",
  );
  expect(
    await screen.findByRole("heading", { name: "API 用量" }),
  ).toBeVisible();
});

it("查询后台并将排行和搜索传给服务端", async () => {
  render(
    <QueryClientProvider client={page()}>
      <ApiUsagePage />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByText("市场趋势"));
  expect(await screen.findByText("模块 · 市场趋势 ×")).toBeVisible();
  fireEvent.change(screen.getByRole("searchbox"), {
    target: { value: "orders" },
  });
  await vi.waitFor(() => {
    const params = new URL(String(vi.mocked(fetch).mock.calls.at(-1)?.[0]))
      .searchParams;
    expect(params.get("q")).toBe("orders");
    expect(params.get("group")).toBe("市场趋势");
  });
});
it("接口错误不显示虚假零用量", async () => {
  const client = page();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("{}", { status: 403 })),
  );
  render(
    <QueryClientProvider client={client}>
      <ApiUsagePage />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("alert")).toHaveTextContent("暂时无法读取");
  expect(screen.queryByText("实际发送")).toBeNull();
});
