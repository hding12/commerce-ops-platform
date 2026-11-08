import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SizeGridsPage } from "./SizeGridsPage";

const account = { channel_account_key: "ml-fixture", channel: "mercado_libre", display_name: "合成店铺" };
const category = "MLC-FIXTURE_SHORTS";
const schema = (gender: string) => ({ data: { category_id: category, domain_id: "MLC-FIXTURE_SHORTS", site_id: "MLC", enabled: true, required: true, supported: true,
  unsupported_reason: gender ? null : "template_selection_required", missing_template_attribute_ids: gender ? [] : ["GENDER"],
  template_attributes: [{ id: "GENDER", name: "Género", value_type: "list", required: true, read_only: false, multivalued: false, values: [{ id: "fixture-female", name: "Mujer" }] }],
  filter_fields: [], row_fields: gender ? [
    { id: "SIZE", name: "Talla", value_type: "string", required: true },
    { id: "WAIST_FROM", name: "腰围下限", value_type: "number_unit", units: ["cm"], required: true, supported_measure_types: ["BODY_MEASURE"] },
    { id: "WAIST_TO", name: "腰围上限", value_type: "number_unit", units: ["cm"], required: true, supported_measure_types: ["BODY_MEASURE"] },
  ] : [], validation_errors: [], supported_measure_types: gender ? ["BODY_MEASURE"] : [] } });
const json = (value: unknown) => new Response(JSON.stringify(value), { status: 200, headers: { "content-type": "application/json" } });
const setupMeta = (role: string) => { document.head.innerHTML = `<meta name="app-role" content="${role}"><meta name="app-actor" content="fixture-actor"><meta name="csrf-token" content="fixture">`; };
function LocationProbe() {
  const location = useLocation(); const navigate = useNavigate();
  return <><output data-testid="route-url">{location.pathname}{location.search}</output>
    <button type="button" onClick={() => navigate(-1)}>路由后退</button><button type="button" onClick={() => navigate(1)}>路由前进</button></>;
}
const renderPage = (initialEntry: string) => render(<MemoryRouter initialEntries={[initialEntry]}><Routes>
  <Route path="/channel/size-grids/*" element={<SizeGridsPage />} />
</Routes><LocationProbe /></MemoryRouter>);

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); sessionStorage.clear(); document.head.innerHTML = ""; });

