/* Channel-side inventory workspace. Only channel inventory APIs are used here. */
export const CHANNEL_INVENTORY_API = Object.freeze({
  accounts: () => "/api/v1/channel/inventory/accounts",
  catalog: (account) => `/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/catalog`,
  read: (account) => `/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/read`,
  preview: (account) => `/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/preview`,
  plans: (account) => `/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/plans`,
  plan: (account, planId) => `/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/plans/${encodeURIComponent(planId)}`,
  confirm: (account, planId) => `/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/plans/${encodeURIComponent(planId)}/confirm`,
  reconcile: (account, planId) => `/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/plans/${encodeURIComponent(planId)}/reconcile`,
});

export const LOW_STOCK_LIMIT = 5;

export function supportsChannelInventory(channel) {
  return /mercado|meli/i.test(token(channel)) || token(channel).toLowerCase() === "ml";
}

let activeChannelReads = 0;
const channelReadQueue = [];

async function withChannelReadSlot(task) {
  if (activeChannelReads >= 3) await new Promise((resolve) => channelReadQueue.push(resolve));
  else activeChannelReads += 1;
  try { return await task(); }
  finally {
    const next = channelReadQueue.shift();
    if (next) next();
    else activeChannelReads -= 1;
  }
}

const text = (value) => String(value ?? "");
const token = (value) => text(value).trim();
const rowIdentity = (row) => token(row?.row_key);
const listingIdentity = (row) => token(row?.listing_key) || `listing:${token(row?.row_key)}`;
const memberIdentity = (row) => token(row?.member_key) || token(row?.internal_sku) || token(row?.row_key);
const hasFamily = (row) => token(row?.family_id) !== "";
export const quantityOf = (row) => {
  const live = row?.channel_inventory;
  const raw = live && Object.prototype.hasOwnProperty.call(live, "quantity")
    ? live.quantity : (row?.current_quantity ?? row?.remote_quantity);
  if (raw === null || raw === undefined || raw === "") return null;
  const value = Number(raw);
  return Number.isFinite(value) && value >= 0 ? value : null;
};
const salesOf = (row) => {
  if (row?.sales_complete === false || row?.sold_quantity_30d === null || row?.sold_quantity_30d === undefined) return null;
  const value = Number(row.sold_quantity_30d);
  return Number.isFinite(value) && value >= 0 ? value : null;
};
const writable = (row) => row?.channel_inventory?.can_write === true
  && row?.channel_inventory?.pending !== true
  && quantityOf(row) !== null && Boolean(token(row.external_listing_id));
const deleted = (row) => row?.deleted === true
  || [row?.lifecycle_status, row?.channel_inventory?.listing_status, row?.listing_status]
    .some((value) => ["deleted", "external_deleted", "removed", "archived"].includes(token(value).toLowerCase()));
const paused = (row) => ["paused", "inactive", "disabled"].includes(token(row?.channel_inventory?.listing_status || row?.listing_status).toLowerCase());
const active = (row) => ["active", "enabled", "published"].includes(token(row?.channel_inventory?.listing_status || row?.listing_status).toLowerCase());
const pending = (row) => row?.channel_inventory?.pending === true || row?.pending === true
  || row?.channel_inventory?.read_failed === true
  || ["pending", "preview", "running", "unknown", "sending", "read_failed"].includes(token(row?.channel_inventory?.listing_status || row?.listing_status).toLowerCase());

export const isDeletedCatalogRow = deleted;
export const isPendingCatalogRow = pending;

export function sortCatalogRows(rows, sort = "sales") {
  const safeRows = Array.isArray(rows) ? [...rows] : [];
  return safeRows.sort((a, b) => {
    if (sort === "quantity") {
      const aq = quantityOf(a); const bq = quantityOf(b);
      if (aq === null || bq === null) return aq === bq ? 0 : aq === null ? 1 : -1;
      return aq - bq || text(a.title).localeCompare(text(b.title), "zh");
    }
    if (sort === "title") return text(a.title).localeCompare(text(b.title), "zh");
    const as = salesOf(a); const bs = salesOf(b);
    if (as === null || bs === null) return as === bs ? 0 : as === null ? 1 : -1;
    return bs - as || text(a.title).localeCompare(text(b.title), "zh");
  });
}

export function salesItemLabel(row) {
  const title = text(row?.channel_inventory?.title || row?.title || row?.internal_sku || "销售项目");
  const label = text(row?.channel_inventory?.label || row?.label);
  return label && label !== title ? `${title} · ${label}` : title;
}

export function catalogFilters(checks, query, modifiedKeys) {
  return { ...checks, query, modified: checks.modified ? modifiedKeys : null };
}

export function filterCatalogRows(rows, filters = {}) {
  const query = token(filters.query).toLocaleLowerCase();
  return (Array.isArray(rows) ? rows : []).filter((row) => {
    const searchable = [row.title, row.label, row.internal_sku, row.external_listing_id,
      row.external_member_id, row.listing_key, row.packaging_name].map(text).join(" ").toLocaleLowerCase();
    if (query && !searchable.includes(query)) return false;
    const quantity = quantityOf(row);
    if (filters.low && (quantity === null || quantity > LOW_STOCK_LIMIT)) return false;
    if (filters.soldout && quantity !== 0) return false;
    if (filters.pending && !pending(row)) return false;
    if (filters.modified && !filters.modified.has(rowIdentity(row))) return false;
    return true;
  });
}

export function buildCatalogTree(rows, sort = "sales") {
  const sorted = sortCatalogRows(rows, sort);
  const families = new Map();
  const loose = new Map();
  for (const row of sorted) {
    const familyKey = hasFamily(row) ? token(row.family_id) : null;
    const container = familyKey ? families : loose;
    const key = familyKey || listingIdentity(row);
    if (!container.has(key)) container.set(key, []);
    container.get(key).push(row);
  }
  const listingNode = (listingKey, children) => {
    const unique = new Map(children.map((row) => [rowIdentity(row), row]));
    const members = [...unique.values()];
    return {
      type: "listing", key: listingKey, rows: members,
      title: text(members[0]?.title || members[0]?.label || listingKey),
      children: members,
      imageRows: members,
      simple: members.length === 1,
      sales: aggregateSales(members),
    };
  };
  const familyNodes = [...families.entries()].map(([familyId, familyRows]) => {
    const listings = new Map();
    for (const row of familyRows) {
      const key = listingIdentity(row);
      if (!listings.has(key)) listings.set(key, []);
      listings.get(key).push(row);
    }
    const children = [...listings.entries()].map(([key, values]) => listingNode(key, values)).sort((a, b) => compareTreeNodes(a, b, sort));
    return { type: "family", key: familyId, title: text(familyRows[0]?.family_name || familyRows[0]?.title || familyId), rows: familyRows, children, imageRows: familyRows, sales: aggregateSales(familyRows) };
  });
  const looseNodes = [...loose.entries()].map(([key, values]) => listingNode(key, values));
  return [...familyNodes, ...looseNodes].sort((a, b) => compareTreeNodes(a, b, sort));
}

function compareTreeNodes(a, b, sort) {
  if (sort === "quantity") {
    const aq = minimumQuantity(a.rows); const bq = minimumQuantity(b.rows);
    if (aq === null || aq === undefined || bq === null || bq === undefined) return aq == null && bq == null ? a.title.localeCompare(b.title, "zh") : aq == null ? 1 : -1;
    return aq - bq || a.title.localeCompare(b.title, "zh");
  }
  if (sort === "title") return a.title.localeCompare(b.title, "zh");
  const as = a.sales; const bs = b.sales;
  if (as === null || bs === null) return as === bs ? a.title.localeCompare(b.title, "zh") : as === null ? 1 : -1;
  return bs - as || a.title.localeCompare(b.title, "zh");
}

