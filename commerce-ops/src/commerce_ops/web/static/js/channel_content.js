/* Published Mercado Libre title and description maintenance. */

export const MAX_SELECTION = 50;

export function accountApiUrl(accountKey, suffix = "") {
  return `/api/v1/channel/content/accounts/${encodeURIComponent(accountKey)}${suffix}`;
}

export function catalogPageUrl(accountKey, { cursor = null, productKey = "" } = {}) {
  const query = new URLSearchParams();
  if (cursor) query.set("cursor", cursor);
  if (productKey) query.set("product_key", productKey);
  return `${accountApiUrl(accountKey, "/catalog")}?${query}`;
}

export function planApiUrl(accountKey, planId, suffix = "") {
  return accountApiUrl(accountKey, `/plans/${encodeURIComponent(planId)}${suffix}`);
}

export function modeLabel(mode) {
  if (mode === "user_product") return "商品名称（平台自动生成最终标题）";
  if (mode === "traditional") return "传统商品";
  return "商品变体说明";
}

export function toggleSelection(selection, itemId, checked) {
  const next = new Set(selection);
  if (checked && next.size >= MAX_SELECTION && !next.has(itemId)) {
    return { selection: next, accepted: false };
  }
  checked ? next.add(itemId) : next.delete(itemId);
  return { selection: next, accepted: true };
}

export function selectableItemIds(rows) {
  return rows.map((row) => String(row.item_id));
}

export function buildPreviewTargets(selected, readRows, edits) {
  return [...selected]
    .map((id) => {
      const row = readRows.get(id);
      const edit = edits.get(id);
      return row && edit ? checkedFieldPayload(row, edit) : null;
    })
    .filter((target) => target && (Object.hasOwn(target, "title") || Object.hasOwn(target, "description")));
}

export function canConfirmPlan(plan, allowed, blocked = false) {
  const readyCount = (plan?.rows || []).filter((row) => String(row.status).toUpperCase() === "READY").length;
  return allowed && !blocked && String(plan?.status || "").toUpperCase() === "PREVIEW"
    && Boolean(plan?.plan_id) && readyCount > 0;
}

export function controlIsDisabled(busy, inactive) {
  return Boolean(busy || inactive === "true");
}

export function checkedFieldPayload(row, edit) {
  const target = {
    item_id: row.item_id,
    expected_fingerprint: row.fingerprint,
  };
  if (edit.titleEnabled && row.title_editable !== false) target.title = edit.title;
  if (edit.descriptionEnabled) target.description = edit.description;
  return target;
}

