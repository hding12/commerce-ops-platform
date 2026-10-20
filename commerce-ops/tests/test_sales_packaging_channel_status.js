const assert = require("node:assert/strict");
const {
  indexPackagingListings,
  listingQueryState,
  runWithConcurrency,
  translateChannelStatus,
  summarizeListingStatuses,
  carryListingQueryStates,
  resolveDisclosureOpen,
} = require("../src/commerce_ops/web/static/js/sales_packaging.js");

const items = [
  { packaging_id: "pkg-blue-3", kind: "uniform", units_per_sale: 3, version: 5 },
  { packaging_id: "bundle-blue", kind: "fixed_bundle", units_per_sale: 3, version: 8 },
  { packaging_id: "pkg-other-3", kind: "uniform", units_per_sale: 3, version: 1 },
];
const visibleAccounts = [
  { channel_account_key: "store-a", display_name: "Store A", status: "enabled" },
  { channel_account_key: "store-b", display_name: "Store B", status: "enabled" },
  { channel_account_key: "store-c", display_name: "Store C", status: "disabled" },
];
const listings = [
  { listing_key: "a-one", channel_account_key: "store-a", external_listing_id: "EXT-A1", lifecycle_status: "active", frozen_packaging: { packaging_id: "pkg-blue-3", packaging_version: 4, kind: "uniform" } },
  { listing_key: "a-two", channel_account_key: "store-a", external_listing_id: "EXT-A2", lifecycle_status: "stopped", frozen_packaging: { packaging_id: "pkg-blue-3", packaging_version: 5, kind: "uniform" } },
  { listing_key: "b-paused", channel_account_key: "store-b", external_listing_id: "EXT-B", lifecycle_status: "active", frozen_packaging: { packaging_id: "pkg-blue-3", packaging_version: 5, kind: "uniform" } },
  { listing_key: "deleted", channel_account_key: "store-c", external_listing_id: "EXT-C", lifecycle_status: "external_deleted", frozen_packaging: { packaging_id: "pkg-blue-3", packaging_version: 5, kind: "uniform" } },
  { listing_key: "same-units-other-id", channel_account_key: "store-b", external_listing_id: "EXT-D", lifecycle_status: "active", frozen_packaging: { packaging_id: "pkg-other-3", packaging_version: 1, kind: "uniform" } },
  { listing_key: "wrong-kind", channel_account_key: "store-b", external_listing_id: "EXT-E", lifecycle_status: "active", frozen_packaging: { packaging_id: "pkg-blue-3", packaging_version: 5, kind: "fixed_bundle" } },
  { listing_key: "bundle-one", channel_account_key: "store-b", external_listing_id: "EXT-F", lifecycle_status: "active", frozen_packaging: { packaging_id: "bundle-blue", packaging_version: 7, kind: "fixed_bundle" } },
  { listing_key: "missing-evidence", channel_account_key: "store-c", external_listing_id: "EXT-G", lifecycle_status: "active" },
];

const indexed = indexPackagingListings(items, { visible_accounts: visibleAccounts, listings });
assert.equal(resolveDisclosureOpen(undefined, true), true, "channel account status opens when its package row is expanded");
assert.equal(resolveDisclosureOpen(false, true), false, "a user-collapsed channel status disclosure stays collapsed after refresh");
const uniform = indexed.byPackagingId.get("pkg-blue-3");
assert.equal(indexed.visibleAccounts.length, 3, "denominator uses all and only visible connected accounts");
assert.equal(uniform.links.size, 2, "duplicate links on one account count once; deleted history is excluded");
assert.deepEqual(uniform.links.get("store-a").map((row) => row.packagingVersion), [4, 5], "published versions stay attached to their frozen package identity");
assert.equal(uniform.links.get("store-b")[0].listing.listing_key, "b-paused");
assert.equal(uniform.deleted.length, 1, "deleted facts remain available for collapsed history");
assert.equal(indexed.byPackagingId.get("pkg-other-3").links.size, 1, "same unit count never aliases a different packaging_id");
assert.equal(indexed.byPackagingId.get("bundle-blue").links.get("store-b")[0].packagingVersion, 7, "fixed bundle identity and historical version are preserved");
assert.equal(indexed.byPackagingId.get("bundle-blue").links.has("store-c"), false, "listing without package evidence is not guessed into a bundle");
assert.equal(indexed.unattributedAccounts.has("store-c"), true, "a legacy link without package evidence prevents a false unpublished/zero claim");

assert.deepEqual(listingQueryState({ query: { query_status: "succeeded", snapshot_is_stale: false, snapshot: { values: { channel_status: "paused" } } } }),
  { state: "暂停", raw: "paused", stale: false }, "a current paused state remains distinct from a failed or unpublished link");
