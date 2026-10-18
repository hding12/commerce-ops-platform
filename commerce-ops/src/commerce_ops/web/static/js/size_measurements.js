/* Product size and measurement records. Writes are explicit, revision-bound, and replay-safe. */
import {createSubmissionKey} from "/static/js/structure_editor.js";

export const SIZE_MEASUREMENTS_PATH = (key) =>
  `/api/v1/products/${encodeURIComponent(key)}/size-measurements`;

const DIMENSION_RE = /^[a-z][a-z0-9_]{0,63}$/;
const DECIMAL_RE = /^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/;
const TYPES = new Map([
  ["body", "人体围度"], ["garment", "衣物成品尺寸"], ["flat", "衣物平铺尺寸"],
]);
export const COMMON_MEASUREMENTS = Object.freeze([
  {dimension: "bust", label_es: "Pecho", label_zh: "胸围"},
  {dimension: "waist", label_es: "Cintura", label_zh: "腰围"},
  {dimension: "hip", label_es: "Cadera", label_zh: "臀围"},
  {dimension: "shoulder", label_es: "Hombro", label_zh: "肩宽"},
  {dimension: "length", label_es: "Largo", label_zh: "衣长"},
  {dimension: "sleeve_length", label_es: "Largo de manga", label_zh: "袖长"},
  {dimension: "inseam", label_es: "Entrepierna", label_zh: "内侧裤长"},
  {dimension: "outseam", label_es: "Largo exterior", label_zh: "外侧裤长"},
  {dimension: "chest", label_es: "Pecho", label_zh: "胸宽"},
  {dimension: "neck", label_es: "Cuello", label_zh: "领围"},
  {dimension: "armhole", label_es: "Sisa", label_zh: "袖窿"},
  {dimension: "thigh", label_es: "Muslo", label_zh: "大腿围"},
  {dimension: "rise", label_es: "Tiro", label_zh: "裤裆"},
  {dimension: "hem", label_es: "Bajo", label_zh: "下摆"},
  {dimension: "width", label_es: "Ancho", label_zh: "宽度"},
]);
const COMMON_BY_DIMENSION = new Map(COMMON_MEASUREMENTS.map((item) => [item.dimension, item]));
const UNITS = new Set(["cm", "mm", "in"]);
const SOURCE_KEYS = ["channel", "grid_id", "row_id", "original_size_label", "imported_at"];
const SOURCE_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const SOURCE_ROW_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const SOURCE_TIMESTAMP_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;
const compareDecimals = (left, right) => {
  const [leftWhole, leftFraction = ""] = left.split(".");
  const [rightWhole, rightFraction = ""] = right.split(".");
  if (leftWhole.length !== rightWhole.length) return leftWhole.length < rightWhole.length ? -1 : 1;
  if (leftWhole !== rightWhole) return leftWhole < rightWhole ? -1 : 1;
  const width = Math.max(leftFraction.length, rightFraction.length);
  const a = leftFraction.padEnd(width, "0");
  const b = rightFraction.padEnd(width, "0");
  return a === b ? 0 : a < b ? -1 : 1;
};
const KNOWN_REJECTIONS = new Set([
  "required", "invalid_type", "invalid_records", "invalid_value", "out_of_range",
  "sku_not_active_for_product",
  "revision_conflict", "revision_chain_mismatch", "size_measurements_conflict",
  "product_write_required", "maintenance_read_only", "duplicate_idempotency_key",
  "duplicate_mutation_id", "change_reason",
]);

export function customMeasurementDimension(label) {
  let key = String(label || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
    .toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 64);
  if (/^[0-9]/.test(key)) key = `custom_${key}`.slice(0, 64);
  return /^[a-z][a-z0-9_]{0,63}$/.test(key) ? key : "";
}

export function measurementRecordHasArchivedSku(record, skuOptions) {
  const active = new Set((skuOptions || []).filter((item) => item.active).map((item) => item.internal_sku));
  return (record?.sku_refs || []).some((sku) => !active.has(sku));
}

export function copyMeasurementRecordForActiveSku(record, newRecordKey) {
  return {...structuredClone(record), record_key: newRecordKey, sku_refs: []};
}

export function isKnownSizeMeasurementRejection(status, reason) {
  return status >= 400 && status < 500 && KNOWN_REJECTIONS.has(reason);
}

