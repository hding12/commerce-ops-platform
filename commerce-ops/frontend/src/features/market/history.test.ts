import { it, expect } from "vitest";
import { record, week } from "./history";
it("compares adjacent Santiago weeks only, including year rollover", () => {
  localStorage.clear();
  const before = "2027-01-04T02:59:00Z",
    after = "2027-01-04T03:00:00Z";
  expect(week(after) - week(before)).toBe(1);
  expect(record("MLC1", before, ["Antiguo", " LUZ   led "]).change).toBeNull();
  expect(record("MLC1", after, ["luz led", "Sol", "sol"]).change).toEqual({
    added: ["sol"],
    gone: ["antiguo"],
    kept: 1,
  });
  expect(record("MLC1", "2027-01-18T03:01:00Z", ["Sol"]).change).toBeNull();
});
