import { describe, expect, it } from "vitest";
import { buildTree, canWriteRow, dedupeSalesIdentities, filterRows, isDeleted, makeReadTargets, quantityOf, reasonForReadError, safeImageUrl, selectionStats, supportsChannelInventory } from "./channelInventoryModel";

const rows = [
  { row_key: "red", family_id: "family-1", family_name: "Chaqueta", listing_key: "listing-a", external_listing_id: "MLC1", external_member_id: "11", title: "Chaqueta", label: "Rojo", sales_complete: true, sold_quantity_30d: 4, channel_inventory: { quantity: 5, can_write: true } },
  { row_key: "blue", family_id: "family-1", family_name: "Chaqueta", listing_key: "listing-a", external_listing_id: "MLC1", external_member_id: "12", title: "Chaqueta", label: "Azul", sales_complete: true, sold_quantity_30d: 3, channel_inventory: { quantity: 0, can_write: true } },
  { row_key: "unknown", family_id: "family-1", family_name: "Chaqueta", listing_key: "listing-b", external_listing_id: "MLC2", external_member_id: null, title: "Chaqueta", sales_complete: false, sold_quantity_30d: null, current_quantity: 7, channel_inventory: { quantity: null, can_write: true } },
  { row_key: "solo", listing_key: "listing-s", external_listing_id: "MLC3", external_member_id: null, title: "Polera", sales_complete: true, sold_quantity_30d: 8, channel_inventory: { quantity: 12, can_write: true } },
];

describe("channel inventory catalog model", () => {
  it("keeps missing live quantity unknown and disables editing unless the current quantity is an integer", () => {
    expect(quantityOf(rows[2]!)).toBeNull();
    expect(canWriteRow(rows[0]!)).toBe(true);
    expect(canWriteRow({ ...rows[0]!, channel_inventory: { quantity: 1.5, can_write: true } })).toBe(false);
  });
  it("does not turn an empty read reason into a read-only explanation for a writable row", () => {
    const writable = { ...rows[0]!, channel_inventory: { quantity: 5, can_write: true, reason: reasonForReadError("") } };
    expect(reasonForReadError("")).toBe("");
    expect(canWriteRow(writable)).toBe(true);
  });
  it("groups by explicit family/listing and keeps missing family ungrouped", () => {
    const tree = buildTree(rows, "sales");
    expect(tree.map((node) => [node.type, node.key])).toEqual([["listing", "listing-s"], ["family", "family-1"]]);
    expect(tree[1]?.children.map((item) => item.key)).toEqual(["listing-a", "listing-b"]);
    expect(tree[1]?.sales).toBeNull();
  });
  it("preserves per-variant identities, deduplicates exact channel sales identities, and keeps unknown filtered out of low stock", () => {
    expect(makeReadTargets(rows)).toEqual([
      { item_id: "MLC1", variation_id: "11" }, { item_id: "MLC1", variation_id: "12" },
      { item_id: "MLC2", variation_id: null }, { item_id: "MLC3", variation_id: null },
    ]);
    expect(dedupeSalesIdentities([...rows, { ...rows[0]!, row_key: "duplicate" }])).toHaveLength(4);
    expect(filterRows(rows, { query: "", low: true, soldout: false, pending: false, modified: null }).map((row) => row.row_key)).toEqual(["red", "blue"]);
    expect(selectionStats(rows, new Set(["red", "unknown"]), ["red"])).toMatchObject({ count: 2, hidden: 1, low: 1 });
  });
  it("keeps deleted entries read-only and allows only the known Mercado Libre account family", () => {
    expect(isDeleted({ row_key: "d", lifecycle_status: "external_deleted" })).toBe(true);
    expect(supportsChannelInventory("Mercado Libre")).toBe(true);
    expect(supportsChannelInventory("ML")).toBe(true);
    expect(supportsChannelInventory("Paris")).toBe(false);
    expect(supportsChannelInventory("unknown")).toBe(false);
  });
  it("accepts only controlled same-origin product images or HTTPS mlstatic hosts", () => {
    expect(safeImageUrl("https://http2.mlstatic.com/image.jpg", "https://ops.example")).toBe("https://http2.mlstatic.com/image.jpg");
    expect(safeImageUrl("/api/v1/products/p/gallery/cover", "https://ops.example")).toBe("/api/v1/products/p/gallery/cover");
    expect(safeImageUrl("https://images.example/image.jpg", "https://ops.example")).toBe("");
  });
});
