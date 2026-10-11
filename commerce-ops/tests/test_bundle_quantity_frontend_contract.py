"""固定组合套数前端请求合同与渠道快照投影。"""

from __future__ import annotations

import json
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from commerce_ops.web import X_AUTHENTICATED_USER


_JS_PATH = (Path(__file__).resolve().parents[1] / "src/commerce_ops/web/static/js/inventory.js")


def _facts(tmp_path: Path) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用；真实交互由主代理通过浏览器验收")
    module = tmp_path / "inventory.mjs"
    driver = tmp_path / "bundle-facts.mjs"
    module.write_text(_JS_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    driver.write_text(
        f'''import {{ buildBundleQuantityPreviewBody, bundleQuantitySummaryLabels, normalizeChannelSnapshot }} from {json.dumps(module.as_uri())};
const target={{channelAccountKey:"shop-a",listingKey:"listing-7",memberKey:"member-9"}};
const components=[{{internal_sku:"SKU-A",quantity:2}},{{internal_sku:"SKU-B",quantity:1}},{{internal_sku:"SKU-C",quantity:3}}];
const snapshot=normalizeChannelSnapshot({{
  accounts:[{{channel_account_key:"shop-a",account_label:"测试店"}}],
  skus:components.map((item,index)=>({{internal_sku:item.internal_sku,channels:[{{
    channel_account_key:"shop-a",packaging_kind:"fixed_bundle",can_adjust_bundle:index===0,
    bundle_adjust_reason:"bundle_not_current",listing_key:"listing-7",member_key:"member-9",
    quantity:4,bundle_components:components,
  }}]}})),
  distributions:[{{distribution_id:"dist-1",status:"UNKNOWN",target_kind:"fixed_bundle",
    bundle_target:{{channel_account_key:"shop-a",listing_key:"listing-7",member_key:"member-9"}}}}],
}});
const row=snapshot.skus.get("SKU-A").get("shop-a");
console.log(JSON.stringify({{
  good:buildBundleQuantityPreviewBody("补充组合库存",target,"0"),
  badFraction:buildBundleQuantityPreviewBody("补充组合库存",target,"1.5"),
  badReason:buildBundleQuantityPreviewBody("  ",target,"1"),
  badIdentity:buildBundleQuantityPreviewBody("补充组合库存",{{...target,memberKey:""}},"1"),
  canAdjust:row.canAdjustBundle,blockedReason:row.adjustBundleReason,componentCount:row.bundleComponents.length,
  recent:snapshot.distributions[0],
  summaryPreview:bundleQuantitySummaryLabels(4,2,"PREVIEW"),
  summarySuccess:bundleQuantitySummaryLabels(4,2,"SUCCEEDED"),
}}));
''',
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(driver)], text=True, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_bundle_quantity_request_is_strict_and_preserves_exact_link_identity(tmp_path: Path) -> None:
    facts = _facts(tmp_path)
    assert facts["good"] == {
        "ok": True,
        "body": {
            "target_kind": "fixed_bundle",
            "reason": "补充组合库存",
            "bundle_target": {
                "channel_account_key": "shop-a",
                "listing_key": "listing-7",
                "member_key": "member-9",
                "quantity": 0,
            },
        },
    }
    assert facts["badFraction"]["ok"] is False
    assert facts["badReason"]["ok"] is False
    assert facts["badIdentity"]["ok"] is False
    assert facts["canAdjust"] is True
    assert facts["blockedReason"] == "bundle_not_current"
    assert facts["componentCount"] == 3
    assert facts["recent"]["targetKind"] == "fixed_bundle"
    assert facts["recent"]["bundleTarget"] == {
        "channelAccountKey": "shop-a", "listingKey": "listing-7",
        "memberKey": "member-9", "packagingName": "固定组合",
    }


def test_external_preview_submit_button_dispatches_the_form_submit_behavior(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用；真实交互由主代理通过浏览器验收")
    module = tmp_path / "inventory.mjs"
    driver = tmp_path / "bundle-submit-dom.mjs"
    module.write_text(_JS_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    driver.write_text(
        f'''import assert from "node:assert/strict";
import {{ bindSubmitButtonToForm }} from {json.dumps(module.as_uri())};
class FakeNode {{
  constructor(doc, id="") {{ this.ownerDocument=doc; this.id=id; this.attrs={{}}; this.listeners={{}}; }}
  setAttribute(name,value) {{ this.attrs[name]=String(value); }}
  getAttribute(name) {{ return this.attrs[name] ?? null; }}
  addEventListener(type,handler) {{ (this.listeners[type] ||= []).push(handler); }}
  dispatch(type,event={{}}) {{ for (const fn of this.listeners[type] || []) fn(event); }}
  click() {{
    if (this.attrs.type === "submit") {{
      const form=this.ownerDocument.getElementById(this.attrs.form);
      if (form) form.dispatch("submit", {{preventDefault(){{}}}});
    }}
  }}
}}
const nodes=new Map();
const doc={{ getElementById(id){{ return nodes.get(id) || null; }} }};
const form=new FakeNode(doc,"bundle-quantity-form");
const button=new FakeNode(doc);
button.attrs.type="submit";
nodes.set(form.id,form);
let previews=0;
form.addEventListener("submit",event=>{{event.preventDefault(); previews+=1;}});
assert.equal(bindSubmitButtonToForm(button,form),button);
assert.equal(button.getAttribute("form"),"bundle-quantity-form");
button.click();
assert.equal(previews,1,"external preview button click submits its owning form");
''',
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(driver)], text=True, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_bundle_quantity_summary_keeps_before_value_and_marks_confirmed_target(tmp_path: Path) -> None:
    facts = _facts(tmp_path)
    assert facts["summaryPreview"] == {
        "before": "调整前 4 套", "target": "目标 2 套", "success": "",
    }
    assert facts["summarySuccess"] == {
        "before": "调整前 4 套", "target": "已确认 2 套",
        "success": "渠道数量已回读确认：已确认 2 套。",
    }


def test_available_capacity_label_describes_capacity_for_this_link() -> None:
    source = _JS_PATH.read_text(encoding="utf-8")
    assert '["可供本链接", component.available, "件", false]' in source
    assert '["剩余可用", component.available, "件", false]' not in source


def test_confirm_button_is_explicitly_bound_to_confirm_handler() -> None:
    source = _JS_PATH.read_text(encoding="utf-8")
    assert 'confirm.addEventListener("click", () => confirmBundleQuantity(plan, confirm))' in source


def test_bundle_quantity_browser_fixture_exposes_one_three_component_target() -> None:
    fixture_path = Path(__file__).resolve().parent / "support" / "bundle_quantity_browser_fixture.py"
    spec = importlib.util.spec_from_file_location("bundle_quantity_browser_fixture_for_test", fixture_path)
    assert spec is not None and spec.loader is not None
    fixture = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = fixture
    spec.loader.exec_module(fixture)
    app, composition = fixture.build_bundle_quantity_browser_fixture()
    try:
        with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"}) as client:
            page = client.get(f"/products/{fixture.PRODUCT_KEY}/inventory")
            assert page.status_code == 200
            script = client.get("/static/js/inventory.js")
            assert script.status_code == 200
            assert "调整组合可售套数" in script.text
            response = client.get(f"/api/v1/products/{fixture.PRODUCT_KEY}/inventory/channels")
            assert response.status_code == 200
            by_sku = {row["internal_sku"]: row["channels"] for row in response.json()["data"]["skus"]}
            bundle_rows = [
                row for sku in (fixture.base.BUNDLE_SKU, fixture.base.SECOND_COMPONENT_SKU,
                                fixture.THIRD_COMPONENT_SKU)
                for row in by_sku[sku] if row.get("packaging_kind") == "fixed_bundle"
            ]
            assert len(bundle_rows) == 3
            assert all(row["can_adjust_bundle"] is True for row in bundle_rows)
            assert {row["listing_key"] for row in bundle_rows} == {"fixture-fixed-bundle-listing"}
            assert all(len(row["bundle_components"]) == 3 for row in bundle_rows)
            assert {component["internal_sku"] for component in bundle_rows[0]["bundle_components"]} == {
                fixture.base.BUNDLE_SKU, fixture.base.SECOND_COMPONENT_SKU, fixture.THIRD_COMPONENT_SKU,
            }
            def headers(actor: str, key: str) -> dict[str, str]:
                return {
                    "X-Authenticated-User": actor,
                    "Origin": "http://testserver",
                    "X-CSRF-Token": app.test_app.state.csrf.issue(actor=actor, host="testserver"),
                    "Idempotency-Key": key,
                }

            preview = client.post(
                f"/api/v1/products/{fixture.PRODUCT_KEY}/inventory/distributions/preview",
                json={"target_kind": "fixed_bundle", "reason": "浏览器夹具验收",
                      "bundle_target": {"channel_account_key": fixture.SINGLE_ACCOUNT,
                                        "listing_key": "fixture-fixed-bundle-listing",
                                        "member_key": "fixture-fixed-bundle-member", "quantity": 6}},
                headers=headers("bob", "fixture-preview-1"),
            )
            assert preview.status_code == 200
            plan = preview.json()["data"]
            assert plan["bundle_target"]["max_available_sets"] == 5
            assert len(plan["components"]) == 3
            forbidden_confirm = client.post(
                f"/api/v1/products/{fixture.PRODUCT_KEY}/inventory/distributions/{plan['distribution_id']}/confirm",
                json={}, headers=headers("bob", "fixture-editor-confirm"),
            )
            assert forbidden_confirm.status_code == 403
            confirmed = client.post(
                f"/api/v1/products/{fixture.PRODUCT_KEY}/inventory/distributions/{plan['distribution_id']}/confirm",
                json={}, headers=headers("dana", "fixture-publisher-confirm"),
            )
            assert confirmed.status_code == 200
            assert confirmed.json()["data"]["status"] == "UNKNOWN"
            reconciled = client.post(
                f"/api/v1/products/{fixture.PRODUCT_KEY}/inventory/distributions/{plan['distribution_id']}/reconcile",
                json={}, headers=headers("dana", "fixture-publisher-reconcile"),
            )
            assert reconciled.status_code == 200
            assert reconciled.json()["data"]["status"] == "SUCCEEDED"
    finally:
        composition.close()
