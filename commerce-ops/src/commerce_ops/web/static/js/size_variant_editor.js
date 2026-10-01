/* Target color/size configuration. Product writes are owned by the caller. */
const ONE_SIZE_ALIASES = new Set([
  "one_size", "onesize", "one size", "unica", "única", "talla unica", "talla única",
]);

/** Stable identity for size comparison; keeps the original value for display/payloads. */
export function canonicalSizeKey(value) {
  if (value == null) return "";
  const key = String(value).normalize("NFKC").trim().replace(/\s+/gu, " ").toLocaleLowerCase("es");
  return ONE_SIZE_ALIASES.has(key) ? "one_size" : key;
}

export function parseSizes(text) {
  const values = String(text || "").split(/[,，;；\n]+/u).map(value => value.normalize("NFKC").trim()).filter(Boolean);
  if (!values.length) throw new Error("请填写至少一个真实尺码，例如 S, M。");
  if (values.some(value => value.length > 80)) throw new Error("单个尺码最多 80 个字符。");
  const keys = values.map(canonicalSizeKey);
  if (new Set(keys).size !== keys.length) throw new Error("尺码不能重复，请合并重复项。");
  return values;
}
export function sizesFromGridRows(rows) {
  if (!rows.length) throw new Error("请至少选择一个要销售的尺码。");
  if (rows.some(row => typeof row.size !== "string" || !row.size.trim() || !row.row_id)) throw new Error("尺码表行缺少尺码或行 ID，请修正尺码表后重试。");
  const sizes = rows.map(row => row.size.normalize("NFKC").trim());
  if (sizes.some(size => size.length > 80) || new Set(sizes.map(canonicalSizeKey)).size !== sizes.length
    || new Set(rows.map(row => row.row_id)).size !== rows.length) throw new Error("尺码表包含重复或无效的尺码行，请选择唯一的尺码。");
  return sizes;
}
export function groupSizeSources(options) {
  const groups = new Map();
  for (const option of options) {
    const key = JSON.stringify([option.style_key, colorKey(option.dimensions?.color)]);
    const group = groups.get(key) || [];
    group.push(option); groups.set(key, group);
  }
  const out = [];
  for (const optionsInGroup of groups.values()) {
    const bySize = new Map();
    for (const option of optionsInGroup) {
      const size = canonicalSizeKey(option?.dimensions?.size);
      const candidates = bySize.get(size) || [];
      candidates.push(option); bySize.set(size, candidates);
    }
    const equivalent = [...bySize.values()].find(candidates => candidates.length > 1);
    if (equivalent) { out.push(...equivalent); continue; }
    const unsized = optionsInGroup.filter(option => !canonicalSizeKey(option?.dimensions?.size));
    out.push(unsized[0] || optionsInGroup[0]);
  }
  return out;
}
const sizeKey = canonicalSizeKey;
const colorKey = value => String(value ?? "").normalize("NFKC").trim().toLocaleLowerCase("es");

export function hasDuplicateSizeSources(sources = []) {
  const groups = new Map();
  for (const source of sources) {
    const size = canonicalSizeKey(source?.dimensions?.size);
    if (!size) continue;
    const key = JSON.stringify([source?.style_key || "", colorKey(source?.dimensions?.color)]);
    const values = groups.get(key) || new Map();
    const ids = values.get(size) || []; ids.push(source?.variant_id); values.set(size, ids);
    groups.set(key, values);
  }
  return [...groups.values()].some(values => [...values.values()].some(ids => ids.length > 1));
}
/** 活动的旧尺码 SKU；只返回当前选定款式/原色组中不在目标尺码的组合。 */
export function retirableSizeVariants({sources = [], existingOptions = [], sizes = [], sourceColors = {}} = {}) {
  const targetSizes = new Set(sizes.map(sizeKey));
  const sourceGroups = new Set(sources.map(source => JSON.stringify([
    source.style_key || "", colorKey(source.dimensions?.color),
  ])));
  const out = [], seen = new Set();
  for (const option of existingOptions) {
    if (!option?.variant_id || seen.has(option.variant_id)) continue;
    const size = option.dimensions?.size;
    const group = JSON.stringify([option.style_key || "", colorKey(option.dimensions?.color)]);
    if (!sourceGroups.has(group) || !size || targetSizes.has(sizeKey(size))) continue;
    seen.add(option.variant_id); out.push(option);
  }
  return out;
}
/** 既有兼容规则自动归档的活动 SKU：无尺码 source，以及补色时旧空色同目标尺码。 */
export function automaticSizeRetireVariantIds({sources = [], existingOptions = [], sizes = [], sourceColors = {}} = {}) {
  const targetSizes = new Set(sizes.map(sizeKey));
  const ids = new Set(sources.filter(source => !source.dimensions?.size).map(source => source.variant_id));
  for (const source of sources) {
    if (source.dimensions?.color || !sourceColors[source.variant_id]) continue;
    for (const option of existingOptions) {
      if (option.style_key !== source.style_key || option.dimensions?.color || !targetSizes.has(sizeKey(option.dimensions?.size))) continue;
      ids.add(option.variant_id);
    }
  }
  return [...ids].sort();
}
/** 显式请求只省略后端会自动归档的无尺码 source；补色有尺码 source 必须保留。 */
export function explicitAutomaticSizeRetireVariantIds({sources = [], automaticVariantIds = []} = {}) {
  const unsizedSourceIds = new Set(sources.filter(source => !source.dimensions?.size).map(source => source.variant_id));
  return [...new Set(automaticVariantIds)].filter(variantId => !unsizedSourceIds.has(variantId)).sort();
}
function node(tag, text, cls) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}

