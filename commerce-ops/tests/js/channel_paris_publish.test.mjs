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