function minimumQuantity(rows) {
  const values = [...new Map((Array.isArray(rows) ? rows : []).map((row) => {
    const id = token(row.external_listing_id);
    const key = id ? channelTargetKey(id, row.external_member_id) : rowIdentity(row);
    return [key, row];
  })).values()].map(quantityOf).filter((value) => value !== null);
  return values.length ? Math.min(...values) : null;
}

export function aggregateSales(rows) {
  const distinct = new Map();
  for (const row of Array.isArray(rows) ? rows : []) {
    const item = token(row.external_listing_id);
    const key = item ? channelTargetKey(item, row.external_member_id) : rowIdentity(row);
    if (!distinct.has(key)) distinct.set(key, row);
  }
  const values = [...distinct.values()].map(salesOf);
  return values.length && values.every((value) => value !== null)
    ? values.reduce((sum, value) => sum + value, 0)
    : null;
}

export function selectionCounts(rows, selectedKeys, visibleKeys, modifiedKeys = new Set()) {
  const all = new Map((Array.isArray(rows) ? rows : []).map((row) => [rowIdentity(row), row]));
  const selected = [...selectedKeys].filter((key) => all.has(key));
  const visibleSet = new Set(visibleKeys);
  const hidden = selected.filter((key) => !visibleSet.has(key));
  return {
    selected: selected.length,
    hidden: hidden.length,
    modified: modifiedKeys.size,
    lowStock: selected.filter((key) => {
      const quantity = quantityOf(all.get(key));
      return quantity !== null && quantity <= LOW_STOCK_LIMIT;
    }).length,
  };
}

export function setInlineDraft(state, row, value, originalValue) {
  const key = rowIdentity(row);
  state.drafts.set(key, value);
  const modified = text(value) !== text(originalValue);
  if (modified) state.modified.add(key);
  else state.modified.delete(key);
  return modified;
}

export function readTargetsForRows(rows) {
  const unique = new Map();
  for (const row of Array.isArray(rows) ? rows : []) {
    const itemId = token(row.external_listing_id);
    if (!itemId) continue;
    const variationId = token(row.external_member_id) || null;
    const key = `${itemId}\u0000${variationId || ""}`;
    if (!unique.has(key)) unique.set(key, { item_id: itemId, variation_id: variationId });
  }
  return [...unique.values()];
}

export function channelTargetKey(itemId, variationId) {
  return `${token(itemId)}\u0000${token(variationId)}`;
}

export function splitIntoChunks(items, size = 20) {
  const chunks = [];
  for (let index = 0; index < items.length; index += size) chunks.push(items.slice(index, index + size));
  return chunks;
}

export function dedupeSalesIdentities(rows) {
  const unique = new Map();
  const result = [];
  for (const row of Array.isArray(rows) ? rows : []) {
    const item = token(row.external_listing_id);
    if (!item) { result.push(row); continue; }
    const identity = channelTargetKey(item, row.external_member_id);
    if (unique.has(identity)) continue;
    unique.set(identity, true); result.push(row);
  }
  return result;
}

function formatQuantity(row) {
  const value = quantityOf(row);
  if (value === null) return { label: "未知", className: "is-unknown" };
  if (value === 0) return { label: "0 · 售罄", className: "is-zero" };
  if (value <= LOW_STOCK_LIMIT) return { label: `${value} · 低库存`, className: "is-low" };
  return { label: text(value), className: "" };
}

function formatSales(row) {
  const value = salesOf(row);
  return value === null ? "未知" : text(value);
}

export function safeImageUrl(value, origin = globalThis.location?.origin || "http://localhost") {
  if (typeof value !== "string") return "";
  try {
    const url = new URL(value, origin);
    if (url.username || url.password) return "";
    if (url.origin === origin && url.pathname.startsWith("/api/v1/products/")) return `${url.pathname}${url.search}`;
    if (url.protocol !== "https:" || url.port || !(url.hostname === "mlstatic.com" || url.hostname.endsWith(".mlstatic.com"))) return "";
    return url.href;
  } catch { return ""; }
}

function safeRowImage(row, origin = globalThis.location?.origin || "http://localhost") {
  return safeImageUrl(row?.channel_inventory?.thumbnail, origin) || safeImageUrl(row?.thumbnail, origin);
}

export function representativeChannelImage(rows, origin = globalThis.location?.origin || "http://localhost") {
  for (const row of Array.isArray(rows) ? rows : []) {
    const url = safeRowImage(row, origin);
    if (url) return url;
  }
  return "";
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, { credentials: "same-origin", ...options });
  let payload;
  try { payload = await response.json(); } catch { payload = null; }
  if (!response.ok || !payload || !payload.data) {
    const code = text(payload?.error?.code);
    const messages = {
      FORBIDDEN: "当前账号无权查看此渠道库存。",
      NOT_FOUND: "渠道账号或目录不存在。",
      MAINTENANCE_READ_ONLY: "系统处于只读维护模式。",
      VALIDATION_ERROR: "渠道返回的数据暂不能使用。",
    };
    const error = new Error(messages[code] || "读取渠道库存失败，请稍后重试。");
    error.status = response.status;
    throw error;
  }
  return payload.data;
}

