"""发布第 2 步内容预填定向测试（商品事实 → 渠道属性确定性映射）。

范围与边界：

- 只测试 ``channel.js`` 的**纯函数**（Node 驱动；无 Node 时跳过）与静态源码/模板
  合同；不访问渠道 API / Application Service / Repository / 真实数据根。
- 覆盖真实行为：品牌保留与默认（Genérica，重音不敏感匹配官方值域）、MODEL 已有
  型号优先否则合并 Listing=商品编码 / 独立 Listing=SKU 编码、人工值（含手动清空）
  不被重绘/重映射/切换组合方式覆盖、值域限制（官方值域外留空“待补充”）、多商品
  切换状态清理、必填优先分组与可选折叠、中文标签附官方 ID、来源中文提示。
- 全部使用合成数据；不读取正式数据根 / workspace / state / secrets / 日志 / 媒体 /
  环境变量，不访问网络。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.pages import channel as channel_pages

SECRET = "s7-content-prefill-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "peter": Role.PUBLISHER,
    "dana": Role.ADMIN,
}
PLAN_ID = "pln-prefill-0001"

_JS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "channel.js"
)
_SIZE_GUIDANCE_JS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "channel_size_guidance.js"
)
_CSS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "css" / "channel.css"
)

#: 合成官方 Schema（与真实 CategoryAttribute 公开投影同形）。
SCHEMA = [
    {"attribute_id": "BRAND", "required": True, "domain": ["Genérica", "ACME"], "allow_variations": False},
    {"attribute_id": "MODEL", "required": True, "domain": None, "allow_variations": False},
    {"attribute_id": "MATERIAL", "required": False, "domain": None, "allow_variations": False},
    {"attribute_id": "MEDIDAS", "required": False, "domain": ["30 x 40 cm"], "allow_variations": False},
    {"attribute_id": "COLOR", "required": True, "domain": ["rojo", "azul"], "allow_variations": True},
]


def _resolver() -> FixedUserAccessResolver:
    return FixedUserAccessResolver(dict(USERS))


def build_app() -> Any:
    app = create_app(
        resolve_user_role=_resolver(),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(channel_pages.router)
    return app


def client_for(app: Any, user: str) -> TestClient:
    return TestClient(app, headers={X_AUTHENTICATED_USER: user}, follow_redirects=True)


def _src() -> str:
    return _JS_PATH.read_text(encoding="utf-8")


def _code_only() -> str:
    import re

    src = _src()
    src = re.sub(r"/\*[\s\S]*?\*/", "", src)
    src = re.sub(r"//[^\n]*", "", src)
    return src


def test_default_members_and_attribute_assistance_merge_are_stable(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = _JS_PATH.read_text(encoding="utf-8").replace(
        "/static/js/channel_size_guidance.js?v=size-guidance-ui-v1", "./channel_size_guidance.mjs"
    )
    (tmp_path / "channel.mjs").write_text(source, encoding="utf-8")
    (tmp_path / "channel_size_guidance.mjs").write_bytes(
        (_JS_PATH.parent / "channel_size_guidance.js").read_bytes()
    )
    driver = tmp_path / "attribute-ui-assist.mjs"
    driver.write_text(r'''
import * as m from './channel.mjs';
import assert from 'node:assert/strict';

const options=[{internal_sku:'SKU-A',variant_key:'a',variant_id:'v-a'},
  {internal_sku:'SKU-B',variant_key:'b',variant_id:'v-b'}];
const first=m.initializeDefaultMemberSelection({options,initialized:false,defaultPriceFor:sku=>sku==='SKU-A'?'100':''});
assert.equal(first.defaulted,true);
assert.equal(first.initialized,true);
assert.deepEqual(first.selected.map(item=>item.internal_sku),['SKU-A','SKU-B']);
assert.equal(first.selected[0].price,'100');
assert.deepEqual(m.initializeDefaultMemberSelection({selected:first.selected,options,initialized:first.initialized}).selected,
  first.selected,'a second render preserves the initial selection');
const cancelled=m.initializeDefaultMemberSelection({selected:[],options,initialized:true});
assert.deepEqual(cancelled,{selected:[],initialized:true,defaulted:false},'manual full cancellation is not reselected');
const restored=m.initializeDefaultMemberSelection({selected:[{internal_sku:'SKU-B',price:'250'}],options,initialized:true});
assert.deepEqual(restored.selected,[{internal_sku:'SKU-B',price:'250'}],'saved draft membership and prices survive rendering');
assert.deepEqual(m.initializeDefaultMemberSelection({selected:[],options,initialized:false}).selected.map(x=>x.internal_sku),
  ['SKU-A','SKU-B'],'reset for a different product gets the new default');

const schema=[{attribute_id:'MATERIAL',domain:['Microfibra','Algodón'],allow_custom_value:false},
  {attribute_id:'MAIN_MATERIAL',domain:['Microfibra'],allow_custom_value:false},
  {attribute_id:'MODEL_YEAR',domain:['2025'],allow_custom_value:true},
  {attribute_id:'MEASURE',value_type:'number_unit',domain:['82 cm'],allow_custom_value:false}];
const filled=m.prefillChannelAttributes({schema,existing:{},auto:[],facts:{material:'microfibra',model_year:'2026'},mode:'one_listing_per_sku'});
assert.equal(filled.values.MATERIAL,'Microfibra','material facts map to the official canonical value');
assert.equal(filled.values.MAIN_MATERIAL,'Microfibra','known official material aliases do not block legal values');
assert.equal(filled.values.MODEL_YEAR,'2026','official allow_custom_value permits an out-of-domain fact');
assert.equal(m.attributeUsesEditableText(schema[2]),true,'allow_custom_value keeps a domain-backed attribute editable');
assert.equal(m.attributeUsesEditableText(schema[3]),true,'number_unit remains an editable input');
assert.equal(m.attributeUsesEditableText({attribute_id:'COLOR',domain:['rojo'],allow_custom_value:false}),false,
  'closed official enumerations remain restricted');

const merged=m.mergeOptionalAttributes({schema:[schema[0],schema[2],schema[3]],suggestions:{
  MATERIAL:'microfibra',MODEL_YEAR:'2030',MEASURE:'83 cm'}});
assert.deepEqual(merged.values,{MATERIAL:'Microfibra',MODEL_YEAR:'2030'},
  'suggestions normalize legal official values and allow custom values; a closed number_unit domain still validates');
const factual=m.mergeOptionalAttributes({schema:[schema[0]],existing:{MATERIAL:'Algodón'},
  sources:{MATERIAL:'product'},suggestions:{MATERIAL:'Microfibra'}});
assert.equal(factual.values.MATERIAL,'Algodón','known product facts remain protected from a later model suggestion');
const emptyPrefill=m.mergeOptionalAttributes({schema:[schema[0]],existing:{MATERIAL:''},
  sources:{MATERIAL:'missing'},suggestions:{MATERIAL:'Microfibra'}});
assert.equal(emptyPrefill.values.MATERIAL,'Microfibra','a missing deterministic prefill does not lock out an evidence suggestion');
const customUnit=m.mergeOptionalAttributes({schema:[{attribute_id:'MEASURE',value_type:'number_unit',domain:['82 cm'],allow_custom_value:true}],
  suggestions:{MEASURE:'83 cm'}});
assert.deepEqual(customUnit.values,{MEASURE:'83 cm'});
const variants=m.mergeVariantAttributes({schema:[{attribute_id:'MATERIAL',allow_variations:true,
  domain:['Microfibra'],allow_custom_value:false}],dims:['MATERIAL'],
  selected:[{internal_sku:'SKU-A',variant_key:'a'}],suggestions:{a:{MATERIAL:'microfibra'}}});
assert.equal(variants.values['SKU-A'].MATERIAL,'Microfibra','SKU suggestions use the canonical legal domain value');
assert.deepEqual(m.unappliedVariantSuggestions({schema:[{attribute_id:'MATERIAL',allow_variations:true,
  domain:['Microfibra'],allow_custom_value:false}],dims:['MATERIAL'],selected:[{variant_key:'a'}],
  options:[{variant_key:'a',internal_sku:'SKU-A'}],suggestions:{a:{MATERIAL:'microfibra'}}}),[],
  'legal canonical values are not reported as unapplied');
''', encoding="utf-8")
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr

    src = _JS_PATH.read_text(encoding="utf-8")
    assert "const editableText = attributeUsesEditableText(attr);" in src
    assert "const editableText = attributeUsesEditableText(schema);" in src
    assert "memberSelectionInitialized = true;" in src[src.index("  function fromPlanView("):src.index("  async function initResume(")]


# ---------------------------------------------------------------------------
# Node 驱动：channel.js 纯函数事实
# ---------------------------------------------------------------------------

_JS_FACT_SCRIPT = r"""
import * as m from "./channel.mjs";

