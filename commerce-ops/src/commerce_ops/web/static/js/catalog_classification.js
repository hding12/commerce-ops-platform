/* 商品导航分类 UI。
 *
 * 分类是独立的导航元数据：本模块只调用冻结的分类 API，不修改 Product Revision、
 * Intake 请求或渠道字段。服务端分类接口暂未装配时保留现有商品卡片，并使用合成
 * 的空分类快照完成可浏览的降级；真实接口上线后同一 DOM 会自动切换到真实数据。
 */

export const CLASSIFICATION_API = "/api/v1/catalog/classifications";
export const CATEGORY_API = "/api/v1/catalog/categories";
export const PENDING_STORAGE_KEY = "commerce-ops.catalog-classification.pending.v1";

export const SYNTHETIC_CLASSIFICATION_FIXTURE = Object.freeze({
  taxonomy_version: 1,
  categories: Object.freeze([
    { category_id: "home-textiles", parent_id: null, label: "家居家纺", sort_order: 0 },
    { category_id: "floor-mats", parent_id: "home-textiles", label: "地垫", sort_order: 1 },
    { category_id: "underwear-socks", parent_id: null, label: "内衣与袜子", sort_order: 2 },
    { category_id: "kids-underwear", parent_id: "underwear-socks", label: "儿童内衣", sort_order: 3 },
    { category_id: "boys-underpants", parent_id: "kids-underwear", label: "男童内裤", sort_order: 4 },
    { category_id: "clothing", parent_id: null, label: "服装", sort_order: 5 },
    { category_id: "women-clothing", parent_id: "clothing", label: "女士服装", sort_order: 6 },
    { category_id: "women-camisoles", parent_id: "women-clothing", label: "吊带衫", sort_order: 7 },
  ]),
  items: Object.freeze([]),
  can_write: false,
  can_manage: false,
});

export function normalizeClassificationPayload(payload) {
  const data = payload && typeof payload === "object" && payload.data ? payload.data : payload;
  if (!data || typeof data !== "object") throw new Error("分类响应格式无效");
  return {
    taxonomy_version: Number.isInteger(data.taxonomy_version) ? data.taxonomy_version : 0,
    categories: Array.isArray(data.categories) ? data.categories.filter(validCategory) : [],
    items: Array.isArray(data.items) ? data.items.filter(validItem) : [],
    can_write: Boolean(data.can_write),
    can_manage: Boolean(data.can_manage),
  };
}

function validCategory(value) {
  return value && typeof value.category_id === "string" && typeof value.label === "string"
    && (value.parent_id === null || typeof value.parent_id === "string");
}

function validItem(value) {
  return value && typeof value.product_key === "string"
    && (value.category_id === null || typeof value.category_id === "string");
}

export function categoryMap(categories) {
  return new Map((categories || []).map((category) => [category.category_id, category]));
}

export function categoryPathIds(categoryId, categories) {
  const byId = categoryMap(categories);
  const ids = [];
  const seen = new Set();
  let current = categoryId;
  while (current && !seen.has(current)) {
    seen.add(current);
    const category = byId.get(current);
    if (!category) break;
    ids.unshift(current);
    current = category.parent_id;
  }
  return ids;
}

export function categoryPathLabel(categoryId, categories) {
  const byId = categoryMap(categories);
  return categoryPathIds(categoryId, categories).map((id) => byId.get(id)?.label || id).join(" / ");
}

export function categoryTree(categories) {
  const sorted = [...(categories || [])].sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0));
  const children = new Map();
  for (const category of sorted) {
    const key = category.parent_id || null;
    if (!children.has(key)) children.set(key, []);
    children.get(key).push(category);
  }
  return { sorted, children };
}

export function itemBelongsToCategory(item, categoryId) {
  if (!categoryId) return true;
  return Array.isArray(item?.category_path) && item.category_path.includes(categoryId);
}

export function filterClassificationItems(items, { query = "", categoryId = "" } = {}) {
  const needle = String(query || "").trim().toLocaleLowerCase();
  return (items || []).filter((item) => {
    const textMatch = !needle || `${item.product_key} ${item.name || ""}`.toLocaleLowerCase().includes(needle);
    return textMatch && itemBelongsToCategory(item, categoryId);
  });
}

