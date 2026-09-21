/* Shared, accessible Style/Variant editor. All writes are explicit callbacks. */
// randomUUID requires a secure context; getRandomValues also works on HTTP.
export function createSubmissionKey() {
  const random = globalThis.crypto;
  if (typeof random?.randomUUID === "function") return random.randomUUID();
  if (typeof random?.getRandomValues !== "function") throw new Error("浏览器不支持安全随机数，请更新浏览器后重试。");
  const bytes = random.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
}
export function normalizedName(value) {
  return String(value || "").normalize("NFKC").trim().replace(/\s+/gu, " ").toLocaleLowerCase("es").replace(/ß/g, "ss").replace(/ς/g, "σ");
}
export function duplicateName(value, names = []) {
  const key = normalizedName(value);
  return !!key && names.some((name) => normalizedName(name) === key);
}
function node(tag, text, cls) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}
function button(text, cls = "button button-ghost") {
  const item = node("button", text, cls); item.type = "button"; return item;
}
function field(label, input, hint) {
  const wrap = node("label", null, "structure-field");
  wrap.append(node("span", label), input);
  if (hint) wrap.append(node("small", hint, "muted"));
  return wrap;
}
function textInput(value = "") {
  const input = node("input"); input.type = "text"; input.value = value; input.maxLength = 160; return input;
}
export function structureError(payload) {
  const reason = payload?.error?.details?.reason || "";
  const messages = {
    duplicate_style_name: "这个商品已有同名款式，请修改名称。",
    duplicate_variant_name: "这个款式已有同名变体，请修改名称。",
    duplicate_identity: "相同款式、颜色和尺码的变体已存在，请使用已有变体。",
    multiple_styles_not_allowed: "此商品类型只允许一个款式，请在已有款式中新增变体。",
    archived: "请先恢复已归档的款式，再新增变体。",
    duplicate_variant_identity: "相同款式、颜色和尺码的变体已存在，请使用已有变体。",
    revision_chain_mismatch: "商品已被更新。已保留输入，请关闭面板并刷新商品后重新确认。",
    revision_conflict: "商品已被更新。已保留输入，请刷新商品后重新确认。",
    version_conflict: "审核稿已被更新。已保留输入，请刷新后重新确认。",
    maintenance_read_only: "系统暂为只读，请联系管理员开启写入。",
    media_required: "请选择主图和详情图后再创建。",
    name_suggestion_failed: "暂时无法生成名称，已保留输入，可以手动填写。",
  };
  if (messages[reason]) return messages[reason];
  const http = String(reason).match(/provider_http_(\d{3})/);
  if (http) return `图片识别请求失败（HTTP ${http[1]}），可以先手动填写名称。`;
  if (payload?.error?.code === "forbidden") return "当前操作未获授权，请确认登录权限或刷新页面后重试。";
  if (payload?.error?.code === "conflict") return "内容有冲突，输入已保留。请检查名称、颜色尺码或刷新后的版本。";
  return "操作未完成，输入已保留。请检查必填内容后重试。";
}
export async function structureFetch(path, {method = "GET", body, idempotency} = {}) {
  const headers = {};
  if (method !== "GET") {
    headers["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
    headers["Idempotency-Key"] = idempotency || createSubmissionKey();
    if (!(body instanceof FormData)) headers["Content-Type"] = "application/json";
  }
  let response;
  try { response = await fetch(path, {method, headers, body: body instanceof FormData ? body : body === undefined ? undefined : JSON.stringify(body)}); }
  catch { throw new Error("无法连接服务，输入已保留，请检查网络后重试。"); }
  let payload; try { payload = await response.json(); } catch { payload = null; }
  if (!response.ok || payload?.error) throw new Error(structureError(payload));
  return payload?.data ?? payload;
}

export function openStructureEditor(config) {
  if (document.querySelector("dialog.structure-editor")) return null;
  const previousFocus = document.activeElement;
  const isStyle = config.kind === "style";
  const dialog = node("dialog", null, "structure-editor");
  dialog.setAttribute("aria-labelledby", "structure-editor-title");
  const form = node("form"); form.noValidate = true;
  const header = node("header", null, "structure-editor-head");
  const titleBox = node("div");
  titleBox.append(node("p", "款式与变体", "structure-eyebrow"));
  const title = node("h2", config.title || (isStyle ? "新增款式" : "新增变体")); title.id = "structure-editor-title";
  titleBox.append(title, node("p", "看图确认名称，保存前仍可修改。", "muted"));
  const close = button("关闭"); close.setAttribute("aria-label", "关闭新增面板");
  header.append(titleBox, close);
  const content = node("div", null, "structure-editor-body");
  const imageSection = node("section", null, "structure-images");
  const imageHead = node("div", null, "structure-image-head");
  imageHead.append(node("h3", "选择参考图片"));
  const count = node("span", "已选 0 张", "muted"); imageHead.append(count);
  imageSection.append(imageHead, node("p", config.mediaHint || "第一张选中的图片作为主图，所选图片同时用于详情图。", "muted"));
  const grid = node("div", null, "structure-image-grid"); imageSection.append(grid);
  const upload = node("input"); upload.type = "file"; upload.accept = "image/jpeg,image/png,image/webp"; upload.multiple = true; upload.hidden = true;
  const uploadButton = button("上传新图片");
  if (config.onUpload) {imageHead.append(uploadButton);imageSection.append(upload);}
  const editor = node("section", null, "structure-fields");
  const styleSelect = node("select");
  for (const style of config.styles || []) {
    const option = node("option", style.name); option.value = style.id; option.disabled = style.status === "archived"; styleSelect.append(option);
  }
  styleSelect.value = config.styleId || styleSelect.options[0]?.value || "";
  styleSelect.disabled = !!config.lockStyle;
  if (!isStyle) editor.append(field("所属款式", styleSelect));
  const name = textInput(config.name); name.required = true; name.maxLength = 120; name.autocomplete = "off";
  const nameError = node("small", null, "structure-field-error"); nameError.id = "structure-name-error";
  name.setAttribute("aria-describedby", nameError.id);
  editor.append(field((isStyle ? "款式名称" : "变体名称") + "（西语） *", name), nameError);
  const suggest = button("根据图片推荐名称", "button button-secondary");
  const aiNote = node("p", "建议仅供确认，不会自动创建。", "muted"); aiNote.setAttribute("aria-live", "polite");
  if (config.onSuggest) editor.append(suggest, aiNote);
  const variantName = textInput();
  if (isStyle && config.withInitialVariant) {
    variantName.required = true; variantName.maxLength = 120;
    editor.append(field("首个变体名称（西语） *", variantName, "新款式与首个变体一起保存。"));
  }
  const dimensionInputs = {};
  for (const spec of config.dimensions || []) {
    const input = textInput(); input.required = !!spec.required;
    const list = node("datalist"); list.id = `structure-dim-${spec.key}`;
    for (const item of spec.options || []) list.append(node("option", null));
    [...list.children].forEach((option, index) => { option.value = spec.options[index].label || spec.options[index]; });
    input.setAttribute("list", list.id);
    editor.append(field(spec.label + (spec.required ? " *" : ""), input, spec.hint || "选择已有值，或输入真实的西语值。"), list);
    dimensionInputs[spec.key] = input;
  }
  const fieldInputs = {};
  for (const spec of config.fields || []) {
    const choices = spec.type === "boolean" ? [{value:"true",label:"是"},{value:"false",label:"否"}] : spec.options || [];
    const input = choices.length ? node("select") : textInput(spec.value || "");
    if (choices.length) {
      if (spec.type === "multi_enum") input.multiple = true;
      else { const empty = node("option", "请选择"); empty.value = ""; input.append(empty); }
      for (const option of choices) { const item = node("option", option.label || option.value || option); item.value = option.value ?? option; input.append(item); }
      input.value = spec.value ?? "";
    }
    input.required = !!spec.required;
    let read = () => input.value;
    if (spec.type === "multi_enum") read = () => [...input.selectedOptions].map(o=>o.value);
    if (["integer","decimal","measurement","duration","range"].includes(spec.type)) {input.type="number";input.step=spec.type==="integer" ? "1" : "any";}
    if (["measurement","duration","range"].includes(spec.type)) {
      const group = node("div",null,"structure-measure");
      group.append(input);
      const maximum = textInput();maximum.type="number";maximum.step="any";maximum.required=!!spec.required;
      if(spec.type === "range"){ input.placeholder="最小值";maximum.placeholder="最大值";group.append(maximum); }
      const unit = node("select"); unit.setAttribute("aria-label",spec.label+"单位");
      for(const value of spec.units || []){const option=node("option",value);option.value=value;unit.append(option);}
      unit.value=spec.unit || "";group.append(unit);
      read = () => !input.value && !maximum.value ? "" : spec.type === "range" ? {minimum:input.value,maximum:maximum.value,unit:unit.value} : {amount:input.value,unit:unit.value};
      editor.append(field(spec.label + (spec.required ? " *" : ""),group,spec.hint));
    } else editor.append(field(spec.label + (spec.required ? " *" : ""), input, spec.hint));
    fieldInputs[spec.key] = read;
  }
  if (config.note) editor.append(node("p", config.note, "structure-notice"));
  const error = node("p", null, "alert alert-error"); error.hidden = true; error.setAttribute("role", "alert");
  content.append(imageSection, editor);
  const footer = node("footer", null, "structure-editor-foot");
  const cancel = button("取消"); const save = button(config.submitLabel || "确认创建", "button button-primary"); save.type = "submit";
  footer.append(cancel, save); form.append(header, content, error, footer); dialog.append(form); document.body.append(dialog);
  let media = [...(config.media || [])], selected = [...(config.selectedMediaIds || [])], busy = false, aiBusy = false, closed = false, editEpoch = 0, aiEpoch = 0;
  let submissionKey = createSubmissionKey(), submissionSignature = "";
  const getValues = () => ({name_es: name.value.trim(), style_id: styleSelect.value, variant_name: variantName.value.trim(), media_ids: [...selected], dimensions: Object.fromEntries(Object.entries(dimensionInputs).map(([key, input]) => [key, input.value.trim()])), fields: Object.fromEntries(Object.entries(fieldInputs).map(([key, read]) => [key, read()]).filter(([,value])=>value!=="" && (!Array.isArray(value) || value.length)))});
  function showError(message) { error.textContent = message; error.hidden = false; }
  function validateName() {
    const names = isStyle ? (config.styles || []).map((s) => s.name) : (config.styles || []).find((s) => s.id === styleSelect.value)?.variantNames || [];
    const duplicate = duplicateName(name.value, names);
    nameError.textContent = duplicate ? "名称已存在，请换一个名称；已有归档项应恢复使用。" : "";
    name.setAttribute("aria-invalid", duplicate ? "true" : "false");
    return !duplicate;
  }
  function setBusy(value) { busy = value; form.setAttribute("aria-busy", String(value)); for (const item of form.querySelectorAll("input,select,button")) item.disabled = value; styleSelect.disabled = value || !!config.lockStyle; suggest.disabled = value || aiBusy || !selected.length; save.textContent = value ? "正在保存…" : config.submitLabel || "确认创建"; }
  function renderMedia() {
    grid.replaceChildren();
    count.textContent = `已选 ${selected.length} 张`;
    if (!media.length) grid.append(node("p", "暂无图片。可上传图片，也可以先手动填写名称。", "structure-empty"));
    for (const item of media) {
      const tile = button("", "structure-image-choice"); const position = selected.indexOf(item.id);
      tile.setAttribute("aria-pressed", position >= 0 ? "true" : "false");
      tile.setAttribute("aria-label", `${item.name || "图片"}${position >= 0 ? `，已选第 ${position + 1} 张` : ""}`);
      const img = node("img"); img.alt = item.name || "参考图片"; img.loading = "lazy";
      if (typeof item.url === "string" && item.url.startsWith("/api/") && !item.url.includes("\\")) img.src = item.url;
      tile.append(img, node("span", position < 0 ? item.name || "选择" : position === 0 ? `1 · ${config.primaryRoleLabel || "主图"}` : `${position + 1} · 详情图`, "structure-image-caption"));
      tile.addEventListener("click", () => { if (busy) return; selected = position < 0 ? [...selected, item.id] : selected.filter((id) => id !== item.id); aiEpoch++; renderMedia(); });
      grid.append(tile);
    }
    suggest.disabled = busy || aiBusy || !selected.length;
  }
  function finish(result) { closed = true; aiEpoch++; dialog.close(); dialog.remove(); previousFocus?.focus(); config.onClose?.(result); }
  function cancelEditor() { if (busy) return; finish(null); }
  close.addEventListener("click", cancelEditor); cancel.addEventListener("click", cancelEditor);
  dialog.addEventListener("cancel", (event) => { event.preventDefault(); cancelEditor(); });
  name.addEventListener("input", () => { editEpoch++; validateName(); });
  styleSelect.addEventListener("change", () => { aiEpoch++; validateName(); });
  suggest.addEventListener("click", async () => {
    if (busy || aiBusy || !selected.length) return;
    aiBusy = true; suggest.disabled = true; suggest.textContent = "正在识别图片…";
    const epoch = ++aiEpoch, edits = editEpoch, initialVariantValue = variantName.value; aiNote.textContent = "正在生成建议，你仍可手动填写名称。";
    try {
      const result = await config.onSuggest(getValues());
      if (closed || epoch !== aiEpoch) return;
      if (edits !== editEpoch) { aiNote.textContent = `新建议：${result.name_es}。已保留你正在编辑的名称。`; return; }
      name.value = result.name_es || ""; validateName();
      if (config.withInitialVariant && variantName.value === initialVariantValue && result.variant_name_es) variantName.value = result.variant_name_es;
      aiNote.textContent = result.explanation_zh || "建议已填写，请核对后确认创建。";
      name.focus();
    } catch (err) { if (!closed && epoch === aiEpoch) aiNote.textContent = err.message || "识别失败，可手动填写名称。"; }
    finally { aiBusy = false; if (!closed) { suggest.textContent = "根据图片推荐名称"; suggest.disabled = busy || !selected.length; } }
  });
  uploadButton.addEventListener("click", () => upload.click());
  upload.addEventListener("change", async () => {
    if (!upload.files.length || busy) return;
    setBusy(true); error.hidden = true;
    try {
      const result = await config.onUpload([...upload.files]);
      const added = Array.isArray(result) ? result : result.items || [];
      if (result.warning) showError(result.warning);
      for (const item of added) { if (!media.some((entry) => entry.id === item.id)) media.push(item); if (!selected.includes(item.id)) selected.push(item.id); }
      aiEpoch++; renderMedia();
    } catch (err) { showError(err.message); }
    finally { upload.value = ""; setBusy(false); }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault(); if (busy) return;
    error.hidden = true;
    if (!validateName()) { name.focus(); return; }
    if (!form.reportValidity()) return;
    if (config.requireMedia && !selected.length) { showError("请至少选择一张图片，用作主图和详情图。"); return; }
    const values = getValues(), signature = JSON.stringify(values);
    if (signature !== submissionSignature) { submissionSignature = signature; submissionKey = createSubmissionKey(); }
    setBusy(true); aiEpoch++;
    try { const result = await config.onSubmit(values, submissionKey); finish(result); }
    catch (err) { showError(err.message || "保存失败，输入已保留。"); }
    finally { if (!closed) setBusy(false); }
  });
  renderMedia(); dialog.showModal(); name.focus();
  return {dialog, close: cancelEditor};
}
