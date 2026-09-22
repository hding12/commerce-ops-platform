/* 商品工作台 · 渠道链接与状态（只读；不依赖 channel.js）。 */

const root = document.querySelector("[data-product-channels]");
if (root) {
  const productKey = document.querySelector("[data-product-detail]")?.dataset.productKey;
  const tabs = root.querySelector("[data-channel-tabs]");
  const status = root.querySelector("[data-channel-status]");
  const results = root.querySelector("[data-channel-results]");
  const channelNames = { mercado_libre: "美客多", paris: "Paris" };
  const statusNames = {
    active: "在线", paused: "暂停", closed: "已关闭", under_review: "审核中",
    inactive: "未激活", not_yet_active: "尚未激活", stopped: "已停止", deleted: "已删除",
  };
  const lifecycleNames = {
    active: "本地已发布", stopping: "本地下架中", stopped: "本地已停用",
    archived: "本地已归档", external_deleted: "渠道已删除",
  };
  const officialHosts = {
    mercado_libre: ["mercadolibre.cl", "mercadolibre.com"],
    paris: ["paris.cl"],
  };
  let model = { listings: [], accounts: [] };
  let selectedChannel = null;
  let controller = null;
  let entered = false;
  const historyByListing = new Map();

  const text = (value, fallback = "—") => {
    const node = document.createTextNode(value === null || value === undefined || value === "" ? fallback : String(value));
    return node;
  };
  const addText = (node, label, value, fallback) => {
    node.append(document.createTextNode(label), text(value, fallback));
  };
  const safeUrl = (value, channel) => {
    if (typeof value !== "string" || !/^https?:$/i.test((() => { try { return new URL(value).protocol; } catch { return ""; } })())) return null;
    try {
      const url = new URL(value);
      if (url.username || url.password || !officialHosts[channel]?.some((host) => url.hostname === host || url.hostname.endsWith(`.${host}`))) return null;
      return url.href;
    } catch { return null; }
  };
  const valueOf = (values, names) => {
    for (const name of names) if (Object.prototype.hasOwnProperty.call(values || {}, name)) return values[name];
    return null;
  };
  const statusText = (value) => value === null || value === undefined || value === "" ? "未知" : (statusNames[value] ? `${statusNames[value]}（${value}）` : `未知（${value}）`);
  const subStatusNames = {
    out_of_stock: "缺货", paused_by_seller: "卖家暂停", waiting_for_patch: "等待修复",
    forbidden: "受限", held: "暂存", picture_download_pending: "等待下载图片",
    picture_downloading_pending: "等待图片下载", pending_documentation: "等待资料",
  };
  const tokenText = (value) => value === null || value === undefined || value === "" ? "未知" : String(value).split(",").map((token) => token.trim()).filter(Boolean).map((token) => `${subStatusNames[token] || "未知"}（${token}）`).join("，") || "未知";
  const formatTime = (value) => value ? String(value).replace("T", " ").replace("+00:00", " UTC") : "—";
  const dlItem = (label, value, cls = "") => {
    const wrap = document.createElement("div");
    wrap.className = "product-channel-fact";
    const dt = document.createElement("dt"); dt.textContent = label;
    const dd = document.createElement("dd"); dd.className = cls; dd.append(text(value));
    wrap.append(dt, dd); return wrap;
  };
  const snapshotValues = (query) => query?.snapshot?.values || {};
  const memberValue = (values, member, listing, field, fallbackNames) => {
    if (member.external_variant_id) {
      const key = `variation.${member.external_variant_id}.${field}`;
      if (Object.prototype.hasOwnProperty.call(values, key)) return values[key];
      return null;
    }
    return listing.members?.length === 1 && fallbackNames ? valueOf(values, fallbackNames) : null;
  };
  const makeLink = (url, channel) => {
    const href = safeUrl(url, channel);
    if (!href) return null;
    const link = document.createElement("a");
    link.href = href; link.target = "_blank"; link.rel = "noopener noreferrer"; link.textContent = "打开渠道链接";
    return link;
  };
  const renderMember = (member, query, listing) => {
    const values = snapshotValues(query);
    const row = document.createElement("li"); row.className = "product-channel-member";
    const identity = document.createElement("div"); identity.className = "product-channel-member-identity";
    addText(identity, "SKU ", member.internal_sku); identity.append(document.createTextNode(" · "));
    addText(identity, "变体 ", member.variant_key); identity.append(document.createElement("br"));
    addText(identity, "external_variant_id ", member.external_variant_id);
    const facts = document.createElement("dl"); facts.className = "product-channel-member-facts";
    facts.append(dlItem("seller_sku", memberValue(values, member, listing, "seller_sku", null) || member.seller_sku || member.internal_sku), dlItem("价格", memberValue(values, member, listing, "price", ["price", "price_clp"])), dlItem("可售数量", memberValue(values, member, listing, "available_quantity", ["available_quantity", "available_units", "quantity"])), dlItem("已售", memberValue(values, member, listing, "sold_quantity", ["sold_quantity"])));
    const note = document.createElement("p"); note.className = "muted product-channel-member-note";
    if (listing.listing_mode === "one_listing_with_variations") note.textContent = "传统变体继承 Listing 渠道状态；成员数据按 external_variant_id 对应。";
    row.append(identity, facts, note); return row;
  };
  const renderListing = (listing, payload) => {
    const query = payload?.query || null;
    const card = document.createElement("article"); card.className = "product-channel-listing";
    const head = document.createElement("header"); head.className = "product-channel-listing-head";
    const title = document.createElement("h4"); title.textContent = `Listing ${listing.external_listing_id || listing.listing_key}`;
    const local = document.createElement("span"); local.className = "badge badge-neutral"; local.textContent = listing.external_listing_id ? (lifecycleNames[listing.lifecycle_status] || `本地状态（${listing.lifecycle_status || "unknown"}）`) : "尚未发布/未关联外部 ID";
    head.append(title, local); card.append(head);
    const values = snapshotValues(query);
    const remoteStatus = valueOf(values, ["status", "channel_status", "item_status"]);
    const queryState = document.createElement("p"); queryState.className = `product-channel-query ${query?.query_status === "succeeded" && query.snapshot ? "is-success" : "is-failure"}`;
    if (!listing.external_listing_id) queryState.textContent = "尚未发布/未关联外部 ID，未发起渠道查询。";
    else if (payload?.error && query?.snapshot) queryState.textContent = `实时查询失败；以下为历史快照（${formatTime(query.snapshot.observed_at)}），不代表当前渠道状态`;
    else if (payload?.error) queryState.textContent = "实时查询失败；没有可用历史快照。";
    else if (!query) queryState.textContent = "账号已停用或暂未查询；未发起渠道请求。";
    else if (query.query_status === "succeeded" && query.snapshot) queryState.textContent = `实时查询成功 · ${formatTime(query.queried_at)}`;
    else if (query.query_status === "succeeded") queryState.textContent = "实时查询响应异常；没有可用历史快照。";
    else queryState.textContent = query.snapshot_is_stale ? `实时查询失败 · 以下为历史快照（${formatTime(query.snapshot?.observed_at)}），不代表当前渠道状态` : "实时查询失败 · 没有可用历史快照";
    card.append(queryState);
    const meta = document.createElement("dl"); meta.className = "product-channel-facts";
    meta.append(dlItem("Listing 外部 ID", listing.external_listing_id), dlItem("本地生命周期", listing.external_listing_id ? (lifecycleNames[listing.lifecycle_status] || listing.lifecycle_status) : "尚未发布/未关联外部 ID"), dlItem("渠道状态", statusText(remoteStatus)), dlItem("sub_status", tokenText(valueOf(values, ["sub_status"]))), dlItem("价格", valueOf(values, ["price", "price_clp"])), dlItem("币种", valueOf(values, ["currency_id", "currency"])), dlItem("可售数量", valueOf(values, ["available_quantity", "available_units", "quantity"])), dlItem("已售", valueOf(values, ["sold_quantity"])), dlItem("UP ID", valueOf(values, ["user_product_id"])), dlItem("Family ID", valueOf(values, ["family_id"])), dlItem("Catalog Product ID", valueOf(values, ["catalog_product_id"])), dlItem("标签", valueOf(values, ["tags"])));
    card.append(meta);
    const link = makeLink(valueOf(values, ["permalink", "url", "permalink_url"]), listing.channel); if (link) card.append(link);
    const members = document.createElement("ul"); members.className = "product-channel-members";
    for (const member of listing.members || []) members.append(renderMember(member, query, listing));
    card.append(members); return card;
  };
  const renderSelected = async () => {
    if (controller) controller.abort();
    controller = new AbortController();
    const signal = controller.signal;
    results.replaceChildren();
    const rows = model.listings.filter((listing) => listing.channel === selectedChannel);
    if (!rows.length) { status.textContent = "该渠道暂无关联 Listing。"; return; }
    status.textContent = `正在查询 ${rows.length} 个 ${channelNames[selectedChannel] || selectedChannel} Listing…`;
    const payloads = new Map(); let cursor = 0;
    const worker = async () => {
      while (cursor < rows.length) {
        const index = cursor++; const listing = rows[index];
        try {
          const response = await fetch(`/api/v1/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.listing_key)}`, { signal, headers: { Accept: "application/json" } });
          if (!response.ok) throw new Error("request failed");
          const data = (await response.json()).data || {};
          if (signal.aborted) return;
          if (!data.listing || data.listing.listing_key !== listing.listing_key || data.listing.channel !== listing.channel || data.listing.channel_account_key !== listing.channel_account_key || data.listing.product_key !== productKey || data.listing.external_listing_id !== listing.external_listing_id) throw new Error("invalid response");
          const query = data.query;
          if (query?.query_status === "succeeded" && !query.snapshot) throw new Error("missing snapshot");
          if (query?.snapshot) historyByListing.set(`${listing.channel_account_key}/${listing.listing_key}/${listing.external_listing_id || ""}`, query.snapshot);
          payloads.set(index, data);
        } catch (error) {
          if (error?.name === "AbortError") return;
          const old = historyByListing.get(`${listing.channel_account_key}/${listing.listing_key}/${listing.external_listing_id || ""}`);
          payloads.set(index, old ? { query: { query_status: "failed", queried_at: new Date().toISOString(), snapshot_is_stale: true, snapshot: old }, error: true } : { query: null, error: true });
        }
      }
    };
    await Promise.all([worker(), worker(), worker()]);
    if (signal.aborted) return;
    const grouped = new Map();
    for (let index = 0; index < rows.length; index++) {
      const listing = rows[index]; const key = listing.channel_account_key;
      if (!grouped.has(key)) grouped.set(key, []); grouped.get(key).push([listing, payloads.get(index)]);
    }
    for (const [accountKey, items] of grouped) {
      const account = model.accounts.find((row) => row.channel_account_key === accountKey);
      const group = document.createElement("section"); group.className = "product-channel-account";
      const heading = document.createElement("h3"); heading.textContent = account ? `${account.display_name} · ${accountKey}` : accountKey; group.append(heading);
      if (account?.status === "disabled") { const note = document.createElement("p"); note.className = "muted"; note.textContent = "账号已停用，未发起渠道请求。"; group.append(note); }
      for (const [listing, payload] of items) group.append(renderListing(listing, payload));
      results.append(group);
    }
    status.textContent = `已完成 ${channelNames[selectedChannel] || selectedChannel} 查询；失败项保留历史快照并明确标注。`;
  };
  const renderTabs = () => {
    tabs.replaceChildren();
    const channels = [...new Set(model.listings.map((row) => row.channel))];
    if (!channels.length) { status.textContent = "该商品暂无关联渠道或 Listing。"; return; }
    if (!selectedChannel || !channels.includes(selectedChannel)) selectedChannel = channels[0];
    for (const channel of channels) {
      const button = document.createElement("button"); button.type = "button"; button.role = "tab"; button.className = "channel-tab"; button.textContent = channelNames[channel] || channel; button.dataset.channel = channel; button.ariaSelected = String(channel === selectedChannel);
      button.addEventListener("click", () => selectChannel(channel));
      button.addEventListener("keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const index = channels.indexOf(channel);
        const next = event.key === "Home" ? 0 : event.key === "End" ? channels.length - 1 : (index + (event.key === "ArrowRight" ? 1 : -1) + channels.length) % channels.length;
        const nextButton = tabs.querySelector(`[data-channel="${CSS.escape(channels[next])}"]`);
        nextButton?.focus(); selectChannel(channels[next]);
      }); tabs.append(button);
    }
  };
  const selectChannel = (channel) => {
    selectedChannel = channel;
    for (const button of tabs.querySelectorAll("[data-channel]")) button.ariaSelected = String(button.dataset.channel === selectedChannel);
    if (entered) renderSelected();
  };
  const load = async () => {
    if (!productKey) return;
    if (controller) controller.abort(); controller = new AbortController(); const signal = controller.signal;
    status.textContent = "正在读取渠道关联…"; results.replaceChildren();
    try {
      const response = await fetch(`/api/v1/channel/products/${encodeURIComponent(productKey)}/listings`, { signal, headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error("request failed");
      const body = await response.json();
      if (signal.aborted) return;
      if (!body.data || body.data.product_key !== productKey || !Array.isArray(body.data.listings) || !Array.isArray(body.data.accounts)) throw new Error("invalid response");
      model = body.data || { listings: [], accounts: [] }; renderTabs();
      if (selectedChannel) await renderSelected();
    } catch (error) { if (error?.name !== "AbortError") status.textContent = "渠道关联读取失败，请刷新或重新进入该分区。"; }
  };
  const observer = new IntersectionObserver((entries) => {
    const entry = entries[0];
    if (entry.isIntersecting) { if (!entered) { entered = true; load(); } } else { entered = false; if (controller) controller.abort(); }
  }, { threshold: 0 });
  observer.observe(root);
  const channelLink = document.querySelector('a[href="#detail-channels"]');
  channelLink?.addEventListener("click", () => { if (!entered) { entered = true; load(); } });
  window.addEventListener("hashchange", () => { if (window.location.hash === "#detail-channels" && !entered) { entered = true; load(); } });
  if (window.location.hash === "#detail-channels") { root.scrollIntoView({ block: "start" }); entered = true; load(); }
}
