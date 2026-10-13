import { COSTING_API, costingIdempotencyKey, costingRequest } from "./costing.js";

const root = document.querySelector("[data-promotions-root]");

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

export function catalogIsComplete(finalPageComplete, hasPageError) {
  return Boolean(finalPageComplete) && !hasPageError;
}

const DATE_TOKEN = /^\d{4}-\d{2}-\d{2}$/;
function validDateToken(value) {
  if (typeof value !== "string" || !DATE_TOKEN.test(value)) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}
export function addCalendarDays(value, amount) {
  if (!validDateToken(value) || !Number.isInteger(amount)) return "";
  const parsed = new Date(`${value}T00:00:00Z`);
  parsed.setUTCDate(parsed.getUTCDate() + amount);
  return parsed.toISOString().slice(0, 10);
}
export function chileDateToken(value) {
  if (validDateToken(value)) return value;
  if (!value) return "";
  const officialLocalTimestamp = /^(\d{4}-\d{2}-\d{2})T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.exec(String(value));
  if (officialLocalTimestamp && validDateToken(officialLocalTimestamp[1])) return officialLocalTimestamp[1];
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.getTime())) return "";
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "America/Santiago", year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(parsed);
  const part = Object.fromEntries(parts.map(({ type, value: token }) => [type, token]));
  return `${part.year}-${part.month}-${part.day}`;
}
export function promotionDateDefaults(metadata, queriedAt) {
  const today = chileDateToken(queriedAt);
  const minDate = validDateToken(metadata?.min_start_date) ? metadata.min_start_date : today;
  const suppliedStart = validDateToken(metadata?.default_start_date) ? metadata.default_start_date : minDate;
  const start = suppliedStart < minDate ? minDate : suppliedStart;
  const suppliedFinish = validDateToken(metadata?.default_finish_date) ? metadata.default_finish_date : "";
  const finish = start === suppliedStart && suppliedFinish >= start && suppliedFinish <= addCalendarDays(start, 13)
    ? suppliedFinish : addCalendarDays(start, 13);
  const duration = Number(metadata?.max_duration_days);
  return { timezone: "America/Santiago", min_start_date: minDate, default_start_date: start, default_finish_date: finish, max_duration_days: Number.isInteger(duration) && duration > 0 ? duration : 14 };
}
export function priceDiscountDateIssues(start, finish, minStart, maxDuration = 14) {
  if (!validDateToken(start)) return { field: "start_date", message: "请选择开始日期。" };
  if (!validDateToken(finish)) return { field: "finish_date", message: "请选择结束日期。" };
  if (validDateToken(minStart) && start < minStart) return { field: "start_date", message: `开始日期不能早于智利日期 ${minStart}。` };
  if (finish < start) return { field: "finish_date", message: "结束日期不能早于开始日期。" };
  const lastAllowed = addCalendarDays(start, maxDuration - 1);
  if (finish > lastAllowed) return { field: "finish_date", message: `活动须按智利日期含首尾不超过 ${maxDuration} 天（最晚 ${lastAllowed}）。` };
  return null;
}
export function recoverPriceDiscountDraft(parameters, defaults, minStart, maxDuration = 14) {
  const draft = { ...(parameters || {}), finish_date_touched: false };
  if (priceDiscountDateIssues(draft.start_date, draft.finish_date, minStart, maxDuration)) {
    draft.start_date = defaults.start;
    draft.finish_date = defaults.finish;
  }
  return draft;
}

export function isRepairableBlockedPlan(plan) {
  const rows = Array.isArray(plan?.rows) ? plan.rows : [];
  return plan?.state === "BLOCKED" && !plan.confirmed_at && rows.length > 0 && rows.every((row) => row.state === "BLOCKED");
}

export function lightningPriceIssue(value, { minimum, maximum, original } = {}) {
  const price = Number(value), min = Number(minimum), max = Number(maximum), base = Number(original);
  if (value === "" || value === undefined || value === null || !Number.isInteger(price) || price < 1) return "请输入正整数闪购价。";
  if (![min, max, base].every(Number.isInteger) || min < 1 || max < min || base < 1) return "缺少有效官方价格范围或原价，无法验证闪购价。";
  const upper = Math.min(max, base);
  if (upper < min) return "官方价格范围与原价不相容，无法验证闪购价。";
  if (price < min || price > upper || price >= base) return `闪购价须在 ${min}–${Math.min(max, base - 1)} 之间且低于原价。`;
  return "";
}

export function lightningStockIssue(value, { minimum, maximum, available } = {}) {
  const stock = Number(value), min = Number(minimum), max = Number(maximum), qty = Number(available);
  if (value === "" || value === undefined || value === null) return "请填写本商品的活动预留数量。";
  if (!Number.isInteger(stock) || stock < 1) return "预留数量须为正整数。";
  if (![min, max, qty].every(Number.isInteger) || min < 1 || max < min || qty < 0) return "缺少官方数量范围或可用库存，无法验证预留数量。";
  const upper = Math.min(max, qty);
  if (upper < min) return `官方最低数量为 ${min}，但可用库存仅 ${qty}，无法满足。`;
  if (stock < min || stock > upper) return `预留数量须在 ${min}–${upper} 之间（可用库存 ${qty}）。`;
  return "";
}

