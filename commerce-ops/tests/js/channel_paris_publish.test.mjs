import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import test from "node:test";

const source = fs.readFileSync(new URL("../../src/commerce_ops/web/static/js/channel.js", import.meta.url), "utf8");
const template = fs.readFileSync(new URL("../../src/commerce_ops/web/templates/listing_plan.html", import.meta.url), "utf8");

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
  fs.writeFileSync(path.join(directory, "channel_progress.mjs"), fs.readFileSync(new URL("../../src/commerce_ops/web/static/js/channel_progress.js", import.meta.url)));
  fs.writeFileSync(modulePath, sourceText.replace(/(["'])\/static\/js\/channel_progress\.js(?:\?[^"']*)?\1/, JSON.stringify(pathToFileURL(path.join(directory, "channel_progress.mjs")).href)).replace(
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

test("Paris fact mapping uses official IDs with stable duplicate and size-label matching", async () => {
  const { parisFactValue } = await loadChannelModule();
  const size = { name: "Talla", allow_variations: true,
    domain: ["size-s-first", "size-s-second", "size-sm", "size-sm-hyphen"],
    value_labels: [
      { value_id: "size-s-second", label: "S" },
      { value_id: "size-s-first", label: "S" },
      { value_id: "size-sm", label: "S/M" },
      { value_id: "size-sm-hyphen", label: "S-M" },
      { value_id: "outside-domain", label: "S" },
    ] };
  assert.equal(parisFactValue(size, "S"), "size-s-first", "duplicate equivalent labels use domain order");
  assert.equal(parisFactValue(size, "S-M"), "size-sm-hyphen", "an exact display label wins");
  assert.equal(parisFactValue({ ...size, value_labels: size.value_labels.filter((item) => item.value_id !== "size-sm-hyphen") }, "S-M"),
    "size-sm", "slash and hyphen size labels are equivalent");
  assert.equal(parisFactValue(size, "outside-domain"), "", "an ID outside the official domain is rejected");
  assert.equal(parisFactValue({ ...size, domain: ["official-id"], value_labels: [] }, "unknown-id"), "",
    "unknown raw IDs are not accepted as values");

  const color = { name: "Color", allow_variations: true, domain: ["pink-light", "pink-dark"],
    value_labels: [{ value_id: "pink-light", label: "Rosado Claro" },
      { value_id: "pink-dark", label: "Rosado Oscuro" }] };
  assert.equal(parisFactValue(color, "rosa_claro"), "", "unapproved color synonyms remain for review");
});

test("Paris generic brand recovers after empty snapshots and preserves explicit/real values", async () => {
  const { parisBrandPrefillDecision } = await loadChannelModule();
  const brand = { name: "Marca", domain: ["generic-id", "real-brand-id"], value_labels: [
    { value_id: "generic-id", label: "Genérica" },
    { value_id: "real-brand-id", label: "Marca Real" },
  ] };
  assert.deepEqual(parisBrandPrefillDecision(brand, "", "", ""),
    { action: "set", value: "generic-id", source: "default_brand" }, "empty restored values regain the generic default");
  assert.deepEqual(parisBrandPrefillDecision(brand, "Marca Real", "", ""),
    { action: "set", value: "real-brand-id", source: "product" });
  assert.deepEqual(parisBrandPrefillDecision(brand, "Marca Propia", "", ""), { action: "keep" },
    "an unmapped real brand is not replaced by a generic label");
  assert.deepEqual(parisBrandPrefillDecision(brand, "", "", "manual"), { action: "keep" },
    "manual clearing is preserved");
  assert.deepEqual(parisBrandPrefillDecision(brand, "", "operator-brand", "manual"), { action: "keep" },
    "a manually chosen value is preserved");
  assert.deepEqual(parisBrandPrefillDecision(brand, "Marca Real", "ai-brand", "ai"), { action: "keep" },
    "AI values are preserved");
  assert.deepEqual(parisBrandPrefillDecision(brand, "Marca Propia", "generic-id", "default_brand"),
    { action: "clear" }, "a fallback is removed when a real but unmapped brand becomes available");

  const start = source.indexOf("  async function restorePublishRecoverySettled() {");
  const end = source.indexOf("\n  async function recoverRevisionDrift()", start);
  assert.ok(start >= 0 && end > start, "could not locate publish recovery settlement");
  const settlement = source.slice(start, end);
  assert.match(settlement, /await restorePublishRecovery\(\)[\s\S]*if \(restored && isParisTarget\(\)\)[\s\S]*prefillParisBrand\(\)[\s\S]*paintCategoryAttributes/,
    "brand prefill is reapplied after recovery before the category form is repainted");
});

test("Paris required dimensions survive recovery normalization and mode changes", async () => {
  const { parisVariationAttributeIds, parisVariationDims, migrateParisRecoveryAttributes,
    modeChangeClearsVariationValues } = await loadChannelModule();
  const schema = [
    { attribute_id: "TALLA", required: true, allow_variations: true, read_only: false,
      value_type: "list", domain: ["S", "M"] },
    { attribute_id: "COLOR", required: true, allow_variations: true, read_only: false,
      value_type: "list", domain: ["Rojo", "Azul"] },
    { attribute_id: "OPTIONAL", required: false, allow_variations: true, domain: ["A", "B"] },
    { attribute_id: "READ_ONLY", required: true, read_only: true, domain: ["X"] },
    { attribute_id: "FORBIDDEN", required: true, allow_variations: false, domain: ["X"] },
  ];

  assert.deepEqual([...parisVariationAttributeIds(schema)].sort(), ["COLOR", "OPTIONAL", "TALLA"]);
  assert.deepEqual(parisVariationDims(schema, ["TALLA", "REMOVED", "OPTIONAL"]),
    ["TALLA", "OPTIONAL", "COLOR"]);
  assert.deepEqual(parisVariationDims(schema, []), ["TALLA", "COLOR"]);

  const firstFamilyMigration = migrateParisRecoveryAttributes({
    previousProductSchema: [], previousVariantSchema: [],
    productSchema: [], variantSchema: schema,
    attributes: {}, attributeSources: {}, variationAttributes: {}, variationAttributeSources: {},
    variationDims: [], descriptionAttributeId: "",
  });
  assert.deepEqual(firstFamilyMigration.variationDims, [], "empty prior family has no migrated dimensions");
  assert.deepEqual(parisVariationDims(schema, firstFamilyMigration.variationDims), ["TALLA", "COLOR"],
    "the current family's required fields are restored after migration");
  assert.equal(modeChangeClearsVariationValues("one_listing_per_sku", { paris: true }), false);
  assert.equal(modeChangeClearsVariationValues("one_listing_per_sku", { userProduct: true }), false);
  assert.equal(modeChangeClearsVariationValues("one_listing_per_sku", {}), true);

  const start = source.indexOf("  function onModeSelected(nextMode) {");
  const end = source.indexOf("\n  //:", start);
  assert.ok(start >= 0 && end > start, "could not locate onModeSelected");
  const parisState = { modeValue: "one_listing_with_variations", variationDims: ["SIZE", "COLOR"],
    variationAttributes: { sku: { SIZE: "M", COLOR: "COLOR_RED" } }, variationAttributeSources: { sku: { SIZE: "ai" } } };
  const selectParisMode = new Function("state", "isFixedBundle", "isUserProduct", "isParisTarget", "$",
    "modeChangeClearsVariationValues", "setNotice", "autoFillAttributesFromProduct",
    "paintCategoryAttributes", "updateModeLockUI",
    `${source.slice(start, end)}; return onModeSelected;`)(parisState,
    () => false, () => false, () => true, () => null, modeChangeClearsVariationValues,
    () => {}, () => {}, () => {}, () => {});
  selectParisMode("one_listing_per_sku");
  assert.deepEqual(parisState.variationDims, ["SIZE", "COLOR"]);
  assert.deepEqual(parisState.variationAttributes, { sku: { SIZE: "M", COLOR: "COLOR_RED" } });

  const mlState = { modeValue: "one_listing_with_variations", variationDims: ["SIZE", "COLOR"],
    variationAttributes: { sku: { SIZE: "M", COLOR: "COLOR_RED" } }, variationAttributeSources: { sku: { SIZE: "ai" } } };
  const selectMlMode = new Function("state", "isFixedBundle", "isUserProduct", "isParisTarget", "$",
    "modeChangeClearsVariationValues", "setNotice", "autoFillAttributesFromProduct",
    "paintCategoryAttributes", "updateModeLockUI",
    `${source.slice(start, end)}; return onModeSelected;`)(mlState,
    () => false, () => false, () => false, () => null, modeChangeClearsVariationValues,
    () => {}, () => {}, () => {}, () => {});
  selectMlMode("one_listing_per_sku");
  assert.deepEqual(mlState.variationDims, []);
  assert.deepEqual(mlState.variationAttributes, {});
});

test("recovery changes retain only schema-compatible Paris product and variant values", async () => {
  const { migrateParisRecoveryAttributes } = await loadChannelModule();
  const oldProduct = [
    { attribute_id: "shared", value_type: "enum", domain: ["A", "B"] },
    { attribute_id: "changed-type", value_type: "text", domain: null },
    { attribute_id: "description", value_type: "text", domain: null },
    { attribute_id: "manual-text", value_type: "text", domain: null },
  ];
  const nextProduct = [
    { attribute_id: "shared", value_type: "enum", domain: ["A"] },
    { attribute_id: "changed-type", value_type: "enum", domain: ["A"] },
    { attribute_id: "description", value_type: "text", domain: null },
    { attribute_id: "manual-text", value_type: "text", domain: null },
    { attribute_id: "new-required", value_type: "text", domain: null, required: true },
  ];
  const result = migrateParisRecoveryAttributes({
    previousProductSchema: oldProduct,
    previousVariantSchema: [{ attribute_id: "size", value_type: "enum", domain: ["S", "M"], allow_variations: true }],
    productSchema: nextProduct,
    variantSchema: [{ attribute_id: "size", value_type: "enum", domain: ["S"], allow_variations: true }],
    attributes: { shared: "A", "changed-type": "prior text", description: "long copy", "manual-text": "User entered value" },
    attributeSources: { shared: "manual", "changed-type": "manual", description: "manual", "manual-text": "manual" },
    variationAttributes: { sku1: { size: "S" }, sku2: { size: "M" } },
    variationAttributeSources: { sku1: { size: "manual" }, sku2: { size: "manual" } },
    variationDims: ["size", "removed-dimension"],
    descriptionAttributeId: "description",
  });
  assert.deepEqual(result.attributes, { shared: "A", description: "long copy", "manual-text": "User entered value" });
  assert.deepEqual(result.attributeSources, { shared: "manual", description: "manual", "manual-text": "manual" });
  assert.deepEqual(result.variationAttributes, { sku1: { size: "S" } });
  assert.deepEqual(result.variationAttributeSources, { sku1: { size: "manual" } });
  assert.deepEqual(result.variationDims, ["size"]);
  assert.equal(result.descriptionAttributeId, "description");
  assert.ok(nextProduct.some((item) => item.required && !result.attributes[item.attribute_id]),
    "new required values remain blank for review");

  const selectStart = source.indexOf("  async function selectParisFamily(candidate) {");
  const selectEnd = source.indexOf("\n  function focusParisCategoryAssistance()", selectStart);
  const selectParisFamily = source.slice(selectStart, selectEnd);
  assert.match(selectParisFamily, /attributes: previousAttributes,\s*attributeSources: previousAttributeSources/);
  assert.match(selectParisFamily, /variationAttributes: previousVariationAttributes,\s*variationAttributeSources: previousVariationAttributeSources/);
  assert.match(selectParisFamily, /variationDims: previousVariationDims/);
  assert.match(selectParisFamily, /migrateParisRecoveryAttributes\(\{\s*\.\.\.migration/);
});

test("Paris model color can replace product prefill by official schema identity while manual and enum rules remain", async () => {
  const { isParisOfficialColorAttribute, lockedVariantAttributeIds, mergeVariantAttributes } = await loadChannelModule();
  const colorId = "pdf5-color-opaque-id";
  const sizeId = "pdf5-size-opaque-id";
  const schema = [
    { attribute_id: colorId, name: "Color", allow_variations: true, domain: ["Rojo", "Azul"] },
    { attribute_id: sizeId, name: "Talla", allow_variations: true, domain: ["S", "M"] },
  ];
  const selected = [
    { internal_sku: "sku-product", variant_key: "product" },
    { internal_sku: "sku-manual", variant_key: "manual" },
    { internal_sku: "sku-invalid", variant_key: "invalid" },
  ];
  assert.equal(isParisOfficialColorAttribute(schema[0]), true);
  assert.equal(isParisOfficialColorAttribute({ attribute_id: "COLOR", name: "Talla" }), false);
  assert.deepEqual(lockedVariantAttributeIds({ schema, dims: [colorId, sizeId], selected: selected.slice(0, 1),
    values: { "sku-product": { [colorId]: "Rojo", [sizeId]: "M" } },
    sources: { "sku-product": { [colorId]: "product", [sizeId]: "product" } }, paris: true }),
  { product: [sizeId] }, "Paris product-prefilled Color is unlocked but product-prefilled size stays locked");
  assert.deepEqual(lockedVariantAttributeIds({ schema, dims: [colorId], selected: [selected[1]],
    values: { "sku-manual": { [colorId]: "Rojo" } }, sources: { "sku-manual": { [colorId]: "manual" } }, paris: true }),
  { manual: [colorId] }, "manual Color remains locked");
  assert.deepEqual(lockedVariantAttributeIds({ schema, dims: [colorId], selected: [selected[0]],
    values: { "sku-product": { [colorId]: "Rojo" } }, sources: { "sku-product": { [colorId]: "product" } }, paris: false }),
  { product: [colorId] }, "an opaque official Color ID does not change non-Paris locking");
  assert.deepEqual(lockedVariantAttributeIds({ schema: [{ attribute_id: "COLOR", name: "Color", allow_custom_value: true }],
    dims: ["COLOR"], selected: [selected[0]], values: { "sku-product": { COLOR: "Rojo" } },
    sources: { "sku-product": { COLOR: "product" } }, paris: false }), {},
  "Mercado Libre customizable product Color keeps its existing refinement behavior");
  assert.deepEqual(lockedVariantAttributeIds({ schema, dims: [colorId], selected: [selected[0]],
    values: { "sku-product": { [colorId]: "Rojo" } }, sources: { "sku-product": { [colorId]: "inherited" } }, paris: true }),
  { product: [colorId] }, "Paris only unlocks a product-prefilled Color, not other inherited sources");

  const merged = mergeVariantAttributes({ schema, dims: [colorId, sizeId], selected,
    existing: { "sku-product": { [colorId]: "Rojo", [sizeId]: "M" }, "sku-manual": { [colorId]: "Rojo" },
      "sku-invalid": { [colorId]: "Rojo" } },
    sources: { "sku-product": { [colorId]: "product", [sizeId]: "product" },
      "sku-manual": { [colorId]: "manual" }, "sku-invalid": { [colorId]: "product" } },
    suggestions: { product: { [colorId]: "Azul", [sizeId]: "S" }, manual: { [colorId]: "Azul" },
      invalid: { [colorId]: "Verde" } }, parisOfficialColorIds: [colorId] });
  assert.equal(merged.values["sku-product"][colorId], "Azul");
  assert.equal(merged.sources["sku-product"][colorId], "ai", "model output remains marked for review");
  assert.equal(merged.values["sku-product"][sizeId], "M", "Paris color exception does not change size semantics");
  assert.equal(merged.values["sku-manual"][colorId], "Rojo", "manual input is never replaced");
  assert.equal(merged.values["sku-invalid"][colorId], "Rojo", "official enum validation still rejects unknown values");
  const mlMerge = mergeVariantAttributes({ schema, dims: [colorId], selected: [selected[0]],
    existing: { "sku-product": { [colorId]: "Rojo" } }, sources: { "sku-product": { [colorId]: "product" } },
    suggestions: { product: { [colorId]: "Azul" } } });
  assert.equal(mlMerge.values["sku-product"][colorId], "Rojo", "Paris product-color override is opt-in and does not alter ML merge behavior");
  const reanalysis = mergeVariantAttributes({ schema, dims: [colorId], selected: [selected[0]],
    existing: merged.values, sources: merged.sources, suggestions: { product: { [colorId]: "Rojo" } },
    parisOfficialColorIds: [colorId] });
  assert.equal(reanalysis.values["sku-product"][colorId], "Rojo", "a later model result can update a prior reviewed AI suggestion");
});

test("Paris duplicate detection compares complete selected official dimensions only", async () => {
  const { duplicateParisVariantCombinations } = await loadChannelModule();
  const colorId = "pdf5-color-opaque-id";
  const sizeId = "pdf5-size-opaque-id";
  const schema = [{ attribute_id: colorId, name: "Color" }, { attribute_id: sizeId, name: "Talla" }];
  const selected = ["sku-a", "sku-b", "sku-other-size", "sku-incomplete"].map((sku) => ({ internal_sku: sku }));
  const duplicate = duplicateParisVariantCombinations({ schema, dims: [colorId, sizeId], selected, rows: {
    "sku-a": { [colorId]: "Rojo", [sizeId]: "M" },
    "sku-b": { [colorId]: " rojo ", [sizeId]: "m" },
    "sku-other-size": { [colorId]: "Rojo", [sizeId]: "L" },
    "sku-incomplete": { [colorId]: "Rojo" },
  } });
  assert.deepEqual([...duplicate].sort(), ["sku-a", "sku-b"]);
  assert.deepEqual([...duplicateParisVariantCombinations({ schema, dims: [colorId, sizeId], selected,
    rows: { "sku-a": { [colorId]: "Rojo" }, "sku-b": { [colorId]: "Rojo" } } })], [],
  "incomplete combinations are not treated as duplicates");
  assert.deepEqual([...duplicateParisVariantCombinations({ schema, dims: [colorId, sizeId], selected,
    rows: { "sku-a": { [colorId]: "Rojo", [sizeId]: "M" }, "sku-b": { [colorId]: "Rojo", [sizeId]: "M" } },
    listingMode: "one_listing_per_sku" })], [],
  "independent listings may reuse the same color and size combination");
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

test("changing Paris leaf clears old AI values, preserves manual values, and invalidates an in-flight request", async () => {
  const { parisPricingEligibilityMatches } = await loadChannelModule();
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
    attributeEvidence: { request: 3 }, targetAccountKey: "account-a",
    parisPricing: { status: "success", eligibilityCategoryId: "leaf-a", eligibleChannelIds: ["channel-a"],
      eligibleStoreIds: ["store-a"], selectedStorePriceIds: ["store-a"] },
  };
  const previousRequest = state.optionalAi.request;
  const invalidation = source.slice(source.indexOf("  function invalidateOptionalAi()"),
    source.indexOf("\n  function suspendOptionalAi()"));
  const invalidateOptionalAi = new Function("state", "syncAttributeAnalysisBusy",
    `${invalidation}; return invalidateOptionalAi;`)(state, () => {});
  const selector = source.slice(source.indexOf("  function selectParisClassification("),
    source.indexOf("\n  function focusParisCategoryAssistance()"));
  let analysisStarted = 0;
  const selectParisClassification = new Function("state", "publishRecoveryContextChanged", "clearAiSourcedAttributeValues", "invalidateOptionalAi",
    "paintParisCategories", "paintCategoryAttributes", "$", "paintParisVariantAttributes", "paintSteps",
    "syncCategorySearchControls", "startOptionalAttributeAnalysis", "invalidateParisPricingEligibility",
    "parisPricingEligibilityMatches", "loadParisPricingOptions",
    `${selector}; return selectParisClassification;`)(state, (value) => { value.localRecoveryRestored = false; return true; }, clearAiSourcedAttributeValues, invalidateOptionalAi,
    () => {}, () => {}, () => ({}), () => {}, () => {}, () => {}, () => { analysisStarted += 1; },
    (value) => { value.parisPricing = { ...value.parisPricing, status: "idle", eligibilityCategoryId: "", eligibleChannelIds: [], eligibleStoreIds: [] }; },
    parisPricingEligibilityMatches, () => {});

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
  const { planDraftBody, buildParisPricingPayload, defaultParisSiteSelection, normalizeParisStoreOptions } = await loadChannelModule();
  const availableSites = normalizeParisStoreOptions([
    { id: "store-paris", name: "Paris Ecommers", channel_id: "channel-paris" },
    { id: "store-easy", name: "Easy CL Ecommerce" },
    { id: "store-unknown", name: "Paris Outlet" },
    { id: "store-easy", name: "duplicate" },
  ]);
  assert.deepEqual(defaultParisSiteSelection(availableSites), {
    storePriceId: "store-paris", selectedStorePriceIds: ["store-paris", "store-easy"],
  });
  assert.equal(availableSites.length, 3, "unknown returned sites remain available for deliberate selection");
  assert.equal(defaultParisSiteSelection([{ id: "store-easy", name: "Easy CL Ecommerce" }]).storePriceId, "store-easy");
  assert.deepEqual(buildParisPricingPayload({ storePriceId: "store-paris", priceTypeId: "type-normal",
    selectedStorePriceIds: ["store-paris", "store-easy"], samePrice: true,
    priceOverrides: { "store-easy": { "sku-red": "99999" } },
    members: [{ internal_sku: "sku-red" }] }), {
    store_price_id: "store-paris", price_type_id: "type-normal", additional_store_price_ids: ["store-easy"],
  }, "same-price payload leaves overrides out so every extra site inherits main prices");
  assert.deepEqual(buildParisPricingPayload({ storePriceId: "store-easy", priceTypeId: "type-normal",
    selectedStorePriceIds: ["store-paris", "store-easy"], samePrice: false,
    priceOverrides: { "store-paris": { "sku-red": "18000", injected: "30000" }, "store-unknown": { "sku-red": "1" } },
    members: [{ internal_sku: "sku-red" }] }), {
    store_price_id: "store-easy", price_type_id: "type-normal", additional_store_price_ids: ["store-paris"],
    price_overrides: { "store-paris": { "sku-red": 18000 } },
  }, "switching primary retains the explicitly edited price on the former primary, scoped to selected members");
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
      paris_pricing: { store_price_id: "store-a", price_type_id: "type-a",
        additional_store_price_ids: ["store-b"], price_overrides: { "store-b": { "sku-red": 14000 } } },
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

test("Paris site eligibility is leaf-scoped, validates channel IDs, and preserves only supported choices", async () => {
  const { parisEligibleStoreIds, parisSiteSelectionForEligibility, parisPricingEligibilityMatches,
    parisPricingResponseIsCurrent } = await loadChannelModule();
  const stores = [
    { id: "store-paris", name: "Paris Ecommers", channel_id: "channel-paris" },
    { id: "store-easy", name: "Easy CL Ecommerce", channel_id: "channel-easy" },
  ];
  const both = parisEligibleStoreIds({ categoryId: "leaf-activewear", responseCategoryId: "leaf-activewear",
    eligibleChannelIds: ["channel-paris", "channel-easy"], stores });
  assert.deepEqual(both, ["store-paris", "store-easy"]);
  assert.deepEqual(parisSiteSelectionForEligibility({ stores, eligibleStoreIds: both }), {
    storePriceId: "store-paris", selectedStorePriceIds: ["store-paris", "store-easy"],
  }, "both eligible sites default on with Paris as primary");
  const parisOnly = parisEligibleStoreIds({ categoryId: "leaf-tops", responseCategoryId: "leaf-tops",
    eligibleChannelIds: ["channel-paris"], stores });
  assert.deepEqual(parisOnly, ["store-paris"]);
  assert.deepEqual(parisSiteSelectionForEligibility({ stores, eligibleStoreIds: parisOnly,
    selectedStorePriceIds: ["store-paris", "store-easy"], storePriceId: "store-paris",
    siteSelectionInitialized: true }), {
    storePriceId: "store-paris", selectedStorePriceIds: ["store-paris"],
  }, "a newly ineligible site is pruned while the compatible manual choice remains");
  const easyOnly = parisEligibleStoreIds({ categoryId: "leaf-tops", responseCategoryId: "leaf-tops",
    eligibleChannelIds: ["channel-easy"], stores });
  assert.deepEqual(parisSiteSelectionForEligibility({ stores, eligibleStoreIds: easyOnly,
    selectedStorePriceIds: ["store-paris"], storePriceId: "store-paris", siteSelectionInitialized: true }), {
    storePriceId: "store-easy", selectedStorePriceIds: ["store-easy"],
  }, "when none of the prior selection remains, the newly eligible site is selected");
  assert.deepEqual(parisEligibleStoreIds({ categoryId: "leaf-current", responseCategoryId: "leaf-old",
    eligibleChannelIds: ["channel-paris"], stores }), null, "a stale category response is untrusted");
  assert.deepEqual(parisEligibleStoreIds({ categoryId: "leaf-current", responseCategoryId: "leaf-current",
    eligibleChannelIds: ["channel-paris", ""], stores }), null, "malformed eligibility arrays are untrusted");
  assert.equal(parisPricingEligibilityMatches({ categoryId: "leaf-current", eligibilityCategoryId: "leaf-old",
    eligibleChannelIds: ["channel-paris"] }), false);
  assert.equal(parisPricingEligibilityMatches({ categoryId: "leaf-current", eligibilityCategoryId: "leaf-current",
    eligibleChannelIds: [] }), true, "an empty but valid result confirms that no site is eligible");
  assert.equal(parisPricingResponseIsCurrent({ request: 2, latestRequest: 3, accountKey: "account-a",
    currentAccountKey: "account-a", categoryId: "leaf-a", currentCategoryId: "leaf-a" }), false);
  assert.equal(parisPricingResponseIsCurrent({ request: 3, latestRequest: 3, accountKey: "account-a",
    currentAccountKey: "account-a", categoryId: "leaf-a", currentCategoryId: "leaf-b" }), false);
  assert.equal(parisPricingResponseIsCurrent({ request: 3, latestRequest: 3, accountKey: "account-a",
    currentAccountKey: "account-a", categoryId: "leaf-b", currentCategoryId: "leaf-b" }), true);
});

test("Paris pricing read, local recovery, preview and writes all require the current leaf qualification", () => {
  assert.match(source, /parisPricingOptions: \(accountKey, categoryId\) =>[\s\S]*?&category_id=\$\{encodeURIComponent\(categoryId\)\}/);
  const pricingStart = source.indexOf("  async function loadParisPricingOptions(");
  const pricingEnd = source.indexOf("\n  async function loadParisCategories", pricingStart);
  const pricing = source.slice(pricingStart, pricingEnd);
  assert.match(pricing, /parisPricingResponseIsCurrent\([\s\S]*?currentCategoryId: state\.parisClassification\?\.category_id/);
  assert.match(pricing, /responseCategoryId: data\.category_id/);
  assert.match(pricing, /eligibleChannelIds: data\.eligible_channel_ids/);
  assert.match(pricing, /eligibleStoreIds/);

  const localStart = source.indexOf("  async function restorePublishRecovery() {");
  const localEnd = source.indexOf("\n  async function restorePublishRecoverySettled()", localStart);
  const localRecovery = source.slice(localStart, localEnd);
  assert.match(localRecovery, /await loadParisPricingOptions\(state\.targetAccountKey, saved\.parisClassification\.category_id\)/);
  assert.match(localRecovery, /do not reapply the[\s\S]*?stale IDs from local storage/i);
  assert.doesNotMatch(localRecovery, /availableStoreIds/);

  const previewStart = source.indexOf("  function paintStep4() {");
  const previewEnd = source.indexOf("\n  function ", previewStart + 10);
  assert.match(source.slice(previewStart, previewEnd), /parisPricingEligibilityIssue\(\)/);
  const ensureStart = source.indexOf("  async function ensureDraft() {");
  const ensureEnd = source.indexOf("\n  function applySavedPlanContent", ensureStart);
  assert.match(source.slice(ensureStart, ensureEnd), /parisPricingEligibilityIssue\(\)/);
  assert.match(source, /该类目不可发布/);
  assert.match(source, /status === "loading" \? "正在确认当前 Paris 具体类目的可发布站点/);
  assert.match(source, /status === "error" \? `当前具体类目的站点资格读取失败/);
  assert.match(source, /disabled: !eligible \|\| state\.inFlight/);
  assert.match(template, /paris-pricing-retry[^>]*>重新读取站点资格/);
  assert.match(template, /channel\.js\?v=paris-ai-variant-repaint-20261019/);
});

test("browser recovery snapshot round-trips only editable publish fields and is identity/revision scoped", async () => {
  const { sanitizePublishRecoverySnapshot, publishRecoverySnapshotMatches,
    publishRecoveryStorageKey, publishRecoveryTargetKey } = await loadChannelModule();
  const input = {
    version: 1, accountKey: "account-a", productKey: "product-a", packagingId: "pack-a",
    packagingVersion: 3, revisionId: "revision-a", category: { category_id: "family-a", name: "Family" },
    parisClassification: { category_id: "leaf-a", name: "Leaf", path: "Family / Leaf" },
    selected: [{ internal_sku: "sku-a", variant_key: "red", variant_id: "variant-a", price: "12000", qty: "2", units: "1",
      secret: "must-drop" }], modeValue: "one_listing_with_variations",
    categoryAttributes: { MATERIAL: "Cotton", INJECTED: { raw: "drop" } },
    attributeSources: { MATERIAL: "ai", INTERNAL: "not-allowed" },
    variationAttributes: { "sku-a": { COLOR: "Rojo" } },
    variationAttributeSources: { "sku-a": { COLOR: "manual" } },
    variationDims: ["COLOR"], title: "Synthetic title", description: "Synthetic description", step: 3,
    listingCopySuggestion: { title: "Suggested title", description: "Suggested description", context: "safe-context", editVersion: 2,
      rawPrompt: "drop" },
    modelCleared: true, heroRef: "hero-a", parisDescriptionAttributeId: "description-a",
    parisPricing: { storePriceId: "store-a", priceTypeId: "type-a", selectedStorePriceIds: ["store-a", "store-b"],
      siteSelectionInitialized: true, samePrice: false, priceOverrides: { "store-b": { "sku-a": "14500" } },
      status: "success", retrievedAt: "do-not-store" },
    reviewRequiredAttributes: ["MATERIAL"], reviewRequiredVariantAttributes: { red: ["COLOR"] },
    aiTaskIds: { optional_attributes: "01a0b123-4567-7788-8899-0123456789ab" },
    permission: { canPublish: true },
    rawEvidence: "do-not-store", evidencePreviewId: "do-not-store", mediaPrep: { overall_ready: true },
    confirmed: true, credential: "do-not-store",
  };
  const restored = sanitizePublishRecoverySnapshot(JSON.parse(JSON.stringify(input)));
  assert.deepEqual(restored, {
    aiTaskIds: { optional_attributes: "01a0b123-4567-7788-8899-0123456789ab" },
    version: 1, accountKey: "account-a", productKey: "product-a", packagingId: "pack-a", packagingVersion: 3,
    revisionId: "revision-a", category: { category_id: "family-a", name: "Family" },
    parisClassification: { category_id: "leaf-a", name: "Leaf", path: "Family / Leaf" },
    selected: [{ internal_sku: "sku-a", sale_identity: "", variant_key: "red", variant_id: "variant-a", price: "12000", qty: "2", units: "1", seller_sku: "" }],
    modeValue: "one_listing_with_variations", categoryAttributes: { MATERIAL: "Cotton" }, attributeSources: { MATERIAL: "ai" },
    variationAttributes: { "sku-a": { COLOR: "Rojo" } }, variationAttributeSources: { "sku-a": { COLOR: "manual" } },
    heroRef: "hero-a", parisDescriptionAttributeId: "description-a", parisPricing: { storePriceId: "store-a", priceTypeId: "type-a",
      selectedStorePriceIds: ["store-a", "store-b"], siteSelectionInitialized: true, samePrice: false,
      priceOverrides: { "store-b": { "sku-a": "14500" } } },
    reviewRequiredAttributes: ["MATERIAL"], reviewRequiredVariantAttributes: { red: ["COLOR"] },
    variationDims: ["COLOR"], title: "Synthetic title", description: "Synthetic description",
    listingCopySuggestion: { title: "Suggested title", description: "Suggested description", context: "safe-context", editVersion: 2 },
    step: 3, modelCleared: true,
  });
  const identity = { accountKey: "account-a", productKey: "product-a", revisionId: "revision-a", packagingId: "pack-a", packagingVersion: 3 };
  assert.equal(publishRecoverySnapshotMatches(restored, identity), true);
  assert.equal(publishRecoverySnapshotMatches(restored, { ...identity, revisionId: "revision-b" }), false);
  assert.equal(publishRecoverySnapshotMatches(restored, { ...identity, accountKey: "account-b" }), false);
  assert.equal(publishRecoverySnapshotMatches(restored, { ...identity, packagingVersion: 4 }), false);
  const restoreStart = source.indexOf("  async function restorePublishRecovery() {");
  const restoreEnd = source.indexOf("\n  async function restoreServerOptionalTaskStatus", restoreStart);
  const restore = source.slice(restoreStart, restoreEnd);
  assert.match(restore, /state\.optionalAi\.taskId = saved\.aiTaskIds\?\.optional_attributes \|\| "";[\s\S]*?restoreServerOptionalTaskStatus\(state\.optionalAi\.taskId, state\.targetRevision\)/,
    "refresh restores the saved task ID against the current revision");
  assert.match(restore, /pointer\.revisionId !== state\.targetRevision[\s\S]*?return false;/,
    "a draft from an old revision is rejected before restoring its task ID");
  const statusStart = source.indexOf("  async function restoreServerOptionalTaskStatus(");
  const statusEnd = source.indexOf("\n  async function restorePublishRecoverySettled()", statusStart);
  const statusRestore = source.slice(statusStart, statusEnd);
  assert.match(statusRestore, /revisionId !== state\.targetRevision[\s\S]*?expectedCategory !== \(state\.category\?\.category_id \|\| ""\)[\s\S]*?expectedHero !== \(state\.heroRef \|\| ""\)/,
    "server task recovery stops if revision, category, or hero context changes");
  assert.match(statusRestore, /status\.task_id !== taskId \|\| status\.source_revision_id !== revisionId/,
    "server task recovery rejects a mismatched task or source revision");
  const keyIdentity = { accountKey: "account-a", productKey: "product-a", packagingId: "pack-a", revisionId: "revision-a" };
  assert.notEqual(publishRecoveryStorageKey({ actor: "user-a", ...keyIdentity }),
    publishRecoveryStorageKey({ actor: "user-b", ...keyIdentity }));
  assert.notEqual(publishRecoveryStorageKey({ actor: "user-a", ...keyIdentity }),
    publishRecoveryStorageKey({ actor: "user-a", ...keyIdentity, accountKey: "account-b" }));
  assert.notEqual(publishRecoveryStorageKey({ actor: "user-a", ...keyIdentity }),
    publishRecoveryStorageKey({ actor: "user-a", ...keyIdentity, revisionId: "revision-b" }));
  assert.equal(publishRecoveryTargetKey("", "product-a"), "");
  assert.equal(publishRecoveryStorageKey({ actor: "user-a", accountKey: "", productKey: "product-a" }), "");
  assert.equal(sanitizePublishRecoverySnapshot({ ...input, version: 99 }), null);
  const fixedBundle = sanitizePublishRecoverySnapshot({ version: 1, selected: [{ sale_identity: "pack-a-v3", price: "30000", qty: "2", units: "3" }] });
  assert.equal(fixedBundle.selected[0].sale_identity, "pack-a-v3");
  assert.equal(fixedBundle.selected[0].internal_sku, "");
});

test("automatic AI stays suppressed while restoration applies and resumes after a user context change", async () => {
  const { publishRecoveryBlocksAutomaticAi, publishRecoveryContextChanged, publishRecoveryMayPersist } = await loadChannelModule();
  const restoring = { recoveryApplying: true, localRecoveryRestored: true };
  assert.equal(publishRecoveryBlocksAutomaticAi(restoring), true);
  assert.equal(publishRecoveryContextChanged(restoring), false);
  assert.equal(restoring.localRecoveryRestored, true);
  const restored = { recoveryApplying: false, localRecoveryRestored: true };
  assert.equal(publishRecoveryBlocksAutomaticAi(restored), true);
  assert.equal(publishRecoveryContextChanged(restored), true);
  assert.equal(publishRecoveryBlocksAutomaticAi(restored), false);
  const persistable = { mode: "new", hasPlan: false, confirmed: false, canWrite: true,
    productLoaded: true, accountReady: true, revisionId: "revision-a" };
  assert.equal(publishRecoveryMayPersist({ ...persistable, restoreSettled: false }), false);
  assert.equal(publishRecoveryMayPersist({ ...persistable, restoreSettled: true }), true);
});

test("recovery repaints the saved wizard step even while background work is busy", async () => {
  const start = source.indexOf("  function paintSteps() {");
  const end = source.indexOf("\n  function wizardHint()", start);
  assert.ok(start >= 0 && end > start, "actual paintSteps implementation is present");
  const paintSteps = new Function("state", "WIZARD_STEPS", "document", "$", "caps",
    "isAttributeAnalysisBusy", "isListingCopyBusy", "wizardHint", "syncAttributeAnalysisBusy",
    `${source.slice(start, end)}; return paintSteps;`);
  const gotoStart = source.indexOf("  function gotoStep(step, { restoring = false } = {}) {");
  const gotoEnd = source.indexOf("\n  function bindStepNav()", gotoStart);
  assert.ok(gotoStart >= 0 && gotoEnd > gotoStart, "actual gotoStep implementation is present");

  const makeNode = (step = "") => ({
    dataset: step ? { wizardPane: String(step) } : {}, attributes: {}, classList: { toggle() {} },
    hidden: false, disabled: false, textContent: "", value: "",
    setAttribute(name, value) { this.attributes[name] = value; },
    removeAttribute(name) { delete this.attributes[name]; },
    scrollIntoView() {},
  });
  const steps = [1, 2, 3, 4].map((step) => ({ step, title: `step ${step}` }));
  const panes = [1, 2, 3, 4].map(makeNode);
  const stepNodes = new Map(steps.map(({ step }) => [step, makeNode()]));
  const prev = makeNode(), next = makeNode(), hint = makeNode();
  const documentStub = {
    querySelector(selector) {
      const stepMatch = selector.match(/data-wizard-step="(\d+)"/);
      if (stepMatch) return stepNodes.get(Number(stepMatch[1]));
      if (selector === ".wizard-pane") return panes[0];
      return null;
    },
    querySelectorAll(selector) { return selector === ".wizard-pane" ? panes : []; },
  };
  const $ = (id) => ({ "wizard-prev": prev, "wizard-next": next, "wizard-hint": hint })[id] || makeNode();
  const state = { step: 1, categorySchema: [], category: { category_id: "family-a" },
    localRecoveryRestored: true, recoveryApplying: false };
  const busy = () => true;
  const paint = paintSteps(state, steps, documentStub, $, { canWrite: true }, busy, busy,
    () => "hint", () => {});
  let paintedContent = 0, scheduled = 0;
  const gotoStep = new Function("state", "isAttributeAnalysisBusy", "isListingCopyBusy",
    "suspendOptionalAi", "syncStep3Rows", "paintStep4", "ensureContentPainted", "startOptionalAttributeAnalysis",
    "schedulePublishRecovery", "paintSteps", "maybeAutoRecommendParisCategory", "maybeAutoGenerateListingCopy", "document",
    `${source.slice(gotoStart, gotoEnd)}; return gotoStep;`)(state, busy, busy, () => {}, () => {}, () => {},
      () => { paintedContent++; }, () => {}, () => { scheduled++; }, paint, () => {}, () => {}, documentStub);

  gotoStep(2); // Unforced navigation remains guarded while a busy indicator is active.
  assert.equal(state.step, 1);
  assert.equal(panes[0].hidden, false);
  gotoStep(2, { restoring: true });
  assert.equal(state.step, 2);
  assert.equal(panes[0].hidden, true);
  assert.equal(panes[1].hidden, false);
  assert.equal(paintedContent, 1);
  assert.equal(scheduled, 1);
  assert.equal(next.disabled, true, "restored pane remains safely locked until background work settles");
  assert.match(source.slice(source.indexOf("state.step = saved.step;"), source.indexOf("setRecoveryStatus(\"已从此浏览器恢复")),
    /gotoStep\(state\.step, \{ restoring: true \}\)/);
});

test("local and server draft restoration repaint Paris pricing controls from restored state", async () => {
  const localStart = source.indexOf("  async function restorePublishRecovery() {");
  const localEnd = source.indexOf("\n  async function restorePublishRecoverySettled()", localStart);
  const localRestore = source.slice(localStart, localEnd);
  const localState = localRestore.indexOf("state.parisPricing = { ...state.parisPricing, storePriceId");
  const localPaint = localRestore.indexOf("paintParisPricingOptions();", localState);
  const localNavigation = localRestore.indexOf("gotoStep(state.step, { restoring: true });", localState);
  assert.ok(localState >= 0 && localPaint > localState && localNavigation > localPaint,
    "local snapshot state must repaint the site/same-price/override controls before restored navigation");

  const serverStart = source.indexOf("  function fromPlanView(plan) {");
  const serverEnd = source.indexOf("\n  async function initResume()", serverStart);
  const serverRestore = source.slice(serverStart, serverEnd);
  const serverState = serverRestore.indexOf("state.parisPricing = { ...state.parisPricing,");
  const serverPaint = serverRestore.indexOf("paintParisPricingOptions();", serverState);
  assert.ok(serverState >= 0 && serverPaint > serverState,
    "server draft state, including legacy single-site plans, must repaint pricing controls on reopen");
  assert.match(serverRestore.slice(serverState, serverPaint),
    /selectedStorePriceIds: \[\.\.\.new Set\(\[storePriceId, \.\.\.additionalStorePriceIds\]/,
    "reopening a legacy plan selects only its stored primary site");

  const gotoStart = source.indexOf("  function gotoStep(step, { restoring = false } = {}) {");
  const gotoEnd = source.indexOf("\n  function bindStepNav()", gotoStart);
  const goto = source.slice(gotoStart, gotoEnd);
  assert.match(goto, /if \(step === 3\) \{\s*syncStep3Rows\(\);\s*paintParisPricingOptions\(\);/,
    "entering step three renders extra-site inputs for the current selected SKU set");
});

test("Paris recovery hydrates before showing the wizard and resumes on complete category choices", () => {
  const start = source.indexOf("  async function initResume() {");
  const end = source.indexOf("\n  function populateAccountSelectFromPlan", start);
  const resume = source.slice(start, end);
  assert.match(resume, /正在恢复草稿原资料/);
  assert.match(resume, /wizard\.hidden = true/);
  assert.match(resume, /loadRecoveryPreview\(\{ captureContent: false \}\)/);
  assert.match(resume, /gotoStep\(2, \{ restoring: true \}\)/);
  assert.match(resume, /void requestCategoryRecommendation\(\)/);
  assert.match(resume, /重试恢复读取/);
  assert.match(source, /function paintParisRecoveryCategoryOptions\(/);
  assert.match(source, /confirmParisRecommendation\(candidate\)/);
  assert.match(source, /站点资格：尚未读取（未知）/);
  assert.match(source, /候选已包含完整家族与具体类目；选择一行即可同时应用两者。/);
  assert.match(source, /paris-family-options.*scrollIntoView/);
  assert.match(source, /leafGroup\.hidden = recoveryPicker/);
  assert.match(source, /row\.family_id, row\.family_name, row\.category_id, row\.category_name, row\.official_path/);
  assert.match(source, /replace\(\/\^推荐理由/);
  assert.match(source, /category_invalid: "平台判定该类目无效或不可用"/);
  assert.match(template, /id="plan-hydration-status"[^>]*aria-live="polite"/);
});

test("new Paris drafts resolve the recovery gate and keep failed reads retryable", async () => {
  const { parisRecoveryPreviewNeeded } = await loadChannelModule();
  assert.equal(parisRecoveryPreviewNeeded({ channel: "paris", planStatus: "draft", previewStatus: "idle" }), true);
  assert.equal(parisRecoveryPreviewNeeded({ channel: "mercado_libre", planStatus: "draft", previewStatus: "idle" }), false);
  assert.equal(parisRecoveryPreviewNeeded({ channel: "paris", planStatus: "confirmed", previewStatus: "idle" }), false);
  assert.equal(parisRecoveryPreviewNeeded({ channel: "paris", planStatus: "draft", previewStatus: "error" }), false);

  const ensureStart = source.indexOf("  async function ensureDraft() {");
  const ensureEnd = source.indexOf("\n  async function runSaveDraft()", ensureStart);
  const ensure = source.slice(ensureStart, ensureEnd);
  assert.match(ensure, /parisRecoveryPreviewNeeded\(\{ channel: plan\.channel, planStatus: plan\.status,[\s\S]*?await loadRecoveryPreview\(\{ captureContent: true \}\)/,
    "saving a newly created Paris draft must resolve its source recovery state before returning");

  const previewStart = source.indexOf("  async function loadRecoveryPreview(");
  const previewEnd = source.indexOf("\n  function recoveryConfirmationBody", previewStart);
  const preview = source.slice(previewStart, previewEnd);
  assert.match(preview, /err\?\.reason === "not_recovery_plan"[\s\S]*?status = "ordinary"[\s\S]*?status = "error"/,
    "only an explicit non-recovery response clears the gate; read failures remain errors");
  assert.match(source, /button\("重试读取恢复差异"[^]*?loadRecoveryPreview\(\{ retry: true \}\)/,
    "a failed read keeps the existing explicit retry action");
  const confirmStart = source.indexOf("  async function runConfirm() {");
  const confirmEnd = source.indexOf("\n  function lockWizardAfterConfirm()", confirmStart);
  const confirm = source.slice(confirmStart, confirmEnd);
  const unresolvedGate = confirm.indexOf('if (plan.channel === "paris" && !["ready", "ordinary"].includes(recoveryPreview.status))');
  const sendAction = confirm.indexOf('const confirmBody = { action: "confirm" };');
  assert.ok(unresolvedGate >= 0 && sendAction > unresolvedGate,
    "a failed or pending preview cannot fall through to the confirm API request");
});

test("Paris draft recovery repaints the dedicated SKU table from recovered state", () => {
  const start = source.indexOf("  async function restorePublishRecovery() {");
  const end = source.indexOf("\n  async function restoreServerOptionalTaskStatus", start);
  const restore = source.slice(start, end);
  const stateRestore = restore.indexOf("state.variationAttributes = Object.fromEntries(");
  const categoryPaint = restore.indexOf('paintCategoryAttributes($("category-attributes"));', stateRestore);
  const parisPaint = restore.indexOf("if (isParisTarget()) paintParisVariantAttributes();", categoryPaint);
  const nextStep = restore.indexOf("gotoStep(state.step, { restoring: true });", parisPaint);
  assert.ok(stateRestore >= 0 && categoryPaint > stateRestore && parisPaint > categoryPaint && nextStep > parisPaint,
    "the recovered Paris variation values and dimensions must repaint the separate per-SKU table before the wizard is shown");
});

test("generic variation repaint routes Paris AI and recovered values to its dedicated SKU table", () => {
  const variationStart = source.indexOf("  function paintVariationPanel() {");
  const variationEnd = source.indexOf("\n  //:", variationStart);
  const variation = source.slice(variationStart, variationEnd);
  assert.match(variation, /if \(isParisTarget\(\)\) \{\s*host.hidden = true;\s*paintParisVariantAttributes\(\);\s*return;/,
    "the shared repaint entry point must update the visible Paris table instead of only hiding the ML panel");

  const parisStart = source.indexOf("  function paintParisVariantAttributes() {");
  const parisEnd = source.indexOf("\n  function changeParisPrimaryStore", parisStart);
  const parisPaint = source.slice(parisStart, parisEnd);
  assert.doesNotMatch(parisPaint, /paintVariationPanel\(\)/,
    "the Paris painter must not recurse back through the shared repaint entry point");

  const categoryStart = source.indexOf("  function paintCategoryAttributes(host) {");
  const categoryEnd = source.indexOf("\n  function optionalAiContext", categoryStart);
  assert.match(source.slice(categoryStart, categoryEnd), /\n    paintVariationPanel\(\);\n  \}/,
    "ordinary category repaint must reach the shared Paris-aware painter");

  const applyStart = source.indexOf("  function applyVariantAiSuggestions() {");
  const applyEnd = source.indexOf("\n  async function requestOptionalAttributes", applyStart);
  const apply = source.slice(applyStart, applyEnd);
  assert.match(apply, /state\.variationAttributes = result\.values;[\s\S]*?paintVariationPanel\(\);/,
    "AI-applied values must repaint after updating state");
  assert.match(source, /const variantMerge = applyVariantAiSuggestions\(\);[\s\S]*?paintCategoryAttributes\(\$\("category-attributes"\)\);/,
    "restored asynchronous AI results must use the same route");
});

test("Paris policy defaults keep provenance through merge, SKU sharing, UI label, recovery, and leaf invalidation", async () => {
  const { ATTRIBUTE_SOURCE_ZH, mergeOptionalAttributes, mergeVariantAttributes,
    mergeSharedAttributeToVariants, clearAiSourcedAttributeValues, sanitizePublishRecoverySnapshot } = await loadChannelModule();
  assert.equal(ATTRIBUTE_SOURCE_ZH.paris_policy_default, "已确认默认规则 · 请审核");
  assert.match(source, /defaultedAttributes:\s*data\.defaulted_attributes/);
  assert.match(source, /state\.optionalAi\.defaultedVariantAttributes = data\.defaulted_variant_attributes/);
  assert.match(source, /\["ai", "paris_policy_default"\]\.includes\(state\.attributeSources\[id\]\)/);

  const product = mergeOptionalAttributes({
    schema: [
      { attribute_id: "MATERIAL", allow_variations: false, domain: ["Poliéster"] },
      { attribute_id: "WASHABLE", allow_variations: false, domain: ["No", "Sí"] },
      { attribute_id: "MANUAL", allow_variations: false },
      { attribute_id: "EXISTING", allow_variations: false },
      { attribute_id: "OLD_AI", allow_variations: false },
    ],
    existing: { MANUAL: "operador", EXISTING: "actual", OLD_AI: "ai anterior" },
    sources: { MANUAL: "manual", EXISTING: "product", OLD_AI: "ai" },
    suggestions: { MATERIAL: "Poliéster", WASHABLE: "No", MANUAL: "default", EXISTING: "reemplazo", OLD_AI: "default" },
    defaultedAttributes: ["MATERIAL", "WASHABLE", "MANUAL", "EXISTING", "OLD_AI"],
  });
  assert.deepEqual(product.values, { MANUAL: "operador", EXISTING: "actual", OLD_AI: "ai anterior",
    MATERIAL: "Poliéster", WASHABLE: "No" });
  assert.deepEqual(product.sources, { MANUAL: "manual", EXISTING: "product",
    OLD_AI: "ai", MATERIAL: "paris_policy_default", WASHABLE: "paris_policy_default" });
  assert.deepEqual(product.filled, ["MATERIAL", "WASHABLE"]);

  const selected = [{ internal_sku: "sku-a", variant_key: "red" }, { internal_sku: "sku-b", variant_key: "blue" },
    { internal_sku: "sku-c", variant_key: "green" }];
  const variant = mergeVariantAttributes({
    schema: [{ attribute_id: "COLOR", allow_variations: true, domain: ["Rojo", "Azul"] }], dims: ["COLOR"], selected,
    existing: { "sku-a": { COLOR: "manual-color" }, "sku-b": { COLOR: "Azul" }, "sku-c": { COLOR: "Rojo anterior" } },
    sources: { "sku-a": { COLOR: "manual" }, "sku-b": { COLOR: "product" }, "sku-c": { COLOR: "ai" } },
    suggestions: { red: { COLOR: "Rojo" }, blue: { COLOR: "Azul" }, green: { COLOR: "Rojo" } },
    defaultedVariantAttributes: { red: ["COLOR"], blue: ["COLOR"], green: ["COLOR"] },
  });
  assert.deepEqual(variant.values, { "sku-a": { COLOR: "manual-color" }, "sku-b": { COLOR: "Azul" },
    "sku-c": { COLOR: "Rojo anterior" } });
  assert.deepEqual(variant.sources, { "sku-a": { COLOR: "manual" }, "sku-b": { COLOR: "product" }, "sku-c": { COLOR: "ai" } });
  const filledVariant = mergeVariantAttributes({
    schema: [{ attribute_id: "COLOR", allow_variations: true, domain: ["Rojo"] }], dims: ["COLOR"],
    selected: [selected[0]], suggestions: { red: { COLOR: "Rojo" } },
    defaultedVariantAttributes: { red: ["COLOR"] },
  });
  assert.equal(filledVariant.values["sku-a"].COLOR, "Rojo");
  assert.equal(filledVariant.sources["sku-a"].COLOR, "paris_policy_default");
  assert.deepEqual(filledVariant.filled, [{ sku: "sku-a", attributeId: "COLOR" }]);
  const shared = mergeSharedAttributeToVariants({ attributeId: "MATERIAL", value: "Poliéster",
    source: "paris_policy_default", selected: [selected[0]] });
  assert.equal(shared.values["sku-a"].MATERIAL, "Poliéster");
  assert.equal(shared.sources["sku-a"].MATERIAL, "paris_policy_default");

  const snapshot = sanitizePublishRecoverySnapshot({ version: 1,
    accountKey: "account-a", productKey: "product-a", revisionId: "revision-a",
    categoryAttributes: { MATERIAL: "Poliéster" }, attributeSources: { MATERIAL: "paris_policy_default" },
    variationAttributes: { "sku-a": { COLOR: "Rojo" } },
    variationAttributeSources: { "sku-a": { COLOR: "paris_policy_default" } },
  });
  assert.equal(snapshot.attributeSources.MATERIAL, "paris_policy_default");
  assert.equal(snapshot.variationAttributeSources["sku-a"].COLOR, "paris_policy_default");

  const cleared = clearAiSourcedAttributeValues({
    attributes: { MATERIAL: "Poliéster", HUMAN: "preserve" },
    attributeSources: { MATERIAL: "paris_policy_default", HUMAN: "manual" },
    variationAttributes: { "sku-a": { COLOR: "Rojo", SIZE: "M" } },
    variationAttributeSources: { "sku-a": { COLOR: "paris_policy_default", SIZE: "manual" } },
  });
  assert.deepEqual(cleared.attributes, { HUMAN: "preserve" });
  assert.deepEqual(cleared.attributeSources, { HUMAN: "manual" });
  assert.deepEqual(cleared.variationAttributes, { "sku-a": { SIZE: "M" } });
  assert.deepEqual(cleared.variationAttributeSources, { "sku-a": { SIZE: "manual" } });
});

test("subsequent dimension replays use the current response default metadata", () => {
  const applyStart = source.indexOf("  function applyVariantAiSuggestions() {");
  const applyEnd = source.indexOf("\n  async function requestOptionalAttributes", applyStart);
  assert.ok(applyStart >= 0 && applyEnd > applyStart);
  assert.match(source.slice(applyStart, applyEnd),
    /const defaultedVariantAttributes = state\.optionalAi\.defaultedVariantAttributes \|\| \{\}/);

  const responseStart = source.indexOf("state.optionalAi.defaultedVariantAttributes = data.defaulted_variant_attributes");
  const responseEnd = source.indexOf("const variantMerge = applyVariantAiSuggestions();", responseStart);
  assert.ok(responseStart >= 0 && responseEnd > responseStart,
    "the response default map is stored before initial application");
  const successStart = source.indexOf("state.optionalAi = { ...state.optionalAi, status: \"success\", context, request: requestId", responseEnd);
  assert.ok(successStart >= 0);
  assert.match(source.slice(successStart, source.indexOf("};", successStart)),
    /defaultedVariantAttributes: state\.optionalAi\.defaultedVariantAttributes \|\| \{\}/);
  assert.match(source.slice(source.indexOf("function invalidateOptionalAi()"), applyStart),
    /defaultedVariantAttributes: \{\}/, "context invalidation clears stale per-response metadata");
});

test("successful optional AI completion retains task identity and clears loading/error state", () => {
  const marker = 'state.optionalAi = { ...state.optionalAi, status: "success", context, request: requestId, attempted: true, error: ""';
  const successStart = source.indexOf(marker);
  const literalStart = source.indexOf("{", successStart);
  const literalEnd = source.indexOf("};", literalStart);
  assert.ok(successStart >= 0 && literalStart > successStart && literalEnd > literalStart,
    "could not locate the successful task result state update");
  const literal = source.slice(literalStart, literalEnd + 1);
  const makeSuccessState = new Function("state", "context", "requestId", "filledProduct", "filledVariant",
    "unfilled", "reviewRequiredAttributes", "reviewRequiredVariantAttributes", "data", `return (${literal});`);
  const completed = makeSuccessState({ optionalAi: { status: "loading", error: "stale error",
    taskId: "01a0b123-4567-7788-8899-0123456789ab", taskStorageKey: "task-storage-key",
    taskTerminal: false, taskResult: { attributes: { MATERIAL: "Cotton" } }, autoAttemptContext: "current" } },
  "current-context", 8, ["MATERIAL"], 1, {}, [], {}, { prompt_revision: "prompt-v1" });
  assert.equal(completed.status, "success");
  assert.equal(completed.error, "", "success must clear an earlier loading/error message");
  assert.equal(completed.context, "current-context");
  assert.equal(completed.request, 8);
  assert.equal(completed.taskId, "01a0b123-4567-7788-8899-0123456789ab");
  assert.equal(completed.taskStorageKey, "task-storage-key");
  assert.equal(completed.taskTerminal, true);
  assert.deepEqual(completed.taskResult, { attributes: { MATERIAL: "Cotton" } });
});


test("draft recovery retains explicit chart row metadata without selecting it as a dimension", () => {
  const recover = loadExportedFunction("recoveredVariantValueIds");
  const dimensions = new Set(["COLOR", "SIZE"]);
  assert.deepEqual([...recover(dimensions, { sizeGridId: "8174398" })], ["COLOR", "SIZE", "SIZE_GRID_ROW_ID"]);
  assert.deepEqual([...dimensions], ["COLOR", "SIZE"]);
  assert.equal(recover(dimensions).has("SIZE_GRID_ROW_ID"), false);
  assert.equal(recover(dimensions, { isParis: true, sizeGridId: "8174398" }).has("SIZE_GRID_ROW_ID"), false);
});
