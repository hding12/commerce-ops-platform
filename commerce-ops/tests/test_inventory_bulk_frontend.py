"""库存批量编辑器的纯函数合同：筛选、预检、幂等与停止/恢复语义。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_JS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "inventory.js"
)


def _facts(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用；主代理负责真实浏览器验收")
    module = tmp_path / "inventory.mjs"
    driver = tmp_path / "facts.mjs"
    module.write_text(_JS_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    driver.write_text(
        f'''import {{ bulkSkuStatus, bulkEditableSkus, buildBulkOperations,
  runBulkOperations, bulkReleaseAllowed, bulkResultMatches }} from {json.dumps(module.as_uri())};
const active = {{internal_sku:"A", balance:{{on_hand:4,revision:3}}, cost_current:null}};
const archived = {{internal_sku:"B", status:"archived", balance:{{on_hand:9}}}};
const unknown = {{internal_sku:"C", status:"retired", balance:{{on_hand:2}}}};
const failedDraft = {{reviewed:true, items:[{{status:"succeeded"}},{{status:"failed"}}]}};
const facts = {{
  resultMatches: [bulkResultMatches(null, {{action:"receive",internal_sku:"A"}}),
    bulkResultMatches({{skus:[{{internal_sku:"A",resulting_balance:3}}]}}, {{action:"receive",internal_sku:"A"}}),
    bulkResultMatches({{skus:[{{internal_sku:"B",resulting_balance:3}}]}}, {{action:"receive",internal_sku:"A"}}),
    bulkResultMatches({{skus:[{{internal_sku:"A",resulting_balance:3}}]}}, {{action:"stocktake",internal_sku:"A",actual_quantity:0}})],
  release:[bulkReleaseAllowed(failedDraft), bulkReleaseAllowed(failedDraft, true),
    bulkReleaseAllowed({{...failedDraft,reviewed:false}}),
    bulkReleaseAllowed({{...failedDraft,items:[{{status:"unknown"}},{{status:"failed"}}]}}),
    bulkReleaseAllowed({{...failedDraft,items:[{{status:"in_flight"}},{{status:"failed"}}]}})],
  statuses:[bulkSkuStatus(active), bulkSkuStatus(archived), bulkSkuStatus(unknown)],
  active:bulkEditableSkus([active,archived,unknown], true, {{receive:true,stocktake:true,record_cost:true}}, "receive").map(x=>x.internal_sku),
  viewer:bulkEditableSkus([active], false, {{receive:true}}, "receive").length,
  forbidden:bulkEditableSkus([active], true, {{receive:false}}, "receive").length,
  empty:buildBulkOperations([], "stocktake", "0", "盘点", ()=>"unused").items.length,
  zero:buildBulkOperations([active], "stocktake", "0", "盘点", ()=>"k1"),
  invalid:buildBulkOperations([active], "receive", "0", "入库", ()=>"k2").ok,
  costs:buildBulkOperations([active], "record_cost", "120", "成本调整", ()=>"k3").items[0],
}};
const sent=[];
let keyNumber=0;
const nextKey=()=>"key-"+(++keyNumber);
const items=buildBulkOperations([active,{{...active,internal_sku:"D"}},{{...active,internal_sku:"E"}}], "receive", "3", "补货", nextKey).items;
let first=true;
facts.first=await runBulkOperations(items, async (body,key)=>{{
  const parsed=JSON.parse(body); sent.push({{body:parsed,key}});
  if (parsed.internal_sku==="D" && first) {{ first=false; throw Object.assign(new Error("unknown"),{{unknown:true}}); }}
  return {{ok:true}};
}});
facts.first={{...facts.first,items:facts.first.items.map(item=>({{...item}}))}};
facts.afterFirst=sent.slice();
facts.second=await runBulkOperations(items, async (body,key)=>{{ sent.push({{body:JSON.parse(body),key}}); return {{ok:true}}; }});
facts.afterSecond=sent.slice();
facts.edited=buildBulkOperations([active], "stocktake", "1", "复盘", ()=>"fresh-key").items[0];
facts.revisions=items.map(item=>JSON.parse(item.bodyText).expected_balance_revision);
const failedItems=buildBulkOperations([active,{{...active,internal_sku:"F"}}], "receive", "1", "失败例", (()=>{{let n=0;return()=>"fail-"+(++n)}})()).items;
facts.failed=await runBulkOperations(failedItems, async ()=>{{ throw new Error("known failure"); }});
console.log(JSON.stringify(facts));
''',
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(driver)], text=True, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_bulk_filter_permission_validation_and_zero_stocktake(tmp_path: Path) -> None:
    facts = _facts(tmp_path)
    assert facts["statuses"] == ["active", "archived", "unknown"]
    assert facts["active"] == ["A"]
    assert facts["viewer"] == facts["forbidden"] == 0
    assert facts["empty"] == 0
    assert facts["zero"]["ok"] is True
    assert facts["zero"]["items"][0]["body"] == {
        "action": "stocktake", "internal_sku": "A", "actual_quantity": 0,
        "expected_balance_revision": 3, "reason": "盘点"
    }
    assert facts["revisions"] == [3, 3, 3]
    assert facts["invalid"] is False
    assert facts["costs"]["body"] == {
        "action": "record_cost", "internal_sku": "A", "amount": 120,
        "currency": "CLP", "reason": "成本调整", "set_as_current": True
    }


def test_bulk_stops_on_unknown_and_retry_skips_success_with_same_key_body(tmp_path: Path) -> None:
    facts = _facts(tmp_path)
    assert [row["status"] for row in facts["first"]["items"]] == ["succeeded", "unknown", "pending"]
    assert len(facts["afterFirst"]) == 2
    assert [row["status"] for row in facts["second"]["items"]] == ["succeeded", "succeeded", "succeeded"]
    assert facts["afterSecond"][2] == facts["afterSecond"][1]
    assert len(facts["afterSecond"]) == 4
    assert facts["afterSecond"][1]["key"] == facts["afterSecond"][2]["key"]
    assert facts["afterSecond"][1]["body"] == facts["afterSecond"][2]["body"]
    assert facts["edited"]["key"] == "fresh-key"
    assert facts["edited"]["key"] != facts["afterSecond"][1]["key"]
    assert [row["status"] for row in facts["failed"]["items"]] == ["failed", "pending"]
    assert facts["failed"]["stoppedAt"] == 0


def test_failed_batch_can_end_only_after_review_without_unknown_requests(tmp_path: Path) -> None:
    assert _facts(tmp_path)["release"] == [True, False, False, False, False]


def test_bulk_rejects_missing_or_mismatched_success_payload(tmp_path: Path) -> None:
    assert _facts(tmp_path)["resultMatches"] == [False, True, False, False]