export function normalizeSizeMeasurements(data) {
  if (!data || typeof data.revision_id !== "string" || !data.revision_id
      || !Array.isArray(data.records) || data.records.length > 128
      || !Array.isArray(data.sku_options) || data.sku_options.length > 5000) return null;
  const records = [];
  const recordKeys = new Set();
  for (const record of data.records) {
    if (!record || typeof record.record_key !== "string" || !record.record_key
        || record.record_key.length > 128 || recordKeys.has(record.record_key)
        || !Array.isArray(record.sku_refs)
        || record.sku_refs.length > 64 || new Set(record.sku_refs).size !== record.sku_refs.length
        || typeof record.size_label !== "string" || !record.size_label.trim() || record.size_label.length > 120
        || !TYPES.has(record.measurement_type) || !Array.isArray(record.values)
        || record.values.length > 32) return null;
    let source;
    if (Object.hasOwn(record, "source")) {
      const value = record.source;
      if (!value || typeof value !== "object" || Array.isArray(value)
          || Object.keys(value).sort().join("\0") !== SOURCE_KEYS.slice().sort().join("\0")
          || value.channel !== "mercado_libre"
          || typeof value.grid_id !== "string" || !SOURCE_ID_RE.test(value.grid_id)
          || typeof value.row_id !== "string" || !SOURCE_ROW_ID_RE.test(value.row_id)
          || typeof value.original_size_label !== "string" || !value.original_size_label.trim()
          || value.original_size_label.length > 120
          || typeof value.imported_at !== "string" || value.imported_at.length > 64
          || !SOURCE_TIMESTAMP_RE.test(value.imported_at)
          || Number.isNaN(Date.parse(value.imported_at))) return null;
      source = Object.fromEntries(SOURCE_KEYS.map((key) => [key, value[key]]));
    }
    recordKeys.add(record.record_key);
    const values = [];
    const dimensions = new Set();
    for (const item of record.values) {
      if (!item || typeof item.dimension !== "string" || typeof item.label_es !== "string"
          || typeof item.unit !== "string" || typeof item.minimum !== "string"
          || typeof item.maximum !== "string" || item.label_es.length > 120
          || !item.label_es.trim() || !DIMENSION_RE.test(item.dimension)
          || dimensions.has(item.dimension) || !UNITS.has(item.unit)
          || !DECIMAL_RE.test(item.minimum) || !DECIMAL_RE.test(item.maximum)
          || item.minimum.length > 24 || item.maximum.length > 24
          || item.minimum.replace(".", "").length > 18 || item.maximum.replace(".", "").length > 18
          || (item.minimum.split(".")[1]?.length || 0) > 6 || (item.maximum.split(".")[1]?.length || 0) > 6
          || compareDecimals(item.minimum, "0") <= 0 || compareDecimals(item.maximum, item.minimum) < 0) return null;
      dimensions.add(item.dimension);
      values.push({dimension: item.dimension, label_es: item.label_es, unit: item.unit,
        minimum: item.minimum, maximum: item.maximum});
    }
    if (record.sku_refs.some((sku) => typeof sku !== "string")) return null;
    records.push({record_key: record.record_key, sku_refs: [...record.sku_refs],
      size_label: record.size_label, measurement_type: record.measurement_type, values,
      ...(source ? {source} : {})});
  }
  const skuOptions = [];
  const skuIds = new Set();
  for (const option of data.sku_options) {
    if (!option || typeof option.internal_sku !== "string" || typeof option.style_name !== "string"
        || typeof option.variant_key !== "string" || typeof option.dimensions !== "string"
        || typeof option.active !== "boolean" || skuIds.has(option.internal_sku)) return null;
    skuIds.add(option.internal_sku);
    skuOptions.push({...option});
  }
  return {revision_id: data.revision_id, records, sku_options: skuOptions};
}

