function shouldPreserveUnitConfirmation(preserveChecked, wasChecked, previousKey, targetKey) {
  return Boolean(preserveChecked && wasChecked && targetKey && previousKey === targetKey);
}

function resolveDisclosureOpen(previousOpen, defaultOpen = false) {
  return typeof previousOpen === "boolean" ? previousOpen : defaultOpen;
}

const FIXED_BUNDLE_MAX = 2147483647;
const FIXED_BUNDLE_SHA256 = /^[0-9a-f]{64}$/;

function indexPackagingListings(items, channelData) {
  const visibleAccounts = Array.isArray(channelData?.visible_accounts) ? channelData.visible_accounts : null;
  const accounts = new Map((visibleAccounts || []).filter((account) => account?.channel_account_key)
    .map((account) => [account.channel_account_key, account]));
  const byPackagingId = new Map();
  const unattributedAccounts = new Set();
  for (const item of Array.isArray(items) ? items : []) {
    if (typeof item?.packaging_id === "string") byPackagingId.set(item.packaging_id, {
      item, links: new Map(), deleted: [], accountCount: visibleAccounts === null ? null : accounts.size,
    });
  }
  for (const listing of Array.isArray(channelData?.listings) ? channelData.listings : []) {
    if (!accounts.has(listing?.channel_account_key) || !listing?.external_listing_id) continue;
    // Current audited bindings supersede the original, immutable publication snapshot.
    const effective = listing.effective_members;
    let evidence = listing.frozen_packaging;
    if (Array.isArray(effective) && effective.length) {
      const complete = Array.isArray(listing.members) && effective.length === listing.members.length
        && new Set(effective.map((row) => row.member_key)).size === effective.length
        && listing.members.every((member) => effective.some((row) => row.member_key === member.member_key));
      if (complete && effective.every((row) => row.target_kind === "single" && row.units_per_sale === 1
          && row.packaging_id == null)) continue;
      const first = effective[0];
      const kind = first.target_kind || "uniform";
      evidence = complete && ["uniform", "fixed_bundle"].includes(kind)
        && effective.every((row) => (row.target_kind || "uniform") === kind
          && row.packaging_id === first.packaging_id && row.packaging_version === first.packaging_version)
        ? { packaging_id: first.packaging_id, packaging_version: first.packaging_version, kind } : null;
    } else if (!evidence && Array.isArray(listing.frozen_plan_members) && listing.frozen_plan_members.length
        && listing.frozen_plan_members.length === listing.members?.length
        && listing.frozen_plan_members.every((row) => row.packaging_kind === "single" && row.units_per_sale === 1)) {
      continue; // Positively identified single units do not belong to a sales package.
    }
    if (!evidence || typeof evidence.packaging_id !== "string" || !Number.isSafeInteger(evidence.packaging_version)) {
      unattributedAccounts.add(listing.channel_account_key);
      continue;
    }
    const group = byPackagingId.get(evidence.packaging_id);
    const expectedKind = group?.item?.kind === "fixed_bundle" ? "fixed_bundle" : "uniform";
    if (group && evidence.kind !== expectedKind) {
      unattributedAccounts.add(listing.channel_account_key);
      continue;
    }
    if (!group) continue;
    if (listing.lifecycle_status === "external_deleted") {
      group.deleted.push({ listing, packagingVersion: evidence.packaging_version });
      continue;
    }
    const rows = group.links.get(listing.channel_account_key) || [];
    rows.push({ listing, packagingVersion: evidence.packaging_version, queryState: { state: "pending", stale: false } });
    group.links.set(listing.channel_account_key, rows);
  }
  return { visibleAccounts, accounts, byPackagingId, unattributedAccounts };
}

async function runWithConcurrency(items, limit, worker) {
  const results = new Array(items.length);
  let next = 0;
  const workers = Array.from({ length: Math.min(Math.max(1, limit), items.length) }, async () => {
    while (next < items.length) {
      const index = next++;
      try { results[index] = await worker(items[index], index); }
      catch (error) { results[index] = { error }; }
    }
  });
  await Promise.all(workers);
  return results;
}

function listingQueryState(payload) {
  const query = payload?.query;
  const snapshot = query?.snapshot;
  const channelStatus = snapshot?.values?.channel_status;
  if (typeof channelStatus !== "string" || !channelStatus) return { state: "unknown", raw: null, stale: true };
  const stale = query?.query_status !== "succeeded" || query?.snapshot_is_stale === true;
  return { state: translateChannelStatus(channelStatus), raw: channelStatus, stale };
}

function translateChannelStatus(value) {
  return ({
    active: "在线", paused: "暂停", closed: "已关闭", under_review: "审核中",
    inactive: "未激活", not_yet_active: "尚未激活", stopped: "已停止", deleted: "已删除",
    pending: "待处理", rejected: "已拒绝", unknown: "未知",
  })[value] || "unknown";
}

function summarizeListingStatuses(rows) {
  const values = Array.isArray(rows) ? rows : [];
  const states = values.map((row) => row?.queryState).filter(Boolean);
  return {
    paused: states.some((entry) => entry.raw === "paused"),
    unknown: states.length < values.length
      || states.some((entry) => entry.state === "unknown" || entry.state === "pending"),
    stale: states.some((entry) => entry.stale),
    knownStates: [...new Set(states.filter((entry) => entry.state !== "unknown" && entry.state !== "pending")
      .map((entry) => entry.state))],
  };
}

function carryListingQueryStates(next, previous) {
  for (const [packagingId, group] of next?.byPackagingId || []) {
    const priorGroup = previous?.byPackagingId?.get(packagingId);
    if (!priorGroup) continue;
    for (const [accountKey, rows] of group.links) {
      const priorRows = priorGroup.links.get(accountKey) || [];
      for (const row of rows) {
        const prior = priorRows.find((candidate) => candidate.listing.listing_key === row.listing.listing_key);
        if (prior?.queryState && prior.queryState.state !== "pending") {
          row.queryState = { ...prior.queryState, stale: true };
        }
      }
    }
  }
  return next;
}

function normalizeFixedBundleComponents(selected, skuOptions) {
  if (!Array.isArray(selected)) return { ok: false, reason: "invalid_selection", components: [], total: 0 };
  const active = new Set((Array.isArray(skuOptions) ? skuOptions : []).map((item) => item?.sku).filter(Boolean));
  const seen = new Set();
  const components = [];
  let total = 0;
  for (const row of selected) {
    const sku = row?.internal_sku;
    const quantity = row?.quantity;
    if (typeof sku !== "string" || !sku || !active.has(sku)) {
      return { ok: false, reason: "sku_unavailable", components: [], total };
    }
    if (seen.has(sku)) return { ok: false, reason: "duplicate_sku", components: [], total };
    if (!Number.isSafeInteger(quantity) || quantity < 1 || quantity > FIXED_BUNDLE_MAX) {
      return { ok: false, reason: "invalid_quantity", components: [], total };
    }
    seen.add(sku);
    total += quantity;
    if (total > FIXED_BUNDLE_MAX) return { ok: false, reason: "quantity_overflow", components: [], total };
    components.push({ internal_sku: sku, quantity });
  }
  components.sort((a, b) => a.internal_sku.localeCompare(b.internal_sku));
  if (components.length < 1 || total < 2) return { ok: false, reason: "bundle_too_small", components, total };
  return { ok: true, reason: "", components, total };
}

function fixedBundleMediaReadiness(heroSha, detailShas) {
  const hasHero = typeof heroSha === "string" && FIXED_BUNDLE_SHA256.test(heroSha);
  const details = [...new Set((Array.isArray(detailShas) ? detailShas : [])
    .filter((sha) => typeof sha === "string" && FIXED_BUNDLE_SHA256.test(sha)))];
  const issues = [];
  if (!hasHero) issues.push("missing_hero");
  if (!details.length) issues.push("missing_detail");
  return { ready: issues.length === 0, issues, hero_sha256: hasHero ? heroSha : null, detail_sha256s: details };
}