function safeIdempotencyKey() {
  const bytes = new Uint8Array(16);
  if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(bytes);
  else throw new Error("当前浏览器无法安全提交请求，请更新浏览器后重试。");
  return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function writeJson(url, body, key = safeIdempotencyKey()) {
  const headers = {
    "Content-Type": "application/json",
    "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]')?.content || "",
    "Idempotency-Key": key,
  };
  let response;
  try {
    response = await fetch(url, { method: "POST", credentials: "same-origin", headers, body: JSON.stringify(body) });
  } catch {
    const error = new Error("网络中断，无法确认本次请求结果。请查询计划状态，不要重复确认。");
    error.unknown = true; throw error;
  }
  let payload;
  try { payload = await response.json(); } catch { payload = null; }
  if (!response.ok || !payload?.data) {
    const error = new Error(response.status >= 500
      ? "服务未能确认请求结果，请查询计划状态。"
      : "请求未完成，请刷新渠道数据并检查计划状态。");
    error.unknown = response.status >= 500; error.status = response.status; throw error;
  }
  return payload.data;
}

function applyReadResult(row, result) {
  const readReason = text(result.read_reason || result.reason);
  row.channel_inventory = {
    ...(row.channel_inventory || {}),
    quantity: Number.isInteger(result.quantity) && result.quantity >= 0 ? result.quantity : null,
    can_write: result.can_write === true,
    read_failed: ["http_error", "stock_check_failed"].includes(readReason),
    reason: READ_REASON_ZH[readReason] || (result.can_write === true ? "" : "当前库存可见，但此项目不能修改。"),
    observed_at: text(result.observed_at), fingerprint: text(result.fingerprint),
    stock_identity: text(result.stock_identity), pending: result.pending === true,
    listing_status: text(result.listing_status), title: text(result.title), label: text(result.label),
    thumbnail: safeImageUrl(result.thumbnail) || row.thumbnail,
    family_id: text(result.family_id) || row.family_id,
    family_name: text(result.family_name) || row.family_name,
    price: result.price, currency_id: text(result.currency_id), user_product_id: text(result.user_product_id),
  };
  if (row.channel_inventory.title) row.title = row.channel_inventory.title;
  if (row.channel_inventory.label) row.label = row.channel_inventory.label;
  if (row.channel_inventory.family_id) row.family_id = row.channel_inventory.family_id;
  if (row.channel_inventory.family_name) row.family_name = row.channel_inventory.family_name;
  if (row.channel_inventory.thumbnail) row.thumbnail = row.channel_inventory.thumbnail;
}

async function readChannelRows(state, accountKey, requestId) {
  const targets = readTargetsForRows(state.rows);
  const chunks = splitIntoChunks(targets, 20);
  const catalogByIdentity = new Map();
  for (const row of state.rows) {
    const itemId = token(row.external_listing_id);
    if (!itemId) { row.channel_inventory = { read_failed: true, reason: "缺少渠道商品身份" }; continue; }
    catalogByIdentity.set(channelTargetKey(itemId, row.external_member_id), row);
  }
  let cursor = 0;
  const worker = async () => {
    while (cursor < chunks.length) {
      const index = cursor++;
      const chunk = chunks[index];
      try {
        const payload = await withChannelReadSlot(() => writeJson(CHANNEL_INVENTORY_API.read(accountKey), { targets: chunk }));
        if (requestId !== state.requestId) return;
        for (const result of Array.isArray(payload.rows) ? payload.rows : []) {
          const row = catalogByIdentity.get(channelTargetKey(result.item_id, result.variation_id));
          if (!row) continue;
          applyReadResult(row, result);
        }
      } catch {
        for (const target of chunk) {
          const row = catalogByIdentity.get(channelTargetKey(target.item_id, target.variation_id));
          if (row) row.channel_inventory = { ...row.channel_inventory, quantity: null, read_failed: true, can_write: false, reason: "渠道库存读取失败" };
        }
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(3, chunks.length) }, worker));
}

function make(tag, className, content = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = text(content);
  return node;
}

function statusLabel(row) {
  const raw = text(row.channel_inventory?.listing_status || row.listing_status || row.lifecycle_status).toLowerCase();
  if (deleted(row)) return { label: "已删除 · 只读", cls: "is-deleted" };
  if (row.channel_inventory?.unsupported === true) return { label: "该渠道暂未支持店铺库存修改", cls: "is-paused" };
  if (row.channel_inventory?.read_failed === true) return { label: quantityOf(row) === null ? "读取失败 · 库存未知" : "部分读取失败 · 当前只读", cls: "is-paused" };
  if (row.channel_inventory?.can_write === false && quantityOf(row) !== null) return { label: "库存可见 · 当前不能修改", cls: "is-paused" };
  if (row.channel_inventory?.can_write === false && quantityOf(row) === null) return { label: "库存未知 · 当前只读", cls: "is-paused" };
  if (paused(row)) return { label: "已暂停", cls: "is-paused" };
  if (pending(row)) return { label: "待处理", cls: "is-paused" };
  if (raw === "active" || raw === "enabled" || raw === "published") return { label: "销售中", cls: "is-active" };
  return { label: raw ? "状态待核对" : "状态未知", cls: "" };
}

function appendThumbnail(product, imageUrl, title, imageScope = "销售项目") {
  if (imageUrl) {
    const button = make("button", "ci-thumb-button");
    button.type = "button"; button.title = `${imageScope}代表图，可放大：${title}`;
    button.setAttribute("aria-label", `放大${imageScope}代表图：${title}`);
    const image = document.createElement("img"); image.src = imageUrl; image.alt = ""; image.loading = "lazy";
    image.addEventListener("error", () => { button.replaceWith(make("span", "ci-thumb-placeholder is-image-error", "图片加载失败")); }, { once: true });
    button.append(image);
    button.addEventListener("click", () => {
      const dialog = document.getElementById("ci-image-dialog");
      const large = document.getElementById("ci-image-large");
      large.src = imageUrl; large.alt = `${imageScope}代表图：${title}`;
      document.getElementById("ci-image-caption").textContent = `${imageScope}代表图 · ${title}`;
      if (typeof dialog.showModal === "function") dialog.showModal();
    });
    product.append(button);
  } else product.append(make("span", "ci-thumb-placeholder", "未提供图"));
}

async function copyText(value) {
  const textValue = text(value);
  if (!textValue) return false;
  try {
    if (navigator.clipboard?.writeText) { await navigator.clipboard.writeText(textValue); return true; }
  } catch { /* use the compatibility path below */ }
  const input = document.createElement("textarea"); input.value = textValue;
  input.setAttribute("readonly", ""); input.style.position = "fixed"; input.style.opacity = "0";
  document.body.append(input); input.select();
  const copied = document.execCommand("copy"); input.remove(); return copied;
}

function appendParentImages(product, rows, title) {
  const seen = new Set(); const urls = [];
  for (const row of rows) {
    const url = safeRowImage(row);
    if (url && !seen.has(url)) { seen.add(url); urls.push(url); }
  }
  if (urls.length <= 1) {
    appendThumbnail(product, urls[0] || "", title, "商品族");
    return;
  }
  const mosaic = make("span", "ci-image-mosaic is-multiple");
  for (const url of urls.slice(0, 3)) {
    const holder = make("span", "ci-mosaic-item"); appendThumbnail(holder, url, title, "商品"); mosaic.append(holder);
  }
  if (!urls.length) mosaic.append(make("span", "ci-thumb-placeholder", "未提供图"));
  if (urls.length > 3) mosaic.append(make("span", "ci-image-more", `+${urls.length - 3}`));
  product.append(mosaic);
}

function appendCopyButton(parent, value, label) {
  if (!value) return;
  const button = make("button", "ci-copy-id", `复制${label}`); button.type = "button";
  button.setAttribute("aria-label", `复制${label} ${value}`);
  button.addEventListener("click", async () => {
    const copied = await copyText(value);
    button.textContent = copied ? "已复制" : "复制失败";
    window.setTimeout(() => { button.textContent = `复制${label}`; }, 1600);
  });
  parent.append(button);
}

function appendIdentityCell(cell, row) {
  const product = make("div", "ci-product");
  const imageUrl = safeRowImage(row);
  const title = text(row.channel_inventory?.title || row.family_name || row.title || row.label || "商品");
  appendThumbnail(product, imageUrl, title);
  const copy = make("div", "ci-product-copy");
  copy.append(make("strong", "", title || row.internal_sku || "未命名销售项目"));
  const variantLabel = row.channel_inventory?.label || row.label;
  if (variantLabel && variantLabel !== (row.channel_inventory?.title || row.title)) copy.append(make("span", "ci-variant-label", variantLabel));
  copy.append(make("small", "ci-item-kind", row.external_member_id ? "规格销售项" : "单销售项链接"));
  const subline = [row.label === title ? "" : row.label, row.internal_sku, row.external_member_id ? `规格 ${row.external_member_id}` : ""].filter(Boolean).join(" · ");
  if (subline) copy.append(make("small", "", subline));
  const idLine = make("div", "ci-id-line");
  if (row.external_listing_id) {
    idLine.append(make("small", "ci-listing-id", `ML ${row.external_listing_id}`));
    appendCopyButton(idLine, row.external_listing_id, "MLCID");
  }
  if (idLine.childNodes.length) copy.append(idLine);
  product.append(copy); cell.append(product);
}

function createLeafRow(row, state, { solo = false, showListingId = true } = {}) {
  const tr = document.createElement("tr");
  tr.classList.add(solo ? "ci-single-sale-row" : "ci-member-row");
  tr.dataset.rowKey = rowIdentity(row);
  if (deleted(row)) tr.classList.add("ci-row-deleted");
  if (row.channel_inventory?.read_failed === true) tr.classList.add("ci-row-failed");
  const checkboxCell = make("td", "ci-check-cell");
  const checkbox = document.createElement("input"); checkbox.type = "checkbox"; checkbox.checked = state.selected.has(rowIdentity(row));
  checkbox.disabled = !state.enabled || !writable(row) || deleted(row); checkbox.setAttribute("aria-label", `选择 ${salesItemLabel(row)}`);
  checkbox.addEventListener("change", () => { checkbox.checked ? state.selected.add(rowIdentity(row)) : state.selected.delete(rowIdentity(row)); state.updateCounts(); state.refreshActionState(); });
  checkboxCell.append(checkbox); tr.append(checkboxCell);

  const identity = make("td", `ci-identity ${solo ? "ci-solo-cell" : "ci-member-cell"}`); appendIdentityCell(identity, row);
  if (!showListingId) identity.querySelector(".ci-id-line")?.remove();
  tr.append(identity);
  const quantityCell = document.createElement("td");
  const q = formatQuantity(row); quantityCell.append(make("span", `ci-quantity ${q.className}`, q.label));
  if (row.channel_inventory?.observed_at) {
    const observed = new Date(row.channel_inventory.observed_at);
    if (!Number.isNaN(observed.getTime())) {
      const stamp = make("small", "ci-observed-time", `查询 ${observed.toLocaleTimeString("zh-CN", {hour:"2-digit", minute:"2-digit"})}`);
      stamp.title = observed.toLocaleString("zh-CN"); quantityCell.append(stamp);
    }
  }
  tr.append(quantityCell);
  tr.append(make("td", "", formatSales(row)));
  const packaging = make("td", "ci-packaging");
  const kind = row.target_kind === "fixed_bundle" ? "固定组合" : "渠道销售单位";
  const unitCount = row.units_per_sale === null || row.units_per_sale === undefined ? null : Number(row.units_per_sale);
  packaging.append(make("strong", "", row.packaging_name || (unitCount === 1 ? "单件" : unitCount > 1 ? `${text(unitCount)} 件 / 套` : kind)));
  const unitLabel = row.target_kind === "fixed_bundle" ? "固定组合 · 按整套计数"
    : unitCount > 1 ? `${text(unitCount)} 件 / 套` : unitCount === 1 ? "单件销售" : "渠道销售单位（单位未知）";
  packaging.append(make("small", "", unitLabel));
  tr.append(packaging);

  const targetCell = make("td", "");
  const targetWrap = make("label", "ci-target");
  const input = document.createElement("input"); input.type = "number"; input.min = "0"; input.step = "1"; input.inputMode = "numeric";
  input.setAttribute("aria-label", `店铺库存目标：${salesItemLabel(row)}`);
  const initial = quantityOf(row);
  input.value = state.drafts.has(rowIdentity(row)) ? state.drafts.get(rowIdentity(row)) : (initial === null || initial === undefined ? "" : text(initial));
  input.disabled = !state.enabled || Boolean(state.operation) || !state.canEdit || !writable(row) || deleted(row);
  input.dataset.original = initial === null || initial === undefined ? "" : text(initial);
  let saveAction = null;
  input.addEventListener("input", () => {
    const modified = setInlineDraft(state, row, input.value, input.dataset.original);
    if (saveAction) {
      saveAction.hidden = !modified;
      saveAction.disabled = Boolean(state.operation) || !state.canEdit || !state.enabled || !writable(row);
    }
    invalidatePlan(state);
    state.updateCounts(); state.refreshActionState();
  });
  const targetUnit = row.target_kind === "fixed_bundle" || unitCount > 1 ? "套" : unitCount === 1 ? "件" : "单位";
  targetWrap.append(input, make("span", "", targetUnit));
  targetCell.append(targetWrap); tr.append(targetCell);

  const statusCell = document.createElement("td");
  const status = statusLabel(row); statusCell.append(make("span", `ci-status ${status.cls}`, status.label));
  if (row.channel_inventory?.reason) statusCell.append(make("small", "ci-blocked-reason", row.channel_inventory.reason));
  if (row.channel_inventory?.read_failed === true) {
    const retry = make("button", "ci-row-retry", state.refreshing.has(rowIdentity(row)) ? "正在重读…" : "重新读取此项");
    retry.type = "button"; retry.disabled = state.refreshing.has(rowIdentity(row)) || Boolean(state.operation);
    retry.addEventListener("click", () => refreshCatalogRow(state, row)); statusCell.append(retry);
  }
  saveAction = make("button", "ci-row-save", "保存此项"); saveAction.type = "button";
  saveAction.hidden = !state.modified.has(rowIdentity(row));
  saveAction.disabled = Boolean(state.operation) || !state.canEdit || !state.enabled || !writable(row);
  saveAction.addEventListener("click", () => previewModified(state, [rowIdentity(row)])); statusCell.append(saveAction);
  tr.append(statusCell);
  return tr;
}

async function refreshCatalogRow(state, row) {
  const key = rowIdentity(row);
  if (state.refreshing.has(key) || state.operation || !state.accountKey || !token(row.external_listing_id)) return;
  const accountKey = state.accountKey; const requestId = state.requestId;
  state.refreshing.add(key); state.render();
  try {
    const payload = await writeJson(CHANNEL_INVENTORY_API.read(accountKey), {
      targets: [{ item_id: token(row.external_listing_id), variation_id: token(row.external_member_id) || null }],
    });
    if (state.accountKey !== accountKey || state.requestId !== requestId) return;
    const result = (Array.isArray(payload.rows) ? payload.rows : []).find((item) =>
      channelTargetKey(item.item_id, item.variation_id) === channelTargetKey(row.external_listing_id, row.external_member_id));
    if (!result) throw new Error("本次没有返回此销售项的库存结果。");
    applyReadResult(row, result);
  } catch {
    if (state.accountKey === accountKey && state.requestId === requestId) {
      row.channel_inventory = { ...row.channel_inventory, read_failed: true, can_write: false, reason: "渠道库存读取失败，请重试。" };
    }
  } finally {
    state.refreshing.delete(key); if (state.accountKey === accountKey && state.requestId === requestId) state.render();
  }
}

function parentAvailability(rows) {
  const unique = new Map();
  for (const row of rows) {
    const id = token(row.external_listing_id);
    const key = id ? channelTargetKey(id, row.external_member_id) : rowIdentity(row);
    if (!unique.has(key)) unique.set(key, row);
  }
  const values = [...unique.values()].map(quantityOf);
  const known = values.filter((value) => value !== null).length;
  const low = values.filter((value) => value !== null && value <= LOW_STOCK_LIMIT).length;
  const unknown = values.length - known;
  const exceptions = [...unique.values()].filter((row) => row.channel_inventory?.read_failed === true).length;
  return { total: values.length, known, low, unknown, exceptions };
}

function listingSummary(rows) {
  const groups = new Map();
  for (const row of rows) {
    const key = listingIdentity(row);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(row);
  }
  const listings = [...groups.values()];
  return {
    total: listings.length,
    active: listings.filter((group) => group.some(active)).length,
    paused: listings.filter((group) => group.every(paused)).length,
    deleted: listings.filter((group) => group.every(deleted)).length,
  };
}

function makeTreeRow(node, depth, state, toggleable = true) {
  const tr = make("tr", `ci-tree-row ci-tree-${node.type} ${depth ? "is-nested" : ""}`); tr.dataset.treeKey = node.key;
  const check = document.createElement("td"); check.className = "ci-check-cell";
  const eligible = node.rows.filter((row) => writable(row) && !deleted(row));
  if (eligible.length) {
    const select = document.createElement("input"); select.type = "checkbox";
    const keys = eligible.map(rowIdentity); const selected = keys.filter((key) => state.selected.has(key));
    select.checked = selected.length === keys.length; select.indeterminate = selected.length > 0 && selected.length < keys.length;
    select.disabled = !state.enabled;
    select.setAttribute("aria-label", `选择当前已加载且可操作的项目：${node.title}`);
    select.addEventListener("change", () => {
      for (const key of keys) select.checked ? state.selected.add(key) : state.selected.delete(key);
      state.updateCounts(); state.refreshActionState(); state.render();
    });
    check.append(select);
  }
  tr.append(check);
  const identity = make("td", `ci-identity ci-tree-identity ${depth ? "ci-listing-cell" : ""}`);
  const product = make("div", "ci-product ci-parent-product");
  const parentKind = node.type === "family" ? "商品族 Family" : "渠道链接 Listing";
  if (node.type === "family") appendParentImages(product, node.imageRows, node.title);
  else appendThumbnail(product, representativeChannelImage(node.imageRows), node.title, parentKind);
  const copy = make("div", "ci-product-copy");
  const toggle = make("button", "ci-tree-toggle", node.title); toggle.type = "button";
  const treeId = `ci-children-${state.idFor(node.key)}`;
  toggle.setAttribute("aria-controls", treeId); toggle.setAttribute("aria-expanded", state.collapsed.has(node.key) ? "false" : "true");
  toggle.disabled = !toggleable;
  toggle.addEventListener("click", () => { state.collapsed.has(node.key) ? state.collapsed.delete(node.key) : state.collapsed.add(node.key); state.render(); });
  copy.append(toggle);
  copy.append(make("small", "ci-tree-kind", parentKind));
  if (node.type === "family") appendCopyButton(copy, node.key, "Family ID");
  const listingId = node.rows.find((row) => row.external_listing_id)?.external_listing_id;
  if (node.type === "listing") appendCopyButton(copy, listingId, "MLCID");
  const statuses = [];
  if (node.rows.some(deleted)) statuses.push(node.rows.every(deleted) ? "已删除" : "含已删除销售项");
  if (node.rows.some(paused)) statuses.push(node.rows.every(paused) ? "已暂停" : "含已暂停刊登");
  for (const status of statuses) copy.append(make("small", "ci-tree-status", status));
  if (node.type === "family") {
    const summary = listingSummary(node.rows);
    const exceptions = node.rows.filter((row) => row.channel_inventory?.read_failed === true).length;
    copy.append(make("small", "ci-tree-meta", `${summary.total} 条链接 · 销售中 ${summary.active} · 已暂停 ${summary.paused} · 已删除 ${summary.deleted} · ${exceptions} 项读取异常`));
  } else copy.append(make("small", "ci-tree-meta", `${node.rows.length} 个销售项`));
  product.append(copy); identity.append(product);
  tr.append(identity);
  const availability = parentAvailability(node.rows);
  const quantitySummary = make("div", "ci-parent-availability");
  if (availability.low) quantitySummary.append(make("strong", "ci-quantity is-low", `${availability.low} 项 ≤${LOW_STOCK_LIMIT}`));
  else quantitySummary.append(make("span", "ci-quantity", "无低库存项"));
  quantitySummary.append(make("small", "", `已知 ${availability.known}/${availability.total}`));
  if (availability.unknown) quantitySummary.append(make("small", "ci-quantity is-unknown", `${availability.unknown} 项未知/异常`));
  const availabilityCell = document.createElement("td"); availabilityCell.append(quantitySummary); tr.append(availabilityCell);
  tr.append(make("td", "", node.sales === null ? "未知" : text(node.sales)));
  tr.append(make("td", "", parentKind));
  tr.append(make("td", "", "")); tr.append(make("td", "", ""));
  return { row: tr, childrenId: treeId };
}

function renderCatalog(state) {
  const body = document.getElementById("ci-rows"); body.replaceChildren();
  const filtered = filterCatalogRows(state.rows, state.getFilters());
  const tree = buildCatalogTree(filtered, state.sort);
  const visibleKeys = [];
  for (const node of tree) {
    const isFamily = node.type === "family";
    if (isFamily) {
      const familyRow = makeTreeRow(node, 0, state); body.append(familyRow.row);
      if (state.collapsed.has(node.key)) continue;
      for (const listing of node.children) {
        if (listing.simple && !deleted(listing.children[0])) {
          const row = listing.children[0];
          visibleKeys.push(rowIdentity(row)); body.append(createLeafRow(row, state, { solo: true }));
          continue;
        }
        if (listing.simple && deleted(listing.children[0])) {
          const deletedRow = makeTreeRow(listing, 1, state); body.append(deletedRow.row);
          if (!state.collapsed.has(listing.key)) { visibleKeys.push(rowIdentity(listing.children[0])); body.append(createLeafRow(listing.children[0], state, { showListingId: false })); }
          continue;
        }
        const listingRow = makeTreeRow(listing, 1, state); body.append(listingRow.row);
        if (state.collapsed.has(listing.key)) continue;
        for (const row of listing.children) { visibleKeys.push(rowIdentity(row)); body.append(createLeafRow(row, state, { showListingId: false })); }
      }
      continue;
    }
    if (node.simple) {
      if (deleted(node.children[0])) {
        const deletedRow = makeTreeRow(node, 0, state); body.append(deletedRow.row);
        if (!state.collapsed.has(node.key)) { visibleKeys.push(rowIdentity(node.children[0])); body.append(createLeafRow(node.children[0], state, { showListingId: false })); }
      } else {
        visibleKeys.push(rowIdentity(node.children[0])); body.append(createLeafRow(node.children[0], state, { solo: true }));
      }
      continue;
    }
    const listingRow = makeTreeRow(node, 0, state); body.append(listingRow.row);
    if (!state.collapsed.has(node.key)) {
      for (const row of node.children) { visibleKeys.push(rowIdentity(row)); body.append(createLeafRow(row, state, { showListingId: false })); }
    }
  }
  if (!body.children.length) {
    const row = document.createElement("tr"); const cell = make("td", "ci-empty", state.rows.length ? "没有符合条件的项目。" : "此账号当前没有渠道销售项目。");
    cell.colSpan = 7; row.append(cell); body.append(row);
  }
  state.visibleKeys = visibleKeys;
  state.updateCounts(); state.refreshActionState();
}

function createPageState() {
  const state = {
    rows: [], accountsByKey: new Map(), selected: new Set(), modified: new Set(), drafts: new Map(), collapsed: new Set(), refreshing: new Set(), enabled: false, sort: "sales", currentPlan: null, currentPlanSource: "", planRequestId: 0, operation: null, operationId: 0, previewUnknown: false, confirmUnknown: false,
    canEdit: document.querySelector('meta[name="app-can-write"]')?.content === "1",
    canPublish: document.querySelector('meta[name="app-can-publish"]')?.content === "1",
    accountKey: "", requestId: 0, visibleKeys: [],
    idFor(key) { return [...text(key)].map((char) => char.codePointAt(0).toString(16)).join("").slice(0, 48) || "item"; },
    getFilters() {
      const checks = Object.fromEntries([...document.querySelectorAll(".ci-filter-set input")].map((el) => [el.value, el.checked]));
      return catalogFilters(checks, document.getElementById("ci-search").value, state.modified);
    },
    updateCounts() {
      const counts = selectionCounts(state.rows, state.selected, state.visibleKeys, state.modified);
      document.getElementById("ci-selection-count").textContent = `已选 ${counts.selected} 项（低库存 ${counts.lowStock}）`;
      document.getElementById("ci-hidden-count").textContent = counts.hidden ? `${counts.hidden} 项已选但被筛选或折叠` : "";
      document.getElementById("ci-modified-count").textContent = counts.modified ? `已修改 ${counts.modified} 项` : "";
    },
    refreshActionState() {
      const hasEditableSelection = [...state.selected].some((key) => {
        const row = state.rows.find((item) => rowIdentity(item) === key);
        return row && writable(row) && !deleted(row);
      });
      document.getElementById("ci-edit-dock").hidden = !state.canEdit || !state.enabled;
      document.getElementById("ci-bulk-quantity").disabled = Boolean(state.operation) || !state.canEdit || !state.enabled || !hasEditableSelection;
      document.getElementById("ci-apply-bulk").disabled = Boolean(state.operation) || !state.canEdit || !state.enabled || !hasEditableSelection;
      document.getElementById("ci-review").disabled = Boolean(state.operation) || !state.canEdit || !state.enabled || !state.modified.size || state.previewUnknown;
    },
    render() { renderCatalog(state); },
  };
  return state;
}

const PLAN_STATUS_ZH = Object.freeze({
  PREVIEW: "待发布者确认", RUNNING: "后台执行中", SUCCEEDED: "已全部生效",
  PARTIAL: "部分成功", UNKNOWN: "待核对", FAILED: "执行失败",
});
const ROW_STATUS_ZH = Object.freeze({
  READY: "待确认", SENDING: "正在执行", SUCCEEDED: "已生效", FAILED: "失败",
  UNKNOWN: "待核对", STALE: "渠道状态已变化", BLOCKED: "不可操作", UNCHANGED: "无需修改",
});
const READ_REASON_ZH = Object.freeze({
  full_stock_read_only: "此销售项目使用全量库存模式，只读。",
  warehouse_stock_read_only: "此销售项目使用仓库库存模式，只读。",
  shared_user_product_read_only: "此商品由多个销售身份共享库存，只读。",
  distributed_stock_read_only: "此销售项目使用分布式库存模式，只读。",
  stock_model_unavailable: "无法确认该销售项目的库存模式，只读。",
  stock_check_failed: "库存能力校验失败，可重新读取。",
  http_error: "渠道库存校验失败，可重新读取。",
  listing_not_writable: "该 Listing 当前不可修改。",
  channel_read_failed: "渠道库存读取失败。",
  read_failed: "渠道库存读取失败。",
  unsupported_account: "该渠道暂未支持店铺库存修改。",
  account_disabled: "渠道账号当前不可用。",
  item_identity_mismatch: "渠道商品身份不匹配，当前只读。",
  stock_views_differ: "渠道库存视图不一致，当前只读。",
  variation_user_product_read_only: "此变体使用用户商品库存模式，只读。",
});

function invalidatePlan(state) {
  state.currentPlan = null;
  state.currentPlanSource = "";
  document.getElementById("ci-plan-panel").hidden = true;
  document.getElementById("ci-plan-result").textContent = "草稿已变更，请重新预览；旧预览不能确认。";
  document.getElementById("ci-confirm").hidden = true;
  document.getElementById("ci-confirm-ack-wrap").hidden = true;
  document.getElementById("ci-confirm-ack").checked = false;
}

function renderPlan(state, plan) {
  state.currentPlan = plan;
  const panel = document.getElementById("ci-plan-panel");
  panel.hidden = false;
  document.getElementById("ci-plan-title").textContent = `库存目标预览 · ${PLAN_STATUS_ZH[plan.status] || "状态待核对"}`;
  const total = Array.isArray(plan.rows) ? plan.rows.length : 0;
  document.getElementById("ci-plan-message").textContent = `${total} 个项目 · 仅修改店铺库存，本地库存不变。固定组合按销售套数填写。因售罄暂停的链接补库存后可能由美客多恢复销售。`;
  const list = document.getElementById("ci-plan-rows"); list.replaceChildren();
  for (const item of Array.isArray(plan.rows) ? plan.rows : []) {
    const row = make("div", "ci-plan-row");
    const catalogRow = state.rows.find((candidate) => token(candidate.external_listing_id) === token(item.item_id) && token(candidate.external_member_id) === token(item.variation_id));
    const title = make("span", "", catalogRow ? salesItemLabel(catalogRow) : [item.title || item.item_id || "销售项目", item.variation_id].filter(Boolean).join(" · "));
    const status = make("strong", "", ROW_STATUS_ZH[item.status] || "状态待核对");
    const values = make("span", "", `${item.before_quantity ?? "未知"} → ${item.target_quantity ?? "未知"}`);
    row.append(title, values, status);
    if (item.reason) row.append(make("small", "", READ_REASON_ZH[item.reason] || item.reason));
    list.append(row);
  }
  const preview = plan.status === "PREVIEW";
  const active = ["RUNNING", "UNKNOWN"].includes(plan.status);
  const needsReconcile = plan.status === "UNKNOWN" || (Array.isArray(plan.rows) && plan.rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.status)));
  const confirm = document.getElementById("ci-confirm");
  confirm.hidden = !preview || !state.canPublish || state.confirmUnknown || !["preview", "reviewed_history"].includes(state.currentPlanSource);
  document.getElementById("ci-confirm-ack-wrap").hidden = confirm.hidden;
  document.getElementById("ci-confirm-ack").disabled = Boolean(state.operation);
  confirm.disabled = Boolean(state.operation) || !document.getElementById("ci-confirm-ack").checked;
  document.getElementById("ci-check-plan").hidden = !active;
  document.getElementById("ci-reconcile-plan").hidden = !needsReconcile;
  document.getElementById("ci-reconcile-plan").disabled = Boolean(state.operation);
  document.getElementById("ci-plan-result").textContent = preview
    ? (state.canPublish ? "编辑者可拟定；只有发布者或管理员可以确认。" : "等待发布者或管理员确认。")
    : (PLAN_STATUS_ZH[plan.status] || "请查询计划状态。");
}

