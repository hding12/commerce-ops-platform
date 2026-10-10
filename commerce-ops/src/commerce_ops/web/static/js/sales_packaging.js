function shouldPreserveUnitConfirmation(preserveChecked, wasChecked, previousKey, targetKey) {
  return Boolean(preserveChecked && wasChecked && targetKey && previousKey === targetKey);
}

const root = globalThis.document?.querySelector("[data-sales-packaging]");
if (root) initialize(root);
if (typeof module !== "undefined" && module.exports) module.exports = { shouldPreserveUnitConfirmation };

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
  const canWrite = root.dataset.canWrite === "1";
  let current = null;
  let editing = null;
  let skuOptions = [];
  let expectedRevisionId = revisionId;
  let basisBlocked = false;
  let pendingWrite = null;

  function key() {
    return globalThis.crypto?.randomUUID?.() || `pkg-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }
  async function request(path, { method = "GET", body, idempotencyKey } = {}) {
    const headers = {};
    if (method !== "GET") {
      headers["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
      headers["Idempotency-Key"] = idempotencyKey || key();
      headers["Content-Type"] = "application/json";
    }
    let response;
    try { response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) }); }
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
    };
    return messages[reason] || "保存未完成。请检查商品、SKU 与版本状态后重试。";
  }
  function text(tag, value, className) {
    const node = document.createElement(tag);
    node.textContent = value == null ? "" : String(value);
    if (className) node.className = className;
    return node;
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
        skuOptions.push({ sku: variant.internal_sku, style: style.name || style.style_key,
          color: variant.dimensions?.color, size: variant.dimensions?.size });
      }
    }
    renderSkus();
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
    const newButton = root.querySelector("[data-packaging-new]");
    if (newButton) newButton.disabled = blocked;
    const needed = Boolean((data.unit_basis_confirmation_required || stale || revisionChanged)
      && !hasCurrentConfirmation(item, expectedRevisionId));
    const previousKey = unitCheck.dataset.confirmationKey || "";
    const targetKey = needed && !blocked ? `${expectedRevisionId}:${item?.packaging_id || "new"}` : "";
    const showCheck = !form.hidden || showForAction;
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
  function render(data) {
    current = data;
    setUnitCheck(data);
    itemsHost.replaceChildren();
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) itemsHost.append(text("p", "还没有销售包装。新建后可选择适用 SKU。", "muted"));
    for (const item of items) {
      const card = document.createElement("details");
      card.className = `packaging-card${item.active ? "" : " is-inactive"}`;
      const summary = document.createElement("summary");
      summary.append(text("strong", `${item.units_per_sale} 件装`));
      summary.append(text("span", `${(item.internal_skus || []).length} 个规格`, "packaging-card-count"));
      summary.append(text("span", item.active ? "启用中" : "已停用", "packaging-state"));
      card.append(summary);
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
    editing = null; form.reset(); units.value = "2"; units.disabled = false;
    formTitle.textContent = "新建销售包装"; error.hidden = true; form.hidden = false;
    if (current) setUnitCheck(current);
    root.querySelector(".sales-packaging-grid")?.classList.add("is-editing");
    renderSkus();
    form.scrollIntoView({ behavior: "smooth", block: "nearest" }); units.focus();
  }
  function beginEdit(item) {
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
    status.textContent = "正在读取销售包装…";
    try { render(await request(base)); }
    catch (exc) { status.textContent = exc.message; itemsHost.replaceChildren(); }
  }
  root.querySelector("[data-packaging-new]")?.addEventListener("click", beginNew);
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
  (async () => {
    await Promise.all([loadHeroes(), loadSkus()]);
    await refresh();
  })().catch((exc) => { status.textContent = exc.message || "商品 SKU 暂时无法读取，请刷新页面重试。"; });
}
