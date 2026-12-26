import { it, expect } from "vitest";
import {
  analyze,
  comparableSize,
  norm,
  wordHint,
  type Overview,
} from "./insights";

function data(words: (string[] | null)[]) {
  return {
    weeks: words.map((_, i) => String(i)),
    history: {
      MLC1: Object.fromEntries(
        words.flatMap((list, i) =>
          list
            ? [[String(i), { rows: list.map((keyword) => ({ keyword })) }]]
            : [],
        ),
      ),
    },
  } as unknown as Overview;
}
it("compares adjacent nonempty weeks only", () => {
  for (const v of [null, []])
    expect(analyze(data([["a"], v, ["b"]]), "MLC1").comparable).toBe(false);
  const d = analyze(data([["A"], ["otra"], [" a ", "A", "luz"]]), "MLC1");
  expect(d.added).toEqual(["a", "luz"]);
  expect(d.gone).toEqual(["otra"]);
  expect(d.trace("a")).toEqual([true, false, true]);
  expect(norm("LÁMPARA")).toBe(norm("la\u0301mpara"));
});
it("never infers sales from chart ranks or divides by zero", () => {
  expect(comparableSize(7, 0)).toBeNull();
  expect(comparableSize(NaN, 1)).toBeNull();
  expect(comparableSize(0, 4)).toBe(0);
  expect(comparableSize(16, 4)).toBe(4);
  expect(wordHint("mochila para notebook")).toContain("隔层");
});
