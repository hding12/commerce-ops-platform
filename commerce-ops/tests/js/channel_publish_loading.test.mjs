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
    "alertError", "setNotice", "productFactsOf", "clearAiSuggestedCategoryTerms", "requestCategoryRecommendation",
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
    (suggestions) => {
      const existing = terms.value.split(/\r?\n/).filter(Boolean);
      const seen = new Set(existing.map((item) => item.toLocaleLowerCase()));
      const appended = suggestions.filter((item) => !seen.has(item.toLocaleLowerCase()));
      terms.value = [...existing, ...appended].join("\n");
      state.categoryRecommendationAiTerms = [...(state.categoryRecommendationAiTerms || []), ...appended];
    },
    (label, _className, onClick) => ({ label, onClick }),
    {},
    (_node, message) => alerts.push(message),
    (message) => notices.push(message),
    (workspace) => ({ name: workspace?.product_facts?.find((fact) => fact.field === "name")?.value || "" }),
    () => {
      const tracked = new Set((state.categoryRecommendationAiTerms || []).map((item) => item.toLocaleLowerCase()));
      terms.value = terms.value.split(/\r?\n/).filter((item) => !tracked.has(item.trim().toLocaleLowerCase())).join("\n");
      state.categoryRecommendationAiTerms = [];
    },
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

test("repeated category suggestion replaces unchanged AI terms without dropping user terms", async () => {
  const state = {
    categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
    targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a",
    categoryRecommendationAiTerms: [],
    workspace: { product_facts: [{ field: "name", value: "Formal product name" }] },
  };
  let call = 0;
  const flow = buildCategoryRecommendationFlow({
    state,
    selectionRequest: 7,
    apiFetch: async () => ({ suggestions: [++call === 1 ? "first phrase" : "second phrase"] }),
    requestRecommendation: async () => {},
  });

  await flow.analyzeRecommendedCategory();
  flow.io.terms.value += "\nuser keyword";
  await flow.analyzeRecommendedCategory();

  assert.equal(flow.io.terms.value, "user keyword\nsecond phrase");
  assert.deepEqual(state.categoryRecommendationAiTerms, ["second phrase"]);
});

function categoryBatchHelpers() {
  const mergeStart = source.indexOf("export function mergeCategorySearchTerms(");
  const mergeEnd = source.indexOf("\nconst CATEGORY_SEARCH_FAILURE_LABELS", mergeStart);
  const helperStart = source.indexOf("function normalizeCategoryRecommendationTerms(");
  const helperEnd = source.indexOf("\nexport function categoryRecommendationBody", helperStart);
  assert.ok(mergeStart >= 0 && mergeEnd > mergeStart);
  assert.ok(helperStart >= 0 && helperEnd > helperStart);
  const merge = source.slice(mergeStart, mergeEnd).replace("export function", "function");
  const helpers = source.slice(helperStart, helperEnd).replaceAll("export function", "function");
  return new Function(`${merge}\n${helpers}\nreturn { normalizeCategoryRecommendationTerms, categoryRecommendationBatches, mergeCategoryRecommendationBatchResults };`)();
}

