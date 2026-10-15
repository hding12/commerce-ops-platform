import assert from "node:assert/strict";
import test from "node:test";

class Element {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {}; this.listeners = {}; this.isConnected = true; this.value = ""; this.disabled = false; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  click() { this.listeners.click?.({currentTarget: this}); }
  set textContent(value) { this.attrs.text = String(value); this.children = []; }
  get textContent() { return [this.attrs.text || "", ...this.children.map(child => child?.textContent || "")].join(" "); }
}

const sleep = () => new Promise(resolve => setTimeout(resolve, 0));
const find = (root, predicate) => {
  if (predicate(root)) return root;
  for (const child of root.children || []) { const result = find(child, predicate); if (result) return result; }
  return null;
};
const byText = (root, text) => find(root, node => node.tagName === "BUTTON" && node.textContent.includes(text));
const context = (product = "product-1") => ({account: "account-1", product, revision: "revision-1", category: "category-1",
  attributes: {GENDER: "female"}, schemaFingerprint: "fingerprint-1", skus: ["sku-1"], canWrite: true, canPublish: true});

async function setup(suggestResponse) {
  const root = new Element("main");
  const host = new Element("div");
  const calls = [];
  globalThis.document = {
    createElement: tag => new Element(tag),
    getElementById: () => root,
    querySelector: () => ({content: "synthetic-csrf"}),
  };
  globalThis.sessionStorage = {values: new Map(), getItem(key) { return this.values.get(key) || null; },
    setItem(key, value) { this.values.set(key, value); }, removeItem(key) { this.values.delete(key); }};
  globalThis.fetch = async (url, options = {}) => {
    calls.push({url: String(url), options});
    let data;
    if (String(url).includes("size-measurements")) data = {revision_id: "revision-1", records: []};
    else if (String(url).includes("/categories/")) data = {required: true, grids: []};
    else if (String(url).includes("/schema")) data = {supported: true, schema_fingerprint: "fingerprint-1",
      row_fields: [{id: "SIZE", label: "Talla", value_type: "string", required: true},
        {id: "WIDTH", label: "Ancho", value_type: "number", required: true}], template_attributes: [],
      supported_measure_types: ["BODY_MEASURE", "CLOTHING_MEASURE"]};
    else if (String(url).endsWith("/suggest")) data = suggestResponse;
    else throw new Error(`unexpected request ${url}`);
    return {ok: true, status: 200, json: async () => ({data})};
  };
  const {mountChannelSizeGuidance} = await import("../../src/commerce_ops/web/static/js/channel_size_guidance.js");
  mountChannelSizeGuidance(host, context());
  for (let i = 0; i < 6; i++) await sleep();
  return {host, root, calls, mount: mountChannelSizeGuidance};
}

test("suggestion posts only explicit safe fields and conflicts block draft creation", async () => {
  const {host, calls} = await setup({product_key: "product-1", revision_id: "revision-1", category_id: "category-1",
    schema_fingerprint: "fingerprint-1", supported: true, candidate_fields: [],
    suggested_rows: [{internal_sku: "sku-1", size_label: "M", values: {WIDTH: 90}},
      {internal_sku: "sku-2", size_label: "M", values: {WIDTH: 95}}],
    missing: [], assumptions: [], sources: []});
  byText(host, "在本页创建尺码表").click();
  for (let i = 0; i < 5; i++) await sleep();
  byText(host, "读取商品事实建议").click();
  for (let i = 0; i < 5; i++) await sleep();
  const suggestionCall = calls.find(call => call.url.endsWith("/suggest"));
  assert.ok(suggestionCall);
  const body = JSON.parse(suggestionCall.options.body);
  assert.deepEqual(Object.keys(body).sort(), ["category_id", "channel_account_key", "expected_revision_id", "product_key", "selected_skus", "template_attributes"].sort());
  assert.equal(JSON.stringify(body).includes("source_description"), false);
  assert.match(host.textContent, /不同 SKU 对 M 提出了冲突字段值/);
  const createButton = byText(host, "保存服务端草稿");
  assert.ok(createButton);
  assert.equal(createButton.disabled, true);
});