function renderPlanHistory(plans) {
  const section = document.getElementById("ci-plan-history");
  const list = document.getElementById("ci-history-list"); list.replaceChildren();
  const recent = Array.isArray(plans) ? plans.slice(0, 10) : [];
  section.hidden = recent.length === 0;
  for (const plan of recent) {
    const item = make("div", "ci-history-item");
    const label = `${PLAN_STATUS_ZH[plan.status] || "状态待核对"} · ${text(plan.created_at || plan.plan_id || "操作记录")}`;
    item.append(make("strong", "", label));
    const button = make("button", "button button-ghost", "查看状态"); button.type = "button";
    button.addEventListener("click", () => inspectPlan(window.channelInventoryPageState, window.channelInventoryPageState.accountKey, plan.plan_id));
    item.append(button); list.append(item);
  }
}

async function loadPlanHistory(state, accountKey, requestId = state.requestId) {
  const planRequestId = state.planRequestId;
  try {
    const payload = await requestJson(CHANNEL_INVENTORY_API.plans(accountKey));
    if (requestId !== state.requestId || accountKey !== state.accountKey) return;
    const plans = Array.isArray(payload.plans) ? payload.plans : [];
    for (const row of state.rows) if (row.channel_inventory) row.channel_inventory.pending = false;
    for (const plan of plans) {
      const planActive = ["RUNNING", "UNKNOWN", "PARTIAL"].includes(plan.status);
      if (!planActive || !Array.isArray(plan.rows)) continue;
      for (const planned of plan.rows) {
        if (!["SENDING", "UNKNOWN"].includes(planned.status)) continue;
        const row = state.rows.find((candidate) => token(candidate.external_listing_id) === token(planned.item_id)
          && (token(candidate.external_member_id) || "") === (token(planned.variation_id) || ""));
        if (row?.channel_inventory) row.channel_inventory.pending = true;
      }
    }
    renderPlanHistory(plans);
    if (state.currentPlan && plans.some((plan) => plan.plan_id === state.currentPlan.plan_id)) {
      const currentPlanId = state.currentPlan.plan_id;
      const currentSource = state.currentPlanSource;
      const fresh = await requestJson(CHANNEL_INVENTORY_API.plan(accountKey, currentPlanId));
      if (requestId === state.requestId && accountKey === state.accountKey && planRequestId === state.planRequestId
        && state.currentPlan?.plan_id === currentPlanId) {
        state.currentPlanSource = currentSource;
        renderPlan(state, fresh.plan || fresh);
      }
    }
    if (state.enabled) state.render();
  } catch {
    // The catalog remains usable if historical plans are temporarily unavailable.
  }
}

