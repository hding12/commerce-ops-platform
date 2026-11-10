import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { PublishSizeGuidanceSection } from "./PublishSizeGuidanceSection";

const { api } = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock("../../shared/api/client", () => ({ apiRequest: api }));
const snapshot = { version: 1 as const, accountKey: "acc-1", productKey: "prod-1", revisionId: "rev-1", category: { category_id: "cat-1", name: "Test" } };
const measurements = { data: { revision_id: "rev-1", records: [{ record_key: "m1", sku_refs: ["sku-1"], size_label: "M", measurement_type: "garment", values: [{ dimension: "chest", label_es: "Pecho", unit: "cm", minimum: "49", maximum: "49" }] }], sku_options: [1, 2, 3].map((n) => ({ internal_sku: `sku-${n}`, style_name: "Style", variant_key: `v-${n}`, dimensions: "M", active: true })) } };
const schema = { schema: { category_id: "cat-1", supported: true, template_attributes: [], supported_measure_types: ["CLOTHING_MEASURE"], row_fields: [{ id: "CHEST", name: "Pecho", required: true }], schema_fingerprint: "fp-1" } };
describe("PublishSizeGuidanceSection", () => {
  beforeEach(() => { api.mockReset(); api.mockImplementation((url: string) => url.includes("size-measurements") ? Promise.resolve(measurements) : url.includes("/schema?") ? Promise.resolve(schema) : Promise.resolve({ data: { product_key: "prod-1", revision_id: "rev-1", category_id: "cat-1", schema_fingerprint: "fp-1", supported: true, candidate_fields: [{ field_id: "CHEST", label: "Pecho", required: true }], suggested_rows: [{ internal_sku: "sku-1", size_label: "M", values: { CHEST: "49" } }, { internal_sku: "sku-2", size_label: "", values: {} }, { internal_sku: "sku-3", size_label: "", values: {} }], missing: [{ internal_sku: "sku-2", field_id: "CHEST", reason: "measurement_not_found" }, { internal_sku: "sku-3", field_id: "CHEST", reason: "measurement_not_found" }] } })); });
  it("requests all active SKUs and keeps full rows, missing reasons, and editable local candidates", async () => {
    render(<PublishSizeGuidanceSection snapshot={snapshot} channel="mercado_libre" disabled={false} />);
    await screen.findByText("已保存测量事实（1 条）");
    fireEvent.change(await screen.findByLabelText("确认测量类型"), { target: { value: "CLOTHING_MEASURE" } });
    fireEvent.click(screen.getByRole("button", { name: "生成尺码建议" }));
    await screen.findByText("建议预览 · 3 个 SKU");
    const missingSection = screen.getByRole("heading", { name: /缺项与原因/ }).parentElement;
    expect(missingSection?.textContent).toContain("sku-3"); expect(missingSection?.textContent).toContain("没有找到适用的已保存测量");
    const request = api.mock.calls.find(([url]) => String(url).includes("size-grid-guidance/suggest"));
    expect(request?.[1]?.body).toEqual({ channel_account_key: "acc-1", product_key: "prod-1", expected_revision_id: "rev-1", category_id: "cat-1", template_attributes: {}, selected_skus: ["sku-1", "sku-2", "sku-3"], approved_evidence_ids: [], confirmed_measure_type: "CLOTHING_MEASURE" });
    const size = screen.getByLabelText("sku-1 尺码"); fireEvent.change(size, { target: { value: "XL 手工" } }); expect(size).toHaveValue("XL 手工");
  });
  it("blocks a measurement revision mismatch and does not request suggestions", async () => {
    api.mockImplementation((url: string) => url.includes("size-measurements") ? Promise.resolve({ data: { ...measurements.data, revision_id: "old-rev" } }) : Promise.resolve(schema));
    render(<PublishSizeGuidanceSection snapshot={snapshot} channel="mercado_libre" disabled={false} />);
    expect(await screen.findByText(/Revision 与当前草稿不一致/)).toBeTruthy();
    expect(api.mock.calls.some(([url]) => String(url).includes("size-grid-guidance/suggest"))).toBe(false);
  });
  it("blocks mixed measurement types because the existing service cannot combine them", async () => {
    api.mockImplementation((url: string) => url.includes("size-measurements") ? Promise.resolve({ data: { ...measurements.data, records: [...measurements.data.records, { ...measurements.data.records[0], record_key: "m2", sku_refs: ["sku-2"], measurement_type: "body" }] } }) : url.includes("/schema?") ? Promise.resolve(schema) : Promise.resolve({}));
    render(<PublishSizeGuidanceSection snapshot={snapshot} channel="mercado_libre" disabled={false} />);
    fireEvent.click(await screen.findByRole("button", { name: "生成尺码建议" })); await screen.findByText("适用测量类型不一致，现有服务不支持混合建议。");
    expect(api.mock.calls.some(([url]) => String(url).includes("size-grid-guidance/suggest"))).toBe(false);
  });
  it("retains a manual candidate when the same context is regenerated", async () => {
    render(<PublishSizeGuidanceSection snapshot={snapshot} channel="mercado_libre" disabled={false} />);
    fireEvent.change(await screen.findByLabelText("确认测量类型"), { target: { value: "CLOTHING_MEASURE" } });
    const button = await screen.findByRole("button", { name: "生成尺码建议" }); fireEvent.click(button); await screen.findByText("建议预览 · 3 个 SKU");
    const input = screen.getByLabelText("sku-1 CHEST"); fireEvent.change(input, { target: { value: "人工值" } }); fireEvent.click(button);
    await waitFor(() => expect(screen.getByLabelText("sku-1 CHEST")).toHaveValue("人工值"));
  });
  it("discards a late result after the account context changes", async () => {
    let resolveSuggestion: ((value: unknown) => void) | undefined;
    api.mockImplementation((url: string) => url.includes("size-measurements") ? Promise.resolve(measurements) : url.includes("/schema?") ? Promise.resolve(schema) : new Promise((resolve) => { resolveSuggestion = resolve; }));
    const view = render(<PublishSizeGuidanceSection snapshot={snapshot} channel="mercado_libre" disabled={false} />);
    fireEvent.change(await screen.findByLabelText("确认测量类型"), { target: { value: "CLOTHING_MEASURE" } }); fireEvent.click(screen.getByRole("button", { name: "生成尺码建议" }));
    view.rerender(<PublishSizeGuidanceSection snapshot={{ ...snapshot, accountKey: "acc-2" }} channel="mercado_libre" disabled={false} />);
    resolveSuggestion?.({ data: { product_key: "prod-1", revision_id: "rev-1", category_id: "cat-1", schema_fingerprint: "fp-1", suggested_rows: [], missing: [] } });
    await new Promise((resolve) => setTimeout(resolve, 0)); expect(screen.queryByText(/建议预览/)).toBeNull();
  });
});
