"""商品分类 UI 行为与合成 fixture 的定向测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from support.catalog_classification_fixture import build_classification_fixture


ROOT = Path(__file__).parents[1]
CATALOG_JS = ROOT / "src/commerce_ops/web/static/js/catalog_classification.js"
INTAKE_JS = ROOT / "src/commerce_ops/web/static/js/intake_classification.js"


def run_node(tmp_path: Path, source: str) -> object:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    module = tmp_path / "check.mjs"
    module.write_text(source, encoding="utf-8")
    result = subprocess.run([node, str(module)], text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_synthetic_fixture_has_human_paths_and_manual_null() -> None:
    fixture = build_classification_fixture()
    payload = fixture.get_payload()
    assert payload["data"]["items"][0]["category_path"] == ["home-textiles", "floor-mats"]
    result = fixture.apply([{"product_key": "synthetic-unknown", "category_id": None}])
    item = result["data"]["items"][-1]
    assert item["category_id"] is None
    assert item["classification_source"] == "manual"


def test_catalog_helpers_filter_ancestors_and_freeze_exact_body(tmp_path: Path) -> None:
    fixture = build_classification_fixture().get_payload()["data"]
    script = f"""
      import {{ categoryPathLabel, filterClassificationItems, freezeClassificationRequest, buildClassificationBody, classifyWriteError, pendingScope, normalizeClassificationPayload, categoryTree }} from {json.dumps(CATALOG_JS.as_uri())};
      const categories = {json.dumps(fixture['categories'])};
      const items = {json.dumps(fixture['items'])};
      const selected = filterClassificationItems(items, {{categoryId: 'home-textiles'}}).map(x => x.product_key);
      const body = buildClassificationBody([{{product_key:'synthetic-unknown',category_id:null,expected_version:0}}]);
      const frozen = freezeClassificationRequest(body, 'fixed-key');
      const valid = {{taxonomy_version:1,categories,items,can_write:true,can_manage:true}};
      let invalidRejected = false;
      try {{ normalizeClassificationPayload({{data:{{taxonomy_version:1,categories,items:[],can_write:true}}}}); }} catch (_) {{ invalidRejected = true; }}
      console.log(JSON.stringify({{path:categoryPathLabel('floor-mats', categories),selected,frozen,invalidRejected,children:categoryTree(categories).children.get('women-clothing').map(x=>x.category_id),outcomes:[classifyWriteError(400),classifyWriteError(409),classifyWriteError(500),classifyWriteError(200)],scope:pendingScope('alice','/products')}}));
    """
    result = run_node(tmp_path, script)
    assert result["path"] == "家居家纺 / 地垫"
    assert result["selected"] == ["synthetic-mat"]
    assert result["frozen"]["key"] == "fixed-key"
    assert json.loads(result["frozen"]["bodyText"])["updates"][0]["category_id"] is None
    assert result["invalidRejected"] is True
    assert result["children"] == ["women-camisoles"]
    assert result["outcomes"] == ["rejected", "conflict", "unknown", "unknown"]
    assert "alice" in result["scope"]


def test_templates_preserve_existing_card_actions_and_add_navigation() -> None:
    products = (ROOT / "src/commerce_ops/web/templates/products.html").read_text(encoding="utf-8")
    detail = (ROOT / "src/commerce_ops/web/templates/product_detail.html").read_text(encoding="utf-8")
    assert 'data-taxonomy-tree' in products
    assert 'data-apply-bulk' in products
    assert 'href="{{ item.detail_url }}"' in products
    assert 'href="{{ item.media_url }}"' in products
    assert 'href="{{ item.inventory_url }}"' in products
    assert 'data-product-classification' in detail
    assert 'catalog_classification.js' in detail
    assert 'data-catalog-root-count>{{ total }}</span>' in products
    assert 'data-catalog-root-count>0</span>' in products
    assert 'data-catalog-root-count>—</span>' in products
    assert 'data-clear-category' in products


def test_filtering_hides_cards_without_changing_order_or_total(tmp_path: Path) -> None:
    script = f"""
      import {{ applyCardState }} from {json.dumps(CATALOG_JS.as_uri())};
      const makeCard = productKey => ({{dataset:{{productKey,productName:productKey}},hidden:false,querySelector:()=>null}});
      const cards = [makeCard('new'),makeCard('old'),makeCard('middle')];
      const root = {{querySelectorAll:()=>cards}};
      const items = [
        {{product_key:'new',name:'新商品',category_id:'recent',category_path:['recent']}},
        {{product_key:'old',name:'旧商品',category_id:'archive',category_path:['archive']}},
        {{product_key:'middle',name:'中间商品',category_id:'recent',category_path:['recent']}},
      ];
      const first = applyCardState(root,items,[],'','recent');
      const order = cards.map(card=>card.dataset.productKey);
      const second = applyCardState(root,items,[],'旧','');
      console.log(JSON.stringify({{order,hidden:cards.map(card=>card.hidden),first,second}}));
    """
    result = run_node(tmp_path, script)
    assert result["order"] == ["new", "old", "middle"]
    assert result["hidden"] == [True, False, True]
    assert result["first"] == {"visible": 2, "total": 3}
    assert result["second"] == {"visible": 1, "total": 3}


def test_intake_suggestion_is_read_only_and_maps_human_path(tmp_path: Path) -> None:
    fixture = build_classification_fixture().get_payload()["data"]
    script = f"""
      import {{ suggestionQuery, suggestionText }} from {json.dumps(INTAKE_JS.as_uri())};
      console.log(JSON.stringify({{query:suggestionQuery({{name:'女童背心',productTypeKey:'kids'}}),text:suggestionText({{data:{{category_id:'women-camisoles',category_path:['clothing','women-clothing','women-camisoles'],needs_refinement:false}}}}, {json.dumps(fixture['categories'])}),unavailable:suggestionText({{data:{{category_id:'women-camisoles',category_path:['missing-internal-id'],needs_refinement:false}}}}, [])}}));
    """
    result = run_node(tmp_path, script)
    assert result["query"] == "name=%E5%A5%B3%E7%AB%A5%E8%83%8C%E5%BF%83&product_type_key=kids"
    assert "clothing / women-clothing" not in result["text"]
    assert "女士服装" in result["text"]
    assert "不会阻塞入库" in result["text"]
    assert "missing-internal-id" not in result["unavailable"]
    assert "暂不可用" in result["unavailable"]


def test_write_ack_requires_complete_exact_next_version(tmp_path: Path) -> None:
    script = f"""
      import {{ validateClassificationSuccess, validateCategorySuccess }} from {json.dumps(CATALOG_JS.as_uri())};
      const update={{product_key:'synthetic',category_id:null,expected_version:2}};
      const item={{...update,category_path:[],classification_source:'manual',classification_version:3,needs_refinement:true}};
      const run=data=>{{try {{ validateClassificationSuccess({{data}},[update]);return true; }} catch (_) {{return false;}}}};
      const category={{category_id:'synthetic-category',parent_id:null,label:'合成',sort_order:0}};
      const cat=data=>{{try {{validateCategorySuccess({{data}},'synthetic-category',2);return true;}} catch (_) {{return false;}}}};
      console.log(JSON.stringify({{assignment:[run({{items:[item],replayed:false}}),run({{items:[item]}}),run({{items:[],replayed:false}}),run({{items:[{{...item,classification_version:2}}],replayed:true}}),run({{items:[{{...item,classification_version:4}}],replayed:false}})],category:[cat({{taxonomy_version:3,categories:[category],replayed:false}}),cat({{taxonomy_version:3,categories:[category]}}),cat({{taxonomy_version:2,categories:[category],replayed:true}})]}}));
    """
    result = run_node(tmp_path, script)
    assert result["assignment"] == [True, False, False, False, False]
    assert result["category"] == [True, False, False]
