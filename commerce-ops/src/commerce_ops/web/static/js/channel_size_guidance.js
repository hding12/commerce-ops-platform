/* 发布页尺码引导：复用渠道尺码表的查询、草稿、预览、创建与核对 API。 */
const API = "/api/v1/channel/size-grids";
const TOKEN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/;
const DEFINITE_REJECTIONS = new Set(["unauthorized", "forbidden", "validation_failed", "invalid_state", "version_conflict", "revision_conflict", "not_found"]);
const mounted = new WeakMap();
const operationId = operation => operation?.operation_id || operation?.id || "";
const MISSING_REASONS = {
  no_confirmed_source: "商品资料中没有明确依据，请补充后再生成建议。",
  model_omitted: "暂未生成可靠建议，请核对已有资料或手工补充。",
  range_requires_user_choice: "已有资料是范围，但官方字段需要一个数值；请确认适用的测量值。",
  measurement_type_requires_user_choice: "请先选择人体或成衣测量，再生成建议；无需重复录入已有数值。",
  choose_measure_type: "测量类型不一致，请先核对人体、成衣或平铺资料。",
  template_selection_required: "请先选择上方官方模板条件。",
  schema_unsupported: "当前官方规则不支持自动生成，请使用高级设置核对。",
};
const $ = (tag, attrs = {}, children = []) => {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "text") node.textContent = String(value ?? "");
    else if (key === "class") node.className = value;
    else if (["hidden", "disabled", "checked", "required"].includes(key)) node[key] = !!value;
    else if (value != null) node.setAttribute(key, String(value));
  }
  children.filter(Boolean).forEach(child => node.append(child));
  return node;
};
const button = (label, action, disabled = false, primary = false) => {
  const node = $("button", {type: "button", class: `button ${primary ? "button-primary" : "button-ghost"}`, text: label, disabled});
  node.addEventListener("click", action); return node;
};
const key = () => crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`;

async function request(path, {method = "GET", body, idempotencyKey} = {}) {
  const headers = {};
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
    headers["Idempotency-Key"] = idempotencyKey || key();
  }
  let response;
  try { response = await fetch(path, {method, headers, body: body === undefined ? undefined : JSON.stringify(body)}); }
  catch { const error = new Error("连接中断，无法确认结果。请刷新读取状态，不要重复提交。"); error.kind = "unknown"; throw error; }
  let payload;
  try { payload = await response.json(); }
  catch { const error = new Error("服务响应不完整，结果未知。请刷新读取状态，不要重复提交。"); error.kind = "unknown"; throw error; }
  if (!response.ok || payload?.error) {
    const reason = payload?.error?.details?.reason || payload?.error?.code || "";
    const error = new Error(({forbidden: "当前角色没有此操作权限。", unauthorized: "当前登录身份无效，请重新载入页面。", validation_failed: "服务端校验未通过，请按字段提示修正后重试。", invalid_state: "当前状态不允许此操作，请先重新读取。", version_conflict: "草稿版本已变化，已保留输入，请重新载入。", revision_conflict: "商品资料已变化，请先读取最新 Revision。", not_found: "目标记录已不存在，请重新读取。", maintenance_read_only: "系统处于只读维护模式。"})[reason] || "操作未完成，请检查输入或稍后重试。");
    error.code = payload?.error?.code || ""; error.reason = reason;
    error.kind = (DEFINITE_REJECTIONS.has(error.code) || DEFINITE_REJECTIONS.has(reason)) ? "known" : "unknown"; throw error;
  }
  return payload?.data ?? payload;
}
const q = (path, values) => { const p = new URLSearchParams(); for (const [k, v] of Object.entries(values)) if (v != null && v !== "") p.set(k, typeof v === "string" ? v : JSON.stringify(v)); return `${path}?${p}`; };

export function mountChannelSizeGuidance(host, initial, callbacks = {}) {
  if (!host) return;
  const keyNode = document.getElementById("listing-plan") || host;
  let controller = mounted.get(keyNode);
  if (!controller) {
    controller = createController(host, callbacks);
  }
  mounted.set(keyNode, controller);
  controller.update(initial, host);
}

function createController(host, callbacks) {
  let activeHost = host;
  const contextKey = ctx => `commerce-size-guidance:${ctx?.account || ""}:${ctx?.product || ""}:${ctx?.revision || ""}:${ctx?.category || ""}`;
  const state = {ctx: null, signature: "", generation: 0, status: "idle", error: "", measurements: null,
    grids: [], selectedGrid: null, required: false, supported: null, schema: null, template: {}, measureType: "",
    name: "尺码表", rows: [], suggested: null, missing: [], draft: null, preview: null, operation: null,
    choice: "", expanded: false, busy: false, writing: false, saveKey: null, templateSelections: {}, measurementDrafts: {}, rowsEdited: false, draftCreatePending: null, suggestedRowsRaw: [], suggestionConflicts: [], conflictsAcknowledged: false,
    measurementType: "", measurementReason: "补充经用户确认的商品测量资料", measurementPending: null, measurementError: ""};
  const persistKey = () => contextKey(state.ctx);
  const signatureFor = ctx => [ctx?.account, ctx?.product, ctx?.revision, ctx?.category, ctx?.attributes?.GENDER || "",
    ctx?.attributes?.SIZE_GRID_ID || "", ctx?.schemaFingerprint || "", ...(ctx?.skus || []),
    ctx?.evidence?.previewId || "", ...(ctx?.evidence?.approvedIds || []), ctx?.evidence?.heroVersionId || ""].join("|");
  const current = (generation, signature) => generation === state.generation && signature === state.signature;
  const saveForContext = (signature, value) => {
    const [account, product, revision, category] = String(signature).split("|");
    try {
      const storageKey = `commerce-size-guidance:${account || ""}:${product || ""}:${revision || ""}:${category || ""}`;
      const prior = JSON.parse(sessionStorage.getItem(storageKey) || "{}");
      sessionStorage.setItem(storageKey, JSON.stringify({...prior, ...value}));
    } catch { /* current page can still recover by rereading */ }
  };
  const emit = () => callbacks.onRender?.(state);
  function update(ctx, nextHost = host) {
    activeHost = nextHost;
    const signature = signatureFor(ctx);
    state.ctx = ctx || null;
    if (signature !== state.signature) {
      state.signature = signature; state.generation += 1; state.status = "loading"; state.error = "";
      state.measurements = null; state.grids = []; state.selectedGrid = null; state.required = false;
      state.supported = null; state.schema = null; state.suggested = null; state.missing = [];
      state.choice = ""; state.preview = null; state.draft = null; state.operation = null;
      state.measurementError = ""; state.measurementPending = null; state.measurementDrafts = {};
      state.rowsEdited = false; state.draftCreatePending = null; state.suggestedRowsRaw = []; state.suggestionConflicts = []; state.busy = false; state.writing = false;
      restore(); void inspect(state.generation);
    } else render();
  }
  function restore() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(persistKey()) || "null");
      const sameTarget = saved?.signature && saved.signature.split("|").slice(0, 7).join("|") === state.signature.split("|").slice(0, 7).join("|");
      if (sameTarget && TOKEN.test(saved.draftId || "")) state.draft = {id: saved.draftId};
      if (sameTarget && saved?.operation) state.operation = saved.operation;
      if (sameTarget && saved?.draftCreatePending?.key && saved?.draftCreatePending?.body) state.draftCreatePending = saved.draftCreatePending;
      if (sameTarget && saved?.measurementPending?.key && saved?.measurementPending?.records) state.measurementPending = saved.measurementPending;
      if (sameTarget && saved?.measurementDrafts) state.measurementDrafts = saved.measurementDrafts;
      if (sameTarget && saved?.measurementType) state.measurementType = saved.measurementType;
      if (sameTarget && typeof saved?.measurementReason === "string") state.measurementReason = saved.measurementReason;
    } catch { /* page remains usable if browser storage is unavailable */ }
  }
  function persist() {
    try { sessionStorage.setItem(persistKey(), JSON.stringify({signature: state.signature,
      draftId: state.draft?.id || "", operation: state.operation, draftCreatePending: state.draftCreatePending,
      measurementPending: state.measurementPending, measurementDrafts: state.measurementDrafts,
      measurementType: state.measurementType, measurementReason: state.measurementReason})); } catch { /* in-memory controls remain usable */ }
  }
  function render() {
    // The publishing page builds this subtree before attaching it. Rendering an
    // unchanged context must also populate that new, temporarily detached host.
    if (!activeHost) return;
    activeHost.replaceChildren();
    const section = $("section", {class: "size-guidance-card", "aria-label": "尺码表引导"});
    section.append($("h4", {text: "尺码表引导"}));
    if (state.status === "loading") section.append($("p", {class: "hint", role: "status", text: "正在检查尺码要求、已有表和商品测量资料…"}));
    else if (state.status === "error" && !state.measurements) section.append($("p", {class: "size-guidance-error", role: "alert", text: `查询未完成：${state.error}。已保留尺码表 ID 和页面输入，可重试。`}), button("重新读取", () => { state.status = "loading"; void inspect(state.generation); }, state.busy));
    else {
      const selected = state.selectedGrid;
      if (selected && ["complete", "complete-none"].includes(state.status)) {
        section.append($("p", {class: "size-guidance-complete", role: "status", text: `已选择尺码表 ${selected.name || ""} · ${selected.grid_id || selected.id} · ${selected.rows?.length || 0} 行。`}),
          $("details", {}, [$("summary", {text: "查看尺码表行与 SKU 关联"}), $("p", {class: "hint", text: (selected.rows || []).map(r => `${r.size || r.SIZE || "尺码"}（${r.row_id || r.id || "ID 未回读"}）`).join(" · ")})]));
        section.append(button("更换或重新检查", () => { state.choice = "undecided"; state.status = "ready"; state.selectedGrid = null; render(); }));
      } else if (selected && state.status === "needs-matching") {
        section.append($("p", {class: "size-guidance-error", role: "status", text: `已找到尺码表 ${selected.grid_id || selected.id}，但仍有 SKU 未能唯一匹配官方行。请在下方每 SKU 属性中明确选择行 ID；发布页会继续阻止不完整关联。`}));
      } else if (state.choice === "none") {
        section.append($("p", {class: "hint", role: "status", text: "官方类目规则无需尺码表，当前发布可继续。"}));
      } else {
        if (state.ctx?.fixedBundle) section.append($("p", {class: "size-guidance-error", role: "status", text: "固定组合的销售身份不等于实物 SKU；不会把不同组件尺码合成一条整套尺码。只有类目有明确整套表达时，请在高级字段中人工选择。"}));
        section.append($("p", {class: "hint", text: state.required ? "当前类目要求尺码表。优先选择完全匹配的已有表；没有合适表时，可在本页创建。" : "官方类目规则未要求尺码表。确认是否需要复用或创建；不需要时可明确跳过。"}));
        if (state.grids.length) {
          const choices = $("select", {"aria-label": "选择已有尺码表"}, [$("option", {value: "", text: "选择已有尺码表…"})]);
          for (const grid of state.grids) choices.append($("option", {value: grid.grid_id || grid.id, text: `${grid.name || grid.grid_id || grid.id} · ${grid.rows?.length || 0} 行`}));
          choices.addEventListener("change", () => { const grid = state.grids.find(item => (item.grid_id || item.id) === choices.value); if (grid) pickExisting(grid); });
          section.append(choices);
        } else if (!["suggested", "template-required", "schema-ready", "draft", "preview", "operation"].includes(state.status)) {
          section.append($("p", {class: "hint", text: "当前条件没有匹配表。"}));
        }
        if (!state.required) section.append(button("此类目无需尺码表", chooseNoGrid));
        if (state.ctx?.canWrite && !["pending", "unknown"].includes(state.operation?.status)) section.append(button(state.status === "suggested" ? "编辑官方字段草稿" : "在本页创建尺码表", () => { if (!state.schema) void loadSchema(); else { state.status = "schema-ready"; render(); } }, state.busy, true));
      }
      if (state.status === "suggesting" || state.status === "schema" || state.status === "loading") section.append($("p", {class: "hint", role: "status", text: state.status === "suggesting" ? "正在根据所选 SKU、商品事实和已确认测量资料生成草稿建议…" : "正在读取官方字段规则…"}));
      if (state.schema && ["schema-ready", "template-required", "suggested", "draft", "preview", "operation"].includes(state.status)) renderEditor(section);
      if (state.error) section.append($("p", {class: "size-guidance-error", role: "status", text: state.error}));
      if (state.measurements?.records?.length) section.append($("details", {}, [$("summary", {text: `已载入 ${state.measurements.records.length} 条商品尺码与测量记录`}), $("p", {class: "hint", text: state.measurements.records.map(r => `${r.size_label} · ${r.measurement_type} · ${(r.sku_refs || []).join("、")}`).join("；")} )]));
    }
    activeHost.append(section); emit();
  }
  async function inspect(generation) {
    if (!state.ctx?.account || !state.ctx?.product || !state.ctx?.category) return;
    const ctx = {...state.ctx};
    render();
    try {
      const [measurements, grids] = await Promise.all([
        request(`/api/v1/products/${encodeURIComponent(ctx.product)}/size-measurements`),
        request(q(`/api/v1/channel/categories/${encodeURIComponent(ctx.category)}/size-grids`, {
          channel_account_key: ctx.account, ...(ctx.attributes?.GENDER ? {gender: ctx.attributes.GENDER} : {}),
          ...(ctx.attributes?.SIZE_GRID_ID ? {grid_id: ctx.attributes.SIZE_GRID_ID} : {})}))
      ]);
      if (generation !== state.generation || ctx.account !== state.ctx.account || ctx.product !== state.ctx.product || ctx.category !== state.ctx.category) return;
      state.measurements = measurements; state.grids = Array.isArray(grids.grids) ? grids.grids : [];
      state.required = grids.required === true;
      const requested = String(ctx.attributes?.SIZE_GRID_ID || "").trim();
      state.selectedGrid = state.grids.find(grid => (grid.grid_id || grid.id) === requested) || null;
      if (state.selectedGrid && state.selectedGrid.management_enabled !== false) {
        state.choice = "existing";
        state.status = callbacks.onGridSelected?.(state.selectedGrid) === false ? "needs-matching" : "complete";
      } else if (state.selectedGrid && ctx.originalSizeGridId === requested) {
        state.choice = "existing";
        state.status = callbacks.onGridSelected?.(state.selectedGrid) === false ? "needs-matching" : "complete";
      } else {
        state.status = state.required ? "ready" : "complete-none";
        state.choice = state.required ? "undecided" : "none";
        if (!state.required) callbacks.onNoGrid?.();
      }
      if (state.draft?.id) await restoreDraft(generation);
      render();
    } catch (error) {
      if (generation !== state.generation) return;
      state.status = "error"; state.error = error.message || "读取失败"; render();
    }
  }
  async function restoreDraft(generation) {
    const draftId = state.draft?.id;
    if (!draftId) return;
    try {
      const result = await request(`${API}/drafts/${encodeURIComponent(draftId)}`);
      const draft = result.draft || result;
      if (generation !== state.generation || draft.channel_account_key !== state.ctx.account || draft.category_id !== state.ctx.category) return;
      state.draft = draft; state.rows = draft.rows || []; state.template = draft.template_attributes || {};
      state.measureType = draft.measure_type || ""; state.name = draft.name || state.name;
      const schemaResult = await request(q(`${API}/schema`, {channel_account_key: state.ctx.account,
        category_id: state.ctx.category, template_attributes: state.template}));
      if (generation !== state.generation) return;
      state.schema = schemaResult.schema || schemaResult;
      state.status = "draft";
      if (draft.latest_creation_operation) { state.operation = draft.latest_creation_operation; persist(); }
      if (["pending", "unknown"].includes(state.operation?.status)) state.status = "operation";
      if (operationId(state.operation)) await refreshOperation(false);
    } catch (error) { state.error = error.message || "无法恢复服务端草稿"; state.status = "error"; }
  }
  function pickExisting(grid) {
    state.selectedGrid = grid; state.choice = "existing"; state.status = "complete";
    if (callbacks.onGridSelected?.(grid) === false) state.status = "needs-matching";
    render();
  }
  async function loadSchema() {
    const generation = state.generation; const signature = state.signature;
    state.busy = true; state.error = ""; state.status = "schema"; render();
    try {
      const result = await request(q(`${API}/schema`, {channel_account_key: state.ctx.account,
        category_id: state.ctx.category, template_attributes: state.template}));
      if (!current(generation, signature)) return;
      const schema = result.schema || result;
      state.schema = schema; state.supported = schema.supported !== false && schema.enabled !== false;
      state.status = "schema-ready";
      if (!state.supported) state.error = schema.unsupported_reason || "当前类目不支持尺码表。";
    } catch (error) { if (current(generation, signature)) { state.error = error.message || "无法读取官方模板字段。"; state.status = "error"; } }
    finally { if (current(generation, signature)) { state.busy = false; render(); } }
  }
  async function requestSuggestion() {
    if (!state.ctx?.canWrite || !state.ctx.skus?.length) return;
    state.busy = true; state.error = ""; state.status = "suggesting"; render();
    const ctx = {...state.ctx}; const generation = state.generation;
    try {
      const payload = {channel_account_key: ctx.account, product_key: ctx.product,
        expected_revision_id: ctx.revision, category_id: ctx.category,
        template_attributes: state.template, selected_skus: [...ctx.skus]};
      if (["BODY_MEASURE", "CLOTHING_MEASURE"].includes(state.measureType)) {
        payload.confirmed_measure_type = state.measureType;
      }
      if (ctx.evidence?.previewId && ctx.evidence.approvedIds?.length) {
        payload.evidence_preview_id = ctx.evidence.previewId;
        payload.approved_evidence_ids = [...ctx.evidence.approvedIds];
        if (ctx.evidence.heroVersionId) payload.hero_version_id = ctx.evidence.heroVersionId;
      }
      const result = await request("/api/v1/channel/size-grid-guidance/suggest", {method: "POST", body: payload});
      const data = result.data || result;
      if (generation !== state.generation || ctx.account !== state.ctx.account || ctx.product !== state.ctx.product
          || ctx.revision !== state.ctx.revision || ctx.category !== state.ctx.category) return;
      if (data.product_key !== ctx.product || data.revision_id !== ctx.revision || data.category_id !== ctx.category
          || (state.schema?.schema_fingerprint && data.schema_fingerprint !== state.schema.schema_fingerprint)) {
        state.status = "error"; state.error = "建议与当前商品 Revision、类目或官方字段版本不匹配，已丢弃旧结果；请重新读取。"; return;
      }
      state.suggested = data; state.missing = Array.isArray(data.missing) ? data.missing : [];
      state.suggestedRowsRaw = data.suggested_rows || [];
      state.conflictsAcknowledged = false;
      const generatedRows = dedupeSuggestedRows(state.suggestedRowsRaw, state);
      if (!state.rowsEdited) state.rows = generatedRows;
      state.status = "suggested";
      if (data.supported === false && data.missing?.some(item => item.reason === "template_selection_required")) {
        state.status = "template-required"; state.error = "请选择官方模板条件后重新读取建议。";
      } else if (data.supported === false) state.error = "当前类目暂不支持自动建议；可手工填写官方字段。";
    } catch (error) { if (generation === state.generation) { state.status = "error"; state.error = error.message || "建议读取失败；可手动填写。"; } }
    finally { if (generation === state.generation) { state.busy = false; render(); } }
  }
  async function createDraft() {
    if (!state.ctx.canWrite || !state.schema?.supported || !state.rows.length) return;
    const body = state.draftCreatePending?.body || {channel_account_key: state.ctx.account, category_id: state.ctx.category,
      name: state.name.trim() || "尺码表", template_attributes: state.template, rows: state.rows,
      measure_type: state.measureType || null};
    const requestKey = state.draftCreatePending?.key || key();
    const signature = state.signature; const generation = state.generation;
    state.draftCreatePending = {key: requestKey, body, signature}; persist();
    state.writing = true; callbacks.onBusy?.(true);
    state.busy = true; state.error = ""; render();
    try {
      const result = await request(`${API}/drafts`, {method: "POST", body, idempotencyKey: requestKey});
      if (!current(generation, signature)) {
        saveForContext(signature, {signature, draftId: (result.draft || result).id || "", operation: null, draftCreatePending: null});
        return;
      }
      state.draft = result.draft || result; state.preview = null; state.status = "draft"; persist();
      state.draftCreatePending = null; persist();
    } catch (error) { if (current(generation, signature)) {
      state.error = error.message || "无法保存尺码表草稿。"; state.status = "schema-ready";
      if (error.kind === "known") state.draftCreatePending = null;
      persist();
    } }
    finally { state.writing = false; if (current(generation, signature)) { state.busy = false; render(); } callbacks.onBusy?.(false); }
  }
  async function patchDraft() {
    if (!state.draft?.id || !state.ctx.canWrite) return false;
    const generation = state.generation; const signature = state.signature; const draftId = state.draft.id;
    const result = await request(`${API}/drafts/${encodeURIComponent(state.draft.id)}`, {method: "PATCH", body: {
      expected_version: state.draft.version, name: state.name.trim(), template_attributes: state.template,
      rows: state.rows, measure_type: state.measureType || null}});
    if (!current(generation, signature) || state.draft?.id !== draftId) return false;
    state.draft = result.draft || result; state.preview = null; persist(); return true;
  }
  async function preview() {
    if (!state.draft || state.busy) return;
    const generation = state.generation; const signature = state.signature; const draftId = state.draft.id;
    state.busy = true; state.error = ""; render();
    state.writing = true; callbacks.onBusy?.(true);
    try {
      await patchDraft();
      if (!current(generation, signature) || state.draft?.id !== draftId) return;
      const result = await request(`${API}/drafts/${encodeURIComponent(state.draft.id)}/preview`, {method: "POST", body: {expected_version: state.draft.version}});
      if (!current(generation, signature) || state.draft?.id !== draftId) return;
      state.draft = result.draft || state.draft; state.preview = result.preview || result; state.status = "preview";
    } catch (error) { if (current(generation, signature)) { state.error = error.message || "预览失败，输入已保留。"; state.status = "draft"; } }
    finally { state.writing = false; if (current(generation, signature)) { state.busy = false; render(); } callbacks.onBusy?.(false); }
  }
  async function publish() {
    if (!state.ctx.canPublish || !state.preview?.valid || state.operation || state.busy) return;
    const generation = state.generation; const signature = state.signature; const draftId = state.draft.id;
    state.busy = true; state.error = ""; const requestKey = key();
    state.operation = {kind: "create", status: "unknown", id: "", version: state.draft.version, client_idempotency_key: requestKey};
    persist(); state.writing = true; callbacks.onBusy?.(true); render();
    try {
      const result = await request(`${API}/drafts/${encodeURIComponent(state.draft.id)}/publish`, {method: "POST",
        body: {expected_version: state.draft.version, preview_id: state.preview.preview_id}, idempotencyKey: requestKey});
      if (!current(generation, signature) || state.draft?.id !== draftId) {
        saveForContext(signature, {signature, draftId, operation: result.operation || result});
        return;
      }
      state.operation = result.operation || result; state.status = "operation"; persist();
      if (state.operation.status === "succeeded" && state.operation.grid) await finishCreated(state.operation.grid);
    } catch (error) {
      if (!current(generation, signature)) return;
      state.error = error.message || "创建结果未知；请只读核对，不要再次提交。";
      if (error.kind === "known") state.operation = null;
      state.status = error.kind === "known" ? "preview" : "operation"; persist();
    } finally { state.writing = false; if (current(generation, signature)) { state.busy = false; render(); } callbacks.onBusy?.(false); }
  }
  async function refreshOperation(reconcile = false) {
    if (!state.operation) return;
    const generation = state.generation; const signature = state.signature;
    state.busy = true; state.writing = Boolean(reconcile); callbacks.onBusy?.(reconcile); render();
    try {
      let result;
      const id = operationId(state.operation);
      if (id && reconcile && state.ctx.canPublish) result = await request(`${API}/operations/${encodeURIComponent(id)}/reconcile`, {method: "POST", body: {expected_version: state.operation.version}});
      else if (id) result = await request(`${API}/operations/${encodeURIComponent(id)}`);
      else if (state.draft?.id) {
        const draftResult = await request(`${API}/drafts/${encodeURIComponent(state.draft.id)}`);
        const draft = draftResult.draft || draftResult;
        if (draft.latest_creation_operation) result = {operation: draft.latest_creation_operation};
      }
      if (!current(generation, signature)) return;
      if (result) state.operation = result.operation || result;
      persist();
      if (state.operation?.status === "succeeded" && state.operation.grid) await finishCreated(state.operation.grid);
      else state.status = "operation";
    } catch (error) { if (current(generation, signature)) { state.error = error.message || "只读核对未完成。"; state.status = "operation"; } }
    finally { state.writing = false; if (current(generation, signature)) { state.busy = false; render(); } callbacks.onBusy?.(false); }
  }
  async function finishCreated(raw) {
    const generation = state.generation; const signature = state.signature; const ctx = {...state.ctx};
    const id = raw.grid_id || raw.id;
    if (!id) { state.error = "已创建，但回读没有尺码表 ID；请重新查询。"; state.status = "operation"; return; }
    try {
      const result = await request(q(`${API}/grids/${encodeURIComponent(id)}`, {channel_account_key: ctx.account,
        category_id: ctx.category, template_attributes: state.template}));
      if (!current(generation, signature)) { saveForContext(signature, {signature, draftId: state.draft?.id || "", operation: state.operation}); return; }
      const grid = result.grid || result;
      if (!Array.isArray(grid.rows) || grid.rows.some(row => !row.row_id && !row.id)) {
        state.error = "尺码表已创建，但回读缺少真实行 ID；请查询核对后再继续。"; state.status = "operation"; return;
      }
      pickExisting({grid_id: grid.grid_id || grid.id, name: grid.name, rows: grid.rows.map(row => ({...row, row_id: row.row_id || row.id, size: row.SIZE ?? row.size})), management_enabled: true});
    } catch (error) { if (current(generation, signature)) { state.error = `尺码表已创建，但回读失败：${error.message}`; state.status = "operation"; } }
  }
  function chooseNoGrid() { state.choice = "none"; state.status = "complete-none"; callbacks.onNoGrid?.(); render(); }
  function renderEditor(section) {
    const schema = state.schema || {}; const fields = schema.row_fields || [];
    if (schema.supported === false) section.append($("p", {class: "size-guidance-error", role: "status", text: state.error || schema.unsupported_reason || "当前类目暂不支持尺码表。"}));
    if (["template-required", "schema-ready"].includes(state.status)) {
      const templateFields = [...new Map([...(state.suggested?.candidate_template_fields || []), ...(schema.template_attributes || []), ...(schema.filter_fields || [])].map(f => [f.field_id || f.id, f])).values()].filter(f => (f?.field_id || f?.id) && !f.read_only);
      for (const field of templateFields) {
        const id = field.field_id || field.id; const label = $("label", {class: "size-guidance-field"}); label.append($("span", {text: `${field.label || field.name || id}${field.required ? " · 必填" : ""}`}));
        const values = field.allowed_values || field.values || [];
        const control = values.length ? $("select", {"aria-label": field.label || field.name || id, disabled: state.busy}, [$("option", {value: "", text: "请选择…"}), ...values.map(v => $("option", {value: typeof v === "string" ? v : v.id, text: typeof v === "string" ? v : v.name || v.id}))]) : $("input", {value: state.template[id] || "", "aria-label": field.label || field.name || id, disabled: state.busy});
        control.value = state.template[id] || "";
        control.addEventListener("change", () => { state.template[id] = control.value; state.status = "schema-ready"; state.schema = null; state.suggested = null; void loadSchema(); });
        label.append(control); section.append(label);
      }
      const name = $("input", {value: state.name, maxlength: 60, "aria-label": "尺码表名称", disabled: state.busy}); name.addEventListener("input", () => { state.name = name.value; });
      section.append($("label", {class: "size-guidance-field"}, [$("span", {text: "尺码表名称"}), name]));
      const types = schema.supported_measure_types || [];
      if (types.length) {
        const measure = $("select", {"aria-label": "测量方式", disabled: state.busy}, [$("option", {value: "", text: "选择测量方式…"}), ...types.map(v => $("option", {value: v, text: v === "BODY_MEASURE" ? "人体尺寸" : v === "CLOTHING_MEASURE" ? "成衣或平铺尺寸" : v}))]);
        measure.value = state.measureType; measure.addEventListener("change", () => { state.measureType = measure.value; }); section.append(measure);
      }
      if (schema.missing_template_attribute_ids?.length) section.append($("p", {class: "size-guidance-error", role: "status", text: `必须先选择模板条件：${schema.missing_template_attribute_ids.join("、")}`}));
      const measureTypeHint = {body: "人体尺寸", garment: "成衣尺寸", flat: "平铺尺寸"}[state.suggested?.suggested_measure_type];
      if (measureTypeHint) section.append($("p", {class: "hint", role: "status", text: `官方字段建议的测量类型为“${measureTypeHint}”，请在下方明确确认。`}));
      section.append(button("读取商品事实建议", () => void requestSuggestion(), state.busy || !state.ctx?.canWrite || !state.ctx.skus?.length));
      if (state.suggestedRowsRaw.length && state.rowsEdited) section.append(button("明确使用建议替换当前尺码行", () => {
        state.rows = dedupeSuggestedRows(state.suggestedRowsRaw, state); state.rowsEdited = false; state.preview = null; render();
      }, state.busy));
      if (state.suggested) renderRows(section, fields);
      if (!state.suggested && fields.some(f => f.id === "SIZE")) { state.rows = state.rows.length ? state.rows : [{SIZE: ""}]; renderRows(section, fields); }
    }
    if (state.status === "suggested" && state.suggested) renderRows(section, fields);
    for (const conflict of state.suggestionConflicts) section.append($("p", {class: "size-guidance-error", role: "status", text: conflict}));
    if (state.suggestionConflicts.length && !state.conflictsAcknowledged) section.append(button("我已人工拆分并处理上述冲突", () => { state.conflictsAcknowledged = true; render(); }, state.busy || !state.rowsEdited));
    if (["schema-ready", "template-required", "suggested"].includes(state.status)) {
      section.append(button(state.draft ? "保存尺码表草稿" : (state.draftCreatePending ? "使用相同请求恢复草稿" : "保存服务端草稿"), () => void createDraft(), state.busy || !state.ctx?.canWrite || !state.rows.length || (state.suggestionConflicts.length && !state.conflictsAcknowledged)));
    }
    if (["draft", "preview"].includes(state.status) && state.draft) {
      renderRows(section, fields);
      section.append(button("保存更改并校验预览", () => void preview(), state.busy || !state.ctx?.canWrite || (state.suggestionConflicts.length && !state.conflictsAcknowledged), true));
      if (state.preview) section.append($("p", {class: state.preview.valid ? "size-guidance-complete" : "size-guidance-error", role: "status", text: state.preview.valid ? "官方校验预览通过。创建前请再次核对行数据。" : "预览未通过，请按下方行列错误补充。"}));
      for (const issue of state.preview?.issues || state.preview?.errors || []) section.append($("p", {class: "size-guidance-error", text: `${issue.row || ""} ${issue.field_id || issue.field || ""}：${issue.message || issue.reason || "请修正"}`}));
      if (state.preview?.valid) section.append(button("确认创建尺码表", () => void publish(), !state.ctx?.canPublish || state.busy || !!state.operation, true));
    }
    if (state.operation) {
      section.append($("p", {class: "size-guidance-status", role: "status", text: ({pending: "创建请求处理中。", unknown: "创建结果未知；只允许核对，不会重发。", succeeded: "创建已回读确认。", failed: "创建失败，可修改草稿后再预览。"})[state.operation.status] || "创建状态待核对。"}));
      if (["pending", "unknown"].includes(state.operation.status)) section.append(button("只读核对结果", () => void refreshOperation(true), !state.ctx?.canPublish || state.busy));
      section.append(button("刷新状态", () => void refreshOperation(false), state.busy));
    }
  }
  function renderRows(section, fields) {
    const table = $("div", {class: "size-guidance-rows"});
    state.rows.forEach((row, index) => {
      const box = $("fieldset", {class: "size-guidance-row"}, [$("legend", {text: `尺码行 ${index + 1}`} )]);
      for (const field of fields) {
        if (!field?.id) continue;
        const label = $("label", {class: "size-guidance-field"}); label.append($("span", {text: `${field.label || field.name || field.id}${field.required ? " · 必填" : ""}`}));
        let input;
        if (field.allowed_values?.length || field.values?.length) {
          const values = field.allowed_values || field.values.map(v => v.id || v);
          input = $("select", {"aria-label": field.label || field.name || field.id, disabled: state.busy}, [$("option", {value: "", text: "选择官方值…"}), ...values.map(v => $("option", {value: typeof v === "string" ? v : v.id, text: typeof v === "string" ? v : v.name || v.id}))]);
          input.value = row[field.id] || "";
        } else input = $("input", {value: row[field.id] && typeof row[field.id] === "object" ? `${row[field.id].value ?? ""} ${row[field.id].unit || ""}`.trim() : row[field.id] || "", "aria-label": field.label || field.name || field.id, disabled: state.busy});
        input.addEventListener("input", () => { row[field.id] = field.value_type === "number_unit" ? parseNumberUnit(input.value, field) : input.value; state.preview = null; });
        input.addEventListener("input", () => { state.rowsEdited = true; state.conflictsAcknowledged = false; });
        input.addEventListener("change", () => { if (input.tagName === "SELECT") row[field.id] = input.value; state.rowsEdited = true; state.conflictsAcknowledged = false; state.preview = null; });
        label.append(input); box.append(label);
      }
      table.append(box);
    });
    section.append(table);
    if (state.missing.length) section.append($("details", {open: true}, [$("summary", {text: `需要核对的项目（${state.missing.length}）`}), ...state.missing.map(item => {
      const field = (state.suggested?.candidate_fields || []).find(value => value.field_id === item.field_id);
      return $("p", {class: "size-guidance-error", text: `${item.internal_sku || "当前尺码表"} · ${field?.label || item.field_id || "测量类型"}：${MISSING_REASONS[item.reason] || "缺少可确认信息，请核对该字段。"}`});
    })]));
    if (state.suggested?.assumptions?.length) section.append($(
      "details", {}, [$("summary", {text: `建议中的待核实假设（${state.suggested.assumptions.length}）`}), ...state.suggested.assumptions.map(item => $("p", {class: "hint", text: `${item.internal_sku} · ${item.field_id}：${item.reason}`}))]));
    if (state.suggested?.sources?.length) section.append($("p", {class: "hint", text: `建议依据 ${state.suggested.sources.length} 条可核验证据；所有字段仍由你复核，原始描述不会自动发送。`}));
    if (state.missing.length && state.ctx?.canWrite) renderMeasurementEditor(section);
    const add = button("添加尺码行", () => { state.rows.push({SIZE: ""}); render(); }, state.busy); table.append(add);
  }
  function parseNumberUnit(value, field) {
    const match = /^\s*([0-9]+(?:\.[0-9]+)?)\s+([^\s]+)\s*$/.exec(value);
    if (!match) return value;
    const units = field.units || [];
    const unit = units.find(item => (typeof item === "string" ? item : item.id) === match[2]);
    return {value: Number(match[1]), unit: unit ? (typeof unit === "string" ? unit : unit.id) : match[2]};
  }
  function dedupeSuggestedRows(suggestions, targetState = state) {
    const bySize = new Map(); const conflicts = new Set(); const uniqueRows = new Map();
    for (const suggestion of suggestions) {
      const row = {SIZE: suggestion.size_label || "", ...(suggestion.values || {})};
      const identity = String(row.SIZE).trim().toLocaleLowerCase();
      uniqueRows.set(JSON.stringify([identity, row]), row);
      const previous = bySize.get(identity);
      if (!previous) bySize.set(identity, row);
      else if (JSON.stringify(previous) !== JSON.stringify(row)) conflicts.add(row.SIZE || "（空尺码）");
    }
    targetState.suggestionConflicts = [...conflicts].map(size => `不同 SKU 对 ${size} 提出了冲突字段值；所有不同候选行均保留。请手工拆分或修正后明确确认再预览。`);
    return conflicts.size ? [...uniqueRows.values()] : [...bySize.values()];
  }
  function renderMeasurementEditor(section) {
    const fields = new Map((state.suggested?.candidate_fields || []).map(field => [field.field_id, field]));
    const measurable = state.missing.filter(item => {
      const field = fields.get(item.field_id);
      return field && ["number_unit", "number", "integer"].includes(field.value_type);
    });
    const details = $("details", {class: "size-guidance-measurements", ...(state.measurementError || state.measurementPending ? {open: true} : {})}, [
      $("summary", {text: `将缺少的测量事实保存到商品资料（${measurable.length} 项）`}),
      $("p", {class: "hint", text: "只有你补入并确认的数值会写入商品 Revision。官方字段的起点/终点会合并成同一测量维度；单点范围请填写相同数值。原有测量记录全部保留；保存后会刷新商品、主图、包装和历史发布资料。"}),
    ]);
    if (!measurable.length) {
      details.append($("p", {class: "hint", text: "这些缺项没有可安全映射到商品测量字段的数值类型，请在尺码表行中手工填写；商品资料不会自动新增记录。"}));
      section.append(details); return;
    }
    const type = $("select", {"aria-label": "确认测量类型", disabled: state.busy}, [$("option", {value: "", text: "确认测量类型…"}),
      $("option", {value: "body", text: "人体尺寸"}), $("option", {value: "garment", text: "成衣尺寸"}), $("option", {value: "flat", text: "平铺尺寸"})]);
    type.value = state.measurementType;
    type.addEventListener("change", () => { state.measurementType = type.value; persist(); });
    details.append($("label", {class: "size-guidance-field"}, [$("span", {text: "测量类型（必须由你明确确认）"}), type]));
    for (const item of measurable) {
      const field = fields.get(item.field_id); const id = `${item.internal_sku}|${item.field_id}`;
      const row = $("div", {class: "size-guidance-measurement-row"});
      row.append($("strong", {text: `${item.internal_sku} · ${field.label || item.field_id}`}));
      const suggestedSize = state.suggested?.suggested_rows?.find(value => value.internal_sku === item.internal_sku)?.size_label || "";
      state.measurementDrafts[id] ||= {};
      state.measurementDrafts[id].size_label ??= suggestedSize;
      const sizeLabel = $("input", {value: state.measurementDrafts[id].size_label, maxlength: 80, placeholder: "例如 M", "aria-label": `${item.internal_sku} 真实尺码名称`, disabled: state.busy});
      sizeLabel.addEventListener("input", () => { state.measurementDrafts[id] ||= {}; state.measurementDrafts[id].size_label = sizeLabel.value.trim(); persist(); });
      row.append($("label", {class: "size-guidance-field"}, [$("span", {text: "真实尺码名称"}), sizeLabel]));
      const range = rangePart(item.field_id);
      if (range) {
        const value = $("input", {type: "text", inputmode: "decimal", value: state.measurementDrafts[id]?.value || "", placeholder: "填写已确认数值", "aria-label": `${item.internal_sku} ${field.label || item.field_id} ${range === "minimum" ? "下限" : "上限"}`, disabled: state.busy});
        value.addEventListener("input", () => { state.measurementDrafts[id] ||= {}; state.measurementDrafts[id].value = value.value.trim(); persist(); });
        row.append($("label", {class: "size-guidance-field"}, [$("span", {text: range === "minimum" ? "下限数值" : "上限数值"}), value]));
      } else {
        const minimum = $("input", {type: "text", inputmode: "decimal", value: state.measurementDrafts[id]?.minimum || "", placeholder: "填写已确认下限", "aria-label": `${item.internal_sku} ${field.label || item.field_id} 测量下限`, disabled: state.busy});
        minimum.addEventListener("input", () => { state.measurementDrafts[id] ||= {}; state.measurementDrafts[id].minimum = minimum.value.trim(); persist(); });
        const maximum = $("input", {type: "text", inputmode: "decimal", value: state.measurementDrafts[id]?.maximum || "", placeholder: "填写已确认上限", "aria-label": `${item.internal_sku} ${field.label || item.field_id} 测量上限`, disabled: state.busy});
        maximum.addEventListener("input", () => { state.measurementDrafts[id] ||= {}; state.measurementDrafts[id].maximum = maximum.value.trim(); persist(); });
        row.append($("label", {class: "size-guidance-field"}, [$("span", {text: "测量下限"}), minimum]), $("label", {class: "size-guidance-field"}, [$("span", {text: "测量上限（单点填写相同数值）"}), maximum]));
      }
      const unit = $("select", {"aria-label": "测量单位", disabled: state.busy}, ["cm", "mm", "in"].map(value => $("option", {value, text: value})));
      unit.value = state.measurementDrafts[id]?.unit || "cm";
      unit.addEventListener("change", () => { state.measurementDrafts[id] ||= {}; state.measurementDrafts[id].unit = unit.value; persist(); });
      row.append(unit); details.append(row);
    }
    const reason = $("input", {value: state.measurementReason, maxlength: 2000, "aria-label": "测量资料修改理由", disabled: state.busy});
    reason.addEventListener("input", () => { state.measurementReason = reason.value; persist(); });
    details.append($("label", {class: "size-guidance-field"}, [$("span", {text: "修改理由"}), reason]));
    if (state.measurementError) details.append($("p", {class: "size-guidance-error", role: "status", text: state.measurementError}));
    if (state.measurementPending) details.append($("p", {class: "size-guidance-error", role: "status", text: "保存结果未知。草稿和输入已保留；可读取最新 Revision，或使用同一请求键和内容安全重试。"}));
    const saveMeasurementsButton = button(state.measurementPending ? "使用相同请求重试" : "确认并保存商品尺码资料", () => void saveMeasurements(measurable), state.busy || !state.ctx.canWrite || !state.measurementType || !reason.value.trim(), true);
    const updateSaveEnabled = () => { saveMeasurementsButton.disabled = state.busy || !state.ctx.canWrite || !state.measurementType || !state.measurementReason.trim(); };
    type.addEventListener("change", updateSaveEnabled);
    reason.addEventListener("input", updateSaveEnabled);
    details.append(saveMeasurementsButton);
    if (state.measurementPending) details.append(button("重新读取商品资料", () => void refreshMeasurements(), state.busy));
    section.append(details);
  }
  function numeric(value) { return /^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/.test(value) && Number(value) > 0; }
  function rangePart(fieldId) {
    const match = /(?:^|_)(FROM|MIN|MINIMUM|DESDE|TO|MAX|MAXIMUM|HASTA)$/.exec(String(fieldId || "").toUpperCase());
    if (!match) return "";
    return ["FROM", "MIN", "MINIMUM", "DESDE"].includes(match[1]) ? "minimum" : "maximum";
  }
  function measurementDimension(fieldId) {
    const base = String(fieldId || "").toLowerCase().replace(/_(?:from|min|minimum|desde|to|max|maximum|hasta)$/, "");
    return base.replace(/[^a-z0-9_]/g, "_").replace(/^[^a-z]+/, "custom_").slice(0, 64);
  }
  function measurementLabel(field) {
    return String(field?.label || field?.field_id || "").trim().replace(/\s+(?:from|min(?:imum)?|desde|to|max(?:imum)?|hasta)$/i, "").slice(0, 120);
  }
  async function saveMeasurements(items) {
    if (!state.ctx.canWrite || !state.measurementType || !state.measurementReason.trim()) return;
    const valuesBySku = new Map();
    for (const item of items) {
      const field = (state.suggested?.candidate_fields || []).find(value => value.field_id === item.field_id);
      const draft = state.measurementDrafts[`${item.internal_sku}|${item.field_id}`] || {};
      const part = rangePart(item.field_id);
      let minimum = draft.minimum; let maximum = draft.maximum;
      if (part) {
        if (!numeric(draft.value)) { state.measurementError = `请填写 ${item.internal_sku} · ${field?.label || item.field_id} 的有效正数。`; render(); return; }
        minimum = part === "minimum" ? draft.value : null;
        maximum = part === "maximum" ? draft.value : null;
      } else if (!numeric(minimum) || !numeric(maximum) || Number(minimum) > Number(maximum)) {
        state.measurementError = `请填写 ${item.internal_sku} · ${field?.label || item.field_id} 有效且下限不大于上限的数值；单点测量两处填写相同值。`; render(); return;
      }
      const dimension = measurementDimension(item.field_id);
      if (!/^[a-z][a-z0-9_]{0,63}$/.test(dimension)) { state.measurementError = `官方字段 ${item.field_id} 无法映射为测量维度，请在尺码表草稿中手工填写。`; render(); return; }
      const labelEs = measurementLabel(field);
      if (!labelEs || labelEs.length > 120) { state.measurementError = `官方字段 ${item.field_id} 没有可用的西语名称，无法保存商品测量。`; render(); return; }
      const entry = valuesBySku.get(item.internal_sku) || {size_label: String(draft.size_label || "").trim(), values: []};
      if (!entry.size_label) { state.measurementError = `请填写 ${item.internal_sku} 对应的真实尺码名称。`; render(); return; }
      let value = entry.values.find(candidate => candidate.dimension === dimension);
      if (!value) { value = {dimension, label_es: labelEs, unit: draft.unit || "cm", minimum: null, maximum: null}; entry.values.push(value); }
      if (value.unit !== (draft.unit || "cm")) { state.measurementError = `同一测量维度 ${dimension} 的单位必须相同。`; render(); return; }
      if (minimum !== null && minimum !== undefined) value.minimum = minimum;
      if (maximum !== null && maximum !== undefined) value.maximum = maximum;
      valuesBySku.set(item.internal_sku, entry);
    }
    for (const row of valuesBySku.values()) for (const value of row.values) {
      if (value.minimum == null) value.minimum = value.maximum;
      if (value.maximum == null) value.maximum = value.minimum;
      if (!numeric(value.minimum) || !numeric(value.maximum) || Number(value.minimum) > Number(value.maximum)) {
        state.measurementError = `测量范围 ${value.dimension} 的下限不得大于上限。`; render(); return;
      }
    }
    const newRecords = [...valuesBySku.entries()].map(([sku, row]) => ({record_key: `size-guidance-${key()}`,
      sku_refs: [sku], size_label: row.size_label, measurement_type: state.measurementType, values: row.values}));
    const records = [...(state.measurements?.records || []), ...newRecords];
    const pending = state.measurementPending || {key: key(), expectedRevision: state.measurements.revision_id, records, reason: state.measurementReason.trim(), signature: state.signature};
    state.measurementPending = pending; state.busy = true; state.writing = true; state.measurementError = ""; persist(); callbacks.onBusy?.(true); render();
    const generation = state.generation; const signature = state.signature; const product = state.ctx.product;
    try {
      const result = await request(`/api/v1/products/${encodeURIComponent(product)}/size-measurements`, {method: "POST",
        body: {expected_revision_id: pending.expectedRevision, records: pending.records, change_reason: pending.reason}, idempotencyKey: pending.key});
      if (!current(generation, signature)) {
        saveForContext(signature, {signature, draftId: "", operation: null, measurementPending: null, measurementSavedRevision: result.revision_id});
        return;
      }
      state.measurementPending = null; persist();
      try {
        await callbacks.onRevisionChanged?.(result.revision_id, result.records || pending.records);
        if (!current(generation, signature)) return;
        const nextContext = {...state.ctx, revision: result.revision_id};
        state.busy = false;
        update(nextContext, activeHost);
        state.measurementError = "商品测量资料已保存为新 Revision；商品上下文正在刷新，请重新核对尺码建议和渠道内容。";
      } catch (refreshError) {
        state.measurementError = `商品测量资料已保存为新 Revision ${result.revision_id}，但商品上下文刷新未完成。不要重复保存；请重新读取最新资料。${refreshError?.message || ""}`;
        state.measurements = null; state.status = "error"; persist();
      }
    } catch (error) {
      if (!current(generation, signature)) return;
      if (error.kind === "known") {
        state.measurementError = error.reason === "revision_conflict" ? "商品 Revision 已变化，输入仍保留。刷新后重新核对，再确认保存。" : (error.message || "保存失败，输入仍保留。");
        if (error.reason === "revision_conflict") state.measurements = null;
        if (error.reason === "revision_conflict") state.measurementPending = null;
      } else state.measurementError = error.message || "保存结果未知；保留相同请求供安全重试。";
      persist();
    } finally { state.writing = false; if (current(generation, signature)) { state.busy = false; render(); } callbacks.onBusy?.(false); }
  }
  async function refreshMeasurements() {
    const generation = state.generation; const signature = state.signature;
    const product = state.ctx?.product;
    if (!product) return;
    state.busy = true; render();
    try {
      const measurements = await request(`/api/v1/products/${encodeURIComponent(product)}/size-measurements`);
      if (!current(generation, signature)) return;
      state.measurements = measurements;
      if (measurements.revision_id !== state.ctx.revision) {
        state.measurementPending = null;
        state.measurementError = `商品资料已变化至 Revision ${measurements.revision_id}；正在重新载入商品上下文。`;
        await callbacks.onRevisionChanged?.(measurements.revision_id, measurements.records || []);
        if (!current(generation, signature)) return;
        const nextContext = {...state.ctx, revision: measurements.revision_id};
        state.busy = false;
        update(nextContext, activeHost);
        state.measurementError = "商品上下文已刷新；请重新核对尺码建议和渠道内容。";
        persist();
      } else {
        state.measurementPending = null; state.measurementError = "已读取最新商品资料；请核对输入后重新确认保存。";
      }
      persist();
    } catch (error) { if (current(generation, signature)) state.measurementError = error.message || "读取最新资料失败。"; }
    finally { if (current(generation, signature)) { state.busy = false; render(); } }
  }
  return {update};
}
