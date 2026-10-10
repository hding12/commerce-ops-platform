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
  runBulkOperations, bulkReleaseAllowed, bulkResultMatches, normalizeChannelSnapshot,
  normalizeSkuChannelRows, channelStatusText, channelReasonText, safeDistributable,
  distributionChannelEditable, distributionSkuBlockReason, movementPreview,
  buildDistributionPreviewBody, canReconcileDistribution }} from {json.dumps(module.as_uri())};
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
const channels=normalizeChannelSnapshot({{
  accounts:[{{channel_account_key:"ml-main",account_label:"ML 主店",channel:"mercado_libre"}},
    {{channel_account_key:"paris",account_label:"Paris",channel:"paris"}}],
  capabilities:{{preview:true,confirm:false}},
  skus:[{{internal_sku:"A",channels:[
    {{channel_account_key:"ml-main",status:"ok",quantity:0,confirmed_quantity:2,unknown_exposure_quantity:1,can_sync:true}},
    {{channel_account_key:"paris",status:"unpublished",quantity:null,confirmed_quantity:0,unknown_exposure_quantity:0,can_sync:true}},
  ]}},{{internal_sku:"B",channels:[
    {{channel_account_key:"ml-main",status:"error",quantity:null,confirmed_quantity:null,unknown_exposure_quantity:null,can_sync:false}},
    {{channel_account_key:"paris",status:"unsupported",quantity:null,confirmed_quantity:0,unknown_exposure_quantity:0,can_sync:false}},
  ]}},{{internal_sku:"PENDING",pending_distribution:true,pending_distribution_id:"synthetic-plan"}}],
}});
const a=channels.skus.get("A"); const b=channels.skus.get("B");
facts.channelStates=[channelStatusText(a.get("ml-main").status,a.get("ml-main").quantity),
  channelStatusText(a.get("paris").status,a.get("paris").quantity),
  channelStatusText(b.get("ml-main").status,b.get("ml-main").quantity),
  channelStatusText(b.get("paris").status,3)];
facts.safe=[safeDistributable(8,[...a.values()]),safeDistributable(8,[...b.values()]),
  safeDistributable(8,[...a.values()].map(row=>({{...row,quantity:null}})))];
const parisOnly={{key:"paris",status:"unsupported",quantity:3,confirmedQuantity:3,
  unknownExposureQuantity:0,canSync:false}};
const mlOnly={{key:"ml-main",status:"ok",quantity:2,confirmedQuantity:2,
  unknownExposureQuantity:1,canSync:true}};
const partial=normalizeSkuChannelRows(new Map([["paris",parisOnly]]),channels.accounts);
facts.partial=partial.map(row=>({{status:row.status,quantity:row.quantity,
  confirmed:row.confirmedQuantity,canSync:row.canSync}}));
facts.unsupported=[distributionChannelEditable(parisOnly),
  distributionChannelEditable(mlOnly),distributionSkuBlockReason([mlOnly,parisOnly]),
  distributionSkuBlockReason([{{...mlOnly,unknownExposureQuantity:0}},parisOnly])];
facts.unpublishedEditable=distributionChannelEditable(a.get("paris"));
facts.pending=channels.pendingSkus.has("PENDING");
facts.pendingReason=distributionSkuBlockReason([mlOnly,parisOnly],true);
facts.capacity=safeDistributable(20,[mlOnly,parisOnly]);
facts.localAvailability=safeDistributable(20,[{{status:"error",confirmedQuantity:null,unknownExposureQuantity:null}}],
  {{confirmed_allocated:15,unknown_exposure:2,remaining_publishable:3}});
facts.reasons=[channelReasonText("unsupported"),channelReasonText("listing_not_found"),channelReasonText("opaque-backend-reason")];
facts.stocktakeGuard=movementPreview("stocktake","14",{{on_hand:18}},{{confirmed_allocated:15,unknown_exposure:0}});
facts.distribution=buildDistributionPreviewBody("库存调整",[{{internal_sku:"A",targets:[
  {{channel_account_key:"ml-main",quantity:3}},{{channel_account_key:"paris",quantity:0}}]}}]);
const multi=normalizeChannelSnapshot({{
  accounts:[{{channel_account_key:"ml-main",account_label:"ML 主店"}}],
  skus:[{{internal_sku:"PACK",channels:[
    {{channel_account_key:"ml-main",status:"ok",quantity:2,confirmed_quantity:10,unknown_exposure_quantity:0,
      listing_key:"listing-a",member_key:"member-a",packaging_id:"pkg-5",snapshot_seq:7,units_per_sale:5,
      confirmed_base_units:10,unknown_base_units:0,external_member_id:"external-a",can_sync:true}},
    {{channel_account_key:"ml-main",status:"ok",quantity:1,confirmed_quantity:10,unknown_exposure_quantity:0,
      listing_key:"listing-b",member_key:"member-b",packaging_id:"pkg-5",snapshot_seq:8,units_per_sale:5,
      confirmed_base_units:5,unknown_base_units:0,external_member_id:"external-b",can_sync:true}},
  ]}}],
}});
const multiRows=normalizeSkuChannelRows(multi.skus.get("PACK"),multi.accounts);
facts.multiLinks={{count:multiRows.length,physical:multiRows.map(row=>row.confirmedQuantity),sale:multiRows.map(row=>row.quantity),
  editable:multiRows.map(distributionChannelEditable),safe:safeDistributable(20,multiRows),
  summary:multi.skus.get("PACK").get("ml-main").length}};
