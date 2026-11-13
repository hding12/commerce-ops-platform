import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { AdsCostReference } from "./AdsCostReference";
import { costReferenceValues, fetchAdsCostReference } from "./adsCostReferenceApi";

const estimate = (overrides = {}) => ({
  calculation_id: "cost-synthetic", account_key: "demo", subject: { item_id: "MLC123", variation_id: "v1" },
  scenario: "regular", price_clp: 10000, calculated_at: "2026-11-13T00:00:00Z", rule_revision: 2,
  totals: { total_clp: 6000, known_subtotal_clp: 6000, gross_profit_clp: 4000 },
  staleness: { status: "fresh", reasons: [] }, ...overrides,
});
const reply = (rows: unknown[]) => new Response(JSON.stringify({ data: rows }), { headers: { "Content-Type": "application/json" } });

beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function () { this.setAttribute("open", ""); };
  HTMLDialogElement.prototype.close = function () { this.removeAttribute("open"); };
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe("Ads cost reference", () => {
  it("derives only a conditional break-even threshold and keeps missing, stale and nonpositive cases distinct", () => {
    expect(costReferenceValues(estimate())).toMatchObject({ gross: 4000, breakEven: 2.5, reason: null });
    expect(costReferenceValues(estimate({ totals: { total_clp: null, known_subtotal_clp: 6000, gross_profit_clp: 9999 } }))).toMatchObject({ gross: null, breakEven: null, reason: "成本未齐" });
    expect(costReferenceValues(estimate({ staleness: { status: "stale", reasons: ["quote_expired"] } }))).toMatchObject({ breakEven: null, reason: "预估需重算" });
    expect(costReferenceValues(estimate({ totals: { total_clp: 10000, known_subtotal_clp: 10000 } }))).toMatchObject({ gross: 0, breakEven: null, reason: "扣广告前毛利不为正" });
  });
  it("uses only the existing saved-estimates read endpoint and rejects mismatched identity", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(reply([estimate()]));
    await expect(fetchAdsCostReference("demo", "MLC123")).resolves.toHaveLength(1);
    expect(String(fetch.mock.calls[0]![0])).toMatch(/\/api\/costing\/accounts\/demo\/listing-estimates$/);
    expect(fetch.mock.calls[0]![1]).toMatchObject({ method: "POST", body: JSON.stringify({ item_ids: ["MLC123"] }) });
    fetch.mockResolvedValue(reply([estimate({ account_key: "other" })]));
    await expect(fetchAdsCostReference("demo", "MLC123")).rejects.toThrow("与当前商品不一致");
    fetch.mockResolvedValue(reply([estimate({ subject: { item_id: "MLC999" } })]));
    await expect(fetchAdsCostReference("demo", "MLC123")).rejects.toThrow("与当前商品不一致");
  });
  it("shows each variant and scenario without turning missing cost into zero or historical profit", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(reply([estimate(), estimate({ calculation_id: "cost-2", subject: { item_id: "MLC123", variation_id: "v2" }, scenario: "promotion", totals: { total_clp: null, known_subtotal_clp: 3000 } })]));
    render(<AdsCostReference accountKey="demo" itemId="MLC123" itemName="合成商品" onClose={vi.fn()} />);
    expect(await screen.findByText("变体 v1 · 日常价")).toBeInTheDocument();
    expect(screen.getByText("变体 v2 · 活动价")).toBeInTheDocument();
    expect(screen.getByText("2,50×")).toBeInTheDocument();
    expect(screen.getByText("成本未齐")).toBeInTheDocument();
    expect(screen.getByText(/不是所选广告区间的历史利润/)).toBeInTheDocument();
  });
  it("supports empty, failure and explicit retry without calculating or refreshing channel prices", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new Error("network")).mockResolvedValue(reply([]));
    render(<AdsCostReference accountKey="demo" itemId="MLC123" itemName="合成商品" onClose={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "重试读取成本" }));
    expect(await screen.findByText("尚未保存此商品的成本预估。")).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledTimes(2);
  });
  it("aborts a pending read on close", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
    const view = render(<AdsCostReference accountKey="demo" itemId="MLC123" itemName="合成商品" onClose={vi.fn()} />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    const signal = (fetch.mock.calls[0]![1] as RequestInit).signal!;
    view.unmount();
    expect(signal.aborted).toBe(true);
  });
  it("ignores an old account response after switching context", async () => {
    let resolveOld!: (value: Response) => void;
    vi.spyOn(globalThis, "fetch").mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveOld = resolve; })).mockResolvedValue(reply([]));
    const view = render(<AdsCostReference accountKey="demo" itemId="MLC123" itemName="旧商品" onClose={vi.fn()} />);
    view.rerender(<AdsCostReference accountKey="other" itemId="MLC999" itemName="新商品" onClose={vi.fn()} />);
    expect(await screen.findByText("尚未保存此商品的成本预估。")).toBeInTheDocument();
    resolveOld(reply([estimate()]));
    await waitFor(() => expect(screen.queryByText("变体 v1 · 日常价")).not.toBeInTheDocument());
    expect(screen.getByText("新商品 · MLC999")).toBeInTheDocument();
  });
});
