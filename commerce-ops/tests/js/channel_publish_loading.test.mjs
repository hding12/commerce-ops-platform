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

function buildCategoryRecommendationFlow({ state, selectionRequest, apiFetch, requestRecommendation }) {
  const suggestion = extractFunction("requestAiSuggestion", "\n  async function analyzeRecommendedCategory(");
  const analyzerStart = source.indexOf("  async function analyzeRecommendedCategory(");
  const analyzerEnd = source.indexOf('\n  $("category-search-btn")', analyzerStart);
  const invalidatorStart = source.indexOf("  function invalidateCategorySuggestion(");
  const invalidatorEnd = source.indexOf("\n  function clearCategoryCandidates(", invalidatorStart);
  assert.ok(analyzerStart >= 0 && analyzerEnd > analyzerStart, "could not locate analyzeRecommendedCategory");
  assert.ok(invalidatorStart >= 0 && invalidatorEnd > invalidatorStart, "could not locate invalidateCategorySuggestion");
  const query = { value: "" };
  const terms = { value: "" };
  const host = { hidden: true, children: [], replaceChildren() { this.children = []; }, append(...items) { this.children.push(...items); } };
  const status = { hidden: true, textContent: "", replaceChildren() { this.textContent = ""; } };
  const alerts = [];
  const notices = [];
  const bodies = [];
  const nodes = {
    "category-search-input": query,
    "category-recommendation-terms": terms,
    "ai-suggestion-host": host,
    "category-recommendation-status": status,
  };
  let productSelectionRequest = selectionRequest;
  let categorySuggestionRequest = 0;
  const flow = new Function(
    "state", "$", "apiFetch", "CHANNEL_API", "aiSuggestionBody", "syncCategorySearchControls",
    "clearNode", "el", "requireObject", "appendAiSuggestedCategoryTerms", "button", "alertNode",
    "alertError", "setNotice", "productFactsOf", "requestCategoryRecommendation",
    `let productSelectionRequest = ${selectionRequest};
     let categorySuggestionRequest = 0;
     ${source.slice(invalidatorStart, invalidatorEnd)}
     ${suggestion}
     ${source.slice(analyzerStart, analyzerEnd)}
     return {
       analyzeRecommendedCategory,
       invalidateCategorySuggestion,
       setSelectionRequest(value) { productSelectionRequest = value; },
     };`,
  )(
    state,
    (id) => nodes[id] || null,
    (url, options) => { bodies.push({ url, body: options?.body }); return apiFetch(url, options); },
    { aiSuggestions: () => "/suggestions" },
    (_kind, body) => body,
    () => {},
    (node) => node?.replaceChildren?.(),
    (tag, props = {}) => ({ tag, ...props }),
    (value) => value,
    (suggestions) => { terms.value = [...new Set([...terms.value.split(/\r?\n/), ...suggestions])].filter(Boolean).join("\n"); },
    (label, _className, onClick) => ({ label, onClick }),
    {},
    (_node, message) => alerts.push(message),
    (message) => notices.push(message),
    (workspace) => ({ name: workspace?.product_facts?.find((fact) => fact.field === "name")?.value || "" }),
    requestRecommendation,
  );
  flow.io = { query, terms, host, status, alerts, notices, bodies };
  return flow;
}

test("category recommendation uses formal product name and chains all suggested terms", async () => {
  const state = {
    categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
    targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a",
    workspace: { product_facts: [{ field: "name", value: "Formal product name" }], source_description: "private raw text" },
  };
  let recommendationCalls = 0;
  const flow = buildCategoryRecommendationFlow({
    state,
    selectionRequest: 7,
    apiFetch: async () => ({ suggestions: ["camisa deportiva", "ropa técnica"] }),
    requestRecommendation: async () => { recommendationCalls += 1; },
  });

  await flow.analyzeRecommendedCategory();

  assert.equal(flow.io.query.value, "Formal product name");
  assert.equal(flow.io.bodies[0].body.current, "Formal product name");
  assert.equal(flow.io.terms.value, "camisa deportiva\nropa técnica");
  assert.equal(recommendationCalls, 1);
  assert.equal(flow.io.bodies.some(({ body }) => JSON.stringify(body).includes("private raw text")), false);
});