function fixedBundlePutBody({ item = null, name, components, heroSha, detailShas, expectedRevisionId, baseUnitConfirmed }) {
  const media = fixedBundleMediaReadiness(heroSha, detailShas);
  return {
    ...(item?.packaging_id ? { packaging_id: item.packaging_id } : {}),
    kind: "fixed_bundle",
    name: typeof name === "string" ? name.trim() : "",
    components: Array.isArray(components) ? components.map((part) => ({
      internal_sku: part.internal_sku, quantity: part.quantity,
    })) : [],
    hero_sha256: media.hero_sha256,
    detail_sha256s: media.detail_sha256s,
    expected_version: item ? item.version : 0,
    expected_product_revision_id: expectedRevisionId,
    base_unit_confirmed: baseUnitConfirmed === true,
  };
}

function fixedBundleReadinessSummary(readiness) {
  if (readiness?.ready === true) return { text: "发布资料齐备", state: "ready" };
  const issues = Array.isArray(readiness?.issues) ? readiness.issues : [];
  const missingHero = issues.some((issue) => issue?.field === "hero_sha256" || issue?.reason === "missing_hero");
  const missingDetails = issues.some((issue) => issue?.field === "detail_sha256s" || issue?.reason === "missing_detail");
  const missing = [];
  if (missingHero) missing.push("主图");
  if (missingDetails) missing.push("详情图");
  if (missing.length) return { text: `待补${missing.join("、")}`, state: "pending" };
  return { text: "需重新核对", state: "review" };
}

function selectFixedBundleMediaRole(draft, role, sha256, selected) {
  let heroSha = draft?.heroSha || null;
  const detailShas = new Set(draft?.detailShas || []);
  if (role === "hero") {
    heroSha = selected ? sha256 : null;
    if (selected) detailShas.delete(sha256);
  } else if (role === "detail") {
    if (selected) {
      detailShas.add(sha256);
      if (heroSha === sha256) heroSha = null;
    } else detailShas.delete(sha256);
  }
  return { heroSha, detailShas };
}

function galleryUploadErrorText(payload) {
  const reason = payload?.error?.details?.reason || payload?.details?.reason || payload?.error?.code || "";
  const messages = {
    below_min_side: "图片短边至少需要 800 像素，请选择或导出更高分辨率的图片。",
    not_square_or_portrait: "素材库只接受正方形或竖图，请裁剪图片后重试。",
    unsupported_media_format: "图片格式不受支持，请使用 JPEG、PNG 或 WebP。",
    unsupported_format: "图片格式不受支持，请使用 JPEG、PNG 或 WebP。",
    invalid_format: "图片格式不受支持，请使用 JPEG、PNG 或 WebP。",
    undecodable: "无法读取这张图片，请重新导出为 JPEG、PNG 或 WebP 后重试。",
    animated: "暂不支持动图，请导出为静态 JPEG、PNG 或 WebP 后重试。",
    too_large: "图片超出处理限制，请缩小像素或选择不超过 20 MiB 的文件。",
    empty: "文件内容为空，请选择有效图片后重试。",
    missing_file: "没有收到图片文件，请重新选择后上传。",
    too_many_files: "请逐张上传图片后再重试。",
    unknown_field: "上传内容不符合要求，请只选择图片文件后重试。",
    product_write_required: "当前账号没有素材库上传权限，请联系管理员确认权限。",
    permission_denied: "当前账号没有素材库上传权限，请联系管理员确认权限。",
    product_missing: "找不到当前商品，请刷新页面后重试。",
  };
  return messages[reason] || "图片上传失败，请检查图片格式、尺寸或权限后重试。";
}

const root = globalThis.document?.querySelector("[data-sales-packaging]");
if (root) initialize(root);
if (typeof module !== "undefined" && module.exports) module.exports = {
  shouldPreserveUnitConfirmation,
  resolveDisclosureOpen,
  normalizeFixedBundleComponents,
  fixedBundleMediaReadiness,
  fixedBundlePutBody,
  fixedBundleReadinessSummary,
  selectFixedBundleMediaRole,
  galleryUploadErrorText,
  indexPackagingListings,
  runWithConcurrency,
  listingQueryState,
  translateChannelStatus,
  summarizeListingStatuses,
  carryListingQueryStates,
};