export function validateMeasurementRecords(records, reason = "") {
  if (!reason.trim()) return "请填写修改理由。";
  if (!Array.isArray(records)) return "测量记录格式无效，请检查后重试。";
  const recordKeys = new Set();
  for (let i = 0; i < records.length; i += 1) {
    const record = records[i];
    if (!record.record_key || recordKeys.has(record.record_key)) return `第 ${i + 1} 条记录标识重复，请删除并重新添加。`;
    recordKeys.add(record.record_key);
    if (!Array.isArray(record.sku_refs) || record.sku_refs.length === 0) return `第 ${i + 1} 条记录缺少 SKU。`;
    if (record.sku_refs.length > 64) return `第 ${i + 1} 条记录超过 64 个 SKU，请拆分为多条记录。`;
    if (new Set(record.sku_refs).size !== record.sku_refs.length) return `第 ${i + 1} 条记录包含重复 SKU。`;
    if (!record.size_label.trim()) return `第 ${i + 1} 条记录缺少尺码名称。`;
    if (record.size_label.length > 120) return `第 ${i + 1} 条记录的尺码名称过长。`;
    if (!Array.isArray(record.values) || record.values.length === 0) return `第 ${i + 1} 条记录至少需要一项测量。`;
    if (record.values.length > 32) return `第 ${i + 1} 条记录最多可填写 32 项测量，请拆分记录。`;
    const dimensions = new Set();
    for (let j = 0; j < record.values.length; j += 1) {
      const value = record.values[j];
      if (!DIMENSION_RE.test(value.dimension) || !value.label_es.trim() || value.label_es.length > 120) return `第 ${i + 1} 条记录的第 ${j + 1} 项缺少有效测量名称或西语标签。`;
      if (dimensions.has(value.dimension)) return `第 ${i + 1} 条记录重复使用了测量维度 ${value.dimension}。`;
      dimensions.add(value.dimension);
      if (!UNITS.has(value.unit)) return `第 ${i + 1} 条记录的第 ${j + 1} 项单位无效。`;
      if (!DECIMAL_RE.test(value.minimum) || !DECIMAL_RE.test(value.maximum)
          || value.minimum.length > 24 || value.maximum.length > 24
          || value.minimum.split(".")[1]?.length > 6 || value.maximum.split(".")[1]?.length > 6
          || value.minimum.replace(".", "").length > 18 || value.maximum.replace(".", "").length > 18
          || compareDecimals(value.minimum, "0") <= 0 || compareDecimals(value.maximum, "0") <= 0
          || compareDecimals(value.minimum, value.maximum) > 0) {
        return `第 ${i + 1} 条记录的第 ${j + 1} 项数值须为正数，且最大值不能小于最小值。`;
      }
    }
  }
  return null;
}

export function rebaseMeasurementRecords(base, local, latest) {
  const same = (left, right) => JSON.stringify(left) === JSON.stringify(right);
  const baseByKey = new Map(base.map((record) => [record.record_key, record]));
  const localByKey = new Map(local.map((record) => [record.record_key, record]));
  const latestByKey = new Map(latest.map((record) => [record.record_key, record]));
  const merged = latest.map((record) => structuredClone(record));
  let conflicts = 0;
  for (const [key, original] of baseByKey) {
    const localRecord = localByKey.get(key);
    const latestRecord = latestByKey.get(key);
    const localChanged = localRecord !== undefined && !same(localRecord, original);
    const latestChanged = latestRecord !== undefined && !same(latestRecord, original);
    if (!localRecord) {
      if (latestRecord && latestChanged) conflicts += 1;
      const index = merged.findIndex((record) => record.record_key === key);
      if (index >= 0) merged.splice(index, 1);
      continue;
    }
    if (!latestRecord) {
      if (localChanged) { merged.push(structuredClone(localRecord)); conflicts += 1; }
      continue;
    }
    if (localChanged) {
      if (latestChanged) conflicts += 1;
      const index = merged.findIndex((record) => record.record_key === key);
      if (index >= 0) merged[index] = structuredClone(localRecord);
    }
  }
  for (const record of local) {
    if (baseByKey.has(record.record_key)) continue;
    const index = merged.findIndex((item) => item.record_key === record.record_key);
    if (index >= 0) { merged[index] = structuredClone(record); conflicts += 1; }
    else merged.push(structuredClone(record));
  }
  return {records: merged, conflicts};
}