function sourceStyleText(source) {
  return String(source?.style_name || source?.style_key || "").trim();
}

function sourceColorText(source, sourceColors = {}) {
  return String(sourceColors[source?.variant_id] || source?.dimensions?.color || source?.dimensions?.COLOR || "").normalize("NFKC").trim();
}

function renderSourceSizeTable(sources, sourceColors, sizes) {
  const includeStyle = new Set(sources.map(sourceStyleText).filter(Boolean)).size > 1;
  const groups = new Map();
  for (const source of sources) {
    const style = sourceStyleText(source), color = sourceColorText(source, sourceColors);
    const key = JSON.stringify([style, colorKey(color)]);
    if (!groups.has(key)) groups.set(key, {style, color});
  }
  const table = node("table", null, "size-variant-source-table");
  const head = node("tr");
  if (includeStyle) head.append(node("th", "款式"));
  head.append(node("th", "颜色"), node("th", "销售尺码"));
  const thead = node("thead"); thead.append(head); table.append(thead);
  const body = node("tbody");
  for (const group of groups.values()) {
    const row = node("tr");
    if (includeStyle) row.append(node("td", group.style || "未填写款式"));
    row.append(node("td", group.color || "待补充颜色"), node("td", sizes.join(" / ")));
    body.append(row);
  }
  table.append(body);
  return table;
}

