import { describe, expect, it } from "vitest";
import {
  aggregateDaily, datesBetween, filteredSortedRows, formatMetric, maxCompleteRun, periodDays, smoothAt, rowMetric,
} from "./adsAnalyticsModel";
import type { DailyPoint } from "./adsAnalyticsModel";

const point = (date: string, metrics: DailyPoint["metrics"]): DailyPoint => ({ date, metrics });

describe("Ads analytics calculations", () => {
  it("derives CPC from matching totals instead of averaging daily costs or trusting a supplied ratio", () => {
    const days = [point("2026-10-01", { spend: "10", clicks: 1, cpc: 99 }), point("2026-10-02", { spend: "20", clicks: 10 }), point("2026-10-03", { spend: "30", clicks: 30 })];
    expect(aggregateDaily(days)?.cpc).toBeCloseTo(60 / 41);
    expect(smoothAt(days, 2, "cpc", 3)).toBeCloseTo(60 / 41);
    expect(smoothAt(days, 0, "cpc", 1)).toBe(10);
    expect(rowMetric({ key: "a", level: "campaign", metrics: { spend: 0, clicks: 10 } }, "cpc")).toBe(0);
    for (const metrics of [{ spend: 10, clicks: 0 }, { spend: null, clicks: 10 }, { spend: 10, clicks: "invalid" }, { spend: -1, clicks: 1 }]) {
      expect(rowMetric({ key: "a", level: "campaign", metrics }, "cpc")).toBeNull();
    }
    expect(smoothAt([days[0]!, point("2026-10-02", null), days[2]!], 2, "cpc", 3)).toBeNull();
    expect(formatMetric(0.00325, "cpc", "币种未知")).toBe("0,0033 币种未知/点击");
  });
  it("filters known status and performance without treating missing facts as zero", () => {
    const rows = [
      { key: "zero", level: "campaign", status: "active", metrics: { spend: "10", revenue: "0", roas: 0 } },
      { key: "missing", level: "campaign", status: "active", metrics: { spend: 20, revenue: null, roas: null } },
      { key: "boundary", level: "campaign", status: "enabled", metrics: { spend: 100, revenue: 200, roas: 2 } },
      { key: "paused", level: "campaign", status: "paused", metrics: { spend: 9, revenue: 9, roas: 1 } },
      { key: "no-spend", level: "campaign", status: "active", metrics: { spend: 0, revenue: 0, roas: 0 } },
    ];
    const select = (statusFilter: "all" | "active" | "paused", performanceFilter: "all" | "spend_no_revenue" | "roas_below") => filteredSortedRows(rows, "", "spend", false, { statusFilter, performanceFilter, roasBelow: 2 }).map((row) => row.key);
    expect(select("all", "spend_no_revenue")).toEqual(["zero"]);
    expect(select("all", "roas_below")).toEqual(["zero", "paused"]);
    expect(select("active", "roas_below")).toEqual(["zero"]);
    expect(select("paused", "all")).toEqual(["paused"]);
    expect(select("active", "all")).toEqual(["boundary", "missing", "zero", "no-spend"]);
  });
  it("distinguishes small nonzero percentages from zero and missing values", () => {
    expect(formatMetric(0.00325, "ctr")).toBe("0,0033%");
    expect(formatMetric(0.0000001, "share")).toBe("<0,000001%");
    expect(formatMetric(0, "ctr")).toBe("0%");
    expect(formatMetric(null, "ctr")).toBe("—");
    expect(formatMetric(2.4, "cvr")).toBe("2,4%");
  });
  it("rejects malformed dates instead of looping or silently normalizing them", () => {
    expect(datesBetween("invalid", "invalid")).toEqual([]);
    expect(datesBetween("2026-02-30", "2026-03-03")).toEqual([]);
  });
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