const schema = JSON.parse(process.env.SCHEMA_JSON);
const out = {};

out.env = {
  sources: Object.keys(m.ATTRIBUTE_SOURCE_ZH).sort().join(","),
  sourceZh: [
    m.ATTRIBUTE_SOURCE_ZH.product, m.ATTRIBUTE_SOURCE_ZH.default_brand,
    m.ATTRIBUTE_SOURCE_ZH.product_code, m.ATTRIBUTE_SOURCE_ZH.sku_code,
    m.ATTRIBUTE_SOURCE_ZH.published_listing, m.ATTRIBUTE_SOURCE_ZH.manual,
    m.ATTRIBUTE_SOURCE_ZH.missing,
  ].join(","),
  defaultBrand: m.DEFAULT_BRAND_TEXT,
  semanticZh: Object.keys(m.ATTRIBUTE_SEMANTIC_ZH).sort().join(","),
};

out.publishingEntry = {
  sourcesSurvivePrefill: m.prefillChannelAttributes({
    schema: [
      {attribute_id: "MATERIAL", domain: null},
      {attribute_id: "SIZE_GRID_ID", domain: null},
      {attribute_id: "BRAND", domain: ["ACME"]},
    ],
    existing: {MATERIAL: "Seda", SIZE_GRID_ID: "", BRAND: ""},
    sources: {MATERIAL: "published_listing", SIZE_GRID_ID: "missing", BRAND: "manual"},
    auto: [], mode: "one_listing_per_sku", facts: {material: "Lana", marca: "ACME"}, productKey: "prod-1",
  }),
  restoredVariationDims: m.defaultVariationDimsForSchema([
    {attribute_id: "COLOR", allow_variations: true},
    {attribute_id: "SIZE", allow_variations: true},
    {attribute_id: "BRAND", allow_variations: false},
    {attribute_id: "READONLY", allow_variations: true, read_only: true},
  ]),
  dedupedSources: m.publishedSourceRows({sources: [
    {plan: {plan_id: "p1", status: "confirmed", content: {}, frozen_payload: {}}, listing: {external_listing_id: "a", created_at: "2026-01-02"}},
    {plan: {plan_id: "p1", status: "confirmed", content: {}, frozen_payload: {}}, listing: {external_listing_id: "b", created_at: "2026-01-01"}},
    {plan: {plan_id: "draft", status: "draft", content: {}, frozen_payload: {}}, listing: {external_listing_id: "c"}},
    {plan: {plan_id: "unlinked", status: "confirmed", content: {}, frozen_payload: {}}, listing: {}},
  ]}).map((source) => source.plan.plan_id),
  uniqueSingleCategory: m.publishedCategoryIds([
    {plan: {packaging_id: null, units_per_sale: 1, content: {category_id: "CAT-SINGLE"}}},
    {plan: {packaging_id: "pack-2", units_per_sale: 2, content: {category_id: "CAT-2"}}},
  ], null),
  sourceSelection: (() => {
    const source = (planId, packagingId, categoryId, createdAt, options = {}) => ({
      plan: {plan_id: planId, packaging_id: packagingId, units_per_sale: options.units ?? (packagingId ? 2 : 1),
        packaging_kind: options.kind || "multipack", members: options.fixed ? [{packaging_kind: "fixed_bundle"}] : [],
        created_at: createdAt, content: {category_id: categoryId}},
      listing: {created_at: createdAt},
    });
    const oldSingle = source("single-old", null, "CAT-A", "2026-01-01");
    const newSingle = source("single-new", null, "CAT-A", "2026-02-01");
    const otherBundle = source("bundle-old", "bundle-old", "CAT-A", "2026-03-01", {units: 4});
    const currentBundle = source("bundle-current", "bundle-current", "CAT-A", "2026-04-01", {units: 3});
    const bundleConflict = source("bundle-conflict", "bundle-current", "CAT-B", "2026-05-01", {units: 3});
    const invalidSingles = [
      source("not-single-fixed", null, "CAT-A", "2026-06-01", {fixed: true, kind: "fixed_bundle"}),
      source("not-single-units", null, "CAT-A", "2026-07-01", {units: 2}),
      {...source("not-single-mixed-members", null, "CAT-A", "2026-08-01"), plan: {
        ...source("not-single-mixed-members", null, "CAT-A", "2026-08-01").plan,
        members: [{units_per_sale: 1}, {units_per_sale: 2}],
      }},
    ];
    const choose = (sources, packagingId, categoryId = "") =>
      m.selectPublishedPrefillSource(sources, {packagingId, categoryId})?.plan?.plan_id || null;
    return {
      bundlePrefersLatestSingle: choose([oldSingle, currentBundle, newSingle], "bundle-current"),
      exactBundleUsedWithoutSingle: choose([currentBundle, otherBundle], "bundle-current"),
      latestSameCategorySingle: choose([oldSingle, newSingle], "new-bundle"),
      categoryConflict: choose([oldSingle, source("single-other-category", null, "CAT-B", "2026-03-01")], "new-bundle"),
      currentBundleCategoryConflict: choose([currentBundle, bundleConflict], "bundle-current"),
      unrelatedBundleCannotSeedSingle: choose([otherBundle], null),
      malformedSingletonsCannotSeed: choose(invalidSingles, "new-bundle"),
      explicitSourceSurvivesConflict: m.selectPublishedPrefillSource([oldSingle, bundleConflict], {
        packagingId: "bundle-current", categoryId: "CAT-A", explicitSourceId: "bundle-conflict",
        explicitSelection: true,
      })?.plan?.plan_id || null,
      explicitClear: m.selectPublishedPrefillSource([oldSingle], {
        packagingId: "bundle-current", explicitSelection: true,
      })?.plan?.plan_id || null,
    };
  })(),
  imageBindings: [
    m.packagingHeroVersionId({packaging_id: "pack-2", kind: "multipack", hero_version_id: "hero-2"}, "hero-single"),
    m.packagingHeroVersionId({packaging_id: "pack-missing", kind: "multipack", hero_version_id: null}, "hero-single"),
    m.packagingHeroVersionId(null, "hero-single"),
    m.packagingHeroVersionId(null, "hero-single", "pack-2"),
    m.packagingHeroVersionId({kind: "fixed_bundle", hero_version_id: "wrong", hero_sha256: "a".repeat(64)}, "hero-single"),
  ],
  fixedIdentity: [
    m.sameFixedPackaging({packaging_id: "bundle-1", packaging_version: 2, members: [{components: [
      {internal_sku: "SKU-A", quantity: 1}, {internal_sku: "SKU-B", quantity: 2},
    ]}]}, {packaging_id: "bundle-1", version: 2, components: [
      {internal_sku: "SKU-B", quantity: 2}, {internal_sku: "SKU-A", quantity: 1},
    ]}),
    m.sameFixedPackaging({packaging_id: "bundle-1", packaging_version: 2, members: [{components: [
      {internal_sku: "SKU-A", quantity: 1}, {internal_sku: "SKU-B", quantity: 2},
    ]}]}, {packaging_id: "bundle-1", version: 3, components: [
      {internal_sku: "SKU-A", quantity: 1}, {internal_sku: "SKU-B", quantity: 2},
    ]}),
    m.sameFixedPackaging({packaging_id: "bundle-1", packaging_version: 2, members: [{components: [
      {internal_sku: "SKU-A", quantity: 1}, {internal_sku: "SKU-B", quantity: 2},
    ]}]}, {packaging_id: "bundle-1", version: 2, components: [
      {internal_sku: "SKU-A", quantity: 3},
    ]}),
  ],
  fixedBundleGrid: (() => {
    const components = ["SKU-A", "SKU-B", "SKU-C"].map((internal_sku) => ({internal_sku, quantity: 1}));
    const source = (overrides = {}, category = "CAT-1", gridId = "8174398", omitSku = "") => {
      const members = components.filter(item => item.internal_sku !== omitSku);
      const variation_attributes = Object.fromEntries(members.map(({internal_sku}) => [internal_sku,
        {SIZE_GRID_ROW_ID: overrides[internal_sku]?.rowId || "8174398:1", SIZE: overrides[internal_sku]?.size || "M"}]));
      return {plan: {plan_id: "plan-components", status: "confirmed", frozen_payload: {}, members,
        content: {category_id: category, attributes: {SIZE_GRID_ID: gridId}, variation_attributes}}};
    };
    const same = [source()];
    return {
      common: m.fixedBundleSizeGridConsensus({sources: same, components, gridId: "8174398", categoryId: "CAT-1"}),
      conflict: m.fixedBundleSizeGridConsensus({sources: [source({"SKU-C": {rowId: "8174398:2", size: "L"}})], components, gridId: "8174398", categoryId: "CAT-1"}),
      missing: m.fixedBundleSizeGridConsensus({sources: [source({}, "CAT-1", "8174398", "SKU-C")], components, gridId: "8174398", categoryId: "CAT-1"}),
      wrongCategory: m.fixedBundleSizeGridConsensus({sources: [source({}, "CAT-2")], components, gridId: "8174398", categoryId: "CAT-1"}),
      wrongGrid: m.fixedBundleSizeGridConsensus({sources: [source({}, "CAT-1", "9999999")], components, gridId: "8174398", categoryId: "CAT-1"}),
      splitPlans: m.fixedBundleSizeGridConsensus({sources: components.map(({internal_sku}) => ({plan: {
        members: [{internal_sku}], content: {category_id: "CAT-1", attributes: {SIZE_GRID_ID: "8174398"},
          variation_attributes: {[internal_sku]: {SIZE_GRID_ROW_ID: "8174398:1", SIZE: "M"}}},
      }})), components, gridId: "8174398", categoryId: "CAT-1"}),
      serialized: m.variationBodyOf({"bundle-sale-identity": {SIZE: "M", SIZE_GRID_ROW_ID: "8174398:1"}},
        "one_listing_per_sku", [{packaging_kind: "fixed_bundle", sale_identity: "bundle-sale-identity"}]),
    };
  })(),
  variationFields: m.applicableHistoricalVariationAttributes({
    COLOR: "rojo", GTIN: "old-code", SIZE_GRID_ROW_ID: "grid:row-1", MODEL: "M-1",
  }, [
    {attribute_id: "COLOR", allow_variations: true},
    {attribute_id: "MODEL", allow_variations: false},
  ]),
  quantities: [
    m.adjustPublishedText("Pack de 2 unidades talla 2", 2, 3),
    m.adjustPublishedText("Medidas 20 x 30 cm; edad 2 años", 2, 3),
    m.adjustPublishedText("Pack x 2 piezas", 2, 1),
  ],
};