if (root) {
  const $ = (selector, scope = root) => scope.querySelector(selector);
  const $$ = (selector, scope = root) => [...scope.querySelectorAll(selector)];
  const accountSelect = $("[data-account-select]");
  const status = $("[data-status]");
  const progressWrap = $("[data-progress]");
  const progressLabel = $("[data-progress-label]");
  const progressBar = $("[data-progress-bar]");
  const activityBody = $("[data-activities]");
  const itemBody = $("[data-promotion-items]");
  const editor = $("[data-editor]");
  const historyPanel = $("[data-history-panel]");
  const planPanel = $("[data-plan-panel]");
  const planRows = $("[data-plan-rows]");
  const loadArea = $("[data-load-area]");
  const loadOverlayProgress = $("[data-load-overlay-progress]");
  const confirmDialog = $("[data-confirm-dialog]");
  const permittedTypes = new Set(["DEAL", "SMART", "VOLUME", "LIGHTNING", "PRICE_DISCOUNT"]);
  const stateLabels = { READY: "可执行", BLOCKED: "阻断", SENDING: "处理中", UNKNOWN: "待核对", SUCCEEDED: "成功", FAILED: "失败", SKIPPED: "已跳过", DRAFT: "草稿", CONFIRMED: "已确认", COMPLETED: "已完成", EXPIRED: "已过期", candidate: "可报名", started: "进行中", pending: "待开始", in_progress: "进行中", active: "进行中", joined: "已参加" };
  const typeLabels = { DEAL: "优惠活动", SMART: "官方智能优惠", VOLUME: "阶梯促销", LIGHTNING: "限时闪购", PRICE_DISCOUNT: "价格折扣" };
  let accounts = [];
  let account = null;
  let items = [];
  let activities = [];
  let selectedActivity = null;
  let selectedAction = "";
  let selectedItems = new Set();
  const draftParameters = new Map();
  let view = "available";
  let complete = false;
  let loadController = null;
  let loadGeneration = 0;
  let accountGeneration = 0;
  let planGeneration = 0;
  let historyGeneration = 0;
  let plan = null;
  let executing = false;
  let recoveryMissing = [];
  const costEstimates = new Map();
  let dateDefaults = promotionDateDefaults(null, null);

  const text = (value, fallback = "—") => value === null || value === undefined || value === "" ? fallback : String(value);
  const localDateTime = (value) => {
    if (!value) return "";
    const raw = String(value);
    if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) return raw;
    const date = new Date(raw);
    if (!Number.isFinite(date.getTime())) return raw;
    return `${new Intl.DateTimeFormat("zh-CN", { timeZone: "America/Santiago", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(date)} (America/Santiago)`;
  };
  const stateLabel = (value) => stateLabels[value] || stateLabels[String(value || "").toLowerCase()] || text(value);
  const typeLabel = (value) => typeLabels[value] ? `${typeLabels[value]}（${value}）` : text(value, "未知类型");
  const clp = (value) => value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value)) ? `CLP ${new Intl.NumberFormat("es-CL", { maximumFractionDigits: 0 }).format(Number(value))}` : "—";
  const costsFor = (itemId, scenario) => {
    const rows = (costEstimates.get(String(itemId)) || []).filter((snapshot) => snapshot?.scenario === scenario);
    const specific = rows.filter((snapshot) => snapshot?.subject?.variation_id != null && String(snapshot.subject.variation_id) !== "");
    // An item-level quote is not another variant; prefer precise variant evidence.
    return specific.length ? specific : rows;
  };
  function costEstimateText(itemId, scenario) {
    const snapshots = costsFor(itemId, scenario);
    if (!snapshots.length) return "暂无对应场景核算";
    const completeCosts = snapshots.map((snapshot) => snapshot?.totals?.total_clp).filter((value) => Number.isInteger(value) && value >= 0);
    const knownCosts = snapshots.map((snapshot) => snapshot?.totals?.known_subtotal_clp ?? snapshot?.cost?.known_subtotal_clp).filter((value) => Number.isInteger(value) && value >= 0);
    const missing = snapshots.length - completeCosts.length;
    const stale = snapshots.some((snapshot) => snapshot?.staleness?.status === "stale");
    const completeRange = completeCosts.length === 1 ? clp(completeCosts[0])
      : completeCosts.length > 1 ? `${clp(Math.min(...completeCosts))}–${clp(Math.max(...completeCosts))}` : "完整成本未知";
    const range = completeCosts.length ? completeRange : knownCosts.length ? `已知成本小计 ${knownCosts.length === 1 ? clp(knownCosts[0]) : `${clp(Math.min(...knownCosts))}–${clp(Math.max(...knownCosts))}`}；总成本未知` : completeRange;
    const prices = [...new Set(snapshots.map((snapshot) => snapshot?.price_clp).filter(Number.isInteger))];
    const priceLabel = prices.length === 1 ? ` · 对应售价 ${clp(prices[0])}` : prices.length > 1 ? ` · 核算售价 ${clp(Math.min(...prices))}–${clp(Math.max(...prices))}` : "";
    return `${range}${snapshots.length > 1 ? `（${snapshots.length} 个 variation）` : ""}${priceLabel}${missing ? `；${missing} 项成本不完整` : ""}${stale ? "；核算已过期，请重算" : ""}`;
  }
  function appendCostEstimate(cell, item, scenario, { allowRecalculate = false, price = null, priceParam = "deal_price", basePrice = null } = {}) {
    const note = el("small", "", "promotion-cost-estimate");
    const refreshNote = (candidatePrice = price) => {
      const snapshots = costsFor(item.item_id, scenario);
      const differs = candidatePrice !== null && candidatePrice !== "" && Number.isInteger(Number(candidatePrice)) && Number(candidatePrice) > 0 && snapshots.length > 0 && snapshots.some((snapshot) => snapshot?.price_clp !== Number(candidatePrice));
      note.textContent = `${scenario === "regular" ? "常规价成本" : "活动价成本"}：${costEstimateText(item.item_id, scenario)}${differs ? " · 当前售价变化，需重算" : ""}`;
    };
    refreshNote();
    cell.append(document.createElement("br"), note);
    if (!allowRecalculate) return;
    const resolvePrice = (value, row) => {
      const raw = Number(value);
      if (!Number.isInteger(raw) || raw < 1) return null;
      if (priceParam === "top_deal_price" && row?.querySelector("[data-top-mode]")?.value === "discount") {
        const original = Number(basePrice);
        return Number.isInteger(original) && original > 0 && raw < 100 ? Math.round(original * (100 - raw) / 100) : null;
      }
      return raw;
    };
    cell.closest("tr")?.addEventListener("input", (event) => {
      if (event.target?.matches?.(`[data-parameter="${priceParam}"]`)) refreshNote(resolvePrice(event.target.value, event.currentTarget));
    });
    cell.closest("tr")?.addEventListener("change", (event) => {
      if (event.target?.matches?.("[data-top-mode]")) {
        const value = event.currentTarget.querySelector(`[data-parameter="${priceParam}"]`)?.value;
        if (value !== undefined) refreshNote(resolvePrice(value, event.currentTarget));
      }
    });
    const button = el("button", "按当前活动价重算成本", "button button-ghost promotion-cost-recalculate"); button.type = "button";
    button.disabled = !Number.isInteger(Number(price)) || Number(price) < 1;
    button.addEventListener("click", () => {
      const editedPrice = cell.closest("tr")?.querySelector(`[data-parameter="${priceParam}"]`)?.value;
      const actualPrice = editedPrice !== undefined ? resolvePrice(editedPrice, cell.closest("tr")) : Number(price);
      if (!Number.isInteger(actualPrice) || actualPrice < 1) { statusText("请先填写有效活动价，再核算对应成本。", "warning"); return; }
      recalculatePromotionCost(item, actualPrice, note, button);
    });
    cell.append(document.createElement("br"), button);
  }
  async function recalculatePromotionCost(item, price, output, button) {
    if (!account || !Number.isInteger(price) || price < 1 || button.disabled) return;
    const itemId = String(item.item_id);
    const previous = costEstimates.get(itemId) || [];
    const variationIds = [...new Set(previous.map((snapshot) => snapshot?.subject?.variation_id).filter((value) => value !== undefined && value !== null && String(value) !== "").map(String))];
    if (!variationIds.length) variationIds.push(null);
    const accountKey = account.account_key || account.key;
    const oldLabel = button.textContent; button.disabled = true; button.textContent = "正在核算…";
    statusText(`正在为 ${text(item.title, itemId)} 的当前活动价核算成本；逐项成功会保留。`, "info");
    let next = [...previous];
    let succeeded = 0, failed = 0;
    try {
      for (const variationId of variationIds) {
        try {
          const snapshot = await costingRequest(COSTING_API.calculations(accountKey), { method: "POST", body: {
            subject: { kind: "listing", item_id: itemId, ...(variationId ? { variation_id: variationId } : {}) },
            inputs: { scenario: "promotion", price_clp: price }, idempotency_key: costingIdempotencyKey(),
          } });
          next = next.filter((old) => old?.scenario !== "promotion" || String(old?.subject?.variation_id || "") !== String(snapshot?.subject?.variation_id || ""));
          next.push(snapshot); succeeded += 1;
        } catch { failed += 1; }
      }
      costEstimates.set(itemId, next);
      output.textContent = `活动价成本：${costEstimateText(itemId, "promotion")}`;
      statusText(failed ? `活动价成本已部分更新：${succeeded} 项成功，${failed} 项失败。` : `活动价成本已更新（${succeeded} 项）。`, failed ? "warning" : "success");
    } finally { button.disabled = false; button.textContent = oldLabel; }
  }
  const activityPrice = (value, activity) => activityState(activity) === "candidate" && Number(value) === 0 ? "未报名 / 未设置" : clp(value);
  const quantity = (value) => value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value)) ? new Intl.NumberFormat("es-CL", { maximumFractionDigits: 0 }).format(Number(value)) : "—";
  const stockText = (value) => {
    if (value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value))) return quantity(value);
    if (value && typeof value === "object") {
      if (value.min !== undefined || value.max !== undefined) return `${quantity(value.min)}–${quantity(value.max)}`;
      return text(value.available_quantity ?? value.quantity ?? value.remaining_stock, "按平台规则");
    }
    return "—";
  };
  const draftKey = (itemId) => `${selectedActivity?.key || ""}::${itemId}`;
  const datesForActivity = (activity) => {
    const candidateStart = chileDateToken(activity?.start_date);
    const start = validDateToken(candidateStart) && candidateStart > dateDefaults.default_start_date ? candidateStart : dateDefaults.default_start_date;
    const suppliedFinish = start === dateDefaults.default_start_date ? dateDefaults.default_finish_date : "";
    return { start, finish: suppliedFinish || addCalendarDays(start, dateDefaults.max_duration_days - 1) };
  };
  const el = (tag, value, className) => { const node = document.createElement(tag); if (value !== undefined) node.textContent = value; if (className) node.className = className; return node; };
  const statusText = (message, tone = "info") => { status.textContent = message; status.dataset.tone = tone; };
  const api = async (url, options = {}) => {
    const response = await fetch(url, { credentials: "same-origin", ...options, headers: { "Content-Type": "application/json", ...(options.headers || {}) } });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload?.error?.message || payload?.detail || `请求失败 (${response.status})`);
    return payload.data;
  };
  const post = (url, body = {}) => {
    const idempotencyKey = body.idempotency_key || createSubmissionKey();
    return api(url, { method: "POST", body: JSON.stringify(body), headers: {
      "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]')?.content || "",
      "Idempotency-Key": idempotencyKey,
    } });
  };
  const activityState = (activity) => String(activity.status || "").toLowerCase();
  const keyId = (activity) => `${activity.id || ""}::${activity.type || "UNKNOWN"}::${activity.name || ""}::${activityState(activity)}`;
  const actionList = (activity) => {
    if (!permittedTypes.has(activity.type) || (!activity.id && activity.type !== "PRICE_DISCOUNT")) return [];
    const state = activityState(activity);
    const fallback = state === "candidate" ? ["join"]
      : ["started", "pending", "in_progress", "active", "joined"].includes(state) && !(activity.type === "LIGHTNING" && state === "started") ? ["exit"] : [];
    const actions = Array.isArray(activity.actions) && activity.actions.length ? activity.actions : fallback;
    if (state === "candidate") return actions.filter((action) => action === "join");
    if (["started", "pending", "in_progress", "active", "joined"].includes(state)) {
      const allowed = actions.filter((action) => ["modify", "exit"].includes(action));
      return activity.type === "LIGHTNING" && state === "started" ? allowed.filter((action) => action !== "exit") : allowed;
    }
    return [];
  };
  const defaultActionFor = (activity) => {
    const actions = actionList(activity);
    if (view === "joined") return actions.includes("modify") ? "modify" : actions.includes("exit") ? "exit" : "";
    return actions.includes("join") ? "join" : "";
  };
  const actionFor = (activity) => activity === selectedActivity && selectedAction ? selectedAction : defaultActionFor(activity);
  const getAllRows = () => [...itemBody.querySelectorAll("tr[data-item-id]")];

  function productCell(item) {
    const cell = el("div", undefined, "product-cell");
    const image = document.createElement("img");
    image.alt = "";
    image.loading = "lazy";
    let thumbnail = image;
    const url = item.thumbnail_url;
    try {
      const parsed = new URL(url, window.location.href);
      const safeMlStatic = parsed.protocol === "https:" && (parsed.hostname === "mlstatic.com" || parsed.hostname.endsWith(".mlstatic.com")) && !parsed.username && !parsed.password;
      const safeLocalAsset = parsed.origin === window.location.origin && parsed.pathname.startsWith("/static/") && !parsed.username && !parsed.password;
      if (safeMlStatic || safeLocalAsset) image.src = parsed.href;
      else throw new Error("unsafe thumbnail");
      image.addEventListener("error", () => { image.replaceWith(el("span", "无图", "product-thumb-placeholder")); }, { once: true });
    } catch { thumbnail = el("span", "无图", "product-thumb-placeholder"); }
    const info = el("div");
    const title = el("button", text(item.title, item.item_id), "product-title");
    title.type = "button";
    title.title = text(item.title, item.item_id);
    title.setAttribute("aria-expanded", "false");
    title.addEventListener("click", () => { const expanded = title.getAttribute("aria-expanded") === "true"; title.setAttribute("aria-expanded", String(!expanded)); });
    info.append(title, el("div", text(item.item_id), "product-identity"));
    cell.append(thumbnail, info);
    return cell;
  }

  function aggregateActivities() {
    const groups = new Map();
    for (const item of items) for (const activity of (Array.isArray(item.activities) ? item.activities : [])) {
      const key = keyId(activity);
      if (!groups.has(key)) groups.set(key, { ...activity, key, products: [] });
      groups.get(key).products.push(item);
    }
    activities = [...groups.values()];
  }

  function visibleActivities() {
    const filter = $("[data-activity-filter]").value;
    return activities.filter((activity) => {
      const joined = ["in_progress", "started", "pending", "active", "joined"].includes(activityState(activity));
      if (view === "available" && joined) return false;
      if (view === "joined" && !joined) return false;
      if (filter === "eligible") return !joined && actionFor(activity) === "join";
      if (filter === "joined") return joined;
      return true;
    });
  }

  function renderActivities() {
    activityBody.replaceChildren();
    const groups = visibleActivities();
    if (!groups.length) {
      const row = activityBody.insertRow(); const cell = row.insertCell(); cell.colSpan = 6; cell.className = "empty-row";
      cell.textContent = complete ? "没有符合条件的活动。" : "尚未载入活动。";
      return;
    }
    for (const activity of groups) {
      const row = activityBody.insertRow(); row.className = "promotion-group-row";
      const expandCell = row.insertCell();
      const expand = el("button", "＋"); expand.type = "button"; expand.dataset.expand = activity.key; expand.setAttribute("aria-label", `展开 ${text(activity.name, activity.type)} 商品`); expandCell.append(expand);
      const name = row.insertCell(); name.className = "promotion-name"; name.append(document.createTextNode(text(activity.name, "未命名活动")));
      row.insertCell().append(el("span", typeLabel(activity.type), "state-chip"));
      row.insertCell().append(el("span", stateLabel(activity.status), "state-chip"));
      row.insertCell().textContent = String(activity.products.length);
      row.insertCell().textContent = [activity.start_date, activity.finish_date].filter(Boolean).map(localDateTime).join(" — ") || text(activity.min_discounted_price ? `最低 ${clp(activity.min_discounted_price)}` : activity.suggested_discounted_price ? `建议 ${clp(activity.suggested_discounted_price)}` : "按平台规则");
      const detail = activityBody.insertRow(); detail.hidden = true; detail.className = "promotion-products-row";
      const detailCell = detail.insertCell(); detailCell.colSpan = 6;
      const wrapper = el("div", undefined, "promotion-products");
      if (view === "joined") {
        const batchEdit = el("button", "批量编辑此活动", "button button-secondary"); batchEdit.type = "button";
        batchEdit.disabled = !activity.products.some((item) => {
          const matching = (item.activities || []).find((candidate) => keyId(candidate) === activity.key) || {};
          return actionList({ ...matching, ...activity, actions: matching.actions || activity.actions || [] }).includes("modify") && !item.error && !matching.error && item.activities_complete !== false;
        });
        batchEdit.addEventListener("click", () => {
          selectedItems = new Set(activity.products.filter((item) => {
            const matching = (item.activities || []).find((candidate) => keyId(candidate) === activity.key) || {};
            return actionList({ ...matching, ...activity, actions: matching.actions || activity.actions || [] }).includes("modify") && !item.error && !matching.error && item.activities_complete !== false;
          }).map((item) => item.item_id));
          selectActivity(activity);
        });
        wrapper.append(batchEdit);
      }
      const table = document.createElement("table"); table.className = "promotions-table";
      table.innerHTML = '<thead><tr><th>商品</th><th>原价</th><th>活动价</th><th>Meli+ 价</th><th>平台补贴</th><th>资格</th><th>动作</th></tr></thead>';
      const body = document.createElement("tbody");
      for (const item of activity.products) {
        const tr = body.insertRow();
        tr.insertCell().append(productCell(item));
        const matching = (item.activities || []).find((candidate) => keyId(candidate) === activity.key) || {};
        const originalCell = tr.insertCell(); originalCell.textContent = clp(matching.original_price ?? item.original_price);
        appendCostEstimate(originalCell, item, "regular");
        const dealPrice = matching.price ?? item.current_price;
        const dealCell = tr.insertCell(); dealCell.textContent = activityPrice(dealPrice, activity);
        appendCostEstimate(dealCell, item, "promotion", { allowRecalculate: true, price: Number(dealPrice) });
        const topPriceCell = tr.insertCell(); topPriceCell.textContent = clp(matching.top_deal_price);
        if (matching.top_deal_price !== null && matching.top_deal_price !== undefined) appendCostEstimate(topPriceCell, item, "promotion", { allowRecalculate: true, price: Number(matching.top_deal_price) });
        const subsidy = matching.meli_percentage !== undefined || matching.seller_percentage !== undefined
          ? `平台 ${text(matching.meli_percentage, "—")}% · 卖家 ${text(matching.seller_percentage, "—")}%` : "—";
        tr.insertCell().textContent = subsidy;
        tr.insertCell().textContent = text(item.error || (matching.eligible === false ? matching.reason : activityState(activity) === "candidate" ? "可报名" : "符合活动商品"));
        const actionCell = tr.insertCell();
        const rowActions = actionList({ ...matching, ...activity, actions: matching.actions || activity.actions || [] });
        const editable = rowActions.includes("modify") && !matching.error && !item.error && item.activities_complete !== false;
        if (view === "joined") {
          if (editable) {
            const edit = el("button", "编辑", "button button-secondary"); edit.type = "button";
            edit.addEventListener("click", () => { selectedItems = new Set([item.item_id]); selectActivity(activity); });
            actionCell.append(edit);
          }
          if (rowActions.includes("exit") && !matching.error && !item.error && item.activities_complete !== false) {
            const exit = el("button", "退出", "button button-secondary"); exit.type = "button";
            exit.addEventListener("click", () => {
              selectedItems = new Set([item.item_id]); selectActivity(activity);
              selectedAction = "exit"; $("[data-action-select]").value = "exit";
              $("[data-bulk-price-controls]").hidden = true; renderSelectedItems();
            });
            actionCell.append(exit);
          }
          if (!editable && !rowActions.includes("exit")) actionCell.textContent = permittedTypes.has(activity.type) ? "只读" : "未知类型，只读";
        } else if (rowActions.includes("join") && !matching.error && !item.error && item.activities_complete !== false) {
          const choose = document.createElement("input"); choose.type = "checkbox"; choose.dataset.chooseItem = item.item_id; choose.dataset.activityKey = activity.key;
          choose.setAttribute("aria-label", `选择报名商品 ${text(item.title, item.item_id)}`); actionCell.append(choose);
        } else actionCell.textContent = permittedTypes.has(activity.type) ? "只读" : "未知类型，只读";
      }
      table.append(body); wrapper.append(table); detailCell.append(wrapper);
      expand.addEventListener("click", () => { detail.hidden = !detail.hidden; expand.textContent = detail.hidden ? "＋" : "−"; expand.setAttribute("aria-expanded", String(!detail.hidden)); });
      row.addEventListener("dblclick", (event) => { if (event.target === row || event.target === name) expand.click(); });
      body.addEventListener("change", (event) => {
        const input = event.target.closest("[data-choose-item]"); if (!input) return;
        if (selectedActivity && selectedActivity.key !== activity.key) selectedItems.clear();
        if (input.checked) selectedItems.add(input.dataset.chooseItem); else selectedItems.delete(input.dataset.chooseItem);
        if (selectedItems.size) selectActivity(activity); else refreshPreviewButton();
      });
    }
  }

  function setView(next) {
    view = next;
    $$('[data-view]').forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.view === view)));
    const history = view === "history" || view === "pending";
    $("[data-activity-panel]").hidden = history;
    historyPanel.hidden = view !== "history";
    planPanel.hidden = view !== "pending" || !plan;
    $("[data-list-title]").textContent = view === "joined" ? "已参加活动" : "可报名活动";
    $("[data-list-note]").textContent = view === "joined" ? "查看进行中商品及可用的修改 / 退出动作。" : "活动按平台规则分组；展开活动查看商品。";
    $("[data-select-visible]").hidden = view === "joined";
    $("[data-activity-filter]").value = "all";
    selectedItems.clear(); editor.hidden = true;
    renderActivities();
    if (history || view === "pending") loadHistory();
  }

  function selectActivity(activity) {
    saveDraftValues();
    recoveryMissing = [];
    $(`[data-recovery-note]`).textContent = ""; $(`[data-recovery-ack-wrap]`).hidden = true; $(`[data-recovery-ack]`).checked = false;
    discardUnconfirmedPlan();
    selectedActivity = activity;
    const selected = activity.products.filter((item) => selectedItems.has(item.item_id));
    const perItemActions = selected.map((item) => actionList((item.activities || []).find((candidate) => keyId(candidate) === activity.key) || activity));
    const offered = perItemActions.length ? perItemActions.reduce((common, actions) => common.filter((action) => actions.includes(action)), ["join", "modify", "exit"]) : actionList(activity);
    selectedAction = offered.includes("modify") ? "modify" : offered.includes("join") ? "join" : offered[0] || "";
    const actionSelect = $("[data-action-select]"); actionSelect.replaceChildren();
    for (const action of offered) actionSelect.append(new Option(({ join: "报名", modify: "修改", exit: "退出" })[action], action));
    actionSelect.disabled = offered.length < 2;
    $("[data-bulk-price-controls]").hidden = ["SMART", "VOLUME"].includes(activity.type) || selectedAction === "exit";
    $("[data-bulk-stock-controls]").hidden = activity.type !== "LIGHTNING" || selectedAction === "exit";
    $("[data-reset-discount-dates]").hidden = activity.type !== "PRICE_DISCOUNT" || selectedAction === "exit";
    $("[data-date-guidance]").hidden = activity.type !== "PRICE_DISCOUNT" || selectedAction === "exit";
    $("[data-selected-promotion]").textContent = text(activity.name, activity.type);
    $("[data-selected-meta]").textContent = `${typeLabel(activity.type)} · ${stateLabel(activity.status)} · ${activity.products.length} 个商品`;
    editor.hidden = false;
    renderSelectedItems();
    editor.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function saveDraftValues() {
    for (const row of getAllRows()) {
      const draft = { finish_date_touched: draftParameters.get(draftKey(row.dataset.itemId))?.finish_date_touched === true };
      row.querySelectorAll("[data-parameter]").forEach((field) => { draft[field.dataset.parameter] = field.value; });
      const mode = row.querySelector("[data-top-mode]");
      if (mode) draft.top_mode = mode.value;
      draftParameters.set(draftKey(row.dataset.itemId), draft);
    }
  }

  function renderSelectedItems() {
    if (!selectedActivity) return;
    itemBody.replaceChildren();
    const action = actionFor(selectedActivity);
    const products = selectedActivity.products;
    for (const item of products) {
      const tr = itemBody.insertRow(); tr.dataset.itemId = item.item_id;
      const matchingActivity = (item.activities || []).find((candidate) => keyId(candidate) === selectedActivity.key) || {};
      const itemActions = actionList(matchingActivity);
      const check = document.createElement("input"); check.type = "checkbox"; check.dataset.selected = item.item_id; check.checked = selectedItems.has(item.item_id); check.disabled = Boolean(item.error || matchingActivity.error) || item.activities_complete === false || !action || !itemActions.includes(action) || !permittedTypes.has(selectedActivity.type);
      check.setAttribute("aria-label", `选择 ${text(item.title, item.item_id)}`); tr.insertCell().append(check);
      tr.insertCell().append(productCell(item));
      const current = matchingActivity;
      const regularCell = tr.insertCell(); regularCell.textContent = clp(current.original_price ?? item.original_price);
      appendCostEstimate(regularCell, item, "regular");
      const proposedPrice = Object.prototype.hasOwnProperty.call(draftParameters.get(draftKey(item.item_id)) || {}, "deal_price")
        ? draftParameters.get(draftKey(item.item_id)).deal_price : current.price ?? item.current_price;
      const dealCell = tr.insertCell(); dealCell.textContent = activityPrice(proposedPrice, selectedActivity);
      appendCostEstimate(dealCell, item, "promotion", { allowRecalculate: true, price: Number(proposedPrice) });
      const topPriceCell = tr.insertCell(); topPriceCell.textContent = clp(current.top_deal_price);
      if (current.top_deal_price !== null && current.top_deal_price !== undefined) appendCostEstimate(topPriceCell, item, "promotion", { allowRecalculate: true, price: Number(current.top_deal_price), priceParam: "top_deal_price", basePrice: Number(current.original_price ?? item.original_price) });
      tr.insertCell().textContent = current.meli_percentage !== undefined ? `平台 ${current.meli_percentage}% / 卖家 ${text(current.seller_percentage, "—")}%` : "—";
      tr.insertCell().textContent = stockText(current.stock ?? item.available_quantity ?? current.remaining_stock);
      const inputCell = tr.insertCell(); inputCell.className = "parameter-cell"; const key = draftKey(item.item_id); const draft = draftParameters.get(key) || {};
      if (selectedActivity.type === "PRICE_DISCOUNT") {
        const defaults = datesForActivity(current);
        if (!Object.prototype.hasOwnProperty.call(draft, "start_date")) draft.start_date = defaults.start;
        if (!Object.prototype.hasOwnProperty.call(draft, "finish_date")) draft.finish_date = defaults.finish;
        if (!Object.prototype.hasOwnProperty.call(draft, "finish_date_touched")) draft.finish_date_touched = false;
        draftParameters.set(key, draft);
      }
      const input = (name, value, label, type = "number") => {
        const fieldLabel = el("label", undefined, "row-field"); fieldLabel.append(el("span", label));
        const field = document.createElement("input"); field.type = type; field.dataset.parameter = name;
        if (type === "number") { field.min = "1"; field.step = "1"; field.className = "row-price-input"; }
        field.value = Object.prototype.hasOwnProperty.call(draft, name) ? draft[name] : (value ?? "");
        field.setAttribute("aria-label", `${label}: ${text(item.title, item.item_id)}`); fieldLabel.append(field); inputCell.append(fieldLabel);
      };
      if (selectedAction === "exit") inputCell.textContent = "退出活动，不提交价格或数量";
      else if (["DEAL", "PRICE_DISCOUNT"].includes(selectedActivity.type)) {
        input("deal_price", current.price || "", "活动价");
        if (selectedActivity.type === "DEAL" || (selectedActivity.type === "PRICE_DISCOUNT" && current.top_deal_price)) {
          input("top_deal_price", current.top_deal_price || "", "Meli+ 价格或总折扣");
          const modeLabel = el("label", undefined, "row-field"); modeLabel.append(el("span", "Meli+ 输入方式"));
          const mode = document.createElement("select"); mode.dataset.topMode = "true"; mode.setAttribute("aria-label", "Meli+ 价格输入方式");
          mode.append(new Option("最终价格", "price"), new Option("相对原价折扣 %", "discount")); mode.value = draft.top_mode || "price"; modeLabel.append(mode); inputCell.append(modeLabel);
        }
        if (selectedActivity.type === "PRICE_DISCOUNT") {
          input("start_date", draft.start_date, "开始日期", "date"); input("finish_date", draft.finish_date, "结束日期", "date");
        }
      } else if (selectedActivity.type === "LIGHTNING") {
        const original = Number(current.original_price ?? item.original_price);
        const suggested = current.suggested_discounted_price;
        const minimum = current.min_discounted_price;
        const maximum = current.max_discounted_price;
        const validSuggestion = typeof suggested === "number" && Number.isInteger(suggested) && lightningPriceIssue(suggested, { minimum, maximum, original }) === "";
        input("deal_price", Object.prototype.hasOwnProperty.call(draft, "deal_price") ? draft.deal_price : validSuggestion ? suggested : "", "闪购价格");
        const priceRangeText = Number.isInteger(Number(minimum)) && Number.isInteger(Number(maximum)) && Number.isInteger(original) ? `${clp(minimum)}–${clp(Math.min(Number(maximum), original - 1))}` : "官方价格范围或原价缺失，无法验证";
        inputCell.append(el("p", validSuggestion ? `官方建议 ${clp(suggested)}；本商品有效范围 ${priceRangeText}。` : `无有效官方建议价，请按本商品有效范围 ${priceRangeText} 手动填写。`, "lightning-guidance"));
        const range = current.stock && typeof current.stock === "object" ? current.stock : {};
        input("stock", Object.prototype.hasOwnProperty.call(draft, "stock") ? draft.stock : "", "本商品预留数量");
        const stockUpper = Math.min(Number(range.max), Number(item.available_quantity));
        const stockLabel = range.min == null || range.max == null || item.available_quantity == null ? "缺少官方范围或库存，无法验证" : stockUpper < Number(range.min) ? `官方最低 ${quantity(range.min)}，但可用库存仅 ${quantity(item.available_quantity)}，无法满足` : `${quantity(range.min)}–${quantity(stockUpper)}（库存 ${quantity(item.available_quantity)}）`;
        inputCell.append(el("p", `本商品数量范围：${stockLabel}。`, "lightning-guidance"));
      }
      else inputCell.textContent = selectedActivity.type === "SMART" ? "接受官方报价" : "接受活动规则";
      tr.insertCell().textContent = text(item.error || current.reason || (current.min_discounted_price != null && current.max_discounted_price != null ? `允许 ${clp(current.min_discounted_price)}–${clp(current.max_discounted_price)}` : "提交时由平台校验"));
    }
    $("[data-item-count]").textContent = `${selectedItems.size} 项已选择 · ${products.length} 项已载入 · ${complete ? "账号商品扫描完整" : "当前仅为部分结果，不能全选"}`;
    $("[data-select-items]").disabled = !complete;
    refreshPreviewButton();
  }

  function onSelectedChange(event) {
    saveDraftValues();
    const checkbox = event.target.closest("[data-selected]");
    if (!checkbox) { discardUnconfirmedPlan(); return; }
    discardUnconfirmedPlan();
    checkbox.checked ? selectedItems.add(checkbox.dataset.selected) : selectedItems.delete(checkbox.dataset.selected);
    renderSelectedItems();
  }

  function refreshPreviewButton() {
    $("[data-preview]").disabled = !selectedActivity || selectedItems.size === 0 || !permittedTypes.has(selectedActivity.type) || !actionFor(selectedActivity);
  }

  function parameterValue(row, name) {
    const input = row.querySelector(`[data-parameter="${name}"]`);
    if (!input || input.value === "") return undefined;
    const value = name.endsWith("_date") ? input.value : Number(input.value);
    return Number.isFinite(value) || typeof value === "string" ? value : undefined;
  }

  function applyBulkRule() {
    const mode = $("[data-bulk-mode]").value;
    const value = Number($("[data-bulk-value]").value);
    for (const tr of getAllRows()) {
      if (!selectedItems.has(tr.dataset.itemId)) continue;
      const item = selectedActivity.products.find((candidate) => candidate.item_id === tr.dataset.itemId);
      const current = (item.activities || []).find((x) => keyId(x) === selectedActivity.key) || {};
      const target = tr.querySelector('[data-parameter="deal_price"]');
      if (target && ["percent", "amount", "suggested"].includes(mode)) {
        if (mode === "suggested") target.value = selectedActivity.type === "LIGHTNING" ? (current.suggested_discounted_price ?? "") : (current.suggested_discounted_price || selectedActivity.suggested_discounted_price || "");
        else {
          const originalPrice = Number(current.original_price ?? item.original_price);
          if (!(originalPrice > 0 && Number.isInteger(value) && value > 0)) continue;
          const amount = mode === "percent" ? Math.round(originalPrice * (100 - value) / 100) : originalPrice - value;
          target.value = String(amount);
        }
      }
    }
  }

  function clearValidation() {
    for (const field of $$('[data-parameter]')) {
      field.removeAttribute("aria-invalid");
      field.closest(".row-field")?.querySelector(".field-error")?.remove();
    }
    $(`[data-validation-summary]`).textContent = "";
    if (status.dataset.tone === "error") statusText("输入已更新，请检查每行条件后重新预览。", "info");
  }

  function applyBulkStock() {
    const value = $(`[data-bulk-stock]`).value;
    for (const row of getAllRows()) if (selectedItems.has(row.dataset.itemId)) {
      const target = row.querySelector('[data-parameter="stock"]');
      if (target) target.value = value;
    }
    saveDraftValues(); clearValidation();
  }

  function validateLightningRows(rows) {
    const errors = [];
    for (const row of rows) {
      const tr = getAllRows().find((candidate) => candidate.dataset.itemId === row.item_id);
      const item = selectedActivity.products.find((candidate) => candidate.item_id === row.item_id);
      const current = (item.activities || []).find((candidate) => keyId(candidate) === selectedActivity.key) || {};
      const range = current.stock && typeof current.stock === "object" ? current.stock : {};
      const issues = [
        ["deal_price", lightningPriceIssue(row.parameters.deal_price, { minimum: current.min_discounted_price, maximum: current.max_discounted_price, original: current.original_price ?? item.original_price })],
        ["stock", lightningStockIssue(row.parameters.stock, { minimum: range.min, maximum: range.max, available: item.available_quantity })],
      ].filter(([, message]) => message);
      for (const [name, message] of issues) {
        const field = tr?.querySelector(`[data-parameter="${name}"]`);
        if (field) {
          field.setAttribute("aria-invalid", "true");
          field.closest(".row-field")?.append(el("span", message, "field-error"));
        }
        errors.push(`${text(item.title, item.item_id)}：${message}`);
      }
    }
    return errors;
  }

  function validatePriceDiscountDates(rows) {
    const errors = [];
    for (const row of rows) {
      const item = selectedActivity.products.find((candidate) => candidate.item_id === row.item_id);
      const issue = priceDiscountDateIssues(row.parameters.start_date, row.parameters.finish_date, dateDefaults.min_start_date, dateDefaults.max_duration_days);
      if (!issue) continue;
      const tr = getAllRows().find((candidate) => candidate.dataset.itemId === row.item_id);
      const field = tr?.querySelector(`[data-parameter="${issue.field}"]`);
      if (field) {
        field.setAttribute("aria-invalid", "true");
        field.closest(".row-field")?.append(el("span", issue.message, "field-error"));
      }
      errors.push(`${text(item?.title, row.item_id)}：${issue.message}`);
    }
    if (errors.length) {
      $(`[data-validation-summary]`).textContent = `请修正 ${errors.length} 个日期问题：${errors.join("；")}`;
      $(`[data-status]`).focus?.();
    }
    return errors;
  }

  function parametersFor(tr) {
    if (selectedAction === "exit") return {};
    const parameters = {};
    for (const name of ["deal_price", "top_deal_price", "stock", "start_date", "finish_date"]) {
      const value = parameterValue(tr, name); if (value !== undefined) parameters[name] = value;
    }
    const original = selectedActivity.products.find((item) => item.item_id === tr.dataset.itemId);
    const existing = (original.activities || []).find((x) => keyId(x) === selectedActivity.key) || {};
    // Existing Meli+ price is retained unless the operator explicitly entered a replacement.
    if (existing.top_deal_price && parameters.top_deal_price === undefined) parameters.top_deal_price = Number(existing.top_deal_price);
    const topMode = tr.querySelector("[data-top-mode]")?.value;
    const explicitTopPrice = tr.querySelector('[data-parameter="top_deal_price"]')?.value !== "";
    if (explicitTopPrice && parameters.top_deal_price !== undefined && topMode === "discount") {
      const originalPrice = Number(existing.original_price ?? original.original_price);
      const discount = parameters.top_deal_price;
      if (Number.isInteger(originalPrice) && originalPrice > 0 && Number.isInteger(discount) && discount > 0 && discount < 100) {
        parameters.top_deal_price = Math.round(originalPrice * (100 - discount) / 100);
      }
    }
    return parameters;
  }

  async function preview() {
    saveDraftValues();
    clearValidation();
    const action = actionFor(selectedActivity);
    const bulkMode = $("[data-bulk-mode]").value;
    const bulkValue = Number($("[data-bulk-value]").value);
    if (bulkMode === "percent" && (!Number.isInteger(bulkValue) || bulkValue < 1 || bulkValue > 99)) {
      statusText("折扣比例须为 1–99 的整数；系统不会自动调整价格。", "error"); return;
    }
    for (const tr of getAllRows().filter((candidate) => selectedItems.has(candidate.dataset.itemId))) {
      if (tr.querySelector("[data-top-mode]")?.value === "discount") {
        const percent = parameterValue(tr, "top_deal_price");
        if (percent !== undefined && (!Number.isInteger(percent) || percent < 1 || percent > 99)) {
          statusText("Meli+ 总折扣比例须为 1–99 的整数。", "error"); return;
        }
      }
    }
    const rows = getAllRows().filter((tr) => selectedItems.has(tr.dataset.itemId)).map((tr) => ({ item_id: tr.dataset.itemId, parameters: parametersFor(tr) }));
    if (selectedActivity.type === "PRICE_DISCOUNT" && selectedAction !== "exit") {
      const errors = validatePriceDiscountDates(rows);
      if (errors.length) {
        statusText(`预览未发送：发现 ${errors.length} 个日期问题，请查看每行提示。`, "error");
        itemBody.querySelector('[aria-invalid="true"]')?.focus(); return;
      }
    }
    if (selectedActivity.type === "LIGHTNING" && selectedAction !== "exit") {
      const errors = validateLightningRows(rows);
      if (errors.length) {
        $(`[data-validation-summary]`).textContent = `请修正 ${errors.length} 个问题：${errors.join("；")}`;
        statusText(`预览未发送：发现 ${errors.length} 个价格或数量问题，请查看每行提示。`, "error");
        itemBody.querySelector('[aria-invalid="true"]')?.focus(); return;
      }
    }
    if (recoveryMissing.length && !$(`[data-recovery-ack]`).checked) {
      statusText(`尚有 ${recoveryMissing.length} 项未能匹配；请先阅读清单并明确确认仅预览已恢复商品。`, "error");
      $(`[data-recovery-ack]`).focus(); return;
    }
    if (rows.some((row) => Object.values(row.parameters).some((value) => typeof value === "number" && (!Number.isInteger(value) || value < 1)))) {
      statusText("价格和数量须为正整数；请修正每一行后重新预览。", "error"); return;
    }
    const generation = accountGeneration;
    try {
      const body = { account_key: account.account_key || account.account_key_id || account.key, promotion_id: String(selectedActivity.id || ""), promotion_type: selectedActivity.type, action, rows, idempotency_key: createSubmissionKey() };
      const result = await post("/api/promotions/previews", body);
      if (generation !== accountGeneration) return;
      plan = result;
      recoveryMissing = []; $(`[data-recovery-note]`).textContent = ""; $(`[data-recovery-ack-wrap]`).hidden = true; $(`[data-recovery-ack]`).checked = false;
      savePlanUrl(plan.plan_id);
      renderPlan(); setView("pending");
      statusText("预览已保存。请检查逐项结果；Admin 可继续明确确认。", "info");
    } catch (error) { if (generation === accountGeneration) statusText(error.message, "error"); }
  }

  function savePlanUrl(planId) {
    if (!planId) return;
    const url = new URL(window.location.href); url.searchParams.set("plan", planId); history.replaceState({}, "", url);
  }

  function clearPlanUrl() { const url = new URL(window.location.href); url.searchParams.delete("plan"); history.replaceState({}, "", url); }

  function discardUnconfirmedPlan() {
    if (!plan || !["DRAFT", "READY", "BLOCKED"].includes(plan.state)) return;
    if (plan.state === "BLOCKED" && !plan.confirmed_at && (plan.rows || []).length && plan.rows.every((row) => row.state === "BLOCKED")) return;
    plan = null; clearPlanUrl(); planPanel.hidden = true;
  }

  function renderPlan() {
    if (!plan) { planPanel.hidden = true; return; }
    planPanel.hidden = false;
    const rows = Array.isArray(plan.rows) ? plan.rows : [];
    const blockedOnly = isRepairableBlockedPlan(plan);
    const ready = rows.filter((row) => row.state === "READY").length;
    const needsReconcile = rows.some((row) => ["UNKNOWN", "SENDING"].includes(row.state));
    $("[data-plan-summary]").textContent = `${typeLabel(plan.promotion_type)} · ${({join: "报名", modify: "修改", exit: "退出"})[plan.action] || text(plan.action)} · ${rows.length} 项；${ready} 项可执行 · ${stateLabel(plan.state)} · ${localDateTime(plan.expires_at)}`;
    planRows.replaceChildren();
    for (const row of rows) {
      const tr = planRows.insertRow(); tr.insertCell().append(productCell(row));
      tr.insertCell().textContent = clp(row.original_price); tr.insertCell().textContent = clp(row.current_price);
      const dateText = row.parameters?.start_date && row.parameters?.finish_date ? ` · 智利时间 ${row.parameters.start_date} 至 ${row.parameters.finish_date}（含首尾）` : "";
      tr.insertCell().textContent = `${clp(row.proposed_price)}${row.proposed_top_price ? ` / Meli+ ${clp(row.proposed_top_price)}` : ""}${row.parameters?.stock !== undefined ? ` / 数量 ${stockText(row.parameters.stock)}` : ""}${dateText}`;
      const stateCell = tr.insertCell(); stateCell.append(el("span", stateLabels[row.state] || text(row.state), "state-chip"));
      if (blockedOnly && row.state === "BLOCKED") stateCell.firstChild.textContent = "预览未通过（未提交）";
      if (row.reason) stateCell.append(el("div", row.reason));
    }
    const canExecute = Boolean(account?.can_execute);
    const sending = rows.some((row) => row.state === "SENDING");
    const terminal = ["COMPLETED", "EXPIRED", "CANCELLED", "FAILED"].includes(plan.state);
    $("[data-confirm]").hidden = !canExecute || Boolean(plan.confirmed_at) || ready === 0 || sending || terminal;
    $("[data-run-next]").hidden = !canExecute || !plan.confirmed_at || ready === 0 || sending || terminal;
    $("[data-reconcile]").hidden = !canExecute || !needsReconcile;
    $("[data-repair-preview]").hidden = !blockedOnly;
    if (blockedOnly) $("[data-plan-summary]").textContent = $("[data-plan-summary]").textContent.replace(stateLabel(plan.state), "预览未通过（未提交）");
    $("[data-plan-note]").textContent = blockedOnly ? "所有商品均未通过预览，因此没有提交报名或变更；无需撤销。可重新载入资格并修正后重新预览。" : "";
    $("[data-confirm]").disabled = ready === 0 || Boolean(plan.expires_at && new Date(plan.expires_at) < new Date());
  }

  async function loadPlan(planId) {
    const generation = ++planGeneration;
    const accountVersion = accountGeneration;
    try {
      const loaded = await api(`/api/promotions/plans/${encodeURIComponent(planId)}`);
      if (generation !== planGeneration || accountVersion !== accountGeneration) return;
      plan = loaded; savePlanUrl(planId);
      account = accounts.find((entry) => (entry.account_key || entry.key) === plan.account_key) || account;
      if (account) accountSelect.value = account.account_key || account.key;
      renderPlan(); setView("pending");
    }
    catch (error) { if (generation === planGeneration && accountVersion === accountGeneration) statusText(`无法恢复计划：${error.message}`, "error"); }
  }

  async function repairBlockedPreview() {
    recoveryMissing = [];
    const oldPlan = plan, rows = oldPlan?.rows || [];
    if (!isRepairableBlockedPlan(oldPlan)) return;
    const accountVersion = accountGeneration;
    const oldIds = rows.map((row) => row.item_id);
    const activityPrefix = `${oldPlan.promotion_id}::${oldPlan.promotion_type}::`;
    if (oldPlan.promotion_type !== "PRICE_DISCOUNT") {
      for (const key of draftParameters.keys()) if (key.startsWith(activityPrefix) && oldIds.some((id) => key.endsWith(`::${id}`))) draftParameters.delete(key);
    }
    await loadCatalog();
    if (accountVersion !== accountGeneration || plan?.plan_id !== oldPlan.plan_id) return;
    if (!complete) { statusText("最新资格未能完整载入，未恢复商品选择。请重新刷新后再试。", "error"); return; }
    const activity = activities.find((candidate) => String(candidate.id ?? "") === String(oldPlan.promotion_id ?? "") && candidate.type === oldPlan.promotion_type && candidate.products.some((item) => {
      const current = (item.activities || []).find((entry) => keyId(entry) === candidate.key) || {};
      return !item.error && !current.error && item.activities_complete !== false && actionList({ ...current, ...candidate, actions: current.actions || candidate.actions || [] }).includes(oldPlan.action);
    }));
    if (!activity) { statusText(`最新目录中找不到匹配活动；未恢复的商品：${oldIds.join("、")}`, "error"); return; }
    setView("available");
    const matched = [], missing = [];
    for (const id of oldIds) {
      const item = activity.products.find((candidate) => candidate.item_id === id);
      const current = item && ((item.activities || []).find((candidate) => keyId(candidate) === activity.key) || {});
      if (item && !item.error && !current.error && item.activities_complete !== false && actionList({ ...current, ...activity, actions: current.actions || activity.actions || [] }).includes(oldPlan.action)) matched.push(id);
      else missing.push(id);
    }
    selectedItems = new Set(matched);
    itemBody.replaceChildren();
    selectedActivity = activity; selectedAction = oldPlan.action; plan = null;
    if (oldPlan.promotion_type === "PRICE_DISCOUNT") {
      for (const row of rows) {
        if (!matched.includes(row.item_id)) continue;
        const item = activity.products.find((candidate) => candidate.item_id === row.item_id);
        const current = (item?.activities || []).find((entry) => keyId(entry) === activity.key) || {};
        const defaults = datesForActivity(current);
        const parameters = recoverPriceDiscountDraft(row.parameters, defaults, dateDefaults.min_start_date, dateDefaults.max_duration_days);
        draftParameters.set(`${activity.key}::${row.item_id}`, parameters);
      }
    }
    selectActivity(activity); selectedAction = oldPlan.action; $(`[data-action-select]`).value = oldPlan.action;
    plan = oldPlan; renderPlan();
    planPanel.hidden = true;
    recoveryMissing = missing;
    $(`[data-recovery-note]`).textContent = missing.length ? `未能恢复以下商品：${missing.join("、")}。若最新活动中仍不可选，须确认本次预览仅包含其余已恢复商品。` : "";
    $(`[data-recovery-ack-wrap]`).hidden = missing.length === 0;
    $(`[data-recovery-ack]`).checked = false;
    const omitted = missing.length ? `；无法匹配或当前不可选：${missing.join("、")}` : "";
    statusText(`${oldPlan.promotion_type === "PRICE_DISCOUNT" ? "已保留上次活动价格，并补齐或修正无效日期。" : ""}已按最新资格恢复 ${matched.length}/${oldIds.length} 项。请重新核对后手动点击“预览所选”。${omitted}`, missing.length ? "warning" : "info");
  }

  function renderHistory(rows) {
    const body = $("[data-history]"); body.replaceChildren();
    if (!rows.length) { const tr = body.insertRow(); const td = tr.insertCell(); td.colSpan = 7; td.className = "empty-row"; td.textContent = "暂无活动操作记录。"; return; }
    for (const row of rows) {
      const tr = body.insertRow(); tr.insertCell().textContent = text(row.plan_id); tr.insertCell().textContent = `${typeLabel(row.promotion_type)} · ${text(row.promotion_id)}`;
      tr.insertCell().textContent = ({join: "报名", modify: "修改", exit: "退出"})[row.action] || text(row.action); tr.insertCell().textContent = stateLabel(row.state); tr.insertCell().textContent = text(row.row_count);
      tr.insertCell().textContent = localDateTime(row.created_at); const cell = tr.insertCell();
      const button = el("button", "恢复查看", "button button-secondary"); button.type = "button"; button.addEventListener("click", () => loadPlan(row.plan_id)); cell.append(button);
    }
  }

  async function loadHistory() {
    if (!account) return;
    const generation = ++historyGeneration;
    const accountVersion = accountGeneration;
    try {
      const rows = await api(`/api/promotions/history?account_key=${encodeURIComponent(account.account_key || account.key)}`);
      if (generation === historyGeneration && accountVersion === accountGeneration) renderHistory(rows);
    } catch (error) { if (generation === historyGeneration && accountVersion === accountGeneration) statusText(`无法载入操作记录：${error.message}`, "error"); }
  }

  async function runSerial() {
    if (!plan || executing) return;
    const executingPlanId = plan.plan_id;
    const accountVersion = accountGeneration;
    executing = true; $("[data-run-next]").disabled = true;
    try {
      // Each request advances at most one READY row. UNKNOWN rows reconcile independently.
      while (true) {
        if (accountVersion !== accountGeneration || plan?.plan_id !== executingPlanId) return;
        const ready = (plan.rows || []).filter((row) => row.state === "READY");
        if (!ready.length || (plan.rows || []).some((row) => row.state === "SENDING")) break;
        const beforeStates = JSON.stringify((plan.rows || []).map((row) => [row.row_id, row.state]));
        const result = await post(`/api/promotions/plans/${encodeURIComponent(plan.plan_id)}/execute`, {});
        if (accountVersion !== accountGeneration || plan?.plan_id !== executingPlanId) return;
        plan = result;
        renderPlan();
        const afterStates = JSON.stringify((plan.rows || []).map((row) => [row.row_id, row.state]));
        if (beforeStates === afterStates) break;
      }
      if (accountVersion !== accountGeneration) return;
      const hasUnknown = (plan.rows || []).some((row) => row.state === "UNKNOWN");
      statusText(hasUnknown ? "其他可执行项已处理；待核对项不会自动重发，请点击只读核对。" : plan.state === "SUCCEEDED" ? "所选商品均已生效，已完成平台回读核验。" : "本轮处理已结束，请查看各商品结果及下一步提示。", "info");
    } catch (error) { statusText(`逐项执行已暂停：${error.message}`, "error"); }
    finally { executing = false; $("[data-run-next]").disabled = false; }
  }

  let confirmationTarget = null;

  async function confirmPlan() {
    if (!plan || !account?.can_execute) return;
    const accountVersion = accountGeneration;
    const rows = (plan.rows || []).filter((row) => ["READY", "BLOCKED"].includes(row.state));
    $("[data-confirm-copy]").textContent = `即将确认 ${rows.filter((row) => row.state === "READY").length} 项可执行商品；阻断项不会提交。${plan.promotion_type === "PRICE_DISCOUNT" ? "日期按智利时间计算且含首尾，须不超过 14 天。" : ""}每次只处理一项；UNKNOWN 项会保留待只读对账，其它可执行项继续串行处理。`;
    const body = $("[data-confirm-rows]"); body.replaceChildren();
    for (const row of rows) {
      const tr = body.insertRow(); tr.insertCell().append(productCell(row)); tr.insertCell().textContent = `${clp(row.original_price)} / ${clp(row.current_price)}`;
      const dates = row.parameters?.start_date && row.parameters?.finish_date ? ` · 智利时间 ${row.parameters.start_date} 至 ${row.parameters.finish_date}（含首尾）` : "";
      tr.insertCell().textContent = `${clp(row.proposed_price)}${row.proposed_top_price ? ` / Meli+ ${clp(row.proposed_top_price)}` : ""}${dates}`;
      tr.insertCell().textContent = stockText(row.parameters?.stock); tr.insertCell().textContent = (row.promotion?.meli_percentage != null ? `平台 ${row.promotion.meli_percentage}% / 卖家 ${text(row.promotion.seller_percentage)}%` : "—"); tr.insertCell().textContent = `${stateLabels[row.state] || row.state}${row.reason ? ` · ${row.reason}` : ""}`;
    }
    if (accountVersion !== accountGeneration) return;
    confirmationTarget = {plan_id: plan.plan_id, version: plan.version, accountVersion};
    confirmDialog.showModal();
  }

  async function confirmAndExecute() {
    if (!plan || !confirmationTarget || plan.plan_id !== confirmationTarget.plan_id || plan.version !== confirmationTarget.version || accountGeneration !== confirmationTarget.accountVersion) { confirmDialog.close(); statusText("计划已变化，请重新打开确认页。", "error"); return; }
    const confirmedPlanId = confirmationTarget.plan_id;
    const accountVersion = accountGeneration;
    $("[data-dialog-confirm]").disabled = true;
    try {
      const result = await post(`/api/promotions/plans/${encodeURIComponent(plan.plan_id)}/confirm`, { expected_version: plan.version, idempotency_key: createSubmissionKey(), confirm: true });
      if (accountVersion !== accountGeneration || plan?.plan_id !== confirmedPlanId) return;
      plan = result;
      confirmDialog.close(); renderPlan(); await runSerial();
    } catch (error) { if (accountVersion === accountGeneration) statusText(`确认未完成：${error.message}`, "error"); }
    finally { $("[data-dialog-confirm]").disabled = false; }
  }

  async function reconcile() {
    if (!plan) return;
    const reconciledPlanId = plan.plan_id;
    const accountVersion = accountGeneration;
    $("[data-reconcile]").disabled = true;
    try { const result = await post(`/api/promotions/plans/${encodeURIComponent(plan.plan_id)}/reconcile`, {}); if (accountVersion !== accountGeneration || plan?.plan_id !== reconciledPlanId) return; plan = result; renderPlan(); statusText("只读对账完成；UNKNOWN 项没有重发。", "info"); }
    catch (error) { if (accountVersion === accountGeneration) statusText(`对账未完成：${error.message}`, "error"); }
    finally { $("[data-reconcile]").disabled = false; }
  }

  function cursorOf(result) { return result.next_cursor ?? null; }

  async function loadCostEstimates(generation, accountKey) {
    costEstimates.clear();
    const itemIds = [...new Set(items.map((item) => String(item.item_id || "")).filter(Boolean))];
    for (let offset = 0; offset < itemIds.length; offset += 200) {
      if (generation !== loadGeneration || accountKey !== (account?.account_key || account?.key)) return;
      const chunk = itemIds.slice(offset, offset + 200);
      try {
        const snapshots = await costingRequest(`/api/costing/accounts/${encodeURIComponent(accountKey)}/listing-estimates`, { method: "POST", body: { item_ids: chunk } });
        for (const snapshot of Array.isArray(snapshots) ? snapshots : []) {
          const itemId = String(snapshot?.subject?.item_id || ""); if (!itemId) continue;
          const existing = costEstimates.get(itemId) || []; existing.push(snapshot); costEstimates.set(itemId, existing);
        }
      } catch { /* Cost estimates are supplementary; promotion browsing remains available. */ }
    }
    if (generation === loadGeneration && accountKey === (account?.account_key || account?.key)) renderActivities();
  }

  async function loadCatalog() {
    if (!account) return;
    if (loadController) loadController.abort();
    loadController = new AbortController(); const controller = loadController; const generation = ++loadGeneration;
    const accountKey = account.account_key || account.key;
    items = []; complete = false; selectedItems.clear(); selectedActivity = null; selectedAction = ""; editor.hidden = true;
    $("[data-activity-filter]").disabled = true; $("[data-select-visible]").disabled = true; $("[data-select-items]").disabled = true;
    $("[data-cancel-load]").hidden = false; progressWrap.hidden = false; progressBar.removeAttribute("value");
    loadArea.inert = true; loadArea.setAttribute("aria-busy", "true");
    loadOverlayProgress.textContent = "正在准备商品目录…";
    const seenItemIds = new Set(); let cursor = null; let page = 0; let total = null; let finalPageComplete = false; let hasPageError = false; let queriedAt = null;
    try {
      do {
        const params = new URLSearchParams({ account_key: accountKey, limit: "50" }); if (cursor) params.set("cursor", cursor);
        const response = await fetch(`/api/promotions/catalog?${params}`, { credentials: "same-origin", signal: controller.signal });
        const envelope = await response.json().catch(() => ({}));
        if (generation !== loadGeneration || accountKey !== (account?.account_key || account?.key)) return;
        if (!response.ok) throw new Error(envelope?.error?.message || envelope?.detail || `分页请求失败 (${response.status})`);
        const data = envelope.data || {}; const batch = Array.isArray(data.items) ? data.items : [];
        let added = 0;
        for (const item of batch) {
          if (!item || !item.item_id || seenItemIds.has(item.item_id)) continue;
          seenItemIds.add(item.item_id); items.push(item); added += 1;
          if (item.error || item.activities_complete === false || (Array.isArray(item.activities) && item.activities.some((activity) => activity.error))) hasPageError = true;
        }
        if (Array.isArray(data.errors) && data.errors.length) hasPageError = true;
        page += 1; queriedAt = data.queried_at || queriedAt; dateDefaults = promotionDateDefaults(data.date_defaults, queriedAt); total = Number.isFinite(Number(data.total)) ? Number(data.total) : total;
        const next = cursorOf(data); finalPageComplete = Boolean(data.complete);
        const loaded = total === null ? items.length : Math.min(items.length, total);
        progressLabel.textContent = `${loaded}${total === null ? "" : ` / ${total}`} 个商品 · 第 ${page} 页 · ${next ? "逐页载入中" : finalPageComplete && !hasPageError ? "扫描完成" : "扫描结束，结果不完整"}`;
        loadOverlayProgress.textContent = progressLabel.textContent;
        if (total && total > 0) progressBar.value = Math.floor(Math.min(100, items.length / total * 100));
        aggregateActivities();
        if (!next) break;
        if (added === 0) throw new Error("本页没有新增商品，已停止继续请求；已保留载入结果。");
        if (page >= 2000) throw new Error("已达到安全分页上限，保留当前部分结果。");
        cursor = next;
      } while (!controller.signal.aborted && generation === loadGeneration);
      complete = catalogIsComplete(finalPageComplete, hasPageError) && !controller.signal.aborted;
      if (generation !== loadGeneration) return;
      $("[data-activity-filter]").disabled = !complete; $("[data-select-visible]").disabled = !complete;
      progressLabel.textContent = `${items.length}${total === null ? "" : ` / ${total}`} 个商品 · ${complete ? "完整扫描" : "部分结果"}${queriedAt ? ` · 查询于 ${localDateTime(queriedAt)}` : ""}`;
      loadOverlayProgress.textContent = progressLabel.textContent;
      progressBar.value = complete ? 100 : progressBar.value;
      statusText(complete ? `扫描完成，共 ${items.length} 个商品。` : `仅载入 ${items.length} 个商品；全部筛选与全选已禁用。`, complete ? "success" : "warning");
      await loadCostEstimates(generation, accountKey);
    } catch (error) {
      if (generation !== loadGeneration) return;
      if (error.name === "AbortError") statusText(`已取消加载，保留 ${items.length} 个已载入商品；“全部”选择仍不可用。`, "warning");
      else statusText(`活动加载中断，已保留 ${items.length} 个商品：${error.message}`, "error");
      loadOverlayProgress.textContent = `加载中断 · 已载入 ${items.length} 个商品`;
      complete = false; $("[data-activity-filter]").disabled = true; $("[data-select-visible]").disabled = true;
      aggregateActivities();
    } finally {
      if (generation === loadGeneration) { $("[data-cancel-load]").hidden = true; progressWrap.hidden = false; loadController = null; loadArea.inert = false; loadArea.removeAttribute("aria-busy"); renderActivities(); }
    }
  }

  async function loadAccounts() {
    loadArea.inert = true; loadArea.setAttribute("aria-busy", "true");
    loadOverlayProgress.textContent = "正在载入账号…";
    try {
      accounts = await api("/api/promotions/accounts"); accountSelect.replaceChildren();
      accountSelect.append(new Option("选择渠道账号", ""));
      for (const entry of accounts) accountSelect.append(new Option(text(entry.label, entry.account_key), entry.account_key || entry.key));
      accountSelect.disabled = accounts.length === 0;
      statusText(accounts.length ? "请选择账号并刷新活动。" : "当前身份没有可访问的活动账号。", accounts.length ? "info" : "warning");
      const params = new URLSearchParams(window.location.search); const savedPlan = params.get("plan");
      if (savedPlan) { await loadPlan(savedPlan); if (account) await loadCatalog(); }
      else if (accounts.length === 1) { accountSelect.value = accounts[0].account_key || accounts[0].key; account = accounts[0]; await loadCatalog(); }
      if (!loadController) { loadArea.inert = false; loadArea.removeAttribute("aria-busy"); }
    } catch (error) { accountSelect.disabled = true; statusText(`账号加载失败：${error.message}`, "error"); loadArea.inert = false; loadArea.removeAttribute("aria-busy"); }
  }

  accountSelect.addEventListener("change", () => {
    accountGeneration += 1; historyGeneration += 1;
    if (loadController) loadController.abort();
    loadGeneration += 1; planGeneration += 1; plan = null; planPanel.hidden = true; clearPlanUrl();
    if (confirmDialog.open) confirmDialog.close();
    selectedItems.clear(); selectedActivity = null; selectedAction = ""; editor.hidden = true;
    draftParameters.clear();
    account = accounts.find((entry) => (entry.account_key || entry.key) === accountSelect.value) || null;
    if (account) loadCatalog();
    else { loadArea.inert = false; loadArea.removeAttribute("aria-busy"); }
  });
  $("[data-refresh]").addEventListener("click", loadCatalog);
  $("[data-cancel-load]").addEventListener("click", () => { if (loadController) loadController.abort(); });
  $("[data-activity-filter]").addEventListener("change", renderActivities);
  $("[data-select-visible]").addEventListener("click", () => {
    if (!complete || !selectedActivity) return;
    for (const item of selectedActivity.products) {
      const matching = (item.activities || []).find((candidate) => keyId(candidate) === selectedActivity.key) || {};
      if (!item.error && !matching.error && item.activities_complete !== false && actionList(matching).includes(selectedAction)) selectedItems.add(item.item_id);
    }
    renderSelectedItems();
  });
  $$('[data-view]').forEach((button) => button.addEventListener("click", () => setView(button.dataset.view)));
  $("[data-select-items]").addEventListener("change", (event) => { if (!complete) { event.target.checked = false; return; } discardUnconfirmedPlan(); for (const item of selectedActivity.products) { const matching = (item.activities || []).find((candidate) => keyId(candidate) === selectedActivity.key) || {}; if (!event.target.checked) selectedItems.delete(item.item_id); else if (actionList(matching).includes(selectedAction) && !item.error && !matching.error && item.activities_complete !== false) selectedItems.add(item.item_id); } renderSelectedItems(); });
  $("[data-bulk-mode]").addEventListener("change", () => { discardUnconfirmedPlan(); const mode = $("[data-bulk-mode]").value; $("[data-bulk-value-wrap]").hidden = !["percent", "amount"].includes(mode); $("[data-bulk-value]").setAttribute("aria-label", mode === "percent" ? "原价折扣比例" : "原价减免金额"); });
  $("[data-bulk-value]").addEventListener("input", discardUnconfirmedPlan);
  $("[data-apply-bulk]").addEventListener("click", () => { discardUnconfirmedPlan(); applyBulkRule(); saveDraftValues(); clearValidation(); });

  $("[data-apply-bulk-stock]").addEventListener("click", () => { discardUnconfirmedPlan(); applyBulkStock(); });
  $("[data-reset-discount-dates]").addEventListener("click", () => {
    if (selectedActivity?.type !== "PRICE_DISCOUNT") return;
    for (const row of getAllRows()) {
      if (!selectedItems.has(row.dataset.itemId)) continue;
      const item = selectedActivity.products.find((candidate) => candidate.item_id === row.dataset.itemId);
      const current = (item?.activities || []).find((entry) => keyId(entry) === selectedActivity.key) || {};
      const dates = datesForActivity(current);
      const start = row.querySelector('[data-parameter="start_date"]'); const finish = row.querySelector('[data-parameter="finish_date"]');
      if (start) start.value = dates.start; if (finish) finish.value = dates.finish;
      const draft = draftParameters.get(draftKey(row.dataset.itemId)) || {};
      draft.start_date = dates.start; draft.finish_date = dates.finish; draft.finish_date_touched = false;
      draftParameters.set(draftKey(row.dataset.itemId), draft);
    }
    clearValidation(); discardUnconfirmedPlan(); statusText("已将所选商品日期恢复为智利时间默认范围。", "info");
  });
  editor.addEventListener("input", (event) => { if (event.target.matches("[data-parameter]")) { saveDraftValues(); clearValidation(); discardUnconfirmedPlan(); } });
  editor.addEventListener("change", (event) => {
    if (event.target.matches('[data-parameter="start_date"]')) {
      const row = event.target.closest("tr"); const draft = draftParameters.get(draftKey(row.dataset.itemId)) || {};
      if (draft.finish_date_touched !== true) {
        const finish = row.querySelector('[data-parameter="finish_date"]');
        if (finish && validDateToken(event.target.value)) finish.value = addCalendarDays(event.target.value, dateDefaults.max_duration_days - 1);
      }
    } else if (event.target.matches('[data-parameter="finish_date"]')) {
      const row = event.target.closest("tr"); const draft = draftParameters.get(draftKey(row.dataset.itemId)) || {};
      draft.finish_date_touched = true; draftParameters.set(draftKey(row.dataset.itemId), draft);
    }
    if (event.target.matches("[data-parameter], [data-top-mode]")) { saveDraftValues(); discardUnconfirmedPlan(); }
  });
  itemBody.addEventListener("change", onSelectedChange);
  $("[data-action-select]").addEventListener("change", (event) => { saveDraftValues(); discardUnconfirmedPlan(); selectedAction = event.target.value; $("[data-bulk-price-controls]").hidden = ["SMART", "VOLUME"].includes(selectedActivity.type) || selectedAction === "exit"; $("[data-bulk-stock-controls]").hidden = selectedActivity.type !== "LIGHTNING" || selectedAction === "exit"; $("[data-reset-discount-dates]").hidden = selectedActivity.type !== "PRICE_DISCOUNT" || selectedAction === "exit"; $("[data-date-guidance]").hidden = selectedActivity.type !== "PRICE_DISCOUNT" || selectedAction === "exit"; renderSelectedItems(); });
  $("[data-preview]").addEventListener("click", preview);
  $("[data-clear-selection]").addEventListener("click", () => { selectedItems.clear(); renderSelectedItems(); });
  $("[data-confirm]").addEventListener("click", confirmPlan);
  $("[data-dialog-cancel]").addEventListener("click", () => confirmDialog.close());
  $("[data-dialog-confirm]").addEventListener("click", confirmAndExecute);
  $("[data-run-next]").addEventListener("click", runSerial);
  $("[data-reconcile]").addEventListener("click", reconcile);
  $("[data-repair-preview]").addEventListener("click", repairBlockedPreview);

  loadAccounts();
}
