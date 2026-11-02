import { describe, expect, it } from "vitest";
import { categoryLabel, classificationBody, sortProducts, validateClassificationResult, validateTaxonomy } from "./productsListDomain";

const snapshot = { data: { taxonomy_version: 5, can_write: true, can_manage: true, categories: [
  { category_id: "root", parent_id: null, label: "Casa", sort_order: 0 },
  { category_id: "leaf", parent_id: "root", label: "Textil", sort_order: 1 },
], items: [{ product_key: "p1", category_id: "leaf", category_path: ["root", "leaf"], classification_source: "manual", classification_version: 4, needs_refinement: false }] } };

describe("products list contracts", () => {
  it("reads a real API envelope and retains full category path and manual source", () => {
    const taxonomy = validateTaxonomy(snapshot);
    expect(categoryLabel("leaf", taxonomy.categories)).toBe("Casa / Textil");
    expect(taxonomy.items[0]?.classification_source).toBe("manual");
  });
  it("rejects malformed category paths rather than silently showing an unclassified item", () => {
    expect(() => validateTaxonomy({ data: { ...snapshot.data, items: [{ ...snapshot.data.items[0], category_path: ["leaf"] }] } })).toThrow("分类路径");
  });
  it("builds exact selected updates and checks authoritative returned versions", () => {
    const taxonomy = validateTaxonomy(snapshot);
    const body = classificationBody(taxonomy.items, "__unclassified__", ["p1", "missing"]);
    expect(body).toEqual({ change_reason: "web_catalog_classification", updates: [
      { product_key: "p1", category_id: null, expected_version: 4 }, { product_key: "missing", category_id: null, expected_version: 0 },
    ] });
    expect(() => validateClassificationResult({ data: { replayed: false, items: [{ ...taxonomy.items[0], category_id: null, category_path: [], classification_version: 5 }] } }, body.updates)).toThrow();
  });
  it("sorts by intake time descending with missing times last, then stable product key", () => {
    const rows = ["missing", "b", "a"].map((product_key) => ({ product_key, name: product_key, status: "active", revision_id: "r", revision_number: 1, style_count: 0, variant_count: 0, active_variant_count: 0, intake_created_at: product_key === "missing" ? null : "2026-01-01T00:00:00Z" }));
    expect(sortProducts(rows).map((row) => row.product_key)).toEqual(["a", "b", "missing"]);
  });
});