function buildRecommendationRequestFlow({ state, apiFetch, recoverRevisionDrift = async () => false }) {
  const start = source.indexOf("  async function requestCategoryRecommendation(");
  const end = source.indexOf("\n  async function confirmParisRecommendation(", start);
  const helperStart = source.indexOf("function normalizeCategoryRecommendationTerms(");
  const helperEnd = source.indexOf("\nexport function categoryRecommendationBody", helperStart);
  const mergeStart = source.indexOf("export function mergeCategorySearchTerms(");
  const mergeEnd = source.indexOf("\nconst CATEGORY_SEARCH_FAILURE_LABELS", mergeStart);
  assert.ok(start >= 0 && end > start, "could not locate requestCategoryRecommendation");
  const merge = source.slice(mergeStart, mergeEnd).replace("export function", "function");
  const helpers = source.slice(helperStart, helperEnd).replaceAll("export function", "function");
  const stopStart = source.indexOf("function categoryRecommendationRequestMustStop(");
  const stopEnd = source.indexOf("\nfunction categoryRecommendationSafeApiMessage(", stopStart);
  const messageStart = stopEnd + 1;
  const messageEnd = source.indexOf("\nfunction mergeCategoryRecommendationBatchResults(", messageStart);
  const requestHelpers = source.slice(stopStart, messageEnd).replaceAll("export function", "function");
  assert.ok(stopStart >= 0 && stopEnd > stopStart && messageEnd > messageStart);
  const request = source.slice(start, end);
  const fields = {
    "category-search-input": { value: "polera mujer sin mangas" },
    "category-recommendation-terms": { value: Array.from({ length: 12 }, (_, index) => `term-${index}`).join("\n") },
    "category-recommendation-loading": { hidden: true },
    "category-recommendation-status": { hidden: true, textContent: "", children: [], append(...items) { this.children.push(...items); } },
    "category-recommendation-result": { hidden: true, textContent: "", replaceChildren() { this.textContent = ""; } },
    "category-recommendation-search-results": { hidden: true, textContent: "", replaceChildren() { this.textContent = ""; } },
    "category-candidates": { querySelector: () => null },
  };
  let recommendationRequest = 0;
  const painted = [];
  const notices = [];
  const run = new Function(
    "state", "$", "apiFetch", "CHANNEL_API", "categoryRecommendationBody", "requireObject",
    "isOpaqueToken", "isParisTarget", "paintCategoryRecommendation", "syncCategorySearchControls",
    "setNotice", "clearNode", "button", "recoverRevisionDrift",
    `let categoryRecommendationRequest = 0;
     ${requestHelpers}
     ${merge}
     ${helpers}
     ${request}
     return requestCategoryRecommendation;`,
  )(
    state, (id) => fields[id] || null, apiFetch,
    { categoryRecommendation: () => "/category-recommendation" },
    ({ channel_account_key, product_key, source_revision_id, search_terms }) => {
      if (search_terms.length > 12) throw new Error("too many");
      return { channel_account_key, product_key, source_revision_id, search_terms };
    }, (payload) => payload, (value) => typeof value === "string" && value.length > 0,
    () => false, (data) => painted.push(data), () => {}, (message) => notices.push(message),
    (node) => { if (node) { node.textContent = ""; node.children = []; } },
    (label, _className, onClick) => ({ label, onClick }), recoverRevisionDrift,
  );
  return { run, fields, painted, notices };
}

test("category recommendation partitions every full phrase into batches of at most twelve", () => {
  const helpers = categoryBatchHelpers();
  const terms = helpers.normalizeCategoryRecommendationTerms([
    "polera mujer sin mangas", ...Array.from({ length: 24 }, (_, index) => `term-${index}`),
    " POLERA MUJER SIN MANGAS ",
  ]);
  const batches = helpers.categoryRecommendationBatches(terms);

  assert.deepEqual(batches.map((batch) => batch.length), [12, 12, 1]);
  assert.equal(batches.flat().length, 25);
  assert.equal(batches.flat()[0], "polera mujer sin mangas");
  assert.equal(batches.flat().filter((term) => term.toLocaleLowerCase() === "polera mujer sin mangas").length, 1);
});

test("workspace Revision wins over a stale catalog summary", () => {
  const start = source.indexOf("export function channelSourceRevision(");
  const end = source.indexOf("\nfunction categoryRecommendationRequestMustStop(", start);
  assert.ok(start >= 0 && end > start);
  const choose = new Function(`${source.slice(start, end).replaceAll("export function", "function")}\nreturn channelSourceRevision;`)();
  assert.equal(choose("workspace-rev-new", "catalog-rev-old"), "workspace-rev-new");
  assert.equal(choose("", "catalog-rev-old"), "catalog-rev-old");
});

test("refresh conflict checks preserve the existing SKU, packaging, and hero when they remain current", () => {
  const start = source.indexOf("export function channelRevisionRecoveryConflict(");
  const end = source.indexOf("\nfunction categoryRecommendationRequestMustStop(", start);
  assert.ok(start >= 0 && end > start);
  const check = new Function(`${source.slice(start, end).replaceAll("export function", "function")}\nreturn channelRevisionRecoveryConflict;`)();
  const current = { selected: [{ internal_sku: "sku-a" }], options: [{ internal_sku: "sku-a" }],
    packagingId: "pack-a", packagingVersion: 2, packagings: [{ packaging_id: "pack-a", version: 2 }],
    heroRef: "hero-a", heroes: [{ version_id: "hero-a" }] };
  assert.equal(check(current), "");
  assert.match(check({ ...current, options: [] }), /sku-a/);
  assert.match(check({ ...current, packagings: [] }), /销售包装已更新或停用/);
  assert.match(check({ ...current, heroes: [] }), /主图版本已不可用/);
  assert.deepEqual(current.selected, [{ internal_sku: "sku-a" }], "validation does not mutate the user's selection");
});