// ---- 语义 / 值域匹配（重音不敏感） ----
out.semantic = {
  brand: m.attributeSemantic("BRAND"),
  marca: m.attributeSemantic("marca"),
  model: m.attributeSemantic("MODEL"),
  modelo: m.attributeSemantic("Modelo"),
  material: m.attributeSemantic("MATERIAL"),
  measures: m.attributeSemantic("MEDIDAS"),
  dimensions: m.attributeSemantic("DIMENSIONS"),
  color: m.attributeSemantic("COLOR"),
  size: m.attributeSemantic("TALLA"),
  grid: m.attributeSemantic("SIZE_GRID_ID"),
  gridRow: m.attributeSemantic("SIZE_GRID_ROW_ID"),
  // 显式别名：其它含相同子串的属性不得误归语义。
  modelYear: m.attributeSemantic("MODEL_YEAR"),
  packageSize: m.attributeSemantic("PACKAGE_SIZE"),
  materialVisual: m.attributeSemantic("MATERIAL_VISUAL"),
  unknown: m.attributeSemantic("FOO_BAR"),
  empty: m.attributeSemantic(null),
};
out.domain = {
  accentUpper: m.matchDomainValue(["Generica"], "GENÉRICA"),
  official: m.matchDomainValue(["Generica", "Genérica"], "generica"),
  missing: m.matchDomainValue(["ACME"], "Generica"),
  noDomain: m.matchDomainValue(null, "Generica"),
  blank: m.matchDomainValue(["A"], "   "),
};