export function safeImageUrl(value, origin = globalThis.location?.origin || "http://localhost") {
  try {
    const url = new URL(String(value || ""), origin);
    return ["http:", "https:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

export function setText(node, value) {
  node.textContent = value == null ? "" : String(value);
}

export async function recoverPlanAfterConfirmationFailure(readPlan) {
  try {
    return { plan: await readPlan(), error: null };
  } catch (error) {
    return { plan: null, error };
  }
}

export function requestIdFrom(response, payload) {
  return payload?.request_id || payload?.error?.request_id
    || payload?.error?.details?.request_id
    || response?.headers?.get?.("x-request-id") || "";
}

export function confirmationStatusMessage(status) {
  const normalized = String(status || "").toUpperCase();
  if (normalized === "SUCCEEDED") return { message: "计划已完成，请查看逐项结果。", error: false };
  if (["SENDING", "RUNNING", "PENDING"].includes(normalized)) {
    return { message: "计划仍在处理中，请稍后读取状态。", error: false };
  }
  if (normalized === "UNKNOWN") return { message: "结果仍未知，请读取计划状态核对。", error: true };
  return { message: `计划状态：${normalizeStatus(status)}，请查看逐项结果。`, error: false };
}

export function normalizeStatus(value) {
  const labels = {
    READY: "可执行",
    BLOCKED: "已阻止",
    FAILED: "失败",
    UNKNOWN: "结果未知",
    SUCCEEDED: "已完成",
    PENDING: "待处理",
    RUNNING: "执行中",
    SENDING: "正在提交",
    STALE: "内容已变化，需重新预览",
    UNCHANGED: "无需修改",
    PARTIAL: "部分完成",
    PREVIEW: "待确认",
  };
  return labels[String(value || "").toUpperCase()] || (value || "状态未知");
}

const root = typeof document === "undefined"
  ? null
  : document.querySelector("[data-channel-content]");

if (root) {
  class ChannelContentPage {
    constructor(element) {
      this.root = element;
      this.$ = (selector) => this.root.querySelector(selector);
      this.status = this.$("[data-status]");
      this.accountSelect = this.$("[data-accounts]");
      this.tbody = this.$("[data-rows]");
      this.canEdit = this.root.dataset.canEdit === "1";
      this.canConfirm = this.root.dataset.canConfirm === "1";
      this.rows = new Map();
      this.selected = new Set();
      this.readRows = new Map();
      this.edits = new Map();
      this.expanded = new Set();
      this.cursor = null;
      this.busy = false;
      this.controller = null;
      this.currentPlan = null;
      this.confirmBlocked = false;
      this.confirmKeys = new Map();
      this.operationKeys = new Map();
      this.prepared = false;
      this.bindEvents();
      this.$("[data-editor]").hidden = !this.canEdit;
      this.$("[data-reconcile]").hidden = !this.canConfirm;
      this.$("[data-read-selection]").hidden = !this.canEdit;
      this.$("[data-preview]").hidden = !this.canEdit;
      this.initialize();
    }

    async request(url, options = {}) {
      const response = await fetch(url, {
        credentials: "same-origin",
        ...options,
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok || !payload?.data) {
        const error = new Error(payload?.error?.message || "请求失败，请稍后重试。");
        error.requestId = requestIdFrom(response, payload);
        throw error;
      }
      return payload.data;
    }

    randomKey() {
      const bytes = new Uint8Array(16);
      if (!globalThis.crypto?.getRandomValues) {
        throw new Error("浏览器不支持安全提交，请更新后重试。");
      }
      globalThis.crypto.getRandomValues(bytes);
      return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    }

    async write(url, body, key = this.randomKey()) {
      return this.request(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]')?.content || "",
          "Idempotency-Key": key,
        },
        body: JSON.stringify(body),
      });
    }

    setBusy(value) {
      this.busy = value;
      this.root.setAttribute("aria-busy", String(value));
      this.root.querySelectorAll("button,input,textarea,select").forEach((control) => {
        if (control.dataset.keepEnabled === "true") return;
        control.disabled = controlIsDisabled(value, control.dataset.inactive);
      });
      if (!value) { this.updateSelectionControls(); this.updateConfirmationControl(); }
    }

    updateSelectionControls() {
      const count = this.$("[data-selected-count]");
      count.textContent = `已选 ${this.selected.size} 项（最多 ${MAX_SELECTION}）`;
      this.$("[data-preview]").disabled = this.busy || !this.canEdit || !this.prepared || this.selected.size === 0;
      this.$("[data-read-selection]").disabled = this.busy || !this.canEdit || this.selected.size === 0;
    }

    setStatus(message, error = false) {
      this.status.textContent = message;
      this.status.classList.toggle("cc-error", error);
    }

    appendCopyButton(host, value, label = "复制 ID") {
      if (!value) return;
      const text = String(value);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "cc-copy button button-ghost";
      button.textContent = label;
      button.setAttribute("aria-label", `${label}：${text}`);
      button.addEventListener("click", async () => {
        try {
          if (!globalThis.isSecureContext || !navigator.clipboard?.writeText) throw new Error("clipboard unavailable");
          await navigator.clipboard.writeText(text);
          this.setStatus(`${label}已复制。`);
        } catch {
          let selection = host.querySelector(".cc-copy-fallback");
          if (!selection) {
            selection = document.createElement("textarea");
            selection.className = "cc-copy-fallback";
            selection.setAttribute("aria-label", `${label}，可手动复制`);
            host.append(selection);
          }
          selection.value = text;
          selection.focus();
          selection.select();
          this.setStatus(`无法自动复制，请复制已选中的${label}。`);
        }
      });
      host.append(button);
    }

    setPlanStatus(message, planId) {
      const status = this.$("[data-preview-status]");
      status.replaceChildren(document.createTextNode(`${message} 计划：${planId || ""} `));
      this.appendCopyButton(status, planId, "复制计划 ID");
      return status;
    }

    invalidatePreview() {
      this.currentPlan = null;
      this.$("[data-preview-panel]").hidden = true;
      this.$("[data-confirm]").hidden = true;
    }

    async initialize() {
      this.setBusy(true);
      this.setStatus("正在载入渠道账号…");
      try {
        const data = await this.request("/api/v1/channel/content/accounts");
        this.accountSelect.replaceChildren();
        for (const account of data.accounts || []) {
          const option = document.createElement("option");
          option.value = account.channel_account_key;
          option.textContent = account.display_name || account.channel_account_key;
          this.accountSelect.append(option);
        }
        if (!this.accountSelect.options.length) throw new Error("当前没有可用的渠道账号。");

        const preferred = this.root.dataset.preselectedAccount;
        if ([...this.accountSelect.options].some((option) => option.value === preferred)) {
          this.accountSelect.value = preferred;
        }
        await this.loadCatalog({ reset: true });
      } catch (error) {
        this.setStatus(error.message, true);
      } finally {
        this.accountSelect.disabled = false;
        this.setBusy(false);
      }
    }

    clearSelectionState() {
      this.selected.clear();
      this.readRows.clear();
      this.edits.clear();
      this.prepared = false;
      this.currentPlan = null;
      this.confirmBlocked = false;
      this.$("[data-editor]").hidden = true;
      this.$("[data-preview-panel]").hidden = true;
      this.updateSelectionControls();
    }

    async loadCatalog({ reset = false } = {}) {
      if (!this.accountSelect.value) return;
      if (reset) {
        this.cursor = null;
        this.rows.clear();
        this.clearSelectionState();
      }
      this.controller?.abort();
      this.controller = new AbortController();
      this.setBusy(true);
      this.setStatus("正在载入渠道目录…");
      try {
        const data = await this.request(catalogPageUrl(this.accountSelect.value, {
          cursor: this.cursor,
          productKey: this.root.dataset.preselectedProduct,
        }), { signal: this.controller.signal });
        for (const row of data.rows || []) this.rows.set(String(row.item_id), row);
        this.cursor = data.next_cursor || null;
        this.renderCatalog();
        this.$("[data-load-more]").hidden = !this.cursor;
        this.$("[data-search]").disabled = false;
        this.$("[data-refresh]").disabled = false;
        this.setStatus(`已载入 ${this.rows.size} 个商品。`);
      } catch (error) {
        if (error.name !== "AbortError") this.setStatus(error.message, true);
      } finally {
        this.$("[data-load-more]").hidden = !this.cursor;
        this.setBusy(false);
      }
    }

    renderCatalog() {
      this.tbody.replaceChildren();
      const filter = this.$("[data-search]").value.trim().toLocaleLowerCase();
      const families = this.familyGroups();
      for (const family of families) {
        if (filter && !family.rows.some((row) =>
          `${row.title || ""} ${row.family_name || ""}`.toLocaleLowerCase().includes(filter))) continue;
        if (family.rows.every((row) => row.mode !== "user_product")) {
          for (const row of family.rows) this.renderItem(row, 0);
        } else this.renderFamily(family);
      }
      if (!this.tbody.children.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 4;
        td.textContent = "没有符合条件的商品。";
        tr.append(td);
        this.tbody.append(tr);
      }
      this.updateSelectionControls();
    }

    familyGroups() {
      const families = new Map();
      for (const row of this.rows.values()) {
        const key = row.mode === "user_product"
          ? `family:${row.family_id || `unknown:${row.user_product_id || row.item_id}`}`
          : `traditional:${row.item_id}`;
        if (!families.has(key)) families.set(key, {
          key,
          name: row.family_name || row.title || "未分组商品",
          rows: [],
        });
        families.get(key).rows.push(row);
      }
      return [...families.values()];
    }

    actualItemIds(rows) {
      return selectableItemIds(rows);
    }

    addCheckbox(cell, label, itemIds, { checked = false, indeterminate = false, disabled = false } = {}) {
      const input = document.createElement("input");
      input.type = "checkbox";
      input.checked = checked;
      input.indeterminate = indeterminate;
      input.dataset.inactive = String(disabled || !this.canEdit);
      input.disabled = disabled || this.busy || !this.canEdit;
      input.setAttribute("aria-label", label);
      input.addEventListener("change", () => this.changeSelection(itemIds, input.checked));
      cell.append(input);
      return input;
    }

    changeSelection(itemIds, checked) {
      const next = new Set(this.selected);
      if (checked && next.size + itemIds.filter((id) => !next.has(id)).length > MAX_SELECTION) {
        this.setStatus("一次最多选择 50 个商品项目。", true);
        this.renderCatalog();
        return;
      }
      for (const id of itemIds) {
        if (checked) next.add(id);
        else next.delete(id);
      }
      this.selected.clear();
      for (const id of next) this.selected.add(id);
      this.prepared = false;
      for (const id of itemIds) {
        if (!checked) {
          this.readRows.delete(id);
          this.edits.delete(id);
        }
      }
      this.currentPlan = null;
      this.$("[data-preview-panel]").hidden = true;
      this.$("[data-editor]").hidden = true;
      this.renderCatalog();
      this.updateSelectionControls();
    }

    appendImage(cell, src, label) {
      const safeUrl = safeImageUrl(src);
      if (!safeUrl) return;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "cc-image-button";
      button.setAttribute("aria-label", `放大预览：${label}`);
      button.disabled = this.busy;
      const image = document.createElement("img");
      image.className = "cc-row-thumb";
      image.alt = "";
      image.loading = "lazy";
      image.src = safeUrl;
      button.append(image);
      button.addEventListener("click", () => {
        const dialog = this.$("[data-image-dialog]");
        dialog.querySelector("img").src = safeUrl;
        dialog.showModal();
      });
      cell.append(button);
    }

    renderFamily(family) {
      const familyRow = document.createElement("tr");
      familyRow.className = "cc-family-row";
      const selector = document.createElement("td");
      this.addCheckbox(selector, `选择 Family ${family.name}`, this.actualItemIds(family.rows), {
        checked: family.rows.every((row) => this.selected.has(String(row.item_id))),
        indeterminate: family.rows.some((row) => this.selected.has(String(row.item_id)))
          && !family.rows.every((row) => this.selected.has(String(row.item_id))),
      });
      const title = document.createElement("td");
      const expanded = this.expanded.has(`family:${family.key}`);
      const toggle = this.disclosureButton(expanded, `Family ${family.name}`, () => {
        this.toggleExpanded(`family:${family.key}`);
      });
      title.append(toggle);
      this.appendImage(title, family.rows[0]?.thumbnail, family.name);
      const name = document.createElement("strong");
      setText(name, family.name);
      title.append(name);
      const familyId = family.rows[0]?.family_id;
      if (familyId) this.appendCopyButton(title, familyId, "复制 Family ID");
      const titleText = document.createElement("td");
      titleText.textContent = `${family.rows.length} 个商品项目`;
      const state = document.createElement("td");
      state.textContent = "Family";
      familyRow.append(selector, title, titleText, state);
      this.tbody.append(familyRow);
      if (!expanded) return;

      const userProducts = new Map();
      for (const row of family.rows) {
        if (row.mode !== "user_product") {
          this.renderItem(row, 1);
          continue;
        }
        const key = String(row.user_product_id || `item:${row.item_id}`);
        if (!userProducts.has(key)) userProducts.set(key, []);
        userProducts.get(key).push(row);
      }
      for (const [key, upRows] of userProducts) this.renderUserProduct(key, upRows);
    }

    renderUserProduct(key, rows) {
      const name = rows[0].user_product_name || rows[0].family_name || "平台商品";
      const row = document.createElement("tr");
      row.className = "cc-user-product-row";
      row.dataset.depth = "1";
      const selectCell = document.createElement("td");
      this.addCheckbox(selectCell, `选择商品组 ${name}`, this.actualItemIds(rows), {
        checked: rows.every((item) => this.selected.has(String(item.item_id))),
        indeterminate: rows.some((item) => this.selected.has(String(item.item_id)))
          && !rows.every((item) => this.selected.has(String(item.item_id))),
      });
      const nameCell = document.createElement("td");
      const expanded = this.expanded.has(`up:${key}`);
      nameCell.append(this.disclosureButton(expanded, `商品组 ${name}`, () => this.toggleExpanded(`up:${key}`)));
      this.appendImage(nameCell, rows[0].thumbnail, name);
      const strong = document.createElement("strong");
      setText(strong, name);
      nameCell.append(strong);
      const upId = rows[0].user_product_id;
      if (upId) this.appendCopyButton(nameCell, upId, "复制 UP ID");
      const titleCell = document.createElement("td");
      titleCell.textContent = "商品名称（平台自动生成各链接最终标题）";
      const stateCell = document.createElement("td");
      stateCell.textContent = "UP";
      row.append(selectCell, nameCell, titleCell, stateCell);
      this.tbody.append(row);
      if (expanded) for (const item of rows) this.renderItem(item, 2);
    }

    disclosureButton(expanded, label, onClick) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "cc-disclosure";
      button.textContent = expanded ? "收起" : "展开";
      button.setAttribute("aria-expanded", String(expanded));
      button.setAttribute("aria-label", `${button.textContent} ${label}`);
      button.addEventListener("click", onClick);
      return button;
    }

    toggleExpanded(key) {
      if (this.expanded.has(key)) this.expanded.delete(key);
      else this.expanded.add(key);
      this.renderCatalog();
    }

    renderItem(row, depth) {
      const itemId = String(row.item_id);
      const tr = document.createElement("tr");
      tr.dataset.depth = String(depth);
      tr.dataset.itemId = itemId;
      const checkboxCell = document.createElement("td");
      this.addCheckbox(checkboxCell, `选择商品 ${row.title || itemId}`, [itemId], {
        checked: this.selected.has(itemId),
      });
      const nameCell = document.createElement("td");
      if ((row.variations || []).length) {
        const expanded = this.expanded.has(`item:${itemId}`);
        nameCell.append(this.disclosureButton(expanded, `商品 ${row.title || itemId}`, () => {
          this.toggleExpanded(`item:${itemId}`);
        }));
      }
      this.appendImage(nameCell, row.thumbnail, row.title || itemId);
      const name = document.createElement("span");
      setText(name, row.title || itemId);
      nameCell.append(name);
      this.appendCopyButton(nameCell, itemId);
      const mode = document.createElement("span");
      mode.className = "cc-tag";
      mode.textContent = modeLabel(row.mode);
      nameCell.append(mode);
      const titleCell = document.createElement("td");
      setText(titleCell, row.title || "—");
      const statusCell = document.createElement("td");
      setText(statusCell, row.status || "未知");
      tr.append(checkboxCell, nameCell, titleCell, statusCell);
      this.tbody.append(tr);
      if (this.expanded.has(`item:${itemId}`)) this.renderVariations(row);
    }

    renderVariations(row) {
      for (const variation of row.variations || []) {
        const tr = document.createElement("tr");
        tr.dataset.depth = row.mode === "user_product" ? "3" : "2";
        tr.className = "cc-variation-row";
        const select = document.createElement("td");
        select.textContent = "—";
        const detail = document.createElement("td");
        this.appendImage(detail, variation.thumbnail, variation.label || "变体");
        const label = document.createElement("span");
        setText(label, variation.label || "变体");
        detail.append(label);
        if (variation.id != null) this.appendCopyButton(detail, variation.id, "复制变体 ID");
        const shared = document.createElement("td");
        shared.textContent = "标题与描述随商品项目共享";
        const note = document.createElement("td");
        note.textContent = "变体说明；不单独提交";
        tr.append(select, detail, shared, note);
        this.tbody.append(tr);
      }
    }

    async readSelection() {
      if (!this.selected.size || !this.canEdit) return;
      const data = await this.write(accountApiUrl(this.accountSelect.value, "/read"), {
        item_ids: [...this.selected],
      });
      const fresh = new Map((data.rows || []).map((row) => [String(row.item_id), row]));
      this.readRows = fresh;
      this.prepared = true;
      for (const [id, row] of fresh) {
        if (!this.edits.has(id)) {
          this.edits.set(id, {
            title: row.mode === "user_product" ? row.family_name || "" : row.title || "",
            description: row.description || "",
            titleEnabled: false,
            descriptionEnabled: false,
          });
        }
      }
      for (const id of [...this.edits.keys()]) {
        if (!this.selected.has(id)) this.edits.delete(id);
      }
      this.renderTargetEdits();
    }

    renderTargetEdits() {
      const host = this.$("[data-target-edits]");
      host.replaceChildren();
      for (const [id, row] of this.readRows) {
        const edit = this.edits.get(id);
        const card = document.createElement("fieldset");
        card.dataset.itemId = id;
        const legend = document.createElement("legend");
        setText(legend, row.title || id);
        card.append(legend);
        this.appendEditField(card, row, edit, "title");
        this.appendEditField(card, row, edit, "description");
        host.append(card);
      }
      this.$("[data-editor]").hidden = !this.canEdit;
      this.updateBulkCheckboxes();
    }

    appendEditField(card, row, edit, field) {
      const isTitle = field === "title";
      const key = `${field}Enabled`;
      const titleIsUp = isTitle && row.mode === "user_product";
      const labelText = isTitle
        ? titleIsUp ? "Family 共用名称（平台生成各链接标题）" : "标题"
        : "描述";
      const label = document.createElement("label");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = edit[key];
      checkbox.dataset.inactive = String(isTitle && row.title_editable === false);
      checkbox.disabled = isTitle && row.title_editable === false;
      checkbox.setAttribute("aria-label", `修改${labelText}：${row.title || row.item_id}`);
      const control = isTitle ? document.createElement("input") : document.createElement("textarea");
      control.value = edit[field] || "";
      control.maxLength = isTitle ? row.max_title_length || 300 : 5000;
      control.dataset.inactive = String(!edit[key] || (isTitle && row.title_editable === false));
      control.disabled = control.dataset.inactive === "true";
      control.setAttribute("aria-label", `${labelText}：${row.title || row.item_id}`);
      checkbox.addEventListener("change", () => {
        this.invalidatePreview();
        edit[key] = checkbox.checked;
        control.dataset.inactive = String(!checkbox.checked);
        control.disabled = this.busy || !checkbox.checked;
        this.updateBulkCheckboxes();
      });
      control.addEventListener("input", () => {
        this.invalidatePreview();
        edit[field] = control.value;
      });
      label.append(checkbox, document.createTextNode(` 修改${labelText}`));
      card.append(label, control);
      if (isTitle && row.title_editable === false) {
        const note = document.createElement("p");
        note.className = "muted";
        note.textContent = row.title_reason || "当前链接名称不可修改，请重新读取或核对平台状态。";
        card.append(note);
      }
    }

    updateBulkCheckboxes() {
      const availableTitles = [...this.edits].filter(([id]) => this.readRows.get(id)?.title_editable !== false);
      const descriptions = [...this.edits.values()];
      this.syncBulkField("title", availableTitles.map(([, edit]) => edit));
      this.syncBulkField("description", descriptions);
    }

    syncBulkField(field, edits) {
      const checkbox = this.$(`[data-${field}-enabled]`);
      const input = this.$(`[data-${field}]`);
      const values = edits.map((edit) => edit[field]);
      const allEnabled = edits.length > 0 && edits.every((edit) => edit[`${field}Enabled`]);
      const anyEnabled = edits.some((edit) => edit[`${field}Enabled`]);
      const sameValue = values.length > 0 && values.every((value) => value === values[0]);
      checkbox.checked = allEnabled && sameValue;
      checkbox.indeterminate = anyEnabled && !checkbox.checked;
      if (sameValue) input.value = values[0] || "";
      input.dataset.inactive = String(!checkbox.checked);
      input.disabled = this.busy || !checkbox.checked;
    }

    applyBulk(field, checked, value) {
      this.invalidatePreview();
      for (const [id, edit] of this.edits) {
        const editable = field !== "title" || this.readRows.get(id)?.title_editable !== false;
        const enabled = checked && editable;
        edit[`${field}Enabled`] = enabled;
        if (enabled) edit[field] = value;
        const card = [...this.$("[data-target-edits]").querySelectorAll("fieldset")]
          .find((candidate) => candidate.dataset.itemId === id);
        const fieldIndex = field === "title" ? 0 : 1;
        const checkbox = card?.querySelectorAll('label input[type="checkbox"]')[fieldIndex];
        const control = card?.querySelectorAll("input:not([type=checkbox]), textarea")[fieldIndex];
        if (checkbox && !checkbox.disabled) checkbox.checked = enabled;
        if (control) {
          if (enabled) control.value = value;
          control.dataset.inactive = String(!enabled);
          control.disabled = this.busy || !enabled;
        }
      }
      this.updateBulkCheckboxes();
    }

    async prepareSelection() {
      if (!this.selected.size || !this.canEdit) return;
      this.invalidatePreview();
      this.setBusy(true);
      this.setStatus("正在读取最新内容…");
      try {
        await this.readSelection();
        this.setStatus("内容已读取。勾选字段后，可统一填写或逐项调整；再次读取会保留已填写的草稿。");
      } catch (error) {
        this.setStatus(error.message, true);
      } finally {
        this.setBusy(false);
      }
    }

    async preview() {
      if (!this.canEdit || this.selected.size === 0 || !this.prepared
        || [...this.selected].some((id) => !this.readRows.has(id))) {
        this.setStatus("请先选择商品并读取最新内容。", true);
        return;
      }
      this.setBusy(true);
      this.setStatus("正在生成改动预览…");
      try {
        const targets = buildPreviewTargets(this.selected, this.readRows, this.edits);
        if (!targets.length) throw new Error("请至少勾选一个可修改字段。");
        if (targets.some((target) => ["title", "description"].some((field) => Object.hasOwn(target, field) && !target[field].trim()))) {
          throw new Error("已勾选的标题或描述不能为空；请填写内容，或取消勾选该字段。");
        }
        const data = await this.write(accountApiUrl(this.accountSelect.value, "/preview"), {
          targets,
          reason: this.$("[data-reason]").value.trim(),
        });
        this.currentPlan = data;
        this.confirmBlocked = false;
        this.renderPreview(data);
        this.setStatus("预览已生成，请核对改动状态后确认。");
      } catch (error) {
        this.setStatus(error.message, true);
      } finally {
        this.setBusy(false);
        this.updateConfirmationControl();
      }
    }

    renderPreview(plan) {
      const host = this.$("[data-preview-rows]");
      host.replaceChildren();
      for (const row of plan.rows || []) {
        const article = document.createElement("article");
        article.className = "cc-preview-row";
        const source = this.readRows.get(String(row.item_id));
        const heading = document.createElement("strong");
        const titleLabel = row.api_field === "family_name" || source?.mode === "user_product"
          ? "Family 共用名称（平台生成各链接标题）"
          : "标题";
        heading.textContent = `${row.item_id} · ${row.field === "title" ? titleLabel : "描述"}`;
        this.appendCopyButton(heading, row.item_id);
        const result = document.createElement("p");
        result.textContent = `结果：${normalizeStatus(row.status)}${row.reason ? ` · ${row.reason}` : ""}`;
        const affected = document.createElement("p");
        const ids = row.affected_item_ids || [];
        affected.textContent = `共享影响：${ids.length ? ids.join("、") : "仅当前商品"}`;
        const diff = document.createElement("div");
        diff.className = "cc-before-after";
        for (const [labelText, value] of [["修改前", row.before], ["修改后", row.after]]) {
          const box = document.createElement("div");
          const caption = document.createElement("strong");
          const body = document.createElement("div");
          caption.textContent = labelText;
          body.textContent = value ?? "（空）";
          box.append(caption, body);
          diff.append(box);
        }
        article.append(heading, result, affected, diff);
        host.append(article);
      }
      const readyCount = (plan.rows || []).filter((row) => String(row.status).toUpperCase() === "READY").length;
      this.setPlanStatus(`${normalizeStatus(plan.status)}；可执行 ${readyCount} 项。`, plan.plan_id);
      this.$("[data-preview-panel]").hidden = false;
      this.updateConfirmationControl(readyCount);
    }

    updateConfirmationControl(readyCount = (this.currentPlan?.rows || [])
      .filter((row) => String(row.status).toUpperCase() === "READY").length) {
      const plan = this.currentPlan;
      const allow = canConfirmPlan(plan, this.canConfirm, this.confirmBlocked) && readyCount > 0;
      const button = this.$("[data-confirm]");
      button.hidden = !allow;
      button.disabled = !allow || this.busy;
    }

    getOperationKey(map, planId) {
      if (!map.has(planId)) map.set(planId, this.randomKey());
      return map.get(planId);
    }

    async confirmPlan() {
      const plan = this.currentPlan;
      if (!canConfirmPlan(plan, this.canConfirm, this.confirmBlocked)) return;
      this.setBusy(true);
      this.$("[data-preview-status]").textContent = "正在确认并执行…";
      const key = this.getOperationKey(this.confirmKeys, plan.plan_id);
      try {
        const result = await this.write(
          planApiUrl(this.accountSelect.value, plan.plan_id, "/confirm"),
          { expected_version: plan.version },
          key,
        );
        this.currentPlan = result;
        this.confirmBlocked = true;
        this.renderPlanResult(result);
        this.renderPreview(result);
        this.setPlanStatus("确认请求已返回；请查看逐项结果。", result.plan_id);
      } catch (error) {
        this.confirmBlocked = true;
        const recovery = await recoverPlanAfterConfirmationFailure(() => this.request(
          planApiUrl(this.accountSelect.value, plan.plan_id),
        ));
        let status;
        if (recovery.plan) {
          this.currentPlan = recovery.plan;
          this.renderPlanResult(recovery.plan);
          this.renderPreview(recovery.plan);
          const outcome = confirmationStatusMessage(recovery.plan.status);
          status = this.setPlanStatus(`确认响应报错；${outcome.message}`, plan.plan_id);
          this.setStatus(outcome.message, outcome.error);
        } else {
          status = this.setPlanStatus("确认响应报错，计划状态读取失败。", plan.plan_id);
          const action = document.createElement("button");
          action.type = "button";
          action.className = "button button-ghost";
          action.textContent = "读取此计划";
          action.addEventListener("click", () => this.loadPlan(plan.plan_id));
          status.append(document.createTextNode(" "), action);
          this.setStatus("确认结果待核对；本次不会自动重发，请勿重复确认。", true);
        }
        if (error.requestId) {
          status.append(document.createTextNode(" "));
          this.appendCopyButton(status, error.requestId, "复制提交请求 ID");
        }
        if (!recovery.plan && recovery.error?.requestId) {
          status.append(document.createTextNode(" "));
          this.appendCopyButton(status, recovery.error.requestId, "复制读取请求 ID");
        } else if (!recovery.plan && !recovery.error?.requestId) {
          status.append(document.createTextNode(" "));
          this.appendCopyButton(status, key, "复制提交标识");
        }
      } finally {
        this.setBusy(false);
        this.updateConfirmationControl();
      }
    }

    renderPlanResult(plan) {
      const host = this.$("[data-history-rows]");
      host.replaceChildren();
      const article = document.createElement("article");
      const heading = document.createElement("strong");
      heading.textContent = `计划 ${plan.plan_id || ""} · ${normalizeStatus(plan.status)}`;
      this.appendCopyButton(heading, plan.plan_id, "复制计划 ID");
      article.append(heading);
      const list = document.createElement("ul");
      for (const row of plan.rows || []) {
        const item = document.createElement("li");
        item.textContent = `${row.item_id} · ${row.field || "内容"}：${normalizeStatus(row.status)}${row.reason ? ` · ${row.reason}` : ""}`;
        this.appendCopyButton(item, row.item_id);
        list.append(item);
      }
      article.append(list);
      host.append(article);
      this.$("[data-history]").hidden = false;
    }

    async loadPlans() {
      this.currentPlan = null;
      this.confirmBlocked = true;
      this.$("[data-preview-panel]").hidden = true;
      this.setBusy(true);
      try {
        const data = await this.request(accountApiUrl(this.accountSelect.value, "/plans"));
        const host = this.$("[data-history-rows]");
        host.replaceChildren();
        for (const plan of data.plans || []) {
          const article = document.createElement("article");
          const button = document.createElement("button");
          button.type = "button";
          button.className = "button button-ghost";
          button.textContent = `计划 ${plan.plan_id} · ${normalizeStatus(plan.status)}`;
          this.appendCopyButton(article, plan.plan_id, "复制计划 ID");
          button.addEventListener("click", () => this.loadPlan(plan.plan_id));
          article.append(button);
          host.append(article);
        }
        if (!host.children.length) host.textContent = "暂无计划记录。";
        this.$("[data-history]").hidden = false;
      } catch (error) {
        this.setStatus(error.message, true);
      } finally {
        this.setBusy(false);
      }
    }

    async loadPlan(planId) {
      this.setBusy(true);
      try {
        this.currentPlan = await this.request(planApiUrl(this.accountSelect.value, planId));
        this.confirmBlocked = false;
        this.renderPlanResult(this.currentPlan);
        this.renderPreview(this.currentPlan);
        this.setStatus("已读取计划状态与逐项结果。");
      } catch (error) {
        this.setStatus(error.message, true);
      } finally {
        this.setBusy(false);
        this.updateConfirmationControl();
      }
    }

    async reconcile() {
      if (!this.currentPlan?.plan_id) {
        this.setStatus("请先读取一个计划，再核对未确定结果。", true);
        return;
      }
      const planId = this.currentPlan.plan_id;
      this.setBusy(true);
      this.setStatus("正在核对未确定结果…");
      try {
        const result = await this.write(
          planApiUrl(this.accountSelect.value, planId, "/reconcile"),
          {},
          this.getOperationKey(this.operationKeys, planId),
        );
        this.currentPlan = result;
        this.renderPlanResult(result);
        this.setStatus("核对完成，请检查逐项结果。");
      } catch (error) {
        this.setStatus(`${error.message}；请读取计划状态后再继续核对。`, true);
      } finally {
        if (this.currentPlan?.status !== "UNKNOWN") this.operationKeys.delete(planId);
        this.setBusy(false);
      }
    }

    bindEvents() {
      this.accountSelect.addEventListener("change", () => this.loadCatalog({ reset: true }));
      this.$("[data-refresh]").addEventListener("click", () => this.loadCatalog({ reset: true }));
      this.$("[data-load-more]").addEventListener("click", () => this.loadCatalog());
      this.$("[data-search]").addEventListener("input", () => this.renderCatalog());
      this.$("[data-read-selection]").addEventListener("click", () => this.prepareSelection());
      this.$("[data-preview]").addEventListener("click", () => this.preview());
      this.$("[data-confirm]").addEventListener("click", () => this.confirmPlan());
      this.$("[data-read-plans]").addEventListener("click", () => this.loadPlans());
      this.$("[data-reconcile]").addEventListener("click", () => this.reconcile());
      this.$("[data-title-enabled]").addEventListener("change", (event) => {
        const field = this.$("[data-title]");
        field.dataset.inactive = String(!event.target.checked);
        field.disabled = this.busy || !event.target.checked;
        this.applyBulk("title", event.target.checked, field.value);
      });
      this.$("[data-description-enabled]").addEventListener("change", (event) => {
        const field = this.$("[data-description]");
        field.dataset.inactive = String(!event.target.checked);
        field.disabled = this.busy || !event.target.checked;
        this.applyBulk("description", event.target.checked, field.value);
      });
      this.$("[data-title]").addEventListener("input", (event) => {
        if (this.$("[data-title-enabled]").checked) this.applyBulk("title", true, event.target.value);
      });
      this.$("[data-description]").addEventListener("input", (event) => {
        if (this.$("[data-description-enabled]").checked) this.applyBulk("description", true, event.target.value);
      });
      this.$("[data-close-image]").addEventListener("click", () => this.$("[data-image-dialog]").close());
    }
  }

  new ChannelContentPage(root);
}