test("revision recovery retains manual values for active SKU rows and drops stale AI values", () => {
  const start = source.indexOf("export function channelRevisionRecoveryManualVariationAttributes(");
  const end = source.indexOf("\nfunction categoryRecommendationRequestMustStop(", start);
  assert.ok(start >= 0 && end > start);
  const keepManual = new Function(`${source.slice(start, end).replaceAll("export function", "function")}\nreturn channelRevisionRecoveryManualVariationAttributes;`)();
  const values = { "sku-a": { COLOR: "Azul", SIZE: "M" }, "sku-gone": { COLOR: "Rojo" } };
  const sources = { "sku-a": { COLOR: "manual", SIZE: "ai" }, "sku-gone": { COLOR: "manual" } };
  assert.deepEqual(keepManual(values, sources, [{ internal_sku: "sku-a" }]), { "sku-a": { COLOR: "Azul" } });
});

test("category recommendation sends all user keywords serially in twelve-word requests", async () => {
  const state = {
    categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
    targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a", planView: null,
  };
  const bodies = [];
  let inFlight = 0;
  let maxInFlight = 0;
  const flow = buildRecommendationRequestFlow({ state, apiFetch: async (_url, { body }) => {
    bodies.push(body);
    inFlight += 1;
    maxInFlight = Math.max(maxInFlight, inFlight);
    await Promise.resolve();
    inFlight -= 1;
    return { source_revision_id: "rev-a", candidates: [], search_results: body.search_terms.map((search_term) => ({ search_term, status: "success" })),
      recommendation: { recommended_category_id: null, reason: "No verified candidates", uncertainties: [] } };
  } });

  await flow.run();

  assert.deepEqual(bodies.map((body) => body.search_terms.length), [12, 1]);
  assert.equal(bodies.flatMap((body) => body.search_terms).length, 13);
  assert.equal(bodies[0].search_terms[0], "polera mujer sin mangas");
  assert.equal(maxInFlight, 1);
  assert.equal(flow.painted.length, 1);
});

test("authentication, CSRF, and network failures stop later batches and list unexecuted keywords", async () => {
  for (const details of [
    { code: "forbidden", reason: "ai_invoke_required", message: "当前账号无权调用类目推荐" },
    { code: "csrf_refreshed", reason: "csrf_refreshed", message: "页面安全令牌已更新，请再次点击。" },
    { code: "csrf_refresh_failed", reason: "csrf_refresh_failed", message: "页面安全令牌更新失败，请刷新。" },
    { code: "http_401", reason: "http_401", message: "登录已失效，请重新登录。" },
    { code: "http_403", reason: "http_403", message: "当前账号无权执行此操作。" },
    { code: "network_error", reason: "network_error", message: "无法连接服务，请检查网络后重试" },
    { code: "http_502", reason: "http_502", message: "服务暂不可用，请稍后重试。" },
    { code: "http_503", reason: "http_503", message: "服务暂不可用，请稍后重试。" },
    { code: "http_504", reason: "http_504", message: "服务暂不可用，请稍后重试。" },
  ]) {
    const state = {
      categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
      targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a", planView: null,
    };
    let calls = 0;
    const flow = buildRecommendationRequestFlow({ state, apiFetch: async () => {
      calls += 1;
      throw Object.assign(new Error(details.message), { code: details.code, reason: details.reason });
    } });

    await flow.run();

    assert.equal(calls, 1, `${details.code} should stop later batches`);
    assert.equal(flow.painted[0].stopped_early, true);
    assert.deepEqual(flow.painted[0].not_run_terms, ["term-11"]);
    assert.match(flow.fields["category-recommendation-status"].textContent, /后续 1 个关键词未执行：term-11/);
    assert.ok(flow.fields["category-recommendation-status"].textContent.includes(details.message));
  }
});