assert.deepEqual(listingQueryState({ query: { query_status: "failed", snapshot_is_stale: true, snapshot: { values: { channel_status: "active" } } } }),
  { state: "在线", raw: "active", stale: true }, "known historical facts survive while marked stale");
assert.deepEqual(listingQueryState({ query: { query_status: "failed", snapshot: null } }),
  { state: "unknown", raw: null, stale: true }, "failure without a snapshot stays unknown instead of looking unpublished");
assert.deepEqual(listingQueryState({ query: { query_status: "succeeded", snapshot: null } }),
  { state: "unknown", raw: null, stale: true }, "a malformed or empty success cannot masquerade as a known online state");
assert.equal(translateChannelStatus("closed"), "已关闭", "a closed listing is not mislabeled as published-now");
assert.equal(translateChannelStatus("under_review"), "审核中", "review state is shown explicitly");
assert.equal(translateChannelStatus("inactive"), "未激活", "inactive state is shown explicitly");
assert.equal(listingQueryState({ query: { query_status: "succeeded", snapshot: { values: { channel_status: "new_platform_state" } } } }).raw,
  "new_platform_state", "unrecognized platform status is preserved for a transparent unknown label");
assert.deepEqual(summarizeListingStatuses([
  { queryState: listingQueryState({ query: { query_status: "succeeded", snapshot: { values: { channel_status: "active" } } } }) },
  { queryState: listingQueryState({ query: { query_status: "succeeded", snapshot: { values: { channel_status: "paused" } } } }) },
]), { paused: true, unknown: false, stale: false, knownStates: ["在线", "暂停"] },
"a paused listing does not hide another active listing on the same account");
const nextIndex = indexPackagingListings(items, { visible_accounts: visibleAccounts, listings });
uniform.links.get("store-a")[0].queryState = { state: "在线", raw: "active", stale: false };
carryListingQueryStates(nextIndex, indexed);
assert.deepEqual(nextIndex.byPackagingId.get("pkg-blue-3").links.get("store-a")[0].queryState,
  { state: "在线", raw: "active", stale: true }, "a refresh keeps the last known live status marked stale while it rechecks");

(async () => {
  let active = 0;
  let maximum = 0;
  const values = await runWithConcurrency([0, 1, 2, 3, 4, 5, 6], 3, async (value) => {
    active += 1;
    maximum = Math.max(maximum, active);
    await new Promise((resolve) => setTimeout(resolve, 2));
    active -= 1;
    if (value === 4) throw new Error("synthetic query failure");
    return value * 2;
  });
  assert.equal(maximum, 3, "automatic live queries are limited to three in flight");
  assert.equal(values[3], 6);
  assert.match(values[4].error.message, /synthetic query failure/);
  assert.equal(values[6], 12);
  console.log("sales packaging channel status behavior ok");
})().catch((error) => { console.error(error); process.exitCode = 1; });

const migrated = (kind, packagingId, version = 1) => ({
  listing_key: `m-${kind}`, channel_account_key: 'store-a', external_listing_id: `EXT-${kind}`,
  members: [{member_key: 'm1'}],
  frozen_packaging: {packaging_id:'pkg-other-3', packaging_version:1, kind:'uniform'},
  effective_members: [{member_key:'m1', target_kind:kind, packaging_id:packagingId,
    packaging_version:version, units_per_sale:kind === 'single' ? 1 : 3}],
});
const current = indexPackagingListings(items, {visible_accounts:visibleAccounts, listings:[
  migrated('fixed_bundle','bundle-blue'), migrated('uniform','pkg-blue-3'), migrated('single',null,null),
]});
assert.equal(current.unattributedAccounts.size,0);
assert.equal(current.byPackagingId.get('bundle-blue').links.get('store-a').length,1);
assert.equal(current.byPackagingId.get('pkg-blue-3').links.get('store-a').length,1);
assert.equal(current.byPackagingId.get('pkg-other-3').links.size,0,'old frozen package is not current attribution');
const partial=migrated('fixed_bundle','bundle-blue');partial.members.push({member_key:'m2'});
assert.equal(indexPackagingListings(items,{visible_accounts:visibleAccounts,listings:[partial]}).unattributedAccounts.size,1);
const single={listing_key:'single',channel_account_key:'store-a',external_listing_id:'EXT-single',members:[{member_key:'s'}],frozen_plan_members:[{packaging_kind:'single',units_per_sale:1}]};
assert.equal(indexPackagingListings(items,{visible_accounts:visibleAccounts,listings:[single]}).unattributedAccounts.size,0);
