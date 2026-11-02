"""执行页面实际异步函数；全部为合成状态和可控网络响应。"""
import shutil
import subprocess
import json
import re
from pathlib import Path
import pytest

JS = Path(__file__).resolve().parents[1] / 'src/commerce_ops/web/static/js/channel.js'


def _write_importable_channel(tmp_path):
    source, replacements = re.subn(
        r'(["\'])/static/js/channel_size_guidance\.js(?:\?[^"\']*)?\1',
        '"./channel_size_guidance.mjs"', JS.read_text(encoding='utf-8'))
    assert replacements == 1
    source, replacements = re.subn(
        r'(["\'])/static/js/channel_progress\.js(?:\?[^"\']*)?\1',
        '"./channel_progress.mjs"', source)
    assert replacements == 1
    (tmp_path / 'channel.mjs').write_text(source)
    (tmp_path / 'channel_size_guidance.mjs').write_bytes(
        (JS.parent / 'channel_size_guidance.js').read_bytes())
    (tmp_path / 'channel_progress.mjs').write_bytes(
        (JS.parent / 'channel_progress.js').read_bytes())


def _extract_js_function(source, name, next_name):
    start = source.index(f'  function {name}(')
    end = source.index(f'\n  function {next_name}(', start)
    return source[start:end]