async function inspectPlan(state, accountKey, planId) {
  const requestId = state.requestId;
  const opId = ++state.planRequestId;
  state.currentPlan = null;
  state.currentPlanSource = "history";
  document.getElementById("ci-confirm").hidden = true;
  document.getElementById("ci-confirm-ack-wrap").hidden = true;
  document.getElementById("ci-confirm-ack").checked = false;
  document.getElementById("ci-plan-result").textContent = "正在读取操作状态…";
  document.getElementById("ci-plan-panel").hidden = false;
  try {
    const payload = await requestJson(CHANNEL_INVENTORY_API.plan(accountKey, planId));
    if (accountKey !== state.accountKey || requestId !== state.requestId || opId !== state.planRequestId) return;
    state.currentPlanSource = "reviewed_history";
    renderPlan(state, payload.plan || payload);
  } catch (error) {
    if (accountKey !== state.accountKey || requestId !== state.requestId || opId !== state.planRequestId) return;
    document.getElementById("ci-plan-result").textContent = error instanceof Error ? error.message : "无法读取计划状态。";
  }
}

export function isCurrentOperation(state, accountKey, requestId, operationId) {
  return state.accountKey === accountKey && state.requestId === requestId && state.operation?.id === operationId;
}

function beginOperation(state, kind, accountKey) {
  const operation = { id: ++state.operationId, kind, accountKey, requestId: state.requestId };
  state.operation = operation;
  document.getElementById("ci-account").disabled = true;
  document.getElementById("ci-refresh").disabled = true;
  state.render();
  return operation;
}