export function sizeMeasurementError(payload) {
  const reason = payload?.error?.details?.reason || "";
  const messages = {
    invalid_records: "记录未通过校验。请检查 SKU、尺码名称、测量项和正数范围；输入仍保留。",
    revision_conflict: "商品已被更新，输入已保留。获取最新版本后可再次确认保存。",
    revision_chain_mismatch: "商品版本已变化，输入已保留。获取最新版本后可再次确认保存。",
    size_measurements_conflict: "尺码测量已被其他人更新，输入已保留。获取最新版本后重试。",
    product_write_required: "当前账号没有编辑商品的权限。",
    maintenance_read_only: "系统暂为只读，请联系管理员开启写入。",
    change_reason: "请填写修改理由。",
    sku_not_active_for_product: "所选 SKU 已不再启用。请获取最新版本后复制为新活动 SKU 记录；当前输入已保留。",
  };
  return messages[reason] || "尺码与测量保存失败，输入已保留。请检查后重试。";
}

async function request(path, {method = "GET", body, key} = {}) {
  const headers = {};
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
    headers["Idempotency-Key"] = key;
  }
  let response;
  try { response = await fetch(path, {method, headers, body: body === undefined ? undefined : JSON.stringify(body)}); }
  catch { const error = new Error("无法确认保存结果，请使用相同内容重试。"); error.kind = "unknown"; throw error; }
  let payload;
  try { payload = await response.json(); }
  catch { const error = new Error("无法确认保存结果，请使用相同内容重试。"); error.kind = "unknown"; throw error; }
  if (!response.ok || payload?.error) {
    const reason = payload?.error?.details?.reason || "";
    const known = isKnownSizeMeasurementRejection(response.status, reason);
    const error = new Error(sizeMeasurementError(payload));
    error.kind = known ? "known" : "unknown";
    error.reason = reason;
    if (!known) error.message = "无法确认保存结果，请使用相同内容重试。";
    throw error;
  }
  return payload?.data;
}

const el = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
};
const button = (text, action, cls = "button button-ghost") => {
  const node = el("button", text, cls); node.type = "button"; node.dataset.action = action; return node;
};

