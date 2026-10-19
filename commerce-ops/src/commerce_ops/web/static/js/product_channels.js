/* 商品工作台 · 渠道链接与状态（只读；不依赖 channel.js）。 */

const root = document.querySelector("[data-product-channels]");
if (root) {
  const productKey = document.querySelector("[data-product-detail]")?.dataset.productKey;
  const tabs = root.querySelector("[data-channel-tabs]");
  const status = root.querySelector("[data-channel-status]");
  const results = root.querySelector("[data-channel-results]");
  const channelNames = { mercado_libre: "美客多", paris: "Paris" };
  const statusNames = {
    pending: "待审核／处理中", approved: "审核通过", rejected: "审核未通过", enabled: "已启用", disabled: "未启用", locked: "已锁定",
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
  let closeActiveGallery = null;
  const historyByListing = new Map();
  const disclosureState = new Map();

  const retainDisclosureState = (details, key) => {
    if (disclosureState.has(key)) details.open = disclosureState.get(key);
    details.addEventListener("toggle", () => { disclosureState.set(key, details.open); });
  };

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
  const safePictureUrl = (value, channel = "mercado_libre") => {
    if (typeof value !== "string") return null;
    try {
      const url = new URL(value);
      if (url.protocol !== "https:" || url.username || url.password || url.port) return null;
      if (channel === "paris") {
        if (url.hostname !== "cl-cenco-pim-static.ecomm.cencosud.com") return null;
      } else if (url.hostname !== "mlstatic.com" && !url.hostname.endsWith(".mlstatic.com")) return null;
      return url.href;
    } catch { return null; }
  };
  const valueOf = (values, names) => {
    for (const name of names) if (Object.prototype.hasOwnProperty.call(values || {}, name)) return values[name];
    return null;
  };
  const statusText = (value) => value === null || value === undefined || value === "" ? "未知" : (statusNames[value] ? `${statusNames[value]}（${value}）` : `未知（${value}）`);
  const listingStatusText = (values) => {
    const remote = valueOf(values, ["status", "channel_status", "item_status"]);
    const subs = String(valueOf(values, ["sub_status"]) || "").split(",").map((part) => part.trim());
    return remote === "under_review" && subs.includes("forbidden")
      ? "平台已停用（under_review + forbidden）" : statusText(remote);
  };
  const subStatusNames = {
    out_of_stock: "缺货", paused_by_seller: "卖家暂停", waiting_for_patch: "待修改",
    forbidden: "平台已停用", held: "平台审核中", picture_download_pending: "等待下载图片",
    picture_downloading_pending: "等待图片下载", pending_documentation: "待补充材料",
  };
  const tokenText = (value) => value === null || value === undefined || value === "" ? "未知" : String(value).split(",").map((token) => token.trim()).filter(Boolean).map((token) => `${subStatusNames[token] || "未知"}（${token}）`).join("，") || "未知";
  const formatTime = (value) => value ? String(value).replace("T", " ").replace("+00:00", " UTC") : "—";
  const evidenceSectionLabel = (value) => ({ brand: "品牌", brand_name: "品牌", category: "类目", category_id: "类目",
    image: "图片", images: "图片", picture: "图片", pictures: "图片", title: "标题", product_title: "标题", description: "描述" }[String(value || "").toLocaleLowerCase()] || value);
  const dlItem = (label, value, cls = "") => {
    const wrap = document.createElement("div");
    wrap.className = "product-channel-fact";
    const dt = document.createElement("dt"); dt.textContent = label;
    const dd = document.createElement("dd"); dd.className = cls; dd.append(text(value));
    wrap.append(dt, dd); return wrap;
  };
  const snapshotValues = (query) => query?.snapshot?.values || {};
  const moderationCount = (values, prefix) => {
    const count = values[`${prefix}.count`];
    return Number.isInteger(count) && count >= 0 ? Math.min(count, 5) : 0;
  };
  const moderationSummary = (reason, code = "") => {
    const normalized = String(reason || "").toLocaleLowerCase();
    const normalizedCode = String(code || "").toLocaleLowerCase();
    const brandDenied = /(not accredited|not authorized|unauthorized|no ten[ií]as acreditaci[oó]n|no (?:está )?acreditad[oa]|no (?:está )?autorizad[oa]|sin autorización|sin autorizacion).{0,80}(brand|marca)|(brand|marca).{0,80}(not accredited|not authorized|unauthorized|no ten[ií]as acreditaci[oó]n|no (?:está )?acreditad[oa]|no (?:está )?autorizad[oa]|sin autorización|sin autorizacion)/.test(normalized);
    if (brandDenied) {
      return { summary: "品牌销售未获授权", suggestion: "核对商品品牌信息及对应销售授权。" };
    }
    if (/(wrong|incorrect) categor|categor(y|ía).{0,24}(wrong|incorrect|equivocad)|categoría incorrecta|categoria incorrecta|mal categorizad|categoría equivocada/.test(normalized)
      || normalizedCode === "domain") {
      return { summary: "类目不匹配", suggestion: "根据商品实际用途核对当前发布类目。" };
    }
    return { summary: "平台审核原因", suggestion: "" };
  };
  const renderModeration = (values, { snapshotHistorical = false, listingStatus = null } = {}) => {
    if (!Object.prototype.hasOwnProperty.call(values, "moderation.query_status")) return null;
    const prefix = "moderation";
    const status = values[`${prefix}.query_status`];
    const count = moderationCount(values, prefix);
    const stale = values[`${prefix}.is_stale`] === 1 || values[`${prefix}.is_stale`] === "1";
    const historical = snapshotHistorical || stale;
    const errorCode = values[`${prefix}.error_code`];
    const unavailableForActive = status === "failed" && errorCode === "not_found"
      && listingStatus === "active" && !historical;
    const section = document.createElement("section"); section.className = `product-channel-moderation${unavailableForActive ? " is-unavailable" : ""}`;
    section.setAttribute("aria-label", "平台审核信息");
    const heading = document.createElement("h5"); heading.textContent = "平台审核信息"; section.append(heading);
    const note = document.createElement("p"); note.className = `product-channel-moderation-state${status === "failed" && !unavailableForActive ? " is-failure" : ""}`;
    if (unavailableForActive) {
      note.textContent = "当前链接在线；平台未提供可查询的审核原因记录。";
    } else if (status === "failed") {
      note.textContent = count && historical
        ? "审核原因查询失败；以下为历史原因，商品状态可能已变化。"
        : "审核原因查询失败，暂时无法取得官方原因。";
    } else if (historical) {
      note.textContent = "以下审核原因来自历史记录，商品状态可能已变化。";
    } else if (status === "succeeded" && count === 0) {
      note.textContent = "本次未返回具体审核原因；这不表示商品已通过审核。";
    } else if (status === "succeeded") {
      note.textContent = "官方审核原因";
    } else {
      note.textContent = "审核信息状态未知。";
    }
    section.append(note);
    const observedAt = values[`${prefix}.observed_at`];
    if (observedAt) {
      const observed = document.createElement("p"); observed.className = "product-channel-moderation-time";
      observed.textContent = `${historical ? "历史原因记录时间" : "审核原因更新时间"}：${formatTime(observedAt)}`; section.append(observed);
    }
    if (status === "failed" && values[`${prefix}.queried_at`]) {
      const attempted = document.createElement("p"); attempted.className = "product-channel-moderation-time";
      attempted.textContent = `${errorCode === "not_found" ? "审核信息查询时间" : "本次查询失败时间"}：${formatTime(values[`${prefix}.queried_at`])}`; section.append(attempted);
    }
    const start = 0;
    for (let offset = 0; offset < count; offset++) {
      const itemPrefix = `${prefix}.${start + offset}`;
      const reason = values[`${itemPrefix}.reason`];
      const codeValue = values[`${itemPrefix}.code`];
      const remedy = values[`${itemPrefix}.remedy`];
      const evidenceCountValue = values[`${itemPrefix}.evidence_count`];
      const evidenceCount = Number.isInteger(evidenceCountValue) && evidenceCountValue >= 0
        ? Math.min(evidenceCountValue, 5) : 0;
      if ((reason === null || reason === undefined || reason === "")
        && (codeValue == null || codeValue === "") && (remedy == null || remedy === "") && evidenceCount === 0) continue;
      const item = document.createElement("article"); item.className = "product-channel-moderation-reason";
      const summary = moderationSummary(reason, codeValue);
      const local = document.createElement("strong"); local.textContent = summary.summary; item.append(local);
      const official = document.createElement("p"); official.className = "product-channel-moderation-original";
      official.append(document.createTextNode("官方原因原文："), text(reason, "平台未返回原因正文")); item.append(official);
      if (remedy !== null && remedy !== undefined && remedy !== "") {
        const remedyNode = document.createElement("p"); remedyNode.className = "product-channel-moderation-remedy";
        remedyNode.append(document.createTextNode("官方办法："), text(remedy)); item.append(remedyNode);
      }
      if (summary.suggestion) {
        const suggestion = document.createElement("p"); suggestion.className = "product-channel-moderation-suggestion";
        suggestion.textContent = `本地建议（非官方说明）：${summary.suggestion}`; item.append(suggestion);
      }
      if (evidenceCount) {
        const details = document.createElement("details"); details.className = "product-channel-moderation-evidence";
        const label = document.createElement("summary"); label.textContent = "查看平台命中位置"; details.append(label);
        const list = document.createElement("ul");
        for (let evidenceIndex = 0; evidenceIndex < evidenceCount; evidenceIndex++) {
          const evidencePrefix = `${itemPrefix}.evidence.${evidenceIndex}`;
          const entry = document.createElement("li");
          const part = values[`${evidencePrefix}.section`];
          const evidenceText = values[`${evidencePrefix}.text`];
          const partLabel = document.createElement("strong"); partLabel.textContent = part ? `${String(evidenceSectionLabel(part))}：` : "命中内容：";
          entry.append(partLabel, text(evidenceText)); list.append(entry);
        }
        details.append(list); item.append(details);
      }
      const metadata = document.createElement("details"); metadata.className = "product-channel-moderation-meta";
      const metadataLabel = document.createElement("summary"); metadataLabel.textContent = "官方记录信息"; metadata.append(metadataLabel);
      const metaList = document.createElement("dl"); metaList.className = "product-channel-moderation-meta-list";
      for (const [label, key] of [["原因代码", "code"], ["原因 ID", "id"], ["记录时间", "date_created"]]) {
        const value = values[`${itemPrefix}.${key}`];
        if (value !== null && value !== undefined && value !== "") metaList.append(dlItem(label, value));
      }
      if (metaList.children.length) { metadata.append(metaList); item.append(metadata); }
      section.append(item);
    }
    return section;
  };
  const isFreshListingSnapshot = (listing, payload) => Boolean(listing.external_listing_id
    && payload?.query?.query_status === "succeeded" && payload.query.snapshot
    && !payload.query.snapshot_is_stale && !payload.error);
  const isDeletedListing = (listing, payload) => {
    if (listing.lifecycle_status === "external_deleted") return true;
    if (!isFreshListingSnapshot(listing, payload)) return false;
    const values = snapshotValues(payload.query);
    const subStatuses = String(valueOf(values, ["sub_status"]) || "").split(",").map((part) => part.trim());
    return valueOf(values, ["status", "channel_status", "item_status"]) === "deleted"
      || subStatuses.includes("deleted");
  };
  const familyIdOf = (payload) => {
    const value = snapshotValues(payload?.query)["family_id"];
    if (typeof value === "string" && value.trim()) return value.trim();
    if (typeof value === "number" && Number.isFinite(value)) return String(value);
    return null;
  };
  const familyStatusCounts = (entries) => {
    const counts = { online: 0, paused: 0, other: 0, unknown: 0 };
    for (const [listing, payload] of entries) {
      if (isDeletedListing(listing, payload)) continue;
      if (!isFreshListingSnapshot(listing, payload)) { counts.unknown++; continue; }
      const values = snapshotValues(payload.query);
      const status = valueOf(values, ["status", "channel_status", "item_status"]);
      const subStatuses = String(valueOf(values, ["sub_status"]) || "").split(",").map((part) => part.trim());
      if (status === "paused" || subStatuses.includes("paused_by_seller")) counts.paused++;
      else if (status === "active" && !subStatuses.some((value) => ["deleted", "forbidden"].includes(value))) counts.online++;
      else if (status) counts.other++;
      else counts.unknown++;
    }
    return counts;
  };
  const memberValue = (values, member, listing, field, fallbackNames) => {
    if (member.external_variant_id) {
      const key = `variation.${member.external_variant_id}.${field}`;
      if (Object.prototype.hasOwnProperty.call(values, key)) return values[key];
      return null;
    }
    return listing.members?.length === 1 && fallbackNames ? valueOf(values, fallbackNames) : null;
  };
  const frozenPlanMember = (listing, member) => {
    const saleIdentity = member?.sale_identity || member?.internal_sku;
    return (listing.frozen_plan_members || []).find((row) =>
      (row.sale_identity || row.internal_sku) === saleIdentity) || null;
  };
  const effectiveMember = (listing, member) => {
    const binding = (listing.effective_members || []).find((row) => row.member_key === member.member_key);
    return binding ? { ...member, internal_sku: binding.internal_sku, variant_key: binding.variant_key } : member;
  };
  const packagingInfo = (listing) => {
    const effective = Array.isArray(listing.effective_members) ? listing.effective_members : [];
    if (effective.length && effective.length === listing.members?.length) {
      const units = effective[0].units_per_sale;
      if (Number.isInteger(units) && units > 1 && effective.every((row) => row.units_per_sale === units)) {
        return { kind: "uniform_multi_pack", label: `同款多件装 · Pack de ${units} unidades`, bundle: null, units };
      }
    }
    const members = Array.isArray(listing.members) ? listing.members : [];
    const frozen = Array.isArray(listing.frozen_plan_members) ? listing.frozen_plan_members : [];
    const bundle = members.find((member) => member?.packaging_kind === "fixed_bundle")
      || frozen.find((member) => member?.packaging_kind === "fixed_bundle");
    if (bundle) {
      const components = Array.isArray(bundle.components) ? bundle.components : [];
      const units = components.reduce((sum, component) => sum
        + (Number.isInteger(component.quantity) && component.quantity > 0 ? component.quantity : 0), 0);
      return { kind: "fixed_bundle", label: `固定组合 · Pack de ${units || "?"} unidades`, bundle, units };
    }
    const known = frozen.find((member) => member && Number.isInteger(member.units_per_sale))
      || (members.length === 1 && members[0]?.units_per_sale ? members[0] : null);
    if (!known) return { kind: "unknown", label: "销售方式待核对", bundle: null, units: null };
    const units = known.units_per_sale;
    return units > 1
      ? { kind: "uniform_multi_pack", label: `同款多件装 · Pack de ${units} unidades`, bundle: null, units }
      : { kind: "single", label: "单件销售", bundle: null, units: 1 };
  };
  const pictureInfo = (values, member, listing, listingScope = false) => {
    if (listing.channel !== "mercado_libre") return { state: "unsupported", count: null, ids: [] };
    const useListingPictures = listingScope || (!member.external_variant_id && listing.members?.length === 1);
    const prefix = useListingPictures ? "" : member.external_variant_id ? `variation.${member.external_variant_id}.` : null;
    if (prefix === null) return { state: "unknown", count: null, ids: [] };
    const idsKey = `${prefix}picture_ids`;
    const countKey = `${prefix}pictures_count`;
    const rawIds = Object.prototype.hasOwnProperty.call(values, idsKey) ? values[idsKey] : null;
    const rawCount = Object.prototype.hasOwnProperty.call(values, countKey) ? values[countKey] : null;
    const count = typeof rawCount === "number" && Number.isInteger(rawCount) && rawCount >= 0 ? rawCount : null;
    if (count === 0) return { state: "empty", count: 0, ids: [] };
    const ids = typeof rawIds === "string" ? [...new Set(rawIds.split(",").filter((id) => /^[A-Za-z0-9_-]{1,128}$/.test(id)))].slice(0, 100) : [];
    const truncated = values[`${prefix}pictures_truncated`] === 1 || values[`${prefix}pictures_truncated`] === "1";
    if (!ids.length) return { state: count === null && rawIds === null ? "unknown" : "unavailable", count, ids, truncated };
    return { state: "ready", count: count ?? ids.length, ids, truncated };
  };
  const pictureLabel = (info) => {
    if (info.state === "unsupported") return "该渠道暂未提供图片";
    if (info.state === "empty") return "平台未配置图片";
    if (info.state === "unknown") return "未返回图片信息";
    if (info.state === "unavailable") return "图片地址未返回";
    return `${info.count} 张${info.truncated ? " · 图片列表已截断" : ""}`;
  };
  const pictureUrlFor = (values, id, channel = "mercado_libre") => safePictureUrl(values[`picture.${id}.url`], channel);
  const showGallery = (button, ids, values, historical, { channel = "mercado_libre", title = "美客多链接图片" } = {}) => {
    closeActiveGallery?.();
    const dialog = document.createElement("dialog"); dialog.className = "product-channel-gallery";
    dialog.setAttribute("aria-label", title);
    const heading = document.createElement("h3"); heading.textContent = historical ? `${title} · 历史快照` : title;
    const close = document.createElement("button"); close.type = "button"; close.setAttribute("data-gallery-close", ""); close.textContent = "关闭";
    const galleryList = document.createElement("ol"); galleryList.className = "product-channel-gallery-list";
    let closed = false;
    const finish = () => { if (closed) return; closed = true; closeActiveGallery = null; dialog.close(); dialog.remove(); button.focus(); };
    closeActiveGallery = finish;
    close.addEventListener("click", finish);
    dialog.addEventListener("cancel", (event) => { event.preventDefault(); finish(); });
    dialog.addEventListener("keydown", (event) => {
      if (event.key === "Escape") { event.preventDefault(); finish(); }
      else if (event.key === "Tab") { event.preventDefault(); close.focus(); }
    });
    for (const [index, id] of ids.entries()) {
      const item = document.createElement("li");
      const label = document.createElement("span"); label.textContent = `图片 ${index + 1} · ${id}`; item.append(label);
      const url = pictureUrlFor(values, id, channel);
      if (url) {
        const image = document.createElement("img"); image.src = url; image.alt = `${title} ${index + 1}`; image.loading = "lazy"; image.referrerPolicy = "no-referrer";
        image.addEventListener("error", () => { const failed = document.createElement("span"); failed.className = "product-channel-image-error"; failed.textContent = "图片加载失败"; image.replaceWith(failed); });
        item.append(image);
      } else { const missing = document.createElement("span"); missing.className = "product-channel-image-missing"; missing.textContent = "图片地址未返回"; item.append(missing); }
      galleryList.append(item);
    }
    dialog.append(heading, close, galleryList); results.append(dialog); dialog.showModal(); close.focus();
  };
  const renderPictures = (member, listing, values, historical, listingScope = false) => {
    const info = pictureInfo(values, member, listing, listingScope);
    const section = document.createElement("div"); section.className = "product-channel-pictures";
    const button = document.createElement("button"); button.type = "button"; button.className = "product-channel-picture-button";
    button.setAttribute("data-picture-scope", listingScope ? "listing" : member.external_variant_id ? "variant" : "listing");
    const listingPictureLabel = listingScope || (!member.external_variant_id && listing.members?.length === 1) ? "此链接图片 · " : "";
    button.setAttribute("aria-label", `${member.external_variant_id ? `变体 ${member.variant_key || member.internal_sku}` : "此链接图片"}：${listingPictureLabel}${pictureLabel(info)}`);
    const hasImages = info.state === "ready";
    button.disabled = !hasImages;
    const thumbs = document.createElement("span"); thumbs.className = "product-channel-thumbnails";
    if (hasImages) for (const id of info.ids.slice(0, 3)) {
      const url = pictureUrlFor(values, id);
      if (url) {
        const image = document.createElement("img"); image.src = url; image.alt = ""; image.loading = "lazy"; image.referrerPolicy = "no-referrer";
        image.addEventListener("error", () => { image.replaceWith(document.createTextNode("加载失败")); }); thumbs.append(image);
      } else { const missing = document.createElement("span"); missing.className = "product-channel-image-missing"; missing.textContent = "地址缺失"; thumbs.append(missing); }
    }
    const count = document.createElement("span"); count.textContent = `${listingPictureLabel}${pictureLabel(info)}`; button.append(thumbs, count);
    if (hasImages) button.addEventListener("click", () => showGallery(button, info.ids, values, historical));
    section.append(button);
    return section;
  };
  const parisText = (values, key) => {
    const value = values[key];
    return typeof value === "string" && value.trim() ? value.trim() : null;
  };
  const parisCount = (values, key) => {
    const value = values[key];
    return Number.isInteger(value) && value >= 0 ? value : 0;
  };
  const parisStatusLabel = (raw, kind, historical) => {
    const token = typeof raw === "string" ? raw.trim() : "";
    const normalized = token.toLowerCase();
    const labels = kind === "approval"
      ? { approved: "审核通过", pending: "审核中", rejected: "审核未通过" }
      : { enabled: "已启用", disabled: "未启用", locked: "已锁定", deleted: "已删除", inactive: "未激活", suspended: "已暂停" };
    const prefix = historical ? "历史" : "";
    return token ? `${prefix}${labels[normalized] || "未知"}（${token}）` : `${prefix}状态未知`;
  };
  const parisChannels = (values) => {
    const count = Math.min(parisCount(values, "paris.channel.count"), 20);
    const labels = [];
    for (let index = 0; index < count; index++) {
      const name = parisText(values, `paris.channel.${index}.name`);
      if (!name) continue;
      labels.push(name === "Marketplace" ? "Paris" : name === "Marketplace_Easy" ? "Easy" : name);
    }
    return [...new Set(labels)];
  };
  const parisPictureButton = (values, prefix, countKey, truncatedKey, historical, title) => {
    const total = parisCount(values, countKey);
    const limit = Math.min(total, 20);
    const imageValues = {};
    const ids = [];
    for (let index = 0; index < limit; index++) {
      const safe = safePictureUrl(values[`${prefix}.${index}.url`], "paris");
      if (!safe) continue;
      const id = `image-${index}`;
      imageValues[`picture.${id}.url`] = safe;
      ids.push(id);
    }
    const button = document.createElement("button"); button.type = "button";
    button.className = "product-channel-picture-button product-channel-paris-picture";
    button.disabled = ids.length === 0;
    button.setAttribute("aria-label", `${title}：${ids.length ? `查看 ${total} 张官方图片` : "未返回可用的官方图片"}`);
    if (ids.length) {
      const thumbs = document.createElement("span"); thumbs.className = "product-channel-thumbnails";
      for (const id of ids.slice(0, 1)) {
        const image = document.createElement("img"); image.src = imageValues[`picture.${id}.url`]; image.alt = ""; image.loading = "lazy"; image.referrerPolicy = "no-referrer";
        image.addEventListener("error", () => { image.replaceWith(document.createTextNode("加载失败")); });
        thumbs.append(image);
      }
      button.append(thumbs);
      const label = document.createElement("span");
      const truncated = values[truncatedKey] === 1 || values[truncatedKey] === "1" || total > limit;
      label.textContent = `${title} · ${truncated ? `展示前 ${limit} 张，共 ${total} 张` : `${total} 张`}${historical ? " · 历史" : ""}`;
      button.append(label);
      button.addEventListener("click", () => showGallery(button, ids, imageValues, historical, { channel: "paris", title }));
    } else {
      button.textContent = `${title} · 未返回可用的官方图片${historical ? " · 历史" : ""}`;
    }
    return button;
  };
  const parisCopyValue = (value) => {
    const button = document.createElement("button"); button.type = "button";
    button.className = "product-channel-copy"; button.textContent = "复制";
    button.setAttribute("aria-label", `复制 ${value}`);
    button.addEventListener("click", async () => {
      try {
        if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(value);
          button.textContent = "已复制";
          return;
        }
      } catch {
        // Older non-secure origins do not expose the Clipboard API.
      }
      const input = document.createElement("textarea");
      input.value = value;
      input.setAttribute("readonly", "");
      input.style.position = "fixed";
      input.style.opacity = "0";
      document.body.append(input);
      input.select();
      const copied = document.execCommand?.("copy") === true;
      input.remove();
      button.textContent = copied ? "已复制" : "复制失败，请手动选择";
    });
    return button;
  };
  const parisStatusBadge = (raw, kind, historical, modifier = "") => {
    const badge = document.createElement("span");
    const rejected = kind === "approval" && typeof raw === "string" && raw.toLowerCase() === "rejected";
    const normalized = typeof raw === "string" ? raw.toLowerCase() : "";
    const tone = rejected ? "is-deleted" : kind === "status" && normalized === "enabled" ? "is-active"
      : kind === "status" && ["disabled", "locked", "suspended"].includes(normalized) ? "is-disabled" : "";
    badge.className = `product-channel-disclosure-status product-channel-paris-status${tone ? ` ${tone}` : ""}${modifier ? ` ${modifier}` : ""}`;
    badge.textContent = parisStatusLabel(raw, kind, historical);
    return badge;
  };
  const parisRejections = (values, prefix, historical, missingMessage = "官方未返回拒绝原因。") => {
    const count = parisCount(values, `${prefix}.rejection_count`);
    const section = document.createElement("section"); section.className = "product-channel-paris-rejections";
    const heading = document.createElement("strong"); heading.textContent = `官方拒绝原因${historical ? " · 历史" : ""}`; section.append(heading);
    if (!count) {
      const missing = document.createElement("p"); missing.textContent = missingMessage; section.append(missing);
      return section;
    }
    for (let index = 0; index < Math.min(count, 20); index++) {
      const row = document.createElement("p");
      const code = parisText(values, `${prefix}.rejection.${index}.code`);
      const message = parisText(values, `${prefix}.rejection.${index}.message`);
      row.textContent = [code, message].filter(Boolean).join(" · ") || "官方未返回原因正文。";
      section.append(row);
    }
    if (values[`${prefix}.rejections_truncated`] === 1 || values[`${prefix}.rejections_truncated`] === "1") {
      const note = document.createElement("p"); note.textContent = "原因列表过长，仅展示前 20 条。"; section.append(note);
    }
    return section;
  };
  const renderParisProductTree = (values, listing, historical) => {
    const variantCount = parisCount(values, "paris.variant.count");
    const shownCount = Math.min(variantCount, 100);
    const rejectedVariants = Array.from({ length: shownCount }, (_, index) => index)
      .filter((index) => parisText(values, `paris.variant.${index}.approval`)?.toLowerCase() === "rejected").length;
    const approval = parisText(values, "paris.product.approval");
    const status = parisText(values, "paris.product.status");
    const name = parisText(values, "paris.product.name") || `Listing ${listing.external_listing_id || listing.listing_key}`;
    const image = parisPictureButton(values, "paris.product.image", "paris.product.image_count", "paris.product.images_truncated", historical,
      parisText(values, "paris.product.image_source") === "first_variant" ? "代表图 · 首个变体" : "商品图");
    const tree = document.createElement("div"); tree.className = `product-channel-paris-tree${approval?.toLowerCase() === "rejected" || rejectedVariants ? " has-rejection" : ""}`;
    const details = document.createElement("details"); details.className = "product-channel-paris-product";
    retainDisclosureState(details, `paris-product:${listing.channel_account_key}/${listing.listing_key}/${listing.external_listing_id || ""}`);
    const summary = document.createElement("summary"); summary.className = "product-channel-paris-product-summary";
    const identity = document.createElement("span"); identity.className = "product-channel-paris-product-identity";
    const productName = document.createElement("strong"); productName.textContent = name; identity.append(productName);
    const externalId = parisText(values, "paris.product.external_id") || listing.external_listing_id;
    if (externalId) { const id = document.createElement("small"); id.textContent = `商品 ID ${externalId}`; identity.append(id); }
    const channelLabels = parisChannels(values);
    const channelText = document.createElement("small"); channelText.textContent = channelLabels.length ? channelLabels.join(" · ") : "渠道未知"; identity.append(channelText);
    summary.append(identity, parisStatusBadge(approval, "approval", historical), parisStatusBadge(status, "status", historical));
    const count = document.createElement("span"); count.className = "product-channel-paris-variant-count";
    const truncated = values["paris.variant.truncated"] === 1 || values["paris.variant.truncated"] === "1" || variantCount > shownCount;
    count.textContent = `${variantCount} 个变体${truncated ? ` · 仅展示前 ${shownCount} 个` : ""}`; summary.append(count);
    const packageInfo = packagingInfo(listing);
    const saleMode = document.createElement("span");
    saleMode.className = `product-channel-sale-mode is-${packageInfo.kind}`;
    saleMode.textContent = packageInfo.kind === "fixed_bundle"
      ? `${packageInfo.label} · ${packageInfo.bundle?.packaging_name || "固定组合"}`
      : packageInfo.label;
    summary.append(saleMode);
    if (!approval && rejectedVariants) {
      const childRejected = document.createElement("span"); childRejected.className = "product-channel-disclosure-status is-deleted";
      childRejected.textContent = `含被拒绝变体 ${rejectedVariants}`; summary.append(childRejected);
    }
    const content = document.createElement("div"); content.className = "product-channel-paris-product-content";
    const parentIdentity = document.createElement("dl"); parentIdentity.className = "product-channel-paris-parent-facts";
    const parentSku = parisText(values, "paris.product.seller_sku");
    const parentSkuFact = dlItem("父商品 Seller SKU", parentSku);
    if (parentSku) parentSkuFact.querySelector("dd")?.append(parisCopyValue(parentSku));
    parentIdentity.append(parentSkuFact, dlItem("Family", parisText(values, "paris.product.family_name")), dlItem("类目", parisText(values, "paris.product.category_name")));
    content.append(parentIdentity);
    if (packageInfo.kind === "fixed_bundle") {
      const bundle = packageInfo.bundle;
      const components = Array.isArray(bundle.components) ? bundle.components : [];
      const planMember = frozenPlanMember(listing, bundle);
      const quantity = planMember?.publish_quantity;
      const saleFacts = document.createElement("dl"); saleFacts.className = "product-channel-paris-sale-facts";
      saleFacts.append(
        dlItem("销售方式", `固定组合 · 每套 ${packageInfo.units} 件`),
        dlItem("每套组成", components.map((component) => `${component.quantity} × ${component.internal_sku}`).join("；"), "fixed-bundle-card-components"),
        dlItem("冻结售价", planMember ? `${planMember.price_clp} CLP / 套` : null),
        dlItem("冻结套数", quantity),
        dlItem("冻结实际占用", Number.isInteger(quantity) && Number.isInteger(packageInfo.units) ? quantity * packageInfo.units : null),
      );
      content.append(saleFacts);
    }
    const parentRejectionCount = parisCount(values, "paris.product.rejection_count");
    if (approval?.toLowerCase() === "rejected" || parentRejectionCount) {
      const childHasReason = Array.from({ length: shownCount }, (_, index) => parisCount(values, `paris.variant.${index}.rejection_count`) > 0).some(Boolean);
      const missingParentReason = childHasReason
        ? "父商品未返回单独拒绝原因，请查看下方变体。"
        : "官方未返回拒绝原因。";
      content.append(parisRejections(values, "paris.product", historical, missingParentReason));
    }
    const table = document.createElement("div"); table.className = "product-channel-paris-variants"; table.setAttribute("role", "list");
    for (let index = 0; index < shownCount; index++) {
      const prefix = `paris.variant.${index}`;
      const row = document.createElement("article"); row.className = "product-channel-paris-variant"; row.setAttribute("role", "listitem");
      const imageButton = parisPictureButton(values, `${prefix}.image`, `${prefix}.image_count`, `${prefix}.images_truncated`, historical, `变体 ${index + 1} 图片`);
      const identity = document.createElement("div"); identity.className = "product-channel-paris-variant-identity";
      const variantName = parisText(values, `${prefix}.name`);
      if (variantName) { const label = document.createElement("strong"); label.textContent = variantName; identity.append(label); }
      const color = parisText(values, `${prefix}.color`);
      const size = parisText(values, `${prefix}.size`);
      const attributes = document.createElement("span"); attributes.textContent = [color && `颜色 ${color}`, size && `尺码 ${size}`].filter(Boolean).join(" · ") || "颜色／尺码未知"; identity.append(attributes);
      const skus = document.createElement("dl"); skus.className = "product-channel-paris-skus";
      const officialSku = parisText(values, `${prefix}.official_sku`);
      const sellerSku = parisText(values, `${prefix}.seller_sku`);
      const officialSkuFact = dlItem("Cencosud SKU", officialSku);
      const sellerSkuFact = dlItem("Seller SKU", sellerSku);
      if (officialSku) officialSkuFact.querySelector("dd")?.append(parisCopyValue(officialSku));
      if (sellerSku) sellerSkuFact.querySelector("dd")?.append(parisCopyValue(sellerSku));
      skus.append(officialSkuFact, sellerSkuFact);
      const stock = document.createElement("p"); stock.className = "product-channel-paris-stock";
      const quantity = values[`${prefix}.stock`];
      const stockText = Number.isInteger(quantity) && quantity >= 0
        ? `${quantity} 件` : values.stock_query_status === "unavailable" ? "查询受限 · 未知" : "未知";
      stock.textContent = `库存 ${stockText}`;
      const states = document.createElement("div"); states.className = "product-channel-paris-variant-statuses";
      states.append(parisStatusBadge(parisText(values, `${prefix}.approval`), "approval", historical), parisStatusBadge(parisText(values, `${prefix}.status`), "status", historical));
      row.append(imageButton, identity, skus, stock, states);
      const rejectionCount = parisCount(values, `${prefix}.rejection_count`);
      if (parisText(values, `${prefix}.approval`)?.toLowerCase() === "rejected" || rejectionCount) row.append(parisRejections(values, prefix, historical));
      table.append(row);
    }
    if (truncated) { const note = document.createElement("p"); note.className = "hint"; note.textContent = `商品有 ${variantCount} 个变体；当前仅展示前 ${shownCount} 个。`; content.append(note); }
    if (values["paris.channel.truncated"] === 1 || values["paris.channel.truncated"] === "1") {
      const note = document.createElement("p"); note.className = "hint"; note.textContent = "官方渠道列表过长，仅展示前 20 个。"; content.append(note);
    }
    content.append(table); details.append(summary, content); tree.append(image, details); return tree;
  };
  const renderParisListing = (listing, payload) => {
    const query = payload?.query || null;
    const historical = !isFreshListingSnapshot(listing, payload);
    const values = snapshotValues(query);
    const card = document.createElement("article"); card.className = "product-channel-listing product-channel-paris-listing";
    const heading = document.createElement("h4"); heading.className = "product-channel-paris-listing-id";
    heading.textContent = `Listing ${listing.external_listing_id || listing.listing_key}`; card.append(heading);
    const local = document.createElement("span"); local.className = "badge badge-neutral";
    local.textContent = lifecycleNames[listing.lifecycle_status] || `本地状态（${listing.lifecycle_status || "unknown"}）`; card.append(local);
    const queryState = document.createElement("p");
    queryState.className = `product-channel-query ${query?.query_status === "succeeded" && query.snapshot ? "is-success" : "is-failure"}`;
    if (!listing.external_listing_id) queryState.textContent = "尚未发布/未关联外部 ID，未发起渠道查询。";
    else if (payload?.error && query?.snapshot) queryState.textContent = `实时查询失败；以下为历史快照（${formatTime(query.snapshot.observed_at)}），不代表当前渠道状态。`;
    else if (payload?.error) queryState.textContent = "实时查询失败；没有可用历史快照。";
    else if (!query) queryState.textContent = "账号已停用或暂未查询；未发起渠道请求。";
    else if (query.query_status === "succeeded" && query.snapshot) queryState.textContent = `实时查询成功 · ${formatTime(query.queried_at)}`;
    else queryState.textContent = query.snapshot_is_stale
      ? `实时查询失败 · 以下为历史快照（${formatTime(query.snapshot?.observed_at)}），不代表当前渠道状态。`
      : "实时查询失败 · 没有可用历史快照。";
    card.append(queryState);
    if (query?.snapshot) card.append(renderParisProductTree(values, listing, historical));
    if (isFreshListingSnapshot(listing, payload) && values.stock_query_status === "unavailable") {
      const stockNotice = document.createElement("p"); stockNotice.className = "hint";
      stockNotice.textContent = "库存暂无法查询；各变体库存未知不代表 0 件。"; card.append(stockNotice);
    }
    const link = makeLink(valueOf(values, ["permalink", "url", "permalink_url"]), "paris");
    if (link) card.append(link);
    return card;
  };
  const makeLink = (url, channel) => {
    const href = safeUrl(url, channel);
    if (!href) return null;
    const link = document.createElement("a");
    link.href = href; link.target = "_blank"; link.rel = "noopener noreferrer"; link.textContent = "打开渠道链接";
    return link;
  };
  const renderMember = (member, query, listing, historical) => {
    const values = snapshotValues(query);
    const row = document.createElement("li"); row.className = "product-channel-member";
    const identity = document.createElement("div"); identity.className = "product-channel-member-identity";
    const fixedBundle = member.packaging_kind === "fixed_bundle";
    const planMember = frozenPlanMember(listing, member);
    const displayMember = effectiveMember(listing, member);
    const sku = fixedBundle ? (member.packaging_name || "固定组合") : (displayMember.internal_sku || listing.external_listing_id || "SKU");
    const skuLabel = document.createElement("strong"); skuLabel.textContent = fixedBundle ? `${sku} · ${member.sale_identity || "组合身份待核对"}` : sku; identity.append(skuLabel);
    if (!fixedBundle && displayMember.variant_key && displayMember.variant_key !== sku) {
      const variant = document.createElement("span"); variant.textContent = displayMember.variant_key; identity.append(variant);
    }
    const sellerSku = memberValue(values, member, listing, "seller_sku", null) || member.seller_sku;
    if (sellerSku && sellerSku !== sku) {
      const seller = document.createElement("span"); seller.textContent = `渠道 SKU ${sellerSku}`; identity.append(seller);
    }
    const facts = document.createElement("dl"); facts.className = "product-channel-member-facts";
    const price = memberValue(values, member, listing, "price", ["price", "price_clp"]);
    const currency = valueOf(values, ["currency_id", "currency"]);
    facts.append(dlItem("价格", price === null || price === undefined ? null : `${price}${currency ? ` ${currency}` : ""}`), dlItem("可售", memberValue(values, member, listing, "available_quantity", ["available_quantity", "available_units", "quantity"])), dlItem("已售", memberValue(values, member, listing, "sold_quantity", ["sold_quantity"])));
    if (fixedBundle) {
      const components = Array.isArray(member.components) ? member.components : [];
      const units = components.reduce((sum, component) => sum + component.quantity, 0);
      const quantity = planMember?.publish_quantity;
      facts.append(dlItem("销售方式", `固定组合 · 每套 ${units} 件`),
        dlItem("每套组成", components.map((component) => `${component.quantity} × ${component.internal_sku}`).join("；"), "fixed-bundle-card-components"),
        dlItem("冻结售价", planMember ? `${planMember.price_clp} CLP / 套` : null),
        dlItem("冻结套数", quantity),
        dlItem("冻结实际占用", Number.isInteger(quantity) && Number.isInteger(units) ? quantity * units : null));
    }
    row.append(identity, renderPictures(member, listing, values, historical), facts); return row;
  };
  const renderListing = (listing, payload) => {
    if (listing.channel === "paris") return renderParisListing(listing, payload);
    const query = payload?.query || null;
    const card = document.createElement("details"); card.className = "product-channel-listing";
    const disclosureKey = `${listing.channel_account_key}/${listing.listing_key}/${listing.external_listing_id || ""}`;
    retainDisclosureState(card, `listing:${disclosureKey}`);
    const disclosure = document.createElement("summary"); disclosure.className = "product-channel-listing-summary";
    const disclosureTitle = document.createElement("strong"); disclosureTitle.textContent = `Listing ${listing.external_listing_id || listing.listing_key}`;
    disclosure.append(disclosureTitle);
    const skuNames = [...new Set((listing.members || []).map((member) => {
      const current = effectiveMember(listing, member);
      const sku = current.internal_sku || "";
      const variant = current.variant_key || "";
      return sku && variant && sku !== variant ? `${sku}（${variant}）` : sku || variant;
    }).filter(Boolean))];
    const identity = document.createElement("span"); identity.className = "product-channel-listing-identity";
    const packageInfo = packagingInfo(listing);
    identity.textContent = packageInfo.kind === "fixed_bundle"
      ? `${packageInfo.label} · ${packageInfo.bundle.packaging_name || "固定组合"}`
      : skuNames.length ? `${skuNames.slice(0, 2).join("、")}${skuNames.length > 2 ? ` 等 ${skuNames.length} 个 SKU` : ""}` : "未关联 SKU";
    disclosure.append(identity);
    const saleMode = document.createElement("span");
    saleMode.className = `product-channel-sale-mode is-${packageInfo.kind}`;
    saleMode.textContent = packageInfo.label;
    disclosure.append(saleMode);
    if (!familyIdOf(payload)) {
      const noFamily = document.createElement("span"); noFamily.className = "product-channel-family-unavailable";
      noFamily.textContent = query?.snapshot ? "快照未返回 Family ID" : "未取得 Family ID";
      disclosure.append(noFamily);
    }
    const localDeleted = listing.lifecycle_status === "external_deleted";
    const isFresh = isFreshListingSnapshot(listing, payload);
    const values = snapshotValues(query);
    const remoteStatus = valueOf(values, ["status", "channel_status", "item_status"]);
    const deleted = isDeletedListing(listing, payload);
    const subStatuses = String(valueOf(values, ["sub_status"]) || "").split(",").map((part) => part.trim());
    const isPaused = isFresh && (remoteStatus === "paused" || subStatuses.includes("paused_by_seller"));
    const remoteLabel = deleted ? "渠道已删除" : isFresh ? listingStatusText(values) : remoteStatus ? `历史状态：${listingStatusText(values)}` : "渠道状态未知";
    const statusBadge = document.createElement("span");
    const platformStopped = isFresh && remoteStatus === "under_review" && subStatuses.includes("forbidden");
    statusBadge.className = `product-channel-disclosure-status${deleted ? " is-deleted" : isPaused ? " is-paused" : platformStopped ? " is-disabled" : remoteStatus === "active" && isFresh ? " is-active" : ""}`;
    statusBadge.textContent = localDeleted ? "已删除（本地记录）" : !listing.external_listing_id ? "尚未发布/未关联外部 ID" : isPaused && remoteStatus !== "paused" ? "暂停（卖家暂停）" : remoteLabel;
    disclosure.append(statusBadge);
    if (!localDeleted && listing.external_listing_id) {
      const localSummary = document.createElement("span"); localSummary.className = "product-channel-disclosure-local";
      localSummary.textContent = lifecycleNames[listing.lifecycle_status] || `本地状态（${listing.lifecycle_status || "unknown"}）`;
      disclosure.append(localSummary);
    }
    const summaryFacts = document.createElement("span"); summaryFacts.className = "product-channel-disclosure-facts";
    if (isFresh) {
      const price = valueOf(values, ["price", "price_clp"]);
      const currency = valueOf(values, ["currency_id", "currency"]);
      const quantity = valueOf(values, ["available_quantity", "available_units", "quantity"]);
      if (price !== null && price !== undefined) summaryFacts.append(text(`${price}${currency ? ` ${currency}` : ""}`));
      if (quantity !== null && quantity !== undefined) {
        if (summaryFacts.childNodes?.length) summaryFacts.append(document.createTextNode(" · "));
        else if (summaryFacts.textContent) summaryFacts.append(document.createTextNode(" · "));
        summaryFacts.append(document.createTextNode(`可售 ${quantity}`));
      }
    }
    const timestamp = isFresh ? query.queried_at : query?.snapshot?.observed_at;
    if (timestamp) {
      const queried = document.createElement("time"); queried.className = "product-channel-disclosure-time";
      const compactTimestamp = String(timestamp).replace(/\.\d+(?=Z|[+-]\d{2}:\d{2}$)/, "");
      queried.dateTime = String(timestamp); queried.textContent = `${isFresh ? "查询" : "历史数据"} · ${formatTime(compactTimestamp)}`; summaryFacts.append(queried);
    }
    if (summaryFacts.textContent) disclosure.append(summaryFacts);
    card.append(disclosure);
    const content = document.createElement("div"); content.className = "product-channel-listing-content";
    const head = document.createElement("header"); head.className = "product-channel-listing-head";
    const title = document.createElement("h4"); title.textContent = `Listing ${listing.external_listing_id || listing.listing_key}`;
    const local = document.createElement("span"); local.className = "badge badge-neutral"; local.textContent = listing.external_listing_id ? (lifecycleNames[listing.lifecycle_status] || `本地状态（${listing.lifecycle_status || "unknown"}）`) : "尚未发布/未关联外部 ID";
    head.append(title, local); content.append(head);
    const remoteBadge = document.createElement("span"); remoteBadge.className = `product-channel-remote-status${remoteStatus === "under_review" && subStatuses.includes("forbidden") ? " is-disabled" : ""}`; remoteBadge.textContent = isFresh ? listingStatusText(values) : remoteStatus ? `历史状态：${listingStatusText(values)}` : "渠道状态未知"; head.append(remoteBadge);
    const queryState = document.createElement("p"); queryState.className = `product-channel-query ${query?.query_status === "succeeded" && query.snapshot ? "is-success" : "is-failure"}`;
    if (!listing.external_listing_id) queryState.textContent = "尚未发布/未关联外部 ID，未发起渠道查询。";
    else if (payload?.error && query?.snapshot) queryState.textContent = `实时查询失败；以下为历史快照（${formatTime(query.snapshot.observed_at)}），不代表当前渠道状态`;
    else if (payload?.error) queryState.textContent = "实时查询失败；没有可用历史快照。";
    else if (!query) queryState.textContent = "账号已停用或暂未查询；未发起渠道请求。";
    else if (query.query_status === "succeeded" && query.snapshot) queryState.textContent = `实时查询成功 · ${formatTime(query.queried_at)}`;
    else if (query.query_status === "succeeded") queryState.textContent = "实时查询响应异常；没有可用历史快照。";
    else queryState.textContent = query.snapshot_is_stale ? `实时查询失败 · 以下为历史快照（${formatTime(query.snapshot?.observed_at)}），不代表当前渠道状态` : "实时查询失败 · 没有可用历史快照";
    content.append(queryState);
    if (isFresh && values.stock_query_status === "unavailable") {
      const stockNotice = document.createElement("p"); stockNotice.className = "hint";
      stockNotice.textContent = "库存暂无法查询；商品与审核状态已读取成功。库存未知不代表 0 件。";
      content.append(stockNotice);
    }
    const link = makeLink(valueOf(values, ["permalink", "url", "permalink_url"]), listing.channel); if (link) head.append(link);
    const summary = document.createElement("div"); summary.className = "product-channel-summary";
    if (!(listing.members || []).length) {
      const compactFacts = document.createElement("span"); compactFacts.textContent = `${valueOf(values, ["price", "price_clp"]) ?? "—"} ${valueOf(values, ["currency_id", "currency"]) ?? ""} · 可售 ${valueOf(values, ["available_quantity", "available_units", "quantity"]) ?? "—"} · 已售 ${valueOf(values, ["sold_quantity"]) ?? "—"}`; summary.append(compactFacts);
    }
    if (summary.children.length) content.append(summary);
    const canReportOnline = isFresh && !deleted && !localDeleted && !isPaused && !platformStopped;
    const moderation = renderModeration(values, { snapshotHistorical: Boolean(payload?.error || query?.snapshot_is_stale), listingStatus: canReportOnline ? remoteStatus : null });
    if (moderation) content.append(moderation);
    const more = document.createElement("details"); more.className = "product-channel-more";
    const moreLabel = document.createElement("summary"); moreLabel.textContent = "更多技术详情";
    const meta = document.createElement("dl"); meta.className = "product-channel-facts";
    meta.append(dlItem("Listing 外部 ID", listing.external_listing_id), dlItem("本地生命周期", listing.external_listing_id ? (lifecycleNames[listing.lifecycle_status] || listing.lifecycle_status) : "尚未发布/未关联外部 ID"), dlItem("渠道状态", statusText(remoteStatus)), dlItem("sub_status", tokenText(valueOf(values, ["sub_status"]))), dlItem("审核信息错误代码", valueOf(values, ["moderation.error_code"])), dlItem("UP ID", valueOf(values, ["user_product_id"])), dlItem("Family ID", valueOf(values, ["family_id"])), dlItem("Catalog Product ID", valueOf(values, ["catalog_product_id"])), dlItem("标签", valueOf(values, ["tags"])));
    more.append(moreLabel, meta);
    const tools = document.createElement("div"); tools.className = "product-channel-tools"; tools.append(more);
    if ((listing.members || []).length !== 1) {
      const sharedPictures = document.createElement("details"); sharedPictures.className = "product-channel-shared-pictures";
      const sharedLabel = document.createElement("summary"); sharedLabel.textContent = "链接公共图片";
      sharedPictures.append(sharedLabel, renderPictures({ internal_sku: "", variant_key: "", external_variant_id: null }, listing, values, Boolean(payload?.error || query?.snapshot_is_stale), true));
      tools.append(sharedPictures);
    }
    const members = document.createElement("ul"); members.className = "product-channel-members";
    for (const member of listing.members || []) members.append(renderMember(member, query, listing, Boolean(payload?.error || query?.snapshot_is_stale)));
    if (!(listing.members || []).length) members.append(renderMember({ internal_sku: listing.external_listing_id, variant_key: "", external_variant_id: null }, query, { ...listing, members: [null] }, Boolean(payload?.error || query?.snapshot_is_stale)));
    content.append(members, tools); card.append(content); return card;
  };
  const renderFamilyDisclosure = (accountKey, familyId, entries, { historyOnly = false } = {}) => {
    const family = document.createElement("details"); family.className = "product-channel-family";
    family.setAttribute("data-family-id", familyId);
    retainDisclosureState(family, `family:${selectedChannel}/${accountKey}/${familyId}`);
    const current = entries.filter(([listing, payload]) => !isDeletedListing(listing, payload));
    const deleted = entries.filter(([listing, payload]) => isDeletedListing(listing, payload));
    const staleEvidence = entries.some(([listing, payload]) => !isFreshListingSnapshot(listing, payload));
    const freshEvidence = entries.some(([listing, payload]) => isFreshListingSnapshot(listing, payload));
    const familyHistoryLabel = staleEvidence && !freshEvidence ? "历史快照" : staleEvidence ? "含历史归组" : "";
    const label = document.createElement("summary");
    const mainLabel = document.createElement("span"); mainLabel.className = "product-channel-family-title";
    const statusLabels = document.createElement("span"); statusLabels.className = "product-channel-family-statuses";
    const familyIdLabel = document.createElement("small"); familyIdLabel.className = "product-channel-family-id";
    const appendStatus = (name, count, tone = "") => {
      if (!count) return;
      const badge = document.createElement("span");
      badge.className = `product-channel-disclosure-status${tone ? ` ${tone}` : ""}`;
      badge.textContent = `${name} ${count}`; statusLabels.append(badge);
    };
    if (historyOnly) {
      mainLabel.textContent = "已删除 Family 组";
      appendStatus("已删除", deleted.length, "is-deleted");
    } else {
      const counts = familyStatusCounts(current);
      mainLabel.textContent = `商品组 · 当前 ${current.length} 条链接`;
      appendStatus("在线", counts.online, "is-active");
      appendStatus("暂停", counts.paused, "is-paused");
      appendStatus("其他状态", counts.other, "is-disabled");
      appendStatus("状态未知", counts.unknown);
      appendStatus("已删除", deleted.length, "is-deleted");
    }
    familyIdLabel.textContent = `Family ID ${familyId}${familyHistoryLabel ? ` · ${familyHistoryLabel}` : ""}`;
    label.append(mainLabel);
    if (statusLabels.children.length) label.append(statusLabels);
    label.append(familyIdLabel); family.append(label);
    const content = document.createElement("div"); content.className = "product-channel-family-content";
    if (historyOnly) {
      for (const [listing, payload] of deleted) content.append(renderListing(listing, payload));
    } else {
      for (const [listing, payload] of current) content.append(renderListing(listing, payload));
      if (deleted.length) {
        const history = document.createElement("details"); history.className = "product-channel-history product-channel-family-history";
        retainDisclosureState(history, `history:${selectedChannel}/${accountKey}/${familyId}`);
        const historyLabel = document.createElement("summary"); historyLabel.textContent = `此 Family 的已删除链接（${deleted.length}）`;
        history.append(historyLabel);
        for (const [listing, payload] of deleted) history.append(renderListing(listing, payload));
        content.append(history);
      }
    }
    family.append(content);
    return family;
  };
  const renderSelected = async () => {
    closeActiveGallery?.();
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
          const response = await fetch(`/api/v1/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.listing_key)}`, { signal, cache: "no-store", headers: { Accept: "application/json" } });
          if (!response.ok) throw new Error("request failed");
          const data = (await response.json()).data || {};
          if (signal.aborted) return;
          if (!data.listing || data.listing.listing_key !== listing.listing_key || data.listing.channel !== listing.channel || data.listing.channel_account_key !== listing.channel_account_key || data.listing.product_key !== listing.product_key || data.listing.external_listing_id !== listing.external_listing_id) throw new Error("invalid response");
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
      if (selectedChannel === "mercado_libre") {
        const editLink = document.createElement("a"); editLink.className = "button button-ghost";
        editLink.href = `/channel/content?channel_account_key=${encodeURIComponent(accountKey)}&product_key=${encodeURIComponent(productKey)}`;
        editLink.textContent = "编辑已发布标题与描述"; group.append(editLink);
      }
      if (account?.status === "disabled") { const note = document.createElement("p"); note.className = "muted"; note.textContent = "账号已停用，未发起渠道请求。"; group.append(note); }
      const families = new Map(); const ungroupedCurrent = []; const ungroupedDeleted = [];
      for (const entry of items) {
        const familyId = familyIdOf(entry[1]);
        if (!familyId) {
          (isDeletedListing(entry[0], entry[1]) ? ungroupedDeleted : ungroupedCurrent).push(entry);
          continue;
        }
        if (!families.has(familyId)) families.set(familyId, []);
        families.get(familyId).push(entry);
      }
      const deletedFamilies = [];
      for (const [familyId, entries] of families) {
        if (entries.some(([listing, payload]) => !isDeletedListing(listing, payload))) {
          group.append(renderFamilyDisclosure(accountKey, familyId, entries));
        } else {
          deletedFamilies.push(renderFamilyDisclosure(accountKey, familyId, entries, { historyOnly: true }));
        }
      }
      for (const [listing, payload] of ungroupedCurrent) group.append(renderListing(listing, payload));
      const fullyDeletedEntries = [...families.values()].filter((entries) => entries.every(([listing, payload]) => isDeletedListing(listing, payload)));
      const deletedCount = fullyDeletedEntries.reduce((count, entries) => count + entries.length, 0) + ungroupedDeleted.length;
      if (deletedCount) {
        const history = document.createElement("details"); history.className = "product-channel-history product-channel-account-history";
        retainDisclosureState(history, `history:${selectedChannel}/${accountKey}`);
        const historyLabel = document.createElement("summary"); historyLabel.textContent = `已删除商品 / Family ${deletedFamilies.length} 组 · ${deletedCount} 条链接${ungroupedDeleted.length ? ` · 未归组 ${ungroupedDeleted.length}` : ""}`;
        history.append(historyLabel);
        for (const family of deletedFamilies) history.append(family);
        for (const [listing, payload] of ungroupedDeleted) history.append(renderListing(listing, payload));
        group.append(history);
      }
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
    if (channel === selectedChannel) return;
    selectedChannel = channel;
    for (const button of tabs.querySelectorAll("[data-channel]")) button.ariaSelected = String(button.dataset.channel === selectedChannel);
    renderSelected();
  };
  const load = async () => {
    if (!productKey) return;
    if (controller) controller.abort(); controller = new AbortController(); const signal = controller.signal;
    status.textContent = "正在读取渠道关联…"; results.replaceChildren();
    try {
      const response = await fetch(`/api/v1/channel/products/${encodeURIComponent(productKey)}/listings`, { signal, cache: "no-store", headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error("request failed");
      const body = await response.json();
      if (signal.aborted) return;
      if (!body.data || body.data.product_key !== productKey || !Array.isArray(body.data.listings) || !Array.isArray(body.data.accounts)) throw new Error("invalid response");
      model = body.data || { listings: [], accounts: [] }; renderTabs();
      if (selectedChannel) await renderSelected();
    } catch (error) { if (error?.name !== "AbortError") status.textContent = "渠道关联读取失败，请刷新或重新进入该分区。"; }
  };
  window.addEventListener("pageshow", (event) => { if (event.persisted) load(); });
  window.addEventListener("pagehide", () => { if (controller) controller.abort(); closeActiveGallery?.(); });
  load();
}