test("invalid product facts stop recommendation batches and show a safe actionable message", async () => {
  for (const details of [
    { field: "description", limit: 2_000, actual_length: 2_321,
      expected: /商品资料无法用于推荐：字段“description”超过支持长度（上限 2,000 字符）；请联系管理员处理/ },
    { field: "description",
      expected: /商品资料无法用于推荐：字段“description”结构或内容不符合支持范围；请联系管理员处理/ },
    { expected: /商品资料无法用于推荐：商品事实结构或总上下文超出支持范围；请联系管理员处理/ },
    { field: "secret.text", limit: 2_000,
      expected: /商品资料无法用于推荐：商品事实结构或总上下文超出支持范围；请联系管理员处理/ },
  ]) {
    const state = {
      categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
      targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a", planView: null,
    };
    let calls = 0;
    const fields = {
      "category-search-input": { value: "polera mujer sin mangas" },
      "category-recommendation-terms": { value: Array.from({ length: 12 }, (_, index) => `term-${index}`).join("\n") },
    };
    const flow = buildRecommendationRequestFlow({ state, apiFetch: async () => {
      calls += 1;
      throw Object.assign(new Error("PRIVATE FACT TEXT MUST NOT APPEAR"), {
        code: "invalid_state", reason: "input_context_invalid", ...details,
      });
    } });

    await flow.run();

    assert.equal(calls, 1, "invalid product facts must stop later keyword batches");
    assert.equal(flow.painted.length, 0, "invalid input must not paint partial official results or a category suggestion");
    assert.match(flow.fields["category-recommendation-status"].textContent, details.expected);
    assert.doesNotMatch(flow.fields["category-recommendation-status"].textContent, /PRIVATE FACT TEXT/);
    assert.equal(flow.fields["category-recommendation-terms"].value, Array.from({ length: 12 }, (_, index) => `term-${index}`).join("\n"));
    assert.equal(flow.fields["category-search-input"].value, "polera mujer sin mangas");
  }
});

test("revision drift stops recommendation batches and exposes the explicit recovery action", async () => {
  const state = {
    categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
    targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-old", planView: null,
  };
  let calls = 0;
  let recoveries = 0;
  const flow = buildRecommendationRequestFlow({ state, recoverRevisionDrift: async () => { recoveries += 1; return true; }, apiFetch: async () => {
    calls += 1;
    throw Object.assign(new Error("资料已变化"), { code: "invalid_state", reason: "revision_drift" });
  } });

  await flow.run();

  assert.equal(calls, 1);
  assert.equal(flow.painted.length, 0, "revision drift must not render a misleading empty recommendation");
  assert.match(flow.fields["category-recommendation-status"].textContent, /商品资料已更新/);
  assert.equal(flow.fields["category-recommendation-status"].children[0].label, "更新资料并继续推荐");
  await flow.fields["category-recommendation-status"].children[0].onClick();
  assert.equal(recoveries, 1);
  assert.equal(flow.fields["category-recommendation-terms"].value, Array.from({ length: 12 }, (_, index) => `term-${index}`).join("\n"));
});

test("ordinary category batch errors continue and single-batch metadata stays intact", async () => {
  const state = {
    categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
    targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a", planView: null,
  };
  let calls = 0;
  const flow = buildRecommendationRequestFlow({ state, apiFetch: async (_url, { body }) => {
    calls += 1;
    if (calls === 1) throw Object.assign(new Error("关键词查询暂不可用"), { code: "channel_unavailable", reason: "search_failed" });
    return { source_revision_id: "rev-a", candidates: [], search_results: body.search_terms.map((search_term) => ({ search_term, status: "success" })),
      recommendation: { recommended_category_id: null, reason: "No verified candidates", uncertainties: [] } };
  } });

  await flow.run();
  assert.equal(calls, 2);
  assert.deepEqual(flow.painted[0].batch_error_messages, ["关键词查询暂不可用"]);

  const singleState = { ...state, categoryRecommendationBusy: false };
  const single = buildRecommendationRequestFlow({ state: singleState, apiFetch: async () => ({
    source_revision_id: "rev-a", candidates: [], search_results: [{ search_term: "polera mujer sin mangas", status: "success" }],
    recommendation: { recommended_category_id: null, reason: "No verified candidates", uncertainties: [] },
    ai_run: { run_id: "run-123", profile_key: "category-profile" }, tracking_extension: { retained: true },
  }) });
  single.fields["category-recommendation-terms"].value = "";
  await single.run();
  assert.deepEqual(single.painted[0].ai_run, { run_id: "run-123", profile_key: "category-profile" });
  assert.deepEqual(single.painted[0].tracking_extension, { retained: true });
});