// ---- 商品事实投影（别名 + FieldValue 文档 + 占位符过滤） ----
out.facts = m.productFactsOf({
  product_facts: {
    marca: "ACME",
    material: "  Poliéster  ",
    material_visual: "Tejido suave",
    medidas: "30 x 40 cm",
    modelo: "M-1",
    color: "default",
    talla: "—",
  },
  facts: [
    { field_key: "descripcion_factual", value: { state: "value", value: { locale: "es-CL", value: "Polera de algodón.\nSegunda línea." } } },
    { field_key: "ignorado", value: { state: "unset" } },
  ],
});
out.factsNull = m.productFactsOf(null);
out.factValues = {
  brand: m.productFactValue(out.facts, "brand"),
  model: m.productFactValue(out.facts, "model"),
  material: m.productFactValue(out.facts, "material"),
  materialVisual: out.facts.material_visual || "",
  measurements: m.productFactValue(out.facts, "measurements"),
  color: m.productFactValue(out.facts, "color"),
  description: out.facts.descripcion_factual || "",
  unknown: m.productFactValue(out.facts, "size"),
};

// ---- 单属性预填：默认品牌 / 值域限制 / 型号回退 ----
const brand = schema.find((a) => a.attribute_id === "BRAND");
const model = schema.find((a) => a.attribute_id === "MODEL");
const medidas = schema.find((a) => a.attribute_id === "MEDIDAS");
out.value = {
  brandDefault: m.attributePrefillValue(brand, { mode: "one_listing_with_variations", facts: {}, productKey: "prod-1" }),
  brandFact: m.attributePrefillValue(brand, { mode: "one_listing_with_variations", facts: { marca: "Acmé" }, productKey: "prod-1" }),
  brandOutOfDomain: m.attributePrefillValue(brand, { mode: "one_listing_with_variations", facts: { marca: "Otra" }, productKey: "prod-1" }),
  medidasFact: m.attributePrefillValue(medidas, { mode: "one_listing_with_variations", facts: { medidas: "30 x 40 cm" }, productKey: "prod-1" }),
  medidasOutOfDomain: m.attributePrefillValue(medidas, { mode: "one_listing_with_variations", facts: { medidas: "50 x 60 cm" }, productKey: "prod-1" }),
  modelFact: m.attributePrefillValue(model, { mode: "one_listing_per_sku", facts: { modelo: "M-1" }, productKey: "prod-1" }),
  modelVariations: m.attributePrefillValue(model, { mode: "one_listing_with_variations", facts: {}, productKey: "prod-1" }),
  modelPerSku: m.attributePrefillValue(model, { mode: "one_listing_per_sku", facts: {}, productKey: "prod-1" }),
};

