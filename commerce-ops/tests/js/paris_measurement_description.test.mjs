import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

const source = fs.readFileSync(new URL("../../src/commerce_ops/web/static/js/channel.js", import.meta.url), "utf8");
const start = source.indexOf("const PARIS_MEASUREMENT_TYPES =");
const end = source.indexOf("/** Paris official domains", start);
assert.ok(start >= 0 && end > start, "could not locate Paris measurement description helpers");
const helperSource = source.slice(start, end).replaceAll("export function", "function");
const helpers = new Function(`${helperSource}\nreturn {parisMeasurementGuide, parisDescriptionBase, appendParisMeasurementGuide};`)();

const rows = [
  {record_key: "r1", sku_refs: ["sku-red", "sku-blue"], size_label: "M", measurement_type: "garment",
    values: [{label_es: "Largo", minimum: "62", maximum: "64", unit: "cm"}]},
];
const options = [
  {internal_sku: "sku-red", active: true, dimensions: {size: "M", color: "Rojo"}},
  {internal_sku: "sku-blue", active: true, dimensions: {size: "M", color: "Azul"}},
];

test("renders one factual row for a record shared by selected color SKUs", () => {
  const guide = helpers.parisMeasurementGuide({revision_id: "rev-1", records: rows}, "rev-1",
    [{internal_sku: "sku-red"}, {internal_sku: "sku-blue"}], options);
  assert.equal(guide, "---\nGuía de tallas\nTalla M — Medidas de la prenda: Largo: 62–64 cm");
  const exact = helpers.parisMeasurementGuide({revision_id: "rev-1", records: [{...rows[0],
    values: [{label_es: "Pecho", minimum: "80", maximum: "80", unit: "cm"}]}]}, "rev-1",
  [{internal_sku: "sku-red"}], options);
  assert.match(exact, /Pecho: 80 cm/);
  assert.doesNotMatch(exact, /80–80/);
});

test("keeps differing facts tied to their variant and handles one_size literally", () => {
  const data = {revision_id: "rev-1", records: [
    {...rows[0], sku_refs: ["sku-red"]},
    {record_key: "r2", sku_refs: ["sku-blue"], size_label: "M", measurement_type: "garment",
      values: [{label_es: "Largo", minimum: "65", maximum: "67", unit: "cm"}]},
    {record_key: "r3", sku_refs: ["sku-one"], size_label: "M", measurement_type: "flat", values: []},
  ]};
  const guide = helpers.parisMeasurementGuide(data, "rev-1", [{internal_sku: "sku-red"}, {internal_sku: "sku-blue"},
    {internal_sku: "sku-one"}], [...options, {internal_sku: "sku-one", active: true, dimensions: {size: "one_size"}}]);
  assert.match(guide, /Talla M \(Azul\) — Medidas de la prenda: Largo: 65–67 cm/);
  assert.match(guide, /Talla M \(Rojo\) — Medidas de la prenda: Largo: 62–64 cm/);
  assert.match(guide, /Talla única$/);
  assert.doesNotMatch(guide, /Talla M\b.*Talla única/);
});

test("omits unselected, archived, mismatched, and unmeasured facts without inventing numbers", () => {
  const data = {revision_id: "rev-1", records: [
    {record_key: "r1", sku_refs: ["sku-blue"], size_label: "L", measurement_type: "body", values: []},
  ]};
  assert.equal(helpers.parisMeasurementGuide(data, "rev-2", [{internal_sku: "sku-blue"}], options), "");
  assert.equal(helpers.parisMeasurementGuide(data, "rev-1", [{internal_sku: "sku-blue"}],
    [{...options[1], active: false}]), "");
  assert.equal(helpers.parisMeasurementGuide(data, "rev-1", [{internal_sku: "sku-red"}], options), "");
  assert.equal(helpers.parisMeasurementGuide({revision_id: "rev-1", records: []}, "rev-1", [], options), "");
});

test("replaces only the generated trailing guide and preserves the manual base", () => {
  const guide = "---\nGuía de tallas\nTalla M — Medidas de la prenda: Largo: 62–64 cm";
  const combined = helpers.appendParisMeasurementGuide("Descripción manual.", guide);
  assert.equal(helpers.appendParisMeasurementGuide(combined, guide), combined);
  assert.equal(helpers.parisDescriptionBase(combined, guide), "Descripción manual.");
  assert.equal(helpers.parisDescriptionBase("Descripción manual\n\n---\nGuía de tallas\nTalla personal", guide),
    "Descripción manual\n\n---\nGuía de tallas\nTalla personal");
  assert.equal(helpers.appendParisMeasurementGuide("Texto del usuario\nGuía personal", ""), "Texto del usuario\nGuía personal");
});
