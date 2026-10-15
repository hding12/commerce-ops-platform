import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

const source = fs.readFileSync(new URL("../../src/commerce_ops/web/static/js/channel.js", import.meta.url), "utf8");

function extractFunction(name, nextMarker) {
  const start = source.indexOf(`  async function ${name}(`);
  const end = source.indexOf(nextMarker, start);
  assert.ok(start >= 0 && end > start, `could not locate ${name}`);
  return source.slice(start, end);
}

test("packaging can be selected while published context is pending; next remains gated", async () => {
  const state = {
    accountCheckReady: true, productLoaded: true, targetProductKey: "product-a", targetAccountKey: "account-a",
    targetAccount: { channel_account_key: "account-a" },
    packagingId: "package-a", publishContext: null, publishContextReady: false,
    contentEditVersion: 0, pendingGridRestore: false, planView: null, category: null,
    step: 1,
  };
  const productSelectionRequest = 3;
  let resolveFetch;
  let resolvePrefill;
  const body = extractFunction("loadPublishedContextForSelection", "\n  function populateProductSelect(");
  const load = new Function(
    "state", "publishingContextRequest", "productSelectionRequest", "CHANNEL_API", "apiFetch", "requireObject",
    "paintPublishedContext", "resolvePublishedContext", "selectCategory", "restoreExplicitSizeGrid",
    "clearResolvedSchemaSizeNotice", "setNotice", "requestAiSuggestion", "paintSteps",
    `${body}; return loadPublishedContextForSelection;`,
  )(
    state,
    0,
    productSelectionRequest,
    { publishContext: () => "/context" },
    () => new Promise((resolve) => { resolveFetch = resolve; }),
    (payload) => payload,
    () => {},
    () => new Promise((resolve) => { resolvePrefill = resolve; }),
    async () => {}, async () => {}, () => {}, () => {}, () => {}, () => {},
  );
  const pending = load(productSelectionRequest);
  assert.equal(state.packagingId, "package-a", "the packaging choice stays available during the independent context read");
  assert.equal(state.publishContextReady, false);
  const stepBodyStart = source.indexOf("  function currentStepIssue()");
  const stepBodyEnd = source.indexOf("\n  function ensureContentPainted", stepBodyStart);
  const currentStepIssue = new Function("state", `${source.slice(stepBodyStart, stepBodyEnd)}; return currentStepIssue;`)(state);
  assert.match(currentStepIssue(), /正在读取该账号的已发布资料/);
  resolveFetch({ listings: [], sources: [] });
  await Promise.resolve();
  assert.equal(state.publishContextReady, false, "next/save remain blocked until prefill resolution finishes");
  resolvePrefill();
  assert.equal(await pending, true);
  assert.equal(state.publishContextReady, true);
});

test("only a successfully applied matching packaging source skips automatic attribute AI", () => {
  const start = source.indexOf("  function hasCurrentCategoryPublishedSource()");
  const end = source.indexOf("\n  function paintPublishedContext()", start);
  const body = source.slice(start, end);
  const sourceRow = { plan: { plan_id: "plan-a", content: { category_id: "category-a" } } };
  const check = new Function("state", "publishedSources", `${body}; return hasCurrentCategoryPublishedSource;`);
  const state = {
    category: { category_id: "category-a" }, publishingSourceId: "plan-a", historicalPrefill: { title: "prefilled" },
    packagingId: null,
  };
  assert.equal(check(state, () => [sourceRow])(), false, "single-item publish retains automatic AI assistance");
  state.packagingId = "package-a";
  assert.equal(check(state, () => [sourceRow])(), true, "successful matching packaging prefill can skip automatic AI");
  state.historicalPrefill = null;
  assert.equal(check(state, () => [sourceRow])(), false, "a merely available historical source is not enough");
});

