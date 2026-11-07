import { describe, expect, it } from "vitest";
import { parseGridSchema, parseRowsTsv, safeReturnPath } from "./sizeGridsDomain";

const officialRows = [
  { id: "SIZE", name: "Talla", value_type: "string", required: true },
  { id: "WAIST_FROM", description_zh: "人体腰围下限", value_type: "number_unit", units: ["cm"], required: true },
  { id: "FIT", name: "Fit", value_type: "enum", values: [{ id: "regular", name: "Regular" }] },
];

describe("size grid schema and import domain", () => {
  it("accepts the exact schema envelope and rejects malformed official fields", () => {
    const parsed = parseGridSchema({ data: { category_id: "MLC-1", supported: true, template_attributes: [], filter_fields: [], row_fields: officialRows, supported_measure_types: ["BODY_MEASURE"] } });
    expect(parsed?.row_fields.map((field) => field.id)).toEqual(["SIZE", "WAIST_FROM", "FIT"]);
    expect(parseGridSchema({ data: { template_attributes: [], filter_fields: [], row_fields: [{ id: "SIZE" }] } })).toBeNull();
  });

  it("validates TSV values using official enum IDs and units", () => {
    expect(parseRowsTsv("SIZE\tWAIST_FROM\tFIT\nS\t68 cm\tregular", officialRows)).toEqual([
      { SIZE: "S", WAIST_FROM: { value: 68, unit: "cm" }, FIT: "regular" },
    ]);
    expect(() => parseRowsTsv("SIZE\tFIT\nS\tRegular", officialRows)).toThrow(/官方返回的选项 ID/);
    expect(() => parseRowsTsv("SIZE\tWAIST_FROM\nS\t68 in", officialRows)).toThrow(/允许单位/);
  });

  it("does not allow free-form enum values when the official option list is empty", () => {
    expect(() => parseRowsTsv("SIZE\tFIT\nS\tanything", [officialRows[0]!, { id: "FIT", value_type: "enum", values: [] }])).toThrow(/官方候选值尚未提供/);
  });

  it("accepts only same-origin plan return routes", () => {
    expect(safeReturnPath("/channel/plans/new?channel_account_key=a1&product_key=p1")).toBe("/channel/plans/new?channel_account_key=a1&product_key=p1");
    expect(safeReturnPath("//attacker.example/channel/plans/new")).toBe("");
    expect(safeReturnPath("/channel/plans/new?redirect=https://attacker.example")).toBe("");
  });
});
