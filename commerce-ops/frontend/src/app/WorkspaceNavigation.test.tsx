import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import { WorkspaceHome } from "./WorkspaceHome";
import { readWorkspaceCapabilities, WorkspaceNavigation } from "./WorkspaceNavigation";

function setIdentity(role: string, actor = "fixture-operator") {
  document.head.innerHTML = `<meta name="app-role" content="${role}"><meta name="app-actor" content="${actor}">`;
}

function RouteProbe() {
  const location = useLocation();
  return <output data-testid="route">{location.pathname}</output>;
}

afterEach(() => { document.head.innerHTML = ""; });

describe("WorkspaceNavigation", () => {
  it("uses Router links with basename and marks the current module", () => {
    setIdentity("editor");
    render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/channel/size-grids"]}>
      <WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: false, promotions: false, ads: false }} />
      <RouteProbe />
    </MemoryRouter>);

    const sizeGrids = screen.getByRole("link", { name: "尺码表" });
    expect(sizeGrids).toHaveAttribute("href", "/preview/react/channel/size-grids");
    expect(sizeGrids).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("navigation", { name: "主导航" }).querySelectorAll("a")).toHaveLength(3);
    fireEvent.click(screen.getByRole("link", { name: "商品库" }));
    expect(screen.getByTestId("route")).toHaveTextContent("/products");
  });

  it("shows channel tools only inside channel routes and keeps the channel parent active", () => {
    setIdentity("editor");
    const { unmount } = render(<MemoryRouter initialEntries={["/products"]}>
      <WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: false, promotions: false, ads: false }} />
    </MemoryRouter>);
    expect(screen.queryByRole("navigation", { name: "渠道工具" })).not.toBeInTheDocument();
    unmount();
    render(<MemoryRouter initialEntries={["/channel/content"]}>
      <WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: false, promotions: false, ads: false }} />
    </MemoryRouter>);
    expect(screen.getByRole("navigation", { name: "主导航" }).querySelector("a[href='/channel']")).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "已发布文案" })).toHaveAttribute("aria-current", "page");
  });

  it("highlights nested intake sessions and new size-grid routes", () => {
    setIdentity("editor");
    const { unmount } = render(<MemoryRouter initialEntries={["/intake/session-123"]}>
      <WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: false, promotions: false, ads: false }} />
    </MemoryRouter>);
    expect(screen.getByRole("link", { name: "商品入库" })).toHaveAttribute("aria-current", "page");
    unmount();
    render(<MemoryRouter initialEntries={["/channel/size-grids/new"]}>
      <WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: false, promotions: false, ads: false }} />
    </MemoryRouter>);
    expect(screen.getByRole("link", { name: "尺码表" })).toHaveAttribute("aria-current", "page");
  });

  it.each([
    ["/channel/accounts/a", "账号"],
    ["/channel/size-grids/new", "尺码表"],
    ["/channel/content", "已发布文案"],
  ])("marks only one channel tool active on %s", (path, label) => {
    setIdentity("editor");
    render(<MemoryRouter initialEntries={[path]}><WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: true, promotions: true, ads: true }} /></MemoryRouter>);
    const tools = screen.getByRole("navigation", { name: "渠道工具" });
    expect(tools.querySelectorAll('[aria-current="page"]')).toHaveLength(1);
    expect(within(tools).getByRole("link", { name: label })).toHaveAttribute("aria-current", "page");
  });

  it("applies legacy sales role filtering and explicit service capabilities", () => {
    setIdentity("viewer");
    const { rerender } = render(<MemoryRouter initialEntries={["/channel"]}>
      <WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: true, promotions: true, ads: true }} />
    </MemoryRouter>);
    expect(screen.queryByRole("link", { name: "销售" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "活动" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "广告" })).toBeInTheDocument();

    setIdentity("editor");
    rerender(<MemoryRouter initialEntries={["/channel"]}>
      <WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: false, promotions: false, ads: false }} />
    </MemoryRouter>);
    expect(screen.queryByRole("link", { name: "销售" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "活动" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "广告" })).not.toBeInTheDocument();
  });

  it("fails closed when the injected role is absent or unknown", () => {
    setIdentity("");
    const { rerender } = render(<MemoryRouter><WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: true, promotions: true, ads: true }} /></MemoryRouter>);
    expect(screen.getByRole("status")).toHaveTextContent("业务入口已隐藏");
    expect(screen.queryByRole("link", { name: "商品库" })).not.toBeInTheDocument();

    setIdentity("unexpected-role");
    rerender(<MemoryRouter><WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: true, promotions: true, ads: true }} /></MemoryRouter>);
    expect(screen.queryByRole("link", { name: "渠道" })).not.toBeInTheDocument();
  });

  it("reads only explicit server capability markers and defaults missing flags to false", () => {
    setIdentity("editor");
    document.head.insertAdjacentHTML("beforeend", '<meta name="app-sales-enabled" content="1"><meta name="app-promotions-enabled" content="0"><meta name="app-catalog-enabled" content="1"><meta name="app-intake-enabled" content="0"><meta name="app-channel-enabled" content="1">');
    expect(readWorkspaceCapabilities()).toEqual({ catalog: true, intake: false, channel: true, sales: true, promotions: false, ads: false, finance: false, market: false });
  });

  it("does not expose a publication shortcut without product context", () => {
    setIdentity("editor");
    render(<MemoryRouter initialEntries={["/channel"]}>
      <WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: false, promotions: false, ads: false }} />
    </MemoryRouter>);
    expect(within(screen.getByRole("navigation", { name: "主导航" })).getByRole("link", { name: "渠道" })).toHaveAttribute("href", "/channel");
    expect(screen.queryByRole("link", { name: "发布计划" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /plans\/new/ })).not.toBeInTheDocument();
  });

  it("fails closed if the role exists but the actor is missing", () => {
    setIdentity("editor", "");
    render(<MemoryRouter><WorkspaceNavigation capabilities={{ catalog: true, intake: true, channel: true, sales: true, promotions: true, ads: true }} /></MemoryRouter>);
    expect(screen.getByRole("status")).toHaveTextContent("身份未确认");
    expect(screen.queryByRole("link", { name: "商品库" })).not.toBeInTheDocument();
  });
});

