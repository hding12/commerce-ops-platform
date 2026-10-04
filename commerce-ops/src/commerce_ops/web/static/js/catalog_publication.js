/* 商品卡片发布摘要与按需渠道只读查询。 */

const cards = [...document.querySelectorAll("[data-catalog-publication]")];
const dialog = document.querySelector("[data-publication-dialog]");

if (cards.length && dialog) {
  const channelNames = { mercado_libre: "美客多", paris: "Paris" };
  const lifecycleNames = {
    active: "本地已发布", paused: "本地已暂停", closed: "本地已关闭", stopped: "本地已停止",
    archived: "本地已归档", external_deleted: "本地标记为渠道已删除", stopping: "本地下架中",
  };
  const statusNames = {
    active: "在线", paused: "暂停", closed: "已关闭", under_review: "审核中",
    inactive: "未激活", not_yet_active: "尚未激活", stopped: "已停止", deleted: "已删除",
  };
  const tabs = dialog.querySelector("[data-publication-tabs]");
  const status = dialog.querySelector("[data-publication-dialog-status]");
  const results = dialog.querySelector("[data-publication-dialog-results]");
  const title = dialog.querySelector("[data-publication-dialog-title]");
  const closeButton = dialog.querySelector("[data-publication-close]");
  const detailLink = dialog.querySelector("[data-publication-detail-link]");
  let selected = null;
  let model = null;
  let summaryChannels = [];
  let controller = null;
  let listController = null;
  let focusReturn = null;
  const historyByListing = new Map();

  const el = (tag, className, content) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined) node.textContent = String(content);
    return node;
  };
  const formatTime = (value) => {
    if (typeof value !== "string" || !Number.isFinite(Date.parse(value))) return "时间未知";
    return new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value));
  };
  const safeChannelUrl = (value, channel) => {
    if (typeof value !== "string") return null;
    try {
      const url = new URL(value);
      const hosts = channel === "mercado_libre" ? ["mercadolibre.cl", "mercadolibre.com"] : channel === "paris" ? ["paris.cl"] : [];
      if (!/^https?:$/.test(url.protocol) || url.username || url.password || !hosts.some((host) => url.hostname === host || url.hostname.endsWith(`.${host}`))) return null;
      return url.href;
    } catch { return null; }
  };
  const accountNames = (channel) => (channel?.accounts || []).map((account) => account.display_name || account.channel_account_key);
  const renderCard = (card, entry) => {
    const statusNode = card.querySelector("[data-publication-status]");
    const channelNode = card.querySelector("[data-publication-channels]");
    statusNode.textContent = entry.state === "published"
      ? "已发布"
      : entry.state === "uncertain"
        ? "发布结果待核实"
        : entry.pending_count > 0 ? `尚未发布 · 待发布 ${entry.pending_count}` : "尚未发布";
    channelNode.replaceChildren();
    for (const channel of entry.channels || []) {
      const accountList = channel.accounts || [];
      const label = accountNames(channel).slice(0, 2).join("、");
      const more = accountList.length > 2 ? ` +${accountList.length - 2}账号` : "";
      const button = el("button", "catalog-publication-channel", `${channelNames[channel.channel] || channel.channel} · ${label}${more}`);
      button.type = "button";
      button.dataset.publicationChannel = channel.channel;
      button.title = accountList.map((account) => `${account.display_name}（${account.channel_account_key}）`).join("、");
      button.setAttribute("aria-label", `查看${channelNames[channel.channel] || channel.channel}发布信息`);
      button.addEventListener("click", () => openDialog(card, channel.channel, button));
      channelNode.append(button);
    }
  };
  const failCard = (card) => {
    card.querySelector("[data-publication-status]").textContent = "发布信息暂不可用";
    card.querySelector("[data-publication-channels]").replaceChildren();
  };
  const cancelRequests = () => {
    controller?.abort();
    listController?.abort();
    controller = null;
    listController = null;
  };
  const showCardChannels = (activeChannel) => {
    tabs.replaceChildren();
    for (const channel of model?.channels || []) {
      const button = el("button", "catalog-publication-tab", channelNames[channel.channel] || channel.channel);
      button.type = "button";
      button.setAttribute("aria-pressed", String(channel.channel === activeChannel));
      button.addEventListener("click", () => selectChannel(channel.channel));
      tabs.append(button);
    }
  };
  const renderListing = (listing, payload, account) => {
    const card = el("article", "catalog-publication-listing");
    const heading = el("h3", "", listing.external_listing_id || "本地 Listing");
    const local = el("span", "badge badge-neutral", listing.external_listing_id
      ? lifecycleNames[listing.lifecycle_status] || "本地已发布"
      : "尚无外部 ID");
    const head = el("div", "catalog-publication-listing-head");
    head.append(heading, local);
    card.append(head);
    if (account) card.append(el("p", "muted", `${account.display_name}（${account.channel_account_key}）`));
    if (!listing.external_listing_id) return card;
    if (!payload || (payload.error && !payload.query?.snapshot)) {
      card.append(el("p", "catalog-publication-note", "无法读取实时信息。请确认渠道只读同步权限后重试。"));
      return card;
    }
    const query = payload.query;
    const snapshot = query?.snapshot;
    if (query?.query_status === "succeeded" && snapshot) {
      card.append(el("p", "catalog-publication-live is-current", `实时读取成功 · ${formatTime(query.queried_at)}`));
      const values = snapshot.values || {};
      const remoteStatus = values.status || values.channel_status || values.item_status;
      if (remoteStatus !== undefined && remoteStatus !== null && remoteStatus !== "") {
        card.append(el("p", "catalog-publication-remote", `渠道状态：${statusNames[remoteStatus] || String(remoteStatus)}`));
      }
      const link = safeChannelUrl(values.permalink || values.url || values.permalink_url, listing.channel);
      if (link) {
        const anchor = el("a", "catalog-publication-official-link", "打开渠道商品");
        anchor.href = link;
        anchor.target = "_blank";
        anchor.rel = "noopener noreferrer";
        card.append(anchor);
      }
    } else if (snapshot) {
      card.append(el("p", "catalog-publication-live is-historical", `实时读取失败；以下为历史快照（${formatTime(snapshot.observed_at)}），不代表当前状态。`));
      const values = snapshot.values || {};
      const remoteStatus = values.status || values.channel_status || values.item_status;
      if (remoteStatus !== undefined && remoteStatus !== null && remoteStatus !== "") {
        card.append(el("p", "catalog-publication-remote", `历史渠道状态：${statusNames[remoteStatus] || String(remoteStatus)}`));
      }
    } else {
      card.append(el("p", "catalog-publication-note", "实时读取失败，没有可用历史快照。"));
    }
    return card;
  };
  const renderSelected = async () => {
    cancelRequests();
    controller = new AbortController();
    const signal = controller.signal;
    const rows = (model?.listings || []).filter((listing) => listing.channel === selected && listing.external_listing_id);
    const accountByKey = new Map((model?.accounts || []).map((account) => [account.channel_account_key, account]));
    results.replaceChildren();
    if (!rows.length) {
      status.textContent = "该渠道没有关联的本地 Listing。";
      return;
    }
    status.textContent = `正在读取 ${rows.length} 条本地记录，并查询已有外部 ID…`;
    const payloads = new Map();
    let cursor = 0;
    const worker = async () => {
      while (cursor < rows.length) {
        const index = cursor++;
        const listing = rows[index];
        if (!listing.external_listing_id) continue;
        try {
          const response = await fetch(`/api/v1/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.listing_key)}`, { signal, cache: "no-store", headers: { Accept: "application/json" } });
          if (!response.ok) throw new Error("request failed");
          const data = (await response.json()).data || {};
          if (signal.aborted) return;
          if (!data.listing || data.listing.listing_key !== listing.listing_key || data.listing.channel !== listing.channel || data.listing.channel_account_key !== listing.channel_account_key || data.listing.product_key !== model.product_key || data.listing.external_listing_id !== listing.external_listing_id) throw new Error("invalid response");
          if (data.query?.snapshot) historyByListing.set(`${listing.channel_account_key}/${listing.listing_key}/${listing.external_listing_id}`, data.query.snapshot);
          payloads.set(index, data);
        } catch (error) {
          if (error?.name === "AbortError") return;
          const key = `${listing.channel_account_key}/${listing.listing_key}/${listing.external_listing_id}`;
          const old = historyByListing.get(key);
          payloads.set(index, old ? { error: true, query: { query_status: "failed", snapshot: old } } : { error: true });
        }
      }
    };
    await Promise.all([worker(), worker(), worker()]);
    if (signal.aborted) return;
    for (let index = 0; index < rows.length; index++) {
      const listing = rows[index];
      results.append(renderListing(listing, payloads.get(index), accountByKey.get(listing.channel_account_key)));
    }
    status.textContent = `已完成${channelNames[selected] || selected}查询；失败与历史快照均有标注。`;
  };
  const selectChannel = (channel) => {
    if (channel === selected) return;
    selected = channel;
    title.textContent = channelNames[channel] || channel;
    showCardChannels(channel);
    renderSelected();
  };
  const loadListings = async (card) => {
    listController?.abort();
    listController = new AbortController();
    const signal = listController.signal;
    try {
      const response = await fetch(`/api/v1/channel/products/${encodeURIComponent(card.dataset.productKey)}/listings`, { signal, cache: "no-store", headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error("request failed");
      const data = (await response.json()).data || {};
      if (signal.aborted || !dialog.open) return;
      if (data.product_key !== card.dataset.productKey || !Array.isArray(data.listings) || !Array.isArray(data.accounts)) throw new Error("invalid response");
      model = data;
      detailLink.href = `/products/${encodeURIComponent(data.product_key)}/channels`;
      const available = new Set((model.listings || []).map((listing) => listing.channel));
      model.channels = summaryChannels.filter((channel) => available.has(channel.channel));
      if (!model.channels.some((channel) => channel.channel === selected)) {
        status.textContent = "该渠道当前没有可查询的外部商品记录。";
        results.replaceChildren();
        return;
      }
      showCardChannels(selected);
      await renderSelected();
    } catch (error) {
      if (error?.name === "AbortError" || signal.aborted) return;
      status.textContent = "无法读取商品关联信息。请稍后重试或打开商品渠道详情。";
      results.replaceChildren();
    }
  };
  const openDialog = (card, channel, trigger) => {
    cancelRequests();
    selected = channel;
    model = null;
    try { summaryChannels = JSON.parse(card.dataset.publicationChannels || "[]"); }
    catch { summaryChannels = []; }
    focusReturn = trigger;
    title.textContent = channelNames[channel] || channel;
    detailLink.href = `/products/${encodeURIComponent(card.dataset.productKey)}/channels`;
    status.textContent = "正在读取商品关联信息…";
    tabs.replaceChildren();
    results.replaceChildren();
    dialog.showModal();
    closeButton.focus();
    loadListings(card);
  };
  closeButton.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", cancelRequests);
  dialog.addEventListener("close", () => {
    cancelRequests();
    focusReturn?.focus();
    focusReturn = null;
  });

  for (const card of cards) {
    card.querySelector("[data-publication-status]").textContent = "正在读取发布信息…";
  }
  fetch("/api/v1/channel/catalog-publications", { cache: "no-store", headers: { Accept: "application/json" } })
    .then((response) => {
      if (!response.ok) throw new Error("request failed");
      return response.json();
    })
    .then((payload) => {
      const products = payload?.data?.products;
      if (!products || typeof products !== "object" || Array.isArray(products)) throw new Error("invalid response");
      const hasProduct = (key) => Object.prototype.hasOwnProperty.call(products, key);
      for (const card of cards) {
        const entry = hasProduct(card.dataset.productKey) ? products[card.dataset.productKey] : { state: "unpublished", pending_count: 0, channels: [] };
        if (!["published", "unpublished", "uncertain"].includes(entry.state) || !Number.isSafeInteger(entry.pending_count) || entry.pending_count < 0 || !Array.isArray(entry.channels)) throw new Error("invalid summary");
      }
      for (const card of cards) {
        const entry = hasProduct(card.dataset.productKey) ? products[card.dataset.productKey] : { state: "unpublished", pending_count: 0, channels: [] };
        renderCard(card, entry);
        card.dataset.publicationChannels = JSON.stringify(entry.channels);
      }
    })
    .catch(() => cards.forEach(failCard));
}
