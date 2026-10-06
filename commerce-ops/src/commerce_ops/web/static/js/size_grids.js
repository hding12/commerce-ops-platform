/* 尺码表管理与五步向导；所有渠道文本通过 DOM textContent 输出。 */
const root = typeof document === "undefined" ? null : document.getElementById("channel-size-grids");
const API = "/api/v1/channel/size-grids";
const TOKEN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/;
const $ = (id) => document.getElementById(id);
const canDraft = root?.dataset.canDraft === "1";
const canPublish = root?.dataset.canPublish === "1";
const context = (() => { try { return JSON.parse(root?.dataset.context || "{}"); } catch { return {}; } })();
const state = { mode: root?.dataset.mode || "manage", step: 1, accounts: [], products: [], categories: [],
  account: context.channel_account_key || "", product: context.product_key || "", category: context.category_id || "",
  grids: [], managed: [], selected: null, detail: null, schema: null, template: {}, measureType: "", rows: [], draft: null,
  preview: null, operation: null, returnTo: context.return_to || "", filterAccount: context.channel_account_key || "",
  filterCategory: context.category_id || "", filterGridId: "", categorySearchTerm: "", tsv: "", busy: false };

function el(tag, attrs = {}, children = []) {
  const out = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "text") out.textContent = String(value ?? "");
    else if (key === "class") out.className = value;
    else if (["checked", "disabled", "hidden", "required"].includes(key)) out[key] = !!value;
    else if (key.startsWith("on") && typeof value === "function") out.addEventListener(key.slice(2), value);
    else if (value != null) out.setAttribute(key, String(value));
  }
  children.filter(Boolean).forEach(child => out.append(child));
  return out;
}
function button(text, action, disabled = false, cls = "button button-ghost") {
  return el("button", { type: "button", class: cls, text, disabled, onclick: action });
}
function status(text, kind = "") {
  const target = $("size-grid-status"); target.textContent = text || ""; target.hidden = !text;
  if (kind) target.dataset.state = kind; else delete target.dataset.state;
}
function clearFlowUrl() {
  const next = new URL(location.href);
  next.searchParams.delete("draft_id"); next.searchParams.delete("operation_id");
  history.replaceState(null, "", next);
}
function resetDraftFlow() {
  if (state.operation) {
    try { sessionStorage.removeItem(operationStorageKey(state.operation)); } catch { /* storage may be unavailable */ }
  }
  if (state.draft?.id) {
    try { sessionStorage.removeItem(`commerce-size-grid-operation:${state.draft.id}`); } catch { /* storage may be unavailable */ }
  }
  state.draft = null; state.draftName = ""; state.preview = null; state.operation = null;
  clearFlowUrl();
}
function resetTargetState() {
  resetDraftFlow();
  state.grids = []; state.managed = []; state.selected = null; state.detail = null; state.schema = null;
  state.template = {}; state.measureType = ""; state.rows = []; state.tsv = ""; state.filterGridId = "";
  const next = new URL(location.href);
  next.searchParams.set("channel_account_key", state.account);
  next.searchParams.set("category_id", state.category);
  history.replaceState(null, "", next);
}
function setTarget(account, category) {
  const changed = state.account !== account || state.category !== category;
  state.account = account; state.category = category;
  if (changed) resetTargetState();
}
function setBusy(value) { $("size-grid-content").setAttribute("aria-busy", value ? "true" : "false"); }
function safeMessage(payload) {
  const code = payload?.error?.code;
  return ({ unauthorized: "会话已失效，请刷新页面后重试。", forbidden: "当前角色没有此操作权限。",
    not_found: "没有找到对应尺码表或草稿。", conflict: "内容已更新，请重新载入。",
    version_conflict: "草稿在其他窗口更新；当前输入已保留，请重新载入后再编辑。",
    validation_failed: "存在校验未通过项，请检查字段。", invalid_state: "当前状态不允许此操作。",
    internal_error: "服务暂时不可用，请稍后重试。" })[code] || "操作未完成，请稍后重试。";
}
async function api(path, { method = "GET", body, key } = {}) {
  const headers = {};
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
    headers["Idempotency-Key"] = key || newOperationKey();
  }
  let response;
  try { response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) }); }
  catch { throw new Error("无法连接服务，请检查网络后重试。"); }
  let result = {};
  try { result = await response.json(); } catch { throw new Error("服务返回不完整，无法确认本次操作结果。请刷新状态核对。"); }
  if (!response.ok || result.error) { const error = new Error(safeMessage(result)); error.code = result?.error?.code || ""; throw error; }
  return result.data || result;
}
function url(path, values) {
  const query = new URLSearchParams();
  Object.entries(values).forEach(([k, v]) => { if (v !== "" && v != null) query.set(k, v); });
  return `${path}?${query}`;
}
function localReturnPath(value) {
  if (typeof value !== "string" || !value.startsWith("/channel/plans/") || value.startsWith("//")) return "";
  try {
    const parsed = new URL(value, location.origin);
    if (parsed.origin !== location.origin || !/^\/channel\/plans\/(?:new|[A-Za-z0-9][A-Za-z0-9._-]{0,255})$/.test(parsed.pathname)) return "";
    if ([...parsed.searchParams.keys()].some(k => !["channel_account_key", "product_key"].includes(k))) return "";
    return parsed.pathname + parsed.search;
  } catch { return ""; }
}
function renderShell(title) {
  const host = $("size-grid-content"); host.replaceChildren();
  const card = el("section", { class: "size-grid-card" }, [el("h2", { text: title })]); host.append(card); return card;
}
function selectField(label, value, options, onChange, id) {
  const select = el("select", { id, "aria-label": label }, [el("option", { value: "", text: `选择${label}…` })]);
  options.forEach(o => select.append(el("option", { value: o.value, text: o.label })));
  select.value = value || ""; select.addEventListener("change", () => onChange(select.value));
  return el("div", { class: "size-grid-field" }, [el("label", { for: id, text: label }), select]);
}
function actions(host, children) { const bar = el("div", { class: "size-grid-actions" }); children.filter(Boolean).forEach(n => bar.append(n)); host.append(bar); }
async function loadLookups() {
  const overview = await api("/api/v1/channel/overview");
  state.accounts = (overview.accounts || []).filter(a => a.channel === "mercado_libre");
  try { state.products = (await api("/api/v1/products/catalog")).items || []; } catch { state.products = []; }
}
function accountOptions() { return state.accounts.map(a => ({ value: a.channel_account_key, label: a.display_name || a.channel_account_key })); }
function productOptions() { return state.products.map(p => ({ value: p.product_key, label: `${p.name || p.product_key} · ${p.product_key}` })); }
async function categorySearch(term) {
  if (!state.account || !term.trim()) return;
  status("正在查询官方类目…");
  try { const result = await api(url("/api/v1/channel/categories/search", { channel_account_key: state.account, q: term.trim() })); state.categories = result.candidates || []; if (state.mode === "create") renderWizard(); else renderManagement(); status(state.categories.length ? "官方类目候选已载入。" : "查询完成：未找到匹配类目。", state.categories.length ? "success" : "empty"); }
  catch (error) { status(error.message, "error"); }
}
function categoryChoices(host) {
  const field = el("fieldset", { class: "size-grid-field" }, [el("legend", { text: "选择官方类目" })]);
  if (!state.categories.length) field.append(el("p", { class: "hint", text: "请搜索并从官方候选中选择类目。搜索词不会作为类目 ID 使用。" }));
  state.categories.forEach(item => {
    if (!item || !TOKEN.test(item.category_id || "")) return;
    const input = el("input", { type: "radio", name: "size-grid-category", value: item.category_id, checked: state.category === item.category_id });
    input.addEventListener("change", () => { setTarget(state.account, item.category_id); renderWizard(); });
    field.append(el("label", { class: "candidate-item" }, [input, el("span", { text: item.name || item.category_id }), el("span", { class: "mono", text: item.category_id })]));
  });
  host.append(field);
}
function stepsList() {
  const titles = ["目标", "已有表", "模板条件", "行数据", "预览确认"];
  return el("ol", { class: "size-grid-step-list", "aria-label": "尺码表创建步骤" }, titles.map((title, i) => el("li", {
    text: `${i + 1}. ${title}`, "aria-current": state.step === i + 1 ? "step" : null })));
}
function readonlyNote() {
  return el("p", { class: "notice notice-readonly", role: "note", text: "只读查看：当前角色可以查询尺码表，但不能保存草稿或修改本地管理状态。" });
}
function renderWizard() {
  const host = $("size-grid-content"); host.replaceChildren();
  const card = el("section", { class: "size-grid-step-card" }, [el("h2", { text: state.draft?.name ? `尺码表向导 · ${state.draft.name}` : "尺码表创建向导" }), stepsList()]);
  card.append(el("p", { class: "hint", text: "新建或选择尺码表不会新增 SKU，也不会改变库存。没有真实测量数据时，必须先补充测量值，系统不会猜测。" }));
  if (!canDraft) card.append(readonlyNote());
  if (state.step === 1) renderStepOne(card);
  else if (state.step === 2) renderStepTwo(card);
  else if (state.step === 3) renderStepThree(card);
  else if (state.step === 4) renderStepFour(card);
  else renderStepFive(card);
  host.append(card);
}
function renderStepOne(host) {
  host.append(el("h3", { text: "第 1 步 · 选择渠道账号、商品和官方类目" }));
  const fields = el("div", { class: "size-grid-filter" });
  fields.append(selectField("Mercado Libre 账号", state.account, accountOptions(), value => {
    setTarget(value, ""); state.categories = []; state.categorySearchTerm = ""; renderWizard();
  }, "size-grid-account"));
  fields.append(selectField("商品（可选）", state.product, productOptions(), value => { state.product = value; }, "size-grid-product"));
  host.append(fields);
  const search = el("input", { id: "size-grid-category-search", type: "search", value: state.categorySearchTerm, placeholder: "搜索官方类目名称", "aria-label": "搜索官方类目" });
  search.addEventListener("input", () => { state.categorySearchTerm = search.value; });
  search.addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); void categorySearch(search.value); } });
  actions(host, [search, button("搜索类目", () => void categorySearch(search.value), !state.account)]);
  categoryChoices(host);
  if (state.category) host.append(el("p", { class: "size-grid-status", "data-state": "success", text: `已选择官方类目 ${state.category}` }));
  actions(host, [button("继续", () => {
    if (!state.account || !state.category) return status("请选择渠道账号和官方类目。", "error");
    state.step = 2; renderWizard(); void discover();
  })]);
}
function renderStepTwo(host) {
  host.append(el("h3", { text: "第 2 步 · 优先复用已有尺码表" }), el("p", { class: "hint", text: "按账号、官方类目和模板条件查询。只读查询不会自动把远端表纳入本地管理。" }));
  const exactId = el("input", { type: "text", value: state.filterGridId, placeholder: "可选：按官方尺码表 ID 精确查询", "aria-label": "官方尺码表 ID" });
  exactId.addEventListener("input", () => { state.filterGridId = exactId.value.trim(); });
  host.append(el("label", { class: "size-grid-field" }, [el("span", { text: "指定官方尺码表 ID（可选）" }), exactId]));
  if (state.grids.length) {
    const list = el("div", { class: "size-grid-layout" });
    for (const grid of state.grids) {
      const item = el("article", { class: "size-grid-card" }, [el("h3", { text: grid.name || grid.id }),
        el("p", { class: "size-grid-meta" }, [el("span", { class: "mono", text: grid.grid_id || grid.id }), el("span", { text: `${grid.rows?.length || 0} 行` }),
          el("span", { text: state.managed.find(m => m.grid_id === (grid.grid_id || grid.id))?.enabled === false ? "本地停用" : "可选择" })]),
        button("查看并选择", () => { const meta = state.managed.find(m => m.grid_id === (grid.grid_id || grid.id));
          if (meta?.enabled === false) return status("该表已在本地停用，只能查看，不能作为新发布目标。", "error");
          state.selected = grid; renderWizard(); })]); list.append(item);
    }
    host.append(list);
  } else host.append(el("p", { class: "size-grid-status", "data-state": "empty", text: "当前没有已载入的匹配表。可以重新查询，或继续创建新表。" }));
  if (state.selected) host.append(el("p", { class: "size-grid-status", "data-state": "success", text: `已选择：${state.selected.name || state.selected.id}` }));
  actions(host, [button("重新查询", () => void discover()),
    button("选择此表并返回发布", () => { if (state.selected) void returnPublisher(state.selected); }, !state.selected),
    button("创建新表", async () => { state.step = 3; await getSchema(); renderWizard(); }, !canDraft),
    button("上一步", () => { state.step = 1; renderWizard(); })]);
}
function renderStepThree(host) {
  host.append(el("h3", { text: "第 3 步 · 模板条件与测量方式" }));
  if (!state.schema) { host.append(el("p", { class: "size-grid-status", "data-state": "unknown", text: "官方字段定义尚未载入。" })); actions(host, [button("载入官方字段", () => void getSchema())]); return; }
  const templateMissing = Array.isArray(state.schema.missing_template_attribute_ids) && state.schema.missing_template_attribute_ids.length > 0;
  if (state.schema.enabled === false || (state.schema.supported === false && !templateMissing && state.schema.unsupported_reason !== "template_selection_required")) {
    host.append(el("p", { class: "size-grid-unsupported", role: "status", text: state.schema.unsupported_reason || "此类目不支持尺码表。SIZE 属性必填也不代表一定需要尺码表。" }));
    actions(host, [button("返回发布页", () => history.back())]); return;
  }
  const templateFields = [...new Map([...(state.schema.template_attributes || []), ...(state.schema.filter_fields || [])].map(f => [f.id, f])).values()];
  for (const field of templateFields) {
    if (!field?.id || field.read_only) continue;
    const id = `sg-template-${field.id}`; const options = field.values || [];
    const control = options.length
      ? el("select", { id, "aria-label": field.name || field.id }, [el("option", { value: "", text: "请选择…" }), ...options.map(v => el("option", { value: v.id, text: v.name || v.id }))])
      : el("input", { id, value: state.template[field.id] || "", "aria-label": field.name || field.id });
    control.value = state.template[field.id] || "";
    if (control.tagName === "INPUT") control.addEventListener("input", () => { state.template[field.id] = control.value; state.preview = null; });
    control.addEventListener("change", async () => { state.template[field.id] = control.value; state.preview = null; await getSchema(); renderWizard(); });
    host.append(el("div", { class: "size-grid-field" }, [el("label", { for: id, text: `${field.name || field.id}${field.required ? " · 必填" : ""}` }), control]));
  }
  const nameInput = el("input", { id: "size-grid-name", value: state.draftName ?? state.draft?.name ?? "", maxlength: 60, required: true, "aria-label": "尺码表名称" });
  nameInput.addEventListener("input", () => { state.draftName = nameInput.value; state.preview = null; });
  host.append(el("div", { class: "size-grid-field" }, [el("label", { for: "size-grid-name", text: "尺码表名称" }), nameInput]));
  const types = state.schema.supported_measure_types || [];
  if (types.length) host.append(selectField("测量方式", state.measureType, types.map(v => ({ value: v, label: ({ BODY_MEASURE: "人体尺寸", CLOTHING_MEASURE: "衣服平铺尺寸" })[v] || v })), async value => { state.measureType = value; state.preview = null; await getSchema(); renderWizard(); }, "size-grid-measure-type"));
  if (templateMissing) host.append(el("p", { class: "size-grid-unsupported", role: "status", text: `还需选择官方模板条件：${state.schema.missing_template_attribute_ids.join("、")}。选择后会重新读取对应字段。` }));
  host.append(el("p", { class: "hint", text: "区分人体尺寸和衣服平铺尺寸。仅填写真实测量数据；数值和单位分开保存，上下限按官方定义填写，不自动乘二。" }));
  if (state.schema.validation_errors?.length) renderIssues(host, state.schema.validation_errors);
  if (state.schema.unsupported?.length) host.append(el("p", { class: "size-grid-unsupported", text: `复杂字段暂不支持：${state.schema.unsupported.map(f => f.name || f.id).join("、")}。若字段必填，将阻止创建。` }));
  actions(host, [button("下一步：填写行", async () => {
    if (!state.schema.supported || (state.schema.missing_template_attribute_ids || []).length) return status("请先完成官方模板条件选择并重新读取 schema。", "error");
    if (!(state.schema.row_fields || []).some(f => f.id === "SIZE")) return status("官方字段定义缺少主尺码 SIZE，无法安全建表。", "error");
    if (!nameInput.value.trim()) return status("请填写尺码表名称。", "error");
    state.draftName = nameInput.value.trim();
    state.step = 4; if (!state.rows.length) state.rows = [{ SIZE: "" }];
    try { await ensureDraft(); renderWizard(); } catch (error) { state.step = 3; status(error.message, "error"); }
  }, !canDraft || !state.schema.supported || templateMissing), button("上一步", () => { state.step = 2; renderWizard(); })]);
}
let saveTimer;
let draftWrite = Promise.resolve();
function scheduleSave() { clearTimeout(saveTimer); state.preview = null; saveTimer = setTimeout(() => { void patchDraft().catch(error => status(error.message, "error")); }, 400); }
function parseTsvRows(input, fields) {
  const lines = String(input).replace(/\r/g, "").split("\n").filter(line => line.trim() !== "");
  if (lines.length < 2) throw new Error("TSV 需要字段 ID 表头和至少一行数据。");
  const header = lines.shift().split("\t").map(value => value.trim());
  const byId = new Map(fields.map(field => [field.id, field]));
  if (!header.includes("SIZE") || header.some(key => !byId.has(key)) || new Set(header).size !== header.length) {
    throw new Error("TSV 表头需包含不重复的官方字段 ID，并且必须包含 SIZE。");
  }
  const officialIds = field => new Set((field.values || []).map(value => value.id));
  const parseCell = (field, raw, lineNumber) => {
    const invalid = reason => { throw new Error(`第 ${lineNumber} 行 · ${field.name || field.id}（${field.id}）：${reason}`); };
    if (raw === "") return null;
    if (["number", "integer"].includes(field.value_type)) {
      const value = Number(raw);
      if (!Number.isFinite(value) || (field.value_type === "integer" && !Number.isInteger(value))) invalid("请输入有效数值。");
      return value;
    }
    if (field.value_type === "number_unit") {
      const units = new Set((field.units || []).map(unit => typeof unit === "string" ? unit : unit.id));
      let value; let unit;
      if (raw.trim().startsWith("{")) {
        let parsed;
        try { parsed = JSON.parse(raw); } catch { invalid("number_unit 必须是 JSON 对象或“数值 单位”（例如 82 cm）。"); }
        value = Number(parsed?.value); unit = parsed?.unit;
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)
            || Object.keys(parsed).some(key => !["value", "unit"].includes(key))) invalid("JSON 仅可包含 value 和 unit。");
      } else {
        const match = raw.trim().match(/^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s+(.+)$/);
        if (!match) invalid("请明确填写数值和官方单位，或提供 {\"value\":82,\"unit\":\"cm\"}。");
        value = Number(match[1]); unit = match[2].trim();
      }
      if (!Number.isFinite(value)) invalid("测量值必须是有限数值。");
      if (typeof unit !== "string" || !units.has(unit)) invalid(`单位必须是官方单位：${[...units].join("、") || "未提供"}。`);
      return { value, unit };
    }
    if (["object", "array", "list"].includes(field.value_type)) {
      let parsed;
      try { parsed = JSON.parse(raw); } catch { invalid(`${field.value_type} 字段必须使用有效 JSON。`); }
      if (field.value_type === "object" && (!parsed || typeof parsed !== "object" || Array.isArray(parsed))) invalid("此字段需要 JSON 对象。");
      if (["array", "list"].includes(field.value_type) && !Array.isArray(parsed)) invalid("此字段需要 JSON 数组。");
      if (field.value_type === "list" && (field.multivalued || Array.isArray(parsed))) {
        if (!Array.isArray(parsed) || parsed.some(id => !officialIds(field).has(id))) invalid("请选择 schema 提供的官方 ID 数组。");
      }
      if (field.value_type === "list" && !field.multivalued && !Array.isArray(parsed) && !officialIds(field).has(parsed)) invalid("值必须是 schema 提供的官方 ID。");
      return parsed;
    }
    if (["enum"].includes(field.value_type) && field.values?.length && !officialIds(field).has(raw)) invalid("值必须是 schema 提供的官方 ID。");
    return raw;
  };
  return lines.map((line, rowIndex) => {
    const cells = line.split("\t"); const lineNumber = rowIndex + 2;
    if (cells.length !== header.length) throw new Error(`第 ${lineNumber} 行：TSV 列数与表头不一致，未导入任何行。`);
    const row = {};
    header.forEach((key, index) => { row[key] = parseCell(byId.get(key), cells[index], lineNumber); });
    return row;
  });
}
function rowCell(field, row, rowIndex) {
  const label = field.description_zh || field.name || field.id;
  if (field.read_only || !["text", "string", "number", "integer", "enum", "array", "object", "list", "number_unit"].includes(field.value_type)) {
    return el("div", {}, [el("span", { class: "hint", text: `${label} · 暂不支持此复杂字段` }), el("input", { disabled: true, "aria-label": label })]);
  }
  const id = `sg-row-${rowIndex}-${field.id}`; const values = field.values || [];
  if (["number_unit", "object"].includes(field.value_type) && field.units?.length) {
    const value = row[field.id] || {}; const box = el("div", { class: "size-grid-field" });
    const number = el("input", { type: "number", step: "any", value: value.value ?? "", "aria-label": `${label} 数值` });
    const unitTokens = field.units.map(u => typeof u === "string" ? u : u.id);
    const unit = el("select", { "aria-label": `${label} 单位` }, [el("option", { value: "", text: "选择单位…" }), ...field.units.map(u => el("option", { value: typeof u === "string" ? u : u.id, text: typeof u === "string" ? u : u.name || u.id }))]);
    unit.value = value.unit || (unitTokens.includes("cm") ? "cm" : "");
    const save = () => { const numeric = number.value === "" ? null : Number(number.value);
      row[field.id] = { value: Number.isFinite(numeric) ? numeric : null, unit: unit.value }; scheduleSave(); };
    number.addEventListener("input", save); unit.addEventListener("change", save); box.append(number, unit); return box;
  }
  let control;
  if (values.length && field.multivalued) {
    control = el("select", { id, multiple: true, "aria-label": label }, values.map(v => el("option", { value: v.id, text: v.name || v.id })));
    const selected = Array.isArray(row[field.id]) ? row[field.id] : []; [...control.options].forEach(o => { o.selected = selected.includes(o.value); });
    control.addEventListener("change", () => { row[field.id] = [...control.selectedOptions].map(o => o.value); scheduleSave(); });
  } else if (values.length) {
    control = el("select", { id, "aria-label": label }, [el("option", { value: "", text: "选择官方值…" }), ...values.map(v => el("option", { value: v.id, text: v.name || v.id }))]);
    control.value = row[field.id] || ""; control.addEventListener("change", () => { row[field.id] = control.value; scheduleSave(); });
  } else {
    const numeric = ["number", "integer"].includes(field.value_type);
    control = el("input", { id, type: numeric ? "number" : "text", step: field.value_type === "integer" ? "1" : "any",
      min: field.min_value, max: field.max_value, value: row[field.id] ?? "", "aria-label": label });
    control.addEventListener("input", () => { row[field.id] = numeric && control.value !== "" ? Number(control.value) : control.value; scheduleSave(); });
  }
  const box = el("div", {}, [control]);
  if (field.required) box.append(el("span", { class: "hint", text: "必填" }));
  if (field.units?.length) box.append(el("span", { class: "hint", text: `单位：${field.units.map(u => typeof u === "string" ? u : u.name || u.id).join(" / ")}` }));
  return box;
}
function renderStepFour(host) {
  host.append(el("h3", { text: "第 4 步 · 添加尺码行" }), el("p", { class: "hint", text: "可逐格编辑或粘贴 TSV。首行使用官方字段 ID；系统只接受 schema 返回的字段。未知字段不会被自动翻译或填成胸围。" }));
  const fields = (state.schema.row_fields || []).filter(f => !f.supported_measure_types?.length || !state.measureType || f.supported_measure_types.includes(state.measureType));
  const supportedTypes = new Set(["text", "string", "number", "integer", "enum", "array", "object", "list", "number_unit"]);
  const unsupported = fields.filter(f => !supportedTypes.has(f.value_type));
  if (unsupported.length) host.append(el("p", { class: "size-grid-unsupported", text: `未支持的字段：${unsupported.map(f => `${f.name || f.id}（${f.id}）`).join("、")}。如果官方要求这些字段，预览不会通过。` }));
  const table = el("table", { class: "size-grid-table" });
  const head = el("thead", {}, [el("tr", {}, [el("th", { scope: "col", text: "行" }), ...fields.map(f => el("th", { scope: "col", text: `${f.description_zh || f.name || f.id} · ${f.id}${f.required ? " *" : ""}` })), el("th", { scope: "col", text: "操作" })])]);
  const body = el("tbody");
  state.rows.forEach((row, index) => body.append(el("tr", {}, [el("th", { scope: "row", text: String(index + 1) }), ...fields.map(f => el("td", {}, [rowCell(f, row, index)])),
    el("td", { class: "size-grid-row-actions" }, [button("删除行", () => { state.rows.splice(index, 1); scheduleSave(); renderWizard(); })])] )));
  table.append(head, body); host.append(el("div", { class: "size-grid-table-wrap" }, [table]));
  const tsv = el("textarea", { rows: 4, value: state.tsv, "aria-label": "粘贴尺码行 TSV", placeholder: `${fields.map(f => f.id).join("\t")}\nS\t…` });
  tsv.addEventListener("input", () => { state.tsv = tsv.value; });
  host.append(el("label", { class: "size-grid-field" }, [el("span", { text: "粘贴 TSV（第一行必须是官方字段 ID）" }), tsv]));
  actions(host, [button("导入 TSV", () => {
    try {
      const rows = parseTsvRows(tsv.value, fields);
      state.rows = rows; state.tsv = ""; scheduleSave(); renderWizard(); status(`已导入 ${rows.length} 行；请核对官方值、单位和实际测量数据。`, "success");
    } catch (error) { status(error.message, "error"); }
  }), button("添加一行", () => { state.rows.push({ SIZE: "" }); scheduleSave(); renderWizard(); }),
  button("预览与确认", async () => {
    try { await patchDraft(); state.step = 5; renderWizard(); await runPreview({ save: false }); }
    catch (error) { status(error.message, "error"); }
  }, !canDraft),
  button("上一步", () => { state.step = 3; renderWizard(); })]);
}
function renderIssues(host, issues) {
  if (!Array.isArray(issues) || !issues.length) return;
  const summary = el("div", { class: "size-grid-error-summary", role: "alert" }, [el("strong", { text: "请修正以下行和字段" })]);
  const list = el("ul");
  issues.forEach(issue => {
    const fieldPath = String(issue.field || "");
    const rowMatch = fieldPath.match(/rows?(?:\[|\.)(\d+)/i);
    const fieldMatch = fieldPath.match(/(?:\.|\])([A-Z][A-Z0-9_]+)$/);
    const field = state.schema?.row_fields?.find(f => f.id === (fieldMatch?.[1] || fieldPath));
    const fieldLabel = field?.description_zh || field?.name || field?.id || fieldPath;
    const location = rowMatch ? `第 ${Number(rowMatch[1]) + 1} 行 · ${fieldLabel}` : (fieldLabel || "预览");
    list.append(el("li", { text: `${location}：${issue.message || issue.code || "未通过"}` }));
  });
  summary.append(list); host.append(summary);
}
function renderStepFive(host) {
  host.append(el("h3", { text: "第 5 步 · 预览并确认" }));
  if (!state.draft) { host.append(el("p", { class: "size-grid-status", "data-state": "unknown", text: "服务端草稿尚未保存。" })); actions(host, [button("保存草稿", async () => { await ensureDraft(); renderWizard(); }, !canDraft)]); return; }
  const review = el("dl", { class: "size-grid-review-grid" });
  [["账号", state.draft.channel_account_key], ["官方类目", state.draft.category_id], ["尺码表名称", state.draft.name],
    ["模板条件", templateSummary(state.draft.template_attributes)], ["测量方式", measureTypeLabel(state.draft.measure_type)],
    ["尺码行数", String(state.draft.rows?.length || 0)]].forEach(([label, value]) => review.append(el("dt", { text: label }), el("dd", { text: value })));
  host.append(review);
  const fields = [...new Set((state.draft.rows || []).flatMap(row => Object.keys(row)))];
  const table = el("table", { class: "size-grid-table" });
  table.append(el("thead", {}, [el("tr", {}, fields.map(id => el("th", { scope: "col", text: state.schema?.row_fields?.find(f => f.id === id)?.name || id })))]));
  table.append(el("tbody", {}, (state.draft.rows || []).map(row => el("tr", {}, fields.map(id => {
    const value = row[id];
    return el("td", { text: value && typeof value === "object" && !Array.isArray(value) && value.value != null ? `${value.value} ${value.unit || ""}` : summaryValue(value) });
  })))));
  host.append(el("div", { class: "size-grid-table-wrap" }, [table]));
  if (state.preview) {
    host.append(el("p", { class: "size-grid-status", "data-state": state.preview.valid ? "success" : "error",
      text: state.preview.valid ? "预览通过。确认后将创建官方表并回读实际行 ID。" : "预览没有通过，请按行列提示修正。" }));
    renderIssues(host, state.preview.errors);
  }
  if (state.operation) host.append(el("p", { class: "size-grid-status", "data-state": state.operation.status === "unknown" ? "unknown" : state.operation.status,
    text: ({ pending: "创建请求处理中；不会自动重复提交。", unknown: "结果未知；只允许只读核对，不会再次创建。", succeeded: "尺码表已创建并回读。", failed: "创建失败。请检查状态后决定下一步。" })[state.operation.status] || "状态待确认。" }));
  const controls = [button("重新预览", () => void runPreview(), !canDraft),
    button("确认创建尺码表", () => void publishDraft(), !canPublish || !state.preview?.valid || ["pending", "unknown", "succeeded"].includes(state.operation?.status), "button button-primary"),
    button("返回尺码行", () => { state.step = 4; renderWizard(); })];
  if (["pending", "unknown"].includes(state.operation?.status)) {
    controls.unshift(button("只读刷新状态", () => void refreshOperation()));
    controls.unshift(button("核对创建结果", () => void reconcile(), !canPublish || !state.operation.id));
  }
  actions(host, controls);
}
async function discover() {
  if (!state.account || !state.category) return;
  setBusy(true); status("正在查询当前账号和类目的尺码表…");
  try {
    const result = await api(url(`${API}/search`, { channel_account_key: state.account, category_id: state.category,
      grid_id: state.filterGridId, template_attributes: JSON.stringify(state.template) }));
    state.grids = Array.isArray(result.grids) ? result.grids : [];
    state.managed = await getManaged();
    status(state.grids.length ? `查询完成：${state.grids.length} 张表。` : "查询完成：当前条件没有匹配表。", state.grids.length ? "success" : "empty");
  } catch (error) { state.grids = []; status(error.message, "error"); }
  finally { setBusy(false); if (state.mode === "create") renderWizard(); else renderManagement(); }
}
async function getSchema() {
  if (!state.account || !state.category) return;
  setBusy(true); status("正在读取官方模板字段…");
  try {
    const result = await api(url(`${API}/schema`, { channel_account_key: state.account, category_id: state.category,
      template_attributes: JSON.stringify(state.template) }));
    state.schema = result.schema || result;
    status(state.schema.supported === false || state.schema.enabled === false ? "类目不支持尺码表或不要求创建。" : "官方字段定义已载入。",
      state.schema.supported === false || state.schema.enabled === false ? "unknown" : "success");
  } catch (error) { state.schema = null; status(error.message, "error"); }
  finally { setBusy(false); }
}
async function fetchGrid(id) {
  try {
    const result = await api(url(`${API}/grids/${encodeURIComponent(id)}`, { channel_account_key: state.account,
      category_id: state.category, template_attributes: JSON.stringify(state.template) }));
    return result.grid || result;
  } catch (error) { status(error.message, "error"); return null; }
}
async function loadDraft(id) {
  const result = await api(`${API}/drafts/${encodeURIComponent(id)}`); state.draft = result.draft || result;
  state.account = state.draft.channel_account_key; state.category = state.draft.category_id;
  state.draftName = state.draft.name;
  state.template = state.draft.template_attributes || {}; state.rows = state.draft.rows || [];
  state.measureType = state.draft.measure_type || ""; state.preview = state.draft.preview || null;
  try { state.operation = JSON.parse(sessionStorage.getItem(`commerce-size-grid-operation:${state.draft.id}`) || "null"); } catch { state.operation = null; }
  if (state.draft.latest_creation_operation) rememberOperation(state.draft.latest_creation_operation);
  await getSchema();
}
async function ensureDraft() {
  if (state.draft) return patchDraft();
  if (!canDraft || !state.schema) throw new Error("请先载入官方字段定义并具备编辑权限。");
  const result = await api(`${API}/drafts`, { method: "POST", body: { channel_account_key: state.account,
    category_id: state.category, name: state.draftName || "新尺码表", template_attributes: state.template,
    rows: state.rows, measure_type: state.measureType || null } });
  state.draft = result.draft || result; state.preview = null;
  const next = new URL(location.href); next.searchParams.set("draft_id", state.draft.id); history.replaceState(null, "", next);
  status("草稿已保存到服务端；刷新后可继续。", "success"); return state.draft;
}
async function patchDraft() {
  if (!state.draft || !canDraft) return state.draft;
  clearTimeout(saveTimer);
  const write = draftWrite.then(async () => {
    const result = await api(`${API}/drafts/${encodeURIComponent(state.draft.id)}`, { method: "PATCH", body: {
      expected_version: state.draft.version, name: state.draftName || state.draft.name,
      template_attributes: state.template, rows: state.rows, measure_type: state.measureType || null } });
    state.draft = result.draft || result; state.preview = null; return state.draft;
  });
  draftWrite = write.catch(() => undefined);
  return write;
}
async function runPreview({ save = true } = {}) {
  if (["pending", "unknown", "succeeded"].includes(state.operation?.status)) return;
  try {
    if (save) await patchDraft();
    status("正在校验字段和尺码行…");
    const result = await api(`${API}/drafts/${encodeURIComponent(state.draft.id)}/preview`, { method: "POST", body: { expected_version: state.draft.version } });
    state.draft = result.draft || state.draft;
    state.preview = result.preview || result; renderWizard();
    status(state.preview.valid ? "官方字段预览通过。" : "预览未通过，请修正具体行列。", state.preview.valid ? "success" : "error");
  } catch (error) { status(error.message, "error"); }
}
function newOperationKey() { return crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`; }
function operationStorageKey(operation) {
  if (operation?.kind === "rename") {
    const gridId = operation.grid_id || operation.grid?.grid_id || operation.grid?.id || "unknown";
    return `commerce-size-grid-operation:rename:${gridId}`;
  }
  return `commerce-size-grid-operation:${state.draft?.id || operation?.draft_id || "new"}`;
}
function rememberOperation(operation) {
  if (!operation || typeof operation !== "object") return;
  state.operation = { ...operation, id: operation.id || operation.operation_id || "" };
  try { sessionStorage.setItem(operationStorageKey(state.operation), JSON.stringify(state.operation)); } catch { /* UI still blocks repeat submission */ }
  if (state.operation.id) {
    const next = new URL(location.href); next.searchParams.set("operation_id", state.operation.id);
    history.replaceState(null, "", next);
  }
}
function publisherRows(grid) {
  const id = grid.id || grid.grid_id;
  return { ...grid, grid_id: id, rows: (grid.rows || []).map(row => ({ ...row,
    row_id: row.row_id || row.id, size: row.SIZE ?? row.size ?? "",
    filtrable_size: Array.isArray(row.FILTRABLE_SIZE) ? row.FILTRABLE_SIZE[0] :
      Array.isArray(row.filtrable_size) ? (row.filtrable_size[0]?.name || row.filtrable_size[0]?.id || "") : (row.filtrable_size || "") })) };
}
function summaryValue(value) {
  if (Array.isArray(value)) return value.map(item => summaryValue(item)).filter(Boolean).join(" / ");
  if (value && typeof value === "object") {
    const struct = value.struct;
    if (struct && typeof struct === "object" && struct.number != null) return `${struct.number} ${struct.unit || ""}`.trim();
    return value.name || value.id || JSON.stringify(value);
  }
  return value == null ? "" : String(value);
}
function templateSummary(attributes) {
  const fields = [...(state.schema?.template_attributes || []), ...(state.schema?.filter_fields || [])];
  const byId = new Map(fields.map(field => [field.id, field]));
  return Object.entries(attributes || {}).map(([id, raw]) => {
    const field = byId.get(id); const values = field?.values || [];
    const labels = (Array.isArray(raw) ? raw : [raw]).map(value => {
      const official = values.find(item => item.id === value);
      return official?.name || official?.id || summaryValue(value);
    });
    return `${field?.name || field?.description_zh || id}：${labels.join("、")}`;
  }).join("；") || "—";
}
function measureTypeLabel(value) {
  return ({ BODY_MEASURE: "人体尺寸", CLOTHING_MEASURE: "衣服平铺尺寸" })[value] || value || "—";
}
function draftRowsFromGrid(grid) {
  return (grid.rows || []).map(row => {
    const draft = { SIZE: row.size || "" };
    if (row.filtrable_size?.length) draft.FILTRABLE_SIZE = row.filtrable_size.map(v => v.id || v.name).filter(Boolean);
    for (const [fieldId, raw] of Object.entries(row.measurements || {})) {
      const field = state.schema?.row_fields?.find(f => f.id === fieldId);
      const values = Array.isArray(raw) ? raw : [raw];
      if (field?.value_type === "number_unit" || field?.value_type === "object") {
        const struct = values[0]?.struct || values[0];
        if (struct && typeof struct === "object" && Number.isFinite(Number(struct.number ?? struct.value))) {
          draft[fieldId] = { value: Number(struct.number ?? struct.value), unit: struct.unit || field.units?.[0] || "" };
        } else draft[fieldId] = values[0];
      } else if (field?.multivalued || ["array", "list"].includes(field?.value_type)) {
        draft[fieldId] = values.map(v => v.id || v.name).filter(Boolean);
      } else {
        const value = values[0]; const struct = value?.struct;
        draft[fieldId] = struct?.number ?? value?.id ?? value?.name ?? value ?? "";
      }
    }
    return draft;
  });
}
function renderCreatedGrid(grid) {
  state.createdGrid = grid;
  const host = $("size-grid-content"); host.replaceChildren();
  const card = el("section", { class: "size-grid-step-card" }, [
    el("h2", { text: "尺码表已创建" }),
    el("p", { class: "size-grid-meta" }, [el("span", { text: `尺码表 ID：${grid.grid_id || grid.id || "未知"}` })]),
    el("p", { class: "hint", text: "以下行 ID 来自服务端回读，可用于核对每个尺码与官方行的对应关系。" }),
  ]);
  const measurementIds = [...new Set((grid.rows || []).flatMap(row => Object.keys(row.measurements || {})))];
  const columns = ["row_id", "size", "filtrable_size", ...measurementIds];
  const table = el("table", { class: "size-grid-table" });
  table.append(el("thead", {}, [el("tr", {}, columns.map(id => el("th", {
    scope: "col", text: id === "row_id" ? "真实行 ID" : id === "size" ? "尺码" : id === "filtrable_size" ? "官方筛选尺码" : id,
  })))]));
  table.append(el("tbody", {}, (grid.rows || []).map(row => el("tr", {}, columns.map(id => {
    const value = id === "row_id" ? row.row_id : id === "size" ? row.size
      : id === "filtrable_size" ? row.filtrable_size : row.measurements?.[id];
    return el("td", { text: id === "row_id" && !value ? "缺少回读行 ID" : summaryValue(value) });
  })))));
  card.append(el("div", { class: "size-grid-table-wrap" }, [table]));
  actions(card, [button("查看尺码表", async () => {
    const detail = await fetchGrid(grid.grid_id || grid.id);
    if (detail) renderManagementDetail(detail, null);
  }), button("返回尺码表管理", () => {
    const manage = new URL("/channel/size-grids", location.origin);
    if (state.account) manage.searchParams.set("channel_account_key", state.account);
    if (state.category) manage.searchParams.set("category_id", state.category);
    location.assign(manage.pathname + manage.search);
  })]);
  host.append(card);
}
function renderRelatedProducts(host, grid) {
  if (grid.related_products_visible !== true) {
    host.append(el("section", { class: "size-grid-card" }, [el("h3", { text: "本平台已知关联" }),
      el("p", { class: "hint", text: "当前未提供本平台关联信息；这不代表远端没有其他引用。" })]));
    return;
  }
  const related = grid.related_products && typeof grid.related_products === "object" ? grid.related_products : {};
  const items = Array.isArray(related.items) ? related.items : [];
  const panel = el("section", { class: "size-grid-card" }, [el("h3", { text: "本平台已知关联" }),
    el("p", { class: "hint", text: `仅显示本平台已知的计划引用（${Number.isInteger(related.count) ? related.count : items.length} 项${related.truncated ? "，列表已截断" : ""}）；不代表远端完整清单。` })]);
  if (!items.length) panel.append(el("p", { class: "size-grid-status", "data-state": "empty", text: "当前没有本平台已知的计划关联。" }));
  const list = el("ul", { class: "size-grid-related-list" });
  for (const item of items) {
    if (!item || typeof item !== "object") continue;
    const details = [item.title, item.product_key, item.status].filter(value => typeof value === "string" && value).map(value => el("span", { text: value }));
    const links = [];
    if (typeof item.plan_id === "string" && TOKEN.test(item.plan_id)) links.push(el("a", { href: `/channel/plans/${encodeURIComponent(item.plan_id)}`, text: `计划 ${item.plan_id}` }));
    if (typeof item.product_key === "string" && TOKEN.test(item.product_key)) links.push(el("a", { href: `/products/${encodeURIComponent(item.product_key)}`, text: `商品 ${item.product_key}` }));
    list.append(el("li", {}, [el("div", { class: "size-grid-meta" }, details), ...links]));
  }
  panel.append(list); host.append(panel);
}
async function returnPublisher(rawGrid) {
  const actual = await fetchGrid(rawGrid.id || rawGrid.grid_id) || rawGrid;
  const grid = publisherRows(actual);
  const fallback = localReturnPath(state.returnTo);
  if (!grid.grid_id || !grid.rows.length || grid.rows.some(r => !/^\d+:\d+$/.test(String(r.row_id || "")) || !String(r.row_id).startsWith(`${grid.grid_id}:`))) {
    if (fallback) status("尺码表已创建，但回读缺少完整的真实行 ID；请在发布页重新查询后核对。", "unknown");
    else { renderCreatedGrid(grid); status("尺码表已创建，但回读缺少完整的真实行 ID；请在尺码表管理中核对。", "unknown"); }
    return;
  }
  if (!fallback) { renderCreatedGrid(grid); status("尺码表已创建并回读；已显示官方表 ID 和真实行 ID。", "success"); return; }
  try { sessionStorage.setItem("commerce-size-grid-handoff", JSON.stringify({ account: state.account,
    category: state.category, product: state.product, grid, return_to: state.returnTo })); }
  catch { renderCreatedGrid(grid); status("尺码表已创建，但浏览器无法保存发布回填状态；请在管理页查看并手动核对。", "unknown"); return; }
  status("已保存发布页回填状态，正在返回…", "success");
  try { sessionStorage.removeItem(`commerce-size-grid-operation:${state.draft?.id || "new"}`); } catch { /* no-op */ }
  location.assign(fallback);
}
async function publishDraft() {
  if (!canPublish || !state.preview?.valid || state.busy) return;
  state.busy = true; setBusy(true); status("正在创建尺码表并回读官方结果…");
  const key = newOperationKey();
  try { sessionStorage.setItem(`commerce-size-grid-operation:${state.draft.id}`, JSON.stringify({ id: "", kind: "create", status: "unknown", version: state.draft.version, client_idempotency_key: key })); } catch { /* submission proceeds once; this page blocks a retry */ }
  try {
    const result = await api(`${API}/drafts/${encodeURIComponent(state.draft.id)}/publish`, { method: "POST",
      body: { expected_version: state.draft.version, preview_id: state.preview.preview_id }, key });
    const operation = result.operation || result;
    if (!TOKEN.test(operation.id || operation.operation_id || "") || !["pending", "unknown", "succeeded", "failed"].includes(operation.status)) throw new Error("创建结果不完整。");
    rememberOperation(operation); renderWizard();
    if (state.operation.status === "succeeded" && state.operation.grid) await returnPublisher(state.operation.grid);
    else status(state.operation.status === "unknown" || state.operation.status === "pending" ? "结果待核对；未自动重试创建请求。" : "创建失败。", state.operation.status === "unknown" ? "unknown" : "error");
  } catch (error) {
    const definite = ["unauthorized", "forbidden", "validation_failed", "invalid_state", "version_conflict", "not_found"].includes(error.code);
    if (definite) {
      try { sessionStorage.removeItem(`commerce-size-grid-operation:${state.draft.id}`); } catch { /* no-op */ }
      status(error.message, "error");
    } else {
      rememberOperation({ id: "", kind: "create", status: "unknown", version: state.draft.version, client_idempotency_key: key });
      renderWizard(); status("创建请求未收到确定结果。为防止重复建表，已锁定再次提交；请到尺码表管理中查询并核对。", "unknown");
    }
  }
  finally { state.busy = false; setBusy(false); }
}
async function reconcile() {
  if (!state.operation?.id || !canPublish) return;
  try {
    const result = await api(`${API}/operations/${encodeURIComponent(state.operation.id)}/reconcile`, { method: "POST", body: { expected_version: state.operation.version } });
    rememberOperation(result.operation || result); renderWizard();
    if (state.operation.status === "succeeded" && state.operation.grid && state.operation.kind === "create") await returnPublisher(state.operation.grid);
    else if (state.operation.kind === "rename") {
      if (state.operation.status === "succeeded") { await discover(); status("改名结果已核对并回读。", "success"); }
      else { await renderManagement(); status("只读核对完成；结果仍未确认时不会重发。", "unknown"); }
    } else status("只读核对完成；结果仍未确认时不会重发。", state.operation.status === "unknown" ? "unknown" : "success");
  } catch (error) { status(error.message, "error"); }
}
async function loadOperation(id) {
  const result = await api(`${API}/operations/${encodeURIComponent(id)}`); rememberOperation(result.operation || result);
  if (state.operation.kind === "create" && state.operation.status === "succeeded" && state.operation.grid) await returnPublisher(state.operation.grid);
}
async function refreshOperation() {
  try {
    if (!state.operation?.id && state.draft?.id) {
      await loadDraft(state.draft.id);
      renderWizard();
      if (!state.operation?.id) { status("尚未找到可核对的创建记录；保留提交保护，请稍后刷新状态。", "unknown"); return; }
    }
    if (!state.operation?.id) return;
    const result = await api(`${API}/operations/${encodeURIComponent(state.operation.id)}`);
    rememberOperation(result.operation || result); renderWizard();
    if (state.operation.status === "succeeded" && state.operation.grid && state.operation.kind === "create") await returnPublisher(state.operation.grid);
    else if (state.operation.kind === "rename") {
      if (state.operation.status === "succeeded") { await discover(); status("尺码表改名已确认。", "success"); }
      else { await renderManagement(); status(state.operation.status === "unknown" ? "改名结果仍未知；可尝试只读核对。" : "改名状态已刷新。", state.operation.status === "unknown" ? "unknown" : "success"); }
    }
    else status(state.operation.status === "unknown" ? "结果仍未知；可尝试只读核对。" : "操作状态已刷新。", state.operation.status === "unknown" ? "unknown" : "success");
  } catch (error) { status(error.message, "error"); }
}
async function getManaged() {
  if (!state.account || !state.category) return [];
  const result = await api(url(`${API}/managed`, { channel_account_key: state.account, category_id: state.category }));
  return Array.isArray(result.items) ? result.items : [];
}
async function renderManagement() {
  const host = $("size-grid-content"); host.replaceChildren();
  if (!canDraft) host.append(readonlyNote());
  if (state.operation?.kind === "rename") {
    const operation = state.operation;
    const panel = el("section", { class: "size-grid-card" }, [el("h2", { text: "改名操作状态" }),
      el("p", { class: "size-grid-status", "data-state": operation.status === "unknown" ? "unknown" : operation.status,
        text: ({ pending: "改名请求处理中。", unknown: "改名结果未确认；不会自动重复提交。", succeeded: "改名已回读确认。", failed: "改名失败。" })[operation.status] || "状态待确认。" })]);
    const controls = [button("只读刷新状态", () => void refreshOperation())];
    if (["pending", "unknown"].includes(operation.status)) controls.push(button("核对改名结果", () => void reconcile(), !canPublish || !operation.id));
    actions(panel, controls); host.append(panel);
  }
  const filter = el("section", { class: "size-grid-card" }, [el("h2", { text: "账号与官方类目" }),
    el("p", { class: "hint", text: "本地管理列表按账号和官方类目筛选；远端查询不会自动纳入管理。" })]);
  const fields = el("div", { class: "size-grid-filter" });
  fields.append(selectField("Mercado Libre 账号", state.filterAccount, accountOptions(), value => {
    state.filterAccount = value; state.filterCategory = ""; state.categories = []; state.categorySearchTerm = "";
    setTarget(value, ""); void renderManagement();
  }, "size-grid-filter-account"));
  const categories = state.categories.filter(c => TOKEN.test(c.category_id || "")).map(c => ({ value: c.category_id, label: c.name || c.category_id }));
  if (state.filterCategory && !categories.some(c => c.value === state.filterCategory)) categories.unshift({ value: state.filterCategory, label: `${state.filterCategory} · 当前选择` });
  fields.append(selectField("官方类目", state.filterCategory, categories, value => {
    state.filterCategory = value; setTarget(state.filterAccount, value); void renderManagement();
  }, "size-grid-filter-category"));
  const exactId = el("input", { id: "size-grid-filter-id", value: state.filterGridId, placeholder: "可选：尺码表 ID", "aria-label": "按尺码表筛选" });
  exactId.addEventListener("input", () => { state.filterGridId = exactId.value.trim(); });
  fields.append(el("div", { class: "size-grid-field" }, [el("label", { for: "size-grid-filter-id", text: "尺码表 ID（可选）" }), exactId]));
  filter.append(fields);
  const search = el("input", { id: "size-grid-filter-search", type: "search", value: state.categorySearchTerm, placeholder: "搜索官方类目名称", "aria-label": "搜索官方类目" });
  search.addEventListener("input", () => { state.categorySearchTerm = search.value; });
  actions(filter, [search, button("搜索官方类目", () => void categorySearch(search.value), !state.filterAccount),
    button("查询尺码表", async () => { state.account = state.filterAccount; state.category = state.filterCategory; await discover(); }, !state.filterAccount || !state.filterCategory),
    button("新建尺码表", () => { state.mode = "create"; state.step = 1; state.account = state.filterAccount; state.category = state.filterCategory; state.returnTo = ""; renderWizard(); }, !canDraft)]);
  host.append(filter);
  const resultCard = el("section", { class: "size-grid-card" }, [el("h2", { text: "远端查询结果" })]);
  if (!state.grids.length) resultCard.append(el("p", { class: "size-grid-status", "data-state": "empty", text: "暂无结果。请选择账号和官方类目后查询。" }));
  const managed = state.managed; const byId = new Map(managed.map(m => [m.grid_id || m.id, m]));
  for (const grid of state.grids) {
    const meta = byId.get(grid.grid_id || grid.id);
    const item = el("article", { class: "size-grid-card" }, [el("h3", { text: grid.name || grid.grid_id || grid.id }),
      el("p", { class: "size-grid-meta" }, [el("span", { class: "mono", text: grid.grid_id || grid.id }),
        el("span", { text: `${grid.rows?.length || 0} 行` }),
        el("span", { text: meta ? (meta.enabled === false ? "本地停用" : "本地已管理") : "远端未纳入管理" })])]);
    actions(item, [button("查看详情", async () => { const detail = await fetchGrid(grid.grid_id || grid.id); if (detail) renderManagementDetail(detail, meta); }),
      !meta && canDraft ? button("纳入本地管理", async () => {
        try { await api(`${API}/managed`, { method: "POST", body: { channel_account_key: state.account,
          category_id: state.category, grid_id: grid.grid_id || grid.id } }); status("已纳入本地管理。", "success"); await discover(); }
        catch (error) { status(error.message, "error"); }
      }) : null,
      meta && canDraft ? button(meta.enabled === false ? "本地启用" : "本地停用", async () => {
        try { await api(`${API}/managed/${encodeURIComponent(grid.grid_id || grid.id)}`, { method: "PATCH", body: {
          channel_account_key: state.account, expected_version: meta.version, enabled: meta.enabled === false } });
          status(meta.enabled === false ? "本地管理已启用。" : "本地已停用；现有商品关联保持不变。", "success"); await discover();
        } catch (error) { status(error.message, "error"); }
      }) : null]);
    resultCard.append(item);
  }
  host.append(resultCard);
}
function renderManagementDetail(grid, managed) {
  const host = $("size-grid-content"); host.replaceChildren();
  const card = el("section", { class: "size-grid-card" }, [el("h2", { text: grid.name || grid.grid_id || grid.id }),
    el("p", { class: "size-grid-meta" }, [el("span", { class: "mono", text: grid.grid_id || grid.id }),
      el("span", { text: `${grid.rows?.length || 0} 行` }), el("span", { text: `测量方式：${grid.measure_type || "未标注"}` }),
      el("span", { text: `读取时间：${grid.retrieved_at || "未知"}` })])]);
  const keys = [...new Set((grid.rows || []).flatMap(row => ["row_id", "size", "filtrable_size", ...Object.keys(row.measurements || {})]))];
  const table = el("table", { class: "size-grid-table" });
  table.append(el("thead", {}, [el("tr", {}, keys.map(key => el("th", { scope: "col", text: key })))]));
  const body = el("tbody");
  (grid.rows || []).forEach(row => body.append(el("tr", {}, keys.map(key => el("td", { text: summaryValue(key === "row_id" ? row.row_id : key === "size" ? row.size : key === "filtrable_size" ? row.filtrable_size : row.measurements?.[key]) })))));
  table.append(body); card.append(el("div", { class: "size-grid-table-wrap" }, [table]));
  renderRelatedProducts(card, grid);
  if (state.createdGrid && (state.createdGrid.grid_id || state.createdGrid.id) === (grid.grid_id || grid.id)) {
    actions(card, [button("返回创建结果", () => renderCreatedGrid(state.createdGrid))]);
  }
  if (state.operation?.kind === "rename" && (state.operation.grid_id || state.operation.grid?.grid_id) === (grid.grid_id || grid.id)) {
    card.append(el("p", { class: "size-grid-status", "data-state": state.operation.status === "unknown" ? "unknown" : state.operation.status,
      text: ({ pending: "改名请求处理中。", unknown: "改名结果未确认；不会自动重复提交。", succeeded: "改名已回读确认。", failed: "改名失败。" })[state.operation.status] || "状态待确认。" }));
    const controls = [button("只读刷新状态", () => void refreshOperation())];
    if (["pending", "unknown"].includes(state.operation.status)) controls.push(button("核对改名结果", () => void reconcile(), !canPublish || !state.operation.id));
    actions(card, controls);
  }
  const renameGridId = grid.grid_id || grid.id;
  const name = el("input", { value: state.renameGridId === renameGridId ? state.renameName : (grid.name || ""), "aria-label": "新尺码表名称" });
  name.addEventListener("input", () => { state.renameGridId = renameGridId; state.renameName = name.value; });
  if (canPublish && managed && grid.type === "SPECIFIC") actions(card, [name, button("改名", async () => {
    if (!name.value.trim()) return status("请填写新名称。", "error");
    try {
      const result = await api(`${API}/grids/${encodeURIComponent(grid.grid_id || grid.id)}/rename`, { method: "POST",
        body: { channel_account_key: state.account, expected_remote_fingerprint: grid.remote_fingerprint, new_name: name.value.trim() }, key: newOperationKey() });
      rememberOperation(result.operation || result);
      status(state.operation.status === "succeeded" ? "尺码表已改名并回读。" : "改名结果待核对。", state.operation.status === "succeeded" ? "success" : "unknown");
      if (state.operation.status === "succeeded") await discover(); else renderManagementDetail(grid, managed);
    } catch (error) { status(error.message, "error"); }
  })]);
  if (canDraft) actions(card, [button("复制为新表", async () => {
    resetDraftFlow();
    state.mode = "create"; state.step = 3;
    state.template = Object.fromEntries(Object.entries(grid.filters || {}).map(([key, values]) => {
      const selected = (values || []).map(v => v.id || v.name).filter(Boolean);
      return [key, selected.length === 1 ? selected[0] : selected];
    }));
    state.measureType = grid.measure_type || "";
    await getSchema(); state.rows = draftRowsFromGrid(grid); state.draftName = `${grid.name || "尺码表"} Copia`; renderWizard();
  }), button("返回查询列表", () => renderManagement())]);
  host.append(card);
}
async function init() {
  setBusy(true);
  try {
    await loadLookups();
    if (!state.account && state.accounts.length === 1) state.account = state.accounts[0].channel_account_key;
    state.filterAccount ||= state.account; state.filterCategory ||= state.category;
    if (state.category && !state.categories.some(c => c.category_id === state.category)) state.categories = [{ category_id: state.category, name: `${state.category} · 从发布页带入` }];
    const params = new URL(location.href).searchParams;
    const operationId = params.get("operation_id") || "";
    if (TOKEN.test(params.get("draft_id") || "")) state.mode = "create";
    if (state.mode === "manage") {
      if (operationId && TOKEN.test(operationId)) await loadOperation(operationId);
      await renderManagement();
      if (state.account && state.category) await discover(); else status("请选择账号和官方类目后查询。", "empty");
    } else {
      let standaloneResultShown = false;
      const draftId = params.get("draft_id") || "";
      if (draftId && TOKEN.test(draftId)) {
        await loadDraft(draftId); state.step = 5;
        if (state.operation?.kind === "create" && state.operation.status === "succeeded" && state.operation.grid
            && !localReturnPath(state.returnTo)) {
          await returnPublisher(state.operation.grid); standaloneResultShown = true;
        }
      }
      else if (operationId && TOKEN.test(operationId)) {
        await loadOperation(operationId); state.step = 5;
        standaloneResultShown = state.createdGrid != null;
      }
      else if (state.account && state.category) { state.step = 2; await discover(); }
      if (!standaloneResultShown) renderWizard();
      if (!state.account) status("请选择 Mercado Libre 账号。", "empty");
    }
  } catch (error) { status(error.message, "error"); if (state.mode === "manage") await renderManagement(); else renderWizard(); }
  finally { setBusy(false); }
}
if (root) void init();