test("late category batch after account switch cannot paint results or start another batch", async () => {
  const state = {
    categorySearchBusy: false, categoryRecommendationBusy: false, categorySearchTermSuggestionBusy: false,
    targetAccountKey: "account-a", targetProductKey: "product-a", targetRevision: "rev-a", planView: null,
  };
  let calls = 0;
  const flow = buildRecommendationRequestFlow({ state, apiFetch: async (_url, { body }) => {
    calls += 1;
    state.targetAccountKey = "account-b";
    return { source_revision_id: "rev-a", candidates: [], search_results: body.search_terms.map((search_term) => ({ search_term, status: "success" })),
      recommendation: { recommended_category_id: null, reason: "No verified candidates", uncertainties: [] } };
  } });

  await flow.run();

  assert.equal(calls, 1);
  assert.equal(flow.painted.length, 0);
});

test("category recommendation batch results merge sources and fail closed on disagreement or partial failure", () => {
  const { mergeCategoryRecommendationBatchResults: merge } = categoryBatchHelpers();
  const candidate = { category_id: "CAT-1", name: "Poleras", path_status: "verified",
    path_from_root: [{ id: "ROOT", name: "Ropa" }, { id: "CAT-1", name: "Poleras" }] };
  const success = (term, id = "CAT-1") => ({ status: "success", terms: [term], data: {
    source_revision_id: "rev-a", candidates: [{ ...candidate, source_search_terms: [term] }],
    search_results: [{ search_term: term, status: "success" }],
    recommendation: { recommended_category_id: id, reason: `reason ${id}`, uncertainties: [] },
  } });
  const consistent = merge([success("term-a"), success("term-b")], "rev-a", false);
  assert.equal(consistent.recommendation.recommended_category_id, "CAT-1");
  assert.deepEqual(consistent.candidates[0].source_search_terms, ["term-a", "term-b"]);

  const disagreement = merge([success("term-a"), success("term-b", "CAT-2")], "rev-a", false);
  assert.equal(disagreement.recommendation.recommended_category_id, null);
  assert.match(disagreement.recommendation.reason, /不一致/);

  const partial = merge([success("term-a"), { status: "failed", terms: ["term-b", "term-c"] }], "rev-a", false);
  assert.equal(partial.failed_batch_count, 1);
  assert.equal(partial.recommendation.recommended_category_id, null);
  assert.deepEqual(partial.search_results.slice(-2).map((row) => row.status), ["failed", "failed"]);
  assert.deepEqual(partial.candidates[0].source_search_terms, ["term-a"]);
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
    contentEditVersion: 0, pendingGridRestore: false, planView: null, category: null, title: "",
    step: 1,
  };
  const productSelectionRequest = 3;
  let resolveFetch;
  let resolvePrefill;
  const body = extractFunction("loadPublishedContextForSelection", "\n  function populateProductSelect(");
  const load = new Function(
    "state", "publishContextLoadRequest", "productSelectionRequest", "CHANNEL_API", "apiFetch", "requireObject",
    "paintPublishedContext", "paintPackagingCards", "paintSteps", "resolvePublishedContext", "selectCategory", "restoreExplicitSizeGrid",
    "clearResolvedSchemaSizeNotice", "setNotice", "requestAiSuggestion", "maybeAutoGenerateListingCopy", "paintSteps",
    `${body}; return loadPublishedContextForSelection;`,
  )(
    state,
    0,
    productSelectionRequest,
    { publishContext: () => "/context" },
    () => new Promise((resolve) => { resolveFetch = resolve; }),
    (payload) => payload,
    () => {}, () => {}, () => {},
    () => { state.title = "历史文案覆盖"; return new Promise((resolve) => { resolvePrefill = resolve; }); },
    async () => {}, async () => {}, () => {}, () => {}, () => {}, () => {}, () => {},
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

  state.publishContextReady = false;
  state.publishContext = null;
  state.title = "Título conservado prueba";
  const refreshAfterRevision = load(productSelectionRequest);
  state.contentEditVersion += 1;
  resolveFetch({ listings: [], sources: [] });
  assert.equal(await refreshAfterRevision, true);
  assert.equal(state.title, "Título conservado prueba", "a late history refresh must not replace text entered by the user");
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
  const pending = new Function("state", "isParisTarget", `${source.slice(start, end)}; return isFirstStepReadPending;`);
  const state = { accountCheckLoading: false, productLoading: false, publishContextLoading: false };
  assert.equal(pending(state, () => false)(), false);
  state.productLoading = true;
  assert.equal(pending(state, () => false)(), true);
  state.productLoading = false;
  state.publishContextLoading = true;
  assert.equal(pending(state, () => false)(), true);
  state.publishContextLoading = false;
  assert.equal(pending(state, () => false)(), false);
  state.parisMeasurementsStatus = "loading";
  assert.equal(pending(state, () => true)(), true);
});

