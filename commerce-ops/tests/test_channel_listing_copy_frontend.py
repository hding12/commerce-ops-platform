"""Listing-copy UI contracts and its explicitly synthetic browser-fixture endpoint."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fixtures.channel import attribute_assist_fixture as fixture

_ROOT = Path(__file__).resolve().parents[1]
_JS = _ROOT / "src/commerce_ops/web/static/js/channel.js"
_SIZE_JS = _JS.parent / "channel_size_guidance.js"


def _node_listing_copy_facts(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = _JS.read_text(encoding="utf-8").replace(
        '/static/js/channel_size_guidance.js?v=size-guidance-ui-v1',
        "./channel_size_guidance.mjs",
    )
    (tmp_path / "channel.mjs").write_text(source, encoding="utf-8")
    (tmp_path / "channel_size_guidance.mjs").write_bytes(_SIZE_JS.read_bytes())
    driver = tmp_path / "listing-copy-contract.mjs"
    driver.write_text(r'''import * as m from './channel.mjs';
import assert from 'node:assert/strict';
const context={channel_account_key:'ml-account-02',product_key:'calzas-rojas',
  source_revision_id:'rev-1',category_id:'MLC1051',packaging_id:null,packaging_version:null,
  variant_keys:['variant-a','variant-b']};
const body=m.listingCopyRequestBody(context);
assert.deepEqual(Object.keys(body),['channel_account_key','product_key','source_revision_id',
  'category_id','packaging_id','packaging_version','variant_keys']);
assert.equal(body.packaging_id,null); assert.deepEqual(body.variant_keys,['variant-a','variant-b']);
const bundle=m.listingCopyRequestBody({...context,packaging_id:'fixture-pack-12',packaging_version:1,variant_keys:[]});
assert.deepEqual(bundle.variant_keys,[]);
assert.equal(bundle.packaging_id,'fixture-pack-12');
const key=m.listingCopyContextKey(body);
assert.equal(m.listingCopyContextKey({...body,variant_keys:['variant-b','variant-a']}),key,
  'variant key order does not create a different request context');
assert.notEqual(m.listingCopyContextKey({...body,category_id:'MLC1900'}),key);
assert.notEqual(m.listingCopyContextKey({...body,packaging_version:2}),key);
assert.equal(m.listingCopyAutoEligible({newPlan:true,categoryReady:true,historyReady:true}),true);
for (const override of [{historyReady:false},{historyReused:true},{manuallyEdited:true},{attempted:true},
  {newPlan:false},{categoryReady:false}]) {
  assert.equal(m.listingCopyAutoEligible({newPlan:true,categoryReady:true,historyReady:true,...override}),false);
}
assert.equal(m.listingCopyResponseIsCurrent({requestedContext:key,currentContext:key,
  requestedEditVersion:4,currentEditVersion:4}),true);
assert.equal(m.listingCopyResponseIsCurrent({requestedContext:key,currentContext:key,
  requestedEditVersion:4,currentEditVersion:5}),false,'manual edits make in-flight results stale');
assert.equal(m.listingCopyAutomaticApplyAllowed({requestedContext:key,currentContext:key,
  requestedEditVersion:4,currentEditVersion:4}),true);
assert.equal(m.listingCopyAutomaticApplyAllowed({requestedContext:key,currentContext:key,
  requestedEditVersion:4,currentEditVersion:4,manuallyEdited:true}),false);
const result=m.listingCopyResultOf({title:'Título sintético',description:'Descripción sintética',
  source_revision_id:'rev-1',packaging_id:null,packaging_version:null,warnings:['Revisar hechos']},body);
assert.equal(result.title,'Título sintético'); assert.deepEqual(result.warnings,['Revisar hechos']);
assert.throws(()=>m.listingCopyResultOf({...result,source_revision_id:'rev-old'},body));
assert.throws(()=>m.listingCopyResultOf({...result,packaging_id:'fixture-pack-12'},body));
console.log(JSON.stringify({body,autoEligible:true,staleEditRejected:true,manualProtects:true}));
''', encoding="utf-8")
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_listing_copy_request_and_stale_result_contracts(tmp_path: Path) -> None:
    facts = _node_listing_copy_facts(tmp_path)
    assert facts["autoEligible"] is True
    assert facts["staleEditRejected"] is True
    assert facts["manualProtects"] is True


@pytest.mark.parametrize("mode,status", [("success", 200), ("failure", 503)])
def test_attribute_fixture_listing_copy_response_is_synthetic_and_context_bound(mode: str, status: int) -> None:
    app, composition = fixture.build_app(copy_mode=mode)
    body = {
        "channel_account_key": "ml-account-02", "product_key": "calzas-rojas",
        "source_revision_id": "revision-synthetic-1", "category_id": fixture.CATEGORY_ID,
        "packaging_id": None, "packaging_version": None,
        "variant_keys": ["variant-synthetic-red-m"],
    }
    try:
        with TestClient(app, base_url="http://127.0.0.1") as client:
            response = client.post("/api/v1/channel/ai/listing-copy", json=body,
                                   headers={"x-authenticated-user": "peter"})
        assert response.status_code == status
        if mode == "success":
            result = response.json()["data"]
            assert result["source_revision_id"] == body["source_revision_id"]
            assert result["packaging_id"] is None
            assert result["packaging_version"] is None
            assert result["warnings"] and "sintética" in result["warnings"][0]
    finally:
        composition.close()


def test_listing_copy_browser_ui_has_distinct_status_and_preview_controls() -> None:
    source = _JS.read_text(encoding="utf-8")
    template = (_ROOT / "src/commerce_ops/web/templates/listing_plan.html").read_text(encoding="utf-8")
    assert 'CHANNEL_API.listingCopy()' in source
    assert 'requestListingCopy({ manual: true })' in source
    assert '"应用 AI 草稿"' in source
    assert '"来源：AI 草稿 · 请核对后保存。"' in source
    assert 'plan-copy-status' in template and 'role="status"' in template
    assert "正在根据商品事实、类目和所选 SKU 生成文案" in source
    assert "listing-copy-spinner" in source
    assert "本页不通过 VLM" not in template
    # A rejected/failed response leaves both controlled fields untouched; only successful
    # branches below the response validation assign result values.
    request = source[source.index("async function requestListingCopy"):source.index("async function openSizeExpansion")]
    failure = request[request.index("} catch (err) {", request.index("const response = await apiFetch(CHANNEL_API.listingCopy")):]
    assert 'title.value = result.title' not in failure
    assert 'description.value = result.description' not in failure