function endOperation(state, operation) {
  if (state.operation?.id !== operation.id) return;
  state.operation = null;
  document.getElementById("ci-account").disabled = false;
  document.getElementById("ci-refresh").disabled = !state.accountKey;
  if (state.currentPlan) renderPlan(state, state.currentPlan);
  state.render();
}

function applyPlanObservations(state, plan) {
  let changed = false;
  for (const planned of Array.isArray(plan?.rows) ? plan.rows : []) {
    if (!["SUCCEEDED", "UNCHANGED"].includes(planned.status)) continue;
    const observed = planned.observed;
    if (!observed || !Number.isInteger(observed.quantity) || observed.quantity < 0) continue;
    const row = state.rows.find((candidate) => token(candidate.external_listing_id) === token(planned.item_id)
      && (token(candidate.external_member_id) || "") === (token(planned.variation_id) || ""));
    if (!row || !row.channel_inventory) continue;
    row.channel_inventory.quantity = observed.quantity;
    row.channel_inventory.observed_at = text(observed.observed_at || planned.observed_at || row.channel_inventory.observed_at);
    const key = rowIdentity(row);
    state.drafts.delete(key);
    state.modified.delete(key);
    changed = true;
  }
  if (changed) state.render();
}

function pendingTargets(state, keys = state.modified) {
  const targets = [];
  for (const key of keys) {
    const row = state.rows.find((item) => rowIdentity(item) === key);
    const raw = state.drafts.get(key);
    if (!row || !writable(row) || deleted(row)) continue;
    if (!/^\d+$/.test(text(raw)) || !Number.isSafeInteger(Number(raw)) || !token(row.external_listing_id)) {
      throw new Error("请检查修改数量；每个销售项目需要可用的渠道身份和非负整数目标。");
    }
    targets.push({
      item_id: token(row.external_listing_id),
      variation_id: token(row.external_member_id) || null,
      quantity: Number(raw),
      expected_quantity: quantityOf(row),
    });
  }
  if (!targets.length) throw new Error("请先修改至少一个可操作销售项目的目标数量。");
  if (targets.length > 100) throw new Error("一次最多预览 100 个销售项目，请分批操作。");
  return targets;
}

