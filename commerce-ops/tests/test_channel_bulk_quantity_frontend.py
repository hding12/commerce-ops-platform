"""定向验证发布页批量数量编辑与渠道售价错误反馈的前端合同。"""

from __future__ import annotations

import shutil
import subprocess
import re
from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parents[1]
_JS = _ROOT / "src/commerce_ops/web/static/js/channel.js"
_GUIDANCE_JS = _ROOT / "src/commerce_ops/web/static/js/channel_size_guidance.js"
_PROGRESS_JS = _ROOT / "src/commerce_ops/web/static/js/channel_progress.js"


def test_bulk_quantity_and_price_apply_validate_scope_and_preserve_other_fields(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用；真实浏览器验收由主代理执行")
    source = _JS.read_text(encoding="utf-8")
    source, replacements = re.subn(
        r'(["\'])/static/js/channel_size_guidance\.js(?:\?[^"\']*)?\1',
        '"./channel_size_guidance.mjs"', source,
    )
    assert replacements == 1
    source, progress_replacements = re.subn(
        r'(["\'])/static/js/channel_progress\.js(?:\?[^"\']*)?\1',
        '"./channel_progress.mjs"', source,
    )
    assert progress_replacements == 1
    (tmp_path / "channel.mjs").write_text(source, encoding="utf-8")
    shutil.copyfile(_GUIDANCE_JS, tmp_path / "channel_size_guidance.mjs")
    shutil.copyfile(_PROGRESS_JS, tmp_path / "channel_progress.mjs")
    driver = tmp_path / "bulk.mjs"
    driver.write_text(r'''
import assert from 'node:assert/strict';
import { applyBulkMemberInteger } from './channel.mjs';
const source = [
  {internal_sku:'A', color:'Rojo', price:'9990', qty:'1', units:'12'},
  {internal_sku:'B', color:'Azul', price:'10990', qty:'2', units:'12'},
  {internal_sku:'C', color:'Rojo', price:'11990', qty:'3', units:'12'},
];
const bulkQty = applyBulkMemberInteger({members:source,field:'qty',value:'4',scope:'all'});
assert.equal(bulkQty.ok,true);
assert.deepEqual(bulkQty.members.map(m=>m.qty),['4','4','4']);
assert.deepEqual(bulkQty.members.map(m=>m.price),['9990','10990','11990']);
assert.equal(bulkQty.members.reduce((n,m)=>n+Number(m.qty)*Number(m.units),0),144);
const colorPrice = applyBulkMemberInteger({members:source,field:'price',value:'15990',scope:'Rojo',scopeOf:m=>m.color});
assert.deepEqual(colorPrice.members.map(m=>m.price),['15990','10990','15990']);
assert.deepEqual(source.map(m=>m.price),['9990','10990','11990'],'original values are not mutated');
for (const value of ['0','-2','2.5',' 4']) {
  const invalid = applyBulkMemberInteger({members:source,field:'qty',value,scope:'all'});
  assert.equal(invalid.ok,false,value);
  assert.equal(invalid.members,source,'invalid input leaves member array untouched');
}
assert.equal(applyBulkMemberInteger({members:source,field:'units',value:'2'}).ok,false);
console.log('ok');
''', encoding="utf-8")
    proc = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_price_save_failure_is_inline_persistent_and_does_not_mark_valid_amount_invalid() -> None:
    source = _JS.read_text(encoding="utf-8")
    assert 'state.priceSaveErrors[failedSku] = { message:' in source
    assert 'invalid: false' in source
    assert '"aria-invalid": priceError?.invalid ? "true" : null' in source
    assert 'role: "alert", text: priceError.message' in source
    assert 'text: state.priceSaveNotice' in source, "save feedback must survive row redraw"
    assert 'report(message, "editor")' in source, "save failure is also shown in the page notice"
    assert 'node.removeAttribute("aria-invalid")' in source, "editing clears stale invalid state"


def test_bulk_quantity_click_path_updates_each_rendered_row_and_total() -> None:
    source = _JS.read_text(encoding="utf-8")
    start = source.index("const applyValue = (field, input, label) => {")
    end = source.index('const applyPrice = button("应用售价"', start)
    apply_path = source[start:end]
    assert 'document.querySelector(`#plan-step3-members tr[data-sku="${CSS.escape(rowKey)}"]`)' in apply_path
    assert 'row.lastElementChild.textContent = String(unitsFor(member) || "—")' in apply_path
    assert "recalcStep3Note();" in apply_path, "Q×N summary is recomputed after row updates"
    assert 'state.priceSaveNotice = "";' in apply_path, "batch price edits clear stale save failures"
