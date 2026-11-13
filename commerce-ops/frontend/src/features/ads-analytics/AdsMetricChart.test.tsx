import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MetricChart } from "./AdsMetricChart";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("Ads chart reading", () => {
  it("keeps small ratio axis labels distinguishable rather than rounding them all to zero", () => {
    render(<MetricChart daily={[{ date: "2026-10-01", metrics: { impressions: 1000000, clicks: 20, ctr: 0.002 } }, { date: "2026-10-02", metrics: { impressions: 1000000, clicks: 40, ctr: 0.004 } }]} metrics={["ctr"]} smooth={1} dateFrom="2026-10-01" dateTo="2026-10-02" currency="CLP" onInspect={vi.fn()} />);
    const ticks = [...document.querySelectorAll("svg > g .ads-axis-label")].map((node) => node.textContent);
    expect(ticks).toHaveLength(4);
    expect(new Set(ticks).size).toBe(4);
    const top = Number(ticks[0]?.replace(",", "."));
    expect(top).toBeGreaterThan(0.004);
    expect(top).toBeLessThan(0.005);
  });
  it("allows tapping the plot column without hitting a four-pixel point", () => {
    vi.stubGlobal("PointerEvent", MouseEvent);
    const inspect = vi.fn();
    render(<MetricChart daily={[{ date: "2026-10-01", metrics: { spend: 2 } }, { date: "2026-10-02", metrics: { spend: 4 } }]} metrics={["spend"]} smooth={1} dateFrom="2026-10-01" dateTo="2026-10-02" currency="CLP" onInspect={inspect} />);
    const chart = screen.getByRole("group", { name: "花费趋势图，左右方向键逐日查看" });
    vi.spyOn(chart, "getBoundingClientRect").mockReturnValue({ x: 0, y: 0, left: 0, top: 0, right: 560, bottom: 180, width: 560, height: 180, toJSON: () => ({}) });
    fireEvent.pointerDown(chart, { clientX: 500, clientY: 45 });
    expect(inspect).toHaveBeenCalledWith("2026-10-02", { spend: 4 });
  });
});