describe("WorkspaceHome", () => {
  it("makes the catalog the primary destination and lists only enabled modules", () => {
    setIdentity("publisher");
    render(<MemoryRouter basename="/preview/react" initialEntries={["/preview/react/"]}>
      <WorkspaceHome capabilities={{ catalog: true, intake: true, channel: true, sales: true, promotions: false, ads: true }} />
    </MemoryRouter>);

    expect(screen.getByRole("heading", { name: "商品运营工作台" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "工作入口" }).querySelectorAll("a")).toHaveLength(5);
    expect(within(screen.getByRole("navigation", { name: "工作入口" })).getByRole("link", { name: "商品库" })).toHaveAttribute("href", "/preview/react/products");
    expect(within(screen.getByRole("navigation", { name: "工作入口" })).getByRole("link", { name: "渠道" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /打开商品库/ })).not.toBeInTheDocument();
    expect(screen.queryByText("↗")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /发布计划/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /销售/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /广告/ })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /活动/ })).not.toBeInTheDocument();
  });

  it("keeps the business directory unavailable for an unrecognized identity", () => {
    setIdentity("unknown");
    render(<MemoryRouter><WorkspaceHome capabilities={{ catalog: true, intake: true, channel: true, sales: true, promotions: true, ads: true }} /></MemoryRouter>);
    expect(screen.getByRole("alert")).toHaveTextContent("无法确认当前身份");
    expect(screen.queryByRole("link", { name: /打开商品库/ })).not.toBeInTheDocument();
  });

  it("explains an unassembled catalog while keeping other enabled modules available", () => {
    setIdentity("editor");
    document.head.insertAdjacentHTML("beforeend", '<meta name="app-catalog-enabled" content="0"><meta name="app-intake-enabled" content="1"><meta name="app-channel-enabled" content="1">');
    render(<MemoryRouter><WorkspaceHome /></MemoryRouter>);
    expect(screen.getByRole("status")).toHaveTextContent("商品目录尚未装配");
    expect(screen.queryByRole("link", { name: /打开商品库/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /商品入库/ })).toBeInTheDocument();
    expect(within(screen.getByRole("navigation", { name: "工作入口" })).getByRole("link", { name: "渠道" })).toBeInTheDocument();
  });
});

describe("finance navigation", () => {
  it("shows finance only when enabled and hides it from viewers", () => {
    setIdentity("admin");
    render(<MemoryRouter initialEntries={["/finance"]}><WorkspaceNavigation capabilities={{ catalog: false, intake: false, channel: false, sales: false, promotions: false, ads: false, finance: true }} /></MemoryRouter>);
    expect(screen.getByRole("link", { name: "财务" })).toHaveAttribute("aria-current", "page");
  });
  it("does not show finance to viewers", () => {
    setIdentity("viewer");
    render(<MemoryRouter><WorkspaceNavigation capabilities={{ catalog: false, intake: false, channel: false, sales: false, promotions: false, ads: false, finance: true }} /></MemoryRouter>);
    expect(screen.queryByRole("link", { name: "财务" })).not.toBeInTheDocument();
  });
});

describe("应用授权", () => {
  it.each(["admin", "viewer", "editor", "publisher"])("仅装配完成的管理员显示入口：%s", role => {
    setIdentity(role);
    document.head.insertAdjacentHTML("beforeend", '<meta name="app-grants-enabled" content="1">');
    render(<MemoryRouter><WorkspaceNavigation /></MemoryRouter>);
    const link = screen.queryByRole("link", { name: "应用授权" });
    if (role === "admin") expect(link).toHaveAttribute("href", "/settings/authorizations");
    else expect(link).toBeNull();
  });
});
