/* 商品导航分类 UI。
 *
 * 分类是独立的导航元数据：本模块只调用冻结的分类 API，不修改 Product Revision、
 * Intake 请求或渠道字段。服务端分类接口暂未装配时保留现有商品卡片并进入只读
 * 降级；真实接口上线后同一 DOM 会自动切换到真实数据。
 */

export const CLASSIFICATION_API = "/api/v1/catalog/classifications";
export const CATEGORY_API = "/api/v1/catalog/categories";
export const PENDING_STORAGE_KEY = "commerce-ops.catalog-classification.pending.v1";

export function normalizeClassificationPayload(payload) {
  const data = payload && typeof payload === "object" && payload.data ? payload.data : payload;
  if (!data || typeof data !== "object" || !Number.isInteger(data.taxonomy_version) || data.taxonomy_version < 1
      || !Array.isArray(data.categories) || !Array.isArray(data.items)
      || typeof data.can_write !== "boolean" || typeof data.can_manage !== "boolean") {
    throw new Error("分类响应格式不完整");
  }
  const categories = data.categories;
  const items = data.items;
  if (categories.some((category) => !validCategory(category))) throw new Error("分类树节点无效");
  const categoryIds = new Set(categories.map((category) => category.category_id));
  if (categoryIds.size !== categories.length) throw new Error("分类树包含重复节点");
  for (const category of categories) {
    const seen = new Set([category.category_id]);
    let parent = category.parent_id;
    let depth = 1;
    while (parent !== null) {
      if (!categoryIds.has(parent) || seen.has(parent) || depth >= 3) throw new Error("分类树层级或父节点无效");
      seen.add(parent);
      parent = categories.find((entry) => entry.category_id === parent).parent_id;
      depth += 1;
    }
  }
  const productKeys = new Set();
  for (const item of items) {
    if (!validItem(item) || productKeys.has(item.product_key)) throw new Error("商品分类快照无效");
    productKeys.add(item.product_key);
    if (item.category_id !== null && !categoryIds.has(item.category_id)) throw new Error("商品分类节点不存在");
    const expectedPath = item.category_id === null ? [] : categoryPathIds(item.category_id, categories);
    if (item.category_path.length > 3 || JSON.stringify(expectedPath) !== JSON.stringify(item.category_path)) {
      throw new Error("商品分类路径无效");
    }
  }
  return { taxonomy_version: data.taxonomy_version, categories, items, can_write: data.can_write, can_manage: data.can_manage };
}

function validCategory(value) {
  return value && typeof value.category_id === "string" && typeof value.label === "string"
    && value.label.trim() && Number.isInteger(value.sort_order) && value.sort_order >= 0
    && (value.parent_id === null || typeof value.parent_id === "string");
}

function validItem(value) {
  return value && typeof value.product_key === "string"
    && (value.category_id === null || typeof value.category_id === "string")
    && Array.isArray(value.category_path) && value.category_path.every((entry) => typeof entry === "string")
    && ["manual", "suggested", "unclassified"].includes(value.classification_source)
    && Number.isInteger(value.classification_version) && value.classification_version >= 0
    && typeof value.needs_refinement === "boolean";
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
  const ordered = [];
  const visit = parent => { for (const node of children.get(parent) || []) { ordered.push(node); visit(node.category_id); } };
  visit(null);
  return { sorted: ordered, children };
}

export function itemBelongsToCategory(item, categoryId) {
  if (!categoryId) return true;
  if (categoryId === "__unclassified__") return item?.category_id == null;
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
  try {
    const encoded = JSON.stringify(pending);
    globalThis.sessionStorage.setItem(pendingStorageKey(), encoded);
    return globalThis.sessionStorage.getItem(pendingStorageKey()) === encoded;
  } catch (_) { return false; }
}

function clearPending() {
  try { globalThis.sessionStorage?.removeItem(pendingStorageKey()); } catch (_) { /* private mode */ }
  document.querySelectorAll("[data-catalog-pending], [data-detail-pending]").forEach(node => { node.hidden = true; });
}