async function previewModified(state, keys = state.modified) {
    if (state.operation) return;
    const accountKey = state.accountKey; const requestId = state.requestId;
    const reason = document.getElementById("ci-reason").value.trim();
    if (!reason) { document.getElementById("ci-status").textContent = "请填写修改原因后再预览。"; document.getElementById("ci-reason").focus(); return; }
    let targets;
    try { targets = pendingTargets(state, keys); }
    catch (error) { document.getElementById("ci-status").textContent = error.message; return; }
    ++state.planRequestId;
    state.currentPlan = null; state.currentPlanSource = "";
    invalidatePlan(state);
    document.getElementById("ci-plan-result").textContent = "正在生成服务器预览…";
    const operation = beginOperation(state, "preview", accountKey);
    try {
      const data = await writeJson(CHANNEL_INVENTORY_API.preview(accountKey), { targets, reason });
      if (!isCurrentOperation(state, accountKey, requestId, operation.id)) return;
      state.previewUnknown = false; state.confirmUnknown = false;
      const plan = data.plan || data;
      state.currentPlanSource = "preview";
      renderPlan(state, plan);
      await loadPlanHistory(state, accountKey, requestId);
    } catch (error) {
      if (!isCurrentOperation(state, accountKey, requestId, operation.id)) return;
      document.getElementById("ci-plan-panel").hidden = false;
      document.getElementById("ci-plan-result").textContent = error instanceof Error ? error.message : "预览失败，请刷新后重试。";
      if (error?.unknown) state.previewUnknown = true;
    } finally { endOperation(state, operation); }
}

function connectPlanActions(state) {
  document.getElementById("ci-confirm-ack").addEventListener("change", () => { if (state.currentPlan) renderPlan(state, state.currentPlan); });
  document.getElementById("ci-review").addEventListener("click", () => previewModified(state));

  document.getElementById("ci-confirm").addEventListener("click", async (event) => {
    const plan = state.currentPlan; const source = state.currentPlanSource;
    if (state.operation || !state.canPublish || !plan || plan.status !== "PREVIEW" || !["preview", "reviewed_history"].includes(source)) return;
    if (!document.getElementById("ci-confirm-ack").checked) return;
    const accountKey = state.accountKey; const requestId = state.requestId; const planId = plan.plan_id;
    const operation = beginOperation(state, "confirm", accountKey);
    document.getElementById("ci-plan-result").textContent = "已提交确认，后台正在逐项执行。";
    try {
      const data = await writeJson(CHANNEL_INVENTORY_API.confirm(accountKey, planId), { expected_version: plan.version });
      if (!isCurrentOperation(state, accountKey, requestId, operation.id)) return;
      state.currentPlanSource = "history";
      const resultPlan = data.plan || data;
      applyPlanObservations(state, resultPlan);
      renderPlan(state, resultPlan);
      await loadPlanHistory(state, accountKey, requestId);
    } catch (error) {
      if (!isCurrentOperation(state, accountKey, requestId, operation.id)) return;
      document.getElementById("ci-plan-result").textContent = error instanceof Error ? error.message : "确认结果待核对。";
      if (error?.unknown) {
        state.confirmUnknown = true;
        state.previewUnknown = true;
        state.currentPlan = { ...plan, status: "UNKNOWN" };
        renderPlan(state, state.currentPlan);
        try {
          const data = await requestJson(CHANNEL_INVENTORY_API.plan(accountKey, planId));
          if (!isCurrentOperation(state, accountKey, requestId, operation.id)) return;
          const resultPlan = data.plan || data;
          applyPlanObservations(state, resultPlan);
          renderPlan(state, resultPlan);
        } catch {
          if (!isCurrentOperation(state, accountKey, requestId, operation.id)) return;
          state.currentPlanSource = "history"; state.currentPlan = { ...plan, status: "UNKNOWN" }; renderPlan(state, state.currentPlan);
        }
      }
    } finally { endOperation(state, operation); }
  });

  document.getElementById("ci-check-plan").addEventListener("click", () => state.currentPlan && inspectPlan(state, state.accountKey, state.currentPlan.plan_id));
  document.getElementById("ci-reconcile-plan").addEventListener("click", async (event) => {
    const plan = state.currentPlan;
    if (state.operation || !plan || !(plan.status === "UNKNOWN" || plan.status === "RUNNING"
      || plan.rows?.some((row) => ["UNKNOWN", "SENDING"].includes(row.status)))) return;
    const accountKey = state.accountKey; const requestId = state.requestId; const planId = plan.plan_id;
    const operation = beginOperation(state, "reconcile", accountKey);
    try {
      const data = await writeJson(CHANNEL_INVENTORY_API.reconcile(accountKey, planId), {});
      if (!isCurrentOperation(state, accountKey, requestId, operation.id)) return;
      state.confirmUnknown = false;
      const resultPlan = data.plan || data;
      applyPlanObservations(state, resultPlan);
      state.currentPlanSource = "history";
      renderPlan(state, resultPlan);
      await loadPlanHistory(state, accountKey, requestId);
    } catch (error) {
      if (isCurrentOperation(state, accountKey, requestId, operation.id)) document.getElementById("ci-plan-result").textContent = error instanceof Error ? error.message : "核对失败，请稍后查看状态。";
    } finally { endOperation(state, operation); }
  });
  document.getElementById("ci-dismiss-plan").addEventListener("click", () => { document.getElementById("ci-plan-panel").hidden = true; });
}