def test_product_switch_resets_and_reselects_ready_hero(tmp_path):
    """换商品不得继续提交上一商品的 hero_version_id。"""
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    revision_start = source.index('export function channelSourceRevision(')
    revision_end = source.index('\nexport function ', revision_start + 1)
    revision_helper = source[revision_start:revision_end].replace('export ', '', 1)
    fixed_bundle_helper = source[source.index('  function isFixedBundle()'):source.index('  function componentDescription(')]
    functions = source[
        source.index('  async function onProductSelected('):
        source.index('  // ----- 第 2 步：内容 -----')
    ]
    category_helpers = ''.join(
        _extract_js_function(source, name, next_name)
        for name, next_name in [
            ('invalidateCategoryRecommendation', 'invalidateCategorySearch'),
            ('invalidateCategorySearch', 'invalidateCategorySuggestion'),
            ('invalidateCategorySuggestion', 'clearCategoryCandidates'),
            ('clearCategoryCandidates', 'clearAiSuggestedCategoryTerms'),
            ('clearAiSuggestedCategoryTerms', 'clearAllCategoryRecommendationTerms'),
            ('clearAllCategoryRecommendationTerms', 'appendAiSuggestedCategoryTerms'),
        ]
    )
    functions = revision_helper + _extract_js_function(source, 'isParisTarget', 'parisAttributeName') + category_helpers + fixed_bundle_helper + functions
    functions += source[source.index('  function sizeSelectionKey()'):source.index('  window.addEventListener("pagehide"')]
    functions += source[
        source.index('  function paintHeroSelect()'):
        source.index('  function contentIssues()')
    ]
    driver = tmp_path / 'product-switch-hero.cjs'
    driver.write_text(r'''
const assert=require('node:assert/strict');
const state={targetAccount:{channel:'mercado_libre'},catalogItems:[{product_key:'new-product',revision_id:'rev-new'}],
  targetProductKey:'old-product',targetRevision:'rev-old',heroRef:'hero-old',heroes:[{hero_version_id:'hero-old',status:'ready'}],
  workspace:null,options:[],categorySchema:[],productLoaded:true,planView:null,packagings:[],packagingId:null,packagingVersion:null};
const select={options:[],disabled:false,_value:'',append(...items){this.options.push(...items);},
  set value(value){this._value=this.options.some((item)=>item.value===value)?value:'';},get value(){return this._value;}};
const fields={'plan-hero-select':select,'plan-title-input':{value:''},'plan-description-input':{value:''},
  'step-1-target':{textContent:''},'category-attributes':{}};
const $=(id)=>fields[id];
const clearNode=(node)=>{node.options=[];node._value='';};
const el=(_tag,attrs)=>({...attrs});
const invalidateOptionalAi=()=>{},resetAttributeState=()=>{},paintProductPreview=()=>{};
const liveStatus=()=>{},clearLiveStatus=()=>{},live={};
const MEDIA_API={workspace:()=>'/workspace',heroVersions:()=>'/heroes'};
const loadPackagings=async()=>[];
const apiFetch=async(path)=>path==='/workspace'
  ? {data:{revision_id:'rev-new',styles:[]}}
  : {data:[{hero_version_id:'hero-new',version_name:'ml-ready',status:'ready',bindings:[]}]};
const requireObject=(payload)=>payload.data,requireHeroVersions=(payload)=>payload.data;
const skuOptionsOf=()=>[],autoFillProductDraft=()=>{},autoFillAttributesFromProduct=()=>{};
const paintCategoryAttributes=()=>{},paintPackagingSelector=()=>{},updateModeLockUI=()=>{};
let publishedContextPaints=0,measurementReads=0,noticeMessages=[];
const noticeNode={textContent:'',hidden:true,className:''};
const setNotice=(message)=>{noticeMessages.push(message);noticeNode.textContent=message;noticeNode.hidden=!message;};
const paintPublishedContext=()=>{publishedContextPaints++;};
const loadParisMeasurements=async(productKey,revisionId)=>{measurementReads++;state.parisMeasurementsStatus='success';return Boolean(productKey&&revisionId);};
const channelZh=()=>'',requestAiSuggestion=async()=>{};
const fillText=()=>{};let categorySuggestionRequest=0,productFactsSelectionRequest=0,productSelectionRequest=0,publishingContextRequest=0;
let publishContextLoadRequest=0,categoryRequest=0,categorySearchRequest=0,categoryRecommendationRequest=0,sizeGridRequest=0;
let memberSelectionInitialized=false,recoveryRestoreSettled=false,recoveryAttemptedFor='',recoveryCleared=false,recoveryStaleBlocked=false;
let categorySyncs=0;const syncCategorySearchControls=()=>{categorySyncs++;};
const resetListingCopyForNewTarget=()=>{state.listingCopy={status:'idle',manuallyEdited:false};};
const productFactsPromises=new Map();
const recoveryPreview={status:'idle',data:null,error:'',reviewedContentKey:'',savedReviewKey:'',loading:false,sourceChanged:false};
const paintContent=()=>{paintHeroSelect();};let stepPaints=0;const paintSteps=()=>{stepPaints++;};
''' + functions + r'''
(async()=>{
  assert.equal(await onProductSelected('new-product'),true,noticeMessages.join(' | '));
  assert.equal(publishedContextPaints,1,'product selection refreshes published-source context');
  assert.equal(measurementReads,1,'product selection waits for current-revision measurement context');
  assert.ok(stepPaints>0,'product selection refreshes the visible wizard step');
  assert.equal(noticeNode.textContent,'','successful product selection clears any stale notice');
  assert.equal(state.heroRef,'hero-new','新商品必须选择自己的 READY 主图');
  assert.equal(select.value,'hero-new');
  state.heroRef='hero-old';
  paintHeroSelect();
  assert.equal(state.heroRef,'hero-new','不属于当前商品的主图引用必须被替换');
  state.heroes=[];state.heroRef='hero-new';
  paintHeroSelect();
  assert.equal(state.heroRef,'','无 READY 主图时不得保留旧引用');
})();
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr

def test_optional_attribute_actual_page_lifecycle(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'driver.mjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
import * as m from './channel.mjs';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source = fs.readFileSync(new URL('./channel.mjs', import.meta.url), 'utf8');
const parisTarget=source.slice(source.indexOf('  function isParisTarget()'),source.indexOf('  function parisAttributeName('));
const publishedSourceGuard=source.slice(source.indexOf('  function hasCurrentCategoryPublishedSource()'),source.indexOf('  function paintPublishedContext('));
const packagingValues=source.slice(source.indexOf('  function applyPackagingAttributeValues('),source.indexOf('  function applyPackagingSelection('));
const functions = publishedSourceGuard + parisTarget + packagingValues + source.slice(source.indexOf('  const OPTIONAL_UNFILLED_ZH'), source.indexOf('  //: 一个商品级属性'))
  + source.slice(source.indexOf('  function optionalAiContext()'), source.indexOf('  //: 隐藏变体属性区'));
const renderer = source.slice(source.indexOf('  function productInputFor('), source.indexOf('  //: 商品级属性区'));
const select = source.slice(source.indexOf('  async function selectCategory('), source.indexOf('  function applySuggestion('));
const schema = [{attribute_id:'MATERIAL',required:false,allow_variations:false,domain:['lana','algodón']},
  {attribute_id:'COLOR',required:false,allow_variations:false,domain:null}];
const state = {step:2,targetAccount:{channel:'mercado_libre'},targetAccountKey:'a',targetProductKey:'p',targetRevision:'r',heroRef:'h',
  category:{category_id:'c'},categorySchema:[],attributes:{},attributeSources:{},variationDims:[],variationAttributes:[],selected:[],options:[],
  optionalAi:{status:'idle',request:0,attempted:false},attributeEvidence:{status:'idle',request:0},autoAttributes:new Set()};
let calls=0, resolve, reject, nextDisabled=false, recoverySchedules=0;
const summary={textContent:''};
const nodeStub={value:'descripción',append(){},querySelector:()=>summary};
const el=(tag,attrs)=>({value:attrs.value||'',textContent:attrs.text||'',attrs:{...attrs},events:{},
  setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];},
  closest:()=>({classList:{remove(){}}}),addEventListener(k,fn){this.events[k]=fn;}});
const apiFetch = async (url) => {
  if (url.includes('/categories/')) return {data:{attributes:schema}};
  if (url.includes('attribute-evidence-preview')) return {data:{mode:'vision',source_revision_id:'r'}};
  calls++;
  return new Promise((yes,no)=>{resolve=yes;reject=no;});
};
const noop=()=>{};
const args = {state,usesSkuAttributes:()=>state.modeValue==='one_listing_with_variations',caps:{canWrite:true},$:()=>nodeStub,apiFetch,requireObject:p=>p.data,
      paintCategoryAttributes:noop,paintVariationPanel:noop,paintSteps:()=>{nextDisabled=state.step===2&&state.optionalAi.status==='loading';},
  optionalAttributesContext:m.optionalAttributesContext,optionalAttributesRequest:m.optionalAttributesRequest,
  mergeOptionalAttributes:m.mergeOptionalAttributes,mergeVariantAttributes:m.mergeVariantAttributes,
  unappliedVariantSuggestions:m.unappliedVariantSuggestions,CHANNEL_API:m.CHANNEL_API,
  duplicateColorSkus:m.duplicateColorSkus,variationCapableAttrs:m.variationCapableAttrs,
  publishRecoveryBlocksAutomaticAi:m.publishRecoveryBlocksAutomaticAi,updateModeLockUI:noop,hideVariationPanel:noop,clearNode:noop,el,document:{querySelectorAll:()=>[]},
      attributeShortLabel:m.attributeShortLabel,attributeLabelText:a=>a.attribute_id,variationValueKind:m.variationValueKind,
      attributeUsesEditableText:m.attributeUsesEditableText,attributeTextMaxLength:m.attributeTextMaxLength,attributeSourceText:id=>
        state.attributeSources[id]==='ai'?m.aiAttributeReviewLabel(state.optionalAi.reviewRequiredAttributes?.includes(id)):'来源：人工修改',
      attributeSemantic:()=>'',optionalAttributeSummaryText:m.optionalAttributeSummaryText,
      aiAttributeReviewLabel:m.aiAttributeReviewLabel,attributeAllowsCustom:m.attributeAllowsCustom,attributeRequirement:m.attributeRequirement,fillText:noop,
      autoFillAttributesFromProduct:noop,reconcileVariationToSchema:()=>[],setNotice:noop,lockedVariantAttributeIds:m.lockedVariantAttributeIds,selectedPackaging:()=>null,
      schedulePublishRecovery:()=>{recoverySchedules++;},
  alertError:()=>{throw Error('unexpected schema failure');},alertNode:nodeStub};
const {requestOptionalAttributes:request,invalidateOptionalAi:invalidate,selectCategory:choose,productInputFor} =
  new Function(...Object.keys(args), functions+renderer+select+';return {requestOptionalAttributes,invalidateOptionalAi,selectCategory,productInputFor};')(...Object.values(args));
assert.equal(await request(),false); assert.equal(state.optionalAi.attempted,false);
state.categorySchema=schema;
const first=request();
await new Promise(setImmediate);
assert.equal(calls,1); assert.equal(state.optionalAi.status,'loading'); assert.equal(nextDisabled,true);
assert.equal(await request({manual:true}),false); assert.equal(calls,1);
state.attributes.MATERIAL='algodón'; state.attributeSources.MATERIAL='manual';
    resolve({data:{attributes:{MATERIAL:'lana'},unfilled_attributes:{COLOR:'insufficient_evidence'},variant_attributes:{red:{COLOR:'rojo'}}}}); await first; await new Promise(setImmediate);
assert.equal(state.attributes.MATERIAL,'algodón'); assert.equal(nextDisabled,false);
    assert.equal(state.optionalAi.unfilled.COLOR,'insufficient_evidence');
    assert.equal(state.optionalAi.variantAttributes.red.COLOR,'rojo');
const [,input,,missing]=productInputFor(schema[1]);
assert.equal(input.attrs['aria-describedby'],'attr-unfilled-COLOR');
assert.match(missing.textContent,/VLM 暂无法判断/);
input.value='rojo';input.events.input();
assert.equal(state.optionalAi.unfilled.COLOR,undefined);assert.equal(missing.hidden,true);
assert.equal(input.attrs['aria-describedby'],undefined);assert.equal(summary.textContent.includes('待补'),false);
state.attributes={};state.attributeSources={};invalidate();
const late=request(); await new Promise(setImmediate); state.step=3; invalidate();resolve({data:{attributes:{MATERIAL:'lana'}}});
assert.equal(await late,false); assert.deepEqual(state.attributes,{});
state.step=2;invalidate();const fail=request();await new Promise(setImmediate);reject({reason:'provider_unavailable'});
assert.equal(await fail,false);assert.equal(nextDisabled,false);assert.match(state.optionalAi.error,/VLM 服务暂不可用/);
const count=calls;assert.equal(await request(),false);assert.equal(calls,count);
const invalid=request({manual:true});await new Promise(setImmediate);reject({reason:'model_output_invalid'});
assert.equal(await invalid,false);assert.match(state.optionalAi.error,/模型返回的属性格式或证据不符合要求，未应用结果/);
const mismatch=request({manual:true});await new Promise(setImmediate);reject({reason:'hero_version_product_mismatch'});
assert.equal(await mismatch,false);assert.match(state.optionalAi.error,/当前商品不匹配/);
const retry=request({manual:true});await new Promise(setImmediate);resolve({data:{attributes:{MATERIAL:'lana'},
  review_required_attributes:['MATERIAL'],prompt_revision:'p2-test'}});
assert.equal(await retry,true);assert.equal(state.attributes.MATERIAL,'lana');assert.equal(state.attributeSources.MATERIAL,'ai');
assert.deepEqual(state.optionalAi.reviewRequiredAttributes,['MATERIAL']);assert.equal(state.optionalAi.promptRevision,'p2-test');
const [,suggestedInput,suggestedSource]=productInputFor(schema[0]);
assert.equal(suggestedSource.textContent,'推断建议·待确认');
const failedRetry=request({manual:true});await new Promise(setImmediate);reject({reason:'provider_unavailable'});
assert.equal(await failedRetry,false);assert.deepEqual(state.optionalAi.reviewRequiredAttributes,['MATERIAL']);
const [,preservedInput,preservedSource]=productInputFor(schema[0]);
assert.equal(preservedInput.value,'lana');assert.equal(preservedSource.textContent,'推断建议·待确认');
suggestedInput.value='人工确认值';suggestedInput.events.input();
assert.deepEqual(state.optionalAi.reviewRequiredAttributes,[],'manual edit clears review-required metadata');
assert.equal(suggestedSource.textContent,'来源：人工修改');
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
    function = _extract_js_function(source, 'isListingCopyBusy', 'isAttributeAnalysisBusy') + source[source.index('  function bindStepNav()'):source.index('  function currentStepIssue()')]
    driver = tmp_path / 'navigation.cjs'
    driver.write_text('''
const assert = require('node:assert/strict');
const state={step:2,confirmed:false,listingCopy:{status:'idle'}}; const caps={canWrite:true}; const saveSelectedChannelPrices=async()=>true;
const isAttributeAnalysisBusy=()=>false;
const nodes={};const document={listeners:new Map(),addEventListener(type,fn){this.listeners.set(type,fn);}};
const $=id=>nodes[id] ||= {textContent:'',addEventListener(type,fn){this.click=fn;}};
let next=0, issue='请填写必填属性：COLOR';
const currentStepIssue=()=>issue;
const setNotice=()=>{};
const syncSelectionsFromContent=()=>{};
const syncStep3Rows=()=>{};
const gotoStep=step=>{next=step};
''' + function + '''
bindStepNav();
assert.deepEqual([...document.listeners.keys()].sort(),['change','input']);
(async()=>{
await $('wizard-next').click();
assert.match($('wizard-hint').textContent,/COLOR/);
assert.equal(next,0);
issue='';await $('wizard-next').click();assert.equal(next,3);
})();
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr

def test_variant_suggestion_mapping_domain_and_manual_protection(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'variant.mjs'
    driver.write_text('''
import * as m from './channel.mjs';
const schema=[{attribute_id:'COLOR',allow_variations:true,domain:['rojo']},{attribute_id:'SIZE',allow_variations:true,domain:['M']}];
const out=m.mergeVariantAttributes({schema,dims:['COLOR','SIZE'],selected:[{internal_sku:'A',variant_key:'v-a'},{internal_sku:'B',variant_key:'v-b'}],existing:{B:{COLOR:'manual'}},sources:{B:{COLOR:'manual'}},suggestions:{'v-a':{COLOR:'rojo - regalos',SIZE:'M'},'v-b':{COLOR:'azul',SIZE:'M'}}});
if(out.values.A.COLOR!=='rojo - regalos'||out.values.A.SIZE!=='M'||out.values.B.COLOR!=='manual'||out.values.B.SIZE!=='M') process.exit(1);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_partial_variant_suggestions_show_dimension_and_keep_blank_reason(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    source = (tmp_path / 'channel.mjs').read_text()
    driver = tmp_path / 'partial-variant.mjs'
    driver.write_text(r'''
import * as m from './channel.mjs';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source=fs.readFileSync(new URL('./channel.mjs',import.meta.url),'utf8');
const state={selected:[{internal_sku:'A',variant_key:'a'},{internal_sku:'B',variant_key:'b'},{internal_sku:'C',variant_key:'c'}],
 options:[{internal_sku:'A',variant_key:'a'},{internal_sku:'B',variant_key:'b'},{internal_sku:'C',variant_key:'c'}],
 categorySchema:[{attribute_id:'COLOR',allow_variations:true,domain:['Rojo'],allow_custom_value:false}],
 variationDims:[],variantDimensionChoices:{context:'ctx',excluded:[]},attributes:{},attributeSources:{},variationAttributes:{B:{COLOR:'manual azul'}},
 variationAttributeSources:{B:{COLOR:'manual'}},optionalAi:{variantAttributes:{a:{COLOR:'Rojo'},b:{},c:{}},unfilledVariant:{b:{COLOR:'input_missing'},c:{COLOR:'model_output_invalid'}},reviewRequiredVariantAttributes:{}},
 step:2,categorySchema:[]};
state.categorySchema=[{attribute_id:'COLOR',allow_variations:true,domain:['Rojo'],allow_custom_value:false}];
const parisTarget=source.slice(source.indexOf('  function isParisTarget()'),source.indexOf('  function parisAttributeName('));
const body=parisTarget+source.slice(source.indexOf('  function applyVariantAiSuggestions()'),source.indexOf('  async function requestOptionalAttributes('));
const apply=new Function('state','document','optionalAiContext','variationCapableAttrs','isUserProduct','attributeAllowsCustom','matchDomainValue','mergeVariantAttributes','unappliedVariantSuggestions','paintVariationPanel',body+';return applyVariantAiSuggestions')(
 state,{querySelectorAll:()=>[]},()=> 'ctx',m.variationCapableAttrs,()=>false,()=>false,(domain,value)=>domain.find(x=>x.toLowerCase()===value.toLowerCase())||'',m.mergeVariantAttributes,m.unappliedVariantSuggestions,()=>{});
state.variantDimensionChoices.excluded=['COLOR'];
apply();
assert.deepEqual(state.variationDims,[],'explicit dimension deselection stays authoritative');
assert.equal(state.variationAttributes.A?.COLOR,undefined);
state.variantDimensionChoices.excluded=[];
const first=apply();
assert.deepEqual(state.variationDims,['COLOR'],'one valid selected SKU suggestion makes the field visible');
assert.equal(state.variationAttributes.A.COLOR,'Rojo');
assert.equal(state.variationAttributes.B.COLOR,'manual azul','missing suggestion preserves manual value');
assert.deepEqual(state.variationAttributeSources.B.COLOR,'manual');
const second=apply();
assert.equal(state.variationAttributes.A.COLOR,'Rojo','repeated application is stable');
assert.equal(state.variationAttributes.B.COLOR,'manual azul');
assert.equal(second.count,1);
const mapSource=source.slice(source.indexOf('  const OPTIONAL_UNFILLED_ZH'),source.indexOf('  function optionalUnfilledReason'));
const reasons=new Function(mapSource+';return OPTIONAL_UNFILLED_ZH')();
const cellSource=source.slice(source.indexOf('  function variationCellFor('),source.indexOf('  //: 变体维度勾选切换'));
const nodeFor=(tag,attrs={},children=[])=>({tag,attrs:{...attrs},children:[...children],events:{},value:attrs.value||'',className:'',hidden:!!attrs.hidden,
 append(...items){this.children.push(...items)},addEventListener(k,fn){this.events[k]=fn},setAttribute(k,v){this.attrs[k]=v},removeAttribute(k){delete this.attrs[k]}});
const variationCellFor=new Function('state','el','isParisTarget','selectedSizeGrid','parisAttributeName','attributeShortLabel','variationValueKind','attributeUsesEditableText','attributeTextMaxLength','parisAttributeValueLabel','aiAttributeReviewLabel','ATTRIBUTE_SOURCE_ZH','OPTIONAL_UNFILLED_ZH','duplicateColorSkus','document',cellSource+';return variationCellFor')(
 state,(tag,attrs,children)=>nodeFor(tag,attrs,children),()=>false,()=>null,()=>'',id=>id,()=> 'text',()=>true,()=>200,(_schema,v)=>v,()=>'',{},reasons,()=>new Set(),{querySelectorAll:()=>[]});
const missingCell=variationCellFor(state.selected[2],'COLOR',state.categorySchema[0]);
assert.match(missingCell.children.at(-1).textContent,/该项辅助结果未通过校验/);
assert.equal(missingCell.children[0].value,'');
missingCell.children[0].value='Azul';
missingCell.children[0].events.input();
assert.equal(state.variationAttributes.C.COLOR,'Azul','the operator can fill the missing SKU');
assert.equal(state.variationAttributeSources.C.COLOR,'manual');
apply();
assert.equal(state.variationAttributes.C.COLOR,'Azul','later suggestion application preserves the manual repair');
for(const reason of ['input_missing','model_output_missing','model_output_duplicate','model_output_invalid']) assert.ok(reasons[reason],`missing visible text for ${reason}`);
assert.match(reasons.input_missing,/手动填写/);
assert.match(reasons.model_output_missing,/手动补充|手动填写/);
assert.match(reasons.model_output_duplicate,/冲突/);
assert.match(reasons.model_output_invalid,/校验/);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_unapplied_variant_suggestions_explain_sku_and_dimension_selection(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'unapplied.mjs'
    driver.write_text('''
import * as m from './channel.mjs';
import assert from 'node:assert/strict';
const schema=[{attribute_id:'COLOR',allow_variations:true},{attribute_id:'SIZE',allow_variations:true}];
const suggestions={'v-a':{COLOR:'rojo',SIZE:'M'},'v-b':{COLOR:'azul'}};
const pending=m.unappliedVariantSuggestions({schema,dims:['COLOR'],selected:[{internal_sku:'A',variant_key:'v-a'}],
  options:[{internal_sku:'A',variant_key:'v-a'},{internal_sku:'B',variant_key:'v-b'}],suggestions});
assert.deepEqual(pending,[
  {variantKey:'v-a',sku:'A',attributeId:'SIZE',value:'M',reason:'dimension_not_selected'},
  {variantKey:'v-b',sku:'B',attributeId:'COLOR',value:'azul',reason:'sku_not_selected'},
]);
assert.match(m.unappliedVariantSuggestionText(pending[0]),/建议值“M”未应用/);
assert.match(m.unappliedVariantSuggestionText(pending[0]),/尚未选为变体维度/);
assert.match(m.unappliedVariantSuggestionText(pending[0]),/请勾选该维度/);
assert.match(m.unappliedVariantSuggestionText(pending[1]),/SKU B 当前未选中/);
assert.match(m.unappliedVariantSuggestionText(pending[1]),/SKU 组合（成员）/);
assert.equal(m.aiAttributeReviewLabel(true),'推断建议·待确认');
assert.equal(m.aiAttributeReviewLabel(false),'AI建议，请核对');
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_text_attribute_evidence_request_and_required_attribute_assistance(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'evidence.mjs'
    driver.write_text('''
import * as m from './channel.mjs';
import assert from 'node:assert/strict';
const request=m.optionalAttributesRequest({channelAccountKey:'a',productKey:'p',sourceRevisionId:'r',categoryId:'c',
  evidencePreviewId:'preview-1',approvedEvidenceIds:['e-1'],lockedAttributes:['MATERIAL','GENDER'],
  lockedVariantAttributes:{'variant-a':['COLOR']}});
assert.deepEqual(request.approved_evidence_ids,['e-1']);
assert.deepEqual(request.locked_attributes,['MATERIAL','GENDER']);
assert.deepEqual(request.locked_variant_attributes,{'variant-a':['COLOR']});
assert.equal(Object.hasOwn(request,'claims'),false);
assert.equal(Object.hasOwn(request,'evidence'),false);
assert.equal(request.description,null,'text mode must not send the raw description');
const schema=[{attribute_id:'GENDER',required:true,domain:['Mujer']},
  {attribute_id:'MATERIAL',required:true,domain:['lana']},
  {attribute_id:'BRAND',required:false,domain:['Genérica']}];
let result=m.mergeOptionalAttributes({schema,suggestions:{GENDER:'Mujer',MATERIAL:'lana'}});
assert.deepEqual(result.values,{GENDER:'Mujer',MATERIAL:'lana'},'evidence-backed suggestions may assist required attributes');
result=m.mergeOptionalAttributes({schema,suggestions:{GENDER:'Mujer',MATERIAL:'lana',BRAND:'Genérica'}});
assert.deepEqual(result.values,{GENDER:'Mujer',MATERIAL:'lana'},'BRAND keeps deterministic default handling even when optional');
result=m.mergeOptionalAttributes({schema,existing:{GENDER:'',MATERIAL:'manual'},sources:{GENDER:'manual'},
  suggestions:{GENDER:'Mujer',MATERIAL:'lana'}});
assert.equal(result.values.GENDER,'','manually cleared required value stays empty');
assert.equal(result.values.MATERIAL,'manual','existing nonempty user value is retained');
result=m.mergeOptionalAttributes({schema,existing:{MATERIAL:'Anterior'},sources:{MATERIAL:'ai'},suggestions:{MATERIAL:'lana'}});
assert.equal(result.values.MATERIAL,'lana','a newer AI suggestion may replace an earlier unconfirmed AI suggestion');
''', encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_text_attribute_evidence_requires_approval_and_preserves_late_manual_edits(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'evidence-lifecycle.mjs'
    driver.write_text(r'''
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
import * as m from './channel.mjs';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source=fs.readFileSync(new URL('./channel.mjs',import.meta.url),'utf8');
const parisTarget=source.slice(source.indexOf('  function isParisTarget()'),source.indexOf('  function parisAttributeName('));
const publishedSourceGuard=source.slice(source.indexOf('  function hasCurrentCategoryPublishedSource()'),source.indexOf('  function paintPublishedContext('));
const packagingValues=source.slice(source.indexOf('  function applyPackagingAttributeValues('),source.indexOf('  function applyPackagingSelection('));
const functions=publishedSourceGuard+parisTarget+packagingValues+source.slice(source.indexOf('  const OPTIONAL_UNFILLED_ZH'),source.indexOf('  //: 一个商品级属性'))
  +source.slice(source.indexOf('  function optionalAiContext()'),source.indexOf('  //: 隐藏变体属性区'));
const state={step:2,targetAccountKey:'a',targetProductKey:'p',targetRevision:'r',heroRef:'h',category:{category_id:'c'},
  categorySchema:[{attribute_id:'MATERIAL',required:false},{attribute_id:'GENDER',required:true},{attribute_id:'COLOR',allow_variations:true},
    {attribute_id:'SIZE',allow_variations:true},{attribute_id:'MAIN_MATERIAL'}],
  attributes:{MAIN_MATERIAL:'Acrílico'},attributeSources:{MAIN_MATERIAL:'ai'},autoAttributes:new Set(),variationDims:['COLOR','SIZE'],
  variationAttributes:{'SKU-A':{SIZE:'M'}},variationAttributeSources:{'SKU-A':{SIZE:'ai'}},
  options:[],selected:[{internal_sku:'SKU-A',variant_key:'variant-a'}],optionalAi:{status:'idle',request:0,attempted:false},
  attributeEvidence:{status:'idle',request:0}};
const mk=(tag,attrs={},children=[])=>({tag,attrs:{...attrs},textContent:attrs.text||'',children:[...children],events:{},append(x){this.children.push(x);},
  addEventListener(type,fn){this.events[type]=fn;},setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];}});
const el=(tag,attrs={},children=[])=>mk(tag,attrs,children);
const button=(text,klass,fn)=>{const n=mk('button',{text,class:klass});n.events.click=fn;return n;};
let optionalBody=null, finishOptional, previewCalls=0;
const apiFetch=async(url,opts={})=>{
  if(url.includes('attribute-evidence-preview')) { previewCalls++; return {data:{mode:'text',source_revision_id:'r',evidence_preview_id:'preview-1',excluded_count:1,
    claims:[{evidence_id:'e-1',attribute_id:'MATERIAL',value:'lana',label:'材质'}]}}; }
  optionalBody=opts.body;return new Promise(resolve=>{finishOptional=resolve;});
};
const noop=()=>{};const args={state,caps:{canWrite:true},$:()=>mk('div'),apiFetch,requireObject:p=>p.data,
  paintCategoryAttributes:noop,paintVariationPanel:noop,paintSteps:noop,optionalAttributesContext:m.optionalAttributesContext,
  optionalAttributesRequest:m.optionalAttributesRequest,mergeOptionalAttributes:m.mergeOptionalAttributes,
  mergeVariantAttributes:m.mergeVariantAttributes,unappliedVariantSuggestions:m.unappliedVariantSuggestions,
  CHANNEL_API:m.CHANNEL_API,duplicateColorSkus:m.duplicateColorSkus,variationCapableAttrs:m.variationCapableAttrs,
  publishRecoveryBlocksAutomaticAi:m.publishRecoveryBlocksAutomaticAi,usesSkuAttributes:()=>true,document:{querySelectorAll:()=>[]},el,button,ATTRIBUTE_SOURCE_ZH:{},
  schedulePublishRecovery:()=>{},lockedVariantAttributeIds:m.lockedVariantAttributeIds,selectedPackaging:()=>null,
  attributeShortLabel:m.attributeShortLabel,attributeLabelText:a=>a.attribute_id,variationValueKind:m.variationValueKind,attributeAllowsCustom:m.attributeAllowsCustom,
  attributeUsesEditableText:m.attributeUsesEditableText,attributeTextMaxLength:m.attributeTextMaxLength};
const api=new Function(...Object.keys(args),functions+';return {requestOptionalAttributes,paintAttributeEvidence};')(...Object.values(args));
(async()=>{
  const automatic=api.requestOptionalAttributes({approvedEvidenceIds:['e-1']});
  const concurrentDuplicate=api.requestOptionalAttributes();
  assert.equal(await concurrentDuplicate,false,'concurrent auto trigger is suppressed while preview is pending');
  await new Promise(setImmediate);
  assert.equal(previewCalls,1,'concurrent triggers issue one evidence preview');
  assert.equal(state.attributeEvidence.mode,'text');
  assert.deepEqual(optionalBody.approved_evidence_ids,[],'automatic text assistance never approves source-description evidence');
  assert.equal(optionalBody.description,null);
  assert.equal(await api.requestOptionalAttributes(),false,'duplicate automatic trigger is suppressed');
  const preview=mk('div');api.paintAttributeEvidence(preview);
  const all=[];const visit=n=>{if(!n)return;all.push(n);for(const child of n.children||[])visit(child);};visit(preview);
  const checkbox=all.find(n=>n.tag==='input');assert.equal(checkbox.attrs.checked,false,'claims start unchecked');
  assert.match(all.map(n=>n.textContent).join(' '),/确认该属性信息准确，并同意仅用于本次辅助填写/);
  state.attributes.MATERIAL='';state.attributeSources.MATERIAL='manual';
  state.attributes.GENDER='';state.attributeSources.GENDER='manual';
  state.variationAttributes['SKU-A']={COLOR:'azul'};state.variationAttributeSources['SKU-A']={COLOR:'manual'};
  finishOptional({data:{attributes:{MATERIAL:'lana',GENDER:'Mujer'},variant_attributes:{'variant-a':{COLOR:'rojo'}}}});
  assert.equal(await automatic,true);
  assert.equal(state.attributes.GENDER,'','manual clear remains protected after automatic completion');
  state.attributes.MATERIAL='';state.attributeSources.MATERIAL='manual';
  const pending=api.requestOptionalAttributes({manual:true,approvedEvidenceIds:['e-1']});
  await new Promise(setImmediate);
  assert.deepEqual(optionalBody.approved_evidence_ids,['e-1']);
  assert.deepEqual(optionalBody.locked_attributes,['MATERIAL','GENDER']);
  assert.deepEqual(optionalBody.locked_variant_attributes,{'variant-a':['COLOR']});
  assert.equal(Object.hasOwn(optionalBody,'claims'),false);
  assert.equal(optionalBody.description,null);
  state.attributes.MATERIAL='人手填写';state.attributeSources.MATERIAL='manual';
  finishOptional({data:{attributes:{MATERIAL:'lana',GENDER:'Mujer'},variant_attributes:{'variant-a':{COLOR:'rojo'}}}});
  assert.equal(await pending,true);
  assert.equal(state.attributes.MATERIAL,'人手填写','late text suggestion preserves a value edited while awaiting response');
  assert.equal(state.attributes.GENDER,'','manual clear remains protected');
  assert.equal(state.variationAttributes['SKU-A'].COLOR,'azul','manual variant remains protected');
})();
''', encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_bound_vision_evidence_uses_selected_hero_and_p2_approval_flow(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'bound-vision.mjs'
    driver.write_text(r'''
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
import * as m from './channel.mjs';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source=fs.readFileSync(new URL('./channel.mjs',import.meta.url),'utf8');
const parisTarget=source.slice(source.indexOf('  function isParisTarget()'),source.indexOf('  function parisAttributeName('));
const publishedSourceGuard=source.slice(source.indexOf('  function hasCurrentCategoryPublishedSource()'),source.indexOf('  function paintPublishedContext('));
const packagingValues=source.slice(source.indexOf('  function applyPackagingAttributeValues('),source.indexOf('  function applyPackagingSelection('));
const functions=publishedSourceGuard+parisTarget+packagingValues+source.slice(source.indexOf('  const OPTIONAL_UNFILLED_ZH'),source.indexOf('  //: 一个商品级属性'))
  +source.slice(source.indexOf('  function optionalAiContext()'),source.indexOf('  //: 隐藏变体属性区'));
const state={step:2,targetAccount:{channel:'mercado_libre'},targetAccountKey:'account-a',targetProductKey:'product-a',targetRevision:'revision-a',heroRef:'hero-a',category:{category_id:'category-a'},
  categorySchema:[{attribute_id:'MATERIAL',required:false}],attributes:{MATERIAL:''},attributeSources:{MATERIAL:'manual'},variationDims:[],variationAttributes:{},
  variationAttributeSources:{},selected:[],options:[],optionalAi:{status:'idle',request:0,attempted:false,variantAttributes:{}},
  attributeEvidence:{status:'idle',mode:'',context:'',request:0,previewId:'',claims:[],excludedCount:0,selected:{},error:''}};
const makeNode=(tag,attrs={})=>({tag,attrs:{...attrs},textContent:attrs.text||'',children:[],events:{},append(node){this.children.push(node);},
  addEventListener(type,fn){this.events[type]=fn;}});
const el=(tag,attrs={},children=[])=>{const node=makeNode(tag,attrs);node.children=[...children];return node;};
const button=(text,klass,fn)=>{const node=makeNode('button',{text,class:klass});node.events.click=fn;return node;};
let previewPayload={mode:'bound_vision',source_revision_id:'revision-a',evidence_preview_id:'preview-a',claims:[{evidence_id:'e-a',attribute_id:'MATERIAL',value:'lana'}],
  excluded_count:0,image_count:2,visual_status:'ready',visual_reason:null,hero_version_id:'hero-a'};
let previewBody=null,optionalBody=null;
const apiFetch=async(url,options={})=>{
  if(url.includes('attribute-evidence-preview')){previewBody=options.body;return {data:previewPayload};}
  optionalBody=options.body;return {data:{attributes:{MATERIAL:'lana'}}};
};
const noop=()=>{};
const args={state,caps:{canWrite:true},$:()=>makeNode('div'),apiFetch,requireObject:p=>p.data,paintCategoryAttributes:noop,
  paintVariationPanel:noop,paintSteps:noop,optionalAttributesContext:m.optionalAttributesContext,optionalAttributesRequest:m.optionalAttributesRequest,
  mergeOptionalAttributes:m.mergeOptionalAttributes,mergeVariantAttributes:m.mergeVariantAttributes,
  unappliedVariantSuggestions:m.unappliedVariantSuggestions,CHANNEL_API:m.CHANNEL_API,duplicateColorSkus:m.duplicateColorSkus,variationCapableAttrs:m.variationCapableAttrs,
  publishRecoveryBlocksAutomaticAi:m.publishRecoveryBlocksAutomaticAi,usesSkuAttributes:()=>false,document:{querySelectorAll:()=>[]},el,button,ATTRIBUTE_SOURCE_ZH:{missing:'待补充'},
  schedulePublishRecovery:()=>{},lockedVariantAttributeIds:m.lockedVariantAttributeIds,selectedPackaging:()=>null,
  attributeShortLabel:m.attributeShortLabel,attributeLabelText:a=>a.attribute_id,variationValueKind:()=>'',attributeAllowsCustom:m.attributeAllowsCustom};
const api=new Function(...Object.keys(args),functions+';return {requestAttributeEvidencePreview,requestOptionalAttributes,paintAttributeEvidence,attributeEvidenceContext};')(...Object.values(args));
(async()=>{
  const originalContext=api.attributeEvidenceContext();
  assert.equal(await api.requestAttributeEvidencePreview(),true);
  assert.equal(previewBody.hero_version_id,'hero-a','preview is bound to the selected existing hero version');
  assert.equal(state.attributeEvidence.mode,'bound_vision');
  assert.equal(state.attributeEvidence.imageCount,2);
  const host=makeNode('section');api.paintAttributeEvidence(host);
  const all=[];const visit=n=>{all.push(n);for(const child of n.children||[])visit(child);};visit(host);
  const text=all.map(n=>n.textContent).join(' ');
  assert.match(text,/文本＋主图辅助证据预览/);
  assert.match(text,/已绑定 2 张主图/);
  assert.match(text,/来自原始描述/);
  const imageAction=all.find(n=>n.tag==='button'&&n.textContent.includes('商品资料与主图'));
  assert.ok(imageAction,'the no-text-evidence action must not claim pure text assistance');
  const optionalResult=await api.requestOptionalAttributes({manual:true,approvedEvidenceIds:['e-a','not-approved']});
  assert.equal(optionalResult,true);
  assert.equal(optionalBody.description,null,'raw description stays out of the selected-evidence request');
  assert.equal(optionalBody.evidence_preview_id,'preview-a');
  assert.deepEqual(optionalBody.approved_evidence_ids,['e-a']);
  assert.deepEqual(optionalBody.locked_attributes,['MATERIAL']);
  assert.equal(api.attributeEvidenceContext(),originalContext,'successful evidence keeps the current revision/category/hero binding');
  const heroContext=api.attributeEvidenceContext();
  state.heroRef='hero-empty';
  assert.notEqual(api.attributeEvidenceContext(),heroContext,'changing the selected hero invalidates the preview context');
  previewPayload={mode:'bound_vision',source_revision_id:'revision-a',evidence_preview_id:'preview-empty',claims:[],excluded_count:0,
    image_count:0,visual_status:'text_only',visual_reason:'no_visual_candidates',hero_version_id:'hero-empty'};
  assert.equal(await api.requestAttributeEvidencePreview(),true);
  assert.equal(previewBody.hero_version_id,'hero-empty');
  const fallback=makeNode('section');api.paintAttributeEvidence(fallback);
  const fallbackText=[];const walk=n=>{fallbackText.push(n.textContent);for(const child of n.children||[])walk(child);};walk(fallback);
  assert.ok(fallbackText.some(value=>value.includes('当前属性已有资料依据，或无需图片识别；本次使用商品资料辅助')));
  assert.ok(!fallbackText.some(value=>value.includes('没有可用的绑定主图')),'no_visual_candidates must not be mislabeled as missing images');
  assert.ok(fallbackText.includes('不选原始描述短证据，仅用商品资料'));
  state.heroRef='hero-missing';previewPayload={...previewPayload,evidence_preview_id:'preview-missing',visual_reason:'hero_binding_missing',hero_version_id:'hero-missing'};
  assert.equal(await api.requestAttributeEvidencePreview(),true);
  const missingHost=makeNode('section');api.paintAttributeEvidence(missingHost);
  const missingText=[];const walkMissing=n=>{missingText.push(n.textContent);for(const child of n.children||[])walkMissing(child);};walkMissing(missingHost);
  assert.ok(missingText.some(value=>value.includes('主图绑定信息不完整，本次使用商品资料辅助')));
  assert.ok(!fallbackText.some(value=>value.includes('仅用商品资料与主图')));
  const changed=api.attributeEvidenceContext();state.targetRevision='revision-b';assert.notEqual(api.attributeEvidenceContext(),changed);
  state.targetRevision='revision-a';state.category={category_id:'category-b'};assert.notEqual(api.attributeEvidenceContext(),changed);
})();
''', encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_member_selection_navigation_and_price_rows(tmp_path):
    """默认勾选、全取消、返回重选均走页面实际同步与导航函数。"""
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    fixed_bundle_helper = source[source.index('  function isFixedBundle()'):source.index('  function componentDescription(')]
    paris_measurement_helper = _extract_js_function(source, 'applyParisMeasurementDescription', 'parisMeasurementsReady')
    paris_target_helper = _extract_js_function(source, 'isParisTarget', 'parisAttributeName')
    functions = paris_target_helper + paris_measurement_helper + _extract_js_function(source, 'isListingCopyBusy', 'isAttributeAnalysisBusy') + source[source.index('  function gotoStep('):source.index('  function currentStepIssue()')]
    functions += source[source.index('  function syncSelectionsFromContent()'):source.index('  function defaultPriceFor(')]
    functions += source[source.index('  function sizeSelectionKey()'):source.index('  window.addEventListener("pagehide"')]
    functions = fixed_bundle_helper + functions
    driver = tmp_path / 'members.cjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
const assert=require('node:assert/strict');
const state={step:2,confirmed:false,targetAccount:{channel:'mercado_libre'},publishContextReady:false,listingCopy:{status:'idle'},selected:[],options:[{internal_sku:'SKU-A',variant_key:'a'},{internal_sku:'SKU-B',variant_key:'b'}],categorySchema:[]};
const nodes={};
const $=id=>nodes[id] ||= {value:'',checked:false,textContent:'',addEventListener(t,f){this[t]=f;}};
let checked=['SKU-A','SKU-B'], rows=[];
const document={listeners:new Map(),addEventListener(type,fn){this.listeners.set(type,fn);},querySelectorAll:()=>checked.map(value=>({value})),querySelector:()=>({scrollIntoView(){}})};
const currentStepIssue=()=>state.step===2 && !state.selected.length ? '请选择成员' : '';
const syncStep3Rows=()=>{rows=state.selected.map(m=>({...m}));};
const defaultPriceFor=()=> '100'; const caps={canWrite:true}; const saveSelectedChannelPrices=async()=>true;
const noop=()=>{};
let staleListingInvalidations=0;
const invalidateStaleListingCopy=()=>{staleListingInvalidations++;if(state.listingCopy.context){state.listingCopy.status='idle';state.listingCopy.suggestion=null;}};
const setNotice=noop,reconcileVariationState=noop,updateModeLockUI=noop,invalidateOptionalAi=noop,suspendOptionalAi=noop;
let recoverySchedules=0;const schedulePublishRecovery=()=>{recoverySchedules++;};
let autoRecommendationChecks=0,parisAutoRecommendations=0;
const maybeAutoRecommendParisCategory=()=>{autoRecommendationChecks++;if(state.targetAccount.channel==='paris')parisAutoRecommendations++;};
let listingCopyAutoChecks=0;const maybeAutoGenerateListingCopy=()=>{listingCopyAutoChecks++;assert.equal(state.publishContextReady,false);return false;};
let pricingPaints=0;const paintParisPricingOptions=()=>{pricingPaints++;};
const paintStep4=noop,ensureContentPainted=noop,requestOptionalAttributes=noop,paintSteps=noop,applyVariantAiSuggestions=noop;
''' + functions + r'''
bindStepNav();
assert.deepEqual([...document.listeners.keys()].sort(),['change','input']);
(async()=>{
await $('wizard-next').click();
assert.equal(state.step,3,'默认全选必须直接通过');
assert.deepEqual(rows.map(m=>m.internal_sku),checked,'进入第三步必须呈现选中的成员');
state.selected[0].price='250';
$('wizard-prev').click();
checked=[];await $('wizard-next').click();
assert.equal(state.step,2,'全取消必须阻止前进');
assert.deepEqual(state.selected,[]);
checked=['SKU-B'];await $('wizard-next').click();
assert.equal(state.step,3);assert.deepEqual(rows.map(m=>m.internal_sku),['SKU-B']);
state.selected[0].price='350';state.selected[0].qty='2';
$('wizard-prev').click();await $('wizard-next').click();
assert.equal(rows[0].price,'350');assert.equal(rows[0].qty,'2');
assert.ok(staleListingInvalidations>=4,'member selection changes invalidate any stale copy context');
assert.ok(pricingPaints>0,'step navigation refreshes the price table');
assert.ok(recoverySchedules>0,'step navigation persists the current plan snapshot');
assert.ok(autoRecommendationChecks>0&&parisAutoRecommendations===0,'Mercado Libre navigation does not trigger Paris category discovery');
assert.ok(listingCopyAutoChecks>0,'incomplete publish context does not start listing-copy generation');
})();
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_save_draft_refreshes_media_without_upload(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    readiness = source[source.index('  function parisMeasurementsReady()'):source.index('  function parisAttributeName(')]
    function = readiness + source[source.index('  async function runSaveDraft()'):source.index('  //: 显式渠道图片准备')]
    driver = tmp_path / 'save.cjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
const assert=require('node:assert/strict');
const state={inFlight:false,planId:'p',targetAccount:{channel:'mercado_libre'}};let reads=0,paint=0,saved=0,fail=false;
const recoveryPreview={status:'idle',data:null,error:'',reviewedContentKey:'',savedReviewKey:'',loading:false,sourceChanged:false};
const noop=()=>{};
const setControlsBusy=noop,setNotice=noop,clearAlert=noop,liveStatus=noop,clearLiveStatus=noop;
const alertNode={},live={},history={replaceState:noop},isOpaqueToken=()=>true,planStatusZh=()=> '草稿';
const alertError=()=>{throw Error('保存成功不应报告保存失败');};
const ensureDraft=async()=>{saved++;return {plan_id:'p',status:'draft'};};
const fetchPlanViewOnce=async()=>{reads++;if(fail)throw Error('unavailable');state.mediaPrep={overall_ready:false};};
const paintMediaPrep=()=>{paint++;},paintWriteControls=noop,paintChecks=noop;
''' + function + r'''
(async()=>{
await runSaveDraft();assert.equal(reads,1);assert.equal(paint,1);assert.equal(saved,1);
fail=true;await runSaveDraft();assert.equal(saved,2);assert.equal(reads,2);
assert.equal(state.inFlight,false);assert.equal(state.mediaPrep,null);
})();
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_variation_cell_color_custom_datalist_and_manual_clear(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    editable_text = source[source.index('export function attributeUsesEditableText('):source.index('export function attributeTextMaxLength(')].replace('export ', '', 1)
    max_length = source[source.index('export function attributeTextMaxLength('):source.index('/** 将官方 Schema 的必填语义统一', source.index('export function attributeTextMaxLength('))].replace('export ', '', 1)
    function = editable_text + max_length + _extract_js_function(source, 'isParisTarget', 'parisAttributeName') + source[source.index('  function variationCellFor('):source.index('  //: 变体维度勾选切换')]
    driver = tmp_path / 'variation-cell.cjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
const assert=require('node:assert/strict');
const state={variationAttributes:{SKU:{COLOR:''}},variationAttributeSources:{SKU:{}},optionalAi:{unfilledVariant:{}}};
const el=(tag,attrs,children=[])=>({tag,attrs:attrs||{},value:attrs&&attrs.value||'',children:[...(Array.isArray(children)?children:[])],events:{},append(...xs){this.children.push(...xs)},addEventListener(k,f){this.events[k]=f;},setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];}});
    const variationValueKind=()=> 'official'; const attributeShortLabel=id=>id;
    const attributeAllowsCustom=attr=>attr && (typeof attr.allow_custom_value==='boolean' ? attr.allow_custom_value : (attr.allow_custom===true || attr.customizable===true || attr.attribute_id==='COLOR'));
    const duplicateColorSkus=()=>new Set(); const document={querySelectorAll:()=>[]};
const OPTIONAL_UNFILLED_ZH={};
''' + function + r'''
const holder=variationCellFor({internal_sku:'SKU',variant_key:'red'},'COLOR',{attribute_id:'COLOR',domain:['rojo'],allow_custom:true});
const input=holder.children[0]; assert.equal(input.attrs.list,'variant-domain-SKU-COLOR');
assert.equal(holder.children[1].tag,'datalist');assert.equal(holder.children[1].children[0].value,'rojo');
input.value='rojo - regalos';input.events.input();assert.equal(state.variationAttributes.SKU.COLOR,'rojo - regalos');assert.equal(state.variationAttributeSources.SKU.COLOR,'manual');
input.value='';input.events.input();assert.equal(state.variationAttributes.SKU,undefined);assert.equal(state.variationAttributeSources.SKU.COLOR,'manual');
const strictHolder=variationCellFor({internal_sku:'STRICT',variant_key:'strict'},'COLOR',{attribute_id:'COLOR',domain:['rojo'],allow_custom_value:false});
assert.equal(strictHolder.children[0].tag,'select');
strictHolder.children[0].value='rojo';strictHolder.children[0].events.input();
assert.equal(state.variationAttributes.STRICT.COLOR,'rojo');
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_reconcile_schema_keeps_custom_color_and_clears_invalid_size(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    function = source[source.index('export function variationCapableAttrs'):source.index('/** 属性取值方式')].replace('export ', '') + source[source.index('  function reconcileVariationToSchema('):source.index('  // ----- 第 3 步')]
    driver = tmp_path / 'variation-schema.cjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
const assert=require('node:assert/strict');
const attributeAllowsCustom=attr=>attr && (attr.allow_custom===true || attr.customizable===true || attr.attribute_id==='COLOR');
const state={variationDims:['COLOR','SIZE'],categorySchema:[{attribute_id:'COLOR',allow_variations:true,domain:['rojo'],allow_custom:true},{attribute_id:'SIZE',allow_variations:true,domain:['M'],allow_custom_value:false}],variationAttributes:{SKU:{COLOR:'rojo - regalos',SIZE:'XL'}}};
''' + function + r'''
const cleared=reconcileVariationToSchema();
assert.equal(state.variationAttributes.SKU.COLOR,'rojo - regalos');
assert.equal(state.variationAttributes.SKU.SIZE,undefined);
assert.deepEqual(cleared,['SIZE']);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_explicit_channel_price_save_uses_inputs_and_stops_on_failure(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    start = source.index('  async function saveSelectedChannelPrices()')
    notice_function = _extract_js_function(source, 'setNotice', 'isListingCopyBusy')
    function = source[source.index('  function isFixedBundle()'):source.index('  function componentDescription(')] + notice_function
    function += source[start:source.index('  function updateUnitsCell(', start)]
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'prices.mjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
import assert from 'node:assert/strict';
import {priceSetBody,CHANNEL_API,parsePositiveInt} from './channel.mjs';
const noticeNode={textContent:'',hidden:true,className:''};
const state={inFlight:false,targetAccountKey:'account',priceSaveErrors:{},selected:[
 {internal_sku:'SKU-A',price:'9990'},{internal_sku:'SKU-B',price:'10000'}]};
    const caps={canWrite:true},status={textContent:''},$=()=>status;
    const document={listeners:new Map(),addEventListener(type,fn){this.listeners.set(type,fn);},getElementById:()=>null};
const setControlsBusy=()=>{};
let calls=[],fail=false;const renderedRows=[];
const syncStep3Rows=()=>{renderedRows.splice(0,renderedRows.length,...state.selected.map(member=>({...member,error:state.priceSaveErrors[member.internal_sku]||null})));};
const apiFetch=async(url,options)=>{calls.push({url,...options});if(fail&&calls.length===2)throw Error('failure');};
''' + function + r'''
assert.equal(calls.length,0);
await saveSelectedChannelPrices();
assert.equal(calls.length,2);assert.deepEqual(calls.map(c=>c.body.amount),[9990,10000]);
assert(calls.every(c=>c.url===CHANNEL_API.setPrice() && c.method==='POST'));
assert.match(status.textContent,/已保存 2/);
calls=[];state.selected[1].price='invalid';await saveSelectedChannelPrices();assert.equal(calls.length,0);assert.equal(renderedRows[1].error.invalid,true);
state.selected[1].price='10000';state.selected.push({internal_sku:'SKU-C',price:'12000'});
    fail=true;await saveSelectedChannelPrices();assert.equal(calls.length,2);assert.match(status.textContent,/已保存 1/);assert.match(status.textContent,/SKU-B/);assert.match(status.textContent,/未自动重试/);
assert.equal(renderedRows[1].error.invalid,false,'the failed SKU remains visible as a retryable saved-price error');
assert.equal(state.inFlight,false);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_color_uniqueness_real_controls_and_default_dimensions(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'unique.mjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
import * as m from './channel.mjs';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source=fs.readFileSync(new URL('./channel.mjs',import.meta.url),'utf8');
const selected=[{internal_sku:'A',variant_key:'a'},{internal_sku:'B',variant_key:'b'},{internal_sku:'C',variant_key:'c'}];
const schema=[{attribute_id:'COLOR',allow_variations:true,domain:['Rojo'],allow_custom:true},{attribute_id:'SIZE',allow_variations:true,domain:['M','L'],allow_custom_value:false}];
const multiSize=m.duplicateColorSkus({A:{COLOR:'Rojo',SIZE:'M'},B:{COLOR:'rojo',SIZE:'L'},C:{COLOR:'ROJO',SIZE:'M'}},selected);
assert.deepEqual([...multiSize].sort(),['A','C']);
assert.deepEqual([...m.duplicateColorSkus({A:{COLOR:'Rojo',SIZE:'M'},B:{COLOR:'rojo',SIZE:'L'}},selected.slice(0,2))],[],
  'same color remains valid when selected sizes differ');
let merged=m.mergeVariantAttributes({schema,dims:['COLOR','SIZE'],selected:selected.slice(0,2),
  suggestions:{a:{COLOR:' Rojo '},b:{COLOR:'rojo'}}});
assert.equal(merged.values.A.COLOR,'Rojo','a sourced color remains available while size is missing');
assert.equal(merged.values.B.COLOR,'rojo','duplicate detection never discards a sourced color');
assert.equal(merged.unfilled.a.COLOR,'duplicate_color');
assert.equal(merged.unfilled.b.COLOR,'duplicate_color');
merged=m.mergeVariantAttributes({schema,dims:['COLOR','SIZE'],selected:selected.slice(0,2),
  existing:{A:{SIZE:'M'},B:{SIZE:'L'}},suggestions:{a:{COLOR:'Rojo'},b:{COLOR:'rojo'}}});
assert.equal(merged.values.A.COLOR,'Rojo');assert.equal(merged.values.B.COLOR,'rojo');
assert.deepEqual(merged.unfilled,{},'same color with distinct filled sizes is not a duplicate');
const strictSchema=[{attribute_id:'COLOR',allow_variations:true,domain:['Rojo'],allow_custom_value:false}];
const strict=m.mergeVariantAttributes({schema:strictSchema,dims:['COLOR'],selected:selected.slice(0,2),suggestions:{a:{COLOR:'Rojo'},b:{COLOR:'azul'}}});
assert.equal(strict.values.A.COLOR,'Rojo');assert.equal(strict.values.B.COLOR,undefined);
merged=m.mergeVariantAttributes({schema,dims:['COLOR'],selected:selected.slice(0,2),existing:{A:{COLOR:'Rojo'}},sources:{A:{COLOR:'manual'}},suggestions:{b:{COLOR:'rojo'}}});
assert.equal(merged.values.A.COLOR,'Rojo');assert.equal(merged.values.B.COLOR,'rojo');
assert.equal(merged.unfilled.b.COLOR,'duplicate_color','manual colors stay unchanged and duplicate validation remains visible');
const cells=[];
function nodeFor(tag){const n={nodeType:1,tag,attrs:{},children:[],events:{},className:'',value:'',
setAttribute(k,v){this.attrs[k]=v},removeAttribute(k){delete this.attrs[k]},append(...xs){this.children.push(...xs)},
addEventListener(k,f){this.events[k]=f}}; if(tag==='input')Object.defineProperty(n,'list',{get(){return null}});return n;}
const document={createElement:nodeFor,createTextNode:v=>({nodeType:3,textContent:v}),querySelectorAll:sel=>sel==='[data-variation-cell]'?cells: selected.map(m=>({value:m.internal_sku,checked:true}))};
const el=new Function('document',source.slice(source.indexOf('function el('),source.indexOf('function clearNode('))+';return el')(document);
const state={selected:selected.slice(0,2),options:selected.slice(0,2),categorySchema:schema,attributes:{},variationDims:['COLOR'],variationAttributes:{A:{COLOR:'Rojo'},B:{COLOR:' rojo '}},variationAttributeSources:{},optionalAi:{unfilledVariant:{}},modeValue:'one_listing_with_variations'};
const parisTarget=source.slice(source.indexOf('  function isParisTarget()'),source.indexOf('  function parisAttributeName('));
const fn=parisTarget+source.slice(source.indexOf('  function variationCellFor('),source.indexOf('  //: 变体维度勾选切换'));
const attributeAllowsCustom=attr=>attr && (attr.allow_custom===true || attr.customizable===true || attr.attribute_id==='COLOR');
const cellFor=new Function('state','el','document','duplicateColorSkus','variationValueKind','attributeShortLabel','OPTIONAL_UNFILLED_ZH','attributeAllowsCustom','attributeUsesEditableText','attributeTextMaxLength',fn+';return variationCellFor')(state,el,document,m.duplicateColorSkus,m.variationValueKind,x=>x,{},attributeAllowsCustom,m.attributeUsesEditableText,m.attributeTextMaxLength);
for(const member of state.selected)cells.push(cellFor(member,'COLOR',{...schema[0],allow_custom:true}));
assert.equal(cells[0].children[0].attrs.list,'variant-domain-A-COLOR');
for(const cell of cells){assert.equal(cell.className,'variation-cell-error');assert.equal(cell.children[0].attrs['aria-invalid'],'true');assert.match(cell.children.at(-1).textContent,/已填写的变体规格组合重复/);}
const issuesFn=parisTarget+source.slice(source.indexOf('  function variationAttributeIssues('),source.indexOf('  //: 结构归一'));
const issues=new Function('state','duplicateColorSkus','const usesSkuAttributes=()=>state.modeValue==="one_listing_with_variations";'+issuesFn+';return variationAttributeIssues')(state,m.duplicateColorSkus);
assert.match(issues().join(' '),/已填写的变体规格组合重复/);
cells[1].children[0].value='Rojo - regalos';cells[1].children[0].events.input();
assert.deepEqual(issues(),[]);for(const cell of cells){assert.equal(cell.className,'');assert.equal(cell.children[0].attrs['aria-invalid'],undefined);assert.equal(cell.children.at(-1).hidden,true);}
// Execute actual schema loading: new plans default all dimensions; saved plans retain choice.
Object.assign(state,{targetAccountKey:'account',category:null,categorySchema:[],loadedCategoryId:'',attributes:{},attributeSources:{},autoAttributes:new Set(),step:1,planView:null,publishContextReady:false});
const noop=()=>{};const host={append:noop};
const selectionHelpers=source.slice(source.indexOf('  function transferSelectedProductAttributesToVariants('),source.indexOf('  function resetAttributeState('));
const body=selectionHelpers+parisTarget+source.slice(source.indexOf('  async function selectCategory('),source.indexOf('  function applySuggestion('));
let categoryRequest=0;
const categorySchemaLoads=new Map();
let listingCopyInvalidations=0;const listingCopy={status:'idle',context:'',suggestion:null};Object.assign(state,{listingCopy});
const invalidateStaleListingCopy=()=>{listingCopyInvalidations++;if(listingCopy.context){listingCopy.status='idle';listingCopy.suggestion=null;}};
let categoryControlSyncs=0;
let listingCopyAutoChecks=0;const maybeAutoGenerateListingCopy=()=>{listingCopyAutoChecks++;assert.equal(state.publishContextReady,false);return false;};
const args={state,usesSkuAttributes:()=>state.modeValue==='one_listing_with_variations',$:()=>host,invalidateOptionalAi:noop,paintCategoryAttributes:noop,paintPackagingSelector:noop,updateModeLockUI:noop,hideVariationPanel:noop,clearNode:noop,el,apiFetch:async()=>({data:{attributes:schema}}),requireObject:p=>p.data,requireCategorySchema:p=>p.data,categoryRequest,categorySchemaLoads,autoFillAttributesFromProduct:noop,reconcileVariationToSchema:()=>[],requestOptionalAttributes:noop,setNotice:noop,schedulePublishRecovery:()=>{},maybeAutoGenerateListingCopy,invalidateStaleListingCopy,syncCategorySearchControls:()=>{categoryControlSyncs++;},defaultVariationDimsForSchema:m.defaultVariationDimsForSchema,variationCapableAttrs:m.variationCapableAttrs,mergeSharedAttributeToVariants:m.mergeSharedAttributeToVariants,isFixedBundle:()=>false,isUserProduct:()=>false,alertError:(_node,error)=>{throw Error(error?.message||String(error))},alertNode:{},defaultPriceFor:()=> '100',document,attributeAllowsCustom,publishRecoveryContextChanged:m.publishRecoveryContextChanged};
const choose=new Function(...Object.keys(args),body+';return selectCategory')(...Object.values(args));
await choose({category_id:'c'});assert.deepEqual(state.variationDims,['COLOR','SIZE']);assert.equal(state.selected.length,2);assert.ok(listingCopyInvalidations>0);assert.ok(categoryControlSyncs>0);assert.ok(listingCopyAutoChecks>0);
state.planView={};state.variationDims=['COLOR'];state.loadedCategoryId='';await choose({category_id:'c'});assert.deepEqual(state.variationDims,['COLOR']);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_size_alias_matching_preserves_rows_and_reports_ambiguity(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    size_js = Path(__file__).parents[1] / 'src/commerce_ops/web/static/js/size_variant_editor.js'
    (tmp_path / 'size_variant_editor.js').write_bytes(size_js.read_bytes())
    driver = tmp_path / 'size-alias.mjs'
    driver.write_text(r'''
import assert from 'node:assert/strict';
import {canonicalSizeKey, duplicateColorSkus, matchSizeGridRows} from './channel.mjs';
import {canonicalSizeKey as sharedCanonicalSizeKey} from './size_variant_editor.js';
for (const value of ['one_size','onesize','one size','unica','única','talla unica','talla única']) assert.equal(canonicalSizeKey(value),'one_size');
for (const value of ['one_size','onesize','one size','unica','única','talla unica','talla única','未知']) assert.equal(canonicalSizeKey(value),sharedCanonicalSizeKey(value));
assert.equal(canonicalSizeKey(null),'');
const selected=[{internal_sku:'SKU-A'},{internal_sku:'SKU-B'},{internal_sku:'SKU-C'}];
const options=[
  {internal_sku:'SKU-A',dimensions:{size:'one_size'}},
  {internal_sku:'SKU-B',dimensions:{size:'M'}},
  {internal_sku:'SKU-C',dimensions:{size:'M'}},
];
const attrs={'SKU-A':{},'SKU-B':{SIZE_GRID_ROW_ID:'grid:9',SIZE:'M'},'SKU-C':{}};
const sources={};
const unique={rows:[{size:'Única',row_id:'grid:1'},{size:'M',row_id:'grid:2'}]};
let result=matchSizeGridRows({grid:unique,selected,options,variationAttributes:attrs,variationAttributeSources:sources});
assert.equal(result.matched,2);assert.equal(result.ambiguous,0);assert.equal(result.assigned,2);assert.equal(result.total,3);assert.equal(result.unmatched,1);assert.equal(result.invalidExisting,1);
assert.deepEqual(attrs['SKU-A'],{SIZE:'Única',SIZE_GRID_ROW_ID:'grid:1'});
assert.deepEqual(attrs['SKU-B'],{SIZE_GRID_ROW_ID:'grid:9',SIZE:'M'});
assert.deepEqual(attrs['SKU-C'],{SIZE:'M',SIZE_GRID_ROW_ID:'grid:2'});
const restored={'SKU-B':{SIZE_GRID_ROW_ID:'grid:2'}};
result=matchSizeGridRows({grid:unique,selected:[selected[1]],options,variationAttributes:restored,variationAttributeSources:{}});
assert.equal(result.matched,0);assert.equal(result.ambiguous,0);assert.equal(result.assigned,1);assert.equal(result.invalidExisting,0);
assert.deepEqual(restored['SKU-B'],{SIZE_GRID_ROW_ID:'grid:2',SIZE:'M'});
const ambiguous={rows:[{size:'one_size',row_id:'grid:1'},{size:'Única',row_id:'grid:2'}]};
const pending={'SKU-A':{}};
result=matchSizeGridRows({grid:ambiguous,selected:[selected[0]],options,variationAttributes:pending,variationAttributeSources:{}});
assert.equal(result.matched,0);assert.equal(result.ambiguous,1);assert.equal(result.assigned,0);assert.equal(result.unmatched,1);
assert.deepEqual(pending,{'SKU-A':{}});
const duplicate=duplicateColorSkus({A:{COLOR:'Rojo',SIZE:'one_size'},B:{COLOR:'rojo',SIZE:'Única'}},[{internal_sku:'A'},{internal_sku:'B'}]);
assert.deepEqual([...duplicate].sort(),['A','B']);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_size_grid_matching_uses_internal_and_channel_values_without_overwriting_existing_rows(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'size-grid-match-regression.mjs'
    driver.write_text(r'''
import assert from 'node:assert/strict';
import {matchSizeGridRows, sizeGridMatchStatusText} from './channel.mjs';
const grid={rows:[
  {row_id:'grid:1',size:'12',filtrable_size:'XS'},
  {row_id:'grid:2',size:'13',filtrable_size:'S'},
  {row_id:'grid:3',size:'12',filtrable_size:'XS-alt'},
  {row_id:'grid:4',size:'M',filtrable_size:'M'},
]};
const options=[
  {internal_sku:'SKU-12',dimensions:{size:'12'}},
  {internal_sku:'SKU-conflict',dimensions:{size:'12'}},
  {internal_sku:'SKU-ambiguous',dimensions:{size:'12'}},
  {internal_sku:'SKU-manual',dimensions:{size:'12'}},
  {internal_sku:'SKU-stale',dimensions:{size:'12'}},
  {internal_sku:'SKU-missing',dimensions:{size:'99'}},
  {internal_sku:'SKU-unknown-channel',dimensions:{size:'13'}},
];
const attrs={
  'SKU-12':{SIZE:'XS'},
  'SKU-conflict':{SIZE:'S'},
  'SKU-ambiguous':{SIZE:'12'},
  'SKU-manual':{SIZE_GRID_ROW_ID:'grid:1',SIZE:'12'},
  'SKU-stale':{SIZE_GRID_ROW_ID:'old:9',SIZE:'12'},
  'SKU-missing':{},
  'SKU-unknown-channel':{SIZE:'not-a-grid-size'},
};
const sources={};
const result=matchSizeGridRows({grid,selected:options,options,variationAttributes:attrs,variationAttributeSources:sources});
assert.equal(result.total,7);
assert.equal(result.assigned,2);
assert.equal(result.matched,1);
assert.equal(result.ambiguous,1);
assert.equal(result.conflicts,1);
assert.equal(result.invalidExisting,1);
assert.equal(result.unmatched,5);
assert.equal(attrs['SKU-12'].SIZE_GRID_ROW_ID,'grid:1');
assert.equal(attrs['SKU-12'].SIZE,'12');
assert.equal(attrs['SKU-manual'].SIZE_GRID_ROW_ID,'grid:1');
assert.equal(attrs['SKU-manual'].SIZE,'12');
assert.equal(attrs['SKU-stale'].SIZE_GRID_ROW_ID,'old:9');
assert.equal(attrs['SKU-stale'].SIZE,'12');
assert.equal(attrs['SKU-unknown-channel'].SIZE_GRID_ROW_ID,undefined);
assert.equal(attrs['SKU-unknown-channel'].SIZE,'not-a-grid-size');
assert.equal(result.reasons['SKU-conflict'].code,'conflict');
assert.equal(result.reasons['SKU-ambiguous'].code,'ambiguous');
assert.equal(result.reasons['SKU-stale'].code,'invalid_existing');
assert.equal(result.reasons['SKU-missing'].code,'unmatched');
assert.match(sizeGridMatchStatusText(result),/^已关联2\/7个SKU，剩余5个需要选择/);

const allAssigned={
  'A':{SIZE_GRID_ROW_ID:'grid:1',SIZE:'12'}, 'B':{SIZE_GRID_ROW_ID:'grid:2',SIZE:'13'},
  'C':{SIZE_GRID_ROW_ID:'grid:3',SIZE:'12'}, 'D':{SIZE_GRID_ROW_ID:'grid:4',SIZE:'M'},
  'E':{SIZE:'S'}, 'F':{SIZE:'M'},
};
const all=matchSizeGridRows({grid,selected:['A','B','C','D','E','F'].map(internal_sku=>({internal_sku})),options:[
  {internal_sku:'A',dimensions:{size:'12'}},{internal_sku:'B',dimensions:{size:'13'}},
  {internal_sku:'C',dimensions:{size:'12'}},{internal_sku:'D',dimensions:{size:'M'}},
  {internal_sku:'E',dimensions:{size:'13'}},{internal_sku:'F',dimensions:{size:'M'}},
],variationAttributes:allAssigned,variationAttributeSources:{}});
assert.equal(all.assigned,6);assert.equal(all.total,6);assert.equal(all.unmatched,0);
assert.equal(sizeGridMatchStatusText(all),'已关联6/6个SKU。');
const mismatched={A:{SIZE_GRID_ROW_ID:'grid:1',SIZE:'XS'}};
const warning=matchSizeGridRows({grid,selected:[{internal_sku:'A'}],variationAttributes:mismatched});
assert.equal(warning.invalidExisting,1);assert.equal(warning.assigned,0);
assert.equal(mismatched.A.SIZE,'XS');assert.equal(mismatched.A.SIZE_GRID_ROW_ID,'grid:1');
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_read_only_attributes_excluded_from_prefill_and_saved_draft(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'read-only.mjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
import * as m from './channel.mjs';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const schema=[{attribute_id:'CATALOG_TITLE',read_only:true},{attribute_id:'LOCKED_COLOR',read_only:true,allow_variations:true},
 {attribute_id:'MATERIAL',read_only:false},{attribute_id:'COLOR',allow_variations:true}];
assert.deepEqual(m.variationCapableAttrs(schema).map(a=>a.attribute_id),['COLOR']);
assert.deepEqual(m.mergeOptionalAttributes({schema,suggestions:{CATALOG_TITLE:'old',MATERIAL:'Lana'}}).values,{MATERIAL:'Lana'});
const prior={CATALOG_TITLE:'old',MATERIAL:'Lana',SELLER_SKU:'retained'};
assert.deepEqual(m.writableChannelAttributes(prior,schema),{MATERIAL:'Lana',SELLER_SKU:'retained'});
assert.equal(prior.CATALOG_TITLE,'old');
const source=fs.readFileSync(new URL('./channel.mjs',import.meta.url),'utf8');
const helper=source.slice(source.indexOf('  function isFixedBundle()'),source.indexOf('  function componentDescription('));
const parisTarget=source.slice(source.indexOf('  function isParisTarget()'),source.indexOf('  function parisAttributeName('));
const fn=helper+parisTarget+source.slice(source.indexOf('  function collectDraftInput('),source.indexOf('  function paintStep4('));
const state={categorySchema:schema,selected:[],modeValue:'one_listing_with_variations',variationAttributes:{SKU:{LOCKED_COLOR:'old',COLOR:'Rojo'}},category:{category_id:'c'}};
const collect=new Function('state','syncSelectionsFromContent','syncStep3Rows','$','modelAttributesForDraft','writableChannelAttributes','writableVariationAttributes','nonEmptyVariationAttributes',fn+';return collectDraftInput')(state,()=>{},()=>{},()=>({value:'text'}),()=>prior,m.writableChannelAttributes,m.writableVariationAttributes,m.nonEmptyVariationAttributes);
const draft=collect();assert.equal(draft.content.attributes.CATALOG_TITLE,undefined);
assert.deepEqual(draft.content.variation_attributes,{SKU:{COLOR:'Rojo'}});
assert.equal(draft.content.attributes.MATERIAL,'Lana');
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_step_three_waits_for_price_save_and_stops_on_failure(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'price-next.mjs'
    source = JS.read_text()
    fixed_bundle_helper = source[source.index('  function isFixedBundle()'):source.index('  function componentDescription(')]
    notice = _extract_js_function(source, 'setNotice', 'isListingCopyBusy')
    nav = notice + _extract_js_function(source, 'isListingCopyBusy', 'isAttributeAnalysisBusy') + source[source.index('  function bindStepNav('):source.index('  function currentStepIssue(')]
    save = source[source.index('  async function saveSelectedChannelPrices('):source.index('  function updateUnitsCell(')]
    nav = fixed_bundle_helper + nav
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
import assert from 'node:assert/strict';
import {priceSetBody,CHANNEL_API} from './channel.mjs';
const noticeNode={textContent:'',hidden:true,className:''};
const state={step:3,inFlight:false,listingCopy:{status:'idle'},targetAccountKey:'account',priceSaveErrors:{},selected:[{internal_sku:'A',price:'9990'},{internal_sku:'B',price:'9990'}]};
    const caps={canWrite:true};const nodes={};const $=id=>nodes[id] ||= {textContent:'',addEventListener(k,f){this[k]=f}};
    const document={listeners:new Map(),addEventListener(type,fn){this.listeners.set(type,fn);},getElementById:()=>null};
const setControlsBusy=()=>{},syncSelectionsFromContent=()=>{},currentStepIssue=()=>'';
const renderedRows=[];const syncStep3Rows=()=>{renderedRows.splice(0,renderedRows.length,...state.selected.map(member=>({...member,error:state.priceSaveErrors[member.internal_sku]||null})));};
const gotoStep=step=>{state.step=step};let calls=0,release,fail=false;
const apiFetch=async()=>{calls++;if(fail)throw Error('failure');if(calls===1)await new Promise(r=>release=r);};
''' + nav + save + r'''
bindStepNav();const running=$('wizard-next').click();
assert.equal(state.step,3);assert.equal(state.inFlight,true);assert.match(noticeNode.textContent,/正在保存渠道售价/);
await $('wizard-next').click();assert.equal(calls,1);
release();await running;assert.equal(calls,2);assert.equal(state.step,4);
state.step=3;fail=true;await $('wizard-next').click();assert.equal(state.step,3);assert.match(noticeNode.textContent,/保存失败/);assert.equal(state.inFlight,false);
assert.equal(renderedRows[0].error.invalid,false,'a partial save failure remains attached to the displayed SKU row');
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_attribute_analysis_locks_form_and_restores_it_after_loading(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    template = JS.parents[1].parent / 'templates/listing_plan.html'
    markup = template.read_text()
    assert 'id="plan-step-2-content"' in markup
    assert 'id="attribute-analysis-overlay" class="attribute-analysis-overlay" role="status"' in markup
    assert 'class="attribute-analysis-spinner" aria-hidden="true"' in markup
    functions = source[
        source.index('  function isAttributeAnalysisBusy()'):
        source.index('  function paintSteps()')
    ]
    driver = tmp_path / 'attribute-analysis-lock.mjs'
    driver.write_text(r'''
import assert from 'node:assert/strict';
const state={attributeAnalysisBusy:false,optionalAi:{status:'idle'},attributeEvidence:{status:'idle'},schemaLoadingFor:''};
const pane={attrs:{},setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];}};
const content={inert:false};const overlay={hidden:true};const status={textContent:''};
const nodes={'plan-step-2':pane,'plan-step-2-content':content,'attribute-analysis-overlay':overlay,'attribute-analysis-status':status};
const $=id=>nodes[id];
''' + functions + r'''
const ui={isAttributeAnalysisBusy,syncAttributeAnalysisBusy};
state.attributeEvidence.status='loading';ui.syncAttributeAnalysisBusy();
assert.equal(ui.isAttributeAnalysisBusy(),true);assert.equal(content.inert,true);assert.equal(overlay.hidden,false);
assert.equal(pane.attrs['aria-busy'],'true');assert.match(status.textContent,/准备属性证据预览/);
state.attributeEvidence.status='ready';state.attributeAnalysisBusy=true;ui.syncAttributeAnalysisBusy();
assert.equal(content.inert,true,'the bridge lock must prevent a gap between preview and model analysis');
state.attributeAnalysisBusy=false;state.optionalAi.status='loading';ui.syncAttributeAnalysisBusy();
assert.equal(content.inert,true);assert.equal(overlay.hidden,false);assert.match(status.textContent,/AI 正在分析/);
state.optionalAi.status='error';ui.syncAttributeAnalysisBusy();
assert.equal(content.inert,false);assert.equal(overlay.hidden,true);assert.equal(pane.attrs['aria-busy'],undefined);
state.schemaLoadingFor='category-a';ui.syncAttributeAnalysisBusy();assert.equal(content.inert,true);
state.schemaLoadingFor='';ui.syncAttributeAnalysisBusy();assert.equal(content.inert,false);
''', encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_fixed_category_audience_is_visible_without_inference(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    function = source[
        source.index('  function fixedCategoryAudienceNotice('):
        source.index('  //: 商品级属性区')
    ]
    driver = tmp_path / 'fixed-category-audience.mjs'
    driver.write_text(r'''
import assert from 'node:assert/strict';
''' + function + r'''
const notice=fixedCategoryAudienceNotice([
  {attribute_id:'GENDER',read_only:true,domain:['Bebés']},
  {attribute_id:'AGE_GROUP',read_only:true,domain:['Bebés']},
  {attribute_id:'COLOR',read_only:true,domain:['Rojo']},
  {attribute_id:'GENDER',read_only:false,domain:['Mujer']},
]);
assert.equal(notice,'该类目固定适用人群：Bebés。若与商品不符，请重新选择类目；AI 不能修改此项。');
assert.equal(fixedCategoryAudienceNotice([{attribute_id:'GENDER',read_only:true,domain:['Mujer','Hombre']}]),'');
assert.equal(fixedCategoryAudienceNotice([]),'');
''', encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_selected_equivalent_skus_require_explicit_choice(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'equivalent-choice.mjs'
    driver.write_text(r'''
import assert from 'node:assert/strict';
import {selectedEquivalentSizeGroups, chooseEquivalentSku, linkUnassignedToSingleSizeGridRow, matchSizeGridRows} from './channel.mjs';
const options = [
  {internal_sku:'SKU-A', style_key:'style-1', dimensions:{color:'Negro',size:'Única'}},
  {internal_sku:'SKU-B', style_key:'style-1', dimensions:{color:' negro ',size:'talla unica'}},
  {internal_sku:'SKU-C', style_key:'style-1', dimensions:{color:'Negro',size:'M'}},
  {internal_sku:'SKU-D', style_key:'style-2', dimensions:{color:'Negro',size:'Única'}},
];
const selected = options.map(({internal_sku}) => ({internal_sku}));
const groups = selectedEquivalentSizeGroups(options, selected);
assert.equal(groups.length, 1);
assert.deepEqual(groups[0].map(item => item.internal_sku), ['SKU-A','SKU-B']);
assert.equal(groups[0][0].size, 'Única');
const narrowed = chooseEquivalentSku(selected, groups[0], 'SKU-B');
assert.deepEqual(narrowed.map(item => item.internal_sku), ['SKU-B','SKU-C','SKU-D']);
assert.deepEqual(chooseEquivalentSku(selected, groups[0], 'SKU-X').map(item => item.internal_sku), selected.map(item => item.internal_sku));
const attrs={}; const sources={};
const unknownAttrs={};
const unknown=matchSizeGridRows({grid:{rows:[{row_id:'grid:1',size:'Única'}]},selected:[{internal_sku:'SKU-A'}],
  options:[{internal_sku:'SKU-A',dimensions:{size:'talla especial'}}],variationAttributes:unknownAttrs,variationAttributeSources:{}});
assert.equal(unknown.matched,0);assert.equal(unknown.ambiguous,0);assert.equal(unknown.assigned,0);assert.equal(unknown.unmatched,1);assert.deepEqual(unknownAttrs,{});
const linked=linkUnassignedToSingleSizeGridRow({grid:{rows:[{row_id:'grid:1',size:'Única'}]},selected,variationAttributes:attrs,variationAttributeSources:sources});
assert.equal(linked.linked,4);
assert.equal(attrs['SKU-A'].SIZE_GRID_ROW_ID,'grid:1');
assert.equal(attrs['SKU-A'].SIZE,'Única');
attrs['SKU-B']={SIZE_GRID_ROW_ID:'grid:old',SIZE:'legacy'};
const preserved=linkUnassignedToSingleSizeGridRow({grid:{rows:[{row_id:'grid:1',size:'Única'}]},selected:[{internal_sku:'SKU-B'}],variationAttributes:attrs,variationAttributeSources:sources});
assert.equal(preserved.linked,0);assert.equal(attrs['SKU-B'].SIZE_GRID_ROW_ID,'grid:old');assert.equal(attrs['SKU-B'].SIZE,'legacy');
const mapped={A:{SIZE:'Única'},B:{SIZE:'one_size'}};
const mappedGroups=selectedEquivalentSizeGroups([
  {internal_sku:'A',style_key:'style-1',dimensions:{color:'Negro',size:'talla especial'}},
  {internal_sku:'B',style_key:'style-1',dimensions:{color:'Negro',size:'otra especial'}},
],[{internal_sku:'A'},{internal_sku:'B'}],mapped);
assert.equal(mappedGroups.length,1);assert.deepEqual(mappedGroups[0].map(item=>item.size),['talla especial','otra especial']);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_restore_explicit_grid_loads_and_refreshes_saved_row(tmp_path):
    """恢复只保存 row ID 时也必须异步读表并从确切行回填 SIZE。"""
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'restore-grid.mjs'
    driver.write_text(r'''
import assert from 'node:assert/strict';
import {matchSizeGridRows} from './channel.mjs';
import fs from 'node:fs';
const source=fs.readFileSync(new URL('./channel.mjs',import.meta.url),'utf8');
const parisTarget=source.slice(source.indexOf('  function isParisTarget()'),source.indexOf('  function parisAttributeName('));
const restore=parisTarget+source.slice(source.indexOf('  function restoreSizeSelection('),source.indexOf('  window.addEventListener("pagehide"'));
const gridFns=source.slice(source.indexOf('  function sizeGridContext('),source.indexOf('  function renderSizeGridBlock('));
const state={planId:'',targetAccountKey:'account',targetProductKey:'product',category:{category_id:'cat'},attributes:{SIZE_GRID_ID:'grid-1'},attributeSources:{},targetRevision:'',heroRef:'',selected:[],options:[{internal_sku:'SKU-1',variant_id:'v1'}],variationAttributes:{},variationAttributeSources:{},sizeGrids:{context:'',status:'idle',grids:[],required:false,error:''}};
let memberSelectionInitialized=false, sizeGridRequest=0, requests=0, painted=0;
const saved={revision_id:'rev',hero_version_id:'hero',selected:[{internal_sku:'SKU-1',variant_id:'v1'}],size_grid_id:'grid-1',category:{category_id:'cat',name:'服装'},gender:'female',variation_attributes:{'SKU-1':{SIZE_GRID_ROW_ID:'grid-1:1'}}};
const sessionStorage={getItem:()=>JSON.stringify(saved),setItem(){},removeItem(){}};
const sizeSelectionKey=()=> 'size-selection';
const $=()=>({}); const paintCategoryAttributes=()=>{painted++};
const apiFetch=async url=>{requests++;assert.match(url,/grid_id=grid-1/);return {data:{required:true,grids:[{grid_id:'grid-1',name:'official',rows:[{row_id:'grid-1:1',size:'Única'}]}]}}};
const requireObject=x=>x.data; const isOpaqueToken=x=>typeof x==='string'&&x.length>0;
const sizeGridRowIssue=()=>''; const rememberSizeSelection=()=>{}; globalThis.paintMembersTable=()=>{};
const run=new Function('state','sessionStorage','sizeSelectionKey','isOpaqueToken','sizeGridRowIssue','rememberSizeSelection','matchSizeGridRows','sizeGridRequest','$','paintCategoryAttributes','apiFetch','requireObject',restore+gridFns+';return {restoreSizeSelection,restoreExplicitSizeGrid};');
const {restoreSizeSelection,restoreExplicitSizeGrid}=run(state,sessionStorage,sizeSelectionKey,isOpaqueToken,sizeGridRowIssue,rememberSizeSelection,matchSizeGridRows,sizeGridRequest,$,paintCategoryAttributes,apiFetch,requireObject);
assert.equal(restoreSizeSelection({revision_id:'rev'}),true);
assert.deepEqual(state.variationAttributes['SKU-1'],{SIZE_GRID_ROW_ID:'grid-1:1'});
await restoreExplicitSizeGrid();
assert.equal(requests,1); assert.equal(painted>0,true);
assert.deepEqual(state.variationAttributes['SKU-1'],{SIZE_GRID_ROW_ID:'grid-1:1',SIZE:'Única'});
assert.equal(state.sizeGrids.status,'success');
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_member_change_repaints_equivalent_choice_without_losing_focus(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    handler_start = source.rindex('  document.addEventListener("change"')
    handler = _extract_js_function(source, 'isParisTarget', 'parisAttributeName') + source[handler_start:source.index('  document.addEventListener("click"', handler_start)]
    driver = tmp_path / 'member-choice-lifecycle.cjs'
    driver.write_text(r'''
const assert=require('node:assert/strict');
const state={categorySchema:[{attribute_id:'COLOR'}]};
let listener, syncs=0, paints=0, variationPaints=0, focuses=0;
const document={addEventListener:(kind,fn)=>{if(kind==='change')listener=fn;},
  querySelectorAll:()=>[{value:'SKU-B',focus(){focuses++;}}]};
const paintMembersTable=()=>{paints++;};
const syncSelectionsFromContent=()=>{syncs++;};
const paintVariationPanel=()=>{variationPaints++;};
const onModeSelected=()=>{},invalidateOptionalAi=()=>{},requestOptionalAttributes=()=>{};
const $=()=>({checked:false,value:''});
''' + handler + r'''
const target={value:'SKU-B',classList:{contains(name){return name==='member-check';}}};
listener({target});
assert.equal(syncs,1);assert.equal(paints,1);assert.equal(focuses,1);assert.equal(variationPaints,1);
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_grid_restore_only_clears_resolved_size_notice(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    fn = source[source.index('  function clearResolvedSchemaSizeNotice('):source.index('  function renderSizeGridBlock(')]
    driver = tmp_path / 'size-notice.cjs'
    driver.write_text(r'''const assert=require('node:assert/strict');
const state={attributes:{SIZE_GRID_ID:'g'},selected:[{internal_sku:'A'}],variationAttributes:{A:{SIZE_GRID_ROW_ID:'g:1',SIZE:'Única'}}};
const noticeNode={textContent:''};const selectedSizeGrid=()=>({rows:[{row_id:'g:1',size:'Única'}]});
const setNotice=value=>{noticeNode.textContent=value;};
''' + fn + r'''
const message=keys=>`官方属性 Schema 已更新：${keys} 不再适用的每 SKU 变体值已清除（不自动代填），请重新填写。`;
noticeNode.textContent=message('COLOR、SIZE');clearResolvedSchemaSizeNotice();assert.equal(noticeNode.textContent,message('COLOR、SIZE'));
noticeNode.textContent=message('SIZE');state.variationAttributes.A.SIZE='';clearResolvedSchemaSizeNotice();assert.equal(noticeNode.textContent,message('SIZE'));
state.variationAttributes.A.SIZE='Única';clearResolvedSchemaSizeNotice();assert.equal(noticeNode.textContent,'');
''')
    result=subprocess.run([node,str(driver)],capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stderr


def test_optional_attribute_catalog_failure_preserves_input(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    _write_importable_channel(tmp_path)
    driver = tmp_path / 'driver.mjs'
    driver.write_text(r'''
// Dependencies outside the extracted page-function snippets.
globalThis.publishRecoveryBlocksAutomaticAi=()=>false;globalThis.isParisTarget=()=>false;globalThis.hasCurrentCategoryPublishedSource=()=>false;globalThis.schedulePublishRecovery=()=>{};globalThis.updateModeLockUI=()=>{};globalThis.isUserProduct=()=>false;globalThis.syncAttributeAnalysisBusy=()=>{};globalThis.isAttributeAnalysisBusy=()=>false;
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
  category:{category_id:'c'},categorySchema:[],attributes:{},attributeSources:{},variationDims:[],variationAttributes:[],selected:[],options:[],
  optionalAi:{status:'idle',request:0,attempted:false},attributeEvidence:{status:'idle',request:0},autoAttributes:new Set()};
let calls=0, resolve, reject, nextDisabled=false;
const summary={textContent:''};
const nodeStub={value:'descripción',append(){},querySelector:()=>summary};
const el=(tag,attrs)=>({value:attrs.value||'',textContent:attrs.text||'',attrs:{...attrs},events:{},
  setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];},
  closest:()=>({classList:{remove(){}}}),addEventListener(k,fn){this.events[k]=fn;}});
const apiFetch = async (url) => {
  if (url.includes('/categories/')) return {data:{attributes:schema}};
  if (url.includes('attribute-evidence-preview')) return {data:{mode:'vision',source_revision_id:'r'}};
  calls++;
  return new Promise((yes,no)=>{resolve=yes;reject=no;});
};
const noop=()=>{};
const args = {state,usesSkuAttributes:()=>state.modeValue==='one_listing_with_variations',caps:{canWrite:true},$:()=>nodeStub,apiFetch,requireObject:p=>p.data,
      paintCategoryAttributes:noop,paintVariationPanel:noop,paintSteps:()=>{nextDisabled=state.step===2&&state.optionalAi.status==='loading';},
  optionalAttributesContext:m.optionalAttributesContext,optionalAttributesRequest:m.optionalAttributesRequest,
  mergeOptionalAttributes:m.mergeOptionalAttributes,mergeVariantAttributes:m.mergeVariantAttributes,
  unappliedVariantSuggestions:m.unappliedVariantSuggestions,CHANNEL_API:m.CHANNEL_API,
  duplicateColorSkus:m.duplicateColorSkus, variationCapableAttrs:m.variationCapableAttrs,
  updateModeLockUI:noop,hideVariationPanel:noop,clearNode:noop,el,document:{querySelectorAll:()=>[]},
      attributeShortLabel:m.attributeShortLabel,attributeLabelText:a=>a.attribute_id,variationValueKind:()=>'',attributeSourceText:id=>
        state.attributeSources[id]==='ai'?m.aiAttributeReviewLabel(state.optionalAi.reviewRequiredAttributes?.includes(id)):'来源：人工修改',
      attributeSemantic:()=>'',
      aiAttributeReviewLabel:m.aiAttributeReviewLabel,attributeAllowsCustom:m.attributeAllowsCustom,attributeRequirement:m.attributeRequirement,fillText:noop,
      autoFillAttributesFromProduct:noop,reconcileVariationToSchema:()=>[],setNotice:noop,
  alertError:()=>{throw Error('unexpected schema failure');},alertNode:nodeStub};
const {requestOptionalAttributes:request,invalidateOptionalAi:invalidate,selectCategory:choose,productInputFor} =
  new Function(...Object.keys(args), functions+renderer+select+';return {requestOptionalAttributes,invalidateOptionalAi,selectCategory,productInputFor};')(...Object.values(args));
assert.equal(await request(),false); assert.equal(state.optionalAi.attempted,false);
state.categorySchema=schema;
const first=request();
await new Promise(setImmediate);
assert.equal(calls,1); assert.equal(state.optionalAi.status,'loading'); assert.equal(nextDisabled,true);
assert.equal(await request({manual:true}),false); assert.equal(calls,1);
reject({reason:'channel_unavailable'});await first;
assert.equal(state.optionalAi.status,'error');
assert.equal(nextDisabled,false);
assert.match(state.optionalAi.error,/渠道官方属性暂时读取失败/);
assert.equal(calls,1);
const retry=request({manual:true});await new Promise(setImmediate);
reject(new ReferenceError('missingHelper is not defined'));await retry;
assert.match(state.optionalAi.error,/请求服务/);
assert.match(state.optionalAi.error,/missingHelper is not defined/);
const next=request({manual:true});await new Promise(setImmediate);
reject(new Error('private response text'));await next;
assert.match(state.optionalAi.error,/request_failed/);
assert.doesNotMatch(state.optionalAi.error,/private response text/);
for (const [reason, expected] of [['csrf_refreshed', /安全令牌已更新/], ['csrf_refresh_failed', /安全令牌更新失败/], ['http_502', /HTTP 502/], ['http_503', /HTTP 503/], ['http_504', /HTTP 504/], ['network_error', /未能连接/]]) {
  const attempt=request({manual:true});await new Promise(setImmediate);
  reject({reason});await attempt;
  assert.match(state.optionalAi.error,expected);
  assert.doesNotMatch(state.optionalAi.error,/request_failed/);
}
''', encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_optional_attribute_task_submit_poll_and_network_recovery(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    identity_start = source.index('  function optionalAttributeTaskIdentity()')
    identity_end = source.index('  function setRecoveryStatus(', identity_start)
    task_start = source.index('  function optionalAttributeTaskContext(')
    task_end = source.index('  function paintAttributeEvidence(', task_start)
    identity = source[identity_start:identity_end]
    task_helpers = source[task_start:task_end]
    driver = tmp_path / 'optional-attribute-task.mjs'
    driver.write_text(r'''
import assert from 'node:assert/strict';
const storageRows=new Map();
const sessionStorage={get length(){return storageRows.size;},key(i){return [...storageRows.keys()][i]||null;},
  getItem(k){return storageRows.get(k)||null;},setItem(k,v){storageRows.set(k,String(v));},removeItem(k){storageRows.delete(k);}};
const state={step:2,targetAccountKey:'account-a',targetProductKey:'product-a',targetRevision:'revision-a',heroRef:'hero-a',
  category:{category_id:'category-a'},parisClassification:null,categorySchema:[{attribute_id:'MATERIAL'}],attributes:{MATERIAL:''},
  attributeSources:{},selected:[],variationAttributes:{},variationAttributeSources:{},attributeEvidence:{selected:{},previewId:'',claims:[]},
  optionalAi:{status:'idle',request:0,attempted:false},attributeAnalysisBusy:false};
let postedBody=null,getCalls=0,assertPersistedBeforePost=false;
const apiFetch=async(url,options={})=>{
  if(url==='/tasks'){
    const saved=[...storageRows.values()].map(JSON.parse)[0];
    assert.ok(saved,'request must be stored before POST');
    assert.equal(saved.request_key,options.body.request_key);
    assert.deepEqual(Object.fromEntries(Object.entries(options.body).filter(([key])=>key!=='request_key')),postedBody);
    assertPersistedBeforePost=true;
    return {data:{task_id:'task-a',status:'pending',source_revision_id:'revision-a',deadline_at:new Date(Date.now()+10000).toISOString()}};
  }
  getCalls++;
  return {data:{task_id:'task-a',status:'succeeded',source_revision_id:'revision-a',hero_version_id:'hero-a',result:{attributes:{MATERIAL:'lana'},ai_run:{run_id:'run-a'}}}};
};
const apiFetchFail=async()=>{getCalls++;throw Object.assign(new Error('无法连接服务，请检查网络后重试'),{reason:'network_error'});};
const apiFetchForbidden=async()=>{getCalls++;throw Object.assign(new Error('当前账号无权执行此操作。'),{code:'forbidden',reason:'http_403'});};
const noop=()=>{};let recoverySchedules=0;globalThis.schedulePublishRecovery=(immediate)=>{if(immediate)recoverySchedules++;};
const channelApi={optionalAttributeTasks:()=>'/tasks',optionalAttributeTask:(id,account)=>`/tasks/${id}?account=${account}`};
const requireObject=p=>p.data;const isOpaqueToken=value=>typeof value==='string'&&value.length>0;
const optionalAiContext=()=> 'account-a|product-a|revision-a|category-a|hero-a';
const attributeEvidenceContext=()=> 'account-a|product-a|revision-a|category-a|hero-a';
const isParisTarget=()=>false;const lockedVariantAttributeIds=()=>({});
const element=()=>({});const $=()=>element();
let recoveryActor='actor-a';let optionalAttributePollTimer=null;
const OPTIONAL_ATTRIBUTE_TASK_STORAGE_PREFIX='commerce-ops:optional-attribute-task:v1:';
const taskCode=__TASK_CODE__;
const {optionalAttributeTaskContext,optionalAttributeTaskContextMatches,findOptionalAttributeTask,saveOptionalAttributeTask,resumeOptionalAttributeTask,readOptionalAttributeTasks}=new Function(
  'state','recoveryActor','isParisTarget','sessionStorage','lockedVariantAttributeIds','optionalAiContext','attributeEvidenceContext',
  'syncAttributeAnalysisBusy','paintCategoryAttributes','paintSteps','$','apiFetch','CHANNEL_API','requireObject','isOpaqueToken','caps',
  `let optionalAttributePollTimer=null;let optionalAttributePollResolve=null;const OPTIONAL_ATTRIBUTE_TASK_STORAGE_PREFIX='commerce-ops:optional-attribute-task:v1:';${taskCode};return {optionalAttributeTaskContext,optionalAttributeTaskContextMatches,findOptionalAttributeTask,saveOptionalAttributeTask,resumeOptionalAttributeTask,readOptionalAttributeTasks};`
)(state,recoveryActor,isParisTarget,sessionStorage,lockedVariantAttributeIds,optionalAiContext,attributeEvidenceContext,
  noop,noop,noop,$,apiFetch,channelApi,requireObject,isOpaqueToken,{canWrite:true});
(async()=>{
  const requestBody={channel_account_key:'account-a',product_key:'product-a',source_revision_id:'revision-a',category_id:'category-a',
    hero_version_id:'hero-a',description:null};
  postedBody=requestBody;
  const context=optionalAttributeTaskContext(requestBody);
  const task={request_key:'request-key-a',request_body:requestBody,context,status:'submitting',task_id:''};
  task.key=saveOptionalAttributeTask(task);
  const result=await resumeOptionalAttributeTask(task);
  assert.equal(assertPersistedBeforePost,true);
  assert.equal(recoverySchedules,1,'accepted task schedules recovery persistence');
  assert.equal(result.ai_run.run_id,'run-a','single task result retains tracking metadata');
  assert.equal(getCalls,1);
  assert.equal(readOptionalAttributeTasks()[0].status,'succeeded');
  const stored=readOptionalAttributeTasks()[0];
  assert.equal(findOptionalAttributeTask().task_id,'task-a','reload lookup finds the task only for the current identity');
  state.targetProductKey='other-product';assert.equal(findOptionalAttributeTask(),null);state.targetProductKey='product-a';
  assert.deepEqual(stored.request_body,requestBody);
  assert.equal(Object.hasOwn(stored.context,'description'),false);
  assert.equal(Object.hasOwn(stored.context,'media'),false);
  state.attributes.MATERIAL='人工修改';state.attributeSources.MATERIAL='manual';
  assert.equal(optionalAttributeTaskContextMatches(stored.context,optionalAttributeTaskContext(requestBody)),false,
    'changed manual values cannot reuse an old task result');
  state.attributes.MATERIAL='';state.attributeSources.MATERIAL='';

  const failedTask={...stored,task_id:'task-a',status:'pending'};
  const secondState={...state,optionalAi:{status:'idle',request:0,attempted:false},attributeAnalysisBusy:false};
  const failing=new Function('state','recoveryActor','isParisTarget','sessionStorage','lockedVariantAttributeIds','optionalAiContext',
    'attributeEvidenceContext','syncAttributeAnalysisBusy','paintCategoryAttributes','paintSteps','$','apiFetch','CHANNEL_API',
    'requireObject','isOpaqueToken','caps',`let optionalAttributePollTimer=null;let optionalAttributePollResolve=null;const OPTIONAL_ATTRIBUTE_TASK_STORAGE_PREFIX='commerce-ops:optional-attribute-task:v1:';${taskCode};return resumeOptionalAttributeTask;`)
    (secondState,recoveryActor,isParisTarget,sessionStorage,lockedVariantAttributeIds,optionalAiContext,attributeEvidenceContext,
      noop,noop,noop,$,apiFetchFail,channelApi,requireObject,isOpaqueToken,{canWrite:true});
  getCalls=0;
  assert.equal(await failing(failedTask),false);
  assert.equal(getCalls,1,'connection failure stops polling immediately');
  assert.equal(secondState.optionalAi.status,'pending');
  assert.match(secondState.optionalAi.error,/已保留/);
  assert.equal(readOptionalAttributeTasks().find(item=>item.request_key==='request-key-a').status,'pending');
      const noIdTask={...failedTask,task_id:'',status:'pending'};
      const postRecovery=async(url,options={})=>{
        assert.equal(url,'/tasks');assert.equal(options.body.request_key,'request-key-a');
        getCalls++;throw Object.assign(new Error('无法连接服务，请检查网络后重试'),{reason:'network_error'});
      };
      const recoverWithoutId=new Function('state','recoveryActor','isParisTarget','sessionStorage','lockedVariantAttributeIds','optionalAiContext',
        'attributeEvidenceContext','syncAttributeAnalysisBusy','paintCategoryAttributes','paintSteps','$','apiFetch','CHANNEL_API',
        'requireObject','isOpaqueToken','caps',`let optionalAttributePollTimer=null;let optionalAttributePollResolve=null;const OPTIONAL_ATTRIBUTE_TASK_STORAGE_PREFIX='commerce-ops:optional-attribute-task:v1:';${taskCode};return resumeOptionalAttributeTask;`)
        (secondState,recoveryActor,isParisTarget,sessionStorage,lockedVariantAttributeIds,optionalAiContext,attributeEvidenceContext,
          noop,noop,noop,$,postRecovery,channelApi,requireObject,isOpaqueToken,{canWrite:true});
      getCalls=0;assert.equal(await recoverWithoutId(noIdTask),false);
      assert.equal(getCalls,1,'missing task ID recovery makes exactly one same-key POST');
      assert.equal(readOptionalAttributeTasks().find(item=>item.request_key==='request-key-a').status,'pending');
  const securityState={...secondState,optionalAi:{status:'idle',request:0,attempted:false},attributeAnalysisBusy:false};
  const securityCheck=new Function('state','recoveryActor','isParisTarget','sessionStorage','lockedVariantAttributeIds','optionalAiContext',
    'attributeEvidenceContext','syncAttributeAnalysisBusy','paintCategoryAttributes','paintSteps','$','apiFetch','CHANNEL_API',
    'requireObject','isOpaqueToken','caps',`let optionalAttributePollTimer=null;let optionalAttributePollResolve=null;const OPTIONAL_ATTRIBUTE_TASK_STORAGE_PREFIX='commerce-ops:optional-attribute-task:v1:';${taskCode};return resumeOptionalAttributeTask;`)
    (securityState,recoveryActor,isParisTarget,sessionStorage,lockedVariantAttributeIds,optionalAiContext,attributeEvidenceContext,
      noop,noop,noop,$,apiFetchForbidden,channelApi,requireObject,isOpaqueToken,{canWrite:true});
  getCalls=0;assert.equal(await securityCheck(failedTask),false);
  assert.equal(getCalls,1,'authorization failure stops polling without an automatic retry');
  assert.match(securityState.optionalAi.error,/当前账号无权执行此操作/);
})();
''', encoding='utf-8')
    driver.write_text(driver.read_text(encoding='utf-8').replace('__TASK_CODE__', json.dumps(identity + task_helpers)), encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_step_navigation_persists_recovery_checkpoint_before_async_analysis(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    schedule = source[source.index('  function schedulePublishRecovery('):source.index('  function clearPublishRecovery(')]
    navigation = source[source.index('  function gotoStep('):source.index('  function bindStepNav(')]
    driver = tmp_path / 'publish-recovery-checkpoint.cjs'
    driver.write_text(r'''
const assert=require('node:assert/strict');
const state={step:1,recoveryApplying:false,categorySchema:[{attribute_id:'MATERIAL'}]};
let recoveryTimer=null, recoveryCleared=false, recoveryStaleBlocked=false;
let persistedStep=null;const calls=[];
const persistPublishRecovery=()=>{persistedStep=state.step;calls.push('persist');};
const setTimeout=(fn)=>{calls.push('debounce');return 1;};const clearTimeout=()=>{};
const isAttributeAnalysisBusy=()=>false,isListingCopyBusy=()=>false;
const syncStep3Rows=()=>{},paintParisPricingOptions=()=>{},paintStep4=()=>{};
const ensureContentPainted=()=>{};
const startOptionalAttributeAnalysis=()=>{calls.push('analysis');};
const paintSteps=()=>{},maybeAutoRecommendParisCategory=()=>{},maybeAutoGenerateListingCopy=()=>{};
const document={querySelector:()=>({scrollIntoView(){}})};
''' + schedule + navigation + r'''
gotoStep(2);
assert.equal(persistedStep,2,'step 2 is stored synchronously on navigation');
assert.deepEqual(calls,['persist','analysis'],'checkpoint is written before asynchronous analysis starts');
''')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_local_recovery_preserves_selected_skus_before_category_schema_load(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    recovery_version = re.search(r'const PUBLISH_RECOVERY_VERSION = (\d+);', source).group(1)
    start = source.index('  async function restorePublishRecovery() {')
    end = source.index('\n  async function restorePublishRecoverySettled()', start)
    driver = tmp_path / 'publish-recovery-selected-skus.cjs'
    recovered_start = source.index('export function recoveredVariantValueIds(')
    recovered_end = source.index('\nexport function ', recovered_start + 1)
    recovered_ids = source[recovered_start:recovered_end].replace('export ', '', 1)
    driver.write_text(r'''
const assert=require('node:assert/strict');
const checkboxA={value:'SKU-A',checked:true},checkboxB={value:'SKU-B',checked:true};
const controls={'plan-title-input':{value:''},'plan-description-input':{value:''},
  'plan-mode-variations':{checked:false},'plan-mode-per-sku':{checked:false},'category-attributes':{}};
const $=id=>controls[id];
const schema=[{attribute_id:'BRAND',hierarchy:'ITEM',allow_variations:false},
  {attribute_id:'COLOR',hierarchy:'CHILD_PK',allow_variations:false},
  {attribute_id:'SIZE',hierarchy:'CHILD_DEPENDENT',allow_variations:false},
  {attribute_id:'MATERIAL',hierarchy:null,allow_variations:false}];
const saved={version:__RECOVERY_VERSION__,accountKey:'account-a',productKey:'product-a',revisionId:'revision-a',
  packagingId:'',packagingVersion:null,selected:[{internal_sku:'SKU-B',price:'120',qty:'1'}],
  modeValue:'one_listing_with_variations',heroRef:'',category:{category_id:'category-a',name:'A'},
  parisClassification:null,parisDescriptionAttributeId:'',parisPricing:{selectedStorePriceIds:[],storePriceId:'',priceTypeId:'',
    siteSelectionInitialized:false,samePrice:true,priceOverrides:{}},reviewRequiredAttributes:[],
  reviewRequiredVariantAttributes:{'SKU-B':['COLOR','SIZE']},categoryAttributes:{BRAND:'Marca'},attributeSources:{},
  variationAttributes:{'SKU-B':{COLOR:'Rojo',SIZE:'M'}},
  variationAttributeSources:{'SKU-B':{COLOR:'manual',SIZE:'manual'}},variationDims:['BRAND','COLOR','SIZE'],
  title:'saved title',description:'saved description',
  modelCleared:false,listingCopySuggestion:null,step:2};
const state={mode:'new',planView:null,planId:'',confirmed:false,productLoaded:true,accountCheckReady:true,
  targetAccountKey:'account-a',targetProductKey:'product-a',targetRevision:'revision-a',packagings:[],
  options:[{internal_sku:'SKU-A'},{internal_sku:'SKU-B'}],selected:[],packagingId:null,packagingVersion:null,
  optionalAi:{reviewRequiredAttributes:[],reviewRequiredVariantAttributes:{}},category:null,categorySchema:[],
  loadedCategoryId:'',modeValue:'one_listing_with_variations',heroRef:'',heroes:[],variationAttributes:{},
  variationAttributeSources:{},variationDims:[],attributes:{},attributeSources:{},listingCopy:{suggestion:null},
  parisPricing:{status:'success',stores:[],priceTypes:[],storePriceId:'',priceTypeId:'',selectedStorePriceIds:[],
    siteSelectionInitialized:false,samePrice:true,priceOverrides:{}},localRecoveryRestored:false,recoveryApplying:false,step:1};
const document={querySelectorAll:selector=>selector==='.member-check'?[checkboxA,checkboxB]:[]};
let paintedStep=null;
const selectCategory=async category=>{
  const checked=new Set(document.querySelectorAll('.member-check').filter(input=>input.checked).map(input=>input.value));
  state.selected=state.options.filter(option=>checked.has(option.internal_sku));
  state.category=category;state.categorySchema=schema;state.loadedCategoryId=category.category_id;
};
const isUserProduct=()=>true;
const variationCapableAttrs=(attrs,userProduct)=>attrs.filter(attr=>attr&&attr.read_only!==true&&(userProduct
  ? ['CHILD_PK','CHILD_DEPENDENT','ITEM'].includes(attr.hierarchy)||(!attr.hierarchy&&attr.allow_variations===true)
  : attr.allow_variations===true));
const recoveryActor='actor-a',preselectProduct='product-a';
let recoveryAttemptedFor='',recoveryStorageKey='',recoveryPointerKey='';
const recoveryCleared=false,recoveryStaleBlocked=false;
const caps={canWrite:true};
const PUBLISH_RECOVERY_VERSION=__RECOVERY_VERSION__;
const recoveryTargetKey='pointer';
const publishRecoveryTargetKey=()=>recoveryTargetKey;
const publishRecoveryStorageKey=()=> 'snapshot';
const readRecoveryTarget=()=>({version:__RECOVERY_VERSION__,accountKey:'account-a',packagingId:'',revisionId:'revision-a'});
const localStorage={getItem:key=>key==='snapshot'?JSON.stringify(saved):null};
const sanitizePublishRecoverySnapshot=value=>value;
const recoveryToken=value=>value||'';
const isOpaqueToken=value=>typeof value==='string'&&value.length>0;
const isParisTarget=()=>false,isFixedBundle=()=>false;
const applyPackagingSelection=()=>{},ensureContentPainted=()=>{};
const paintContent=()=>{},paintCategoryAttributes=()=>{},paintParisPricingOptions=()=>{};
const setRecoveryStatus=()=>{},listingCopyContextKey=()=>'',listingCopyContextBody=()=>({});
const gotoStep=step=>{state.step=step;paintedStep=step;};
const code=__RESTORE__;
const restore=new Function('state','caps','recoveryActor','preselectProduct','recoveryAttemptedFor',
  'recoveryStorageKey','recoveryPointerKey','recoveryCleared','recoveryStaleBlocked','recoveryTargetKey',
  'PUBLISH_RECOVERY_VERSION','publishRecoveryTargetKey','publishRecoveryStorageKey','readRecoveryTarget','localStorage',
  'sanitizePublishRecoverySnapshot','recoveryToken','isOpaqueToken','isParisTarget','isFixedBundle',
  'applyPackagingSelection','ensureContentPainted','paintContent','paintCategoryAttributes',
  'paintParisPricingOptions','setRecoveryStatus','listingCopyContextKey','listingCopyContextBody',
  'selectCategory','gotoStep','$','document','variationCapableAttrs','isUserProduct',`let memberSelectionInitialized=false;${code};return restorePublishRecovery;`)
  (state,caps,recoveryActor,preselectProduct,recoveryAttemptedFor,recoveryStorageKey,recoveryPointerKey,
   recoveryCleared,recoveryStaleBlocked,recoveryTargetKey,PUBLISH_RECOVERY_VERSION,publishRecoveryTargetKey,publishRecoveryStorageKey,
   readRecoveryTarget,localStorage,sanitizePublishRecoverySnapshot,recoveryToken,isOpaqueToken,isParisTarget,
   isFixedBundle,applyPackagingSelection,ensureContentPainted,paintContent,paintCategoryAttributes,
   paintParisPricingOptions,setRecoveryStatus,listingCopyContextKey,listingCopyContextBody,selectCategory,
   gotoStep,$,document,variationCapableAttrs,isUserProduct);
(async()=>{
  assert.equal(await restore(),true);
  assert.deepEqual(state.selected.map(item=>item.internal_sku),['SKU-B'],
    'category schema loading must not replace the saved subset with stale initial checkboxes');
  assert.deepEqual(state.variationDims,['BRAND','COLOR','SIZE'],
    'User Product dimensions are restored by hierarchy even when allow_variations is false');
  assert.deepEqual(state.variationAttributes['SKU-B'],{COLOR:'Rojo',SIZE:'M'},
    'per-SKU values survive when the official hierarchy permits these dimensions');
  assert.deepEqual(state.optionalAi.reviewRequiredVariantAttributes,{'SKU-B':['COLOR','SIZE']});
  assert.equal(paintedStep,2,'the saved step is restored after required category context loads');
})();
'''.replace('__RECOVERY_VERSION__', recovery_version).replace('__RESTORE__', json.dumps(recovered_ids + source[start:end])), encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_duplicate_category_selection_waits_for_inflight_schema_load(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = JS.read_text()
    start = source.index('  async function selectCategory(')
    end = source.index('\n  function applySuggestion(', start)
    driver = tmp_path / 'category-schema-load-race.cjs'
    driver.write_text(r'''
const assert=require('node:assert/strict');
const categorySchemaLoads=new Map();let apiCalls=0,resolveApi;
const state={sizeGuidanceInFlight:false,categorySearchBusy:false,categoryRecommendationBusy:false,
  categorySearchTermSuggestionBusy:false,categoryRecommendationId:'',category:null,planView:null,
  targetAccountKey:'account-a',sizeGrids:{},variationAttributeCache:null,variationSelectionInitialized:false,
  categorySchema:[],loadedCategoryId:'',schemaLoadingFor:'',variationDims:[],variationAttributes:{},
  options:[{internal_sku:'SKU-A',variant_key:'variant-a',variant_id:'variant-a'}],selected:[],attributes:{},attributeSources:{},step:1};
const isParisTarget=()=>false,isListingCopyBusy=()=>false;
const publishRecoveryContextChanged=()=>{},invalidateOptionalAi=()=>{};
let completedCheckpoint=null;
const schedulePublishRecovery=(_userEdit,immediate)=>{if(immediate)completedCheckpoint={
  selected:state.selected.map(item=>item.internal_sku),dims:[...state.variationDims],attrs:{...state.attributes}};};
const invalidateStaleListingCopy=()=>{},syncCategorySearchControls=()=>{};
const $=()=>({append(){}}),paintCategoryAttributes=()=>{},paintPackagingSelector=()=>{},updateModeLockUI=()=>{};
const maybeAutoGenerateListingCopy=()=>{},syncAttributeAnalysisBusy=()=>{},hideVariationPanel=()=>{},clearNode=()=>{};
const el=(_tag,attrs)=>attrs,apiFetch=()=>{apiCalls++;return new Promise(resolve=>{resolveApi=resolve;});};
const requireObject=payload=>payload.data,usesSkuAttributes=()=>true;
const defaultPriceFor=()=>'';
const initializeVariationAttributeSelection=()=>{state.variationDims=['COLOR'];};
const autoFillAttributesFromProduct=()=>{state.attributes={COLOR:'Rojo'};state.attributeSources={COLOR:'product'};};
const prefillParisProductFacts=()=>{},prefillParisBrand=()=>{},reconcileVariationToSchema=()=>[];
const setNotice=()=>{},alertError=(_node,error)=>{throw error;},alertNode={},button=()=>{},document={querySelectorAll:()=>[{value:'SKU-A'}]};
const selectSource=__SELECT_CATEGORY__;
const select=new Function('state','categorySchemaLoads','isParisTarget','isListingCopyBusy',
  'publishRecoveryContextChanged','invalidateOptionalAi','schedulePublishRecovery','invalidateStaleListingCopy',
  'syncCategorySearchControls','$','paintCategoryAttributes','paintPackagingSelector','updateModeLockUI',
  'maybeAutoGenerateListingCopy','syncAttributeAnalysisBusy','hideVariationPanel','clearNode','el','apiFetch',
  'requireObject','usesSkuAttributes','defaultPriceFor','initializeVariationAttributeSelection','autoFillAttributesFromProduct','prefillParisProductFacts',
  'prefillParisBrand','reconcileVariationToSchema','setNotice','alertError','alertNode','button','document',
  'let categoryRequest=0;'+selectSource+';return selectCategory;')
  (state,categorySchemaLoads,isParisTarget,isListingCopyBusy,publishRecoveryContextChanged,invalidateOptionalAi,
   schedulePublishRecovery,invalidateStaleListingCopy,syncCategorySearchControls,$,paintCategoryAttributes,
   paintPackagingSelector,updateModeLockUI,maybeAutoGenerateListingCopy,syncAttributeAnalysisBusy,hideVariationPanel,
       clearNode,el,apiFetch,requireObject,usesSkuAttributes,defaultPriceFor,initializeVariationAttributeSelection,autoFillAttributesFromProduct,prefillParisProductFacts,
   prefillParisBrand,reconcileVariationToSchema,setNotice,alertError,alertNode,button,document);
(async()=>{
  const first=select({category_id:'category-a',name:'A'});
  await new Promise(setImmediate);
  const second=select({category_id:'category-a',name:'A'});
  let secondSettled=false;second.then(()=>{secondSettled=true;});
  await new Promise(setImmediate);
  assert.equal(apiCalls,1,'parallel restore reuses the in-flight schema request');
  assert.equal(secondSettled,false,'duplicate selection waits instead of treating loading as failure');
  resolveApi({data:{attributes:[{attribute_id:'COLOR',hierarchy:'CHILD_PK',allow_variations:false}]}});
  await Promise.all([first,second]);
  assert.equal(secondSettled,true);
  assert.equal(state.loadedCategoryId,'category-a');
  assert.deepEqual(completedCheckpoint,{selected:['SKU-A'],dims:['COLOR'],attrs:{COLOR:'Rojo'}},
    'schema completion replaces the provisional checkpoint with automatic SKU and product-prefill state');
})();
'''.replace('__SELECT_CATEGORY__', json.dumps(source[start:end])), encoding='utf-8')
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
