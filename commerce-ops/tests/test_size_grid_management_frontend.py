"""Low-level UI contract checks for the size-grid management flow."""
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).parents[1]
WEB = ROOT / "src/commerce_ops/web"


def test_size_grid_pages_and_role_markers_are_wired():
    pages = (WEB / "pages/channel.py").read_text()
    template = (WEB / "templates/channel_size_grids.html").read_text()
    assert '@router.get("/channel/size-grids"' in pages
    assert '@router.get("/channel/size-grids/new"' in pages
    assert "_safe_size_grid_params" in pages
    assert 'data-can-draft="{{ \'1\' if can_write else \'\' }}"' in template
    assert 'data-can-publish="{{ \'1\' if can_publish else \'\' }}"' in template
    assert '/static/js/size_grids.js' in template


def test_frontend_uses_frozen_operations_and_safe_dynamic_rendering():
    script = (WEB / "static/js/size_grids.js").read_text()
    for route in ("/schema", "/search", "/managed", "/drafts", "/preview", "/publish", "/rename", "/reconcile"):
        assert route in script
    assert "innerHTML" not in script
    assert 'headers["X-CSRF-Token"]' in script
    assert 'headers["Idempotency-Key"]' in script
    assert "template_selection_required" in script
    assert "BODY_MEASURE: \"人体尺寸\"" in script
    assert "CLOTHING_MEASURE: \"衣服平铺尺寸\"" in script
    assert "state.operation.status === \"unknown\"" in script
    assert "history.back()" in script
    assert 'new Set(["text", "string", "number"' in script
    assert "await runPreview({ save: false })" in script


