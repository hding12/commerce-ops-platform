"""Fixed-bundle draft HTTP regression using only the synthetic browser fixture."""

from __future__ import annotations

import re
import json
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from fixtures.channel import browser_fixture as channel_fixture
from support.sales_packaging_channel_fixture import build_fixture


def test_fixed_bundle_http_create_and_reload_use_real_get_dto(tmp_path: Path) -> None:
    composition, app = build_fixture(fixed_bundle=True)
    try:
        with TestClient(
            app, raise_server_exceptions=False, client=("127.0.0.1", 1234),
        ) as client:
            actor_headers = {"x-authenticated-user": "bob"}
            page = client.get("/channel/plans/new", headers=actor_headers)
            assert page.status_code == 200
            token_match = re.search(r'<meta name="csrf-token" content="([^"]+)', page.text)
            assert token_match is not None

            package_response = client.get(
                f"/api/v1/products/{channel_fixture.PRODUCT_ROJAS}/sales-packagings",
                headers=actor_headers,
            )
            assert package_response.status_code == 200
            packages = package_response.json()["data"]["items"]
            package = next(item for item in packages if item.get("kind") == "fixed_bundle")
            assert "sale_identity" not in package  # real query DTO has no client identity

            # Reverse the public DTO component order. PlanMember canonicalizes by real SKU,
            # so Application must compare canonical compositions rather than list positions.
            components = list(reversed(package["components"]))
            sale_identity = f"{package['packaging_id']}-v{package['version']}"
            payload = {
                "channel_account_key": channel_fixture.ACCOUNT_ML,
                "product_key": channel_fixture.PRODUCT_ROJAS,
                "source_revision_id": channel_fixture.REVISION_ROJAS,
                "listing_mode": "one_listing_per_sku",
                "packaging_id": package["packaging_id"],
                "packaging_version": package["version"],
                "hero_version_refs": [],
                "members": [{
                    "internal_sku": None,
                    "variant_key": None,
                    "packaging_kind": "fixed_bundle",
                    "sale_identity": sale_identity,
                    "packaging_name": package["name"],
                    "components": components,
                    "price_clp": 25990,
                    "publish_quantity": 2,
                    "units_per_sale": package["units_per_sale"],
                }],
                "content": {
                    "category_id": channel_fixture.CATEGORY_ML_BUNDLE,
                    "title": "Pack de 3 unidades",
                    "description": "",
                    "attributes": {},
                    "variation_attributes": {sale_identity: {"COLOR": "rojo"}},
                },
            }
            response = client.post(
                "/api/v1/channel/plans",
                json=payload,
                headers={
                    **actor_headers,
                    "x-csrf-token": token_match.group(1),
                    "idempotency-key": "fixed-bundle-http-reversed-order",
                    "origin": "http://testserver",
                },
            )

        assert response.status_code == 200, response.text
        plan = response.json()["data"]["plan"]
        assert plan["members"][0]["sale_identity"] == sale_identity
        assert plan["members"][0]["components"] == sorted(
            components, key=lambda row: row["internal_sku"],
        )
        assert plan["content"]["variation_attributes"] == {
            sale_identity: {"COLOR": "rojo"},
        }
        refreshed = client.get(
            f"/api/v1/channel/plans/{plan['plan_id']}",
            headers=actor_headers,
        )
        assert refreshed.status_code == 200, refreshed.text
        refreshed_plan = refreshed.json()["data"]["plan"]
        assert refreshed_plan["members"][0]["internal_sku"] is None
        assert refreshed_plan["members"][0]["sale_identity"] == sale_identity
        assert refreshed_plan["members"][0]["components"] == plan["members"][0]["components"]
        assert refreshed_plan["content"]["variation_attributes"] == {
            sale_identity: {"COLOR": "rojo"},
        }
        media_state = refreshed.json()["data"]["media_preparation"]
        assert media_state["missing"] == 2
        assert media_state["overall_ready"] is False

        # Exercise the exact JSON envelope parser and fixed-bundle branch of the
        # page's draft loader with the real GET DTO, not a hand-built JS fixture.
        node = shutil.which("node")
        if node:
            channel_js = Path(__file__).resolve().parents[1] / "src/commerce_ops/web/static/js/channel.js"
            channel_source = channel_js.read_text(encoding="utf-8")
            channel_source, replacements = re.subn(
                r'(["\'])/static/js/channel_(progress|size_guidance)\.js(?:\?[^"\']*)?\1',
                lambda match: f'"./channel_{match.group(2)}.mjs"', channel_source,
            )
            assert replacements == 2
            (tmp_path / "channel-fixed-bundle-loader.mjs").write_text(channel_source)
            for dependency in ("channel_progress", "channel_size_guidance"):
                (tmp_path / f"{dependency}.mjs").write_bytes(
                    (channel_js.parent / f"{dependency}.js").read_bytes()
                )
            driver = tmp_path / "fixed-bundle-loader.mjs"
            driver.write_text(r'''
import * as m from "./channel-fixed-bundle-loader.mjs";
import fs from "node:fs";
import assert from "node:assert/strict";
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(new URL("./channel-fixed-bundle-loader.mjs", import.meta.url), "utf8");
const envelopeSource = source.slice(source.indexOf("function requireData("), source.indexOf("/**\n * hero-versions"));
const requireObject = new Function("LOAD_FALLBACK_TEXT", `${envelopeSource}; return requireObject`)("加载失败");
const data = requireObject(payload, "计划数据");
const plan = data.plan;
const fromPlanSource = source.slice(source.indexOf("  function fromPlanView("), source.indexOf("  async function initResume("));
const extract = (start, end) => {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert.notEqual(from, -1, `missing source marker: ${start}`);
  assert.notEqual(to, -1, `missing source marker: ${end}`);
  return source.slice(from, to);
};
const categoryAndPricingHelpers = [
  extract("  function isParisTarget()", "  function parisAttributeName("),
  extract("  function paintParisPricingOptions()", "  function invalidateParisPricingEligibility("),
  extract("  function syncParisCategoryControls()", "  function syncCategorySearchControls()"),
  extract("  function syncCategorySearchControls()", "  function invalidateCategoryRecommendation()"),
  extract("  function invalidateCategoryRecommendation()", "  function invalidateCategorySearch()"),
  extract("  function clearAllCategoryRecommendationTerms()", "  function appendAiSuggestedCategoryTerms("),
  extract("  function setNotice(", "  function isListingCopyBusy()"),
  extract("  function isUserProduct()", "  function usesSkuAttributes()"),
  extract("  function usesSkuAttributes()", "  // ----- 第 1 步：目标 -----"),
  extract("  function isFixedBundle()", "  function packagingHeroSha("),
  extract("  function invalidateStaleListingCopy()", "  function invalidateListingCopyForContentSourceChange()"),
  extract("function clearNode(", "function pick("),
].join("\n");
const nodes = new Map();
const node = (props = {}) => ({
  value: "", disabled: false, hidden: false, textContent: "", children: [], attrs: {},
  classList: { toggle() {}, remove() {} },
  replaceChildren(...children) { this.children = [...children]; },
  append(...children) { this.children.push(...children); },
  querySelector() { return null; }, querySelectorAll() { return []; }, closest() { return null; },
  setAttribute(name, value) { this.attrs[name] = String(value); },
  removeAttribute(name) { delete this.attrs[name]; },
  ...props,
});
const terms = node({ value: "旧推荐词" });
const parisPricingSection = node();
nodes.set("category-recommendation-terms", terms);
nodes.set("paris-pricing-options", parisPricingSection);
const $ = (id) => nodes.get(id) || null;
const document = { querySelector() { return null; } };
const state = {
  parisPricing: { status: "idle", stores: [], priceTypes: [], storePriceId: "", priceTypeId: "",
    selectedStorePriceIds: [], samePrice: true, priceOverrides: {}, eligibleChannelIds: [], eligibleStoreIds: [] },
  categoryRecommendationAiTerms: ["旧推荐词"], categoryRecommendationId: "old-recommendation",
  categoryRecommendationConfirmedId: "old-recommendation", categoryRecommendationBusy: true,
  listingCopy: { context: "", request: 0, status: "idle", suggestion: null },
};
const noticeNode = node();
const harness = new Function("state", "$", "document", "noticeNode", "m", `
  const { isOpaqueToken, variationAttrsOf, variationDimsUnion, sanitizeParisPriceOverrides } = m;
  let memberSelectionInitialized = false;
  let categorySearchRequest = 0;
  let categoryRecommendationRequest = 0;
  ${categoryAndPricingHelpers}
  ${fromPlanSource}
  return { fromPlanView, invalidateStaleListingCopy,
    memberSelectionInitialized: () => memberSelectionInitialized,
    categoryRecommendationRequest: () => categoryRecommendationRequest,
    categorySearchRequest: () => categorySearchRequest };
`)(state, $, document, noticeNode, m);
harness.fromPlanView(plan);
assert.equal(harness.memberSelectionInitialized(), true);
assert.equal(harness.categoryRecommendationRequest(), 1);
assert.equal(harness.categorySearchRequest(), 0);
assert.equal(terms.value, "");
assert.deepEqual(state.categoryRecommendationAiTerms, []);
assert.equal(parisPricingSection.hidden, true);
harness.invalidateStaleListingCopy();
assert.equal(state.listingCopy.request, 0);
const saleIdentity = plan.members[0].sale_identity;
assert.equal(state.packagingKind, "fixed_bundle");
assert.equal(state.selected[0].internal_sku, null);
assert.equal(state.selected[0].sale_identity, saleIdentity);
assert.equal(state.variationAttributes[saleIdentity].COLOR, "rojo");
const draft = m.planDraftBody({
  channel_account_key: state.targetAccountKey,
  product_key: state.targetProductKey,
  source_revision_id: state.targetRevision,
  listing_mode: state.modeValue,
  packaging_id: state.packagingId,
  packaging_version: state.packagingVersion,
  members: state.selected.map((member) => ({
    packaging_kind: member.packaging_kind,
    sale_identity: member.sale_identity,
    components: member.components,
    packaging_name: member.packaging_name,
    price_clp: member.price,
    publish_quantity: member.qty,
    units_per_sale: member.units,
  })),
  content: {
    category_id: state.category.category_id,
    title: state.title,
    description: state.description,
    attributes: state.attributes,
    variation_attributes: state.variationAttributes,
  },
  hero_version_refs: state.heroRef ? [state.heroRef] : [],
});
const restoredJson = JSON.parse(JSON.stringify(draft));
assert.equal(restoredJson.members[0].sale_identity, saleIdentity);
assert.deepEqual(restoredJson.members[0].components, plan.members[0].components);
assert.deepEqual(restoredJson.content.variation_attributes, {
  [saleIdentity]: { COLOR: "rojo" },
});
console.log(JSON.stringify({saleIdentity, kind: state.packagingKind,
  color: restoredJson.content.variation_attributes[saleIdentity].COLOR,
  terms: terms.value, parisHidden: parisPricingSection.hidden}));
''')
            result = subprocess.run(
                [node, str(driver)], input=json.dumps(refreshed.json()),
                capture_output=True, text=True, check=False, timeout=30,
            )
            assert result.returncode == 0, result.stderr
    finally:
        composition.close()
