const root = document.querySelector("[data-ads-root]");

if (root) {
  const headerMirror = document.createElement("div");
  headerMirror.className = "ads-sticky-header-mirror";
  headerMirror.setAttribute("aria-hidden", "true");
  headerMirror.hidden = true;
  const mirrorTable = document.createElement("table");
  mirrorTable.className = "ads-table ads-sticky-header-table";
  headerMirror.append(mirrorTable);
  document.body.append(headerMirror);
  let headerFrame = 0;
  let activeHeaderSource = null;
  const clearHeaderMirror = () => {
    headerMirror.hidden = true;
    activeHeaderSource = null;
    if (headerFrame) cancelAnimationFrame(headerFrame);
    headerFrame = 0;
  };
  const headerTables = () => [...root.querySelectorAll(".table-scroll > .ads-table")];
  const refreshHeaderMirror = () => {
    headerFrame = 0;
    const sources = headerTables().filter((table) => table.getClientRects().length && !table.closest("[hidden]"));
    const source = sources.find((table) => {
      const header = table.tHead;
      const scroller = table.closest(".table-scroll");
      if (!header || !scroller) return false;
      const headerRect = header.getBoundingClientRect();
      const tableRect = table.getBoundingClientRect();
      const scrollRect = scroller.getBoundingClientRect();
      return headerRect.top < 0 && tableRect.bottom > 0 && scrollRect.bottom > 0 && scrollRect.top < window.innerHeight;
    });
    if (!source) {
      clearHeaderMirror();
      return;
    }

    const scroller = source.closest(".table-scroll");
    const header = source.tHead;
    const scrollRect = scroller.getBoundingClientRect();
    const sourceRect = source.getBoundingClientRect();
    const sourceCells = [...header.rows[0].cells];
    const widths = sourceCells.map((cell) => cell.getBoundingClientRect().width);
    if (activeHeaderSource !== source) {
      mirrorTable.className = `${source.className} ads-sticky-header-table`;
      mirrorTable.replaceChildren(header.cloneNode(true));
      activeHeaderSource = source;
    }
    const mirrorCells = [...mirrorTable.rows[0].cells];
    mirrorTable.style.width = `${sourceRect.width}px`;
    mirrorTable.style.minWidth = `${sourceRect.width}px`;
    mirrorTable.style.maxWidth = `${sourceRect.width}px`;
    mirrorCells.forEach((cell, index) => {
      const width = widths[index] || 0;
      cell.style.boxSizing = "border-box";
      cell.style.width = `${width}px`;
      cell.style.minWidth = `${width}px`;
      cell.style.maxWidth = `${width}px`;
    });
    const headerHeight = header.getBoundingClientRect().height;
    headerMirror.style.left = `${scrollRect.left + scroller.clientLeft}px`;
    headerMirror.style.top = `${Math.min(0, sourceRect.bottom - headerHeight)}px`;
    headerMirror.style.width = `${scroller.clientWidth}px`;
    headerMirror.style.height = `${headerHeight}px`;
    mirrorTable.style.transform = `translateX(${-scroller.scrollLeft}px)`;
    headerMirror.hidden = false;
  };
  const scheduleHeaderRefresh = () => {
    if (!headerFrame) headerFrame = requestAnimationFrame(refreshHeaderMirror);
  };
  window.addEventListener("scroll", scheduleHeaderRefresh, { passive: true });
  window.addEventListener("resize", scheduleHeaderRefresh, { passive: true });
  root.addEventListener("scroll", scheduleHeaderRefresh, true);
  const headerResizeObserver = new ResizeObserver(scheduleHeaderRefresh);
  headerTables().forEach((table) => {
    headerResizeObserver.observe(table);
    headerResizeObserver.observe(table.closest(".table-scroll"));
  });
  const headerMutationObserver = new MutationObserver(scheduleHeaderRefresh);
  headerMutationObserver.observe(root, { subtree: true, childList: true, attributes: true, attributeFilter: ["hidden", "open"] });

  const form = root.querySelector("[data-ads-filters]");
  const accountSelect = root.querySelector("[data-account-select]");
  const dateFrom = root.querySelector("[data-date-from]");
  const dateTo = root.querySelector("[data-date-to]");
  const status = root.querySelector("[data-status]");
  const reportSection = root.querySelector("[data-report]");
  const meta = root.querySelector("[data-report-meta]");
  const campaignsBody = root.querySelector("[data-campaigns]");
  const groups = root.querySelector("[data-groups]");
  const items = root.querySelector("[data-items]");
  const dailyBody = root.querySelector("[data-daily]");
  const selectedTitle = root.querySelector("[data-selected-title]");
  const selectedHint = root.querySelector("[data-selected-hint]");
  let selectedCampaignId = "";
  let currentReport = null;
  let campaignRows = [];
  let reportSequence = 0;
  let snapshotController = null;

  const text = (value, fallback = "—") => value === null || value === undefined || value === "" ? fallback : String(value);
  // Group digits without rounding or converting API decimal strings.
  const numberText = (value) => text(value).replace(/^(-?)(\d+)(\.\d+)?$/, (_, sign, integer, fraction = "") => sign + integer.replace(/\B(?=(\d{3})+(?!\d))/g, ",") + fraction);
  const metric = (record, key) => numberText(record?.metrics?.[key]);
  const fact = (label, value) => {
    const pair = document.createElement("span");
    pair.className = "ads-fact";
    const name = document.createElement("span");
    name.className = "ads-fact-label";
    name.textContent = label;
    const content = document.createElement("span");
    content.className = "ads-fact-value";
    content.textContent = text(value);
    pair.append(name, content);
    return pair;
  };
  const stateBadge = (value) => {
    const badge = document.createElement("span");
    badge.className = "ads-status-badge";
    const state = String(value || "").toLowerCase();
    badge.textContent = ({active: "启用", paused: "暂停", inactive: "未启用", deleted: "已删除"})[state] || text(value);
    badge.dataset.state = state === "active" ? "active" : "neutral";
    badge.title = text(value);
    return badge;
  };
  const rawValue = (value) => value === null || value === undefined || value === "" ? "—" : typeof value === "object" ? JSON.stringify(value) : String(value);
  const apiMetricKeys = [
    "clicks", "prints", "cost", "cpc", "ctr", "direct_amount", "indirect_amount", "total_amount",
    "direct_units_quantity", "indirect_units_quantity", "units_quantity", "direct_items_quantity",
    "indirect_items_quantity", "advertising_items_quantity", "organic_units_quantity", "organic_units_amount",
    "organic_items_quantity", "acos", "tacos", "sov", "cvr", "roas",
  ];
  const metricLabels = {
    clicks: "点击", prints: "曝光", cost: "花费", cpc: "单次点击成本", ctr: "点击率",
    direct_amount: "直接销售额", indirect_amount: "间接销售额", total_amount: "总销售额",
    direct_units_quantity: "直接 units 数量", indirect_units_quantity: "间接 units 数量", units_quantity: "总 units 数量",
    direct_items_quantity: "直接 items 数量", indirect_items_quantity: "间接 items 数量",
    advertising_items_quantity: "广告 items 数量", organic_units_quantity: "自然 units 数量",
    organic_units_amount: "自然 units 金额", organic_items_quantity: "自然 items 数量",
    acos: "ACOS", tacos: "TACOS", sov: "SOV", cvr: "转化率", roas: "ROAS",
  };
  const healthKeys = ["impression_share", "top_impression_share", "lost_impression_share_by_budget", "lost_impression_share_by_ad_rank", "acos_benchmark"];
  const healthLabels = {
    impression_share: "曝光份额", top_impression_share: "顶部曝光份额",
    lost_impression_share_by_budget: "预算损失", lost_impression_share_by_ad_rank: "排名损失",
    acos_benchmark: "ACOS 基准",
  };
  const metricEntries = (metrics) => {
    const source = metrics && typeof metrics === "object" ? metrics : {};
    return [...apiMetricKeys.map((key) => [key, source[key]]), ...Object.entries(source).filter(([key]) => !apiMetricKeys.includes(key))];
  };
  const appendMetricDetails = (parent, metrics, label = "查看全部指标") => {
    const details = document.createElement("details");
    details.className = "ads-metric-details";
    const summary = document.createElement("summary");
    summary.textContent = label;
    details.append(summary);
    const list = document.createElement("dl");
    list.tabIndex = 0;
    list.setAttribute("aria-label", "完整指标明细");
    for (const [key, value] of metricEntries(metrics)) {
      const term = document.createElement("dt");
      term.textContent = metricLabels[key] || key;
      term.title = key;
      const description = document.createElement("dd");
      description.textContent = numberText(rawValue(value));
      list.append(term, description);
    }
    if (!list.children.length) {
      const note = document.createElement("p");
      note.className = "muted";
      note.textContent = "暂无指标。";
      details.append(note);
    } else details.append(list);
    parent.append(details);
  };
  const setStatus = (message, tone = "info") => {
    status.textContent = message;
    status.dataset.tone = tone;
  };
  const cell = (row, value, className = "") => {
    const node = document.createElement("td");
    node.textContent = text(value);
    if (className) node.className = className;
    row.append(node);
    return node;
  };
  const emptyRow = (body, columns, message) => {
    const row = document.createElement("tr");
    const node = document.createElement("td");
    node.colSpan = columns;
    node.className = "ads-empty-cell";
    node.textContent = message;
    row.append(node);
    body.replaceChildren(row);
  };
  const localDate = (date) => {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "America/Santiago", year: "numeric", month: "2-digit", day: "2-digit",
    }).formatToParts(date);
    const values = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
    return `${values.year}-${values.month}-${values.day}`;
  };
  const displayDate = (date) => {
    const [year, month, day] = String(date || "").split("-");
    return year && month && day ? `${day}/${month}/${year}` : text(date);
  };
  const observedTime = (value) => {
    if (value === null || value === undefined || value === "") return "未知";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "未知" : new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "medium",
    }).format(date) + "（北京时间）";
  };
  const safeThumbnailUrl = (candidate) => {
    if (typeof candidate !== "string" || candidate.length > 2048) return null;
    try {
      const url = new URL(candidate);
      const host = url.hostname.toLowerCase();
      if (url.protocol !== "https:" || url.username || url.password || url.port) return null;
      if (!(host === "mlstatic.com" || host.endsWith(".mlstatic.com"))) return null;
      return url.href;
    } catch {
      return null;
    }
  };
  const currentFilters = () => ({
    account_key: accountSelect.value,
    date_from: dateFrom.value,
    date_to: dateTo.value,
    ...(selectedCampaignId ? { campaign_id: selectedCampaignId } : {}),
  });
  const assertFilters = () => {
    if (!accountSelect.value) throw new Error("请选择广告账号。");
    if (!dateFrom.value || !dateTo.value || dateFrom.value > dateTo.value) throw new Error("请检查日期范围。");
  };
  const statusLabel = (value) => ({
    fresh: "本次查询成功", stale: "历史快照（本次查询失败）", partial: "部分数据",
    error: "查询失败",
  }[value] || "查询状态未知");
  const updateMeta = (report) => {
    const heading = document.createElement("strong");
    heading.textContent = statusLabel(report.status);
    heading.className = `ads-state ads-state-${text(report.status, "unknown")}`;
    meta.replaceChildren(heading,
      fact("统计日期", `${displayDate(report.date_from)} — ${displayDate(report.date_to)}`),
      fact("币种", report.currency_id), fact("查询时间", observedTime(report.observed_at)));
    if (report.message) {
      const message = document.createElement("p");
      message.textContent = report.message;
      meta.append(message);
    }
    for (const warning of Array.isArray(report.warnings) ? report.warnings : []) {
      const note = document.createElement("p");
      note.textContent = text(warning);
      meta.append(note);
    }
  };
  const renderCampaigns = (rows) => {
    campaignsBody.replaceChildren();
    if (!rows.length) return emptyRow(campaignsBody, 8, "此日期范围内没有广告活动。");
    const ordered = [...rows].sort((a, b) => {
      const left = Date.parse(a.date_created || "");
      const right = Date.parse(b.date_created || "");
      const validLeft = Number.isFinite(left);
      const validRight = Number.isFinite(right);
      if (validLeft !== validRight) return validLeft ? -1 : 1;
      if (validLeft && left !== right) return right - left;
      const leftId = String(a.id ?? "");
      const rightId = String(b.id ?? "");
      return leftId < rightId ? -1 : leftId > rightId ? 1 : 0;
    });
    for (const campaign of ordered) {
      const row = document.createElement("tr");
      if (String(campaign.id) === selectedCampaignId) row.classList.add("is-selected");
      const nameCell = document.createElement("td");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "ads-campaign-select";
      button.dataset.campaignId = String(campaign.id ?? "");
      button.textContent = text(campaign.name, `活动 ${text(campaign.id)}`);
      button.addEventListener("click", () => {
        cancelSnapshot();
        selectedCampaignId = String(campaign.id ?? "");
        renderCampaigns(campaignRows);
        showDetail(campaign);
        void loadDetail();
      });
      const identity = document.createElement("div");
      identity.className = "ads-campaign-identity";
      identity.append(button);
      identity.append(stateBadge(campaign.status));
      identity.append(fact("日预算", `${text(campaign.currency_id, text(currentReport?.currency_id, ""))} ${numberText(campaign.budget)}`));
      const created = fact("创建时间", observedTime(campaign.date_created));
      created.classList.add("ads-created-at");
      identity.append(created);
      nameCell.append(identity);
      row.append(nameCell);
      cell(row, numberText(campaign.metrics?.prints), "ads-number");
      cell(row, numberText(campaign.metrics?.clicks), "ads-number");
      cell(row, numberText(campaign.metrics?.cost), "ads-number");
      cell(row, numberText(campaign.metrics?.total_amount), "ads-number");
      cell(row, numberText(campaign.metrics?.roas), "ads-number");
      cell(row, numberText(campaign.roas_target), "ads-number");
      const actionsCell = document.createElement("td");
      const view = document.createElement("button");
      view.type = "button";
      view.className = "button button-secondary ads-view-campaign";
      view.textContent = "查看商品";
      view.addEventListener("click", () => button.click());
      const metricsCell = document.createElement("div");
      appendMetricDetails(metricsCell, campaign.metrics);
      actionsCell.append(view, metricsCell);
      row.append(actionsCell);
      campaignsBody.append(row);

      const healthRow = document.createElement("tr");
      healthRow.className = "ads-health-row";
      if (String(campaign.id) === selectedCampaignId) healthRow.classList.add("is-selected");
      const healthCell = document.createElement("td");
      healthCell.colSpan = 8;
      const healthList = document.createElement("dl");
      healthList.className = "ads-health-list";
      for (const key of healthKeys) {
        const metricItem = document.createElement("div");
        metricItem.className = "ads-health-metric";
        const term = document.createElement("dt");
        term.textContent = healthLabels[key];
        term.title = key;
        const value = document.createElement("dd");
        value.textContent = rawValue(campaign?.health?.[key]);
        value.title = "API 原值；未换算或添加百分号。";
        metricItem.append(term, value);
        healthList.append(metricItem);
      }
      const healthHeading = document.createElement("span");
      healthHeading.className = "ads-health-heading";
      healthHeading.textContent = "健康指标";
      healthCell.append(healthHeading, healthList);
      healthRow.append(healthCell);
      campaignsBody.append(healthRow);
    }
  };
  const renderGroups = (rows) => {
    groups.replaceChildren();
    if (!rows.length) {
      const note = document.createElement("p");
      note.className = "muted";
      note.textContent = "没有广告组数据。";
      groups.append(note);
      return;
    }
    for (const group of rows) {
      const line = document.createElement("p");
      line.className = "ads-record-line";
      const name = document.createElement("strong");
      name.textContent = text(group.name, `广告组 ${text(group.id)}`);
      line.append(name, stateBadge(group.status), fact("类型", group.type));
      groups.append(line);
    }
  };
  const renderItems = (rows) => {
    items.replaceChildren();
    if (!rows.length) return emptyRow(items, 7, "没有商品数据。");
    for (const item of rows) {
      const card = document.createElement("tr");
      card.className = "ads-item-card";
      const imageUrl = safeThumbnailUrl(item.thumbnail);
      const copy = document.createElement("td");
      const itemTitle = document.createElement("span");
      itemTitle.className = "ads-item-title";
      if (imageUrl) {
        const image = document.createElement("img");
        image.src = imageUrl;
        image.alt = "";
        image.loading = "lazy";
        image.referrerPolicy = "no-referrer";
        itemTitle.append(image);
      }
      const title = document.createElement("strong");
      title.textContent = text(item.title, `商品 ${text(item.id)}`);
      itemTitle.append(title);
      copy.append(itemTitle);
      const itemInfo = document.createElement("span");
      itemInfo.className = "ads-item-info";
      itemInfo.append(stateBadge(item.status), fact("售价", `${text(item.currency_id)} ${numberText(item.price)}`));
      copy.append(itemInfo);
      card.append(copy);
      for (const key of ["prints", "clicks", "cost", "total_amount", "roas"]) {
        const value = document.createElement("td");
        value.textContent = metric(item, key);
        value.className = "ads-number";
        card.append(value);
      }
      const metricsCell = document.createElement("td");
      appendMetricDetails(metricsCell, item.metrics);
      card.append(metricsCell);
      items.append(card);
    }
  };
  const renderDaily = (rows) => {
    dailyBody.replaceChildren();
    if (!rows.length) return emptyRow(dailyBody, 7, "没有每日数据。");
    for (const point of rows) {
      const row = document.createElement("tr");
      cell(row, displayDate(point.date));
      cell(row, metric(point, "prints"));
      cell(row, metric(point, "clicks"));
      cell(row, metric(point, "cost"));
      cell(row, metric(point, "total_amount"));
      cell(row, metric(point, "roas"));
      const metricsCell = document.createElement("td");
      appendMetricDetails(metricsCell, point.metrics);
      row.append(metricsCell);
      dailyBody.append(row);
    }
  };
  const renderReport = (report) => {
    currentReport = report;
    const incomingCampaigns = Array.isArray(report.campaigns) ? report.campaigns : [];
    if (!selectedCampaignId) campaignRows = incomingCampaigns;
    else campaignRows = campaignRows.map((row) => incomingCampaigns.find((incoming) => String(incoming.id) === String(row.id)) || row);
    reportSection.hidden = false;
    updateMeta(report);
    root.querySelectorAll("[data-export]").forEach((button) => {
      button.disabled = report.status === "error" || (button.dataset.export !== "campaigns" && !selectedCampaignId);
    });
    renderCampaigns(campaignRows);
    if (selectedCampaignId && detailSection.hidden === false) renderDetailData(report);
    if (report.status === "error") setStatus("广告报表查询失败，请查看报表说明。", "error");
    else setStatus("");
  };
  const renderDetailData = (report) => {
    renderGroups(Array.isArray(report.groups) ? report.groups : []);
    renderItems(Array.isArray(report.items) ? report.items : []);
    renderDaily(Array.isArray(report.daily) ? report.daily : []);
  };
  const detailSection = root.querySelector("[data-detail]");
  const detailStatus = root.querySelector("[data-detail-status]");
  const showDetail = (campaign) => {
    clearHeaderMirror();
    detailSection.hidden = false;
    detailSection.setAttribute("aria-busy", "true");
    selectedTitle.textContent = text(campaign.name, `活动 ${text(campaign.id)}`);
    selectedHint.textContent = "正在载入所选活动数据…";
    detailStatus.textContent = "正在载入活动详情…";
    delete detailStatus.dataset.tone;
    for (const panel of root.querySelectorAll("[data-view-panel]")) panel.hidden = panel.dataset.viewPanel !== "items";
    root.querySelectorAll("[data-detail-view]").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.detailView === "items")));
    items.replaceChildren();
    dailyBody.replaceChildren();
    groups.replaceChildren();
    requestAnimationFrame(() => { selectedTitle.focus({ preventScroll: true }); detailSection.scrollIntoView({ behavior: "smooth", block: "start" }); });
  };
  async function loadDetail() {
    const sequence = ++reportSequence;
    try {
      assertFilters();
      const params = new URLSearchParams(currentFilters());
      const response = await fetch(`/api/ads/report?${params}`, { headers: { Accept: "application/json" } });
      if (sequence !== reportSequence) return;
      if (!response.ok) throw new Error("活动详情暂时无法载入，请稍后重试。");
      const payload = await response.json();
      if (sequence !== reportSequence) return;
      if (!payload || typeof payload.data !== "object" || !payload.data) throw new Error("活动详情返回格式无法识别。");
      const report = payload.data;
      renderDetailData(report);
      detailSection.setAttribute("aria-busy", "false");
      const detailMessages = [report.message || "已载入所选活动详情。", `数据时间 ${observedTime(report.observed_at)}`];
      for (const warning of Array.isArray(report.warnings) ? report.warnings : []) detailMessages.push(text(warning));
      detailStatus.replaceChildren(...detailMessages.map((message) => {
        const line = document.createElement("span");
        line.className = "ads-detail-note";
        line.textContent = message;
        return line;
      }));
      if (report.status === "error") detailStatus.dataset.tone = "error";
      else if (report.status === "partial" || report.status === "stale") detailStatus.dataset.tone = report.status;
      else delete detailStatus.dataset.tone;
      selectedHint.textContent = `${displayDate(report.date_from)} 至 ${displayDate(report.date_to)} · ${statusLabel(report.status)}`;
      root.querySelectorAll("[data-export]").forEach((button) => { button.disabled = report.status === "error" || (button.dataset.export !== "campaigns" && !selectedCampaignId); });
    } catch (error) {
      if (sequence !== reportSequence) return;
      detailSection.setAttribute("aria-busy", "false");
      detailStatus.textContent = error.message || "活动详情查询失败。";
      detailStatus.dataset.tone = "error";
      selectedHint.textContent = "详情查询失败；活动概览仍可查看。";
    }
  }
  async function loadReport() {
    const sequence = ++reportSequence;
    try {
      assertFilters();
      currentReport = null;
      reportSection.hidden = true;
      setStatus("正在查询广告报表…");
      const params = new URLSearchParams(currentFilters());
      const response = await fetch(`/api/ads/report?${params}`, { headers: { Accept: "application/json" } });
      if (sequence !== reportSequence) return;
      if (!response.ok) throw new Error("广告报表暂时无法载入，请稍后重试。");
      const payload = await response.json();
      if (sequence !== reportSequence) return;
      if (!payload || typeof payload.data !== "object" || !payload.data) throw new Error("广告报表返回格式无法识别。");
      renderReport(payload.data);
    } catch (error) {
      if (sequence !== reportSequence) return;
      setStatus(error.message || "广告报表查询失败。", "error");
      reportSection.hidden = true;
    }
  }
  async function loadAccounts() {
    try {
      const response = await fetch("/api/ads/accounts", { headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error("广告账号暂时无法载入，请刷新后重试。");
      const payload = await response.json();
      const rows = Array.isArray(payload?.data) ? payload.data : [];
      accountSelect.replaceChildren();
      for (const account of rows) {
        const option = document.createElement("option");
        option.value = String(account.channel_account_key ?? "");
        option.textContent = text(account.display_name, option.value);
        accountSelect.append(option);
      }
      if (!rows.length) {
        const option = document.createElement("option");
        option.value = "";
        option.textContent = "没有可读取的广告账号";
        accountSelect.append(option);
        setStatus("当前用户没有已授权的 Mercado Libre 广告账号。", "empty");
        return;
      }
      await loadReport();
    } catch (error) {
      setStatus(error.message || "广告账号查询失败。", "error");
      accountSelect.replaceChildren();
    }
  }
  async function exportReport(kind) {
    try {
      assertFilters();
      const params = new URLSearchParams({ ...currentFilters(), kind });
      const response = await fetch(`/api/ads/export?${params}`, { headers: { Accept: "text/csv" } });
      if (!response.ok) throw new Error("CSV 导出失败，请先确认查询结果可用。");
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `ads-${kind}.csv`;
      anchor.click();
      URL.revokeObjectURL(url);
      setStatus("CSV 已下载；完整性和数据时间请查看文件内的报表说明。", "success");
    } catch (error) {
      setStatus(error.message || "CSV 导出失败。", "error");
    }
  }

  const cancelSnapshot = () => {
    if (snapshotController) snapshotController.abort();
    snapshotController = null;
    const cancelButton = root.querySelector("[data-cancel-snapshot]");
    const exportButton = root.querySelector("[data-export-snapshot]");
    if (cancelButton) cancelButton.hidden = true;
    if (exportButton) exportButton.disabled = false;
  };
  async function exportSnapshot() {
    cancelSnapshot();
    const controller = new AbortController();
    snapshotController = controller;
    const exportButton = root.querySelector("[data-export-snapshot]");
    const cancelButton = root.querySelector("[data-cancel-snapshot]");
    exportButton.disabled = true;
    cancelButton.hidden = false;
    try {
      assertFilters();
      const params = new URLSearchParams({ account_key: accountSelect.value, date_from: dateFrom.value, date_to: dateTo.value });
      const response = await fetch(`/api/ads/export-snapshot?${params}`, { headers: { Accept: "application/x-ndjson" }, signal: controller.signal });
      if (!response.ok || !response.body) throw new Error("完整 JSON 导出暂时无法开始，请稍后重试。");
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let completedSnapshot = null;
      let streamError = "";
      const consume = (line) => {
        if (!line.trim()) return;
        let event;
        try { event = JSON.parse(line); } catch { throw new Error("导出响应格式无法识别，未生成文件。"); }
        if (event.type === "progress") {
          const message = text(event.message, "正在导出");
          setStatus(`${message} · 已发起 ${text(event.requests, "…")} 个请求…`);
        }
        else if (event.type === "complete") completedSnapshot = event.snapshot;
        else if (event.type === "error") streamError = text(event.message, "导出失败。");
      };
      while (true) {
        const { value, done } = await reader.read();
        if (controller.signal.aborted) throw new DOMException("Aborted", "AbortError");
        buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";
        for (const line of lines) consume(line);
        if (done) break;
      }
      if (buffer.trim()) consume(buffer);
      if (streamError) throw new Error(streamError);
      if (!completedSnapshot || typeof completedSnapshot !== "object") throw new Error("导出未完整结束，未生成文件。");
      if (String(completedSnapshot.status || "").toLowerCase() === "failed") throw new Error(text(completedSnapshot.message, "完整 JSON 导出失败，未生成文件。"));
      const blob = new Blob([JSON.stringify(completedSnapshot, null, 2)], { type: "application/json;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `ads-snapshot-${dateFrom.value}-${dateTo.value}.json`;
      anchor.click();
      URL.revokeObjectURL(url);
      const partial = /^partial(?:_|-|$)/i.test(String(completedSnapshot.status || "")) || (Array.isArray(completedSnapshot.warnings) && completedSnapshot.warnings.length > 0);
      setStatus(partial ? "完整 JSON 已下载，但数据包含部分结果；请查看文件中的警告。" : "完整 JSON 已下载。", partial ? "partial" : "success");
    } catch (error) {
      if (snapshotController === controller) {
        if (error.name === "AbortError") setStatus("完整 JSON 导出已取消。", "info");
        else setStatus(error.message || "完整 JSON 导出失败，未生成文件。", "error");
      }
    } finally {
      if (snapshotController === controller) cancelSnapshot();
    }
  }

  const shiftDate = (date, days) => {
    const [year, month, day] = date.split("-").map(Number);
    const shifted = new Date(Date.UTC(year, month - 1, day + days));
    return `${shifted.getUTCFullYear()}-${String(shifted.getUTCMonth() + 1).padStart(2, "0")}-${String(shifted.getUTCDate()).padStart(2, "0")}`;
  };
  const yesterday = shiftDate(localDate(new Date()), -1);
  dateTo.value = yesterday;
  dateFrom.value = shiftDate(yesterday, -13);
  const invalidateSnapshot = () => {
    clearHeaderMirror();
    cancelSnapshot();
    reportSequence += 1;
    currentReport = null;
    selectedCampaignId = "";
    detailSection.hidden = true;
    detailSection.setAttribute("aria-busy", "false");
    items.replaceChildren();
    dailyBody.replaceChildren();
    groups.replaceChildren();
    detailStatus.textContent = "";
    delete detailStatus.dataset.tone;
    reportSection.hidden = true;
  };
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    invalidateSnapshot();
    selectedCampaignId = "";
    campaignRows = [];
    void loadReport();
  });
  accountSelect.addEventListener("change", () => {
    invalidateSnapshot();
    selectedCampaignId = "";
    campaignRows = [];
    void loadReport();
  });
  root.querySelectorAll("[data-export]").forEach((button) => {
    button.addEventListener("click", () => void exportReport(button.dataset.export));
  });
  dateFrom.addEventListener("input", invalidateSnapshot);
  dateTo.addEventListener("input", invalidateSnapshot);
  root.querySelector("[data-export-snapshot]").addEventListener("click", () => void exportSnapshot());
  root.querySelector("[data-cancel-snapshot]").addEventListener("click", () => {
    cancelSnapshot();
    setStatus("完整 JSON 导出已取消。", "info");
  });
  root.querySelectorAll("[data-detail-view]").forEach((button) => {
    button.addEventListener("click", () => {
      clearHeaderMirror();
      for (const panel of root.querySelectorAll("[data-view-panel]")) panel.hidden = panel.dataset.viewPanel !== button.dataset.detailView;
      root.querySelectorAll("[data-detail-view]").forEach((tab) => tab.setAttribute("aria-pressed", String(tab === button)));
    });
  });
  root.querySelector("[data-return-campaign]").addEventListener("click", () => {
    clearHeaderMirror();
    reportSequence += 1;
    const focusId = selectedCampaignId;
    selectedCampaignId = "";
    detailSection.hidden = true;
    renderCampaigns(campaignRows);
    root.querySelectorAll("[data-export]").forEach((button) => {
      button.disabled = currentReport?.status === "error" || (button.dataset.export !== "campaigns" && !selectedCampaignId);
    });
    const target = [...campaignsBody.querySelectorAll(".ads-campaign-select")].find((button) => button.dataset.campaignId === focusId);
    if (target) {
      target.focus({ preventScroll: true });
      target.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  });
  void loadAccounts();
}
