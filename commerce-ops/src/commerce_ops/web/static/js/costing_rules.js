import { COSTING_API, costingIdempotencyKey, costingRequest } from "./costing.js";

const root = document.querySelector("[data-costing-rules]");
if (root) {
  const accountKey = root.dataset.accountKey;
  const list = root.querySelector("[data-costing-rule-list]");
  const addButton = root.querySelector("[data-costing-rule-add]");
  const saveButton = root.querySelector("[data-costing-rule-save]");
  const status = root.querySelector("[data-costing-rule-status]");
  let revision = 0, busy = false, dirty = false;
  const rows = () => [...list.querySelectorAll("[data-costing-rule-row]")];
  const updateButtons = () => { saveButton.disabled = busy || !dirty; addButton.disabled = busy; for (const row of rows()) row.querySelectorAll("input,select,button").forEach((control) => { control.disabled = busy; }); };
  function addRule(rule = {}) {
    const row = document.createElement("div"); row.className = "costing-rule-row"; row.dataset.costingRuleRow = "";
    const label = document.createElement("input"); label.type = "text"; label.maxLength = 80; label.placeholder = "规则名称"; label.setAttribute("aria-label", "成本规则名称"); label.value = String(rule.label || "");
    const kind = document.createElement("select"); kind.setAttribute("aria-label", "规则类型"); kind.append(new Option("售价百分比", "percent"), new Option("固定 CLP / 销售单位", "fixed_clp")); kind.value = rule.kind === "fixed_clp" ? "fixed_clp" : "percent";
    const value = document.createElement("input"); value.type = "text"; value.inputMode = "decimal"; value.maxLength = 40; value.placeholder = kind.value === "percent" ? "例如 4.5" : "例如 250"; value.setAttribute("aria-label", "规则值"); value.value = String(rule.value ?? "");
    kind.addEventListener("change", () => { value.placeholder = kind.value === "percent" ? "例如 4.5" : "例如 250"; });
    for (const control of [label, kind, value]) control.addEventListener("input", () => { dirty = true; updateButtons(); });
    kind.addEventListener("change", () => { dirty = true; updateButtons(); });
    const remove = document.createElement("button"); remove.type = "button"; remove.className = "button button-ghost"; remove.textContent = "移除"; remove.setAttribute("aria-label", "移除此条成本规则"); remove.addEventListener("click", () => { row.remove(); dirty = true; updateButtons(); });
    row.append(label, kind, value, remove); list.append(row); dirty = true; updateButtons();
  }
  function collectRules() {
    return rows().map((row) => ({
      label: row.children[0].value.trim(), kind: row.children[1].value, value: row.children[2].value.trim(),
    }));
  }
  async function load() {
    busy = true; updateButtons(); list.setAttribute("aria-busy", "true"); status.textContent = "正在读取店铺规则…";
    try {
      const data = await costingRequest(COSTING_API.rules(accountKey));
      revision = Number.isInteger(data.revision) ? data.revision : 0;
      list.replaceChildren();
      for (const rule of Array.isArray(data.rules) ? data.rules : []) addRule(rule);
      dirty = false; status.textContent = rows().length ? `当前规则版本 ${revision}。` : "尚无自定义规则；未自动增加税率。";
    } catch (error) { list.replaceChildren(); const p = document.createElement("p"); p.textContent = `规则载入失败：${error.message || "请刷新重试"}`; list.append(p); status.textContent = "读取失败；现有规则未更改。"; }
    finally { busy = false; list.removeAttribute("aria-busy"); updateButtons(); }
  }
  async function save() {
    if (busy) return;
    const rules = collectRules();
    if (rules.some((rule) => !rule.label || !/^(?:\d+(?:\.\d+)?|\.\d+)$/.test(rule.value))) { status.textContent = "每条规则都需要名称和非负数字值；请检查输入。"; return; }
    busy = true; updateButtons(); status.textContent = "正在保存规则，请等待…";
    try {
      const data = await costingRequest(COSTING_API.rules(accountKey), { method: "PUT", body: { rules, expected_revision: revision, idempotency_key: costingIdempotencyKey() } });
      revision = Number.isInteger(data.revision) ? data.revision : revision + 1;
      dirty = false; status.textContent = `已保存规则版本 ${revision}。`;
    } catch (error) { status.textContent = `保存失败：${error.message || "规则未确认保存"}。请刷新检查版本后重试。`; }
    finally { busy = false; updateButtons(); }
  }
  addButton.addEventListener("click", () => addRule()); saveButton.addEventListener("click", save); load();
}
