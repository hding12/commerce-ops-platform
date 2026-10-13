import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";

const sourcePath = fileURLToPath(new URL("../../src/commerce_ops/web/static/js/channel_inventory.js", import.meta.url));
const source = await readFile(sourcePath, "utf8");
const moduleUrl = `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
const {
  LOW_STOCK_LIMIT, salesItemLabel, catalogFilters, aggregateSales, buildCatalogTree, channelTargetKey, dedupeSalesIdentities,
  filterCatalogRows, isCurrentOperation, isDeletedCatalogRow, isPendingCatalogRow, readTargetsForRows,
  quantityOf, representativeChannelImage, safeImageUrl, selectionCounts, setInlineDraft, sortCatalogRows, splitIntoChunks, supportsChannelInventory,
} = await import(moduleUrl);

const rows = [
  { row_key: "a", family_id: "family-1", listing_key: "listing-a", external_listing_id: "item-a", external_member_id: "var-a", title: "Red", sold_quantity_30d: 4, sales_complete: true, current_quantity: 5, target_can_write: true },
  { row_key: "b", family_id: "family-1", listing_key: "listing-a", external_listing_id: "item-a", external_member_id: "var-b", title: "Blue", sold_quantity_30d: 3, sales_complete: true, current_quantity: 0, target_can_write: true },
  { row_key: "c", family_id: "family-1", listing_key: "listing-b", external_listing_id: "item-b", external_member_id: null, title: "Green", sold_quantity_30d: 2, sales_complete: true, current_quantity: null, target_can_write: false },
  { row_key: "d", listing_key: "single-listing", external_listing_id: "item-d", title: "Solo", sold_quantity_30d: null, sales_complete: false, current_quantity: null },
];

test("sales sorting puts unknown last and family parent sums each child once", () => {
  assert.equal(LOW_STOCK_LIMIT, 5);
  assert.deepEqual(sortCatalogRows(rows).map((row) => row.row_key), ["a", "b", "c", "d"]);
  const family = buildCatalogTree(rows).find((node) => node.type === "family");
  assert.equal(family.sales, 9);
  assert.equal(aggregateSales([rows[0], { ...rows[0] }]), 4);
  assert.equal(buildCatalogTree([rows[3]])[0].simple, true);
});

test("quantity filters preserve unknown as unknown and selection counts hidden edits", () => {
  const low = filterCatalogRows(rows, { low: true });
  assert.deepEqual(low.map((row) => row.row_key), ["a", "b"]);
  const soldout = filterCatalogRows(rows, { soldout: true });
  assert.deepEqual(soldout.map((row) => row.row_key), ["b"]);
  const counts = selectionCounts(rows, new Set(["a", "c"]), ["a"], new Set(["a"]));
  assert.deepEqual(counts, { selected: 2, hidden: 1, modified: 1, lowStock: 1 });
});

test("catalog channel identities deduplicate, keep variants distinct, and chunk reads at 20", () => {
  const targets = readTargetsForRows([...rows, { ...rows[0], row_key: "duplicate" }]);
  assert.equal(dedupeSalesIdentities([...rows, { ...rows[0], row_key: "duplicate" }]).length, rows.length);
  assert.deepEqual(targets.slice(0, 3), [
    { item_id: "item-a", variation_id: "var-a" },
    { item_id: "item-a", variation_id: "var-b" },
    { item_id: "item-b", variation_id: null },
  ]);
  assert.equal(channelTargetKey("item-a", null), "item-a\u0000");
  assert.deepEqual(splitIntoChunks(Array.from({ length: 45 }, (_, i) => i)).map((chunk) => chunk.length), [20, 20, 5]);
  assert.deepEqual(splitIntoChunks(Array.from({ length: 205 }, (_, i) => i), 100).map((chunk) => chunk.length), [100, 100, 5]);
});

test("tree sorting applies to family and listing parents and aggregates remote identities once", () => {
  const siblings = [
    { row_key: "a1", family_id: "family-a", listing_key: "listing-a", external_listing_id: "remote-a", external_member_id: "v1", title: "Zulu", sold_quantity_30d: 8, sales_complete: true, current_quantity: 8 },
    { row_key: "a2", family_id: "family-a", listing_key: "listing-a", external_listing_id: "remote-a", external_member_id: "v2", title: "Alpha", sold_quantity_30d: 2, sales_complete: true, current_quantity: 2 },
    { row_key: "dup", family_id: "family-a", listing_key: "listing-b", external_listing_id: "remote-a", external_member_id: "v1", title: "Beta", sold_quantity_30d: 8, sales_complete: true, current_quantity: 8 },
    { row_key: "b1", family_id: "family-b", listing_key: "listing-c", external_listing_id: "remote-b", title: "Bravo", sold_quantity_30d: 7, sales_complete: true, current_quantity: 4 },
  ];
  const sales = buildCatalogTree(siblings, "sales");
  assert.deepEqual(sales.map((node) => node.key), ["family-a", "family-b"]);
  assert.equal(sales[0].sales, 10);
  assert.deepEqual(sales[0].children.map((node) => node.key), ["listing-a", "listing-b"]);
  assert.deepEqual(buildCatalogTree(siblings, "quantity").map((node) => node.key), ["family-a", "family-b"]);
  assert.deepEqual(buildCatalogTree(siblings, "title").map((node) => node.key), ["family-a", "family-b"]);
  assert.deepEqual(buildCatalogTree(siblings, "title")[0].children.map((node) => node.title), ["Alpha", "Beta"]);
});

test("pending and deleted filters retain read failures and external deletion evidence", () => {
  assert.equal(isPendingCatalogRow({ channel_inventory: { read_failed: true, can_write: false } }), true);
  assert.equal(isPendingCatalogRow({ channel_inventory: { quantity: 2, can_write: false } }), false);
  assert.equal(isDeletedCatalogRow({ lifecycle_status: "external_deleted", listing_status: "active" }), true);
  assert.equal(isDeletedCatalogRow({ deleted: true, listing_status: "active" }), true);
});

test("a live unknown quantity stays unknown and is not replaced by an older catalog value", () => {
  assert.equal(quantityOf({ channel_inventory: { quantity: null }, current_quantity: 9 }), null);
  assert.equal(quantityOf({ channel_inventory: { quantity: 3 }, current_quantity: 9 }), 3);
  assert.equal(quantityOf({ current_quantity: 9 }), 9);
});

test("inline draft state shows the row save action after editing and hides it when restored", () => {
  const row = { row_key: "inline-row" };
  const state = { drafts: new Map(), modified: new Set() };
  assert.equal(setInlineDraft(state, row, "12", "9"), true);
  assert.equal(state.drafts.get("inline-row"), "12");
  assert.equal(state.modified.has("inline-row"), true);
  assert.equal(setInlineDraft(state, row, "9", "9"), false);
  assert.equal(state.modified.has("inline-row"), false);
});

test("unsupported channel accounts remain unknown and read-only", () => {
  assert.equal(supportsChannelInventory("Mercado Libre"), true);
  assert.equal(supportsChannelInventory("meli"), true);
  assert.equal(supportsChannelInventory("ML"), true);
  assert.equal(supportsChannelInventory("Paris"), false);
});

test("operation response guard rejects stale account and request responses", () => {
  const state = { accountKey: "account-a", requestId: 12, operation: { id: 5 } };
  assert.equal(isCurrentOperation(state, "account-a", 12, 5), true);
  assert.equal(isCurrentOperation(state, "account-b", 12, 5), false);
  assert.equal(isCurrentOperation(state, "account-a", 13, 5), false);
  assert.equal(isCurrentOperation(state, "account-a", 12, 6), false);
});

test("unchecked modified filter keeps the initial catalog visible", () => {
  assert.equal(filterCatalogRows(rows, catalogFilters({modified: false}, "", new Set())).length, 4);
  assert.deepEqual(filterCatalogRows(rows, catalogFilters({modified: true}, "", new Set(["a"]))).map(row => row.row_key), ["a"]);
});

test("sales identity distinguishes variants and prefers live labels", () => {
  assert.equal(salesItemLabel({title:"Polera",label:"M"}), "Polera · M");
  assert.equal(salesItemLabel({title:"Polera",label:"M",channel_inventory:{title:"Polera",label:"L"}}), "Polera · L");
});

test("channel image URLs allow only HTTPS mlstatic hosts or controlled same-origin product paths", () => {
  const origin = "https://ops.example";
  assert.equal(safeImageUrl("https://http2.mlstatic.com/D_NQ_NP_demo.jpg", origin), "https://http2.mlstatic.com/D_NQ_NP_demo.jpg");
  assert.equal(safeImageUrl("https://mlstatic.com/demo.jpg", origin), "https://mlstatic.com/demo.jpg");
  assert.equal(safeImageUrl("/api/v1/products/p/gallery/image-1", origin), "/api/v1/products/p/gallery/image-1");
  for (const url of [
    "http://http2.mlstatic.com/demo.jpg",
    "https://mlstatic.com.attacker.example/demo.jpg",
    "https://user@http2.mlstatic.com/demo.jpg",
    "https://http2.mlstatic.com:444/demo.jpg",
    "https://images.example/demo.jpg",
    "//images.example/demo.jpg",
    "https://ops.example/static/private.jpg",
    "https://ops.example.evil/api/v1/products/p/image",
  ]) assert.equal(safeImageUrl(url, origin), "", url);
});

test("parent image selection uses only its own descendants and skips invalid or missing images", () => {
  const family = buildCatalogTree([
    { row_key: "f1", family_id: "f", listing_key: "l1", title: "Family", thumbnail: "javascript:alert(1)" },
    { row_key: "f2", family_id: "f", listing_key: "l1", title: "Family", thumbnail: "https://http2.mlstatic.com/representative.jpg" },
    { row_key: "f3", family_id: "f", listing_key: "l2", title: "Family", thumbnail: "" },
    { row_key: "other", family_id: "other", listing_key: "l2", title: "Other", thumbnail: "/api/v1/products/other/gallery/cover" },
  ], "title").find((node) => node.key === "f");
  assert.equal(representativeChannelImage(family.imageRows, "https://ops.example"), "https://http2.mlstatic.com/representative.jpg");
  assert.equal(representativeChannelImage(family.children.find((node) => node.key === "l1").imageRows, "https://ops.example"), "https://http2.mlstatic.com/representative.jpg");
  assert.equal(representativeChannelImage(family.children.find((node) => node.key === "l2").imageRows, "https://ops.example"), "");
  assert.equal(representativeChannelImage([{ channel_inventory: { thumbnail: "https://evil.example/x" }, thumbnail: "/api/v1/products/p/gallery/cover" }], "https://ops.example"), "/api/v1/products/p/gallery/cover");
  assert.equal(representativeChannelImage([{ thumbnail: "" }], "https://ops.example"), "");
});
