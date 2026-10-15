import assert from "node:assert/strict";
import fs from "node:fs";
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