test("late category suggestion rejection after account switch cannot report error or start a recommendation", async () => {
  const state = {
    categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
    targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a",
    workspace: { product_facts: [{ field: "name", value: "Formal product name" }] },
  };
  let rejectSuggestion;
  let recommendationCalls = 0;
  const flow = buildCategoryRecommendationFlow({
    state,
    selectionRequest: 7,
    apiFetch: () => new Promise((_resolve, reject) => { rejectSuggestion = reject; }),
    requestRecommendation: async () => { recommendationCalls += 1; },
  });

  const pending = flow.analyzeRecommendedCategory();
  state.targetAccountKey = "account-b";
  flow.setSelectionRequest(8);
  flow.invalidateCategorySuggestion();
  rejectSuggestion(new Error("old account request failed"));
  await pending;

  assert.equal(recommendationCalls, 0);
  assert.deepEqual(flow.io.alerts, []);
  assert.equal(flow.io.host.hidden, true);
});

test("late category suggestion resolution after account switch cannot append terms or start a recommendation", async () => {
  const state = {
    categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
    targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a",
    workspace: { product_facts: [{ field: "name", value: "Formal product name" }] },
  };
  let resolveSuggestion;
  let recommendationCalls = 0;
  const flow = buildCategoryRecommendationFlow({
    state,
    selectionRequest: 7,
    apiFetch: () => new Promise((resolve) => { resolveSuggestion = resolve; }),
    requestRecommendation: async () => { recommendationCalls += 1; },
  });

  const pending = flow.analyzeRecommendedCategory();
  state.targetAccountKey = "account-b";
  flow.setSelectionRequest(8);
  flow.invalidateCategorySuggestion();
  resolveSuggestion({ suggestions: ["stale account term"] });
  await pending;

  assert.equal(recommendationCalls, 0);
  assert.equal(flow.io.terms.value, "");
  assert.deepEqual(flow.io.alerts, []);
  assert.equal(flow.io.host.hidden, true);
});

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
    "state", "publishContextLoadRequest", "productSelectionRequest", "CHANNEL_API", "apiFetch", "requireObject",
    "paintPublishedContext", "paintPackagingCards", "paintSteps", "resolvePublishedContext", "selectCategory", "restoreExplicitSizeGrid",
    "clearResolvedSchemaSizeNotice", "setNotice", "requestAiSuggestion", "paintSteps",
    `${body}; return loadPublishedContextForSelection;`,
  )(
    state,
    0,
    productSelectionRequest,
    { publishContext: () => "/context" },
    () => new Promise((resolve) => { resolveFetch = resolve; }),
    (payload) => payload,
    () => {}, () => {}, () => {},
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

test("published context renders safely before an account is selected", () => {
  const start = source.indexOf("  function paintPublishedContext()");
  const end = source.indexOf("\n  function clearPublishedPrefill(", start);
  assert.ok(start >= 0 && end > start, "could not locate paintPublishedContext");
  const host = { children: [], append(node) { this.children.push(node); } };
  const state = { targetAccountKey: "", publishContext: null, publishContextReady: false };
  const body = source.slice(start, end);
  const paint = new Function(
    "state", "$", "clearNode", "el", "publishedSources", "lifecycleZh", "selectPublishedPrefillSource",
    `${body}; return paintPublishedContext;`,
  )(
    state,
    (id) => id === "plan-published-context" ? host : null,
    (node) => { node.children = []; },
    (tag, props) => ({ tag, ...props }),
    () => [],
    (value) => value,
    () => null,
  );

  assert.doesNotThrow(paint);
  assert.match(host.children[0].text, /选择店铺后查看/);
  assert.doesNotMatch(host.children[0].text, /已有 0 个/);
});

test("packaging counts distinguish no shop, pending reads, failed reads, and verified zero", () => {
  const start = source.indexOf("  function packagingPublishedStatus(");
  const end = source.indexOf("\n  function paintPackagingCards(", start);
  assert.ok(start >= 0 && end > start, "could not locate packagingPublishedStatus");
  const status = new Function("state", `${source.slice(start, end)}; return packagingPublishedStatus;`);
  const state = { targetAccountKey: "", accountCheckLoading: false, accountCheckReady: false,
    targetProductKey: "product-a", publishContextReady: false, publishContext: null };
  assert.equal(status(state)(0), "待选店铺");
  state.targetAccountKey = "account-a";
  state.accountCheckLoading = true;
  assert.equal(status(state)(0), "查询中");
  state.accountCheckLoading = false;
  assert.equal(status(state)(0), "未知");
  state.accountCheckReady = true;
  state.publishContext = { unavailable: true };
  state.publishContextReady = true;
  assert.equal(status(state)(0), "未知");
  state.publishContext = { unavailable: false };
  assert.equal(status(state)(0), "0");
});

test("first-step reads expose a loading gate only while a request is active", () => {
  const start = source.indexOf("  function isFirstStepReadPending()");
  const end = source.indexOf("\n  function gotoStep(", start);
  assert.ok(start >= 0 && end > start, "could not locate isFirstStepReadPending");
  const pending = new Function("state", `${source.slice(start, end)}; return isFirstStepReadPending;`);
  const state = { accountCheckLoading: false, productLoading: false, publishContextLoading: false };
  assert.equal(pending(state)(), false);
  state.productLoading = true;
  assert.equal(pending(state)(), true);
  state.productLoading = false;
  state.publishContextLoading = true;
  assert.equal(pending(state)(), true);
  state.publishContextLoading = false;
  assert.equal(pending(state)(), false);
});

test("attribute evidence failure releases wizard navigation when busy state clears", () => {
  const start = source.indexOf("  function syncAttributeAnalysisBusy()");
  const end = source.indexOf("\n  function paintSteps()", start);
  assert.ok(start >= 0 && end > start, "could not locate syncAttributeAnalysisBusy");
  const previous = { disabled: false };
  const next = { disabled: false };
  const state = { step: 2, attributeAnalysisBusy: true, optionalAi: { status: "idle" },
    attributeEvidence: { status: "loading" }, schemaLoadingFor: "" };
  const sync = new Function("state", "$", "isAttributeAnalysisBusy", "isFirstStepReadPending",
    `${source.slice(start, end)}; return syncAttributeAnalysisBusy;`)(
    state,
    (id) => ({ "wizard-prev": previous, "wizard-next": next }[id] || null),
    () => state.attributeAnalysisBusy || state.optionalAi.status === "loading"
      || state.attributeEvidence.status === "loading" || Boolean(state.schemaLoadingFor),
    () => false,
  );
  sync();
  assert.equal(previous.disabled, true);
  assert.equal(next.disabled, true);

  state.attributeAnalysisBusy = false;
  state.attributeEvidence = { status: "error" };
  sync();
  assert.equal(previous.disabled, false);
  assert.equal(next.disabled, false);
});

test("published context resolver failure clears loading, keeps progression gated, and allows retry", async () => {
  const state = {
    accountCheckReady: true, productLoaded: true, targetProductKey: "product-a", targetAccountKey: "account-a",
    publishContext: null, publishContextReady: false, publishContextLoading: false, publishContextFailed: false,
    contentEditVersion: 0, pendingGridRestore: false, step: 1,
  };
  const body = extractFunction("loadPublishedContextForSelection", "\n  function populateProductSelect(");
  const notices = [];
  const load = new Function(
    "state", "publishContextLoadRequest", "productSelectionRequest", "CHANNEL_API", "apiFetch", "requireObject",
    "paintPublishedContext", "paintPackagingCards", "paintSteps", "resolvePublishedContext", "selectCategory",
    "restoreExplicitSizeGrid", "clearResolvedSchemaSizeNotice", "setNotice", "requestAiSuggestion",
    `${body}; return loadPublishedContextForSelection;`,
  )(
    state, 0, 4, { publishContext: () => "/context" }, async () => ({ listings: [], sources: [] }), (payload) => payload,
    () => {}, () => {}, () => {}, async () => { throw new Error("schema read failed"); },
    async () => {}, async () => {}, () => {}, (message) => notices.push(message), async () => {},
  );

  assert.equal(await load(4), false);
  assert.equal(state.publishContextReady, false);
  assert.equal(state.publishContextLoading, false);
  assert.equal(state.publishContextFailed, true);
  assert.match(notices.at(-1), /重新选择店铺后重试/);
  state.publishContextFailed = false;
  const retryState = { ...state, publishContext: null, publishContextReady: false, publishContextLoading: false };
  assert.equal(retryState.publishContextReady, false, "retry begins gated until a fresh matching context resolves");
});

test("packaging change during real context prefill supersedes stale resolution and releases next/save", async () => {
  const state = {
    accountCheckReady: true, productLoaded: true, targetProductKey: "product-a", targetAccountKey: "account-a",
    targetAccount: { channel_account_key: "account-a" }, packagingId: "package-old",
    packagings: [{ packaging_id: "package-new", units_per_sale: 3 }], publishContext: null,
    publishContextReady: false, contentEditVersion: 0, pendingGridRestore: false, planView: null,
    category: null, publishingSourceId: "", publishingSourceExplicit: false, historicalPrefill: null,
    step: 1, planId: "",
  };
  const resolverStart = source.indexOf("  async function resolvePublishedContext(");
  const resolverEnd = source.indexOf("\n  async function applyPublishedSource(", resolverStart);
  const loaderStart = source.indexOf("  async function loadPublishedContextForSelection(");
  const loaderEnd = source.indexOf("\n  function populateProductSelect(", loaderStart);
  const packagingStart = source.indexOf("  function onPackagingChanged(");
  const packagingEnd = source.indexOf("\n  async function onAccountSelected(", packagingStart);
  const sourceRow = { plan: { plan_id: "plan-a", content: { category_id: "category-a" } } };
  const io = { resolveFetch: null, releaseFirstCategoryLoad: null, categoryLoads: 0, apiCalls: 0 };
  const bindings = new Function(
    "state", "io", "CHANNEL_API", "apiFetch", "requireObject", "paintPublishedContext", "paintPackagingCards", "paintSteps", "publishedSources",
    "publishedCategoryIds", "selectPublishedPrefillSource", "selectCategory", "applyPublishedSource",
    "setNotice", "syncSelectionsFromContent", "invalidateOptionalAi", "clearPublishedPrefill",
    "applyPackagingSelection", "refreshPackagingTextPreview", "paintSteps", "restoreExplicitSizeGrid",
    "clearResolvedSchemaSizeNotice", "requestAiSuggestion",
    `let publishingContextRequest = 0;
     let publishContextLoadRequest = 0;
     const productSelectionRequest = 7;
     ${source.slice(resolverStart, resolverEnd)}
     ${source.slice(loaderStart, loaderEnd)}
     ${source.slice(packagingStart, packagingEnd)}
     return {loadPublishedContextForSelection, onPackagingChanged};`,
  )(
    state, io, { publishContext: () => "/context" },
    () => { io.apiCalls++; return new Promise((resolve) => { io.resolveFetch = resolve; }); },
    (payload) => payload, () => {}, () => {}, () => {}, () => [sourceRow], () => ["category-a"], () => sourceRow,
    async (category) => {
      state.category = category;
      if (++io.categoryLoads === 1) await new Promise((resolve) => { io.releaseFirstCategoryLoad = resolve; });
    },
    async () => { state.historicalPrefill = { title: "prefilled" }; },
    () => {}, // setNotice
    () => {}, // syncSelectionsFromContent
    () => {}, // invalidateOptionalAi
    () => { state.historicalPrefill = null; }, // clearPublishedPrefill
    (packaging) => { state.packagingId = packaging?.packaging_id || null; },
    () => {}, // refreshPackagingTextPreview
    () => {}, // paintSteps
    async () => {}, // restoreExplicitSizeGrid
    () => {}, // clearResolvedSchemaSizeNotice
    async () => {}, // requestAiSuggestion
  );
  const firstLoad = bindings.loadPublishedContextForSelection(7);
  io.resolveFetch({ listings: [], sources: [sourceRow] });
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(typeof io.releaseFirstCategoryLoad, "function", "the real resolver is waiting on category schema");
  assert.equal(state.publishContextReady, false);

  const stepStart = source.indexOf("  function currentStepIssue()");
  const stepEnd = source.indexOf("\n  function ensureContentPainted", stepStart);
  const currentStepIssue = new Function("state", `${source.slice(stepStart, stepEnd)}; return currentStepIssue;`)(state);
  assert.match(currentStepIssue(), /正在读取该账号的已发布资料/);
  const draftStart = source.indexOf("  async function ensureDraft()");
  const draftEnd = source.indexOf("\n  function applySavedPlanContent", draftStart);
  const ensureDraft = new Function("state", "currentStepIssue", `${source.slice(draftStart, draftEnd)}; return ensureDraft;`)(
    state, currentStepIssue,
  );
  await assert.rejects(ensureDraft(), /正在读取该账号的已发布资料/);

  bindings.onPackagingChanged("package-new");
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(state.packagingId, "package-new");
  assert.equal(io.apiCalls, 1, "the pending context payload is reused for the new package selection");
  assert.equal(state.publishContextReady, true, "the latest package resolution releases progression");
  assert.equal(currentStepIssue(), "");
  io.releaseFirstCategoryLoad();
  await firstLoad;
  assert.equal(state.publishContextReady, true, "the stale category response cannot close the gate again");
});