out.brandRules = [
  [{domain: ["Generic", "Genérica"], allow_custom_value: false}, {}, "Genérica"],
  [{domain: ["Generic", "Acme"], allow_custom_value: false}, {}, "Generic"],
  [{domain: ["GENÉRICO"], allow_custom_value: false}, {}, "GENÉRICO"],
  [{domain: ["Acme"], allow_custom_value: true}, {}, "Genérica"],
  [{domain: ["Acme"], allow_custom_value: false}, {}, ""],
  [{domain: ["Generic Athletics"], allow_custom_value: false}, {}, ""],
  [{domain: ["Acme"], allow_custom_value: true}, {marca: "Otra"}, "Otra"],
  [{domain: ["Generic"], allow_custom_value: true}, {marca: "Otra"}, "Otra"],
  [{domain: ["Genérica"], allow_custom_value: false}, {marca: "Generic"}, "Genérica"],
].map(([attr, facts, expected]) => ({
  actual: m.attributePrefillValue({attribute_id: "BRAND", ...attr}, {facts}).value,
  expected,
}));

// ---- 预填整体：人工值保护 / 自动重算 / 变体维度跳过 / 换类目丢弃 ----
const base = m.prefillChannelAttributes({
  schema, existing: {}, auto: [], mode: "one_listing_with_variations", facts: {}, productKey: "prod-1",
});
out.base = base;
out.manual = m.prefillChannelAttributes({
  schema,
  existing: { BRAND: "ACME", MODEL: "", MATERIAL: "Seda" },
  auto: [],
  mode: "one_listing_per_sku",
  facts: { marca: "Otro", material: "Lana" },
  productKey: "prod-1",
});
out.autoRecalc = m.prefillChannelAttributes({
  schema,
  existing: { BRAND: "Genérica", MODEL: "prod-1" },
  auto: ["BRAND", "MODEL"],
  mode: "one_listing_per_sku",
  facts: {},
  productKey: "prod-1",
});
out.skipDim = m.prefillChannelAttributes({
  schema,
  existing: {},
  auto: [],
  mode: "one_listing_with_variations",
  facts: { color: "rojo" },
  productKey: "prod-1",
  skip: ["COLOR"],
});
out.orphan = m.prefillChannelAttributes({
  schema: schema.filter((a) => a.attribute_id !== "MEDIDAS"),
  existing: { BRAND: "ACME", MEDIDAS: "30 x 40 cm" },
  auto: [],
  mode: "one_listing_with_variations",
  facts: {},
  productKey: "prod-1",
});

// ---- MODEL 取值计划（合并 / 独立） ----
out.modelPlan = {
  variations: m.channelModelPlan({
    mode: "one_listing_with_variations", productKey: "prod-1",
    members: [{ internal_sku: "s1" }, { internal_sku: "s2" }], facts: {},
  }),
  perSku: m.channelModelPlan({
    mode: "one_listing_per_sku", productKey: "prod-1",
    members: [{ internal_sku: "s1" }, { internal_sku: "s2" }], facts: {},
  }),
  perSkuFact: m.channelModelPlan({
    mode: "one_listing_per_sku", productKey: "prod-1",
    members: [{ internal_sku: "s1" }, { internal_sku: "s2" }], facts: { modelo: "M-9" },
  }),
};

// ---- MODEL 填充语义：显式清空（none）随写请求体携带，不伪造渠道属性 ----
out.modelModeDraft = (() => {
  const draft = {
    channel_account_key: "acct-1", product_key: "prod-1", source_revision_id: "rev-0001",
    listing_mode: "one_listing_per_sku",
    members: [{ internal_sku: "s1", variant_key: "v1", price_clp: "12990", publish_quantity: "1", units_per_sale: "1" }],
    content: { category_id: "MLC1051", title: "T", description: "", attributes: { BRAND: "ACME", MODEL_MODE: "none" } },
    hero_version_refs: ["hero-0001"],
  };
  const body = m.planDraftBody(draft);
  return { mode: body.content.attributes.MODEL_MODE, keys: Object.keys(body.content.attributes).sort().join(",") };
})();

// ---- 标签 ----
out.labels = {
  brand: m.attributeLabelText({ attribute_id: "BRAND", required: true }),
  materialOptional: m.attributeLabelText({ attribute_id: "MATERIAL", required: false }),
  unknown: m.attributeLabelText({ attribute_id: "FOO", required: true }),
  short: m.attributeShortLabel("MODEL"),
  shortUnknown: m.attributeShortLabel("FOO"),
};