test("local publish recovery reapplies Paris measurement text after restoring saved description", async () => {
  const start = source.indexOf("  async function restorePublishRecoverySettled() {");
  const end = source.indexOf("\n  async function recoverRevisionDrift()", start);
  assert.ok(start >= 0 && end > start, "could not locate settled local recovery wrapper");
  let applied = 0, brandPrefilled = 0, notice = "";
  const restore = new Function("restorePublishRecovery", "applyParisMeasurementDescription", "isParisTarget",
    "state", "setNotice", "prefillParisBrand", "paintCategoryAttributes", "$", `let recoveryRestoreSettled = false; ${source.slice(start, end)}; return {
      restore: restorePublishRecoverySettled, get settled() { return recoveryRestoreSettled; },
    };`)(async () => true, () => { applied++; }, () => true,
      { parisMeasurementsStatus: "error", parisMeasurementsError: "synthetic failure" }, (message) => { notice = message; }, () => { brandPrefilled++; }, () => {}, () => null);
  assert.equal(await restore.restore(), true);
  assert.equal(restore.settled, true);
  assert.equal(applied, 1);
  assert.equal(brandPrefilled, 1);
  assert.match(notice, /尺码测量读取失败/);
});

test("attribute evidence failure releases wizard navigation when busy state clears", () => {
  const start = source.indexOf("  function syncAttributeAnalysisBusy()");
  const end = source.indexOf("\n  function paintSteps()", start);
  assert.ok(start >= 0 && end > start, "could not locate syncAttributeAnalysisBusy");
  const previous = { disabled: false };
  const next = { disabled: false };
  const state = { step: 2, attributeAnalysisBusy: true, optionalAi: { status: "idle" },
    attributeEvidence: { status: "loading" }, schemaLoadingFor: "" };
  const sync = new Function("state", "$", "isAttributeAnalysisBusy", "isFirstStepReadPending", "isListingCopyBusy",
    `${source.slice(start, end)}; return syncAttributeAnalysisBusy;`)(
    state,
    (id) => ({ "wizard-prev": previous, "wizard-next": next }[id] || null),
    () => state.attributeAnalysisBusy || state.optionalAi.status === "loading"
      || state.attributeEvidence.status === "loading" || Boolean(state.schemaLoadingFor),
    () => false, () => false,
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
    "state", "io", "CHANNEL_API", "apiFetch", "requireObject", "paintPublishedContext", "paintPackagingCards", "paintSteps", "publishRecoveryContextChanged", "publishedSources",
    "publishedCategoryIds", "selectPublishedPrefillSource", "selectCategory", "applyPublishedSource",
    "setNotice", "syncSelectionsFromContent", "invalidateOptionalAi", "clearPublishedPrefill",
    "applyPackagingSelection", "invalidateStaleListingCopy", "refreshPackagingTextPreview", "paintSteps", "restoreExplicitSizeGrid",
    "clearResolvedSchemaSizeNotice", "requestAiSuggestion", "maybeAutoGenerateListingCopy", "schedulePublishRecovery",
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
    (payload) => payload, () => {}, () => {}, () => {}, (value) => { value.localRecoveryRestored = false; }, () => [sourceRow], () => ["category-a"], () => sourceRow,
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
    () => {}, // invalidateStaleListingCopy
    () => {}, // refreshPackagingTextPreview
    () => {}, // paintSteps
    async () => {}, // restoreExplicitSizeGrid
    () => {}, // clearResolvedSchemaSizeNotice
    async () => {}, // requestAiSuggestion
    () => {}, // maybeAutoGenerateListingCopy
    () => {}, // schedulePublishRecovery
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

