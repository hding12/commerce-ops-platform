const root = document.querySelector("[data-ads-root]");

if (root) {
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

  const text = (value, fallback = "—") => value === null || value === undefined || value === "" ? fallback : String(value);
  const metric = (record, key) => text(record?.metrics?.[key]);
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
    const details = document.createElement("span");
    details.textContent = `${displayDate(report.date_from)} 至 ${displayDate(report.date_to)} · ${text(report.currency_id, "币种未知")} · 查询时间 ${observedTime(report.observed_at)}`;
    meta.replaceChildren(heading, details);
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
    if (!rows.length) return emptyRow(campaignsBody, 7, "此日期范围内没有广告活动。");
    for (const campaign of rows) {
      const row = document.createElement("tr");
      if (String(campaign.id) === selectedCampaignId) row.classList.add("is-selected");
      const nameCell = document.createElement("td");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "ads-campaign-select";
      button.textContent = text(campaign.name, `活动 ${text(campaign.id)}`);
      button.addEventListener("click", () => {
        selectedCampaignId = String(campaign.id ?? "");
        renderCampaigns(campaignRows);
        void loadReport();
      });
      nameCell.append(button);
      row.append(nameCell);
      cell(row, campaign.status);
      cell(row, `${text(campaign.currency_id, text(currentReport?.currency_id, ""))} ${text(campaign.budget)}`.trim());
      cell(row, campaign.metrics?.roas);
      cell(row, campaign.roas_target);
      cell(row, campaign.metrics?.clicks);
      cell(row, campaign.metrics?.cost);
      campaignsBody.append(row);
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
      line.textContent = `${text(group.name, `广告组 ${text(group.id)}`)} · ${text(group.type)} · ${text(group.status)}`;
      groups.append(line);
    }
  };
  const renderItems = (rows) => {
    items.replaceChildren();
    if (!rows.length) {
      const note = document.createElement("p");
      note.className = "muted";
      note.textContent = "没有商品数据。";
      items.append(note);
      return;
    }
    for (const item of rows) {
      const card = document.createElement("article");
      card.className = "ads-item-card";
      const imageUrl = safeThumbnailUrl(item.thumbnail);
      if (imageUrl) {
        const image = document.createElement("img");
        image.src = imageUrl;
        image.alt = "";
        image.loading = "lazy";
        image.referrerPolicy = "no-referrer";
        card.append(image);
      }
      const copy = document.createElement("div");
      const title = document.createElement("strong");
      title.textContent = text(item.title, `商品 ${text(item.id)}`);
      const details = document.createElement("p");
      details.textContent = `${text(item.status)} · ${text(item.currency_id)} ${text(item.price)}`;
      copy.append(title, details);
      const performance = document.createElement("p");
      performance.className = "ads-item-performance";
      performance.textContent = `曝光 ${metric(item, "prints")} · 点击 ${metric(item, "clicks")} · 花费 ${metric(item, "cost")} · 销售额 ${metric(item, "total_amount")} · ROAS ${metric(item, "roas")}`;
      copy.append(performance);
      card.append(copy);
      items.append(card);
    }
  };
  const renderDaily = (rows) => {
    dailyBody.replaceChildren();
    if (!rows.length) return emptyRow(dailyBody, 6, "没有每日数据。");
    for (const point of rows) {
      const row = document.createElement("tr");
      cell(row, displayDate(point.date));
      cell(row, metric(point, "prints"));
      cell(row, metric(point, "clicks"));
      cell(row, metric(point, "cost"));
      cell(row, metric(point, "total_amount"));
      cell(row, metric(point, "roas"));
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
    const campaign = campaignRows.find((row) => String(row.id) === selectedCampaignId);
    selectedTitle.textContent = campaign ? text(campaign.name, `活动 ${text(campaign.id)}`) : "活动详情";
    selectedHint.textContent = campaign ? "当前数据来自所选活动。" : "从左侧选择一个活动。";
    renderGroups(Array.isArray(report.groups) ? report.groups : []);
    renderItems(Array.isArray(report.items) ? report.items : []);
    renderDaily(Array.isArray(report.daily) ? report.daily : []);
    setStatus(report.message || statusLabel(report.status), report.status === "error" ? "error" : report.status);
  };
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

  const today = new Date();
  const start = new Date(today.getTime() - 6 * 24 * 60 * 60 * 1000);
  dateTo.value = localDate(today);
  dateFrom.value = localDate(start);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    selectedCampaignId = "";
    campaignRows = [];
    void loadReport();
  });
  accountSelect.addEventListener("change", () => {
    selectedCampaignId = "";
    campaignRows = [];
    void loadReport();
  });
  root.querySelectorAll("[data-export]").forEach((button) => {
    button.addEventListener("click", () => void exportReport(button.dataset.export));
  });
  void loadAccounts();
}
