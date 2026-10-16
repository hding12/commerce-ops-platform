import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import test from "node:test";

const source = fs.readFileSync(new URL("../../src/commerce_ops/web/static/js/channel.js", import.meta.url), "utf8");

function loadExportedFunction(name) {
  const start = source.indexOf(`export function ${name}(`);
  const end = source.indexOf("\n}\n", start);
  assert.ok(start >= 0 && end > start, `could not locate ${name}`);
  const functionSource = source.slice(start, end + 2).replace("export function", "return function");
  return new Function(functionSource)();
}

const parisMemberPricesMismatch = loadExportedFunction("parisMemberPricesMismatch");
const parisProductSchemaWithoutMappedDescription = loadExportedFunction("parisProductSchemaWithoutMappedDescription");
const optionalAttributesRequest = loadExportedFunction("optionalAttributesRequest");
const optionalAttributesContext = loadExportedFunction("optionalAttributesContext");
const clearAiSourcedAttributeValues = loadExportedFunction("clearAiSourcedAttributeValues");
const optionalAttributeSummaryText = loadExportedFunction("optionalAttributeSummaryText");

async function loadChannelModule() {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "paris-channel-module-"));
  const sourcePath = new URL("../../src/commerce_ops/web/static/js/channel.js", import.meta.url);
  const sourceText = fs.readFileSync(sourcePath, "utf8");
  const guidancePath = new URL("../../src/commerce_ops/web/static/js/channel_size_guidance.js", import.meta.url);
  const modulePath = path.join(directory, "channel.mjs");
  fs.writeFileSync(path.join(directory, "channel_size_guidance.mjs"), fs.readFileSync(guidancePath));
  fs.writeFileSync(modulePath, sourceText.replace(
    /(["'])\/static\/js\/channel_size_guidance\.js(?:\?[^"']*)?\1/,
    JSON.stringify(pathToFileURL(path.join(directory, "channel_size_guidance.mjs")).href),
  ));
  return import(pathToFileURL(modulePath).href);
}

test("Paris only enforces equal prices for one listing with variations", () => {
  const members = [{ price: "12000" }, { price: "13000" }];
  assert.equal(parisMemberPricesMismatch(members, "one_listing_with_variations"), true);
  assert.equal(parisMemberPricesMismatch(members, "one_listing_per_sku"), false);
  assert.equal(parisMemberPricesMismatch([{ price: "12000" }, { price: "12000" }], "one_listing_with_variations"), false);
});

test("Paris description attribute is excluded from the duplicate product attribute form", () => {
  const schema = [
    { attribute_id: "description", name: "Descripción" },
    { attribute_id: "material", name: "Material" },
  ];
  assert.deepEqual(parisProductSchemaWithoutMappedDescription(schema, "description"), [schema[1]]);
  assert.deepEqual(parisProductSchemaWithoutMappedDescription(schema, null), schema);
});

test("optional AI context and request carry Paris leaf without changing Mercado Libre payloads", () => {
  const base = { channelAccountKey: "account-a", productKey: "product-a", sourceRevisionId: "revision-a",
    categoryId: "family-a", heroVersionId: "hero-a" };
  const parisA = optionalAttributesContext({ ...base, parisCategoryId: "leaf-a" });
  const parisB = optionalAttributesContext({ ...base, parisCategoryId: "leaf-b" });
  assert.notEqual(parisA, parisB, "switching the concrete Paris leaf changes the stale-response context");
  const mlContext = optionalAttributesContext(base);
  assert.equal(mlContext, "account-a\u001fproduct-a\u001frevision-a\u001ffamily-a\u001fhero-a");

  const mlRequest = optionalAttributesRequest(base);
  assert.equal(Object.hasOwn(mlRequest, "paris_category_id"), false);
  const parisRequest = optionalAttributesRequest({ ...base, parisCategoryId: "leaf-b" });
  assert.equal(parisRequest.paris_category_id, "leaf-b");
});

test("changing Paris leaf clears old AI values, preserves manual values, and invalidates an in-flight request", () => {
  const state = {
    step: 2, loadedCategoryId: "family-a", category: { category_id: "family-a" },
    parisCategories: [{ category_id: "leaf-a", is_selectable: true, name: "A" },
      { category_id: "leaf-b", is_selectable: true, name: "B" }],
    parisClassification: { category_id: "leaf-a", name: "A", path: "A" }, parisVariantStatus: "success",
    attributes: { AI_PRODUCT: "old leaf result", MANUAL_PRODUCT: "operator value", PRODUCT_FACT: "known fact" },
    attributeSources: { AI_PRODUCT: "ai", MANUAL_PRODUCT: "manual", PRODUCT_FACT: "product" },
    variationAttributes: { SKU_A: { AI_COLOR: "old color", MANUAL_SIZE: "M" } },
    variationAttributeSources: { SKU_A: { AI_COLOR: "ai", MANUAL_SIZE: "manual" } },
    optionalAi: { status: "loading", request: 7 },
    attributeEvidence: { request: 3 },
  };
  const previousRequest = state.optionalAi.request;
  const invalidation = source.slice(source.indexOf("  function invalidateOptionalAi()"),
    source.indexOf("\n  function suspendOptionalAi()"));
  const invalidateOptionalAi = new Function("state", "syncAttributeAnalysisBusy",
    `${invalidation}; return invalidateOptionalAi;`)(state, () => {});
  const selector = source.slice(source.indexOf("  function selectParisClassification("),
    source.indexOf("\n  function focusParisCategoryAssistance()"));
  let analysisStarted = 0;
  const selectParisClassification = new Function("state", "clearAiSourcedAttributeValues", "invalidateOptionalAi",
    "paintParisCategories", "paintCategoryAttributes", "$", "paintParisVariantAttributes", "paintSteps",
    "syncCategorySearchControls", "startOptionalAttributeAnalysis",
    `${selector}; return selectParisClassification;`)(state, clearAiSourcedAttributeValues, invalidateOptionalAi,
    () => {}, () => {}, () => ({}), () => {}, () => {}, () => {}, () => { analysisStarted += 1; });

  selectParisClassification("leaf-b");
  assert.equal(state.parisClassification.category_id, "leaf-b");
  assert.equal(state.attributes.AI_PRODUCT, undefined);
  assert.equal(state.attributeSources.AI_PRODUCT, undefined);
  assert.equal(state.attributes.MANUAL_PRODUCT, "operator value");
  assert.equal(state.attributes.PRODUCT_FACT, "known fact");
  assert.deepEqual(state.variationAttributes, { SKU_A: { MANUAL_SIZE: "M" } });
  assert.deepEqual(state.variationAttributeSources, { SKU_A: { MANUAL_SIZE: "manual" } });
  assert.notEqual(state.optionalAi.request, previousRequest, "late response request id is stale after leaf switch");
  assert.equal(analysisStarted, 1, "a selected leaf with a loaded family schema starts analysis");
});

test("Paris attribute counts describe this run instead of implying SKU creation", () => {
  assert.equal(optionalAttributeSummaryText({ source: "VLM", productCount: 0, variantCount: 2, newSuggestion: true }),
    "VLM本次建议填入商品级属性 0 项、SKU 规格属性 2 项（请核对）");
  assert.equal(optionalAttributeSummaryText({ source: "VLM", productCount: 0, variantCount: 2 }),
    "VLM已填商品级属性 0 项、SKU 规格属性 2 项（请核对）");
});

test("Paris classification, pricing, description mapping, and per-SKU attributes survive draft save and restore", async () => {
  const { planDraftBody } = await loadChannelModule();
  const draft = {
    channel_account_key: "account-a",
    product_key: "product-a",
    source_revision_id: "revision-a",
    listing_mode: "one_listing_per_sku",
    members: [
      { internal_sku: "sku-red", variant_key: "red", price_clp: "12000", publish_quantity: "1", units_per_sale: "1" },
      { internal_sku: "sku-blue", variant_key: "blue", price_clp: "13000", publish_quantity: "1", units_per_sale: "1" },
    ],
    content: {
      category_id: "family-a",
      paris_classification: { family_id: "family-a", category_id: "leaf-a" },
      paris_pricing: { store_price_id: "store-a", price_type_id: "type-a" },
      paris_description_attribute_id: "description-a",
      title: "Synthetic product",
      description: "Synthetic description",
      attributes: { MATERIAL: "Cotton" },
      variation_attributes: {
        "sku-red": { COLOR: "Rojo" },
        "sku-blue": { COLOR: "Azul" },
      },
    },
    hero_version_refs: [],
  };
  const saved = planDraftBody(draft);
  assert.deepEqual(saved.content.paris_classification, draft.content.paris_classification);
  assert.deepEqual(saved.content.paris_pricing, draft.content.paris_pricing);
  assert.equal(saved.content.paris_description_attribute_id, "description-a");
  assert.deepEqual(saved.content.variation_attributes, draft.content.variation_attributes);

  const restored = planDraftBody({ ...draft, content: saved.content });
  assert.deepEqual(restored.content.paris_classification, draft.content.paris_classification);
  assert.deepEqual(restored.content.paris_pricing, draft.content.paris_pricing);
  assert.equal(restored.content.paris_description_attribute_id, "description-a");
  assert.deepEqual(restored.content.variation_attributes, draft.content.variation_attributes);

  const legacyMl = planDraftBody({ ...draft, content: {
    category_id: "family-a", title: "Synthetic product", description: "",
    variation_attributes: draft.content.variation_attributes,
  } });
  assert.equal(Object.hasOwn(legacyMl.content, "paris_classification"), false);
  assert.equal(Object.hasOwn(legacyMl.content, "paris_pricing"), false);
  assert.deepEqual(legacyMl.content.variation_attributes, {});
});
