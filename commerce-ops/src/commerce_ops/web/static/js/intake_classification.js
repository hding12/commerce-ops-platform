/* 入库审核页的只读分类建议。
 * 此模块只读取 suggestion API 并渲染提示，不把 category_id/category_path 写入任何
 * Intake 表单或提交 body；人工审核仍可在商品入库后从商品库修改分类。
 */

export const SUGGESTION_API = "/api/v1/catalog/classification-suggestion";

export function suggestionQuery({ name = "", productTypeKey = "" } = {}) {
  const params = new URLSearchParams();
  if (name.trim()) params.set("name", name.trim());
  if (productTypeKey.trim()) params.set("product_type_key", productTypeKey.trim());
  return params.toString();
}

export function suggestionText(value, categories = []) {
  const data = value?.data || value;
  if (!data || typeof data !== "object") return "暂时没有可用的类目建议。";
  if (!data.category_id) return "暂未识别到明确类目；入库后可人工归类。";
  const labels = new Map((categories || []).map((category) => [category.category_id, category.label]));
  const ids = Array.isArray(data.category_path) ? data.category_path.filter((entry) => typeof entry === "string") : [];
  if (!ids.length || ids.some((entry) => !labels.has(entry))) return "类目建议暂不可用；入库后可人工归类。";
  const path = ids.map((entry) => labels.get(entry));
  return `类目建议：${path.length ? path.join(" / ") : data.category_id}${data.needs_refinement ? "（建议入库后进一步细分）" : ""}。该建议只供审核参考，不会阻塞入库。`;
}

async function loadSuggestion(root, isCurrent = () => true) {
  const name = root.querySelector("[data-intake-product-name]")?.value || document.querySelector("[data-intake-product-name]")?.value || root.dataset.productName || "";
  const productTypeKey = root.querySelector("[data-intake-product-type]")?.value || document.querySelector("[data-intake-product-type]")?.value || root.dataset.productTypeKey || "";
  const status = root.querySelector("[data-intake-classification-status]");
  const query = suggestionQuery({ name, productTypeKey });
  if (!query) { if (status) status.textContent = "填写商品名称后显示只读类目建议。"; return; }
  try {
    const response = await fetch(`${SUGGESTION_API}?${query}`, { headers: { Accept: "application/json" }, credentials: "same-origin" });
    const payload = await response.json();
    if (!response.ok) throw new Error("suggestion unavailable");
    let categories = [];
    try {
      const taxonomy = await fetch("/api/v1/catalog/classifications", { headers: { Accept: "application/json" }, credentials: "same-origin" });
      if (taxonomy.ok) categories = (await taxonomy.json())?.data?.categories || [];
    } catch (_) { /* suggestion remains non-blocking */ }
    if (isCurrent() && status) status.textContent = suggestionText(payload, categories);
  } catch (_) {
    if (isCurrent() && status) status.textContent = "类目建议暂不可用；不影响入库，请继续人工审核。";
  }
}

export function initIntakeClassification(documentRoot = globalThis.document) {
  if (!documentRoot) return;
  const root = documentRoot.querySelector("[data-intake-classification]");
  if (!root) return;
  let timer = null;
  let generation = 0;
  const refresh = () => {
    if (timer) clearTimeout(timer);
    const current = ++generation;
    timer = setTimeout(() => { void loadSuggestion(root, () => generation === current); }, 300);
  };
  documentRoot.addEventListener("input", (event) => {
    if (event.target?.matches?.("[data-intake-product-name]")) refresh();
  });
  documentRoot.addEventListener("change", (event) => {
    if (event.target?.matches?.("[data-intake-product-type], [data-ptype]")) refresh();
  });
  documentRoot.addEventListener("intake:content-rendered", refresh);
  refresh();
}

if (typeof document !== "undefined") initIntakeClassification(document);
