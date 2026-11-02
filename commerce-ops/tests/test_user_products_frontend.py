"""User Products 前端行为回归，仅合成数据与本地 Node。"""
import json
import re
import shutil
import subprocess
from pathlib import Path
import pytest

JS = Path(__file__).parents[1] / 'src/commerce_ops/web/static/js/channel.js'


def write_channel_module(tmp_path):
    source = re.sub(
        r'(["\'])/static/js/channel_(?:progress|size_guidance)\.js(?:\?[^"\']*)?\1',
        lambda match: '"./' + ('channel_progress' if 'progress' in match.group(0) else 'channel_size_guidance') + '.mjs"',
        JS.read_text(encoding='utf-8'),
    )
    (tmp_path / 'channel.mjs').write_text(source, encoding='utf-8')
    (tmp_path / 'channel_progress.mjs').write_bytes((JS.parent / 'channel_progress.js').read_bytes())
    (tmp_path / 'channel_size_guidance.mjs').write_bytes((JS.parent / 'channel_size_guidance.js').read_bytes())


def run_js(tmp_path, source):
    node = shutil.which('node')
    if not node:
        pytest.skip('node unavailable')
    source = re.sub(
        r'(["\'])/static/js/channel_(?:progress|size_guidance)\.js(?:\?[^"\']*)?\1',
        lambda match: '"./' + ('channel_progress' if 'progress' in match.group(0) else 'channel_size_guidance') + '.mjs"',
        source,
    )
    source = "import {latestPublicationRows, groupedPublicationIssues} from './channel_progress.mjs';\n" + source
    (tmp_path / 'channel_progress.mjs').write_bytes((JS.parent / 'channel_progress.js').read_bytes())
    (tmp_path / 'channel_size_guidance.mjs').write_bytes((JS.parent / 'channel_size_guidance.js').read_bytes())
    file = tmp_path / 'check.mjs'
    file.write_text(source)
    p = subprocess.run([node, str(file)], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def test_user_products_keeps_per_sku_fields_and_frozen_model(tmp_path):
    src = JS.read_text()
    helpers = src[src.index('  function isUserProduct()'):src.index('  // ----- 第 1 步：目标 -----')]
    helpers += src[src.index('  function isParisTarget()'):src.index('  function parisAttributeName(')]
    helpers += src[src.index('  function isFixedBundle()'):src.index('  function componentDescription(')]
    result = run_js(tmp_path, '''const state = { modeValue: 'one_listing_per_sku', targetAccount: {check: {publishing_model: 'user_product'}}};\n''' + helpers + '''
const detected = usesSkuAttributes();
state.planView = {account_config_snapshot:{publishing_model:'legacy'}};
const frozenLegacy = usesSkuAttributes();
state.planView.account_config_snapshot.publishing_model='user_product';
state.targetAccount = null;
const restored = usesSkuAttributes();
console.log(JSON.stringify({detected,frozenLegacy,restored}));
''')
    assert result == {'detected': True, 'frozenLegacy': False, 'restored': True}


def test_all_jobs_are_polled_and_independent_failures_display(tmp_path):
    src = JS.read_text()
    code = src[src.index('  const jobTracker ='):src.index('  //: 只读 GET 当前计划一次')]
    code += src[src.index('function button('):src.index('function chip(')]
    write_channel_module(tmp_path)
    result = run_js(tmp_path, r'''
const nodes = new Map();
function $(id) { if(!nodes.has(id)) nodes.set(id,{children:[],replaceChildren(){this.children=[]},append(x){this.children.push(x)},focus(){},querySelectorAll(selector){
  const match = /^details(?:\.([a-z-]+))?(?:\[open\]|\[data-recovery-range\])$/.exec(selector);
  if(!match) throw new Error(`unexpected selector: ${selector}`);
  const matches=[]; const visit=node=>{if(!node||typeof node!=='object')return;
    const matchesClass=!match[1] || node.attrs?.class===match[1];
    const matchesAttribute=selector.endsWith('[data-recovery-range]') ? node.attrs?.['data-recovery-range'] !== undefined : node.open===true;
    if(node.tag==='details' && matchesClass && matchesAttribute) matches.push(node);
    for(const child of node.children||[]) visit(child);
  }; for(const child of this.children) visit(child); return matches;
},querySelector(selector){return this.querySelectorAll(selector)[0]||null;}}); return nodes.get(id); }
const document = {querySelector(selector) {
  const match = /^\[data-progress-count="([^"]+)"\]$/.exec(selector);
  if (!match) throw new Error(`unexpected selector: ${selector}`);
  const visit = node => {
    if (!node || typeof node !== 'object') return null;
    if (node.attrs?.['data-progress-count'] === match[1]) return node;
    for (const child of node.children || []) { const found = visit(child); if (found) return found; }
    return null;
  };
  for (const host of nodes.values()) { const found = visit(host); if (found) return found; }
  return null;
}};
const state={targetAccountKey:'account-a',planId:'plan-a'};
const m=await import('./channel.mjs');
const trackedJobRole=m.trackedJobRole;
const trackedJobProgressState=m.trackedJobProgressState;
const trackedJobStatusLine=m.trackedJobStatusLine;
const submissionActionsFor=m.submissionActionsFor;
const attemptValidationDetails=m.attemptValidationDetails;
const trackedJobDetailAction=m.trackedJobDetailAction;
const caps={canWrite:false,canPublish:false,canSync:false,isAdmin:false};
const fillText=(id,text)=>{$(id).textContent=text};
const el=(tag,attrs={},children=[])=>({tag,attrs,children:Array.isArray(children)?[...children]:[children],
  dataset:Object.fromEntries(Object.entries(attrs).filter(([key])=>key.startsWith('data-')
    ).map(([key,value])=>[key.slice(5).replace(/-([a-z])/g,(_,letter)=>letter.toUpperCase()),value])),
  open:false,classList:{remove(){},toggle(){}},
  append(...items){this.children.push(...items)},
  appendChild(item){this.children.push(item)},
  addEventListener(){},
  setAttribute(name,value){this.attrs[name]=String(value)},
  removeAttribute(name){delete this.attrs[name]},
  querySelectorAll(selector){const matches=[];const visit=node=>{if(!node||typeof node!=='object')return;
    const match=/^details(?:\.([a-z-]+))?(?:\[open\]|\[data-recovery-range\])$/.exec(selector);
    if(!match)throw new Error(`unexpected selector: ${selector}`);
    const matchesClass=!match[1]||node.attrs?.class===match[1];
    const matchesAttribute=selector.endsWith('[data-recovery-range]')?node.attrs?.['data-recovery-range']!==undefined:node.open===true;
    if(node.tag==='details'&&matchesClass&&matchesAttribute)matches.push(node);
    for(const child of node.children||[])visit(child);
  };for(const child of this.children)visit(child);return matches},
  querySelector(selector){return this.querySelectorAll(selector)[0]||null},
});
const jobStatusLine=m.jobStatusLine;
const formatDateTime=(v)=>v;
const isOpaqueToken=m.isOpaqueToken;
let ticks=[];
const setTimeout=(fn)=>{ticks.push(fn);return ticks.length};
const clearTimeout=()=>{};
const CHANNEL_API={plan:id=>id};
const calls=[];
const apiFetch=async(id)=>{calls.push(id);return {plan:{plan_id:'plan-a',status:'confirmed',channel_account_key:'account-a'},progress:{submissions:[
 {submission:{submission_id:'sub-a',status:'succeeded',channel_account_key:'account-a',listing_key:'listing-a',sale_item:'A'},jobs:[{job_id:'job-a',status:'succeeded'}]},
 {submission:{submission_id:'sub-b',status:'failed',channel_account_key:'account-a',listing_key:'listing-b',sale_item:'B',latest_attempt:{error_code:'seller_error'}},jobs:[{job_id:'job-b',status:'failed'}]},
]}}};
const requireObject=x=>x;
''' + code + '''
trackJob({job_id:'job-a'}, {submission_id:'sub-a'},
 [{job_id:'job-a',submission_id:'sub-a',status:'queued'},{job_id:'job-b',submission_id:'sub-b',status:'queued'}],
 [{submission_id:'sub-a',listing_key:'listing-a'},{submission_id:'sub-b',listing_key:'listing-b'}]);
await ticks.shift()();
console.log(JSON.stringify({calls,statuses:jobTracker.rows.map(r=>r.job.status),rows:$('plan-job-list').children.length,summary:$('plan-job-status').textContent,timers:ticks.length}));
''')
    assert result['calls'] == ['plan-a']
    assert result['statuses'] == ['succeeded', 'failed']
    assert result['rows'] == 2
    assert '1 项商品创建成功' in result['summary']
    assert '1 项失败或阻断' in result['summary']
    assert result['timers'] == 0


def test_user_products_request_retains_each_sku_color(tmp_path):
    module = tmp_path / 'channel.mjs'
    write_channel_module(tmp_path)
    result = run_js(tmp_path, '''
const m=await import('./channel.mjs');
const input={channel_account_key:'account-a',product_key:'product-a',source_revision_id:'rev-a',
listing_mode:'one_listing_per_sku',publishing_model:'user_product',
members:[{internal_sku:'sku-a',variant_key:'va',price_clp:1000,publish_quantity:1,units_per_sale:1},
{internal_sku:'sku-b',variant_key:'vb',price_clp:1000,publish_quantity:1,units_per_sale:1}],
content:{category_id:'MLC123',title:'Familia ejemplo',attributes:{BRAND:'Marca'},
variation_attributes:{'sku-a':{COLOR:'Rojo'},'sku-b':{COLOR:'Azul'}}},hero_version_refs:[]};
const up=m.planDraftBody(input);
delete input.publishing_model;
const legacy=m.planDraftBody(input);
console.log(JSON.stringify({up:up.content.variation_attributes,legacy:legacy.content.variation_attributes,sendsCapability:'publishing_model' in up}));
''')
    assert result == {'up': {'sku-a': {'COLOR': 'Rojo'}, 'sku-b': {'COLOR': 'Azul'}},
                      'legacy': {}, 'sendsCapability': False}


def test_official_error_only_displays_safe_structured_codes(tmp_path):
    write_channel_module(tmp_path)
    result = run_js(tmp_path, '''
const m=await import('./channel.mjs');
console.log(JSON.stringify({
message:m.officialValidationMessage({error:{message:'raw response not safe',details:{reason:'official_validation_failed',cause_codes:['body.required_fields','<script>secret</script>']}}}),
other:m.officialValidationMessage({error:{details:{reason:'other',cause_codes:['anything']}}})}));
''')
    assert 'body.required_fields' in result['message']
    assert '尚未创建发布任务' in result['message']
    assert 'secret' not in result['message']
    assert 'raw response' not in result['message']
    assert result['other'] == ''


def test_official_validation_message_explains_rate_limit_authorization_and_timeout(tmp_path):
    src = JS.read_text()
    helper = src[src.index('export function officialValidationMessage'):src.index('\nasync function apiFetch')]
    helper = helper.replace('export function', 'function')
    result = run_js(tmp_path, helper + '''
console.log(JSON.stringify({
rate:officialValidationMessage({error:{message:'raw secret',details:{reason:'official_validation_failed',validation_failures:[{internal_sku:'sku-a',http_status:429,cause_codes:[]}]}}}),
forbidden:officialValidationMessage({error:{details:{reason:'official_validation_failed',validation_failures:[{internal_sku:'sku-b',http_status:403}]}}}),
timeout:officialValidationMessage({error:{details:{reason:'official_validation_failed',validation_failures:[{internal_sku:'sku-c',reason:'timeout'}]}}})}));
''')
    assert '429' in result['rate'] or '限流' in result['rate']
    assert 'SKU：sku-a' in result['rate']
    assert '稍后再次确认' in result['rate']
    assert '无需修改账号或类目' in result['rate']
    assert '账号授权' in result['forbidden']
    assert 'sku-b' in result['forbidden']
    assert '暂不可用' in result['timeout']
    assert 'sku-c' in result['timeout']
    assert 'raw secret' not in result['rate']


def test_plan_model_label_uses_frozen_capability(tmp_path):
    write_channel_module(tmp_path)
    result = run_js(tmp_path, """
const m=await import('./channel.mjs');
console.log(JSON.stringify(m.planModeZh({listing_mode:'one_listing_per_sku',account_config_snapshot:{publishing_model:'user_product'}})));
""")
    assert result == '同一商品系列 · 变体平铺'


def test_user_product_item_fields_survive_schema_reconciliation(tmp_path):
    src = JS.read_text()
    helpers = src[src.index('export function variationCapableAttrs'):src.index('/** 属性取值方式')].replace('export ', '')
    reconcile = src[src.index('  function reconcileVariationToSchema()'):src.index('  // ----- 第 3 步：数值 -----')]
    result = run_js(tmp_path, helpers + '''
const state={categorySchema:[
 {attribute_id:'PANTIES_NUMBER_BY_PACK', hierarchy:'ITEM',allow_variations:false},
 {attribute_id:'COLOR',hierarchy:'CHILD_PK',allow_variations:true},
 {attribute_id:'MAIN_COLOR',hierarchy:'CHILD_DEPENDENT',allow_variations:true},
 {attribute_id:'BRAND',hierarchy:'PARENT_PK',allow_variations:false},
 {attribute_id:'SIZE_GRID_ID',hierarchy:'FAMILY',allow_variations:false},
 {attribute_id:'LOCKED',hierarchy:'ITEM',read_only:true}],
 attributes:{},variationDims:['PANTIES_NUMBER_BY_PACK','COLOR','LOCKED'],
 variationAttributes:{six:{PANTIES_NUMBER_BY_PACK:'6',COLOR:'Pack de 6',LOCKED:'x'},eight:{PANTIES_NUMBER_BY_PACK:'8',COLOR:'Pack de 8'}}};
let up=true; const isUserProduct=()=>up; const usesSkuAttributes=()=>true;const attributeAllowsCustom=()=>true;
''' + reconcile + '''
const cleared=reconcileVariationToSchema();
const current=JSON.parse(JSON.stringify(state));up=false;reconcileVariationToSchema();
console.log(JSON.stringify({cleared,dims:current.variationDims,rows:current.variationAttributes,legacy:state.variationDims,
 candidates:variationCapableAttrs(state.categorySchema,true).map(a=>a.attribute_id)}));
''')
    assert result['cleared'] == ['LOCKED']
    assert result['dims'] == ['PANTIES_NUMBER_BY_PACK', 'COLOR']
    assert result['rows']['six']['PANTIES_NUMBER_BY_PACK'] == '6'
    assert result['rows']['eight']['PANTIES_NUMBER_BY_PACK'] == '8'
    assert result['legacy'] == ['COLOR']
    assert result['candidates'] == ['PANTIES_NUMBER_BY_PACK', 'COLOR', 'MAIN_COLOR']