test("a late suggestion from the previous product does not replace the current view", async () => {
  let release;
  const oldResponse = new Promise(resolve => { release = resolve; });
  const {host, calls, mount} = await setup({product_key: "product-1", revision_id: "revision-1", category_id: "category-1",
    schema_fingerprint: "fingerprint-1", supported: true, candidate_fields: [],
    suggested_rows: [{internal_sku: "sku-1", size_label: "OLD", values: {WIDTH: 90}}], missing: [], assumptions: [], sources: []});
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => String(url).endsWith("/suggest")
    ? (calls.push({url: String(url), options}), await oldResponse)
    : originalFetch(url, options);
  byText(host, "在本页创建尺码表").click();
  for (let i = 0; i < 5; i++) await sleep();
  byText(host, "读取商品事实建议").click();
  await sleep();
  const next = new Element("div");
  mount(next, context("product-2"));
  release({ok: true, json: async () => ({data: {product_key: "product-1", revision_id: "revision-1", category_id: "category-1",
    schema_fingerprint: "fingerprint-1", supported: true, candidate_fields: [], suggested_rows: [{internal_sku: "sku-1", size_label: "OLD", values: {WIDTH: 90}}], missing: [], assumptions: [], sources: []}})});
  for (let i = 0; i < 6; i++) await sleep();
  assert.equal(host.textContent.includes("OLD"), false);
  assert.equal(next.textContent.includes("OLD"), false);
});

test("suggestion includes measurement type only after an explicit user choice", async () => {
  const suggested = {product_key: "product-1", revision_id: "revision-1", category_id: "category-1",
    schema_fingerprint: "fingerprint-1", supported: true, candidate_fields: [], suggested_measure_type: "body",
    suggested_rows: [], missing: [], assumptions: [], sources: []};
  const {host, calls} = await setup(suggested);
  byText(host, "在本页创建尺码表").click();
  for (let i = 0; i < 5; i++) await sleep();
  const measureSelect = find(host, node => node.tagName === "SELECT" && node.attrs["aria-label"] === "测量方式");
  assert.ok(measureSelect);
  byText(host, "读取商品事实建议").click();
  for (let i = 0; i < 5; i++) await sleep();
  const unconfirmed = calls.filter(call => call.url.endsWith("/suggest")).at(-1);
  assert.equal("confirmed_measure_type" in JSON.parse(unconfirmed.options.body), false);

  const explicit = await setup(suggested);
  byText(explicit.host, "在本页创建尺码表").click();
  for (let i = 0; i < 5; i++) await sleep();
  const explicitSelect = find(explicit.host, node => node.tagName === "SELECT" && node.attrs["aria-label"] === "测量方式");
  explicitSelect.value = "CLOTHING_MEASURE";
  explicitSelect.listeners.change();
  byText(explicit.host, "读取商品事实建议").click();
  for (let i = 0; i < 5; i++) await sleep();
  const confirmed = explicit.calls.filter(call => call.url.endsWith("/suggest")).at(-1);
  assert.equal(JSON.parse(confirmed.options.body).confirmed_measure_type, "CLOTHING_MEASURE");
});

test("same-context remount renders into a detached replacement host", async () => {
  const {host, mount} = await setup({product_key: "product-1", revision_id: "revision-1", category_id: "category-1",
    schema_fingerprint: "fingerprint-1", supported: true, candidate_fields: [],
    suggested_rows: [], missing: [], assumptions: [], sources: []});
  host.isConnected = false;
  const replacement = new Element("div");
  replacement.isConnected = false;
  mount(replacement, context());
  assert.match(replacement.textContent, /尺码表引导/);
});

test("measurement save unlocks after confirming type and entering a range", async () => {
  const {host} = await setup({product_key: "product-1", revision_id: "revision-1", category_id: "category-1",
    schema_fingerprint: "fingerprint-1", supported: true,
    candidate_fields: [{field_id: "WIDTH", label: "Ancho", value_type: "number", required: true, units: ["cm"]}],
    suggested_rows: [{internal_sku: "sku-1", size_label: "M", values: {}}],
    missing: [{internal_sku: "sku-1", field_id: "WIDTH", reason: "no_confirmed_source"}], assumptions: [], sources: []});
  byText(host, "在本页创建尺码表").click();
  for (let i = 0; i < 5; i++) await sleep();
  byText(host, "读取商品事实建议").click();
  for (let i = 0; i < 5; i++) await sleep();
  const type = find(host, node => node.tagName === "SELECT" && node.attrs["aria-label"] === "确认测量类型");
  const minimum = find(host, node => node.tagName === "INPUT" && node.attrs["aria-label"] === "sku-1 Ancho 测量下限");
  const maximum = find(host, node => node.tagName === "INPUT" && node.attrs["aria-label"] === "sku-1 Ancho 测量上限");
  const save = byText(host, "确认并保存商品尺码资料");
  assert.ok(type && minimum && maximum && save);
  assert.equal(save.disabled, true);
  type.value = "body"; type.listeners.change();
  minimum.value = "90"; minimum.listeners.input();
  maximum.value = "100"; maximum.listeners.input();
  assert.equal(save.disabled, false);
});
