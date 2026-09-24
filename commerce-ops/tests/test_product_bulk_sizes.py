"""商品页批量尺码的输入、数量、隔离与失败分类；后端持久化另有真实集成测试。"""
import base64
import shutil
import subprocess
from pathlib import Path
import pytest

ROOT = Path(__file__).parents[1]

def test_bulk_sizes_behavior():
    node=shutil.which('node')
    if not node:pytest.skip('node unavailable')
    static=ROOT/'src/commerce_ops/web/static/js'
    def module(s):return 'data:text/javascript;base64,'+base64.b64encode(s.encode()).decode()
    source=(static/'product_size_editor.js').read_text()
    for name,version in [('structure_editor.js',''),('size_variant_editor.js','?v=size-reconcile-20260924')]:
        source=source.replace('/static/js/'+name+version,module((static/name).read_text()))
    js='''
import assert from 'node:assert/strict';
const {parseProductSizes,normalizeSizeWorkspace,normalizeSizeHeroes,sizePreview,safeRejection,validateSizeResult}=await import(MODULE);
assert.deepEqual(parseProductSizes('S M，L、XL\\n2XL'),['S','M','L','XL','2XL']);
assert.deepEqual(parseProductSizes('Talla única'),['Talla única']);
assert.deepEqual(parseProductSizes('S-M L-XL'),['S-M','L-XL']);
for(const s of ['', 'M m','Ｍ M'])assert.throws(()=>parseProductSizes(s));
const raw={product_key:'demo',revision_id:'r1',styles:[{style_id:'a',style_key:'A',status:'active',variants:[
{variant_id:'black-s',internal_sku:'BS',status:'active',dimensions:{color:'negro',size:'s'}},
{variant_id:'white-s',internal_sku:'WS',status:'active',dimensions:{color:'blanco',size:'s'}},
{variant_id:'old',status:'archived',dimensions:{color:'blanco',size:'m'}}]}]};
const w=normalizeSizeWorkspace(raw,'demo');assert.equal(w.options.length,2);
assert.equal(normalizeSizeWorkspace(raw,'wrong'),null);
const sizes=parseProductSizes('S M L XL 2XL'),p=sizePreview(w.options,w.options,sizes);
assert.deepEqual([p.target,p.reused,p.created,p.retired,p.final],[10,2,8,0,10]);
const one=sizePreview(w.options,[w.options[0]],sizes);assert.deepEqual([one.target,one.created,one.final],[5,4,6]);
const crossColor={...w.options[0],dimensions:{...w.options[0].dimensions,color:'azul',size:'s'}};
assert.equal(sizePreview(w.options,[crossColor],['S']).reused,0);
const sameAlias=[{...w.options[0],variant_id:'one-a',dimensions:{...w.options[0].dimensions,size:'one_size'}},{...w.options[0],variant_id:'one-b',dimensions:{...w.options[0].dimensions,size:'Única'}}];
assert.throws(()=>sizePreview(w.options,sameAlias,['one_size']),/二选一/);
const populated=w.options.flatMap(v=>sizes.map(s=>({...v,variant_id:v.variant_id+s,dimensions:{...v.dimensions,size:s}})));
const again=sizePreview(populated,[populated[0],populated[5]],sizes);assert.equal(again.created,0);assert.equal(again.final,10);
const more=[...w.options,{...w.options[0],variant_id:'other-style',style_key:'B'}];
assert.equal(sizePreview(more,more,sizes).target,15);
assert.equal(sizePreview(w.options,w.options,['M']).retired,0);
assert.equal(sizePreview(w.options,w.options,['M'],['black-s','white-s']).retired,2);
assert.throws(()=>sizePreview(w.options,[],sizes));
assert.throws(()=>sizePreview(w.options,w.options,Array.from({length:101},(_,i)=>String(i))));
for(const [status,reason] of [[503,'inventory_not_zero'],[200,'revision_conflict'],[409,'pending_recovery_required'],[409,'hero_coverage_incomplete'],[400,'unknown']])assert.equal(safeRejection(status,reason),false);
assert.equal(safeRejection(409,'inventory_not_zero'),true);assert.equal(safeRejection(409,'revision_conflict'),true);assert.equal(safeRejection(409,'ambiguous_identity'),true);
assert.deepEqual(normalizeSizeHeroes([{product_key:'demo',status:'draft',hero_version_id:'x'}],'demo'),[]);
for(const bad of [{},{assignments:[]},{assignments:[{}],revision_id:'r'}])assert.throws(()=>validateSizeResult(bad));
'''.replace('MODULE',repr(module(source)))
    result=subprocess.run([node,'--input-type=module','-e',js],capture_output=True,text=True)
    assert result.returncode==0,result.stderr


def test_bulk_entry_is_guarded_and_independent():
    template=(ROOT/'src/commerce_ops/web/templates/product_detail.html').read_text()
    assert '{% if can_write %}<button type="button" class="button button-primary" data-configure-product-sizes' in template
    source=(ROOT/'src/commerce_ops/web/static/js/product_size_editor.js').read_text()
    assert 'SIZE_GRID_ID' not in source
    assert '/structure/configure-sizes' in source
    assert 'sessionStorage.setItem(storageKey,JSON.stringify(frozen))' in source
    assert 'body:pending.body,idempotency:pending.key' in source
