"""执行页面实际异步函数；全部为合成状态和可控网络响应。"""
import shutil
import subprocess
from pathlib import Path
import pytest

JS = Path(__file__).resolve().parents[1] / 'src/commerce_ops/web/static/js/channel.js'

def test_optional_attribute_actual_page_lifecycle(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    (tmp_path / 'channel.mjs').write_bytes(JS.read_bytes())
    driver = tmp_path / 'driver.mjs'
    driver.write_text(r'''
import * as m from './channel.mjs';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source = fs.readFileSync(new URL('./channel.mjs', import.meta.url), 'utf8');
const functions = source.slice(source.indexOf('  const OPTIONAL_UNFILLED_ZH'), source.indexOf('  //: 一个商品级属性'))
  + source.slice(source.indexOf('  function optionalAiContext()'), source.indexOf('  //: 隐藏变体属性区'));
const renderer = source.slice(source.indexOf('  function productInputFor('), source.indexOf('  //: 商品级属性区'));
const select = source.slice(source.indexOf('  async function selectCategory('), source.indexOf('  function applySuggestion('));
const schema = [{attribute_id:'MATERIAL',required:false,allow_variations:false,domain:['lana','algodón']},
  {attribute_id:'COLOR',required:false,allow_variations:false,domain:null}];
const state = {step:2,targetAccountKey:'a',targetProductKey:'p',targetRevision:'r',heroRef:'h',
  category:{category_id:'c'},categorySchema:[],attributes:{},attributeSources:{},variationDims:[],variationAttributes:{},
  optionalAi:{status:'idle',request:0,attempted:false},autoAttributes:new Set()};
let calls=0, resolve, reject, nextDisabled=false;
const summary={textContent:''};
const nodeStub={value:'descripción',append(){},querySelector:()=>summary};
const el=(tag,attrs)=>({value:attrs.value||'',textContent:attrs.text||'',attrs:{...attrs},events:{},
  setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];},
  closest:()=>({classList:{remove(){}}}),addEventListener(k,fn){this.events[k]=fn;}});
const apiFetch = async (url) => {
  if (url.includes('/categories/')) return {data:{attributes:schema}};
  calls++;
  return new Promise((yes,no)=>{resolve=yes;reject=no;});
};
const noop=()=>{};
const args = {state,caps:{canWrite:true},$:()=>nodeStub,apiFetch,requireObject:p=>p.data,
  paintCategoryAttributes:noop,paintSteps:()=>{nextDisabled=state.step===2&&state.optionalAi.status==='loading';},
  optionalAttributesContext:m.optionalAttributesContext,optionalAttributesRequest:m.optionalAttributesRequest,
  mergeOptionalAttributes:m.mergeOptionalAttributes,CHANNEL_API:m.CHANNEL_API,
  updateModeLockUI:noop,hideVariationPanel:noop,clearNode:noop,el,
  attributeLabelText:a=>a.attribute_id,variationValueKind:()=>'',attributeSourceText:()=>'',attributeSemantic:()=>'',
  autoFillAttributesFromProduct:noop,reconcileVariationToSchema:()=>[],setNotice:noop,
  alertError:()=>{throw Error('unexpected schema failure');},alertNode:nodeStub};
const {requestOptionalAttributes:request,invalidateOptionalAi:invalidate,selectCategory:choose,productInputFor} =
  new Function(...Object.keys(args), functions+renderer+select+';return {requestOptionalAttributes,invalidateOptionalAi,selectCategory,productInputFor};')(...Object.values(args));
assert.equal(await request(),false); assert.equal(state.optionalAi.attempted,false);
await choose({category_id:'c'});
assert.equal(calls,1); assert.equal(state.optionalAi.status,'loading'); assert.equal(nextDisabled,true);
assert.equal(await request({manual:true}),false); assert.equal(calls,1);
state.attributes.MATERIAL='algodón'; state.attributeSources.MATERIAL='manual';
resolve({data:{attributes:{MATERIAL:'lana'},unfilled_attributes:{COLOR:'insufficient_evidence'}}}); await new Promise(setImmediate);
assert.equal(state.attributes.MATERIAL,'algodón'); assert.equal(nextDisabled,false);
assert.equal(state.optionalAi.unfilled.COLOR,'insufficient_evidence');
const [,input,,missing]=productInputFor(schema[1]);
assert.equal(input.attrs['aria-describedby'],'attr-unfilled-COLOR');
assert.match(missing.textContent,/AI 暂无法判断/);
input.value='rojo';input.events.input();
assert.equal(state.optionalAi.unfilled.COLOR,undefined);assert.equal(missing.hidden,true);
assert.equal(input.attrs['aria-describedby'],undefined);assert.equal(summary.textContent.includes('待补'),false);
state.attributes={};state.attributeSources={};invalidate();
const late=request(); state.step=3; invalidate();resolve({data:{attributes:{MATERIAL:'lana'}}});
assert.equal(await late,false); assert.deepEqual(state.attributes,{});
state.step=2;invalidate();const fail=request();reject({reason:'provider_unavailable'});
assert.equal(await fail,false);assert.equal(nextDisabled,false);assert.match(state.optionalAi.error,/AI 服务暂不可用/);
const count=calls;assert.equal(await request(),false);assert.equal(calls,count);
const retry=request({manual:true});resolve({data:{attributes:{MATERIAL:'lana'}}});
assert.equal(await retry,true);assert.equal(state.attributes.MATERIAL,'lana');assert.equal(state.attributeSources.MATERIAL,'ai');
assert.equal(nextDisabled,false);
const merged=m.mergeOptionalAttributes({schema,existing:{MATERIAL:''},sources:{MATERIAL:'manual'},suggestions:{MATERIAL:'lana'}});
assert.equal(merged.values.MATERIAL,'');
assert.equal(m.optionalAttributesRequest({description:' d '}).description,'d');
''', encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
def test_next_button_shows_validation_reason_at_navigation(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    function = source[source.index('  function bindStepNav()'):source.index('  function currentStepIssue()')]
    driver = tmp_path / 'navigation.cjs'
    driver.write_text('''
const assert = require('node:assert/strict');
const state={step:2,confirmed:false};
const nodes={};
const $=id=>nodes[id] ||= {textContent:'',addEventListener(type,fn){this.click=fn;}};
let next=0, issue='请填写必填属性：COLOR';
const currentStepIssue=()=>issue;
const setNotice=()=>{};
const syncSelectionsFromContent=()=>{};
const syncStep3Rows=()=>{};
const gotoStep=step=>{next=step};
''' + function + '''
bindStepNav();
(async()=>{
await $('wizard-next').click();
assert.match($('wizard-hint').textContent,/COLOR/);
assert.equal(next,0);
issue='';await $('wizard-next').click();assert.equal(next,3);
})();
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
