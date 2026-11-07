import { describe, expect, it } from "vitest";
import {
  aggregateDaily, datesBetween, filteredSortedRows, maxCompleteRun, periodDays, smoothAt,
} from "./adsAnalyticsModel";
import type { DailyPoint } from "./adsAnalyticsModel";

const point = (date: string, metrics: DailyPoint["metrics"]): DailyPoint => ({ date, metrics });

describe("Ads analytics calculations", () => {
  it("sums facts before calculating ratios and preserves real zero separately from missing", () => {
    const totals = aggregateDaily([
      point("2026-10-01", { spend: 0, revenue: 0, impressions: 100, clicks: 10, conversions: 2, units: 0 }),
      point("2026-10-02", { spend: 50, revenue: 200, impressions: 300, clicks: 30, conversions: 3, units: 4 }),
    ]);
    expect(totals).toMatchObject({ spend: 50, revenue: 200, roas: 4, impressions: 400, clicks: 40, ctr: 10, cvr: 12.5, units: 4 });
    expect(aggregateDaily([point("2026-10-01", { spend: 0, revenue: 0, impressions: 0, clicks: 0 })])).toMatchObject({ spend: 0, revenue: 0, roas: null, ctr: null, cvr: null });
    expect(aggregateDaily([point("2026-10-01", null)])).toBeNull();
  });

  it("keeps official single-day CVR at its supplied grain but does not average it across days", () => {
    expect(aggregateDaily([point("2026-10-01", { clicks: 10, cvr: 3.2 })])?.cvr).toBe(3.2);
    expect(aggregateDaily([point("2026-10-01", { clicks: 10, cvr: 3.2 }), point("2026-10-02", { clicks: 10, cvr: 6.4 })])?.cvr).toBeNull();
  });

  it("requires complete consecutive windows and recomputes rates from window totals", () => {
    const days = [
      point("2026-10-01", { spend: 10, impressions: 100, clicks: 1, revenue: 20 }),
      point("2026-10-02", { spend: 20, impressions: 200, clicks: 20, revenue: 200 }),
      point("2026-10-03", { spend: 30, impressions: 300, clicks: 30, revenue: 300 }),
    ];
    expect(smoothAt(days, 2, "spend", 3)).toBe(20);
    expect(smoothAt(days, 2, "ctr", 3)).toBeCloseTo(51 / 600 * 100);
    expect(smoothAt(days, 1, "spend", 3)).toBeNull();
    expect(smoothAt([days[0]!, point("2026-10-02", null), days[2]!], 2, "spend", 3)).toBeNull();
  });

  it("builds explicit missing dates, counts only uninterrupted history, and sorts missing values last", () => {
    expect(datesBetween("2026-10-01", "2026-10-03")).toEqual(["2026-10-01", "2026-10-02", "2026-10-03"]);
    expect(periodDays([point("2026-10-01", { spend: 0 })], "2026-10-01", "2026-10-02").map((day) => day.metrics)).toEqual([{ spend: 0 }, null]);
    expect(maxCompleteRun([point("2026-10-01", {}), point("2026-10-02", {}), point("2026-10-04", {})])).toBe(0);
    expect(maxCompleteRun([
      point("2026-10-12", { spend: null, revenue: null }),
      point("2026-10-13", { clicks: null }),
      point("2026-10-14", { spend: 12 }),
      point("2026-10-15", { spend: 0 }),
      point("2026-10-16", {}),
    ])).toBe(2);
    expect(smoothAt([point("2026-10-10", { spend: null }), point("2026-10-11", { spend: 0 })], 1, "spend", 1)).toBe(0);
    const rows = [{ key: "a", level: "campaign", name: "A", metrics: { spend: null } }, { key: "b", level: "campaign", name: "B", metrics: { spend: 1 } }];
    expect(filteredSortedRows(rows, "", "spend", false).map((row) => row.key)).toEqual(["b", "a"]);
    expect(filteredSortedRows(rows, "b", "spend", false).map((row) => row.key)).toEqual(["b"]);
  });
});
