const assert = require("node:assert/strict");
const {
  normalizeFixedBundleComponents,
  fixedBundleMediaReadiness,
  fixedBundlePutBody,
  fixedBundleReadinessSummary,
  selectFixedBundleMediaRole,
  galleryUploadErrorText,
} = require("../src/commerce_ops/web/static/js/sales_packaging.js");

const skus = [
  { sku: "SKU-L", style: "Cotton Shirt", color: "Blue", size: "L" },
  { sku: "SKU-M", style: "Cotton Shirt", color: "Blue", size: "M" },
];
const mixed = normalizeFixedBundleComponents([
  { internal_sku: "SKU-L", quantity: 1 },
  { internal_sku: "SKU-M", quantity: 2 },
], skus);
assert.deepEqual(mixed, {
  ok: true, reason: "", total: 3,
  components: [{ internal_sku: "SKU-L", quantity: 1 }, { internal_sku: "SKU-M", quantity: 2 }],
}, "a fixed bundle can combine concrete SKUs across sizes and sums quantities per set");

const reordered = normalizeFixedBundleComponents([
  { internal_sku: "SKU-M", quantity: 2 },
  { internal_sku: "SKU-L", quantity: 1 },
], skus);
assert.deepEqual(reordered.components, mixed.components, "component fingerprints use stable SKU ordering");
assert.equal(normalizeFixedBundleComponents([
  { internal_sku: "SKU-M", quantity: 1 }, { internal_sku: "SKU-M", quantity: 1 },
], skus).reason, "duplicate_sku", "duplicate component SKUs are rejected rather than silently merged");
assert.equal(normalizeFixedBundleComponents([{ internal_sku: "SKU-L", quantity: true }], skus).reason,
  "invalid_quantity", "boolean quantities are not accepted as integers");
assert.equal(normalizeFixedBundleComponents([
  { internal_sku: "SKU-L", quantity: 2147483647 }, { internal_sku: "SKU-M", quantity: 1 },
], skus).reason, "quantity_overflow", "sum is bounded by the domain unit limit");
assert.equal(normalizeFixedBundleComponents([{ internal_sku: "SKU-L", quantity: 1 }], skus).reason,
  "bundle_too_small", "a package representing one physical unit remains a uniform package");
assert.equal(normalizeFixedBundleComponents([{ internal_sku: "SKU-GONE", quantity: 2 }], skus).reason,
  "sku_unavailable", "only currently active product SKU options can be selected");

const shaA = "a".repeat(64);
const shaB = "b".repeat(64);
assert.deepEqual(fixedBundleMediaReadiness(null, []), {
  ready: false, issues: ["missing_hero", "missing_detail"], hero_sha256: null, detail_sha256s: [],
}, "missing photos remain a valid draft state with explicit readiness issues");
assert.deepEqual(fixedBundleMediaReadiness(shaA, [shaB, shaB, "invalid"]), {
  ready: true, issues: [], hero_sha256: shaA, detail_sha256s: [shaB],
}, "media identifiers are validated and duplicate details are collapsed");

const body = fixedBundlePutBody({
  item: { packaging_id: "pkg-fixed", version: 4 }, name: "Blue shirt pair",
  components: mixed.components, heroSha: shaA, detailShas: [shaB],
  expectedRevisionId: "revision-9", baseUnitConfirmed: true,
});
assert.deepEqual(body, {
  packaging_id: "pkg-fixed", kind: "fixed_bundle", name: "Blue shirt pair",
  components: mixed.components, hero_sha256: shaA, detail_sha256s: [shaB],
  expected_version: 4, expected_product_revision_id: "revision-9", base_unit_confirmed: true,
}, "fixed bundle PUT uses the frozen contract and does not send uniform-only fields");
for (const legacyField of ["units_per_sale", "internal_skus", "hero_version_id"]) {
  assert.equal(Object.hasOwn(body, legacyField), false, `${legacyField} is omitted for fixed bundles`);
}
assert.equal(fixedBundlePutBody({ name: "draft", components: mixed.components,
  expectedRevisionId: "revision-9", baseUnitConfirmed: false }).hero_sha256, null,
"the configuration can be saved before photos are assigned");
assert.deepEqual(fixedBundleReadinessSummary({ ready: false, issues: [
  { field: "hero_sha256", reason: "missing_hero" },
  { field: "detail_sha256s", reason: "missing_detail" },
]}), { text: "待补主图、详情图", state: "pending" }, "collapsed rows state missing media readiness without conflating it with active state");
assert.deepEqual(fixedBundleReadinessSummary({ ready: false, issues: [{ field: "components", reason: "stale" }] }),
  { text: "需重新核对", state: "review" }, "unknown readiness issues require review");
assert.deepEqual(fixedBundleReadinessSummary({ ready: true, issues: [] }),
  { text: "发布资料齐备", state: "ready" }, "readiness says materials pass prepublish checks, not that a channel listing was published");
const heroSelected = selectFixedBundleMediaRole({ heroSha: null, detailShas: new Set([shaA, shaB]) }, "hero", shaA, true);
assert.equal(heroSelected.heroSha, shaA);
assert.deepEqual([...heroSelected.detailShas], [shaB], "an image cannot be both hero and detail media");
const detailSelected = selectFixedBundleMediaRole({ heroSha: shaA, detailShas: new Set([shaB]) }, "detail", shaA, true);
assert.equal(detailSelected.heroSha, null, "selecting a detail role clears the same image's hero role");
assert.deepEqual([...detailSelected.detailShas], [shaB, shaA]);
assert.match(galleryUploadErrorText({ error: { details: { reason: "below_min_side" } } }), /短边至少需要 800 像素/);
assert.match(galleryUploadErrorText({ error: { details: { reason: "unsupported_media_format" } } }), /JPEG、PNG 或 WebP/);
assert.match(galleryUploadErrorText({ error: { details: { reason: "too_large" } } }), /20 MiB/);
assert.match(galleryUploadErrorText({ details: { reason: "empty" } }), /文件内容为空/);
assert.equal(galleryUploadErrorText({ error: { details: { reason: "unrecognized_reason" } } }),
  "图片上传失败，请检查图片格式、尺寸或权限后重试。", "unknown upload reasons never show the packaging-save error");
