"""尺码批量入口的输入边界；真实数量/持久化由结构服务与浏览器覆盖。"""
import base64
import shutil
import subprocess
from pathlib import Path

import pytest


def test_size_input_keeps_sizes_and_rejects_duplicates():
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = Path(__file__).parents[1] / "src/commerce_ops/web/static/js/size_variant_editor.js"
    url = "data:text/javascript;base64," + base64.b64encode(source.read_bytes()).decode()
    script = f'''import {{automaticSizeRetireVariantIds, explicitAutomaticSizeRetireVariantIds, canonicalSizeKey, parseSizes, groupSizeSources, retirableSizeVariants, sizesFromGridRows}} from "{url}";
import assert from "node:assert/strict";
assert.equal(canonicalSizeKey(" one_size "), "one_size");
for (const value of ["onesize", "one size", "unica", "única", "talla unica", "talla única", " ÚNICA "]) assert.equal(canonicalSizeKey(value), "one_size");
assert.equal(canonicalSizeKey(null), "");
assert.notEqual(canonicalSizeKey("unknown"), "one_size");
assert.deepEqual(parseSizes("S，M\\nL"), ["S", "M", "L"]);
assert.equal(8 * parseSizes("S, M").length, 16);
assert.deepEqual(sizesFromGridRows([{{size:"S-M",row_id:"1:1"}},{{size:"L-XL",row_id:"1:2"}}]),["S-M","L-XL"]);
assert.deepEqual(sizesFromGridRows([{{size:"US 8,5",row_id:"1:1"}}]),["US 8,5"]);
for (const rows of [[],[{{size:"",row_id:"1"}}],[{{size:"M"}}],[{{size:"M",row_id:"1"}},{{size:"m",row_id:"2"}}],[{{size:"M",row_id:"1"}},{{size:"L",row_id:"1"}}]]) assert.throws(()=>sizesFromGridRows(rows));
const options = [{{variant_id:"s",style_key:"a",dimensions:{{color:"blue",size:"S"}}}},{{variant_id:"m",style_key:"a",dimensions:{{color:"blue",size:"M"}}}},{{variant_id:"base",style_key:"a",dimensions:{{color:"blue"}}}},{{variant_id:"other",style_key:"b",dimensions:{{color:"blue"}}}}];
assert.deepEqual(groupSizeSources(options).map(x=>x.variant_id), ["base","other"]);
const oneSize = [
  {{variant_id:"one-a",style_key:"a",dimensions:{{color:"blue",size:"one_size"}}}},
  {{variant_id:"one-b",style_key:"a",dimensions:{{color:"blue",size:"Única"}}}},
];
assert.deepEqual(groupSizeSources(oneSize).map(x=>x.variant_id), ["one-a","one-b"]);
assert.deepEqual(groupSizeSources([oneSize[1]]).map(x=>x.variant_id), ["one-b"]);
assert.deepEqual(retirableSizeVariants({{
  sources:[{{variant_id:"one",style_key:"a",dimensions:{{color:"blue",size:"one_size"}}}}],
  existingOptions:[
    {{variant_id:"one",variant_key:"one",style_key:"a",dimensions:{{color:"blue",size:"one_size"}}}},
    {{variant_id:"m",variant_key:"m",style_key:"a",dimensions:{{color:"blue",size:"M"}}}},
    {{variant_id:"other",variant_key:"other",style_key:"a",dimensions:{{color:"blue",size:"L"}}}},
    {{variant_id:"other-style",variant_key:"other-style",style_key:"b",dimensions:{{color:"blue",size:"L"}}}},
  ], sizes:["M"], sourceColors:{{}}
}}).map(x=>x.variant_id), ["one","other"]);
assert.deepEqual(retirableSizeVariants({{
  sources:[{{variant_id:"blank",style_key:"a",dimensions:{{color:null,size:null}}}}],
  existingOptions:[{{variant_id:"blank-s",style_key:"a",dimensions:{{color:null,size:"S"}}}}],
  sizes:["M"], sourceColors:{{blank:"azul"}}
}}).map(x=>x.variant_id), ["blank-s"]);
assert.deepEqual(automaticSizeRetireVariantIds({{
  sources:[{{variant_id:"blank",style_key:"a",dimensions:{{color:null,size:null}}}}],
  existingOptions:[{{variant_id:"blank-s",style_key:"a",dimensions:{{color:null,size:"S"}}}},{{variant_id:"blank-m",style_key:"a",dimensions:{{color:null,size:"M"}}}}],
  sizes:["M"], sourceColors:{{blank:"azul"}}
}}), ["blank","blank-m"]);
const filledSizeSource = {{variant_id:"blank-m",style_key:"a",dimensions:{{color:null,size:"M"}}}};
const filledSizeAutomatic = automaticSizeRetireVariantIds({{
  sources:[filledSizeSource], existingOptions:[filledSizeSource], sizes:["M"], sourceColors:{{"blank-m":"azul"}}
}});
assert.deepEqual(filledSizeAutomatic, ["blank-m"]);
assert.deepEqual(explicitAutomaticSizeRetireVariantIds({{sources:[filledSizeSource], automaticVariantIds:filledSizeAutomatic}}), ["blank-m"]);
assert.deepEqual(explicitAutomaticSizeRetireVariantIds({{
  sources:[{{variant_id:"blank",style_key:"a",dimensions:{{color:null,size:null}}}}], automaticVariantIds:["blank","blank-m"]
}}), ["blank-m"]);
assert.equal(groupSizeSources(Array.from({{length:24}}, (_,i)=>({{variant_id:String(i),style_key:"a",dimensions:{{color:String(i%8),size:i<8?null:i<16?"S":"M"}}}}))).length,8);
for (const value of ["", "S, s", "Ｍ,M", "x".repeat(81)]) assert.throws(() => parseSizes(value));
'''
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_product_size_preview_reuses_one_size_alias_without_retirement(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    root = Path(__file__).parents[1] / "src/commerce_ops/web/static/js"
    product = (root / "product_size_editor.js").read_text()
    product = product.replace('from "/static/js/structure_editor.js"', 'from "./structure_editor.js"')
    product = product.replace('from "/static/js/size_variant_editor.js?v=size-reconcile-20260924"', 'from "./size_variant_editor.js"')
    (tmp_path / "product_size_editor.mjs").write_text(product)
    (tmp_path / "size_variant_editor.js").write_bytes((root / "size_variant_editor.js").read_bytes())
    (tmp_path / "structure_editor.js").write_text("export function createSubmissionKey() { return 'test-key'; }\n")
    driver = tmp_path / "preview.mjs"
    driver.write_text(r'''
import assert from "node:assert/strict";
import {parseProductSizes, sizePreview} from "./product_size_editor.mjs";
const options=[{variant_id:"v-unica",style_key:"style",dimensions:{color:"rojo",size:"Única"}}];
const source={variant_id:"v-source",style_key:"style",dimensions:{color:"rojo",size:"one_size"}};
const preview=sizePreview(options,[source],parseProductSizes("one size"));
assert.equal(preview.reused,1);
assert.equal(preview.created,0);
assert.equal(preview.retired,0);
assert.throws(()=>parseProductSizes("one_size, Única"),/重复/);
assert.throws(()=>sizePreview(options,[source,{variant_id:"v-unica-2",style_key:"style",dimensions:{color:"rojo",size:"Única"}}],["one_size"]),/二选一/);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
