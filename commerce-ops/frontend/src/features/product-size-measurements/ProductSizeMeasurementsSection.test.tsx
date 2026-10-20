import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProductSizeMeasurementsSection } from "./ProductSizeMeasurementsSection";
import { parsePendingSizeMeasurementIntent, parseSizeMeasurements, rebaseMeasurementRecords, serializePendingSizeMeasurementIntent, type MeasurementRecord } from "./sizeMeasurementSchema";

const skuOptions = [{ internal_sku: "sku-active", style_name: "Modelo", variant_key: "M", dimensions: "size=M", active: true },
  { internal_sku: "sku-archived", style_name: "Modelo", variant_key: "S", dimensions: "size=S", active: false }];
const record: MeasurementRecord = { record_key: "record-1", sku_refs: ["sku-active"], size_label: "M", measurement_type: "garment",
  values: [{ dimension: "bust", label_es: "Pecho", unit: "cm", minimum: "88", maximum: "92", legacy_value_field: "keep" }],
  source: { channel: "mercado_libre", grid_id: "grid-1", row_id: "row-1", original_size_label: "M", imported_at: "2026-01-01T00:00:00Z", future_source: "keep" }, future_record_field: { keep: true } };
function response(records: MeasurementRecord[] = [record], revision = "rev-1") {
  return new Response(JSON.stringify({ data: { revision_id: revision, records, sku_options: skuOptions, future_response: true } }), { status: 200, headers: { "Content-Type": "application/json" } });
}
function setupMeta(role = "editor", actor = "editor-1") {
  document.head.innerHTML = `<meta name="app-actor" content="${actor}"><meta name="app-role" content="${role}">`;
}
function fetchMock(handler: (url: string, init: RequestInit) => Promise<Response> | Response) {
  const mock = vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => handler(String(input), init));
  vi.stubGlobal("fetch", mock);
  return mock;
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.head.innerHTML = ""; window.sessionStorage.clear(); });