export function freezeClassificationRequest(body, key = newOpaqueId()) {
  const bodyText = typeof body === "string" ? body : JSON.stringify(body);
  return Object.freeze({ bodyText, key });
}

export function buildClassificationBody(updates, changeReason = "web_catalog_classification") {
  return {
    updates: updates.map((update) => ({
      product_key: update.product_key,
      category_id: update.category_id ?? null,
      expected_version: Number.isInteger(update.expected_version) ? update.expected_version : 0,
    })),
    change_reason: changeReason,
  };
}

function newOpaqueId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return `catalog-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function newCategoryId() {
  const token = globalThis.crypto?.randomUUID ? globalThis.crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `custom-${token}`;
}

function csrfToken() {
  return document.querySelector('meta[name="csrf-token"]')?.content || "";
}

function readPending() {
  try {
    const raw = globalThis.sessionStorage?.getItem(pendingStorageKey());
    if (!raw) return null;
    const value = JSON.parse(raw);
    return value && typeof value.bodyText === "string" && typeof value.key === "string" ? value : null;
  } catch (_) { return null; }
}

function writePending(pending) {
  try { globalThis.sessionStorage?.setItem(pendingStorageKey(), JSON.stringify(pending)); } catch (_) { /* private mode */ }
}

function clearPending() {
  try { globalThis.sessionStorage?.removeItem(pendingStorageKey()); } catch (_) { /* private mode */ }
}

function pendingStorageKey() {
  const actor = (document.querySelector('meta[name="app-actor"]')?.content || "anonymous").replace(/[^A-Za-z0-9_.-]/g, "_");
  const page = (window.location.pathname || "/").replace(/[^A-Za-z0-9_.-]/g, "_");
  return `${PENDING_STORAGE_KEY}.${actor}.${page}`;
}

async function getJson(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" }, credentials: "same-origin" });
  let payload = null;
  try { payload = await response.json(); } catch (_) { /* handled below */ }
  if (!response.ok) {
    const error = new Error(payload?.error?.message || "分类服务暂时不可用");
    error.status = response.status;
    throw error;
  }
  return payload;
}

async function postFrozen(path, pending) {
  const response = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-CSRF-Token": csrfToken(),
      "Idempotency-Key": pending.key,
    },
    body: pending.bodyText,
  });
  let payload = null;
  try { payload = await response.json(); } catch (_) { /* unknown result */ }
  if (!payload || typeof payload !== "object") {
    const error = new Error("分类服务返回空结果");
    error.status = 0;
    throw error;
  }
  if (!payload.data || typeof payload.data !== "object"
      || (!Array.isArray(payload.data.items) && !Array.isArray(payload.data.categories))) {
    const error = new Error("分类服务返回结构不完整");
    error.status = 0;
    throw error;
  }
  if (!response.ok) {
    const error = new Error(payload?.error?.message || "分类保存失败");
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

function setText(node, value) { if (node) node.textContent = value; }
function show(node, value = true) { if (node) node.hidden = !value; }

function updateUrl(query, categoryId) {
  const url = new URL(window.location.href);
  if (query) url.searchParams.set("q", query); else url.searchParams.delete("q");
  if (categoryId) url.searchParams.set("category", categoryId); else url.searchParams.delete("category");
  window.history.pushState({}, "", `${url.pathname}${url.search}${url.hash}`);
}

function renderCategoryOptions(select, categories, includeUnclassified = false) {
  if (!select) return;
  const current = select.value;
  select.replaceChildren(new Option("选择类目", ""));
  if (includeUnclassified) select.append(new Option("明确标记为待分类", "__unclassified__"));
  for (const category of categoryTree(categories).sorted) {
    const prefix = "　".repeat(Math.max(0, categoryPathIds(category.category_id, categories).length - 1));
    select.append(new Option(`${prefix}${category.label}`, category.category_id));
  }
  if ([...select.options].some((option) => option.value === current)) select.value = current;
}

function renderTree(root, categories, items, activeId, onSelect) {
  const list = root?.querySelector("[data-taxonomy-list]");
  if (!list) return;
  const { children } = categoryTree(categories);
  const counts = new Map();
  for (const category of categories) counts.set(category.category_id, items.filter((item) => itemBelongsToCategory(item, category.category_id)).length);
  list.replaceChildren();
  const append = (parent, depth) => {
    for (const category of children.get(parent) || []) {
      const li = document.createElement("li");
      li.className = "taxonomy-node";
      const button = document.createElement("button");
      button.type = "button";
      button.className = `taxonomy-link${activeId === category.category_id ? " is-active" : ""}`;
      button.dataset.categoryId = category.category_id;
      button.style.setProperty("--taxonomy-depth", String(depth));
      button.innerHTML = `<span>${escapeHtml(category.label)}</span><span class="taxonomy-count">${counts.get(category.category_id) || 0}</span>`;
      button.addEventListener("click", () => onSelect(category.category_id));
      li.append(button);
      append(li, depth + 1);
      list.append(li);
    }
  };
  append(null, 0);
}

function escapeHtml(value) {
  const div = document.createElement("div");
  div.textContent = value;
  return div.innerHTML;
}

function applyCardState(root, items, categories, query, categoryId) {
  const itemByKey = new Map(items.map((item) => [item.product_key, item]));
  const cards = [...root.querySelectorAll("[data-product-card]")];
  let visible = 0;
  for (const card of cards) {
    const raw = itemByKey.get(card.dataset.productKey) || {};
    const item = { ...raw, product_key: card.dataset.productKey, name: raw.name || card.dataset.productName, category_id: raw.category_id || null, category_path: raw.category_path || [] };
    const textMatch = filterClassificationItems([item], { query, categoryId }).length > 0;
    card.hidden = !textMatch;
    if (textMatch) visible += 1;
    const path = card.querySelector("[data-category-path]");
    const source = card.querySelector("[data-classification-source]");
    const label = item.category_id ? categoryPathLabel(item.category_id, categories) : "待分类";
    if (path && item.category_id) path.textContent = label;
    if (source) {
      source.textContent = item.classification_source === "suggested" ? "系统建议 · 可人工调整" : item.classification_source === "manual" ? "人工分类" : "尚未分类";
      source.hidden = !item.classification_source;
    }
    card.dataset.categoryId = item.category_id || "";
  }
  return { visible, total: cards.length };
}

function listStateFromUrl() {
  const params = new URL(window.location.href).searchParams;
  return { query: params.get("q") || "", categoryId: params.get("category") || "" };
}

async function initList(root) {
  const search = root.querySelector("[data-catalog-search]");
  const status = root.querySelector("[data-catalog-filter-status]");
  const taxonomy = document.querySelector("[data-taxonomy-tree]");
  const cardsRoot = document.querySelector(".catalog-browser") || document;
  const cards = [...document.querySelectorAll("[data-product-card]")];
  const state = { categories: [], items: [], taxonomyVersion: 0, selected: new Set(), query: "", categoryId: "" };
  const pendingRow = root.querySelector("[data-catalog-pending]");
  const pendingMessage = root.querySelector("[data-catalog-pending-message]");
  const actionStatus = root.querySelector("[data-catalog-action-status]");

  function render() {
    if (search && search.value !== state.query) search.value = state.query;
    const result = applyCardState(cardsRoot, state.items, state.categories, state.query, state.categoryId);
    renderTree(taxonomy, state.categories, state.items, state.categoryId, (id) => { state.categoryId = id; updateUrl(state.query, id); render(); });
    setText(status, `${result.visible} / ${result.total} 件商品`);
  }

  function applyPayload(payload, fallback = false) {
    const normalized = normalizeClassificationPayload(payload);
    state.categories = normalized.categories;
    state.items = normalized.items;
    state.taxonomyVersion = normalized.taxonomy_version;
    if (taxonomy) setText(taxonomy.querySelector("[data-taxonomy-status]"), fallback ? "分类服务暂不可用，已保留商品卡片" : "选择类目查看商品");
    renderCategoryOptions(root.querySelector("[data-bulk-category]"), state.categories, true);
    renderCategoryOptions(document.querySelector("[data-category-parent]"), state.categories, false);
    const target = document.querySelector("[data-category-target]");
    if (target) {
      const selected = target.value;
      target.replaceChildren(new Option("新建类目", ""));
      for (const category of categoryTree(state.categories).sorted) target.append(new Option(categoryPathLabel(category.category_id, state.categories), category.category_id));
      target.value = selected;
    }
    render();
  }

  async function load() {
    try {
      const payload = await getJson(CLASSIFICATION_API);
      applyPayload(payload);
    } catch (error) {
      applyPayload({ ...SYNTHETIC_CLASSIFICATION_FIXTURE, items: cards.map((card) => ({ product_key: card.dataset.productKey, category_id: null, category_path: [], classification_source: "unclassified", classification_version: 0, needs_refinement: false })) }, true);
      setText(actionStatus, "分类暂不可用，原商品卡片仍可使用；请稍后刷新重试。");
    }
  }

  function selectedUpdates(categoryId) {
    return [...state.selected].map((productKey) => {
      const item = state.items.find((entry) => entry.product_key === productKey);
      return { product_key: productKey, category_id: categoryId === "__unclassified__" ? null : categoryId, expected_version: item?.classification_version ?? 0 };
    });
  }

  function updateSelectionUi() {
    const bulk = root.querySelector("[data-catalog-bulk]");
    setText(root.querySelector("[data-selected-count]"), String(state.selected.size));
    show(bulk, state.selected.size > 0);
    for (const card of cards) {
      const checkbox = card.querySelector("[data-product-select]");
      if (checkbox) checkbox.checked = state.selected.has(card.dataset.productKey);
    }
  }

  async function submitClassification(pending, updates) {
    writePending(pending);
    setText(actionStatus, "正在保存分类…");
    try {
      const payload = await postFrozen(CLASSIFICATION_API, { ...pending, endpoint: CLASSIFICATION_API });
      clearPending();
      const data = payload?.data || payload || {};
      const returned = Array.isArray(data.items) ? data.items : [];
      const byKey = new Map(state.items.map((item) => [item.product_key, item]));
      for (const item of returned) byKey.set(item.product_key, item);
      state.items = [...byKey.values()];
      state.selected.clear();
      updateSelectionUi();
      setText(actionStatus, data.replayed ? "分类请求已安全重放。" : "分类已保存。");
      await load();
    } catch (error) {
      if (error.status === 409 || error.status === 412) {
        setText(actionStatus, "分类版本已变化，已刷新最新分类；请重新选择后再保存。");
        await load();
        return;
      }
      setText(actionStatus, "请求结果未知，原请求已保留，可用相同请求安全重试。");
      show(pendingRow);
      setText(pendingMessage, "归类请求结果未知；请使用原请求重试，避免重复创建新操作。");
    }
  }

  root.querySelector("[data-apply-bulk]")?.addEventListener("click", () => {
    if (readPending()) { setText(actionStatus, "存在结果未知的请求，请先重试或刷新确认，暂不能发起新写操作。"); show(pendingRow); return; }
    const value = root.querySelector("[data-bulk-category]")?.value || "";
    if (!value || !state.selected.size) { setText(actionStatus, "请选择商品和目标类目。"); return; }
    const updates = selectedUpdates(value);
    const pending = freezeClassificationRequest(buildClassificationBody(updates));
    void submitClassification(pending, updates);
  });
  root.querySelector("[data-clear-selection]")?.addEventListener("click", () => { state.selected.clear(); updateSelectionUi(); });
  root.querySelector("[data-retry-pending]")?.addEventListener("click", () => {
    const pending = readPending();
    if (pending?.endpoint === CATEGORY_API) {
      void postFrozen(CATEGORY_API, pending).then(async () => { clearPending(); await load(); }).catch(() => setText(actionStatus, "类目重试结果仍未知，请稍后再试。"));
    } else if (pending) void submitClassification(pending, []);
  });
  root.querySelector("[data-dismiss-pending]")?.addEventListener("click", () => { show(pendingRow, false); setText(actionStatus, "待确认请求已收起；确认前不能发起新的分类写操作。"); });
  root.querySelector("[data-clear-category]")?.addEventListener("click", () => { state.categoryId = ""; updateUrl(state.query, ""); render(); });
  search?.addEventListener("input", () => { state.query = search.value; updateUrl(state.query, state.categoryId); render(); });
  for (const card of cards) card.querySelector("[data-product-select]")?.addEventListener("change", (event) => {
    if (event.currentTarget.checked) state.selected.add(card.dataset.productKey); else state.selected.delete(card.dataset.productKey);
    updateSelectionUi();
  });
  window.addEventListener("popstate", () => { Object.assign(state, listStateFromUrl()); render(); });
  Object.assign(state, listStateFromUrl());
  if (readPending()) show(pendingRow);

  const editor = document.querySelector("[data-admin-category-editor]");
  document.querySelector("[data-open-category-editor]")?.addEventListener("click", () => show(editor));
  document.querySelector("[data-close-category-editor]")?.addEventListener("click", () => show(editor, false));
  const categoryTarget = editor?.querySelector("[data-category-target]");
  const categoryIdInput = editor?.querySelector("[data-category-id]");
  const generatedId = editor?.querySelector("[data-generated-category-id]");
  const updateCategoryTarget = () => {
    const category = state.categories.find((entry) => entry.category_id === categoryTarget?.value);
    if (category) {
      if (categoryIdInput) categoryIdInput.value = category.category_id;
      const label = editor.querySelector('[name="label"]');
      const parent = editor.querySelector('[name="parent_id"]');
      const order = editor.querySelector('[name="sort_order"]');
      if (label) label.value = category.label;
      if (parent) parent.value = category.parent_id || "";
      if (order) order.value = String(category.sort_order ?? 0);
      setText(generatedId, "正在编辑既有类目；稳定标识已锁定。");
    } else {
      const id = newCategoryId();
      if (categoryIdInput) categoryIdInput.value = id;
      setText(generatedId, `新建类目标识：${id}（由系统生成，不可修改）`);
    }
  };
  categoryTarget?.addEventListener("change", updateCategoryTarget);
  updateCategoryTarget();
  editor?.querySelector("[data-category-form]")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (readPending()) { setText(editor.querySelector("[data-category-action-status]"), "存在结果未知的请求，请先重试或刷新确认。"); show(pendingRow); return; }
    const form = new FormData(event.currentTarget);
    const body = {
      category_id: String(form.get("category_id") || "").trim(),
      parent_id: String(form.get("parent_id") || "").trim() || null,
      label: String(form.get("label") || "").trim(),
      sort_order: Number(form.get("sort_order") || 0),
      expected_taxonomy_version: state.taxonomyVersion,
    };
    const categoryStatus = editor.querySelector("[data-category-action-status]");
    const pending = freezeClassificationRequest(body);
    setText(categoryStatus, "正在保存类目…");
    try {
      const payload = await postFrozen(CATEGORY_API, { ...pending, endpoint: CATEGORY_API });
      clearPending();
      const data = payload?.data || payload;
      state.taxonomyVersion = data.taxonomy_version;
      state.categories = data.categories || state.categories;
      renderCategoryOptions(root.querySelector("[data-bulk-category]"), state.categories, true);
      renderCategoryOptions(editor.querySelector("[data-category-parent]"), state.categories, false);
      await load();
      setText(categoryStatus, data.replayed ? "类目请求已安全重放。" : "类目已保存。");
    } catch (error) {
      setText(categoryStatus, error.status === 409 || error.status === 412 ? "类目版本已变化，请刷新后重试。" : "结果未知，原请求已保留在当前会话，可安全重试。");
      if (!error.status) { writePending({ ...pending, endpoint: CATEGORY_API }); show(pendingRow); }
    }
  });
  render();
  await load();
  updateSelectionUi();
}

async function initDetail(root) {
  const productKey = root.dataset.productKey;
  const path = root.querySelector("[data-detail-category-path]");
  const source = root.querySelector("[data-detail-classification-source]");
  const select = root.querySelector("[data-detail-category-select]");
  const editor = root.querySelector("[data-detail-classification-editor]");
  const status = root.querySelector("[data-detail-category-status]");
  const pendingRow = root.querySelector("[data-detail-pending]");
  const pendingMessage = root.querySelector("[data-detail-pending-message]");
  let snapshot = null;
  let categories = [];
  async function load() {
    try {
      const payload = normalizeClassificationPayload(await getJson(CLASSIFICATION_API));
      categories = payload.categories;
      snapshot = payload.items.find((item) => item.product_key === productKey) || { product_key: productKey, category_id: null, classification_version: 0 };
      const label = snapshot.category_id ? categoryPathLabel(snapshot.category_id, payload.categories) : "待分类";
      setText(path, label);
      setText(source, snapshot.classification_source === "suggested" ? "系统建议 · 可人工调整" : snapshot.classification_source === "manual" ? "人工分类" : "尚未分类");
      renderCategoryOptions(select, payload.categories, true);
      if (select) select.value = snapshot.category_id || "__unclassified__";
    } catch (_) {
      setText(path, "分类暂不可用，商品资料仍可正常查看。");
      setText(source, "分类服务暂不可用");
    }
  }
  root.querySelector("[data-edit-detail-category]")?.addEventListener("click", () => show(editor));
  root.querySelector("[data-cancel-detail-category]")?.addEventListener("click", () => show(editor, false));
  root.querySelector("[data-save-detail-category]")?.addEventListener("click", async () => {
    if (!snapshot || !select) return;
    if (readPending()) { setText(status, "存在结果未知的请求，请先重试或刷新确认。"); show(pendingRow); return; }
    const body = buildClassificationBody([{ product_key: productKey, category_id: select.value === "__unclassified__" ? null : select.value, expected_version: snapshot.classification_version ?? 0 }], "web_product_detail_classification");
    const pending = freezeClassificationRequest(body);
    setText(status, "正在保存分类…");
    try {
      const payload = await postFrozen(CLASSIFICATION_API, { ...pending, endpoint: CLASSIFICATION_API });
      clearPending();
      const item = (payload?.data?.items || [])[0];
      if (item) snapshot = item;
      setText(path, snapshot.category_id ? categoryPathLabel(snapshot.category_id, categories) || snapshot.category_id : "待分类");
      setText(status, payload?.data?.replayed ? "分类请求已安全重放。" : "分类已保存。");
      show(editor, false);
      await load();
    } catch (error) {
      if (!error.status) { writePending({ ...pending, endpoint: CLASSIFICATION_API }); show(pendingRow); setText(pendingMessage, "归类请求结果未知；可用相同请求安全重试。"); }
      setText(status, error.status === 409 || error.status === 412 ? "分类版本已变化，请重新读取后再保存。" : "结果未知，原请求已保留；请稍后用相同请求重试。");
    }
  });
  root.querySelector("[data-detail-retry-pending]")?.addEventListener("click", async () => {
    const pending = readPending();
    if (!pending || pending.endpoint !== CLASSIFICATION_API) return;
    try { await postFrozen(CLASSIFICATION_API, pending); clearPending(); show(pendingRow, false); await load(); setText(status, "分类请求已安全重试并刷新。"); }
    catch (_) { setText(status, "重试结果仍未知，请稍后再试。"); }
  });
  root.querySelector("[data-detail-dismiss-pending]")?.addEventListener("click", () => show(pendingRow, false));
  if (readPending()) { show(pendingRow); setText(pendingMessage, "存在上一次结果未知的分类请求，请先确认或重试。"); }
  await load();
}

export function initCatalogClassification(documentRoot = globalThis.document) {
  if (!documentRoot) return;
  const listRoot = documentRoot.querySelector("[data-catalog-classification]");
  const detailRoot = documentRoot.querySelector("[data-product-classification]");
  if (listRoot) void initList(listRoot);
  if (detailRoot) void initDetail(detailRoot);
}

if (typeof document !== "undefined") initCatalogClassification(document);
