export const COSTING_API = Object.freeze({
  accounts: "/api/costing/accounts",
  rules: (account) => `/api/costing/accounts/${encodeURIComponent(account)}/rules`,
  calculations: (account) => `/api/costing/accounts/${encodeURIComponent(account)}/calculations`,
  latest: (account) => `/api/costing/accounts/${encodeURIComponent(account)}/latest`,
  history: (account) => `/api/costing/accounts/${encodeURIComponent(account)}/history`,
});

export function costingIdempotencyKey(cryptoObject = globalThis.crypto) {
  if (typeof cryptoObject?.randomUUID === "function") return cryptoObject.randomUUID();
  if (!cryptoObject?.getRandomValues) throw new Error("浏览器无法安全提交请求，请更新浏览器后重试。");
  const bytes = new Uint8Array(16); cryptoObject.getRandomValues(bytes);
  return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

export async function costingRequest(url, { method = "GET", body, headers = {} } = {}) {
  const requestHeaders = { ...headers };
  const options = { method, credentials: "same-origin", headers: requestHeaders };
  if (body !== undefined) {
    requestHeaders["Content-Type"] = "application/json";
    requestHeaders["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
    options.body = JSON.stringify(body);
    if (body && typeof body.idempotency_key === "string") requestHeaders["Idempotency-Key"] = body.idempotency_key;
  }
  const response = await fetch(url, options);
  let payload;
  try { payload = await response.json(); } catch { payload = null; }
  if (!response.ok || payload?.data === undefined) {
    const message = payload?.error?.message || payload?.detail || `请求失败（${response.status}）`;
    throw new Error(String(message));
  }
  return payload.data;
}

export function costingSnapshotLabel(snapshot) {
  const cost = snapshot?.cost || {};
  const totals = snapshot?.totals || {};
  const known = Number.isInteger(totals.known_subtotal_clp) ? totals.known_subtotal_clp : cost.known_subtotal_clp;
  if (Number.isInteger(totals.total_clp)) return `完整成本 ${clp(totals.total_clp)} · 毛利 ${Number.isInteger(totals.gross_profit_clp) ? signedClp(totals.gross_profit_clp) : "未知"}`;
  if (Number.isInteger(known)) return `已知成本 ${clp(known)} · 总成本未完整`;
  return "成本未知，缺少必要来源";
}

export function clp(value) {
  return Number.isInteger(value) && value >= 0 ? `CLP ${new Intl.NumberFormat("es-CL").format(value)}` : "未知";
}

function positiveClp(value) {
  if (Number.isInteger(value) && value > 0) return value;
  if (typeof value === "string" && /^\d+$/.test(value) && Number.isSafeInteger(Number(value)) && Number(value) > 0) return Number(value);
  return null;
}

function signedClp(value) {
  return Number.isInteger(value) ? `CLP ${new Intl.NumberFormat("es-CL").format(value)}` : "未知";
}

function amountClp(value) {
  const number = typeof value === "string" && /^-?\d+(?:\.\d+)?$/.test(value) ? Number(value) : value;
  return typeof number === "number" && Number.isFinite(number)
    ? `CLP ${new Intl.NumberFormat("es-CL", { maximumFractionDigits: 2 }).format(number)}` : "未知";
}

export function costingDetails(snapshot) {
  const list = document.createElement("ul"); list.className = "costing-components";
  const components = Array.isArray(snapshot?.cost?.components) ? snapshot.cost.components : [];
  for (const component of components) {
    const line = document.createElement("li");
    const sku = String(component?.internal_sku ?? "成本项");
    const purchase = component?.purchase_cost;
    const rawAmount = purchase && typeof purchase === "object" ? purchase.amount : purchase;
    const amount = typeof rawAmount === "string" && /^-?\d+(?:\.\d+)?$/.test(rawAmount) ? Number(rawAmount) : rawAmount;
    const rawUnits = component?.units;
    const units = typeof rawUnits === "string" && /^\d+(?:\.\d+)?$/.test(rawUnits) ? Number(rawUnits) : rawUnits;
    const amountText = Number.isFinite(amount) ? amountClp(amount) : "成本未知";
    line.textContent = Number.isFinite(units) && Number.isInteger(amount)
      ? `${sku}：${units} × ${amountText}${Number.isInteger(units * amount) ? ` = ${clp(units * amount)}` : ""}`
      : `${sku}：${amountText}${rawUnits !== undefined ? ` · 数量 ${String(rawUnits)}` : ""}`;
    list.append(line);
  }
  for (const feeName of ["listing", "shipping"]) {
    const fee = snapshot?.fees?.[feeName];
    if (!fee) continue;
    const line = document.createElement("li");
    const reason = fee?.evidence?.reason;
    const reasonLabel = reason === "quote_unavailable" ? "暂缺官方费用报价" : reason === "missing_dimensions" || reason === "missing_weight" || reason === "shipping_context_missing" || reason === "shipping_context_invalid" ? "缺少包装尺寸或物流配置，暂不能报价" : reason === "shipping_not_seller_paid" ? "买家付运费；当前接口未确认卖家承担费用" : "官方费用未返回";
    line.textContent = `${feeName === "listing" ? "销售佣金（含固定费）" : "运费"}：${Number.isInteger(fee.amount) ? clp(fee.amount) : `未知（${reasonLabel}）`}`;
    list.append(line);
  }
  for (const fee of Array.isArray(snapshot?.custom_fees) ? snapshot.custom_fees : []) {
    const line = document.createElement("li"); line.textContent = `${String(fee.label || "自定义费")}: ${Number.isInteger(fee.amount_clp) ? clp(fee.amount_clp) : "未知"}`; list.append(line);
  }
  return list;
}

export function renderCostingSnapshot(host, snapshot, { staleLabel = "" } = {}) {
  host.replaceChildren();
  const main = document.createElement("strong"); main.textContent = costingSnapshotLabel(snapshot); host.append(main);
  const stale = snapshot?.staleness?.status;
  if (stale && !["current", "fresh", "not_stale"].includes(String(stale).toLowerCase())) {
    const note = document.createElement("p"); note.className = "costing-warning";
    note.textContent = staleLabel || `结果可能过期（${Array.isArray(snapshot.staleness.reasons) ? snapshot.staleness.reasons.map((reason) => ({ rules_changed: "店铺规则已变化", source_changed: "商品或采购成本已变化", quote_expired: "官方报价已超过24小时", quote_time_unknown: "报价时间未知" })[reason] || "来源需要重新核对").join("、") : stale}）`;
    host.append(note);
  }
  const details = document.createElement("details");
  const summary = document.createElement("summary"); summary.textContent = "查看核算明细"; details.append(summary, costingDetails(snapshot)); host.append(details);
}

function initCostingPage() {
  const root = document.querySelector("[data-costing-root]"); if (!root) return;
  const $ = (selector) => root.querySelector(selector);
  const account = $ ("[data-costing-account]"), rowsHost = $("[data-costing-rows]"), status = $("[data-costing-status]"), progress = $("[data-costing-progress]");
  const refresh = $("[data-costing-refresh]"), batch = $("[data-costing-batch]"), selectAll = $("[data-costing-select-all]");
  let rows = [], latestByKey = new Map(), busy = false;
  const keyFor = (subject, scenario = "regular") => `${subject.item_id}::${subject.variation_id || ""}::${scenario}`;
  const subjectFor = (row) => ({ kind: "listing", item_id: String(row.external_listing_id), ...(row.external_member_id ? { variation_id: String(row.external_member_id) } : {}) });
  const setBusy = (value) => {
    busy = value;
    root.querySelectorAll("button,input,select").forEach((control) => { control.disabled = value; });
    if (!value) {
      account.disabled = false; refresh.disabled = false; batch.disabled = !rows.some((row) => row.selected);
      selectAll.disabled = !rows.length;
    }
  };
  const snapshotsFor = (row) => ["regular", "promotion"].map((scenario) => latestByKey.get(keyFor(subjectFor(row), scenario))).filter(Boolean);
  function drawRows() {
    rowsHost.replaceChildren();
    if (!rows.length) { const tr = rowsHost.insertRow(); const td = tr.insertCell(); td.colSpan = 5; td.className = "muted"; td.textContent = "此账号没有可显示的已关联商品。"; batch.disabled = true; selectAll.disabled = true; return; }
    for (const row of rows) {
      const tr = rowsHost.insertRow(); tr.dataset.itemId = String(row.external_listing_id || ""); tr.dataset.variationId = String(row.external_member_id || "");
      const box = document.createElement("input"); box.type = "checkbox"; box.checked = row.selected === true; box.setAttribute("aria-label", `选择 ${String(row.title || row.external_listing_id || "商品")}`); box.addEventListener("change", () => { row.selected = box.checked; setBusy(false); }); tr.insertCell().append(box);
      const label = document.createElement("div"); label.className = "costing-row-title";
      const imageUrl = row.thumbnail || row.channel_inventory?.thumbnail;
      if (typeof imageUrl === "string" && imageUrl) {
        try {
          const image = new URL(imageUrl, window.location.href);
          const safeRemote = image.protocol === "https:" && (image.hostname === "mlstatic.com" || image.hostname.endsWith(".mlstatic.com")) && !image.username && !image.password;
          const safeLocal = image.origin === window.location.origin && image.pathname.startsWith("/static/") && !image.username && !image.password;
          if (safeRemote || safeLocal) { const thumb = document.createElement("img"); thumb.src = image.href; thumb.alt = ""; thumb.loading = "lazy"; thumb.className = "costing-thumbnail"; label.append(thumb); }
        } catch { /* Untrusted catalog image URLs are omitted. */ }
      }
      const title = document.createElement("span"); title.textContent = String(row.title || row.channel_inventory?.title || row.label || row.internal_sku || "已关联商品"); label.append(title);
      const identity = document.createElement("small"); identity.className = "muted"; identity.textContent = [row.external_listing_id, row.external_member_id, row.internal_sku].filter(Boolean).map(String).join(" · "); label.append(document.createElement("br"), identity); tr.insertCell().append(label);
      const priceCell = tr.insertCell(); const price = positiveClp(row.current_price ?? row.price_clp ?? row.channel_inventory?.current_price ?? row.channel_inventory?.price_clp ?? row.channel_inventory?.price);
      const savedPrice = snapshotsFor(row).find((snapshot) => snapshot.scenario === "regular")?.price_clp;
      priceCell.textContent = price ? clp(price) : Number.isInteger(savedPrice) ? `核算售价 ${clp(savedPrice)}` : "核算后显示对应售价";
      const est = tr.insertCell(); est.className = "costing-estimate";
      const snapshots = snapshotsFor(row);
      if (snapshots.length) {
        for (const snapshot of snapshots) {
          const scenarioSection = document.createElement("div");
          const scenarioLabel = document.createElement("small"); scenarioLabel.textContent = snapshot.scenario === "promotion" ? "活动价" : "常规价";
          scenarioSection.append(scenarioLabel);
          const estimate = document.createElement("div"); renderCostingSnapshot(estimate, snapshot); scenarioSection.append(estimate); est.append(scenarioSection);
        }
      } else { est.textContent = row.external_member_id === undefined ? "等待核算；缺少 variation 身份时成本可能未知" : "尚无核算记录"; }
      if (row.costError) { const error = document.createElement("p"); error.className = "costing-warning"; error.textContent = row.costError; est.append(error); }
      const action = tr.insertCell(); const btn = document.createElement("button"); btn.type = "button"; btn.className = "button button-secondary"; btn.textContent = "核算此项";
      btn.disabled = busy; btn.addEventListener("click", () => calculateOne(row, est)); action.append(btn);
    }
    setBusy(busy);
  }
  async function loadCatalog() {
    if (!account.value || busy) return;
    setBusy(true); status.textContent = "正在载入本地关联商品…"; rowsHost.setAttribute("aria-busy", "true");
    try {
      const allRows = []; let cursor = null, pageCount = 0;
      do {
        const url = new URL(`/api/v1/channel/inventory/accounts/${encodeURIComponent(account.value)}/catalog`, window.location.origin);
        url.searchParams.set("limit", "100"); if (cursor) url.searchParams.set("cursor", cursor);
        const data = await costingRequest(url.pathname + url.search);
        if (!Array.isArray(data.rows)) throw new Error("渠道目录格式暂不可用。");
        allRows.push(...data.rows); cursor = data.next_cursor || null; pageCount += 1;
        status.textContent = `已载入 ${allRows.length} 个销售项目${cursor ? "，继续读取…" : "。"}`;
        if (pageCount >= 2000 && cursor) throw new Error("目录达到安全分页上限；请缩小范围后重试。");
      } while (cursor);
      rows = allRows.filter((row) => row.external_listing_id && row.external_member_id !== undefined);
      latestByKey.clear(); drawRows(); status.textContent = `${rows.length} 个精确关联销售项；旧核算结果正在读取。`;
      let latestFailures = 0;
      const itemIds = [...new Set(rows.map((row) => String(row.external_listing_id)))];
      for (let offset = 0; offset < itemIds.length; offset += 200) {
        const ids = itemIds.slice(offset, offset + 200);
        try {
          const latest = await costingRequest(`/api/costing/accounts/${encodeURIComponent(account.value)}/listing-estimates`, { method: "POST", body: { item_ids: ids } });
          const snapshots = Array.isArray(latest) ? latest : Array.isArray(latest?.snapshots) ? latest.snapshots : [];
          for (const item of snapshots) { const subject = item?.subject || {}; if (subject.item_id) latestByKey.set(keyFor(subject, item.scenario || "regular"), item); }
        } catch { latestFailures += ids.length; }
      }
      drawRows();
      if (latestFailures) status.textContent = `商品目录已载入；${latestFailures} 个商品的最近核算暂不可用，仍可单独重试。`;
      else status.textContent = `${rows.length} 个精确关联销售项已载入。`;
    } catch (error) { drawRows(); status.textContent = error.message || "载入失败，请重试。"; }
    finally { rowsHost.removeAttribute("aria-busy"); setBusy(false); }
  }
  async function calculateOne(row, estimate, priceOverride) {
    if (busy || !account.value) return;
    const price = positiveClp(priceOverride ?? row.current_price ?? row.price_clp ?? row.channel_inventory?.current_price ?? row.channel_inventory?.price_clp ?? row.channel_inventory?.price);
    const inputs = { scenario: "regular", ...(price ? { price_clp: price } : {}) };
    setBusy(true); estimate.textContent = "正在核算…"; status.textContent = `正在核算 ${String(row.external_listing_id)}，请等待…`;
    try {
      const snapshot = await costingRequest(COSTING_API.calculations(account.value), { method: "POST", body: { subject: subjectFor(row), inputs, idempotency_key: costingIdempotencyKey() } });
      delete row.costError; latestByKey.set(keyFor(subjectFor(row), snapshot.scenario || "regular"), snapshot); renderCostingSnapshot(estimate, snapshot); status.textContent = `${String(row.external_listing_id)} 核算完成。`;
    } catch (error) { row.costError = `无法核算：${error.message || "来源或费用暂不可用"}`; estimate.textContent = row.costError; status.textContent = "核算失败；其他商品记录未受影响。"; }
    finally { setBusy(false); drawRows(); }
  }
  async function calculateSelected() {
    if (busy) return;
    const selected = rows.filter((row) => row.selected); if (!selected.length) return;
    setBusy(true); let done = 0, failed = 0;
    for (const row of selected) {
      progress.textContent = `正在处理 ${done + failed + 1}/${selected.length}：${String(row.external_listing_id)}`;
      const tr = [...rowsHost.rows].find((node) => node.dataset.itemId === String(row.external_listing_id) && node.dataset.variationId === String(row.external_member_id || ""));
      const host = tr?.cells[3];
      try {
        const price = positiveClp(row.current_price ?? row.price_clp ?? row.channel_inventory?.current_price ?? row.channel_inventory?.price_clp ?? row.channel_inventory?.price);
        const snapshot = await costingRequest(COSTING_API.calculations(account.value), { method: "POST", body: {
          subject: subjectFor(row), inputs: { scenario: "regular", ...(price ? { price_clp: price } : {}) }, idempotency_key: costingIdempotencyKey(),
        } });
        delete row.costError; latestByKey.set(keyFor(subjectFor(row), snapshot.scenario || "regular"), snapshot); if (host) renderCostingSnapshot(host, snapshot); done += 1;
      } catch (error) { failed += 1; row.costError = `此项失败：${error.message || "来源未知"}`; if (host) host.textContent = row.costError; }
    }
    progress.textContent = `已完成 ${done}/${selected.length}${failed ? `，${failed} 项失败` : ""}。`;
    status.textContent = failed ? "部分完成；成功结果已保留，失败项可单独重试。" : "所选商品核算完成。";
    rows.forEach((row) => { row.selected = false; }); selectAll.checked = false; setBusy(false); drawRows();
  }
  async function manualCalculate() {
    const itemId = $("#costing-item-id").value.trim();
    const rawPrice = $("#costing-manual-price").value;
    if (!account.value) { status.textContent = "请先选择渠道账号。"; account.focus(); return; }
    if (!/^MLC[0-9]{1,30}$/.test(itemId)) { status.textContent = "请输入准确的 Mercado Libre Item ID（MLC 后接数字）。"; $("#costing-item-id").focus(); return; }
    if (rawPrice && (!/^\d+$/.test(rawPrice) || Number(rawPrice) < 1 || Number(rawPrice) > 100000000)) { status.textContent = "售价须为 1 至 100,000,000 的 CLP 正整数。"; $("#costing-manual-price").focus(); return; }
    setBusy(true); status.textContent = "正在验证账号归属并核算…";
    try {
      const snapshot = await costingRequest(COSTING_API.calculations(account.value), { method: "POST", body: { subject: { kind: "listing", item_id: itemId }, inputs: { scenario: "regular", ...(rawPrice ? { price_clp: Number(rawPrice) } : {}) }, idempotency_key: costingIdempotencyKey() } });
      status.textContent = `Item ${itemId}：${costingSnapshotLabel(snapshot)}。`;
    } catch (error) { status.textContent = `未能核算 ${itemId}：${error.message || "账号归属未验证或商品来源未知"}`; }
    finally { setBusy(false); }
  }
  refresh.addEventListener("click", loadCatalog); account.addEventListener("change", loadCatalog); batch.addEventListener("click", calculateSelected);
  selectAll.addEventListener("change", () => { rows.forEach((row) => { row.selected = selectAll.checked; }); drawRows(); }); $("[data-costing-manual]").addEventListener("click", manualCalculate);
  costingRequest(COSTING_API.accounts).then((data) => {
    const accounts = Array.isArray(data) ? data : data.accounts || [];
    account.replaceChildren(new Option("选择账号", ""));
    for (const item of accounts) { const key = String(item.channel_account_key || item.account_key || item.key || ""); if (key) account.append(new Option(`${item.display_name || item.label || key} · ${item.channel || "渠道"}`, key)); }
    if (!account.options.length || account.options.length === 1) { status.textContent = "当前没有可访问的渠道账号。"; return; }
    if (account.options.length === 2) { account.selectedIndex = 1; loadCatalog(); }
  }).catch((error) => { account.replaceChildren(new Option("账号载入失败", "")); status.textContent = error.message || "账号载入失败。"; });
}

if (typeof document !== "undefined") initCostingPage();