describe("SizeGridsPage", () => {
  it("restores a grid detail from its URL and keeps browser back/forward in sync", async () => {
    setupMeta("viewer");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input));
      if (url.pathname === "/api/v1/channel/overview") return json({ data: { accounts: [account] } });
      if (url.pathname === "/api/v1/products/catalog") return json({ data: { items: [] } });
      if (url.pathname.endsWith("/search")) return json({ data: { grids: [{ grid_id: "123456", name: "Tabla" }] } });
      if (url.pathname.endsWith("/managed")) return json({ data: { items: [] } });
      if (url.pathname.endsWith("/grids/123456")) return json({ data: { grid: { grid_id: "123456", name: "Tabla", type: "STANDARD", rows: [], related_products_visible: false } } });
      if (url.pathname.endsWith("/schema")) return json(schema("fixture-female"));
      throw new Error(`Unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage(`/channel/size-grids?channel_account_key=${account.channel_account_key}&category_id=${category}`);
    await screen.findByText("远端查询结果");
    fireEvent.click(await screen.findByRole("button", { name: "查看详情" }));
    await screen.findByText("本平台已知关联");
    expect(screen.getByTestId("route-url")).toHaveTextContent("view=detail");
    expect(screen.getByTestId("route-url")).toHaveTextContent("grid_id=123456");
    fireEvent.click(screen.getByRole("button", { name: "路由后退" }));
    expect(await screen.findByText("远端查询结果")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "路由前进" }));
    expect(await screen.findByText("本平台已知关联")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => new URL(String(input)).pathname.endsWith("/grids/123456"))).toBe(true);
    fireEvent.click(screen.getAllByRole("button", { name: "返回查询列表" })[0]!);
    await screen.findByText("远端查询结果");
    expect(screen.getByTestId("route-url")).not.toHaveTextContent("view=detail");
    expect(screen.getByTestId("route-url")).not.toHaveTextContent("grid_id=");
    expect(screen.getByTestId("route-url")).not.toHaveTextContent("template_attributes=");
  });

  it("loads the official schema for real detail DTOs, labels known fields, and preserves unknown IDs", async () => {
    setupMeta("viewer");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input));
      if (url.pathname === "/api/v1/channel/overview") return json({ data: { accounts: [account] } });
      if (url.pathname === "/api/v1/products/catalog") return json({ data: { items: [] } });
      if (url.pathname.endsWith("/managed")) return json({ data: { items: [] } });
      if (url.pathname.endsWith("/grids/123456")) return json({ data: { grid: {
        grid_id: "123456", name: "Tabla", type: "STANDARD", measure_type: "BODY_MEASURE",
        template_attributes: { GENDER: "fixture-female" },
        rows: [{ row_id: "row-synthetic-1", SIZE: "S", measurements: { WAIST_FROM: { number: 68, unit: "cm" }, WAIST_TO: { number: 74, unit: "cm" }, FUTURE_FIELD: "保留值" } }],
        related_products_visible: false,
      } } });
      if (url.pathname.endsWith("/schema")) return json(schema("fixture-female"));
      throw new Error(`Unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage(`/channel/size-grids?channel_account_key=${account.channel_account_key}&category_id=${category}&view=detail&grid_id=123456`);
    expect(await screen.findByText("本平台已知关联")).toBeInTheDocument();
    expect(await screen.findByRole("columnheader", { name: /腰围下限/ })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: /腰围上限/ })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: /FUTURE_FIELD/ })).toBeInTheDocument();
    expect(screen.getByText("保留值")).toBeInTheDocument();
    const schemaCall = fetchMock.mock.calls.find(([input]) => new URL(String(input)).pathname.endsWith("/schema"));
    expect(schemaCall).toBeDefined();
    const schemaUrl = new URL(String(schemaCall?.[0]));
    expect(schemaUrl.searchParams.get("channel_account_key")).toBe(account.channel_account_key);
    expect(schemaUrl.searchParams.get("category_id")).toBe(category);
    expect(JSON.parse(schemaUrl.searchParams.get("template_attributes") ?? "{}")).toEqual({ GENDER: "fixture-female" });
    expect(screen.getAllByRole("button", { name: "返回查询列表" })).toHaveLength(1);
    expect(screen.getByLabelText("尺码表数据，可横向滚动")).toHaveAttribute("tabindex", "0");
  });

  it("restores a deep-linked grid detail after a fresh mount", async () => {
    setupMeta("viewer");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input));
      if (url.pathname === "/api/v1/channel/overview") return json({ data: { accounts: [account] } });
      if (url.pathname === "/api/v1/products/catalog") return json({ data: { items: [] } });
      if (url.pathname.endsWith("/managed")) return json({ data: { items: [] } });
      if (url.pathname.endsWith("/grids/123456")) return json({ data: { grid: { grid_id: "123456", name: "Tabla de enlace", type: "STANDARD", rows: [], related_products_visible: false } } });
      if (url.pathname.endsWith("/schema")) return json(schema("fixture-female"));
      throw new Error(`Unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage(`/channel/size-grids?channel_account_key=${account.channel_account_key}&category_id=${category}&view=detail&grid_id=123456`);
    expect(await screen.findByRole("heading", { name: "Tabla de enlace" })).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => new URL(String(input)).pathname.endsWith("/grids/123456"))).toBe(true);
  });

  it("labels a restored created-grid result with the official schema and keeps unknown IDs visible", async () => {
    setupMeta("publisher");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input));
      if (url.pathname === "/api/v1/channel/overview") return json({ data: { accounts: [account] } });
      if (url.pathname === "/api/v1/products/catalog") return json({ data: { items: [] } });
      if (url.pathname.endsWith("/operations/operation-1")) return json({ data: { operation: {
        id: "operation-1", kind: "create", status: "succeeded", version: 1,
        grid: { grid_id: "123456", name: "Tabla", template_attributes: { GENDER: "fixture-female" }, rows: [
          { row_id: "row-synthetic-1", SIZE: "S", measurements: { WAIST_FROM: { number: 68, unit: "cm" }, FUTURE_FIELD: "retained" } },
        ] },
      } } });
      if (url.pathname.endsWith("/schema")) return json(schema("fixture-female"));
      throw new Error(`Unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage(`/channel/size-grids/new?channel_account_key=${account.channel_account_key}&category_id=${category}&operation_id=operation-1`);
    expect(await screen.findByRole("heading", { name: "尺码表创建结果" })).toBeInTheDocument();
    expect(await screen.findByRole("columnheader", { name: /腰围下限/ })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: /FUTURE_FIELD/ })).toBeInTheDocument();
    expect(screen.getByText("68 cm")).toBeInTheDocument();
    const schemaCall = fetchMock.mock.calls.find(([input]) => new URL(String(input)).pathname.endsWith("/schema"));
    expect(schemaCall).toBeDefined();
    expect(JSON.parse(new URL(String(schemaCall?.[0])).searchParams.get("template_attributes") ?? "{}")).toEqual({ GENDER: "fixture-female" });
  });

  it("labels a copied grid as unsaved until the first server draft write", async () => {
    setupMeta("editor");
    const methods: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      methods.push(init.method ?? "GET");
      const url = new URL(String(input));
      if (url.pathname === "/api/v1/channel/overview") return json({ data: { accounts: [account] } });
      if (url.pathname === "/api/v1/products/catalog") return json({ data: { items: [] } });
      if (url.pathname.endsWith("/search")) return json({ data: { grids: [{ grid_id: "123456", name: "Tabla", filters: { GENDER: [{ id: "fixture-female" }] } }] } });
      if (url.pathname.endsWith("/managed")) return json({ data: { items: [] } });
      if (url.pathname.endsWith("/grids/123456")) return json({ data: { grid: { grid_id: "123456", name: "Tabla", type: "STANDARD", filters: { GENDER: [{ id: "fixture-female" }] }, rows: [{ SIZE: "S" }], related_products_visible: false } } });
      if (url.pathname.endsWith("/schema")) return json(schema("fixture-female"));
      throw new Error(`Unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage(`/channel/size-grids?channel_account_key=${account.channel_account_key}&category_id=${category}`);
    await screen.findByText("远端查询结果");
    fireEvent.click(await screen.findByRole("button", { name: "查看详情" }));
    fireEvent.click(await screen.findByRole("button", { name: "复制为新表" }));
    await screen.findByRole("heading", { name: /模板条件与测量方式/ });
    expect(screen.getByText(/副本尚未保存/)).toHaveTextContent("刷新或离开会丢失");
    expect(methods.every((method) => method === "GET")).toBe(true);
  });

  it("restores read-only management from URL and never exposes write actions to Viewer", async () => {
    setupMeta("viewer");
    const methods: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      methods.push(init.method ?? "GET");
      const url = new URL(String(input));
      if (url.pathname === "/api/v1/channel/overview") return json({ data: { accounts: [account] } });
      if (url.pathname === "/api/v1/products/catalog") return json({ data: { items: [] } });
      if (url.pathname.endsWith("/search")) return json({ data: { grids: [{ grid_id: "123456", name: "Tabla" }] } });
      if (url.pathname.endsWith("/managed")) return json({ data: { items: [] } });
      if (url.pathname.endsWith("/grids/123456")) return json({ data: { grid: { grid_id: "123456", name: "Tabla", type: "STANDARD", rows: [], related_products_visible: false } } });
      if (url.pathname.endsWith("/schema")) return json(schema("fixture-female"));
      throw new Error(`Unexpected request ${url.pathname}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage(`/channel/size-grids?channel_account_key=${account.channel_account_key}&category_id=${category}`);
    await screen.findByText("远端查询结果");
    await screen.findByText("Tabla");
    expect(screen.queryByRole("button", { name: "新建尺码表" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "查看详情" }));
    await screen.findByText("本平台已知关联");
    expect(screen.getByText(/当前未提供本平台关联信息/)).toBeInTheDocument();
    expect(methods.every((method) => method === "GET")).toBe(true);
  });

  it("uses the official schema and exact draft/preview DTOs before allowing publish", async () => {
    setupMeta("publisher");
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = new URL(String(input));
      if (url.pathname === "/api/v1/channel/overview") return json({ data: { accounts: [account] } });
      if (url.pathname === "/api/v1/products/catalog") return json({ data: { items: [] } });
      if (url.pathname.endsWith("/search")) return json({ data: { grids: [] } });
      if (url.pathname.endsWith("/managed")) return json({ data: { items: [] } });
      if (url.pathname.endsWith("/schema")) {
        const template = url.searchParams.get("template_attributes") ?? "{}";
        return json(schema(JSON.parse(template).GENDER === "fixture-female" ? "fixture-female" : ""));
      }
      if (url.pathname.endsWith("/drafts") && init.method === "POST") {
        expect(JSON.parse(String(init.body))).toEqual({ channel_account_key: account.channel_account_key, category_id: category, name: "Synthetic grid",
          template_attributes: { GENDER: "fixture-female" }, rows: [{ SIZE: "" }], measure_type: "BODY_MEASURE" });
        return json({ data: { draft: { id: "draft-1", version: 1, name: "Synthetic grid", rows: [{ SIZE: "" }], template_attributes: { GENDER: "fixture-female" },
          channel_account_key: account.channel_account_key, category_id: category, measure_type: "BODY_MEASURE" } } });
      }
      if (url.pathname.endsWith("/drafts/draft-1") && init.method === "PATCH") {
        expect(JSON.parse(String(init.body))).toMatchObject({ expected_version: 1, name: "Synthetic grid", template_attributes: { GENDER: "fixture-female" }, rows: [{ SIZE: "" }], measure_type: "BODY_MEASURE" });
        return json({ data: { draft: { id: "draft-1", version: 2, name: "Synthetic grid", rows: [{ SIZE: "" }], template_attributes: { GENDER: "fixture-female" },
          channel_account_key: account.channel_account_key, category_id: category, measure_type: "BODY_MEASURE" } } });
      }
      if (url.pathname.endsWith("/drafts/draft-1/preview") && init.method === "POST") {
        expect(JSON.parse(String(init.body))).toEqual({ expected_version: 2 });
        return json({ data: { draft: { id: "draft-1", version: 3, name: "Synthetic grid", rows: [{ SIZE: "" }], template_attributes: { GENDER: "fixture-female" },
          channel_account_key: account.channel_account_key, category_id: category, measure_type: "BODY_MEASURE" }, preview: { valid: true, preview_id: "preview-1", errors: [], warnings: [] } } });
      }
      if (url.pathname.endsWith("/drafts/draft-1/publish") && init.method === "POST") {
        expect(JSON.parse(String(init.body))).toEqual({ expected_version: 3, preview_id: "preview-1" });
        throw new TypeError("synthetic connection loss after request");
      }
      if (url.pathname.endsWith("/drafts/draft-1") && (!init.method || init.method === "GET")) return json({ data: { draft: { id: "draft-1", version: 3, name: "Synthetic grid", rows: [{ SIZE: "" }],
        template_attributes: { GENDER: "fixture-female" }, channel_account_key: account.channel_account_key, category_id: category,
        measure_type: "BODY_MEASURE", latest_creation_operation: null } } });
      throw new Error(`Unexpected request ${url.pathname} ${init.method}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage(`/channel/size-grids/new?channel_account_key=${account.channel_account_key}&category_id=${category}`);
    fireEvent.click(await screen.findByRole("button", { name: "查询已有表并继续" }));
    fireEvent.click(await screen.findByRole("button", { name: "创建新表" }));
    await screen.findByRole("heading", { name: /模板条件与测量方式/ });
    fireEvent.change(screen.getByLabelText(/Género/), { target: { value: "fixture-female" } });
    fireEvent.click(screen.getByRole("button", { name: "按当前官方条件重新读取字段" }));
    await screen.findByLabelText("测量方式");
    fireEvent.change(screen.getByLabelText("尺码表名称"), { target: { value: "Synthetic grid" } });
    fireEvent.change(screen.getByLabelText("测量方式"), { target: { value: "BODY_MEASURE" } });
    fireEvent.click(screen.getByRole("button", { name: "下一步：填写行" }));
    await screen.findByRole("heading", { name: /添加尺码行/ });
    fireEvent.click(screen.getByRole("button", { name: "预览并确认" }));
    await screen.findByText("预览通过。确认后会创建官方表并读取真实行 ID。");
    expect(screen.getByRole("button", { name: "确认创建尺码表" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "确认创建尺码表" }));
    await screen.findByText(/创建结果未知/);
    expect(screen.getByRole("button", { name: "确认创建尺码表" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "只读刷新状态" }));
    await screen.findByText(/尚无可验证的操作编号/);
    expect(fetchMock.mock.calls.filter(([input, init]) => new URL(String(input)).pathname.endsWith("/drafts/draft-1/publish") && init?.method === "POST")).toHaveLength(1);
    expect(fetchMock).toHaveBeenCalledWith(expect.any(URL), expect.objectContaining({ credentials: "same-origin" }));
  });
});