async function loadAccountCatalog(state, accountKey) {
  const requestId = ++state.requestId;
  state.accountKey = accountKey;
  state.enabled = false;
  state.rows = [];
  state.selected.clear(); state.modified.clear(); state.drafts.clear(); state.collapsed.clear(); state.currentPlan = null; state.currentPlanSource = ""; state.previewUnknown = false; state.confirmUnknown = false;
  document.getElementById("ci-workspace").setAttribute("aria-busy", "true");
  document.getElementById("ci-loading").hidden = false;
  document.getElementById("ci-loading").querySelector("strong").textContent = "正在载入渠道目录";
  document.getElementById("ci-loading").querySelector("p").textContent = "读取销售项目与店铺库存状态；载入完成前不能编辑。";
  document.getElementById("ci-status").textContent = "正在读取所选渠道账号…";
  document.getElementById("ci-refresh").disabled = true;
  state.render();
  try {
    const payload = await requestJson(CHANNEL_INVENTORY_API.catalog(accountKey));
    if (requestId !== state.requestId || accountKey !== state.accountKey) return;
    if (!Array.isArray(payload.rows)) throw new Error("渠道目录格式暂不可用。");
    state.rows = dedupeSalesIdentities(payload.rows);
    const channel = state.accountsByKey.get(accountKey)?.channel || payload.account?.channel || "";
    const supported = supportsChannelInventory(channel);
    if (supported) await readChannelRows(state, accountKey, requestId);
    else for (const row of state.rows) row.channel_inventory = {
      quantity: null, can_write: false, unsupported: true, reason: READ_REASON_ZH.unsupported_account,
    };
    if (requestId !== state.requestId || accountKey !== state.accountKey) return;
    if (supported) await loadPlanHistory(state, accountKey, requestId);
    if (requestId !== state.requestId || accountKey !== state.accountKey) return;
    for (const control of document.querySelectorAll(".ci-controls input, .ci-controls select, .ci-filter-set input, #ci-select-visible")) control.disabled = false;
    state.enabled = true;
    document.getElementById("ci-status").textContent = supported
      ? `${payload.rows.length} 个销售项目 · 店铺库存仅供查看，输入目标后可拟定改动。`
      : `${payload.rows.length} 个销售项目 · 该渠道暂未支持店铺库存修改。`;
    document.getElementById("ci-refresh").disabled = false;
    // Family groups start folded. Deleted listing rows also start folded and remain read-only.
    for (const node of buildCatalogTree(state.rows)) {
      if (node.type === "family") {
        state.collapsed.add(node.key);
        for (const listing of node.children) if (listing.children.every(deleted)) state.collapsed.add(listing.key);
      } else if (node.children.every(deleted)) state.collapsed.add(node.key);
    }
    state.render();
  } catch (error) {
    if (requestId !== state.requestId || accountKey !== state.accountKey) return;
    document.getElementById("ci-status").textContent = error instanceof Error ? error.message : "读取渠道库存失败。";
    document.getElementById("ci-loading").querySelector("strong").textContent = "渠道目录暂不可用";
    document.getElementById("ci-loading").querySelector("p").textContent = "请刷新后重试；当前没有可编辑项目。";
    state.rows = [];
    state.render();
  } finally {
    if (requestId === state.requestId) {
      document.getElementById("ci-loading").hidden = true;
      document.getElementById("ci-workspace").setAttribute("aria-busy", "false");
      document.getElementById("ci-refresh").disabled = !state.accountKey;
    }
  }
}

async function initialize() {
  const root = document.getElementById("channel-inventory");
  if (!root) return;
  const state = createPageState();
  window.channelInventoryPageState = state;
  connectPlanActions(state);
  const accountSelect = document.getElementById("ci-account");
  try {
    const payload = await requestJson(CHANNEL_INVENTORY_API.accounts());
    const accounts = Array.isArray(payload.accounts) ? payload.accounts : [];
    state.accountsByKey = new Map(accounts.map((account) => [text(account.channel_account_key), account]));
    accountSelect.replaceChildren(new Option("选择渠道账号…", ""));
    for (const account of accounts) accountSelect.add(new Option(`${text(account.display_name)} · ${text(account.channel)}`, text(account.channel_account_key)));
    accountSelect.disabled = accounts.length === 0;
    if (!accounts.length) {
      document.getElementById("ci-status").textContent = "当前没有可查看的渠道账号。";
      document.getElementById("ci-loading").hidden = true;
      document.getElementById("ci-workspace").setAttribute("aria-busy", "false");
      return;
    }
    accountSelect.value = text(accounts[0].channel_account_key);
    accountSelect.addEventListener("change", () => {
      if (state.modified.size && !window.confirm("切换账号会丢弃尚未提交的修改。是否继续？")) {
        accountSelect.value = state.accountKey; return;
      }
      loadAccountCatalog(state, accountSelect.value);
    });
    await loadAccountCatalog(state, accountSelect.value);
  } catch (error) {
    accountSelect.replaceChildren(new Option("账号读取失败", ""));
    document.getElementById("ci-status").textContent = error instanceof Error ? error.message : "读取渠道账号失败。";
    document.getElementById("ci-loading").hidden = true;
    document.getElementById("ci-workspace").setAttribute("aria-busy", "false");
  }
  document.getElementById("ci-refresh").addEventListener("click", async () => {
    if (state.modified.size && !window.confirm("刷新会丢弃尚未提交的修改。是否继续？")) return;
    await loadAccountCatalog(state, state.accountKey);
  });
  document.getElementById("ci-search").addEventListener("input", () => state.render());
  document.getElementById("ci-sort").addEventListener("change", () => {
    state.sort = document.getElementById("ci-sort").value; state.render();
  });
  document.querySelectorAll(".ci-filter-set input").forEach((input) => input.addEventListener("change", () => state.render()));
  document.getElementById("ci-select-visible").addEventListener("change", (event) => {
    for (const key of state.visibleKeys) {
      const row = state.rows.find((item) => rowIdentity(item) === key);
      if (!row || !writable(row) || deleted(row)) continue;
      event.target.checked ? state.selected.add(key) : state.selected.delete(key);
    }
    state.render();
  });
  document.getElementById("ci-apply-bulk").addEventListener("click", () => {
    const value = document.getElementById("ci-bulk-quantity").value;
    if (!/^\d+$/.test(value) || !Number.isSafeInteger(Number(value))) return;
    for (const row of state.rows) {
      if (!state.selected.has(rowIdentity(row)) || !writable(row) || deleted(row)) continue;
      const key = rowIdentity(row);
      const original = row.channel_inventory?.quantity;
      state.drafts.set(key, value);
      if (Number(value) === original) state.modified.delete(key); else state.modified.add(key);
    }
    invalidatePlan(state); state.render();
  });
  state.refreshActionState();
}

if (typeof document !== "undefined") initialize();