function pendingStorageKey() {
  const actor = (document.querySelector("[data-pending-actor]")?.dataset.pendingActor
    || document.querySelector('meta[name="app-actor"]')?.content
    || document.querySelector(".account-name")?.textContent
    || "anonymous").trim().replace(/[^A-Za-z0-9_.-]/g, "_");
  const page = (window.location.pathname || "/").replace(/[^A-Za-z0-9_.-]/g, "_");
  return pendingScope(actor, page);
}

export function pendingScope(actor, page) {
  const safeActor = String(actor || "anonymous").trim().replace(/[^A-Za-z0-9_.-]/g, "_");
  const safePage = String(page || "/").replace(/[^A-Za-z0-9_.-]/g, "_");
  return `${PENDING_STORAGE_KEY}.${safeActor}.${safePage}`;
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
  if (!response.ok) {
    const reason = payload?.error?.details?.reason;
    const explanation = reason === "invalid_taxonomy" ? "类目不能重名、循环嵌套或超过三级，请检查名称和上级类目。"
      : response.status === 403 ? "当前账号无权执行此操作。"
      : response.status === 409 || response.status === 412 ? "分类已变化，请刷新后重新选择。"
      : "保存未通过校验，请检查所选商品、类目和填写内容。";
    const error = new Error(explanation);
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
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
  return payload;
}

function setText(node, value) { if (node) node.textContent = value; }
function show(node, value = true) { if (node) node.hidden = !value; }

export function classifyWriteError(status) {
  if (status === 409 || status === 412) return "conflict";
  if (!Number.isInteger(status) || status === 0 || status >= 500) return "unknown";
  if (status >= 400 && status < 500) return "rejected";
  return "unknown";
}

function isUnknownWriteError(error) {
  return classifyWriteError(error?.status) === "unknown";
}

function isConflictError(error) {
  return classifyWriteError(error?.status) === "conflict";
}

function setWriteBusy(root, busy) {
  root.dataset.writeBusy = busy ? "1" : "0";
  root.querySelectorAll("[data-apply-bulk], [data-retry-pending], [data-category-form] button, [data-save-detail-category], [data-detail-retry-pending]")
    .forEach((node) => { node.disabled = busy || root.dataset.classificationAvailable === "0"; });
}

export function validateClassificationSuccess(payload, updates) {
  const data = payload?.data;
  if (!data || typeof data.replayed !== "boolean" || !Array.isArray(data.items) || data.items.length !== updates.length || data.items.some(item => !validItem(item))) throw Object.assign(new Error("分类成功响应缺少完整商品结果"), { status: 0 });
  const byKey = new Map(data.items.map((item) => [item?.product_key, item]));
  for (const update of updates) {
    const item = byKey.get(update.product_key);
    if (!item || !Number.isInteger(item.classification_version)
        || item.classification_version !== update.expected_version + 1
        || item.category_id !== (update.category_id ?? null)) {
      throw Object.assign(new Error("分类成功响应未覆盖全部目标或版本"), { status: 0 });
    }
  }
  return data;
}

export function validateCategorySuccess(payload, categoryId, expectedVersion = null) {
  const data = payload?.data;
  if (!data || typeof data.replayed !== "boolean" || !Number.isInteger(data.taxonomy_version) || !Array.isArray(data.categories) || data.categories.some(category => !validCategory(category))
      || (Number.isInteger(expectedVersion) && data.taxonomy_version !== expectedVersion + 1)
      || !data.categories.some((category) => category?.category_id === categoryId)) {
    throw Object.assign(new Error("类目成功响应缺少完整目标或版本"), { status: 0 });
  }
  return data;
}

function updateUrl(query, categoryId) {
  const url = new URL(window.location.href);
  if (query) url.searchParams.set("q", query); else url.searchParams.delete("q");
  if (categoryId) url.searchParams.set("category", categoryId); else url.searchParams.delete("category");
  window.history.pushState({}, "", `${url.pathname}${url.search}${url.hash}`);
}

function renderCategoryOptions(select, categories, includeUnclassified = false) {
  if (!select) return;
  const current = select.value;
  select.replaceChildren(new Option(select.matches("[data-category-parent]") ? "无（顶级类目）" : "选择类目", ""));
  if (includeUnclassified) select.append(new Option("明确标记为待分类", "__unclassified__"));
  for (const category of categoryTree(categories).sorted) {
    const prefix = "　".repeat(Math.max(0, categoryPathIds(category.category_id, categories).length - 1));
    select.append(new Option(categoryPathLabel(category.category_id, categories), category.category_id));
  }
  if ([...select.options].some((option) => option.value === current)) select.value = current;
}

function renderTree(root, categories, items, activeId, expanded, onSelect) {
  const list = root?.querySelector("[data-taxonomy-list]");
  if (!list) return;
  const { children } = categoryTree(categories);
  const counts = new Map();
  for (const category of categories) counts.set(category.category_id, items.filter((item) => itemBelongsToCategory(item, category.category_id)).length);
  list.replaceChildren();
  const append = (parentId, depth, container) => {
    for (const category of children.get(parentId) || []) {
      const li = document.createElement("li");
      li.className = "taxonomy-node";
      const button = document.createElement("button");
      button.type = "button";
      button.className = `taxonomy-link${activeId === category.category_id ? " is-active" : ""}`;
      button.dataset.categoryId = category.category_id;
      button.style.setProperty("--taxonomy-depth", String(depth));
      button.innerHTML = `<span>${escapeHtml(category.label)}</span><span class="taxonomy-count">${counts.get(category.category_id) || 0}</span>`;
      button.addEventListener("click", () => onSelect(category.category_id));
      const row = document.createElement("div");
      row.className = "taxonomy-row";
      row.append(button);
      li.append(row);
      container.append(li);
      const childCategories = children.get(category.category_id) || [];
      if (childCategories.length) {
        const childList = document.createElement("ul");
        childList.className = "taxonomy-list taxonomy-list-nested";
        childList.id = `taxonomy-children-${category.category_id}`;
        childList.hidden = !expanded.has(category.category_id);
        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "taxonomy-toggle";
        toggle.dataset.categoryToggle = category.category_id;
        toggle.setAttribute("aria-controls", childList.id);
        const syncToggle = () => {
          toggle.setAttribute("aria-expanded", String(!childList.hidden));
          toggle.setAttribute("aria-label", `${childList.hidden ? "展开" : "收起"}${category.label}子类`);
          toggle.textContent = childList.hidden ? "▸" : "▾";
        };
        syncToggle();
        toggle.addEventListener("click", () => {
          if (expanded.has(category.category_id)) expanded.delete(category.category_id);
          else expanded.add(category.category_id);
          childList.hidden = !expanded.has(category.category_id);
          syncToggle();
        });
        row.append(toggle);
        li.append(childList);
        append(category.category_id, depth + 1, childList);
      }
    }
  };
  if (categories.length) {
    const li = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = `taxonomy-link${activeId === "__unclassified__" ? " is-active" : ""}`;
    button.style.setProperty("--taxonomy-depth", "0");
    button.dataset.categoryId = "__unclassified__";
    button.textContent = `待分类 ${items.filter(item => item.category_id === null).length}`;
    button.addEventListener("click", () => onSelect("__unclassified__"));
    li.append(button); list.append(li);
  }
  append(null, 0, list);
}

function escapeHtml(value) {
  const div = document.createElement("div");
  div.textContent = value;
  return div.innerHTML;
}

export function applyCardState(root, items, categories, query, categoryId) {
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
    if (path && item.classification_source) path.textContent = label;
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
  const state = { categories: [], items: [], taxonomyVersion: 0, selected: new Set(), expanded: new Set(), query: "", categoryId: "", classificationAvailable: true };
  const pendingRow = root.querySelector("[data-catalog-pending]");
  const pendingMessage = root.querySelector("[data-catalog-pending-message]");
  const actionStatus = root.querySelector("[data-catalog-action-status]");

  function revealCategory() {
    for (const id of categoryPathIds(state.categoryId, state.categories)) state.expanded.add(id);
  }

  function render() {
    if (search && search.value !== state.query) search.value = state.query;
    const result = applyCardState(cardsRoot, state.items, state.categories, state.query, state.categoryId);
    renderTree(taxonomy, state.categories, state.items, state.categoryId, state.expanded, (id) => { state.categoryId = id; revealCategory(); updateUrl(state.query, id); render(); });
    setText(status, `${result.visible} / ${result.total} 件商品`);
  }

  function applyPayload(payload, fallback = false) {
    const normalized = normalizeClassificationPayload(payload);
    state.categories = normalized.categories;
    const visibleKeys = new Set(cards.map((card) => card.dataset.productKey));
    state.items = normalized.items.filter((item) => visibleKeys.has(item.product_key));
    state.taxonomyVersion = normalized.taxonomy_version;
    state.classificationAvailable = !fallback;
    for (const card of cards) {
      const checkbox = card.querySelector("[data-product-select]");
      if (checkbox) checkbox.disabled = fallback || !normalized.can_write;
    }
    root.querySelectorAll("[data-apply-bulk], [data-bulk-category]").forEach(node => { node.disabled = fallback || !normalized.can_write; });
    root.dataset.classificationAvailable = fallback ? "0" : "1";
    const categoryEditorButton = document.querySelector("[data-open-category-editor]");
    if (categoryEditorButton) categoryEditorButton.disabled = fallback || !normalized.can_manage;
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
      const normalized = normalizeClassificationPayload(payload);
      if (cards.some((card) => !normalized.items.some((item) => item.product_key === card.dataset.productKey))) {
        throw new Error("分类响应缺少商品记录");
      }
      state.categories = normalized.categories;
      revealCategory();
      applyPayload(normalized);
    } catch (error) {
      state.categoryId = "";
      updateUrl(state.query, "");
      applyPayload({ taxonomy_version: 1, categories: [], items: [], can_write: false, can_manage: false }, true);
      setText(actionStatus, "分类服务暂不可用，已恢复显示全部商品卡片；写入入口已暂时停用，请稍后刷新重试。");
      root.querySelectorAll("[data-apply-bulk], [data-bulk-category]").forEach((node) => { node.disabled = true; });
      document.querySelector("[data-open-category-editor]")?.setAttribute("disabled", "disabled");
      editor?.setAttribute("aria-disabled", "true");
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
    if (state.writeBusy) return;
    const request = { ...pending, endpoint: CLASSIFICATION_API };
    if (!writePending(request)) { setText(actionStatus, "浏览器无法保留重试记录，请允许本地存储后再保存。"); return; }
    state.writeBusy = true;
    setWriteBusy(root, true);
    setText(actionStatus, "正在保存分类…");
    try {
      const payload = await postFrozen(CLASSIFICATION_API, request);
      const body = updates.length ? updates : (JSON.parse(request.bodyText).updates || []);
      const data = validateClassificationSuccess(payload, body);
      clearPending();
      const returned = data.items;
      const byKey = new Map(state.items.map((item) => [item.product_key, item]));
      for (const item of returned) byKey.set(item.product_key, item);
      state.items = [...byKey.values()];
      state.selected.clear();
      updateSelectionUi();
      setText(actionStatus, data.replayed ? "分类请求已安全重放。" : "分类已保存。");
      await load();
    } catch (error) {
      if (isConflictError(error)) {
        clearPending();
        setText(actionStatus, "分类版本已变化，已刷新最新分类；请重新选择后再保存。");
        await load();
      } else if (!isUnknownWriteError(error)) {
        clearPending();
        setText(actionStatus, error.message || "分类保存被拒绝，请检查后重试。");
      } else {
        setText(actionStatus, "请求结果未知，原请求已保留，可用相同请求安全重试。");
        show(pendingRow);
        setText(pendingMessage, "归类请求结果未知；请使用原请求重试，避免重复创建新操作。");
      }
    } finally {
      state.writeBusy = false;
      setWriteBusy(root, false);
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
      if (state.writeBusy) return;
      state.writeBusy = true;
      setWriteBusy(root, true);
      void postFrozen(CATEGORY_API, pending).then(async (payload) => {
        const body = JSON.parse(pending.bodyText);
        validateCategorySuccess(payload, body.category_id, body.expected_taxonomy_version);
        clearPending();
        await load();
      }).catch((error) => {
        if (isConflictError(error) || !isUnknownWriteError(error)) clearPending();
        setText(actionStatus, isUnknownWriteError(error) ? "类目重试结果仍未知，请稍后再试。" : (error.message || "类目保存被拒绝。"));
      }).finally(() => { state.writeBusy = false; setWriteBusy(root, false); });
    } else if (pending) void submitClassification(pending, []);
  });
  root.querySelector("[data-dismiss-pending]")?.addEventListener("click", () => { show(pendingRow, false); setText(actionStatus, "待确认请求已收起；确认前不能发起新的分类写操作。"); });
  document.querySelector("[data-clear-category]")?.addEventListener("click", () => { state.categoryId = ""; updateUrl(state.query, ""); render(); });
  search?.addEventListener("input", () => { state.query = search.value; updateUrl(state.query, state.categoryId); render(); });
  for (const card of cards) card.querySelector("[data-product-select]")?.addEventListener("change", (event) => {
    if (event.currentTarget.checked) state.selected.add(card.dataset.productKey); else state.selected.delete(card.dataset.productKey);
    updateSelectionUi();
  });
  window.addEventListener("popstate", () => { Object.assign(state, listStateFromUrl()); revealCategory(); render(); });
  Object.assign(state, listStateFromUrl());
  if (readPending()) show(pendingRow);

  const editor = document.querySelector("[data-admin-category-editor]");
  document.querySelector("[data-open-category-editor]")?.addEventListener("click", () => show(editor));
  document.querySelector("[data-close-category-editor]")?.addEventListener("click", () => show(editor, false));
  const categoryTarget = editor?.querySelector("[data-category-target]");
  const categoryIdInput = editor?.querySelector("[data-category-id]");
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
    } else {
      const id = newCategoryId();
      if (categoryIdInput) categoryIdInput.value = id;
    }
  };
  categoryTarget?.addEventListener("change", updateCategoryTarget);
  updateCategoryTarget();
  editor?.querySelector("[data-category-form]")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.writeBusy) return;
    if (readPending()) { setText(editor.querySelector("[data-category-action-status]"), "存在结果未知的请求，请先重试或刷新确认。"); show(pendingRow); return; }
    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    const body = {
      category_id: String(form.get("category_id") || "").trim(),
      parent_id: String(form.get("parent_id") || "").trim() || null,
      label: String(form.get("label") || "").trim(),
      sort_order: Number(form.get("sort_order") || 0),
      expected_taxonomy_version: state.taxonomyVersion,
    };
    const categoryStatus = editor.querySelector("[data-category-action-status]");
    const pending = { ...freezeClassificationRequest(body), endpoint: CATEGORY_API };
    if (!writePending(pending)) { setText(categoryStatus, "浏览器无法保留重试记录，请允许本地存储后再保存。"); return; }
    state.writeBusy = true;
    setWriteBusy(root, true);
    setText(categoryStatus, "正在保存类目…");
    try {
      const payload = await postFrozen(CATEGORY_API, pending);
      const data = validateCategorySuccess(payload, body.category_id, body.expected_taxonomy_version);
      clearPending();
      state.taxonomyVersion = data.taxonomy_version;
      state.categories = data.categories || state.categories;
      renderCategoryOptions(root.querySelector("[data-bulk-category]"), state.categories, true);
      renderCategoryOptions(editor.querySelector("[data-category-parent]"), state.categories, false);
      await load();
      formElement.reset();
      if (categoryTarget) categoryTarget.value = "";
      updateCategoryTarget();
      setText(categoryStatus, data.replayed ? "类目请求已安全重放。" : "类目已保存。");
    } catch (error) {
      if (isConflictError(error)) {
        clearPending();
        setText(categoryStatus, "类目版本已变化，请刷新后重试。");
        await load();
      } else if (!isUnknownWriteError(error)) {
        clearPending();
        setText(categoryStatus, error.message || "类目保存被拒绝，请检查后重试。");
      } else {
        setText(categoryStatus, "结果未知，原请求已保留在当前会话，可安全重试。");
        show(pendingRow);
      }
    } finally {
      state.writeBusy = false;
      setWriteBusy(root, false);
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
  let writeBusy = false;
  async function load() {
    try {
      const payload = normalizeClassificationPayload(await getJson(CLASSIFICATION_API));
      root.dataset.classificationAvailable = "1";
      categories = payload.categories;
      snapshot = payload.items.find((item) => item.product_key === productKey);
      if (!snapshot) throw new Error("分类响应缺少当前商品记录");
      const label = snapshot.category_id ? categoryPathLabel(snapshot.category_id, payload.categories) : "待分类";
      setText(path, label);
      setText(source, snapshot.classification_source === "suggested" ? "系统建议 · 可人工调整" : snapshot.classification_source === "manual" ? "人工分类" : "尚未分类");
      renderCategoryOptions(select, payload.categories, true);
      if (select) select.value = snapshot.category_id || "__unclassified__";
      root.querySelector("[data-edit-detail-category]")?.removeAttribute("disabled");
    } catch (_) {
      snapshot = null;
      root.dataset.classificationAvailable = "0";
      setText(path, "分类暂不可用，商品资料仍可正常查看。");
      setText(source, "分类服务暂不可用");
      root.querySelectorAll("[data-edit-detail-category], [data-save-detail-category]").forEach((node) => { node.disabled = true; });
      show(editor, false);
    }
  }
  root.querySelector("[data-edit-detail-category]")?.addEventListener("click", () => show(editor));
  root.querySelector("[data-cancel-detail-category]")?.addEventListener("click", () => show(editor, false));
  root.querySelector("[data-save-detail-category]")?.addEventListener("click", async () => {
    if (!snapshot || !select) return;
    if (writeBusy) return;
    if (readPending()) { setText(status, "存在结果未知的请求，请先重试或刷新确认。"); show(pendingRow); return; }
    const body = buildClassificationBody([{ product_key: productKey, category_id: select.value === "__unclassified__" ? null : select.value, expected_version: snapshot.classification_version ?? 0 }], "web_product_detail_classification");
    const pending = { ...freezeClassificationRequest(body), endpoint: CLASSIFICATION_API };
    if (!writePending(pending)) { setText(status, "浏览器无法保留重试记录，请允许本地存储后再保存。"); return; }
    writeBusy = true;
    setWriteBusy(root, true);
    setText(status, "正在保存分类…");
    try {
      const payload = await postFrozen(CLASSIFICATION_API, pending);
      const data = validateClassificationSuccess(payload, body.updates);
      clearPending();
      const item = data.items.find((entry) => entry?.product_key === productKey);
      snapshot = item;
      setText(path, snapshot.category_id ? categoryPathLabel(snapshot.category_id, categories) || snapshot.category_id : "待分类");
      setText(status, data.replayed ? "分类请求已安全重放。" : "分类已保存。");
      show(editor, false);
      await load();
    } catch (error) {
      if (isConflictError(error)) {
        clearPending();
        setText(status, "分类已被修改，已载入最新结果；请重新选择后保存。");
        await load();
      } else if (!isUnknownWriteError(error)) {
        clearPending();
        setText(status, error.message || "分类保存被拒绝，请检查后重试。");
      } else {
        setText(status, "结果未知，原请求已保留；请稍后用相同请求重试。");
        show(pendingRow);
        setText(pendingMessage, "归类请求结果未知；可用相同请求安全重试。");
      }
    } finally {
      writeBusy = false;
      setWriteBusy(root, false);
    }
  });
  root.querySelector("[data-detail-retry-pending]")?.addEventListener("click", async () => {
    const pending = readPending();
    if (!pending || pending.endpoint !== CLASSIFICATION_API) return;
    if (writeBusy) return;
    writeBusy = true;
    setWriteBusy(root, true);
    try {
      const payload = await postFrozen(CLASSIFICATION_API, pending);
      const body = JSON.parse(pending.bodyText);
      validateClassificationSuccess(payload, body.updates || []);
      clearPending();
      show(pendingRow, false);
      await load();
      setText(status, "分类请求已安全重试并刷新。");
    } catch (error) {
      if (isConflictError(error) || !isUnknownWriteError(error)) clearPending();
      setText(status, isUnknownWriteError(error) ? "重试结果仍未知，请稍后再试。" : (error.message || "分类保存被拒绝。"));
    } finally {
      writeBusy = false;
      setWriteBusy(root, false);
    }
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
