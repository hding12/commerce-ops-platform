import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProductSizeMeasurementsSection } from "./ProductSizeMeasurementsSection";
import { parsePendingSizeMeasurementIntent, parseSizeMeasurements, rebaseMeasurementRecords, resolveMeasurementConflicts,
  serializePendingSizeMeasurementIntent, type MeasurementRecord } from "./sizeMeasurementSchema";

const skuOptions = [{ internal_sku: "sku-active", style_name: "Modelo", variant_key: "M", dimensions: "size=M", active: true },
  { internal_sku: "sku-archived", style_name: "Modelo", variant_key: "S", dimensions: "size=S", active: false }];
const record: MeasurementRecord = { record_key: "record-1", sku_refs: ["sku-active"], size_label: "M", measurement_type: "garment",
  values: [{ dimension: "bust", label_es: "Pecho", unit: "cm", minimum: "88", maximum: "92", legacy_value_field: "keep" }],
  source: { channel: "mercado_libre", grid_id: "grid-1", row_id: "row-1", original_size_label: "M", imported_at: "2026-01-01T00:00:00Z", future_source: "keep" }, future_record_field: { keep: true } };
function response(records: MeasurementRecord[] = [record], revision = "rev-1", options = skuOptions) {
  return new Response(JSON.stringify({ data: { revision_id: revision, records, sku_options: options, future_response: true } }), { status: 200, headers: { "Content-Type": "application/json" } });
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
  it("reports unsaved measurement changes for the parent navigation guard", async () => {
    setupMeta(); fetchMock(() => response([record]));
    const onDirtyChange = vi.fn();
    render(<ProductSizeMeasurementsSection productKey="product-d06" onDirtyChange={onDirtyChange} />);
    await screen.findByRole("button", { name: "编辑" });
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    fireEvent.change(screen.getByLabelText("尺码名称"), { target: { value: "M actualizado" } });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    vi.spyOn(window, "confirm").mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it("shows a compact summary, then confirms discarding unsaved edits on cancel", async () => {
    setupMeta();
    fetchMock(() => response());
    render(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/已读取 1 条记录/);
    expect(screen.getAllByText("M").length).toBeGreaterThan(0);
    expect(screen.queryByLabelText("尺码名称")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    fireEvent.change(screen.getByLabelText("尺码名称"), { target: { value: "M editado" } });
    vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(screen.getByLabelText("尺码名称")).toHaveValue("M editado");
    vi.mocked(window.confirm).mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(screen.queryByLabelText("尺码名称")).not.toBeInTheDocument();
    expect(screen.getAllByText("M").length).toBeGreaterThan(0);
  });

  it("identifies active SKUs without measurements and keeps archived SKU records separate", async () => {
    setupMeta();
    const activeLarge = { internal_sku: "sku-unmeasured", style_name: "Modelo", variant_key: "L", dimensions: "size=L", active: true };
    const options = [...skuOptions, activeLarge];
    const archivedRecord: MeasurementRecord = { ...record, record_key: "record-archived", sku_refs: ["sku-archived"], size_label: "S" };
    fetchMock(() => response([record, archivedRecord], "rev-1", options));
    render(<ProductSizeMeasurementsSection productKey="product-d06" />);
    await screen.findByText(/已读取 2 条记录/);
    expect(screen.getByText("尚有 1 个活动 SKU 缺少尺码测量：sku-unmeasured · Modelo · L · size=L。")).toBeInTheDocument();
    expect(screen.getByText((_, element) => element?.textContent === "SKU：sku-archived（历史/未知）")).toBeInTheDocument();
    expect(screen.getByText("历史 SKU，只读")).toBeInTheDocument();
    expect(screen.getAllByText("88–92 cm")).toHaveLength(2);
    expect(screen.getAllByText("衣物成品尺寸")).toHaveLength(2);
  });

  it("keeps exact measurements and archived identity readable to a Viewer", async () => {
    setupMeta("viewer", "viewer-1");
    const archived = { ...record, sku_refs: ["sku-archived"], size_label: "S" };
    fetchMock(() => response([archived]));
    render(<ProductSizeMeasurementsSection productKey="product-viewer" />);
    await screen.findByText(/已读取 1 条记录/);
    expect(screen.getByText("Pecho")).toBeInTheDocument();
    expect(screen.getByText("88–92 cm")).toBeInTheDocument();
    expect(screen.getByText("衣物成品尺寸")).toBeInTheDocument();
    expect(screen.getByText((_, element) => element?.textContent === "SKU：sku-archived（历史/未知）")).toBeInTheDocument();
    expect(screen.getByText("历史 SKU，只读")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑" })).not.toBeInTheDocument();
  });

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
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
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
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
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
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    fireEvent.change(screen.getByLabelText("尺码名称"), { target: { value: "M 本地修改" } });
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "修正尺码" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await screen.findByText("当前数据状态已变化，请刷新后核对。");
    expect(window.sessionStorage.length).toBe(0);
    expect(screen.getByLabelText("尺码名称")).toHaveValue("M 本地修改");
    fireEvent.click(screen.getByRole("button", { name: "获取最新版本" }));
    await screen.findByText(/已获取最新版本/);
    expect(screen.getByLabelText("尺码名称")).toHaveValue("M 本地修改");
    expect(screen.getByText(/以商品版本 rev-2 为基准/)).toBeInTheDocument();
  });

  it("clears conflict and refresh state when a user confirms discarding the editor draft", async () => {
    setupMeta();
    fetchMock((_url, init) => init.method === "POST"
      ? new Response(JSON.stringify({ error: { code: "invalid_state", details: { reason: "revision_conflict" } } }), { status: 409, headers: { "Content-Type": "application/json" } })
      : response());
    render(<ProductSizeMeasurementsSection productKey="product-conflict-cancel" />);
    await screen.findByText(/已读取 1 条记录/);
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "并发修改" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await screen.findByText("当前数据状态已变化，请刷新后核对。");
    vi.spyOn(window, "confirm").mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "取消编辑" }));
    expect(screen.queryByRole("region", { name: "并发冲突" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "编辑" })).toBeInTheDocument();
  });

  it("shows merged independent measurements and requires a choice for same-field conflicts", async () => {
    setupMeta();
    const base: MeasurementRecord = { ...record, values: [
      { dimension: "bust", label_es: "Pecho", unit: "cm", minimum: "88", maximum: "92" },
      { dimension: "waist", label_es: "Cintura", unit: "cm", minimum: "72", maximum: "76" },
    ] };
    const latest: MeasurementRecord = { ...base, values: [
      base.values[0]!,
      { ...base.values[1]!, minimum: "73", maximum: "77" },
      { dimension: "hip", label_es: "Cadera", unit: "cm", minimum: "90", maximum: "94" },
    ] };
    let reads = 0;
    const writes: MeasurementRecord[][] = [];
    fetchMock((url, init) => {
      if (!url.includes("size-measurements")) throw new Error(url);
      if (init.method === "POST") {
        const submitted = (JSON.parse(String(init.body)) as { records: MeasurementRecord[] }).records;
        writes.push(submitted);
        if (writes.length === 1) return new Response(JSON.stringify({ error: { code: "invalid_state", details: { reason: "revision_conflict" } } }),
          { status: 409, headers: { "Content-Type": "application/json" } });
        return response(submitted, "rev-5");
      }
      reads++;
      return reads === 1 ? response([base], "rev-3") : response([latest], "rev-4");
    });
    render(<ProductSizeMeasurementsSection productKey="product-d25" />);
    await screen.findByText(/已读取 1 条记录/);
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));

    fireEvent.change(screen.getAllByLabelText("最小值")[1]!, { target: { value: "74" } });
    fireEvent.change(screen.getAllByLabelText("最大值")[1]!, { target: { value: "78" } });
    fireEvent.click(screen.getAllByRole("button", { name: "移除此测量项" })[0]!);
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "并发修正测量" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await screen.findByText("当前数据状态已变化，请刷新后核对。");
    expect(writes).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "获取最新版本" }));
    await screen.findByText(/已获取最新版本并自动合并独立修改/);
    expect(screen.getByText(/当前输入：74/)).toBeInTheDocument();
    expect(screen.getByText(/最新版本：73/)).toBeInTheDocument();
    expect(screen.getAllByLabelText("最小值")[0]).toHaveValue("74");
    expect(screen.getAllByLabelText("最大值")[0]).toHaveValue("78");
    expect(screen.getAllByLabelText("最小值")[1]).toHaveValue("90");
    expect(screen.queryByText("Pecho（西语名称）")).not.toBeInTheDocument();
    expect(screen.getByText("Cadera（西语名称）")).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "确认并保存" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(writes).toHaveLength(1);

    for (const choice of screen.getAllByLabelText(/使用最新版本：/)) fireEvent.click(choice);
    expect(screen.getAllByLabelText("最小值")[0]).toHaveValue("73");
    expect(screen.getAllByLabelText("最大值")[0]).toHaveValue("77");
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "返回编辑" }));
    expect(screen.getAllByLabelText("最小值")[0]).toHaveValue("73");
    expect(screen.getAllByLabelText("最大值")[0]).toHaveValue("77");
    expect(writes).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await screen.findByText("已保存。");
    expect(writes).toHaveLength(2);
    expect(writes[1]?.[0]?.values.map((value) => value.dimension)).toEqual(["waist", "hip"]);
    expect(writes[1]?.[0]?.values.find((value) => value.dimension === "waist")).toMatchObject({ minimum: "73", maximum: "77" });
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
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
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
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "旧商品修改" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await waitFor(() => expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    view.rerender(<ProductSizeMeasurementsSection productKey="product-next" />);
    await screen.findByText(/以商品版本 rev-next 为基准/);
    oldWrite.resolve(response([record], "rev-late"));
    expect(screen.queryByLabelText("尺码名称")).not.toBeInTheDocument();
    expect(screen.getByText("L")).toBeInTheDocument();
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
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    fireEvent.change(screen.getByLabelText("修改理由"), { target: { value: "旧账号修改" } });
    fireEvent.click(screen.getByRole("button", { name: "确认并保存" }));
    fireEvent.click(screen.getByRole("button", { name: "确认保存" }));
    await waitFor(() => expect(mock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')!.content = "editor-2";
    view.rerender(<ProductSizeMeasurementsSection productKey="product-1" />);
    await screen.findByText(/以商品版本 rev-actor 为基准/);
    oldWrite.resolve(response([record], "rev-late-actor"));
    await waitFor(() => expect(screen.getByText(/以商品版本 rev-actor 为基准/)).toBeInTheDocument());
    expect(screen.queryByLabelText("尺码名称")).not.toBeInTheDocument();
    expect(screen.getAllByText("M").length).toBeGreaterThan(0);
  });

  it("rejects malformed official DTOs and rebases local input without discarding it", () => {
    expect(parseSizeMeasurements({ data: { revision_id: "r", records: [{ ...record, values: [{ ...record.values[0], minimum: "-1" }] }], sku_options: [] } })).toBeNull();
    const outcome = rebaseMeasurementRecords([record], [{ ...record, size_label: "M edit" }], [{ ...record, size_label: "M other" }]);
    expect(outcome.conflicts).toHaveLength(1);
    expect(outcome.records[0]?.size_label).toBe("M edit");
  });

  it.each([["local", "74", "78"], ["latest", "73", "77"]] as const)(
    "three-way merge retains independent dimensions and resolves the waist range from %s",
    (choice, minimum, maximum) => {
      const base: MeasurementRecord = { ...record, values: [
        { dimension: "bust", label_es: "Pecho", unit: "cm", minimum: "88", maximum: "92" },
        { dimension: "waist", label_es: "Cintura", unit: "cm", minimum: "72", maximum: "76" },
      ] };
      const local: MeasurementRecord = { ...base, values: [{ ...base.values[1]!, minimum: "74", maximum: "78" }] };
      const latest: MeasurementRecord = { ...base, values: [
        base.values[0]!,
        { ...base.values[1]!, minimum: "73", maximum: "77" },
        { dimension: "hip", label_es: "Cadera", unit: "cm", minimum: "90", maximum: "94" },
      ] };
      const rebased = rebaseMeasurementRecords([base], [local], [latest]);
      expect(rebased.conflicts.map((conflict) => conflict.path).sort()).toEqual(["value:waist:maximum", "value:waist:minimum"]);
      expect(rebased.records[0]?.values.map((value) => value.dimension)).toEqual(["waist", "hip"]);
      const choices = Object.fromEntries(rebased.conflicts.map((conflict) => [conflict.id, choice]));
      const resolved = resolveMeasurementConflicts(rebased.records, rebased.conflicts, choices);
      expect(resolved[0]?.values.find((value) => value.dimension === "waist")).toMatchObject({ minimum, maximum });
      expect(resolved[0]?.values.find((value) => value.dimension === "hip")).toMatchObject({ minimum: "90", maximum: "94" });
      expect(resolved[0]?.values.some((value) => value.dimension === "bust")).toBe(false);
    },
  );

  it.each(["local", "latest"] as const)("requires a choice when a measurement is deleted locally and edited in the latest version (%s)", (choice) => {
    const base: MeasurementRecord = { ...record };
    const local = { ...base, values: [] };
    const latest = { ...base, values: [{ ...base.values[0]!, maximum: "94" }] };
    const rebased = rebaseMeasurementRecords([base], [local], [latest]);
    expect(rebased.conflicts.map((conflict) => conflict.path)).toEqual(["value:bust"]);
    expect(rebased.records[0]?.values).toEqual([]);
    const resolved = resolveMeasurementConflicts(rebased.records, rebased.conflicts,
      { [rebased.conflicts[0]!.id]: choice });
    expect(resolved[0]?.values).toHaveLength(choice === "local" ? 0 : 1);
    if (choice === "latest") expect(resolved[0]?.values[0]).toMatchObject({ maximum: "94" });
  });

  it("does not duplicate a record created with the same identity in both windows", () => {
    const local: MeasurementRecord = { ...record, size_label: "M local" };
    const latest: MeasurementRecord = { ...record, size_label: "M latest" };
    const rebased = rebaseMeasurementRecords([], [local], [latest]);
    expect(rebased.records).toHaveLength(1);
    expect(rebased.conflicts.map((conflict) => conflict.path)).toEqual(["record"]);
    const resolved = resolveMeasurementConflicts(rebased.records, rebased.conflicts,
      { [rebased.conflicts[0]!.id]: "local" });
    expect(resolved).toHaveLength(1);
    expect(resolved[0]?.size_label).toBe("M local");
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
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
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
    fireEvent.click(screen.getByRole("button", { name: "编辑" }));
    expect(screen.getByLabelText("尺码名称")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "复制为新活动 SKU 记录" }));
    await waitFor(() => expect(screen.getAllByLabelText("尺码名称")).toHaveLength(2));
    expect(screen.getAllByLabelText("尺码名称")[0]).toBeDisabled();
    expect(screen.getAllByLabelText("尺码名称")[1]).toBeEnabled();
  });
});