describe("ProductSizeMeasurementsSection", () => {
  it("preserves source and unknown record/value DTO fields through the confirmed POST", async () => {
    setupMeta();
    let body: Record<string, unknown> | undefined;
    fetchMock((url, init) => {
      if (init.method === "POST") { body = JSON.parse(String(init.body)); return response([record], "rev-2"); }
      if (url.includes("size-measurements")) return response();
      throw new Error(url);
    });
    const onRevisionChange = vi.fn();
    render(<ProductSizeMeasurementsSection productKey="product-1" onRevisionChange={onRevisionChange} />);
    await screen.findByText(/已读取 1 条记录/);
    expect(screen.getByText(/future_source: keep/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "修正测量" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await waitFor(() => expect(body).toBeDefined());
    expect(body).toMatchObject({ expected_revision_id: "rev-1", change_reason: "修正测量", records: [{
      source: { future_source: "keep" }, future_record_field: { keep: true },
      values: [{ legacy_value_field: "keep" }],
    }] });
    await waitFor(() => expect(onRevisionChange).toHaveBeenCalledWith("rev-2"));
  });

  it("restores an UNKNOWN request after remount and retries the exact body with the same idempotency key", async () => {
    setupMeta();
    const writes: Array<{ body: string; key: string | null }> = [];
    const persistedBeforePost: boolean[] = [];
    fetchMock((url, init) => {
      if (url.includes("size-measurements") && init.method === "POST") {
        persistedBeforePost.push(window.sessionStorage.length === 1);
        writes.push({ body: String(init.body), key: new Headers(init.headers).get("Idempotency-Key") });
        if (writes.length === 1) return Promise.reject(new TypeError("network"));
        return response([record], "rev-2");
      }
      return response();
    });
    const view = render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "再次核对" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await screen.findByText(/保存结果未知/);
    expect(window.sessionStorage.length).toBe(1);
    view.unmount();
    render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/原请求已恢复/);
    const retry = screen.getByRole("button", { name: "重试同一保存请求" });
    expect(retry).toBeEnabled();
    fireEvent.click(retry);
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1]).toEqual(writes[0]);
    expect(persistedBeforePost).toEqual([true, true]);
    await waitFor(() => expect(window.sessionStorage.length).toBe(0));
  });

  it("keeps local edits after a CAS conflict and rebases them over a refreshed revision", async () => {
    setupMeta();
    let reads = 0;
    fetchMock((url, init) => {
      if (!url.includes("size-measurements")) throw new Error(url);
      if (init.method === "POST") return new Response(JSON.stringify({ error: { code: "invalid_state", details: { reason: "revision_conflict" } } }),
        { status: 409, headers: { "Content-Type": "application/json" } });
      reads++;
      return response(reads === 1 ? [record] : [{ ...record, future_remote_field: "preserved" }], reads === 1 ? "rev-1" : "rev-2");
    });
    render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    fireEvent.change(screen.getByLabelText("尺码名称"), { target: { value: "M 本地修改" } });
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "修正尺码" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await screen.findByText("当前数据状态已变化，请刷新后核对。");
    expect(window.sessionStorage.length).toBe(0);
    expect(screen.getByLabelText("尺码名称")).toHaveValue("M 本地修改");
    fireEvent.click(screen.getByRole("button", { name: "获取最新版本" }));
    await screen.findByText(/已获取最新版本并保留输入/);
    expect(screen.getByLabelText("尺码名称")).toHaveValue("M 本地修改");
    expect(screen.getByText(/以商品版本 rev-2 为基准/)).toBeInTheDocument();
  });

  it("drops a late read response after actor context changes", async () => {
    setupMeta("editor");
    let resolve!: (value: Response) => void;
    const pending = new Promise<Response>((done) => { resolve = done; });
    fetchMock(() => pending);
    render(<ProductSizeMeasurementsSection productKey="product-1" />);
    document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')!.content = "editor-2";
    resolve(response());
    await screen.findByText("操作账号已变化，请重新读取。");
    expect(screen.queryByLabelText("尺码名称")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "添加尺码记录" })).not.toBeInTheDocument();
  });

  it.each([["viewer", "viewer-1"], ["editor", ""]])("keeps role %s read-only when actor context is absent or viewer", async (role, actor) => {
    setupMeta(role, actor);
    const mock = fetchMock(() => response());
    render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    expect(screen.queryByRole("button", { name: "添加尺码记录" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("修改理由")).not.toBeInTheDocument();
    expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it.each(["admin", "publisher", "editor"])("allows existing product-write role %s using only preview meta", async (role) => {
    setupMeta(role);
    fetchMock(() => response());
    render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    expect(screen.getByRole("button", { name: "添加尺码记录" })).toBeInTheDocument();
    expect(screen.getByLabelText("修改理由")).toBeInTheDocument();
  });

  it("does not let a late submit response replace the next product context", async () => {
    setupMeta();
    const oldWrite = deferred<Response>();
    const nextRecord = { ...record, record_key: "record-next", size_label: "L" };
    const mock = fetchMock((url, init) => {
      if (init.method === "POST") return oldWrite.promise;
      return response(url.includes("product-next") ? [nextRecord] : [record], url.includes("product-next") ? "rev-next" : "rev-1");
    });
    const view = render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "旧商品修改" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await waitFor(() => expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    view.rerender(<ProductSizeMeasurementsSection productKey="product-next" />);
    await screen.findByText(/以商品版本 rev-next 为基准/);
    oldWrite.resolve(response([record], "rev-late"));
    await waitFor(() => expect(screen.getByLabelText("尺码名称")).toHaveValue("L"));
    expect(screen.getByText(/以商品版本 rev-next 为基准/)).toBeInTheDocument();
  });

  it("does not let a late submit response change the new actor session", async () => {
    setupMeta();
    const oldWrite = deferred<Response>();
    let reads = 0;
    const mock = fetchMock((_url, init) => {
      if (init.method === "POST") return oldWrite.promise;
      reads++;
      return response([record], reads === 1 ? "rev-1" : "rev-actor");
    });
    const view = render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "旧账号修改" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await waitFor(() => expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')!.content = "editor-2";
    view.rerender(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/以商品版本 rev-actor 为基准/);
    oldWrite.resolve(response([record], "rev-late-actor"));
    await waitFor(() => expect(screen.getByText(/以商品版本 rev-actor 为基准/)).toBeInTheDocument());
    expect(screen.getByLabelText("尺码名称")).toHaveValue("M");
  });

  it("rejects malformed official DTOs and rebases local input without discarding it", () => {
    expect(parseSizeMeasurements({ data: { revision_id: "r", records: [{ ...record, values: [{ ...record.values[0], minimum: "-1" }] }], sku_options: [] } })).toBeNull();
    const outcome = rebaseMeasurementRecords([record], [{ ...record, size_label: "M edit" }], [{ ...record, size_label: "M other" }]);
    expect(outcome.conflicts).toBe(1);
    expect(outcome.records[0]?.size_label).toBe("M edit");
  });

  it("restores a pending intent only when its strict actor, product, and body match", () => {
    const intent = { productKey: "product-1", actor: "editor-1", key: "idempotency-1", body: {
      expected_revision_id: "rev-1", records: [record], change_reason: "重试同一请求",
    } };
    const serialized = serializePendingSizeMeasurementIntent(intent);
    expect(parsePendingSizeMeasurementIntent(serialized, "product-1", "editor-1")?.key).toBe("idempotency-1");
    expect(parsePendingSizeMeasurementIntent(serialized, "product-2", "editor-1")).toBeNull();
    expect(parsePendingSizeMeasurementIntent(serialized, "product-1", "editor-2")).toBeNull();
    const corrupted = JSON.parse(serialized) as Record<string, unknown>;
    (corrupted.body as Record<string, unknown>).expected_revision_id = "";
    expect(parsePendingSizeMeasurementIntent(JSON.stringify(corrupted), "product-1", "editor-1")).toBeNull();
  });

  it("does not send when session intent persistence fails", async () => {
    setupMeta();
    const storageWrite = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("storage unavailable"); });
    const mock = fetchMock(() => response());
    render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "保存说明" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await screen.findByText(/无法安全保存待处理请求，本次未发送/);
    expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    expect(storageWrite).toHaveBeenCalled();
  });

  it("keeps archived references readonly and allows copying without changing the historic record", async () => {
    setupMeta();
    const historic = { ...record, sku_refs: ["sku-archived"] };
    fetchMock(() => response([historic]));
    render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    expect(screen.getByLabelText("尺码名称")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "复制为新活动 SKU 记录" }));
    await waitFor(() => expect(screen.getAllByLabelText("尺码名称")).toHaveLength(2));
    expect(screen.getAllByLabelText("尺码名称")[0]).toBeDisabled();
    expect(screen.getAllByLabelText("尺码名称")[1]).toBeEnabled();
  });
});