export function openSizeVariantEditor({sources, previousPlan, inventoryUrl, existingOptions = [], initialSizes = [], initialColors = {}, initialRetireVariantIds = [], sizeGrid = null, resumePending = false, submit, onComplete}) {
  if (document.querySelector("dialog.size-variant-editor")) return;
  const focus = document.activeElement;
  const dialog = node("dialog", null, "size-variant-editor");
  dialog.setAttribute("aria-labelledby", "size-variant-title");
  const title = node("h2", "设置销售尺码"); title.id = "size-variant-title";
  const intro = node("p", sizeGrid ? "为选中的款式与颜色设置销售尺码，并关联对应尺码表行。" : "为选中的款式与颜色设置销售尺码。", "muted");
  const label = node("label", "尺码（以逗号或换行分隔）");
  const seenInitialSizes = new Set(), displayInitialSizes = [];
  for (const value of initialSizes) {
    const key = canonicalSizeKey(value);
    if (key && !seenInitialSizes.has(key)) { seenInitialSizes.add(key); displayInitialSizes.push(value); }
  }
  const input = node("textarea"); input.rows = 2; input.placeholder = "例如：S, M"; input.maxLength = 1600; input.value = displayInitialSizes.join(", "); input.disabled = resumePending; label.append(input);
  const gridFields = node("fieldset", null, "size-grid-choices"), gridInputs = [];
  if (sizeGrid) {
    gridFields.append(node("legend", `尺码表：${sizeGrid.name || sizeGrid.grid_id}`));
    for (const row of sizeGrid.rows || []) {
      const choice = node("label"), check = node("input");
      check.type = "checkbox"; check.checked = !resumePending || new Set(initialSizes.map(canonicalSizeKey)).has(canonicalSizeKey(row.size));
      check.disabled = resumePending; check.value = row.row_id;
      check.setAttribute("aria-label", `销售尺码 ${row.size}`);
      choice.append(check, document.createTextNode(` ${row.size}`));
      gridFields.append(choice); gridInputs.push({check, row});
    }
    const details = node("details");
    details.append(node("summary", "查看尺码表详情"));
    for (const row of sizeGrid.rows || []) details.append(node("div", `${row.size} · ${row.row_id}`, "muted"));
    gridFields.append(details);
  }
  function selectedRows() { return gridInputs.filter(item => item.check.checked).map(item => item.row); }
  function sizesValue() {
    if (!sizeGrid) return parseSizes(input.value);
    return sizesFromGridRows(selectedRows());
  }
  const colorFields = node("div", null, "size-variant-colors"), colorInputs = new Map();
  const needsColor = sources.some(source => source.dimensions?.color);
  for (const source of sources.filter(source => !source.dimensions?.color)) {
    const sourceName = sourceStyleText(source) || source.internal_sku || source.variant_id || "此 SKU";
    const colorLabel = node("label", `${sourceName}：${needsColor ? "请补充颜色" : "颜色（如适用）"}`);
    const colorInput = node("input"); colorInput.type = "text"; colorInput.maxLength = 80;
    colorInput.placeholder = "例如：Azul rey"; colorInput.value = initialColors[source.variant_id] || ""; colorInput.disabled = resumePending;
    colorLabel.append(colorInput); colorFields.append(colorLabel); colorInputs.set(source.variant_id, colorInput);
  }
  function colors() {
    const result = {};
    for (const [id, field] of colorInputs) {
      const value = field.value.normalize("NFKC").trim();
      if (!value && needsColor) throw new Error("请先补齐未填写的颜色，避免生成无法区分的组合。");
      if (value) result[id] = value;
    }
    return result;
  }
  const preview = node("div", null, "size-variant-preview");
  const retireFields = node("fieldset", null, "size-grid-choices");
  const retireSelection = new Set(initialRetireVariantIds);
  let retireDefaultsApplied = resumePending || initialRetireVariantIds.length > 0;
  function renderRetireFields(candidates) {
    retireFields.replaceChildren();
    if (!candidates.length) { retireFields.hidden = true; return; }
    if (!retireDefaultsApplied && sizeGrid) {
      candidates.forEach(option => retireSelection.add(option.variant_id));
      retireDefaultsApplied = true;
    }
    retireFields.hidden = false;
    retireFields.append(node("legend", "归档非目标尺码（可选）"));
    retireFields.append(node("p", sizeGrid
      ? "按尺码表配置默认选中；取消后将保留对应旧 SKU。"
      : "手工追加默认不选；只有明确勾选的旧 SKU 会归档。", "muted"));
    for (const option of candidates) {
      const label = node("label"), check = node("input");
      check.type = "checkbox"; check.checked = retireSelection.has(option.variant_id);
      check.disabled = busy || requestLocked || resumePending;
      check.value = option.variant_id;
      check.addEventListener("change", () => {
        if (check.checked) retireSelection.add(option.variant_id);
        else retireSelection.delete(option.variant_id);
        pendingBody = null; render();
      });
      label.append(check, document.createTextNode(` ${option.label || option.variant_key || option.internal_sku || option.variant_id} · 旧尺码 ${option.dimensions?.size}`));
      retireFields.append(label);
    }
  }
  function selectedOptionalRetireIds(candidates) {
    const allowed = new Set(candidates.map(option => option.variant_id));
    return [...retireSelection].filter(variantId => allowed.has(variantId)).sort();
  }
  const note = node("p", "", "muted size-variant-note");
  if (resumePending) note.append(node("span", " 有一次尚未完成的生成，请继续完成原请求，避免重复创建。"));
  if (previousPlan) note.append(node("span", " 本次将建立新发布草稿，原计划保留。"));
  if (inventoryUrl) {
    const link = node("a", " 打开库存与成本"); link.href = inventoryUrl; link.target = "_blank"; link.rel = "noopener"; note.append(link);
  }
  const error = node("p", "", "size-variant-error"); error.setAttribute("role", "alert");
  const actions = node("div", null, "size-variant-actions");
  const cancel = node("button", "取消", "button button-ghost"); cancel.type = "button";
  const confirm = node("button", "保存尺码配置", "button button-primary"); confirm.type = "button";
  actions.append(cancel, confirm); dialog.append(title, intro, colorFields, sizeGrid ? gridFields : label, preview, retireFields, note, error, actions);
  let busy = false, pendingBody = null, completed = null, requestLocked = resumePending;
  function render() {
    error.textContent = ""; preview.replaceChildren();
    try {
      if (hasDuplicateSizeSources(sources)) throw new Error("同一款式与颜色已选择多个等价尺码 SKU，请回到 SKU 列表二选一后重试。");
      const sourceColors = colors();
      const sizes = sizesValue(), count = sources.length * sizes.length;
      if (!sources.length || count > 200) throw new Error("一次最多配置 200 个 SKU，请减少颜色或尺码。");
      const retireCandidates = retirableSizeVariants({sources, existingOptions, sizes, sourceColors});
      const automaticRetireIds = automaticSizeRetireVariantIds({sources, existingOptions, sizes, sourceColors});
      renderRetireFields(retireCandidates);
      let reused = 0;
      for (const source of sources) for (const size of sizes) {
        const color = sourceColors[source.variant_id] || source.dimensions?.color || "";
        if (existingOptions.some(option => option.style_key === source.style_key
          && colorKey(option.dimensions?.color) === colorKey(color)
          && canonicalSizeKey(option.dimensions?.size) === canonicalSizeKey(size))) reused++;
      }
      const created = count - reused;
      const optionalRetireIds = selectedOptionalRetireIds(retireCandidates);
      const retired = new Set([...automaticRetireIds, ...optionalRetireIds]).size;
      if (created === 0 && retired === 0) {
        preview.append(node("strong", `共 ${reused} 个 SKU，全部已存在`));
        preview.append(node("p", `本次沿用现有 SKU 和图片${sizeGrid ? "，关联对应尺码表行" : ""}。不会新增或归档 SKU，库存不变。`, "muted"));
      } else {
        preview.append(node("strong", "尺码配置预览"));
        const changes = [];
        if (reused) changes.push(`沿用 ${reused} 个现有 SKU 和图片`);
        if (created) changes.push(`新增 ${created} 个 SKU（初始库存为 0）`);
        if (retired) changes.push(`归档 ${retired} 个 SKU，历史记录保留`);
        preview.append(node("p", `${changes.join("；")}。已有 SKU 库存不变。`, "muted"));
      }
      preview.append(renderSourceSizeTable(sources, sourceColors, sizes));
      if (retired) {
        preview.append(node("p", `将归档 ${retired} 个旧 SKU，历史记录保留；若有库存或渠道占用，需先处理。`, "muted"));
      }
      confirm.disabled = false;
    } catch (err) { error.textContent = err.message; confirm.disabled = true; }
  }
  for (const field of colorInputs.values()) field.addEventListener("input", () => { pendingBody = null; render(); });
  for (const {check} of gridInputs) check.addEventListener("change", () => { pendingBody = null; render(); });
  input.addEventListener("input", () => { pendingBody = null; render(); });
  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
  dialog.addEventListener("close", () => { dialog.remove(); focus?.focus(); });
  confirm.addEventListener("click", async () => {
    if (busy) return;
    busy = true; for (const {check} of gridInputs) check.disabled = true; for (const field of colorInputs.values()) field.disabled = true; input.disabled = cancel.disabled = confirm.disabled = true; error.textContent = "";
    for (const check of retireFields.querySelectorAll("input[type=checkbox]")) check.disabled = true;
    confirm.textContent = completed ? "正在载入组合…" : "正在保存组合…";
    try {
      const submitSizes = sizesValue(), submitColors = colors();
      const submitCandidates = retirableSizeVariants({sources, existingOptions, sizes:submitSizes, sourceColors:submitColors});
      const automaticRetireIds = automaticSizeRetireVariantIds({sources, existingOptions, sizes:submitSizes, sourceColors:submitColors});
      const optionalRetireIds = selectedOptionalRetireIds(submitCandidates);
      pendingBody ||= {source_variant_ids:sources.map(source => source.variant_id), sizes:submitSizes, source_colors:submitColors,
        retire_variant_ids:[...new Set([...explicitAutomaticSizeRetireVariantIds({sources, automaticVariantIds:automaticRetireIds}), ...optionalRetireIds])].sort()};
      completed ||= await submit(pendingBody, sizeGrid ? {grid_id:sizeGrid.grid_id, name:sizeGrid.name, rows:selectedRows()} : null);
      await onComplete(completed);
      dialog.close();
    } catch (err) {
      requestLocked = !!err.keepRequest;
      error.textContent = (err && err.message) || "保存未完成，输入已保留。请检查后重试。";
    } finally {
      busy = false; cancel.disabled = false; input.disabled = !!completed || requestLocked;
      for (const {check} of gridInputs) check.disabled = !!completed || requestLocked;
      for (const field of colorInputs.values()) field.disabled = !!completed || requestLocked;
      for (const check of retireFields.querySelectorAll("input[type=checkbox]")) check.disabled = !!completed || requestLocked;
      confirm.disabled = false; confirm.textContent = completed ? "重新载入已保存组合" : "保存尺码配置";
    }
  });
  document.body.append(dialog); dialog.showModal(); render(); (gridInputs[0]?.check || input).focus();
}