console.log(JSON.stringify(out));
"""


def _run_channel_js_facts(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用，跳过 JS 纯函数确定性测试（真实浏览器验收由 Codex 执行）")
    copy = tmp_path / "channel.mjs"
    source, replacements = re.subn(
        r'(["\'])/static/js/channel_size_guidance\.js(?:\?[^"\']*)?\1',
        '"./channel_size_guidance.mjs"',
        _JS_PATH.read_text(encoding="utf-8"),
    )
    assert replacements == 1, "channel.js 必须只引用一个尺码引导模块"
    copy.write_text(source, encoding="utf-8")
    shutil.copyfile(_SIZE_GUIDANCE_JS_PATH, tmp_path / "channel_size_guidance.mjs")
    driver = tmp_path / "driver.mjs"
    driver.write_text(_JS_FACT_SCRIPT, encoding="utf-8")
    import os

    env = dict(os.environ)
    env["SCHEMA_JSON"] = json.dumps(SCHEMA)
    proc = subprocess.run(
        [node, str(driver)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=env,
    )
    assert proc.returncode == 0, f"node 失败：{proc.stderr}"
    return json.loads(proc.stdout)


@pytest.fixture(scope="module")
def facts(tmp_path_factory: Any) -> dict[str, Any]:
    return _run_channel_js_facts(tmp_path_factory.mktemp("channel-prefill-facts"))


# ---------------------------------------------------------------------------
# 纯函数断言
# ---------------------------------------------------------------------------


def test_js_sources_and_semantic_labels(facts: dict[str, Any]) -> None:
    env = facts["env"]
    assert env["sources"] == "default_brand,manual,missing,packaging,product,product_code,published_listing,sku_code"
    assert env["sourceZh"] == "商品库,默认品牌,商品编码,SKU 编码,历史发布资料,人工修改,待补充"
    assert env["defaultBrand"] == "Genérica"
    assert env["semanticZh"] == "brand,color,material,measurements,model,size"
    sem = facts["semantic"]
    for key in ("brand", "marca"):
        assert sem[key] == "brand", key
    assert sem["model"] == "model" and sem["modelo"] == "model"
    assert sem["material"] == "material"
    assert sem["measures"] == "measurements" and sem["dimensions"] == "measurements"
    assert sem["color"] == "color" and sem["size"] == "size"
    assert sem["unknown"] == "" and sem["empty"] == ""
    assert sem["grid"] == "" and sem["gridRow"] == ""
    assert sem["modelYear"] == "" and sem["packageSize"] == ""
    assert sem["materialVisual"] == ""


def test_publishing_entry_helpers_keep_package_identity_and_safe_text(facts: dict[str, Any]) -> None:
    entry = facts["publishingEntry"]
    assert entry["sourcesSurvivePrefill"] == {
        "values": {"MATERIAL": "Seda", "SIZE_GRID_ID": "", "BRAND": ""},
        "sources": {"MATERIAL": "published_listing", "SIZE_GRID_ID": "missing", "BRAND": "manual"},
        "auto": [],
    }
    assert entry["restoredVariationDims"] == ["COLOR", "SIZE"]
    assert entry["dedupedSources"] == ["p1"]  # 一计划多 Listing 只提供一次来源
    assert entry["uniqueSingleCategory"] == ["CAT-SINGLE"]
    assert entry["sourceSelection"] == {
        "bundlePrefersLatestSingle": "single-new",
        "exactBundleUsedWithoutSingle": "bundle-current",
        "latestSameCategorySingle": "single-new",
        "categoryConflict": None,
        "currentBundleCategoryConflict": None,
        "unrelatedBundleCannotSeedSingle": None,
        "malformedSingletonsCannotSeed": None,
        "explicitSourceSurvivesConflict": "bundle-conflict",
        "explicitClear": None,
    }
    assert entry["imageBindings"] == ["hero-2", "", "hero-single", "", ""]
    assert entry["fixedIdentity"] == [True, False, False]
    assert entry["variationFields"] == {"COLOR": "rojo", "SIZE_GRID_ROW_ID": "grid:row-1"}
    assert entry["quantities"] == [
        {"text": "Pack de 2 unidades talla 2", "safe": True},
        {"text": "Medidas 20 x 30 cm; edad 2 años", "safe": True},
        {"text": "Pack x 2 piezas", "safe": True},
    ]
    assert entry["fixedBundleGrid"] == {
        "common": {"rowId": "8174398:1", "size": "M"},
        "conflict": None,
        "missing": None,
        "wrongCategory": None,
        "wrongGrid": None,
        "splitPlans": None,
        "serialized": {"bundle-sale-identity": {"SIZE": "M", "SIZE_GRID_ROW_ID": "8174398:1"}},
    }


def test_published_content_reuses_exact_copy_and_respects_manual_values() -> None:
    src = _src()
    assert 'const title = adjustPublishedText(content.title);' in src
    assert 'const description = adjustPublishedText(content.description);' in src
    assert 'sourceKind === "published_listing"' in src
    assert '"default_brand", "product_code", "sku_code", "missing"' in src
    assert 'state.attributeSources[id] === "manual"' in src
    # SIZE_GRID_ID is a product-level fact and remains eligible for fixed bundles;
    # component SIZE_GRID_ROW_ID values are still restricted to matching SKUs.
    assert 'id === "SIZE_GRID_ID") continue' not in src
    assert 'if (!fixed) {' in src


def test_existing_category_skips_automatic_attribute_ai_and_recommendation_is_explicit() -> None:
    src = _src()
    # A matching published source suppresses only automatic attribute assistance;
    # manual requests remain available. Category recommendations stay user-triggered.
    assert 'if (!manual && hasCurrentCategoryPublishedSource()) return false;' in src
    assert 'source?.plan?.content?.category_id === state.category.category_id' in src
    assert '$("category-ai-recommend").addEventListener("click", analyzeRecommendedCategory)' in src
    assert 'void analyzeRecommendedCategory();' not in src
    assert 'productRequest === productSelectionRequest' in src
    assert 'await selectCategory(state.category);' in src


def test_js_domain_match_is_accent_insensitive(facts: dict[str, Any]) -> None:
    d = facts["domain"]
    # 官方值域含无重音 “Generica” 时，缺省 “Genérica” 必须命中并返回官方原值。
    assert d["accentUpper"] == "Generica"
    assert d["official"] == "Generica"
    assert d["missing"] == ""
    assert d["noDomain"] == ""
    assert d["blank"] == ""


def test_js_product_facts_aliases_and_placeholders(facts: dict[str, Any]) -> None:
    f = facts["facts"]
    assert f["marca"] == "ACME"
    assert f["material"] == "Poliéster"          # trim 后保留
    assert f["material_visual"] == "Tejido suave"  # 视觉材质单独保留，不当作成分
    assert f["medidas"] == "30 x 40 cm"
    assert f["modelo"] == "M-1"
    # 含换行的描述整段保留（不因换行被丢弃）。
    assert "Polera de algodón." in f["descripcion_factual"]
    assert "Segunda línea." in f["descripcion_factual"]
    assert "color" not in f and "talla" not in f  # 占位符 default/— 不算事实
    assert "ignorado" not in f                    # unset 状态不产出键
    assert facts["factsNull"] == {}
    values = facts["factValues"]
    assert values["brand"] == "ACME" and values["model"] == "M-1"
    assert values["material"] == "Poliéster"  # 成分 MATERIAL 只取显式 material
    assert values["materialVisual"] == "Tejido suave"
    assert values["measurements"] == "30 x 40 cm"
    assert values["color"] == "" and values["unknown"] == ""
    assert "Segunda línea." in values["description"]


def test_js_prefill_value_brand_default_and_domain_limit(facts: dict[str, Any]) -> None:
    v = facts["value"]
    # BRAND：无商品事实 → 缺省 Genérica（来源默认品牌）。
    assert v["brandDefault"] == {"value": "Genérica", "source": "default_brand", "auto": True}
    # BRAND：商品事实存在且在官方值域 → 命中官方原值（重音/大小写不敏感），来源商品库。
    assert v["brandFact"] == {"value": "ACME", "source": "product", "auto": True}
    # BRAND：商品事实不在官方值域 → 不伪造，留空待补充。
    assert v["brandOutOfDomain"] == {"value": "", "source": "missing", "auto": True}
    assert v["medidasFact"] == {"value": "30 x 40 cm", "source": "product", "auto": True}
    assert v["medidasOutOfDomain"] == {"value": "", "source": "missing", "auto": True}


def test_js_prefill_value_model_product_first_then_mode(facts: dict[str, Any]) -> None:
    v = facts["value"]
    # 商品已有型号优先（两种组合方式都用商品型号）。
    assert v["modelFact"] == {"value": "M-1", "source": "product", "auto": True}
    # 否则合并 Listing 用商品编码（product_key）。
    assert v["modelVariations"] == {"value": "prod-1", "source": "product_code", "auto": True}
    # 独立 Listing 不能把共享 MODEL 写进商品级属性：留空并标注 SKU 编码来源。
    assert v["modelPerSku"] == {"value": "", "source": "sku_code", "auto": True}


def test_js_prefill_manual_values_protected(facts: dict[str, Any]) -> None:
    base = facts["base"]
    # 默认预填：BRAND=Genérica(默认品牌)、MODEL=商品编码、未知事实待补充。
    assert base["values"]["BRAND"] == "Genérica"
    assert base["sources"]["BRAND"] == "default_brand"
    assert base["values"]["MODEL"] == "prod-1"
    assert base["sources"]["MODEL"] == "product_code"
    assert base["values"]["MATERIAL"] == "" and base["sources"]["MATERIAL"] == "missing"
    assert base["auto"] == ["BRAND", "MODEL"]

    # 人工值（含手动清空 MODEL=""）在重新映射/切换组合方式时原样保留。
    manual = facts["manual"]
    assert manual["values"] == {"BRAND": "ACME", "MODEL": "", "MATERIAL": "Seda", "MEDIDAS": "", "COLOR": ""}
    assert manual["sources"]["BRAND"] == "manual"
    assert manual["sources"]["MODEL"] == "manual"  # 手动清空也标人工，不被重新填回
    assert manual["sources"]["MATERIAL"] == "manual"
    assert manual["auto"] == []

    # 上次自动预填的值（auto 集合内）在切换组合方式后重算：MODEL 由商品编码变为留空 SKU 编码。
    recalc = facts["autoRecalc"]
    assert recalc["values"]["BRAND"] == "Genérica"
    assert recalc["values"]["MODEL"] == "" and recalc["sources"]["MODEL"] == "sku_code"
    assert recalc["auto"] == ["BRAND", "MODEL"]


def test_js_prefill_skips_variation_dims_and_drops_orphans(facts: dict[str, Any]) -> None:
    skip = facts["skipDim"]
    assert "COLOR" not in skip["values"]  # 已作变体维度的属性不写商品级值
    orphan = facts["orphan"]
    assert "MEDIDAS" not in orphan["values"]  # 换类目后不在新 Schema 的旧属性被丢弃
    assert orphan["values"]["BRAND"] == "ACME"  # 仍存在的值保留
    assert orphan["sources"]["BRAND"] == "manual"


def test_js_model_plan_per_mode(facts: dict[str, Any]) -> None:
    plan = facts["modelPlan"]
    assert plan["variations"]["source"] == "product_code"
    assert plan["variations"]["single"] == "prod-1"
    assert [row["model"] for row in plan["variations"]["values"]] == ["prod-1", "prod-1"]
    # 独立 Listing：每个输出用对应 internal_sku，绝不共用一个 MODEL。
    assert plan["perSku"]["source"] == "sku_code"
    assert plan["perSku"]["single"] == ""
    assert [row["model"] for row in plan["perSku"]["values"]] == ["s1", "s2"]
    # 商品已有型号优先于模式回退。
    assert plan["perSkuFact"]["source"] == "product"
    assert [row["model"] for row in plan["perSkuFact"]["values"]] == ["M-9", "M-9"]


def test_js_labels_include_official_id(facts: dict[str, Any]) -> None:
    labels = facts["labels"]
    assert labels["brand"] == "品牌 BRAND（必填）"
    assert labels["materialOptional"] == "材质 MATERIAL（可选）"
    assert labels["unknown"] == "FOO（必填）"
    assert labels["short"] == "型号 MODEL"
    assert labels["shortUnknown"] == "FOO"


def test_js_model_cleared_mode_is_carried_in_draft_body(facts: dict[str, Any]) -> None:
    """人工显式清空 MODEL → 写请求体携带内部语义键 MODEL_MODE=none（不伪造 MODEL 值）。"""
    body = facts["modelModeDraft"]
    assert body["mode"] == "none"
    assert body["keys"] == "BRAND,MODEL_MODE"


# ---------------------------------------------------------------------------
# 源码 / 模板 / 样式合同
# ---------------------------------------------------------------------------


def test_channel_js_prefill_source_contract() -> None:
    src = _src()
    for needle in (
        "export function prefillChannelAttributes",
        "export function attributePrefillValue",
        "export function channelModelPlan",
        "export function productFactsOf",
        "export function productFactValue",
        "export function attributeSemantic",
        "export function matchDomainValue",
        "export function attributeLabelText",
        "export function attributeShortLabel",
        "export function isPlaceholderFact",
        "DEFAULT_BRAND_TEXT",
        "autoAttributes",
        "resetAttributeState",
        "attributeSourceText",
        "effectiveModelPlan",
        "effective-model",
        "modelAttributesForDraft",
        "state.modelCleared",
        "MODEL_MODE",
        "不得用占位绕过",
        "state.loadedCategoryId",
        "state.schemaLoadingFor",
        "必填属性（优先填写）",
        "可选属性",
        "来源：",
    ):
        assert needle in src, f"channel.js 缺少：{needle}"
    # 不新增 AI 触发；不猜值说明保留。
    assert "kind !== \"category_search_term\"" in src
    for token in ("innerHTML", "outerHTML", "eval(", "http://", "https://"):
        assert token not in _code_only(), token


def test_published_source_selection_contract_preserves_explicit_and_async_guards() -> None:
    src = _src()
    assert "export function selectPublishedPrefillSource" in src
    assert "function publishedSingleUnitSources" in src
    assert "state.publishingSourceExplicit = true" in src
    assert src.count("selectPublishedPrefillSource(sources") >= 3  # 首次加载、包装切换、来源控件
    assert "publishingSourceExplicit ? state.publishingSourceId : \"\"" in src
    # Historical prefill remains protected by current request/product/account/package identity.
    for guard in ("contextRequest === publishingContextRequest", "state.targetAccountKey === accountKey",
                  "state.targetProductKey === plan.product_key", "state.packagingId === packagingId",
                  "state.publishingSourceId === sourcePlanId"):
        assert guard in src
    assert "input.value === previous[key]" in src  # 人工改写内容不被切包装覆盖
    paint_start = src.index("function paintPublishedContext()")
    paint_end = src.index("function clearPublishedPrefill()", paint_start)
    paint = src[paint_start:paint_end]
    assert paint.index("const selectedSource = selectPublishedPrefillSource") < paint.index("if (sources.length > 1)")
    assert "if (selectedSource)" in paint
    source_guard_start = src.index("function hasCurrentCategoryPublishedSource()")
    source_guard_end = src.index("function paintPublishedContext()", source_guard_start)
    source_guard = src[source_guard_start:source_guard_end]
    assert "source?.plan?.content?.category_id === state.category.category_id" in source_guard
    optional_start = src.index("async function requestOptionalAttributes(")
    optional_end = src.index("async function ", optional_start + 1)
    optional = src[optional_start:optional_end]
    assert "if (!manual && hasCurrentCategoryPublishedSource()) return false;" in optional
    assert "已复用匹配包装和类目的历史发布资料，请核对；需要补充时可手动使用 AI。" in src


def test_channel_js_resume_loads_existing_category_schema() -> None:
    """恢复草稿必须显式载入已有类目 Schema，且已选同一候选的点击也要触发加载。"""
    src = _src()
    # 恢复草稿（draft）在进入向导前显式按已存类目加载官方 Schema。
    assert "await selectCategory(state.category);" in src
    # 候选通过 radio change 明确应用；Paris 家族走自己的具体类目加载链。
    paint_start = src.index("function paintCandidates(")
    paint_end = src.index("function paintCategoryRecommendation(", paint_start)
    paint_candidates = src[paint_start:paint_end]
    assert 'item.addEventListener("change", () =>' in paint_candidates
    assert 'if (isParisTarget()) void selectParisFamily(candidate);' in paint_candidates
    assert 'else void selectCategory(candidate);' in paint_candidates
    assert 'selectCategory(candidate);' in paint_candidates
    # 已载入/请求中的类目不重复请求；已存属性在预填中作为人工值受保护。
    assert "state.loadedCategoryId" in src
    assert "state.schemaLoadingFor" in src
    assert "const alreadyLoaded = !categoryChanged" in src


def test_channel_js_no_dependency_added() -> None:
    """不新增依赖：只保留原有内部尺码引导模块 import。"""
    src = _src()
    imports = [item.strip() for item in re.findall(r"(?m)^import\s+[^\n]+;\s*$", src)]
    assert imports == ['import {mountChannelSizeGuidance} from "/static/js/channel_size_guidance.js?v=size-guidance-ui-v1";']
    assert "require(" not in _code_only()


def test_plan_template_prefill_copy_and_dom_hooks() -> None:
    app = build_app()
    with client_for(app, "peter") as client:
        text = client.get(f"/channel/plans/{PLAN_ID}").text
    # 第 2 步静态说明文案：内容可编辑、组合方式与最终 MODEL 复核提示。
    for needle in (
        "第 2 步 · 发布内容",
        "商品信息和 VLM 建议均可修改",
        "补齐必填属性与尺码",
        "合并",
        "独立 Listing",
        "来源",
        "确认冻结前的最终 MODEL",
    ):
        assert needle in text, needle
    # 既有 DOM hooks 不回归。
    for ident in ("plan-step-2", "category-attributes", "plan-variation-block",
                  "plan-mode-note", "plan-title-input", "plan-description-input"):
        assert f'id="{ident}"' in text, ident


def test_channel_css_prefill_layout_classes() -> None:
    css = _CSS_PATH.read_text(encoding="utf-8")
    for needle in ("attributes-group-title", "attributes-optional",
                   "attributes-optional-summary", "attr-source", "attr-source-manual",
                   "effective-model"):
        assert needle in css, needle
    assert "http" not in css


def test_brand_official_aliases_and_custom_fallback(facts: dict[str, Any]) -> None:
    for case in facts["brandRules"]:
        assert case["actual"] == case["expected"], case
