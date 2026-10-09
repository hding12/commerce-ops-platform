function makeIdempotencyKey() {
  const cryptoApi = globalThis.crypto;
  if (typeof cryptoApi?.randomUUID === "function") return `sales-label-${cryptoApi.randomUUID()}`;
  if (typeof cryptoApi?.getRandomValues !== "function") throw new Error("当前浏览器无法安全生成请求编号，请刷新页面或更换浏览器。");
  const bytes = cryptoApi.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map((value) => value.toString(16).padStart(2, "0")).join("");
  return `sales-label-${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function scheduleObjectUrlRelease(objectUrl) {
  globalThis.setTimeout(() => globalThis.URL.revokeObjectURL(objectUrl), 1000);
}

function salesContentsStatus(check, now = Date.now()) {
  if (check?.status === "complete") {
    const checkedAt = Date.parse(check.checked_at);
    if (!Number.isFinite(checkedAt) || checkedAt > now || now - checkedAt > 15 * 60 * 1000) return "stale";
  }
  return ["complete", "mismatch", "unavailable", "unverified", "stale"].includes(check?.status)
    ? check.status : "unverified";
}

function salesUnitCount(items) {
  return (Array.isArray(items) ? items : []).reduce((sum, item) => sum + (Number.isFinite(Number(item?.quantity)) ? Number(item.quantity) : 0), 0);
}

function salesDistinctSpecCount(items) {
  const rows = Array.isArray(items) ? items : [];
  const keys = rows.map((item) => {
    if (item?.variation_id) return `variation:${item.item_id || ""}:${item.variation_id}`;
    if (item?.item_id) return `item:${item.item_id}`;
    if (item?.seller_sku) return `sku:${item.seller_sku}`;
    return null;
  });
  return keys.some((key) => !key) ? null : new Set(keys).size;
}

function salesVariantText(item) {
  const raw = item?.variation_attributes || item?.attributes || item?.variation_attribute_values || [];
  if (Array.isArray(raw)) {
    return raw.map((entry) => {
      if (typeof entry === "string") return entry;
      const name = entry?.name || entry?.attribute_name || entry?.id;
      const value = entry?.value_name || entry?.value || entry?.value_label;
      return name && value ? `${name}：${value}` : value || name || "";
    }).filter(Boolean).join(" · ");
  }
  if (raw && typeof raw === "object") return Object.entries(raw).map(([name, value]) => `${name}：${value}`).join(" · ");
  return "";
}

function salesMergeRows(previous, incoming, idField) {
  const rows = new Map();
  let unknown = 0;
  for (const row of [...previous, ...incoming]) {
    const id = row?.[idField];
    const key = id ? JSON.stringify([row.account_key || "", String(id)]) : `unknown:${unknown++}`;
    const prior = rows.get(key);
    const priorTime = Date.parse(prior?.date_last_updated || prior?.last_updated || "");
    const nextTime = Date.parse(row?.date_last_updated || row?.last_updated || "");
    if (!prior || !Number.isFinite(priorTime) || !Number.isFinite(nextTime) || nextTime >= priorTime) rows.set(key, row);
  }
  return [...rows.values()];
}

const root = globalThis.document?.querySelector("[data-sales-root]");

if (root) {
  const selectors = {
    form: root.querySelector("[data-filters]"),
    account: root.querySelector("[data-account]"),
    dateFrom: root.querySelector("[data-date-from]"),
    dateTo: root.querySelector("[data-date-to]"),
    sync: root.querySelector("[data-sync]"),
    syncTitle: root.querySelector("[data-sync-title]"),
    syncDetail: root.querySelector("[data-sync-detail]"),
    retry: root.querySelector("[data-retry]"),
    shipments: root.querySelector("[data-shipments]"),
    orders: root.querySelector("[data-orders]"),
    pendingPanel: root.querySelector('[data-panel="pending"]'),
    allPanel: root.querySelector('[data-panel="all"]'),
    pendingSummary: root.querySelector("[data-pending-summary]"),
    allSummary: root.querySelector("[data-all-summary]"),
    pendingMore: root.querySelector("[data-pending-more]"),
    allMore: root.querySelector("[data-all-more]"),
    labelButton: root.querySelector("[data-print-labels]"),
    labelCount: root.querySelector("[data-label-count]"),
    pickingButton: root.querySelector("[data-print-picking]"),
    pickingCount: root.querySelector("[data-picking-count]"),
    picking: root.querySelector("[data-picking]"),
    shipmentTable: root.querySelector("[data-shipment-table]"),
    printRoot: root.querySelector("[data-print-root]"),
    printControls: root.querySelector("[data-print-controls]"),
    printPackages: root.querySelector("[data-print-packages]"),
    printNow: root.querySelector("[data-print-now]"),
    printReturn: root.querySelector("[data-print-return]"),
    imageDialog: root.querySelector("[data-image-dialog]"),
    imageTitle: root.querySelector("[data-image-title]"),
    imageLarge: root.querySelector("[data-image-large]"),
    imageClose: root.querySelector("[data-image-close]"),
    printDialog: root.querySelector("[data-print-dialog]"),
    printMessage: root.querySelector("[data-print-message]"),
    printConfirm: root.querySelector("[data-print-confirm]"),
    printCancel: root.querySelector("[data-print-cancel]"),
    dialog: root.querySelector("[data-label-dialog]"),
    dialogMessage: root.querySelector("[data-label-message]"),
    dialogConfirm: root.querySelector("[data-label-confirm]"),
    dialogCancel: root.querySelector("[data-label-cancel]"),
  };
  // Keep print output outside app layout containers so printing selected cards cannot preserve the page's long screen layout.
  document.body.append(selectors.printRoot);

  const BUCKETS = ["awaiting_shipment", "in_transit", "due_soon", "overdue", "attention", "completed", "unknown"];
  const BUCKET_LABELS = {
    awaiting_shipment: "待发货", in_transit: "运输中", due_soon: "即将超时", overdue: "已逾期",
    attention: "需处理", completed: "已完成", unknown: "未知状态", all: "全部",
  };
  const STATUS_LABELS = {
    paid: "已付款", confirmed: "已确认", payment_in_process: "付款处理中", partially_refunded: "部分退款",
    cancelled: "已取消", canceled: "已取消", ready_to_ship: "待发货", handling: "处理中",
    shipped: "已发出", in_transit: "运输中", out_for_delivery: "派送中", delivered: "已送达",
    not_delivered: "未送达", returned: "已退回", delayed: "运输延迟", unknown: "未知状态",
    ready_to_print: "待打印面单", printed: "面单已生成", picked_up: "承运商已揽收", authorized_by_carrier: "承运商已接收", in_hub: "已到分拨中心",
    dropped_off: "已投递至网点",
    drop_off: "门店投递", xd_drop_off: "投递后转运", cross_docking: "集运转运", self_service: "自助配送", fulfillment: "平台仓配", custom: "自定义物流", on_time: "时效正常",
    approved: "已批准", pending: "待处理", in_process: "处理中", rejected: "已拒绝", refunded: "已退款",
  };
  const state = {
    accounts: [], accountKey: "", activeTab: "pending", bucket: "awaiting_shipment", layout: "picking",
    dateRangeExplicit: false,
    pages: { pending: 1, all: 1 }, rows: { pending: [], all: [] }, totals: { pending: null, all: null },
    controllers: new Map(), expanded: new Set(), selectedShipments: new Set(), selectedPicking: new Set(), accountsController: null,
    lastLabelFocus: null, lastImageFocus: null, lastPrintFocus: null,
    labelRequestIds: [], labelRequestIsBatch: false,
  };

  const fields = () => Object.fromEntries(new FormData(selectors.form).entries());
  const accountName = (key = state.accountKey) => state.accounts.find((item) => item.channel_account_key === key)?.display_name || key;
  const isMachine = document.querySelector('meta[name="app-role"]')?.dataset.machine === "1";
  const text = (value, fallback = "—") => value === null || value === undefined || value === "" ? fallback : String(value);
  const statusLabel = (value) => STATUS_LABELS[String(value || "").toLowerCase()] || text(value);
  const dateInSantiago = (date) => {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "America/Santiago", year: "numeric", month: "2-digit", day: "2-digit",
    }).formatToParts(date);
    const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
    return `${values.year}-${values.month}-${values.day}`;
  };
  const validDate = (value) => /^\d{4}-\d{2}-\d{2}$/.test(value || "");
  const readUrl = () => new URL(window.location.href);
  const setDefaultsFromUrl = () => {
    const params = readUrl().searchParams;
    const tab = params.get("view");
    if (tab === "all" || tab === "pending") state.activeTab = tab;
    if (params.get("layout") === "table" || params.get("layout") === "picking") state.layout = params.get("layout");
    const unbounded = params.get("date_range") === "all";
    state.dateRangeExplicit = unbounded || params.has("date_from") || params.has("date_to");
    selectors.dateFrom.value = validDate(params.get("date_from")) ? params.get("date_from") : "";
    selectors.dateTo.value = validDate(params.get("date_to")) ? params.get("date_to") : "";
    for (const name of ["date_field", "statuses", "payment_status", "logistic_type", "search"]) {
      const el = selectors.form.elements.namedItem(name);
      if (el && params.has(name)) el.value = params.get(name) || "";
    }
    const bucket = params.get("bucket");
    if (BUCKETS.includes(bucket)) state.bucket = bucket;
    root.querySelectorAll("[data-bucket]").forEach((button) => {
      const active = button.dataset.bucket === state.bucket;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
  };
  const writeUrl = () => {
    const url = new URL(window.location.href);
    const values = fields();
    for (const key of ["account_key", "date_from", "date_to", "date_range", "date_field", "statuses", "payment_status", "logistic_type", "search", "view", "bucket", "layout"]) {
      url.searchParams.delete(key);
    }
    if (state.accountKey) url.searchParams.set("account_key", state.accountKey);
    if (state.activeTab === "all" || state.dateRangeExplicit) {
      if (selectors.dateFrom.value) url.searchParams.set("date_from", selectors.dateFrom.value);
      if (selectors.dateTo.value) url.searchParams.set("date_to", selectors.dateTo.value);
      if (state.activeTab === "all" && !selectors.dateFrom.value && !selectors.dateTo.value) url.searchParams.set("date_range", "all");
    }
    url.searchParams.set("date_field", values.date_field || "date_created");
    if (values.statuses) url.searchParams.set("statuses", values.statuses);
    if (state.activeTab === "all" && values.payment_status) url.searchParams.set("payment_status", values.payment_status);
    if (values.logistic_type) url.searchParams.set("logistic_type", values.logistic_type);
    if (values.search) url.searchParams.set("search", values.search.trim());
    url.searchParams.set("view", state.activeTab);
    if (state.activeTab === "pending") url.searchParams.set("bucket", state.bucket);
    url.searchParams.set("layout", state.layout);
    history.replaceState(null, "", url);
  };
  const apiUrl = (path, params = {}) => {
    const url = new URL(path, window.location.origin);
    for (const [key, value] of Object.entries(params)) {
      if (value !== null && value !== undefined && value !== "") url.searchParams.set(key, String(value));
    }
    return url.toString();
  };
  const abort = (key) => {
    state.controllers.get(key)?.abort();
    const controller = new AbortController();
    state.controllers.set(key, controller);
    return controller;
  };
  const errorMessage = (payload, fallback = "读取失败，请稍后重试。") => {
    const reason = payload?.error?.details?.reason;
    const messages = {
      account_grant_required: "当前账号尚未授权给你查看。",
      sales_sync_incomplete: "本地快照仍在同步，稍后可重试。",
      export_limit: "结果较多，请缩小日期范围或添加筛选后导出。",
      shipment_not_found: "有已选包裹已不在当前快照中，请刷新列表后重试。",
      label_not_ready: "包裹状态已变化，当前不能下载面单；刷新后查看最新状态。",
      write_disabled: "系统当前处于只读维护模式，暂不能下载运单。",
      web_only: "运单仅可从浏览器操作。",
      csrf_expired: "页面已停留较久，请刷新页面后重新选择包裹下载。",
      csrf_invalid: "页面校验已失效，请刷新页面后重试。",
    };
    return messages[reason] || fallback;
  };
  async function requestJson(url, options = {}) {
    const response = await fetch(url, { cache: "no-store", credentials: "same-origin", ...options });
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      const error = new Error(errorMessage(payload, response.status === 403 ? "没有权限查看此账号。" : `请求失败（${response.status}）。`));
      error.payload = payload;
      error.status = response.status;
      throw error;
    }
    return payload?.data;
  }
  function setSync(title, detail, tone = "loading", retry = false) {
    selectors.sync.dataset.state = tone;
    selectors.sync.setAttribute("aria-busy", tone === "loading" ? "true" : "false");
    selectors.syncTitle.textContent = title;
    selectors.syncDetail.textContent = detail;
    selectors.retry.hidden = !retry;
  }
  const fmtDate = (value, includeTime = true) => {
    if (!value) return "—";
    if (!includeTime && /^\d{4}-\d{2}-\d{2}$/.test(String(value))) return String(value);
    const parsed = new Date(value);
    if (Number.isNaN(parsed.valueOf())) return text(value);
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "America/Santiago", year: "numeric", month: "2-digit", day: "2-digit",
      ...(includeTime ? { hour: "2-digit", minute: "2-digit", hour12: false } : {}),
    }).format(parsed);
  };
  function renderCoverage(coverage) {
    if (!coverage || !coverage.last_success_at) {
      const failed = coverage?.status === "failed" || Boolean(coverage?.last_error_code);
      setSync(failed ? "订单更新未完成" : "等待首次同步", failed ? "目前没有可确认的完整更新时间，请联系管理员检查同步任务。" : "该账号尚未完成首次同步；空列表不能据此判断为没有订单。", failed ? "error" : "partial");
      return;
    }
    const succeededAt = new Date(coverage.last_success_at);
    const stale = !Number.isNaN(succeededAt.valueOf()) && Date.now() - succeededAt.valueOf() > 15 * 60 * 1000;
    const failed = coverage.status === "failed" || Boolean(coverage.last_error_code);
    const shipmentFailed = Boolean(coverage.shipment_last_error_code);
    const shipmentStale = coverage.shipment_refresh_at && Date.now() - new Date(coverage.shipment_refresh_at).valueOf() > 15 * 60 * 1000;
    const shipmentPartial = coverage.shipment_refresh_complete === false || shipmentFailed || shipmentStale;
    const stateName = failed || shipmentFailed ? "error" : stale || shipmentStale ? "stale" : coverage.status === "complete" && !shipmentPartial ? "fresh" : "partial";
    const range = coverage.coverage_start && coverage.coverage_end
      ? `增量查询范围 ${coverage.coverage_start} 至 ${fmtDate(coverage.coverage_end, false)}`
      : "覆盖范围正在由同步状态确认";
    const status = failed ? "订单更新有错误，保留上次成功数据" : stale ? "订单数据超过 15 分钟未更新" : coverage.status === "complete" ? "订单数据已更新" : "订单数据正在补齐";
    const shippingStatus = shipmentFailed ? "物流更新有错误" : shipmentStale ? "物流数据超过 15 分钟未更新" : coverage.shipment_refresh_complete === false ? "物流数据正在补齐" : coverage.shipment_refresh_at ? `物流更新 ${fmtDate(coverage.shipment_refresh_at)}` : "物流更新时间待同步";
    const counts = coverage.archive_counts;
    const local = Number.isInteger(coverage.unique_order_count) ? `本地已保存 ${coverage.unique_order_count} 单` : "";
    const completeness = counts ? `详情齐全 ${counts.complete} · 待补齐 ${counts.pending} · 待核对 ${counts.conflict}` : "";
    const history = coverage.history_task_progress;
    const historyText = history ? `历史补查 ${history.date_from} 至 ${history.date_to}：${({complete: "搜索完成，详情仍单独核验", running: "进行中", pending: "待执行", failed: "失败，等待恢复"})[history.status] || "待核对"}` : "历史补查尚未启动";
    const archivePartial = counts && (counts.pending > 0 || counts.conflict > 0);
    setSync(`${status} · 最近成功 ${fmtDate(coverage.last_success_at)}`, [local, completeness, historyText, range, shippingStatus, "智利圣地亚哥时间。"].filter(Boolean).join(" · "), archivePartial && stateName === "fresh" ? "partial" : stateName);
  }
  const cell = (row, value, className = "") => {
    const td = document.createElement("td");
    if (className) td.className = className;
    td.textContent = text(value);
    row.append(td);
    return td;
  };
  function badge(value, type = "neutral") {
    const span = document.createElement("span");
    span.className = "sales-status";
    span.dataset.tone = type;
    span.textContent = statusLabel(value);
    span.title = text(value);
    return span;
  }
  function statusTone(value) {
    const normalized = String(value || "").toLowerCase();
    if (["delivered", "approved", "paid", "confirmed"].includes(normalized)) return "good";
    if (["cancelled", "canceled", "rejected", "not_delivered", "returned", "delayed"].includes(normalized)) return "bad";
    if (["ready_to_ship", "handling", "pending", "in_process", "shipped", "in_transit", "out_for_delivery"].includes(normalized)) return "warning";
    return "neutral";
  }
  function labelDownloadReason(shipment) {
    const status = String(shipment?.status || "").toLowerCase();
    const substatus = String(shipment?.substatus || "").toLowerCase();
    const logistics = String(shipment?.logistic_type || "").toLowerCase();
    const supportedLogistics = new Set(["drop_off", "xd_drop_off", "cross_docking", "self_service"]);
    if (substatus === "dropped_off") return "已投递至网点，无法下载面单";
    if (status !== "ready_to_ship") return `${statusLabel(status)}，当前不能下载面单`;
    if (!["ready_to_print", "printed"].includes(substatus)) return "面单尚未准备好";
    if (String(shipment?.mode || "").toLowerCase() !== "me2" || !supportedLogistics.has(logistics) || logistics === "fulfillment") return "物流方式不支持下载面单";
    return "";
  }
  function addBadgeCell(row, value) {
    const td = document.createElement("td");
    td.append(badge(value, statusTone(value)));
    row.append(td);
    return td;
  }
  function previewItem(items) {
    const item = Array.isArray(items) && items.length ? items[0] : null;
    const td = document.createElement("td");
    td.className = "sales-product-cell";
    const lead = document.createElement("div");
    lead.className = "sales-product-lead";
    const image = document.createElement("span");
    image.className = "sales-product-image";
    image.setAttribute("aria-label", "商品图片不可用");
    const source = item?.picture_url;
    if (typeof source === "string") {
      try {
        const url = new URL(source, window.location.origin);
        if (url.protocol === "https:") {
          const img = document.createElement("img");
          img.src = url.href;
          img.alt = "";
          img.loading = "lazy";
          img.referrerPolicy = "no-referrer";
          img.addEventListener("error", () => { img.remove(); image.textContent = "无可用图片"; }, { once: true });
          image.append(img);
        }
      } catch { /* Show the explicit unavailable state below. */ }
    }
    if (!image.firstElementChild) image.textContent = "无可用图片";
    const copy = document.createElement("span");
    copy.className = "sales-product-copy";
    const title = document.createElement("strong");
    title.textContent = text(item?.title, "商品名称待同步");
    const sku = document.createElement("span");
    sku.textContent = item?.seller_sku ? `SKU ${item.seller_sku}` : item?.item_id ? `商品 ${item.item_id}` : "商品识别信息待同步";
    copy.append(title, sku);
    lead.append(image, copy);
    td.append(lead);
    if ((items?.length || 0) > 1) {
      const more = document.createElement("span");
      more.className = "sales-subline";
      more.textContent = `另有 ${items.length - 1} 件商品行`;
      td.append(more);
    }
    return td;
  }
  const itemSummary = salesUnitCount;
  function emptyRow(tbody, columnCount, title, detail) {
    const row = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = columnCount;
    td.className = "sales-empty";
    const strong = document.createElement("strong");
    strong.textContent = title;
    const p = document.createElement("p");
    p.textContent = detail;
    td.append(strong, p);
    row.append(td);
    tbody.replaceChildren(row);
  }
  function safePictureUrl(value) {
    if (typeof value !== "string" || !value.trim()) return "";
    try {
      const url = new URL(value, window.location.origin);
      return url.protocol === "https:" ? url.href : "";
    } catch { return ""; }
  }
  function imageButton(item, { large = false } = {}) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = large ? "sales-item-image-button sales-item-image-large" : "sales-item-image-button";
    const title = text(item?.title, "商品名称待同步");
    const imgUrl = safePictureUrl(item?.picture_url);
    const placeholder = document.createElement("span");
    placeholder.className = "sales-image-placeholder";
    placeholder.textContent = imgUrl ? "图片载入中" : "无可用图片";
    placeholder.setAttribute("aria-hidden", "true");
    button.append(placeholder);
    if (imgUrl) {
      const image = document.createElement("img");
      image.src = imgUrl;
      image.alt = `${title}商品图片`;
      image.loading = large ? "eager" : "lazy";
      image.referrerPolicy = "no-referrer";
      image.addEventListener("load", () => { placeholder.hidden = true; }, { once: true });
      image.addEventListener("error", () => {
        placeholder.hidden = false;
        placeholder.textContent = "图片加载失败";
        button.dataset.imageFailed = "true";
      }, { once: true });
      button.append(image);
      button.dataset.pictureUrl = imgUrl;
      button.dataset.imageTitle = title;
      button.setAttribute("aria-label", `查看${title}图片`);
    } else {
      button.disabled = true;
      button.setAttribute("aria-label", `${title}：无可用图片`);
    }
    return button;
  }
  function renderItems(items, parent) {
    const wrap = document.createElement("div");
    wrap.className = "sales-items";
    if (!items?.length) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "当前快照没有商品行明细。";
      wrap.append(empty);
    }
    for (const item of items || []) {
      const line = document.createElement("div");
      line.className = "sales-item-line sales-item-line-full";
      line.append(imageButton(item));
      const name = document.createElement("strong");
      name.className = "sales-item-name";
      name.textContent = text(item.title, item.item_id ? `商品 ${item.item_id}` : "商品名称待同步");
      const sku = document.createElement("span");
      sku.className = "sales-item-sku";
      sku.textContent = item.seller_sku ? `SKU ${item.seller_sku}` : item.item_id ? `商品 ${item.item_id}` : "SKU 待同步";
      const variant = document.createElement("span");
      variant.className = "sales-item-variant";
      variant.textContent = salesVariantText(item) || (item.variation_id ? `规格 ${item.variation_id}` : "规格信息待同步");
      const quantity = document.createElement("span");
      quantity.className = "sales-item-quantity";
      quantity.textContent = `数量 ${text(item.quantity, "—")}`;
      const price = document.createElement("span");
      price.className = "sales-item-price";
      price.textContent = item.unit_price === null || item.unit_price === undefined ? "单价待同步" : `${text(item.currency_id)} ${item.unit_price}`;
      line.append(name, variant, sku, quantity, price);
      wrap.append(line);
    }
    parent.append(wrap);
  }
  const CONTENT_CHECK_LABELS = {
    complete: "平台与本地商品数量一致",
    mismatch: "商品清单有差异",
    unavailable: "暂时无法核对平台清单",
    unverified: "尚未核对平台清单",
    stale: "核对结果已过期",
  };
  const CONTENT_ISSUE_LABELS = {
    account_mismatch: "包裹账号不一致",
    item_missing: "平台清单缺少本地商品行",
    item_extra: "平台清单有额外商品行",
    quantity_mismatch: "商品数量不一致",
    variation_mismatch: "商品规格不一致",
    invalid_quantity: "商品数量无法核对",
    invalid_line: "存在无法识别的商品行",
    stale_manifest: "平台清单已过期",
  };
  function contentsIssueSummary(issues) {
    const labels = [...new Set((Array.isArray(issues) ? issues : []).map((code) => CONTENT_ISSUE_LABELS[code]).filter(Boolean))];
    return labels.length ? labels.join("；") : "请对照平台包裹清单复核商品和数量";
  }
  function contentsCheck(shipment) {
    const check = shipment?.contents_check;
    const status = salesContentsStatus(check);
    return { ...check, status, label: CONTENT_CHECK_LABELS[status] };
  }
  function updatePickingButton() {
    const count = state.selectedPicking.size;
    selectors.pickingCount.textContent = String(count);
    selectors.pickingButton.disabled = count === 0;
  }
  function clearPickingSelection() {
    state.selectedPicking.clear();
    selectors.picking.querySelectorAll("[data-select-picking]").forEach((checkbox) => { checkbox.checked = false; });
    updatePickingButton();
  }
  function renderPickingRows(items) {
    const list = selectors.picking;
    list.replaceChildren();
    for (const shipment of items || []) {
      const id = String(shipment.shipment_id || "");
      const card = document.createElement("article");
      card.className = "sales-picking-card";
      card.dataset.pickingShipment = id;
      const head = document.createElement("header");
      head.className = "sales-picking-card-head";
      const identity = document.createElement("div");
      const heading = document.createElement("h3");
      heading.textContent = `包裹 ${id || "编号待同步"}`;
      const orderIds = Array.isArray(shipment.order_ids) ? shipment.order_ids : [];
      const relatedOrders = Array.isArray(shipment.orders) ? shipment.orders : orderIds.map((orderId) => ({ order_id: orderId }));
      const account = document.createElement("p");
      account.className = "sales-subline";
      account.textContent = `账号：${accountName()} · ${orderIds.length} 笔订单`;
      const orderNumbers = document.createElement("p");
      orderNumbers.className = "sales-subline";
      orderNumbers.textContent = orderIds.length ? `订单：${orderIds.join("、")}` : "订单号待同步";
      const latest = shipment.order_time_range?.latest || relatedOrders.map((order) => order.date_created).filter(Boolean).sort().at(-1);
      const ordered = document.createElement("p");
      ordered.className = "sales-subline sales-order-time";
      ordered.textContent = `最近下单 ${fmtDate(latest)}`;
      identity.append(heading, account, orderNumbers, ordered);
      const check = contentsCheck(shipment);
      const checkBadge = document.createElement("span");
      checkBadge.className = "sales-check-status";
      checkBadge.dataset.status = check.status;
      checkBadge.textContent = check.label;
      checkBadge.setAttribute("aria-label", `商品清单核对：${check.label}`);
      const selection = document.createElement("label");
      selection.className = "sales-picking-select";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = state.selectedPicking.has(id);
      checkbox.disabled = !id;
      if (id) checkbox.dataset.selectPicking = id;
      const selectText = document.createElement("span");
      selectText.textContent = "选择配货打印";
      selection.append(checkbox, selectText);
      const labelReason = labelDownloadReason(shipment);
      const labelSelection = document.createElement("label");
      labelSelection.className = "sales-picking-select sales-label-select";
      const labelCheckbox = document.createElement("input");
      labelCheckbox.type = "checkbox";
      labelCheckbox.checked = state.selectedShipments.has(id);
      labelCheckbox.disabled = !id || Boolean(labelReason);
      if (id && !labelReason) labelCheckbox.dataset.selectShipment = id;
      const labelSelectText = document.createElement("span");
      labelSelectText.textContent = labelReason ? `不可下载：${labelReason}` : "选择运单";
      labelSelection.append(labelCheckbox, labelSelectText);
      head.append(identity, checkBadge, selection, labelSelection);
      card.append(head);
      const checkDetail = document.createElement("p");
      checkDetail.className = "sales-check-detail";
      const countDetails = Number.isInteger(check.platform_line_count) && Number.isInteger(check.local_line_count)
        ? `平台 ${check.platform_line_count} 行 · 本地 ${check.local_line_count} 行` : "行数信息未提供";
      checkDetail.textContent = `核对详情：${countDetails}${check.checked_at ? ` · 核对于 ${fmtDate(check.checked_at)}` : ""}`;
      card.append(checkDetail);
      const summary = document.createElement("div");
      summary.className = "sales-picking-summary";
      const lines = Array.isArray(shipment.item_rows) ? shipment.item_rows : [];
      const specs = salesDistinctSpecCount(lines);
      for (const [label, value] of [["不同规格", specs === null ? "待核对" : specs], ["商品行", lines.length], ["销售单位", itemSummary(lines)]]) {
        const metric = document.createElement("div");
        metric.className = "sales-picking-metric";
        const number = document.createElement("strong");
        number.textContent = String(value);
        const caption = document.createElement("span");
        caption.textContent = label;
        metric.append(number, caption);
        summary.append(metric);
      }
      card.append(summary);
      const metadata = document.createElement("div");
      metadata.className = "sales-picking-meta";
      const status = document.createElement("span");
      status.append(badge(shipment.substatus || shipment.status, statusTone(shipment.status)));
      const dispatch = document.createElement("span");
      dispatch.className = "sales-dispatch-deadline";
      dispatch.textContent = `交寄截止：${fmtDate(shipment.expected_dispatch_date)}`;
      const sla = document.createElement("span");
      sla.textContent = shipment.sla_status ? statusLabel(shipment.sla_status) : shipment.expected_dispatch_date ? "平台未提供时效状态" : "截止时间待同步";
      const singleLabel = document.createElement("button");
      singleLabel.type = "button";
      singleLabel.className = "sales-inline-label button button-secondary";
      singleLabel.textContent = "下载此包裹面单";
      singleLabel.disabled = Boolean(labelReason) || !id;
      if (labelReason) singleLabel.title = labelReason;
      singleLabel.setAttribute("aria-label", `为包裹 ${id} 下载面单`);
      singleLabel.addEventListener("click", () => openLabelDialog([id], { batch: false }));
      metadata.append(status, dispatch, sla, singleLabel);
      if (labelReason) {
        const labelUnavailable = document.createElement("span");
        labelUnavailable.className = "sales-subline";
        labelUnavailable.textContent = labelReason;
        metadata.append(labelUnavailable);
      }
      card.append(metadata);
      if (check.status !== "complete") {
        const warning = document.createElement("p");
        warning.className = "sales-picking-warning";
        warning.textContent = check.status === "mismatch"
          ? `${check.label}；${contentsIssueSummary(check.issues)}。`
          : `${check.label}。打印内容不会代表已核对或已配齐。`;
        card.append(warning);
      }
      const linesHeading = document.createElement("h4");
      linesHeading.className = "sales-picking-lines-heading";
      linesHeading.textContent = "包裹内全部商品";
      card.append(linesHeading);
      renderItems(lines, card);
      list.append(card);
    }
    if (!items?.length) {
      const empty = document.createElement("p");
      empty.className = "sales-empty";
      empty.textContent = "当前没有包裹。";
      list.append(empty);
    }
    updatePickingButton();
  }
  function renderTimeline(history, parent) {
    if (!Array.isArray(history) || !history.length) return;
    const list = document.createElement("ol");
    list.className = "sales-timeline";
    list.setAttribute("aria-label", "包裹状态时间线");
    for (const event of history) {
      const li = document.createElement("li");
      const title = document.createElement("strong");
      title.textContent = [statusLabel(event.status), event.substatus].filter(Boolean).join(" · ");
      const time = document.createElement("time");
      time.dateTime = text(event.date, "");
      time.textContent = fmtDate(event.date);
      li.append(title, time);
      list.append(li);
    }
    parent.append(list);
  }
  function toggleButton(id, expanded, label) {
    const td = document.createElement("td");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "sales-row-toggle";
    button.dataset.expand = id;
    button.setAttribute("aria-expanded", expanded ? "true" : "false");
    button.setAttribute("aria-label", `${expanded ? "收起" : "展开"}${label}`);
    button.setAttribute("aria-controls", `sales-detail-${id}`);
    button.textContent = "›";
    td.append(button);
    return td;
  }
  function detailRow(key, colspan, id) {
    const row = document.createElement("tr");
    row.className = "sales-detail-row";
    row.dataset.detail = key;
    const td = document.createElement("td");
    td.colSpan = colspan;
    const content = document.createElement("div");
    content.className = "sales-detail-content";
    content.id = `sales-detail-${id}`;
    content.setAttribute("aria-live", "polite");
    content.textContent = "正在读取本地订单详情…";
    td.append(content);
    row.append(td);
    return { row, content };
  }
  function renderShipmentRows(items, append = false) {
    const tbody = selectors.shipments;
    if (!append) tbody.replaceChildren();
    for (const shipment of items || []) {
      const id = String(shipment.shipment_id || "");
      const key = `shipment:${id}`;
      const row = document.createElement("tr");
      row.dataset.shipmentId = id;
      const checkboxCell = document.createElement("td");
      checkboxCell.className = "sales-select-col";
      const labelReason = labelDownloadReason(shipment);
      const selectable = !labelReason && Boolean(id);
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = state.selectedShipments.has(id);
      checkbox.disabled = !selectable;
      if (selectable) {
        checkbox.dataset.selectShipment = id;
        checkbox.setAttribute("aria-label", `选择包裹 ${id} 的运单`);
      } else {
        checkbox.setAttribute("aria-label", `不能选择包裹 ${id}：${labelReason || "包裹编号缺失"}`);
      }
      checkboxCell.append(checkbox);
      if (!selectable) {
        const reason = document.createElement("span");
        reason.className = "sales-select-reason";
        reason.textContent = labelReason || "包裹编号缺失";
        checkboxCell.append(reason);
      }
      row.append(checkboxCell);
      row.append(toggleButton(id, state.expanded.has(key), `包裹 ${id}`));
      row.append(previewItem(shipment.item_rows));
      const idsCell = document.createElement("td");
      const orderIds = Array.isArray(shipment.order_ids) ? shipment.order_ids : [];
      const idText = document.createElement("span");
      idText.className = "sales-order-id";
      idText.textContent = `包裹 ${id || "—"}`;
      const sub = document.createElement("span");
      sub.className = "sales-subline";
      sub.textContent = orderIds.length === 1
        ? `订单 ${orderIds[0]} · ${itemSummary(shipment.item_rows)} 件商品`
        : `${orderIds.length} 笔订单（${orderIds.join("、")}）· ${itemSummary(shipment.item_rows)} 件商品`;
      idsCell.append(idText, sub);
      const relatedOrders = Array.isArray(shipment.orders) ? shipment.orders : orderIds.map((orderId) => ({ order_id: orderId }));
      const orderTime = document.createElement("span");
      orderTime.className = "sales-subline sales-order-time";
      if (relatedOrders.length === 1) {
        orderTime.textContent = `下单时间 ${fmtDate(relatedOrders[0].date_created)}`;
      } else if (relatedOrders.length > 1) {
        const range = shipment.order_time_range || {};
        orderTime.textContent = range.earliest && range.latest
          ? `下单时间 ${fmtDate(range.earliest)} — ${fmtDate(range.latest)}`
          : "订单下单时间待同步";
      } else orderTime.textContent = "订单下单时间待同步";
      idsCell.append(orderTime);
      const singleDownload = document.createElement("button");
      singleDownload.type = "button";
      singleDownload.className = "sales-inline-label button button-secondary";
      singleDownload.textContent = "下载面单";
      singleDownload.disabled = Boolean(labelReason) || !id;
      if (labelReason || !id) singleDownload.title = labelReason || "包裹编号缺失";
      singleDownload.setAttribute("aria-label", `为包裹 ${id} 下载面单`);
      singleDownload.addEventListener("click", () => openLabelDialog([id], { batch: false }));
      idsCell.append(singleDownload);
      row.append(idsCell);
      addBadgeCell(row, shipment.substatus || shipment.status);
      cell(row, statusLabel(shipment.logistic_type), "");
      const dispatch = document.createElement("td");
      dispatch.className = "sales-time";
      const dispatchTime = document.createElement("strong");
      dispatchTime.textContent = fmtDate(shipment.expected_dispatch_date);
      const sla = document.createElement("span");
      sla.className = "sales-subline";
      sla.textContent = shipment.sla_status ? statusLabel(shipment.sla_status) : shipment.expected_dispatch_date ? "平台未提供时效状态" : "截止时间待同步";
      dispatch.append(dispatchTime, sla);
      row.append(dispatch);
      tbody.append(row);
      if (state.expanded.has(key)) {
        const detail = detailRow(key, 7, id);
        detail.content.replaceChildren();
        const heading = document.createElement("strong");
        heading.textContent = `包裹 ${id}`;
        detail.content.append(heading);
        if (orderIds.length) {
          const orderLine = document.createElement("p");
          orderLine.className = "muted";
          orderLine.textContent = `关联订单：${orderIds.join("、")}`;
          detail.content.append(orderLine);
        }
        for (const order of relatedOrders) {
          const orderTimeLine = document.createElement("p");
          orderTimeLine.className = "muted sales-order-time-detail";
          orderTimeLine.textContent = `订单 ${order.order_id} · 下单时间：${fmtDate(order.date_created)}`;
          detail.content.append(orderTimeLine);
        }
        renderItems(shipment.item_rows, detail.content);
        renderTimeline(shipment.history, detail.content);
        if (shipment.tracking_number) {
          const tracking = document.createElement("p");
          tracking.className = "muted";
          tracking.textContent = `追踪编号：${shipment.tracking_number}`;
          detail.content.append(tracking);
        }
        tbody.append(detail.row);
      }
    }
  }
  function renderOrderRows(items, append = false) {
    const tbody = selectors.orders;
    if (!append) tbody.replaceChildren();
    for (const order of items || []) {
      const id = String(order.order_id || "");
      const key = `order:${id}`;
      const row = document.createElement("tr");
      row.dataset.orderId = id;
      row.append(toggleButton(id, state.expanded.has(key), `订单 ${id}`));
      row.append(previewItem(order.item_rows));
      const identity = document.createElement("td");
      const orderId = document.createElement("span");
      orderId.className = "sales-order-id";
      orderId.textContent = `订单 ${id}`;
      const orderCreatedAt = document.createElement("span");
      orderCreatedAt.className = "sales-subline sales-order-time";
      orderCreatedAt.textContent = `下单时间 ${fmtDate(order.date_created)}`;
      const shipment = document.createElement("span");
      shipment.className = "sales-subline";
      const associationUnknown = Array.isArray(order.warnings) && order.warnings.includes("shipment_association_unavailable");
      shipment.textContent = associationUnknown ? "物流关联查询未完成" : order.shipment_id ? `包裹 ${order.shipment_id}` : "尚无关联包裹";
      identity.append(orderId, orderCreatedAt, shipment);
      if (order.archive_status === "conflict") {
        identity.append(badge("平台数据有差异，正在重新核对", "warning"));
      } else if (order.archive_status === "pending") {
        identity.append(badge("订单详情正在补齐", "warning"));
      }
      const inventory = order.inventory_status;
      if (inventory) {
        const statusLabel = ({applied: "销售库存已扣", pending: "销售库存待处理", needs_review: "销售库存需复核"})[inventory.status] || "销售库存待核对";
        identity.append(badge(statusLabel, inventory.status === "applied" ? "success" : "warning"));
        const progress = document.createElement("span");
        progress.className = "sales-subline";
        progress.textContent = `已扣 ${inventory.applied_items} 项 · 待处理 ${inventory.pending_items} 项 · 需复核 ${inventory.review_items} 项`;
        identity.append(progress);
        if (inventory.issues?.length) {
          const details = document.createElement("details");
          const summary = document.createElement("summary");
          summary.textContent = "查看库存待处理原因";
          details.append(summary);
          const hints = {
            insufficient_stock: "实物库存不足，请先核对盘点数量",
            inventory_not_initialized: "尚未录入实物库存，请先盘点",
            occupancy_floor: "扣库后将低于渠道占用，请先核对库存与分配",
            listing_unmapped: "渠道商品尚未匹配本地 SKU",
            member_unmapped: "渠道变体尚未匹配本地 SKU",
            listing_ambiguous: "渠道商品匹配不唯一，请核对关联",
            member_ambiguous: "渠道变体匹配不唯一，请核对关联",
            cancel_refund_or_return_signal: "有取消、退款或退货信息，请核对实物去向，不自动回库",
            source_changed: "订单商品信息发生变化，请核对原扣库记录",
            full_warehouse_excluded: "平台仓配订单，需要核对仓库归属",
            payment_not_approved: "等待付款确认",
            inventory_sync_unresolved: "库存同步结果尚未明确，请先核对渠道结果",
            unknown_channel_occupancy: "渠道占用尚未明确，请先核对渠道结果",
            channel_job_unresolved: "渠道任务尚未完成，请等待结果",
          };
          for (const issue of inventory.issues) {
            const line = document.createElement("p");
            line.className = "sales-subline";
            const code = issue.reason_code || "";
            const hint = hints[code] || (code.includes("proof") || code.includes("projection_mismatch") ? "订单或物流详情待重新核验" : "请联系管理员核对该商品的销售库存记录");
            line.textContent = `${issue.internal_sku || issue.item_id}：${hint}`;
            details.append(line);
          }
          identity.append(details);
        }
      } else {
        identity.append(badge("尚未核对销售扣库", "neutral"));
      }
      row.append(identity);
      const paymentStatuses = [...new Set((order.payments || []).map((payment) => payment.status).filter(Boolean))];
      addBadgeCell(row, paymentStatuses.length ? paymentStatuses.join("、") : "付款状态待同步");
      addBadgeCell(row, order.status);
      const shipmentCell = document.createElement("td");
      const shipmentState = associationUnknown ? "物流关联查询未完成" : order.shipment_substatus || order.shipment_status || (order.shipment_id ? "物流状态待同步" : "尚无关联包裹");
      const shipmentBadge = badge(shipmentState, associationUnknown ? "warning" : statusTone(order.shipment_status));
      shipmentCell.append(shipmentBadge);
      row.append(shipmentCell);
      cell(row, statusLabel(order.logistic_type), "");
      cell(row, fmtDate(order.date_created), "sales-time");
      cell(row, `${text(order.currency_id)} ${text(order.total_amount)}`, "sales-money");
      tbody.append(row);
      if (state.expanded.has(key)) {
        const detail = detailRow(key, 9, id);
        tbody.append(detail.row);
        loadOrderDetail(order, detail.content);
      }
    }
  }
  async function loadOrderDetail(order, target) {
    const controller = abort(`detail:${order.order_id}`);
    target.textContent = "正在读取本地订单详情…";
    try {
      const detail = await requestJson(apiUrl(`/api/v1/sales/orders/${encodeURIComponent(order.order_id)}`, { account_key: state.accountKey }), { signal: controller.signal });
      if (!state.expanded.has(`order:${order.order_id}`)) return;
      target.replaceChildren();
      renderItems(detail?.order?.item_rows || order.item_rows, target);
      const shipment = detail?.shipment;
      if (shipment) {
        const section = document.createElement("div");
        const label = document.createElement("strong");
        label.textContent = `包裹 ${text(shipment.shipment_id)} · ${statusLabel(shipment.substatus || shipment.status)}`;
        section.append(label);
        const downloadReason = labelDownloadReason(shipment);
        const labelDownload = document.createElement("button");
        labelDownload.type = "button";
        labelDownload.className = "sales-inline-label button button-secondary";
        labelDownload.textContent = "下载面单";
        labelDownload.disabled = Boolean(downloadReason) || !shipment.shipment_id;
        if (downloadReason) labelDownload.title = downloadReason;
        labelDownload.addEventListener("click", () => openLabelDialog([String(shipment.shipment_id)], { batch: false }));
        section.append(labelDownload);
        if (labelDownload.disabled) {
          const reason = document.createElement("span");
          reason.className = "sales-subline";
          reason.textContent = downloadReason || "包裹编号缺失";
          section.append(reason);
        }
        renderTimeline(shipment.history, section);
        if (shipment.tracking_number) {
          const tracking = document.createElement("p");
          tracking.className = "muted";
          tracking.textContent = `追踪编号：${shipment.tracking_number}`;
          section.append(tracking);
        }
        target.append(section);
      }
    } catch (error) {
      if (error.name === "AbortError") return;
      target.textContent = error.message || "订单详情读取失败，可收起后重新展开。";
    }
  }
  function renderPage(view, data, append = false) {
    const items = Array.isArray(data?.items) ? data.items : [];
    const coverage = data?.coverage || accountCoverage();
    state.rows[view] = salesMergeRows(append ? state.rows[view] : [], items, view === "pending" ? "shipment_id" : "order_id");
    state.totals[view] = Number.isFinite(data?.total) ? data.total : null;
    if (view === "pending") {
      renderShipmentRows(state.rows.pending, false);
      renderPickingRows(state.rows.pending);
      selectors.pendingSummary.textContent = !coverage?.last_success_at ? "等待首次同步 · 包裹数量暂不可确认" : state.totals.pending === null
        ? "包裹总数暂不可用"
        : `共 ${state.totals.pending} 个包裹 · 已显示 ${state.rows.pending.length}`;
      selectors.pendingMore.hidden = items.length === 0 || state.rows.pending.length >= (state.totals.pending || 0);
      root.querySelector('[data-count-pending]').textContent = coverage?.last_success_at ? (state.totals.pending ?? "—") : "—";
    } else {
      renderOrderRows(state.rows.all, false);
      selectors.allSummary.textContent = !coverage?.last_success_at ? "等待首次同步 · 订单数量暂不可确认" : state.totals.all === null
        ? "订单总数暂不可用"
        : `共 ${state.totals.all} 笔订单 · 已显示 ${state.rows.all.length}`;
      selectors.allMore.hidden = items.length === 0 || state.rows.all.length >= (state.totals.all || 0);
      root.querySelector('[data-count-all]').textContent = coverage?.last_success_at ? (state.totals.all ?? "—") : "—";
    }
    renderCoverage(coverage);
  }
  const accountCoverage = () => state.accounts.find((item) => item.channel_account_key === state.accountKey)?.coverage;
  function currentFilters() {
    const values = fields();
    return {
      account_key: state.accountKey,
      date_from: state.activeTab === "all" || state.dateRangeExplicit ? selectors.dateFrom.value : "",
      date_to: state.activeTab === "all" || state.dateRangeExplicit ? selectors.dateTo.value : "",
      date_field: values.date_field || "date_created",
      statuses: values.statuses || "",
      payment_status: values.payment_status || "",
      logistic_type: values.logistic_type || "",
      search: (values.search || "").trim(),
      page: state.pages[state.activeTab],
      page_size: 50,
      ...(state.activeTab === "pending" ? { bucket: state.bucket } : {}),
    };
  }
  async function loadCurrent({ append = false } = {}) {
    if (!state.accountKey) return;
    const view = state.activeTab;
    const controller = abort(`list:${view}`);
    const tbody = view === "pending" ? selectors.shipments : selectors.orders;
    const columnCount = view === "pending" ? 7 : 9;
    const requestedPage = append ? state.pages[view] + 1 : 1;
    if (!append) {
      state.pages[view] = 1;
      state.rows[view] = [];
      state.totals[view] = null;
      if (view === "pending") selectors.picking.replaceChildren();
      emptyRow(tbody, columnCount, "正在读取销售数据…", "当前筛选仅显示服务已更新的记录。");
    }
    const params = currentFilters();
    params.page = requestedPage;
    if (view === "pending") delete params.payment_status;
    try {
      const data = await requestJson(apiUrl(`/api/v1/sales/${view === "pending" ? "shipments" : "orders"}`, params), { signal: controller.signal });
      if (controller.signal.aborted || state.activeTab !== view) return;
      renderPage(view, data, append);
      state.pages[view] = requestedPage;
      writeUrl();
      if (!append && !data?.items?.length) {
        const coverage = data?.coverage || accountCoverage();
        const firstSync = !coverage?.last_success_at;
        emptyRow(tbody, columnCount, firstSync ? "等待首次同步" : "没有符合条件的结果", firstSync
          ? "还没有完整的本地快照，空列表不代表没有订单。"
          : "调整日期或筛选条件后再查看；未匹配数据不会显示为真实的零值。回到列表即可保留当前筛选。");
      }
    } catch (error) {
      if (error.name === "AbortError") return;
      emptyRow(tbody, columnCount, "销售数据读取失败", error.message || "请重试读取；筛选条件会保留。 ");
      setSync("销售数据暂时无法读取", error.message || "请检查更新状态后重试。", "error", true);
    }
  }
  async function loadBucketCounts(signal) {
    if (!state.accountKey) return;
    const filtersNow = currentFilters();
    delete filtersNow.page;
    delete filtersNow.page_size;
    delete filtersNow.payment_status;
    delete filtersNow.bucket;
    const results = await Promise.allSettled(BUCKETS.map(async (bucket) => {
      const data = await requestJson(apiUrl("/api/v1/sales/shipments", { ...filtersNow, bucket, page: 1, page_size: 1 }), { signal });
      const count = root.querySelector(`[data-bucket-count="${bucket}"]`);
      if (count) count.textContent = data?.coverage?.last_success_at && Number.isFinite(data?.total) ? String(data.total) : "—";
      return data;
    }));
    const firstOk = results.find((item) => item.status === "fulfilled");
    if (firstOk?.value?.coverage) renderCoverage(firstOk.value.coverage);
  }
  async function loadAccountViews() {
    if (!state.accountKey) return;
    const controller = abort("counts");
    const pendingCount = root.querySelector('[data-count-pending]');
    const orderCount = root.querySelector('[data-count-all]');
    if (state.activeTab === "pending") {
      orderCount.textContent = "—";
      await loadBucketCounts(controller.signal);
    } else {
      BUCKETS.forEach((bucket) => {
        const count = root.querySelector(`[data-bucket-count="${bucket}"]`);
        if (count) count.textContent = "—";
      });
      pendingCount.textContent = "—";
    }
  }
  function updateTabUi() {
    const all = state.activeTab === "all";
    for (const tab of root.querySelectorAll("[data-tab]")) {
      const selected = tab.dataset.tab === state.activeTab;
      tab.setAttribute("aria-selected", selected ? "true" : "false");
      tab.tabIndex = selected ? 0 : -1;
    }
    selectors.pendingPanel.hidden = all;
    selectors.allPanel.hidden = !all;
    const pickingMode = state.layout === "picking";
    selectors.picking.hidden = !pickingMode;
    selectors.shipmentTable.hidden = pickingMode;
    root.querySelectorAll("[data-layout]").forEach((button) => {
      const selected = button.dataset.layout === state.layout;
      button.classList.toggle("is-active", selected);
      button.setAttribute("aria-pressed", selected ? "true" : "false");
    });
    const paymentFilter = selectors.form.elements.namedItem("payment_status");
    const statusFilter = root.querySelector("[data-status-filter]");
    if (statusFilter) {
      const selected = statusFilter.value;
      const options = all
        ? [["paid", "已付款"], ["confirmed", "已确认"], ["payment_in_process", "付款处理中"], ["partially_refunded", "部分退款"], ["cancelled", "已取消"]]
        : [["ready_to_ship", "待发货"], ["handling", "处理中"], ["shipped", "已发出"], ["in_transit", "运输中"], ["out_for_delivery", "派送中"], ["delivered", "已送达"], ["delayed", "运输延迟"], ["not_delivered", "未送达"], ["returned", "已退回"], ["cancelled", "已取消"]];
      statusFilter.replaceChildren(new Option("全部状态", ""), ...options.map(([value, label]) => new Option(label, value)));
      if (options.some(([value]) => value === selected)) statusFilter.value = selected;
      else if (selected) {
        statusFilter.value = "";
        setSync("已更新筛选", "状态筛选按当前视图解释；之前视图中不适用的状态已清除。", "partial");
      }
    }
    if (paymentFilter) {
      const wasSet = Boolean(paymentFilter.value);
      paymentFilter.disabled = !all;
      paymentFilter.closest("label").hidden = !all;
      if (!all && wasSet) {
        paymentFilter.value = "";
        root.querySelector("[data-sync-detail]").textContent = "付款状态只适用于全部订单视图，切换后已清除。页面按智利圣地亚哥时间显示本地快照。";
      }
    }
    root.querySelector("[data-buckets]").hidden = all;
    selectors.labelButton.closest(".sales-section-head").hidden = all;
  }
  function clearSelection() {
    state.selectedShipments.clear();
    root.querySelectorAll("[data-select-shipment]").forEach((checkbox) => { checkbox.checked = false; });
    updateLabelButton();
  }
  function updateLabelButton() {
    const count = state.selectedShipments.size;
    selectors.labelCount.textContent = String(count);
    selectors.labelButton.disabled = count === 0 || count > 50;
    if (count > 50) selectors.labelButton.title = "一次最多选择 50 个包裹";
    else selectors.labelButton.removeAttribute("title");
  }
  function selectedPickingShipments() {
    if (!state.accountKey || !state.selectedPicking.size) return [];
    return state.rows.pending.filter((shipment) => state.selectedPicking.has(String(shipment.shipment_id || "")));
  }
  function openPickingPrintDialog() {
    const selected = selectedPickingShipments();
    if (!selected.length) return;
    const unverified = selected.filter((shipment) => contentsCheck(shipment).status !== "complete").length;
    const units = selected.reduce((sum, shipment) => sum + itemSummary(shipment.item_rows), 0);
    const exceptions = selected.filter((shipment) => contentsCheck(shipment).status !== "complete")
      .map((shipment) => String(shipment.shipment_id || "编号待同步")).join("、");
    state.lastPrintFocus = document.activeElement;
    selectors.printMessage.textContent = `已选择 ${selected.length} 个包裹，共 ${units} 个销售单位。${unverified} 个包裹未通过完整核对${exceptions ? `：${exceptions}` : ""}。打印的是本地配货清单，不是平台面单；未核对的包裹会在每页醒目标记。继续将生成配货单预览，核对后可打印或另存 PDF；不会更改订单、库存或履约状态。`;
    selectors.printDialog.hidden = false;
    selectors.printConfirm.disabled = false;
    selectors.printCancel.focus();
  }
  function makePrintImage(item) {
    const wrap = document.createElement("div");
    wrap.className = "sales-print-image-wrap";
    const source = safePictureUrl(item?.picture_url);
    const placeholder = document.createElement("span");
    placeholder.className = "sales-print-image-fallback";
    placeholder.textContent = source ? "图片载入中" : "无可用图片";
    wrap.append(placeholder);
    if (source) {
      const image = document.createElement("img");
      image.src = source;
      image.alt = `${text(item?.title, "商品名称待同步")}商品图片`;
      image.loading = "eager";
      image.referrerPolicy = "no-referrer";
      image.addEventListener("load", () => { placeholder.hidden = true; }, { once: true });
      image.addEventListener("error", () => { placeholder.textContent = "图片加载失败，请按商品信息核对"; }, { once: true });
      wrap.append(image);
    }
    return wrap;
  }
  function buildPrintPage(shipment) {
    const page = document.createElement("article");
    page.className = "sales-print-package";
    const check = contentsCheck(shipment);
    if (check.status !== "complete") page.dataset.unverified = "true";
    const title = document.createElement("h2");
    title.textContent = `配货单 · 包裹 ${text(shipment.shipment_id, "编号待同步")}`;
    page.append(title);
    if (check.status !== "complete") {
      const warning = document.createElement("p");
      warning.className = "sales-print-warning";
      warning.textContent = `待核对：${check.label}。${check.status === "mismatch" ? contentsIssueSummary(check.issues) : "请核对平台包裹清单"}。此打印单不表示商品已配齐。`;
      page.append(warning);
    }
    const orders = Array.isArray(shipment.orders) ? shipment.orders : [];
    const latest = shipment.order_time_range?.latest || orders.map((order) => order.date_created).filter(Boolean).sort().at(-1);
    const orderIds = Array.isArray(shipment.order_ids) ? shipment.order_ids : orders.map((order) => order.order_id).filter(Boolean);
    const meta = document.createElement("p");
    meta.className = "sales-print-meta";
    meta.textContent = `账号：${accountName()}　订单：${orderIds.join("、") || "待同步"}　最近下单：${fmtDate(latest)}　交寄截止：${fmtDate(shipment.expected_dispatch_date)}　核对时间：${fmtDate(check.checked_at)}　生成时间：${fmtDate(new Date().toISOString())}　清单状态：${check.label}`;
    page.append(meta);
    const lines = document.createElement("div");
    lines.className = "sales-print-lines";
    const itemRows = Array.isArray(shipment.item_rows) ? shipment.item_rows : [];
    for (const item of itemRows) {
      const line = document.createElement("section");
      line.className = "sales-print-line";
      line.append(makePrintImage(item));
      const details = document.createElement("div");
      details.className = "sales-print-line-copy";
      const name = document.createElement("strong");
      name.textContent = text(item.title, item.item_id ? `商品 ${item.item_id}` : "商品名称待同步");
      const variant = document.createElement("span");
      variant.textContent = salesVariantText(item) || (item.variation_id ? `规格 ${item.variation_id}` : "规格信息待同步");
      const sku = document.createElement("span");
      sku.textContent = item.seller_sku ? `SKU ${item.seller_sku}` : item.item_id ? `商品 ${item.item_id}` : "SKU 待同步";
      details.append(name, variant, sku);
      const quantity = document.createElement("strong");
      quantity.className = "sales-print-quantity";
      quantity.textContent = `× ${text(item.quantity, "—")}`;
      line.append(details, quantity);
      lines.append(line);
    }
    if (!itemRows.length) {
      const empty = document.createElement("p");
      empty.className = "sales-print-warning";
      empty.textContent = "本地快照没有商品行；请先核对平台包裹内容。";
      lines.append(empty);
    }
    page.append(lines);
    const footer = document.createElement("p");
    footer.className = "sales-print-note";
    footer.textContent = "商品图片为当前渠道图片，不一定是成交时的图片。请按规格和 SKU 核对；本配货单不执行库存或发货操作。";
    page.append(footer);
    return page;
  }
  async function confirmPickingPrint() {
    const selected = selectedPickingShipments();
    if (!selected.length) {
      selectors.printDialog.hidden = true;
      return;
    }
    selectors.printConfirm.disabled = true;
    selectors.printCancel.disabled = true;
    selectors.printMessage.textContent = "正在准备所有包裹图片；每个商品行都会保留，无法载入的图片会以提示标出。";
    selectors.printPackages.replaceChildren(...selected.map(buildPrintPage));
    const images = [...selectors.printPackages.querySelectorAll("img")];
    await Promise.all(images.map((image) => new Promise((resolve) => {
      if (image.complete) { resolve(); return; }
      let done = false;
      let timer = null;
      const finish = () => { if (done) return; done = true; clearTimeout(timer); resolve(); };
      image.addEventListener("load", finish, { once: true });
      image.addEventListener("error", finish, { once: true });
      timer = setTimeout(() => {
        if (!image.complete) {
          image.dispatchEvent(new Event("error"));
          image.parentElement.querySelector(".sales-print-image-fallback").textContent = "图片载入超时，请按商品信息核对";
        }
        finish();
      }, 10000);
    })));
    const failed = images.filter((image) => !image.complete || image.naturalWidth === 0).length;
    selectors.printDialog.hidden = true;
    selectors.printConfirm.disabled = false;
    selectors.printCancel.disabled = false;
    selectors.printControls.hidden = false;
    selectors.printRoot.classList.add("is-preview");
    selectors.printNow.focus();
    if (failed) setSync("配货单预览已准备", `${failed} 张图片未成功加载，预览和打印页已保留对应行并标明图片问题。`, "partial");
  }
  function returnFromPrintPreview() {
    selectors.printRoot.classList.remove("is-preview");
    selectors.printControls.hidden = true;
    selectors.printPackages.replaceChildren();
    selectors.printRoot.scrollTop = 0;
    state.lastPrintFocus?.focus();
  }
  function setBucket(bucket) {
    if (!BUCKETS.includes(bucket)) return;
    state.bucket = bucket;
    root.querySelectorAll("[data-bucket]").forEach((button) => {
      const active = button.dataset.bucket === bucket;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    clearSelection();
    clearPickingSelection();
    state.expanded.clear();
    writeUrl();
    loadCurrent();
  }
  async function loadAccounts() {
    state.accountsController?.abort();
    const controller = new AbortController();
    state.accountsController = controller;
    selectors.account.replaceChildren(new Option("正在载入账号…", ""));
    selectors.account.disabled = true;
    selectors.retry.hidden = true;
    setSync("正在读取销售数据…", "正在查找你可访问的店铺。", "loading");
    try {
      const data = await requestJson("/api/v1/sales/accounts", { signal: controller.signal });
      state.accounts = Array.isArray(data) ? data : [];
      selectors.account.replaceChildren();
      const urlAccount = readUrl().searchParams.get("account_key");
      for (const account of state.accounts) {
        selectors.account.add(new Option(account.display_name || account.channel_account_key, account.channel_account_key));
      }
      if (!state.accounts.length) {
        selectors.account.add(new Option("没有可访问的销售账号", ""));
        selectors.account.disabled = true;
        emptyRow(selectors.shipments, 7, "没有可访问的销售账号", "请联系管理员确认账号关联与授权；这里不会展示其他账号的数据。");
        setSync("没有可访问的销售账号", "请联系管理员检查店铺是否已启用，以及你的查看权限。", "error");
        return;
      }
      state.accountKey = state.accounts.some((account) => account.channel_account_key === urlAccount)
        ? urlAccount
        : state.accounts[0].channel_account_key;
      selectors.account.value = state.accountKey;
      selectors.account.disabled = false;
      updateTabUi();
      renderCoverage(accountCoverage());
      writeUrl();
      loadCurrent();
      loadAccountViews();
    } catch (error) {
      if (error.name === "AbortError") return;
      selectors.account.replaceChildren(new Option("账号读取失败", ""));
      selectors.account.disabled = true;
      emptyRow(selectors.shipments, 7, "账号读取失败", error.message || "请检查网络或登录状态，再重试读取。");
      setSync("销售账号暂时无法读取", error.message || "请检查登录状态，再重试。", "error", true);
    }
  }
  async function downloadCsv(kind) {
    const params = currentFilters();
    params.kind = kind;
    params.page = undefined;
    params.page_size = undefined;
    if (state.activeTab === "pending") params.payment_status = undefined;
    const response = await fetch(apiUrl("/api/v1/sales/export", params), { cache: "no-store", credentials: "same-origin" });
    if (!response.ok) {
      const payload = await response.json().catch(() => null);
      throw new Error(errorMessage(payload, response.status === 403 ? "没有权限导出此账号。" : "CSV 导出失败。"));
    }
    const blob = await response.blob();
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = `sales-${kind}.csv`;
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    scheduleObjectUrlRelease(objectUrl);
  }
  function openLabelDialog(ids = [...state.selectedShipments], { batch = true } = {}) {
    if (!Array.isArray(ids)) ids = [...state.selectedShipments];
    ids = [...new Set(ids.map(String).filter(Boolean))];
    if (!ids.length || ids.length > 50) return;
    state.labelRequestIds = ids;
    state.labelRequestIsBatch = batch;
    selectors.lastLabelFocus = document.activeElement;
    selectors.dialogMessage.textContent = `将为账号“${accountName()}”中的 ${ids.length} 个包裹请求运单 PDF。仅在本次明确确认后请求：${ids.join("、")}。`;
    selectors.dialog.hidden = false;
    selectors.dialogConfirm.disabled = false;
    selectors.dialogCancel.focus();
  }
  function openImageDialog(button) {
    const source = safePictureUrl(button?.dataset.pictureUrl);
    if (!source) return;
    state.lastImageFocus = button;
    selectors.imageTitle.textContent = button.dataset.imageTitle || "商品图片";
    selectors.imageLarge.alt = `${selectors.imageTitle.textContent}商品图片`;
    selectors.imageLarge.src = source;
    selectors.imageLarge.referrerPolicy = "no-referrer";
    selectors.imageDialog.hidden = false;
    selectors.imageClose.focus();
  }
  function closeImageDialog() {
    selectors.imageDialog.hidden = true;
    selectors.imageLarge.removeAttribute("src");
    state.lastImageFocus?.focus();
  }
  async function confirmLabels() {
    const ids = [...state.labelRequestIds];
    if (!ids.length || ids.length > 50) return;
    selectors.dialogConfirm.disabled = true;
    selectors.dialogCancel.disabled = true;
    selectors.dialogMessage.textContent = "正在请求所选包裹的运单；此操作只在你确认后执行。";
    try {
      const response = await fetch("/api/v1/sales/labels", {
        method: "POST", cache: "no-store", credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]')?.content || "",
          "Idempotency-Key": makeIdempotencyKey(),
        },
        body: JSON.stringify({ account_key: state.accountKey, shipment_ids: ids }),
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => null);
        throw new Error(errorMessage(payload, response.status === 403 ? "没有权限或系统当前处于只读模式。" : "运单下载失败；可以刷新后再试。"));
      }
      const blob = await response.blob();
      const objectUrl = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      anchor.download = "sales-shipping-labels.pdf";
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      scheduleObjectUrlRelease(objectUrl);
      selectors.dialog.hidden = true;
      if (state.labelRequestIsBatch) state.selectedShipments.clear();
      state.labelRequestIds = [];
      state.labelRequestIsBatch = false;
      renderShipmentRows(state.rows.pending);
      updateLabelButton();
      selectors.lastLabelFocus?.focus();
    } catch (error) {
      selectors.dialogMessage.textContent = error.message || "运单下载失败。刷新后可以重试；没有将失败报告成成功。";
      selectors.dialogConfirm.disabled = false;
      selectors.dialogCancel.disabled = false;
      return;
    }
    selectors.dialogConfirm.disabled = false;
    selectors.dialogCancel.disabled = false;
  }

  setDefaultsFromUrl();
  updateTabUi();
  selectors.form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (selectors.dateFrom.value > selectors.dateTo.value) {
      selectors.dateTo.setCustomValidity("结束日期不能早于开始日期");
      selectors.dateTo.reportValidity();
      selectors.dateTo.setCustomValidity("");
      return;
    }
    if (Boolean(selectors.dateFrom.value) !== Boolean(selectors.dateTo.value)) {
      const missing = selectors.dateFrom.value ? selectors.dateTo : selectors.dateFrom;
      missing.setCustomValidity("请同时填写开始日期和结束日期，或清空两个日期以不限范围");
      missing.reportValidity();
      missing.setCustomValidity("");
      return;
    }
    state.dateRangeExplicit = state.activeTab === "all" || Boolean(selectors.dateFrom.value || selectors.dateTo.value);
    for (const view of ["pending", "all"]) {
      state.pages[view] = 1;
      state.rows[view] = [];
      state.expanded.clear();
    }
    clearSelection();
    clearPickingSelection();
    writeUrl();
    loadCurrent();
    loadAccountViews();
  });
  selectors.account.addEventListener("change", () => {
    state.accountKey = selectors.account.value;
    state.expanded.clear();
    clearSelection();
    clearPickingSelection();
    writeUrl();
    loadCurrent();
    loadAccountViews();
  });
  root.addEventListener("click", (event) => {
    const imageButton = event.target.closest("[data-picture-url]");
    if (imageButton) { openImageDialog(imageButton); return; }
    const layoutButton = event.target.closest("[data-layout]");
    if (layoutButton) {
      state.layout = layoutButton.dataset.layout === "table" ? "table" : "picking";
      updateTabUi();
      writeUrl();
      return;
    }
    const tab = event.target.closest("[data-tab]");
    if (tab) {
      const previous = state.activeTab;
      const next = tab.dataset.tab;
      state.activeTab = next;
      updateTabUi();
      clearSelection();
      clearPickingSelection();
      writeUrl();
      if (state.activeTab !== previous || !state.rows[state.activeTab].length) loadCurrent();
      loadAccountViews();
      return;
    }
    const bucket = event.target.closest("[data-bucket]");
    if (bucket) { setBucket(bucket.dataset.bucket); return; }
    const toggle = event.target.closest("[data-expand]");
    if (toggle) {
      const id = toggle.dataset.expand;
      const key = `${state.activeTab === "pending" ? "shipment" : "order"}:${id}`;
      const isOpen = state.expanded.has(key);
      if (isOpen) {
        state.expanded.delete(key);
        state.controllers.get(`detail:${id}`)?.abort();
      } else state.expanded.add(key);
      // Re-render from the current local page in memory; filter results and page are not refetched.
      if (state.activeTab === "pending") renderShipmentRows(state.rows.pending);
      else renderOrderRows(state.rows.all);
      return;
    }
    const exportButton = event.target.closest("[data-export]");
    if (exportButton) {
      exportButton.disabled = true;
      downloadCsv(exportButton.dataset.export).catch((error) => setSync("CSV 导出失败", error.message || "请收窄筛选后重试。", "error"))
        .finally(() => { exportButton.disabled = false; });
    }
  });
  root.addEventListener("change", (event) => {
    const pickingCheckbox = event.target.closest("[data-select-picking]");
    if (pickingCheckbox) {
      if (pickingCheckbox.checked) state.selectedPicking.add(pickingCheckbox.dataset.selectPicking);
      else state.selectedPicking.delete(pickingCheckbox.dataset.selectPicking);
      updatePickingButton();
      return;
    }
    const checkbox = event.target.closest("[data-select-shipment]");
    if (!checkbox) return;
    if (checkbox.checked) state.selectedShipments.add(checkbox.dataset.selectShipment);
    else state.selectedShipments.delete(checkbox.dataset.selectShipment);
    updateLabelButton();
  });
  selectors.pendingMore.addEventListener("click", () => loadCurrent({ append: true }));
  selectors.allMore.addEventListener("click", () => loadCurrent({ append: true }));
  selectors.retry.addEventListener("click", loadAccounts);
  selectors.labelButton.addEventListener("click", openLabelDialog);
  selectors.pickingButton.addEventListener("click", openPickingPrintDialog);
  selectors.printConfirm.addEventListener("click", confirmPickingPrint);
  selectors.printNow.addEventListener("click", () => window.print());
  selectors.printReturn.addEventListener("click", returnFromPrintPreview);
  selectors.printCancel.addEventListener("click", () => {
    selectors.printDialog.hidden = true;
    selectors.printConfirm.disabled = false;
    selectors.printCancel.disabled = false;
    state.lastPrintFocus?.focus();
  });
  selectors.printDialog.addEventListener("click", (event) => { if (event.target === selectors.printDialog) selectors.printCancel.click(); });
  selectors.printDialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { event.preventDefault(); selectors.printCancel.click(); }
    if (event.key === "Tab") {
      const actions = [selectors.printCancel, selectors.printConfirm].filter((button) => !button.disabled);
      if (event.shiftKey && document.activeElement === actions[0]) { event.preventDefault(); actions.at(-1).focus(); }
      else if (!event.shiftKey && document.activeElement === actions.at(-1)) { event.preventDefault(); actions[0].focus(); }
    }
  });
  selectors.imageClose.addEventListener("click", closeImageDialog);
  selectors.imageDialog.addEventListener("click", (event) => { if (event.target === selectors.imageDialog) closeImageDialog(); });
  selectors.imageDialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { event.preventDefault(); closeImageDialog(); }
    if (event.key === "Tab") { event.preventDefault(); selectors.imageClose.focus(); }
  });
  selectors.dialogCancel.addEventListener("click", () => {
    selectors.dialog.hidden = true;
    state.labelRequestIds = [];
    state.labelRequestIsBatch = false;
    selectors.dialogConfirm.disabled = false;
    selectors.dialogCancel.disabled = false;
    selectors.lastLabelFocus?.focus();
  });
  selectors.dialogConfirm.addEventListener("click", confirmLabels);
  selectors.dialog.addEventListener("click", (event) => { if (event.target === selectors.dialog) selectors.dialogCancel.click(); });
  selectors.dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { event.preventDefault(); selectors.dialogCancel.click(); }
    if (event.key === "Tab") {
      const actions = [selectors.dialogCancel, selectors.dialogConfirm].filter((button) => !button.disabled);
      const first = actions[0];
      const last = actions[actions.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  });
  root.querySelector("[data-reset]").addEventListener("click", (event) => {
    event.preventDefault();
    window.location.assign("/sales");
  });
  root.querySelectorAll("[data-tab]").forEach((tab) => tab.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const tabs = [...root.querySelectorAll("[data-tab]")];
    const index = tabs.indexOf(tab);
    const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1
      : (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
    tabs[next].focus();
    tabs[next].click();
  }));
  if (!isMachine) loadAccounts();
}

if (typeof module !== "undefined" && module.exports) module.exports = {
  makeIdempotencyKey, scheduleObjectUrlRelease, salesContentsStatus, salesDistinctSpecCount, salesUnitCount, salesVariantText, salesMergeRows,
};