function initialize(root) {
  const productKey = root.dataset.productKey;
  const revisionId = root.dataset.productRevisionId;
  const base = `/api/v1/products/${encodeURIComponent(productKey)}/sales-packagings`;
  const status = root.querySelector("[data-packaging-status]");
  const itemsHost = root.querySelector("[data-packaging-items]");
  const form = root.querySelector("[data-packaging-form]");
  const formTitle = root.querySelector("[data-packaging-form-title]");
  const units = root.querySelector("[data-packaging-units]");
  const hero = root.querySelector("[data-packaging-hero]");
  const error = root.querySelector("[data-packaging-error]");
  const unitCheck = root.querySelector("[data-unit-check]");
  const unitReason = root.querySelector("[data-unit-reason]");
  const unitConfirmed = root.querySelector("[data-unit-confirm]");
  const skuHost = root.querySelector("[data-packaging-skus]");
  const fixedForm = root.querySelector("[data-fixed-bundle-form]");
  const fixedTitle = root.querySelector("[data-fixed-bundle-title]");
  const fixedName = root.querySelector("[data-fixed-bundle-name]");
  const fixedComponentsHost = root.querySelector("[data-fixed-bundle-components]");
  const fixedTotal = root.querySelector("[data-fixed-bundle-total]");
  const fixedGalleryHero = root.querySelector("[data-fixed-bundle-hero-options]");
  const fixedGalleryDetails = root.querySelector("[data-fixed-bundle-detail-options]");
  const fixedMediaReadiness = root.querySelector("[data-fixed-bundle-media-readiness]");
  const fixedPreview = root.querySelector("[data-fixed-bundle-preview]");
  const fixedPublishHint = root.querySelector("[data-fixed-bundle-publish-hint]");
  const fixedError = root.querySelector("[data-fixed-bundle-error]");
  const fixedUploadInput = root.querySelector("[data-fixed-bundle-upload-input]");
  const fixedUploadStatus = root.querySelector("[data-fixed-bundle-upload-status]");
  const fixedUploadRetries = root.querySelector("[data-fixed-bundle-upload-retries]");
  const canWrite = root.dataset.canWrite === "1";
  let current = null;
  let editing = null;
  let fixedEditing = null;
  let skuOptions = [];
  let galleryAssets = [];
  let galleryLoadError = false;
  let fixedDraft = { name: "", selected: new Map(), heroSha: null, detailShas: new Set() };
  let fixedStep = 1;
  let expectedRevisionId = revisionId;
  let basisBlocked = false;
  let pendingWrite = null;
  let pendingFixedWrite = null;
  let fixedWriteUnknown = false;
  const pendingUploads = new Map();
  let channelStatusData = null;
  let channelStatusLoadError = false;
  let statusGeneration = 0;

  function key() {
    return globalThis.crypto?.randomUUID?.() || `pkg-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }
  async function request(path, { method = "GET", body, idempotencyKey, timeoutMs, noStore = false } = {}) {
    const headers = {};
    if (method !== "GET") {
      headers["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
      headers["Idempotency-Key"] = idempotencyKey || key();
      headers["Content-Type"] = "application/json";
    }
    let response;
    try {
      response = await fetch(path, {
        method, headers, body: body === undefined ? undefined : JSON.stringify(body),
        ...(method === "GET" && noStore ? { cache: "no-store" } : {}),
        ...(timeoutMs && typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function"
          ? { signal: AbortSignal.timeout(timeoutMs) } : {}),
      });
    }
    catch { const failure = new Error("连接中断，暂时无法确认保存结果。请保持内容不变并重试。"); failure.unknown = true; throw failure; }
    let payload = null;
    try { payload = await response.json(); } catch { /* keep stable error below */ }
    if (!response.ok) throw new Error(errorText(payload));
    return payload?.data ?? payload;
  }
  function errorText(payload) {
    const reason = payload?.error?.details?.reason || payload?.details?.reason || payload?.error?.code || "";
    const messages = {
      product_revision_conflict: "商品 Revision 已变化，请刷新后重新核对单位并再保存。",
      version_conflict: "包装已被其他操作更新，请刷新列表后重试。",
      packaging_units_conflict: "这个件数已经有包装配置，请在列表中编辑现有包装。",
      units_per_sale_immutable: "已保存的每套件数不可修改；请新建另一种件数的包装。",
      sku_not_active_for_product: "所选 SKU 已不属于当前活动商品，请刷新 SKU 列表后重试。",
      hero_version_product_mismatch: "所选主图版本不属于当前商品，请重新选择。",
      unit_basis_confirmation_required: "请先确认商品的基础库存单位为单件。",
      existing_multi_unit_product: "商品资料记录了多件基础单位，不能按单件包装规则创建或启用包装。",
      conflicting_unit_basis: "商品资料中的包装单位存在冲突，不能创建或启用销售包装。",
      invalid_units_per_sale: "每套件数必须是 2 或以上的整数。",
      invalid_bundle_components: "组合 SKU 或件数有误，请返回第一步核对。",
      duplicate_component_sku: "同一个实物 SKU 只能在组合中出现一次，请调整该 SKU 的件数。",
      invalid_bundle_media: "组合图片标识无效，请重新从当前商品素材库选择。",
      packaging_version_conflict: "组合配置已更新，请刷新列表后重新核对。",
      sale_identity_conflict: "该渠道销售规格身份已发生变化，请刷新后重新核对。",
    };
    return messages[reason] || "保存未完成。请检查商品、SKU 与版本状态后重试。";
  }
  function text(tag, value, className) {
    const node = document.createElement(tag);
    node.textContent = value == null ? "" : String(value);
    if (className) node.className = className;
    return node;
  }
  function skuLabel(sku) {
    const option = skuOptions.find((item) => item.sku === sku);
    if (!option) return sku;
    const variant = [option.style, option.color, option.size].filter(Boolean).join(" · ");
    return variant ? `${variant} · ${sku}` : sku;
  }
  function skuSpecLabel(sku) {
    const option = skuOptions.find((item) => item.sku === sku);
    if (!option) return `SKU ${sku}`;
    return [option.style, option.color, option.size].filter(Boolean).join(" · ") || `SKU ${sku}`;
  }
  function selectedFixedRows() {
    return [...fixedDraft.selected.entries()].map(([internal_sku, quantity]) => ({ internal_sku, quantity }));
  }
  function fixedSelectionResult() {
    return normalizeFixedBundleComponents(selectedFixedRows(), skuOptions);
  }
  function updateFixedTotal() {
    if (!fixedTotal) return;
    const result = fixedSelectionResult();
    if (result.ok) fixedTotal.textContent = `每套共 ${result.total} 件 · 已选 ${result.components.length} 个实物 SKU`;
    else if (result.reason === "bundle_too_small") fixedTotal.textContent = `每套共 ${result.total} 件 · 至少选择 2 件`;
    else if (result.reason === "quantity_overflow") fixedTotal.textContent = "件数超过允许上限，请减少数量。";
    else if (result.reason === "invalid_quantity") fixedTotal.textContent = "每个 SKU 的数量须为 1 至 2,147,483,647 的整数。";
    else fixedTotal.textContent = `每套共 ${result.total} 件 · 请选择至少一个活动 SKU`;
  }
  function renderFixedComponents() {
    if (!fixedComponentsHost) return;
    fixedComponentsHost.replaceChildren();
    if (!skuOptions.length) {
      fixedComponentsHost.append(text("p", "当前商品没有可选的活动实物 SKU。", "muted"));
      updateFixedTotal();
      return;
    }
    for (const option of skuOptions) {
      const row = document.createElement("div");
      row.className = "fixed-bundle-component";
      const checkLabel = document.createElement("label");
      checkLabel.className = "fixed-bundle-component-select";
      const check = document.createElement("input");
      check.type = "checkbox";
      check.dataset.fixedBundleSku = option.sku;
      check.checked = fixedDraft.selected.has(option.sku);
      check.disabled = !canWrite || fixedWriteUnknown;
      const thumb = document.createElement("span");
      thumb.className = "fixed-bundle-sku-thumb";
      if (option.thumbnailSha) {
        const image = document.createElement("img");
        image.src = `/api/v1/products/${encodeURIComponent(productKey)}/gallery/${encodeURIComponent(option.thumbnailSha)}`;
        image.alt = `${skuLabel(option.sku)} 图片证据`;
        image.loading = "lazy";
        thumb.append(image);
      } else {
        thumb.append(text("span", "无缩略图", "fixed-bundle-no-thumb"));
      }
      const details = document.createElement("span");
      details.className = "fixed-bundle-component-copy";
      details.append(text("strong", [option.style, option.color, option.size].filter(Boolean).join(" · ") || "规格未命名"));
      details.append(text("small", `实物 SKU：${option.sku}`));
      checkLabel.append(check, thumb, details);
      const quantityLabel = document.createElement("label");
      quantityLabel.className = "fixed-bundle-component-quantity";
      quantityLabel.append(text("span", "每套件数"));
      const quantity = document.createElement("input");
      quantity.type = "number";
      quantity.min = "1";
      quantity.max = String(FIXED_BUNDLE_MAX);
      quantity.step = "1";
      quantity.inputMode = "numeric";
      quantity.setAttribute("aria-label", `${skuLabel(option.sku)} 每套件数`);
      quantity.value = String(fixedDraft.selected.get(option.sku) || 1);
      quantity.disabled = !canWrite || fixedWriteUnknown || !check.checked;
      check.addEventListener("change", () => {
        if (check.checked) fixedDraft.selected.set(option.sku, Number(quantity.value) || 1);
        else fixedDraft.selected.delete(option.sku);
        quantity.disabled = !check.checked || !canWrite || fixedWriteUnknown;
        updateFixedTotal();
      });
      quantity.addEventListener("input", () => {
        if (check.checked) fixedDraft.selected.set(option.sku, quantity.value === "" ? NaN : Number(quantity.value));
        updateFixedTotal();
      });
      quantityLabel.append(quantity);
      row.append(checkLabel, quantityLabel);
      fixedComponentsHost.append(row);
    }
    updateFixedTotal();
  }
  function mediaReadinessText(readiness) {
    const issues = Array.isArray(readiness?.issues) ? readiness.issues : [];
    const mediaMissing = issues.some((issue) => ["hero_sha256", "detail_sha256s", "hero", "details"].includes(issue?.field)
      || ["missing_hero", "missing_detail", "hero_required", "detail_required"].includes(issue?.reason));
    if (readiness?.ready === true) return "组合图片检查已通过。";
    if (mediaMissing || !readiness) return "组合可先暂存；补齐主图和至少一张详情图后，再检查发布资格。";
    return "组合可暂存；发布资格尚未通过检查。请先处理组合图片检查项。";
  }
  function updateFixedMediaReadiness() {
    if (!fixedMediaReadiness) return;
    const local = fixedBundleMediaReadiness(fixedDraft.heroSha, [...fixedDraft.detailShas]);
    fixedMediaReadiness.textContent = local.ready
      ? "已选择主图和详情图。保存后由服务端确认发布检查结果。"
      : "组合可先暂存；补齐主图和至少一张详情图后，再检查发布资格。";
  }
  function renderGalleryOptions(focusSelection = null) {
    if (!fixedGalleryHero || !fixedGalleryDetails) return;
    fixedGalleryHero.replaceChildren();
    fixedGalleryDetails.replaceChildren();
    if (!galleryAssets.length) {
      const emptyCopy = galleryLoadError
        ? "素材库暂时无法读取。可刷新页面后重试；组合组成不会丢失。"
        : "素材库暂无图片；可以上传后再选择，或先暂存缺图组合。";
      fixedGalleryHero.append(text("p", emptyCopy, "muted"));
      fixedGalleryDetails.append(text("p", emptyCopy, "muted"));
      updateFixedMediaReadiness();
      return;
    }
    for (const asset of galleryAssets) {
      const addChoice = (host, kind, selected) => {
        const label = document.createElement("label");
        label.className = `fixed-bundle-gallery-choice${selected ? " is-selected" : ""}`;
        const input = document.createElement("input");
        input.type = kind === "hero" ? "radio" : "checkbox";
        input.name = kind === "hero" ? "fixed-bundle-hero" : "fixed-bundle-detail";
        input.dataset.fixedBundleRole = kind;
        input.value = asset.sha256;
        input.checked = selected;
        input.disabled = !canWrite || fixedWriteUnknown;
        const image = document.createElement("img");
        image.src = `/api/v1/products/${encodeURIComponent(productKey)}/gallery/${encodeURIComponent(asset.sha256)}`;
        image.alt = asset.basename || "商品素材";
        image.loading = "lazy";
        const caption = document.createElement("span");
        caption.textContent = asset.basename || `${asset.sha256.slice(0, 12)}…`;
        label.append(input, image, caption);
        input.addEventListener("change", () => {
          const next = selectFixedBundleMediaRole(fixedDraft, kind, asset.sha256, input.checked);
          fixedDraft.heroSha = next.heroSha;
          fixedDraft.detailShas = next.detailShas;
          renderGalleryOptions({ role: kind, sha256: asset.sha256 });
        });
        host.append(label);
      };
      addChoice(fixedGalleryHero, "hero", fixedDraft.heroSha === asset.sha256);
      addChoice(fixedGalleryDetails, "detail", fixedDraft.detailShas.has(asset.sha256));
    }
    updateFixedMediaReadiness();
    if (focusSelection) {
      const target = [...fixedForm.querySelectorAll("[data-fixed-bundle-role]")]
        .find((input) => input.dataset.fixedBundleRole === focusSelection.role && input.value === focusSelection.sha256);
      target?.focus();
    }
  }
  async function loadGallery() {
    try {
      const result = await request(`/api/v1/products/${encodeURIComponent(productKey)}/gallery`);
      const assets = Array.isArray(result) ? result : Array.isArray(result?.items) ? result.items : [];
      galleryAssets = assets.filter((asset) => asset && typeof asset.sha256 === "string" && FIXED_BUNDLE_SHA256.test(asset.sha256))
        .map((asset) => ({ sha256: asset.sha256, basename: typeof asset.basename === "string" ? asset.basename : "" }));
      galleryLoadError = false;
    } catch {
      galleryLoadError = true;
    }
    if (fixedForm && !fixedForm.hidden) renderGalleryOptions();
    return galleryAssets;
  }
  function setFixedStep(step, { focus = true } = {}) {
    fixedStep = Math.min(3, Math.max(1, step));
    for (const section of fixedForm.querySelectorAll("[data-fixed-step]")) {
      section.hidden = Number(section.dataset.fixedStep) !== fixedStep;
    }
    for (const indicator of fixedForm.querySelectorAll("[data-fixed-step-indicator]")) {
      const active = Number(indicator.dataset.fixedStepIndicator) === fixedStep;
      if (active) indicator.setAttribute("aria-current", "step");
      else indicator.removeAttribute("aria-current");
    }
    const back = fixedForm.querySelector("[data-fixed-bundle-back]");
    const next = fixedForm.querySelector("[data-fixed-bundle-next]");
    const save = fixedForm.querySelector("[data-fixed-bundle-save]");
    back.hidden = fixedStep === 1;
    next.hidden = fixedStep === 3;
    save.hidden = fixedStep !== 3;
    if (fixedStep === 3) renderFixedPreview();
    if (focus) {
      const section = fixedForm.querySelector(`[data-fixed-step="${fixedStep}"]`);
      (section?.querySelector("input:not([type=hidden]):not(:disabled), button:not(:disabled)")
        || section?.querySelector("h4"))?.focus?.();
    }
  }
  function renderFixedPreview() {
    fixedPreview.replaceChildren();
    const selection = fixedSelectionResult();
    fixedPreview.append(text("p", `组合名称：${fixedDraft.name.trim() || "待填写"}`, "fixed-bundle-preview-title"));
    if (!selection.ok) fixedPreview.append(text("p", selection.reason === "bundle_too_small"
      ? "每套至少需要 2 件实物。" : "请返回第一步核对 SKU 和数量。", "hint"));
    const list = document.createElement("ul");
    for (const component of selection.components) {
      list.append(text("li", `${skuLabel(component.internal_sku)} × ${component.quantity}`));
    }
    fixedPreview.append(list, text("p", `每套合计 ${selection.total} 件`));
    const heroName = galleryAssets.find((asset) => asset.sha256 === fixedDraft.heroSha)?.basename || "未选择";
    fixedPreview.append(text("p", `主图：${heroName}`));
    const details = [...fixedDraft.detailShas].map((sha) => galleryAssets.find((asset) => asset.sha256 === sha)?.basename || sha.slice(0, 12));
    fixedPreview.append(text("p", `详情图：${details.join("、") || "未选择"}`));
    const localReady = fixedBundleMediaReadiness(fixedDraft.heroSha, [...fixedDraft.detailShas]).ready;
    fixedPublishHint.textContent = localReady
      ? "图片已选择；保存后仍以服务端发布检查结果为准。"
      : "此组合可先暂存。补齐整套主图和至少一张详情图后，再检查发布资格。";
  }
  function renderPendingUploadRetries() {
    fixedUploadRetries.replaceChildren();
    for (const [fingerprint, pending] of pendingUploads) {
      const row = document.createElement("div");
      row.className = "fixed-bundle-upload-retry";
      row.append(text("span", `${pending.file.name}：上传结果待确认`));
      const retry = text("button", "重试同一上传", "button button-ghost");
      retry.type = "button";
      retry.disabled = !canWrite || fixedWriteUnknown;
      retry.addEventListener("click", async () => {
        retry.disabled = true;
        await uploadOneFile(fingerprint, pending);
      });
      row.append(retry);
      fixedUploadRetries.append(row);
    }
  }
  function uploadFingerprint(file) {
    return `${file.name}:${file.size}:${file.lastModified}`;
  }
  async function uploadOneFile(fingerprint, pending) {
    if (!canWrite) return;
    fixedUploadStatus.textContent = `正在上传 ${pending.file.name}…`;
    const headers = {
      "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]')?.content || "",
      "Idempotency-Key": pending.key,
    };
    const body = new FormData();
    body.append("file", pending.file);
    let response;
    try {
      response = await fetch(`/api/v1/products/${encodeURIComponent(productKey)}/gallery`, { method: "POST", headers, body });
    } catch {
      fixedUploadStatus.textContent = "连接中断，上传结果待确认。可用同一文件重试，组成和图片选择会保留。";
      pendingUploads.set(fingerprint, pending);
      renderPendingUploadRetries();
      return;
    }
    let payload = null;
    try { payload = await response.json(); } catch { /* keep static failure text */ }
    if (!response.ok && (response.status >= 500 || response.status === 408 || response.status === 429)) {
      fixedUploadStatus.textContent = "服务器尚未确认上传结果。请保持当前图片和组成，并用同一文件重试。";
      pendingUploads.set(fingerprint, pending);
      renderPendingUploadRetries();
      return;
    }
    if (!response.ok) {
      pendingUploads.delete(fingerprint);
      fixedUploadStatus.textContent = galleryUploadErrorText(payload);
      renderPendingUploadRetries();
      return;
    }
    const data = payload?.data ?? payload;
    if (!data || typeof data.sha256 !== "string" || !FIXED_BUNDLE_SHA256.test(data.sha256)) {
      fixedUploadStatus.textContent = "上传已返回，但图片标识未能确认。请保留页面并重试同一上传。";
      pendingUploads.set(fingerprint, pending);
      renderPendingUploadRetries();
      return;
    }
    pendingUploads.delete(fingerprint);
    if (!galleryAssets.some((asset) => asset.sha256 === data.sha256)) {
      galleryAssets.unshift({ sha256: data.sha256, basename: pending.file.name });
    }
    renderGalleryOptions();
    renderPendingUploadRetries();
    fixedUploadStatus.textContent = `${pending.file.name} 已加入素材库；请在主图和详情图列表中明确选择。`;
  }
  function selectedSkus() {
    return [...root.querySelectorAll("[data-packaging-sku]:checked")].map((input) => input.value);
  }
  function renderSkus(selected = null) {
    skuHost.replaceChildren();
    if (!skuOptions.length) { skuHost.append(text("p", "当前商品没有已分配 internal SKU 的活动变体。", "muted")); return; }
    const active = selected === null ? new Set(skuOptions.map((item) => item.sku)) : new Set(selected);
    for (const item of skuOptions) {
      const label = document.createElement("label"); label.className = "packaging-sku-option";
      const input = document.createElement("input"); input.type = "checkbox"; input.dataset.packagingSku = ""; input.value = item.sku; input.checked = active.has(item.sku);
      const copy = document.createElement("span"); copy.append(text("strong", item.sku));
      copy.append(text("small", [item.style, item.color, item.size].filter(Boolean).join(" · ") || "默认规格"));
      label.append(input, copy); skuHost.append(label);
    }
  }
  async function loadSkus() {
    const result = await request(`/api/v1/products/${encodeURIComponent(productKey)}/media-workspace`);
    const workspace = result?.data ?? result;
    skuOptions = [];
    for (const style of workspace?.styles || []) {
      if (style.status !== "active") continue;
      for (const variant of style.variants || []) {
        if (variant.status !== "active" || !variant.internal_sku) continue;
        const evidence = (variant.detail_media || []).find((media) => typeof media?.sha256 === "string" && FIXED_BUNDLE_SHA256.test(media.sha256));
        skuOptions.push({ sku: variant.internal_sku, style: style.name || style.style_key,
          color: variant.dimensions?.color, size: variant.dimensions?.size, thumbnailSha: evidence?.sha256 || null });
      }
    }
    renderSkus();
    renderFixedComponents();
    return workspace?.revision_id;
  }
  function hasCurrentConfirmation(item, revision = expectedRevisionId) {
    const evidence = item?.basis_evidence;
    return item?.unit_basis_revision_id === revision && evidence?.source === "user_confirmation"
      && evidence?.product_revision_id === revision;
  }
  function setUnitCheck(data, item = null, { preserveChecked = false, showForAction = false } = {}) {
    const wasChecked = unitConfirmed.checked;
    const stale = data.items?.some((item) => item.unit_basis_revision_id && item.unit_basis_revision_id !== revisionId);
    const revisionChanged = Boolean(data.current_product_revision_id && data.current_product_revision_id !== revisionId);
    if (data.current_product_revision_id) expectedRevisionId = data.current_product_revision_id;
    const reason = data.unit_basis_blocked_reason;
    const blocked = ["existing_multi_unit_product", "conflicting_unit_basis"].includes(reason);
    basisBlocked = blocked;
    for (const newButton of root.querySelectorAll("[data-packaging-new], [data-fixed-bundle-new]")) newButton.disabled = blocked || !canWrite;
    const needed = Boolean((data.unit_basis_confirmation_required || stale || revisionChanged)
      && !hasCurrentConfirmation(item, expectedRevisionId));
    const previousKey = unitCheck.dataset.confirmationKey || "";
    const targetKey = needed && !blocked ? `${expectedRevisionId}:${item?.packaging_id || "new"}` : "";
    const showCheck = !form.hidden || !fixedForm.hidden || showForAction;
    unitCheck.hidden = !showCheck || (!needed && !blocked);
    unitConfirmed.checked = shouldPreserveUnitConfirmation(preserveChecked, wasChecked, previousKey, targetKey);
    unitCheck.dataset.confirmationKey = targetKey;
    root.querySelector("[data-unit-confirm-row]").hidden = blocked || !needed;
    unitConfirmed.required = needed && !blocked;
    const knownReason = {
      unit_basis_unknown: "商品资料未能证明库存单位是单件。请人工核对后勾选确认；未确认前不能保存。",
      existing_multi_unit_product: "商品资料记录了多件基础单位，不能按单件包装规则创建或启用包装。",
      conflicting_unit_basis: "商品资料中的包装单位存在冲突，不能创建或启用销售包装。",
    }[reason];
    unitReason.textContent = blocked ? knownReason :
      revisionChanged || stale ? "商品 Revision 已变化。请重新核对当前基础库存单位后确认。" :
      needed ? "请核对该商品库存中的 1 件代表 1 件单品，再勾选确认。" : "";
  }
  function render(data, { preserveUI = false } = {}) {
    const openState = new Map();
    if (preserveUI) for (const details of itemsHost.querySelectorAll("details[data-ui-key]")) {
      openState.set(details.dataset.uiKey, details.open);
    }
    current = data;
    if (!preserveUI) setUnitCheck(data);
    itemsHost.replaceChildren();
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) itemsHost.append(text("p", "还没有销售包装。新建后可选择适用 SKU。", "muted"));
    for (const item of items) {
      if (item.kind === "fixed_bundle") {
        const card = document.createElement("details");
        card.dataset.uiKey = `card:${item.packaging_id}`;
        card.className = `packaging-card fixed-bundle-card${item.active ? "" : " is-inactive"}`;
        const summary = document.createElement("summary");
        const components = Array.isArray(item.components) ? item.components : [];
        const specs = components.map((component) => `${skuSpecLabel(component.internal_sku)} × ${component.quantity}`);
        const visibleSpecs = specs.slice(0, 3);
        if (specs.length > 3) visibleSpecs.push(`另有 ${specs.length - 3} 项`);
        summary.append(text("strong", item.name || "固定组合"));
        summary.append(text("span", visibleSpecs.join("；") || "未配置组成", "packaging-card-count fixed-bundle-card-specs"));
        summary.append(text("span", item.active ? "启用中" : "已停用", "packaging-state"));
        const readiness = item.publish_readiness;
        const readinessSummary = fixedBundleReadinessSummary(readiness);
        const readinessStatus = text("span", readinessSummary.text, `fixed-bundle-readiness is-${readinessSummary.state}`);
        readinessStatus.setAttribute("aria-label", `发布准备状态：${readinessSummary.text}；不代表渠道已发布`);
        summary.append(readinessStatus);
        const channelDetails = appendChannelStatus(item, summary);
        card.append(summary);
        card.append(channelDetails);
        const details = document.createElement("div"); details.className = "packaging-card-details";
        details.append(text("p", `组成规格：${components.map((part) => `${skuSpecLabel(part.internal_sku)} × ${part.quantity}`).join("、") || "未配置"}`));
        details.append(text("p", `实物 SKU：${components.map((part) => part.internal_sku).join("、") || "无"}`, "muted"));
        details.append(text("p", mediaReadinessText(readiness), readiness?.ready ? "fixed-bundle-ready" : "hint muted"));
        if (Array.isArray(readiness?.issues) && readiness.issues.length) {
          details.append(text("p", readiness.issues.map((issue) => issue.message).filter(Boolean).join("；"), "muted"));
        }
        if (canWrite) {
          const actions = document.createElement("div"); actions.className = "button-row";
          const edit = text("button", "编辑组合", "button button-secondary"); edit.type = "button";
          edit.addEventListener("click", () => beginFixedEdit(item)); actions.append(edit);
          const toggle = text("button", item.active ? "停用" : "恢复", "button button-ghost"); toggle.type = "button";
          toggle.addEventListener("click", () => toggleActive(item)); actions.append(toggle);
          details.append(actions);
        }
        card.append(details); itemsHost.append(card);
        continue;
      }
      const card = document.createElement("details");
      card.dataset.uiKey = `card:${item.packaging_id}`;
      card.className = `packaging-card${item.active ? "" : " is-inactive"}`;
      const summary = document.createElement("summary");
      summary.append(text("strong", `${item.units_per_sale} 件装`));
      summary.append(text("span", `${(item.internal_skus || []).length} 个规格`, "packaging-card-count"));
      summary.append(text("span", item.active ? "启用中" : "已停用", "packaging-state"));
      const channelDetails = appendChannelStatus(item, summary);
      card.append(summary);
      card.append(channelDetails);
      const details = document.createElement("div");
      details.className = "packaging-card-details";
      details.append(text("p", `适用 SKU：${(item.internal_skus || []).join("、") || "无"}`));
      const heroLabel = item.hero_version_id ? (heroNames.get(item.hero_version_id) || item.hero_version_id) : "未配置";
      details.append(text("p", `主图版本：${heroLabel}`));
      if (!item.hero_version_id) details.append(text("p", "发布前需补选主图版本并检查图片绑定。", "hint muted"));
      if (canWrite) {
        const actions = document.createElement("div"); actions.className = "button-row";
        const edit = text("button", "编辑适用 SKU 与图片", "button button-secondary"); edit.type = "button";
        edit.addEventListener("click", () => beginEdit(item));
        actions.append(edit);
        const toggle = text("button", item.active ? "停用" : "恢复", "button button-ghost"); toggle.type = "button";
        toggle.addEventListener("click", () => toggleActive(item));
        actions.append(toggle); details.append(actions);
      }
      card.append(details); itemsHost.append(card);
    }
    status.textContent = items.length ? `已读取 ${items.length} 种包装` : "尚无销售包装";
    for (const details of itemsHost.querySelectorAll("details[data-ui-key]")) {
      details.open = resolveDisclosureOpen(openState.get(details.dataset.uiKey),
        details.dataset.uiKey.startsWith("channel:"));
    }
  }
  function appendChannelStatus(item, packageSummary) {
    const state = channelStatusData?.byPackagingId?.get(item.packaging_id);
    const expanded = document.createElement("details");
    expanded.className = "packaging-channel-state";
    expanded.dataset.uiKey = `channel:${item.packaging_id}`;
    const denominator = channelStatusData?.visibleAccounts?.length;
    const numerator = state?.links?.size;
    const hasUnattributed = Boolean(channelStatusData?.unattributedAccounts?.size);
    const numeratorText = numerator == null ? "?" : hasUnattributed ? `至少 ${numerator}` : String(numerator);
    const count = denominator == null
      ? `${numeratorText}/? 已发布账号`
      : `${numeratorText}/${denominator} 已发布账号`;
    packageSummary.append(text("span", count, "packaging-channel-count"));
    if (hasUnattributed) packageSummary.append(text("span", "另有发布记录缺少包装证据", "packaging-channel-stale"));
    if (channelStatusLoadError) packageSummary.append(text("span", "渠道状态过期或未知", "packaging-channel-stale"));
    const detailsSummary = text("summary", "账号发布状态");
    expanded.append(detailsSummary);
    const list = document.createElement("ul");
    list.className = "packaging-channel-accounts";
    if (!state || !channelStatusData?.visibleAccounts) {
      list.append(text("li", "账号目录或发布记录暂时未知；无法确认未发布状态。", "is-unknown"));
    } else {
      for (const account of channelStatusData.visibleAccounts) {
        const rows = state.links.get(account.channel_account_key) || [];
        const label = account.display_name || account.channel_account_key;
        if (!rows.length) {
          const unattributed = channelStatusData.unattributedAccounts?.has(account.channel_account_key);
          list.append(text("li", unattributed
            ? `${label}：已有发布记录，但缺少包装证据，归属未知`
            : `${label}：未发布`, unattributed ? "is-unknown" : "is-unpublished"));
          continue;
        }
        const summary = summarizeListingStatuses(rows);
        const { paused, unknown, knownStates } = summary;
        const stale = channelStatusLoadError || summary.stale;
        const stateSummary = knownStates.length ? knownStates.join("、") : unknown ? "正在查询或未知" : "状态未知";
        const staleNote = stale ? " · 状态过期/未知" : "";
        const unattributedNote = channelStatusData.unattributedAccounts?.has(account.channel_account_key)
          ? " · 另有包装归属未知链接" : "";
        const accountDetails = document.createElement("details");
        accountDetails.dataset.uiKey = `account:${item.packaging_id}:${account.channel_account_key}`;
        const accountSummary = text("summary", `${label}：已发布 ${rows.length} 条链接 · 实时状态：${stateSummary}${paused ? "（含暂停链接）" : ""}${staleNote}${unattributedNote}`,
          `${paused ? "is-paused" : unknown ? "is-unknown" : "is-published"}${stale ? " is-stale" : ""}`);
        accountSummary.setAttribute("aria-label", `${label}，已发布 ${rows.length} 条链接，实时状态 ${stateSummary}${paused ? "，含暂停链接" : ""}`);
        accountDetails.append(accountSummary);
        const listingRows = document.createElement("ul");
        listingRows.className = "packaging-channel-listings";
        for (const row of rows) {
          const versionNote = row.packagingVersion === item.version
            ? `v${row.packagingVersion}` : `v${row.packagingVersion}（当前 v${item.version} 历史版本）`;
          const query = row.queryState || { state: "pending", stale: false };
          const liveState = query.state === "unknown"
            ? `未知${query.raw ? `（平台状态：${query.raw}）` : "（暂无可信实时状态）"}`
            : query.state === "pending" ? "正在查询" : query.state;
          const entry = document.createElement("li");
          entry.className = query.stale ? "is-stale" : "";
          entry.append(text("span", `已发布 · ${row.listing.external_listing_id} · ${versionNote} · 实时状态：${liveState}${query.stale ? "（过期）" : ""}`));
          const pageLink = document.createElement("a");
          pageLink.href = `/channel/listings/${encodeURIComponent(account.channel_account_key)}/${encodeURIComponent(row.listing.listing_key)}`;
          pageLink.textContent = "查看渠道记录";
          pageLink.setAttribute("aria-label", `查看 ${row.listing.external_listing_id} 的渠道记录`);
          entry.append(document.createTextNode(" "), pageLink);
          listingRows.append(entry);
        }
        accountDetails.append(listingRows);
        const accountItem = document.createElement("li");
        accountItem.append(accountDetails);
        list.append(accountItem);
      }
    }
    expanded.append(list);
    if (state?.deleted?.length) {
      const history = document.createElement("details");
      history.className = "packaging-channel-deleted-history";
      history.dataset.uiKey = `deleted:${item.packaging_id}`;
      history.append(text("summary", `删除历史（${state.deleted.length} 条）`));
      const historyList = document.createElement("ul");
      for (const row of state.deleted) {
        const account = channelStatusData.accounts.get(row.listing.channel_account_key);
        const accountName = account?.display_name || row.listing.channel_account_key;
        historyList.append(text("li", `${accountName}：已删除的 v${row.packagingVersion} 发布记录`));
      }
      history.append(historyList);
      expanded.append(history);
    }
    return expanded;
  }
  const heroNames = new Map();
  async function loadHeroes() {
    try {
      const data = await request(`/api/v1/products/${encodeURIComponent(productKey)}/hero-versions`);
      const versions = Array.isArray(data) ? data : Array.isArray(data?.items) ? data.items : [];
      for (const version of versions) {
        const id = version.version_id || version.hero_version_id || version.id;
        if (!id) continue;
        const name = version.version_name || version.name || id;
        heroNames.set(id, name);
        const option = document.createElement("option"); option.value = id;
        option.textContent = `${name}${version.status && version.status !== "ready" ? `（${version.status}）` : ""}`;
        hero.append(option);
      }
    } catch { /* the package remains saveable without a hero */ }
  }
  function beginNew() {
    fixedForm.hidden = true; fixedEditing = null;
    editing = null; form.reset(); units.value = "2"; units.disabled = false;
    formTitle.textContent = "新建销售包装"; error.hidden = true; form.hidden = false;
    if (current) setUnitCheck(current);
    root.querySelector(".sales-packaging-grid")?.classList.add("is-editing");
    renderSkus();
    form.scrollIntoView({ behavior: "smooth", block: "nearest" }); units.focus();
  }
  function beginEdit(item) {
    fixedForm.hidden = true; fixedEditing = null;
    editing = item; units.value = String(item.units_per_sale); units.disabled = true;
    formTitle.textContent = `编辑 ${item.units_per_sale} 件装`; hero.value = item.hero_version_id || "";
    const included = new Set(item.internal_skus || []);
    renderSkus(included);
    error.hidden = true; form.hidden = false;
    if (current) setUnitCheck(current, item);
    root.querySelector(".sales-packaging-grid")?.classList.add("is-editing");
    form.scrollIntoView({ behavior: "smooth", block: "nearest" });
    root.querySelector("[data-packaging-new]")?.focus();
  }
  function clearFixedDraft() {
    fixedDraft = { name: "", selected: new Map(), heroSha: null, detailShas: new Set() };
    fixedName.value = "";
    fixedError.hidden = true;
    fixedError.textContent = "";
    fixedUploadStatus.textContent = "";
    renderFixedComponents(); renderGalleryOptions(); renderPendingUploadRetries();
  }
  function beginFixedNew() {
    if (!canWrite || basisBlocked) return;
    fixedEditing = null; pendingFixedWrite = null; fixedWriteUnknown = false; clearFixedDraft();
    fixedTitle.textContent = "新建固定组合";
    fixedForm.hidden = false; form.hidden = true; editing = null;
    if (current) setUnitCheck(current);
    root.querySelector(".sales-packaging-grid")?.classList.add("is-editing");
    setFixedStep(1, { focus: false });
    fixedForm.scrollIntoView({ behavior: "smooth", block: "nearest" }); fixedName.focus();
  }
  function beginFixedEdit(item) {
    fixedEditing = item; pendingFixedWrite = null; fixedWriteUnknown = false;
    fixedDraft = {
      name: item.name || "",
      selected: new Map((item.components || []).map((part) => [part.internal_sku, part.quantity])),
      heroSha: item.hero_sha256 || null,
      detailShas: new Set(Array.isArray(item.detail_sha256s) ? item.detail_sha256s : []),
    };
    fixedName.value = fixedDraft.name; fixedError.hidden = true; fixedError.textContent = "";
    fixedTitle.textContent = `编辑固定组合：${fixedDraft.name || "未命名"}`;
    fixedForm.hidden = false; form.hidden = true; editing = null;
    if (current) setUnitCheck(current, item);
    renderFixedComponents(); renderGalleryOptions();
    root.querySelector(".sales-packaging-grid")?.classList.add("is-editing");
    setFixedStep(1, { focus: false });
    fixedForm.scrollIntoView({ behavior: "smooth", block: "nearest" }); fixedName.focus();
  }
  function cancelFixed() {
    fixedForm.hidden = true; fixedEditing = null; pendingFixedWrite = null;
    root.querySelector(".sales-packaging-grid")?.classList.remove("is-editing");
    if (current) setUnitCheck(current);
  }
  function validateFixedStepOne() {
    fixedDraft.name = fixedName.value.trim();
    if (!fixedDraft.name) {
      fixedError.textContent = "请填写组合名称，方便仓库和商品人员识别。";
      fixedError.hidden = false; fixedName.focus(); return false;
    }
    const selection = fixedSelectionResult();
    if (!selection.ok) {
      fixedError.textContent = selection.reason === "bundle_too_small" ? "固定组合每套至少包含 2 件实物。" :
        selection.reason === "quantity_overflow" ? "每套总件数超过上限，请减少数量。" :
        selection.reason === "invalid_quantity" ? "每个 SKU 的数量须为 1 至 2,147,483,647 的整数。" :
        "请选择至少一个活动实物 SKU，并检查各项数量。";
      fixedError.hidden = false;
      const invalidQuantity = [...fixedComponentsHost.querySelectorAll('input[type="number"]:not(:disabled)')]
        .find((input) => !input.validity.valid || !Number.isSafeInteger(Number(input.value)) || Number(input.value) < 1);
      (invalidQuantity || fixedComponentsHost.querySelector("input:not(:disabled)"))?.focus(); return false;
    }
    fixedDraft.selected = new Map(selection.components.map((part) => [part.internal_sku, part.quantity]));
    fixedError.hidden = true; return true;
  }
  async function saveFixed(event) {
    event.preventDefault(); fixedError.hidden = true;
    if (fixedStep !== 3) {
      if (fixedStep === 1 && !validateFixedStepOne()) return;
      if (fixedStep === 2) renderFixedPreview();
      setFixedStep(fixedStep + 1);
      return;
    }
    if (!canWrite || basisBlocked) {
      fixedError.textContent = basisBlocked ? unitReason.textContent : "当前账号没有维护销售包装的权限。";
      fixedError.hidden = false; return;
    }
    if (!validateFixedStepOne()) { setFixedStep(1, { focus: false }); return; }
    if (unitConfirmed.required && !unitConfirmed.checked) {
      fixedError.textContent = "请先核对并确认商品的基础库存单位为单件。";
      fixedError.hidden = false; unitConfirmed.focus(); return;
    }
    const components = fixedSelectionResult().components;
    const body = fixedBundlePutBody({ item: fixedEditing, name: fixedDraft.name, components,
      heroSha: fixedDraft.heroSha, detailShas: [...fixedDraft.detailShas],
      expectedRevisionId, baseUnitConfirmed: unitConfirmed.checked });
    const fingerprint = JSON.stringify(body);
    if (!pendingFixedWrite || pendingFixedWrite.fingerprint !== fingerprint) pendingFixedWrite = { fingerprint, key: key() };
    const submit = fixedForm.querySelector("[data-fixed-bundle-save]");
    submit.disabled = true; status.textContent = "正在保存固定组合…";
    try {
      await request(base, { method: "PUT", body, idempotencyKey: pendingFixedWrite.key });
      pendingFixedWrite = null; fixedWriteUnknown = false; fixedForm.hidden = true; fixedEditing = null;
      root.querySelector(".sales-packaging-grid")?.classList.remove("is-editing");
      await refresh();
    } catch (exc) {
      if (!exc.unknown) { pendingFixedWrite = null; fixedWriteUnknown = false; }
      else {
        fixedWriteUnknown = true;
        fixedForm.querySelectorAll("input,button").forEach((control) => {
          if (control.matches("[data-fixed-bundle-save]")) return;
          control.disabled = true;
        });
        submit.disabled = false;
        submit.textContent = "用同一请求重试";
      }
      fixedError.textContent = exc.message; fixedError.hidden = false;
      status.textContent = exc.unknown ? "保存结果待确认" : "保存未完成";
    } finally { submit.disabled = false; }
  }
  async function toggleActive(item) {
    if (!item.active && current) {
      setUnitCheck(current, item, { preserveChecked: true, showForAction: true });
      if (unitConfirmed.required && !unitConfirmed.checked) {
        status.textContent = "请核对基础单位并勾选确认后，再次点击恢复。";
        unitCheck.scrollIntoView({ behavior: "smooth", block: "nearest" });
        unitConfirmed.focus();
        return;
      }
    }
    status.textContent = "正在保存…";
    try {
      await request(`${base}/${encodeURIComponent(item.packaging_id)}/active`, { method: "PATCH", body: {
        active: !item.active, expected_version: item.version,
        expected_product_revision_id: expectedRevisionId, base_unit_confirmed: unitConfirmed.checked,
      }});
      await refresh();
    } catch (exc) { status.textContent = exc.message; }
  }
  async function refresh() {
    const generation = ++statusGeneration;
    status.textContent = "正在读取销售包装…";
    try {
      const [packagingResult, listingsResult] = await Promise.allSettled([request(base),
        request(`/api/v1/channel/products/${encodeURIComponent(productKey)}/listings`)]);
      if (generation !== statusGeneration) return;
      if (packagingResult.status !== "fulfilled") throw packagingResult.reason;
      const packaging = packagingResult.value;
      const previousChannelStatus = channelStatusData;
      channelStatusData = null;
      channelStatusLoadError = listingsResult.status !== "fulfilled";
      if (listingsResult.status === "fulfilled") {
        const indexed = indexPackagingListings(Array.isArray(packaging.items) ? packaging.items : [], listingsResult.value);
        carryListingQueryStates(indexed, previousChannelStatus);
        channelStatusData = indexed;
      }
      render(packaging);
      if (!channelStatusData) return;
      void loadChannelStatus(channelStatusData, generation).then((indexed) => {
        if (generation !== statusGeneration) return;
        channelStatusData = indexed;
        channelStatusLoadError = false;
        render(packaging, { preserveUI: true });
      }).catch(() => {
        if (generation !== statusGeneration) return;
        channelStatusLoadError = true;
        for (const group of channelStatusData?.byPackagingId?.values() || []) {
          for (const rows of group.links.values()) for (const row of rows) {
            row.queryState = row.queryState?.state && row.queryState.state !== "pending"
              ? { ...row.queryState, stale: true } : { state: "unknown", stale: true };
          }
        }
        render(packaging, { preserveUI: true });
      });
    }
    catch (exc) {
      if (generation !== statusGeneration) return;
      status.textContent = exc.message;
      itemsHost.replaceChildren();
    }
  }
  async function loadChannelStatus(indexed, generation) {
    const work = [];
    for (const group of indexed.byPackagingId.values()) {
      for (const rows of group.links.values()) work.push(...rows);
    }
    const queried = await runWithConcurrency(work, 3, async (row) => {
      const account = encodeURIComponent(row.listing.channel_account_key);
      const listing = encodeURIComponent(row.listing.listing_key);
      if (generation !== statusGeneration) throw new Error("stale refresh generation");
      const result = await request(`/api/v1/channel/listings/${account}/${listing}`, { timeoutMs: 20000, noStore: true });
      return listingQueryState(result);
    });
    work.forEach((row, index) => {
      const result = queried[index];
      if (result?.error) {
        row.queryState = row.queryState?.state && row.queryState.state !== "pending"
          ? { ...row.queryState, stale: true } : { state: "unknown", raw: null, stale: true };
      } else row.queryState = result;
    });
    return indexed;
  }
  root.querySelector("[data-packaging-new]")?.addEventListener("click", beginNew);
  root.querySelector("[data-fixed-bundle-new]")?.addEventListener("click", beginFixedNew);
  root.querySelector("[data-packaging-cancel]")?.addEventListener("click", () => {
    form.hidden = true; editing = null;
    root.querySelector(".sales-packaging-grid")?.classList.remove("is-editing");
    if (current) setUnitCheck(current);
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault(); error.hidden = true;
    const count = Number(units.value);
    const skus = selectedSkus();
    if (basisBlocked) { error.textContent = unitReason.textContent; error.hidden = false; return; }
    if (!Number.isSafeInteger(count) || count < 2 || count > 2147483647) { error.textContent = "每套件数必须是 2 至 2,147,483,647 的整数。"; error.hidden = false; units.focus(); return; }
    if (!skus.length) { error.textContent = "至少选择一个适用 SKU。"; error.hidden = false; root.querySelector("[data-packaging-sku]")?.focus(); return; }
    if (unitConfirmed.required && !unitConfirmed.checked) { error.textContent = "请先确认商品的基础库存单位。"; error.hidden = false; unitConfirmed.focus(); return; }
    const body = {
      ...(editing ? { packaging_id: editing.packaging_id } : {}),
      units_per_sale: count, internal_skus: skus, hero_version_id: hero.value || null,
      expected_version: editing ? editing.version : 0,
      expected_product_revision_id: expectedRevisionId, base_unit_confirmed: unitConfirmed.checked,
    };
    status.textContent = "正在保存包装…";
    const submit = form.querySelector("[data-packaging-save]"); submit.disabled = true;
    const fingerprint = JSON.stringify(body);
    if (!pendingWrite || pendingWrite.fingerprint !== fingerprint) pendingWrite = { fingerprint, key: key() };
    try {
      await request(base, { method: "PUT", body, idempotencyKey: pendingWrite.key });
      pendingWrite = null; form.hidden = true; editing = null;
      root.querySelector(".sales-packaging-grid")?.classList.remove("is-editing");
      await refresh();
    }
    catch (exc) {
      if (!exc.unknown) pendingWrite = null;
      error.textContent = exc.message; error.hidden = false; status.textContent = exc.unknown ? "结果待确认" : "保存未完成";
    }
    finally { submit.disabled = false; }
  });
  fixedForm.querySelector("[data-fixed-bundle-cancel]")?.addEventListener("click", cancelFixed);
  fixedForm.querySelector("[data-fixed-bundle-back]")?.addEventListener("click", () => setFixedStep(fixedStep - 1));
  fixedForm.querySelector("[data-fixed-bundle-next]")?.addEventListener("click", () => {
    fixedDraft.name = fixedName.value.trim();
    if (fixedStep === 1 && !validateFixedStepOne()) return;
    fixedError.hidden = true;
    if (fixedStep === 2) renderFixedPreview();
    setFixedStep(fixedStep + 1);
  });
  fixedName?.addEventListener("input", () => { fixedDraft.name = fixedName.value; });
  fixedForm.addEventListener("submit", saveFixed);
  root.querySelector("[data-fixed-bundle-upload]")?.addEventListener("click", () => fixedUploadInput.click());
  fixedUploadInput?.addEventListener("change", async () => {
    const files = [...(fixedUploadInput.files || [])];
    fixedUploadInput.value = "";
    for (const file of files) {
      const fingerprint = uploadFingerprint(file);
      const pending = pendingUploads.get(fingerprint) || { file, key: key() };
      pendingUploads.set(fingerprint, pending);
      await uploadOneFile(fingerprint, pending);
    }
  });
  (async () => {
    await Promise.all([loadHeroes(), loadSkus(), loadGallery(), refresh()]);
  })().catch((exc) => { status.textContent = exc.message || "商品 SKU 暂时无法读取，请刷新页面重试。"; });
}
