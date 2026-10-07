/** 商品管理与内部待补充记录：只调用受控 API，未知结果沿用原请求。 */
import {createSubmissionKey} from "/static/js/structure_editor.js";
const labels = { edit: "编辑商品资料", archive: "移除到历史区", restore: "恢复到停售", resume: "恢复销售" };
const explanations = {
  edit: "修改名称和商品描述。颜色、尺码请到「款式与变体」编辑；原始描述在下方独立编辑。",
  archive: "商品将移入历史区，默认商品库不再展示。保留原 SKU、库存、成本、图片和全部历史；不会删除文件，也不会自动下架渠道商品。",
  restore: "恢复后处于停售状态。原 SKU、库存和历史保留，不会自动上架。",
  resume: "恢复后可以创建新的发布计划，不会重新提交旧计划或自动上架。",
};
export function managementError(error) {
  const reason = error?.details?.reason || "";
  if (/revision|version|changed/.test(reason)) return "内容已变化，请保留输入并刷新页面后再提交。";
  if (/maintenance/.test(reason)) return "当前处于维护只读状态，请稍后重试。";
  if (/channel|allocation|reference|plan/.test(reason)) return "仍有关联的渠道记录或占用，请先到「渠道链接与状态」核对处理。";
  if (reason === "resume_validation_failed") return "商品资料还未满足启用要求，请检查款式、尺码和图片后重试。";
  if (reason === "no_changes") return "内容没有变化，无需重复保存。";
  if (reason === "max_length") return "内容超过该商品类型允许的长度，请缩短后再保存。";
  if (/invalid_review_note/.test(reason)) return "请填写有效的核对说明（最多 4000 字）。";
  if (/write_required|permission/.test(reason)) return "当前账号没有修改权限，请联系管理员。";
  return "操作未完成，请核对输入并刷新状态；已有内容不会被自动清除。";
}
const element = (tag, text, cls) => {
  const result = document.createElement(tag);
  if (text) result.textContent = text;
  if (cls) result.className = cls;
  return result;
};
async function request(path, pending = null) {
  const response = await fetch(path, pending ? { method: "POST", headers: {
    "Content-Type": "application/json", "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]')?.content || "",
    "Idempotency-Key": pending.key,
  }, body: JSON.stringify(pending.body) } : {});
  let payload;
  try { payload = await response.json(); } catch { throw new Error("无法确认操作结果，请使用原请求重试。"); }
  if (!response.ok || payload.error) {
    const error = new Error(managementError(payload.error));
    error.known = response.status >= 400 && response.status < 500;
    throw error;
  }
  if (!payload.data || typeof payload.data !== "object") throw new Error("服务返回结果异常，请使用原请求重试。");
  return payload.data;
}
async function initManagement(root, key) {
  const path = `/api/v1/products/${encodeURIComponent(key)}/management`;
  const status = root.querySelector("[data-management-status]");
  const actions = root.querySelector("[data-management-actions]");
  const form = root.querySelector("[data-management-form]");
  const submit = root.querySelector("[data-management-submit]");
  const cancel = root.querySelector("[data-management-cancel]");
  const errorLine = root.querySelector("[data-management-error]");
  let view, selected, pending = null, busy = false;
  function freeze(value) {
    form.querySelectorAll("input,textarea").forEach((input) => { input.disabled = value; });
    cancel.disabled = value;
  }
  try {
    view = await request(path);
    const blockers = (view.blockers || []).map((x) => typeof x === "string" ? x : x.message_zh || x.message || x.reason);
    status.textContent = blockers.length ? `移除前需要处理：${blockers.join("；")}` : "修改资料或管理商品状态。移除后可在商品库的「历史商品」中查看。";
    for (const action of view.actions || []) {
      if (!labels[action] || root.dataset.canWrite !== "1") continue;
      const button = element("button", labels[action], "button button-ghost");
      button.type = "button";
      button.addEventListener("click", () => {
        if (pending || busy) return;
        selected = action; form.hidden = false;
        root.querySelector("[data-management-form-title]").textContent = labels[action];
        root.querySelector("[data-management-explanation]").textContent = explanations[action];
        root.querySelector("[data-management-edit-fields]").hidden = action !== "edit";
        root.querySelector("[data-management-name]").value = view.name || "";
        root.querySelector("[data-management-name]").required = action === "edit";
        root.querySelector("[data-management-description]").value = view.description || "";
        root.querySelector("[data-management-description]").closest("label").hidden = !(view.editable_fields || []).includes("description");
        root.querySelector("[data-management-reason]").value = "";
        errorLine.textContent = ""; submit.textContent = action === "edit" ? "保存资料" : `确认${labels[action]}`;
        root.querySelector("[data-management-reason]").focus();
      });
      actions.append(button);
    }
  } catch (error) { status.textContent = `商品管理暂不可用：${error.message}`; }
  cancel.addEventListener("click", () => { if (!pending) form.hidden = true; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault(); if (busy || !selected) return;
    if (!pending) {
      const body = { action: selected, expected_revision_id: view.revision_id, change_reason: root.querySelector("[data-management-reason]").value.trim() };
      if (selected === "edit") {
        body.name = root.querySelector("[data-management-name]").value.trim();
        if ((view.editable_fields || []).includes("description")) {
          const description = root.querySelector("[data-management-description]").value.trim();
          if (description || view.description) body.description = description;
        }
      }
      pending = { key: createSubmissionKey(), body };
    }
    busy = true; submit.disabled = true; freeze(true); errorLine.textContent = "正在保存…";
    try {
      await request(path, pending);
      window.location.assign(selected === "archive" ? "/products" : window.location.href);
    } catch (error) {
      errorLine.textContent = error.known ? error.message : "无法确认操作结果。输入已保留，请点击「使用原请求重试」，不要重复创建操作。";
      if (error.known) { pending = null; freeze(false); }
      else submit.textContent = "使用原请求重试";
      busy = false; submit.disabled = false;
    }
  });
}
function noteValue(item) {
  try {
    const doc = JSON.parse(item.original_field.value_json);
    const value = doc?.value ?? doc;
    return typeof value === "string" ? value : value?.value || value?.label_es || value?.["es-CL"] || JSON.stringify(value);
  } catch { return "请查看原始字段信息"; }
}
async function initNotes(root, key) {
  const path = `/api/v1/products/${encodeURIComponent(key)}/intake-notes`;
  const container = root.querySelector("[data-intake-note-items]");
  const status = root.querySelector("[data-intake-notes-status]");
  try {
    const data = await request(path);
    if (!Array.isArray(data.items) || !data.items.length) return;
    root.hidden = false;
    for (const item of data.items) {
      const card = element("article", "", "profile-block");
      card.append(element("h3", `${item.label || "附加信息"} · ${item.reviewed ? "已核对" : "待补充"}`));
      card.append(element("p", `原始内容：${noteValue(item)}`));
      const scope = ({ product: "整款商品", style: "款式", variant: "颜色/尺码" })[item.scope] || "入库记录";
      card.append(element("p", `来源范围：${scope}${item.variant_id ? ` · ${item.variant_id}` : item.style_id ? ` · ${item.style_id}` : ""}`, "muted"));
      const input = element("textarea"); input.rows = 3; input.maxLength = 4000;
      input.value = item.review_note || ""; input.setAttribute("aria-label", `${item.label || "附加信息"}核对说明`);
      input.placeholder = "记录核对结果或说明；不会自动用于渠道属性";
      input.disabled = root.dataset.canWrite !== "1"; card.append(input);
      if (root.dataset.canWrite === "1") {
        const save = element("button", "保存核对说明", "button button-secondary"); save.type = "button";
        let pending = null, version = item.version ?? 0;
        save.addEventListener("click", async () => {
          if (!pending && !input.value.trim()) { status.textContent = "请填写核对说明。"; input.focus(); return; }
          pending ||= { key: createSubmissionKey(), body: { expected_version: version, note_id: item.note_id, review_note: input.value.trim() } };
          save.disabled = true; input.disabled = true;
          try {
            await request(path, pending); window.location.reload();
          } catch (error) {
            status.textContent = error.known ? error.message : "保存结果暂不确定，请使用原请求重试。";
            if (error.known) { pending = null; input.disabled = false; }
            else save.textContent = "使用原请求重试";
            save.disabled = false;
          }
        });
        card.append(save);
      }
      container.append(card);
    }
  } catch (error) { root.hidden = false; status.textContent = `待补充信息暂不可用：${error.message}`; }
}
if (typeof document !== "undefined") {
  const detail = document.querySelector("[data-product-detail]");
  const key = detail?.dataset.productKey;
  if (key) {
    const management = document.querySelector("[data-product-management]"); if (management) initManagement(management, key);
    const notes = document.querySelector("[data-intake-notes]"); if (notes) initNotes(notes, key);
  }
}