export function initSizeMeasurements() {
  const root = document.querySelector("[data-product-detail]");
  const card = root?.querySelector("[data-size-measurements-card]");
  if (!root || !card) return;
  const productKey = root.dataset.productKey;
  const canWrite = document.querySelector('meta[name="app-can-write"]')?.content === "1";
  const recordsNode = card.querySelector("[data-size-measurements-records]");
  const status = card.querySelector("[data-size-measurements-status]");
  const editor = card.querySelector("[data-size-measurements-editor]");
  if (!productKey || !recordsNode || !status) return;
  const addButton = card.querySelector("[data-size-measurements-add]");
  const saveButton = card.querySelector("[data-size-measurements-save]");
  const refreshButton = card.querySelector("[data-size-measurements-refresh]");
  const confirmationNode = card.querySelector("[data-size-measurements-confirmation]");
  const confirmationText = card.querySelector("[data-size-measurements-confirmation-text]");
  const confirmButton = card.querySelector("[data-size-measurements-confirm]");
  const cancelConfirmationButton = card.querySelector("[data-size-measurements-cancel-confirmation]");
  const reasonInput = card.querySelector("[data-size-measurements-reason]");
  let data = null;
  let drafts = [];
  let baseRecords = [];
  let busy = false;
  let loading = false;
  let needsRefresh = false;
  let rebaseConflicts = 0;
  let pending = null;
  let confirmation = null;
  const path = SIZE_MEASUREMENTS_PATH(productKey);

  const getDraftsFromDom = () => Array.from(recordsNode.querySelectorAll("[data-measurement-record]")).map((row) => {
    const historic = JSON.parse(row.dataset.historicRefs || "[]");
    const originalRefs = JSON.parse(row.dataset.originalRefs || "[]");
    const select = row.querySelector("[data-sku-select]");
    const selectedRefs = new Set(select ? Array.from(select.selectedOptions).map((option) => option.value) : []);
    const activeRefs = [
      ...originalRefs.filter((sku) => !historic.includes(sku) && selectedRefs.has(sku)),
      ...(select ? Array.from(select.options).map((option) => option.value)
        .filter((sku) => selectedRefs.has(sku) && !originalRefs.includes(sku)) : []),
    ];
    const skuRefs = originalRefs.filter((sku) => historic.includes(sku) || selectedRefs.has(sku));
    for (const sku of activeRefs) if (!skuRefs.includes(sku)) skuRefs.push(sku);
    const values = Array.from(row.querySelectorAll("[data-measurement-value]")).map((line) => {
      const choice = line.querySelector("[data-dimension-select]").value;
      const common = COMMON_BY_DIMENSION.get(choice);
      const customLabel = line.querySelector("[data-custom-label-es]")?.value.trim() || "";
      const originalDimension = line.dataset.originalDimension || "";
      const originalLabel = line.dataset.originalLabelEs || "";
      const preserveUnknown = choice === "__custom__" && !COMMON_BY_DIMENSION.has(originalDimension)
        && customLabel === originalLabel;
      return {
        dimension: common?.dimension || (preserveUnknown ? originalDimension : customMeasurementDimension(customLabel)),
        label_es: common?.label_es || customLabel,
        unit: line.querySelector("[data-unit]").value,
        minimum: line.querySelector("[data-minimum]").value.trim(),
        maximum: line.querySelector("[data-maximum]").value.trim(),
      };
    });
    const source = row.dataset.source ? JSON.parse(row.dataset.source) : null;
    return {record_key: row.dataset.recordKey, sku_refs: skuRefs,
      size_label: row.querySelector("[data-size-label]").value.trim(),
      measurement_type: row.querySelector("[data-measurement-type]").value, values,
      ...(source ? {source: structuredClone(source)} : {})};
  });

  const renderValues = (record, row, editable) => {
    const values = el("div", undefined, "size-measurement-values");
    record.values.forEach((value) => {
      const line = el("div", undefined, "size-measurement-value");
      line.dataset.measurementValue = "";
      line.dataset.originalDimension = value.dimension;
      line.dataset.originalLabelEs = value.label_es;
      const addInput = (labelText, attr, valueText, type = "text") => {
        const label = el("label", undefined, "size-measurement-field");
        label.append(el("span", labelText));
        const input = el("input"); input.type = type; input.dataset[attr] = ""; input.value = valueText;
        input.maxLength = attr === "customLabelEs" ? 120 : 24;
        if (attr === "minimum" || attr === "maximum") input.inputMode = "decimal";
        if (!editable) input.disabled = true;
        label.append(input); line.append(label);
      };
      const dimensionLabel = el("label", undefined, "size-measurement-field");
      dimensionLabel.append(el("span", "测量项"));
      const dimensionSelect = el("select"); dimensionSelect.dataset.dimensionSelect = "";
      const placeholder = el("option", "选择测量项"); placeholder.value = ""; placeholder.selected = value.dimension === "";
      dimensionSelect.append(placeholder);
      for (const item of COMMON_MEASUREMENTS) {
        const option = el("option", `${item.label_zh}（${item.label_es}）`);
        option.value = item.dimension; option.selected = item.dimension === value.dimension;
        dimensionSelect.append(option);
      }
      const knownDimension = COMMON_BY_DIMENSION.has(value.dimension);
      const customOption = el("option", knownDimension ? "自定义西语名称…" : "自定义/历史测量项（西语）");
      customOption.value = "__custom__"; customOption.selected = value.dimension !== "" && !knownDimension;
      dimensionSelect.append(customOption);
      if (!editable) dimensionSelect.disabled = true;
      dimensionLabel.append(dimensionSelect); line.append(dimensionLabel);
      const customLabel = el("label", undefined, "size-measurement-field size-measurement-custom-label");
      customLabel.append(el("span", "自定义测量名称（西语）"));
      const customInput = el("input"); customInput.type = "text"; customInput.maxLength = 120;
      customInput.dataset.customLabelEs = ""; customInput.value = value.label_es;
      if (!editable) customInput.disabled = true;
      customLabel.append(customInput); line.append(customLabel);
      const commonLabel = el("span", `${value.label_es}（西语名称）`, "size-measurement-common-label");
      commonLabel.hidden = !knownDimension; line.append(commonLabel);
      const syncDimensionInput = () => {
        const isCustom = dimensionSelect.value === "__custom__";
        customLabel.hidden = !isCustom;
        commonLabel.hidden = isCustom;
        if (!isCustom) {
          customInput.value = COMMON_BY_DIMENSION.get(dimensionSelect.value)?.label_es || "";
          commonLabel.textContent = customInput.value ? `${customInput.value}（西语名称）` : "";
        }
      };
      dimensionSelect.addEventListener("change", syncDimensionInput);
      syncDimensionInput();
      const unitLabel = el("label", undefined, "size-measurement-field");
      unitLabel.append(el("span", "单位"));
      const unit = el("select"); unit.dataset.unit = "";
      for (const [unitValue, label] of [["cm", "厘米 (cm)"], ["mm", "毫米 (mm)"], ["in", "英寸 (in)"]]) {
        const option = el("option", label); option.value = unitValue; option.selected = value.unit === unitValue; unit.append(option);
      }
      if (!editable) unit.disabled = true;
      unitLabel.append(unit); line.append(unitLabel);
      addInput("最小值", "minimum", value.minimum, "text");
      addInput("最大值", "maximum", value.maximum, "text");
      if (editable) line.append(button("移除测量项", "remove-value", "button button-ghost size-measurement-remove"));
      values.append(line);
    });
    if (editable) values.append(button("添加测量项", "add-value", "button button-ghost"));
    row.append(values);
  };

  const render = () => {
    recordsNode.replaceChildren();
    if (confirmationNode) confirmationNode.hidden = confirmation === null;
    if (confirmationText && confirmation) {
      confirmationText.textContent = confirmation.message;
    }
    if (saveButton) {
      saveButton.hidden = confirmation !== null;
      saveButton.textContent = pending ? "重试同一保存请求" : "确认并保存";
      saveButton.disabled = !data || busy || loading;
    }
    if (confirmButton) confirmButton.disabled = !confirmation || busy || loading;
    if (cancelConfirmationButton) cancelConfirmationButton.disabled = !confirmation || busy || loading;
    if (refreshButton) refreshButton.disabled = !data || pending !== null || confirmation !== null || busy || loading;
    if (addButton) addButton.disabled = !data || busy || pending !== null || loading || confirmation !== null;
    if (reasonInput) reasonInput.readOnly = busy || pending !== null || confirmation !== null;
    if (!data) return;
    const activeOptions = data.sku_options.filter((item) => item.active);
    const labels = new Map(data.sku_options.map((item) => [item.internal_sku,
      `${item.internal_sku} · ${item.style_name} · ${item.variant_key}${item.dimensions ? ` · ${item.dimensions}` : ""}${item.active ? "" : " · 已归档"}`]));
    for (const record of drafts) {
      const historic = record.sku_refs.filter((sku) => !activeOptions.some((item) => item.internal_sku === sku));
      const activeSelected = record.sku_refs.filter((sku) => !historic.includes(sku));
      const row = el("article", undefined, "size-measurement-record");
      row.dataset.measurementRecord = ""; row.dataset.recordKey = record.record_key;
      row.dataset.historicRefs = JSON.stringify(historic);
      row.dataset.originalRefs = JSON.stringify(record.sku_refs);
      row.dataset.source = record.source ? JSON.stringify(record.source) : "";
      const head = el("div", undefined, "size-measurement-record-head");
      head.append(el("h4", record.size_label || "新尺码记录"));
      if (historic.length) head.append(el("span", "历史 SKU 记录（只读）", "badge badge-neutral"));
      row.append(head);
      if (record.source) {
        row.append(el("p", `来源：Mercado · 表 ${record.source.grid_id} · 行 ${record.source.row_id} · 原始尺码 ${record.source.original_size_label} · 导入时间 ${record.source.imported_at}`, "hint muted size-measurement-source"));
      }
      const editable = canWrite && historic.length === 0 && !busy && !pending && !loading && confirmation === null;
      const skuWrap = el("label", undefined, "size-measurement-field size-measurement-skus");
      skuWrap.append(el("span", "关联活动 SKU（可多选）"));
      const select = el("select"); select.multiple = true; select.dataset.skuSelect = "";
      for (const optionData of activeOptions) {
        const option = el("option", labels.get(optionData.internal_sku)); option.value = optionData.internal_sku;
        option.selected = activeSelected.includes(option.value); select.append(option);
      }
      select.disabled = !editable; skuWrap.append(select); row.append(skuWrap);
      const fields = el("div", undefined, "size-measurement-fields");
      const sizeLabel = el("label", undefined, "size-measurement-field"); sizeLabel.append(el("span", "尺码名称"));
      const sizeInput = el("input"); sizeInput.type = "text"; sizeInput.maxLength = 120; sizeInput.dataset.sizeLabel = ""; sizeInput.value = record.size_label; sizeInput.disabled = !editable; sizeLabel.append(sizeInput); fields.append(sizeLabel);
      const typeLabel = el("label", undefined, "size-measurement-field"); typeLabel.append(el("span", "测量类型"));
      const typeSelect = el("select"); typeSelect.dataset.measurementType = "";
      for (const [typeValue, label] of TYPES) { const option = el("option", label); option.value = typeValue; option.selected = typeValue === record.measurement_type; typeSelect.append(option); }
      typeSelect.disabled = !editable; typeLabel.append(typeSelect); fields.append(typeLabel); row.append(fields);
      if (historic.length) {
        row.append(el("p", `${historic.map((sku) => labels.get(sku) || `${sku} · 历史引用`).join("；")}。该记录只读；如需继续维护，请复制为新记录并选择活动 SKU。`, "hint muted"));
      }
      renderValues(record, row, editable);
      if (editable) row.append(button("删除尺码记录", "remove-record", "button button-ghost"));
      else if (canWrite && historic.length && !busy && !pending && !loading) {
        row.append(button("复制为新活动 SKU 记录", "copy-record", "button button-ghost"));
      }
      recordsNode.append(row);
    }
  };

  const load = async ({keepDrafts = false, rebase = false} = {}) => {
    loading = true;
    status.textContent = "正在读取尺码与测量记录…";
    if (editor) editor.hidden = !canWrite;
    for (const buttonNode of [addButton, saveButton, refreshButton]) if (buttonNode) buttonNode.disabled = true;
    render();
    try {
      const result = normalizeSizeMeasurements(await request(path));
      if (!result) throw new Error("invalid");
      if (keepDrafts && rebase) {
        const outcome = rebaseMeasurementRecords(baseRecords, drafts, result.records);
        drafts = outcome.records;
        rebaseConflicts = outcome.conflicts;
        needsRefresh = false;
      } else if (!keepDrafts) {
        drafts = result.records.map((record) => structuredClone(record));
      }
      data = result;
      baseRecords = result.records.map((record) => structuredClone(record));
      render();
      status.textContent = data.records.length ? `已读取 ${data.records.length} 条记录。` : "尚无尺码测量记录。";
      card.dataset.sizeMeasurementsRevision = data.revision_id;
      return true;
    } catch {
      if (!data) status.textContent = "读取失败，请刷新页面后重试。";
      else status.textContent = "获取最新版本失败；当前输入仍保留。";
      return false;
    } finally {
      loading = false;
      if (addButton) addButton.disabled = !data || pending !== null;
      if (saveButton) saveButton.disabled = !data;
      if (refreshButton) refreshButton.disabled = !data || pending !== null;
      render();
    }
  };

  const freshRecord = () => ({record_key: `size-${createSubmissionKey()}`, sku_refs: [], size_label: "",
    measurement_type: "body", values: [{dimension: "bust", label_es: "Pecho", unit: "cm", minimum: "", maximum: ""}]});

  addButton?.addEventListener("click", () => {
    if (busy || pending || loading) return;
    drafts = getDraftsFromDom(); drafts.push(freshRecord()); render();
  });
  recordsNode.addEventListener("click", (event) => {
    const action = event.target?.dataset?.action;
    if (!action || busy || pending || loading) return;
    drafts = getDraftsFromDom();
    const row = event.target.closest("[data-measurement-record]");
    const key = row?.dataset.recordKey;
    const record = drafts.find((item) => item.record_key === key);
    if (action === "remove-record") drafts = drafts.filter((item) => item.record_key !== key);
    if (action === "copy-record" && record && measurementRecordHasArchivedSku(record, data?.sku_options)) {
      drafts.push(copyMeasurementRecordForActiveSku(record, `size-${createSubmissionKey()}`));
    }
    if (action === "add-value" && record) record.values.push({dimension: "", label_es: "", unit: "cm", minimum: "", maximum: ""});
    if (action === "remove-value" && record) {
      const index = Array.from(row.querySelectorAll("[data-measurement-value]")).indexOf(event.target.closest("[data-measurement-value]"));
      record.values.splice(index, 1);
    }
    render();
  });

  refreshButton?.addEventListener("click", async () => {
    if (pending || confirmation || busy) return;
    drafts = getDraftsFromDom();
    const refreshed = await load({keepDrafts: true, rebase: true});
    if (refreshed) status.textContent = rebaseConflicts
      ? `已获取最新版本并保留当前输入；有 ${rebaseConflicts} 条记录存在并发改动，确认保存会采用当前表单内容。`
      : "已获取最新版本；当前输入已与新版本合并并保留，请确认后重新保存。";
  });

  const submitPending = async () => {
    if (!pending || busy || loading) return;
    busy = true; saveButton.disabled = true; if (addButton) addButton.disabled = true;
    if (reasonInput) reasonInput.readOnly = true;
    status.textContent = "正在保存尺码与测量记录…请勿重复编辑。";
    render();
    try {
      const result = await request(path, {method: "POST", body: pending.body, key: pending.key});
      if (!result || typeof result.revision_id !== "string" || !Array.isArray(result.records)
          || typeof result.replayed !== "boolean") throw Object.assign(new Error(), {kind: "unknown"});
      const normalized = normalizeSizeMeasurements({...data, revision_id: result.revision_id, records: result.records});
      if (!normalized) throw Object.assign(new Error(), {kind: "unknown"});
      data = normalized; drafts = normalized.records.map((record) => structuredClone(record));
      baseRecords = normalized.records.map((record) => structuredClone(record));
      pending = null; reasonInput.value = ""; reasonInput.readOnly = false;
      needsRefresh = false; rebaseConflicts = 0;
      if (refreshButton) refreshButton.hidden = true;
      status.textContent = result.replayed ? "已保存（重复请求安全重放）。" : "已保存。";
      card.dataset.sizeMeasurementsRevision = data.revision_id;
      render();
    } catch (error) {
      if (error?.kind === "known") {
        pending = null;
        if (["revision_conflict", "revision_chain_mismatch", "size_measurements_conflict", "sku_not_active_for_product"].includes(error.reason)) {
          needsRefresh = true;
          if (refreshButton) refreshButton.hidden = false;
        }
        status.textContent = error.message;
        reasonInput.readOnly = false;
      } else {
        status.textContent = "保存结果未知；为避免重复写入，表单已冻结。请点击同一保存按钮用原请求重试。";
      }
    } finally {
      busy = false;
      if (saveButton) saveButton.disabled = false;
      if (addButton) addButton.disabled = pending !== null;
      if (refreshButton) refreshButton.disabled = pending !== null;
      if (reasonInput && !pending) reasonInput.readOnly = false;
      render();
    }
  };

  saveButton?.addEventListener("click", () => {
    if (!canWrite || busy || loading || !data) return;
    if (pending) { void submitPending(); return; }
    if (needsRefresh) { status.textContent = "请先获取最新版本；当前输入已保留。"; return; }
    const records = getDraftsFromDom();
    const reason = reasonInput?.value || "";
    const validation = validateMeasurementRecords(records, reason);
    if (validation) { status.textContent = validation; return; }
    drafts = structuredClone(records);
    const message = rebaseConflicts
      ? `将保存 ${records.length} 条记录；其中 ${rebaseConflicts} 条存在并发改动，继续后会以当前表单内容覆盖这些改动。`
      : `将保存 ${records.length} 条尺码测量记录。`;
    confirmation = {records: structuredClone(records), reason: reason.trim(), message};
    render();
    status.textContent = "请核对保存内容并在下方确认，或返回编辑。";
  });

  confirmButton?.addEventListener("click", () => {
    if (!confirmation || busy || loading || pending || !data) return;
    pending ||= {body: {
      expected_revision_id: data.revision_id,
      records: structuredClone(confirmation.records),
      change_reason: confirmation.reason,
    }, key: createSubmissionKey()};
    drafts = structuredClone(confirmation.records);
    confirmation = null;
    render();
    void submitPending();
  });

  cancelConfirmationButton?.addEventListener("click", () => {
    if (!confirmation || busy || loading) return;
    confirmation = null;
    render();
    status.textContent = "已返回编辑；尚未保存。";
  });

  load();
}

if (typeof document !== "undefined") initSizeMeasurements();