def test_size_grid_javascript_parses():
    script = WEB / "static/js/size_grids.js"
    result = subprocess.run(["node", "--check", str(script)], text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr


def test_channel_publish_page_has_return_handoff_and_does_not_create_skus():
    script = (WEB / "static/js/channel.js").read_text()
    assert "/channel/size-grids/new" in script
    assert "commerce-size-grid-handoff" in script
    assert "matchSizeGridRows({ grid" in script
    assert "setNotice(\"尺码表已回读并关联到当前发布草稿" in script


def test_write_requests_receive_idempotency_and_explicit_replay_keeps_key():
    script = (WEB / "static/js/size_grids.js").read_text()
    harness = '''
const captured = [];
globalThis.document = {getElementById: () => null, querySelector: () => ({content: "fixture-csrf"})};
globalThis.fetch = async (path, init) => {captured.push(init); return {ok:true,json:async()=>({data:{ok:true}})};};
'''
    checks = '''
await api("/fixture", {method:"POST",body:{name:"S"}});
await api("/fixture", {method:"PATCH",body:{version:1},key:"same-logical-request"});
if (!captured[0].headers["Idempotency-Key"]) throw Error("missing write idempotency");
if (captured[1].headers["Idempotency-Key"] !== "same-logical-request") throw Error("replay key changed");
if (captured[0].headers["X-CSRF-Token"] !== "fixture-csrf") throw Error("missing CSRF");
state.account = ""; state.category = "";
if ((await getManaged()).length || captured.length !== 2) throw Error("incomplete filters made a request");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", harness + script + checks],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_tsv_measurements_require_explicit_schema_unit_and_preserve_specific_errors():
    script = (WEB / "static/js/size_grids.js").read_text()
    harness = '''
const fields = [
  {id:"SIZE",name:"Talla",value_type:"text",values:[]},
  {id:"CHEST_FROM",name:"Pecho",value_type:"number_unit",units:["cm","in"]},
  {id:"COUNT",name:"Cantidad",value_type:"integer",values:[]},
];
const rows = parseTsvRows("SIZE\\tCHEST_FROM\\tCOUNT\\nS\\t82 cm\\t2", fields);
if (rows[0].CHEST_FROM.value !== 82 || rows[0].CHEST_FROM.unit !== "cm" || rows[0].COUNT !== 2) throw Error("valid explicit unit was not parsed");
const jsonRows = parseTsvRows('SIZE\\tCHEST_FROM\\nM\\t{"value":91,"unit":"in"}', fields);
if (jsonRows[0].CHEST_FROM.value !== 91 || jsonRows[0].CHEST_FROM.unit !== "in") throw Error("number_unit JSON was not parsed");
for (const invalid of ["SIZE\\tCHEST_FROM\\nS\\t82", "SIZE\\tCHEST_FROM\\nS\\t82 mm", "SIZE\\tCOUNT\\nS\\t1.5"]) {
  try { parseTsvRows(invalid, fields); throw Error("invalid TSV unexpectedly parsed"); }
  catch (error) { if (!error.message.includes("第 2 行")) throw error; }
}
'''
    result = subprocess.run(["node", "--input-type=module", "-e", script + harness],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_target_switch_clears_draft_flow_and_operation_id_is_normalized():
    script = (WEB / "static/js/size_grids.js").read_text()
    harness = '''
globalThis.location = {href:"http://localhost/channel/size-grids/new?draft_id=draft-old&operation_id=op-old"};
globalThis.history = {replaceState(_a,_b,url) { location.href = String(url); }};
const stored = new Map([["commerce-size-grid-operation:draft-old", "pending"]]);
globalThis.sessionStorage = {removeItem(key) { stored.delete(key); }, setItem(key,value) { stored.set(key,value); }};
state.account = "acct-a"; state.category = "cat-a"; state.draft = {id:"draft-old"};
state.rows = [{SIZE:"S"}]; state.preview = {preview_id:"preview-old"};
state.operation = {id:"op-old",kind:"create"}; state.template = {GENDER:"female"};
setTarget("acct-b", "cat-b");
if (state.draft || state.preview || state.operation || state.rows.length || Object.keys(state.template).length) throw Error("target-specific workflow state survived switch");
const params = new URL(location.href).searchParams;
if (params.has("draft_id") || params.has("operation_id") || params.get("channel_account_key") !== "acct-b" || params.get("category_id") !== "cat-b") throw Error("target URL does not match cleared workflow");
rememberOperation({operation_id:"operation-2",kind:"create",status:"pending",version:1});
if (state.operation.id !== "operation-2" || new URL(location.href).searchParams.get("operation_id") !== "operation-2") throw Error("operation_id was not restored as id");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", script + harness],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_text_and_numeric_cells_sync_on_input_and_preview_adopts_returned_draft():
    script = (WEB / "static/js/size_grids.js").read_text()
    harness = '''
class FakeElement {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.listeners = {}; this.dataset = {}; }
  setAttribute(key,value) { this[key] = value; }
  addEventListener(name,callback) { (this.listeners[name] ||= []).push(callback); }
  append(...children) { this.children.push(...children); }
}
globalThis.document = {createElement: tag => new FakeElement(tag)};
globalThis.setTimeout = () => 1; globalThis.clearTimeout = () => {};
const textRow = {}; const textCell = rowCell({id:"LABEL",name:"Label",value_type:"text"},textRow,0);
const textInput = textCell.children[0]; textInput.value = "V-neck"; textInput.listeners.input[0]();
if (textRow.LABEL !== "V-neck") throw Error("text fill did not synchronize state on input");
const numberRow = {}; const numberCell = rowCell({id:"WAIST",name:"Waist",value_type:"number"},numberRow,0);
const numberInput = numberCell.children[0]; numberInput.value = "74.5"; numberInput.listeners.input[0]();
if (numberRow.WAIST !== 74.5) throw Error("numeric fill did not synchronize state on input");
globalThis.document.getElementById = () => Object.assign(new FakeElement("div"), {textContent:"",hidden:false});
globalThis.document.querySelector = () => ({content:"csrf"});
globalThis.fetch = async () => ({ok:true,json:async()=>({data:{draft:{id:"draft-a",version:2,rows:[{SIZE:"S"}]},preview:{preview_id:"preview-a",valid:false,errors:[{field:"rows[0].WAIST",message:"required"}]}}})});
globalThis.renderWizard = () => {};
state.draft = {id:"draft-a",version:1}; state.preview = null; state.operation = null;
await runPreview({save:false});
if (state.draft.version !== 2 || state.preview.preview_id !== "preview-a" || state.preview.valid !== false) throw Error("preview response was not reflected in wizard state");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", script + harness],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_preview_summary_uses_official_names_and_chinese_measurement_labels():
    script = (WEB / "static/js/size_grids.js").read_text()
    harness = '''
state.schema = {template_attributes:[{id:"GENDER",name:"Género",values:[{id:"female",name:"Mujer"}]}]};
if (templateSummary({GENDER:"female"}) !== "Género：Mujer") throw Error("template summary did not resolve official name");
if (measureTypeLabel("BODY_MEASURE") !== "人体尺寸" || measureTypeLabel("CLOTHING_MEASURE") !== "衣服平铺尺寸") throw Error("measure type was not localized");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", script + harness],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_legacy_disabled_grid_cannot_be_newly_selected_but_existing_reference_is_allowed():
    channel = (WEB / "static/js/channel.js").read_text()
    match = re.search(r"export function sizeGridCanSelect\(.*?\n}\n", channel, re.S)
    assert match, "sizeGridCanSelect helper is missing"
    harness = match.group(0) + '''
const disabled = {grid_id:"grid-old",management_enabled:false};
const enabled = {grid_id:"grid-new",management_enabled:true};
if (!sizeGridCanSelect(disabled,"grid-old")) throw Error("existing disabled reference should remain selected");
if (sizeGridCanSelect(disabled,"")) throw Error("disabled grid must not become a new selection");
if (!sizeGridCanSelect(enabled,"")) throw Error("enabled grid should remain selectable");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", harness],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert 'disabled: !sizeGridCanSelect(grid, state.originalSizeGridId)' in channel
    assert 'requestedGrid.grid_id !== state.originalSizeGridId' in channel
    assert 'management_enabled === false ? " · 本地停用"' in channel


def test_size_grid_handoff_captures_live_form_dom_values_even_before_blur():
    script = (WEB / "static/js/channel.js").read_text()
    match = re.search(r"export function captureSizeGridHandoffValues\(.*?\n}\n", script, re.S)
    assert match, "live DOM handoff snapshot helper is missing"
    harness = match.group(0).replace("export function", "function", 1) + '''
const title = {value:"Fresh title"}; const description = {value:"Fresh description"};
const attrs = [
  {dataset:{attr:"GENDER"},value:"female",getAttribute(){return "GENDER";}},
  {dataset:{attr:"MODEL"},value:"model-ai",getAttribute(){return "MODEL";}},
  {dataset:{attr:"SIZE"},value:"",getAttribute(){return "SIZE";}},
];
const variants = [
  {dataset:{varSku:"SKU-1",varAttr:"COLOR"},value:"Verde",readOnly:false,
    getAttribute(name){return name === "data-var-sku" ? "SKU-1" : "COLOR";}},
  {dataset:{varSku:"SKU-1",varAttr:"MODEL"},value:"model-ai",readOnly:false,
    getAttribute(name){return name === "data-var-sku" ? "SKU-1" : "MODEL";}},
  {dataset:{varSku:"SKU-1",varAttr:"SIZE"},value:"",readOnly:false,
    getAttribute(name){return name === "data-var-sku" ? "SKU-1" : "SIZE";}},
];
const root = {getElementById(id){return id === "plan-title-input" ? title : id === "plan-description-input" ? description : null;},
  querySelectorAll(selector){return selector === "[data-attr]" ? attrs : variants;}};
const state = {title:"Old title",description:"Old description",attributes:{GENDER:"old",MODEL:"model-ai",SIZE:"old-size"},
  attributeSources:{GENDER:"suggested",MODEL:"ai",SIZE:"suggested"},autoAttributes:new Set(["MODEL","SIZE"]),
  variationAttributes:{"SKU-1":{MODEL:"model-ai",SIZE:"old-size"}},
  variationAttributeSources:{"SKU-1":{COLOR:"suggested",MODEL:"ai",SIZE:"suggested"}}};
captureSizeGridHandoffValues(state,root);
if (state.title !== "Fresh title" || state.description !== "Fresh description") throw Error("handoff retained stale text state");
if (state.attributes.GENDER !== "female" || state.attributes.SIZE !== "" || state.variationAttributes["SKU-1"].COLOR !== "Verde") throw Error("handoff lost live attribute values");
if (state.attributeSources.GENDER !== "manual" || state.attributeSources.SIZE !== "manual") throw Error("edited or cleared product attribute was not marked manual");
if (state.attributeSources.MODEL !== "ai" || !state.autoAttributes.has("MODEL")) throw Error("unchanged product attribute source was overwritten");
if (state.variationAttributeSources["SKU-1"].COLOR !== "manual" || state.variationAttributeSources["SKU-1"].SIZE !== "manual") throw Error("edited or cleared variation was not marked manual");
if (state.variationAttributeSources["SKU-1"].MODEL !== "ai") throw Error("unchanged variation source was overwritten");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", harness], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_size_grid_handoff_restores_title_and_description_inputs_including_empty_values():
    script = (WEB / "static/js/channel.js").read_text()
    match = re.search(r"export function restoreSizeGridHandoffText\(.*?\n}\n", script, re.S)
    assert match, "handoff text DOM restore helper is missing"
    harness = match.group(0).replace("export function", "function", 1) + '''
const title = {value:"old server title"}; const description = {value:"old server description"};
const root = {getElementById(id){return id === "plan-title-input" ? title : id === "plan-description-input" ? description : null;}};
restoreSizeGridHandoffText({title:"Conservado",description:""},root);
if (title.value !== "Conservado" || description.value !== "") throw Error("restored empty or edited text was not written to the DOM");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", harness], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_size_grid_measurement_arrays_render_readable_values_without_changing_row_ids():
    script = (WEB / "static/js/channel.js").read_text()
    start = re.search(r"function readableSizeGridMeasure\(.*?\n}\n", script, re.S)
    label = re.search(r"export function sizeGridRowLabel\(.*?\n}\n", script, re.S)
    assert start and label, "size-grid row presentation helpers are missing"
    harness = start.group(0) + label.group(0).replace("export function", "function", 1) + '''
const row = {row_id:"grid-1:row-9",size:"M",measurements:{WAIST_FROM:[{id:"measure-value",struct:{number:73,unit:"cm"}}]}};
const before = row.row_id;
if (sizeGridRowLabel(row) !== "M · WAIST_FROM 73 cm") throw Error("official measurement DTO was not formatted for display");
if (row.row_id !== before) throw Error("display formatting changed the remote row id");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", harness], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_created_grid_standalone_view_shows_remote_rows_and_related_products_use_known_fields_only():
    script = (WEB / "static/js/size_grids.js").read_text()
    assert 'if (!fallback) { renderCreatedGrid(grid);' in script
    assert 'text: id === "row_id" && !value ? "缺少回读行 ID" : summaryValue(value)' in script
    assert 'button("查看尺码表"' in script
    assert 'button("返回尺码表管理"' in script
    assert 'grid.related_products_visible !== true' in script
    related = script[script.index("function renderRelatedProducts"):script.index("async function returnPublisher")]
    for field in ("plan_id", "product_key", "title", "status"):
        assert field in related
    assert "本平台已知的计划引用" in related and "不代表远端完整清单" in related
    assert 'unitTokens.includes("cm") ? "cm"' in script