const legacyRows=normalizeSkuChannelRows(new Map([["ml-main",{{key:"ml-main",quantity:2,unitsPerSale:5,
  canSync:true,accountConfirmedQuantity:10,accountUnknownExposureQuantity:0,
  confirmedQuantity:null,unknownExposureQuantity:null}}]]),[{{key:"ml-main",label:"ML"}}]);
const legacyMismatch=normalizeSkuChannelRows(new Map([["ml-main",{{key:"ml-main",quantity:2,unitsPerSale:5,
  canSync:true,accountConfirmedQuantity:11,accountUnknownExposureQuantity:0,
  confirmedQuantity:null,unknownExposureQuantity:null}}]]),[{{key:"ml-main",label:"ML"}}]);
const legacyMulti=normalizeSkuChannelRows(new Map([["ml-main",[
  {{key:"ml-main",quantity:2,unitsPerSale:5,canSync:true,accountConfirmedQuantity:10,accountUnknownExposureQuantity:0,confirmedQuantity:null}},
  {{key:"ml-main",quantity:0,unitsPerSale:5,canSync:true,accountConfirmedQuantity:10,accountUnknownExposureQuantity:0,confirmedQuantity:null}},
]]]),[{{key:"ml-main",label:"ML"}}]);
facts.legacyBackfill={{exact:legacyRows[0].confirmedQuantity,unknown:legacyRows[0].unknownExposureQuantity,
  mismatch:legacyMismatch[0].confirmedQuantity,multi:legacyMulti.map(row=>row.confirmedQuantity)}};
facts.multiTarget=buildDistributionPreviewBody("包装库存调整",[{{internal_sku:"PACK",targets:[
  {{channel_account_key:"ml-main",listing_key:"listing-a",member_key:"member-a",quantity:3}},
  {{channel_account_key:"ml-main",listing_key:"listing-b",member_key:"member-b",quantity:0}},
]}}]);
facts.partialLink=buildDistributionPreviewBody("包装库存调整",[{{internal_sku:"PACK",targets:[
  {{channel_account_key:"ml-main",listing_key:"listing-a",quantity:1}},
]}}]).ok;
facts.duplicate=buildDistributionPreviewBody("库存调整",[{{internal_sku:"A",targets:[{{channel_account_key:"ml-main",quantity:3}}]}},
  {{internal_sku:"A",targets:[{{channel_account_key:"paris",quantity:0}}]}}]).ok;
facts.badTarget=buildDistributionPreviewBody("库存调整",[{{internal_sku:"A",targets:[
  {{channel_account_key:"ml-main",quantity:-1}}]}}]).ok;
facts.reconcile=["UNKNOWN","NEEDS_REVIEW","FAILED","SUCCEEDED"].map(canReconcileDistribution);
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


def test_channel_snapshot_keeps_unknown_states_distinct_and_builds_scoped_preview(tmp_path: Path) -> None:
    facts = _facts(tmp_path)
    assert facts["channelStates"] == ["0", "未上架", "查询失败", "3 · 仅查询"]
    assert facts["safe"] == [5, None, 5]
    assert facts["partial"] == [
        {"status": "unpublished", "quantity": None, "confirmed": 0, "canSync": False},
        {"status": "unsupported", "quantity": 3, "confirmed": 3, "canSync": False},
    ]
    assert facts["unsupported"] == [False, False, "此 SKU 有结果待核对的占用，请先核对原操作", None]
    assert facts["unpublishedEditable"] is False
    assert facts["pending"] is True
    assert facts["pendingReason"] == "此 SKU 有未完成的渠道分配，请先核对结果"
    assert facts["capacity"] == 14
    assert facts["localAvailability"] == 3
    assert facts["reasons"] == [
        "该渠道暂不支持库存同步", "未找到对应的上架记录", "渠道返回异常，请核对账号与上架状态"
    ]
    assert facts["stocktakeGuard"]["ok"] is False
    assert facts["stocktakeGuard"]["shortage"] == 1
    assert "当前至少需保留 15 件，本次少 1 件" in facts["stocktakeGuard"]["message"]
    assert facts["distribution"] == {
        "ok": True,
        "body": {
            "reason": "库存调整",
            "rows": [{"internal_sku": "A", "targets": [
                {"channel_account_key": "ml-main", "quantity": 3},
                {"channel_account_key": "paris", "quantity": 0},
            ]}],
        },
    }
    assert facts["multiLinks"] == {
        "count": 2, "physical": [10, 5], "sale": [2, 1],
        "editable": [True, True], "safe": 5, "summary": 2,
    }
    assert facts["legacyBackfill"] == {"exact": 10, "unknown": 0, "mismatch": None, "multi": [None, None]}
    assert facts["multiTarget"]["body"]["rows"][0]["targets"] == [
        {"channel_account_key": "ml-main", "listing_key": "listing-a", "member_key": "member-a", "quantity": 3},
        {"channel_account_key": "ml-main", "listing_key": "listing-b", "member_key": "member-b", "quantity": 0},
    ]
    assert facts["partialLink"] is False
    assert facts["duplicate"] is False
    assert facts["badTarget"] is False
    assert facts["reconcile"] == [True, False, False, False]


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
